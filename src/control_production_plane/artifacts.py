"""Archive and consume exact workspace versions via the installed public CLI."""
from dataclasses import dataclass
from functools import wraps
import io
import json
from pathlib import Path
import re
import uuid
import zipfile

from . import model as m
from .calls import CliCalls, private_directory, publish, retained, response_json, sha
from .local_hand import successful_job_seal


ARCHIVE_FILES = {"evidence.zip", "evidence.manifest", "evidence.seal", "status.json", "source.json"}


def _receipt_binding(state, value, evidence):
    """A public archive receipt pins the retained snapshot, including its bytes."""
    m.fields(value, "artifact_id version_id producer operation_id files")
    m.require(value['operation_id'] == state['attempt']['operation_id']
              and value['producer'] == state['binding']['producer'],
              "Archive receipt binding differs", "IDENTITY_CONFLICT")
    m.identity(value['artifact_id']); m.identity(value['version_id'])
    m.require(type(value['files']) is dict and set(value['files']) == ARCHIVE_FILES,
              "Archive receipt file list differs", "PROTOCOL_ERROR")
    for name, metadata in value['files'].items():
        m.fields(metadata, "size sha256")
        m.natural(metadata['size'], low=1, high=16*1024*1024 if name.endswith('.zip') else 4*1024*1024)
        m.sha(metadata['sha256'])
    # Resume looks up producer/operation alone. An earlier status snapshot is
    # legitimate, but its immutable seal bytes must match the selected seal.
    m.require(value['files']['evidence.seal']['sha256'] == evidence['seal']['seal_sha256'],
              "Archive receipt belongs to another seal", "IDENTITY_CONFLICT")
    return value


def _confirmation(state, result, evidence):
    m.require(result.get("status") == "ARCHIVED" and result.get("content_verified") is True
              and type(result.get("reused")) is bool and type(result.get("recorded_at")) is str
              and result["recorded_at"].strip(), "Unconfirmed archive response", "IDENTITY_CONFLICT")
    return _receipt_binding(state, {key: result.get(key) for key in (
        'artifact_id', 'version_id', 'producer', 'operation_id', 'files')}, evidence)


@dataclass(frozen=True)
class _ArchiveRecords:
    request: dict
    calls: tuple
    writer: dict | None
    receipt: dict | None


def _evidence_description(value):
    """Validate and detach caller input before retaining an immutable intent."""
    m.validate_tree(value)
    m.fields(value, "directory operation_id status_sha256 seal")
    m.text(value["directory"], 4096)
    m.require('\0' not in value["directory"] and Path(value["directory"]).is_absolute(),
              "Evidence directory must be an absolute path")
    m.identity(value["operation_id"])
    m.sha(value["status_sha256"])
    m.fields(value["seal"], "seal_id seal_sha256")
    m.identity(value["seal"]["seal_id"])
    m.sha(value["seal"]["seal_sha256"])
    return json.loads(m.canonical(value))


def _job_manifest(files, status, seal):
    try:
        from local_hand_jobs.evidence_client import EvidenceError, verify_local_bundle
    except ImportError as exc:
        raise m.ControlError("DEPENDENCY_MISSING", "Install the verified Local Hand wheel in this environment") from exc

    try:
        manifest = verify_local_bundle(files["evidence.zip"], files["evidence.manifest"], files["evidence.seal"],
            operation_id=status["operation_id"], seal_id=seal["seal_id"], seal_sha256=seal["seal_sha256"],
            maximum=16*1024*1024)
    except EvidenceError as exc:
        raise m.ControlError("IDENTITY_CONFLICT", "Evidence does not match the trusted seal") from exc
    # A valid seal can belong to a reconciliation of this very same job.
    m.require(manifest.get("reconcile_id") is None
              and manifest["bindings"].get("request_digest", status["request_digest"]) == status["request_digest"],
              "Sealed evidence differs from the original job or request", "IDENTITY_CONFLICT")
    if "event_seq" in status:
        m.require(type(status["event_seq"]) is int and status["event_seq"] > manifest["event_seq"],
                  "Job status does not follow the sealed execution", "IDENTITY_CONFLICT")
    return manifest


def _check_initial_status(state, evidence):
    """Reject a mistaken first input before it can freeze the archive binding.

    Existing intents keep their original snapshot. Completed receipts and public
    resume must remain usable after the downloaded source files are unavailable.
    """
    root = Path(evidence["directory"])
    raw = retained(root/'status.json')
    m.require(sha(raw) == evidence["status_sha256"], "Initial status digest differs", "IDENTITY_CONFLICT")
    status = response_json(raw)
    request = state["attempt"]["prepared_request"]
    m.require(request is not None and status.get("operation_id") == state["attempt"]["operation_id"]
              and status.get("request_digest") == request["request_digest"]
              and successful_job_seal(status) == evidence["seal"],
              "Initial status differs from this successful sealed task", "IDENTITY_CONFLICT")
    files = {name: retained(root/name, 16*1024*1024 if name.endswith('.zip') else 4*1024*1024)
             for name in ("evidence.zip", "evidence.manifest", "evidence.seal")}
    _job_manifest(files, status, evidence["seal"])


def verify_readback(state, reply, directory, trusted, receipt=None):
    """Validate the bytes actually consumed, not just a CLI success flag."""
    root = private_directory(directory, create=False)
    m.require(reply.get("status") == "READ" and reply.get("content_verified") is True,
              "Archive read did not confirm content", "PROTOCOL_ERROR")
    expected = ARCHIVE_FILES
    m.require(type(reply.get("files")) is dict and set(reply["files"]) == expected,
              "Read-back file list differs", "PROTOCOL_ERROR")
    files = {}
    for name in expected:
        raw = retained(root/name, 16*1024*1024 if name.endswith('.zip') else 4*1024*1024)
        metadata = reply["files"][name]
        m.require(type(metadata) is dict and type(metadata.get("size")) is int
                  and metadata == dict(size=len(raw), sha256=sha(raw)),
                  "Read-back bytes changed", "IDENTITY_CONFLICT")
        files[name] = raw
    source, status = response_json(files["source.json"]), response_json(files["status.json"])
    status_digest = trusted['status_sha256']
    if receipt is not None:
        receipt = _receipt_binding(state, receipt, trusted)
        m.require(all(reply.get(k) == receipt[k] for k in ('artifact_id', 'version_id', 'files')),
                  "Read-back differs from the confirmed archive receipt", "IDENTITY_CONFLICT")
        # The public archive may reuse an earlier observation of this task.
        # Its receipt pins those original bytes; the current authenticated seal
        # and the exact task/request/content checks below still apply.
        status_digest = receipt['files']['status.json']['sha256']
    m.require(source.get("status_sha256") == status_digest
              and all(source.get(k) == trusted["seal"][k] for k in ("seal_id", "seal_sha256")),
              "Read-back differs from the originally authenticated status and seal", "IDENTITY_CONFLICT")
    attempt, plan = state["attempt"], state["plan"]
    # Python equality silently equates JSON false/true with numeric 0/1.
    m.require(m.canonical(source) == m.canonical(reply.get("source")) and source.get("schema_version") == "lh-artifact-source-v1"
              and "reconcile_id" not in source and source.get("outcome") == "SUCCEEDED"
              and source.get("producer") == state["binding"]["producer"]
              and source.get("operation_id") == attempt["operation_id"]
              and source.get("request_digest") == attempt["prepared_request"]["request_digest"]
              and source.get("status_sha256") == sha(files["status.json"]),
              "Archived source differs from this run", "IDENTITY_CONFLICT")
    m.require(status.get("operation_id") == source["operation_id"]
              and status.get("request_digest") == source["request_digest"]
              and successful_job_seal(status) == trusted["seal"],
              "Archived status does not match the completed task", "IDENTITY_CONFLICT")
    manifest = _job_manifest(files, status, trusted["seal"])
    members = {entry["name"]:entry for entry in manifest["members"]}
    names = [name for name in members if name.endswith('/workspace-result.json')]
    m.require(len(names) == 1, "Expected one workspace result", "IDENTITY_CONFLICT")
    prefix = names[0].rsplit('/',1)[0] + '/'
    with zipfile.ZipFile(io.BytesIO(files["evidence.zip"])) as archive:
        def read(name):
            key = prefix + name
            m.require(key in members and members[key]["size"] <= 512*1024, "Missing or oversized workspace evidence", "LIMIT")
            return archive.read(key)
        workspace = response_json(read("workspace-result.json"))
        before, after = read("workspace-before.txt"), read("workspace-after.txt")
        patch, final_patch = read("workspace.patch"), read("workspace-final.patch")
    m.require(m.canonical(workspace) == m.canonical(source.get("workspace")) and all(workspace.get(k) == v for k,v in dict(
        schema_version="lh-workspace-edit-v1", source_ref=plan["source_ref"], source_commit=plan["source_commit"],
        relative_path=plan["relative_path"], validation_ref=plan["validation_ref"], scope="TASK_OWNED_COPY",
        before_sha256=plan["expected_sha256"], after_sha256=sha(plan["content"].encode())).items()),
        "Workspace evidence differs from the bound plan", "IDENTITY_CONFLICT")
    m.require(workspace.get("original_modified") is False and all(workspace.get(k) is True for k in
        ("read_back_verified", "validation_succeeded", "edited_file_unchanged_by_validation")),
        "Workspace validation is not confirmed", "NOT_READY")
    m.require(sha(before) == plan["expected_sha256"] and after == plan["content"].encode(),
              "Consumed before/after bytes differ from the plan", "IDENTITY_CONFLICT")
    # First adapter admits simple portable paths; complex porcelain quoting is
    # rejected explicitly rather than accepting an ambiguous changed-file list.
    m.require(re.fullmatch(r"[A-Za-z0-9_./-]+", plan["relative_path"]) is not None,
              "Candidate review currently requires a portable ASCII path", "UNSUPPORTED")
    expected_status = " M " + plan["relative_path"] + "\n" if before != after else ""
    m.require(patch == final_patch and workspace.get("git_status") == expected_status,
              "Validation changed additional files or the final patch", "CONFLICT")
    return dict(source=source, files=reply["files"], consumed_after_sha256=sha(after), patch_sha256=sha(patch))


def serial(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.calls.serial():
            try:
                return method(self, *args, **kwargs)
            except m.ControlError as exc:
                # A rejected receipt/candidate does not roll back an external
                # archive transaction or published read directory.
                exc.commit_state = "unknown"
                raise
    return wrapped


class ArtifactAdapter:
    def __init__(self, store, command, archive_store, directory):
        self.store, self.command = store, list(command)
        m.require(self.command and Path(self.command[0]).is_absolute()
                  and all(type(arg) is str and '\0' not in arg for arg in self.command), "Expected installed archive CLI")
        self.archive_store = str(Path(archive_store).absolute())
        self.root = private_directory(directory)
        config = m.canonical(dict(store_id=store.identity["store_id"], command=self.command, archive_store=self.archive_store))
        if (self.root/'adapter.json').exists():
            m.require(retained(self.root/'adapter.json') == config, "Archive binding changed", "IDENTITY_CONFLICT")
        else:
            publish(self.root/'adapter.json', config)
        self.calls = CliCalls(self.root/'calls', timeout=60)

    @staticmethod
    def _check_intent(intent, call_id, argv, binding):
        # Legacy archive invocations recorded a null binding and the exact argv.
        m.require(intent.get('call_id') == call_id and intent.get('argv') == argv
                  and 'binding' in intent and intent['binding'] in (None, binding),
                  "Original archive call differs", "IDENTITY_CONFLICT")

    def _archive_calls(self, base_id):
        return {p.name for p in self.calls.root.iterdir()
                if p.name == base_id or p.name.startswith(base_id + '-retry-')}

    def _response(self, call_id, result):
        self.calls.read(call_id, "stderr", result)
        return response_json(self.calls.read(call_id, "stdout", result))

    def _retryable(self, call_id):
        if self.calls.proved_not_started(call_id):
            return True
        if not (self.calls.root/call_id/'result.json').exists():
            return False
        result = self.calls.result(call_id)
        if not result['call_closed'] or result['reason'] is not None or result['exit_code'] != 1:
            return False
        # The status label alone is not a complete error response. The public
        # CLI can also report an error after committing the original version.
        value = self._response(call_id, result)
        return (value.get('status') == 'ERROR'
                and set(value) <= {'status', 'code', 'commit_state', 'message', 'stage', 'publication_state'}
                and type(value.get('code')) is str and bool(value['code'].strip())
                and value.get('commit_state') in ('committed', 'not_committed', 'unknown', 'not_applicable')
                and ('message' not in value or type(value['message']) is str)
                and ('stage' not in value or value['stage'] is None or type(value['stage']) is str)
                and ('publication_state' not in value or type(value['publication_state']) is str))

    def _archive_history(self, request):
        base = 'archive-' + request['attempt_id']
        entries = self._archive_calls(base)
        m.require(len(entries) <= 101, "Archive continuation budget exhausted", "LIMIT")
        calls = tuple(base if i == 0 else base + '-retry-' + str(i) for i in range(len(entries)))
        m.require(set(calls) == entries, "Archive call history is incomplete", "IDENTITY_CONFLICT")
        argv = self.command + self._archive_args(request)
        binding = dict(archive_sha256=m.digest(request))
        for call_id in calls:
            directory = private_directory(self.calls.root/call_id, create=False)
            self._check_intent(response_json(retained(directory/'intent.json')), call_id, argv, binding)
            if call_id != calls[-1]:
                m.require(self._retryable(call_id), "Archive retry lacks a confirmed predecessor", "IDENTITY_CONFLICT")
        return calls

    def _call(self, args, call_id, *, binding=None, before_start=None, history=()):
        argv = self.command + args
        if history:
            if self._retryable(history[-1]):
                m.require(len(history) <= 100, "Archive continuation budget exhausted", "LIMIT")
                call_id += '-retry-' + str(len(history))
            else:
                call_id = history[-1]
        directory = self.calls.root / call_id
        if directory.exists():
            intent = response_json(retained(directory/'intent.json'))
            self._check_intent(intent, call_id, argv, binding)
            m.require((directory/'result.json').exists(), "Original archive call has no exit/EOF proof", "PENDING")
            result = self.calls.result(call_id)
        else:
            if args[0] == 'archive':
                before_start()
            result = self.calls.run(argv, call_id=call_id, binding=binding)
        m.require(result.get("call_id") == call_id, "Archive CLI result belongs to another call", "IDENTITY_CONFLICT")
        m.require(result["call_closed"] is True and result["reason"] is None, "Archive CLI outcome remains unresolved", "CALL_UNKNOWN")
        value = self._response(call_id, result)
        m.require(type(result["exit_code"]) is int and result["exit_code"] == 0 and value.get("status") != "ERROR",
                  "Archive CLI failed; retain the original store and reconcile", "ARCHIVE_ERROR")
        return value

    def _receipt(self, state, result, before, *, resume=False):
        current = self._archive_input(state)
        m.require(current.request == before.request and current.receipt == before.receipt,
                  "Archive records changed during call", "IDENTITY_CONFLICT")
        if resume or before.writer is not None:
            m.require(current == before, "Archive history changed during recovery", "IDENTITY_CONFLICT")
        binding = _confirmation(state, result, current.request['evidence'])
        if not resume:
            # A successful writer must have exactly one complete retained
            # response. Replaying it does not append another invocation.
            expected = len(before.calls) + (1 if before.writer is None else 0)
            m.require(len(current.calls) == expected and current.writer is not None
                      and m.canonical(current.writer) == m.canonical(result),
                      "Writer response differs from retained call", "IDENTITY_CONFLICT")
        elif current.writer is not None:
            # A public resume can report a different reused flag, but never
            # another version, timestamp or file set for this writer.
            m.require(all(result.get(k) == current.writer.get(k) for k in (*binding, 'recorded_at')),
                      "Archive response differs from the completed writer", "IDENTITY_CONFLICT")
        path = self.root/state['attempt']['attempt_id']/'receipt.json'
        raw = m.canonical(binding)
        if current.receipt is not None:
            m.require(retained(path) == raw, "Confirmed archive receipt changed", "IDENTITY_CONFLICT")
        else:
            publish(path, raw)
        return result

    def _archive_args(self, request):
        evidence = request["evidence"]
        return ["archive", "--store", self.archive_store, "--producer", request["producer"],
                "--status", str(Path(evidence["directory"])/'status.json'),
                "--status-sha256", evidence["status_sha256"], "--evidence-dir", evidence["directory"]]

    def _check_download(self, state, evidence):
        """Bind the selected download to its own completed status call."""
        root = Path(evidence["directory"])
        try:
            binding = response_json(retained(root/'binding.json'))
            digest = sha(retained(root/'status.json'))
        except OSError as exc:
            raise m.ControlError("STORE_INVALID", "Original download records unavailable") from exc
        m.fields(binding, "action_id status_sha256 seal")
        action_id = binding["action_id"]
        m.uuid4(action_id)
        m.require(binding["status_sha256"] == digest == evidence["status_sha256"]
                  and binding["seal"] == evidence["seal"],
                  "Download differs from the selected status or seal", "IDENTITY_CONFLICT")
        # Different calls may legitimately export different snapshots. Check
        # the selected action and current result in the same short P read.
        with self.store._reading() as db:
            db.execute("BEGIN")
            current = self.store._load(db, state["run_id"])
            attempt = current["attempt"]
            action = self.store._action(db, action_id)
            m.require(attempt["attempt_id"] == state["attempt"]["attempt_id"]
                      and attempt["operation_id"] == evidence["operation_id"]
                      and action["action_id"] == action_id and action["run_id"] == state["run_id"]
                      and action["attempt_id"] == attempt["attempt_id"]
                      and action["kind"] in ("submit", "query", "cancel")
                      and action["payload"]["operation_id"] == attempt["operation_id"]
                      and action["state"] == "RESPONDED" and action["call_closed"] is True,
                      "Download requires the original completed status action", "IDENTITY_CONFLICT")
            m.require(not self.store._superseded(db, current, action_id),
                      "Downloaded status predates the current submission", "IDENTITY_CONFLICT")
            response = action["response"]
            m.require(isinstance(response, dict) and response.get("call_id") == action_id
                      and response.get("response_sha256") == digest,
                      "Status differs from the confirmed response bytes", "IDENTITY_CONFLICT")
            observed = response.get("observation")
            self.store._validate_observation(current, observed)
            m.require(observed["evidence_ref"] == "cli:" + action_id and observed["exited"]
                      and observed["outcome"] == "SUCCEEDED" and observed["evidence_state"] == "SEALED",
                      "Download lacks a successful sealed observation", "IDENTITY_CONFLICT")
            latest = attempt["observation"]
            m.require(self.store._current_exit(db, current) and latest["outcome"] == "SUCCEEDED"
                      and latest["evidence_state"] == "SEALED",
                      "Recheck the original task before archiving", "PENDING")

    def _saved_receipt(self, state, evidence):
        path = self.root/state['attempt']['attempt_id']/'receipt.json'
        try:
            raw = retained(path)
        except FileNotFoundError:
            return None  # Legacy absence only; unreadable or malformed receipts must fail.
        return _receipt_binding(state, response_json(raw), evidence)

    def _archive_input(self, state):
        """Check the retained intent in every archive recovery/consumption path."""
        attempt = state['attempt']
        original = response_json(retained(self.root/attempt['attempt_id']/'archive.json'))
        m.fields(original, 'run_id attempt_id producer archive_id evidence')
        evidence = _evidence_description(original['evidence'])
        m.require(original['run_id'] == state['run_id'] and original['attempt_id'] == attempt['attempt_id']
                  and original['producer'] == state['binding']['producer']
                  and original['archive_id'] == state['binding']['archive_id']
                  and evidence['operation_id'] == attempt['operation_id'],
                  "Original archive binding differs", "IDENTITY_CONFLICT")
        calls = self._archive_history(original)
        receipt = self._saved_receipt(state, evidence)
        writer = None
        if calls and (self.calls.root/calls[-1]/'result.json').exists():
            result = self.calls.result(calls[-1])
            if result['call_closed'] and result['reason'] is None and result['exit_code'] == 0:
                writer = self._response(calls[-1], result)
                confirmed = _confirmation(state, writer, evidence)
                m.require(receipt is None or receipt == confirmed,
                          "Receipt differs from the completed writer", "IDENTITY_CONFLICT")
        return _ArchiveRecords(original, calls, writer, receipt)

    @serial
    def archive(self, run_id, evidence):
        state = self.store.get_run(run_id)
        attempt = state["attempt"]
        observed = attempt["observation"]
        m.require(observed and observed["exited"] and observed["outcome"] == "SUCCEEDED"
                  and observed["evidence_state"] == "SEALED", "No successful sealed observation", "NOT_READY")
        evidence = _evidence_description(evidence)
        m.require(evidence["operation_id"] == attempt["operation_id"], "Evidence task differs", "IDENTITY_CONFLICT")
        root = private_directory(self.root/attempt["attempt_id"])
        request = dict(run_id=run_id, attempt_id=attempt["attempt_id"], producer=state["binding"]["producer"],
                       archive_id=state["binding"]["archive_id"], evidence=evidence)
        call_id = "archive-" + attempt["attempt_id"]
        records = {entry.name for entry in root.iterdir()}
        if 'archive.json' in records:
            before = self._archive_input(state)
            m.require(before.request == request, "Retained archive input differs", "CONFLICT")
        else:
            m.require('receipt.json' not in records and not self._archive_calls(call_id),
                      "Original archive input missing for retained history", "IDENTITY_CONFLICT")
            _check_initial_status(state, evidence)
            self._check_download(state, evidence)
            publish(root/'archive.json', m.canonical(request))
            before = _ArchiveRecords(request, (), None, None)

        # Recheck only when starting a writer, including after interruption.
        # Replaying completed bytes and public resume need no download files.
        def before_start():
            m.require(before.receipt is None and before.writer is None,
                      "Archive receipt already confirmed; use the retained version", "CONFLICT")
            self._check_download(state, evidence)
            m.require(self._archive_input(state) == before, "Archive records changed before launch", "IDENTITY_CONFLICT")
            # A completed error and an unknown outcome both lack a writer
            # receipt. Recheck the actual proof after validating the download.
            if before.calls:
                m.require(self._retryable(before.calls[-1]), "Retry proof changed before launch", "IDENTITY_CONFLICT")

        result = self._call(self._archive_args(request), call_id, binding=dict(archive_sha256=m.digest(request)),
                            before_start=before_start, history=before.calls)
        return self._receipt(state, result, before)

    @serial
    def resume(self, run_id):
        state = self.store.get_run(run_id)
        attempt = state["attempt"]
        before = self._archive_input(state)
        m.require(before.calls and self.calls.stopped(before.calls[-1]),
                  "Original archive CLI has no stop proof", "PENDING")
        result = self._call(["resume", "--store", self.archive_store, "--producer", state["binding"]["producer"],
                            "--operation-id", attempt["operation_id"]], "resume-" + str(uuid.uuid4()))
        return self._receipt(state, result, before, resume=True)

    @serial
    def read(self, run_id, *, artifact_id, version_id, output):
        state = self.store.get_run(run_id)
        m.identity(artifact_id); m.identity(version_id)
        output = Path(output).absolute()
        m.require(not output.exists(), "Read-back output must be new; retain earlier outputs", "ALREADY_EXISTS")
        original = self._archive_input(state)
        receipt = original.receipt or original.writer
        if receipt is not None:
            m.require(receipt['artifact_id'] == artifact_id and receipt['version_id'] == version_id,
                      "Requested version differs from the confirmed archive receipt", "IDENTITY_CONFLICT")
        call_id = "read-" + str(uuid.uuid4())
        result = self._call(["read", "--store", self.archive_store, "--artifact-id", artifact_id,
                            "--version-id", version_id, "--output", str(output)], call_id)
        m.require(result.get("artifact_id") == artifact_id and result.get("version_id") == version_id,
                  "Read-back version differs", "IDENTITY_CONFLICT")
        checked = verify_readback(state, result, output, original.request["evidence"], original.receipt)
        if original.writer is not None:
            m.require(result['files'] == original.writer['files'],
                      "Read-back differs from the completed writer", "IDENTITY_CONFLICT")
        m.require(self._archive_input(state) == original,
                  "Archive input or receipt changed during read-back", "IDENTITY_CONFLICT")
        body = dict(run_id=run_id, attempt_id=state["attempt"]["attempt_id"], artifact_id=artifact_id,
                    version_id=version_id, source=checked["source"], readback_ref="cli:" + call_id,
                    receipt_sha256=m.digest(checked))
        self.store.execute(dict(schema="production-plane-v1", request_id="candidate:" + call_id,
                                operation="candidate", body=body))
        return dict(result, use=checked, call_id=call_id)
