// Bridge to Tauri desktop commands for switching between local PC and Tailscale remote PC modes.

function invoke(command, args) {
  return window.__TAURI_INTERNALS__.invoke(command, args);
}

export function isDesktopApp() {
  return typeof window !== 'undefined' && typeof window.__TAURI_INTERNALS__?.invoke === 'function';
}

export function isDesktopOfflinePage() {
  if (!isDesktopApp()) return false;
  return new URLSearchParams(window.location.search).get('desktop_offline') === '1';
}

export function isDesktopSetupPage() {
  if (!isDesktopApp()) return false;
  return new URLSearchParams(window.location.search).get('desktop_setup') === '1';
}

export async function getDesktopConnection() {
  if (!isDesktopApp()) return null;
  try {
    return await invoke('desktop_get_connection');
  } catch {
    return null;
  }
}

export async function setDesktopConnection(mode, remoteUrl) {
  return invoke('desktop_set_connection', { mode, remoteUrl: remoteUrl ?? null });
}

export async function testRemoteConnection(url) {
  return invoke('desktop_test_remote', { url });
}

export async function listTailscalePeers() {
  if (!isDesktopApp()) return { installed: false, running: false, self_dns: null, peers: [] };
  return invoke('desktop_tailscale_peers');
}

export async function openRemoteLogin(url) {
  return invoke('desktop_open_remote_login', { url });
}

export async function openDesktopUrl(url) {
  return invoke('desktop_open_url', { url });
}

export async function syncRemoteSession(session) {
  if (!isDesktopApp()) return;
  try {
    await invoke('desktop_set_remote_session', { session: session || '' });
  } catch {
    // Ignore when running against a local window where remote session sync is unused.
  }
}

export async function setDesktopAutostart(enabled) {
  return invoke('desktop_set_autostart', { enabled });
}

export function onOpenConnection(handler) {
  if (!isDesktopApp()) return () => {};
  window.addEventListener('stackpad-open-connection', handler);
  return () => window.removeEventListener('stackpad-open-connection', handler);
}
