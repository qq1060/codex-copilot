---
name: codex-copilot
description: "Orchestrate local Codex (`gpt-6.2-astra` + `max` + `Fast`) bound to Codex Desktop UI (`codex://` hot-open + `codex queue` + `kqueue` rollout streaming) across four isolated lanes: read-only blind critique/review (Lane A), scratch benchmark/data offload (Lane B), Desktop-hosted separate-window browser tasks (Lane C), and isolated detached-worktree code implementation with external verification and primary-agent subtractive review (Lane D), while keeping requirements, oracle freezing, final integration, and all human-facing deliverables (reports, charts, PR/paper prose) with the primary agent."
---

# Codex Copilot (Desktop-Bound Edition)

Use yourself (the primary agent) as the **author and decision-maker**, and orchestrate local Codex **deeply bound to the Codex Desktop UI** (`--transport desktop` by default) so the user can inspect, steer, answer questions, stop, or continue any delegated session directly inside the Codex app.

## Core Division of Labor (AI Infra / LLM 4-Lane Dual-Model Harness)

Route by **behavioral risk** and keep a hard line between primary-agent synthesis/integration and Codex's isolated empirical execution:

1. **Owned 100% by the primary agent (Gemini 4 Neon — never delegated to Codex)**:
   - Clarifying requirements, reading papers/codebases for layered walkthroughs, freezing numerical reference oracles/tolerances, and making small local edits whose full impact is immediately verifiable.
   - **Subtractive de-bloat review & final integration** for Lane D patches (requiring a 4-part proof before deleting any safety guard, re-running external verification, and explicitly applying the verified patch).
   - Generating all human-facing deliverables: concise conclusions, architecture trade-offs, Markdown reports, PR descriptions, charts (`.png`/`.svg`), comparison tables, or paper drafts — translating Codex's dense machine logs into clear human prose.
   - Final engineering judgment on whether to accept, simplify, or reject review suggestions, plus verifying sibling call sites/configs via `git grep` before closing.
2. **Delegated to Codex (`gpt-6.2-astra` + `max` + `Fast`) inside Codex Desktop sessions (isolated execution + live UI visibility)**:
   - **Lane A — Read-Only Blind Critique & Review**: Strict read-only review (enforced in parser; `-s` cannot weaken it) of diffs, subtracted Lane D candidates, or blind counter-plans for large architecture/optimization proposals (pass ONLY the user's raw goal + repo/hardware constraints, never the primary agent's draft/bias).
   - **Lane B — Throwaway Execution, Kernel Parity & Data Collection**: Disposable scripts, SGLang/vLLM/kernel benchmarks, profiling/trace parsing, or remote GPU verification of Lane D patches in `/tmp/codex-jobs/<task>/`. Codex stops at verified raw structured data (`metrics.json`/`.csv`, `run_meta.json`, `sample_outputs.jsonl`, parity metrics, logs) — never human reports or charts.
   - **Lane C — Desktop-Hosted Browser / GUI Automation**: Uses `--transport desktop --require-desktop` so delegated sessions inherit `ChatGPT for Chrome` (`BROWSER_USE_ACCESS_PIPE_PATH`) and `iab` with 0 Chrome 144+ `DevToolsActivePort` modal storms — strictly inside a **dedicated separate Chrome window**.
   - **Lane D — Isolated Worktree Code Implementation**: Detached worktree (`--worktree <slug>`) outside the source repo and `/tmp` for high-behavioral-risk AI Infra code (CUDA/Triton/CUTLASS/TIRx kernels, bindings, dtype/scale semantics, stream sync, scheduler state machines, AOT lowering, backend routing, or cross-file refactors — even a 1-line stride change). Host exports a complete patch (including new untracked files) and runs authoritative external `--verify-cmd`; Codex never commits or pushes.
3. **AI Infra Anti-Carelessness Gate, Two-Tier Review & Correction Ratchet**:
   - **Evidence before reporting**: Never declare a speedup, parity pass, or fix complete from intuition; cite real command exit codes, active backend/`ServerArgs`, loaded module/`.so` path, CUDA sync + warmup methodology, zero silent fallbacks, and numerical error metrics (`max_abs`/`rtol`/`cos_sim`). Label unverified inferences explicitly as speculation.
   - **P0-only blocking + 2-round circuit breaker**: Only concrete reproducible P0 hazards (numerical/precision bugs, OOB/race/deadlock/OOM, CUDA Graph breaks, silent slow-path fallbacks, API/config contract breaks, shared-GPU isolation violations) with exact trigger paths block delivery; cap automated review/repair loops at **2 rounds** and escalate deadlocks to the user in 3 sentences.
   - **Correction-to-check ratchet**: Whenever the user corrects an error or review catches a real bug, harden against that class in the same fix in priority order: (1) deterministic unit/parity/audit test, (2) structural/interface constraint eliminating silent fallbacks, (3) repo `AGENTS.md` or persistent project memory (prune prose rules once checks enforce them).
   - **Rare Antigravity Opus 5.5 escalation**: Keep ~95% of AI Infra work on Gemini + GPT; reserve Antigravity's limited Opus 5.5 quota strictly for single-round compressed consultations (1-page self-contained brief, no repo-wide tool loops) on major architecture deadlocks, gnarly bugs stuck after 2 rounds, or final paper/RFC/OSS PR polish after GPT has audited all numbers and citations.

## Desktop UI Binding & Live User Interaction

By default, `scripts/codex_runner.py` binds every task to a persistent Codex Desktop thread with **zero callback-prompt pollution**:

1. **New thread (`--mode exec` or `--mode review` without `--session-id`)**:
   - Seeds an empty Desktop-compatible thread (`source="vscode"`, `threadSource="user"`) via a short-lived `codex app-server --stdio` handshake pinned to `gpt-6.2-astra` + `max` + `priority`, sets a sidebar title (`--title`), and immediately releases `~/.codex/thread-writer-locks/<id>.lock`.
   - Hot-opens `codex://threads/<thread_id>` silently in Codex Desktop (`open -g`, or pass `--foreground` when the user wants the window focused immediately) and waits via `kqueue` for Codex Desktop to claim the writer lock.
   - Enqueues the clean prompt via `codex queue --thread <id> --message ... --resume` and streams native events (`turn_context`, tool calls, token usage, `task_complete`, `turn_aborted`) straight from `~/.codex/sessions/.../rollout-*-<id>.jsonl` via macOS `kqueue` (`KQ_FILTER_VNODE`) — no shell `reply` callback command is injected into the conversation, keeping `-s read-only` sandboxes 100% compatible.
   - **Automatic fallback**: If Codex Desktop is not running (lock unclaimed within `--desktop-lock-timeout`, default `4s`), the runner automatically executes the turn via `codex app-server --stdio`; the thread still persists at `codex://threads/<id>` for later inspection in the app.
2. **Existing thread (`--session-id <uuid_or_deeplink>` / `--thread`)**:
   - Accepts either a bare UUID, an exact thread name, or a `codex://threads/<uuid>` link copied from Codex Desktop.
   - Verifies thread compliance in `~/.codex/state_*.sqlite` before queueing, hot-opens the thread if not yet open in Desktop, and appends the follow-up turn in the same live Desktop conversation.
3. **Interactive handoff with the user**:
   - Always surface the `thread_id` and `codex://threads/<thread_id>` deep link when reporting long-running dispatches or final results so the user can jump straight into the session.
   - While a turn runs in Codex Desktop, the user can **steer** (type follow-up guidance mid-turn), **answer `request_user_input_async` prompts**, or click **Stop** (`turn_aborted`, runner exits cleanly with code `130` so control returns immediately without hanging).

## Preflight & Hardcoded Model Policy (`gpt-6.2-astra` + `max` + `Fast`)

All invocations across `desktop`, `app-server`, and `exec` transports are **strictly pinned** to **`gpt-6.2-astra`**, **`model_reasoning_effort="max"`**, and **`service_tier="priority"` (`Fast`)**:

- **Mandatory CLI binary resolution**: `scripts/codex_runner.py` automatically prefers `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex` on macOS so older `PATH`/`nvm` binaries never reject `gpt-6.2-astra`.
- **Two-stage zero-downgrade enforcement**:
  1. **Handshake & SQLite preflight**: Thread creation/resume injects and verifies `model="gpt-6.2-astra"`, `model_reasoning_effort="max"`, and `service_tier="priority"`. When resuming an existing thread, unlocked legacy threads are upgraded first; if a thread is currently locked open in Codex Desktop on a lower model/effort (e.g. `gpt-6.1-terra` or `high`), `codex_runner.py` aborts immediately (exit `2`) rather than silently running on the wrong model.
  2. **Runtime `turn_context` check**: As soon as Codex Desktop writes `turn_context` to the rollout JSONL, the watcher verifies `model == "gpt-6.2-astra"` and `effort == "max"`.
- **Zero-downgrade redline**: **NEVER** fall back to `gpt-6.1-terra`, `gpt-6.1-*`, `gpt-6-*`, `gpt-5.6-*`, or lower `model_reasoning_effort`. If `gpt-6.2-astra` fails due to quota/auth/outage, **stop immediately and report the exact error to the user**.

## Lane Routing

Read only the reference file for the active lane before dispatching:

| Lane | When to Use | Sandbox / Isolation | Reference |
| --- | --- | --- | --- |
| **Lane A · Review** | Blind counter-plan or P0/P1/P2 diff review (incl. new files & Gemini subtraction diffs) | Strict `-s read-only` (parser-enforced) | [references/lane-review.md](references/lane-review.md) |
| **Lane B · Offload** | Disposable scripts, SGLang/kernel benchmarks, remote GPU verification of Lane D patches | Scratch dir `/tmp/codex-jobs/<task>/` (`-s workspace-write`); repo read-only | [references/lane-offload.md](references/lane-offload.md) |
| **Lane C · Computer Use** | Browser/GUI automation in a dedicated separate Chrome window via Desktop host | `--transport desktop --require-desktop` + separate Chrome window; isolated scratch cwd | [references/lane-computer-use.md](references/lane-computer-use.md) |
| **Lane D · Implement** | High-behavioral-risk AI Infra code (kernels, bindings, sync/Graph, schedulers, cross-file refactors) | Detached worktree (`--worktree <slug>`) outside repo & `/tmp`; host patch export + external `--verify-cmd` | [references/lane-implement.md](references/lane-implement.md) |

## Macro Task Decomposition & Token Budget

Each new Codex thread carries ~29K cold-start input tokens from workspace instructions and plugin/tool schemas:

1. **Never forward vague goals**: Decompose the macro goal yourself first. Freeze reference oracles, tolerances, and architecture boundaries yourself; compile each delegated piece into a concrete work order specifying exact scope, forbidden paths/GPUs, and required verification / return fields.
2. **Risk-aware 3-step threshold (no micro-delegation)**: Handle quick lookups, `grep`/`read_file` checks, docs, or low-risk single-file edits solvable in ≤3 local steps yourself. Route high-behavioral-risk changes (even a 1-line stride/sync/dtype change) to **Lane D**.
3. **Coarse-grained batching (merge, don't shard)**: Bundle related backend steps—such as sweeping `c=1/2/4/8`, parsing logs, and writing one `metrics.json`—into **a single work order** inside one Desktop thread so cold-start overhead is paid once and subsequent turns hit prompt cache.
4. **Concurrency cap (≤2 parallel threads) & resource locks**: Run at most **2** concurrent `codex_runner.py` processes, reserved for genuinely long, independent work. Parallel jobs must use disjoint `/tmp/codex-jobs/<subtask>/` directories and non-overlapping `CUDA_VISIBLE_DEVICES`.
5. **Bounded automated follow-ups**: Cap automated `resume` re-checks initiated by you at **2 rounds** per task (explicit user-driven interactions in Codex Desktop or user-requested continuations are unrestricted).

## Supervised Execution (`scripts/codex_runner.py`)

Run Codex tasks through `scripts/codex_runner.py` (defaults to `--transport desktop` on macOS; use background `run_command` + reactive wakeup for long runs, never `sleep` polling loops):

```bash
# Lane A: read-only review hot-opened in Codex Desktop
python3 scripts/codex_runner.py \
  --mode exec \
  --cwd /absolute/path/to/repo \
  --title "[Review] repo: feature/fix scope" \
  --session-file /tmp/codex-review.session \
  --prompt-file /tmp/codex-review-prompt.txt \
  --output-last-message /tmp/codex-review-last.txt \
  -- \
  -s read-only

# Quick diff review in Codex Desktop (auto-builds read-only anti-overengineering review thread)
python3 scripts/codex_runner.py \
  --mode review \
  --cwd /absolute/path/to/repo \
  --title "[Review] uncommitted diff" \
  -- \
  --uncommitted

# Follow-up in the same Codex Desktop session (accepts UUID or codex://threads/<uuid>)
python3 scripts/codex_runner.py \
  --mode resume \
  --session-id "$THREAD_ID" \
  --cwd /absolute/path/to/repo \
  --prompt "Re-check only the updated hunk; skip items previously rejected by design." \
  -- \
  -s read-only
# Lane D: isolated detached worktree implementation + authoritative external verifier
python3 scripts/codex_runner.py \
  --mode exec \
  --require-desktop \
  --cwd /absolute/path/to/repo \
  --worktree fused-op-fix \
  --title "[Impl] fused_op stride & parity fix" \
  --prompt-file /tmp/codex-jobs/fused-op-fix/brief.txt \
  --output-last-message /tmp/codex-jobs/fused-op-fix/last_message.txt \
  --verify-cmd "pytest -q tests/test_fused_op.py"

# Lane D: re-attach after timeout (124) / interrupt (130), or re-verify after Gemini subtraction
python3 scripts/codex_runner.py --mode attach --cwd /absolute/path/to/repo --worktree fused-op-fix
python3 scripts/codex_runner.py --mode verify --cwd /absolute/path/to/repo --worktree fused-op-fix
```

### Interpreting Runner Stream & Desktop Interactions

- Capture `session=<thread_id> deep_link=codex://threads/<thread_id>` emitted at dispatch.
- Pass `--require-desktop` on Lane C and Lane D tasks when headless `app-server` fallback must be rejected (fails closed with exit `1`).
- Pass `--foreground` only when the user explicitly asks to pop Codex Desktop to the front; default `open -g` loads the thread silently in the background without stealing window focus.
- Exit code `130` means either the user clicked **Stop** in Codex Desktop (`desktop_ui_stop`) or the local watcher was interrupted (`local_sigint`); exit `124` means timeout. Never auto-retry blindly — use `--mode attach` on Lane D to resume observation without requeuing.
- Pass `--transport app-server` when the user explicitly requests background-only execution without touching open Codex Desktop windows, or `--transport exec` on headless Linux machines (not supported for `--worktree`).

## Global Redlines

Enforce these invariants in every prompt sent to Codex:

- **No Git history/remote mutations**: Codex must never run `git commit`, `git push`, `git reset --hard`, or alter Git `user.name` / `user.email`.
- **No recursive delegation**: Codex must not spawn Claude or nested external coding agents.
- **Separate Chrome window & zero raw `DevToolsActivePort` scripts**: Even inside Desktop-hosted threads, browser tasks must create and reuse a dedicated separate Chrome window (never touching the user's personal browser windows/tabs), and must never spawn per-step raw WebSocket scripts against `~/Library/Application Support/Google/Chrome/DevToolsActivePort`.
- **Bounded automated iteration**: Cap self-initiated `resume` follow-ups at **2 rounds** per task.
- **Log hygiene**: Keep `--raw-log` and `--show-stderr` off by default because raw streams may include sensitive repository content or environment details.
