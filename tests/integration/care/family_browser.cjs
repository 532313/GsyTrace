/* Run with Node 18+, FFmpeg (libx264/AAC), Playwright and its Chromium installed:
 * node tests/integration/care/family_browser.cjs
 * Use CARE_BROWSER_CHANNEL=chrome to use an installed Chrome instead.
 */
const assert = require('node:assert/strict');
const { execFileSync, spawn } = require('node:child_process');
const { randomBytes } = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const readline = require('node:readline');
const { chromium } = require('playwright');

const root = path.resolve(__dirname, '../../..');
const python = process.env.PYTHON || 'python3';
const sid = '12345678-1111-4222-8333-123456789abc';

function waitForHub(server) {
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error('Hub startup timed out')), 10000);
    const lines = readline.createInterface({ input: server.stdout });
    lines.on('line', line => {
      const match = /^LISTEN \('127\.0\.0\.1', (\d+)\)/.exec(line);
      if (match) {
        clearTimeout(timeout);
        resolve('http://127.0.0.1:' + match[1]);
      }
    });
    server.once('error', reject);
    server.once('exit', code => {
      clearTimeout(timeout);
      reject(new Error('Hub exited with ' + code));
    });
  });
}

async function checkPlayer({ page, origin, first, second, fixture, familyToken, publicHtml }) {
  const paired = publicHtml === undefined;
  const records = [{ ...first, source: 'fall', clip: { status: 'queued' } }];
  const requests = [];
  let failSecond = true;
  await page.route('**/api/care/family', route => route.fulfill({ json: { events: records } }));
  await page.route('**/api/care/clip/*', async route => {
    const req = route.request();
    const auth = await req.headerValue('authorization');
    requests.push({ type: req.resourceType(), auth, range: await req.headerValue('range') });
    if (paired && auth !== 'Bearer ' + familyToken) return route.fulfill({ status: 401 });
    if (failSecond && req.url().endsWith('/' + second.id)) return route.fulfill({ status: 503 });
    const headers = { 'Content-Type': 'video/mp4', 'Accept-Ranges': 'bytes' };
    const range = requests.at(-1).range;
    if (!range) return route.fulfill({ headers, body: fixture });
    const match = /^bytes=(\d+)-(\d*)$/.exec(range);
    const start = match ? Number(match[1]) : fixture.length;
    const end = match?.[2] ? Math.min(Number(match[2]), fixture.length - 1) : fixture.length - 1;
    if (start > end) return route.fulfill({ status: 416 });
    headers['Content-Range'] = `bytes ${start}-${end}/${fixture.length}`;
    return route.fulfill({ status: 206, headers, body: fixture.subarray(start, end + 1) });
  });
  if (!paired) {
    await page.route(origin + '/care', route => route.fulfill({ contentType: 'text/html', body: publicHtml }));
    await page.goto(origin + '/care');
    assert.equal(await page.getByLabel('Caregiver pairing code').count(), 0);
  }
  const cards = page.locator('article');
  const play = card => card.getByRole('button', { name: 'Play recording' });
  await page.getByText('Preparing video…').waitFor();
  records[0].clip = { status: 'ready', complete: true };
  await play(cards.first()).click();
  const video = await cards.first().locator('video').elementHandle();
  await page.waitForFunction(v => v.videoWidth > 0 && v.currentTime > 0, video);
  const src = await video.evaluate(v => v.currentSrc);
  if (paired) assert.ok(src.startsWith('blob:'), 'LAN uses an authenticated fetch');
  else assert.equal(src, origin + '/api/care/clip/' + first.id);
  const before = await video.evaluate(v => v.currentTime);
  records.unshift({ ...second, source: 'fall', clip: { status: 'ready', complete: true } });
  await cards.nth(1).waitFor();
  assert.ok(await video.evaluate((v, t) => v.closest('article') === document.querySelectorAll('article')[1]
    && !v.paused && v.currentTime > t, before), 'playback advances while new alerts arrive');
  await play(cards.first()).click();
  await cards.first().getByText('Recording unavailable. Tap to retry.').waitFor();
  assert.equal(await video.evaluate(v => v.isConnected), false, 'previous player closed');
  failSecond = false;
  await play(cards.first()).click();
  await page.waitForFunction(() => document.querySelector('article video')?.currentTime > 0);
  assert.equal(await page.locator('article video').count(), 1);
  assert.equal(await page.getByText('Living room', { exact: true }).count(), 1);
  assert.ok(requests.length >= 3);
  if (paired) {
    assert.ok(requests.every(r => r.auth === 'Bearer ' + familyToken && r.type === 'fetch'));
  } else {
    assert.ok(requests.every(r => r.auth === null && r.type === 'media'));
    assert.ok(requests.some(r => r.range), 'Chromium used native byte-range playback');
  }
  console.log('PASS ' + (paired ? 'paired LAN' : 'public gateway') + ' playback, polling, switching and retry');
}

async function main() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'gsy-care-browser-'));
  const db = path.join(dir, 'care.db');
  const boardToken = randomBytes(24).toString('hex');
  const familyToken = randomBytes(24).toString('hex');
  const pythonPath = [path.join(root, 'hub'), process.env.PYTHONPATH].filter(Boolean).join(path.delimiter);
  const env = { ...process.env, PYTHONPATH: pythonPath, PYTHONDONTWRITEBYTECODE: '1',
    GSY_CARE_DB: db, GSY_CARE_CONTINUOUS: '0',
    GSY_CARE_BOARD_TOKEN: boardToken, GSY_CARE_FAMILY_TOKEN: familyToken };
  const server = spawn(python, ['-Bu', '-m', 'gsytrace.playback.server', '--port', '0', '--sid', sid,
    '--db', path.join(dir, 'media.db'), '--cache', dir, '--audit', path.join(dir, 'audit.json')],
  { cwd: root, env, stdio: ['ignore', 'pipe', 'inherit'] });
  let browser;
  try {
    const origin = await waitForHub(server);
    browser = await chromium.launch({ channel: process.env.CARE_BROWSER_CHANNEL || undefined });
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true,
      hasTouch: true, deviceScaleFactor: 2, locale: 'zh-CN' });
    const pageErrors = [];
    page.on('pageerror', error => pageErrors.push(error.message));

    async function board(action) {
      const headers = { Authorization: 'Bearer ' + boardToken };
      if (action) headers['Content-Type'] = 'application/json';
      const response = await fetch(origin + '/api/care/board', { headers,
        method: action ? 'POST' : 'GET', body: action ? JSON.stringify(action) : undefined });
      assert.equal(response.status, 200, 'board HTTP status');
      return (await response.json()).event;
    }
    function inject(timeout) {
      execFileSync(python, ['-B', '-m', 'gsytrace.care.events', '--db', db, 'test', '--timeout', String(timeout)],
        { env, cwd: root });
    }

    await page.goto(origin + '/care');
    assert.equal(await page.locator('html').getAttribute('lang'), 'en');
    const pairingCode = page.getByLabel('Caregiver pairing code');
    const connect = page.getByRole('button', { name: 'Connect', exact: true });
    await pairingCode.fill('wrong-pairing-code');
    await connect.click();
    await page.getByText('Please re-enter the caregiver pairing code.').waitFor();
    await pairingCode.fill(familyToken);
    await connect.click();
    const empty = page.getByText('No reported alerts', { exact: true });
    await empty.waitFor();
    inject(30);
    const cancelled = await board();
    assert.equal(cancelled.state, 'pending');
    await board({ id: cancelled.id, action: 'cancel' });
    assert.equal((await board()).state, 'cancelled');
    const polled = await page.waitForResponse(response =>
      response.url() === origin + '/api/care/family' && response.request().method() === 'GET');
    assert.deepEqual((await polled.json()).events, []);
    await empty.waitFor();
    assert.equal(await page.getByRole('button', { name: 'I’ll respond' }).count(), 0);
    console.log('PASS resident cancellation before notification');

    inject(2);
    const pending = await board();
    assert.equal(pending.state, 'pending');
    const accept = page.getByRole('button', { name: 'I’ll respond', exact: true });
    await page.locator('article').first().waitFor();
    assert.equal(await accept.count(), 0);
    assert.equal(await board(), null);
    const eventTime = await page.locator('time').textContent();
    assert.equal(eventTime, await page.evaluate(ts => new Date(ts).toLocaleString('en'), pending.created_ms));
    await page.context().setOffline(true);
    inject(30);
    const next = await board();
    await board({ id: next.id, action: 'help' });
    assert.equal(await board(), null);
    await page.context().setOffline(false);
    await page.locator('article').nth(1).waitFor();
    assert.equal(await accept.count(), 0);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert.deepEqual(pageErrors, []);
    const clipFile = path.join(dir, 'fixture.mp4');
    execFileSync('ffmpeg', ['-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=96x64:r=8',
      '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono', '-t', '12', '-c:v', 'libx264',
      '-c:a', 'aac', '-movflags', '+faststart', clipFile]);
    const inputs = { page, origin, first: pending, second: next, familyToken, fixture: fs.readFileSync(clipFile) };
    await checkPlayer(inputs);
    await page.close();
    const publicPage = await browser.newPage({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    publicPage.on('pageerror', error => pageErrors.push(error.message));
    const publicHtml = execFileSync(python, ['-Bc', 'from gsytrace.care.page import PUBLIC_CARE_PAGE; print(PUBLIC_CARE_PAGE)'],
      { env, cwd: root, encoding: 'utf8' });
    await checkPlayer({ ...inputs, page: publicPage, publicHtml });
    assert.deepEqual(pageErrors, []);
    console.log('PASS timeout, immediate help, automatic rearming and read-only family history');
  } finally {
    if (browser) await browser.close();
    if (server.exitCode === null && !server.signalCode) {
      const exited = new Promise(resolve => server.once('exit', resolve));
      server.kill();
      await exited;
    }
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
