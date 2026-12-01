"""Expose the engine to the user's tailnet with `tailscale serve`, leaving other serve entries untouched."""
import ctypes
import json
import os
import re
import shutil
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlsplit

PREFERRED_PORTS = (443, 48731, 48732, 48733, 48734)
# Pairing and the background watcher may both try to add the serve entry.
_serve_lock = threading.Lock()


def executable():
    found = shutil.which('tailscale')
    if found:
        return found
    default = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Tailscale' / 'tailscale.exe'
    return str(default) if default.is_file() else None


def _run(*arguments, timeout=20):
    binary = executable()
    if not binary:
        raise RuntimeError('Tailscale을 설치해 주세요.')
    try:
        result = subprocess.run([binary, *arguments], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding='utf-8',
                                errors='replace', timeout=timeout, creationflags=0x08000000)
    except subprocess.TimeoutExpired:
        raise RuntimeError('Tailscale이 응답하지 않습니다.') from None
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip() or 'Tailscale 명령을 실행하지 못했습니다.')
    return result.stdout


class _JobLimits(ctypes.Structure):
    _fields_ = [
        ('process_time', ctypes.c_longlong), ('job_time', ctypes.c_longlong),
        ('flags', wintypes.DWORD), ('min_working_set', ctypes.c_size_t), ('max_working_set', ctypes.c_size_t),
        ('active_processes', wintypes.DWORD), ('affinity', ctypes.c_size_t),
        ('priority', wintypes.DWORD), ('scheduling', wintypes.DWORD),
    ]


class _ExtendedJobLimits(ctypes.Structure):
    _fields_ = [
        ('basic', _JobLimits), ('io_counters', ctypes.c_ulonglong * 6),
        ('process_memory', ctypes.c_size_t), ('job_memory', ctypes.c_size_t),
        ('peak_process_memory', ctypes.c_size_t), ('peak_job_memory', ctypes.c_size_t),
    ]


class ServeProcesses:
    """Own foreground Serve sessions, including when Windows terminates the engine."""

    def __init__(self):
        self.processes = {}
        self.pad_ports = set()
        self.closed = False
        self.job = None

    def _windows_job(self):
        if self.job is None:
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
            kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            job = kernel.CreateJobObjectW(None, None)
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = _ExtendedJobLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                error = ctypes.WinError(ctypes.get_last_error())
                kernel.CloseHandle(job)
                raise error
            self.job = kernel, job
        return self.job

    def start(self, name, port, target):
        # The caller holds _serve_lock for the configuration check and process start.
        if self.closed:
            raise RuntimeError('Tailscale 연결이 종료되었습니다.')
        try:
            binary = executable()
            if not binary:
                raise RuntimeError('Tailscale을 설치해 주세요.')
            job = self._windows_job() if os.name == 'nt' else None
            previous = self.processes.get(port)
            if previous is not None:
                self._stop(port)
            process = subprocess.Popen(
                [binary, 'serve', f'--https={port}', f'http://127.0.0.1:{target}'],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            self.processes[port] = process
            if job and not job[0].AssignProcessToJobObject(job[1], int(process._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            deadline = time.monotonic() + 15
            while process.poll() is None and time.monotonic() < deadline:
                state = json.loads(_run('serve', 'status', '--json', timeout=3) or '{}')
                if any(saved_serve(entry, name, port, target) == 'engine'
                       for entry in (state.get('Foreground') or {}).values()):
                    return
                time.sleep(0.1)
            raise RuntimeError('Tailscale 연결을 시작하지 못했습니다.')
        except (OSError, ValueError, RuntimeError):
            self._stop(port)
            raise

    def _stop(self, port):
        process = self.processes.pop(port, None)
        if process is not None and process.poll() is None:
            process.kill()

    def close(self):
        with _serve_lock:
            self.closed = True
            if self.job:
                kernel, job = self.job
                kernel.CloseHandle(job)
                self.job = None
                self.processes.clear()
            else:
                for port in list(self.processes):
                    self._stop(port)
            self.pad_ports.clear()


def _external_url(host, port):
    return f'https://{host}' if port == 443 else f'https://{host}:{port}'


def _engine_targets(engine_port):
    return {f'http://127.0.0.1:{engine_port}', f'http://localhost:{engine_port}', f'127.0.0.1:{engine_port}', f'localhost:{engine_port}'}


def find_serve(serve, host, engine_port):
    """Return the existing serve URL that proxies to the engine, and the HTTPS ports already taken."""
    targets = _engine_targets(engine_port)
    entries, tcp = _all_web(serve)
    used = {int(port) for port in tcp}
    for address, web in entries.items():
        name, _, port = address.rpartition(':')
        handler = (web.get('Handlers') or {}).get('/') or {}
        used.add(int(port))
        if name == host and handler.get('Proxy', '').rstrip('/') in targets:
            return _external_url(host, int(port)), used
    return None, used


def saved_serve(serve, host, port, engine_port):
    """'engine' when host:port already proxies to the engine, 'other' when something else holds that port, else None."""
    entries, tcp = _all_web(serve)
    web = entries.get(f'{host}:{port}')
    if web is not None:
        handler = (web.get('Handlers') or {}).get('/') or {}
        return 'engine' if handler.get('Proxy', '').rstrip('/') in _engine_targets(engine_port) else 'other'
    return 'other' if str(port) in tcp else None


def restore(engine_port, saved_url, serve):
    """Put the saved external address back on `tailscale serve` when it is missing, e.g. after Tailscale was reinstalled.

    Paired phones remember this exact address, so it is restored as is rather than moved to another port.
    Returns True when the entry was added again, False when it was already there, and raises when it cannot be restored.
    """
    if not saved_url:
        return False
    parts = urlsplit(saved_url)
    port = parts.port or 443
    with _serve_lock:
        if not executable():
            raise RuntimeError('Tailscale을 설치해 주세요.')
        state = json.loads(_run('status', '--json'))
        host = (state.get('Self') or {}).get('DNSName', '').rstrip('.')
        if state.get('BackendState') != 'Running' or not host:
            raise RuntimeError('Tailscale에 로그인하고 연결해 주세요.')
        if host.lower() != (parts.hostname or '').lower():
            raise RuntimeError('Tailscale 주소가 바뀌었습니다. 외부 주소를 다시 연결해 주세요.')
        current = saved_serve(json.loads(_run('serve', 'status', '--json') or '{}'), host, port, engine_port)
        if current == 'engine':
            return False
        if current == 'other':
            raise RuntimeError('저장된 외부 주소의 포트를 다른 Tailscale 서비스가 쓰고 있습니다.')
        serve.start(host, port, engine_port)
        return True


def status(engine_port):
    if not executable():
        return {'installed': False, 'running': False, 'host': None, 'url': None}
    state = json.loads(_run('status', '--json'))
    host = (state.get('Self') or {}).get('DNSName', '').rstrip('.') or None
    running = state.get('BackendState') == 'Running' and bool(host)
    url = None
    if running:
        url, _ = find_serve(json.loads(_run('serve', 'status', '--json') or '{}'), host, engine_port)
    return {'installed': True, 'running': running, 'host': host, 'url': url}


def connect(engine_port, serve):
    with _serve_lock:
        return _connect(engine_port, serve)


def _connect(engine_port, serve):
    current = status(engine_port)
    if not current['installed']:
        raise RuntimeError('Tailscale을 설치해 주세요.')
    if not current['running']:
        raise RuntimeError('Tailscale에 로그인하고 연결해 주세요.')
    if current['url']:
        return current['url']
    _, used = find_serve(json.loads(_run('serve', 'status', '--json') or '{}'), current['host'], engine_port)
    port = next((port for port in PREFERRED_PORTS if port not in used), None)
    if port is None:
        raise RuntimeError('비어 있는 Tailscale HTTPS 포트를 찾지 못했습니다.')
    serve.start(current['host'], port, engine_port)
    return _external_url(current['host'], port)


SERVE_COMMAND = re.compile(r'tailscale(?:\.exe)?"?\s+serve\s+(?P<arguments>.*)$', re.IGNORECASE)
LOOPBACK = ('127.0.0.1', 'localhost')


def serve_target(command):
    """(HTTPS port, local port) when a pad component runs `tailscale serve --https=P http://127.0.0.1:L`, else None."""
    match = SERVE_COMMAND.search(command or '')
    if not match:
        return None
    arguments = match['arguments'].replace('"', ' ').split()
    if 'off' in arguments or 'reset' in arguments or 'status' in arguments:
        return None
    https, local = 443, None
    for index, argument in enumerate(arguments):
        if argument.startswith('--https='):
            value = argument.partition('=')[2]
        elif argument == '--https' and index + 1 < len(arguments):
            value = arguments[index + 1]
        else:
            value = None
            if argument.isdigit():
                local = int(argument)
            elif not argument.startswith('-'):
                parts = urlsplit(argument if '://' in argument else f'http://{argument}')
                try:
                    if parts.hostname in LOOPBACK and parts.port:
                        local = parts.port
                except ValueError:
                    pass
        if value is not None:
            if not value.isdigit():
                return None
            https = int(value)
    return (https, local) if local else None


def host():
    """This PC's tailnet name while Tailscale is connected, else None."""
    if not executable():
        return None
    state = json.loads(_run('status', '--json'))
    name = (state.get('Self') or {}).get('DNSName', '').rstrip('.')
    return name if state.get('BackendState') == 'Running' and name else None


def external_url(name, port):
    return _external_url(name, port)


def _all_web(serve):
    """Background and foreground `serve` entries; a pad's own `tailscale serve` component shows up as foreground."""
    web = dict(serve.get('Web') or {})
    tcp = set(serve.get('TCP') or {})
    for session in (serve.get('Foreground') or {}).values():
        web.update(session.get('Web') or {})
        tcp.update(session.get('TCP') or {})
    return web, tcp


def serve_local_ports(name, ports, serve):
    """Keep this engine's pad sessions in sync and leave existing Serve entries alone."""
    with _serve_lock:
        if serve.closed:
            return set()
        ports = set(ports)
        for port in serve.pad_ports - ports:
            serve._stop(port)
        serve.pad_ports.intersection_update(ports)
        web, tcp = _all_web(json.loads(_run('serve', 'status', '--json') or '{}'))
        ready = set()
        for port in sorted(ports):
            entry = web.get(f'{name}:{port}')
            if entry is not None:
                target = ((entry.get('Handlers') or {}).get('/') or {}).get('Proxy', '').rstrip('/')
                if target in _engine_targets(port):
                    ready.add(port)
                continue
            if str(port) in tcp:
                continue
            serve.start(name, port, port)
            serve.pad_ports.add(port)
            ready.add(port)
        return ready


def same_origin(url, scheme, host):
    """True when a request's scheme and Host header belong to the saved external address."""
    if not url:
        return False
    parts = urlsplit(url)
    return parts.scheme == scheme and parts.netloc.lower() == (host or '').lower()
