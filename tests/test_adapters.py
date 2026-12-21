"""Real local CLI/SQLite/Ledger integration with a synthetic Unix service."""
import copy
from dataclasses import replace
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from control_production_plane import initialize, ControlError, CallNotStarted
from control_production_plane import model
from control_production_plane.calls import CliCalls, response_json, retained, publish
from control_production_plane.local_hand import LocalHandAdapter
from control_production_plane.artifacts import ArtifactAdapter, verify_readback
from test_core import sample, command

HAS_DEPENDENCIES = all(importlib.util.find_spec(name) for name in ('local_hand_jobs', 'infra_artifact_ledger'))


class CallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.calls = CliCalls(self.root/'calls', timeout=1, max_bytes=1024)

    def test_finite_response_timestamps_and_strict_decoding(self):
        self.assertEqual(response_json(b'{"observed_at":1.5}'), {'observed_at':1.5})
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1e999}', b'[]', b'{"a":9007199254740992}'):
            with self.subTest(raw=raw), self.assertRaises(ControlError):
                response_json(raw)

    def test_both_streams_exit_and_no_automatic_redelivery(self):
        argv = [sys.executable, '-c', 'import sys;print("ok");print("error",file=sys.stderr)']
        result = self.calls.run(argv, call_id='one')
        self.assertTrue(result['call_closed'])
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(self.calls.read('one'), b'ok\n')
        self.assertEqual(self.calls.read('one','stderr'), b'error\n')
        with self.assertRaises(ControlError) as raised:
            self.calls.run(argv,call_id='one')
        self.assertEqual(raised.exception.code,'PENDING')

    def test_start_failure_timeout_and_output_limit_are_distinct(self):
        with self.assertRaises(CallNotStarted):
            self.calls.run(['/nonexistent/production-test-program'],call_id='absent')
        self.assertTrue((self.calls.root/'absent/not-started.json').exists())
        timeout = self.calls.run([sys.executable,'-c','import time;time.sleep(20)'])
        self.assertEqual(timeout['reason'],'TIMEOUT')
        self.assertTrue(timeout['call_closed'])
        limit = self.calls.run([sys.executable,'-c','import os;os.write(1,b"x"*4096)'])
        self.assertEqual(limit['reason'],'OUTPUT_LIMIT')
        self.assertEqual(len(self.calls.read(limit['call_id'])),1024)

    def test_retained_output_rewrite_is_rejected(self):
        result = self.calls.run([sys.executable,'-c','print("one")'])
        (self.calls.root/result['call_id']/'stdout').write_bytes(b'two\n')
        with self.assertRaises(ControlError):
            self.calls.read(result['call_id'])

    def test_missing_call_read_does_not_create_an_unresolved_call(self):
        with self.assertRaises((OSError, ControlError)):
            self.calls.read('never-started')
        self.assertFalse((self.calls.root/'never-started').exists())
        with self.calls.serial():
            result = self.calls.run([sys.executable, '-c', 'print("usable")'])
        self.assertEqual(self.calls.read(result['call_id']), b'usable\n')

    def test_retained_fifo_is_rejected_without_waiting_for_a_writer(self):
        path = self.root/'invalid-retained-file'
        os.mkfifo(path, 0o600)
        code = '''import sys
from control_production_plane.calls import retained
from control_production_plane import ControlError
try:
    retained(sys.argv[1])
except ControlError as error:
    assert error.code == "STORE_INVALID", error.code
else:
    raise AssertionError("FIFO accepted")
'''
        result = subprocess.run([sys.executable, '-c', code, str(path)],
                                capture_output=True, timeout=2)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_orphan_child_blocks_archive_until_actual_exit(self):
        # Real detached child identity; releasing the owner lock proves nothing.
        child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'])
        try:
            directory = self.calls.root/'orphan'; directory.mkdir(mode=0o700)
            ticks = Path(f'/proc/{child.pid}/stat').read_text().rsplit(')',1)[1].split()[19]
            publish(directory/'process.json', model.canonical(dict(pid=child.pid,start_ticks=ticks,
                boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())))
            with self.assertRaises(ControlError) as error:
                with self.calls.serial(): pass
            self.assertEqual(error.exception.code, 'PENDING')
            child.kill(); child.wait(timeout=2)
            with self.calls.serial(): pass
            proof = response_json(retained(directory/'exit-observed.json'))
            self.assertTrue(proof['child_stopped'])
            self.assertFalse(proof['output_complete'])
        finally:
            if child.poll() is None: child.kill(); child.wait(timeout=2)

    def test_stop_proof_requires_the_original_call_and_no_contradiction(self):
        argv = [sys.executable, '-c', 'pass']
        with self.assertRaises(CallNotStarted):
            self.calls.not_started('first', argv, None, 'FileNotFoundError')
        directory = self.calls.root/'first'
        marker = retained(directory/'not-started.json')
        for name in ('process.json', 'exit-observed.json', 'stdout', 'stderr', 'result.json', 'endpoint.json'):
            with self.subTest(name=name):
                publish(directory/name, b'{}')
                with self.assertRaises(ControlError):
                    self.calls.stopped('first')
                (directory/name).unlink()
        self.assertTrue(self.calls.stopped('first'))
        other = self.calls.root/'second'
        other.mkdir(mode=0o700)
        publish(other/'intent.json', model.canonical(dict(argv=argv, binding=None, call_id='second')))
        publish(other/'not-started.json', marker)
        with self.assertRaises(ControlError):
            with self.calls.serial(): pass
        (other/'not-started.json').unlink()
        self.calls.run(argv, call_id='third')
        publish(other/'result.json', retained(self.calls.root/'third'/'result.json'))
        with self.assertRaises(ControlError):
            with self.calls.serial(): pass

    def test_malformed_process_identity_cannot_prove_a_live_child_has_stopped(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        try:
            directory = self.calls.root/'active'
            directory.mkdir(mode=0o700)
            ticks = Path(f'/proc/{child.pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
            process = dict(call_id='active', pid=child.pid, start_ticks=ticks,
                           boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
            path = directory/'process.json'
            publish(path, model.canonical(process))
            self.assertFalse(self.calls.stopped('active'))
            for change in (dict(start_ticks=int(ticks)), dict(boot_id=False), dict(pid=True),
                           dict(call_id='other', start_ticks='0')):
                with self.subTest(change=change):
                    path.write_bytes(model.canonical(dict(process, **change)))
                    with self.assertRaises(ControlError):
                        self.calls.stopped('active')
                    self.assertFalse((directory/'exit-observed.json').exists())
            self.assertIsNone(child.poll())
        finally:
            child.kill()
            child.wait(timeout=2)


@unittest.skipUnless(HAS_DEPENDENCIES, 'Install verified Local Hand and Ledger wheels for adapter integration')
class AdapterTests(unittest.TestCase):
    def setUp(self):
        from local_hand_jobs.contract import TOOL_SCHEMA_DIGEST
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = initialize(self.root/'control')
        self.spec = sample()
        self.original = b"print('before')\n"
        self.spec['binding'].update(profile_ref='demo-profile',tool_schema_digest=TOOL_SCHEMA_DIGEST)
        self.spec['plan'].update(source_ref='demo-source',validation_ref='core',expected_sha256=hashlib.sha256(self.original).hexdigest())
        self.store.execute(command('create',self.spec))
        self.socket = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.socket.bind(str(self.root/'service.sock'));self.socket.listen(16);self.socket.settimeout(.1)
        self.stop = threading.Event();self.threads=[];self.requests=[]
        self.config = dict(schema='production-plane-local-hand-v1',binding=self.spec['binding'],
            command=[sys.executable,'-I','-B','-m','local_hand_jobs.cli'],socket=str(self.root/'service.sock'),
            server_uid=os.geteuid(),policy_digest='4'*64,catalog_version='5'*64)
        self.caps = dict(schema_version='lh-job-v1',authority_id=self.spec['binding']['authority_id'],
            tool_schema_digest=TOOL_SCHEMA_DIGEST,policy_digest='4'*64,catalog_version='5'*64,
            profiles=[dict(profile_ref='demo-profile',allowed_kinds=['workspace.edit'],source_refs=['demo-source'],validation_refs=['core'])],next_cursor=None)
        self.handler = self.respond
        self.thread=threading.Thread(target=self.serve,daemon=True);self.thread.start()
        self.addCleanup(self.shutdown)
        self.adapter = LocalHandAdapter(self.store,self.config,self.root/'executor')

    def shutdown(self):
        self.stop.set();self.thread.join(timeout=2);self.socket.close()
        for thread in self.threads: thread.join(timeout=3)

    def serve(self):
        while not self.stop.is_set():
            try: conn,_ = self.socket.accept()
            except socket.timeout: continue
            thread=threading.Thread(target=self.connection,args=(conn,),daemon=True)
            self.threads.append(thread);thread.start()

    def connection(self,conn):
        with conn:
            conn.settimeout(3)
            header=conn.recv(4)
            if not header:return  # Credential probe.
            if len(header)!=4:return
            size=struct.unpack('!I',header)[0];raw=b''
            while len(raw)<size:
                block=conn.recv(size-len(raw))
                if not block:return
                raw+=block
            request=json.loads(raw);self.requests.append(request)
            result=self.handler(request['tool'],request['arguments'])
            if result is None:return
            value=result if 'error' in result else {'result':result}
            raw=json.dumps(value,allow_nan=False).encode()
            try:conn.sendall(struct.pack('!I',len(raw))+raw)
            except BrokenPipeError:pass

    def respond(self,tool,args):
        from local_hand_jobs.contract import request_digest
        if tool=='lh_capabilities':return self.caps
        if tool=='lh_workspace_read':
            return dict(source_ref='demo-source',source_commit=self.spec['plan']['source_commit'],relative_path='greeting.py',
                        sha256=hashlib.sha256(self.original).hexdigest(),bytes=len(self.original),content=self.original.decode())
        if tool=='lh_job_prepare':
            request=dict(schema_version='lh-job-v1',operation_id=args['operation_id'],kind='workspace.edit',profile_ref=args['profile_ref'],inputs=args['inputs'],
                expires_at=int(time.time())+600,expected=dict(node_id='demo-node',install_uuid=str(uuid.uuid4()),deployment_epoch=1,
                profile_digest='a'*64,policy_digest='b'*64,registry_digest='c'*64))
            request['request_digest']=request_digest(request)
            self.request=request
            return dict(operation_id=args['operation_id'],state='READY',request=request)
        if tool in ('lh_job_submit','lh_job_status','lh_job_cancel'):
            return getattr(self,'status',dict(operation_id=args['operation_id'],request_digest=self.request['request_digest'],
                lifecycle='RUNNING',outcome='PENDING',phase='BUSINESS',evidence='STAGING',observed_at=1.25,exit_proof=None))
        if tool=='lh_evidence_manifest':return self.evidence_store.manifest(args['operation_id'],principal='reader')
        if tool=='lh_evidence_read_chunk':return self.evidence_store.read_chunk(principal='reader',**args)
        raise AssertionError(tool)

    def queue(self,kind,**extra):
        action_id=str(uuid.uuid4());state=self.store.get_run('example')
        self.store.execute(command('queue',dict(run_id='example',attempt_id=state['attempt']['attempt_id'],action_id=action_id,kind=kind,**extra)))
        return action_id

    def perform(self,kind,**extra):
        action=self.queue(kind,**extra);self.adapter.perform(action);return action

    def test_real_cli_preparation_submission_query_and_cancel_binding(self):
        self.perform('prepare');self.perform('submit');self.perform('query')
        self.store.execute(command('cancel',dict(run_id='example',reason='Synthetic cancellation')))
        self.perform('cancel')
        cancels=[r['arguments'] for r in self.requests if r['tool']=='lh_job_cancel']
        self.assertEqual(cancels,[dict(operation_id=self.request['operation_id'],expected_request_digest=self.request['request_digest'],target={'kind':'job'})])
        self.assertFalse(self.store.get_run('example')['attempt']['observation']['exited'])
        self.assertEqual(self.store.get_run('example')['attempt']['observation']['outcome'],'UNKNOWN')

    def early_cancel_status(self, *, preflight):
        # These are the two public broker views when cancellation prevents
        # launch. The preflight helper, if started, has its own exit proof.
        return dict(operation_id=self.request['operation_id'], request_digest=self.request['request_digest'],
            lifecycle='TERMINAL', outcome='CANCELLED', evidence='STAGING',
            phase='CANCELLED_BEFORE_BUSINESS' if preflight else 'CANCELLED_BEFORE_START',
            event_seq=7 if preflight else 3, cancel_requested=True, business_started=False,
            helper_started=preflight, side_effects='UNOBSERVED' if preflight else 'NONE',
            outputs={}, seal_refs=[], exit_proof=dict(future_start_blocked=True, tree_exited=True,
                effects_checked=True, writers_stopped=True if preflight else None,
                collectors_stopped=True if preflight else None, exit_code=0 if preflight else None))

    def check_early_cancellation(self, *, preflight):
        self.perform('prepare')
        self.status = dict(operation_id=self.request['operation_id'], request_digest=self.request['request_digest'],
            lifecycle='ACCEPTED', outcome='PENDING', phase='QUEUED', evidence='STAGING', exit_proof=None)
        self.perform('submit')
        self.store.execute(command('cancel', dict(run_id='example', reason='Synthetic early cancellation')))
        self.status = self.early_cancel_status(preflight=preflight)
        if preflight:
            self.status.update(phase='PREFLIGHT_COMPLETE', lifecycle='RUNNING', outcome='PENDING')
        cancel = self.perform('cancel')
        self.assertFalse(self.store.get_action(cancel)['response']['observation']['exited'])
        spec = sample('separate')
        self.store.execute(command('create', spec))
        waiting = str(uuid.uuid4())
        self.store.execute(command('queue', dict(run_id='separate', action_id=waiting, kind='prepare',
            attempt_id=self.store.get_run('separate')['attempt']['attempt_id'])))
        from test_core import ready
        with self.assertRaises(ControlError):
            self.store.perform(waiting, spec['binding'], ready)
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        self.status = self.early_cancel_status(preflight=preflight)
        query = self.perform('query')
        state = self.store.get_run('example')
        observed = state['attempt']['observation']
        self.assertTrue(observed['exited'])
        self.assertEqual(observed['outcome'], 'CANCELLED')
        self.assertEqual(observed['evidence_state'], 'STAGING')
        self.assertEqual(observed['evidence_ref'], 'cli:' + query)
        self.assertEqual(state['counters']['attempts'], 1)
        self.assertEqual(self.store.recover('example')['next_step'], 'REVIEW_OBSERVED_RESULT')
        self.store.perform(waiting, spec['binding'], ready)
        self.adapter.reconcile(query)
        self.assertEqual(self.store.get_run('example'), state)
        with self.assertRaises(ControlError):
            self.queue('submit')
        with self.assertRaises(ControlError):
            self.adapter.download(query, self.root/'no-success')
        self.assertFalse((self.root/'no-success').exists())
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_cancelled_before_start_requires_separate_exit_query(self):
        self.check_early_cancellation(preflight=False)

    def test_cancelled_after_preflight_requires_helper_exit_query(self):
        self.check_early_cancellation(preflight=True)

    def test_early_cancellation_requires_consistent_typed_exit_proof(self):
        self.perform('prepare')
        self.perform('submit')
        action_id = self.queue('query')
        action = self.store.get_action(action_id)
        def exited(value):
            return self.adapter._summary(action, value, dict(call_id=action_id), '4'*64)['observation']['exited']
        for preflight in (False, True):
            status = self.early_cancel_status(preflight=preflight)
            for name, value in (('cancel_requested', 1), ('business_started', 0), ('business_started', True),
                                ('helper_started', not preflight), ('side_effects', 'CHANGED'),
                                ('seal_refs', [{}]), ('outputs', {'something': True}), ('evidence', 'SEALED'),
                                ('outcome', 'FAILED'), ('lifecycle', 'RUNNING'), ('exit_proof', None)):
                with self.subTest(preflight=preflight, name=name, value=value):
                    self.assertFalse(exited(dict(status, **{name:value})))
            for key in status['exit_proof']:
                for value in (False, 1, 'invalid'):
                    with self.subTest(preflight=preflight, proof=key, value=value):
                        self.assertFalse(exited(dict(status, exit_proof=dict(status['exit_proof'], **{key:value}))))
            with self.subTest(preflight=preflight, valid=True):
                self.assertTrue(exited(status))

    def test_round_result_cannot_close_job_or_become_knowledge_feedback(self):
        from control_production_plane.knowledge import feedback_material
        self.perform('prepare')
        self.perform('submit')
        rid = str(uuid.uuid4())
        self.status = dict(operation_id=self.request['operation_id'], request_digest=self.request['request_digest'],
            lifecycle='TERMINAL', phase='EXITED', outcome='SUCCEEDED', evidence='SEALED', reconcile_id=rid,
            exit_proof=dict(future_start_blocked=True, tree_exited=True, writers_stopped=True,
                            collectors_stopped=True, effects_checked=True, exit_code=0),
            seal_refs=[dict(seal_id='round-seal', seal_sha256='a'*64)])
        action = self.queue('query')
        with self.assertRaises(ControlError) as failed:
            self.adapter.perform(action)
        self.assertEqual(failed.exception.code, 'CALL_UNKNOWN')
        self.assertTrue(self.store.get_action(action)['call_closed'])
        self.assertEqual(response_json(self.adapter.calls.read(action)), self.status)
        calls = len(self.requests)
        with self.assertRaises(ControlError) as replay:
            self.adapter.reconcile(action)
        self.assertEqual(replay.exception.code, 'IDENTITY_CONFLICT')
        self.assertEqual(len(self.requests), calls)
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        state = self.store.get_run('example')
        usage = dict(consumer_ref='demo:p', task_ref='demo:task', context={})
        feedback = feedback_material(self.store.identity['store_id'], state, usage, 'synthetic')
        self.assertEqual(feedback['claimed_outcome'], 'UNKNOWN')
        self.assertFalse(state['attempt']['observation']['exited'])
        del self.status['reconcile_id']
        self.status.update(outcome='CANCELLED', evidence='STAGING', seal_refs=[],
            reconciliations=[dict(reconcile_id=rid, lifecycle='TERMINAL', outcome='SUCCEEDED')])
        self.perform('query')
        self.assertEqual(self.store.get_run('example')['attempt']['observation']['outcome'], 'CANCELLED')
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_contradictory_publication_proof_cannot_become_a_job_observation(self):
        self.perform('prepare')
        self.perform('submit')
        proof = dict(future_start_blocked=True, tree_exited=True, writers_stopped=True)
        ref = dict(seal_id='original-seal', seal_sha256='a'*64)
        valid = dict(operation_id=self.request['operation_id'], request_digest=self.request['request_digest'],
            lifecycle='TERMINAL', phase='EXITED', outcome='SUCCEEDED', evidence='SEALED',
            exit_proof=proof, seal_refs=[ref])
        original = self.store.get_run('example')['attempt']['observation']
        for change in (dict(reconcile_id=None), dict(exit_proof=dict(proof, exit_code=False)),
                       dict(exit_proof=dict(proof, collectors_stopped=False)),
                       dict(exit_proof=dict(proof, effects_checked=False)),
                       dict(seal_refs=[dict(ref, reconcile_id=None)]), dict(seal_refs=[ref, ref])):
            with self.subTest(change=change):
                self.status = dict(valid, **change)
                with self.assertRaises(ControlError) as failed:
                    self.perform('query')
                self.assertEqual(failed.exception.code, 'CALL_UNKNOWN')
                self.assertEqual(self.store.get_run('example')['attempt']['observation'], original)
        self.status = valid
        self.perform('query')
        observed = self.store.get_run('example')['attempt']['observation']
        self.assertTrue(observed['exited'])
        self.assertEqual(observed['outcome'], 'SUCCEEDED')

    def test_capability_and_source_drift_block_before_dispatch(self):
        action=self.queue('prepare')
        for target,key,value in ((self.caps,'policy_digest','0'*64),(self.spec['plan'],'source_commit','8'*40)):
            old=target[key];target[key]=value
            with self.assertRaises(ControlError):self.adapter.perform(action)
            target[key]=old
            self.assertEqual(self.store.get_action(action)['state'],'QUEUED')
            self.assertEqual(self.store.get_run('example')['counters']['actions'],0)
        self.assertFalse(any(r['tool']=='lh_job_prepare' for r in self.requests))

    def test_failed_preparation_retries_with_same_identity_and_explicit_flag(self):
        real=self.respond
        def fail(tool,args):
            if tool=='lh_job_prepare' and not args.get('retry_failed'):
                return dict(operation_id=args['operation_id'],state='FAILED',retryable=True)
            return real(tool,args)
        self.handler=fail
        first=self.perform('prepare');second=self.perform('prepare',retry_failed=True)
        a,b=[self.store.get_action(x)['payload'] for x in (first,second)]
        self.assertEqual(a,{k:v for k,v in b.items() if k!='retry_failed'})
        self.perform('submit')
        self.assertEqual(self.store.get_run('example')['counters']['attempts'],1)

    def test_lost_response_keeps_original_task_and_query_remains_available(self):
        self.perform('prepare')
        real=self.respond
        self.handler=lambda tool,args: None if tool=='lh_job_submit' else real(tool,args)
        action=self.perform('submit')  # CLI reports IO_UNCERTAIN with confirmed local EOF.
        self.assertEqual(self.store.get_action(action)['response']['remote_error'],'IO_UNCERTAIN')
        self.perform('query')
        with self.assertRaises(ControlError):self.adapter.perform(action)
        self.assertEqual(len([r for r in self.requests if r['tool']=='lh_job_submit']),1)

    def test_response_recording_failure_reconciles_without_cli_reinvoke(self):
        action=self.queue('prepare');real=self.store.execute
        def fail(request,**kwargs):
            if request['operation']=='respond':raise ControlError('STORAGE_ERROR','synthetic write failure')
            return real(request,**kwargs)
        with patch.object(self.store,'execute',side_effect=fail), self.assertRaises(ControlError):self.adapter.perform(action)
        count=len(self.requests)
        self.adapter.reconcile(action)
        self.adapter.reconcile(action)
        self.assertEqual(len(self.requests),count)
        self.assertIsNotNone(self.store.get_run('example')['attempt']['prepared_request'])

    def interrupted_action(self, kind, operation='respond'):
        action = self.queue(kind)
        real = self.store.execute
        def fail(request, **kwargs):
            if request['operation'] == operation:
                raise ControlError('STORAGE_ERROR', 'Synthetic interruption before local recording')
            return real(request, **kwargs)
        with patch.object(self.store, 'execute', side_effect=fail), self.assertRaises(ControlError) as failed:
            self.adapter.perform(action)
        self.assertEqual(failed.exception.code, 'STORAGE_ERROR')
        self.assertEqual(self.store.get_action(action)['state'], 'MAY_HAVE_RUN')
        return action

    def test_no_start_marker_cannot_refund_a_dispatched_submission(self):
        self.perform('prepare')
        action = self.interrupted_action('submit')
        before = self.store.recover('example')
        marker = self.adapter.calls.root/action/'not-started.json'
        publish(marker, model.canonical(dict(call_id=action, error='FileNotFoundError')))
        with self.assertRaises(ControlError):
            self.adapter.reconcile(action)
        self.assertEqual(self.store.recover('example'), before)
        self.assertEqual(before['next_step'], 'QUERY_ORIGINAL_TASK')
        self.assertEqual(before['run']['counters']['attempts'], 1)
        with self.assertRaises(ControlError):
            self.queue('submit')
        marker.unlink()
        saved = self.adapter.reconcile(action)
        self.assertEqual(saved['response']['observation']['remote_state'], 'RUNNING')
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_interrupted_no_start_requires_original_proof_before_refund(self):
        self.perform('prepare')
        real = CliCalls.run
        def missing(calls, argv, **kwargs):
            if 'lh_job_submit' in argv:
                return calls.not_started(kwargs['call_id'], argv, kwargs['binding'], 'FileNotFoundError')
            return real(calls, argv, **kwargs)
        with patch.object(CliCalls, 'run', missing):
            action = self.interrupted_action('submit', 'not_started')
        before = self.store.recover('example')
        marker = self.adapter.calls.root/action/'not-started.json'
        original = response_json(retained(marker))
        for change in (dict(call_id='other'), dict(error=False), dict(error=''), dict(extra=1)):
            with self.subTest(change=change):
                marker.write_bytes(model.canonical(dict(original, **change)))
                with self.assertRaises(ControlError):
                    self.adapter.reconcile(action)
                self.assertEqual(self.store.recover('example'), before)
        marker.write_bytes(model.canonical(original))
        for _ in range(2):
            self.assertEqual(self.adapter.reconcile(action)['state'], 'NOT_SENT')
        self.assertEqual(self.store.get_run('example')['counters']['attempts'], 0)
        self.perform('submit')
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_identical_queries_cannot_exchange_retained_results(self):
        from control_production_plane.knowledge import feedback_material
        self.perform('prepare')
        self.perform('submit')
        first = self.interrupted_action('query')
        self.status = dict(operation_id=self.request['operation_id'], request_digest=self.request['request_digest'],
            lifecycle='TERMINAL', phase='EXITED', outcome='SUCCEEDED', evidence='SEALED',
            exit_proof=dict(future_start_blocked=True, tree_exited=True, writers_stopped=True),
            seal_refs=[dict(seal_id='job-seal', seal_sha256='a'*64)])
        second = self.interrupted_action('query')
        before = self.store.recover('example')
        calls = len(self.requests)
        one, two = (self.adapter.calls.root/k for k in (first, second))
        self.assertEqual(response_json(retained(one/'intent.json'))['argv'],
                         response_json(retained(two/'intent.json'))['argv'])
        originals = {name:retained(one/name) for name in ('stdout', 'result.json')}
        for name in originals:
            (one/name).write_bytes(retained(two/name))
        with self.assertRaises(ControlError) as failed:
            self.adapter.reconcile(first)
        self.assertEqual(failed.exception.code, 'IDENTITY_CONFLICT')
        self.assertEqual(self.store.recover('example'), before)
        usage = dict(consumer_ref='demo:p', task_ref='demo:task', context={})
        def outcome():
            return feedback_material(self.store.identity['store_id'], self.store.get_run('example'),
                                     usage, 'synthetic')['claimed_outcome']
        self.assertEqual(outcome(), 'UNKNOWN')
        for name, raw in originals.items():
            (one/name).write_bytes(raw)
        for action, expected in ((first, 'UNKNOWN'), (second, 'SUCCEEDED')):
            result = self.adapter.reconcile(action)
            self.assertEqual(result['response']['observation']['evidence_ref'], 'cli:' + action)
            self.assertEqual(outcome(), expected)
        self.assertEqual(len(self.requests), calls)

    def test_local_reconciliation_requires_exact_retained_metadata(self):
        action = self.interrupted_action('prepare')
        directory = self.adapter.calls.root/action
        before = self.store.get_action(action)
        for name, changes in (
                ('intent', [dict(call_id='other'), dict(argv=['/other'])]),
                ('endpoint', [dict(call_id='other'), dict(socket_identity=[]), dict(socket_identity=[True, 1])]),
                ('result', [dict(exit_code=False), dict(exit_code=0.0), dict(call_closed=1)])):
            path = directory/(name+'.json')
            original = retained(path)
            for change in changes:
                with self.subTest(name=name, change=change):
                    path.write_bytes(model.canonical(dict(response_json(original), **change)))
                    with self.assertRaises(ControlError):
                        self.adapter.reconcile(action)
                    self.assertEqual(self.store.get_action(action), before)
            path.write_bytes(original)
        endpoint = directory/'endpoint.json'
        # Historical records have no call ID in the socket observation.
        saved = response_json(retained(endpoint))
        saved.pop('call_id', None)
        endpoint.write_bytes(model.canonical(saved))
        self.assertEqual(self.adapter.reconcile(action)['response']['state'], 'READY')

    def test_damaged_exit_record_leaves_the_original_call_open(self):
        action = self.queue('prepare')
        real = self.adapter.calls.run
        original = None
        def damaged(argv, **kwargs):
            nonlocal original
            result = real(argv, **kwargs)
            if kwargs.get('call_id') == action:
                path = self.adapter.calls.root/action/'result.json'
                original = retained(path)
                path.write_bytes(model.canonical(dict(result, call_id='other')))
            return result
        with patch.object(self.adapter.calls, 'run', side_effect=damaged), self.assertRaises(ControlError) as error:
            self.adapter.perform(action)
        self.assertEqual(error.exception.code, 'CALL_UNKNOWN')
        self.assertTrue(error.exception.dispatch_recorded)
        self.assertFalse(self.store.get_action(action)['call_closed'])
        self.assertIsNone(self.store.get_run('example')['attempt']['prepared_request'])
        directory = self.adapter.calls.root/action
        (directory/'result.json').write_bytes(original)
        recovered = self.adapter.reconcile(action)
        self.assertTrue(recovered['call_closed'])
        self.assertEqual(recovered['response']['state'], 'READY')
        self.assertEqual(sum(r['tool']=='lh_job_prepare' for r in self.requests), 1)

    def test_saved_status_survives_observe_failure_and_blocks_non_acceptance(self):
        self.perform('prepare')
        real = self.respond
        self.handler = lambda tool, args: None if tool == 'lh_job_submit' else real(tool, args)
        submit = self.perform('submit')
        query = self.queue('query')
        with patch.object(self.adapter, '_observe', side_effect=ControlError('STORAGE_ERROR', 'Synthetic observe commit failure')):
            with self.assertRaises(ControlError):
                self.adapter.perform(query)
        before = self.store.get_run('example'); original = self.store.get_action(submit)
        self.assertIsNone(before['attempt']['observation'])
        self.assertEqual(self.store.get_action(query)['response']['observation']['remote_state'], 'RUNNING')
        raw = self.adapter.calls.read(query); calls = len(self.requests)
        proof = dict(action_id=submit, operation_id=before['attempt']['operation_id'],
                     request_digest=before['attempt']['prepared_request']['request_digest'], evidence_ref='demo:contradictory-proof')
        with self.assertRaises(ControlError):
            self.store.execute(command('confirm_not_accepted', proof))
        self.assertEqual(self.store.get_run('example'), before)
        self.assertEqual(self.store.get_action(submit), original)
        self.adapter.reconcile(query)
        self.assertEqual(len(self.requests), calls)
        self.assertEqual(self.adapter.calls.read(query), raw)
        self.assertEqual(self.store.get_run('example')['attempt']['observation']['remote_state'], 'RUNNING')
        self.assertEqual(sum(r['tool'] == 'lh_job_submit' for r in self.requests), 1)

    def missing_status(self, tool, args):
        if tool == 'lh_job_status':
            return dict(error=dict(code='NOT_FOUND', message='Synthetic missing operation'))
        return self.respond(tool, args)

    def unconfirmed_submit(self):
        self.handler = lambda tool, args: None if tool == 'lh_job_submit' else self.respond(tool, args)
        action = self.perform('submit')
        self.assertEqual(self.store.get_action(action)['response']['remote_error'], 'IO_UNCERTAIN')
        self.handler = self.respond
        return dict(action_id=action, operation_id=self.request['operation_id'],
                    request_digest=self.request['request_digest'], evidence_ref='demo:independent-proof')

    def failed_status(self, request):
        return dict(operation_id=request['operation_id'], request_digest=request['request_digest'],
            lifecycle='TERMINAL', outcome='FAILED', phase='EXITED', evidence='STAGING',
            exit_proof=dict(future_start_blocked=True, tree_exited=True, writers_stopped=True))

    def delayed_status(self):
        action = self.queue('query')
        with patch.object(self.adapter, '_summary', side_effect=ControlError('STORAGE_ERROR', 'Read gap')):
            with self.assertRaises(ControlError) as raised:
                self.adapter.perform(action)
        self.assertEqual(raised.exception.code, 'CALL_UNKNOWN')
        self.assertTrue(self.store.get_action(action)['call_closed'])
        return action

    def check_delayed_status(self, *, first=False, refresh=False, running=False):
        self.perform('prepare')
        if not first:
            proof = self.unconfirmed_submit()
        original = self.request['request_digest']
        if not running:
            self.status = self.failed_status(self.request)
        earlier = self.delayed_status()
        later = self.queue('query')
        if not first:
            self.store.execute(command('confirm_not_accepted', proof))
        if refresh:
            self.perform('prepare')
            self.assertNotEqual(original, self.request['request_digest'])
            del self.status
        self.unconfirmed_submit()
        before = self.store.get_run('example')
        calls = len(self.requests)
        saved = self.adapter.reconcile(earlier)
        self.assertEqual(saved['response']['observation']['request_digest'], original)
        self.assertEqual(self.adapter.reconcile(earlier), saved)
        self.assertEqual(len(self.requests), calls)
        self.assertEqual(self.store.get_run('example'), before)
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        with self.assertRaises(ControlError):
            self.store.execute(command('revise', dict(run_id='example', expected_revision=1, plan=before['plan'])))
        # Queued before submit, but actually dispatched afterwards.
        self.adapter.perform(later)
        current = self.store.get_run('example')['attempt']['observation']
        self.assertEqual(current['evidence_ref'], 'cli:' + later)
        self.assertEqual(current['request_digest'], self.request['request_digest'])

    def test_delayed_exit_before_first_submit_is_history_only(self):
        self.check_delayed_status(first=True)

    def test_delayed_exit_does_not_confirm_identical_resubmission(self):
        self.check_delayed_status()

    def test_delayed_running_does_not_describe_identical_resubmission(self):
        self.check_delayed_status(running=True)

    def test_delayed_exit_retains_original_digest_after_changed_resubmission(self):
        self.check_delayed_status(refresh=True)

    def test_late_running_after_new_ready_holds_retry_until_original_exit(self):
        self.perform('prepare')
        proof = self.unconfirmed_submit()
        query = self.delayed_status()
        self.store.execute(command('confirm_not_accepted', proof))
        self.perform('prepare')
        self.assertNotEqual(self.request['request_digest'], proof['request_digest'])
        retry = self.queue('submit')
        before = self.store.get_run('example')
        self.adapter.reconcile(query)
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        with self.assertRaises(ControlError) as blocked:
            self.adapter.perform(retry)
        self.assertEqual(blocked.exception.code, 'CONFLICT')
        self.assertEqual(self.store.get_action(retry)['state'], 'QUEUED')
        self.assertEqual(self.store.get_run('example'), before)
        self.status = self.failed_status(proof)
        exit_query = self.perform('query')
        self.assertEqual(self.store.get_action(exit_query)['response']['observation']['request_digest'],
                         proof['request_digest'])
        self.assertEqual(self.store.recover('example')['next_step'], 'REVIEW_OBSERVED_RESULT')
        with self.assertRaises(ControlError):
            self.queue('submit')
        self.assertEqual(sum(r['tool'] == 'lh_job_submit' for r in self.requests), 1)
        self.assertEqual(self.store.get_run('example')['counters']['attempts'], 0)

    def test_new_ready_digest_cannot_prove_exit_of_previous_submission(self):
        self.perform('prepare')
        proof = self.unconfirmed_submit()
        self.store.execute(command('confirm_not_accepted', proof))
        self.perform('prepare')
        self.assertNotEqual(self.request['request_digest'], proof['request_digest'])
        self.status = self.failed_status(self.request)
        query = self.queue('query')
        with self.assertRaises(ControlError) as failed:
            self.adapter.perform(query)
        self.assertEqual(failed.exception.code, 'CALL_UNKNOWN')
        count = len(self.requests)
        with self.assertRaises(ControlError) as mismatch:
            self.adapter.reconcile(query)
        self.assertEqual(mismatch.exception.code, 'IDENTITY_CONFLICT')
        self.assertEqual(len(self.requests), count)
        self.assertNotIn('observation', self.store.get_action(query)['response'])
        self.assertEqual(self.store.get_run('example')['counters']['attempts'], 0)

    def test_query_queued_before_identical_resubmission_can_confirm_later_dispatch(self):
        self.perform('prepare')
        proof = self.unconfirmed_submit()
        query = self.queue('query')
        self.store.execute(command('confirm_not_accepted', proof))
        self.unconfirmed_submit()
        self.status = self.failed_status(proof)
        self.adapter.perform(query)
        self.assertEqual(self.store.get_run('example')['attempt']['observation']['evidence_ref'], 'cli:' + query)
        self.assertEqual(self.store.recover('example')['next_step'], 'REVIEW_OBSERVED_RESULT')
        self.store.execute(command('revise', dict(run_id='example', expected_revision=1, plan=self.spec['plan'])))
        self.assertEqual(self.store.get_run('example')['revision'], 2)

    def test_query_before_submit_cannot_become_an_observation_after_submit(self):
        self.perform('prepare')
        self.handler = self.missing_status
        early = self.perform('query')
        self.assertEqual(self.store.get_action(early)['response']['remote_error'], 'NOT_FOUND')
        self.handler = self.respond
        self.perform('submit')
        before = self.store.get_run('example')
        count = len(self.requests)
        self.adapter.reconcile(early)
        self.assertEqual(self.store.get_run('example'), before)
        self.assertEqual(len(self.requests), count)

    def test_query_dispatch_order_survives_same_request_resubmission(self):
        self.perform('prepare')
        proof = self.unconfirmed_submit()
        # Queue both before the second submission. Only one actually runs before it.
        later = self.queue('query')
        self.handler = self.missing_status
        with patch.object(self.adapter, '_observe', side_effect=ControlError('STORAGE_ERROR', 'Delayed observation')):
            earlier = self.queue('query')
            with self.assertRaises(ControlError):
                self.adapter.perform(earlier)
        self.store.execute(command('confirm_not_accepted', proof))
        self.unconfirmed_submit()
        state = self.store.get_run('example')
        self.assertIsNone(state['attempt']['observation'])
        self.adapter.reconcile(earlier)
        self.assertEqual(self.store.get_run('example'), state)
        self.handler = self.missing_status
        self.adapter.perform(later)
        observed = self.store.get_run('example')['attempt']['observation']
        self.assertEqual(observed['evidence_ref'], 'cli:' + later)
        self.assertEqual(observed['remote_state'], 'NOT_FOUND')
        self.assertEqual(observed['request_digest'], proof['request_digest'])

    def test_new_request_does_not_inherit_a_previous_missing_observation(self):
        from control_production_plane.knowledge import feedback_material
        self.perform('prepare')
        proof = self.unconfirmed_submit()
        self.handler = self.missing_status
        query = self.perform('query')
        original = self.store.get_run('example')['attempt']['observation']
        self.assertEqual(original['evidence_ref'], 'cli:' + query)
        self.store.execute(command('confirm_not_accepted', proof))
        self.perform('prepare')
        self.assertNotEqual(self.request['request_digest'], proof['request_digest'])
        self.unconfirmed_submit()
        before = self.store.get_run('example')
        self.assertIsNone(before['attempt']['observation'])
        usage = dict(consumer_ref='demo:p', task_ref='demo:task', context={})
        material = feedback_material(self.store.identity['store_id'], before, usage, 'synthetic')
        self.assertEqual(material['claimed_outcome'], 'UNKNOWN')
        self.assertIsNone(json.loads(material['text'])['observation'])
        self.adapter.reconcile(query)
        self.assertEqual(self.store.get_run('example'), before)
        # The old observation and its receipt are still available as history.
        receipt = self.store.execute(command('observe', original, 'observe:' + query))
        self.assertTrue(receipt['replayed'])
        self.assertEqual(self.store.get_run('example'), before)

    def test_query_observation_race_rechecks_dispatch_in_write_transaction(self):
        self.perform('prepare')
        proof = self.unconfirmed_submit()
        self.handler = self.missing_status
        action = self.queue('query')
        original = self.store.execute
        def interleave(request, **kwargs):
            if request['operation'] == 'observe' and request['request_id'] == 'observe:' + action:
                original(command('confirm_not_accepted', proof))
                self.unconfirmed_submit()
            return original(request, **kwargs)
        with patch.object(self.store, 'execute', side_effect=interleave):
            self.adapter.perform(action)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 2)
        self.assertIsNone(self.store.get_run('example')['attempt']['observation'])
        self.assertEqual(self.store.get_action(action)['response']['remote_error'], 'NOT_FOUND')

    def test_delayed_missing_query_preserves_newer_execution_observation(self):
        self.perform('prepare')
        self.unconfirmed_submit()
        self.handler = self.missing_status
        query = self.interrupted_action('query')
        self.handler = self.respond
        current = self.perform('query')
        state = self.store.get_run('example')
        self.assertEqual(state['attempt']['observation']['evidence_ref'], 'cli:' + current)
        self.assertEqual(self.adapter.reconcile(query)['response']['remote_error'], 'NOT_FOUND')
        self.assertEqual(self.store.get_run('example'), state)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_late_running_response_after_release_blocks_queued_retry(self):
        self.perform('prepare')
        proof = self.unconfirmed_submit()
        query = self.queue('query')
        with patch.object(self.adapter, '_summary', side_effect=ControlError('STORAGE_ERROR', 'Synthetic read gap')):
            with self.assertRaises(ControlError):
                self.adapter.perform(query)
        self.assertTrue(self.store.get_action(query)['call_closed'])
        self.store.execute(command('confirm_not_accepted', proof))
        retry = self.queue('submit')
        self.adapter.reconcile(query)
        self.assertEqual(self.store.get_action(query)['response']['observation']['remote_state'], 'RUNNING')
        before = self.store.get_run('example')
        with self.assertRaises(ControlError):
            self.adapter.perform(retry)
        self.assertEqual(self.store.get_action(retry)['state'], 'QUEUED')
        self.assertEqual(self.store.get_run('example'), before)
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)
        for kind in ('prepare', 'submit'):
            with self.subTest(kind=kind), self.assertRaises(ControlError):
                self.queue(kind)
        with self.assertRaises(ControlError):
            self.store.execute(command('revise', dict(run_id='example', expected_revision=1, plan=before['plan'])))
        self.perform('query')

    def late_status(self, kind, *, unrecorded=True, wrong=None, revise_twice=False):
        self.perform('prepare')
        if kind == 'query':
            self.perform('submit')
        action = self.queue(kind)
        real_handler = self.handler
        if wrong:
            def malformed(tool, args):
                value = real_handler(tool, args)
                if tool == {'submit': 'lh_job_submit', 'query': 'lh_job_status'}[kind]:
                    value = dict(value, **wrong)
                return value
            self.handler = malformed
            with self.assertRaises(ControlError):
                self.adapter.perform(action)
            self.handler = real_handler
        elif unrecorded:
            # Complete CLI bytes survive a local conversion/read failure.
            with patch.object(self.adapter, '_summary', side_effect=ControlError('STORAGE_ERROR', 'Synthetic local read failure')):
                with self.assertRaises(ControlError):
                    self.adapter.perform(action)
        else:
            self.adapter.perform(action)
        self.assertTrue(self.store.get_action(action)['call_closed'])
        if unrecorded or wrong:
            self.assertIn('transport_error', self.store.get_action(action)['response'])
        self.status = dict(operation_id=self.request['operation_id'], request_digest=self.request['request_digest'],
            lifecycle='TERMINAL', outcome='FAILED', phase='EXITED', evidence='STAGING',
            exit_proof=dict(future_start_blocked=True, tree_exited=True, writers_stopped=True))
        self.perform('query')
        plan = dict(self.spec['plan'], content="print('revised')\n")
        self.store.execute(command('revise', dict(run_id='example', expected_revision=1, plan=plan)))
        original = self.store.get_revision('example', 1)
        if revise_twice:
            self.store.execute(command('revise', dict(run_id='example', expected_revision=2, plan=plan)))
        del self.status
        self.perform('prepare'); self.perform('submit')
        return action, original

    def check_late_status(self, action, original):
        current = self.store.get_run('example'); calls = len(self.requests)
        raw = self.adapter.calls.read(action)
        recovered = self.adapter.reconcile(action)
        def event_history():
            result = []
            while True:
                page = self.store.events('example', after=result[-1]['sequence'] if result else 0)
                if not page:
                    return result
                result.extend(page)
        events = event_history()
        self.adapter.reconcile(action)
        self.assertEqual(recovered['response']['observation']['operation_id'], original['attempt']['operation_id'])
        self.assertEqual(recovered['response']['observation']['remote_state'], 'RUNNING')
        self.assertEqual(recovered['response']['observation']['request_digest'], original['attempt']['prepared_request']['request_digest'])
        self.assertEqual(self.store.get_run('example'), current)
        self.assertEqual(self.store.get_revision('example', 1), original)
        self.assertEqual(self.adapter.calls.read(action), raw)
        self.assertEqual(len(self.requests), calls)
        self.assertEqual(event_history(), events)

    def test_late_running_reconciliation_allows_only_original_status_query(self):
        self.perform('prepare')
        self.perform('submit')
        running = self.respond('lh_job_status', dict(operation_id=self.request['operation_id']))
        complete = dict(running, lifecycle='TERMINAL', phase='EXITED', outcome='FAILED',
                        exit_proof=dict(future_start_blocked=True, tree_exited=True, writers_stopped=True))
        self.status = complete
        self.perform('query')
        self.status = running
        gap = self.queue('query')
        with patch.object(self.adapter, '_summary', side_effect=ControlError('STORAGE_ERROR', 'Lost local read')):
            with self.assertRaises(ControlError):
                self.adapter.perform(gap)
        self.assertTrue(self.store.get_action(gap)['call_closed'])
        self.store.execute(command('revise', dict(run_id='example', expected_revision=1, plan=self.spec['plan'])))
        old = self.store.get_revision('example', 1)
        self.perform('prepare')
        submit = self.queue('submit')
        self.adapter.reconcile(gap)
        del self.status
        with self.assertRaises(ControlError) as held:
            self.adapter.perform(submit)
        self.assertEqual(held.exception.code, 'PENDING')
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)
        self.assertEqual(self.store.get_action(submit)['state'], 'QUEUED')
        state = self.store.get_run('example')
        for status in (running, complete):
            self.status = status
            previous = len(self.requests)
            query = str(uuid.uuid4())
            self.store.execute(command('queue', dict(run_id='example', action_id=query,
                attempt_id=old['attempt']['attempt_id'], kind='query')))
            self.adapter.perform(query)
            self.assertEqual([r['arguments'] for r in self.requests[previous:] if r['tool']=='lh_job_status'],
                             [dict(operation_id=old['attempt']['operation_id'])])
            self.assertEqual(self.store.get_run('example')['attempt'], state['attempt'])
            self.assertEqual(self.store.get_revision('example', 1), old)
        self.assertEqual(self.store.get_run('example')['counters']['queries'], state['counters']['queries'] + 2)
        del self.status
        self.adapter.perform(submit)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 2)
        self.assertEqual(self.store.get_run('example')['attempt']['observation']['operation_id'],
                         state['attempt']['operation_id'])

    def test_old_query_response_reconciles_after_new_submission(self):
        self.check_late_status(*self.late_status('query', revise_twice=True))

    def test_old_submit_response_reconciles_after_new_submission(self):
        self.check_late_status(*self.late_status('submit'))

    def test_confirmed_old_status_reconcile_remains_idempotent(self):
        self.check_late_status(*self.late_status('query', unrecorded=False))

    def test_old_status_still_requires_original_request_identity(self):
        action, original = self.late_status('query', wrong={'request_digest': '0' * 64})
        current = self.store.get_run('example'); before = self.store.get_action(action); calls = len(self.requests)
        with self.assertRaises(ControlError) as error:
            self.adapter.reconcile(action)
        self.assertEqual(error.exception.code, 'IDENTITY_CONFLICT')
        self.assertEqual(self.store.get_action(action), before)
        self.assertEqual(self.store.get_run('example'), current)
        self.assertEqual(self.store.get_revision('example', 1), original)
        self.assertEqual(len(self.requests), calls)

    def make_sealed_status(self, *, extra_change=False):
        from local_hand_jobs.evidence import EvidenceStore,FrozenSnapshot,QuiescenceProof
        state=self.store.get_run('example');plan=state['plan'];operation=self.request['operation_id']
        workspace=dict(schema_version='lh-workspace-edit-v1',scope='TASK_OWNED_COPY',original_modified=False,
            read_back_verified=True,validation_succeeded=True,edited_file_unchanged_by_validation=True,
            source_ref=plan['source_ref'],source_commit=plan['source_commit'],relative_path=plan['relative_path'],validation_ref=plan['validation_ref'],
            before_sha256=plan['expected_sha256'],after_sha256=hashlib.sha256(plan['content'].encode()).hexdigest(),
            git_status=' M greeting.py\n'+(' M unexpected.py\n' if extra_change else ''))
        source=self.root/'sealed-source';source.mkdir(mode=0o700);(source/'business').mkdir(mode=0o700)
        files={'workspace-before.txt':self.original,'workspace-after.txt':plan['content'].encode(),
               'workspace-result.json':model.canonical(workspace),'workspace.patch':b'Synthetic patch\n','workspace-final.patch':b'Synthetic patch\n'}
        for name,raw in files.items():p=source/'business'/name;p.write_bytes(raw);p.chmod(0o600)
        registered={}
        snapshot=FrozenSnapshot(operation,7,source,tuple('business/'+name for name in files),
            QuiescenceProof('synthetic-owned-execution',7,True,True,True,True),{'request_digest':self.request['request_digest']},
            broker_events=({'seq':7,'namespace':'job','id':operation,'kind':'EXECUTION_EXIT',
                            'observed_at':1,'data_json':'{"outcome":"SUCCEEDED"}'},))
        self.snapshot = snapshot
        self.evidence_store=EvidenceStore(self.root/'sealed-store',snapshot_provider=lambda _:self.snapshot,
            register_seal=lambda r:registered.update({r['seal_id']:r['seal_sha256']}),
            is_registered=lambda name,digest:registered.get(name)==digest,authorize=lambda principal,op:None)
        self.evidence_store.seal(operation)
        descriptor=self.evidence_store.manifest(operation,principal='reader')['artifacts'][0]
        self.status=dict(operation_id=operation,request_digest=self.request['request_digest'],lifecycle='TERMINAL',phase='EXITED',outcome='SUCCEEDED',evidence='SEALED',observed_at=1.25,
            exit_proof=dict(future_start_blocked=True,tree_exited=True,writers_stopped=True,collectors_stopped=True,effects_checked=True),
            seal_refs=[{k:descriptor[k] for k in ('seal_id','seal_sha256')}])

    def sealed(self, *, extra_change=False):
        self.perform('prepare');self.perform('submit')
        self.make_sealed_status(extra_change=extra_change)
        action=self.perform('query')
        evidence=self.adapter.download(action,self.root/'download')
        archive_command = getattr(self, 'archive_command', [sys.executable,'-I','-B','-m','local_hand_jobs.artifact_archive'])
        self.artifacts=ArtifactAdapter(self.store,archive_command,self.root/'archive',self.root/'artifacts')
        archived=self.artifacts.archive('example',evidence)
        return evidence,archived

    def check_terminal_disagreement(self, **changes):
        _, archived = self.sealed()
        original = self.status
        def read(name):
            self.artifacts.read('example', artifact_id=archived['artifact_id'], version_id=archived['version_id'],
                                output=self.root/name)
        def conflict():
            self.status = dict(original, **changes)
            action = self.queue('query')
            with self.assertRaises(ControlError) as error:
                self.adapter.perform(action)
            self.assertEqual(error.exception.code, 'CONFLICT')
            self.assertTrue(self.store.get_action(action)['call_closed'])
            self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
            self.status = original
        conflict()
        with self.assertRaises(ControlError):
            read('held')
        self.assertNotIn('candidate', self.store.get_run('example')['attempt'])
        self.perform('query')
        read('verified')
        candidate = self.store.get_run('example')['attempt']['candidate']
        decision = command('decide', dict(run_id='example', attempt_id=candidate['attempt_id'],
            candidate_digest=model.digest(candidate), actor='demo:reviewer', decision='ACCEPT', reason='Synthetic review',
            checks=[dict(condition=c, passed=True, evidence_ref='demo:review') for c in self.spec['goal']['acceptance']]))
        conflict()
        with self.assertRaises(ControlError) as pending:
            self.store.execute(decision)
        self.assertEqual(pending.exception.code, 'PENDING')
        self.assertNotIn('decision', self.store.get_run('example')['attempt'])
        self.perform('query')
        saved = self.store.execute(decision)
        conflict()
        self.assertEqual(self.store.execute(decision)['receipt'], saved['receipt'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_later_failed_job_blocks_new_candidate_and_acceptance(self):
        self.check_terminal_disagreement(outcome='FAILED', evidence='STAGING', seal_refs=[])

    def test_later_unsealed_response_cannot_authorize_acceptance(self):
        self.check_terminal_disagreement(evidence='STAGING', seal_refs=[])

    def test_success_requires_recheck_if_a_later_query_reports_running(self):
        _, archived = self.sealed()
        success = self.status
        def conflict():
            del self.status
            action = self.queue('query')
            with self.assertRaises(ControlError) as failed:
                self.adapter.perform(action)
            self.assertEqual(failed.exception.code, 'CONFLICT')
            self.assertEqual(self.store.get_action(action)['response']['observation']['remote_state'], 'RUNNING')
            self.status = success
        def read(name):
            self.artifacts.read('example', artifact_id=archived['artifact_id'], version_id=archived['version_id'],
                                output=self.root/name)
        conflict()
        with self.assertRaises(ControlError):
            read('held-read')
        self.assertNotIn('candidate', self.store.get_run('example')['attempt'])
        self.perform('query')
        read('confirmed-read')
        candidate = self.store.get_run('example')['attempt']['candidate']
        decision = command('decide', dict(run_id='example', attempt_id=candidate['attempt_id'],
            candidate_digest=model.digest(candidate), actor='demo:reviewer', decision='ACCEPT', reason='Synthetic review',
            checks=[dict(condition=c, passed=True, evidence_ref='demo:review') for c in self.spec['goal']['acceptance']]))
        conflict()
        with self.assertRaises(ControlError):
            self.store.execute(decision)
        self.assertNotIn('decision', self.store.get_run('example')['attempt'])
        self.perform('query')
        saved = self.store.execute(decision)
        conflict()
        self.assertEqual(self.store.execute(decision)['receipt'], saved['receipt'])
        self.assertEqual(self.store.get_run('example')['attempt']['decision']['decision'], 'ACCEPT')
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_candidate_and_acceptance_recheck_later_terminal_exit(self):
        _, archived = self.sealed()
        def read(name):
            self.artifacts.read('example', artifact_id=archived['artifact_id'], version_id=archived['version_id'],
                                output=self.root/name)
        def unconfirmed():
            # The public P adapter contract records the reply before observe.
            # Preserve the same outcome and seal, changing only exit certainty.
            first = self.store.get_run('example')['attempt']['observation']
            action = self.queue('query')
            later = dict(first, exited=False, evidence_ref='cli:' + action)
            self.store.perform(action, self.spec['binding'], lambda p: dict(call_closed=True,
                response=dict(observation=later, call_id=action, response_sha256='b'*64)))
        unconfirmed()
        with self.assertRaises(ControlError) as held:
            read('held')
        self.assertEqual(held.exception.code, 'NOT_READY')
        self.assertNotIn('candidate', self.store.get_run('example')['attempt'])
        self.perform('query')
        read('confirmed')
        candidate = self.store.get_run('example')['attempt']['candidate']
        decision = command('decide', dict(run_id='example', attempt_id=candidate['attempt_id'],
            candidate_digest=model.digest(candidate), actor='demo:reviewer', decision='ACCEPT', reason='Verified',
            checks=[dict(condition=c, passed=True, evidence_ref='demo:review') for c in self.spec['goal']['acceptance']]))
        unconfirmed()
        with self.assertRaises(ControlError) as blocked:
            self.store.execute(decision)
        self.assertEqual(blocked.exception.code, 'PENDING')
        self.assertNotIn('decision', self.store.get_run('example')['attempt'])
        self.perform('query')
        saved = self.store.execute(decision)
        unconfirmed()
        self.assertEqual(self.store.execute(decision)['receipt'], saved['receipt'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_later_incomplete_exit_proof_blocks_revision_until_query(self):
        self.perform('prepare')
        self.perform('submit')
        proof = dict(future_start_blocked=True, tree_exited=True, writers_stopped=True, collectors_stopped=True)
        self.status = dict(operation_id=self.request['operation_id'], request_digest=self.request['request_digest'],
            lifecycle='TERMINAL', phase='EXITED', outcome='FAILED', evidence='STAGING', exit_proof=proof)
        self.perform('query')
        revise = command('revise', dict(run_id='example', expected_revision=1, plan=self.spec['plan']))
        for field in proof:
            before = self.store.get_run('example')['attempt']['observation']
            self.status['exit_proof'] = dict(proof, **{field: False})
            query = self.queue('query')
            with self.assertRaises(ControlError) as conflict:
                self.adapter.perform(query)
            self.assertEqual(conflict.exception.code, 'CONFLICT')
            self.assertFalse(self.store.get_action(query)['response']['observation']['exited'])
            self.assertEqual(self.store.get_run('example')['attempt']['observation'], before)
            self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
            with self.assertRaises(ControlError) as blocked:
                self.store.execute(revise)
            self.assertEqual(blocked.exception.code, 'PENDING')
            self.status['exit_proof'] = proof
            self.perform('query')
        self.store.execute(revise)
        self.assertEqual(self.store.get_run('example')['revision'], 2)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_earlier_query_exit_recovered_after_running_cannot_become_current(self):
        self.perform('prepare')
        self.perform('submit')
        self.status = dict(operation_id=self.request['operation_id'], request_digest=self.request['request_digest'],
            lifecycle='TERMINAL', phase='EXITED', outcome='FAILED', evidence='STAGING',
            exit_proof=dict(future_start_blocked=True, tree_exited=True, writers_stopped=True))
        old = self.interrupted_action('query')
        finished = self.status
        del self.status
        self.perform('query')
        before = self.store.get_run('example')
        count = len(self.requests)
        with self.assertRaises(ControlError):
            self.adapter.reconcile(old)
        self.assertEqual(self.store.get_run('example'), before)
        self.assertTrue(self.store.get_action(old)['response']['observation']['exited'])
        self.assertEqual(len(self.requests), count)
        self.status = finished
        self.perform('query')
        self.assertEqual(self.store.recover('example')['next_step'], 'REVIEW_OBSERVED_RESULT')

    def test_actual_ledger_archive_exact_readback_and_explicit_acceptance(self):
        evidence,archived=self.sealed()
        replay=self.artifacts.archive('example',evidence)
        self.assertEqual(replay,archived)
        read=self.artifacts.read('example',artifact_id=archived['artifact_id'],version_id=archived['version_id'],output=self.root/'readback')
        candidate=self.store.get_run('example')['attempt']['candidate']
        self.assertEqual(candidate['version_id'],archived['version_id'])
        self.assertNotIn('decision',self.store.get_run('example')['attempt'])
        decision=command('decide',dict(run_id='example',attempt_id=candidate['attempt_id'],candidate_digest=model.digest(candidate),
            actor='demo:reviewer',decision='ACCEPT',reason='Synthetic acceptance after reading exact bytes',
            checks=[dict(condition=self.spec['goal']['acceptance'][0],passed=True,evidence_ref='demo:readback')]))
        self.store.execute(decision);self.assertTrue(self.store.execute(decision)['replayed'])
        self.artifacts.read('example',artifact_id=archived['artifact_id'],version_id=archived['version_id'],output=self.root/'readback-again')
        self.assertEqual(self.store.get_run('example')['attempt']['candidate'],candidate)
        self.assertEqual(self.store.get_run('example')['attempt']['decision'],decision['body'])
        with self.assertRaises(ControlError):
            self.artifacts.read('example',artifact_id=archived['artifact_id'],version_id=archived['version_id'],output=self.root/'readback')
        changed=copy.deepcopy(read);changed['files']['evidence.zip']['sha256']='0'*64
        with self.assertRaises(ControlError):verify_readback(self.store.get_run('example'),changed,self.root/'readback',evidence)
        wrong=copy.deepcopy(self.store.get_run('example'));wrong['plan']['source_commit']='9'*40
        with self.assertRaises(ControlError):verify_readback(wrong,read,self.root/'readback',evidence)
        bad=copy.deepcopy(decision);bad['request_id']=str(uuid.uuid4());bad['body']['checks'][0]['passed']=False
        with self.assertRaises(ControlError):self.store.execute(bad)

    def test_restored_archive_reuses_old_receipt_and_accepts_new_task(self):
        import shutil
        import infra_artifact_ledger as ledger_api
        from infra_artifact_ledger import recovery
        from local_hand_jobs import artifact_archive as archive_api
        evidence, original = self.sealed()
        archive = self.root / 'archive'
        checkpoint = archive_api.recovery_checkpoint(archive)
        checkpoint_file = self.root / 'trusted-checkpoint.json'
        checkpoint_file.write_bytes(model.canonical(checkpoint))
        snapshots = self.root / 'snapshots'; snapshots.mkdir(mode=0o700)
        scratch = self.root / 'scratch'; scratch.mkdir(mode=0o700)
        snapshot = recovery.create(db=archive/'ledger.sqlite', output_root=snapshots,
            snapshot_id=uuid.uuid4().hex, source_commit='1'*40)['data']
        restored = self.root / 'restored'
        result = recovery.restore(snapshot=Path(snapshot['snapshot_path']), target_dir=restored,
            expected_manifest_sha256=snapshot['manifest_sha256'], scratch_parent=scratch)['data']
        retained_archive = self.root / 'retained-archive'
        archive.rename(retained_archive); shutil.copytree(retained_archive, archive)
        (archive/'ledger.sqlite').unlink(); shutil.copy2(restored/'ledger.sqlite', archive/'ledger.sqlite')
        def tree(root):
            return {str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in root.rglob('*') if p.is_file()}
        retained_files = tree(retained_archive)
        before = tree(archive)
        with self.assertRaises(ControlError): self.artifacts.resume('example')
        archive_api.bind_restored(archive, checkpoint_path=checkpoint_file,
            expected_checkpoint_sha256=checkpoint['checkpoint_sha256'],
            expected_database_sha256=result['database_sha256'])
        bound = tree(archive)
        self.assertEqual({p:bound[p] for p in before}, before)
        resumed = self.artifacts.resume('example')
        self.assertTrue(resumed['reused'])
        for key in ('artifact_id','version_id','recorded_at','files'):
            self.assertEqual(resumed[key], original[key])
        self.artifacts.read('example', artifact_id=resumed['artifact_id'],
            version_id=resumed['version_id'], output=self.root/'restored-old-read')
        self.assertEqual(tree(archive), bound)
        # A separate synthetic P run supplies a new task, not a relabelled old result.
        other = AdapterTests(); other.setUp(); self.addCleanup(other.doCleanups)
        new_evidence = other.unarchived_evidence()
        other.artifacts = ArtifactAdapter(other.store, self.artifacts.command, archive,
                                         other.root/'restored-artifacts')
        created = other.artifacts.archive('example', new_evidence)
        self.assertFalse(created['reused'])
        self.assertNotEqual(created['operation_id'], original['operation_id'])
        self.assertNotEqual(created['version_id'], original['version_id'])
        read = other.artifacts.read('example', artifact_id=created['artifact_id'],
            version_id=created['version_id'], output=other.root/'new-restored-read')
        self.assertTrue(read['content_verified'])
        self.assertEqual(other.store.get_run('example')['attempt']['candidate']['version_id'], created['version_id'])
        self.assertTrue(other.artifacts.resume('example')['reused'])
        with ledger_api.open(archive/'ledger.sqlite') as ledger:
            self.assertEqual(ledger.verify()['counts']['versions'], 2)
        self.assertEqual(tree(retained_archive), retained_files)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in other.requests), 1)

    def test_additional_validation_changes_cannot_become_candidate(self):
        _,archived=self.sealed(extra_change=True)
        with self.assertRaises(ControlError) as raised:
            self.artifacts.read('example',artifact_id=archived['artifact_id'],version_id=archived['version_id'],output=self.root/'rejected-readback')
        self.assertEqual(raised.exception.code,'CONFLICT')
        self.assertEqual(raised.exception.commit_state,'unknown')
        self.assertNotIn('candidate',self.store.get_run('example')['attempt'])
        self.assertTrue((self.root/'rejected-readback/evidence.zip').exists())

    def test_cancel_recording_and_readonly_query_during_pending_submit(self):
        self.perform('prepare')
        entered, release = threading.Event(), threading.Event()
        original = self.respond
        def waiting(tool,args):
            if tool == 'lh_job_submit':
                entered.set(); release.wait(1.5)
            return original(tool,args)
        self.handler = waiting
        action = self.queue('submit'); errors = []
        def perform():
            try: self.adapter.perform(action)
            except Exception as exc: errors.append(exc)
        worker = threading.Thread(target=perform);worker.start()
        try:
            self.assertTrue(entered.wait(3))
            self.store.execute(command('cancel',dict(run_id='example',reason='Cancel while CLI awaits response')))
            self.perform('query')
            self.perform('cancel')
            with self.assertRaises(ControlError): self.queue('submit')
        finally:
            release.set();worker.join(4)
        self.assertFalse(errors)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests),1)
        self.assertTrue(self.store.get_run('example')['cancel'])

    def test_controller_kill_retains_submission_and_allows_original_query(self):
        self.perform('prepare')
        action = self.queue('submit'); entered = threading.Event(); original = self.respond
        def waiting(tool,args):
            if tool == 'lh_job_submit': entered.set(); time.sleep(.5)
            return original(tool,args)
        self.handler = waiting
        config=self.root/'config.json';config.write_bytes(model.canonical(self.config));config.chmod(0o600)
        worker = subprocess.Popen([sys.executable,'-m','control_production_plane.cli','--store',str(self.root/'control'),
            'execute-action','--adapter',str(config),'--data',str(self.root/'executor'),'--action-id',action],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(entered.wait(4));worker.kill();worker.wait(timeout=3)
            self.assertFalse((self.adapter.calls.root/action/'result.json').exists())
            self.perform('query')
            with self.assertRaises(ControlError): self.adapter.perform(action)
            with self.assertRaises(ControlError): self.adapter.reconcile(action)
            self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests),1)
            self.assertTrue(self.store.recover('example')['pending_calls'])
        finally:
            if worker.poll() is None:worker.kill();worker.wait(timeout=3)

    def test_endpoint_loss_after_dispatch_is_proved_not_started(self):
        action=self.queue('prepare');original=self.adapter._endpoint;count=0
        def endpoint():
            nonlocal count
            count+=1
            if count==5:raise FileNotFoundError('Synthetic local endpoint loss')
            return original()
        with patch.object(self.adapter,'_endpoint',side_effect=endpoint), self.assertRaises(CallNotStarted):
            self.adapter.perform(action)
        self.assertEqual(self.store.get_action(action)['state'],'NOT_SENT')
        self.assertEqual(self.store.get_run('example')['counters']['actions'],0)
        self.assertFalse(any(r['tool']=='lh_job_prepare' for r in self.requests))
        self.adapter.reconcile(action)
        self.perform('prepare')

    def test_read_response_loss_keeps_output_and_reject_allows_revision(self):
        _,archived=self.sealed()
        original=self.artifacts.calls.read
        def lost(call_id,*args):
            if call_id.startswith('read-'):raise OSError('Synthetic response access failure')
            return original(call_id,*args)
        with patch.object(self.artifacts.calls,'read',side_effect=lost),self.assertRaises(OSError):
            self.artifacts.read('example',artifact_id=archived['artifact_id'],version_id=archived['version_id'],output=self.root/'lost-output')
        self.assertTrue((self.root/'lost-output/evidence.zip').exists())
        self.artifacts.read('example',artifact_id=archived['artifact_id'],version_id=archived['version_id'],output=self.root/'fresh-output')
        state=self.store.get_run('example');candidate=state['attempt']['candidate']
        base=dict(run_id='example',attempt_id=candidate['attempt_id'],candidate_digest=model.digest(candidate),actor='demo:reviewer',
            decision='REJECT',reason='Synthetic unmet requirement',checks=[dict(condition=c,passed=False,evidence_ref='demo:review') for c in state['goal']['acceptance']])
        for changed in (dict(base,attempt_id=str(uuid.uuid4())),dict(base,candidate_digest='0'*64),dict(base,checks=[]),dict(base,decision='ACCEPT')):
            with self.assertRaises(ControlError):self.store.execute(command('decide',changed))
        with self.assertRaises(ControlError):self.store.execute(command('revise',dict(run_id='example',expected_revision=1,plan=state['plan'])))
        self.store.execute(command('decide',base))
        revised=copy.deepcopy(state['plan']);revised['content']='Revised synthetic content'
        self.store.execute(command('revise',dict(run_id='example',expected_revision=1,plan=revised)))
        self.assertEqual(self.store.get_revision('example',1)['attempt']['decision'],base)
        self.assertNotIn('candidate',self.store.get_run('example')['attempt'])
        with self.assertRaises(ControlError):self.store.execute(command('decide',base))

    def test_archive_response_loss_resumes_original_write(self):
        # Lose the completed archive response after its actual Ledger write.
        original=ArtifactAdapter._call
        def lost(adapter,args,call_id,**kwargs):
            result=original(adapter,args,call_id,**kwargs)
            if args[0]=='archive':raise OSError('Synthetic lost receipt')
            return result
        with patch.object(ArtifactAdapter,'_call',lost),self.assertRaises(OSError):self.sealed()
        result=self.artifacts.resume('example')
        evidence=response_json(retained(self.artifacts.root/self.store.get_run('example')['attempt']['attempt_id']/'archive.json'))['evidence']
        replay=self.artifacts.archive('example',evidence)
        self.assertEqual((result['artifact_id'],result['version_id']),(replay['artifact_id'],replay['version_id']))
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests),1)

    def test_archive_nonstarted_cli_can_continue_without_replaying_business(self):
        original=CliCalls.run
        failed=False
        def missing(calls,argv,**kwargs):
            nonlocal failed
            if not failed and 'local_hand_jobs.artifact_archive' in argv:
                failed=True
                calls.not_started(kwargs['call_id'],argv,None,'SyntheticUnavailableExecutable')
            return original(calls,argv,**kwargs)
        with patch.object(CliCalls,'run',missing),self.assertRaises(CallNotStarted):self.sealed()
        state=self.store.get_run('example')
        evidence=response_json(retained(self.artifacts.root/state['attempt']['attempt_id']/'archive.json'))['evidence']
        first=self.artifacts.archive('example',evidence)
        second=self.artifacts.archive('example',evidence)
        self.assertEqual(first,second)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests),1)

    def test_no_start_marker_cannot_replay_a_completed_archive(self):
        evidence, archived = self.sealed()
        state = self.store.get_run('example')
        call = 'archive-' + state['attempt']['attempt_id']
        marker = self.artifacts.calls.root/call/'not-started.json'
        publish(marker, model.canonical(dict(call_id=call, error='FileNotFoundError')))
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(ControlError):
                self.artifacts.archive('example', evidence)
            run.assert_not_called()
            marker.unlink()
            self.assertEqual(self.artifacts.archive('example', evidence), archived)
            run.assert_not_called()
        self.assertEqual(self.store.get_run('example'), state)

    def matching_seals_across_submit(self):
        self.perform('prepare')
        self.make_sealed_status()
        old = self.delayed_status()
        self.unconfirmed_submit()
        self.adapter.reconcile(old)
        current = self.perform('query')
        self.assertEqual(self.adapter.calls.read(old), self.adapter.calls.read(current))
        return old, current

    def test_download_rejects_identical_sealed_status_from_before_submit(self):
        old, current = self.matching_seals_across_submit()
        count = len(self.requests)
        with self.assertRaises(ControlError) as rejected:
            self.adapter.download(old, self.root/'old')
        self.assertEqual(rejected.exception.code, 'CONFLICT')
        self.assertEqual(len(self.requests), count)
        self.assertFalse((self.root/'old').exists())
        self.adapter.download(current, self.root/'fresh')

    def test_new_archive_rechecks_submission_even_with_identical_seal(self):
        old, current = self.matching_seals_across_submit()
        evidence = self.adapter.download(current, self.root/'fresh')
        path = self.root/'fresh'/'binding.json'
        raw = retained(path)
        path.write_bytes(model.canonical(dict(response_json(raw), action_id=old)))
        artifacts = ArtifactAdapter(self.store, [sys.executable, '-I', '-B', '-m', 'local_hand_jobs.artifact_archive'],
                                    self.root/'archive', self.root/'artifacts')
        with patch.object(artifacts.calls, 'run', wraps=artifacts.calls.run) as invoke:
            with self.assertRaises(ControlError) as rejected:
                artifacts.archive('example', evidence)
            self.assertEqual(rejected.exception.code, 'IDENTITY_CONFLICT')
            invoke.assert_not_called()
        path.write_bytes(raw)
        self.assertTrue(artifacts.archive('example', evidence)['content_verified'])

    def test_download_rejects_result_from_another_call_even_for_identical_bytes(self):
        evidence = self.unarchived_evidence()
        action = response_json(retained(self.root/'download'/'binding.json'))['action_id']
        other = self.perform('query')
        self.assertEqual(self.adapter.calls.read(action), self.adapter.calls.read(other))
        path = self.adapter.calls.root/action/'result.json'
        original = retained(path)
        path.write_bytes(retained(self.adapter.calls.root/other/'result.json'))
        count = len(self.requests)
        with self.assertRaises(ControlError):
            self.adapter.download(action, self.root/'wrong')
        self.assertEqual(len(self.requests), count)
        self.assertFalse((self.root/'wrong').exists())
        path.write_bytes(original)
        self.assertEqual(self.adapter.download(action, self.root/'fresh')['seal'], evidence['seal'])

    def test_archive_completed_input_failure_can_continue_with_original_inputs(self):
        original = CliCalls.run
        def invalid_input(calls, argv, **kwargs):
            if 'local_hand_jobs.artifact_archive' not in argv:
                return original(calls, argv, **kwargs)
            path = Path(argv[argv.index('--evidence-dir') + 1])/'evidence.zip'
            saved = path.with_name('temporarily-unavailable.zip')
            path.rename(saved)
            try:
                return original(calls, argv, **kwargs)
            finally:
                saved.rename(path)
        with patch.object(CliCalls, 'run', invalid_input), self.assertRaises(ControlError) as failed:
            self.sealed()
        self.assertEqual(failed.exception.code, 'ARCHIVE_ERROR')
        state = self.store.get_run('example')
        call_id = 'archive-' + state['attempt']['attempt_id']
        directory = self.artifacts.calls.root/call_id
        retained_failure = {p.name:p.read_bytes() for p in directory.iterdir()}
        result = response_json(retained(directory/'result.json'))
        self.assertTrue(result['call_closed'])
        self.assertEqual(result['exit_code'], 1)
        self.assertFalse(Path(self.artifacts.archive_store).exists())
        evidence = response_json(retained(self.artifacts.root/state['attempt']['attempt_id']/'archive.json'))['evidence']
        recovered = self.artifacts.archive('example', evidence)
        self.assertTrue(recovered['content_verified'])
        self.assertEqual(recovered, self.artifacts.archive('example', evidence))
        self.assertEqual(retained_failure, {p.name:p.read_bytes() for p in directory.iterdir()})
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)
        read = self.artifacts.read('example', artifact_id=recovered['artifact_id'],
            version_id=recovered['version_id'], output=self.root/'recovered-read')
        self.assertEqual(read['use']['consumed_after_sha256'], hashlib.sha256(state['plan']['content'].encode()).hexdigest())

    def test_resumed_archive_receipt_requires_verified_content_and_exact_ids(self):
        _, archived = self.sealed()
        for change in ({'content_verified':False}, {'artifact_id':None}, {'version_id':''}):
            with self.subTest(change=change), patch.object(self.artifacts, '_call', return_value=dict(archived, **change)):
                with self.assertRaises(ControlError):
                    self.artifacts.resume('example')

    def unarchived_evidence(self):
        with patch.object(ArtifactAdapter, 'archive', return_value=None):
            evidence, _ = self.sealed()
        return evidence

    def test_round_seal_cannot_replace_job_in_mixed_evidence_catalog(self):
        evidence = self.unarchived_evidence()
        rid, operation = str(uuid.uuid4()), self.request['operation_id']
        self.snapshot = replace(self.snapshot, reconcile_id=rid, event_seq=9,
            previous_seal_id=evidence['seal']['seal_id'], quiescence=replace(self.snapshot.quiescence, event_seq=9),
            broker_events=(dict(seq=9, namespace='reconcile', id=rid, kind='OBSERVATION_EXIT',
                                observed_at=2, data_json='{}'),))
        seal = self.evidence_store.seal(operation)
        ref = {key:seal[key] for key in ('seal_id', 'seal_sha256')}
        self.status['reconciliations'] = [dict(reconcile_id=rid, lifecycle='TERMINAL', outcome='SUCCEEDED')]
        self.status['seal_refs'] = [ref]
        action = self.perform('query')
        with self.assertRaises(ControlError) as error:
            self.adapter.download(action, self.root/'wrong-download')
        self.assertEqual(error.exception.code, 'IDENTITY_CONFLICT')
        self.assertFalse((self.root/'wrong-download').exists())
        # An older downloader could return all three authentic files of the round.
        root = self.root/'round'
        root.mkdir(mode=0o700)
        for name, filename in (('zip','evidence.zip'), ('seal','seal.json'), ('manifest','manifest.json')):
            publish(root/('evidence.'+name), retained(self.evidence_store.root/ref['seal_id']/filename))
        raw = model.canonical(self.status)
        publish(root/'status.json', raw)
        wrong = dict(evidence, seal=ref, directory=str(root), status_sha256=hashlib.sha256(raw).hexdigest())
        with self.assertRaises(ControlError) as error:
            self.artifacts.archive('example', wrong)
        self.assertEqual(error.exception.code, 'IDENTITY_CONFLICT')
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        self.assertFalse((self.artifacts.root/attempt/'archive.json').exists())
        self.status.update(seal_refs=[evidence['seal']], event_seq=8)
        correct = self.adapter.download(self.perform('query'), self.root/'job')
        result = self.artifacts.archive('example', correct)
        self.assertTrue(result['content_verified'])
        self.assertEqual(correct['seal'], evidence['seal'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_readback_checks_job_identity_even_with_consistent_receipt(self):
        evidence, archived = self.sealed()
        root = self.root/'checked'
        read = self.artifacts.read('example', artifact_id=archived['artifact_id'],
            version_id=archived['version_id'], output=root)
        state = self.store.get_run('example')
        receipt = response_json(retained(self.artifacts.root/state['attempt']['attempt_id']/'receipt.json'))
        for label, status, source in (
                ('round', dict(self.status, reconcile_id=str(uuid.uuid4())), {}),
                ('proof', dict(self.status, exit_proof=dict(self.status['exit_proof'], exit_code=1)), {}),
                ('outcome', self.status, dict(outcome='FAILED')),
                ('source round', self.status, dict(reconcile_id=str(uuid.uuid4()))),
                ('before publication', dict(self.status, event_seq=7), {})):
            reply = copy.deepcopy(read)
            raw = model.canonical(status)
            reply['source'].update(source, status_sha256=hashlib.sha256(raw).hexdigest())
            for name, content in (('status.json', raw), ('source.json', model.canonical(reply['source']))):
                (root/name).write_bytes(content)
                reply['files'][name] = dict(size=len(content), sha256=hashlib.sha256(content).hexdigest())
            with self.subTest(label=label), self.assertRaises(ControlError):
                verify_readback(state, reply, root, evidence, dict(receipt, files=reply['files']))

    def test_existing_archive_keeps_first_snapshot_after_later_status_query(self):
        evidence = self.unarchived_evidence()
        # An earlier public-CLI archive already owns this producer/operation.
        args = self.artifacts.command + ['archive', '--store', self.artifacts.archive_store,
            '--producer', self.spec['binding']['producer'],
            '--status', str(Path(evidence['directory'])/'status.json'),
            '--status-sha256', evidence['status_sha256'], '--evidence-dir', evidence['directory']]
        result = subprocess.run(args, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        original = response_json(result.stdout)
        self.status['observed_at'] = 2.5
        later = self.adapter.download(self.perform('query'), self.root/'later-download')
        self.assertNotEqual(evidence['status_sha256'], later['status_sha256'])
        self.assertEqual(evidence['seal'], later['seal'])
        recovered = self.artifacts.archive('example', later)
        self.assertTrue(recovered['reused'])
        self.assertEqual(recovered['artifact_id'], original['artifact_id'])
        self.assertEqual(recovered['version_id'], original['version_id'])
        self.assertEqual(recovered['files'], original['files'])
        for description in (evidence, later):
            for name in ('status.json', 'evidence.zip', 'evidence.manifest', 'evidence.seal'):
                (Path(description['directory'])/name).unlink()
        resumed = self.artifacts.resume('example')
        self.assertEqual(resumed['files'], original['files'])
        read = self.artifacts.read('example', artifact_id=recovered['artifact_id'],
            version_id=recovered['version_id'], output=self.root/'earlier-snapshot-read')
        self.assertEqual(read['source']['status_sha256'], evidence['status_sha256'])
        self.assertEqual(read['files'], original['files'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_resume_cannot_confirm_another_seal_of_the_same_operation(self):
        first, archived = self.sealed()
        # A second authentic export has the same request and workspace bytes.
        # The public resume command receives only producer and operation ID.
        self.snapshot = replace(self.snapshot, event_seq=9, quiescence=replace(self.snapshot.quiescence, event_seq=9),
            broker_events=(dict(self.snapshot.broker_events[0], seq=9),))
        seal = self.evidence_store.seal(first['operation_id'])
        self.status['seal_refs'] = [{key:seal[key] for key in ('seal_id','seal_sha256')}]
        second = self.adapter.download(self.perform('query'), self.root/'second')
        self.assertNotEqual(first['seal'], second['seal'])
        self.assertEqual(first['operation_id'], second['operation_id'])
        self.assertEqual(archived['files']['evidence.seal']['sha256'], first['seal']['seal_sha256'])
        state = self.store.get_run('example')
        def reopen():
            return ArtifactAdapter(self.store, self.artifacts.command, self.artifacts.archive_store, self.root/'second-adapter')
        with self.assertRaises(ControlError) as rejected:
            reopen().archive('example', second)
        self.assertEqual(rejected.exception.code, 'ARCHIVE_ERROR')
        attempt = reopen().root/state['attempt']['attempt_id']
        original = retained(attempt/'archive.json')
        for _ in range(2):
            with self.assertRaises(ControlError) as mismatch:
                reopen().resume('example')
            self.assertEqual(mismatch.exception.code, 'IDENTITY_CONFLICT')
            self.assertEqual(mismatch.exception.commit_state, 'unknown')
            self.assertFalse((attempt/'receipt.json').exists())
            self.assertEqual(retained(attempt/'archive.json'), original)
            self.assertEqual(self.store.get_run('example'), state)
        # Older P could publish the first seal's receipt after the second
        # archive failed. An explicit retry must catch this before redelivery.
        first_receipt = self.artifacts.root/state['attempt']['attempt_id']/'receipt.json'
        publish(attempt/'receipt.json', retained(first_receipt))
        adapter = reopen()
        with patch.object(adapter.calls, 'run', wraps=adapter.calls.run) as run:
            with self.assertRaises(ControlError) as mismatch:
                adapter.archive('example', second)
            run.assert_not_called()
        self.assertEqual(mismatch.exception.code, 'IDENTITY_CONFLICT')
        self.assertEqual(retained(attempt/'receipt.json'), retained(first_receipt))
        self.assertEqual(self.artifacts.resume('example')['files'], archived['files'])
        self.artifacts.read('example', artifact_id=archived['artifact_id'], version_id=archived['version_id'],
                            output=self.root/'original-version')
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_confirmed_archive_receipt_cannot_change_on_resume(self):
        _, archived = self.sealed()
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        path = self.artifacts.root/attempt/'receipt.json'
        original = path.read_bytes()
        self.artifacts.resume('example')
        self.assertEqual(path.read_bytes(), original)
        changed_files = copy.deepcopy(archived['files'])
        changed_files['status.json']['sha256'] = '0'*64
        for change in ({'version_id':str(uuid.uuid4())}, {'artifact_id':str(uuid.uuid4())},
                       {'files':changed_files}, {'files':{}},
                       {'producer':'another-producer'}, {'operation_id':str(uuid.uuid4())}):
            with self.subTest(change=change), patch.object(self.artifacts, '_call', return_value=dict(archived, **change)):
                with self.assertRaises(ControlError):
                    self.artifacts.resume('example')
                self.assertEqual(path.read_bytes(), original)

    def test_first_receipt_must_match_the_download_before_publication(self):
        evidence = self.unarchived_evidence()
        original = self.artifacts._call
        def mismatched(*args, **kwargs):
            result = original(*args, **kwargs)
            result['files']['evidence.seal']['sha256'] = '0'*64
            return result
        with patch.object(self.artifacts, '_call', side_effect=mismatched), self.assertRaises(ControlError) as error:
            self.artifacts.archive('example', evidence)
        self.assertEqual(error.exception.code, 'IDENTITY_CONFLICT')
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        receipt = self.artifacts.root/attempt/'receipt.json'
        self.assertFalse(receipt.exists())
        # The complete original CLI response remains usable without redelivery.
        with patch.object(self.artifacts.calls, 'run', side_effect=AssertionError('unexpected redelivery')):
            archived = self.artifacts.archive('example', evidence)
        self.assertEqual(archived['files']['evidence.seal']['sha256'], evidence['seal']['seal_sha256'])
        self.assertEqual(response_json(retained(receipt))['files'], archived['files'])

    def test_archive_input_and_receipt_disagreement_stops_before_resume_and_read(self):
        evidence, archived = self.sealed()
        state = self.store.get_run('example')
        attempt = state['attempt']['attempt_id']
        root = self.artifacts.root/attempt
        request, receipt = root/'archive.json', root/'receipt.json'
        original = response_json(retained(request))
        other = response_json(retained(receipt))
        other['files']['evidence.seal']['sha256'] = '0'*64
        changes = [(receipt, other)]
        for patch_input in (dict(seal=dict(evidence['seal'], seal_sha256='1'*64)),
                            dict(seal=dict(evidence['seal'], seal_id='other-seal')),
                            dict(status_sha256='2'*64), dict(directory=str(self.root/'other'))):
            changes.append((request, dict(original, evidence=dict(evidence, **patch_input))))
        for index, (path, changed) in enumerate(changes):
            saved = retained(path)
            path.write_bytes(model.canonical(changed))
            try:
                for route in ('resume', 'read'):
                    with self.subTest(index=index, route=route), patch.object(self.artifacts.calls, 'run',
                            wraps=self.artifacts.calls.run) as run:
                        output = self.root/('conflict-'+str(index))
                        with self.assertRaises(ControlError) as error:
                            if route == 'resume':
                                self.artifacts.resume('example')
                            else:
                                self.artifacts.read('example', artifact_id=archived['artifact_id'],
                                    version_id=archived['version_id'], output=output)
                        self.assertEqual(error.exception.code, 'IDENTITY_CONFLICT')
                        run.assert_not_called()
                        self.assertFalse(output.exists())
            finally:
                path.write_bytes(saved)
        self.assertEqual(state, self.store.get_run('example'))
        self.assertEqual(self.artifacts.resume('example')['files'], archived['files'])

    def test_readback_must_preserve_json_types_before_recording_candidate(self):
        _, archived = self.sealed()
        ids = {k:archived[k] for k in ('artifact_id','version_id')}
        original = self.artifacts._call
        for change in ('boolean', 'size'):
            def altered(*args, **kwargs):
                result = original(*args, **kwargs)
                if change == 'boolean':
                    result['source']['workspace']['original_modified'] = 0
                else:
                    entry = result['files']['status.json']
                    entry['size'] = float(entry['size'])
                return result
            output = self.root/('changed-'+change)
            with self.subTest(change=change), patch.object(self.artifacts, '_call', side_effect=altered):
                with self.assertRaises(ControlError) as error:
                    self.artifacts.read('example', output=output, **ids)
                self.assertEqual(error.exception.code, 'IDENTITY_CONFLICT')
                self.assertTrue((output/'source.json').is_file())
                self.assertNotIn('candidate', self.store.get_run('example')['attempt'])
        self.artifacts.read('example', output=self.root/'unchanged', **ids)
        self.assertEqual(self.store.get_run('example')['attempt']['candidate']['version_id'], ids['version_id'])

    def test_readback_rechecks_retained_input_and_receipt_after_cli(self):
        _, archived = self.sealed()
        ids = {k:archived[k] for k in ('artifact_id','version_id')}
        state = self.store.get_run('example')
        root = self.artifacts.root/state['attempt']['attempt_id']
        original = self.artifacts._call
        for name in ('archive.json', 'receipt.json'):
            path = root/name
            saved = retained(path)
            output = self.root/('read-during-change-'+name)
            def drift(*args, **kwargs):
                result = original(*args, **kwargs)
                changed = response_json(saved)
                if name == 'archive.json':
                    changed['evidence']['status_sha256'] = '0'*64
                else:
                    changed['version_id'] = 'other-version'
                path.write_bytes(model.canonical(changed))
                return result
            try:
                with self.subTest(name=name), patch.object(self.artifacts, '_call', side_effect=drift):
                    with self.assertRaises(ControlError) as error:
                        self.artifacts.read('example', output=output, **ids)
                    self.assertEqual(error.exception.code, 'IDENTITY_CONFLICT')
                    self.assertTrue((output/'source.json').is_file())
                    self.assertEqual(self.store.get_run('example'), state)
            finally:
                path.write_bytes(saved)
        self.artifacts.read('example', output=self.root/'corrected-read', **ids)

    def test_legacy_null_binding_and_retained_archive_call_identity(self):
        evidence, archived = self.sealed()
        state = self.store.get_run('example')
        call = self.artifacts.calls.root/('archive-'+state['attempt']['attempt_id'])
        intent = response_json(retained(call/'intent.json'))
        result = response_json(retained(call/'result.json'))
        # Historical records include the full command but no request digest.
        (call/'intent.json').write_bytes(model.canonical(dict(intent, binding=None)))
        self.assertEqual(self.artifacts.archive('example', evidence), archived)
        self.assertEqual(self.artifacts.resume('example')['files'], archived['files'])
        for field, value in (('call_id', 'different-call'), ('exit_code', False), ('call_closed', 1)):
            with self.subTest(field=field):
                (call/'result.json').write_bytes(model.canonical(dict(result, **{field:value})))
                with self.assertRaises(ControlError):
                    self.artifacts.archive('example', evidence)
        (call/'result.json').write_bytes(model.canonical(result))
        self.assertEqual(self.artifacts.archive('example', evidence), archived)
        self.assertEqual(self.store.get_run('example'), state)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_readback_receipt_cannot_replace_trusted_task_or_seal(self):
        evidence, archived = self.sealed()
        read = self.artifacts.read('example', artifact_id=archived['artifact_id'],
            version_id=archived['version_id'], output=self.root/'receipt-read')
        state = self.store.get_run('example')
        receipt = response_json(retained(self.artifacts.root/state['attempt']['attempt_id']/'receipt.json'))
        wrong_seal = copy.deepcopy(evidence); wrong_seal['seal']['seal_sha256'] = '0'*64
        wrong_task = copy.deepcopy(state); wrong_task['attempt']['operation_id'] = str(uuid.uuid4())
        wrong_request = copy.deepcopy(state); wrong_request['attempt']['prepared_request']['request_digest'] = '0'*64
        wrong_plan = copy.deepcopy(state); wrong_plan['plan']['content'] = 'Other content'
        changed_version = dict(read, version_id=str(uuid.uuid4()))
        for current, trusted, result in ((state,wrong_seal,read), (wrong_task,evidence,read),
                (wrong_request,evidence,read), (wrong_plan,evidence,read), (state,evidence,changed_version)):
            with self.subTest(state=current, trusted=trusted), self.assertRaises(ControlError):
                verify_readback(current, result, self.root/'receipt-read', trusted, receipt)
        # A self-consistent status/source rewrite must still fail the pinned
        # receipt even when the reply hashes agree with the rewritten files.
        changed = copy.deepcopy(read)
        status = response_json(retained(self.root/'receipt-read/status.json'))
        status['observed_at'] = 99.5
        raw = model.canonical(status)
        (self.root/'receipt-read/status.json').write_bytes(raw)
        changed['files']['status.json'] = dict(size=len(raw),sha256=hashlib.sha256(raw).hexdigest())
        changed['source']['status_sha256'] = hashlib.sha256(raw).hexdigest()
        raw = model.canonical(changed['source'])
        (self.root/'receipt-read/source.json').write_bytes(raw)
        changed['files']['source.json'] = dict(size=len(raw),sha256=hashlib.sha256(raw).hexdigest())
        with self.assertRaises(ControlError):
            verify_readback(state, changed, self.root/'receipt-read', evidence, receipt)

    def test_broken_receipt_link_cannot_fall_back_to_legacy_readback(self):
        _, archived = self.sealed()
        state = self.store.get_run('example')
        path = self.artifacts.root/state['attempt']['attempt_id']/'receipt.json'
        saved = path.with_name('preserved-receipt.json'); path.rename(saved)
        original = saved.read_bytes()
        for target in ('missing-receipt.json', 'receipt.json', saved.name):
            with self.subTest(target=target):
                path.symlink_to(target)
                output = self.root/('invalid-link-read-'+str(uuid.uuid4()))
                try:
                    with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
                        with self.assertRaises((OSError, ControlError)):
                            self.artifacts.read('example', artifact_id=archived['artifact_id'],
                                version_id=archived['version_id'], output=output)
                        run.assert_not_called()
                    self.assertFalse(output.exists())
                    self.assertEqual(self.store.get_run('example'), state)
                    self.assertEqual(saved.read_bytes(), original)
                finally:
                    path.unlink()
        saved.rename(path)
        read = self.artifacts.read('example', artifact_id=archived['artifact_id'],
            version_id=archived['version_id'], output=self.root/'restored-receipt-read')
        self.assertEqual(read['files'], archived['files'])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_read_and_resume_reject_mismatched_original_archive_identity(self):
        _, archived = self.sealed()
        state = self.store.get_run('example')
        path = self.artifacts.root/state['attempt']['attempt_id']/'archive.json'
        saved = path.read_bytes(); original = response_json(saved)
        changes = [dict(original, **{key:'another:'+str(uuid.uuid4())})
                   for key in ('run_id','attempt_id','producer','archive_id')]
        changes.append(dict(original,evidence=dict(original['evidence'],operation_id=str(uuid.uuid4()))))
        calls = set(self.artifacts.calls.root.iterdir())
        for index, wrong in enumerate(changes):
            with self.subTest(index=index):
                path.write_bytes(model.canonical(wrong))
                output = self.root/('wrong-archive-identity-'+str(index))
                try:
                    with patch.object(self.artifacts.calls,'run',wraps=self.artifacts.calls.run) as run:
                        with self.assertRaises(ControlError):
                            self.artifacts.resume('example')
                        with self.assertRaises(ControlError):
                            self.artifacts.read('example',artifact_id=archived['artifact_id'],
                                version_id=archived['version_id'],output=output)
                        run.assert_not_called()
                    self.assertEqual(self.store.get_run('example'),state)
                    self.assertEqual(set(self.artifacts.calls.root.iterdir()),calls)
                    self.assertFalse(output.exists())
                finally:
                    path.write_bytes(saved)
        read = self.artifacts.read('example',artifact_id=archived['artifact_id'],
            version_id=archived['version_id'],output=self.root/'restored-archive-identity-read')
        self.assertEqual(read['files'],archived['files'])
        self.assertEqual(path.read_bytes(),saved)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests),1)

    def test_archive_paths_validate_retained_input_without_requiring_source_files(self):
        evidence, archived = self.sealed()
        state = self.store.get_run('example')
        path = self.artifacts.root/state['attempt']['attempt_id']/'archive.json'
        saved = path.read_bytes(); original = response_json(saved)
        cases = [dict(original,unexpected=True)]
        cases.extend({k:v for k,v in original.items() if k != key} for key in original)
        cases.extend(dict(original,evidence=wrong) for wrong in (None, [], {},
            dict(evidence,directory='relative/path'), dict(evidence,status_sha256='invalid'),
            dict(evidence,seal={}),dict(evidence,unexpected=True)))
        calls = set(self.artifacts.calls.root.iterdir())
        for index, wrong in enumerate(cases):
            with self.subTest(index=index):
                path.write_bytes(model.canonical(wrong))
                output = self.root/('malformed-archive-input-'+str(index))
                try:
                    with patch.object(self.artifacts.calls,'run',wraps=self.artifacts.calls.run) as run:
                        with self.assertRaises(ControlError):self.artifacts.archive('example',evidence)
                        with self.assertRaises(ControlError):self.artifacts.resume('example')
                        with self.assertRaises(ControlError):
                            self.artifacts.read('example',artifact_id=archived['artifact_id'],
                                version_id=archived['version_id'],output=output)
                        run.assert_not_called()
                    self.assertEqual(set(self.artifacts.calls.root.iterdir()),calls)
                    self.assertEqual(self.store.get_run('example'),state)
                    self.assertFalse(output.exists())
                finally:
                    path.write_bytes(saved)
        for name in ('status.json','evidence.zip','evidence.manifest','evidence.seal'):
            (Path(evidence['directory'])/name).unlink()
        self.assertEqual(self.artifacts.archive('example',evidence),archived)
        resumed = self.artifacts.resume('example')
        self.assertEqual(resumed['version_id'],archived['version_id'])
        read = self.artifacts.read('example',artifact_id=archived['artifact_id'],
            version_id=archived['version_id'],output=self.root/'restored-input-read')
        self.assertEqual(read['files'],archived['files'])
        self.assertEqual(path.read_bytes(),saved)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests),1)

    def test_invalid_receipt_is_rejected_before_public_read(self):
        _, archived = self.sealed()
        state = self.store.get_run('example')
        path = self.artifacts.root/state['attempt']['attempt_id']/'receipt.json'
        saved = path.with_name('preserved-receipt.json'); path.rename(saved)
        original = saved.read_bytes(); binding = response_json(original)
        bad_digest = copy.deepcopy(binding); bad_digest['files']['status.json']['sha256'] = 'invalid'
        bad_size = copy.deepcopy(binding); bad_size['files']['status.json']['size'] = True
        cases = [('directory',None), ('fifo',None), ('public-permissions',original),
                 ('invalid-json',b'{'), ('missing-fields',b'{}'),
                 ('invalid-digest',model.canonical(bad_digest)), ('invalid-size',model.canonical(bad_size)),
                 ('wrong-task',model.canonical(dict(binding,operation_id=str(uuid.uuid4())))),
                 ('oversized',b' '*(512*1024+1))]
        calls = set(self.artifacts.calls.root.iterdir())
        for label, raw in cases:
            with self.subTest(label=label):
                if label == 'directory': path.mkdir(mode=0o700)
                elif label == 'fifo': os.mkfifo(path,0o600)
                else:
                    publish(path,raw)
                    if label == 'public-permissions': path.chmod(0o644)
                output = self.root/('invalid-receipt-'+label)
                try:
                    with patch.object(self.artifacts.calls,'run',wraps=self.artifacts.calls.run) as run:
                        with self.assertRaises((OSError,ControlError)):
                            self.artifacts.read('example',artifact_id=archived['artifact_id'],
                                version_id=archived['version_id'],output=output)
                        run.assert_not_called()
                    self.assertFalse(output.exists())
                    self.assertEqual(set(self.artifacts.calls.root.iterdir()),calls)
                    self.assertEqual(self.store.get_run('example'),state)
                finally:
                    path.rmdir() if label == 'directory' else path.unlink()
        saved.rename(path)
        for field in ('artifact_id','version_id'):
            ids={k:archived[k] for k in ('artifact_id','version_id')};ids[field]=str(uuid.uuid4())
            with self.subTest(field=field), patch.object(self.artifacts.calls,'run',wraps=self.artifacts.calls.run) as run:
                with self.assertRaises(ControlError) as error:
                    self.artifacts.read('example',**ids,output=self.root/('wrong-'+field))
                self.assertEqual(error.exception.code,'IDENTITY_CONFLICT')
                run.assert_not_called()
        read=self.artifacts.read('example',artifact_id=archived['artifact_id'],
            version_id=archived['version_id'],output=self.root/'valid-receipt-read')
        self.assertEqual(read['files'],archived['files'])
        self.assertEqual(path.read_bytes(),original)

    def test_legacy_receipt_absence_does_not_hide_read_permission_errors(self):
        _, archived = self.sealed()
        state=self.store.get_run('example')
        path=self.artifacts.root/state['attempt']['attempt_id']/'receipt.json'
        saved=path.with_name('preserved-receipt.json');path.rename(saved)
        self.artifacts.read('example',artifact_id=archived['artifact_id'],
            version_id=archived['version_id'],output=self.root/'legacy-absent-receipt-read')
        self.assertFalse(path.exists())
        saved.rename(path)
        state=self.store.get_run('example');original=path.read_bytes()
        def denied(target,*args,**kwargs):
            if target == path: raise PermissionError('Synthetic unreadable receipt')
            return retained(target,*args,**kwargs)
        with patch('control_production_plane.artifacts.retained',side_effect=denied), \
                patch.object(self.artifacts.calls,'run',wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(PermissionError):
                self.artifacts.read('example',artifact_id=archived['artifact_id'],
                    version_id=archived['version_id'],output=self.root/'denied-receipt-read')
            run.assert_not_called()
        self.assertFalse((self.root/'denied-receipt-read').exists())
        self.assertEqual(self.store.get_run('example'),state)
        self.assertEqual(path.read_bytes(),original)
        self.artifacts.read('example',artifact_id=archived['artifact_id'],
            version_id=archived['version_id'],output=self.root/'permission-restored-read')
        self.assertEqual(self.store.get_run('example')['attempt']['candidate'],state['attempt']['candidate'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests),1)

    def test_interrupted_receipt_publication_recovers_from_retained_cli_result(self):
        evidence = self.unarchived_evidence()
        real = publish
        def interrupted(path, raw):
            if path.name == 'receipt.json':
                raise OSError('Synthetic interruption after archive CLI completion')
            return real(path, raw)
        with patch('control_production_plane.artifacts.publish', side_effect=interrupted), self.assertRaises(OSError):
            self.artifacts.archive('example', evidence)
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        call = self.artifacts.calls.root/('archive-'+attempt)
        original = {p.name:p.read_bytes() for p in call.iterdir()}
        self.assertTrue(response_json(retained(call/'result.json'))['call_closed'])
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            recovered = self.artifacts.archive('example', evidence)
            run.assert_not_called()
        self.assertEqual({p.name:p.read_bytes() for p in call.iterdir()}, original)
        self.assertTrue((self.artifacts.root/attempt/'receipt.json').exists())
        self.artifacts.read('example', artifact_id=recovered['artifact_id'],
            version_id=recovered['version_id'], output=self.root/'interrupted-receipt-read')
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_status_change_after_preflight_does_not_rebind_archive(self):
        evidence = self.unarchived_evidence()
        path = Path(evidence['directory'])/'status.json'
        original_status = path.read_bytes()
        changed = response_json(original_status); changed['observed_at'] = 2.5
        original_run = self.artifacts.calls.run
        def change_input(argv, **kwargs):
            path.write_bytes(model.canonical(changed))
            try:
                return original_run(argv, **kwargs)
            finally:
                path.write_bytes(original_status)
        with patch.object(self.artifacts.calls, 'run', side_effect=change_input), self.assertRaises(ControlError):
            self.artifacts.archive('example', evidence)
        self.assertFalse(Path(self.artifacts.archive_store).exists())
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        self.assertFalse((self.artifacts.root/attempt/'receipt.json').exists())
        call = self.artifacts.calls.root/('archive-'+attempt)
        failed = {p.name:p.read_bytes() for p in call.iterdir()}
        recovered = self.artifacts.archive('example', evidence)
        self.artifacts.read('example', artifact_id=recovered['artifact_id'],
            version_id=recovered['version_id'], output=self.root/'changed-input-read')
        self.assertEqual({p.name:p.read_bytes() for p in call.iterdir()}, failed)
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_invalid_evidence_description_cannot_freeze_first_archive_input(self):
        evidence = self.unarchived_evidence()
        cases = [None, [], dict(evidence, unexpected=True)]
        for key in evidence:
            cases.append({k:v for k,v in evidence.items() if k != key})
        cases.extend(dict(evidence, **change) for change in (
            {'directory':'relative/evidence'}, {'directory':None}, {'directory':'/bad\0path'},
            {'directory':'/bad\ud800path'},
            {'status_sha256':'invalid'}, {'seal':None}, {'seal':{}},
            {'seal':dict(evidence['seal'],seal_sha256='invalid')},
            {'seal':dict(evidence['seal'],seal_id='')},
            {'operation_id':str(uuid.uuid4())}))
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        for index, bad in enumerate(cases):
            with self.subTest(index=index):
                adapter = ArtifactAdapter(self.store, self.artifacts.command, self.artifacts.archive_store,
                                          self.root/('invalid-descriptor-'+str(index)))
                with patch.object(adapter.calls, 'run', wraps=adapter.calls.run) as run:
                    with self.assertRaises(ControlError):
                        adapter.archive('example', bad)
                    run.assert_not_called()
                self.assertFalse((adapter.root/attempt/'archive.json').exists())
        # Continue on the same adapter that rejected the last malformed input.
        corrected = adapter.archive('example', evidence)
        self.assertTrue(corrected['content_verified'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def reject_first_download(self, evidence):
        attempt = self.store.get_run('example')['attempt']
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(ControlError) as rejected:
                self.artifacts.archive('example', evidence)
            run.assert_not_called()
        self.assertFalse((self.artifacts.root/attempt['attempt_id']/'archive.json').exists())
        self.assertFalse(Path(self.artifacts.archive_store).exists())
        self.assertEqual(self.store.get_run('example')['attempt'], attempt)
        return rejected.exception.code

    def test_another_real_seal_cannot_supply_the_download_binding(self):
        first = self.unarchived_evidence()
        path = Path(first['directory'])/'binding.json'
        original = retained(path)
        self.snapshot = replace(self.snapshot, event_seq=9, quiescence=replace(self.snapshot.quiescence, event_seq=9),
            broker_events=(dict(self.snapshot.broker_events[0], seq=9),))
        seal = self.evidence_store.seal(first['operation_id'])
        self.status['seal_refs'] = [{key:seal[key] for key in ('seal_id', 'seal_sha256')}]
        second = self.adapter.download(self.perform('query'), self.root/'second')
        self.assertNotEqual(first['seal'], second['seal'])
        path.write_bytes(retained(Path(second['directory'])/'binding.json'))
        self.assertEqual(self.reject_first_download(first), 'IDENTITY_CONFLICT')
        # The original authenticated export still works after a later export.
        path.write_bytes(original)
        archived = self.artifacts.archive('example', first)
        self.assertEqual(archived['files']['evidence.seal']['sha256'], first['seal']['seal_sha256'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_self_consistent_download_must_match_confirmed_response_bytes(self):
        evidence = self.unarchived_evidence()
        root = Path(evidence['directory'])
        saved = {name:retained(root/name) for name in ('status.json', 'binding.json')}
        raw = json.dumps(dict(response_json(saved['status.json']), observed_at=12.5)).encode()
        different = hashlib.sha256(raw).hexdigest()
        self.assertNotEqual(different, evidence['status_sha256'])
        (root/'status.json').write_bytes(raw)
        (root/'binding.json').write_bytes(model.canonical(dict(response_json(saved['binding.json']),
                                                               status_sha256=different)))
        self.assertEqual(self.reject_first_download(dict(evidence, status_sha256=different)), 'IDENTITY_CONFLICT')
        for name, data in saved.items():
            (root/name).write_bytes(data)
        receipt = self.artifacts.archive('example', evidence)
        self.assertEqual(receipt['files']['status.json']['sha256'], evidence['status_sha256'])

    def test_download_cannot_borrow_a_different_status_call(self):
        evidence = self.unarchived_evidence()
        path = Path(evidence['directory'])/'binding.json'
        saved = retained(path)
        binding = response_json(saved)
        self.status['observed_at'] = 12.5
        later = self.perform('query')
        self.assertNotEqual(self.store.get_action(later)['response']['response_sha256'], binding['status_sha256'])
        for action in (later, self.queue('query'), str(uuid.uuid4())):
            path.write_bytes(model.canonical(dict(binding, action_id=action)))
            self.reject_first_download(evidence)
        path.write_bytes(saved)
        self.assertTrue(self.artifacts.archive('example', evidence)['content_verified'])

    def test_incomplete_download_binding_never_freezes_an_archive(self):
        evidence = self.unarchived_evidence()
        path = Path(evidence['directory'])/'binding.json'
        original = retained(path)
        binding = response_json(original)
        held = path.with_name('kept-binding')
        path.rename(held)
        self.reject_first_download(evidence)
        path.symlink_to(held)
        self.reject_first_download(evidence)
        path.unlink()
        os.mkfifo(path, 0o600)
        self.reject_first_download(evidence)
        path.unlink()
        wrong = [dict(binding, extra=True), dict(binding, action_id=None), dict(binding, seal=None)]
        wrong.extend({k:v for k,v in binding.items() if k != field} for field in binding)
        for data in [b'{', b'{"action_id":1,"action_id":2}'] + [model.canonical(v) for v in wrong]:
            publish(path, data)
            self.reject_first_download(evidence)
            path.unlink()
        held.rename(path)
        self.assertTrue(self.artifacts.archive('example', evidence)['content_verified'])

    def test_new_archive_waits_for_recheck_after_running_response(self):
        evidence = self.unarchived_evidence()
        success = self.status
        del self.status
        with self.assertRaises(ControlError) as conflict:
            self.perform('query')
        self.assertEqual(conflict.exception.code, 'CONFLICT')
        self.assertEqual(self.reject_first_download(evidence), 'PENDING')
        self.status = success
        self.perform('query')
        self.assertTrue(self.artifacts.archive('example', evidence)['content_verified'])

    def test_archive_continuation_rechecks_binding_before_a_new_cli(self):
        evidence = self.unarchived_evidence()
        path = Path(evidence['directory'])/'binding.json'
        saved = retained(path)
        with patch.object(self.artifacts.calls, 'run', side_effect=OSError('interrupted before CLI')):
            with self.assertRaises(OSError):
                self.artifacts.archive('example', evidence)
        attempt = self.store.get_run('example')['attempt']
        intent = self.artifacts.root/attempt['attempt_id']/'archive.json'
        original = retained(intent)
        path.write_bytes(model.canonical(dict(response_json(saved), status_sha256='0'*64)))
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(ControlError) as conflict:
                self.artifacts.archive('example', evidence)
            self.assertEqual(conflict.exception.code, 'IDENTITY_CONFLICT')
            run.assert_not_called()
        self.assertEqual(retained(intent), original)
        path.write_bytes(saved)
        self.assertTrue(self.artifacts.archive('example', evidence)['content_verified'])

    def test_missing_archive_intent_is_not_recreated_over_call_history(self):
        evidence, receipt = self.sealed()
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        root = self.artifacts.root/attempt
        request, saved = root/'archive.json', root/'receipt.json'
        original = retained(request), retained(saved)
        request.rename(self.root/'retained-input')
        for has_receipt in (True, False):
            if not has_receipt:
                saved.rename(self.root/'retained-receipt')
            with self.assertRaises(ControlError) as conflict:
                self.artifacts.archive('example', evidence)
            self.assertEqual(conflict.exception.code, 'IDENTITY_CONFLICT')
            self.assertFalse(request.exists())
        (self.root/'retained-input').rename(request)
        (self.root/'retained-receipt').rename(saved)
        self.assertEqual(self.artifacts.archive('example', evidence), receipt)
        self.assertEqual((retained(request), retained(saved)), original)

    def test_missing_archive_call_cannot_restart_a_confirmed_write(self):
        evidence, receipt = self.sealed()
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        call = self.artifacts.calls.root/('archive-' + attempt)
        held = self.root/'held-call'
        call.rename(held)
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(ControlError):
                self.artifacts.archive('example', evidence)
            run.assert_not_called()
        self.assertFalse(call.exists())
        held.rename(call)
        self.assertEqual(self.artifacts.archive('example', evidence), receipt)

    def test_later_archive_retry_cannot_be_hidden_by_missing_first_call(self):
        evidence = self.unarchived_evidence()
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        call = self.artifacts.calls.root/('archive-' + attempt)
        missing = self.root/'missing-archive-cli'
        # Fail before launch, then complete the actual retry.
        original = self.artifacts.calls.run
        def no_start(argv, **kwargs):
            return self.artifacts.calls.not_started(kwargs['call_id'], argv, kwargs['binding'], 'FileNotFoundError')
        with patch.object(self.artifacts.calls, 'run', side_effect=no_start), self.assertRaises(CallNotStarted):
            self.artifacts.archive('example', evidence)
        archived = self.artifacts.archive('example', evidence)
        self.assertTrue(call.with_name(call.name + '-retry-1').is_dir())
        call.rename(missing)
        receipt = self.artifacts.root/attempt/'receipt.json'
        receipt.rename(self.root/'held-receipt')
        with patch.object(self.artifacts.calls, 'run', wraps=original) as run:
            with self.assertRaises(ControlError):
                self.artifacts.archive('example', evidence)
            run.assert_not_called()
        self.assertFalse(call.exists())
        self.assertFalse(receipt.exists())
        missing.rename(call)
        with patch.object(self.artifacts.calls, 'run', side_effect=AssertionError('duplicate write')):
            self.assertEqual(self.artifacts.archive('example', evidence), archived)
        self.assertEqual(retained(receipt), retained(self.root/'held-receipt'))

    def test_archive_intent_change_after_publication_blocks_writer(self):
        evidence = self.unarchived_evidence()
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        request = self.artifacts.root/attempt/'archive.json'
        delivered = []
        def drift(path, raw):
            publish(path, raw)
            if path == request:
                delivered.append(raw)
                path.write_bytes(model.canonical(dict(response_json(raw), producer='demo:other')))
        with patch('control_production_plane.artifacts.publish', side_effect=drift), \
                patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(ControlError):
                self.artifacts.archive('example', evidence)
            run.assert_not_called()
        self.assertFalse(Path(self.artifacts.archive_store).exists())
        self.assertEqual(len(delivered), 1)
        request.write_bytes(delivered[0])
        self.assertTrue(self.artifacts.archive('example', evidence)['content_verified'])

    def test_archived_receipt_and_readback_survive_missing_download_directory(self):
        evidence, receipt = self.sealed()
        Path(evidence['directory']).rename(self.root/'held-export')
        with patch.object(self.artifacts.calls, 'run', side_effect=AssertionError('duplicate archive')):
            self.assertEqual(self.artifacts.archive('example', evidence), receipt)
        self.assertEqual(self.artifacts.resume('example')['files'], receipt['files'])
        read = self.artifacts.read('example', artifact_id=receipt['artifact_id'], version_id=receipt['version_id'],
                                   output=self.root/'read-without-export')
        self.assertEqual(read['source']['seal_id'], evidence['seal']['seal_id'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_status_binding_is_checked_before_first_archive_intent(self):
        evidence = self.unarchived_evidence()
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        status = response_json(retained(Path(evidence['directory'])/'status.json'))
        cases = [('digest', dict(evidence,status_sha256='0'*64), None),
                 ('seal', dict(evidence,seal=dict(evidence['seal'],seal_sha256='0'*64)), None)]
        for key, value in (('operation_id',str(uuid.uuid4())), ('request_digest','0'*64),
                           ('lifecycle','RUNNING'), ('phase','BUSINESS'), ('outcome','FAILED'),
                           ('evidence','STAGING'), ('seal_refs', []), ('exit_proof', None),
                           ('reconcile_id', str(uuid.uuid4())), ('reconcile_id', None),
                           ('event_seq', 7), ('event_seq', True), ('event_seq', 8.0),
                           ('exit_proof', dict(status['exit_proof'],tree_exited=False)),
                           ('exit_proof', dict(status['exit_proof'],collectors_stopped=False)),
                           ('exit_proof', dict(status['exit_proof'],effects_checked=False)),
                           ('exit_proof', dict(status['exit_proof'],exit_code=1)),
                           ('exit_proof', dict(status['exit_proof'],exit_code=False))):
            cases.append((key, evidence, dict(status, **{key:value})))
        for label, description, wrong_status in cases:
            with self.subTest(label=label):
                description = copy.deepcopy(description)
                if wrong_status is not None:
                    directory = Path(tempfile.mkdtemp(prefix='wrong-status-'+label+'-', dir=self.root))
                    raw = json.dumps(wrong_status).encode()
                    publish(directory/'status.json', raw)
                    for name in ('evidence.seal', 'evidence.manifest', 'evidence.zip'):
                        publish(directory/name, retained(Path(evidence['directory'])/name))
                    description.update(directory=str(directory),status_sha256=hashlib.sha256(raw).hexdigest())
                adapter = ArtifactAdapter(self.store, self.artifacts.command, self.artifacts.archive_store,
                                          Path(tempfile.mkdtemp(prefix='status-check-'+label+'-', dir=self.root)))
                with patch.object(adapter.calls, 'run', wraps=adapter.calls.run) as run:
                    with self.assertRaises(ControlError):
                        adapter.archive('example', description)
                    run.assert_not_called()
                self.assertFalse((adapter.root/attempt/'archive.json').exists())
        corrected = adapter.archive('example', evidence)
        self.assertTrue(corrected['content_verified'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_completed_archive_receipt_and_resume_do_not_require_download_files(self):
        evidence, archived = self.sealed()
        for name in ('status.json', 'evidence.zip', 'evidence.manifest', 'evidence.seal'):
            (Path(evidence['directory'])/name).unlink()
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            self.assertEqual(self.artifacts.archive('example', evidence), archived)
            run.assert_not_called()
            recovered = self.artifacts.resume('example')
            self.assertEqual(run.call_count, 1)
        self.assertEqual(recovered['version_id'], archived['version_id'])
        self.assertTrue(recovered['content_verified'])

    def test_archive_cli_rejects_bad_first_input_then_accepts_correction(self):
        evidence = self.unarchived_evidence()
        config = self.root/'archive-config.json'
        publish(config, model.canonical(dict(command=self.artifacts.command,archive_store=self.artifacts.archive_store)))
        supplied = self.root/'supplied-evidence.json'
        publish(supplied, model.canonical({k:v for k,v in evidence.items() if k != 'seal'}))
        argv = [sys.executable, '-m', 'control_production_plane.cli', '--store', str(self.root/'control'),
            'archive-result', '--adapter', str(config), '--data', str(self.artifacts.root),
            '--run-id', 'example', '--evidence', str(supplied)]
        failed = subprocess.run(argv, capture_output=True, timeout=15)
        self.assertEqual(failed.returncode, 2)
        self.assertEqual(json.loads(failed.stderr)['error']['code'], 'INVALID_INPUT')
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        self.assertFalse((self.artifacts.root/attempt/'archive.json').exists())
        supplied.write_bytes(model.canonical(evidence))
        completed = subprocess.run(argv, capture_output=True, timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        archived = json.loads(completed.stdout)['data']
        self.assertEqual(archived['status'], 'ARCHIVED')
        self.assertTrue(archived['content_verified'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def archive_exit_wrapper(self, *, timeout=False):
        # Actual public archive CLI commits first; alter only its final delivery.
        wrapper = self.root/'archive-cli.py'
        wrapper.write_text('''import contextlib, io, json, sys, time
from pathlib import Path
from local_hand_jobs.artifact_archive import main
output = io.StringIO()
with contextlib.redirect_stdout(output):
    code = main(sys.argv[1:])
saved = Path(__file__).with_name("committed-receipt.json")
if sys.argv[1] == "archive" and code == 0 and not saved.exists():
    saved.write_text(output.getvalue())
    if TIMEOUT:
        time.sleep(30)
    print(json.dumps(dict(status="ERROR", code="SYNTHETIC_DELIVERY_ERROR", commit_state="committed")))
    raise SystemExit(1)
print(output.getvalue(), end="")
raise SystemExit(code)
'''.replace('TIMEOUT', repr(timeout)))
        self.archive_command = [sys.executable, '-I', '-B', str(wrapper)]

    def failed_archive_delivery(self):
        self.archive_exit_wrapper()
        evidence = self.unarchived_evidence()
        with self.assertRaises(ControlError) as failed:
            self.artifacts.archive('example', evidence)
        self.assertEqual(failed.exception.code, 'ARCHIVE_ERROR')
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        call = self.artifacts.calls.root/('archive-' + attempt)
        return evidence, call

    def test_incomplete_error_cannot_authorize_another_archive_cli(self):
        evidence, call = self.failed_archive_delivery()
        output = retained(call/'stdout')
        result = retained(call/'result.json')
        error = response_json(output)
        cases = [dict(status='ERROR'), dict(error, code=None), dict(error, code=' '),
                 dict(error, commit_state=False), dict(error, commit_state='unexpected'),
                 dict(error, message=1), dict(error, content_verified=True),
                 dict(error, version_id='another-version')]
        for value in cases:
            raw = model.canonical(value)
            changed = response_json(result)
            changed['files']['stdout'] = dict(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
            (call/'stdout').write_bytes(raw)
            (call/'result.json').write_bytes(model.canonical(changed))
            with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
                with self.assertRaises(ControlError):
                    self.artifacts.archive('example', evidence)
                run.assert_not_called()
        # Public recovery still verifies the actual committed version.
        resumed = self.artifacts.resume('example')
        self.assertEqual(resumed['version_id'], response_json((self.root/'committed-receipt.json').read_bytes())['version_id'])

    def test_changed_stderr_invalidates_error_redelivery_proof(self):
        evidence, call = self.failed_archive_delivery()
        path = call/'stderr'
        original = retained(path)
        path.write_bytes(original + b'unexpected')
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(ControlError) as error:
                self.artifacts.archive('example', evidence)
            self.assertEqual(error.exception.code, 'STORE_INVALID')
            run.assert_not_called()
        path.write_bytes(original)
        self.assertTrue(self.artifacts.archive('example', evidence)['reused'])

    def test_retry_intent_checked_before_resume_and_read(self):
        evidence, call = self.failed_archive_delivery()
        result = self.artifacts.archive('example', evidence)
        retry = call.with_name(call.name + '-retry-1')
        intent = retry/'intent.json'
        original = retained(intent)
        body = response_json(original)
        ids = {k:result[k] for k in ('artifact_id', 'version_id')}
        for bad in (dict(body, call_id=call.name), dict(body, argv=body['argv'][:-1]),
                    dict(body, binding=dict(archive_sha256='0'*64))):
            intent.write_bytes(model.canonical(bad))
            with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
                with self.assertRaises(ControlError) as error:
                    self.artifacts.resume('example')
                self.assertEqual(error.exception.code, 'IDENTITY_CONFLICT')
                with self.assertRaises(ControlError):
                    self.artifacts.read('example', output=self.root/'held-read', **ids)
                run.assert_not_called()
            self.assertFalse((self.root/'held-read').exists())
            self.assertNotIn('candidate', self.store.get_run('example')['attempt'])
        intent.write_bytes(original)
        self.assertEqual(self.artifacts.resume('example')['version_id'], ids['version_id'])
        self.artifacts.read('example', output=self.root/'checked-read', **ids)

    def test_unproven_predecessor_cannot_authorize_a_retained_retry(self):
        evidence, call = self.failed_archive_delivery()
        result = self.artifacts.archive('example', evidence)
        path = call/'result.json'
        original = retained(path)
        for fields in (dict(exit_code=0), dict(reason='TIMEOUT'), dict(exit_code=2)):
            path.write_bytes(model.canonical(dict(response_json(original), **fields)))
            with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
                with self.assertRaises(ControlError):
                    self.artifacts.resume('example')
                with self.assertRaises(ControlError):
                    self.artifacts.read('example', artifact_id=result['artifact_id'], version_id=result['version_id'],
                                        output=self.root/'wrong-history')
                run.assert_not_called()
        path.write_bytes(original)
        self.assertEqual(self.artifacts.archive('example', evidence), result)

    def test_retry_record_change_during_read_prevents_candidate(self):
        evidence, call = self.failed_archive_delivery()
        result = self.artifacts.archive('example', evidence)
        intent = call.with_name(call.name + '-retry-1')/'intent.json'
        original = retained(intent)
        invoke = self.artifacts._call
        def change(*args, **kwargs):
            reply = invoke(*args, **kwargs)
            intent.write_bytes(model.canonical(dict(response_json(original), call_id=call.name)))
            return reply
        ids = {k:result[k] for k in ('artifact_id', 'version_id')}
        with patch.object(self.artifacts, '_call', side_effect=change), self.assertRaises(ControlError):
            self.artifacts.read('example', output=self.root/'read-during-change', **ids)
        self.assertTrue((self.root/'read-during-change'/'source.json').is_file())
        self.assertNotIn('candidate', self.store.get_run('example')['attempt'])
        intent.write_bytes(original)
        self.artifacts.read('example', output=self.root/'read-after-repair', **ids)

    def test_lost_receipt_must_agree_with_completed_writer_on_resume(self):
        _, result = self.sealed()
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        path = self.artifacts.root/attempt/'receipt.json'
        saved = retained(path)
        path.rename(self.root/'held-receipt')
        files = copy.deepcopy(result['files'])
        files['status.json']['sha256'] = '0'*64
        for altered in (dict(result, version_id=str(uuid.uuid4())), dict(result, artifact_id=str(uuid.uuid4())),
                        dict(result, files=files), dict(result, recorded_at='2000-01-01T00:00:00Z')):
            with patch.object(self.artifacts, '_call', return_value=altered), self.assertRaises(ControlError):
                self.artifacts.resume('example')
            self.assertFalse(path.exists())
        self.assertTrue(self.artifacts.resume('example')['reused'])
        self.assertEqual(retained(path), saved)

    def test_receipt_loss_during_resume_cannot_replace_confirmation(self):
        self.failed_archive_delivery()
        first = self.artifacts.resume('example')
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        path = self.artifacts.root/attempt/'receipt.json'
        saved = self.root/'held-receipt'
        invoke = self.artifacts._call
        def change(*args, **kwargs):
            result = invoke(*args, **kwargs)
            path.rename(saved)
            return dict(result, version_id=str(uuid.uuid4()))
        with patch.object(self.artifacts, '_call', side_effect=change), self.assertRaises(ControlError):
            self.artifacts.resume('example')
        self.assertFalse(path.exists())
        saved.rename(path)
        self.assertEqual(self.artifacts.resume('example')['version_id'], first['version_id'])

    def test_writer_result_loss_before_confirmation_keeps_receipt_absent(self):
        evidence = self.unarchived_evidence()
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        receipt = self.artifacts.root/attempt/'receipt.json'
        path = self.artifacts.calls.root/('archive-' + attempt)/'result.json'
        saved = self.root/'held-result'
        invoke = self.artifacts._call
        def lose(*args, **kwargs):
            result = invoke(*args, **kwargs)
            path.rename(saved)
            return result
        with patch.object(self.artifacts, '_call', side_effect=lose), self.assertRaises(ControlError):
            self.artifacts.archive('example', evidence)
        self.assertFalse(receipt.exists())
        saved.rename(path)
        with patch.object(self.artifacts.calls, 'run', side_effect=AssertionError('duplicate write')):
            self.assertTrue(self.artifacts.archive('example', evidence)['content_verified'])
        self.assertTrue(receipt.exists())

    def test_retry_rechecks_predecessor_after_download_validation(self):
        evidence, call = self.failed_archive_delivery()
        path = call/'result.json'
        original = retained(path)
        check = self.artifacts._check_download
        def change(*args):
            check(*args)
            path.write_bytes(model.canonical(dict(response_json(original), reason='TIMEOUT')))
        with patch.object(self.artifacts, '_check_download', side_effect=change), \
                patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(ControlError):
                self.artifacts.archive('example', evidence)
            run.assert_not_called()
        self.assertFalse(call.with_name(call.name + '-retry-1').exists())
        path.write_bytes(original)
        self.assertTrue(self.artifacts.archive('example', evidence)['reused'])

    def test_replay_cannot_replace_observed_writer_when_receipt_is_missing(self):
        evidence, result = self.sealed()
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        receipt = self.artifacts.root/attempt/'receipt.json'
        receipt.rename(self.root/'held-receipt')
        call = self.artifacts.calls.root/('archive-' + attempt)
        output, record = retained(call/'stdout'), retained(call/'result.json')
        invoke = self.artifacts._call
        def replace(*args, **kwargs):
            raw = model.canonical(dict(response_json(output), version_id=str(uuid.uuid4())))
            changed = response_json(record)
            changed['files']['stdout'] = dict(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
            (call/'stdout').write_bytes(raw)
            (call/'result.json').write_bytes(model.canonical(changed))
            return invoke(*args, **kwargs)
        with patch.object(self.artifacts, '_call', side_effect=replace), self.assertRaises(ControlError):
            self.artifacts.archive('example', evidence)
        self.assertFalse(receipt.exists())
        (call/'stdout').write_bytes(output)
        (call/'result.json').write_bytes(record)
        self.assertEqual(self.artifacts.archive('example', evidence), result)
        self.assertEqual(retained(receipt), retained(self.root/'held-receipt'))

    def test_same_writer_cannot_report_different_reuse_state(self):
        evidence = self.unarchived_evidence()
        invoke = self.artifacts._call
        def invert(*args, **kwargs):
            result = invoke(*args, **kwargs)
            return dict(result, reused=not result['reused'])
        with patch.object(self.artifacts, '_call', side_effect=invert), self.assertRaises(ControlError):
            self.artifacts.archive('example', evidence)
        attempt = self.store.get_run('example')['attempt']['attempt_id']
        self.assertFalse((self.artifacts.root/attempt/'receipt.json').exists())
        with patch.object(self.artifacts.calls, 'run', side_effect=AssertionError('duplicate write')):
            self.assertFalse(self.artifacts.archive('example', evidence)['reused'])
        self.assertTrue(self.artifacts.resume('example')['reused'])

    def fill_archive_retries(self, retries):
        evidence = self.unarchived_evidence()
        calls = self.artifacts.calls
        def no_start(argv, **kwargs):
            calls.not_started(kwargs['call_id'], argv, kwargs['binding'], 'FileNotFoundError')
        with patch.object(calls, 'run', side_effect=no_start), self.assertRaises(CallNotStarted):
            self.artifacts.archive('example', evidence)
        base = 'archive-' + self.store.get_run('example')['attempt']['attempt_id']
        intent = response_json(retained(calls.root/base/'intent.json'))
        for index in range(1, retries + 1):
            with self.assertRaises(CallNotStarted):
                calls.not_started(base + '-retry-' + str(index), intent['argv'], intent['binding'], 'FileNotFoundError')
        return evidence, base

    def test_last_archive_retry_can_be_replayed_and_resumed(self):
        evidence, base = self.fill_archive_retries(99)
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            result = self.artifacts.archive('example', evidence)
            self.assertEqual(run.call_args.kwargs['call_id'], base + '-retry-100')
            self.assertEqual(self.artifacts.archive('example', evidence), result)
            self.assertEqual(run.call_count, 1)
        self.assertEqual(self.artifacts.resume('example')['version_id'], result['version_id'])

    def test_archive_retry_101_never_starts(self):
        evidence, base = self.fill_archive_retries(100)
        with patch.object(self.artifacts.calls, 'run', side_effect=AssertionError('over budget')):
            with self.assertRaises(ControlError) as limit:
                self.artifacts.archive('example', evidence)
        self.assertEqual(limit.exception.code, 'LIMIT')
        self.assertFalse((self.artifacts.calls.root/(base + '-retry-101')).exists())
        self.assertFalse(Path(self.artifacts.archive_store).exists())

    def test_archive_completed_error_after_commit_reuses_original_version(self):
        self.archive_exit_wrapper()
        with self.assertRaises(ControlError) as failed:
            self.sealed()
        self.assertEqual(failed.exception.code, 'ARCHIVE_ERROR')
        first = json.loads((self.root/'committed-receipt.json').read_bytes())
        state = self.store.get_run('example')
        evidence = response_json(retained(self.artifacts.root/state['attempt']['attempt_id']/'archive.json'))['evidence']
        changed = dict(evidence, status_sha256='0'*64)
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(ControlError):
                self.artifacts.archive('example', changed)
            run.assert_not_called()
            recovered = self.artifacts.archive('example', evidence)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(recovered, self.artifacts.archive('example', evidence))
            self.assertEqual(run.call_count, 1)
        self.assertTrue(recovered['reused'])
        for key in ('artifact_id', 'version_id', 'operation_id', 'producer', 'files'):
            self.assertEqual(recovered[key], first[key])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_archive_timeout_requires_resume_instead_of_another_archive(self):
        self.archive_exit_wrapper(timeout=True)
        original = CliCalls.run
        def short_timeout(calls, argv, **kwargs):
            if 'archive' in argv:
                calls.timeout = 1
            return original(calls, argv, **kwargs)
        with patch.object(CliCalls, 'run', short_timeout), self.assertRaises(ControlError) as failed:
            self.sealed()
        self.assertEqual(failed.exception.code, 'CALL_UNKNOWN')
        first = json.loads((self.root/'committed-receipt.json').read_bytes())
        state = self.store.get_run('example')
        evidence = response_json(retained(self.artifacts.root/state['attempt']['attempt_id']/'archive.json'))['evidence']
        self.artifacts.calls.timeout = 60
        with patch.object(self.artifacts.calls, 'run', wraps=self.artifacts.calls.run) as run:
            with self.assertRaises(ControlError) as blocked:
                self.artifacts.archive('example', evidence)
            self.assertEqual(blocked.exception.code, 'CALL_UNKNOWN')
            run.assert_not_called()
            recovered = self.artifacts.resume('example')
            self.assertEqual(run.call_count, 1)
        self.assertEqual(recovered['version_id'], first['version_id'])
        self.assertEqual(sum(r['tool']=='lh_job_submit' for r in self.requests), 1)

    def test_unsupported_candidate_path_is_refused_before_preparation(self):
        plan=copy.deepcopy(self.spec['plan']);plan['relative_path']='内容.py'
        self.store.execute(command('revise',dict(run_id='example',expected_revision=1,plan=plan)))
        action=self.queue('prepare')
        with self.assertRaises(ControlError) as error:self.adapter.perform(action)
        self.assertEqual(error.exception.code,'UNSUPPORTED')
        self.assertEqual(self.store.get_action(action)['state'],'QUEUED')
        self.assertFalse(any(r['tool']=='lh_job_prepare' for r in self.requests))
