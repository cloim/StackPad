import { chromium, expect } from '@playwright/test';

// Run against the production assets served by scripts/padsets-ui-worker.py.
// The shared tray stylesheet is extracted before the main modal stylesheet by Vite.
const base = 'http://127.0.0.1:48743';
const session = process.env.STACKPAD_TEST_SESSION || 'stackpad-ui-test-session';
const browser = await chromium.launch({ headless: true });
let page, padId;
try {
  page = await browser.newPage({ locale: 'ko-KR' });
  await page.context().addInitScript(({ origin, value }) => {
    if (location.origin === origin && !localStorage.getItem('stackpad_session')) localStorage.setItem('stackpad_session', value);
  }, { origin: new URL(base).origin, value: session });
  await page.goto(base);
  const response = await page.request.post(`${base}/api/pads`, {
    headers: { Origin: base, 'X-StackPad-Session': session },
    data: { name: '모달 검증', slot: 1, components: [
      { kind: 'local', name: 'postgres', command: 'echo fixture', cwd: process.cwd() },
      { kind: 'local', name: 'redis', command: 'echo fixture', cwd: process.cwd() },
    ] },
  });
  expect(response.ok(), await response.text()).toBe(true);
  padId = (await response.json()).id;
  await page.reload();
  for (const viewport of [{ width: 1280, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport);
    await page.getByRole('button', { name: '모달 검증 메뉴', exact: true }).click();
    await page.getByRole('menuitem', { name: '상세', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: '모달 검증', exact: true });
    await expect(dialog).toHaveCSS('background-color', 'rgb(239, 238, 229)');
    await expect(dialog.locator('.modal-body')).toHaveCSS('color', 'rgb(77, 87, 70)');
    await expect(dialog.locator('.modal-title')).toHaveCSS('color', 'rgb(68, 78, 64)');
    await expect(dialog.getByRole('tab', { name: 'postgres', exact: true })).toBeVisible();
    await expect(dialog.getByRole('tab', { name: 'redis', exact: true })).toBeVisible();
    expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.screenshot({ path: `.jobs/modal-detail-${viewport.width}.png` });
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
    await page.getByRole('button', { name: '환경 설정', exact: true }).click();
    await expect(page.getByRole('dialog')).toHaveCSS('background-color', 'rgb(239, 238, 229)');
    await page.keyboard.press('Escape');
    await page.getByRole('button', { name: '패드 1 서비스 등록', exact: true }).click();
    await expect(page.getByRole('dialog')).toHaveCSS('background-color', 'rgb(239, 238, 229)');
    await page.keyboard.press('Escape');
  }
  console.log('MODAL THEME PASS: production CSS, group detail tabs, settings, registration, desktop/mobile, Escape');
} finally {
  if (padId) await page.request.delete(`${base}/api/pads/${padId}`, { headers: { Origin: base } });
  await browser.close();
}
