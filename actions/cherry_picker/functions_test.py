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
"""Unit tests for functions.py and cherrypick_with_commits.py."""

import os
import pathlib
import runpy
import sys
import unittest
from unittest.mock import MagicMock, call, patch

os.environ.setdefault("GH_TOKEN", "x")
os.environ.pop("INPUT_IS_PROD", None)
# Keep git from reading the maintainer's global config or system config.
os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import functions

SCRIPT = str(pathlib.Path(__file__).resolve().parent / "cherrypick_with_commits.py")
ARGS = (["bad-user"], "7.4.0", ["x"], "t", "b", "release-7.4.0", "cp_1", "bazel-io")


class CreatePrTest(unittest.TestCase):
    def test_create_pr_deletes_branch_when_no_pr_exists(self):
        with patch.object(functions.subprocess, "run", return_value=MagicMock(returncode=1)) as run, \
                patch.object(functions, "get_cherry_picked_pr_number", side_effect=Exception("none")):
            with self.assertRaises(Exception) as ctx:
                functions.create_pr(*ARGS)
            self.assertIn("was deleted", str(ctx.exception))
            self.assertIn(call(['git', 'push', 'origin', '--delete', 'cp_1']), run.call_args_list)

    def test_create_pr_keeps_branch_when_pr_exists(self):
        with patch.object(functions.subprocess, "run", return_value=MagicMock(returncode=1)) as run, \
                patch.object(functions, "get_cherry_picked_pr_number", return_value=7):
            with self.assertRaises(Exception) as ctx:
                functions.create_pr(*ARGS)
            self.assertIn("#7", str(ctx.exception))
            self.assertNotIn(call(['git', 'push', 'origin', '--delete', 'cp_1']), run.call_args_list)


class CherryPickScriptTest(unittest.TestCase):
    def test_commits_script_comments_when_create_pr_fails(self):
        env = {
            "INPUT_MILESTONE_TITLE": "7.4.0 release blockers",
            "INPUT_MILESTONED_ISSUE_NUMBER": "12",
            "INPUT_ISSUE_TITLE": "t",
            "INPUT_ISSUE_BODY": "### Commit IDs\n\n\nabcdef1\n\n### Category\n\n\nteam-Core\n\n### Reviewers\n\n\nnot-a-real-user",
        }
        with patch.dict(os.environ, env), \
                patch.object(functions, "cherry_pick"), \
                patch.object(functions, "get_pr_title_body", return_value={"title": "t", "body": "b"}), \
                patch.object(functions, "push_to_branch"), \
                patch.object(functions, "create_pr", side_effect=Exception("PR failed to be created.")), \
                patch.object(functions, "issue_comment") as comment:
            with self.assertRaises(SystemExit) as ctx:
                runpy.run_path(SCRIPT, run_name="__main__")
            self.assertEqual(ctx.exception.code, 0)
            comment.assert_called_once()
            self.assertEqual(comment.call_args.args[0], "12")
            self.assertIn("PR failed to be created.", comment.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
