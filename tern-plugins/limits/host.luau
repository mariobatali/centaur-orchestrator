--!strict
-- AI Quota: one widget each for omp pass (Stencil), Claude, Codex and Antigravity.
--
-- Subscription safety: numbers come only from the vendors' own CLIs or from
-- logs they already wrote. Quota polls don't read credentials or call vendor APIs.
--   omp pass     omp usage --provider stencil --json
--   Claude       claude -p "/usage"   (answered locally: 0 turns, 0 tokens)
--   Codex        ~/.codex rollout logs, via codex_limits.mjs
--   Antigravity  agy usage --json
--   OpenCode     omp's own cost log, via opencode_spend.mjs; only with a budget file
--
-- This is the host half, so one poller serves every window.

type Window = { label: string, used: number, resets: number?, resets_text: string?, pill: string?, note: string? }
type Reading = { at: number, windows: { Window } }
type Provider = {
	id: string,
	name: string,
	icon: string,
	argv: { string },
	source: string,
	parse: (stdout: string) -> (Reading?, string?),
	reading: Reading?,
	err: string?,
	busy: boolean,
	halted: boolean,
	tried: number, -- when it was last asked, whether or not it answered
}

local POLL_S = 5 * 60
local TIMEOUT_MS = 60 * 1000
local WARN, BAD = 0.75, 0.9

-- Time -----------------------------------------------------------------------

local MONTHS = { Jan = 1, Feb = 2, Mar = 3, Apr = 4, May = 5, Jun = 6, Jul = 7, Aug = 8, Sep = 9, Oct = 10, Nov = 11, Dec = 12 }

-- "2026-12-12T23:22:58Z" -> epoch. Tern's os.time reads a table as local time.
local function from_iso(s: string?): number?
	local y, mo, d, h, mi, sec = string.match(s or "", "^(%d+)-(%d+)-(%d+)T(%d+):(%d+):(%d+)")
	if not y then
		return nil
	end
	local as_local = os.time({ year = tonumber(y), month = tonumber(mo), day = tonumber(d), hour = tonumber(h), min = tonumber(mi), sec = tonumber(sec), isdst = false } :: any)
	local utc = os.date("!*t", as_local) :: any
	utc.isdst = false
	return as_local + (as_local - os.time(utc))
end

-- "Dec 12, 2:20pm" -> epoch. Claude prints this machine's zone and no year.
local function from_claude(s: string): number?
	local mon, day, h, rest, half = string.match(s, "^(%a%a%a) (%d+),? a?t? ?(%d+)(:?%d*)([ap]m)")
	if not mon or not MONTHS[mon] then
		return nil
	end
	local now = os.time()
	local hour = (tonumber(h) :: number) % 12 + (if half == "pm" then 12 else 0)
	local t = os.date("*t", now) :: any
	local at = { year = t.year, month = MONTHS[mon], day = tonumber(day), hour = hour, min = tonumber(string.sub(rest, 2)) or 0, sec = 0 } :: any
	local epoch = os.time(at)
	if epoch < now - 180 * 86400 then -- "Jan 2" read in December
		at.year += 1
		epoch = os.time(at)
	end
	return epoch
end

local function span(seconds: number): string
	local m = math.max(0, seconds) // 60
	if m < 1 then
		return "<1m"
	elseif m < 60 then
		return `{m}m`
	elseif m < 1440 then
		return `{m // 60}h {m % 60}m`
	end
	return `{m // 1440}d {m % 1440 // 60}h`
end

-- "4:32 PM", with the weekday when it isn't within a day.
local function clock(epoch: number): string
	local far = epoch - os.time() > 86400
	local s = os.date(if far then "%a %I:%M %p" else "%I:%M %p", epoch) :: string
	return (string.gsub(string.gsub(s, "^0", ""), " 0", " "))
end

-- Parsers --------------------------------------------------------------------

local function first_line(s: string): string
	return string.sub(string.match(s, "[^\r\n]+") or "no output", 1, 160)
end

local claude: Provider

local function parse_claude(stdout: string): (Reading?, string?)
	local doc = tern.json.decode(stdout)
	if doc.local_command ~= "usage" then
		-- A Claude that stopped answering /usage itself would spend quota on
		-- every poll. Stop until the user presses Refresh.
		claude.halted = true
		return nil, "/usage wasn't answered locally; polling stopped"
	end
	local windows: { Window } = {}
	for line in string.gmatch(doc.result or "", "[^\r\n]+") do
		local what, pct, tail = string.match(line, "^Current (.-): ([%d%.]+)%% used(.*)$")
		if what then
			local model = string.match(what, "^week %((.+)%)$")
			local label = if what == "session" then "5h" elseif model == nil or model == "all models" then "7d" else `7d {model}`
			local when = string.match(tail, "resets (.+)$")
			when = when and string.gsub(when, "%s*%b()%s*$", "")
			table.insert(windows, {
				label = label,
				used = (tonumber(pct) or 0) / 100,
				resets = when and from_claude(when),
				resets_text = when,
			})
		end
	end
	if #windows == 0 then
		return nil, first_line(doc.result or "")
	end
	return { at = os.time(), windows = windows }, nil
end

local function parse_codex(stdout: string): (Reading?, string?)
	local r = tern.json.decode(stdout).reading
	if r == nil then
		return nil, "No limits in Codex's logs from the last 8 days"
	end
	local windows: { Window } = {}
	for _, w in r.windows do
		local mins = w.window_minutes or 0
		local label = if mins >= 1440 then `{mins // 1440}d` else `{mins // 60}h`
		table.insert(windows, { label = label, used = w.used_percent / 100, resets = w.resets_at })
	end
	return { at = r.at, windows = windows }, nil
end

local function parse_agy(stdout: string): (Reading?, string?)
	local doc = tern.json.decode(stdout)
	local data = doc.command and doc.command.data
	local windows: { Window } = {}
	for _, group in (data and data.groups) or {} do
		local gemini = string.find(group.name, "Gemini", 1, true) ~= nil
		for _, key in { "5h", "weekly" } do
			for _, b in group.buckets or {} do
				-- agy leaves remaining_fraction out when it doesn't know.
				if b.window == key and b.remaining_fraction then
					local label = if key == "5h" then "5h" else "7d"
					table.insert(windows, {
						label = if gemini then label else `Claude/GPT {label}`,
						used = 1 - b.remaining_fraction,
						resets = from_iso(b.reset_time),
					})
				end
			end
		end
	end
	if #windows == 0 then
		return nil, "agy reported no metered limits"
	end
	return { at = os.time(), windows = windows }, nil
end

local function parse_stencil(stdout: string): (Reading?, string?)
	local doc = tern.json.decode(stdout)
	local rep = nil
	for _, r in doc.reports or {} do
		if r.provider == "stencil" then
			rep = r
			break
		end
	end
	if rep == nil then
		return nil, "No Stencil (omp pass) account found"
	end
	local windows: { Window } = {}
	for _, lim in rep.limits or {} do
		local wid = (lim.window and lim.window.id) or (lim.scope and lim.scope.windowId) or lim.id
		local label = if wid == "5h" then "5h" elseif wid == "7d" then "7d" else tostring(wid)
		local used = if lim.amount and lim.amount.usedFraction ~= nil then lim.amount.usedFraction else ((lim.amount and lim.amount.used) or 0) / 100
		local resets_ms = lim.window and lim.window.resetsAt
		table.insert(windows, {
			label = label,
			used = used,
			resets = if resets_ms then math.floor(resets_ms / 1000) else nil,
		})
	end
	if #windows == 0 then
		return nil, "omp usage reported no stencil windows"
	end
	local at_ms = rep.fetchedAt or doc.generatedAt
	return { at = if at_ms then math.floor(at_ms / 1000) else os.time(), windows = windows }, nil
end

-- A prepaid amount, not a plan window: it never resets, and the pill says what is left.
local function parse_opencode(stdout: string): (Reading?, string?)
	local doc = tern.json.decode(stdout)
	local left = string.format("$%.2f left", math.max(0, doc.budget - doc.spent))
	return { at = os.time(), windows = { {
		label = "spent",
		used = doc.spent / doc.budget,
		pill = left,
		note = `{left} of ${doc.budget}`,
	} } }, nil
end

-- Providers ------------------------------------------------------------------

local function provider(id: string, name: string, icon: string, source: string, argv: { string }, parse: any): Provider
	return { id = id, name = name, icon = icon, argv = argv, parse = parse, source = source, busy = false, halted = false, tried = 0 }
end

-- Claude's installer puts it in ~/.local/bin, which a daemon started before the
-- install (or from a desktop launcher) doesn't have on its PATH.
local function claude_exe(): string
	local home = tern.getenv("USERPROFILE") or tern.getenv("HOME") or ""
	local exe = home .. "/.local/bin/claude" .. (if tern.runtime.os == "windows" then ".exe" else "")
	return if tern.fs.exists(exe) then exe else "claude"
end

claude = provider("claude", "Claude", "provider-anthropic", "claude /usage", {
	claude_exe(), "-p", "/usage", "--output-format", "json",
	"--no-session-persistence", "--safe-mode", "--tools", "",
	"--max-budget-usd", "0.01", -- a backstop; /usage itself costs nothing
}, parse_claude)

local function agy_argv(): { string }
	if tern.runtime.os == "windows" then
		local script = string.gsub(tern.plugin.dir .. "/agy_usage.ps1", "/", "\\")
		return { "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script }
	end
	return { "agy", "--settings", '{"modelProvider":""}', "usage", "--json" }
end

local providers: { Provider } = {
	provider("stencil", "omp pass", "app-omp", "omp usage (stencil)", { "omp", "usage", "--provider", "stencil", "--json" }, parse_stencil),
	claude,
	provider("codex", "Codex", "provider-openai", "logs, as Codex runs", { "node", tern.plugin.dir .. "/codex_limits.mjs" }, parse_codex),
	-- settings.json here says modelProvider "gemini" (an API key), which has no
	-- plan quota to report. --settings lasts for this one call and is not saved.
	-- On Windows, agy_usage.ps1 wraps agy in a hidden ConPTY so its internal
	-- console allocation never flashes a Windows Terminal window on screen.
	provider("antigravity", "Antigravity", "provider-google", "agy usage", agy_argv(), parse_agy),
}

local OPENCODE_BUDGET = tern.plugin.data .. "/opencode.json"
if tern.fs.exists(OPENCODE_BUDGET) then
	table.insert(providers, provider("opencode", "OpenCode", "gauge", "omp's log on this PC (estimate)",
		{ "node", "--no-warnings", tern.plugin.dir .. "/opencode_spend.mjs", OPENCODE_BUDGET }, parse_opencode))
end

local ui = tern.ui
-- pane -> state object; a pane id survives Restart, so callbacks check identity.
local running = {}

local function with(node, props)
	local p = node.p or {}
	for k, v in props do
		p[k] = v
	end
	node.p = p
	return node
end

local function alive(state): boolean
	if running[state.cx.pane] ~= state then
		return false
	end
	for _, p in tern.pane.list() do
		if p.pane == state.cx.pane then
			return true
		end
	end
	running[state.cx.pane] = nil
	return false
end

local function usage_open(): boolean
	for _, state in running do
		if alive(state) then return true end
	end
	return false
end

local function render_all()
	local list = {}
	for _, st in running do
		table.insert(list, st)
	end
	for _, st in list do
		if alive(st) then
			pcall(function()
				st.cx:render()
			end)
		end
	end
	pcall(tern.chrome.refresh)
end

local function ago(t: number?): string
	if not t then
		return ""
	end
	local s = math.max(0, os.time() - t)
	if s < 60 then
		return s .. "s"
	elseif s < 3600 then
		return s // 60 .. "m"
	elseif s < 86400 then
		return s // 3600 .. "h"
	end
	return s // 86400 .. "d"
end

local function clip(s: string?, n: number): string
	if not s or s == "" then
		return ""
	end
	if #s <= n then
		return s
	end
	-- Cut on a UTF-8 boundary: back up past continuation bytes (0x80-0xBF).
	local cut = n
	while cut > 0 do
		local b = string.byte(s, cut + 1)
		if not b or b < 0x80 or b >= 0xC0 then
			break
		end
		cut -= 1
	end
	return string.sub(s, 1, cut) .. "…"
end


-- Polling --------------------------------------------------------------------

local function settle(p: Provider, reading: Reading?, err: string?)
	p.busy = false
	p.err = err
	if reading then
		p.reading = reading
		tern.kv.set(p.id, { polled = os.time(), reading = reading })
	end
	render_all()
end

local function poll(p: Provider)
	if p.busy then
		return
	end
	p.busy = true
	p.tried = os.time()
	render_all()
	-- Not the plugin folder: Tern reloads the plugin when a file there changes.
	local ok, why = pcall(tern.process.run, p.argv, { cwd = tern.plugin.data, timeout_ms = TIMEOUT_MS }, function(r)
		if r.timed_out then
			return settle(p, nil, "Timed out")
		elseif r.status ~= 0 then
			return settle(p, nil, first_line(if r.stderr ~= "" then r.stderr else r.stdout))
		end
		local parsed, reading, err = pcall(p.parse, r.stdout)
		if not parsed then
			tern.log.warn(p.id, reading)
			return settle(p, nil, "Couldn't read its output")
		end
		settle(p, reading, err)
	end)
	if not ok then
		settle(p, nil, first_line(tostring(why)))
	end
end

-- For polls nobody pressed a button for. A failing provider counts as asked too, or every request
-- from Session Manager would ask it again.
local AUTO_POLL_MIN_S = 60

local function auto_poll(p: Provider)
	if not p.halted and os.time() - p.tried >= AUTO_POLL_MIN_S then
		poll(p)
	end
end

local function keep_polling(p: Provider, delay_s: number)
	tern.timer(delay_s * 1000, function()
		auto_poll(p)
		keep_polling(p, POLL_S)
	end)
end

-- Views ----------------------------------------------------------------------

local function percent(used: number): string
	return `{math.floor(used * 100 + 0.5)}%`
end

-- Figure spaces, as wide as a digit, so the meters line up.
local function pad(s: string): string
	return string.rep("\u{2007}", 5 - #s) .. s
end

local function meter(used: number): string
	local full = math.clamp(math.floor(used * 10 + 0.5), 0, if used < 0.995 then 9 else 10)
	return string.rep("▰", full) .. string.rep("▱", 10 - full)
end

local function tone(used: number): string?
	return if used >= BAD then "error" elseif used >= WARN then "warn" else nil
end

-- Past its reset a window's old number is wrong and the new one is unknown.
local function expired(w: Window): boolean
	return w.resets ~= nil and os.time() >= w.resets
end

-- Two short rows each: the card is narrow and cuts long text off.
local function add_window(card: { any }, w: Window)
	if expired(w) then
		table.insert(card, { label = w.label, text = "no reading since reset", tone = "muted" })
		table.insert(card, { label = "was reset", text = clock(w.resets :: number), tone = "muted" })
		return
	end
	table.insert(card, { label = w.label, text = meter(w.used) .. pad(percent(w.used)), tone = tone(w.used) })
	local when = if w.resets then `{clock(w.resets)} · in {span(w.resets - os.time())}` else w.resets_text
	if when then
		table.insert(card, { label = "resets", text = when, tone = "muted" })
	end
	if w.note then
		table.insert(card, { label = "budget", text = w.note, tone = "muted" })
	end
end

local function view(p: Provider): any
	local card, parts, worst = {}, {}, nil :: number?
	local r = p.reading
	if r then
		for _, w in r.windows do
			add_window(card, w)
			if w.pill or w.label == "5h" or w.label == "7d" then -- the pill: the plan's own two
				local gone = expired(w)
				table.insert(parts, w.pill or `{w.label} {if gone then "–" else percent(w.used)}`)
				if not gone then
					worst = math.max(worst or 0, w.used)
				end
			end
		end
	end
	if p.err then
		table.insert(card, { label = "Error", text = p.err, tone = "error" })
	end
	table.insert(card, { label = "Source", text = p.source, tone = "muted" })
	local age = if r then `{span(os.time() - r.at)} ago` else "never"
	table.insert(card, {
		id = "refresh",
		label = "Updated",
		text = age,
		tone = "muted",
		actions = {
			{ id = "refresh", label = if p.busy then "Refreshing…" else "Refresh" },
			{ id = "open_usage", label = "Usage Limits" },
		},
	})
	return {
		text = if #parts > 0 then table.concat(parts, " · ") elseif p.busy then "…" else "n/a",
		value = worst,
		tone = if p.err or worst == nil then "muted" else tone(worst),
		card = card,
	}
end

for _, p in providers do
	tern.chrome.widget(p.id, {
		name = `{p.name} quota`,
		description = if p.id == "opencode" then "OpenCode spend against your budget" else `{p.name} 5h and 7d limits, with reset times`,
		icon = p.icon,
		styles = { "ring", "bar", "text" },
		render = function()
			return view(p)
		end,
	})
end

-- Machine resources ----------------------------------------------------------

local monitor = string.gsub(tern.plugin.dir .. "/sys_monitor.ps1", "/", "\\")
local function run_monitor(action: string, done: (any, string?) -> ())
	local argv = { "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", monitor, "-Action", action }
	local timeout = if action == "metrics" then 10000 else 15000
	local ok, why = pcall(tern.process.run, argv, { cwd = tern.plugin.data, timeout_ms = timeout }, function(r)
		local parsed, doc = pcall(tern.json.decode, r.stdout)
		if r.timed_out then
			done(nil, "System monitor timed out")
		elseif r.status ~= 0 or not parsed or type(doc) ~= "table" then
			done(nil, first_line(r.stderr ~= "" and r.stderr or "Invalid system monitor response"))
		elseif doc.ok == false then
			done(nil, doc.error or "Command failed")
		else
			done(doc, nil)
		end
	end)
	if not ok then done(nil, first_line(tostring(why))) end
end

local metrics = { data = {} :: any, at = nil :: number?, err = nil :: string?, busy = false, pending = false }
local function poll_metrics()
	if metrics.busy then return end
	metrics.busy = true
	run_monitor("metrics", function(doc, err)
		metrics.busy = false
		metrics.err = err
		if doc then
			metrics.data = doc
			metrics.at = os.time()
		end
		render_all()
		if metrics.pending then
			metrics.pending = false
			if usage_open() then poll_metrics() end
		end
	end)
end

-- Coalesce actions arriving during a sample into one fresh post-action sample.
local function refresh_metrics()
	if not usage_open() then return end
	if metrics.busy then metrics.pending = true else poll_metrics() end
end

-- Page parts -----------------------------------------------------------------
-- The phone app ignores quota.css, so everything that holds the page together is a prop here: sizes come in
-- lines and cells, dividers are Tern's own rules. The same look as the Sessions page (../sessions).

local TAP_H = { h = "2.75lines" } -- at least 44px, for a thumb
local TAP = { w = "6.2ch", h = TAP_H.h }
local NAME_W, VALUE_W = { w = "10.5ch" }, { w = "10ch" } -- the outer columns, so every bar starts and ends in line

local function text(key: string, spans: any, props: any?): any
	return with(with(ui.text(spans), { key = key }), props or {})
end

local function heading(key: string, spans: any, meta: any?, icon: string?): any
	local kids = { text("label", spans, { grow = 1, basis = 0 }) }
	if icon then table.insert(kids, 1, ui.node("icon", { key = "ic", name = icon })) end
	if meta then table.insert(kids, text("meta", meta, { shrink = 0, wrap = "none", role = "ledger-meta" })) end
	return ui.node("row", { key = key, role = "ledger-head", gap = "sm", align = "center", min = { h = "2.1lines" } }, kids)
end

-- Between two rows of one group: starts under the bars, so the names stay a clean column.
local function row_divider(key: string): any
	return ui.node("row", { key = key, role = "ledger-div", gap = "md" }, {
		ui.node("spacer", { key = "in", size = "none", min = NAME_W, max = NAME_W, shrink = 0 }),
		ui.node("rule", { key = "line", grow = 1, basis = 0, max = { h = "0.55lines" } }),
	})
end

local function section_divider(key: string): any
	return ui.node("rule", { key = key, role = "ledger-sec-div", max = { h = "1.1lines" } })
end

-- Three columns: what it is | how much, and when it changes | the figure to read first. A nil drops out.
type Row = { name: string, about: string?, bar: any?, detail: any?, value: any, side: string? }
local function ledger_row(key: string, r: Row): any
	return ui.node("row", { key = key, role = "ledger-row", gap = "md", align = "center", min = { h = "2.1lines" } }, {
		ui.node("col", { key = "name", role = "ledger-name", min = NAME_W, max = NAME_W, shrink = 0 }, {
			text("name", ui.span(r.name, "strong")),
			if r.about then text("about", ui.span(r.about, "muted"), { role = "ledger-sub" }) else nil,
		}),
		ui.node("col", { key = "mid", gap = "sm", grow = 1, basis = 0 }, {
			r.bar,
			if r.detail then text("detail", r.detail, { role = "ledger-sub" }) else nil,
		}),
		ui.node("col", { key = "value", align = "end", min = VALUE_W, shrink = 0 }, {
			text("value", r.value, { wrap = "none", role = "ledger-value" }),
			if r.side then text("side", ui.span(r.side, "muted"), { wrap = "none", role = "ledger-sub" }) else nil,
		}),
	})
end

local function level(used: number): string?
	return if used >= BAD then "error" elseif used >= WARN then "warning" else nil
end

local function bar(key: string, fill: number?, used: number?, calm: string): any
	return ui.node("meter", { key = key, value = fill and math.clamp(fill, 0, 1), size = "md",
		tone = (used and level(used)) or calm })
end

local function problem(key: string, message: string): any
	return ui.node("row", { key = key, gap = "sm", align = "start" }, {
		ui.node("icon", { key = "ic", name = "warn", tone = "error" }),
		text("why", ui.span(message, "error"), { grow = 1, basis = 0 }),
	})
end

local function resources(kids: { any })
	local m = metrics.data
	local function add(name: string, used: any, total: any, unit: string, detail: { string })
		local known = type(used) == "number"
		local whole = type(total) == "number" and total > 0
		local share = if known and whole then used / total else nil
		if #kids > 0 and name ~= "CPU" then table.insert(kids, row_divider("div-" .. name)) end
		table.insert(kids, ledger_row("pc-" .. name, {
			name = name,
			bar = bar("bar", share, share, "muted"),
			detail = if #detail > 0 then ui.span(table.concat(detail, " · "), "muted") else nil,
			value = ui.span(if known then string.format("%.1f", used) .. unit else "—", (share and level(share) or "") .. " strong"),
			side = if unit == " GB" and whole then "of " .. string.format("%.1f", total) .. " GB" else nil,
		}))
	end
	local function degrees(list: { string }, value: any, what: string)
		if type(value) == "number" then table.insert(list, what .. string.format("%.0f°C", value)) end
	end
	table.insert(kids, heading("pc", ui.span("This PC", "title strong"),
		ui.span(if metrics.at then "updated " .. ago(metrics.at) .. " ago" else "Checking…", "muted")))
	if metrics.err then
		table.insert(kids, problem("pc-error", metrics.err))
		table.insert(kids, ui.node("spacer", { key = "pc-gap", size = "xs" }))
	end
	local cpu, gpu, vram = {}, {}, {}
	degrees(cpu, m.cpu_temp_c, "")
	if type(m.gpu_name) == "string" then table.insert(gpu, (string.gsub(m.gpu_name, "^AMD Radeon ", ""))) end
	degrees(gpu, m.gpu_temp_c, "")
	degrees(gpu, m.gpu_hotspot_c, "hot spot ")
	if type(m.shared_gb) == "number" and m.shared_gb >= 0.5 then
		table.insert(vram, string.format("+ %.1f GB shared", m.shared_gb))
	end
	degrees(vram, m.gpu_mem_temp_c, "")
	add("CPU", m.cpu_pct, 100, "%", cpu)
	add("RAM", m.ram_used_gb, m.ram_total_gb, " GB", {})
	add("GPU", m.gpu_pct, 100, "%", gpu)
	add("VRAM", m.vram_used_gb, m.vram_total_gb, " GB", vram)
end

-- Extra cards ---------------------------------------------------------------
-- Another plugin can add cards to this page, such as controls for a local model. It writes EXTRA_FILE:
--   { at = os.time(), nodes = { tern.ui nodes }, toast = { id, kind, title, detail? }? }
-- and gets the action of a button or switch back in EXTRA_ACTION as { act, value, at }. See README.md.

local EXTRA_FILE = tern.plugin.data .. "/extra.json"
local EXTRA_ACTION = tern.plugin.data .. "/extra-action"
local EXTRA_MAX_AGE_S = 180
local extra = { raw = "", doc = nil :: any, toast = nil :: any }

local tapped = 0
local function send_extra(act: string, value: string?)
	-- One file holds one request, so a refresh leaves a tap from the last moment alone until it is read.
	if act ~= "refresh" then tapped = os.time() elseif os.time() - tapped < 2 then return end
	pcall(tern.fs.write, EXTRA_ACTION, tern.json.encode({ act = act, value = value or "", at = os.time() }))
end

local function extra_nodes(): { any }
	local doc = extra.doc
	return if doc and os.time() - doc.at < EXTRA_MAX_AGE_S then doc.nodes else {}
end

-- Whether `id`, the keys from the page down to a node, is one of their switches and has this side.
local function offers(nodes: any, above: string, id: string, item: any): boolean
	for _, n in (if type(nodes) == "table" then nodes else {}) do
		if type(n) ~= "table" then continue end
		local path = above .. "." .. tostring(type(n.p) == "table" and n.p.key)
		if n.k == "tabs" and id == path then
			for _, tab in (if type(n.p.items) == "table" then n.p.items else {}) do
				if type(tab) == "table" and tab.id == item then return true end
			end
		end
		if offers(n.c, path, id, item) then return true end
	end
	return false
end

-- Their buttons follow this page's: big enough for a thumb unless the other plugin chose a size.
local function thumb_size(n: any)
	if type(n) ~= "table" then return end
	if n.k == "button" then
		n.p = n.p or {}
		n.p.min = n.p.min or { w = TAP.w, h = TAP.h }
	end
	for _, child in (if type(n.c) == "table" then n.c else {}) do
		thumb_size(child)
	end
end

-- Returns whether the cards changed.
local function read_extra(): boolean
	local ok, raw = pcall(tern.fs.read, EXTRA_FILE, 256 * 1024)
	if not ok or raw == extra.raw then
		return false
	end
	local okj, doc = pcall(tern.json.decode, raw)
	if not okj or type(doc) ~= "table" or type(doc.at) ~= "number" or type(doc.nodes) ~= "table" then
		return false -- caught halfway through a write
	end
	local first = extra.raw == ""
	extra.raw, extra.doc = raw, doc
	local toast = doc.toast
	if type(toast) == "table" and toast.id ~= extra.toast then
		extra.toast = toast.id
		if not first then
			for _, state in running do
				pcall(function() state.cx:toast(toast.kind, toast.title, toast.detail) end)
				break
			end
			refresh_metrics() -- the action may have moved memory
		end
	end
	return true
end

local function watch_extra()
	if not usage_open() then
		return
	end
	tern.timer(500, watch_extra)
	if read_extra() then
		render_all()
	end
end

-- Usage ---------------------------------------------------------------------

-- "7d Opus" -> "7 days", "Opus"; "Claude/GPT 5h" -> "5 hours", "Claude/GPT".
local function window_name(label: string): (string, string?)
	for short, long in { ["5h"] = "5 hours", ["7d"] = "7 days" } do
		if label == short then return long, nil end
		if string.sub(label, 1, 3) == short .. " " then return long, string.sub(label, 4) end
		if string.sub(label, -3) == " " .. short then return long, string.sub(label, 1, -4) end
	end
	return label, nil
end

local function is_out(w: Window): boolean
	-- A budget is only out at zero: while dollars are left, it says how many.
	return not expired(w) and w.used >= (if w.pill then 1 else 0.995)
end

local function window_row(key: string, w: Window): any
	local name, about = window_name(w.label)
	if expired(w) then
		return ledger_row(key, { name = name, about = about, bar = bar("bar", nil, nil, "muted"),
			detail = ui.span("Reset " .. clock(w.resets :: number) .. ", not read since", "muted"),
			value = ui.span("—", "muted") })
	end
	local style = level(w.used) or ""
	local out = is_out(w)
	local detail: any = nil
	if w.resets then
		detail = { ui.span("resets ", "muted"), ui.span(clock(w.resets), if out then "strong" else ""),
			ui.span(" · in " .. span(w.resets - os.time()), "muted") }
	elseif w.resets_text then
		detail = { ui.span("resets ", "muted"), ui.span(w.resets_text, "") }
	elseif w.note then
		detail = ui.span(if w.pill then (string.gsub(w.note, "^.- left of ", "Budget ")) else w.note, "muted")
	end
	local left = math.max(0, 1 - w.used)
	return ledger_row(key, {
		-- The bar is what is left, like a battery, so it says the same as the figure beside it.
		name = if w.pill then "Budget" else name, about = about, bar = bar("bar", left, w.used, "accent"), detail = detail,
		value = if w.pill then ui.span(w.pill, style .. " strong")
			elseif out then ui.span("Out", "strong error")
			-- A title span would drop the colour.
			else { ui.span(`{100 - math.floor(w.used * 100 + 0.5)}%`, if style == "" then "title strong" else "strong " .. style), ui.span(" left", "muted") },
		side = percent(w.used) .. " used",
	})
end

local function quota(kids: { any }, p: Provider)
	local reading = p.reading
	local out = false
	for _, w in (if reading then reading.windows else {}) do
		local _, about = window_name(w.label)
		out = out or (about == nil and is_out(w)) -- one model being out doesn't stop the rest
	end
	local name = { ui.span(p.name, "title strong") }
	if out then table.insert(name, ui.span(" out", "strong error")) end
	table.insert(kids, heading(p.id, name, ui.span(if p.busy then "Refreshing…"
		elseif reading then "updated " .. ago(reading.at) .. " ago" else "No reading yet", "muted"), p.icon))
	if p.err then table.insert(kids, problem(p.id .. "-error", p.err)) end
	if p.err and reading then table.insert(kids, ui.node("spacer", { key = p.id .. "-gap", size = "xs" })) end
	for i, w in (if reading then reading.windows else {}) do
		if i > 1 then table.insert(kids, row_divider(p.id .. "-div" .. i)) end
		table.insert(kids, window_row(p.id .. i, w))
	end
end

local function usage_view()
	local busy = false
	for _, p in providers do busy = busy or p.busy end
	local kids: { any } = {
		ui.node("row", { key = "header", role = "ledger-top", gap = "sm", align = "center", min = TAP_H }, {
			text("title", ui.span("Quota left", "title strong"), { grow = 1, basis = 0, wrap = "none" }),
			ui.button("Sessions", { key = "sessions", icon = "inbox", variant = "quiet", min = TAP_H, shrink = 0,
				title = "Open Sessions", actions = { click = "sessions" } }),
			ui.button("History", { key = "history", icon = "chart", variant = "quiet", min = TAP_H, shrink = 0,
				title = "Open Usage History", actions = { click = "history" } }),
			ui.button("", { key = "refresh", icon = "repeat", variant = "quiet", min = TAP, shrink = 0, busy = busy,
				title = if busy then "Refreshing…" else "Refresh", aria = "Refresh", actions = { click = "refresh=all" } }),
		}),
	}
	local first = true
	for _, id in { "claude", "codex", "antigravity", "stencil", "opencode" } do
		for _, p in providers do
			if p.id == id then
				if not first then table.insert(kids, section_divider(id .. "-sec")) end
				first = false
				quota(kids, p)
			end
		end
	end
	local added = extra_nodes()
	if #added > 0 then table.insert(kids, section_divider("extra-sec")) end
	for _, node in added do
		thumb_size(node)
		table.insert(kids, node)
	end
	table.insert(kids, section_divider("pc-sec"))
	resources(kids)
	table.insert(kids, section_divider("foot-sec"))
	table.insert(kids, text("legend", { ui.span("●", "warning"), ui.span(" from 75% used   ", "muted"), ui.span("●", "error"), ui.span(" from 90% used", "muted") },
		{ role = "ledger-sub" }))
	return ui.node("col", { key = "ledger", role = "ledger" }, kids)
end

local function refresh_all()
	for _, p in providers do
		p.halted = false
		poll(p)
	end
	refresh_metrics()
	send_extra("refresh")
end

-- One timer for all panes, only while one is open.
local usage_timer: any = nil
local function schedule()
	if usage_timer then usage_timer:cancel() end
	usage_timer = tern.timer(5000, function()
		usage_timer = nil
		if usage_open() then
			poll_metrics()
			schedule()
		else
			metrics.pending = false
		end
	end)
end

tern.block.define("usage", {
	font = "sans",
	init = function(cx, _args, _saved)
		local first = not usage_open()
		local state = { cx = cx }
		running[cx.pane] = state
		read_extra()
		if first then
			schedule()
			watch_extra()
		end
		poll_metrics()
		send_extra("refresh")
		return state
	end,
	unmount = function(state, cx)
		if running[cx.pane] ~= state then return end
		running[cx.pane] = nil
		if not usage_open() then
			metrics.pending = false
		end
	end,
	title = function() return "k9s" end, -- For the icon; the sessions plugin names the tab.
	view = function() return { main = ui.col({ usage_view() }) } end,
	key = function(state, key)
		if key.ctrl or key.alt or key.meta or (key.text or key.name) ~= "r" then return false end
		if alive(state) then refresh_all() end
		return true
	end,
	event = function(state, ev, cx)
		if not alive(state) then return end
		if ev.ev == "select" then -- a switch on another plugin's card: its key is the action
			local id = tostring(ev.id)
			if ev.item and offers(extra_nodes(), "main.ledger", id, ev.item) then send_extra(string.match(id, "[^.]+$") or "", ev.item) end
		elseif ev.ev ~= "action" then
			return
		elseif ev.act == "refresh" then
			refresh_all()
		elseif ev.act == "sessions" then
			local ok = pcall(tern.fs.write, tern.plugin.data .. "/../inbox/open-inbox", tostring(os.time()))
			if not ok then cx:toast("error", "Link Sessions to open its tab") end
		elseif ev.act == "history" then
			local ok = pcall(tern.fs.write, tern.plugin.data .. "/../history/open", tostring(os.time()))
			if not ok then cx:toast("error", "Link Usage History to open its tab") end
		else
			send_extra(tostring(ev.act), tostring(ev.value or ""))
		end
	end,
})

tern.on("widget_action", function(ev, cx)
	for _, p in providers do
		if p.id == ev.widget then
			if ev.act == "open_usage" then
				pcall(tern.fs.write, tern.plugin.data .. "/open-usage", tostring(os.time()))
				return
			elseif ev.act == "refresh" then
				p.halted = false
				poll(p)
			end
		end
	end
end)

-- Start from the last readings, so a reload neither blanks the bar nor polls early.
for _, p in providers do
	local ok, saved = pcall(tern.kv.get, p.id)
	local wait = 0
	if ok and saved then
		p.reading, p.tried = saved.reading, tonumber(saved.polled) or 0
		wait = math.clamp(POLL_S - (os.time() - saved.polled), 0, POLL_S)
	end
	keep_polling(p, wait)
end

-- The sessions plugin asks for fresh readings by writing this file. A provider that was
-- halted stays halted: only the Refresh button here may start it again.
local REFRESH_FILE = tern.plugin.data .. "/refresh-request"

local function watch_refresh()
	tern.timer(5000, watch_refresh)
	if not tern.fs.exists(REFRESH_FILE) then
		return
	end
	pcall(tern.fs.remove, REFRESH_FILE)
	for _, p in providers do
		auto_poll(p)
	end
end
tern.timer(5000, watch_refresh)

local function tick() -- countdowns and ages
	render_all()
	tern.timer(60000, tick)
end
tern.timer(60000, tick)
