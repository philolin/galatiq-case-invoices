// Screenshot local HTML pages: node scripts/shoot.js '<json list of {html, png, width, open?, viewport?}>'
const { chromium } = require('playwright');
(async () => {
  const jobs = JSON.parse(process.argv[2]);
  const browser = await chromium.launch();
  for (const job of jobs) {
    const page = await browser.newPage({ viewport: { width: job.width, height: 900 }, deviceScaleFactor: 2 });
    await page.goto('file://' + job.html);
    if (job.open) {
      await page.evaluate((needle) => {
        const d = [...document.querySelectorAll('details.inv')].find((x) => x.textContent.includes(needle));
        d.open = true; d.scrollIntoView();
      }, job.open);
    }
    await page.screenshot({ path: job.png, fullPage: !job.viewport });
    console.log('wrote', job.png);
    await page.close();
  }
  await browser.close();
})();
