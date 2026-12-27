import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Bell, Code, Folder, Workflow, Gauge, Globe, Languages, History, Monitor, Info, LoaderCircle, MoreVertical, Play, Plus, Power, RefreshCw, ScanSearch, Settings as Gear, Settings2, SlidersHorizontal, Square, Trash2 } from 'lucide-react';
import { Modal } from './components/Modal/Modal.jsx';
import { PadForm } from './components/PadForm.jsx';
import { SelectControl } from './components/SelectControl.jsx';
import { Tabs } from './components/Tabs.jsx';
import { PadsetSettings } from './components/PadsetSettings.jsx';
import { padsetWidget, WidgetArea, WidgetEditor } from './components/PadsetWidgets.jsx';
import { AccountSettings } from './components/AccountSettings.jsx';
import { SceneSettings } from './components/SceneSettings.jsx';
import { LogViewer } from './components/LogViewer.jsx';
import { HistoryChart } from './components/HistoryChart.jsx';
import { ConfirmModal } from './components/ConfirmModal.jsx';
import { Toaster } from './components/Toast.jsx';
import { Tooltip } from './components/Tooltip.jsx';
import { DndContext, DragOverlay, KeyboardSensor, PointerSensor, useDraggable, useDroppable, useSensor, useSensors } from '@dnd-kit/core';
import { SignIn } from './components/SignIn.jsx';
import { ConnectionModal, ConnectionSettingsCard, FirstRunSetupScreen, RemoteOfflineScreen } from './components/ConnectionSettings.jsx';
import { getDesktopConnection, isDesktopApp, isDesktopOfflinePage, isDesktopSetupPage, onOpenConnection, openDesktopUrl, setDesktopAutostart, syncRemoteSession } from './desktop.js';
import { appVersion, clearNativeSession, connectWidget, disconnectWidget, getAlertStatus, isNative, loadServer, nativeHeaders, onAlertPad, serverOrigin, setAlertStatus } from './native.js';
import { PairPhone } from './components/PairPhone.jsx';
import './theme.css';
import './components/Modal/modal.css';
import { LOCALES, locale, setLocale, t } from './i18n.js';
import { connectEvents } from './events.js';
import { clearSession, getSession, sessionHeaders, setSession, takeSessionCode } from './session.js';

document.documentElement.classList.toggle('native-app', isNative);

if (import.meta.env.PROD && window.isSecureContext && 'serviceWorker' in navigator && !window.__TAURI_INTERNALS__ && !isNative) {
  window.addEventListener('load', () => {
    // 새 서비스 워커가 기존 워커를 대신하면 열린 화면도 새 버전으로 다시 불러온다. 첫 설치 때는 다시 불러오지 않는다.
    if (navigator.serviceWorker.controller) navigator.serviceWorker.addEventListener('controllerchange', () => window.location.reload(), { once: true });
    navigator.serviceWorker.register('/sw.js').catch(error => console.warn(t('PWA 등록을 다시 확인해 주세요.'), error));
  });
}

const labels = { stopped: t('중지됨'), starting: t('시작 중'), restarting: t('재시작 중'), running: t('실행 중'), partial: t('일부 실행'), unhealthy: t('응답 이상'), error: t('실행 오류'), external: t('외부 실행'), conflict: t('포트 충돌'), unreachable: t('연결 실패'), checking: t('확인 중') };
const actionLabels = { start: t('시작'), stop: t('종료') };

function lastCommand(last) {
  if (!last) return t('없음');
  const result = last.code === 0 ? t('성공') : last.code === null ? t('응답 없음') : t('실패 (코드 {0})', last.code);
  return t('{0} {1} | {2} 전', actionLabels[last.action], result, timeLabel(Math.max(0, Math.round(Date.now() / 1000 - last.at))));
}
const colors = ['#ef4444', '#da9281', '#f97316', '#be9537', '#e6d3a8', '#facc15', '#daf797', '#22c55e', '#97f7da', '#25bfd0', '#3b82f6', '#a8bbe6', '#a855f7', '#ef3994', '#eea0c7', '#f5f5f4'];
const colorNames = [t('레드'), t('살몬'), t('오렌지'), t('머스터드'), t('베이지'), t('옐로'), t('라임'), t('그린'), t('민트'), t('청록'), t('블루'), t('하늘'), t('퍼플'), t('마젠타'), t('핑크'), t('화이트')];

const desktopRoutes = new Set(['/auth/settings', '/auth/client', '/auth/desktop', '/auth/desktop/claim', '/tailscale', '/tailscale/connect']);

async function api(path, options = {}) {
  let response;
  try {
    const desktop = window.__TAURI_INTERNALS__;
    const localDesktop = desktop?.invoke && window.location.hostname === '127.0.0.1' && window.location.port === '48731';
    if (localDesktop && desktopRoutes.has(path)) {
      const { status, body } = await desktop.invoke('desktop_request', {
        method: options.method || 'GET', path: `/api${path}`, body: options.body || '',
        session: Object.values(sessionHeaders())[0] || '', lang: locale,
      });
      response = new Response(body, { status });
    } else {
      response = await fetch(`${serverOrigin()}/api${path}`, { credentials: 'same-origin', ...options, headers: { 'Content-Type': 'application/json', 'X-StackPad-Lang': locale, ...sessionHeaders(), ...await nativeHeaders(), ...options.headers } });
    }
  } catch {
    throw new Error(navigator.onLine ? t('관리 엔진과 연결을 확인해 주세요.') : t('네트워크 연결 후 다시 시도해 주세요.'));
  }
  let data;
  try { data = await response.json(); } catch { throw new Error(t('엔진 연결을 확인해 주세요.')); }
  if (!response.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map(e => e.msg.replace('Value error, ', '')).join('\n') : data.detail;
    const error = new Error(detail || t('요청을 처리하지 못했습니다. 다시 시도해 주세요.'));
    error.status = response.status;
    throw error;
  }
  return data;
}

function isNewer(candidate, current) {
  const [a, b] = [candidate, current].map(version => version.split('.').map(part => Number(part) || 0));
  for (let i = 0; i < Math.max(a.length, b.length); i++) if ((a[i] || 0) !== (b[i] || 0)) return (a[i] || 0) > (b[i] || 0);
  return false;
}

function timeLabel(seconds) {
  if (seconds < 60) return t('{0}초', seconds);
  if (seconds < 3600) return t('{0}분', Math.floor(seconds / 60));
  return t('{0}시간 {1}분', Math.floor(seconds / 3600), Math.floor(seconds % 3600 / 60));
}

function Logo({ small = false }) {
  return <div className={`grid shrink-0 grid-cols-2 ${small ? 'size-[22px] gap-0.5' : 'size-[30px] gap-[3px] max-tablet:size-6'}`} aria-hidden="true">{['#9caf9f', '#9eb4c3', '#b4a9c6', '#cbb493'].map(color => <span key={color} className="rounded-[3px]" style={{ background: color }} />)}</div>;
}

// Pad badges use one fixed palette: P/D for the environment.
const padBadge = 'inline-block size-[8px] shrink-0 rounded-[4px] bg-(--badge-color) shadow-[0_0_3px_color-mix(in_srgb,var(--badge-color)_60%,transparent)]';
const badgeColors = {
  production: { '--badge-color': '#35D982' },
  development: { '--badge-color': '#AFB1B2' },
};

function DetailScroll({ children, role, id, ariaLabel, ariaLabelledBy }) {
  const scrollRef = useRef(null);
  const trackRef = useRef(null);
  const dragRef = useRef(null);
  const [thumb, setThumb] = useState(null);
  // The custom bar stays quiet until the area is hovered, focused or scrolled.
  const [scrolling, setScrolling] = useState(false);
  const scrollTimer = useRef(null);
  useEffect(() => () => clearTimeout(scrollTimer.current), []);
  const onScroll = () => { measure(); setScrolling(true); clearTimeout(scrollTimer.current); scrollTimer.current = setTimeout(() => setScrolling(false), 900); };

  const measure = useCallback(() => {
    const element = scrollRef.current;
    if (!element) return;
    const overflow = element.scrollHeight - element.clientHeight;
    if (overflow <= 1 || element.clientHeight <= 0) {
      setThumb(null);
      return;
    }
    const trackHeight = trackRef.current?.clientHeight || element.clientHeight;
    const height = Math.min(trackHeight, Math.max(32, trackHeight * element.clientHeight / element.scrollHeight));
    const top = element.scrollTop / overflow * Math.max(0, trackHeight - height);
    setThumb(current => current && current.height === height && current.top === top ? current : { height, top });
  }, []);

  useLayoutEffect(() => {
    const element = scrollRef.current;
    const content = element?.firstElementChild;
    if (!element) return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    if (content) observer.observe(content);
    measure();
    return () => observer.disconnect();
  }, [measure]);

  const jumpToTrack = event => {
    if (event.target !== event.currentTarget) return;
    const element = scrollRef.current;
    const track = trackRef.current;
    if (!element || !track || !thumb) return;
    const maxScroll = element.scrollHeight - element.clientHeight;
    const travel = track.clientHeight - thumb.height;
    if (maxScroll <= 0 || travel <= 0) return;
    const offset = event.clientY - track.getBoundingClientRect().top - thumb.height / 2;
    element.scrollTop = Math.max(0, Math.min(1, offset / travel)) * maxScroll;
  };

  const startThumbDrag = event => {
    const element = scrollRef.current;
    if (!element || !thumb) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    dragRef.current = { pointerId: event.pointerId, startY: event.clientY, startScrollTop: element.scrollTop };
  };

  const moveThumbDrag = event => {
    const element = scrollRef.current;
    const track = trackRef.current;
    const drag = dragRef.current;
    if (!element || !track || !thumb || !drag || drag.pointerId !== event.pointerId) return;
    const travel = track.clientHeight - thumb.height;
    const maxScroll = element.scrollHeight - element.clientHeight;
    if (travel > 0 && maxScroll > 0) element.scrollTop = drag.startScrollTop + (event.clientY - drag.startY) * maxScroll / travel;
  };

  return <div className="group relative -mr-3.5 min-h-0 flex-1 overflow-hidden">
    <div ref={scrollRef} className="absolute inset-0 overflow-auto overscroll-contain pr-[22px] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden" role={role} id={id} aria-label={ariaLabel} aria-labelledby={ariaLabelledBy} tabIndex={0} onScroll={onScroll}>
      <div className="min-h-full">{children}</div>
    </div>
    {thumb && <div ref={trackRef} className={`absolute top-0.5 right-px bottom-0.5 z-[2] w-3 cursor-pointer touch-none rounded-lg border border-[#bec5b2] bg-[#e0e2d8] transition-opacity duration-200 group-focus-within:opacity-100 group-hover:opacity-100 forced-colors:opacity-100 ${scrolling ? 'opacity-100' : 'opacity-0'}`} aria-hidden="true" onPointerDown={jumpToTrack}>
      <span className="absolute inset-x-0.5 top-0 min-h-8 cursor-grab touch-none rounded-md bg-[#7d896f] hover:bg-[#657353] active:cursor-grabbing active:bg-[#566348]" style={{ height: `${thumb.height}px`, transform: `translateY(${thumb.top}px)` }} onPointerDown={startThumbDrag} onPointerMove={moveThumbDrag} onPointerUp={() => { dragRef.current = null; }} onPointerCancel={() => { dragRef.current = null; }} />
    </div>}
  </div>;
}

// Arrow keys move a lifted pad to the nearest empty pad in that direction instead of a fixed pixel step.
function gridCoordinates(event, { context: { droppableRects, droppableContainers, collisionRect } }) {
  const direction = { ArrowRight: [1, 0], ArrowLeft: [-1, 0], ArrowDown: [0, 1], ArrowUp: [0, -1] }[event.code];
  if (!direction || !collisionRect) return undefined;
  event.preventDefault();
  const x = collisionRect.left + collisionRect.width / 2;
  const y = collisionRect.top + collisionRect.height / 2;
  let best = null;
  for (const container of droppableContainers.getEnabled()) {
    const rect = droppableRects.get(container.id);
    if (!rect) continue;
    const dx = rect.left + rect.width / 2 - x;
    const dy = rect.top + rect.height / 2 - y;
    const along = dx * direction[0] + dy * direction[1];
    if (along <= 1) continue;
    const score = along + 2 * Math.abs(dx * direction[1] + dy * direction[0]);
    if (!best || score < best.score) best = { score, rect };
  }
  if (!best) return undefined;
  return { x: best.rect.left + best.rect.width / 2 - collisionRect.width / 2, y: best.rect.top + best.rect.height / 2 - collisionRect.height / 2 };
}

// Shared pad frame; the deck grid stretches every pad to its cell and keeps 2px below for the key shadow.
const padFrame = 'relative flex h-[calc(100%-2px)] min-h-0 w-full min-w-0 flex-col overflow-hidden rounded-md border border-[#c5c4b5] text-left [transition:transform_.14s_ease,filter_.2s_ease] hover:border-[#b7bba9] active:translate-y-px active:shadow-[inset_0_1px_2px_#67705822]';
const stateBadge = {
  running: '#35D982',
  external: '#35D982',
  starting: '#D8D832',
  restarting: '#D8D832',
  checking: '#D8D832',
  partial: '#DDB439',
  error: '#D65A5A',
  unhealthy: '#D65A5A',
  conflict: '#D65A5A',
  unreachable: '#D65A5A',
  stopped: '#AFB1B2',
};

function EmptyPad({ slot, enabled, onRegister }) {
  const { setNodeRef, isOver, active } = useDroppable({ id: `slot-${slot}`, data: { slot }, disabled: !enabled });
  return <button ref={setNodeRef} data-empty-slot={slot} className={`${padFrame} items-center justify-center gap-[9px] bg-[linear-gradient(115deg,#e8e6da,#e4e2d5)] p-4 text-[#6c7663] shadow-[inset_0_1px_0_#fcf9ee,0_1px_1px_#45503b20] hover:bg-[#efecdf] hover:bg-none hover:text-[#7e8c73] max-tablet:gap-2 max-tablet:px-2 max-tablet:py-2.5 short:px-2.5 short:py-1 [&>svg]:size-5 ${isOver ? 'border-2 border-[#7c9a83] bg-[#dce4d4] bg-none text-[#4b7058]' : active ? 'border-dashed border-[#93a68f]' : ''}`} aria-label={t('패드 {0} 서비스 등록', slot + 1)} onClick={onRegister}><Plus size={20} /></button>;
}

function PadMoveHandle({ pad, disabled }) {
  const { setNodeRef, listeners, attributes } = useDraggable({ id: pad.id, data: { name: pad.name }, disabled });
  return <Tooltip content={t('끌거나 스페이스 키를 눌러 빈 패드로 옮길 수 있어요')}><button ref={setNodeRef} {...attributes} {...listeners} data-pad-move className="absolute top-[5px] left-2.5 h-[30px] w-[calc(100%-48px)] cursor-grab touch-none select-none justify-start truncate rounded-[5px] border-0 bg-transparent px-[3px] py-0 text-left text-[16px] font-medium text-ink hover:bg-[#cdd2c344] hover:text-[#354a37] focus-visible:outline-focus focus-visible:outline-offset-0 active:cursor-grabbing max-tablet:top-[3px] max-tablet:left-[7px] max-tablet:h-7 max-tablet:w-[calc(100%-42px)] max-tablet:text-[12px]" disabled={disabled} aria-label={t('{0} 자리 이동', pad.name)}>{pad.name}</button></Tooltip>;
}

function Deck({ services, groups, padsets, padsetId, onPadsetChange, widget, links, loading, settings, refresh, onError, connected, local, scenes = [], sceneProgress = {}, groupProgress = {}, schedules = [], onOpenSceneManager, alertPad, onAlertPadShown }) {
  const [selected, setSelected] = useState(null);
  const [padEditor, setPadEditor] = useState(null);
  const [busy, setBusy] = useState(new Set());
  const [logs, setLogs] = useState('');
  const [logsLoading, setLogsLoading] = useState(false);
  const [deleting, setDeleting] = useState(null);
  const [takeover, setTakeover] = useState(null);
  const [componentId, setComponentId] = useState(null);
  const [targetError, setTargetError] = useState(null);
  const [dragged, setDragged] = useState(null);
  const [stopping, setStopping] = useState(null);
  const [padMenu, setPadMenu] = useState(null);
  const [sceneMenu, setSceneMenu] = useState(null);
  const menuRef = useRef(null);
  const menuTrigger = useRef(null);
  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 4 } }), useSensor(KeyboardSensor, { coordinateGetter: gridCoordinates }));
  const suppressClick = useRef(0);
  const logPane = useRef(null);
  const follow = useRef(true);
  const groupedIds = new Set(groups.flatMap(g => g.member_ids));
  const padStatus = (members, desired = 'stopped') => {
    const active = members.filter(s => s.active);
    const statuses = members.map(s => s.status);
    if (statuses.includes('conflict')) return 'conflict';
    if (active.length === 0 && statuses.includes('external')) return 'external';
    if (active.length === 0 && statuses.includes('restarting')) return 'restarting';
    if (statuses.some(s => ['unhealthy', 'error', 'unreachable'].includes(s))) {
      if (active.length) return 'unhealthy';
      if (desired === 'running') return statuses.includes('error') ? 'error' : 'unreachable';
      return 'stopped';
    }
    if (active.length === 0) return desired === 'running' && statuses.includes('checking') ? 'checking' : 'stopped';
    if (active.length < members.length) return 'partial';
    if (statuses.includes('partial')) return 'partial';
    return statuses.includes('starting') ? 'starting' : 'running';
  };
  const pads = [
    ...services.filter(s => !groupedIds.has(s.id)).map(service => {
      const desired = service.desired || 'stopped';
      return { ...service, desired, rawStatus: service.status, status: padStatus([service], desired) };
    }),
    ...groups.map(group => {
      const members = group.member_ids.map(id => services.find(s => s.id === id)).filter(Boolean);
      const active = members.filter(s => s.active);
      const desired = group.desired || 'stopped';
      const status = padStatus(members, desired);
      const cpu = members.reduce((sum, s) => sum + (s.cpu || 0), 0);
      const memory = members.reduce((sum, s) => sum + (s.memory || 0), 0);
      return { ...group, isGroup: true, desired, members, status, active: active.length > 0, busy: members.some(s => s.busy), pid: active.find(s => s.pid)?.pid, cpu, memory };
    }),
  ];
  const remoteOnly = pad => (pad.isGroup ? pad.members : [pad]).every(s => s.kind === 'remote');
  const current = pads.find(s => s.id === selected);
  const detailServices = current ? (current.isGroup ? current.members : [current]) : [];
  useEffect(() => { setSelected(null); setPadMenu(null); setPadEditor(null); }, [padsetId]);
  // A tapped phone alert names a pad or one service of a combined pad, possibly in another pad set.
  useEffect(() => {
    if (!alertPad || loading) return;
    const pad = pads.find(p => p.id === alertPad || p.member_ids?.includes(alertPad));
    if (pad && pad.padset_id !== padsetId && padsets.some(set => set.id === pad.padset_id)) { onPadsetChange(pad.padset_id); return; }
    if (pad) { setSelected(pad.id); setComponentId(pad.id === alertPad ? null : alertPad); setTargetError(null); }
    onAlertPadShown();
  }, [alertPad, loading, padsetId]);
  const menuPad = padMenu && pads.find(s => s.id === padMenu.id);
  // This PC opens development pads on localhost; other devices and production pads use the domain URL.
  const menuLinks = menuPad ? links[menuPad.id] || {} : {};
  const preferLocal = local && menuPad?.environment !== 'production';
  const menuLinkTarget = preferLocal && menuLinks.local ? 'local'
    : menuLinks.domain ? 'domain' : local && menuLinks.local ? 'local' : null;
  const editingPad = padEditor?.id ? pads.find(s => s.id === padEditor.id) : null;
  const logService = current?.isGroup ? current.members.find(s => s.id === componentId) || current.members[0] : current;
  const logId = logService?.id;
  const remoteLog = logService?.kind === 'remote';
  const [history, setHistory] = useState({ cpu: [], memory: [] });
  const [historyMetric, setHistoryMetric] = useState('cpu');

  useEffect(() => {
    if (!logId || remoteLog || logService?.kind === 'docker' || logService?.kind === 'compose') {
      setHistory({ cpu: [], memory: [] });
      return;
    }
    let disposed = false;
    let timer = null;
    let pending = false;

    async function loadHistory() {
      if (disposed || pending) return;
      pending = true;
      try {
        const data = await api(`/services/${logId}/history`);
        if (!disposed) setHistory(data);
      } catch (_) {} finally { pending = false; }
    }

    function schedule() {
      clearInterval(timer);
      if (document.visibilityState !== 'hidden') {
        timer = setInterval(loadHistory, 10000);
      }
    }

    function onVisibilityChange() {
      if (document.visibilityState === 'visible') {
        loadHistory();
        schedule();
      } else {
        clearInterval(timer);
      }
    }

    loadHistory();
    schedule();
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      disposed = true;
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [logId, remoteLog, logService?.kind]);
  useEffect(() => {
    if (!logId) { setLogs(''); return; }
    let disposed = false;
    let timer = null;
    let pending = false;
    follow.current = true; setLogs(''); setLogsLoading(true);
    let logFile = null;
    let logOffset = null;
    let currentText = '';

    async function load() {
      if (disposed || pending || document.visibilityState === 'hidden') return;
      pending = true;
      try {
        const query = logFile && logOffset !== null ? `?file=${encodeURIComponent(logFile)}&offset=${logOffset}` : '';
        const data = await api(`/services/${logId}/logs${query}`);
        if (disposed) return;
        if (data.unchanged) {
          setLogsLoading(false);
          return;
        }
        if (data.reset) {
          currentText = data.text || '';
        } else {
          currentText += (data.text || '');
        }
        logFile = data.file;
        logOffset = data.offset;
        // Limit buffer size to 400KB and trim to line boundary
        if (currentText.length > 400_000) {
          currentText = currentText.slice(-400_000);
          const firstNewline = currentText.indexOf('\n');
          if (firstNewline !== -1) currentText = currentText.slice(firstNewline + 1);
        }
        setLogs(currentText);
        setLogsLoading(false);
      } catch (error) {
        if (!disposed) { setLogs(error.message); setLogsLoading(false); }
      } finally { pending = false; }
    }

    function schedule() {
      clearInterval(timer);
      if (document.visibilityState !== 'hidden') {
        timer = setInterval(load, remoteLog ? 5000 : 2000);
      }
    }

    function onVisibilityChange() {
      if (document.visibilityState === 'visible') {
        load();
        schedule();
      } else {
        clearInterval(timer);
      }
    }

    load();
    schedule();
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      disposed = true;
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [logId, remoteLog]);
  useEffect(() => {
    if (!padMenu && !sceneMenu) return;
    const close = () => { setPadMenu(null); setSceneMenu(null); };
    window.addEventListener('resize', close);
    return () => window.removeEventListener('resize', close);
  }, [padMenu, sceneMenu]);
  async function triggerScene(scene, action = 'start') {
    setSceneMenu(null);
    if (!connected) return;
    try {
      await api(`/scenes/${scene.id}/${action}`, { method: 'POST' });
    } catch (e) {
      onError(e.message, { label: t('다시 시도'), run: () => triggerScene(scene, action) });
    }
  }
  function openSceneMenu(e, scene) {
    e.stopPropagation();
    menuTrigger.current = e.currentTarget;
    const rect = e.currentTarget.getBoundingClientRect();
    setSceneMenu({
      scene,
      style: {
        left: `${Math.min(window.innerWidth - 180, Math.max(10, rect.left))}px`,
        top: `${rect.bottom + 6}px`
      }
    });
  }
  useEffect(() => { if (logPane.current && follow.current) logPane.current.scrollTop = logPane.current.scrollHeight; }, [logs]);
  async function toggle(service, { takeover: takeoverConfirmed = false, stopConfirmed = false } = {}) {
    if (Date.now() < suppressClick.current) return;
    if (busy.has(service.id) || !connected) return;
    if (!service.active && service.status === 'external' && !takeoverConfirmed) { setTakeover(service); return; }
    // A production pad stops real users' service, so one stray click must not stop it.
    if (service.active && service.environment === 'production' && !stopConfirmed) { setStopping(service); return; }
    setBusy(value => new Set([...value, service.id]));
    const wasActive = service.active;
    try {
      await api(`/${service.isGroup ? 'groups' : 'services'}/${service.id}/${wasActive ? 'stop' : 'start'}${takeoverConfirmed ? '?takeover=true' : ''}`, { method: 'POST' });
      await refresh();
    }
    catch (e) {
      onError(e.message, { label: t('다시 시도'), run: () => toggle(service, { takeover: takeoverConfirmed, stopConfirmed: true }) });
    } finally { setBusy(value => { const next = new Set(value); next.delete(service.id); return next; }); }
  }
  async function restart(service) {
    setBusy(value => new Set([...value, service.id]));
    try {
      await api(`/services/${service.id}/restart`, { method: 'POST' });
    }
    catch (error) {
      onError(error.message, { label: t('다시 시도'), run: () => restart(service) });
    }
    finally { await refresh(); setBusy(value => { const next = new Set(value); next.delete(service.id); return next; }); }
  }
  async function remove() {
    const service = deleting;
    setDeleting(null);
    try { await api(`/pads/${service.id}`, { method: 'DELETE' }); if (selected === service.id) setSelected(null); refresh(); }
    catch (e) { onError(e.message); }
  }
  async function move(padId, slot) {
    if (!connected || !Number.isInteger(slot) || slot < 0 || slot > 15) return;
    if (pads.some(pad => pad.padset_id === padsetId && pad.slot === slot)) { onError(t('빈 패드로 이동해 주세요.')); return; }
    setBusy(value => new Set([...value, padId]));
    try { await api(`/pads/${padId}/position`, { method: 'PUT', body: JSON.stringify({ slot }) }); await refresh(); }
    catch (error) { onError(error.message); }
    finally { setBusy(value => { const next = new Set(value); next.delete(padId); return next; }); }
  }
  function openPadMenu(event, pad) {
    if (padMenu?.id === pad.id) { setPadMenu(null); return; }
    menuTrigger.current = event.currentTarget;
    // Fixed positioning keeps the menu out of the pad grid's clipping; it opens upward near the bottom edge.
    const rect = event.currentTarget.getBoundingClientRect();
    const right = Math.max(8, window.innerWidth - rect.right);
    const style = rect.bottom + 210 > window.innerHeight ? { right, bottom: window.innerHeight - rect.top + 4 } : { right, top: rect.bottom + 4 };
    setPadMenu({ id: pad.id, style, anchor: rect.left });
  }
  // The menu hangs left from its button; on edge pads it starts at the button instead so it stays inside the window.
  useLayoutEffect(() => {
    const menu = menuRef.current;
    if (!menu || !padMenu) return;
    const box = menu.getBoundingClientRect();
    if (box.left < 8) Object.assign(menu.style, { right: 'auto', left: `${Math.max(8, Math.min(padMenu.anchor, window.innerWidth - box.width - 8))}px` });
    if (box.top < 8) Object.assign(menu.style, { bottom: 'auto', top: '8px' });
  }, [padMenu]);
  function menuKeys(event) {
    if (event.key === 'Escape') { setPadMenu(null); setSceneMenu(null); menuTrigger.current?.focus(); return; }
    if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    const items = [...event.currentTarget.querySelectorAll('button:not(:disabled)')];
    const index = items.indexOf(document.activeElement);
    items[(index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length]?.focus();
  }
  async function openLink(pad, target) {
    setPadMenu(null);
    // The desktop window cannot open browser windows directly: local mode asks the local engine,
    // while remote mode opens the Tailscale/domain URL in this client PC's default browser.
    if (window.__TAURI_INTERNALS__) {
      if (!local) {
        const url = links[pad.id]?.domain || links[pad.id]?.[target];
        if (!url) { onError(t('패드 설정에서 열 주소를 입력해 주세요.')); return; }
        try { await openDesktopUrl(url); }
        catch (error) { onError(error.message || String(error)); }
        return;
      }
      try { await api(`/pads/${pad.id}/open`, { method: 'POST', body: JSON.stringify({ target }) }); }
      catch (error) { onError(error.message); }
      return;
    }
    window.open(links[pad.id][target], '_blank', 'noopener,noreferrer');
  }
  async function openInCode(pad) {
    setPadMenu(null);
    try { await api(`/pads/${pad.id}/code`, { method: 'POST' }); }
    catch (error) { onError(error.message); }
  }
  function dragEnd({ active, over }) {
    setDragged(null); suppressClick.current = Date.now() + 400;
    if (over) move(active.id, over.data.current.slot);
  }
  const dragAnnouncements = {
    onDragStart: ({ active }) => t('{0} 패드를 들었습니다. 방향키로 빈 패드를 고르세요.', active.data.current.name),
    onDragOver: ({ over }) => over ? t('패드 {0} 위치입니다.', over.data.current.slot + 1) : t('놓을 수 있는 빈 패드가 아닙니다.'),
    onDragEnd: ({ active, over }) => over ? t('{0} 패드를 패드 {1} 위치로 옮겼습니다.', active.data.current.name, over.data.current.slot + 1) : t('이동을 취소했습니다.'),
    onDragCancel: () => t('이동을 취소했습니다.'),
  };
  const draggedPad = dragged && pads.find(pad => pad.id === dragged);
  return <>
    <section className="flex h-full w-full flex-col gap-3.5 max-tablet:gap-2" aria-label={t('서비스 컨트롤 패드')}>
      <WidgetArea widget={widget} api={api} settings={settings} />
      <div className="flex flex-wrap items-center justify-between gap-3">
        <Tabs label={t('패드셋')} tabs={padsets.map(set => ({ ...set, badge: pads.filter(p => p.padset_id === set.id).length }))} value={padsetId} onChange={onPadsetChange} prefix="padsets" variant="keys" />
        <div className="flex flex-wrap items-center gap-2" aria-label={t('흐름 목록')}>
          {scenes.map(sc => {
            const padIds = sc.pad_ids || [];
            const activeCount = padIds.filter(id => pads.some(p => p.id === id && p.active)).length;
            const totalCount = padIds.length;
            const progress = sceneProgress?.[sc.id];
            const isRunning = progress || (totalCount > 0 && activeCount === totalCount);
            const isPartial = totalCount > 0 && activeCount > 0 && activeCount < totalCount;
            const pct = totalCount > 0 ? (progress ? Math.round(progress.done / progress.total * 100) : Math.round(activeCount / totalCount * 100)) : 0;
            return <div key={sc.id} className="relative inline-flex items-center overflow-hidden rounded-full border border-[#bdc8af] bg-[#e0e6d6] pr-1 after:absolute after:bottom-0 after:left-0 after:h-[2px] after:w-(--scene-progress) after:bg-(--scene-color) after:transition-[width] after:duration-300 after:content-['']" style={{ '--scene-color': sc.color, '--scene-progress': `${pct}%` }}>
              <Tooltip content={t("클릭하면 '{0}' 흐름을 시작합니다. 정지와 설정은 옆 메뉴에 있어요.", sc.name)}><button
                type="button"
                className={`inline-flex cursor-pointer items-center gap-1.5 rounded-full border-0 py-1 pr-2 pl-2.5 text-[12px] ${isRunning ? 'bg-[#d1dcc6]' : 'bg-transparent'}`}
                onClick={() => triggerScene(sc, 'start')}
                onContextMenu={e => { e.preventDefault(); openSceneMenu(e, sc); }}
              >
                <span className={`size-2 shrink-0 rounded-full bg-(--scene-color) ${progress ? 'animate-[pulse-dot_1s_infinite_alternate]' : ''}`} />
                <span className="font-medium whitespace-nowrap">{sc.name}</span>
                {totalCount > 0 && <span className="text-[10px] tabular-nums text-[#4f5c48]">{progress ? `${progress.done}/${progress.total}` : `${activeCount}/${totalCount}`}</span>}
              </button></Tooltip>
              <button
                type="button"
                className="inline-flex size-[18px] cursor-pointer items-center justify-center rounded-full border-0 bg-transparent p-0 opacity-60 hover:bg-[#b7c6aa40] hover:opacity-100"
                aria-label={t('{0} 흐름 메뉴', sc.name)}
                aria-haspopup="menu"
                aria-expanded={sceneMenu?.scene.id === sc.id}
                onClick={e => openSceneMenu(e, sc)}
              >
                <MoreVertical size={13} />
              </button>
            </div>;
          })}
        </div>
      </div>
      <DndContext sensors={sensors} accessibility={{ announcements: dragAnnouncements, screenReaderInstructions: { draggable: t('스페이스 키로 패드를 들고 방향키로 빈 패드를 고른 뒤 스페이스 키로 놓습니다. ESC 키로 취소합니다.') } }} onDragStart={({ active }) => setDragged(active.id)} onDragEnd={dragEnd} onDragCancel={() => setDragged(null)}>
      <div data-pads className="grid min-h-0 flex-1 grid-cols-4 grid-rows-4 gap-[15px] rounded-[7px] border border-[#bfc2b6] bg-[#d1d3c9] p-[15px] shadow-[inset_0_1px_3px_#46503d1c,0_1px_0_#fffff4] max-tablet:gap-2 max-tablet:p-2 short:gap-[7px] short:p-1.5" role="tabpanel" id="padsets-panel" aria-labelledby={`padsets-tab-${padsetId}`}>{Array.from({ length: 16 }, (_, slot) => {
        const service = pads.find(s => s.padset_id === padsetId && s.slot === slot);
        if (loading) return <div key={slot} className={`${padFrame} skeleton`} />;
        if (!service) return <EmptyPad key={slot} slot={slot} enabled={connected} onRegister={() => { if (Date.now() >= suppressClick.current) setPadEditor({ slot }); }} />;
        const pending = busy.has(service.id) || service.busy || service.members?.some(s => busy.has(s.id));
        const tags = (service.isGroup ? service.members : [service]).filter(s => s.kind === 'remote' || s.kind === 'docker' || s.kind === 'compose' || s.port);
        const groupProg = groupProgress?.[service.id];
        let stateText = pending ? t('처리 중') : labels[service.status];
        let progressPct = null;
        if (groupProg && groupProg.phase !== 'finished') {
          const { done, total, phase, current_id } = groupProg;
          const curMem = service.members?.find(m => m.id === current_id);
          const memName = curMem?.name || '';
          if (phase === 'stopping') {
            stateText = t('{0}/{1} 정지 중', done + 1, total);
          } else if (phase === 'waiting') {
            stateText = t('{0}/{1} {2} 준비 중', done + 1, total, memName);
          } else {
            stateText = t('{0}/{1} {2} 시작 중', done + 1, total, memName);
          }
          progressPct = Math.round(((done + (phase === 'waiting' ? 0.5 : 0)) / total) * 100);
        }
        const errorLine = service.desired === 'running' ? (service.isGroup ? service.members : [service]).find(s => s.error_line)?.error_line : null;
        const lit = service.status === 'running' || service.status === 'starting';
        return (
            <div
                key={slot}
                data-pad-wrap
                className={`relative min-h-0 min-w-0 rounded-md bg-[#a9ac9f] ${lit ? "shadow-[0_0_0_1px_color-mix(in_srgb,var(--pad-color)_45%,transparent),0_2px_12px_color-mix(in_srgb,var(--pad-color)_50%,transparent)]" : "shadow-[0_1px_2px_#3e493a25]"} ${selected === service.id ? "after:pointer-events-none after:absolute after:-inset-[3px] after:rounded-lg after:border after:border-[#829b83] after:content-['']" : ""} ${dragged === service.id ? "opacity-50" : ""}`}
                style={{ "--pad-color": service.color }}
            >
                <button
                    data-pad-status={service.status}
                    className={`${padFrame} items-start justify-normal gap-0 bg-[linear-gradient(115deg,#eeeadd,#e9e5d7)] px-4 pt-10 pb-4 text-ink shadow-[inset_0_1px_0_#fcf9ee,inset_0_-1px_0_#d2cebd,0_1px_1px_#45503b20] hover:bg-[linear-gradient(115deg,#f2eee2,#ede9dc)] max-tablet:px-2 max-tablet:pt-[35px] max-tablet:pb-2.5 short:px-2.5 short:pt-6 short:pb-1`}
                    disabled={pending || !connected}
                    onClick={() => toggle(service)}
                    aria-label={`${service.name} ${service.active ? t("종료") : t("실행")}`}
                    aria-pressed={!!service.active}
                >
                    <span
                        data-pad-port
                        className="mt-[5px] flex min-h-0 w-full flex-col gap-[3px] overflow-auto font-[Consolas,monospace] text-[10px] text-muted max-tablet:mt-1 short:mt-px short:shrink-0 short:gap-px short:text-[9px]"
                    >
                        {tags.length
                            ? tags.map((s) => (
                                  <span key={s.id} className="block min-w-0 shrink-0 truncate">
                                      {s.name}
                                      {s.kind === "remote"
                                          ? ` @${s.remote.host}`
                                          : s.kind === "docker"
                                            ? ` ${s.container_ports?.length ? s.container_ports.map((port) => `:${port}`).join(", ") : t(":포트 없음")}`
                                            : s.kind === "compose"
                                              ? ` ${s.container_ports?.length ? s.container_ports.map((port) => `:${port}`).join(", ") : s.compose_total ? `${s.compose_running ?? 0}/${s.compose_total}` : t(":포트 없음")}`
                                              : s.port
                                                ? ` :${s.port}`
                                                : t(" :포트 없음")}
                                  </span>
                              ))
                            : t("명령 실행")}
                    </span>
                    <span className="absolute bottom-1.5 left-1.5 flex items-center gap-1.5">
                        <Tooltip content={stateText} side="top">
                            <span data-pad-state className={padBadge} style={{ '--badge-color': stateBadge[service.status] || '#AFB1B2' }} role="img" aria-label={stateText} />
                        </Tooltip>
                        <Tooltip content={service.environment === "production" ? t("운영용") : t("개발용")} side="top">
                            <span
                            data-badge="environment"
                            className={padBadge}
                            style={badgeColors[service.environment === "production" ? "production" : "development"]}
                            role="img"
                            aria-label={service.environment === "production" ? t("운영용") : t("개발용")}
                            />
                        </Tooltip>
                    </span>
                    {progressPct !== null && (
                        <div
                            className="absolute bottom-0 left-0 z-[2] h-[3px] rounded-b-[7px] bg-(--pad-color) transition-[width] duration-200"
                            style={{ width: `${progressPct}%` }}
                        />
                    )}
                </button>
                {errorLine && (
                    <Tooltip content={errorLine}>
                        <button
                            type="button"
                            className="absolute inset-x-2 bottom-7 z-[2] block truncate rounded border border-[#d7aaad] bg-[#efdedd] px-1.5 py-0.5 text-left text-[10px] leading-[1.5] text-[#9d4852] hover:border-[rgba(239,68,68,0.5)] hover:bg-[rgba(239,68,68,0.25)] max-tablet:bottom-11"
                            aria-label={t("{0} 오류 로그 보기: {1}", service.name, errorLine)}
                            onClick={() => {
                                setSelected(service.id);
                                setTargetError(errorLine);
                            }}
                        >
                            {errorLine}
                        </button>
                    </Tooltip>
                )}
                <PadMoveHandle pad={service} disabled={!connected || pending} />
                <Tooltip content={t("상세, 설정, 삭제")}>
                    <button
                        className="absolute top-[3px] right-[3px] size-8 rounded-[3px] border-0 bg-transparent text-[#636b5a] hover:bg-[#d2d5c866] hover:text-[#55654b] [&>svg]:size-3.5 max-tablet:top-px max-tablet:right-px max-tablet:size-[30px] short:top-px short:h-[22px]"
                        onClick={(event) => openPadMenu(event, service)}
                        aria-label={t("{0} 메뉴", service.name)}
                        aria-haspopup="menu"
                        aria-expanded={padMenu?.id === service.id}
                    >
                        <SlidersHorizontal size={13} />
                    </button>
                </Tooltip>
            </div>
        );
      })}</div>
      <DragOverlay dropAnimation={null}>{draggedPad && <div className="flex h-full cursor-grabbing items-center truncate rounded border border-l-[3px] border-[#93a68f] border-l-(--pad-color) bg-raised px-2.5 text-[14px] font-semibold text-ink-strong shadow-[0_10px_24px_#34442b33]" style={{ '--pad-color': draggedPad.color }}>{draggedPad.name}</div>}</DragOverlay>
      </DndContext>
    </section>
    {menuPad && <div className="fixed inset-0 z-[900]" onPointerDown={() => setPadMenu(null)} onContextMenu={event => { event.preventDefault(); setPadMenu(null); }}>
      <div ref={menuRef} className="popover-menu" role="menu" aria-label={t('{0} 메뉴', menuPad.name)} style={padMenu.style} onPointerDown={event => event.stopPropagation()} onKeyDown={menuKeys}>
        <button role="menuitem" autoFocus onClick={() => { setPadMenu(null); setSelected(menuPad.id); setComponentId(null); }}><Info size={14} />{t('상세')}</button>
        <button role="menuitem" disabled={busy.has(menuPad.id)} onClick={() => { setPadMenu(null); setPadEditor({ id: menuPad.id, slot: menuPad.slot }); }}><Settings2 size={14} />{t('설정')}</button>
        {(() => {
          const running = (menuPad.isGroup ? menuPad.members : [menuPad]).some(s => s.kind !== 'remote' && (s.active || s.pid || busy.has(s.id) || s.busy));
          return <button role="menuitem" className="menu-delete" disabled={!connected || busy.has(menuPad.id) || menuPad.busy || running} aria-describedby={running ? 'pad-menu-delete-hint' : undefined} onClick={() => { setPadMenu(null); setDeleting(menuPad); }}><Trash2 size={14} /><span>{t('삭제')}</span>{running && <span className="menu-hint" id="pad-menu-delete-hint" aria-hidden="true">{t('종료 후 삭제할 수 있어요')}</span>}</button>;
        })()}
        {menuLinkTarget && <button role="menuitem" onClick={() => openLink(menuPad, menuLinkTarget)}>{menuLinkTarget === 'domain' ? <Globe size={14} /> : <Monitor size={14} />}{t('브라우저에서 열기')}</button>}
        {settings?.tools?.vscode !== false && (menuPad.isGroup ? menuPad.members : [menuPad]).some(s => !s.kind || s.kind === 'local' || s.kind === 'compose') && <button role="menuitem" disabled={!connected} onClick={() => openInCode(menuPad)}><Code size={14} />{t('VSCode로 열기')}</button>}
      </div>
    </div>}
    {sceneMenu && <div className="fixed inset-0 z-[900]" onPointerDown={() => setSceneMenu(null)} onContextMenu={event => { event.preventDefault(); setSceneMenu(null); }}>
      <div className="popover-menu" role="menu" aria-label={t('{0} 메뉴', sceneMenu.scene.name)} style={sceneMenu.style} onPointerDown={event => event.stopPropagation()} onKeyDown={menuKeys}>
        <button role="menuitem" autoFocus onClick={() => triggerScene(sceneMenu.scene, 'start')}><Play size={14} />{t('흐름 시작')}</button>
        <button role="menuitem" onClick={() => triggerScene(sceneMenu.scene, 'stop')}><Square size={14} />{t('흐름 정지')}</button>
        <button role="menuitem" onClick={() => { setSceneMenu(null); onOpenSceneManager(); }}><Gear size={14} />{t('흐름 설정')}</button>
      </div>
    </div>}
    <Modal isOpen={!!current} onClose={() => { setSelected(null); setTargetError(null); }} title={current?.name || t('서비스 상세')} storageKey="service-detail" size="lg" className="modal-tall [&_.modal-body]:flex [&_.modal-body]:flex-col [&_.modal-body]:gap-3 [&_.modal-body]:overflow-hidden">{current && <>
      {detailServices.length > 1 && <Tabs label={t('등록된 서비스')} tabs={detailServices.map(service => ({ id: service.id, name: service.name, badge: groupProgress?.[current.id]?.current_id === service.id ? t('진행 중') : (service.status === 'unreachable' || service.status === 'error') ? labels[service.status] : undefined }))} value={logId} onChange={setComponentId} prefix="service-detail" />}
      {logService && <DetailScroll role={detailServices.length > 1 ? 'tabpanel' : 'region'} id="service-detail-panel" ariaLabel={detailServices.length > 1 ? undefined : t('서비스 상세')} ariaLabelledBy={detailServices.length > 1 ? `service-detail-tab-${logId}` : undefined}>
        <dl className="[&_dd]:text-[#3a4535] [&_dt]:text-[#6b7564]">
          <div><dt>{t('타입')}</dt><dd>{logService.kind === 'docker' ? t('도커') : logService.kind === 'compose' ? t('도커 컴포즈') : logService.kind === 'remote' ? t('원격 서버') : t('로컬 프로세스')}</dd></div>
          <div><dt>{t('러닝타임')}</dt><dd>{logService.active ? timeLabel(logService.uptime || 0) : labels[logService.rawStatus || logService.status]}</dd></div>
          <div><dt>{t('메모리')}</dt><dd>{logService.memory == null ? t('확인 정보 없음') : `${logService.memory} MB`}</dd></div>
          <div><dt>PID</dt><dd>{logService.pid || logService.external_pid || t('없음')}</dd></div>
          <div><dt>{t('포트')}</dt><dd>{logService.kind === 'docker' || logService.kind === 'compose' ? logService.container_ports?.join(', ') || t('없음') : logService.port || t('없음')}</dd></div>
          {logService.kind === 'docker' && <div><dt>{t('컨테이너 ID')}</dt><dd><code>{logService.container?.slice(0, 12)}</code></dd></div>}
          {logService.kind === 'compose' && <><div><dt>{t('컴포즈 파일')}</dt><dd><code className="break-all">{logService.compose_file}</code></dd></div>{logService.compose_services?.length > 0 && <div><dt>{t('구성 컨테이너')}</dt><dd>{logService.compose_services.map(c => `${c.service || c.name} (${c.state}${c.health ? `/${c.health}` : ''})`).join(', ')}</dd></div>}</>}
          {logService.kind === 'remote' && <><div><dt>{t('호스트')}</dt><dd>{logService.remote.host}</dd></div><div><dt>{t('마지막 확인')}</dt><dd>{logService.checked_ago == null ? t('확인 중') : t('{0} 전', timeLabel(logService.checked_ago))}</dd></div><div><dt>{t('마지막 명령')}</dt><dd>{lastCommand(logService.last)}</dd></div></>}
        </dl>
        {logService.kind !== 'docker' && logService.kind !== 'compose' && logService.kind !== 'remote' && (history.cpu?.length > 0 || history.memory?.length > 0) && (() => {
          const isCpu = historyMetric === 'cpu';
          const list = isCpu ? history.cpu : history.memory;
          const currentVal = list.length > 0 ? list[list.length - 1] : 0;
          const maxVal = list.length > 0 ? Math.max(...list) : 0;
          return (
            <div className="mt-[17px] rounded-[5px] border border-[#bbc7ad] bg-[#dfe6d6] p-3.5 text-[#4e6842] shadow-[inset_0_3px_8px_#0006,0_1px_0_#4c514e] max-tablet:mt-3.5 max-tablet:p-2.5">
              <div className="flex items-center justify-between gap-[5px] font-[Consolas,monospace] text-[9px] tracking-[.7px] text-[#6e8063] max-tablet:text-[7px] [&>span]:truncate">
                <div className="kind-switch gap-0.5 p-0.5 [&_button]:px-2.5 [&_button]:py-[3px] [&_button]:text-[11px] [&_button]:tracking-normal" role="radiogroup" aria-label={t('사용량 지표')}>
                  <button type="button" role="radio" aria-checked={isCpu} onClick={() => setHistoryMetric('cpu')}>CPU</button>
                  <button type="button" role="radio" aria-checked={!isCpu} onClick={() => setHistoryMetric('memory')}>{t('메모리')}</button>
                </div>
                <span>{t('최대: {0}', isCpu ? `${maxVal}%` : `${maxVal} MB`)}</span>
              </div>
              <div data-lcd-value className="mt-3.5 mb-[13px] flex items-baseline gap-2.5 font-[Consolas,monospace] text-[40px] text-[#52724c] [text-shadow:0_0_10px_#a9d6bb20] max-tablet:my-[11px] max-tablet:gap-1.5 max-tablet:text-[29px] [&>span]:font-['Malgun_Gothic',sans-serif] [&>span]:text-[10px] [&>span]:text-[#90ae9c] max-tablet:[&>span]:text-[8px]">
                {currentVal}
                <span>{isCpu ? '%' : 'MB'}</span>
              </div>
              <HistoryChart values={list} interval={history.interval || 10} metric={historyMetric} />
              <div className="flex justify-between border-t border-[#35473d] pt-2.5 font-mono text-[9px] text-[#6e8063] max-tablet:gap-1 max-tablet:text-[7px]">
                <span>{t('{0}분 전', Math.round(((list.length - 1) * (history.interval || 10)) / 60))}</span>
                <span>{t('지금')}</span>
              </div>
            </div>
          );
        })()}
        {(logService.error_line || logService.error || logService.message) && <p className="mt-[15px] text-[10px] leading-[1.7] text-[#5c6654] wrap-anywhere max-tablet:text-[9px]">{logService.error_line || logService.error || logService.message}</p>}
        {logService.last?.output && <pre className="mt-3 h-auto max-h-[120px] rounded-md border border-[#bbc7ad] bg-[#dfe6d6] text-[10px] whitespace-pre-wrap text-[#4e6842] wrap-anywhere" aria-label={t('마지막 명령 출력')}>{logService.last.output}</pre>}
        <div className="mt-[17px] flex gap-2 max-tablet:mt-[13px]"><button className="secondary min-h-8 flex-1 p-1.5 text-[10px] max-tablet:min-h-9 max-tablet:text-[12px]" disabled={!connected || busy.has(current.id) || busy.has(logId) || current.busy || logService.busy} onClick={() => restart(logService)} aria-label={t('{0} 재시작', logService.name)}><RefreshCw size={13} />{t('재시작')}</button></div>
        <LogViewer rawLogs={logs} serviceName={logService?.name} loading={logsLoading} targetErrorLine={targetError} />
      </DetailScroll>}
    </>}</Modal>
    {padEditor && <PadForm pad={editingPad} slot={padEditor.slot} defaultCwd={settings?.recommend_roots?.[0] || ''} tools={settings?.tools} {...{ padsets, padsetId, services, groups, scenes, schedules, api, colors, colorNames, local, onError }} onClose={() => setPadEditor(null)} onSaved={async () => { await refresh(); setSelected(null); }} />}
    <ConfirmModal isOpen={!!takeover} title={t('외부 실행 넘겨받기')} danger={false} confirmLabel={t('종료 후 다시 실행')} message={t('{0} 서버가 StackPad 밖에서 실행 중입니다. 외부에서 실행한 서버를 종료하고 StackPad에서 다시 실행할까요?', takeover?.name)} onCancel={() => setTakeover(null)} onConfirm={() => { const pad = takeover; setTakeover(null); toggle(pad, { takeover: true }); }} />
    <ConfirmModal isOpen={!!stopping} title={t('운영 서비스 종료')} confirmLabel={t('종료')} message={t('{0}은 운영용 패드입니다. 종료하면 이 서비스를 쓰는 사용자의 접속이 끊어집니다. 종료할까요?', stopping?.name)} onCancel={() => setStopping(null)} onConfirm={() => { const pad = stopping; setStopping(null); toggle(pad, { stopConfirmed: true }); }} />
    <ConfirmModal isOpen={!!deleting} title={t('패드 삭제')} confirmLabel={t('삭제')} message={deleting ? t('{0} 패드 등록을 삭제할까요? 실행 로그 파일은 보관됩니다.', deleting.name) + ((deleting.isGroup ? deleting.members : [deleting]).some(s => s.kind === 'docker' || s.kind === 'compose') ? t(' 도커 컨테이너는 그대로 유지됩니다.') : '') + ((deleting.isGroup ? deleting.members : [deleting]).some(s => s.kind === 'remote') ? t(' 원격 서버에서 실행 중인 서비스는 그대로 유지됩니다.') : '') : ''} onCancel={() => setDeleting(null)} onConfirm={remove} />
  </>;
}

function Recommendations({ onRegister, onError }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [hiding, setHiding] = useState(null);
  const errorRef = useRef(onError);
  errorRef.current = onError;
  // Scan once on open and on request; the parent recreates onError on every poll.
  const scan = useCallback(async () => {
    setLoading(true);
    try { setData(await api('/recommendations')); }
    catch (e) { errorRef.current(e.message); } finally { setLoading(false); }
  }, []);
  useEffect(() => { scan(); }, [scan]);
  async function hide(candidate) {
    setHiding(candidate.key);
    try { await api('/recommendations/hidden', { method: 'POST', body: JSON.stringify({ key: candidate.key, name: candidate.name, cwd: candidate.cwd, command: candidate.command }) }); await scan(); }
    catch (e) { onError(e.message); } finally { setHiding(null); }
  }
  return <div>
    <div className="flex items-start justify-between gap-3"><p className="text-[12px] leading-[1.8] text-[#58664f] wrap-anywhere">{data ? t('스캔 폴더: {0}', data.roots.join(', ') || t('없음')) : t('스캔 폴더를 확인하는 중…')}</p><button className="secondary min-h-[34px] shrink-0 px-2.5 py-[7px] text-[11px]" disabled={loading} onClick={scan}><RefreshCw size={14} />{t('다시 스캔')}</button></div>
    {data && !data.roots.length ? <p className="flex min-h-[200px] flex-col items-center justify-center gap-[13px] text-center text-[11px] leading-[1.8] text-[#5c6654] max-tablet:min-h-[172px] max-tablet:gap-2.5 max-tablet:text-[9px]">{t('환경 설정의 등록 추천 탭에서 프로젝트 폴더를 지정하면 그 아래에서 실행 중인 서버를 찾아 드려요.')}</p> : loading && !data ? <p className="flex min-h-[200px] flex-col items-center justify-center gap-[13px] text-center text-[11px] leading-[1.8] text-[#5c6654] max-tablet:min-h-[172px] max-tablet:gap-2.5 max-tablet:text-[9px]">{t('실행 중인 프로세스를 스캔하는 중…')}</p> : data?.candidates.length ? <div className="mt-4 flex flex-col gap-3.5">{data.candidates.map(candidate => <div className="component-row" key={candidate.key}>
      <div><strong>{candidate.name}</strong><p>{candidate.ports.map(port => `:${port}`).join(' ')} | PID {candidate.pid}</p><p><code className="text-[11px] text-[#4e634b] wrap-anywhere">{candidate.command}</code></p><p>{candidate.cwd}</p></div>
      <div className="component-actions"><button className="primary" onClick={() => onRegister(candidate)} aria-label={t('{0} 등록', candidate.name)}>{t('등록')}</button><button className="secondary" disabled={hiding === candidate.key} onClick={() => hide(candidate)} aria-label={t('{0} 숨기기', candidate.name)}>{t('숨기기')}</button></div>
    </div>)}</div> : <p className="flex min-h-[200px] flex-col items-center justify-center gap-[13px] text-center text-[11px] leading-[1.8] text-[#5c6654] max-tablet:min-h-[172px] max-tablet:gap-2.5 max-tablet:text-[9px]">{t('추천할 서비스가 없습니다.')}</p>}
  </div>;
}

// New installs pick their project folder once; it becomes the default working folder and the registration scan folder.
function FolderOnboarding({ onDone, onError }) {
  const [folder, setFolder] = useState('');
  const [busy, setBusy] = useState(false);
  const [hidden, setHidden] = useState(false);
  async function pick() {
    setBusy(true);
    try { const { folder: chosen } = await api('/settings/pick-folder', { method: 'POST' }); if (chosen) setFolder(chosen); }
    catch (e) { onError(e.message); } finally { setBusy(false); }
  }
  async function finish(roots) {
    setBusy(true);
    try { await api('/settings/onboarding', { method: 'PUT', body: JSON.stringify({ roots }) }); await onDone(); }
    catch (e) { onError(e.message); } finally { setBusy(false); }
  }
  return <Modal isOpen={!hidden} onClose={() => setHidden(true)} closeOnOverlayClick={false} title={t('프로젝트 폴더 지정')} size="sm" draggable={false} footer={<><button className="secondary" disabled={busy} onClick={() => finish([])}>{t('나중에')}</button><button className="primary" disabled={busy || !folder.trim()} onClick={() => finish([folder])}>{t('저장')}</button></>}>
    <div className="flex flex-col gap-[18px]"><p className="whitespace-pre-wrap text-[13px] leading-[1.9]">{t('서버 프로젝트를 모아 두는 폴더를 알려 주세요. 서비스를 등록할 때 기본 작업 폴더로 쓰고, 등록 추천이 이 폴더 아래에서 실행 중인 서버를 찾아 드려요.')}</p>
      <div className="compact-input-row"><input aria-label={t('프로젝트 폴더')} value={folder} onChange={e => setFolder(e.target.value)} placeholder="C:\Users\me\projects" /><button type="button" className="secondary" disabled={busy} onClick={pick}><Folder size={14} />{t('폴더 선택')}</button></div>
      <p className="optional">{t('환경 설정의 등록 추천 탭에서 언제든 바꿀 수 있어요.')}</p></div>
  </Modal>;
}

function Settings({ auth, settings, desktopConn, onDesktopConnChange, padsets, services, groups, scenes = [], schedules = [], initialCategory = 'general', refresh, onError, onNotice, onLogout, onDirtyChange }) {
  const [category, setCategory] = useState(initialCategory);
  const [busy, setBusy] = useState(false);
  const [roots, setRoots] = useState(null);
  useEffect(() => { onDirtyChange(roots !== null); return () => onDirtyChange(false); }, [roots !== null]);
  const [phoneAlert, setPhoneAlert] = useState(false);
  useEffect(() => { if (isNative) getAlertStatus().then(setPhoneAlert); }, []);
  async function togglePhoneAlert(enabled) {
    setBusy(true);
    try {
      await setAlertStatus(enabled);
      setPhoneAlert(enabled);
      onNotice(enabled ? t('휴대폰 알림을 켰습니다.') : t('휴대폰 알림을 껐습니다.'));
    } catch (e) {
      onError(e.message);
    } finally {
      setBusy(false);
    }
  }
    async function selectDataDirectory() {
      setBusy(true);
      try {
        const result = await api('/settings/data-directory', { method: 'POST' });
        if (!result.cancelled) { await refresh(); onNotice(t('설정과 로그 저장 위치를 변경했습니다.')); }
      } catch (e) { onError(e.message); } finally { setBusy(false); }
    }
  async function saveRoots() {
    setBusy(true);
    try { await api('/settings/recommend', { method: 'PUT', body: JSON.stringify({ roots: roots.split('\n').map(r => r.trim()).filter(Boolean) }) }); setRoots(null); await refresh(); onNotice(t('등록 추천 스캔 폴더를 저장했습니다.')); }
    catch (e) { onError(e.message); } finally { setBusy(false); }
  }
  async function unhide(entry) {
    setBusy(true);
    try { await api('/recommendations/unhide', { method: 'POST', body: JSON.stringify({ key: entry.key }) }); await refresh(); }
    catch (e) { onError(e.message); } finally { setBusy(false); }
  }
  async function resetHidden() {
    setBusy(true);
    try { await api('/recommendations/hidden', { method: 'DELETE' }); await refresh(); onNotice(t('숨긴 추천을 모두 다시 표시합니다.')); }
    catch (e) { onError(e.message); } finally { setBusy(false); }
  }
  const remoteDesktop = desktopConn?.mode === 'remote';
  async function change(enabled) {
    setBusy(true);
    try {
      if (remoteDesktop) {
        const next = await setDesktopAutostart(enabled);
        onDesktopConnChange?.(current => current ? { ...current, autostart: next } : current);
      } else {
        await api('/settings/autostart', { method: 'PUT', body: JSON.stringify({ enabled }) });
        await refresh();
      }
      onNotice(enabled ? t('Windows 로그인 시 StackPad가 자동으로 실행됩니다.') : t('자동 실행 설정을 해제했습니다.'));
    } catch (e) { onError(e.message || String(e)); } finally { setBusy(false); }
  }
  async function changeUsage(name, enabled) {
    setBusy(true);
    const providers = (settings?.usage_providers || []).filter(item => item !== name).concat(enabled ? [name] : []);
    try { await api('/settings/usage', { method: 'PUT', body: JSON.stringify({ providers }) }); await refresh(); }
    catch (e) { onError(e.message); } finally { setBusy(false); }
  }
  async function changeRetention(days) {
    setBusy(true);
    try {
      await api('/settings/log-retention', { method: 'PUT', body: JSON.stringify({ days: Number(days) }) });
      await refresh();
      onNotice(t('로그 보관 기간을 설정했습니다.'));
    } catch (e) { onError(e.message); } finally { setBusy(false); }
  }
  async function changeNotifications(key, value) {
    setBusy(true);
    const current = settings?.notifications || { crash: true, unhealthy: true, schedule: true };
    const next = { ...current, [key]: value };
    try {
      await api('/settings/notifications', { method: 'PUT', body: JSON.stringify(next) });
      await refresh();
      onNotice(t('알림 설정을 반영했습니다.'));
    } catch (e) { onError(e.message); } finally { setBusy(false); }
  }
  return <>
    <Tabs label={t('환경 설정 카테고리')} tabs={[{ id: 'general', name: t('일반') }, { id: 'recommend', name: t('등록 추천') }, { id: 'padsets', name: t('패드셋') }, { id: 'account', name: t('계정') }]} value={category} onChange={setCategory} prefix="settings" />
    <div className="flex flex-col gap-2.5 pt-3" role="tabpanel" id="settings-panel" aria-labelledby={`settings-tab-${category}`}>
    {category === 'general' && <>{desktopConn && <ConnectionSettingsCard connection={desktopConn} onError={onError} onNotice={onNotice} />}
    <section className="settings-card"><div className="settings-icon"><Power size={22} /></div><div><h2>{t('Windows 로그인 시 자동 실행')}</h2>{remoteDesktop && <p className="optional">{t('이 PC에서 Windows 로그인 시 StackPad를 자동 실행합니다.')}</p>}</div><button className={`switch ${(remoteDesktop ? desktopConn?.autostart : settings?.autostart) ? 'on' : ''}`} role="switch" aria-checked={!!(remoteDesktop ? desktopConn?.autostart : settings?.autostart)} aria-label={t('Windows 로그인 시 자동 실행')} disabled={busy || (!remoteDesktop && !settings)} onClick={() => change(!(remoteDesktop ? desktopConn?.autostart : settings?.autostart))}><span /></button></section>
    <section className="settings-card"><div className="settings-icon"><Languages size={22} /></div><div><h2>{t('언어')}</h2></div><div className="ml-auto w-[130px] shrink-0"><SelectControl aria-label={t('언어')} value={locale} onChange={e => setLocale(e.target.value)}>
      {LOCALES.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
    </SelectControl></div></section>
    <section className="settings-card"><div className="settings-icon"><History size={22} /></div><div><h2>{t('로그 보관 기간')}</h2><p className="optional">{t('지정된 기간이 지난 서비스 및 엔진 로그를 자동 삭제합니다.')}</p></div><div className="ml-auto w-[130px] shrink-0"><SelectControl aria-label={t('로그 보관 기간')} value={settings?.log_retention_days ?? 14} disabled={busy || !settings} onChange={e => changeRetention(e.target.value)}>
      <option value={7}>{t('7일')}</option>
      <option value={14}>{t('14일')}</option>
      <option value={30}>{t('30일')}</option>
      <option value={90}>{t('90일')}</option>
      <option value={0}>{t('무제한')}</option>
    </SelectControl></div></section>
    {isNative && <section className="settings-card vertical"><div className="flex flex-wrap items-center justify-end gap-2"><div className="section-heading mr-auto min-w-[220px] flex-1"><Bell size={22} /><div><h2>{t('휴대폰 알림 받기')}</h2><p>{t('PC의 서비스가 비정상 종료되거나 상태 확인에 실패했을 때 알림을 받습니다.')}</p></div></div><button className={`switch ${phoneAlert ? 'on' : ''}`} role="switch" aria-checked={phoneAlert} aria-label={t('휴대폰 알림 받기')} disabled={busy} onClick={() => togglePhoneAlert(!phoneAlert)}><span /></button></div><p className="optional">{t('백그라운드에서 끊김 없이 알림을 받으려면 휴대폰 설정에서 StackPad의 배터리 최적화를 제외해 주세요.')}</p></section>}
    <section className="settings-card vertical"><div className="section-heading"><Bell size={22} /><div><h2>{t('장애 및 예약 알림')}</h2><p>{t('서비스가 예기치 않게 종료되거나 상태 확인에 실패했을 때, 그리고 예약이 실행되었을 때 알림을 보냅니다.')}</p></div></div>
      <div className="flex flex-wrap gap-2.5">
        <label className="usage-switch"><span>{t('비정상 종료')}</span><button type="button" className={`switch ${settings?.notifications?.crash !== false ? 'on' : ''}`} role="switch" aria-checked={settings?.notifications?.crash !== false} aria-label={t('비정상 종료 알림')} disabled={busy || !settings} onClick={() => changeNotifications('crash', settings?.notifications?.crash === false)}><span /></button></label>
        <label className="usage-switch"><span>{t('응답 이상')}</span><button type="button" className={`switch ${settings?.notifications?.unhealthy !== false ? 'on' : ''}`} role="switch" aria-checked={settings?.notifications?.unhealthy !== false} aria-label={t('응답 이상 알림')} disabled={busy || !settings} onClick={() => changeNotifications('unhealthy', settings?.notifications?.unhealthy === false)}><span /></button></label>
        <label className="usage-switch"><span>{t('예약 실행')}</span><button type="button" className={`switch ${settings?.notifications?.schedule !== false ? 'on' : ''}`} role="switch" aria-checked={settings?.notifications?.schedule !== false} aria-label={t('예약 실행 알림')} disabled={busy || !settings} onClick={() => changeNotifications('schedule', settings?.notifications?.schedule === false)}><span /></button></label>
      </div></section>
    <section className="settings-card vertical"><div className="section-heading"><Gauge size={22} /><div><h2>{t('AI 사용량')}</h2><p>{t('이 PC에 로그인된 AI CLI의 사용 한도를 패드 위와 휴대폰 위젯에 표시합니다. 각 CLI의 비공개 API를 읽기만 하므로 응답 형식이 바뀌면 표시되지 않을 수 있어요.')}</p></div></div>
      <div className="flex flex-wrap gap-2.5">{[['claude', 'Claude Code'], ['codex', 'Codex'], ['antigravity', 'Antigravity']].map(([id, name]) => <label key={id} className="usage-switch"><span>{name}</span><button type="button" className={`switch ${settings?.usage_providers?.includes(id) ? 'on' : ''}`} role="switch" aria-checked={!!settings?.usage_providers?.includes(id)} aria-label={t('{0} 사용량 표시', name)} disabled={busy || !settings} onClick={() => changeUsage(id, !settings.usage_providers.includes(id))}><span /></button></label>)}</div>
      <p className="optional">{t('Antigravity는 상태줄이 저장한 스냅샷 파일을 읽습니다:')} <code>~/.gemini/antigravity-cli/usage-snapshot.json</code></p></section>
    <section className="settings-card vertical"><div className="flex flex-wrap items-center justify-between gap-2.5"><div className="section-heading mr-auto min-w-[220px] flex-1"><Folder size={18} /><div><h2>{t('설정과 로그 저장 위치')}</h2></div></div><button className="secondary min-h-8 px-[11px] py-1.5 text-[12px]" disabled={busy || !settings?.can_select_data_dir} onClick={selectDataDirectory}>{busy ? t('처리 중…') : t('폴더 선택')}</button></div><code className="path-code">{settings?.data_dir || t('불러오는 중…')}</code><p className="optional">{settings?.can_select_data_dir ? t('빈 폴더를 선택하면 바로 적용됩니다.') : t('StackPad가 실행 중인 PC에서 선택해 주세요.')}</p></section></>}
    {category === 'recommend' && <section className="settings-card vertical"><div className="section-heading"><ScanSearch size={22} /><div><h2>{t('등록 추천 스캔 폴더')}</h2><p>{t('이 폴더 아래에서 실행 중인 Python, Node 서버를 등록 추천 대상으로 찾습니다. 한 줄에 폴더 하나씩 입력하세요.')}</p></div></div><textarea aria-label={t('등록 추천 스캔 폴더')} rows={3} value={roots ?? settings?.recommend_roots?.join('\n') ?? ''} onChange={e => setRoots(e.target.value)} /><div className="flex flex-wrap items-center justify-end gap-2"><button className="primary min-h-8 px-[11px] py-1.5 text-[12px]" disabled={busy || roots === null} onClick={saveRoots}>{t('저장')}</button></div>
      {!!settings?.recommend_hidden?.length && <div className="flex flex-col gap-3 border-t border-[#c7cbbd] pt-[18px]"><div className="flex flex-wrap items-center justify-end gap-2"><h3 className="mr-auto text-[13px] text-heading">{t('숨긴 추천 {0}개', settings.recommend_hidden.length)}</h3><button className="secondary min-h-8 px-[11px] py-1.5 text-[12px]" disabled={busy} onClick={resetHidden}>{t('모두 다시 표시')}</button></div><div className="flex flex-col gap-3.5">{settings.recommend_hidden.map(entry => <div className="component-row" key={entry.key}>
        <div><strong>{entry.name}</strong><p><code className="text-[11px] text-[#4e634b] wrap-anywhere">{entry.command}</code></p><p>{entry.cwd}</p></div>
        <div className="component-actions"><button className="secondary" disabled={busy} onClick={() => unhide(entry)} aria-label={t('{0} 다시 표시', entry.name)}>{t('다시 표시')}</button></div>
      </div>)}</div></div>}</section>}
    {category === 'padsets' && <PadsetSettings {...{ padsets, services, groups, api, refresh, onError }} />}
    {category === 'account' && <AccountSettings {...{ auth, api, onError }} onLogout={onLogout} />}</div>
  </>;
}

function App() {
  const [auth, setAuth] = useState(null);
  const [authError, setAuthError] = useState('');
  const [services, setServices] = useState([]);
  const [groups, setGroups] = useState([]);
  const [padsets, setPadsets] = useState([]);
  const onWidgetSaved = (id, widget) => setPadsets(current => current.map(set => set.id === id ? { ...set, widget } : set));
  const [scenes, setScenes] = useState([]);
  const [sceneProgress, setSceneProgress] = useState({});
  const [groupProgress, setGroupProgress] = useState({});
  const [schedules, setSchedules] = useState([]);
  const [activePadset, setActivePadset] = useState(() => { try { return localStorage.getItem('stackpad-padset') || 'default'; } catch { return 'default'; } });
  const padset = padsets.find(set => set.id === activePadset) ?? padsets[0];
  const padsetId = padset?.id || 'default';
  const widget = padsetWidget(padset);
  function onPadsetChange(id) { setActivePadset(id); try { localStorage.setItem('stackpad-padset', id); } catch { /* 세션 내 선택 유지 */ } }
  const [links, setLinks] = useState({});
  const [registrationSlot, setRegistrationSlot] = useState(null);
  const [sceneManager, setSceneManager] = useState(false);
  const [widgetEditor, setWidgetEditor] = useState(false);
  const [preset, setPreset] = useState(null);
  const [settings, setSettings] = useState(null);
  const [loading, setLoading] = useState(true);
  const [connected, setConnected] = useState(false);
  const [notice, setNotice] = useState(null);
  const [toasts, setToasts] = useState([]);
  const [discardSettings, setDiscardSettings] = useState(false);
  const settingsDirty = useRef(false);
  const [alertPad, setAlertPad] = useState(null);
  const [desktopConn, setDesktopConn] = useState(null);
  const [connectionModal, setConnectionModal] = useState(false);
  useEffect(() => {
    if (!isDesktopApp()) return;
    getDesktopConnection().then(setDesktopConn);
  }, []);
  useEffect(() => onAlertPad(id => { setAlertPad(id); if (!settingsDirty.current) setPanel(null); }), []);
  const [panel, setPanel] = useState(window.location.pathname === '/settings' ? 'settings' : null);
  const [settingsCategory, setSettingsCategory] = useState('general');
  useEffect(() => onOpenConnection(() => {
    if (auth?.authenticated) {
      setSettingsCategory('general');
      setPanel('settings');
    } else {
      setConnectionModal(true);
    }
  }), [auth?.authenticated]);
  useEffect(() => {
    if (desktopConn?.mode === 'remote' && auth?.authenticated) {
      syncRemoteSession(getSession());
    }
  }, [desktopConn?.mode, auth?.authenticated]);
  const inFlight = useRef(false);
  const authInFlight = useRef(false);
  const checkAuth = useCallback(async () => {
    // A phone that has not scanned a PC's QR code yet has no engine to ask.
    if (isNative && !serverOrigin()) { setAuth({ configured: true, owner: true, authenticated: false, email: null, local: false }); return; }
    if (authInFlight.current) return;
    authInFlight.current = true;
    try { setAuth(await api('/auth')); setAuthError(''); } catch (e) { setAuthError(e.message); }
    finally { authInFlight.current = false; }
  }, []);
  useEffect(() => {
    const onVisible = () => { if (document.visibilityState === 'visible') checkAuth(); };
    checkAuth();
    window.addEventListener('focus', checkAuth);
    window.addEventListener('online', checkAuth);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      window.removeEventListener('focus', checkAuth);
      window.removeEventListener('online', checkAuth);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [checkAuth]);
  useEffect(() => {
    if (auth?.authenticated) return;
    const timer = setInterval(() => { if (document.visibilityState === 'visible') checkAuth(); }, 2000);
    return () => clearInterval(timer);
  }, [auth?.authenticated, checkAuth]);
  const [fallback, setFallback] = useState(false);
  const refresh = useCallback(async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    try {
      const [data, info] = await Promise.all([api('/services'), api('/settings')]);
      setServices(data.services);
      setPadsets(data.padsets || []);
      setGroups(data.groups || []);
      setLinks(data.links || {});
      setScenes(data.scenes || []);
      setSceneProgress(data.scene_progress || {});
      setGroupProgress(data.group_progress || {});
      setSchedules(data.schedules || []);
      setSettings(info);
      setConnected(true);
      setLoading(false);
    } catch (e) { setConnected(false); if (e.status === 401) { checkAuth(); } }
    finally { inFlight.current = false; }
  }, [checkAuth]);
  useEffect(() => {
    if (!auth?.authenticated) return;
    refresh();
    const disconnect = connectEvents({
      topics: ['services', 'settings', 'alert', 'progress'],
      onEvent: (topic, data) => {
        if (topic === 'services') {
          setServices(data.services || []);
          setPadsets(data.padsets || []);
          setGroups(data.groups || []);
          setLinks(data.links || {});
          setScenes(data.scenes || []);
          setSceneProgress(data.scene_progress || {});
          setGroupProgress(data.group_progress || {});
          setSchedules(data.schedules || []);
          setConnected(true);
          setLoading(false);
        } else if (topic === 'settings') {
          setSettings(data);
        } else if (topic === 'progress') {
          if (data?.group_id) {
            setGroupProgress(prev => {
              if (data.phase === 'finished') {
                const next = { ...prev };
                delete next[data.group_id];
                return next;
              }
              return { ...prev, [data.group_id]: data };
            });
          }
          if (data?.scene_id) {
            setSceneProgress(prev => {
              if (data.phase === 'finished') {
                const next = { ...prev };
                delete next[data.scene_id];
                return next;
              }
              return { ...prev, [data.scene_id]: data };
            });
          }
        }
      },
      onConnectedChange: val => setConnected(val),
      onFallbackChange: val => setFallback(val),
    });
    return () => disconnect();
  }, [auth?.authenticated, refresh]);
  useEffect(() => {
    if (!auth?.authenticated || !fallback) return;
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') refresh();
    }, 2000);
    return () => clearInterval(timer);
  }, [auth?.authenticated, fallback, refresh]);
  useEffect(() => {
    // The Android app is installed from GitHub Releases, so it checks there for a newer version once per launch.
    // A paired app shows the PC's screen, so compare against the installed APK version instead of APP_VERSION.
    // An APK too old to report its version is treated as outdated.
    if (!auth?.authenticated || !isNative) return;
    // Not every release ships an APK, so compare with the newest release that has one.
    Promise.all([appVersion(), fetch('https://api.github.com/repos/cloim/StackPad/releases?per_page=30').then(response => response.json())]).then(([installed, releases]) => {
      const release = releases.find(item => !item.draft && !item.prerelease && item.assets.some(asset => asset.name === 'StackPad.apk'));
      if (!release) return;
      const latest = String(release.tag_name || '').replace(/^v/, '');
      if (latest && isNewer(latest, installed || '0')) setNotice({ title: t('새 버전이 있어요'), message: t('StackPad {0}을 내려받을 수 있어요. 설치하면 지금 앱 위에 업데이트됩니다.', latest), link: release.html_url });
    }).catch(() => {});
  }, [auth?.authenticated]);
  useEffect(() => {
    if (auth?.authenticated) connectWidget(api).catch(e => console.warn(t('위젯 연결을 다시 확인해 주세요.'), e));
  }, [auth?.authenticated]);
  const toast = (kind, message, action) => setToasts(current => [...current.filter(item => item.message !== message).slice(-2), { id: Date.now() + Math.random(), kind, message, action }]);
  const onError = (message, action) => toast('error', message, action);
  const onNotice = message => toast('success', message);
  const closePanel = () => { if (panel === 'settings' && settingsDirty.current) setDiscardSettings(true); else setPanel(null); };
  async function logout() { try { await disconnectWidget(api); await api('/logout', { method: 'POST' }); clearSession(); await syncRemoteSession(''); await clearNativeSession(); setServices([]); setSettings(null); setLoading(true); checkAuth(); } catch (e) { onError(e.message); } }
  if (!auth) return <div className="flex h-dvh flex-col items-center justify-center gap-5 bg-canvas text-[13px] text-[#515d47]"><Logo /><p>{authError || t('관리 엔진과 연결하고 있어요.')}</p>{authError && <div className="flex flex-wrap items-center justify-center gap-2"><button className="secondary" onClick={checkAuth}><RefreshCw size={16} />{t('다시 연결')}</button>{desktopConn && <button className="secondary" onClick={() => setConnectionModal(true)}><Globe size={16} />{t('연결 설정')}</button>}</div>}<ConnectionModal isOpen={connectionModal} onClose={() => setConnectionModal(false)} connection={desktopConn} onError={onError} onNotice={onNotice} /></div>;
  if (!auth.authenticated) return isNative ? <PairPhone api={api} logo={<Logo />} onPaired={checkAuth} /> : <><SignIn auth={auth} api={api} logo={<Logo />} desktopConn={desktopConn} onOpenConnection={() => setConnectionModal(true)} onLogin={checkAuth} /><ConnectionModal isOpen={connectionModal} onClose={() => setConnectionModal(false)} connection={desktopConn} onError={onError} onNotice={onNotice} /></>;
  const offline = !connected && !loading;
  return <div data-app-shell className="flex h-dvh flex-col overflow-hidden bg-[linear-gradient(115deg,#f2f1e9,#eae9df)] p-4 shadow-[inset_0_1px_0_#fffff5,inset_0_-1px_0_#b8b9ae] max-tablet:p-2.5 short:p-2">
    <header className={`flex h-[54px] shrink-0 items-center gap-4 px-2 max-tablet:gap-2.5 max-tablet:px-[3px] max-[360px]:gap-x-1 ${offline ? 'max-tablet:h-auto max-tablet:flex-wrap max-tablet:gap-y-1' : 'max-tablet:h-[52px]'}`} aria-label={t('공통 도구')}>
      <h1 data-toolbar-brand className="m-0 flex items-center gap-[9px] font-sans text-[25px] font-bold tracking-[-1px] whitespace-nowrap text-[#555c51] max-tablet:gap-[7px] max-tablet:text-[22px] max-tablet:font-black max-tablet:[font-family:'Arial_Black','sans-serif-black',sans-serif] max-tablet:[font-synthesis:weight] max-tablet:[-webkit-text-stroke:.25px_currentColor] [.native-app_&]:font-black [.native-app_&]:[font-family:'Arial_Black','sans-serif-black',sans-serif] [.native-app_&]:[font-synthesis:weight] [.native-app_&]:[-webkit-text-stroke:.25px_currentColor]">StackPad</h1>
      {desktopConn?.mode === 'remote' && desktopConn?.remote_host && <Tooltip content={desktopConn.remote_url}><button type="button" className="secondary min-h-7 max-w-[160px] shrink-0 gap-1.5 rounded-full px-2.5 py-0.5 text-[11px]" onClick={() => { setSettingsCategory('general'); setPanel('settings'); }} aria-label={t('원격 PC 연결 중: {0}', desktopConn.remote_host)}><Globe size={12} aria-hidden="true" /><span className="truncate">{desktopConn.remote_host}</span></button></Tooltip>}
      {offline && <div data-engine-offline className="flex min-w-0 items-center gap-2 rounded border border-warn-line bg-warn-soft py-1 pr-1 pl-2.5 text-[12px] text-warn-ink max-tablet:ml-auto" role="status"><i aria-hidden="true" className="size-[7px] shrink-0 rounded-full bg-[#c08a3e] animate-[pad-pulse_1.5s_infinite]" /><span className="min-w-0 truncate max-tablet:hidden">{t('관리 엔진 연결이 끊겼어요. 다시 연결하는 중입니다.')}</span><button type="button" className="secondary min-h-8 shrink-0 px-2.5 py-0 text-[12px]" onClick={refresh}><RefreshCw size={14} />{t('다시 연결')}</button></div>}
      <div className={`ml-auto flex shrink-0 items-center gap-2.5 max-tablet:gap-1.5 max-[360px]:gap-1 max-[360px]:[&>button]:size-8 ${offline ? 'max-tablet:basis-full max-tablet:justify-end' : ''}`}>
        <Tooltip content={t('등록 추천')}><button className="tool-button" disabled={!connected} onClick={() => setPanel('recommend')} aria-label={t('등록 추천')}><ScanSearch size={17} /></button></Tooltip>
        <Tooltip content={t('서비스 등록')}><button className="tool-button" disabled={!connected} onClick={() => { const slot = Array.from({ length: 16 }, (_, i) => i).find(i => !services.some(s => s.padset_id === padsetId && s.slot === i)); if (slot === undefined) onError(t('빈 패드를 확보해 주세요.')); else setRegistrationSlot(slot); }} aria-label={t('서비스 등록')}><Plus size={17} /></button></Tooltip>
        <Tooltip content={t('흐름 관리')}><button className="tool-button" disabled={!connected} onClick={() => setSceneManager(true)} aria-label={t('흐름 관리')}><Workflow size={17} /></button></Tooltip>
        <Tooltip content={t('위젯 영역 설정')}><button type="button" className="tool-button" disabled={!connected || !padset} onClick={() => setWidgetEditor(true)} aria-label={t('위젯 영역 설정')} aria-haspopup="dialog"><SlidersHorizontal size={17} aria-hidden="true" /></button></Tooltip>
        <Tooltip content={t('환경 설정')}><button className="tool-button" onClick={() => { setSettingsCategory('general'); setPanel('settings'); }} aria-label={t('환경 설정')}><Gear size={17} /></button></Tooltip>
      </div>
    </header>
    <main className="min-h-0 flex-1 overflow-hidden pt-3" aria-label={t('서비스 패드')}><Deck {...{ alertPad, onAlertPadShown: () => setAlertPad(null), padsets, padsetId, onPadsetChange, widget, services, groups, links, loading, settings, refresh, onError, connected, scenes, sceneProgress, groupProgress, schedules }} onOpenSceneManager={() => setSceneManager(true)} local={auth.local} /></main>
    {widgetEditor && padset && <WidgetEditor key={padsetId} padset={padset} widget={widget} api={api} onSaved={onWidgetSaved} onClose={() => setWidgetEditor(false)} onError={onError} />}
    <Modal isOpen={sceneManager} onClose={() => setSceneManager(false)} title={t('흐름 관리')} size="lg" storageKey="scene-manager">
      {sceneManager && <SceneSettings {...{ scenes, services, groups, colors, colorNames, api, refresh, onError }} />}
    </Modal>
    {registrationSlot !== null && <PadForm {...{ padsets, padsetId, schedules, scenes, groups }} defaultCwd={settings?.recommend_roots?.[0] || ''} tools={settings?.tools} slot={registrationSlot} preset={preset} local={auth.local} {...{ services, api, colors, colorNames, onError }} onClose={() => { setRegistrationSlot(null); setPreset(null); }} onSaved={refresh} />}
    <Modal isOpen={!!panel} onClose={closePanel} title={panel === 'settings' ? t('환경 설정') : t('등록 추천')} size="lg" storageKey="common-settings">
      {panel === 'settings' ? <Settings {...{ auth, settings, desktopConn, onDesktopConnChange: setDesktopConn, padsets, services, groups, scenes, schedules, initialCategory: settingsCategory, refresh, onError, onNotice }} onDirtyChange={dirty => { settingsDirty.current = dirty; }} onLogout={() => { setPanel(null); logout(); }} /> : panel === 'recommend' ? <Recommendations onError={onError} onRegister={candidate => { const slot = Array.from({ length: 16 }, (_, i) => i).find(i => !services.some(s => s.padset_id === padsetId && s.slot === i)); if (slot === undefined) { onError(t('빈 패드를 확보해 주세요.')); return; } setPanel(null); setPreset(candidate); setRegistrationSlot(slot); }} /> : null}
    </Modal>
    {settings && !settings.onboarding_done && auth.local && <FolderOnboarding onDone={refresh} onError={onError} />}
    <ConfirmModal isOpen={discardSettings} title={t('저장하지 않은 변경 사항')} confirmLabel={t('버리고 닫기')} message={t('저장하지 않은 변경 사항이 있어요. 버리고 닫을까요?')} onCancel={() => setDiscardSettings(false)} onConfirm={() => { setDiscardSettings(false); settingsDirty.current = false; setPanel(null); }} />
    <Toaster toasts={toasts} onClose={id => setToasts(current => current.filter(item => item.id !== id))} />
    <Modal isOpen={!!notice} onClose={() => setNotice(null)} title={notice?.title || ''} size="sm" draggable={false} footer={<>{notice?.link && <button className="secondary" onClick={() => { window.open(notice.link, '_blank'); setNotice(null); }}>{t('내려받기')}</button>}<button className="primary" onClick={() => setNotice(null)}>{t('확인')}</button></>}><p className="whitespace-pre-wrap text-[13px] leading-[1.9]">{notice?.message}</p></Modal>
  </div>;
}

async function bootstrap() {
  await loadServer().catch(error => console.warn(error));
  const code = takeSessionCode();
  if (code) {
    try {
      const result = await api('/auth/exchange', { method: 'POST', body: JSON.stringify({ code }) });
      if (result?.session) setSession(result.session);
    } catch (error) {
      console.warn(error);
    }
  }
}

if (isDesktopSetupPage()) {
  createRoot(document.getElementById('root')).render(<FirstRunSetupScreen logo={<Logo />} />);
} else if (isDesktopOfflinePage()) {
  createRoot(document.getElementById('root')).render(<RemoteOfflineScreen logo={<Logo />} />);
} else {
  bootstrap().finally(() => createRoot(document.getElementById('root')).render(<App />));
}
