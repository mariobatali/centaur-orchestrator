-- Session Manager, window half (runs in the desktop Tern window).
--
-- Only a window half can read live agent state (`cx.agents:list()`) and send
-- messages to agents (`cx.agents:ask`), while the host half renders the
-- Sessions block (desktop + phone). So:
--   * this half publishes a live snapshot to `tern.kv` ("agents");
--   * the host block and other clients write requests into `<data>/requests/`;
--   * this half owns the resume schedule (`<data>/resume.json`) and, once a
--     scheduled/armed agent's quota resets (or timer fires), sends "continue".
--
-- Reset times come from the AI Quota plugin (`plugin-data/quota/kv.json`) or
-- the error text (see limits.luau).

local limits = require("./limits")

local HEARTBEAT_MS = 60000
local QUIET_S = 10 * 60
local RESUME_COOLDOWN_S = 30
local MAX_TEXT = 280
local RESUME_TEXT = "continue"
local RESET_SLACK_S = 90 -- wait past the reset before sending "continue"
local UNKNOWN_RETRY_S = 30 * 60 -- retry interval if reset time is unknown
local RETRY_S = 30 -- input not ready: retry this often...
local GIVE_UP_S = 30 * 60 -- ...for at most this long past due time
local ROUTE_TIMEOUT_MS = 180000
-- How long a route we lost sight of may still open a new chat. `tern-orch reroute` can take about 30 min
-- when every step runs into its own time limit: 16 for the note, 13 around it. Only time Tern is running counts.
local ROUTE_GRACE_S = 40 * 60

local DATA = tern.plugin.data
local REQUESTS = DATA .. "/requests"
local REQUEST_OPEN = DATA .. "/open-request"
local SCHEDULE_FILE = DATA .. "/resume.json"
local REROUTE_FILE = DATA .. "/reroutes.json"
local QUOTA_FILE = DATA .. "/../quota/kv.json"
local QUOTA_REFRESH_FILE = DATA .. "/../quota/refresh-request"
local QUOTA_OPEN_FILE = DATA .. "/../quota/open-usage"
-- tern-orchestrator's record of each delegate tab. Its lead decides what happens after a failure.
-- REPO_ROOT is centaur-orchestrator (`tern-plugins/sessions` -> up 2); WORKSPACE is its parent (up 3).
local PLUGIN_DIR = string.gsub(tern.plugin.dir, "\\", "/")
local REPO_ROOT = string.match(PLUGIN_DIR, "^(.+)/[^/]+/[^/]+$") or ""
local WORKSPACE = string.match(PLUGIN_DIR, "^(.+)/[^/]+/[^/]+/[^/]+$") or ""
local DELEGATE_STATE = REPO_ROOT .. "/tern-orchestrator/.state"
local DELEGATE_PANES = DELEGATE_STATE .. "/panes/"
local DELEGATE_JOBS = DELEGATE_STATE .. "/jobs/"
local DELEGATE_MOVED = DELEGATE_STATE .. "/moved/"
local LEGACY_DELEGATE_PANES = WORKSPACE .. "/tern_orchestrator/.state/panes/"
local LEGACY_DELEGATE_MOVED = WORKSPACE .. "/tern_orchestrator/.state/moved/"

local function is_delegate_pane(key: string): boolean
	return tern.fs.exists(DELEGATE_PANES .. key .. ".json")
		or tern.fs.exists(LEGACY_DELEGATE_PANES .. key .. ".json")
end

local function read_state_doc(key: string, dirs: { string }, limit: number): any
	for _, dir in dirs do
		local path = dir .. key .. ".json"
		if tern.fs.exists(path) then
			local ok, text = pcall(tern.fs.read, path, limit)
			if ok then
				local okj, doc = pcall(tern.json.decode, text)
				if okj and type(doc) == "table" then
					return doc
				end
			end
		end
	end
	return nil
end

local function read_moved_doc(key: string): any
	return read_state_doc(key, { DELEGATE_MOVED, LEGACY_DELEGATE_MOVED }, 64 * 1024)
end

local in_tick = false
local tick_moved: { [number]: number } = {}

local function follow_moved_pane(pane: number): number
	if in_tick and tick_moved[pane] ~= nil then
		return tick_moved[pane]
	end
	local cur = pane
	local path: { number } = {}
	local seen: { [number]: boolean } = {}
	for _ = 1, 20 do
		if in_tick and tick_moved[cur] ~= nil then
			cur = tick_moved[cur]
			break
		end
		if seen[cur] then
			break
		end
		seen[cur] = true
		table.insert(path, cur)
		local doc = read_moved_doc(tostring(cur))
		if type(doc) ~= "table" or type(doc.to) ~= "number" or doc.to == cur then
			break
		end
		cur = doc.to
	end
	if in_tick then
		for _, p in path do
			tick_moved[p] = cur
		end
	end
	return cur
end

local function moved_mark(doc: any): string
	return if type(doc) == "table" then tostring(doc.to) .. ":" .. tostring(doc.at) else ""
end

-- True when this lead pane was handed off to another pane that is still live.
local function is_moved_pane(pane: number, live_panes: { [number]: boolean }): boolean
	local doc = read_moved_doc(tostring(pane))
	return type(doc) == "table"
		and type(doc.to) == "number"
		and doc.to ~= pane
		and live_panes[doc.to] == true
end

-- Parked old leads and freshly handed-off leads are archived, not active sessions.
-- Delegates (even parked cards) and any working pane stay visible.
local function is_superseded(
	pane: number,
	state: string,
	is_delegate: boolean,
	parked: boolean,
	live_panes: { [number]: boolean }
): boolean
	if state == "working" or is_delegate then
		return false
	end
	return parked or is_moved_pane(pane, live_panes)
end

local renaming_tabs = false
local rename_status_path: string? = nil
local routing_panes: { [string]: { target: string, token: number, status_file: string? } } = {}
local route_seq = 0
type Level = "success" | "info" | "warning" | "error"
type Outcome = { text: string, body: string?, level: Level, at: number, id: string? }
local last_op: Outcome? = nil
local DONE_ID_KEEP_S = 60
local done_ids: { [string]: number } = {}

local recent_resumes: { [string]: { msg: string?, at: number } } = {}
local last_refresh_id: string? = nil
local status_sig = ""
local status_rev = 0
local last_write = 0
local last_quota_refresh_req = 0

-- Manual arming by default (`auto = false`).
-- items: { [pane_key] = { at = number, armed = number, estimated = boolean?, auto = boolean?, tries_after = number?, msg = string? } }
-- handled: { [pane_key] = { msg = string, at = number } }, the stop auto-continue is finished with,
-- because it was resumed or cancelled. Forgotten once the chat has moved on.
local HANDLED_KEEP_S = 8 * 24 * 3600 -- longer than the longest quota window
-- routes: { [pane_key] = { target, at, left = number, msg = string?, item = the paused alarm?, ... } }, a chat being
-- moved to another lead. Its alarm waits in `item`, where nothing can send it, until we know which chat has the
-- turn. Without an entry in `routing_panes` its process is out of sight: it was killed, or Tern restarted.
--   held: can't be decided, so the owner has to. over: it didn't land and the alarm is back, but it still might.
--   before: the held or over route this one was started from. It is still open if this one fails.
-- After a route starts, "continue" goes to the old chat only with proof that no new chat has the turn, or when
-- the owner decides.
local schedule = { auto = false, items = {}, handled = {}, routes = {} }

local function str(v: any): string?
	if type(v) == "string" and v ~= "" then
		return v
	end
	return nil
end

local function utf8_cut(s: string, n: number): string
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

local function one_line(s: string?): string?
	if not s then
		return nil
	end
	local flat = string.gsub(s, "%s+", " ")
	flat = string.gsub(flat, "^ ", "")
	return utf8_cut(flat, MAX_TEXT)
end

local function short_writer(label: string?): string?
	local s = str(label)
	if not s then
		return nil
	end
	s = string.match(s, "^%s*(.-)%s*$") or ""
	if s == "" then
		return nil
	end
	if s == "deterministic" then
		return "deterministic"
	end
	if string.sub(s, 1, 8) == "glimmer:" then
		local effort = string.match(s, "%(([^()]+)%)$")
		return if effort and effort ~= "" then "Glimmer (" .. effort .. ")" else "Glimmer"
	end
	local oc = string.match(s, "^opencode:%s*(.-)%s*$")
	if oc then
		local model = if string.sub(oc, -1) == "/" then "" else (string.match(oc, "([^/]+)$") or oc)
		return if model ~= "" then model .. " (OpenCode)" else "OpenCode"
	end
	local st = string.match(s, "^stencil:%s*(.-)%s*$")
	if st then
		local model = if string.sub(st, -1) == "/" then "" else (string.match(st, "([^/]+)$") or st)
		return if model ~= "" then model .. " (omp pass)" else "omp pass"
	end
	local _, rest = string.match(s, "^([^:]+):%s*(.-)%s*$")
	if rest then
		return if rest ~= "" then rest else nil
	end
	return s
end

local function read_op_status(path: string?): string?
	if not path or path == "" then
		return nil
	end
	local ok, text = pcall(tern.fs.read, path, 4096)
	if not ok then
		return nil
	end
	local okj, doc = pcall(tern.json.decode, text)
	if okj and type(doc) == "table" then
		local trimmed = str(string.match(str(doc.text) or "", "^%s*(.-)%s*$"))
		return one_line(trimmed)
	end
	return nil
end

local function record(level: Level, text: string, id: string?, body: string?)
	local now = os.time()
	last_op = { level = level, text = text, at = now, id = id, body = one_line(str(body)) }
	if id then
		done_ids[id] = now
	end
end

---------------------------------------------------------------------------
-- Schedule persistence (this half is the only writer of resume.json)
---------------------------------------------------------------------------

local function load_schedule()
	local ok, text = pcall(tern.fs.read, SCHEDULE_FILE, 256 * 1024)
	if not ok then
		return
	end
	local okj, doc = pcall(tern.json.decode, text)
	if okj and type(doc) == "table" then
		schedule.auto = doc.auto == true
		for key, it in if type(doc.items) == "table" then doc.items else {} do
			if type(it) == "table" and type(it.auto) == "boolean" then -- older files don't say who armed it
				schedule.items[key] = it
			end
		end
		for key, done in if type(doc.handled) == "table" then doc.handled else {} do
			if type(done) == "table" and os.time() - (tonumber(done.at) or 0) < HANDLED_KEEP_S then
				schedule.handled[key] = done
			end
		end
		for key, r in if type(doc.routes) == "table" then doc.routes else {} do
			if type(r) == "table" and type(r.target) == "string" and type(r.left) == "number"
				and type(r.status) == "string" and (r.item == nil or type(r.item) == "table" and type(r.item.at) == "number")
				and os.time() - (tonumber(r.at) or 0) < HANDLED_KEEP_S then
				schedule.routes[key] = r
			end
		end
	end
end

-- Status files of routes we have an answer for. Each is the evidence a restart would need, so it goes only
-- once that answer is on disk.
local spent_status: { string } = {}

local function save_schedule(): boolean
	local ok = (pcall(function() tern.fs.write(SCHEDULE_FILE, tern.json.encode(schedule)) end))
	if ok then
		for _, path in spent_status do pcall(tern.fs.remove, path) end
		table.clear(spent_status)
	end
	return ok
end

load_schedule()
---------------------------------------------------------------------------
-- Rerouted delegate -> originating lead wake persistence
---------------------------------------------------------------------------

local REROUTE_KEEP_S = 24 * 3600
local reroutes: { [string]: any } = {}

local function load_reroutes()
	local ok, text = pcall(tern.fs.read, REROUTE_FILE, 256 * 1024)
	if not ok then
		return
	end
	local okj, doc = pcall(tern.json.decode, text)
	if okj and type(doc) == "table" then
		local now = os.time()
		for k, it in doc do
			if type(it) == "table" and type(it.delegate_id) == "string" and type(it.turn) == "number"
				and type(it.parent_pane) == "number" and now - (tonumber(it.at) or 0) < REROUTE_KEEP_S then
				reroutes[k] = it
			end
		end
	end
end

local function save_reroutes()
	pcall(tern.fs.write, REROUTE_FILE, tern.json.encode(reroutes))
end

local function watch_reroute(doc: any)
	if type(doc) ~= "table" or doc.kind ~= "delegate" then
		return
	end
	local did, turn, parent = str(doc.delegate_id), tonumber(doc.turn), tonumber(doc.parent_pane)
	if not did or not turn or not parent then
		return
	end
	reroutes[did .. ":" .. tostring(turn)] = {
		delegate_id = did,
		turn = turn,
		parent_pane = parent,
		from = str(doc.from) or "previous",
		to = str(doc.to) or "fallback",
		model = str(doc.model) or "",
		at = os.time(),
	}
	save_reroutes()
end

load_reroutes()

---------------------------------------------------------------------------
-- Provider and model names
---------------------------------------------------------------------------

local function provider_from_text(s: string): string?
	if string.find(s, "stencil", 1, true) or string.find(s, "omp pass", 1, true) then
		return "stencil"
	end
	if string.find(s, "opencode", 1, true) then
		return "opencode"
	end
	if string.find(s, "llama.cpp", 1, true) or string.find(s, "glimmer", 1, true) then
		return "glimmer"
	end
	if string.find(s, "codex", 1, true) or string.find(s, "gpt", 1, true) or string.find(s, "astra", 1, true) then
		return "codex"
	end
	if string.find(s, "gemini", 1, true) or string.find(s, "agy", 1, true) or string.find(s, "neon", 1, true)
		or string.find(s, "hydrogen", 1, true) or string.find(s, "carbon", 1, true) or string.find(s, "helium", 1, true)
	then
		return "antigravity"
	end
	if string.find(s, "claude", 1, true) or string.find(s, "opus", 1, true) or string.find(s, "sonnet", 1, true)
		or string.find(s, "haiku", 1, true) or string.find(s, "fable", 1, true)
	then
		return "claude"
	end
	return nil
end

-- Check Tern ACP's `--typed=<cli>` flag first, then the reported model, and only fall back to the
-- full command line so handoff prompts ("Take over chat gemini-...") never override the real CLI.
local function provider_of(model: string?, command: string?): string?
	local cmd = string.lower(command or "")
	local typed = string.match(cmd, "%-%-typed=([%w_%-]+)")
	if typed then
		local p = provider_from_text(typed)
		if p then
			return p
		end
	end
	local m = string.lower(model or "")
	if string.find(m, "stencil/", 1, true) then
		return "stencil"
	end
	if string.find(m, "opencode", 1, true) then
		return "opencode"
	end
	if string.find(m, "llama.cpp/", 1, true) or string.find(m, "glimmer", 1, true) then
		return "glimmer"
	end
	-- An OMP tab without --typed= runs on omp pass (stencil) unless its model names another backend.
	if not typed and (cmd == "omp" or string.match(cmd, "^omp%s") or string.find(cmd, "\omp.exe", 1, true) or string.find(cmd, "/omp", 1, true)) then
		if string.find(cmd, "opencode", 1, true) then
			return "opencode"
		end
		return "stencil"
	end
	if m ~= "" then
		local p = provider_from_text(m)
		if p then
			return p
		end
	end
	return provider_from_text(cmd)
end

local function short_model_from_text(s: string): string?
	if string.find(s, "astra", 1, true) or string.find(s, "codex", 1, true) then
		return "astra"
	elseif string.find(s, "neon", 1, true) then
		return "neon"
	elseif string.find(s, "helium", 1, true) then
		return "helium"
	elseif string.find(s, "opus", 1, true) or string.find(s, "claude", 1, true) then
		return "opus"
	elseif string.find(s, "glimmer", 1, true) then
		return "glimmer"
	elseif string.find(s, "omp", 1, true) then
		return "omp"
	end
	return nil
end

local function short_model(model: string?, command: string?): string?
	local m = string.lower(model or "")
	if m ~= "" then
		local sm = short_model_from_text(m)
		if sm then
			return sm
		end
	end
	local cmd = string.lower(command or "")
	local typed = string.match(cmd, "%-%-typed=([%w_%-]+)")
	if typed then
		local sm = short_model_from_text(typed)
		if sm then
			return sm
		end
	end
	return short_model_from_text(cmd) or model or command
end

local function is_gemini(provider: string?, model: string?): boolean
	local m = string.lower(model or "")
	return provider == "antigravity" and not string.find(m, "claude", 1, true) and not string.find(m, "gpt", 1, true)
end

local quota_cache = { mtime_check = 0, doc = nil }

local function quota_doc(force: boolean?)
	local now = os.time()
	if not force and now - quota_cache.mtime_check < 15 and quota_cache.doc then
		return quota_cache.doc
	end
	quota_cache.mtime_check = now
	local ok, text = pcall(tern.fs.read, QUOTA_FILE, 512 * 1024)
	if ok then
		local okj, doc = pcall(tern.json.decode, text)
		if okj and type(doc) == "table" then
			quota_cache.doc = doc
		end
	end
	return quota_cache.doc
end

local function request_quota_refresh()
	local now = os.time()
	if now - last_quota_refresh_req < 60 then
		return
	end
	last_quota_refresh_req = now
	pcall(tern.fs.write, QUOTA_REFRESH_FILE, tostring(now))
end

local function windows_of(provider: string?): any
	local doc = if provider then quota_doc(false) else nil
	local entry = if doc then doc[provider] else nil
	return if type(entry) == "table" and type(entry.reading) == "table" then entry.reading.windows else nil
end

---------------------------------------------------------------------------
-- Snapshot for the host block (and other clients)
---------------------------------------------------------------------------

local ROUTE_TARGETS = {
	claude = "Claude Code",
	codex = "Codex",
	agy = "agy",
	stencil = "omp pass",
	opencode = "OpenCode",
}

-- "11:21 AM", with the date when it isn't soon.
local function clock(t: number): string
	local s = os.date(if t - os.time() < 20 * 3600 then "%I:%M %p" else "%b %d, %I:%M %p", t)
	return (string.gsub(string.gsub(s, "^0", ""), " 0", " "))
end

local last_list = {}
local list_fresh = false -- whether last_list is from this tick
local transcript_cache: { [string]: { at: number, turns: number?, chars: number? } } = {}

local routes_at = os.time() -- when the open routes' waits were last counted down
local superseded: { [string]: boolean } = {} -- archived old chats, not in the snapshot

local function drop_route(pane_key: string)
	local r = schedule.routes[pane_key]
	if r then
		table.insert(spent_status, r.status)
		schedule.routes[pane_key] = nil
	end
end

-- Whether a route may still take this chat's turn, so nothing else may start on it.
local function route_busy(pane_key: string): boolean
	local r = schedule.routes[pane_key]
	return routing_panes[pane_key] ~= nil or (r ~= nil and not r.over and not r.held)
end

local function arm(pane_key: string, at: number, msg: string?, estimated: boolean?, auto: boolean?)
	local r = schedule.routes[pane_key]
	if r and r.held then
		drop_route(pane_key) -- the owner decided
	end
	local old = schedule.items[pane_key]
	schedule.items[pane_key] = {
		at = at,
		armed = os.time(),
		msg = msg,
		estimated = estimated == true,
		auto = auto == true,
		who = old and old.who,
	}
	save_schedule()
end

-- This stop is dealt with: auto-continue must not touch the chat again until it has moved on.
-- moved: another chat has the turn, so the owner's late clicks must not touch it either.
local function finish_stop(pane_key: string, msg: string?, moved: boolean?)
	local r = schedule.routes[pane_key]
	local it = schedule.items[pane_key] or (r and r.item)
	schedule.items[pane_key] = nil
	if r then
		r.item, r.before = nil, nil
		if r.held or moved then
			drop_route(pane_key)
		end
	end
	msg = msg or (if it then it.msg else nil)
	local done = schedule.handled[pane_key]
	if done and done.moved and (not msg or not done.msg or done.msg == msg) then
		moved = true -- a late Cancel doesn't give the turn back
	end
	if msg or r then -- without a msg, the next proof of a hidden stop says which turn it was
		schedule.handled[pane_key] = { msg = msg, at = os.time(), moved = moved, who = (r and r.who) or (done and done.who) }
	end
	save_schedule()
end

-- Tells one reply from the next: its length and its end, where a stop's reset time is.
local function said_last(a: any): string?
	if a.stop_token then return a.stop_token end
	local text = string.match(str(a.last_message) or "", "^%s*(.-)%s*$") or ""
	if text == "" then
		return nil
	end
	local tail = string.gsub(string.sub(text, -200), "^[\x80-\xBF]+", "")
	return #text .. ":" .. tail
end

-- Whether another chat has the turn this one stopped in.
local function turn_moved(key: string, a: any): boolean
	local done = schedule.handled[key]
	return done ~= nil and done.moved == true and (a.unverified_footer or not done.msg or done.msg == said_last(a))
end

local function identity(a: any): any
	return { pid = a.pid, session = str(a.omp_session_file), cwd = str(a.cwd), command = str(a.command) }
end

-- Whether the pane still runs the chat it did: ids are used again. Its process may change folder.
local function same_chat(who: any, a: any): boolean
	if not who then
		return true
	end
	local now = identity(a)
	local function differs(field: string): boolean
		return who[field] ~= nil and now[field] ~= nil and who[field] ~= now[field]
	end
	if differs("session") then
		return false
	end
	return (who.pid ~= nil and who.pid == now.pid) or not (differs("cwd") or differs("command"))
end

-- A reading can be from just before the stop. Ask for a newer one a few times, not forever: an old
-- stopped tab never matches again.
local REFRESH_TRIES = 5
local asked: { [string]: { msg: string?, tries: number, at: number } } = {}

local function refresh_for_stop(key: string, msg: string?, now: number)
	local seen = asked[key]
	if not seen or seen.msg ~= msg then
		seen = { msg = msg, tries = 0, at = 0 }
		asked[key] = seen
	end
	if seen.tries < REFRESH_TRIES and now - seen.at >= 60 then
		seen.tries, seen.at = seen.tries + 1, now
		request_quota_refresh()
	end
end

-- Whether auto-continue may type into this chat at all right now. Checked when a resume is armed and
-- again at the moment it is sent, because hours pass in between.
-- Whether `[overflow] off` in core/routes.toml leaves OpenCode switched off. Luau has no TOML parser and a pattern can be
-- fooled, so `cent-orc sync-rules` parses it: only when the list is empty does it save the text it read. Any other file,
-- and any edit since, leaves OpenCode off.
local function opencode_off(): boolean
	local ok, on = pcall(function()
		local text = tern.fs.read(REPO_ROOT .. "/core/routes.toml", 256 * 1024)
		local seen = tern.json.decode(tern.fs.read(DELEGATE_STATE .. "/opencode-on.json", 512 * 1024))
		return type(text) == "string" and text ~= "" and type(seen.routes) == "string"
			and string.gsub(text, "\r\n", "\n") == string.gsub(seen.routes, "\r\n", "\n")
	end)
	return not (ok and on == true)
end

-- Whether this chat runs on OpenCode while `[overflow] off` in core/routes.toml says that nothing goes there, which it
-- does unless the list is empty. Such a chat can still be routed away.
local function on_switched_off(a: any): boolean
	-- The model decides where the money goes, whatever else its name or the command line says.
	if provider_of(str(a.model), str(a.command)) ~= "opencode" and not string.find(string.lower(str(a.model) or ""), "^%s*opencode") then
		return false
	end
	return opencode_off()
end

local function auto_allowed(key: string, a: any): boolean
	local r = schedule.routes[key]
	return schedule.auto
		and not on_switched_off(a)
		and not route_busy(key)
		and not (r and r.held)
		and str(a.state) == "idle"
		and not str(a.delivery_error)
		and not is_delegate_pane(key)
end

-- Live Tern tab names for single-pane tabs, stripping any Delegate Tabs card-tally prefix ("●2 ✗1  name").
local function clean_tab_name(name: string?): string?
	local s = str(name)
	if not s then
		return nil
	end
	local head, rest = string.match(s, "^(.-)  (.+)$")
	if head and rest then
		-- Only strip when the prefix consists purely of card-tally marks, digits, and spaces.
		local stripped = head
		for _, mark in { "●", "◌", "✗", "?", "■", "✓", "↩" } do
			stripped = string.gsub(stripped, mark, "")
		end
		if string.match(stripped, "^[%d%s]+$") then
			s = rest
		end
	end
	return str(string.match(s, "^%s*(.-)%s*$"))
end

local function live_tab_names(cx: any): { [number]: string }
	local out: { [number]: string } = {}
	if not cx or not cx.session then
		return out
	end
	local ok_t, tabs = pcall(function()
		return cx.session:tabs()
	end)
	if not ok_t or type(tabs) ~= "table" then
		return out
	end
	local by_tab: { [number]: string } = {}
	for _, tab in tabs do
		if type(tab) == "table" and tab.panes == 1 then
			local label = clean_tab_name(tab.name)
			if label then
				if tab.pane ~= nil then
					out[tab.pane] = label
				end
				if tab.id ~= nil then
					by_tab[tab.id] = label
				end
			end
		end
	end
	local ok_p, panes = pcall(function()
		return cx.session:panes()
	end)
	if ok_p and type(panes) == "table" then
		for _, pane in panes do
			if type(pane) == "table" and pane.pane ~= nil and pane.tab ~= nil and by_tab[pane.tab] then
				out[pane.pane] = by_tab[pane.tab]
			end
		end
	end
	return out
end

local function session_pane_maps(cx: any): ({ [number]: boolean }, { [number]: boolean })
	local live: { [number]: boolean } = {}
	local parked: { [number]: boolean } = {}
	if not cx or not cx.session then
		return live, parked
	end
	local ok_p, panes = pcall(function()
		return cx.session:panes()
	end)
	if ok_p and type(panes) == "table" then
		for _, pane in panes do
			if type(pane) == "table" and pane.pane ~= nil then
				live[pane.pane] = true
				if pane.parked == true then
					parked[pane.pane] = true
				end
			end
		end
	end
	return live, parked
end

local function parked_panes(cx: any): { [number]: boolean }
	local _, parked = session_pane_maps(cx)
	return parked
end

local function is_agent_limited(a: any): boolean
	local state = str(a.state) or "unknown"
	if state == "working" then
		return false
	end
	local raw, deliv_err = str(a.last_message), str(a.delivery_error)
	if deliv_err and limits.is_limited(nil, deliv_err) then
		return true
	end
	local provider = provider_of(str(a.model), str(a.command))
	if provider == "claude" or provider == "codex" then
		return limits.is_stop(provider, raw)
	end
	return limits.is_limited(raw, nil)
end

local function omp_stats(cx: any, pane: number, state: string, model: string?, command: string?): (number?, number?)
	local s = string.lower((model or "") .. " " .. (command or ""))
	if not string.find(s, "omp", 1, true) and not string.find(s, "glimmer", 1, true) then
		return nil, nil
	end
	local key = tostring(pane)
	local now = os.time()
	local cached = transcript_cache[key]
	if cached and (now - cached.at) < 10 then
		return cached.turns, cached.chars
	end
	local ok, msgs = pcall(function()
		return cx.agents:transcript(pane, { last = 200 })
	end)
	if not ok or type(msgs) ~= "table" or #msgs == 0 then
		transcript_cache[key] = { at = now, turns = nil, chars = nil }
		return nil, nil
	end
	local turns, chars = 0, 0
	for _, m in msgs do
		if type(m) == "table" then
			if m.role == "assistant" then
				turns += 1
			end
			if type(m.text) == "string" then
				chars += #m.text
			end
		end
	end
	transcript_cache[key] = { at = now, turns = turns, chars = chars }
	return turns, chars
end

-- A footer alone proves nothing. Ask for the exact persisted ACP binding and
-- final API error, in batches. Never let a display lookup authorize a send.
local probes: { [string]: any } = {}
local function check_footers(list: any, now: number)
	local batch, live = {}, {}
	local argv = { "node", PLUGIN_DIR .. "/claude_stops.mjs" }
	for i, entry in list do
		if type(entry) ~= "table" or not entry.pane or entry.state ~= "idle" or str(entry.delivery_error)
			or provider_of(str(entry.model), str(entry.command)) ~= "claude" then continue end
		local footer = (str(entry.last_message) or ""):gsub("%s+", " "):match("^%s*(.-)%s*$")
		if not footer:match("^· %d[%d%.hms ]* · %d%d:%d%d [AP]M$") then continue end
		local key = tostring(entry.pane)
		live[key] = true
		local p = probes[key]
		if not p or p.footer ~= footer or p.cwd ~= entry.cwd then
			p = { footer = footer, cwd = entry.cwd }
			probes[key] = p
		end
		local a = table.clone(entry)
		list[i] = a
		local it = schedule.items[key]
		local due = it and it.at <= now and (not it.tries_after or it.tries_after <= now)
		local proof = due and p.checked == it and now >= p.at and now - p.at <= 3
		-- A slow lookup must never authorize a send or spin up Node every tick.
		if due and p.checked == it and not proof and now - it.at <= GIVE_UP_S then
			it.tries_after = now + RETRY_S
			p.checked, due = nil, false
		end
		if not p.busy and (not p.at or now - p.at >= 60 or (due and not proof)) then
			p.busy = true
			batch[key] = { probe = p, item = if due then it else nil }
			table.insert(argv, key)
		end
		a.checking_stop = p.busy
		local stop = p.stop
		a.unverified_footer = not stop
		if stop then
			a.stop_token, a.last_message = stop.token, stop.text
			a.stop_checked = proof
			a.stop_reset = limits.inline_reset(stop.text, stop.time)
		end
	end
	for k in probes do if not live[k] then probes[k] = nil end end
	if not next(batch) then return end
	local function finish(res: any)
		local ok, doc = pcall(tern.json.decode, if res then res.stdout else "")
		for key, job in batch do
			local p = job.probe
			p.busy, p.at, p.checked, p.stop = false, now, job.item, nil
			local s = ok and res and res.status == 0 and type(doc) == "table" and doc[key]
			if type(s) == "table" and s.footer == p.footer and str(s.token) and s.token:match("^acp:")
				and type(s.time) == "number" and limits.is_stop("claude", str(s.text)) then
				p.stop = s
			end
		end
	end
	local started = pcall(tern.process.run, argv, { cwd = DATA, timeout_ms = 8000 }, finish)
	if not started then finish(nil) end
end


-- A failed helper stops needing the owner once its lead got help another way: a helper of the same lead, in the
-- same repo, completed a turn that started after the failure. One that was already running proves nothing.
-- `failure_settled` answers from what `look_for_settled` has found so far; `look_for_settled` runs at most
-- once per timer tick and bounds reads and directory listings per hook, because a hook only has 50 ms.
local reset_settled_open, failure_settled, look_for_settled
do
	local OPS, MAX_STEPS, EVERY_S = 10, 80, 10
	local JOB_LIMIT, TURN_LIMIT = 4 * 1024 * 1024, 1024 * 1024
	local jobs: { [string]: any } = {} -- delegate id -> { repo, lead }, or false when its record names neither
	local ended: { [string]: any } = {} -- "id/turn-N" -> { from, to, ok }
	local settled: { [string]: boolean } = {} -- "id/turn-N" of a failure
	local open: { [string]: any } = {} -- failures on screen that nothing has settled yet
	local ids: { string }?, at, scanned, ops = nil, 1, 0, 0
	local leads: { [number]: number } = {}
	local scan_moved: { [number]: any } = {} -- per-scan cache of single-hop moved/<pane>.json (number or false)
	local scan_turns: { [string]: { number } } = {} -- per-scan cache of turn numbers for each job
	local scan_pending: { [string]: boolean } = {} -- per-scan cache of turns without a finished result/spec
	local scan_missing: { [string]: boolean } = {} -- per-scan cache of missing/unreadable job.json

	local function clear_scan()
		ids = nil
		table.clear(leads)
		table.clear(scan_moved)
		table.clear(scan_turns)
		table.clear(scan_pending)
		table.clear(scan_missing)
	end

	-- Returns (value, paused). `paused = true` means budget was exhausted before reading.
	local function job_of(id: string): (any, boolean)
		if jobs[id] ~= nil then
			return jobs[id], false
		end
		if scan_missing[id] then
			return nil, false
		end
		if ops >= OPS then
			return nil, true
		end
		ops += 1
		local doc = read_state_doc("job", { DELEGATE_JOBS .. id .. "/" }, JOB_LIMIT)
		if not doc then
			scan_missing[id] = true
			return nil, false
		end
		local repo, lead = str(doc.repo), tonumber(doc.parent_pane)
		jobs[id] = if repo and lead then { repo = repo, lead = lead } else false
		return jobs[id], false
	end

	local function resolve_lead(pane: number): (number?, boolean)
		if leads[pane] ~= nil then
			return leads[pane], false
		end
		if in_tick and tick_moved[pane] ~= nil then
			leads[pane] = tick_moved[pane]
			return tick_moved[pane], false
		end
		local cur = pane
		local path: { number } = {}
		local seen: { [number]: boolean } = {}
		for _ = 1, 20 do
			if leads[cur] ~= nil then
				cur = leads[cur]
				break
			end
			if in_tick and tick_moved[cur] ~= nil then
				cur = tick_moved[cur]
				break
			end
			if seen[cur] then
				break
			end
			seen[cur] = true
			table.insert(path, cur)
			local nxt = scan_moved[cur]
			if nxt == nil then
				if ops >= OPS then
					return nil, true
				end
				ops += 1
				local doc = read_moved_doc(tostring(cur))
				nxt = if type(doc) == "table" and type(doc.to) == "number" and doc.to ~= cur then doc.to else false
				scan_moved[cur] = nxt
			end
			if not nxt then
				break
			end
			cur = nxt
		end
		for _, p in path do
			leads[p] = cur
		end
		return cur, false
	end

	local function ended_turn(id: string, n: number): (any, boolean)
		local name = id .. "/turn-" .. n
		if ended[name] ~= nil then
			return ended[name], false
		end
		if scan_pending[name] then
			return nil, false
		end
		-- Needs up to 2 reads (result.json + spec.json); pause before reading if budget can't fit both.
		if ops + 2 > OPS then
			return nil, true
		end
		ops += 1
		local dir = DELEGATE_JOBS .. name .. "/"
		local result = read_state_doc("result", { dir }, TURN_LIMIT)
		local spec = nil
		if result then
			ops += 1
			spec = read_state_doc("spec", { dir }, TURN_LIMIT)
		end
		local from, took = spec and tonumber(spec.started_at), result and tonumber(result.seconds)
		if from then
			ended[name] = { from = from, to = if took then from + took else nil, ok = result.status == "completed" }
			return ended[name], false
		end
		scan_pending[name] = true
		return nil, false
	end

	local function turns_of(id: string): ({ number }?, boolean)
		if scan_turns[id] ~= nil then
			return scan_turns[id], false
		end
		if ops >= OPS then
			return nil, true
		end
		ops += 1
		local ok, names = pcall(tern.fs.list, DELEGATE_JOBS .. id)
		local out = {}
		for _, name in if ok and type(names) == "table" then names else {} do
			local n = tonumber(string.match(name, "^turn%-(%d+)"))
			if n and not table.find(out, n) then table.insert(out, n) end
		end
		table.sort(out, function(a, b) return a > b end)
		scan_turns[id] = out
		return out, false
	end

	-- Returns true when finished with `id`, false when paused mid-job on budget (resume `id` next tick).
	local function check_against(id: string): boolean
		local job, paused = job_of(id)
		if paused then
			return false
		end
		if not job then
			return true
		end
		for name, f in open do
			if f.id == id then
				continue
			end
			local failed, fpaused = job_of(f.id)
			if fpaused then
				return false
			end
			if not failed or failed.repo ~= job.repo then
				continue
			end
			local lead, lpaused = resolve_lead(job.lead)
			if lpaused then
				return false
			end
			if lead ~= f.lead then
				continue
			end
			local failure, epaused = ended_turn(f.id, f.turn)
			if epaused then
				return false
			end
			if not failure or not failure.to then
				continue
			end
			local turns, tpaused = turns_of(id)
			if tpaused or not turns then
				return false
			end
			for _, n in turns do -- newest first
				local turn, npaused = ended_turn(id, n)
				if npaused then
					return false
				end
				if turn and turn.from <= failure.to then
					break
				elseif turn and turn.ok then
					settled[name], open[name] = true, nil
					break
				end
			end
		end
		return true
	end

	function reset_settled_open()
		table.clear(open)
	end

	function failure_settled(id: string?, turn: number?, lead: number?): boolean
		if not (id and turn and lead) then
			return false
		end
		local name = id .. "/turn-" .. turn
		if not settled[name] then
			open[name] = { id = id, turn = turn, lead = lead }
		end
		return settled[name] == true
	end

	-- Call after every failure on screen went through `failure_settled`.
	function look_for_settled(now: number)
		if next(open) == nil then
			clear_scan()
			return
		end
		ops = 0
		if not ids then
			if now - scanned < EVERY_S then
				table.clear(open)
				return
			end
			clear_scan()
			ops += 1
			local ok, names = pcall(tern.fs.list, string.sub(DELEGATE_JOBS, 1, -2))
			ids, at, scanned = if ok and type(names) == "table" then names else {}, 1, now
		end
		local steps = 0
		while ids and at <= #ids and ops < OPS and steps < MAX_STEPS do
			steps += 1
			if not check_against(ids[at]) then
				break
			end
			at += 1
		end
		if ids and at > #ids then
			clear_scan()
		end
		table.clear(open) -- a failure that left the screen is not looked for again
	end
end

-- Display only. A finished event can race the next turn, and a background
-- command may run silently. Only Tern decides when the pane stops working.
local work: { [number]: any } = {}
local function output_text(raw: string): string
	-- Keep the footer scan small even when a reply is long. The leading
	-- space lets the same parser recognize a footer with no reply at all.
	local line = (" " .. raw):gsub("%s+", " "):gsub(" $", "")
	local tail = line:sub(-512)
	local body, controls = limits.strip_tern_footer(tail):gsub(" Background$", "")
	if controls > 0 then body = limits.strip_tern_footer(body) end
	return line:sub(1, #line - #tail) .. body
end

local function observe_work(a: any, raw: string?, now: number): (number, number?)
	local w = work[a.pane]
	if not w or not same_chat(w.who, a) or (w.who.pid and a.pid and w.who.pid ~= a.pid) then
		w = { who = identity(a), since = now, changed = now }
		work[a.pane] = w
	end
	-- Compare beyond the clipped preview. A missing sample, Background
	-- control or a ticking ACP footer isn't new output.
	if raw and raw ~= w.raw then
		w.raw = raw
		local line = output_text(raw)
		if line ~= "" and line ~= w.text then
			w.text, w.changed = line, now
		end
	end
	return w.since, if now - w.changed >= QUIET_S then w.changed else nil
end

local function publish(cx: any, force: boolean?)
	list_fresh = false
	reset_settled_open()
	if not cx or not cx.agents then
		return
	end
	local ok, list = pcall(function()
		return cx.agents:list()
	end)
	if not ok or type(list) ~= "table" then
		return
	end
	list = table.clone(list)
	check_footers(list, os.time())
	last_list, list_fresh = list, true
	local out = {}
	local rename_status = if renaming_tabs then read_op_status(rename_status_path) else nil
	local sig = { if schedule.auto then "A" else "a", if renaming_tabs then "R" else "r", rename_status or "" }
	local now = os.time()
	local tab_names = live_tab_names(cx)
	local live_panes, parked_map = session_pane_maps(cx)
	local working_panes: { [number]: boolean } = {}
	for _, a in list do
		if type(a) == "table" and a.pane ~= nil then
			live_panes[a.pane] = true
			if str(a.state) == "working" then
				working_panes[a.pane] = true
			end
		end
	end
	for pane in work do
		if not working_panes[pane] then work[pane] = nil end
	end
	local seen_panes: { [string]: boolean } = {}
	table.clear(superseded)
	for _, a in list do
		if type(a) == "table" and a.pane ~= nil then
			local key = tostring(a.pane)
			seen_panes[key] = true
			local state = str(a.state) or "unknown"
			local is_delegate = is_delegate_pane(key)
			local parked = parked_map[a.pane] == true
			local r = schedule.routes[key]
			if is_superseded(a.pane, state, is_delegate, parked, live_panes) then
				superseded[key] = true
				if schedule.items[key] ~= nil or (r and r.item) then
					schedule.items[key] = nil
					if r then r.item = nil end
					save_schedule()
				end
				continue
			end
			local raw = str(a.last_message)
			local deliv_err = str(a.delivery_error)
			local last = one_line(deliv_err or raw)
			local model, command = str(a.model), str(a.command)
			local limited = is_agent_limited(a)
			local provider = provider_of(model, command)
			local windows = windows_of(provider)
			local reset = if limited then limits.manual_reset(deliv_err or raw, windows, is_gemini(provider, model), now) else nil

			local it, done, said = schedule.items[key], schedule.handled[key], said_last(a)
			local recent = recent_resumes[key]
			-- Missing evidence is not a new turn. Retain cancellation and cooldown
			-- until the pane moves on or we can compare real turn identifiers.
			if recent and not a.unverified_footer and (state == "working" or recent.msg ~= said) then
				recent_resumes[key] = nil
			end
			if (r and not same_chat(r.who, a)) or (it and not same_chat(it.who, a)) then
				-- Another chat got this pane id. Nothing kept for the old one is about it.
				routing_panes[key] = nil
				drop_route(key)
				schedule.items[key], r, it = nil, nil, nil
				save_schedule()
			end
			if done and not done.msg and str(a.stop_token) then
				done.msg = said
				save_schedule()
			end
			if done and (not same_chat(done.who, a) or (not a.unverified_footer and (state == "working" or (said and done.msg ~= said)))) then
				schedule.handled[key], done = nil, nil
				save_schedule()
			end
			if r and not a.unverified_footer then
				r.msg = r.msg or said
				if state == "working" or (said and r.msg ~= said) then
					-- The chat moved on, so its old turn has nothing left to resume.
					local running = routing_panes[key] ~= nil
					if r.item or not running then
						r.item = nil
						if not running then
							drop_route(key)
							r = nil
						end
						save_schedule()
					end
				end
			end
			if r and r.item and r.item.auto and not schedule.auto then
				r.item = nil
				save_schedule()
			end
			if it and a.unverified_footer and str(it.msg) and it.msg:match("^acp:")
				and (a.checking_stop or now < it.at) and (not it.auto or auto_allowed(key, a)) then
				-- Keep future schedules across failed probes, never send without proof.
			elseif it and it.auto and ((said and it.msg ~= said) or not auto_allowed(key, a)) then
				-- The owner moved this chat on, or switched auto-continue off.
				schedule.items[key], it = nil, nil
				save_schedule()
			elseif it and not it.auto and (state == "working" or not limited or (said and it.msg ~= said)) then
				-- A manual resume schedule only stays armed while the chat is still stopped on that quota error.
				schedule.items[key], it = nil, nil
				save_schedule()
			end
			if limited and not reset then
				request_quota_refresh()
			elseif limited and it and it.estimated == true and reset then
				-- Tighten an estimated retry once a real reset time arrives.
				arm(key, reset + RESET_SLACK_S, it.msg, false, it.auto)
			end
			if limited and not it and not done and auto_allowed(key, a) and limits.is_stop(provider, raw) then
				local at = limits.auto_reset(provider, raw, windows, now)
				if at and (not a.stop_token or (a.stop_reset and a.stop_reset > now)) then
					arm(key, at + RESET_SLACK_S, said, false, true)
				else
					refresh_for_stop(key, said, now)
				end
			end

			if state == "exited" and (routing_panes[key] or r) then
				if routing_panes[key] then
					routing_panes[key], schedule.routes[key] = nil, nil -- its callback removes the status file
				else
					drop_route(key)
				end
				if r then
					r = nil
					save_schedule()
				end
			end
			local turns, chars = omp_stats(cx, a.pane, state, model, command)
			local tab_name = tab_names[a.pane]
			local rec = if is_delegate then read_state_doc(key, { DELEGATE_PANES, LEGACY_DELEGATE_PANES }, 16384) else nil
			local parent = rec and tonumber(rec.parent_pane)
			local rp = routing_panes[key]
			local routing_status = if rp then read_op_status(rp.status_file) else nil
			local unclear = not rp and r and route_busy(key)
			if unclear then
				routing_status = "Route to " .. (ROUTE_TARGETS[r.target] or r.target) .. " unclear · checking until " .. clock(routes_at + r.left)
			end
			it = schedule.items[key] or (r and r.item)
			local lead = if parent then follow_moved_pane(parent) else nil
			local failed = is_delegate and last ~= nil and string.match(last, "^%s*✗") ~= nil
			local item = {
				pane = a.pane,
				state = state,
				tab_name = tab_name,
				last = last,
				stop_token = a.stop_token,
				routing_to = if rp then rp.target elseif unclear then r.target else nil,
				routing_status = routing_status,
				route_held = if r and r.held then true else nil,
				moved = if turn_moved(key, a) then true else nil,
				model = model,
				short_model = short_model(model, command),
				command = command,
				cwd = str(a.cwd),
				limited = limited,
				provider = provider,
				is_delegate = is_delegate,
				delegate_id = rec and str(rec.delegate_id),
				delegate_label = rec and str(rec.label),
				parent_pane = lead,
				settled = if failed and rec and failure_settled(str(rec.delegate_id), tonumber(rec.turn), lead) then true else nil,
				parked = parked,
				reset = reset,
				resume_at = if it and type(it.at) == "number" then it.at else nil,
				resume_estimated = if it then (it.estimated == true) else nil,
				omp_turns = turns,
				omp_chars = chars,
			}
			if state == "working" then
				item.working_since, item.quiet_since = observe_work(a, raw, now)
			end
			table.insert(out, item)
			if is_delegate then
				table.insert(sig, if item.settled then "settled" elseif failed then "failed" else "delegate")
				table.insert(sig, (item.delegate_id or "") .. ":" .. tostring(item.parent_pane) .. ":" .. (item.delegate_label or ""))
			end
			table.insert(sig, table.concat({
				key, state, a.stop_token or "", if limited then "L" else "n", if parked then "P" else "p",
				tab_name or "", tostring(item.resume_at), tostring(reset), item.routing_to or "",
				item.routing_status or "", if item.route_held then "H" elseif item.moved then "M" else "",
				if item.quiet_since then "quiet" else "",
			}, ":"))
		end
	end
	for key, recent in recent_resumes do
		if now - recent.at >= RESUME_COOLDOWN_S then recent_resumes[key] = nil end
	end
	for k in routing_panes do
		if not seen_panes[k] then
			routing_panes[k] = nil
		end
	end
	for id_key, at_t in done_ids do
		if now - at_t >= DONE_ID_KEEP_S then
			done_ids[id_key] = nil
		end
	end
	for k in transcript_cache do
		if not seen_panes[k] then
			transcript_cache[k] = nil
		end
	end
	local parked_cleanable = 0
	for pid in parked_map do
		if not working_panes[pid] and not routing_panes[tostring(pid)] then
			parked_cleanable += 1
		end
	end
	local oc_off = opencode_off()
	table.insert(sig, "P" .. tostring(parked_cleanable) .. (if oc_off then "O" else "o"))
	if last_op then
		table.insert(sig, table.concat({ last_op.level, last_op.text, last_op.body or "", tostring(last_op.at), last_op.id or "" }, ":"))
	end
	-- A heartbeat carries fresh text and metrics without treating streaming replies as status changes.
	local current = table.concat(sig, "|")
	local changed = current ~= status_sig
	if changed then
		status_sig = current
		status_rev += 1
	end
	if force or changed or (now - last_write) * 1000 >= HEARTBEAT_MS then
		local ok_write = pcall(tern.kv.set, "agents", {
			at = now, status_rev = status_rev, refresh_id = last_refresh_id,
			last_op = last_op, done_ids = done_ids, auto = schedule.auto, renaming_tabs = renaming_tabs,
			rename_status = rename_status,
			parked_cleanable = parked_cleanable, opencode_off = oc_off, list = out,
		})
		last_write = if ok_write then now else 0
	end
end

---------------------------------------------------------------------------
-- Requests from the host block and other clients (one JSON file each)
---------------------------------------------------------------------------

local function find_agent(pane_key: string)
	for _, a in last_list do
		if type(a) == "table" and tostring(a.pane) == pane_key then
			return a
		end
	end
	return nil
end

local function resume_now(cx: any, pane_key: string): boolean
	local a = find_agent(pane_key)
	if not a then
		return false
	end
	local msg = said_last(a)
	local ok = pcall(function()
		cx.agents:ask(a.pane, RESUME_TEXT)
	end)
	if ok then
		recent_resumes[pane_key] = { msg = msg, at = os.time() }
	end
	return ok
end

local pending_toasts: { { level: string, title: string, body: string? } } = {}
local pending_publish = false

-- Process callbacks outlive their WindowCx. Only the next tick touches the UI.
local function completed(id: string?, level: Level, title: string, body: string?)
	record(level, title, id, body)
	table.insert(pending_toasts, { level = level, title = title, body = body })
	pending_publish = true
end

local function report(cx: any, id: string?, level: Level, title: string, body: string?)
	record(level, title, id, body)
	publish(cx, true)
	cx:toast(level, title, body)
end

local function flush_pending(cx: any)
	if #pending_toasts == 0 then
		return
	end
	local batch = pending_toasts
	pending_toasts = {}
	for _, t in batch do
		pcall(function()
			cx:toast(t.level, t.title, t.body)
		end)
	end
end

local function tern_orch_exe(): string
	local win_exe = REPO_ROOT .. "/tern-orchestrator/.venv/Scripts/tern-orch.exe"
	if tern.fs.exists(win_exe) then
		return string.gsub(win_exe, "/", "\\")
	end
	local posix_exe = REPO_ROOT .. "/tern-orchestrator/.venv/bin/tern-orch"
	if tern.fs.exists(posix_exe) then
		return posix_exe
	end
	return "tern-orch"
end

local function rename_transcript(cx: any, pane: number, provider: string?): { string }
	local ok, messages = pcall(function()
		return cx.agents:transcript(pane, { last = 60 })
	end)
	local lines = {}
	if ok and type(messages) == "table" then
		for _, m in messages do
			local text = type(m) == "table" and str(m.text)
			if text and text:match("%S") and not limits.is_limited(nil, text) and not limits.is_stop(provider, text) then
				table.insert(lines, (str(m.role) or "agent") .. ": " .. utf8_cut(one_line(text) or "", 300))
				if #lines > 10 then table.remove(lines, 3) end
			end
		end
	end
	return lines
end

local function rename_context(cx: any)
	local tabs, by_pane, panes, leads, rows = {}, {}, {}, {}, {}
	for _, tab in cx.session:tabs() do
		if tab.panes == 1 and not tab.parked and not tab.block then
			tabs[tab.id] = tab
			if tab.pane then by_pane[tab.pane] = tab end
		end
	end
	for _, p in cx.session:panes() do
		panes[p.pane] = p
	end
	for _, a in cx.agents:list() do
		local p = panes[a.pane]
		local tab = p and (tabs[p.tab] or by_pane[a.pane])
		if tab and not p.parked and not p.block and not p.exited and p.live ~= false and not a.parked and not a.block
			and not is_delegate_pane(tostring(a.pane)) then
			local provider = provider_of(str(a.model), str(a.command))
			local row = {
				pane = a.pane, tab_id = tab.id, current_name = clean_tab_name(tab.name),
				raw_tab_name = tab.name, title = p.title or a.title, cwd = a.cwd or p.cwd,
				provider = provider, model = a.model, command = a.command, state = a.state,
				last_message = one_line(str(a.last_message)),
				transcript = rename_transcript(cx, a.pane, provider), delegates = {}, moved_count = 0,
			}
			leads[a.pane] = row
			table.insert(rows, row)
		end
	end
	for pid, p in panes do
		local rec = read_state_doc(tostring(pid), { DELEGATE_PANES, LEGACY_DELEGATE_PANES }, 16384)
		local parent = rec and tonumber(rec.parent_pane)
		local lead = parent and leads[follow_moved_pane(parent)]
		if lead then
			table.insert(lead.delegates, {
				pane = pid, label = rec.label, status = rec.status, cwd = rec.cwd or p.cwd,
				model = rec.model, provider = rec.provider, parked = p.parked == true,
			})
		end
		if p.parked and read_moved_doc(tostring(pid)) then
			local owner = leads[follow_moved_pane(pid)]
			if owner then owner.moved_count += 1 end
		end
	end
	return rows
end

local function rename_tabs(cx: any, id: string?)
	if renaming_tabs then
		cx:toast("info", "Already renaming tabs…")
		return
	end
	local path = DATA .. "/rename-tabs-" .. os.time() .. ".json"
	local status_path = DATA .. "/op-rename-" .. os.time() .. ".json"
	local function finish(res: any)
		pcall(tern.fs.remove, path)
		pcall(tern.fs.remove, status_path)
		rename_status_path = nil
		renaming_tabs = false
		local ok, doc = pcall(tern.json.decode, res.stdout or "")
		if not ok or type(doc) ~= "table" then doc = {} end
		if res.status == 0 and doc.ok then
			local count = #(doc.renamed or {})
			local w = short_writer(str(doc.writer))
			local title = "Renamed " .. count .. (if count == 1 then " tab" else " tabs")
			if w then
				title = title .. " with " .. w
			end
			completed(id, if doc.errors and #doc.errors > 0 then "error" else "success",
				title, doc.writer or doc.summary)
		else
			completed(id, "error", "Couldn't rename tabs", one_line(str(doc.error) or str(res.stderr)))
		end
	end
	renaming_tabs = true
	rename_status_path = status_path
	local ok, err = pcall(function()
		local rows = rename_context(cx)
		if #rows == 0 then
			pcall(tern.fs.remove, status_path)
			rename_status_path = nil
			renaming_tabs = false
			report(cx, id, "info", "No agent tabs to rename", nil)
			return
		end
		tern.fs.write(path, tern.json.encode(rows))
		local argv = { tern_orch_exe(), "rename-tabs", "--context-file", path, "--status-file", status_path, "--json" }
		tern.process.run(argv, { cwd = REPO_ROOT, timeout_ms = 180000 }, finish)
	end)
	if not ok then finish({ status = 1, stderr = tostring(err) }) end
	publish(cx, true)
end

local function utf8_head(s: string, n: number): string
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
	return string.sub(s, 1, cut)
end

local function route_hints(cx: any, a: any): {string}
	-- Bound transcript work well inside Tern's 50 ms timer-hook budget: slice each message before
	-- regex/whitespace scanning and stop as soon as we have first user, latest user, and latest reply.
	local messages = cx.agents:transcript(a.pane, { last = 40 })
	local provider = provider_of(str(a.model), str(a.command))
	local function hint_from(m: any): string?
		local text = type(m) == "table" and str(m.text)
		if not text then
			return nil
		end
		local head = utf8_head(text, 1024)
		if limits.is_limited(nil, head) or limits.is_stop(provider, head) then
			return nil
		end
		local flat = string.gsub(head, "%s+", " "):match("^%s*(.-)%s*$") or ""
		if (utf8.len(flat) or 0) < 16 then
			return nil
		end
		-- Keep a literal substring. Display ellipses would prevent a transcript match.
		return string.sub(flat, 1, (utf8.offset(flat, 121) or (#flat + 1)) - 1):gsub("%s+$", "")
	end
	local first, latest, answer
	for i = #messages, 1, -1 do
		local m = messages[i]
		local role = type(m) == "table" and m.role
		if not latest and (role == "user" or role == "owner") then
			latest = hint_from(m)
		elseif not answer and (role == "assistant" or role == "agent") then
			answer = hint_from(m)
		end
		if latest and answer then
			break
		end
	end
	for i = 1, #messages do
		local m = messages[i]
		local role = type(m) == "table" and m.role
		if role == "user" or role == "owner" then
			first = hint_from(m)
			if first then
				break
			end
		end
	end
	local hints = {}
	for _, hint in { first, latest, answer } do
		if hint and not table.find(hints, hint) then
			table.insert(hints, hint)
		end
	end
	return hints
end

-- The backend's errors that it can only give before `tern new` runs. Any other one may come after the tab
-- opened, whatever the status file says: its writes can fail quietly. "was just routed from" isn't here,
-- because then yet another chat has the turn, and neither is "cent-orc chats", which also runs afterwards.
local BEFORE_TAB = {
	"^unknown target ", "^no %w+ equivalent model configured", "^no saved chat found for pane ",
	"pass %-%-chat <id> to route the right one$", "^no chat ", "^%d+ chats have the id ",
	"^cent%-orc chat failed", "^cent%-orc clean failed",
	"^centaur chat failed", "^centaur clean failed", -- a backend from before the command was renamed
	"^the tern command is not on PATH", "^tern new could not be started", "^Tern can't start a program ",
}

-- What a route left behind: "landed", "none" (proof that no new chat has the turn), "maybe", or "quiet" when
-- there is no sign of a tab yet. `why` is the error of a backend that ended by itself.
local function route_fate(key: string, r: any, why: string?): string
	if r.turn then
		-- A worker claims its turn before it starts, and never one that already has a result.
		local dir = DELEGATE_JOBS .. r.delegate_id .. "/turn-" .. (r.turn + 1) .. "/"
		if tern.fs.exists(dir .. "claim.json") then
			return "landed"
		elseif tern.fs.exists(dir .. "result.json") then
			local result = read_state_doc("result", { dir }, 256 * 1024)
			return if result and string.match(str(result.error) or "", "^could not open a tab") then "none" else "maybe"
		elseif tern.fs.exists(dir .. "spec.json") then
			return "maybe"
		end
		return if why then "none" else "quiet"
	end
	local doc = read_moved_doc(key)
	if type(doc) == "table" and type(doc.to) == "number" and doc.to ~= tonumber(key)
		and moved_mark(doc) ~= r.moved and (tonumber(doc.at) or r.at) >= r.at then
		return "landed"
	end
	if why then
		for _, known in BEFORE_TAB do
			if string.match(why, known) then
				return "none"
			end
		end
		return "maybe"
	end
	-- A chat's tab opens up to 2 minutes before its moved record is written. In between, the stage is "launch".
	if not tern.fs.exists(r.status) then
		return "quiet"
	end
	local ok, status = pcall(function() return tern.json.decode(tern.fs.read(r.status, 4096)) end)
	return if not ok or type(status) ~= "table" or status.stage == "launch" then "maybe" else "quiet"
end

-- Also returns whether the pause is on disk. Without that, a restart would find the alarm still armed.
local function pause_for_route(key: string, a: any, target: string, status_path: string, name: string?): (any, boolean)
	local before = schedule.routes[key]
	local item = schedule.items[key] or (before and before.item)
	local rec = read_state_doc(key, { DELEGATE_PANES }, 16384)
	local delegate_id = rec and str(rec.delegate_id)
	local turn = if delegate_id then tonumber(rec.turn) else nil
	if delegate_id then
		-- A launch that failed leaves a turn the pane's record doesn't know.
		local ok, names = pcall(tern.fs.list, DELEGATE_JOBS .. delegate_id)
		for _, entry in if ok then names else {} do
			local n = tonumber(string.match(entry, "^turn%-(%d+)"))
			turn = if n then math.max(n, turn or 0) else turn
		end
	end
	local r = {
		target = target,
		at = os.time(),
		left = ROUTE_GRACE_S,
		msg = if a.unverified_footer then (item and item.msg) or (before and before.msg) else said_last(a),
		item = item,
		moved = moved_mark(read_moved_doc(key)),
		delegate_id = delegate_id,
		turn = turn,
		status = status_path,
		name = name,
		who = identity(a),
		before = before,
	}
	if item then item.who = r.who end
	if before then before.item = nil end
	schedule.items[key], schedule.routes[key] = nil, r
	return r, save_schedule()
end

local function hold(r: any): string
	return if r.item then " · resume " .. clock(r.item.at) .. " on hold" else ""
end

-- The route opened no chat, so the old one gets its alarm back, unless the route before it is still on hold.
-- Returns what to add to the outcome.
local function restore_alarm(key: string, r: any): string
	if schedule.routes[key] ~= r then
		return ""
	end
	local it, before, now, tail = r.item, r.before, os.time(), ""
	r.item, r.before = nil, nil
	schedule.routes[key] = before
	if before and before.held then
		before.item = it
		tail = hold(before)
	elseif it and (schedule.auto or not it.auto) then
		it.at = math.max(it.at, now) -- the time spent routing doesn't count as giving up
		schedule.items[key] = it
		tail = " · still resumes " .. (if it.at <= now then "now" else (if it.estimated then "~" else "") .. clock(it.at))
	end
	save_schedule()
	return tail
end

-- Decides which chat has the turn once the route's process is gone. `why` is its error if it ended by itself.
-- False while it may still land.
local function settle_route(key: string, r: any, why: string?, id: string?): boolean
	local route = "Route to " .. (ROUTE_TARGETS[r.target] or r.target)
	local who = if r.name then r.name .. ": " else ""
	local fate = route_fate(key, r, why)
	if r.over and fate == "maybe" and (schedule.items[key] or not schedule.handled[key]) then
		r.over, r.item, schedule.items[key] = nil, schedule.items[key], nil
		r.left = 0 -- it opens its tab only now, and the alarm hasn't gone out
	end
	if fate == "landed" then
		finish_stop(key, r.msg, true)
		completed(id, "success", "Routed to " .. (ROUTE_TARGETS[r.target] or r.target), who .. "the new chat has it, the old one won't resume.")
	elseif r.over or (r.held and fate ~= "none") then
		return true
	elseif fate ~= "none" and not why and r.left > 0 then
		return false
	elseif fate == "maybe" then
		r.held, r.before = true, nil
		table.insert(spent_status, r.status)
		save_schedule()
		completed(id, if why then "error" else "warning", route .. (if why then " failed" else " unclear") .. hold(r),
			if r.item then who .. "look for a new tab, then choose Resume, Route or Cancel here." .. (if why then " " .. why else "")
				else why or who .. "look for a new tab before you use this one.")
	else
		local paused = r.item ~= nil
		local tail = restore_alarm(key, r)
		local now = schedule.routes[key]
		if fate == "none" then
			table.insert(spent_status, r.status)
			save_schedule()
		elseif not (now and now.held) then
			r.over = true
			schedule.routes[key] = r -- the alarm goes if it lands after all, and waits if it opens a tab
			save_schedule()
		end
		completed(id, if why then "error" else "warning", route .. (if why then " failed" else " didn't land") .. tail,
			if why then (if paused then who else "") .. why else r.name)
	end
	return true
end

local function settle_routes()
	local now = os.time()
	-- In a longer gap the PC slept, and so did the backend. A minute of it counts, so the wait always ends.
	local awake = math.clamp(now - routes_at, 0, 60)
	routes_at = now
	if #spent_status > 0 then
		save_schedule() -- the last one failed
	end
	for key, r in schedule.routes do
		if not r.over and not r.held then
			local left = r.left - awake
			local save = left // 10 ~= r.left // 10
			r.left = left
			if save then save_schedule() end
		end
		if not routing_panes[key] then
			settle_route(key, r, nil, nil)
		end
	end
end

local function route_session(cx: any, key: string, a: any, target: string, id: string?)
	local target_name = ROUTE_TARGETS[target]
	if not target_name then
		report(cx, id, "warning", "Unknown route target", nil)
		return
	end
	if target == "opencode" and opencode_off() then
		report(cx, id, "warning", "OpenCode is switched off", "Route targets follow [overflow] off in core/routes.toml.")
		return
	end
	if str(a.state) == "working" then
		report(cx, id, "warning", "Session is in flight", "Wait until it finishes before routing.")
		return
	end
	if route_busy(key) then
		cx:toast("info", "Already routing this session…")
		return
	end
	local recent = recent_resumes[key]
	if recent and recent.msg == said_last(a) and os.time() - recent.at < RESUME_COOLDOWN_S then
		report(cx, id, "info", "Already sent continue", "Wait for its reply before routing.")
		return
	end
	route_seq += 1
	local token = route_seq
	local status_path = DATA .. "/op-route-" .. key .. "-" .. os.time() .. "-" .. token .. ".json"
	-- Prepare argv, tab name, and transcript hints BEFORE mutating routing_panes or schedule:
	-- Tern aborts any timer hook that exceeds 50 ms mid-function, so mutating before heavy work
	-- would strand routing_panes with no child process running.
	local tab_name = live_tab_names(cx)[a.pane]
	local argv = { tern_orch_exe(), "reroute", "--pane", key, "--to", target, "--status-file", status_path, "--json" }
	local cwd, model, cmd = str(a.cwd), str(a.model), str(a.command)
	if cwd then
		table.insert(argv, "--cwd")
		table.insert(argv, cwd)
	end
	if model then
		table.insert(argv, "--model")
		table.insert(argv, model)
	end
	if cmd then
		table.insert(argv, "--command")
		table.insert(argv, cmd)
	end
	local titled, title = pcall(function() return str(cx.session:pane(a.pane).title) end)
	if titled and title then
		table.insert(argv, "--title=" .. title)
	end
	local hints_file = nil
	local read, hints = pcall(route_hints, cx, a)
	if read and #hints > 0 then
		local path = DATA .. "/route-hints-" .. key .. "-" .. os.time() .. ".json"
		if pcall(function() tern.fs.write(path, tern.json.encode(hints)) end) then
			hints_file = path
			table.insert(argv, "--hints-file")
			table.insert(argv, path)
		else
			pcall(tern.fs.remove, path)
		end
	end
	local r, saved = pause_for_route(key, a, target, status_path, tab_name)
	if not saved then
		if hints_file then pcall(tern.fs.remove, hints_file) end
		report(cx, id, "error", "Route not started" .. restore_alarm(key, r), "Couldn't save the pause to resume.json.")
		return
	end
	-- Never close over tick()'s scoped WindowCx inside an async process callback: Tern destructs it
	-- once the hook returns. Queue UI feedback + forced publish for the next tick(cx).
	-- Set routing_panes only after tern.process.run returns ok (process is guaranteed spawned), so a
	-- 50 ms timer-budget abort anywhere earlier can never strand routing_panes without a live process.
	local finished = false
	local ok, err = pcall(tern.process.run, argv, { cwd = REPO_ROOT, timeout_ms = ROUTE_TIMEOUT_MS }, function(res)
		finished = true
		if hints_file then pcall(tern.fs.remove, hints_file) end
		if routing_panes[key] and routing_panes[key].token == token then
			routing_panes[key] = nil
		end
		local doc = nil
		if res.stdout ~= nil and res.stdout ~= "" then
			local okj, parsed = pcall(tern.json.decode, res.stdout)
			if okj and type(parsed) == "table" then
				doc = parsed
			end
		end
		if res.status == 0 and doc and doc.ok then
			watch_reroute(doc)
			if schedule.routes[key] == r then
				finish_stop(key, r.msg, true)
			end
			local title = "Routed to " .. target_name
			local model = str(doc.model)
			if model then
				title = title .. " (" .. model .. ")"
			end
			local w = short_writer(str(doc.handoff_writer))
			if w then
				title = title .. " · summary by " .. w
			end
			completed(id, "success", title, str(doc.summary) or target_name)
		elseif schedule.routes[key] == r and (res.timed_out or res.status == -1) then
			-- Tern killed it, but what it had started may still finish.
			if not settle_route(key, r, nil, id) then
				completed(id, "warning", "Route to " .. target_name .. " unclear · checking until " .. clock(routes_at + r.left), "Nothing is sent until then.")
			end
			return -- the status file says how far it got
		else
			local why = (doc and str(doc.error)) or one_line(str(res.stderr)) or "reroute failed"
			if schedule.routes[key] == r then
				settle_route(key, r, why, id)
			else
				completed(id, "error", "Route to " .. target_name .. " failed", why)
			end
		end
		table.insert(spent_status, status_path)
		save_schedule()
	end)
	if not ok then
		if hints_file then pcall(tern.fs.remove, hints_file) end
		if routing_panes[key] and routing_panes[key].token == token then
			routing_panes[key] = nil
		end
		report(cx, id, "error", "Couldn't run tern-orch reroute" .. restore_alarm(key, r), one_line(tostring(err)))
		return
	end
	if not finished then
		routing_panes[key] = { target = target, token = token, status_file = status_path }
	end
	publish(cx, true)
end

local function clean_parked(cx: any, id: string?): (number, number)
	if not cx or not cx.session or not cx.layout then
		record("error", "Couldn't clean parked panes", id)
		return 0, 0
	end
	local working: { [number]: boolean } = {}
	for _, a in last_list do
		if type(a) == "table" and a.pane ~= nil and str(a.state) == "working" then
			working[a.pane] = true
		end
	end
	local closed, skipped_working, failed = 0, 0, 0
	local sched_changed = false
	for pid in parked_panes(cx) do
		if working[pid] or route_busy(tostring(pid)) then
			skipped_working += 1
		else
			local ok = pcall(function()
				cx.layout:close(pid)
			end)
			if ok then
				closed += 1
				local key = tostring(pid)
				if schedule.items[key] ~= nil or schedule.routes[key] then
					schedule.items[key] = nil
					drop_route(key)
					sched_changed = true
				end
			else
				failed += 1
			end
		end
	end
	if sched_changed then
		save_schedule()
	end
	if failed > 0 then
		report(cx, id, "error", "Closed " .. closed .. " parked panes, " .. failed .. " failed", nil)
	elseif closed > 0 then
		local note = if skipped_working > 0 then ("Kept " .. tostring(skipped_working) .. " working.") else nil
		report(cx, id, "success", "Closed " .. tostring(closed) .. " parked pane" .. (if closed == 1 then "" else "s"), note)
	elseif skipped_working > 0 then
		report(cx, id, "info", "No idle parked panes", "Kept " .. tostring(skipped_working) .. " still working.")
	else
		report(cx, id, "info", "No parked panes to clean", nil)
	end
	return closed, skipped_working
end

local ALLOWED_START_COMMANDS = {
	["agy"] = true,
	["agy --mode auto"] = true,
	["codex"] = true,
	["codex --yolo"] = true,
	["claude"] = true,
	["omp"] = true,
}

local function safe_start_cwd(cwd: string?): boolean
	if not cwd or #cwd < 3 or #cwd > 260 then
		return false
	end
	local norm = string.lower((string.gsub(cwd, "/", "\\")))
	local root = string.lower((string.gsub(WORKSPACE, "/", "\\")))
	if root == "" then
		return false
	end
	if norm ~= root and string.sub(norm, 1, #root + 1) ~= root .. "\\" then
		return false
	end
	if string.find(norm, "..", 1, true) or string.find(norm, "\0", 1, true) then
		return false
	end
	for seg in string.gmatch(string.sub(norm, #root + 2), "[^\\]+") do
		if seg == "" or string.sub(seg, 1, 1) == "." or string.sub(seg, 1, 8) == "personal" or seg == "_scratch" or seg == "_toolchains" then
			return false
		end
	end
	return true
end

-- Whether another chat has this one's turn, or took over from it for good. The click is from an old view.
local function moved_away(key: string, a: any): boolean
	return superseded[key] == true or turn_moved(key, a)
end

local TURN_OPS = { now = true, arm = true, arm_in = true }

local function handle_requests(cx: any)
	local okl, names = pcall(tern.fs.list, REQUESTS)
	if not okl or type(names) ~= "table" then
		return
	end
	local want_refresh = false
	for _, name in names do
		local path = REQUESTS .. "/" .. name
		local okr, text = pcall(tern.fs.read, path, 16 * 1024)
		pcall(tern.fs.remove, path)
		local okj, req = false, nil
		if okr then
			okj, req = pcall(tern.json.decode, text)
		end
		if okj and type(req) == "table" then
			local key = tostring(req.pane or "")
			local a = find_agent(key)
			local id = str(req.id)
			local route = schedule.routes[key]
			local paused = if route and not route.over then route else nil
			if (req.op == "ask" and not (a and on_switched_off(a))) or req.op == "interrupt" or req.op == "stop" then
				local it = schedule.items[key] or (route and route.item)
				if it and it.auto then -- the owner is busy with this chat, even if it is missing right now
					-- Without proof the chat shows only a footer. The alarm knows which turn it was.
					finish_stop(key, if a and not a.unverified_footer then said_last(a) else nil)
				end
			end
			if req.op == "refresh" then
				last_refresh_id = id
				want_refresh = true
			elseif req.op == "rename_tabs" then
				rename_tabs(cx, id)
			elseif req.op == "ask" and a and str(req.text) then
				if on_switched_off(a) then
					report(cx, id, "warning", "OpenCode is switched off", "Route this chat to another model to carry on.")
				else
					local ok = pcall(function()
						cx.agents:ask(a.pane, req.text)
					end)
					if not ok then
						cx:toast("warning", "Send failed", "The agent's input isn't ready.")
					end
				end
			elseif req.op == "interrupt" and a then
				local ok = pcall(function()
					cx.agents:interrupt(a.pane)
				end)
				if not ok then
					cx:toast("warning", "Couldn't interrupt agent")
				end
			elseif req.op == "stop" and a then
				local ok = pcall(function()
					cx.agents:stop(a.pane)
				end)
				if not ok then
					cx:toast("warning", "Couldn't stop agent")
				end
			elseif req.op == "start" and str(req.cwd) and str(req.prompt) then
				local cmd = str(req.command)
				if safe_start_cwd(req.cwd) and (cmd == nil or ALLOWED_START_COMMANDS[cmd]) then
					local ok = pcall(function()
						cx.agents:start({ prompt = req.prompt, cwd = req.cwd, command = cmd })
					end)
					if not ok then
						cx:toast("warning", "Couldn't start agent")
					end
				else
					cx:toast("warning", "Blocked invalid start request")
				end
			elseif req.op == "auto" then
				schedule.auto = req.on == true
				save_schedule()
				record("success", if schedule.auto then "Auto-resume: ON" else "Auto-resume: OFF", id)
				publish(cx, true)
			elseif a and TURN_OPS[req.op] and on_switched_off(a) then
				report(cx, id, "warning", "OpenCode is switched off", "Route this chat to another model to carry on.")
			elseif a and (TURN_OPS[req.op] or req.op == "route") and moved_away(key, a) then
				report(cx, id, "warning", "This turn moved to another chat", "To use the old one anyway, type in its tab.")
			elseif route_busy(key) and TURN_OPS[req.op] then
				report(cx, id, "warning", "Already routing this session…", nil)
			elseif req.op == "cancel" and paused and not (str(req.stop_token) and req.stop_token ~= paused.msg) then
				-- Dismissing a route's alarm sends nothing, so it needs no proof of the stop.
				finish_stop(key, paused.msg)
				record("success", "Scheduled resume cancelled", id)
				publish(cx, true)
			elseif TURN_OPS[req.op] and a and a.unverified_footer then
				report(cx, id, "warning", "Can't confirm the quota stop", "Its saved chat can't be read right now. Try again in a minute, or type in its tab.")
			elseif (TURN_OPS[req.op] or req.op == "cancel") and a
				and (a.unverified_footer or req.stop_token ~= a.stop_token or (a.stop_token and not list_fresh)) then
				report(cx, id, "warning", "Session changed", "Refresh Sessions and try again.")
			elseif req.op == "arm" and a then
				if not is_agent_limited(a) then
					report(cx, id, "warning", "Not quota-limited", "Only sessions stopped by quota can be scheduled.")
				else
					local model = str(a.model)
					local provider = provider_of(model, str(a.command))
					local raw = str(a.delivery_error) or str(a.last_message)
					local reset = limits.manual_reset(raw, windows_of(provider), is_gemini(provider, model), os.time())
					if reset then
						arm(key, reset + RESET_SLACK_S, said_last(a), false)
					else
						request_quota_refresh()
						arm(key, os.time() + UNKNOWN_RETRY_S, said_last(a), true)
					end
					record("success", if reset then "Resume scheduled at reset" else "Retry scheduled in 30m", id)
					publish(cx, true)
				end
			elseif req.op == "arm_in" and a then
				if not is_agent_limited(a) then
					report(cx, id, "warning", "Not quota-limited", "Only sessions stopped by quota can be scheduled.")
				else
					local secs = tonumber(req.seconds) or 1800
					secs = math.clamp(secs, 60, 24 * 3600)
					arm(key, os.time() + secs, said_last(a), false)
					record("success", "Resume scheduled", id)
					publish(cx, true)
				end
			elseif req.op == "cancel" then
				finish_stop(key, if a then said_last(a) else nil)
				record("success", "Scheduled resume cancelled", id)
				publish(cx, true)
			elseif req.op == "now" and a then
				-- Cancellation also marks a stop handled. Only a successful send starts this cooldown.
				local recent = recent_resumes[key]
				if recent and recent.msg == said_last(a) and os.time() - recent.at < RESUME_COOLDOWN_S then
					report(cx, id, "info", "Already sent continue", nil)
				elseif a.stop_token then
					-- The scheduler rechecks this exact stop asynchronously before typing.
					arm(key, os.time(), a.stop_token, false)
					record("info", "Checking the quota stop before resuming", id)
					publish(cx, true)
				elseif not is_agent_limited(a) and (not schedule.items[key] or a.checking_stop) then
					report(cx, id, "warning", "Not quota-limited", "Open the tab directly to reply to a finished session.")
				else
					finish_stop(key, said_last(a))
					if resume_now(cx, key) then
						record("success", "Sent continue", id)
						publish(cx, true)
					else
						report(cx, id, "warning", "Couldn't resume yet", "The agent's input isn't ready.")
					end
				end
			elseif req.op == "route" and a and str(req.target) then
				route_session(cx, key, a, string.lower(req.target), id)
			elseif req.op == "clean_parked" then
				clean_parked(cx, id)
			elseif req.op == "arm" or req.op == "arm_in" or req.op == "now" or req.op == "route" then
				report(cx, id, "warning", "Session or route unavailable", nil)
			end
		end
	end
	if want_refresh then
		publish(cx, true)
	end
end

---------------------------------------------------------------------------
-- The scheduler
---------------------------------------------------------------------------

local function run_schedule(cx: any)
	if not list_fresh then
		return -- never type into a chat on old information
	end
	local live_panes, parked_map = session_pane_maps(cx)
	for _, entry in last_list do
		if type(entry) == "table" and entry.pane ~= nil then
			live_panes[entry.pane] = true
		end
	end
	local now = os.time()
	local changed = false
	for key, it in schedule.items do
		local a = find_agent(key)
		if it.auto and not (a and (said_last(a) or str(a.state) == "exited")) then
			-- Missing or blank, usually for a moment. Wait until it can be checked again, but not for good.
			if now - it.at > GIVE_UP_S then
				record("warning", "Gave up resuming an agent", nil, "Its input never became ready.")
				schedule.items[key] = nil
				changed = true
			end
		elseif not a or str(a.state) == "exited" then
			schedule.items[key] = nil
			changed = true
		elseif is_superseded(a.pane, str(a.state) or "unknown", is_delegate_pane(key), parked_map[a.pane] == true, live_panes) then
			schedule.items[key] = nil
			changed = true
		elseif type(it.at) == "number" and now >= it.at and (not it.tries_after or now >= it.tries_after) then
			if a.stop_token and (it.msg ~= a.stop_token or now - it.at > GIVE_UP_S) then
				finish_stop(key, it.msg)
				changed = true
				continue
			end
			if a.checking_stop or (a.stop_token and not a.stop_checked) then
				continue
			end
			if str(a.state) == "working" or on_switched_off(a) or not is_agent_limited(a) or (it.msg and it.msg ~= said_last(a)) or (it.auto and not auto_allowed(key, a)) then
				schedule.items[key] = nil
				changed = true
			elseif resume_now(cx, key) then
				finish_stop(key, said_last(a))
				changed = true
				local tab_names = live_tab_names(cx)
				local name = tab_names[a.pane] or short_model(str(a.model), str(a.command)) or "Agent"
				record("success", "Resumed " .. name, nil, nil)
				if not cx:notify({ title = "Resumed " .. name, body = "Sent \"" .. RESUME_TEXT .. "\".", id = "resume-" .. key, pane = a.pane }) then
					cx:toast("success", "Resumed " .. name, "Sent \"" .. RESUME_TEXT .. "\".")
				end
			elseif now - it.at > GIVE_UP_S then
				record("warning", "Gave up resuming an agent", nil, "Its input never became ready.")
				schedule.items[key] = nil
				changed = true
				cx:toast("warning", "Gave up resuming an agent", "Its input never became ready.")
			else
				it.tries_after = now + RETRY_S
				changed = true
			end
		end
	end
	if changed then
		save_schedule()
		publish(cx, true)
	end
end

local function run_reroute_wakes(cx: any)
	if not list_fresh or next(reroutes) == nil then
		return
	end
	local now = os.time()
	local changed = false
	for k, it in reroutes do
		if now - (tonumber(it.at) or 0) > REROUTE_KEEP_S then
			reroutes[k] = nil
			changed = true
		elseif not it.tries_after or now >= it.tries_after then
			local rpath = DELEGATE_JOBS .. it.delegate_id .. "/turn-" .. tostring(it.turn) .. "/result.json"
			if tern.fs.exists(rpath) then
				local okr, rtext = pcall(tern.fs.read, rpath, 64 * 1024)
				local okj, rdoc = false, nil
				if okr then
					okj, rdoc = pcall(tern.json.decode, rtext)
				end
				local status = if okj and type(rdoc) == "table" and str(rdoc.status) then rdoc.status else "finished"
				local target_pane = follow_moved_pane(it.parent_pane)
				local lead = find_agent(tostring(target_pane))
				if not lead or str(lead.state) == "exited" then
					reroutes[k] = nil
					changed = true
				elseif on_switched_off(lead) then
					it.tries_after = now + RETRY_S
					changed = true
				elseif str(lead.state) ~= "working" then
					local model_s = if it.model ~= "" then (" (" .. it.model .. ")") else ""
					local msg = "[Rerouted delegate] Delegate "
						.. it.delegate_id
						.. " was rerouted from "
						.. it.from
						.. " to "
						.. it.to
						.. model_s
						.. " and finished turn "
						.. tostring(it.turn)
						.. " ("
						.. status
						.. "). Read it with delegate_status(\""
						.. it.delegate_id
						.. "\")."
					local ok = pcall(function()
						cx.agents:ask(lead.pane, msg)
					end)
					if ok then
						reroutes[k] = nil
						changed = true
						if not cx:notify({
							title = "Notified lead for " .. it.delegate_id,
							body = "Turn " .. tostring(it.turn) .. " " .. status .. " on " .. it.to .. ".",
							id = "reroute-" .. k,
							pane = lead.pane,
						}) then
							cx:toast("success", "Notified lead for " .. it.delegate_id, "Turn " .. tostring(it.turn) .. " " .. status)
						end
					elseif it.done_at and now - it.done_at > GIVE_UP_S then
						reroutes[k] = nil
						changed = true
					else
						it.done_at = it.done_at or now
						it.tries_after = now + RETRY_S
						changed = true
					end
				end
			end
		end
	end
	if changed then
		save_reroutes()
	end
end

---------------------------------------------------------------------------
-- Wiring & commands
---------------------------------------------------------------------------

local function open_sessions(cx: any)
	for _, pane in cx.session:panes() do
		if pane.block == "inbox.inbox" then
			cx.layout:focus(pane.pane)
			return
		end
	end
	if cx:new_block("inbox.inbox", nil, "tab") == nil then
		cx:toast("error", "Session Manager is not loaded on this host")
	end
end

local function open_usage(cx: any)
	for _, pane in cx.session:panes() do
		if pane.block == "quota.usage" then
			cx.layout:focus(pane.pane)
			return
		end
	end
	local ok = pcall(tern.fs.write, QUOTA_OPEN_FILE, tostring(os.time()))
	if not ok then
		cx:toast("error", "AI Quota plugin is not linked")
	end
end

-- The owner's pages stay on top of each session's tabs, in this order. Tabs with splits are left alone.
-- Tern picks a tab's icon from its page's title and has none for plugins, so each page is titled after a
-- program with a fitting icon (htop, k9s, btop) and the name people see is put on the tab here.
local PINNED = { "inbox.inbox", "quota.usage", "history.usage" }
local NAMES = { "Sessions", "Usage Limits", "Usage History" }

-- Another plugin's page joins them by writing pages/<id>.json here: { "block": "id.block", "name": "Name" }.
local pages_at = 0
local function read_pages()
	if os.time() - pages_at < 10 then
		return
	end
	pages_at = os.time()
	local ok, files = pcall(tern.fs.list, DATA .. "/pages")
	if not ok or type(files) ~= "table" then
		return
	end
	table.sort(files)
	for _, file in files do
		local okp, page = pcall(function() return tern.json.decode(tern.fs.read(DATA .. "/pages/" .. file, 1024)) end)
		if okp and type(page) == "table" and type(page.block) == "string" and type(page.name) == "string"
			and not table.find(PINNED, page.block) then
			table.insert(PINNED, page.block)
			table.insert(NAMES, page.name)
		end
	end
end

-- The Sessions page leaves how many chats need the owner in this file.
local function waiting(): string
	local ok, count = pcall(tern.fs.read, DATA .. "/waiting")
	return if ok and tonumber(count) and tonumber(count) > 0 then " (" .. count .. ")" else ""
end

local function pin_pages(cx: any)
	read_pages()
	local page = {}
	for _, pane in cx.session:panes() do
		page[pane.pane] = table.find(PINNED, pane.block)
	end
	local sessions = {}
	for _, tab in cx.session:tabs() do
		sessions[tab.session] = sessions[tab.session] or {}
		table.insert(sessions[tab.session], tab)
	end
	for _, tabs in sessions do
		table.sort(tabs, function(a, b) return a.position < b.position end)
		local pinned = {}
		for i, tab in tabs do
			local rank = if tab.panes == 1 then page[tab.pane] else nil
			if rank then
				table.insert(pinned, { tab = tab, rank = rank, at = i })
			end
		end
		table.sort(pinned, function(a, b) return if a.rank == b.rank then a.at < b.at else a.rank < b.rank end)
		for i, p in pinned do
			if tabs[i] ~= p.tab then
				table.remove(tabs, table.find(tabs, p.tab))
				table.insert(tabs, i, p.tab)
				cx.layout:order_tab(p.tab.id, i)
			end
		end
		for _, p in pinned do
			local base, name = NAMES[p.rank], p.tab.name or ""
			local want = if p.rank == 1 then base .. waiting() else base
			-- A name the owner typed stays.
			if name ~= want and (name == "" or string.sub(name, 1, #base) == base) then
				cx.layout:name_tab(p.tab.id, want)
			end
		end
	end
end

local function tick(cx: any)
	tern.timer(500, tick)
	if not cx then
		return
	end
	in_tick = true
	table.clear(tick_moved)
	local force_pub = pending_publish
	pending_publish = false
	pcall(flush_pending, cx)
	pcall(pin_pages, cx)
	pcall(settle_routes)
	pcall(publish, cx, force_pub)
	pcall(look_for_settled, os.time())
	pcall(handle_requests, cx)
	pcall(run_schedule, cx)
	pcall(run_reroute_wakes, cx)
	if tern.fs.exists(REQUEST_OPEN) and pcall(tern.fs.remove, REQUEST_OPEN) then
		pcall(open_sessions, cx)
	end
	local open_in = DATA .. "/open-inbox"
	if tern.fs.exists(open_in) and pcall(tern.fs.remove, open_in) then
		pcall(open_sessions, cx)
	end
	local open_us = DATA .. "/open-usage"
	if tern.fs.exists(open_us) and pcall(tern.fs.remove, open_us) then
		pcall(open_usage, cx)
	end
	in_tick = false
	table.clear(tick_moved)
end

tern.on("window_start", function(cx)
	pcall(tern.fs.mkdir, REQUESTS)
	pcall(publish, cx, true)
end)

tern.on("agent_state", function(_ev, cx)
	pcall(publish, cx, false)
end)

tern.on("agent_finished", function(_ev, cx)
	pcall(publish, cx, false)
end)

pcall(tern.fs.mkdir, REQUESTS)
tern.timer(500, tick)

tern.command({
	id = "rename_tabs",
	title = "Session Manager: Rename all agent tabs",
	icon = "tag",
	run = function(cx) rename_tabs(cx, nil) end,
})

tern.command({
	id = "open",
	title = "Session Manager: Open Sessions",
	icon = "inbox",
	run = open_sessions,
})

tern.command({
	id = "toggle_auto",
	title = "Session Manager: Toggle Auto-continue on quota reset",
	icon = "clock",
	run = function(cx)
		schedule.auto = not schedule.auto
		record("success", if schedule.auto then "Auto-resume: ON" else "Auto-resume: OFF", nil)
		save_schedule()
		publish(cx, true)
		cx:toast(
			"info",
			if schedule.auto
				then "Auto-continue ON: quota-limited turns will resume at reset"
				else "Auto-continue OFF: manual arming per session"
		)
	end,
})

tern.command({
	id = "clean_parked",
	title = "Session Manager: Clean idle parked panes",
	icon = "trash",
	run = function(cx)
		clean_parked(cx, nil)
	end,
})
