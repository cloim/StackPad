import React, { useId, useRef, useState } from 'react';
import { ArrowDown, ArrowUp, Plus, Trash2 } from 'lucide-react';
import { DockerFields } from './DockerFields.jsx';
import { ComposeFields } from './ComposeFields.jsx';
import { SelectControl } from './SelectControl.jsx';
import { Tabs } from './Tabs.jsx';
import { Modal } from './Modal/Modal.jsx';
import { ConfirmModal } from './ConfirmModal.jsx';
import { useFieldError } from './FieldError.jsx';
import { emptyRemote, KindSwitch, RemoteFields } from './RemoteFields.jsx';
import { PadAutomation } from './PadAutomation.jsx';
import { t } from '../i18n.js';

export function PadForm({ pad, preset, services, slot, padsetId = 'default', padsets = [], schedules = [], scenes = [], groups = [], api, colors, colorNames, local, defaultCwd = '', tools, onClose, onSaved, onError }) {
  const initialComponents = pad?.isGroup ? pad.members : pad ? [pad] : preset ? [preset] : [{ name: '', command: '', cwd: defaultCwd, port: '', health_url: '', restart_policy: 'never', restart_max: 3 }];
  const [form, setForm] = useState({ environment: pad?.environment || 'development', name: pad?.name || preset?.name || '', color: pad?.color || colors.find(color => !services.some(s => s.color === color)) || colors[slot % colors.length], autostart: pad?.autostart || false, domain_url: pad?.domain_url || '', local_url: pad?.local_url || '', wait_ready: pad?.wait_ready || false, wait_ready_timeout: pad?.wait_ready_timeout ?? '', slot: pad?.slot ?? slot, padset_id: pad?.padset_id || padsetId, components: initialComponents.map(s => ({ ...(s.id ? { id: s.id } : {}), container: s.container || '', container_name: s.container_name || '', compose_file: s.compose_file || '', kind: s.kind || 'local', name: s.name, command: s.command || '', cwd: s.cwd || defaultCwd, port: s.port || '', health_url: s.health_url || '', restart_policy: s.restart_policy || 'never', restart_max: s.restart_max ?? 3, remote: s.remote || emptyRemote })) });
  const [automation, setAutomation] = useState(() => ({ scenes, schedules: schedules.filter(s => s.target_type === 'scene' || s.target_id === pad?.id) }));
  const initialAutomation = useRef(automation);
  const automationSaved = useRef({ scenes: new Map(scenes.map(s => [s.id, s])), schedules: new Map(automation.schedules.map(s => [s.id, s])), ids: new Map() });
  const savedPad = useRef(null);
  const localPadId = useId();
  const draftPadId = pad?.id || localPadId;
  const automationPad = { id: draftPadId, name: form.name || t('새 패드') };
  const groupedIds = new Set(groups.flatMap(g => g.member_ids));
  const allPads = [...services.filter(s => !groupedIds.has(s.id) && s.id !== draftPadId), ...groups.filter(g => g.id !== draftPadId), automationPad];
  const [tab, setTab] = useState('general');
  const [pending, setPending] = useState(false);
  const [discarding, setDiscarding] = useState(false);
  const initialForm = useRef(form);
  const fieldError = useFieldError();
  const close = () => { if (pending) return; if (form !== initialForm.current || automation !== initialAutomation.current) setDiscarding(true); else onClose(); };
  const running = (pad?.isGroup ? pad.members : pad ? [pad] : []).some(s => s.active || s.pid || s.external_pid || s.status === 'restarting');
  // Remote commands run with this PC's SSH keys, so only this PC may change them.
  const remoteLocked = !local && initialComponents.some(s => s.kind === 'remote');
  const readOnly = running || remoteLocked;
  const common = form;
  const displayed = form.components;
  const set = (key, value) => { if (!pending) setForm(current => ({ ...current, [key]: value })); };
  const patch = (index, values) => set('components', form.components.map((c, i) => i === index ? { ...c, ...values } : c));
  const onDockerChange = (index, containerId, containerObj) => {
    if (readOnly || pending) return;
    const containerName = containerObj?.name || '';
    setForm(current => {
      const target = current.components[index];
      const nextName = target?.name ? target.name : containerName;
      const nextComponents = current.components.map((c, i) => i === index ? { ...c, container: containerId, name: nextName } : c);
      const shouldFillPadName = !current.name.trim();
      return {
        ...current,
        name: shouldFillPadName && containerName ? containerName : current.name,
        components: nextComponents
      };
    });
  };
  const onComposeChange = (index, composeFile, projectObj) => {
    if (readOnly || pending) return;
    const projectName = projectObj?.name || '';
    setForm(current => {
      const target = current.components[index];
      const nextName = target?.name ? target.name : projectName;
      const nextComponents = current.components.map((c, i) => i === index ? { ...c, compose_file: composeFile, name: nextName } : c);
      const shouldFillPadName = !current.name.trim();
      return {
        ...current,
        name: shouldFillPadName && projectName ? projectName : current.name,
        components: nextComponents
      };
    });
  };
  const allRemote = displayed.every(c => c.kind === 'remote');
  const someRemote = displayed.some(c => c.kind === 'remote');
  async function save(event) {
    event.preventDefault();
    if (pending) return;
    const invalid = event.currentTarget.querySelector(':invalid:not(fieldset)');
    if (invalid) setTab(invalid.closest('[data-pad-general]') ? 'general' : 'services');
    if (!fieldError.validate(event.currentTarget)) return;
    setPending(true);
    try {
      const components = form.components.map(c => {
        const base = { ...(c.id ? { id: c.id } : {}), kind: c.kind, name: form.components.length === 1 ? form.name : c.name };
        return c.kind === 'docker' ? { ...base, container: c.container } : c.kind === 'compose' ? { ...base, compose_file: c.compose_file } : c.kind === 'remote' ? { ...base, remote: c.remote } : { ...base, command: c.command, cwd: c.cwd, port: c.port ? Number(c.port) : null, health_url: c.health_url, restart_policy: c.restart_policy || 'never', restart_max: Number(c.restart_max ?? 3) };
      });
      const payload = JSON.stringify({ ...form, wait_ready_timeout: form.wait_ready_timeout === '' || form.wait_ready_timeout === null ? null : Number(form.wait_ready_timeout), autostart: allRemote ? false : form.autostart, components });
      const padId = pad?.id || savedPad.current?.id;
      const result = savedPad.current?.payload === payload ? savedPad.current : await api(`/pads${padId ? `/${padId}` : ''}`, { method: padId ? 'PUT' : 'POST', body: payload });
      savedPad.current = { id: result.id, payload };
      // Track each successful operation so a retry does not duplicate new schedules.
      for (const scene of automation.scenes) {
        if (JSON.stringify(scene) === JSON.stringify(automationSaved.current.scenes.get(scene.id))) continue;
        await api(`/scenes/${scene.id}`, { method: 'PUT', body: JSON.stringify({ name: scene.name, color: scene.color, pad_ids: scene.pad_ids.map(id => id === draftPadId ? result.id : id) }) });
        automationSaved.current.scenes.set(scene.id, scene);
      }
      for (const [id] of automationSaved.current.schedules) {
        if (automation.schedules.some(s => s.id === id)) continue;
        await api(`/schedules/${automationSaved.current.ids.get(id) || id}`, { method: 'DELETE' });
        automationSaved.current.schedules.delete(id);
      }
      for (const schedule of automation.schedules) {
        if (JSON.stringify(schedule) === JSON.stringify(automationSaved.current.schedules.get(schedule.id))) continue;
        const existing = automationSaved.current.schedules.has(schedule.id);
        const id = automationSaved.current.ids.get(schedule.id) || schedule.id;
        const { id: draftId, ...values } = schedule;
        const saved = await api(`/schedules${existing ? `/${id}` : ''}`, { method: existing ? 'PUT' : 'POST', body: JSON.stringify({ ...values, target_id: values.target_type === 'pad' ? result.id : values.target_id }) });
        automationSaved.current.ids.set(draftId, saved.id);
        automationSaved.current.schedules.set(draftId, schedule);
      }
      await onSaved(result.id, form.padset_id); onClose();
    } catch (error) {
      if (savedPad.current) {
        await onSaved(savedPad.current.id, form.padset_id);
        onError(t('패드는 저장됐지만 예약 또는 흐름 반영이 완료되지 않았어요. 저장을 다시 눌러 주세요: {0}', error.message));
      } else onError(error.message);
    }
    finally { setPending(false); }
  }
  return <Modal isOpen onClose={close} closeOnOverlayClick={false} title={pad ? t('패드 설정') : t('서비스 등록')} storageKey="pad-editor" size="lg">
    <form className="flex flex-col gap-[18px] [&_button:disabled]:cursor-default" onSubmit={save} noValidate>
      {readOnly && <p className="rounded-md border border-warn-line bg-warn-soft px-3 py-2.5 text-[12px] leading-[1.6] text-[#6e5129]" role="note">{remoteLocked ? t('원격 서버 서비스는 StackPad가 실행 중인 PC에서만 바꿀 수 있어요.') : t('실행 중인 패드는 실행 방식과 명령을 바꿀 수 없어요. 패드를 종료한 뒤 다시 열어 주세요.')}</p>}
      <Tabs label={t('패드 설정 카테고리')} tabs={[{ id: 'general', name: t('일반') }, { id: 'services', name: t('서비스') }, { id: 'schedules', name: t('예약') }, { id: 'scenes', name: t('흐름') }]} value={tab} onChange={setTab} prefix="pad-editor" />
      <div role="tabpanel" id="pad-editor-panel" aria-labelledby={`pad-editor-tab-${tab}`}>
      <div data-pad-general className="flex flex-col gap-[18px]" hidden={tab !== 'general'}>
        <div className="grid grid-cols-2 items-start gap-4 max-tablet:gap-3 [&>label]:min-w-0"><label>{t('패드셋')}<SelectControl aria-label={t('패드셋')} value={form.padset_id} disabled={pending} onChange={e => {
          const occupied = new Set(services.filter(s => s.padset_id === e.target.value && !(pad?.isGroup ? pad.member_ids : [pad?.id]).includes(s.id)).map(s => s.slot));
          const free = Array.from({ length: 16 }, (_, i) => i).find(i => !occupied.has(i));
          if (free === undefined) { onError(t('선택한 패드셋에 빈 패드를 확보해 주세요.')); return; }
          setForm(current => ({ ...current, padset_id: e.target.value, slot: free }));
        }}>{padsets.map(s => <option value={s.id} key={s.id}>{s.name}</option>)}</SelectControl></label>
        <label>{t('패드 이름')}<input required readOnly={pending} maxLength={40} value={common.name} onChange={e => set('name', e.target.value)} placeholder={t('예: Shop')} autoFocus /></label></div>
        <label>{t('서비스 용도')}<SelectControl aria-label={t('서비스 용도')} value={common.environment || 'development'} disabled={pending} onChange={e => set('environment', e.target.value)}><option value="development">{t('개발용')}</option><option value="production">{t('운영용')}</option></SelectControl></label>
        <div className="grid grid-cols-2 gap-4 max-tablet:grid-cols-1 max-tablet:gap-[18px]">
          <label><span>{t('도메인 URL')} <span className="optional">{(common.environment || 'development') === 'development' ? t('비우면 Tailscale 주소로 자동 결정') : t('선택')}</span></span><input aria-label={t('도메인 URL')} type="url" readOnly={pending} maxLength={1000} value={common.domain_url || ''} onChange={e => set('domain_url', e.target.value)} placeholder="https://app.example.com/" /></label>
          <label><span>{t('로컬 URL')} <span className="optional">{t('비우면 포트로 자동 결정')}</span></span><input aria-label={t('로컬 URL')} type="url" readOnly={pending} maxLength={1000} value={common.local_url || ''} onChange={e => set('local_url', e.target.value)} placeholder="http://localhost:5173/" /></label>
        </div>
        <fieldset className="color-field" disabled={pending}><legend>{t('패드 색상')}</legend><div className="colors">{colors.map((color, index) => <button type="button" key={color} className={form.color === color ? 'selected' : ''} style={{ '--color': color }} onClick={() => set('color', color)} aria-label={colorNames[index]} aria-pressed={form.color === color} />)}</div></fieldset>
        {allRemote ? <p className="optional">{t('원격 서버 서비스는 서버에서 관리하므로 자동 실행 대상에서 제외됩니다.')}</p> : <label className="flex-row items-center gap-2.5 text-[12px] [&>input]:size-4 [&>input]:accent-[#8b715b]"><input type="checkbox" disabled={pending} checked={common.autostart} onChange={e => set('autostart', e.target.checked)} /><span>{t('관리 엔진 시작 시 패드 자동 실행')}{someRemote ? t(' (원격 서버 서비스 제외)') : ''}</span></label>}
        {displayed.length > 1 && <label className="flex-row items-center gap-2.5 text-[12px] [&>input]:size-4 [&>input]:accent-[#8b715b]"><input type="checkbox" disabled={pending} checked={common.wait_ready} onChange={e => set('wait_ready', e.target.checked)} /><span>{t('앞 서비스가 정상 응답한 뒤 다음 서비스 실행')}</span></label>}
        {displayed.length > 1 && common.wait_ready && <label><span>{t('준비 확인 제한 시간(초)')} <span className="optional">{t('비우면 기본값 (Compose 60초, 그 외 30초)')}</span></span><input type="number" min={5} max={600} step={1} readOnly={pending} value={common.wait_ready_timeout} onChange={e => set('wait_ready_timeout', e.target.value)} placeholder="30" /></label>}

      </div>
      <div hidden={tab !== 'services'}><div className="flex flex-col gap-4">{displayed.map((component, index) => {
        const current = component;
        return <section className="flex min-w-0 flex-col gap-4 rounded-lg border border-line bg-card p-[18px] text-[#4d5944] max-tablet:p-3.5" key={component.id || `new-${index}`} aria-label={t('서비스 {0}', index + 1)}>
          <div className="flex items-center justify-between gap-2.5"><h3 className="text-[13px] font-semibold">{t('서비스')} {index + 1}</h3>{displayed.length > 1 && <div className="flex items-center gap-0.5">
            <button className="tool-button max-tablet:w-[30px]" type="button" disabled={readOnly || pending || index === 0} aria-label={t('서비스 {0} 순서 앞으로', index + 1)} onClick={() => { const list = [...form.components]; [list[index - 1], list[index]] = [list[index], list[index - 1]]; set('components', list); }}><ArrowUp size={15} /></button>
            <button className="tool-button max-tablet:w-[30px]" type="button" disabled={readOnly || pending || index === form.components.length - 1} aria-label={t('서비스 {0} 순서 뒤로', index + 1)} onClick={() => { const list = [...form.components]; [list[index + 1], list[index]] = [list[index], list[index + 1]]; set('components', list); }}><ArrowDown size={15} /></button>
            <button className="delete-button h-[38px] w-9 rounded-md text-[#ee8e9c] hover:bg-[#ee8e9c15] max-tablet:w-[30px]" type="button" disabled={readOnly || pending} aria-label={t('서비스 {0} 제거', index + 1)} onClick={() => set('components', form.components.filter((_, i) => i !== index))}><Trash2 size={15} /></button>
          </div>}</div>
          {displayed.length > 1 && <label>{t('서비스 이름')}<input required readOnly={pending} maxLength={40} value={current.name} onChange={e => set('components', form.components.map((c, i) => i === index ? { ...c, name: e.target.value } : c))} placeholder={index === 0 ? t('예: 백엔드') : t('예: 프론트엔드')} /></label>}
          <KindSwitch kind={current.kind} local={local} docker={tools?.docker !== false} disabled={readOnly || pending} onChange={kind => patch(index, { kind })} />
          {current.kind === 'docker' ? <DockerFields value={current.container || ''} containerName={current.container_name || current.name} readOnly={readOnly || pending} api={api} onChange={(containerId, containerObj) => onDockerChange(index, containerId, containerObj)} /> : current.kind === 'compose' ? <ComposeFields value={current.compose_file || ''} readOnly={readOnly || pending} api={api} onChange={(composeFile, projectObj) => onComposeChange(index, composeFile, projectObj)} /> : current.kind === 'remote' ? <RemoteFields value={current.remote || emptyRemote} readOnly={readOnly || pending} api={api} onChange={remote => patch(index, { remote })} /> : <>
          <label>{t('실행 명령')}<textarea required readOnly={readOnly || pending} rows={2} maxLength={2000} value={current.command} onChange={e => set('components', form.components.map((c, i) => i === index ? { ...c, command: e.target.value } : c))} placeholder={t('예: uv run uvicorn main:app --port 8000')} /></label>
          <label>{t('작업 폴더')}<input required readOnly={readOnly || pending} value={current.cwd} onChange={e => set('components', form.components.map((c, i) => i === index ? { ...c, cwd: e.target.value } : c))} placeholder="C:\Users\me\my-app" /></label>
          <div className="flex gap-4 max-tablet:gap-3 [&>label:first-child]:w-[95px] [&>label:first-child]:shrink-0 max-tablet:[&>label:first-child]:w-[77px] [&>label:last-child]:min-w-0 [&>label:last-child]:flex-1 max-tablet:[&>label:last-child_input]:text-[11px]"><label><span>{t('포트')} <span className="optional">{t('선택')}</span></span><input type="number" readOnly={readOnly || pending} min={1} max={65535} value={current.port || ''} onChange={e => set('components', form.components.map((c, i) => i === index ? { ...c, port: e.target.value } : c))} /></label><label><span>{t('상태 확인 URL')} <span className="optional">{t('선택')}</span></span><input type="url" readOnly={pending} value={current.health_url} onChange={e => set('components', form.components.map((c, i) => i === index ? { ...c, health_url: e.target.value } : c))} placeholder="http://127.0.0.1:8000/health" /></label></div>
          <div className="flex gap-4 max-tablet:gap-3 [&>label:first-child]:w-[95px] [&>label:first-child]:shrink-0 max-tablet:[&>label:first-child]:w-[77px] [&>label:last-child]:min-w-0 [&>label:last-child]:flex-1 max-tablet:[&>label:last-child_input]:text-[11px]"><label className="flex-row items-center gap-2.5 text-[12px] [&>input]:size-4 [&>input]:accent-[#8b715b]"><input type="checkbox" disabled={pending} checked={current.restart_policy === 'on-failure'} onChange={e => patch(index, { restart_policy: e.target.checked ? 'on-failure' : 'never' })} /><span>{t('비정상 종료 시 자동 재시작')}</span></label>{current.restart_policy === 'on-failure' && <label>{t('최대 재시작 횟수')}<input type="number" min={1} max={10} disabled={pending} value={current.restart_max ?? 3} onChange={e => patch(index, { restart_max: Math.max(1, Math.min(10, Number(e.target.value) || 1)) })} /></label>}</div>
          </>}
        </section>;
      })}</div>
      {!readOnly && <button className="secondary mt-4 self-start" type="button" disabled={pending || form.components.length >= 16} onClick={() => set('components', [...form.components.map((c, i) => i === 0 && form.components.length === 1 && !c.name ? { ...c, name: form.name } : c), { kind: 'local', name: '', command: '', cwd: form.components.find(c => c.kind !== 'remote')?.cwd || defaultCwd, port: '', health_url: '', restart_policy: 'never', restart_max: 3, remote: emptyRemote }])}><Plus size={16} />{t('서비스 추가')}</button>}
      </div>
      <PadAutomation {...{ tab, colors, colorNames, pending, allPads }} value={automation} onChange={setAutomation} pad={automationPad} />
      </div>
      <div className="form-actions"><button type="button" className="secondary" disabled={pending} onClick={close}>{t('취소')}</button><button className="primary" disabled={pending}>{t('저장')}</button></div>
    </form>
    {fieldError.popover}
    <ConfirmModal isOpen={discarding} title={t('저장하지 않은 변경 사항')} confirmLabel={t('버리고 닫기')} message={t('저장하지 않은 변경 사항이 있어요. 버리고 닫을까요?')} onCancel={() => setDiscarding(false)} onConfirm={() => { setDiscarding(false); onClose(); }} />
  </Modal>;
}
