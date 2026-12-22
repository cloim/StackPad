import { chromium, expect } from '@playwright/test';
import fs from 'node:fs/promises';
import path from 'node:path';

// The log viewer must leave the reader where they are, and a tapped phone alert must open its pad.
const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ locale: 'ko-KR', viewport: { width: 1280, height: 930 } });
const errors = [];
page.on('pageerror', error => errors.push(error.message));
const base = { kind: 'local', command: 'node server.js', cwd: 'C:/Users/me/projects', color: '#7db5eb', active: true, status: 'running', desired: 'running', uptime: 120, memory: 42, autostart: false };
const services = [
  { ...base, id: 'api', name: 'API', slot: 0, port: 8000, padset_id: 'default', active: false, status: 'error', error_line: 'ValueError: broken' },
  { ...base, id: 'web', name: 'Web', slot: 0, port: 5173, padset_id: 'second' },
  { ...base, id: 'worker', name: 'Worker', slot: 0, port: 5174, padset_id: 'second' },
];
const groups = [{ id: 'group', name: '통합 패드', member_ids: ['web', 'worker'], slot: 0, color: '#7db5eb', padset_id: 'second', desired: 'running' }];
const lines = Array.from({ length: 400 }, (_, i) => i === 50 ? 'ValueError: broken' : i % 40 === 0 ? `error at ${i}` : `line ${i}`);
let extra = 0;
await page.route('http://stackpad.test/**', async route => {
  const url = new URL(route.request().url());
  if (!url.pathname.startsWith('/api/')) {
    const file = path.resolve('dist', url.pathname === '/' ? 'index.html' : url.pathname.slice(1));
    if (!file.startsWith(path.resolve('dist') + path.sep)) throw new Error('Invalid asset path');
    return route.fulfill({ body: await fs.readFile(file), contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html' });
  }
  if (url.pathname === '/api/events') return route.fulfill({ status: 503, body: 'SSE disabled in mock' });
  const body = url.pathname === '/api/auth' ? { configured: true, authenticated: true }
    : url.pathname === '/api/usage' ? { providers: [] }
    : url.pathname === '/api/services' ? { services, groups, padsets: [{ id: 'default', name: '기본' }, { id: 'second', name: '두 번째' }], links: {} }
    : url.pathname === '/api/settings' ? { onboarding_done: true, data_dir: 'C:/test' }
    : url.pathname.endsWith('/history') ? { interval: 10, cpu: [], memory: [] }
    // Every answer drops the oldest line and adds a new one, as a full buffer does: the line count stays the same.
    : url.pathname === '/api/services/api/logs' ? { reset: true, file: 'a.log', offset: ++extra, text: [...lines.slice(extra), ...Array.from({ length: extra }, (_, i) => `new ${i + 1}`)].join('\n') }
    : url.pathname.endsWith('/logs') ? { reset: true, file: 'a.log', offset: 1, text: `${url.pathname.split('/')[3]} 로그` } : null;
  if (!body) throw new Error(`Unexpected API: ${url.pathname}`);
  await route.fulfill({ json: body });
});
try {
  await page.goto('http://stackpad.test/');
  const logs = page.locator('[data-log-container]');
  const top = () => logs.evaluate(el => el.scrollTop);
  const fromBottom = () => logs.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight);
  const nextAnswer = async () => { const now = extra; await expect.poll(() => extra, { timeout: 8000 }).toBeGreaterThan(now); await page.waitForTimeout(250); };

  // The pad's error line opens the log at that line once.
  await page.getByRole('button', { name: /ValueError: broken/ }).first().click();
  await expect(logs).toContainText('ValueError: broken');
  await expect.poll(top).toBeGreaterThan(500);
  expect(await top()).toBeLessThan(1100);
  await logs.evaluate(el => { el.scrollTop = 3000; });
  await nextAnswer();
  expect(await top()).toBe(3000);
  await page.getByRole('button', { name: '오류만' }).click();
  await nextAnswer();
  await expect(page.getByRole('button', { name: '오류만' })).toHaveAttribute('aria-pressed', 'true');
  await expect(logs).not.toContainText('line 1');
  await page.getByRole('button', { name: '오류만' }).click();

  // Following continues although the number of lines no longer grows.
  await logs.evaluate(el => { el.scrollTop = el.scrollHeight; });
  await nextAnswer();
  await expect(logs).toContainText(`new ${extra}`);
  expect(await fromBottom()).toBeLessThan(30);

  // Fewer matches after filtering keep a valid position.
  await page.getByLabel('로그 검색').fill('e');
  for (let i = 0; i < 20; i++) await page.getByRole('button', { name: '다음 검색 결과' }).click();
  await page.getByRole('button', { name: '오류만' }).click();
  const [position, count] = (await page.getByText(/^\d+\/\d+$/).last().textContent()).split('/').map(Number);
  expect(position).toBeLessThanOrEqual(count);
  await page.keyboard.press('Escape');

  // An alert for one service of a combined pad switches the pad set and opens that service.
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('select-pad', { detail: 'worker' })));
  const detail = page.getByRole('dialog', { name: '통합 패드' });
  await expect(detail.getByRole('tab', { name: 'Worker' })).toHaveAttribute('aria-selected', 'true');
  await expect(logs).toContainText('worker 로그');
  await page.keyboard.press('Escape');
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('select-pad', { detail: 'deleted-pad' })));
  await expect(page.getByRole('dialog')).toHaveCount(0);

  // A tap that starts the app leaves the pad for the screen to pick up.
  await page.addInitScript(() => { window.stackpadAlertPad = 'api'; });
  await page.reload();
  await expect(page.getByRole('dialog', { name: 'API' })).toBeVisible();
  expect(errors).toEqual([]);
  console.log('Log viewer UI: PASS');
} finally {
  await browser.close();
}
