--!strict
-- Opens the Downloads page, or goes to it when it is already open. The sessions plugin names its tab;
-- name_tabs keeps it named "Downloads" even if the sessions plugin is not loaded.
local function open_page(cx: any)
	for _, pane in cx.session:panes() do
		if pane.block == "saves.page" then
			cx.layout:focus(pane.pane)
			return
		end
	end
	if not cx:new_block("saves.page", nil, "tab") then
		cx:toast("error", "Downloads could not open")
	end
end

tern.command({
	id = "open",
	title = "Downloads: Open",
	icon = "download",
	run = open_page,
})

local function name_tabs(cx: any)
	for _, pane in cx.session:panes() do
		if pane.block == "saves.page" and pane.tab then
			for _, tab in cx.session:tabs() do
				if tab.id == pane.tab and tab.panes == 1 and (tab.name or "") == "" then
					cx.layout:name_tab(tab.id, "Downloads")
				end
			end
		end
	end
end

-- send_file.py leaves this file empty, so the page is there once something was sent. That never takes the owner's
-- view. The Sessions menu writes in it: someone tapped Downloads and wants to see it.
local signal = tern.plugin.data .. "/open"
local function watch(cx: any)
	if cx then
		pcall(name_tabs, cx)
		local asked = nil
		if tern.fs.exists(signal) then
			local read, words = pcall(tern.fs.read, signal, 64)
			asked = if pcall(tern.fs.remove, signal) then (if read then words else "") else nil
		end
		if asked and asked ~= "" then
			open_page(cx)
		elseif asked then
			local open = false
			for _, pane in cx.session:panes() do
				open = open or pane.block == "saves.page"
			end
			if not open then
				cx:new_block("saves.page", nil, "tab", { focus = false })
			end
		end
	end
	tern.timer(1000, watch)
end
tern.timer(300, watch)
