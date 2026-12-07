# Lane B — Throwaway Scripts, SGLang Benchmarks & Raw Data Collection (Desktop-Bound)

Use this lane when heavy token/time execution can be offloaded to a live Codex Desktop thread and **any helper code written by Codex is disposable**. Running in `--transport desktop` lets the user watch remote SSH commands, server startup, and sweep progress live in Codex Desktop (`codex://threads/<thread_id>`) and steer or stop the run at any time.

**Hard Output Boundary**: Codex stops at **verified raw structured data + audit logs**. Never ask Codex to write user-facing reports, polish prose, or render presentation charts/tables — generate all human-facing deliverables yourself after verifying the data.

## 1. Workspace & Shared Dev-Machine Isolation Rules

Include these constraints whenever Codex runs locally or drives a shared GPU host or container over SSH:

1. **Scratch-only writes**: Write all disposable scripts, temporary configs, and intermediate outputs under an isolated scratch directory (e.g. `/tmp/codex-jobs/<task-slug>/`). Do **not** modify shared source checkouts (such as `/workspace/sglang`) in place; use sidecar YAML configs or wrapper scripts.
2. **Explicit GPU binding**: Always bind `CUDA_VISIBLE_DEVICES` to the exact GPU indices assigned by the user. Never grab "idle" GPUs that were not allocated to this task, and verify occupancy with `nvidia-smi` / `ps` before starting servers.
3. **Kill by exact PID only**: Record every spawned server/worker PID to a PID file and stop it via `kill <PID>`. **Never** run broad pattern kills such as `pkill -f "launch_server"`, `pkill -f sglang`, or `pkill -f python`.
4. **Short `tmux` session + split logs**: For long remote benchmarks, use a short `tmux` session name (e.g. `eval`, `dflash`) and redirect server HTTP/startup output to a dedicated `$OUT_DIR/server.log` instead of mixing it with benchmark metric logs.
5. **Remote file & proxy hygiene**:
   - Transfer multi-line scripts to remote machines via local `/tmp` file + `scp`, avoiding long SSH heredocs.
   - Configure outbound proxies via explicit environment variables only when needed; never hard-code stale proxy URLs.
   - If an open-source dependency errors out, check upstream GitHub issues/PRs or report the exact traceback back to the primary agent — do **not** monkey-patch installed site-packages silently.

## 2. Desktop Dispatch, Sandbox & Network Flags

- **Pure local scratch/log processing (hot-opened in Codex Desktop)**:
  ```bash
  mkdir -p /tmp/codex-jobs/<task-slug>
  python3 scripts/codex_runner.py \
    --mode exec \
    --cwd /tmp/codex-jobs/<task-slug> \
    --title "[Offload] <task-slug>" \
    --session-file /tmp/codex-jobs/<task-slug>/session.txt \
    --prompt-file /tmp/codex-jobs/<task-slug>/brief.txt \
    --output-last-message /tmp/codex-jobs/<task-slug>/last_message.txt \
    -- \
    -s workspace-write
  ```
- **Tasks requiring SSH or local HTTP benchmark calls**:
  macOS `workspace-write` blocks network by default. Add `-c sandbox_workspace_write.network_access=true` (and `--approve-for-me` or `-a on-request` if interactive approval in Codex Desktop is desired for out-of-workspace commands):
  ```bash
  python3 scripts/codex_runner.py \
    --mode exec \
    --cwd /tmp/codex-jobs/<task-slug> \
    --title "[Bench] <task-slug>" \
    --session-file /tmp/codex-jobs/<task-slug>/session.txt \
    --prompt-file /tmp/codex-jobs/<task-slug>/brief.txt \
    --output-last-message /tmp/codex-jobs/<task-slug>/last_message.txt \
    -- \
    -s workspace-write \
    -c sandbox_workspace_write.network_access=true
  ```
  Never pass `--dangerously-bypass-approvals-and-sandbox` or `-s danger-full-access` unless explicitly authorized by the user for a known out-of-workspace requirement.

## 3. Fail-Fast, Premise Verification & AI Infra Benchmark Data Contract

Codex tends to hide benchmark failures behind fallback defaults or execute blindly on stale assumptions. Enforce this contract in the task brief:

- **Verify premises before executing**: Before launching servers, kernels, or sweeps, verify actual repo paths, CLI flags (`python -m sglang.launch_server --help 2>&1 | grep ...`), and runtime preconditions. If a task premise contradicts target-host reality, stop immediately and report the contradiction instead of improvising silent workarounds.
- **Zero silent fallbacks or silent precision drops**: Never swallow exceptions, skip failed requests silently, silently fall back to a slower backend/dtype, or substitute mock/default numbers. Any failed sample or non-200 response must be counted explicitly and surfaced in exit status or error fields.
- **Strict timing & numerical parity methodology**:
  - Match existing experiment methodology (concurrency sweep layout, TP/EP sizing, warmup iterations, explicit `torch.cuda.synchronize()` / CUDA events for kernel timing) and never overwrite user-supplied baseline numbers silently.
  - For kernel, quantization, or AOT/TIRx tasks, always emit explicit numerical parity metrics (`max_abs`, `max_rel`/`rtol`, `cos_sim` against the fixed reference) alongside latency/throughput.
- **Required handoff bundle in `$OUT_DIR/`**:
   1. `metrics.json` (or `metrics.csv`): clean machine-readable metrics, sample counts (`total`, `succeeded`, `failed`), parity metrics (when applicable), and exact measurement definitions (e.g. client-side TTFT P50, output throughput tok/s, synced kernel latency us).
   2. `run_meta.json`: exact command executed, git branch/commit of the target repo, GPU model, `CUDA_VISIBLE_DEVICES`, warmup/sync settings, extracted `ServerArgs` / active Attention & MoE backend lines from `server.log`, and — whenever Lane B verifies a **Lane D** candidate patch remotely — the exact `candidate_patch_sha256` plus the actually imported Python module path / loaded `.so` binary path (to rule out stale editable installs).
   3. `sample_outputs.jsonl`: 2–3 raw generated text samples (so the primary agent can spot repetition/degeneration/garbled `!` tokens before trusting token-per-second numbers).
   4. `server.log` and `bench.log`: raw logs kept on disk for audit.

## 4. Primary Agent Verification, Translation & Deliverable Generation

When Codex finishes (or when woken up after background dispatch):

1. **Audit data integrity before synthesizing (Anti-Carelessness Check)**:
   - Confirm `failed == 0` (or inspect failures), verify `run_meta.json` `ServerArgs`/active backend and warmup/sync methodology against the requested setup, verify numerical parity thresholds, and read `sample_outputs.jsonl` to rule out degenerate outputs. Never claim a speedup without verifying the real log evidence.
2. **Author human deliverables yourself (Human-Readable Translation)**:
   - Translate Codex's structured ledger into concise conclusions, clear bottleneck attribution, comparison tables, and clean plots (no raw SHA dumps, `/tmp` paths, internal arm codes, or defensive disclaimers), and include the `codex://threads/<thread_id>` link for session provenance.
   - If a benchmark or environment bug was caught during the run, ratchet it into an executable check/assertion script (or persistent project memory with `last_verified`) so the same methodology trap cannot recur.
3. **Mirror remote deliverables to Mac**:
   - Whenever remote runs produce final reports, charts, scripts, or summary JSONs meant for the user, sync a local copy to `~/Desktop/<experiment-dir-name>/` (excluding large weights/caches; use `tar -czf - ... | base64 -w 0` over constrained remote PTYs) and link the local `file://` paths in your response.
