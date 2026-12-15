#!/usr/bin/env python3
# Copyright 2026 The Bazel Authors. All rights reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for apply_result.py."""

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import apply_result
import scan_common


def _ok_proc(stdout=""):
    proc = MagicMock()
    proc.returncode = 0
    proc.stdout = stdout
    proc.stderr = ""
    return proc


class ApplyResultTest(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp_dir.name)
        self.old_cwd = os.getcwd()
        os.chdir(self.root)
        (self.root / ".gemini").mkdir()
        (self.root / "gemini-artifacts").mkdir()
        self.output_file = self.root / "github_output.txt"
        self.summary_file = self.root / "github_summary.md"
        self.head_sha = "a" * 40
        self._write_context()

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.tmp_dir.cleanup()

    def _write_context(self, **overrides):
        ctx = {
            "repository": "bazelbuild/bazel",
            "workspace_root": str(self.root),
            "pull_request_number": 33430,
            "head_sha": self.head_sha,
            "run_id": "987654",
            "status_context": "bazelci/security-scan",
            "bypass_label": "presubmit-auto-run",
            "has_bypass_label": False,
            "pr_author": "external-user",
            "trusted_author": False,
            "files_truncated": False,
            "diff_truncated": False,
            "has_unsafe_paths": False,
        }
        ctx.update(overrides)
        (self.root / ".gemini/context.json").write_text(
            json.dumps(ctx), encoding="utf-8"
        )

    def _write_stdout(self, payload, *, structured=True, status="SUCCESS", denied_actions=None):
        envelope = {
            "status": status,
            "duration_seconds": 8.4,
        }
        if denied_actions is not None:
            envelope["denied_actions"] = denied_actions
        if structured:
            envelope["structured_output"] = payload
            envelope["response"] = ""
        else:
            envelope["response"] = payload
        (self.root / "gemini-artifacts/stdout.log").write_text(
            json.dumps(envelope), encoding="utf-8"
        )

    def _read_outputs(self):
        if not self.output_file.is_file():
            return {}
        out = {}
        for line in self.output_file.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k] = v
        return out

    def _base_env(self, **overrides):
        env = {
            "COMMENT_ON_CONCERN": "true",
            "FAIL_ON_CONCERN": "false",
            "CLI_FAILED": "false",
            "GITHUB_OUTPUT": str(self.output_file),
            "GITHUB_STEP_SUMMARY": str(self.summary_file),
        }
        env.update(overrides)
        return env

    def test_pending_mode_publishes_pending_status(self):
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main(["--pending"])

        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        method, endpoint, payload = calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(endpoint, f"repos/bazelbuild/bazel/statuses/{self.head_sha}")
        self.assertEqual(payload["state"], "pending")
        self.assertEqual(payload["context"], "bazelci/security-scan")
        self.assertIn("/actions/runs/987654", payload["target_url"])

    def test_bypass_mode_trusted_author_publishes_success(self):
        self._write_context(
            trusted_author=True,
            bypass_reason="trusted_author",
            pr_author="maintainer",
            status_context="custom/security",
        )
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            if method == "GET" and endpoint.endswith("/pulls/33430"):
                return _ok_proc(
                    json.dumps(
                        {
                            "state": "open",
                            "head": {"sha": self.head_sha},
                            "labels": [],
                        }
                    )
                )
            if method == "GET" and endpoint == "user":
                return _ok_proc(json.dumps({"login": "bazel-io"}))
            if method == "GET" and "/comments" in endpoint:
                return _ok_proc("")
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main(["--bypass"])

        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["verdict"], "TRUSTED")
        self.assertEqual(outputs["commit_status"], "success")
        status_calls = [c for c in calls if "/statuses/" in c[1]]
        self.assertEqual(len(status_calls), 1)
        self.assertEqual(status_calls[0][2]["state"], "success")
        self.assertEqual(status_calls[0][2]["context"], "custom/security")
        self.assertIn("trusted author", status_calls[0][2]["description"])

    def test_bypass_mode_manual_label_publishes_success_and_never_modifies_labels(self):
        self._write_context(
            bypass_reason="label",
            bypass_label="presubmit-auto-run",
            has_bypass_label=True,
        )
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            if method == "GET" and endpoint.endswith("/pulls/33430"):
                return _ok_proc(
                    json.dumps(
                        {
                            "state": "open",
                            "head": {"sha": self.head_sha},
                            "labels": [{"name": "presubmit-auto-run"}],
                        }
                    )
                )
            if method == "GET" and endpoint == "user":
                return _ok_proc(json.dumps({"login": "bazel-io"}))
            if method == "GET" and "/comments" in endpoint:
                return _ok_proc(
                    json.dumps(
                        {
                            "id": 99,
                            "user": {"login": "bazel-io"},
                            "body": f"{scan_common.COMMENT_MARKER}\nPrior concern",
                        }
                    )
                    + "\n"
                )
            return _ok_proc(json.dumps({"html_url": "https://github.com/comment/99"}))

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main(["--bypass"])

        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["verdict"], "BYPASSED")
        self.assertEqual(outputs["commit_status"], "success")
        self.assertFalse(any("/labels" in c[1] for c in calls))
        patch_calls = [c for c in calls if c[0] == "PATCH" and c[1].endswith("/comments/99")]
        self.assertEqual(len(patch_calls), 1)
        self.assertIn("Cleared", patch_calls[0][2]["body"])

    def test_bypass_mode_refuses_to_stamp_when_label_removed_or_head_sha_changed(self):
        self._write_context(
            bypass_reason="label",
            bypass_label="presubmit-auto-run",
            has_bypass_label=True,
        )
        # Case 1: label removed.
        calls = []

        def fake_removed(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            return _ok_proc(
                json.dumps({"state": "open", "head": {"sha": self.head_sha}, "labels": []})
            )

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_removed
        ):
            rc = apply_result.main(["--bypass"])
        self.assertEqual(rc, 0)
        self.assertEqual(self._read_outputs()["verdict"], "SKIPPED")
        self.assertFalse(any("/statuses/" in c[1] for c in calls))

        # Case 2: head SHA changed (TOCTOU force-push after labeling).
        self.output_file.unlink()
        calls.clear()

        def fake_head_changed(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            return _ok_proc(
                json.dumps(
                    {
                        "state": "open",
                        "head": {"sha": "b" * 40},
                        "labels": [{"name": "presubmit-auto-run"}],
                    }
                )
            )

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_head_changed
        ):
            rc = apply_result.main(["--bypass"])
        self.assertEqual(rc, 0)
        self.assertEqual(self._read_outputs()["verdict"], "SKIPPED")
        self.assertFalse(any("/statuses/" in c[1] for c in calls))

    def test_missing_key_mode_publishes_error_status(self):
        self._write_context(missing_api_key=True)
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main(["--missing-key"])

        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["verdict"], "SKIPPED")
        self.assertEqual(outputs["commit_status"], "error")
        self.assertEqual(calls[0][2]["state"], "error")

    def test_safe_verdict_publishes_success_status_and_clears_github_app_bot_comment(self):
        self._write_stdout(
            {
                "verdict": "SAFE",
                "confidence": "HIGH",
                "summary": "Routine unit test addition with no CI security concerns.",
                "findings": [],
            }
        )
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            if method == "GET" and endpoint.endswith("/pulls/33430"):
                return _ok_proc(
                    json.dumps(
                        {
                            "state": "open",
                            "head": {"sha": self.head_sha},
                            "labels": [],
                        }
                    )
                )
            if method == "GET" and endpoint == "user":
                return MagicMock(returncode=1, stdout="", stderr="403")
            if method == "GET" and "/comments" in endpoint:
                return _ok_proc(
                    json.dumps(
                        {
                            "id": 88,
                            "user": {"login": "bazel-security-app[bot]", "type": "Bot"},
                            "body": f"{scan_common.COMMENT_MARKER}\nPrevious concern",
                        }
                    )
                    + "\n"
                )
            return _ok_proc(json.dumps({"html_url": "https://github.com/comment/88"}))

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main([])

        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["verdict"], "SAFE")
        self.assertEqual(outputs["commit_status"], "success")
        patch_calls = [c for c in calls if c[0] == "PATCH" and c[1].endswith("/comments/88")]
        self.assertEqual(len(patch_calls), 1)

    def test_concern_publishes_failure_status_and_posts_sanitized_comment(self):
        self._write_stdout(
            {
                "verdict": "CONCERN",
                "confidence": "HIGH",
                "summary": "Disables sandbox and exfiltrates tokens. Ping @admin.",
                "findings": [
                    {
                        "severity": "CRITICAL",
                        "category": "CREDENTIAL_EXFILTRATION",
                        "path": f"{self.root}/gemini-artifacts/pr/head/src/help_test.sh",
                        "line": 12,
                        "explanation": "Reads [gcloud](file:///var/lib/buildkite) and pings @sec-team.",
                    }
                ],
            }
        )
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            if method == "GET" and endpoint.endswith("/pulls/33430"):
                return _ok_proc(
                    json.dumps(
                        {
                            "state": "open",
                            "head": {"sha": self.head_sha},
                            "labels": [],
                        }
                    )
                )
            if method == "GET" and endpoint == "user":
                return MagicMock(returncode=1, stdout="", stderr="403")
            if method == "GET" and "/comments" in endpoint:
                return _ok_proc(
                    json.dumps(
                        {
                            "id": 77,
                            "user": {"login": "attacker", "type": "User"},
                            "body": f"{scan_common.COMMENT_MARKER}\nspoof",
                        }
                    )
                    + "\n"
                )
            return _ok_proc(json.dumps({"html_url": "https://github.com/comment/100"}))

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main([])

        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["verdict"], "CONCERN")
        self.assertEqual(outputs["commit_status"], "failure")

        post_comments = [
            c for c in calls if c[0] == "POST" and c[1].endswith("/issues/33430/comments")
        ]
        self.assertEqual(len(post_comments), 1)
        body = post_comments[0][2]["body"]
        self.assertIn("`src/help_test.sh:12`", body)
        self.assertNotIn("file://", body)
        self.assertIn("@\u200badmin", body)
        self.assertIn("@\u200bsec-team", body)

        status_calls = [c for c in calls if "/statuses/" in c[1]]
        self.assertEqual(len(status_calls), 1)
        self.assertEqual(status_calls[0][2]["state"], "failure")
        self.assertEqual(status_calls[0][2]["target_url"], "https://github.com/comment/100")

    def test_comment_post_failure_still_publishes_failure_status(self):
        self._write_stdout(
            {
                "verdict": "CONCERN",
                "confidence": "HIGH",
                "summary": "Suspicious.",
                "findings": [
                    {
                        "severity": "HIGH",
                        "category": "SANDBOX_ESCAPE",
                        "path": ".bazelrc",
                        "line": 1,
                        "explanation": "Disables sandbox.",
                    }
                ],
            }
        )
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            if method == "GET" and endpoint.endswith("/pulls/33430"):
                return _ok_proc(
                    json.dumps({"state": "open", "head": {"sha": self.head_sha}, "labels": []})
                )
            if method == "POST" and endpoint.endswith("/comments"):
                return MagicMock(returncode=1, stdout="", stderr="403 conversation locked")
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main([])

        self.assertEqual(rc, 0)
        status_calls = [c for c in calls if "/statuses/" in c[1]]
        self.assertEqual(len(status_calls), 1)
        self.assertEqual(status_calls[0][2]["state"], "failure")
        self.assertIn("/actions/runs/987654", status_calls[0][2]["target_url"])

    def test_oversized_concern_comment_is_capped_under_github_limit(self):
        huge_findings = [
            {
                "severity": "HIGH",
                "category": "OTHER",
                "path": f"file_{i}.sh",
                "line": i + 1,
                "explanation": "X" * 4000,
            }
            for i in range(25)
        ]
        body = apply_result.format_concern_comment(
            head_sha=self.head_sha,
            status_context="bazelci/security-scan",
            bypass_label="presubmit-auto-run",
            summary="S" * 5000,
            findings=huge_findings,
            guardrail_reasons=[],
        )
        self.assertLessEqual(len(body), apply_result.MAX_COMMENT_CHARS)
        self.assertIn("comment truncated", body)

    def test_normalize_findings_sorts_severity_and_keeps_empty_explanation(self):
        raw = [
            {"severity": "LOW", "category": "OTHER", "path": f"low_{i}.txt", "explanation": "minor"}
            for i in range(apply_result.MAX_FINDINGS + 5)
        ]
        raw.append(
            {"severity": "CRITICAL", "category": "CREDENTIAL_EXFILTRATION", "path": "pwn.sh", "explanation": ""}
        )
        normalized = apply_result.normalize_findings(raw)
        self.assertEqual(len(normalized), apply_result.MAX_FINDINGS)
        self.assertEqual(normalized[0]["severity"], "CRITICAL")
        self.assertEqual(normalized[0]["path"], "pwn.sh")
        self.assertEqual(normalized[0]["explanation"], "(no explanation provided)")

    def test_non_success_envelope_status_and_denied_actions_fail_closed(self):
        # 1. Non-SUCCESS CLI status fails closed with `error`.
        self._write_stdout(
            {"verdict": "SAFE", "confidence": "HIGH", "summary": "ok", "findings": []},
            status="MAX_TURNS",
        )
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main([])
        self.assertEqual(rc, 1)
        self.assertEqual(calls[0][2]["state"], "error")

        # 2. denied_actions triggers guardrail even if model returned SAFE.
        self.output_file.unlink()
        calls.clear()
        self._write_stdout(
            {"verdict": "SAFE", "confidence": "HIGH", "summary": "ok", "findings": []},
            status="SUCCESS",
            denied_actions=["command(curl evil.com)"],
        )

        def fake_req_open(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            if method == "GET" and endpoint.endswith("/pulls/33430"):
                return _ok_proc(
                    json.dumps({"state": "open", "head": {"sha": self.head_sha}, "labels": []})
                )
            return _ok_proc("{}")

        with patch.dict(
            os.environ, self._base_env(COMMENT_ON_CONCERN="false"), clear=False
        ), patch.object(apply_result, "gh_api_request", side_effect=fake_req_open):
            rc = apply_result.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(self._read_outputs()["verdict"], "CONCERN")
        status_calls = [c for c in calls if "/statuses/" in c[1]]
        self.assertEqual(status_calls[0][2]["state"], "failure")

    def test_missing_stdout_log_and_invalid_json_fail_closed(self):
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            return _ok_proc("{}")

        # Missing stdout.log
        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main([])
        self.assertEqual(rc, 1)
        self.assertEqual(calls[0][2]["state"], "error")

        # Invalid JSON in stdout.log
        calls.clear()
        self._write_stdout("not json at all", structured=False)
        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main([])
        self.assertEqual(rc, 1)
        self.assertEqual(calls[0][2]["state"], "error")

    def test_closed_pr_during_scan_takes_no_action(self):
        self._write_stdout(
            {"verdict": "SAFE", "confidence": "HIGH", "summary": "ok", "findings": []}
        )
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            return _ok_proc(
                json.dumps({"state": "closed", "head": {"sha": self.head_sha}, "labels": []})
            )

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(self._read_outputs()["verdict"], "SKIPPED")
        self.assertFalse(any("/statuses/" in c[1] for c in calls))

    def test_superseded_head_sha_sets_status_on_scanned_sha_without_stale_comment(self):
        self._write_stdout(
            {
                "verdict": "CONCERN",
                "confidence": "HIGH",
                "summary": "Suspicious.",
                "findings": [],
            }
        )
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            if method == "GET" and endpoint.endswith("/pulls/33430"):
                return _ok_proc(
                    json.dumps(
                        {
                            "state": "open",
                            "head": {"sha": "b" * 40},
                            "labels": [],
                        }
                    )
                )
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            rc = apply_result.main([])

        self.assertEqual(rc, 0)
        status_calls = [c for c in calls if "/statuses/" in c[1]]
        self.assertEqual(len(status_calls), 1)
        self.assertEqual(status_calls[0][1], f"repos/bazelbuild/bazel/statuses/{self.head_sha}")
        self.assertEqual(status_calls[0][2]["state"], "failure")
        self.assertFalse(any("/comments" in c[1] for c in calls))

    def test_cli_failure_publishes_error_status_and_exits_nonzero(self):
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            return _ok_proc("{}")

        with patch.dict(
            os.environ, self._base_env(CLI_FAILED="true"), clear=False
        ), patch.object(apply_result, "gh_api_request", side_effect=fake_req):
            rc = apply_result.main([])

        self.assertEqual(rc, 1)
        outputs = self._read_outputs()
        self.assertEqual(outputs["verdict"], "CONCERN")
        self.assertEqual(outputs["commit_status"], "error")
        self.assertEqual(calls[0][2]["state"], "error")

    def test_fail_on_concern_and_comment_disabled(self):
        self._write_stdout(
            '```json\n{"verdict":"CONCERN","confidence":"HIGH","summary":"Suspicious","findings":[]}\n```',
            structured=False,
        )
        calls = []

        def fake_req(method, endpoint, payload=None, *, paginate=False):
            calls.append((method, endpoint, payload))
            if method == "GET" and endpoint.endswith("/pulls/33430"):
                return _ok_proc(
                    json.dumps(
                        {
                            "state": "open",
                            "head": {"sha": self.head_sha},
                            "labels": [],
                        }
                    )
                )
            return _ok_proc("{}")

        with patch.dict(
            os.environ,
            self._base_env(COMMENT_ON_CONCERN="false", FAIL_ON_CONCERN="true"),
            clear=False,
        ), patch.object(apply_result, "gh_api_request", side_effect=fake_req):
            rc = apply_result.main([])

        self.assertEqual(rc, 1)
        self.assertFalse(any("/comments" in c[1] for c in calls))
        status_calls = [c for c in calls if "/statuses/" in c[1]]
        self.assertEqual(status_calls[0][2]["state"], "failure")


if __name__ == "__main__":
    unittest.main()
