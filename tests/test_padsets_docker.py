import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from engine import Engine, ServiceInput
from groups import GroupInput, PadInput
from padsets import PadsetInput, PadsetWidgetInput
from docker_services import DockerServiceInput, ComposeServiceInput, DockerCliError, docker_cli, compose_cli


class PadsetTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.engine = Engine(self.directory.name)

    def pad(self, slot=0, padset='default', count=1):
        return PadInput(name='앱', slot=slot, padset_id=padset, components=[{'name': str(i), 'command': 'echo test', 'cwd': self.directory.name} for i in range(count)])

    def test_sixteen_independent_slots_and_reopen(self):
        second = self.engine.save_padset(PadsetInput(name='개발'))
        for slot in range(16):
            self.engine.save_pad(self.pad(slot))
            self.engine.save_pad(self.pad(slot, second))
        self.assertEqual(len(self.engine.config['services']), 32)
        with self.assertRaises(ValueError):
            self.engine.save_pad(self.pad(0, second))
        restored = Engine(self.directory.name)
        self.assertEqual(len(restored.config['padsets']), 2)
        self.assertEqual(len(restored.config['services']), 32)

    def test_migrates_existing_group_and_services(self):
        gid = self.engine.save_pad(self.pad(count=2))
        data = self.engine.config
        del data['padsets']
        for p in [*data['services'], *data['groups']]:
            del p['padset_id']
        self.engine.save()
        restored = Engine(self.directory.name)
        self.assertEqual(restored.group(gid)['padset_id'], 'default')
        self.assertTrue(all(s['padset_id'] == 'default' for s in restored.config['services']))
        self.assertTrue(all(s['command'] == 'echo test' for s in restored.config['services']))

    def test_one_widget_per_padset_and_can_be_none(self):
        second = self.engine.save_padset(PadsetInput(name='개발'))
        self.engine.save_padset_widget(second, PadsetWidgetInput(widget='system'))
        self.assertNotIn('widget', self.engine.padset('default'))
        self.engine.save_padset_widget('default', PadsetWidgetInput(widget=None))
        self.engine.save_padset(PadsetInput(name='운영'), second)

        restored = Engine(self.directory.name)
        self.assertIsNone(restored.padset('default')['widget'])
        self.assertEqual(restored.padset(second)['widget'], 'system')
        with patch.object(restored, 'save', side_effect=OSError):
            with self.assertRaises(OSError):
                restored.save_padset_widget(second, PadsetWidgetInput(widget=None))
        self.assertEqual(restored.padset(second)['widget'], 'system')
        for invalid in ('', 'System', '../x', 'a' * 41):
            with self.assertRaises(ValueError):
                PadsetWidgetInput(widget=invalid)
        with self.assertRaises(ValueError):
            PadsetWidgetInput(widget='system', width='half')

    def test_earlier_widget_lists_keep_their_first_widget(self):
        self.engine.save()
        path = self.engine.path
        config = json.loads(path.read_text('utf-8'))
        config['padsets'][0]['widgets'] = [{'kind': 'system', 'width': 'half'}, {'kind': 'ai-usage', 'width': 'full'}]
        config['padsets'].append({'id': 'empty', 'name': '빈 셋', 'widgets': []})
        path.write_text(json.dumps(config), 'utf-8')
        restored = Engine(self.directory.name)
        self.assertEqual(restored.padset('default'), {'id': 'default', 'name': config['padsets'][0]['name'], 'widget': 'system'})
        self.assertIsNone(restored.padset('empty')['widget'])
        self.assertNotIn('widgets', json.loads(path.read_text('utf-8'))['padsets'][1])

    def test_move_group_and_slot_collisions_are_scoped(self):
        second = self.engine.save_padset(PadsetInput(name='개발'))
        gid = self.engine.save_pad(self.pad(count=2))
        other = self.engine.save_pad(self.pad(padset=second))
        with self.assertRaises(ValueError):
            self.engine.move_pad(gid, 0, second)
        self.engine.move_pad(gid, 1, second)
        self.assertTrue(all(self.engine.service(sid)['padset_id'] == second for sid in self.engine.group(gid)['member_ids']))
        self.assertEqual(self.engine.group(gid)['padset_id'], second)
        self.engine.dissolve_group(gid)
        self.assertEqual(sorted(s['slot'] for s in self.engine.config['services']), [0, 1, 2])
        self.assertEqual(self.engine.service(other)['slot'], 0)

    def test_edit_move_and_invalid_set_leave_original(self):
        second = self.engine.save_padset(PadsetInput(name='개발'))
        pid = self.engine.save_pad(self.pad())
        values = self.pad(15, second)
        values.components[0].id = pid
        self.engine.save_pad(values, pid)
        self.assertEqual(self.engine.service(pid)['padset_id'], second)
        with self.assertRaises(ValueError):
            self.engine.save_pad(self.pad(padset='missing'))
        self.assertEqual(len(self.engine.config['services']), 1)
        with self.assertRaises(ValueError):
            self.engine.delete_padset(second)
        self.engine.delete_padset('default')
        with self.assertRaises(ValueError):
            self.engine.delete_padset(second)

    def test_set_name_and_legacy_service_slot_guard(self):
        second = self.engine.save_padset(PadsetInput(name='개발'))
        self.engine.save_pad(self.pad())
        values = ServiceInput(name='단독', command='echo test', cwd=self.directory.name, slot=0, padset_id=second)
        self.engine.add(values)
        with self.assertRaises(ValueError):
            self.engine.add(values)
        self.engine.save_padset(PadsetInput(name='운영'), second)
        with self.assertRaises(ValueError):
            self.engine.save_padset(PadsetInput(name='운영'))


class DockerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.engine = Engine(self.directory.name)
        self.running = False
        self.health = 'healthy'
        self.commands = []
        self.mock = patch('docker_services.docker_cli', side_effect=self.cli)
        self.mock.start()
        self.addCleanup(self.mock.stop)

    def cli(self, *args):
        self.commands.append(args)
        if args[0] == 'inspect':
            if args[2] == '{{.Id}}':
                return 'a' * 64 + '\n'
            return json.dumps({'state': {'Running': self.running, 'ExitCode': 0, 'Health': {'Status': self.health}, 'StartedAt': '2026-10-12T00:00:00Z'}, 'name': '/test-api', 'ports': {'5432/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '47000'}, {'HostIp': '::', 'HostPort': '47000'}], '6379/tcp': None}})
        if args[0] == 'start':
            self.running = True
        elif args[0] == 'stop':
            self.running = False
        elif args[0] == 'logs':
            return 'ready\n'
        elif args[0] == 'ls':
            return json.dumps({'ID': 'a' * 64, 'Names': 'test-api', 'Image': 'nginx', 'Status': 'Up'})
        return ''

    def register(self):
        return self.engine.save_pad(PadInput(name='컨테이너', slot=0, components=[{'name': '웹', 'kind': 'docker', 'container': 'test-api'}]))

    def test_register_start_health_stop_logs_and_delete_only_registration(self):
        pid = self.register()
        self.assertEqual(self.engine.service(pid)['container'], 'a' * 64)
        self.engine.start(pid)
        self.assertTrue(self.engine.active(pid))
        self.assertEqual(self.engine.snapshot()[0]['status'], 'running')
        self.health = 'unhealthy'
        self.assertEqual(self.engine.status_of(pid), 'unhealthy')
        with self.assertRaises(ValueError):
            self.engine.delete_pad(pid)
        with patch('engine.docker_cli', side_effect=self.cli):
            self.assertEqual(self.engine.tail(pid), 'ready\n')
        self.engine.stop(pid)
        self.engine.delete_pad(pid)
        self.assertFalse(any(cmd[0] == 'rm' for cmd in self.commands))

    def test_stopped_container_ignores_last_health_result(self):
        self.running = False
        self.health = 'unhealthy'
        state = self.engine.docker_state({'container': 'test-api'})
        self.assertEqual(state['status'], 'stopped')
        self.assertFalse(state['active'])

    def test_duplicate_alias_and_busy_edit_guard(self):
        pid = self.register()
        with self.assertRaises(ValueError):
            self.engine.save_pad(PadInput(name='중복', slot=1, components=[{'name': '웹', 'kind': 'docker', 'container': 'alias'}]))
        self.engine.docker_busy.add(pid)
        with self.assertRaises(ValueError):
            self.engine.delete_pad(pid)
        self.assertEqual(len(self.engine.config['services']), 1)

    def test_discovery_and_unavailable(self):
        state = self.engine.docker_state({'container': 'test-api'})
        self.assertEqual(state['container_name'], 'test-api')
        self.assertEqual(state['container_ports'], ['47000', '6379'])
        self.assertEqual(self.engine.docker_containers()[0]['name'], 'test-api')
        with patch('docker_services.docker_cli', side_effect=ValueError('offline')):
            self.assertEqual(self.engine.docker_state({'container': 'test-api'})['status'], 'unreachable')

    def test_cli_uses_argument_array_and_blocks_stdin(self):
        with patch('docker_services.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            self.assertEqual(docker_cli('start', 'test-api'), 'ok')
            self.assertEqual(run.call_args.args[0], ['docker', 'container', 'start', 'test-api'])
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertNotIn('shell', run.call_args.kwargs)
        for target in ('--help', 'x & calc', 'x\nname'):
            with self.assertRaises(ValueError):
                DockerServiceInput(name='웹', container=target, slot=0)

    def test_batch_docker_states_single_call_partial_missing_and_daemon_down(self):
        ids = {'c1': '1' * 64, 'c2': '2' * 64, 'c3': '3' * 64}
        services = [
            {'id': 's1', 'kind': 'docker', 'container': ids['c1']},
            {'id': 's2', 'kind': 'docker', 'container': ids['c2']},
            {'id': 's3', 'kind': 'docker', 'container': ids['c3']},
        ]
        row1 = json.dumps({'id': ids['c1'], 'state': {'Running': True, 'ExitCode': 0, 'StartedAt': '2026-10-12T00:00:00Z'}, 'name': '/pg', 'ports': {'5432/tcp': None}})
        row2 = json.dumps({'id': ids['c2'], 'state': {'Running': False, 'ExitCode': 0, 'StartedAt': '2026-10-12T00:00:00Z'}, 'name': '/trivy', 'ports': {}})
        row3 = json.dumps({'id': ids['c3'], 'state': {'Running': True, 'ExitCode': 0, 'Health': {'Status': 'unhealthy'}, 'StartedAt': '2026-10-12T00:00:00Z'}, 'name': '/db', 'ports': {}})

        calls = []
        def all_ok(*args):
            calls.append(args)
            return '\n'.join([row1, row2, row3]) + '\n'

        with patch('docker_services.docker_cli', side_effect=all_ok):
            states = self.engine.docker_states(services)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'inspect')
        self.assertEqual(list(calls[0][3:]), [ids['c1'], ids['c2'], ids['c3']])
        self.assertEqual(states['s1']['status'], 'running')
        self.assertEqual(states['s2']['status'], 'stopped')
        self.assertEqual(states['s3']['status'], 'unhealthy')

        calls.clear()
        def partial_missing(*args):
            calls.append(args)
            raise DockerCliError('Docker 데몬 연결과 컨테이너 상태를 확인해 주세요.', stdout=row1 + '\n' + row3 + '\n', stderr='Error: No such container: ' + ids['c2'])

        with patch('docker_services.docker_cli', side_effect=partial_missing):
            states = self.engine.docker_states(services)
        self.assertEqual(len(calls), 1)
        self.assertEqual(states['s1']['status'], 'running')
        self.assertEqual(states['s2']['status'], 'unreachable')
        self.assertEqual(states['s3']['status'], 'unhealthy')

        calls.clear()
        def daemon_down(*args):
            calls.append(args)
            raise DockerCliError('Docker 데몬 연결과 컨테이너 상태를 확인해 주세요.', stdout='', stderr='error during connect')

        with patch('docker_services.docker_cli', side_effect=daemon_down):
            states = self.engine.docker_states(services)
        self.assertEqual(len(calls), 1)
        self.assertEqual([states[k]['status'] for k in ('s1', 's2', 's3')], ['unreachable', 'unreachable', 'unreachable'])


class ComposeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.project_dir = Path(self.directory.name) / 'halla'
        self.project_dir.mkdir()
        self.compose_file = self.project_dir / 'docker-compose.yml'
        self.compose_file.write_text('services:\n  postgres:\n    image: postgres:16\n  redis:\n    image: redis:8\n', 'utf-8')
        self.engine = Engine(self.directory.name)
        self.states = [
            {'ID': 'c1', 'Name': 'halla-postgres', 'Service': 'postgres', 'Project': 'halla', 'State': 'exited', 'Health': '', 'ExitCode': 0, 'Status': 'Exited (0) 2 minutes ago', 'Publishers': []},
            {'ID': 'c2', 'Name': 'halla-redis', 'Service': 'redis', 'Project': 'halla', 'State': 'exited', 'Health': '', 'ExitCode': 0, 'Status': 'Exited (0) 2 minutes ago', 'Publishers': []},
        ]
        self.commands = []
        self.log_output = (
            'halla-postgres  | 2026-12-04T02:26:28.000000000Z ready to accept connections\n'
            'halla-redis  | 2026-12-04T02:26:29.500000000Z Ready to accept connections tcp\n'
        )
        self.mock = patch('docker_services.compose_cli', side_effect=self.cli)
        self.mock.start()
        self.addCleanup(self.mock.stop)

    def cli(self, *args, cwd=None, timeout=25, include_stderr=False):
        self.commands.append((args, cwd))
        if args[0] == 'ls':
            return json.dumps([{'Name': 'halla', 'Status': 'running(2)', 'ConfigFiles': str(self.compose_file)}])
        if 'ps' in args:
            return '\n'.join(json.dumps(row) for row in self.states)
        if 'up' in args:
            for row in self.states:
                row['State'] = 'running'
                row['Health'] = 'healthy' if row['Service'] == 'postgres' else ''
                row['Status'] = 'Up 5 seconds (healthy)' if row['Service'] == 'postgres' else 'Up 5 seconds'
                row['Publishers'] = [{'PublishedPort': 5432 if row['Service'] == 'postgres' else 6379, 'Protocol': 'tcp'}]
            return ''
        if 'stop' in args:
            for row in self.states:
                row['State'] = 'exited'
                row['Health'] = ''
                row['Status'] = 'Exited (0) 1 second ago'
                row['Publishers'] = []
            return ''
        if 'logs' in args:
            return self.log_output
        return ''

    def register(self, name='Halla Compose', slot=0):
        return self.engine.save_pad(PadInput(
            name=name,
            slot=slot,
            components=[{'name': name, 'kind': 'compose', 'compose_file': str(self.compose_file)}],
        ))

    def test_register_start_status_logs_stop_and_delete(self):
        pid = self.register()
        self.assertEqual(self.engine.service(pid)['compose_file'], str(self.compose_file.resolve()))
        self.assertEqual(self.engine.pad_folder(pid), str(self.project_dir.resolve()))

        self.engine.start(pid)
        self.assertTrue(self.engine.active(pid))
        snap = self.engine.snapshot()[0]
        self.assertEqual(snap['status'], 'running')
        self.assertEqual(snap['compose_project'], 'halla')
        self.assertEqual(snap['compose_running'], 2)
        self.assertEqual(snap['compose_total'], 2)
        self.assertEqual(snap['container_ports'], ['5432', '6379'])
        self.assertGreaterEqual(snap['uptime'], 5)

        # Partial state when one container stops cleanly
        self.states[1]['State'] = 'exited'
        self.assertEqual(self.engine.status_of(pid), 'partial')

        # Unhealthy state when healthcheck fails
        self.states[1]['State'] = 'running'
        self.states[0]['Health'] = 'unhealthy'
        self.assertEqual(self.engine.status_of(pid), 'unhealthy')

        # Cannot delete while running
        with self.assertRaises(ValueError):
            self.engine.delete_pad(pid)

        # Initial and incremental logs
        first = self.engine.logs_offset(pid)
        self.assertTrue(first['reset'])
        self.assertIn('halla-postgres  | ready to accept connections', first['text'])
        self.assertIn('halla-redis  | Ready to accept connections tcp', first['text'])
        self.assertEqual(first['offset'], '2026-12-04T02:26:29.500000000Z')

        self.log_output = (
            'halla-redis  | 2026-12-04T02:26:29.500000000Z Ready to accept connections tcp\n'
            'halla-redis  | 2026-12-04T02:26:31.000000000Z new log line\n'
        )
        second = self.engine.logs_offset(pid, file=first['file'], offset=first['offset'])
        self.assertFalse(second['reset'])
        self.assertEqual(second['text'], 'halla-redis  | new log line\n')
        self.assertEqual(second['offset'], '2026-12-04T02:26:31.000000000Z')

        self.engine.stop(pid)
        self.assertFalse(self.engine.active(pid))
        self.engine.delete_pad(pid)
        self.assertFalse(any('down' in cmd[0] for cmd in self.commands))

    def test_group_wait_ready_waits_for_compose_health(self):
        app_started = []
        gid = self.engine.save_pad(PadInput(
            name='Halla Dev',
            slot=0,
            wait_ready=True,
            components=[
                {'name': 'Halla Compose', 'kind': 'compose', 'compose_file': str(self.compose_file)},
                {'name': 'Halla API', 'kind': 'local', 'command': 'echo api', 'cwd': str(self.project_dir)},
            ],
        ))
        comp_id, api_id = self.engine.group(gid)['member_ids']
        ps_calls = {'n': 0}
        orig_cli = self.cli

        def staged_cli(*args, cwd=None, timeout=25, include_stderr=False):
            if 'up' in args:
                self.states[0]['State'] = 'running'
                self.states[0]['Health'] = 'starting'
                self.states[1]['State'] = 'running'
                return ''
            if 'ps' in args and self.states[0]['State'] == 'running':
                ps_calls['n'] += 1
                if ps_calls['n'] >= 2:
                    self.states[0]['Health'] = 'healthy'
            return orig_cli(*args, cwd=cwd, timeout=timeout, include_stderr=include_stderr)

        orig_start = self.engine.start
        orig_owned = self.engine.owned

        def fake_start(sid, takeover=False, auto=False):
            if sid == api_id:
                app_started.append(self.engine.samples[comp_id]['status'])
                self.engine.samples[api_id] = {'status': 'running'}
                return
            return orig_start(sid, takeover=takeover, auto=auto)

        with patch('docker_services.compose_cli', side_effect=staged_cli), \
                patch.object(self.engine, 'start', side_effect=fake_start), \
                patch.object(self.engine, 'owned', side_effect=lambda s: object() if s['id'] == api_id and app_started else orig_owned(s)), \
                patch('groups.time.monotonic', side_effect=[0, 1, 2, 3, 4, 5, 6]):
            self.engine.group_action(gid, 'start')

        self.assertEqual(app_started, ['running'])

    def test_duplicate_validation_discovery_and_cli_safety(self):
        self.register()
        with self.assertRaises(ValueError):
            self.register(name='중복', slot=1)

        projects = self.engine.compose_projects()
        self.assertEqual(projects[0]['name'], 'halla')
        self.assertEqual(projects[0]['compose_file'], str(self.compose_file.resolve()))

        # Missing file or wrong extension rejected
        bad_txt = self.project_dir / 'notes.txt'
        bad_txt.write_text('x', 'utf-8')
        for bad in ('docker-compose.yml', str(self.project_dir / 'missing.yml'), str(bad_txt)):
            with self.assertRaises(ValueError):
                ComposeServiceInput(name='Bad', compose_file=bad, slot=2)

        with patch('docker_services.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'ok', '')) as run:
            self.assertEqual(compose_cli('-f', str(self.compose_file), 'up', '-d', cwd=str(self.project_dir)), 'ok')
            self.assertEqual(run.call_args.args[0], ['docker', 'compose', '-f', str(self.compose_file), 'up', '-d'])
            self.assertEqual(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertNotIn('shell', run.call_args.kwargs)


if __name__ == '__main__':
    unittest.main()
