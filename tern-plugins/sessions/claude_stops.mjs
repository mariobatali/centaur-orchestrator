/* Read-only fallback for Claude ACP panes whose last reply is only turn stats.
 * This is Tern's private Windows TDP1 format. Unknown shapes fail closed.
 * Only the final snapshot's typed session variable binds a pane to a chat.
 */
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { zstdDecompressSync } from "node:zlib";

const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/;
const magic = Buffer.from("28b52ffd", "hex");

function tail(file, size, header) {
	const fd = fs.openSync(file, "r");
	try {
		const stat = fs.fstatSync(fd);
		if (!stat.isFile()) return;
		if (header) {
			const prefix = Buffer.alloc(header.length);
			fs.readSync(fd, prefix, 0, prefix.length, 0);
			if (prefix.toString() !== header) return;
		}
		const buf = Buffer.alloc(Math.min(size, stat.size));
		if (fs.readSync(fd, buf, 0, buf.length, stat.size - buf.length) !== buf.length) return;
		return { buf, at: stat.mtimeMs };
	} finally {
		fs.closeSync(fd);
	}
}

function binding(file) {
	const { buf, at } = tail(file, 128 * 1024, "TDP1");
	// Snapshot data may span several independent zstd frames. Never search
	// earlier snapshots for a missing session ID or a previous footer.
	let end = buf.length;
	let text = "";
	for (let n = 0; n < 4; n++) {
		const start = buf.lastIndexOf(magic, end - 1);
		if (start < 0) return;
		const frame = zstdDecompressSync(buf.subarray(start, end), { maxOutputLength: 256 * 1024 });
		// Node can return an empty buffer for an unfinished frame header.
		if (!frame.length) return;
		text = frame.toString("latin1") + text;
		end = start;
		if (text.indexOf("tern_acp_session") !== text.lastIndexOf("tern_acp_session")) return;
		if (text.includes('"ternQuota"') && text.includes('.usage.text"')) break;
	}
	const match = text.match(/state=error:app=claude:[^\x00-\x1f]{1,100}\xb8\x02\x01\xa8\x03\x00\xb2\x03\x3f\x0a\x10tern_acp_session\x12\x2bclaude:([a-f0-9-]{36})$/);
	if (!match || !uuid.test(match[1])) return;
	const last = Buffer.from(text.slice(text.lastIndexOf('.usage.text"')), "latin1").toString();
	const footer = last.match(/^\.usage\.text","k":"text","p":\{"text":"([^"]{1,100})","key":"text"\}\}(?:\]\})+\],\["add","dock","acp",null,\{"id":"dock","k":"col","p":\{"ternQuota":\{"provider":"anthropic","name":"Claude Code","at":(\d{13})/);
	if (!footer) return;
	return { id: match[1], footer: "· " + footer[1], at, reading: Number(footer[2]) };
}

function stop(pane, projects) {
	if (!/^\d{1,16}$/.test(pane)) return;
	const file = path.join(process.env.LOCALAPPDATA, "Tern", "panes", pane);
	const { id, footer, at, reading } = binding(file);
	const matches = projects.map(dir => path.join(dir, id + ".jsonl")).filter(f => fs.existsSync(f));
	if (matches.length !== 1) return;
	// Do not scan backwards past a new prompt, partial write or other activity.
	const log = tail(matches[0], 64 * 1024);
	const data = log.buf.toString().trimEnd();
	const ev = JSON.parse(data.slice(data.lastIndexOf("\n") + 1));
	const time = Date.parse(ev.timestamp);
	const content = ev.message?.content;
	if (ev.type !== "assistant" || ev.message?.role !== "assistant" || ev.isSidechain !== false ||
		ev.sessionId !== id || !uuid.test(ev.uuid) || ev.isApiErrorMessage !== true || ev.error !== "rate_limit" ||
		!Number.isFinite(time) || Math.abs(time - reading) > 10000 || Math.abs(time - at) > 60000 ||
		time > Date.now() + 10000 || Date.now() - time > 8 * 86400000 ||
		!Array.isArray(content) || content.length !== 1 || content[0].type !== "text") return;
	const text = content[0].text;
	if (typeof text !== "string" || !/^you['’]ve hit your [\w-]+ limit · resets [\w ,:]+\([\w_/]+\)$/i.test(text)) return;
	if (fs.statSync(file).mtimeMs !== at || fs.statSync(matches[0]).mtimeMs !== log.at) return;
	return { footer, text, time: Math.floor(time / 1000), token: "acp:" + id + ":" + ev.uuid };
}

const root = path.join(process.env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), ".claude"), "projects");
const stops = {};
let projects;
try {
	projects = fs.readdirSync(root, { withFileTypes: true }).filter(e => e.isDirectory()).map(e => path.join(root, e.name));
} catch { /* Claude history is unavailable */ }
if (projects) {
	for (const pane of process.argv.slice(2)) {
		try { stops[pane] = stop(pane, projects); } catch { /* unavailable or incompatible snapshot */ }
	}
}
console.log(JSON.stringify(stops));
