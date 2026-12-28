-- Session Manager, host half: the `inbox` block shown on desktop and phone.
--
-- One-stop view of all ongoing agents, live context/token stats, provider quota
-- strip, and manual or automatic mid-turn resume scheduling.
-- Keeps plugin id "inbox", block id "inbox", tern.kv "agents", and
-- `<data>/requests/` compatible with other clients.

local ui = tern.ui

local POLL_MS = 60000
local STATS_POLL_MS = 60000
local WATCH_MS = 10000
local FAST_POLL_MS = 2000
local STALE_S = 150
local PENDING_S = 10
local FEEDBACK_S = 120
local MAX_LINE = 160

local RANK = { waiting_input = 1, limited = 2, working = 3, idle = 4, unknown = 5 }
local LABEL = { waiting_input = "Needs you", limited = "Out of quota", working = "Working", idle = "Done", unknown = "Agent" }
local TONE = { waiting_input = "warning", limited = "error", working = "accent", idle = "muted", unknown = "muted" }
local ICON = { waiting_input = "bell", limited = "clock", working = "play", idle = "check", unknown = "terminal" }
local PROVIDER_NAME = { codex = "Codex", claude = "Claude", antigravity = "Gemini", stencil = "omp pass", omp = "OMP", opencode = "OpenCode" }

local REQUESTS = tern.plugin.data .. "/requests"
local QUOTA_FILE = tern.plugin.data .. "/../quota/kv.json"
local QUOTA_REFRESH_FILE = tern.plugin.data .. "/../quota/refresh-request"
local QUOTA_OPEN_FILE = tern.plugin.data .. "/../quota/open-usage"
local STATS_SCRIPT = string.gsub(tern.plugin.dir .. "/session_stats.mjs", "/", "\\")

local req_seq = 0
local running = {}
local session_stats = { data = nil :: any, busy = false, seq = 0, err = nil :: string? }

local function request(cx, req, quiet)
	req_seq += 1
	req.id = os.time() .. "-" .. req_seq
	local ok = pcall(function()
		tern.fs.mkdir(REQUESTS)
		tern.fs.write(REQUESTS .. "/" .. req.id .. ".json", tern.json.encode(req))
	end)
	if not ok and not quiet then
		cx:toast("error", "Couldn't reach the desktop half")
	end
	return ok
end

local function when(t: number?): string
	if not t or t <= 0 then
		return "unknown"
	end
	local d = t - os.time()
	if d < 20 * 3600 then
		return (string.gsub(os.date("%I:%M %p", t), "^0", ""))
	elseif d < 6 * 86400 then
		return (string.gsub(os.date("%a %I:%M %p", t), " 0", " "))
	end
	return (string.gsub(os.date("%b %d", t), " 0", " "))
end

local function span(seconds: number): string
	local m = math.max(0, seconds) // 60
	if m < 1 then
		return "<1m"
	elseif m < 60 then
		return m .. "m"
	elseif m < 1440 then
		return (m // 60) .. "h " .. (m % 60) .. "m"
	end
	return (m // 1440) .. "d " .. ((m % 1440) // 60) .. "h"
end

local function fmt_tok(n: any): string?
	if type(n) ~= "number" or n <= 0 then
		return nil
	end
	if n >= 1000000 then
		return string.format("%.2fM", n / 1000000)
	elseif n >= 1000 then
		return string.format("%.0fk", n / 1000)
	end
	return tostring(math.floor(n + 0.5))
end

local function norm_cwd(cwd: string?): string
	if type(cwd) ~= "string" or cwd == "" then
		return ""
	end
	local s = string.gsub(cwd, "/", "\\")
	s = string.gsub(s, "\\+$", "")
	return string.lower(s)
end

local function repo_name(cwd: string?): string?
	if type(cwd) ~= "string" or cwd == "" then
		return nil
	end
	local s = string.gsub(cwd, "/", "\\")
	s = string.gsub(s, "\\+$", "")
	return string.match(s, "([^\\]+)$")
end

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
	if state.timer then
		state.timer:cancel()
		state.timer = nil
	end
	return false
end

local function ago(t: number?): string
	if not t then
		return ""
	end
	local s = math.max(0, os.time() - t)
	if s < 60 then
		return "now"
	elseif s < 3600 then
		return (s // 60) .. "m"
	elseif s < 86400 then
		return (s // 3600) .. "h"
	end
	return (s // 86400) .. "d"
end

local function clip(s: string?, n: number): string
	if not s or s == "" then
		return ""
	end
	if #s <= n then
		return s
	end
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

local function short_name(title: string?, command: string?, model: string?): string
	local t = title or ""
	t = string.gsub(t, "^%s+", "")
	if t == "" then
		t = command or model or "agent"
	end
	return clip(t, 48)
end

---------------------------------------------------------------------------
-- Async local session stats (Codex/Claude context + tokens, delegate turns)
---------------------------------------------------------------------------

local function finish_stats(doc, err)
	session_stats.busy = false
	session_stats.seq += 1
	session_stats.err = err
	if doc then session_stats.data = doc end
	-- Opening a tab should show its first metrics promptly. Subsequent renders
	-- belong to the watch timer, including the completion of manual refreshes.
	for _, state in running do
		if state.initial_stats then
			state.initial_stats = false
			if doc and alive(state) then pcall(function() state.cx:render() end) end
		end
	end
end

local function poll_session_stats()
	if session_stats.busy then return end
	session_stats.busy = true
	local ok = pcall(function()
		if not tern.fs.exists(STATS_SCRIPT) then
			finish_stats(nil, "Stats script unavailable")
			return
		end
		tern.process.run({ "node", STATS_SCRIPT }, { cwd = tern.plugin.data, timeout_ms = 8000 }, function(res)
			if not res or res.status ~= 0 then
				finish_stats(nil, "Stats process failed")
				return
			end
			local decoded, doc = pcall(tern.json.decode, res.stdout)
			if decoded and type(doc) == "table" then
				finish_stats(doc, nil)
			else
				finish_stats(nil, "Invalid stats response")
			end
		end)
	end)
	if not ok then finish_stats(nil, "Couldn't run stats") end
end

local function stats_loop()
	tern.timer(STATS_POLL_MS, function()
		if next(running) ~= nil then
			poll_session_stats()
		end
		stats_loop()
	end)
end

stats_loop()

local function metrics_line(a): string?
	local parts = {}
	local data = session_stats.data
	if type(data) == "table" then
		local del = type(data.delegates_by_pane) == "table" and data.delegates_by_pane[tostring(a.pane)] or nil
		if type(del) == "table" then
			if type(del.turn) == "number" then
				table.insert(parts, "delegate turn " .. tostring(del.turn))
			end
			if type(del.effort) == "string" and del.effort ~= "" then
				table.insert(parts, del.effort)
			end
			local tot = fmt_tok(del.total_tokens)
			if tot then
				table.insert(parts, tot .. " tok")
			end
			if type(del.branch) == "string" and del.branch ~= "" then
				table.insert(parts, del.branch)
			end
			if #parts > 0 then
				return table.concat(parts, " · ")
			end
		end
		local nc = norm_cwd(a.cwd)
		if nc ~= "" then
			if a.provider == "codex" and type(data.codex_by_cwd) == "table" then
				local c = data.codex_by_cwd[nc]
				if type(c) == "table" then
					local ctx = fmt_tok(c.context_tokens)
					local win = fmt_tok(c.context_window)
					if type(c.context_pct) == "number" and ctx and win then
						table.insert(parts, string.format("ctx %d%% (%s/%s)", c.context_pct, ctx, win))
					elseif ctx then
						table.insert(parts, "ctx " .. ctx)
					end
					local tot = fmt_tok(c.total_tokens)
					if tot then
						table.insert(parts, tot .. " tok")
					end
				end
			elseif a.provider == "claude" and type(data.claude_by_cwd) == "table" then
				local c = data.claude_by_cwd[nc]
				if type(c) == "table" then
					local ctx = fmt_tok(c.context_tokens)
					if ctx then
						table.insert(parts, "ctx " .. ctx)
					end
					local tot = fmt_tok(c.total_tokens)
					if tot then
						table.insert(parts, tot .. " tok")
					end
					if type(c.turns) == "number" and c.turns > 0 then
						table.insert(parts, tostring(c.turns) .. " turns")
					end
				end
			end
		end
	end
	if #parts == 0 and type(a.omp_turns) == "number" and a.omp_turns > 0 then
		table.insert(parts, tostring(a.omp_turns) .. " turns")
		if type(a.omp_chars) == "number" and a.omp_chars > 0 then
			local approx = fmt_tok(a.omp_chars / 4)
			if approx then
				table.insert(parts, "~" .. approx .. " ctx tok")
			end
		end
	end
	return if #parts > 0 then table.concat(parts, " · ") else nil
end

---------------------------------------------------------------------------
-- Live quota strip (read-only from the limits plugin's kv.json)
---------------------------------------------------------------------------

local function read_quota()
	local ok, text = pcall(tern.fs.read, QUOTA_FILE, 512 * 1024)
	if not ok then
		return nil
	end
	local okj, doc = pcall(tern.json.decode, text)
	return if okj and type(doc) == "table" then doc else nil
end

local function provider_worst(doc, id: string, now: number): (number?, string?, number?, string?)
	if type(doc) ~= "table" then
		return nil, nil, nil, nil
	end
	local entry = doc[id]
	local windows = if type(entry) == "table" and type(entry.reading) == "table" then entry.reading.windows else nil
	if type(windows) ~= "table" then
		return nil, nil, nil, nil
	end
	local worst_used = -1
	local worst_label = ""
	local worst_reset: number? = nil
	local worst_pill: string? = nil
	for _, w in windows do
		if type(w) == "table" and type(w.used) == "number" then
			local lbl = tostring(w.label or "")
			local skip = id == "antigravity" and string.find(lbl, "Claude/GPT", 1, true) ~= nil
			local past = type(w.resets) == "number" and now >= w.resets
			if not skip and not past and w.used > worst_used then
				worst_used = w.used
				worst_label = lbl
				worst_reset = if type(w.resets) == "number" then w.resets else nil
				worst_pill = if type(w.pill) == "string" and w.pill ~= "" then w.pill else nil
			end
		end
	end
	if worst_used < 0 then
		return nil, nil, nil, nil
	end
	return worst_used, worst_label, worst_reset, worst_pill
end

local function quota_strip(doc)
	if type(doc) ~= "table" then
		return nil
	end
	local now = os.time()
	local chips = {}
	for _, spec in {
		{ id = "stencil", name = "omp", full = "omp pass" },
		{ id = "codex", name = "Codex", full = "Codex" },
		{ id = "claude", name = "Claude", full = "Claude" },
		{ id = "antigravity", name = "Gemini", full = "Gemini" },
		{ id = "opencode", name = "OpenCode", full = "OpenCode" },
	} do
		local worst_used, worst_label, worst_reset, worst_pill = provider_worst(doc, spec.id, now)
		if worst_used ~= nil then
			local pct_i = math.floor(worst_used * 100 + 0.5)
			local short_txt = if worst_pill then (spec.name .. " " .. worst_pill) else (spec.name .. " " .. tostring(pct_i) .. "%")
			local tip = if worst_pill then (spec.full .. " " .. worst_pill) else (spec.full .. " " .. (worst_label or "") .. " " .. tostring(pct_i) .. "%")
			if worst_reset then
				tip = tip .. " · resets " .. when(worst_reset)
			end
			local tone = if pct_i >= 95 then "error" elseif pct_i >= 75 then "warning" else "neutral"
			table.insert(chips, with(ui.badge(short_txt, tone), {
				key = "q-" .. spec.id,
				title = tip,
				actions = { click = "usage=open" },
			}))
		end
	end
	if #chips == 0 then
		return nil
	end
	return ui.node("row", { key = "quota-strip", role = "quota-strip", gap = "sm", wrap = true }, chips)
end

---------------------------------------------------------------------------
-- Agent snapshot & UI
---------------------------------------------------------------------------

local function is_failed_delegate(a): boolean
	return a.is_delegate == true and type(a.last) == "string" and string.match(a.last, "^%s*✗") ~= nil
end

local function snapshot()
	local ok, snap = pcall(tern.kv.get, "agents")
	return if ok and type(snap) == "table" then snap else {}
end

local function stale(snap)
	return type(snap.at) ~= "number" or os.time() - snap.at > STALE_S
end

local function settle_refresh(state, snap, pending)
	local desktop = not pending.wait_desktop or snap.refresh_id == pending.id
	local stats = not session_stats.busy and session_stats.seq > pending.stats_seq
	if not (desktop and stats) and os.time() - pending.at < PENDING_S then return end
	state.pending.refresh = nil
	local warning = if not desktop or pending.send_failed then "Desktop refresh not confirmed"
		elseif not stats or session_stats.err then "Sessions refreshed (stats unavailable)"
		elseif not pending.quota_ok then "Sessions refreshed (quota unavailable)"
		elseif state.stale then "Desktop paused · refreshed local stats" else nil
	state.feedback = {
		at = os.time(), level = if warning then "warning" else "info",
		text = warning or "Sessions refreshed",
	}
end

local function refresh(state, snap)
	local panes = {}
	for _, p in tern.pane.list() do
		panes[p.pane] = p
	end
	state.at = if type(snap.at) == "number" then snap.at else nil
	state.status_rev = snap.status_rev
	state.last_render_at = os.time()
	state.last_op = if type(snap.last_op) == "table" then snap.last_op else nil
	state.done_ids = if type(snap.done_ids) == "table" then snap.done_ids else nil
	state.renaming_tabs = snap.renaming_tabs == true
	state.rename_status = if type(snap.rename_status) == "string" and snap.rename_status ~= "" then snap.rename_status else nil
	state.stale = stale(snap)
	state.auto = snap.auto == true
	state.parked_cleanable = if type(snap.parked_cleanable) == "number" then snap.parked_cleanable else 0
	state.quota = read_quota() or state.quota

	local agents = {}
	local seen = {}
	if type(snap.list) == "table" then
		for _, a in snap.list do
			local pane = if type(a) == "table" then a.pane else nil
			local info = if pane ~= nil then panes[pane] else nil
			if info and pane ~= state.cx.pane and not seen[pane] then
				local st = if a.limited == true then "limited" elseif RANK[a.state] then a.state else "unknown"
				if a.parked == true and a.is_delegate ~= true and st ~= "working" then
					continue
				end
				seen[pane] = a
				local prev = state.since[pane]
				if not prev or prev.state ~= st then
					state.since[pane] = { state = st, t = os.time() }
				end
				table.insert(agents, {
					pane = pane,
					state = st,
					name = short_name(if type(a.tab_name) == "string" and a.tab_name ~= "" then a.tab_name else info.title, a.command, a.short_model or a.model),
					last = a.last,
					stop_token = a.stop_token,
					routing_to = if type(a.routing_to) == "string" then a.routing_to else nil,
					routing_status = if type(a.routing_status) == "string" and a.routing_status ~= "" then a.routing_status else nil,
					model = a.short_model or a.model,
					cwd = a.cwd or info.cwd,
					since = state.since[pane].t,
					provider = a.provider,
					is_delegate = a.is_delegate == true,
					parent_pane = a.parent_pane,
					delegate_label = a.delegate_label,
					parked = a.parked == true,
					reset = if type(a.reset) == "number" then a.reset else nil,
					resume_at = if type(a.resume_at) == "number" then a.resume_at else nil,
					resume_estimated = a.resume_estimated == true,
					route_held = a.route_held == true,
					moved = a.moved == true,
					omp_turns = a.omp_turns,
					omp_chars = a.omp_chars,
				})
			end
		end
	end
	-- A request may finish between polls. Match its receipt or the expected state,
	-- never an unrelated heartbeat. Once running, the desktop owns the busy flag.
	for key, pending in state.pending do
		if key == "refresh" then
			settle_refresh(state, snap, pending)
			continue
		end
		local a = seen[tonumber(key)]
		local op = pending.op
		local confirmed = (pending.id and ((state.last_op and state.last_op.id == pending.id)
				or (state.done_ids and state.done_ids[pending.id] ~= nil)))
			or (op == "auto" and state.auto == pending.on)
			or (op == "rename_tabs" and state.renaming_tabs)
			or (op == "clean_parked" and state.parked_cleanable < pending.count)
			or (a and ((op == "route" and a.routing_to)
				or (op == "arm" and a.resume_at)
				or (op == "cancel" and not a.resume_at)
				or (op == "now" and (a.state == "working" or not a.limited))))
		if confirmed or os.time() - pending.at >= PENDING_S then
			state.pending[key] = nil
			if not confirmed then
				state.feedback = { at = os.time(), level = "warning", text = "No confirmation yet" }
			end
		end
	end
	for pane in state.since do
		if not seen[pane] then
			state.since[pane] = nil
		end
	end
	table.sort(agents, function(x, y)
		if RANK[x.state] ~= RANK[y.state] then
			return RANK[x.state] < RANK[y.state]
		end
		return (x.since or 0) > (y.since or 0)
	end)
	-- Keep numeric shortcuts in display order. Actionable delegates keep full cards.
	local leads = {}
	for _, a in agents do
		if not a.is_delegate then
			leads[a.pane] = a
		end
	end
	for _, a in agents do
		local lead = a.is_delegate and leads[a.parent_pane]
		if lead and a.state ~= "limited" and a.state ~= "waiting_input" and not is_failed_delegate(a)
			and not a.route_held and not a.routing_to and not a.resume_at and not a.moved then
			lead.children = lead.children or {}
			table.insert(lead.children, a)
			a.nested = true
			if a.state == "working" then
				lead.working = (lead.working or 0) + 1
			end
		end
	end
	state.agents = {}
	for _, a in agents do
		if not a.nested then
			table.insert(state.agents, a)
			for _, child in a.children or {} do
				table.insert(state.agents, child)
			end
		end
	end
	if state.route_pane then
		local keep = false
		if not state.stale then
			for _, a in state.agents do
				if tostring(a.pane) == state.route_pane and not a.moved and not a.routing_to and a.state ~= "working" then
					keep = true
					break
				end
			end
		end
		if not keep then
			state.route_pane = nil
		end
	end
end

local function active(state)
	if next(state.pending) or state.opening then return true end
	if state.stale then return false end
	if state.renaming_tabs then return true end
	for _, a in state.agents do
		if a.routing_to then return true end
	end
	return false
end

local function poll(state)
	local fast = active(state)
	local delay = if fast then FAST_POLL_MS else WATCH_MS
	if state.timer then
		if state.delay == delay then return end
		state.timer:cancel()
	end
	state.delay = delay
	state.timer = tern.timer(delay, function()
		if running[state.cx.pane] ~= state then return end
		state.timer = nil
		local snap = snapshot()
		if fast or snap.status_rev ~= state.status_rev or stale(snap) ~= state.stale
			or (os.time() - state.last_render_at) * 1000 >= POLL_MS then
			if not alive(state) then return end
			if state.opening and (snap.refresh_id == state.opening.id or os.time() - state.opening.at >= PENDING_S) then
				state.opening = nil
			end
			pcall(refresh, state, snap)
			state.cx:render()
		end
		poll(state)
	end)
end

local function trigger_refresh(state, cx)
	if state.pending.refresh then return end
	refresh(state, snapshot())
	local req = { op = "refresh" }
	local sent = not state.stale and request(cx, req)
	state.pending.refresh = {
		op = "refresh", id = req.id, at = os.time(), prev_at = state.at,
		wait_desktop = sent, send_failed = not state.stale and not sent,
		stats_seq = session_stats.seq, quota_ok = pcall(tern.fs.write, QUOTA_REFRESH_FILE, tostring(os.time())),
	}
	state.opening = nil
	poll(state)
	poll_session_stats()
	cx:render()
end

local function is_parked_pane(state, pane): boolean
	local key = tostring(pane)
	for _, a in state.agents or {} do
		if tostring(a.pane) == key then
			return a.parked == true
		end
		for _, child in a.children or {} do
			if tostring(child.pane) == key then
				return child.parked == true
			end
		end
	end
	return false
end

local function tern_pane_argv(verb, pane, window)
	if type(window) == "string" then
		return { "tern", verb, "--window", window, tostring(pane) }
	end
	return { "tern", verb, tostring(pane) }
end

local function jump(state, pane, cx, window)
	local focus_argv = tern_pane_argv("focus", pane, window)
	local function run_focus()
		local ok, err = pcall(function()
			tern.process.run(focus_argv, { timeout_ms = 8000 }, function(result, _)
				if result.status ~= 0 and alive(state) then
					state.cx:toast("error", "Couldn't jump to that session", clip(result.stderr, 120))
				end
			end)
		end)
		if not ok then
			cx:toast("error", "Couldn't run tern focus", clip(tostring(err), 120))
		end
	end
	-- A parked card must unpark into its own tab rather than `tern focus`, which splits it into Sessions.
	if is_parked_pane(state, pane) then
		local ok = pcall(function()
			tern.process.run(tern_pane_argv("unpark", pane, window), { timeout_ms = 8000 }, function(result, _)
				if result.status ~= 0 then
					run_focus()
				end
			end)
		end)
		if ok then
			return
		end
	end
	run_focus()
end

local function open_usage(state, cx, window)
	for _, p in tern.pane.list() do
		if p.program == "quota.usage" then
			jump(state, p.pane, cx, window)
			return
		end
	end
	local ok = pcall(tern.fs.write, QUOTA_OPEN_FILE, tostring(os.time()))
	if not ok then
		pcall(tern.fs.write, tern.plugin.data .. "/open-usage", tostring(os.time()))
	end
	cx:toast("info", "Opening Usage Limits…")
end

local shown_waiting: number? = nil

local function counts(agents)
	local c = { waiting_input = 0, limited = 0, working = 0, idle = 0, unknown = 0, armed = 0 }
	for _, a in agents do
		c[a.state] = (c[a.state] or 0) + 1
		if a.resume_at and not a.routing_to and not a.route_held then
			c.armed += 1
		end
	end
	return c
end

local function button(label, action, key, icon, busy, on, primary, size, variant, title)
	return ui.button(label, {
		key = key, size = size or "md", icon = icon, title = title or (if label ~= "" then label else nil),
		variant = variant or (if on or primary then "primary" else "default"),
		on = on == true, busy = busy == true, disabled = busy == true,
		actions = { click = action },
	})
end

local ROUTE_TARGETS = {
	{ id = "stencil", label = "omp pass", quota_id = "stencil", provider = "stencil", icon = "app-omp" },
	{ id = "opencode", label = "OpenCode", quota_id = "opencode", provider = "opencode", icon = "terminal" },
	{ id = "claude", label = "Claude Code", quota_id = "claude", provider = "claude", icon = "provider-anthropic" },
	{ id = "codex", label = "Codex", quota_id = "codex", provider = "codex", icon = "provider-openai" },
	{ id = "agy", label = "agy", quota_id = "antigravity", provider = "antigravity", icon = "provider-google" },
}
local ROUTE_LABELS = {
	stencil = "omp pass",
	opencode = "OpenCode",
	claude = "Claude Code",
	codex = "Codex",
	agy = "agy",
}

local function route_options(a, quota_doc)
	local now = os.time()
	local out = {}
	for _, t in ROUTE_TARGETS do
		if a.provider ~= t.provider then
			local used, _, reset_at = provider_worst(quota_doc, t.quota_id, now)
			-- Skip targets currently at 100% exhausted; still allow routing if quota is unknown or <99.5%.
			if used == nil or used < 0.995 then
				local pct = if used ~= nil then math.floor(used * 100 + 0.5) else nil
				local detail = if pct and pct >= 95 then ("Low quota (" .. tostring(pct) .. "%)" .. (if reset_at then " · resets " .. when(reset_at) else ""))
					elseif pct then (tostring(pct) .. "% used")
					else "Quota unknown"
				table.insert(out, {
					id = t.id,
					label = t.label,
					icon = t.icon,
					detail = detail,
					low = pct ~= nil and pct >= 95,
				})
			end
		end
	end
	return out
end

local function can_route(a): boolean
	return not a.moved and not a.routing_to and a.state ~= "working"
end

local function more_menu(key, items, title, size)
	return ui.node("menu", {
		key = key,
		size = size or "md",
		trigger = "quiet",
		align = "end",
		icon = "more",
		title = title or "More actions",
		items = items,
	})
end

local BUSY = {
	arm = "Scheduling…", now = "Sending continue…", cancel = "Cancelling…",
	refresh = "Refreshing…", clean_parked = "Cleaning parked…", rename_tabs = "Renaming tabs…",
}

local function status_spans(a, stale)
	local status_txt = if stale then ("Last seen " .. LABEL[a.state]) else LABEL[a.state]
	local status_tone = if stale then "muted" else (TONE[a.state] .. (if a.state == "waiting_input" or a.state == "limited" or a.state == "working" then " strong" else ""))
	local spans = { ui.span(status_txt, status_tone) }
	if not stale then
		if a.state == "limited" then
			local pname = PROVIDER_NAME[a.provider] or "Quota"
			local reset_txt = if a.reset then (when(a.reset) .. " · in " .. span(a.reset - os.time())) else "unknown"
			table.insert(spans, ui.span(" · " .. pname .. " resets " .. reset_txt, "muted"))
		else
			local elapsed = ago(a.since)
			if elapsed ~= "" then
				table.insert(spans, ui.span(" · " .. elapsed, "muted"))
			end
		end
	end
	return spans
end

local function action_controls(a, state)
	local p = tostring(a.pane)
	local pending = state.pending[p]
	local target = a.routing_to or (pending and pending.target)
	local stop = if a.stop_token then p .. ":" .. a.stop_token else p
	local kids = {}
	local notes = {}

	if target or pending then
		local label = if target then (a.routing_status or ("Handing off to " .. (ROUTE_LABELS[target] or target) .. "…")) else BUSY[pending.op]
		local action = if target then "route=" .. p .. ":" .. target else pending.op .. "=" .. p
		table.insert(kids, button(label, action, "busy", nil, true))
		if a.routing_to and a.resume_at and not pending then -- the alarm that comes back if the route fails
			table.insert(kids, button("Cancel resume", "cancel=" .. stop, "cancel"))
		end
		return notes, ui.node("row", { key = "acts", role = "session-actions", gap = "sm", align = "center" }, kids)
	end
	if a.state == "working" then
		return notes, nil
	end
	if a.moved then -- every button would be refused
		table.insert(notes, with(ui.text(ui.span("↩ Moved to another chat · type in tab to use it anyway", "muted")), { key = "moved" }))
		return notes, nil
	end
	if a.route_held then
		local held = if a.resume_at then " · resume " .. when(a.resume_at) .. " on hold" else ""
		table.insert(notes, with(ui.text(ui.span("⚠ Route unclear" .. held, "warning")), { key = "held" }))
	end
	if a.resume_at then
		if not a.route_held then
			local est = if a.resume_estimated then "~" else ""
			local eta = span(a.resume_at - os.time())
			table.insert(notes, with(ui.text(ui.span("⏰ Resumes " .. est .. when(a.resume_at) .. " · in " .. eta, "accent")), { key = "when" }))
		end
		table.insert(kids, button("Resume now", "now=" .. stop, "now", "play"))
		if a.route_held then
			table.insert(kids, button("Cancel", "cancel=" .. stop, "cancel", "x"))
			table.insert(kids, more_menu("more", {
				{ id = "route_toggle=" .. p, label = "Route to…", icon = "swap" },
			}, "More actions"))
		else
			table.insert(kids, button("Route", "route_toggle=" .. p, "rt-toggle", "swap"))
			table.insert(kids, more_menu("more", {
				{ id = "cancel=" .. stop, label = "Cancel resume", icon = "x", danger = true },
			}, "More actions"))
		end
	elseif a.state == "limited" then
		table.insert(kids, button("Resume at reset", "arm=" .. stop, "arm", "clock", false, false, true))
		table.insert(kids, button("Route", "route_toggle=" .. p, "rt-toggle", "swap"))
		local menu_items = {
			{ id = "now=" .. stop, label = "Resume now", icon = "play" },
		}
		if a.route_held then
			table.insert(menu_items, "-")
			table.insert(menu_items, { id = "cancel=" .. stop, label = "Cancel hold", icon = "x", danger = true })
		end
		table.insert(kids, more_menu("more", menu_items, "More actions"))
	elseif a.route_held then
		table.insert(kids, button("Cancel", "cancel=" .. stop, "cancel", "x"))
		if is_failed_delegate(a) then
			table.insert(kids, button("Route", "route_toggle=" .. p, "rt-toggle", "swap"))
		end
	elseif is_failed_delegate(a) then
		table.insert(kids, button("Route", "route_toggle=" .. p, "rt-toggle", "swap"))
	end
	if #kids == 0 then
		return notes, nil
	end
	return notes, ui.node("row", { key = "acts", role = "session-actions", gap = "sm", align = "center" }, kids)
end

local function delegate_row(child, stale)
	local label = (child.model or child.provider or "Agent") .. " · " .. (child.delegate_label or child.name)
	return ui.node("row", {
		key = "a" .. tostring(child.pane),
		role = "delegate-row",
		gap = "sm",
		align = "center",
		actions = { click = "open=" .. tostring(child.pane) },
	}, {
		with(ui.badge(LABEL[child.state], if stale then "muted" else TONE[child.state]), { key = "status" }),
		with(ui.text(ui.span(label)), { key = "label", grow = 1 }),
	})
end

local function card_for(a, state)
	if a.nested then
		return nil
	end
	local p = tostring(a.pane)
	local stale = state.stale
	local card_id = "main.a" .. p
	local open_action = { click = "open=" .. p }

	local body = {}
	-- Clickable head node (outside action buttons so tapping buttons never jumps).
	table.insert(body, ui.node("row", {
		key = "head",
		role = "card-head-link",
		gap = "sm",
		align = "center",
		actions = open_action,
	}, {
		with(ui.text(ui.span(a.name, "strong")), { key = "title", grow = 1 }),
	}))

	local end_node_id: string? = nil
	-- Lead waiting/idle cards keep their Route entry inside a compact card-head ⋯ menu (zero extra row!).
	if not stale and not a.is_delegate and not a.moved and not a.route_held and not a.resume_at
		and not a.routing_to and not state.pending[p] and (a.state == "waiting_input" or a.state == "idle") then
		table.insert(body, more_menu("end", {
			{ id = "route_toggle=" .. p, label = "Route to…", icon = "swap" },
		}, "Session actions", "sm"))
		end_node_id = card_id .. ".end"
	end

	-- Dedicated status + meta clickable block so status words NEVER clip behind titles.
	local info_kids = {
		with(ui.text(status_spans(a, stale)), { key = "status" }),
	}
	local meta_parts = {}
	if type(a.model) == "string" and a.model ~= "" then
		table.insert(meta_parts, a.model)
	end
	local repo = repo_name(a.cwd)
	if repo then
		table.insert(meta_parts, repo)
	end
	if a.parked then
		table.insert(meta_parts, "parked")
	end
	local mline = metrics_line(a)
	if mline then
		table.insert(meta_parts, mline)
	end
	if #meta_parts > 0 then
		table.insert(info_kids, with(ui.text(ui.span(table.concat(meta_parts, " · "), "muted")), { key = "m" }))
	end
	if is_failed_delegate(a) then
		table.insert(info_kids, with(ui.text(ui.span(clip(a.last, MAX_LINE), "error")), { key = "l" }))
	end
	table.insert(body, ui.node("col", {
		key = "info",
		role = "card-info",
		gap = "xs",
		actions = open_action,
	}, info_kids))

	-- Action notes & single non-wrapping button row inside the card (no bubbling to open).
	if not stale then
		local notes, act_row = action_controls(a, state)
		for _, n in notes do
			table.insert(body, n)
		end
		if act_row then
			table.insert(body, act_row)
		end
	end

	-- Nested helpers live inside their parent card.
	if a.children and #a.children > 0 then
		local n = #a.children
		local count_label = if a.working and not stale then ("Waiting on " .. a.working)
			else (tostring(n) .. (if n == 1 then " helper" else " helpers"))
		table.insert(body, ui.node("rule", { key = "del-rule" }))
		table.insert(body, with(ui.text(ui.span(count_label, if a.working and not stale then "accent strong" else "muted")), { key = "del-count" }))
		local del_kids = {}
		for _, child in a.children do
			table.insert(del_kids, delegate_row(child, stale))
		end
		table.insert(body, ui.node("col", { key = "delegates", role = "delegate-list", gap = "xs" }, del_kids))
	end

	return ui.node("card", {
		key = "a" .. p,
		role = "card-" .. a.state,
		icon = ICON[a.state],
		tone = TONE[a.state],
		head = card_id .. ".head",
		["end"] = end_node_id,
	}, body)
end

local function legend()
	local icons = {}
	for _, st in { "waiting_input", "limited", "working", "idle" } do
		table.insert(icons, ui.node("row", { key = st, gap = "xs", align = "center" }, {
			ui.node("icon", { name = ICON[st] }), ui.text(ui.span(LABEL[st])),
		}))
	end
	table.insert(icons, ui.text(ui.span("⏰ Scheduled resume")))
	return ui.node("card", {
		key = "legend",
		role = "legend",
		head = "Legend",
		["end"] = "main.legend.end",
	}, {
		button("Hide", "legend=toggle", "end", nil, false, false, false, "sm", "quiet"),
		ui.text(ui.span("Tab marks", "strong")),
		ui.text(ui.span("● running · ◌ starting · ✓ done · ✗ failed · ■ stopped · ? lost · ↩ moved lead")),
		ui.text(ui.span("Session icons", "strong")),
		ui.node("row", { key = "icons", role = "legend-icons", gap = "sm", wrap = true }, icons),
	})
end

local function age(at)
	local seconds = os.time() - at
	if seconds <= 0 then return "now" end
	return (if seconds < 60 then seconds .. "s" else ago(at)) .. " ago"
end

local NOTE_ICON = { success = "check", warning = "warn", error = "x-circle", info = "info" }
local function status_notice(state, renaming)
	if state.stale then
		return ui.node("rule", {
			key = "stale-note",
			role = "manager-status",
			variant = "note",
			tone = "warning",
			icon = "warn",
			label = "Paused · open Tern on PC to refresh",
		})
	end
	local active_msgs = {}
	if renaming then table.insert(active_msgs, state.rename_status or BUSY.rename_tabs) end
	for _, a in state.agents do
		local pending = state.pending[tostring(a.pane)]
		if a.routing_to or (pending and pending.target) then
			local target = a.routing_to or (pending and pending.target)
			local detail = a.routing_status or ("Handing off to " .. (ROUTE_LABELS[target] or target) .. "…")
			table.insert(active_msgs, detail .. " (" .. clip(a.name, 26) .. ")")
		elseif pending then
			table.insert(active_msgs, BUSY[pending.op])
		end
	end
	if state.pending.clean_parked then table.insert(active_msgs, BUSY.clean_parked) end
	if state.pending.auto then table.insert(active_msgs, "Saving auto-resume…") end
	if state.pending.refresh then table.insert(active_msgs, BUSY.refresh) end
	if #active_msgs > 0 then
		return ui.node("rule", {
			key = "active-note",
			role = "manager-status",
			variant = "note",
			tone = "accent",
			icon = "clock",
			label = table.concat(active_msgs, " · "),
		})
	end
	local op = state.last_op
	if not op or type(op.at) ~= "number" or type(op.text) ~= "string" or os.time() - op.at > FEEDBACK_S then op = nil end
	local fb = state.feedback
	if fb and os.time() - fb.at <= FEEDBACK_S then
		local op_alert = op and (op.level == "error" or op.level == "warning")
		local fb_alert = fb.level == "error" or fb.level == "warning"
		if not op or (fb.at > op.at and (fb_alert or not op_alert)) then
			op = fb
		end
	end
	if op then
		local lvl = op.level or "info"
		local tone = if lvl == "info" then "muted" else lvl
		local detail = if (lvl == "error" or lvl == "warning") and type(op.body) == "string" and op.body ~= ""
			then ": " .. clip(op.body, MAX_LINE) else ""
		return ui.node("rule", {
			key = "feedback-note",
			role = "manager-status",
			variant = "note",
			tone = tone,
			icon = NOTE_ICON[lvl] or "info",
			label = op.text .. detail .. " · " .. age(op.at),
		})
	end
	return nil
end

local function route_sheet(state)
	local rp = state.route_pane
	if not rp or state.stale then
		return nil
	end
	local target_agent = nil
	for _, a in state.agents do
		if tostring(a.pane) == rp then
			target_agent = a
			break
		end
	end
	if not target_agent or not can_route(target_agent) then
		return nil
	end
	local opts = route_options(target_agent, state.quota)
	local body = {}
	if #opts == 0 then
		table.insert(body, ui.node("empty", {
			key = "none",
			icon = "slash-circle",
			title = "No eligible targets",
			text = "All other providers are currently at 100% quota.",
		}))
	else
		local items = {}
		for _, opt in opts do
			table.insert(items, ui.node("item", {
				key = opt.id,
				label = opt.label,
				detail = opt.detail,
				icon = opt.icon,
				tone = if opt.low then "warning" else nil,
				actions = { click = "route=" .. rp .. ":" .. opt.id },
			}))
		end
		table.insert(body, ui.node("list", { key = "targets" }, items))
	end
	table.insert(body, button("", "route_close=1", "end", "x", false, false, false, "sm", "quiet", "Close"))
	return ui.node("overlay", {
		key = "route-sheet",
		role = "route-sheet",
		side = "bottom",
		variant = "inset",
		size = "sm",
		modal = true,
		head = "Route " .. clip(target_agent.name, 28),
		icon = "swap",
		meta = if target_agent.provider then ("from " .. (PROVIDER_NAME[target_agent.provider] or target_agent.provider)) else nil,
		["end"] = "layer.route-sheet.end",
		actions = { outside = "route_close=1" },
	}, body)
end

local function view(state)
	local kids = {}
	local c = counts(state.agents)
	local pending = state.pending
	local refreshing = pending.refresh ~= nil
	local auto = if pending.auto then pending.auto.on else state.auto
	local renaming = state.renaming_tabs or pending.rename_tabs ~= nil

	-- Compact single-row header: title (+ subtle notable badges) and strictly 2 buttons + ⋯ menu.
	local head_left = { with(ui.text(ui.span("Sessions", "title")), { key = "title" }) }
	if state.stale then
		table.insert(head_left, with(ui.badge("Paused", "warning"), { key = "stale" }))
	elseif auto then
		table.insert(head_left, with(ui.badge("Auto", "accent"), { key = "auto" }))
	end
	local stale_reason = if state.stale then "Paused — open Tern on PC" else nil
	local menu_items = {
		{ id = "auto", label = "Auto-resume", checked = auto, icon = "clock", detail = "Resume quota-limited chats at reset", disabled = stale_reason },
		{ id = "rename_tabs", label = if renaming then (state.rename_status or BUSY.rename_tabs) else "Rename tabs", icon = "tag", disabled = stale_reason or renaming },
	}
	if state.parked_cleanable > 0 then
		local cleaning = pending.clean_parked ~= nil
		table.insert(menu_items, {
			id = "clean_parked",
			label = if cleaning then "Cleaning…" else ("Clean parked (" .. state.parked_cleanable .. ")"),
			icon = "trash",
			disabled = stale_reason or cleaning,
		})
	end
	table.insert(menu_items, "-")
	table.insert(menu_items, { id = "legend", label = "Show legend", checked = state.show_legend, icon = "info" })

	table.insert(kids, ui.node("row", { key = "header", role = "inbox-header", gap = "sm", align = "center", justify = "between" }, {
		ui.node("row", { key = "left", gap = "sm", align = "center", grow = 1 }, head_left),
		ui.node("row", { key = "hdr-btns", role = "header-actions", gap = "xs", align = "center", shrink = 0 }, {
			button(if refreshing then BUSY.refresh else "Refresh", "refresh=all", "ref", "repeat", refreshing),
			button("Usage", "usage=open", "go", "gauge", false, false, false, "md", "quiet"),
			more_menu("more", menu_items, "Session manager actions"),
		}),
	}))

	-- Crisp one-line live summary strip (no wrapper box).
	local summary = {}
	if c.waiting_input > 0 then
		table.insert(summary, ui.span(c.waiting_input .. " need you", "warning strong"))
	end
	if c.limited > 0 then
		table.insert(summary, ui.span((if #summary > 0 then " · " else "") .. c.limited .. " out of quota", "error strong"))
	end
	if c.working > 0 then
		table.insert(summary, ui.span((if #summary > 0 then " · " else "") .. c.working .. " working", "accent"))
	end
	if c.idle > 0 then
		table.insert(summary, ui.span((if #summary > 0 then " · " else "") .. c.idle .. " done", "muted"))
	end
	if #summary == 0 then
		table.insert(summary, ui.span("No agents running", "muted"))
	end
	if c.armed > 0 then
		table.insert(summary, ui.span(" · ⏰ " .. c.armed, "accent"))
	end
	table.insert(kids, ui.node("row", { key = "summary", role = "inbox-summary", gap = "sm", align = "center", justify = "between" }, {
		with(ui.text(summary), { key = "s", grow = 1 }),
	}))

	-- Compact quota strip (one row on 412px phone).
	local qstrip = quota_strip(state.quota)
	if qstrip then table.insert(kids, qstrip) end

	-- Notice banner only when stale, actively busy, or reporting recent feedback/error.
	local notice = status_notice(state, renaming)
	if notice then table.insert(kids, notice) end

	-- Sessions come right at the top (above the fold on phone!).
	local shown_cards = 0
	for _, a in state.agents do
		if not a.nested then
			local card = card_for(a, state)
			if card then
				table.insert(kids, card)
				shown_cards += 1
			end
		end
	end
	if shown_cards == 0 then
		table.insert(kids, ui.node("empty", {
			key = "empty",
			icon = "inbox",
			title = "No active sessions",
			text = if state.stale then "Open Tern on PC to refresh." else "Agents running in Tern appear here.",
		}))
	end

	if state.show_legend then
		table.insert(kids, legend())
	end

	local layer = route_sheet(state)
	return {
		main = ui.node("col", { gap = "sm" }, kids),
		layer = ui.col(if layer then { layer } else {}),
	}
end

tern.block.define("inbox", {
	font = "sans",
	init = function(cx, _args, _saved)
		local previous = running[cx.pane]
		if previous and previous.timer then
			previous.timer:cancel()
		end
		local state = {
			cx = cx, agents = {}, since = {}, pending = {}, show_legend = false,
			route_pane = nil, quota = read_quota(), stale = false, auto = false, timer = nil,
		}
		running[cx.pane] = state
		refresh(state, snapshot())
		if not state.stale and os.time() - state.at >= 5 then
			local req = { op = "refresh" }
			if request(cx, req, true) then state.opening = { id = req.id, at = os.time() } end
		end
		state.initial_stats = true
		poll(state)
		poll_session_stats()
		return state
	end,

	title = function(state)
		local c = counts(state.agents)
		local urgent = if state.stale then 0 else c.waiting_input + c.limited
		if urgent ~= shown_waiting and pcall(tern.fs.write, tern.plugin.data .. "/waiting", tostring(urgent)) then
			shown_waiting = urgent
		end
		return "htop" -- For the icon; window.luau names the tab.
	end,

	view = function(state, _cx)
		return view(state)
	end,

	key = function(state, key, cx)
		if key.ctrl or key.alt or key.meta then
			return false
		end
		local k = key.text or key.name
		if state.route_pane and (key.name == "escape" or k == "escape") then
			state.route_pane = nil
			return true
		end
		if k == "r" then
			trigger_refresh(state, cx)
			return true
		end
		local n = tonumber(k)
		if n and n >= 1 and n <= 9 and state.agents[n] then
			jump(state, state.agents[n].pane, cx, nil)
			return true
		end
		return false
	end,

	event = function(state, ev, cx)
		if ev.ev ~= "action" then
			return
		end
		local act, val = ev.act, ev.value
		-- Menu items pass their full id as ev.act (e.g. "cancel=4:acp:x") without splitting on "=".
		if type(act) == "string" and (val == nil or val == "") then
			local a, v = string.match(act, "^([^=]+)=(.*)$")
			if a then
				act, val = a, v
			end
		end
		if act == "open" and val then
			jump(state, val, cx, ev.window)
		elseif act == "usage" then
			open_usage(state, cx, ev.window)
		elseif act == "legend" then
			if ev.checked ~= nil then
				state.show_legend = ev.checked == true
			else
				state.show_legend = not state.show_legend
			end
			cx:render()
		elseif act == "refresh" then
			trigger_refresh(state, cx)
		elseif act == "route_close" then
			state.route_pane = nil
			cx:render()
		elseif state.stale then
			return
		elseif act == "route_toggle" and val then
			state.route_pane = if state.route_pane == val then nil else val
			cx:render()
		else
			local op = act
			local key = op
			local req = { op = op }
			if op == "route" and val then
				local pane, target = string.match(val, "^(%d+):([%w_%-]+)$")
				if not pane or not ROUTE_LABELS[target] then return end
				key, req.pane, req.target = pane, pane, target
			elseif (op == "arm" or op == "now" or op == "cancel" or op == "arm30") and val then
				local pane, token = tostring(val):match("^(%d+):(acp:.+)$")
				key = pane or tostring(val)
				req.pane, req.stop_token = key, token
				if op == "arm30" then
					op, req.op, req.seconds = "arm", "arm_in", 1800
				end
			elseif op == "auto" then
				req.on = if ev.checked ~= nil then (ev.checked == true) else (val == "1")
			elseif op == "rename_tabs" then
				if state.renaming_tabs or state.pending[key] then
					cx:toast("info", "Already renaming tabs…")
					return
				end
			elseif op ~= "clean_parked" then
				return
			end
			if state.pending[key] then return end
			if req.pane then
				local shown = false
				for _, a in state.agents do
					if tostring(a.pane) == key then
						shown = true
						local on_route = a.routing_to or a.route_held
						if (a.routing_to and op ~= "cancel") or a.state == "working" then return end
						if op ~= "route" and req.stop_token ~= a.stop_token and not (op == "cancel" and on_route) then return end
					end
				end
				if not shown and op ~= "cancel" then -- a click from before it was handed off
					state.feedback = { at = os.time(), level = "warning", text = "That chat moved or closed" }
					cx:render()
					return
				end
			end
			if request(cx, req) then
				state.pending[key] = {
					op = op, at = os.time(), id = req.id, on = req.on, target = req.target, count = state.parked_cleanable,
				}
				poll(state)
				if req.target then state.route_pane = nil end
				if op == "rename_tabs" then cx:toast("info", "Renaming agent tabs…") end
			else
				state.feedback = { at = os.time(), level = "error", text = "Couldn't reach the desktop half" }
			end
			cx:render()
		end
	end,
})
