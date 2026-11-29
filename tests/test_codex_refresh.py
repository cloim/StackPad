import io
import json
import os
import stat
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import usage


class CodexRefreshTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.path = self.folder / 'auth.json'
        self.original = {'auth_mode': 'chatgpt', 'extra': {'keep': True}, 'tokens': {
            'account_id': 'account', 'access_token': 'old' + '-access',
            'refresh_token': 'old' + '-refresh', 'id_token': 'old' + '-identity',
        }}
        self.path.write_text(json.dumps(self.original), encoding='utf-8')
        self.renewed = {'access_token': 'new' + '-access', 'refresh_token': 'new' + '-refresh',
                        'id_token': 'new' + '-identity'}
        self.calls = []

    def response(self, data):
        return io.BytesIO(json.dumps(data).encode())

    def request(self, request, **kwargs):
        self.calls.append(request)
        if request.full_url == 'https://auth.openai.com/oauth/token':
            body = json.loads(request.data)
            self.assertEqual(body['grant_type'], 'refresh_token')
            self.assertEqual(body['refresh_token'], self.original['tokens']['refresh_token'])
            self.assertEqual(request.get_method(), 'POST')
            self.assertEqual(kwargs['timeout'], usage.API_TIMEOUT_SECONDS)
            self.assertIs(kwargs['context'], usage._ssl_context)
            return self.response(self.renewed)
        saved = json.loads(self.path.read_text(encoding='utf-8'))
        expected = saved['tokens']['access_token']
        self.assertEqual(request.get_header('Authorization'), 'Bearer ' + expected)
        if expected == self.original['tokens']['access_token']:
            raise HTTPError(request.full_url, 401, 'Unauthorized', {}, None)
        return self.response({'plan_type': 'plus', 'rate_limit': {'primary_window': {
            'limit_window_seconds': 18000, 'used_percent': 23, 'reset_at': None}}})

    def test_rejected_access_is_renewed_saved_and_retried_once(self):
        with patch.object(usage, 'urlopen', side_effect=self.request):
            result = usage.collect_codex_usage(folder=self.folder)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['windows'][0]['used_percent'], 23)
        self.assertEqual(len(self.calls), 3)
        saved = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(saved['tokens'], {**self.original['tokens'], **self.renewed})
        self.assertEqual(saved['extra'], self.original['extra'])
        self.assertEqual(saved['auth_mode'], 'chatgpt')
        self.assertIn('last_refresh', saved)
        self.assertEqual(list(self.folder.glob('.auth-*.tmp')), [])
        self.assertNotIn(self.renewed['access_token'], json.dumps(result))

    def test_valid_access_does_not_refresh(self):
        with patch.object(usage, 'urlopen', return_value=self.response({'rate_limit': {}})) as fetch:
            result = usage.collect_codex_usage(folder=self.folder)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(json.loads(self.path.read_text()), self.original)

    def test_explicit_expiry_is_removed_after_refresh(self):
        self.original['tokens']['expiresAt'] = 1
        self.path.write_text(json.dumps(self.original))
        with patch.object(usage, 'urlopen', side_effect=self.request):
            result = usage.collect_codex_usage(folder=self.folder)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn('expiresAt', json.loads(self.path.read_text())['tokens'])

    def test_revoked_refresh_preserves_auth_and_requires_login(self):
        before = self.path.read_bytes()
        with patch.object(usage, 'urlopen', side_effect=[
            HTTPError('usage', 401, 'Unauthorized', {}, None),
            HTTPError('oauth', 400, 'Rejected', {}, None),
        ]) as fetch:
            result = usage.collect_codex_usage(folder=self.folder)
        self.assertEqual(result['status'], 'login_required')
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_refresh_and_non_auth_errors_do_not_refresh(self):
        self.original['tokens'].pop('refresh_token')
        self.path.write_text(json.dumps(self.original))
        for code, status in [(401, 'login_required'), (500, 'error')]:
            with self.subTest(code=code), patch.object(usage, 'urlopen', side_effect=HTTPError(
                    'usage', code, 'Failure', {}, None)) as fetch:
                result = usage.collect_codex_usage(folder=self.folder)
            self.assertEqual(result['status'], status)
            self.assertEqual(fetch.call_count, 1)

    def test_invalid_response_and_network_errors_keep_original_credentials(self):
        for outcome in [self.response({}), self.response({'access_token': 'new', 'refresh_token': None}),
                        URLError('offline'), HTTPError('oauth', 503, 'Unavailable', {}, None)]:
            before = self.path.read_bytes()
            with self.subTest(outcome=type(outcome).__name__), patch.object(usage, 'urlopen', side_effect=[
                    HTTPError('usage', 401, 'Unauthorized', {}, None), outcome]):
                result = usage.collect_codex_usage(folder=self.folder)
            self.assertEqual(result['status'], 'error')
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(list(self.folder.glob('.auth-*.tmp')), [])

    def test_failed_save_keeps_auth_and_removes_temporary_file(self):
        before = self.path.read_bytes()
        with patch.object(usage, 'urlopen', side_effect=self.request), patch.object(
                usage.os, 'replace', side_effect=PermissionError('locked')):
            result = usage.collect_codex_usage(folder=self.folder)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.folder.glob('.auth-*.tmp')), [])

    def test_cli_change_during_refresh_is_used_without_overwrite(self):
        changed = {**self.original, 'tokens': {**self.original['tokens'], 'access_token': 'cli' + '-access'}}

        def request(req, **kwargs):
            if req.full_url.endswith('/oauth/token'):
                self.path.write_text(json.dumps(changed))
            return self.request(req, **kwargs)

        with patch.object(usage, 'urlopen', side_effect=request):
            result = usage.collect_codex_usage(folder=self.folder)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(json.loads(self.path.read_text()), changed)

    def test_concurrent_collectors_rotate_only_once(self):
        with patch.object(usage, 'urlopen', side_effect=self.request):
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: usage.collect_codex_usage(folder=self.folder), range(4)))
        self.assertTrue(all(item['status'] == 'ok' for item in results))
        self.assertEqual(sum(call.full_url.endswith('/oauth/token') for call in self.calls), 1)

    def test_rejected_retry_stops_after_one_rotation(self):
        with patch.object(usage, 'urlopen', side_effect=[
                HTTPError('usage', 401, 'Unauthorized', {}, None), self.response(self.renewed),
                HTTPError('usage', 401, 'Unauthorized', {}, None)]) as fetch:
            result = usage.collect_codex_usage(folder=self.folder)
        self.assertEqual(result['status'], 'login_required')
        self.assertEqual(fetch.call_count, 3)

    def test_cli_rotation_is_retried_even_if_our_refresh_is_rejected(self):
        changed = {**self.original, 'tokens': {**self.original['tokens'], 'access_token': 'cli' + '-access'}}

        def request(req, **kwargs):
            if req.full_url.endswith('/oauth/token'):
                self.path.write_text(json.dumps(changed))
                raise HTTPError(req.full_url, 400, 'Already rotated', {}, None)
            return self.request(req, **kwargs)

        with patch.object(usage, 'urlopen', side_effect=request):
            result = usage.collect_codex_usage(folder=self.folder)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(json.loads(self.path.read_text()), changed)

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions')
    def test_refresh_preserves_private_file_permissions(self):
        self.path.chmod(0o600)
        with patch.object(usage, 'urlopen', side_effect=self.request):
            result = usage.collect_codex_usage(folder=self.folder)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)


if __name__ == '__main__':
    unittest.main()
