# Lane D — Isolated Worktree Code Implementation & Subtractive Review (Desktop-Bound)

Use this lane to delegate **high-behavioral-risk AI Infra implementation** (GPU kernels, runtime bindings, dtype/scale semantics, stream synchronization, scheduler state machines, AOT lowerings, backend routing, or cross-file refactors) to Codex (`gpt-6.2-astra` + `max` + `Fast`) inside a **detached git worktree** bound to Codex Desktop (`codex://threads/<thread_id>`).

Codex owns meticulous edge-case coverage inside the isolated worktree; the primary agent (Gemini 4 Neon) owns **oracle freezing, subtractive de-bloat review, final verification, and repository integration**.

---

## 1. Behavioral-Risk Delegation Boundary

Route by **behavioral risk**, not line count (a 1-line stride or sync fix belongs in Lane D):

- **Primary agent writes directly**: requirements/RFCs, frozen reference oracles and tolerances, docs/PR prose/papers, and small local edits whose full blast radius is immediately verifiable.
- **Delegate to Lane D (Codex)**:
  - CUDA / Triton / CUTLASS / TIRx kernels and C++/Python bindings
  - Numerical dtype, quantization scale, padding, `M = 0` empty-batch, or stride/contiguity logic
  - Async CUDA stream ownership, synchronization, CUDA Graph capture paths, concurrency/locks
  - Serving scheduler / KV-cache / MoE routing state machines and cross-file refactors prone to missed sibling call sites

---

## 2. Worktree Provisioning, Base Selection & Isolation

Lane D provisions a detached worktree (`git worktree add --detach`) in a **persistent private directory outside both the source repository and `/tmp`** (default `~/.local/state/codex-copilot/worktrees/<repo-key>/<slug>/wt`), with job metadata stored outside the tree (`.../meta/job.json`, `candidate.patch`, `verify.log`, `dispatch.lock`):

1. **Clean-base default**: Without `--base-ref`, `codex_runner.py` refuses to start (exit `2`) if the source checkout has staged, unstaged, or non-ignored untracked changes so local edits are never silently dropped.
2. **Explicit base override**: Pass `--base-ref HEAD` (or a specific commit/tag) to opt into branching from that committed revision when dirty local edits should be excluded.
3. **Subdirectory preservation**: If `--cwd` points to a subdirectory inside a repo (e.g. `packages/kernels`), Lane D resolves the repo root, checks out the full repo, and runs Codex inside the matching relative subdirectory of the worktree.
4. **Host-managed Git only**: The trusted host (`codex_runner.py`) creates the worktree and exports patches. Codex receives `workspace-write` scoped strictly to the worktree — **never** add the source checkout or common `.git` directory to writable roots, and Codex must never run `git commit` or `git push`.
5. **Single writer & strict turn attribution**: One exclusive `dispatch.lock` + `job.json` binds one physical worktree to one immutable thread UUID. `--last` and title lookup are forbidden. Desktop turn completion is matched strictly to the queued prompt's `root_turn_id`; concurrent unrelated UI turns are ignored and ambiguous completions fail closed (exit `1`) while preserving the worktree.

---

## 3. CLI Modes & Exit-Code Contract

```bash
# 1. Start a fresh Lane D worktree task (Desktop-bound, fail-closed if Desktop not running)
python3 scripts/codex_runner.py \
  --mode exec \
  --require-desktop \
  --cwd /absolute/path/to/repo \
  --worktree fused-rmsnorm-fix \
  --title "[Impl] fused_rmsnorm stride fix" \
  --prompt-file /tmp/codex-jobs/fused-rmsnorm-fix/brief.txt \
  --output-last-message /tmp/codex-jobs/fused-rmsnorm-fix/last_message.txt \
  --verify-cmd "pytest -q tests/test_rmsnorm.py"

# 2. Resume the bound worktree thread (only allowed after a known terminal phase)
python3 scripts/codex_runner.py \
  --mode resume \
  --require-desktop \
  --cwd /absolute/path/to/repo \
  --worktree fused-rmsnorm-fix \
  --prompt-file /tmp/codex-jobs/fused-rmsnorm-fix/repair.txt \
  --verify-cmd "pytest -q tests/test_rmsnorm.py"

# 3. Re-attach without requeuing after timeout (124), local interrupt (130), or signal (143)
python3 scripts/codex_runner.py \
  --mode attach \
  --cwd /absolute/path/to/repo \
  --worktree fused-rmsnorm-fix

# 4. Re-verify externally after Gemini's subtractive review edits (no model turn)
python3 scripts/codex_runner.py \
  --mode verify \
  --cwd /absolute/path/to/repo \
  --worktree fused-rmsnorm-fix
```

### Exit Codes (Retain Worktree on Every Non-Zero Exit)

| Exit Code | Meaning | Next Action |
| :--- | :--- | :--- |
| `0` | Turn completed, complete patch exported, and external `--verify-cmd` passed | Inspect patch, run subtractive review, re-verify, then apply |
| `3` | Turn completed and complete patch exported, but no `--verify-cmd` configured | Run `--mode verify --verify-cmd ...` or remote GPU verification before applying |
| `4` | Authoritative external `--verify-cmd` failed (raw child status logged in `meta/verify.log`) | Inspect `verify.log`; repair via `--mode resume` (within 2-round cap) |
| `2` | Invalid arguments, dirty source without `--base-ref`, slug/UUID mismatch, active-phase conflict, or sandbox/model policy violation | Fix invocation or run `--mode attach` first |
| `1` | Transport error, `--require-desktop` unclaimed, or ambiguous turn attribution | Inspect Desktop thread (`codex://threads/<id>`) or `--mode attach`; never auto-apply |
| `124` | Watch or verify hard timeout (`job.json` records `phase` and `disposition`) | Never auto-redispatch; inspect in Desktop or run `--mode attach` |
| `130` | Desktop UI Stop (`desktop_ui_stop`) or local SIGINT (`local_sigint`) | Inspect disposition in `job.json`; use `--mode attach` if detached locally |
| `143` | SIGTERM received (watcher detached) | Use `--mode attach` to resume observation without requeuing |

---

## 4. Authoritative External Verification & AI Infra Reality Checks

Codex may run cheap local diagnostics inside its turn, but authoritative verification is executed **externally by `codex_runner.py` (`shell=False`) once per candidate** after matched turn completion (or via `--mode verify`):

- **Anti-stale-import check**: Editable Python installs can import modules or `.so` extensions from the **source checkout** instead of the worktree, masking broken kernel patches. Ensure your `--verify-cmd` validates the imported module path / loaded `.so` path (and submodule OIDs if relevant).
- **No Mac-only fake GPU sign-off**: A CPU-only or skipped-CUDA test run on macOS never satisfies GPU acceptance. For CUDA/Triton/SGLang changes, dispatch the exported `candidate.patch` (recording its `sha256` digest) to the assigned remote GPU via Lane B or a GPU verifier and record GPU model, active backend/`ServerArgs`, warmup/sync timing, executed case count, and numerical parity (`max_abs`/`rtol`/`cos_sim`).

---

## 5. Subtractive De-Bloat Review Protocol (Hardening Against Accidental Guard Deletion)

1. **Freeze the oracle before dispatching**: In the Lane D brief, specify the fixed numerical reference, tolerances, supported shapes/dtypes, expected errors or documented fallbacks, and required backend. Require Codex to add a 1-line comment on every non-obvious boundary check or sync primitive stating the exact hazard it prevents.
2. **Preserve Codex's raw candidate first**: Keep `meta/candidate.patch` and the initial verification result untouched before editing.
3. **Edit inside the idle worktree**: After the writer is idle, the primary agent performs subtractive cleanup directly in the handed-off worktree so the removed lines form a tiny, independently reviewable subtraction diff.
4. **Mandatory 4-part proof before deleting ANY guard** (if any part is incomplete, **keep the guard**):
   - **Invariant**: What exact property is assumed to hold?
   - **Enforcer**: Which concrete code enforces that invariant?
   - **All entry points**: Have all reachable callers been checked via `git grep` — including direct op calls and `torch.compile`/AOT export paths, not just a Python wrapper?
   - **Adversarial case**: What concrete adversarial input (e.g., strided view, `M = 0` empty batch with expected output shape, invalid dtype/scale pair, delayed producer on a non-default CUDA stream without device-wide sync hiding the race) tests the boundary, and what is the expected outcome?
   - *(Apply the same proof to documented fallbacks for unsupported inputs; delete freely only true bloat: swallowed `try/except`, undocumented silent slow-path fallbacks, dead speculative abstractions, and redundant `isinstance`/`None` checks on strongly enforced invariants.)*
5. **Post-subtraction verification**:
   - Re-run `--mode verify` on the edited worktree so `candidate.patch` and `verified_patch_sha256` reflect the subtracted candidate.
   - For semantic guard deletions, run one fresh read-only **Lane A** blind review on the final worktree diff.

---

## 6. Complete Patch Handoff & Safe Cleanup

Plain `git diff --stat` drops untracked new files (such as a brand-new `.cu` kernel). `codex_runner.py` exports `meta/candidate.patch` through a temporary `GIT_INDEX_FILE` seeded from `base_oid` so all staged, unstaged, deleted, mode-changed, and non-ignored untracked files are captured intact:

- **Apply manually from repo root** on a clean destination at `base_oid`:
  ```bash
  git -C /path/to/repo apply --check /path/to/meta/candidate.patch && \
  git -C /path/to/repo apply /path/to/meta/candidate.patch
  ```
- **Cleanup safely**: Remove the worktree with non-forced `git -C /path/to/repo worktree remove <wt>` only after confirming the job is idle, the patch has been applied or archived, and no unpublished commits or valuable ignored artifacts remain. Never run forced removal (`--force`) or repository-wide `git worktree prune` automatically.
