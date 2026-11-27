# Lane C — Computer Use & Browser Automation

Use this lane when delegating repetitive GUI or browser interactions to Codex's built-in `computer_use` / `browser_use` / `cua_repl` runtime.

## 1. Mandatory Separate Browser Window Rule

Include this verbatim requirement in every browser/GUI task brief:

1. **Create a dedicated window first**: Before opening or navigating any URL, create a brand-new, separate browser window (`chrome.windows.create` or a dedicated browser window instance) and record its `windowId` / window handle.
2. **Reuse only that window**: Perform all subsequent tab creations, navigations, and clicks strictly inside that recorded agent window. **Never** open new tabs, switch active tabs, or overwrite pages in the user's personal browser windows.
3. **Scoped cleanup**: When closing temporary pages at the end of the task, close only tabs/windows belonging to the dedicated agent window.

Exception: Only inspect an already-open user tab in place when the user explicitly asks to read that specific open tab, and keep that inspection strictly read-only.

## 2. Stop-Before-Commit Redlines

Instruct Codex to pause immediately and return control (do **not** guess, click through, or work around) when encountering:

- Login prompts, SSO/MFA challenges, or CAPTCHAs / anti-bot gates
- Payments, billing changes, or resource quota purchases
- Publishing external messages, PR comments, emails, or form submissions with side effects
- Deleting data, stopping shared jobs/containers, or changing production settings

## 3. Invocation & macOS Runtime Notes

- Set `-c model_reasoning_effort='"medium"'` so per-step UI decisions do not stall on multi-minute reasoning traces.
- Keep the working directory pointed at an isolated scratch folder (`/tmp/codex-jobs/<ui-task>/`) with `--skip-git-repo-check` so screenshots or downloaded artifacts land outside source repositories:
  ```bash
  mkdir -p /tmp/codex-jobs/<ui-task>
  python3 scripts/codex_runner.py \
    --mode exec \
    --cwd /tmp/codex-jobs/<ui-task> \
    --prompt-file /tmp/codex-jobs/<ui-task>/brief.txt \
    --session-file /tmp/codex-jobs/<ui-task>/session.txt \
    -- \
    -s workspace-write \
    -c sandbox_workspace_write.network_access=true \
    --skip-git-repo-check \
    -c model_reasoning_effort='"medium"'
  ```
- **macOS TCC permissions**: If Codex hits `Operation not permitted` (`EPERM`) on screen capture, accessibility hooks, or protected folders, do not attempt `sudo` or `xattr -c`; report the permission boundary so the user can grant access or restart the terminal app.

## 4. Machine-Readable Return Contract

Require Codex to finish with a structured summary (JSON or key-value block) for the primary agent:

- `status`: `completed` | `paused_for_user` | `blocked`
- `agent_window_id`: identifier/state of the dedicated window and whether it was closed or left open for inspection
- `extracted_data`: raw fields collected from the UI
- `artifacts`: paths to verification screenshots or downloaded files under `/tmp/codex-jobs/<ui-task>/`

Verify the artifacts/fields yourself and write the concise user-facing summary directly.
