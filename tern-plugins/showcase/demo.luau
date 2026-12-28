-- Put in front of a page's own host.luau by make.mjs. The page's code runs unchanged, but its files,
-- saved state, panes and commands are the made-up ones here, so a picture can't show anything real.
local real, clock = tern, os
local NOW, HOUR, DAY = clock.time(), 3600, 86400
local PAGE, DATA, VIEW = "@PAGE@", "@DATA@", "@VIEW@"

local AGENTS = {
	{ pane = 9001, state = "waiting_input", tab_name = "🌦️ Weather app: pick an icon set", short_model = "opus", provider = "claude", cwd = "/work/weather" },
	{ pane = 9002, state = "idle", limited = true, tab_name = "🍲 Recipe site search", short_model = "astra", provider = "codex", cwd = "/work/recipes", reset = NOW + 72 * 60, resume_at = NOW + 72 * 60 + 90 },
	{ pane = 9003, state = "working", tab_name = "🧩 Puzzle game level editor", short_model = "neon", provider = "antigravity", cwd = "/work/puzzle" },
	{ pane = 9004, state = "working", tab_name = "Build undo and redo", short_model = "astra", provider = "codex", is_delegate = true, parent_pane = 9003, delegate_label = "Build undo and redo" },
	{ pane = 9005, state = "idle", tab_name = "Judge the save format", short_model = "opus", provider = "claude", is_delegate = true, parent_pane = 9003, delegate_label = "Judge the save format" },
	{ pane = 9006, state = "idle", tab_name = "🧹 Notes app cleanup", short_model = "sonnet", provider = "claude", cwd = "/work/notes" },
}
local STATS = {
	delegates_by_pane = {},
	codex_by_cwd = { ["\\work\\recipes"] = { context_pct = 41, context_tokens = 164000, context_window = 400000, total_tokens = 2140000 } },
	claude_by_cwd = {
		["\\work\\weather"] = { context_tokens = 88000, total_tokens = 960000, turns = 14 },
		["\\work\\notes"] = { context_tokens = 52000, total_tokens = 410000, turns = 8 },
	},
}

local function reading(five: number, week: number, five_in: number, week_in: number): any
	return { polled = NOW, reading = { at = NOW - 40, windows = {
		{ label = "5h", used = five, resets = NOW + five_in },
		{ label = "7d", used = week, resets = NOW + week_in },
	} } }
end
local QUOTA = {
	claude = reading(0.46, 0.31, 2 * HOUR + 600, 4 * DAY),
	codex = reading(1, 0.58, 72 * 60, 3 * DAY),
	antigravity = reading(0.22, 0.18, 3 * HOUR + 1500, 5 * DAY),
	stencil = reading(0.12, 0.78, 4 * HOUR, 2 * DAY),
}
local MACHINE = { ok = true, gpu_name = "Demo GPU", cpu_pct = 23.4, ram_used_gb = 18.2, ram_total_gb = 64, gpu_pct = 37, vram_used_gb = 6.4, vram_total_gb = 16, cpu_temp_c = 54, gpu_temp_c = 58 }

local APPS = {
	{ id = "tern", name = "Tern on this computer", have = "1.0.5", latest = "1.0.5", behind = false },
	{ id = "phone", name = "Tern on your phone", latest = "1.0.5", behind = true, note = "older than this computer's", link = "https://example.com/tern.apk" },
	{ id = "claude", name = "Claude Code", have = "2.1.358", latest = "2.1.358", behind = false, can_update = true },
	{ id = "codex", name = "Codex", have = "0.179.0", latest = "0.180.0", behind = true, can_update = true, note = "waits until no Codex is running" },
	{ id = "omp", name = "OMP", have = "19.8.15", behind = false, note = "Tern keeps it up to date" },
}

local STORE: { [string]: any } = {
	inbox = { agents = { at = NOW, status_rev = 1, auto = false, parked_cleanable = 3, list = AGENTS } },
	quota = QUOTA,
	history = { view = { metric = "usd", shape = "amount", range = if VIEW == "custom" then "custom" else "30d", who = "all", custom_from = "@FROM@", custom_to = "@TO@" } },
	updates = { apps = APPS, checked = NOW - 60, rounds = NOW, auto = true, said = os.date("%b %d, 09:12", NOW) .. "\nClaude Code: 2.1.357 → 2.1.358" },
	saves = {},
}
local kept = STORE[PAGE]

-- Sessions counts "4m" from when it first saw an agent, so its clock starts four minutes early.
local late = 0
if PAGE == "inbox" then
	late = 4 * 60
	real.timer(3000, function()
		late, kept.agents.status_rev = 0, 2
	end)
end
local os: any = setmetatable({ time = function(t) return if t then clock.time(t) else clock.time() - late end }, { __index = clock })

local function answer(argv: { string }): string
	local line = table.concat(argv, " ")
	if string.find(line, "sys_monitor", 1, true) then return real.json.encode(MACHINE) end
	if string.find(line, "session_stats", 1, true) then return real.json.encode(STATS) end
	if string.find(line, "centaur updates", 1, true) then return real.json.encode(APPS) end
	return '{"address":"","devices":{}}'
end

local tern: any = setmetatable({
	plugin = setmetatable({ data = DATA .. "/" .. PAGE }, { __index = real.plugin }),
	kv = {
		get = function(k)
			if k == "agents" then kept.agents.at = os.time() end
			return kept[k]
		end,
		set = function(k, v) kept[k] = v end,
	},
	getenv = function(k) return if k == "SEND_FILE_HOME" then DATA .. "/saves" else nil end,
	pane = setmetatable({ list = function()
		local out = real.pane.list()
		for _, a in AGENTS do table.insert(out, { pane = a.pane, title = a.tab_name, cwd = a.cwd }) end
		return out
	end }, { __index = real.pane }),
	fs = setmetatable({ read = function(path, most)
		return if string.find(path, "quota/kv.json", 1, true) then real.json.encode(QUOTA) else real.fs.read(path, most)
	end }, { __index = real.fs }),
	process = { run = function(argv, _opts, done)
		real.timer(20, function() done({ status = 0, stdout = answer(argv), stderr = "", timed_out = false }) end)
	end },
}, { __index = real })
