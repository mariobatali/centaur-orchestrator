--!strict
-- Usage History: the long view behind the at-a-glance Usage Limits tab. history.mjs reads the logs the
-- agents already wrote into a ledger that is never trimmed; this half runs it and draws the page.

local ui = tern.ui
local SUMMARY = tern.plugin.data .. "/summary.json"
local CUSTOM = tern.plugin.data .. "/custom.json"
local OPEN_S, IDLE_S = 5 * 60, 60 * 60 -- how often to read new calls: page open, page closed

local PROVIDERS = {
	{ id = "claude", name = "Claude Code", short = "Claude", icon = "provider-anthropic" },
	{ id = "codex", name = "Codex", short = "Codex", icon = "provider-openai" },
	{ id = "antigravity", name = "Antigravity", short = "Antigravity", icon = "provider-google" },
	{ id = "omp", name = "OMP", short = "OMP", icon = "app-omp" },
}
local STACK = { "codex", "claude", "antigravity", "omp" } -- bottom to top; history.css colours them in this order
local RANGES = { { "24h", "24h" }, { "7d", "7d" }, { "14d", "14d" }, { "30d", "30d" }, { "90d", "90d" }, { "1y", "1y" }, { "all", "All" }, { "custom", "Custom" } }
local MONTHS = { "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec" }
local TOP = 10
local NARROW = 80 -- columns; a phone has about 43

local by_id: { [string]: any } = {}
for _, p in PROVIDERS do
	by_id[p.id] = p
end
local valid_range: { [string]: boolean } = {}
for _, r in RANGES do
	valid_range[r[1]] = true
end

local pages: { [any]: any } = {}
local doc: any = nil
local custom_doc: any = nil
local busy, failed, last_run, missing_scan_at = false, nil :: string?, 0, -1
local custom_busy, custom_failed, custom_gen, custom_applied_gen = false, nil :: string?, 0, 0
local custom_wanted: { from: string, to: string }? = nil

-- Text -----------------------------------------------------------------------

local function commas(s: string): string
	local n
	repeat
		s, n = string.gsub(s, "^(%d+)(%d%d%d)", "%1,%2")
	until n == 0
	return s
end

local function usd(v: number): string
	if v > 0 and v < 0.01 then
		return "<$0.01"
	end
	return "$" .. commas(string.format("%.2f", v))
end

-- 1.90B, 523M, 46.9M, 812k: three figures at most.
local function short(n: number): string
	for _, u in { { 1e9, "B" }, { 1e6, "M" }, { 1e3, "k" } } do
		if n >= u[1] :: number * 0.9995 then
			local v = n / (u[1] :: number)
			return string.format(if v < 9.995 then "%.2f" elseif v < 99.95 then "%.1f" else "%.0f", v) .. (u[2] :: string)
		end
	end
	return tostring(math.floor(n))
end

local function share(part: number, whole: number): string
	return if whole > 0 then string.format("%.1f%%", 100 * part / whole) else "0%"
end

local function count(n: number, one: string): string
	return commas(tostring(n)) .. " " .. one .. (if n == 1 then "" else "s")
end

local function node(kind: string, props: any, kids: any?): any
	return ui.node(kind, props, kids)
end

local function role(n: any, name: string, key: string?): any
	n.p = n.p or {}
	n.p.role, n.p.key = name, key
	return n
end

-- Dates (DST-safe local noon arithmetic) --------------------------------------

local function iso_today(): string
	return os.date("%Y-%m-%d") :: string
end

local function parse_iso(s: any): (number?, number?, number?)
	if type(s) ~= "string" then
		return nil, nil, nil
	end
	local ys, ms, ds = string.match(s, "^(%d%d%d%d)%-(%d%d)%-(%d%d)$")
	if not ys or not ms or not ds then
		return nil, nil, nil
	end
	local y, m, d = tonumber(ys), tonumber(ms), tonumber(ds)
	if not y or not m or not d or m < 1 or m > 12 or d < 1 or d > 31 then
		return nil, nil, nil
	end
	local ok, t = pcall(os.time, { year = y, month = m, day = d, hour = 12 } :: any)
	if not ok or os.date("%Y-%m-%d", t) ~= s then
		return nil, nil, nil
	end
	return y, m, d
end

local function shift_iso(iso: string, days: number): string
	local y, m, d = parse_iso(iso)
	if not y or not m or not d then
		return iso_today()
	end
	local t = os.time({ year = y, month = m, day = d, hour = 12 }) + days * 86400
	return os.date("%Y-%m-%d", t) :: string
end

local function days_between(a: string, b: string): number
	local y1, m1, d1 = parse_iso(a)
	local y2, m2, d2 = parse_iso(b)
	if not y1 or not m1 or not d1 or not y2 or not m2 or not d2 then
		return 0
	end
	local t1 = os.time({ year = y1, month = m1, day = d1, hour = 12 })
	local t2 = os.time({ year = y2, month = m2, day = d2, hour = 12 })
	return math.floor((t2 - t1) / 86400 + 0.5)
end

local function fmt_iso(iso: string, show_year: boolean): string
	local y, m, d = parse_iso(iso)
	if not y or not m or not d then
		return iso
	end
	return MONTHS[m] .. " " .. tostring(d) .. (if show_year then ", " .. tostring(y) else "")
end

local function clamp_custom(from_iso: any, to_iso: any, today: string): (string, string)
	local f: string = if parse_iso(from_iso) then from_iso else shift_iso(today, -13)
	local t: string = if parse_iso(to_iso) then to_iso else today
	if t > today then t = today end
	if f > today then f = today end
	if f > t then f = t end
	return f, t
end

-- history.mjs paints Codex and one cost type nearly white, which a light theme swallows, and a page can't tell
-- which theme a phone uses. So the palette is swapped for one that reads on both: a PNG keeps it in one
-- chunk of eleven colours, in the order of INK there. Any other picture passes through as it is.
local PALETTE = "\0\0\0\128\132\142\128\132\142"
	.. "\127\134\146\217\113\63\139\122\209\31\150\141" -- codex, claude, antigravity, omp
	.. "\74\143\214\192\127\30\168\108\193\58\154\98" -- input, cache read, cache write, output
local FAINT = PALETTE .. string.sub(PALETTE, 10, 21) -- the chart has the four apps a second time, see-through

local function crc32(bytes: string): number
	local c = 0xFFFFFFFF
	for i = 1, #bytes do
		c = bit32.bxor(c, string.byte(bytes, i))
		for _ = 1, 8 do
			c = bit32.bxor(bit32.rshift(c, 1), if bit32.band(c, 1) == 1 then 0xEDB88320 else 0)
		end
	end
	return bit32.bxor(c, 0xFFFFFFFF)
end

local function recolor(png: string): string
	local at = string.find(png, "PLTE", 1, true)
	local size = if at then string.sub(png, at - 4, at - 1) else ""
	local colors = if size == string.pack(">I4", #PALETTE) then PALETTE elseif size == string.pack(">I4", #FAINT) then FAINT else nil
	if not colors then
		return png
	end
	local chunk = "PLTE" .. colors
	return string.sub(png, 1, at - 1) .. chunk .. string.pack(">I4", crc32(chunk)) .. string.sub(png, at + #chunk + 4)
end

-- A picture history.mjs drew, sent once per change. Narrow pages use these because the phone app
-- ignores this plugin's style sheet and an older one can't stack bars. Rows there use layout props only.
local function picture(s: any, name: string, alt: string, w: number, h: number, stamp: any?): any
	local seen = s.blobs[name]
	local key_at: any = if stamp ~= nil then stamp elseif doc then doc.updated else 0
	if not seen or seen.at ~= key_at then
		local ok, id = pcall(function()
			return s.cx:blob(recolor(tern.fs.read(tern.plugin.data .. "/pictures/" .. name .. ".png", 256 * 1024)), "image/png")
		end)
		seen = { at = key_at, id = if ok then id else nil }
		s.blobs[name] = seen
	end
	return node("image", { key = name, blob = seen.id, alt = alt, w = w, h = h })
end

local function dot(s: any, name: string): any
	return picture(s, "dot-" .. name, "", 9, 9)
end

-- Page parts -----------------------------------------------------------------
-- The phone app ignores history.css, so everything that holds the page together is a prop here: sizes come in
-- lines and cells, dividers are Tern's own rules. The same look as the Sessions page (../sessions).

local TAP_H = { h = "2.75lines" } -- at least 44px, for a thumb; tools without a box keep it
local TAP = { w = "6.2ch", h = TAP_H.h }
local SLIM = { h = "2.1lines" } -- filters and steppers

local function text(key: string, spans: any, props: any?): any
	local n = ui.text(spans)
	n.p = n.p or {}
	n.p.key = key
	for k, v in props or {} do n.p[k] = v end
	return n
end

local function heading(key: string, title: string, about: string?): any
	local spans = { ui.span(title, "title strong") }
	if about then table.insert(spans, ui.span("  " .. about, "muted")) end
	return node("row", { key = key, role = "ledger-head", align = "center", min = { h = "2.1lines" } }, {
		text("label", spans, { grow = 1, basis = 0 }),
	})
end

local function row_divider(key: string): any
	return node("rule", { key = key, role = "ledger-div", max = { h = "0.55lines" } })
end

local function section_divider(key: string): any
	return node("rule", { key = key, role = "ledger-sec-div", max = { h = "1.1lines" } })
end

local function space(key: string): any
	return node("spacer", { key = key, size = "xs" })
end

local function problem(key: string, title: string, why: string): any
	return node("row", { key = key, gap = "sm", align = "start" }, {
		node("icon", { key = "ic", name = "warn", tone = "error" }),
		text("why", { ui.span(title .. "  ", "strong error"), ui.span(why, "") }, { grow = 1, basis = 0 }),
	})
end

-- What the page is about: slices as wide as their words, and only the current one is lit.
local function slices(s: any, key: string, items: { any }, active: string): any
	local kids = {}
	for _, it in items do
		table.insert(kids, ui.button(it[2], { key = it[1], variant = "quiet", on = it[1] == active, min = SLIM,
			grow = if s.narrow then 1 else nil, actions = { click = key .. "=" .. it[1] } }))
	end
	return node("row", { key = key, role = "ledger-choices", gap = "none" }, kids)
end

-- How it is shown: a small joined switch. Its taps come as `select` events, with this key at the end of the id.
local function switch(key: string, items: { any }, active: string): any
	local tabs = {}
	for _, it in items do table.insert(tabs, { id = it[1], label = it[2] }) end
	return node("tabs", { key = key, variant = "segmented", items = tabs, active = active, shrink = 0 })
end

-- Name and detail on the left, amounts on the right edge. A wide page spreads them over one line of columns.
local function pair(s: any, key: string, icon: string, title: string, detail: any, main: string, side: string): any
	local name = text("name", ui.span(title, "strong"), { role = "ledger-title" })
	local big = text("main", ui.span(main, "strong"), { wrap = "none", role = "ledger-title" })
	local small = text("side", ui.span(side, "muted"), { wrap = "none", role = "ledger-sub" })
	local kids: { any } = { node("icon", { key = "ic", name = icon }) }
	if s.narrow then
		table.insert(kids, node("col", { key = "what", grow = 1, basis = 0 }, { name, detail }))
		table.insert(kids, node("col", { key = "much", align = "end", shrink = 0 }, { big, small }))
	else
		local function column(k: string, w: string, n: any): any
			return node("col", { key = k, align = "end", min = { w = w }, shrink = 0 }, { n })
		end
		table.insert(kids, node("col", { key = "what", grow = 1, basis = 0 }, { name }))
		table.insert(kids, node("col", { key = "about", min = { w = "26ch" }, max = { w = "26ch" }, shrink = 0 }, { detail }))
		table.insert(kids, column("side", "15ch", small))
		table.insert(kids, column("main", "15ch", big))
	end
	return node("row", { key = key, role = "ledger-row", gap = "md", align = "center", min = { h = "2.4lines" } }, kids)
end

-- A name, what it means, and its figure, on one line.
local function fact(s: any, key: string, name: any, about: string?, value: string): any
	return node("row", { key = key, role = "ledger-fact", gap = "md", align = "center", min = { h = "1.7lines" } }, {
		node("row", { key = "name", gap = "sm", min = { w = if s.narrow then "17ch" else "24ch" }, shrink = 0 }, { name }),
		text("about", ui.span(about or "", "muted"), { grow = 1, basis = 0, role = "ledger-sub" }),
		text("value", ui.span(value, "strong"), { shrink = 0, wrap = "none", role = "ledger-title" }),
	})
end

-- Data -----------------------------------------------------------------------

local function load()
	local ok, d = pcall(function()
		return tern.json.decode(tern.fs.read(SUMMARY, 4 * 1024 * 1024))
	end)
	if ok and type(d) == "table" and d.version == 1 and type(d.ranges) == "table" then
		doc = d
	end
end

local function load_custom()
	local ok, d = pcall(function()
		return tern.json.decode(tern.fs.read(CUSTOM, 2 * 1024 * 1024))
	end)
	if ok and type(d) == "table" and d.version == 1 and type(d.range) == "table" and type(d.fromIso) == "string" and type(d.toIso) == "string" then
		custom_doc = d
		custom_applied_gen += 1
	end
end

local function render()
	for _, page in pages do
		pcall(function() page.cx:render() end)
	end
end

local function query_custom(from_iso: string, to_iso: string)
	local f, t = clamp_custom(from_iso, to_iso, iso_today())
	custom_wanted = { from = f, to = t }
	if custom_busy then
		return
	end
	custom_busy = true
	custom_gen += 1
	local gen, req_from, req_to = custom_gen, f, t
	custom_wanted = nil
	local ok, why = pcall(tern.process.run, { "node", "--no-warnings", tern.plugin.dir .. "/history.mjs", tern.plugin.data, "--custom", req_from, req_to },
		{ cwd = tern.plugin.data, timeout_ms = 60 * 1000 }, function(r)
			custom_busy = false
			if gen == custom_gen then
				if r.status == 0 then
					custom_failed = nil
					load_custom()
				else
					custom_failed = string.sub(string.match(r.stderr or "", "[^\r\n]+") or "Couldn't load that date range", 1, 200)
					tern.log.warn("history-custom", custom_failed)
				end
			end
			if custom_wanted then
				local nxt = custom_wanted
				custom_wanted = nil
				query_custom(nxt.from, nxt.to)
			end
			render()
		end)
	if not ok then
		custom_busy, custom_failed = false, string.sub(tostring(why), 1, 200)
		custom_wanted = nil
	end
end

local function refresh_custom_after_scan()
	for _, page in pages do
		if page.range == "custom" then
			query_custom(page.custom_from, page.custom_to)
			return
		end
	end
end

local function scan(quiet: boolean?)
	if busy then
		return
	end
	busy, last_run = true, os.time()
	local ok, why = pcall(tern.process.run, { "node", "--no-warnings", tern.plugin.dir .. "/history.mjs", tern.plugin.data },
		{ cwd = tern.plugin.data, timeout_ms = 10 * 60 * 1000 }, function(r)
			busy = false
			if r.status == 0 then
				failed = nil
				load()
				refresh_custom_after_scan()
			else
				failed = string.sub(string.match(r.stderr or "", "[^\r\n]+") or "The scan stopped early", 1, 200)
				tern.log.warn("history", failed)
			end
			render()
		end)
	if not ok then
		busy, failed = false, string.sub(tostring(why), 1, 200)
	end
	if not quiet then
		render()
	end
end

-- Page -----------------------------------------------------------------------

local function provider_row(s: any, p: any, g: any, metric: string, whole: number): any
	local info = by_id[p]
	local main, side = usd(g.usd), short(g.tokens) .. " tokens"
	if metric == "tokens" then
		main, side = side, main
	end
	local about = text("about", ui.span(share(g[metric], whole) .. " · " .. count(g.sessions, "session"), "muted"))
	return pair(s, p, info.icon, info.name, if s.narrow then node("row", { key = "detail", gap = "sm" }, { dot(s, p), about }) else role(about, "history-dot-" .. p), main, side)
end

-- The bands that join each app's part of a bar to its part of the next, as history.mjs draws them for narrow pages.
-- Tern's areas lie over each other, not on each other, so each reaches down to zero and the tallest comes first.
-- history.css lays this under the bars; without that sheet it stays out of sight.
local BAR = 0.56
local function bands(series: { any }, count: number, top: number): any
	local per = math.max(8, math.ceil(480 / count)) -- points in one bar's place
	local areas, below = {}, {}
	for i = 1, count do below[i] = 0 end
	for _, x in series do
		for i = 1, count do below[i] += (x.exact or x.values)[i] end
		local points: { any } = {}
		for k = 0, per * count do
			local at = k / per + 0.5 -- the middle of bar 1 is at 1
			local i = math.clamp(math.floor(at), 1, count)
			local t = math.clamp((at - i - BAR / 2) / (1 - BAR), 0, 1)
			-- Nothing to join before the first bar or after the last: a point without a value is a gap.
			points[k + 1] = if at < 1 or at > count then {} else below[i] + ((below[i + 1] or below[i]) - below[i]) * t * t * (3 - 2 * t)
		end
		table.insert(areas, 1, { label = x.label, values = points })
	end
	return node("chart", { kind = "area", size = "lg", series = areas, min = 0, max = top })
end

local function chart(s: any, r: any, picked: { any }, metric: string, who: string, stamp: any?): (any, string?)
	local bars, unit = if metric == "usd" then "barUsd" else "barTokens", if metric == "usd" then usd else short
	local series = {}
	for _, id in (if who == "all" then STACK else { who }) do
		local values: { any } = {}
		local g
		for _, x in picked do
			if x.id == id then g = x end
		end
		for i in r.bars do
			values[i] = if g then g[bars][i] else 0
		end
		table.insert(series, { label = by_id[id].short, values = values })
	end
	local last, best, sum = 1, 0, 0
	for i in r.bars do
		sum = 0
		for _, s in series do sum += s.values[i] end
		if sum > best then last, best = i, sum end
	end
	local labels = {}
	for i, l in r.bars do labels[i] = l end
	local peak = if best > 0 then "Peak " .. unit(best) .. " · " .. r.bars[last] else nil
	local even = s.shape == "share" and who == "all"
	if even then
		local bar_unit = if s.range == "24h" then "hour"
			elseif #r.bars > 0 and string.match(r.bars[#r.bars], "^%a%a%a %d%d%d%d$") then "month"
			elseif #r.bars > 0 and string.find(r.bars[#r.bars], "–", 1, true) then "week"
			else "day"
		peak = "Each bar is 100% of that " .. bar_unit .. "'s " .. (if metric == "usd" then "cost" else "tokens")
		for i in r.bars do
			sum = 0
			for _, x in series do sum += x.values[i] end
			for _, x in series do
				x.exact = x.exact or {} -- the bars' tooltips want one decimal, the bands have to add up
				x.exact[i] = if sum > 0 then 100 * x.values[i] / sum else 0
			end
			for _, x in series do x.values[i] = if sum > 0 then math.floor(1000 * x.values[i] / sum + 0.5) / 10 else 0 end
		end
	end
	if s.narrow then
		return picture(s, s.range .. "-" .. who .. "-" .. metric .. (if even then "-share" else ""), "Usage over time. " .. (peak or ""), 1080, 480, stamp), peak
	end
	local plot = role(node("chart", {
		kind = "bars", stacked = true, size = "lg", labels = labels, unit = if even then "%" elseif metric == "usd" then "$" else nil, max = if even then 100 else nil, series = series,
	}), if who == "all" then "history-chart" else "history-chart-" .. who, "chart")
	plot.p.grow, plot.p.basis = 1, 0
	local edge = { w = "1.4ch" } -- the first and last dates are wider than their bars
	return node("row", { key = "plot" }, {
		node("spacer", { key = "left", size = "none", min = edge, shrink = 0 }),
		role(node("col", { key = "bars", gap = "none", grow = 1, basis = 0 }, {
			node("row", { key = "under", role = "history-under", max = { h = 0 } }, { role(bands(series, #r.bars, if even then 100 else best), if who == "all" then "history-bands" else "history-chart-" .. who, "bands") }),
			plot,
		}), "history-plot"),
		node("spacer", { key = "right", size = "none", min = edge, shrink = 0 }),
	}), peak
end

-- What the chart shows. One app alone would always be 100%, so that choice shows for all apps only.
local function chart_choices(s: any): { any }
	local out = { switch("metric", { { "usd", "Cost" }, { "tokens", "Tokens" } }, s.metric) }
	if s.who == "all" then
		table.insert(out, switch("shape", { { "amount", "Amount" }, { "share", "Share %" } }, s.shape))
	end
	return out
end

-- The sections, then the page's headline and the line under it.
local function content(s: any, r: any, stamp: any?): ({ any }, string?, string?)
	local metric = s.metric
	local picked: { any } = {}
	for _, g in r.providers do
		if s.who == "all" or s.who == g.id then
			table.insert(picked, g)
		end
	end
	if #picked == 0 then
		return { section_divider("none-sec"), node("empty", { key = "none", icon = "chart", title = "Nothing used in this time",
			text = "Pick a longer range or another app." }) }
	end
	local t = { usd = 0, tokens = 0, input = 0, cached = 0, written = 0, output = 0, reasoning = 0, saved = 0, calls = 0, unpriced = 0, sessions = 0 }
	local parts, days, active, models = { 0, 0, 0, 0 }, {}, 0, {}
	for _, g in picked do
		for k in t do
			t[k] += g[k]
		end
		for i, v in g.parts do
			parts[i] += v
		end
		for _, d in g.days do
			if not days[d] then
				days[d] = true
				active += 1
			end
		end
		for _, m in g.models do
			table.insert(models, { m = m, p = g.id })
		end
	end
	local order = table.clone(picked)
	table.sort(order, function(a, b) return a[metric] > b[metric] end)
	table.sort(models, function(a, b)
		if a.m[metric] ~= b.m[metric] then return a.m[metric] > b.m[metric] end
		return a.m.tokens > b.m.tokens
	end)

	local plot, peak = chart(s, r, picked, metric, s.who, stamp)
	local out: { any } = { section_divider("chart-sec") }

	local shown = chart_choices(s)
	local period = heading("period", r.from .. " – " .. r.to, count(t.sessions, "session"))
	if s.narrow then
		table.insert(out, period)
		table.insert(out, node("row", { key = "shown", gap = "sm", justify = "between" }, shown))
	else
		period.p.grow, period.p.basis = 1, 0
		table.insert(out, node("row", { key = "period-row", gap = "md", align = "center" }, {
			period, node("row", { key = "shown", gap = "sm", shrink = 0 }, shown),
		}))
	end
	-- The top line of the chart is its tallest bar, so the peak is written there.
	if peak then
		table.insert(out, space("peak-gap"))
		table.insert(out, text("peak", ui.span(peak, "muted"), { role = "ledger-sub" }))
	end
	table.insert(out, plot)
	if s.narrow then
		table.insert(out, node("row", { key = "ends", justify = "between" }, { text("from", ui.span(r.from, "muted")), text("to", ui.span(r.to, "muted")) }))
	end
	table.insert(out, space("plot-gap"))
	for i, g in order do
		if i > 1 then table.insert(out, row_divider("app-div" .. i)) end
		table.insert(out, provider_row(s, g.id, g, metric, t[metric]))
	end

	table.insert(out, section_divider("tokens-sec"))
	table.insert(out, heading("tokens-head", "Tokens and cache"))
	for i, f in {
		{ "Processed tokens", if s.range == "24h" then count(t.calls, "model call") else short(t.tokens / math.max(1, active)) .. " per active day", short(t.tokens) },
		{ "Cache savings", if t.usd > 0 then string.format("%.1fx the cost", t.saved / t.usd) else nil, usd(t.saved) },
		{ "Cached input", share(t.cached, t.cached + t.input) .. " of input", short(t.cached) },
		{ "Uncached input", short(t.written) .. " written to cache", short(t.input) },
		{ "Output", "incl. " .. short(t.reasoning) .. " reasoning", short(t.output) },
		{ "Unpriced", "of calls, not in cost", share(t.unpriced, t.calls) },
	} :: { any } do
		if i > 1 then table.insert(out, row_divider("fact-div" .. i)) end
		table.insert(out, fact(s, "fact" .. i, text("label", ui.span(f[1], "")), f[2], f[3]))
	end

	local split = parts[1] + parts[2] + parts[3] + parts[4]
	if split > 0 then
		local tokens, names, bar = { "info", "warning", "muted", "success" }, { "Input", "Cache read", "Cache write", "Output" }, {}
		for i, v in parts do
			table.insert(bar, { value = v / split, token = tokens[i], label = names[i] })
		end
		table.insert(out, section_divider("types-sec"))
		table.insert(out, heading("types", "Cost by type"))
		table.insert(out, if s.narrow then picture(s, s.range .. "-" .. s.who .. "-split", "Cost by type", 1080, 24, stamp)
			else role(node("meter", { parts = bar, size = "lg" }), "history-split", "split"))
		table.insert(out, space("split-gap"))
		for i, v in parts do
			if i > 1 then table.insert(out, row_divider("part-div" .. i)) end
			local label = text("label", ui.span(names[i], ""))
			if s.narrow then
				label = node("row", { key = "label", gap = "sm" }, { dot(s, "part-" .. i), label })
			else
				label.p.role = "history-part-" .. i
			end
			table.insert(out, fact(s, "part" .. i, label, share(v, split), usd(v)))
		end
	end

	table.insert(out, section_divider("models-sec"))
	table.insert(out, heading("models", "By model", tostring(#models)))
	for i, x in models do
		if i > TOP and not s.full then
			break
		end
		local m = x.m
		local cost = if m.unpriced == m.calls then "No price" else usd(m.usd)
		local tok = short(m.tokens) .. " tokens"
		if i > 1 then table.insert(out, row_divider("model-div" .. i)) end
		table.insert(out, pair(s, x.p .. "/" .. m.model, by_id[x.p].icon, m.model,
			text("about", ui.span(share(m[metric], t[metric]) .. " · " .. by_id[x.p].name, "muted"), { role = "ledger-sub" }),
			if metric == "usd" then cost else tok, if metric == "usd" then tok else cost))
	end
	if #models > TOP then
		table.insert(out, row_divider("full-div"))
		table.insert(out, ui.button(if s.full then "Show top " .. TOP else "Show all " .. #models, { key = "full", variant = "quiet",
			icon = if s.full then "chev-up" else "chev", min = TAP_H, actions = { click = "full" } }))
	end
	return out, if metric == "usd" then usd(t.usd) else short(t.tokens) .. " tokens",
		if metric == "usd" then "API estimate, not your bill" else count(t.calls, "model call")
end

local function custom_bar(s: any): any
	local today = iso_today()
	local span = days_between(s.custom_from, s.custom_to) + 1
	local this_year = tonumber(os.date("%Y")) :: number
	local fy = tonumber(string.sub(s.custom_from, 1, 4)) :: number
	local ty = tonumber(string.sub(s.custom_to, 1, 4)) :: number
	local show_year = span > 330 or fy ~= this_year or ty ~= this_year
	local summary = count(span, "day") .. (if custom_busy then " · Loading…" else "")
	local at_from_max = s.custom_from == s.custom_to
	local at_to_max = s.custom_to == today
	-- The same four steps after both dates, so the columns match; Today sits by the date it sets.
	local function steps(which: string, label: string, iso: string, back_off: boolean, on_off: boolean, last: any?): any
		local name = text("label", { ui.span(label .. " ", "muted"), ui.span(fmt_iso(iso, show_year), "strong") }, { shrink = 0, wrap = "none" })
		local buttons = {}
		for _, b in { { "m7", "−7d", back_off }, { "m1", "−1d", back_off }, { "p1", "+1d", on_off }, { "p7", "+7d", on_off } } :: { any } do
			table.insert(buttons, ui.button(b[2], { key = b[1], variant = "quiet", disabled = b[3], min = SLIM,
				actions = { click = "custom_" .. which .. "_" .. b[1] } }))
		end
		local head = { name }
		if last then table.insert(head, last) end
		return node("row", { key = "custom-" .. which, gap = "sm", align = "center" }, {
			node("row", { key = "head", gap = "sm", align = "center", grow = if s.narrow then 1 else nil, basis = if s.narrow then 0 else nil,
				min = if s.narrow then nil else { w = "26ch" } }, head),
			node("row", { key = "steps", gap = "none", shrink = 0 }, buttons),
		})
	end
	return node("col", { key = "custom", gap = "sm" }, {
		row_divider("custom-div"),
		text("summary", ui.span(summary, "muted")),
		steps("from", "From", s.custom_from, false, at_from_max),
		steps("to", "To", s.custom_to, at_from_max, at_to_max, ui.button("Today", { key = "custom_to_today", variant = "quiet",
			disabled = at_to_max, min = SLIM, shrink = 0, actions = { click = "custom_to_today" } })),
	})
end

local function view(s: any): any
	s.narrow = s.cx.cols < NARROW
	local body: { any } = {}
	local total: string?, about: string? = nil, nil
	local function show(r: any, stamp: any?)
		local list
		list, total, about = content(s, r, stamp)
		for _, n in list do
			table.insert(body, n)
		end
	end
	local function wait()
		table.insert(body, section_divider("wait-sec"))
		table.insert(body, node("skeleton", { key = "wait", shape = "card" }))
	end

	if failed then
		table.insert(body, section_divider("failed-sec"))
		table.insert(body, problem("failed", "Couldn't read new calls", failed))
	end
	if s.range == "custom" then
		if custom_failed then
			table.insert(body, section_divider("custom-failed-sec"))
			table.insert(body, problem("custom-failed", "Couldn't load these dates", custom_failed))
		end
		if custom_doc and custom_doc.fromIso == s.custom_from and custom_doc.toIso == s.custom_to then
			show(custom_doc.range, tostring(custom_doc.updated) .. ":" .. custom_doc.fromIso .. ":" .. custom_doc.toIso .. ":" .. tostring(custom_applied_gen))
		elseif not custom_failed then
			wait()
		end
	elseif doc then
		local r = doc.ranges[s.range]
		if r then
			show(r)
		else
			-- An older summary.json may be missing a newly added preset (e.g. 14d); try once per snapshot.
			local at = if type(doc.updated) == "number" then doc.updated else 0
			if not busy and not failed and missing_scan_at ~= at then
				missing_scan_at = at
				scan(true)
			end
			if not failed then
				wait()
			end
		end
	elseif not failed then
		wait()
	end

	-- The headline is the answer: what it came to.
	local status = if busy then (if doc then "Reading new calls…" else "Reading your logs, about a minute the first time…")
		elseif doc then "Since " .. doc.since .. " · updated " .. os.date("%H:%M", doc.updated) else nil
	local head = { text("title", ui.span(total or "Usage history", "title strong"), { wrap = "none" }) }
	if about or status then
		table.insert(head, text("about", ui.span(about or status, "muted"), { role = "ledger-sub" }))
	end
	local kids: { any } = {
		node("row", { key = "header", role = "ledger-top", gap = "sm", align = "center", min = TAP_H }, {
			node("col", { key = "head", grow = 1, basis = 0 }, head),
			ui.button("Limits", { key = "limits", icon = "gauge", variant = "quiet", min = TAP_H, shrink = 0,
				title = "Open Usage Limits", actions = { click = "limits" } }),
			ui.button("", { key = "refresh", icon = "repeat", variant = "quiet", min = TAP, shrink = 0, busy = busy,
				title = if busy then "Reading new calls…" else "Refresh", aria = "Refresh", actions = { click = "refresh" } }),
		}),
	}
	local apps: { any } = { { "all", "All" } }
	for _, p in PROVIDERS do
		table.insert(apps, { p.id, p.short })
	end
	local filters = { slices(s, "range", RANGES, s.range), slices(s, "who", apps, s.who) }
	table.insert(kids, space("head-gap"))
	table.insert(kids, node(if s.narrow then "col" else "row", { key = "filters", role = "ledger-filters", gap = "xs", justify = if s.narrow then nil else "between" }, filters))
	if s.range == "custom" then
		table.insert(kids, custom_bar(s))
	end
	if not total then -- no chart to put them on
		table.insert(kids, space("shown-gap"))
		table.insert(kids, node("row", { key = "shown", gap = "sm", justify = if s.narrow then "between" else nil }, chart_choices(s)))
	end
	for _, n in body do
		table.insert(kids, n)
	end
	if (total and status) or (doc and (doc.skipped or 0) > 0) then
		table.insert(kids, section_divider("foot-sec"))
	end
	if total and status then
		table.insert(kids, text("status", ui.span(status, "muted"), { role = "ledger-sub" }))
	end
	if doc and (doc.skipped or 0) > 0 then
		table.insert(kids, text("skipped", ui.span(count(doc.skipped, "log") .. " couldn't be read this time and will be tried again.", "warning"), { role = "ledger-sub" }))
	end
	-- One child, because Tern spaces the page root's own children far apart.
	return { main = ui.col({ node("col", { key = "ledger", role = "ledger", gap = "xs" }, kids) }) }
end

local function saved(): any
	local ok, v = pcall(tern.kv.get, "view")
	v = if ok and type(v) == "table" then v else {}
	local cf, ct = clamp_custom(v.custom_from, v.custom_to, iso_today())
	return {
		metric = if v.metric == "tokens" then "tokens" else "usd",
		shape = if v.shape == "share" then "share" else "amount",
		range = if type(v.range) == "string" and valid_range[v.range] then v.range else "90d",
		who = if by_id[v.who] then v.who else "all",
		custom_from = cf,
		custom_to = ct,
	}
end

local function persist(s: any)
	pcall(tern.kv.set, "view", {
		metric = s.metric,
		shape = s.shape,
		range = s.range,
		who = s.who,
		custom_from = s.custom_from,
		custom_to = s.custom_to,
	})
end

tern.block.define("usage", {
	font = "sans",
	title = function() return "btop" end, -- For the icon; the sessions plugin names the tab.
	init = function(cx)
		local s = saved()
		s.cx, s.blobs = cx, {}
		pages[cx.pane] = s
		load()
		load_custom()
		if s.range == "custom" and (not custom_doc or custom_doc.fromIso ~= s.custom_from or custom_doc.toIso ~= s.custom_to) then
			query_custom(s.custom_from, s.custom_to)
		end
		if os.time() - last_run > 60 then
			scan()
		end
		return s
	end,
	unmount = function(s, cx)
		if pages[cx.pane] == s then
			pages[cx.pane] = nil
		end
	end,
	view = view,
	key = function(_s, key)
		if key.ctrl or key.alt or key.meta or (key.text or key.name) ~= "r" then
			return false
		end
		scan()
		return true
	end,
	event = function(s, ev, cx)
		local v = tostring(ev.value or "")
		if ev.ev == "select" then -- the chart's two switches
			local which = string.match(tostring(ev.id), "([^.]+)$")
			if which == "metric" and (ev.item == "usd" or ev.item == "tokens") then
				s.metric = ev.item
			elseif which == "shape" and (ev.item == "amount" or ev.item == "share") then
				s.shape = ev.item
			else
				return
			end
			s.full = false
			persist(s)
		elseif ev.ev ~= "action" then
			return
		elseif ev.act == "who" or ev.act == "range" then
			if ev.act == "who" and (v == "all" or by_id[v]) then
				s.who = v
			elseif ev.act == "range" and valid_range[v] then
				s.range = v
			else
				return
			end
			s.full = false
			if s.range == "custom" and (not custom_doc or custom_doc.fromIso ~= s.custom_from or custom_doc.toIso ~= s.custom_to) then
				query_custom(s.custom_from, s.custom_to)
			end
			persist(s)
		elseif ev.act == "refresh" then
			scan()
		elseif ev.act == "full" then
			s.full = not s.full
		elseif ev.act == "limits" then
			if not pcall(tern.fs.write, tern.plugin.data .. "/../quota/open-usage", tostring(os.time())) then
				cx:toast("error", "Link the AI Quota plugin to see limits")
			end
		elseif string.sub(ev.act, 1, 7) == "custom_" then
			local today = iso_today()
			local f, t = s.custom_from, s.custom_to
			if ev.act == "custom_from_m7" then f = shift_iso(f, -7)
			elseif ev.act == "custom_from_m1" then f = shift_iso(f, -1)
			elseif ev.act == "custom_from_p1" then f = shift_iso(f, 1)
			elseif ev.act == "custom_from_p7" then f = shift_iso(f, 7)
			elseif ev.act == "custom_to_m7" then t = shift_iso(t, -7)
			elseif ev.act == "custom_to_m1" then t = shift_iso(t, -1)
			elseif ev.act == "custom_to_p1" then t = shift_iso(t, 1)
			elseif ev.act == "custom_to_p7" then t = shift_iso(t, 7)
			elseif ev.act == "custom_to_today" then t = today
			else return end
			if string.sub(ev.act, 1, 12) == "custom_from_" then
				if f > t then f = t end
			else
				if t < f then t = f end
				if t > today then t = today end
			end
			if f ~= s.custom_from or t ~= s.custom_to then
				s.custom_from, s.custom_to, s.full = f, t, false
				persist(s)
				query_custom(f, t)
			end
		end
		cx:render()
	end,
})

-- Keep reading while the page is closed too: Claude Code deletes its logs after 30 days, so the
-- ledger has to see each one before then.
load()
load_custom()
local function tick()
	if os.time() - last_run >= (if next(pages) then OPEN_S else IDLE_S) then
		scan()
	end
	tern.timer(60 * 1000, tick)
end
tern.timer(20 * 1000, tick)
