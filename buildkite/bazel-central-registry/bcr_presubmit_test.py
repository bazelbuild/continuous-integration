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
import sys

os.environ["BUILDKITE_ORGANIZATION_SLUG"] = "bazel"
os.environ["BUILDKITE_PIPELINE_SLUG"] = "test"

# bazelci.py lives in the parent directory.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import bcr_presubmit as code_under_test
import unittest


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


if __name__ == "__main__":
    unittest.main()
