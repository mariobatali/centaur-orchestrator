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
local ICON = { waiting_input = "bell", limited = "clock", working = "play", idle = "check", unknown = "terminal" }
local PROVIDER_ICON = {
	claude = "provider:anthropic",
	codex = "provider:openai",
	antigravity = "provider:google",
	stencil = "app-omp",
	omp = "app-omp",
	opencode = "terminal",
}
local PROVIDER_NAME = { codex = "Codex", claude = "Claude", antigravity = "Antigravity", stencil = "omp pass", omp = "OMP", opencode = "OpenCode" }

local REQUESTS = tern.plugin.data .. "/requests"
local QUOTA_FILE = tern.plugin.data .. "/../quota/kv.json"
local QUOTA_REFRESH_FILE = tern.plugin.data .. "/../quota/refresh-request"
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
	return clip(t, 96)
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
					if type(c.context_pct) == "number" then
						table.insert(parts, string.format("%d%% ctx", c.context_pct) .. (if ctx and win then " (" .. ctx .. " of " .. win .. ")" else ""))
					elseif ctx then
						table.insert(parts, ctx .. " ctx")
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
						table.insert(parts, ctx .. " ctx")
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
				table.insert(parts, "~" .. approx .. " ctx")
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

-- `whole`: leave out the windows of one model ("7d Opus"), as the others go on when it is out.
local function provider_worst(doc, id: string, now: number, whole: boolean?): (number?, string?, number?, string?)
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
			local skip = (id == "antigravity" and string.find(lbl, "Claude/GPT", 1, true) ~= nil)
				or (whole and string.find(lbl, "^%d+[hd] %S") ~= nil)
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

-- The bar under the thumb: how much of each quota is left, and one tap to the full page. Same order, icons, figure
-- and colours as Usage Limits (../limits). A provider that a heading in the list already calls out is left off.
local function quota_bar(doc, out, auto)
	if type(doc) ~= "table" then
		doc = {}
	end
	local called_out = {}
	for _, g in out do
		if g.provider then called_out[g.provider] = true end
	end
	local now = os.time()
	local cells, any_read = {}, false
	for _, id in { "claude", "codex", "antigravity", "stencil" } do
		local worst_used, worst_label, worst_reset, worst_pill = provider_worst(doc, id, now, true)
		any_read = any_read or worst_used ~= nil
		if worst_used ~= nil and not called_out[id] then
			if #cells == 0 then table.insert(cells, with(ui.text(ui.span("Left", "muted")), { key = "left", shrink = 0 })) end
			local pct_i = math.floor(worst_used * 100 + 0.5)
			local short_val = if worst_pill then worst_pill elseif pct_i >= 100 then "out" else (tostring(100 - pct_i) .. "%")
			local tip = PROVIDER_NAME[id] .. " " .. (if worst_pill then worst_pill else (worst_label or "") .. " " .. short_val .. (if pct_i >= 100 then "" else " left"))
			if worst_reset then
				tip = tip .. " · resets " .. when(worst_reset)
			end
			-- The icon stays calm: only the number carries the level.
			local val_tok = if worst_used >= 0.9 then "strong error mono" elseif worst_used >= 0.75 then "strong warning mono" else "strong mono"
			table.insert(cells, ui.node("row", {
				key = "q-" .. id,
				role = "quota-cell",
				gap = "sm",
				align = "center",
				title = tip,
				shrink = 0,
			}, {
				ui.node("icon", { key = "ic", name = (string.gsub(PROVIDER_ICON[id], ":", "-")) }), -- an avatar takes the colon form
				with(ui.text(ui.span(short_val, val_tok)), { key = "val", wrap = "none" }),
			}))
		end
	end
	if #cells == 0 and not any_read then
		table.insert(cells, ui.text(ui.span("No quota read yet", "muted")))
	end
	table.insert(cells, ui.node("row", { key = "gap", grow = 1 }))
	if auto then
		table.insert(cells, ui.node("icon", { key = "auto", name = "clock", tone = "accent", title = "Auto-resume is on" }))
	end
	-- The look every page gives a link to another one: its icon and its name.
	table.insert(cells, ui.node("row", { key = "go", gap = "sm", align = "center", shrink = 0 }, {
		ui.node("icon", { key = "ic", name = "gauge", tone = "muted" }),
		with(ui.text(ui.span("Limits")), { key = "label", wrap = "none" }),
	}))
	return ui.node("row", {
		key = "quota", role = "quota-bar", gap = "md", align = "center",
		min = { w = 1, h = "2.55lines" }, max = { w = 1 }, aria = "Open usage limits",
		actions = { click = "usage=open" },
	}, cells)
end

---------------------------------------------------------------------------
-- Agent snapshot & UI
---------------------------------------------------------------------------

-- The desktop half marks a failure `settled` once another helper of the same lead has done the work since.
local function is_failed_delegate(a): boolean
	return a.is_delegate == true and not a.settled and type(a.last) == "string" and string.match(a.last, "^%s*✗") ~= nil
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
					since = if st == "working" and type(a.working_since) == "number" then a.working_since else state.since[pane].t,
					quiet_since = if st == "working" and type(a.quiet_since) == "number" then a.quiet_since else nil,
					provider = a.provider,
					is_delegate = a.is_delegate == true,
					parent_pane = a.parent_pane,
					delegate_label = a.delegate_label,
					settled = a.settled == true,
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
	-- A failed helper needs the owner too: lift it to just under "Out of quota". Moved after the sort, not
	-- ranked inside it, because table.sort is unstable and would also shuffle sessions that tie.
	local top, failed, calm = {}, {}, {}
	for _, a in agents do
		table.insert(if RANK[a.state] <= RANK.limited then top elseif is_failed_delegate(a) then failed else calm, a)
	end
	agents = top
	for _, group in { failed, calm } do
		for _, a in group do table.insert(agents, a) end
	end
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
				if a.quiet_since then lead.quiet_helpers = (lead.quiet_helpers or 0) + 1 end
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
	if state.sheet and tonumber(state.sheet) then -- its chat closed, or became one line in its lead's menu
		local keep = false
		for _, a in state.agents do
			if tostring(a.pane) == state.sheet and not a.nested then keep = true end
		end
		if not keep then state.sheet = nil end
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
			-- A tab can close during refresh, after the pane check above.
			local ok, err = pcall(function() state.cx:render() end)
			if not ok then
				if not string.find(tostring(err), "pane instance was unmounted", 1, true) then error(err) end
				if running[state.cx.pane] == state then running[state.cx.pane] = nil end
				return
			end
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

-- The other pages in this repo. A page can't open a tab itself, so it leaves a file its plugin watches for.
local PAGES = {
	usage = { label = "Limits", icon = "gauge", program = "quota.usage", signal = "quota/open-usage" },
	history = { label = "History", icon = "chart", program = "history.usage", signal = "history/open" },
	downloads = { label = "Downloads", icon = "download", program = "saves.page", signal = "saves/show" },
	updates = { label = "Updates", icon = "package", program = "updates.page", signal = "updates/open" },
}
local function open_page(id, state, cx, window)
	local page = PAGES[id]
	for _, p in tern.pane.list() do
		if p.program == page.program then
			jump(state, p.pane, cx, window)
			return
		end
	end
	if pcall(tern.fs.write, tern.plugin.data .. "/../" .. page.signal, tostring(os.time())) then
		cx:toast("info", "Opening " .. page.label .. "…")
	else
		cx:toast("error", "Link the " .. page.label .. " plugin to open its page")
	end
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

local ROUTE_TARGETS = {
	{ id = "stencil", label = "omp pass", quota_id = "stencil", provider = "stencil", icon = "app-omp" },
	{ id = "claude", label = "Claude Code", quota_id = "claude", provider = "claude", icon = "provider-anthropic" },
	{ id = "codex", label = "Codex", quota_id = "codex", provider = "codex", icon = "provider-openai" },
	{ id = "agy", label = "agy", quota_id = "antigravity", provider = "antigravity", icon = "provider-google" },
}
-- Also the list of targets a Route click may name; anything else is refused.
local ROUTE_LABELS = {
	stencil = "omp pass",
	claude = "Claude Code",
	codex = "Codex",
	agy = "agy",
}

local function handoff_text(a, target)
	return (a and a.routing_status) or ("Handing off to " .. (ROUTE_LABELS[target] or PROVIDER_NAME[target] or target) .. "…")
end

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

local BUSY = {
	arm = "Scheduling…", now = "Sending continue…", cancel = "Cancelling…",
	refresh = "Refreshing…", clean_parked = "Cleaning parked…", rename_tabs = "Renaming tabs…",
}

-- Generous ergonomic thumb targets (~49.5px tall, ~48.5px wide icon squares). Lines and cells, because Tern takes no pixels.
local TAP_H = { h = "2.75lines" }
local TAP = { w = "6.2ch", h = TAP_H.h } -- tools without a box keep this touch area
local SLIM = { h = "2.1lines" } -- filled buttons
local FULL = { w = 1 } -- Tern shrinks a clickable row to its content; this keeps the whole line tappable
local DONE_SHOWN = 3

local function provider_avatar(a, stale)
	return ui.node("avatar", {
		key = "av",
		icon = PROVIDER_ICON[a.provider] or ICON[a.state] or "bot",
		size = "sm",
		status = if not stale and is_failed_delegate(a) then "error" else nil,
		title = PROVIDER_NAME[a.provider] or a.model or "Agent",
	})
end

local function stop_of(a): string
	local p = tostring(a.pane)
	return if a.stop_token then p .. ":" .. a.stop_token else p
end

local function handoff_target(a, state)
	local pending = state.pending[tostring(a.pane)]
	return a.routing_to or (pending and pending.target)
end

-- What the owner may do to a chat now. Rows, headings and the menu all read it, so they can't disagree.
local function abilities(a, state)
	local can = {}
	if state.stale or a.nested then return can end
	if handoff_target(a, state) or state.pending[tostring(a.pane)] then
		-- the alarm that comes back if the route fails
		can.cancel = a.routing_to ~= nil and a.resume_at ~= nil and not state.pending[tostring(a.pane)]
		return can
	end
	if a.state == "working" or a.moved then return can end -- every click would be refused
	can.now = a.resume_at ~= nil or a.state == "limited"
	can.arm = a.state == "limited" and not a.resume_at
	can.cancel = a.resume_at ~= nil or a.route_held == true
	can.route = can_route(a)
	return can
end

-- Chats grouped by what they need from the owner. Out-of-quota chats share a group when they come back together.
local function sections(state)
	local needs, working, done, out = {}, {}, {}, {}
	for _, a in state.agents do
		if a.nested then
			continue
		elseif a.state == "waiting_input" or is_failed_delegate(a) or a.route_held then
			table.insert(needs, a)
		elseif a.state == "limited" then
			local group
			for _, g in out do
				if g.provider == a.provider and (g.reset == a.reset or (g.reset and a.reset and math.abs(g.reset - a.reset) <= 120)) then
					group = g
				end
			end
			if not group then
				group = { provider = a.provider, reset = a.reset, list = {} }
				table.insert(out, group)
			end
			table.insert(group.list, a)
		elseif a.state == "working" or a.working or a.resume_at or handoff_target(a, state) then
			table.insert(working, a)
		else
			table.insert(done, a)
		end
	end
	for i, g in out do g.i = i end
	table.sort(out, function(x, y) -- back soonest first
		local rx, ry = x.reset or math.huge, y.reset or math.huge
		if rx ~= ry then return rx < ry end
		return x.i < y.i
	end)
	return { needs = needs, out = out, working = working, done = done }
end

local function done_limit(state, done): number
	return if state.all_done or #done <= DONE_SHOWN + 1 then #done else DONE_SHOWN
end

-- The chats on screen, top to bottom: what 1-9 open.
local function drawn(state)
	local s = sections(state)
	local list = {}
	for _, a in s.needs do table.insert(list, a) end
	for _, g in s.out do
		for _, a in g.list do table.insert(list, a) end
	end
	for _, a in s.working do table.insert(list, a) end
	for i = 1, done_limit(state, s.done) do table.insert(list, s.done[i]) end
	return list
end

-- The second line: what is going on with this chat, else where it runs.
local function sub_line(a, state)
	local pending = state.pending[tostring(a.pane)]
	local target = handoff_target(a, state)
	local spans, spin = {}, false
	local function say(text, style) table.insert(spans, ui.span(text, style)) end
	if not state.stale then
		if target then
			say(handoff_text(a, target), "strong accent")
			spin = true
		elseif pending then
			say(BUSY[pending.op], "strong accent")
			spin = true
		elseif a.moved then
			say("Moved to another chat", "muted")
		elseif a.route_held then
			say("Route unclear", "strong warning")
			if a.resume_at then say("  resume on hold", "muted") end
		elseif is_failed_delegate(a) then
			say("Failed", "strong error")
			local why = string.gsub(string.gsub(clip(a.last, MAX_LINE), "^%s*✗%s*", ""), "^failed:?%s*", "")
			if why ~= "" then say("  " .. why, "") end
		elseif a.settled and a.state ~= "waiting_input" and a.state ~= "limited" and not a.resume_at then
			say("Failed, another helper finished since", "muted")
		elseif a.state == "waiting_input" then
			say("Waiting for you", "strong warning")
		elseif a.resume_at then
			-- Its heading already names the time, so only a different one is worth saying.
			if a.state == "limited" and a.reset and math.abs(a.resume_at - a.reset) <= 300 then
				say("Will resume then", "strong accent")
			else
				say("Resumes " .. (if a.resume_estimated then "~" else "") .. when(a.resume_at), "strong accent mono")
			end
		elseif a.quiet_since then
			say("No new output for " .. ago(a.quiet_since), "strong warning")
		elseif a.quiet_helpers then
			say(a.quiet_helpers .. (if a.quiet_helpers == 1 then " quiet helper" else " quiet helpers"), "strong warning")
		elseif a.children and #a.children > 0 then
			-- Keep the roster in the menu. The list has room for one short task or a count.
			local total = #a.children
			local child = a.children[1]
			local name = child.delegate_label or child.name
			if total == 1 then
				say(if a.working then "1 of 1 helpers running" else "1 helper", if a.working then "strong" else "muted")
				if #name <= 20 then say("  " .. name, "muted") end
			elseif a.working then
				say(if a.working == total then total .. " helpers running" else a.working .. " of " .. total .. " helpers running", "strong")
			else
				say(total .. " helpers done", "muted")
			end
		end
	end
	if #spans == 0 then
		local parts = {}
		local repo = repo_name(a.cwd)
		if repo then table.insert(parts, repo) end
		if type(a.model) == "string" and a.model ~= "" then table.insert(parts, a.model) end
		if a.parked then table.insert(parts, "parked") end
		say(if #parts > 0 then table.concat(parts, " · ") else (PROVIDER_NAME[a.provider] or LABEL[a.state]), "muted")
	end
	local text = with(ui.text(spans), { key = "txt", grow = 1, wrap = if target or is_failed_delegate(a) then nil else "none" })
	return ui.node("row", { key = "sub", role = "ledger-sub", gap = "sm", align = "center" }, if spin then { ui.node("spinner", { key = "busy" }), text } else { text })
end

-- The title and status open the chat (including replying to waiting chats). Every row has the exact same two-column grid (content + right-aligned menu button).
local function chat_row(a, state)
	local p = tostring(a.pane)
	local waiting = not state.stale and a.state == "waiting_input"
		and not (a.moved or a.route_held or is_failed_delegate(a) or state.pending[p] or a.routing_to)
	local age_txt = if state.stale or a.quiet_since or a.state == "limited" or os.time() - a.since < 60 then "" else ago(a.since)
	-- Hierarchy: needs-you gets larger bold title, active rows get crisp bold, done stays calm muted.
	local name_style = if state.stale then "muted" elseif a.state == "waiting_input" or is_failed_delegate(a) or a.route_held then "title strong"
		elseif a.state == "idle" and not a.working and not a.resume_at and not handoff_target(a, state) then "muted" else "strong"
	local long_title = name_style ~= "muted" and #a.name > 30 and string.find(a.name, " ", 1, true) ~= nil
	return ui.node("row", { key = "a" .. p, role = "ledger-row", gap = "md", align = "center" }, {
		ui.node("row", {
			key = "open", role = "ledger-open", gap = "md", align = "center", grow = 1, basis = 0, min = TAP_H,
			title = a.name, aria = (if waiting then "Open to reply to " else "Open ") .. a.name,
			actions = { click = "open=" .. p },
		}, {
			provider_avatar(a, state.stale),
			ui.node("col", { key = "text", role = "ledger-text", grow = 1, basis = 0 }, {
				with(ui.text(ui.span(a.name, name_style)), { key = "title", role = "ledger-title", wrap = if long_title then nil else "none" }),
				sub_line(a, state),
			}),
			with(ui.text(ui.span(age_txt, "muted mono")), { key = "age", role = "ledger-age", shrink = 0, wrap = "none" }),
		}),
		ui.button("", {
			key = "more", role = "ledger-more", icon = "more", variant = "quiet", min = TAP, shrink = 0,
			title = "More for this chat", aria = "More for " .. a.name,
			actions = { click = "more=" .. p },
		}),
	})
end

local function row_divider(key)
	return ui.node("rule", { key = key, role = "ledger-div", max = { h = "0.55lines" } })
end

local function section_divider(key)
	return ui.node("rule", { key = key, role = "ledger-sec-div", max = { h = "1.1lines" } })
end

local function heading(key, spans, action)
	return ui.node("row", { key = key, role = "ledger-head", gap = "md", align = "center", justify = "between", min = if action then TAP_H else { h = "2.1lines" } }, {
		with(ui.text(spans), { key = "label", grow = 1, basis = 0 }),
		action,
	})
end

-- "Codex out until 5:42 PM   Resume both then": same row axis, right-aligned with the menu rail below.
local function out_heading(g, i, state)
	local tokens, busy = {}, false
	for _, a in g.list do
		if abilities(a, state).arm then table.insert(tokens, stop_of(a)) end
		local pending = state.pending[tostring(a.pane)]
		busy = busy or (pending ~= nil and pending.op == "arm")
	end
	local spans = { ui.span(PROVIDER_NAME[g.provider] or "Quota", "title strong"), ui.span(" out", "strong error") }
	if g.reset then
		table.insert(spans, ui.span(" until ", "muted"))
		table.insert(spans, ui.span(when(g.reset), "strong mono"))
	else
		table.insert(spans, ui.span(", return time unknown", "muted"))
	end
	local action = nil
	if #tokens > 0 and not busy then
		local all = if #tokens == 1 then (if #g.list > 1 then "Resume 1" else "Resume") elseif #tokens == 2 and #g.list == 2 then "Resume both" elseif #tokens == #g.list then "Resume all" else "Resume " .. #tokens
		action = ui.button(all .. (if g.reset then " then" else " when back"), {
			key = "arm", role = "ledger-act", icon = "clock", variant = "default", min = SLIM, shrink = 0,
			title = "Send “continue” once the quota is back",
			actions = { click = if #tokens == 1 then "arm=" .. tokens[1] else "arm_all=" .. table.concat(tokens, " ") },
		})
	end
	return heading("h-out" .. i, spans, action), action ~= nil
end

local function sheet_note(key, text, style)
	return with(ui.text(ui.span(text, style or "muted")), { key = key, role = "sheet-note" })
end

-- One line in a menu, 44px tall, with an optional quiet second line.
local function menu_row(key, icon, label, detail, click, tone, off, note)
	local name = with(ui.text(ui.span(label, if off then "dim" elseif tone == "error" then "error" else "")), { key = "label", grow = 1, wrap = "none" })
	if note then name = ui.node("col", { key = "text", grow = 1, basis = 0 }, { name, sheet_note("note", note) }) end
	return ui.node("row", {
		key = key, role = "sheet-row", gap = "md", align = "center", min = { w = 1, h = TAP_H.h }, max = FULL,
		title = if type(off) == "string" then off else nil,
		actions = if off then nil else { click = click },
	}, {
		ui.node("icon", { key = "ic", name = icon, tone = if off then "muted" else tone }),
		name,
		if detail then with(ui.text(ui.span(detail, "muted mono")), { key = "detail", shrink = 0, wrap = "none" }) else nil,
	})
end

-- Everything rare about one chat: its numbers, what can be done to it, where it can go, its helpers.
local function chat_sheet(a, state)
	local p, stop, can = tostring(a.pane), stop_of(a), abilities(a, state)
	local body = {}
	local facts = {}
	if type(a.model) == "string" and a.model ~= "" then table.insert(facts, a.model) end
	local repo = repo_name(a.cwd)
	if repo then table.insert(facts, repo) end
	local mline = metrics_line(a)
	if mline then
		table.insert(facts, (string.gsub(string.gsub(mline .. " ", " ctx ", " context "), " tok ", " tokens "):gsub("%s+$", "")))
	end
	if #a.name > 34 then table.insert(body, sheet_note("name", a.name, "strong")) end
	if #facts > 0 then table.insert(body, sheet_note("facts", table.concat(facts, " · "), "muted mono")) end
	if a.is_delegate then
		for _, lead in state.agents do
			if lead.pane == a.parent_pane then table.insert(body, sheet_note("lead", "Helper of " .. lead.name)) end
		end
	end
	-- The row cuts these at one line; here they are whole.
	local target = handoff_target(a, state)
	if target and not state.stale then
		table.insert(body, sheet_note("why", handoff_text(a, target), "accent"))
	elseif is_failed_delegate(a) then
		table.insert(body, sheet_note("why", clip(a.last, MAX_LINE), "error"))
	elseif a.moved then
		table.insert(body, sheet_note("why", "Moved to another chat. Type in its tab to use it anyway."))
	elseif a.route_held then
		table.insert(body, sheet_note("why", "Route unclear: a new chat may have opened. Look for its tab before you resume here." ..
			(if a.resume_at then " Resume " .. when(a.resume_at) .. " is on hold." else ""), "warning"))
	elseif a.quiet_since and not state.stale then
		table.insert(body, sheet_note("why", "Tern still reports Working. A background job may still be running. Open the tab to check.", "warning"))
	end
	local has_notes = #body > 0
	local added_action_div = false
	local function before_action()
		if has_notes and not added_action_div then
			table.insert(body, ui.node("rule", { key = "sdiv-act", role = "sheet-div", max = { h = "0.5lines" } }))
			added_action_div = true
		end
	end
	if can.arm then
		before_action()
		table.insert(body, menu_row("arm", "clock", "Resume when quota is back", if a.reset then when(a.reset) else nil, "arm=" .. stop))
	end
	if can.now then
		before_action()
		table.insert(body, menu_row("now", "play", "Resume now", nil, "now=" .. stop))
	end
	if can.cancel then
		before_action()
		table.insert(body, menu_row("cancel", "x", if a.resume_at then "Cancel resume" else "Cancel hold", if a.resume_at then when(a.resume_at) else nil, "cancel=" .. stop, "error"))
	end
	if can.route then
		local opts = route_options(a, state.quota)
		if #opts == 0 then
			table.insert(body, sheet_note("none", "No other provider has quota left to route to."))
		end
		if #opts > 0 then before_action() end
		for _, opt in opts do
			table.insert(body, menu_row("to-" .. opt.id, opt.icon, "Route to " .. opt.label, opt.detail, "route=" .. p .. ":" .. opt.id, if opt.low then "warning" else nil))
		end
	end
	if a.children and #a.children > 0 and #body > 0 then
		table.insert(body, ui.node("rule", { key = "sdiv-kids", role = "sheet-div", max = { h = "0.5lines" } }))
	end
	for _, c in a.children or {} do
		local detail = if c.quiet_since and not state.stale then "Quiet for " .. ago(c.quiet_since) elseif c.settled then "failed" else c.model or c.provider
		table.insert(body, menu_row("c" .. tostring(c.pane), if c.state == "working" and not state.stale then "activity" elseif c.settled then "x" else "check",
			c.delegate_label or c.name, detail, "open=" .. tostring(c.pane), if c.state == "working" then "accent" else "muted"))
	end
	if #body == 0 then table.insert(body, sheet_note("none", "Nothing to do here. Tap the chat to open it.")) end
	return if #a.name > 34 then "Chat actions" else a.name, body
end

local function age(at)
	local seconds = os.time() - at
	if seconds <= 0 then return "now" end
	return (if seconds < 60 then seconds .. "s" else ago(at)) .. " ago"
end

local function app_sheet(state, auto, renaming, armed)
	local off = if state.stale then "Paused — open Tern on PC" else nil
	local body = {
		menu_row("auto", "clock", "Auto-resume", if auto then "On" else "Off", if auto then "auto=0" else "auto=1", if auto then "accent" else nil, off,
			if armed > 0 then armed .. (if armed == 1 then " chat" else " chats") .. " set to resume" else "Continues chats when quota is back"),
		menu_row("rename_tabs", "tag", if renaming then (state.rename_status or BUSY.rename_tabs) else "Rename tabs", nil, "rename_tabs=1", nil, off or renaming),
	}
	if state.parked_cleanable > 0 then
		local cleaning = state.pending.clean_parked ~= nil
		table.insert(body, menu_row("clean_parked", "trash", if cleaning then "Cleaning…" else "Clean parked", tostring(state.parked_cleanable), "clean_parked=1", nil, off or cleaning))
	end
	for _, id in { "usage", "history", "downloads", "updates" } do
		table.insert(body, menu_row(id, PAGES[id].icon, PAGES[id].label, nil, id .. "=open"))
	end
	table.insert(body, menu_row("legend", "info", "What the tab marks mean", nil, "legend=toggle"))
	if state.at and not state.stale then table.insert(body, sheet_note("updated", "Updated " .. age(state.at))) end
	return "All chats", body
end

local function legend_sheet()
	local body = {}
	for _, m in { { "●", "running" }, { "◌", "starting" }, { "✓", "done" }, { "✗", "failed" }, { "■", "stopped" }, { "?", "lost" }, { "↩", "its lead moved to another chat" } } do
		table.insert(body, ui.node("row", { key = m[2], role = "legend-row", gap = "md", align = "center" }, {
			with(ui.text(ui.span(m[1], "strong")), { key = "mark", min = { w = "2ch" } }),
			with(ui.text(ui.span(m[2])), { key = "label", grow = 1 }),
		}))
	end
	table.insert(body, sheet_note("keys", "Keys: 1–9 open the chats from the top, R refreshes."))
	return "Tab marks", body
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
	local listed = {}
	for _, a in state.agents do
		local pane = tostring(a.pane)
		local pending = state.pending[pane]
		local target = a.routing_to or (pending and pending.target)
		listed[pane] = true
		if target then
			if a.nested then -- it has no row of its own; a row says it itself
				table.insert(active_msgs, handoff_text(a, target) .. " (" .. clip(a.name, 26) .. ")")
			end
		elseif pending and a.nested then
			table.insert(active_msgs, BUSY[pending.op])
		end
	end
	for pane, pending in state.pending do
		if pending.target and not listed[pane] then -- its tab closed before the desktop answered
			table.insert(active_msgs, handoff_text(nil, pending.target))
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

-- One menu, opened beside the control that asked for it.
local function sheet(state, auto, renaming)
	local which = state.sheet
	if not which then return nil end
	local title, body, anchor
	if which == "app" then
		title, body = app_sheet(state, auto, renaming, counts(state.agents).armed)
		anchor = "main.header.tools.more"
	elseif which == "legend" then
		title, body = legend_sheet()
		anchor = "main.header.tools.more"
	else
		for _, a in drawn(state) do
			if tostring(a.pane) == which then
				title, body = chat_sheet(a, state)
				anchor = "main.list.a" .. which .. ".more"
			end
		end
	end
	if not title then return nil end
	-- Tern pads a popup's title but not its body, so the body brings its own edges to line up with it.
	local edge = { w = "1.2ch" }
	body = { ui.node("row", { key = "inset" }, {
		ui.node("spacer", { key = "in-left", size = "none", min = edge, max = edge }),
		ui.node("col", { key = "body", role = "sheet-body", grow = 1, basis = 0 }, body),
		ui.node("spacer", { key = "in-right", size = "none", min = edge, max = edge }),
	}) }
	table.insert(body, ui.button("", {
		key = "end", icon = "x", variant = "quiet", min = TAP, title = "Close", aria = "Close", actions = { click = "close=1" },
	}))
	return ui.node("overlay", {
		key = "sheet",
		role = "sheet",
		anchor = { node = anchor, side = "below" },
		size = "sm",
		modal = true,
		head = title,
		["end"] = "layer.sheet.end",
		actions = { outside = "close=1" },
	}, body)
end

local function view(state)
	local s = sections(state)
	local pending = state.pending
	local refreshing = pending.refresh ~= nil
	local auto = if pending.auto then pending.auto.on else state.auto
	local renaming = state.renaming_tabs or pending.rename_tabs ~= nil

	-- The headline is the answer to "does anything need me?", and the heading of the chats right under it.
	local n = #s.needs
	local headline = if state.stale then ui.span("Paused", "title strong warning")
		elseif n > 0 then ui.span(n .. (if n == 1 then " needs you" else " need you"), "title strong warning")
		elseif #state.agents == 0 then ui.span("Sessions", "title strong")
		else ui.span("Nothing needs you", "title strong")
	local kids = {
		ui.node("row", { key = "header", role = "ledger-top", gap = "sm", align = "center", justify = "between", min = TAP_H }, {
			with(ui.text(headline), { key = "title", grow = 1, wrap = "none" }),
			ui.node("row", { key = "tools", gap = "sm", align = "center", shrink = 0 }, {
				ui.button("", {
					key = "ref", icon = "repeat", variant = "quiet", min = TAP, busy = refreshing, disabled = refreshing,
					title = if refreshing then BUSY.refresh else "Refresh", aria = if refreshing then BUSY.refresh else "Refresh",
					actions = { click = "refresh=all" },
				}),
				ui.button("", { key = "more", icon = "more", variant = "quiet", min = TAP, title = "More", aria = "More for all chats", actions = { click = "more=app" } }),
			}),
		}),
	}
	local notice = status_notice(state, renaming)
	if notice then table.insert(kids, notice) end

	local list = {}
	local divs = 0
	local function group(agents, head, has_button)
		if head then
			if #list > 0 then
				divs += 1
				table.insert(list, section_divider("sec" .. divs))
				if has_button then
					table.insert(list, ui.node("spacer", { key = "secpad" .. divs, size = "xs" }))
				end
			end
			table.insert(list, head)
			-- Without the PC's CSS its button would touch the first row's.
			if has_button then
				table.insert(list, ui.node("spacer", { key = "headpad-" .. tostring(agents[1].pane), size = "md" }))
			end
		end
		for idx, a in agents do
			if idx > 1 then
				table.insert(list, row_divider("div-" .. tostring(a.pane)))
			end
			table.insert(list, chat_row(a, state))
		end
	end
	local function plain(key, label, count)
		return heading(key, { ui.span(label, "title strong"), ui.span("  " .. count, "strong muted mono") })
	end
	if n > 0 then group(s.needs, if state.stale then plain("h-needs", "Needs you", n) else nil) end
	for i, g in s.out do group(g.list, out_heading(g, i, state)) end
	if #s.working > 0 then group(s.working, plain("h-working", "Working", #s.working)) end
	if #s.done > 0 then
		local shown = done_limit(state, s.done)
		group(table.move(s.done, 1, shown, 1, {}), plain("h-done", "Done", #s.done))
		if #s.done > DONE_SHOWN + 1 then
			table.insert(list, row_divider("div-fold"))
			table.insert(list, ui.node("row", { key = "fold-row", role = "ledger-action-bar", align = "center" }, {
				ui.button(if state.all_done then "Show fewer" else (#s.done - shown) .. " more done", {
					key = "fold", role = "ledger-fold", icon = if state.all_done then "chev-up" else "chev",
					variant = "quiet", min = TAP_H,
					actions = { click = "done=toggle" },
				}),
			}))
		end
	end
	if #list > 0 then
		table.insert(kids, ui.node("col", { key = "list", role = "ledger" }, list))
	else
		table.insert(kids, ui.node("empty", {
			key = "empty",
			icon = "inbox",
			title = "No active sessions",
			text = if state.stale then "Open Tern on PC to refresh." else "Agents running in Tern appear here.",
		}))
	end

	local open = sheet(state, auto, renaming)
	return {
		main = ui.node("col", {}, kids),
		dock = ui.col({ quota_bar(state.quota, s.out, auto) }),
		layer = ui.col(if open then { open } else {}),
	}
end

-- One request to the desktop half, for the turn the click was drawn for.
local function submit(state, op, val, ev, cx)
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
		if op ~= "auto" then state.sheet = nil end
		if op == "rename_tabs" then cx:toast("info", "Renaming agent tabs…") end
	else
		state.feedback = { at = os.time(), level = "error", text = "Couldn't reach the desktop half" }
	end
	cx:render()
end

tern.block.define("inbox", {
	font = "sans",
	init = function(cx, _args, _saved)
		local previous = running[cx.pane]
		if previous and previous.timer then
			previous.timer:cancel()
		end
		local state = {
			cx = cx, agents = {}, since = {}, pending = {}, all_done = false,
			sheet = nil, quota = read_quota(), stale = false, auto = false, timer = nil,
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
		if state.sheet and (key.name == "escape" or k == "escape") then
			state.sheet = nil
			return true
		end
		if k == "r" then
			trigger_refresh(state, cx)
			return true
		end
		local n = tonumber(k)
		local a = if n and n >= 1 and n <= 9 then drawn(state)[n] else nil
		if a then
			jump(state, a.pane, cx, nil)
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
			state.sheet = nil
			jump(state, val, cx, ev.window)
			cx:render()
		elseif PAGES[act] then
			state.sheet = nil
			open_page(act, state, cx, ev.window)
			cx:render()
		elseif act == "legend" then
			state.sheet = if state.sheet == "legend" then nil else "legend"
			cx:render()
		elseif act == "refresh" then
			trigger_refresh(state, cx)
		elseif act == "close" then
			state.sheet = nil
			cx:render()
		elseif act == "more" and val then
			state.sheet = if state.sheet == val then nil else val
			cx:render()
		elseif act == "done" then
			state.all_done = not state.all_done
			cx:render()
		elseif state.stale then
			return
		elseif act == "arm_all" and val then -- one request per chat, exactly as if each were tapped
			for stop in string.gmatch(val, "%S+") do
				submit(state, "arm", stop, ev, cx)
			end
		else
			submit(state, act, val, ev, cx)
		end
	end,
})
