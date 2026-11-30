---
name: off
description: Disable automatic Outline persistence without removing the plugin.
---

Toggle automatic persistence for worklog-persist.

- Disable: `bash ${CLAUDE_PLUGIN_ROOT}/scripts/persistence-state.sh off`
- Re-enable: `bash ${CLAUDE_PLUGIN_ROOT}/scripts/persistence-state.sh on`
- Status: `bash ${CLAUDE_PLUGIN_ROOT}/scripts/persistence-state.sh status`

When off, automatic hooks stay silent, including proactive checkpoint hooks and
the independent Stop guard. Checkpoint tracking verbs are disabled; pending entries
are retained. The plugin stays installed and manual lifecycle commands remain
available without automatic tracking. `WORKLOG_HOOK_OFF=1` also forces off.

Run the requested toggle and report the new status.
