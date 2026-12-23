"""Starting and stopping a pad must not hold up the rest of the engine, and monitoring must survive failures."""
import contextlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from collections import deque
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from engine import Engine, ServiceInput, WatchState


class OperationCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.engine = Engine(self.folder.name)
        self.addCleanup(self.engine.closed.set)
        self.sid = self.add('Pad', 0)

    def add(self, name, slot, **values):
        return self.engine.add(ServiceInput(name=name, command='echo hi', cwd=self.folder.name, slot=slot, **values))

    def slow_launch(self):
        """Hold the next start inside Windows until released; it then reports this test process as the pad."""
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def launch(command_line, cwd):
            entered.set()
            release.wait(10)
            return psutil.Process().pid

        patcher = patch.object(self.engine, 'launch_detached', side_effect=launch)
        patcher.start()
        self.addCleanup(patcher.stop)
        return entered, release

    def run_thread(self, target, *args):
        errors = deque()

        def body():
            try:
                target(*args)
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=body, daemon=True)
        thread.start()
        return thread, errors


class ConcurrentOperationTests(OperationCase):
    def test_other_requests_answer_while_a_pad_starts(self):
        entered, release = self.slow_launch()
        worker, errors = self.run_thread(self.engine.start, self.sid)
        self.assertTrue(entered.wait(5))
        # A second thread proves the engine lock is free; it would block here while the start held it.
        listed = []
        reader, _ = self.run_thread(lambda: listed.append(self.engine.services_payload()))
        reader.join(2)
        self.assertEqual(len(listed), 1, 'The pad list must answer while a pad is starting')
        self.assertTrue(listed[0]['services'][0]['busy'])
        other = self.add('Other', 1)
        self.assertEqual(self.engine.service(other)['name'], 'Other')
        release.set()
        worker.join(5)
        self.assertFalse(errors)
        self.assertEqual(self.engine.service(self.sid)['runtime']['pid'], psutil.Process().pid)
        self.assertFalse(self.engine.snapshot()[0]['busy'])

    def test_settings_changes_are_refused_during_a_start(self):
        entered, release = self.slow_launch()
        worker, errors = self.run_thread(self.engine.start, self.sid)
        self.assertTrue(entered.wait(5))
        for change in (lambda: self.engine.delete_pad(self.sid), lambda: self.engine.delete(self.sid),
                       lambda: self.engine.add(ServiceInput(name='New', command='echo', cwd=self.folder.name, slot=0), self.sid)):
            with self.assertRaisesRegex(ValueError, '실행이나 종료를 처리하고 있습니다'):
                change()
        release.set()
        worker.join(5)
        self.assertFalse(errors)

    def test_name_changed_during_a_start_is_kept(self):
        entered, release = self.slow_launch()
        worker, errors = self.run_thread(self.engine.start, self.sid)
        self.assertTrue(entered.wait(5))
        self.engine.move_pad(self.sid, 7)
        release.set()
        worker.join(5)
        self.assertFalse(errors)
        self.assertEqual(self.engine.service(self.sid)['slot'], 7)
        self.assertTrue(self.engine.service(self.sid)['runtime'])

    def test_stop_waits_for_the_start_in_progress(self):
        entered, release = self.slow_launch()
        starter, start_errors = self.run_thread(self.engine.start, self.sid)
        self.assertTrue(entered.wait(5))
        with patch.object(self.engine, 'end_process_tree') as end:
            stopper, stop_errors = self.run_thread(self.engine.stop, self.sid)
            time.sleep(0.3)
            end.assert_not_called()
            release.set()
            starter.join(5)
            stopper.join(5)
            end.assert_called_once()
        self.assertFalse(start_errors or stop_errors)
        self.assertIsNone(self.engine.service(self.sid)['runtime'])

    def test_failed_start_releases_the_pad(self):
        with patch.object(self.engine, 'launch_detached', side_effect=RuntimeError('WMI')):
            with self.assertRaises(RuntimeError):
                self.engine.start(self.sid)
        self.assertEqual(self.engine.local_busy, {})
        self.engine.delete_pad(self.sid)

    def test_automatic_restart_gives_way_to_a_stop(self):
        self.engine.restarts.pop(self.sid, None)
        with patch.object(self.engine, 'launch_detached') as launch:
            self.engine.start(self.sid, auto=True)
        launch.assert_not_called()


class EndTreeTests(OperationCase):
    def test_nothing_survives_a_stop_while_the_tree_is_still_growing(self):
        # Each level starts the next one, so a stop at any moment meets processes about to start another.
        mark = f'tree-{uuid.uuid4().hex}'
        code = ("import subprocess, sys, time; level = int(sys.argv[2]); "
                "level and subprocess.Popen([sys.executable, '-c', sys.argv[3], sys.argv[1], str(level - 1), sys.argv[3]]); time.sleep(60)")

        def left():
            found = []
            for process in psutil.process_iter(['name']):
                with contextlib.suppress(psutil.Error):
                    if process.info['name'] == 'python.exe' and mark in process.cmdline():
                        found.append(process)
            return found

        self.addCleanup(lambda: [p.kill() for p in left()])
        for delay in (0, .03, .06, .1, .15, .2, .3, .5):
            parent = subprocess.Popen([sys.executable, '-c', code, mark, '3', code], stdin=subprocess.DEVNULL, creationflags=0x08000000)
            time.sleep(delay)
            self.engine.end_process_tree(psutil.Process(parent.pid))
            parent.wait(10)
            time.sleep(.2)
            self.assertEqual(left(), [], delay)

    def test_a_tree_that_cannot_be_ended_is_not_left_paused(self):
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL, creationflags=0x08000000)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.kill)
        target = psutil.Process(process.pid)
        with patch.object(psutil.Process, 'kill', side_effect=psutil.AccessDenied(process.pid)), \
                patch('engine.psutil.wait_procs', side_effect=lambda members, timeout: ([], members)):
            with self.assertRaises(RuntimeError):
                self.engine.end_process_tree(target)
        self.assertNotEqual(target.status(), psutil.STATUS_STOPPED)

    def test_process_that_cannot_be_ended_is_reported(self):
        process = MagicMock(pid=4_000_000_000)
        process.children.return_value = []
        process.kill.side_effect = psutil.AccessDenied(process.pid)
        process.is_running.return_value = True
        with patch('engine.psutil.wait_procs', return_value=([], [process])):
            with self.assertRaisesRegex(RuntimeError, '프로세스 권한'):
                self.engine.end_process_tree(process)

    def test_reused_parent_ids_are_left_alone(self):
        me = psutil.Process()
        child = subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE, creationflags=0x08000000)
        self.addCleanup(child.communicate)
        # This process is alive, so its id does not belong to an ended one.
        self.assertEqual(self.engine.late_children({me.pid: me.create_time()}), [])


class MonitorTests(OperationCase):
    def own(self, sid):
        process = psutil.Process()
        self.engine.service(sid)['runtime'] = {'pid': process.pid, 'created': process.create_time()}

    def test_process_ended_by_a_stop_is_not_reported_as_a_crash(self):
        self.engine.service(self.sid)['runtime'] = {'pid': 4_000_000_000, 'created': 1.0}
        self.engine.local_busy[self.sid] = -1
        self.engine.watch_tick(WatchState())
        self.assertEqual(len(self.engine.alerts), 0)
        self.engine.local_busy.clear()
        self.engine.watch_tick(WatchState())
        self.assertEqual([alert['kind'] for alert in self.engine.alerts], ['crashed'])

    def test_monitoring_continues_after_a_failed_pass(self):
        passes = []

        def tick(state):
            passes.append(1)
            self.engine.wake.set()
            if len(passes) == 1:
                raise PermissionError('config.json is locked')
            self.engine.closed.set()

        with patch.object(self.engine, 'watch_tick', side_effect=tick), self.assertLogs(level='ERROR'):
            watcher = threading.Thread(target=self.engine.watch, daemon=True)
            watcher.start()
            watcher.join(10)
        self.assertEqual(len(passes), 2)

    def test_hanging_health_check_does_not_delay_other_pads(self):
        other = self.add('Other', 1)
        self.own(self.sid)
        self.own(other)
        release = threading.Event()
        self.addCleanup(release.set)

        def ready(service, opener=None):
            return release.wait(10) if service['id'] == self.sid else True

        state = WatchState()
        self.engine.samples[self.sid] = {'status': 'running', 'message': ''}
        with patch.object(self.engine, 'local_ready', side_effect=ready) as probe:
            began = time.monotonic()
            for _ in range(3):
                self.engine.watch_tick(state)
            self.assertLess(time.monotonic() - began, 8)
            self.assertEqual(self.engine.samples[other]['status'], 'running')
            # An answer still on the way is neither healthy nor a failure, and the same check is not started twice.
            self.assertEqual(self.engine.samples[self.sid]['status'], 'running')
            self.assertEqual(self.engine._unhealthy_counts[self.sid], 0)
            self.assertEqual(sum(call.args[0]['id'] == self.sid for call in probe.call_args_list), 1)

    def test_process_trees_include_descendants_and_skip_reused_ids(self):
        self.own(self.sid)
        me = psutil.Process()
        service = self.engine.service(self.sid)
        older = min(psutil.process_iter(), key=lambda p: p.create_time() if p.pid > 4 else float('inf'))
        parents = {**psutil._ppid_map(), older.pid: me.pid}
        with patch('psutil._ppid_map', return_value=parents):
            tree = {process.pid for process in self.engine.process_trees([service])[self.sid]}
        self.assertIn(me.pid, tree)
        self.assertNotIn(older.pid, tree)
        self.assertEqual(tree - {me.pid}, {p.pid for p in me.children(recursive=True)} & tree)

    def test_external_check_is_reused_until_the_listener_changes(self):
        pad = self.add('Port', 2, port=54321)
        service = self.engine.service(pad)
        pid = psutil.Process().pid
        with patch.object(self.engine, 'external', return_value={'kind': 'conflict', 'pid': pid}) as external:
            for _ in range(3):
                self.assertEqual(self.engine.check_external(service, {54321: {pid}}, set())['kind'], 'conflict')
            self.assertEqual(external.call_count, 1)
            self.engine.check_external(service, {54321: {pid}}, {pid})
            self.assertEqual(external.call_count, 2)
            self.assertIsNone(self.engine.check_external(service, {}, set()))

    def test_payload_is_not_built_without_a_viewer(self):
        with patch.object(self.engine, 'services_payload') as payload:
            self.engine.notify_services()
            payload.assert_not_called()

    def test_docker_lookup_runs_without_the_engine_lock(self):
        self.engine.config['services'].append({'id': 'd1', 'name': 'DB', 'kind': 'docker', 'container': 'db', 'slot': 3, 'padset_id': 'default', 'color': '#22c55e'})
        free = []

        def state(service):
            thread, _ = self.run_thread(lambda: free.append(self.engine.lock.acquire(timeout=1) and (self.engine.lock.release() or True)))
            thread.join(3)
            return {'status': 'running', 'active': True}

        with patch.object(self.engine, 'docker_state', side_effect=state):
            self.assertTrue(self.engine.active('d1'))
            self.assertEqual(self.engine.status_of('d1'), 'running')
            with self.assertRaises(ValueError):
                self.engine.delete_pad('d1')
        self.assertEqual(free, [True, True, True])


if __name__ == '__main__':
    unittest.main()
