"""Settings survive interrupted writes and damage, and deleted pads leave nothing behind once their logs expire."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import atomic_file
from engine import Engine, ServiceInput
from groups import PadInput
from session_store import SessionStore


class StateFileCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)

    def engine(self):
        engine = Engine(self.root)
        self.addCleanup(engine.closed.set)
        return engine


class AtomicWriteTests(StateFileCase):
    def test_busy_file_is_retried(self):
        target = self.root / 'config.json'
        target.write_text('old', 'utf-8')
        real, calls = os.replace, []

        def replace(source, destination):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError('in use')
            real(source, destination)

        with patch('atomic_file.os.replace', side_effect=replace):
            atomic_file.write_text(target, '새 값')
        self.assertEqual(target.read_text('utf-8'), '새 값')
        self.assertEqual(len(calls), 3)

    def test_old_content_stays_when_the_file_never_becomes_free(self):
        target = self.root / 'config.json'
        target.write_text('old', 'utf-8')
        with patch('atomic_file.os.replace', side_effect=PermissionError('in use')), patch('atomic_file.time.sleep'):
            with self.assertRaises(PermissionError):
                atomic_file.write_text(target, 'new')
        self.assertEqual(target.read_text('utf-8'), 'old')


class SettingsRecoveryTests(StateFileCase):
    def test_damaged_settings_are_restored_from_the_backup(self):
        first = self.engine()
        sid = first.add(ServiceInput(name='Kept', command='echo hi', cwd=str(self.root), slot=0))
        first.backup_config()
        for damage in ('', '{"services": [', '\x00' * 64, '[]'):
            with self.subTest(damage=damage[:12]):
                (self.root / 'config.json').write_text(damage, 'utf-8')
                with self.assertLogs(level='ERROR'):
                    restored = self.engine()
                self.assertEqual(restored.service(sid)['name'], 'Kept')
                self.assertEqual(json.loads((self.root / 'config.json').read_text('utf-8'))['services'][0]['id'], sid)
                self.assertEqual([alert['kind'] for alert in restored.alerts], ['config_restored'])
        self.assertTrue(list(self.root.glob('config.damaged-*.json')))

    def test_damaged_settings_without_a_backup_are_never_replaced(self):
        (self.root / 'config.json').write_text('{"services": [', 'utf-8')
        with self.assertRaises(ValueError):
            Engine(self.root)
        self.assertEqual((self.root / 'config.json').read_text('utf-8'), '{"services": [')

    def test_unknown_logout_does_not_write(self):
        store = SessionStore(self.root)
        store.create('known', 'owner@example.com')
        with patch.object(store, 'save') as save:
            store.pop('unknown')
            store.pop(None)
            save.assert_not_called()
            store.pop('known')
            save.assert_called_once()


class ServiceFolderTests(StateFileCase):
    def pad(self, engine, names=('A',)):
        return engine.save_pad(PadInput(name='Pad', slot=0, components=[{'name': name, 'command': f'echo {name} secret', 'cwd': str(self.root)} for name in names]))

    def launch(self, engine, sid):
        engine.write_launch_files(engine.service(sid))
        return self.root / 'services' / sid

    def test_deleted_pad_drops_its_command_and_keeps_its_log(self):
        engine = self.engine()
        sid = self.pad(engine)
        folder = self.launch(engine, sid)
        engine.history[sid] = [(1.0, 1.0)]
        engine.restarts[sid] = {'attempts': [], 'next_at': 1}
        engine._last_unhealthy.add(sid)
        engine.delete_pad(sid)
        self.assertEqual([item.name for item in folder.iterdir()], ['logs'])
        self.assertTrue(list((folder / 'logs').iterdir()))
        self.assertNotIn(sid, engine.history)
        # A leftover restart entry would keep the monitor on its fast interval for good.
        self.assertNotIn(sid, engine.restarts)
        self.assertNotIn(sid, engine._last_unhealthy)

    def test_component_removed_from_a_pad_is_forgotten(self):
        engine = self.engine()
        group = self.pad(engine, ('A', 'B'))
        kept, removed = engine.group(group)['member_ids']
        folder = self.launch(engine, removed)
        engine.history[removed] = [(1.0, 1.0)]
        engine.save_pad(PadInput(name='Pad', slot=0, components=[{'id': kept, 'name': 'A', 'command': 'echo A', 'cwd': str(self.root)}]), group)
        self.assertNotIn(removed, engine.history)
        self.assertFalse((folder / 'run.txt').exists())

    def test_folder_of_a_deleted_pad_goes_with_its_last_log(self):
        engine = self.engine()
        live = self.pad(engine)
        self.launch(engine, live)
        services = self.root / 'services'
        old = services / ('a' * 32)
        recent = services / ('b' * 32)
        other = services / ('c' * 32)
        for folder in (old, recent, other):
            (folder / 'logs').mkdir(parents=True)
            (folder / 'run.txt').write_text('echo', 'utf-8')
        (old / 'logs' / '2020-01-01.log').write_text('x', 'utf-8')
        (recent / 'logs' / f"{time.strftime('%Y-%m-%d')}.log").write_text('x', 'utf-8')
        (other / 'note.txt').write_text('user file', 'utf-8')
        engine.config['log_retention_days'] = 0
        engine.purge_expired_logs()
        self.assertTrue(old.exists(), 'Keeping logs forever keeps the folders too')
        engine.config['log_retention_days'] = 14
        engine.purge_expired_logs()
        self.assertFalse(old.exists())
        self.assertTrue((recent / 'logs').exists())
        self.assertTrue((other / 'note.txt').exists())
        self.assertTrue((services / live / 'run.txt').exists())

    def test_old_engine_logs_expire_by_name_or_age(self):
        engine = self.engine()
        dated, legacy, fresh = (engine.logs / name for name in ('engine-2020-01-01.log', 'engine-legacy.log', 'engine-other.log'))
        for log in (dated, legacy, fresh):
            log.write_text('x', 'utf-8')
        long_ago = time.time() - 60 * 86400
        os.utime(legacy, (long_ago, long_ago))
        engine.purge_expired_logs()
        self.assertEqual([log.exists() for log in (dated, legacy, fresh)], [False, False, True])

    def test_daily_log_wins_over_migrated_logs(self):
        engine = self.engine()
        sid = self.pad(engine)
        logs = engine.service_logs_dir(sid)
        for name in ('legacy.log', 'legacy.previous.log', '2026-01-02.log', '2026-01-01.log'):
            (logs / name).write_text(name, 'utf-8')
        self.assertEqual(engine.latest_service_log(sid).name, '2026-01-02.log')


if __name__ == '__main__':
    unittest.main()
