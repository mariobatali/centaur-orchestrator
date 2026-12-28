--!strict
-- Downloads: the files agents sent the owner (send_file.py keeps the list and serves them). Tern's own browser can't
-- save a file, and Tern opens web links in it. Any other kind of link goes to the device, so on a phone Save uses
-- Chrome's own kind, and Chrome does the saving. Sandboxed agents drop requests into .send-queue/, which this plugin
-- drains on the host without needing elevated permissions.

local ui = tern.ui
local LOOK_S = 3
local WAKE_S = 120
local HISTORY_S = 7 * 24 * 3600
local MAX_EXPIRED = 15
local HOME = tern.getenv("SEND_FILE_HOME") or ((tern.getenv("LOCALAPPDATA") or "") .. "/send-file")
local SCRIPT = tern.plugin.dir .. "/send_file.py"
-- Beside this folder, because Tern reloads a plugin when a file inside it changes.
local QUEUE = tern.getenv("SEND_FILE_QUEUE") or string.gsub(tern.plugin.dir, "[/\\][^/\\]+[/\\]?$", "") .. "/.send-queue"

local pages: { [any]: any } = {}
local address = ""
local devices: { [string]: string } = {} -- a connection to Tern -> "here", "android", "macOS"...
local files: { any } = {}
local expired: { any } = {}
local reopening: { [string]: boolean } = {}
local draining = false
local shown = ""
local woken = 0
local trouble: string? = nil

local function encoded(text: string): string
	return (string.gsub(text, "[^%w%-%._~]", function(c)
		return string.format("%%%02X", string.byte(c))
	end))
end
local function name_of(path: string): string
	return string.match(path, "[^/\\]+$") or path
end
local function render()
	for _, cx in pages do
		cx:render()
	end
end

local function time_left(ends: number): string
	local mins = math.max(1, math.ceil((ends - os.time()) / 60))
	if mins >= 60 then
		local hrs = math.floor(mins / 60)
		local rem = mins % 60
		return if rem == 0 then `{hrs} h left` else `{hrs} h {rem} min left`
	end
	return `{mins} min left`
end

local function look()
	local ok, saved = pcall(function()
		return tern.json.decode(tern.fs.read(HOME .. "/links.json", 1024 * 1024))
	end)
	local now = os.time()
	local active, old = {}, {}
	for token, link in if ok and type(saved) == "table" then saved else {} do
		if type(link) == "table" and type(link.path) == "string" and type(link["until"]) == "number"
			and string.match(tostring(token), "^[%w_%-]+$") and tern.fs.exists(link.path) then
			local item = { token = token, path = link.path, ends = link["until"], size = link.size }
			if link["until"] > now then
				table.insert(active, item)
			elseif link["until"] > now - HISTORY_S then
				table.insert(old, item)
			end
		end
	end
	table.sort(active, function(a, b) return a.ends > b.ends end)
	table.sort(old, function(a, b) return a.ends > b.ends end)
	while #old > MAX_EXPIRED do
		table.remove(old)
	end
	local sig = {}
	for _, f in active do
		table.insert(sig, `A:{f.token}:{math.ceil((f.ends - now) / 60)}`)
	end
	for _, f in old do
		table.insert(sig, `E:{f.token}:{if reopening[f.token] then "1" else "0"}`)
	end
	files, expired = active, old
	local key = table.concat(sig, " ")
	if key ~= shown then
		shown = key
		render()
	end
end

local function run_send(args: string, done: (boolean, any, string?) -> ())
	local cmd = `uv run --offline --no-project python '{SCRIPT}' {args}; exit $LASTEXITCODE`
	local ok, why = pcall(tern.process.run, { "pwsh", "-NoLogo", "-Command", cmd },
		{ cwd = tern.plugin.data, timeout_ms = 60000 }, function(r)
			local good, doc = pcall(tern.json.decode, string.match(r.stdout or "", "{.*}") or "")
			if r.status == 0 and good and type(doc) == "table" then
				address, devices, trouble = tostring(doc.address or ""), doc.devices or {}, nil
				done(true, doc, nil)
			else
				local err = string.sub(string.match(r.stderr or "", "[^\r\n]+") or "the file server didn't answer", 1, 200)
				trouble = err
				done(false, nil, err)
			end
		end)
	if not ok then
		local err = string.sub(tostring(why), 1, 200)
		trouble = err
		done(false, nil, err)
	end
end

-- Starts the file server if it should run, and learns its address and who is connected.
local function wake()
	woken = os.time()
	run_send("--page", function()
		render()
	end)
end

-- Picks up files queued by sandboxed agents without requiring elevated prompts.
local function drain_queue()
	if draining then
		return
	end
	local ok, items = pcall(tern.fs.list, QUEUE)
	if not ok or type(items) ~= "table" then
		return
	end
	local has_drop = false
	for _, entry in items do
		if type(entry) == "string" and string.match(entry, "%.json$") then
			has_drop = true
			break
		end
	end
	if not has_drop then
		return
	end
	draining = true
	run_send("--drain", function()
		draining = false
		woken = os.time()
		look()
		render()
	end)
end

local function active_row(f: any): any
	local kids = {}
	local kind = string.lower(string.match(f.path, "%.(%w+)$") or "")
	if table.find({ "png", "jpg", "jpeg", "webp", "gif" }, kind) then
		table.insert(kids, ui.node("media", { path = f.path, max = { h = "14lines" } }))
	end
	local size = if type(f.size) == "number" then string.format("%.1f MB, ", f.size / 1e6) else ""
	table.insert(kids, ui.text({ ui.span(name_of(f.path), "strong"), ui.span(`  {size}{time_left(f.ends)}`, "muted") }))
	table.insert(kids, ui.node("row", { key = "bar", gap = "sm" }, {
		ui.button("Save", { key = "save", icon = "download", variant = "primary", actions = { click = "save:" .. f.token } }),
		ui.button("View", { key = "view", actions = { click = "view:" .. f.token } }),
	}))
	return ui.card(nil, kids, { key = f.token })
end

local function expired_row(f: any): any
	local size = if type(f.size) == "number" then string.format("%.1f MB · ", f.size / 1e6) else ""
	local busy = reopening[f.token] == true
	local kids = {
		ui.text({ ui.span(name_of(f.path), "strong"), ui.span(`  {size}expired`, "muted") }),
		ui.node("row", { key = "bar", gap = "sm" }, {
			ui.button("Re-request (1 h)", { key = "reopen", icon = "repeat", busy = busy, disabled = busy, actions = { click = "reopen:" .. f.token } }),
			ui.button("View", { key = "view", actions = { click = "view:" .. f.token } }),
		}),
	}
	return ui.card(nil, kids, { key = "exp:" .. f.token })
end

local function view(): any
	local kids = { ui.text(ui.span("Downloads", "title")) }
	if trouble then
		table.insert(kids, ui.card("Can't save right now", { ui.text(trouble) }, { key = "trouble", tone = "error" }))
	end
	for _, f in files do
		table.insert(kids, active_row(f))
	end
	if #files == 0 and #expired == 0 then
		table.insert(kids, ui.text(ui.span("Nothing here. Ask any agent to send you a file.", "muted")))
	elseif #files == 0 then
		table.insert(kids, ui.text(ui.span("No active links right now. Tap Re-request below to open one for 1 hour.", "muted")))
	end
	if #expired > 0 then
		table.insert(kids, ui.text(ui.span("Expired", "muted")))
		for _, f in expired do
			table.insert(kids, expired_row(f))
		end
	end
	return { main = ui.col(kids) }
end

tern.block.define("page", {
	font = "sans",
	title = function() return "docker" end, -- Colourful tile for the tab icon; sessions/window.luau names the tab.
	init = function(cx)
		pages[cx.pane] = cx
		drain_queue()
		look()
		wake()
		return {}
	end,
	unmount = function(_s, cx)
		if pages[cx.pane] == cx then
			pages[cx.pane] = nil
		end
	end,
	view = view,
	event = function(_s, ev, cx)
		if ev.ev ~= "action" then
			return
		end
		local what, token = string.match(tostring(ev.act), "^(%w+):([%w_%-]+)$")
		if not what or not token then
			return
		end
		if what == "reopen" then
			for _, f in expired do
				if f.token == token and not reopening[token] then
					reopening[token] = true
					render()
					local label = name_of(f.path)
					run_send("--reopen " .. token, function(ok, _doc, err)
						reopening[token] = nil
						woken = os.time()
						look()
						render()
						if ok then
							cx:toast("info", "Ready for 1 h", label)
						else
							cx:toast("error", "Couldn't re-request", err or label)
						end
					end)
					return
				end
			end
			return
		end
		for _, f in files do
			if f.token == token then
				local device = devices[tostring(ev.client)] or "phone" -- one that just connected
				pcall(tern.fs.write, tern.plugin.data .. "/tap.txt", `{os.date("%H:%M:%S")} {what} client {tostring(ev.client)} = {device}`)
				if what == "view" or device == "here" then
					cx:open(f.path)
				elseif address == "" then
					cx:toast("info", "Getting ready", "Tap Save again in a moment")
					wake()
				else
					local link = `{address}/{f.token}/{encoded(name_of(f.path))}`
					cx:open(if device == "android" or device == "phone" then "googlechrome://navigate?url=" .. link else link)
					cx:toast("info", "Saving in Chrome", name_of(f.path))
				end
				return
			end
		end
		if what == "view" then
			for _, f in expired do
				if f.token == token then
					cx:open(f.path)
					return
				end
			end
		end
	end,
})

local function tick()
	drain_queue()
	if next(pages) then
		look()
		if os.time() - woken >= WAKE_S then
			wake()
		end
	end
	tern.timer(LOOK_S * 1000, tick)
end
tern.timer(1000, tick)

-- The sessions plugin keeps the owner's pages on top and gives them their names.
local their = string.gsub(tern.plugin.data, "[^/\\]+$", "") .. "inbox/pages"
if tern.fs.exists(their) then
	pcall(tern.fs.write, their .. "/saves.json", tern.json.encode({ block = "saves.page", name = "Downloads" }))
end
