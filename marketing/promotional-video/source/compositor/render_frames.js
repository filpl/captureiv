// Renders promo.html frame by frame at 3840x2160 into <out_dir>/NNNNN.jpg.
// usage: node render_frames.js <root_dir> <out_dir> [startFrame] [endFrame] [step]
const { chromium } = require('playwright'); const http = require('http'); const fs = require('fs'); const path = require('path');
const [root, out, a = '0', b = '', step = '1'] = process.argv.slice(2);
const types = { '.html': 'text/html', '.js': 'text/javascript', '.png': 'image/png', '.jpg': 'image/jpeg', '.woff2': 'font/woff2', '.json': 'application/json' };
const port = 8800 + Math.floor(Math.random() * 100);
const srv = http.createServer((q, r) => { const f = path.join(root, decodeURIComponent(q.url.split('?')[0])); if (!fs.existsSync(f)) { r.writeHead(404); return r.end(); } r.writeHead(200, { 'Content-Type': types[path.extname(f)] || 'application/octet-stream', 'Cache-Control': 'max-age=3600' }); fs.createReadStream(f).pipe(r); }).listen(port);
(async () => {
  fs.mkdirSync(out, { recursive: true });
  const browser = await chromium.launch(); const page = await browser.newPage({ viewport: { width: 1920, height: 1080 }, deviceScaleFactor: 2 });
  page.on('console', (m) => { if (/missing|decode/.test(m.text())) console.log(m.text()); }); page.on('pageerror', (e) => console.log('pageerror', e.message));
  await page.goto(`http://localhost:${port}/promo.html`); await page.evaluate(() => window.ready); await page.evaluate(() => document.fonts.ready);
  const fps = 30, total = Math.round(await page.evaluate(() => window.DURATION) * fps);
  const end = b ? Math.min(+b, total) : total; const t0 = Date.now();
  for (let f = +a; f < end; f += +step) {
    await page.evaluate((t) => window.renderAt(t), f / fps);
    await page.screenshot({ path: `${out}/${String(f).padStart(5, '0')}.jpg`, type: 'jpeg', quality: 93 });
    if (f % 150 === 0) console.log('frame', f, '/', end, ((Date.now() - t0) / 1000).toFixed(0) + 's');
  }
  await browser.close(); srv.close();
})();
