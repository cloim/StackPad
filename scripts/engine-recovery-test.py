"""End a real engine without warning and check that the desktop app's watcher brings it back.

Usage: python scripts/engine-recovery-test.py [StackPadEngine.exe]
Without an argument the engine runs from the source tree. Uses its own port and data folder, never the installed engine.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import psutil

ROOT = Path(__file__).resolve().parents[1]
for folder in ('tests', 'scripts', 'backend'):
    sys.path.insert(0, str(ROOT / folder))
import ui_session
from auth_helper import remove_folder, sign_desktop_request
from engine import Engine, ServiceInput

PORT = 48747
BASE = f'http://127.0.0.1:{PORT}'
packaged = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None


def wait_for(check, message, timeout=60):
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = check()
        except httpx.TransportError:
            result = None
        if result:
            return result
        assert time.monotonic() < deadline, message
        time.sleep(0.2)


def engine_processes():
    found = []
    for process in psutil.process_iter(['cmdline']):
        line = process.info['cmdline'] or []
        if str(home) in line and '--data-dir' in line and 'cargo' not in line[0]:
            found.append(process)
    return found


temporary = tempfile.TemporaryDirectory(prefix='stackpad-recovery-', dir=Path.home())
home = Path(temporary.name)
engine = Engine(home)
kept, stopped = [engine.add(ServiceInput(name=name, command='ping.exe 127.0.0.1 -n 999', cwd=str(home), slot=slot, autostart=True))
                 for slot, name in enumerate(('Kept', 'Stopped'))]
engine.closed.set()
session = ui_session.seed(home)
client = httpx.Client(base_url=BASE, headers={'Origin': BASE, 'X-StackPad-Session': session}, timeout=20,
                      event_hooks={'request': [sign_desktop_request]})
environment = {**os.environ, 'STACKPAD_TEST_HOME': str(home), 'STACKPAD_TEST_PORT': str(PORT),
               'STACKPAD_TEST_ENGINE': str(packaged or sys.executable),
               'STACKPAD_TEST_SCRIPT': '' if packaged else f'"{ROOT / "backend/main.py"}"'}
subprocess.run(['cargo', 'test', '--no-run', '--bin', 'stackpad', '--manifest-path', 'src-tauri/Cargo.toml'],
               cwd=ROOT, stdin=subprocess.DEVNULL, check=True, capture_output=True)
watcher = subprocess.Popen(['cargo', 'test', '--bin', 'stackpad', '--manifest-path', 'src-tauri/Cargo.toml', '--', '--ignored', '--exact',
                            'engine_process::tests::watches_a_real_engine'], cwd=ROOT, env=environment, stdin=subprocess.DEVNULL)


def pads():
    return {s['id']: s for s in client.get('/api/services').json()['services']}


def events():
    file = home / 'events'
    return file.read_text('utf-8').split() if file.exists() else []


try:
    wait_for((home / 'watching').exists, 'The watcher did not start the engine')
    wait_for(lambda: all(s['status'] == 'running' for s in pads().values()), 'Automatic pads did not start')
    assert client.post(f'/api/services/{stopped}/stop').status_code == 200
    service_pid = pads()[kept]['pid']
    time.sleep(6)  # Past the time in which the watcher would start automatic pads again.
    for process in engine_processes():
        process.kill()
    began = time.monotonic()
    wait_for(lambda: events() == ['restarted'], 'The engine was not started again')
    took = time.monotonic() - began
    time.sleep(3)
    after = pads()
    assert (after[kept]['status'], after[kept]['pid']) == ('running', service_pid), after[kept]
    assert after[stopped]['status'] == 'stopped', after[stopped]
    # Asked to end, it stays ended.
    token = (home / 'control-token').read_text('utf-8')
    assert client.post('/api/engine/shutdown', json={'stop_services': True}, headers={'X-StackPad-Control': token}).status_code == 200
    wait_for(lambda: not engine_processes(), 'The engine did not end', 15)
    time.sleep(5)
    assert not engine_processes() and events() == ['restarted'], events()
    assert not psutil.pid_exists(service_pid)
    (home / 'done').write_text('', 'utf-8')
    assert watcher.wait(timeout=20) == 0
    print(f'RECOVERY PASS: back after {took:.1f}s with its running pad, a stopped pad stayed stopped, a requested end stayed ended', flush=True)
finally:
    (home / 'done').write_text('', 'utf-8')
    try:
        watcher.wait(timeout=30)
    except subprocess.TimeoutExpired:
        watcher.kill()
    for process in engine_processes():
        process.kill()
    client.close()
    for service in json.loads((home / 'config.json').read_text('utf-8'))['services']:
        owned = engine.owned(service)
        if owned:
            engine.end_process_tree(owned)
    remove_folder(temporary)
