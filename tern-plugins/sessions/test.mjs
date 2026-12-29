// Tests limits.luau, window.luau and host.luau outside Tern: node test.mjs
// Needs the `luau` runner (github.com/luau-lang/luau releases) on PATH, or its path in LUAU.
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const here = fileURLToPath(new URL(".", import.meta.url));
const read = (name) => readFileSync(join(here, name), "utf8").replace(/\r\n/g, "\n");

const harness = String.raw`
local h = { now = 0, files = {}, asked = {}, ran = {}, closed = {}, toasts = {}, pending_procs = {}, defer_proc = false, agents = {}, timers = {}, handlers = {}, seq = 0 }
-- Tern's os works in local time. The luau runner reads tables as UTC, so shift it here.
local real_os = os
local os = {
	time = function(t) return if t then real_os.time(t) + UTC_BEHIND_S else h.now end,
	date = function(f, t) return real_os.date("!" .. f, t - UTC_BEHIND_S) end,
}
local function at(day, hour, min) return TIMES[day .. "-" .. hour] + min * 60 end
local function copy(v)
	if type(v) ~= "table" then return v end
	local out = {}
	for k, x in v do out[k] = copy(x) end
	return out
end
-- Tern passes a scoped WindowCx userdata to each hook and destructs it when the hook returns.
local function make_cx()
	local alive = true
	local function check_alive()
		if not alive then error("userdata has been destructed") end
	end
	local cx = {
		agents = {
			transcript = function(_, pane, opts)
				check_alive()
				h.last_count = opts.last
				if h.on_transcript then h.on_transcript(pane, opts) end
				return h.messages or {}
			end,
			list = function() check_alive(); if h.list_fails then error("busy") end return h.agents end,
			ask = function(_, pane, text) check_alive(); if h.ask_fails then error("not ready") end; table.insert(h.asked, pane .. ":" .. text) end,
		},
		notify = function() check_alive(); return true end,
		toast = function(_, level, title, body) check_alive(); table.insert(h.toasts, { level = level, title = title, body = body }) end,
		session = {
			tabs = function() check_alive(); return h.tabs or {} end,
			panes = function() check_alive(); return h.panes or {} end,
		},
		layout = {
			name_tab = function(_, id, name)
				check_alive()
				for _, t in h.tabs do if t.id == id then t.name = name end end
			end,
			close = function(_, pid)
				check_alive()
				table.insert(h.closed, pid)
				if h.panes then
					local kept = {}
					for _, p in h.panes do if p.pane ~= pid then table.insert(kept, p) end end
					h.panes = kept
				end
			end,
			order_tab = function(_, id, position)
				check_alive()
				h.moves += 1
				local from
				for i, t in h.tabs do if t.id == id then from = i end end
				table.insert(h.tabs, position, table.remove(h.tabs, from))
				for i, t in h.tabs do t.position = i end
			end,
		},
	}
	return cx, function() alive = false end
end
local tern = {
	plugin = { data = "data", dir = "C:\\work\\centaur\\tern-plugins\\sessions" },
	json = { encode = copy, decode = copy },
	fs = {
		exists = function(p) return h.files[p] ~= nil end,
		read = function(p) if h.files[p] == nil then error("missing") end return h.files[p] end,
		write = function(p, v) h.files[p] = v end,
		remove = function(p) h.files[p] = nil end,
		mkdir = function() end,
		list = function(dir)
			local out = {}
			for p in h.files do
				if string.sub(p, 1, #dir + 1) == dir .. "/" then table.insert(out, string.sub(p, #dir + 2)) end
			end
			return out
		end,
	},
	kv = { set = function(k, v) h.kv = h.kv or {}; h.kv[k] = copy(v) end },
	timer = function(_, f) h.next = f end,
	on = function() end,
	command = function(spec) h.handlers[spec.id] = spec end,
	process = {
		run = function(argv, _opts, cb)
			table.insert(h.ran, copy(argv))
			if cb then
				local res = h.route_result or { status = 0, stdout = h.route_reply or { ok = true, summary = "routed" }, stderr = "" }
				if h.defer_proc then
					table.insert(h.pending_procs, function() cb(res) end)
				else
					cb(res)
				end
			end
		end,
	},
}
function h.request(req) h.seq += 1; h.files["data/requests/" .. h.seq .. ".json"] = req end
function h.agent(pane, state, text)
	h.agents = { { pane = pane, state = state, last_message = text, command = "claude", model = "opus", cwd = "x" } }
end
function h.flush_procs()
	local list = h.pending_procs
	h.pending_procs = {}
	for _, fn in list do fn() end
end
function h.tick()
	h.now += 1
	local tcx, drop = make_cx()
	h.next(tcx)
	drop()
end
function h.run_until(t)
	while h.now < t do
		h.now = math.min(t, h.now + 20)
		local tcx, drop = make_cx()
		h.next(tcx)
		drop()
	end
end
function h.reload(schedule, load)
	schedule.auto, schedule.items, schedule.handled, schedule.routes = false, {}, {}, {}
	load()
end
function h.reset(now) h.now = now; h.files = {}; h.asked = {}; h.ran = {}; h.closed = {}; h.toasts = {}; h.pending_procs = {}; h.defer_proc = false; h.panes = {}; h.route_reply = nil; h.route_result = nil; h.agents = {}; h.messages = nil; h.on_transcript = nil end
`;

// December 2026 in this machine's time zone, from node rather than Luau.
const times = [];
for (let day = 23; day <= 28; day++)
	for (let hour = 0; hour < 24; hour++) times.push(`["${day}-${hour}"]=${new Date(2026, 11, day, hour).getTime() / 1000}`);

const hostTest = String.raw`
h.reset(at(23, 12, 0))
local function node(kids) return { kids = kids } end
tern.ui = {
	row = node, col = node, text = node,
	card = function(title, body, opts) return { title = title, kids = body, opts = opts } end,
	node = function(kind, props, kids) return { kind = kind, p = props, kids = kids } end,
	button = function(label, props)
		assert(props.size == "md" and props.key and props.actions.click)
		assert(type(props.on) == "boolean" and type(props.busy) == "boolean" and props.disabled == props.busy)
		return { kind = "button", p = props, label = label }
	end,
	span = function(label, tone) h.tones[label] = tone; return label end,
	badge = function(label, tone) return { kind = "badge", label = label, tone = tone } end,
}
tern.block = { define = function(_, hooks) h.host = hooks end }
local renders, reads, spawns, pane_reads = 0, 0, 0, 0
tern.kv.get = function(k) reads += 1; return copy(h.kv[k]) end
tern.timer = function(ms, fn)
	local timer = { ms = ms, fire = fn, cancel = function(self) self.cancelled = true end }
	if ms == 60000 then h.stats_timer = timer end
	return timer
end
local run = tern.process.run
tern.process.run = function(argv, opts, cb)
	if argv[1] ~= "node" then return run(argv, opts, cb) end
	spawns += 1
	if h.stats_mode == "throw" then error("spawn failed") end
	if h.stats_mode == "defer" then h.stats_cb = cb; return end
	cb({ status = if h.stats_mode == "exit" then 1 else 0, stdout = if h.stats_mode == "invalid" then "bad json" else {} })
end
h.files[tern.plugin.dir .. "\\session_stats.mjs"] = true
tern.pane = { list = function() pane_reads += 1; return h.panes end }
;(function() -- Luau allows 200 locals per function
${read("host.luau")}
end)()
h.panes = {
	{ pane = 1, state = "idle" },
	{ pane = 2, is_delegate = true, parked = true, parent_pane = 1, state = "working", short_model = "opus", delegate_label = "review" },
	{ pane = 3, is_delegate = true, parent_pane = 99, state = "working" },
	{ pane = 4, is_delegate = true, parent_pane = 1, state = "idle", limited = true },
	{ pane = 5, is_delegate = true, parent_pane = 1, state = "waiting_input" },
}
table.insert(h.panes, { pane = 100 })
h.tones = {}
for _, a in h.panes do a.last = "hidden reply" end
h.kv.agents = { at = h.now, list = h.panes, parked_cleanable = 2 }
local cx = { pane = 100, render = function() renders += 1 end, toast = function(_, _, msg) h.toast = msg end }
local state = h.host.init(cx)
local rows = h.host.view(state).main.kids[1].kids
local byKey = {}
for i, row in rows do
	assert(not byKey[row.p.key])
	byKey[row.p.key] = row
	if row.p.key == "a2" then
		assert(rows[i-1].p.key == "a1" or rows[i-1].p.key == "r1")
	end
end
local function view()
	local out = {}
	for _, item in h.host.view(state).main.kids[1].kids do out[item.p.key] = item end
	return out
end
local function click(action)
	local act, val = action:match("^([^=]+)=(.*)$")
	h.host.event(state, { ev = "action", act = act, value = val }, cx)
end
local function sync()
	local timer = state.timer
	assert(timer and not timer.cancelled)
	timer.fire()
end
local function busy(btn, label)
	assert(btn.kind == "button" and btn.label == label and btn.p.busy and btn.p.disabled, label)
end
local function status()
	return view()["manager-status"].kids
end
for _, key in { "a1", "a3", "a4", "a5" } do
	for _, item in byKey[key].kids do assert(item.kids ~= "hidden reply" and item.p.key ~= "l") end
end
assert(rows[2].p.role == "manager-status" and status()[1].kids[1].label == "Live · updated now")
assert(status()[1].kids[2].label == "Auto-resume: OFF")
assert(byKey.summary.kids[2].p.gap == "md" and byKey.r4.p.gap == "md" and byKey.footer.p.gap == "md")
local dividers = 0
for _, row in rows do
	if row.p.role == "session-divider" then dividers += 1 end
end
assert(dividers == 4 and byKey["div-footer"] and not byKey["div-2"])
local legend = rows[#rows]
assert(legend.title == "Legend" and byKey.summary.kids[2].kids[3].p.on)
for _, label in { "● running", "◌ starting", "✓ done", "✗ failed", "■ stopped", "? lost", "↩ moved lead" } do
	assert(legend.kids[2].kids:find(label, 1, true))
end
local icons = legend.kids[4].kids
for i, name in { "bell", "clock", "play", "check" } do
	local pair = icons[i].kids
	assert(pair[1].kind == "icon" and pair[1].p.name == name)
	assert(pair[2].kids == ({ "Needs you", "Out of quota", "Working", "Done" })[i])
end
assert(icons[5].kids == "⏰ Scheduled resume")
click(byKey.summary.kids[2].kids[3].p.actions.click)
assert(not view().legend and not view().summary.kids[2].kids[3].p.on)
click("legend=toggle")
assert(view().legend)
local rename = byKey.footer.kids[2]
assert(rename.p.key == "rename-tabs" and rename.label == "Rename tabs" and rename.p.actions.click == "rename_tabs=all")
local event = { ev = "action", act = "rename_tabs", value = "all" }
h.host.event(state, event, cx)
assert(h.toast == "Renaming agent tabs…" and h.files["data/requests/" .. h.now .. "-" .. 1 .. ".json"].op == "rename_tabs")
busy(view().footer.kids[2], "Renaming tabs…")
assert(status()[2].kids == "Renaming tabs…")
h.kv.agents.renaming_tabs = true
h.kv.agents.rename_status = "Renaming 3 tabs with gemini-helium…"
sync()
assert(state.renaming_tabs and state.timer.ms == 2000)
assert(status()[2].kids == "Renaming 3 tabs with gemini-helium…")
for _, row in h.host.view(state).main.kids[1].kids do
	if row.p.key == "footer" then assert(row.kids[2].label == "Renaming 3 tabs with gemini-helium…") end
end
h.host.event(state, event, cx)
assert(h.toast == "Already renaming tabs…" and #tern.fs.list("data/requests") == 1)
assert(byKey.a1.kids[1].label == "Waiting on 1")
local child = byKey.a2
assert(child.p.role == "delegate-row" and child.kids[2].kids == "opus · review")
assert(byKey.a3.p.role == "card-working" and byKey.a5.p.role == "card-waiting_input")
assert(byKey.a4.p.role == "card-limited" and byKey.r4.kids[1].p.actions.click == "arm=4")
assert(string.match(byKey.r4.kids[3].p.actions.click, "^route=4:"))
local act, value = string.match(child.p.actions.click, "^(%w+)=(%d+)$")
h.host.event(state, { ev = "action", act = act, value = value, window = "phone" }, cx)
assert(table.concat(h.ran[#h.ran], " ") == "tern unpark --window phone 2")
h.host.event(state, { ev = "action", act = "open", value = "1", window = "phone" }, cx)
assert(table.concat(h.ran[#h.ran], " ") == "tern focus --window phone 1")
local prev_result = h.route_result
h.route_result = { status = 1, stdout = "", stderr = "not parked" }
h.host.event(state, { ev = "action", act = act, value = value, window = "phone" }, cx)
h.route_result = prev_result
assert(table.concat(h.ran[#h.ran - 1], " ") == "tern unpark --window phone 2")
assert(table.concat(h.ran[#h.ran], " ") == "tern focus --window phone 2")
h.panes[2].state = "idle"
h.panes[2].last = "review done: 0 ✗, 12 ✓"
sync()
local done = {}
for _, row in h.host.view(state).main.kids[1].kids do
	done[row.p.key] = row
end
assert(done.a1.kids[1].label == "1 delegate")
assert(done.a2.p.role == "delegate-row")
h.panes[2].last = "✗ failed: sandbox error"
sync()
local failed = {}
for _, row in h.host.view(state).main.kids[1].kids do
	failed[row.p.key] = row
end
assert(failed.a2.p.role == "card-idle")
assert(failed.a2.kids[#failed.a2.kids].kids == "✗ failed: sandbox error")
assert(string.match(failed.r2.kids[1].p.actions.click, "^route=2:"))
assert(h.tones["✗ failed: sandbox error"] == "error")
local snap = h.kv.agents
snap.renaming_tabs = false
snap.rename_status = nil
sync()
assert(not view().footer.kids[2].p.busy)
click("auto=1")
local auto = view().footer.kids[1]
busy(auto, "Auto-resume: ON")
assert(auto.p.on and auto.p.variant == "primary" and status()[1].kids[2].tone == "accent")
sync()
assert(view().footer.kids[1].p.busy)
snap.auto = true
sync()
assert(not view().footer.kids[1].p.busy)
click("auto=0")
busy(view().footer.kids[1], "Auto-resume: OFF")
h.now += 10
sync()
assert(view().footer.kids[1].p.on and not view().footer.kids[1].p.busy)
click("clean_parked=all")
busy(view().footer.kids[3], "Cleaning…")
assert(status()[2].kids == "Cleaning parked…")
snap.parked_cleanable = 0
sync()
assert(not view().footer.kids[3])
click("arm=4")
busy(view().r4.kids[1], "Scheduling…")
h.panes[4].resume_at = h.now + 100
sync()
assert(status()[1].kids[3].label == "⏰ 1 scheduled")
click("cancel=4")
busy(view().r4.kids[1], "Cancelling…")
h.panes[4].resume_at = nil
sync()
click("now=4")
busy(view().r4.kids[1], "Sending continue…")
h.now += 1
snap.last_op = { id = state.pending["4"].id, text = "Couldn't resume yet", level = "warning", at = h.now }
sync()
assert(not view().r4.kids[1].p.busy and status()[2].kids == "⚠ Couldn't resume yet · now")
click("route_toggle=1")
assert(view().r1.kids[1].p.on and #view().r1.kids > 1)
-- Finding 13: OpenCode route button is hidden when opencode_off is omitted or true, shown when false.
local function has_opencode_btn(action_row)
	for _, btn in action_row.kids do
		if btn.p and btn.p.key == "rt-opencode" then return true end
	end
	return false
end
assert(not has_opencode_btn(view().r1) and not has_opencode_btn(view().r4))
local prev_reqs = #tern.fs.list("data/requests")
click("route=4:opencode")
assert(#tern.fs.list("data/requests") == prev_reqs)
h.kv.agents.opencode_off = false
sync()
assert(has_opencode_btn(view().r1) and has_opencode_btn(view().r4))
h.kv.agents.opencode_off = true
sync()
assert(not has_opencode_btn(view().r1) and not has_opencode_btn(view().r4))
click("route=4:codex")
busy(view().r4.kids[1], "Handing off to Codex…")
assert(string.find(status()[2].kids, "Handing off to Codex…", 1, true))
local n = #tern.fs.list("data/requests")
click("now=4")
click("route=4:agy")
assert(#tern.fs.list("data/requests") == n)
h.panes[4].routing_to = "codex"
h.panes[4].routing_status = "Handing off to Codex · summary by gemini-helium…"
h.now += 12
snap.at = h.now - 4
sync()
assert(status()[1].kids[1].label == "Live · updated 4s ago")
assert(not state.pending["4"] and state.timer.ms == 2000)
busy(view().r4.kids[1], "Handing off to Codex · summary by gemini-helium…")
assert(string.find(status()[2].kids, "Handing off to Codex · summary by gemini-helium…", 1, true))
click("arm=4")
click("route=4:agy")
assert(#tern.fs.list("data/requests") == n)
-- The paused alarm can be cancelled while the route runs.
h.panes[4].resume_at = h.now + 100
sync()
assert(#status()[1].kids == 2 and view().r4.kids[2].label == "Cancel resume")
click(view().r4.kids[2].p.actions.click)
assert(#tern.fs.list("data/requests") == n + 1 and #view().r4.kids == 1)
state.pending["4"] = nil
h.panes[4].resume_at = nil
h.panes[4].routing_to = nil
h.panes[4].routing_status = nil
snap.last_op = { text = "Routed to Codex", level = "success", at = h.now }
sync()
assert(not view().r4.kids[1].p.busy and status()[2].kids == "✓ Routed to Codex · now")
assert(state.timer.ms == 10000 and h.stats_timer.ms == 60000 and spawns == 1)
local idle = state.timer
click("refresh=all")
local pending = state.pending.refresh
assert(idle.cancelled and state.timer.ms == 2000 and pending.wait_desktop)
assert(h.files["data/requests/" .. pending.id .. ".json"].op == "refresh")
assert(h.files["data/../quota/refresh-request"] == tostring(h.now))
busy(view().summary.kids[2].kids[1], "Refreshing…")
assert(status()[2].kids == "Refreshing…")
assert(h.host.key(state, { text = "r" }, cx))
click("refresh=all")
assert(state.pending.refresh == pending and spawns == 2)
h.now += 2
sync()
assert(state.pending.refresh and state.timer.ms == 2000)
snap.refresh_id = pending.id
sync()
assert(not state.pending.refresh and state.timer.ms == 10000 and status()[2].kids == "ⓘ Sessions refreshed · now")

local function step(seconds)
	h.now += seconds
	sync()
end
local before, kv, nodes, panes = renders, reads, spawns, pane_reads
for _ = 1, 5 do step(10) end
assert(renders == before and reads == kv + 5 and spawns == nodes and pane_reads == panes)
step(10)
assert(renders == before + 1 and not state.stale)
h.stats_timer.fire()
assert(spawns == nodes + 1 and renders == before + 1)
snap.status_rev = 2
snap.last_op = { text = "Route to Codex failed", level = "error", body = "offline: login expired", at = h.now + 10 }
h.files["data/../quota/kv.json"] = { codex = { reading = { windows = ROOM } } }
step(10)
assert(renders == before + 2 and status()[2].kids == "✗ Route to Codex failed: offline: login expired · now")
assert(view()["quota-strip"].kids[1].p.actions.click == "usage=open")
snap.last_op = { text = "Gave up", level = "warning", body = "Input unavailable", at = h.now }
snap.status_rev += 1
step(10)
assert(status()[2].kids == "⚠ Gave up: Input unavailable · 10s ago")

h.stats_mode = "defer"
assert(h.host.key(state, { text = "r" }, cx))
busy(view().summary.kids[2].kids[1], "Refreshing…")
assert(state.timer.ms == 2000 and state.pending.refresh.wait_desktop)
-- CF3: an unrelated heartbeat (snap.at bump without matching refresh_id) must not confirm refresh.
snap.at = h.now + 1
h.stats_cb({ status = 0, stdout = {} })
step(2)
assert(state.pending.refresh)
snap.refresh_id = state.pending.refresh.id
step(2)
assert(not state.pending.refresh and state.timer.ms == 10000)
-- CF2: routine info refresh does not hide a recent warning/error last_op.
assert(status()[2].kids == "⚠ Gave up: Input unavailable · 14s ago")
snap.last_op = { text = "Routed to Codex", level = "success", at = h.now }
for _, mode in { "exit", "invalid", "throw", "ok" } do
	h.stats_mode = mode
	click("refresh=all")
	snap.refresh_id = state.pending.refresh.id
	step(2)
	assert(not state.pending.refresh)
	assert(status()[2].kids == (if mode == "ok" then "ⓘ Sessions refreshed · now" else "⚠ Sessions refreshed (stats unavailable) · now"))
end
-- CF4: done_ids confirms an earlier pending request even when last_op moved on.
click("now=4")
click("auto=0")
local now_id = state.pending["4"].id
local auto_id = state.pending.auto.id
snap.auto = false
snap.last_op = { text = "Auto-resume: OFF", level = "success", at = h.now, id = auto_id }
snap.done_ids = { [now_id] = h.now, [auto_id] = h.now }
step(2)
assert(not state.pending["4"] and not state.pending.auto)
click("refresh=all")
step(10)
assert(not state.pending.refresh and status()[2].kids == "⚠ Desktop refresh not confirmed · now")
h.stats_mode = "defer"
click("refresh=all")
snap.refresh_id = state.pending.refresh.id
step(10)
assert(not state.pending.refresh and status()[2].kids == "⚠ Sessions refreshed (stats unavailable) · now")
h.stats_cb({ status = 0, stdout = {} })
h.stats_mode = nil
snap.at = h.now - 150
step(0)
assert(not state.stale)
step(1)
assert(state.stale and status()[1].kids[1].tone == "warning")
local requests = #tern.fs.list("data/requests")
click("refresh=all")
assert(not state.pending.refresh.wait_desktop and #tern.fs.list("data/requests") == requests)
step(2)
assert(not state.pending.refresh)
step(121)
assert(status()[1].kids[1].label == "Paused" and #status() == 2 and not view().r4)
snap.at = h.now
sync()
assert(not state.stale)
snap.at = h.now - 4
state = h.host.init(cx)
assert(#tern.fs.list("data/requests") == requests and state.timer.ms == 10000)
snap.at -= 1
state = h.host.init(cx)
assert(#tern.fs.list("data/requests") == requests + 1 and state.opening and not state.pending.refresh)
snap.refresh_id = state.opening.id
step(2)
assert(not state.opening and state.timer.ms == 10000)
-- A delayed click must not acquire the newer turn's authority after a refresh.
local function card(token)
	h.panes[4].stop_token = token
	snap.at = h.now
	state = h.host.init(cx)
	return view().r4.kids[2].p.actions.click
end
local old = card("acp:chat:old")
local current = card("acp:chat:current")
local before_click = #tern.fs.list("data/requests")
click(old)
assert(not state.pending["4"] and #tern.fs.list("data/requests") == before_click)
click(current)
local req = h.files["data/requests/" .. state.pending["4"].id .. ".json"]
assert(req.stop_token == "acp:chat:current" and req.pane == "4" and req.op == "now")
-- An alarm on hold after an unclear route says so, isn't counted as scheduled, and waits for the owner.
h.panes[4].route_held, h.panes[4].resume_at = true, h.now + 100
card("acp:chat:held")
assert(#status()[1].kids == 2 and view().r4.kids[1].kids:match("^⚠ route unclear · resume .+ on hold$"))
assert(view().r4.kids[2].label == "Resume now" and view().r4.kids[3].label == "Cancel" and #view().r4.kids > 3)
h.panes[4].route_held, h.panes[4].resume_at = nil, nil
-- The hold can always be cancelled: with its proof gone, with no alarm, and when the proof changes under the click.
h.panes[4].route_held = true
local cancel = card("acp:chat:held") and view().r4.kids[2]
assert(cancel.label == "Cancel")
card(nil)
click(cancel.p.actions.click)
assert(state.pending["4"].op == "cancel")
h.panes[4].route_held = nil
-- Also on a delegate that isn't out of quota.
local was = h.panes[4].limited
h.panes[4].route_held, h.panes[4].limited = true, false
assert(card("acp:chat:held") == "cancel=4:acp:chat:held")
h.panes[4].route_held, h.panes[4].limited = nil, was
-- A card whose turn went to another chat has no buttons, because every one would be refused.
h.panes[4].moved = true
pcall(card, "acp:chat:moved") -- it returns a button, and there is none
assert(#view().r4.kids == 1 and view().r4.kids[1].kids:match("^↩ moved to another chat"))
h.panes[4].moved = nil
-- A click on a card that is gone, because its chat was handed off.
local late = card("acp:chat:late")
local gone = table.remove(h.panes, 4)
snap.at = h.now
state = h.host.init(cx)
local queued = #tern.fs.list("data/requests")
click(late)
click("route=4:codex")
assert(#tern.fs.list("data/requests") == queued and status()[2].kids == "⚠ That chat moved or closed · now")
table.insert(h.panes, 4, gone)
-- Turn changes after the click but before the desktop consumes the request.
h.reset(h.now)
tern.process.run = run
h.agent(4, "idle", "· 5m 07s · 09:19 AM")
h.route_reply = { ["4"] = { footer = h.agents[1].last_message, text = CLAUDE_5H, time = NOON, token = "acp:chat:next" } }
schedule.auto, schedule.items = false, {}
local desktop = make_cx()
publish(desktop, true)
publish(desktop, true)
assert(h.kv.agents.list[1].stop_token == "acp:chat:next")
h.request(req)
handle_requests(desktop)
assert(not schedule.items["4"] and #h.asked == 0 and last_op.text == "Session changed")
print("host passed")
`;

const source = [
	`local UTC_BEHIND_S = ${new Date(2026, 11, 23).getTimezoneOffset() * 60}\nlocal TIMES = {${times.join(",")}}`,
	harness,
	`local limits = (function()\n${read("limits.luau")}\nend)()`,
	read("window.luau").replace('local limits = require("./limits")\n', ""),
	read("window_test.luau"),
	hostTest,
].join("\n");

const dir = mkdtempSync(join(tmpdir(), "tern-inbox-"));
try {
	writeFileSync(join(dir, "bundle.luau"), source);
	process.stdout.write(execFileSync(process.env.LUAU || "luau", [join(dir, "bundle.luau")], { encoding: "utf8" }));
} catch (e) {
	const line = Number(String(e.stderr).match(/bundle\.luau:(\d+)/)?.[1]);
	if (line) console.error(source.split("\n")[line - 1]);
	process.stdout.write((e.stdout || "") + (e.stderr || e.message));
	process.exitCode = 1;
} finally {
	rmSync(dir, { recursive: true, force: true });
}
