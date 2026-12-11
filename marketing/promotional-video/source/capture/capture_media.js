// Real media-library player: steps the first library video through its clip (paused at each time) and captures 4K frames.
const fs = require('fs'); const { setup, login, BASE } = require('./common');
const OUT = process.argv[2];
(async () => {
  const { browser, page } = await setup({ scale: 2 }); await login(page);
  await page.goto(BASE + '/media/'); await page.waitForTimeout(3000);
  fs.mkdirSync(`${OUT}/seq-media`, { recursive: true });
  await page.evaluate(() => { const v = document.querySelector('video'); v.muted = true; v.pause(); });
  for (let i = 0; i < 48; i++) {
    await page.evaluate(async (t) => { const v = document.querySelector('video'); v.currentTime = t; await new Promise((r) => { v.onseeked = r; setTimeout(r, 1500); }); }, 0.2 + i / 6.5);
    await page.screenshot({ path: `${OUT}/seq-media/${String(i).padStart(4, '0')}.jpg`, type: 'jpeg', quality: 92 });
  }
  console.log('seq-media done'); await browser.close(); process.exit(0);
})();
