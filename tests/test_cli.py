import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from auth_helper import sign_desktop_request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from main import create_app, VERSION
import cli
from groups import PAD_COLORS


class CommandLineApiTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.work = Path(self.folder.name) / 'work'
        self.work.mkdir()
        self.app = create_app(self.folder.name, self.folder.name, control_token='cli-token')
        self.engine = self.app.state.engine
        self.client = TestClient(self.app, base_url='http://127.0.0.1:48731', client=('127.0.0.1', 50000))
        self.client.event_hooks['request'].append(sign_desktop_request)

    def call(self, *args, stdin='', lang='ko', token='cli-token'):
        response = self.client.post('/api/cli', json={'args': list(args), 'cwd': str(self.work), 'stdin': stdin},
                                    headers={'X-StackPad-Control': token, 'X-StackPad-Lang': lang})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def ok(self, *args, **options):
        result = self.call(*args, **options)
        self.assertEqual(result['exit_code'], 0, result['error'])
        return json.loads(result['output'])

    def test_desktop_proof_is_single_use_and_bound_to_body(self):
        body = b'{"args":["padset","list"]}'
        path = '/api/cli'
        signed = self.client.build_request('POST', path, content=body,
                                           headers={'X-StackPad-Control': 'cli-token'})
        signed.headers['Content-Type'] = 'application/json'
        sign_desktop_request(signed)
        independent = TestClient(self.app, base_url='http://127.0.0.1:48731', client=('127.0.0.1', 50000))
        self.assertEqual(independent.post(path, content=b'{}', headers={'Content-Type': 'application/json', 'X-StackPad-Control': signed.headers['X-StackPad-Control']}).status_code, 403)
        self.assertEqual(independent.send(signed).status_code, 200)
        self.assertEqual(independent.send(signed).status_code, 403)
        self.assertEqual(independent.post(path, json={}, headers={'X-StackPad-Control': 'cli-token'}).status_code, 403)

    def test_requires_the_control_token_from_this_pc(self):
        self.assertEqual(self.client.post('/api/cli', json={'args': ['padset', 'list']}, headers={'X-StackPad-Control': 'wrong'}).status_code, 403)
        self.assertEqual(self.client.post('/api/cli', json={'args': ['padset', 'list']}, headers={'Origin': 'http://127.0.0.1:48731'}).status_code, 403)
        remote = TestClient(self.app, base_url='https://pc.example.ts.net', client=('127.0.0.1', 50001), headers={'X-Forwarded-For': '100.64.0.2'})
        remote.event_hooks['request'].append(sign_desktop_request)
        self.assertEqual(remote.post('/api/cli', json={'args': ['padset', 'list']}, headers={'X-StackPad-Control': 'cli-token'}).status_code, 403)

    def test_help_version_and_usage_errors(self):
        result = self.call('help')
        self.assertEqual(result['exit_code'], 0)
        self.assertIn('padset list', result['output'])
        self.assertIn('StackPad command line', self.call('help', lang='en')['output'])
        self.assertIn('#22c55e', self.call('help', 'pad', lang='en')['output'])
        self.assertEqual(self.ok('version'), {'engine': VERSION})
        wrong = self.call('pad', 'fly')
        self.assertEqual(wrong['exit_code'], 2)
        self.assertIn('stackpad-cli help', wrong['error'])
        self.assertTrue(self.call('pad', 'fly', lang='en')['error'].startswith('Check the command:'))

    def test_environment_option_preserves_other_settings(self):
        pad = self.ok('pad', 'add', '--name', 'API', '--command', 'uv run main.py', '--environment', 'production')['pad']
        self.assertEqual(pad['environment'], 'production')
        renamed = self.ok('pad', 'update', pad['id'], '--name', 'Backend')['pad']
        self.assertEqual(renamed['environment'], 'production')
        changed = self.ok('pad', 'update', pad['id'], '--environment', 'development')['pad']
        self.assertEqual(changed['environment'], 'development')
        shown = self.ok('pad', 'show', pad['id'])
        self.assertEqual(shown['input']['environment'], 'development')
        self.assertEqual(shown['components'][0]['command'], 'uv run main.py')
        self.assertEqual(self.call('pad', 'update', pad['id'], '--environment', 'staging')['exit_code'], 2)
        self.assertEqual(self.ok('pad', 'show', pad['id'])['environment'], 'development')
        for lang in ('ko', 'en'):
            self.assertIn('--environment development|production', self.call('help', 'pad', lang=lang)['output'])

    def test_padsets(self):
        added = self.ok('padset', 'add', '업무')
        lab = self.ok('padset', 'add', 'Lab')
        self.assertEqual(self.ok('padset', 'rename', 'lab', '실험')['id'], lab['id'])
        listing = self.ok('padset', 'order', '실험', added['id'])['padsets']
        self.assertEqual([s['id'] for s in listing], [lab['id'], added['id'], 'default'])
        self.assertEqual(listing[0]['free_slots'], list(range(16)))
        self.assertEqual(self.call('padset', 'add', ' 실험 ')['exit_code'], 1)
        missing = self.call('padset', 'delete', '없음', lang='en')
        self.assertEqual((missing['exit_code'], missing['error']), (1, 'Pad set not found: 없음'))
        self.ok('padset', 'delete', '업무')
        self.assertNotIn('업무', [s['name'] for s in self.engine.config['padsets']])

    def test_add_chooses_current_least_used_color_and_update_preserves_it(self):
        first = self.ok('pad', 'add', '--name', 'First', '--command', 'node first.js')['pad']
        second = self.ok('pad', 'add', '--name', 'Second', '--command', 'node second.js')['pad']
        self.assertEqual((first['color'], second['color']), PAD_COLORS[:2])
        self.ok('pad', 'delete', first['id'])
        replacement = self.ok('pad', 'add', '--name', 'Replacement', '--command', 'node app.js')['pad']
        self.assertEqual(replacement['color'], PAD_COLORS[0])
        updated = self.ok('pad', 'update', second['id'], '--name', 'Renamed')['pad']
        self.assertEqual(updated['color'], PAD_COLORS[1])

    def test_color_counts_groups_once_across_padsets_after_palette_is_used(self):
        group = {'name': 'Group', 'color': PAD_COLORS[0], 'components': [
            {'kind': 'local', 'name': name, 'command': 'node app.js', 'cwd': str(self.work)}
            for name in ('API', 'Web', 'Worker')]}
        self.ok('pad', 'add', '--json', '-', stdin=json.dumps(group))
        for index, value in enumerate(PAD_COLORS[1:], 1):
            self.ok('pad', 'add', '--name', f'Pad {index}', '--command', 'node app.js', '--color', value)
        self.ok('padset', 'add', 'Next')
        first = self.ok('pad', 'add', '--name', 'Next 1', '--command', 'node app.js', '--padset', 'Next')['pad']
        second = self.ok('pad', 'add', '--name', 'Next 2', '--command', 'node app.js', '--padset', 'Next')['pad']
        self.assertEqual((first['color'], second['color']), PAD_COLORS[:2])
        explicit = self.ok('pad', 'add', '--name', 'Explicit', '--command', 'node app.js', '--padset', 'Next', '--color', PAD_COLORS[0])['pad']
        self.assertEqual(explicit['color'], PAD_COLORS[0])

    def test_single_pad_lifecycle(self):
        self.ok('padset', 'add', '업무')
        added = self.ok('pad', 'add', '--name', 'API', '--command', 'uv run main.py', '--port', '8000', '--padset', '업무', '--color', '#3B82F6', '--restart', 'on-failure', '--restart-max', '5')['pad']
        self.assertEqual((added['slot'], added['padset'], added['type'], added['color']), (0, '업무', 'single', '#3b82f6'))
        self.assertEqual(added['components'][0]['cwd'], str(self.work.resolve()))
        self.assertEqual(added['components'][0]['restart_policy'], 'on-failure')
        self.assertEqual(added['components'][0]['restart_max'], 5)
        second = self.ok('pad', 'add', '--name', 'Web', '--command', 'npm run dev', '--cwd', '.', '--padset', '업무')['pad']
        self.assertEqual(second['slot'], 1)
        shown = self.ok('pad', 'show', 'api')
        self.assertEqual(shown['input']['components'][0]['id'], added['id'])
        updated = self.ok('pad', 'update', 'API', '--port', 'none', '--name', 'Backend', '--autostart', '--restart', 'never')['pad']
        self.assertEqual((updated['id'], updated['name'], updated['components'][0]['port'], updated['autostart']), (added['id'], 'Backend', None, True))
        self.assertEqual(updated['components'][0]['restart_policy'], 'never')
        self.assertEqual(updated['components'][0]['command'], 'uv run main.py')
        self.assertEqual(self.call('pad', 'move', 'Backend', '--slot', '1')['exit_code'], 1)
        moved = self.ok('pad', 'move', 'Backend', '--slot', '5', '--padset', 'default')['pad']
        self.assertEqual((moved['slot'], moved['padset_id']), (5, 'default'))
        self.assertEqual([p['name'] for p in self.ok('pad', 'list', '--padset', '업무')['pads']], ['Web'])
        self.ok('pad', 'delete', added['id'])
        self.assertEqual(len(self.ok('pad', 'list')['pads']), 1)

    def test_group_pad_from_json_on_standard_input(self):
        body = {'name': '앱', 'wait_ready': True, 'components': [
            {'kind': 'local', 'name': 'API', 'command': 'uv run api.py', 'cwd': str(self.work)},
            {'kind': 'local', 'name': 'Web', 'command': 'npm run dev', 'cwd': str(self.work), 'port': 5173}]}
        pad = self.ok('pad', 'add', '--json', '-', '--slot', '3', stdin=json.dumps(body))['pad']
        self.assertEqual((pad['type'], pad['slot'], pad['status'], [c['name'] for c in pad['components']]), ('group', 3, 'stopped', ['API', 'Web']))
        rejected = self.call('pad', 'update', '앱', '--command', 'x')
        self.assertEqual(rejected['exit_code'], 1)
        current = self.ok('pad', 'show', pad['id'])['input']
        current['components'][1]['port'] = 3000
        changed = self.ok('pad', 'update', '앱', '--json', '-', stdin=json.dumps(current))['pad']
        self.assertEqual(changed['components'][1]['port'], 3000)
        self.assertEqual([c['id'] for c in changed['components']], [c['id'] for c in pad['components']])
        bad = self.call('pad', 'add', '--json', '-', stdin='[1]')
        self.assertEqual(bad['exit_code'], 1)
        invalid = self.call('pad', 'add', '--name', 'X', '--command', 'a', '--cwd', 'missing-folder')
        self.assertEqual(invalid['exit_code'], 1)
        self.assertEqual(invalid['error'], 'cwd: 존재하는 폴더의 전체 경로를 입력해 주세요.')

    def test_run_control_routes_single_and_group_pads(self):
        single = self.ok('pad', 'add', '--name', 'API', '--command', 'uv run api.py')['pad']
        group = self.ok('pad', 'add', '--json', '-', stdin=json.dumps({'name': '묶음', 'components': [
            {'name': 'A', 'command': 'a', 'cwd': str(self.work)}, {'name': 'B', 'command': 'b', 'cwd': str(self.work)}]}))['pad']
        with patch.object(self.engine, 'start') as start, patch.object(self.engine, 'stop') as stop, patch.object(self.engine, 'restart') as restart, \
                patch.object(self.engine, 'group_action') as group_action:
            self.ok('pad', 'start', 'API', '--takeover')
            start.assert_called_once_with(single['id'], True)
            self.ok('pad', 'stop', 'api')
            stop.assert_called_once_with(single['id'])
            self.ok('pad', 'restart', single['id'])
            restart.assert_called_once_with(single['id'])
            self.ok('pad', 'start', '묶음')
            self.ok('pad', 'restart', '묶음')
            self.assertEqual([c.args[:2] for c in group_action.call_args_list], [(group['id'], 'start'), (group['id'], 'stop'), (group['id'], 'start')])
        with patch.object(self.engine, 'start', side_effect=ValueError('이미 실행 중인 서비스입니다.')):
            failed = self.call('pad', 'start', 'API', lang='en')
        self.assertEqual((failed['exit_code'], failed['error']), (1, 'The service is already running.'))
        with patch.object(self.engine, 'tail', side_effect=lambda sid: f'log {sid}'):
            self.assertEqual(self.call('pad', 'logs', 'API')['output'], f"log {single['id']}\n")
            both = self.call('pad', 'logs', '묶음')['output']
            self.assertIn('===== A =====', both)
            self.assertEqual(self.call('pad', 'logs', '묶음', '--component', 'b')['output'], f"log {group['components'][1]['id']}\n")

    def test_same_name_in_two_padsets_needs_an_id(self):
        self.ok('padset', 'add', '업무')
        self.ok('pad', 'add', '--name', 'API', '--command', 'a')
        self.ok('pad', 'add', '--name', 'API', '--command', 'a', '--padset', '업무')
        ambiguous = self.call('pad', 'show', 'API')
        self.assertEqual(ambiguous['exit_code'], 1)
        self.assertIn('ID', ambiguous['error'])

    def test_scene_and_schedule_commands(self):
        pad = self.ok('pad', 'add', '--name', 'Web', '--command', 'a')['pad']

        # scene add
        scene = self.ok('scene', 'add', '--name', 'Dev', '--pads', 'Web', '--color', '#10b981')
        self.assertEqual(scene['name'], 'Dev')
        self.assertEqual(scene['pad_ids'], [pad['id']])

        # scene list & show
        scenes = self.ok('scene', 'list')
        self.assertEqual(len(scenes), 1)
        shown = self.ok('scene', 'show', 'Dev')
        self.assertEqual(shown['id'], scene['id'])

        # schedule add
        sched = self.ok('schedule', 'add', '--scene', 'Dev', '--action', 'start', '--time', '09:00', '--days', 'mon-fri')
        self.assertEqual(sched['target_type'], 'scene')
        self.assertEqual(sched['target_id'], scene['id'])
        self.assertEqual(sched['days'], [0, 1, 2, 3, 4])

        # schedule list
        scheds = self.ok('schedule', 'list')
        self.assertEqual(len(scheds), 1)

        # schedule disable & delete
        toggled = self.ok('schedule', 'disable', sched['id'])
        self.assertFalse(toggled['enabled'])
        self.ok('schedule', 'delete', sched['id'])
        self.assertEqual(len(self.ok('schedule', 'list')), 0)

        # scene delete
        self.ok('scene', 'delete', 'Dev')
        self.assertEqual(len(self.ok('scene', 'list')), 0)

    def test_compose_pad_cli_and_help(self):
        compose = self.work / 'docker-compose.yml'
        compose.write_text('services:\n  db:\n    image: postgres:16\n', 'utf-8')
        for lang in ('ko', 'en'):
            self.assertIn('--compose FILE', self.call('help', 'pad', lang=lang)['output'])
        added = self.ok('pad', 'add', '--name', 'Halla Compose', '--compose', 'docker-compose.yml')['pad']
        self.assertEqual(added['components'][0]['kind'], 'compose')
        self.assertEqual(added['components'][0]['compose_file'], str(compose.resolve()))
        shown = self.ok('pad', 'show', 'Halla Compose')
        self.assertEqual(shown['input']['components'][0]['compose_file'], str(compose.resolve()))
        # Group pad mixing compose + local via --json
        group_body = {
            'name': 'Halla Dev',
            'wait_ready': True,
            'components': [
                {'kind': 'compose', 'name': 'Halla Compose', 'compose_file': str(compose.resolve())},
                {'kind': 'local', 'name': 'Halla API', 'command': 'uv run uvicorn main:app', 'cwd': str(self.work), 'port': 8000},
            ],
        }
        self.ok('pad', 'delete', added['id'])
        group = self.ok('pad', 'add', '--json', '-', stdin=json.dumps(group_body))['pad']
        self.assertEqual([c['kind'] for c in group['components']], ['compose', 'local'])
        self.assertEqual(group['components'][0]['compose_file'], str(compose.resolve()))

    def test_wait_ready_timeout_cli_and_json(self):
        group_body = {
            'name': 'Timeout App',
            'wait_ready': True,
            'wait_ready_timeout': 90,
            'components': [
                {'kind': 'local', 'name': 'API', 'command': 'echo api', 'cwd': str(self.work), 'port': 8000},
                {'kind': 'local', 'name': 'Web', 'command': 'echo web', 'cwd': str(self.work), 'port': 5173},
            ],
        }
        group = self.ok('pad', 'add', '--json', '-', stdin=json.dumps(group_body))['pad']
        self.assertEqual(self.ok('pad', 'show', group['id'])['input']['wait_ready_timeout'], 90)
        self.ok('pad', 'update', group['id'], '--wait-ready-timeout', '120')
        self.assertEqual(self.ok('pad', 'show', group['id'])['input']['wait_ready_timeout'], 120)
        self.ok('pad', 'update', group['id'], '--wait-ready-timeout', 'none')
        self.assertIsNone(self.ok('pad', 'show', group['id'])['input']['wait_ready_timeout'])


class ErrorTextTests(unittest.TestCase):
    def test_failure_without_a_message_names_the_error(self):
        self.assertEqual(cli.message(TimeoutError(), 'ko'), 'TimeoutError')


if __name__ == '__main__':
    unittest.main()
