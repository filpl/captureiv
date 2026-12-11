// Captures 4K (3840x2160) stills and frame sequences of the real app for the promo edit.
const fs = require('fs');
const { setup, login, viewerLogin, BASE, PROJECT, TOKEN } = require('./common');
const OUT = process.argv[2]; const ONLY = process.argv[3] ? process.argv[3].split(',') : null;
const P = encodeURIComponent(PROJECT);
const want = (n) => !ONLY || ONLY.includes(n);
const shot = async (page, name) => { await page.screenshot({ path: `${OUT}/${name}.png` }); console.log('still', name); };
async function seq(page, name, n, step) {
  fs.mkdirSync(`${OUT}/${name}`, { recursive: true });
  const t0 = Date.now();
  for (let i = 0; i < n; i++) { await step(i, n); await page.screenshot({ path: `${OUT}/${name}/${String(i).padStart(4, '0')}.jpg`, type: 'jpeg', quality: 92 }); }
  console.log('seq', name, n, ((Date.now() - t0) / 1000).toFixed(1) + 's');
}
const ease = (x) => x < .5 ? 2 * x * x : 1 - Math.pow(-2 * x + 2, 2) / 2;
async function drag(page, sel, n, dx, dy, i, state) {
  const box = await page.evaluate((sel) => { let best = null; for (const c of document.querySelectorAll(sel)) { const r = c.getBoundingClientRect(); if (r.width * r.height > (best ? best.width * best.height : 0) && getComputedStyle(c).visibility !== 'hidden' && c.offsetParent) best = { x: r.x, y: r.y, width: r.width, height: r.height }; } return best; }, sel);
  const cx = box.x + box.width / 2, cy = box.y + box.height / 2;
  if (i === 0) { await page.mouse.move(cx, cy); await page.mouse.down(); state.last = 0; }
  const f = ease((i + 1) / n);
  await page.mouse.move(cx + dx * f, cy + dy * f, { steps: 2 });
  if (i === n - 1) await page.mouse.up();
}
(async () => {
  const { browser, page } = await setup({ scale: 2 });
  await login(page);
  if (want('dashboard')) { await page.goto(BASE + '/dashboard'); await page.waitForTimeout(2500); await shot(page, 'dashboard'); }
  if (want('capture')) {
    await page.goto(`${BASE}/admin/site-capture?map_project=${P}#routes`); await page.waitForTimeout(3500); await shot(page, 'capture-routes');
    await page.goto(`${BASE}/admin/site-capture?map_project=${P}#photos`); await page.waitForTimeout(3000);
    await page.locator('.photo-pin').first().click().catch(() => {}); await page.waitForTimeout(1500); await shot(page, 'capture-photos');
  }
  if (want('walk')) {
    await page.goto(`${BASE}/walkthrough/view?project=${P}`); await page.waitForTimeout(3500);
    await page.getByRole('button', { name: 'All', exact: true }).click().catch(() => {}); await page.waitForTimeout(1200);
    await shot(page, 'walk-plan-all');
    // zoom into the drawing around the open office
    const plan = await page.locator('.wt-marker').nth(2).boundingBox();
    await page.mouse.move(plan.x, plan.y);
    await seq(page, 'seq-plan-zoom', 60, async (i) => { await page.mouse.wheel(0, -14); await page.waitForTimeout(40); });
    await page.goto(`${BASE}/walkthrough/view?project=${P}`); await page.waitForTimeout(3500);
    await page.locator('.wt-marker').nth(2).focus(); await page.keyboard.press('Enter'); await page.waitForTimeout(6000);
    await shot(page, 'walk-pano');
    const st = {};
    await seq(page, 'seq-pano', 96, async (i, n) => { await drag(page, '#wt-imm-body canvas', n, -900, 60, i, st); await page.waitForTimeout(30); });
  }
  if (want('model')) {
    await page.goto(`${BASE}/walkthrough/view?project=${P}`); await page.waitForTimeout(3000);
    await page.getByText('3D model', { exact: true }).click(); await page.waitForTimeout(6000);
    await shot(page, 'walk-3d');
    const st2 = {};
    await seq(page, 'seq-model', 96, async (i, n) => { await drag(page, 'canvas', n, 700, -40, i, st2); await page.waitForTimeout(30); });
  }
  if (want('scan')) {
    await page.goto(`${BASE}/admin/projects/scans/1/3d`); await page.waitForTimeout(7000);
    await page.getByRole('button', { name: 'Flight paths' }).click().catch(() => {}); await page.waitForTimeout(1500);
    await shot(page, 'scan-3d');
    const st = {};
    await seq(page, 'seq-scan', 96, async (i, n) => { await drag(page, 'canvas', n, 900, 120, i, st); await page.waitForTimeout(30); });
  }
  if (want('media')) {
    await page.goto(BASE + '/media/'); await page.waitForTimeout(3000); await shot(page, 'media');
    await page.mouse.wheel(0, 500); await page.waitForTimeout(800); await shot(page, 'media-scrolled');
  }
  if (want('viewer')) {
    const v = (await setup({ scale: 2 })).page;
    await v.goto(`${BASE}/share/${TOKEN}`); await v.waitForTimeout(2000); await shot(v, 'viewer-access');
    await v.locator('input[name=code]:visible').first().type('harbor-preview', { delay: 60 }); await shot(v, 'viewer-access-typed');
    await Promise.all([v.waitForNavigation(), v.locator('button.access-submit:visible').first().click()]);
    await v.waitForTimeout(4500);
    if (await v.locator('#viewer-scan-toggle').count()) { await v.locator('#viewer-scan-toggle').click().catch(() => {}); await v.waitForTimeout(1200); }
    await shot(v, 'viewer-map');
    await v.locator('#viewer-utility-toggle').click().catch(() => {}); await v.waitForTimeout(1200); await shot(v, 'viewer-utilities');
    await v.locator('#viewer-utility-toggle').click().catch(() => {}); await v.waitForTimeout(600);
    const href = await v.locator('#flight-library-cards a').nth(1).getAttribute('href');
    await v.goto(BASE + href); await v.waitForTimeout(4000);
    if (await v.locator('#viewer-scan-toggle').count()) { await v.locator('#viewer-scan-toggle').click().catch(() => {}); await v.waitForTimeout(800); }
    await v.evaluate(() => { const el = document.querySelector('#flight-detail-dialog video'); if (el) { el.pause(); el.currentTime = 3; } }); await v.waitForTimeout(1500);
    await shot(v, 'viewer-flight');
    await v.goto(`${BASE}/share/${TOKEN}?tab=map`); await v.waitForTimeout(3500);
    await v.locator('#compare-toggle').click().catch((e) => console.log('compare', e.message)); await v.waitForTimeout(4000); await shot(v, 'viewer-compare');
    await v.goto(`${BASE}/share/${TOKEN}?tab=overview`); await v.waitForTimeout(3500); await shot(v, 'viewer-overview');
    await v.goto(`${BASE}/share/${TOKEN}?tab=media`); await v.waitForTimeout(3500); await shot(v, 'viewer-media');
    await v.goto(`${BASE}/walkthrough/share/${TOKEN}`); await v.waitForTimeout(4500); await shot(v, 'viewer-walk');
  }
  await browser.close(); process.exit(0);
})();
