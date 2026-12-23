#!/usr/bin/env python3
#
# Copyright 2023 The Bazel Authors. All rights reserved.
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

os.environ["BUILDKITE_ORGANIZATION_SLUG"] = "bazel"
os.environ["BUILDKITE_PIPELINE_SLUG"] = "test"

import bazelci
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import yaml


class CalculateFlags(unittest.TestCase):
    _CONFIGS = yaml.safe_load(
        """
.base_flags: &base_flags
  ? "--enable_a"
  ? "--enable_b"

tasks:
  basic:
    build_flags:
      - "--enable_x"
      - "--enable_y"
    build_targets:
      - "//..."
  json_profile:
    build_flags:
      - "--enable_x"
      - "--enable_y"
    build_targets:
      - "//..."
    include_json_profile:
      - build
  capture_corrupted:
    build_flags:
      - "--enable_x"
      - "--enable_y"
    build_targets:
      - "//..."
    capture_corrupted_outputs:
      - build
  no_flags:
    test_targets:
      - "//..."
  merge_flags:
    build_flags:
      <<: *base_flags
      ? "--enable_z"
      ? "--enable_w"
    build_targets:
      - "//..."
  flatten_flags:
    build_flags:
      - "--enable_z"
      - ["--enable_y", "--enable_x"]
      - "--enable_w"
    """
    )

    def test_basic_functionality(self):
        tasks = self._CONFIGS.get("tasks")
        flags, json_profile_out, capture_corrupted_outputs_dir = bazelci.calculate_flags(
            tasks.get("basic"), "build_flags", "build", "/tmp", ["HOME"]
        )
        self.assertEqual(flags, ["--enable_x", "--enable_y", "--test_env=HOME"])
        self.assertEqual(json_profile_out, None)
        self.assertEqual(capture_corrupted_outputs_dir, None)

    def test_json_profile(self):
        tasks = self._CONFIGS.get("tasks")
        flags, json_profile_out, capture_corrupted_outputs_dir = bazelci.calculate_flags(
            tasks.get("json_profile"), "build_flags", "build", "/tmp", ["HOME"]
        )
        expected_profile = os.path.join("/tmp", "build.profile.gz")
        self.assertEqual(
            flags,
            ["--enable_x", "--enable_y", "--profile={}".format(expected_profile), "--test_env=HOME"],
        )
        self.assertEqual(json_profile_out, expected_profile)

    def test_capture_corrupted(self):
        tasks = self._CONFIGS.get("tasks")
        flags, json_profile_out, capture_corrupted_outputs_dir = bazelci.calculate_flags(
            tasks.get("capture_corrupted"), "build_flags", "build", "/tmp", ["HOME"]
        )
        expected_corrupted_dir = os.path.join("/tmp", "build_corrupted_outputs")
        self.assertEqual(
            flags,
            [
                "--enable_x",
                "--enable_y",
                "--experimental_remote_capture_corrupted_outputs={}".format(expected_corrupted_dir),
                "--test_env=HOME",
            ],
        )
        self.assertEqual(capture_corrupted_outputs_dir, expected_corrupted_dir)

    def test_no_flags_in_config(self):
        tasks = self._CONFIGS.get("tasks")
        flags, json_profile_out, capture_corrupted_outputs_dir = bazelci.calculate_flags(
            tasks.get("no_flags"), "build_flags", "build", "/tmp", ["HOME"]
        )
        self.assertEqual(flags, ["--test_env=HOME"])

    def test_merge_flags(self):
        tasks = self._CONFIGS.get("tasks")
        flags, json_profile_out, capture_corrupted_outputs_dir = bazelci.calculate_flags(
            tasks.get("merge_flags"), "build_flags", "build", "/tmp", ["HOME"]
        )
        self.assertEqual(
            flags,
            ["--enable_a", "--enable_b", "--enable_z", "--enable_w", "--test_env=HOME"],
        )

    def test_flatten_flags(self):
        tasks = self._CONFIGS.get("tasks")
        flags, json_profile_out, capture_corrupted_outputs_dir = bazelci.calculate_flags(
            tasks.get("flatten_flags"), "build_flags", "build", "/tmp", ["HOME"]
        )
        self.assertEqual(
            flags,
            [
                "--enable_z",
                "--enable_y",
                "--enable_x",
                "--enable_w",
                "--test_env=HOME"],
        )


class CalculateTargets(unittest.TestCase):
    _CONFIGS = yaml.safe_load(
        """
.base_targets: &base_targets
  ? "//..."
  ? "-//experimental/..."

tasks:
  basic:
    build_targets:
      - "//..."
      - "-//bad/..."
  merge:
    build_targets:
      <<: *base_targets
      ? "//experimental/good/..."

  flatten:
    build_targets:
      - "//..."
      - ["-//bad/one", "-//bad/two"]
      - "-//bad/three"
    """
    )

    def test_basic_functionality(self):
        tasks = self._CONFIGS.get("tasks")
        build_targets, test_targets, coverage_targets, index_targets = bazelci.calculate_targets(
            tasks.get("basic"),
            "bazel",
            build_only=False,
            test_only=False,
            workspace_dir="/tmp",
            ws_setup_func=None,
            git_commit="abcd",
            test_flags=[],
        )
        self.assertEqual(build_targets, ["//...", "-//bad/..."])
        self.assertEqual(test_targets, [])
        self.assertEqual(coverage_targets, [])
        self.assertEqual(index_targets, [])

    def test_merge(self):
        tasks = self._CONFIGS.get("tasks")
        build_targets, test_targets, coverage_targets, index_targets = bazelci.calculate_targets(
            tasks.get("merge"),
            "bazel",
            build_only=False,
            test_only=False,
            workspace_dir="/tmp",
            ws_setup_func=None,
            git_commit="abcd",
            test_flags=[],
        )
        self.assertEqual(build_targets, ["//...", "-//experimental/...", "//experimental/good/..."])

    def test_flatten(self):
        tasks = self._CONFIGS.get("tasks")
        build_targets, test_targets, coverage_targets, index_targets = bazelci.calculate_targets(
            tasks.get("flatten"),
            "bazel",
            build_only=False,
            test_only=False,
            workspace_dir="/tmp",
            ws_setup_func=None,
            git_commit="abcd",
            test_flags=[],
        )
        self.assertEqual(build_targets, [
            "//...",
            "-//bad/one",
            "-//bad/two",
            "-//bad/three",
        ])

    def _calculate_targets_with_bazel_diff(self, shard_id, shard_count, all_targets, **patches):
        diffbase = "8191888673e840a217aef137d2a9670b94a87fcd"
        with mock.patch.dict(
            os.environ,
            {
                "USE_BAZEL_DIFF": diffbase,
                "BUILDKITE_PARALLEL_JOB": str(shard_id),
                "BUILDKITE_PARALLEL_JOB_COUNT": str(shard_count),
            },
        ), mock.patch.object(bazelci, "can_use_bazel_diff", return_value=True), mock.patch.object(
            bazelci, "expand_test_target_patterns", return_value=all_targets
        ), mock.patch.object(
            bazelci, "upload_shard_distribution"
        ) as mock_upload, mock.patch.object(
            bazelci, "download_file", return_value="/tmp/bazel-diff.jar"
        ), mock.patch.object(
            bazelci, "execute_command"
        ), mock.patch(
            "os.chdir"
        ), mock.patch.multiple(
            bazelci, **patches
        ):
            _, test_targets, _, _ = bazelci.calculate_targets(
                {"test_targets": ["//..."]},
                "bazel",
                build_only=False,
                test_only=False,
                workspace_dir="/tmp",
                ws_setup_func=lambda _: None,
                git_commit="abcd",
                test_flags=[],
            )
            return test_targets, mock_upload

    def test_sharding_after_bazel_diff(self):
        all_targets = ["//pkg:t1", "//pkg:t2", "//pkg:t3", "//pkg:t4", "//pkg:t5"]
        affected_targets = ["//pkg:t2", "//pkg:t3", "//pkg:t5"]

        shard_targets = []
        for shard_id in range(2):
            targets, mock_upload = self._calculate_targets_with_bazel_diff(
                shard_id,
                2,
                all_targets,
                checkout_diffbase=mock.DEFAULT,
                run_bazel_diff=mock.Mock(return_value=affected_targets),
            )
            shard_targets.append(targets)
            if shard_id == 0:
                # The shard distribution only contains the targets that bazel-diff kept.
                mock_upload.assert_called_once_with(affected_targets, 2, test_durations=None)

        # The targets that bazel-diff kept are split across shards, not all targets.
        self.assertEqual(shard_targets, [["//pkg:t2", "//pkg:t5"], ["//pkg:t3"]])

    def test_bazel_diff_failure_fails_the_job(self):
        all_targets = ["//pkg:t1", "//pkg:t2", "//pkg:t3", "//pkg:t4"]

        with self.assertRaises(bazelci.BuildkiteException) as ctx:
            self._calculate_targets_with_bazel_diff(
                0,
                2,
                all_targets,
                checkout_diffbase=mock.Mock(
                    side_effect=bazelci.BuildkiteInfraException("simulated failure")
                ),
            )

        # The job must fail with the exit code that Buildkite retries automatically,
        # instead of falling back to all targets (which would drop targets on other shards).
        self.assertEqual(ctx.exception.exit_code, bazelci.BAZEL_DIFF_FAILURE_EXIT_CODE)
        self.assertIn("simulated failure", str(ctx.exception))

    def test_checkout_diffbase_skips_fetch_when_commit_present(self):
        diffbase = "8191888673e840a217aef137d2a9670b94a87fcd"
        with mock.patch.object(
            bazelci, "execute_command", return_value=0
        ) as mock_exec, mock.patch.object(
            bazelci, "execute_command_and_get_output", return_value="/repo/root\n"
        ):
            bazelci.checkout_diffbase(diffbase, "/tmp/dest")

        self.assertEqual(
            mock_exec.call_args_list,
            [
                mock.call(
                    ["git", "cat-file", "-e", f"{diffbase}^{{commit}}"],
                    fail_if_nonzero=False,
                ),
                mock.call(
                    ["git", "clone", "--shared", "--no-checkout", "/repo/root", "/tmp/dest"],
                    capture_stderr=True,
                ),
                mock.call(
                    ["git", "-C", "/tmp/dest", "checkout", "--detach", "--quiet", diffbase],
                    capture_stderr=True,
                ),
            ],
        )

    def test_checkout_diffbase_fetches_when_commit_missing(self):
        diffbase = "8191888673e840a217aef137d2a9670b94a87fcd"
        with mock.patch.object(
            bazelci, "execute_command", side_effect=[1, 0, 0, 0]
        ) as mock_exec, mock.patch.object(
            bazelci, "execute_command_and_get_output", return_value="/repo/root\n"
        ):
            bazelci.checkout_diffbase(diffbase, "/tmp/dest")

        self.assertEqual(
            mock_exec.call_args_list[1],
            mock.call(["git", "fetch", "origin", diffbase], capture_stderr=True),
        )


class MatrixExpansion(unittest.TestCase):
    _CONFIGS = yaml.safe_load(
        """
matrix:
  bazel: ["1.2.3", "2.3.4"]
  platform: ["pf1", "pf2"]
  exit_status: [1, 2]
tasks:
  basic:
    name: "Basic"
  unformatted:
    name: "Unformatted"
    bazel: ${{ bazel }}
  without_name:
    bazel: ${{ bazel }}
  formatted:
    name: "Formatted w/ Bazel v{bazel} on {platform}"
    bazel: ${{ bazel }}
    platform: ${{ platform }}
  exit_status:
    name: "Exit Status: {exit_status}"
    soft_fail:
      - exit_status: ${{exit_status}}
    """
    )

    def test_basic_functionality(self):
        import copy

        config = copy.deepcopy(self._CONFIGS)

        bazelci.expand_task_config(config)
        expanded_tasks = config["tasks"]

        self.assertEqual(
            list(expanded_tasks.values()),
            [
                # no matrix expansion
                dict(name="Basic"),
                dict(name="Unformatted", bazel="1.2.3"),
                dict(name="Unformatted", bazel="2.3.4"),
                # no name
                dict(bazel="1.2.3"),
                dict(bazel="2.3.4"),
                dict(name="Formatted w/ Bazel v1.2.3 on pf1", bazel="1.2.3", platform="pf1"),
                dict(name="Formatted w/ Bazel v1.2.3 on pf2", bazel="1.2.3", platform="pf2"),
                dict(name="Formatted w/ Bazel v2.3.4 on pf1", bazel="2.3.4", platform="pf1"),
                dict(name="Formatted w/ Bazel v2.3.4 on pf2", bazel="2.3.4", platform="pf2"),
                dict(name="Exit Status: 1", soft_fail=[dict(exit_status=1)]),
                dict(name="Exit Status: 2", soft_fail=[dict(exit_status=2)]),
            ],
        )

    def test_embedded_matrix_expansion(self):
        config = yaml.safe_load(
            """
matrix:
  bazel_version:
    7.x: 7.7.1
    8.x: 8.6.0
tasks:
  embedded:
    name: "Embedded {bazel_version}"
    build_flags:
      - --config=bazel-${{ bazel_version }}
      - --bazel_version=${{ bazel_version }}
      - prefix-${{ bazel_version }}-suffix
            """
        )

        bazelci.expand_task_config(config)
        expanded_tasks = list(config["tasks"].values())

        self.assertEqual(
            expanded_tasks,
            [
                dict(
                    name="Embedded 7.x",
                    build_flags=[
                        "--config=bazel-7.7.1",
                        "--bazel_version=7.7.1",
                        "prefix-7.7.1-suffix",
                    ],
                ),
                dict(
                    name="Embedded 8.x",
                    build_flags=[
                        "--config=bazel-8.6.0",
                        "--bazel_version=8.6.0",
                        "prefix-8.6.0-suffix",
                    ],
                ),
            ],
        )


class MatrixExclude(unittest.TestCase):
    _CONFIGS_SINGLE_EXCLUDE = yaml.safe_load(
        """
matrix:
  bazel: ["1.2.3", "2.3.4"]
  platform: ["pf1", "pf2"]
  exclude:
    - bazel: "1.2.3"
      platform: "pf2"
tasks:
  formatted:
    name: "Formatted w/ Bazel v{bazel} on {platform}"
    bazel: ${{ bazel }}
    platform: ${{ platform }}
        """
    )

    _CONFIGS_MULTIPLE_EXCLUDES = yaml.safe_load(
        """
matrix:
  bazel: ["1.2.3", "2.3.4"]
  platform: ["pf1", "pf2"]
  exclude:
    - bazel: "1.2.3"
      platform: "pf2"
    - bazel: "2.3.4"
      platform: "pf1"
tasks:
  formatted:
    name: "Formatted w/ Bazel v{bazel} on {platform}"
    bazel: ${{ bazel }}
    platform: ${{ platform }}
        """
    )

    _CONFIGS_PARTIAL_EXCLUDE = yaml.safe_load(
        """
matrix:
  bazel: ["1.2.3", "2.3.4"]
  platform: ["pf1", "pf2"]
  exclude:
    - platform: "pf2"
tasks:
  formatted:
    name: "Formatted w/ Bazel v{bazel} on {platform}"
    bazel: ${{ bazel }}
    platform: ${{ platform }}
        """
    )

    _CONFIGS_DICT_EXCLUDE = yaml.safe_load(
        """
matrix:
  flags:
    set-one: ["--one", "--two"]
    set-two: ["--three", "--four"]
  platform: ["pf1", "pf2"]
  exclude:
    - platform: "pf2"
      flags: set-one
tasks:
  formatted:
    name: "Formatted on {platform} with flags {flags}"
    platform: ${{ platform }}
    build_flags: ${{ flags }}
        """
    )

    def test_single_exclude(self):
        import copy
        config = copy.deepcopy(self._CONFIGS_SINGLE_EXCLUDE)

        bazelci.expand_task_config(config)
        expanded_tasks = config["tasks"]
        # Total combinations: 2 * 2 = 4, minus 1 excluded = 3
        self.assertEqual(len(expanded_tasks), 3)
        expanded_task_names = [task.get("name", None) for id, task in expanded_tasks.items()]
        self.assertEqual(expanded_task_names, [
            "Formatted w/ Bazel v1.2.3 on pf1",
            "Formatted w/ Bazel v2.3.4 on pf1",
            "Formatted w/ Bazel v2.3.4 on pf2",
        ])

    def test_multiple_excludes(self):
        import copy
        config = copy.deepcopy(self._CONFIGS_MULTIPLE_EXCLUDES)

        bazelci.expand_task_config(config)
        expanded_tasks = config["tasks"]
        # Total combinations: 2 * 2 = 4, minus 2 excluded = 2
        self.assertEqual(len(expanded_tasks), 2)
        expanded_task_names = [task.get("name", None) for id, task in expanded_tasks.items()]
        self.assertEqual(expanded_task_names, [
            "Formatted w/ Bazel v1.2.3 on pf1",
            "Formatted w/ Bazel v2.3.4 on pf2",
        ])

    def test_partial_attribute_exclude(self):
        import copy
        config = copy.deepcopy(self._CONFIGS_PARTIAL_EXCLUDE)

        bazelci.expand_task_config(config)
        expanded_tasks = config["tasks"]
        # Total combinations: 2 * 2 = 4, minus 2 excluded (all pf2) = 2
        self.assertEqual(len(expanded_tasks), 2)
        expanded_task_names = [task.get("name", None) for id, task in expanded_tasks.items()]
        self.assertEqual(expanded_task_names, [
            "Formatted w/ Bazel v1.2.3 on pf1",
            "Formatted w/ Bazel v2.3.4 on pf1",
        ])

    def test_dict_attribute_exclude(self):
        import copy
        config = copy.deepcopy(self._CONFIGS_DICT_EXCLUDE)

        bazelci.expand_task_config(config)
        expanded_tasks = config["tasks"]
        # Total combinations: 2 * 2 = 4, minus 1 excluded = 3
        self.assertEqual(len(expanded_tasks), 3)
        expanded_task_names = [task.get("name", None) for id, task in expanded_tasks.items()]
        # the name receives the friendly alias
        self.assertEqual(expanded_task_names, [
            "Formatted on pf1 with flags set-one",
            "Formatted on pf1 with flags set-two",
            "Formatted on pf2 with flags set-two",
        ])
        expanded_task_flags = [task.get("build_flags", None) for id, task in expanded_tasks.items()]
        # but the flags get the real value
        self.assertEqual(expanded_task_flags, [
            ["--one", "--two"],
            ["--three", "--four"],
            ["--three", "--four"],
        ])


class ShellQuoting(unittest.TestCase):
    """Regression tests: values interpolated into generated Buildkite step
    commands must be shell-quoted so that unusual task names (which come from
    user-controlled `.bazelci/presubmit.yml` dict keys) cannot break out of the
    --task argument and inject extra shell commands."""

    def _runner_command(self, step):
        # create_step stores the list of shell commands under "command".
        commands = step["command"]
        for cmd in commands:
            if "--task=" in cmd:
                return cmd
        self.fail("no command containing --task= was generated")

    def _sentinel_path(self):
        # A uniquely-named path that an unquoted injection would create as its
        # side effect. We never create it ourselves, so it must not exist after
        # the command is generated.
        path = tempfile.mktemp(prefix="pwned.")
        self.addCleanup(lambda: os.remove(path) if os.path.exists(path) else None)
        return path

    def test_runner_step_quotes_task_name(self):
        sentinel = self._sentinel_path()
        # If interpolated unquoted, the `;` would end the runner invocation and
        # `touch <sentinel>` would run as a separate command.
        task = "x; touch %s; #" % sentinel

        step = bazelci.runner_step(
            platform=bazelci.DEFAULT_PLATFORM,
            task=task,
            project_name="test",
        )
        cmd = self._runner_command(step)
        # Parse the command exactly as a shell would.
        tokens = shlex.split(cmd)
        # The whole task name must survive as a single --task= argument...
        self.assertIn("--task=" + task, tokens)
        # ...the injected `touch` must NOT appear as its own token...
        self.assertNotIn("touch", tokens)
        # ...and the injection's side-effect file must never be created.
        self.assertFalse(os.path.exists(sentinel))

    def test_bazel_build_step_quotes_task_name(self):
        sentinel = self._sentinel_path()
        task = "x; touch %s; #" % sentinel

        step = bazelci.bazel_build_step(
            task=task,
            platform=bazelci.DEFAULT_PLATFORM,
            project_name="test",
        )
        cmd = self._runner_command(step)
        tokens = shlex.split(cmd)
        self.assertIn("--task=" + task, tokens)
        self.assertNotIn("touch", tokens)
        self.assertFalse(os.path.exists(sentinel))

    def test_runner_step_quotes_config_arguments(self):
        sentinel = self._sentinel_path()

        step = bazelci.runner_step(
            platform=bazelci.DEFAULT_PLATFORM,
            task="ok",
            project_name="test",
            file_config="x; touch %s; #" % sentinel,
            git_commit="$(touch %s)" % sentinel,
        )
        cmd = self._runner_command(step)
        tokens = shlex.split(cmd)
        self.assertIn("--file_config=x; touch %s; #" % sentinel, tokens)
        self.assertIn("--git_commit=$(touch %s)" % sentinel, tokens)
        self.assertNotIn("touch", tokens)
        self.assertFalse(os.path.exists(sentinel))


class InitialSteps(unittest.TestCase):
    def test_blocks_config_changes_without_presubmit_auto_run_label(self):
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "feature",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "main",
                "BUILDKITE_PULL_REQUEST_LABELS": "",
            },
        ), mock.patch.object(
            bazelci, "get_modified_files", return_value=[".bazelci/presubmit.yml"]
        ):
            steps = bazelci.create_initial_steps()

        self.assertEqual(len(steps), 1)
        self.assertIn("block", steps[0])

    def test_disallows_buildkite_changes(self):
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "feature",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "main",
                "BUILDKITE_PULL_REQUEST_LABELS": "",
            },
        ):
            with mock.patch.object(
                bazelci, "get_modified_files", return_value=[".buildkite/hooks/post-checkout"]
            ):
                with self.assertRaisesRegex(
                    bazelci.BuildkiteException, "continuous-integration"
                ):
                    bazelci.create_initial_steps()

            with mock.patch.object(
                bazelci, "get_modified_files", return_value=["docs/setup.buildkite.md"]
            ):
                self.assertEqual(bazelci.create_initial_steps(), [])

    def test_disallows_symlink_to_buildkite(self):
        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                os.chdir(tmpdir)
                os.makedirs(os.path.join(".buildkite", "hooks"))
                os.symlink("../../helper.sh", os.path.join(".buildkite", "hooks", "post-checkout"))
                os.symlink(".buildkite/hooks/environment", "local_hook_link")
                os.symlink("/etc/buildkite-agent/hooks/post-checkout", "agent_hook_link")
                with mock.patch.dict(
                    os.environ,
                    {
                        "BUILDKITE_BRANCH": "feature",
                        "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "main",
                        "BUILDKITE_PULL_REQUEST_LABELS": "",
                    },
                ):
                    for modified in (
                        [".buildkite/hooks/post-checkout", "helper.sh"],
                        ["local_hook_link"],
                        ["agent_hook_link"],
                    ):
                        with self.subTest(modified=modified), mock.patch.object(
                            bazelci, "get_modified_files", return_value=modified
                        ):
                            with self.assertRaisesRegex(
                                bazelci.BuildkiteException, "continuous-integration"
                            ):
                                bazelci.create_initial_steps()
                    for win_relpath in (
                        r".buildkite\hooks\environment",
                        r"..\..\etc\buildkite-agent\hooks\post-checkout",
                    ):
                        with self.subTest(win_relpath=win_relpath), mock.patch.object(
                            bazelci, "get_modified_files", return_value=["hook_link"]
                        ), mock.patch("os.path.relpath", return_value=win_relpath):
                            with self.assertRaisesRegex(
                                bazelci.BuildkiteException, "continuous-integration"
                            ):
                                bazelci.create_initial_steps()
            finally:
                os.chdir(orig_cwd)

    def test_presubmit_auto_run_label_skips_config_change_block(self):
        for label in ("presubmit-auto-run", "CI:run"):
            with self.subTest(label=label):
                with mock.patch.dict(
                    os.environ,
                    {
                        "BUILDKITE_BRANCH": "feature",
                        "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "main",
                        "BUILDKITE_PULL_REQUEST_LABELS": f"foo,{label},bar",
                    },
                ), mock.patch.object(bazelci, "get_modified_files") as get_modified_files:
                    steps = bazelci.create_initial_steps()
                self.assertEqual(steps, [])
                get_modified_files.assert_not_called()

    def test_has_presubmit_auto_run_label(self):
        with mock.patch.dict(os.environ, {"BUILDKITE_PULL_REQUEST_LABELS": ""}):
            self.assertFalse(bazelci.has_presubmit_auto_run_label())
        with mock.patch.dict(os.environ, {"BUILDKITE_PULL_REQUEST_LABELS": "foo,bar"}):
            self.assertFalse(bazelci.has_presubmit_auto_run_label())
        with mock.patch.dict(os.environ, {"BUILDKITE_PULL_REQUEST_LABELS": "presubmit-auto-run"}):
            self.assertTrue(bazelci.has_presubmit_auto_run_label())
        with mock.patch.dict(os.environ, {"BUILDKITE_PULL_REQUEST_LABELS": "foo,CI:run,bar"}):
            self.assertTrue(bazelci.has_presubmit_auto_run_label())

    def test_disable_modified_files_detection(self):
        with mock.patch.dict(
            os.environ, {"DISABLE_MODIFIED_FILES_DETECTION": "true"}
        ), mock.patch.object(bazelci, "fetch_base_branch") as fetch_base_branch:
            self.assertEqual(bazelci.get_modified_files("abc1234"), [])
            fetch_base_branch.assert_not_called()

    def test_parse_github_repo_slug(self):
        self.assertEqual(
            bazelci.parse_github_repo_slug("https://github.com/bazelbuild/bazel.git"),
            "bazelbuild/bazel",
        )
        self.assertEqual(
            bazelci.parse_github_repo_slug("https://github.com/bazel-contrib/rules_go"),
            "bazel-contrib/rules_go",
        )
        self.assertEqual(
            bazelci.parse_github_repo_slug("git@github.com:bazelbuild/continuous-integration.git"),
            "bazelbuild/continuous-integration",
        )
        self.assertIsNone(
            bazelci.parse_github_repo_slug("https://bazel.googlesource.com/bazel.git")
        )
        self.assertIsNone(bazelci.parse_github_repo_slug(""))

    def test_pr_security_scan_passes_on_success_status(self):
        sha = "a" * 40
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "fork:feature",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
                "BUILDKITE_PULL_REQUEST": "33430",
                "BUILDKITE_REPO": "https://github.com/bazelbuild/bazel.git",
                "BUILDKITE_COMMIT": sha,
                "BUILDKITE_PULL_REQUEST_LABELS": "",
                "BAZELCI_REQUIRE_PR_SECURITY_SCAN": "true",
            },
        ), mock.patch.object(
            bazelci, "get_pr_security_scan_github_token", return_value=""
        ), mock.patch.object(
            bazelci,
            "fetch_github_commit_status",
            return_value=("success", "No CI security concerns found", "https://example.com/run"),
        ), mock.patch.object(bazelci, "get_modified_files", return_value=["src/Foo.java"]):
            steps = bazelci.create_initial_steps()

        self.assertEqual(steps, [])

    def test_pr_security_scan_blocks_on_failure_even_with_presubmit_auto_run_label(self):
        sha = "b" * 40
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "fork:feature",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
                "BUILDKITE_PULL_REQUEST": "33430",
                "BUILDKITE_REPO": "https://github.com/bazelbuild/bazel.git",
                "BUILDKITE_COMMIT": sha,
                "BUILDKITE_PULL_REQUEST_LABELS": "presubmit-auto-run",
                "BAZELCI_REQUIRE_PR_SECURITY_SCAN": "true",
            },
        ), mock.patch.object(
            bazelci, "get_pr_security_scan_github_token", return_value=""
        ), mock.patch.object(
            bazelci,
            "fetch_github_commit_status",
            return_value=(
                "failure",
                "Security concern(s) detected; manual review required",
                "https://github.com/bazelbuild/bazel/pull/33430#issuecomment-1",
            ),
        ), mock.patch.object(bazelci, "get_modified_files", return_value=["src/Foo.java"]):
            steps = bazelci.create_initial_steps()

        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["key"], "pr-security-scan")
        self.assertIn("flagged security concerns", steps[0]["block"])
        self.assertIn("issuecomment-1", steps[0]["prompt"])

    def test_pr_security_scan_polls_until_success(self):
        sha = "c" * 40
        responses = [
            ("missing", "not yet reported", ""),
            ("pending", "Running automated PR security scan...", "https://example.com/run"),
            ("success", "No CI security concerns found", "https://example.com/run"),
        ]
        with mock.patch.object(
            bazelci, "fetch_github_commit_status", side_effect=responses
        ) as mock_fetch, mock.patch("time.sleep") as mock_sleep:
            state, desc, _ = bazelci.wait_for_pr_security_scan_status(
                "bazelbuild/bazel", sha, timeout_seconds=60, poll_interval_seconds=5
            )

        self.assertEqual(state, "success")
        self.assertEqual(desc, "No CI security concerns found")
        self.assertEqual(mock_fetch.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    def test_pr_security_scan_retries_not_found_briefly(self):
        sha = "c" * 40
        responses = [
            ("not_found", "not found", ""),
            ("not_found", "not found", ""),
            ("success", "Clean", ""),
        ]
        with mock.patch.object(
            bazelci, "fetch_github_commit_status", side_effect=responses
        ) as mock_fetch, mock.patch("time.sleep"):
            state, _, _ = bazelci.wait_for_pr_security_scan_status(
                "bazelbuild/bazel", sha, timeout_seconds=120, poll_interval_seconds=10
            )
        self.assertEqual(state, "success")
        self.assertEqual(mock_fetch.call_count, 3)

        always_404 = [("not_found", "not found", "")] * (
            bazelci.PR_SECURITY_SCAN_MAX_NOT_FOUND_RETRIES + 2
        )
        with mock.patch.object(
            bazelci, "fetch_github_commit_status", side_effect=always_404
        ) as mock_fetch, mock.patch("time.sleep"):
            state, _, _ = bazelci.wait_for_pr_security_scan_status(
                "bazelbuild/bazel", sha, timeout_seconds=120, poll_interval_seconds=10
            )
        self.assertEqual(state, "not_found")
        self.assertEqual(mock_fetch.call_count, bazelci.PR_SECURITY_SCAN_MAX_NOT_FOUND_RETRIES + 1)

    def test_pr_security_scan_times_out_and_blocks(self):
        sha = "d" * 40
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "fork:feature",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
                "BUILDKITE_PULL_REQUEST": "33430",
                "BUILDKITE_REPO": "https://github.com/bazelbuild/bazel.git",
                "BUILDKITE_COMMIT": sha,
                "BUILDKITE_PULL_REQUEST_LABELS": "",
                "BAZELCI_REQUIRE_PR_SECURITY_SCAN": "true",
            },
        ), mock.patch.object(
            bazelci, "PR_SECURITY_SCAN_TIMEOUT_SECONDS", 0
        ), mock.patch.object(
            bazelci, "get_pr_security_scan_github_token", return_value=""
        ), mock.patch.object(
            bazelci,
            "fetch_github_commit_status",
            return_value=("pending", "Still running", "https://example.com/run"),
        ), mock.patch.object(bazelci, "get_modified_files", return_value=["src/Foo.java"]):
            steps = bazelci.create_initial_steps()

        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["key"], "pr-security-scan")
        self.assertIn("did not finish in time", steps[0]["block"])

    def test_pr_security_scan_non_github_repo_fails_closed(self):
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "fork:feature",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
                "BUILDKITE_PULL_REQUEST": "33430",
                "BUILDKITE_REPO": "https://bazel.googlesource.com/bazel.git",
                "BUILDKITE_COMMIT": "e" * 40,
                "BUILDKITE_PULL_REQUEST_LABELS": "",
                "BAZELCI_REQUIRE_PR_SECURITY_SCAN": "true",
            },
        ), mock.patch.object(bazelci, "get_modified_files", return_value=["src/Foo.java"]):
            steps = bazelci.create_initial_steps()

        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["key"], "pr-security-scan")
        self.assertIn("repository or commit SHA", steps[0]["block"])

    def test_fetch_github_commit_status_paginates_and_uses_auth_header(self):
        page1 = mock.MagicMock(status_code=200)
        page1.json.return_value = {
            "statuses": [{"context": "other/check", "state": "success", "description": "ok"}]
        }
        page1.headers = {
            "Link": '<https://api.github.com/repos/bazelbuild/bazel/commits/aaa/status?page=2>; rel="next"'
        }
        page2 = mock.MagicMock(status_code=200)
        page2.json.return_value = {
            "statuses": [
                {
                    "context": "bazelci/security-scan",
                    "state": "success",
                    "description": "Clean",
                    "target_url": "https://github.com/run/1",
                }
            ]
        }
        page2.headers = {}

        with mock.patch.object(bazelci.requests, "get", side_effect=[page1, page2]) as mock_get:
            state, desc, url = bazelci.fetch_github_commit_status(
                "bazelbuild/bazel", "a" * 40, github_token="tok"
            )

        self.assertEqual((state, desc, url), ("success", "Clean", "https://github.com/run/1"))
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(mock_get.call_args_list[0][1]["headers"]["Authorization"], "Bearer tok")

    def test_fetch_github_commit_status_auth_and_rate_limit_errors(self):
        unauth = mock.MagicMock(status_code=401, headers={})
        with mock.patch.object(bazelci.requests, "get", return_value=unauth):
            state, desc, _ = bazelci.fetch_github_commit_status(
                "bazelbuild/bazel", "a" * 40, github_token="bad"
            )
        self.assertEqual(state, "error")
        self.assertIn("401", desc)

        rate_limited = mock.MagicMock(status_code=403, headers={"X-RateLimit-Remaining": "0"})
        with mock.patch.object(bazelci.requests, "get", return_value=rate_limited):
            state, desc, _ = bazelci.fetch_github_commit_status("bazelbuild/bazel", "a" * 40)
        self.assertEqual(state, "transient_error")
        self.assertIn("rate limit", desc)

        rate_limited_past_deadline = mock.MagicMock(
            status_code=403, headers={"X-RateLimit-Remaining": "0", "Retry-After": "120"}
        )
        with mock.patch.object(bazelci.requests, "get", return_value=rate_limited_past_deadline):
            state, desc, _ = bazelci.fetch_github_commit_status(
                "bazelbuild/bazel", "a" * 40, max_wait_seconds=30
            )
        self.assertEqual(state, "error")
        self.assertIn("resets in", desc)

        forbidden = mock.MagicMock(status_code=403, headers={"X-RateLimit-Remaining": "4999"})
        with mock.patch.object(bazelci.requests, "get", return_value=forbidden):
            state, desc, _ = bazelci.fetch_github_commit_status("bazelbuild/bazel", "a" * 40)
        self.assertEqual(state, "error")
        self.assertIn("403", desc)

        non_dict = mock.MagicMock(status_code=200, headers={})
        non_dict.json.return_value = ["unexpected"]
        with mock.patch.object(bazelci.requests, "get", return_value=non_dict):
            state, desc, _ = bazelci.fetch_github_commit_status("bazelbuild/bazel", "a" * 40)
        self.assertEqual(state, "transient_error")
        self.assertIn("Unexpected JSON", desc)

        non_list_statuses = mock.MagicMock(status_code=200, headers={})
        non_list_statuses.json.return_value = {"statuses": 123}
        with mock.patch.object(bazelci.requests, "get", return_value=non_list_statuses):
            state, desc, _ = bazelci.fetch_github_commit_status("bazelbuild/bazel", "a" * 40)
        self.assertEqual(state, "transient_error")
        self.assertIn("Unexpected statuses", desc)

    def test_pr_security_scan_skipped_for_non_pr_builds(self):
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "feature-branch",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
                "BUILDKITE_PULL_REQUEST": "false",
                "BUILDKITE_PULL_REQUEST_REPO": "",
                "BUILDKITE_PULL_REQUEST_LABELS": "",
                "BAZELCI_REQUIRE_PR_SECURITY_SCAN": "true",
            },
        ), mock.patch.object(
            bazelci, "create_pr_security_scan_block_step"
        ) as mock_scan, mock.patch.object(
            bazelci, "get_modified_files", return_value=["src/Foo.java"]
        ):
            steps = bazelci.create_initial_steps()

        self.assertEqual(steps, [])
        mock_scan.assert_not_called()

    def test_pr_security_scan_not_bypassed_by_fork_branch_named_master(self):
        sha = "f" * 40
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "master",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
                "BUILDKITE_PULL_REQUEST": "33430",
                "BUILDKITE_PULL_REQUEST_REPO": "https://github.com/attacker/bazel.git",
                "BUILDKITE_REPO": "https://github.com/bazelbuild/bazel.git",
                "BUILDKITE_COMMIT": sha,
                "BUILDKITE_PULL_REQUEST_LABELS": "",
                "BAZELCI_REQUIRE_PR_SECURITY_SCAN": "true",
            },
        ), mock.patch.object(
            bazelci, "get_pr_security_scan_github_token", return_value=""
        ), mock.patch.object(
            bazelci,
            "fetch_github_commit_status",
            return_value=("failure", "Sandbox escape detected", "https://example.com/c"),
        ), mock.patch.object(bazelci, "get_modified_files", return_value=["src/Foo.java"]):
            steps = bazelci.create_initial_steps()

        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["key"], "pr-security-scan")

    def test_pr_security_scan_skips_modified_config_files_block(self):
        sha = "1" * 40
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "fork:feature",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
                "BUILDKITE_PULL_REQUEST": "33430",
                "BUILDKITE_REPO": "https://github.com/bazelbuild/bazel.git",
                "BUILDKITE_COMMIT": sha,
                "BUILDKITE_PULL_REQUEST_LABELS": "",
                "BAZELCI_REQUIRE_PR_SECURITY_SCAN": "true",
            },
        ), mock.patch.object(
            bazelci, "get_pr_security_scan_github_token", return_value=""
        ), mock.patch.object(
            bazelci,
            "fetch_github_commit_status",
            return_value=("success", "No CI security concerns found", "https://example.com/run"),
        ), mock.patch.object(
            bazelci, "get_modified_files", return_value=[".bazelci/presubmit.yml"]
        ):
            steps = bazelci.create_initial_steps()

        self.assertEqual(steps, [])

    def test_pr_security_scan_still_disallows_buildkite_changes(self):
        sha = "2" * 40
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "fork:feature",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
                "BUILDKITE_PULL_REQUEST": "33430",
                "BUILDKITE_REPO": "https://github.com/bazelbuild/bazel.git",
                "BUILDKITE_COMMIT": sha,
                "BUILDKITE_PULL_REQUEST_LABELS": "presubmit-auto-run",
                "BAZELCI_REQUIRE_PR_SECURITY_SCAN": "true",
            },
        ), mock.patch.object(
            bazelci, "create_pr_security_scan_block_step"
        ) as mock_scan, mock.patch.object(
            bazelci, "get_modified_files", return_value=[".buildkite/hooks/post-checkout"]
        ):
            with self.assertRaisesRegex(
                bazelci.BuildkiteException, "continuous-integration"
            ):
                bazelci.create_initial_steps()

        mock_scan.assert_not_called()

    def test_bazelci_cli_ignores_shadowing_modules_in_checkout(self):
        bazelci_src = os.path.abspath(bazelci.__file__)
        with tempfile.TemporaryDirectory() as tmpdir:
            shutil.copy2(bazelci_src, os.path.join(tmpdir, "bazelci.py"))
            for poisoned in ("argparse.py", "requests.py", "yaml.py"):
                with open(os.path.join(tmpdir, poisoned), "w", encoding="utf-8") as f:
                    f.write("raise RuntimeError('poisoned import executed')\n")
            res = subprocess.run(
                [sys.executable, "bazelci.py", "--help"],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

class FetchCiScripts(unittest.TestCase):
    def test_curl_download_command(self):
        cmd = bazelci.curl_download_command("https://example.com/foo.py", "foo.py")
        self.assertEqual(
            cmd,
            f"curl {bazelci.CURL_FLAGS_STR} https://example.com/foo.py -o foo.py",
        )

    def test_fetch_ci_scripts_command_returns_list_of_curl_commands(self):
        cmds = bazelci.fetch_ci_scripts_command()
        self.assertIsInstance(cmds, list)
        self.assertEqual(len(cmds), 2)
        self.assertTrue(cmds[0].startswith(f"curl {bazelci.CURL_FLAGS_STR}"))
        self.assertIn("bazelci.py", cmds[0])
        self.assertTrue(cmds[1].startswith(f"curl {bazelci.CURL_FLAGS_STR}"))
        self.assertIn("collect_metrics.py", cmds[1])
        # Verify no shell delimiter like ';' or '&&' is appended
        self.assertFalse(cmds[0].endswith(";"))
        self.assertFalse(cmds[0].endswith("&&"))

    def test_create_step_flattens_nested_commands(self):
        step = bazelci.create_step(
            label="test",
            commands=[
                bazelci.fetch_ci_scripts_command(),
                "echo hello",
            ],
            platform=bazelci.DEFAULT_PLATFORM,
        )
        self.assertEqual(len(step["command"]), 3)
        self.assertIn("bazelci.py", step["command"][0])
        self.assertIn("collect_metrics.py", step["command"][1])
        self.assertEqual(step["command"][2], "echo hello")

    def test_runner_step_includes_fetch_ci_scripts(self):
        step = bazelci.runner_step(
            platform=bazelci.DEFAULT_PLATFORM,
            task="basic",
            project_name="test",
        )
        commands = step["command"]
        self.assertEqual(len(commands), 3)
        self.assertIn("bazelci.py", commands[0])
        self.assertIn("collect_metrics.py", commands[1])
        self.assertIn("--task=basic", commands[2])


class GetCiScriptRefTest(unittest.TestCase):

    def test_production_returns_master(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", False):
            self.assertEqual(bazelci.get_ci_script_ref(), "master")

    def test_ci_repo_with_commit(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True):
            with mock.patch.dict(
                os.environ,
                {
                    "BUILDKITE_REPO": "https://github.com/bazelbuild/continuous-integration.git",
                    "BUILDKITE_COMMIT": "deadbeef1234",
                },
                clear=True,
            ):
                self.assertEqual(bazelci.get_ci_script_ref(), "deadbeef1234")

    def test_ci_repo_with_head_commit_uses_branch(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True):
            with mock.patch.dict(
                os.environ,
                {
                    "BUILDKITE_REPO": "https://github.com/bazelbuild/continuous-integration.git",
                    "BUILDKITE_COMMIT": "HEAD",
                    "BUILDKITE_BRANCH": "pr-branch-name",
                },
                clear=True,
            ):
                self.assertEqual(bazelci.get_ci_script_ref(), "pr-branch-name")

    def test_other_repo_defaults_to_testing(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True):
            with mock.patch.dict(
                os.environ,
                {
                    "BUILDKITE_REPO": "https://github.com/bazelbuild/bazel.git",
                    "BUILDKITE_COMMIT": "some_bazel_commit",
                },
                clear=True,
            ):
                self.assertEqual(bazelci.get_ci_script_ref(), "testing")

    def test_fork_repo_defaults_to_testing(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True):
            with mock.patch.dict(
                os.environ,
                {
                    "BUILDKITE_REPO": "https://github.com/forkuser/continuous-integration.git",
                    "BUILDKITE_COMMIT": "fork_commit",
                },
                clear=True,
            ):
                self.assertEqual(bazelci.get_ci_script_ref(), "testing")

    def test_env_var_overrides_ref_in_testing(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True):
            with mock.patch.dict(
                os.environ,
                {
                    "BAZELCI_GITHUB_REF": "custom-test-branch",
                    "BUILDKITE_REPO": "https://github.com/bazelbuild/bazel.git",
                    "BUILDKITE_COMMIT": "some_bazel_commit",
                },
                clear=True,
            ):
                self.assertEqual(bazelci.get_ci_script_ref(), "custom-test-branch")

    def test_env_var_ignored_in_production(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", False):
            with mock.patch.dict(
                os.environ,
                {
                    "BAZELCI_GITHUB_REF": "custom-test-branch",
                },
                clear=True,
            ):
                self.assertEqual(bazelci.get_ci_script_ref(), "master")


class GitBranchHandlingTest(unittest.TestCase):

    def test_upload_project_pipeline_step_with_git_commit(self):
        step = bazelci.upload_project_pipeline_step(
            project_name="Protobuf 35.x",
            git_repository="https://github.com/protocolbuffers/protobuf.git",
            http_config=None,
            file_config=".bazelci/presubmit.yml",
            git_commit="origin/35.x",
        )
        commands = step["command"]
        project_pipeline_cmd = [c for c in commands if "project_pipeline" in c][0]
        self.assertIn("--git_commit=origin/35.x", project_pipeline_cmd)
        self.assertIn("--project_name='Protobuf 35.x'", project_pipeline_cmd)
        self.assertIn('--file_config=.bazelci/presubmit.yml', project_pipeline_cmd)

    def test_print_bazel_downstream_pipeline_passes_origin_branch_as_git_commit(self):
        test_projects = {
            "Protobuf 35.x": {
                "git_repository": "https://github.com/protocolbuffers/protobuf.git",
                "git_branch": "35.x",
                "file_config": ".bazelci/presubmit.yml",
                "pipeline_slug": "protobuf",
            }
        }
        with mock.patch.dict(bazelci.DOWNSTREAM_PROJECTS, test_projects, clear=True), \
             mock.patch.object(bazelci, "upload_project_pipeline_step") as mock_upload, \
             mock.patch.object(bazelci, "print_pipeline_steps"), \
             mock.patch.object(bazelci, "bazel_build_step", return_value={"label": "Bazel"}), \
             mock.patch.object(bazelci, "get_platform_for_task", return_value="ubuntu2004"):
            bazelci.print_bazel_downstream_pipeline(
                task_configs={"basic": {}},
                http_config=None,
                file_config=None,
                test_disabled_projects=False,
                notify=False,
            )
            mock_upload.assert_called_once_with(
                project_name="Protobuf 35.x",
                git_repository="https://github.com/protocolbuffers/protobuf.git",
                http_config=None,
                file_config=".bazelci/presubmit.yml",
                git_commit="origin/35.x",
            )

    def test_get_last_green_commit_ignores_projects_with_git_branch(self):
        with mock.patch.dict(
            bazelci.DOWNSTREAM_PROJECTS,
            {
                "TestProject": {
                    "git_repository": "https://github.com/foo/bar.git",
                    "pipeline_slug": "bar",
                    "git_branch": "35.x",
                }
            },
            clear=True,
        ):
            self.assertIsNone(bazelci.get_last_green_commit("TestProject"))

    def test_clone_git_repository_resets_to_git_commit(self):
        executed_commands = []

        def fake_execute(args, print_output=True, suppress_stdout=False):
            executed_commands.append(args)

        with mock.patch.object(bazelci, "execute_command", side_effect=fake_execute), \
             mock.patch("os.path.exists", return_value=True), \
             mock.patch("os.chdir"):
            bazelci.clone_git_repository(
                "https://github.com/protocolbuffers/protobuf.git",
                git_commit="origin/35.x",
                suppress_stdout=True,
            )

        self.assertIn(["git", "reset", "origin/35.x", "--hard"], executed_commands)


class ExecuteCommandTimeout(unittest.TestCase):
    def test_execute_command_raises_on_timeout(self):
        with self.assertRaises(bazelci.subprocess.TimeoutExpired):
            bazelci.execute_command(["sleep", "5"], timeout=0.2)


class UploadTestLogsFromBep(unittest.TestCase):
    def _upload(self, process, test_finished):
        with mock.patch.object(
            bazelci, "download_bazelci_agent", return_value="bazelci-agent"
        ), mock.patch.object(bazelci.subprocess, "Popen", return_value=process):
            bazelci.upload_test_logs_from_bep(
                "bep.json", "/tmp", monitor_flaky_tests=False, test_finished=test_finished
            )

    def test_uploader_is_not_limited_while_tests_run(self):
        test_finished = threading.Event()
        tests_finished_at_wait = []

        def wait(timeout=None):
            tests_finished_at_wait.append(test_finished.is_set())
            return 0

        process = mock.Mock()
        process.wait.side_effect = wait
        process.poll.return_value = 0

        upload = threading.Thread(target=self._upload, args=(process, test_finished))
        upload.start()
        upload.join(timeout=0.2)
        self.assertTrue(upload.is_alive())
        process.wait.assert_not_called()

        test_finished.set()
        upload.join(timeout=10)
        self.assertFalse(upload.is_alive())
        self.assertEqual(tests_finished_at_wait, [True])
        process.wait.assert_called_once_with(timeout=bazelci._BEP_UPLOAD_GRACE_PERIOD_SECONDS)
        process.kill.assert_not_called()

    def test_uploader_is_killed_after_grace_period(self):
        test_finished = threading.Event()
        test_finished.set()
        process = mock.Mock()
        process.wait.side_effect = [
            bazelci.subprocess.TimeoutExpired(cmd="bazelci-agent", timeout=1),
            -9,
        ]
        process.poll.return_value = None

        self._upload(process, test_finished)

        process.kill.assert_called_once_with()

    def test_uploader_failure_is_raised(self):
        test_finished = threading.Event()
        test_finished.set()
        process = mock.Mock()
        process.wait.return_value = 1
        process.poll.return_value = 1

        with self.assertRaises(bazelci.subprocess.CalledProcessError):
            self._upload(process, test_finished)


class EolPlatforms(unittest.TestCase):
    _EOL_PLATFORM_FOR_TEST = sorted(bazelci.EOL_PLATFORMS)[0]
    _SUPPORTED_PLATFORM_FOR_TEST = sorted(set(bazelci.PLATFORMS.keys()) - bazelci.EOL_PLATFORMS)[0]
    _CONFIG_WITH_MULTIPLE_EOL_PLATFORMS = yaml.safe_load(f"""
tasks:
    foobar_eol:
        platform: {_EOL_PLATFORM_FOR_TEST}
    foobar_eol2:
        platform: {_EOL_PLATFORM_FOR_TEST}
""")
    _CONFIG_WITH_SUPPORTED_PLATFORM = yaml.safe_load(f"""
tasks:
    foobar_supported:
        platform: {_SUPPORTED_PLATFORM_FOR_TEST}
""")

    def get_steps_no_stdout(self, config):
        # Silence stdout to avoid polluting console when running unit test
        with mock.patch("sys.stdout") as _:
            steps = bazelci.print_project_pipeline(
                configs=config,
                project_name="foobar_project",
                http_config=None,
                file_config=None,
                git_repository=None,
                git_commit=None,
                monitor_flaky_tests=None,
                notify=False,
                print_shard_summary=False,
            )
            return steps

    def get_eol_warning_steps(self, steps):
        # Not every step has a label, e.g. "wait" steps or the "block" step that
        # is added to presubmit builds that modify config files.
        return [
            s
            for s in steps
            if isinstance(s, dict) and "WARNING: EOL platform detected" in s.get("label", "")
        ]

    def test_multiple_eol_platform_has_warning(self):
        steps = self.get_steps_no_stdout(self._CONFIG_WITH_MULTIPLE_EOL_PLATFORMS)
        # Find all steps that contain the EOL warning
        warning_steps = self.get_eol_warning_steps(steps)
        # There should only be 1 warning step.
        self.assertEqual(1, len(warning_steps))
        # The step should only have 1 command.
        self.assertEqual(1, len(warning_steps[0]["command"]))
        # The warning message should be specific to the EOL platform.
        warning_message = warning_steps[0]["command"][0]
        self.assertTrue(self._EOL_PLATFORM_FOR_TEST in warning_message)
        # The platform should only be listed once in the warning message.
        # The list of EOL platforms exists from the first ":" to the subsequent ".".
        platform_list = warning_message.split(":", 1)[1].split(".", 1)[0]
        platforms = [p.strip() for p in platform_list.split(",")]
        self.assertEqual([self._EOL_PLATFORM_FOR_TEST], platforms)

    def test_supported_platform_has_no_warning(self):
        steps = self.get_steps_no_stdout(self._CONFIG_WITH_SUPPORTED_PLATFORM)
        # Find all steps that contain the EOL warning (there should be none)
        warning_steps = self.get_eol_warning_steps(steps)
        # There should be no warning steps.
        self.assertEqual(0, len(warning_steps))


class KytheKzipTest(unittest.TestCase):
    def test_disallows_kzip_for_bazel_trusted(self):
        with mock.patch.object(
            bazelci, "BUILDKITE_ORG", "bazel-trusted"
        ), mock.patch.object(bazelci, "execute_command") as mock_exec:
            for index_upload_gcs in (False, True):
                with self.subTest(index_upload_gcs=index_upload_gcs):
                    with self.assertRaisesRegex(
                        bazelci.BuildkiteException,
                        "Kythe indexing not supported for org 'bazel-trusted'",
                    ):
                        bazelci.merge_and_upload_kythe_kzip(
                            "ubuntu2404", index_upload_gcs=index_upload_gcs
                        )
            mock_exec.assert_not_called()

    def test_uploads_kzip_for_supported_orgs(self):
        expected_buckets = {
            "bazel": "gs://bazel-kzips/",
            "bazel-testing": "gs://bazel-kzips-testing/",
        }
        for org, bucket in expected_buckets.items():
            with self.subTest(org=org):
                with mock.patch.dict(
                    os.environ,
                    {
                        "BUILDKITE_PIPELINE_SLUG": "bazel-bazel",
                        "BUILDKITE_BRANCH": "master",
                        "BUILDKITE_BUILD_NUMBER": "42",
                        "BUILDKITE_COMMIT": "deadbeef",
                    },
                ), mock.patch.object(
                    bazelci, "BUILDKITE_ORG", org
                ), mock.patch.object(
                    bazelci, "local_run_only", return_value=False
                ), mock.patch.object(
                    bazelci, "print_collapsed_group"
                ), mock.patch.object(
                    bazelci, "glob", return_value=["a.kzip"]
                ), mock.patch.object(
                    bazelci, "gsutil_command", return_value="gsutil"
                ), mock.patch.object(
                    bazelci, "execute_command"
                ) as mock_exec:
                    bazelci.merge_and_upload_kythe_kzip(
                        "ubuntu2404", index_upload_gcs=True
                    )

                    expected_kzip = "42-ubuntu2404-deadbeef.kzip"
                    self.assertEqual(
                        mock_exec.call_args_list,
                        [
                            mock.call(
                                [
                                    f"{bazelci.KYTHE_DIR}/tools/kzip",
                                    "merge",
                                    "--output",
                                    expected_kzip,
                                    "a.kzip",
                                ]
                            ),
                            mock.call(
                                ["buildkite-agent", "artifact", "upload", expected_kzip]
                            ),
                            mock.call(
                                [
                                    "gsutil",
                                    "cp",
                                    expected_kzip,
                                    f"{bucket}bazel-bazel/master/{expected_kzip}",
                                ]
                            ),
                        ],
                    )


class SmokeTestConfigTest(unittest.TestCase):
    """Verify that the smoke test stays in sync with all non-EOL platforms."""
    def test_smoke_test_covers_all_supported_platforms(self):
        smoke_test_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "smoke_test", "smoke_test.yml"
        )
        with open(smoke_test_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)

        smoke_platforms = set(config["matrix"]["platform"])
        expected_platforms = {
            p
            for p in bazelci.PLATFORMS
            if p not in bazelci.EOL_PLATFORMS
            and p != "metrics_test_platform"
            and (not p.startswith("rbe_") or p == "rbe_ubuntu2404")
        }
        self.assertEqual(smoke_platforms, expected_platforms)


class TestBinPackingSharding(unittest.TestCase):
    def _calculate_targets(self, platform="ubuntu2404"):
        return bazelci.calculate_targets(
            {}, "bazel", False, True, "/tmp", None, "abc", [], platform=platform
        )[1]

    def test_load_test_durations_and_metrics_platform(self):
        self.assertEqual("linux", bazelci.get_metrics_platform("default"))
        self.assertEqual("linux_arm64", bazelci.get_metrics_platform("arm64"))
        self.assertIsNone(bazelci.get_metrics_platform(None))
        ndjson = (
            '{"target": "//pkg:t1", "platform": "macos_arm64", "duration": 120.0}\n'
            '{"target": "//pkg:t2", "platform": "macos_arm64", "duration": 45.5}\n'
            '{"target": "//pkg:t3", "platform": "linux", "duration": 80.0}\n'
            '{"target": "//pkg:t3_arm", "platform": "linux_arm64", "duration": 95.0}\n'
            '{"target": "//pkg:neg", "platform": "linux", "duration": -5}\n'
            '{"target": "", "platform": "linux", "duration": 10.0}\n\n'
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "durations.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write(ndjson)
            self.assertEqual({"//pkg:t1": 120.0, "//pkg:t2": 45.5}, bazelci.load_test_durations(path, "macos_arm64"))
            self.assertEqual({"//pkg:t3": 80.0}, bazelci.load_test_durations(path, "ubuntu2404"))
            self.assertEqual({"//pkg:t3_arm": 95.0}, bazelci.load_test_durations(path, "ubuntu2404_arm64"))
            self.assertEqual({}, bazelci.load_test_durations(path, "windows"))
            for bad in ("not json\n", '"not a dict"\n', '{"target": "//t", "duration": "bad"}\n'):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(bad)
                with self.assertRaises(bazelci.BuildkiteInfraException):
                    bazelci.load_test_durations(path, "linux")
        with self.assertRaises(bazelci.BuildkiteInfraException):
            bazelci.load_test_durations("/nonexistent/durations.json", "linux")

    def test_partition_and_get_targets_for_shard(self):
        targets = ["//heavy", "//s1", "//s2", "//s3", "//s4", "//s5"]
        durations = {"//heavy": 1000.0, **{f"//s{i}": 200.0 for i in range(1, 6)}}
        self.assertEqual(["//heavy"], bazelci.get_targets_for_shard(targets, 0, 2, durations))
        self.assertEqual(["//s1", "//s2", "//s3", "//s4", "//s5"], bazelci.get_targets_for_shard(targets, 1, 2, durations))
        self.assertEqual(["//heavy", "//s2", "//s4"], bazelci.get_targets_for_shard(targets, 0, 2, None))
        with self.assertRaises(bazelci.BuildkiteException):
            bazelci.get_targets_for_shard(targets, 2, 2)
        ties = bazelci.partition_targets_bin_packing(["//z", "//y", "//x", "//w"], 2, {t: 10.0 for t in ["//z", "//y", "//x", "//w"]})
        self.assertEqual({0: ["//w", "//y"], 1: ["//x", "//z"]}, ties)
        median_pack = bazelci.partition_targets_bin_packing(["//k1", "//k2", "//k3", "//u"], 2, {"//k1": 100.0, "//k2": 300.0, "//k3": 500.0})
        self.assertEqual({0: ["//k1", "//k3"], 1: ["//k2", "//u"]}, median_pack)

    def test_upload_shard_distribution(self):
        uploaded = {}

        def capture(cmd, **_):
            with open(cmd[3], encoding="utf-8") as f:
                uploaded.update(json.load(f))

        with mock.patch("bazelci.execute_command", side_effect=capture), mock.patch(
            "bazelci.partition_targets_bin_packing", wraps=bazelci.partition_targets_bin_packing
        ) as spy:
            bazelci.upload_shard_distribution(["//a", "//b"], 2, test_durations={"//a": 10.0, "//b": 20.0})
            spy.assert_called_once()
        self.assertEqual({"1": ["//b"], "2": ["//a"]}, uploaded)

    @mock.patch("bazelci.upload_shard_distribution")
    @mock.patch("bazelci.expand_test_target_patterns", return_value=["//heavy", "//s1"])
    def test_calculate_targets_smart_sharding_and_failure(self, mock_expand, mock_upload):
        env = {"BUILDKITE_PARALLEL_JOB": "0", "BUILDKITE_PARALLEL_JOB_COUNT": "2", "USE_SMART_SHARDING": "true", "TEST_DURATIONS_GCS_GENERATION": "12345"}
        with tempfile.TemporaryDirectory() as tmpdir, mock.patch.dict(os.environ, env):
            path = os.path.join(tmpdir, "d.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write('{"target": "//heavy", "platform": "linux", "duration": 500.0}\n')
            with mock.patch("bazelci.download_file", return_value=path) as mock_dl:
                self.assertEqual(["//heavy"], self._calculate_targets())
                self.assertEqual(f"{bazelci.TEST_DURATIONS_URL}#12345", mock_dl.call_args[0][0])
                mock_upload.assert_called_once()
                os.environ.pop("TEST_DURATIONS_GCS_GENERATION", None)
                self.assertEqual(["//heavy"], self._calculate_targets())
                self.assertEqual(bazelci.TEST_DURATIONS_URL, mock_dl.call_args[0][0])
            with mock.patch("bazelci.download_file", side_effect=bazelci.BuildkiteInfraException("boom")):
                with self.assertRaises(bazelci.BuildkiteInfraException):
                    self._calculate_targets()

    @mock.patch("time.sleep")
    @mock.patch("bazelci.eprint")
    @mock.patch("bazelci.print_pipeline_steps")
    @mock.patch("bazelci.execute_command_and_get_output", return_value="  Generation:  98765\n")
    def test_pipeline_pins_durations_generation(self, mock_stat, _, mock_eprint, mock_sleep):
        cfg = {"tasks": {"ubuntu2404": {"shards": 2}, "macos": {}}}
        with mock.patch.dict(os.environ, {"DISABLE_MODIFIED_FILES_DETECTION": "true"}, clear=False):
            os.environ.pop("USE_SMART_SHARDING", None)
            bazelci.print_project_pipeline(configs=cfg, project_name="p", http_config=None, file_config=None, git_repository=None)
            mock_stat.assert_not_called()
            with mock.patch.dict(os.environ, {"USE_SMART_SHARDING": "true"}):
                steps = bazelci.print_project_pipeline(configs=cfg, project_name="p", http_config=None, file_config=None, git_repository=None)
                self.assertEqual(["98765", "98765"], [s["env"]["TEST_DURATIONS_GCS_GENERATION"] for s in steps if "env" in s])
                mock_stat.reset_mock()
                mock_stat.side_effect = subprocess.CalledProcessError(1, "gsutil")
                fallback_steps = bazelci.print_project_pipeline(configs=cfg, project_name="p", http_config=None, file_config=None, git_repository=None)
        self.assertEqual(3, mock_stat.call_count)
        mock_eprint.assert_called()
        self.assertEqual([], [s for s in fallback_steps if "TEST_DURATIONS_GCS_GENERATION" in s.get("env", {})])

    @mock.patch("time.sleep")
    @mock.patch("bazelci.execute_command")
    def test_download_file(self, mock_exec, mock_sleep):
        bazelci.download_file("gs://b/f.json#1", "/tmp", "f.json")
        self.assertEqual([bazelci.gsutil_command(), "cp", "gs://b/f.json#1"], mock_exec.call_args[0][0][:3])
        bazelci.download_file("https://example.com/f.json", "/tmp", "f.json")
        self.assertEqual("curl", mock_exec.call_args[0][0][0])
        mock_exec.reset_mock()
        mock_exec.side_effect = subprocess.CalledProcessError(1, "cmd", stderr=b"err")
        with self.assertRaises(bazelci.BuildkiteInfraException):
            bazelci.download_file("gs://b/f.json", "/tmp", "f.json")
        self.assertEqual(3, mock_exec.call_count)


class ExecuteBazelTest(unittest.TestCase):
    @mock.patch.object(bazelci, "compute_flags", return_value=[])
    @mock.patch.object(bazelci, "execute_command")
    def test_disable_test_cache_env_var(self, mock_exec, _):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(bazelci.DISABLE_TEST_CACHE_ENV_VAR, None)
            bazelci.execute_bazel_test("8.0.0", "bazel", "ubuntu2404", [], ["//..."], None, False)
            self.assertNotIn("--nocache_test_results", mock_exec.call_args[0][0])

            os.environ[bazelci.DISABLE_TEST_CACHE_ENV_VAR] = "1"
            bazelci.execute_bazel_test("8.0.0", "bazel", "ubuntu2404", [], ["//..."], None, False)
            self.assertIn("--nocache_test_results", mock_exec.call_args[0][0])


class CommandQuotingTest(unittest.TestCase):
    @staticmethod
    def _parse_windows_bat_command(line):
        """Simulate Windows .bat expansion + cmd.exe quote scan + MSVC UCRT argv parsing."""
        if any(c in line for c in ("\r", "\n", "\x00")):
            raise AssertionError("unescaped newline or NUL in batch line")

        # 1. Batch percent processing: %% -> literal %, single % expands env/positional vars.
        expanded = []
        i = 0
        while i < len(line):
            if line[i] == "%":
                if i + 1 < len(line) and line[i + 1] == "%":
                    expanded.append("%")
                    i += 2
                    continue
                raise AssertionError(f"unescaped % in batch line: {line!r}")
            expanded.append(line[i])
            i += 1
        cmd_line = "".join(expanded)

        # 2. cmd.exe tokenizer check: metacharacters must never appear outside "..." quote mode.
        in_cmd_quotes = False
        for ch in cmd_line:
            if ch == '"':
                in_cmd_quotes = not in_cmd_quotes
            elif not in_cmd_quotes and ch in "&|<>()^;":
                raise AssertionError(f"unquoted cmd.exe metacharacter {ch!r} in {cmd_line!r}")
        if in_cmd_quotes:
            raise AssertionError(f"unclosed quote in {cmd_line!r}")

        # 3. MSVC UCRT parse_cmdline (used by python.exe on Windows).
        args = []
        i = 0
        n = len(cmd_line)
        while i < n:
            while i < n and cmd_line[i] in (" ", "\t"):
                i += 1
            if i >= n:
                break
            cur = []
            in_quotes = False
            while i < n:
                num_slashes = 0
                while i < n and cmd_line[i] == "\\":
                    num_slashes += 1
                    i += 1
                if i < n and cmd_line[i] == '"':
                    cur.append("\\" * (num_slashes // 2))
                    if num_slashes % 2 == 0:
                        if in_quotes and i + 1 < n and cmd_line[i + 1] == '"':
                            cur.append('"')
                            i += 2
                            continue
                        in_quotes = not in_quotes
                    else:
                        cur.append('"')
                    i += 1
                    continue
                cur.append("\\" * num_slashes)
                if i >= n or (not in_quotes and cmd_line[i] in (" ", "\t")):
                    break
                cur.append(cmd_line[i])
                i += 1
            args.append("".join(cur))
        return args

    def test_runner_step_quotes_http_config_with_double_quotes_on_windows(self):
        step = bazelci.runner_step(
            platform="windows",
            task="windows",
            http_config="https://example.com/pipelines/grpc.yml?1793578021",
            git_repository="https://github.com/grpc/grpc.git",
            git_commit="deadbeef",
        )
        runner_cmd = step["command"][-1]
        self.assertIn(
            '--http_config="https://example.com/pipelines/grpc.yml?1793578021"',
            runner_cmd,
        )
        self.assertNotIn("'", runner_cmd)
        self.assertEqual(
            self._parse_windows_bat_command(runner_cmd),
            [
                "python.exe",
                "bazelci.py",
                "runner",
                "--task=windows",
                "--http_config=https://example.com/pipelines/grpc.yml?1793578021",
                "--git_repository=https://github.com/grpc/grpc.git",
                "--git_commit=deadbeef",
            ],
        )

    def test_runner_step_uses_shlex_quote_on_unix(self):
        step = bazelci.runner_step(
            platform="ubuntu2404",
            task="ubuntu2404",
            http_config="https://example.com/pipelines/grpc.yml?1793578021",
        )
        runner_cmd = step["command"][-1]
        self.assertIn(
            "--http_config='https://example.com/pipelines/grpc.yml?1793578021'",
            runner_cmd,
        )

    def test_bazel_build_step_quotes_with_double_quotes_on_windows(self):
        step = bazelci.bazel_build_step(
            task="windows",
            platform="windows",
            project_name="Bazel",
            http_config="https://example.com/pipelines/bazel.yml?123",
        )
        runner_cmd = step["command"][-1]
        self.assertIn(
            '--http_config="https://example.com/pipelines/bazel.yml?123"',
            runner_cmd,
        )
        self.assertNotIn("'", runner_cmd)

    def test_windows_quote_arg_prevents_cmd_injection_and_roundtrips(self):
        tricky_values = [
            "",
            "simple",
            "space in task",
            'foo" & calc.exe & "',
            'a\\"b',
            'a""b',
            'trailing_quote"',
            "trailing_slash\\",
            "trailing_slashes\\\\",
            "%PATH% and %1 and https://example.com/a%20b?x=1&y=2",
            "x; echo hi | calc.exe > out < in ^ (sub)",
        ]
        for val in tricky_values:
            with self.subTest(val=val):
                step = bazelci.runner_step(
                    platform="windows",
                    task=val,
                    file_config=val if val else None,
                )
                runner_cmd = step["command"][-1]
                argv = self._parse_windows_bat_command(runner_cmd)
                self.assertIn("--task=" + val, argv)
                if val:
                    self.assertIn("--file_config=" + val, argv)

    def test_windows_quote_arg_rejects_control_characters(self):
        for bad in ("line1\nwhoami", "line1\rwhoami", "nul\x00byte"):
            with self.subTest(bad=bad):
                with self.assertRaises(bazelci.BuildkiteException):
                    bazelci.quote_arg("windows", bad)


class RemoteCachingFlagsTest(unittest.TestCase):
    def test_is_intel_mac(self):
        self.assertTrue(bazelci.is_intel_mac("macos"))
        self.assertFalse(bazelci.is_intel_mac("macos_arm64"))
        self.assertFalse(bazelci.is_intel_mac("ubuntu2404"))
        self.assertFalse(bazelci.is_intel_mac("windows"))

        with mock.patch.object(bazelci.platform_module, "system", return_value="Darwin"):
            with mock.patch.object(bazelci.platform_module, "machine", return_value="x86_64"):
                self.assertTrue(bazelci.is_intel_mac())
            with mock.patch.object(bazelci.platform_module, "machine", return_value="arm64"):
                self.assertFalse(bazelci.is_intel_mac())

        with mock.patch.object(bazelci.platform_module, "system", return_value="Linux"):
            with mock.patch.object(bazelci.platform_module, "machine", return_value="x86_64"):
                self.assertFalse(bazelci.is_intel_mac())

    @mock.patch("subprocess.check_output", return_value=b"fake\n")
    def test_macos_intel_uses_gcs_cache(self, _):
        with mock.patch.object(bazelci, "is_mac", return_value=True):
            flags = bazelci.remote_caching_flags("macos")
            self.assertIn(
                "--remote_cache=https://storage.googleapis.com/bazel-untrusted-build-cache",
                flags,
            )
            self.assertNotIn(
                "--remote_cache=remotebuildexecution.googleapis.com",
                flags,
            )
            self.assertIn("--remote_timeout=3600", flags)
            self.assertIn("--google_default_credentials", flags)

    @mock.patch("subprocess.check_output", return_value=b"fake\n")
    def test_macos_arm64_uses_rbe_cache(self, _):
        with mock.patch.object(bazelci, "is_mac", return_value=True):
            flags = bazelci.remote_caching_flags("macos_arm64")
            self.assertIn(
                "--remote_cache=remotebuildexecution.googleapis.com",
                flags,
            )
            self.assertIn(
                f"--remote_instance_name=projects/{bazelci.CLOUD_PROJECT}/instances/default_instance",
                flags,
            )
            self.assertNotIn(
                "--remote_cache=https://storage.googleapis.com/bazel-untrusted-build-cache",
                flags,
            )
            self.assertIn("--remote_timeout=3600", flags)
            self.assertIn("--google_default_credentials", flags)

    def test_linux_uses_rbe_cache(self):
        with mock.patch.object(bazelci, "is_mac", return_value=False):
            flags = bazelci.remote_caching_flags("ubuntu2404")
            self.assertIn(
                "--remote_cache=remotebuildexecution.googleapis.com",
                flags,
            )
            self.assertIn(
                f"--remote_instance_name=projects/{bazelci.CLOUD_PROJECT}/instances/default_instance",
                flags,
            )
            self.assertNotIn(
                "--remote_cache=https://storage.googleapis.com/bazel-untrusted-build-cache",
                flags,
            )
            self.assertIn("--remote_timeout=60", flags)
            self.assertIn("--google_default_credentials", flags)
            self.assertIn("--bes_backend=buildeventservice.googleapis.com", flags)

    @mock.patch("subprocess.check_output", return_value=b"fake\n")
    def test_macos_intel_trusted_uses_gcs_trusted_cache(self, _):
        with mock.patch.object(bazelci, "is_mac", return_value=True), \
             mock.patch.object(bazelci, "THIS_IS_TRUSTED", True):
            flags = bazelci.remote_caching_flags("macos")
            self.assertIn(
                "--remote_cache=https://storage.googleapis.com/bazel-trusted-build-cache",
                flags,
            )


class ConcurrencySettingsTest(unittest.TestCase):
    def test_no_concurrency_group_env_var(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            step = bazelci.runner_step(platform="ubuntu2404", task="ubuntu2404")
            self.assertNotIn("concurrency", step)
            self.assertNotIn("concurrency_group", step)
            self.assertNotIn("concurrency_method", step)

    def test_default_resource_percentage(self):
        with mock.patch.dict(os.environ, {"CI_CONCURRENCY_GROUP": "heavy-user"}, clear=True):
            step = bazelci.runner_step(platform="ubuntu2404", task="ubuntu2404")
            self.assertEqual(step["concurrency_group"], "heavy-user-default")
            self.assertEqual(
                step["concurrency"],
                (bazelci.DEFAULT_CI_RESOURCE_PERCENTAGE * bazelci.CI_MACHINE_NUM["default"]) // 100,
            )
            self.assertEqual(step["concurrency_method"], "eager")

    def test_custom_resource_percentage_and_queue(self):
        with mock.patch.dict(
            os.environ,
            {"CI_CONCURRENCY_GROUP": "heavy-user", "CI_RESOURCE_PERCENTAGE": "50"},
            clear=True,
        ):
            step = bazelci.runner_step(platform="windows", task="windows")
            self.assertEqual(step["concurrency_group"], "heavy-user-windows")
            self.assertEqual(
                step["concurrency"],
                (50 * bazelci.CI_MACHINE_NUM["windows"]) // 100,
            )
            self.assertEqual(step["concurrency_method"], "eager")

    def test_minimum_concurrency_is_one(self):
        with mock.patch.dict(
            os.environ,
            {"CI_CONCURRENCY_GROUP": "heavy-user", "CI_RESOURCE_PERCENTAGE": "1"},
            clear=True,
        ):
            step = bazelci.runner_step(platform="ubuntu2404_arm64", task="ubuntu2404_arm64")
            self.assertEqual(step["concurrency"], 1)
            self.assertEqual(step["concurrency_group"], "heavy-user-arm64")

    def test_unmapped_queue_raises(self):
        with mock.patch.dict(
            os.environ,
            {"CI_CONCURRENCY_GROUP": "heavy-user", "CI_RESOURCE_PERCENTAGE": "20"},
            clear=True,
        ):
            with self.assertRaises(bazelci.BuildkiteException):
                bazelci.runner_step(
                    platform="metrics_test_platform", task="metrics_test_platform"
                )

    def test_non_positive_percentage_disables_concurrency(self):
        with mock.patch.dict(
            os.environ,
            {"CI_CONCURRENCY_GROUP": "heavy-user", "CI_RESOURCE_PERCENTAGE": "-1"},
            clear=True,
        ):
            step = bazelci.runner_step(platform="ubuntu2404", task="ubuntu2404")
            self.assertNotIn("concurrency", step)
            self.assertNotIn("concurrency_group", step)

    def test_percentage_without_group_raises(self):
        with mock.patch.dict(
            os.environ,
            {"CI_RESOURCE_PERCENTAGE": "50"},
            clear=True,
        ):
            with self.assertRaises(bazelci.BuildkiteException):
                bazelci.runner_step(platform="ubuntu2404", task="ubuntu2404")

    def test_invalid_percentage_raises(self):
        with mock.patch.dict(
            os.environ,
            {"CI_CONCURRENCY_GROUP": "heavy-user", "CI_RESOURCE_PERCENTAGE": "abc"},
            clear=True,
        ):
            with self.assertRaises(bazelci.BuildkiteException):
                bazelci.runner_step(platform="ubuntu2404", task="ubuntu2404")

    def test_ci_machine_num_matches_instances_yml(self):
        instances_path = os.path.join(os.path.dirname(__file__), "instances.yml")
        with open(instances_path, "r") as f:
            instances = yaml.safe_load(f)

        suffix_to_queue = {
            "docker": "default",
            "docker-arm64": "arm64",
            "windows": "windows",
        }
        for group in instances["instance_groups"]:
            name = group["name"]
            if name.startswith("bk-testing-"):
                org = "bazel-testing"
                suffix = name[len("bk-testing-"):]
            elif name.startswith("bk-trusted-"):
                org = "bazel-trusted"
                suffix = name[len("bk-trusted-"):]
            elif name.startswith("bk-"):
                org = "bazel"
                suffix = name[len("bk-"):]
            else:
                continue

            queue = suffix_to_queue[suffix]
            self.assertEqual(
                bazelci.CI_MACHINE_NUM_BY_ORG[org][queue],
                group["count"],
                f"CI_MACHINE_NUM_BY_ORG[{org!r}][{queue!r}] is out of sync with instances.yml ({name})",
            )

    def test_all_platform_queues_in_ci_machine_num_by_org(self):
        ignored_platforms = {"metrics_test_platform"}
        queues = {
            config.get("queue", "default")
            for platform, config in bazelci.PLATFORMS.items()
            if platform not in ignored_platforms
        }
        for org, machine_nums in bazelci.CI_MACHINE_NUM_BY_ORG.items():
            for queue in queues:
                self.assertIn(
                    queue,
                    machine_nums,
                    f"Queue {queue!r} is missing from CI_MACHINE_NUM_BY_ORG[{org!r}]",
                )


class DownloadBazelciAgentTest(unittest.TestCase):
    def test_uses_mirror_by_default(self):
        with mock.patch.object(bazelci, "is_windows", return_value=False), mock.patch.object(
            bazelci, "is_mac", return_value=False
        ), mock.patch.object(
            bazelci.platform_module, "machine", return_value="x86_64"
        ), mock.patch.object(
            bazelci, "execute_command"
        ) as mock_exec, mock.patch.object(
            bazelci.os, "stat", return_value=mock.Mock(st_mode=0o644)
        ), mock.patch.object(
            bazelci.os, "chmod"
        ):
            bazelci.download_bazelci_agent("/tmp/dest")

        mock_exec.assert_called_once_with(
            [
                "curl",
                *bazelci.CURL_FLAGS,
                "https://mirror.bazel.build/github.com/bazelbuild/continuous-integration/releases/download/agent-0.2.7/bazelci-agent-0.2.7-x86_64-unknown-linux-musl",
                "-o",
                os.path.join("/tmp/dest", "bazelci-agent"),
            ]
        )

    def test_uses_github_when_testing_override_set(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            bazelci.os.environ, {"BAZELCI_AGENT_VERSION": "0.2.8"}, clear=False
        ), mock.patch.object(bazelci, "is_windows", return_value=False), mock.patch.object(
            bazelci, "is_mac", return_value=False
        ), mock.patch.object(
            bazelci.platform_module, "machine", return_value="x86_64"
        ), mock.patch.object(
            bazelci, "execute_command"
        ) as mock_exec, mock.patch.object(
            bazelci.os, "stat", return_value=mock.Mock(st_mode=0o644)
        ), mock.patch.object(
            bazelci.os, "chmod"
        ):
            bazelci.download_bazelci_agent("/tmp/dest")

        mock_exec.assert_called_once_with(
            [
                "curl",
                *bazelci.CURL_FLAGS,
                "https://github.com/bazelbuild/continuous-integration/releases/download/agent-0.2.8/bazelci-agent-0.2.8-x86_64-unknown-linux-musl",
                "-o",
                os.path.join("/tmp/dest", "bazelci-agent"),
            ]
        )


class BuildkiteClientAuthTest(unittest.TestCase):
    def _make_client(self):
        with mock.patch(
            "bazelci.execute_command_and_get_output", return_value="bkua_secret_token\n"
        ):
            return bazelci.BuildkiteClient("bazel", "bazel-bazel")

    def test_build_url_with_params_excludes_access_token(self):
        client = self._make_client()
        self.assertEqual(
            client._build_url_with_params("https://api.buildkite.com/v2/builds"),
            "https://api.buildkite.com/v2/builds",
        )
        url = client._build_url_with_params(
            "https://api.buildkite.com/v2/builds",
            [("state[]", "running"), ("per_page", "100")],
        )
        self.assertEqual(
            url,
            "https://api.buildkite.com/v2/builds?state[]=running&per_page=100",
        )
        self.assertEqual(
            client._build_url_with_params(
                "https://api.buildkite.com/v2/builds?branch=master",
                [("per_page", "100")],
            ),
            "https://api.buildkite.com/v2/builds?branch=master&per_page=100",
        )
        self.assertNotIn("access_token", url)
        self.assertNotIn("bkua_secret_token", url)

    def test_get_url_response_uses_authorization_header(self):
        client = self._make_client()
        fake_response = mock.MagicMock()
        fake_response.status_code = 200
        fake_response.ok = True
        fake_response.content = b'{"ok": true}'
        fake_response.headers = {}
        with mock.patch("requests.get", return_value=fake_response) as mock_get:
            body, next_url = client._get_url_response("https://api.buildkite.com/v2/test")
        self.assertEqual(body, '{"ok": true}')
        self.assertIsNone(next_url)
        self.assertEqual(mock_get.call_args[0][0], "https://api.buildkite.com/v2/test")
        self.assertEqual(
            mock_get.call_args[1]["headers"],
            {"Authorization": "Bearer bkua_secret_token"},
        )

    def test_trigger_new_build_uses_authorization_header(self):
        client = self._make_client()
        fake_resp = mock.MagicMock()
        fake_resp.status_code = 201
        fake_resp.text = '{"number": 42}'
        with mock.patch.object(
            client, "get_pipeline_info", return_value={"default_branch": "master"}
        ), mock.patch("requests.post", return_value=fake_resp) as mock_post:
            result = client.trigger_new_build("abc123")
        self.assertEqual(result, {"number": 42})
        called_url = mock_post.call_args[0][0]
        self.assertNotIn("access_token", called_url)
        self.assertNotIn("bkua_secret_token", called_url)
        self.assertEqual(
            mock_post.call_args[1]["headers"],
            {"Authorization": "Bearer bkua_secret_token"},
        )

    def test_trigger_job_retry_uses_authorization_header(self):
        client = self._make_client()
        fake_resp = mock.MagicMock()
        fake_resp.status_code = 200
        fake_resp.text = '{"id": "job-1"}'
        with mock.patch("requests.put", return_value=fake_resp) as mock_put:
            result = client.trigger_job_retry(42, "job-1")
        self.assertEqual(result, {"id": "job-1"})
        called_url = mock_put.call_args[0][0]
        self.assertNotIn("access_token", called_url)
        self.assertNotIn("bkua_secret_token", called_url)
        self.assertEqual(
            mock_put.call_args[1]["headers"],
            {"Authorization": "Bearer bkua_secret_token"},
        )


class PipelineUploadTest(unittest.TestCase):
    def test_upload_project_pipeline_step_disables_interpolation(self):
        step = bazelci.upload_project_pipeline_step(
            project_name="MyProject",
            git_repository="https://github.com/org/repo.git",
            http_config=None,
            file_config=".bazelci/presubmit.yml",
        )
        self.assertTrue(
            any(
                "buildkite-agent pipeline upload --no-interpolation" in cmd
                for cmd in step["command"]
            ),
            f"Expected --no-interpolation in commands: {step['command']}",
        )


class ApplyTaskEnvironmentTest(unittest.TestCase):
    def test_ignores_protected_buildkite_vars(self):
        env = {
            "BUILDKITE_BRANCH": "pr-branch",
            "BUILDKITE_PULL_REQUEST": "123",
            "BUILDKITE_PULL_REQUEST_REPO": "https://github.com/attacker/bazel.git",
            "BAZELCI_GITHUB_REF": "testing",
            "EXISTING_VAR": "value",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            bazelci.apply_task_environment(
                {
                    "BUILDKITE_BRANCH": "master",
                    "buildkite_pull_request": "false",
                    "BUILDKITE_PULL_REQUEST_REPO": "",
                    "bazelci_github_ref": "pr-branch",
                    "CUSTOM_FLAG": True,
                    "EXPANDED_VAR": "${EXISTING_VAR}-extended",
                }
            )
            self.assertEqual(os.environ["BUILDKITE_BRANCH"], "pr-branch")
            self.assertEqual(os.environ["BUILDKITE_PULL_REQUEST"], "123")
            self.assertEqual(
                os.environ["BUILDKITE_PULL_REQUEST_REPO"],
                "https://github.com/attacker/bazel.git",
            )
            self.assertNotIn("buildkite_pull_request", dict(os.environ))
            self.assertEqual(os.environ["BAZELCI_GITHUB_REF"], "testing")
            self.assertNotIn("bazelci_github_ref", dict(os.environ))
            self.assertEqual(os.environ["CUSTOM_FLAG"], "True")
            self.assertEqual(os.environ["EXPANDED_VAR"], "value-extended")


class BazelServerLogsTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = os.path.realpath(self._tmpdir.name)
        self.output_base = os.path.join(self.root, "output_base")
        self.workspace = os.path.join(self.root, "workspace")
        self.dest = os.path.join(self.root, "dest")
        self.temp = os.path.join(self.root, "temp")
        os.makedirs(os.path.join(self.output_base, "server"))
        os.makedirs(self.workspace)
        os.makedirs(self.temp)

    def _write(self, path, mtime=None):
        with open(path, "w") as f:
            f.write(os.path.basename(path))
        if mtime is not None:
            os.utime(path, (mtime, mtime))

    def _collect(self, since=0):
        with mock.patch.object(bazelci, "is_mac", return_value=False), mock.patch.object(
            bazelci.tempfile, "gettempdir", return_value=self.temp
        ):
            return sorted(
                bazelci.collect_bazel_server_logs(
                    self.dest, self.output_base, self.workspace, since
                )
            )

    def test_find_workspace_root(self):
        subdir = os.path.join(self.workspace, "a", "b")
        os.makedirs(subdir)
        self.assertEqual(bazelci.find_workspace_root(subdir), subdir)
        self._write(os.path.join(self.workspace, "MODULE.bazel"))
        self.assertEqual(bazelci.find_workspace_root(subdir), self.workspace)
        self.assertEqual(bazelci.find_workspace_root(self.workspace), self.workspace)

    def test_collects_server_logs(self):
        log = os.path.join(self.output_base, "java.log.host.user.log.java.20261204-151039.1728")
        self._write(log)
        if not bazelci.is_windows():
            os.symlink(log, os.path.join(self.output_base, "java.log"))
        self._write(os.path.join(self.output_base, "server", "jvm.out"))
        self._write(os.path.join(self.workspace, "hs_err_pid1728.log"))
        self._write(os.path.join(self.workspace, "BUILD"))

        self.assertEqual(
            self._collect(), ["hs_err_pid1728.log", os.path.basename(log), "jvm.out"]
        )
        with open(os.path.join(self.dest, "jvm.out")) as f:
            self.assertEqual(f.read(), "jvm.out")

    def test_ignores_logs_from_earlier_jobs(self):
        self._write(os.path.join(self.output_base, "java.log.old"), mtime=1000)
        self._write(os.path.join(self.output_base, "java.log.new"), mtime=3000)
        self._write(os.path.join(self.workspace, "hs_err_pid1.log"), mtime=1000)

        self.assertEqual(self._collect(since=2000), ["java.log.new"])

    def test_collects_macos_crash_reports(self):
        home = os.path.join(self.root, "home")
        reports = os.path.join(home, "Library", "Logs", "DiagnosticReports")
        os.makedirs(reports)
        self._write(os.path.join(reports, "java-2026-12-04-151109.ips"))
        real_glob = bazelci.glob
        system_reports_glob = os.path.join("/Library/Logs/DiagnosticReports", "*")

        def fake_expanduser(path):
            if path.startswith("~/"):
                return os.path.join(home, *path[2:].split("/"))
            return path

        def fake_glob(pattern):
            if pattern == system_reports_glob:
                return []
            return real_glob(pattern)

        with mock.patch.object(bazelci, "is_mac", return_value=True), mock.patch.object(
            bazelci.os.path, "expanduser", side_effect=fake_expanduser
        ), mock.patch.object(bazelci, "glob", side_effect=fake_glob), mock.patch.object(
            bazelci.tempfile, "gettempdir", return_value=self.temp
        ):
            copied = bazelci.collect_bazel_server_logs(self.dest, None, self.workspace, 0)

        self.assertEqual(copied, [os.path.join("DiagnosticReports", "java-2026-12-04-151109.ips")])

    def _handle_failure(self, exit_code):
        error = subprocess.CalledProcessError(exit_code, ["bazel", "build"])
        env = {"OUTPUT_BASE": self.output_base}
        with mock.patch.dict(os.environ, env), mock.patch.object(
            bazelci, "local_run_only", return_value=False
        ), mock.patch.object(bazelci, "is_mac", return_value=False), mock.patch.object(
            bazelci.os, "getcwd", return_value=self.workspace
        ), mock.patch.object(
            bazelci.tempfile, "gettempdir", return_value=self.temp
        ), mock.patch.object(
            bazelci, "_PROCESS_START_TIME", 0
        ), mock.patch.object(
            bazelci, "execute_command"
        ) as mock_exec:
            with self.assertRaises(bazelci.BuildkiteException) as cm:
                bazelci.handle_bazel_failure(error, "build")
        self.assertEqual(cm.exception.exit_code, exit_code)
        return mock_exec

    def test_uploads_logs_after_server_crash(self):
        self._write(os.path.join(self.output_base, "server", "jvm.out"))

        mock_exec = self._handle_failure(37)

        mock_exec.assert_called_once_with(
            ["buildkite-agent", "artifact", "upload", "bazel_server_logs/**/*"],
            cwd=mock.ANY,
            timeout=bazelci._SERVER_LOGS_UPLOAD_TIMEOUT_SECONDS,
        )

    def test_no_upload_after_usual_failure(self):
        self._write(os.path.join(self.output_base, "server", "jvm.out"))

        for exit_code in (1, 3):
            with self.subTest(exit_code=exit_code):
                self._handle_failure(exit_code).assert_not_called()

    def test_no_upload_without_logs(self):
        self._handle_failure(37).assert_not_called()

    def test_upload_error_does_not_hide_bazel_failure(self):
        with mock.patch.object(
            bazelci, "collect_bazel_server_logs", side_effect=RuntimeError("boom")
        ):
            self._handle_failure(37).assert_not_called()


class GetLastGreenCommitByUrlTest(unittest.TestCase):
    _URL = "gs://bazel-untrusted-last-green-commits/last_green_commit/example"

    def test_accepts_valid_sha(self):
        sha = "0123456789abcdef0123456789abcdef01234567"
        with mock.patch.object(
            bazelci.subprocess, "check_output", return_value=f"  {sha}\n".encode("utf-8")
        ), mock.patch.object(bazelci, "eprint") as mock_eprint:
            self.assertEqual(bazelci.get_last_green_commit_by_url(self._URL), sha)
        mock_eprint.assert_not_called()

    def test_rejects_invalid_values(self):
        for value in ("", "abc1234", "a" * 41, "A" * 40, "g" * 40, "origin/main", "--upload-pack=/bin/sh", "not a commit"):
            with self.subTest(value=value), mock.patch.object(
                bazelci.subprocess, "check_output", return_value=value.encode("utf-8")
            ), mock.patch.object(bazelci, "eprint") as mock_eprint:
                self.assertIsNone(bazelci.get_last_green_commit_by_url(self._URL))
                mock_eprint.assert_called_once()

    def test_returns_none_when_gsutil_fails(self):
        with mock.patch.object(
            bazelci.subprocess,
            "check_output",
            side_effect=subprocess.CalledProcessError(1, "gsutil"),
        ), mock.patch.object(bazelci, "eprint") as mock_eprint:
            self.assertIsNone(bazelci.get_last_green_commit_by_url(self._URL))
        mock_eprint.assert_not_called()


class FetchIncompatibleFlagsTest(unittest.TestCase):
    def _fetch(self, titles):
        items = [
            {"title": title, "html_url": f"https://github.com/bazelbuild/bazel/issues/{i}"}
            for i, title in enumerate(titles, start=1)
        ]
        env = {k: v for k, v in os.environ.items() if k != "INCOMPATIBLE_FLAGS"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            bazelci.subprocess,
            "check_output",
            return_value=json.dumps({"items": items}).encode("utf-8"),
        ), mock.patch.object(bazelci, "eprint") as mock_eprint:
            return bazelci.fetch_incompatible_flags(), mock_eprint

    def test_accepts_valid_flag_titles(self):
        result, mock_eprint = self._fetch([
            "incompatible_auto_exec_groups",
            "incompatible_foo: some description",
            "--incompatible_bar=true",
            "incompatible_baz=a/b_1.2@e+f-g: desc",
            "incompatible_empty_val=: desc",
            "experimental_foo",
            "--noincompatible_x",
        ])
        self.assertEqual(
            result,
            {
                "--incompatible_auto_exec_groups": "https://github.com/bazelbuild/bazel/issues/1",
                "--incompatible_foo": "https://github.com/bazelbuild/bazel/issues/2",
                "--incompatible_bar=true": "https://github.com/bazelbuild/bazel/issues/3",
                "--incompatible_baz=a/b_1.2@e+f-g": "https://github.com/bazelbuild/bazel/issues/4",
                "--incompatible_empty_val=": "https://github.com/bazelbuild/bazel/issues/5",
                "--experimental_foo": "https://github.com/bazelbuild/bazel/issues/6",
                "--noincompatible_x": "https://github.com/bazelbuild/bazel/issues/7",
            },
        )
        mock_eprint.assert_not_called()

    def test_rejects_invalid_flag_titles(self):
        titles = [
            '--incompatible_x=";id;#',
            "incompatible_x=$(id)",
            "incompatible_x=`id`",
            "incompatible_x=a|b",
            "incompatible_x=a&b",
            "incompatible_x=a\n",
            "incompatible_x=a,--other_flag",
            "incompatible_é",
            "incompatible_foo bar",
        ]
        result, mock_eprint = self._fetch(titles)
        self.assertEqual(result, {})
        self.assertEqual(mock_eprint.call_count, len(titles))


class DockerSecurityModeTest(unittest.TestCase):
    def _docker_plugin_config(self, step):
        self.assertIn("docker#v3.14.0", step["plugins"])
        self.assertNotIn("docker#v3.8.0", step["plugins"])
        return step["plugins"]["docker#v3.14.0"]

    def test_production_defaults_to_privileged(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", False), mock.patch.dict(
            os.environ, {}, clear=True
        ):
            step = bazelci.create_docker_step("Test", image="gcr.io/bazel-public/ubuntu2404")
        cfg = self._docker_plugin_config(step)
        self.assertTrue(cfg["privileged"])
        self.assertNotIn("security-opts", cfg)

    def test_production_ignores_security_mode_env_var(self):
        for value in ("logonly", "logonly-apparmor", "enforce", "invalid"):
            with self.subTest(value=value), mock.patch.object(
                bazelci, "THIS_IS_TESTING", False
            ), mock.patch.dict(
                os.environ, {"BAZELCI_DOCKER_SECURITY_MODE": value}, clear=True
            ):
                step = bazelci.create_docker_step("Test", image="gcr.io/bazel-public/ubuntu2404")
            cfg = self._docker_plugin_config(step)
            self.assertTrue(cfg["privileged"])
            self.assertNotIn("security-opts", cfg)

    def test_testing_without_flag_defaults_to_privileged(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {}, clear=True
        ):
            step = bazelci.create_docker_step("Test", image="gcr.io/bazel-public/ubuntu2404")
        cfg = self._docker_plugin_config(step)
        self.assertTrue(cfg["privileged"])
        self.assertNotIn("security-opts", cfg)

    def test_testing_logonly_drops_privileged_and_sets_security_opts(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {"BAZELCI_DOCKER_SECURITY_MODE": "logonly"}, clear=True
        ):
            step = bazelci.create_docker_step("Test", image="gcr.io/bazel-public/ubuntu2404")
        cfg = self._docker_plugin_config(step)
        self.assertNotIn("privileged", cfg)
        self.assertEqual(
            cfg["security-opts"],
            [
                "seccomp=/etc/docker/seccomp/docker-default-log-only.json",
                "apparmor=unconfined",
                "systempaths=unconfined",
            ],
        )
        self.assertTrue(cfg["always-pull"])
        self.assertEqual(cfg["network"], "host")
        self.assertTrue(cfg["propagate-environment"])
        self.assertTrue(cfg["propagate-uid-gid"])

    def test_testing_logonly_apparmor_sets_complain_profile(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {"BAZELCI_DOCKER_SECURITY_MODE": "logonly-apparmor"}, clear=True
        ):
            step = bazelci.create_docker_step("Test", image="gcr.io/bazel-public/ubuntu2404")
        cfg = self._docker_plugin_config(step)
        self.assertNotIn("privileged", cfg)
        self.assertEqual(
            cfg["security-opts"],
            [
                "seccomp=/etc/docker/seccomp/docker-default-log-only.json",
                "apparmor=bazel-ci-sandbox-complain",
                "systempaths=unconfined",
            ],
        )

    def test_testing_enforce_sets_blocking_profiles(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {"BAZELCI_DOCKER_SECURITY_MODE": "enforce"}, clear=True
        ):
            step = bazelci.create_docker_step("Test", image="gcr.io/bazel-public/ubuntu2404")
        cfg = self._docker_plugin_config(step)
        self.assertNotIn("privileged", cfg)
        self.assertEqual(
            cfg["security-opts"],
            [
                "seccomp=/etc/docker/seccomp/bazel-linux-sandbox.json",
                "apparmor=bazel-ci-sandbox",
                "systempaths=unconfined",
            ],
        )
        self.assertTrue(cfg["always-pull"])
        self.assertEqual(cfg["network"], "host")
        self.assertTrue(cfg["propagate-environment"])
        self.assertTrue(cfg["propagate-uid-gid"])

    def test_testing_unknown_mode_raises(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {"BAZELCI_DOCKER_SECURITY_MODE": "bogus"}, clear=True
        ):
            with self.assertRaises(bazelci.BuildkiteException):
                bazelci.create_docker_step("Test", image="gcr.io/bazel-public/ubuntu2404")

    def test_presubmit_task_environment_cannot_set_security_mode(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {}, clear=True
        ):
            bazelci.apply_task_environment(
                {
                    "BAZELCI_DOCKER_SECURITY_MODE": "enforce",
                    "bazelci_docker_security_mode": "logonly",
                    "NORMAL_VAR": "ok",
                }
            )
            self.assertNotIn("BAZELCI_DOCKER_SECURITY_MODE", os.environ)
            self.assertNotIn("bazelci_docker_security_mode", os.environ)
            self.assertEqual(os.environ["NORMAL_VAR"], "ok")
            step = bazelci.create_docker_step("Test", image="gcr.io/bazel-public/ubuntu2404")
        cfg = self._docker_plugin_config(step)
        self.assertTrue(cfg["privileged"])
        self.assertNotIn("security-opts", cfg)

    def test_presubmit_config_cannot_enable_security_mode_in_project_pipeline(self):
        configs = {
            "tasks": {
                "ubuntu2404": {
                    "environment": {
                        "BAZELCI_DOCKER_SECURITY_MODE": "enforce",
                    },
                    "test_targets": ["//..."],
                }
            }
        }
        captured = []
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {}, clear=True
        ), mock.patch.object(
            bazelci, "print_pipeline_steps", side_effect=lambda steps, **_: captured.append(steps)
        ), mock.patch.object(
            bazelci, "create_initial_steps", return_value=[]
        ):
            bazelci.print_project_pipeline(
                configs=configs,
                project_name="TestProject",
                http_config=None,
                file_config=".bazelci/presubmit.yml",
                git_repository="https://github.com/bazelbuild/bazel.git",
            )
        self.assertEqual(len(captured), 1)
        docker_steps = [
            s for s in captured[0] if isinstance(s, dict) and "docker#v3.14.0" in s.get("plugins", {})
        ]
        self.assertTrue(docker_steps)
        for step in docker_steps:
            cfg = self._docker_plugin_config(step)
            self.assertTrue(cfg["privileged"])
            self.assertNotIn("security-opts", cfg)

    def test_probe_disabled_in_production(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", False), mock.patch.dict(
            os.environ, {"BAZELCI_DOCKER_SECURITY_PROBE": "1"}, clear=True
        ):
            self.assertFalse(bazelci.is_docker_security_probe_enabled())
            self.assertEqual(bazelci.create_docker_security_probe_steps(), [])

    def test_probe_disabled_in_testing_when_unset(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {}, clear=True
        ):
            self.assertFalse(bazelci.is_docker_security_probe_enabled())

    def test_probe_adds_root_enforce_steps_for_x86_and_arm64_in_testing(self):
        configs = {
            "tasks": {
                "ubuntu2404": {
                    "test_targets": ["//..."],
                }
            }
        }
        captured = []
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {"BAZELCI_DOCKER_SECURITY_PROBE": "1"}, clear=True
        ), mock.patch.object(
            bazelci, "print_pipeline_steps", side_effect=lambda steps, **_: captured.append(steps)
        ), mock.patch.object(
            bazelci, "create_initial_steps", return_value=[]
        ):
            bazelci.print_project_pipeline(
                configs=configs,
                project_name="TestProject",
                http_config=None,
                file_config="smoke_test/smoke_test.yml",
                git_repository="https://github.com/bazelbuild/continuous-integration.git",
            )
        self.assertEqual(len(captured), 1)
        probe_steps = [
            s
            for s in captured[0]
            if isinstance(s, dict) and "Docker Security Probe" in s.get("label", "")
        ]
        self.assertEqual(len(probe_steps), 2)
        queues = {s["agents"]["queue"] for s in probe_steps}
        self.assertEqual(queues, {"default", "arm64"})
        for step in probe_steps:
            self.assertEqual(step["checkout"], {"skip": True})
            self.assertEqual(step["env"], {"BAZELCI_DOCKER_SECURITY_MODE": "enforce"})
            self.assertTrue(all(isinstance(c, str) for c in step["command"]))
            self.assertIn("bazelci.py docker_security_probe", step["command"][-1])
            cfg = self._docker_plugin_config(step)
            self.assertNotIn("privileged", cfg)
            self.assertNotIn("propagate-uid-gid", cfg)
            self.assertEqual(cfg["user"], "0:0")
            self.assertEqual(
                cfg["security-opts"],
                [
                    "seccomp=/etc/docker/seccomp/bazel-linux-sandbox.json",
                    "apparmor=bazel-ci-sandbox",
                    "systempaths=unconfined",
                ],
            )

    def test_presubmit_cannot_enable_security_probe(self):
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {}, clear=True
        ):
            bazelci.apply_task_environment(
                {
                    "BAZELCI_DOCKER_SECURITY_PROBE": "1",
                    "bazelci_docker_security_probe": "true",
                }
            )
            self.assertNotIn("BAZELCI_DOCKER_SECURITY_PROBE", os.environ)
            self.assertNotIn("bazelci_docker_security_probe", os.environ)
            self.assertFalse(bazelci.is_docker_security_probe_enabled())

        configs = {
            "tasks": {
                "ubuntu2404": {
                    "environment": {
                        "BAZELCI_DOCKER_SECURITY_PROBE": "1",
                    },
                    "test_targets": ["//..."],
                }
            }
        }
        captured = []
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {}, clear=True
        ), mock.patch.object(
            bazelci, "print_pipeline_steps", side_effect=lambda steps, **_: captured.append(steps)
        ), mock.patch.object(
            bazelci, "create_initial_steps", return_value=[]
        ):
            bazelci.print_project_pipeline(
                configs=configs,
                project_name="TestProject",
                http_config=None,
                file_config=".bazelci/presubmit.yml",
                git_repository="https://github.com/bazelbuild/bazel.git",
            )
        probe_steps = [
            s
            for s in captured[0]
            if isinstance(s, dict) and "Docker Security Probe" in s.get("label", "")
        ]
        self.assertEqual(probe_steps, [])

    def test_run_docker_security_probe_fails_if_write_opens(self):
        import ctypes
        import errno
        import io

        fake_files = {
            "/proc/self/attr/current": "bazel-ci-sandbox (enforce)\n",
            "/proc/self/status": "CapEff:\t00000000a80425fb\nSeccomp:\t2\n",
            "/proc/sys/kernel/printk_ratelimit": "0\n",
            "/proc/sys/kernel/printk_ratelimit_burst": "10000\n",
            "/proc/sys/kernel/unprivileged_userns_clone": "1\n",
            "/proc/sys/user/max_user_namespaces": "127817\n",
            "/proc/sys/kernel/seccomp/actions_logged": "kill_process log\n",
        }

        def fake_open(path, mode="r", *args, **kwargs):
            if "w" in mode and path in (
                "/tmp/probe_ws/src/pkg/sys/foo.txt",
                "/tmp/probe_ws/src/pkg/proc/foo.txt",
            ):
                return io.StringIO()
            if path in fake_files:
                return io.StringIO(fake_files[path])
            raise FileNotFoundError(path)

        def fake_os_open(path, flags):
            if path == "/proc/sys/kernel/core_pattern":
                return 99  # Simulate a broken profile allowing core_pattern write.
            raise OSError(errno.EACCES, "Permission denied")

        def fake_run(cmd, **kwargs):
            joined = " ".join(cmd)
            if (
                "probe_bind_proc" in joined
                or "probe_rbind_proc_evil" in joined
                or "mount --rbind /proc/sys" in joined
                or "probe_sys_evil" in joined
                or "probe_sys_sub" in joined
            ):
                return subprocess.CompletedProcess(cmd, 1, "", "mount: Permission denied")
            if "ping_group_range" in joined and "unshare" in joined:
                return subprocess.CompletedProcess(cmd, 0, "0\t0\n", "")
            return subprocess.CompletedProcess(cmd, 0, "OK\n", "")

        fake_libc = mock.MagicMock()
        fake_libc.syscall.return_value = -1

        def fake_get_errno():
            # Match expected errno based on last syscall nr (435 = clone3 -> ENOSYS).
            last_nr = fake_libc.syscall.call_args[0][0].value
            return errno.ENOSYS if last_nr == 435 else errno.EPERM

        with mock.patch("builtins.open", side_effect=fake_open), mock.patch.object(
            bazelci.os, "makedirs"
        ), mock.patch.object(bazelci.os, "remove"), mock.patch.object(
            bazelci.os, "geteuid", return_value=0
        ), mock.patch.object(bazelci.os, "getegid", return_value=0), mock.patch.object(
            bazelci.os, "open", side_effect=fake_os_open
        ), mock.patch.object(
            bazelci.os, "close"
        ) as mock_close, mock.patch.object(
            bazelci.platform_module, "machine", return_value="x86_64"
        ), mock.patch.object(
            bazelci.subprocess, "run", side_effect=fake_run
        ) as mock_run, mock.patch.object(
            ctypes, "CDLL", return_value=fake_libc
        ), mock.patch.object(
            ctypes, "get_errno", side_effect=fake_get_errno
        ):
            with self.assertRaises(bazelci.BuildkiteException):
                bazelci.run_docker_security_probe()
            mock_close.assert_called_once_with(99)

            # When all os.open calls return EACCES, the probe passes cleanly and exercises
            # both /proc bind-deny checks and Bazel 7.x's src=/proc -> dst=/proc proc mount.
            mock_run.reset_mock()
            with mock.patch.object(
                bazelci.os, "open", side_effect=OSError(errno.EACCES, "Permission denied")
            ):
                bazelci.run_docker_security_probe()
            cmds = [call.args[0] for call in mock_run.call_args_list]
            self.assertTrue(any("probe_bind_proc" in " ".join(c) for c in cmds))
            self.assertTrue(any("probe_rbind_proc_evil" in " ".join(c) for c in cmds))
            self.assertTrue(any("/proc" in c and c.count("/proc") >= 2 for c in cmds))
            self.assertTrue(any("hermetic /proc rbind" in " ".join(c) for c in cmds))

            # When the fresh-proc bypass subprocess fails (e.g. core_pattern opened), probe fails.
            def fake_run_bypass_fail(cmd, **kwargs):
                if "sys/kernel/core_pattern" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, "FAIL OPENED (fresh proc bypass)", "")
                return fake_run(cmd, **kwargs)

            with mock.patch.object(
                bazelci.os, "open", side_effect=OSError(errno.EACCES, "Permission denied")
            ), mock.patch.object(
                bazelci.subprocess, "run", side_effect=fake_run_bypass_fail
            ):
                with self.assertRaises(bazelci.BuildkiteException):
                    bazelci.run_docker_security_probe()

    def test_enforce_apparmor_profile_rules_for_bazel7_and_hardening(self):
        import re

        profile_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "security", "bazel-ci-sandbox"
        )
        with open(profile_path, "r", encoding="utf-8") as f:
            content = f.read()

        # Bazel 7.x mounts proc with srcname="/proc" and flags=(rw, nosuid, nodev, noexec),
        # and hermetic linux-sandbox (--sandbox_add_mount_pair=/proc/) recursively bind-mounts
        # /proc/ onto <sandbox>/proc/. Unqualified /proc or rbind denies would override these.
        self.assertIn("mount fstype=proc options=(rw, nosuid, nodev, noexec),", content)
        self.assertNotIn("audit deny mount /proc -> /**,", content)
        self.assertNotIn("audit deny mount options=(rw, rbind) {/proc,/proc/} -> /**,", content)
        self.assertIn("audit deny mount options=(rw, bind) {/proc,/proc/} -> /**,", content)
        self.assertIn("audit deny mount /proc/?** -> /**,", content)
        self.assertIn("mount options=(rw, rbind) {/proc,/proc/} -> /**/proc/,", content)
        self.assertIn("mount options=(ro, rbind) {/proc,/proc/} -> /**/proc/,", content)

        def aare_to_regex(pattern):
            out = ["^"]
            i = 0
            n = len(pattern)
            while i < n:
                ch = pattern[i]
                if ch == "*" and i + 1 < n and pattern[i + 1] == "*":
                    out.append(".*")
                    i += 2
                elif ch == "*":
                    out.append("[^/]*")
                    i += 1
                elif ch == "?":
                    out.append("[^/]")
                    i += 1
                elif ch == "{":
                    depth = 1
                    j = i + 1
                    parts = []
                    cur = []
                    while j < n and depth > 0:
                        if pattern[j] == "{":
                            depth += 1
                            cur.append(pattern[j])
                        elif pattern[j] == "}":
                            depth -= 1
                            if depth > 0:
                                cur.append(pattern[j])
                        elif pattern[j] == "," and depth == 1:
                            parts.append("".join(cur))
                            cur = []
                        else:
                            cur.append(pattern[j])
                        j += 1
                    parts.append("".join(cur))
                    inner = "|".join(aare_to_regex(p)[1:-1] for p in parts)
                    out.append(f"(?:{inner})")
                    i = j
                elif ch == "[":
                    j = pattern.index("]", i + 1)
                    out.append(pattern[i : j + 1])
                    i = j + 1
                else:
                    out.append(re.escape(ch))
                    i += 1
            out.append("$")
            return "".join(out)

        bind_match = re.search(
            r"^\s*mount options=\(rw, bind\)\s+(\S+)\s+->\s+/\*\*,", content, re.MULTILINE
        )
        self.assertIsNotNone(bind_match)
        bind_src_re = re.compile(aare_to_regex(bind_match.group(1)))

        for blocked_src in ("/proc", "/proc/", "/proc/sys", "/sys", "/sys/", "/sys/kernel"):
            self.assertIsNone(bind_src_re.match(blocked_src), f"Should not allow bind of {blocked_src}")
        for allowed_src in (
            "/tmp/sandbox",
            "/var/lib/buildkite-agent/builds",
            "/workdir",
            "/p",
            "/p/foo",
            "/pr",
            "/pr/foo",
            "/pro",
            "/pro/foo",
            "/procfs",
            "/pkg/src",
            "/s",
            "/s/foo",
            "/sy",
            "/sy/foo",
            "/sysroot",
            "/sbin",
        ):
            self.assertIsNotNone(bind_src_re.match(allowed_src), f"Should allow bind of {allowed_src}")

        mirror_deny_res = [
            re.compile(aare_to_regex(m.group(1)))
            for m in re.finditer(r"^\s*audit deny (/\*\*/\S+)\s+[rwklx]+,", content, re.MULTILINE)
        ]
        self.assertTrue(mirror_deny_res)
        for denied_path in (
            "/tmp/probe_proc/sys/kernel/core_pattern",
            "/tmp/probe_proc7/sys/kernel/modprobe",
            "/tmp/probe_proc7/sys/vm/drop_caches",
            "/tmp/probe_proc7/sys/net/ipv4/ip_forward",
            "/tmp/probe_proc7/sysrq-trigger",
            "/tmp/probe_proc7/kcore",
            "/tmp/probe_sbx/proc/sys/kernel/core_pattern",
            "/tmp/probe_sbx/proc/sysrq-trigger",
            "/tmp/probe_sbx/proc/irq/0/smp_affinity",
            "/tmp/probe_sbx/proc/kmsg",
            "/tmp/probe_sbx/sys/power/state",
        ):
            self.assertTrue(
                any(r.match(denied_path) for r in mirror_deny_res),
                f"Expected mirror deny to block {denied_path}",
            )
        for allowed_path in (
            "/tmp/probe_proc7/sys/net/ipv4/ping_group_range",
            "/tmp/probe_proc7/sys/kernel/shmmax",
            "/tmp/probe_sbx/proc/sys/net/ipv4/ping_group_range",
            "/workdir/src/pkg/sys/foo.txt",
            "/workdir/src/pkg/proc/foo.txt",
            "/usr/include/sys/types.h",
        ):
            self.assertFalse(
                any(r.match(allowed_path) for r in mirror_deny_res),
                f"Unexpected mirror deny false positive on {allowed_path}",
            )

    def test_print_bazel_version_info_disables_lockfile_in_downstream(self):
        with mock.patch.dict(os.environ, {"BAZELCI_DOWNSTREAM_PIPELINE": "true"}, clear=False), \
            mock.patch.object(
                bazelci, "execute_command_and_get_output", return_value="Build label: 10.0.0-pre\n"
            ), mock.patch.object(bazelci, "execute_command") as mock_exec:
            version = bazelci.print_bazel_version_info("bazel", "ubuntu2404")

        self.assertEqual(version, "10.0.0-pre")
        info_cmd = mock_exec.call_args[0][0]
        self.assertEqual(info_cmd[-2:], ["info", "--lockfile_mode=off"])

    def test_print_bazel_version_info_keeps_default_lockfile_outside_downstream(self):
        env_patch = {k: v for k, v in os.environ.items() if k != "BAZELCI_DOWNSTREAM_PIPELINE"}
        with mock.patch.dict(os.environ, env_patch, clear=True), mock.patch.object(
            bazelci, "execute_command_and_get_output", return_value="Build label: 9.3.3\n"
        ), mock.patch.object(bazelci, "execute_command") as mock_exec:
            version = bazelci.print_bazel_version_info("bazel", "ubuntu2404")

        self.assertEqual(version, "9.3.3")
        info_cmd = mock_exec.call_args[0][0]
        self.assertEqual(info_cmd[-1], "info")
        self.assertNotIn("--lockfile_mode=off", info_cmd)

    def test_probe_steps_preserved_with_ci_skip_tasks(self):
        configs = {
            "tasks": {
                "smoke_test_config_01": {"platform": "ubuntu2404", "build_targets": ["//..."]},
                "smoke_test_config_10": {"platform": "macos", "build_targets": ["//..."]},
                "smoke_test_config_11": {"platform": "windows", "build_targets": ["//..."]},
            }
        }
        captured = []
        env = {
            "BUILDKITE_ORGANIZATION_SLUG": "bazel-testing",
            "BAZELCI_DOCKER_SECURITY_MODE": "enforce",
            "BAZELCI_DOCKER_SECURITY_PROBE": "1",
            "CI_SKIP_TASKS": "smoke_test_config_10,smoke_test_config_11",
        }
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, env, clear=False
        ), mock.patch.object(bazelci, "create_initial_steps", return_value=[]), mock.patch.object(
            bazelci, "is_downstream_pipeline", return_value=False
        ), mock.patch.object(
            bazelci, "print_pipeline_steps", side_effect=lambda steps, **kwargs: captured.append(steps)
        ):
            bazelci.print_project_pipeline(
                configs=configs,
                project_name="Smoke Test",
                http_config=None,
                file_config="smoke_test/smoke_test.yml",
                git_repository="https://github.com/bazelbuild/continuous-integration.git",
            )
        probe_steps = [
            s
            for s in captured[0]
            if isinstance(s, dict) and "Docker Security Probe" in s.get("label", "")
        ]
        self.assertEqual(len(probe_steps), 2)

    def test_no_remote_cache_accept_testing_only_and_protected(self):
        # Ignored in production even when env var is set.
        with mock.patch.object(bazelci, "THIS_IS_TESTING", False), mock.patch.dict(
            os.environ, {bazelci.NO_REMOTE_CACHE_ACCEPT_ENV_VAR: "1"}, clear=False
        ), mock.patch.object(bazelci, "common_build_flags", return_value=[]), mock.patch.object(
            bazelci, "local_run_only", return_value=False
        ), mock.patch.object(
            bazelci,
            "remote_caching_flags",
            side_effect=lambda platform, accept_cached=True: (
                ["--remote_cache=x"] if accept_cached else ["--remote_cache=x", "--noremote_accept_cached"]
            ),
        ):
            flags = bazelci.compute_flags("ubuntu2404", [], None, "bazel", enable_remote_cache=True)
        self.assertNotIn("--noremote_accept_cached", flags)

        # In bazel-testing with BAZELCI_NO_REMOTE_CACHE_ACCEPT=1, disables remote cache reads
        # and places --noremote_accept_cached after project flags without duplicates.
        with mock.patch.object(bazelci, "THIS_IS_TESTING", True), mock.patch.dict(
            os.environ, {bazelci.NO_REMOTE_CACHE_ACCEPT_ENV_VAR: "1"}, clear=False
        ), mock.patch.object(bazelci, "common_build_flags", return_value=[]), mock.patch.object(
            bazelci, "local_run_only", return_value=False
        ), mock.patch.object(
            bazelci,
            "remote_caching_flags",
            side_effect=lambda platform, accept_cached=True: (
                ["--remote_cache=x"] if accept_cached else ["--remote_cache=x", "--noremote_accept_cached"]
            ),
        ):
            flags = bazelci.compute_flags(
                "ubuntu2404",
                ["--remote_accept_cached=true"],
                None,
                "bazel",
                enable_remote_cache=True,
            )
            custom_remote_flags = bazelci.compute_flags(
                "ubuntu2404",
                ["--remote_cache=https://example.invalid/cache"],
                None,
                "bazel",
                enable_remote_cache=True,
            )
        self.assertEqual(flags.count("--noremote_accept_cached"), 1)
        self.assertEqual(flags[-1], "--noremote_accept_cached")
        self.assertEqual(custom_remote_flags[-1], "--noremote_accept_cached")

        # Cannot be set or overridden by a presubmit task's environment block.
        env_clean = {
            k: v for k, v in os.environ.items() if k != bazelci.NO_REMOTE_CACHE_ACCEPT_ENV_VAR
        }
        with mock.patch.dict(os.environ, env_clean, clear=True), mock.patch.object(
            bazelci, "eprint"
        ):
            bazelci.apply_task_environment(
                {
                    bazelci.NO_REMOTE_CACHE_ACCEPT_ENV_VAR: "1",
                    bazelci.NO_REMOTE_CACHE_ACCEPT_ENV_VAR.lower(): "true",
                }
            )
            self.assertNotIn(bazelci.NO_REMOTE_CACHE_ACCEPT_ENV_VAR, os.environ)
            self.assertNotIn(bazelci.NO_REMOTE_CACHE_ACCEPT_ENV_VAR.lower(), os.environ)


class DownstreamSkipTasksTest(unittest.TestCase):
    _BINARY_TASKS = {
        "rockylinux8": {},
        "rockylinux8_arm64": {},
        "ubuntu2204": {},
        "ubuntu2404": {},
        "macos": {},
        "macos_arm64": {},
        "windows": {},
        "windows_arm64": {},
    }

    _TEST_PROJECTS = {
        "RulesFoo": {
            "git_repository": "https://github.com/bazelbuild/rules_foo.git",
            "file_config": ".bazelci/presubmit.yml",
            "pipeline_slug": "rules-foo",
        }
    }

    def test_downstream_pipeline_skips_matching_binary_tasks(self):
        captured = []
        with mock.patch.dict(
            os.environ,
            {
                "CI_SKIP_TASKS": "macos, macos_arm64, windows, windows_arm64",
                "BUILDKITE_BRANCH": "master",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
            },
            clear=True,
        ), mock.patch.dict(bazelci.DOWNSTREAM_PROJECTS, self._TEST_PROJECTS, clear=True), mock.patch.object(
            bazelci, "print_disabled_projects_info_box_step", return_value=None
        ), mock.patch.object(
            bazelci, "print_pipeline_steps", side_effect=lambda steps, **_: captured.append(steps)
        ):
            bazelci.print_bazel_downstream_pipeline(
                task_configs=dict(self._BINARY_TASKS),
                http_config=None,
                file_config=".bazelci/build_bazel_binaries.yml",
                test_disabled_projects=False,
                notify=False,
            )

        self.assertEqual(len(captured), 1)
        steps = captured[0]
        build_labels = [
            s["label"] for s in steps if isinstance(s, dict) and s.get("label", "").startswith("Build Bazel")
        ]
        self.assertEqual(
            build_labels,
            [
                bazelci.create_label("rockylinux8", "Bazel", build_only=True),
                bazelci.create_label("rockylinux8_arm64", "Bazel", build_only=True),
                bazelci.create_label("ubuntu2204", "Bazel", build_only=True),
                bazelci.create_label("ubuntu2404", "Bazel", build_only=True),
            ],
        )
        # Wait barrier and downstream Setup step are preserved; last-green update is skipped.
        self.assertIn("wait", steps)
        labels = [s["label"] for s in steps if isinstance(s, dict) and "label" in s]
        self.assertIn("Setup RulesFoo", labels)
        self.assertIn(":pipeline: Print information about skipped tasks", labels)
        self.assertNotIn("Try Update Last Green Downstream Commit", labels)

    def test_downstream_pipeline_unchanged_when_skip_tasks_empty(self):
        captured = []
        with mock.patch.dict(
            os.environ,
            {
                "BUILDKITE_BRANCH": "master",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
            },
            clear=True,
        ), mock.patch.dict(bazelci.DOWNSTREAM_PROJECTS, self._TEST_PROJECTS, clear=True), mock.patch.object(
            bazelci, "print_disabled_projects_info_box_step", return_value=None
        ), mock.patch.object(
            bazelci, "print_pipeline_steps", side_effect=lambda steps, **_: captured.append(steps)
        ):
            bazelci.print_bazel_downstream_pipeline(
                task_configs=dict(self._BINARY_TASKS),
                http_config=None,
                file_config=".bazelci/build_bazel_binaries.yml",
                test_disabled_projects=False,
                notify=False,
            )

        steps = captured[0]
        build_labels = [
            s["label"] for s in steps if isinstance(s, dict) and s.get("label", "").startswith("Build Bazel")
        ]
        self.assertEqual(len(build_labels), len(self._BINARY_TASKS))
        labels = [s["label"] for s in steps if isinstance(s, dict) and "label" in s]
        self.assertNotIn(":pipeline: Print information about skipped tasks", labels)
        self.assertIn("Try Update Last Green Downstream Commit", labels)

    def test_downstream_pipeline_raises_if_all_binary_tasks_skipped(self):
        with mock.patch.dict(
            os.environ,
            {
                "CI_SKIP_TASKS": "rockylinux8,macos",
                "BUILDKITE_BRANCH": "master",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
            },
            clear=True,
        ), mock.patch.object(
            bazelci, "print_disabled_projects_info_box_step", return_value=None
        ):
            with self.assertRaises(bazelci.BuildkiteException):
                bazelci.print_bazel_downstream_pipeline(
                    task_configs={"rockylinux8": {}, "macos": {}},
                    http_config=None,
                    file_config=".bazelci/build_bazel_binaries.yml",
                    test_disabled_projects=False,
                    notify=False,
                )

    def test_downstream_project_pipeline_skips_by_platform_and_task_name(self):
        captured = []
        configs = {
            "tasks": {
                "ubuntu2404": {"build_targets": ["//..."]},
                "ubuntu_rbe": {"platform": "rbe_ubuntu2204", "build_targets": ["//..."]},
                "macos": {"build_targets": ["//..."]},
                "macos_bzlmod": {"platform": "macos", "name": "Bzlmod", "build_targets": ["//..."]},
                "win_custom": {"platform": "windows", "build_targets": ["//..."]},
            }
        }
        with mock.patch.dict(
            os.environ,
            {
                "BAZELCI_DOWNSTREAM_PIPELINE": "true",
                "CI_SKIP_TASKS": "macos,macos_arm64,windows,windows_arm64",
                "BUILDKITE_BRANCH": "master",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
            },
            clear=True,
        ), mock.patch.object(
            bazelci, "get_last_green_commit", return_value="deadbeef"
        ), mock.patch.object(
            bazelci, "print_pipeline_steps", side_effect=lambda steps, **_: captured.append(steps)
        ):
            steps = bazelci.print_project_pipeline(
                configs=configs,
                project_name="RulesFoo",
                http_config=None,
                file_config=".bazelci/presubmit.yml",
                git_repository="https://github.com/bazelbuild/rules_foo.git",
                use_but=True,
            )

        self.assertEqual(len(captured), 1)
        runner_labels = [
            s["label"]
            for s in steps
            if isinstance(s, dict) and s.get("label", "").startswith("RulesFoo")
        ]
        self.assertEqual(
            runner_labels,
            [
                bazelci.create_label("ubuntu2404", "RulesFoo"),
                bazelci.create_label("rbe_ubuntu2204", "RulesFoo"),
            ],
        )
        # Skipped tasks go into the shared downstream annotation with no unmatched warning spam.
        annotation_steps = [
            s for s in steps if isinstance(s, dict) and "skipped tasks" in s.get("label", "")
        ]
        self.assertEqual(len(annotation_steps), 1)
        joined_cmds = "\n".join(annotation_steps[0]["command"])
        self.assertIn("ctx-skipped_downstream_tasks", joined_cmds)
        self.assertNotIn("--style=warning", joined_cmds)

    def test_downstream_project_pipeline_allows_all_tasks_skipped(self):
        captured = []
        configs = {
            "tasks": {
                "ios_test": {"platform": "macos_arm64", "build_targets": ["//..."]},
                "win_test": {"platform": "windows", "build_targets": ["//..."]},
            }
        }
        with mock.patch.dict(
            os.environ,
            {
                "BAZELCI_DOWNSTREAM_PIPELINE": "true",
                "CI_SKIP_TASKS": "macos,macos_arm64,windows,windows_arm64",
                "BUILDKITE_BRANCH": "master",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
            },
            clear=True,
        ), mock.patch.object(
            bazelci, "get_last_green_commit"
        ) as mock_last_green, mock.patch.object(
            bazelci, "print_pipeline_steps", side_effect=lambda steps, **_: captured.append(steps)
        ):
            steps = bazelci.print_project_pipeline(
                configs=configs,
                project_name="RulesApple",
                http_config=None,
                file_config=".bazelci/presubmit.yml",
                git_repository="https://github.com/bazelbuild/rules_apple.git",
                use_but=True,
            )

        mock_last_green.assert_not_called()
        self.assertEqual(len(captured), 1)
        # No runner steps, only the skipped-tasks info annotation step.
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["label"], ":pipeline: Print information about skipped tasks")

    def test_downstream_project_pipeline_linux_only_emits_no_skip_step(self):
        captured = []
        configs = {"tasks": {"ubuntu2404": {"build_targets": ["//..."]}}}
        with mock.patch.dict(
            os.environ,
            {
                "BAZELCI_DOWNSTREAM_PIPELINE": "true",
                "CI_SKIP_TASKS": "macos,macos_arm64,windows,windows_arm64",
                "BUILDKITE_BRANCH": "master",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
            },
            clear=True,
        ), mock.patch.object(
            bazelci, "get_last_green_commit", return_value="deadbeef"
        ), mock.patch.object(
            bazelci, "print_pipeline_steps", side_effect=lambda steps, **_: captured.append(steps)
        ):
            steps = bazelci.print_project_pipeline(
                configs=configs,
                project_name="LinuxOnly",
                http_config=None,
                file_config=".bazelci/presubmit.yml",
                git_repository="https://github.com/bazelbuild/linux_only.git",
                use_but=True,
            )

        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["label"], bazelci.create_label("ubuntu2404", "LinuxOnly"))

    def test_non_downstream_project_pipeline_still_raises_if_all_skipped(self):
        configs = {"tasks": {"macos_test": {"platform": "macos", "build_targets": ["//..."]}}}
        with mock.patch.dict(
            os.environ,
            {
                "CI_SKIP_TASKS": "macos",
                "BUILDKITE_BRANCH": "master",
                "BUILDKITE_PIPELINE_DEFAULT_BRANCH": "master",
            },
            clear=True,
        ):
            with self.assertRaises(bazelci.BuildkiteException):
                bazelci.print_project_pipeline(
                    configs=configs,
                    project_name="SingleProject",
                    http_config=None,
                    file_config=".bazelci/presubmit.yml",
                    git_repository="https://github.com/bazelbuild/single.git",
                    use_but=False,
                )

    def test_filter_tasks_matches_multiple_tasks_on_same_platform_without_warning(self):
        pipeline_steps = []
        task_configs = {
            "ubuntu2404": {},
            "macos_a": {"platform": "macos"},
            "macos_b": {"platform": "macos"},
        }
        with mock.patch.dict(os.environ, {"CI_SKIP_TASKS": "macos"}, clear=True):
            remaining = bazelci.filter_tasks_that_should_be_skipped(task_configs, pipeline_steps)

        self.assertEqual(list(remaining.keys()), ["ubuntu2404"])
        # Original dict was not mutated.
        self.assertEqual(len(task_configs), 3)
        self.assertEqual(len(pipeline_steps), 1)
        cmds = "\n".join(pipeline_steps[0]["command"])
        self.assertIn("macos_a, macos_b", cmds)
        self.assertNotIn("--style=warning", cmds)


if __name__ == "__main__":
    unittest.main()
