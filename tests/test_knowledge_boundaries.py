"""Boundary regressions using retained P intents and the public K contract."""
import copy
import json
import unittest
from unittest.mock import patch

from control_production_plane import ControlError,model
from control_production_plane.knowledge import KnowledgeAdapter,encoded,feedback_material,key
from test_core import command
import test_knowledge as fixtures
HAS_K=fixtures.HAS_K


@unittest.skipUnless(HAS_K, 'optional K and Ledger packages required')
class KnowledgeBoundaryTests(unittest.TestCase):
    setUp=fixtures.KnowledgeTests.setUp
    op=fixtures.KnowledgeTests.op
    queue=fixtures.KnowledgeTests.queue
    submit=fixtures.KnowledgeTests.submit

    def submitted_result(self, *, exited=True):
        self.a.adopt('example', self.context)
        self.submit()
        state = self.p.get_run('example')
        attempt = state['attempt']
        observed = dict(run_id='example', attempt_id=attempt['attempt_id'], operation_id=attempt['operation_id'],
                        request_digest=attempt['prepared_request']['request_digest'], remote_state='TERMINAL',
                        outcome='SUCCEEDED', exited=exited, evidence_state='SEALED', evidence_ref='demo:original')
        self.p.execute(command('observe', observed))
        return observed, key(self.p.identity['store_id'], state, 'complete_use')

    def conflicting_reply(self, original, *, running=True):
        value = dict(original, remote_state='RUNNING' if running else 'TERMINAL',
                     outcome='UNKNOWN' if running else 'FAILED', exited=not running,
                     evidence_state='STAGING', evidence_ref='demo:later')
        self.p.perform(self.queue('query'), self.spec['binding'],
                       lambda _: dict(response=dict(observation=value), call_closed=True))
        if original['exited']:
            with self.assertRaises(ControlError) as conflict:
                self.p.execute(command('observe', value))
            self.assertEqual(conflict.exception.code, 'CONFLICT')

    def test_terminal_disagreement_blocks_new_feedback_before_intent(self):
        original, cid = self.submitted_result()
        self.conflicting_reply(original, running=False)
        with self.assertRaises(ControlError) as pending:
            self.a.feedback('example', 1, 'synthetic')
        self.assertEqual(pending.exception.code, 'PENDING')
        self.assertNotIn(cid, self.p.get_run('example')['knowledge_calls'])
        self.p.execute(command('observe', dict(original, evidence_ref='demo:confirmed')))
        self.a.feedback('example', 1, 'synthetic')
        self.assertEqual(self.p.get_run('example')['knowledge_calls'][cid]['state'], 'COMMITTED')

    def test_terminal_without_exit_cannot_mask_later_running_feedback(self):
        original, cid = self.submitted_result(exited=False)
        self.conflicting_reply(original)
        with self.assertRaises(ControlError) as pending:
            self.a.feedback('example', 1, 'synthetic')
        self.assertEqual(pending.exception.code, 'PENDING')
        self.assertNotIn(cid, self.p.get_run('example')['knowledge_calls'])
        self.p.execute(command('observe', dict(original, remote_state='RUNNING', outcome='UNKNOWN',
                                              evidence_state='STAGING', evidence_ref='demo:current')))
        self.a.feedback('example', 1, 'synthetic')
        material = self.p.get_run('example')['knowledge_calls'][cid]['request']['body']['material']
        self.assertEqual(material['claimed_outcome'], 'UNKNOWN')

    def check_feedback_recovery(self, *, during_lookup):
        original, cid = self.submitted_result()
        lookup = self.k.get_operation
        def conflict_during_lookup(*args):
            self.conflicting_reply(original)
            return lookup(*args)
        with patch.object(self.a, '_open', return_value=self.k):
            if during_lookup:
                with patch.object(self.k, 'get_operation', side_effect=conflict_during_lookup):
                    with self.assertRaises(ControlError) as blocked:
                        self.a.feedback('example', 1, 'frozen')
            else:
                with patch.object(self.k, 'execute', side_effect=OSError('before K write')):
                    with self.assertRaises(OSError):
                        self.a.feedback('example', 1, 'frozen')
                self.conflicting_reply(original)
                with self.assertRaises(ControlError) as blocked:
                    self.a.resume('example', cid)
        self.assertEqual(blocked.exception.code, 'PENDING')
        call = self.p.get_run('example')['knowledge_calls'][cid]
        self.assertEqual(call['state'], 'PENDING')
        with self.assertRaises(fixtures.KnowledgeError) as missing:
            lookup(call['request']['scope'], 'complete_use', cid)
        self.assertEqual(missing.exception.code, 'NOT_FOUND')
        self.p.execute(command('observe', dict(original, evidence_ref='demo:verified-later')))
        reopened = KnowledgeAdapter(fixtures.open_store(self.root/'production'), self.config)
        first = reopened.resume('example', cid)
        saved = self.p.get_run('example')['knowledge_calls'][cid]
        self.assertEqual(saved['state'], 'COMMITTED')
        self.assertEqual(saved['request'], call['request'])
        self.assertEqual(json.loads(saved['request']['body']['material']['text'])['observation'], original)
        self.assertEqual(reopened.feedback('example', 1, 'frozen')['receipt'], first['receipt'])

    def test_feedback_rechecks_after_original_receipt_lookup(self):
        self.check_feedback_recovery(during_lookup=True)

    def test_feedback_resume_rechecks_before_retrying_missing_write(self):
        self.check_feedback_recovery(during_lookup=False)

    def test_pending_success_cannot_follow_replacement_by_running_observation(self):
        original, cid = self.submitted_result(exited=False)
        with patch.object(self.a, '_open', return_value=self.k), patch.object(
                self.k, 'execute', side_effect=OSError('before K write')):
            with self.assertRaises(OSError):
                self.a.feedback('example', 1, 'initial')
        pending = self.p.get_run('example')['knowledge_calls'][cid]
        self.assertEqual(pending['request']['body']['material']['claimed_outcome'], 'SUCCEEDED')
        running = dict(original, remote_state='RUNNING', outcome='UNKNOWN', evidence_state='STAGING',
                       evidence_ref='demo:running')
        self.p.execute(command('observe', running))
        with self.assertRaises(ControlError) as blocked:
            self.a.resume('example', cid)
        self.assertEqual(blocked.exception.code, 'PENDING')
        self.assertEqual(self.p.get_run('example')['knowledge_calls'][cid], pending)
        self.p.execute(command('observe', dict(original, exited=True, evidence_ref='demo:confirmed')))
        self.a.resume('example', cid)
        saved = self.p.get_run('example')['knowledge_calls'][cid]
        self.assertEqual(saved['state'], 'COMMITTED')
        self.assertEqual(saved['request'], pending['request'])

    def test_committed_feedback_with_lost_reply_can_be_acknowledged_during_conflict(self):
        original, cid = self.submitted_result()
        execute = self.k.execute
        def lost(raw):
            execute(raw)
            raise OSError('after K write')
        with patch.object(self.a, '_open', return_value=self.k):
            with patch.object(self.k, 'execute', side_effect=lost):
                with self.assertRaises(OSError):
                    self.a.feedback('example', 1, 'frozen')
            self.conflicting_reply(original)
            with patch.object(self.k, 'execute', side_effect=AssertionError('duplicate K write')):
                self.a.resume('example', cid)
        call = self.p.get_run('example')['knowledge_calls'][cid]
        self.assertEqual(call['state'], 'COMMITTED')
        self.assertEqual(call['receipt'], self.k.get_operation(call['request']['scope'], 'complete_use', cid)['receipt'])
        self.assertEqual(self.p.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')

    def test_new_feedback_waits_for_rechecked_exit_but_old_receipt_remains(self):
        self.a.adopt('example', self.context)
        self.submit()
        before = self.p.get_run('example')
        attempt = before['attempt']
        exited = dict(run_id='example', attempt_id=attempt['attempt_id'], operation_id=attempt['operation_id'],
                      request_digest=attempt['prepared_request']['request_digest'], remote_state='TERMINAL',
                      outcome='SUCCEEDED', exited=True, evidence_state='SEALED', evidence_ref='demo:first')
        def running():
            query = self.queue('query')
            status = dict(exited, remote_state='RUNNING', outcome='UNKNOWN', exited=False,
                          evidence_state='STAGING', evidence_ref='demo:later')
            self.p.perform(query, self.spec['binding'], lambda p: dict(response=dict(observation=status), call_closed=True))
        self.p.execute(command('observe', exited))
        running()
        with self.assertRaises(ControlError) as blocked:
            self.a.feedback('example', 1, 'synthetic')
        self.assertEqual(blocked.exception.code, 'PENDING')
        cid = key(self.p.identity['store_id'], before, 'complete_use')
        self.assertNotIn(cid, self.p.get_run('example')['knowledge_calls'])
        self.p.execute(command('observe', dict(exited, evidence_ref='demo:verified-again')))
        first = self.a.feedback('example', 1, 'synthetic')
        call = self.p.get_run('example')['knowledge_calls'][cid]
        snapshot = json.loads(call['request']['body']['material']['text'])
        self.assertEqual(snapshot['observation']['evidence_ref'], 'demo:verified-again')
        self.assertIsNone(snapshot['decision'])
        running()
        self.assertEqual(self.a.feedback('example', 1, 'synthetic')['receipt'], first['receipt'])
        self.assertEqual(self.p.get_run('example')['knowledge_calls'][cid], call)

    def test_current_feedback_cannot_use_superseded_exit_proof(self):
        original, cid = self.submitted_result()
        later = dict(original, exited=False, evidence_ref='demo:no-exit')
        self.p.perform(self.queue('query'), self.spec['binding'], lambda p:
                       dict(response=dict(observation=later), call_closed=True))
        with self.assertRaises(ControlError) as blocked:
            self.a.feedback('example', 1, 'frozen')
        self.assertEqual(blocked.exception.code, 'PENDING')
        self.assertNotIn(cid, self.p.get_run('example')['knowledge_calls'])
        self.p.execute(command('observe', dict(original, evidence_ref='demo:confirmed')))
        self.a.feedback('example', 1, 'frozen')

    def delayed_query(self):
        action = self.queue('query')
        self.p.perform(action, self.spec['binding'], lambda p:
                       dict(response=dict(transport_error='InterruptedResult'), call_closed=True))
        return action

    def complete_query(self, action, observed, **changes):
        value = dict(observed, evidence_ref='cli:' + action, **changes)
        self.p.execute(command('respond', dict(action_id=action, call_closed=True,
            response=dict(observation=value, call_id=action, response_sha256='f'*64))))

    def old_feedback(self, *, delivery=None, cli=False):
        self.a.adopt('example', self.context)
        self.submit()
        state = self.p.get_run('example')
        attempt = state['attempt']
        observed = dict(run_id='example', attempt_id=attempt['attempt_id'], operation_id=attempt['operation_id'],
            request_digest=attempt['prepared_request']['request_digest'], remote_state='TERMINAL',
            outcome='FAILED', exited=True, evidence_state='STAGING', evidence_ref='demo:first')
        earlier = self.delayed_query()
        if cli:
            action = self.delayed_query()
            self.complete_query(action, observed)
            observed = self.p.get_action(action)['response']['observation']
        self.p.execute(command('observe', observed))
        cid = key(self.p.identity['store_id'], state, 'complete_use')
        if delivery:
            execute = self.k.execute
            def interrupt(raw):
                if delivery == 'committed':
                    execute(raw)
                raise OSError('Synthetic interrupted K delivery')
            with patch.object(self.a, '_open', return_value=self.k), patch.object(self.k, 'execute', side_effect=interrupt):
                with self.assertRaises(OSError):
                    self.a.feedback('example', 1, 'frozen')
        later = self.delayed_query()
        last = self.delayed_query()
        self.p.execute(command('revise', dict(run_id='example', expected_revision=1, plan=self.spec['plan'])))
        return self.p.get_revision('example', 1), cid, earlier, later, last

    def test_old_feedback_checks_late_running_even_after_new_observation(self):
        old, cid, _, later, last = self.old_feedback()
        observed = old['attempt']['observation']
        self.a.adopt('example', self.context)
        self.submit()
        new = self.p.get_run('example')['attempt']
        self.complete_query(later, observed, remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.p.execute(command('observe', dict(observed, attempt_id=new['attempt_id'], operation_id=new['operation_id'],
            request_digest=new['prepared_request']['request_digest'], evidence_ref='demo:new')))
        with self.assertRaises(ControlError) as blocked:
            self.a.feedback('example', 1, 'frozen')
        self.assertEqual(blocked.exception.code, 'PENDING')
        self.assertNotIn(cid, self.p.get_run('example')['knowledge_calls'])
        self.complete_query(last, observed)
        self.a.feedback('example', 1, 'frozen')
        material = self.p.get_run('example')['knowledge_calls'][cid]['request']['body']['material']
        self.assertEqual(json.loads(material['text'])['observation'], observed)
        self.assertEqual(self.p.get_revision('example', 1), old)

    def test_old_pending_feedback_rechecks_after_lookup_then_uses_original_bytes(self):
        old, cid, _, later, last = self.old_feedback(delivery='pending', cli=True)
        observed = old['attempt']['observation']
        pending = self.p.get_run('example')['knowledge_calls'][cid]
        lookup = self.k.get_operation
        def late(*args):
            self.complete_query(later, observed, outcome='CANCELLED')
            return lookup(*args)
        with patch.object(self.a, '_open', return_value=self.k), patch.object(
                self.k, 'get_operation', side_effect=late), patch.object(self.k, 'execute', wraps=self.k.execute) as write:
            with self.assertRaises(ControlError) as blocked:
                self.a.resume('example', cid)
            self.assertEqual(blocked.exception.code, 'PENDING')
            write.assert_not_called()
        self.assertEqual(self.p.get_run('example')['knowledge_calls'][cid], pending)
        self.complete_query(last, observed)
        reopened = KnowledgeAdapter(fixtures.open_store(self.root/'production'), self.config)
        reopened.resume('example', cid)
        saved = self.p.get_run('example')['knowledge_calls'][cid]
        self.assertEqual(saved['state'], 'COMMITTED')
        self.assertEqual(saved['request'], pending['request'])
        self.assertEqual(self.p.get_revision('example', 1), old)

    def test_old_feedback_cannot_be_cleared_by_another_operation(self):
        old, cid, _, later, last = self.old_feedback(cli=True)
        observed = old['attempt']['observation']
        self.complete_query(later, observed, exited=False)
        self.complete_query(last, observed, operation_id='wrong:operation')
        with self.assertRaises(ControlError) as blocked:
            self.a.feedback('example', 1, 'frozen')
        self.assertEqual(blocked.exception.code, 'PENDING')
        self.assertNotIn(cid, self.p.get_run('example')['knowledge_calls'])

    def test_old_feedback_ignores_earlier_dispatch_and_next_attempt(self):
        old, cid, earlier, _, _ = self.old_feedback(cli=True)
        observed = old['attempt']['observation']
        self.complete_query(earlier, observed, remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.a.adopt('example', self.context)
        self.submit()
        new = self.p.get_run('example')['attempt']
        self.complete_query(self.delayed_query(), observed, attempt_id=new['attempt_id'], operation_id=new['operation_id'],
            request_digest=new['prepared_request']['request_digest'], remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.a.feedback('example', 1, 'frozen')
        saved = self.p.get_run('example')['knowledge_calls'][cid]
        self.assertEqual(json.loads(saved['request']['body']['material']['text'])['observation'], observed)
        self.assertEqual(self.p.get_revision('example', 1), old)

    def test_old_committed_feedback_ack_survives_late_conflict(self):
        old, cid, _, later, _ = self.old_feedback(delivery='committed')
        self.complete_query(later, old['attempt']['observation'], outcome='CANCELLED')
        with patch.object(self.a, '_open', return_value=self.k), patch.object(
                self.k, 'execute', side_effect=AssertionError('duplicate K write')):
            self.a.resume('example', cid)
        self.assertEqual(self.p.get_run('example')['knowledge_calls'][cid]['state'], 'COMMITTED')
        self.assertEqual(self.p.get_revision('example', 1), old)

    def test_invalid_context_rejected_before_intent_then_same_attempt_can_continue(self):
        attempt=self.p.get_run('example')['attempt']['attempt_id']
        bad=dict(self.context, Invalid='locally invalid key')
        with self.assertRaises(ControlError):self.a.adopt('example',bad)
        self.assertNotIn('knowledge_calls',self.p.get_run('example'))
        self.a.adopt('example',self.context)
        self.assertEqual(self.p.get_run('example')['attempt']['attempt_id'],attempt)

    def test_cancel_during_receipt_lookup_blocks_new_adoption(self):
        original=self.k.get_operation
        def changed(scope,operation,request_id):
            if operation=='start_use':
                self.p.execute(command('cancel',dict(run_id='example',reason='Cancel while read-only lookup was pending')))
            return original(scope,operation,request_id)
        with patch.object(self.a,'_open',return_value=self.k),patch.object(self.k,'get_operation',side_effect=changed):
            with self.assertRaises(ControlError):self.a.adopt('example',self.context)
        call=next(iter(self.p.get_run('example')['knowledge_calls'].values()))
        with self.assertRaises(fixtures.KnowledgeError) as absent:
            original(call['request']['scope'],'start_use',call['request']['request_id'])
        self.assertEqual(absent.exception.code,'NOT_FOUND')

    def test_revision_during_receipt_lookup_keeps_old_use_unsent(self):
        original=self.k.get_operation
        def changed(scope,operation,request_id):
            if operation=='start_use':
                self.p.execute(command('revise',dict(run_id='example',expected_revision=1,plan=self.spec['plan'])))
            return original(scope,operation,request_id)
        with patch.object(self.a,'_open',return_value=self.k),patch.object(self.k,'get_operation',side_effect=changed):
            with self.assertRaises(ControlError):self.a.adopt('example',self.context)
        call=next(iter(self.p.get_run('example')['knowledge_calls'].values()))
        with self.assertRaises(fixtures.KnowledgeError) as absent:
            original(call['request']['scope'],'start_use',call['request']['request_id'])
        self.assertEqual(absent.exception.code,'NOT_FOUND')
        self.a.adopt('example',self.context)
        self.assertEqual(self.p.get_run('example')['revision'],2)

    def test_feedback_bound_covers_maximum_acceptance_conditions(self):
        import hashlib
        from control_production_plane import initialize
        self.p=initialize(self.root/'large-production')
        self.spec['goal']['acceptance']=[str(i)+':'+'x'*2040 for i in range(32)]
        self.p.execute(command('create',self.spec))
        self.a=KnowledgeAdapter(self.p,self.config)
        self.a.adopt('example',self.context)
        self.submit()
        state=self.p.get_run('example');attempt=state['attempt'];plan=state['plan']
        self.p.execute(command('observe',dict(run_id='example',attempt_id=attempt['attempt_id'],operation_id=attempt['operation_id'],
            request_digest=attempt['prepared_request']['request_digest'],remote_state='TERMINAL',exited=True,outcome='SUCCEEDED',evidence_state='SEALED',evidence_ref='synthetic:evidence')))
        source=dict(schema_version='lh-artifact-source-v1',producer=state['binding']['producer'],operation_id=attempt['operation_id'],
            request_digest=attempt['prepared_request']['request_digest'],seal_id='synthetic:seal',seal_sha256='a'*64,status_sha256='b'*64,
            workspace=dict(schema_version='lh-workspace-edit-v1',source_ref=plan['source_ref'],source_commit=plan['source_commit'],relative_path=plan['relative_path'],
                validation_ref=plan['validation_ref'],before_sha256=plan['expected_sha256'],after_sha256=hashlib.sha256(plan['content'].encode()).hexdigest(),
                scope='TASK_OWNED_COPY',original_modified=False,read_back_verified=True,validation_succeeded=True,edited_file_unchanged_by_validation=True))
        candidate_input = dict(run_id='example', attempt_id=attempt['attempt_id'], artifact_id='synthetic:artifact',
            version_id='synthetic:version', source=source, readback_ref='synthetic:readback', receipt_sha256='c'*64)
        for conflict in (dict(reconcile_id='demo:round'), dict(outcome='FAILED')):
            with self.assertRaises(ControlError) as error:
                self.p.execute(command('candidate', dict(candidate_input, source=dict(source, **conflict))))
            self.assertEqual(error.exception.code, 'IDENTITY_CONFLICT')
        self.p.execute(command('candidate', candidate_input))
        candidate=self.p.get_run('example')['attempt']['candidate']
        decision=dict(run_id='example',attempt_id=attempt['attempt_id'],candidate_digest=model.digest(candidate),actor='example:reviewer',decision='ACCEPT',reason='Synthetic bounded acceptance',
            checks=[dict(condition=c,passed=True,evidence_ref='synthetic:evidence') for c in state['goal']['acceptance']])
        self.p.execute(command('decide',decision))
        self.a.feedback('example',1,'Maximum-size synthetic acceptance snapshot')
        state=self.p.get_run('example')
        call=state['knowledge_calls'][key(self.p.identity['store_id'],state,'complete_use')]
        material=call['request']['body']['material']
        self.assertLessEqual(len(material['text'].encode()),65536)
        read=self.k.read_material(call['receipt']['result']['material_id'])
        self.assertTrue(read['content_verified'])
        facts=json.loads(material['text'])
        self.assertEqual(facts['decision']['decision'],'ACCEPT')
        self.assertEqual(facts['decision']['document_sha256'],model.digest(decision))
        self.assertEqual(len(facts['decision']['checks']),32)
        self.assertEqual([x['condition_sha256'] for x in facts['decision']['checks']],
                         [hashlib.sha256(x['condition'].encode()).hexdigest() for x in decision['checks']])
        self.assertEqual(state['attempt']['decision'],decision)
        self.assertEqual(state['attempt']['candidate'],candidate)
        full=copy.deepcopy(facts);digest=full.pop('full_snapshot_sha256');full.pop('snapshot_format')
        full['candidate']=candidate;full['decision']=decision
        self.assertEqual(hashlib.sha256(encoded(full)).hexdigest(),digest)

    def test_context_shape_limits_and_unicode_reject_before_any_lookup(self):
        cases=[None,[],{'project':'example','bad':True},{'project':'example','bad':''},
               {'project':'example','bad':'\x00'}, {'project':'example','bad':'界'*86},
               {str(i):'x' for i in range(17)}, {'project':'example','bad':'\ud800'}]
        for context in cases:
            with self.subTest(context=repr(context)),patch.object(self.a,'_open',side_effect=AssertionError('must reject locally')):
                with self.assertRaises(ControlError):self.a.adopt('example',context)
        self.assertNotIn('knowledge_calls',self.p.get_run('example'))

    def test_maximum_k_conditions_fit_p_selection_and_keep_exact_binding(self):
        conditions={'project':'example',**{'field_'+str(i):'x'*256 for i in range(15)}}
        proposed=self.k.execute(encoded(dict(schema='operational-knowledge-v1',scope='example:reviewer',operation='propose',request_id='request:wide-propose',
            body=dict(proposal_id='proposal:wide',kind='guidance',content='Wide condition fixture',conditions=conditions,material_ids=['material:example']))))['receipt']['result']
        version=self.k.execute(encoded(dict(schema='operational-knowledge-v1',scope='example:reviewer',operation='review',request_id='request:wide-review',
            body=dict(candidate_id=proposed['candidate_id'],candidate_sha256=proposed['candidate_sha256'],decision='ACCEPT',reviewer='example:reviewer',reason='Bounded condition fixture',evidence_material_ids=['material:example']))))['receipt']['result']['version_id']
        selected=self.a.selection(version,conditions)
        self.assertEqual(selected['conditions'],conditions)
        plan=copy.deepcopy(self.spec['plan']);plan['knowledge']['items']=[selected['item']]
        self.p.execute(command('revise',dict(run_id='example',expected_revision=1,plan=plan)))
        self.a.adopt('example',conditions)
        state=self.p.get_run('example');use=state['knowledge_calls'][state['attempt']['knowledge_use']]
        self.assertEqual(use['request']['body']['context'],conditions)
        self.assertTrue(selected['item']['scope'].startswith('conditions-sha256:'))

    def test_cancel_after_lookup_before_k_ack_preserves_receipt_but_blocks_submission(self):
        original=self.k.execute
        def execute(raw):
            self.p.execute(command('cancel',dict(run_id='example',reason='Cancel concurrent with in-flight K registration')))
            return original(raw)
        with patch.object(self.a,'_open',return_value=self.k),patch.object(self.k,'execute',side_effect=execute):
            self.a.adopt('example',self.context)
        state=self.p.get_run('example');call=state['knowledge_calls'][state['attempt']['knowledge_use']]
        self.assertEqual(call['state'],'COMMITTED')
        self.assertTrue(state['cancel'])
        with self.assertRaises(ControlError):self.queue('prepare')
        self.assertEqual(state['counters']['attempts'],0)
        self.a.feedback('example',1,'Registered use was cancelled before execution')
        state=self.p.get_run('example');feedback=state['knowledge_calls'][key(self.p.identity['store_id'],state,'complete_use')]
        self.assertEqual(feedback['request']['body']['material']['claimed_outcome'],'UNKNOWN')
        self.assertFalse(json.loads(feedback['request']['body']['material']['text'])['submission_recorded'])

    def test_small_feedback_remains_byte_compatible_with_previous_contract(self):
        self.a.adopt('example',self.context)
        state=self.p.get_run('example');a=state['attempt'];use=state['knowledge_calls'][a['knowledge_use']]['request']['body']
        expected=dict(run_id=state['run_id'],revision=state['revision'],attempt_id=a['attempt_id'],operation_id=a['operation_id'],
            goal_digest=state['goal_digest'],plan_sha256=model.digest(state['plan']),submission_recorded=a['submission_recorded'],
            observation=a['observation'],candidate=a.get('candidate'),decision=a.get('decision'),cancel=state['cancel'],maintenance_stop=a.get('maintenance_stop'),notes='same snapshot')
        self.assertEqual(feedback_material(self.p.identity['store_id'],state,use,'same snapshot')['text'].encode(),encoded(expected))
