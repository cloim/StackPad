"""Seed an isolated test engine's data folder with a signed-in owner, so UI tests skip Google sign-in.

Usage: python scripts/ui_session.py <data-dir> [token]
Browser fixtures set the origin-local `stackpad_session` value (default: stackpad-ui-test-session).
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from session_store import SessionStore

DEFAULT_TOKEN = 'stackpad-ui-test-session'
OWNER = 'owner@example.com'


def seed(data_dir, token=DEFAULT_TOKEN):
    data = Path(data_dir)
    data.mkdir(parents=True, exist_ok=True)
    config_path = data / 'config.json'
    config = json.loads(config_path.read_text('utf-8')) if config_path.exists() else {'services': []}
    # UI tests start from the deck, not the first-run folder prompt.
    config['onboarding_done'] = True
    config['auth'] = {'client_id': 'ui-test.apps.googleusercontent.com', 'client_secret': 'ui-test', 'owner': OWNER, 'allowed': [OWNER]}
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), 'utf-8')
    SessionStore(data).create(token, OWNER)
    return token


if __name__ == '__main__':
    print(seed(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else DEFAULT_TOKEN))
