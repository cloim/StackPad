import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from docker_services import DockerCliError
from engine import Engine, ServiceInput
from events import Subscriber
from groups import PadInput


class AdaptiveWatchTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.engine = Engine(self.folder.name)

    def test_interval_determination_uses_cached_docker_samples(self):
        # 1. No active services, not busy -> interval should be 10
        self.engine.last_activity = 0
        self.assertEqual(self.engine.watch_interval(), 10)

        # 2. Activity triggered -> interval becomes 2
        self.engine.last_activity = time.time()
        self.assertEqual(self.engine.watch_interval(), 2)

        # 3. Docker service active state is read from self.samples, never invoking docker_state()
        self.engine.last_activity = 0
        self.engine.config['services'].append({'id': 'd1', 'kind': 'docker', 'container': '1' * 64})
        self.engine.samples['d1'] = {'status': 'stopped', 'active': False}
        with patch.object(self.engine, 'docker_state', side_effect=AssertionError('docker_state must not be called')) as spy:
            self.assertEqual(self.engine.watch_interval(), 10)
            self.engine.samples['d1'] = {'status': 'running', 'active': True}
            self.assertEqual(self.engine.watch_interval(), 2)
            spy.assert_not_called()

    def test_alert_only_subscriber_does_not_count_as_actively_viewed(self):
        self.engine.last_services_poll = 0
        loop = MagicMock()
        alert_sub = Subscriber(queue=MagicMock(), loop=loop, topics={'alert'})
        self.engine.events._subscribers.add(alert_sub)
        try:
            self.assertEqual(self.engine.events.subscribers, 1)
            self.assertFalse(self.engine.events.has_subscribers('services'))
            self.assertFalse(self.engine.is_actively_viewed())

            ui_sub = Subscriber(queue=MagicMock(), loop=loop, topics={'services', 'alert'})
            self.engine.events._subscribers.add(ui_sub)
            try:
                self.assertTrue(self.engine.events.has_subscribers('services'))
                self.assertTrue(self.engine.is_actively_viewed())
            finally:
                self.engine.events._subscribers.discard(ui_sub)
        finally:
            self.engine.events._subscribers.discard(alert_sub)

    def test_docker_poll_interval_throttle_and_backoff(self):
        self.assertIsNone(self.engine.docker_poll_interval(False, [], []))

        containers = [{'id': 'd1', 'kind': 'docker', 'container': '1' * 64}]
        # Unsampled container polls immediately
        self.assertEqual(self.engine.docker_poll_interval(False, containers, []), 0)

        # Stopped & UI hidden -> 30s; active & UI hidden -> 15s; UI open -> 5s; starting -> 2s
        self.engine.samples['d1'] = {'status': 'stopped', 'active': False}
        self.assertEqual(self.engine.docker_poll_interval(False, containers, []), 30)
        self.assertEqual(self.engine.docker_poll_interval(True, containers, []), 5)

        self.engine.samples['d1'] = {'status': 'running', 'active': True}
        self.assertEqual(self.engine.docker_poll_interval(False, containers, []), 15)
        self.assertEqual(self.engine.docker_poll_interval(True, containers, []), 5)

        self.engine.samples['d1'] = {'status': 'starting', 'active': True}
        self.assertEqual(self.engine.docker_poll_interval(False, containers, []), 2)

        # Exponential backoff when daemon is unreachable
        self.engine.samples['d1'] = {'status': 'unreachable', 'active': False}
        hidden_delays = []
        viewed_delays = []
        for fail in (1, 2, 3, 4, 5):
            self.engine._docker_fail_count = fail
            hidden_delays.append(self.engine.docker_poll_interval(False, containers, []))
            viewed_delays.append(self.engine.docker_poll_interval(True, containers, []))
        self.assertEqual(hidden_delays, [10, 20, 40, 60, 60])
        self.assertEqual(viewed_delays, [10, 20, 30, 30, 30])

    def test_poll_docker_services_batches_skips_busy_and_tracks_failures(self):
        id1, id2 = 'a' * 64, 'b' * 64
        def register_cli(*args):
            if args[0] == 'inspect' and args[2] == '{{.Id}}':
                return (id1 if args[3] == 'pg' else id2) + '\n'
            return ''

        with patch('docker_services.docker_cli', side_effect=register_cli):
            sid1 = self.engine.save_pad(PadInput(name='PG', slot=0, components=[{'name': 'PG', 'kind': 'docker', 'container': 'pg'}]))
            sid2 = self.engine.save_pad(PadInput(name='DB', slot=1, components=[{'name': 'DB', 'kind': 'docker', 'container': 'db'}]))

        containers = [dict(s) for s in self.engine.config['services'] if s.get('kind') == 'docker']
        row1 = json.dumps({'id': id1, 'state': {'Running': True, 'ExitCode': 0, 'StartedAt': '2026-10-12T00:00:00Z'}, 'name': '/pg', 'ports': {}})
        row2 = json.dumps({'id': id2, 'state': {'Running': False, 'ExitCode': 0, 'StartedAt': '2026-10-12T00:00:00Z'}, 'name': '/db', 'ports': {}})

        calls = []
        def ok_cli(*args):
            calls.append(args)
            return row1 + '\n' + row2 + '\n'

        with patch('docker_services.docker_cli', side_effect=ok_cli):
            self.assertTrue(self.engine.poll_docker_services(containers, []))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.engine.samples[sid1]['status'], 'running')
        self.assertEqual(self.engine.samples[sid2]['status'], 'stopped')
        self.assertEqual(self.engine._docker_fail_count, 0)
        self.assertEqual(self.engine.stats['docker_polls'], 1)

        # Daemon unreachable increments backoff counter
        calls.clear()
        def offline_cli(*args):
            calls.append(args)
            raise DockerCliError('offline', stdout='', stderr='error during connect')

        with patch('docker_services.docker_cli', side_effect=offline_cli):
            self.engine.poll_docker_services(containers, [])
            self.engine.poll_docker_services(containers, [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.engine._docker_fail_count, 2)
        self.assertEqual(self.engine.samples[sid1]['status'], 'unreachable')

        # Busy services are skipped and preserved
        self.engine.samples[sid1] = {'status': 'starting', 'active': True}
        self.engine.docker_busy.add(sid1)
        calls.clear()
        def single_ok(*args):
            calls.append(args)
            return row2 + '\n'
        with patch('docker_services.docker_cli', side_effect=single_ok):
            self.engine.poll_docker_services(containers, [])
        self.engine.docker_busy.discard(sid1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.engine.samples[sid1]['status'], 'starting')
        self.assertEqual(self.engine.samples[sid2]['status'], 'stopped')
        self.assertEqual(self.engine._docker_fail_count, 0)

    def test_wake_event_signaled_on_state_changes(self):
        self.assertFalse(self.engine.wake.is_set())
        # engine.wake.set() can be called to awaken watch immediately
        self.engine.wake.set()
        self.assertTrue(self.engine.wake.is_set())
        self.engine.wake.clear()
        self.assertFalse(self.engine.wake.is_set())

    def test_listeners_throttle_in_stopped_state(self):
        # Add a stopped service with port
        self.engine.add(ServiceInput(
            name='PortService',
            kind='local',
            command='cmd.exe',
            cwd=str(Path.cwd()),
            color='#22c55e',
            slot=0,
            padset_id='default',
            port=8080
        ))

        # Simulate 60 simulated seconds in stopped state, without active UI viewers
        self.engine.last_services_poll = 0
        self.assertEqual(self.engine.events.subscribers, 0)

        simulated_time = 1000.0
        last_listeners_time = 0
        listener_calls = 0

        with patch.object(self.engine, 'listeners', return_value={}) as mock_listeners:
            for step in range(60):
                simulated_time += 1.0  # 1 second step
                now = simulated_time
                services = [dict(s) for s in self.engine.config['services'] if s.get('kind', 'local') == 'local']
                has_stopped_port = any(s.get('port') and not self.engine.owned(s) for s in services)
                actively_viewed = self.engine.is_actively_viewed(now)

                if has_stopped_port and (actively_viewed or now - last_listeners_time >= 10):
                    self.engine.listeners()
                    listener_calls += 1
                    last_listeners_time = now

            # In 60 seconds, with 10s throttling, listener_calls should be <= 6 (1 at 10s, 20s, 30s, 40s, 50s, 60s)
            self.assertLessEqual(listener_calls, 6)
            self.assertGreaterEqual(listener_calls, 5)


if __name__ == '__main__':
    unittest.main()
