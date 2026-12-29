-- Rex History: native Rex command palette actions using rex.ui.pick.
-- Delegates snapshot recording and restore to ~/.local/bin/rex-history.
-- Load from ~/.config/rex/init.lua with: require("history")

local BIN = os.getenv("HOME") .. "/.local/bin/rex-history"

local function exec_lines(argv)
  local res = rex.exec(argv)
  if not res or not res.stdout then return {} end
  local items = {}
  for line in res.stdout:gmatch("[^\r\n]+") do
    local cols = {}
    local start = 1
    while true do
      local sep = line:find("\t", start, true)
      if not sep then
        table.insert(cols, line:sub(start))
        break
      end
      table.insert(cols, line:sub(start, sep - 1))
      start = sep + 1
    end
    if cols[1] and cols[1] ~= "" then
      table.insert(items, {
        id = cols[1],
        title = (cols[2] and cols[2] ~= "") and cols[2] or cols[1],
        subtitle = (cols[3] and cols[3] ~= "") and cols[3] or nil,
        detail = (cols[4] and cols[4] ~= "") and cols[4] or nil,
        icon = (cols[5] and cols[5] ~= "") and cols[5] or nil,
      })
    end
  end
  return items
end

local function restore_target(target, extra)
  local argv = { BIN, "restore", target }
  if extra then
    for _, flag in ipairs(extra) do
      table.insert(argv, flag)
    end
  end
  local res = rex.exec(argv)
  return ((res and res.stdout) or ""):gsub("%s+$", "")
end

rex.action{
  name = "history_session",
  title = "History: Session…",
  category = "History",
  keywords = "history session restore closed reopen snapshot recover",
  run = function()
    local items = exec_lines({ BIN, "_rex-items", "session" })
    if #items == 0 then return "No Rex sessions recorded yet." end
    local choice = rex.ui.pick{
      title = "Rex History: Session (focus live / restore closed)",
      placeholder = "Filter sessions…",
      items = items,
    }
    if not choice then return end
    return restore_target(choice)
  end,
}

rex.action{
  name = "history_session_snapshot",
  title = "History: Restore Session Snapshot…",
  category = "History",
  keywords = "history session snapshot rollback recover lost tabs",
  run = function()
    local sessions = exec_lines({ BIN, "_rex-items", "session" })
    if #sessions == 0 then return "No Rex sessions recorded yet." end
    local sid = rex.ui.pick{
      title = "Choose session for snapshot rollback",
      placeholder = "Filter sessions…",
      items = sessions,
    }
    if not sid then return end
    local snaps = exec_lines({ BIN, "_rex-items", "snapshots", sid, "--no-refresh" })
    if #snaps == 0 then return "No snapshots found for that session." end
    local snap_id = rex.ui.pick{
      title = "Choose snapshot to restore missing tabs",
      placeholder = "Filter snapshots…",
      items = snaps,
    }
    if not snap_id then return end
    return restore_target(snap_id)
  end,
}

rex.action{
  name = "history_tab",
  title = "History: Tab…",
  category = "History",
  keywords = "history tab window restore closed reopen splits agents",
  run = function()
    local items = exec_lines({ BIN, "_rex-items", "tab" })
    if #items == 0 then return "No Rex tabs recorded yet." end
    local choice = rex.ui.pick{
      title = "Rex History: Tab (focus live / restore closed)",
      placeholder = "Filter tabs…",
      items = items,
    }
    if not choice then return end
    return restore_target(choice)
  end,
}

rex.action{
  name = "history_reopen_closed_tabs",
  title = "History: Reopen Closed Tabs…",
  category = "History",
  keywords = "history reopen restore multiple closed tabs undo recover",
  run = function()
    local items = exec_lines({ BIN, "_rex-items", "closed-tabs" })
    if #items == 0 then return "No closed tabs in history." end
    local chosen = rex.ui.pick{
      title = "Reopen closed tabs (Cmd+Return to confirm)",
      placeholder = "Filter closed tabs…",
      multiple = true,
      confirm = "Reopen",
      items = items,
    }
    if not chosen or #chosen == 0 then return end
    local out = {}
    for _, wid in ipairs(chosen) do
      table.insert(out, restore_target(wid))
    end
    return table.concat(out, "\n")
  end,
}

rex.action{
  name = "history_pane",
  title = "History: Pane…",
  category = "History",
  keywords = "history pane block restore closed reopen agent claude agy codex",
  run = function()
    local items = exec_lines({ BIN, "_rex-items", "pane" })
    if #items == 0 then return "No Rex panes recorded yet." end
    local choice = rex.ui.pick{
      title = "Rex History: Pane (focus live / restore closed)",
      placeholder = "Filter panes…",
      items = items,
    }
    if not choice then return end
    return restore_target(choice)
  end,
}

rex.action{
  name = "history_save",
  title = "History: Save Snapshot Now",
  category = "History",
  keywords = "history save snapshot checkpoint record backup",
  run = function()
    local res = rex.exec({ BIN, "save" })
    return ((res and res.stdout) or ""):gsub("%s+$", "")
  end,
}

-- ctrl+a shift+h opens the native Rex tab history picker
rex.bind("ctrl+a>shift+h", "history_tab")
