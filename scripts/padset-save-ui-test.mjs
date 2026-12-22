import { chromium, expect } from '@playwright/test';
import fs from 'node:fs/promises';

const base = 'http://127.0.0.1:48743';
const session = process.env.STACKPAD_TEST_SESSION || 'stackpad-ui-test-session';
const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ locale: 'ko-KR' });
const errors = [];
page.on('pageerror', error => errors.push(error.message));
try {
  await page.context().addInitScript(({ origin, value }) => {
    if (location.origin === origin && !localStorage.getItem('stackpad_session')) localStorage.setItem('stackpad_session', value);
  }, { origin: new URL(base).origin, value: session });
  const request = async (path, data) => {
    const response = await page.request.post(`${base}/api${path}`, { headers: { origin: base, 'X-StackPad-Session': session }, data });
    expect(response.ok(), await response.text()).toBe(true);
    return response.json();
  };
  const target = await request('/padsets', { name: '이동 대상' });
  const settings = await (await page.request.get(`${base}/api/settings`, { headers: { 'X-StackPad-Session': session } })).json();
  for (const count of [1, 2]) {
    const name = count === 1 ? '마지막 단일 패드' : '마지막 통합 패드';
    await request('/pads', { name, slot: 0, components: Array.from({ length: count }, (_, i) => ({ name: `구성 ${i}`, command: 'echo fixture', cwd: settings.data_dir })) });
    await page.goto(base);
    await page.getByRole('tab', { name: '기본', exact: true }).click();
    await page.getByRole('button', { name: `${name} 메뉴`, exact: true }).click();
    await page.getByRole('menuitem', { name: '설정', exact: true }).click();
    const editor = page.getByRole('dialog', { name: '패드 설정', exact: true });
    {
      await editor.getByRole('button', { name: '저장', exact: true }).click();
      await expect(page.getByRole('dialog')).toHaveCount(0);
      await page.getByRole('button', { name: `${name} 메뉴`, exact: true }).click();
      await page.getByRole('menuitem', { name: '상세', exact: true }).click();
      const detail = page.getByRole('dialog', { name, exact: true });
      await expect(detail).toBeVisible();
      await detail.getByRole('button', { name: '닫기', exact: true }).click();
      await page.getByRole('button', { name: `${name} 메뉴`, exact: true }).click();
      await page.getByRole('menuitem', { name: '설정', exact: true }).click();
    }
    await expect(editor.getByRole('combobox', { name: '패드셋', exact: true })).toBeEnabled();
    await editor.getByRole('combobox', { name: '패드셋', exact: true }).selectOption(target.id);
    await editor.getByRole('button', { name: '저장', exact: true }).click();
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect(page.locator('[data-pad-wrap]')).toHaveCount(0);
    await page.getByRole('tab', { name: '이동 대상', exact: true }).click();
    await expect(page.getByRole('button', { name: `${name} 메뉴`, exact: true })).toBeVisible();
    await page.reload();
    await expect(page.getByRole('button', { name: `${name} 메뉴`, exact: true })).toBeVisible();
  }
  const running = await request('/pads', { name: '실행 중 마지막 패드', slot: 0, components: [{ kind: 'docker', name: '컨테이너', container: 'a'.repeat(64) }] });
  await request(`/services/${running.id}/start`);
  await page.goto(base);
  await page.getByRole('tab', { name: '기본', exact: true }).click();
  await page.getByRole('button', { name: '실행 중 마지막 패드 메뉴', exact: true }).click();
  await page.getByRole('menuitem', { name: '설정', exact: true }).click();
  const editor = page.getByRole('dialog', { name: '패드 설정', exact: true });
  await expect(editor.getByLabel('패드 이름', { exact: true })).toBeEditable();
  await editor.getByRole('combobox', { name: '서비스 용도', exact: true }).selectOption('production');
  await editor.getByLabel('도메인 URL', { exact: true }).fill('https://app.example.com/');
  await editor.getByLabel('로컬 URL', { exact: true }).fill('http://localhost:8080/');
  await editor.getByLabel('관리 엔진 시작 시 패드 자동 실행').check();
  await editor.getByRole('tab', { name: '서비스', exact: true }).click();
  await expect(editor.getByRole('button', { name: '서비스 추가', exact: true })).toHaveCount(0);
  await editor.getByRole('tab', { name: '일반', exact: true }).click();
  await editor.getByRole('combobox', { name: '패드셋', exact: true }).selectOption(target.id);
  await expect(editor.getByRole('button', { name: '저장', exact: true })).toBeEnabled();
  await editor.getByRole('button', { name: '저장', exact: true }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  const state = await (await page.request.get(`${base}/api/services`, { headers: { 'X-StackPad-Session': session } })).json();
  const moved = state.services.find(service => service.id === running.id);
  expect(moved.padset_id).toBe(target.id);
  expect(moved.slot).toBe(2);
  expect(moved.active).toBe(true);
  expect(state.services.filter(service => service.padset_id === 'default')).toHaveLength(0);
  expect(moved.environment).toBe('production');
  expect(moved.autostart).toBe(true);
  await page.getByRole('tab', { name: '이동 대상', exact: true }).click();
  const wrap = page.locator('[data-pad-wrap]').filter({ has: page.getByRole('button', { name: '실행 중 마지막 패드 메뉴', exact: true }) });
  await expect(wrap.locator('[data-badge=environment]')).toHaveText('');
  await expect(wrap.locator('[data-badge=environment]')).toHaveCSS('background-color', 'rgb(53, 217, 130)');
  await fs.mkdir('.jobs/live-settings-ui', { recursive: true });
  await page.screenshot({ path: '.jobs/live-settings-ui/desktop.png' });
  await page.addInitScript(() => { window.open = url => { window.lastOpenedUrl = url; }; });
  await page.reload();
  await page.getByRole('button', { name: '실행 중 마지막 패드 메뉴', exact: true }).click();
  await expect(page.getByRole('menuitem', { name: '브라우저에서 열기', exact: true })).toHaveCount(1);
  await page.getByRole('menuitem', { name: '브라우저에서 열기', exact: true }).click();
  expect(await page.evaluate(() => window.lastOpenedUrl)).toBe('https://app.example.com/');
  for (const viewport of [{ width: 390, height: 844 }, { width: 1440, height: 1000 }]) {
    await page.setViewportSize(viewport);
    const badge = await wrap.locator('[data-badge=environment]').boundingBox();
    const menu = await wrap.getByRole('button', { name: '실행 중 마지막 패드 메뉴', exact: true }).boundingBox();
    const box = await wrap.boundingBox();
    expect(badge.y).toBeGreaterThanOrEqual(menu.y + menu.height);
    expect(badge.x).toBeLessThan(box.x + box.width / 2);
    expect(badge.y + badge.height).toBeLessThanOrEqual(box.y + box.height);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: `.jobs/live-settings-ui/${viewport.width}.png` });
  }
  await page.getByRole('button', { name: '실행 중 마지막 패드 메뉴', exact: true }).click();
  await page.getByRole('menuitem', { name: '설정', exact: true }).click();
  await page.getByRole('combobox', { name: '서비스 용도', exact: true }).selectOption('development');
  await page.getByRole('button', { name: '저장', exact: true }).click();
  await expect(page.getByRole('dialog', { name: '패드 설정', exact: true })).toHaveCount(0);
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(wrap.locator('[data-badge=environment]')).toHaveText('');
  await expect(wrap.locator('[data-badge=environment]')).toHaveAttribute('aria-label', '개발용');
  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: 1000 });
    const badge = await wrap.locator('[data-badge=environment]').boundingBox();
    const box = await wrap.boundingBox();
    expect(badge.x).toBeLessThan(box.x + box.width / 2);
    expect(badge.y + badge.height).toBeLessThanOrEqual(box.y + box.height);
    await page.screenshot({ path: `.jobs/live-settings-ui/dev-${width}.png` });
  }
  await page.getByRole('button', { name: '실행 중 마지막 패드 메뉴', exact: true }).click();
  await expect(page.getByRole('menuitem', { name: '브라우저에서 열기', exact: true })).toHaveCount(1);
  await page.getByRole('menuitem', { name: '브라우저에서 열기', exact: true }).click();
  expect(await page.evaluate(() => window.lastOpenedUrl)).toBe('http://localhost:8080/');
  await page.getByRole('button', { name: '실행 중 마지막 패드 메뉴', exact: true }).click();
  await page.getByRole('menuitem', { name: '설정', exact: true }).click();
  await page.getByRole('combobox', { name: '서비스 용도', exact: true }).selectOption('production');
  await page.getByLabel('도메인 URL', { exact: true }).fill('');
  await page.getByRole('button', { name: '저장', exact: true }).click();
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await page.reload();
  await expect(wrap.locator('[data-badge=environment]')).toHaveText('');
  await page.getByRole('button', { name: '실행 중 마지막 패드 메뉴', exact: true }).click();
  await expect(page.getByRole('menuitem', { name: '브라우저에서 열기', exact: true })).toHaveCount(1);
  await page.getByRole('menuitem', { name: '브라우저에서 열기', exact: true }).click();
  expect(await page.evaluate(() => window.lastOpenedUrl)).toBe('http://localhost:8080/');
  await page.route(`**/api/pads/${running.id}/open`, route => route.fulfill({ json: { url: 'http://localhost:8080/' } }));
  await page.evaluate(() => { window.__TAURI_INTERNALS__ = {}; });
  await page.getByRole('button', { name: '실행 중 마지막 패드 메뉴', exact: true }).click();
  const desktopOpen = page.waitForRequest(request => request.url().endsWith(`/api/pads/${running.id}/open`));
  await page.getByRole('menuitem', { name: '브라우저에서 열기', exact: true }).click();
  expect((await desktopOpen).postDataJSON()).toEqual({ target: 'local' });
  await page.evaluate(() => { delete window.__TAURI_INTERNALS__; });
  await request(`/services/${running.id}/stop`);
  await page.goto(`${base}/settings`);
  await expect(page.getByRole('heading', { name: '환경 설정', exact: true })).toBeVisible();
  await expect(page.getByRole('switch', { name: /피드백/ })).toHaveCount(0);
  await expect(page.getByText('이 기기의 피드백', { exact: true })).toHaveCount(0);
  expect(errors).toEqual([]);
  console.log('PASS: last single/group/running pad moves, occupied slots skipped, runtime preserved, live metadata editable, P/D badges and environment-specific browser menu verified on desktop/mobile, no detail modal, persisted after reload');
} finally {
  await browser.close();
}
