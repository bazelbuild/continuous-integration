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


class AddPresubmitJobsSkipTasksTest(unittest.TestCase):
    _TASK_CONFIGS = {
        "verify_linux": {"name": "Linux", "platform": "ubuntu2404"},
        "verify_arm64": {"name": "Linux ARM64", "platform": "ubuntu2004_arm64"},
        "verify_macos": {"name": "macOS", "platform": "macos"},
        "macos_arm64": {"name": "macOS ARM64"},
        "verify_windows": {"name": "Windows", "platform": "windows"},
        "windows_arm64": {"name": "Windows ARM64"},
    }

    def test_skips_matching_platforms_and_applies_enforce_docker_opts(self):
        steps = []
        with mock.patch.object(code_under_test.bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ,
            {
                "CI_SKIP_TASKS": "macos,macos_arm64,windows,windows_arm64",
                "BAZELCI_DOCKER_SECURITY_MODE": "enforce",
            },
            clear=False,
        ):
            code_under_test.add_presubmit_jobs(
                "re2",
                "2025-08-12",
                self._TASK_CONFIGS,
                steps,
                overwrite_bazel_version="7.7.3",
            )

        self.assertEqual(len(steps), 2)
        queues = [s["agents"]["queue"] for s in steps]
        self.assertEqual(queues, ["default", "arm64"])
        for step in steps:
            docker_cfg = step["plugins"]["docker#v3.14.0"]
            self.assertNotIn("privileged", docker_cfg)
            self.assertEqual(
                docker_cfg["security-opts"],
                [
                    "seccomp=/etc/docker/seccomp/bazel-linux-sandbox.json",
                    "apparmor=bazel-ci-sandbox",
                    "systempaths=unconfined",
                ],
            )

    def test_skips_by_task_id_and_original_platform(self):
        steps = []
        task_configs = {
            "custom_centos": {"name": "CentOS", "platform": "centos7"},
            "custom_skip_id": {"name": "Ubuntu", "platform": "ubuntu2404"},
            "keep_me": {"name": "Debian", "platform": "debian11"},
        }
        with mock.patch.dict(
            os.environ,
            {"CI_SKIP_TASKS": "centos7,custom_skip_id"},
            clear=False,
        ):
            code_under_test.add_presubmit_jobs("rules_cc", "0.2.4", task_configs, steps)

        self.assertEqual(len(steps), 1)
        self.assertIn("Debian", steps[0]["label"])

    def test_unchanged_when_skip_tasks_empty(self):
        steps = []
        env = dict(os.environ)
        env.pop("CI_SKIP_TASKS", None)
        with mock.patch.dict(os.environ, env, clear=True):
            code_under_test.add_presubmit_jobs("re2", "2025-08-12", self._TASK_CONFIGS, steps)

        self.assertEqual(len(steps), len(self._TASK_CONFIGS))

    def test_bcr_runner_honors_no_remote_cache_accept_in_testing(self):
        with mock.patch.object(code_under_test.bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {"BAZELCI_NO_REMOTE_CACHE_ACCEPT": "1"}, clear=False
        ), mock.patch.object(
            code_under_test.bazelci, "common_build_flags", return_value=[]
        ), mock.patch.object(
            code_under_test.bazelci, "local_run_only", return_value=False
        ), mock.patch.object(
            code_under_test.bazelci,
            "remote_caching_flags",
            side_effect=lambda platform, accept_cached=True: (
                ["--remote_cache=x"] if accept_cached else ["--remote_cache=x", "--noremote_accept_cached"]
            ),
        ):
            flags = code_under_test.bazelci.compute_flags(
                "ubuntu2404", [], None, "bazel", enable_remote_cache=True
            )
        self.assertEqual(flags[-1], "--noremote_accept_cached")


if __name__ == "__main__":
    unittest.main()
