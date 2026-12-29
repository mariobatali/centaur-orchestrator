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
		assert((props.size == "md" or props.size == "sm") and props.key and props.actions.click)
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
local function find_key(n, key)
	if type(n) ~= "table" then return nil end
	if n.p and n.p.key == key then return n end
	if type(n.kids) == "table" then
		for _, k in n.kids do
			local hit = find_key(k, key)
			if hit then return hit end
		end
	end
	return nil
end
local function view()
	local res = h.host.view(state)
	local out = {}
	for _, item in res.main.kids do
		out[item.p.key] = item
		if item.p.key == "cards" then
			for _, card in item.kids do out[card.p.key] = card end
		end
	end
	out._dock = res.dock
	out._layer = if res.layer and #res.layer.kids > 0 then res.layer else nil
	return out
end
local function click(action, extra)
	local act, val = action:match("^([^=]+)=(.*)$")
	if not act then act = action end
	local ev = { ev = "action", act = act, value = val }
	if extra then for k, v in extra do ev[k] = v end end
	h.host.event(state, ev, cx)
end
local function menu_pick(menu_node, id_prefix)
	for _, item in menu_node.p.items do
		if type(item) == "table" and item.id and (item.id == id_prefix or item.id:sub(1, #id_prefix) == id_prefix) then
			return item
		end
	end
	error("menu item not found: " .. id_prefix)
end
local function sync()
	local timer = state.timer
	assert(timer and not timer.cancelled)
	timer.fire()
end
local function busy(btn, label)
	assert(btn.kind == "button" and btn.label == label and btn.p.busy and btn.p.disabled, label)
end
-- A hand-off is a line that wraps, not a button: its text can be long, and Cancel must stay on a phone's screen.
local function handoff(label)
	local note = find_key(view().a4, "handoff")
	assert(note and note.kids[1].kind == "spinner" and find_key(note, "txt").kids == label and find_key(note, "txt").p.wrap ~= "none", label)
	assert(not find_key(view().a4, "pair"), "no action may start during a hand-off")
	local top = view()["active-note"]
	assert(not (top and top.p.label:find("Handing off", 1, true)), "the card says it, so the top must not")
end
local function refresh_busy()
	local btn = find_key(view().header, "ref")
	assert(btn.p.title == "Refreshing…" and btn.p.aria == "Refreshing…" and btn.p.busy and btn.p.disabled)
end
local function notice()
	local v = view()
	for _, key in { "stale-note", "active-note", "feedback-note" } do
		if v[key] then return v[key].p.label end
	end
	return nil
end

local byKey = view()
local rows = h.host.view(state).main.kids
local cards = byKey.cards.kids
local seen_keys = {}
for _, r in cards do
	assert(not seen_keys[r.p.key], "dup key " .. tostring(r.p.key))
	seen_keys[r.p.key] = true
	assert(r.p.key ~= "a2", "nested delegate must live inside its parent card")
end
-- Never leak hidden replies.
for _, key in { "a1", "a3", "a4", "a5" } do
	local card = byKey[key]
	assert(card and card.kind == "card", key)
	assert(not (card.p.actions and card.p.actions.click), "outer card must not handle click directly: " .. key)
	for _, part in { "av", "top", "m" } do
		local node = find_key(card, part)
		if part ~= "m" or node then assert(node.p.actions.click == "open=" .. key:sub(2), key .. " " .. part) end
	end
	-- Buttons must not sit inside anything that opens the tab.
	assert(not find_key(card, "info").p.actions and not find_key(card, "extra").p.actions)
	assert(not find_key(find_key(card, "top"), "end") and not find_key(find_key(card, "top"), "acts"))
	-- A long title is cut; the state beside it never leaves the card.
	local top = find_key(card, "top")
	assert(top.p.min.w == 1 and top.p.max.w == 1)
	assert(find_key(top, "title").p.wrap == "none" and find_key(top, "status").p.shrink == 0)
	assert(not find_key(card, "l"))
end
-- Header: ONE row with the name, what needs attention, two icon tools and the menu; no summary row, no idle notice.
assert(rows[1].p.key == "header" and not byKey.summary)
assert(not byKey["stale-note"] and not byKey["active-note"] and not byKey["feedback-note"])
local hdr_pair = find_key(byKey.header, "tools")
local hdr_menu = find_key(byKey.header, "more")
assert(hdr_pair and hdr_pair.kind == "buttons" and hdr_pair.p.variant == "joined")
assert(#hdr_pair.kids == 2 and hdr_pair.kids[1].p.title == "Refresh" and hdr_pair.kids[2].p.title == "Usage Limits" and hdr_menu.kind == "menu")
for _, b in hdr_pair.kids do -- icon only: a tooltip and a spoken name, no visible text
	assert(b.label == "" and b.p.icon and b.p.title and b.p.aria == b.p.title)
end
assert(hdr_pair.kids[1].p.actions.click == "refresh=all" and hdr_pair.kids[2].p.actions.click == "usage=open")
assert(table.concat(find_key(byKey.header, "tally").kids):find("1 needs you  1 limited", 1, true))
assert(menu_pick(hdr_menu, "auto").checked == false)
assert(menu_pick(hdr_menu, "rename_tabs").label == "Rename tabs")
assert(menu_pick(hdr_menu, "clean_parked").label == "Clean parked (2)")
assert(menu_pick(hdr_menu, "legend").checked == false)
-- Dock status bar carries Live/Paused, Auto-resume toggle, scheduled count, and low-priority key hints.
local dock_bar = find_key(byKey._dock, "bar")
assert(dock_bar and dock_bar.kind == "status")
assert(find_key(dock_bar, "sync").p.text == "Live" and find_key(dock_bar, "auto").p.text == "Auto-resume off")
assert(find_key(dock_bar, "auto").p.actions.click == "auto=1")
assert(find_key(dock_bar, "keys").p.side == "right" and find_key(dock_bar, "keys").p.priority < find_key(dock_bar, "auto").p.priority)
-- Legend starts collapsed; toggles from overflow menu and Hide button.
assert(not byKey.legend)
click("legend", { checked = true })
local legend = view().legend
assert(legend and legend.p.role == "legend" and find_key(legend, "end").label == "Hide")
assert(legend.kids[3].kids:find("● running", 1, true))
local icons = find_key(legend, "icons").kids
for i, name in { "bell", "clock", "warn", "corner-down-right" } do
	local pair = icons[i].kids
	assert(pair[1].kind == "icon" and pair[1].p.name == name)
	assert(pair[2].kids == ({ "Needs you", "Scheduled", "Route unclear", "Moved chat" })[i])
end
click(find_key(legend, "end").p.actions.click)
assert(not view().legend)
click("legend=toggle")
assert(view().legend)
click("legend=toggle")
assert(not view().legend)
-- Idle/waiting lead card puts Route inside a compact card-head ⋯ menu (no floating action row).
assert(find_key(byKey.a1, "end").kind == "menu" and not find_key(byKey.a1, "acts"))
assert(menu_pick(find_key(byKey.a1, "end"), "route_toggle=").id == "route_toggle=1")
-- Provider avatars replace generic card icons, with live status dots on urgent/working cards.
assert(find_key(byKey.a1, "av").kind == "avatar" and find_key(byKey.a1, "av").p.status == nil)
assert(find_key(byKey.a3, "av").p.status == "accent" and find_key(byKey.a4, "av").p.status == "error" and find_key(byKey.a5, "av").p.status == "warning")
-- Quiet vs urgent: only sessions that need the owner get a frame. "bare" is the one look the phone, which has no
-- plugin CSS, draws without any; its lost padding comes back as equal insets on both sides.
assert(byKey.a1.p.variant == "bare" and byKey.a3.p.variant == "bare" and byKey.a4.p.variant == nil and byKey.a5.p.variant == nil)
assert(find_key(byKey.a1, "in-left").p.min.w == find_key(byKey.a1, "in-right").p.min.w and not find_key(byKey.a4, "calm"))
assert(byKey.a1.p.mark == "quiet" and byKey.a1.p.tone == "neutral" and byKey.a3.p.mark == "quiet")
assert(byKey.a4.p.mark == "urgent" and byKey.a4.p.tone == "error" and byKey.a5.p.mark == "urgent" and byKey.a5.p.tone == "warning")
-- Rename tabs via menu item (menu sends act without value).
h.host.event(state, { ev = "action", act = "rename_tabs" }, cx)
assert(h.toast == "Renaming agent tabs…" and h.files["data/requests/" .. h.now .. "-" .. 1 .. ".json"].op == "rename_tabs")
assert(menu_pick(find_key(view().header, "more"), "rename_tabs").disabled == true)
assert(notice() == "Renaming tabs…")
h.kv.agents.renaming_tabs = true
h.kv.agents.rename_status = "Renaming 3 tabs with gemini-helium…"
sync()
assert(state.renaming_tabs and state.timer.ms == 2000)
assert(notice() == "Renaming 3 tabs with gemini-helium…")
assert(menu_pick(find_key(view().header, "more"), "rename_tabs").label == "Renaming 3 tabs with gemini-helium…")
h.host.event(state, { ev = "action", act = "rename_tabs" }, cx)
assert(h.toast == "Already renaming tabs…" and #tern.fs.list("data/requests") == 1)
-- Helper row lives INSIDE parent card a1, on one line that can't overflow. A lead with helpers running isn't "Done".
assert(find_key(byKey.a1, "status").kids[1] == "Waiting on 1")
local child = find_key(byKey.a1, "a2")
assert(child and child.kind == "row" and child.p.role == "delegate-row" and child.p.max.w == 1)
assert(find_key(child, "glyph").p.name == "activity" and find_key(child, "label").kids == "review" and find_key(child, "model").kids == "opus")
assert(byKey.a3.p.role == "card-working" and byKey.a5.p.role == "card-waiting_input")
-- Out-of-quota card keeps actions INSIDE the card on ONE row: joined pair + ⋯ menu!
local a4_acts = find_key(byKey.a4, "acts").kids
assert(#a4_acts == 2 and a4_acts[1].kind == "buttons" and a4_acts[1].p.variant == "joined" and a4_acts[2].kind == "menu")
assert(a4_acts[1].kids[1].p.actions.click == "arm=4" and a4_acts[1].kids[2].p.actions.click == "route_toggle=4")
assert(menu_pick(a4_acts[2], "now=").id == "now=4")
assert(find_key(byKey.a4, "acts").p.wrap ~= true)
-- Parked delegate card unparks into its own tab (falls back to focus if unpark fails).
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
-- Done delegate stays nested inside a1.
h.panes[2].state = "idle"
h.panes[2].last = "review done: 0 ✗, 12 ✓"
sync()
local done = view()
assert(find_key(done.a1, "status").kids[1] == "Done")
assert(find_key(find_key(done.a1, "a2"), "glyph").p.name == "check")
-- Failed delegate pops out as its own card with error line and single Route button.
h.panes[2].last = "✗ failed: sandbox error"
sync()
local failed = view()
assert(failed.a2.p.role == "card-idle" and failed.a2.p.mark == "urgent" and failed.a2.p.tone == "error")
assert(find_key(failed.a2, "status").kids[1] == "Failed" and find_key(failed.a2, "av").p.status == "error")
assert(find_key(failed.a2, "l").kids == "✗ failed: sandbox error")
assert(find_key(failed.a2, "acts").kids[1].p.actions.click == "route_toggle=2")
assert(h.tones["✗ failed: sandbox error"] == "error")
-- It sorts under the sessions that need the owner and above every calm one, and 1-9 follow what is drawn.
local function order()
	local out = {}
	for _, card in view().cards.kids do table.insert(out, card.p.key) end
	return table.concat(out, " ")
end
assert(order() == "a5 a4 a2 a3 a1", order())
assert(tostring(state.agents[3].pane) == "2")
-- Nothing else moves: without the failure it is back under its lead, and the rest keep their order.
h.panes[2].last = "review done: 0 ✗, 12 ✓"
sync()
assert(order() == "a5 a4 a3 a1", order())
h.panes[2].last = "✗ failed: sandbox error"
sync()
-- Menu actions: auto-resume toggle & clean parked.
local snap = h.kv.agents
snap.renaming_tabs = false
snap.rename_status = nil
sync()
assert(not menu_pick(find_key(view().header, "more"), "rename_tabs").disabled)
click("auto", { checked = true })
assert(find_key(view()._dock, "auto").p.text == "Auto-resume on")
assert(menu_pick(find_key(view().header, "more"), "auto").checked == true)
assert(notice() == "Saving auto-resume…")
snap.auto = true
sync()
assert(not notice())
-- The bottom bar switches it too, always to the opposite of what it shows.
assert(find_key(view()._dock, "auto").p.actions.click == "auto=0")
click("auto", { checked = false })
h.now += 10
sync()
assert(find_key(view()._dock, "auto").p.text == "Auto-resume on")
click("clean_parked")
assert(notice() == "Cleaning parked…")
snap.parked_cleanable = 0
sync()
local has_clean = false
for _, it in find_key(view().header, "more").p.items do if type(it) == "table" and it.id == "clean_parked" then has_clean = true end end
assert(not has_clean)
-- Schedule / cancel / now lifecycle.
click("arm=4")
busy(find_key(view().a4, "acts").kids[1], "Scheduling…")
h.panes[4].resume_at = h.now + 100
sync()
assert(find_key(view()._dock, "armed").p.text == "1 scheduled")
local sched_acts = find_key(view().a4, "acts").kids
assert(#sched_acts == 2 and sched_acts[1].kind == "buttons" and sched_acts[1].kids[1].label == "Resume now" and sched_acts[1].kids[2].label == "Route" and sched_acts[2].kind == "menu")
assert(menu_pick(sched_acts[2], "cancel=").id == "cancel=4")
-- Menu emits full id as ev.act with nil value; host splits on "=".
h.host.event(state, { ev = "action", act = "cancel=4" }, cx)
busy(find_key(view().a4, "acts").kids[1], "Cancelling…")
h.panes[4].resume_at = nil
sync()
click("now=4")
busy(find_key(view().a4, "acts").kids[1], "Sending continue…")
h.now += 1
snap.last_op = { id = state.pending["4"].id, text = "Couldn't resume yet", level = "warning", at = h.now }
sync()
assert(not find_key(view().a4, "acts").kids[1].p.busy and notice() == "Couldn't resume yet · now")
-- Route sheet bottom overlay opens/closes and routes to eligible targets.
click("route_toggle=1")
local sheet = find_key(view()._layer, "route-sheet")
assert(sheet and sheet.kind == "overlay" and sheet.p.side == "bottom" and sheet.p.modal == true)
assert(#find_key(sheet, "targets").kids >= 1)
-- OpenCode is switched off as a target: never offered, not even with room to spare, and a stale click is refused.
do
	local kept_quota = state.quota
	local room = { reading = { windows = { { label = "5h", used = 0.05, resets = h.now + 3600 } } } }
	state.quota = { opencode = room, claude = room, codex = room, antigravity = room, stencil = room }
	local function drawn(n)
		if type(n) == "string" then return n:lower():find("opencode", 1, true) ~= nil end
		if type(n) ~= "table" then return false end
		for _, v in n do if drawn(v) then return true end end
		return false
	end
	for _, pane in { "1", "4", "5" } do
		state.route_pane = pane
		local open = find_key(view()._layer, "route-sheet")
		local ids = {}
		for _, item in find_key(open, "targets").kids do ids[item.p.key] = true end
		assert(ids.claude and ids.codex and ids.agy and ids.stencil and not ids.opencode, "targets of " .. pane)
		assert(not drawn(open), "OpenCode drawn in the Route sheet of " .. pane)
	end
	assert(not drawn(h.host.view(state)), "OpenCode drawn while no chat runs on it")
	local asked = #tern.fs.list("data/requests")
	click("route=1:opencode")
	assert(#tern.fs.list("data/requests") == asked and not state.pending["1"])
	-- A chat already running there keeps its name.
	local lead
	for _, a in state.agents do if a.pane == 1 then lead = a end end
	local was = lead.provider
	lead.provider = "opencode"
	assert(find_key(view().a1, "av").p.title == "OpenCode")
	lead.provider = was
	state.quota, state.route_pane = kept_quota, "1"
end
assert(h.host.key(state, { name = "escape" }, cx) == true)
assert(not view()._layer)
click("route_toggle=4")
assert(find_key(view()._layer, "route-sheet"))
click("route_close=1")
assert(not view()._layer)
click("route=4:codex")
handoff("Handing off to Codex…")
local n = #tern.fs.list("data/requests")
click("now=4")
click("route=4:agy")
assert(#tern.fs.list("data/requests") == n)
h.panes[4].routing_to = "codex"
h.panes[4].routing_status = "Handing off to Codex · summary by gemini-helium…"
h.now += 12
snap.at = h.now - 4
sync()
assert(not state.pending["4"] and state.timer.ms == 2000)
handoff("Handing off to Codex · summary by gemini-helium…")
-- With no card to carry it, the top does: a helper on one line under its lead, and a tab that just closed.
state.pending["3"] = { op = "route", at = h.now, target = "claude" }
for _, a in state.agents do if a.pane == 3 then a.nested = true end end
assert(notice():find("^Handing off to Claude Code… %(.+%)$"), notice())
state.pending["3"] = nil
state.pending["77"] = { op = "route", at = h.now, target = "claude" }
assert(notice() == "Handing off to Claude Code…")
state.pending["77"] = nil
sync()
assert(notice() == nil or not notice():find("Handing off", 1, true))
click("arm=4")
click("route=4:agy")
assert(#tern.fs.list("data/requests") == n)
-- The paused alarm can be cancelled while the route runs.
h.panes[4].resume_at = h.now + 100
sync()
local rt_acts = find_key(view().a4, "acts").kids
assert(#rt_acts == 1 and rt_acts[1].label == "Cancel resume")
click(rt_acts[1].p.actions.click)
assert(#tern.fs.list("data/requests") == n + 1 and not find_key(view().a4, "acts") and find_key(view().a4, "handoff"))
state.pending["4"] = nil
h.panes[4].resume_at = nil
h.panes[4].routing_to = nil
h.panes[4].routing_status = nil
snap.last_op = { text = "Routed to Codex", level = "success", at = h.now }
sync()
assert(not find_key(view().a4, "acts").kids[1].p.busy and notice() == "Routed to Codex · now")
assert(state.timer.ms == 10000 and h.stats_timer.ms == 60000 and spawns == 1)
-- Refresh lifecycle & shortcut.
local idle = state.timer
click("refresh=all")
local pending = state.pending.refresh
assert(idle.cancelled and state.timer.ms == 2000 and pending.wait_desktop)
assert(h.files["data/requests/" .. pending.id .. ".json"].op == "refresh")
assert(h.files["data/../quota/refresh-request"] == tostring(h.now))
refresh_busy()
assert(notice() == "Refreshing…")
assert(h.host.key(state, { text = "r" }, cx))
click("refresh=all")
assert(state.pending.refresh == pending and spawns == 2)
h.now += 2
sync()
assert(state.pending.refresh and state.timer.ms == 2000)
snap.refresh_id = pending.id
sync()
assert(not state.pending.refresh and state.timer.ms == 10000 and notice() == "Sessions refreshed · now")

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
assert(renders == before + 2 and notice() == "Route to Codex failed: offline: login expired · now")
assert(view()["quota-strip"].kids[1].p.actions.click == "usage=open")
assert(find_key(view()["quota-strip"].kids[1], "ring").kind == "meter" and find_key(view()["quota-strip"].kids[1], "ring").p.style == "ring")
snap.last_op = { text = "Gave up", level = "warning", body = "Input unavailable", at = h.now }
snap.status_rev += 1
step(10)
assert(notice() == "Gave up: Input unavailable · 10s ago")

h.stats_mode = "defer"
assert(h.host.key(state, { text = "r" }, cx))
refresh_busy()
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
assert(notice() == "Gave up: Input unavailable · 14s ago")
snap.last_op = { text = "Routed to Codex", level = "success", at = h.now }
for _, mode in { "exit", "invalid", "throw", "ok" } do
	h.stats_mode = mode
	click("refresh=all")
	snap.refresh_id = state.pending.refresh.id
	step(2)
	assert(not state.pending.refresh)
	assert(notice() == (if mode == "ok" then "Sessions refreshed · now" else "Sessions refreshed (stats unavailable) · now"))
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
assert(not state.pending.refresh and notice() == "Desktop refresh not confirmed · now")
h.stats_mode = "defer"
click("refresh=all")
snap.refresh_id = state.pending.refresh.id
step(10)
assert(not state.pending.refresh and notice() == "Sessions refreshed (stats unavailable) · now")
h.stats_cb({ status = 0, stdout = {} })
h.stats_mode = nil
snap.at = h.now - 150
step(0)
assert(not state.stale)
step(1)
assert(state.stale and find_key(view()._dock, "sync").p.text == "Paused" and find_key(view()._dock, "sync").p.tone == "warning")
local stale_menu = find_key(view().header, "more")
assert(menu_pick(stale_menu, "auto").disabled ~= nil and menu_pick(stale_menu, "rename_tabs").disabled ~= nil)
assert(menu_pick(stale_menu, "legend").disabled == nil)
local requests = #tern.fs.list("data/requests")
click("refresh=all")
assert(not state.pending.refresh.wait_desktop and #tern.fs.list("data/requests") == requests)
step(2)
assert(not state.pending.refresh)
step(121)
assert(notice() == "Paused · open Tern on PC to refresh" and not find_key(view().a4, "acts"))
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
	local acts = find_key(view().a4, "acts")
	if not acts then return nil end
	local m = find_key(acts, "more")
	if m then
		for _, it in m.p.items do
			if type(it) == "table" and it.id and it.id:match("^now=") then return it.id end
		end
	end
	local first = acts.kids[1]
	if first.kind == "buttons" then first = first.kids[1] end
	return first.p.actions.click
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
assert(not find_key(view()._dock, "armed"))
local held_note = find_key(view().a4, "held")
assert(held_note and held_note.kids[1].p.name == "warn" and held_note.kids[2].kids[1] == "Route unclear")
local held_acts = find_key(view().a4, "acts").kids
assert(#held_acts == 2 and held_acts[1].kind == "buttons" and held_acts[1].kids[1].label == "Resume now" and held_acts[1].kids[2].label == "Cancel" and held_acts[2].kind == "menu")
h.panes[4].route_held, h.panes[4].resume_at = nil, nil
-- The hold can always be cancelled: with its proof gone, with no alarm, and when the proof changes under the click.
h.panes[4].route_held = true
card("acp:chat:held")
local cancel = menu_pick(find_key(view().a4, "more"), "cancel=")
assert(cancel.label == "Cancel hold")
card(nil)
click(cancel.id)
assert(state.pending["4"].op == "cancel")
h.panes[4].route_held = nil
-- Also on a delegate that isn't out of quota.
local was = h.panes[4].limited
h.panes[4].route_held, h.panes[4].limited = true, false
assert(card("acp:chat:held") == "cancel=4:acp:chat:held")
h.panes[4].route_held, h.panes[4].limited = nil, was
-- A card whose turn went to another chat has no buttons, because every one would be refused.
h.panes[4].moved = true
assert(card("acp:chat:moved") == nil)
local moved_note = find_key(view().a4, "moved")
assert(moved_note and moved_note.kids[1].p.name == "corner-down-right" and moved_note.kids[2].kids[1]:match("^Moved to another chat"))
assert(not find_key(view().a4, "acts"))
h.panes[4].moved = nil
-- A click on a card that is gone, because its chat was handed off.
local late = card("acp:chat:late")
local gone = table.remove(h.panes, 4)
snap.at = h.now
state = h.host.init(cx)
local queued = #tern.fs.list("data/requests")
click(late)
click("route=4:codex")
assert(#tern.fs.list("data/requests") == queued and notice() == "That chat moved or closed · now")
table.insert(h.panes, 4, gone)
-- Empty state uses text (not detail) so Tern renders the subtitle, and stale route_pane clears on refresh.
snap.at = h.now
snap.status_rev += 1
sync()
click("route_toggle=1")
assert(state.route_pane == "1" and #h.host.view(state).layer.kids == 1)
h.panes[1].state = "working"
snap.status_rev += 1
sync()
assert(state.route_pane == nil and #h.host.view(state).layer.kids == 0)
assert(h.host.key(state, { name = "escape" }, cx) == false)
h.panes[1].state = "idle"
local saved_panes = h.panes
h.panes = { { pane = 100 } }
snap.list = {}
snap.status_rev += 1
sync()
local empty_node = view().empty
assert(empty_node and empty_node.p.title == "No active sessions" and type(empty_node.p.text) == "string" and empty_node.p.detail == nil)
h.panes = saved_panes
snap.list = h.panes
snap.status_rev += 1
sync()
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
