// Drives the panel the way a screen-only model does: one key or one click, about 200 ms apart.
//   uv run duck-bridge --target fake --no-window --port 8771 < /dev/null &
//   node tests/e2e/panel_e2e.js http://127.0.0.1:8771/ [screenshot-dir]
const { chromium } = require('playwright');
const [url, shots] = process.argv.slice(2);
const results = [];
const check = (name, ok, detail = '') => { results.push({ name, ok: !!ok, detail }); console.log((ok ? 'ok   ' : 'FAIL ') + name + (detail ? '  ' + detail : '')); };
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  let dialogs = 0; page.on('dialog', (d) => { dialogs++; d.dismiss(); });
  const errors = []; page.on('pageerror', (e) => errors.push(String(e)));
  const state = () => page.evaluate(() => fetch('/api/state').then((r) => r.json()));
  const shown = () => page.evaluate(() => ({ word: document.getElementById('state').textContent, last: document.getElementById('last').textContent, msg: document.getElementById('lastmsg').textContent,
    // Unavailable buttons are marked, not disabled: a click on one must still answer with the reason.
    disabled: document.querySelector('button[data-key="w"]').getAttribute('aria-disabled') === 'true',
    stopDisabled: document.getElementById('stop').getAttribute('aria-disabled') === 'true' || document.getElementById('stop').disabled, typing: document.activeElement.id === 'cmd' }));
  const idle = async (ms = 8000) => { const t = Date.now(); while (Date.now() - t < ms) { const s = await state(); if (!s.panel.busy && !s.moving && !s.skill) { await page.waitForTimeout(250); return s; } await page.waitForTimeout(50); } throw new Error('never idle'); };
  const tap = async (k) => { await page.keyboard.press(k); await page.waitForTimeout(200); };
  const shot = async (n) => { if (shots) await page.screenshot({ path: `${shots}/${n}.png` }); };

  await page.goto(url); await page.waitForTimeout(1200); await idle();
  await tap('u'); await idle();   // whoever drove before may have left the head turned
  let s = await state(); const n0 = s.panel.last ? s.panel.last.n : 0;
  check('page shows the robot state', (await shown()).word === s.status, s.status);
  await shot('1-idle');

  await tap('w');
  let v = await shown(); s = await state();
  check('W starts a move', s.moving && /fwd/.test(s.moving.action), JSON.stringify(s.moving));
  check('buttons go grey while it runs, STOP does not', v.disabled && !v.stopDisabled && v.word === 'MOVING', JSON.stringify(v));
  await shot('2-moving');
  await tap('a'); await tap('d');
  s = await idle();
  check('keys pressed while busy are ignored', s.panel.last.n === n0 + 1 && s.panel.last.text === 'fwd' && s.panel.last.ok, JSON.stringify(s.panel.last));
  v = await shown();
  check('the result is on screen and buttons are back', /Last #\d+ fwd → OK/.test(v.last) && !v.disabled, v.last);

  await page.keyboard.down('a'); await page.waitForTimeout(900); await page.keyboard.up('a');   // a held key repeats
  s = await idle();
  check('a held key is one press', s.panel.last.n === n0 + 2 && s.panel.last.text === 'left', JSON.stringify(s.panel.last));

  await tap('s'); await tap(' ');
  s = await state();
  check('SPACE stops a move at once', !s.moving && s.panel.last.text === 'STOP', JSON.stringify(s.panel.last));
  s = await idle();
  check('STOP stays the last result', s.panel.last.text === 'STOP', JSON.stringify(s.panel.last));
  await shot('3-stopped');

  await page.click('button[data-key="l"]'); await page.waitForTimeout(200);
  s = await idle();
  check('a click works like the key', s.panel.last.text === 'lookright' && s.panel.last.ok && s.head.yaw_deg < 0, JSON.stringify(s.head));
  await tap('u'); await idle();

  await tap('Enter');
  check('ENTER puts the cursor in the box', (await shown()).typing);
  await page.keyboard.type('fwd 0.2 0.5', { delay: 30 });
  s = await state();
  check('letters typed in the box do not drive', !s.moving && !s.panel.busy);
  await shot('4-typing');
  await tap('Enter');
  s = await state();
  check('ENTER sends the typed command', s.moving && s.moving.action === 'fwd 0.2 0.5', JSON.stringify(s.moving));
  check('the box lets go of the keyboard', !(await shown()).typing);
  await idle();

  await tap('Enter'); await page.keyboard.type('fwd 9 9', { delay: 30 }); await tap('Enter');
  s = await state();
  check('typed numbers are capped', s.moving && s.moving.twist[0] <= 0.4 && s.moving.remaining_s <= 2.0, JSON.stringify(s.moving));
  await tap('Enter'); await page.keyboard.type('wasd', { delay: 30 }); await tap('Escape');
  s = await state(); v = await shown();
  check('ESC in the box stops the robot and leaves the box', !s.moving && s.panel.last.text === 'STOP' && !v.typing, JSON.stringify(s.panel.last));
  await idle();

  await tap('Enter'); await page.keyboard.type('jump', { delay: 30 }); await tap('Enter'); await page.waitForTimeout(300);
  v = await shown(); check("ESC emptied the box", /jump/.test(v.msg) && !/wasd/.test(v.msg), v.msg);
  v = await shown();
  check('a mistyped command says so', /FAILED/.test(v.last) && /not understood/.test(v.msg), v.msg);

  await page.evaluate(() => document.getElementById('cmd').value = ''); 
  await tap('v'); 
  check('V turns the depth grid on', await page.evaluate(() => document.getElementById('toflabel').textContent.startsWith('on')));
  await shot('5-depth'); await tap('v');

  const skill = await page.evaluate(() => { const b = [...document.querySelectorAll('#skillkeys button')].find((x) => !x.classList.contains('none')); return b ? { key: b.dataset.key, cmd: b.dataset.cmd } : null; });
  if (skill) {
    await tap(skill.key); s = await state();
    check('a skill key runs its skill', s.panel.busy === skill.cmd || (s.panel.last && s.panel.last.text === skill.cmd), JSON.stringify(skill));
    s = await idle(25000);
    check('the skill reports its end', s.panel.last.text === skill.cmd && s.panel.last.ok, JSON.stringify(s.panel.last));
  }

  // ── STOP must get through whatever else has the keys ──
  await idle(); await tap('w'); await tap('Enter'); await tap(' ');
  s = await state(); v = await shown();
  check('SPACE stops even with the cursor in the box', !s.moving && s.panel.last.text === 'STOP' && !v.typing, JSON.stringify(s.panel.last));
  await idle(); await tap('w'); await page.keyboard.press('Control+Space'); await page.waitForTimeout(200);
  s = await state();
  check('SPACE with a modifier still stops', !s.moving && s.panel.last.text === 'STOP', JSON.stringify(s.panel.last));
  await idle(); await tap('Enter'); await page.keyboard.type('fwd 0.2', { delay: 30 }); await tap(' '); await page.keyboard.type('0.4', { delay: 30 });
  check('a space inside a typed command is just a space', await page.evaluate(() => document.getElementById('cmd').value === 'fwd 0.2 0.4'));
  await tap('Enter'); await idle();

  // ── a press that did nothing must not look like one that worked ──
  await tap('o'); v = await shown();
  check('the status is not IDLE while the page is busy', v.word !== 'IDLE' || !v.disabled, v.word);
  await idle(); await page.waitForTimeout(400); await tap('j'); await tap('i'); v = await shown();
  check('a key pressed while busy says it was not sent', /Not sent/.test(v.msg), v.msg);
  await idle(); await tap('u'); await idle(); await tap('p'); await idle();

  // ── an unavailable button answers a click with its reason, and the note goes again ──
  s = await idle();
  const eNa = await page.evaluate(() => document.querySelector('button[data-key="e"]').getAttribute('aria-disabled') === 'true');
  if (s.status === 'IDLE' && eNa) {
    const box = await page.locator('button[data-key="e"]').boundingBox();
    await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2); await page.waitForTimeout(250);
    v = await shown();
    check('a click on an unavailable button says why', /Not sent: enable · .+/.test(v.msg), v.msg);
    s = await state();
    check('and sends nothing', s.panel.last.text !== 'enable', JSON.stringify(s.panel.last));
    await page.waitForTimeout(6600); v = await shown();
    check('the note goes after a few seconds', !/Not sent/.test(v.msg), v.msg);
  } else check('a click on an unavailable button says why', false, 'E was not unavailable in ' + s.status);

  // ── a STOP that does not get through is said out loud ──
  await page.route('**/api/stop', (r) => r.abort());
  await tap(' '); await page.waitForTimeout(400);
  v = await shown();
  check('a STOP that never arrived shows STOP NOT DELIVERED', /STOP NOT DELIVERED/.test(v.msg), v.msg);
  await shot('6-stopfail');
  await page.unroute('**/api/stop');
  await tap(' '); await page.waitForTimeout(400); v = await shown();
  check('the alarm goes once a STOP is delivered', !/STOP NOT DELIVERED/.test(v.msg), v.msg);
  await idle();

  // ── while Muse drives, SPACE is STOP even inside a typed command ──
  await page.route('**/api/state', async (r) => {
    const res = await r.fetch(); const body = await res.json();
    body.panel.brains = Object.assign({}, body.panel.brains, { muse: true });
    await r.fulfill({ response: res, json: body });
  });
  await page.waitForTimeout(1200);
  await tap('Enter'); await page.keyboard.type('fwd', { delay: 30 });
  const nBefore = (await state()).panel.last.n;
  await tap(' '); await page.waitForTimeout(300);
  s = await state(); v = await shown();
  check('SPACE is STOP while Muse drives, even in the box', s.panel.last.n > nBefore && s.panel.last.text === 'STOP' && !v.typing, JSON.stringify(s.panel.last));
  check('and the box was emptied', await page.evaluate(() => document.getElementById('cmd').value === ''));
  await page.unroute('**/api/state'); await page.waitForTimeout(1200);

  // ── Settings ──
  await page.click('#gear'); await page.waitForTimeout(900);
  check('Settings opens', /\/settings$/.test(page.url()) && (await page.textContent('h1')) === 'Settings');
  const before = (await state()).panel.defaults.forward_vx, wanted = before === 0.25 ? 0.3 : 0.25;
  await page.fill('#forward_vx', String(wanted)); await page.click('#save-speeds'); await page.waitForTimeout(700);
  s = await state();
  check('a saved speed reaches the panel', s.panel.defaults.forward_vx === wanted, String(s.panel.defaults.forward_vx) + ' ' + (await page.textContent('#speed-msg')));
  await page.fill('#forward_vx', '9'); await page.click('#save-speeds'); await page.waitForTimeout(500);
  const refusal = await page.textContent('#speed-msg');
  check('a speed above its limit is refused, with the limit named', /above its limit/.test(refusal) && (await state()).panel.defaults.forward_vx === wanted, refusal);
  await page.click('#back'); await page.waitForTimeout(1200); await idle(); await tap('w');
  s = await state();
  check('the saved speed is what W uses', s.moving && s.moving.twist[0] === wanted, JSON.stringify(s.moving));
  await tap(' '); await idle();
  await page.goto(url + 'settings'); await page.waitForTimeout(700);
  await page.fill('#forward_vx', String(before)); await page.click('#save-speeds'); await page.waitForTimeout(500);
  await page.keyboard.press('Escape'); await page.waitForTimeout(250);
  s = await state();
  check('ESC stops from the Settings page too', s.panel.last.text === 'STOP', JSON.stringify(s.panel.last));
  for (const [w, h] of [[1280, 828], [1440, 900], [1920, 1080]]) {
    await page.setViewportSize({ width: w, height: h }); await page.waitForTimeout(400);
    const fit = await page.evaluate(() => [document.documentElement.scrollWidth <= innerWidth, document.documentElement.scrollHeight <= innerHeight]);
    check(`Settings fits without scrolling at ${w}x${h}`, fit[0] && fit[1], JSON.stringify(fit));
  }
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.evaluate(() => document.activeElement && document.activeElement.blur());
  await page.keyboard.press('w'); await page.waitForTimeout(250);
  s = await state();
  check('a stray key in Settings drives nothing and says where to go', !s.moving && /Back to Controls/.test(await page.textContent('body')), JSON.stringify(s.moving));
  await page.keyboard.press('Backspace'); await page.waitForTimeout(1000);
  check('Backspace in Settings goes back to Controls', !/settings/.test(page.url()) && (await page.$('#stop')) !== null, page.url());

  const scroll = await page.evaluate(() => [document.documentElement.scrollWidth <= innerWidth, document.documentElement.scrollHeight <= innerHeight]);
  check('nothing scrolls', scroll[0] && scroll[1]);
  check('no dialogs, no script errors', dialogs === 0 && errors.length === 0, errors.join('; '));
  await browser.close();
  const failed = results.filter((r) => !r.ok).length;
  console.log(`${results.length - failed}/${results.length} passed`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(2); });
