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
			interrupt = function() h.interrupted = true end,
			stop = function() h.stopped = true end,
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
				local name = if string.sub(p, 1, #dir + 1) == dir .. "/" then string.match(string.sub(p, #dir + 2), "^[^/]+") else nil
				if name and not table.find(out, name) then table.insert(out, name) end
			end
			return out
		end,
	},
	kv = { set = function(k, v) h.kv = h.kv or {}; h.kv[k] = copy(v) end },
	timer = function(_, f) h.next = f end,
	on = function(event, fn) h.handlers[event] = fn end,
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
function h.reset(now)
	h.now = now; h.files = {}; h.asked = {}; h.ran = {}; h.closed = {}; h.toasts = {}
	h.interrupted, h.stopped = false, false
	h.pending_procs = {}; h.defer_proc = false; h.panes = {}; h.route_reply = nil; h.route_result = nil
	h.agents = {}; h.messages = nil; h.on_transcript = nil
end
`;

// December 2026 in this machine's time zone, from node rather than Luau.
const times = [];
for (let day = 23; day <= 28; day++)
	for (let hour = 0; hour < 24; hour++) times.push(`["${day}-${hour}"]=${new Date(2026, 11, day, hour).getTime() / 1000}`);

const hostTest = String.raw`
h.reset(at(23, 12, 0))
local function node(kids) return { kids = kids } end
-- 44px is 2.45 of Tern's 18px lines: the smallest thing a thumb hits reliably.
h.tall = function(min) return min ~= nil and type(min.h) == "string" and tonumber((min.h:gsub("lines$", ""))) * 18 >= 44 end
tern.ui = {
	row = node, col = node, text = node,
	card = function(title, body, opts) return { title = title, kids = body, opts = opts } end,
	node = function(kind, props, kids)
		local n = { kind = kind, p = props, kids = kids }
		return setmetatable({}, {
			__index = function(_, k)
				if k == "kids" and h.drawing then error("Tern's nodes don't show their children to the plugin") end
				return n[k]
			end,
			__newindex = n,
			__iter = function() return next, n end,
		})
	end,
	button = function(label, props)
		assert(props.key and props.actions.click and (if props.variant == "default" then props.min.h == "2.1lines" else h.tall(props.min)), "a filled button is 38px tall, anything else 44px")
		assert(label ~= "" or (props.icon and props.title and props.aria and tonumber((tostring(props.min.w):gsub("ch$", ""))) >= 5.7), "icon only: 44px wide, a tooltip and a spoken name")
		return { kind = "button", p = props, label = label }
	end,
	span = function(label, tone) h.tones[label] = tone; return label end,
	badge = function(label, tone) return { kind = "badge", label = label, tone = tone } end,
}
tern.block = { define = function(_, hooks)
	h.host = hooks
	local draw = hooks.view
	hooks.view = function(...)
		h.drawing = true
		local page = draw(...)
		h.drawing = false
		return page
	end
end }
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
	cb({ status = if h.stats_mode == "exit" then 1 else 0, stdout = if h.stats_mode == "invalid" then "bad json" else h.stats_doc or {} })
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
		if item.p.key == "list" then
			for _, row in item.kids do out[row.p.key] = row end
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
	if type(extra) == "table" then for k, v in extra do ev[k] = v end end
	h.host.event(state, ev, cx)
end
-- All the words in a node, in the order they are drawn.
local function words(n)
	if type(n) == "string" then return n end
	if type(n) ~= "table" then return "" end
	local out = {}
	if n.label and n.label ~= "" then table.insert(out, n.label) end
	if type(n.kids) == "table" then
		for _, k in n.kids do
			local w = words(k)
			if w ~= "" then table.insert(out, w) end
		end
	elseif n.kids then
		table.insert(out, n.kids)
	end
	return (table.concat(out, " "):gsub("%s+", " "))
end
local function sub_of(key) return words(find_key(view()[key], "sub")) end
-- What the menu behind a row's one control offers: opens it with a click, reads it, closes it.
local function sheet_of(which)
	state.sheet = nil
	click("more=" .. which)
	local s = find_key(view()._layer, "sheet")
	click("close=1")
	return s
end
local function pick(s, prefix)
	for _, r in find_key(s, "body").kids do
		if r.p and r.p.role == "sheet-row" then
			assert(h.tall(r.p.min) and r.p.min.w == 1, "a menu line is 44px tall and tappable from edge to edge")
			local c = r.p.actions and r.p.actions.click
			if c and c:sub(1, #prefix) == prefix then return c, words(r), r end
		end
	end
	return nil
end
local function offers(which)
	local out = {}
	for _, op in { "arm=", "now=", "cancel=", "route=" } do
		if pick(sheet_of(which), op) then table.insert(out, op) end
	end
	return table.concat(out, " ")
end
local function request_of(pane) return h.files["data/requests/" .. state.pending[pane].id .. ".json"] end
local function sync()
	local timer = state.timer
	assert(timer and not timer.cancelled)
	timer.fire()
end
-- While a request runs its row says so, and neither the row's menu nor its heading offers a second one.
local function busy(key, label)
	assert(sub_of(key) == label and find_key(find_key(view()[key], "sub"), "busy").kind == "spinner", label)
	assert(offers(key:sub(2)) == "", "no action may start while one runs")
end
-- A hand-off is said once: on its row, cut to one line there and whole in the row's menu.
local function handoff(label)
	assert(sub_of("a4") == label and find_key(find_key(view().a4, "sub"), "busy").kind == "spinner", label)
	assert(find_key(sheet_of("4"), "why").kids == label and find_key(sheet_of("4"), "why").p.wrap ~= "none")
	assert(not pick(sheet_of("4"), "arm=") and not pick(sheet_of("4"), "now=") and not pick(sheet_of("4"), "route="), "no action may start during a hand-off")
	local top = view()["active-note"]
	assert(not (top and top.p.label:find("Handing off", 1, true)), "the row says it, so the top must not")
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
local seen_keys = {}
for _, r in byKey.list.kids do
	assert(not seen_keys[r.p.key], "dup key " .. tostring(r.p.key))
	seen_keys[r.p.key] = true
	assert(r.p.key ~= "a2", "a helper that is fine is told by its lead's row")
end
-- Every row is strictly uniform: open area + right-edge menu button. Waiting chats get a dedicated flush-left Reply action bar below.
for _, key in { "a1", "a3", "a4", "a5" } do
	local row = byKey[key]
	assert(row and row.kind == "row" and #row.kids == 2 and not row.p.actions, key)
	local open, more = row.kids[1], row.kids[2]
	assert(open.p.actions.click == "open=" .. key:sub(2) and h.tall(open.p.min) and open.p.grow == 1, key)
	assert(more.kind == "button" and more.p.variant == "quiet" and h.tall(more.p.min) and more.p.actions.click == "more=" .. key:sub(2) and more.p.shrink == 0, key)
	assert(not find_key(open, "more") and not find_key(open, "reply"), "buttons must not sit inside what opens the chat")
	assert(find_key(open, "title").p.wrap == "none" and find_key(open, "txt").p.wrap == "none" and find_key(open, "age").p.shrink == 0, "a long title is cut; nothing beside it leaves the row")
	assert(#find_key(open, "text").kids == 2, "two lines at most")
	assert(not words(row):find("hidden reply", 1, true) and not words(sheet_of(key:sub(2))):find("hidden reply", 1, true), "never leak hidden replies")
end
-- Long waiting titles wrap cleanly, tapping the row opens the waiting pane directly (no separate Reply button), and held routes keep Route available.
do
	local title = "Please choose the icon set for the hourly forecast strip"
	local waiting
	for _, item in state.agents do if item.pane == 5 then waiting = item end end
	local old = waiting.name
	waiting.name = title
	local v = view()
	local row = v.a5
	assert(not v["act-5"] and not find_key(row, "reply"))
	assert(find_key(row, "title").p.wrap ~= "none")
	assert(words(find_key(sheet_of("5"), "name")) == title)
	assert(find_key(row, "open").p.actions.click == "open=5" and find_key(row, "open").p.aria == "Open to reply to " .. title)
	waiting.route_held = true
	assert(sub_of("a5") == "Route unclear")
	assert(find_key(view().a5, "open").p.aria == "Open " .. title)
	assert(pick(sheet_of("5"), "route="):find("^route=5:"))
	waiting.name, waiting.route_held = old, false
end
-- The headline answers "does anything need me?"; under it only the list, no idle notice.
assert(rows[1].p.key == "header" and find_key(byKey.header, "title").kids == "1 needs you")
assert(not byKey["stale-note"] and not byKey["active-note"] and not byKey["feedback-note"])
local tools = find_key(byKey.header, "tools").kids
assert(#tools == 2 and tools[1].p.actions.click == "refresh=all" and tools[1].p.title == "Refresh" and tools[2].p.actions.click == "more=app")
-- No card boxes. Only a button that does something to a chat is filled; tools have no box but keep a thumb's height.
local function plain_look(n)
	if type(n) ~= "table" then return end
	assert(n.kind ~= "card")
	if n.kind == "button" then
		local does = string.find(n.p.actions.click, "^arm") ~= nil
		assert(n.p.variant == (if does then "default" else "quiet") and (does or h.tall(n.p.min)), n.p.key)
	end
	if type(n.kids) == "table" then for _, k in n.kids do plain_look(k) end end
end
plain_look(h.host.view(state).main)
local has_row_div, has_sec_div = false, false
for _, r in byKey.list.kids do
	if r.kind == "rule" and r.p.role == "ledger-div" then has_row_div = true end
	if r.kind == "rule" and r.p.role == "ledger-sec-div" then has_sec_div = true end
end
assert(has_row_div and has_sec_div, "rows and sections must be separated by rule dividers")
-- Chats are grouped by what they need, in this order, and only the group's heading has its shared fact and action.
local function layout()
	local out = {}
	for _, r in view().list.kids do
		if r.p.role == "ledger-head" then table.insert(out, "[" .. words(r) .. "]")
		elseif r.p.role == "ledger-row" then table.insert(out, r.p.key)
		elseif r.p.key == "fold-row" then table.insert(out, "<" .. words(r) .. ">") end
	end
	return table.concat(out, " ")
end
assert(layout() == "a5 [Quota out , return time unknown Resume when back] a4 [Working 2] a3 a1", layout())
assert(find_key(byKey["h-out1"], "arm").p.actions.click == "arm=4")
-- Rare facts and rare actions for everything sit behind the header's control.
local app = sheet_of("app")
assert(app.kind == "overlay" and app.p.modal == true and app.p.anchor.node == "main.header.tools.more" and app.p.actions.outside == "close=1")
assert(app.p["end"] == "layer.sheet.end" and find_key(app, "end").p.actions.click == "close=1")
local c, label = pick(app, "auto=")
assert(c == "auto=1" and label == "Auto-resume Continues chats when quota is back Off", label)
c, label = pick(app, "rename_tabs=")
assert(c and label == "Rename tabs")
c, label = pick(app, "clean_parked=")
assert(c and label == "Clean parked 2")
for _, page in { { "usage", "Limits" }, { "history", "History" }, { "downloads", "Downloads" }, { "updates", "Updates" } } do
	local act, name = pick(app, page[1] .. "=")
	assert(act == page[1] .. "=open" and name == page[2], page[1])
end
assert(words(find_key(app, "updated")):find("^Updated "))
do
	-- One model being out doesn't make its provider out, and the menu counts the chats that will resume.
	local kept, chat = state.quota, state.agents[1]
	local at, held = chat.resume_at, chat.route_held
	state.quota = { claude = { reading = { windows = {
		{ label = "5h", used = 0.46, resets = h.now + 3600 }, { label = "7d Opus", used = 1, resets = h.now + 3600 },
	} } } }
	local strip = words(view()._dock)
	assert(strip:find("Left 54%%") and not strip:find("out", 1, true), strip)
	chat.resume_at, chat.route_held = h.now + 600, false
	local _, set = pick(sheet_of("app"), "auto=")
	assert(set == "Auto-resume 1 chat set to resume Off", set)
	state.quota, chat.resume_at, chat.route_held = kept, at, held
end
-- What the tab marks mean, one tap further; the same click closes it, and so do the X and Escape.
assert(not view()._layer)
click(pick(app, "legend="))
local legend = find_key(view()._layer, "sheet")
assert(legend.p.head == "Tab marks")
for _, mark in { "● running", "✗ failed", "? lost", "↩ its lead moved" } do assert(words(legend):find(mark, 1, true), mark) end
click(find_key(legend, "end").p.actions.click)
assert(not view()._layer)
click("legend=toggle")
assert(view()._layer)
click("legend=toggle")
assert(not view()._layer)
-- A chat's menu hangs on its own control. An idle or waiting chat can only be routed.
assert(sheet_of("1").p.anchor.node == "main.list.a1.more")
assert(offers("1") == "route=" and offers("5") == "route=" and offers("3") == "")
assert(offers("4") == "arm= now= route=")
-- Colour is for state only, on small marks: a dot for failed, and the words that say what is wrong.
for _, key in { "a1", "a3", "a4", "a5" } do assert(find_key(byKey[key], "av").kind == "avatar" and find_key(byKey[key], "av").p.status == nil) end
assert(sub_of("a5") == "Waiting for you" and h.tones["Waiting for you"] == "strong warning")
-- Rename tabs via menu item (menu sends act without value).
h.host.event(state, { ev = "action", act = "rename_tabs" }, cx)
assert(h.toast == "Renaming agent tabs…" and h.files["data/requests/" .. h.now .. "-" .. 1 .. ".json"].op == "rename_tabs")
assert(not pick(sheet_of("app"), "rename_tabs="))
assert(notice() == "Renaming tabs…")
h.kv.agents.renaming_tabs = true
h.kv.agents.rename_status = "Renaming 3 tabs with gemini-helium…"
sync()
assert(state.renaming_tabs and state.timer.ms == 2000)
assert(notice() == "Renaming 3 tabs with gemini-helium…")
assert(words(find_key(sheet_of("app"), "rename_tabs")) == "Renaming 3 tabs with gemini-helium…" and not pick(sheet_of("app"), "rename_tabs="))
h.host.event(state, { ev = "action", act = "rename_tabs" }, cx)
assert(h.toast == "Already renaming tabs…" and #tern.fs.list("data/requests") == 1)
-- Helpers that are fine are one line on their lead, and one tappable line each in its menu.
assert(sub_of("a1") == "1 of 1 helpers running review", sub_of("a1"))
local child_click, child_words, child = pick(sheet_of("1"), "open=2")
assert(child_click == "open=2" and child_words == "review opus" and find_key(child, "ic").p.name == "activity")
-- Parked delegate card unparks into its own tab (falls back to focus if unpark fails).
local act, value = string.match(child_click, "^(%w+)=(%d+)$")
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
-- A finished helper stays with its lead, which is then done itself.
h.panes[2].state = "idle"
h.panes[2].last = "review done: 0 ✗, 12 ✓"
sync()
assert(sub_of("a1") == "1 helper review" and not view().a2)
assert(layout():find("[Done 1] a1", 1, true))
child_click, child_words, child = pick(sheet_of("1"), "open=2")
assert(child_click and find_key(child, "ic").p.name == "check")
-- A failed helper becomes a row of its own that needs the owner, with its reason, its lead and a way on.
h.panes[2].last = "✗ failed: sandbox error"
sync()
assert(sub_of("a2") == "Failed sandbox error" and h.tones["Failed"] == "strong error" and find_key(view().a2, "av").p.status == "error")
assert(find_key(view().header, "title").kids == "2 need you")
assert(find_key(sheet_of("2"), "why").kids == "✗ failed: sandbox error" and h.tones["✗ failed: sandbox error"] == "error")
assert(find_key(sheet_of("2"), "lead").kids:find("^Helper of ") and offers("2") == "route=")
local function order()
	local out = {}
	for _, r in view().list.kids do
		if r.p.role == "ledger-row" then table.insert(out, r.p.key) end
	end
	return table.concat(out, " ")
end
assert(order() == "a5 a2 a4 a3 a1", order())
-- 1-9 open what is drawn, from the top.
for i, pane in { "5", "2", "4", "3", "1" } do
	assert(h.host.key(state, { text = tostring(i) }, cx) == true)
	assert(h.ran[#h.ran][#h.ran[#h.ran]] == pane, "key " .. i)
end
assert(h.host.key(state, { text = "6" }, cx) == false)
-- Nothing else moves: without the failure it is back under its lead, and the rest keep their order.
h.panes[2].last = "review done: 0 ✗, 12 ✓"
sync()
assert(order() == "a5 a4 a3 a1", order())
assert(find_key(view().header, "title").kids == "1 needs you")
h.panes[2].last = "✗ failed: sandbox error"
sync()
-- Once another helper has done the work it is back under its lead, and only the menu still says it failed.
h.panes[2].settled = true
sync()
assert(order() == "a5 a4 a3 a1", order())
assert(find_key(view().header, "title").kids == "1 needs you" and sub_of("a1") == "1 helper review")
child_click, child_words, child = pick(sheet_of("1"), "open=2")
assert(child_click and child_words:find("failed", 1, true) and find_key(child, "ic").p.name == "x", child_words)
-- With two idle helpers (one settled failure, one finished), the main list still keeps the failure inside the menu.
table.insert(h.panes, { pane = 6, state = "idle", tab_name = "recheck", is_delegate = true, parent_pane = 1, delegate_label = "recheck", model = "gemini-helium", provider = "antigravity" })
sync()
assert(sub_of("a1") == "2 helpers done", sub_of("a1"))
child_click, child_words, child = pick(sheet_of("1"), "open=2")
assert(child_click and child_words:find("failed", 1, true) and find_key(child, "ic").p.name == "x", child_words)
table.remove(h.panes)
h.panes[2].parent_pane = 77 -- its lead is closed
sync()
assert(sub_of("a2") == "Failed, another helper finished since" and find_key(view().a2, "av").p.status == nil)
assert(find_key(view().header, "title").kids == "1 needs you")
h.panes[2].parent_pane, h.panes[2].settled = 1, nil
sync()
-- Menu actions: auto-resume toggle & clean parked.
local snap = h.kv.agents
snap.renaming_tabs = false
snap.rename_status = nil
sync()
assert(pick(sheet_of("app"), "rename_tabs=") == "rename_tabs=1")
click("auto", { checked = true })
c, label = pick(sheet_of("app"), "auto=")
assert(c == "auto=0" and label:find("On$"), "always the opposite of what it shows")
assert(notice() == "Saving auto-resume…")
assert(h.files["data/requests/" .. state.pending.auto.id .. ".json"].on == true)
snap.auto = true
sync()
assert(not notice())
assert(find_key(view()._dock, "auto").p.title == "Auto-resume is on", "the usage bar says it while it is on")
click(pick(sheet_of("app"), "auto="))
assert(h.files["data/requests/" .. state.pending.auto.id .. ".json"].on == false and not find_key(view()._dock, "auto"))
h.now += 10
sync()
assert(find_key(view()._dock, "auto"))
click("clean_parked")
assert(notice() == "Cleaning parked…" and not pick(sheet_of("app"), "clean_parked="))
snap.parked_cleanable = 0
sync()
assert(not find_key(sheet_of("app"), "clean_parked"))
-- Schedule / cancel / now lifecycle.
click(find_key(view()["h-out1"], "arm").p.actions.click)
busy("a4", "Scheduling…")
assert(not find_key(view()["h-out1"], "arm") and request_of("4").op == "arm" and request_of("4").pane == "4")
h.panes[4].resume_at = h.now + 100
sync()
assert(sub_of("a4"):find("^Resumes ") and not find_key(view()["h-out1"], "arm"))
assert(offers("4") == "now= cancel= route=")
-- A menu may also send its full id as ev.act with no value; host splits on "=".
h.host.event(state, { ev = "action", act = "cancel=4" }, cx)
busy("a4", "Cancelling…")
h.panes[4].resume_at = nil
sync()
click("more=4")
click(pick(find_key(view()._layer, "sheet"), "now="))
assert(not view()._layer, "a menu closes once its action is on its way")
busy("a4", "Sending continue…")
h.now += 1
snap.last_op = { id = state.pending["4"].id, text = "Couldn't resume yet", level = "warning", at = h.now }
sync()
assert(offers("4") == "arm= now= route=" and notice() == "Couldn't resume yet · now")
-- Chats of one provider that come back together share one heading, and its button sends for each what its own would.
do
	local kept, kept_list = h.panes, snap.list
	local at_reset = h.now + 3600
	h.panes = {
		{ pane = 100 },
		{ pane = 41, state = "idle", limited = true, provider = "codex", reset = at_reset, stop_token = "acp:one:1" },
		{ pane = 42, state = "idle", limited = true, provider = "codex", reset = at_reset + 60, stop_token = "acp:two:2" },
		{ pane = 43, state = "idle", limited = true, provider = "codex", reset = at_reset + 9000, stop_token = "acp:late:3" },
		{ pane = 44, state = "idle", limited = true, provider = "claude", reset = h.now + 60, resume_at = h.now + 150, stop_token = "acp:set:4" },
	}
	for i = 51, 56 do table.insert(h.panes, { pane = i, state = "idle", provider = "claude" }) end
	snap.list, snap.at, snap.status_rev = h.panes, h.now, 1
	sync()
	local heads = {}
	for _, r in view().list.kids do if r.p.role == "ledger-head" then table.insert(heads, words(r)) end end
	assert(#heads == 4 and heads[1]:find("^Claude out until ") and not heads[1]:find("Resume", 1, true), "soonest first; nothing left to set")
	assert(heads[2]:find("^Codex out until .+ Resume both then$") and heads[3]:find("^Codex out until .+ Resume then$"), heads[2])
	assert(sub_of("a44") == "Will resume then", "the heading has the time")
	local asked = #tern.fs.list("data/requests")
	click(find_key(view()["h-out2"], "arm").p.actions.click)
	assert(#tern.fs.list("data/requests") == asked + 2 and not state.pending["43"] and not state.pending["44"])
	for pane, token in { ["41"] = "acp:one:1", ["42"] = "acp:two:2" } do
		local r = request_of(pane)
		assert(r.op == "arm" and r.pane == pane and r.stop_token == token, pane)
	end
	assert(state.pending["41"].id ~= state.pending["42"].id)
	-- A turn that changed under the click is left out; the other still goes.
	state.pending = {}
	click("arm_all=41:acp:one:old 42:acp:two:2")
	assert(not state.pending["41"] and state.pending["42"] and #tern.fs.list("data/requests") == asked + 3)
	state.pending = {}
	-- Done folds to three and a count, and 1-9 never open what is folded away.
	local fold_btn = find_key(view()["fold-row"], "fold")
	assert(layout():find("[Done 6]", 1, true) and fold_btn and words(fold_btn) == "3 more done" and h.tall(fold_btn.p.min))
	assert(h.host.key(state, { text = "8" }, cx) == false)
	click(fold_btn.p.actions.click)
	assert(words(find_key(view()["fold-row"], "fold")) == "Show fewer" and h.host.key(state, { text = "8" }, cx) == true)
	click("done=toggle")
	h.panes, snap.list, snap.status_rev = kept, kept_list, 1.5
	sync()
end
-- A menu goes with its chat's row.
click("more=1")
local sheet = find_key(view()._layer, "sheet")
assert(sheet and sheet.kind == "overlay" and sheet.p.modal == true and pick(sheet, "route="))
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
		state.sheet = pane
		local open = find_key(view()._layer, "sheet")
		local ids = {}
		for _, item in find_key(open, "body").kids do
			local to = item.p and item.p.key:match("^to%-(.+)$")
			if to then
				ids[to] = true
				assert(item.p.actions.click == "route=" .. pane .. ":" .. to)
			end
		end
		assert(ids.claude and ids.codex and ids.agy and ids.stencil and not ids.opencode, "targets of " .. pane)
		assert(not drawn(open), "OpenCode drawn in the menu of " .. pane)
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
	state.quota, state.sheet = kept_quota, "1"
end
assert(h.host.key(state, { name = "escape" }, cx) == true)
assert(not view()._layer)
click("more=4")
assert(find_key(view()._layer, "sheet"))
click(find_key(view()._layer, "sheet").p.actions.outside)
assert(not view()._layer)
click("route=4:codex")
assert(request_of("4").op == "route" and request_of("4").pane == "4" and request_of("4").target == "codex")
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
-- With no row to carry it, the top does: a helper on one line under its lead, and a tab that just closed.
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
assert(offers("4") == "cancel=")
c, label = pick(sheet_of("4"), "cancel=")
assert(label:find("^Cancel resume"))
click(c)
assert(#tern.fs.list("data/requests") == n + 1 and offers("4") == "" and sub_of("a4"):find("^Handing off to Codex"))
state.pending["4"] = nil
h.panes[4].resume_at = nil
h.panes[4].routing_to = nil
h.panes[4].routing_status = nil
snap.last_op = { text = "Routed to Codex", level = "success", at = h.now }
sync()
assert(offers("4") == "arm= now= route=" and notice() == "Routed to Codex · now")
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
h.stats_doc = { codex_by_cwd = { ["x"] = { context_pct = 50, context_tokens = 64000, context_window = 128000 } } }
h.stats_timer.fire()
do
	local chat = state.agents[1]
	local was, cwd = chat.provider, chat.cwd
	chat.provider, chat.cwd = "codex", "x"
	local facts = words(find_key(sheet_of(tostring(chat.pane)), "facts"))
	assert(facts:find("50% context (64k of 128k)", 1, true), facts)
	chat.provider, chat.cwd, h.stats_doc = was, cwd, nil
end
h.stats_timer.fire()
before = renders - 1
snap.status_rev = 2
snap.last_op = { text = "Route to Codex failed", level = "error", body = "offline: login expired", at = h.now + 10 }
h.files["data/../quota/kv.json"] = { codex = { reading = { windows = ROOM } } }
step(10)
assert(renders == before + 2 and notice() == "Route to Codex failed: offline: login expired · now")
local bar = view()._dock.kids[1]
assert(bar.p.actions.click == "usage=open" and h.tall(bar.p.min) and bar.p.min.w == 1)
-- The strip reads like Usage Limits: the same order and icons, and what is left, with the same two levels.
do
	local kept, chats = state.quota, state.agents
	local function used(n) return { reading = { windows = { { label = "5h", used = n } } } } end
	state.agents = {}
	state.quota = { stencil = used(0.9), antigravity = used(0.22), codex = used(0.75), claude = used(0.46) }
	local strip, seen = view()._dock.kids[1], {}
	for _, cell in strip.kids do
		if string.sub(tostring(cell.p.key), 1, 2) == "q-" then
			table.insert(seen, cell.p.key .. " " .. find_key(cell, "ic").p.name .. " " .. words(cell))
		end
	end
	assert(table.concat(seen, ", ") == "q-claude provider-anthropic 54%, q-codex provider-openai 25%, q-antigravity provider-google 78%, q-stencil app-omp 10%", table.concat(seen, ", "))
	assert(find_key(find_key(strip, "go"), "ic").p.name == "gauge" and words(find_key(strip, "go")) == "Limits" and words(find_key(strip, "left")) == "Left")
	-- The level is the real figure's, not the rounded one's, and "nothing read" is only said when that is so.
	state.quota = { claude = used(0.746), codex = used(0.896) }
	h.tones = {}
	view()
	assert(h.tones["25%"] == "strong mono" and h.tones["10%"] == "strong warning mono", "levels like Usage Limits")
	state.quota = {}
	assert(words(view()._dock):find("No quota read yet", 1, true))
	state.quota = { claude = { reading = { windows = { { label = "5h", used = 1, resets = h.now + 3600 } } } } }
	state.agents = { { pane = 1, name = "Held", provider = "claude", state = "limited", since = h.now, reset = h.now + 3600, children = {} } }
	assert(words(view()._dock) == "Limits", "a heading already says it is out: " .. words(view()._dock))
	state.quota, state.agents = kept, chats
end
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
assert(state.stale and find_key(view().header, "title").kids == "Paused" and h.tones["Paused"] == "title strong warning")
local stale_menu = sheet_of("app")
assert(not pick(stale_menu, "auto=") and not pick(stale_menu, "rename_tabs=") and not pick(stale_menu, "clean_parked="))
assert(pick(stale_menu, "legend=") and pick(stale_menu, "usage="))
local requests = #tern.fs.list("data/requests")
-- A click from before it paused sends nothing.
for _, late_click in { "arm=4", "arm_all=4 5", "now=4", "cancel=4", "route=4:codex", "auto=1", "rename_tabs=1", "clean_parked=1" } do
	click(late_click)
	assert(#tern.fs.list("data/requests") == requests and next(state.pending) == nil, late_click)
end
click("refresh=all")
assert(not state.pending.refresh.wait_desktop and #tern.fs.list("data/requests") == requests)
step(2)
assert(not state.pending.refresh)
step(121)
assert(notice() == "Paused · open Tern on PC to refresh" and offers("4") == "" and not find_key(view()["h-out1"], "arm"))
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
	return (pick(sheet_of("4"), "now=")) or (pick(sheet_of("4"), "cancel="))
end
local old = card("acp:chat:old")
local current = card("acp:chat:current")
local before_click = #tern.fs.list("data/requests")
click(old)
assert(not state.pending["4"] and #tern.fs.list("data/requests") == before_click)
click(current)
local req = h.files["data/requests/" .. state.pending["4"].id .. ".json"]
assert(req.stop_token == "acp:chat:current" and req.pane == "4" and req.op == "now")
-- An alarm on hold after an unclear route says so, needs the owner, and can be cancelled or resumed by hand.
h.panes[4].route_held, h.panes[4].resume_at = true, h.now + 100
card("acp:chat:held")
assert(sub_of("a4") == "Route unclear resume on hold" and h.tones["Route unclear"] == "strong warning")
assert(not view()["h-out1"] and layout():find("^a%d a%d") and find_key(view().header, "title").kids:find("need you"))
assert(find_key(sheet_of("4"), "why").kids:find("^Route unclear: a new chat may have opened"))
assert(offers("4"):find("^now= cancel="))
h.panes[4].route_held, h.panes[4].resume_at = nil, nil
-- The hold can always be cancelled: with its proof gone, with no alarm, and when the proof changes under the click.
h.panes[4].route_held = true
card("acp:chat:held")
local cancel
cancel, label = pick(sheet_of("4"), "cancel=")
assert(label == "Cancel hold")
card(nil)
click(cancel)
assert(state.pending["4"].op == "cancel")
h.panes[4].route_held = nil
-- Also on a delegate that isn't out of quota.
local was = h.panes[4].limited
h.panes[4].route_held, h.panes[4].limited = true, false
assert(card("acp:chat:held") == "cancel=4:acp:chat:held")
h.panes[4].route_held, h.panes[4].limited = nil, was
-- A chat whose turn went to another has no actions, because every one would be refused.
h.panes[4].moved = true
assert(card("acp:chat:moved") == nil)
assert(sub_of("a4") == "Moved to another chat" and offers("4") == "" and find_key(sheet_of("4"), "why").kids:find("^Moved to another chat%. Type in its tab"))
assert(not (view()["h-out1"] and find_key(view()["h-out1"], "arm")))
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
-- Empty state uses text (not detail) so Tern renders the subtitle, and a menu whose chat is gone closes on refresh.
snap.at = h.now
snap.status_rev += 1
sync()
click("more=4")
assert(state.sheet == "4" and #h.host.view(state).layer.kids == 1)
gone = table.remove(h.panes, 4)
snap.status_rev += 1
sync()
assert(state.sheet == nil and #h.host.view(state).layer.kids == 0)
table.insert(h.panes, 4, gone)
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
-- Reopening Sessions must not turn two quiet hours into a minute of apparent work.
do
	h.panes = { { pane = 1 }, { pane = 2 }, { pane = 3 }, { pane = cx.pane } }
	local since = h.now - 7200
	local job = { pane = 1, state = "working", working_since = since, quiet_since = since }
	local helper = { pane = 3, state = "working", is_delegate = true, parent_pane = 2, quiet_since = since }
	h.kv.agents = { at = h.now, list = { job, { pane = 2, state = "idle" }, helper } }
	state = h.host.init(cx)
	assert(layout():find("[Working 2]", 1, true) and sub_of("a1") == "No new output for 2h")
	assert(sub_of("a2") == "1 quiet helper" and words(sheet_of("2")):find("Quiet for 2h"))
	assert(offers("1") == "" and words(sheet_of("1")):find("background job"))
	h.now += 60
	h.kv.agents.at = h.now
	state = h.host.init(cx)
	assert(sub_of("a1") == "No new output for 2h" and words(find_key(view().a1, "age")) == "")
	h.kv.agents.at -= 151
	sync()
	assert(state.stale and not sub_of("a1"):find("output") and not sub_of("a2"):find("quiet"))
	h.kv.agents.at, job.quiet_since = h.now, nil
	sync()
	assert(not sub_of("a1"):find("output") and words(find_key(view().a1, "age")) == "2h")
end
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
