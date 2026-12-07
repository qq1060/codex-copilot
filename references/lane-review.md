# Lane A — Read-Only Code & Plan Review (Desktop-Bound)

Use Codex as an adversarial reviewer inside a **strictly read-only Codex Desktop thread** while keeping **final architectural judgment and integration approval** with yourself. Because the thread opens in Codex Desktop (`codex://threads/<thread_id>`), the user can inspect Codex's reasoning live or ask follow-up questions directly in the app.

## 1. Invocation Patterns

Always lock Codex into read-only mode (`-s read-only`); in `--mode review`, `codex_runner.py` enforces `read-only` in the parser and rejects any `-s` / `sandbox_mode` override that would grant write access. When reviewing a Lane D worktree candidate (or Gemini's post-subtraction diff), point `--cwd` at the worktree and instruct Codex to inspect both tracked diffs and new untracked files (`git status --short` + exported `candidate.patch`).

### Custom Scoped Review (Preferred — enforces anti-overengineering contract)

Write the review prompt to a temporary file and run `--mode exec` (defaults to `--transport desktop`, hot-opening the thread silently in Codex Desktop):

```bash
python3 scripts/codex_runner.py \
  --mode exec \
  --cwd /absolute/path/to/repo \
  --title "[Review] <repo>: <concise-scope>" \
  --session-file /tmp/codex-review.session \
  --prompt-file /tmp/codex-review-prompt.txt \
  --output-last-message /tmp/codex-review-findings.txt \
  -- \
  -s read-only
```

### Quick Diff Review (Uncommitted / Branch / Commit)

In `--transport desktop` (default) or `app-server`, `--mode review` automatically constructs a read-only anti-overengineering review thread in Codex Desktop for `--uncommitted`, `--base <branch>`, or `--commit <sha>`:

```bash
python3 scripts/codex_runner.py \
  --mode review \
  --cwd /absolute/path/to/repo \
  --title "[Review] <repo>: uncommitted diff" \
  --session-file /tmp/codex-review.session \
  -- \
  --uncommitted
```

*(Pass `--transport exec` only if you explicitly need the legacy headless `codex exec review` CLI output without creating a Desktop thread.)*

## 2. AI Infra Anti-Overengineering Review & Blind-Plan Templates

### 2a. Scoped Code / Diff Review (Two-Tier P0 Blocker Contract)

Adapt this template when writing `/tmp/codex-review-prompt.txt` so Codex checks premises first and only blocks on real AI Infra failure modes instead of proposing bloat:

```text
Review <DIFF_SCOPE_OR_PLAN_PATH> in this repository strictly in read-only mode.
Do not edit files, commit, push, or start services.

First, verify task/design premises against actual repository code, CLI flags, and runtime invariants. If a premise conflicts with reality, call it out explicitly at the top.

Classify findings into two strict tiers:
- [P0 - Blocker] ONLY concrete, reproducible defects with an exact trigger scenario:
  1. Numerical, dtype, scaling, or logic/state-machine correctness bugs
  2. OOB memory access, synchronization/race, deadlock, lifecycle, or OOM/leak hazards
  3. CUDA Graph capture breaks or silent fallback to a slow/unintended backend
  4. API/CLI/config contract breaks or silent behavior regressions
  5. Shared-GPU safety violations (missing CUDA_VISIBLE_DEVICES isolation, broad pkill, shared-checkout mutation)
- [P1/P2 - Non-blocking advice] Missing non-critical edge tests, hot-path optimization opportunities, or minor cleanup (recorded only; never blocks delivery).

Explicitly DO NOT suggest:
- Speculative abstractions, interfaces, factories, or generalization for hypothetical future use cases
- Redundant defensive checks, null guards, or broad try/except fallbacks for invariants already guaranteed by callers
- Cosmetic naming/style preferences that match existing project conventions

For each finding, return:
- [Severity: P0/P1/P2] `path/to/file:line`
- Concrete trigger scenario (exact inputs/shapes/state that cause failure)
- Minimal fix (fewest lines/concepts needed)

If no actionable issues exist, state `NO_FINDINGS` and list any unverified runtime assumptions in 1-3 bullets.
```

### 2b. Blind Counter-Plan Critique (Large Architecture / Optimization Proposals)

For major architecture or optimization plans, dispatch Codex **independently before sharing your own draft**:

- Pass **ONLY** the user's original prompt + repository path / hardware constraints (**never** include the primary agent's draft, preferred approach, or conclusions, to prevent anchoring bias).
- Ask Codex to inspect actual source code and hardware constraints (memory bandwidth, Tensor Core alignment, synchronization, CUDA Graph compatibility, serving scheduler invariants) and output an independent plan + explicit reality checks.
- When merging both plans for the user, explicitly list: **(1) Agreements**, **(2) Primary-agent assumptions disproven by code/hardware facts**, **(3) Trade-offs kept open for user decision**.

## 3. Primary Agent Triage, Adjudication & Ratchet Protocol

Never blindly apply Codex's suggestions — and never rely on unverified intuition to dismiss them. Verify every finding against the actual codebase or runtime and classify each item into one of three buckets:

1. **Accept**: Verified real bug or missing guard on an untrusted boundary. Route the fix by behavioral risk (fix small low-risk issues yourself or delegate high-risk kernel/runtime fixes to **Lane D**), check sibling call sites via `git grep`, and **harden against the bug class in the same fix** (prefer a deterministic unit/parity/shape guard test > structural/interface fix > terse rule).
2. **Simplify**: The underlying bug/risk is real, but Codex's proposed fix introduces unnecessary abstraction or defensive clutter. Fix the root issue using the simplest idiom matching the repo.
3. **Reject**: False positive contradicted by source/runtime facts, or overengineering / redundant defensive coding violating YAGNI. Keep the code clean and note the one-line code evidence for rejection.

When reporting back to the user after a Codex review, include the `codex://threads/<thread_id>` link and present a concise human-readable adjudication summary (Accepted / Simplified / Rejected with brief reasons) rather than dumping Codex's raw prose.

## 4. Convergence, 2-Round Circuit Breaker & Desktop Continuation

- Run targeted tests/parity checks yourself after applying Accepted/Simplified fixes and verify real exit codes and logs.
- Cap automated `--mode resume --session-id <THREAD_ID_OR_DEEPLINK>` re-checks at **2 rounds total** (1 initial review + at most 1–2 targeted re-checks, explicitly stating which prior suggestions were intentionally rejected so Codex does not repeat them).
- **Circuit breaker**: If P0 disagreements remain unresolved after round 2, stop looping, translate the exact disagreement into a **3-sentence summary**, and escalate to the human user (or for major architecture deadlocks only, feed a 1-page compressed brief to Antigravity Opus 5.5 for a single-round tie-breaker).
- If the user steers or continues the review conversation inside Codex Desktop and hands the `thread_id` / `codex://threads/<id>` back to you, read the latest turn or resume that exact thread directly.
