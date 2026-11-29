"""Read CLI usage, renewing expired Codex credentials when needed."""
import copy
import json
import math
import os
import shutil
import ssl
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import truststore

_cache = {}
# Last successful answer per (home, provider id); a failed refresh shows it instead of an error.
_last_good = {}
_cache_lock = threading.Lock()
_agy_lock = threading.Lock()
_codex_lock = threading.Lock()
_agy_last_attempt = {}
AGY_RETRY_INTERVAL = 120
CACHE_SECONDS = 60
MIN_REFRESH_INTERVAL = 10
STALE_SECONDS = 600
API_TIMEOUT_SECONDS = 4
_ssl_context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def _utc(value=None):
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return parsed.replace(tzinfo=timezone.utc).isoformat() if parsed.tzinfo is None else parsed.astimezone(timezone.utc).isoformat()


def _result(provider, name, status='ok', message=None):
    return dict(id=provider, name=name, status=status, plan=None, windows=[], message=message, fetched_at=_utc())


def _window(key, label, percent, resets_at):
    percent = float(percent)
    if not math.isfinite(percent):
        raise ValueError('invalid utilization')
    return dict(key=key, label=label, used_percent=max(0.0, min(100.0, percent)), resets_at=_utc(resets_at) if resets_at is not None else None)


def _home(home):
    return Path(home or os.environ.get('STACKPAD_USAGE_HOME') or Path.home())


def _dir(home, folder, default):
    return Path(folder) if folder else _home(home) / default


def _fetch(provider, name, directory, filename, read_token, url, headers, map_response):
    result = _result(provider, name)
    try:
        credentials = json.loads((directory / filename).read_text(encoding='utf-8'))
        token, extra_headers, expires_at, plan = read_token(credentials)
        if not token or (expires_at is not None and float(expires_at) <= time.time() * 1000):
            return _result(provider, name, 'login_required', 'CLI 사용 시 갱신' if token else 'CLI 로그인 필요')
        request = Request(url, headers={**headers, **extra_headers, 'Authorization': 'Bearer ' + token})
        with urlopen(request, timeout=API_TIMEOUT_SECONDS, context=_ssl_context) as response:
            data = json.load(response)
        result['plan'], result['windows'] = map_response(data, plan)
    except FileNotFoundError:
        return _result(provider, name, 'login_required', 'CLI 로그인 필요')
    except HTTPError as error:
        if error.code in (401, 403):
            return _result(provider, name, 'login_required', 'CLI 사용 시 갱신')
        result.update(status='error', message='사용량 조회 실패')
    except URLError as error:
        if isinstance(error.reason, ssl.SSLCertVerificationError):
            result.update(status='error', message='보안 인증서 확인 실패')
        else:
            result.update(status='error', message='사용량 조회 실패')
    except Exception:
        # Never expose credentials, provider response bodies or exception text.
        result.update(status='error', message='사용량 조회 실패')
    result['fetched_at'] = _utc()
    return result


def collect_claude_usage(home=None, folder=None, **kwargs):
    def credentials(data):
        oauth = data.get('claudeAiOauth', {})
        return oauth.get('accessToken'), {}, oauth.get('expiresAt'), oauth.get('subscriptionType')

    def windows(data, plan):
        return plan, [_window(key, label, data[source]['utilization'], data[source].get('resets_at'))
                      for source, key, label in [('five_hour', 'five_hour', '5h'), ('seven_day', 'weekly', 'w')]]

    return _fetch('claude', 'Claude', _dir(home, folder, '.claude'), '.credentials.json', credentials,
                  'https://api.anthropic.com/api/oauth/usage', {'anthropic-beta': 'oauth-2025-04-20'}, windows)


def _refresh_codex_auth(directory, rejected_token):
    """Rotate Codex tokens without replacing credentials changed by the CLI."""
    path = (directory / 'auth.json').resolve()
    temporary = None
    try:
        original = path.read_bytes()
        data = json.loads(original)
        tokens = data.get('tokens') or {}
        if tokens.get('access_token') != rejected_token:
            return True
        if not rejected_token or not tokens.get('refresh_token') or not tokens.get('account_id'):
            return False
        metadata = path.stat()
        if metadata.st_nlink != 1 or not metadata.st_mode & stat.S_IWUSR:
            return False
        request = Request('https://auth.openai.com/oauth/token', data=json.dumps({
            'client_id': 'app_EMoamEEZ73f0CkXaXp7hrann',
            'grant_type': 'refresh_token',
            'refresh_token': tokens['refresh_token'],
        }).encode(), headers={'Content-Type': 'application/json', 'User-Agent': 'codex-cli'})
        try:
            with urlopen(request, timeout=API_TIMEOUT_SECONDS, context=_ssl_context) as response:
                renewed = json.load(response)
        except HTTPError:
            # Another CLI may have rotated the same refresh token while this request was in flight.
            if path.read_bytes() != original:
                return True
            raise
        if not isinstance(renewed, dict) or not isinstance(renewed.get('access_token'), str) or not renewed['access_token']:
            raise ValueError('Invalid OAuth response')
        for key in ('access_token', 'refresh_token', 'id_token'):
            if key in renewed:
                if not isinstance(renewed[key], str) or not renewed[key]:
                    raise ValueError('Invalid OAuth response')
                tokens[key] = renewed[key]
        # Native Codex uses last_refresh and the JWT expiry, not this optional millisecond field.
        tokens.pop('expiresAt', None)
        data['last_refresh'] = _utc()
        descriptor, temporary = tempfile.mkstemp(prefix='.auth-', suffix='.tmp', dir=path.parent)
        with os.fdopen(descriptor, 'wb') as output:
            os.chmod(temporary, stat.S_IMODE(metadata.st_mode))
            output.write((json.dumps(data, indent=2) + '\n').encode())
            output.flush()
            os.fsync(output.fileno())
        if path.read_bytes() != original:
            return True
        os.replace(temporary, path)
        return True
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def collect_codex_usage(home=None, folder=None, **kwargs):
    rejected_token = None

    def credentials(data):
        nonlocal rejected_token
        tokens = data.get('tokens', {})
        account_id = tokens.get('account_id')
        rejected_token = tokens.get('access_token')
        return tokens.get('access_token') if account_id else None, {'ChatGPT-Account-Id': account_id or ''}, tokens.get('expiresAt'), None

    def windows(data, plan):
        result = []
        rate_limit = data.get('rate_limit') or {}
        for source in ('primary_window', 'secondary_window'):
            window = rate_limit.get(source)
            if window is None:
                continue
            seconds = window['limit_window_seconds']
            key, label = {18000: ('five_hour', '5h'), 604800: ('weekly', 'w')}.get(seconds, (source, f'{seconds // 3600}h'))
            result.append(_window(key, label, window['used_percent'], window.get('reset_at')))
        return data.get('plan_type'), result

    directory = _dir(home, folder, '.codex')
    with _codex_lock:
        result = _fetch('codex', 'Codex', directory, 'auth.json', credentials,
                        'https://chatgpt.com/backend-api/wham/usage', {'User-Agent': 'codex-cli'}, windows)
        if result['status'] != 'login_required' or not rejected_token:
            return result
        try:
            if not _refresh_codex_auth(directory, rejected_token):
                return result
        except HTTPError as error:
            if error.code in (400, 401, 403):
                return result
            return _result('codex', 'Codex', 'error', '사용량 조회 실패')
        except Exception:
            return _result('codex', 'Codex', 'error', '사용량 조회 실패')
        return _fetch('codex', 'Codex', directory, 'auth.json', credentials,
                      'https://chatgpt.com/backend-api/wham/usage', {'User-Agent': 'codex-cli'}, windows)


def _find_agy():
    path = shutil.which('agy') or shutil.which('agy.exe')
    if path:
        return path
    local_app_data = os.environ.get('LOCALAPPDATA')
    if local_app_data:
        candidate = Path(local_app_data) / 'agy' / 'bin' / 'agy.exe'
        if candidate.is_file():
            return str(candidate)
    return None


def _parse_agy_buckets(data):
    if not isinstance(data, dict):
        return {}
    buckets = {}
    groups = data.get('command', {}).get('data', {}).get('groups')
    if not groups and 'data' in data and isinstance(data['data'], dict):
        groups = data['data'].get('groups')
    if not groups and 'groups' in data and isinstance(data['groups'], list):
        groups = data['groups']
    if isinstance(groups, list):
        for group in groups:
            if isinstance(group, dict):
                for bucket in group.get('buckets', []):
                    if isinstance(bucket, dict) and 'id' in bucket:
                        buckets[bucket['id']] = bucket
    if not buckets and 'buckets' in data:
        raw = data['buckets']
        if isinstance(raw, list):
            for bucket in raw:
                if isinstance(bucket, dict) and 'id' in bucket:
                    buckets[bucket['id']] = bucket
        elif isinstance(raw, dict):
            buckets = raw
    return buckets


def _refresh_antigravity_snapshot(directory, force=False):
    now = time.monotonic()
    key = str(directory)
    with _agy_lock:
        if not force and now - _agy_last_attempt.get(key, 0) < AGY_RETRY_INTERVAL:
            return False
        _agy_last_attempt[key] = now

    agy_bin = _find_agy()
    if not agy_bin:
        return False

    try:
        res = subprocess.run(
            [agy_bin, '--print', '/usage', '--output-format', 'json'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=0x08000000 if os.name == 'nt' else 0,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return False
        data = json.loads(res.stdout)
        buckets = _parse_agy_buckets(data)
        if not buckets:
            return False
        target = directory / 'usage-snapshot.json'
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix('.tmp')
        payload = {'captured_at': datetime.now(timezone.utc).isoformat(), 'quota': buckets}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, target)
        return True
    except Exception:
        return False


def collect_antigravity_usage(home=None, folder=None, refresh=False, **kwargs):
    providers = [_result('antigravity-gemini', 'AG Gemini'), _result('antigravity-3p', 'AG Claude/GPT')]
    directory = _dir(home, folder, '.gemini/antigravity-cli')
    snapshot_file = directory / 'usage-snapshot.json'

    if not snapshot_file.is_file() or refresh:
        _refresh_antigravity_snapshot(directory, force=refresh)

    try:
        snapshot = json.loads(snapshot_file.read_text(encoding='utf-8'))
        captured_at = _utc(snapshot['captured_at'])
        elapsed = datetime.now(timezone.utc).timestamp() - datetime.fromisoformat(captured_at).timestamp()

        if elapsed > 600:
            threading.Thread(target=_refresh_antigravity_snapshot, args=(directory,), daemon=True).start()

        quota = snapshot['quota']
        for provider, prefix in zip(providers, ('gemini', '3p')):
            for suffix, key, label in (('5h', 'five_hour', '5h'), ('weekly', 'weekly', 'w')):
                bucket = quota.get(f'{prefix}-{suffix}')
                if not isinstance(bucket, dict) or 'remaining_fraction' not in bucket:
                    continue
                reset = next((bucket[field] for field in ('reset_time', 'resetTime', 'reset_at') if bucket.get(field) is not None), None)
                window = _window(key, label, (1 - float(bucket['remaining_fraction'])) * 100, reset)
                if window['resets_at'] and datetime.fromisoformat(window['resets_at']).timestamp() <= time.time():
                    window['used_percent'] = 0.0
                provider['windows'].append(window)
            if not provider['windows']:
                provider.update(status='unavailable', message='Antigravity 실행 후 표시')
            if elapsed > 600:
                provider['stale_minutes'] = int(elapsed // 60)
    except FileNotFoundError:
        for provider in providers:
            provider.update(status='unavailable', message='Antigravity 실행 후 표시')
    except Exception:
        for provider in providers:
            provider.update(status='error', message='사용량 조회 실패', windows=[])
    return providers


def _keep_last_good(home, provider):
    """Provider APIs such as Claude's answer 429 to frequent calls; a transient error keeps the numbers already shown."""
    key = (home, provider['id'])
    if provider['status'] == 'ok':
        _last_good[key] = copy.deepcopy(provider)
        return provider
    previous = _last_good.get(key)
    if provider['status'] != 'error' or previous is None:
        return provider
    kept = copy.deepcopy(previous)
    elapsed = datetime.now(timezone.utc).timestamp() - datetime.fromisoformat(kept['fetched_at']).timestamp()
    if elapsed > STALE_SECONDS:
        kept['stale_minutes'] = max(kept.get('stale_minutes') or 0, int(elapsed // 60))
    return kept


COLLECTORS = {'claude': collect_claude_usage, 'codex': collect_codex_usage, 'antigravity': collect_antigravity_usage}


DEFAULT_DIRS = {'claude': '.claude', 'codex': '.codex', 'antigravity': '.gemini/antigravity-cli'}


def _dirs_for(home, dirs):
    """CLI config folder per CLI: home argument or STACKPAD_USAGE_HOME (default subfolders) > dirs[cli] > user home subfolder.
    Invalid entries are ignored."""
    override = home or os.environ.get('STACKPAD_USAGE_HOME')
    configured = {}
    if not override and isinstance(dirs, dict):
        for name, value in dirs.items():
            if name in COLLECTORS and isinstance(value, str) and value.strip():
                try:
                    configured[name] = Path(os.path.expanduser(os.path.expandvars(value.strip()))).resolve()
                except (OSError, ValueError, RuntimeError):
                    pass
    base = Path(override).resolve() if override else Path.home().resolve()
    return {name: configured.get(name, base / DEFAULT_DIRS[name]) for name in COLLECTORS}


def collect_usage(home=None, refresh=False, enabled=None, dirs=None):
    """Return isolated snapshots of the enabled CLIs; concurrent requests share one collection."""
    resolved = _dirs_for(home, dirs)
    names = tuple(name for name in COLLECTORS if enabled is None or name in enabled)
    if not names:
        return []
    key = (tuple((name, resolved[name]) for name in COLLECTORS), names)
    # perf_counter: Windows monotonic ticks every 15 ms, which made a refresh look like a concurrent request.
    requested_at = time.perf_counter()
    with _cache_lock:
        cached = _cache.get(key)
        if cached and ((not refresh and requested_at - cached[0] < CACHE_SECONDS) or (refresh and requested_at - cached[0] < MIN_REFRESH_INTERVAL) or cached[0] >= requested_at):
            return copy.deepcopy(cached[1])
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda name: COLLECTORS[name](folder=resolved[name], refresh=refresh), names))
        providers = [_keep_last_good(resolved[name], provider)
                     for name, result in zip(names, results) for provider in (result if isinstance(result, list) else [result])]
        _cache[key] = (time.perf_counter(), providers)
        return copy.deepcopy(providers)
