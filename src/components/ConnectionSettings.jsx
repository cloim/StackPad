import React, { useCallback, useEffect, useState } from 'react';
import { CheckCircle2, Globe, LoaderCircle, Monitor, RefreshCw, SlidersHorizontal, WifiOff } from 'lucide-react';
import {
  getDesktopConnection,
  listTailscalePeers,
  setDesktopConnection,
  testRemoteConnection,
} from '../desktop.js';
import { t } from '../i18n.js';
import { Modal } from './Modal/Modal.jsx';
import { AuthCard } from './SignIn.jsx';

function formatError(err) {
  if (!err) return t('요청을 처리하지 못했습니다. 다시 시도해 주세요.');
  return typeof err === 'string' ? err : err.message || String(err);
}

export function ConnectionSettingsCard({ connection, onError, onNotice, defaultSelectedMode, firstRun = false }) {
  const activeMode = connection?.mode || 'local';
  const [selected, setSelected] = useState(defaultSelectedMode || activeMode);
  const [url, setUrl] = useState(connection?.remote_url || '');
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [probe, setProbe] = useState(null);
  const [localError, setLocalError] = useState('');
  const [peersState, setPeersState] = useState(null);
  const [loadingPeers, setLoadingPeers] = useState(false);

  useEffect(() => {
    if (connection?.remote_url && !url) setUrl(connection.remote_url);
  }, [connection?.remote_url]);

  const loadPeers = useCallback(async () => {
    setLoadingPeers(true);
    try {
      setPeersState(await listTailscalePeers());
    } catch {
      setPeersState({ installed: false, running: false, peers: [] });
    } finally {
      setLoadingPeers(false);
    }
  }, []);

  useEffect(() => {
    if (selected === 'remote' && peersState === null) {
      loadPeers();
    }
  }, [selected, peersState, loadPeers]);

  function reportError(message) {
    setLocalError(message);
    onError?.(message);
  }

  async function runTest() {
    setLocalError('');
    setProbe(null);
    setTesting(true);
    try {
      const result = await testRemoteConnection(url);
      setUrl(result.url);
      setProbe(result);
    } catch (err) {
      reportError(formatError(err));
    } finally {
      setTesting(false);
    }
  }

  async function applyMode(targetMode, targetUrl) {
    setLocalError('');
    setBusy(true);
    try {
      await setDesktopConnection(targetMode, targetMode === 'remote' ? targetUrl : null);
      onNotice?.(targetMode === 'remote' ? t('원격 PC에 연결합니다.') : t('이 PC 모드로 전환합니다.'));
    } catch (err) {
      reportError(formatError(err));
      setBusy(false);
    }
  }

  const normalizedSaved = (connection?.remote_url || '').trim();
  const urlChanged = url.trim() !== normalizedSaved;
  const peers = peersState?.peers || [];

  return (
    <section className="settings-card vertical">
      <div className="section-heading">
        {selected === 'remote' ? <Globe size={22} /> : <Monitor size={22} />}
        <div>
          <h2>{t('사용 모드')}</h2>
          <p>{t('이 PC의 서비스를 직접 관리하거나 Tailscale(tailnet)로 다른 PC의 StackPad에 접속해 사용할 수 있습니다.')}</p>
        </div>
      </div>

      <div className="kind-switch" role="radiogroup" aria-label={t('사용 모드 선택')}>
        <button
          type="button"
          role="radio"
          aria-checked={selected === 'local'}
          disabled={busy}
          onClick={() => { setSelected('local'); setLocalError(''); }}
        >
          <Monitor size={14} aria-hidden="true" />
          {t('이 PC')}
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={selected === 'remote'}
          disabled={busy}
          onClick={() => { setSelected('remote'); setLocalError(''); }}
        >
          <Globe size={14} aria-hidden="true" />
          {t('원격 PC (Tailscale)')}
        </button>
      </div>

      {selected === 'local' ? (
        <div className="flex flex-col gap-2.5">
          <p className="optional">
            {firstRun
              ? t('이 PC에서 StackPad 엔진을 시작하고 Google 로그인 초기 설정을 진행합니다.')
              : activeMode === 'local'
                ? t('현재 이 PC 모드로 사용 중입니다. 이 PC에서 StackPad 엔진과 서비스를 실행합니다.')
                : t('이 PC의 StackPad 엔진을 시작하고 이 PC 화면으로 전환합니다.')}
          </p>
          {(firstRun || activeMode !== 'local') && (
            <div className="flex flex-wrap items-center justify-end gap-2">
              <button
                type="button"
                className="primary min-h-8 px-3 py-1.5 text-[12px]"
                disabled={busy}
                onClick={() => applyMode('local')}
              >
                {busy && <LoaderCircle className="spin" size={14} />}
                {firstRun ? t('이 PC로 시작하기') : t('이 PC 모드로 전환')}
              </button>
            </div>
          )}
        </div>
      ) : (
        <div className="flex flex-col gap-2.5">
          <p className="optional">
            {t('원격 PC의 StackPad Tailscale 주소를 입력하세요. 원격 모드에서는 이 PC의 로컬 엔진을 실행하지 않습니다.')}
          </p>
          <div className="compact-input-row">
            <input
              type="url"
              aria-label={t('원격 PC Tailscale 주소')}
              placeholder="https://pc-name.tailnet.ts.net:48731"
              value={url}
              disabled={busy}
              autoComplete="off"
              spellCheck={false}
              onChange={e => { setUrl(e.target.value); setProbe(null); setLocalError(''); }}
              onKeyDown={e => { if (e.key === 'Enter' && url.trim() && !busy) applyMode('remote', url); }}
            />
            <button
              type="button"
              className="secondary"
              disabled={busy || testing || !url.trim()}
              onClick={runTest}
            >
              {testing ? <LoaderCircle className="spin" size={14} /> : null}
              {t('연결 테스트')}
            </button>
          </div>

          {peersState && !peersState.installed && (
            <p className="optional">{t('이 PC에 Tailscale이 설치되어 있지 않습니다. 원격 PC에 접속하려면 먼저 Tailscale을 설치하고 로그인해 주세요.')}</p>
          )}
          {peersState?.installed && !peersState.running && (
            <p className="optional">{t('이 PC의 Tailscale이 연결되어 있지 않습니다. Tailscale을 켠 뒤 다시 시도해 주세요.')}</p>
          )}
          {(loadingPeers || peersState?.running) && (
            <div className="flex flex-col gap-1.5">
              <div className="flex items-center justify-between gap-2">
                <span className="optional">{t('StackPad가 실행 중인 Tailnet 기기')}</span>
                <button
                  type="button"
                  className="secondary min-h-7 px-2 py-0.5 text-[11px]"
                  disabled={loadingPeers || busy}
                  onClick={loadPeers}
                >
                  <RefreshCw size={12} className={loadingPeers ? 'spin' : ''} />
                  {t('새로고침')}
                </button>
              </div>
              {peers.length === 0 && (
                <p className="optional" role="status">
                  {loadingPeers
                    ? t('StackPad가 실행 중인 기기를 찾고 있습니다.')
                    : t('StackPad가 응답하는 기기가 없습니다. 원격 PC에서 StackPad와 Tailscale 외부 주소가 켜져 있는지 확인하거나 주소를 직접 입력해 주세요.')}
                </p>
              )}
              <div className="flex flex-wrap gap-1.5">
                {peers.map(peer => {
                  // In remote mode this screen comes from the remote PC, so an older desktop app may not send url.
                  const candidate = peer.url || `https://${peer.dns_name}:48731`;
                  const isPicked = url.trim().toLowerCase().includes(peer.dns_name.toLowerCase());
                  return (
                    <button
                      key={peer.dns_name}
                      type="button"
                      className={`secondary min-h-7 px-2.5 py-1 text-[11px] ${isPicked ? '!border-[#7d896f] !bg-[#d5e0ca] !text-[#3b4f32]' : ''}`}
                      disabled={busy}
                      onClick={() => { setUrl(candidate); setProbe(null); setLocalError(''); }}
                      title={candidate}
                    >
                      <span
                        aria-hidden="true"
                        className={`inline-block size-1.5 rounded-full ${peer.online ? 'bg-[#35a864]' : 'bg-[#a6aba0]'}`}
                      />
                      {peer.name}
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          {probe && (
            <p className="flex items-center gap-1.5 rounded-md border border-[#b6cab0] bg-[#e2ecdc] px-2.5 py-2 text-[11px] text-[#3f5935]" role="status">
              <CheckCircle2 size={14} className="shrink-0" />
              {probe.version
                ? t('연결 확인됨: {0} (v{1})', probe.host, probe.version)
                : t('연결 확인됨: {0}', probe.host)}
            </p>
          )}
          {localError && (
            <p role="alert" className="rounded-md bg-[#f0e1df] px-2.5 py-2 text-[11px] leading-[1.6] text-danger-ink">
              {localError}
            </p>
          )}

          <div className="flex flex-wrap items-center justify-end gap-2">
            <button
              type="button"
              className="primary min-h-8 px-3 py-1.5 text-[12px]"
              disabled={busy || testing || !url.trim() || (!firstRun && activeMode === 'remote' && !urlChanged && !connection?.offline_error)}
              onClick={() => applyMode('remote', url)}
            >
              {busy && <LoaderCircle className="spin" size={14} />}
              {firstRun ? t('원격 PC에 연결') : activeMode === 'remote' && !urlChanged ? t('다시 연결') : t('적용 및 연결')}
            </button>
          </div>
        </div>
      )}
    </section>
  );
}

export function ConnectionModal({ isOpen, onClose, connection, onError, onNotice }) {
  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title={t('연결 설정')}
      size="md"
      draggable={false}
    >
      {isOpen && (
        <ConnectionSettingsCard
          connection={connection}
          defaultSelectedMode={connection?.mode === 'remote' ? 'remote' : 'remote'}
          onError={onError}
          onNotice={onNotice}
        />
      )}
    </Modal>
  );
}

export function FirstRunSetupScreen({ logo }) {
  const [connection, setConnection] = useState(null);
  const [error, setError] = useState('');

  useEffect(() => {
    getDesktopConnection().then(info => setConnection(info || { mode: 'local', remote_url: '' }));
  }, []);

  return (
    <AuthCard
      logo={logo}
      wide
      icon={<SlidersHorizontal size={26} />}
      title={t('StackPad 시작하기')}
      description={t('이 PC의 서비스를 직접 관리할지, Tailscale로 다른 PC의 StackPad에 연결할지 선택해 주세요. 원격 PC에 연결하면 이 PC에서 Google OAuth 설정을 하지 않아도 됩니다.')}
      error={error}
      foot={t('나중에 환경 설정에서 언제든 바꿀 수 있어요')}
      caption={t('당신의 서버, 손끝에서.')}
    >
      {connection && (
        <ConnectionSettingsCard
          connection={connection}
          defaultSelectedMode="remote"
          firstRun
          onError={setError}
        />
      )}
    </AuthCard>
  );
}

export function RemoteOfflineScreen({ logo }) {
  const [connection, setConnection] = useState(null);
  const [retrying, setRetrying] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    getDesktopConnection().then(info => {
      setConnection(info);
      if (info?.offline_error) setError(info.offline_error);
    });
  }, []);

  async function retry() {
    if (!connection?.remote_url) return;
    setRetrying(true);
    setError('');
    try {
      await setDesktopConnection('remote', connection.remote_url);
    } catch (err) {
      setError(formatError(err));
      setRetrying(false);
    }
  }

  return (
    <AuthCard
      logo={logo}
      wide
      icon={<WifiOff size={26} />}
      title={t('원격 PC에 연결하지 못했어요')}
      description={
        connection?.remote_url
          ? t('{0}에 연결할 수 없습니다. 원격 PC의 StackPad와 양쪽 Tailscale 상태를 확인하거나 연결 설정을 변경해 주세요.', connection.remote_url)
          : t('원격 PC 연결 정보를 불러오고 있습니다.')
      }
      error={error}
      foot={t('원격 PC 연결 모드')}
    >
      <div className="flex flex-col gap-3">
        {connection?.remote_url && (
          <button type="button" className="primary wide" disabled={retrying} onClick={retry}>
            {retrying ? <LoaderCircle className="spin" size={16} /> : <RefreshCw size={16} />}
            {t('다시 연결')}
          </button>
        )}
        {connection && (
          <ConnectionSettingsCard
            connection={connection}
            defaultSelectedMode="remote"
            onError={setError}
          />
        )}
      </div>
    </AuthCard>
  );
}
