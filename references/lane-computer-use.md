# Lane C — Desktop-Hosted Computer Use & Browser Automation

Use this lane for GUI or browser interactions executed through **Codex Desktop (`--transport desktop`)**, strictly isolated inside a **dedicated separate browser window**.

## 0. Transport Gate: Desktop Host Pipe vs Headless Fallback (Mandatory)

1. **When Codex Desktop is running (`--transport desktop --require-desktop`)**:
   - Pass `--require-desktop` so `codex_runner.py` fails closed (exit `1`) if Codex Desktop does not claim the thread lock instead of silently falling back to headless `app-server`.
   - Because `codex_runner.py` dispatches the turn directly into the live Codex Desktop app via `codex://` + `codex queue`, the thread runs inside the Desktop host and receives `BROWSER_USE_ACCESS_PIPE_PATH`, `BROWSER_USE_ACCESS_EXECUTOR_ID`, and `BROWSER_USE_ACCESS_VERIFYING_IDENTITY`.
   - Codex can therefore drive `ChatGPT for Chrome` (Native Messaging extension) inside a **dedicated separate Chrome window** (aligned with the global browser rule) with **0 Chrome remote-debugging modal storms**, and the user can approve or supervise UI steps directly inside Codex Desktop.
2. **When Codex Desktop is NOT running (fallback to `app-server` or `--transport exec`)**:
   - Standalone `app-server` / `codex exec` processes do **not** have the Desktop extension pipe. If Codex falls back to reading `~/Library/Application Support/Google/Chrome/DevToolsActivePort` and spawning short-lived per-step WebSocket scripts, **Chrome 144+ pops up `"Allow remote debugging?"` on every reconnection**.
   - Therefore, if Codex Desktop is closed, **do NOT delegate authenticated daily-Chrome tasks to headless Codex**. Route instead to:
     - **Persistent `chrome-devtools` MCP** held by the primary agent (single long-lived connection, dedicated separate Chrome window), OR
     - **Dedicated agent Chrome profile** launched with `--remote-debugging-port=9222 --user-data-dir="$HOME/.cache/agent-chrome-profile"`.
3. **Hard Redline inside every Lane C brief**:
   - Explicitly forbid Codex from reading `~/Library/Application Support/Google/Chrome/DevToolsActivePort` or opening/closing per-step raw CDP WebSocket scripts against the user's default Chrome profile.
   - If `browser_use` / `node_repl` reports `browser access host was unavailable`, Codex must **stop immediately and return `status: "blocked"`** rather than improvising raw CDP workarounds.

## 1. Mandatory Separate Browser Window Rule

Include this verbatim requirement in every browser/GUI task brief:

1. **Create a dedicated window first**: Before opening or navigating any URL, create a brand-new, separate browser window (`chrome.windows.create` or a dedicated browser window instance) and record its `windowId` / window handle.
2. **Reuse only that window**: Perform all subsequent tab creations, navigations, and clicks strictly inside that recorded agent window. **Never** open new tabs, switch active tabs, or overwrite pages in the user's personal browser windows.
3. **Scoped cleanup**: When closing temporary pages at the end of the task, close only tabs/windows belonging to the dedicated agent window.

Exception: Only inspect an already-open user tab in place when the user explicitly asks to read that specific open tab, and keep that inspection strictly read-only.

## 2. Stop-Before-Commit Redlines

Instruct Codex to pause immediately (via `request_user_input_async` in Codex Desktop or returning `status: "paused_for_user"`) and never guess, click through, or work around when encountering:

- Login prompts, SSO/MFA challenges, or CAPTCHAs / anti-bot gates
- Payments, billing changes, or resource quota purchases
- Publishing external messages, PR comments, emails, or form submissions with side effects
- Deleting data, stopping shared jobs/containers, or changing production settings

## 3. Invocation & macOS Runtime Notes

- Keep `gpt-6.2-astra` + `model_reasoning_effort="max"` + `service_tier="priority"` (`Fast`) pinned per global policy.
- Keep `--cwd` pointed at an isolated scratch folder (`/tmp/codex-jobs/<ui-task>/`) so screenshots or downloaded artifacts land outside source repositories:
  ```bash
  mkdir -p /tmp/codex-jobs/<ui-task>
  python3 scripts/codex_runner.py \
    --mode exec \
    --transport desktop \
    --require-desktop \
    --cwd /tmp/codex-jobs/<ui-task> \
    --title "[Browser] <ui-task>" \
    --session-file /tmp/codex-jobs/<ui-task>/session.txt \
    --prompt-file /tmp/codex-jobs/<ui-task>/brief.txt \
    --output-last-message /tmp/codex-jobs/<ui-task>/last_message.txt \
    -- \
    -s workspace-write \
    -c sandbox_workspace_write.network_access=true
  ```
- **macOS TCC permissions**: If Codex hits `Operation not permitted` (`EPERM`) on screen capture, accessibility hooks, or Desktop-adjacent folders, do not attempt `sudo` or `xattr -c`; report the permission boundary so the user can grant access or restart the app.

## 4. Machine-Readable Return Contract

Require Codex to finish with a structured summary (JSON or key-value block) for the primary agent:

- `status`: `completed` | `paused_for_user` | `blocked`
- `agent_window_id`: identifier/state of the dedicated window and whether it was closed or left open for inspection
- `extracted_data`: raw fields collected from the UI
- `artifacts`: paths to verification screenshots or downloaded files under `/tmp/codex-jobs/<ui-task>/`

Verify the artifacts/fields yourself, surface the `codex://threads/<thread_id>` link, and write the concise user-facing summary directly.
