"""Sign test clients in without Google: the engine trusts its own session store."""
import secrets
import time

OWNER = 'owner@example.com'


def sign_in(app, client, email=OWNER, kind='browser', name=''):
    google = app.state.google
    if not google.owner:
        google._update(client_id='test.apps.googleusercontent.com', client_secret='secret', owner=email, allowed=[email])
    credential = secrets.token_urlsafe(32)
    app.state.sessions.create(credential, email, kind, name)
    client.headers['X-StackPad-Session'] = credential
    return credential


def remove_folder(folder):
    """Clean up a TemporaryDirectory. Under load Windows keeps files of an ended process open for a moment."""
    for _ in range(20):
        try:
            return folder.cleanup()
        except PermissionError:
            time.sleep(.25)
    folder.cleanup()


def sign_desktop_request(request):
    """Sign the explicitly supplied dummy key for this request."""
    import hashlib
    import hmac
    import time
    import uuid

    key = request.headers.get('X-StackPad-Control')
    if key:
        stamp = str(int(time.time()))
        nonce = uuid.uuid4().hex
        data = b'\n'.join((b'stackpad-control-v1', stamp.encode(), nonce.encode(),
                           request.method.encode(), request.url.raw_path, request.content))
        digest = hmac.new(key.encode(), data, hashlib.sha256).hexdigest()
        request.headers['X-StackPad-Control'] = f'{stamp}:{nonce}:{digest}'
