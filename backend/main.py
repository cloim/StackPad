import argparse
import asyncio
import contextlib
import functools
import gzip
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import time
from collections import defaultdict, deque
from typing import Literal
from pathlib import Path, PurePosixPath

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect
from urllib.parse import urlencode
import httpx
from pydantic import BaseModel, Field

from atomic_file import write_text
from engine import AnyServiceInput, Engine, vscode_path
from remote import RemoteSpec, ssh_hosts
import recommend
import cli
from usage import collect_usage
from groups import GroupInput, PadInput
from padsets import PadsetInput, PadsetWidgetInput
from scenes import SceneInput
from schedules import ScheduleInput
from folder_picker import select_folder
from storage_location import StorageLocation, resolve_data_dir
from session_store import SessionStore
from google_auth import GoogleAuth, CALLBACK_PATH, FLOW_TTL
import tailscale
from widget_tokens import WidgetTokens
from i18n import request_lang, translate, translate_payload
from system_metrics import SystemMetrics


# Keep in step with package.json; tests/test_version.py checks it.
VERSION = '1.1.59'
TAILSCALE_CHECK_SECONDS = 60
COMPRESSED_TYPES = {'.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.svg': 'image/svg+xml', '.webmanifest': 'application/manifest+json'}


@functools.lru_cache(maxsize=64)
def gzipped(path, modified, size):
    return gzip.compress(Path(path).read_bytes(), 6)


def web_file(request, target):
    """A file of the built screen, compressed for phones on a tailnet; this PC reads it faster uncompressed."""
    media_type = COMPRESSED_TYPES.get(target.suffix.lower())
    info = target.stat()
    if not media_type or info.st_size < 1024:
        return FileResponse(target)
    headers = {'Vary': 'Accept-Encoding'}
    if not request.headers.get('x-forwarded-for') or 'gzip' not in request.headers.get('accept-encoding', '').lower():
        return FileResponse(target, headers=headers)
    return Response(gzipped(str(target), info.st_mtime_ns, info.st_size), media_type=media_type, headers={**headers, 'Content-Encoding': 'gzip'})


class AccessLogFilter(logging.Filter):
    """Keep changes and failures in the engine log. Screens poll every few seconds, and queries can hold sign-in codes."""

    def filter(self, record):
        if not isinstance(record.args, tuple) or len(record.args) != 5:
            return True
        client, method, path, version, status = record.args
        if method in ('GET', 'HEAD') and status < 400:
            return False
        record.args = (client, method, str(path).partition('?')[0], version, status)
        return True


def create_app(data_dir, web_dir, desktop_exe=None, location_file=None, control_token=None, engine_port=None, session_lookup=None, resumed=False):
    engine = Engine(data_dir, desktop_exe)
    system_metrics = SystemMetrics()
    sessions = SessionStore(data_dir)
    google = GoogleAuth(engine)
    widget_tokens = WidgetTokens(lambda: engine.data_dir, lambda email: not google.owner or email in google.accounts())
    storage_location = StorageLocation(engine, sessions, location_file or Path(data_dir) / 'storage-location.json', widget_tokens)
    engine.bootstrap_dir = storage_location.pointer.parent
    attempts = defaultdict(deque)
    SESSION_COOKIE, STATE_COOKIE, SESSION_HEADER = 'stackpad_session', 'stackpad_oauth', 'x-stackpad-session'
    HANDOFF_TTL = 60
    handoff_codes = {}
    auth_lock = threading.RLock()
    serve = tailscale.ServeProcesses()
    used_control_proofs = {}
    lookup_session = session_lookup or sessions.get

    @contextlib.asynccontextmanager
    async def lifespan(app):
        engine.monitor.start()
        engine.remote_monitor.start()
        def boot():
            if resumed:
                return  # The pads kept running without the engine; those stopped by then were stopped on purpose.
            grouped = {sid for group in engine.config.get('groups', []) for sid in group['member_ids']}
            for group in list(engine.config.get('groups', [])):
                if group['autostart']:
                    try:
                        engine.group_action(group['id'], 'start', skip_remote=True)
                    except Exception as error:
                        logging.error('Group startup failed: %s', error)
            for service in list(engine.config['services']):
                if service['id'] not in grouped and service['autostart'] and not engine.is_remote_service(service) and not engine.active(service['id']):
                    try:
                        engine.start(service['id'])
                    except Exception as error:
                        with engine.lock:
                            service['error'] = str(error)
                            engine.save()
        threading.Thread(target=boot, daemon=True).start()
        if engine_port:
            threading.Thread(target=watch_tailscale, daemon=True).start()
        yield
        engine.closed.set()
        engine.wake.set()
        serve.close()
        system_metrics.close()

    def watch_tailscale():
        """Reinstalling or resetting Tailscale drops serve entries, which cuts paired phones off from the saved address."""
        reported = None
        while True:
            try:
                if tailscale.restore(engine_port, google.external_url, serve):
                    logging.warning('Restored tailscale serve for %s', google.external_url)
                reported = None
            except Exception as error:
                if str(error) != reported:
                    logging.warning('Tailscale serve check failed: %s', error)
                    reported = str(error)
            sync_tailnet_domains()
            if engine.closed.wait(TAILSCALE_CHECK_SECONDS):
                return

    def sync_tailnet_domains():
        try:
            engine.sync_tailnet_domains(serve)
        except Exception as error:
            logging.warning('Tailscale pad address check failed: %s', error)

    def sync_tailnet_domains_soon():
        # `tailscale serve` can take seconds, so the saved pad is answered first and its address follows.
        # Only the installed engine (started with its port) touches this PC's Tailscale settings.
        if engine_port:
            threading.Thread(target=sync_tailnet_domains, daemon=True).start()

    app = FastAPI(title='StackPad', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    app.state.storage_location = storage_location
    app.state.sessions = sessions
    app.state.google = google

    class GuardsMiddleware:
        def __init__(self, inner):
            self.app = inner

        async def __call__(self, scope, receive, send):
            if scope['type'] != 'http':
                return await self.app(scope, receive, send)

            request = Request(scope, receive)
            path = scope.get('path', '')
            lang = request_lang(request.headers)
            # Enforce the byte limit before FastAPI buffers or decodes the body.
            body_limit = 4096 if path in ('/api/pairing/claim', '/api/auth/exchange') else 8 * 1024 * 1024
            body_error = translate('요청 본문이 너무 큽니다.', lang)
            declared = request.headers.get('content-length', '')
            if declared.isascii() and declared.isdecimal() and (len(declared) > 8 or int(declared) > body_limit):
                return await JSONResponse({'detail': body_error}, status_code=413)(scope, receive, send)
            received = 0

            async def bounded_receive():
                nonlocal received
                message = await receive()
                if message['type'] == 'http.request':
                    received += len(message.get('body', b''))
                    if received > body_limit:
                        raise HTTPException(413, '요청 본문이 너무 큽니다.')
                return message

            next_message = bounded_receive
            proof = request.headers.get('x-stackpad-control', '')
            parts = re.fullmatch(r'([0-9]{1,12}):([a-f0-9-]{1,128}):([a-f0-9]{64})', proof)
            if control_token and parts and is_local(request):
                try:
                    body = await Request(scope, bounded_receive).body()
                except HTTPException as error:
                    return await JSONResponse({'detail': body_error}, status_code=error.status_code)(scope, receive, send)
                except ClientDisconnect:
                    return
                stamp, nonce, digest = parts.groups()
                target = scope.get('raw_path', path.encode('utf-8'))
                if scope.get('query_string'):
                    target += b'?' + scope['query_string']
                message = b'\n'.join((b'stackpad-control-v1', stamp.encode('ascii'), nonce.encode('ascii'),
                                      request.method.encode('ascii'), target, body))
                if abs(time.time() - int(stamp)) <= 30 and hmac.compare_digest(
                    hmac.new(control_token.encode('utf-8'), message, hashlib.sha256).hexdigest(), digest
                ):
                    with auth_lock:
                        now = time.monotonic()
                        expired = [key for key, deadline in used_control_proofs.items() if deadline < now]
                        for key in expired:
                            del used_control_proofs[key]
                        if nonce not in used_control_proofs:
                            used_control_proofs[nonce] = now + 61
                            request.state.desktop_control = True

                replayed = False
                async def receive_after_proof():
                    nonlocal replayed
                    if replayed:
                        return await bounded_receive()
                    replayed = True
                    return {'type': 'http.request', 'body': body, 'more_body': False}

                next_message = receive_after_proof

            if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
                origin = request.headers.get('origin', '')
                expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
                native_app = not origin and request.headers.get('x-stackpad-client') == 'android'
                desktop_tray = has_control_token(request)
                if origin != expected and not native_app and not desktop_tray:
                    resp = JSONResponse({'detail': translate('같은 앱 화면에서 요청해 주세요.', request_lang(request.headers))}, status_code=403)
                    return await resp(scope, receive, send)

            is_events = scope.get('path') == '/api/events'
            allow_ipc = is_local(request) or tailscale.same_origin(google.external_url, request.url.scheme, request.headers.get('host'))
            connects = "'self' http://ipc.localhost" if allow_ipc else "'self'"
            policy = (f"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src {connects}; "
                      "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")

            if is_events:
                async def send_wrapper(message):
                    if message['type'] == 'http.response.start':
                        headers = MutableHeaders(scope=message)
                        headers['x-content-type-options'] = 'nosniff'
                        headers['x-frame-options'] = 'DENY'
                        headers['referrer-policy'] = 'no-referrer'
                        headers['content-security-policy'] = policy
                        headers['cache-control'] = 'no-cache'
                        headers['x-accel-buffering'] = 'no'
                    await send(message)
                return await self.app(scope, next_message, send_wrapper)

            response_status = 200
            response_headers = None
            response_body = []
            started = False

            async def send_wrapper(message):
                nonlocal response_status, response_headers, response_body, started
                if message['type'] == 'http.response.start':
                    response_status = message['status']
                    response_headers = MutableHeaders(scope=message)
                    response_headers['x-content-type-options'] = 'nosniff'
                    response_headers['x-frame-options'] = 'DENY'
                    response_headers['referrer-policy'] = 'no-referrer'
                    response_headers['content-security-policy'] = policy
                    # Built files under /assets carry a content hash in their name, so a new version always has a new address.
                    cache = 'no-store' if path.startswith('/api') else 'public, max-age=31536000, immutable' if path.startswith('/assets/') and response_status == 200 else 'no-cache'
                    response_headers['cache-control'] = cache
                elif message['type'] == 'http.response.body':
                    content_type = response_headers.get('content-type', '') if response_headers else ''
                    if lang != 'ko' and content_type.startswith('application/json'):
                        response_body.append(message.get('body', b''))
                        if not message.get('more_body', False):
                            full = b''.join(response_body)
                            try:
                                translated = translate_payload(json.loads(full), lang)
                                new_body = json.dumps(translated, ensure_ascii=False).encode('utf-8')
                            except Exception:
                                new_body = full
                            response_headers['content-length'] = str(len(new_body))
                            await send({'type': 'http.response.start', 'status': response_status, 'headers': response_headers.raw})
                            await send({'type': 'http.response.body', 'body': new_body, 'more_body': False})
                    else:
                        if not started:
                            started = True
                            await send({'type': 'http.response.start', 'status': response_status, 'headers': response_headers.raw})
                        await send(message)

            await self.app(scope, next_message, send_wrapper)

    app.add_middleware(GuardsMiddleware)

    for exception_type, status_code in ((ValueError, 409), (KeyError, 404), (RuntimeError, 500)):
        async def handler(request, error, code=status_code):
            return JSONResponse({'detail': str(error).strip("'")}, status_code=code)
        app.add_exception_handler(exception_type, handler)

    def session_credential(request):
        return request.headers.get(SESSION_HEADER)

    def current_record(credential):
        record = lookup_session(credential)
        if record and (not google.owner or record['email'] in google.accounts()):
            return record
        return None

    def current_session(request):
        return current_record(session_credential(request))

    def authenticated(request: Request):
        record = current_session(request)
        if record:
            return record
        raise HTTPException(401, '로그인해 주세요.')

    def is_local(request):
        if not request.client:
            return False
        host = request.client.host
        # Tailscale keeps the original Host and adds X-Forwarded-For, so proxied requests never pass as this PC.
        return (host in ('127.0.0.1', '::1') and request.url.hostname in ('localhost', '127.0.0.1', '::1')
                and not request.headers.get('x-forwarded-for') and not tailscale.same_origin(google.external_url, request.url.scheme, request.headers.get('host')))

    def has_control_token(request):
        return getattr(request.state, 'desktop_control', False)

    def local_only(request: Request):
        if not is_local(request):
            raise HTTPException(403, 'StackPad가 실행 중인 PC에서 설정해 주세요.')

    def desktop_control(request: Request):
        local_only(request)
        if not has_control_token(request):
            raise HTTPException(403, '이 PC의 StackPad 앱에서 요청해 주세요.')

    def setup_access(request: Request):
        # Before the owner signs in, this PC's desktop app may configure sign-in without a session.
        local_only(request)
        if google.owner:
            if not current_session(request):
                raise HTTPException(401, '로그인해 주세요.')
        elif control_token and not has_control_token(request):
            raise HTTPException(403, '이 PC의 StackPad 앱에서 요청해 주세요.')

    def limit(request, name, per_client=10, overall=50):
        # Also cap globally for non-local callers to bound work when proxy source identities vary.
        now = time.time()
        client_host = request.client.host if request.client else '127.0.0.1'
        keys = [(f'{name}:{client_host}', per_client)]
        if not is_local(request):
            keys.insert(0, (f'{name}:global', overall))
        with auth_lock:
            if len(attempts) > 1000:
                for key in [key for key, queue in attempts.items() if not queue or queue[-1] < now - 300]:
                    del attempts[key]
            queues = []
            for key, cap in keys:
                queue = attempts[key]
                while queue and queue[0] < now - 300:
                    queue.popleft()
                if len(queue) >= cap:
                    raise HTTPException(429, '잠시 후 다시 시도해 주세요.')
                queues.append(queue)
            for queue in queues:
                queue.append(now)

    def session_response(request, email, kind='browser', name='', body=None, redirect=None):
        token = secrets.token_urlsafe(32)
        sessions.create(token, email, kind, name)
        if redirect:
            code = secrets.token_urlsafe(24)
            now = time.time()
            with auth_lock:
                for key in [k for k, (_, ts) in handoff_codes.items() if now - ts >= HANDOFF_TTL]:
                    handoff_codes.pop(key, None)
                handoff_codes[code] = (token, now)
            sep = '&' if '#' in redirect else '#'
            response = RedirectResponse(f'{redirect}{sep}session_code={code}', status_code=303)
        else:
            payload = dict(body or {'ok': True})
            payload['session'] = token
            response = JSONResponse(payload)
        # Clear any legacy host-scoped session cookie so browsers never send it to pad ports.
        response.delete_cookie(SESSION_COOKIE, path='/api')
        response.delete_cookie(SESSION_COOKIE, path='/')
        return response

    def redirect_uri(request):
        if is_local(request):
            return f'http://127.0.0.1:{engine_port or request.url.port or 80}{CALLBACK_PATH}'
        if tailscale.same_origin(google.external_url, request.url.scheme, request.headers.get('host')):
            return google.external_url + CALLBACK_PATH
        raise HTTPException(403, '설정된 외부 주소로 접속해 주세요.')

    def message_page(request, title, message, status_code=200):
        lang = request_lang(request.headers)
        title, message = translate(title, lang), translate(message, lang)
        page = (f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<title>StackPad</title></head><body style="font-family:system-ui,sans-serif;background:#202122;color:#f5f5f4;display:grid;'
                f'place-items:center;min-height:100vh;margin:0"><main style="max-width:420px;padding:24px;text-align:center"><h1 style="font-size:20px">'
                f'{html.escape(title)}</h1><p style="color:#b8b8b4;line-height:1.6">{html.escape(message)}</p></main></body></html>')
        return HTMLResponse(page, status_code=status_code)

    @app.get('/api/health')
    def health(request: Request, nonce: str = ''):
        body = {'app': 'stackpad', 'version': VERSION}
        if control_token and is_local(request) and re.fullmatch(r'[a-zA-Z0-9-]{1,128}', nonce):
            body['proof'] = hmac.new(control_token.encode('utf-8'), b'stackpad-health-v1\n' + nonce.encode('ascii'), hashlib.sha256).hexdigest()
        return body

    def touches_remote(pad_id):
        try:
            return bool(pad_id) and engine.pad_has_remote(pad_id)
        except KeyError:
            return False

    def guard_remote(request, touches):
        # Remote commands run with this user's SSH keys, so only this PC may register or change them.
        if touches and not is_local(request):
            raise HTTPException(403, '원격 서버 패드는 이 PC에서 접속해 등록하고 변경해 주세요.')

    @app.get('/api/auth')
    def auth_state(request: Request):
        record = current_session(request)
        return {'configured': google.configured, 'owner': bool(google.owner), 'authenticated': bool(record),
                'email': record['email'] if record else None, 'local': is_local(request)}

    @app.get('/api/auth/google/start')
    def google_start(request: Request, ticket: str | None = None):
        limit(request, 'start', 20, 100)
        if is_local(request) and request.url.hostname != '127.0.0.1':
            # Google accepts the loopback redirect registered for 127.0.0.1, so sign-in always runs there.
            query = f'?ticket={ticket}' if ticket else ''
            return RedirectResponse(f'http://127.0.0.1:{request.url.port or 80}/api/auth/google/start{query}', status_code=303)
        if ticket and not is_local(request):
            if not tailscale.same_origin(google.external_url, request.url.scheme, request.headers.get('host')):
                raise HTTPException(403, '설정된 외부 주소로 접속해 주세요.')
            if not google.owner:
                raise HTTPException(403, 'StackPad가 실행 중인 PC에서 먼저 로그인해 주세요.')
        if not google.owner and control_token and not ticket and not has_control_token(request):
            raise HTTPException(403, '이 PC의 StackPad 앱에서 요청해 주세요.')
        try:
            url, state = google.begin(redirect_uri(request), is_local(request), ticket)
        except (RuntimeError, ValueError) as error:
            return message_page(request, '로그인을 시작하지 못했어요', str(error), 400)
        response = RedirectResponse(url, status_code=303)
        # Binds the callback to the browser that started sign-in.
        response.set_cookie(STATE_COOKIE, state, httponly=True, secure=request.url.scheme == 'https', samesite='lax', max_age=FLOW_TTL, path=CALLBACK_PATH)
        return response

    @app.get(CALLBACK_PATH)
    def google_callback(request: Request, state: str = '', code: str = '', error: str = ''):
        limit(request, 'callback')
        flow_ticket = google.flows.get(state, {}).get('ticket')
        def fail(message):
            if flow_ticket:
                return message_page(request, '로그인하지 못했어요', message, 403)
            return RedirectResponse('/?' + urlencode({'auth_error': translate(message, request_lang(request.headers))}), status_code=303)
        if error or not code or not state or not secrets.compare_digest(request.cookies.get(STATE_COOKIE, '').encode('utf-8'), state.encode('utf-8')):
            google.flows.pop(state, None)
            return fail('Google 로그인을 취소했거나 시간이 지났습니다. 다시 로그인해 주세요.')
        try:
            email, flow = google.finish(state, code)
            if flow['local'] != is_local(request):
                raise ValueError('로그인을 시작한 주소에서 다시 로그인해 주세요.')
        except (ValueError, PermissionError, httpx.HTTPError) as problem:
            return fail(str(problem) if not isinstance(problem, httpx.HTTPError) else 'Google에 연결하지 못했습니다. 네트워크를 확인해 주세요.')
        with auth_lock:
            try:
                google.admit(email, flow['local'])
            except (ValueError, PermissionError) as problem:
                return fail(str(problem))
            if flow['ticket']:
                google.complete_ticket(flow['ticket'], email)
                response = message_page(request, '로그인을 마쳤어요', 'StackPad 앱으로 돌아가 주세요. 이 창은 닫아도 됩니다.')
            else:
                response = session_response(request, email, redirect='/')
        response.delete_cookie(STATE_COOKIE, path=CALLBACK_PATH)
        return response

    @app.post('/api/auth/desktop', dependencies=[Depends(desktop_control)])
    def desktop_login(request: Request):
        limit(request, 'desktop', 20, 100)
        ticket, secret = google.create_ticket(local=True)
        port = request.url.port or 80
        os.startfile(f'http://127.0.0.1:{port}/api/auth/google/start?ticket={ticket}')
        return {'ticket': ticket, 'secret': secret}

    class DesktopClaim(BaseModel):
        ticket: str = Field(min_length=1, max_length=100)
        secret: str = Field(min_length=1, max_length=100)

    @app.post('/api/auth/desktop/claim', dependencies=[Depends(desktop_control)])
    def desktop_claim(values: DesktopClaim, request: Request):
        with auth_lock:
            email = google.claim_ticket(values.ticket, values.secret, local=True)
            if email is None:
                return {'pending': True}
            if email not in google.accounts():
                raise HTTPException(403, '로그인 시간이 지났습니다. 다시 로그인해 주세요.')
            return session_response(request, email, body={'pending': False})

    @app.post('/api/auth/remote-desktop')
    def remote_desktop_login(request: Request):
        limit(request, 'desktop', 20, 100)
        if is_local(request) or not tailscale.same_origin(google.external_url, request.url.scheme, request.headers.get('host')):
            raise HTTPException(403, '설정된 외부 주소로 접속해 주세요.')
        if not google.configured:
            raise HTTPException(409, 'Google 로그인 설정을 먼저 마쳐 주세요.')
        if not google.owner:
            raise HTTPException(403, 'StackPad가 실행 중인 PC에서 먼저 로그인해 주세요.')
        ticket, secret = google.create_ticket(local=False)
        return {'ticket': ticket, 'secret': secret, 'url': f'{google.external_url}/api/auth/google/start?ticket={ticket}'}

    @app.post('/api/auth/remote-desktop/claim')
    def remote_desktop_claim(values: DesktopClaim, request: Request):
        limit(request, 'desktop_claim', 180, 600)
        if is_local(request) or not tailscale.same_origin(google.external_url, request.url.scheme, request.headers.get('host')):
            raise HTTPException(403, '설정된 외부 주소로 접속해 주세요.')
        if not google.owner:
            raise HTTPException(403, 'StackPad가 실행 중인 PC에서 먼저 로그인해 주세요.')
        with auth_lock:
            email = google.claim_ticket(values.ticket, values.secret, local=False)
            if email is None:
                return {'pending': True}
            if email not in google.accounts():
                raise HTTPException(403, '로그인 시간이 지났습니다. 다시 로그인해 주세요.')
            return session_response(request, email, body={'pending': False})

    class SessionExchange(BaseModel):
        code: str = Field(min_length=1, max_length=128)

    @app.post('/api/auth/exchange')
    def exchange_session(values: SessionExchange, request: Request):
        limit(request, 'exchange', 20, 100)
        now = time.time()
        with auth_lock:
            entry = handoff_codes.pop(values.code, None)
            if not entry or now - entry[1] >= HANDOFF_TTL or not current_record(entry[0]):
                raise HTTPException(403, '로그인 시간이 지났습니다. 다시 로그인해 주세요.')
        response = JSONResponse({'session': entry[0]})
        response.delete_cookie(SESSION_COOKIE, path='/api')
        response.delete_cookie(SESSION_COOKIE, path='/')
        return response

    @app.post('/api/logout')
    def logout(request: Request):
        with auth_lock:
            credential = session_credential(request)
            device = sessions.device_id(credential)
            sessions.pop(credential)
            if device:
                widget_tokens.revoke_device(device)
        response = JSONResponse({'ok': True})
        response.delete_cookie(SESSION_COOKIE, path='/api')
        response.delete_cookie(SESSION_COOKIE, path='/')
        return response

    @app.get('/api/auth/settings', dependencies=[Depends(setup_access)])
    def auth_settings(request: Request):
        port = request.url.port or 80
        return {'configured': google.configured, 'client_id': google.settings.get('client_id', ''), 'owner': google.owner,
                'accounts': google.accounts(), 'external_url': google.external_url,
                'redirect_uris': [f'http://127.0.0.1:{port}{CALLBACK_PATH}', *([google.external_url + CALLBACK_PATH] if google.external_url else [])]}

    class OAuthClient(BaseModel):
        client_id: str = Field(min_length=1, max_length=200)
        client_secret: str = Field(default='', max_length=200)

    @app.put('/api/auth/client', dependencies=[Depends(setup_access)])
    def save_oauth_client(values: OAuthClient):
        google.save_client(values.client_id, values.client_secret)
        return {'ok': True}

    class Account(BaseModel):
        email: str = Field(min_length=3, max_length=254)

    @app.post('/api/auth/accounts', dependencies=[Depends(local_only), Depends(authenticated)])
    def add_account(values: Account):
        with auth_lock:
            return {'email': google.add_account(values.email)}

    @app.delete('/api/auth/accounts/{email}', dependencies=[Depends(local_only), Depends(authenticated)])
    def remove_account(email: str):
        with auth_lock:
            removed = google.remove_account(email)
            google.revoke_pending(removed)
            revoked_devices = sessions.revoke_email(removed)
            widget_tokens.revoke_email(removed)
            for device_id in revoked_devices:
                widget_tokens.revoke_device(device_id)
        return {'ok': True}

    @app.get('/api/tailscale', dependencies=[Depends(setup_access)])
    def tailscale_status(request: Request):
        return tailscale.status(request.url.port or 80)

    @app.post('/api/tailscale/connect', dependencies=[Depends(setup_access)])
    def tailscale_connect(request: Request):
        url = tailscale.connect(engine_port or request.url.port or 80, serve)
        google.save_external_url(url)
        return {'url': url}

    @app.post('/api/pairing', dependencies=[Depends(local_only)])
    def create_pairing(request: Request, session=Depends(authenticated)):
        if not google.external_url:
            raise HTTPException(409, '먼저 Tailscale로 외부 주소를 연결해 주세요.')
        # A QR code is only worth showing when the phone can reach the address inside it.
        try:
            tailscale.restore(engine_port or request.url.port or 80, google.external_url, serve)
        except RuntimeError as problem:
            raise HTTPException(409, str(problem)) from None
        code, ttl = google.create_pairing(session['email'])
        return {'url': google.external_url, 'code': code, 'expires_in': ttl,
                'link': 'stackpad://pair?' + urlencode({'server': google.external_url, 'code': code})}

    class PairingClaim(BaseModel):
        code: str = Field(min_length=1, max_length=100)
        name: str = Field(default='Android', max_length=60)

    @app.post('/api/pairing/claim')
    def claim_pairing(values: PairingClaim, request: Request):
        limit(request, 'pairing')
        with auth_lock:
            try:
                email = google.claim_pairing(values.code)
            except PermissionError as problem:
                raise HTTPException(403, str(problem)) from None
            return session_response(request, email, 'device', values.name.strip() or 'Android', body={'ok': True, 'email': email})

    @app.get('/api/devices', dependencies=[Depends(authenticated)])
    def list_devices(request: Request):
        return {'devices': sessions.devices(), 'current': sessions.device_id(session_credential(request))}

    @app.delete('/api/devices/{device_id}', dependencies=[Depends(authenticated)])
    def revoke_device(device_id: str):
        with auth_lock:
            sessions.revoke_device(device_id)
            widget_tokens.revoke_device(device_id)
        return {'ok': True}

    @app.get('/api/usage', dependencies=[Depends(authenticated)])
    def usage(refresh: int = 0):
        enabled = engine.config.get('usage_providers', [])
        return {'providers': collect_usage(refresh=refresh == 1, enabled=enabled, dirs=engine.config.get('usage_dirs')), 'enabled': enabled}

    @app.get('/api/desktop/usage', dependencies=[Depends(desktop_control)])
    def desktop_usage():
        return usage()

    # The tray menu offers the Tailscale address once one is connected.
    @app.get('/api/desktop/info', dependencies=[Depends(desktop_control)])
    def desktop_info():
        return {'external_url': google.external_url}

    class CliCommand(BaseModel):
        args: list[str] = Field(max_length=64)
        cwd: str = Field(default='', max_length=1000)
        stdin: str = Field(default='', max_length=1_000_000)

    # StackPad.exe forwards its command line here with the same token the tray uses.
    @app.post('/api/cli', dependencies=[Depends(desktop_control)])
    def command_line(values: CliCommand, request: Request):
        code, output, error = cli.run(engine, values.args, values.cwd, values.stdin, request_lang(request.headers), VERSION)
        return {'exit_code': code, 'output': output, 'error': error}

    class WidgetDevice(BaseModel):
        name: str = Field(min_length=1, max_length=60)

    @app.post('/api/widget/tokens')
    def issue_widget_token(values: WidgetDevice, request: Request):
        with auth_lock:
            session = authenticated(request)
            token_id, token = widget_tokens.issue(
                values.name.strip() or 'Android',
                sessions.device_id(session_credential(request)),
                email=session.get('email'),
            )
            return {'id': token_id, 'token': token}

    @app.get('/api/widget/tokens', dependencies=[Depends(authenticated)])
    def list_widget_tokens():
        return {'devices': widget_tokens.list()}

    @app.delete('/api/widget/tokens/{token_id}', dependencies=[Depends(authenticated)])
    def revoke_widget_token(token_id: str):
        widget_tokens.revoke(token_id)
        return {'ok': True}

    # The widget token only reaches this read-only route; every other API still requires the login cookie.
    @app.get('/api/widget/usage')
    def widget_usage(request: Request, refresh: int = 0):
        scheme, _, token = request.headers.get('authorization', '').partition(' ')
        if scheme.lower() != 'bearer' or not widget_tokens.verify(token):
            raise HTTPException(401, '위젯 연결을 다시 설정해 주세요.')
        enabled = engine.config.get('usage_providers', [])
        # A widget tap sends refresh=1 so it skips the 60 second cache like the app's refresh button.
        return {'providers': collect_usage(refresh=refresh == 1, enabled=enabled, dirs=engine.config.get('usage_dirs')), 'enabled': enabled}

    def settings_payload(request: Request):
        return {'tools': {'vscode': bool(vscode_path()), 'docker': bool(shutil.which('docker'))}, 'autostart': engine.startup_path.exists(), 'data_dir': str(engine.data_dir),
                'can_select_data_dir': is_local(request),
                'log_retention_days': engine.config.get('log_retention_days', 14),
                'recommend_roots': engine.config.get('recommend', {}).get('roots') or recommend.DEFAULT_ROOTS, 'recommend_hidden': recommend.hidden_entries(engine.config),
                'onboarding_done': bool(engine.config.get('onboarding_done')), 'usage_providers': engine.config.get('usage_providers', []),
                'notifications': engine.config.get('notifications', {'crash': True, 'unhealthy': True, 'schedule': True})}

    @app.get('/api/alerts')
    def get_alerts(request: Request, after: int | None = None):
        session_record = current_session(request)
        is_desktop = has_control_token(request)
        scheme, _, auth_token = request.headers.get('authorization', '').partition(' ')
        widget_token_cand = auth_token if scheme.lower() == 'bearer' else ''
        is_widget = bool(widget_token_cand) and widget_tokens.verify(widget_token_cand)
        if not (session_record or is_desktop or is_widget):
            raise HTTPException(401, '로그인해 주세요.')
        with engine.lock:
            # A phone catching up shows what it receives, so kinds turned off in the settings stay out.
            items = [a for a in engine.alerts if session_record or is_desktop or engine.alert_wanted(a)]
        if after is not None:
            items = [a for a in items if a['id'] > after]
        return {'alerts': items}

    class NotificationSettings(BaseModel):
        crash: bool = True
        unhealthy: bool = True
        schedule: bool = True

    @app.put('/api/settings/notifications', dependencies=[Depends(authenticated)])
    def update_notifications(values: NotificationSettings, request: Request):
        with engine.lock:
            engine.config['notifications'] = values.model_dump()
            engine.save()
        engine.events.publish('settings', settings_payload(request))
        return {'notifications': engine.config['notifications']}

    @app.get('/api/services', dependencies=[Depends(authenticated)])
    def services():
        now = time.time()
        was_idle = now - engine.last_services_poll >= 10
        engine.last_services_poll = now
        if was_idle:
            engine.wake.set()
        return engine.services_payload()

    @app.get('/api/events')
    async def events_stream(request: Request, topics: str = 'services,settings,alert,progress'):
        requested_topics = {t.strip() for t in topics.split(',') if t.strip()}
        session_record = await asyncio.to_thread(current_session, request) if session_lookup else current_session(request)
        is_desktop = has_control_token(request)
        scheme, _, auth_token = request.headers.get('authorization', '').partition(' ')
        widget_token_cand = auth_token if scheme.lower() == 'bearer' else ''
        is_widget = bool(widget_token_cand) and widget_tokens.verify(widget_token_cand)

        if is_widget:
            if not requested_topics or (requested_topics - {'alert'}):
                raise HTTPException(403, '위젯 토큰은 알림만 수신할 수 있습니다.')
            active_topics = {'alert'}
        elif session_record or is_desktop:
            active_topics = requested_topics
        else:
            raise HTTPException(401, '로그인해 주세요.')

        session_cred = session_credential(request)

        async def still_authorized():
            if is_desktop:
                return True
            if is_widget:
                return widget_tokens.is_valid(widget_token_cand)
            record = await asyncio.to_thread(current_record, session_cred) if session_lookup else current_session(request)
            return bool(record)

        lang = request_lang(request.headers)

        def encode(data):
            # The middleware cannot translate a stream, so each event is translated here like any JSON answer.
            return json.dumps(translate_payload(data, lang), ensure_ascii=False, default=str)

        async def stream_with_pings():
            yield ": connected\n\n"
            event_id = 0
            if 'services' in active_topics:
                event_id += 1
                payload_str = encode(await asyncio.to_thread(engine.services_payload))
                yield f"id: {event_id}\nevent: services\ndata: {payload_str}\n\n"
            if 'settings' in active_topics:
                event_id += 1
                payload_str = encode(await asyncio.to_thread(settings_payload, request))
                yield f"id: {event_id}\nevent: settings\ndata: {payload_str}\n\n"

            queue, unsub = engine.events.register(active_topics)
            if 'services' in active_topics:
                engine.wake.set()
            try:
                while True:
                    try:
                        topic, data = await asyncio.wait_for(queue.get(), timeout=15.0)
                        if not await still_authorized():
                            break
                        event_id += 1
                        # Settings depend on who is asking (a phone cannot pick a PC folder), so each subscriber rebuilds its own.
                        payload_str = encode(await asyncio.to_thread(settings_payload, request) if topic == 'settings' else data)
                        yield f"id: {event_id}\nevent: {topic}\ndata: {payload_str}\n\n"
                    except asyncio.TimeoutError:
                        if not await still_authorized():
                            break
                        yield ": ping\n\n"
            finally:
                unsub()

        headers = {
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'keep-alive',
        }
        return StreamingResponse(stream_with_pings(), media_type='text/event-stream', headers=headers)

    @app.post('/api/padsets', dependencies=[Depends(authenticated)])
    def add_padset(values: PadsetInput):
        return {'id': engine.save_padset(values)}

    class PadsetOrder(BaseModel):
        ids: list[str] = Field(min_length=1)

    @app.put('/api/padsets/order', dependencies=[Depends(authenticated)])
    def reorder_padsets(values: PadsetOrder):
        engine.reorder_padsets(values.ids)
        return {'ok': True}

    @app.put('/api/padsets/{padset_id}', dependencies=[Depends(authenticated)])
    def update_padset(padset_id: str, values: PadsetInput):
        return {'id': engine.save_padset(values, padset_id)}

    @app.put('/api/padsets/{padset_id}/widget', dependencies=[Depends(authenticated)])
    def update_padset_widget(padset_id: str, values: PadsetWidgetInput):
        return {'widget': engine.save_padset_widget(padset_id, values)}

    @app.delete('/api/padsets/{padset_id}', dependencies=[Depends(authenticated)])
    def delete_padset(padset_id: str):
        engine.delete_padset(padset_id)
        return {'ok': True}

    @app.get('/api/scenes', dependencies=[Depends(authenticated)])
    def get_scenes():
        return {'scenes': engine.get_scenes()}

    @app.post('/api/scenes', dependencies=[Depends(authenticated)])
    def add_scene(values: SceneInput, request: Request):
        if any(touches_remote(pid) for pid in values.pad_ids):
            guard_remote(request, True)
        return engine.save_scene(None, values)

    @app.put('/api/scenes/{scene_id}', dependencies=[Depends(authenticated)])
    def update_scene(scene_id: str, values: SceneInput, request: Request):
        if any(touches_remote(pid) for pid in values.pad_ids):
            guard_remote(request, True)
        return engine.save_scene(scene_id, values)

    @app.delete('/api/scenes/{scene_id}', dependencies=[Depends(authenticated)])
    def delete_scene(scene_id: str):
        return engine.delete_scene(scene_id)

    @app.post('/api/scenes/{scene_id}/start', dependencies=[Depends(authenticated)])
    def start_scene(scene_id: str):
        return engine.scene_action(scene_id, 'start')

    @app.post('/api/scenes/{scene_id}/stop', dependencies=[Depends(authenticated)])
    def stop_scene(scene_id: str):
        return engine.scene_action(scene_id, 'stop')

    @app.get('/api/schedules', dependencies=[Depends(authenticated)])
    def get_schedules():
        return {'schedules': engine.get_schedules()}

    @app.post('/api/schedules', dependencies=[Depends(authenticated)])
    def add_schedule(values: ScheduleInput):
        return engine.save_schedule(None, values)

    class ScheduleToggle(BaseModel):
        enabled: bool

    @app.put('/api/schedules/{schedule_id}', dependencies=[Depends(authenticated)])
    def update_schedule(schedule_id: str, values: ScheduleInput):
        return engine.save_schedule(schedule_id, values)

    @app.put('/api/schedules/{schedule_id}/toggle', dependencies=[Depends(authenticated)])
    def toggle_schedule(schedule_id: str, values: ScheduleToggle):
        return engine.toggle_schedule(schedule_id, values.enabled)

    @app.delete('/api/schedules/{schedule_id}', dependencies=[Depends(authenticated)])
    def delete_schedule(schedule_id: str):
        return engine.delete_schedule(schedule_id)

    @app.get('/api/docker/containers', dependencies=[Depends(authenticated)])
    def docker_containers():
        return {'containers': engine.docker_containers()}

    @app.get('/api/docker/compose-projects', dependencies=[Depends(authenticated)])
    def docker_compose_projects():
        return {'projects': engine.compose_projects()}

    @app.post('/api/groups', dependencies=[Depends(authenticated)])
    def add_group(values: GroupInput):
        return {'id': engine.save_group(values)}

    @app.post('/api/pads', dependencies=[Depends(authenticated)])
    def add_pad(values: PadInput, request: Request):
        guard_remote(request, any(c.kind == 'remote' for c in values.components))
        pad_id = engine.save_pad(values)
        sync_tailnet_domains_soon()
        return {'id': pad_id}

    @app.put('/api/pads/{pad_id}', dependencies=[Depends(authenticated)])
    def update_pad(pad_id: str, values: PadInput, request: Request):
        remote_settings = any(c.kind == 'remote' for c in values.components) or touches_remote(pad_id)
        saved = engine.save_pad(values, pad_id, metadata_only=remote_settings and not is_local(request))
        sync_tailnet_domains_soon()
        return {'id': saved}

    @app.delete('/api/pads/{pad_id}', dependencies=[Depends(authenticated)])
    def delete_pad(pad_id: str):
        engine.delete_pad(pad_id)
        sync_tailnet_domains_soon()
        return {'ok': True}

    class PadColor(BaseModel):
        model_config = {'extra': 'forbid'}
        color: str

    @app.put('/api/pads/{pad_id}/color', dependencies=[Depends(authenticated)])
    def update_pad_color(pad_id: str, values: PadColor):
        engine.set_pad_color(pad_id, values.color)
        return {'ok': True}

    class PadMove(BaseModel):
        slot: int = Field(ge=0, le=15)
        padset_id: str | None = None

    @app.put('/api/pads/{pad_id}/position', dependencies=[Depends(authenticated)])
    def move_pad(pad_id: str, values: PadMove):
        engine.move_pad(pad_id, values.slot, values.padset_id)
        return {'ok': True}

    @app.post('/api/pads/{pad_id}/code', dependencies=[Depends(authenticated)])
    def open_pad_in_code(pad_id: str):
        return {'folder': engine.open_in_code(pad_id)}

    class PadLink(BaseModel):
        target: Literal['domain', 'local']

    @app.post('/api/pads/{pad_id}/open', dependencies=[Depends(authenticated)])
    def open_pad_link(pad_id: str, values: PadLink, request: Request):
        # The desktop window cannot open new browser windows, so this PC's default browser opens the address.
        if not is_local(request):
            raise HTTPException(403, '이 PC에서 접속한 화면에서 열 수 있습니다.')
        return {'url': engine.open_link(pad_id, values.target)}

    @app.put('/api/groups/{group_id}', dependencies=[Depends(authenticated)])
    def update_group(group_id: str, values: GroupInput):
        return {'id': engine.save_group(values, group_id)}

    @app.delete('/api/groups/{group_id}', dependencies=[Depends(authenticated)])
    def dissolve_group(group_id: str):
        engine.dissolve_group(group_id)
        return {'ok': True}

    @app.post('/api/groups/{group_id}/start', dependencies=[Depends(authenticated)])
    def start_group(group_id: str, takeover: bool = False):
        engine.group_action(group_id, 'start', takeover)
        return {'ok': True}

    @app.post('/api/groups/{group_id}/stop', dependencies=[Depends(authenticated)])
    def stop_group(group_id: str):
        engine.group_action(group_id, 'stop')
        return {'ok': True}

    @app.post('/api/services/{service_id}/restart', dependencies=[Depends(authenticated)])
    def restart_service(service_id: str):
        engine.restart(service_id)
        return {'ok': True}

    @app.post('/api/services', dependencies=[Depends(authenticated)])
    def add(values: AnyServiceInput, request: Request):
        guard_remote(request, values.kind == 'remote')
        return {'id': engine.add(values)}

    @app.put('/api/services/{service_id}', dependencies=[Depends(authenticated)])
    def update(service_id: str, values: AnyServiceInput, request: Request):
        guard_remote(request, values.kind == 'remote' or touches_remote(service_id))
        return {'id': engine.add(values, service_id)}

    @app.get('/api/remote/hosts', dependencies=[Depends(authenticated)])
    def remote_hosts():
        return {'hosts': [h['alias'] for h in ssh_hosts()]}

    class RemoteTest(BaseModel):
        host: str = Field(min_length=1, max_length=255)

    @app.post('/api/remote/test', dependencies=[Depends(authenticated)])
    def remote_test(values: RemoteTest, request: Request):
        guard_remote(request, True)
        host = RemoteSpec.destination(values.host.strip())
        return engine.test_connection(host)

    @app.delete('/api/services/{service_id}', dependencies=[Depends(authenticated)])
    def delete(service_id: str):
        engine.delete(service_id)
        return {'ok': True}

    @app.post('/api/services/{service_id}/start', dependencies=[Depends(authenticated)])
    def start(service_id: str, takeover: bool = False):
        engine.start(service_id, takeover)
        return {'ok': True}

    @app.post('/api/services/{service_id}/stop', dependencies=[Depends(authenticated)])
    def stop(service_id: str):
        engine.stop(service_id)
        return {'ok': True}

    @app.get('/api/services/{service_id}/logs', dependencies=[Depends(authenticated)])
    def logs(service_id: str, file: str | None = None, offset: str | None = None):
        return engine.logs_offset(service_id, file, offset)

    @app.get('/api/services/{service_id}/history', dependencies=[Depends(authenticated)])
    def service_history(service_id: str):
        try:
            return engine.service_history(service_id)
        except KeyError as error:
            raise HTTPException(404, str(error))

    @app.get('/api/system/metrics', dependencies=[Depends(authenticated)])
    def get_system_metrics():
        return system_metrics.snapshot()

    class Shutdown(BaseModel):
        stop_services: bool = False

    @app.post('/api/engine/shutdown', dependencies=[Depends(local_only)])
    def shutdown(values: Shutdown, request: Request):
        if not has_control_token(request):
            raise HTTPException(403, 'StackPad가 실행 중인 PC에서 설정해 주세요.')
        failed = engine.stop_all_local() if values.stop_services else []
        engine.closed.set()
        serve.close()
        # Answer first, then end the process; services started by StackPad keep running unless asked to stop.
        def end():
            # The desktop app restarts an engine that ends with its token left behind.
            with contextlib.suppress(OSError):
                (engine.bootstrap_dir / 'control-token').unlink(missing_ok=True)
            os._exit(0)
        threading.Timer(0.5, end).start()
        return {'ok': True, 'failed': failed}

    @app.get('/api/settings', dependencies=[Depends(authenticated)])
    def settings(request: Request):
        return settings_payload(request)

    class LogRetention(BaseModel):
        days: int = Field(ge=0, le=365)

    @app.put('/api/settings/log-retention', dependencies=[Depends(authenticated)])
    def log_retention(values: LogRetention, request: Request):
        with engine.lock:
            engine.config['log_retention_days'] = values.days
            engine.save()
            engine.purge_expired_logs()
        engine.events.publish('settings', settings_payload(request))
        return {'ok': True, 'log_retention_days': values.days}

    @app.post('/api/settings/data-directory', dependencies=[Depends(authenticated)])
    def select_data_directory(request: Request):
        if not is_local(request):
            raise HTTPException(403, '이 PC에서 접속한 화면에서 저장 폴더를 선택해 주세요.')
        if not storage_location.selection_lock.acquire(blocking=False):
            raise HTTPException(409, '열려 있는 폴더 선택 창을 먼저 닫아 주세요.')
        try:
            selected = select_folder(engine.data_dir)
            if selected is None:
                return {'cancelled': True, 'data_dir': str(engine.data_dir)}
            return {'cancelled': False, 'data_dir': storage_location.change(selected)}
        finally:
            storage_location.selection_lock.release()

    class Startup(BaseModel):
        enabled: bool

    @app.put('/api/settings/autostart', dependencies=[Depends(authenticated)])
    def startup(values: Startup, request: Request):
        engine.autostart(values.enabled)
        engine.events.publish('settings', settings_payload(request))
        return {'ok': True}

    class RecommendRoots(BaseModel):
        roots: list[str] = Field(min_length=1, max_length=10)

    class RecommendHide(BaseModel):
        key: str = Field(min_length=1, max_length=3000)
        name: str = Field(default='', max_length=200)
        cwd: str = Field(default='', max_length=1000)
        command: str = Field(default='', max_length=3000)

    class RecommendKey(BaseModel):
        key: str = Field(min_length=1, max_length=3000)

    @app.get('/api/recommendations', dependencies=[Depends(authenticated)])
    def recommendations():
        return recommend.scan(engine)

    @app.post('/api/recommendations/hidden', dependencies=[Depends(authenticated)])
    def hide_recommendation(values: RecommendHide, request: Request):
        recommend.hide(engine, values.key, values.name, values.cwd, values.command)
        engine.events.publish('settings', settings_payload(request))
        return {'ok': True}

    @app.post('/api/recommendations/unhide', dependencies=[Depends(authenticated)])
    def unhide_recommendation(values: RecommendKey, request: Request):
        recommend.unhide(engine, values.key)
        engine.events.publish('settings', settings_payload(request))
        return {'ok': True}

    @app.delete('/api/recommendations/hidden', dependencies=[Depends(authenticated)])
    def reset_recommendations(request: Request):
        recommend.reset_hidden(engine)
        engine.events.publish('settings', settings_payload(request))
        return {'ok': True}

    class UsageProviders(BaseModel):
        providers: list[Literal['claude', 'codex', 'antigravity']] = Field(max_length=3)

    @app.put('/api/settings/usage', dependencies=[Depends(authenticated)])
    def usage_providers(values: UsageProviders, request: Request):
        with engine.lock:
            engine.config['usage_providers'] = [name for name in ('claude', 'codex', 'antigravity') if name in values.providers]
            engine.save()
        engine.events.publish('settings', settings_payload(request))
        return {'providers': engine.config['usage_providers']}

    class Onboarding(BaseModel):
        roots: list[str] = Field(default_factory=list, max_length=10)

    @app.put('/api/settings/onboarding', dependencies=[Depends(authenticated)])
    def finish_onboarding(values: Onboarding, request: Request):
        roots = recommend.save_roots(engine, values.roots) if any(r.strip() for r in values.roots) else []
        with engine.lock:
            engine.config['onboarding_done'] = True
            engine.save()
        engine.events.publish('settings', settings_payload(request))
        return {'roots': roots}

    @app.post('/api/settings/pick-folder', dependencies=[Depends(local_only), Depends(authenticated)])
    def pick_folder():
        if not storage_location.selection_lock.acquire(blocking=False):
            raise HTTPException(409, '열려 있는 폴더 선택 창을 먼저 닫아 주세요.')
        try:
            return {'folder': select_folder(Path.home(), '폴더를 선택해 주세요.')}
        finally:
            storage_location.selection_lock.release()

    @app.put('/api/settings/recommend', dependencies=[Depends(authenticated)])
    def recommend_roots(values: RecommendRoots, request: Request):
        saved = recommend.save_roots(engine, values.roots)
        engine.events.publish('settings', settings_payload(request))
        return {'roots': saved}

    @app.get('/{path:path}')
    def frontend(path: str, request: Request):
        if path == 'api' or path.startswith('api/') or '\\' in path or ':' in path or '\x00' in path or path.startswith('/'):
            raise HTTPException(404)
        parts = PurePosixPath(path).parts if path else ()
        if any(part in ('', '.', '..') for part in parts):
            raise HTTPException(404)
        root = Path(web_dir).resolve()
        target = root.joinpath(*parts).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(404)
        if target.is_file():
            return web_file(request, target)
        if not path or '.' not in parts[-1]:
            index = root / 'index.html'
            if index.is_file():
                return web_file(request, index)
        raise HTTPException(404, '화면 빌드를 확인해 주세요.')

    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-dir')
    parser.add_argument('--web-dir')
    parser.add_argument('--port', type=int, default=48731)
    parser.add_argument('--no-tailnet', action='store_true', help='disable automatic Tailscale publishing for an isolated engine')
    parser.add_argument('--desktop-exe')
    parser.add_argument('--resume', action='store_true', help='replace an engine that ended unexpectedly: leave stopped pads stopped')
    args = parser.parse_args()
    if args.data_dir is None:
        args.data_dir = str(Path.home() / '.config' / 'stackpad')
    bootstrap = Path(args.data_dir).absolute()
    args.data_dir = str(resolve_data_dir(bootstrap))
    root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
    web = Path(args.web_dir) if args.web_dir else root / 'dist'
    Path(args.data_dir).mkdir(parents=True, exist_ok=True)
    engine_logs_dir = Path(args.data_dir) / 'logs'
    engine_logs_dir.mkdir(parents=True, exist_ok=True)
    nested_engine_dir = engine_logs_dir / 'engine'
    if nested_engine_dir.is_dir() and not nested_engine_dir.is_symlink() and not (hasattr(os.path, 'isjunction') and os.path.isjunction(nested_engine_dir)):
        try:
            for item in list(nested_engine_dir.iterdir()):
                if item.is_symlink() or (hasattr(os.path, 'isjunction') and os.path.isjunction(item)):
                    continue
                target = engine_logs_dir / item.name
                if not target.exists():
                    shutil.move(item, target)
                else:
                    item.unlink()
            shutil.rmtree(nested_engine_dir, ignore_errors=True)
        except Exception:
            pass
    legacy_engine_log = Path(args.data_dir) / 'engine.log'
    if legacy_engine_log.exists():
        try:
            target_legacy = engine_logs_dir / 'engine-legacy.log'
            if not target_legacy.exists():
                shutil.copy2(legacy_engine_log, target_legacy)
                legacy_engine_log.unlink()
        except Exception:
            pass
    # Packaged windowless executables have no stdout or stderr.
    today = time.strftime('%Y-%m-%d')
    output = open(engine_logs_dir / f'engine-{today}.log', 'a', encoding='utf-8', buffering=1)
    sys.stdout = sys.stderr = output
    logging.basicConfig(stream=output, level=logging.INFO)
    # The desktop app reads this token to shut the engine down from the tray.
    # Take the port first: a second engine must stop here, before it replaces the running engine's token or starts pads.
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(('127.0.0.1', args.port))
    except OSError as error:
        logging.error('Port %s is already in use, so this engine stops: %s', args.port, error)
        sys.exit(1)
    control_token = secrets.token_urlsafe(32)
    write_text(bootstrap / 'control-token', control_token)
    config = uvicorn.Config(create_app(args.data_dir, web, args.desktop_exe, bootstrap / 'storage-location.json', control_token,
                                       None if args.no_tailnet else args.port, resumed=args.resume),
                            proxy_headers=True, forwarded_allow_ips='127.0.0.1', log_level='info', server_header=False)
    logging.getLogger('uvicorn.access').addFilter(AccessLogFilter())
    uvicorn.Server(config).run(sockets=[listener])
