#!/usr/bin/env python3
"""Supervise Codex tasks bound to Codex Desktop UI (default) or headless app-server/exec.

Default `desktop` transport workflow on macOS:
1. New thread: seed a persistent Desktop-compatible thread via short-lived
   `codex app-server --stdio` pinned to `gpt-6.2-astra` + `max` + `priority` (`Fast`),
   set a human-readable sidebar title, and immediately close `app-server` to release
   `~/.codex/thread-writer-locks/<thread_id>.lock`.
2. Hot-open `codex://threads/<thread_id>` in Codex Desktop (`open -g` by default, or
   `--foreground` to focus the window) and wait via `kqueue` for Codex Desktop to claim
   the writer lock (falling back to `app-server` if Codex Desktop is not running).
3. Existing thread (`--session-id` / `--thread`, accepts bare UUID or `codex://threads/<id>`):
   verify via `~/.codex/state_*.sqlite` that the thread complies with the zero-downgrade
   `gpt-6.2-astra` + `max` policy (upgrading unlocked threads first, or aborting if locked
   on a non-compliant model), hot-opening in Desktop if not yet open.
4. Enqueue the clean prompt via `codex queue --thread <id> --message ... --resume` (zero
   callback-prompt pollution) and stream progress + final output directly from the thread's
   `rollout-*.jsonl` via macOS `kqueue` (`KQ_FILTER_VNODE`), supporting live user steering,
   async questions, and Stop/abort actions inside the Codex Desktop app.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import datetime
import fcntl
import glob
import hashlib
import json
import os
import queue
import re
import select
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import IO, Any, Callable


PINNED_MODEL = "gpt-6.2-astra"
PINNED_EFFORT = "max"
PINNED_SERVICE_TIER = "priority"

CONTROLLED_FLAGS = {"--json", "-o", "--output-last-message"}
MACOS_DESKTOP_CODEX_CANDIDATES = (
    Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
    Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"),
)
DEFAULT_PINNED_CONFIG = (
    ("model", f'"{PINNED_MODEL}"'),
    ("model_reasoning_effort", f'"{PINNED_EFFORT}"'),
    ("service_tier", f'"{PINNED_SERVICE_TIER}"'),
)
CLIENT_VERSION = "2.1.0"
WORKTREE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
TERMINAL_JOB_PHASES = frozenset(
    {"completed", "verified", "verify_failed", "aborted", "failed"}
)
ACTIVE_OR_UNCERTAIN_JOB_PHASES = frozenset(
    {"provisioned", "queued", "running", "timed_out", "detached", "ambiguous", "policy_violation"}
)
EXIT_DELIVERED_UNVERIFIED = 3
EXIT_VERIFY_FAILED = 4


class PolicyViolationError(RuntimeError):
    """Raised when effective model, reasoning effort, service tier, or sandbox policy violates rules."""


@dataclass
class ParsedCodexOptions:
    sandbox: str = "read-only"
    sandbox_explicit: bool = False
    approval_policy: str = "never"
    approvals_reviewer: str | None = None
    network_access: bool = False
    config_cli_pairs: list[str] = field(default_factory=list)
    config_dict: dict[str, Any] = field(default_factory=dict)
    feature_flags: list[tuple[str, str]] = field(default_factory=list)
    review_uncommitted: bool = False
    review_base: str | None = None
    review_commit: str | None = None
    use_last_session: bool = False


@dataclass
class ThreadRecord:
    thread_id: str
    rollout_path: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    source: str | None = None
    name: str | None = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run Codex tasks bound to Codex Desktop UI (`--transport desktop`, default) "
            "or via `app-server` / headless `exec`, strictly pinned to "
            "gpt-6.2-astra + max + priority (Fast)."
        )
    )
    parser.add_argument(
        "--mode",
        choices=("exec", "review", "resume", "attach", "verify"),
        default="exec",
        help="Execution submode (default: exec; attach/verify require --worktree).",
    )
    parser.add_argument(
        "--transport",
        choices=("desktop", "app-server", "exec"),
        default="desktop",
        help=(
            "Execution transport (default: desktop). 'desktop' hot-opens/reuses the "
            "session in Codex Desktop via codex:// + codex queue and streams rollout "
            "events via kqueue (auto-falls back to app-server unless --require-desktop)."
        ),
    )
    parser.add_argument(
        "--require-desktop",
        action="store_true",
        help=(
            "Fail closed (exit 1) if Codex Desktop does not claim the thread lock "
            "instead of falling back to headless app-server."
        ),
    )
    parser.add_argument(
        "--worktree",
        dest="worktree_slug",
        help=(
            "Lane D isolated git worktree slug (lowercase [a-z0-9][a-z0-9._-]{0,63}). "
            "Creates/reuses a detached worktree outside the source checkout and /tmp."
        ),
    )
    parser.add_argument(
        "--base-ref",
        help=(
            "Explicit git commit/ref to base a new --worktree on. Without --base-ref, "
            "the source checkout must be clean and HEAD is used."
        ),
    )
    parser.add_argument(
        "--worktree-root",
        type=Path,
        help=(
            "Override persistent private root directory for Lane D worktrees "
            "(default: $CODEX_COPILOT_WORKTREE_ROOT or ~/.local/state/codex-copilot/worktrees)."
        ),
    )
    parser.add_argument(
        "--verify-cmd",
        action="append",
        default=[],
        help=(
            "Authoritative external verification command executed (shell=False) after "
            "Lane D turn completion or in --mode verify. May be repeated."
        ),
    )
    parser.add_argument(
        "--verify-timeout",
        type=float,
        default=600.0,
        help="Timeout in seconds for each external --verify-cmd execution (default: 600).",
    )
    parser.add_argument(
        "--session-id",
        "--thread",
        dest="session_id",
        help=(
            "Existing Codex thread UUID, thread name, or `codex://threads/<uuid>` link "
            "(required for --mode resume unless --last is passed)."
        ),
    )
    parser.add_argument(
        "--title",
        help="Display title in Codex Desktop sidebar when creating a new thread.",
    )
    parser.add_argument(
        "--foreground",
        action="store_true",
        help="Bring Codex Desktop window to the foreground when hot-opening a thread.",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Skip launching `open codex://threads/<id>` in desktop mode.",
    )
    parser.add_argument(
        "--desktop-lock-timeout",
        type=float,
        default=4.0,
        help="Seconds to wait for Codex Desktop to claim the thread lock before fallback (default: 4.0).",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=Path.cwd(),
        help="Working directory for the Codex session (default: current directory).",
    )
    prompt_group = parser.add_mutually_exclusive_group(required=False)
    prompt_group.add_argument("--prompt", help="Prompt text.")
    prompt_group.add_argument(
        "--prompt-file",
        type=Path,
        help="UTF-8 file containing prompt text.",
    )
    parser.add_argument(
        "--codex",
        default="codex",
        help="Codex executable name or path (default: auto-prefer ChatGPT.app bundle).",
    )
    parser.add_argument(
        "--output-last-message",
        type=Path,
        help="Optional path where the final assistant message is written.",
    )
    parser.add_argument(
        "--session-file",
        type=Path,
        help="Optional file to record the active thread_id.",
    )
    parser.add_argument(
        "--idle-seconds",
        type=float,
        default=30.0,
        help="Seconds without new events before printing a heartbeat; 0 disables.",
    )
    parser.add_argument(
        "--hard-timeout",
        type=float,
        default=0.0,
        help="Hard wall-clock timeout in seconds; 0 disables.",
    )
    parser.add_argument(
        "--raw-log",
        type=Path,
        help="Optional file storing raw JSONL events (off by default for log hygiene).",
    )
    parser.add_argument(
        "--show-stderr",
        action="store_true",
        help="Relay child stderr lines live.",
    )
    parser.add_argument(
        "codex_args",
        nargs=argparse.REMAINDER,
        help="Additional native Codex arguments placed after '--'.",
    )
    args = parser.parse_args()
    if args.codex_args[:1] == ["--"]:
        args.codex_args = args.codex_args[1:]
    return args


def normalize_session_id(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    m = re.match(r"^codex://threads?/([^/?#]+)", cleaned, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return cleaned


def _parse_toml_scalar(raw: str) -> Any:
    s = raw.strip()
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    if s.startswith("[") or s.startswith("{"):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return s
    return s


def _set_dotted_dict(target: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = [p.strip() for p in dotted_key.split(".") if p.strip()]
    if not parts:
        return
    cur = target
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def build_default_review_prompt(opts: ParsedCodexOptions) -> str:
    if opts.review_commit:
        scope = f"commit `{opts.review_commit}` (`git show {opts.review_commit}`)"
    elif opts.review_base:
        scope = f"changes against base branch `{opts.review_base}` (`git diff {opts.review_base}...HEAD`)"
    else:
        scope = "uncommitted working-tree and staged changes (`git status --short` and `git diff HEAD`)"

    return (
        f"Review {scope} in this repository strictly in read-only mode.\n"
        "Do not edit files, commit, push, or start services.\n\n"
        "First, check whether any task/code premises conflict with actual repo code, "
        "CLI flags, or runtime invariants and flag contradictions explicitly.\n\n"
        "Classify findings into two strict tiers:\n"
        "- [P0 - Blocker] ONLY concrete, reproducible defects with an exact trigger scenario:\n"
        "  1. Numerical, dtype, scaling, or logic/state-machine correctness bugs\n"
        "  2. OOB memory access, concurrency/sync race, deadlock, lifecycle, or OOM/leak hazards\n"
        "  3. CUDA Graph capture breaks or silent fallback to a slow/unintended backend\n"
        "  4. API/CLI/config contract breaks or silent behavior regressions\n"
        "  5. Shared-GPU safety violations (missing CUDA_VISIBLE_DEVICES, broad pkill, shared-checkout mutation)\n"
        "- [P1/P2 - Non-blocking advice] Missing non-critical edge tests, hot-path perf tips, or minor cleanup.\n\n"
        "Explicitly DO NOT suggest speculative abstractions, factories, cosmetic style nitpicks, or redundant "
        "defensive checks for invariants already guaranteed by callers.\n"
        "For each finding include `[Severity: P0/P1/P2] path:line`, exact trigger scenario, and minimal fix.\n"
        "If no actionable issues exist, state `NO_FINDINGS` and list 1-3 unverified runtime assumptions."
    )


def validate_and_parse(args: argparse.Namespace) -> tuple[str | None, ParsedCodexOptions]:
    opts = ParsedCodexOptions()
    if args.mode == "review":
        opts.sandbox = "read-only"

    tokens = args.codex_args
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        flag = token.split("=", 1)[0]
        if flag in CONTROLLED_FLAGS:
            raise ValueError(
                f"{flag} is managed by codex_runner.py; use wrapper flags instead"
            )

        if token in ("-m", "--model"):
            if idx + 1 >= len(tokens):
                raise ValueError(f"{token} requires a value")
            chosen = str(_parse_toml_scalar(tokens[idx + 1]))
            if chosen != PINNED_MODEL:
                raise ValueError(
                    f"Model '{chosen}' is forbidden by user policy; must use '{PINNED_MODEL}' (max + fast)."
                )
            idx += 2
            continue

        if token.startswith("--model="):
            chosen = str(_parse_toml_scalar(token.split("=", 1)[1]))
            if chosen != PINNED_MODEL:
                raise ValueError(
                    f"Model '{chosen}' is forbidden by user policy; must use '{PINNED_MODEL}' (max + fast)."
                )
            idx += 1
            continue

        if token in ("-s", "--sandbox"):
            if idx + 1 >= len(tokens):
                raise ValueError(f"{token} requires a value")
            opts.sandbox = str(_parse_toml_scalar(tokens[idx + 1]))
            opts.sandbox_explicit = True
            idx += 2
            continue

        if token.startswith("--sandbox="):
            opts.sandbox = str(_parse_toml_scalar(token.split("=", 1)[1]))
            opts.sandbox_explicit = True
            idx += 1
            continue

        if token in ("-a", "--ask-for-approval"):
            if idx + 1 >= len(tokens):
                raise ValueError(f"{token} requires a value")
            opts.approval_policy = str(_parse_toml_scalar(tokens[idx + 1]))
            idx += 2
            continue

        if token.startswith("--ask-for-approval="):
            opts.approval_policy = str(_parse_toml_scalar(token.split("=", 1)[1]))
            idx += 1
            continue

        if token == "--approve-for-me":
            opts.approval_policy = "on-request"
            opts.approvals_reviewer = "auto_review"
            idx += 1
            continue

        if token in ("--enable", "--disable"):
            if idx + 1 >= len(tokens):
                raise ValueError(f"{token} requires a feature name")
            feat = tokens[idx + 1].strip()
            opts.feature_flags.append((token, feat))
            _set_dotted_dict(opts.config_dict, f"features.{feat}", token == "--enable")
            idx += 2
            continue

        if token in ("-c", "--config") or token.startswith("--config="):
            if token.startswith("--config="):
                kv = token.split("=", 1)[1]
                step = 1
            else:
                if idx + 1 >= len(tokens):
                    raise ValueError(f"{token} requires key=value")
                kv = tokens[idx + 1]
                step = 2

            if "=" in kv:
                k, v_raw = kv.split("=", 1)
                k = k.strip()
                val = _parse_toml_scalar(v_raw)
                if k == "model" and str(val) != PINNED_MODEL:
                    raise ValueError(
                        f"Model '{val}' is forbidden by user policy; must use '{PINNED_MODEL}'."
                    )
                if k == "model_reasoning_effort" and str(val) != PINNED_EFFORT:
                    raise ValueError(
                        f"model_reasoning_effort='{val}' is forbidden by user policy; must use '{PINNED_EFFORT}'."
                    )
                if k == "service_tier" and str(val) != PINNED_SERVICE_TIER:
                    raise ValueError(
                        f"service_tier='{val}' is forbidden by user policy; must use '{PINNED_SERVICE_TIER}'."
                    )
                if k == "sandbox_mode":
                    opts.sandbox = str(val)
                    opts.sandbox_explicit = True
                if k == "sandbox_workspace_write.network_access" and bool(val):
                    opts.network_access = True
                if k not in ("model", "model_reasoning_effort", "service_tier"):
                    opts.config_cli_pairs.append(kv)
                    _set_dotted_dict(opts.config_dict, k, val)
            idx += step
            continue

        if token == "--uncommitted":
            opts.review_uncommitted = True
            idx += 1
            continue

        if token == "--base":
            if idx + 1 >= len(tokens) or tokens[idx + 1].startswith("-"):
                raise ValueError("--base requires a branch or ref value")
            opts.review_base = tokens[idx + 1]
            idx += 2
            continue

        if token.startswith("--base="):
            val = token.split("=", 1)[1].strip()
            if not val:
                raise ValueError("--base= requires a non-empty branch or ref value")
            opts.review_base = val
            idx += 1
            continue

        if token == "--commit":
            if idx + 1 >= len(tokens) or tokens[idx + 1].startswith("-"):
                raise ValueError("--commit requires a commit SHA/ref value")
            opts.review_commit = tokens[idx + 1]
            idx += 2
            continue

        if token.startswith("--commit="):
            val = token.split("=", 1)[1].strip()
            if not val:
                raise ValueError("--commit= requires a non-empty commit SHA/ref value")
            opts.review_commit = val
            idx += 1
            continue

        if token == "--dangerously-bypass-approvals-and-sandbox":
            if args.mode == "review" or args.worktree_slug is not None:
                raise ValueError(
                    "--dangerously-bypass-approvals-and-sandbox is forbidden in --mode review and --worktree Lane D."
                )
            opts.sandbox = "danger-full-access"
            opts.sandbox_explicit = True
            idx += 1
            continue

        if token == "--last":
            opts.use_last_session = True
            idx += 1
            continue

        idx += 1

    if args.require_desktop and args.transport != "desktop":
        raise ValueError(
            f"--require-desktop conflicts with --transport {args.transport} (must use --transport desktop)."
        )

    if args.mode == "review":
        if opts.sandbox != "read-only":
            raise ValueError(
                f"--mode review must remain strictly read-only (got sandbox='{opts.sandbox}')."
            )
        review_scopes = sum(
            1 for flag in (opts.review_uncommitted, bool(opts.review_base), bool(opts.review_commit)) if flag
        )
        if review_scopes > 1:
            raise ValueError(
                "--mode review accepts at most one scope selector among --uncommitted, --base, and --commit."
            )

    if args.verify_cmd:
        parsed_cmds: list[str] = []
        for raw_cmd in args.verify_cmd:
            try:
                argv = shlex.split(raw_cmd)
            except ValueError as exc:
                raise ValueError(f"Invalid --verify-cmd syntax ({raw_cmd!r}): {exc}") from exc
            if not argv:
                raise ValueError(f"Empty/blank --verify-cmd is not allowed: {raw_cmd!r}")
            parsed_cmds.append(raw_cmd)
        args.verify_cmd = parsed_cmds

    if args.worktree_slug is not None:
        if not WORKTREE_SLUG_RE.match(args.worktree_slug):
            raise ValueError(
                f"Invalid --worktree slug '{args.worktree_slug}': must match {WORKTREE_SLUG_RE.pattern}"
            )
        if args.mode == "review":
            raise ValueError("--worktree cannot be combined with --mode review; run Lane A review directly on the worktree path via --cwd.")
        if args.mode == "exec" and args.session_id:
            raise ValueError(
                "--mode exec --worktree creates a fresh worktree-bound thread and forbids --session-id."
            )
        if args.transport == "exec":
            raise ValueError("--worktree requires --transport desktop or app-server (legacy --transport exec is unsupported).")
        if opts.use_last_session:
            raise ValueError("--worktree forbids --last; Lane D binds strictly to its recorded worktree thread UUID.")
        if args.mode in ("exec", "resume"):
            if not opts.sandbox_explicit:
                opts.sandbox = "workspace-write"
                opts.sandbox_explicit = True
            elif opts.sandbox != "workspace-write":
                raise ValueError(
                    f"--worktree Lane D requires workspace-write sandbox (got '{opts.sandbox}')."
                )
    else:
        if args.mode in ("attach", "verify"):
            raise ValueError(f"--mode {args.mode} requires --worktree <slug>.")
        if args.base_ref:
            raise ValueError("--base-ref requires --worktree <slug>.")
        if args.verify_cmd:
            raise ValueError("--verify-cmd requires --worktree <slug>.")

    prompt: str | None = None
    if args.prompt is not None:
        prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    elif args.prompt_file is not None:
        prompt = args.prompt_file.expanduser().read_text(encoding="utf-8")

    if args.mode in ("attach", "verify") and prompt is not None:
        raise ValueError(f"--mode {args.mode} does not accept --prompt or --prompt-file.")

    if args.mode == "review" and not prompt and args.transport != "exec":
        prompt = build_default_review_prompt(opts)

    if args.mode in ("exec", "resume") and not prompt:
        raise ValueError(f"--mode {args.mode} requires --prompt or --prompt-file")

    if args.mode == "resume" and not args.worktree_slug and not args.session_id and not opts.use_last_session:
        raise ValueError("--mode resume requires --session-id (or --last after '--')")

    return prompt, opts


def progress(message: str) -> None:
    print(f"[codex] {message}", file=sys.stderr, flush=True)


def compact(text: str, limit: int = 160) -> str:
    single = " ".join(text.split())
    if len(single) <= limit:
        return single
    return single[: limit - 3] + "..."


def codex_home_dir() -> Path:
    env = os.environ.get("CODEX_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".codex").resolve()


def codex_locks_dir() -> Path:
    return codex_home_dir() / "thread-writer-locks"


def is_thread_locked(thread_id: str) -> bool:
    return (codex_locks_dir() / f"{thread_id}.lock").exists()


def is_thread_locked_by_desktop(thread_id: str) -> bool:
    """Confirm the thread lock exists AND is actively held by Codex/ChatGPT Desktop (not standalone CLI/app-server)."""
    lock_path = codex_locks_dir() / f"{thread_id}.lock"
    if not lock_path.exists():
        return False
    if sys.platform != "darwin":
        return False
    lsof_bin = shutil.which("lsof")
    if not lsof_bin:
        return False
    try:
        res = subprocess.run(
            [lsof_bin, "-t", str(lock_path)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        pids = [line.strip() for line in res.stdout.splitlines() if line.strip().isdigit()]
        if not pids:
            return False
        ps_res = subprocess.run(
            ["ps", "-ww", "-o", "ppid=,args=", "-p", ",".join(pids)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        desktop_prefixes = ("/Applications/ChatGPT.app/", "/Applications/Codex.app/")
        for raw_line in ps_res.stdout.splitlines():
            parts = raw_line.strip().split(None, 1)
            if len(parts) != 2:
                continue
            ppid, args_str = parts
            if not any(pfx in args_str for pfx in desktop_prefixes):
                continue
            if "app-server --stdio" in args_str:
                continue
            if "/Contents/MacOS/codex" in args_str:
                if not ppid.isdigit():
                    continue
                parent_res = subprocess.run(
                    ["ps", "-ww", "-o", "args=", "-p", ppid],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                parent_args = parent_res.stdout.strip()
                if any(pfx in parent_args for pfx in desktop_prefixes):
                    return True
                continue
            return True
        return False
    except (OSError, subprocess.TimeoutExpired):
        return False


def _state_db_candidates() -> list[Path]:
    home = codex_home_dir()
    found = [Path(p) for p in glob.glob(str(home / "state_*.sqlite"))]

    def _ver(p: Path) -> int:
        m = re.search(r"state_(\d+)\.sqlite$", p.name)
        return int(m.group(1)) if m else 0

    return sorted(found, key=_ver, reverse=True)


def lookup_thread_record(
    session_key: str | None = None,
    *,
    latest_for_cwd: Path | None = None,
    id_only: bool = False,
) -> ThreadRecord | None:
    for db_path in _state_db_candidates():
        if not db_path.is_file():
            continue
        try:
            uri = f"file:{db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            try:
                cur = conn.cursor()
                if session_key:
                    if id_only:
                        row = cur.execute(
                            "SELECT id, rollout_path, model, reasoning_effort, source, name "
                            "FROM threads WHERE id = ? "
                            "ORDER BY updated_at DESC LIMIT 1",
                            (session_key,),
                        ).fetchone()
                    else:
                        row = cur.execute(
                            "SELECT id, rollout_path, model, reasoning_effort, source, name "
                            "FROM threads WHERE id = ? OR name = ? "
                            "ORDER BY updated_at DESC LIMIT 1",
                            (session_key, session_key),
                        ).fetchone()
                elif latest_for_cwd is not None:
                    row = cur.execute(
                        "SELECT id, rollout_path, model, reasoning_effort, source, name "
                        "FROM threads WHERE archived = 0 AND cwd = ? "
                        "ORDER BY updated_at DESC LIMIT 1",
                        (str(latest_for_cwd),),
                    ).fetchone()
                else:
                    row = cur.execute(
                        "SELECT id, rollout_path, model, reasoning_effort, source, name "
                        "FROM threads WHERE archived = 0 "
                        "ORDER BY updated_at DESC LIMIT 1"
                    ).fetchone()
                if row:
                    return ThreadRecord(
                        thread_id=str(row[0]),
                        rollout_path=str(row[1]) if row[1] else None,
                        model=str(row[2]) if row[2] else None,
                        reasoning_effort=str(row[3]) if row[3] else None,
                        source=str(row[4]) if row[4] else None,
                        name=str(row[5]) if row[5] else None,
                    )
            finally:
                conn.close()
        except sqlite3.Error:
            continue
    return None


def count_pending_queued_items(thread_id: str) -> int:
    q_db = codex_home_dir() / "queue_1.sqlite"
    if not q_db.is_file():
        return 0
    try:
        conn = sqlite3.connect(f"file:{q_db}?mode=ro", uri=True, timeout=1.5)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM queued_items WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def find_rollout_path(thread_id: str, known_path: str | None = None) -> Path | None:
    if known_path:
        p = Path(known_path).expanduser()
        if p.is_file():
            return p
    rec = lookup_thread_record(thread_id)
    if rec and rec.rollout_path:
        p = Path(rec.rollout_path).expanduser()
        if p.is_file():
            return p
    sessions_root = codex_home_dir() / "sessions"
    if sessions_root.is_dir():
        matches = sorted(glob.glob(str(sessions_root / "*" / "*" / "*" / f"*{thread_id}*.jsonl")))
        if matches:
            return Path(matches[-1])
    return None


def derive_thread_title(prompt: str, mode: str, explicit_title: str | None) -> str:
    if explicit_title and explicit_title.strip():
        return " ".join(explicit_title.strip().split())[:80]
    prefix = "[Review] " if mode == "review" else "[Copilot] "
    for raw_line in prompt.splitlines():
        cleaned = raw_line.strip().lstrip("#>-* ").strip()
        if cleaned:
            collapsed = " ".join(cleaned.split())
            body_limit = 76 - len(prefix)
            if len(collapsed) > body_limit:
                collapsed = collapsed[: body_limit - 3] + "..."
            return f"{prefix}{collapsed}"
    return f"{prefix}Task"


def write_session_id(session_file: Path | None, thread_id: str | None) -> None:
    if not thread_id or session_file is None:
        return
    target = session_file.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{thread_id}\n", encoding="utf-8")


def write_last_message(out_file: Path | None, message: str) -> None:
    if out_file is None:
        return
    target = out_file.expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(message + ("\n" if message and not message.endswith("\n") else ""), encoding="utf-8")


def resolve_codex_executable(codex_arg: str) -> str | None:
    if codex_arg == "codex":
        for candidate in MACOS_DESKTOP_CODEX_CANDIDATES:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return shutil.which(codex_arg)


def build_base_config_cli_args(opts: ParsedCodexOptions) -> list[str]:
    cli: list[str] = []
    for k, v in DEFAULT_PINNED_CONFIG:
        cli.extend(["-c", f"{k}={v}"])
    if opts.sandbox_explicit or opts.sandbox == "read-only":
        cli.extend(["-c", f'sandbox_mode="{opts.sandbox}"'])
    for kv in opts.config_cli_pairs:
        cli.extend(["-c", kv])
    for flag, feat in opts.feature_flags:
        cli.extend([flag, feat])
    return cli


def build_turn_sandbox_policy(opts: ParsedCodexOptions, cwd: Path) -> dict[str, Any]:
    if opts.sandbox == "danger-full-access":
        return {"type": "dangerFullAccess"}
    if opts.sandbox == "workspace-write":
        return {
            "type": "workspaceWrite",
            "writableRoots": [str(cwd)],
            "networkAccess": bool(opts.network_access),
        }
    return {
        "type": "readOnly",
        "networkAccess": bool(opts.network_access),
    }


def terminate_process_group(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def enqueue_lines(
    stream: IO[str],
    source: str,
    out_queue: queue.Queue[tuple[str, str | None]],
) -> None:
    try:
        for line in stream:
            out_queue.put((source, line))
    finally:
        out_queue.put((source, None))


# ---------------------------------------------------------------------------
# App-Server JSON-RPC helpers (used both for seeding Desktop threads & fallback)
# ---------------------------------------------------------------------------


def _rpc_send(proc: subprocess.Popen[str], raw_log: IO[str] | None, payload: dict[str, Any]) -> None:
    assert proc.stdin is not None
    line = json.dumps(payload, ensure_ascii=False)
    if raw_log is not None:
        raw_log.write(f">>> {line}\n")
        raw_log.flush()
    proc.stdin.write(line + "\n")
    proc.stdin.flush()


def _respond_server_request(
    proc: subprocess.Popen[str], raw_log: IO[str] | None, req_id: Any, method: str
) -> None:
    if method in (
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "execCommandApproval",
        "applyPatchApproval",
    ):
        _rpc_send(proc, raw_log, {"id": req_id, "result": {"decision": "decline"}})
    else:
        _rpc_send(
            proc,
            raw_log,
            {
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": f"Unsupported interactive server request in headless app-server: {method}",
                },
            },
        )


def _close_app_server_cleanly(proc: subprocess.Popen[str], stderr_thread: threading.Thread) -> int:
    if proc.stdin and not proc.stdin.closed:
        try:
            proc.stdin.close()
        except OSError:
            pass
    try:
        rc = proc.wait(timeout=4)
    except subprocess.TimeoutExpired:
        terminate_process_group(proc)
        rc = proc.returncode if proc.returncode is not None else 1
    stderr_thread.join(timeout=2)
    return rc


def _spawn_app_server(
    executable: str,
    cwd: Path,
    opts: ParsedCodexOptions,
    show_stderr: bool,
) -> tuple[subprocess.Popen[str], list[str], threading.Thread]:
    cmd = [executable, *build_base_config_cli_args(opts), "app-server", "--stdio"]
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )
    stderr_lines: list[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for chunk in proc.stderr:
            stderr_lines.append(chunk)
            if show_stderr:
                print(f"[codex stderr] {chunk.rstrip()}", file=sys.stderr, flush=True)

    t = threading.Thread(target=_drain_stderr, daemon=True)
    t.start()
    return proc, stderr_lines, t


def _verify_effective_model_and_effort(
    model: str | None,
    effort: str | None,
    context: str,
    service_tier: str | None = None,
) -> None:
    if model != PINNED_MODEL:
        raise PolicyViolationError(
            f"{context}: effective model is '{model}' (must be '{PINNED_MODEL}'). "
            "Refusing to downgrade per user policy."
        )
    if effort != PINNED_EFFORT:
        raise PolicyViolationError(
            f"{context}: effective reasoning effort is '{effort}' (must be '{PINNED_EFFORT}'). "
            "Refusing to downgrade per user policy."
        )
    if service_tier is not None and str(service_tier) != PINNED_SERVICE_TIER:
        raise PolicyViolationError(
            f"{context}: effective service_tier is '{service_tier}' (must be '{PINNED_SERVICE_TIER}'). "
            "Refusing to downgrade per user policy."
        )


def _app_server_open_or_seed_thread(
    proc: subprocess.Popen[str],
    raw_log: IO[str] | None,
    cwd: Path,
    thread_id: str | None,
    opts: ParsedCodexOptions,
    title: str | None,
    prompt: str,
    mode: str,
    approval_override: str | None = None,
    notification_hook: Any = None,
    deadline: float | None = None,
    out_queue: queue.Queue[tuple[str, str | None]] | None = None,
) -> tuple[str, str | None, int]:
    """Initialize app-server, start or resume thread, enforce model policy, and set title."""

    def _next_line() -> str | None:
        if out_queue is not None:
            while True:
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError("app-server handshake timed out")
                    wait_s = min(0.5, rem)
                else:
                    wait_s = 0.5
                try:
                    _, line_val = out_queue.get(timeout=wait_s)
                    return line_val
                except queue.Empty:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError("app-server handshake timed out")
                    continue

        assert proc.stdout is not None
        if deadline is not None:
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("app-server handshake timed out")
                ready, _, _ = select.select([proc.stdout], [], [], min(0.5, rem))
                if ready:
                    break
        line_val = proc.stdout.readline()
        return line_val if line_val != "" else None

    def _read_until_id(expected_id: int) -> dict[str, Any]:
        while True:
            line = _next_line()
            if line is None:
                break
            if raw_log is not None:
                raw_log.write(line)
                raw_log.flush()
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if "id" in msg and "method" in msg:
                _respond_server_request(proc, raw_log, msg["id"], str(msg["method"]))
                continue
            if "method" in msg and "id" not in msg:
                if notification_hook is not None:
                    params = msg.get("params")
                    notification_hook(str(msg["method"]), params if isinstance(params, dict) else {})
                continue
            if msg.get("id") == expected_id:
                if msg.get("error") is not None:
                    raise RuntimeError(f"app-server RPC error (id={expected_id}): {msg['error']}")
                res = msg.get("result")
                return res if isinstance(res, dict) else {}
        raise RuntimeError(f"app-server closed stdout before responding to id={expected_id}")

    _rpc_send(
        proc,
        raw_log,
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {
                    "name": "codex-copilot",
                    "title": "Codex Copilot",
                    "version": CLIENT_VERSION,
                },
                "capabilities": {"experimentalApi": True},
            },
        },
    )
    _read_until_id(1)
    _rpc_send(proc, raw_log, {"method": "initialized"})

    effective_approval = approval_override or opts.approval_policy
    merged_config: dict[str, Any] = {
        "model": PINNED_MODEL,
        "model_reasoning_effort": PINNED_EFFORT,
        "service_tier": PINNED_SERVICE_TIER,
        **opts.config_dict,
    }

    is_new = thread_id is None
    if is_new:
        start_params: dict[str, Any] = {
            "cwd": str(cwd),
            "sandbox": opts.sandbox,
            "approvalPolicy": effective_approval,
            "ephemeral": False,
            "model": PINNED_MODEL,
            "serviceTier": PINNED_SERVICE_TIER,
            "threadSource": "user",
            "sessionStartSource": "startup",
            "config": merged_config,
        }
        if opts.approvals_reviewer:
            start_params["approvalsReviewer"] = opts.approvals_reviewer
        _rpc_send(proc, raw_log, {"id": 2, "method": "thread/start", "params": start_params})
    else:
        resume_params: dict[str, Any] = {
            "threadId": thread_id,
            "cwd": str(cwd),
            "sandbox": opts.sandbox,
            "approvalPolicy": effective_approval,
            "model": PINNED_MODEL,
            "serviceTier": PINNED_SERVICE_TIER,
            "config": merged_config,
        }
        if opts.approvals_reviewer:
            resume_params["approvalsReviewer"] = opts.approvals_reviewer
        _rpc_send(proc, raw_log, {"id": 2, "method": "thread/resume", "params": resume_params})

    t_res = _read_until_id(2)
    tier_present = ("serviceTier" in t_res) or ("service_tier" in t_res)
    raw_tier = t_res.get("serviceTier") if "serviceTier" in t_res else t_res.get("service_tier")
    _verify_effective_model_and_effort(
        t_res.get("model"),
        t_res.get("reasoningEffort"),
        "app-server thread handshake",
        service_tier=(str(raw_tier) if raw_tier is not None else ("<null>" if tier_present else None)),
    )

    t_obj = t_res.get("thread") if isinstance(t_res.get("thread"), dict) else {}
    captured_tid = str(t_obj.get("id") or thread_id or "").strip()
    if not captured_tid:
        raise RuntimeError("app-server did not return a valid thread id.")
    rollout_path = str(t_obj.get("path")) if t_obj.get("path") else None

    next_req_id = 3
    if is_new or title:
        desired_title = derive_thread_title(prompt, mode, title)
        try:
            _rpc_send(
                proc,
                raw_log,
                {
                    "id": next_req_id,
                    "method": "thread/name/set",
                    "params": {"threadId": captured_tid, "name": desired_title},
                },
            )
            _read_until_id(next_req_id)
        except Exception as exc:
            progress(f"warn: thread/name/set skipped: {exc}")
        next_req_id += 1

    return captured_tid, rollout_path, next_req_id


def _append_pinned_thread_settings_event(
    rollout_path: str,
    thread_id: str,
    cwd: Path,
    opts: ParsedCodexOptions,
) -> None:
    """Append `thread_settings_applied` so Codex Desktop UI preserves `effort='max'` + `priority`."""
    rfile = Path(rollout_path).expanduser()
    if not rfile.is_file():
        return
    next_ord = 0
    with rfile.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and isinstance(obj.get("ordinal"), int):
                    next_ord = max(next_ord, int(obj["ordinal"]) + 1)
                else:
                    next_ord += 1
            except json.JSONDecodeError:
                next_ord += 1

    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    ev = {
        "timestamp": now_iso,
        "ordinal": next_ord,
        "type": "event_msg",
        "payload": {
            "type": "thread_settings_applied",
            "thread_id": thread_id,
            "thread_settings": {
                "model": PINNED_MODEL,
                "model_provider_id": "openai",
                "service_tier": PINNED_SERVICE_TIER,
                "approval_policy": opts.approval_policy,
                "approvals_reviewer": opts.approvals_reviewer or "user",
                "requested_approvals_reviewer": opts.approvals_reviewer or "user",
                "cwd": str(cwd),
                "runtime_workspace_roots": [str(cwd)],
                "reasoning_effort": PINNED_EFFORT,
                "collaboration_mode": {
                    "mode": "default",
                    "settings": {
                        "model": PINNED_MODEL,
                        "reasoning_effort": PINNED_EFFORT,
                        "developer_instructions": None,
                    },
                },
                "disabled_plugin_ids": [],
            },
        },
    }
    with rfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev, ensure_ascii=False) + "\n")


def seed_or_upgrade_desktop_thread(
    executable: str,
    cwd: Path,
    thread_id: str | None,
    opts: ParsedCodexOptions,
    title: str | None,
    prompt: str,
    mode: str,
    show_stderr: bool,
    raw_log: IO[str] | None,
    timeout_sec: float = 30.0,
) -> tuple[str, str | None]:
    """Create a new Desktop thread (or upgrade an unlocked existing one) and release its writer lock."""

    def _run_phase(target_tid: str | None, apply_title: str | None) -> tuple[str, str | None]:
        proc, stderr_lines, stderr_thread = _spawn_app_server(executable, cwd, opts, show_stderr)
        seed_queue: queue.Queue[tuple[str, str | None]] = queue.Queue()
        assert proc.stdout is not None
        seed_reader = threading.Thread(
            target=enqueue_lines,
            args=(proc.stdout, "stdout", seed_queue),
            daemon=True,
        )
        seed_reader.start()
        timed_out = threading.Event()

        def _kill_on_timeout() -> None:
            timed_out.set()
            terminate_process_group(proc)

        timer = threading.Timer(timeout_sec, _kill_on_timeout)
        timer.daemon = True
        timer.start()
        try:
            tid_out, rpath_out, _ = _app_server_open_or_seed_thread(
                proc=proc,
                raw_log=raw_log,
                cwd=cwd,
                thread_id=target_tid,
                opts=opts,
                title=apply_title,
                prompt=prompt,
                mode=mode,
                deadline=time.monotonic() + timeout_sec,
                out_queue=seed_queue,
            )
        except PolicyViolationError:
            raise
        except Exception as exc:
            err_tail = "".join(stderr_lines[-10:]).strip()
            detail = f"{exc} | stderr: {err_tail}" if err_tail else str(exc)
            raise RuntimeError(detail) from exc
        finally:
            timer.cancel()
            _close_app_server_cleanly(proc, stderr_thread)
            seed_reader.join(timeout=2)

        if timed_out.is_set():
            raise RuntimeError(f"Timed out after {timeout_sec:g}s while initializing Desktop thread.")
        return tid_out, rpath_out

    tid, rpath = _run_phase(thread_id, title)
    resolved_rpath = rpath or (str(p) if (p := find_rollout_path(tid)) else None)
    if resolved_rpath:
        _append_pinned_thread_settings_event(resolved_rpath, tid, cwd, opts)
        tid, rpath2 = _run_phase(tid, None)
        if rpath2:
            resolved_rpath = rpath2
    return tid, resolved_rpath


def wait_for_desktop_lock(thread_id: str, timeout_seconds: float) -> bool:
    """Wait via macOS kqueue until Codex Desktop claims `<thread_id>.lock`."""
    locks_dir = codex_locks_dir()
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / f"{thread_id}.lock"
    if lock_path.exists():
        time.sleep(0.25)
        return True

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    if not hasattr(select, "kqueue"):
        while time.monotonic() < deadline:
            if lock_path.exists():
                time.sleep(0.25)
                return True
            time.sleep(0.1)
        return lock_path.exists()

    fd = os.open(str(locks_dir), os.O_RDONLY)
    kq = select.kqueue()
    try:
        ev = select.kevent(
            fd,
            filter=select.KQ_FILTER_VNODE,
            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
            fflags=(
                select.KQ_NOTE_WRITE
                | select.KQ_NOTE_RENAME
                | select.KQ_NOTE_EXTEND
                | select.KQ_NOTE_ATTRIB
            ),
        )
        kq.control([ev], 0, 0)
        while True:
            if lock_path.exists():
                time.sleep(0.25)
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return lock_path.exists()
            kq.control(None, 1, min(remaining, 0.5))
    finally:
        kq.close()
        os.close(fd)


def hot_open_in_codex_desktop(
    thread_id: str,
    *,
    foreground: bool,
    lock_timeout: float,
) -> bool:
    if sys.platform != "darwin":
        return False
    deep_link = f"codex://threads/{thread_id}"
    cmd = ["open", deep_link] if foreground else ["open", "-g", deep_link]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    if res.returncode != 0:
        return False
    return wait_for_desktop_lock(thread_id, lock_timeout)


# ---------------------------------------------------------------------------
# Lane D: Worktree Provisioning, Job State, Patch Export & External Verifier
# ---------------------------------------------------------------------------


@dataclass
class GitContext:
    repo_root: Path
    git_common_dir: Path
    rel_subdir: Path
    repo_key: str


@dataclass
class PatchExport:
    patch_path: Path
    sha256: str
    stat_text: str
    changed_paths: list[str]
    untracked_paths: list[str]
    has_changes: bool


@dataclass
class VerifyResult:
    passed: bool
    timed_out: bool
    exit_code: int
    log_path: Path
    commands: list[str]
    failed_command: str | None = None
    interrupted: bool = False
    interrupt_reason: str | None = None


@dataclass
class WorktreeBoundary:
    worktree_root: Path
    repo_root: Path
    git_common_dir: Path


def _is_subpath(child: Path, parent: Path) -> bool:
    try:
        c = str(child.resolve())
        p = str(parent.resolve())
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def normalize_prompt_fingerprint(text: str) -> tuple[str, str]:
    normalized = text.strip()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return digest, normalized[:160]


def resolve_worktree_root(
    override: Path | None = None,
    *,
    git_ctx: GitContext | None = None,
    create: bool = True,
) -> Path:
    """Resolve and validate the private worktree root outside both the source repo and /tmp."""
    if override is not None:
        root = override.expanduser().resolve()
    elif os.environ.get("CODEX_COPILOT_WORKTREE_ROOT"):
        root = Path(os.environ["CODEX_COPILOT_WORKTREE_ROOT"]).expanduser().resolve()
    else:
        root = (Path.home() / ".local" / "state" / "codex-copilot" / "worktrees").resolve()

    if git_ctx is not None:
        if (
            _is_subpath(root, git_ctx.repo_root)
            or _is_subpath(git_ctx.repo_root, root)
            or _is_subpath(root, git_ctx.git_common_dir)
            or _is_subpath(git_ctx.git_common_dir, root)
        ):
            raise ValueError(
                f"Worktree root '{root}' must be disjoint from source checkout '{git_ctx.repo_root}' "
                f"and git common dir '{git_ctx.git_common_dir}'."
            )

    allow_tmp = os.environ.get("CODEX_COPILOT_ALLOW_TMP_WORKTREE_ROOT") == "1"
    if not allow_tmp:
        tmp_roots = [Path("/tmp").resolve(), Path(tempfile.gettempdir()).resolve()]
        for tr in tmp_roots:
            if _is_subpath(root, tr):
                raise ValueError(
                    f"Worktree root '{root}' must be a persistent private directory outside {tr}."
                )

    if create:
        existed = root.exists()
        root.mkdir(parents=True, exist_ok=True)
        if not existed:
            try:
                os.chmod(root, 0o700)
            except OSError:
                pass
    return root


def default_worktree_root(override: Path | None = None) -> Path:
    return resolve_worktree_root(override, git_ctx=None, create=True)


def _run_git(
    cwd: Path,
    git_args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *git_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
        check=False,
    )


def resolve_git_context(cwd: Path) -> GitContext:
    resolved_cwd = cwd.expanduser().resolve()
    top_res = _run_git(resolved_cwd, ["rev-parse", "--show-toplevel"])
    if top_res.returncode != 0 or not top_res.stdout.strip():
        raise ValueError(f"--worktree requires --cwd inside a git repository: {resolved_cwd}")
    repo_root = Path(top_res.stdout.strip()).resolve()

    common_res = _run_git(repo_root, ["rev-parse", "--git-common-dir"])
    if common_res.returncode != 0 or not common_res.stdout.strip():
        raise ValueError(f"Failed to resolve git common dir for {repo_root}")
    raw_common = Path(common_res.stdout.strip())
    git_common_dir = (
        raw_common.resolve() if raw_common.is_absolute() else (repo_root / raw_common).resolve()
    )

    rel_subdir = resolved_cwd.relative_to(repo_root)
    repo_hash = hashlib.sha256(str(git_common_dir).encode("utf-8")).hexdigest()[:10]
    safe_name = re.sub(r"[^a-z0-9._-]+", "-", repo_root.name.lower()).strip("-") or "repo"
    repo_key = f"{safe_name}-{repo_hash}"
    return GitContext(
        repo_root=repo_root,
        git_common_dir=git_common_dir,
        rel_subdir=rel_subdir,
        repo_key=repo_key,
    )


def list_dirty_paths(repo_root: Path) -> list[str]:
    res = _run_git(repo_root, ["status", "--porcelain=v1", "--untracked-files=normal"])
    if res.returncode != 0:
        raise RuntimeError(f"git status failed in {repo_root}: {res.stderr.strip()}")
    return [line for line in res.stdout.splitlines() if line.strip()]


def worktree_job_paths(
    git_ctx: GitContext,
    slug: str,
    worktree_root_override: Path | None = None,
) -> tuple[Path, Path, Path, Path]:
    base_root = resolve_worktree_root(worktree_root_override, git_ctx=git_ctx, create=True)
    job_dir = base_root / git_ctx.repo_key / slug
    wt_path = job_dir / "wt"
    meta_dir = job_dir / "meta"
    job_path = meta_dir / "job.json"
    lock_path = meta_dir / "dispatch.lock"
    return wt_path, meta_dir, job_path, lock_path


def load_job(job_path: Path) -> dict[str, Any]:
    if not job_path.is_file():
        raise FileNotFoundError(f"Lane D job record not found: {job_path}")
    data = json.loads(job_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid job record in {job_path}")
    return data


def save_job_atomic(job_path: Path, job: dict[str, Any]) -> None:
    job_path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(job)
    payload["updated_at"] = _utc_now_iso()
    tmp_path = job_path.with_name(f".{job_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, job_path)


class JobLock:
    """Non-blocking exclusive file lock preventing concurrent dispatches on one worktree slug."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fh: IO[str] | None = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise RuntimeError(
                f"Worktree job is already locked by another codex_runner.py process ({self.lock_path})"
            ) from exc
        self._fh = fh

    def release(self) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def __enter__(self) -> "JobLock":
        self.acquire()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.release()


def resolve_worktree_cwd(wt_path: Path, rel_subdir: Path | str) -> Path:
    """Resolve rel_subdir inside wt_path and reject missing paths or symlink escapes."""
    wt_resolved = wt_path.resolve()
    rel = Path(rel_subdir) if str(rel_subdir) not in ("", ".") else Path(".")
    if rel == Path("."):
        return wt_resolved
    candidate = wt_resolved / rel
    if not candidate.exists():
        raise ValueError(
            f"Requested subdirectory '{rel}' does not exist in worktree at base revision ({wt_resolved})."
        )
    resolved = candidate.resolve()
    if not resolved.is_dir():
        raise ValueError(
            f"Requested subdirectory '{rel}' is not a directory in worktree ({resolved})."
        )
    if not _is_subpath(resolved, wt_resolved):
        raise ValueError(
            f"Requested subdirectory '{rel}' resolves outside worktree '{wt_resolved}' -> '{resolved}' (symlink escape rejected)."
        )
    return resolved


def provision_worktree(
    git_ctx: GitContext,
    slug: str,
    base_ref: str | None,
    worktree_root_override: Path | None = None,
) -> tuple[dict[str, Any], Path]:
    wt_path, meta_dir, job_path, _ = worktree_job_paths(git_ctx, slug, worktree_root_override)

    # Allow retrying a previously provisioned, unbound job whose initial thread seeding failed.
    if job_path.is_file() and wt_path.is_dir():
        existing_job = load_job(job_path)
        if existing_job.get("phase") == "provisioned" and not existing_job.get("thread_id"):
            if Path(existing_job["git_common_dir"]).resolve() != git_ctx.git_common_dir:
                raise ValueError(f"Worktree slug '{slug}' belongs to another git repository.")
            req_ref = base_ref or "HEAD"
            req_rev = _run_git(git_ctx.repo_root, ["rev-parse", "--verify", f"{req_ref}^{{commit}}"])
            if req_rev.returncode != 0 or not req_rev.stdout.strip():
                raise ValueError(f"Cannot resolve --base-ref '{req_ref}' to a commit in {git_ctx.repo_root}")
            req_oid = req_rev.stdout.strip()
            if req_oid != str(existing_job.get("base_oid") or ""):
                raise ValueError(
                    f"Unbound worktree '{slug}' was provisioned at base {str(existing_job.get('base_oid'))[:12]}, "
                    f"which does not match requested --base-ref '{req_ref}' ({req_oid[:12]})."
                )
            req_rel = "" if str(git_ctx.rel_subdir) == "." else str(git_ctx.rel_subdir)
            if req_rel != str(existing_job.get("rel_subdir") or ""):
                raise ValueError(
                    f"Unbound worktree '{slug}' subdirectory '{existing_job.get('rel_subdir')}' "
                    f"does not match requested '{req_rel}'."
                )
            wt_cwd = resolve_worktree_cwd(wt_path, existing_job.get("rel_subdir") or ".")
            existing_job["worktree_cwd"] = str(wt_cwd)
            save_job_atomic(job_path, existing_job)
            progress(f"reusing unbound provisioned worktree '{slug}' after earlier seed failure")
            return existing_job, job_path

    if wt_path.exists() or job_path.exists():
        raise ValueError(
            f"Worktree slug '{slug}' already exists at {wt_path}. "
            "Use --mode resume / --mode attach / --mode verify, or pick a new slug."
        )

    dirty = list_dirty_paths(git_ctx.repo_root)
    if dirty and not base_ref:
        preview = "\n  ".join(dirty[:15])
        more = f"\n  ... (+{len(dirty) - 15} more)" if len(dirty) > 15 else ""
        raise ValueError(
            f"Source checkout {git_ctx.repo_root} has uncommitted or untracked changes:\n  {preview}{more}\n"
            "Clean/commit your base first, or explicitly pass --base-ref HEAD to branch from committed HEAD "
            "(excluding uncommitted local edits)."
        )
    if dirty and base_ref:
        progress(
            f"warn: source checkout has {len(dirty)} dirty entries; "
            f"creating worktree from explicit --base-ref '{base_ref}' (local uncommitted edits excluded)"
        )

    target_ref = base_ref or "HEAD"
    rev_res = _run_git(git_ctx.repo_root, ["rev-parse", "--verify", f"{target_ref}^{{commit}}"])
    if rev_res.returncode != 0 or not rev_res.stdout.strip():
        raise ValueError(f"Cannot resolve --base-ref '{target_ref}' to a commit in {git_ctx.repo_root}")
    base_oid = rev_res.stdout.strip()

    wt_path.parent.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)
    add_res = _run_git(
        git_ctx.repo_root,
        ["worktree", "add", "--detach", str(wt_path), base_oid],
        timeout=60.0,
    )
    if add_res.returncode != 0:
        raise RuntimeError(
            f"git worktree add failed: {(add_res.stderr or add_res.stdout).strip()}"
        )

    try:
        worktree_cwd = resolve_worktree_cwd(wt_path, git_ctx.rel_subdir)
    except ValueError:
        _run_git(git_ctx.repo_root, ["worktree", "remove", str(wt_path)], timeout=30.0)
        raise

    job: dict[str, Any] = {
        "version": 1,
        "slug": slug,
        "repo_key": git_ctx.repo_key,
        "repo_root": str(git_ctx.repo_root),
        "git_common_dir": str(git_ctx.git_common_dir),
        "rel_subdir": "" if str(git_ctx.rel_subdir) == "." else str(git_ctx.rel_subdir),
        "base_ref": target_ref,
        "base_oid": base_oid,
        "worktree_path": str(wt_path.resolve()),
        "worktree_cwd": str(worktree_cwd),
        "thread_id": None,
        "rollout_path": None,
        "dispatch_offset": 0,
        "expected_prompt_sha256": None,
        "expected_prompt_prefix": None,
        "matched_root_turn_id": None,
        "phase": "provisioned",
        "disposition": None,
        "verify_cmds": [],
        "verify_status": None,
        "verify_exit_code": None,
        "verify_log": str((meta_dir / "verify.log").resolve()),
        "verified_patch_sha256": None,
        "patch_path": str((meta_dir / "candidate.patch").resolve()),
        "patch_sha256": None,
        "created_at": _utc_now_iso(),
        "updated_at": _utc_now_iso(),
    }
    save_job_atomic(job_path, job)
    return job, job_path


def export_worktree_patch(
    worktree_path: Path,
    base_oid: str,
    patch_path: Path,
) -> PatchExport:
    """Export a canonical binary/full-index patch (staged + unstaged + untracked) via a temp index."""
    wt = worktree_path.resolve()
    patch_path.parent.mkdir(parents=True, exist_ok=True)

    # Reject dirty submodules (tracked or untracked edits inside submodules) via porcelain=v2.
    sm_res = _run_git(wt, ["status", "--porcelain=v2", "--ignore-submodules=none"])
    if sm_res.returncode == 0:
        for line in sm_res.stdout.splitlines():
            if line.startswith(("1 ", "2 ")):
                fields = line.split(" ", 4)
                sub_state = fields[2] if len(fields) > 2 else ""
                if len(sub_state) == 4 and sub_state.startswith("S") and ("M" in sub_state[2:] or "U" in sub_state[2:]):
                    raise RuntimeError(
                        f"Worktree contains dirty submodule edits ({line}) that cannot be delivered in the parent patch."
                    )

    # Capture real-index tracked paths so previously staged files stay included even if newly gitignored.
    cached_res = _run_git(wt, ["ls-files", "--cached", "-z"])
    real_cached_existing = [
        p for p in cached_res.stdout.split("\0") if p and (wt / p).exists()
    ] if cached_res.returncode == 0 else []

    untracked_res = _run_git(wt, ["ls-files", "--others", "--exclude-standard", "-z"])
    if untracked_res.returncode != 0:
        raise RuntimeError(f"git ls-files failed in {wt}: {untracked_res.stderr.strip()}")
    untracked_paths = [p for p in untracked_res.stdout.split("\0") if p]

    fd, tmp_idx_name = tempfile.mkstemp(prefix="codex-idx-", dir=str(patch_path.parent))
    os.close(fd)
    tmp_idx = Path(tmp_idx_name)
    try:
        tmp_idx.unlink()
    except OSError:
        pass

    env = dict(os.environ)
    env["GIT_INDEX_FILE"] = str(tmp_idx)
    canonical_diff_cfg = [
        "-c", "diff.noprefix=false",
        "-c", "diff.mnemonicPrefix=false",
        "-c", "core.quotepath=false",
    ]
    try:
        rt = _run_git(wt, ["read-tree", base_oid], env=env)
        if rt.returncode != 0:
            raise RuntimeError(f"git read-tree {base_oid} failed: {rt.stderr.strip()}")

        add_res = _run_git(wt, ["add", "-A", "--", "."], env=env, timeout=60.0)
        if add_res.returncode != 0:
            raise RuntimeError(f"git add -A (temp index) failed: {add_res.stderr.strip()}")

        if real_cached_existing:
            # Force-include entries already tracked in the real worktree index even if matched by .gitignore.
            for chunk_start in range(0, len(real_cached_existing), 200):
                batch = real_cached_existing[chunk_start : chunk_start + 200]
                f_res = _run_git(wt, ["add", "-f", "--", *batch], env=env, timeout=60.0)
                if f_res.returncode != 0:
                    raise RuntimeError(f"git add -f (staged preservation) failed: {f_res.stderr.strip()}")

        diff_res = subprocess.run(
            [
                "git",
                "-C",
                str(wt),
                *canonical_diff_cfg,
                "diff",
                "--cached",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--binary",
                "--full-index",
                base_oid,
            ],
            capture_output=True,
            env=env,
            timeout=60.0,
            check=False,
        )
        if diff_res.returncode != 0:
            err = diff_res.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git diff --cached failed: {err}")
        patch_bytes = diff_res.stdout

        stat_res = _run_git(
            wt,
            [*canonical_diff_cfg, "diff", "--cached", "--no-color", "--stat", base_oid],
            env=env,
            timeout=30.0,
        )
        names_res = _run_git(
            wt,
            [*canonical_diff_cfg, "diff", "--cached", "--name-only", "-z", base_oid],
            env=env,
            timeout=30.0,
        )
        changed_paths = [p for p in names_res.stdout.split("\0") if p] if names_res.returncode == 0 else []

        tmp_patch = patch_path.with_name(f".{patch_path.name}.{os.getpid()}.tmp")
        tmp_patch.write_bytes(patch_bytes)
        os.replace(tmp_patch, patch_path)

        digest = hashlib.sha256(patch_bytes).hexdigest()
        return PatchExport(
            patch_path=patch_path,
            sha256=digest,
            stat_text=(stat_res.stdout or "").strip(),
            changed_paths=changed_paths,
            untracked_paths=untracked_paths,
            has_changes=bool(patch_bytes),
        )
    finally:
        try:
            if tmp_idx.exists():
                tmp_idx.unlink()
        except OSError:
            pass


def run_external_verify_commands(
    commands: list[str],
    worktree_cwd: Path,
    worktree_root: Path,
    log_path: Path,
    timeout_sec: float,
    term_flag: dict[str, int | None] | None = None,
) -> VerifyResult:
    """Execute authoritative verification commands externally (shell=False) with signal & timeout supervision."""
    parsed: list[tuple[str, list[str]]] = []
    for raw_cmd in commands:
        argv = shlex.split(raw_cmd)
        if not argv:
            raise ValueError(f"Empty/blank --verify-cmd is not allowed: {raw_cmd!r}")
        parsed.append((raw_cmd, argv))

    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["CODEX_WORKTREE_ROOT"] = str(worktree_root.resolve())
    env["CODEX_WORKTREE_CWD"] = str(worktree_cwd.resolve())

    with log_path.open("w", encoding="utf-8") as log_fh:
        log_fh.write(f"# External verification started at {_utc_now_iso()}\n")
        log_fh.write(f"# cwd={worktree_cwd}\n# worktree_root={worktree_root}\n\n")
        for raw_cmd, argv in parsed:
            if term_flag is not None and term_flag.get("sig") is not None:
                sig_num = int(term_flag["sig"])
                sig_name = signal.Signals(sig_num).name
                log_fh.write(f"\n[INTERRUPTED BEFORE START: {sig_name}]\n")
                return VerifyResult(
                    passed=False,
                    timed_out=False,
                    exit_code=128 + sig_num,
                    log_path=log_path,
                    commands=list(commands),
                    failed_command=raw_cmd,
                    interrupted=True,
                    interrupt_reason=f"signal_{sig_name}",
                )

            progress(f"verify start (shell=False): {raw_cmd}")
            log_fh.write(f"$ {raw_cmd}\n")
            log_fh.flush()
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=worktree_cwd,
                    env=env,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    start_new_session=True,
                )
            except OSError as exc:
                log_fh.write(f"[OSERROR: {exc}]\n")
                progress(f"verify exec error: {exc}")
                return VerifyResult(
                    passed=False,
                    timed_out=False,
                    exit_code=127,
                    log_path=log_path,
                    commands=list(commands),
                    failed_command=raw_cmd,
                )

            deadline = (time.monotonic() + timeout_sec) if timeout_sec > 0 else None
            try:
                while True:
                    if term_flag is not None and term_flag.get("sig") is not None:
                        sig_num = int(term_flag["sig"])
                        sig_name = signal.Signals(sig_num).name
                        terminate_process_group(proc)
                        log_fh.write(f"\n[INTERRUPTED BY {sig_name}]\n")
                        progress(f"verify interrupted by {sig_name}: {raw_cmd}")
                        return VerifyResult(
                            passed=False,
                            timed_out=False,
                            exit_code=128 + sig_num,
                            log_path=log_path,
                            commands=list(commands),
                            failed_command=raw_cmd,
                            interrupted=True,
                            interrupt_reason=f"signal_{sig_name}",
                        )
                    rc = proc.poll()
                    if rc is not None:
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        terminate_process_group(proc)
                        log_fh.write(f"\n[TIMEOUT after {timeout_sec:g}s]\n")
                        progress(f"verify timeout after {timeout_sec:g}s: {raw_cmd}")
                        return VerifyResult(
                            passed=False,
                            timed_out=True,
                            exit_code=124,
                            log_path=log_path,
                            commands=list(commands),
                            failed_command=raw_cmd,
                        )
                    time.sleep(0.05)
            except KeyboardInterrupt:
                terminate_process_group(proc)
                log_fh.write("\n[INTERRUPTED BY SIGINT]\n")
                progress(f"verify interrupted by SIGINT: {raw_cmd}")
                return VerifyResult(
                    passed=False,
                    timed_out=False,
                    exit_code=130,
                    log_path=log_path,
                    commands=list(commands),
                    failed_command=raw_cmd,
                    interrupted=True,
                    interrupt_reason="local_sigint",
                )

            log_fh.write(f"\n[exit_code={rc}]\n\n")
            log_fh.flush()

            if rc != 0:
                progress(f"verify failed (exit={rc}): {raw_cmd} (log: {log_path})")
                return VerifyResult(
                    passed=False,
                    timed_out=False,
                    exit_code=rc,
                    log_path=log_path,
                    commands=list(commands),
                    failed_command=raw_cmd,
                )
            progress(f"verify passed (exit=0): {raw_cmd}")

    return VerifyResult(
        passed=True,
        timed_out=False,
        exit_code=0,
        log_path=log_path,
        commands=list(commands),
        failed_command=None,
    )


def inspect_worktree_cleanup_safety(
    worktree_path: Path,
    base_oid: str,
    job: dict[str, Any],
    exported: PatchExport | None,
) -> tuple[bool, str]:
    """Decide whether it is safe to display a non-forced `git worktree remove` hint."""
    phase = str(job.get("phase") or "")
    if phase in ACTIVE_OR_UNCERTAIN_JOB_PHASES:
        return False, f"job phase is '{phase}' (not idle)"
    if exported is None or not exported.patch_path.is_file():
        return False, "candidate patch not preserved on disk"

    head_res = _run_git(worktree_path, ["rev-parse", "HEAD"])
    if head_res.returncode != 0 or head_res.stdout.strip() != base_oid:
        return False, "worktree HEAD differs from base_oid (contains unpublished commits)"

    if exported.has_changes:
        return False, "worktree has exported local edits (apply/review patch first; git worktree remove requires a clean tree)"

    ignored_res = _run_git(worktree_path, ["ls-files", "--others", "--ignored", "--exclude-standard", "-z"])
    if ignored_res.returncode == 0:
        ignored = [p for p in ignored_res.stdout.split("\0") if p]
        if ignored:
            sample = ", ".join(ignored[:5])
            return False, f"worktree contains {len(ignored)} ignored artifact(s) ({sample}); inspect before removing"

    return True, "idle and clean"


def print_worktree_handoff(
    job: dict[str, Any],
    exported: PatchExport | None,
    verify_res: VerifyResult | None,
) -> None:
    repo_root = job["repo_root"]
    wt_path = job["worktree_path"]
    base_oid = job["base_oid"]
    tid = job.get("thread_id") or ""
    deep_link = f"codex://threads/{tid}" if tid else "(none)"

    print("\n=== Lane D Worktree Handoff ===", file=sys.stderr, flush=True)
    print(f"slug={job['slug']} phase={job['phase']} base_oid={base_oid[:12]}", file=sys.stderr, flush=True)
    print(f"worktree={wt_path}", file=sys.stderr, flush=True)
    print(f"session={tid} deep_link={deep_link}", file=sys.stderr, flush=True)

    if exported is not None:
        print(
            f"patch={exported.patch_path} sha256={exported.sha256[:16]} "
            f"files={len(exported.changed_paths)} new_untracked={len(exported.untracked_paths)}",
            file=sys.stderr,
            flush=True,
        )
        if exported.stat_text:
            print(exported.stat_text, file=sys.stderr, flush=True)
        else:
            print("(no file changes relative to base_oid)", file=sys.stderr, flush=True)

        if exported.has_changes:
            print("apply_check_cmd:", file=sys.stderr, flush=True)
            print(
                f"  git -C {shlex.quote(repo_root)} apply --check {shlex.quote(str(exported.patch_path))} && "
                f"git -C {shlex.quote(repo_root)} apply {shlex.quote(str(exported.patch_path))}",
                file=sys.stderr,
                flush=True,
            )

    if verify_res is not None:
        status_label = "TIMEOUT" if verify_res.timed_out else ("PASSED" if verify_res.passed else "FAILED")
        print(
            f"verify={status_label} exit_code={verify_res.exit_code} log={verify_res.log_path}",
            file=sys.stderr,
            flush=True,
        )

    safe_clean, reason = inspect_worktree_cleanup_safety(Path(wt_path), base_oid, job, exported)
    if safe_clean:
        print("cleanup_cmd:", file=sys.stderr, flush=True)
        print(
            f"  git -C {shlex.quote(repo_root)} worktree remove {shlex.quote(wt_path)}",
            file=sys.stderr,
            flush=True,
        )
    else:
        print(f"cleanup_held: {reason}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Desktop Rollout Turn Attribution & Runtime Boundary Tracker
# ---------------------------------------------------------------------------


class DesktopTurnTracker:
    """Tracks Desktop rollout events and binds completion strictly to our queued turn."""

    def __init__(
        self,
        *,
        expected_prompt_sha256: str | None = None,
        initial_matched_root_turn_id: str | None = None,
        worktree_boundary: WorktreeBoundary | None = None,
        strict_attribution: bool = False,
        require_readonly: bool = False,
        initial_service_tier: str | None = None,
    ) -> None:
        self.expected_prompt_sha256 = expected_prompt_sha256
        self.matched_root_turn_id: str | None = initial_matched_root_turn_id
        self.worktree_boundary = worktree_boundary
        self.strict_attribution = strict_attribution
        self.require_readonly = require_readonly

        self.saw_turn_activity = bool(initial_matched_root_turn_id)
        self.current_turn_id: str | None = initial_matched_root_turn_id
        self.current_root_turn_id: str | None = initial_matched_root_turn_id
        self.turn_to_root: dict[str, str] = {}
        self.started_root_turns: set[str] = set()
        if initial_matched_root_turn_id:
            self.turn_to_root[initial_matched_root_turn_id] = initial_matched_root_turn_id
            self.started_root_turns.add(initial_matched_root_turn_id)
        self.ignored_root_turns: set[str] = set()
        self.pending_turn_contexts: dict[str, list[dict[str, Any]]] = {}
        self.observed_service_tier: str | None = initial_service_tier
        self.user_msg_count = 0
        self.last_agent_text = ""
        self.in_tokens: Any = None
        self.out_tokens: Any = None

    def _root_for(
        self,
        turn_id: str | None,
        root_turn_id: str | None = None,
        *,
        allow_current_fallback: bool = True,
    ) -> str | None:
        if root_turn_id:
            if turn_id:
                self.turn_to_root[turn_id] = root_turn_id
            return root_turn_id
        if turn_id and turn_id in self.turn_to_root:
            return self.turn_to_root[turn_id]
        if turn_id:
            return turn_id
        return self.current_root_turn_id if allow_current_fallback else None

    @staticmethod
    def _extract_content_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, dict) and item.get("type") in ("input_text", "text", "output_text"):
                    txt = item.get("text")
                    if isinstance(txt, str):
                        parts.append(txt)
            return "\n".join(parts)
        return ""

    def _validate_turn_context_payload(self, payload: dict[str, Any]) -> str | None:
        eff_model = payload.get("model")
        eff_effort = payload.get("effort") or payload.get("reasoning_effort")
        eff_tier = payload.get("service_tier") or payload.get("serviceTier") or self.observed_service_tier
        try:
            _verify_effective_model_and_effort(
                str(eff_model) if eff_model else None,
                str(eff_effort) if eff_effort else None,
                "Desktop turn_context",
                service_tier=str(eff_tier) if eff_tier is not None else None,
            )
        except PolicyViolationError as policy_err:
            return str(policy_err)

        sp = payload.get("sandbox_policy") or payload.get("sandboxPolicy")
        if self.require_readonly:
            if not isinstance(sp, dict):
                return "Review sandbox violation: turn_context is missing sandbox_policy (cannot verify read-only)."
            stype = str(sp.get("type") or "").strip().lower()
            if stype not in ("read-only", "readonly"):
                return (
                    f"Review sandbox violation: effective sandbox_policy.type is '{sp.get('type')}' "
                    "(must be read-only)"
                )

        if self.worktree_boundary is not None:
            wb = self.worktree_boundary
            raw_cwd = payload.get("cwd")
            if not raw_cwd:
                return "Lane D boundary violation: turn_context is missing cwd."
            eff_cwd = Path(str(raw_cwd)).expanduser().resolve()
            if not _is_subpath(eff_cwd, wb.worktree_root):
                return (
                    f"Lane D boundary violation: turn_context cwd '{eff_cwd}' "
                    f"is outside worktree '{wb.worktree_root}'"
                )
            if not isinstance(sp, dict):
                return (
                    "Lane D sandbox violation: turn_context is missing sandbox_policy "
                    "(cannot verify worktree-scoped workspace-write)."
                )
            stype = str(sp.get("type") or "").strip().lower()
            if stype not in ("workspace-write", "workspacewrite"):
                return (
                    f"Lane D sandbox violation: effective sandbox_policy.type is '{sp.get('type')}' "
                    "(must be worktree-scoped workspace-write)"
                )
            wroots = sp.get("writable_roots") or sp.get("writableRoots")
            if isinstance(wroots, list):
                for wr in wroots:
                    wr_path = Path(str(wr)).expanduser().resolve()
                    if not _is_subpath(wr_path, wb.worktree_root):
                        return (
                            f"Lane D isolation violation: writable root '{wr_path}' lies outside "
                            f"authorized worktree '{wb.worktree_root}'"
                        )
        return None

    def _try_bind_user_text(self, text: str, turn_id: str | None = None) -> tuple[bool, str | None]:
        cleaned = text.strip()
        if not cleaned:
            return False, None
        rtid = self._root_for(turn_id)
        if self.expected_prompt_sha256 is None:
            if rtid and self.matched_root_turn_id is None:
                self.matched_root_turn_id = rtid
                self.saw_turn_activity = True
            return True, None

        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        if digest == self.expected_prompt_sha256:
            # Bind at most once so a later turn repeating the same prompt cannot overwrite attribution.
            if self.matched_root_turn_id is None and rtid:
                self.matched_root_turn_id = rtid
                self.ignored_root_turns.discard(rtid)
                self.saw_turn_activity = True
                for cached_ctx in self.pending_turn_contexts.pop(rtid, []):
                    err = self._validate_turn_context_payload(cached_ctx)
                    if err:
                        return True, err
                return True, None
            if rtid and rtid == self.matched_root_turn_id:
                return True, None
            if rtid and rtid != self.matched_root_turn_id:
                self.ignored_root_turns.add(rtid)
            return False, None

        # Non-matching user message in a different root turn: ignore that concurrent turn.
        if rtid and rtid != self.matched_root_turn_id:
            if not cleaned.startswith("# AGENTS.md instructions"):
                self.ignored_root_turns.add(rtid)
        return False, None

    def feed_event(
        self,
        ev: dict[str, Any],
        *,
        deep_link: str = "",
        emit_progress: Callable[[str], None] = progress,
    ) -> dict[str, Any] | None:
        etype = ev.get("type")
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}

        if etype == "turn_context":
            tid = str(payload.get("turn_id") or "") or None
            rtid = self._root_for(tid, str(payload.get("root_turn_id") or "") or None)
            if tid:
                self.current_turn_id = tid
            if rtid:
                self.current_root_turn_id = rtid
            # Always validate every effective turn_context belonging to our matched root turn.
            if rtid and self.matched_root_turn_id == rtid:
                err = self._validate_turn_context_payload(payload)
                if err:
                    return {"outcome": "policy_violation", "error": err}
            elif not self.strict_attribution and self.expected_prompt_sha256 is None and (not rtid or rtid not in self.ignored_root_turns):
                self.saw_turn_activity = True
                err = self._validate_turn_context_payload(payload)
                if err:
                    return {"outcome": "policy_violation", "error": err}
            elif rtid:
                self.pending_turn_contexts.setdefault(rtid, []).append(payload)
            return None

        if etype == "token_usage_record":
            rtid = self._root_for(
                str(payload.get("turn_id") or "") or None,
                str(payload.get("root_turn_id") or "") or None,
                allow_current_fallback=False,
            )
            if self.matched_root_turn_id is None or rtid == self.matched_root_turn_id:
                turn_u = payload.get("turn_token_usage")
                if isinstance(turn_u, dict):
                    self.in_tokens = turn_u.get("input_tokens")
                    self.out_tokens = turn_u.get("output_tokens")
            return None

        if etype == "response_item":
            rtype = payload.get("type")
            role = payload.get("role")
            if rtype == "message" and role == "user":
                user_text = self._extract_content_text(payload.get("content"))
                _, policy_err = self._try_bind_user_text(user_text, self.current_turn_id)
                if policy_err:
                    return {"outcome": "policy_violation", "error": policy_err}
                return None

            is_relevant = (
                (self.matched_root_turn_id is not None and self.current_root_turn_id == self.matched_root_turn_id)
                or (not self.strict_attribution and self.expected_prompt_sha256 is None and self.saw_turn_activity)
            )
            if not is_relevant:
                return None

            if rtype == "custom_tool_call":
                tname = payload.get("name", "tool")
                tstatus = payload.get("status", "run")
                tinp = compact(str(payload.get("input", "")), 120)
                emit_progress(f"tool {tstatus} ({tname}): {tinp}")
            elif rtype == "function_call":
                fname = payload.get("name", "fn")
                fargs = compact(str(payload.get("arguments", "")), 120)
                if fname == "request_user_input_async":
                    emit_progress(f"waiting for user answer in Codex Desktop ({deep_link}): {fargs}")
                else:
                    emit_progress(f"call {fname}: {fargs}")
            elif rtype == "message" and role == "assistant":
                joined = self._extract_content_text(payload.get("content")).strip()
                if joined:
                    self.last_agent_text = joined
            return None

        if etype == "event_msg":
            ptype = payload.get("type")
            if ptype == "thread_settings_applied":
                tset = payload.get("thread_settings")
                if isinstance(tset, dict) and tset.get("service_tier") is not None:
                    self.observed_service_tier = str(tset.get("service_tier"))
                    if self.observed_service_tier != PINNED_SERVICE_TIER:
                        return {
                            "outcome": "policy_violation",
                            "error": (
                                f"Desktop thread_settings_applied: effective service_tier is "
                                f"'{self.observed_service_tier}' (must be '{PINNED_SERVICE_TIER}')."
                            ),
                        }
                return None

            if ptype == "task_started":
                tid = str(payload.get("turn_id") or "") or None
                rtid = self._root_for(tid, str(payload.get("root_turn_id") or "") or None)
                if tid:
                    self.current_turn_id = tid
                if rtid:
                    self.current_root_turn_id = rtid
                    self.started_root_turns.add(rtid)
                if not self.strict_attribution and self.expected_prompt_sha256 is None:
                    self.saw_turn_activity = True
                    if self.matched_root_turn_id is None and rtid:
                        self.matched_root_turn_id = rtid
                emit_progress(f"turn started in Codex Desktop (turn={rtid or tid or 'unknown'})")
                return None

            if ptype == "item_completed":
                item = payload.get("item")
                if isinstance(item, dict) and item.get("type") == "UserMessage":
                    tid = str(payload.get("turn_id") or "") or self.current_turn_id
                    user_text = self._extract_content_text(item.get("content"))
                    matched, policy_err = self._try_bind_user_text(user_text, tid)
                    if policy_err:
                        return {"outcome": "policy_violation", "error": policy_err}
                    if not matched and self.matched_root_turn_id is not None and self._root_for(tid) == self.matched_root_turn_id:
                        emit_progress(f"user steered in Desktop UI: {compact(user_text, 120)}")
                return None

            if ptype == "user_message":
                msg_txt = str(payload.get("message") or "")
                tid = str(payload.get("turn_id") or "") or self.current_turn_id
                matched, policy_err = self._try_bind_user_text(msg_txt, tid)
                if policy_err:
                    return {"outcome": "policy_violation", "error": policy_err}
                self.user_msg_count += 1
                if not matched and self.user_msg_count > 1 and self.matched_root_turn_id is not None:
                    if self._root_for(tid) == self.matched_root_turn_id:
                        emit_progress(f"user steered in Desktop UI: {compact(msg_txt, 120)}")
                return None

            if ptype == "agent_message":
                rtid = self._root_for(
                    str(payload.get("turn_id") or "") or None,
                    str(payload.get("root_turn_id") or "") or None,
                    allow_current_fallback=False,
                )
                if self.matched_root_turn_id is None or rtid == self.matched_root_turn_id:
                    msg_txt = str(payload.get("message") or "").strip()
                    if msg_txt:
                        self.last_agent_text = msg_txt
                return None

            if ptype == "task_complete":
                ev_tid = str(payload.get("turn_id") or "") or None
                ev_rtid = self._root_for(
                    ev_tid,
                    str(payload.get("root_turn_id") or "") or None,
                    allow_current_fallback=False,
                )
                require_match = self.strict_attribution or (self.expected_prompt_sha256 is not None)
                if require_match:
                    if not self.matched_root_turn_id:
                        if ev_rtid and (ev_rtid in self.ignored_root_turns or ev_rtid not in self.started_root_turns):
                            emit_progress(
                                f"deferring/ignoring unrelated or pre-dispatch turn completion {ev_rtid}"
                            )
                            return None
                        return {
                            "outcome": "ambiguous",
                            "error": f"Received task_complete ({ev_rtid}) without matching queued prompt turn.",
                        }
                    if not ev_rtid:
                        return {
                            "outcome": "ambiguous",
                            "error": "Received task_complete without turn_id/root_turn_id under strict attribution.",
                        }
                    if ev_rtid != self.matched_root_turn_id:
                        emit_progress(
                            f"ignoring completion of non-matching turn {ev_rtid} (waiting for {self.matched_root_turn_id})"
                        )
                        return None
                else:
                    if not self.saw_turn_activity:
                        return None
                    if self.matched_root_turn_id and ev_rtid and ev_rtid != self.matched_root_turn_id:
                        return None
                final_text = str(payload.get("last_agent_message") or "").strip() or self.last_agent_text
                return {
                    "outcome": "completed",
                    "root_turn_id": ev_rtid or self.matched_root_turn_id,
                    "final_text": final_text,
                    "duration_ms": payload.get("duration_ms"),
                }

            if ptype == "turn_aborted":
                ev_tid = str(payload.get("turn_id") or "") or None
                ev_rtid = self._root_for(
                    ev_tid,
                    str(payload.get("root_turn_id") or "") or None,
                    allow_current_fallback=False,
                )
                require_match = self.strict_attribution or (self.expected_prompt_sha256 is not None)
                if require_match:
                    if not self.matched_root_turn_id or not ev_rtid or ev_rtid != self.matched_root_turn_id:
                        return None
                elif not self.saw_turn_activity:
                    return None
                return {
                    "outcome": "aborted",
                    "root_turn_id": ev_rtid or self.matched_root_turn_id,
                    "reason": str(payload.get("reason") or "interrupted"),
                    "final_text": self.last_agent_text,
                }

            if ptype == "error":
                ev_tid = str(payload.get("turn_id") or "") or None
                ev_rtid = self._root_for(
                    ev_tid,
                    str(payload.get("root_turn_id") or "") or None,
                    allow_current_fallback=False,
                )
                require_match = self.strict_attribution or (self.expected_prompt_sha256 is not None)
                if require_match:
                    if not self.matched_root_turn_id or (ev_rtid and ev_rtid != self.matched_root_turn_id):
                        return None
                elif not self.saw_turn_activity:
                    return None
                return {
                    "outcome": "error",
                    "root_turn_id": ev_rtid or self.matched_root_turn_id,
                    "error": str(payload.get("message") or payload),
                }

        return None


# ---------------------------------------------------------------------------
# Transport 1 (Default): Codex Desktop UI (`codex queue` + kqueue rollout stream)
# ---------------------------------------------------------------------------


def _read_latest_service_tier_before_offset(rollout_file: Path | None, end_offset: int) -> str | None:
    """Scan prior rollout bytes up to end_offset to find the latest applied service_tier."""
    if rollout_file is None or not rollout_file.is_file() or end_offset <= 0:
        return None
    latest_tier: str | None = None
    try:
        with rollout_file.open("rb") as fh:
            prefix_bytes = fh.read(end_offset)
    except OSError:
        return None
    for raw_b in prefix_bytes.split(b"\n"):
        if not raw_b:
            continue
        if b"thread_settings_applied" not in raw_b and b"service_tier" not in raw_b:
            continue
        try:
            ev = json.loads(raw_b.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if ev.get("type") == "event_msg" and payload.get("type") == "thread_settings_applied":
            tset = payload.get("thread_settings")
            if isinstance(tset, dict) and tset.get("service_tier") is not None:
                latest_tier = str(tset.get("service_tier"))
    return latest_tier


def run_desktop_transport(
    executable: str,
    cwd: Path,
    prompt_text: str | None,
    args: argparse.Namespace,
    opts: ParsedCodexOptions,
    raw_log: IO[str] | None,
    term_flag: dict[str, int | None],
    *,
    attach_only: bool = False,
    initial_offset: int | None = None,
    expected_prompt_sha256: str | None = None,
    initial_matched_root_turn_id: str | None = None,
    worktree_boundary: WorktreeBoundary | None = None,
    strict_attribution: bool = False,
    policy_violation_observed: bool = False,
    on_state_update: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    def _emit_state(updates: dict[str, Any]) -> None:
        if on_state_update is not None:
            on_state_update(updates)

    session_id = normalize_session_id(args.session_id)
    if session_id is None and opts.use_last_session:
        rec = lookup_thread_record(latest_for_cwd=cwd)
        if rec is None:
            progress(f"error: no previous thread found for cwd '{cwd}' (--last does not fall back globally)")
            return 2
        session_id = rec.thread_id

    if attach_only and not session_id:
        progress("error: attach_only requires a recorded session_id")
        return 2

    rollout_hint: str | None = None
    is_new_thread = session_id is None

    if is_new_thread:
        assert prompt_text is not None
        try:
            thread_id, rollout_hint = seed_or_upgrade_desktop_thread(
                executable=executable,
                cwd=cwd,
                thread_id=None,
                opts=opts,
                title=args.title,
                prompt=prompt_text,
                mode=args.mode,
                show_stderr=args.show_stderr,
                raw_log=raw_log,
            )
        except PolicyViolationError as exc:
            progress(f"error (policy violation): {exc}")
            return 2
        except Exception as exc:
            progress(f"error seeding Desktop thread: {exc}")
            return 1
    else:
        assert session_id is not None
        rec = lookup_thread_record(session_id, id_only=(worktree_boundary is not None))
        thread_id = rec.thread_id if rec else session_id
        rollout_hint = rec.rollout_path if rec else None
        locked = is_thread_locked(thread_id)

        explicit_readonly_request = args.mode == "review" or (
            opts.sandbox_explicit and opts.sandbox == "read-only"
        )
        if not attach_only:
            assert prompt_text is not None
            if explicit_readonly_request and locked:
                progress(
                    f"error: refusing read-only request against already-open thread {thread_id} "
                    "because read-only sandbox cannot be enforced before enqueueing on a locked thread. "
                    "Omit --session-id to create a fresh read-only thread."
                )
                return 2
            if rec and (
                rec.model != PINNED_MODEL
                or rec.reasoning_effort != PINNED_EFFORT
            ):
                if locked:
                    progress(
                        f"error: thread {thread_id} is open in Codex Desktop with "
                        f"model='{rec.model}' effort='{rec.reasoning_effort}', violating "
                        f"'{PINNED_MODEL}' + '{PINNED_EFFORT}' policy. Switch it in Codex Desktop "
                        "or omit --session-id to create a compliant thread."
                    )
                    return 2
                progress(
                    f"upgrading unlocked thread {thread_id} from "
                    f"{rec.model}/{rec.reasoning_effort} to {PINNED_MODEL}/{PINNED_EFFORT}"
                )
                try:
                    thread_id, rollout_hint = seed_or_upgrade_desktop_thread(
                        executable=executable,
                        cwd=cwd,
                        thread_id=thread_id,
                        opts=opts,
                        title=args.title,
                        prompt=prompt_text,
                        mode=args.mode,
                        show_stderr=args.show_stderr,
                        raw_log=raw_log,
                    )
                except PolicyViolationError as exc:
                    progress(f"error (policy violation): {exc}")
                    return 2
                except Exception as exc:
                    progress(f"error upgrading thread {thread_id}: {exc}")
                    return 1
            elif not locked and (opts.sandbox_explicit or args.title or args.mode == "review"):
                try:
                    thread_id, rollout_hint = seed_or_upgrade_desktop_thread(
                        executable=executable,
                        cwd=cwd,
                        thread_id=thread_id,
                        opts=opts,
                        title=args.title,
                        prompt=prompt_text,
                        mode=args.mode,
                        show_stderr=args.show_stderr,
                        raw_log=raw_log,
                    )
                except PolicyViolationError as exc:
                    progress(f"error (policy violation): {exc}")
                    return 2
                except Exception as exc:
                    if args.mode == "review":
                        progress(f"error: failed to enforce read-only sandbox for review thread {thread_id}: {exc}")
                        return 2
                    progress(f"warn: pre-resume sync skipped for {thread_id}: {exc}")

    write_session_id(args.session_file, thread_id)
    deep_link = f"codex://threads/{thread_id}"

    # Ensure Codex Desktop has claimed the thread (or fail-closed / fall back to app-server).
    claimed = (
        is_thread_locked_by_desktop(thread_id)
        if args.require_desktop
        else is_thread_locked(thread_id)
    )
    if not claimed and not args.no_open:
        hot_ok = hot_open_in_codex_desktop(
            thread_id,
            foreground=args.foreground,
            lock_timeout=args.desktop_lock_timeout,
        )
        claimed = (
            is_thread_locked_by_desktop(thread_id)
            if args.require_desktop
            else hot_ok
        )
    elif claimed and args.foreground and not args.no_open and sys.platform == "darwin":
        subprocess.run(["open", deep_link], capture_output=True, text=True, timeout=10, check=False)

    if not claimed:
        if attach_only:
            progress(
                f"warn: Codex Desktop lock is not held for {thread_id}; "
                "continuing to read rollout file directly in attach mode"
            )
        elif args.require_desktop:
            progress(
                f"error: Codex Desktop did not claim {thread_id} within {args.desktop_lock_timeout:g}s "
                f"and --require-desktop is set (refusing headless fallback; {deep_link})"
            )
            _emit_state({"thread_id": thread_id, "phase": "failed", "disposition": "desktop_unclaimed"})
            return 1
        else:
            assert prompt_text is not None
            progress(
                f"Codex Desktop did not claim {thread_id} within {args.desktop_lock_timeout:g}s; "
                f"falling back to app-server (thread remains visible at {deep_link})"
            )
            return run_app_server_transport(
                executable=executable,
                cwd=cwd,
                prompt_text=prompt_text,
                args=args,
                opts=opts,
                raw_log=raw_log,
                term_flag=term_flag,
                existing_thread_id=thread_id,
                on_state_update=on_state_update,
            )

    rollout_file = find_rollout_path(thread_id, rollout_hint)
    if initial_offset is not None:
        read_offset = max(0, int(initial_offset))
    else:
        read_offset = rollout_file.stat().st_size if (rollout_file and rollout_file.is_file()) else 0

    prior_service_tier = _read_latest_service_tier_before_offset(rollout_file, read_offset)
    if not attach_only and prior_service_tier is not None and prior_service_tier != PINNED_SERVICE_TIER:
        progress(
            f"error (policy violation): existing thread {thread_id} has active service_tier="
            f"'{prior_service_tier}' (must be '{PINNED_SERVICE_TIER}')."
        )
        return 2

    if not attach_only and strict_attribution and count_pending_queued_items(thread_id) > 0:
        progress(
            f"error: thread {thread_id} already has pending queued items; refusing ambiguous "
            "Lane D dispatch until existing queued work completes."
        )
        return 2

    eff_prompt_sha = expected_prompt_sha256
    prompt_prefix: str | None = None
    if eff_prompt_sha is None and prompt_text is not None:
        eff_prompt_sha, prompt_prefix = normalize_prompt_fingerprint(prompt_text)

    # Persist pending dispatch metadata BEFORE queueing so attach/recovery never loses state.
    if not attach_only:
        _emit_state(
            {
                "thread_id": thread_id,
                "rollout_path": str(rollout_file) if rollout_file else rollout_hint,
                "dispatch_offset": read_offset,
                "expected_prompt_sha256": eff_prompt_sha,
                "expected_prompt_prefix": prompt_prefix,
                "matched_root_turn_id": None,
                "policy_violation_observed": False,
                "phase": "queued",
                "disposition": None,
            }
        )

    # Set up kqueue BEFORE invoking `codex queue` so fast turns cannot race past registration.
    use_kqueue = hasattr(select, "kqueue")
    kq = select.kqueue() if use_kqueue else None
    watched_fds: dict[Path, int] = {}

    def _watch_path(p: Path) -> None:
        if not use_kqueue or kq is None or p in watched_fds or not p.exists():
            return
        try:
            fd = os.open(str(p), os.O_RDONLY)
        except OSError:
            return
        watched_fds[p] = fd
        ev = select.kevent(
            fd,
            filter=select.KQ_FILTER_VNODE,
            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
            fflags=(
                select.KQ_NOTE_WRITE
                | select.KQ_NOTE_EXTEND
                | select.KQ_NOTE_RENAME
                | select.KQ_NOTE_ATTRIB
            ),
        )
        kq.control([ev], 0, 0)

    try:
        _watch_path(codex_home_dir())
        today_sessions = codex_home_dir() / "sessions" / time.strftime("%Y/%m/%d")
        if today_sessions.is_dir():
            _watch_path(today_sessions)
        if rollout_file is not None:
            _watch_path(rollout_file.parent)
            _watch_path(rollout_file)

        if not attach_only:
            assert prompt_text is not None
            queue_cmd = [
                executable,
                "queue",
                "--thread",
                thread_id,
                "--message",
                prompt_text,
                "-C",
                str(cwd),
                "--resume",
            ]
            q_res = subprocess.run(
                queue_cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            if q_res.returncode != 0:
                err_detail = (q_res.stderr or q_res.stdout or "").strip()
                progress(f"error queueing to Desktop thread {thread_id}: {err_detail}")
                _emit_state({"phase": "failed", "disposition": "queue_error"})
                return 1
            progress(f"session={thread_id} deep_link={deep_link} (dispatched to Codex Desktop)")
        else:
            progress(
                f"session={thread_id} deep_link={deep_link} "
                f"(attached from offset={read_offset}; no new prompt queued)"
            )

        started_at = time.monotonic()
        last_event_at = started_at
        last_heartbeat_at = started_at
        reopen_nudged = False
        stale_warned = False

        require_ro = args.mode == "review" or (opts.sandbox_explicit and opts.sandbox == "read-only")
        tracker = DesktopTurnTracker(
            expected_prompt_sha256=eff_prompt_sha,
            initial_matched_root_turn_id=initial_matched_root_turn_id,
            worktree_boundary=worktree_boundary,
            strict_attribution=strict_attribution,
            require_readonly=require_ro,
            initial_service_tier=prior_service_tier,
        )
        persisted_turn_id = initial_matched_root_turn_id

        while True:
            now = time.monotonic()
            if term_flag["sig"] is not None:
                sig_name = signal.Signals(term_flag["sig"]).name
                progress(
                    f"received {sig_name}; detached watcher (session remains active in Desktop: {deep_link})"
                )
                _emit_state({"phase": "detached", "disposition": f"signal_{sig_name}"})
                return 128 + int(term_flag["sig"])

            if args.hard_timeout > 0 and now - started_at >= args.hard_timeout:
                progress(
                    f"hard timeout after {args.hard_timeout:g}s (inspect or stop in Desktop: {deep_link})"
                )
                _emit_state({"phase": "timed_out", "disposition": "watch_hard_timeout"})
                return 124

            if rollout_file is None or not rollout_file.is_file():
                discovered = find_rollout_path(thread_id, rollout_hint)
                if discovered is not None and discovered.is_file():
                    rollout_file = discovered
                    _watch_path(rollout_file.parent)
                    _watch_path(rollout_file)
                    _emit_state({"rollout_path": str(rollout_file)})

            progressed = False
            if rollout_file is not None and rollout_file.is_file():
                _watch_path(rollout_file)
                try:
                    with rollout_file.open("rb") as fh:
                        fh.seek(read_offset)
                        chunk = fh.read()
                except OSError:
                    chunk = b""

                if chunk:
                    last_nl = chunk.rfind(b"\n")
                    if last_nl != -1:
                        complete_bytes = chunk[: last_nl + 1]
                        chunk_start_offset = read_offset
                        read_offset += len(complete_bytes)
                        progressed = True
                        last_event_at = time.monotonic()

                        line_cursor = chunk_start_offset
                        for raw_line_bytes in complete_bytes.split(b"\n")[:-1]:
                            line_cursor += len(raw_line_bytes) + 1
                            raw_line = raw_line_bytes.decode("utf-8", errors="replace")
                            if raw_log is not None:
                                raw_log.write(raw_line + "\n")
                                raw_log.flush()
                            stripped = raw_line.strip()
                            if not stripped:
                                continue
                            try:
                                ev = json.loads(stripped)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(ev, dict):
                                continue

                            res = tracker.feed_event(ev, deep_link=deep_link, emit_progress=progress)
                            if tracker.matched_root_turn_id and tracker.matched_root_turn_id != persisted_turn_id:
                                persisted_turn_id = tracker.matched_root_turn_id
                                _emit_state(
                                    {
                                        "matched_root_turn_id": persisted_turn_id,
                                        "phase": "running",
                                    }
                                )

                            if res is None:
                                continue

                            outcome = res["outcome"]
                            if outcome == "policy_violation":
                                if policy_violation_observed:
                                    progress(
                                        f"ignoring repeat policy_violation while waiting for turn termination: {res['error']}"
                                    )
                                    continue
                                progress(f"error: {res['error']}")
                                _emit_state(
                                    {
                                        "matched_root_turn_id": tracker.matched_root_turn_id or persisted_turn_id,
                                        "dispatch_offset": line_cursor,
                                        "policy_violation_observed": True,
                                        "phase": "policy_violation",
                                        "disposition": "policy_violation_live_writer",
                                    }
                                )
                                return 2
                            if outcome == "ambiguous":
                                progress(f"error (ambiguous turn attribution): {res['error']}")
                                _emit_state(
                                    {
                                        "phase": "ambiguous",
                                        "disposition": "unattributed_completion",
                                    }
                                )
                                return 1
                            if outcome == "completed":
                                final_text = str(res.get("final_text") or "")
                                if policy_violation_observed:
                                    progress(
                                        f"observed termination of previously policy-violating turn "
                                        f"(session={thread_id}); marking failed without verifying"
                                    )
                                    _emit_state(
                                        {
                                            "matched_root_turn_id": res.get("root_turn_id") or persisted_turn_id,
                                            "phase": "failed",
                                            "disposition": "policy_violation_terminated",
                                        }
                                    )
                                    return 2
                                if final_text:
                                    print(final_text, flush=True)
                                write_last_message(args.output_last_message, final_text)
                                dur_ms = res.get("duration_ms")
                                dur_str = f" duration={dur_ms / 1000.0:.1f}s" if isinstance(dur_ms, (int, float)) else ""
                                progress(
                                    f"turn completed session={thread_id} deep_link={deep_link}"
                                    f"{dur_str} in_tokens={tracker.in_tokens} out_tokens={tracker.out_tokens}"
                                )
                                _emit_state(
                                    {
                                        "matched_root_turn_id": res.get("root_turn_id") or persisted_turn_id,
                                        "phase": "completed",
                                        "disposition": "completed",
                                    }
                                )
                                return 0
                            if outcome == "aborted":
                                final_text = str(res.get("final_text") or "")
                                if final_text:
                                    write_last_message(args.output_last_message, final_text)
                                progress(
                                    f"turn aborted in Codex Desktop (reason={res.get('reason')}) "
                                    f"session={thread_id} deep_link={deep_link}"
                                )
                                _emit_state(
                                    {
                                        "matched_root_turn_id": res.get("root_turn_id") or persisted_turn_id,
                                        "phase": "failed" if policy_violation_observed else "aborted",
                                        "disposition": (
                                            "policy_violation_stopped"
                                            if policy_violation_observed
                                            else "desktop_ui_stop"
                                        ),
                                    }
                                )
                                return 2 if policy_violation_observed else 130
                            if outcome == "error":
                                progress(f"error in Desktop turn: {res.get('error')}")
                                _emit_state(
                                    {
                                        "matched_root_turn_id": res.get("root_turn_id") or persisted_turn_id,
                                        "phase": "failed",
                                        "disposition": "desktop_turn_error",
                                    }
                                )
                                return 1

            # Detect unconsumed queue item if Desktop had a stale lock or did not focus the thread yet.
            if not attach_only and not tracker.saw_turn_activity:
                elapsed = now - started_at
                if elapsed >= 6.0 and not reopen_nudged and not args.no_open and sys.platform == "darwin":
                    if count_pending_queued_items(thread_id) > 0:
                        reopen_nudged = True
                        subprocess.run(
                            ["open", "-g", deep_link],
                            capture_output=True,
                            text=True,
                            timeout=10,
                            check=False,
                        )
                elif elapsed >= 15.0 and not stale_warned:
                    if count_pending_queued_items(thread_id) > 0:
                        stale_warned = True
                        progress(
                            f"warn: queued message not yet picked up by Codex Desktop; "
                            f"open {deep_link} in Codex Desktop if the app is paused"
                        )

            if not progressed:
                if (
                    args.idle_seconds > 0
                    and now - last_event_at >= args.idle_seconds
                    and now - last_heartbeat_at >= args.idle_seconds
                ):
                    progress(
                        f"waiting on Desktop thread {thread_id} ({deep_link}); "
                        f"idle {int(now - last_event_at)}s"
                    )
                    last_heartbeat_at = now

                wait_slice = 1.0
                if args.hard_timeout > 0:
                    wait_slice = min(wait_slice, max(0.05, args.hard_timeout - (now - started_at)))
                if use_kqueue and kq is not None:
                    kq.control(None, 4, wait_slice)
                else:
                    time.sleep(wait_slice)
    except KeyboardInterrupt:
        progress(f"interrupted watcher locally (session may remain active in Desktop: {deep_link})")
        _emit_state({"phase": "detached", "disposition": "local_sigint"})
        return 130
    finally:
        if kq is not None:
            kq.close()
        for fd in watched_fds.values():
            try:
                os.close(fd)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Transport 2: Direct App-Server (`codex app-server --stdio`)
# ---------------------------------------------------------------------------


def run_app_server_transport(
    executable: str,
    cwd: Path,
    prompt_text: str,
    args: argparse.Namespace,
    opts: ParsedCodexOptions,
    raw_log: IO[str] | None,
    term_flag: dict[str, int | None],
    existing_thread_id: str | None = None,
    on_state_update: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    def _emit_state(updates: dict[str, Any]) -> None:
        if on_state_update is not None:
            on_state_update(updates)

    target_tid = existing_thread_id or normalize_session_id(args.session_id)
    if target_tid is None and opts.use_last_session:
        rec = lookup_thread_record(latest_for_cwd=cwd)
        if rec is None:
            progress(f"error: no previous thread found for cwd '{cwd}' (--last does not fall back globally)")
            return 2
        target_tid = rec.thread_id

    started_at = time.monotonic()
    hard_deadline = (started_at + args.hard_timeout) if args.hard_timeout > 0 else None

    proc, stderr_lines, stderr_thread = _spawn_app_server(executable, cwd, opts, args.show_stderr)
    out_queue: queue.Queue[tuple[str, str | None]] = queue.Queue()
    assert proc.stdout is not None
    reader = threading.Thread(
        target=enqueue_lines,
        args=(proc.stdout, "stdout", out_queue),
        daemon=True,
    )
    reader.start()

    state: dict[str, Any] = {
        "thread_id": target_tid,
        "active_turn_id": None,
        "turn_done": False,
        "turn_status": "failed",
        "turn_error": "",
        "early_completions": {},
        "messages_by_turn": {},
        "deltas_by_turn": {},
        "unscoped_messages": [],
        "unscoped_deltas": {},
        "in_tokens": None,
        "out_tokens": None,
    }

    def _apply_turn_completed(turn: dict[str, Any]) -> None:
        state["turn_status"] = str(turn.get("status") or "completed")
        err_obj = turn.get("error")
        if isinstance(err_obj, dict):
            state["turn_error"] = str(err_obj.get("message") or "")
        state["turn_done"] = True

    def _on_notify(method: str, params: dict[str, Any]) -> None:
        ev_thread = str(params.get("threadId") or "")
        if ev_thread and state["thread_id"] and ev_thread != state["thread_id"]:
            return
        if method == "thread/started":
            tobj = params.get("thread")
            if isinstance(tobj, dict) and tobj.get("id"):
                state["thread_id"] = str(tobj["id"])
        elif method == "thread/tokenUsage/updated":
            tu = params.get("tokenUsage")
            if isinstance(tu, dict):
                last_u = tu.get("last")
                if isinstance(last_u, dict):
                    state["in_tokens"] = last_u.get("inputTokens")
                    state["out_tokens"] = last_u.get("outputTokens")
        elif method == "item/agentMessage/delta":
            iid = str(params.get("itemId") or "")
            delta = str(params.get("delta") or "")
            ev_tid = str(params.get("turnId") or "")
            if iid and delta:
                if ev_tid:
                    state["deltas_by_turn"].setdefault(ev_tid, {}).setdefault(iid, []).append(delta)
                else:
                    state["unscoped_deltas"].setdefault(iid, []).append(delta)
        elif method in ("item/started", "item/completed"):
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            item_thread = str(item.get("threadId") or ev_thread or "")
            if item_thread and state["thread_id"] and item_thread != state["thread_id"]:
                return
            itype = item.get("type")
            ev_tid = str(params.get("turnId") or item.get("turnId") or "")
            if itype == "commandExecution":
                cmd_str = compact(str(item.get("command", "")))
                if method == "item/started":
                    progress(f"cmd start: {cmd_str}")
                else:
                    progress(f"cmd exit={item.get('exitCode')}: {cmd_str}")
            elif itype == "agentMessage" and method == "item/completed":
                txt = str(item.get("text") or "").strip()
                if txt:
                    if ev_tid:
                        state["messages_by_turn"].setdefault(ev_tid, []).append(txt)
                    else:
                        state["unscoped_messages"].append(txt)
        elif method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            t_thread = str(ev_thread or turn.get("threadId") or "")
            if t_thread and state["thread_id"] and t_thread != state["thread_id"]:
                return
            tid_turn = str(turn.get("id") or "")
            if not tid_turn:
                return
            if state["active_turn_id"] is None:
                state["early_completions"][tid_turn] = turn
                return
            if tid_turn == state["active_turn_id"]:
                _apply_turn_completed(turn)

    try:
        tid, rpath_as, next_req_id = _app_server_open_or_seed_thread(
            proc=proc,
            raw_log=raw_log,
            cwd=cwd,
            thread_id=target_tid,
            opts=opts,
            title=args.title,
            prompt=prompt_text,
            mode=args.mode,
            approval_override="never",
            notification_hook=_on_notify,
            deadline=hard_deadline,
            out_queue=out_queue,
        )
        state["thread_id"] = tid
        write_session_id(args.session_file, tid)
        prompt_sha, prompt_prefix = normalize_prompt_fingerprint(prompt_text)
        rfile_as = find_rollout_path(tid, rpath_as)
        dispatch_offset = rfile_as.stat().st_size if (rfile_as and rfile_as.is_file()) else 0
        _emit_state(
            {
                "thread_id": tid,
                "rollout_path": str(rfile_as) if rfile_as else rpath_as,
                "dispatch_offset": dispatch_offset,
                "expected_prompt_sha256": prompt_sha,
                "expected_prompt_prefix": prompt_prefix,
                "matched_root_turn_id": None,
                "phase": "running",
                "disposition": None,
            }
        )
        deep_link = f"codex://threads/{tid}"
        progress(f"session={tid} deep_link={deep_link} (app-server)")

        turn_params: dict[str, Any] = {
            "threadId": tid,
            "input": [{"type": "text", "text": prompt_text}],
            "cwd": str(cwd),
            "approvalPolicy": "never",
            "sandboxPolicy": build_turn_sandbox_policy(opts, cwd),
            "model": PINNED_MODEL,
            "effort": PINNED_EFFORT,
            "serviceTier": PINNED_SERVICE_TIER,
        }
        _rpc_send(proc, raw_log, {"id": next_req_id, "method": "turn/start", "params": turn_params})
        progress("turn started")

        last_event_at = time.monotonic()
        last_heartbeat_at = last_event_at

        while not state["turn_done"]:
            now = time.monotonic()
            if term_flag["sig"] is not None:
                sig_name = signal.Signals(term_flag["sig"]).name
                progress(f"received {sig_name}; terminating app-server")
                terminate_process_group(proc)
                _emit_state({"phase": "aborted", "disposition": f"app_server_signal_{sig_name}_terminated"})
                return 128 + int(term_flag["sig"])
            if hard_deadline is not None and now >= hard_deadline:
                progress(f"hard timeout after {args.hard_timeout:g}s")
                terminate_process_group(proc)
                _emit_state({"phase": "aborted", "disposition": "app_server_timeout_terminated"})
                return 124

            try:
                wait_q = 1.0
                if hard_deadline is not None:
                    wait_q = min(wait_q, max(0.05, hard_deadline - now))
                _, line = out_queue.get(timeout=wait_q)
            except queue.Empty:
                if (
                    args.idle_seconds > 0
                    and now - last_event_at >= args.idle_seconds
                    and now - last_heartbeat_at >= args.idle_seconds
                ):
                    progress(f"waiting; no RPC event for {int(now - last_event_at)}s")
                    last_heartbeat_at = now
                continue

            if line is None:
                break

            last_event_at = time.monotonic()
            if raw_log is not None:
                raw_log.write(line)
                raw_log.flush()
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            if "id" in msg and "method" in msg:
                _respond_server_request(proc, raw_log, msg["id"], str(msg["method"]))
                continue
            if msg.get("id") == next_req_id:
                if msg.get("error") is not None:
                    progress(f"turn/start error: {msg['error']}")
                    _emit_state({"phase": "failed", "disposition": "app_server_turn_start_error"})
                    return 1
                res = msg.get("result") if isinstance(msg.get("result"), dict) else {}
                tobj = res.get("turn") if isinstance(res.get("turn"), dict) else {}
                if tobj.get("id"):
                    ack_tid = str(tobj["id"])
                    state["active_turn_id"] = ack_tid
                    _emit_state({"matched_root_turn_id": ack_tid})
                    if ack_tid in state["early_completions"]:
                        _apply_turn_completed(state["early_completions"][ack_tid])
                if tobj.get("status") in ("completed", "failed", "interrupted"):
                    state["turn_status"] = str(tobj["status"])
                    state["turn_done"] = True
                continue
            if "method" in msg:
                params = msg.get("params")
                _on_notify(str(msg["method"]), params if isinstance(params, dict) else {})
    except PolicyViolationError as exc:
        progress(f"error (policy violation): {exc}")
        terminate_process_group(proc)
        _emit_state({"phase": "failed", "disposition": "policy_violation"})
        return 2
    except TimeoutError:
        progress(f"hard timeout after {args.hard_timeout:g}s during app-server handshake")
        terminate_process_group(proc)
        _emit_state({"phase": "aborted", "disposition": "app_server_handshake_timeout_terminated"})
        return 124
    except Exception as exc:
        err_tail = "".join(stderr_lines[-10:]).strip()
        progress(f"app-server error: {exc}" + (f" | {err_tail}" if err_tail else ""))
        _emit_state({"phase": "failed", "disposition": "app_server_error"})
        return 1
    finally:
        _close_app_server_cleanly(proc, stderr_thread)

    final_msg = ""
    active_tid = state.get("active_turn_id")
    scoped_msgs = state["messages_by_turn"].get(active_tid, []) if active_tid else []
    scoped_deltas = state["deltas_by_turn"].get(active_tid, {}) if active_tid else {}
    if scoped_msgs:
        final_msg = scoped_msgs[-1]
    elif scoped_deltas:
        last_iid = next(reversed(scoped_deltas))
        final_msg = "".join(scoped_deltas[last_iid]).strip()
    elif state["unscoped_messages"]:
        final_msg = state["unscoped_messages"][-1]
    elif state["unscoped_deltas"]:
        last_iid = next(reversed(state["unscoped_deltas"]))
        final_msg = "".join(state["unscoped_deltas"][last_iid]).strip()

    if final_msg:
        print(final_msg, flush=True)
    write_last_message(args.output_last_message, final_msg)

    tid_final = state["thread_id"]
    if state["turn_status"] == "completed":
        progress(
            f"turn completed session={tid_final} deep_link=codex://threads/{tid_final} "
            f"in_tokens={state['in_tokens']} out_tokens={state['out_tokens']}"
        )
        _emit_state(
            {
                "matched_root_turn_id": state["active_turn_id"],
                "phase": "completed",
                "disposition": "completed",
            }
        )
        return 0

    progress(
        f"turn {state['turn_status']}: {state['turn_error'] or 'app-server exited before completion'}"
    )
    _emit_state(
        {
            "matched_root_turn_id": state["active_turn_id"],
            "phase": "aborted" if state["turn_status"] == "interrupted" else "failed",
            "disposition": f"app_server_{state['turn_status']}",
        }
    )
    return 130 if state["turn_status"] == "interrupted" else 1


# ---------------------------------------------------------------------------
# Transport 3: Legacy Headless CLI (`codex exec --json`)
# ---------------------------------------------------------------------------


def has_explicit_model_or_key(codex_args: list[str], key: str) -> bool:
    for idx, token in enumerate(codex_args):
        if key == "model" and (token in ("-m", "--model") or token.startswith("--model=")):
            return True
        if token in ("-c", "--config") and idx + 1 < len(codex_args):
            if codex_args[idx + 1].split("=", 1)[0].strip() == key:
                return True
        if token.startswith("--config="):
            cfg = token.split("=", 1)[1]
            if cfg.split("=", 1)[0].strip() == key:
                return True
    return False


def build_exec_command(
    executable: str,
    args: argparse.Namespace,
    has_prompt: bool,
) -> list[str]:
    cmd = [executable, "exec"]
    if args.mode == "review":
        cmd.append("review")
    elif args.mode == "resume":
        cmd.append("resume")

    for key, val in DEFAULT_PINNED_CONFIG:
        if not has_explicit_model_or_key(args.codex_args, key):
            cmd.extend(["-c", f"{key}={val}"])

    if args.mode == "review":
        cmd.extend(["-c", 'sandbox_mode="read-only"'])

    cmd.extend(args.codex_args)
    cmd.append("--json")

    if args.output_last_message is not None:
        out_path = args.output_last_message.expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cmd.extend(["-o", str(out_path)])

    sid = normalize_session_id(args.session_id)
    if args.mode == "resume" and sid:
        cmd.append(sid)

    if has_prompt:
        cmd.append("-")

    return cmd


def handle_exec_event(
    event: dict[str, Any],
    state: dict[str, Any],
    session_file: Path | None,
) -> None:
    etype = event.get("type")

    if etype == "thread.started":
        tid = event.get("thread_id")
        state["thread_id"] = tid
        progress(f"session={tid}")
        write_session_id(session_file, str(tid) if tid else None)
        return

    if etype == "turn.started":
        progress("turn started")
        return

    if etype in ("item.started", "item.completed"):
        item = event.get("item") or {}
        itype = item.get("type")

        if itype == "command_execution":
            cmd_str = compact(str(item.get("command", "")))
            if etype == "item.started":
                progress(f"cmd start: {cmd_str}")
            else:
                progress(f"cmd exit={item.get('exit_code')}: {cmd_str}")
            return

        if itype == "file_change" and etype == "item.completed":
            changes = item.get("changes") or []
            paths = [str(c.get("path", "?")) for c in changes if isinstance(c, dict)]
            progress(f"files changed ({len(paths)}): {', '.join(paths[:8])}")
            return

        if itype == "mcp_tool_call":
            server = item.get("server", "?")
            tool = item.get("tool", "?")
            if etype == "item.started":
                progress(f"mcp start: {server}.{tool}")
            else:
                progress(f"mcp {item.get('status', 'done')}: {server}.{tool}")
            return

        if itype == "agent_message" and etype == "item.completed":
            text = item.get("text", "")
            if text:
                print(text, flush=True)
                state["saw_message"] = True
            return

        if itype == "error" and etype == "item.completed":
            progress(f"warn: {item.get('message', '')}")
            return
        return

    if etype == "turn.completed":
        state["turn_completed"] = True
        usage = event.get("usage") or {}
        progress(
            f"turn completed session={state.get('thread_id')} "
            f"in_tokens={usage.get('input_tokens')} out_tokens={usage.get('output_tokens')}"
        )
        return

    if etype == "error":
        state["turn_failed"] = True
        progress(f"error: {event.get('message', '')}")
        return

    if etype == "turn.failed":
        state["turn_failed"] = True
        err = event.get("error") or {}
        msg = err.get("message") if isinstance(err, dict) else str(err)
        progress(f"turn failed: {msg}")
        return


def run_exec_transport(
    executable: str,
    cwd: Path,
    prompt_text: str | None,
    args: argparse.Namespace,
    raw_log: IO[str] | None,
    term_flag: dict[str, int | None],
) -> int:
    command = build_exec_command(executable, args, has_prompt=prompt_text is not None)
    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdin=subprocess.PIPE if prompt_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    if prompt_text is not None:
        assert process.stdin is not None
        try:
            process.stdin.write(prompt_text)
            if not prompt_text.endswith("\n"):
                process.stdin.write("\n")
        except BrokenPipeError:
            pass
        finally:
            process.stdin.close()

    assert process.stdout is not None
    assert process.stderr is not None

    out_queue: queue.Queue[tuple[str, str | None]] = queue.Queue()
    readers = [
        threading.Thread(target=enqueue_lines, args=(process.stdout, "stdout", out_queue), daemon=True),
        threading.Thread(target=enqueue_lines, args=(process.stderr, "stderr", out_queue), daemon=True),
    ]
    for reader in readers:
        reader.start()

    started_at = time.monotonic()
    last_event_at = started_at
    last_heartbeat_at = started_at
    suppressed_stderr = 0
    state: dict[str, Any] = {
        "thread_id": None,
        "turn_completed": False,
        "turn_failed": False,
        "saw_message": False,
    }

    open_streams = len(readers)
    try:
        while open_streams:
            now = time.monotonic()
            if term_flag["sig"] is not None:
                sig_name = signal.Signals(term_flag["sig"]).name
                progress(f"received {sig_name}; terminating Codex process group")
                terminate_process_group(process)
                return 128 + int(term_flag["sig"])
            if args.hard_timeout > 0 and now - started_at >= args.hard_timeout:
                progress(f"hard timeout after {args.hard_timeout:g}s")
                terminate_process_group(process)
                return 124

            try:
                source, line = out_queue.get(timeout=1.0)
            except queue.Empty:
                if (
                    args.idle_seconds > 0
                    and now - last_event_at >= args.idle_seconds
                    and now - last_heartbeat_at >= args.idle_seconds
                ):
                    progress(f"waiting; no JSONL event for {int(now - last_event_at)}s")
                    last_heartbeat_at = now
                continue

            if line is None:
                open_streams -= 1
                continue

            if source == "stderr":
                suppressed_stderr += 1
                if args.show_stderr:
                    print(f"[codex stderr] {line.rstrip()}", file=sys.stderr, flush=True)
                continue

            last_event_at = time.monotonic()
            if raw_log is not None:
                raw_log.write(line)
                raw_log.flush()

            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                progress("non-JSON stdout line ignored; pass --raw-log to inspect")
                continue

            handle_exec_event(parsed, state, args.session_file)
    finally:
        for reader in readers:
            reader.join(timeout=1.0)

    process.wait()
    rc = process.returncode
    if suppressed_stderr and not args.show_stderr and (rc != 0 or state["turn_failed"]):
        progress(
            f"suppressed {suppressed_stderr} stderr line(s); "
            "re-run with --show-stderr if diagnostics are needed"
        )
    if state["turn_failed"] and rc == 0:
        return 1
    if not state["turn_completed"] and rc == 0:
        progress("process exited 0 without turn.completed event")
        return 1
    return rc


def finalize_worktree_turn(
    job_path: Path,
    job: dict[str, Any],
    turn_rc: int,
    verify_cmds: list[str],
    verify_timeout: float,
    term_flag: dict[str, int | None] | None = None,
) -> int:
    """Common Lane D post-turn path: preserve non-zero results first, export patch, verify, check post-digest."""
    wt_path = Path(job["worktree_path"])
    base_oid = str(job["base_oid"])
    patch_path = Path(job["patch_path"])
    verify_log = Path(job["verify_log"])

    if turn_rc != 0:
        save_job_atomic(job_path, job)
        print_worktree_handoff(job, exported=None, verify_res=None)
        return turn_rc

    try:
        wt_cwd = resolve_worktree_cwd(wt_path, job.get("rel_subdir") or ".")
    except ValueError as exc:
        progress(f"error: {exc}")
        job["phase"] = "failed"
        job["disposition"] = "invalid_worktree_cwd"
        save_job_atomic(job_path, job)
        return 2

    try:
        exported = export_worktree_patch(wt_path, base_oid, patch_path)
    except Exception as exc:
        progress(f"error exporting worktree patch: {exc}")
        job["phase"] = "failed"
        job["disposition"] = "patch_export_error"
        save_job_atomic(job_path, job)
        print_worktree_handoff(job, exported=None, verify_res=None)
        return 1

    prev_verified_sha = job.get("verified_patch_sha256")
    job["patch_sha256"] = exported.sha256
    if prev_verified_sha and prev_verified_sha != exported.sha256:
        job["verified_patch_sha256"] = None
        job["verify_status"] = "invalidated_candidate_changed"

    effective_cmds = list(verify_cmds) if verify_cmds else list(job.get("verify_cmds") or [])
    if verify_cmds:
        if list(verify_cmds) != list(job.get("verify_cmds") or []):
            job["verified_patch_sha256"] = None
        job["verify_cmds"] = list(verify_cmds)

    if not effective_cmds:
        job["phase"] = "completed"
        job["verify_status"] = "unverified"
        job["verify_exit_code"] = None
        save_job_atomic(job_path, job)
        print_worktree_handoff(job, exported=exported, verify_res=None)
        return EXIT_DELIVERED_UNVERIFIED

    try:
        verify_res = run_external_verify_commands(
            commands=effective_cmds,
            worktree_cwd=wt_cwd,
            worktree_root=wt_path,
            log_path=verify_log,
            timeout_sec=verify_timeout,
            term_flag=term_flag,
        )
    except ValueError as exc:
        progress(f"error: {exc}")
        job["phase"] = "verify_failed"
        job["verify_status"] = "invalid_command"
        job["verified_patch_sha256"] = None
        save_job_atomic(job_path, job)
        return 2

    job["verify_exit_code"] = verify_res.exit_code
    if verify_res.interrupted:
        # The model turn is already idle; record verifier interruption as retryable verify_failed.
        job["phase"] = "verify_failed"
        job["disposition"] = verify_res.interrupt_reason or "verify_interrupted"
        job["verify_status"] = "interrupted"
        job["verified_patch_sha256"] = None
        save_job_atomic(job_path, job)
        print_worktree_handoff(job, exported=exported, verify_res=verify_res)
        return verify_res.exit_code
    if verify_res.timed_out:
        job["phase"] = "verify_failed"
        job["verify_status"] = "timeout"
        job["verified_patch_sha256"] = None
        save_job_atomic(job_path, job)
        print_worktree_handoff(job, exported=exported, verify_res=verify_res)
        return 124
    if not verify_res.passed:
        job["phase"] = "verify_failed"
        job["verify_status"] = "failed"
        job["verified_patch_sha256"] = None
        save_job_atomic(job_path, job)
        print_worktree_handoff(job, exported=exported, verify_res=verify_res)
        return EXIT_VERIFY_FAILED

    # Re-export after verification to guarantee the verifier did not mutate tracked/non-ignored files.
    try:
        post_exported = export_worktree_patch(wt_path, base_oid, patch_path)
    except Exception as exc:
        progress(f"error re-exporting worktree patch after verification: {exc}")
        job["phase"] = "verify_failed"
        job["verify_status"] = "post_export_error"
        job["verified_patch_sha256"] = None
        save_job_atomic(job_path, job)
        return EXIT_VERIFY_FAILED

    if term_flag is not None and term_flag.get("sig") is not None:
        sig_num = int(term_flag["sig"])
        sig_name = signal.Signals(sig_num).name
        job["phase"] = "verify_failed"
        job["disposition"] = f"signal_{sig_name}_during_post_export"
        job["verify_status"] = "interrupted"
        job["verified_patch_sha256"] = None
        save_job_atomic(job_path, job)
        print_worktree_handoff(job, exported=post_exported, verify_res=verify_res)
        return 128 + sig_num

    if post_exported.sha256 != exported.sha256:
        progress(
            "error: candidate patch digest changed during verification "
            f"({exported.sha256[:16]} -> {post_exported.sha256[:16]}); invalidating verification result"
        )
        job["patch_sha256"] = post_exported.sha256
        job["phase"] = "verify_failed"
        job["verify_status"] = "invalidated_modified_during_verify"
        job["verified_patch_sha256"] = None
        save_job_atomic(job_path, job)
        print_worktree_handoff(job, exported=post_exported, verify_res=verify_res)
        return EXIT_VERIFY_FAILED

    job["phase"] = "verified"
    job["verify_status"] = "passed"
    job["verified_patch_sha256"] = post_exported.sha256
    save_job_atomic(job_path, job)
    print_worktree_handoff(job, exported=post_exported, verify_res=verify_res)
    return 0


def run_lane_d(
    args: argparse.Namespace,
    opts: ParsedCodexOptions,
    prompt_text: str | None,
    cwd: Path,
    executable: str | None,
    raw_log: IO[str] | None,
    term_flag: dict[str, int | None],
) -> int:
    assert args.worktree_slug is not None
    slug = args.worktree_slug
    try:
        git_ctx = resolve_git_context(cwd)
    except ValueError as exc:
        print(f"codex_runner.py: {exc}", file=sys.stderr)
        return 2

    try:
        wt_path, _, job_path, lock_path = worktree_job_paths(git_ctx, slug, args.worktree_root)
    except ValueError as exc:
        print(f"codex_runner.py: {exc}", file=sys.stderr)
        return 2

    try:
        job_lock = JobLock(lock_path)
        job_lock.acquire()
    except RuntimeError as exc:
        print(f"codex_runner.py: {exc}", file=sys.stderr)
        return 2

    try:
        if args.mode == "exec":
            try:
                job, job_path = provision_worktree(git_ctx, slug, args.base_ref, args.worktree_root)
            except ValueError as exc:
                print(f"codex_runner.py: {exc}", file=sys.stderr)
                return 2
            except RuntimeError as exc:
                print(f"codex_runner.py: {exc}", file=sys.stderr)
                return 1
            if args.verify_cmd:
                job["verify_cmds"] = list(args.verify_cmd)
                save_job_atomic(job_path, job)
        else:
            try:
                job = load_job(job_path)
            except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
                print(f"codex_runner.py: {exc}", file=sys.stderr)
                return 2

            if Path(job["git_common_dir"]).resolve() != git_ctx.git_common_dir:
                print(
                    f"codex_runner.py: worktree '{slug}' belongs to a different git repo ({job['repo_root']})",
                    file=sys.stderr,
                )
                return 2
            if not Path(job["worktree_path"]).is_dir():
                print(
                    f"codex_runner.py: worktree directory missing for '{slug}': {job['worktree_path']}",
                    file=sys.stderr,
                )
                return 2

            recorded_tid = job.get("thread_id")
            explicit_sid = normalize_session_id(args.session_id)
            if explicit_sid and recorded_tid and explicit_sid != recorded_tid:
                print(
                    f"codex_runner.py: --session-id '{explicit_sid}' does not match "
                    f"worktree '{slug}' bound thread '{recorded_tid}'",
                    file=sys.stderr,
                )
                return 2

            if args.mode == "verify":
                if str(job.get("phase") or "") in ACTIVE_OR_UNCERTAIN_JOB_PHASES:
                    print(
                        f"codex_runner.py: refusing --mode verify while worktree '{slug}' "
                        f"is in phase '{job.get('phase')}'. Run --mode attach first.",
                        file=sys.stderr,
                    )
                    return 2
                effective_cmds = list(args.verify_cmd) if args.verify_cmd else list(job.get("verify_cmds") or [])
                if not effective_cmds:
                    print(
                        f"codex_runner.py: --mode verify requires --verify-cmd (none recorded for '{slug}')",
                        file=sys.stderr,
                    )
                    return 2
                return finalize_worktree_turn(
                    job_path=job_path,
                    job=job,
                    turn_rc=0,
                    verify_cmds=effective_cmds,
                    verify_timeout=args.verify_timeout,
                    term_flag=term_flag,
                )

            if args.mode == "resume":
                if not recorded_tid:
                    print(
                        f"codex_runner.py: worktree '{slug}' has no recorded thread UUID to resume",
                        file=sys.stderr,
                    )
                    return 2
                if str(job.get("phase") or "") not in TERMINAL_JOB_PHASES:
                    print(
                        f"codex_runner.py: refusing --mode resume while worktree '{slug}' "
                        f"is in non-terminal phase '{job.get('phase')}'. Run --mode attach first.",
                        file=sys.stderr,
                    )
                    return 2
                args.session_id = str(recorded_tid)
                job["verified_patch_sha256"] = None
                if args.verify_cmd:
                    job["verify_cmds"] = list(args.verify_cmd)
                save_job_atomic(job_path, job)

            if args.mode == "attach":
                if not recorded_tid:
                    print(
                        f"codex_runner.py: worktree '{slug}' has no recorded thread UUID to attach",
                        file=sys.stderr,
                    )
                    return 2
                args.session_id = str(recorded_tid)
                if args.verify_cmd:
                    job["verify_cmds"] = list(args.verify_cmd)
                    save_job_atomic(job_path, job)

        if executable is None:
            print(f"codex_runner.py: executable not found: {args.codex}", file=sys.stderr)
            return 127

        def _update_job(updates: dict[str, Any]) -> None:
            job.update(updates)
            save_job_atomic(job_path, job)

        try:
            wt_cwd = resolve_worktree_cwd(Path(job["worktree_path"]), job.get("rel_subdir") or ".")
        except ValueError as exc:
            print(f"codex_runner.py: {exc}", file=sys.stderr)
            return 2
        boundary = WorktreeBoundary(
            worktree_root=Path(job["worktree_path"]).resolve(),
            repo_root=Path(job["repo_root"]).resolve(),
            git_common_dir=Path(job["git_common_dir"]).resolve(),
        )

        transport = args.transport
        if transport == "desktop" and sys.platform != "darwin":
            if args.require_desktop:
                print("codex_runner.py: --require-desktop is only supported on macOS", file=sys.stderr)
                return 1
            transport = "app-server"

        if args.mode == "attach":
            if transport != "desktop":
                print("codex_runner.py: --mode attach requires --transport desktop", file=sys.stderr)
                return 2
            turn_rc = run_desktop_transport(
                executable=executable,
                cwd=wt_cwd,
                prompt_text=None,
                args=args,
                opts=opts,
                raw_log=raw_log,
                term_flag=term_flag,
                attach_only=True,
                initial_offset=int(job.get("dispatch_offset") or 0),
                expected_prompt_sha256=job.get("expected_prompt_sha256"),
                initial_matched_root_turn_id=job.get("matched_root_turn_id"),
                worktree_boundary=boundary,
                strict_attribution=True,
                policy_violation_observed=bool(job.get("policy_violation_observed")),
                on_state_update=_update_job,
            )
        elif transport == "desktop":
            assert prompt_text is not None
            turn_rc = run_desktop_transport(
                executable=executable,
                cwd=wt_cwd,
                prompt_text=prompt_text,
                args=args,
                opts=opts,
                raw_log=raw_log,
                term_flag=term_flag,
                attach_only=False,
                worktree_boundary=boundary,
                strict_attribution=True,
                on_state_update=_update_job,
            )
        else:
            assert prompt_text is not None
            turn_rc = run_app_server_transport(
                executable=executable,
                cwd=wt_cwd,
                prompt_text=prompt_text,
                args=args,
                opts=opts,
                raw_log=raw_log,
                term_flag=term_flag,
                existing_thread_id=job.get("thread_id"),
                on_state_update=_update_job,
            )

        return finalize_worktree_turn(
            job_path=job_path,
            job=job,
            turn_rc=turn_rc,
            verify_cmds=list(args.verify_cmd),
            verify_timeout=args.verify_timeout,
            term_flag=term_flag,
        )
    finally:
        job_lock.release()


def main() -> int:
    args = parse_args()

    try:
        prompt_text, opts = validate_and_parse(args)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"codex_runner.py: {exc}", file=sys.stderr)
        return 2

    cwd = args.cwd.expanduser().resolve()
    if not cwd.is_dir():
        print(f"codex_runner.py: cwd is not a directory: {cwd}", file=sys.stderr)
        return 2

    executable: str | None = None
    if args.mode != "verify":
        executable = resolve_codex_executable(args.codex)
        if executable is None:
            print(f"codex_runner.py: executable not found: {args.codex}", file=sys.stderr)
            return 127

    term_flag: dict[str, int | None] = {"sig": None}

    def on_sigterm(signum: int, _frame: Any) -> None:
        term_flag["sig"] = signum

    prev_sigterm = signal.signal(signal.SIGTERM, on_sigterm)
    raw_log: IO[str] | None = None
    try:
        if args.raw_log is not None:
            raw_path = args.raw_log.expanduser()
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            raw_log = raw_path.open("w", encoding="utf-8")

        if term_flag["sig"] is not None:
            return 128 + int(term_flag["sig"])

        if args.worktree_slug is not None:
            return run_lane_d(
                args=args,
                opts=opts,
                prompt_text=prompt_text,
                cwd=cwd,
                executable=executable,
                raw_log=raw_log,
                term_flag=term_flag,
            )

        assert executable is not None
        transport = args.transport
        if transport == "desktop" and sys.platform != "darwin":
            if args.require_desktop:
                print("codex_runner.py: --require-desktop is only supported on macOS", file=sys.stderr)
                return 1
            transport = "app-server"

        if transport == "desktop":
            assert prompt_text is not None
            return run_desktop_transport(
                executable=executable,
                cwd=cwd,
                prompt_text=prompt_text,
                args=args,
                opts=opts,
                raw_log=raw_log,
                term_flag=term_flag,
            )
        if transport == "app-server":
            assert prompt_text is not None
            return run_app_server_transport(
                executable=executable,
                cwd=cwd,
                prompt_text=prompt_text,
                args=args,
                opts=opts,
                raw_log=raw_log,
                term_flag=term_flag,
            )
        return run_exec_transport(
            executable=executable,
            cwd=cwd,
            prompt_text=prompt_text,
            args=args,
            raw_log=raw_log,
            term_flag=term_flag,
        )
    except KeyboardInterrupt:
        progress("interrupted")
        return 130
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        if raw_log is not None:
            raw_log.close()


if __name__ == "__main__":
    raise SystemExit(main())
