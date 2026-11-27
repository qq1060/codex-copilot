# Lane B — Throwaway Scripts, Serving Benchmarks & Raw Data Collection

Use this lane when heavy token/time execution can be offloaded to Codex and **any helper code written by Codex is disposable**.

**Hard Output Boundary**: Codex stops at **verified raw structured data + audit logs**. Never ask Codex to write user-facing reports, polish prose, or render presentation charts/tables — generate all human-facing deliverables yourself after verifying the data.

## 1. Workspace & Shared GPU Host Isolation Rules

Include these constraints whenever Codex runs locally or drives a shared GPU development machine or container over SSH:

1. **Scratch-only writes**: Write all disposable scripts, temporary configs, and intermediate outputs under an isolated scratch directory (e.g. `/tmp/codex-jobs/<task-slug>/`). Do **not** modify shared source checkouts (such as `/workspace/sglang`) in place; use sidecar YAML configs or wrapper scripts.
2. **Explicit GPU binding**: Always bind `CUDA_VISIBLE_DEVICES` to the exact GPU indices assigned by the user. Never grab "idle" GPUs that were not allocated to this task, and verify occupancy with `nvidia-smi` / `ps` before starting servers.
3. **Kill by exact PID only**: Record every spawned server/worker PID to a PID file and stop it via `kill <PID>`. **Never** run broad pattern kills such as `pkill -f "launch_server"`, `pkill -f sglang`, or `pkill -f python`.
4. **Short `tmux` session + split logs**: For long remote benchmarks, use a short `tmux` session name (e.g. `eval`, `bench`) and redirect server HTTP/startup output to a dedicated `$OUT_DIR/server.log` instead of mixing it with benchmark metric logs.
5. **Remote file & dependency hygiene**:
   - Transfer multi-line scripts to remote machines via local `/tmp` file + `scp`, avoiding long SSH heredocs.
   - Probe outbound proxy settings on the exact target host before running network downloads; never hard-code stale proxy URLs.
   - If an open-source dependency errors out, check upstream GitHub issues/PRs or report the exact traceback back to the primary agent — do **not** monkey-patch installed site-packages silently.

## 2. Sandbox & Network Flags

- **Pure local scratch/log processing**:
  ```bash
  mkdir -p /tmp/codex-jobs/<task-slug>
  python3 scripts/codex_runner.py \
    --mode exec \
    --cwd /tmp/codex-jobs/<task-slug> \
    --prompt-file /tmp/codex-jobs/<task-slug>/brief.txt \
    -- \
    -s workspace-write \
    --skip-git-repo-check \
    -c model_reasoning_effort='"medium"'
  ```
- **Tasks requiring SSH or local HTTP benchmark calls**:
  macOS `workspace-write` blocks network by default. Add `-c sandbox_workspace_write.network_access=true` (and `--approve-for-me` if command approvals are required inside the workspace sandbox). Never pass `--dangerously-bypass-approvals-and-sandbox` unless running inside an already isolated container and explicitly authorized by the user.

## 3. Fail-Fast & Serving Benchmark Data Contract

Codex tends to hide benchmark failures behind fallback defaults. Enforce this contract in the task brief:

- **Zero silent fallbacks**: Never swallow exceptions, skip failed requests silently, or substitute mock/default numbers. Any failed sample or non-200 response must be counted explicitly and surfaced in exit status or error fields.
- **Verify CLI flags on the target host**: Before launching SGLang/vLLM, verify flag names in the target environment (`python -m sglang.launch_server --help 2>&1 | grep ...`) instead of guessing across versions.
- **Match existing experiment methodology**: Align concurrency sweep structure (e.g. single-GPU independent servers per concurrency vs multi-replica aggregate) and TP sizing with existing configs in the same study; never overwrite user-supplied baseline numbers silently.
- **Required handoff bundle in `$OUT_DIR/`**:
  1. `metrics.json` (or `metrics.csv`): clean machine-readable metrics, sample counts (`total`, `succeeded`, `failed`), and exact measurement definitions (e.g. client-side TTFT P50, output throughput tok/s).
  2. `run_meta.json`: exact command executed, git branch/commit of the target repo, GPU model, `CUDA_VISIBLE_DEVICES`, and extracted `ServerArgs` / active backend lines from `server.log`.
  3. `sample_outputs.jsonl`: 2–3 raw generated text samples (so the primary agent can spot repetition/degeneration/garbled tokens before trusting throughput numbers).
  4. `server.log` and `bench.log`: raw logs kept on disk for audit.

## 4. Primary Agent Verification & Deliverable Generation

When Codex finishes:

1. **Audit data integrity (10–20s check)**:
   - Confirm `failed == 0` (or inspect failures), check `run_meta.json` `ServerArgs`/backend against the requested setup, and read `sample_outputs.jsonl` to rule out degenerate outputs.
2. **Author human deliverables yourself**:
   - Write the concise conclusion, comparison tables, and clean plots directly yourself (no raw SHA dumps, `/tmp` paths, internal arm codes, or defensive disclaimers).
3. **Sync readable deliverables locally**:
   - When runs execute on remote servers or containers, copy lightweight final reports, charts, scripts, and summary JSONs to a local folder for direct inspection (excluding large weights or caches).
