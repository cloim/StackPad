const KEY = 'stackpad_session';

export function getSession() {
  try { return window.localStorage.getItem(KEY) || ''; } catch { return ''; }
}

export function setSession(token) {
  try {
    if (token) window.localStorage.setItem(KEY, token);
    else window.localStorage.removeItem(KEY);
  } catch {}
}

export function clearSession() {
  setSession('');
}

export function sessionHeaders() {
  const token = getSession();
  return token ? { 'X-StackPad-Session': token } : {};
}

export function takeSessionCode() {
  const raw = window.location.hash.replace(/^#/, '');
  if (!raw) return '';
  const params = new URLSearchParams(raw);
  const code = params.get('session_code') || '';
  if (!code) return '';
  params.delete('session_code');
  const nextHash = params.size ? `#${params}` : '';
  window.history.replaceState(null, '', window.location.pathname + window.location.search + nextHash);
  return code;
}
