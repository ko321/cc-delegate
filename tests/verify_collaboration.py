#!/usr/bin/env python3
"""Local collaboration acceptance tests: real runner and Git, fake Claude only."""

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import verify_v3


CLAUDE = r'''
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
if args == ['--help']:
    print('Usage: claude --json-schema <schema>')
    raise SystemExit(0)
if args == ['--version']:
    print('2.1.300 (Claude Code)')
    raise SystemExit(0)
assert '--json-schema' in args, args
if os.environ.get('MOCK_EXPECT_OVERRIDES') == '1':
    assert args[args.index('--model') + 1] == 'fixture-selected'
    assert args[args.index('--effort') + 1] == 'low'
else:
    assert '--model' not in args and '--effort' not in args
prompt = sys.stdin.read()
with open(os.environ['MOCK_CALLS'], 'a', encoding='utf-8') as log:
    print(json.dumps({'argv': args, 'prompt': prompt}), file=log)

def emit(kind, **fields):
    sid = '' if 'NO SESSION' in prompt else 'wrong-native-session' if 'WRONG SESSION' in prompt else 'mock-collab-session'
    print(json.dumps({'type': kind, 'session_id': sid, **fields}), flush=True)

if 'NO INIT' not in prompt:
    emit('system', subtype='init', cwd=str(Path.cwd()), model='fixture')
if 'OBSERVED TOOLS' in prompt:
    emit('assistant', message={'content': [
        {'type': 'tool_use', 'id': 'fixture-skill', 'name': 'Skill', 'input': {'skill': 'test-driven-development', 'args': 'do not persist this input'}},
        {'type': 'tool_use', 'id': 'fixture-agent', 'name': 'Agent', 'input': {'subagent_type': 'executor', 'prompt': 'do not persist this prompt'}},
    ]})
    emit('user', message={'content': [
        {'type': 'tool_result', 'tool_use_id': 'fixture-skill', 'is_error': False, 'content': 'fixture result'},
        {'type': 'tool_result', 'tool_use_id': 'fixture-agent', 'is_error': False, 'content': 'fixture result'},
    ]})
    emit('assistant', message={'content': [{'type': 'tool_use', 'id': 'fixture-skill', 'name': 'Skill', 'input': {'skill': 'test-driven-development'}}]})
    emit('user', message={'content': [{'type': 'tool_result', 'tool_use_id': 'fixture-skill', 'is_error': False, 'content': 'duplicate fixture result'}]})
if 'PROSE TEAM' in prompt:
    emit('assistant', message={'content': [{'type': 'text', 'text': 'I used Team and Skill and all workers are idle.'}]})
if 'UNVERIFIED WRITER' in prompt:
    kind = ('Bash' if 'CLI TEAM' in prompt else 'Agent')
    value = ({'command': 'omc team 2:executor "fixture"'} if 'CLI TEAM' in prompt else
             {'subagent_type': 'executor', 'name': 'native-teammate'} if 'NAMED TEAM' in prompt else
             {'subagent_type': 'executor', 'run_in_background': True})
    if kind == 'Bash' and 'CD WRAPPER' in prompt:
        value['command'] = 'cd . && omc team 2:executor "fixture"'
    if kind == 'Bash' and 'ENV WRAPPER' in prompt:
        value['command'] = 'env omc team 2:executor "fixture"'
    emit('assistant', message={'content': [{'type': 'tool_use', 'id': 'fixture-writer', 'name': kind, 'input': value}]})
    emit('user', message={'content': [{'type': 'tool_result', 'tool_use_id': 'fixture-writer', 'is_error': False, 'content': 'Finished; every worker is idle.'}]})
if 'LOST CONFIRMATION' in prompt:
    Path('first.txt').write_text('partial turn without a result\n')
    raise SystemExit(0)
if 'HOOK STATE' in prompt:
    # Inherited host hooks write agent state into the worker's cwd mid-round.
    for name in ('project-memory.json', 'state/session-end-jobs/runs/job-1/callback/result.json'):
        target = Path('.omc') / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{"armed": true}\n')
if 'RESUME HOOK STATE' in prompt:
    Path('.omc').mkdir(exist_ok=True)
    Path('.omc/project-memory.json').write_text('{"armed": true}\n')
if 'DEEP' in prompt:
    print('[' * 2000 + '0' + ']' * 2000, flush=True)
    time.sleep(0.4)
    Path('orphan.txt').write_text('writer escaped owner\n')
    raise SystemExit(0)
if '--resume' in args:
    assert args[args.index('--resume') + 1] == 'mock-collab-session'
    assert 'Keep the old default' in prompt
    assert '[Human Intervention]' not in prompt
    assert 'REUSE-OLD-DEFAULT' in prompt
    time.sleep(0.15)
    Path('second.txt').write_text('preserved default\n')
    # Shape captured from the real CC→CC smoke: completion carries evidence.
    output = {'status': 'completed', 'evidence': ['first.txt:1', 'second.txt:1']}
elif 'DIRECT' in prompt:
    Path('first.txt').write_text('direct change\n')
    output = {'status': 'completed'}
elif 'MALFORMED' in prompt:
    output = {'status': 'needs_input', 'question': []}
elif 'NESTED' in prompt:
    emit('result', subtype='success', is_error=False, parent_tool_use_id='agent',
         structured_output={'status': 'needs_input', 'question': 'Not a Brain question'})
    emit('result', subtype='success', is_error=False, result='Looks done')
    raise SystemExit(0)
else:
    if 'NO FIRST EDIT' not in prompt:
        Path('first.txt').write_text('first round edit\n')
    output = {'status': 'needs_input', 'question': 'Which default should callers get?',
              'evidence': ['first.txt:1']}
emit('result', subtype='success', is_error=False, num_turns=1,
     total_cost_usd=0.02, structured_output=output, result='worker result')
if 'PROCESS FAIL' in prompt:
    raise SystemExit(7)
'''


class Collaboration(unittest.TestCase):
    task = 'question-slice'
    verify_cmd = 'grep -qx "preserved default" second.txt'

    def setUp(self):
        self.fx = verify_v3.Checks()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        (self.fx.tmp / 'bin' / 'claude').write_text(f'#!{sys.executable}\n{CLAUDE}', encoding='utf-8')
        self.fx.git('init', '-q')
        (self.fx.cwd / 'first.txt').write_text('original\n', encoding='utf-8')
        (self.fx.cwd / 'untouched.txt').write_text('unchanged baseline\n', encoding='utf-8')
        self.fx.git('add', 'first.txt', 'untouched.txt')
        self.fx.git('commit', '-qm', 'fixture baseline')

    def run_worker(self, prompt='Find missing default, then ask.', *flags):
        verify = (f'--verify={self.verify_cmd}',) if self.verify_cmd else ()
        return self.fx.cli('run', '--collaborative', '--no-ui', '--quiet-stream',
                           '--task', self.task, *verify, *flags, prompt)

    def status(self):
        reply = self.fx.cli('collaboration-status', '--', self.task)
        self.assertEqual(reply.returncode, 0, reply.stderr)
        return json.loads(reply.stdout)

    def question(self, prompt='Find missing default, then ask.'):
        reply = self.run_worker(prompt)
        self.assertEqual(reply.returncode, 0, reply.stderr or reply.stdout)
        state = self.status()
        self.assertEqual(state['status'], 'waiting_input')
        self.assertEqual(state['question']['text'], 'Which default should callers get?')
        self.assertEqual(state['verification'], 'not_run')
        return state

    def payload(self, state):
        return {**{key: state[key] for key in ('task_id', 'run_id', 'contract_revision')},
                'question_id': state['question']['id'], 'answer': 'Keep the old default (REUSE-OLD-DEFAULT).'}

    def answer(self, payload):
        reply = self.fx.cli('answer', '--', self.task, input=json.dumps(payload))
        return json.loads(reply.stdout)

    def test_collaboration_receipt_reports_tool_usage(self):
        self.verify_cmd = ''
        reply = self.run_worker('OBSERVED TOOLS DIRECT')
        self.assertEqual(reply.returncode, 0, reply.stderr or reply.stdout)
        receipt = json.loads(reply.stdout)
        usage = receipt['tool_usage']
        self.assertEqual(usage['coverage'], 'native_events')
        # Counts follow the native stream as written: the fixture repeats one Skill id.
        self.assertEqual(usage['tools'], {'Skill': {'calls': 2, 'errors': 0}, 'Agent': {'calls': 1, 'errors': 0}})
        self.assertEqual(usage['skills'], [{'name': 'test-driven-development', 'calls': 2, 'errors': 0}])
        self.assertEqual(usage['subagents'], [{'type': 'executor', 'calls': 1, 'errors': 0}])
        # The Team admission view keeps its own deduplicated shape and is unchanged.
        observed = self.status()['observed_execution']
        self.assertEqual((observed['skill'], observed['subagent']), (
            {'calls': 1, 'results': 1, 'errors': 0}, {'calls': 1, 'results': 1, 'errors': 0}))
        for name in ('receipt.json', 'state.json', 'collaboration.json'):
            self.assertNotIn('do not persist this', (self.fx.runs / self.task / name).read_text(encoding='utf-8'))

    def test_collaboration_skills_field_is_frozen_and_reported(self):
        self.verify_cmd = ''
        reply = self.run_worker('OBSERVED TOOLS DIRECT', '--skills=test-driven-development', '--skills=simplify')
        self.assertEqual(reply.returncode, 0, reply.stderr or reply.stdout)
        # The fixture loads test-driven-development; simplify is named but never loaded.
        self.assertEqual(json.loads(reply.stdout)['tool_usage']['prescribed'], [
            {'name': 'test-driven-development', 'status': 'loaded'}, {'name': 'simplify', 'status': 'not_loaded'}])
        self.assertEqual(self.fx.read(self.task, 'collaboration.json')['options']['skills'],
                         ['test-driven-development', 'simplify'])

    def test_collaboration_record_without_skills_field_stays_readable(self):
        # Records written before the field existed have no "skills" in their options.
        self.verify_cmd = ''
        self.question()
        path = self.fx.runs / self.task / 'collaboration.json'
        record = json.loads(path.read_text())
        del record['options']['skills']
        path.write_text(json.dumps(record))
        state = self.status()
        self.assertEqual(state['status'], 'waiting_input')
        # The Brain can still answer the pending question of such a record.
        self.assertTrue(self.answer(self.payload(state))['ok'])

    def test_collaboration_a_stored_bad_skill_name_never_reaches_the_executor(self):
        # validate_record only checks that skills is a list of strings; a name can still be one
        # the validator refuses. The round must fail with a receipt, not hang or run the executor.
        self.verify_cmd = ''
        state = self.question()
        path = self.fx.runs / self.task / 'collaboration.json'
        record = json.loads(path.read_text())
        record['options']['skills'] = ['bad name!', '-p']
        path.write_text(json.dumps(record))
        before = len(self.fx.seen())
        # answer only reserves and dispatches the round; the worker publishes its result afterwards.
        self.assertTrue(self.answer(self.payload(state))['ok'])
        self.fx.wait_receipt(self.task)
        final = self.status()
        self.assertEqual(final['status'], 'failed')
        self.assertEqual(len(self.fx.seen()), before, 'the executor was launched with a stored name')
        self.assertNotIn('bad name', json.dumps(self.fx.seen()))

    def test_invalid_delivery_metadata_is_rejected_before_status(self):
        question = self.question()
        path = self.fx.runs / self.task / 'collaboration.json'
        original = json.loads(path.read_text())
        wrong_run = '0' * 32 if question['run_id'] != '0' * 32 else '1' * 32
        bad_blocks = [
            {'version': 1, 'current': {'run_id': wrong_run, 'phases': {}},
             'history': [], 'omitted_rounds': 0},
            {'version': 1, 'current': {'run_id': question['run_id'],
             'phases': {'native_input': {'outcome': 'consumed_by_brain', 'at': 1.0}}},
             'history': [], 'omitted_rounds': 0},
            {'version': 1, 'current': {'run_id': question['run_id'], 'phases': {}},
             'history': [], 'omitted_rounds': -1},
            {'version': 1, 'current': {'run_id': question['run_id'],
             'phases': {'native_input': {'outcome': 'written', 'at': 10 ** 1000}}},
             'history': [], 'omitted_rounds': 0},
            {'version': True, 'current': {'run_id': question['run_id'], 'phases': {}},
             'history': [], 'omitted_rounds': 0},
            {'version': 1, 'current': {'run_id': question['run_id'],
             'phases': {'native_input': {'outcome': 'written', 'at': float('nan')}}},
             'history': [], 'omitted_rounds': 0},
        ]
        for block in bad_blocks:
            with self.subTest(block=block):
                path.write_text(json.dumps({**original, 'round_evidence': block}))
                reply = self.fx.cli('collaboration-status', '--', self.task)
                self.assertNotEqual(reply.returncode, 0)
                self.assertEqual(json.loads(reply.stdout or '{}').get('http_status'), 500)
        path.write_text(json.dumps(original))

    def test_old_records_do_not_invent_delivery_history(self):
        self.question()
        path = self.fx.runs / self.task / 'collaboration.json'
        record = json.loads(path.read_text())
        record.pop('round_evidence', None)
        path.write_text(json.dumps(record))
        before = path.read_bytes()
        view = self.status()
        self.assertIsInstance(view.get('delivery_evidence'), dict)
        self.assertIsNone(view['delivery_evidence']['current'])
        self.assertEqual(view['delivery_evidence']['history'], [])
        self.assertEqual(view['delivery_evidence']['brain_consumption'], 'unknown')
        self.assertEqual(view['observed_execution']['coverage'], 'unknown')
        self.assertIsNone(view['observed_execution']['native_team'])
        self.assertEqual(path.read_bytes(), before)

    def test_delivery_evidence_is_round_bound_and_never_brain_ack(self):
        question = self.question()
        evidence = question.get('delivery_evidence')
        self.assertIsInstance(evidence, dict)
        current = evidence['current']
        self.assertEqual(current['run_id'], question['run_id'])
        expected = {'reservation': 'recorded', 'owner_input': 'not_applicable',
                    'native_input': 'written', 'native_init': 'observed',
                    'structured_result': 'validated', 'artifact_check': 'matched',
                    'verification': 'not_run', 'publication': 'published'}
        for phase, outcome in expected.items():
            self.assertEqual(current['phases'][phase]['outcome'], outcome, phase)
        self.assertEqual(evidence['brain_consumption'], 'unknown')
        self.assertEqual(evidence['brain_acceptance'], 'unknown')
        self.assertEqual(self.status(), question)
        self.assertTrue(self.answer(self.payload(question))['ok'])
        self.fx.wait_receipt(self.task)
        completed = self.status()
        evidence = completed['delivery_evidence']
        self.assertEqual(evidence['current']['run_id'], completed['run_id'])
        self.assertEqual(evidence['current']['phases']['owner_input']['outcome'], 'written')
        self.assertEqual(evidence['current']['phases']['verification']['outcome'], 'passed')
        self.assertEqual(evidence['history'][0]['run_id'], question['run_id'])
        self.assertEqual(evidence['brain_acceptance'], 'unknown')

    def test_broken_native_input_cannot_certify_a_turn(self):
        self.check_broken_native_input(OSError)

    def test_closed_native_input_cannot_report_written(self):
        self.check_broken_native_input(ValueError)

    def check_broken_native_input(self, error_type):
        self.question()
        from cc_runner import execution
        from cc_runner.collaboration import load_collaboration
        from cc_runner.collaboration_run import CollaborationMonitor
        folder = str(self.fx.runs / self.task)
        record = load_collaboration(folder)
        monitor = CollaborationMonitor(self.fx.read(self.task, 'state.json'), folder, record)
        popen = execution.subprocess.Popen
        processes = []

        class BrokenInput:
            def __init__(self, stream):
                self.stream = stream
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.stream.close()
            def write(self, text):
                self.stream.close()
                raise error_type('fixture input failure')

        def capture(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            process.stdin = BrokenInput(process.stdin)
            return process

        program = 'import json,sys; sys.stdin.read(); print(json.dumps({"type":"result","subtype":"success","is_error":False}), flush=True)'
        try:
            with patch.object(execution.subprocess, 'Popen', side_effect=capture):
                _, outcome = execution.run_once([sys.executable, '-c', program], 'fixture prompt',
                                               str(self.fx.cwd), monitor, 600, 600, 0, 30)
            self.assertNotEqual(outcome, 'ok')
            current = load_collaboration(folder)['round_evidence']['current']
            self.assertEqual(current['phases']['native_input']['outcome'], 'failed')
            from cc_runner.collaboration import save_collaboration
            record = load_collaboration(folder)
            record.update(status='failed', question=None)
            save_collaboration(folder, record)
            self.assertEqual(self.status()['recovery']['reason'], 'input_uncertain')
        finally:
            for process in processes:
                if process.poll() is None:
                    execution.kill_process_group(process)
                process.wait()

    def test_owner_input_failure_preserves_reservation_without_launch(self):
        self.check_owner_input_failure(OSError)

    def test_closed_owner_input_cannot_launch_reserved_round(self):
        self.check_owner_input_failure(ValueError)

    def check_owner_input_failure(self, error_type):
        question = self.question()
        from cc_runner import collaboration_run
        from cc_runner.collaboration import CollaborationError
        popen = subprocess.Popen
        owners = []

        class BrokenInput:
            def __init__(self, stream):
                self.stream = stream
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.stream.close()
            def write(self, text):
                self.stream.close()
                raise error_type('fixture owner input failure')

        def capture(cmd, *args, **kwargs):
            process = popen(cmd, *args, **kwargs)
            if '_collaboration-worker' in cmd:
                owners.append(process)
                process.stdin = BrokenInput(process.stdin)
            return process

        try:
            with patch.dict(os.environ, self.fx.env), patch.object(subprocess, 'Popen', side_effect=capture):
                with self.assertRaises(Exception) as caught:
                    collaboration_run.answer_collaboration(self.task, str(self.fx.runs), self.payload(question))
            self.assertIsInstance(caught.exception, CollaborationError)
            self.assertEqual(caught.exception.http_status, 503)
            for owner in owners:
                owner.wait(timeout=5)
            view = self.status()
            self.assertEqual(view['status'], 'interrupted')
            self.assertEqual(view['reply_count'], 1)
            self.assertEqual(view['delivery_evidence']['current']['phases']['owner_input']['outcome'], 'failed')
            self.assertEqual(len(self.fx.seen()), 1)
        finally:
            for owner in owners:
                if owner.poll() is None:
                    owner.kill()
                owner.wait()

    def test_evidence_budget_keeps_recent_run_ids_and_reply_ledger(self):
        self.question()
        from cc_runner.collaboration import identifier, load_collaboration, save_collaboration
        from cc_runner.collaboration_evidence import begin_round, mark
        folder = str(self.fx.runs / self.task)
        record = load_collaboration(folder)
        run_ids = [record['run_id']]
        record['replies'] = [{'question_id': identifier(), 'source_run': record['run_id'], 'digest': 'a' * 64}]
        replies = list(record['replies'])
        for _ in range(12):
            record['run_id'] = identifier()
            record.update(status='dispatching', question=None)
            begin_round(record, detach=True)
            for phase, outcome in [('native_input', 'written'), ('native_init', 'observed'),
                                   ('structured_result', 'validated'), ('artifact_check', 'matched'),
                                   ('verification', 'passed'), ('publication', 'published')]:
                mark(record, phase, outcome)
            save_collaboration(folder, record)
            run_ids.append(record['run_id'])
        saved = load_collaboration(folder)
        block = saved['round_evidence']
        self.assertLessEqual(len(json.dumps(block, separators=(',', ':')).encode()), 4096)
        self.assertLessEqual(len(block['history']), 8)
        self.assertEqual(len(block['history']) + block['omitted_rounds'], 12)
        self.assertEqual([r['run_id'] for r in block['history']], run_ids[-len(block['history']) - 1:-1])
        self.assertEqual(saved['replies'], replies)
        self.assertEqual(block['current']['run_id'], run_ids[-1])

    def test_recovery_actions_follow_fresh_status_without_ack(self):
        question = self.question()
        self.assertTrue(question.get('answer_allowed'))
        self.assertEqual(question['recovery']['reason'], 'none')
        self.assertEqual(question['recovery']['next_actions'], ['answer_current_question', 'inspect_partial_diff'])
        self.assertTrue(self.answer(self.payload(question))['ok'])
        self.fx.wait_receipt(self.task)
        completed = self.status()
        self.assertFalse(completed['answer_allowed'])
        self.assertEqual(completed['recovery']['next_actions'], ['brain_review'])
        self.assertEqual(completed['delivery_evidence']['brain_acceptance'], 'unknown')
        (self.fx.cwd / 'first.txt').write_text('external drift\n')
        stale = self.status()
        self.assertFalse(stale['answer_allowed'])
        self.assertEqual(stale['recovery']['reason'], 'artifact_drift')
        self.assertEqual(stale['verification'], 'stale')
        self.assertIn('inspect_then_authorized_new_task', stale['recovery']['next_actions'])

    def test_recovery_distinguishes_owner_loss_invalid_result_and_stop(self):
        question = self.question()
        path = self.fx.runs / self.task / 'collaboration.json'
        record = json.loads(path.read_text())
        record.update(status='running', question=None)
        path.write_text(json.dumps(record))
        before = path.read_bytes()
        lost = self.status()
        self.assertFalse(lost.get('answer_allowed', True))
        self.assertEqual(lost['recovery']['reason'], 'owner_lost')
        self.assertEqual(path.read_bytes(), before)
        self.task = 'invalid-round'
        self.fx.git('restore', '--worktree', 'first.txt')  # Only this disposable checkout.
        self.assertNotEqual(self.run_worker('MALFORMED').returncode, 0)
        invalid = self.status()
        self.assertFalse(invalid['answer_allowed'])
        self.assertEqual(invalid['recovery']['reason'], 'native_result_invalid')
        self.fx.cli('stop', self.task)
        stopped = self.status()
        self.assertEqual(stopped['recovery']['reason'], 'stopped')
        self.assertFalse(stopped['answer_allowed'])

    def test_recovery_identifies_verification_failure(self):
        self.verify_cmd = 'exit 7'
        self.assertNotEqual(self.run_worker('DIRECT').returncode, 0)
        view = self.status()
        self.assertFalse(view.get('answer_allowed', True))
        self.assertEqual(view['recovery']['reason'], 'verification_failed')
        self.assertEqual(view['verification'], 'failed')

    def test_compact_mcp_omits_history_without_losing_recovery_and_ids(self):
        self.question()
        from cc_runner.collaboration import identifier, load_collaboration, save_collaboration
        from cc_runner.collaboration_evidence import begin_round
        folder = str(self.fx.runs / self.task)
        record = load_collaboration(folder)
        for _ in range(8):
            record['run_id'] = identifier()
            begin_round(record, detach=False)
        record['question']['text'] = '设计' * 500
        record['question']['evidence'] = ['路径' * 100] * 4
        save_collaboration(folder, record)
        self.fx.env['CC_DELEGATE_COLLABORATION_PREVIEW'] = '1'
        result = self.fx.call('cc_receipt', task=self.task)
        text = result['content'][0]['text']
        self.assertLessEqual(len(text.encode()), 3072)
        compact = json.loads(text)['collaboration']
        self.assertEqual(compact['run_id'], record['run_id'])
        self.assertEqual(compact['question']['id'], record['question']['id'])
        self.assertTrue(compact['answer_allowed'])
        self.assertEqual(compact['recovery']['reason'], 'none')
        self.assertTrue(compact['delivery_evidence']['truncated'])
        self.assertEqual(compact['delivery_evidence']['brain_consumption'], 'unknown')

    def test_team_explicit_requests_are_unsupported_before_launch(self):
        for intent in ('team 2:executor', '/oh-my-claudecode:team ralph', 'team'):
            with self.subTest(intent=intent):
                self.task = 'team-' + str(len(intent))
                self.fx.git('restore', '--worktree', 'first.txt')
                result = self.run_worker('Find missing default', '--omc=' + intent)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('unsupported', result.stdout.lower())
                self.assertFalse(self.fx.calls.exists())

    def test_team_native_observations_are_not_prose_or_acceptance(self):
        question = self.question('OBSERVED TOOLS PROSE TEAM')
        self.assertEqual(question.get('execution_intent', {}).get('mode'), 'inherit')
        observed = question['observed_execution']
        self.assertEqual(observed['skill'], {'calls': 1, 'results': 1, 'errors': 0})
        self.assertEqual(observed['subagent'], {'calls': 1, 'results': 1, 'errors': 0})
        self.assertEqual(observed['native_team']['calls'], 0)
        self.assertEqual(question['team_readiness']['capability'], 'unsupported')
        self.assertEqual(question['team_readiness']['reason'], 'not_requested')
        self.assertEqual(question['team_readiness']['quiescence'], 'unknown')
        raw = (self.fx.runs / self.task / 'collaboration.json').read_text()
        self.assertNotIn('do not persist this', raw)

    def test_team_unverified_writers_skip_gate_and_keep_partial_diff(self):
        self.verify_cmd = 'touch gate-ran'
        for marker, category in [('NAMED TEAM', 'native_team'), ('CLI TEAM', 'omc_team'),
                                 ('CLI TEAM CD WRAPPER', 'omc_team'), ('CLI TEAM ENV WRAPPER', 'omc_team'),
                                 ('BACKGROUND', 'background_writer')]:
            with self.subTest(marker=marker):
                self.task = marker.lower().replace(' ', '-')
                (self.fx.cwd / 'gate-ran').unlink(missing_ok=True)  # Test-created gate marker only.
                self.fx.git('restore', '--worktree', 'first.txt')
                result = self.run_worker('DIRECT UNVERIFIED WRITER ' + marker)
                self.assertNotEqual(result.returncode, 0)
                view = self.status()
                self.assertEqual(view['status'], 'failed')
                self.assertIsNone(view['question'])
                self.assertEqual(view['verification'], 'not_run')
                self.assertFalse(view['answer_allowed'])
                self.assertEqual(view['recovery']['reason'], 'writers_unverified')
                self.assertEqual(view['observed_execution'][category]['calls'], 1)
                self.assertEqual(view['observed_execution'][category]['results'], 1)
                self.assertFalse((self.fx.cwd / 'gate-ran').exists())
                self.assertIn('+direct change', self.fx.cli('diff', self.task).stdout)

    def test_team_observation_metadata_is_strict_and_bounded(self):
        self.question('OBSERVED TOOLS')
        path = self.fx.runs / self.task / 'collaboration.json'
        original = path.read_text()
        for counts in ({'calls': True, 'results': 1, 'errors': 0},
                       {'calls': 1, 'results': 2, 'errors': 0},
                       {'calls': 1, 'results': 1, 'errors': 0, 'input': 'must not persist'},
                       {'calls': 1_000_001, 'results': 1, 'errors': 0}):
            with self.subTest(counts=counts):
                record = json.loads(original)
                record['round_evidence']['current']['observed']['skill'] = counts
                path.write_text(json.dumps(record))
                result = self.fx.cli('collaboration-status', '--', self.task)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(result.stdout)['http_status'], 500)
        path.write_text(original)

    def test_sender_death_cannot_execute_a_partial_prompt(self):
        self.question()
        from cc_runner.collaboration_run import owner_active
        options = self.fx.read(self.task, 'collaboration.json')['options']
        self.fx.git('restore', '--worktree', 'first.txt')
        self.task = 'crashed-owner'
        folder = self.fx.runs / self.task
        folder.mkdir(mode=0o700)
        script = '''
import json, os, sys
sys.path.insert(0, sys.argv[1])
from cc_runner.collaboration import new_collaboration
from cc_runner.collaboration_run import reserve_round
from cc_runner.common import run_lock
with run_lock(sys.argv[2]):
    record = new_collaboration(sys.argv[3], json.loads(sys.argv[5]))
    child, _ = reserve_round(sys.argv[2], sys.argv[4], record, detach=True)
    child.stdin.write(b"partial task prefix")
    child.stdin.flush()
    os._exit(0)
'''
        sender = subprocess.run([sys.executable, '-B', '-c', script, str(verify_v3.RUNNER.parent),
                                 str(folder), str(self.fx.cwd), self.task, json.dumps(options)],
                                cwd=self.fx.cwd, env=self.fx.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(sender.returncode, 0, sender.stderr)
        deadline = time.monotonic() + 8
        while owner_active(str(folder)) and time.monotonic() < deadline:
            time.sleep(0.03)
        self.assertFalse(owner_active(str(folder)), 'fixture owner must have exited')
        self.assertEqual(len(self.fx.seen()), 1, 'partial owner input must never launch native execution')
        view = self.status()
        self.assertEqual(view['status'], 'interrupted')
        self.assertEqual(view['delivery_evidence']['current']['phases']['owner_input']['outcome'], 'unknown')
        self.assertFalse(view['answer_allowed'])

    def test_failed_fresh_reads_invalidate_all_listing_eligibility(self):
        question = self.question()
        (self.fx.runs / self.task / 'collaboration.json').write_text('invalid authoritative record')
        from cc_runner import control
        with self.subTest(surface='core'), patch.object(control, 'RUNS_ROOT', str(self.fx.runs)):
            run = control.load_all_runs()[0]
            self.assertFalse(run['collaboration'].get('answer_allowed', True))
            self.assertIsNone(run['collaboration']['question'])
            self.assertEqual(run['collaboration']['run_id'], question['run_id'])
            self.assertEqual(run['collaboration']['recovery']['reason'], 'freshness_unavailable')
        with self.subTest(surface='mcp'):
            result = self.fx.call('cc_status', task=self.task)
            run = json.loads(result['content'][0]['text'])['runs'][0]
            self.assertFalse(run['collaboration'].get('answer_allowed', True))
            self.assertIsNone(run['collaboration']['question'])
            self.assertEqual(run['collaboration']['run_id'], question['run_id'])
            self.assertEqual(run['collaboration']['recovery']['reason'], 'freshness_unavailable')
        with self.subTest(surface='sidecar'):
            self.fx.sidecar(f'''
const view = monitor.listRuns(runsRoot)[0].collaboration;
assert.equal(view.answer_allowed, false);
assert.equal(view.question, null);
assert.equal(view.run_id, {json.dumps(question['run_id'])});
assert.equal(view.recovery.reason, 'freshness_unavailable');
''')

    def test_both_rounds_are_in_the_final_verified_diff(self):
        question = self.question()
        self.assertTrue(self.answer(self.payload(question))['ok'])
        receipt = self.fx.wait_receipt(self.task)
        state = self.status()
        self.assertEqual(state['status'], 'ready_for_review')
        self.assertEqual(state['verification'], 'passed')
        self.assertEqual(state['task_id'], question['task_id'])
        self.assertNotEqual(state['run_id'], question['run_id'])
        self.assertEqual(state['session_id'], question['session_id'])
        self.assertEqual(set(receipt['files_changed']), {'first.txt', 'second.txt'})
        self.assertEqual(receipt.get('task_id'), question['task_id'])
        self.assertEqual(receipt['run_id'], state['run_id'])
        self.assertEqual(receipt['contract_revision'], question['contract_revision'])
        self.assertEqual(receipt['baseline_commit'], self.fx.git('rev-parse', 'HEAD'))
        self.assertRegex(receipt['artifact_fingerprint'], r'^[0-9a-f]{64}$')
        self.assertEqual(receipt['verify_results'][0]['cmd'], self.verify_cmd)
        diff = self.fx.cli('diff', self.task).stdout
        self.assertIn('+first round edit', diff)
        self.assertIn('+preserved default', diff)
        self.assertIn('2 file(s) changed, 2 insertions(+), 1 deletions(-)', diff)
        self.assertEqual(len(self.fx.seen()), 2)

    def test_completed_with_evidence_finishes_the_round(self):
        # Payload captured from the real CC→CC smoke: the advertised schema allows
        # optional evidence on completion, so the parser must not reject it.
        question = self.question()
        self.assertTrue(self.answer(self.payload(question))['ok'])
        receipt = self.fx.wait_receipt(self.task)
        state = self.status()
        self.assertEqual((state['status'], state['verification']), ('ready_for_review', 'passed'))
        self.assertIsNone(state['question'])
        self.assertEqual(receipt['gate_verdict'], 'pass')
        self.assertEqual(set(receipt['files_changed']), {'first.txt', 'second.txt'})
        self.assertEqual(len(self.fx.seen()), 2)

    def test_duplicate_answer_does_not_start_another_worker(self):
        question = self.question('NO FIRST EDIT')
        payload = self.payload(question)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.answer, (payload, payload)))
        self.assertTrue(all(result['ok'] for result in results), results)
        self.fx.wait_receipt(self.task)
        self.assertTrue(self.answer(payload)['ok'])
        self.assertEqual(len(self.fx.seen()), 2)

    def test_lost_dispatch_is_interrupted_and_replay_does_not_launch(self):
        from cc_runner import collaboration_run

        payload = self.payload(self.question())
        popen = collaboration_run.subprocess.Popen

        def launch(argv, *args, **kwargs):
            if '_collaboration-worker' in argv:
                raise OSError('fixture failed to spawn')
            return popen(argv, *args, **kwargs)

        with patch.object(collaboration_run.subprocess, 'Popen', side_effect=launch):
            with self.assertRaises(OSError):
                collaboration_run.answer_collaboration(self.task, self.fx.runs, payload)
        self.assertEqual(self.status()['status'], 'interrupted')
        replay = self.answer(payload)
        self.assertTrue(replay['ok'])
        self.assertEqual(replay['status'], 'interrupted')
        self.assertEqual(len(self.fx.seen()), 1)

    def test_hidden_git_entries_are_rejected_at_start_and_handoff(self):
        for flag in ('--assume-unchanged', '--skip-worktree'):
            with self.subTest(flag=flag):
                self.fx.git('update-index', flag, 'first.txt')
                result = self.run_worker()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.fx.calls.exists())
                self.fx.git('update-index', '--no-assume-unchanged', 'first.txt')
                self.fx.git('update-index', '--no-skip-worktree', 'first.txt')
        question = self.question()
        self.fx.git('update-index', '--assume-unchanged', 'first.txt')
        (self.fx.cwd / 'first.txt').write_text('hidden mutation\n')
        self.assertEqual(self.status()['status'], 'conflict')
        self.assertEqual(self.answer(self.payload(question))['http_status'], 409)
        self.assertEqual(len(self.fx.seen()), 1)

    def test_hidden_tracked_change_invalidates_final_verification(self):
        self.verify_cmd = 'true'
        result = self.run_worker('DIRECT')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.fx.git('update-index', '--assume-unchanged', 'untouched.txt')
        (self.fx.cwd / 'untouched.txt').write_text('hidden late mutation\n')
        view = self.status()
        self.assertEqual((view['status'], view['verification']), ('conflict', 'stale'))

    def test_all_status_surfaces_drop_passed_evidence_after_an_edit(self):
        from cc_runner import control
        self.verify_cmd = 'true'
        self.assertEqual(self.run_worker('DIRECT').returncode, 0)
        (self.fx.cwd / 'first.txt').write_text('ordinary late mutation\n')
        self.assertEqual(self.status()['verification'], 'stale')
        data = json.loads(self.fx.call('cc_status', task=self.task)['content'][0]['text'])['runs'][0]
        self.assertEqual(data['status'], 'conflict')
        self.assertIsNone(data['gateVerdict'])
        self.assertIsNone(data['verifyPassed'])
        with patch.object(control, 'RUNS_ROOT', str(self.fx.runs)):
            data = control.load_all_runs()[0]
        self.assertEqual(data['status'], 'conflict')
        self.assertIsNone(data.get('gate_verdict'))
        self.assertEqual(data.get('verify_results'), [])
        self.fx.sidecar('''
const run = monitor.listRuns(runsRoot)[0];
assert.equal(run.status, 'conflict');
assert.equal(run.gate_verdict, null);
assert.deepEqual(run.verify_results, []);
''')

    def test_recursive_wire_fails_without_an_orphan_writer(self):
        result = self.run_worker('DEEP')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.status()['status'], 'failed')
        self.assertNotIn('RecursionError', result.stderr)
        self.assertFalse((self.fx.cwd / 'orphan.txt').exists())
        self.assertEqual(self.fx.cli('stop', self.task).returncode, 0)

    def test_parser_exception_terminates_and_reaps_only_the_owned_child(self):
        from cc_runner import execution
        from cc_runner.monitor import StreamMonitor
        folder = self.fx.runs / 'exception-owner'
        folder.mkdir(parents=True, mode=0o700)
        monitor = StreamMonitor({'started_at': time.time(), 'pid': None}, str(folder / 'events.jsonl'),
                                str(folder / 'state.json'), quiet_stream=True)
        processes = []
        popen = execution.subprocess.Popen

        def capture(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            return process

        program = "import time; from pathlib import Path; print('{}', flush=True); time.sleep(1); Path('orphan.txt').write_text('escaped')"
        with patch.object(execution.subprocess, 'Popen', side_effect=capture), \
                patch.object(monitor, 'process_line', side_effect=RuntimeError('fixture parser exception')):
            with self.assertRaises(RuntimeError):
                execution.run_once([sys.executable, '-c', program], 'fixture prompt', str(self.fx.cwd), monitor, 600, 600, 0, 30)
        try:
            self.assertEqual(len(processes), 1)
            self.assertIsNotNone(processes[0].poll(), 'owned writer must already have exited')
            self.assertIsNone(monitor.state['pid'])
            self.assertFalse((self.fx.cwd / 'orphan.txt').exists())
        finally:
            # Test owns this subprocess too; never leave a failing RED fixture alive.
            if processes and processes[0].poll() is None:
                execution.kill_process_group(processes[0])
                processes[0].wait()

    def test_missing_session_initialization_and_process_failure_do_not_handoff(self):
        for marker in ('NO INIT', 'NO SESSION', 'PROCESS FAIL'):
            with self.subTest(marker=marker):
                self.task = marker.lower().replace(' ', '-')
                self.fx.git('restore', '--worktree', 'first.txt')  # Reset only this disposable fixture between cases.
                self.assertNotEqual(self.run_worker(marker).returncode, 0)
                view = self.status()
                self.assertEqual(view['status'], 'failed')
                self.assertIsNone(view['question'])
        self.assertEqual(len(self.fx.seen()), 3)

    def test_resume_rejects_a_different_native_session(self):
        payload = self.payload(self.question())
        payload['answer'] += ' WRONG SESSION'
        self.assertTrue(self.answer(payload)['ok'])
        self.fx.wait_receipt(self.task)
        view = self.status()
        self.assertEqual(view['status'], 'failed')
        self.assertEqual(view['session_id'], 'mock-collab-session')
        self.assertIsNone(view['question'])
        self.assertEqual(len(self.fx.seen()), 2)

    def test_explicit_model_and_effort_are_retained_on_resume(self):
        self.fx.env['MOCK_EXPECT_OVERRIDES'] = '1'
        result = self.run_worker('Find missing default', '--model=fixture-selected', '--effort=low')
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = self.payload(self.status())
        self.assertTrue(self.answer(payload)['ok'])
        self.fx.wait_receipt(self.task)
        self.assertEqual(self.status()['verification'], 'passed')
        self.assertEqual(len(self.fx.seen()), 2)

    def test_unsupported_cli_schema_is_rejected_before_model_launch(self):
        mock = self.fx.tmp / 'bin' / 'claude'
        mock.write_text(f'#!{sys.executable}\nimport sys\nassert sys.argv[1:] == ["--help"]\nprint("Usage: claude")\n')
        result = self.run_worker()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--json-schema', result.stdout)
        self.assertFalse(self.fx.calls.exists())

    def test_hook_state_written_mid_round_is_not_a_conflict(self):
        # The checkpoint fingerprint covers visible untracked files. Harness state
        # written by inherited hooks must not read as external drift, in either
        # the single-round gate or the content check that guards a Brain answer.
        self.verify_cmd = 'grep -qx "direct change" first.txt'
        result = self.run_worker('DIRECT HOOK STATE')
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        state = self.status()
        self.assertEqual((state['status'], state['verification']), ('ready_for_review', 'passed'))
        self.assertEqual(state['recovery']['reason'], 'none')
        receipt = self.fx.wait_receipt(self.task)
        self.assertEqual(receipt['files_changed'], ['first.txt'])
        self.assertEqual(receipt['gate_verdict'], 'pass')
        self.assertTrue((self.fx.cwd / '.omc' / 'project-memory.json').exists())
        # A real external edit is still drift.
        (self.fx.cwd / 'first.txt').write_text('external drift\n')
        self.assertEqual(self.status()['recovery']['reason'], 'artifact_drift')

    def test_hook_state_between_rounds_does_not_block_the_answer(self):
        # Round 1 leaves hook state on disk; the answer's content checkpoint
        # runs afterwards and must still accept the Brain's reply.
        question = self.question('RESUME HOOK STATE Find missing default, then ask.')
        self.assertEqual(question['status'], 'waiting_input')
        self.assertTrue((self.fx.cwd / '.omc' / 'project-memory.json').exists())
        self.assertTrue(question['answer_allowed'])
        self.assertTrue(self.answer(self.payload(question))['ok'])
        receipt = self.fx.wait_receipt(self.task)
        state = self.status()
        self.assertEqual((state['status'], state['verification']), ('ready_for_review', 'passed'))
        self.assertEqual(set(receipt['files_changed']), {'first.txt', 'second.txt'})
        self.assertEqual(len(self.fx.seen()), 2)

    def test_hook_state_in_the_answer_window_does_not_reject_the_answer(self):
        # Hooks may fire after a round publishes its checkpoint and before the
        # Brain answers. That write is not external drift and must not block it.
        question = self.question()
        (self.fx.cwd / '.omc' / 'state').mkdir(parents=True)
        (self.fx.cwd / '.omc' / 'state' / 'idle-notif-cooldown.json').write_text('{"at": 1}\n')
        self.assertEqual(question['status'], 'waiting_input')
        self.assertTrue(question['answer_allowed'])
        self.assertTrue(self.answer(self.payload(question))['ok'])
        receipt = self.fx.wait_receipt(self.task)
        state = self.status()
        self.assertEqual((state['status'], state['verification']), ('ready_for_review', 'passed'))
        self.assertEqual(set(receipt['files_changed']), {'first.txt', 'second.txt'})
        self.assertEqual(len(self.fx.seen()), 2)

    def test_real_edit_in_the_answer_window_still_rejects_the_answer(self):
        # Companion guard: only harness state is exempt from the checkpoint.
        question = self.question()
        (self.fx.cwd / '.omc' / 'state').mkdir(parents=True)
        (self.fx.cwd / '.omc' / 'state' / 'idle-notif-cooldown.json').write_text('{"at": 1}\n')
        (self.fx.cwd / 'concurrent.txt').write_text('unrelated write\n')
        self.assertEqual(self.answer(self.payload(question))['http_status'], 409)
        self.assertEqual(len(self.fx.seen()), 1)
        self.assertFalse((self.fx.cwd / 'second.txt').exists())

    def test_failed_check_does_not_repair_or_claim_ready(self):
        self.verify_cmd = 'false'
        self.assertNotEqual(self.run_worker('DIRECT').returncode, 0)
        view = self.status()
        self.assertEqual((view['status'], view['verification']), ('failed', 'failed'))
        self.assertEqual(len(self.fx.seen()), 1)

    def test_missing_oversized_and_extra_output_fields_are_rejected(self):
        from cc_runner.collaboration import CollaborationError, worker_handoff
        cases = [None, {}, {'status': 'needs_input'}, {'status': 'completed', 'question': 'no'},
                 {'status': 'needs_input', 'question': 'x' * 1201},
                 {'status': 'needs_input', 'question': 'question', 'evidence': ['ref'] * 5},
                 {'status': 'needs_input', 'question': 'question', 'evidence': ['x' * 241]},
                 {'status': 'completed', 'evidence': ['ref'] * 5}, {'status': 'completed', 'evidence': ['x' * 241]},
                 {'status': 'completed', 'evidence': 'not-a-list'}, {'status': 'completed', 'evidence': [7]},
                 {'status': 'completed', 'question': 'still asking', 'evidence': ['ref']}]
        for output in cases:
            with self.subTest(output=output):
                with self.assertRaises(CollaborationError):
                    worker_handoff(output)

    def test_lost_confirmation_keeps_partial_changes_without_a_handoff_or_retry(self):
        self.assertNotEqual(self.run_worker('LOST CONFIRMATION').returncode, 0)
        view = self.status()
        self.assertEqual(view['status'], 'failed')
        self.assertIsNone(view['question'])
        self.assertEqual((self.fx.cwd / 'first.txt').read_text(), 'partial turn without a result\n')
        receipt = self.fx.wait_receipt(self.task)
        self.assertIn('first.txt', receipt['files_changed'])
        self.assertEqual(receipt['verify_results'], [])
        self.assertIn('+partial turn without a result', self.fx.cli('diff', self.task).stdout)
        self.assertEqual(len(self.fx.seen()), 1)
        self.assertNotEqual(self.fx.cli('run', '--no-ui', '--resume', '--task', self.task, 'retry').returncode, 0)
        self.assertEqual(len(self.fx.seen()), 1)

    def test_cross_task_and_changed_contract_answers_cannot_dispatch(self):
        question = self.question()
        payload = self.payload(question)
        wrong_task = '0' * 32 if question['task_id'] != '0' * 32 else '1' * 32
        for bad in (dict(payload, task_id=wrong_task), dict(payload, contract_revision=2)):
            self.assertEqual(self.answer(bad)['http_status'], 409)
            self.assertEqual(self.status(), question)
            self.assertEqual(len(self.fx.seen()), 1)

    def test_conflicting_answer_replay_cannot_dispatch_again(self):
        payload = self.payload(self.question())
        self.assertTrue(self.answer(payload)['ok'])
        self.fx.wait_receipt(self.task)
        completed = self.status()
        conflicting = dict(payload, answer='Change the default instead of preserving it.')
        self.assertEqual(self.answer(conflicting)['http_status'], 409)
        self.assertEqual(self.status(), completed)
        self.assertTrue(self.answer(payload)['ok'])
        self.assertEqual(len(self.fx.seen()), 2)

    def test_wrong_round_and_workspace_change_cannot_resume(self):
        question = self.question()
        payload = self.payload(question)
        self.assertEqual(self.answer(dict(payload, run_id='0' * 32))['http_status'], 409)
        self.assertEqual(self.status()['status'], 'waiting_input')
        (self.fx.cwd / 'concurrent.txt').write_text('unrelated write\n', encoding='utf-8')
        self.assertEqual(self.answer(payload)['http_status'], 409)
        self.assertEqual(len(self.fx.seen()), 1)
        self.assertFalse((self.fx.cwd / 'second.txt').exists())

    def test_stop_while_waiting_prevents_later_answer(self):
        question = self.question()
        stop = self.fx.cli('stop', self.task)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(self.status()['status'], 'stopped')
        self.assertEqual(self.answer(self.payload(question))['http_status'], 409)
        self.assertEqual(len(self.fx.seen()), 1)

    def test_malformed_worker_output_is_not_a_question_or_success(self):
        result = self.run_worker('MALFORMED')
        self.assertNotEqual(result.returncode, 0)
        state = self.status()
        self.assertEqual(state['status'], 'failed')
        self.assertIsNone(state.get('question'))
        self.assertEqual(len(self.fx.seen()), 1)

    def test_subagent_result_and_free_text_do_not_create_a_handoff(self):
        self.assertNotEqual(self.run_worker('NESTED').returncode, 0)
        self.assertEqual(self.status()['status'], 'failed')
        self.assertIsNone(self.status()['question'])

    def test_legacy_run_and_steer_cannot_replace_pending_question(self):
        question = self.question()
        run = self.fx.cli('run', '--no-ui', '--task', self.task, '--resume=mock-collab-session', 'do something else')
        self.assertNotEqual(run.returncode, 0)
        steer = self.fx.cli('steer', self.task, 'do something else')
        self.assertNotEqual(steer.returncode, 0)
        self.assertEqual(self.status(), question)
        self.assertEqual(len(self.fx.seen()), 1)

    def test_collaboration_guard_rejects_legacy_before_reading_stdin(self):
        self.question()
        process = subprocess.Popen([sys.executable, str(verify_v3.RUNNER), 'run', '--no-ui',
                                    '--task', self.task, '--resume=mock-collab-session'],
                                   cwd=self.fx.cwd, env=self.fx.env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            exited = False
            try:
                process.wait(timeout=2)
                exited = True
            except subprocess.TimeoutExpired:
                pass
            self.assertTrue(exited, 'collaborative slug must be rejected while stdin remains open')
            self.assertNotEqual(process.returncode, 0)
            stdout, _ = process.communicate(timeout=2)
            self.assertIn('Use answer', stdout)
            self.assertEqual(len(self.fx.seen()), 1)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

    def test_answer_rejects_options_and_null_ids_without_dispatch(self):
        question = self.question()
        payload = self.payload(question)
        for bad in (dict(payload, verify=['true']), dict(payload, question_id=None, run_id=None)):
            self.assertEqual(self.answer(bad)['http_status'], 400)
        self.assertEqual(len(self.fx.seen()), 1)
        self.assertEqual(self.status(), question)

    def test_checks_that_modify_the_checkout_do_not_certify_it(self):
        self.verify_cmd = 'printf changed > first.txt'
        result = self.run_worker('DIRECT')
        self.assertNotEqual(result.returncode, 0)
        view = self.status()
        self.assertEqual(view['status'], 'conflict')
        self.assertEqual(view['verification'], 'stale')

    def test_direct_execution_without_checks_does_not_claim_verified(self):
        self.verify_cmd = None
        result = self.run_worker('DIRECT')
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        view = self.status()
        self.assertEqual(view['status'], 'ready_for_review')
        self.assertEqual(view['verification'], 'not_run')

    def test_already_dirty_checkout_is_rejected_before_worker_launch(self):
        (self.fx.cwd / 'first.txt').write_text('not part of task\n', encoding='utf-8')
        result = self.run_worker()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.fx.calls.exists())
        self.assertEqual((self.fx.cwd / 'first.txt').read_text(), 'not part of task\n')

    def test_http_receipt_reads_pending_question_and_preserves_same_origin_stop(self):
        question = self.question()
        state = self.fx.read(self.task, 'state.json')
        port = verify_v3.free_port()
        process = subprocess.Popen([sys.executable, verify_v3.RUNNER, 'ui', '--port', str(port), '--no-open'],
                                   cwd=self.fx.cwd, env=self.fx.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (process.terminate(), process.wait(timeout=5)))

        def request(method, path, body=None, **headers):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.request(method, path, body, headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        for _ in range(50):
            try:
                code, receipt = request('GET', f'/api/receipt?task={self.task}')
                break
            except ConnectionRefusedError:
                self.assertIsNone(process.poll())
                time.sleep(0.03)
        else:
            self.fail('Fixture HTTP server did not become ready')
        self.assertEqual(code, 200)
        self.assertEqual(receipt['collaboration'], question)
        stop = json.dumps({'task': self.task, 'started_at': state['started_at']})
        code, _ = request('POST', '/api/stop', stop, **{'Content-Type': 'application/json', 'Origin': 'http://example.invalid'})
        self.assertEqual(code, 403)
        self.assertEqual(self.status()['status'], 'waiting_input')
        code, _ = request('POST', '/api/stop', stop, **{'Content-Type': 'application/json', 'Origin': f'http://127.0.0.1:{port}'})
        self.assertEqual(code, 200)
        self.assertEqual(self.status()['status'], 'stopped')

    def test_sidecar_reads_the_same_question_and_stops_without_a_worker_pid(self):
        question = self.question()
        state = self.fx.read(self.task, 'state.json')
        self.fx.sidecar(f'''
const receipt = monitor.getReceipt({json.dumps(self.task)}, runsRoot);
assert.equal(receipt.collaboration.status, 'waiting_input');
assert.equal(receipt.collaboration.question.id, {json.dumps(question['question']['id'])});
assert.equal(receipt.collaboration.run_id, {json.dumps(question['run_id'])});
assert.equal(receipt.collaboration.answer_allowed, true);
assert.equal(receipt.collaboration.recovery.reason, 'none');
assert.equal(receipt.collaboration.delivery_evidence.brain_consumption, 'unknown');
assert.equal(receipt.collaboration.team_readiness.capability, 'unsupported');
assert.equal(monitor.listRuns(runsRoot)[0].status, 'waiting_input');
const stop = monitor.stopRun({json.dumps(self.task)}, runsRoot, {state['started_at']});
assert.equal(stop.ok, true);
assert.equal(monitor.getReceipt({json.dumps(self.task)}, runsRoot).collaboration.status, 'stopped');
''')
        self.assertEqual(self.status()['status'], 'stopped')
        self.assertEqual(self.answer(self.payload(question))['http_status'], 409)

    def test_preview_mcp_starts_reads_and_answers_without_changing_default_tools(self):
        schema = lambda: {tool['name']: tool['inputSchema'] for tool in
                          self.fx.rpc({'method': 'tools/list', 'id': 1})[1]['tools']}
        preview = 'CC_DELEGATE_COLLABORATION_PREVIEW'
        self.fx.env.pop(preview, None)
        self.assertNotIn('cc_answer', schema())
        self.assertNotIn('collaborative', schema()['cc_start']['properties'])
        args = dict(task=self.task, cwd=str(self.fx.cwd), prompt='Find missing default', collaborative=True)
        self.assertTrue(self.fx.call('cc_start', **args)['isError'])
        self.assertFalse(self.fx.calls.exists())
        self.fx.env[preview] = '1'
        self.assertIn('collaborative', schema()['cc_start']['properties'])
        self.assertIn('cc_answer', schema())
        self.assertNotIn('model', schema()['cc_answer']['properties'])

        def call(tool, **kwargs):
            result = self.fx.call(tool, **kwargs)
            self.assertFalse(result.get('isError'), result)
            text = result['content'][0]['text']
            self.assertLessEqual(len(text.encode('utf-8')), 3072)
            return json.loads(text)

        self.assertTrue(call('cc_start', **args)['ok'])
        for _ in range(30):
            receipt = call('cc_receipt', task=self.task)
            if receipt['status'] == 'waiting_input':
                break
        self.assertEqual(receipt['status'], 'waiting_input')
        self.assertFalse(receipt['ready'])
        self.assertTrue(call('cc_answer', task=self.task, **self.payload(receipt['collaboration']))['ok'])
        self.fx.wait_receipt(self.task)
        receipt = call('cc_receipt', task=self.task)
        self.assertEqual(receipt['status'], 'ready_for_review')
        self.assertEqual(receipt['gate_verdict'], 'pass')
        (self.fx.cwd / 'second.txt').write_text('later edit\n')
        receipt = call('cc_receipt', task=self.task)
        self.assertEqual(receipt['status'], 'conflict')
        self.assertFalse(receipt['ready'])
        self.assertNotEqual(receipt.get('gate_verdict'), 'pass')

    def test_final_verification_becomes_stale_after_an_edit(self):
        question = self.question()
        self.assertTrue(self.answer(self.payload(question))['ok'])
        self.fx.wait_receipt(self.task)
        self.assertEqual(self.status()['verification'], 'passed')
        (self.fx.cwd / 'second.txt').write_text('changed after checking\n', encoding='utf-8')
        self.assertEqual(self.status()['verification'], 'stale')


if __name__ == '__main__':
    unittest.main(verbosity=2)
