import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import zlib from 'node:zlib';
import { DatabaseSync } from 'node:sqlite';
import { RANGES, bars, claudeCalls, codexReader, drawBars, openLedger, parseDay, parseRates, pictures, price, rangeBars, rateModel, scan, sources, summarize, summarizeRange, updateRates } from './history.mjs';

function ledger(t) {
	const d = fs.mkdtempSync(path.join(os.tmpdir(), 'history-')), db = openLedger(path.join(d, 'ledger.db'));
	t.after(() => { if (db.isOpen) db.close(); fs.rmSync(d, { recursive: true, force: true }); });
	return { d, db };
}
const src = (d) => ({ claude: [path.join(d, 'claude')], codex: [path.join(d, 'codex'), path.join(d, 'archive')], antigravity: [path.join(d, 'agy')], omp: path.join(d, 'stats.db') });
const all = (db) => db.prepare('SELECT * FROM calls ORDER BY ts, id').all();
const at = (s) => new Date(Date.UTC(2026, 11, 1, 12, 0, s)).toISOString();

test('Native sources and a fresh offline ledger need no third-party cache', async (t) => {
	const { d, db } = ledger(t);
	const old = path.join(d, '.t3', 'userdata', 'providers', 'antigravity', 'legacy');
	fs.mkdirSync(old, { recursive: true });
	assert.ok(!JSON.stringify(sources(d)).includes('.t3'));
	await updateRates(db, { fetcher: async () => { throw new Error('offline'); } });
	assert.equal(db.prepare('SELECT COUNT(*) AS n FROM rates').get().n, 0);
});

const claude = (id, s, usage, extra = {}) => JSON.stringify({ type: 'assistant', timestamp: at(s), requestId: `req_${id}`, sessionId: 's1', message: { id, model: 'claude-opus-5-6', usage }, ...extra }) + '\n';

test('Claude: streamed copies count once, a half-written line waits, deleted logs stay', (t) => {
	const { d, db } = ledger(t);
	fs.mkdirSync(path.join(d, 'claude', 'p'), { recursive: true });
	const log = path.join(d, 'claude', 'p', 'a.jsonl');
	const next = claude('m2', 9, { input_tokens: 1, output_tokens: 2 });
	fs.writeFileSync(log, claude('m1', 1, { input_tokens: 10, cache_read_input_tokens: 100, output_tokens: 1 })
		+ claude('m1', 2, { input_tokens: 10, cache_read_input_tokens: 100, output_tokens: 50 }) + next.slice(0, 80));
	scan(db, src(d));
	assert.deepEqual(all(db).map((c) => [c.input, c.cached, c.output]), [[10, 100, 50]]);
	fs.appendFileSync(log, next.slice(80));
	scan(db, src(d));
	assert.equal(all(db).length, 2);
	// A resumed session copies old messages into a new file.
	fs.copyFileSync(log, path.join(d, 'claude', 'p', 'b.jsonl'));
	scan(db, src(d));
	assert.equal(all(db).length, 2);
	fs.rmSync(path.join(d, 'claude'), { recursive: true });
	scan(db, src(d));
	assert.equal(all(db).length, 2, 'calls outlive the log');
});

test('Claude: notices without a real model are skipped, advisor calls count', () => {
	assert.equal(claudeCalls(claude('x', 1, { input_tokens: 1 }, { message: { model: '<synthetic>', usage: {} } })).length, 0);
	const c = claudeCalls(claude('x', 1, { input_tokens: 1, output_tokens: 1, iterations: [{ type: 'advisor_message', model: 'claude-haiku-5-5', input_tokens: 7, output_tokens: 3 }] }));
	assert.deepEqual(c.map((x) => [x.model, x.input]), [['claude-opus-5-6', 1], ['claude-haiku-5-5', 7]]);
});

const usage = (i, c, o) => ({ input_tokens: i, cached_input_tokens: c, output_tokens: o, total_tokens: i + o });
const line = (s, type, payload) => JSON.stringify({ timestamp: at(s), type, payload });
const count = (s, last, total) => line(s, 'event_msg', { type: 'token_count', info: { last_token_usage: last, total_token_usage: total } });
const feed = (lines) => { const out = []; const f = codexReader((c) => out.push(c)); lines.forEach(f); return out; };

test('Codex: repeated readings, forked history and per-request records never count twice', () => {
	const meta = line(0, 'session_meta', { id: 's' }), turn = line(1, 'turn_context', { model: 'gpt-6.3-astra' });
	const twice = feed([meta, turn, count(2, usage(100, 40, 5), usage(100, 40, 5)), count(3, usage(100, 40, 5), usage(100, 40, 5)), count(4, usage(10, 0, 1), usage(110, 40, 6))]);
	assert.deepEqual(twice.map((c) => [c.input, c.cached, c.output]), [[60, 40, 5], [10, 0, 1]]);
	const fork = feed([line(0, 'session_meta', { id: 'f', forked_from_id: 's' }), line(0, 'turn_context', { model: 'm' }), count(0, usage(100, 0, 5), usage(100, 0, 5)), count(9, usage(20, 0, 2), usage(120, 0, 7))]);
	assert.deepEqual(fork.map((c) => c.input), [20]);
	const both = feed([meta, turn, line(2, 'token_usage_record', { response_id: 'r1', usage: usage(30, 10, 3) }), count(2, usage(30, 10, 3), usage(30, 10, 3))]);
	assert.deepEqual(both.map((c) => [c.id, c.input]), [['["codex","s","r1"]', 20]]);
});

test('Codex: a log that is compressed and archived later is the same log', (t) => {
	const { d, db } = ledger(t);
	const text = [line(0, 'session_meta', { id: 's' }), line(1, 'turn_context', { model: 'm' }), count(2, usage(100, 40, 5), usage(100, 40, 5))].join('\n');
	fs.mkdirSync(path.join(d, 'codex')); fs.mkdirSync(path.join(d, 'archive'));
	fs.writeFileSync(path.join(d, 'codex', 'r.jsonl'), text);
	scan(db, src(d));
	fs.writeFileSync(path.join(d, 'archive', 'r.jsonl.zst'), zlib.zstdCompressSync(Buffer.from(text)));
	scan(db, src(d));
	assert.equal(all(db).length, 1);
});

// A tiny protobuf writer: numbers, strings and nested messages.
const varint = (n) => { const o = []; do { o.push((n % 128) | (n > 127 ? 128 : 0)); n = Math.floor(n / 128); } while (n); return Buffer.from(o); };
const pb = (o) => Buffer.concat(Object.entries(o).map(([f, v]) => {
	if (typeof v === 'number') return Buffer.concat([varint(f * 8), varint(v)]);
	const b = typeof v === 'string' ? Buffer.from(v) : pb(v);
	return Buffer.concat([varint(f * 8 + 2), varint(b.length), b]);
}));

test('Antigravity: a call logged as a step and as a generation is one call', (t) => {
	const { d, db } = ledger(t);
	fs.mkdirSync(path.join(d, 'agy'));
	const agy = new DatabaseSync(path.join(d, 'agy', 'c1.db'));
	agy.exec('CREATE TABLE gen_metadata (idx INTEGER, data BLOB); CREATE TABLE steps (idx INTEGER, metadata BLOB)');
	const when = Date.UTC(2026, 11, 1) / 1000;
	agy.prepare('INSERT INTO gen_metadata VALUES (0, ?)').run(pb({ 1: { 3: 1532, 4: { 1: 1532, 2: 500, 3: 20, 5: 900, 12: 'B' }, 9: { 4: { 1: when } }, 19: 'gemini-4-neon' } }));
	agy.prepare('INSERT INTO steps VALUES (0, ?)').run(pb({ 8: { 1: when }, 9: { 1: 1532, 2: 500, 5: 900, 9: 12, 10: 18, 11: 'A', 12: 'B' } }));
	agy.close();
	scan(db, src(d));
	assert.deepEqual(all(db).map((c) => [c.model, c.ts, c.input, c.cached, c.output, c.reasoning]), [['gemini-4-neon', when * 1000, 500, 900, 30, 12]]);
	assert.equal(rateModel('antigravity', 'gemini-pro-orchestrator-neon'), 'gemini-4-neon');
	assert.equal(rateModel('antigravity', 'gemini-4-argon-trial'), 'gemini-4-argon');
});

const LIST = { 'anthropic/m': { input_cost_per_token: 2, output_cost_per_token: 10, cache_read_input_token_cost: 0.2, cache_creation_input_token_cost: 2.5,
	input_cost_per_token_above_200k_tokens: 4, output_cost_per_token_above_200k_tokens: 20 }, 'other/m': { input_cost_per_token: 9, output_cost_per_token: 9 } };
const call = (o) => ({ input: 0, cached: 0, written: 0, written1h: 0, output: 0, speed: 'standard', usd: null, ...o });

test('prices: the maker comes first, long prompts cost more, reported cost wins, unknown is not free', () => {
	const m = parseRates(LIST).get('m');
	assert.deepEqual(price(call({ input: 10, cached: 100, written: 4, output: 1 }), m).parts, [20, 20, 10, 10]);
	assert.equal(price(call({ input: 10, cached: 100 }), m).saved, 180);
	assert.equal(price(call({ input: 200_001 }), m).usd, 800_004);
	assert.equal(price(call({ input: 200_000 }), m).usd, 400_000);
	assert.equal(price(call({ input: 10, usd: 5 }), m).usd, 5);
	assert.equal(price(call({ input: 10 }), undefined), null);
});

test('a price that leaves the public list is kept', async (t) => {
	const { db } = ledger(t);
	db.prepare("INSERT INTO calls VALUES ('a','claude',1,'m','s',1,0,0,0,0,0,'standard',NULL,4,2)").run();
	const get = (doc) => async () => ({ ok: true, json: async () => doc });
	await updateRates(db, { fetcher: get(LIST) });
	db.exec("DELETE FROM meta");
	await updateRates(db, { fetcher: get({}) });
	assert.equal(JSON.parse(db.prepare("SELECT rate FROM rates WHERE model = 'm'").get().rate).i, 2);
});

test('bars cover each range without gaps, and totals match them', (t) => {
	const now = new Date(2026, 11, 24, 9, 30).getTime(), old = new Date(2024, 0, 15).getTime();
	assert.deepEqual(RANGES, ['24h', '7d', '14d', '30d', '90d', '1y', 'all']);
	assert.deepEqual(['24h', '7d', '14d', '30d', '90d', '1y'].map((r) => bars(r, now, old).length), [24, 7, 14, 30, 90, 53]);
	assert.equal(bars('7d', now, old)[0].label, 'Dec 18');
	assert.equal(bars('14d', now, old)[0].label, 'Dec 11');
	assert.equal(bars('14d', now, old).at(-1).label, 'Dec 24');
	assert.equal(bars('all', now, now - 5 * 86_400_000).length, 6);
	assert.equal(bars('all', now, old).at(-1).label, 'Dec 2026');
	for (const r of ['1y', 'all']) { const b = bars(r, now, old).map((x) => x.from); assert.deepEqual(b, [...new Set(b)].sort((x, y) => x - y)); }
	const { db } = ledger(t);
	const put = db.prepare("INSERT INTO calls VALUES (?,?,?,'m',?,10,0,0,0,0,0,'standard',?,4,2)");
	put.run('a', 'claude', now - 3_600_000, 's1', 1);
	put.run('d10', 'codex', now - 10 * 86_400_000, 's3', 8);
	put.run('b', 'claude', now - 40 * 86_400_000, 's1', 2);
	put.run('c', 'omp', now - 400 * 86_400_000, 's2', 4);
	const s = summarize(db, now), sum = (r) => s.ranges[r].providers.reduce((n, p) => n + p.usd, 0);
	assert.deepEqual(['24h', '7d', '14d', '30d', '90d', '1y', 'all'].map(sum), [1, 1, 9, 9, 11, 11, 15]);
	for (const r of Object.values(s.ranges)) for (const p of r.providers) assert.equal(p.barUsd.reduce((a, b) => a + b, 0), p.usd);
});

test('phone pictures: one per range, app and measure, with bar heights that match the numbers', () => {
	const p = (id, barUsd) => ({ id, barUsd, barTokens: barUsd, parts: [1, 1, 0, 2] });
	const art = pictures({ ranges: { '14d': { bars: ['a', 'b'], providers: [p('codex', [1, 0]), p('claude', [1, 1])] }, '24h': { bars: ['a'], providers: [] } } });
	assert.deepEqual([...art.keys()].filter((k) => !k.startsWith('dot-')), ['14d-all-usd', '14d-all-usd-share', '14d-all-tokens', '14d-all-tokens-share', '14d-all-split', '14d-codex-usd', '14d-codex-tokens', '14d-codex-split', '14d-claude-usd', '14d-claude-tokens', '14d-claude-split']);
	const heights = (even) => {
		const file = drawBars([[[3, 1], [4, 1]], [[3, 0], [4, 1]], [[3, 0], [4, 0]]], even, 300, 109), at = file.indexOf('IDAT');
		const px = zlib.inflateSync(file.subarray(at + 4, at + 4 + file.readUInt32BE(at - 4)));
		const column = (x, ink) => Array.from({ length: 109 }, (_, y) => px[y * 301 + 1 + x]).filter((v) => v === ink).length;
		// Halfway between two bars there is only band in the same colours, halfway in height too:
		// the middle lies between two pixels, so they are added up.
		const middle = (ink) => column(99, ink) + column(100, ink);
		return [column(50, 3), column(50, 4), column(150, 3), column(150, 4), column(250, 4), middle(3), middle(4), column(5, 3)];
	};
	assert.deepEqual(heights(false), [50, 50, 0, 50, 0, 50, 100, 0]);
	assert.deepEqual(heights(true), [50, 50, 0, 100, 0, 50, 150, 0], 'shares fill the height, an empty day stays empty');
});

test('parseDay validates strict local YYYY-MM-DD dates and rejects rollover or malformed inputs', () => {
	assert.equal(parseDay('2026-12-27'), new Date(2026, 11, 27, 0, 0, 0, 0).getTime());
	assert.equal(parseDay('2024-02-29'), new Date(2024, 1, 29, 0, 0, 0, 0).getTime());
	for (const bad of ['2026-02-31', '2026-04-31', '2025-02-29', '2026-13-01', '2026-00-10', '2026-1-5', '2026/12/27', '2026-12-27T00:00:00Z', '', null, undefined, 20261227]) {
		assert.equal(parseDay(bad), null, `should reject ${String(bad)}`);
	}
});

test('summarizeRange matches 14d preset, enforces exact day boundaries, buckets >120d/>740d, and rejects bad ranges', (t) => {
	const { db } = ledger(t);
	const put = db.prepare("INSERT INTO calls VALUES (?,?,?,'m',?,10,0,0,0,0,0,'standard',?,4,2)");
	const local = (y, m, d, h = 0, min = 0, s = 0, ms = 0) => new Date(y, m - 1, d, h, min, s, ms).getTime();
	const now = local(2026, 12, 27, 14, 30);

	// Boundary calls around 2026-12-10 .. 2026-12-12
	put.run('before', 'claude', local(2026, 12, 10) - 1, 's1', 100);
	put.run('start', 'claude', local(2026, 12, 10, 0, 0, 0, 0), 's1', 1);
	put.run('mid', 'codex', local(2026, 12, 11, 12, 0), 's2', 2);
	put.run('end', 'claude', local(2026, 12, 13) - 1, 's1', 4);
	put.run('after', 'claude', local(2026, 12, 13, 0, 0, 0, 0), 's1', 200);
	// Inside 14d window ending Dec 27 (Dec 14 .. Dec 27)
	put.run('recent', 'omp', local(2026, 12, 20, 9, 0), 's3', 8);

	// 1-day range
	const one = summarizeRange(db, '2026-12-11', '2026-12-11', now);
	assert.equal(one.range.bars.length, 1);
	assert.equal(one.range.from, 'Dec 11');
	assert.equal(one.range.to, 'Dec 11');
	assert.deepEqual(one.range.providers.map((p) => [p.id, p.usd]), [['codex', 2]]);

	// Exact inclusive [fromDay, toDay+1) slice
	const slice = summarizeRange(db, '2026-12-10', '2026-12-12', now);
	assert.deepEqual(slice.range.bars, ['Dec 10', 'Dec 11', 'Dec 12']);
	assert.equal(slice.range.providers.reduce((n, p) => n + p.usd, 0), 7);
	assert.deepEqual(slice.range.providers.find((p) => p.id === 'claude').barUsd, [1, 0, 4]);

	// 14-day range matches summarize().ranges['14d']
	const preset14 = summarize(db, now).ranges['14d'];
	const custom14 = summarizeRange(db, '2026-12-14', '2026-12-27', now);
	assert.equal(custom14.range.bars.length, 14);
	assert.deepEqual(custom14.range.bars, preset14.bars);
	assert.equal(custom14.range.from, preset14.from);
	assert.equal(custom14.range.to, preset14.to);
	assert.deepEqual(custom14.range.providers.map((p) => [p.id, p.usd, p.barUsd]), preset14.providers.map((p) => [p.id, p.usd, p.barUsd]));

	// >120d -> weekly bars
	const weeks = rangeBars(parseDay('2026-08-01'), parseDay('2026-12-27'));
	assert.ok(weeks.some((b) => b.label.includes('–')));
	const long = summarizeRange(db, '2026-01-01', '2026-12-27', now);
	assert.equal(long.range.from, 'Jan 1, 2026');
	assert.equal(long.range.to, 'Dec 27, 2026');

	// >740d -> monthly bars, and previous year label
	const months = rangeBars(parseDay('2024-01-15'), parseDay('2026-12-27'));
	assert.equal(months.at(-1).label, 'Dec 2026');
	const prev = summarizeRange(db, '2025-12-01', '2025-12-05', now);
	assert.equal(prev.range.from, 'Dec 1, 2025');
	assert.equal(prev.range.to, 'Dec 5, 2025');

	// Invalid inputs throw
	assert.throws(() => summarizeRange(db, '2026-12-20', '2026-12-10', now), /after end date/);
	assert.throws(() => summarizeRange(db, '2026-02-31', '2026-03-01', now), /invalid start date/);
	assert.throws(() => summarizeRange(db, '2026-02-01', 'bad', now), /invalid end date/);
});

test('CLI --custom reads ledger.db read-only, writes custom.json and custom PNGs, and leaves summary.json untouched', (t) => {
	const { d, db } = ledger(t);
	const ts = new Date(2026, 11, 15, 10, 0).getTime();
	db.prepare("INSERT INTO calls VALUES ('k1','claude',?,'m','s1',10,0,0,0,5,0,'standard',1.5,4,2)").run(ts);
	db.close();

	const summaryPath = path.join(d, 'summary.json');
	fs.writeFileSync(summaryPath, '{"sentinel":true}');
	const art = path.join(d, 'pictures');
	fs.mkdirSync(art, { recursive: true });
	const presetPng = path.join(art, '7d-all-usd.png');
	const dotPng = path.join(art, 'dot-claude.png');
	fs.writeFileSync(presetPng, 'keep-preset');
	fs.writeFileSync(dotPng, 'keep-dot');

	const script = path.join(import.meta.dirname, 'history.mjs');
	const out = execFileSync(process.execPath, ['--no-warnings', script, d, '--custom', '2026-12-14', '2026-12-16'], { encoding: 'utf8' });
	const meta = JSON.parse(out.trim());
	assert.equal(meta.fromIso, '2026-12-14');
	assert.equal(meta.toIso, '2026-12-16');

	assert.equal(fs.readFileSync(summaryPath, 'utf8'), '{"sentinel":true}');
	assert.equal(fs.readFileSync(presetPng, 'utf8'), 'keep-preset');
	assert.equal(fs.readFileSync(dotPng, 'utf8'), 'keep-dot');

	const custom = JSON.parse(fs.readFileSync(path.join(d, 'custom.json'), 'utf8'));
	assert.equal(custom.version, 1);
	assert.equal(custom.fromIso, '2026-12-14');
	assert.equal(custom.toIso, '2026-12-16');
	assert.equal(custom.range.providers[0].usd, 1.5);
	assert.ok(fs.existsSync(path.join(art, 'custom-all-usd.png')));
	assert.ok(fs.existsSync(path.join(art, 'custom-all-usd-share.png')));
	assert.ok(fs.existsSync(path.join(art, 'custom-claude-usd.png')));
	assert.deepEqual(fs.readdirSync(art).filter((f) => f.endsWith('.tmp')), []);

	// Switching to an empty custom range cleans up stale custom-*.png while keeping presets/dots
	execFileSync(process.execPath, ['--no-warnings', script, d, '--custom', '2026-12-01', '2026-12-03'], { encoding: 'utf8' });
	assert.deepEqual(fs.readdirSync(art).filter((f) => f.startsWith('custom-')), []);
	assert.equal(fs.readFileSync(presetPng, 'utf8'), 'keep-preset');
	assert.equal(fs.readFileSync(dotPng, 'utf8'), 'keep-dot');

	// Missing ledger fails cleanly
	const empty = fs.mkdtempSync(path.join(os.tmpdir(), 'history-empty-'));
	t.after(() => fs.rmSync(empty, { recursive: true, force: true }));
	assert.throws(() => execFileSync(process.execPath, ['--no-warnings', script, empty, '--custom', '2026-12-14', '2026-12-16'], { stdio: 'pipe' }));
});
