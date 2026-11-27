#!/usr/bin/env python3
"""Run Codex CLI non-interactively in --json mode with live progress and heartbeats."""

from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any


CONTROLLED_FLAGS = {"--json", "-o", "--output-last-message"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Supervise `codex exec`, `codex exec review`, or `codex exec resume` "
            "with JSONL progress. Pass native Codex flags after '--'."
        )
    )
    parser.add_argument(
        "--mode",
        choices=("exec", "review", "resume"),
        default="exec",
        help="Codex execution submode (default: exec).",
    )
    parser.add_argument(
        "--session-id",
        help="Session/thread UUID or name (required for --mode resume unless --last is passed).",
    )
    parser.add_argument(
        "--cwd",
        type=Path,
        default=Path.cwd(),
        help="Working directory for the Codex process (default: current directory).",
    )
    prompt_group = parser.add_mutually_exclusive_group(required=False)
    prompt_group.add_argument("--prompt", help="Prompt text sent via stdin.")
    prompt_group.add_argument(
        "--prompt-file",
        type=Path,
        help="UTF-8 file containing prompt text sent via stdin.",
    )
    parser.add_argument(
        "--codex",
        default="codex",
        help="Codex executable name or path (default: codex).",
    )
    parser.add_argument(
        "--output-last-message",
        type=Path,
        help="Optional path where Codex writes its final agent message (-o).",
    )
    parser.add_argument(
        "--session-file",
        type=Path,
        help="Optional file to record the initialized thread_id.",
    )
    parser.add_argument(
        "--idle-seconds",
        type=float,
        default=30.0,
        help="Seconds without JSONL events before printing a heartbeat; 0 disables.",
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
        help="Optional file storing raw stdout JSONL events (may contain sensitive text).",
    )
    parser.add_argument(
        "--show-stderr",
        action="store_true",
        help="Relay child stderr lines live (off by default to reduce log noise/exposure).",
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


def validate_and_load_prompt(args: argparse.Namespace) -> str | None:
    for token in args.codex_args:
        flag = token.split("=", 1)[0]
        if flag in CONTROLLED_FLAGS:
            raise ValueError(
                f"{flag} is managed by codex_runner.py; use wrapper flags instead"
            )

    prompt: str | None = None
    if args.prompt is not None:
        prompt = args.prompt
    elif args.prompt_file is not None:
        prompt = args.prompt_file.expanduser().read_text(encoding="utf-8")

    if args.mode in ("exec", "resume") and not prompt:
        raise ValueError(f"--mode {args.mode} requires --prompt or --prompt-file")

    if args.mode == "resume":
        has_last = "--last" in args.codex_args
        if not args.session_id and not has_last:
            raise ValueError("--mode resume requires --session-id (or --last after '--')")

    return prompt


def progress(message: str) -> None:
    print(f"[codex] {message}", file=sys.stderr, flush=True)


def compact(text: str, limit: int = 160) -> str:
    single = " ".join(text.split())
    if len(single) <= limit:
        return single
    return single[: limit - 3] + "..."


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


def build_command(
    executable: str,
    args: argparse.Namespace,
    has_prompt: bool,
) -> list[str]:
    cmd = [executable, "exec"]
    if args.mode == "review":
        cmd.append("review")
    elif args.mode == "resume":
        cmd.append("resume")

    cmd.extend(args.codex_args)
    cmd.append("--json")

    if args.output_last_message is not None:
        out_path = args.output_last_message.expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cmd.extend(["-o", str(out_path)])

    if args.mode == "resume" and args.session_id:
        cmd.append(args.session_id)

    if has_prompt:
        cmd.append("-")

    return cmd


def handle_event(
    event: dict[str, Any],
    state: dict[str, Any],
    session_file: Path | None,
) -> None:
    etype = event.get("type")

    if etype == "thread.started":
        tid = event.get("thread_id")
        state["thread_id"] = tid
        progress(f"session={tid}")
        if tid and session_file is not None:
            target = session_file.expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"{tid}\n", encoding="utf-8")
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
                code = item.get("exit_code")
                progress(f"cmd exit={code}: {cmd_str}")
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
                status = item.get("status", "done")
                progress(f"mcp {status}: {server}.{tool}")
            return

        if itype == "agent_message" and etype == "item.completed":
            text = item.get("text", "")
            if text:
                print(text, flush=True)
                state["saw_message"] = True
            return

        if itype == "error" and etype == "item.completed":
            # Item-level errors in Codex CLI are often non-fatal config/metadata warnings.
            progress(f"warn: {item.get('message', '')}")
            return

        return

    if etype == "turn.completed":
        state["turn_completed"] = True
        usage = event.get("usage") or {}
        in_tok = usage.get("input_tokens")
        out_tok = usage.get("output_tokens")
        progress(
            f"turn completed session={state.get('thread_id')} "
            f"in_tokens={in_tok} out_tokens={out_tok}"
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


def main() -> int:
    args = parse_args()

    try:
        prompt_text = validate_and_load_prompt(args)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"codex_runner.py: {exc}", file=sys.stderr)
        return 2

    cwd = args.cwd.expanduser().resolve()
    if not cwd.is_dir():
        print(f"codex_runner.py: cwd is not a directory: {cwd}", file=sys.stderr)
        return 2

    executable = shutil.which(args.codex)
    if executable is None:
        print(f"codex_runner.py: executable not found: {args.codex}", file=sys.stderr)
        return 127

    command = build_command(executable, args, has_prompt=prompt_text is not None)

    term_signum: int | None = None

    def on_sigterm(signum: int, _frame: Any) -> None:
        nonlocal term_signum
        term_signum = signum

    prev_sigterm = signal.signal(signal.SIGTERM, on_sigterm)
    raw_log: IO[str] | None = None
    try:
        if args.raw_log is not None:
            raw_path = args.raw_log.expanduser()
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            raw_log = raw_path.open("w", encoding="utf-8")

        if term_signum is not None:
            return 128 + term_signum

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
            threading.Thread(
                target=enqueue_lines,
                args=(process.stdout, "stdout", out_queue),
                daemon=True,
            ),
            threading.Thread(
                target=enqueue_lines,
                args=(process.stderr, "stderr", out_queue),
                daemon=True,
            ),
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
                if term_signum is not None:
                    sig_name = signal.Signals(term_signum).name
                    progress(f"received {sig_name}; terminating Codex process group")
                    terminate_process_group(process)
                    return 128 + term_signum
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

                handle_event(parsed, state, args.session_file)
        except KeyboardInterrupt:
            progress("interrupted")
            terminate_process_group(process)
            return 130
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
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        if raw_log is not None:
            raw_log.close()


if __name__ == "__main__":
    raise SystemExit(main())
