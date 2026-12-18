#!/usr/bin/env python3
#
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

import os
import pathlib
import subprocess
import sys
import tempfile

os.environ["BUILDKITE_ORGANIZATION_SLUG"] = "bazel"
os.environ["BUILDKITE_PIPELINE_SLUG"] = "test"

# bazelci.py lives in the parent directory.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import bcr_presubmit as code_under_test
import unittest
from unittest import mock


class BazelMajorVersionTest(unittest.TestCase):

    _DATA = {
        "9.x": 9,
        "9.0.0": 9,
        "9.0.0rc1": 9,
        "10.x": 10,
        "7.*": 7,
        "latest": 0,
        "devhusdk/9.3.3-dx.1": 9,
        "someorg/10.0.0": 10,
        "fork/latest": 0,
        "last_green": 0,
        "rolling": 0,
        "9.3.3-pre.20250101.1": 9,
    }

    def test_bazel_major_version(self):
        for version, expected in self._DATA.items():
            with self.subTest(version=version):
                self.assertEqual(code_under_test.bazel_major_version(version), expected)


class BcrPresubmitValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.repo = pathlib.Path(self.tmpdir.name)
        self.orig_cwd = os.getcwd()
        os.chdir(self.repo)
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "commit.gpgsign", "false")

        mod_dir = self.repo / "modules" / "foo" / "1.0"
        mod_dir.mkdir(parents=True)
        (mod_dir / "source.json").write_text('{"url": "https://example.com/a.tar.gz"}\n')
        (mod_dir / "MODULE.bazel").write_text('module(name = "foo", version = "1.0")\n')
        self._git("add", ".")
        self._git("commit", "-m", "initial")
        self._git("checkout", "-b", "pr")

    def tearDown(self):
        os.chdir(self.orig_cwd)
        self.tmpdir.cleanup()

    def _git(self, *args):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True)

    def test_adding_new_module_version_passes(self):
        new_dir = self.repo / "modules" / "foo" / "2.0"
        new_dir.mkdir(parents=True)
        (new_dir / "source.json").write_text('{"url": "https://example.com/b.tar.gz"}\n')
        self._git("add", ".")
        self._git("commit", "-m", "add foo@2.0")

        code_under_test.validate_no_symlinks_in_modules()
        code_under_test.validate_existing_modules_are_not_modified()

    def test_type_change_to_symlink_rejected_by_existing_module_check(self):
        target = self.repo / "modules" / "foo" / "1.0" / "source.json"
        target.unlink()
        target.symlink_to("../2.0/source.json")
        self._git("add", ".")
        self._git("commit", "-m", "replace source.json with symlink")

        with self.assertRaises(code_under_test.BcrPipelineException):
            code_under_test.validate_existing_modules_are_not_modified()

    def test_rename_of_existing_module_file_rejected(self):
        self._git("mv", "modules/foo/1.0/source.json", "renamed_source.json")
        self._git("commit", "-m", "rename source.json")

        with self.assertRaises(code_under_test.BcrPipelineException):
            code_under_test.validate_existing_modules_are_not_modified()

    def test_symlink_under_modules_rejected(self):
        new_dir = self.repo / "modules" / "foo" / "2.0"
        new_dir.mkdir(parents=True)
        (new_dir / "presubmit.yml").symlink_to("../../../README.md")
        self._git("add", ".")
        self._git("commit", "-m", "add symlink in new module")

        with self.assertRaises(code_under_test.BcrPipelineException):
            code_under_test.validate_no_symlinks_in_modules()

    def test_submodule_under_modules_rejected(self):
        head_sha = self._git("rev-parse", "HEAD").stdout.strip()
        self._git("update-index", "--add", "--cacheinfo", f"160000,{head_sha},modules/foo/2.0/sub")
        self._git("commit", "-m", "add submodule under modules")

        with self.assertRaises(code_under_test.BcrPipelineException):
            code_under_test.validate_no_symlinks_in_modules()

    def test_gitmodules_rejected(self):
        (self.repo / ".gitmodules").write_text(
            '[submodule "sub"]\n\tpath = sub\n\turl = https://example.com/sub.git\n'
        )
        self._git("add", ".gitmodules")
        self._git("commit", "-m", "add .gitmodules")

        with self.assertRaises(code_under_test.BcrPipelineException):
            code_under_test.validate_no_symlinks_in_modules()

    def test_metadata_change_with_out_of_modules_edit_rejected(self):
        (self.repo / "modules" / "foo" / "metadata.json").write_text("{}\n")
        tools_dir = self.repo / "tools"
        tools_dir.mkdir(parents=True)
        (tools_dir / "bcr_validation.py").write_text("print('pwned')\n")
        self._git("add", ".")
        self._git("commit", "-m", "edit metadata and tools")

        with mock.patch.object(code_under_test, "should_bcr_validation_block_presubmit") as run_val:
            with self.assertRaises(code_under_test.BcrPipelineException):
                code_under_test.should_wait_bcr_maintainer_review([], [])
        run_val.assert_not_called()

    def test_metadata_only_change_passes(self):
        (self.repo / "modules" / "foo" / "metadata.json").write_text("{}\n")
        self._git("add", ".")
        self._git("commit", "-m", "edit metadata only")

        code_under_test.validate_files_outside_of_modules_dir_are_not_modified([], ["foo"])

    def test_docs_only_change_without_module_or_metadata_passes(self):
        (self.repo / "README.md").write_text("# BCR\n")
        self._git("add", "README.md")
        self._git("commit", "-m", "update README")

        code_under_test.validate_files_outside_of_modules_dir_are_not_modified([], [])


class PrSecurityScanGateTest(unittest.TestCase):
    _BASE_ENV = {
        "BAZELCI_REQUIRE_PR_SECURITY_SCAN": "true",
        "BUILDKITE_PULL_REQUEST": "123",
        "BUILDKITE_PULL_REQUEST_REPO": "https://github.com/fork/bazel-central-registry.git",
        "BUILDKITE_PULL_REQUEST_LABELS": "",
    }

    def test_prepends_block_step_when_scan_blocks(self):
        steps = [{"command": "echo test"}]
        block_step = {"key": "pr-security-scan", "block": "Review PR"}
        with mock.patch.dict(os.environ, self._BASE_ENV), mock.patch.object(
            code_under_test.bazelci, "create_pr_security_scan_block_step", return_value=block_step
        ) as create_block:
            self.assertTrue(code_under_test.maybe_prepend_pr_security_scan_block_step(steps))
        create_block.assert_called_once_with()
        self.assertEqual(steps[0], block_step)
        self.assertEqual(len(steps), 2)

    def test_no_block_step_when_scan_passes(self):
        steps = [{"command": "echo test"}]
        with mock.patch.dict(os.environ, self._BASE_ENV), mock.patch.object(
            code_under_test.bazelci, "create_pr_security_scan_block_step", return_value=None
        ):
            self.assertFalse(code_under_test.maybe_prepend_pr_security_scan_block_step(steps))
        self.assertEqual(steps, [{"command": "echo test"}])

    def test_skips_when_empty_disabled_non_pr_or_auto_run_labeled(self):
        cases = [
            ([], self._BASE_ENV),
            (
                [{"command": "echo test"}],
                {**self._BASE_ENV, "BAZELCI_REQUIRE_PR_SECURITY_SCAN": ""},
            ),
            (
                [{"command": "echo test"}],
                {
                    **self._BASE_ENV,
                    "BUILDKITE_PULL_REQUEST": "false",
                    "BUILDKITE_PULL_REQUEST_REPO": "",
                },
            ),
            (
                [{"command": "echo test"}],
                {**self._BASE_ENV, "BUILDKITE_PULL_REQUEST_LABELS": "presubmit-auto-run"},
            ),
            (
                [{"command": "echo test"}],
                {**self._BASE_ENV, "BUILDKITE_PULL_REQUEST_LABELS": "foo,CI:run,bar"},
            ),
        ]
        for steps, env in cases:
            with mock.patch.dict(os.environ, env), mock.patch.object(
                code_under_test.bazelci, "create_pr_security_scan_block_step"
            ) as create_block:
                self.assertFalse(code_under_test.maybe_prepend_pr_security_scan_block_step(steps))
            create_block.assert_not_called()

    def test_upload_batches_preserve_block_step_key(self):
        steps = [{"key": "pr-security-scan", "block": "Scan"}] + [
            {"command": f"echo {i}"} for i in range(2000)
        ]
        with mock.patch.object(subprocess, "run") as mock_run:
            code_under_test.upload_jobs_to_pipeline(steps)
        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(steps[0]["key"], "pr-security-scan")
        self.assertEqual(steps[1]["depends_on"], "pr-security-scan")
        self.assertEqual(steps[-1]["depends_on"], "pr-security-scan")


if __name__ == "__main__":
    unittest.main()
