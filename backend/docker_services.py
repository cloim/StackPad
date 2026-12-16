"""Control existing local containers and Compose projects without invoking a shell or exposing inspect secrets."""
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator
from groups import PAD_COLORS


def container_name(value):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,254}', value):
        raise ValueError('도커 컨테이너 이름 또는 ID를 입력해 주세요.')
    return value


def compose_file_path(value):
    value = value.strip()
    if not value or any(c in value for c in ('\x00', '\n', '\r')):
        raise ValueError('존재하는 Docker Compose 파일(.yml, .yaml)의 전체 경로를 입력해 주세요.')
    path = Path(value)
    if not path.is_absolute() or not path.is_file() or path.suffix.lower() not in ('.yml', '.yaml'):
        raise ValueError('존재하는 Docker Compose 파일(.yml, .yaml)의 전체 경로를 입력해 주세요.')
    return str(path.resolve())


class DockerServiceInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['docker'] = 'docker'
    name: str = Field(min_length=1, max_length=40)
    container: str
    slot: int = Field(ge=0, le=15)
    padset_id: str = 'default'
    color: str = '#22c55e'
    autostart: bool = False

    @field_validator('container')
    @classmethod
    def target(cls, value):
        return container_name(value.strip())

    @field_validator('name')
    @classmethod
    def clean(cls, value):
        value = value.strip()
        if not value or any(c in value for c in ('\x00', '\n', '\r')):
            raise ValueError('서비스 이름을 한 줄로 입력해 주세요.')
        return value

    @field_validator('color')
    @classmethod
    def color_value(cls, value):
        if value not in PAD_COLORS:
            raise ValueError('제공된 패드 색상을 선택해 주세요.')
        return value


class ComposeServiceInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['compose'] = 'compose'
    name: str = Field(min_length=1, max_length=40)
    compose_file: str = Field(min_length=1, max_length=500)
    slot: int = Field(ge=0, le=15)
    padset_id: str = 'default'
    color: str = '#22c55e'
    autostart: bool = False

    @field_validator('compose_file')
    @classmethod
    def target(cls, value):
        return compose_file_path(value)

    @field_validator('name')
    @classmethod
    def clean(cls, value):
        value = value.strip()
        if not value or any(c in value for c in ('\x00', '\n', '\r')):
            raise ValueError('서비스 이름을 한 줄로 입력해 주세요.')
        return value

    @field_validator('color')
    @classmethod
    def color_value(cls, value):
        if value not in PAD_COLORS:
            raise ValueError('제공된 패드 색상을 선택해 주세요.')
        return value


class DockerCliError(ValueError):
    def __init__(self, message, stdout='', stderr=''):
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


def docker_cli(*args):
    try:
        result = subprocess.run(['docker', 'container', *args], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=25, encoding='utf-8', errors='replace',
                                creationflags=0x08000000 if os.name == 'nt' else 0)
    except FileNotFoundError:
        raise ValueError('Docker 설치와 PATH 설정을 확인해 주세요.') from None
    except subprocess.TimeoutExpired:
        raise ValueError('Docker 응답 시간이 초과되었습니다. 데몬 연결을 확인해 주세요.') from None
    if result.returncode:
        raise DockerCliError('Docker 데몬 연결과 컨테이너 상태를 확인해 주세요.', stdout=result.stdout, stderr=result.stderr)
    return result.stdout + (result.stderr if args[0] == 'logs' else '')


def compose_cli(*args, cwd=None, timeout=25, include_stderr=False):
    try:
        result = subprocess.run(['docker', 'compose', *args], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=timeout, encoding='utf-8', errors='replace',
                                cwd=cwd, creationflags=0x08000000 if os.name == 'nt' else 0)
    except FileNotFoundError:
        raise ValueError('Docker 설치와 PATH 설정을 확인해 주세요.') from None
    except subprocess.TimeoutExpired:
        raise ValueError('Docker 응답 시간이 초과되었습니다. 데몬 연결을 확인해 주세요.') from None
    if result.returncode:
        raise ValueError('Docker 데몬 연결과 Compose 프로젝트 상태를 확인해 주세요.')
    return result.stdout + (result.stderr if include_stderr else '')


def _parse_json_rows(output):
    text = (output or '').strip()
    if not text:
        return []
    if text.startswith('['):
        parsed = json.loads(text)
        return parsed if isinstance(parsed, list) else []
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        item = json.loads(line)
        if isinstance(item, list):
            rows.extend(item)
        elif isinstance(item, dict):
            rows.append(item)
    return rows


_UPTIME_UNITS = {
    'second': 1, 'seconds': 1,
    'minute': 60, 'minutes': 60,
    'hour': 3600, 'hours': 3600,
    'day': 86400, 'days': 86400,
    'week': 604800, 'weeks': 604800,
    'month': 2592000, 'months': 2592000,
    'year': 31536000, 'years': 31536000,
}
_UPTIME_RE = re.compile(r'^Up\s+(?:About\s+)?(?:(an?|less than a)\s+|(\d+)\s+)(seconds?|minutes?|hours?|days?|weeks?|months?|years?)', re.I)
_COMPOSE_TS = re.compile(r'^((?:[^|\r\n]+\|\s*)?)(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})) (.*)$', re.S)


def _estimate_uptime(status_text):
    if not status_text:
        return 0
    match = _UPTIME_RE.match(status_text.strip())
    if not match:
        return 0
    word, number, unit = match.groups()
    count = int(number) if number else (0 if (word or '').lower().startswith('less') else 1)
    return count * _UPTIME_UNITS.get(unit.lower(), 0)


_DOCKER_INSPECT_FORMAT = '{"id":{{json .Id}},"state":{{json .State}},"name":{{json .Name}},"ports":{{json .NetworkSettings.Ports}}}'
_DOCKER_UNREACHABLE_MESSAGE = 'Docker 데몬 연결과 컨테이너 상태를 확인해 주세요.'


def _unreachable_docker_state():
    return {'status': 'unreachable', 'active': False, 'pid': None, 'uptime': 0, 'message': _DOCKER_UNREACHABLE_MESSAGE}


def _docker_state_from_info(info):
    state = info['state']
    ports = []
    for exposed, bindings in (info['ports'] or {}).items():
        values = [binding['HostPort'] for binding in bindings] if bindings else [exposed.split('/')[0]]
        for value in values:
            label = value + ('/udp' if exposed.endswith('/udp') else '')
            if label not in ports:
                ports.append(label)
    active = bool(state.get('Running'))
    status = 'running' if active else 'error' if state.get('ExitCode', 0) or state.get('Dead') else 'stopped'
    # Docker keeps the last health result after a container exits, so it only counts while running.
    if active and (state.get('Paused') or state.get('Health', {}).get('Status') == 'unhealthy'):
        status = 'unhealthy'
    elif state.get('Restarting') or state.get('Health', {}).get('Status') == 'starting':
        status = 'starting'
    uptime = 0
    if active:
        try:
            uptime = max(0, int(datetime.now().timestamp() - datetime.fromisoformat(state['StartedAt'].replace('Z', '+00:00')).timestamp()))
        except (ValueError, KeyError):
            pass
    return {'status': status, 'active': active, 'pid': None, 'uptime': uptime, 'container_name': info['name'].lstrip('/'), 'container_ports': ports, 'message': '일시 정지된 컨테이너입니다.' if state.get('Paused') else '', 'error': state.get('Error', '')}


class DockerServices:
    def docker_containers(self):
        rows = [json.loads(line) for line in docker_cli('ls', '--all', '--no-trunc', '--format', '{{json .}}').splitlines() if line]
        return [{'id': r['ID'], 'name': r['Names'], 'image': r['Image'], 'status': r['Status']} for r in rows]

    def compose_projects(self):
        rows = _parse_json_rows(compose_cli('ls', '--all', '--format', 'json'))
        projects = []
        for row in rows:
            config_files = (row.get('ConfigFiles') or '').strip()
            candidates = [part.strip() for part in config_files.split(',') if part.strip()]
            primary = candidates[0] if candidates else ''
            if primary:
                try:
                    resolved = Path(primary)
                    if resolved.is_file():
                        primary = str(resolved.resolve())
                except OSError:
                    pass
            projects.append({
                'name': row.get('Name', ''),
                'status': row.get('Status', ''),
                'compose_file': primary,
                'config_files': config_files,
            })
        return [p for p in projects if p['compose_file']]

    def docker_state(self, service):
        try:
            info = json.loads(docker_cli('inspect', '--format', _DOCKER_INSPECT_FORMAT, container_name(service['container'])))
            return _docker_state_from_info(info)
        except (ValueError, KeyError, TypeError, AttributeError):
            return _unreachable_docker_state()

    def docker_states(self, services):
        if not services:
            return {}
        if len(services) == 1:
            service = services[0]
            return {service['id']: self.docker_state(service)}

        results = {}
        valid = []
        for service in services:
            try:
                target = container_name(service['container'])
            except ValueError:
                results[service['id']] = _unreachable_docker_state()
                continue
            valid.append((service, target))

        if not valid:
            return results

        targets = [target for _, target in valid]
        partial = False
        try:
            output = docker_cli('inspect', '--format', _DOCKER_INSPECT_FORMAT, *targets)
        except DockerCliError as error:
            output = error.stdout or ''
            partial = True
        except ValueError:
            output = ''
            partial = True

        try:
            rows = _parse_json_rows(output) if output.strip() else []
        except (ValueError, TypeError):
            rows = []

        by_id = {}
        by_name = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_id = (row.get('id') or '').strip()
            row_name = (row.get('name') or '').lstrip('/')
            if row_id:
                by_id[row_id] = row
            if row_name:
                by_name[row_name] = row

        positional_ok = (not partial) and (len(rows) == len(valid)) and not by_id
        for idx, (service, target) in enumerate(valid):
            info = by_id.get(target) or by_name.get(target)
            if info is None and len(target) >= 6:
                info = next((row for rid, row in by_id.items() if rid.startswith(target)), None)
            if info is None and positional_ok and isinstance(rows[idx], dict):
                info = rows[idx]
            if info is None:
                results[service['id']] = _unreachable_docker_state()
                continue
            try:
                results[service['id']] = _docker_state_from_info(info)
            except (ValueError, KeyError, TypeError, AttributeError):
                results[service['id']] = _unreachable_docker_state()

        return results

    def compose_state(self, service):
        raw_file = (service.get('compose_file') or '').strip()
        path = Path(raw_file) if raw_file else None
        fallback_project = path.parent.name if path else ''
        if not path or not path.is_file():
            return {
                'status': 'unreachable', 'active': False, 'pid': None, 'uptime': 0,
                'compose_project': fallback_project, 'compose_services': [],
                'compose_running': 0, 'compose_total': 0, 'container_ports': [],
                'message': 'Compose 파일을 찾을 수 없습니다.', 'error': '',
            }
        try:
            rows = _parse_json_rows(compose_cli('-f', str(path), 'ps', '--all', '--format', 'json', cwd=str(path.parent)))
            project = next((r.get('Project') for r in rows if r.get('Project')), fallback_project)
            ports = []
            services_info = []
            running_rows = []
            any_paused = False
            any_unhealthy = False
            any_starting = False
            any_failed = False
            for row in rows:
                state = (row.get('State') or '').lower()
                health = (row.get('Health') or '').lower()
                running = state == 'running'
                if running:
                    running_rows.append(row)
                if state == 'paused':
                    any_paused = True
                if running and health == 'unhealthy':
                    any_unhealthy = True
                if state == 'restarting' or (running and health == 'starting'):
                    any_starting = True
                if not running and state in ('dead', 'exited') and bool(row.get('ExitCode', 0)):
                    any_failed = True
                for pub in (row.get('Publishers') or []):
                    if not isinstance(pub, dict):
                        continue
                    published = pub.get('PublishedPort')
                    if not published:
                        continue
                    proto = (pub.get('Protocol') or '').lower()
                    label = f'{published}' + ('/udp' if proto == 'udp' else '')
                    if label not in ports:
                        ports.append(label)
                services_info.append({
                    'id': row.get('ID', ''),
                    'name': row.get('Name') or row.get('Names') or '',
                    'service': row.get('Service', ''),
                    'state': state,
                    'health': health,
                    'status': row.get('Status', ''),
                })
            running_count = len(running_rows)
            total_count = len(rows)
            active = running_count > 0
            if total_count == 0:
                status = 'stopped'
            elif running_count == 0:
                if any_starting:
                    status = 'starting'
                elif any_failed:
                    status = 'error'
                else:
                    status = 'stopped'
            else:
                if any_unhealthy or any_paused:
                    status = 'unhealthy'
                elif any_starting:
                    status = 'starting'
                elif running_count < total_count:
                    status = 'unhealthy' if any_failed else 'partial'
                else:
                    status = 'running'
            uptime = max((_estimate_uptime(r.get('Status', '')) for r in running_rows), default=0)
            return {
                'status': status, 'active': active, 'pid': None, 'uptime': uptime,
                'compose_project': project, 'compose_services': services_info,
                'compose_running': running_count, 'compose_total': total_count,
                'container_ports': ports,
                'message': '일시 정지된 컨테이너가 있습니다.' if any_paused else '',
                'error': '',
            }
        except (ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError, OSError):
            return {
                'status': 'unreachable', 'active': False, 'pid': None, 'uptime': 0,
                'compose_project': fallback_project, 'compose_services': [],
                'compose_running': 0, 'compose_total': 0, 'container_ports': [],
                'message': 'Docker 데몬 연결과 Compose 프로젝트 상태를 확인해 주세요.', 'error': '',
            }

    def compose_logs_offset(self, service, file=None, offset=None):
        key = service.get('compose_file') or ''
        path = Path(key) if key else None
        if not path or not path.is_file():
            return {'text': '', 'file': key, 'offset': '', 'reset': True}
        initial = file != key or not offset
        try:
            if initial:
                output = compose_cli('-f', str(path), 'logs', '--no-color', '--timestamps', '--tail', '300',
                                     cwd=str(path.parent), include_stderr=True)
            else:
                output = compose_cli('-f', str(path), 'logs', '--no-color', '--timestamps', '--since', str(offset),
                                     cwd=str(path.parent), include_stderr=True)
        except Exception:
            output = ''
        clean_lines = []
        last_ts = '' if initial else str(offset)
        for line in output.splitlines(keepends=True):
            match = _COMPOSE_TS.match(line)
            if match:
                prefix, ts, content = match.groups()
                if initial or ts > str(offset):
                    if ts > last_ts:
                        last_ts = ts
                    clean_lines.append(f'{prefix}{content}')
            else:
                clean_lines.append(line)
        text = ''.join(clean_lines)
        if initial:
            return {'text': text[-48000:], 'file': key, 'offset': last_ts, 'reset': True}
        return {'text': text, 'file': key, 'offset': last_ts, 'reset': False}

    def docker_action(self, service_id, action):
        with self.lock:
            self.check_group_busy(service_id)
            service = dict(self.service(service_id))
            if service_id in self.docker_busy:
                raise ValueError('컨테이너 작업을 완료한 뒤 다시 시도해 주세요.')
            if action == 'stop' and not self.member_group(service_id):
                self.set_pad_desired(service_id, 'stopped')
            self.docker_busy.add(service_id)
        try:
            docker_cli(action, container_name(service['container']))
            sample = self.docker_state(service)
            if sample['status'] == 'unreachable' or (action == 'start' and not sample['active']) or (action == 'stop' and sample['active']):
                raise ValueError('컨테이너 실행 결과를 확인해 주세요.')
            with self.lock:
                self.samples[service_id] = sample
                self._docker_fail_count = 0
                if action == 'start' and service_id not in self.group_operations:
                    self.set_pad_desired(self.pad_id_for(service_id), 'running')
        finally:
            with self.lock:
                self.docker_busy.discard(service_id)
            if hasattr(self, 'notify_services'):
                self.notify_services()

    def compose_action(self, service_id, action):
        with self.lock:
            self.check_group_busy(service_id)
            service = dict(self.service(service_id))
            if service_id in self.docker_busy:
                raise ValueError('컨테이너 작업을 완료한 뒤 다시 시도해 주세요.')
            if action == 'stop' and not self.member_group(service_id):
                self.set_pad_desired(service_id, 'stopped')
            self.docker_busy.add(service_id)
        try:
            path = Path(compose_file_path(service['compose_file']))
            if action == 'start':
                compose_cli('-f', str(path), 'up', '-d', cwd=str(path.parent), timeout=120)
            else:
                compose_cli('-f', str(path), 'stop', cwd=str(path.parent), timeout=60)
            sample = self.compose_state(service)
            if sample['status'] == 'unreachable' or (action == 'start' and not sample['active']) or (action == 'stop' and sample['active']):
                raise ValueError('Compose 실행 결과를 확인해 주세요.')
            with self.lock:
                self.samples[service_id] = sample
                self._docker_fail_count = 0
                if action == 'start' and service_id not in self.group_operations:
                    self.set_pad_desired(self.pad_id_for(service_id), 'running')
        finally:
            with self.lock:
                self.docker_busy.discard(service_id)
            if hasattr(self, 'notify_services'):
                self.notify_services()
