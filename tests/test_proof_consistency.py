"""Proofs must not erase retained execution facts across separate transactions."""
import unittest

from control_production_plane import ControlError, model
import test_core as core


class ProofConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = core.CoreTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.fixture.prepare()

    def failed_submit(self, *, transport=False):
        action = self.fixture.queue('submit')
        def invoke(payload):
            if transport:
                raise RuntimeError('Synthetic transport uncertainty')
            return dict(response={'remote_error': 'IO_UNCERTAIN'}, call_closed=True)
        if transport:
            with self.assertRaises(ControlError):
                self.store.perform(action, self.fixture.spec['binding'], invoke)
        else:
            self.store.perform(action, self.fixture.spec['binding'], invoke)
        return action

    def prove(self, action, *, transport=False):
        attempt = self.store.get_run('example')['attempt']
        body = dict(action_id=action, evidence_ref='demo:independent-proof')
        if not transport:
            body.update(operation_id=attempt['operation_id'],
                        request_digest=attempt['prepared_request']['request_digest'])
        return self.store.execute(core.command('not_started' if transport else 'confirm_not_accepted', body))

    def stop(self):
        state = self.store.get_run('example'); attempt = state['attempt']
        body = dict(run_id='example', attempt_id=attempt['attempt_id'], operation_id=attempt['operation_id'],
                    request_digest=attempt['prepared_request']['request_digest'], binding_digest=model.digest(state['binding']),
                    future_start_blocked=True, tree_exited=True, writers_stopped=True,
                    effect_scope='TASK_OWNED_COPY', evidence_ref='demo:maintenance-exit-proof')
        self.store.execute(core.command('confirm_stopped', body))

    def test_saved_running_response_blocks_non_acceptance_before_observe_commit(self):
        action = self.failed_submit()
        query = self.fixture.queue('query')
        observation = self.fixture.observation(remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.store.perform(query, self.fixture.spec['binding'],
                           lambda p: dict(response={'observation': observation}, call_closed=True))
        # Model a process exit between respond and the adapter's observe command.
        self.assertIsNone(self.store.get_run('example')['attempt']['observation'])
        before = self.store.get_run('example'); original = self.store.get_action(action)
        with self.assertRaises(ControlError):
            self.prove(action)
        self.assertEqual(self.store.get_run('example'), before)
        self.assertEqual(self.store.get_action(action), original)

    def test_saved_running_response_blocks_no_start_even_after_later_not_found(self):
        action = self.failed_submit(transport=True)
        query = self.fixture.queue('query')
        observation = self.fixture.observation(remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.store.perform(query, self.fixture.spec['binding'],
                           lambda p: dict(response={'observation': observation}, call_closed=True))
        self.store.execute(core.command('observe', dict(observation, remote_state='NOT_FOUND', evidence_state='UNKNOWN')))
        before = self.store.get_run('example')
        with self.assertRaises(ControlError):
            self.prove(action, transport=True)
        self.assertEqual(self.store.get_run('example'), before)

    def test_stop_proof_cannot_be_combined_with_non_acceptance_to_reopen_task(self):
        action = self.failed_submit(); self.stop()
        before = self.store.get_run('example'); original = self.store.get_action(action)
        with self.assertRaises(ControlError):
            self.prove(action)
        self.assertEqual(self.store.get_run('example'), before)
        self.assertEqual(self.store.get_action(action), original)
        with self.assertRaises(ControlError):
            self.fixture.queue('submit')

    def test_stop_proof_cannot_be_combined_with_no_start_to_reopen_task(self):
        action = self.failed_submit(transport=True)
        self.store.execute(core.command('close_call', dict(action_id=action, evidence_ref='demo:closed')))
        self.stop(); before = self.store.get_run('example')
        with self.assertRaises(ControlError):
            self.prove(action, transport=True)
        self.assertEqual(self.store.get_run('example'), before)

    def test_legacy_released_stopped_record_cannot_queue_dispatch_or_revise_unknown(self):
        waiting = self.fixture.queue('prepare')
        action = self.failed_submit(); self.stop()
        # Model a record saved by the previous release, before this proof guard.
        from unittest.mock import patch
        with patch.object(self.store, '_require_no_execution_observed', return_value=None):
            self.prove(action)
        before = self.store.get_run('example')
        self.assertFalse(before['attempt']['submission_recorded'])
        self.assertIn('maintenance_stop', before['attempt'])
        for kind in ('prepare', 'submit'):
            with self.subTest(kind=kind), self.assertRaises(ControlError):
                self.fixture.queue(kind)
        calls = []
        with self.assertRaises(ControlError):
            self.store.perform(waiting, self.fixture.spec['binding'], lambda p: calls.append(p))
        self.assertEqual(calls, [])
        with self.assertRaises(ControlError):
            self.store.execute(core.command('revise', dict(run_id='example', expected_revision=1, plan=before['plan'])))
        self.assertEqual(self.store.get_run('example'), before)

    def test_retained_not_found_response_does_not_permanently_block_independent_proof(self):
        action = self.failed_submit()
        query = self.fixture.queue('query')
        observation = self.fixture.observation(remote_state='NOT_FOUND', outcome='UNKNOWN', exited=False)
        observation['evidence_state'] = 'UNKNOWN'
        self.store.perform(query, self.fixture.spec['binding'],
                           lambda p: dict(response={'observation': observation}, call_closed=True))
        self.prove(action)
        retry = self.fixture.queue('submit'); calls = []
        self.store.perform(retry, self.fixture.spec['binding'],
                           lambda p: (calls.append(p) or dict(response={'accepted': True}, call_closed=True)))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.get_run('example')['counters']['attempts'], 1)

    def test_no_start_then_late_query_cannot_open_another_execution(self):
        submit = self.failed_submit(transport=True)
        query = self.fixture.queue('query')
        self.store.execute(core.command('dispatch', dict(action_id=query, observed_binding=self.fixture.spec['binding'])))
        self.prove(submit, transport=True)
        retry = self.fixture.queue('submit')
        running = self.fixture.observation(remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.store.execute(core.command('respond', dict(action_id=query, response=dict(observation=running), call_closed=True)))
        before = self.store.get_run('example')
        calls = []
        with self.assertRaises(ControlError):
            self.store.perform(retry, before['binding'], lambda payload:
                (calls.append(payload) or dict(response={'accepted': True}, call_closed=True)))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get_run('example'), before)
        self.assertEqual(self.store.get_action(retry)['state'], 'QUEUED')
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        self.assertEqual(self.store.get_action(query)['response']['observation'], running)
        self.assertTrue(self.store.get_action(submit)['call_closed'])
        with self.assertRaises(ControlError):
            self.store.execute(core.command('revise', dict(run_id='example', expected_revision=1, plan=before['plan'])))

    def test_wrong_call_in_retained_error_cannot_release_business_reservation(self):
        submit = self.fixture.queue('submit')
        error = dict(remote_error='IO_UNCERTAIN', call_id=self.fixture.queue('query'), response_sha256='4'*64)
        self.store.perform(submit, self.fixture.spec['binding'], lambda p: dict(response=error, call_closed=True))
        before = self.store.get_run('example')
        with self.assertRaises(ControlError):
            self.prove(submit)
        self.assertEqual(self.store.get_run('example'), before)
        self.assertEqual(self.store.get_action(submit)['response'], error)
        with self.assertRaises(ControlError):
            self.fixture.queue('submit')

    def test_late_execution_blocks_other_runs_until_matching_query_exit(self):
        submit = self.failed_submit()
        self.prove(submit)
        spec = core.sample('separate')
        self.store.execute(core.command('create', spec))
        waiting = self.fixture.queue('prepare', 'separate')
        def query(observation, closed=True):
            action = self.fixture.queue('query')
            self.store.perform(action, spec['binding'], lambda p:
                dict(response=dict(observation=observation), call_closed=closed))
            return action
        def blocked():
            with self.assertRaises(ControlError):
                self.store.perform(waiting, spec['binding'], core.ready)
            self.assertEqual(self.store.get_action(waiting)['state'], 'QUEUED')
        query(self.fixture.observation(remote_state='RUNNING', outcome='UNKNOWN', exited=False))
        blocked()
        exit_fact = self.fixture.observation()
        for change in (dict(request_digest='0'*64), dict(exited=1), dict(operation_id='other'),
                       dict(outcome='INVALID'), dict(evidence_ref='')):
            with self.subTest(change=change):
                query(dict(exit_fact, **change))
                blocked()
        final = query(exit_fact, closed=False)
        blocked()
        self.store.execute(core.command('close_call', dict(action_id=final, evidence_ref='demo:both-streams')))
        before = self.store.get_run('example')
        self.store.perform(waiting, spec['binding'], core.ready)
        self.assertEqual(self.store.get_run('example'), before)
        self.assertEqual(self.store.recover('example')['next_step'], 'REVIEW_OBSERVED_RESULT')
        with self.assertRaises(ControlError):
            self.fixture.queue('submit')

    def test_old_attempt_response_does_not_block_new_attempt_proof(self):
        action = self.fixture.queue('submit')
        observation = self.fixture.observation(remote_state='TERMINAL', outcome='FAILED', exited=True)
        self.store.perform(action, self.fixture.spec['binding'],
                           lambda p: dict(response={'observation': observation}, call_closed=True))
        self.store.execute(core.command('observe', observation))
        self.store.execute(core.command('revise', dict(run_id='example', expected_revision=1, plan=self.fixture.spec['plan'])))
        self.fixture.prepare(); failed = self.failed_submit(); self.prove(failed)
        current = self.store.get_run('example')
        self.assertEqual(current['revision'], 2)
        self.assertEqual(current['counters']['attempts'], 1)
        self.assertFalse(current['attempt']['submission_recorded'])
        self.assertEqual(self.store.get_action(action)['response']['observation'], observation)

    def test_released_attempt_exit_cannot_hide_a_later_running_query(self):
        self.prove(self.failed_submit())
        separate = core.sample('separate')
        self.store.execute(core.command('create', separate))
        waiting = self.fixture.queue('prepare', 'separate')
        # Queue order is the reverse of dispatch order. Reopening and
        # replaying the original exit must not make it the latest fact.
        later = self.fixture.queue('query')
        first = self.fixture.queue('query')
        exited = self.fixture.observation()
        running = self.fixture.observation(remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        def respond(action, observation):
            self.store.perform(action, separate['binding'], lambda p:
                dict(response=dict(observation=observation), call_closed=True))
        respond(first, exited)
        self.assertEqual(self.store.recover('example')['next_step'], 'REVIEW_OBSERVED_RESULT')
        respond(later, running)
        self.store = core.open_store(self.fixture.path)
        self.store.execute(core.command('respond', dict(action_id=first, response=dict(observation=exited),
                                                       call_closed=True), 'response:' + first))
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        with self.assertRaises(ControlError):
            self.store.perform(waiting, separate['binding'], core.ready)
        self.assertEqual(self.store.get_action(waiting)['state'], 'QUEUED')
        respond(self.fixture.queue('query'), exited)
        self.store.perform(waiting, separate['binding'], core.ready)
        self.assertEqual(self.store.get_action(later)['response']['observation'], running)
        self.assertFalse(self.store.get_run('example')['attempt']['submission_recorded'])

    def test_recovered_old_exit_does_not_supersede_newer_dispatch(self):
        self.prove(self.failed_submit())
        first = self.fixture.queue('query')
        self.store.execute(core.command('dispatch', dict(action_id=first, observed_binding=self.fixture.spec['binding'])))
        running = self.fixture.observation(remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.store.perform(self.fixture.queue('query'), self.fixture.spec['binding'], lambda p:
                           dict(response=dict(observation=running), call_closed=True))
        self.store.execute(core.command('respond', dict(action_id=first,
            response=dict(observation=self.fixture.observation()), call_closed=True)))
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        current = self.fixture.queue('query')
        self.store.perform(current, self.fixture.spec['binding'], lambda p:
                           dict(response=dict(observation=self.fixture.observation()), call_closed=True))
        self.assertEqual(self.store.recover('example')['next_step'], 'REVIEW_OBSERVED_RESULT')

    def revised_query(self, *, released=False, stop=False, earlier=False):
        submit = self.failed_submit()
        if released:
            self.prove(submit)
        if stop:
            self.stop()
        original = self.fixture.observation()
        if not (released or earlier):
            self.store.execute(core.command('observe', original))
        gap = self.fixture.queue('query')
        self.store.perform(gap, self.fixture.spec['binding'], lambda p:
                           dict(response={'transport_error': 'Delayed'}, call_closed=True))
        if earlier:
            self.store.execute(core.command('observe', original))
        self.store.execute(core.command('revise', dict(run_id='example', expected_revision=1, plan=self.fixture.spec['plan'])))
        return gap, original, self.store.get_revision('example', 1)

    def late_status(self, gap, original, **changes):
        value = dict(original, evidence_ref='cli:' + gap, **changes)
        self.store.execute(core.command('respond', dict(action_id=gap, call_closed=True,
            response=dict(observation=value, call_id=gap, response_sha256='f'*64))))

    def old_query(self, original, kind='query'):
        import uuid
        query = str(uuid.uuid4())
        self.store.execute(core.command('queue', dict(run_id='example', attempt_id=original['attempt_id'],
                                                      action_id=query, kind=kind)))
        return query

    def superseded_query(self):
        submit = self.failed_submit()
        gap = self.fixture.queue('query')
        self.store.perform(gap, self.fixture.spec['binding'], lambda p:
                           dict(response={'transport_error': 'Delayed'}, call_closed=True))
        self.prove(submit)
        self.failed_submit()
        self.late_status(gap, self.fixture.observation())
        return self.store.get_action(gap)['response']['observation']

    def test_explicit_observe_cannot_promote_superseded_cli_result(self):
        old = self.superseded_query()
        before = self.store.get_run('example')
        with self.assertRaises(ControlError) as rejected:
            self.store.execute(core.command('observe', old))
        self.assertEqual(rejected.exception.code, 'CONFLICT')
        self.assertEqual(self.store.get_run('example'), before)

    def test_legacy_exit_before_resubmission_requires_fresh_status(self):
        old = self.superseded_query()
        # Model a cache saved by the earlier controller on receipt of a late reply.
        with self.store._connection() as db:
            state = self.store._load(db, 'example')
            state['attempt']['observation'] = old
            self.store._save(db, state)
            db.commit()
        self.store = core.open_store(self.fixture.path)
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        self.store.execute(core.command('create', core.sample('separate')))
        waiting = self.fixture.queue('prepare', 'separate')
        with self.assertRaises(ControlError):
            self.store.perform(waiting, state['binding'], core.ready)
        with self.assertRaises(ControlError):
            self.store.execute(core.command('revise', dict(run_id='example', expected_revision=1, plan=state['plan'])))
        running = self.fixture.observation(remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.store.execute(core.command('observe', running))
        self.assertEqual(self.store.get_run('example')['attempt']['observation'], running)
        self.store.execute(core.command('observe', self.fixture.observation(outcome='CANCELLED')))
        self.store.perform(waiting, state['binding'], core.ready)

    def test_original_query_survives_failed_repreparation_and_revision(self):
        submit = self.failed_submit()
        original = self.fixture.observation()
        gap = self.fixture.queue('query')
        binding = self.fixture.spec['binding']
        self.store.perform(gap, binding, lambda p: dict(response={'transport_error': 'Delayed'}, call_closed=True))
        self.prove(submit)
        self.store.perform(self.fixture.queue('prepare'), binding, lambda p:
                           dict(response={'state': 'FAILED'}, call_closed=True))
        self.store.execute(core.command('revise', dict(run_id='example', expected_revision=1, plan=self.fixture.spec['plan'])))
        frozen = self.store.get_revision('example', 1)
        self.assertIsNone(frozen['attempt']['prepared_request'])
        self.late_status(gap, original, remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        conflict, = self.store.recover('example')['historical_conflicts']
        self.assertTrue(conflict['query_allowed'])
        self.assertTrue(conflict['blocks_other_runs'])
        self.store.perform(self.old_query(original), binding, lambda p:
                           dict(response={'observation': original}, call_closed=True))
        result, = self.store.recover('example')['historical_conflicts']
        self.assertEqual(result['reason'], 'UNEXPECTED_EXECUTION')
        self.assertFalse(result['blocks_other_runs'])
        self.assertFalse(result['query_allowed'])
        self.assertEqual(self.store.get_revision('example', 1), frozen)
        self.assertEqual(self.store.get_run('example')['counters']['attempts'], 0)

    def test_late_old_running_holds_queued_submit_until_exact_query(self):
        gap, original, old = self.revised_query()
        self.fixture.prepare()
        submit = self.fixture.queue('submit')
        self.late_status(gap, original, remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.store = core.open_store(self.fixture.path)
        before = self.store.get_run('example')
        calls = []
        def invoke(payload):
            calls.append(payload)
            return dict(response={'accepted': True}, call_closed=True)
        def blocked():
            with self.assertRaises(ControlError) as held:
                self.store.perform(submit, before['binding'], invoke)
            self.assertEqual(held.exception.code, 'PENDING')
            self.assertEqual(self.store.get_action(submit)['state'], 'QUEUED')
            self.assertEqual(calls, [])
        blocked()
        self.assertEqual(self.store.get_run('example'), before)
        for kind in ('prepare', 'submit', 'cancel'):
            with self.assertRaises(ControlError):
                self.old_query(original, kind)
        for changes in (dict(operation_id='demo:other'), dict(request_digest='0'*64), dict(exited=1)):
            self.store.perform(self.old_query(original), before['binding'], lambda p:
                               dict(response=dict(observation=dict(original, **changes)), call_closed=True))
            blocked()
        q = self.old_query(original)
        self.store.perform(q, before['binding'], lambda p: dict(response=dict(observation=original), call_closed=False))
        blocked()
        self.store.execute(core.command('close_call', dict(action_id=q, evidence_ref='demo:closed')))
        with self.assertRaises(ControlError):
            self.old_query(original)
        self.store.perform(submit, before['binding'], invoke)
        self.assertEqual(calls, [before['attempt']['prepared_request']])
        self.assertEqual(self.store.get_revision('example', 1), old)
        self.assertEqual(self.store.get_run('example')['counters']['attempts'], 2)

    def test_earlier_old_status_does_not_block_new_attempt(self):
        gap, original, old = self.revised_query(earlier=True)
        self.late_status(gap, original, remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.assertEqual(self.store.recover('example')['next_step'], 'CONTINUE_UNSENT_PLAN')
        with self.assertRaises(ControlError):
            self.old_query(original)
        self.fixture.submit()
        self.assertEqual(self.store.get_revision('example', 1), old)

    def test_late_old_unconfirmed_exit_holds_other_run_across_revisions(self):
        gap, original, old = self.revised_query()
        self.store.execute(core.command('revise', dict(run_id='example', expected_revision=2, plan=self.fixture.spec['plan'])))
        spec = core.sample('separate')
        self.store.execute(core.command('create', spec))
        waiting = self.fixture.queue('prepare', 'separate')
        self.late_status(gap, original, exited=False)
        with self.assertRaises(ControlError) as held:
            self.store.perform(waiting, spec['binding'], core.ready)
        self.assertEqual(held.exception.code, 'PENDING')
        advice = self.store.recover('example')
        self.assertEqual(advice['next_step'], 'QUERY_ORIGINAL_TASK')
        self.assertEqual(advice['historical_conflicts'][0]['revision'], 1)
        self.assertEqual(advice['historical_conflicts'][0]['attempt_id'], original['attempt_id'])
        q = self.old_query(original)
        self.store.perform(q, spec['binding'], lambda p: dict(response=dict(observation=original), call_closed=True))
        self.store.perform(waiting, spec['binding'], core.ready)
        self.assertNotIn('historical_conflicts', self.store.recover('example'))
        self.assertEqual(self.store.get_revision('example', 1), old)

    def test_old_outcome_conflict_blocks_same_run_but_not_independent_work(self):
        gap, original, old = self.revised_query()
        self.late_status(gap, original, outcome='CANCELLED')
        with self.assertRaises(ControlError) as held:
            self.fixture.queue('prepare')
        self.assertEqual(held.exception.code, 'PENDING')
        self.store.execute(core.command('create', core.sample('separate')))
        self.store.perform(self.fixture.queue('prepare', 'separate'), old['binding'], core.ready)
        stale = self.old_query(original)
        self.store.perform(self.old_query(original), old['binding'], lambda p:
                           dict(response=dict(observation=original), call_closed=True))
        with self.assertRaises(ControlError):
            self.store.perform(stale, old['binding'], lambda p: self.fail('Stale historical query dispatched'))
        self.fixture.prepare()

    def test_late_old_execution_cannot_be_bypassed_by_another_revision(self):
        gap, original, old = self.revised_query()
        self.late_status(gap, original, remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        revise = core.command('revise', dict(run_id='example', expected_revision=2, plan=old['plan']))
        with self.assertRaises(ControlError) as held:
            self.store.execute(revise)
        self.assertEqual(held.exception.code, 'PENDING')
        self.store.perform(self.old_query(original), old['binding'], lambda p:
                           dict(response=dict(observation=original), call_closed=True))
        self.store.execute(revise)
        self.assertEqual(self.store.get_run('example')['revision'], 3)

    def test_released_old_attempt_cannot_free_an_execution_or_grant_new_budget(self):
        gap, original, old = self.revised_query(released=True)
        self.late_status(gap, original, remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.store.execute(core.command('create', core.sample('separate')))
        waiting = self.fixture.queue('prepare', 'separate')
        with self.assertRaises(ControlError):
            self.store.perform(waiting, old['binding'], core.ready)
        self.store.perform(self.old_query(original), old['binding'], lambda p:
                           dict(response=dict(observation=original), call_closed=True))
        self.store.perform(waiting, old['binding'], core.ready)
        with self.assertRaises(ControlError):
            self.fixture.queue('prepare')
        self.assertEqual(self.store.get_run('example')['counters']['attempts'], 0)
        self.assertEqual(self.store.get_revision('example', 1), old)

    def test_old_maintenance_proof_keeps_only_independent_execution_available(self):
        gap, original, old = self.revised_query(stop=True)
        self.late_status(gap, original, remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.store.execute(core.command('create', core.sample('separate')))
        self.store.perform(self.fixture.queue('prepare', 'separate'), old['binding'], core.ready)
        with self.assertRaises(ControlError):
            self.fixture.queue('prepare')
        self.assertEqual(self.store.get_revision('example', 1), old)

    def test_recheck_old_execution_after_submit_preflight(self):
        gap, original, old = self.revised_query()
        self.fixture.prepare()
        submit = self.fixture.queue('submit')
        calls = []
        def reveal(payload):
            self.late_status(gap, original, exited=False)
        with self.assertRaises(ControlError) as held:
            self.store.perform(submit, old['binding'], lambda p:
                               (calls.append(p) or dict(response={}, call_closed=True)), preflight=reveal)
        self.assertEqual(held.exception.code, 'PENDING')
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get_action(submit)['state'], 'QUEUED')
        self.assertEqual(self.store.get_run('example')['counters']['attempts'], 1)

    def test_two_old_conflicts_are_resolved_independently(self):
        gap, first, old = self.revised_query()
        self.fixture.submit()
        second = self.fixture.observation()
        self.store.execute(core.command('observe', second))
        later = self.fixture.queue('query')
        self.store.perform(later, old['binding'], lambda p:
                           dict(response={'transport_error': 'Delayed'}, call_closed=True))
        self.store.execute(core.command('revise', dict(run_id='example', expected_revision=2, plan=old['plan'])))
        self.late_status(later, second, outcome='CANCELLED')
        self.late_status(gap, first, exited=False)
        with self.assertRaises(ControlError):
            self.fixture.queue('prepare')
        def conflicts():
            return [(c['revision'], c['reason']) for c in self.store.recover('example').get('historical_conflicts', [])]
        self.assertEqual(conflicts(), [(1, 'EXIT_UNCONFIRMED'), (2, 'RESULT_CONFLICT')])
        self.store.perform(self.old_query(first), old['binding'], lambda p:
                           dict(response=dict(observation=first), call_closed=True))
        self.assertEqual(conflicts(), [(2, 'RESULT_CONFLICT')])
        with self.assertRaises(ControlError):
            self.fixture.queue('prepare')
        self.store.perform(self.old_query(second), old['binding'], lambda p:
                           dict(response=dict(observation=second), call_closed=True))
        self.assertEqual(conflicts(), [])
        self.fixture.submit()
        self.assertEqual(self.store.get_run('example')['counters']['attempts'], 3)

    def test_old_query_does_not_consume_or_cancel_the_new_attempt(self):
        gap, original, old = self.revised_query()
        self.fixture.submit()
        self.store.execute(core.command('cancel', dict(run_id='example', reason='stop the current task')))
        self.late_status(gap, original, remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        before = self.store.get_run('example')
        cancel = self.fixture.queue('cancel')
        self.store.perform(cancel, old['binding'], lambda p: dict(response={'ack': True}, call_closed=True))
        self.assertEqual(self.store.get_action(cancel)['payload']['operation_id'], before['attempt']['operation_id'])
        self.assertIn('historical_conflicts', self.store.recover('example'))
        q = self.old_query(original)
        self.store.perform(q, old['binding'], lambda p: dict(response=dict(observation=original), call_closed=True))
        after = self.store.get_run('example')
        self.assertEqual(after['attempt'], before['attempt'])
        self.assertEqual(after['cancel'], before['cancel'])
        self.assertEqual(after['counters'], dict(before['counters'], cancellations=1, queries=2))
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        self.assertNotIn('historical_conflicts', self.store.recover('example'))

    def test_old_query_shares_the_run_query_limit(self):
        gap, original, old = self.revised_query()
        self.late_status(gap, original, exited=False)
        for _ in range(old['budget']['max_queries'] - 1):
            self.store.perform(self.fixture.queue('query'), old['binding'], lambda p:
                               dict(response={'remote_error': 'NOT_FOUND'}, call_closed=True))
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        q = self.old_query(original)
        with self.assertRaises(ControlError) as limit:
            self.store.perform(q, old['binding'], lambda p: self.fail('Over-budget query'))
        self.assertEqual(limit.exception.code, 'LIMIT')
        self.assertEqual(self.store.get_action(q)['state'], 'QUEUED')
        self.assertEqual(self.store.get_revision('example', 1), old)

    def test_late_exit_cannot_replace_a_newer_exit_before_middle_reply(self):
        self.failed_submit()
        actions = [self.fixture.queue('query') for _ in range(3)]
        for action in actions:
            self.store.execute(core.command('dispatch', dict(action_id=action, observed_binding=self.fixture.spec['binding'])))

        def answer(index, observation):
            action = actions[index]
            value = dict(observation, evidence_ref='cli:' + action)
            response = dict(observation=value, call_id=action, response_sha256='a' * 64)
            self.store.execute(core.command('respond', dict(action_id=action, response=response, call_closed=True)))
            self.store.execute(core.command('observe', value, 'observe:' + action))

        answer(2, self.fixture.observation())
        for index, status in ((0, self.fixture.observation()),
                              (1, self.fixture.observation('UNKNOWN', False, 'RUNNING'))):
            with self.assertRaises(ControlError) as conflict:
                answer(index, status)
            self.assertEqual(conflict.exception.code, 'CONFLICT')
            self.assertEqual(self.store.get_action(actions[index])['state'], 'RESPONDED')
        result = core.open_store(self.fixture.path).recover('example')
        self.assertEqual(result['run']['attempt']['observation']['evidence_ref'], 'cli:' + actions[2])
        self.assertEqual(result['next_step'], 'REVIEW_OBSERVED_RESULT')

    def test_terminal_without_exit_cannot_release_other_prepare_or_submit(self):
        separate = core.sample('separate')
        self.store.execute(core.command('create', separate))
        self.store.perform(self.fixture.queue('prepare', 'separate'), separate['binding'], core.ready)
        submit = self.fixture.queue('submit', 'separate')
        prepare = self.fixture.queue('prepare', 'separate')
        self.failed_submit()
        first = self.fixture.observation()
        self.store.execute(core.command('observe', first))
        query = self.fixture.queue('query')
        later = dict(first, exited=False, evidence_ref='demo:no-exit')
        self.store.perform(query, separate['binding'], lambda p:
                           dict(response=dict(observation=later), call_closed=True))
        reopened = core.open_store(self.fixture.path)
        calls = []
        for action in (prepare, submit):
            with self.assertRaises(ControlError) as blocked:
                reopened.perform(action, separate['binding'], lambda p:
                                 (calls.append(p) or dict(response={}, call_closed=True)))
            self.assertEqual(blocked.exception.code, 'PENDING')
            self.assertEqual(reopened.get_action(action)['state'], 'QUEUED')
        self.assertEqual(calls, [])
        reopened.execute(core.command('observe', dict(first, evidence_ref='demo:confirmed')))
        reopened.perform(submit, separate['binding'], lambda p:
                         (calls.append(p) or dict(response={'accepted': True}, call_closed=True)))
        self.assertEqual(len(calls), 1)
        self.assertEqual(reopened.get_action(query)['response']['observation'], later)

    def test_terminal_exit_recheck_requires_boolean_true(self):
        self.failed_submit()
        first = self.fixture.observation()
        revise = core.command('revise', dict(run_id='example', expected_revision=1, plan=self.fixture.spec['plan']))
        for value in (1, 0, 'true', None, False, 'missing'):
            self.store.execute(core.command('observe', first))
            query = self.fixture.queue('query')
            later = dict(first, exited=value)
            if value == 'missing':
                del later['exited']
            self.store.perform(query, self.fixture.spec['binding'], lambda p:
                               dict(response=dict(observation=later), call_closed=True))
            with self.assertRaises(ControlError) as blocked:
                self.store.execute(revise)
            self.assertEqual(blocked.exception.code, 'PENDING')
            self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        self.store.execute(core.command('observe', dict(first, evidence_ref='demo:verified')))
        self.store.execute(revise)
        self.assertEqual(self.store.get_run('example')['revision'], 2)

    def test_delayed_exit_cannot_cover_newer_unconfirmed_exit(self):
        self.failed_submit()
        first = self.fixture.queue('query')
        binding = self.fixture.spec['binding']
        self.store.execute(core.command('dispatch', dict(action_id=first, observed_binding=binding)))
        later = self.fixture.observation(exited=False)
        self.store.perform(self.fixture.queue('query'), binding, lambda p:
                           dict(response=dict(observation=later), call_closed=True))
        earlier = dict(self.fixture.observation(), evidence_ref='cli:' + first)
        self.store.execute(core.command('respond', dict(action_id=first, call_closed=True,
            response=dict(observation=earlier, call_id=first, response_sha256='f'*64))))
        with self.assertRaises(ControlError) as held:
            self.store.execute(core.command('observe', earlier))
        self.assertEqual(held.exception.code, 'CONFLICT')
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        self.store.execute(core.command('observe', self.fixture.observation()))
        self.assertEqual(self.store.recover('example')['next_step'], 'REVIEW_OBSERVED_RESULT')

    def test_terminal_outcome_conflict_requires_recheck_before_revision(self):
        self.failed_submit()
        first = self.fixture.observation()
        self.store.execute(core.command('observe', first))
        action = self.fixture.queue('query')
        other = self.fixture.observation('CANCELLED')
        self.store.perform(action, self.fixture.spec['binding'], lambda p:
                           dict(response=dict(observation=other), call_closed=True))
        with self.assertRaises(ControlError) as conflict:
            self.store.execute(core.command('observe', other))
        self.assertEqual(conflict.exception.code, 'CONFLICT')
        revise = core.command('revise', dict(run_id='example', expected_revision=1, plan=self.fixture.spec['plan']))
        with self.assertRaises(ControlError) as held:
            self.store.execute(revise)
        self.assertEqual(held.exception.code, 'PENDING')
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        self.assertEqual(self.store.get_run('example')['attempt']['observation'], first)
        # Both observations prove exit. The disputed outcome is needed for
        # revision, but another run does not consume that result.
        separate = core.sample('separate')
        self.store.execute(core.command('create', separate))
        self.store.perform(self.fixture.queue('prepare', 'separate'), separate['binding'], core.ready)
        self.store.execute(core.command('observe', dict(first, evidence_ref='demo:confirmed')))
        self.store.execute(revise)
        self.assertEqual(self.store.get_run('example')['revision'], 2)
        self.assertEqual(self.store.get_action(action)['response']['observation'], other)

    def test_delayed_exit_cannot_cover_later_conflicting_terminal_response(self):
        self.failed_submit()
        actions = [self.fixture.queue('query') for _ in range(2)]
        for action in actions:
            self.store.execute(core.command('dispatch', dict(action_id=action, observed_binding=self.fixture.spec['binding'])))
        for action, outcome in zip(reversed(actions), ['CANCELLED', 'FAILED']):
            observed = dict(self.fixture.observation(outcome), evidence_ref='cli:' + action)
            response = dict(observation=observed, call_id=action, response_sha256='b' * 64)
            self.store.execute(core.command('respond', dict(action_id=action, response=response, call_closed=True)))
        with self.assertRaises(ControlError) as rejected:
            self.store.execute(core.command('observe', observed))
        self.assertEqual(rejected.exception.code, 'CONFLICT')
        self.assertIsNone(self.store.get_run('example')['attempt']['observation'])
        newer = self.store.get_action(actions[1])['response']['observation']
        self.store.execute(core.command('observe', newer))
        self.assertEqual(self.store.recover('example')['next_step'], 'REVIEW_OBSERVED_RESULT')

    def test_recorded_exit_and_newer_running_reply_require_a_fresh_exit(self):
        self.failed_submit()
        self.store.execute(core.command('observe', self.fixture.observation()))
        spec = core.sample('separate')
        self.store.execute(core.command('create', spec))
        waiting = self.fixture.queue('prepare', 'separate')
        query = self.fixture.queue('query')
        running = self.fixture.observation(remote_state='RUNNING', outcome='UNKNOWN', exited=False)
        self.store.perform(query, spec['binding'], lambda p:dict(response=dict(observation=running), call_closed=True))
        with self.assertRaises(ControlError):
            self.store.execute(core.command('observe', running))
        self.assertEqual(self.store.recover('example')['next_step'], 'QUERY_ORIGINAL_TASK')
        with self.assertRaises(ControlError):
            self.store.perform(waiting, spec['binding'], core.ready)
        revise = core.command('revise', dict(run_id='example', expected_revision=1, plan=spec['plan']))
        with self.assertRaises(ControlError):
            self.store.execute(revise)
        self.store.execute(core.command('observe', dict(self.fixture.observation(), evidence_ref='demo:verified-again')))
        self.store.perform(waiting, spec['binding'], core.ready)
        self.store.execute(revise)

    def test_stopped_attempt_with_later_confirmed_failure_can_revise_without_replaying_it(self):
        self.failed_submit(); self.stop()
        self.store.execute(core.command('observe', self.fixture.observation()))
        original = self.store.get_run('example')
        self.store.execute(core.command('revise', dict(run_id='example', expected_revision=1, plan=self.fixture.spec['plan'])))
        self.fixture.prepare(); action = self.fixture.queue('submit'); calls = []
        self.store.perform(action, self.fixture.spec['binding'],
                           lambda p: (calls.append(p['operation_id']) or dict(response={'accepted': True}, call_closed=True)))
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(calls[0], original['attempt']['operation_id'])
        self.assertEqual(self.store.get_revision('example', 1), original)
        self.assertNotIn('maintenance_stop', self.store.get_run('example')['attempt'])

