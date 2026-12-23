"""Logs of long-running pads are split while the service keeps writing, without losing a line."""
import ctypes
import os
import sys
import tempfile
import threading
import time
import unittest
from ctypes import wintypes
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / 'backend'))
from auth_helper import remove_folder
import service_logs
from engine import Engine, ServiceInput
from session_store import SessionStore
from storage_location import StorageLocation

WRITER = '''import sys, time
number = 0
while True:
    for _ in range(int(sys.argv[1])):
        print('line', number, 'x' * 60)
        number += 1
    sys.stdout.flush()
    time.sleep(0.05)
'''


def on_disk(path):
    size = ctypes.windll.kernel32.GetCompressedFileSizeW
    size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    return size(str(path), ctypes.byref(wintypes.DWORD()))


def numbers(text):
    return [int(line.split()[1]) for line in text.splitlines() if line.startswith('line ')]


class SplitCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='stackpad-logs-', dir=Path.home())
        self.addCleanup(remove_folder, folder)
        self.home = folder.name
        self.data = Path(self.home) / 'data'
        self.script = Path(self.home) / 'writer.py'
        self.script.write_text(WRITER, 'utf-8')
        self.engine = Engine(self.data)
        self.addCleanup(self.engine.closed.set)
        patcher = patch.object(service_logs, 'SPLIT_SIZE', 200_000)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, lines=100):
        sid = self.engine.add(ServiceInput(name='Writer', command=f'"{sys.executable}" "{self.script}" {lines}', cwd=self.home, slot=0))
        self.addCleanup(self.stop, sid)
        self.engine.start(sid)
        return sid

    def stop(self, sid):
        if self.engine.owned(self.engine.service(sid)):
            self.engine.stop(sid)

    def folder(self, sid):
        return self.engine.data_dir / 'services' / sid / 'logs'

    def files(self, sid):
        return sorted(self.folder(sid).glob('*.log'), key=service_logs.log_order)

    def wait_for(self, check, timeout=20):
        deadline = time.monotonic() + timeout
        while not check():
            self.assertLess(time.monotonic(), deadline, 'Timed out')
            time.sleep(0.05)

    def whole_log(self, sid):
        """Every line in order: the numbered files, then the log itself."""
        parts = [p for p in self.files(sid) if service_logs.is_numbered(p)]
        rest = [p for p in self.files(sid) if not service_logs.is_numbered(p)]
        return ''.join(p.read_bytes().lstrip(b'\0').decode('utf-8') for p in parts + rest)

    def assert_complete(self, sid):
        found = numbers(self.whole_log(sid))
        self.assertGreater(len(found), 1000)
        self.assertEqual(found, list(range(len(found))))


class RunningLogTests(SplitCase):
    def test_a_growing_log_is_split_without_losing_lines_or_the_viewer(self):
        sid = self.start()
        live = self.engine.latest_service_log(sid)
        self.wait_for(lambda: live.stat().st_size > 50_000)
        seen = self.engine.logs_offset(sid)
        shown = seen['text']
        for _ in range(4):
            target = service_logs.data_start(live) + 300_000
            self.wait_for(lambda: live.stat().st_size > target)
            self.engine.split_service_logs()
            while True:
                step = self.engine.logs_offset(sid, seen['file'], seen['offset'])
                shown = step['text'] if step['reset'] else shown + step['text']
                seen = step
                if len(step['text']) < 1000 or not step['text']:
                    break
        self.assertEqual(self.engine.unsplit_logs, set())
        parts = [p for p in self.files(sid) if service_logs.is_numbered(p)]
        self.assertGreaterEqual(len(parts), 4)
        self.assertTrue(all(p.stat().st_size <= 200_000 and p.read_bytes().endswith(b'\n') for p in parts))
        self.assertLess(on_disk(live), live.stat().st_size - 400_000)
        first = numbers(shown)
        self.assertEqual(first, list(range(first[0], first[0] + len(first))))
        # A viewer opened right after a split still gets a full page of earlier lines.
        page = numbers(self.engine.logs_offset(sid)['text'])
        self.assertGreater(len(page), 500)
        self.assertEqual(page, list(range(page[0], page[0] + len(page))))
        # One that fell behind a split starts over with the newest lines instead of reading the hole.
        late = self.engine.logs_offset(sid, live.name, 10)
        self.assertTrue(late['reset'])
        self.assertNotIn('\0', late['text'])
        self.engine.stop(sid)
        self.assert_complete(sid)

    def test_reading_while_the_log_is_split_shows_every_line_once(self):
        sid = self.start(300)
        live = self.engine.latest_service_log(sid)
        self.wait_for(lambda: live.stat().st_size > 50_000)
        finish = time.monotonic() + 5

        def split():
            while time.monotonic() < finish:
                self.engine.split_service_logs()

        splitter = threading.Thread(target=split)
        splitter.start()
        seen = self.engine.logs_offset(sid)
        shown = seen['text']
        while time.monotonic() < finish:
            seen = self.engine.logs_offset(sid, seen['file'], seen['offset'])
            self.assertNotIn('\0', seen['text'])
            shown = seen['text'] if seen['reset'] else shown + seen['text']
        splitter.join()
        self.assertGreater(len(self.files(sid)), 3)
        found = numbers(shown[:shown.rindex('\n')])
        self.assertGreater(len(found), 500)
        self.assertEqual(found, list(range(found[0], found[0] + len(found))))

    def test_a_new_day_moves_the_earlier_lines_once(self):
        sid = self.start(20)
        live = self.engine.latest_service_log(sid)
        self.wait_for(lambda: live.stat().st_size > 20_000)
        self.engine.split_service_logs()
        self.assertEqual(self.files(sid), [live])
        tomorrow = datetime.now() + timedelta(days=1)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return tomorrow

        with patch.object(service_logs, 'datetime', Clock):
            self.engine.split_service_logs()
            self.assertEqual([p.name for p in self.files(sid) if p != live], [f'{live.stem}.1.log'])
            time.sleep(0.3)
            self.engine.split_service_logs()
            self.assertEqual(len(self.files(sid)), 2, 'The day is split once, not at every pass')
        self.assertEqual(self.engine.unsplit_logs, set())

    def test_an_engine_restart_continues_with_the_same_service(self):
        sid = self.start()
        live = self.engine.latest_service_log(sid)
        self.wait_for(lambda: live.stat().st_size > 300_000)
        self.engine.split_service_logs()
        again = Engine(self.data)
        self.addCleanup(again.closed.set)
        before = len(self.files(sid))
        again.split_service_logs()
        self.assertLessEqual(len(self.files(sid)), before + 1)
        self.wait_for(lambda: live.stat().st_size > service_logs.data_start(live) + 300_000)
        again.split_service_logs()
        self.assertGreater(len(self.files(sid)), before)
        self.engine.stop(sid)
        self.assert_complete(sid)

    def test_a_failed_split_keeps_the_log_whole(self):
        sid = self.start()
        live = self.engine.latest_service_log(sid)
        self.wait_for(lambda: live.stat().st_size > 300_000)
        with patch.object(service_logs, 'process_file', side_effect=OSError('denied')), self.assertLogs(level='WARNING'):
            self.engine.split_service_logs()
            self.engine.split_service_logs()  # Not tried again for this run, so it is reported once.
        self.assertEqual(self.files(sid), [live])
        self.assertEqual(service_logs.data_start(live), 0)
        self.engine.stop(sid)
        self.assert_complete(sid)

    def test_the_log_follows_a_moved_data_folder(self):
        sid = self.start()
        old = self.engine.latest_service_log(sid)
        self.wait_for(lambda: old.stat().st_size > 500_000)
        self.engine.split_service_logs()
        target = Path(self.home) / 'moved'
        target.mkdir()
        StorageLocation(self.engine, SessionStore(self.data), Path(self.home) / 'storage-location.json').change(str(target))
        moved = self.engine.latest_service_log(sid)
        self.assertTrue(moved.is_relative_to(target))
        self.assertEqual(service_logs.data_start(moved), service_logs.data_start(old))
        self.assertLess(on_disk(moved), moved.stat().st_size - 100_000)
        self.wait_for(lambda: old.stat().st_size > service_logs.data_start(moved) + 300_000)
        self.engine.split_service_logs()
        self.assertEqual(self.engine.unsplit_logs, set())
        self.assertEqual(service_logs.data_start(old), service_logs.data_start(moved))
        self.engine.stop(sid)
        self.assert_complete(sid)


class EndedLogTests(SplitCase):
    def test_the_rest_of_a_split_log_is_moved_after_the_service_ends(self):
        sid = self.start()
        live = self.engine.latest_service_log(sid)
        self.wait_for(lambda: live.stat().st_size > 300_000)
        self.engine.split_service_logs()
        self.engine.stop(sid)
        shown = self.engine.logs_offset(sid)['text']
        self.engine.split_service_logs()
        self.assertFalse(live.exists())
        self.assertTrue(all(service_logs.is_numbered(p) for p in self.files(sid)))
        self.assertEqual(numbers(self.engine.logs_offset(sid)['text']), numbers(shown))
        self.assert_complete(sid)
        self.engine.start(sid)
        self.assertEqual(self.engine.latest_service_log(sid).name, live.name)

    def test_a_short_log_stays_as_it_is(self):
        sid = self.start(1)
        self.wait_for(lambda: self.engine.latest_service_log(sid).stat().st_size > 500)
        self.engine.split_service_logs()
        self.engine.stop(sid)
        self.engine.split_service_logs()
        self.assertEqual([p.name for p in self.files(sid)], [time.strftime('%Y-%m-%d.log')])


class RetentionTests(SplitCase):
    def add(self):
        return self.engine.add(ServiceInput(name='Pad', command='echo hi', cwd=self.home, slot=0))

    def test_old_parts_expire_and_the_log_in_use_stays(self):
        sid = self.add()
        logs = self.engine.service_logs_dir(sid)
        recent = datetime.now().strftime('%Y-%m-%d')
        for name in ('2020-01-01.log', '2020-01-02.1.log', '2020-01-02.log', f'{recent}.1.log'):
            (logs / name).write_text('x\n', 'utf-8')
        self.engine.service(sid)['runtime'] = {'pid': os.getpid(), 'created': 0, 'log_source': str(logs / '2020-01-01.log')}
        self.assertEqual(self.engine.latest_service_log(sid).name, '2020-01-01.log')
        self.engine.purge_expired_logs()
        self.assertEqual(sorted(p.name for p in logs.iterdir()), ['2020-01-01.log', f'{recent}.1.log'])

    def test_the_newest_file_of_a_stopped_pad(self):
        sid = self.add()
        logs = self.engine.service_logs_dir(sid)
        for name in ('legacy.log', '2026-01-01.log', '2026-01-02.2.log', '2026-01-02.10.log'):
            (logs / name).write_text(name + '\n', 'utf-8', newline='\n')
        self.assertEqual(self.engine.latest_service_log(sid).name, '2026-01-02.10.log')
        self.assertEqual(self.engine.logs_offset(sid)['text'], '2026-01-02.2.log\n2026-01-02.10.log\n')
        (logs / '2026-01-02.log').write_text('later\n', 'utf-8')
        self.assertEqual(self.engine.latest_service_log(sid).name, '2026-01-02.log')


if __name__ == '__main__':
    unittest.main()
