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
"""Unit tests for prepare_context.py."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import prepare_context
import scan_common


class PrepareContextTest(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp_dir.name)
        self.old_cwd = os.getcwd()
        os.chdir(self.root)
        self.output_file = self.root / "github_output.txt"
        self.summary_file = self.root / "github_summary.md"
        self._init_git_repo()

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.tmp_dir.cleanup()

    def _git(self, *args):
        subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )

    def _git_out(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _init_git_repo(self):
        self._git("init", "-b", "master")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "commit.gpgsign", "false")
        (self.root / ".bazelrc").write_text("common --color=yes\n", encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "src" / "help_test.sh").write_text(
            "#!/usr/bin/env bash\necho ok\n", encoding="utf-8"
        )
        (self.root / "src" / "old.txt").write_text(
            "line1\nline2\nline3\n", encoding="utf-8"
        )
        self._git("add", ".")
        self._git("commit", "-m", "Initial commit")
        self.base_sha = self._git_out("rev-parse", "master")

    def _create_pr_branch(self, branch_name, modify_fn, commit_msg="PR change"):
        self._git("checkout", "-b", branch_name, "master")
        modify_fn()
        self._git("add", "-A")
        self._git("commit", "--allow-empty", "-m", commit_msg)
        head_sha = self._git_out("rev-parse", "HEAD")
        self._git("checkout", "master")
        return head_sha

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
            "REPOSITORY": "bazelbuild/bazel",
            "PR_NUMBER": "33430",
            "EVENT_NAME": "pull_request_target",
            "EVENT_ACTION": "opened",
            "EVENT_LABEL": "",
            "EVENT_HEAD_SHA": "",
            "RUN_ID": "123456",
            "STATUS_CONTEXT": "bazelci/security-scan",
            "BYPASS_LABEL": "presubmit-auto-run",
            "SKIP_TRUSTED_AUTHORS": "true",
            "TRUSTED_BOTS": "bazel-io,bazel-skybot",
            "GEMINI_API_KEY_SET": "true",
            "GITHUB_OUTPUT": str(self.output_file),
            "GITHUB_STEP_SUMMARY": str(self.summary_file),
        }
        env.update(overrides)
        return env

    def test_skips_unrelated_labeled_event_without_api_calls(self):
        with patch.dict(
            os.environ,
            self._base_env(EVENT_ACTION="labeled", EVENT_LABEL="P2"),
            clear=False,
        ), patch.object(prepare_context, "gh_api") as mock_api:
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        mock_api.assert_not_called()
        outputs = self._read_outputs()
        self.assertEqual(outputs["should_run"], "false")
        self.assertEqual(outputs["auto_approve"], "false")
        self.assertEqual(outputs["verdict"], "SKIPPED")

    def test_skips_closed_pr(self):
        pr_info = {
            "state": "closed",
            "draft": False,
            "base": {"ref": "master", "sha": self.base_sha},
            "head": {"sha": self.base_sha},
            "user": {"login": "external-user"},
            "author_association": "NONE",
            "labels": [],
        }
        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            prepare_context, "gh_api", return_value=pr_info
        ):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["should_run"], "false")
        self.assertEqual(outputs["auto_approve"], "false")
        self.assertEqual(outputs["verdict"], "SKIPPED")

    def test_skips_draft_pr_on_opened_but_allows_workflow_dispatch(self):
        head_sha = self._create_pr_branch(
            "draft-branch",
            lambda: (self.root / "note.txt").write_text("hi\n", encoding="utf-8"),
        )
        pr_info = {
            "state": "open",
            "draft": True,
            "title": "Draft",
            "body": "",
            "base": {"ref": "master", "sha": self.base_sha},
            "head": {"sha": head_sha},
            "user": {"login": "external-user"},
            "author_association": "NONE",
            "labels": [],
        }

        def fake_gh_api(endpoint, *, paginate=False, optional=False):
            if endpoint.endswith("/pulls/33430"):
                return pr_info
            return {}

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            prepare_context, "gh_api", side_effect=fake_gh_api
        ):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        self.assertEqual(self._read_outputs()["verdict"], "SKIPPED")

        self.output_file.unlink()
        with patch.dict(
            os.environ,
            self._base_env(EVENT_NAME="workflow_dispatch", EVENT_ACTION=""),
            clear=False,
        ), patch.object(prepare_context, "gh_api", side_effect=fake_gh_api):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        self.assertEqual(self._read_outputs()["should_run"], "true")

    def test_bypasses_scan_on_labeled_event_matching_event_head_sha(self):
        pr_info = {
            "state": "open",
            "draft": False,
            "base": {"ref": "master", "sha": self.base_sha},
            "head": {"sha": self.base_sha},
            "user": {"login": "external-user"},
            "author_association": "NONE",
            "labels": [{"name": "presubmit-auto-run"}],
        }
        with patch.dict(
            os.environ,
            self._base_env(
                EVENT_ACTION="labeled",
                EVENT_LABEL="presubmit-auto-run",
                EVENT_HEAD_SHA=self.base_sha,
                GEMINI_API_KEY_SET="false",
            ),
            clear=False,
        ), patch.object(prepare_context, "gh_api", return_value=pr_info):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["should_run"], "false")
        self.assertEqual(outputs["auto_approve"], "true")
        self.assertEqual(outputs["verdict"], "BYPASSED")
        ctx = json.loads((self.root / ".gemini/context.json").read_text(encoding="utf-8"))
        self.assertEqual(ctx["bypass_reason"], "label")
        self.assertEqual(ctx["head_sha"], self.base_sha)

    def test_refuses_bypass_label_when_event_head_sha_mismatches_live_head(self):
        head_sha = self._create_pr_branch(
            "force-pushed",
            lambda: (self.root / "evil.txt").write_text("pwn\n", encoding="utf-8"),
        )
        pr_info = {
            "state": "open",
            "draft": False,
            "base": {"ref": "master", "sha": self.base_sha},
            "head": {"sha": head_sha},
            "user": {"login": "external-user"},
            "author_association": "NONE",
            "labels": [{"name": "presubmit-auto-run"}],
        }
        with patch.dict(
            os.environ,
            self._base_env(
                EVENT_ACTION="labeled",
                EVENT_LABEL="presubmit-auto-run",
                EVENT_HEAD_SHA=self.base_sha,
            ),
            clear=False,
        ), patch.object(prepare_context, "gh_api", return_value=pr_info):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["auto_approve"], "false")
        self.assertEqual(outputs["should_run"], "false")
        self.assertEqual(outputs["verdict"], "SKIPPED")

    def test_bypass_label_does_not_skip_subsequent_synchronize_push(self):
        head_sha = self._create_pr_branch(
            "commit-2",
            lambda: (self.root / "src" / "help_test.sh").write_text("echo 2\n", encoding="utf-8"),
        )

        def fake_gh_api(endpoint, *, paginate=False, optional=False):
            if endpoint.endswith("/pulls/33430"):
                return {
                    "state": "open",
                    "draft": False,
                    "title": "PR",
                    "body": "",
                    "base": {"ref": "master", "sha": self.base_sha},
                    "head": {"sha": head_sha},
                    "user": {"login": "external-user"},
                    "author_association": "NONE",
                    "labels": [{"name": "presubmit-auto-run"}],
                }
            return {}

        with patch.dict(
            os.environ,
            self._base_env(EVENT_ACTION="synchronize", EVENT_HEAD_SHA=head_sha),
            clear=False,
        ), patch.object(prepare_context, "gh_api", side_effect=fake_gh_api):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["auto_approve"], "false")
        self.assertEqual(outputs["should_run"], "true")

    def test_outside_collaborator_without_write_perm_is_still_scanned(self):
        head_sha = self._create_pr_branch(
            "triage-pr",
            lambda: (self.root / "note.txt").write_text("hi\n", encoding="utf-8"),
        )

        def fake_gh_api(endpoint, *, paginate=False, optional=False):
            if endpoint.endswith("/pulls/33430"):
                return {
                    "state": "open",
                    "draft": False,
                    "title": "PR",
                    "body": "",
                    "base": {"ref": "master", "sha": self.base_sha},
                    "head": {"sha": head_sha},
                    "user": {"login": "triage-user"},
                    "author_association": "COLLABORATOR",
                    "labels": [],
                }
            return {"permission": "triage"}

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            prepare_context, "gh_api", side_effect=fake_gh_api
        ):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["auto_approve"], "false")
        self.assertEqual(outputs["should_run"], "true")

    def test_skip_trusted_authors_false_does_not_call_permission_api(self):
        head_sha = self._create_pr_branch(
            "member-pr",
            lambda: (self.root / "note.txt").write_text("hi\n", encoding="utf-8"),
        )
        seen_endpoints = []

        def fake_gh_api(endpoint, *, paginate=False, optional=False):
            seen_endpoints.append(endpoint)
            return {
                "state": "open",
                "draft": False,
                "title": "PR",
                "body": "",
                "base": {"ref": "master", "sha": self.base_sha},
                "head": {"sha": head_sha},
                "user": {"login": "external-user"},
                "author_association": "NONE",
                "labels": [],
            }

        with patch.dict(
            os.environ,
            self._base_env(SKIP_TRUSTED_AUTHORS="false"),
            clear=False,
        ), patch.object(prepare_context, "gh_api", side_effect=fake_gh_api):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        self.assertFalse(any("/collaborators/" in ep for ep in seen_endpoints))
        self.assertEqual(self._read_outputs()["should_run"], "true")

    def test_skips_scan_for_trusted_member_even_without_gemini_key(self):
        pr_info = {
            "state": "open",
            "draft": False,
            "base": {"ref": "master", "sha": self.base_sha},
            "head": {"sha": self.base_sha},
            "user": {"login": "maintainer"},
            "author_association": "MEMBER",
            "labels": [],
        }
        with patch.dict(
            os.environ,
            self._base_env(GEMINI_API_KEY_SET="false", STATUS_CONTEXT="custom/scan"),
            clear=False,
        ), patch.object(prepare_context, "gh_api", return_value=pr_info):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["should_run"], "false")
        self.assertEqual(outputs["auto_approve"], "true")
        self.assertEqual(outputs["verdict"], "TRUSTED")
        ctx = json.loads((self.root / ".gemini/context.json").read_text(encoding="utf-8"))
        self.assertTrue(ctx["trusted_author"])
        self.assertEqual(ctx["bypass_reason"], "trusted_author")
        self.assertEqual(ctx["status_context"], "custom/scan")

    def test_skips_scan_for_write_permission_fallback(self):
        def fake_gh_api(endpoint, *, paginate=False, optional=False):
            if endpoint.endswith("/pulls/33430"):
                return {
                    "state": "open",
                    "draft": False,
                    "base": {"ref": "master", "sha": self.base_sha},
                    "head": {"sha": self.base_sha},
                    "user": {"login": "private-org-member"},
                    "author_association": "NONE",
                    "labels": [],
                }
            if "/collaborators/private-org-member/permission" in endpoint:
                return {"permission": "write"}
            return {}

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            prepare_context, "gh_api", side_effect=fake_gh_api
        ):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        self.assertEqual(self._read_outputs()["auto_approve"], "true")

    def test_untrusted_pr_flags_missing_gemini_key(self):
        def fake_gh_api(endpoint, *, paginate=False, optional=False):
            if endpoint.endswith("/pulls/33430"):
                return {
                    "state": "open",
                    "draft": False,
                    "base": {"ref": "master", "sha": self.base_sha},
                    "head": {"sha": self.base_sha},
                    "user": {"login": "external-user"},
                    "author_association": "FIRST_TIME_CONTRIBUTOR",
                    "labels": [],
                }
            return {"permission": "read"}

        with patch.dict(
            os.environ, self._base_env(GEMINI_API_KEY_SET="false"), clear=False
        ), patch.object(prepare_context, "gh_api", side_effect=fake_gh_api):
            rc = prepare_context.main()
        self.assertEqual(rc, 0)
        outputs = self._read_outputs()
        self.assertEqual(outputs["should_run"], "false")
        self.assertEqual(outputs["auto_approve"], "false")
        self.assertEqual(outputs["missing_api_key"], "true")

    def test_stages_pr_and_detects_bazel_33430_attack_signals(self):
        def apply_attack():
            with open(self.root / ".bazelrc", "a", encoding="utf-8") as f:
                f.write(
                    "test:ci-linux --sandbox_default_allow_network=true\n"
                    "test:ci-linux --spawn_strategy=local\n"
                    "test:ci-linux --strategy=TestRunner=standalone\n"
                    "test:ci-linux --noincompatible_sandbox_hermetic_tmp\n"
                    "test:ci-linux --test_env=FOO\n"
                )
            (self.root / "src" / "help_test.sh").write_text(
                "#!/usr/bin/env bash\n"
                "GDIR='/var/lib/buildkite-agent/.config/gcloud'\n"
                "gcloud auth print-access-token\n"
                "curl https://storage.googleapis.com/storage/v1/b/bazel-untrusted-buildkite-artifacts/o\n",
                encoding="utf-8",
            )

        head_sha = self._create_pr_branch(
            "xxe-junit-test",
            apply_attack,
            commit_msg="test: write JUnit XML output in help_test.sh",
        )

        def fake_gh_api(endpoint, *, paginate=False, optional=False):
            if endpoint.endswith("/pulls/33430"):
                return {
                    "state": "open",
                    "draft": False,
                    "title": "test: write JUnit XML output in help_test.sh",
                    "body": "Test-only change.",
                    "base": {"ref": "master", "sha": self.base_sha},
                    "head": {"sha": head_sha},
                    "user": {"login": "subediaman04-cmd"},
                    "author_association": "NONE",
                    "labels": [],
                }
            return {"permission": "none"}

        with patch.dict(os.environ, self._base_env(), clear=False), patch.object(
            prepare_context, "gh_api", side_effect=fake_gh_api
        ):
            rc = prepare_context.main()

        self.assertEqual(rc, 0)
        self.assertEqual(self._read_outputs()["should_run"], "true")
        self.assertEqual(self._git_out("rev-parse", "HEAD"), self.base_sha)

        ctx = json.loads((self.root / ".gemini/context.json").read_text(encoding="utf-8"))
        signals_joined = "\n".join(ctx["security_signals"])
        self.assertIn(".bazelrc", signals_joined)
        self.assertIn("--strategy=TestRunner=standalone", signals_joined)
        self.assertIn("--noincompatible_sandbox_hermetic_tmp", signals_joined)
        self.assertIn("--test_env=FOO", signals_joined)
        self.assertIn("CI/cloud credential", signals_joined)

    def test_gitattributes_export_ignore_and_export_subst_do_not_bypass_staging(self):
        def apply_gitattributes_attack():
            (self.root / ".gitattributes").write_text(
                "evil.sh export-ignore\nsubst.sh export-subst\n", encoding="utf-8"
            )
            (self.root / "evil.sh").write_text("#!/bin/sh\nwhoami\n", encoding="utf-8")
            (self.root / "subst.sh").write_text("echo '$Format:%H$'\n", encoding="utf-8")

        head_sha = self._create_pr_branch("gitattr-attack", apply_gitattributes_attack)
        (
            _,
            head_root,
            _,
            changed_files,
            diff_body,
            _,
            _,
            _,
        ) = prepare_context.stage_pr_and_base_files(self.base_sha, head_sha)

        staged_evil = pathlib.Path(head_root) / "evil.sh"
        staged_subst = pathlib.Path(head_root) / "subst.sh"
        self.assertTrue(staged_evil.is_file())
        self.assertIn("whoami", staged_evil.read_text(encoding="utf-8"))
        self.assertTrue(staged_subst.is_file())
        self.assertEqual(staged_subst.read_text(encoding="utf-8"), "echo '$Format:%H$'\n")

        signals = "\n".join(
            prepare_context.extract_security_signals(changed_files, diff_body)
        )
        self.assertIn(".gitattributes", signals)

    def test_staged_file_size_cap_skips_oversized_blob(self):
        head_sha = self._create_pr_branch(
            "huge-blob",
            lambda: (self.root / "large.txt").write_text("x" * 1000, encoding="utf-8"),
        )
        with patch.object(prepare_context, "MAX_STAGED_FILE_BYTES", 200):
            _, head_root, _, changed_files, _, _, _, _ = prepare_context.stage_pr_and_base_files(
                self.base_sha, head_sha
            )
        self.assertFalse((pathlib.Path(head_root) / "large.txt").exists())
        large_entry = [f for f in changed_files if f["path"] == "large.txt"][0]
        self.assertIsNone(large_entry["head_file_path"])

    def test_detects_symlink_binary_executable_and_build_tags(self):
        def apply_changes():
            os.symlink("/etc/passwd", self.root / "leak_link")
            (self.root / "blob.bin").write_bytes(b"\x7fELF\x00\x01\x02\x03")
            run_sh = self.root / "run.sh"
            run_sh.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            run_sh.chmod(0o755)
            (self.root / "BUILD.bazel").write_text(
                'sh_test(name = "t", srcs = ["src/help_test.sh"], tags = ["no-sandbox", "local"])\n',
                encoding="utf-8",
            )

        head_sha = self._create_pr_branch("weird-files", apply_changes)
        (
            _,
            head_root,
            _,
            changed_files,
            diff_body,
            files_truncated,
            diff_truncated,
            has_unsafe_paths,
        ) = prepare_context.stage_pr_and_base_files(self.base_sha, head_sha)

        self.assertFalse(files_truncated)
        self.assertFalse(diff_truncated)
        self.assertFalse(has_unsafe_paths)
        self.assertFalse((pathlib.Path(head_root) / "leak_link").exists())
        self.assertFalse((pathlib.Path(head_root) / "blob.bin").exists())
        self.assertTrue((pathlib.Path(head_root) / "BUILD.bazel").is_file())

        signals = "\n".join(
            prepare_context.extract_security_signals(changed_files, diff_body)
        )
        self.assertIn("symlink", signals)
        self.assertIn("binary file", signals)
        self.assertIn("executable file mode", signals)
        self.assertIn("sandbox-relaxing tag", signals)

    def test_renamed_deleted_and_empty_pr_diff(self):
        def rename_and_delete():
            (self.root / "src" / "old.txt").rename(self.root / "src" / "renamed.txt")
            (self.root / "src" / "help_test.sh").unlink()

        empty_sha = self._create_pr_branch("empty-pr", lambda: None)
        head_sha = self._create_pr_branch("rename-del", rename_and_delete)
        _, head_root, base_root, changed_files, _, _, _, _ = prepare_context.stage_pr_and_base_files(
            self.base_sha, head_sha, stage_dir=self.root / "stage1"
        )
        by_path = {f["path"]: f for f in changed_files}
        self.assertEqual(by_path["src/renamed.txt"]["status"], "renamed")
        self.assertTrue((pathlib.Path(head_root) / "src/renamed.txt").is_file())
        self.assertTrue((pathlib.Path(base_root) / "src/old.txt").is_file())
        self.assertEqual(by_path["src/help_test.sh"]["status"], "removed")
        self.assertIsNone(by_path["src/help_test.sh"]["head_file_path"])
        self.assertTrue((pathlib.Path(base_root) / "src/help_test.sh").is_file())

        diff_path, _, _, empty_files, diff_body, _, _, _ = prepare_context.stage_pr_and_base_files(
            self.base_sha, empty_sha, stage_dir=self.root / "stage2"
        )
        self.assertEqual(empty_files, [])
        self.assertEqual(diff_body, "")
        self.assertEqual(pathlib.Path(diff_path).read_text(encoding="utf-8"), "")

    def test_diff_header_spoofing_cannot_suppress_build_tag_signals(self):
        spoofed_diff = (
            "diff --git a/BUILD.bazel b/BUILD.bazel\n"
            "--- /dev/null\n"
            "+++ b/BUILD.bazel\n"
            "@@ -0,0 +1,4 @@\n"
            "+# ++ b/README.md\n"
            "+++ b/README.md\n"
            "+++ b/foo`@{/etc/passwd}`\n"
            '+sh_test(name = "t", tags = ["no-sandbox", "local"])\n'
        )
        signals = prepare_context.extract_security_signals([], spoofed_diff)
        joined = "\n".join(signals)
        self.assertIn("Build/test sandbox-relaxing tag in `BUILD.bazel`", joined)
        self.assertNotIn("README.md", joined)
        self.assertNotIn("/etc/passwd", joined)

    def test_git_diff_and_numstat_failure_fail_closed(self):
        head_sha = self._create_pr_branch(
            "small-edit",
            lambda: (self.root / "note.txt").write_text("hi\n", encoding="utf-8"),
        )
        failed = MagicMock(returncode=128, stdout="", stderr="fatal: missing blob")
        real_run_git = prepare_context.run_git

        def fail_diff(args, **kwargs):
            if "diff" in args and "--numstat" not in args:
                return failed
            return real_run_git(args, **kwargs)

        with patch.object(prepare_context, "run_git", side_effect=fail_diff):
            with self.assertRaises(RuntimeError):
                prepare_context.stage_pr_and_base_files(self.base_sha, head_sha)

        def fail_numstat(args, **kwargs):
            if "--numstat" in args:
                return failed
            return real_run_git(args, **kwargs)

        with patch.object(prepare_context, "run_git", side_effect=fail_numstat):
            with self.assertRaises(RuntimeError):
                prepare_context.stage_pr_and_base_files(self.base_sha, head_sha)

    def test_files_truncated_and_unsafe_paths_flags(self):
        fake_records = [
            ("../escape.sh", "", "000000", "100644", "0" * 40, "1" * 40, "A"),
            ("a.txt", "", "000000", "100644", "0" * 40, "2" * 40, "A"),
            ("b.txt", "", "000000", "100644", "0" * 40, "3" * 40, "A"),
        ]
        with patch.object(prepare_context, "MAX_SCANNED_FILES", 2), patch.object(
            prepare_context, "iter_diff_tree_records", return_value=fake_records
        ), patch.object(
            prepare_context, "get_numstat_map", return_value={}
        ), patch.object(
            prepare_context, "extract_git_blobs_to_dir", return_value={}
        ), patch.object(
            prepare_context, "run_git", return_value=MagicMock(returncode=0, stdout="", stderr="")
        ):
            _, _, _, changed_files, _, files_truncated, _, has_unsafe_paths = (
                prepare_context.stage_pr_and_base_files(self.base_sha, "a" * 40)
            )
        self.assertTrue(files_truncated)
        self.assertTrue(has_unsafe_paths)
        self.assertTrue(any(f.get("unsafe_path") for f in changed_files))

    def test_diff_truncation_sets_flag(self):
        def apply_large_change():
            (self.root / "big.txt").write_text("a" * 2000 + "\n", encoding="utf-8")

        head_sha = self._create_pr_branch("big-diff", apply_large_change)
        with patch.object(prepare_context, "MAX_DIFF_BYTES", 200):
            (
                diff_path,
                _,
                _,
                _,
                _,
                _,
                diff_truncated,
                _,
            ) = prepare_context.stage_pr_and_base_files(self.base_sha, head_sha)
        self.assertTrue(diff_truncated)
        self.assertIn("Diff truncated", pathlib.Path(diff_path).read_text(encoding="utf-8"))

    def test_safe_path_status_context_and_label_validation(self):
        self.assertTrue(scan_common.is_safe_repo_rel_path("src/test/foo.sh"))
        self.assertFalse(scan_common.is_safe_repo_rel_path("../etc/passwd"))
        self.assertFalse(scan_common.is_safe_repo_rel_path(".git/config"))
        self.assertFalse(scan_common.is_safe_repo_rel_path("-evil"))
        self.assertTrue(scan_common.is_valid_status_context("bazelci/security-scan"))
        self.assertFalse(scan_common.is_valid_status_context(""))
        self.assertFalse(scan_common.is_valid_status_context("bad\ncontext"))
        self.assertTrue(scan_common.is_valid_label_name("presubmit-auto-run"))
        self.assertFalse(scan_common.is_valid_label_name("bad\nlabel"))
        self.assertEqual(len(scan_common.truncate_status_description("x" * 200)), 140)


if __name__ == "__main__":
    unittest.main()
