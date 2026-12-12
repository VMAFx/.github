# SPDX-FileCopyrightText: 2026 Lusoris <lusoris@proton.me>
# SPDX-License-Identifier: EUPL-1.2

from __future__ import annotations

import importlib.util
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "apply-ruleset.py"

SPEC = importlib.util.spec_from_file_location("apply_ruleset", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
apply_ruleset = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(apply_ruleset)

TOP = {
    "bypass_actors": [
        {
            "actor_id": 5,
            "actor_type": "RepositoryRole",
            "bypass_mode": "pull_request",
        }
    ],
    "conditions": {
        "ref_name": {
            "exclude": [],
            "include": ["refs/heads/master", "refs/heads/lts-*"],
        }
    },
    "enforcement": "active",
    "name": "praetor-main-protection",
    "target": "branch",
}

LIVE = {
    **TOP,
    "id": 7,
    "rules": [
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {"type": "required_linear_history"},
        {"type": "required_signatures"},
        {
            "type": "pull_request",
            "parameters": {
                "required_approving_review_count": 0,
                "dismiss_stale_reviews_on_push": True,
                "required_review_thread_resolution": True,
                "require_extra_approval_for_unattributed_changes": True,
            },
        },
    ],
}

DECLARED = {
    **TOP,
    "rules": [
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {"type": "required_linear_history"},
        {"type": "required_signatures"},
        {
            "type": "pull_request",
            "parameters": {
                "required_approving_review_count": 0,
                "dismiss_stale_reviews_on_push": True,
                "required_review_thread_resolution": True,
            },
        },
        {
            "type": "copilot_code_review",
            "parameters": {
                "review_draft_pull_requests": True,
                "review_on_push": True,
            },
        },
    ],
}


def merged_live() -> dict:
    return apply_ruleset.merge_ruleset(LIVE, DECLARED)


HISTORY_POINTER = (
    "inspect each version with gh api repos/VMAFx/.github/rulesets/7/history/"
    "<version_id>, restore the intended state, then re-run\n"
)
WRITING = (
    "writing ruleset praetor-main-protection (7); version history: " + HISTORY_POINTER
)
REFUSAL_LINE = (
    "live ruleset praetor-main-protection (7) changed since it was read; "
    "nothing written; re-run to merge against the current state"
)
SNAPSHOT_REFUSAL = REFUSAL_LINE + "\nruleset history shows 1 new version (4101)"
NO_NEW_VERSION = "ruleset history shows no new version since the initial history read"


class FakeGh:
    def __init__(
        self,
        *,
        list_payload: list[dict] | None = None,
        get_sequence: list[dict | list | str | BaseException] | None = None,
        fail: Exception | None = None,
        bad_json: bool = False,
        history_sequence: list[list[int] | str | BaseException] | None = None,
    ) -> None:
        self.calls: list[tuple[list[str], str | None]] = []
        if list_payload is None:
            self.list_payload = [{"id": 7, "name": TOP["name"]}]
        else:
            self.list_payload = list_payload
        self.get = Mock(side_effect=get_sequence if get_sequence is not None else [LIVE])
        self.fail = fail
        self.bad_json = bad_json
        if history_sequence is None:
            history_sequence = [[97], [4101, 97]]
        self.history = Mock(side_effect=history_sequence)
        self.put = Mock(return_value="{}")

    def __call__(self, args: list[str], stdin: str | None = None) -> str:
        self.calls.append((list(args), stdin))
        if self.fail is not None:
            raise self.fail
        if args[:4] == ["repo", "view", "--json", "nameWithOwner"]:
            return "VMAFx/.github\n"
        if args[:3] == ["api", "-X", "PUT"] and args[-2:] == ["--input", "-"]:
            return self.put(stdin)
        if len(args) == 2 and args[0] == "api":
            return self._api_get(args)
        raise AssertionError(f"unexpected gh call: {args!r}, stdin={stdin!r}")

    def _api_get(self, args: list[str]) -> str:
        path = args[1]
        if path.startswith("repos/") and "/rulesets?" in path:
            return "not json" if self.bad_json else json.dumps(self.list_payload)
        endpoint, _, page = path.partition("&page=")
        if endpoint == "repos/VMAFx/.github/rulesets/7/history?per_page=100":
            versions = self.history(int(page))
            if isinstance(versions, str):
                return versions
            return json.dumps([{"version_id": version} for version in versions])
        if path == "repos/VMAFx/.github/rulesets/7":
            body = self.get()
            return body if isinstance(body, str) else json.dumps(body)
        raise AssertionError(f"unexpected gh call: {args!r}, stdin=None")


def write_json(directory: str, name: str, payload: dict) -> Path:
    path = Path(directory) / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def run_main(
    argv: list[str],
    gh: FakeGh,
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = apply_ruleset.main(argv, gh=gh)
    return rc, out.getvalue(), err.getvalue()


def run_cli_with_fake_gh(scenario: str = "success") -> None:
    gh = FakeGh(get_sequence=[LIVE, LIVE, merged_live()])

    def fail_put(_: str) -> None:
        reader, writer = os.pipe()
        os.close(reader)
        try:
            os.dup2(writer, 2)
        finally:
            os.close(writer)
        raise apply_ruleset.GhError("lost PUT reply")

    def mark_put(_: str) -> str:
        os.write(1, b"PUT sent\n")
        return "{}"

    if scenario == "broken stderr":
        gh.put.side_effect = fail_put
    elif scenario == "mark PUT":
        gh.put.side_effect = mark_put
    elif scenario == "unexpected error":
        gh.fail = RuntimeError("unexpected ruleset failure")

    def run(
        cmd: list[str], *, input: bytes | None, **kwargs
    ) -> subprocess.CompletedProcess:
        payload = input.decode() if input is not None else None
        reply = gh(cmd[1:], payload)
        return subprocess.CompletedProcess(cmd, 0, reply.encode(), b"")

    with patch.object(subprocess, "run", run):
        runpy.run_path(str(SCRIPT_PATH), run_name="__main__")


def run_fake_cli_child(
    *args: str,
    scenario: str = "success",
    close_stdout: bool = False,
    close_stderr: bool = False,
    stdout: int = subprocess.PIPE,
) -> subprocess.CompletedProcess[str]:
    launch = (
        "import sys; "
        "from tests.ruleset.test_apply_ruleset import run_cli_with_fake_gh; "
        "run_cli_with_fake_gh(sys.argv.pop(1))"
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = write_json(tmp, "ruleset.json", DECLARED)
        command = [
            sys.executable, "-E", "-B", "-c", launch, scenario, "--file", str(path),
            *args,
        ]
        if close_stdout:
            command = ["sh", "-c", 'exec "$@" 1>&-', "sh", *command]
        if close_stderr:
            command = ["sh", "-c", 'exec "$@" 2>&-', "sh", *command]
        return subprocess.run(
            command, cwd=REPO_ROOT, stdout=stdout, stderr=subprocess.PIPE,
            text=True, timeout=10, check=False,
        )


class LoadGhJsonTests(unittest.TestCase):
    def test_parser_failures_keep_cause(self) -> None:
        if not hasattr(sys, "set_int_max_str_digits"):
            self.skipTest("sys.set_int_max_str_digits needs Python 3.10.7")
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(4300)
        for body, cause in (
            ("[" * 200000, RecursionError),
            ("1" * 5000, ValueError),
            ("{", json.JSONDecodeError),
        ):
            with self.subTest(cause=cause.__name__):
                with self.assertRaises(apply_ruleset.GhError) as raised:
                    apply_ruleset._load_gh_json(body, "test response")
                exc = raised.exception
                self.assertIs(type(exc.__cause__), cause)
                self.assertEqual(
                    str(exc),
                    f"test response: unparseable JSON ({cause.__name__}): "
                    f"{exc.__cause__}",
                )

    def test_valid_object(self) -> None:
        self.assertEqual(apply_ruleset._load_gh_json(json.dumps(LIVE), "ruleset"), LIVE)


class ApplyRulesetTests(unittest.TestCase):
    def test_declared_rules_are_capped(self) -> None:
        oversized = {
            **DECLARED,
            "rules": [{"type": "deletion"}] * (apply_ruleset.MAX_RULESET_RULES + 1),
        }
        expected = (
            f"rules must contain at most {apply_ruleset.MAX_RULESET_RULES} entries"
        )
        self.assertEqual(apply_ruleset.validate_declared(oversized), [expected])

    def test_live_rules_are_capped(self) -> None:
        oversized = {
            **LIVE,
            "rules": [{"type": "deletion"}] * (apply_ruleset.MAX_RULESET_RULES + 1),
        }
        with self.assertRaisesRegex(
            apply_ruleset.GhError,
            f"^ruleset has more than {apply_ruleset.MAX_RULESET_RULES} rules$",
        ):
            apply_ruleset.merge_ruleset(oversized, DECLARED)

    def test_dry_run_reports_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh()
            rc, out, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path)],
                gh,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertIn("copilot_code_review", out)
            puts = [call for call in gh.calls if call[0][:3] == ["api", "-X", "PUT"]]
            self.assertEqual(puts, [])

    def test_apply_merges_and_reads_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            merged = merged_live()
            gh = FakeGh(get_sequence=[LIVE, LIVE, merged])
            rc, out, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path), "--apply"],
                gh,
            )
            self.assertEqual(rc, 0, msg=err)
            self.assertEqual(err, WRITING)
            puts = [call for call in gh.calls if call[0][:3] == ["api", "-X", "PUT"]]
            self.assertEqual(len(puts), 1)
            payload = json.loads(puts[0][1] or "{}")
            types = {rule["type"] for rule in payload["rules"]}
            self.assertIn("copilot_code_review", types)
            pull = next(
                rule for rule in payload["rules"] if rule["type"] == "pull_request"
            )
            self.assertTrue(
                pull["parameters"]["require_extra_approval_for_unattributed_changes"]
            )
            self.assertIn("declared rules match", out)

    def test_apply_reads_history_around_the_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh(get_sequence=[LIVE, LIVE, merged_live()])
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path), "--apply"],
                gh,
            )
            self.assertEqual(rc, 0, msg=err)
            self.assertEqual(err, WRITING)
            self.assertEqual(gh.put.call_count, 1)
            history_calls = [
                i
                for i, (args, _) in enumerate(gh.calls)
                if len(args) == 2 and args[0] == "api" and "/history?" in args[1]
            ]
            self.assertEqual(history_calls, [2, 6])
            ruleset_gets = [
                i
                for i, (args, _) in enumerate(gh.calls)
                if len(args) == 2
                and args[0] == "api"
                and "/rulesets/" in args[1]
                and "?" not in args[1]
            ]
            put_idx = next(
                i
                for i, (args, _) in enumerate(gh.calls)
                if args[:3] == ["api", "-X", "PUT"]
            )
            self.assertLess(history_calls[0], ruleset_gets[1])
            self.assertGreater(history_calls[1], put_idx)

    def assert_apply_failure(self, gh: FakeGh, reason: str, put_count: int) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path), "--apply"], gh
            )
        self.assertEqual(rc, 1)
        self.assertEqual(gh.put.call_count, put_count)
        prefix = WRITING if put_count else ""
        self.assertEqual(err, prefix + reason + "\n" + HISTORY_POINTER)

    def test_deep_readback_reports_history(self) -> None:
        body = "[" * 200000
        with self.assertRaises(RecursionError) as parser:
            json.loads(body)
        self.assert_apply_failure(
            FakeGh(get_sequence=[LIVE, LIVE, body]),
            f"read-back failed: unparseable JSON (RecursionError): {parser.exception}\n"
            "ruleset history shows 1 new version (4101)",
            1,
        )

    def test_oversized_history_integer_reports_pointer(self) -> None:
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(4300)
        body = "1" * 5000
        with self.assertRaises(ValueError) as parser:
            json.loads(body)
        gh = FakeGh(
            get_sequence=[LIVE, LIVE, merged_live()],
            history_sequence=[[97], body],
        )
        self.assert_apply_failure(
            gh,
            "history unreadable (GhError): ruleset history page 1: "
            f"unparseable JSON (ValueError): {parser.exception}",
            1,
        )

    def test_unexpected_readback_error_reports_history(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, LIVE, RuntimeError("lost reply")])
        self.assert_apply_failure(
            gh,
            "read-back failed (RuntimeError): lost reply\n"
            "ruleset history shows 1 new version (4101)",
            1,
        )

    def test_unexpected_history_error_reports_pointer(self) -> None:
        gh = FakeGh(
            get_sequence=[LIVE, LIVE, merged_live()],
            history_sequence=[[97], RuntimeError("lost page")],
        )
        self.assert_apply_failure(gh, "history unreadable (RuntimeError): lost page", 1)

    def test_finding_3_history_uses_actual_cause_and_type(self) -> None:
        class HistoryFailure(apply_ruleset.GhError):
            @property
            def __cause__(self):
                raise ValueError("cannot read cause")

        class TransportFailure(Exception):
            @property
            def __class__(self):
                raise ValueError("cannot read class")

        for cause, label in (
            (ValueError(), "history unreadable (HistoryFailure)"),
            (TransportFailure(), "history unreadable"),
        ):
            with self.subTest(label=label):
                error = HistoryFailure("lost page")
                BaseException.__dict__["__cause__"].__set__(error, cause)
                gh = FakeGh(
                    get_sequence=[LIVE, LIVE, merged_live()],
                    history_sequence=[[97], error],
                )
                # unittest also follows __cause__ when rendering an escaped error.
                try:
                    self.assert_apply_failure(gh, f"{label}: lost page", 1)
                except ValueError as exc:
                    escaped = str(exc)
                else:
                    escaped = None
                self.assertIsNone(escaped)

    def test_finding_4_unprintable_gh_error_before_write(self) -> None:
        class LostReply(apply_ruleset.GhError):
            def __str__(self) -> str:
                raise ValueError("cannot format")

        detail = "LostReply (message unavailable: ValueError)"
        gh = FakeGh(history_sequence=[LostReply()])
        self.assert_apply_failure(gh, f"history unreadable: {detail}", 0)
        gh = FakeGh(fail=LostReply())
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            rc, _, err = run_main(["--file", str(path), "--apply"], gh)
        self.assertEqual((rc, err), (1, detail + "\n"))
        gh.put.assert_not_called()

    def test_finding_5_failed_put_with_closed_stderr(self) -> None:
        captured = io.StringIO()
        err = Mock(wraps=captured)
        gh = FakeGh()

        def fail_put(_: str) -> None:
            err.write.side_effect = BrokenPipeError("stderr closed")
            raise RuntimeError("lost PUT reply")

        gh.put.side_effect = fail_put
        with redirect_stderr(err):
            rc = apply_ruleset._write_and_verify(
                gh, "VMAFx/.github", 7, LIVE, merged_live(), DECLARED
            )
        self.assertEqual(rc, 1)
        gh.put.assert_called_once()
        self.assertEqual(captured.getvalue(), WRITING)

    def test_absent_stderr_blocks_put(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, merged_live()])
        out = io.StringIO()
        with patch.object(sys, "stderr", None), redirect_stdout(out):
            rc = apply_ruleset._write_and_verify(
                gh, "VMAFx/.github", 7, LIVE, merged_live(), DECLARED
            )
        gh.put.assert_not_called()
        self.assertEqual(rc, 1)
        self.assertNotIn("writing ruleset", out.getvalue())

    def test_finding_s9_4_pointer_flushed_before_put(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, merged_live()])

        with (
            tempfile.TemporaryFile(buffering=0) as raw,
            io.TextIOWrapper(
                io.BufferedWriter(raw), encoding="utf-8", newline="\n"
            ) as err,
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            def put(_: str) -> str:
                raw.seek(0)
                self.assertEqual(raw.read(), WRITING.encode())
                return "{}"

            gh.put.side_effect = put
            rc = apply_ruleset._write_and_verify(
                gh, "VMAFx/.github", 7, LIVE, merged_live(), DECLARED
            )
        self.assertEqual(rc, 0)
        gh.put.assert_called_once()

    def test_finding_6_initial_history_runtime_error_propagates(self) -> None:
        gh = FakeGh(history_sequence=[RuntimeError("lost initial page")])
        with self.assertRaisesRegex(RuntimeError, "^lost initial page$"):
            apply_ruleset._write_and_verify(
                gh, "VMAFx/.github", 7, LIVE, merged_live(), DECLARED
            )
        gh.put.assert_not_called()

    def test_unexpected_put_error_reports_history(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, LIVE])
        gh.put.side_effect = RuntimeError("lost PUT reply")
        self.assert_apply_failure(
            gh, "lost PUT reply\nruleset history shows 1 new version (4101)", 1
        )

    def test_write_interrupts_propagate(self) -> None:
        for interrupt in (KeyboardInterrupt(), SystemExit(2)):
            for stage in ("initial history", "put", "readback", "history"):
                with self.subTest(stage=stage, interrupt=type(interrupt).__name__):
                    gh = FakeGh(get_sequence=[LIVE, merged_live()])
                    if stage == "initial history":
                        gh.history.side_effect = interrupt
                    elif stage == "put":
                        gh.put.side_effect = interrupt
                    elif stage == "readback":
                        gh.get.side_effect = [LIVE, interrupt]
                    else:
                        gh.history.side_effect = [[97], interrupt]
                    err = io.StringIO()
                    with (
                        redirect_stderr(err),
                        self.assertRaises(type(interrupt)) as raised,
                    ):
                        apply_ruleset._write_and_verify(
                            gh, "VMAFx/.github", 7, LIVE, merged_live(), DECLARED
                        )
                    self.assertIs(raised.exception, interrupt)
                    put_count = 0 if stage == "initial history" else 1
                    self.assertEqual(gh.put.call_count, put_count)
                    self.assertEqual(err.getvalue(), WRITING if put_count else "")

    def test_unprintable_readback_error_reports_history(self) -> None:
        class LostReply(Exception):
            def __str__(self) -> str:
                raise ValueError("cannot format")

        gh = FakeGh(get_sequence=[LIVE, LIVE, LostReply()])
        self.assert_apply_failure(
            gh,
            "read-back failed (LostReply): LostReply "
            "(message unavailable: ValueError)\n"
            "ruleset history shows 1 new version (4101)",
            1,
        )

    def test_history_error_after_fresh_get_refusal_propagates(self) -> None:
        gh = FakeGh(
            get_sequence=[{**LIVE, "enforcement": "disabled"}],
            history_sequence=[[97], RuntimeError("lost page")],
        )
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaisesRegex(RuntimeError, "^lost page$"):
            apply_ruleset._write_and_verify(
                gh, "VMAFx/.github", 7, LIVE, merged_live(), DECLARED
            )
        gh.put.assert_not_called()
        self.assertEqual(err.getvalue(), "")

    def test_unprintable_formatting_error_leaves_bare_name(self) -> None:
        class NoName(type):
            @property
            def __name__(cls) -> str:
                raise ValueError("cannot read class name")

        class FormattingError(Exception, metaclass=NoName):
            pass

        class LostReply(Exception):
            def __str__(self) -> str:
                raise FormattingError()

        self.assertEqual(apply_ruleset._describe(LostReply()), "LostReply")

    def test_unserializable_payload_writes_nothing(self) -> None:
        desired = merged_live()
        desired["rules"][-1]["parameters"]["bad"] = object()
        gh = FakeGh()
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(TypeError):
            apply_ruleset._write_and_verify(
                gh, "VMAFx/.github", 7, LIVE, desired, DECLARED
            )
        gh.put.assert_not_called()
        self.assertEqual(err.getvalue(), "")

    def test_finding_2_cli_closed_pipe_returns_failure(self) -> None:
        launch = (
            "from tests.ruleset.test_apply_ruleset import run_cli_with_fake_gh; "
            "run_cli_with_fake_gh()"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, "wb") as pipe:
                result = subprocess.run(
                    [
                        sys.executable, "-E", "-B", "-c", launch, "--apply",
                        "--repo", "VMAFx/.github", "--file", str(path),
                    ],
                    cwd=REPO_ROOT,
                    stdout=pipe,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=10,
                    check=False,
                )
        self.assertEqual(result.returncode, 1, msg=result.stderr)
        self.assertEqual(
            result.stderr,
            WRITING + "could not write read-back result to stdout\n"
            "ruleset history shows 1 new version (4101)\n" + HISTORY_POINTER,
        )

    def test_finding_s9_1_broken_stderr_after_pointer(self) -> None:
        result = run_fake_cli_child("--apply", scenario="broken stderr")
        self.assertEqual(result.returncode, 1, msg=result.stderr)
        self.assertEqual(result.stderr, WRITING)

    @unittest.skipUnless(os.name == "posix", "closing stderr at launch requires sh")
    def test_closed_stderr_at_launch_blocks_put(self) -> None:
        result = run_fake_cli_child("--apply", close_stderr=True, scenario="mark PUT")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("PUT sent", result.stdout)
        self.assertNotIn("writing ruleset", result.stdout)

    @unittest.skipUnless(os.name == "posix", "closing stdout at launch requires sh")
    def test_finding_s9_2_absent_stdout_success(self) -> None:
        applied = run_fake_cli_child("--apply", close_stdout=True)
        self.assertEqual(applied.returncode, 1, msg=applied.stderr)
        self.assertEqual(
            applied.stderr,
            WRITING + "could not write read-back result to stdout\n"
            "ruleset history shows 1 new version (4101)\n" + HISTORY_POINTER,
        )
        # The dry run returns zero from main, so stream settlement decides its status.
        dry_run = run_fake_cli_child(close_stdout=True)
        self.assertEqual(dry_run.returncode, 1, msg=dry_run.stderr)
        self.assertEqual(dry_run.stderr, "")

    @unittest.skipUnless(os.name == "posix", "closing stdout at launch requires sh")
    def test_finding_s9_2_absent_stdout_traceback(self) -> None:
        result = run_fake_cli_child(close_stdout=True, scenario="unexpected error")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.count("Traceback (most recent call last):\n"), 1)
        self.assertEqual(result.stderr.count("RuntimeError: unexpected ruleset failure\n"), 1)
        self.assertEqual(
            result.stderr.splitlines()[-1], "RuntimeError: unexpected ruleset failure"
        )

    def test_finding_s9_2_help_closed_pipe(self) -> None:
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            result = run_fake_cli_child("--help", stdout=pipe.fileno())
        self.assertEqual(result.returncode, 1, msg=result.stderr)

    def test_finding_s9_2_argparse_status(self) -> None:
        help_text = run_fake_cli_child("--help")
        self.assertEqual(help_text.returncode, 0, msg=help_text.stderr)
        self.assertIn("usage:", help_text.stdout)
        unknown = run_fake_cli_child("--no-such-option")
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("unrecognized arguments: --no-such-option", unknown.stderr)

    def test_finding_s9_2_system_exit_codes(self) -> None:
        for code, status in (
            (None, 0), (0, 0), (42, 42), (255, 255), (256, 1), (-1, 1),
            (1 << 100, 1), (True, 1), ("message", 1),
        ):
            with self.subTest(code=code), patch.object(
                apply_ruleset, "main", side_effect=SystemExit(code)
            ):
                self.assertEqual(apply_ruleset._cli([]), status)

    def test_finding_2_closed_stdout_reports_history(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, merged_live()])
        out = io.StringIO()
        out.close()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = apply_ruleset._write_and_verify(
                gh, "VMAFx/.github", 7, LIVE, merged_live(), DECLARED
            )
        self.assertEqual(rc, 1)
        gh.put.assert_called_once()
        self.assertEqual(
            err.getvalue(),
            WRITING + "could not write read-back result to stdout\n"
            "ruleset history shows 1 new version (4101)\n" + HISTORY_POINTER,
        )

    def test_broken_success_output_reports_history(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, merged_live()])
        out = Mock()
        out.write.side_effect = BrokenPipeError("pipe closed")
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = apply_ruleset._write_and_verify(
                gh, "VMAFx/.github", 7, LIVE, merged_live(), DECLARED
            )
        self.assertEqual(rc, 1)
        gh.put.assert_called_once()
        self.assertEqual(
            err.getvalue(),
            WRITING + "could not write read-back result to stdout\n"
            "ruleset history shows 1 new version (4101)\n" + HISTORY_POINTER,
        )

    def test_broken_success_output_and_stderr_return_failure(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, merged_live()])
        captured = io.StringIO()
        err = Mock(wraps=captured)

        def close_outputs(_: str) -> None:
            err.write.side_effect = BrokenPipeError("stderr closed")
            raise BrokenPipeError("stdout closed")

        out = Mock()
        out.write.side_effect = close_outputs
        with redirect_stdout(out), redirect_stderr(err):
            rc = apply_ruleset._write_and_verify(
                gh, "VMAFx/.github", 7, LIVE, merged_live(), DECLARED
            )
        self.assertEqual(rc, 1)
        gh.put.assert_called_once()
        self.assertEqual(captured.getvalue(), WRITING)

    def test_foreign_write_before_put_stops(self) -> None:
        gh = FakeGh(
            get_sequence=[LIVE, LIVE, merged_live()],
            history_sequence=[[97], [7303, 4101, 97]],
        )
        self.assert_apply_failure(
            gh, "ruleset history shows 2 new versions (4101, 7303)", 1
        )

    def test_foreign_write_after_put_reports_mismatch(self) -> None:
        foreign = merged_live()
        foreign["rules"] = [
            rule for rule in foreign["rules"] if rule["type"] != "copilot_code_review"
        ]
        foreign["rules"].append({"type": "creation"})
        gh = FakeGh(
            get_sequence=[LIVE, LIVE, foreign],
            history_sequence=[[97], [7303, 4101, 97]],
        )
        self.assert_apply_failure(
            gh,
            "rule copilot_code_review: missing after read-back\n"
            "ruleset history shows 2 new versions (4101, 7303)",
            1,
        )

    def test_unreadable_history_writes_nothing(self) -> None:
        gh = FakeGh(history_sequence=[apply_ruleset.GhError("history failed")])
        self.assert_apply_failure(gh, "history unreadable: history failed", 0)
        gh.get.assert_called_once()

    def test_failed_fresh_get_writes_nothing(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, apply_ruleset.GhError("fresh GET failed")])
        self.assert_apply_failure(
            gh, "fresh GET failed\nruleset history shows 1 new version (4101)", 0
        )

    def test_failed_put_reports_history_endpoint(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, LIVE], history_sequence=[[4101], [4101]])
        gh.put.side_effect = apply_ruleset.GhError("PUT failed")
        self.assert_apply_failure(gh, f"PUT failed\n{NO_NEW_VERSION}", 1)

    def test_put_timeout_reports_new_version(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, LIVE], history_sequence=[[4101], [7303, 4101]])
        gh.put.side_effect = apply_ruleset.GhError("PUT timed out")
        self.assert_apply_failure(
            gh, "PUT timed out\nruleset history shows 1 new version (7303)", 1
        )

    def test_malformed_readback_reports_new_version(self) -> None:
        cases = (
            ({"rules": None}, "rules must be a list"),
            ({}, "rules must be a list"),
            ({"rules": [None]}, "rules[0] must be an object"),
            ({"rules": [{"type": 1}]}, "rules[0] must have a string type"),
            ([], "expected an object"),
        )
        for readback, detail in cases:
            with self.subTest(readback=readback):
                gh = FakeGh(
                    get_sequence=[LIVE, LIVE, readback],
                    history_sequence=[[4101], [7303, 4101]],
                )
                self.assert_apply_failure(
                    gh,
                    f"malformed ruleset read-back: {detail}\n"
                    "ruleset history shows 1 new version (7303)",
                    1,
                )

    def test_failed_readback_and_history_report_both_errors(self) -> None:
        gh = FakeGh(
            get_sequence=[LIVE, LIVE, apply_ruleset.GhError("GET failed")],
            history_sequence=[[4101], apply_ruleset.GhError("history failed")],
        )
        self.assert_apply_failure(
            gh, "GET failed\nhistory unreadable: history failed", 1
        )

    def test_finding_s9_5_rejects_oversized_page(self) -> None:
        gh = FakeGh(history_sequence=[list(range(101)), []])
        with self.assertRaisesRegex(
            apply_ruleset.GhError, "^ruleset history page 1 exceeds 100 entries$"
        ):
            apply_ruleset.fetch_history_ids(gh, "VMAFx/.github", 7)
        gh.history.assert_called_once_with(1)

    def test_finding_s9_5_full_then_short_page(self) -> None:
        gh = FakeGh(history_sequence=[list(range(100)), [100]])
        ids = apply_ruleset.fetch_history_ids(gh, "VMAFx/.github", 7)
        self.assertEqual(ids, set(range(101)))
        self.assertEqual(gh.history.call_args_list, [call(1), call(2)])

    def test_history_version_repeated_across_pages_fails(self) -> None:
        gh = FakeGh(history_sequence=[list(range(100)), [99, 100]])
        with self.assertRaisesRegex(
            apply_ruleset.GhError, "^ruleset history repeated a version across pages$"
        ):
            apply_ruleset.fetch_history_ids(gh, "VMAFx/.github", 7)
        self.assertEqual(gh.history.call_args_list, [call(1), call(2)])

    def test_reports_new_version_on_second_history_page(self) -> None:
        first_page = list(range(100))
        gh = FakeGh(
            get_sequence=[LIVE, LIVE, apply_ruleset.GhError("GET failed")],
            history_sequence=[
                first_page, [101, 102, 4101], first_page, [102, 4101, 7303]
            ],
        )
        self.assert_apply_failure(
            gh, "GET failed\nruleset history shows 1 new version (7303)", 1
        )
        self.assertEqual(
            gh.history.call_args_list, [call(1), call(2), call(1), call(2)]
        )

    def test_full_tenth_history_page_is_unreadable(self) -> None:
        full_pages = [list(range(start, start + 100)) for start in range(0, 1000, 100)]
        reason = "history unreadable: history longer than 10 pages"
        for put_count in (0, 1):
            with self.subTest(put_count=put_count):
                before = [[4101]] if put_count else []
                gh = FakeGh(
                    get_sequence=[LIVE, LIVE, merged_live()],
                    history_sequence=before + full_pages,
                )
                self.assert_apply_failure(gh, reason, put_count)
                initial_calls = [call(1)] if put_count else []
                self.assertEqual(
                    gh.history.call_args_list,
                    initial_calls + [call(page) for page in range(1, 11)],
                )

    def test_failed_readback_reports_new_version(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, LIVE, apply_ruleset.GhError("GET failed")])
        self.assert_apply_failure(
            gh, "GET failed\nruleset history shows 1 new version (4101)", 1
        )

    def test_failed_history_after_put_reports_error(self) -> None:
        gh = FakeGh(
            get_sequence=[LIVE, LIVE, merged_live()],
            history_sequence=[[97], apply_ruleset.GhError("history failed")],
        )
        self.assert_apply_failure(gh, "history unreadable: history failed", 1)

    def test_write_without_new_history_version_fails(self) -> None:
        gh = FakeGh(
            get_sequence=[LIVE, LIVE, merged_live()], history_sequence=[[97], [97]]
        )
        self.assert_apply_failure(gh, NO_NEW_VERSION, 1)

    def test_dry_run_reads_no_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh()
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path)],
                gh,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            history_calls = [call for call in gh.calls if "/history" in call[0][1]]
            self.assertEqual(history_calls, [])

    def test_live_only_rule_is_kept(self) -> None:
        live = json.loads(json.dumps(LIVE))
        live["rules"].append({"type": "creation"})
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            merged = apply_ruleset.merge_ruleset(live, DECLARED)
            gh = FakeGh(get_sequence=[live, live, merged])
            rc, out, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path), "--apply"],
                gh,
            )
            self.assertEqual(rc, 0, msg=err)
            self.assertEqual(err, WRITING)
            puts = [call for call in gh.calls if call[0][:3] == ["api", "-X", "PUT"]]
            self.assertEqual(len(puts), 1)
            payload = json.loads(puts[0][1] or "{}")
            types = {rule["type"] for rule in payload["rules"]}
            self.assertIn("creation", types)
            self.assertIn("kept live rule not in the file: creation", out)

    def test_merge_refuses_multiple_live_rules_of_a_declared_type(self) -> None:
        live = json.loads(json.dumps(LIVE))
        live["rules"].append(
            {
                "type": "pull_request",
                "parameters": {"required_approving_review_count": 1},
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh(get_sequence=[live, live])
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path), "--apply"],
                gh,
            )
        self.assertEqual(rc, 1)
        self.assertIn("more than one live rule of type pull_request", err)
        self.assertEqual(gh.put.call_count, 0)

    def test_already_matching_writes_nothing(self) -> None:
        merged = merged_live()
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh(get_sequence=[merged])
            rc, out, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path)],
                gh,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertIn("already matches", out)
            puts = [call for call in gh.calls if call[0][:3] == ["api", "-X", "PUT"]]
            self.assertEqual(puts, [])

    def test_readback_mismatch_fails(self) -> None:
        gh = FakeGh(get_sequence=[LIVE, LIVE, LIVE])
        self.assert_apply_failure(
            gh,
            "rule copilot_code_review: missing after read-back\n"
            "ruleset history shows 1 new version (4101)",
            1,
        )

    def test_missing_ruleset_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh(list_payload=[])
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path)],
                gh,
            )
            self.assertEqual(rc, 1)
            self.assertIn("no live ruleset", err)
            puts = [call for call in gh.calls if call[0][:3] == ["api", "-X", "PUT"]]
            self.assertEqual(puts, [])

    def test_duplicate_ruleset_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh(
                list_payload=[
                    {"id": 7, "name": TOP["name"]},
                    {"id": 8, "name": TOP["name"]},
                ]
            )
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path)],
                gh,
            )
            self.assertEqual(rc, 1)
            self.assertIn("more than one live ruleset", err)
            puts = [call for call in gh.calls if call[0][:3] == ["api", "-X", "PUT"]]
            self.assertEqual(puts, [])

    def test_non_json_api_answer_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh(bad_json=True)
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path)],
                gh,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(
                err,
                "ruleset list: unparseable JSON (JSONDecodeError): "
                "Expecting value: line 1 column 1 (char 0)\n",
            )
            puts = [call for call in gh.calls if call[0][:3] == ["api", "-X", "PUT"]]
            self.assertEqual(puts, [])

    def test_gh_failure_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh(fail=apply_ruleset.GhError("list failed"))
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path)],
                gh,
            )
            self.assertEqual(rc, 1)
            self.assertIn("list failed", err)

    def test_live_change_since_snapshot_writes_nothing(self) -> None:
        snapshot = json.loads(json.dumps(LIVE))
        snapshot["rules"] = [
            r for r in snapshot["rules"] if r["type"] != "required_signatures"
        ]
        re_read = json.loads(json.dumps(LIVE))
        gh = FakeGh(get_sequence=[snapshot, re_read])
        self.assert_apply_failure(gh, SNAPSHOT_REFUSAL, 0)

    def test_changed_snapshot_with_unchanged_history(self) -> None:
        fresh = {**LIVE, "enforcement": "disabled"}
        gh = FakeGh(get_sequence=[LIVE, fresh], history_sequence=[[97], [97]])
        self.assert_apply_failure(gh, f"{REFUSAL_LINE}\n{NO_NEW_VERSION}", 0)

    def test_live_change_in_top_level_field_writes_nothing(self) -> None:
        re_read = json.loads(json.dumps(LIVE))
        re_read["bypass_actors"] = []
        gh = FakeGh(get_sequence=[LIVE, re_read])
        self.assert_apply_failure(gh, SNAPSHOT_REFUSAL, 0)

    def test_readback_missing_live_only_rule_fails(self) -> None:
        live = json.loads(json.dumps(LIVE))
        live["rules"].append({"type": "creation"})
        readback = json.loads(json.dumps(live))
        readback["rules"] = [r for r in readback["rules"] if r["type"] != "creation"]
        gh = FakeGh(get_sequence=[live, live, readback])
        self.assert_apply_failure(
            gh,
            "rule copilot_code_review: missing after read-back\n"
            "rule creation: live-only rule from the snapshot missing after read-back\n"
            "ruleset history shows 1 new version (4101)",
            1,
        )

    def test_readback_changed_live_only_parameters_fails(self) -> None:
        live = json.loads(json.dumps(LIVE))
        live["rules"].append(
            {
                "type": "creation",
                "parameters": {"enabled": True},
            }
        )
        readback = json.loads(json.dumps(live))
        creation = next(r for r in readback["rules"] if r["type"] == "creation")
        creation["parameters"] = {"enabled": False}
        gh = FakeGh(get_sequence=[live, live, readback])
        self.assert_apply_failure(
            gh,
            "rule copilot_code_review: missing after read-back\n"
            "rule creation: live-only parameters changed after read-back\n"
            "ruleset history shows 1 new version (4101)",
            1,
        )

    def test_readback_accepts_two_live_only_rules_of_one_type(self) -> None:
        live = json.loads(json.dumps(LIVE))
        live["rules"].extend(
            [
                {
                    "type": "commit_message_pattern",
                    "parameters": {"pattern": "^first"},
                },
                {
                    "type": "commit_message_pattern",
                    "parameters": {"pattern": "^second"},
                },
            ]
        )
        merged = apply_ruleset.merge_ruleset(live, DECLARED)
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            gh = FakeGh(get_sequence=[live, live, merged])
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path), "--apply"],
                gh,
            )
        self.assertEqual(rc, 0, msg=err)
        self.assertEqual(err, WRITING)

    def test_readback_lost_live_only_parameter_on_declared_rule_fails(self) -> None:
        readback = merged_live()
        pull_request = next(r for r in readback["rules"] if r["type"] == "pull_request")
        del pull_request["parameters"][
            "require_extra_approval_for_unattributed_changes"
        ]
        gh = FakeGh(get_sequence=[LIVE, LIVE, readback])
        self.assert_apply_failure(
            gh,
            "rule pull_request: live-only parameter "
            "require_extra_approval_for_unattributed_changes changed after read-back\n"
            "ruleset history shows 1 new version (4101)",
            1,
        )

    def test_server_metadata_change_still_writes(self) -> None:
        re_read = {**LIVE, "id": 99, "updated_at": "2026-01-01T00:00:00Z"}
        with tempfile.TemporaryDirectory() as tmp:
            path = write_json(tmp, "ruleset.json", DECLARED)
            merged = merged_live()
            gh = FakeGh(get_sequence=[LIVE, re_read, merged])
            rc, out, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path), "--apply"],
                gh,
            )
            self.assertEqual(rc, 0, msg=err)
            self.assertEqual(err, WRITING)
            puts = [call for call in gh.calls if call[0][:3] == ["api", "-X", "PUT"]]
            self.assertEqual(len(puts), 1)
            self.assertIn("declared rules match", out)

    def test_malformed_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            broken = {**TOP}
            path = write_json(tmp, "ruleset.json", broken)
            gh = FakeGh()
            rc, _, err = run_main(
                ["--repo", "VMAFx/.github", "--file", str(path)],
                gh,
            )
            self.assertEqual(rc, 1)
            self.assertIn("rules", err)
            self.assertEqual(gh.calls, [])


class RunGhTests(unittest.TestCase):
    def test_passes_arg_list_without_shell_or_executable(self) -> None:
        result = subprocess.CompletedProcess(["gh", "api", "x"], 0, b"ok", b"")
        with patch.object(subprocess, "run", return_value=result) as run:
            out = apply_ruleset.run_gh(["api", "x"])
        self.assertEqual(out, "ok")
        run.assert_called_once()
        self.assertEqual(run.call_args.args, (["gh", "api", "x"],))
        self.assertIs(type(run.call_args.args[0]), list)
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertNotIn("executable", run.call_args.kwargs)

    def test_empty_args_runs_bare_gh(self) -> None:
        result = subprocess.CompletedProcess(["gh"], 0, b"", b"")
        with patch.object(subprocess, "run", return_value=result) as run:
            self.assertEqual(apply_ruleset.run_gh([]), "")
        run.assert_called_once()
        self.assertEqual(run.call_args.args, (["gh"],))
        self.assertIs(type(run.call_args.args[0]), list)

    def test_shell_metacharacters_passed_unchanged(self) -> None:
        expected = ["gh", "api", "x; echo injected && id"]
        result = subprocess.CompletedProcess(expected, 0, b"", b"")
        with patch.object(subprocess, "run", return_value=result) as run:
            self.assertEqual(apply_ruleset.run_gh(["api", "x; echo injected && id"]), "")
        run.assert_called_once()
        self.assertEqual(run.call_args.args, (expected,))
        self.assertEqual(len(run.call_args.args[0]), 3)
        self.assertEqual(run.call_args.args[0][2], "x; echo injected && id")
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_invalid_utf8_stdout(self) -> None:
        cmd = ["gh", "api", "test"]
        result = subprocess.CompletedProcess(cmd, 0, b'{"name": "\xff"}', b"")
        with (
            patch.object(subprocess, "run", return_value=result),
            self.assertRaises(apply_ruleset.GhError) as raised,
        ):
            apply_ruleset.run_gh(cmd[1:])
        self.assertIn("stdout is not valid UTF-8", str(raised.exception))

    def test_invalid_utf8_stderr(self) -> None:
        cmd = ["gh", "api", "test"]
        result = subprocess.CompletedProcess(cmd, 1, b"", b"\xff boom")
        with (
            patch.object(subprocess, "run", return_value=result),
            self.assertRaises(apply_ruleset.GhError) as raised,
        ):
            apply_ruleset.run_gh(cmd[1:])
        self.assertEqual(
            str(raised.exception), f"command: {cmd!r}\nstderr: \ufffd boom"
        )

    def test_binary_stdin(self) -> None:
        cmd = ["gh", "api", "test"]
        result = subprocess.CompletedProcess(cmd, 0, b"", b"")
        with patch.object(subprocess, "run", return_value=result) as run:
            apply_ruleset.run_gh(cmd[1:], stdin="{}")
        self.assertEqual(run.call_args.kwargs["input"], b"{}")
        self.assertNotIn("text", run.call_args.kwargs)

    def test_timeout_and_launch_error_include_command_and_cause(self) -> None:
        cmd = ["gh", "api", "repos/VMAFx/.github/rulesets/7"]
        for cause in (subprocess.TimeoutExpired(cmd, 60), FileNotFoundError("no gh")):
            with self.subTest(cause=cause):
                with (
                    patch.object(subprocess, "run", side_effect=cause),
                    self.assertRaises(apply_ruleset.GhError) as raised,
                ):
                    apply_ruleset.run_gh(cmd[1:])
                self.assertEqual(str(raised.exception), f"command: {cmd!r}\n{cause}")
                self.assertIs(raised.exception.__cause__, cause)

    def test_keyboard_interrupt_passes_through(self) -> None:
        interrupt = KeyboardInterrupt()
        with (
            patch.object(subprocess, "run", side_effect=interrupt),
            self.assertRaises(KeyboardInterrupt) as raised,
        ):
            apply_ruleset.run_gh(["api", "repos/VMAFx/.github/rulesets/7"])
        self.assertIs(raised.exception, interrupt)


class EmitTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "nonblocking pipes require POSIX")
    def test_full_nonblocking_unbuffered_pipe_returns_false(self) -> None:
        reader, writer = os.pipe()
        with (
            os.fdopen(reader, "rb"),
            io.TextIOWrapper(
                io.FileIO(writer, "w"), encoding="utf-8", write_through=True
            ) as stream,
        ):
            os.set_blocking(writer, False)
            chunk = b"x" * 65536
            for _ in range(4096):
                try:
                    os.write(writer, chunk)
                except BlockingIOError:
                    break
            with self.assertRaises(BlockingIOError):
                os.write(writer, b"x")
            self.assertFalse(apply_ruleset._emit(stream, "x"))

    @unittest.skipUnless(os.name == "posix", "blocking pipe deadline requires POSIX")
    def test_stalled_blocking_pipe_returns_false_within_deadline(self) -> None:
        script = """
import importlib.util
import io
import os
import sys
import time

spec = importlib.util.spec_from_file_location("apply_ruleset", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

reader, writer = os.pipe()
stream = io.TextIOWrapper(
    io.BufferedWriter(io.FileIO(writer, "w")), encoding="utf-8", newline="\\n"
)
os.set_blocking(writer, False)
chunk = b"x" * 65536
while True:
    try:
        os.write(writer, chunk)
    except BlockingIOError:
        break
os.set_blocking(writer, True)
stream.write("earlier ")

started = time.monotonic()
result = module._emit(stream, "pointer")
elapsed = time.monotonic() - started
os.write(1, f"{result} {elapsed:.2f}\\n".encode())
os._exit(0)
"""
        completed = subprocess.run(
            [sys.executable, "-I", "-B", "-c", script, str(SCRIPT_PATH)],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result, elapsed = completed.stdout.split()
        self.assertEqual(result, "False")
        self.assertLess(float(elapsed), 2.0, f"emit took {elapsed}s")

    def test_pipe_with_room_delivers_exact_line(self) -> None:
        reader, writer = os.pipe()
        text = "history pointer"
        with os.fdopen(reader, "r", encoding="utf-8", newline="") as pipe_in:
            with io.TextIOWrapper(
                io.FileIO(writer, "w"), encoding="utf-8", write_through=True
            ) as stream:
                self.assertTrue(apply_ruleset._emit(stream, text))
            self.assertEqual(pipe_in.read(), text + "\n")

    def test_descriptor_backslashreplace_encodes_unrepresentable_text(self) -> None:
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as pipe_in:
            with io.TextIOWrapper(
                io.FileIO(writer, "w"), encoding="ascii", write_through=True
            ) as stream:
                self.assertTrue(apply_ruleset._emit(stream, "caf\u00e9"))
            self.assertEqual(pipe_in.read(), b"caf\\xe9\n")

    def test_descriptor_partial_and_zero_writes(self) -> None:
        reader, writer = os.pipe()
        real_write = os.write
        text = "partial \u00e9"
        expected = (text + "\n").encode("utf-8")

        def write_one_byte(fd: int, data: bytes | memoryview) -> int:
            return real_write(fd, memoryview(data)[:1])

        with os.fdopen(reader, "rb") as pipe_in:
            with io.TextIOWrapper(
                io.FileIO(writer, "w"), encoding="utf-8", write_through=True
            ) as stream:
                with patch("os.write", side_effect=write_one_byte) as single_byte:
                    self.assertTrue(apply_ruleset._emit(stream, text))
                self.assertEqual(single_byte.call_count, len(expected))
                with patch("os.write", return_value=0) as zero_write:
                    self.assertFalse(apply_ruleset._emit(stream, text))
                zero_write.assert_called_once()
            self.assertEqual(pipe_in.read(), expected)

    def test_buffered_text_flushes_before_emitted_line(self) -> None:
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as pipe_in:
            with io.TextIOWrapper(
                io.BufferedWriter(io.FileIO(writer, "w")),
                encoding="utf-8",
                newline="\n",
            ) as stream:
                stream.write("earlier ")
                self.assertTrue(apply_ruleset._emit(stream, "emitted"))
                self.assertEqual(os.read(reader, 4096), b"earlier emitted\n")
            self.assertEqual(pipe_in.read(), b"")


class ExitStatusTests(unittest.TestCase):
    def test_lying_int_subclass_returns_one(self) -> None:
        class Lying(int):
            def __le__(self, _other: object) -> bool:
                return True

            def __ge__(self, _other: object) -> bool:
                return True

            def __index__(self) -> int:
                return 0

        result = apply_ruleset._exit_status(Lying(256))
        self.assertEqual(result, 1)
        self.assertIs(type(result), int)

    def test_exit_status_values_and_exact_int_type(self) -> None:
        class SubInt(int):
            pass

        cases: tuple[tuple[object, int], ...] = (
            (SubInt(3), 3),
            (False, 0),
            (True, 1),
            (0, 0),
            (255, 255),
            (256, 1),
            (-1, 1),
            (None, 0),
            ("x", 1),
        )
        for code, expected in cases:
            with self.subTest(code=repr(code), kind=type(code).__name__):
                result = apply_ruleset._exit_status(code)
                self.assertIs(type(result), int)
                self.assertEqual(result, expected)


if __name__ == "__main__":
    unittest.main()
