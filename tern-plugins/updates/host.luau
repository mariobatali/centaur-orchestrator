--!strict
-- Updates: shows what `cent-orc updates` finds, and runs it every few hours. Claude Code, Codex and
-- Antigravity are updated here, only while idle where that matters (updates.py decides). Tern on a
-- phone can't be reached, so its button opens the download on the device that tapped it.

local ui = tern.ui
local EVERY_S = 3 * 60 * 60
local APPLY_MAX_S = 30 * 60

local pages: { [any]: any } = {}
local checking = false

local function get(key: string, kind: string): any
	local ok, v = pcall(tern.kv.get, key)
	return if ok and type(v) == kind then v else nil
end
local function set(key: string, value: any)
	pcall(tern.kv.set, key, value)
end
local function auto(): boolean
	return get("auto", "boolean") ~= false
end
-- Saved, because an update outlives a reload of this plugin and must not be started twice.
local function applying(): boolean
	return os.time() - (get("applying", "number") or 0) < APPLY_MAX_S
end

local function render()
	for _, cx in pages do
		cx:render()
	end
end

-- Through the owner's shell, as in a tab: Tern's own PATH can lack what the shell's startup file adds.
local function shell(line: string): { string }
	if tern.runtime.os == "windows" then
		return { "pwsh", "-NoLogo", "-Command", line .. "; exit $LASTEXITCODE" }
	end
	return { tern.getenv("SHELL") or "/bin/sh", "-lc", line }
end

-- `centaur` is the older name of `cent-orc`, and the one every install has.
local function centaur(args: string, timeout_s: number, done: (string?, string?) -> ())
	local ok, why = pcall(tern.process.run, shell("centaur updates " .. args),
		{ cwd = tern.plugin.data, timeout_ms = timeout_s * 1000 }, function(r)
			if r.status == 0 then
				done(r.stdout, nil)
			else
				done(nil, string.sub(string.match(r.stderr or "", "[^\r\n]+") or "it stopped early", 1, 200))
			end
		end)
	if not ok then
		done(nil, string.sub(tostring(why), 1, 200))
	end
end

local function check(after: (() -> ())?)
	if checking then
		return
	end
	checking = true
	render()
	centaur("--json", 90, function(out, why)
		checking = false
		local ok, apps = pcall(tern.json.decode, string.match(out or "", "%[{.*}%]") or "") -- a startup file may print too
		local good = out and ok and type(apps) == "table"
		if good then
			set("apps", apps)
		end
		set("failed", if good then nil else why or "the answer couldn't be read")
		set("checked", os.time())
		render()
		if after and good then
			after()
		end
	end)
end

local function apply(ids: { string })
	if applying() then
		return
	end
	set("applying", os.time())
	render()
	local args = "--apply"
	for _, id in ids do
		args ..= " " .. string.gsub(id, "%W", "")
	end
	centaur(args, APPLY_MAX_S, function(out, why)
		set("applying", nil)
		set("said", os.date("%b %d, %H:%M") .. "\n" .. (if out then (string.gsub(out, "\r", "")) else "Not updated: " .. tostring(why)))
		check()
	end)
end

local function wants_update(app: any): boolean
	return app.can_update == true and app.behind ~= false
end

-- Page parts -----------------------------------------------------------------
-- The phone app ignores updates.css, so everything that holds the page together is a prop here: sizes come in
-- lines and cells, dividers are Tern's own rules. The same look as the Sessions page (../sessions).

local TAP_H = { h = "2.75lines" } -- at least 44px, for a thumb
local TAP = { w = "6.2ch", h = TAP_H.h }
local SLIM = { h = "2.1lines" } -- the filled buttons

local function text(key: string, spans: any, props: any?): any
	local n = ui.text(spans)
	n.p = n.p or {}
	n.p.key = key
	for k, v in props or {} do n.p[k] = v end
	return n
end

local function sub(key: string, spans: any): any
	return text(key, spans, { role = "ledger-sub" })
end

local function heading(key: string, title: string, about: string?): any
	local spans = { ui.span(title, "title strong") }
	if about then table.insert(spans, ui.span("  " .. about, "muted")) end
	return ui.node("row", { key = key, role = "ledger-head", align = "center", min = { h = "2.1lines" } }, {
		text("label", spans, { grow = 1, basis = 0 }),
	})
end

local function row_divider(key: string): any
	return ui.node("rule", { key = key, role = "ledger-div", max = { h = "0.55lines" } })
end

local function section_divider(key: string): any
	return ui.node("rule", { key = key, role = "ledger-sec-div", max = { h = "1.1lines" } })
end

-- What it is and what is known about it, then its button or its version on the right edge.
local function ledger_row(key: string, what: { any }, side: any?, height: string?): any
	local kids = { ui.node("col", { key = "what", grow = 1, basis = 0 }, what) }
	if side then table.insert(kids, side) end
	return ui.node("row", { key = key, role = "ledger-row", gap = "md", align = "center", min = { h = height or "2.4lines" } }, kids)
end

local function app_row(app: any): any
	local have, latest, note = app.have or "", app.latest or "", app.note or ""
	local button: any = nil
	if app.behind and (app.link or "") ~= "" then
		button = ui.button("Download", { key = "get", icon = "download", variant = "default", min = SLIM, shrink = 0,
			title = "Download on this phone", actions = { click = "get" } })
	elseif app.can_update and app.behind ~= false then
		button = ui.button("Update", { key = "up", variant = if app.behind then "default" else "quiet", min = if app.behind then SLIM else TAP_H, shrink = 0, disabled = applying(),
			title = if app.behind then nil else "Check and update", actions = { click = "up:" .. app.id } })
	end

	local about, side = {}, button
	if app.behind then
		if have ~= "" then table.insert(about, ui.span(have .. " → ", "muted")) end
		table.insert(about, ui.span(latest, "warning strong"))
	elseif have ~= "" and button then
		table.insert(about, ui.span(have, "muted"))
	elseif have ~= "" then -- no button, so the right edge is free for it
		side = text("version", ui.span(have, "muted"), { shrink = 0, wrap = "none", role = "ledger-sub" })
	end
	if note ~= "" then
		table.insert(about, ui.span((if #about > 0 then " · " else "") .. note, "muted"))
	end

	local what = { text("name", ui.span(app.name, "strong"), { role = "ledger-title" }) }
	if #about > 0 then table.insert(what, sub("about", about)) end
	if button and (app.link or "") ~= "" then
		table.insert(what, sub("where", ui.span("Downloads on the device you tap", "muted")))
	end
	return ledger_row(app.id, what, side, if button or #about > 0 then nil else "1.8lines")
end

local function add_group(kids: { any }, key: string, title: string?, apps: { any })
	if #apps == 0 then return end
	if title then
		table.insert(kids, section_divider(key .. "-sec"))
		table.insert(kids, heading(key, title))
	end
	for i, app in apps do
		if i > 1 then table.insert(kids, row_divider("div-" .. app.id)) end
		table.insert(kids, app_row(app))
	end
end

local function view(): any
	local at, failed = get("checked", "number"), get("failed", "string")
	local waiting, manual, unsure, current = {}, {}, {}, {}
	for _, app in get("apps", "table") or {} do
		local here = (app.link or "") ~= "" or app.can_update
		table.insert(if app.behind == false then current elseif not app.behind then unsure elseif here then waiting else manual, app)
	end
	for _, app in manual do -- the ones with a button come first
		table.insert(waiting, app)
	end

	-- The headline is the answer. An old list says nothing about today, so a failed check can't say "up to date".
	local title = if #waiting == 1 then "1 update waiting" elseif #waiting > 1 then `{#waiting} updates waiting`
		elseif #current > 0 and #unsure == 0 and not failed then "Everything is up to date"
		elseif #current > 0 and not failed then "No updates waiting" else "Updates"
	if failed and #waiting > 0 then title ..= " at the last check" end
	local status = if checking then "Checking…" elseif applying() then "Updating…" elseif at then os.date("Checked %b %d, %H:%M", at) else ""
	local kids: { any } = {
		ui.node("row", { key = "header", role = "ledger-top", gap = "sm", align = "center", min = TAP_H }, {
			ui.node("col", { key = "head", grow = 1, basis = 0 }, {
				text("title", ui.span(title, "title strong")),
				sub("status", ui.span(status, if applying() and not checking then "accent" else "muted")),
			}),
			ui.button("Sessions", { key = "sessions", icon = "inbox", variant = "quiet", min = TAP_H, shrink = 0,
				title = "Open Sessions", actions = { click = "sessions" } }),
			ui.button("", { key = "check", icon = "repeat", variant = "quiet", min = TAP, shrink = 0, busy = checking,
				title = if checking then "Checking…" else "Check now", aria = "Check now", actions = { click = "check" } }),
		}),
	}
	if failed then
		table.insert(kids, ui.node("row", { key = "failed", gap = "sm", align = "start" }, {
			ui.node("icon", { key = "ic", name = "warn", tone = "error" }),
			text("why", { ui.span("Couldn't check  ", "strong error"), ui.span(failed, "") }, { grow = 1, basis = 0 }),
		}))
	end
	if #waiting > 0 then
		table.insert(kids, ui.node("spacer", { key = "head-gap", size = "xs" }))
	end
	add_group(kids, "waiting", nil, waiting)
	add_group(kids, "unsure", "Can't tell", unsure)
	add_group(kids, "current", "Up to date", current)

	table.insert(kids, section_divider("auto-sec"))
	table.insert(kids, ledger_row("automatic", {
		text("name", ui.span("Automatic updates", "strong"), { role = "ledger-title" }),
		sub("note", ui.span("Claude Code any time, Codex and Antigravity while idle", "muted")),
	}, ui.node("tabs", { key = "auto", variant = "segmented", items = { { id = "off", label = "Off" }, { id = "on", label = "On" } }, shrink = 0,
		active = if auto() then "on" else "off", title = "Claude Code can update while it runs. Codex and Antigravity wait until they are idle" })))

	local said = get("said", "string")
	if said then
		local when, what = string.match(said, "^([^\n]*)\n(.*)$")
		table.insert(kids, section_divider("said-sec"))
		table.insert(kids, heading("said", "Last update", when))
		table.insert(kids, text("said-text", ui.span(what or said, if string.find(said, "Not updated: ", 1, true) then "error" else "")))
	end
	-- One child, because Tern spaces the page root's own children far apart.
	return { main = ui.col({ ui.node("col", { key = "ledger", role = "ledger", gap = "xs" }, kids) }) }
end

tern.block.define("page", {
	font = "sans",
	title = function() return "brew" end, -- For the icon; window.luau names the tab.
	init = function(cx)
		pages[cx.pane] = cx
		if os.time() - (get("checked", "number") or 0) > 60 then
			check()
		end
		return {}
	end,
	unmount = function(_s, cx)
		if pages[cx.pane] == cx then
			pages[cx.pane] = nil
		end
	end,
	view = view,
	key = function(_s, key)
		if key.ctrl or key.alt or key.meta or (key.text or key.name) ~= "r" then
			return false
		end
		check()
		return true
	end,
	event = function(_s, ev, cx)
		if ev.ev == "select" then
			local on = ev.item == "on"
			if string.find(tostring(ev.id), "%.auto$") and (on or ev.item == "off") and on ~= auto() then
				set("auto", on)
				render()
			end
			return
		elseif ev.ev ~= "action" then
			return
		end
		local act = tostring(ev.act)
		if act == "check" then
			check()
		elseif act == "sessions" then
			if not pcall(tern.fs.write, tern.plugin.data .. "/../inbox/open-inbox", tostring(os.time())) then
				cx:toast("error", "Link Sessions to open its tab")
			end
		elseif act == "get" then
			for _, app in get("apps", "table") or {} do
				if app.id == "phone" and string.match(app.link or "", "^https://") then
					cx:open(app.link)
					cx:toast("info", "Downloading in the browser", "Open the file to install it, then open Tern again")
				end
			end
		elseif string.sub(act, 1, 3) == "up:" then
			apply({ string.sub(act, 4) })
		end
		cx:render()
	end,
})

local function tick()
	-- Its own clock: opening the page checks too, and must not put this off.
	if not checking and os.time() - (get("rounds", "number") or 0) >= EVERY_S then
		set("rounds", os.time())
		check(function()
			for _, app in get("apps", "table") or {} do
				if auto() and wants_update(app) then
					apply({}) -- all of them that are idle
					return
				end
			end
		end)
	end
	tern.timer(60 * 1000, tick)
end
tern.timer(30 * 1000, tick)
-- The callback of an update that was running went with the old plugin.
tern.on("process_exit", function()
	if applying() then
		set("applying", nil)
		check()
	end
end)
