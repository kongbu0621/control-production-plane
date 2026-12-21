"""Combined scope, delivery, recovery and record-capacity boundaries; synthetic records."""
import copy
import hashlib
import json
import unittest
from unittest.mock import patch

from control_production_plane import ControlError, open_store
from control_production_plane.learning import LearningAdapter
from control_production_plane.knowledge import KnowledgeAdapter
from test_core import command
from test_knowledge import HAS_K
import test_learning as fixtures
import test_knowledge_boundaries as knowledge


class BeforeWrite(Exception):
    pass


@unittest.skipUnless(HAS_K, "optional K and Ledger packages required")
class LearningBoundaryTests(unittest.TestCase):
    setUp = fixtures.LearningTests.setUp
    op = fixtures.LearningTests.op
    candidate = fixtures.LearningTests.candidate
    proposal = fixtures.LearningTests.proposal
    adapter = fixtures.LearningTests.adapter
    material_text = fixtures.LearningTests.material_text
    queue = knowledge.KnowledgeBoundaryTests.queue
    submit = knowledge.KnowledgeBoundaryTests.submit
    submitted_result = knowledge.KnowledgeBoundaryTests.submitted_result
    delayed_query = knowledge.KnowledgeBoundaryTests.delayed_query
    complete_query = knowledge.KnowledgeBoundaryTests.complete_query
    old_feedback = knowledge.KnowledgeBoundaryTests.old_feedback

    def hashes(self):
        return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in (
            self.root/'production/runs.sqlite', self.root/'knowledge/knowledge.sqlite', self.root/'materials.sqlite')}

    def lost_commit_cancellation_revision_and_reopen(self, failed):
        self.config['scope'] = 'p' * 256
        cid = self.candidate('learning:lost-' + failed)['candidate_id']
        adapter = self.adapter(); original = self.k.execute
        def lost(raw):
            result = original(raw)
            if json.loads(raw)['operation'] == failed:
                raise OSError('Synthetic loss after K commit')
            return result
        with patch.object(adapter, '_open', return_value=self.k), patch.object(self.k, 'execute', side_effect=lost):
            with self.assertRaises(OSError): adapter.deliver(cid, self.proposal())
        saved = copy.deepcopy(self.p.get_candidate(cid)['delivery_record'])
        state = self.p.get_run('example')
        self.p.execute(command('revise', dict(run_id='example', expected_revision=state['revision'], plan=self.spec['plan'])))
        self.p.execute(command('cancel', dict(run_id='example', reason='Synthetic stop after learning write')))
        before = self.p.get_run('example')
        self.p = open_store(self.root/'production')
        result = self.adapter().resume_delivery(cid)
        self.assertEqual(result['delivery'], 'RECEIVED')
        self.assertEqual(self.p.get_candidate(cid)['delivery_record']['requests'], saved['requests'])
        self.assertEqual(self.p.get_run('example'), before)
        self.assertEqual(self.material_text(result)['production']['revision'], state['revision'])
        hashes = self.hashes()
        self.assertEqual(self.adapter().resume_delivery(cid), result)
        self.assertEqual(self.hashes(), hashes)

    def disputed_learning(self, **changes):
        observed, _ = self.submitted_result()
        cid = self.candidate()['candidate_id']
        self.complete_query(self.delayed_query(), observed, **changes)
        before = self.hashes()
        with self.assertRaises(ControlError) as blocked:
            self.adapter().deliver(cid, self.proposal())
        self.assertEqual(blocked.exception.code, 'PENDING')
        self.assertEqual(self.hashes(), before)
        self.assertNotIn('delivery_record', self.p.get_candidate(cid))
        self.p.execute(command('observe', dict(observed, evidence_ref='demo:confirmed')))
        delivered = self.adapter().deliver(cid, self.proposal())
        self.assertEqual(self.material_text(delivered)['production']['observation']['evidence_ref'], 'demo:confirmed')

    def test_learning_checks_running_before_intent(self):
        self.disputed_learning(remote_state='RUNNING', exited=False, outcome='UNKNOWN', evidence_state='STAGING')

    def test_learning_checks_exit_before_intent(self):
        self.disputed_learning(exited=False)

    def test_learning_checks_result_before_intent(self):
        self.disputed_learning(outcome='FAILED')

    def test_learning_checks_seal_before_intent(self):
        self.disputed_learning(evidence_state='STAGING')

    def check_lookup(self, operation):
        observed, _ = self.submitted_result()
        gap = self.delayed_query()
        cid = self.candidate()['candidate_id']
        adapter = self.adapter()
        lookup, write = self.k.get_operation, self.k.execute
        def interleave(scope, op, request_id):
            if op == operation:
                self.complete_query(gap, observed, exited=False)
            return lookup(scope, op, request_id)
        with patch.object(adapter, '_open', return_value=self.k), \
                patch.object(self.k, 'get_operation', side_effect=interleave), \
                patch.object(self.k, 'execute', wraps=write) as writes:
            with self.assertRaises(ControlError) as blocked:
                adapter.deliver(cid, self.proposal())
            self.assertEqual(blocked.exception.code, 'PENDING')
            self.assertEqual([json.loads(c.args[0])['operation'] for c in writes.call_args_list],
                             ['publish_material'] if operation == 'propose' else [])
        pending = self.p.get_candidate(cid)
        self.assertEqual(pending['delivery'], 'PENDING')
        record = pending['delivery_record']
        self.assertIsNone(record['receipts'][operation])
        self.assertEqual(record['receipts']['publish_material'] is not None, operation == 'propose')
        self.p = open_store(self.root/'production')
        before = self.hashes()
        with self.assertRaises(ControlError) as again:
            self.adapter().resume_delivery(cid)
        self.assertEqual(again.exception.code, 'PENDING')
        self.assertEqual(self.hashes(), before)
        self.p.execute(command('observe', dict(observed, evidence_ref='demo:rechecked')))
        result = self.adapter().resume_delivery(cid)
        self.assertEqual(self.p.get_candidate(cid)['delivery_record']['requests'], record['requests'])
        self.assertEqual(self.material_text(result)['production']['observation'], observed)
        self.assertEqual(result['delivery'], 'RECEIVED')
        self.assertEqual(result['admission'], 'NOT_REQUESTED')

    def test_learning_rechecks_after_material_lookup(self):
        self.check_lookup('publish_material')

    def test_learning_rechecks_after_proposal_lookup(self):
        self.check_lookup('propose')

    def test_learning_conflict_after_lost_publication_recovers_only_receipt(self):
        observed, _ = self.submitted_result()
        gap = self.delayed_query()
        cid = self.candidate()['candidate_id']
        adapter = self.adapter()
        write = self.k.execute
        def lost(raw):
            write(raw)
            raise OSError('Committed material, response lost')
        with patch.object(adapter, '_open', return_value=self.k), patch.object(self.k, 'execute', side_effect=lost):
            with self.assertRaises(OSError):
                adapter.deliver(cid, self.proposal())
        self.complete_query(gap, observed, outcome='CANCELLED')
        with patch.object(adapter, '_open', return_value=self.k), patch.object(self.k, 'execute', wraps=write) as calls:
            with self.assertRaises(ControlError) as blocked:
                adapter.resume_delivery(cid)
            self.assertEqual(blocked.exception.code, 'PENDING')
            calls.assert_not_called()
        receipts = self.p.get_candidate(cid)['delivery_record']['receipts']
        self.assertIsNotNone(receipts['publish_material'])
        self.assertIsNone(receipts['propose'])
        self.p.execute(command('observe', dict(observed, evidence_ref='demo:confirmed')))
        result = self.adapter().resume_delivery(cid)
        self.assertEqual(result['receipts']['publish_material'], receipts['publish_material'])

    def test_pending_learning_cannot_publish_after_original_outcome_changed(self):
        observed, _ = self.submitted_result(exited=False)
        cid = self.candidate()['candidate_id']
        adapter = self.adapter()
        with patch.object(adapter, '_open', return_value=self.k), patch.object(self.k, 'execute', side_effect=BeforeWrite):
            with self.assertRaises(BeforeWrite):
                adapter.deliver(cid, self.proposal())
        self.p.execute(command('observe', dict(observed, outcome='FAILED', evidence_state='STAGING',
                                               exited=True, evidence_ref='demo:authoritative')))
        before = self.hashes()
        with self.assertRaises(ControlError) as blocked:
            adapter.resume_delivery(cid)
        self.assertEqual(blocked.exception.code, 'PENDING')
        self.assertEqual(self.hashes(), before)
        self.assertEqual(self.p.get_candidate(cid)['delivery'], 'PENDING')

    def test_frozen_learning_requires_confirmation_for_original_attempt(self):
        cid = self.candidate()['candidate_id']
        old, _, earlier, later, final = self.old_feedback(cli=True)
        observed = old['attempt']['observation']
        self.submitted_result()
        self.complete_query(later, observed, exited=False)
        self.complete_query(earlier, observed)
        before = self.hashes()
        with self.assertRaises(ControlError) as blocked:
            self.adapter().deliver(cid, self.proposal())
        self.assertEqual(blocked.exception.code, 'PENDING')
        self.assertEqual(self.hashes(), before)
        self.complete_query(final, observed)
        current = self.p.get_run('example')
        result = self.adapter().deliver(cid, self.proposal())
        self.assertEqual(self.material_text(result)['production']['observation'], observed)
        self.assertEqual(self.p.get_revision('example', 1), old)
        self.assertEqual(self.p.get_run('example'), current)

    def test_partial_material_waits_for_original_exit_before_completion(self):
        from domain_operational_knowledge_core import KnowledgeError
        observed, _ = self.submitted_result()
        gap = self.delayed_query()
        cid = self.candidate()['candidate_id']
        adapter = self.adapter()
        publish = self.k.ledger.publish
        def lost(*args):
            publish(*args)
            raise KnowledgeError('IO_ERROR', 'Lost Ledger response', 'unknown')
        with patch.object(adapter, '_open', return_value=self.k), patch.object(self.k.ledger, 'publish', side_effect=lost):
            with self.assertRaises(KnowledgeError):
                adapter.deliver(cid, self.proposal())
        req = self.p.get_candidate(cid)['delivery_record']['requests']['publish_material']
        self.complete_query(gap, observed, exited=False)
        before = self.hashes()
        with self.assertRaises(ControlError) as blocked:
            self.adapter().resume_delivery(cid)
        self.assertEqual(blocked.exception.code, 'PENDING')
        self.assertEqual(self.hashes(), before)
        self.assertEqual(self.k.pending(req['scope'], req['request_id'])['state'], 'PENDING')
        self.p.execute(command('observe', dict(observed, evidence_ref='demo:confirmed')))
        self.assertEqual(adapter.resume_delivery(cid)['delivery'], 'RECEIVED')
        self.assertEqual(self.k.pending(req['scope'], req['request_id'])['state'], 'COMMITTED')

    def test_committed_learning_proposal_still_recoverable_during_conflict(self):
        observed, _ = self.submitted_result()
        gap = self.delayed_query()
        cid = self.candidate()['candidate_id']
        adapter = self.adapter()
        write = self.k.execute
        def lost(raw):
            result = write(raw)
            if json.loads(raw)['operation'] == 'propose':
                raise OSError('Committed proposal, response lost')
            return result
        with patch.object(adapter, '_open', return_value=self.k), patch.object(self.k, 'execute', side_effect=lost):
            with self.assertRaises(OSError):
                adapter.deliver(cid, self.proposal())
        self.complete_query(gap, observed, exited=False)
        with patch.object(adapter, '_open', return_value=self.k), patch.object(self.k, 'execute', wraps=write) as calls:
            result = adapter.resume_delivery(cid)
            self.assertEqual(result['delivery'], 'RECEIVED')
            self.assertEqual(adapter.deliver(cid, self.proposal()), result)
            calls.assert_not_called()

    def test_256_scope_lost_publication_cancellation_revision_and_reopen(self):
        self.lost_commit_cancellation_revision_and_reopen('publish_material')

    def test_256_scope_lost_proposal_cancellation_revision_and_reopen(self):
        self.lost_commit_cancellation_revision_and_reopen('propose')

    def test_long_unicode_proposal_capacity_precedes_k_writes(self):
        self.config['scope'] = 'p' * 256
        # Probe the real 256 KiB P record boundary; accepted intents are retained,
        # but K writing is intercepted before it starts during threshold search.
        low, high, index, best = 0, 21846, 0, None
        while high-low > 1:
            count = (low+high)//2
            cid = self.candidate('learning:capacity-%02d' % index)['candidate_id']; index += 1
            spec = self.proposal(); spec['content'] = '界' * count
            adapter = self.adapter(); before = self.hashes()
            with patch.object(adapter, '_open', return_value=self.k), patch.object(self.k, 'execute', side_effect=BeforeWrite) as writes:
                try:
                    adapter.deliver(cid, spec)
                except BeforeWrite:
                    self.assertEqual(writes.call_count, 1)
                    low, best = count, cid
                except ControlError as exc:
                    self.assertEqual(exc.code, 'LIMIT')
                    self.assertEqual(writes.call_count, 0)
                    self.assertEqual(self.hashes(), before)
                    high = count
                else:
                    self.fail('Expected pre-write interception or capacity rejection')
        self.assertIsNotNone(best)
        result = self.adapter().resume_delivery(best)
        self.assertEqual(result['delivery'], 'RECEIVED')
        retained = self.p.get_candidate(best)
        self.assertEqual(retained['delivery_record']['proposal']['content'], '界' * low)
        candidate = self.k.get('candidate', result['receipts']['propose']['result']['candidate_id'])['record']
        self.assertEqual(candidate['content'], '界' * low)
        hashes = self.hashes()
        self.assertEqual(LearningAdapter(open_store(self.root/'production'), self.config).resume_delivery(best), result)
        self.assertEqual(self.hashes(), hashes)
        self.assertEqual(high, low + 1)
        self.assertLessEqual(len(('界' * high).encode()), 65536)

    def test_invalid_scope_configuration_never_changes_any_store(self):
        before = self.hashes()
        for scope in (None, True, 256, [], {}, '', '-bad', 'a b', 'a\n', 'a\x00', '界', '\ud800', 'a'*257):
            for cls in (KnowledgeAdapter, LearningAdapter):
                with self.subTest(scope=repr(scope), adapter=cls.__name__):
                    with self.assertRaises(ControlError) as exc: cls(self.p, dict(self.config, scope=scope))
                    self.assertEqual(exc.exception.code, 'INVALID_INPUT')
                    self.assertEqual(self.hashes(), before)


if __name__ == '__main__':
    unittest.main(verbosity=2)
