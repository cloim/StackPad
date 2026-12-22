import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from engine import Engine, ServiceInput
from scenes import SceneInput


class TestScenes(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp())
        self.engine = Engine(data_dir=self.temp_dir)

    def tearDown(self):
        self.engine.closed.set()
        self.engine.wake.set()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_scene_crud(self):
        # 1. Add scene
        s1 = self.engine.save_scene(None, SceneInput(name='Dev Env', color='#3b82f6', pad_ids=[]))
        self.assertEqual(s1['name'], 'Dev Env')
        self.assertEqual(s1['color'], '#3b82f6')
        scene_id = s1['id']

        # 2. Get scene
        s = self.engine.get_scene(scene_id)
        self.assertEqual(s['id'], scene_id)

        # 3. Update scene
        s2 = self.engine.save_scene(scene_id, SceneInput(name='Production Env', color='#ef4444', pad_ids=['pad-1', 'pad-2']))
        self.assertEqual(s2['name'], 'Production Env')
        self.assertEqual(s2['pad_ids'], ['pad-1', 'pad-2'])

        # 4. List scenes
        scenes = self.engine.get_scenes()
        self.assertEqual(len(scenes), 1)
        self.assertEqual(scenes[0]['name'], 'Production Env')

        # 5. Delete scene
        self.engine.delete_scene(scene_id)
        self.assertEqual(len(self.engine.get_scenes()), 0)
        with self.assertRaises(KeyError):
            self.engine.get_scene(scene_id)

    def test_running_flow_refuses_a_second_run(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        scene = self.engine.save_scene(None, SceneInput(name='Dev', pad_ids=['pad-1']))

        def pad_active(pad_id):
            entered.set()
            release.wait(5)
            return True

        with patch.object(self.engine, 'is_pad_active', side_effect=pad_active), patch.object(self.engine.events, 'publish') as publish:
            self.engine.scene_action(scene['id'], 'start')
            self.assertTrue(entered.wait(5))
            for action in ('start', 'stop'):
                with self.assertRaisesRegex(ValueError, '이 흐름을 처리하고 있습니다'):
                    self.engine.scene_action(scene['id'], action)
            release.set()
            self.engine.scene_threads[scene['id']].join(5)
            self.assertEqual(publish.call_args.args[1]['phase'], 'finished')
            self.assertEqual(self.engine.scene_progress, {})
            self.engine.scene_action(scene['id'], 'start')
            self.engine.scene_threads[scene['id']].join(5)

    def test_clean_scenes_for_pad(self):
        # Create a service pad
        sid = self.engine.add(ServiceInput(
            name='Backend',
            command='python -c "import time; time.sleep(10)"',
            cwd=str(self.temp_dir),
            slot=0
        ))
        # Add scene with this pad
        scene = self.engine.save_scene(None, SceneInput(name='Dev', pad_ids=[sid, 'other-id']))
        self.assertIn(sid, scene['pad_ids'])

        # Delete service pad
        self.engine.delete(sid)
        updated_scene = self.engine.get_scene(scene['id'])
        self.assertNotIn(sid, updated_scene['pad_ids'])
        self.assertIn('other-id', updated_scene['pad_ids'])

    def test_scene_runs_compose_pad(self):
        from groups import PadInput
        compose_file = self.temp_dir / 'docker-compose.yml'
        compose_file.write_text('services:\n  db:\n    image: postgres:16\n', 'utf-8')
        pid = self.engine.save_pad(PadInput(
            name='Halla Compose',
            slot=0,
            components=[{'name': 'Halla Compose', 'kind': 'compose', 'compose_file': str(compose_file)}],
        ))
        scene = self.engine.save_scene(None, SceneInput(name='Infra', pad_ids=[pid]))
        state = {'running': False}
        actions = []

        def fake_cli(*args, cwd=None, timeout=25, include_stderr=False):
            if 'up' in args:
                actions.append('up')
                state['running'] = True
                return ''
            if 'stop' in args:
                actions.append('stop')
                state['running'] = False
                return ''
            if 'ps' in args:
                import json
                return json.dumps({'ID': 'c1', 'Name': 'db', 'Service': 'db', 'Project': 'halla', 'State': 'running' if state['running'] else 'exited', 'Health': '', 'ExitCode': 0, 'Status': 'Up 3 seconds' if state['running'] else 'Exited (0)', 'Publishers': []})
            return ''

        with patch('docker_services.compose_cli', side_effect=fake_cli):
            self.engine._run_scene_action(scene, 'start')
            self.assertTrue(state['running'])
            self.engine._run_scene_action(scene, 'stop')
            self.assertFalse(state['running'])
        self.assertEqual(actions, ['up', 'stop'])


if __name__ == '__main__':
    unittest.main()
