#!/usr/bin/env python3
"""Regression & release-gate unit tests for codex_runner.py v2 (Lane A/B/C/D)."""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RUNNER_PATH = Path(
    os.environ.get(
        "CODEX_RUNNER_PATH",
        str(Path(__file__).resolve().parent.parent / "scripts" / "codex_runner.py"),
    )
).resolve()


def _load_runner():
    spec = importlib.util.spec_from_file_location("codex_runner_under_test", str(RUNNER_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["codex_runner_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


cr = _load_runner()


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_sample_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test Author")
    _git(root, "config", "user.email", "test@example.com")
    (root / "kernels").mkdir()
    (root / "kernels" / "existing.py").write_text("def scale(x):\n    return x * 2\n", encoding="utf-8")
    (root / "README.md").write_text("sample repo\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial commit")
    return _git(root, "rev-parse", "HEAD").stdout.strip()


class ParserAndPolicyTests(unittest.TestCase):
    def _parse(self, argv: list[str]):
        with mock.patch.object(sys, "argv", ["codex_runner.py", *argv]):
            args = cr.parse_args()
        return args, cr.validate_and_parse(args)

    def test_review_mode_rejects_writable_sandbox_override(self) -> None:
        with mock.patch.object(sys, "argv", ["codex_runner.py", "--mode", "review", "--", "-s", "workspace-write"]):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "read-only"):
                cr.validate_and_parse(args)

        with mock.patch.object(
            sys,
            "argv",
            ["codex_runner.py", "--mode", "review", "--", "-c", 'sandbox_mode="danger-full-access"'],
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "read-only"):
                cr.validate_and_parse(args)

    def test_review_mode_parses_equals_forms_and_rejects_conflicting_scopes(self) -> None:
        _, (prompt, opts) = self._parse(["--mode", "review", "--", "--base=origin/main"])
        self.assertEqual(opts.review_base, "origin/main")
        self.assertIn("origin/main", prompt or "")

        _, (prompt2, opts2) = self._parse(["--mode", "review", "--", "--commit=abc1234"])
        self.assertEqual(opts2.review_commit, "abc1234")
        self.assertIn("abc1234", prompt2 or "")

        with mock.patch.object(
            sys, "argv", ["codex_runner.py", "--mode", "review", "--", "--base=main", "--uncommitted"]
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "at most one scope"):
                cr.validate_and_parse(args)

    def test_blank_verify_cmd_and_flag_conflicts_rejected(self) -> None:
        # Blank verifier rejected
        with mock.patch.object(
            sys,
            "argv",
            ["codex_runner.py", "--mode", "exec", "--worktree", "w1", "--prompt", "x", "--verify-cmd", "   "],
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "Empty/blank --verify-cmd"):
                cr.validate_and_parse(args)

        # --require-desktop conflicts with --transport app-server
        with mock.patch.object(
            sys,
            "argv",
            ["codex_runner.py", "--mode", "exec", "--transport", "app-server", "--require-desktop", "--prompt", "x"],
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "conflicts with --transport"):
                cr.validate_and_parse(args)

        # Fresh Lane D exec forbids --session-id
        with mock.patch.object(
            sys,
            "argv",
            ["codex_runner.py", "--mode", "exec", "--worktree", "w1", "--session-id", "abc", "--prompt", "x"],
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "forbids --session-id"):
                cr.validate_and_parse(args)

    def test_worktree_defaults_to_workspace_write_and_rejects_invalid_combinations(self) -> None:
        _, (prompt, opts) = self._parse(
            ["--mode", "exec", "--worktree", "kernel-fix_1", "--prompt", "Implement kernel"]
        )
        self.assertEqual(prompt, "Implement kernel")
        self.assertEqual(opts.sandbox, "workspace-write")
        self.assertTrue(opts.sandbox_explicit)

        with mock.patch.object(
            sys, "argv", ["codex_runner.py", "--mode", "exec", "--worktree", "../escape", "--prompt", "x"]
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "Invalid --worktree slug"):
                cr.validate_and_parse(args)

        with mock.patch.object(
            sys,
            "argv",
            ["codex_runner.py", "--mode", "resume", "--worktree", "fix1", "--prompt", "x", "--", "--last"],
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "forbids --last"):
                cr.validate_and_parse(args)

        with mock.patch.object(
            sys,
            "argv",
            ["codex_runner.py", "--mode", "attach", "--worktree", "fix1", "--prompt", "no"],
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "does not accept --prompt"):
                cr.validate_and_parse(args)

    def test_exec_transport_review_injects_readonly_sandbox(self) -> None:
        with mock.patch.object(sys, "argv", ["codex_runner.py", "--mode", "review", "--transport", "exec"]):
            args = cr.parse_args()
        cmd = cr.build_exec_command("/usr/bin/codex", args, has_prompt=False)
        self.assertIn('sandbox_mode="read-only"', cmd)

    def test_dangerously_bypass_rejected_in_review_and_worktree(self) -> None:
        with mock.patch.object(
            sys,
            "argv",
            ["codex_runner.py", "--mode", "review", "--", "--dangerously-bypass-approvals-and-sandbox"],
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "dangerously-bypass"):
                cr.validate_and_parse(args)

        with mock.patch.object(
            sys,
            "argv",
            [
                "codex_runner.py",
                "--mode",
                "exec",
                "--worktree",
                "fix-bypass",
                "--prompt",
                "Edit file",
                "--",
                "--dangerously-bypass-approvals-and-sandbox",
            ],
        ):
            args = cr.parse_args()
            with self.assertRaisesRegex(ValueError, "dangerously-bypass"):
                cr.validate_and_parse(args)

    def test_is_thread_locked_by_desktop_excludes_app_server_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            locks_dir = Path(td)
            tid = "11111111-2222-3333-4444-555555555555"
            (locks_dir / f"{tid}.lock").write_text("", encoding="utf-8")

            with mock.patch.object(cr, "codex_locks_dir", return_value=locks_dir):
                # Missing lsof -> fail closed
                with mock.patch.object(cr.shutil, "which", return_value=None):
                    self.assertFalse(cr.is_thread_locked_by_desktop(tid))

                # Lock held only by app-server --stdio -> False
                def _fake_run_app_server(cmd, **_kwargs):
                    if cmd[0] == "/usr/sbin/lsof":
                        return subprocess.CompletedProcess(cmd, 0, stdout="4242\n", stderr="")
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout="1001 /Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex app-server --stdio\n",
                        stderr="",
                    )

                with mock.patch.object(cr.shutil, "which", return_value="/usr/sbin/lsof"), mock.patch.object(
                    cr.subprocess, "run", side_effect=_fake_run_app_server
                ):
                    self.assertFalse(cr.is_thread_locked_by_desktop(tid))

                # Lock held by shell-spawned codex exec (ppid is zsh) -> False
                def _fake_run_shell_codex(cmd, **_kwargs):
                    if cmd[0] == "/usr/sbin/lsof":
                        return subprocess.CompletedProcess(cmd, 0, stdout="4343\n", stderr="")
                    if cmd[-1] == "4343":
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout="2002 /Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex exec\n",
                            stderr="",
                        )
                    return subprocess.CompletedProcess(cmd, 0, stdout="/bin/zsh\n", stderr="")

                with mock.patch.object(cr.shutil, "which", return_value="/usr/sbin/lsof"), mock.patch.object(
                    cr.subprocess, "run", side_effect=_fake_run_shell_codex
                ):
                    self.assertFalse(cr.is_thread_locked_by_desktop(tid))

                # Lock held by Codex Desktop host backend (ppid is Codex helper in ChatGPT.app) -> True
                def _fake_run_desktop(cmd, **_kwargs):
                    if cmd[0] == "/usr/sbin/lsof":
                        return subprocess.CompletedProcess(cmd, 0, stdout="5151\n", stderr="")
                    if cmd[-1] == "5151":
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout="49480 /Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex app-server --analytics-default-enabled\n",
                            stderr="",
                        )
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout="/Applications/ChatGPT.app/Contents/Frameworks/Codex Framework.framework/Helpers/Codex (Aperitif)\n",
                        stderr="",
                    )

                with mock.patch.object(cr.shutil, "which", return_value="/usr/sbin/lsof"), mock.patch.object(
                    cr.subprocess, "run", side_effect=_fake_run_desktop
                ):
                    self.assertTrue(cr.is_thread_locked_by_desktop(tid))


class DesktopTurnTrackerReplayTests(unittest.TestCase):
    """Release Gate #2: Replay fixtures for attribution, concurrency, attach recovery, and sandbox enforcement."""

    def test_ignores_unrelated_and_pre_dispatch_turns_and_never_overwrites_binding(self) -> None:
        my_prompt = "Implement fused_rmsnorm.cu and run pytest."
        my_sha, _ = cr.normalize_prompt_fingerprint(my_prompt)
        wb = cr.WorktreeBoundary(
            worktree_root=Path("/tmp/wt-root/job1/wt"),
            repo_root=Path("/tmp/src-repo"),
            git_common_dir=Path("/tmp/src-repo/.git"),
        )
        tracker = cr.DesktopTurnTracker(
            expected_prompt_sha256=my_sha,
            worktree_boundary=wb,
            strict_attribution=True,
        )

        events = [
            # Pre-dispatch UI turn 0 completes AFTER dispatch offset (never saw task_started here)
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "turn_PRE",
                    "root_turn_id": "turn_PRE",
                    "last_agent_message": "Old pre-dispatch reply",
                },
            },
            # Concurrent UI turn A starts and finishes first
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn_A", "root_turn_id": "turn_A"}},
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "turn_A",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": "Side question"}]},
                },
            },
            {
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "turn_A", "root_turn_id": "turn_A"},
            },
            # Our queued turn B starts and matches
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn_B", "root_turn_id": "turn_B"}},
            {
                "type": "turn_context",
                "payload": {
                    "turn_id": "turn_B",
                    "root_turn_id": "turn_B",
                    "cwd": "/tmp/wt-root/job1/wt/kernels",
                    "model": cr.PINNED_MODEL,
                    "effort": cr.PINNED_EFFORT,
                    "sandbox_policy": {
                        "type": "workspace-write",
                        "writable_roots": ["/tmp/wt-root/job1/wt"],
                    },
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "turn_B",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": my_prompt}]},
                },
            },
            # Turn C repeats the EXACT same prompt text — must NOT overwrite turn_B binding!
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn_C", "root_turn_id": "turn_C"}},
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "turn_C",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": my_prompt}]},
                },
            },
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "turn_C",
                    "root_turn_id": "turn_C",
                    "last_agent_message": "Wrong duplicate turn",
                },
            },
            # Finally turn B completes
            {
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "turn_B",
                    "root_turn_id": "turn_B",
                    "last_agent_message": "Done implementing fused_rmsnorm.cu",
                    "duration_ms": 1200,
                },
            },
        ]

        results = [tracker.feed_event(ev, emit_progress=lambda _: None) for ev in events]
        self.assertTrue(all(r is None for r in results[:-1]))
        final = results[-1]
        assert final is not None
        self.assertEqual(final["outcome"], "completed")
        self.assertEqual(final["root_turn_id"], "turn_B")
        self.assertEqual(final["final_text"], "Done implementing fused_rmsnorm.cu")

    def test_ambiguous_idless_completion_is_rejected(self) -> None:
        my_sha, _ = cr.normalize_prompt_fingerprint("Expected prompt")
        tracker = cr.DesktopTurnTracker(expected_prompt_sha256=my_sha, strict_attribution=True)
        res = tracker.feed_event(
            {"type": "event_msg", "payload": {"type": "task_complete"}},
            emit_progress=lambda _: None,
        )
        assert res is not None
        self.assertEqual(res["outcome"], "ambiguous")

    def test_worktree_writable_root_in_source_subdir_and_missing_policy_rejected(self) -> None:
        my_prompt = "Edit kernel"
        my_sha, _ = cr.normalize_prompt_fingerprint(my_prompt)
        wb = cr.WorktreeBoundary(
            worktree_root=Path("/tmp/wt-root/job2/wt"),
            repo_root=Path("/tmp/src-repo"),
            git_common_dir=Path("/tmp/src-repo/.git"),
        )
        for bad_policy in (
            {"type": "workspace-write", "writable_roots": ["/tmp/src-repo/src"]},
            None,
        ):
            tracker = cr.DesktopTurnTracker(
                expected_prompt_sha256=my_sha,
                worktree_boundary=wb,
                strict_attribution=True,
            )
            tracker.feed_event(
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "root_turn_id": "t1"}},
                emit_progress=lambda _: None,
            )
            ctx_payload = {
                "turn_id": "t1",
                "root_turn_id": "t1",
                "cwd": "/tmp/wt-root/job2/wt",
                "model": cr.PINNED_MODEL,
                "effort": cr.PINNED_EFFORT,
            }
            if bad_policy is not None:
                ctx_payload["sandbox_policy"] = bad_policy
            tracker.feed_event({"type": "turn_context", "payload": ctx_payload}, emit_progress=lambda _: None)
            res = tracker.feed_event(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "turn_id": "t1",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": my_prompt}]},
                    },
                },
                emit_progress=lambda _: None,
            )
            assert res is not None
            self.assertEqual(res["outcome"], "policy_violation")

    def test_readonly_review_and_service_tier_violations_rejected(self) -> None:
        my_prompt = "Review diff"
        my_sha, _ = cr.normalize_prompt_fingerprint(my_prompt)
        tracker = cr.DesktopTurnTracker(
            expected_prompt_sha256=my_sha,
            require_readonly=True,
        )
        # Non-priority service tier in thread_settings_applied is rejected immediately
        tier_res = tracker.feed_event(
            {
                "type": "event_msg",
                "payload": {
                    "type": "thread_settings_applied",
                    "thread_settings": {"service_tier": "default"},
                },
            },
            emit_progress=lambda _: None,
        )
        assert tier_res is not None
        self.assertEqual(tier_res["outcome"], "policy_violation")
        self.assertIn("service_tier", tier_res["error"])

        # Writable sandbox_policy under require_readonly=True is rejected
        tracker2 = cr.DesktopTurnTracker(expected_prompt_sha256=my_sha, require_readonly=True)
        tracker2.feed_event(
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "r1", "root_turn_id": "r1"}},
            emit_progress=lambda _: None,
        )
        tracker2.feed_event(
            {
                "type": "turn_context",
                "payload": {
                    "turn_id": "r1",
                    "root_turn_id": "r1",
                    "cwd": "/tmp/src-repo",
                    "model": cr.PINNED_MODEL,
                    "effort": cr.PINNED_EFFORT,
                    "sandbox_policy": {"type": "workspace-write"},
                },
            },
            emit_progress=lambda _: None,
        )
        res = tracker2.feed_event(
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "r1",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": my_prompt}]},
                },
            },
            emit_progress=lambda _: None,
        )
        assert res is not None
        self.assertEqual(res["outcome"], "policy_violation")
        self.assertIn("read-only", res["error"])
        self.assertIn("policy_violation", cr.ACTIVE_OR_UNCERTAIN_JOB_PHASES)
        self.assertNotIn("policy_violation", cr.TERMINAL_JOB_PHASES)

    def test_subsequent_turn_context_on_matched_root_turn_is_still_validated(self) -> None:
        my_prompt = "Patch kernel"
        my_sha, _ = cr.normalize_prompt_fingerprint(my_prompt)
        wb = cr.WorktreeBoundary(
            worktree_root=Path("/tmp/wt-root/job3/wt"),
            repo_root=Path("/tmp/src-repo"),
            git_common_dir=Path("/tmp/src-repo/.git"),
        )
        tracker = cr.DesktopTurnTracker(
            expected_prompt_sha256=my_sha,
            worktree_boundary=wb,
            strict_attribution=True,
        )
        tracker.feed_event(
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1", "root_turn_id": "t1"}},
            emit_progress=lambda _: None,
        )
        # First turn_context is valid
        r1 = tracker.feed_event(
            {
                "type": "turn_context",
                "payload": {
                    "turn_id": "t1",
                    "root_turn_id": "t1",
                    "cwd": "/tmp/wt-root/job3/wt",
                    "model": cr.PINNED_MODEL,
                    "effort": cr.PINNED_EFFORT,
                    "sandbox_policy": {"type": "workspace-write", "writable_roots": ["/tmp/wt-root/job3/wt"]},
                },
            },
            emit_progress=lambda _: None,
        )
        self.assertIsNone(r1)
        r2 = tracker.feed_event(
            {
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "turn_id": "t1",
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": my_prompt}]},
                },
            },
            emit_progress=lambda _: None,
        )
        self.assertIsNone(r2)
        # Second turn_context on the SAME matched root turn attempts to widen cwd into source repo
        r3 = tracker.feed_event(
            {
                "type": "turn_context",
                "payload": {
                    "turn_id": "t1_sub",
                    "root_turn_id": "t1",
                    "cwd": "/tmp/src-repo",
                    "model": cr.PINNED_MODEL,
                    "effort": cr.PINNED_EFFORT,
                    "sandbox_policy": {"type": "workspace-write", "writable_roots": ["/tmp/src-repo"]},
                },
            },
            emit_progress=lambda _: None,
        )
        assert r3 is not None
        self.assertEqual(r3["outcome"], "policy_violation")

    def test_pre_offset_service_tier_and_u2028_raw_lf_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rollout = Path(td) / "rollout.jsonl"
            line1 = (
                '{"type":"event_msg","payload":{"type":"thread_settings_applied",'
                '"note":"a\u2028b","thread_settings":{"service_tier":"priority"}}}\n'
            ).encode("utf-8")
            line2 = (
                '{"type":"event_msg","payload":{"type":"thread_settings_applied",'
                '"note":"c\u2029d","thread_settings":{"service_tier":"default"}}}\n'
            ).encode("utf-8")
            line3 = (
                '{"type":"event_msg","payload":{"type":"thread_settings_applied",'
                '"thread_settings":{"service_tier":"priority"}}}\n'
            ).encode("utf-8")
            rollout.write_bytes(line1 + line2 + line3)

            # Before line2 -> priority (U+2028 inside JSON string must not break line splitting)
            self.assertEqual(cr._read_latest_service_tier_before_offset(rollout, len(line1)), "priority")
            # Through line2 -> default (ignores line3 after end_offset)
            self.assertEqual(cr._read_latest_service_tier_before_offset(rollout, len(line1) + len(line2)), "default")
            # Through end -> priority again
            self.assertEqual(
                cr._read_latest_service_tier_before_offset(rollout, len(line1) + len(line2) + len(line3)),
                "priority",
            )


class WorktreePatchAndVerifyTests(unittest.TestCase):
    """Release Gate #3: Worktree provisioning, path safety, canonical patch round-trip & verify contract."""

    def test_worktree_root_rejects_source_checkout_and_tmp_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "repo"
            _init_sample_repo(src)
            git_ctx = cr.resolve_git_context(src)

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CODEX_COPILOT_ALLOW_TMP_WORKTREE_ROOT", None)
                with self.assertRaisesRegex(ValueError, "disjoint from source checkout"):
                    cr.resolve_worktree_root(src, git_ctx=git_ctx, create=False)
                with self.assertRaisesRegex(ValueError, "persistent private directory"):
                    cr.resolve_worktree_root(Path(td) / "wt_store", git_ctx=git_ctx, create=False)

    def test_resolve_worktree_cwd_rejects_missing_and_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td) / "wt"
            outside = Path(td) / "outside"
            wt.mkdir()
            outside.mkdir()
            (wt / "escape").symlink_to(outside)

            with self.assertRaisesRegex(ValueError, "does not exist"):
                cr.resolve_worktree_cwd(wt, "missing_sub")
            with self.assertRaisesRegex(ValueError, "symlink escape"):
                cr.resolve_worktree_cwd(wt, "escape")

    def test_dirty_source_rejected_and_unbound_provisioned_slug_retryable(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"CODEX_COPILOT_ALLOW_TMP_WORKTREE_ROOT": "1"}
        ):
            root = Path(td) / "src"
            wt_root = Path(td) / "wt_store"
            base_oid = _init_sample_repo(root)
            (root / "kernels" / "existing.py").write_text("def scale(x):\n    return x * 3\n", encoding="utf-8")

            git_ctx = cr.resolve_git_context(root / "kernels")
            self.assertEqual(git_ctx.rel_subdir, Path("kernels"))

            with self.assertRaisesRegex(ValueError, "uncommitted or untracked changes"):
                cr.provision_worktree(git_ctx, "dirty-test", base_ref=None, worktree_root_override=wt_root)

            job, job_path = cr.provision_worktree(
                git_ctx, "dirty-test", base_ref="HEAD", worktree_root_override=wt_root
            )
            self.assertTrue(job_path.is_file())
            self.assertEqual(job["base_oid"], base_oid)
            self.assertEqual(job["rel_subdir"], "kernels")
            self.assertIn("x * 2", (Path(job["worktree_path"]) / "kernels" / "existing.py").read_text())

            # Unbound provisioned slug (e.g., initial seed failed) can be retried cleanly
            job_retry, _ = cr.provision_worktree(
                git_ctx, "dirty-test", base_ref="HEAD", worktree_root_override=wt_root
            )
            self.assertEqual(job_retry["worktree_path"], job["worktree_path"])

            # Retrying the same unbound slug with a different subdirectory or base commit must fail
            root_ctx = cr.resolve_git_context(root)
            with self.assertRaisesRegex(ValueError, "subdirectory"):
                cr.provision_worktree(root_ctx, "dirty-test", base_ref="HEAD", worktree_root_override=wt_root)

            (root / "README.md").write_text("second commit\n", encoding="utf-8")
            _git(root, "add", "README.md")
            _git(root, "commit", "-m", "second commit")
            with self.assertRaisesRegex(ValueError, "does not match requested --base-ref"):
                cr.provision_worktree(git_ctx, "dirty-test", base_ref="HEAD", worktree_root_override=wt_root)

    def test_canonical_patch_with_noprefix_staged_ignored_verifier_mutation_and_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"CODEX_COPILOT_ALLOW_TMP_WORKTREE_ROOT": "1"}
        ):
            src = Path(td) / "repo"
            wt_root = Path(td) / "wt_store"
            base_oid = _init_sample_repo(src)
            # Enable diff.noprefix=true in source repo to prove canonical patch export still works!
            _git(src, "config", "diff.noprefix", "true")
            git_ctx = cr.resolve_git_context(src)

            job, job_path = cr.provision_worktree(git_ctx, "add-kernel", base_ref=None, worktree_root_override=wt_root)
            wt = Path(job["worktree_path"])

            # Modify tracked file, add untracked .cu kernel, AND stage a newly ignored file
            (wt / "kernels" / "existing.py").write_text("def scale(x):\n    return x * 4\n", encoding="utf-8")
            (wt / "kernels" / "fused_op.cu").write_text(
                "__global__ void fused_op(float* x) { x[threadIdx.x] *= 4.0f; }\n",
                encoding="utf-8",
            )
            (wt / "kernels" / "staged_keep.txt").write_text("kept\n", encoding="utf-8")
            _git(wt, "add", "kernels/staged_keep.txt")
            (wt / ".gitignore").write_text("kernels/staged_keep.txt\n*.benchlog\n", encoding="utf-8")

            # 1) Finalize with no verify_cmd -> exit 3 (delivered, unverified)
            rc_unverified = cr.finalize_worktree_turn(job_path, job, turn_rc=0, verify_cmds=[], verify_timeout=30)
            self.assertEqual(rc_unverified, cr.EXIT_DELIVERED_UNVERIFIED)
            patch_path = Path(job["patch_path"])
            patch_text = patch_path.read_text(encoding="utf-8")
            self.assertIn("a/kernels/existing.py", patch_text)
            self.assertIn("b/kernels/fused_op.cu", patch_text)
            self.assertIn("b/kernels/staged_keep.txt", patch_text)

            # 2) Verifier that mutates a tracked file during verification MUST invalidate result (exit 4)
            mutate_cmd = (
                f"{sys.executable} -c "
                "'from pathlib import Path; Path(\"README.md\").write_text(\"mutated\\n\")'"
            )
            rc_mut = cr.finalize_worktree_turn(
                job_path, job, turn_rc=0, verify_cmds=[mutate_cmd], verify_timeout=30
            )
            self.assertEqual(rc_mut, cr.EXIT_VERIFY_FAILED)
            self.assertEqual(job["verify_status"], "invalidated_modified_during_verify")
            self.assertIsNone(job["verified_patch_sha256"])

            # Restore README.md back to clean state
            (wt / "README.md").write_text("sample repo\n", encoding="utf-8")

            # 3) SIGTERM received before/during verification must return 143 and mark retryable verify_failed
            rc_sig = cr.finalize_worktree_turn(
                job_path,
                job,
                turn_rc=0,
                verify_cmds=[f"{sys.executable} -c 'print(1)'"],
                verify_timeout=30,
                term_flag={"sig": signal.SIGTERM},
            )
            self.assertEqual(rc_sig, 143)
            self.assertEqual(job["phase"], "verify_failed")
            self.assertIsNone(job["verified_patch_sha256"])

            # 4) Passing verifier -> exit 0 and verified_patch_sha256 recorded
            rc_pass = cr.finalize_worktree_turn(
                job_path,
                job,
                turn_rc=0,
                verify_cmds=[
                    f"{sys.executable} -c 'from pathlib import Path; assert Path(\"kernels/fused_op.cu\").is_file()'"
                ],
                verify_timeout=30,
            )
            self.assertEqual(rc_pass, 0)
            self.assertEqual(job["phase"], "verified")
            self.assertEqual(job["verified_patch_sha256"], job["patch_sha256"])

            # 5) Patch applies cleanly on source repo even with diff.noprefix=true configured!
            _git(src, "apply", "--check", str(patch_path))
            _git(src, "apply", str(patch_path))
            self.assertTrue((src / "kernels" / "fused_op.cu").is_file())
            self.assertTrue((src / "kernels" / "staged_keep.txt").is_file())
            self.assertEqual(_git(src, "rev-parse", "HEAD").stdout.strip(), base_oid)

    def test_cleanup_safety_flags_ignored_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"CODEX_COPILOT_ALLOW_TMP_WORKTREE_ROOT": "1"}
        ):
            src = Path(td) / "repo"
            wt_root = Path(td) / "wt_store"
            (src).mkdir(parents=True, exist_ok=True)
            base_oid = _init_sample_repo(src)
            (src / ".gitignore").write_text("*.benchlog\n", encoding="utf-8")
            _git(src, "add", ".gitignore")
            _git(src, "commit", "-m", "add gitignore")
            base_oid = _git(src, "rev-parse", "HEAD").stdout.strip()

            git_ctx = cr.resolve_git_context(src)
            job, job_path = cr.provision_worktree(git_ctx, "clean-check", base_ref=None, worktree_root_override=wt_root)
            wt = Path(job["worktree_path"])
            (wt / "run.benchlog").write_text("metrics\n", encoding="utf-8")
            exported = cr.export_worktree_patch(wt, base_oid, Path(job["patch_path"]))
            job["phase"] = "completed"
            safe, reason = cr.inspect_worktree_cleanup_safety(wt, base_oid, job, exported)
            self.assertFalse(safe)
            self.assertIn("ignored artifact", reason)

    def test_job_lock_prevents_concurrent_same_slug_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "dispatch.lock"
            with cr.JobLock(lock_path):
                with self.assertRaisesRegex(RuntimeError, "already locked"):
                    cr.JobLock(lock_path).acquire()

    def test_finalize_preserves_nonzero_turn_rc_when_rel_subdir_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"CODEX_COPILOT_ALLOW_TMP_WORKTREE_ROOT": "1"}
        ):
            src = Path(td) / "repo"
            wt_root = Path(td) / "wt_store"
            _init_sample_repo(src)
            git_ctx = cr.resolve_git_context(src / "kernels")
            job, job_path = cr.provision_worktree(git_ctx, "subdir-timeout", base_ref=None, worktree_root_override=wt_root)
            wt = Path(job["worktree_path"])
            # Simulate a timed-out turn that removed rel_subdir
            import shutil as _shutil

            _shutil.rmtree(wt / "kernels")
            job["phase"] = "timed_out"
            rc = cr.finalize_worktree_turn(job_path, job, turn_rc=124, verify_cmds=[], verify_timeout=10)
            self.assertEqual(rc, 124)
            self.assertEqual(job["phase"], "timed_out")

    def test_export_worktree_patch_rejects_dirty_submodule(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ, {"CODEX_COPILOT_ALLOW_TMP_WORKTREE_ROOT": "1"}
        ):
            sub_repo = Path(td) / "sub_origin"
            _init_sample_repo(sub_repo)
            parent = Path(td) / "parent_repo"
            _init_sample_repo(parent)
            _git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(sub_repo), "third_party/sub")
            _git(parent, "commit", "-m", "add submodule")
            wt_root = Path(td) / "wt_store"
            git_ctx = cr.resolve_git_context(parent)
            job, _ = cr.provision_worktree(git_ctx, "submod-check", base_ref=None, worktree_root_override=wt_root)
            wt = Path(job["worktree_path"])
            _git(wt, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
            # Create dirty edit inside submodule
            (wt / "third_party" / "sub" / "README.md").write_text("dirty inside submodule\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "dirty submodule"):
                cr.export_worktree_patch(wt, job["base_oid"], Path(job["patch_path"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
