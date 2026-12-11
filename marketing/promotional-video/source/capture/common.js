const { chromium } = require('playwright');
const zlib = require('zlib');
const BASE = 'http://127.0.0.1:5055';
const PROJECT = 'Harbor Street Offices';
const TOKEN = process.env.SHARE_TOKEN;
// Map tiles come from OSM/Esri, which this sandbox can't reach: serve a flat charcoal tile instead.
function pngTile(r, g, b) {
  const w = 256, raw = Buffer.alloc((w * 3 + 1) * w);
  for (let y = 0; y < w; y++) { raw[y * (w * 3 + 1)] = 0; for (let x = 0; x < w; x++) { const o = y * (w * 3 + 1) + 1 + x * 3; raw[o] = r; raw[o + 1] = g; raw[o + 2] = b; } }
  const crc = (buf) => { let c, t = []; for (let n = 0; n < 256; n++) { c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; t[n] = c >>> 0; } c = 0xffffffff; for (const v of buf) c = t[(c ^ v) & 0xff] ^ (c >>> 8); return (c ^ 0xffffffff) >>> 0; };
  const chunk = (type, data) => { const len = Buffer.alloc(4); len.writeUInt32BE(data.length); const td = Buffer.concat([Buffer.from(type), data]); const c = Buffer.alloc(4); c.writeUInt32BE(crc(td)); return Buffer.concat([len, td, c]); };
  const ihdr = Buffer.alloc(13); ihdr.writeUInt32BE(w, 0); ihdr.writeUInt32BE(w, 4); ihdr[8] = 8; ihdr[9] = 2;
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', ihdr), chunk('IDAT', zlib.deflateSync(raw)), chunk('IEND', Buffer.alloc(0))]);
}
const TILE = pngTile(38, 44, 52);
async function setup({ video = null, scale = 2, w = 1920, h = 1080 } = {}) {
  const browser = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--ignore-gpu-blocklist'] });
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, deviceScaleFactor: scale,
    ...(video ? { recordVideo: { dir: video, size: { width: w, height: h } } } : {}) });
  await ctx.route(/tile\.openstreetmap\.org|arcgisonline\.com|googleapis\.com\/maps|fonts\.googleapis|fonts\.gstatic/, (route) => {
    if (/tile|arcgis/.test(route.request().url())) return route.fulfill({ status: 200, contentType: 'image/png', body: TILE });
    return route.abort();
  });
  const V = (process.env.APP_DIR || '.') + '/static/vendor/leaflet/';
  await ctx.route(/unpkg\.com\/leaflet@[^/]+\/dist\/leaflet\.(css|js)/, (route) => {
    const css = route.request().url().endsWith('.css');
    route.fulfill({ status: 200, contentType: css ? 'text/css' : 'text/javascript', body: require('fs').readFileSync(V + (css ? 'leaflet.css' : 'leaflet.js')) });
  });
  const page = await ctx.newPage();
  page.on('pageerror', (e) => console.log('pageerror:', e.message));
  return { browser, ctx, page };
}
async function login(page) {
  await page.goto(BASE + '/login');
  await page.fill('input[name=username]', 'jordan@harbor.example');
  await page.fill('input[name=password]', 'Promo-Recording-2026');
  await Promise.all([page.waitForNavigation(), page.click('form.form-stack button[type=submit]')]);
}
async function viewerLogin(page) {
  await page.goto(`${BASE}/share/${TOKEN}`);
  const code = page.locator('input[name=code]:visible').first();
  if (await code.count()) { await code.fill('harbor-preview'); await Promise.all([page.waitForNavigation(), page.locator('button.access-submit:visible').first().click()]); }
}
module.exports = { setup, login, viewerLogin, BASE, PROJECT, TOKEN };
