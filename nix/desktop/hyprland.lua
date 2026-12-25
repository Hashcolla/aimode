-- The AI OS desktop. This file belongs to the system and is replaced by updates.
-- Put your own changes in ~/.config/hypr/custom.lua: it is loaded last, so it wins.

local accent, edge = "rgba(5eead4ff)", "rgba(ffffff1a)"

hl.config({
    general = {
        gaps_in = 6, gaps_out = 14, border_size = 2,
        col = { active_border = accent, inactive_border = edge },
        resize_on_border = true,      -- drag a window's edge with the mouse
        layout = "dwindle",
    },
    -- Blur is slow in virtual machines, so windows stay solid.
    decoration = {
        rounding = 14,
        shadow = { enabled = true, range = 18, render_power = 3, color = "rgba(00000066)" },
        blur = { enabled = false },
    },
    animations = { enabled = true },
    dwindle = { preserve_split = true },
    -- A window on its own stays centred instead of filling a wide screen.
    layout = { single_window_aspect_ratio = "3 2" },
    misc = { disable_hyprland_logo = true, disable_splash_rendering = true, force_default_wallpaper = 0 },
    ecosystem = { no_update_news = true, no_donation_nag = true },
    input = { kb_layout = "@keyboard@", follow_mouse = 1, touchpad = { natural_scroll = true } },
})

hl.curve("smooth", { type = "bezier", points = { { 0.23, 1 }, { 0.32, 1 } } })
hl.animation({ leaf = "global", enabled = true, speed = 4, bezier = "smooth" })
hl.animation({ leaf = "windowsIn", enabled = true, speed = 4, bezier = "smooth", style = "popin 92%" })

hl.env("XCURSOR_THEME", "Adwaita")
hl.env("XCURSOR_SIZE", "24")

hl.on("hyprland.start", function()
    hl.exec_cmd("swaybg -m fill -i /etc/aimode/desktop/wallpaper.png")
    hl.exec_cmd("waybar -c /etc/aimode/desktop/waybar.json -s /etc/aimode/desktop/waybar.css")
    hl.exec_cmd("mako -c /etc/aimode/desktop/mako.conf")
    hl.exec_cmd("aimode-desktop ask")
end)

-- SUPER is the Windows key, or Command on a Mac. The most important shortcuts also work with ALT, because a
-- virtual machine on a Mac often keeps Command for itself.
for _, mod in ipairs({ "SUPER", "ALT" }) do
    hl.bind(mod .. " + Return", hl.dsp.exec_cmd("aimode-desktop terminal"))
    hl.bind(mod .. " + Space", hl.dsp.exec_cmd("aimode-desktop apps"))
    hl.bind(mod .. " + A", hl.dsp.exec_cmd("aimode-desktop ask"))
end
hl.bind("SUPER + Q", hl.dsp.window.close())
hl.bind("ALT + F4", hl.dsp.window.close())
hl.bind("SUPER + E", hl.dsp.exec_cmd("aimode-desktop files"))
hl.bind("SUPER + V", hl.dsp.window.float({ action = "toggle" }))
for _, direction in ipairs({ "left", "right", "up", "down" }) do
    hl.bind("SUPER + " .. direction, hl.dsp.focus({ direction = direction }))
end
for i = 1, 9 do
    hl.bind("SUPER + " .. i, hl.dsp.focus({ workspace = i }))
    hl.bind("SUPER + SHIFT + " .. i, hl.dsp.window.move({ workspace = i }))
end
hl.bind("SUPER + mouse:272", hl.dsp.window.drag(), { mouse = true })
hl.bind("SUPER + mouse:273", hl.dsp.window.resize(), { mouse = true })
hl.bind("XF86AudioRaiseVolume", hl.dsp.exec_cmd("wpctl set-volume -l 1 @DEFAULT_AUDIO_SINK@ 5%+"), { locked = true, repeating = true })
hl.bind("XF86AudioLowerVolume", hl.dsp.exec_cmd("wpctl set-volume @DEFAULT_AUDIO_SINK@ 5%-"), { locked = true, repeating = true })
hl.bind("XF86AudioMute", hl.dsp.exec_cmd("wpctl set-mute @DEFAULT_AUDIO_SINK@ toggle"), { locked = true })

-- Your own changes. A mistake there shows a message instead of breaking the desktop.
local custom = (os.getenv("HOME") or "") .. "/.config/hypr/custom.lua"
local file = io.open(custom)
if file then
    file:close()
    local ok, problem = pcall(dofile, custom)
    if not ok then
        hl.on("hyprland.start", function()
            hl.exec_cmd("sleep 2; notify-send 'Your custom.lua has a mistake' '" .. tostring(problem):gsub("'", "") .. "'")
        end)
    end
end
