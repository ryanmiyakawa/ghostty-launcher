-- Paste the laptop clipboard into a Claude running on Minerva: Ctrl+Shift+V.
--
-- Claude's Ctrl+V image paste reads the clipboard of the machine Claude runs
-- on, so over mosh/tmux it can't see the laptop's screenshots. This shortcut
-- copies the laptop clipboard to Minerva's clipboard (one short ssh call to
-- ~/.local/bin/clip-in there) and, when the front window is a Minerva
-- window, pastes it right away:
--   image -> sync, then Ctrl+V (Claude attaches it as [Image #n])
--   text  -> Cmd+V immediately (normal terminal paste), synced too
-- In any other window it only syncs. Copied Finder files are refused: drag
-- them into the terminal instead (the drop-in hook copies them over).
--
-- Install: symlink to ~/.hammerspoon/minerva_paste.lua and add
--   require("minerva_paste")
-- to ~/.hammerspoon/init.lua. Server side: deploy/clipboard/clip-in in
-- ~/.local/bin on the server.

local HOST = "rm-mini"              -- ssh alias of the server
local HOST_NEEDLES = { "rm%-mini", "minerva" }  -- how its mosh/ssh shows in ps
local GHOSTTY = "com.mitchellh.ghostty"
local SSH = "/usr/bin/ssh -o BatchMode=yes -o ConnectTimeout=5 " .. HOST
local TMP = hs.fs.temporaryDirectory() .. "minerva-paste.png"

-- Is this Ghostty process connected to the server? Every launcher window is
-- its own ghostty process, so walk its descendants for a mosh/ssh to it.
local function isMinervaPid(pid)
  local out = hs.execute("/bin/ps -A -o pid=,ppid=,command=")
  local kids, cmd = {}, {}
  for line in out:gmatch("[^\n]+") do
    local p, pp, c = line:match("^%s*(%d+)%s+(%d+)%s+(.*)$")
    if p then
      p, pp = tonumber(p), tonumber(pp)
      cmd[p] = c
      kids[pp] = kids[pp] or {}
      table.insert(kids[pp], p)
    end
  end
  local queue = { pid }
  while #queue > 0 do
    local p = table.remove(queue)
    local c = cmd[p] or ""
    -- Only the connection itself counts (mosh / mosh-client / ssh, or the
    -- login wrapper Ghostty starts them with), not any command that merely
    -- mentions the host name.
    local prog = (c:match("^(%S+)") or ""):match("[^/]+$") or ""
    local isConn = prog == "mosh" or prog == "mosh-client" or prog == "ssh"
      or (prog == "login" and (c:match(" mosh ") or c:match(" ssh ")))
    if isConn then
      for _, n in ipairs(HOST_NEEDLES) do
        if c:match(n) then return true end
      end
    end
    for _, k in ipairs(kids[p] or {}) do table.insert(queue, k) end
  end
  return false
end

local function frontMinervaWindow()
  local app = hs.application.frontmostApplication()
  if not app or app:bundleID() ~= GHOSTTY then return nil end
  if not isMinervaPid(app:pid()) then return nil end
  return app:focusedWindow()
end

local function hasType(types, uti)
  for _, t in ipairs(types or {}) do
    if t == uti then return true end
  end
  return false
end

-- Write the clipboard image to TMP as PNG. Prefer the raw PNG bytes (exact,
-- full resolution); fall back to converting whatever image is there.
local function clipboardImageToTmp(types)
  if hasType(types, "public.png") then
    local data = hs.pasteboard.readDataForUTI(nil, "public.png")
    if data and #data > 0 then
      local f = io.open(TMP, "wb")
      if f then f:write(data); f:close(); return true end
    end
  end
  local img = hs.pasteboard.readImage()
  if img then return img:saveToFile(TMP) end
  return false
end

local function run(shellCmd, done)
  hs.task.new("/bin/sh", function(code, out, err)
    done(code == 0, (err ~= "" and err) or out)
  end, { "-c", shellCmd }):start()
end

local function pasteToMinerva()
  local win = frontMinervaWindow()
  local types = hs.pasteboard.contentTypes() or {}

  if hasType(types, "public.file-url") then
    hs.alert.show("Copied files: drag them into the terminal instead")
    return
  end

  if clipboardImageToTmp(types) then
    hs.alert.show("Sending image to Minerva…", 0.6)
    run(SSH .. " '~/.local/bin/clip-in png' < '" .. TMP .. "'", function(ok, msg)
      os.remove(TMP)
      if not ok then
        hs.alert.show("Minerva paste failed: " .. (msg or ""):gsub("%s+$", ""), 3)
        return
      end
      local now = hs.window.focusedWindow()
      if win and now and now:id() == win:id() then
        hs.eventtap.keyStroke({ "ctrl" }, "v", 0)
      else
        hs.alert.show("Image is on Minerva's clipboard: Ctrl+V in Claude")
      end
    end)
    return
  end

  local text = hs.pasteboard.readString()
  if text and text ~= "" then
    if win then hs.eventtap.keyStroke({ "cmd" }, "v", 0) end
    local f = io.open(TMP .. ".txt", "w")
    if f then
      f:write(text); f:close()
      run(SSH .. " '~/.local/bin/clip-in text' < '" .. TMP .. ".txt'", function(ok, msg)
        os.remove(TMP .. ".txt")
        if not ok then
          hs.alert.show("Minerva clipboard sync failed: " .. (msg or ""):gsub("%s+$", ""), 3)
        elseif not win then
          hs.alert.show("Text is on Minerva's clipboard", 0.8)
        end
      end)
    end
    return
  end

  hs.alert.show("Clipboard is empty (or a type I can't send)")
end

minervaPasteHotkey = hs.hotkey.bind({ "ctrl", "shift" }, "v", pasteToMinerva)

return { isMinervaPid = isMinervaPid }  -- for testing from the hs CLI
