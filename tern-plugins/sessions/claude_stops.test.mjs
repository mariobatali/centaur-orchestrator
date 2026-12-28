import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { appendFileSync, copyFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { zstdCompressSync } from "node:zlib";

test("only the bound Claude chat's terminal API error can explain a footer", t => {
	const home = mkdtempSync(join(tmpdir(), "tern-claude-"));
	t.after(() => rmSync(home, { recursive: true, force: true }));
	const dir = join(home, "projects", "shared");
	const panes = join(home, "Tern", "panes");
	mkdirSync(dir, { recursive: true });
	mkdirSync(panes, { recursive: true });
	const probe = () => JSON.parse(execFileSync(process.execPath, [
		fileURLToPath(new URL("claude_stops.mjs", import.meta.url)), "1", "2",
	], { env: { ...process.env, LOCALAPPDATA: home, CLAUDE_CONFIG_DIR: home } }));
	const now = Date.now();
	const footer = "5m 07s · 09:19 AM";
	const text = "You've hit your 5-hour limit · resets 11:20am (America/Los_Angeles)";
	const id = randomUUID(), sibling = randomUUID(), uuid = randomUUID();
	function pane(key, session, time = now, state = "error") {
		const main = '.usage.text","k":"text","p":{"text":"' + footer + '","key":"text"}}]}],["add","dock","acp",null,{"id":"dock","k":"col","p":{"ternQuota":{"provider":"anthropic","name":"Claude Code","at":' + time;
		const meta = "state=" + state + ":app=claude:model=Opus:tokens=100\xb8\x02\x01\xa8\x03\x00\xb2\x03\x3f\x0a\x10tern_acp_session\x12\x2bclaude:" + session;
		writeFileSync(join(panes, key), Buffer.concat([Buffer.from("TDP1"), zstdCompressSync(Buffer.from(main)), zstdCompressSync(Buffer.from(meta, "latin1"))]));
	}
	const event = {
		type: "assistant", sessionId: id, uuid, timestamp: new Date(now).toISOString(),
		cwd: "shared", isApiErrorMessage: true, error: "rate_limit", isSidechain: false,
		message: { role: "assistant", content: [{ type: "text", text }] },
	};
	function log(session, changes = {}, after = "") {
		writeFileSync(join(dir, session + ".jsonl"), '{"type":"user","private":"secret"}\n' +
			JSON.stringify({ ...event, sessionId: session, ...changes }) + "\n" + after);
	}
	pane("1", id);
	pane("2", sibling);
	log(id);
	log(sibling, { isApiErrorMessage: false });
	assert.deepEqual(probe(), { 1: { footer: "· " + footer, text, time: Math.floor(now / 1000), token: "acp:" + id + ":" + uuid } });
	for (const after of ['{"type":"user"}', '{"type":"assistant"}', '{"type":']) {
		log(id, {}, after);
		assert.deepEqual(probe(), {});
	}
	for (const change of [{ sessionId: sibling }, { isSidechain: true }, { error: "other" }, { timestamp: "invalid" }]) {
		log(id, change);
		assert.deepEqual(probe(), {});
	}
	log(id);
	pane("1", id, now - 86400000);
	assert.deepEqual(probe(), {});
	pane("1", id, now, "idle");
	assert.deepEqual(probe(), {});
	pane("1", sibling);
	assert.deepEqual(probe(), {});
	pane("1", id);
	appendFileSync(join(panes, "1"), zstdCompressSync(Buffer.from("state=idle")));
	assert.deepEqual(probe(), {});
	pane("1", id);
	appendFileSync(join(panes, "1"), Buffer.from("28b52ffd", "hex"));
	assert.deepEqual(probe(), {});
	pane("1", id);
	const duplicate = join(home, "projects", "duplicate");
	mkdirSync(duplicate);
	copyFileSync(join(dir, id + ".jsonl"), join(duplicate, id + ".jsonl"));
	assert.deepEqual(probe(), {});
});
