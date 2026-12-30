-- Run with `node test.mjs`, which puts a stub `tern` and the real limits.luau + window.luau in front
-- of this file. `h` is the harness. `at(day, hour, minute)` is a December 2026 time on this machine's
-- clock, worked out by node, so the Luau date code is checked against something else.

local failures = 0
local checks = 0
local function check(name: string, ok: any)
	checks += 1
	if not ok then
		failures += 1
		print("FAIL " .. name)
	end
end

local NOON = at(23, 12, 0)

-- Real messages, copied from session logs in December 2026.
local CLAUDE_5H = "You've hit your 5-hour limit · resets 12:40pm (America/Los_Angeles)"
local CLAUDE_WEEK = "You've hit your weekly limit · resets Dec 28, 9am (America/Los_Angeles)"
local CLAUDE_WEEK_SOON = "You've hit your weekly limit · resets 9am (America/Los_Angeles)"
local CLAUDE_WEEK_AT_1240 = "You've hit your weekly limit · resets 12:40pm (America/Los_Angeles)"
local CODEX = "You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at "
local CODEX_5H = CODEX .. "6:06 PM."
local CODEX_WEEK = CODEX .. "Dec 26th, 2026 3:55 PM."

local function reading(five: number, five_at: number, week: number, week_at: number): any
	return { { label = "5h", used = five, resets = five_at }, { label = "7d", used = week, resets = week_at } }
end
local USED_5H = reading(1, at(23, 12, 40), 0.4, at(28, 9, 0))
local USED_WEEK = reading(0.3, at(23, 12, 40), 0.99, at(28, 9, 0))
local ROOM = reading(0.6, at(23, 12, 40), 0.4, at(28, 9, 0))

-- limits.luau ------------------------------------------------------------------------------------

check("time: 5h", limits.inline_reset(CLAUDE_5H, NOON) == at(23, 12, 40))
check("time: week", limits.inline_reset(CLAUDE_WEEK, NOON) == at(28, 9, 0))
check("time: codex 5h", limits.inline_reset(CODEX_5H, NOON) == at(23, 18, 6))
check("time: codex week", limits.inline_reset(CODEX_WEEK, NOON) == at(26, 15, 55))
check("time: past is tomorrow's", limits.inline_reset("resets 9am", NOON) == at(24, 9, 0))
check("time: none", limits.inline_reset("all done", NOON) == nil)

check("auto: 5h", limits.auto_reset("claude", CLAUDE_5H, USED_5H, NOON) == at(23, 12, 40))
check("auto: spaces around it are fine", limits.auto_reset("claude", CLAUDE_5H .. "\n", USED_5H, NOON) == at(23, 12, 40))
local CLAUDE_5H_ACP = CLAUDE_5H .. "\nRequest failed -32003\n" .. CLAUDE_5H .. " · 51m 27s · 08:27 PM"
local CLAUDE_5H_ACP_SHORT = CLAUDE_5H .. " Request failed -32003 " .. CLAUDE_5H .. " · 2.7s · 08:56 PM"
local CLAUDE_5H_ERR_ONLY = "Request failed -32003 " .. CLAUDE_5H .. " · 2.7s · 08:56 PM"
local CLAUDE_5H_MS = CLAUDE_5H .. " · 14ms · 09:35 AM"
check("card: Tern millisecond footer", limits.is_stop("claude", CLAUDE_5H_MS))
check("auto: Tern millisecond footer", limits.auto_reset("claude", CLAUDE_5H_MS, USED_5H, NOON) == at(23, 12, 40))
check("auto: reject prose after milliseconds", limits.auto_reset("claude", CLAUDE_5H .. " · 14ms later · 09:35 AM", USED_5H, NOON) == nil)
check("auto: Tern ACP error + footer", limits.auto_reset("claude", CLAUDE_5H_ACP, USED_5H, NOON) == at(23, 12, 40))
check("auto: Tern ACP short duration footer", limits.auto_reset("claude", CLAUDE_5H_ACP_SHORT, USED_5H, NOON) == at(23, 12, 40))
check("auto: Tern ACP error-only + footer", limits.auto_reset("claude", CLAUDE_5H_ERR_ONLY, USED_5H, NOON) == at(23, 12, 40))
check("auto: prose inside fake footer still rejected", limits.auto_reset("claude", CLAUDE_5H .. " · 2.7s · I switched models · 08:56 PM", USED_5H, NOON) == nil)
check("auto: prose before Request failed still rejected", limits.auto_reset("claude", "The banner says: " .. CLAUDE_5H .. " Request failed -32003 " .. CLAUDE_5H, USED_5H, NOON) == nil)
check("provider: --typed=claude beats handoff prompt mentioning gemini",
	provider_of("Opus 5.6", "tern acp '--typed=claude' --model opus 'Take over chat gemini-10cd212a'") == "claude")
check("provider: --typed=agy beats handoff prompt mentioning codex and claude",
	provider_of("Gemini Neon", "tern acp '--typed=agy' --model gemini-4-neon 'Take over chat codex-123 and claude-456'") == "antigravity")
check("provider: model beats prompt without --typed",
	provider_of("Opus 5.6", "claude 'Take over chat gemini-10cd212a'") == "claude")
check("short_model: model beats handoff prompt mentioning codex",
	short_model("Opus 5.6", "tern acp '--typed=claude' 'Take over chat codex-123'") == "opus")
check("auto: another provider's error", limits.auto_reset("codex", CLAUDE_5H, USED_5H, NOON) == nil)
check("auto: Gemini never", limits.auto_reset("antigravity", CLAUDE_5H, USED_5H, NOON) == nil)
check("auto: provider unknown", limits.auto_reset(nil, CLAUDE_5H, USED_5H, NOON) == nil)
for _, windows in { reading(1, at(23, 12, 28), 1, at(23, 12, 40)), reading(1, at(23, 12, 40), 1, at(23, 12, 28)) } do
	check("auto: the latest of two used-up windows", limits.auto_reset("claude", CLAUDE_WEEK_AT_1240, windows, NOON) == at(23, 12, 40))
end
check("auto: week", limits.auto_reset("claude", CLAUDE_WEEK, USED_WEEK, NOON) == at(28, 9, 0))
check("auto: week, on its last day", limits.auto_reset("claude", CLAUDE_WEEK_SOON, reading(0, at(24, 1, 0), 1, at(24, 9, 0)), NOON) == at(24, 9, 0))
check("auto: codex 5h", limits.auto_reset("codex", CODEX_5H, reading(0.99, at(23, 18, 6), 0.5, at(26, 15, 55)), NOON) == at(23, 18, 6))
check("auto: codex week", limits.auto_reset("codex", CODEX_WEEK, reading(0.2, at(23, 18, 6), 1, at(26, 15, 55)), NOON) == at(26, 15, 55))
check("auto: a used-up 5h window doesn't answer for the week", limits.auto_reset("claude", CLAUDE_WEEK, USED_5H, NOON) == nil)
check("auto: not while there is room", limits.auto_reset("claude", CLAUDE_5H, ROOM, NOON) == nil)
check("auto: not without a reading", limits.auto_reset("claude", CLAUDE_5H, nil, NOON) == nil)
check("auto: an old stop is not today's", limits.auto_reset("claude", "You've hit your 5-hour limit · resets 3:10am (America/Los_Angeles)", USED_5H, NOON) == nil)
for _, prose in {
	"Usage limit reached is the label I added. The demo resets 12:40pm.",
	"Fixed the usage limit bar. It resets 12:40pm.",
	"You've hit your 5-hour limit · resets 12:40pm (America/Los_Angeles) is what it printed, so I switched models.",
	"The banner now says: You've hit your 5-hour limit · resets 12:40pm (America/Los_Angeles)",
	"You've hit your usage limit. You can switch accounts now or try again at 12:40 PM.",
	"Which option should I use? The other tab printed:\n" .. CLAUDE_5H,
	CLAUDE_5H .. "\n\nI switched models and finished the job.",
	"",
} do
	for _, provider in { "claude", "codex" } do
		check("auto: prose is not a stop: " .. prose, limits.auto_reset(provider, prose, USED_5H, NOON) == nil)
	end
end

check("auto: the latest, also when the error names the earlier one", limits.auto_reset("claude", CLAUDE_5H, reading(1, at(23, 12, 40), 1, at(23, 12, 50)), NOON) == at(23, 12, 50))
check("auto: never before the time in the error", limits.auto_reset("claude", CLAUDE_WEEK_AT_1240, reading(1, at(23, 12, 28), 0.85, at(23, 12, 40)), NOON) == at(23, 12, 40))

check("manual: used-up window first", limits.manual_reset(nil, USED_WEEK, false, NOON) == at(28, 9, 0))
check("manual: else the soonest", limits.manual_reset(CLAUDE_WEEK, ROOM, false, NOON) == at(23, 12, 40))
check("manual: else the text", limits.manual_reset(CLAUDE_5H, nil, false, NOON) == at(23, 12, 40))
check("manual: Gemini ignores the other pool", limits.manual_reset(nil, { { label = "Claude/GPT 5h", used = 1, resets = at(23, 13, 0) } }, true, NOON) == nil)

-- window.luau ------------------------------------------------------------------------------------

local function read_usage(windows: any)
	h.files[QUOTA_FILE] = { claude = { reading = { windows = windows } } }
	quota_cache.mtime_check = 0
end

local function start(auto: boolean, windows: any)
	h.reset(NOON)
	last_quota_refresh_req, quota_cache.mtime_check, quota_cache.doc = 0, 0, nil
	schedule.auto, schedule.items, schedule.handled, schedule.routes = false, {}, {}, {}
	table.clear(routing_panes)
	table.clear(recent_resumes)
	table.clear(asked)
	read_usage(windows)
	h.request({ op = "auto", on = auto })
	h.tick()
end

-- The chat stopped on its 5-hour limit and a resume is armed for 12:41:30.
local function stopped()
	start(true, USED_5H)
	h.agent(1, "idle", CLAUDE_5H)
	h.tick()
	check("armed", schedule.items["1"] and schedule.items["1"].at == at(23, 12, 40) + 90)
end

do
	local token = "acp:chat:turn"
	local function hidden(auto, windows)
		start(auto, windows)
		h.agent(1, "idle", "\n· 5m 07s\n· 09:19 AM\n")
		h.agents[2] = table.clone(h.agents[1])
		h.agents[2].pane = 2
		h.route_reply = { ["1"] = { footer = "· 5m 07s · 09:19 AM", text = CLAUDE_5H, token = token, time = NOON } }
		h.tick()
		h.tick()
	end

	hidden(true, USED_5H)
	check("hidden: exact pane armed", schedule.items["1"] and schedule.items["1"].msg == token)
	check("hidden: no sibling in same cwd", not schedule.items["2"] and not h.kv.agents.list[2].limited)
	check("hidden: token and stop only", h.kv.agents.list[1].stop_token == token and h.kv.agents.list[1].last == CLAUDE_5H)
	h.now = at(23, 12, 42)
	h.defer_proc = true
	h.tick()
	check("hidden: display lookup cannot authorize send", #h.asked == 0 and #h.pending_procs > 0)
	h.flush_procs()
	h.tick()
	h.tick()
	check("hidden: one verified resume", #h.asked == 1 and h.asked[1] == "1:continue")

	hidden(true, USED_5H)
	h.request({ op = "cancel", pane = 1, stop_token = token })
	h.tick()
	local original = h.route_reply
	h.route_reply = {}
	h.now += 61
	h.tick()
	h.tick()
	h.route_reply = original
	h.now += 61
	h.tick()
	h.tick()
	check("hidden: transient failure cannot undo cancel", not schedule.items["1"] and schedule.handled["1"] ~= nil)

	hidden(true, USED_5H)
	h.now = at(23, 12, 42)
	h.defer_proc = true
	h.tick()
	h.now += 5
	h.flush_procs()
	h.tick()
	check("hidden: slow proof backs off", #h.asked == 0 and #h.pending_procs == 0)

	for _, change in { "missing", "changed", "working", "different footer", "delivery", "auto off", "list failed" } do
		hidden(true, USED_5H)
		h.now = at(23, 12, 42)
		h.defer_proc = true
		if change == "missing" then h.route_reply = {} end
		if change == "changed" then h.route_reply["1"].token = "acp:other:turn" end
		h.tick()
		h.flush_procs()
		if change == "working" then h.agents[1].state = "working" end
		if change == "different footer" then h.agents[1].last_message = "· 1s · 09:20 AM" end
		if change == "delivery" then h.agents[1].delivery_error = "failed" end
		if change == "auto off" then schedule.auto = false end
		h.list_fails = change == "list failed"
		h.tick()
		check("hidden: no send after " .. change, #h.asked == 0)
		h.list_fails = false
	end

	hidden(true, USED_5H)
	h.now = at(23, 14, 0)
	h.tick()
	h.tick()
	check("hidden: overdue after sleep", not schedule.items["1"] and #h.asked == 0)
	hidden(true, USED_5H)
	h.now = at(23, 12, 42)
	h.defer_proc = true
	h.tick()
	h.now += 10
	h.flush_procs()
	h.route_reply = {}
	h.tick()
	check("hidden: expired proof waits for fresh evidence", #h.asked == 0 and #h.pending_procs == 0)
	h.now += RETRY_S
	h.tick()
	h.flush_procs()
	h.tick()
	check("hidden: delayed proof cannot authorize send", #h.asked == 0 and not schedule.items["1"])
	hidden(true, ROOM)
	check("hidden: strict window required", not schedule.items["1"] and h.kv.agents.list[1].limited)
	hidden(false, USED_5H)
	h.request({ op = "now", pane = 1, stop_token = "acp:stale:turn" })
	h.tick()
	check("hidden: stale card rejected", not schedule.items["1"] and #h.asked == 0)
	h.request({ op = "now", pane = 1, stop_token = token })
	h.route_reply = {}
	h.tick()
	h.tick()
	check("hidden: manual now rechecks final event", #h.asked == 0 and not schedule.items["1"])
	hidden(false, USED_5H)
	h.request({ op = "now", pane = 1, stop_token = token, id = "resume-hidden" })
	h.tick()
	check("hidden: manual request acknowledged", done_ids["resume-hidden"] ~= nil)
	h.tick()
	check("hidden: verified manual now", #h.asked == 1)
	hidden(false, USED_5H)
	h.request({ op = "arm", pane = 1, stop_token = token })
	h.tick()
	check("hidden: manual arm binds turn", schedule.items["1"] and schedule.items["1"].msg == token)
	original = h.route_reply
	h.route_reply = {}
	h.now += 61
	h.tick()
	h.tick()
	check("hidden: transient failure preserves future manual arm", schedule.items["1"] and schedule.items["1"].msg == token)
	h.route_reply = original
	h.route_reply["1"].token = "acp:chat:next"
	h.now = at(23, 12, 42)
	h.tick()
	h.tick()
	check("hidden: manual schedule cannot follow new turn", not schedule.items["1"] and #h.asked == 0)
end

start(false, USED_5H)
h.agent(1, "idle", CLAUDE_5H)
h.run_until(at(23, 13, 0))
check("off: nothing is sent", #h.asked == 0)

stopped()
h.run_until(at(23, 12, 41))
check("on: waits for the reset", #h.asked == 0)
h.run_until(at(23, 12, 43))
check("on: sends continue", #h.asked == 1 and h.asked[1] == "1:continue")
read_usage(USED_5H)
h.run_until(at(25, 13, 0))
check("on: only once while the same error stays on screen, for days", #h.asked == 1)

stopped()
h.run_until(at(23, 12, 43))
h.agent(1, "working", "Carrying on.")
h.tick()
local LATER = "You've hit your 5-hour limit · resets 5:40pm (America/Los_Angeles)"
read_usage(reading(1, at(23, 17, 40), 0.6, at(28, 9, 0)))
h.agent(1, "idle", LATER)
h.run_until(at(23, 17, 43))
check("on: a second stop is resumed too", #h.asked == 2)

-- After the reset the usage reading no longer shows the window as used up, so a stop that is dropped
-- in those 90 seconds can't be armed again.
for name, glitch in {
	["blank"] = function() h.agent(1, "idle", nil) end,
	["missing"] = function() h.agents = {} end,
} do
	for _, moment in { 30, 89 } do
		stopped()
		h.run_until(at(23, 12, 40) + moment)
		glitch()
		h.run_until(h.now + 25)
		check("on: nothing sent while " .. name, #h.asked == 0)
		h.agent(1, "idle", CLAUDE_5H)
		h.run_until(at(23, 12, 50))
		check("on: still resumed after being " .. name .. " for a moment", #h.asked == 1)
	end
	stopped()
	glitch()
	h.run_until(at(23, 14, 0))
	check("on: given up when " .. name .. " for good", schedule.items["1"] == nil and #h.asked == 0)
end

-- Everything the owner or the chat can do between arming and sending.
local changes: { [string]: () -> () } = {
	["finished with other work"] = function() h.agent(1, "idle", "Done with your new request.") end,
	["finished, talking about limits"] = function() h.agent(1, "idle", "Fixed the usage limit bar.") end,
	["asks the owner something"] = function() h.agent(1, "waiting_input", CLAUDE_5H) end,
	["became a delegate"] = function() h.files[DELEGATE_PANES .. "1.json"] = "{}" end,
	["closed"] = function() h.agents = {} end,
	["exited"] = function() h.agent(1, "exited", CLAUDE_5H) end,
	["auto switched off"] = function() h.request({ op = "auto", on = false }) end,
	["cancelled"] = function() h.request({ op = "cancel", pane = "1" }) end,
	["cancelled while missing from the list"] = function()
		h.agents = {}
		h.tick()
		h.request({ op = "cancel", pane = "1" })
		h.tick()
		h.agent(1, "idle", CLAUDE_5H)
	end,
}
for name, change in changes do
	stopped()
	change()
	h.run_until(at(24, 13, 0))
	check("on: nothing sent after: " .. name, #h.asked == 0)
	stopped()
	h.run_until(at(23, 12, 40) + 89)
	change()
	h.run_until(at(24, 13, 0))
	check("on: nothing sent after, at the last second: " .. name, #h.asked == 0)
end

for _, op in { "ask", "interrupt", "stop" } do
	stopped()
	h.run_until(at(23, 12, 40) + 88)
	h.agents = {}
	h.tick()
	h.request({ op = op, pane = "1", text = "do other task" })
	h.run_until(at(23, 12, 43))
	h.agent(1, "idle", CLAUDE_5H)
	h.run_until(at(24, 13, 0))
	check("on: " .. op .. " counts while the chat is missing from the list", #h.asked == 0)
end

stopped()
h.run_until(at(23, 12, 40) + 89)
h.request({ op = "ask", pane = "1", text = "do other task" })
h.run_until(at(24, 13, 0))
check("on: the owner's own message on the due tick wins", #h.asked == 1 and h.asked[1] == "1:do other task")

stopped()
h.run_until(at(23, 12, 40) + 80)
h.list_fails = true
h.run_until(at(23, 12, 50))
check("on: nothing sent while Tern can't list the chats", #h.asked == 0)
h.list_fails = false
h.agent(1, "idle", "Done with your new request.")
h.run_until(at(23, 13, 0))
check("on: nothing sent when the list is back and the chat has moved on", #h.asked == 0)

for _, op in { "cancel", "now" } do
	for name, glitch in {
		["an empty message"] = function() h.agent(1, "idle", nil) end,
		["an extra line break"] = function() h.agent(1, "idle", CLAUDE_5H .. "\n") end,
		["a delivery error"] = function() h.agents[1].delivery_error = "input not ready" end,
	} do
		stopped()
		h.request({ op = op, pane = "1" })
		h.tick()
		glitch()
		h.tick()
		h.agent(1, "idle", CLAUDE_5H)
		h.run_until(at(24, 13, 0))
		check("on: " .. op .. " still counts after " .. name, #h.asked == (if op == "now" then 1 else 0))
	end
end

stopped()
h.request({ op = "cancel", pane = "1" })
h.tick()
h.reload(schedule, load_schedule)
h.run_until(at(24, 13, 0))
check("on: a cancel survives a reload", #h.asked == 0)

stopped()
h.reload(schedule, load_schedule)
h.run_until(at(23, 12, 43))
check("on: an armed resume survives a reload", #h.asked == 1)

start(true, USED_5H)
h.files[SCHEDULE_FILE] = { auto = true, items = { ["1"] = { at = NOON + 60, msg = "old" } } }
schedule.items = {}
load_schedule()
h.agent(1, "idle", "Finished.")
h.run_until(at(23, 13, 0))
check("on: entries from an older version are dropped", #h.asked == 0)

start(true, ROOM)
h.agent(1, "idle", CLAUDE_5H)
h.tick()
check("on: asks for a newer reading", h.files[QUOTA_REFRESH_FILE] ~= nil and schedule.items["1"] == nil)
read_usage(USED_5H)
h.run_until(at(23, 12, 43))
check("on: then resumes", #h.asked == 1)

start(true, ROOM)
h.agent(1, "idle", CLAUDE_5H)
local asks = 0
for _ = 1, 600 do
	h.run_until(h.now + 20)
	if h.files[QUOTA_REFRESH_FILE] then
		asks += 1
		h.files[QUOTA_REFRESH_FILE] = nil
	end
end
check("on: an old stopped tab doesn't cause endless refreshes", asks > 0 and asks <= REFRESH_TRIES)

for _, op in { { op = "arm_in", seconds = 600 }, { op = "arm" } } do
	start(false, USED_5H)
	h.agent(1, "idle", CLAUDE_5H)
	h.tick()
	h.request({ op = op.op, pane = "1", seconds = op.seconds })
	h.run_until(at(23, 12, 43))
	check("manual: " .. op.op .. " works on quota-stopped chat with auto off", #h.asked == 1)
end
-- Counterfactual: normal finished or waiting chats (even prose mentioning quota!) cannot be armed or resumed.
for _, st in { "idle", "waiting_input" } do
	for _, msg in { "Finished the task cleanly.", "Fixed the usage limit bar; nothing left to push." } do
		for _, op in { { op = "arm" }, { op = "arm_in", seconds = 600 }, { op = "now" } } do
			start(false, USED_5H)
			h.agent(1, st, msg)
			h.tick()
			check("not limited on normal prose: " .. st, h.kv.agents.list[1].limited == false)
			h.request({ op = op.op, pane = "1", seconds = op.seconds })
			h.run_until(at(23, 13, 0))
			check("manual: " .. op.op .. " refused on normal " .. st .. " chat", schedule.items["1"] == nil and #h.asked == 0)
		end
	end
end
-- Manual schedule also clears if the chat moves on from its quota stop before reset.
start(false, USED_5H)
h.agent(1, "idle", CLAUDE_5H)
h.tick()
h.request({ op = "arm", pane = "1" })
h.tick()
check("manual: armed while limited", schedule.items["1"] ~= nil)
h.agent(1, "idle", "All done after switching accounts.")
h.run_until(at(23, 13, 0))
check("manual: cleared once chat moved on", schedule.items["1"] == nil and #h.asked == 0)

start(true, USED_5H)
h.agent(1, "idle", CLAUDE_5H)
h.tick()
h.request({ op = "now", pane = "1" })
h.run_until(at(24, 13, 0))
check("manual: Resume now sends once and auto leaves it", #h.asked == 1)

-- live tab name sync -----------------------------------------------------------------------------
start(false, ROOM)
h.tabs = {
	{ id = 10, session = 1, position = 1, pane = 1, panes = 1, name = "●2 ✗1  PENTA: victory" },
	{ id = 20, session = 1, position = 2, pane = 2, panes = 2, name = "Split tab" },
}
h.panes = { { pane = 1, tab = 10 }, { pane = 2, tab = 20 } }
h.agents = {
	{ pane = 1, state = "idle", last_message = "Ready.", command = "agy", model = "gemini-4-neon", cwd = "x" },
	{ pane = 2, state = "idle", last_message = "Ready.", command = "claude", model = "opus", cwd = "x" },
}
h.tick()
check("tab_name: synced and tally stripped", h.kv.agents.list[1].tab_name == "PENTA: victory")
check("tab_name: split tab stays nil", h.kv.agents.list[2].tab_name == nil)
h.tabs[1].name = "🛠️ centaur dev"
h.tick()
check("tab_name: rename propagates immediately", h.kv.agents.list[1].tab_name == "🛠️ centaur dev")

-- pinned pages -----------------------------------------------------------------------------------

local function tab_order(blocks: { string }): string
	h.reset(NOON)
	h.tabs, h.panes, h.moves = {}, {}, 0
	for i, block in blocks do
		local split = string.sub(block, 1, 1) == "+"
		table.insert(h.tabs, { id = i * 10, session = 1, position = i, pane = i, panes = if split then 2 else 1 })
		table.insert(h.panes, { pane = i, block = if split then string.sub(block, 2) else block })
	end
	h.tick()
	h.tick()
	local ids = {}
	for _, t in h.tabs do table.insert(ids, tostring(t.id)) end
	return table.concat(ids, " ") .. " / " .. h.moves
end
h.reset(NOON + 100)
h.files["data/pages/extra.json"] = { block = "extra.page", name = "Extra" }
pages_at = 0
h.files["data/pages/broken.json"] = { block = 5 }
h.tick()
check("pin: another plugin's page joins", table.concat(PINNED, " ") == "inbox.inbox quota.usage history.usage extra.page" and NAMES[4] == "Extra")
check("start: only inside the workspace", safe_start_cwd("C:\\Work") and safe_start_cwd("c:/work/centaur"))
check("start: nowhere else", not safe_start_cwd("C:\\") and not safe_start_cwd("C:\\workshop") and not safe_start_cwd("C:\\work\\..\\x")
	and not safe_start_cwd("C:\\work\\.git") and not safe_start_cwd("C:\\work\\Personal"))
check("pin: pages go on top in order", tab_order({ "", "extra.page", "history.usage", "", "quota.usage", "inbox.inbox" }) == "60 50 30 20 10 40 / 4")
check("pin: nothing moves once in order", tab_order({ "inbox.inbox", "quota.usage", "" }) == "10 20 30 / 0")
check("pin: a missing page leaves no gap", tab_order({ "", "extra.page" }) == "20 10 / 1")
tab_order({ "inbox.inbox", "quota.usage", "history.usage", "", "+extra.page" })
h.tabs[3].name = "my graph"
h.files["data/waiting"] = "2"
h.tick()
local names = {}
for _, t in h.tabs do table.insert(names, t.name or "-") end
check("pin: names, a count, and the owner's own name kept", table.concat(names, "|") == "Sessions (2)|Usage Limits|my graph|-|-")
h.files["data/waiting"] = "0"
h.tick()
check("pin: the count goes away", h.tabs[1].name == "Sessions")
check("pin: a split tab stays put", tab_order({ "", "+quota.usage", "inbox.inbox" }) == "30 10 20 / 1")


-- Provider classification & route requests -------------------------------------------------------

check("provider: stencil model is omp pass, not antigravity",
	provider_of("stencil/google/gemini-4-neon", "omp") == "stencil")
check("provider: opencode-zen model is opencode",
	provider_of("opencode-zen/gpt-6.3-astra", "omp") == "opencode")
check("provider: bare omp command defaults to stencil",
	provider_of("neon", "omp") == "stencil")
check("limits: agy individual quota reached matches",
	limits.is_limited("✗ Individual quota reached. Please upgrade your subscription.", nil) == true)
local LONG_PROSE = string.rep("Implemented subscription failover and verified all tests. ", 25)
	.. "In Tern's status bar / Usage Limits page, the omp pass quota widget now shows the OMP symbol."
check("limits: long prose mentioning Usage Limits page is not flagged limited",
	limits.is_limited(LONG_PROSE, nil) == false)

start(false, USED_5H)
h.agent(1, "idle", CLAUDE_5H)
h.request({ op = "route", pane = "1", target = "codex" })
h.tick()
check("route: invokes tern-orch reroute with pane and target",
	#h.ran == 1 and h.ran[1][2] == "reroute" and h.ran[1][4] == "1" and h.ran[1][6] == "codex"
	and h.ran[1][7] == "--status-file" and string.match(h.ran[1][8], "op%-route%-1%-") ~= nil)

start(false, USED_5H)
do
	local cx = {
		session = { pane = function(_, id) return { title = "Pane " .. id } end },
		agents = { transcript = function(_, id, opts)
			assert(id == 42 and opts.last == 40)
			return {
				{ role = "user", text = "ok" },
				{ role = "owner", text = "  First request\nfor this pane  " },
				{ role = "user", text = "Latest change for this pane" },
				{ role = "assistant", text = string.rep("x", 150) },
				{ role = "agent", text = CLAUDE_5H },
				{ role = "user", text = "go" },
			}
		end },
		toast = function() end,
	}
	h.defer_proc = true
	h.agent(42, "idle", CLAUDE_5H)
	route_session(cx, "42", h.agents[1], "codex")
	local argv = h.ran[1]
	local path = argv[table.find(argv, "--hints-file") + 1]
	check("route: live title", table.find(argv, "--title=Pane 42") ~= nil)
	local hints = h.files[path]
	check("route: first, latest, answer without quota or added ellipsis", #hints == 3
		and hints[1] == "First request for this pane" and hints[2] == "Latest change for this pane"
		and hints[3] == string.rep("x", 120))
	h.flush_procs()
	check("route: callback removes hints", h.files[path] == nil)
	cx.session.pane = function() return { title = "--json" } end
	route_session(cx, "42", h.agents[1], "codex")
	check("route: dash title uses --title= form", table.find(h.ran[#h.ran], "--title=--json") ~= nil)
	h.flush_procs()
	local run = tern.process.run
	tern.process.run = function() error("spawn failed") end
	route_session(cx, "42", h.agents[1], "codex")
	tern.process.run = run
	check("route: failed spawn removes hints", h.files[path] == nil and not routing_panes["42"])
end

start(false, USED_5H)
h.agent(2, "working", "still building")
h.request({ op = "route", pane = "2", target = "claude" })
h.tick()
check("route: refuses working in-flight session", #h.ran == 0)


-- Rerouted delegate -> originating lead wake -----------------------------------------------------

start(false, USED_5H)
table.clear(reroutes)
h.agents = {
	{ pane = 10, state = "working", last_message = "thinking", command = "claude", model = "opus", cwd = "x" },
	{ pane = 77, state = "idle", last_message = "Individual quota reached", command = "agy", model = "helium", cwd = "x" },
}
h.route_reply = {
	ok = true,
	kind = "delegate",
	delegate_id = "agy-9862f9",
	turn = 2,
	parent_pane = 10,
	from = "agy",
	to = "claude",
	model = "claude-opus-5-6",
	summary = "agy-9862f9 turn 2 -> claude",
}
h.request({ op = "route", pane = "77", target = "claude" })
h.tick()
check("wake: watch persisted for rerouted delegate", reroutes["agy-9862f9:2"] ~= nil)

-- Result lands while lead (pane 10) is still working -> must wait, never interrupt!
h.files[DELEGATE_JOBS .. "agy-9862f9/turn-2/result.json"] = { status = "completed" }
h.tick()
check("wake: does not interrupt working lead", #h.asked == 0 and reroutes["agy-9862f9:2"] ~= nil)

-- Lead was handed off from pane 10 -> pane 20, and pane 20 is idle -> wakes pane 20 once!
h.files[DELEGATE_MOVED .. "10.json"] = { pane = 10, to = 20 }
h.agents = {
	{ pane = 20, state = "idle", last_message = "standing by", command = "codex", model = "astra", cwd = "x" },
}
h.tick()
check("wake: follows moved lead and wakes pane 20 once",
	#h.asked == 1
	and string.sub(h.asked[1], 1, 3) == "20:"
	and string.find(h.asked[1], "agy-9862f9", 1, true) ~= nil
	and string.find(h.asked[1], "claude-opus-5-6", 1, true) ~= nil
	and reroutes["agy-9862f9:2"] == nil)
h.tick()
check("wake: never pings twice", #h.asked == 1)


-- Clean parked panes button ----------------------------------------------------------------------

start(false, USED_5H)
h.panes = {
	{ pane = 10, tab = 1, parked = false }, -- open tab: never close
	{ pane = 20, parked = true },           -- parked working delegate: never close
	{ pane = 30, parked = true },           -- parked idle handoff: close
	{ pane = 40, parked = true },           -- parked dead shell (not in agents): close
}
h.agents = {
	{ pane = 10, state = "idle", last_message = "ok", command = "claude", model = "opus", cwd = "x" },
	{ pane = 20, state = "working", last_message = "building", command = "codex", model = "astra", cwd = "x" },
	{ pane = 30, state = "idle", last_message = "old chat", command = "agy", model = "neon", cwd = "x" },
}
h.tick()
check("parked_cleanable counts only non-working parked panes",
	h.kv and h.kv.agents and h.kv.agents.parked_cleanable == 2)

h.request({ op = "clean_parked" })
h.tick()
table.sort(h.closed)
check("clean_parked closes idle/dead parked panes and keeps open tab + working parked pane",
	#h.closed == 2 and h.closed[1] == 30 and h.closed[2] == 40)
check("clean outcome", h.kv.agents.last_op.text == "Closed 2 parked panes")
check("parked_cleanable drops to 0 after cleanup",
	h.kv and h.kv.agents and h.kv.agents.parked_cleanable == 0)

-- A chat that runs on OpenCode is never typed into while core/routes.toml has it off, which is the default ----------

local ROUTES_FILE = REPO_ROOT .. "/core/routes.toml"
local STAMP_FILE = REPO_ROOT .. "/tern-orchestrator/.state/opencode-on.json"
local ON = "[overflow]\noff = []\n"
-- What core/routes.toml says, and the text `cent-orc sync-rules` last parsed and found to switch OpenCode on, if any.
local function routes_file(text, seen)
	h.files[ROUTES_FILE] = text
	h.files[STAMP_FILE] = if seen then { routes = seen } else nil
end
for _, case in {
	{ "no file", nil, ON, 0 },
	{ "never synced", ON, nil, 0 },
	{ "named", "[overflow]\noff = [\"opencode\"]\n", nil, 0 },
	{ "switched off since", "[overflow]\noff = [\"opencode\"]\n", ON, 0 },
	{ "trailing garbage", "[overflow]\noff = []oops\n", ON, 0 },
	{ "not toml further down", ON .. "this is not toml", ON, 0 },
	{ "broken table further down", ON .. "[x]\nbroken = [oops", ON, 0 },
	{ "quoted duplicate key", "[overflow]\n\"off\" = [\"opencode\"]\noff = []\n", ON, 0 },
	{ "duplicate table, spaced", "[ overflow ]\noff = [\"opencode\"]\n" .. ON, ON, 0 },
	{ "only inside a string", "x = \"\"\"\n" .. ON .. "\"\"\"\n", ON, 0 },
	{ "both empty", "", "", 0 },
	{ "switched on", ON, ON, 1 },
	{ "switched on, other line ends", "[overflow]\r\noff = []\r\n", ON, 1 },
} do
	for _, model in { "opencode-zen/claude-opus-5-6", "OpenCode-Go/claude-opus-5-6:high", "OpenCode-Go/stencil/demo" } do
		start(true, USED_5H)
		routes_file(case[2], case[3])
		h.agents = { { pane = 1, state = "idle", last_message = CLAUDE_5H, command = "omp", model = model, cwd = "x" } }
		h.tick()
		h.request({ op = "now", pane = "1" })
		h.tick()
		check("opencode, " .. case[1] .. ": resume now", #h.asked == case[4])
		start(true, USED_5H)
		routes_file(ON, ON) -- the alarm was set while it was on
		h.agents = { { pane = 1, state = "idle", last_message = CLAUDE_5H, command = "omp", model = model, cwd = "x" } }
		h.tick()
		h.request({ op = "arm", pane = "1" })
		h.tick()
		check("opencode, " .. case[1] .. ": alarm set", schedule.items["1"] ~= nil)
		schedule.items["1"].at = os.time() - 1
		routes_file(case[2], case[3])
		local before = #h.asked
		h.tick()
		check("opencode, " .. case[1] .. ": scheduled", #h.asked - before == (if schedule.items["1"] then 0 else case[4]) and schedule.items["1"] == nil)
		routes_file(nil, nil)
	end
end

-- Ask and rerouted-delegate wake must both refuse OpenCode while switched off.
for _, case in {
	{ "off", "[overflow]\noff = [\"opencode\"]\n", 0 },
	{ "on", "[overflow]\noff = []\n", 1 },
} do
	start(false, USED_5H)
	routes_file(case[2], ON)
	h.agents = { { pane = 10, state = "idle", last_message = "Ready.", command = "omp", model = "OpEnCode-Go/claude-opus-5-6:high", cwd = "x" } }
	h.tick()
	h.request({ op = "ask", pane = "10", text = "continue" })
	h.tick()
	check("opencode ask (" .. case[1] .. ")", #h.asked == case[3] and (case[3] == 1 or (last_op and last_op.text == "OpenCode is switched off")))

	start(false, USED_5H)
	table.clear(reroutes)
	routes_file(case[2], ON)
	reroutes["agy-oc:1"] = { delegate_id = "agy-oc", turn = 1, parent_pane = 10, from = "agy", to = "claude", model = "claude-opus-5-6", at = h.now }
	h.files[DELEGATE_JOBS .. "agy-oc/turn-1/result.json"] = { status = "completed" }
	h.agents = { { pane = 10, state = "idle", last_message = "Ready.", command = "omp", model = "OpEnCode-Go/claude-opus-5-6:high", cwd = "x" } }
	h.tick()
	check("opencode wake (" .. case[1] .. ")", #h.asked == case[3] and (reroutes["agy-oc:1"] ~= nil) == (case[3] == 0))
	if case[3] == 0 then
		-- Once the lead moves off OpenCode, the pending wake delivers to the new lead pane.
		h.files[DELEGATE_MOVED .. "10.json"] = { pane = 10, to = 20 }
		h.agents = { { pane = 20, state = "idle", last_message = "Ready.", command = "claude", model = "opus", cwd = "x" } }
		h.now += RETRY_S
		h.tick()
		check("opencode wake delivers after move", #h.asked == 1 and string.sub(h.asked[1], 1, 3) == "20:")
	end
	routes_file(nil, nil)
end

-- The window accepts route=opencode only when off = [] and publishes opencode_off.
start(false, USED_5H)
routes_file("[overflow]\noff = [\"opencode\"]\n", ON)
h.agent(1, "idle", CLAUDE_5H)
h.tick()
check("route opencode off: snapshot flags off", h.kv.agents.opencode_off == true)
h.request({ op = "route", pane = "1", target = "opencode" })
h.tick()
check("route opencode off: refused", #h.ran == 0 and last_op and last_op.text == "OpenCode is switched off")
routes_file(ON, ON)
h.tick()
check("route opencode on: snapshot flags on", h.kv.agents.opencode_off == false)
h.request({ op = "route", pane = "1", target = "opencode" })
h.tick()
check("route opencode on: accepted", #h.ran == 1 and h.ran[1][6] == "opencode")
routes_file(nil, nil)

-- Superseded (parked / handed-off) lead chats & async route callback -----------------------------

start(true, USED_5H)
h.panes = {
	{ pane = 10, tab = 1, parked = false }, -- active open lead
	{ pane = 20, parked = true },           -- parked quota-limited old lead: must be hidden + never resumed
	{ pane = 30, parked = true },           -- parked quota-limited delegate: must stay visible for reroute
	{ pane = 40, parked = true },           -- parked working pane: must stay visible
}
h.files[DELEGATE_PANES .. "30.json"] = { delegate_id = "agy-del1", parent_pane = 50, label = "review" }
h.files[DELEGATE_MOVED .. "50.json"] = { to = 60 }
h.files[LEGACY_DELEGATE_MOVED .. "60.json"] = { to = 10 }
h.agents = {
	{ pane = 10, state = "idle", last_message = "Ready.", command = "claude", model = "opus", cwd = "x" },
	{ pane = 20, state = "idle", last_message = CLAUDE_5H, command = "claude", model = "opus", cwd = "x" },
	{ pane = 30, state = "idle", last_message = CLAUDE_5H, command = "claude", model = "opus", cwd = "x" },
	{ pane = 40, state = "working", last_message = "Running.", command = "agy", model = "neon", cwd = "x" },
}
h.tick()
local shown_ids = {}
for _, item in h.kv.agents.list do
	shown_ids[item.pane] = true
	if item.pane == 30 then
		check("delegate snapshot follows handoffs", item.is_delegate and item.parent_pane == 10)
		check("delegate snapshot identifies job", item.delegate_id == "agy-del1" and item.delegate_label == "review")
	end
end
h.files[DELEGATE_MOVED .. "10.json"] = { to = 50 }
check("handoff cycle terminates", follow_moved_pane(50) == 50)
h.files[DELEGATE_MOVED .. "10.json"] = nil
check("superseded: parked idle lead is hidden from active list", not shown_ids[20])
check("superseded: open lead stays visible", shown_ids[10] == true)
check("superseded: parked limited delegate stays visible", shown_ids[30] == true)
check("superseded: parked working pane stays visible", shown_ids[40] == true)
check("superseded: parked_cleanable still counts hidden parked lead + idle delegate",
	h.kv.agents.parked_cleanable == 2)
h.run_until(at(23, 12, 43))
check("superseded: parked limited lead is never auto-resumed", #h.asked == 0)

-- Armed lead gets handed off (.state/moved/<old>.json -> live new pane): hidden & disarmed before parking.
stopped()
h.files[DELEGATE_MOVED .. "1.json"] = { pane = 1, to = 2, at = NOON }
h.agents = {
	{ pane = 1, state = "idle", last_message = CLAUDE_5H, command = "claude", model = "opus", cwd = "x" },
	{ pane = 2, state = "working", last_message = "Taking over.", command = "codex", model = "astra", cwd = "x" },
}
h.tick()
local ids_after_move = {}
for _, item in h.kv.agents.list do ids_after_move[item.pane] = true end
check("superseded: handed-off lead hidden immediately when target is live",
	not ids_after_move[1] and ids_after_move[2] == true)
check("superseded: armed resume cleared on handoff", schedule.items["1"] == nil)
h.run_until(at(23, 12, 43))
check("superseded: handed-off lead is never resumed at reset", #h.asked == 0)

-- Counterfactual: unparked lead whose moved target is closed stays visible.
h.agents = {
	{ pane = 1, state = "idle", last_message = "Back in old tab.", command = "claude", model = "opus", cwd = "x" },
}
h.panes = { { pane = 1, tab = 1, parked = false } }
h.tick()
check("superseded: unparked lead reappears when target pane is closed",
	#h.kv.agents.list == 1 and h.kv.agents.list[1].pane == 1)

check("short_writer mirrors format_writer_label",
	short_writer("agy:gemini-helium") == "gemini-helium"
	and short_writer("codex:gpt-6.3-astra") == "gpt-6.3-astra"
	and short_writer("claude:claude-opus-5-6") == "claude-opus-5-6"
	and short_writer("glimmer:llama.cpp/muse-glimmer-30b(medium)") == "Glimmer (medium)"
	and short_writer("glimmer:llama.cpp/muse-glimmer-30b") == "Glimmer"
	and short_writer("opencode:opencode-zen/claude-opus-5-6") == "claude-opus-5-6 (OpenCode)"
	and short_writer("stencil:stencil/google/gemini-4-neon") == "gemini-4-neon (omp pass)"
	and short_writer("deterministic") == "deterministic"
	and short_writer(nil) == nil)

-- Async route_session callback completes AFTER tick(cx) destructed WindowCx: must not crash!
start(false, USED_5H)
h.defer_proc = true
h.route_reply = { ok = true, model = "claude-opus-5-6", handoff_writer = "agy:gemini-helium", summary = "routed" }
h.agent(1, "idle", CLAUDE_5H)
h.request({ op = "route", pane = "1", target = "claude" })
h.tick()
check("async route: spawned process and deferred callback", #h.ran == 1 and #h.pending_procs == 1)
local route_status_path = h.ran[1][table.find(h.ran[1], "--status-file") + 1]
check("async route: publishes target and retains message", h.kv.agents.list[1].routing_to == "claude"
	and h.kv.agents.list[1].last == CLAUDE_5H)
local route_rev0 = h.kv.agents.status_rev
h.files[route_status_path] = { text = "Handing off to Claude Code · summary by gemini-helium…" }
h.tick()
check("async route: live routing_status bumps status_rev",
	h.kv.agents.list[1].routing_status == "Handing off to Claude Code · summary by gemini-helium…"
	and h.kv.agents.status_rev > route_rev0)
-- Calling pending_procs here runs AFTER tick() dropped its cx; touching old cx throws!
h.flush_procs()
check("async route: callback removes status file and queued toast without touching expired cx",
	#h.toasts == 0 and h.files[route_status_path] == nil)
h.tick()
check("async route: next tick delivers completion toast",
	#h.toasts == 1 and h.toasts[1].level == "success"
	and h.toasts[1].title == "Routed to Claude Code (claude-opus-5-6) · summary by gemini-helium")

check("route success published", h.kv.agents.list[1].routing_to == nil
	and h.kv.agents.last_op.level == "success"
	and h.kv.agents.last_op.text == "Routed to Claude Code (claude-opus-5-6) · summary by gemini-helium")
h.route_reply = { ok = false, error = "offline" }
h.agent(1, "idle", CLAUDE_WEEK) -- the first stop has moved, so this is a later one
h.request({ op = "route", pane = "1", target = "codex", id = "try2" })
h.tick()
h.request({ op = "route", pane = "1", target = "agy" })
h.request({ op = "now", pane = "1" })
h.tick()
check("routing blocks duplicate route and resume", #h.ran == 2 and #h.asked == 0 and h.kv.agents.list[1].routing_to == "codex")
h.flush_procs()
h.tick()
check("route failure published", h.kv.agents.list[1].routing_to == nil and h.kv.agents.last_op.level == "error"
	and h.kv.agents.last_op.text == "Route to Codex failed" and h.kv.agents.last_op.id == "try2" and h.kv.agents.last_op.body == "offline")

start(false, USED_5H)
check("auto outcome", h.kv.agents.last_op.text == "Auto-resume: OFF")
h.agent(1, "idle", CLAUDE_5H)
for _, op in { "arm", "cancel", "arm_in", "now" } do
	h.request({ op = op, pane = "1", id = op })
	h.tick()
	local result = h.kv.agents.last_op
	check(op .. " outcome", result.id == op and result.at == h.now and result.level == "success" and #result.text > 0)
end
h.agent(1, "idle", "Ready")
h.request({ op = "arm", pane = "1" })
h.tick()
check("invalid arm outcome", h.kv.agents.last_op.level == "warning" and h.kv.agents.last_op.text == "Not quota-limited")

h.reset(at(24, 14, 0))
h.tabs = {
	{ id = 10, panes = 1, name = "●2  Atlas" }, { id = 20, panes = 2 },
	{ id = 30, panes = 1 }, { id = 40, panes = 1 }, { id = 50, panes = 1 },
}
h.panes = {
	{ pane = 1, tab = 10 }, { pane = 2, tab = 20 }, { pane = 3, tab = 30, block = "extra.page" },
	{ pane = 4, tab = 40, parked = true }, { pane = 5, tab = 50 }, { pane = 6, parked = true },
}
for i = 1, 5 do
	table.insert(h.agents, { pane = i, command = "claude", state = "idle" })
end
h.messages = {}
for i = 1, 12 do table.insert(h.messages, { role = "user", text = "message " .. i }) end
table.insert(h.messages, { role = "assistant", text = "You've hit your limit · resets 6pm" })
h.files[DELEGATE_PANES .. "5.json"] = { parent_pane = 6, label = "review" }
h.files[DELEGATE_MOVED .. "6.json"] = { to = 1 }
h.defer_proc = true
h.route_reply = { ok = true, writer = "local", renamed = { { pane = 1 } } }
h.request({ op = "rename_tabs" })
h.tick()
check("rename palette and pending state", h.handlers.rename_tabs.icon == "tag" and h.kv.agents.renaming_tabs)
local argv = h.ran[1]
check("rename command", argv and argv[2] == "rename-tabs" and argv[3] == "--context-file"
	and argv[5] == "--status-file" and argv[7] == "--json")
local rename_sf = argv[6]
local rename_rev0 = h.kv.agents.status_rev
h.files[rename_sf] = { text = "Renaming 1 tab with gemini-helium…" }
h.tick()
check("rename live status bumps status_rev",
	h.kv.agents.rename_status == "Renaming 1 tab with gemini-helium…"
	and h.kv.agents.status_rev > rename_rev0)
local batch = h.files[argv[4]]
check("only lead, with cards", #batch == 1 and batch[1].pane == 1 and batch[1].moved_count == 1
	and batch[1].delegates[1].label == "review")
local lines = batch[1].transcript
check("first two and last eight", h.last_count == 60 and #lines == 10 and lines[2] == "user: message 2"
	and lines[3] == "user: message 5" and lines[10] == "user: message 12")
h.request({ op = "rename_tabs" })
h.tick()
check("rename guard", #h.ran == 1 and h.toasts[1].title == "Already renaming tabs…")
h.flush_procs()
check("rename cleanup", not h.files[argv[4]] and not h.files[rename_sf] and #h.toasts == 1 and not renaming_tabs)
h.tick()
check("rename success published", h.kv.agents.last_op.text == "Renamed 1 tab with local")
check("rename toast", not h.kv.agents.renaming_tabs and h.toasts[2].title == "Renamed 1 tab with local" and h.toasts[2].body == "local")
h.route_reply = { ok = false, error = "offline" }
h.request({ op = "rename_tabs" })
h.tick()
h.flush_procs()
h.tick()
check("rename error published", h.kv.agents.last_op.level == "error" and h.kv.agents.last_op.text == "Couldn't rename tabs")
check("rename failure", h.toasts[3].level == "error" and h.toasts[3].body == "offline"
	and not h.files[h.ran[2][4]] and not h.files[h.ran[2][6]])

-- A receipt for a successful send is independent of a cancelled schedule.
do
	start(false, USED_5H)
	h.agent(1, "idle", CLAUDE_5H)
	local function send(id)
		h.request({ op = "now", pane = "1", id = id })
	end
	h.request({ op = "cancel", pane = "1" })
	h.tick()
	send("first")
	send("second")
	h.tick()
	check("cancel allows now, same tick duplicate blocked", #h.asked == 1 and h.kv.agents.last_op.text == "Already sent continue")
	send("next")
	h.tick()
	check("next tick duplicate acknowledged", #h.asked == 1 and h.kv.agents.last_op.id == "next" and h.kv.agents.last_op.level == "info")
	h.now += 28
	send("boundary")
	h.tick()
	check("30s cooldown expires", #h.asked == 2)
	h.agent(1, "idle", CLAUDE_WEEK)
	send("changed")
	h.tick()
	check("different stop permits resume", #h.asked == 3)
	h.agent(1, "working", CLAUDE_WEEK)
	h.tick()
	h.agent(1, "idle", CLAUDE_WEEK)
	send("working")
	h.tick()
	check("working resets cooldown", #h.asked == 4)

	stopped()
	h.now = schedule.items["1"].at
	h.tick()
	check("scheduled resume published", h.kv.agents.last_op.level == "success"
		and h.kv.agents.last_op.text:match("^Resumed ") and #h.asked == 1)
	send("after-schedule")
	h.tick()
	check("manual duplicate after scheduled send blocked", #h.asked == 1)
	stopped()
	h.ask_fails = true
	h.now = schedule.items["1"].at + GIVE_UP_S
	h.tick()
	h.ask_fails = false
	check("give-up published", h.kv.agents.last_op.level == "warning" and h.kv.agents.last_op.text == "Gave up resuming an agent"
		and h.kv.agents.last_op.body == "Its input never became ready.")
	send("retry")
	h.tick()
	check("failed ask does not start cooldown", #h.asked == 1)
end

do
	start(false, ROOM)
	h.agent(1, "working", "draft")
	h.tick()
	local first = h.kv.agents
	h.agent(1, "working", "more text")
	h.now += 58
	h.tick()
	check("no streaming writes before 60s", h.kv.agents == first)
	h.tick()
	check("heartbeat at 60s keeps revision", h.kv.agents ~= first and h.kv.agents.status_rev == first.status_rev
		and h.kv.agents.list[1].last == "more text")
	local rev = first.status_rev
	local function changed(label)
		h.tick()
		check(label, h.kv.agents.status_rev > rev)
		rev = h.kv.agents.status_rev
	end
	h.agent(1, "idle", "done")
	changed("state bumps revision")
	h.agent(1, "idle", CLAUDE_5H)
	changed("limited bumps revision")
	h.files[DELEGATE_PANES .. "1.json"] = { delegate_id = "test" }
	h.agent(1, "idle", "review done: 0 ✗, 12 ✓")
	changed("delegate metadata bumps revision")
	h.agent(1, "idle", "  ✗ failed")
	changed("leading failure bumps revision")
	h.agent(1, "idle", "✗ changed reason")
	h.tick()
	check("error text alone stays calm", h.kv.agents.status_rev == rev)
	h.defer_proc = true
	h.request({ op = "route", pane = "1", target = "codex" })
	changed("routing bumps revision")
	h.flush_procs()
	changed("route completion bumps revision")
	local result = h.kv.agents.last_op
	h.request({ op = "refresh", id = "manual" })
	h.tick()
	check("refresh forces write without replacing result", h.kv.agents.refresh_id == "manual"
		and h.kv.agents.at == h.now and h.kv.agents.status_rev == rev
		and h.kv.agents.last_op.text == "Routed to Codex" and h.kv.agents.last_op.at == result.at)
	record("warning", "test", nil, string.rep("x", 400))
	changed("outcome published")
	check("detail clipped", #h.kv.agents.last_op.body <= MAX_TEXT + 3)
	last_op.body = "new reason"
	changed("body alone bumps revision")
	-- CF1: routing_panes clears on vanished pane or exited state, and stale callbacks cannot clear a newer route.
	h.defer_proc = true
	h.agent(1, "idle", "done")
	h.request({ op = "route", pane = "1", target = "codex", id = "rt-vanish" })
	h.tick()
	check("routing started on pane 1", h.kv.agents.list[1].routing_to == "codex")
	h.agents = {}
	h.tick()
	check("vanished pane prunes routing_panes", routing_panes["1"] == nil)
	h.agent(1, "idle", "new session")
	h.tick()
	check("reused pane id stays clean", h.kv.agents.list[1].routing_to == nil)
	h.request({ op = "route", pane = "1", target = "claude", id = "rt-new" })
	h.tick()
	check("reused pane can route anew", h.kv.agents.list[1].routing_to == "claude")
	-- Fire only the first (stale) callback: must not wipe the newer claude route.
	table.remove(h.pending_procs, 1)()
	h.tick()
	check("stale callback preserves newer route", h.kv.agents.list[1].routing_to == "claude")
	h.agent(1, "exited", "done")
	local sf_before_exit = routing_panes["1"].status_file
	h.files[sf_before_exit] = { text = "Starting claude…" }
	h.tick()
	check("exited pane clears routing_to but keeps status_file for callback",
		h.kv.agents.list[1].routing_to == nil and routing_panes["1"] == nil and h.files[sf_before_exit] ~= nil)
	h.flush_procs()
	check("callback cleans up status_file after pane exit", h.files[sf_before_exit] == nil)
	h.tick()
	-- CF4: done_ids keeps multiple request ids from one tick.
	h.agent(1, "idle", "Ready")
	h.request({ op = "arm", pane = "1", id = "req-a" })
	h.request({ op = "auto", on = true, id = "req-b" })
	h.tick()
	check("done_ids tracks concurrent receipts", h.kv.agents.done_ids["req-a"] ~= nil and h.kv.agents.done_ids["req-b"] ~= nil)
end

-- A route that doesn't land must not cost the chat its scheduled resume --------------------------

do
	local DUE = at(23, 12, 40) + 90
	local REFUSED = "no saved chat found for pane 1" -- from before a tab could open
	-- Armed for 12:41:30, then Route is clicked. The backend answers when the test flushes it.
	local function routing(reply: any, result: any)
		stopped()
		h.defer_proc = true
		h.route_reply, h.route_result = reply, result
		h.request({ op = "route", pane = "1", target = "codex", id = "rt" })
		h.tick()
	end
	local function answer()
		h.flush_procs()
		h.tick()
	end

	-- What the owner reads last, and how often the old chat was sent "continue" well after the
	-- deadline, the wait for the backend and the last retry.
	local function told(text: string): boolean
		return string.find(h.kv.agents.last_op.text, text, 1, true) ~= nil
	end
	local function sent(name: string, n: number)
		h.run_until(at(23, 15, 0))
		check("route " .. name .. ": continue sent " .. n .. "x", #h.asked == n and (n == 0 or h.asked[1] == "1:continue"))
		check("route " .. name .. ": one move", #h.ran == 1)
	end
	local TIMEOUT = { status = -1, stdout = "", stderr = "", timed_out = true }
	local function stage(name: string)
		h.files[schedule.routes["1"].status] = { text = "x", stage = name }
	end
	local function timed_out(last_stage: string?)
		routing(nil, TIMEOUT)
		if last_stage then stage(last_stage) end
		h.run_until(h.now + 180)
		answer()
	end

	routing({ ok = false, error = REFUSED })
	check("route: the alarm is paused, not armed", schedule.items["1"] == nil and schedule.routes["1"].item.at == DUE
		and h.kv.agents.list[1].resume_at == DUE and h.kv.agents.list[1].routing_to == "codex")
	answer()
	check("route failed: the alarm is back", schedule.items["1"] and schedule.items["1"].at == DUE
		and schedule.items["1"].auto and schedule.handled["1"] == nil and schedule.routes["1"] == nil)
	check("route failed: says when it resumes", told("Route to Codex failed · still resumes 12:41 PM")
		and h.kv.agents.last_op.body == REFUSED and h.kv.agents.last_op.id == "rt")
	h.run_until(DUE - 1)
	check("route failed: not before its time", #h.asked == 0)
	sent("failed", 1)

	routing({ ok = false, error = REFUSED })
	h.run_until(DUE + 60)
	check("route: nothing sent while it runs past the deadline", #h.asked == 0)
	h.flush_procs()
	check("route failed late: says it resumes now", last_op.text == "Route to Codex failed · still resumes now")
	sent("failed late", 1)

	routing({ ok = false, error = REFUSED })
	h.run_until(DUE + 60)
	h.agent(1, "idle", "You've hit your 5-hour limit · resets 5:40pm (America/Los_Angeles)")
	h.flush_procs()
	sent("failed late on another stop", 0)

	routing({ ok = true, model = "gpt" })
	answer()
	check("route landed: retired", schedule.items["1"] == nil and schedule.routes["1"] == nil and schedule.handled["1"] ~= nil)
	sent("landed", 0)

	-- The process can't start.
	stopped()
	do
		local run = tern.process.run
		tern.process.run = function() error("spawn failed") end
		h.request({ op = "route", pane = "1", target = "codex" })
		h.tick()
		tern.process.run = run
	end
	check("route can't start: says when it resumes", told("Couldn't run tern-orch reroute · still resumes 12:41 PM"))
	h.run_until(at(23, 15, 0))
	check("route can't start: resumed once", #h.asked == 1 and #h.ran == 0)

	-- What the owner or the chat does meanwhile wins, also over a late failure.
	for name, meanwhile in {
		["cancelled"] = function() h.request({ op = "cancel", pane = "1" }) end,
		["auto switched off"] = function() h.request({ op = "auto", on = false }) end,
		["owner asked something"] = function() h.request({ op = "interrupt", pane = "1" }) end,
		["chat moved on"] = function() h.agent(1, "idle", "Done with your new request.") end,
		["chat worked, then hit the same limit"] = function()
			h.agent(1, "working", "On it.")
			h.tick()
			read_usage(ROOM)
			h.agent(1, "idle", CLAUDE_5H)
		end,
		["chat exited"] = function() h.agent(1, "exited", CLAUDE_5H) end,
	} do
		routing({ ok = false, error = REFUSED })
		meanwhile()
		h.tick()
		h.tick()
		check("route, " .. name .. ": nothing left to restore", not schedule.routes["1"] or schedule.routes["1"].item == nil)
		answer()
		check("route, " .. name .. ": promises no resume", told("Route to Codex failed") and not told("still resumes"))
		sent(name, 0)
	end

	-- Killed at the time limit: the backend may still finish.
	timed_out("summary")
	check("route timeout: says it is checking", told("Route to Codex unclear · checking until 12:40 PM")
		and h.kv.agents.list[1].routing_to == "codex" and h.kv.agents.list[1].resume_at == DUE)
	h.request({ op = "route", pane = "1", target = "agy" })
	h.request({ op = "now", pane = "1" })
	h.tick()
	check("route timeout: blocks another move and a resume", #h.asked == 0 and #h.ran == 1)
	h.files[DELEGATE_MOVED .. "1.json"] = { pane = 1, to = 2, at = h.now }
	h.tick()
	check("route timeout, landed: retired", schedule.routes["1"] == nil and schedule.handled["1"] ~= nil and told("Routed to Codex"))
	sent("timeout, landed", 0)

	-- An older move of this pane proves nothing.
	routing(nil, TIMEOUT)
	h.files[DELEGATE_MOVED .. "1.json"] = { pane = 1, to = 2, at = NOON - 500 }
	answer()
	check("route timeout: an older moved record doesn't count", schedule.routes["1"] and schedule.routes["1"].item ~= nil)

	for _, last in { "none", "summary" } do
		timed_out(if last == "none" then nil else last)
		local wait = h.now + schedule.routes["1"].left
		h.run_until(wait - 1)
		check("route timeout: waits for the backend's longest run, " .. last, #h.asked == 0 and schedule.items["1"] == nil)
		h.run_until(wait)
		check("route timeout, no move: alarm back, " .. last, schedule.items["1"] and told("Route to Codex didn't land · still resumes 12:41 PM"))
		sent("timeout, no move, " .. last, 1)
	end

	-- Longer than that after all: the restored alarm goes when the move turns up.
	timed_out("summary")
	h.run_until(h.now + schedule.routes["1"].left)
	check("route timeout: alarm back", schedule.items["1"] ~= nil)
	h.files[DELEGATE_MOVED .. "1.json"] = { pane = 1, to = 2, at = h.now }
	h.tick()
	check("route landed late: retired", schedule.items["1"] == nil and schedule.routes["1"] == nil and schedule.handled["1"] ~= nil)
	sent("landed late", 0)

	-- Asleep with the PC, the backend gets its time again.
	timed_out("summary")
	h.now += 3 * 3600
	h.tick()
	check("route timeout: sleep doesn't count", schedule.items["1"] == nil and #h.asked == 0)

	-- It got as far as opening the tab, and there is no record of it.
	timed_out("launch")
	h.run_until(h.now + schedule.routes["1"].left)
	check("route undecidable: on hold and visible", schedule.routes["1"].held and h.kv.agents.list[1].route_held
		and h.kv.agents.list[1].resume_at == DUE and h.kv.agents.list[1].routing_to == nil
		and told("Route to Codex unclear · resume 12:41 PM on hold"))
	sent("undecidable", 0)
	h.reload(schedule, load_schedule)
	h.run_until(at(23, 16, 0))
	check("route undecidable: still on hold after a restart", #h.asked == 0 and h.kv.agents.list[1].route_held)
	h.request({ op = "now", pane = "1" })
	h.tick()
	check("route undecidable: the owner decides", #h.asked == 1 and schedule.routes["1"] == nil)

	for op, asked_n in { cancel = 0, arm_in = 1 } do
		timed_out("launch")
		h.run_until(h.now + schedule.routes["1"].left)
		h.request({ op = op, pane = "1" })
		h.tick()
		check("route undecidable: " .. op .. " settles it", schedule.routes["1"] == nil)
		sent("undecidable, " .. op, asked_n)
	end

	-- A failed reply after the tab may have opened is no proof either, unless Tern refused to open it.
	for err, asked_n in {
		["tern new did not answer within 30s"] = 0,
		["cent-orc chats failed: timed out"] = 0,
		["centaur chats failed: timed out"] = 0,
		["tern new failed: no window"] = 0,
		["tern new could not be started: no tern"] = 1,
	} do
		routing({ ok = false, error = err })
		stage("launch")
		answer()
		check("route failed at launch: " .. err, (schedule.items["1"] ~= nil) == (asked_n == 1))
		sent(err, asked_n)
	end

	-- Tern or the plugin restarts: the callback is gone, the file isn't.
	for name, landed in { ["landed"] = true, ["no move"] = false } do
		routing(nil)
		stage("summary")
		h.pending_procs = {}
		table.clear(routing_panes)
		h.reload(schedule, load_schedule)
		h.tick()
		check("route, restart: still paused", #h.asked == 0 and schedule.items["1"] == nil and schedule.routes["1"].item.at == DUE)
		if landed then h.files[DELEGATE_MOVED .. "1.json"] = { pane = 1, to = 2, at = h.now } end
		h.run_until(at(23, 12, 39))
		check("route, restart: nothing sent while unclear", #h.asked == 0)
		sent("restart, " .. name, if landed then 0 else 1)
	end

	-- Missing from the list for a moment: its process still answers for it.
	routing({ ok = false, error = REFUSED })
	h.agents = {}
	h.tick()
	h.agent(1, "idle", CLAUDE_5H)
	h.tick()
	h.request({ op = "route", pane = "1", target = "agy" })
	h.tick()
	check("route, list glitch: still one move, nothing sent", #h.ran == 1 and #h.asked == 0)
	answer()
	check("route, list glitch: alarm back", schedule.items["1"] and told("still resumes 12:41 PM"))
	sent("list glitch", 1)

	-- A schedule file from before there were routes.
	stopped()
	h.files[SCHEDULE_FILE].routes = nil
	h.reload(schedule, load_schedule)
	h.run_until(at(23, 13, 0))
	check("route: an older schedule file still loads", #h.asked == 1 and next(schedule.routes) == nil)

	-- Two clicks in one tick, and one after another.
	stopped()
	h.defer_proc = true
	h.route_reply = { ok = false, error = REFUSED }
	h.request({ op = "route", pane = "1", target = "codex" })
	h.request({ op = "route", pane = "1", target = "agy" })
	h.tick()
	h.request({ op = "route", pane = "1", target = "codex" })
	h.tick()
	answer()
	sent("clicked twice", 1)

	-- "continue" just went out, and the chat doesn't show as working yet.
	stopped()
	h.run_until(DUE)
	h.request({ op = "route", pane = "1", target = "codex" })
	h.tick()
	check("route during a resume: not moved too", #h.asked == 1 and #h.ran == 0 and told("Already sent continue"))

	-- No alarm beforehand: a failure makes none, and leaves the turn as it was.
	for _, cancelled in { false, true } do
		for _, reply in { { ok = false, error = REFUSED }, TIMEOUT } do
			start(cancelled, USED_5H)
			h.agent(1, "idle", CLAUDE_5H)
			h.tick()
			if cancelled then h.request({ op = "cancel", pane = "1" }) end
			h.tick()
			h.defer_proc = true
			h.route_reply = reply
			h.route_result = if reply == TIMEOUT then TIMEOUT else nil
			h.request({ op = "route", pane = "1", target = "codex" })
			h.tick()
			answer()
			local name = (if cancelled then "after a cancel" else "with auto off") .. (if reply == TIMEOUT then ", timeout" else "")
			if reply == TIMEOUT then h.run_until(h.now + schedule.routes["1"].left) end
			check("route failed " .. name .. ": no alarm made", schedule.items["1"] == nil and not told("still resumes"))
			check("route failed " .. name .. ": turn left as it was", (schedule.handled["1"] ~= nil) == cancelled)
			sent("failed " .. name, 0)
		end
	end

	-- A manual, estimated alarm keeps its flags.
	start(false, nil)
	h.agents = { { pane = 1, state = "idle", last_message = "Individual quota reached", command = "agy", model = "helium", cwd = "x" } }
	arm("1", NOON + 1800, said_last(h.agents[1]), true, false)
	h.defer_proc = true
	h.route_reply = { ok = false, error = REFUSED }
	h.request({ op = "route", pane = "1", target = "codex" })
	h.tick()
	h.flush_procs()
	check("route failed: manual and estimated kept", schedule.items["1"].estimated and not schedule.items["1"].auto
		and schedule.items["1"].at == NOON + 1800 and last_op.text == "Route to Codex failed · still resumes ~12:30 PM")

	-- A stop only the saved chat shows: the restored alarm still needs fresh proof of the same turn.
	for _, same in { true, false } do
		start(true, USED_5H)
		h.agent(1, "idle", "\n· 5m 07s\n· 09:19 AM\n")
		local proof = { ["1"] = { footer = "· 5m 07s · 09:19 AM", text = CLAUDE_5H, token = "acp:chat:turn", time = NOON } }
		h.route_reply = proof
		h.tick()
		h.tick()
		h.defer_proc = true
		h.route_reply = { ok = false, error = REFUSED }
		h.request({ op = "route", pane = "1", target = "codex" })
		h.tick()
		h.route_reply = proof
		h.defer_proc = false
		h.run_until(DUE + 60)
		check("route, hidden stop: nothing sent meanwhile", #h.asked == 0 and schedule.routes["1"].item.msg == "acp:chat:turn")
		if not same then proof["1"].token = "acp:chat:next" end
		h.flush_procs()
		for _ = 1, 5 do h.tick() end
		check("route, hidden stop: " .. (if same then "resumed once" else "another turn is left alone"), #h.asked == (if same then 1 else 0))
	end

	-- A delegate leaves a next turn instead of a moved record.
	for _, landed in { true, false } do
		start(false, USED_5H)
		h.files[DELEGATE_PANES .. "1.json"] = { delegate_id = "d-1", parent_pane = 9, turn = 1 }
		h.agent(1, "idle", CLAUDE_5H)
		h.tick()
		h.request({ op = "arm", pane = "1" })
		h.tick()
		h.defer_proc = true
		h.route_result = TIMEOUT
		h.request({ op = "route", pane = "1", target = "codex" })
		h.tick()
		stage("launch")
		answer()
		if landed then h.files[DELEGATE_JOBS .. "d-1/turn-2/claim.json"] = {} end
		h.run_until(at(23, 14, 0))
		check("route, delegate: " .. (if landed then "landed" else "no move"), #h.asked == (if landed then 0 else 1))
	end
end

-- Review round: after a route starts, "continue" goes to the old chat only with proof that no new chat has the
-- turn, or when the owner decides. Each case is run by itself, so one that breaks doesn't hide the rest.

do
	local DUE = at(23, 12, 40) + 90
	local TIMEOUT = { status = -1, stdout = "", stderr = "", timed_out = true }
	local TOKEN = "acp:chat:turn"
	local FOOTER = "· 5m 07s · 09:19 AM"
	local PROOF = { ["1"] = { footer = FOOTER, text = CLAUDE_5H, token = TOKEN, time = NOON } }
	local NO_TAB_ERROR = "no saved chat found for pane 1"
	local function ask(op: string, more: any)
		local req = { op = op, pane = "1", id = op .. h.now, target = if op == "route" then "codex" else nil }
		for k, v in more or {} do req[k] = v end
		h.request(req)
		h.tick()
	end
	local function route(reply: any, result: any)
		h.defer_proc = true
		h.route_reply, h.route_result = reply, result
		ask("route")
	end
	local function answer()
		h.flush_procs()
		h.route_result = nil
		h.tick()
	end
	local function stage(name: string, path: string?)
		h.files[path or schedule.routes["1"].status] = { text = "x", stage = name }
	end
	local function lost(last_stage: string) -- killed at the time limit
		stopped()
		route(nil, TIMEOUT)
		stage(last_stage)
		answer()
	end
	local function told(text: string): boolean
		return last_op ~= nil and string.find(last_op.text, text, 1, true) ~= nil
	end
	local function held(): boolean
		local r = schedule.routes["1"]
		return r ~= nil and r.held == true and schedule.items["1"] == nil
	end
	local function hidden_stop(auto: boolean)
		start(auto, USED_5H)
		h.agent(1, "idle", FOOTER)
		h.route_reply = PROOF
		h.tick()
		h.tick()
		check("hidden stop seen", h.kv.agents.list[1].stop_token == TOKEN)
	end
	local function lose_proof()
		h.route_reply = {}
		h.now += 61
		h.tick()
		h.tick()
		check("proof lost", h.kv.agents.list[1].stop_token == nil)
	end
	local function restart()
		table.clear(routing_panes)
		table.clear(spent_status)
		h.pending_procs = {}
		routes_at = h.now
		h.reload(schedule, load_schedule)
	end

	local cases: { { any } } = {
		{ "1 late clicks after a move", function()
			for _, how in { "parked", "stays open" } do
				for _, op in { "now", "route", "arm", "arm_in" } do
					stopped()
					route({ ok = true })
					answer()
					if how == "parked" then
						h.files[DELEGATE_MOVED .. "1.json"] = { pane = 1, to = 2, at = h.now }
						table.insert(h.agents, { pane = 2, state = "working", last_message = "On it.", command = "codex", cwd = "x" })
						h.panes = { { pane = 1, parked = true }, { pane = 2 } }
						schedule.handled = {} -- parked is enough
						h.tick()
					end
					ask(op)
					h.run_until(at(23, 13, 0))
					check("1 " .. op .. ", " .. how .. ": nothing sent, one move", #h.asked == 0 and #h.ran == 1)
					check("1 " .. op .. ", " .. how .. ": says why", told("moved to another chat"))
				end
			end
		end },
		{ "1 a late cancel doesn't give the turn back", function()
			stopped()
			route({ ok = true })
			answer()
			check("1 the card says it moved", h.kv.agents.list[1].moved == true)
			ask("cancel")
			ask("now")
			h.run_until(at(23, 13, 0))
			check("1 cancel, then now: nothing sent", #h.asked == 0 and told("moved to another chat"))
			h.agent(1, "working", "Back here.")
			h.tick()
			check("1 a new turn is this chat's own", h.kv.agents.list[1].moved == nil)
		end },
		{ "1 a late cancel still knows whose turn it was", function()
			stopped()
			route({ ok = true })
			answer()
			ask("cancel")
			local other = table.clone(h.agents[1])
			other.cwd = "C:/other"
			h.agents = { other }
			h.tick()
			check("1 a new chat in this pane is its own", h.kv.agents.list[1].moved == nil)
		end },
		{ "2 the owner steps in while the proof is missing", function()
			hidden_stop(true)
			check("2 armed", schedule.items["1"] ~= nil)
			lose_proof()
			ask("ask", { text = "hello" })
			h.route_reply = PROOF
			h.now += 61
			for _ = 1, 3 do h.tick() end
			check("2 not armed again", schedule.items["1"] == nil and schedule.handled["1"].msg == TOKEN)
		end },
		{ "4 a second route remembers the turn of the first", function()
			hidden_stop(false)
			route(nil, TIMEOUT)
			stage("launch")
			answer()
			h.defer_proc = false
			h.route_reply = PROOF
			h.run_until(h.now + schedule.routes["1"].left)
			check("4 held first", held())
			lose_proof()
			route({ ok = true })
			check("4 same turn", schedule.routes["1"].before ~= nil and schedule.routes["1"].msg == TOKEN)
		end },
		{ "5 a stale cancel token cannot clear a route started without proof", function()
			hidden_stop(false)
			lose_proof()
			route(nil, TIMEOUT)
			stage("launch")
			answer()
			h.defer_proc = false
			h.run_until(h.now + schedule.routes["1"].left)
			check("5 held without proof", held() and schedule.routes["1"].msg == nil)
			ask("cancel", { stop_token = "acp:chat:older" })
			check("5 stale cancel refused", held() and told("Session changed"))
			ask("cancel")
			check("5 unverified cancel clears it", schedule.routes["1"] == nil)
		end },
		{ "6 an exited chat leaves no status file", function()
			lost("summary")
			local path = schedule.routes["1"].status
			h.agents[1].state = "exited"
			h.tick()
			check("6 exited: file gone", schedule.routes["1"] == nil and h.files[path] == nil)
		end },
		{ "7 route builds hints before pausing or marking routing_panes", function()
			stopped()
			local saw_clean = false
			local huge = string.rep("x", 20000)
			h.messages = {
				{ role = "user", text = "first user request with plenty of text " .. huge },
				{ role = "assistant", text = "middle assistant answer " .. huge },
				{ role = "user", text = "latest user request about pulsar boss tests " .. huge },
				{ role = "assistant", text = "latest assistant reply with details " .. huge },
				{ role = "assistant", text = CLAUDE_5H },
			}
			h.on_transcript = function(_, opts)
				saw_clean = opts.last == 40
					and routing_panes["1"] == nil
					and schedule.routes["1"] == nil
					and schedule.items["1"] ~= nil
			end
			route({ ok = true })
			check("7 hints ran before state mutation", saw_clean and routing_panes["1"] ~= nil and schedule.routes["1"] ~= nil)
			local hints_path = nil
			for p in h.files do
				if string.find(p, "route-hints-1-", 1, true) then hints_path = p end
			end
			local hints = hints_path and h.files[hints_path]
			check("7 hints extracted first/latest/answer", type(hints) == "table" and #hints == 3
				and string.find(hints[1], "^first user request") ~= nil
				and string.find(hints[2], "^latest user request") ~= nil
				and string.find(hints[3], "^latest assistant reply") ~= nil)
		end },
		{ "8 routing_panes is set only after process spawn succeeds", function()
			stopped()
			local run = tern.process.run
			local saw_unset = false
			tern.process.run = function(argv, opts, cb)
				saw_unset = routing_panes["1"] == nil and schedule.routes["1"] ~= nil
				return run(argv, opts, cb)
			end
			route({ ok = true })
			tern.process.run = run
			check("8 unset before spawn, set after async spawn", saw_unset and routing_panes["1"] ~= nil)
			answer()
			check("8 cleared on callback", routing_panes["1"] == nil)
			-- Synchronous completion does not leave routing_panes set.
			stopped()
			h.defer_proc = false
			h.route_reply = { ok = true }
			ask("route")
			check("8 sync callback never leaves routing_panes set", routing_panes["1"] == nil)
		end },
		{ "1 a later turn can be resumed", function()
			stopped()
			route({ ok = true })
			answer()
			h.agent(1, "working", "Back here.")
			h.tick()
			h.agent(1, "idle", CLAUDE_WEEK)
			h.tick()
			ask("now")
			check("1 a later turn can be resumed", #h.asked == 1)
		end },
		{ "2 launch after the wait", function()
			for _, landed in { false, true } do
				-- The reset is hours away, so the alarm is back long before it is due.
				lost("summary")
				schedule.routes["1"].item.at = at(23, 15, 0)
				local path = schedule.routes["1"].status
				h.run_until(at(23, 13, 0))
				check("2 back after the wait", schedule.items["1"] ~= nil)
				stage("launch", path)
				h.tick()
				check("2 on hold again", held() and told("unclear · resume 3:00 PM on hold"))
				if landed then h.files[DELEGATE_MOVED .. "1.json"] = { pane = 1, to = 2, at = h.now } end
				h.run_until(at(23, 16, 0))
				check("2 nothing sent", #h.asked == 0)
			end
		end },
		{ "2 not after the alarm fired", function()
			lost("summary")
			local path = schedule.routes["1"].status
			h.run_until(at(23, 13, 0))
			check("2 fired", #h.asked == 1)
			stage("launch", path)
			h.tick()
			check("2 no hold on a turn that is already sent", not held())
		end },
		{ "3 sleep, then a restart", function()
			lost("summary")
			h.now += 3 * 3600
			restart()
			h.tick()
			check("3 nothing sent after sleep and a restart", #h.asked == 0 and schedule.items["1"] == nil)
			h.run_until(h.now + 1200)
			check("3 still waiting 20 min later", #h.asked == 0)
			h.run_until(h.now + 1800)
			check("3 then resumed once", #h.asked == 1)
		end },
		{ "3 restarts keep what is left", function()
			lost("summary")
			for _ = 1, 45 do
				h.run_until(h.now + 60)
				restart()
			end
			h.tick()
			check("3 restarts don't start the wait over", #h.asked == 1)
		end },
		{ "13 repeated gaps", function()
			lost("summary")
			local gaps = 0
			while gaps < 150 and #h.asked == 0 do
				h.now += 70
				h.tick()
				gaps += 1
			end
			check("13 gaps can't hold it up for good", #h.asked == 1)
			check("13 nor cut it short", gaps >= 35)
		end },
		{ "4 landed while its proof was missing", function()
			hidden_stop(true)
			check("4 armed", schedule.items["1"] ~= nil)
			lose_proof()
			route({ ok = true })
			h.route_reply = PROOF
			h.flush_procs()
			h.defer_proc = false
			h.now += 61
			for _ = 1, 3 do h.tick() end
			check("4 not armed again", schedule.items["1"] == nil and schedule.handled["1"] ~= nil)
			h.run_until(at(23, 13, 30))
			check("4 nothing sent", #h.asked == 0)
		end },
		{ "4 landed with no alarm and no proof", function()
			hidden_stop(false)
			lose_proof()
			route({ ok = true })
			schedule.auto = true
			h.flush_procs()
			h.defer_proc = false
			h.route_reply = PROOF
			h.now += 61
			for _ = 1, 3 do h.tick() end
			check("4 no alarm: not armed", schedule.items["1"] == nil)
			ask("now", { stop_token = TOKEN })
			h.run_until(at(23, 13, 30))
			check("4 no alarm: nothing sent", #h.asked == 0)
		end },
		{ "5 errors that prove nothing", function()
			for _, err in {
				"tern new did not answer within 30s",
				"tern new tab gave an unexpected answer (x): y",
				"tern new failed: the window did not answer",
				"cent-orc chats failed: timed out",
				"centaur chats failed: timed out",
				"could not reroute claude-1: [Errno 13]",
				"chat claude-1 was just routed from pane 7 to pane 9; pass --chat claude-1 to force",
				"offline",
			} do
				stopped()
				route({ ok = false, error = err })
				stage("summary")
				answer()
				check("5 on hold: " .. err, held() and told("Route to Codex failed · resume 12:41 PM on hold"))
				h.run_until(at(23, 13, 30))
				check("5 nothing sent: " .. err, #h.asked == 0)
			end
		end },
		{ "5 errors from before the tab", function()
			for _, err in {
				NO_TAB_ERROR,
				"ambiguous: 2 Claude chats match pane 1 (a; b) — pass --chat <id> to route the right one",
				"no chat 'claude-1'; `cent-orc chats` lists them",
				"cent-orc chat failed: timed out",
				"cent-orc clean failed: timed out",
				"centaur chat failed: timed out",
				"centaur clean failed: timed out",
				"the tern command is not on PATH",
				"tern new could not be started: [WinError 5]",
				"Tern can't start a program with a space in its path: C:/a b",
			} do
				stopped()
				route({ ok = false, error = err })
				stage("launch")
				answer()
				check("5 restored: " .. err, schedule.items["1"] ~= nil and told("still resumes 12:41 PM"))
			end
		end },
		{ "6 the pause can't be saved", function()
			stopped()
			local write = tern.fs.write
			tern.fs.write = function(p, v) if p == SCHEDULE_FILE then error("disk full") end write(p, v) end
			route({ ok = true })
			tern.fs.write = write
			check("6 not started", #h.ran == 0 and routing_panes["1"] == nil and schedule.routes["1"] == nil)
			check("6 says so", told("Route not started · still resumes 12:41 PM"))
			h.run_until(at(23, 13, 0))
			check("6 resumed once", #h.asked == 1)
		end },
		{ "6 the outcome can't be saved", function()
			for _, how in { "landed, no record", "unclear launch" } do
				for _, recovers in { false, true } do
					stopped()
					route(if how == "unclear launch" then { ok = false, error = "tern new did not answer within 30s" } else { ok = true })
					local path = schedule.routes["1"].status
					stage("launch")
					local write = tern.fs.write
					local saved = h.files[SCHEDULE_FILE]
					tern.fs.write = function(p, v) if p == SCHEDULE_FILE then error("disk full") end write(p, v) end
					answer()
					check("6 " .. how .. ": evidence kept", h.files[path] ~= nil and h.files[SCHEDULE_FILE] == saved)
					tern.fs.write = write
					if recovers then
						h.tick()
						check("6 " .. how .. ": cleaned up once saved", h.files[path] == nil and h.files[SCHEDULE_FILE] ~= saved)
					end
					restart()
					h.run_until(at(23, 14, 30))
					check("6 " .. how .. (if recovers then ", saved later" else "") .. ": nothing sent", #h.asked == 0)
				end
			end
		end },
		{ "7 pane id reused", function()
			for _, when in { "running", "unclear", "failed while gone" } do
				for _, other in { { cwd = "C:/other" }, { command = "codex" }, { omp_session_file = "b.jsonl" } } do
					stopped()
					h.agents[1].omp_session_file = "a.jsonl"
					route({ ok = false, error = NO_TAB_ERROR }, if when == "unclear" then TIMEOUT else nil)
					if when == "unclear" then answer() end
					local old = h.agents[1]
					h.agents = {}
					h.tick()
					if when == "failed while gone" then answer() end
					read_usage(ROOM) -- so the replacement gets no alarm of its own
					h.agents = { table.clone(old) }
					for k, v in other do h.agents[1][k] = v end
					h.tick()
					if when == "running" then answer() end
					h.run_until(at(23, 14, 30))
					check("7 not sent to a replacement, " .. when .. ", " .. next(other), #h.asked == 0)
				end
			end
		end },
		{ "7 the same program may change folder", function()
			stopped()
			h.agents[1].pid = 77
			route({ ok = false, error = NO_TAB_ERROR })
			read_usage(ROOM) -- a dropped alarm couldn't be made again
			h.agents[1].cwd = "x/deeper"
			h.tick()
			answer()
			h.run_until(at(23, 13, 0))
			check("7 same process, other folder: resumed", #h.asked == 1)
		end },
		{ "8 a delegate's failed launch", function()
			for _, how in { "failed", "timed out", "landed", "no sign" } do
				start(false, USED_5H)
				h.files[DELEGATE_PANES .. "1.json"] = { delegate_id = "d-1", parent_pane = 9, turn = 1 }
				h.files[DELEGATE_JOBS .. "d-1/turn-1/spec.json"] = {}
				h.agent(1, "idle", CLAUDE_5H)
				h.tick()
				ask("arm")
				route({ ok = false, error = "tern new failed: no window" }, if how == "failed" then nil else TIMEOUT)
				local turn = DELEGATE_JOBS .. "d-1/turn-2/"
				h.files[turn .. "spec.json"] = {}
				stage("launch")
				if how == "failed" or how == "timed out" then
					h.files[turn .. "result.json"] = { status = "failed", error = "could not open a tab: tern new failed: no window" }
				elseif how == "landed" then
					h.files[turn .. "claim.json"] = {}
				end
				answer()
				local restored = how == "failed" or how == "timed out"
				check("8 " .. how .. ": " .. (if restored then "restored" else "not restored"), (schedule.items["1"] ~= nil) == restored)
				h.run_until(at(23, 14, 0))
				check("8 " .. how .. ": sent", #h.asked == (if restored then 1 else 0))
				if how == "no sign" then check("8 no sign: on hold", held()) end
				if how == "landed" then check("8 landed: retired", schedule.routes["1"] == nil and schedule.handled["1"] ~= nil) end
			end
		end },
		{ "8 routed again after a failed launch", function()
			start(false, USED_5H)
			h.files[DELEGATE_PANES .. "1.json"] = { delegate_id = "d-1", parent_pane = 9, turn = 1 }
			h.files[DELEGATE_JOBS .. "d-1/turn-2/result.json"] = { status = "failed", error = "could not open a tab: x" }
			h.agent(1, "idle", CLAUDE_5H)
			h.tick()
			ask("arm")
			route(nil, TIMEOUT)
			h.files[DELEGATE_JOBS .. "d-1/turn-3/claim.json"] = {}
			answer()
			check("8 the next turn is the one that counts", schedule.routes["1"] == nil and schedule.handled["1"] ~= nil)
		end },
		{ "9 routed again from a hold", function()
			for _, how in { "refused", "can't start", "not saved" } do
				lost("launch")
				h.run_until(at(23, 12, 45))
				check("9 first on hold", held())
				local run, write = tern.process.run, tern.fs.write
				if how == "can't start" then tern.process.run = function() error("spawn failed") end end
				if how == "not saved" then tern.fs.write = function(p, v) if p == SCHEDULE_FILE then error("full") end write(p, v) end end
				route({ ok = false, error = NO_TAB_ERROR })
				tern.process.run, tern.fs.write = run, write
				if how == "refused" then answer() end
				check("9 " .. how .. ": on hold again", held() and schedule.routes["1"].item ~= nil and told("on hold"))
				restart()
				h.run_until(at(23, 14, 0))
				check("9 " .. how .. ": nothing sent", #h.asked == 0)
				h.files[DELEGATE_MOVED .. "1.json"] = { pane = 1, to = 2, at = h.now }
				h.tick()
				check("9 " .. how .. ": the first can still land", schedule.routes["1"] == nil and schedule.handled["1"] ~= nil)
			end
		end },
		{ "9 cancelled while routed again", function()
			lost("launch")
			h.run_until(at(23, 12, 45))
			route({ ok = false, error = NO_TAB_ERROR })
			ask("cancel")
			answer()
			check("9 a cancel ends the hold too", schedule.routes["1"] == nil and schedule.handled["1"] ~= nil)
		end },
		{ "12 cancel without proof", function()
			for _, when in { "held", "unclear", "no alarm" } do
				hidden_stop(when ~= "no alarm")
				route(nil, TIMEOUT)
				stage("launch")
				h.defer_proc = false
				answer()
				if when ~= "unclear" then h.run_until(at(23, 12, 45)) end
				lose_proof()
				check("12 " .. when .. ": there", schedule.routes["1"] ~= nil and h.kv.agents.list[1].stop_token == nil)
				if when == "held" then
					ask("now")
					check("12 resume says why not", #h.asked == 0 and held() and told("Can't confirm the quota stop"))
				end
				ask("cancel")
				check("12 " .. when .. ": cancelled", told("cancelled") and not h.kv.agents.list[1].route_held
					and (when == "unclear" or schedule.routes["1"] == nil))
				schedule.auto = true
				h.route_reply = PROOF
				h.run_until(at(23, 14, 0))
				check("12 " .. when .. ": stays cancelled", #h.asked == 0 and schedule.items["1"] == nil)
			end
		end },
		{ "12 a stale cancel leaves the next turn alone", function()
			hidden_stop(true)
			route(nil, TIMEOUT)
			h.defer_proc = false
			answer()
			ask("cancel", { stop_token = "acp:chat:older" })
			check("12 stale cancel refused", told("Session changed") and schedule.routes["1"].item ~= nil)
		end },
	}
	for _, case in cases do
		local ok, err = pcall(case[2])
		tern.fs.write = function(p, v) h.files[p] = v end
		check(case[1] .. " ran: " .. tostring(err), ok)
	end
end

-- A failed helper is settled by a later helper of the same lead in the same repo, and by nothing else.
do
	local FAILED_FROM, FAILED_TO = 1000, 1500
	local function job(id, lead, repo, turns)
		h.files[DELEGATE_JOBS .. id .. "/job.json"] = { id = id, parent_pane = lead, repo = repo }
		for n, t in turns do
			local dir = DELEGATE_JOBS .. id .. "/turn-" .. n .. "/"
			h.files[dir .. "spec.json"] = { started_at = t[1] }
			if t[2] then h.files[dir .. "result.json"] = { status = t[2], seconds = t[3] } end
		end
	end
	local function item()
		for _, it in h.kv.agents.list do if it.pane == 1 then return it end end
		return nil
	end
	local function settled_with(put)
		h.files, h.panes, h.now = {}, nil, h.now + 100
		job("judge-" .. h.now, 9, "repo-a", { { 10, "completed", 5 }, { FAILED_FROM, "failed", FAILED_TO - FAILED_FROM } })
		h.files[DELEGATE_PANES .. "1.json"] = { delegate_id = "judge-" .. h.now, parent_pane = 9, turn = 2 }
		put("other-" .. h.now)
		h.agent(1, "idle", "✗ failed: spend limit")
		h.run_until(h.now + 300)
		return item().settled == true
	end
	check("settled: nobody else", not settled_with(function() end))
	check("settled: a later helper finished", settled_with(function(id) job(id, 9, "repo-a", { { 1600, "completed", 60 } }) end))
	check("settled: an older helper's later turn", settled_with(function(id)
		job(id, 9, "repo-a", { { 20, "completed", 5 }, { 1600, "completed", 60 }, { 1700 } })
	end))
	check("settled: across a handoff of the lead", settled_with(function(id)
		h.files[DELEGATE_MOVED .. "9.json"] = { to = 12 }
		job(id, 12, "repo-a", { { 1600, "completed", 60 } })
	end))
	check("not settled: it ran alongside", not settled_with(function(id) job(id, 9, "repo-a", { { 1100, "completed", 900 } }) end))
	check("not settled: another repo", not settled_with(function(id) job(id, 9, "repo-b", { { 1600, "completed", 60 } }) end))
	check("not settled: another lead", not settled_with(function(id) job(id, 8, "repo-a", { { 1600, "completed", 60 } }) end))
	check("not settled: still running", not settled_with(function(id) job(id, 9, "repo-a", { { 1600 } }) end))
	check("not settled: it failed too", not settled_with(function(id) job(id, 9, "repo-a", { { 1600, "failed", 60 } }) end))

	-- Large job.json (>64 KB, e.g. many untracked file fingerprints) still settles.
	do
		local read = tern.fs.read
		local big_id = nil
		tern.fs.read = function(p, limit)
			if big_id and p == DELEGATE_JOBS .. big_id .. "/job.json" and (not limit or limit < 70 * 1024) then
				error("file exceeds limit")
			end
			return read(p, limit)
		end
		local ok_big = settled_with(function(id)
			big_id = id
			job(id, 9, "repo-a", { { 1600, "completed", 60 } })
		end)
		tern.fs.read = read
		check("settled: large job.json (>64 KB)", ok_big)
	end

	-- Many records: reads and directory listings stay bounded per hook, the answer still comes, and revision moves.
	local read, list = tern.fs.read, tern.fs.list
	local most_reads, most_lists, most_ops, rev = 0, 0, 0, nil
	local rcount, lcount = 0, 0
	tern.fs.read = function(p, limit)
		if string.find(p, DELEGATE_JOBS, 1, true) then rcount += 1 end
		return read(p, limit)
	end
	tern.fs.list = function(dir)
		if string.find(dir, string.sub(DELEGATE_JOBS, 1, -2), 1, true) then lcount += 1 end
		return list(dir)
	end
	local many = settled_with(function(id)
		for i = 1, 200 do job("x" .. i .. "-" .. id, 8, "repo-a", { { 1600, "completed", 60 } }) end
	end)
	check("many records: not settled by others", not many)
	rev = h.kv.agents.status_rev
	job("late-" .. h.now, 9, "repo-a", { { 1600, "completed", 60 } })
	for _ = 1, 120 do
		rcount, lcount = 0, 0
		h.tick()
		most_reads = math.max(most_reads, rcount)
		most_lists = math.max(most_lists, lcount)
		most_ops = math.max(most_ops, rcount + lcount)
	end
	check("many records: found", item().settled == true)
	check("many records: revision moved", h.kv.agents.status_rev > rev)
	check("many records: bounded ops per hook, not " .. most_ops, most_ops <= 12)

	-- Cold scan with one 40-turn job (39 failed turns + 1 qualifying turn): stays bounded per tick and still settles.
	do
		h.files, h.panes, h.now = {}, nil, h.now + 100
		local tag = tostring(h.now)
		job("jf-" .. tag, 9, "repo-a", { { FAILED_FROM, "failed", FAILED_TO - FAILED_FROM } })
		h.files[DELEGATE_PANES .. "1.json"] = { delegate_id = "jf-" .. tag, parent_pane = 9, turn = 1 }
		local turns = { { 1600, "completed", 30 } }
		for i = 2, 40 do table.insert(turns, { 1600 + i * 10, "failed", 5 }) end
		job("manyturns-" .. tag, 9, "repo-a", turns)
		h.agent(1, "idle", "✗ failed: spend limit")
		local peak = 0
		for _ = 1, 60 do
			rcount, lcount = 0, 0
			h.tick()
			peak = math.max(peak, rcount + lcount)
		end
		check("40-turn job: settles across ticks", item().settled == true)
		check("40-turn job: bounded ops per hook, not " .. peak, peak <= 12)
	end

	-- Warm scan with 4 simultaneous failures, 160 cached jobs sharing the lead/repo, and 5 queued refreshes in one tick.
	do
		h.files, h.panes, h.now = {}, nil, h.now + 100
		local tag = tostring(h.now)
		h.agents = {}
		for f = 1, 4 do
			job("wf" .. f .. "-" .. tag, 9, "repo-a", { { FAILED_FROM, "failed", FAILED_TO - FAILED_FROM } })
			h.files[DELEGATE_PANES .. f .. ".json"] = { delegate_id = "wf" .. f .. "-" .. tag, parent_pane = 9, turn = 1 }
			table.insert(h.agents, { pane = f, state = "idle", last_message = "✗ failed: spend limit", command = "claude", model = "opus", cwd = "x" })
		end
		for i = 1, 160 do
			job("warm" .. i .. "-" .. tag, 9, "repo-a", { { 500, "completed", 10 } })
		end
		-- Queue 5 refresh requests on the very first (cold) tick and again on a warm tick.
		local function queue_refreshes(prefix)
			for r = 1, 5 do
				h.files[REQUESTS .. "/" .. prefix .. r .. ".json"] = { op = "refresh", id = prefix .. r }
			end
		end
		local peak_list, peak_ops = 0, 0
		queue_refreshes("cold-")
		for t = 1, 120 do
			if t == 85 then queue_refreshes("warm-") end
			rcount, lcount = 0, 0
			h.tick()
			peak_list = math.max(peak_list, lcount)
			peak_ops = math.max(peak_ops, rcount + lcount)
		end
		check("warm scan + 5 refreshes: bounded listings per hook, not " .. peak_list, peak_list <= 10)
		check("warm scan + 5 refreshes: bounded total ops per hook, not " .. peak_ops, peak_ops <= 10)
		-- Now add a qualifying replacement and verify all 4 simultaneous failures settle.
		job("warmfix-" .. tag, 9, "repo-a", { { 1600, "completed", 30 } })
		for _ = 1, 60 do
			rcount, lcount = 0, 0
			h.tick()
			peak_ops = math.max(peak_ops, rcount + lcount)
		end
		local settled_n = 0
		for _, it in h.kv.agents.list do
			if it.pane >= 1 and it.pane <= 4 and it.settled == true then settled_n += 1 end
		end
		check("warm scan: all 4 simultaneous failures settle, got " .. settled_n, settled_n == 4)
		check("warm scan: replacement scan bounded, not " .. peak_ops, peak_ops <= 10)
	end

	-- 4 simultaneous failures sharing an 18-hop moved chain + 5 queued refreshes: each hop read at most once per tick.
	do
		h.files, h.panes, h.now = {}, nil, h.now + 100
		local tag = tostring(h.now)
		for hop = 1, 18 do
			h.files[DELEGATE_MOVED .. (100 + hop) .. ".json"] = { to = 100 + hop + 1 }
		end
		h.agents = {}
		for f = 1, 4 do
			job("mf" .. f .. "-" .. tag, 101, "repo-a", { { FAILED_FROM, "failed", FAILED_TO - FAILED_FROM } })
			h.files[DELEGATE_PANES .. f .. ".json"] = { delegate_id = "mf" .. f .. "-" .. tag, parent_pane = 101, turn = 1 }
			table.insert(h.agents, { pane = f, state = "idle", last_message = "✗ failed: spend limit", command = "claude", model = "opus", cwd = "x" })
		end
		job("mfix-" .. tag, 119, "repo-a", { { 1600, "completed", 30 } })
		for r = 1, 5 do
			h.files[REQUESTS .. "/mv-" .. r .. ".json"] = { op = "refresh", id = "mv-" .. r }
		end
		local moved_reads, peak_moved = 0, 0
		local prev_read = tern.fs.read
		tern.fs.read = function(p, limit)
			if string.find(p, DELEGATE_MOVED, 1, true) then moved_reads += 1 end
			return prev_read(p, limit)
		end
		for _ = 1, 30 do
			moved_reads = 0
			h.tick()
			peak_moved = math.max(peak_moved, moved_reads)
		end
		tern.fs.read = prev_read
		local settled_n = 0
		for _, it in h.kv.agents.list do
			if it.pane >= 1 and it.pane <= 4 and it.settled == true then settled_n += 1 end
		end
		check("18-hop chain: all 4 settle across chain, got " .. settled_n, settled_n == 4)
		check("18-hop chain: each hop read at most once per tick, not " .. peak_moved, peak_moved <= 18)
	end
	tern.fs.read, tern.fs.list = read, list

	h.files, h.panes, h.now = {}, nil, h.now + 100
	h.agent(1, "idle", "review done")
	h.tick()
	check("a helper that did not fail is never settled", item().settled == nil)
end

do
	start(true, USED_5H)
	local function row() return h.kv.agents.list[1] end
	local output = string.rep("x", MAX_TEXT * 3)
	local reply = output .. "\nBackground"
	h.agent(1, "working", reply)
	local job = h.agents[1]
	job.pid = 42
	h.tick()
	local since, rev = h.now, h.kv.agents.status_rev
	h.now = since + QUIET_S - 2
	h.tick()
	check("working: before threshold", row().working_since == since and not row().quiet_since)
	h.tick()
	check("working: quiet boundary publishes once", row().quiet_since == since and h.kv.agents.status_rev == rev + 1)
	local quiet = h.kv.agents
	h.handlers.agent_finished({}, make_cx())
	check("working: finished notification alone changes nothing", h.kv.agents == quiet)
	h.now = since + 7200
	job.last_message = reply .. " · 2h · 02:00 PM"
	h.tick()
	job.last_message = reply .. " · 1m · 02:01 PM"
	h.request({ op = "refresh", id = "age-reset" })
	h.tick()
	check("working: timer reset and forced refresh do not count as output",
		h.kv.agents.refresh_id == "age-reset" and row().quiet_since == since and row().working_since == since
		and h.kv.agents.status_rev == quiet.status_rev)
	for _, text in { "", "Background", "· 1m · 02:01 PM", output, output .. " · 1m · 02:01 PM\nBackground", reply } do
		job.last_message = text
		h.tick()
		check("working: missing output or footer stays quiet", row().quiet_since == since and h.kv.agents.status_rev == quiet.status_rev)
	end
	job.last_message = output .. " more"
	h.tick()
	check("working: change past preview clears quiet without resetting working age",
		not row().quiet_since and row().working_since == since and h.kv.agents.status_rev == quiet.status_rev + 1)
	local stream = h.kv.agents
	job.last_message ..= " streaming"
	h.tick()
	check("working: no per-token writes", h.kv.agents == stream)

	-- A real silent job can outlast the warning, even with an old quota message.
	h.panes = { { pane = 1, parked = true } }
	job.last_message = CLAUDE_5H
	h.tick()
	h.now += 7200
	h.tick()
	check("working: silent parked job remains busy", row().state == "working" and row().quiet_since
		and not row().limited and not schedule.items["1"] and h.kv.agents.parked_cleanable == 0)
	for _, op in { "route", "arm", "now", "clean_parked" } do
		h.request({ op = op, pane = "1", target = "codex" })
		h.tick()
	end
	check("working: no route, resume, close or interruption", #h.ran == 0 and #h.asked == 0 and #h.closed == 0
		and not h.interrupted and not h.stopped and not schedule.items["1"])
	h.panes = {}
	job.pid = 43
	h.tick()
	check("working: reused pane starts fresh", row().working_since == h.now and not row().quiet_since)
	for _, text in { "Finished", "Cancelled", CLAUDE_5H } do
		job.state, job.last_message = "working", text
		h.tick()
		h.now += QUIET_S
		h.tick()
		check("working: text alone never ends work", row().state == "working" and row().quiet_since and not row().limited)
		job.state = "idle"
		h.handlers.agent_finished({}, make_cx())
		check("idle: completion, cancellation or limit clears observation", row().state == "idle"
			and not row().working_since and not row().quiet_since and row().limited == (text == CLAUDE_5H))
	end
end

if failures > 0 then
	error("tests failed")
end
print(checks .. " window checks passed")
