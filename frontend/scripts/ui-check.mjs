// Layout + interaction regression check against a running dev server.
//
// Prereqs: backend up (./run_server.sh) and `npm run dev` in frontend/.
// Run from frontend/:  npm run ui-check
//
// Asserts the bugs that shipped and can silently return:
//   - header items stay on one row (no wrapped stats / collapsed title)
//   - side docks never get clipped off-screen or crush the chat column
//   - suggestion chips never overlap each other
//   - no horizontal document overflow and no console errors/warnings
//   - Modal is a real dialog: role=dialog, scroll lock, focus-in, Esc closes
import { chromium } from 'playwright';

const BASE = process.env.UI_CHECK_URL || 'http://localhost:5173';
const WIDTHS = [1440, 1280, 1024, 768];
const failures = [];
const fail = (m) => failures.push(m);

let notebookId;
try {
  const list = await (await fetch(`${BASE}/api/notebooks`)).json();
  const withSources = list.find((n) => n.sources > 0);
  notebookId = (withSources || list[0])?.id;
} catch {
  console.error(`No server at ${BASE} — start the backend (./run_server.sh) and frontend (npm run dev) first.`);
  process.exit(2);
}

const browser = await chromium.launch();
for (const width of WIDTHS) {
  const ctx = await browser.newContext({ viewport: { width, height: 900 } });
  const page = await ctx.newPage();
  const errs = [];
  page.on('console', (m) => {
    if (m.type() === 'error' || m.type() === 'warning') errs.push(`[${m.type()}] ${m.text().slice(0, 200)}`);
  });
  page.on('pageerror', (e) => errs.push(`[pageerror] ${e.message.slice(0, 200)}`));

  const visit = async (path) => {
    await page.goto(BASE + path, { waitUntil: 'networkidle' }).catch(() => {});
    await page.waitForTimeout(800);
    const { scrollW, clientW } = await page.evaluate(() => ({
      scrollW: document.documentElement.scrollWidth,
      clientW: document.documentElement.clientWidth,
    }));
    if (scrollW > clientW + 1) fail(`${width}px ${path}: horizontal overflow ${scrollW} > ${clientW}`);
  };

  await visit('/');
  await visit('/app');
  await visit(`/app/${notebookId}`);

  const headerBad = await page.evaluate(() =>
    [...(document.querySelector('header')?.children || [])]
      .filter((c) => c.getBoundingClientRect().height > 48)
      .map((c) => c.textContent.trim().slice(0, 24))
  );
  if (headerBad.length) fail(`${width}px header items overflow row: ${headerBad.join(', ')}`);

  const clipped = await page.evaluate(() =>
    [...document.querySelectorAll('aside')]
      .map((el) => el.getBoundingClientRect())
      .filter((r) => r.left < -1 || r.right > window.innerWidth + 1)
      .map((r) => `${Math.round(r.left)}..${Math.round(r.right)}`)
  );
  if (clipped.length) fail(`${width}px docks clipped: ${clipped.join(' ')}`);

  const overlap = await page.evaluate(() => {
    const chips = [...document.querySelectorAll('button')].filter(
      (b) => b.className.includes('min-h-7') && b.textContent.length > 25
    );
    let hits = 0;
    for (let i = 0; i < chips.length; i++)
      for (let j = i + 1; j < chips.length; j++) {
        const a = chips[i].getBoundingClientRect();
        const b = chips[j].getBoundingClientRect();
        if (a.left < b.right && b.left < a.right && a.top < b.bottom - 1 && b.top < a.bottom - 1) hits++;
      }
    return hits;
  });
  if (overlap) fail(`${width}px suggestion chips overlap (${overlap} pairs)`);

  if (width === 1440) {
    const settings = page.locator('button[title="Settings"]').first();
    if (await settings.count()) {
      await settings.click();
      await page.waitForTimeout(300);
      const state = await page.evaluate(() => ({
        dialog: document.querySelectorAll('[role="dialog"]').length,
        locked: getComputedStyle(document.body).overflow === 'hidden',
        focusIn: !!document.activeElement?.closest('[role="dialog"]'),
      }));
      if (!state.dialog) fail('modal: no role=dialog');
      if (!state.locked || !state.focusIn) fail(`modal: scroll lock/focus missing ${JSON.stringify(state)}`);
      await page.keyboard.press('Escape');
      await page.waitForTimeout(250);
      if ((await page.locator('[role="dialog"]').count()) > 0) fail('modal: Esc does not close');
    } else {
      fail('settings button not found');
    }
  }

  for (const e of new Set(errs)) fail(`${width}px console: ${e}`);
  await ctx.close();
}
await browser.close();

if (failures.length) {
  console.error(`UI check failed (${failures.length}):\n- ${failures.join('\n- ')}`);
  process.exit(1);
}
console.log(`UI check passed at ${WIDTHS.join('/')}px.`);
