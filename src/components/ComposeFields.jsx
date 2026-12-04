import React, { useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { SelectControl } from './SelectControl.jsx';
import { t } from '../i18n.js';

export function ComposeFields({ value, onChange, readOnly, api }) {
  const [projects, setProjects] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (readOnly) return;
    let current = true;
    setLoading(true); setError('');
    api('/docker/compose-projects')
      .then(data => { if (current) setProjects(data.projects || []); })
      .catch(e => { if (current) setError(e.message); })
      .finally(() => { if (current) setLoading(false); });
    return () => { current = false; };
  }, [api, readOnly, revision]);
  const matched = projects.find(p => p.compose_file.toLowerCase() === (value || '').trim().toLowerCase());
  return <div className="flex min-w-0 flex-col gap-3">
    {!readOnly && <label><span>{t('컴포즈 프로젝트')} <span className="optional">{t('선택')}</span></span><div className="compact-input-row"><SelectControl aria-label={t('컴포즈 프로젝트')} disabled={loading} value={matched?.compose_file || ''} onChange={e => {
      const nextFile = e.target.value;
      if (!nextFile) return;
      const selected = projects.find(p => p.compose_file === nextFile);
      onChange(nextFile, selected);
    }}>
      <option value="">{loading ? t('프로젝트 불러오는 중…') : t('프로젝트 선택 또는 아래에 직접 입력')}</option>
      {projects.map(p => <option value={p.compose_file} key={p.compose_file}>{p.name} | {p.status} | {p.compose_file}</option>)}
    </SelectControl><button type="button" className="secondary" disabled={loading} aria-label={t('컴포즈 프로젝트 새로고침')} onClick={() => setRevision(v => v + 1)}><RefreshCw size={15} className={loading ? 'spin' : ''} /></button></div></label>}
    <label>{t('컴포즈 파일')}<input required readOnly={readOnly} autoCorrect="off" autoCapitalize="none" spellCheck={false} maxLength={500} value={value} onChange={e => onChange(e.target.value, null)} placeholder="D:\PROJECTS\my-app\docker-compose.yml" /></label>
    {error && <p role="alert" className="bg-[#f0e1df] text-[12px] leading-[1.7] text-danger-ink">{error}</p>}
    {!readOnly && !loading && !error && !projects.length && <p className="optional">{t('실행 이력이 없는 프로젝트는 아래에 Compose 파일 경로를 직접 입력할 수 있어요.')}</p>}
  </div>;
}
