--!strict
-- Opens the Updates page, or goes to it when it is already open.

local function open_page(cx: any)
	for _, pane in cx.session:panes() do
		if pane.block == "updates.page" then
			cx.layout:focus(pane.pane)
			return
		end
	end
	if not cx:new_block("updates.page", nil, "tab") then
		cx:toast("error", "Updates could not open")
	end
end

tern.command({
	id = "open",
	title = "Updates: Open",
	icon = "download",
	run = open_page,
})

-- The page's own title is a program's name, for its icon. A name the owner gave the tab stays.
local function name_tabs(cx: any)
	for _, pane in cx.session:panes() do
		if pane.block == "updates.page" and pane.tab then
			for _, tab in cx.session:tabs() do
				if tab.id == pane.tab and tab.panes == 1 and (tab.name or "") == "" then
					cx.layout:name_tab(tab.id, "Updates")
				end
			end
		end
	end
end
-- A block can't open tabs itself, so the Sessions menu leaves this file.
local signal = tern.plugin.data .. "/open"
local function watch(cx: any)
	if cx then
		pcall(name_tabs, cx)
		if tern.fs.exists(signal) and pcall(tern.fs.remove, signal) then
			open_page(cx)
		end
	end
	tern.timer(1500, watch)
end
tern.timer(200, watch)
