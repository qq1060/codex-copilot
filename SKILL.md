---
name: codex-copilot
description: "Orchestrate OpenAI Codex CLI as a headless backend engine while keeping all production code authoring and human-facing deliverables (reports, charts, tables, PR text) with the primary agent. Use when the user asks to pair with Codex on a macro task, review code or plans with Codex, offload throwaway scripts or LLM serving benchmarks/sweeps to Codex, or delegate isolated browser/desktop Computer Use tasks to Codex."
---

# Codex Copilot

Use yourself (the primary agent) as the **author and decision-maker**, and use local `codex` CLI strictly as a **headless backend engine**.

## Core Division of Labor

Keep a hard line between human-facing artifacts and backend execution:

1. **Owned 100% by the primary agent (never delegated to Codex)**:
   - Writing and editing production/repository code.
   - Generating all human-facing deliverables: Markdown reports, PR descriptions, charts (`.png`/`.svg`), comparison tables, spreadsheets, slides, or PDFs.
   - Final engineering judgment on whether to accept, simplify, or reject review suggestions.
2. **Delegated to Codex (machine-to-machine outputs only)**:
   - **Lane A — Read-Only Review**: Adversarial review of your diffs or technical plans. Codex returns structured findings to you; you verify and decide what to adopt.
   - **Lane B — Throwaway Execution & Data Collection**: Writing disposable scripts, running serving benchmarks/parameter sweeps, or parsing logs in an isolated scratch directory. Codex stops at raw structured data (`metrics.json`/`.csv`, effective `ServerArgs`, output samples, logs) — never reports or charts.
   - **Lane C — Computer Use / Browser Automation**: Repetitive desktop or browser GUI actions inside an isolated browser window, returning raw extracted fields, status, and verification screenshots to you.

## Preflight & Model Selection

Check the local CLI and active model list before dispatching work:

```bash
command -v codex
codex --version
jq -r '.models[] | select(.visibility=="list") | [.slug, (.display_name // ""), (.default_reasoning_level // "")] | @tsv' ~/.codex/models_cache.json
```

- Treat model availability as runtime state tied to the active account (`~/.codex/auth.json` + `~/.codex/models_cache.json`).
- If the default model in `~/.codex/config.toml` fails with `model is not supported when using Codex with a ChatGPT account` (common when model-cache refresh times out or after switching accounts), select an explicit listed slug from `models_cache.json` via `-m <slug>`. Never guess a model slug.
- Override reasoning effort per lane instead of leaving global `xhigh` on every task:
  - **Lane A (Review)**: `-c model_reasoning_effort="xhigh"` or `"high"`
  - **Lane B (Throwaway scripts / benchmarks)**: `-c model_reasoning_effort="high"` or `"medium"`
  - **Lane C (Computer Use)**: `-c model_reasoning_effort="medium"`

## Lane Routing

Read only the reference file for the active lane before dispatching:

| Lane | When to Use | Sandbox / Isolation | Reference |
| --- | --- | --- | --- |
| **Lane A · Review** | Critique a code diff or design plan without touching files | `-s read-only` (or `review` + `-c sandbox_mode="read-only"`) | [references/lane-review.md](references/lane-review.md) |
| **Lane B · Offload** | Disposable scripts, serving evals/sweeps, log extraction | Scratch dir `/tmp/codex-jobs/<task>/`; repo read-only | [references/lane-offload.md](references/lane-offload.md) |
| **Lane C · Computer Use** | GUI / browser tasks via Codex Computer Use | Dedicated agent browser window; stop before irreversible actions | [references/lane-computer-use.md](references/lane-computer-use.md) |

## Macro Task Decomposition & Token Budget

When the user hands off a high-level, multi-stage goal to complete alongside Codex, decompose it with strict token-efficiency gates (each new `codex exec` session carries ~28K cold-start input tokens from local plugin/tool schemas):

1. **Never forward vague goals**: Decompose the macro goal yourself first. Keep architecture decisions, repository code edits, and final charts/reports with yourself; compile each delegated piece into a concrete work order specifying exact scope, forbidden paths/GPUs, and required machine-readable return fields.
2. **3-step threshold (no micro-delegation)**: Handle quick lookups, `grep`/`read_file` checks, or small edits solvable in ≤3 local steps yourself. Never spin up Codex for trivial sub-questions.
3. **Coarse-grained batching (merge, don't shard)**: Bundle related backend steps—such as sweeping `c=1/2/4/8`, parsing logs, and writing one `metrics.json`—into **a single work order** inside one Codex session so cold-start overhead is paid once and subsequent turns hit prompt cache.
4. **Concurrency cap (≤2 parallel processes) & resource locks**: Run at most **2** concurrent `codex_runner.py` processes, reserved for genuinely long, independent work (e.g. a remote baseline benchmark in Lane B alongside a deep read-only audit in Lane A). Parallel jobs must use disjoint `/tmp/codex-jobs/<subtask>/` directories and non-overlapping `CUDA_VISIBLE_DEVICES`; serialize steps that share GPUs or depend on prior results, pruning downstream steps immediately if an earlier gate falsifies the hypothesis.
5. **Reasoning & retry valve**: Reserve `high`/`xhigh` effort for Lane A reviews; default Lane B scripts/sweeps and Lane C UI tasks to `medium` (use `high` only for non-trivial parsers), and cap `resume` follow-ups at 2 rounds.

## Supervised Execution (`scripts/codex_runner.py`)

Always run non-interactive Codex tasks through the bundled JSONL runner so progress, `thread_id`, idle heartbeats, and process-group timeouts are observable:

```bash
# Lane A: read-only review with custom anti-overengineering prompt
python3 scripts/codex_runner.py \
  --mode exec \
  --cwd /absolute/path/to/repo \
  --prompt-file /tmp/codex-review-prompt.txt \
  --output-last-message /tmp/codex-review-last.txt \
  -- \
  -s read-only \
  -c model_reasoning_effort='"high"'

# Built-in diff review (quick uncommitted or base-branch check)
python3 scripts/codex_runner.py \
  --mode review \
  --cwd /absolute/path/to/repo \
  -- \
  --uncommitted \
  -c sandbox_mode='"read-only"'

# Follow-up / incremental re-check in the same thread
python3 scripts/codex_runner.py \
  --mode resume \
  --session-id "$THREAD_ID" \
  --cwd /absolute/path/to/repo \
  --prompt "Re-check only the updated hunk; skip items previously rejected by design." \
  -- \
  -c sandbox_mode='"read-only"'
```

### Interpreting Runner Stream & Failures

- Capture `session=<thread_id>` emitted at startup (`thread.started`).
- Item-level error items (`[codex warn] ...`, such as unsupported `service_tier = "priority"` fallback notices) are non-fatal configuration warnings. Treat top-level `error` / `turn.failed` events or nonzero exit codes as real failures.
- Long silent intervals under `high`/`xhigh` reasoning are normal while waiting on reasoning tokens; rely on runner heartbeats (`--idle-seconds`) rather than CPU usage, and set `--hard-timeout` only when a bounded wall-clock deadline applies.
- If a long-running job disconnects or times out, inspect the tail of `~/.codex/sessions/<YYYY>/<MM>/<DD>/rollout-*-<thread_id>.jsonl` before restarting blindly.

## Global Redlines

Enforce these invariants in every prompt sent to Codex:

- **No Git history/remote mutations**: Codex must never run `git commit`, `git push`, `git reset --hard`, or alter Git `user.name` / `user.email`.
- **No recursive delegation**: Codex must not spawn nested external coding agents, and this skill must not be installed into `~/.codex/skills`.
- **Bounded iteration**: Cap `resume` follow-ups at **2 rounds** per task. If disagreement or failure persists after 2 rounds, stop delegating and resolve it directly yourself.
- **Log hygiene**: Keep `--raw-log` and `--show-stderr` off by default because raw streams may include sensitive repository content or environment details.
