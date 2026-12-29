// Draws the phone pictures in docs/plugins/ with made-up data: `node tern-plugins/showcase/make.mjs`
//
// Tern renders the real page code offscreen (`tern shot`), at a phone's size, with demo.luau in front of it and
// an empty home folder. Nothing of yours is read. Needs Tern, and Edge or Chrome for the frames (or BROWSER=path).
// Takes one to three minutes, nearly all of it Tern starting. Name pages to redraw only those: `make.mjs limits`.
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { openLedger, pictures, summarize, summarizeRange } from '../history/history.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url)), PLUGINS = path.dirname(HERE), OUT = path.join(PLUGINS, '..', 'docs', 'plugins');
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), 'showcase-')), slash = (p) => p.replaceAll('\\', '/');
const DATA = path.join(TMP, 'data'), DAY = 86_400_000;
const W = 412, H = 825, TAB = 41, SCALE = 2; // a Pixel's width; the desktop tab bar on top is cut off
const iso = (t) => { const d = new Date(t); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`; };
const FROM = iso(Date.now() - 20 * DAY), TO = iso(Date.now() - 7 * DAY);

const SHOTS = [
	{ name: 'sessions', folder: 'sessions', block: 'inbox.inbox', wait: 14000 },
	{ name: 'limits', folder: 'limits', block: 'quota.usage' },
	{ name: 'history', folder: 'history', block: 'history.usage' },
	{ name: 'history-custom', folder: 'history', block: 'history.usage', view: 'custom', wait: 5000 },
	{ name: 'downloads', folder: 'downloads', block: 'saves.page' },
	{ name: 'updates', folder: 'updates', block: 'updates.page' },
];

// The same picture every time, whatever the day.
function dice(seed) {
	return () => { seed = (seed * 1664525 + 1013904223) >>> 0; return seed / 2 ** 32; };
}

function history() {
	const dir = path.join(DATA, 'history'), art = path.join(dir, 'pictures'), roll = dice(7), now = Date.now();
	fs.mkdirSync(art, { recursive: true });
	const db = openLedger(path.join(dir, 'ledger.db')), rate = db.prepare('INSERT INTO rates VALUES (?, ?)');
	const put = db.prepare('INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)');
	const models = [['codex', 'gpt-6.3-astra', 2], ['claude', 'claude-opus-5-6', 5], ['claude', 'claude-sonnet-5-6', 3], ['antigravity', 'gemini-4-neon', 2], ['antigravity', 'gemini-helium', 0.5]];
	for (const [, model, i] of models) rate.run(model, JSON.stringify({ i: i / 1e6, o: (i * 5) / 1e6, r: i / 1e7, w: (i * 1.25) / 1e6, w1: (i * 2) / 1e6, fast: null, ultrafast: null, tiers: [] }));
	for (let day = 0, n = 0; day < 75; day++) {
		const weekend = [0, 6].includes(new Date(now - day * DAY).getDay());
		for (const [provider, model] of models) {
			const calls = Math.round((weekend ? 3 : 9) * (0.4 + roll() * 1.2));
			for (let c = 0; c < calls; c++, n++) {
				const size = 0.5 + roll();
				put.run(`demo-${n}`, provider, Math.round(now - day * DAY - roll() * 9 * 3_600_000), model, `s${day}-${c % 3}-${provider}`,
					Math.round(9000 * size), Math.round(160_000 * size), Math.round(14_000 * size), 0, Math.round(5200 * size), 0, 'standard', null, 4, 2);
			}
		}
	}
	const all = summarize(db), custom = summarizeRange(db, FROM, TO);
	db.close();
	for (const [file, png] of [...pictures(all), ...pictures({ ranges: { custom: custom.range } })]) fs.writeFileSync(path.join(art, `${file}.png`), png);
	fs.writeFileSync(path.join(dir, 'summary.json'), JSON.stringify({ ...all, skipped: 0 }));
	fs.writeFileSync(path.join(dir, 'custom.json'), JSON.stringify(custom));
}

const browser = [process.env.BROWSER, 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe', 'C:/Program Files/Google/Chrome/Application/chrome.exe',
	'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '/usr/bin/google-chrome', '/usr/bin/chromium'].find((p) => p && fs.existsSync(p));
function draw(html, png, w, h, scale = 1) { // what the page leaves empty stays see-through
	const page = path.join(TMP, `${path.basename(png, '.png')}.html`);
	fs.writeFileSync(page, html);
	execFileSync(browser, ['--headless=new', '--disable-gpu', '--hide-scrollbars', '--default-background-color=00000000', '--allow-file-access-from-files', `--user-data-dir=${path.join(TMP, 'browser')}`,
		`--force-device-scale-factor=${scale}`, `--window-size=${w},${h}`, `--screenshot=${png}`, pathToFileURL(page).href], { stdio: 'ignore', timeout: 60_000 });
	if (!fs.existsSync(png)) throw new Error(`the browser drew no ${png}`);
}

function downloads() {
	const dir = path.join(DATA, 'saves'), files = path.join(TMP, 'files'), now = Math.floor(Date.now() / 1000), links = {};
	fs.mkdirSync(dir, { recursive: true });
	fs.mkdirSync(files, { recursive: true });
	draw(fs.readFileSync(path.join(HERE, 'mockup.html'), 'utf8'), path.join(files, 'weather-app-mockup.png'), 960, 540);
	for (const [name, size, left] of [['weather-app-mockup.png', 1.4, 58], ['level-editor-demo.mp4', 8.6, 41], ['theme-song.wav', 5.2, 23], ['release-notes.pdf', 0.3, -90]]) {
		const file = path.join(files, name);
		if (!fs.existsSync(file)) fs.writeFileSync(file, 'demo');
		links[name.replace(/\W/g, '')] = { path: slash(file), size: size * 1e6, until: now + left * 60 };
	}
	fs.writeFileSync(path.join(dir, 'links.json'), JSON.stringify(links));
}

function stage(shot, late = 0) {
	const from = path.join(PLUGINS, shot.folder), to = path.join(TMP, 'plugins', shot.name), [id] = shot.block.split('.');
	fs.cpSync(from, to, { recursive: true });
	fs.mkdirSync(path.join(DATA, id), { recursive: true });
	const demo = fs.readFileSync(path.join(HERE, 'demo.luau'), 'utf8').replace('@PAGE@', id).replace('@DATA@', slash(DATA)).replace('@VIEW@', shot.view ?? '').replace('@FROM@', FROM).replace('@TO@', TO);
	fs.writeFileSync(path.join(to, 'host.luau'), demo + fs.readFileSync(path.join(from, 'host.luau'), 'utf8'));
	fs.writeFileSync(path.join(to, 'window.luau'), `tern.command({ id = "demo", title = "Demo", run = function(cx) cx:new_block("${shot.block}", nil, "tab") end })\n`);
	// The phone app ignores a plugin's style sheet, so these do too.
	const toml = path.join(to, 'plugin.toml');
	fs.writeFileSync(toml, fs.readFileSync(toml, 'utf8').replace(/^styles = .*\r?\n/m, '').replace(/^window = .*$/m, '$&\nstyles = ["demo.css"]'));
	fs.writeFileSync(path.join(to, 'demo.css'), '.tv-bar { display: none !important; }\n* { scrollbar-width: none !important; }\n.sf-card { max-width: 100%; }\n'); // no desktop scrollbar
	const scenario = path.join(TMP, `${shot.name}.txt`);
	fs.writeFileSync(scenario, [`size ${W} ${H} ${SCALE}`, 'ready', `plugins load "${slash(to)}"`, 'wait 1500', `plugins load "${slash(to)}"`, `plugins run plugin.${id}.demo`, 'wait 1500', `wait ${(shot.wait ?? 0) + late}`,
		`move ${W - 2} ${H - 2}`, 'wait 300', `shot ${shot.name}`, ''].join('\n'));
	return scenario;
}

// Frames ---------------------------------------------------------------------

const PAGES = [
	{ id: 'sessions', name: 'sessions', says: 'who needs you, who is out of quota', shots: ['sessions'] },
	{ id: 'limits', name: 'usage limits', says: 'what is left, and when it resets', shots: ['limits'] },
	{ id: 'history', name: 'usage history', says: 'cost and tokens over time', shots: ['history', 'history-custom'] },
	{ id: 'downloads', name: 'downloads', says: 'save what your agents made', shots: ['downloads'] },
	{ id: 'updates', name: 'updates', says: 'keeps the agent apps current', shots: ['updates'] },
];
const SW = W - 2, SH = H - TAB - 1; // the page itself, inside the desktop window's edge
const url = (p) => pathToFileURL(p).href;
const phone = (raw, shot, w) => {
	const k = w / SW;
	return `<div class="phone" style="border-radius:${36 * k}px;padding:${10 * k}px"><div style="width:${w}px;height:${SH * k}px;border-radius:${27 * k}px;background:#15181f url('${url(path.join(raw, `${shot}-dark.png`))}') ${-k}px ${-TAB * k}px / ${W * k}px auto no-repeat"></div></div>`;
};
const css = `@font-face{font-family:A;font-weight:400;src:url('${url(path.join(HERE, 'fonts', 'AtkinsonHyperlegible-Regular.ttf'))}')}@font-face{font-family:A;font-weight:700;src:url('${url(path.join(HERE, 'fonts', 'AtkinsonHyperlegible-Bold.ttf'))}')}
*{box-sizing:border-box;margin:0}body{font-family:A,sans-serif;color:#f8fafc;overflow:hidden;display:flex}.phone{background:#2a303c;flex:none}`;

function frames(raw, only) {
	fs.mkdirSync(OUT, { recursive: true });
	for (const p of PAGES) {
		if (only.length && !p.shots.some((s) => only.includes(s))) continue;
		const n = p.shots.length;
		draw(`<!doctype html><meta charset="utf-8"><style>${css}body{gap:24px}</style>${p.shots.map((s) => phone(raw, s, SW)).join('')}`,
			path.join(OUT, `${p.id}.png`), n * (SW + 20) + (n - 1) * 24, SH + 20, 1.5);
	}
	if (only.length) return;
	const w = 272;
	draw(`<!doctype html><meta charset="utf-8"><style>${css}
body{width:1600px;height:784px;flex-direction:column;justify-content:space-between;padding:44px 50px 46px;background:radial-gradient(circle at 12% 0%,#22d3ee24,transparent 42%),radial-gradient(circle at 92% 100%,#c084fc20,transparent 46%),#070b16}
h1{font-size:46px;letter-spacing:-.02em;line-height:1}h1 span{color:#22d3ee}header{display:flex;align-items:baseline;gap:22px}header p{font-size:22px;color:#cbd5e1}
main{display:flex;justify-content:space-between}figure{width:${w + 13}px}figcaption{padding:0 4px 16px;font-size:17px;line-height:1.3;color:#a9b4c6;height:70px}b{display:block;font-size:24px;color:#f8fafc}
</style><header><h1><span>tern</span> pages</h1><p>your agents on your phone. five optional plugins, shown with made-up data.</p></header>
<main>${PAGES.map((p) => `<figure><figcaption><b>${p.name}</b>${p.says}</figcaption>${phone(raw, p.shots[0], w)}</figure>`).join('')}</main>`,
		path.join(OUT, 'showcase.png'), 1600, 784, 1.25);
}

function main() {
	if (!browser) throw new Error('needs Edge or Chrome; set BROWSER to its program');
	const only = process.argv.slice(2), pages = PAGES.filter((p) => !only.length || only.includes(p.id));
	const shots = SHOTS.filter((s) => pages.some((p) => p.shots.includes(s.name)));
	history();
	downloads();
	const home = path.join(TMP, 'home'), raw = path.join(TMP, 'raw');
	for (const d of ['local', 'roaming']) fs.mkdirSync(path.join(home, d), { recursive: true });
	const env = { ...process.env, HOME: home, USERPROFILE: home, LOCALAPPDATA: path.join(home, 'local'), APPDATA: path.join(home, 'roaming'), XDG_CONFIG_HOME: home, XDG_DATA_HOME: home };
	// Tern can miss the command that opens a page while the plugin is still loading, or be slow on a busy computer,
	// and then draws an empty tab. Each new try waits longer.
	const blank = (s) => {
		const layout = path.join(raw, `${s.name}-dark.layout.json`);
		return !fs.existsSync(layout) || !JSON.parse(fs.readFileSync(layout, 'utf8')).elements.some((e) => e.visible && e.path.includes('sf-main'));
	};
	let left = shots;
	for (let tries = 0; left.length && tries < 4; tries++) {
		execFileSync('tern', ['shot', ...left.map((s) => stage(s, tries * 8000)), '--out', raw, '--theme', 'dark', '--flat'], { env, cwd: TMP, timeout: 300_000, stdio: 'pipe', maxBuffer: 1 << 26 });
		left = left.filter(blank);
		if (left.length) console.log(`blank: ${left.map((s) => s.name).join(', ')}`);
	}
	if (left.length) throw new Error(`tern drew no ${left.map((s) => s.name).join(', ')}`);
	frames(raw, only.length ? shots.map((s) => s.name) : []);
	fs.rmSync(TMP, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 });
	console.log(`drew ${shots.length} screens into ${path.relative(process.cwd(), OUT)}`);
}
try { main(); } catch (e) { console.error(e.message.slice(-3000)); process.exitCode = 1; }
