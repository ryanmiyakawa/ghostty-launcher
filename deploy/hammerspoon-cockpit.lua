-- >>> agent-cockpit
-- Agent Cockpit: focus a terminal window (Ghostty + iTerm2).
-- The dashboard (ghostty_dashboard.py) proxies its focus requests to this
-- local HTTP server: GET /focus?pid=&tty=&title=&alt=&hint=&ssh=&order=
-- Tried in order, first success wins:
--   pid   — a Ghostty process pid (every launcher window is its own process).
--           Deterministic: the dashboard resolves it from `ps` (--title=) or
--           from the Claude session's process ancestry.
--   tty   — an iTerm2 session's tty (Claude sessions not in Ghostty).
--   title/alt/hint — window-title needles: an EXACT (case-insensitive) title
--           match wins, else the SHORTEST title containing the needle.
--   ssh   — the window owning an interactive `ssh <target>` process.
-- Reply: {"ok": bool, "method": "pid"|"tty"|"title"|"alt"|"hint"|"ssh"}.
--
-- Install: append this whole block (delimiters included) to ~/.hammerspoon/init.lua
-- then reload Hammerspoon (`hs -c "hs.reload()"` or relaunch the app).
-- Requires Hammerspoon's Accessibility permission to focus/raise windows.
require("hs.ipc")
hs.ipc.cliInstall()  -- makes the `hs` CLI work (no-op if already installed)

-- Terminal apps to scan. Ghostty runs one process per window (so we iterate
-- every instance for its bundle id); iTerm2 is a single process but the same
-- iteration handles it fine.
local cockpitTerminalBundles = {
    "com.mitchellh.ghostty",
    "com.googlecode.iterm2",
}

local function cockpitUrlDecode(s)
    return s:gsub("+", " "):gsub("%%(%x%x)", function(h)
        return string.char(tonumber(h, 16))
    end)
end

local cockpitTerminalBundleSet = {}
for _, b in ipairs(cockpitTerminalBundles) do cockpitTerminalBundleSet[b] = true end

-- Raise a window. Activate the app FIRST: activation is what switches to the
-- Space holding the window (or into its fullscreen Space); focusing a window
-- of an inactive app on another Space is a silent no-op.
local function cockpitRaise(app, w)
    if app then
        app:unhide()
        app:activate(true)
    end
    if w then
        if w:isMinimized() then w:unminimize() end
        w:focus()
    end
end

-- Focus the window of terminal process `pid` (Ghostty: one process per
-- window). Windows on another Space aren't visible to AX until that Space is
-- active, so when none is found we activate (switching Spaces) and retry.
local function cockpitFocusPid(pid)
    pid = tonumber(pid)
    if not pid or pid <= 1 then return false end
    local app = hs.application.applicationForPID(pid)
    if not app or not cockpitTerminalBundleSet[app:bundleID() or ""] then
        return false
    end
    local w = app:mainWindow() or app:focusedWindow() or (app:allWindows() or {})[1]
    cockpitRaise(app, w)
    if not w then
        hs.timer.doAfter(0.4, function()
            local w2 = app:mainWindow() or (app:allWindows() or {})[1]
            if w2 then
                if w2:isMinimized() then w2:unminimize() end
                w2:focus()
            end
        end)
    end
    return true
end

-- Resolved HostName for an ssh alias/target (via `ssh -G`), lower-cased.
-- Lets us match interactive ssh processes to a host by the box they actually
-- reach rather than by a literal alias substring (aliases for the same box
-- differ: `ap3-gateway`, the raw `user@host`, etc.). Empty on any failure.
local function cockpitSshHostname(name)
    if not name or name == "" then return "" end
    local out = hs.execute("/usr/bin/ssh -G " .. name .. " 2>/dev/null") or ""
    return (out:match("hostname%s+(%S+)") or ""):lower()
end

-- Title used for EXACT comparison: lower-cased, without the leading status
-- glyph Claude Code puts in front of its ai-title ("✳ Fix the thing").
local function cockpitNormTitle(t)
    t = (t or ""):lower()
    return (t:gsub("^[^%w]+", ""):gsub("%s+$", ""))
end

-- Select the iTerm2 session (tab + window) on tty `tty` ("ttys012").
local function cockpitFocusItermTty(tty)
    tty = (tty or ""):gsub("^/dev/", ""):gsub("%s+", "")
    if tty == "" or tty == "??" or not tty:match("^[%w]+$") then return false end
    local iterm = hs.application.applicationsForBundleID("com.googlecode.iterm2") or {}
    if #iterm == 0 then return false end
    local okAS, res = hs.osascript.applescript([[
        tell application "iTerm2"
            repeat with w in windows
                repeat with t in tabs of w
                    repeat with s in sessions of t
                        if (tty of s) ends with "/]] .. tty .. [[" then
                            select t
                            select w
                            activate
                            return "1"
                        end if
                    end repeat
                end repeat
            end repeat
        end tell
        return "0"
    ]])
    if okAS and res == "1" then
        for _, a in ipairs(iterm) do a:activate(true) end
        return true
    end
    return false
end

local function cockpitFocusTerminal(needle)
    if not needle or needle == "" then return false end
    needle = needle:lower()
    local exactNeedle = cockpitNormTitle(needle)
    -- Rank every terminal window: an exact title match beats any substring
    -- match, and among substring matches the shortest title wins (so "HP3"
    -- picks a window titled "HP3" over "HP3 Pitch Player", and "www-next"
    -- picks "www-next" over "www-next @mini").
    local bestW, bestApp, bestLen, bestExact = nil, nil, nil, false
    local function consider(app, w)
        local wt = (w:title() or ""):lower()
        if wt == "" then return end
        if cockpitNormTitle(wt) == exactNeedle then
            if not bestExact then
                bestW, bestApp, bestExact = w, app, true
            end
        elseif not bestExact and wt:find(needle, 1, true)
                and (not bestLen or #wt < bestLen) then
            bestW, bestApp, bestLen = w, app, #wt
        end
    end
    local sawAny = false
    for _, bundle in ipairs(cockpitTerminalBundles) do
        local apps = hs.application.applicationsForBundleID(bundle) or {}
        if #apps > 0 then sawAny = true end
        for _, app in ipairs(apps) do
            for _, w in ipairs(app:allWindows()) do consider(app, w) end
        end
    end
    -- Fallback if no bundle lookup returned anything: scan every window on
    -- screen and match by owning-app name.
    if not sawAny then
        for _, w in ipairs(hs.window.allWindows()) do
            local app = w:application()
            local an = app and (app:name() or ""):lower() or ""
            if an:find("ghostty", 1, true) or an:find("iterm", 1, true) then
                consider(app, w)
            end
        end
    end
    if bestW then
        cockpitRaise(bestApp, bestW)
        return true
    end
    -- iTerm2 groups sessions in tabs, and the window title only shows the
    -- ACTIVE tab — a matching session in a background tab is invisible to the
    -- window scan above. Ask iTerm2 (AppleScript) to search every session of
    -- every tab and select the match. Only when iTerm2 is already running, so
    -- the `tell` can't launch it.
    local iterm = hs.application.applicationsForBundleID("com.googlecode.iterm2") or {}
    if #iterm > 0 then
        local esc = needle:gsub("\\", "\\\\"):gsub('"', '\\"')
        local ok, result = hs.osascript.applescript([[
            tell application "iTerm2"
                repeat with w in windows
                    repeat with t in tabs of w
                        repeat with s in sessions of t
                            if (name of s) contains "]] .. esc .. [[" then
                                select t
                                select w
                                activate
                                return "1"
                            end if
                        end repeat
                    end repeat
                end repeat
            end tell
            return "0"
        ]])
        if ok and result == "1" then
            for _, app in ipairs(iterm) do app:activate(true) end
            return true
        end
    end
    return false
end

-- Focus the terminal window that OWNS an interactive `ssh <target>` process.
-- Deterministic join for remote sessions living in locked-title windows (the
-- title never shows the remote ai-title, so title matching can't find them):
-- find the ssh client, then (Ghostty: one process per window) walk its
-- ancestry to the owning ghostty pid and focus that process's window, or
-- (iTerm2: single process) match the ssh client's tty to a session tty via
-- AppleScript and select that tab.
local function cockpitFocusBySsh(target)
    if not target or target == "" then return false end
    local wantHost = cockpitSshHostname(target)   -- box `target` actually reaches
    local out = hs.execute("ps -axo pid=,command= | grep -E '[s]sh ' 2>/dev/null") or ""
    for line in out:gmatch("[^\n]+") do
        local pid, cmd = line:match("^%s*(%d+)%s+(.*)$")
        -- An interactive ssh whose target reaches the SAME box: match either by
        -- literal substring (fast path for identical aliases) or, when that
        -- misses, by resolving each destination-looking token with `ssh -G` and
        -- comparing HostName. Tunnels (-N) are always excluded.
        local matches = false
        if pid and cmd and cmd:find("ssh", 1, true) and not cmd:find("-N", 1, true) then
            if cmd:find(target, 1, true) then
                matches = true
            elseif wantHost ~= "" then
                for tok in cmd:gmatch("%S+") do
                    -- skip flags, the `ssh` word itself, and path/opt tokens
                    -- (e.g. the ghostty binary path) to avoid needless resolves
                    if tok ~= "ssh" and tok:sub(1, 1) ~= "-"
                            and not tok:find("/", 1, true)
                            and cockpitSshHostname(tok) == wantHost then
                        matches = true
                        break
                    end
                end
            end
        end
        if matches then
            pid = tonumber(pid)
            -- Ghostty: ancestor walk to the per-window ghostty process.
            local p = pid
            for _ = 1, 8 do
                local pp = tonumber((hs.execute("ps -o ppid= -p " .. p) or ""):match("%d+") or "")
                if not pp or pp <= 1 then break end
                local comm = (hs.execute("ps -o comm= -p " .. pp) or ""):lower()
                if comm:find("ghostty", 1, true) and cockpitFocusPid(pp) then
                    return true
                end
                p = pp
            end
            -- iTerm2: join by tty.
            local tty = (hs.execute("ps -o tty= -p " .. pid) or ""):gsub("%s+", "")
            if cockpitFocusItermTty(tty) then return true end
        end
    end
    return false
end

-- NOTE: must be a GLOBAL — a `local` here is garbage-collected after the init
-- chunk finishes, which silently kills the server a few minutes in.
cockpitFocusServer = hs.httpserver.new(false, false)
cockpitFocusServer:setInterface("127.0.0.1")
cockpitFocusServer:setPort(8460)
cockpitFocusServer:setCallback(function(method, path, headers, body)
    local jsonHdr = { ["Content-Type"] = "application/json" }
    local function reply(ok, how)
        return hs.json.encode({ ok = ok, method = how or "" }), 200, jsonHdr
    end
    if method ~= "GET" or not path:match("^/focus") then
        return reply(false)
    end
    local query = path:match("%?(.*)$") or ""
    local params = {}
    for k, v in query:gmatch("([^&=?]+)=([^&]*)") do
        params[k] = cockpitUrlDecode(v)
    end
    -- 1. Deterministic joins first: Ghostty process pid, then iTerm2 tty.
    if params.pid and params.pid ~= "" and cockpitFocusPid(params.pid) then
        return reply(true, "pid")
    end
    if params.tty and params.tty ~= "" and cockpitFocusItermTty(params.tty) then
        return reply(true, "tty")
    end
    -- 2. Title needles: title (launcher-stamped --title), alt (cwd basename),
    -- hint (Claude Code's AI task summary — its live window-retitle text, for
    -- windows not launched from the Launcher). The server may override the
    -- order (e.g. order=hint,title,alt for local sessions).
    local seq = {}
    if params.order and params.order ~= "" then
        for k in params.order:gmatch("[^,]+") do seq[#seq + 1] = k end
    else
        seq = { "title", "alt", "hint" }
    end
    local tried = {}
    for _, key in ipairs(seq) do
        local needle = params[key]
        if needle and needle ~= "" and not tried[needle] then
            tried[needle] = true
            if cockpitFocusTerminal(needle) then
                return reply(true, key)
            end
        end
    end
    -- 3. Last resort for remote sessions: focus the terminal window owning the
    -- interactive `ssh <target>` process.
    if params.ssh and params.ssh ~= "" and cockpitFocusBySsh(params.ssh) then
        return reply(true, "ssh")
    end
    return reply(false)
end)
cockpitFocusServer:start()
-- <<< agent-cockpit

-- Ctrl+Shift+V: paste the laptop clipboard into a Claude on Minerva
-- (deploy/hammerspoon-minerva-paste.lua, symlinked as minerva_paste.lua).
require("minerva_paste")
