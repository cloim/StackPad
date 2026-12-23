"""Owned-process service supervisor. Windows launches are detached through WMI."""
import base64
import contextlib
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from atomic_file import write_text
from events import EventHub
from windows_tools import POWERSHELL

from i18n import system_text
from typing import Annotated, Literal, Union
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler, Request

import psutil
from pydantic import BaseModel, Discriminator, Field, Tag, field_validator, ConfigDict
from groups import GroupManager, PAD_COLORS, nearest_color
from padsets import Padsets
from docker_services import DockerServices, DockerServiceInput, ComposeServiceInput, docker_cli, container_name
from remote import LOCAL_KEYS, RemoteServices, RemoteSpec
from scenes import SceneManager, SceneInput
from schedules import ScheduleManager, ScheduleInput


def pad_color(value):
    if value not in PAD_COLORS:
        raise ValueError('제공된 패드 색상을 선택해 주세요.')
    return value


class ServiceInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['local'] = 'local'
    name: str = Field(min_length=1, max_length=40)
    command: str = Field(min_length=1, max_length=2000)
    cwd: str = Field(min_length=1, max_length=500)
    port: int | None = Field(default=None, ge=1, le=65535)
    health_url: str = Field(default='', max_length=1000)
    color: str = '#22c55e'
    autostart: bool = False
    slot: int = Field(ge=0, le=15)
    padset_id: str = 'default'
    restart_policy: Literal['never', 'on-failure'] = 'never'
    restart_max: int = Field(default=3, ge=1, le=10)

    @field_validator('name', 'command', 'cwd')
    @classmethod
    def clean(cls, value):
        value = value.strip()
        if not value or any(c in value for c in ('\x00', '\n', '\r')):
            raise ValueError('한 줄로 입력해 주세요.')
        return value

    @field_validator('cwd')
    @classmethod
    def directory(cls, value):
        if not Path(value).is_dir() or not Path(value).is_absolute():
            raise ValueError('존재하는 폴더의 전체 경로를 입력해 주세요.')
        return str(Path(value).resolve())

    @field_validator('health_url')
    @classmethod
    def local_health(cls, value):
        if value:
            url = urlsplit(value)
            if url.scheme not in ('http', 'https') or url.hostname not in ('127.0.0.1', 'localhost', '::1') or url.username or url.password:
                raise ValueError('상태 확인 URL은 로컬 HTTP 또는 HTTPS 주소로 입력해 주세요.')
        return value

    @field_validator('color')
    @classmethod
    def valid_color(cls, value):
        return pad_color(value)


class RemoteServiceInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['remote'] = 'remote'
    name: str = Field(min_length=1, max_length=40)
    remote: RemoteSpec
    color: str = '#22c55e'
    # Remote services are managed on their server, so they never start with Windows.
    autostart: Literal[False] = False
    slot: int = Field(ge=0, le=15)
    padset_id: str = 'default'

    @field_validator('name')
    @classmethod
    def clean(cls, value):
        value = value.strip()
        if not value or any(c in value for c in ('\x00', '\n', '\r')):
            raise ValueError('한 줄로 입력해 주세요.')
        return value

    @field_validator('color')
    @classmethod
    def valid_color(cls, value):
        return pad_color(value)


def service_kind(value):
    return (value.get('kind') if isinstance(value, dict) else getattr(value, 'kind', None)) or 'local'


AnyServiceInput = Annotated[Union[Annotated[ServiceInput, Tag('local')], Annotated[RemoteServiceInput, Tag('remote')], Annotated[DockerServiceInput, Tag('docker')], Annotated[ComposeServiceInput, Tag('compose')]], Discriminator(service_kind)]


def replace_kind(service, data):
    """Drop the other kind's settings when a service switches between local, remote, docker and compose."""
    for key in (*LOCAL_KEYS, 'remote', 'container', 'compose_file'):
        service.pop(key, None)
    service.update(data)


# External launches are traced only through these processes, never through IDE or terminal hosts.
RUNTIMES = {'python.exe', 'pythonw.exe', 'uv.exe', 'uvx.exe', 'node.exe', 'bun.exe', 'deno.exe', 'java.exe', 'javaw.exe', 'dotnet.exe'}
LAUNCHERS = {'cmd.exe', 'pwsh.exe', 'powershell.exe'}


def launcher_only(process):
    """Shells running a single command are part of the server; interactive shells are not."""
    args = [a.lower() for a in process.cmdline()[1:]]
    if any(a in ('-noexit', '-noe', '/k') for a in args):
        return False
    return any(a in ('/c', '-c', '-command', '-file', '-f', '-encodedcommand', '-ec') for a in args)


def with_error_line(message, line):
    # Clients show pad_name as the title; the log line goes on its own line so the message still translates.
    return f'{message}\n{line}' if line else message


DAILY_LOG = re.compile(r'\d{4}-\d{2}-\d{2}')
# A start or stop that another request is waiting for: launching, ending and the port check each have their own limit.
OPERATION_WAIT = 60


def port_open(port):
    # Servers bound to localhost may listen on IPv6 only.
    for family, host in ((socket.AF_INET, '127.0.0.1'), (socket.AF_INET6, '::1')):
        try:
            with socket.socket(family) as probe:
                probe.settimeout(0.3)
                if probe.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def powershell(script):
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    result = subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], stdin=subprocess.DEVNULL, capture_output=True, timeout=20, creationflags=0x08000000)
    if result.returncode:
        raise RuntimeError(result.stderr.decode('utf-8', errors='replace')[-800:])
    return result.stdout.decode('utf-8-sig', errors='replace').strip()


def vscode_path():
    # Launch Code.exe itself: the code.cmd shim on PATH would flash a console window.
    candidates = []
    if shim := shutil.which('code'):
        candidates.append(Path(shim).resolve().parent.parent / 'Code.exe')
    for variable, folder in (('LOCALAPPDATA', 'Programs/Microsoft VS Code'), ('ProgramFiles', 'Microsoft VS Code'), ('ProgramFiles(x86)', 'Microsoft VS Code')):
        if base := os.environ.get(variable):
            candidates.append(Path(base) / folder / 'Code.exe')
    return next((str(path) for path in candidates if path.is_file()), None)


class WatchState:
    """What the monitor remembers between passes."""

    def __init__(self):
        self.opener = build_opener(ProxyHandler({}))
        self.last_purge = time.time()
        self.last_listeners = 0
        self.last_docker_poll = 0.0
        self.viewed = False
        self.ports = {}
        self.reported = None
        self.probe_pool = ThreadPoolExecutor(8, thread_name_prefix='health-check')
        self.probes = {}


class Engine(GroupManager, RemoteServices, Padsets, DockerServices, SceneManager, ScheduleManager):
    def __init__(self, data_dir, desktop_exe=None):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.logs = self.data_dir / 'logs'
        self.logs.mkdir(exist_ok=True)
        self.path = self.data_dir / 'config.json'
        self.lock = threading.RLock()
        # Local pads being started or stopped, by the thread doing it. Windows needs seconds for that work,
        # so it runs without the engine lock while this keeps other changes to the same pad out.
        self.local_busy = {}
        self.local_done = threading.Condition()
        self.events = EventHub()
        self.wake = threading.Event()
        self.stats = {'listener_calls': 0, 'ticks': 0, 'docker_polls': 0}
        self.last_services_poll = 0
        self.last_activity = time.time()
        self._last_services_hash = None
        self.docker_busy = set()
        self._docker_fail_count = 0
        self.desktop_exe = desktop_exe
        self.samples = {}
        self.externals = {}
        self.group_operations = {}
        self.pad_desired = {}
        self.restarts = {}
        self.alerts = deque(maxlen=100)
        # Phones ask for alerts after the last id they saw, so ids keep growing across engine restarts.
        self._alert_counter = int(time.time())
        self._last_unhealthy = set()
        self._unhealthy_counts = defaultdict(int)
        self.group_progress = {}
        self.scene_progress = {}
        self.scene_threads = {}
        self.schedule_last_run = {}
        self.scheduler_thread = None
        self.history = {}
        self.last_history_tick = 0
        self.closed = threading.Event()
        self._external_checks = {}
        restored = False
        if self.path.exists():
            self.config, restored = self.load_config()
        else:
            self.config = {'services': []}
        # Google sign-in replaced the former app password.
        if self.config.pop('password', None) is not None:
            self.save()
        # Pads saved with an earlier palette keep a similar color from the current one.
        pads = [*self.config['services'], *self.config.get('groups', [])]
        if any(p.get('color') not in PAD_COLORS for p in pads):
            for pad in pads:
                pad['color'] = nearest_color(pad.get('color', PAD_COLORS[0]))
            self.save()
        self.init_padsets()
        self.config.setdefault('log_retention_days', 14)
        # Existing setups already chose their folders, so the first-run folder prompt is only for new installs.
        if 'onboarding_done' not in self.config and (self.config['services'] or self.config.get('recommend', {}).get('roots')):
            self.config['onboarding_done'] = True
        # AI usage reads unofficial CLI endpoints, so new installs start with it off; existing setups keep it on.
        if 'usage_providers' not in self.config:
            self.config['usage_providers'] = ['claude', 'codex', 'antigravity'] if self.config['services'] else []
        self.backup_config()
        if restored:
            self.record_alert('', 'StackPad', 'config_restored', '설정 파일이 손상되어 마지막 백업으로 복구했습니다. 최근에 바꾼 설정을 확인해 주세요.')
        self.migrate_legacy_files()
        self.purge_expired_logs()
        for service in self.config['services']:
            if service.get('kind', 'local') == 'local' and self.owned(service):
                self.set_pad_desired(self.pad_id_for(service['id']), 'running')
        self.start_scheduler()
        self.monitor = threading.Thread(target=self.watch, daemon=True)
        self.remote_init()

    @property
    def backup_path(self):
        return self.path.with_name('config.backup.json')

    def load_config(self):
        """Read the settings, or the last good copy when the file is damaged. The damaged file is kept for inspection."""
        def read(path):
            config = json.loads(path.read_text('utf-8'))
            if not isinstance(config, dict) or not isinstance(config.get('services'), list):
                raise ValueError('Invalid settings')
            return config
        try:
            return read(self.path), False
        except ValueError:
            if not self.backup_path.exists():
                raise
            config = read(self.backup_path)
        damaged = self.path.with_name(f"config.damaged-{time.strftime('%Y%m%d-%H%M%S')}.json")
        shutil.copy2(self.path, damaged)
        shutil.copy2(self.backup_path, self.path)
        logging.error('Settings were damaged and restored from the backup; the damaged file is %s', damaged)
        return config, True

    def backup_config(self):
        try:
            with self.lock:
                current = self.path.read_text('utf-8') if self.path.exists() else None
                if current and (not self.backup_path.exists() or self.backup_path.read_text('utf-8') != current):
                    write_text(self.backup_path, current)
        except OSError as error:
            logging.warning('Settings backup failed: %s', error)

    def pad_id_for(self, service_id):
        group = self.member_group(service_id)
        return group['id'] if group else service_id

    def pad_desired_state(self, pad_id):
        return self.pad_desired.get(pad_id, 'stopped')

    def set_pad_desired(self, pad_id, state):
        if state == 'running':
            self.pad_desired[pad_id] = 'running'
        else:
            self.pad_desired.pop(pad_id, None)

    def service_dir(self, service_id):
        directory = self.data_dir / 'services' / service_id
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def service_logs_dir(self, service_id):
        directory = self.service_dir(service_id) / 'logs'
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def current_service_log(self, service_id):
        today = time.strftime('%Y-%m-%d')
        return self.service_logs_dir(service_id) / f'{today}.log'

    def latest_service_log(self, service_id):
        log_dir = self.service_logs_dir(service_id)
        # Logs moved from earlier versions are named legacy*.log and are always older than a daily log.
        log_files = sorted(log_dir.glob('*.log'), key=lambda p: (bool(DAILY_LOG.fullmatch(p.stem)), p.name), reverse=True)
        if log_files:
            return log_files[0]
        legacy = self.logs / f'{service_id}.log'
        if legacy.exists():
            return legacy
        return self.current_service_log(service_id)

    def migrate_legacy_files(self):
        try:
            nested_engine_dir = self.logs / 'engine'
            if nested_engine_dir.is_dir():
                for item in list(nested_engine_dir.iterdir()):
                    target = self.logs / item.name
                    if not target.exists():
                        try:
                            shutil.move(item, target)
                        except Exception:
                            pass
                    else:
                        try:
                            item.unlink()
                        except Exception:
                            pass
                shutil.rmtree(nested_engine_dir, ignore_errors=True)

            if self.logs.exists():
                for item in list(self.logs.glob('*.log')):
                    if item.name.startswith('engine-'):
                        continue
                    if item.name.endswith('.previous.log'):
                        service_id = item.name[:-len('.previous.log')]
                        target_name = 'legacy.previous.log'
                    else:
                        service_id = item.stem
                        target_name = 'legacy.log'
                    if len(service_id) == 32:
                        target_dir = self.service_logs_dir(service_id)
                        target_file = target_dir / target_name
                        if not target_file.exists():
                            try:
                                shutil.copy2(item, target_file)
                            except Exception:
                                pass
                        try:
                            item.unlink()
                        except Exception:
                            pass
            for ext in ('.cmd', '.txt'):
                for item in list(self.data_dir.glob(f'run-*{ext}')):
                    service_id = item.name[4:-len(ext)]
                    if len(service_id) == 32:
                        target_dir = self.service_dir(service_id)
                        target_file = target_dir / f'run{ext}'
                        if not target_file.exists():
                            try:
                                shutil.copy2(item, target_file)
                            except Exception:
                                pass
                        try:
                            item.unlink()
                        except Exception:
                            pass
        except Exception as error:
            logging.warning('Legacy files migration skipped: %s', error)

    def purge_expired_logs(self):
        retention_days = self.config.get('log_retention_days', 14)
        if not retention_days or retention_days <= 0:
            return
        cutoff = datetime.now().date() - timedelta(days=retention_days)

        def purge(log_file, date_text):
            try:
                try:
                    written = datetime.strptime(date_text, '%Y-%m-%d').date()
                except ValueError:
                    written = datetime.fromtimestamp(log_file.stat().st_mtime).date()
                if written < cutoff:
                    log_file.unlink()
            except OSError:
                pass  # Still open in a running service; the next pass tries again.

        for log_file in self.logs.glob('engine-*.log'):
            purge(log_file, log_file.stem.removeprefix('engine-'))
        services_dir = self.data_dir / 'services'
        if not services_dir.exists():
            return
        with self.lock:
            registered = {s['id'] for s in self.config['services']}
        for folder in services_dir.iterdir():
            if not folder.is_dir():
                continue
            for log_file in (folder / 'logs').glob('*.log'):
                purge(log_file, log_file.stem)
            if folder.name not in registered:
                self.remove_empty_service_dir(folder)

    @staticmethod
    def remove_launch_files(folder):
        for name in ('run.cmd', 'run.txt'):
            with contextlib.suppress(OSError):
                (folder / name).unlink(missing_ok=True)

    def remove_empty_service_dir(self, folder):
        """A deleted pad keeps its logs until they expire; after that only its launch files are left to remove."""
        logs = folder / 'logs'
        if any(logs.glob('*')) or any(item.name not in ('logs', 'run.cmd', 'run.txt') for item in folder.iterdir()):
            return
        self.remove_launch_files(folder)
        for directory in (logs, folder):
            with contextlib.suppress(OSError):
                directory.rmdir()

    def forget_service(self, service_id):
        """Drop everything remembered about a pad that was deleted or left its pad; its logs stay until they expire."""
        with self.lock:
            for record in (self.pad_desired, self.samples, self.externals, self.history, self.restarts, self._unhealthy_counts, self._external_checks):
                record.pop(service_id, None)
            self._last_unhealthy.discard(service_id)
            self.forget_remote(service_id)
        # The launch files hold the full command, which may include secrets.
        self.remove_launch_files(self.data_dir / 'services' / service_id)

    def services_payload(self):
        with self.lock:
            result = self.snapshot()
            for item in result:
                item.pop('_cpu_time', None)
                item.pop('_sample_time', None)
            return {
                'services': result,
                'groups': [{**g, 'desired': self.pad_desired_state(g['id'])} for g in self.config.get('groups', [])],
                'links': self.pad_links(),
                'padsets': self.config.get('padsets', []),
                'group_progress': dict(getattr(self, 'group_progress', {})),
                'scenes': self.get_scenes(),
                'scene_progress': dict(self.scene_progress),
                'schedules': self.get_schedules(),
            }

    def notify_services(self):
        # Building the payload costs more than a tick itself, and every new viewer gets a full copy on connecting.
        if not self.events.has_subscribers('services'):
            self._last_services_hash = None
            return
        try:
            payload = self.services_payload()
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode('utf-8')).hexdigest()
            if digest != getattr(self, '_last_services_hash', None):
                self._last_services_hash = digest
                self.events.publish('services', payload)
        except Exception as error:
            logging.warning('notify_services failed: %s', error)

    def last_error_line(self, service_id: str) -> str:
        try:
            path = self.latest_service_log(service_id)
            if not path.exists():
                return ''
            size = path.stat().st_size
            read_bytes = min(size, 8192)
            with path.open('rb') as f:
                if size > read_bytes:
                    f.seek(size - read_bytes)
                raw = f.read()
            text = raw.decode('utf-8', errors='replace')
            clean = re.sub(r'\x1b\[[0-9;]*[a-zA-Z]', '', text)
            pattern = re.compile(r'\b(error|exception|traceback|fatal|failed|panic|errno)\b', re.IGNORECASE)
            matched = ''
            for line in clean.splitlines():
                if pattern.search(line):
                    matched = line.strip()
            return matched[:200]
        except Exception:
            return ''

    def record_alert(self, pad_id: str, pad_name: str, kind: str, message: str):
        with self.lock:
            self._alert_counter += 1
            alert_id = self._alert_counter
            item = {
                'id': alert_id,
                'time': int(time.time()),
                'pad_id': pad_id,
                'pad_name': pad_name,
                'kind': kind,
                'message': message,
            }
            self.alerts.append(item)
            if self.alert_wanted(item):
                self.events.publish('alert', item)
            return item

    def alert_wanted(self, alert):
        """Whether the notification settings let this alert reach the desktop and phones."""
        category = {'crashed': 'crash', 'restarted': 'crash', 'gave_up': 'crash', 'unhealthy': 'unhealthy',
                    'schedule_failed': 'schedule', 'schedule_run': 'schedule', 'scene_failed': 'schedule'}.get(alert['kind'])
        return category is None or self.config.get('notifications', {}).get(category, True)

    def save(self):
        write_text(self.path, json.dumps(self.config, ensure_ascii=False, indent=2))
        self.last_activity = time.time()
        self.wake.set()
        self.notify_services()

    def service(self, service_id):
        for service in self.config['services']:
            if service['id'] == service_id:
                return service
        raise KeyError('서비스를 찾을 수 없습니다.')

    def owned(self, service):
        runtime = service.get('runtime')
        if not runtime:
            return None
        try:
            process = psutil.Process(runtime['pid'])
            if abs(process.create_time() - runtime['created']) < 0.01 and process.is_running():
                return process
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        return None

    @staticmethod
    def listeners():
        ports = {}
        for connection in psutil.net_connections(kind='tcp'):
            if connection.status == psutil.CONN_LISTEN and connection.pid:
                ports.setdefault(connection.laddr.port, set()).add(connection.pid)
        return ports

    def process_trees(self, services):
        """Each running service's process with its descendants, from one system snapshot instead of one per service."""
        roots = {service['id']: process for service in services if (process := self.owned(service))}
        if not roots:
            return {}
        children = defaultdict(list)
        for pid, parent_pid in psutil._ppid_map().items():
            children[parent_pid].append(pid)
        trees = {}
        for service_id, root in roots.items():
            tree, seen = [root], {root.pid}
            for parent in tree:
                for pid in children[parent.pid]:
                    if pid in seen:
                        continue
                    seen.add(pid)
                    try:
                        child = psutil.Process(pid)
                        # Windows reuses ids, so an older process is not a child even when it names this parent.
                        if parent.create_time() <= child.create_time():
                            tree.append(child)
                    except psutil.Error:
                        pass
            trees[service_id] = tree
        return trees

    def owned_pids(self):
        with self.lock:
            services = [dict(s) for s in self.config['services']]
        return {process.pid for tree in self.process_trees(services).values() for process in tree}

    def check_external(self, service, ports, owned):
        """external() with its last answer kept while the same processes listen; tracing them is the costly part."""
        pids = ports.get(service.get('port'))
        if not pids:
            self._external_checks.pop(service['id'], None)
            return None
        listening = []
        for pid in sorted(pids):
            try:
                listening.append((pid, psutil.Process(pid).create_time(), pid in owned))
            except psutil.Error:
                listening.append((pid, None, pid in owned))
        key = (service['port'], service['cwd'], listening)
        previous = self._external_checks.get(service['id'])
        if previous and previous[0] == key:
            return previous[1]
        found = self.external(service, ports, owned)
        self._external_checks[service['id']] = (key, found)
        return found

    def external(self, service, ports=None, owned=None):
        """Classify a listener on a stopped pad's port as this project's server or an unrelated one."""
        if not service.get('port') or self.owned(service):
            return None
        ports = self.listeners() if ports is None else ports
        pids = ports.get(service['port'])
        if not pids:
            return None
        owned = self.owned_pids() if owned is None else owned
        pattern = re.compile(re.escape(os.path.normcase(service['cwd'])) + r'(?=[\\"\'\s;]|$)')
        roots, related = {}, False
        for pid in sorted(pids):
            if pid in owned:
                return {'kind': 'conflict', 'pid': pid}
            try:
                listener = psutil.Process(pid)
                chain = [listener]
                while len(chain) < 10:
                    parent = chain[-1].parent()
                    if not parent or parent.name().lower() not in RUNTIMES | LAUNCHERS:
                        break
                    chain.append(parent)
                # Stop at an interactive shell; the terminal itself is not part of the server.
                killable = [listener]
                for process in chain[1:]:
                    if process.name().lower() in LAUNCHERS and not launcher_only(process):
                        break
                    killable.append(process)
                root = listener
                for process in killable:
                    try:
                        if pattern.match(os.path.normcase(process.cwd())) or pattern.search(os.path.normcase(' '.join(process.cmdline()))):
                            related = True
                            # Only project processes may widen the tree, never unrelated parent runtimes.
                            root = process
                    except psutil.AccessDenied:
                        pass
                roots[root.pid] = root.create_time()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                return {'kind': 'conflict', 'pid': pid}
        protected = {os.getpid()}
        try:
            protected |= {p.pid for p in psutil.Process().parents()}
        except psutil.Error:
            pass
        if not related or protected & set(roots):
            return {'kind': 'conflict', 'pid': min(pids)}
        return {'kind': 'external', 'pid': min(pids), 'roots': roots}

    def end_external(self, service):
        found = self.external(service)
        if not found or found['kind'] != 'external':
            raise ValueError(f"포트 {service['port']}를 다른 프로그램이 사용 중입니다. 기존 서버를 확인해 주세요.")
        for pid, created in found['roots'].items():
            try:
                process = psutil.Process(pid)
                if abs(process.create_time() - created) >= 0.01:
                    continue
            except psutil.NoSuchProcess:
                continue
            self.end_process_tree(process)
        deadline = time.monotonic() + 15
        while port_open(service['port']):
            if time.monotonic() >= deadline:
                raise RuntimeError('외부 실행의 종료를 확인하지 못했습니다. 포트 사용 상태를 확인해 주세요.')
            time.sleep(0.25)
        self.externals.pop(service['id'], None)

    def add(self, values, service_id=None):
        data = values.model_dump()
        # Docker can take seconds to answer, so ask it before taking the engine lock.
        if data['kind'] == 'docker':
            data['container'] = docker_cli('inspect', '--format', '{{.Id}}', data['container']).strip()
        containers = self.active_containers([service_id]) if service_id else set()
        with self.lock:
            self.padset(data['padset_id'])
            if data['kind'] == 'docker':
                if any(s.get('kind') == 'docker' and s.get('container') == data['container'] and s['id'] != service_id for s in self.config['services']):
                    raise ValueError('이미 등록된 컨테이너입니다.')
            elif data['kind'] == 'compose':
                normalized = os.path.normcase(data['compose_file'])
                if any(s.get('kind') == 'compose' and os.path.normcase(s.get('compose_file', '')) == normalized and s['id'] != service_id for s in self.config['services']):
                    raise ValueError('이미 등록된 Compose 파일입니다.')
            group = self.member_group(service_id) if service_id else None
            if group:
                data['color'] = group['color']
            allowed = group['member_ids'] if group else [service_id]
            if group and (data['slot'] != group['slot'] or data['padset_id'] != group['padset_id']):
                raise ValueError('그룹 관리에서 패드 위치를 변경해 주세요.')
            if any(s['padset_id'] == data['padset_id'] and s['slot'] == data['slot'] and s['id'] not in allowed for s in self.config['services']):
                raise ValueError('이 패드에는 이미 서비스가 등록되어 있습니다.')
            if service_id:
                self.check_group_busy(service_id)
                service = self.service(service_id)
                if self.owned(service) or service_id in containers:
                    raise ValueError('서비스를 중지한 다음 설정을 변경해 주세요.')
                replace_kind(service, data)
                service.update(runtime=None, error='')
                self.samples.pop(service_id, None)
                self.forget_remote(service_id)
            else:
                service = dict(data, id=uuid.uuid4().hex, runtime=None, error='')
                self.config['services'].append(service)
            self.save()
            return service['id']

    def delete(self, service_id):
        containers = self.active_containers([service_id])
        with self.lock:
            self.check_group_busy(service_id)
            if self.member_group(service_id):
                raise ValueError('그룹 관리에서 구성을 분리한 다음 삭제해 주세요.')
            service = self.service(service_id)
            if self.owned(service) or service_id in containers:
                raise ValueError('서비스를 중지한 다음 삭제해 주세요.')
            self.config['services'].remove(service)
            self.forget_service(service_id)
            self.clean_scenes_for_pad(service_id)
            self.clean_schedules_for_target(service_id)
            shutil.rmtree(self.data_dir / 'services' / service_id, ignore_errors=True)
            self.save()

    def active(self, service_id):
        with self.lock:
            service = dict(self.service(service_id))
            if self.is_remote_service(service):
                return self.remote_status(service_id) in ('running', 'starting', 'unhealthy')
        if service.get('kind') == 'docker':
            return self.docker_state(service)['active']
        if service.get('kind') == 'compose':
            return self.compose_state(service)['active']
        return bool(self.owned(service))

    def status_of(self, service_id):
        with self.lock:
            service = dict(self.service(service_id))
            if self.is_remote_service(service):
                return self.remote_status(service_id)
            if service.get('kind') not in ('docker', 'compose'):
                return self.samples.get(service_id, {}).get('status')
        return (self.docker_state if service['kind'] == 'docker' else self.compose_state)(service)['status']

    def local_ready(self, service, opener=None):
        """Check a local service's configured readiness probe, or return None when it has none."""
        if not service.get('health_url') and not service.get('port'):
            return None
        if not self.owned(service):
            return False
        try:
            if service.get('health_url'):
                opener = opener or build_opener(ProxyHandler({}))
                with opener.open(Request(service['health_url']), timeout=3) as response:
                    return 200 <= response.status < 400
            return port_open(service['port'])
        except Exception:
            return False

    @contextlib.contextmanager
    def local_operation(self, service_id):
        """Hold one local pad while Windows starts or stops it. The engine lock stays free, so other pads keep answering."""
        me = threading.get_ident()
        deadline = time.monotonic() + OPERATION_WAIT
        while True:
            with self.lock:
                holder = self.local_busy.get(service_id)
                if holder in (None, me) or self.group_operations.get(service_id, me) != me:
                    self.check_group_busy(service_id)
                    self.service(service_id)
                    self.local_busy[service_id] = me
                    break
            # A stop pressed during a start waits for it, then stops the result.
            with self.local_done:
                if time.monotonic() >= deadline:
                    raise ValueError('실행이나 종료를 처리하고 있습니다. 완료 후 다시 시도해 주세요.')
                self.local_done.wait(0.2)
        if holder == me:
            yield
            return
        try:
            self.notify_services()
            yield
        finally:
            with self.lock:
                self.local_busy.pop(service_id, None)
            with self.local_done:
                self.local_done.notify_all()
            self.notify_services()

    def restart(self, service_id):
        if self.service(service_id).get('kind', 'local') != 'local':
            self.stop(service_id)
            self.start(service_id)
            return
        with self.local_operation(service_id):
            self.stop(service_id)
            self.start(service_id)

    def start(self, service_id, takeover=False, auto=False):
        kind = self.service(service_id).get('kind')
        if kind == 'docker':
            return self.docker_action(service_id, 'start')
        if kind == 'compose':
            return self.compose_action(service_id, 'start')
        if self.is_remote(service_id):
            return self.remote_action(service_id, 'start')
        with self.local_operation(service_id):
            with self.lock:
                # Only a start the user asks for resets the restart history; automatic restarts must count toward restart_max.
                if not auto:
                    self.restarts.pop(service_id, None)
                elif service_id not in self.restarts:
                    return  # The user stopped or started this pad while the automatic restart was waiting.
                service = dict(self.service(service_id))
            if self.owned(service):
                raise ValueError('이미 실행 중인 서비스입니다.')
            if service['port'] and port_open(service['port']):
                if not takeover:
                    raise ValueError(f"포트 {service['port']}를 사용 중입니다. 기존 서버를 확인해 주세요.")
                self.end_external(service)
            if not Path(service['cwd']).is_dir():
                raise ValueError('작업 폴더를 확인해 주세요.')
            self.sync_service_log(service_id)
            log, command_line = self.write_launch_files(service)
            process_id = self.launch_detached(command_line, service['cwd'])
            try:
                process = psutil.Process(process_id)
                runtime, error = {'pid': process.pid, 'created': process.create_time(), 'log_source': str(log)}, ''
            except psutil.NoSuchProcess:
                runtime, error = None, '명령이 곧바로 종료되었습니다. 로그를 확인해 주세요.'
            with self.lock:
                # The settings may have been saved meanwhile, so change the current record instead of the copy above.
                self.service(service_id).update(runtime=runtime, error=error)
                if service_id not in self.group_operations:
                    self.set_pad_desired(self.pad_id_for(service_id), 'running')
                if runtime:
                    self.samples[service_id] = {'status': 'starting'}
                    self._unhealthy_counts.pop(service_id, None)
                    self._last_unhealthy.discard(service_id)
                self.save()

    def write_launch_files(self, service):
        """Prepare the batch file that runs the pad's command into today's log. Returns the log and the command line."""
        folder = self.service_dir(service['id'])
        log = self.current_service_log(service['id'])
        with log.open('a', encoding='utf-8') as output:
            output.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {system_text('서비스 시작')}\n")
        wrapper = folder / 'run.cmd'
        command_file = folder / 'run.txt'
        command_file.write_text(service['command'] + '\r\n', encoding='utf-8')
        # The batch file never parses the command: it reads it as data and hands it to a child cmd via
        # delayed expansion, so %, quotes and parentheses mean what they mean in a terminal. Redirection
        # applies to the child cmd, so chained commands share the log.
        wrapper.write_text('@echo off\r\nchcp 65001 > nul\r\nset PYTHONIOENCODING=utf-8\r\nset PYTHONUNBUFFERED=1\r\n'
                           f'for /f "usebackq eol= delims=" %%L in ("{command_file}") do set "STACKPAD_COMMAND=%%L"\r\n'
                           'setlocal EnableDelayedExpansion\r\n'
                           f'cmd.exe /d /s /c "!STACKPAD_COMMAND!" < nul >> "{log}" 2>&1\r\n', encoding='utf-8')
        return log, f'cmd.exe /d /s /c ""{wrapper}""'

    @staticmethod
    def launch_detached(command_line, cwd):
        """Start a hidden process through WMI so it outlives the engine. Returns its process id."""
        payload = base64.b64encode(json.dumps({'command': command_line, 'cwd': cwd}).encode()).decode()
        script = f"""$ErrorActionPreference='Stop'
$p = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}')) | ConvertFrom-Json
$startup = New-CimInstance -CimClass (Get-CimClass Win32_ProcessStartup) -Property @{{ShowWindow=[uint16]0}} -ClientOnly
$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{CommandLine=$p.command;CurrentDirectory=$p.cwd;ProcessStartupInformation=$startup}}
$r | Select-Object ProcessId,ReturnValue | ConvertTo-Json -Compress
"""
        result = json.loads(powershell(script))
        if result['ReturnValue'] != 0:
            raise RuntimeError(f"서비스 실행 실패: WMI {result['ReturnValue']}")
        return result['ProcessId']

    def stop_all_local(self):
        """Stop every running local process and container; remote servers are left alone. Returns names that failed."""
        failed = []
        for service in list(self.config['services']):
            if self.is_remote_service(service):
                continue
            try:
                if service['id'] in self.local_busy or self.active(service['id']):
                    self.stop(service['id'])
            except Exception as error:
                logging.error('Stop on shutdown failed for %s: %s', service['name'], error)
                failed.append(service['name'])
        return failed

    def stop(self, service_id):
        kind = self.service(service_id).get('kind')
        if kind == 'docker':
            return self.docker_action(service_id, 'stop')
        if kind == 'compose':
            return self.compose_action(service_id, 'stop')
        if self.is_remote(service_id):
            return self.remote_action(service_id, 'stop')
        with self.local_operation(service_id):
            with self.lock:
                self.restarts.pop(service_id, None)
                service = dict(self.service(service_id))
            process = self.owned(service)
            if process:
                self.end_process_tree(process)
            self.sync_service_log(service_id)
            with self.lock:
                self.service(service_id).update(runtime=None, error='')
                if not self.member_group(service_id):
                    self.set_pad_desired(service_id, 'stopped')
                self.samples.pop(service_id, None)
                self._unhealthy_counts.pop(service_id, None)
                self._last_unhealthy.discard(service_id)
                self.save()

    def end_process_tree(self, process):
        """End a process with everything it started.

        A command that is just starting its server can start it while the tree is being ended, and some programs (the
        python.exe of a virtual environment) take their child with them, which hides the grandchildren. The tree is
        therefore paused first, so that nothing new can appear, and then ended as a whole. taskkill /T cannot do this.
        """
        born = {}
        pending = self.pause_tree(process)
        deadline = time.monotonic() + 15
        while pending:
            for member in pending:
                try:
                    born[member.pid] = member.create_time()
                    member.kill()
                except psutil.NoSuchProcess:
                    pass
                except psutil.AccessDenied:
                    # Windows also denies access to a process that is already ending; the wait below tells them apart.
                    pass
            # Windows can retain process and log handles briefly after a process ends.
            _, alive = psutil.wait_procs(pending, timeout=5)
            alive = [member for member in alive if member.is_running()]
            if alive:
                for member in alive:
                    with contextlib.suppress(psutil.Error):
                        member.resume()
                raise RuntimeError('종료에 실패했습니다. 프로세스 권한을 확인해 주세요.')
            if time.monotonic() >= deadline:
                raise RuntimeError('프로세스 종료 상태를 확인해 주세요.')
            pending = self.late_children(born)

    @staticmethod
    def pause_tree(process):
        """Pause a process and everything it started, parents first. Returns them all."""
        members, found = {}, [process]
        while found:
            for member in found:
                members[member.pid] = member
                # One that cannot be paused can still be ended; its late children are looked for afterwards.
                with contextlib.suppress(psutil.Error):
                    member.suspend()
            found = []
            for pid, parent_pid in psutil._ppid_map().items():
                if parent_pid in members and pid not in members:
                    with contextlib.suppress(psutil.Error):
                        child = psutil.Process(pid)
                        # An older process only shows the id of a former parent that Windows gave out again.
                        if child.create_time() >= members[parent_pid].create_time():
                            found.append(child)
        return list(members.values())

    @staticmethod
    def late_children(born):
        """Live processes started by an ended one. `born` maps the ended process ids to their creation times."""
        late = []
        for pid, parent_pid in psutil._ppid_map().items():
            if parent_pid not in born or pid in born:
                continue
            with contextlib.suppress(psutil.Error):
                child = psutil.Process(pid)
                # Windows reuses ids: skip a child of a newer process that took over the ended one's id.
                if child.create_time() >= born[parent_pid] and not psutil.pid_exists(parent_pid):
                    late.append(child)
        return late

    def snapshot(self):
        with self.lock:
            result = []
            for service in sorted(self.config['services'], key=lambda s: s['slot']):
                desired = self.pad_desired_state(self.pad_id_for(service['id']))
                if self.is_remote_service(service):
                    result.append({**self.remote_snapshot(service), 'desired': desired})
                    continue
                if service.get('kind') in ('docker', 'compose'):
                    result.append({**service, **self.samples.get(service['id'], {'status': 'checking', 'active': False, 'pid': None, 'uptime': 0}), 'busy': service['id'] in self.docker_busy, 'desired': desired})
                    continue
                process = self.owned(service)
                sample = self.samples.get(service['id'], {})
                found = None if process else self.externals.get(service['id'])
                if process:
                    status = sample.get('status', 'starting')
                elif sample.get('status') == 'restarting':
                    status = 'restarting'
                elif found:
                    status = found['kind']
                elif service.get('error'):
                    status = 'error'
                else:
                    status = 'stopped'
                result.append({**{k: v for k, v in service.items() if k != 'runtime'}, **sample, 'status': status, 'busy': service['id'] in self.local_busy, 'desired': desired, 'pid': process.pid if process else None, 'external_pid': found['pid'] if found else None, 'active': bool(process), 'uptime': int(time.time() - process.create_time()) if process else 0})
            return result

    def logs_offset(self, service_id, file=None, offset=None):
        service = self.service(service_id)
        if service.get('kind') == 'compose':
            return self.compose_logs_offset(service, file, offset)
        if service.get('kind') == 'docker':
            cid = container_name(service['container'])
            if file != cid or not offset:
                try:
                    output = docker_cli('logs', '--timestamps', '--tail', '300', cid)
                except Exception:
                    output = ''
                lines = output.splitlines(keepends=True)
                clean_lines = []
                last_ts = None
                for line in lines:
                    ts, sep, content = line.partition(' ')
                    if sep:
                        last_ts = ts
                        clean_lines.append(content)
                    else:
                        clean_lines.append(line)
                return {'text': ''.join(clean_lines)[-48000:], 'file': cid, 'offset': last_ts or '', 'reset': True}
            else:
                try:
                    output = docker_cli('logs', '--timestamps', '--since', str(offset), cid)
                except Exception:
                    output = ''
                lines = output.splitlines(keepends=True)
                clean_lines = []
                last_ts = str(offset)
                for line in lines:
                    ts, sep, content = line.partition(' ')
                    if sep and ts > str(offset):
                        last_ts = ts
                        clean_lines.append(content)
                    elif not sep:
                        clean_lines.append(line)
                return {'text': ''.join(clean_lines), 'file': cid, 'offset': last_ts, 'reset': False}

        if self.is_remote(service_id):
            text = self.remote_tail(service_id)
            digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
            if offset == digest:
                return {'unchanged': True, 'text': '', 'offset': digest, 'reset': False}
            return {'unchanged': False, 'text': text, 'offset': digest, 'reset': True}

        self.sync_service_log(service_id)
        path = self.latest_service_log(service_id)
        if not path.exists():
            return {'text': '', 'file': path.name, 'offset': 0, 'reset': True}
        file_size = path.stat().st_size
        try:
            num_offset = int(offset) if offset is not None else None
        except (ValueError, TypeError):
            num_offset = None

        if file != path.name or num_offset is None or num_offset > file_size or num_offset < 0:
            seek_pos = max(0, file_size - 48_000)
            with path.open('rb') as source:
                source.seek(seek_pos)
                raw = source.read()
            if seek_pos > 0:
                idx = 0
                while idx < len(raw) and (raw[idx] & 0xC0) == 0x80:
                    idx += 1
                raw = raw[idx:]
                seek_pos += idx
            valid_len = len(raw)
            while valid_len > 0:
                try:
                    text = raw[:valid_len].decode('utf-8')
                    break
                except UnicodeDecodeError as e:
                    if e.reason == 'unexpected end of data':
                        valid_len = e.start
                    else:
                        text = raw[:valid_len].decode('utf-8', errors='replace')
                        break
            else:
                text = ''
            return {'text': text, 'file': path.name, 'offset': seek_pos + valid_len, 'reset': True}
        else:
            with path.open('rb') as source:
                source.seek(num_offset)
                raw = source.read(256 * 1024)
            valid_len = len(raw)
            while valid_len > 0:
                try:
                    text = raw[:valid_len].decode('utf-8')
                    break
                except UnicodeDecodeError as e:
                    if e.reason == 'unexpected end of data':
                        valid_len = e.start
                    else:
                        text = raw[:valid_len].decode('utf-8', errors='replace')
                        break
            else:
                text = ''
            return {'text': text, 'file': path.name, 'offset': num_offset + valid_len, 'reset': False}

    def tail(self, service_id):
        return self.logs_offset(service_id)['text']

    def sync_service_log(self, service_id):
        with self.lock:
            service = self.service(service_id)
            original = (service.get('runtime') or {}).get('log_source')
            if not original:
                return
            source = Path(original)
            target = self.latest_service_log(service_id)
            if not source.exists() or source.resolve() == target.resolve():
                return
            length = target.stat().st_size if target.exists() else 0
            mode = 'ab' if length <= source.stat().st_size else 'wb'
            with source.open('rb') as input_log, target.open(mode) as output_log:
                if mode == 'ab':
                    input_log.seek(length)
                shutil.copyfileobj(input_log, output_log, length=64 * 1024)

    def pad_folder(self, pad_id):
        with self.lock:
            group = next((g for g in self.config.get('groups', []) if g['id'] == pad_id), None)
            members = [self.service(sid) for sid in group['member_ids']] if group else [self.service(pad_id)]
            folders = [s['cwd'] for s in members if s.get('kind', 'local') == 'local']
            folders += [str(Path(s['compose_file']).parent) for s in members if s.get('kind') == 'compose' and s.get('compose_file')]
            if not folders:
                raise ValueError('원격 서버 패드는 VS Code로 열 수 없습니다.')
        folders = [folder for folder in folders if Path(folder).is_dir()]
        if not folders:
            raise ValueError('작업 폴더를 확인해 주세요.')
        # A group opens the folder its members share, unless they only share a drive root.
        try:
            common = Path(os.path.commonpath(folders))
        except ValueError:
            common = None
        return str(common) if common and common.parent != common else folders[0]

    def open_in_code(self, pad_id):
        folder = self.pad_folder(pad_id)
        code = vscode_path()
        if not code:
            raise ValueError('VS Code 설치 위치를 확인해 주세요.')
        subprocess.Popen([code, folder], cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP, close_fds=True)
        return folder

    def is_actively_viewed(self, now=None):
        now = time.time() if now is None else now
        return self.events.has_subscribers('services') or (now - self.last_services_poll < 10)

    def docker_poll_interval(self, actively_viewed, containers, composes):
        if not containers and not composes:
            return None
        docker_ids = [s['id'] for s in (*containers, *composes)]
        with self.lock:
            if any(sid not in self.samples for sid in docker_ids):
                return 0
            samples = [self.samples[sid] for sid in docker_ids]
            has_transition = any(s.get('status') == 'starting' for s in samples) or bool(self.group_operations)
            has_active = any(s.get('active') for s in samples)
            fail_count = self._docker_fail_count
        if fail_count > 0:
            cap = 30 if actively_viewed else 60
            return min(cap, 10 * (2 ** (fail_count - 1)))
        if has_transition:
            return 2
        if actively_viewed:
            return 5
        return 15 if has_active else 30

    def poll_docker_services(self, containers, composes):
        with self.lock:
            busy = set(self.docker_busy)
        poll_containers = [s for s in containers if s['id'] not in busy]
        poll_composes = [s for s in composes if s['id'] not in busy]
        if not poll_containers and not poll_composes:
            return False

        probed_statuses = []
        if poll_containers:
            states = self.docker_states(poll_containers)
            for service in poll_containers:
                sample = states.get(service['id'])
                if sample is None:
                    continue
                probed_statuses.append(sample.get('status'))
                with self.lock:
                    current = next((s for s in self.config['services'] if s['id'] == service['id']), None)
                    if current and current.get('container') == service['container'] and current.get('kind') == 'docker' and service['id'] not in self.docker_busy:
                        self.samples[service['id']] = sample

        for service in poll_composes:
            raw_file = (service.get('compose_file') or '').strip()
            file_exists = bool(raw_file) and Path(raw_file).is_file()
            sample = self.compose_state(service)
            if file_exists:
                probed_statuses.append(sample.get('status'))
            with self.lock:
                current = next((s for s in self.config['services'] if s['id'] == service['id']), None)
                if current and current.get('compose_file') == service['compose_file'] and current.get('kind') == 'compose' and service['id'] not in self.docker_busy:
                    self.samples[service['id']] = sample

        with self.lock:
            if probed_statuses:
                if all(status == 'unreachable' for status in probed_statuses):
                    self._docker_fail_count += 1
                else:
                    self._docker_fail_count = 0
            self.stats['docker_polls'] += 1
        return True

    def watch_interval(self):
        with self.lock:
            has_owned = any(self.owned(s) for s in self.config['services'])
            docker_active = any(s.get('kind') == 'docker' and self.samples.get(s['id'], {}).get('active') for s in self.config['services'])
            compose_active = any(s.get('kind') == 'compose' and self.samples.get(s['id'], {}).get('active') for s in self.config['services'])
            has_restarts = any(r.get('next_at') for r in self.restarts.values())
            busy = bool(self.group_operations) or has_restarts or (time.time() - self.last_activity < 15)
        return 2 if (has_owned or docker_active or compose_active or busy) else 10

    def watch(self):
        state = WatchState()
        while not self.closed.is_set():
            self.wake.clear()
            self.stats['ticks'] += 1
            try:
                self.watch_tick(state)
                state.reported = None
                interval = self.watch_interval()
            except Exception as error:
                # One failed pass (a locked settings file, a process that vanished) must not end monitoring for good.
                interval = 5
                if repr(error) != state.reported:
                    state.reported = repr(error)
                    logging.exception('Monitoring pass failed')
            self.wake.wait(interval)
        state.probe_pool.shutdown(wait=False, cancel_futures=True)

    def probe_running(self, state, services):
        """Check every running service at once: {id: True, False or None}. None means its answer is still on the way.

        A server that hangs keeps its own check waiting for seconds; the pass and the other pads go on without it.
        """
        running = {}
        for service in services:
            key = (service['id'], (service.get('runtime') or {}).get('pid'))
            running[key] = state.probes.get(key) or state.probe_pool.submit(self.local_ready, service, state.opener)
        wait(running.values(), timeout=1)
        state.probes = {key: future for key, future in running.items() if not future.done()}
        # local_ready() itself answers None for a service without a check, which counts as ready.
        return {key[0]: future.result() is not False if future.done() else None for key, future in running.items()}

    def watch_tick(self, state):
        if time.time() - state.last_purge > 3600:
            state.last_purge = time.time()
            self.backup_config()
            self.purge_expired_logs()
        self.run_due_restarts()
        with self.lock:
            services = [dict(s) for s in self.config['services'] if s.get('kind', 'local') == 'local']
            containers = [dict(s) for s in self.config['services'] if s.get('kind') == 'docker']
            composes = [dict(s) for s in self.config['services'] if s.get('kind') == 'compose']
        trees = self.process_trees(services)
        owned = {process.pid for tree in trees.values() for process in tree}
        now = time.time()
        viewed = self.is_actively_viewed(now)
        if any(s.get('port') for s in services) and (viewed or now - state.last_listeners >= 10):
            try:
                state.ports = self.listeners()
                self.stats['listener_calls'] += 1
                state.last_listeners = now
            except (psutil.Error, OSError):
                pass
        ready = self.probe_running(state, [s for s in services if s['id'] in trees])
        for service in services:
            try:
                self.watch_service(service, trees.get(service['id']), state.ports, owned, ready.get(service['id']))
            except Exception as error:
                logging.warning('Monitoring %s failed: %s', service['id'], error)
        became_viewed = viewed and not state.viewed
        state.viewed = viewed
        self.watch_containers(state, containers, composes, viewed, became_viewed)
        self.notify_services()
        self.record_history(services)

    def run_due_restarts(self):
        now = time.time()
        with self.lock:
            due = [sid for sid, record in self.restarts.items()
                   if record.get('next_at') and now >= record['next_at'] and sid not in self.group_operations and sid not in self.local_busy]
        for sid in due:
            try:
                with self.lock:
                    service = next((s for s in self.config['services'] if s['id'] == sid), None)
                    record = self.restarts.get(sid)
                    if not record:
                        continue
                    record['next_at'] = 0
                if service and not self.owned(service):
                    self.start(sid, auto=True)
            except Exception as error:
                logging.error('Auto restart execution failed for %s: %s', sid, error)
                with self.lock:
                    service = next((s for s in self.config['services'] if s['id'] == sid), None)
                    if service:
                        service.update(runtime=None, error=str(error))
                        self.samples[sid] = {'status': 'error', 'message': str(error)}
                        self.save()
                        self.record_alert(sid, service['name'], 'gave_up', with_error_line('자동 재시작에 실패했습니다.', str(error)))

    def watch_service(self, service, tree, ports, owned, ready):
        sid = service['id']
        try:
            self.sync_service_log(sid)
        except (OSError, KeyError):
            logging.warning('실행 중인 서비스 로그의 새 저장 위치를 확인해 주세요.')
        process = self.owned(service)
        if not process:
            found = self.check_external(service, ports, owned)
            with self.lock:
                # A stopped pad is only stopped while an unrelated program holds its port; the conflict
                # matters once this pad runs, and start refuses the busy port on its own.
                if found and found['kind'] == 'external':
                    self.externals[sid] = found
                else:
                    self.externals.pop(sid, None)
                current = next((s for s in self.config['services'] if s['id'] == sid), None)
                # A pad being stopped ends on purpose; the stop itself clears the runtime.
                if current and current.get('runtime') and current['runtime'] == service.get('runtime') and sid not in self.local_busy:
                    self.handle_exit(current)
            return
        try:
            self.sample_running(service, process, tree or [process], ready, ports)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    def handle_exit(self, service):
        """Record a process that ended on its own and plan the next automatic restart. Called with the engine lock held."""
        sid = service['id']
        self.sync_service_log(sid)
        error_line = self.last_error_line(sid)
        policy = service.get('restart_policy', 'never')
        max_attempts = service.get('restart_max', 3)
        now = time.time()
        attempts = [t for t in self.restarts.get(sid, {}).get('attempts', []) if now - t < 600]
        if policy == 'on-failure' and len(attempts) < max_attempts and sid not in self.group_operations:
            backoffs = [2, 4, 8, 16, 32, 60]
            delay = backoffs[min(len(attempts), len(backoffs) - 1)]
            attempts.append(now)
            self.restarts[sid] = {'attempts': attempts, 'next_at': now + delay}
            message = f"{len(attempts)}/{max_attempts} 재시작 대기 중"
            service.update(runtime=None, error=message)
            self.samples[sid] = {'status': 'restarting', 'message': message, 'error_line': error_line}
            self.save()
            self.record_alert(sid, service['name'], 'restarted', message)
            return
        self.restarts[sid] = {'attempts': attempts, 'next_at': 0}
        if policy == 'on-failure' and len(attempts) >= max_attempts:
            kind, message = 'gave_up', '재시작 한도를 초과했습니다. 로그를 확인해 주세요.'
        else:
            kind, message = 'crashed', '프로세스가 종료되었습니다. 로그를 확인해 주세요.'
        service.update(runtime=None, error=message)
        self._unhealthy_counts.pop(sid, None)
        self._last_unhealthy.discard(sid)
        self.samples[sid] = {'status': 'error', 'message': message, 'error_line': error_line}
        self.save()
        self.record_alert(sid, service['name'], kind, with_error_line(message, error_line))

    def sample_running(self, service, process, tree, ready, ports):
        sid = service['id']
        memory = cpu_time = 0
        for member in tree:
            try:
                usage = member.memory_info().rss, sum(member.cpu_times()[:2])
            except psutil.Error:
                continue  # A short-lived child ended between the snapshot and this reading.
            memory += usage[0] / 1024**2
            cpu_time += usage[1]
        now = time.monotonic()
        previous = self.samples.get(sid, {})
        cpu = max(0, (cpu_time - previous.get('_cpu_time', cpu_time)) / max(0.1, now - previous.get('_sample_time', now)) * 100 / (psutil.cpu_count() or 1))
        age = time.time() - process.create_time()
        # Another program holds the port while this pad runs, so the probe may answer for that program.
        listening = ports.get(service.get('port')) or set()
        with self.lock:
            current = next((s for s in self.config['services'] if s['id'] == sid), None)
            if not current or current.get('runtime') != service.get('runtime'):
                return
            if listening and not listening & {member.pid for member in tree}:
                status = 'conflict'
                self._unhealthy_counts[sid] = 0
            elif ready is None:
                status = previous.get('status', 'starting')
            elif ready:
                status = 'running'
                self._unhealthy_counts[sid] = 0
                self._last_unhealthy.discard(sid)
            elif age < 60:
                status = 'starting'
                self._unhealthy_counts[sid] = 0
            else:
                self._unhealthy_counts[sid] += 1
                if self._unhealthy_counts[sid] >= 3:
                    status = 'unhealthy'
                    if sid not in self._last_unhealthy:
                        self._last_unhealthy.add(sid)
                        self.record_alert(sid, service['name'], 'unhealthy', with_error_line('응답 이상이 감지되었습니다.', self.last_error_line(sid)))
                else:
                    status = previous.get('status') if previous.get('status') in ('running', 'starting') else 'running'
            self.samples[sid] = {'status': status, 'memory': round(memory, 1), 'cpu': round(cpu, 1), 'message': previous.get('message', '') if ready is None else '' if ready else '응답을 확인하고 있습니다.', '_cpu_time': cpu_time, '_sample_time': now}

    def watch_containers(self, state, containers, composes, viewed, became_viewed):
        now = time.time()
        if became_viewed:
            with self.lock:
                self._docker_fail_count = 0
        interval = self.docker_poll_interval(viewed, containers, composes)
        if interval is None:
            return
        waited = now - state.last_docker_poll
        if (interval == 0 or waited >= interval or (became_viewed and waited >= 2)) and self.poll_docker_services(containers, composes):
            state.last_docker_poll = time.time()

    def record_history(self, services):
        now = time.time()
        if self.last_history_tick and now - self.last_history_tick < 10:
            return
        self.last_history_tick = now
        with self.lock:
            registered = {s['id'] for s in self.config['services']}
            for service in services:
                sid = service['id']
                if sid not in registered:
                    continue
                sample = self.samples.get(sid, {}) if self.owned(service) else {}
                self.history.setdefault(sid, deque(maxlen=60)).append((round(float(sample.get('cpu', 0.0)), 1), round(float(sample.get('memory', 0.0)), 1)))

    def service_history(self, pad_id):
        with self.lock:
            group = next((g for g in self.config.get('groups', []) if g['id'] == pad_id), None)
            if group:
                member_ids = group.get('member_ids', [])
                local_members = [mid for mid in member_ids if self.service(mid).get('kind', 'local') == 'local']
                if not local_members:
                    return {'interval': 10, 'cpu': [], 'memory': []}
                member_hists = [list(self.history.get(mid, [])) for mid in local_members]
                max_len = max((len(h) for h in member_hists), default=0)
                if max_len == 0:
                    return {'interval': 10, 'cpu': [], 'memory': []}
                cpu_list = []
                mem_list = []
                for offset in range(max_len, 0, -1):
                    c_sum = 0.0
                    m_sum = 0.0
                    for h in member_hists:
                        if len(h) >= offset:
                            c_sum += h[-offset][0]
                            m_sum += h[-offset][1]
                    cpu_list.append(round(c_sum, 1))
                    mem_list.append(round(m_sum, 1))
                return {'interval': 10, 'cpu': cpu_list, 'memory': mem_list}
            service = next((s for s in self.config['services'] if s['id'] == pad_id), None)
            if not service:
                raise KeyError('서비스를 찾을 수 없습니다.')
            if service.get('kind', 'local') != 'local':
                return {'interval': 10, 'cpu': [], 'memory': []}
            hist = list(self.history.get(pad_id, []))
            return {
                'interval': 10,
                'cpu': [h[0] for h in hist],
                'memory': [h[1] for h in hist],
            }

    @property
    def startup_path(self):
        return Path(os.environ['APPDATA']) / 'Microsoft/Windows/Start Menu/Programs/Startup/StackPad.lnk'

    def autostart(self, enabled):
        if enabled:
            if self.desktop_exe:
                target, arguments = self.desktop_exe, '--hidden'
            elif getattr(sys, 'frozen', False):
                target, arguments = sys.executable, ''
            else:
                target = str(Path(sys.executable).with_name('pythonw.exe'))
                arguments = subprocess.list2cmdline([str(Path(__file__).with_name('main.py')), '--data-dir', str(getattr(self, 'bootstrap_dir', self.data_dir))])
            payload = base64.b64encode(json.dumps({'target': target, 'arguments': arguments, 'link': str(self.startup_path)}).encode()).decode()
            powershell(f"""$ErrorActionPreference='Stop'
$p=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}')) | ConvertFrom-Json
$shell=New-Object -ComObject WScript.Shell
$link=$shell.CreateShortcut($p.link)
$link.TargetPath=$p.target
$link.Arguments=$p.arguments
$link.WorkingDirectory=Split-Path $p.target -Parent
$link.Description='{system_text('StackPad 자동 실행')}'
$link.Save()
""")
        else:
            self.startup_path.unlink(missing_ok=True)
