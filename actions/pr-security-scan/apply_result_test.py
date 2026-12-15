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


def _ok_proc(stdout=""):
    return MagicMock(returncode=0, stdout=stdout, stderr="")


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
            "pr_author": "external-user",
            "trusted_author": False,
            "files_truncated": False,
            "diff_truncated": False,
            "has_unsafe_paths": False,
        }
        ctx.update(overrides)
        (self.root / ".gemini/context.json").write_text(json.dumps(ctx), encoding="utf-8")

    def _write_stdout(self, payload, *, status="SUCCESS", denied_actions=None):
        envelope = {"status": status, "structured_output": payload}
        if denied_actions is not None:
            envelope["denied_actions"] = denied_actions
        (self.root / "gemini-artifacts/stdout.log").write_text(json.dumps(envelope), encoding="utf-8")

    def _read_outputs(self):
        if not self.output_file.is_file():
            return {}
        return dict(
            line.split("=", 1)
            for line in self.output_file.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )

    def _base_env(self, **overrides):
        env = {
            "CLI_FAILED": "false",
            "GITHUB_OUTPUT": str(self.output_file),
            "GITHUB_STEP_SUMMARY": str(self.summary_file),
        }
        env.update(overrides)
        return env

    def test_pending_and_missing_key_modes(self):
        calls = []

        def fake_req(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            self.assertEqual(apply_result.main(["--pending"]), 0)
        self.assertEqual(calls[0][2]["state"], "pending")

        calls.clear()
        self._write_context(missing_api_key=True)
        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            self.assertEqual(apply_result.main(["--missing-key"]), 0)
        self.assertEqual(calls[0][2]["state"], "error")

    def test_bypass_mode_trusted_and_label_toctou(self):
        # Trusted author succeeds.
        self._write_context(trusted_author=True, bypass_reason="trusted_author", pr_author="maint")
        calls = []

        def fake_open(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            if method == "GET":
                return _ok_proc(json.dumps({"state": "open", "head": {"sha": self.head_sha}, "labels": []}))
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_open
        ):
            self.assertEqual(apply_result.main(["--bypass"]), 0)
        self.assertEqual(self._read_outputs()["verdict"], "TRUSTED")
        self.assertEqual(calls[-1][2]["state"], "success")

        # Label bypass refuses when head SHA changed (TOCTOU).
        self.output_file.unlink()
        calls.clear()
        self._write_context(bypass_reason="label")

        def fake_changed(method, endpoint, payload=None):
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
            apply_result, "gh_api_request", side_effect=fake_changed
        ):
            self.assertEqual(apply_result.main(["--bypass"]), 0)
        self.assertEqual(self._read_outputs()["verdict"], "SKIPPED")
        self.assertFalse(any("/statuses/" in c[1] for c in calls))

    def test_safe_and_concern_publish_status_and_sanitized_comment(self):
        # SAFE
        self._write_stdout({"verdict": "SAFE", "confidence": "HIGH", "summary": "ok", "findings": []})
        calls = []

        def fake_req(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            if method == "GET":
                return _ok_proc(json.dumps({"state": "open", "head": {"sha": self.head_sha}, "labels": []}))
            return _ok_proc(json.dumps({"html_url": "https://github.com/comment/100"}))

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            self.assertEqual(apply_result.main([]), 0)
        self.assertEqual(self._read_outputs()["commit_status"], "success")
        self.assertFalse(any("/comments" in c[1] for c in calls))

        # CONCERN
        self.output_file.unlink()
        calls.clear()
        self._write_stdout(
            {
                "verdict": "CONCERN",
                "confidence": "HIGH",
                "summary": "Bad change. Ping @admin.",
                "findings": [
                    {
                        "severity": "CRITICAL",
                        "category": "CREDENTIAL_EXFILTRATION",
                        "path": f"{self.root}/src/help_test.sh",
                        "line": 12,
                        "explanation": "Reads [gcloud](file:///var/lib/buildkite) and pings @sec.",
                    }
                ],
            }
        )
        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            self.assertEqual(apply_result.main([]), 0)
        comment_body = [c[2]["body"] for c in calls if "/comments" in c[1]][0]
        self.assertIn("`src/help_test.sh:12`", comment_body)
        self.assertNotIn("file://", comment_body)
        self.assertIn("@\u200badmin", comment_body)
        self.assertIn("@\u200bsec", comment_body)
        status_call = [c for c in calls if "/statuses/" in c[1]][0]
        self.assertEqual(status_call[2]["state"], "failure")
        self.assertEqual(status_call[2]["target_url"], "https://github.com/comment/100")

    def test_comment_failure_still_publishes_failure_status(self):
        self._write_stdout(
            {
                "verdict": "CONCERN",
                "confidence": "HIGH",
                "summary": "Suspicious.",
                "findings": [{"severity": "HIGH", "category": "SANDBOX_ESCAPE", "path": ".bazelrc", "explanation": "bad"}],
            }
        )
        calls = []

        def fake_req(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            if method == "GET":
                return _ok_proc(json.dumps({"state": "open", "head": {"sha": self.head_sha}, "labels": []}))
            if "/comments" in endpoint:
                return MagicMock(returncode=1, stdout="", stderr="403 locked")
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            self.assertEqual(apply_result.main([]), 0)
        status_call = [c for c in calls if "/statuses/" in c[1]][0]
        self.assertEqual(status_call[2]["state"], "failure")
        self.assertIn("/actions/runs/987654", status_call[2]["target_url"])

    def test_guardrails_envelope_errors_and_findings_sorting(self):
        # Severity sorting + empty explanation preserved.
        raw = [
            {"severity": "LOW", "category": "OTHER", "path": f"l{i}.txt", "explanation": "m"}
            for i in range(apply_result.MAX_FINDINGS + 3)
        ] + [{"severity": "CRITICAL", "category": "OTHER", "path": "pwn.sh", "explanation": ""}]
        norm = apply_result.normalize_findings(raw)
        self.assertEqual(len(norm), apply_result.MAX_FINDINGS)
        self.assertEqual(norm[0]["severity"], "CRITICAL")
        self.assertEqual(norm[0]["explanation"], "(no explanation provided)")

        # Guardrails override SAFE on denied_actions / truncation / LOW confidence / HIGH finding.
        verdict, reasons = apply_result.evaluate_guardrails(
            {"has_unsafe_paths": True, "files_truncated": True, "diff_truncated": True},
            "SAFE",
            "LOW",
            [{"severity": "HIGH", "category": "OTHER", "path": "x", "line": 0, "explanation": "y"}],
            envelope={"denied_actions": ["command(ls)"]},
        )
        self.assertEqual(verdict, "CONCERN")
        self.assertEqual(len(reasons), 6)

        # CLI failure, missing stdout, and non-SUCCESS status all publish `error` and exit 1.
        calls = []

        def fake_req(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(CLI_FAILED="true"), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            self.assertEqual(apply_result.main([]), 1)
        self.assertEqual(calls[-1][2]["state"], "error")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            self.assertEqual(apply_result.main([]), 1)
        self.assertEqual(calls[-1][2]["state"], "error")

        self._write_stdout({"verdict": "SAFE", "confidence": "HIGH", "summary": "ok", "findings": []}, status="MAX_TURNS")
        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_req
        ):
            self.assertEqual(apply_result.main([]), 1)
        self.assertEqual(calls[-1][2]["state"], "error")

        # Transient error reading live PR state fails closed to `error` instead of leaving `pending`.
        calls.clear()
        self._write_stdout({"verdict": "SAFE", "confidence": "HIGH", "summary": "ok", "findings": []})

        def fail_pr_get(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            if method == "GET":
                return MagicMock(returncode=1, stdout="", stderr="502 Bad Gateway")
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fail_pr_get
        ):
            self.assertEqual(apply_result.main([]), 1)
        self.assertEqual(calls[-1][2]["state"], "error")

        # If bypass label was added mid-scan, honor bypass instead of posting CONCERN/failure.
        calls.clear()
        self.output_file.unlink(missing_ok=True)
        self._write_stdout(
            {
                "verdict": "CONCERN",
                "confidence": "HIGH",
                "summary": "Suspicious.",
                "findings": [{"severity": "HIGH", "category": "OTHER", "path": "a.sh", "explanation": "bad"}],
            }
        )

        def fake_labeled_mid_scan(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            if method == "GET":
                return _ok_proc(
                    json.dumps(
                        {
                            "state": "open",
                            "head": {"sha": self.head_sha},
                            "labels": [{"name": "presubmit-auto-run"}],
                        }
                    )
                )
            return _ok_proc("{}")

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            apply_result, "gh_api_request", side_effect=fake_labeled_mid_scan
        ):
            self.assertEqual(apply_result.main([]), 0)
        self.assertEqual(self._read_outputs()["verdict"], "BYPASSED")
        self.assertEqual(calls[-1][2]["state"], "success")
        self.assertFalse(any("/comments" in c[1] for c in calls))


if __name__ == "__main__":
    unittest.main()
