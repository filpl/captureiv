const { chromium } = require('playwright'); const fs = require('fs'); const http = require('http'); const path = require('path');
const root = process.argv[2], out = process.argv[3], qs = process.argv[4] || '';
const types = { '.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.glb': 'model/gltf-binary' };
const srv = http.createServer((q, r) => { const f = path.join(root, decodeURIComponent(q.url.split('?')[0])); if (!fs.existsSync(f)) { r.writeHead(404); return r.end(); } r.writeHead(200, { 'Content-Type': types[path.extname(f)] || 'application/octet-stream' }); fs.createReadStream(f).pipe(r); }).listen(8765);
(async () => { const b = await chromium.launch({ args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] }); const p = await b.newPage();
  p.on('console', m => console.log('console:', m.text())); p.on('pageerror', e => console.log('err:', e.message));
  await p.goto('http://localhost:8765/render_pano.html?' + qs); await p.waitForFunction(() => window.PANO, null, { timeout: 300000 });
  const d = await p.evaluate(() => window.PANO); fs.writeFileSync(out, Buffer.from(d.split(',')[1], 'base64')); await b.close(); srv.close(); })();
