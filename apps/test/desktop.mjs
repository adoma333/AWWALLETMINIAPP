// Opens an installed Zohra Wallet like a person would and checks what is on the screen: the wallet loads from the server,
// the page has no script errors, no Node access leaks in, and without internet the "no connection" screen appears.
// Usage: node apps/test/desktop.mjs <path to the app's executable> <server url> <folder for pictures>
import { spawn } from 'node:child_process';
import { createRequire } from 'node:module';
import fs from 'node:fs';

const require = createRequire(new URL('../desktop/package.json', import.meta.url));
const { chromium } = require('playwright-core');
const [exe, server, out] = process.argv.slice(2);
fs.mkdirSync(out, { recursive: true });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function run(name, port, args, check) {
  const p = spawn(exe, [`--remote-debugging-port=${port}`, ...args], { stdio: 'ignore' });
  let died = null;
  p.on('exit', (c) => { died = c; });
  try {
    let b = null;
    for (let i = 0; i < 60 && !b; i += 1) {
      if (died !== null) throw new Error(`${name}: the app closed by itself (code ${died})`);
      await sleep(1000);
      b = await chromium.connectOverCDP(`http://127.0.0.1:${port}`).catch(() => null);
    }
    if (!b) throw new Error(`${name}: no window after 60 seconds`);
    let page = null;
    for (let i = 0; i < 30 && !page; i += 1) { page = b.contexts()[0]?.pages()[0]; if (!page) await sleep(500); }
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await check(page);
    await page.screenshot({ path: `${out}/${name}.png` });
    if (errors.length) throw new Error(`${name}: ${errors.join(' | ')}`);
    if (died !== null) throw new Error(`${name}: the app crashed (code ${died})`);
    console.log(`ok  ${name}`);
    await b.close().catch(() => {});
  } finally { p.kill(); await sleep(2500); }
}

await run('online', 9333, [], async (page) => {
  await page.waitForFunction(() => document.body && document.body.innerText.trim().length > 40, null, { timeout: 60000 });
  await page.reload({ waitUntil: 'load' });   // once more with the error listener attached from the start
  await page.waitForFunction(() => document.body.innerText.trim().length > 40, null, { timeout: 60000 });
  await sleep(4000);
  const r = await page.evaluate(() => ({ url: location.href, text: document.body.innerText.slice(0, 400), bridge: typeof window.ZohraApp?.getVersionName(),
    node: typeof window.require + typeof window.process, ua: navigator.userAgent, wide: document.documentElement.scrollWidth - innerWidth }));
  console.log(JSON.stringify(r, null, 1));
  if (!r.url.startsWith(server)) throw new Error(`wrong page ${r.url}`);
  if (r.bridge !== 'string' || !r.ua.includes('ZohraApp/')) throw new Error('the app bridge is missing');
  if (r.node !== 'undefinedundefined') throw new Error('Node is reachable from the page');
  if (!/Telegram/.test(r.text.replace('as in Telegram', ''))) throw new Error('the sign-in button is missing');
  if (r.wide > 1) throw new Error(`the page is ${r.wide}px too wide`);
});
await run('offline', 9334, ['--host-resolver-rules=MAP * ~NOTFOUND'], async (page) => {
  await page.waitForFunction(() => location.protocol === 'file:' && document.querySelector('#b'), null, { timeout: 45000 });
});
process.exit(0);
