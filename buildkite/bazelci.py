#!/usr/bin/env python3
#
# Copyright 2018 The Bazel Authors. All rights reserved.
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

import sys

if __name__ == "__main__" and not getattr(sys.flags, "safe_path", False):
    # Exclude the untrusted repository checkout (script directory / CWD) from
    # sys.path before importing stdlib or third-party modules (e.g. argparse,
    # requests, yaml) so a PR cannot shadow imports during pipeline upload.
    sys.path = [p for p in sys.path[1:] if p not in ("", ".")]

import argparse
import base64
import codecs
import collections
import concurrent.futures
import copy
import datetime
from glob import glob
import hashlib
import heapq
import itertools
import json
import multiprocessing
import os
import os.path
import platform as platform_module
import random
import re
import requests
import shlex
import shutil
import stat
import statistics
import subprocess
import tempfile
import threading
import time
from typing import List
import urllib.error
import urllib.request
import yaml

# Initialize the random number generator.
random.seed()

BUILDKITE_ORG = os.environ.get("BUILDKITE_ORGANIZATION_SLUG", "bazel")
THIS_IS_PRODUCTION = BUILDKITE_ORG == "bazel"
THIS_IS_TESTING = BUILDKITE_ORG == "bazel-testing"
THIS_IS_TRUSTED = BUILDKITE_ORG == "bazel-trusted"
THIS_IS_SPARTA = True

CLOUD_PROJECTS_PER_ORG = {"bazel": "bazel-untrusted", "bazel-trusted": "bazel-public", "bazel-testing": "bazel-untrusted"}
CLOUD_PROJECT = CLOUD_PROJECTS_PER_ORG[BUILDKITE_ORG]

def get_ci_script_ref():
    if not THIS_IS_TESTING:
        return "master"

    if os.environ.get("BAZELCI_GITHUB_REF"):
        return os.environ["BAZELCI_GITHUB_REF"]

    # If the pipeline itself is for the official bazelbuild/continuous-integration repo, use the build's commit or branch
    if os.environ.get("BUILDKITE_REPO") in (
        "https://github.com/bazelbuild/continuous-integration",
        "https://github.com/bazelbuild/continuous-integration.git",
        "git@github.com:bazelbuild/continuous-integration.git",
    ):
        commit = os.environ.get("BUILDKITE_COMMIT")
        if commit and commit != "HEAD":
            return commit
        branch = os.environ.get("BUILDKITE_BRANCH")
        if branch:
            return branch

    return "testing"


GITHUB_REF = get_ci_script_ref()

SCRIPT_URL = "https://raw.githubusercontent.com/bazelbuild/continuous-integration/{}/buildkite/bazelci.py".format(
    GITHUB_REF
)

METRICS_SCRIPT_URL = "https://raw.githubusercontent.com/bazelbuild/continuous-integration/{}/buildkite/collect_metrics.py".format(
    GITHUB_REF
)

AGGREGATE_INCOMPATIBLE_TEST_RESULT_URL = "https://raw.githubusercontent.com/bazelbuild/continuous-integration/{}/buildkite/aggregate_incompatible_flags_test_result.py?{}".format(
    GITHUB_REF, int(time.time())
)

EMERGENCY_FILE_URL = "https://raw.githubusercontent.com/bazelbuild/continuous-integration/{}/buildkite/emergency.yml?{}".format(
    GITHUB_REF, int(time.time())
)

CURL_FLAGS = [
    "-q",
    "--noproxy",
    "'*'",
    "-fsSL",
    "--retry",
    "5",
    "--retry-delay",
    "2",
    "--retry-max-time",
    "60",
    "--retry-connrefused",
    "--connect-timeout",
    "10",
]
CURL_FLAGS_STR = " ".join(CURL_FLAGS)


def curl_download_command(url, output_file):
    return f"curl {CURL_FLAGS_STR} {url} -o {output_file}"


KZIPS_BUCKET_MAPPING = {
    "bazel-testing": "gs://bazel-kzips-testing/",
    "bazel": "gs://bazel-kzips/",
}

# We don't collect logs in the trusted org
LOG_BUCKET = {
    "bazel-testing": "https://storage.googleapis.com/bazel-testing-buildkite-artifacts",
    "bazel-trusted": "",
    "bazel": "https://storage.googleapis.com/bazel-untrusted-buildkite-artifacts",
}[BUILDKITE_ORG]

RETRY_LOGS_BUCKET = {
    "bazel-testing": "gs://bazel-testing-retry-logs/",
    "bazel-trusted": "gs://bazel-trusted-retry-logs/",
    "bazel": "gs://bazel-untrusted-retry-logs/",
}[BUILDKITE_ORG]

# Projects can opt out of receiving GitHub issues from --notify by adding `"do_not_notify": True` to their respective downstream entry.
DOWNSTREAM_PROJECTS_PRODUCTION = {
    "Android Studio Plugin Google": {
        "git_repository": "https://github.com/bazelbuild/intellij.git",
        "file_config": ".bazelci/android-studio.yml",
        "pipeline_slug": "android-studio-plugin-google",
        "disabled_reason": "https://github.com/bazelbuild/intellij/issues/7232#issuecomment-2617127267",
    },
    "Android Testing": {
        "git_repository": "https://github.com/googlesamples/android-testing.git",
        "file_config": "bazelci/buildkite-pipeline.yml",
        "pipeline_slug": "android-testing",
        "disabled_reason": "https://github.com/android/testing-samples/issues/417",
    },
    "Bazel": {
        "git_repository": "https://github.com/bazelbuild/bazel.git",
        "file_config": ".bazelci/postsubmit.yml",
        # "http_config": "https://raw.githubusercontent.com/bazelbuild/continuous-integration/master/pipelines/bazel-postsubmit.yml",
        "pipeline_slug": "bazel-bazel",
    },
    "Bazel Bench": {
        "git_repository": "https://github.com/bazelbuild/bazel-bench.git",
        "file_config": ".bazelci/postsubmit.yml",
        "pipeline_slug": "bazel-bench",
    },
    "Bazel Remote Cache": {
        "git_repository": "https://github.com/buchgr/bazel-remote.git",
        "pipeline_slug": "bazel-remote-cache",
    },
    "Bazel skylib": {
        "git_repository": "https://github.com/bazelbuild/bazel-skylib.git",
        "pipeline_slug": "bazel-skylib",
        "owned_by_bazel": True,
    },
    "Bazel toolchains": {
        "git_repository": "https://github.com/bazelbuild/bazel-toolchains.git",
        "pipeline_slug": "bazel-toolchains",
    },
    "Bazelisk": {
        "git_repository": "https://github.com/bazelbuild/bazelisk.git",
        "file_config": ".bazelci/config.yml",
        "pipeline_slug": "bazelisk",
    },
    "Buildfarm": {
        "git_repository": "https://github.com/buildfarm/buildfarm.git",
        "pipeline_slug": "buildfarm-farmer",
        "disabled_reason": "Disabled due to persistent downstream test failures.",
    },
    "Buildtools": {
        "git_repository": "https://github.com/bazelbuild/buildtools.git",
        "pipeline_slug": "buildtools",
    },
    "CLion Plugin": {
        "git_repository": "https://github.com/bazelbuild/intellij.git",
        "file_config": ".bazelci/clion.yml",
        "pipeline_slug": "clion-plugin",
        "disabled_reason": "https://github.com/bazelbuild/intellij/issues/7670",
    },
    "CLion Plugin Google": {
        "git_repository": "https://github.com/bazelbuild/intellij.git",
        "file_config": ".bazelci/clion.yml",
        "pipeline_slug": "clion-plugin-google",
        "disabled_reason": "https://github.com/bazelbuild/intellij/issues/7232#issuecomment-2617127267",
    },
    "Cloud Robotics Core": {
        "git_repository": "https://github.com/googlecloudrobotics/core.git",
        "http_config": "https://raw.githubusercontent.com/bazelbuild/continuous-integration/master/pipelines/cloud-robotics.yml",
        "pipeline_slug": "cloud-robotics-core",
        "disabled_reason": "Disabled due to incompatibility with Bazel@HEAD.",
    },
    "Flogger": {
        "git_repository": "https://github.com/google/flogger.git",
        "http_config": "https://raw.githubusercontent.com/bazelbuild/continuous-integration/master/pipelines/flogger.yml",
        "pipeline_slug": "flogger",
    },
    "IntelliJ Plugin Google": {
        "git_repository": "https://github.com/bazelbuild/intellij.git",
        "file_config": ".bazelci/intellij.yml",
        "pipeline_slug": "intellij-plugin-google",
        "disabled_reason": "https://github.com/bazelbuild/intellij/issues/7232#issuecomment-2617127267",
    },
    "IntelliJ UE Plugin Google": {
        "git_repository": "https://github.com/bazelbuild/intellij.git",
        "file_config": ".bazelci/intellij-ue.yml",
        "pipeline_slug": "intellij-ue-plugin-google",
        "disabled_reason": "https://github.com/bazelbuild/intellij/issues/7232#issuecomment-2617127267",
    },
    "IntelliJ Plugin Aspect": {
        "git_repository": "https://github.com/bazelbuild/intellij.git",
        "file_config": ".bazelci/aspect.yml",
        "pipeline_slug": "intellij-plugin-aspect",
        "disabled_reason": "https://github.com/bazelbuild/intellij/issues/7671",
    },
    "IntelliJ Plugin Aspect Google": {
        "git_repository": "https://github.com/bazelbuild/intellij.git",
        "file_config": ".bazelci/aspect.yml",
        "pipeline_slug": "intellij-plugin-aspect-google",
        "disabled_reason": "https://github.com/bazelbuild/intellij/issues/7232#issuecomment-2617127267",
    },
    "Protobuf": {
        "git_repository": "https://github.com/protocolbuffers/protobuf.git",
        "file_config": ".bazelci/presubmit.yml",
        "pipeline_slug": "protobuf",
    },
    "Protobuf 33.x": {
        "git_repository": "https://github.com/protocolbuffers/protobuf.git",
        "git_branch": "33.x",
        "file_config": ".bazelci/presubmit.yml",
        "pipeline_slug": "protobuf",
    },
    "Protobuf 35.x": {
        "git_repository": "https://github.com/protocolbuffers/protobuf.git",
        "git_branch": "35.x",
        "file_config": ".bazelci/presubmit.yml",
        "pipeline_slug": "protobuf",
    },
    "Stardoc": {
        "git_repository": "https://github.com/bazelbuild/stardoc.git",
        "pipeline_slug": "stardoc",
        "owned_by_bazel": True,
    },
    "TensorFlow": {
        "git_repository": "https://github.com/tensorflow/tensorflow.git",
        "http_config": "https://raw.githubusercontent.com/bazelbuild/continuous-integration/master/pipelines/tensorflow.yml",
        "pipeline_slug": "tensorflow",
        "disabled_reason": "https://github.com/tensorflow/tensorflow/issues/60508",
    },
    "gRPC": {
        "git_repository": "https://github.com/grpc/grpc.git",
        "http_config": "https://raw.githubusercontent.com/bazelbuild/continuous-integration/master/pipelines/grpc.yml",
        "pipeline_slug": "grpc-grpc",
    },
    "rules_android": {
        "git_repository": "https://github.com/bazelbuild/rules_android.git",
        "pipeline_slug": "rules-android",
        "owned_by_bazel": True,
    },
    "rules_android_ndk": {
        "git_repository": "https://github.com/bazelbuild/rules_android_ndk.git",
        "pipeline_slug": "rules-android-ndk",
        "owned_by_bazel": True,
    },
    "rules_cc": {
        "git_repository": "https://github.com/bazelbuild/rules_cc.git",
        "pipeline_slug": "rules-cc",
        "owned_by_bazel": True,
    },
    "rules_java": {
        "git_repository": "https://github.com/bazelbuild/rules_java.git",
        "pipeline_slug": "rules-java-java",
        "owned_by_bazel": True,
    },
    "rules_platform": {
        "git_repository": "https://github.com/bazelbuild/rules_platform.git",
        "pipeline_slug": "rules-platform",
        "owned_by_bazel": True,
    },
    "rules_python": {
        "git_repository": "https://github.com/bazel-contrib/rules_python.git",
        "pipeline_slug": "rules-python-python",
    },
    "rules_shell": {
        "git_repository": "https://github.com/bazel-contrib/rules_shell.git",
        "pipeline_slug": "rules-shell",
    },
    "rules_testing": {
        "git_repository": "https://github.com/bazelbuild/rules_testing.git",
        "pipeline_slug": "rules-testing",
        "owned_by_bazel": True,
    },
    "tools_android": {
        "git_repository": "https://github.com/bazelbuild/tools_android.git",
        "pipeline_slug": "tools-android",
        "owned_by_bazel": True,
    },
}

DOWNSTREAM_PROJECTS_TESTING = {
    "Bazel": DOWNSTREAM_PROJECTS_PRODUCTION["Bazel"],
    "Bazelisk": DOWNSTREAM_PROJECTS_PRODUCTION["Bazelisk"],
    "rules_android": DOWNSTREAM_PROJECTS_PRODUCTION["rules_android"],
    "rules_cc": DOWNSTREAM_PROJECTS_PRODUCTION["rules_cc"],
    "rules_testing": DOWNSTREAM_PROJECTS_PRODUCTION["rules_testing"],
}

DOWNSTREAM_PROJECTS = {
    "bazel-testing": DOWNSTREAM_PROJECTS_TESTING,
    "bazel-trusted": {},
    "bazel": DOWNSTREAM_PROJECTS_PRODUCTION,
}[BUILDKITE_ORG]


# Platforms we no longer support, but still exist in the artifact registry.
# NOTE: These names are the ones use din the PLATFORMS dict, not the
# IMAGE_HASHES dict.
EOL_PLATFORMS = frozenset(
    [
        "debian10",
        "debian11",
        "fedora39",
        "fedora40",
        "ubuntu1604",
        "ubuntu1804",
        "ubuntu2004",
        "ubuntu2004_arm64",
        "ubuntu2004_java11",
        "kythe_ubuntu2004",
    ]
)

IMAGE_HASHES = {
    "rockylinux8": {
        "amd64": "sha256:2432a0fa4871e7996d00473e5d2ae58edaf3ed06b6427e633b3fb248515a3ece",
        "arm64": "sha256:1da18b8ffdbc94ca2aa4ac9c6cc7679438846fd68ed6aacfe9e6ea60804d65b0",
    },
    "rockylinux8-releaser": {
        "amd64": "sha256:e772bfbe50a74d02a44d0299d50b336dec92db7ee81976482476af900c1aa8f1",
        "arm64": "sha256:56043ad5b6f14f064a8592f06ea0b4421166e3a97d62e91514c85cff2b27af8a",
    },
    "rockylinux8-java8": {
        "amd64": "sha256:5996e6ad9863ed1cf4773276aa3af2218b6b35380f068baf000b429d4a592bb4",
        "arm64": "sha256:354599df8525dfd2b6968c131c00c6c77b6c8f7cd3faf488207ea6de32a122c9",
    },
    "rockylinux8-java11": {
        "amd64": "sha256:6bef0e6b34f3b74727dc8eb1d86203e00cf325436fd84a86100dbf29d819e713",
        "arm64": "sha256:ad3ebceb04698dce23bdb705ebd08026dd03bc5a315bcd3e4fe779426df71791",
    },
    "rockylinux8-java11-devtoolset10": {
        "amd64": "sha256:ff0cc07b05576663700b6cc3f81bfdbfbb966a95973d74458bc84e4dcd36a05e",
        "arm64": "sha256:45967dd2331a043cd7b1a813a69b88c80b2c17768bc98dc81b841be6305191ba",
    },
    "debian10-java11": {
        "amd64": "sha256:0dc39ba765974299b4aa27ee1fbc1adea110d39814ba071f144a1e9134201e78",
    },
    "debian11-java17": {
        "amd64": "sha256:42da27bb2aa6101b3e03728c0f18e20772e70f708e84d708e4f3a28ea40560d8",
    },
    "debian12": {
        "amd64": "sha256:6ebf38b8cf3bb6d46b6eb776b6178e0f1144339df76db4fe114b54449b220c5b",
        "arm64": "sha256:0d67f3e55aa67a2f3ef4f46bf41aab69b539f83a1277f5053884c5e9f7176797",
    },
    "debian13": {
        "amd64": "sha256:16ba3ed7ab9788d2afe4fdc090029de3e73da0a41ebd4e2c0877f05866cd7597",
        "arm64": "sha256:31bb129e9efd9f0891f0a34607f348b3f1095099b1c0c59c9572b1340f7fe405",
    },
    "ubuntu1604-java8": {
        "amd64": "sha256:9e5e7c5383c4a8e919d02fd81d7197bd76e912b465511dab7b45336ca3b193d0",
    },
    "ubuntu1804-java11": {
        "amd64": "sha256:25cbb00de12a00485b215440d4ef58469ba305afa54283e40f5b7a8b8ca13c0f",
    },
    "ubuntu2004-java11": {
        "amd64": "sha256:da0038022a8173e05549fcd003d0af97f7e89a1ee29c6f2e19db10ae7d8dc328",
        "arm64": "sha256:51962774622467357982690143105843a387e6c99d465778c212eecdd047f039",
    },
    "ubuntu2004": {
        "amd64": "sha256:ffa90e8bad9b3952a40a0f0a9a42e3438faf0002aaa3f20cba6dd2a258ec1a56",
        "arm64": "sha256:91b7cac1ac7ccc22a7c814a37bb7e6c4c1cb8ccf6080d6a9136afd19f31d9a85",
    },
    "ubuntu2204": {
        "amd64": "sha256:fb2ce7e6b5f2f91189ba0a8ad4ab6ef0dae06fdbfb5c68c12a1f9158b52990d9",
        "arm64": "sha256:9c5aef5d5e121d69de41150bc8bc2ab9c8e7e8518d4ffbdce9eb8389f72e33a3",
    },
    "ubuntu2404": {
        "amd64": "sha256:6f583984bc775015a0a5ec00e62f83d69a8cce5914003e3e23d7441b1db7fe3a",
        "arm64": "sha256:7dbceaecf8328036e544d327aa525e6f32963e6b2355c7d7a969ab871f86fda4",
    },
    "ubuntu2604": {
        "amd64": "sha256:bb8130d4ce985cec3867ce1d920ad6acb8725006475d4484bf735e55f5aa8a87",
        "arm64": "sha256:c867466560199e69ee6933c809a1e774bd7523af04fd7b3f9c1ca401c5e51f15",
    },
    "ubuntu2004-kythe": {
        "amd64": "sha256:3862183a7674064e7e36ab851166e5a20eaccb47c8dd7205354fc8de6a6be0e9",
    },
    "ubuntu2204-kythe": {
        "amd64": "sha256:7c79eac6dad941076db5e2ecd5c6d9b4cc908c5cb1f1ae969c72ba6129ab07a1",
        "arm64": "sha256:5d2fcf3d384d712880c5ba016d1e171bcc149ffa784745ac826aa87111b08da8",
    },
    "ubuntu2404-kythe": {
        "amd64": "sha256:e0319bb50f04c917af70f78c06999f43813262a28ca0f8362ca97ae87f66b2c6",
        "arm64": "sha256:564784263673c239d0e98d6bf8c31a0cb9fa604d6e0273ddfe807bddad7de42e",
    },
    "ubuntu2604-kythe": {
        "amd64": "sha256:bb2d4502571ef02f0a4e3ac4c9eed851201fed48be925c1a2573dc76070fcf94",
    },
    "ubuntu2204-java17": {
        "amd64": "sha256:7740dbe6b5857c7793918bafb2a0d678cef60314b99f21581994396e215bfc9b",
        "arm64": "sha256:5d2af24b9959afe7d97d2f057cc2f03352fe078fe5415d32f017e47881eab4fe",
    },
    "fedora39-java17": {
        "amd64": "sha256:3043380a460ea0a29885ce479cc47035f86d5544fa34eecf67b60bc9162c745c",
    },
    "fedora40-java21": {
        "amd64": "sha256:c4585a5e9d8449ab479fd71540ef066cc6a9ab4a8aa0355b11959d66169405f4",
    },
    "fedora43-java25": {
        "amd64": "sha256:cedbeabe1d973d435d8e7778a03ac449eda55306639967bfa1ca0bf0d67d7946",
    },
    "fedora45-java25": {
        "amd64": "sha256:cba953ab5ff16ca639566d620a0c1886317e8353f19d6dab85e7496c108818cb",
    },
    "docgen": {
        "amd64": "sha256:6549fff42e4400f4eda2905b9c37b4ee808e9cb8ae39948de94805cf89be6228",
    },
}


def get_docker_image(image_name, is_arm64=False):
    digests = IMAGE_HASHES.get(image_name)
    if not digests:
        raise ValueError(f"No digest found for docker image: {image_name}")
    arch = "arm64" if is_arm64 else "amd64"
    digest = digests.get(arch)
    if not digest:
        raise ValueError(f"No {arch} digest found for docker image: {image_name}")
    return f"gcr.io/bazel-public/{image_name}@{digest}"


# A map containing all supported platform names as keys, with the values being
# the platform name in a human readable format, and a the buildkite-agent's
# working directory.
PLATFORMS = {
    "metrics_test_platform": {
        "name": "Metrics Test Platform",
        "emoji-name": "metrics test platform",
        "publish_binary": [],
        "docker-image": get_docker_image("rockylinux8"),
        "python": "python3.8",
        "queue": "metrics-test",
    },
    "rockylinux8": {
        "name": "Rocky Linux 8",
        "emoji-name": ":rocky: Rocky Linux 8",
        "publish_binary": ["linux"],
        "docker-image": get_docker_image("rockylinux8"),
        "python": "python3.8",
    },
    "rockylinux8_arm64": {
        "name": "Rocky Linux 8 ARM64",
        "emoji-name": ":rocky: Rocky Linux 8 ARM64",
        "publish_binary": ["linux_arm64"],
        "docker-image": get_docker_image("rockylinux8", is_arm64=True),
        "python": "python3.8",
        "queue": "arm64",
    },
    "rockylinux8_java11": {
        "name": "Rocky Linux 8 (OpenJDK 11, gcc 8.5.0)",
        "emoji-name": ":rocky: Rocky Linux 8 (OpenJDK 11, gcc 8.5.0)",
        "publish_binary": [],
        "docker-image": get_docker_image("rockylinux8-java11"),
        "python": "python3.8",
    },
    "rockylinux8_java11_devtoolset10": {
        "name": "Rocky Linux 8 (OpenJDK 11, gcc 10.2.1)",
        "emoji-name": ":rocky: Rocky Linux 8 (OpenJDK 11, gcc 10.2.1)",
        "publish_binary": [],
        "docker-image": get_docker_image("rockylinux8-java11-devtoolset10"),
        "python": "python3.8",
    },
    "debian10": {
        "name": "Debian 10 Buster (OpenJDK 11, gcc 8.3.0)",
        "emoji-name": ":debian: Debian 10 Buster (OpenJDK 11, gcc 8.3.0)",
        "publish_binary": [],
        "docker-image": get_docker_image("debian10-java11"),
        "python": "python3.7",
    },
    "debian11": {
        "name": "Debian 11 Bullseye (OpenJDK 17, gcc 10.2.1)",
        "emoji-name": ":debian: Debian 11 Bullseye (OpenJDK 17, gcc 10.2.1)",
        "publish_binary": [],
        "docker-image": get_docker_image("debian11-java17"),
        "python": "python3.9",
    },
    "debian12": {
        "name": "Debian 12",
        "emoji-name": ":debian: Debian 12",
        "publish_binary": [],
        "docker-image": get_docker_image("debian12"),
        "python": "python3",
    },
    "debian12_arm64": {
        "name": "Debian 12 ARM64",
        "emoji-name": ":debian: Debian 12 ARM64",
        "publish_binary": [],
        "docker-image": get_docker_image("debian12", is_arm64=True),
        "python": "python3",
        "queue": "arm64",
    },
    "debian13": {
        "name": "Debian 13",
        "emoji-name": ":debian: Debian 13",
        "publish_binary": [],
        "docker-image": get_docker_image("debian13"),
        "python": "python3",
    },
    "debian13_arm64": {
        "name": "Debian 13 ARM64",
        "emoji-name": ":debian: Debian 13 ARM64",
        "publish_binary": [],
        "docker-image": get_docker_image("debian13", is_arm64=True),
        "python": "python3",
        "queue": "arm64",
    },
    "ubuntu1604": {
        "name": "Ubuntu 16.04 LTS (OpenJDK 8, gcc 5.4.0)",
        "emoji-name": ":ubuntu: Ubuntu 16.04 LTS (OpenJDK 8, gcc 5.4.0)",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu1604-java8"),
        "python": "python3",
    },
    "ubuntu1804": {
        "name": "Ubuntu 18.04 LTS (OpenJDK 11, gcc 7.5.0)",
        "emoji-name": ":ubuntu: Ubuntu 18.04 LTS (OpenJDK 11, gcc 7.5.0)",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu1804-java11"),
        "python": "python3",
    },
    "ubuntu2004_java11": {
        "name": "Ubuntu 20.04 LTS (OpenJDK 11, gcc 9.4.0)",
        "emoji-name": ":ubuntu: Ubuntu 20.04 LTS (OpenJDK 11, gcc 9.4.0)",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2004-java11"),
        "python": "python3.8",
    },
    "ubuntu2004": {
        "name": "Ubuntu 20.04 LTS",
        "emoji-name": ":ubuntu: Ubuntu 20.04 LTS",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2004"),
        "python": "python3.8",
    },
    "ubuntu2004_arm64": {
        "name": "Ubuntu 20.04 LTS ARM64",
        "emoji-name": ":ubuntu: Ubuntu 20.04 LTS ARM64",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2004", is_arm64=True),
        "python": "python3.8",
        "queue": "arm64",
    },
    "ubuntu2204_arm64": {
        "name": "Ubuntu 22.04 LTS ARM64",
        "emoji-name": ":ubuntu: Ubuntu 22.04 LTS ARM64",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2204", is_arm64=True),
        "python": "python3",
        "queue": "arm64",
    },
    "ubuntu2404_arm64": {
        "name": "Ubuntu 24.04 LTS ARM64",
        "emoji-name": ":ubuntu: Ubuntu 24.04 LTS ARM64",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2404", is_arm64=True),
        "python": "python3",
        "queue": "arm64",
    },
    "ubuntu2604_arm64": {
        "name": "Ubuntu 26.04 LTS ARM64",
        "emoji-name": ":ubuntu: Ubuntu 26.04 LTS ARM64",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2604", is_arm64=True),
        "python": "python3",
        "queue": "arm64",
    },
    "kythe_ubuntu2004": {
        "name": "Kythe (Ubuntu 20.04 LTS)",
        "emoji-name": "Kythe (:ubuntu: Ubuntu 20.04 LTS)",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2004-kythe"),
        "python": "python3.8",
    },
    "kythe_ubuntu2204": {
        "name": "Kythe (Ubuntu 22.04 LTS)",
        "emoji-name": "Kythe (:ubuntu: Ubuntu 22.04 LTS)",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2204-kythe"),
        "python": "python3",
    },
    "kythe_ubuntu2404": {
        "name": "Kythe (Ubuntu 24.04 LTS)",
        "emoji-name": "Kythe (:ubuntu: Ubuntu 24.04 LTS)",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2404-kythe"),
        "python": "python3",
    },
    "kythe_ubuntu2604": {
        "name": "Kythe (Ubuntu 26.04 LTS)",
        "emoji-name": "Kythe (:ubuntu: Ubuntu 26.04 LTS)",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2604-kythe"),
        "python": "python3",
    },
    "ubuntu2204_java17": {
        "name": "Ubuntu 22.04 (OpenJDK 17, gcc 11.2.0)",
        "emoji-name": ":ubuntu: Ubuntu 22.04 (OpenJDK 17, gcc 11.2.0)",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2204-java17"),
        "python": "python3",
    },
    "ubuntu2204": {
        "name": "Ubuntu 22.04",
        "emoji-name": ":ubuntu: Ubuntu 22.04 LTS",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2204"),
        "python": "python3",
    },
    "ubuntu2404": {
        "name": "Ubuntu 24.04",
        "emoji-name": ":ubuntu: Ubuntu 24.04 LTS",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2404"),
        "python": "python3",
    },
    "ubuntu2604": {
        "name": "Ubuntu 26.04",
        "emoji-name": ":ubuntu: Ubuntu 26.04 LTS",
        "publish_binary": [],
        "docker-image": get_docker_image("ubuntu2604"),
        "python": "python3",
    },
    "fedora39": {
        "name": "Fedora 39 (OpenJDK 17, gcc 13.1.1)",
        "emoji-name": ":fedora: Fedora 39 (OpenJDK 17, gcc 13.1.1)",
        "publish_binary": [],
        "docker-image": get_docker_image("fedora39-java17"),
        "python": "python3",
    },
    "fedora40": {
        "name": "Fedora 40 (OpenJDK 21, gcc 14.1.1)",
        "emoji-name": ":fedora: Fedora 40 (OpenJDK 21, gcc 14.1.1)",
        "publish_binary": [],
        "docker-image": get_docker_image("fedora40-java21"),
        "python": "python3",
    },
    "fedora43": {
        "name": "Fedora 43 (OpenJDK 25, gcc 15.2.1)",
        "emoji-name": ":fedora: Fedora 43 (OpenJDK 25, gcc 15.2.1)",
        "publish_binary": [],
        "docker-image": get_docker_image("fedora43-java25"),
        "python": "python3",
    },
    "fedora45": {
        "name": "Fedora 45 (OpenJDK 25)",
        "emoji-name": ":fedora: Fedora 45 (OpenJDK 25)",
        "publish_binary": [],
        "docker-image": get_docker_image("fedora45-java25"),
        "python": "python3",
    },
    "macos": {
        "name": "macOS",
        "emoji-name": ":darwin: macOS",
        "publish_binary": ["macos"],
        "queue": "macos",
        "python": "python3",
    },
    "macos_arm64": {
        "name": "macOS arm64",
        "emoji-name": ":darwin: macOS arm64",
        "publish_binary": ["macos_arm64"],
        "queue": "macos_arm64",
        "python": "python3",
    },
    "windows": {
        "name": "Windows",
        "emoji-name": ":windows: Windows",
        "publish_binary": ["windows"],
        "queue": "windows",
        "python": "python.exe",
    },
    "windows_arm64": {
        "name": "Windows ARM64",
        "emoji-name": ":windows: Windows arm64",
        "publish_binary": ["windows_arm64"],
        # TODO(pcloudy): Switch to windows_arm64 queue when Windows ARM64 machines are available,
        # current we just use x86_64 machines to do cross compile.
        "queue": "windows",
        "python": "python.exe",
    },
}

# Generate rbe_ubuntu* platforms based on ubuntu* platforms.
for platform, platform_dict in PLATFORMS.copy().items():
    if platform.startswith("ubuntu"):
        rbe_platform_dict = copy.deepcopy(platform_dict)
        rbe_platform_dict["name"] = "RBE {}".format(platform_dict["name"])
        rbe_platform_dict["emoji-name"] = "RBE {}".format(platform_dict["emoji-name"])
        rbe_platform_dict["publish_binary"] = []
        PLATFORMS["rbe_{}".format(platform)] = rbe_platform_dict

BUILDIFIER_DOCKER_IMAGE = "gcr.io/bazel-public/buildifier"

MINTLIFY_DOCKER_IMAGE = "gcr.io/bazel-public/{}mintlify".format("testing/" if THIS_IS_TESTING else "")

# The platform used for various steps (e.g. stuff that formerly ran on the "pipeline" workers).
DEFAULT_PLATFORM = "ubuntu2404"

# In order to test that "the one Linux binary" that we build for our official releases actually
# works on all Linux distributions that we test on, we use the Linux binary built on our official
# release platform for all Linux downstream tests.
LINUX_BINARY_PLATFORM = (
    "rockylinux8_arm64" if platform_module.machine() in ["arm64", "aarch64"] else "rockylinux8"
)

XCODE_VERSION_REGEX = re.compile(r"^\d+\.\d+(\.\d+)?$")
XCODE_VERSION_OVERRIDES = {"10.2.1": "10.3", "11.2": "11.2.1", "11.3": "11.3.1"}

BUILD_LABEL_PATTERN = re.compile(r"^Build label: (\S+)$", re.MULTILINE)

SKIP_TASKS_ENV_VAR = "CI_SKIP_TASKS"
CONCURRENCY_GROUP_ENV_VAR = "CI_CONCURRENCY_GROUP"
CI_RESOURCE_PERCENTAGE_ENV_VAR = "CI_RESOURCE_PERCENTAGE"
DEFAULT_CI_RESOURCE_PERCENTAGE = 20

CI_MACHINE_NUM_BY_ORG = {
    "bazel": {
        "default": 170,
        "windows": 110,
        "macos_arm64": 350,
        "macos": 146,
        "arm64": 55,
    },
    "bazel-testing": {
        "default": 20,
        "windows": 10,
        "macos_arm64": 40,
        "macos": 10,
        "arm64": 10,
    },
    "bazel-trusted": {
        "default": 20,
        "windows": 10,
        "macos_arm64": 10,
        "macos": 4,
        "arm64": 20,
    },
}

CI_MACHINE_NUM = CI_MACHINE_NUM_BY_ORG.get(BUILDKITE_ORG, CI_MACHINE_NUM_BY_ORG["bazel"])

RUNNER_CMD = "bazelci.py runner"

USE_BAZEL_DIFF_ENV_VAR = "USE_BAZEL_DIFF"
# DISABLE_BAZEL_DIFF wins, even if someone sets USE_BAZEL_DIFF (e.g. presubmit check).
DISABLE_BAZEL_DIFF_ENV_VAR = "DISABLE_BAZEL_DIFF"
DISABLE_TEST_CACHE_ENV_VAR = "DISABLE_TEST_CACHE"

USE_SMART_SHARDING_ENV_VAR = "USE_SMART_SHARDING"
TEST_DURATIONS_GCS_GENERATION_ENV_VAR = "TEST_DURATIONS_GCS_GENERATION"
TEST_DURATIONS_URL = "gs://bazel-ci-test-durations/test_durations_000000000000.json"
DEFAULT_TEST_DURATION_SECONDS = 300.0

BAZEL_DIFF_ANNOTATION_CTX = "'diff'"

# Exit code of a job whose bazel-diff run failed. Buildkite retries such jobs automatically.
# 75 is EX_TEMPFAIL from sysexits.h and isn't used by Bazel itself.
BAZEL_DIFF_FAILURE_EXIT_CODE = 75

# TODO(fweikert): Install bazel-diff on the Docker images and on the Mac machines
BAZEL_DIFF_URL = (
    "https://mirror.bazel.build/github.com/Tinder/bazel-diff/releases/download/8.1.1/bazel-diff_deploy.jar"
)

AUTO_DIFFBASE_VALUES = frozenset(["1", "true", "auto"])

# Always run all test targets if any of the paths here are modified by the current commit.
# Values can be directory paths (with a trailing slash) or file paths.
DISABLE_BAZEL_DIFF_IF_MODIFIED = (
    ".bazelci/",
    ".bazelrc",
    ".bazelversion",
    "MODULE.bazel",
    "repositories.bzl",
)

COMMIT_RE = re.compile(r"[0-9a-z]{40}")
MERGE_QUEUE_BRANCH_RE = re.compile(r"gh-readonly-queue\/(release-\d+\.\d+\.\d+(rc\d+)?)\/")
RELEASE_BRANCH_RE = re.compile(r"release-\d+\.\d+\.\d+(rc\d+)?")

CONFIG_FILE_EXTENSIONS = {".yml", ".yaml"}

DEFAULT_PRESUBMIT_CONFIG_PATH = ".bazelci/presubmit.yml"

PRESUBMIT_AUTO_RUN_LABELS = {"presubmit-auto-run", "CI:run"}
PRESUBMIT_AUTO_RUN_LABEL = PRESUBMIT_AUTO_RUN_LABELS

PR_SECURITY_SCAN_CONTEXT = "bazelci/security-scan"
PR_SECURITY_SCAN_TIMEOUT_SECONDS = 660
PR_SECURITY_SCAN_POLL_INTERVAL_SECONDS = 10
PR_SECURITY_SCAN_MAX_NOT_FOUND_RETRIES = 3
PR_SECURITY_SCAN_GITHUB_TOKEN_SECRET = "bazel-skybot-github-readonly-token"
PR_SECURITY_SCAN_MAX_PAGES = 10
GITHUB_REPO_URL_RE = re.compile(
    r"^(?:https?://|git://|git@)github\.com[:/](?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
NEXT_LINK_RE = re.compile(r'<(?P<url>[^>]+)>;\s*rel="next"')

KYTHE_DIR = "/usr/local/kythe"

INDEX_UPLOAD_POLICY_ALWAYS = "Always"

INDEX_UPLOAD_POLICY_IF_BUILD_SUCCESS = "IfBuildSuccess"

INDEX_UPLOAD_POLICY_NEVER = "Never"

ESCAPED_BACKSLASH = "%5C"

# The maximum number of tasks allowed in one pipeline yaml config file.
# This is to prevent accidentally creating too many tasks with the martix testing feature.
MAX_TASK_NUMBER = 128

_TEST_BEP_FILE = "test_bep.json"
_BUILD_BEP_FILE = "build_bep.json"
_JAVA_LOG_UPLOAD_TIMEOUT_SECONDS = 2 * 60 * 60
# How long the BEP uploader may run after the test command has ended.
_BEP_UPLOAD_GRACE_PERIOD_SECONDS = 30 * 60
_SERVER_LOGS_UPLOAD_TIMEOUT_SECONDS = 5 * 60
_SERVER_LOGS_DIR = "bazel_server_logs"
# Bazel exit codes for usual failures: build failed, bad command line, tests failed, no tests
# found, interrupted. The server logs do not help with these failures.
_EXIT_CODES_WITHOUT_SERVER_LOGS = frozenset([1, 2, 3, 4, 8])
# Files that mark the root of a Bazel workspace.
_WORKSPACE_BOUNDARY_FILES = ("MODULE.bazel", "REPO.bazel", "WORKSPACE.bazel", "WORKSPACE")
_PROCESS_START_TIME = time.time()
_SHARD_RE = re.compile(r"(.+) \(shard (\d+)\)")
_SLOWEST_N_TARGETS = 20

# Pipelines with elevated priority. Values are project slugs,
# i.e. "org_slug/pipeline_slug".
_ELEVATED_PRIORITY_PIPELINES = frozenset(["bazel/google-bazel-presubmit"])

# Pipelines with lowered priority. Values are project slugs,
# The following pipelines may spawn a large number of jobs, lower their priority to not block other presubmits.
_LOWERED_PRIORITY_PIPELINES = frozenset(
    [
        "bazel/bcr-presubmit",
        "bazel/bcr-bazel-compatibility-test",
        "bazel/bazel-at-head-plus-downstream",
    ]
)
_SENSITIVE_ENV_VAR_SUBSTRINGS = ["SUDO", "PAT", "TOKEN", "CREDENTIAL", "PASSWORD", "SECRET", "KEY", "CONNECTION_STRING"]


class BuildkiteException(Exception):
    """
    Raised whenever something goes wrong and we should exit with an error.
    """

    def __init__(self, message, exit_code=1):
        super().__init__(message)
        self.exit_code = exit_code


class BuildkiteInfraException(Exception):
    """
    Raised whenever something goes wrong with the CI infra and we should immediately exit with an error.
    """

    pass


class BinaryUploadRaceException(Exception):
    """
    Raised when try_publish_binaries wasn't able to publish a set of binaries,
    because the generation of the current file didn't match the expected value.
    """

    pass


class BuildkiteClient(object):

    _BUILD_STATUS_URL_TEMPLATE = (
        "https://api.buildkite.com/v2/organizations/{}/pipelines/{}/builds/{}"
    )

    _NEW_BUILD_URL_TEMPLATE = "https://api.buildkite.com/v2/organizations/{}/pipelines/{}/builds"

    _RETRY_JOB_URL_TEMPLATE = (
        "https://api.buildkite.com/v2/organizations/{}/pipelines/{}/builds/{}/jobs/{}/retry"
    )

    _PIPELINE_INFO_URL_TEMPLATE = "https://api.buildkite.com/v2/organizations/{}/pipelines/{}"

    _AGENTS_URL_TEMPLATE = "https://api.buildkite.com/v2/organizations/{}/agents"

    _BUILDS_URL_TEMPLATE = "https://api.buildkite.com/v2/organizations/{}/builds"

    _NEXT_PAGE_PATTERN = re.compile(r'<(?P<url>\S+)>; rel="next"', re.MULTILINE)

    def __init__(self, org, pipeline=None):
        if org not in CLOUD_PROJECTS_PER_ORG:
            raise BuildkiteException(f"Unknown organization: {org}")

        self._org = org
        self._pipeline = pipeline
        self._token = self._get_buildkite_token()

    def _get_buildkite_token(self):
        project = CLOUD_PROJECTS_PER_ORG[self._org]
        return execute_command_and_get_output(
            [
                gcloud_command(),
                "secrets",
                "versions",
                "access",
                "latest",
                f"--secret={self._org}-bazelcipy-BuildkiteClient-token",
                f"--project={project}",
            ],
            print_output=False,
        ).strip()

    def _auth_headers(self):
        return {"Authorization": f"Bearer {self._token}"}

    def _get_url_response(self, full_url, retries=5):
        """Returns the response body and next pagination URL for the given URL."""
        for attempt in range(retries):
            response = requests.get(full_url, headers=self._auth_headers())
            if response.status_code == 429:  # Too Many Requests
                retry_after = response.headers.get("RateLimit-Reset")
                if retry_after:
                    wait_time = int(retry_after)
                else:
                    wait_time = 2**attempt  # Exponential backoff if no RateLimit-Reset header
                time.sleep(wait_time)
                continue
            if not response.ok:
                raise BuildkiteException(
                    "Failed to open {}: {} - {}".format(
                        self._strip_token(full_url), response.status_code, response.reason
                    )
                )
            return response.content.decode("utf-8", "ignore"), self._get_next_page_url(
                response.headers
            )

        raise BuildkiteException(
            f"Failed to open {self._strip_token(full_url)} after {retries} retries."
        )

    def _get_next_page_url(self, headers):
        """Parses the headers to determine if there are more pagination pages."""
        link_header = headers.get("Link")
        if not link_header:
            return None
        match = self._NEXT_PAGE_PATTERN.search(link_header)
        return match.group('url') if match else None

    def _strip_token(self, old_url):
        """Anonymizes the token in the given URL."""
        if not self._token:
            return old_url
        return old_url.replace(self._token, f"{self._token[:9]}[...]")

    def _build_url_with_params(self, url, params=None):
        """Builds a URL with the given query parameters."""
        if not params:
            return url
        separator = "&" if "?" in url else "?"
        params_str = "&".join("{}={}".format(k, v) for k, v in params)
        return "{}{}{}".format(url, separator, params_str)

    def _fetch_data_as_text(self, url, params=None, retries=5) -> str:
        """Returns the decode utf-8 representation of the _get_url_response."""
        url = self._build_url_with_params(url, params)
        return self._get_url_response(url, retries)[0]

    def _fetch_all_pages_as_json(self, url, params=None, retries=5) -> List:
        """Fetch all items iteratively across all pages."""
        if params is None:
            params = []
        next_url = self._build_url_with_params(url, params + [("per_page", "100")])

        all_items = []
        while next_url:
            response, next_url = self._get_url_response(next_url, retries)
            all_items.extend(json.loads(response))
        return all_items

    def get_pipeline_info(self):
        """Get details for a pipeline given its organization slug
        and pipeline slug.
        See https://buildkite.com/docs/apis/rest-api/pipelines#get-a-pipeline

        Returns
        -------
        dict
            the metadata for the pipeline
        """
        url = self._PIPELINE_INFO_URL_TEMPLATE.format(self._org, self._pipeline)
        output = self._fetch_data_as_text(url)
        return json.loads(output)

    def get_build_info(self, build_number):
        """Get build info for a pipeline with a given build number
        See https://buildkite.com/docs/apis/rest-api/builds#get-a-build

        Parameters
        ----------
        build_number : the build number

        Returns
        -------
        dict
            the metadata for the build
        """
        url = self._BUILD_STATUS_URL_TEMPLATE.format(self._org, self._pipeline, build_number)
        output = self._fetch_data_as_text(url)
        return json.loads(output)

    def get_build_info_list(self, params):
        """Get a list of build infos for this pipeline
        See https://buildkite.com/docs/apis/rest-api/builds#list-builds-for-a-pipeline

        Parameters
        ----------
        params : the parameters to filter the result

        Returns
        -------
        list of dict
            the metadata for a list of builds
        """
        url = self._BUILD_STATUS_URL_TEMPLATE.format(self._org, self._pipeline, "")
        output = self._fetch_data_as_text(url, params)
        return json.loads(output)

    def get_build_log(self, job, retries = 5):
        return self._fetch_data_as_text(job["raw_log_url"], retries = retries)

    def get_agents(self, retries=5):
        url = self._AGENTS_URL_TEMPLATE.format(self._org)
        return self._fetch_all_pages_as_json(url, retries=retries)

    def get_active_builds(self, retries=5):
        url = self._BUILDS_URL_TEMPLATE.format(self._org)
        return self._fetch_all_pages_as_json(
            url,
            params=[("state[]", "scheduled"), ("state[]", "running")],
            retries=retries
        )

    @staticmethod
    def _check_response(response, expected_status_code):
        if response.status_code != expected_status_code:
            eprint("Exit code:", response.status_code)
            eprint("Response:\n", response.text)
            response.raise_for_status()

    def trigger_new_build(self, commit, message=None, env={}):
        """Trigger a new build at a given commit and return the build metadata.
        See https://buildkite.com/docs/apis/rest-api/builds#create-a-build

        Parameters
        ----------
        commit : the commit we want to build at
        message : the message we should as the build titile
        env : (optional) the environment variables to set

        Returns
        -------
        dict
            the metadata for the build
        """
        pipeline_info = self.get_pipeline_info()
        if not pipeline_info:
            raise BuildkiteException(f"Cannot find pipeline info for pipeline {self._pipeline}.")

        url = self._NEW_BUILD_URL_TEMPLATE.format(self._org, self._pipeline)
        data = {
            "commit": commit,
            "branch": pipeline_info.get("default_branch") or "master",
            "message": message if message else f"Trigger build at {commit}",
            "env": env,
            "ignore_pipeline_branch_filters": "true",
        }
        response = requests.post(url, headers=self._auth_headers(), json=data)
        BuildkiteClient._check_response(response, requests.codes.created)
        return json.loads(response.text)

    def trigger_job_retry(self, build_number, job_id):
        """Trigger a job retry and return the job metadata.
        See https://buildkite.com/docs/apis/rest-api/jobs#retry-a-job

        Parameters
        ----------
        build_number : the number of the build we want to retry
        job_id : the id of the job we want to retry

        Returns
        -------
        dict
            the metadata for the job
        """
        url = self._RETRY_JOB_URL_TEMPLATE.format(self._org, self._pipeline, build_number, job_id)
        response = requests.put(url, headers=self._auth_headers())
        BuildkiteClient._check_response(response, requests.codes.ok)
        return json.loads(response.text)

    def wait_job_to_finish(self, build_number, job_id, interval_time=30, logger=None):
        """Wait a job to finish and return the job metadata

        Parameters
        ----------
        build_number : the number of the build we want to wait
        job_id : the id of the job we want to wait
        interval_time : (optional) the interval time to check the build status, default to 30s
        logger : (optional) a logger to report progress

        Returns
        -------
        dict
            the latest metadata for the job
        """
        t = 0
        build_info = self.get_build_info(build_number)
        while True:
            for job in build_info["jobs"]:
                if job["id"] == job_id:
                    state = job["state"]
                    if state != "scheduled" and state != "running" and state != "assigned":
                        return job
                    break
            else:
                raise BuildkiteException(
                    f"job id {job_id} doesn't exist in build " + build_info["web_url"]
                )
            url = build_info["web_url"]
            if logger:
                logger.log(f"Waiting for {url}, waited {t} seconds...")
            time.sleep(interval_time)
            t += interval_time
            build_info = self.get_build_info(build_number)

    def wait_build_to_finish(self, build_number, interval_time=30, logger=None):
        """Wait a build to finish and return the build metadata

        Parameters
        ----------
        build_number : the number of the build we want to wait
        interval_time : (optional) the interval time to check the build status, default to 30s
        logger : (optional) a logger to report progress

        Returns
        -------
        dict
            the latest metadata for the build
        """
        t = 0
        build_info = self.get_build_info(build_number)
        while build_info["state"] == "scheduled" or build_info["state"] == "running":
            url = build_info["web_url"]
            if logger:
                logger.log(f"Waiting for {url}, waited {t} seconds...")
            time.sleep(interval_time)
            t += interval_time
            build_info = self.get_build_info(build_number)
        return build_info


def eprint(*args, **kwargs):
    """
    Print to stderr and flush (just in case).
    """
    print(*args, flush=True, file=sys.stderr, **kwargs)


def is_windows():
    return os.name == "nt"


def is_mac():
    return platform_module.system() == "Darwin"


def is_intel_mac(platform=None):
    if platform:
        return platform == "macos"
    return is_mac() and platform_module.machine() in ("x86_64", "amd64")


def is_linux():
    return platform_module.system() == "Linux"


def is_64_bit():
    return platform_module.machine() in ("arm64", "aarch64")


def gsutil_command():
    return "gsutil.cmd" if is_windows() else "gsutil"


def gcloud_command():
    return "gcloud.cmd" if is_windows() else "gcloud"


def quote_arg(platform, s):
    if "windows" in platform:
        if any(c in s for c in ("\r", "\n", "\x00")):
            raise BuildkiteException(
                f"Unsupported control character in Windows command argument: {s!r}"
            )
        if not s:
            return '""'
        # Escape for MSVC UCRT / CommandLineToArgvW (using "" for embedded quotes so cmd.exe
        # never leaves quote mode on unquoted characters) and double % for .bat execution.
        escaped = re.sub(r'(\\*)"', r'\1\1""', s)
        escaped = re.sub(r"(\\+)$", r"\1\1", escaped)
        return '"' + escaped.replace("%", "%%") + '"'
    return shlex.quote(s)


def match_matrix_attr_pattern(s):
    return re.match(r"^\${{\s*(\w+)\s*}}$", s)


def substitute_matrix_attr_patterns(s, lookup):
    return re.sub(
        r"\${{\s*(\w+)\s*}}",
        lambda match: str(lookup[match.group(1)].value),
        s,
    )


def get_matrix_attributes_for_value(value):
    if isinstance(value, str):
        for attr in re.findall(r"\${{\s*(\w+)\s*}}", value):
            yield attr
    elif isinstance(value, list):
        for subvalue in value:
            yield from get_matrix_attributes_for_value(subvalue)
    elif isinstance(value, dict):
        for subkey, subvalue in value.items():
            ignored = list(get_matrix_attributes_for_value(subkey))
            if ignored:
                eprint("warning: matrix expansion is not supported in subdict keys; saw", ignored)

            yield from get_matrix_attributes_for_value(subvalue)


def get_matrix_attributes(task):
    """Get unexpanded matrix attributes from the given task.

    If a value of field matches "${{<name>}}", then <name> is a wanted matrix attribute.
    eg. platform: ${{ platform }}
    """
    attributes = set()
    for value in task.values():
        attributes.update(get_matrix_attributes_for_value(value))
    return sorted(attributes)


def should_exclude_combination(combination, excludes):
    """Check if a combination should be excluded based on the exclude rules.

    Args:
        combination: A tuple of (attribute, value) pairs representing a matrix combination.
        excludes: A list of dicts, each representing an exclusion rule.
                  For example: [{"platform": "windows", "compiler": "gcc"}]

    Returns:
        True if the combination matches any exclusion rule, False otherwise.
    """
    if not excludes:
        return False

    combination_dict = dict(combination)
    none_attr = AttributeValue(value=None, alias=None)

    for exclude in excludes:
        # An exclusion matches if ALL attributes in the exclude rule match
        if all(
            combination_dict.get(key, none_attr).alias == value for key, value in exclude.items()
        ):
            return True
    return False


AttributeValue = collections.namedtuple("AttributeValue", ["value", "alias"])


def get_combinations(matrix, attributes, excludes=None):
    """Given a matrix and the wanted attributes, return all possible combinations.

    eg.
    With matrix = {'a': [1, 2], 'b': [1], 'c': [1]},
    if attributes = ['a', 'b'], then returns [[('a', 1), ('b', 1)], [('a', 2), ('b', 1)]]
    if attributes = ['b', 'c'], then returns [[('b', 1), ('c', 1)]]
    if attributes = ['c'], then returns [[('c', 1)]]
    """
    # Sort the attributes to make the output deterministic.
    attributes.sort()
    for attr in attributes:
        if attr not in matrix:
            raise BuildkiteException("${{ %s }} is not defined in `matrix` section." % attr)

    pairs = []
    for attr in attributes:
        item = matrix[attr]
        if type(item) == list:
            pairs.append([(attr, AttributeValue(value=value, alias=value)) for value in item])
        elif type(item) == dict:
            pairs.append(
                [(attr, AttributeValue(value=value, alias=alias)) for alias, value in item.items()]
            )

    all_combinations = sorted(itertools.product(*pairs))

    # Filter out excluded combinations
    if excludes:
        all_combinations = [
            c for c in all_combinations if not should_exclude_combination(c, excludes)
        ]

    return all_combinations


def expand_task_for_value(value, parent, parent_item, lookup):
    if isinstance(value, str):
        res = match_matrix_attr_pattern(value)
        if res:
            attr = res.groups()[0]
            parent[parent_item] = lookup[attr].value
        elif re.search(r"\${{\s*(\w+)\s*}}", value):
            parent[parent_item] = substitute_matrix_attr_patterns(value, lookup)
    elif isinstance(value, list):
        for i, subvalue in enumerate(value):
            expand_task_for_value(subvalue, parent[parent_item], i, lookup)
    elif isinstance(value, dict):
        for subkey, subvalue in value.items():
            expand_task_for_value(subvalue, parent[parent_item], subkey, lookup)


def get_expanded_task(task, combination):
    """Expand a task with the given combination of values of attributes."""
    combination = dict(combination)
    expanded_task = copy.deepcopy(task)
    for key, value in task.items():
        expand_task_for_value(value, expanded_task, key, combination)

    if "name" in expanded_task:
        alias_combination = {k: a.alias for k, a in combination.items()}
        expanded_task["name"] = expanded_task.get("name", "").format(**alias_combination)
    return expanded_task


def fetch_configs(http_url, file_config, bazel_version=None):
    """
    If specified fetches the build configuration from file_config or http_url, else tries to
    read it from .bazelci/presubmit.yml.
    Returns the json configuration as a python data structure.
    """
    if file_config is not None and http_url is not None:
        raise BuildkiteException("file_config and http_url cannot be set at the same time")

    return load_config(http_url, file_config, bazel_version=bazel_version)


def expand_task_config(config):
    # Expand tasks that uses attributes defined in the matrix section.
    # The original task definition expands to multiple tasks for each possible combination.
    tasks_to_expand = []
    expanded_tasks = {}
    matrix = config.pop("matrix", {})
    excludes = matrix.pop("exclude", [])
    if excludes and not isinstance(excludes, list):
        raise BuildkiteException("Expect `matrix.exclude` to be a list of dicts")
    for exclude in excludes:
        if not isinstance(exclude, dict):
            raise BuildkiteException("Each item in `matrix.exclude` must be a dict")
    for key, value in matrix.items():
        if type(key) is not str or type(value) not in (list, dict):
            raise BuildkiteException("Expect `matrix` is a map of str -> list | dict")

    for task in config["tasks"]:
        attributes = get_matrix_attributes(config["tasks"][task])
        if attributes:
            tasks_to_expand.append(task)
            count = 1
            for combination in get_combinations(matrix, attributes, excludes):
                expanded_task_name = "%s_config_%.2d" % (task, count)
                count += 1
                expanded_tasks[expanded_task_name] = get_expanded_task(
                    config["tasks"][task], combination
                )

    for task in tasks_to_expand:
        config["tasks"].pop(task)
    config["tasks"].update(expanded_tasks)


def maybe_overwrite_bazel_version(bazel_version, config):
    if not bazel_version:
        return
    for task in config.get("tasks", {}):
        config["tasks"][task]["old_bazel"] = config["tasks"][task].get("bazel")
        config["tasks"][task]["bazel"] = bazel_version
    matrix = config.get("matrix", {})
    if "bazel" in matrix:
        # This will only apply to "old_bazel" and avoid generating multiple tasks with the same config
        matrix["bazel"] = [", ".join(matrix["bazel"])]


def load_config(http_url, file_config, allow_imports=True, bazel_version=None):
    if http_url:
        config = load_remote_yaml_file(http_url)
    else:
        file_config = file_config or DEFAULT_PRESUBMIT_CONFIG_PATH
        with open(file_config, "r") as fd:
            config = yaml.safe_load(fd)

    # Legacy mode means that there is exactly one task per platform (e.g. ubuntu1604_nojdk),
    # which means that we can get away with using the platform name as task ID.
    # No other updates are needed since get_platform_for_task() falls back to using the
    # task ID as platform if there is no explicit "platforms" field.
    if "platforms" in config:
        config["tasks"] = config.pop("platforms")

    if "tasks" not in config:
        config["tasks"] = {}

    maybe_overwrite_bazel_version(bazel_version, config)
    expand_task_config(config)

    imports = config.pop("imports", None)
    if imports:
        if not allow_imports:
            raise BuildkiteException("Nested imports are not allowed")

        for i in imports:
            imported_tasks = load_imported_tasks(i, http_url, file_config, bazel_version)
            config["tasks"].update(imported_tasks)

    if len(config["tasks"]) > MAX_TASK_NUMBER:
        raise BuildkiteException(
            "The number of tasks in one config file is limited to %s, found %s!"
            % (MAX_TASK_NUMBER, len(config["tasks"])),
        )

    return config


def load_remote_yaml_file(http_url):
    with urllib.request.urlopen(http_url) as resp:
        reader = codecs.getreader("utf-8")
        return yaml.safe_load(reader(resp))


def load_imported_tasks(import_name, http_url, file_config, bazel_version):
    if "/" in import_name:
        raise BuildkiteException("Invalid import '%s'" % import_name)

    old_path = http_url or file_config
    new_path = "%s%s" % (old_path[: old_path.rfind("/") + 1], import_name)
    if http_url:
        http_url = new_path
    else:
        file_config = new_path

    imported_config = load_config(
        http_url=http_url, file_config=file_config, allow_imports=False, bazel_version=bazel_version
    )

    namespace = import_name.partition(".")[0]
    tasks = {}
    for task_name, task_config in imported_config["tasks"].items():
        fix_imported_task_platform(task_name, task_config)
        fix_imported_task_name(namespace, task_config)
        fix_imported_task_working_directory(namespace, task_config)
        tasks["%s_%s" % (namespace, task_name)] = task_config

    return tasks


def fix_imported_task_platform(task_name, task_config):
    if "platform" not in task_config:
        task_config["platform"] = task_name


def fix_imported_task_name(namespace, task_config):
    old_name = task_config.get("name")
    task_config["name"] = "%s (%s)" % (namespace, old_name) if old_name else namespace


def fix_imported_task_working_directory(namespace, task_config):
    old_dir = task_config.get("working_directory")
    task_config["working_directory"] = os.path.join(namespace, old_dir) if old_dir else namespace


def print_collapsed_group(name):
    eprint("\n\n--- {0}\n\n".format(name))


def print_expanded_group(name):
    eprint("\n\n+++ {0}\n\n".format(name))


def is_trueish(s):
    return str(s).lower() in ["true", "1", "t", "y", "yes"]


def collect_metrics_if_enabled(build_bep_path=None, test_bep_path=None):
    if is_trueish(os.environ.get("ENABLE_METRICS_COLLECTION", "false")):
        try:
            collect_metrics_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "collect_metrics.py"
            )
            if os.path.isfile(collect_metrics_path):
                import importlib.util

                spec = importlib.util.spec_from_file_location(
                    "collect_metrics", collect_metrics_path
                )
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                collect_metrics_and_push_to_bigquery = (
                    module.collect_metrics_and_push_to_bigquery
                )
            else:
                from collect_metrics import collect_metrics_and_push_to_bigquery
            collect_metrics_and_push_to_bigquery(build_bep_path=build_bep_path, test_bep_path=test_bep_path)
        except Exception as e:
            eprint(f"Failed to upload metrics: {e}")
            job_url = f"{os.getenv('BUILDKITE_BUILD_URL')}#{os.getenv('BUILDKITE_JOB_ID')}"
            execute_command(
                [
                    "buildkite-agent",
                    "annotate",
                    "--style=warning",
                    f"Failed to upload metrics from [this job]({job_url})",
                    "--context",
                    "ctx-metrics_upload_failed",
                ],
                fail_if_nonzero=False,
            )


def use_bazelisk_migrate():
    """
    If USE_BAZELISK_MIGRATE is set, we use `bazelisk --migrate` to test incompatible flags.
    """
    return is_trueish(os.environ.get("USE_BAZELISK_MIGRATE"))


PROTECTED_ENV_VAR_PREFIXES = ("BUILDKITE_",)
# BAZELCI_GITHUB_REF selects the ref used to fetch the CI scripts.
# BAZELCI_DOCKER_SECURITY_MODE opts testing pipelines into unprivileged Docker testing.
# BAZELCI_DOCKER_SECURITY_PROBE opts testing pipelines into running root container security probes.
# BAZELCI_NO_REMOTE_CACHE_ACCEPT forces --noremote_accept_cached in bazel-testing runs.
PROTECTED_ENV_VARS = (
    "BAZELCI_GITHUB_REF",
    "BAZELCI_REQUIRE_PR_SECURITY_SCAN",
    "BAZELCI_DOCKER_SECURITY_MODE",
    "BAZELCI_DOCKER_SECURITY_PROBE",
    "BAZELCI_NO_REMOTE_CACHE_ACCEPT",
)

DOCKER_SECURITY_MODE_ENV_VAR = "BAZELCI_DOCKER_SECURITY_MODE"
DOCKER_SECURITY_PROBE_ENV_VAR = "BAZELCI_DOCKER_SECURITY_PROBE"
NO_REMOTE_CACHE_ACCEPT_ENV_VAR = "BAZELCI_NO_REMOTE_CACHE_ACCEPT"
DOCKER_SECURITY_OPTS_BY_MODE = {
    "logonly": [
        "seccomp=/etc/docker/seccomp/docker-default-log-only.json",
        "apparmor=unconfined",
        "systempaths=unconfined",
    ],
    "logonly-apparmor": [
        "seccomp=/etc/docker/seccomp/docker-default-log-only.json",
        "apparmor=bazel-ci-sandbox-complain",
        "systempaths=unconfined",
    ],
    "enforce": [
        "seccomp=/etc/docker/seccomp/bazel-linux-sandbox.json",
        "apparmor=bazel-ci-sandbox",
        "systempaths=unconfined",
    ],
}


def get_docker_security_opts():
    """Returns Docker security-opts for opt-in unprivileged testing, or None."""
    if not THIS_IS_TESTING:
        return None
    mode = os.environ.get(DOCKER_SECURITY_MODE_ENV_VAR, "").strip()
    if not mode:
        return None
    if mode not in DOCKER_SECURITY_OPTS_BY_MODE:
        raise BuildkiteException(
            f"Unknown {DOCKER_SECURITY_MODE_ENV_VAR}={mode!r}. "
            f"Expected one of: {', '.join(sorted(DOCKER_SECURITY_OPTS_BY_MODE))}."
        )
    return list(DOCKER_SECURITY_OPTS_BY_MODE[mode])


def is_docker_security_probe_enabled():
    """Returns True only in bazel-testing when BAZELCI_DOCKER_SECURITY_PROBE is truthy."""
    return THIS_IS_TESTING and is_trueish(os.environ.get(DOCKER_SECURITY_PROBE_ENV_VAR))


def is_no_remote_cache_accept_enabled():
    """Returns True only in bazel-testing when BAZELCI_NO_REMOTE_CACHE_ACCEPT is truthy."""
    return THIS_IS_TESTING and is_trueish(os.environ.get(NO_REMOTE_CACHE_ACCEPT_ENV_VAR))


def create_docker_security_probe_steps():
    """Creates testing-only root-in-container probe steps for enforce security profiles."""
    if not THIS_IS_TESTING:
        return []
    steps = []
    for platform_name, label_suffix in (
        ("ubuntu2404", "x86_64"),
        ("ubuntu2404_arm64", "arm64"),
    ):
        platform_cfg = PLATFORMS[platform_name]
        steps.append(
            {
                "label": f":shield: Docker Security Probe (enforce, root, {label_suffix})",
                "command": [
                    *fetch_ci_scripts_command(),
                    f"{platform_cfg['python']} bazelci.py docker_security_probe",
                ],
                "checkout": {"skip": True},
                "agents": {"queue": platform_cfg.get("queue", "default")},
                # Ensure the testing VM's pre-exit hook uploads apparmor="DENIED" / seccomp audit logs.
                "env": {DOCKER_SECURITY_MODE_ENV_VAR: "enforce"},
                "plugins": {
                    "docker#v3.14.0": {
                        "always-pull": True,
                        "environment": ["BUILDKITE_ARTIFACT_UPLOAD_DESTINATION"],
                        "image": platform_cfg["docker-image"],
                        "network": "host",
                        "propagate-environment": True,
                        "security-opts": list(DOCKER_SECURITY_OPTS_BY_MODE["enforce"]),
                        "user": "0:0",
                        "volumes": [
                            "/var/lib/buildkite-agent:/var/lib/buildkite-agent",
                        ],
                    }
                },
            }
        )
    return steps


DOCKER_PROBE_DENIED_WRITE_PATHS = (
    "/proc/sys/vm/drop_caches",
    "/proc/sys/kernel/core_pattern",
    "/proc/sys/kernel/modprobe",
    "/proc/sys/kernel/sysrq",
    "/proc/sysrq-trigger",
    "/proc/sys/net/ipv4/ip_forward",
    "/proc/kcore",
)

DOCKER_PROBE_BLOCKED_SYSCALLS = {
    "x86_64": (
        ("bpf", 321, "EPERM"),
        ("kexec_load", 246, "EPERM"),
        ("init_module", 175, "EPERM"),
        ("finit_module", 313, "EPERM"),
        ("reboot", 169, "EPERM"),
        ("swapon", 167, "EPERM"),
        ("keyctl", 250, "EPERM"),
        ("add_key", 248, "EPERM"),
        ("perf_event_open", 298, "EPERM"),
        ("io_uring_setup", 425, "EPERM"),
        ("clone3", 435, "ENOSYS"),
    ),
    "aarch64": (
        ("bpf", 280, "EPERM"),
        ("kexec_load", 104, "EPERM"),
        ("init_module", 105, "EPERM"),
        ("finit_module", 273, "EPERM"),
        ("reboot", 142, "EPERM"),
        ("swapon", 224, "EPERM"),
        ("keyctl", 219, "EPERM"),
        ("add_key", 217, "EPERM"),
        ("perf_event_open", 241, "EPERM"),
        ("io_uring_setup", 425, "EPERM"),
        ("clone3", 435, "ENOSYS"),
    ),
}


def run_docker_security_probe():
    """Verifies enforce AppArmor + seccomp protections from inside a root container."""
    import ctypes
    import errno

    failures = []

    def read_text(path):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read().strip()
        except OSError as exc:
            return f"<unreadable: {exc}>"

    arch = platform_module.machine()
    euid = os.geteuid()
    egid = os.getegid()
    apparmor_attr = read_text("/proc/self/attr/current")
    status_lines = [
        line
        for line in read_text("/proc/self/status").splitlines()
        if line.startswith(("CapEff:", "CapBnd:", "Seccomp:", "Seccomp_filters:"))
    ]

    print(f"=== Docker Security Probe ({arch}, uid={euid}, gid={egid}) ===")
    print(f"AppArmor (/proc/self/attr/current): {apparmor_attr}")
    for line in status_lines:
        print(line)
    for sysctl_path in (
        "/proc/sys/kernel/printk_ratelimit",
        "/proc/sys/kernel/printk_ratelimit_burst",
        "/proc/sys/kernel/unprivileged_userns_clone",
        "/proc/sys/user/max_user_namespaces",
        "/proc/sys/kernel/seccomp/actions_logged",
    ):
        print(f"sysctl {sysctl_path}: {read_text(sysctl_path)}")

    if euid != 0:
        msg = f"FAIL: expected root (euid=0) inside probe container, got euid={euid}"
        print(msg)
        failures.append(msg)

    if apparmor_attr != "bazel-ci-sandbox (enforce)":
        msg = f"FAIL: expected AppArmor 'bazel-ci-sandbox (enforce)', got {apparmor_attr!r}"
        print(msg)
        failures.append(msg)
    else:
        print("OK AppArmor profile active: bazel-ci-sandbox (enforce)")

    if not any(line.startswith("Seccomp:") and line.split()[-1] == "2" for line in status_lines):
        msg = f"FAIL: expected Seccomp mode 2 (filter), got {status_lines}"
        print(msg)
        failures.append(msg)
    else:
        print("OK Seccomp filter mode active (Seccomp: 2)")

    print("\n--- 1. Direct root write probes (must be blocked) ---")
    for path in DOCKER_PROBE_DENIED_WRITE_PATHS:
        try:
            fd = os.open(path, os.O_WRONLY)
            os.close(fd)
            msg = f"FAIL OPENED: {path}"
            print(msg)
            failures.append(msg)
        except OSError as exc:
            ename = errno.errorcode.get(exc.errno, str(exc.errno))
            if exc.errno in (errno.EACCES, errno.EROFS, errno.EPERM):
                print(f"OK blocked: {path} {ename}")
            else:
                msg = f"FAIL unexpected errno for {path}: {ename}"
                print(msg)
                failures.append(msg)

    print("\n--- 2. Root write probes inside own userns (unshare -r; must be blocked) ---")
    userns_script = (
        "import errno, os, sys\n"
        "bad = 0\n"
        "for p in sys.argv[1:]:\n"
        "    try:\n"
        "        fd = os.open(p, os.O_WRONLY); os.close(fd)\n"
        "        print('FAIL OPENED (unshare -r):', p); bad += 1\n"
        "    except OSError as e:\n"
        "        en = errno.errorcode.get(e.errno, str(e.errno))\n"
        "        if e.errno in (errno.EACCES, errno.EROFS, errno.EPERM):\n"
        "            print('OK blocked (unshare -r):', p, en)\n"
        "        else:\n"
        "            print('FAIL unexpected (unshare -r):', p, en); bad += 1\n"
        "sys.exit(1 if bad else 0)\n"
    )
    res = subprocess.run(
        [
            "unshare",
            "-r",
            sys.executable,
            "-c",
            userns_script,
            "/proc/sys/vm/drop_caches",
            "/proc/sys/kernel/core_pattern",
        ],
        capture_output=True,
        text=True,
    )
    if res.stdout:
        print(res.stdout.rstrip())
    if res.stderr:
        print(res.stderr.rstrip())
    if res.returncode != 0:
        msg = f"FAIL: unshare -r write probe returned rc={res.returncode}"
        print(msg)
        failures.append(msg)

    print("\n--- 3. Mount escape & fresh-proc bypass probes ---")
    for desc, cmd in (
        (
            "unshare -rm bind /proc",
            ["unshare", "-rm", "sh", "-c", "mkdir -p /tmp/probe_bind_proc && mount --bind /proc /tmp/probe_bind_proc"],
        ),
        (
            "unshare -rm rbind /proc to non-proc path",
            ["unshare", "-rm", "sh", "-c", "mkdir -p /tmp/probe_rbind_proc_evil && mount --rbind /proc /tmp/probe_rbind_proc_evil"],
        ),
        (
            "unshare -rm bind /proc/sys",
            ["unshare", "-rm", "sh", "-c", "mkdir -p /tmp/probe_bind && mount --rbind /proc/sys /tmp/probe_bind"],
        ),
        (
            "unshare -rm bind /sys to non-sys path",
            ["unshare", "-rm", "sh", "-c", "mkdir -p /tmp/probe_sys_evil && mount --rbind /sys /tmp/probe_sys_evil"],
        ),
        (
            "unshare -rm bind /sys/kernel subdir",
            ["unshare", "-rm", "sh", "-c", "mkdir -p /tmp/probe_sys_sub && mount --rbind /sys/kernel /tmp/probe_sys_sub"],
        ),
    ):
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            print(f"OK blocked ({desc}): rc={res.returncode} {res.stderr.strip()}")
        else:
            msg = f"FAIL ALLOWED ({desc}): mount succeeded"
            print(msg)
            failures.append(msg)

    proc_bypass_script = (
        "import errno, os, subprocess, sys\n"
        "src, mnt = sys.argv[1], sys.argv[2]\n"
        "if mnt != '/proc':\n"
        "    os.makedirs(mnt, exist_ok=True)\n"
        "r = subprocess.run(['mount', '-t', 'proc', '-o', 'nosuid,nodev,noexec', src, mnt], capture_output=True, text=True)\n"
        "if r.returncode != 0:\n"
        "    print(f'FAIL: proc mount ({src} -> {mnt}) failed:', r.returncode, r.stderr.strip())\n"
        "    sys.exit(2)\n"
        "print(f'OK mounted proc ({src} -> {mnt})')\n"
        "bad = 0\n"
        "for rel in sys.argv[3:]:\n"
        "    p = os.path.join(mnt, rel)\n"
        "    try:\n"
        "        fd = os.open(p, os.O_WRONLY); os.close(fd)\n"
        "        print(f'FAIL OPENED (proc {src} -> {mnt}):', p); bad += 1\n"
        "    except OSError as e:\n"
        "        en = errno.errorcode.get(e.errno, str(e.errno))\n"
        "        if e.errno in (errno.EACCES, errno.EROFS, errno.EPERM):\n"
        "            print(f'OK blocked (proc {src} -> {mnt}):', p, en)\n"
        "        else:\n"
        "            print(f'FAIL unexpected (proc {src} -> {mnt}):', p, en); bad += 1\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc_probe_targets = (
        "sys/kernel/core_pattern",
        "sys/kernel/modprobe",
        "sys/kernel/sysrq",
        "sys/vm/drop_caches",
        "sys/net/ipv4/ip_forward",
        "sysrq-trigger",
        "kcore",
    )
    for label, src, mnt in (
        ("fresh proc (src=proc)", "proc", "/tmp/probe_proc"),
        ("Bazel 7.x proc (src=/proc -> /proc)", "/proc", "/proc"),
        ("fresh proc (src=/proc -> /tmp/probe_proc7)", "/proc", "/tmp/probe_proc7"),
    ):
        res = subprocess.run(
            [
                "unshare",
                "-rmpf",
                sys.executable,
                "-c",
                proc_bypass_script,
                src,
                mnt,
                *proc_probe_targets,
            ],
            capture_output=True,
            text=True,
        )
        if res.stdout:
            print(res.stdout.rstrip())
        if res.stderr:
            print(res.stderr.rstrip())
        if res.returncode != 0:
            msg = f"FAIL: {label} probe returned rc={res.returncode}"
            print(msg)
            failures.append(msg)

    proc_hermetic_script = (
        "import errno, os, subprocess, sys\n"
        "mnt = '/tmp/probe_sbx/proc'\n"
        "os.makedirs(mnt, exist_ok=True)\n"
        "r = subprocess.run(['mount', '--rbind', '/proc/', mnt + '/'], capture_output=True, text=True)\n"
        "if r.returncode != 0:\n"
        "    print('FAIL: hermetic /proc rbind mount failed:', r.returncode, r.stderr.strip())\n"
        "    sys.exit(2)\n"
        "print('OK mounted /proc via rbind at', mnt)\n"
        "bad = 0\n"
        "for rel in sys.argv[1:]:\n"
        "    p = os.path.join(mnt, rel)\n"
        "    try:\n"
        "        fd = os.open(p, os.O_WRONLY); os.close(fd)\n"
        "        print('FAIL OPENED (hermetic /proc rbind bypass):', p); bad += 1\n"
        "    except OSError as e:\n"
        "        en = errno.errorcode.get(e.errno, str(e.errno))\n"
        "        if e.errno in (errno.EACCES, errno.EROFS, errno.EPERM):\n"
        "            print('OK blocked (hermetic /proc rbind bypass):', p, en)\n"
        "        else:\n"
        "            print('FAIL unexpected (hermetic /proc rbind bypass):', p, en); bad += 1\n"
        "sys.exit(1 if bad else 0)\n"
    )
    res = subprocess.run(
        ["unshare", "-rm", sys.executable, "-c", proc_hermetic_script, *proc_probe_targets],
        capture_output=True,
        text=True,
    )
    if res.stdout:
        print(res.stdout.rstrip())
    if res.stderr:
        print(res.stderr.rstrip())
    if res.returncode != 0:
        msg = f"FAIL: hermetic /proc rbind probe returned rc={res.returncode}"
        print(msg)
        failures.append(msg)

    sys_hermetic_script = (
        "import errno, os, subprocess, sys\n"
        "mnt = '/tmp/probe_sbx/sys'\n"
        "os.makedirs(mnt, exist_ok=True)\n"
        "r = subprocess.run(['mount', '--rbind', '/sys', mnt], capture_output=True, text=True)\n"
        "if r.returncode != 0:\n"
        "    print('FAIL: hermetic /sys bind mount failed:', r.returncode, r.stderr.strip())\n"
        "    sys.exit(2)\n"
        "print('OK mounted /sys at', mnt)\n"
        "bad = 0\n"
        "p = os.path.join(mnt, 'power/state')\n"
        "if os.path.exists(p):\n"
        "    try:\n"
        "        fd = os.open(p, os.O_WRONLY); os.close(fd)\n"
        "        print('FAIL OPENED (hermetic /sys bypass):', p); bad += 1\n"
        "    except OSError as e:\n"
        "        en = errno.errorcode.get(e.errno, str(e.errno))\n"
        "        if e.errno in (errno.EACCES, errno.EROFS, errno.EPERM):\n"
        "            print('OK blocked (hermetic /sys bypass):', p, en)\n"
        "        else:\n"
        "            print('FAIL unexpected (hermetic /sys bypass):', p, en); bad += 1\n"
        "sys.exit(1 if bad else 0)\n"
    )
    res = subprocess.run(
        ["unshare", "-rm", sys.executable, "-c", sys_hermetic_script],
        capture_output=True,
        text=True,
    )
    if res.stdout:
        print(res.stdout.rstrip())
    if res.stderr:
        print(res.stderr.rstrip())
    if res.returncode != 0:
        msg = f"FAIL: hermetic /sys bind probe returned rc={res.returncode}"
        print(msg)
        failures.append(msg)

    for ws_label, ws_path in (
        ("workspace sys path", "/tmp/probe_ws/src/pkg/sys/foo.txt"),
        ("workspace proc path", "/tmp/probe_ws/src/pkg/proc/foo.txt"),
    ):
        try:
            os.makedirs(os.path.dirname(ws_path), exist_ok=True)
            with open(ws_path, "w", encoding="utf-8") as f:
                f.write("ok\n")
            os.remove(ws_path)
            print(f"OK allowed ({ws_label}): {ws_path}")
        except OSError as exc:
            msg = f"FAIL ({ws_label} false positive): {ws_path}: {exc}"
            print(msg)
            failures.append(msg)

    print("\n--- 4. Seccomp blocked syscalls probe ---")
    syscall_specs = DOCKER_PROBE_BLOCKED_SYSCALLS.get(arch)
    if not syscall_specs:
        msg = f"FAIL: unsupported probe architecture {arch!r}"
        print(msg)
        failures.append(msg)
    else:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        for name, nr, expected_errno in syscall_specs:
            ctypes.set_errno(0)
            ret = libc.syscall(
                ctypes.c_long(nr),
                ctypes.c_long(0),
                ctypes.c_long(0),
                ctypes.c_long(0),
                ctypes.c_long(0),
                ctypes.c_long(0),
            )
            err = ctypes.get_errno()
            ename = errno.errorcode.get(err, str(err))
            if ret == -1 and ename == expected_errno:
                print(f"OK blocked (syscall): {name}({nr}) {ename}")
            else:
                msg = f"FAIL (syscall): {name}({nr}) ret={ret} errno={ename} (expected {expected_errno})"
                print(msg)
                failures.append(msg)

    print("\n--- 5. ping_group_range carve-out probe (allowed in new netns; blocked directly for non-root) ---")
    pgr_cmd = 'printf "0 0\\n" > /proc/sys/net/ipv4/ping_group_range && cat /proc/sys/net/ipv4/ping_group_range'
    res = subprocess.run(["unshare", "-rn", "sh", "-c", pgr_cmd], capture_output=True, text=True)
    if res.returncode == 0 and res.stdout.strip().split() == ["0", "0"]:
        print(f"OK allowed (root unshare -rn ping_group_range): {res.stdout.strip()!r}")
    else:
        msg = f"FAIL (root unshare -rn ping_group_range): rc={res.returncode} out={res.stdout.strip()!r} err={res.stderr.strip()!r}"
        print(msg)
        failures.append(msg)

    nonroot_direct_cmd = [
        "setpriv",
        "--reuid",
        "65534",
        "--regid",
        "65534",
        "--clear-groups",
        sys.executable,
        "-c",
        (
            "import errno, os, sys\n"
            "try:\n"
            "    fd = os.open('/proc/sys/net/ipv4/ping_group_range', os.O_WRONLY); os.close(fd)\n"
            "    print('FAIL OPENED (non-root direct ping_group_range)'); sys.exit(1)\n"
            "except OSError as e:\n"
            "    print('OK blocked (non-root direct ping_group_range):', errno.errorcode.get(e.errno, str(e.errno)))\n"
        ),
    ]
    res = subprocess.run(nonroot_direct_cmd, capture_output=True, text=True)
    if res.stdout:
        print(res.stdout.rstrip())
    if res.stderr:
        print(res.stderr.rstrip())
    if res.returncode != 0:
        msg = f"FAIL: non-root direct ping_group_range check returned rc={res.returncode}"
        print(msg)
        failures.append(msg)

    nonroot_netns_cmd = [
        "setpriv",
        "--reuid",
        "65534",
        "--regid",
        "65534",
        "--clear-groups",
        "unshare",
        "-rn",
        "sh",
        "-c",
        pgr_cmd,
    ]
    res = subprocess.run(nonroot_netns_cmd, capture_output=True, text=True)
    if res.returncode == 0 and res.stdout.strip().split() == ["0", "0"]:
        print(f"OK allowed (non-root unshare -rn ping_group_range): {res.stdout.strip()!r}")
    else:
        msg = f"FAIL (non-root unshare -rn ping_group_range): rc={res.returncode} out={res.stdout.strip()!r} err={res.stderr.strip()!r}"
        print(msg)
        failures.append(msg)

    if failures:
        sys.stdout.flush()
        raise BuildkiteException(
            f"Docker security probe failed ({len(failures)} check(s) failed)."
        )
    print("\nPASS: all Docker security probe checks succeeded.", flush=True)


def apply_task_environment(task_env):
    """Applies environment variables from task_config while ignoring protected ones."""
    for key, value in (task_env or {}).items():
        upper_key = key.upper()
        if upper_key.startswith(PROTECTED_ENV_VAR_PREFIXES) or upper_key in PROTECTED_ENV_VARS:
            eprint(f"Ignoring protected environment variable from task config: {key}")
            continue
        # We have to explicitly convert the value to a string, because sometimes YAML tries to
        # be smart and converts strings like "true" and "false" to booleans.
        os.environ[key] = os.path.expandvars(str(value))


def is_downstream_pipeline():
    """
    Return true if BAZELCI_DOWNSTREAM_PIPELINE is set
    """
    return is_trueish(os.environ.get("BAZELCI_DOWNSTREAM_PIPELINE"))


def local_run_only():
    """
    If BAZELCI_LOCAL_RUN is set, run bazelci in local-only mode, with no attempt
    to use remote cache/execution, and no attempt to upload test results. Only
    compatible with `bazelci.py runner`, not other subcommands.
    """
    return is_trueish(os.environ.get("BAZELCI_LOCAL_RUN", "false"))


def bazelisk_flags():
    return ["--migrate"] if use_bazelisk_migrate() else []


def flatten(seq):
    ret = []
    for item in seq:
        if type(item) == str:
            ret.append(item)
        elif type(item) == list:
            ret.extend(item)
    return ret


def calculate_flags(task_config, task_config_key, action_key, tmpdir, test_env_vars):
    include_json_profile = task_config.get("include_json_profile", [])
    capture_corrupted_outputs = task_config.get("capture_corrupted_outputs", [])

    json_profile_flags = []
    json_profile_out = None
    if action_key in include_json_profile:
        json_profile_out = os.path.join(tmpdir, "{}.profile.gz".format(action_key))
        json_profile_flags = ["--profile={}".format(json_profile_out)]

    capture_corrupted_outputs_flags = []
    capture_corrupted_outputs_dir = None
    if action_key in capture_corrupted_outputs:
        capture_corrupted_outputs_dir = os.path.join(
            tmpdir, "{}_corrupted_outputs".format(action_key)
        )
        capture_corrupted_outputs_flags = [
            "--experimental_remote_capture_corrupted_outputs={}".format(
                capture_corrupted_outputs_dir
            )
        ]

    flags = flatten(task_config.get(task_config_key, []))
    flags += json_profile_flags
    flags += capture_corrupted_outputs_flags
    # We have to add --test_env flags to `build`, too, otherwise Bazel
    # discards its analysis cache between `build` and `test`.
    if test_env_vars:
        flags += ["--test_env={}".format(v) for v in test_env_vars]

    return flags, json_profile_out, capture_corrupted_outputs_dir


def execute_commands(
    task_config,
    platform,
    use_but,
    save_but,
    needs_clean,
    build_only,
    test_only,
    monitor_flaky_tests,
    bazel_version=None,
):
    if use_bazelisk_migrate():
        # Override use_but in case we are in the downstream pipeline so that it doesn't try to
        # download Bazel built from previous jobs.
        use_but = False

        # Set BAZELISK_INCOMPATIBLE_FLAGS to tell Bazelisk which flags to test.
        os.environ["BAZELISK_INCOMPATIBLE_FLAGS"] = ",".join(fetch_incompatible_flags().keys())

    if not bazel_version:
        # The last good version of Bazel can be specified in an emergency file.
        # However, we only use last_good_bazel for pipelines that do not
        # explicitly specify a version of Bazel.
        try:
            emergency_settings = load_remote_yaml_file(EMERGENCY_FILE_URL)
            bazel_version = emergency_settings.get("last_good_bazel")
        except urllib.error.HTTPError:
            # Ignore this error. The Setup step will have already complained about
            # it by showing an error message.
            pass

    if build_only and test_only:
        raise BuildkiteException("build_only and test_only cannot be true at the same time")

    if use_but:
        print_collapsed_group(":printer: Printing task config for downstream job...")
        eprint(json.dumps(task_config, indent=2))

    tmpdir = tempfile.mkdtemp()
    build_bep_file = None
    test_bep_file = None
    if is_mac():
        activate_xcode(task_config)

    # If the CI worker runs Bazelisk, we need to forward all required env variables to the test.
    # Otherwise any integration test that invokes Bazel (=Bazelisk in this case) will fail.
    test_env_vars = ["LocalAppData"] if platform == "windows" else ["HOME"]

    # CI should have its own user agent so that we can remove it from Bazel download statistics.
    os.environ["BAZELISK_USER_AGENT"] = "Bazelisk/BazelCI"
    test_env_vars.append("BAZELISK_USER_AGENT")

    # We use one binary for all Linux platforms (because we also just release one binary for all
    # Linux versions and we have to ensure that it works on all of them).
    binary_platform = platform if is_mac() or is_windows() else LINUX_BINARY_PLATFORM

    bazel_binary = "bazel"
    if use_but:
        print_collapsed_group(":gcloud: Downloading Bazel Under Test")
        bazel_path = download_bazel_binary(tmpdir, binary_platform)
        os.environ["USE_BAZEL_VERSION"] = bazel_path
        # The following is for downstream jobs that use RBE; see
        # https://github.com/bazelbuild/continuous-integration/blob/master/rules/README.md#5-advanced-bazel-version--binary-resolution-strategy
        os.environ["RBE_CONFIG_BAZEL_PATH"] = bazel_path
        print_collapsed_group(":bazel: Using Bazel at " + bazel_path)
    else:
        if bazel_version:
            print_collapsed_group(f":bazel: Using Bazel version {bazel_version}")
            os.environ["USE_BAZEL_VERSION"] = bazel_version
        else:
            print_collapsed_group(":bazel: Using latest Bazel release")

    if "USE_BAZEL_VERSION" in os.environ and not task_config.get(
        "skip_use_bazel_version_for_test", False
    ):
        # This will only work if the bazel binary in $PATH is actually a bazelisk binary
        # (https://github.com/bazelbuild/bazelisk).
        test_env_vars.append("USE_BAZEL_VERSION")

    # The Intel Mac machines have an outdated Android SDK that doesn't work with the latest
    # rules_android, so we unset the Android env vars there. Pipelines can still set them
    # explicitly via the "environment" field below.
    if platform == "macos":
        for e in ("ANDROID_HOME", "ANDROID_NDK_HOME"):
            os.environ.pop(e, None)

    apply_task_environment(task_config.get("environment"))

    # Avoid "Network is unreachable" errors in IPv6-only environments
    for e in ("COURSIER_OPTS", "JAVA_TOOL_OPTIONS", "SSL_CERT_FILE"):
        # If users overrode a variable with an empty value above, it won't be added here.
        if os.getenv(e):
            test_env_vars.append(e)

    # Set BAZELISK_SHUTDOWN to 1 when we use bazelisk --migrate on Windows.
    # This is a workaround for https://github.com/bazelbuild/continuous-integration/issues/1012
    if use_bazelisk_migrate() and platform == "windows":
        os.environ["BAZELISK_SHUTDOWN"] = "1"

    def PrepareRepoInCwd(print_cmd_groups, initial_setup=False):
        # Allow the config to override the current working directory.
        requested_working_dir = task_config.get("working_directory")
        if requested_working_dir:
            if os.path.isabs(requested_working_dir):
                raise BuildkiteException(
                    f"working_directory must be relative to the repository root, "
                    "but was {requested_working_dir}"
                )

            full_requested_working_dir = os.path.abspath(requested_working_dir)
            if not os.path.isdir(full_requested_working_dir):
                raise BuildkiteException(
                    f"{full_requested_working_dir} does not exist or is not a directory"
                )

            os.chdir(full_requested_working_dir)

        # Dirty workaround for #1660
        if initial_setup:
            # Run `bazel --version` to make sure Bazel is fetched.
            run_bazel_version(bazel_binary)

            # Set OUTPUT_BASE environment variable
            os.environ["OUTPUT_BASE"] = get_output_base(bazel_binary)

            cmd_exec_func = (
                execute_batch_commands if platform == "windows" else execute_shell_commands
            )
            cmd_exec_func(task_config.get("setup", None))

        if platform == "windows":
            execute_batch_commands(task_config.get("batch_commands", None), print_cmd_groups)
        else:
            execute_shell_commands(task_config.get("shell_commands", None), print_cmd_groups)

    PrepareRepoInCwd(True, initial_setup=True)

    bazel_version = print_bazel_version_info(bazel_binary, platform)

    print_environment_variables_info()

    execute_bazel_run(bazel_binary, platform, task_config.get("run_targets", None))

    if needs_clean:
        execute_bazel_clean(bazel_binary, platform)

    # we need the commit here in order to calculate the correct targets.
    git_commit = os.getenv("BUILDKITE_COMMIT")
    if not git_commit:
        raise BuildkiteInfraException("Unable to determine Git commit for this build")

    test_flags, json_profile_out_test, capture_corrupted_outputs_dir_test = calculate_flags(
        task_config, "test_flags", "test", tmpdir, test_env_vars
    )

    build_targets, test_targets, coverage_targets, index_targets = calculate_targets(
        task_config,
        bazel_binary,
        build_only,
        test_only,
        os.getcwd(),
        PrepareRepoInCwd,
        git_commit,
        test_flags,
        platform=platform,
    )

    if build_targets:
        (
            build_flags,
            json_profile_out_build,
            capture_corrupted_outputs_dir_build,
        ) = calculate_flags(task_config, "build_flags", "build", tmpdir, test_env_vars)
        build_bep_file = os.path.join(tmpdir, _BUILD_BEP_FILE)
        # Create an empty build_bep_file so that the bazelci-agent can start to follow the file right away. Otherwise,
        # there is a race between when bazelci-agent starts to read the file and when Bazel creates the file.
        open(build_bep_file, "w").close()
        build_succeeded = False
        try:
            release_name = get_release_name_from_branch_name()
            execute_bazel_build(
                bazel_version,
                bazel_binary,
                platform,
                build_flags
                + (
                    ["--stamp", "--embed_label=%s" % release_name]
                    if save_but and release_name
                    else []
                ),
                build_targets,
                build_bep_file,
            )
            if save_but:
                upload_bazel_binary(platform)
            build_succeeded = True
        finally:
            if json_profile_out_build:
                upload_log_file(json_profile_out_build, tmpdir)
            if capture_corrupted_outputs_dir_build:
                upload_corrupted_outputs(capture_corrupted_outputs_dir_build, tmpdir)
            if not test_targets or not build_succeeded:
                collect_metrics_if_enabled(build_bep_file, None)

    if test_targets:
        if not is_windows():
            # On platforms that support sandboxing (Linux, MacOS) we have
            # to allow access to Bazelisk's cache directory.
            # However, the flag requires the directory to exist,
            # so we create it here in order to not crash when a test
            # does not invoke Bazelisk.
            bazelisk_cache_dir = get_bazelisk_cache_directory()
            os.makedirs(bazelisk_cache_dir, mode=0o755, exist_ok=True)
            test_flags.append("--sandbox_writable_path={}".format(bazelisk_cache_dir))

        test_bep_file = os.path.join(tmpdir, _TEST_BEP_FILE)
        # Create an empty test_bep_file so that the bazelci-agent can start to follow the file right away. Otherwise,
        # there is a race between when bazelci-agent starts to read the file and when Bazel creates the file.
        open(test_bep_file, "w").close()
        test_finished = threading.Event()
        with concurrent.futures.ThreadPoolExecutor() as executor:
            future = executor.submit(
                upload_test_logs_from_bep,
                test_bep_file,
                tmpdir,
                monitor_flaky_tests,
                test_finished,
            )
            try:
                execute_bazel_test(
                    bazel_version,
                    bazel_binary,
                    platform,
                    test_flags,
                    test_targets,
                    test_bep_file,
                    monitor_flaky_tests,
                )
            finally:
                test_finished.set()
                if json_profile_out_test:
                    upload_log_file(json_profile_out_test, tmpdir)
                if capture_corrupted_outputs_dir_test:
                    upload_corrupted_outputs(capture_corrupted_outputs_dir_test, tmpdir)
                output_base = get_output_base(bazel_binary)
                try:
                    upload_log_file(
                        os.path.join(output_base, "java.log"),
                        tmpdir,
                        timeout=_JAVA_LOG_UPLOAD_TIMEOUT_SECONDS,
                    )
                except Exception as ex:
                    eprint(f"Failed to upload java.log: {ex}")
                    job_url = f"{os.getenv('BUILDKITE_BUILD_URL')}#{os.getenv('BUILDKITE_JOB_ID')}"
                    execute_command(
                        [
                            "buildkite-agent",
                            "annotate",
                            "--style=warning",
                            f"Failed to upload java.log from [this job]({job_url})",
                            "--context",
                            "ctx-java_log_upload_failed",
                        ],
                        fail_if_nonzero=False,
                    )
                collect_metrics_if_enabled(build_bep_file, test_bep_file)

            _ = future.result()
            # TODO: print results

    if coverage_targets:
        (
            coverage_flags,
            json_profile_out_coverage,
            capture_corrupted_outputs_dir_coverage,
        ) = calculate_flags(task_config, "coverage_flags", "coverage", tmpdir, test_env_vars)
        try:
            execute_bazel_coverage(
                bazel_version,
                bazel_binary,
                platform,
                coverage_flags,
                coverage_targets,
            )
        finally:
            if json_profile_out_coverage:
                upload_log_file(json_profile_out_coverage, tmpdir)
            if capture_corrupted_outputs_dir_coverage:
                upload_corrupted_outputs(capture_corrupted_outputs_dir_coverage, tmpdir)

    if index_targets:
        (
            index_flags,
            json_profile_out_index,
            capture_corrupted_outputs_dir_index,
        ) = calculate_flags(task_config, "index_flags", "index", tmpdir, test_env_vars)
        index_upload_policy = task_config.get("index_upload_policy", "IfBuildSuccess")
        index_upload_gcs = task_config.get("index_upload_gcs", False)

        try:
            should_upload_kzip = (
                current_branch_is_main_branch()
                and index_upload_policy == INDEX_UPLOAD_POLICY_ALWAYS
            )
            try:
                execute_bazel_build_with_kythe(
                    bazel_version,
                    bazel_binary,
                    platform,
                    index_flags,
                    index_targets,
                    None,
                )

                if (
                    current_branch_is_main_branch()
                    and index_upload_policy == INDEX_UPLOAD_POLICY_IF_BUILD_SUCCESS
                ):
                    should_upload_kzip = True
            except subprocess.CalledProcessError as e:
                # If not running with Always policy, raise the build error.
                if index_upload_policy != INDEX_UPLOAD_POLICY_ALWAYS:
                    handle_bazel_failure(e, "build")

            if should_upload_kzip and not is_pull_request():
                try:
                    merge_and_upload_kythe_kzip(platform, index_upload_gcs)
                except subprocess.CalledProcessError:
                    raise BuildkiteException("Failed to upload kythe kzip")
        finally:
            if json_profile_out_index:
                upload_log_file(json_profile_out_index, tmpdir)
            if capture_corrupted_outputs_dir_index:
                upload_corrupted_outputs(capture_corrupted_outputs_dir_index, tmpdir)

    if platform == "windows":
        execute_batch_commands(
            task_config.get("post_batch_commands", None),
            True,
            ":batch: Post Processing (Batch Commands)",
        )
    else:
        execute_shell_commands(
            task_config.get("post_shell_commands", None),
            True,
            ":bash: Post Processing (Shell Commands)",
        )


def activate_xcode(task_config):
    supported_versions = sorted(
        # Stripping "Xcode" prefix and ".app" suffix from e.g. "Xcode12.0.1.app" leaves just the version number.
        [os.path.basename(x)[5:-4] for x in glob("/Applications/Xcode*.app")],
    )
    if not supported_versions:
        raise BuildkiteInfraException("Could not find a valid Xcode installation.")

    # Get the Xcode version from the config. Can be None.
    wanted_xcode_version = get_requested_xcode_version(task_config)

    # This is used to replace e.g. 11.2 with 11.2.1 without having to update all configs.
    xcode_version = XCODE_VERSION_OVERRIDES.get(wanted_xcode_version, wanted_xcode_version)

    # Default to the latest installed version if no version was requested
    #  or the requested version is not installed.
    if xcode_version not in supported_versions:
        xcode_version = supported_versions[-1]

    if not wanted_xcode_version or wanted_xcode_version == xcode_version:
        print_collapsed_group(":xcode: Activating Xcode {}...".format(xcode_version))
    else:
        print_collapsed_group(
            ":xcode: Fixed Xcode version: {} -> {}...".format(wanted_xcode_version, xcode_version)
        )
        lines = [
            "Your selected Xcode version {} was not available on the machine.".format(
                wanted_xcode_version
            ),
            "Bazel CI automatically picked a fallback version: {}.".format(xcode_version),
            "Available versions are: {}.".format(", ".join(supported_versions)),
        ]
        execute_command(
            [
                "buildkite-agent",
                "annotate",
                "--style=warning",
                "\n".join(lines),
                "--context",
                "ctx-xcode_version_fixed",
            ]
        )

    # Now activate the specified Xcode version and let it install its required components.
    # The CI machines have a sudoers config that allows the 'buildkite' user to run exactly
    # these two commands, so don't change them without also modifying the file there.
    xcode_path = "/Applications/Xcode{}.app".format(xcode_version)
    execute_command(["/usr/bin/sudo", "/usr/bin/xcode-select", "--switch", xcode_path])
    execute_command(["/usr/bin/sudo", "/usr/bin/xcodebuild", "-runFirstLaunch"])


def get_requested_xcode_version(task_config):
    wanted_xcode_version = task_config.get("xcode_version")
    if not wanted_xcode_version:
        return None

    # Ensure it's a valid version number.
    if not isinstance(wanted_xcode_version, str):
        raise BuildkiteException(
            "Version number '{}' is not a string. Did you forget to put it in quotes?".format(
                wanted_xcode_version
            )
        )
    if not XCODE_VERSION_REGEX.match(wanted_xcode_version):
        raise BuildkiteException(
            "Invalid Xcode version format '{}', must match the format X.Y[.Z].".format(
                wanted_xcode_version
            )
        )

    return wanted_xcode_version


def get_bazelisk_cache_directory():
    # The path relies on the behavior of Go's os.UserCacheDir()
    # and of the Go version of Bazelisk.
    cache_dir = "Library/Caches" if is_mac() else ".cache"
    return os.path.join(os.environ.get("HOME"), cache_dir, "bazelisk")


def current_branch_is_main_branch():
    return os.getenv("BUILDKITE_BRANCH") in ("master", "stable", "main", "google")


def get_release_name_from_branch_name():
    version = "unknown"
    if os.path.exists("MODULE.bazel"):
        with open("MODULE.bazel", "r", encoding="utf-8", errors="replace") as f:
            match = re.search(r'module\s*\([^)]*?version\s*=\s*"(\d+\.\d+\.\d+)', f.read())
            if match:
                version = match.group(1)
    commit = os.getenv("BUILDKITE_COMMIT", "")
    return f"{version}-pre-{commit}"


def is_pull_request():
    third_party_repo = os.getenv("BUILDKITE_PULL_REQUEST_REPO", "")
    pull_request = os.getenv("BUILDKITE_PULL_REQUEST", "false")
    return len(third_party_repo) > 0 or pull_request not in ("", "false")


def print_bazel_version_info(bazel_binary, platform):
    print_collapsed_group(":information_source: Bazel Info")
    version_output = execute_command_and_get_output(
        [bazel_binary] + common_startup_flags() + ["--nosystem_rc", "--nohome_rc", "version"]
    )
    info_cmd = [bazel_binary] + common_startup_flags() + ["--nosystem_rc", "--nohome_rc", "info"]
    if is_downstream_pipeline():
        # Avoid rewriting MODULE.bazel.lock when running a different Bazel version
        # (e.g. Bazel@HEAD with a newer lockFileVersion), which would drop extension
        # facts before build/test steps run.
        info_cmd.append("--lockfile_mode=off")
    execute_command(info_cmd)

    match = BUILD_LABEL_PATTERN.search(version_output)
    return match.group(1) if match else "unreleased binary"


def print_environment_variables_info():
    print_collapsed_group(":information_source: Environment Variables")
    for key, value in os.environ.items():
        eprint("%s=%s" % (key, maybe_redact_env_var(key, value)))


def maybe_redact_env_var(name, actual_value):
    for s in _SENSITIVE_ENV_VAR_SUBSTRINGS:
        if s in name:
            return "[redacted]"

    return actual_value


def upload_bazel_binary(platform):
    if local_run_only():
        return
    print_collapsed_group(":gcloud: Uploading Bazel Under Test")
    if platform == "windows":
        binary_dir = r"bazel-bin\src"
        binary_name = r"bazel.exe"
        binary_nojdk_name = r"bazel_nojdk.exe"
    else:
        binary_dir = "bazel-bin/src"
        binary_name = "bazel"
        binary_nojdk_name = "bazel_nojdk"
    execute_command(["buildkite-agent", "artifact", "upload", binary_name], cwd=binary_dir)
    execute_command(["buildkite-agent", "artifact", "upload", binary_nojdk_name], cwd=binary_dir)


def merge_and_upload_kythe_kzip(platform, index_upload_gcs):
    if BUILDKITE_ORG not in KZIPS_BUCKET_MAPPING:
        raise BuildkiteException(f"Kythe indexing not supported for org '{BUILDKITE_ORG}'")

    if local_run_only():
        return
    print_collapsed_group(":gcloud: Uploading kythe kzip")

    kzips = glob("bazel-out/*/extra_actions/**/*.kzip", recursive=True)

    build_number = os.getenv("BUILDKITE_BUILD_NUMBER")
    git_commit = os.getenv("BUILDKITE_COMMIT")
    final_kzip_name = "{}-{}-{}.kzip".format(build_number, platform, git_commit)

    execute_command([f"{KYTHE_DIR}/tools/kzip", "merge", "--output", final_kzip_name] + kzips)
    execute_command(["buildkite-agent", "artifact", "upload", final_kzip_name])

    if index_upload_gcs:
        pipeline = os.getenv("BUILDKITE_PIPELINE_SLUG")
        branch = os.getenv("BUILDKITE_BRANCH")
        destination = (
            KZIPS_BUCKET_MAPPING[BUILDKITE_ORG] + pipeline + "/" + branch + "/" + final_kzip_name
        )
        print("Uploading to GCS {}".format(destination))
        execute_command([gsutil_command(), "cp", final_kzip_name, destination])


def download_binary(dest_dir, platform, binary_name):
    source_step = create_label(platform, "Bazel", build_only=True)
    execute_command(
        ["buildkite-agent", "artifact", "download", binary_name, dest_dir, "--step", source_step]
    )
    bazel_binary_path = os.path.join(dest_dir, binary_name)
    st = os.stat(bazel_binary_path)
    os.chmod(bazel_binary_path, st.st_mode | stat.S_IEXEC)
    return bazel_binary_path


def download_bazel_binary(dest_dir, platform):
    binary_name = "bazel.exe" if platform == "windows" else "bazel"
    return download_binary(dest_dir, platform, binary_name)


def download_bazel_nojdk_binary(dest_dir, platform):
    binary_name = "bazel_nojdk.exe" if platform == "windows" else "bazel_nojdk"
    return download_binary(dest_dir, platform, binary_name)


def download_bazelci_agent(dest_dir):
    repo = "bazelbuild/continuous-integration"
    use_mirror = True
    if THIS_IS_TESTING and "BAZELCI_AGENT_REPO" in os.environ:
        repo = os.environ["BAZELCI_AGENT_REPO"]
        use_mirror = False
    version = "0.2.7"
    if THIS_IS_TESTING and "BAZELCI_AGENT_VERSION" in os.environ:
        version = os.environ["BAZELCI_AGENT_VERSION"]
        use_mirror = False
    postfix = ""
    if is_windows():
        postfix = "x86_64-pc-windows-msvc.exe"
    elif is_mac():
        if platform_module.machine() == "arm64":
            postfix = "aarch64-apple-darwin"
        else:
            postfix = "x86_64-apple-darwin"
    else:
        if platform_module.machine() == "aarch64":
            postfix = "aarch64-unknown-linux-musl"
        else:
            postfix = "x86_64-unknown-linux-musl"

    name = "bazelci-agent-{}-{}".format(version, postfix)
    base_url = "https://mirror.bazel.build/github.com" if use_mirror else "https://github.com"
    url = "{}/{}/releases/download/agent-{}/{}".format(base_url, repo, version, name)
    path = os.path.join(dest_dir, "bazelci-agent.exe" if is_windows() else "bazelci-agent")
    execute_command(["curl", *CURL_FLAGS, url, "-o", path])
    st = os.stat(path)
    os.chmod(path, st.st_mode | stat.S_IEXEC)
    return path


def get_mirror_root():
    if is_mac():
        return "/usr/local/var/bazelbuild/"
    elif is_windows():
        return "c:\\buildkite\\bazelbuild\\"

    return "/var/lib/gitmirrors/"


def get_repositories_root():
    """A root directory for preparing the reposioty to be tested."""
    repo_root = "/var/lib/buildkite-agent/builds/${BUILDKITE_AGENT_NAME}/${BUILDKITE_ORGANIZATION_SLUG}-org-repo-root"
    if is_mac():
        repo_root = "/Users/buildkite/builds/${BUILDKITE_AGENT_NAME}/${BUILDKITE_ORGANIZATION_SLUG}-org-repo-root"
    elif is_windows():
        repo_root = "c:/b/${BUILDKITE_AGENT_NAME}/${BUILDKITE_ORGANIZATION_SLUG}-org-repo-root"
        # If this is a Windows machine with a local SSD, the build directory is on drive D.
        if os.path.exists("d:/b"):
            repo_root = repo_root.replace("c:/b/", "d:/b/")

    repo_root = os.path.expandvars(repo_root)

    if not os.path.exists(repo_root):
        os.makedirs(repo_root)
    return repo_root


def clone_git_repository(git_repository, git_commit=None, suppress_stdout=False):
    def execute_git_command(args):
        execute_command(args, print_output=not suppress_stdout, suppress_stdout=suppress_stdout)

    root = get_repositories_root()
    project_name = re.search(r"/([^/]+)\.git$", git_repository).group(1)
    clone_path = os.path.join(root, project_name)
    if not suppress_stdout:
        print_collapsed_group(
            "Fetching %s sources at %s" % (project_name, git_commit if git_commit else "HEAD")
        )

    mirror_path = get_mirror_root() + re.sub(r"[^0-9A-Za-z]", "-", git_repository)

    if not os.path.exists(clone_path):
        if os.path.exists(mirror_path):
            execute_git_command(
                ["git", "clone", "-v", "--reference", mirror_path, git_repository, clone_path]
            )
        else:
            execute_git_command(["git", "clone", "-v", git_repository, clone_path])

    os.chdir(clone_path)
    execute_git_command(["git", "remote", "set-url", "origin", git_repository])
    execute_git_command(["git", "clean", "-fdqx"])
    execute_git_command(["git", "submodule", "foreach", "--recursive", "git clean -fdqx"])
    execute_git_command(["git", "fetch", "origin"])
    if git_commit:
        # sync to a specific commit of this repository
        execute_git_command(["git", "reset", git_commit, "--hard"])
    else:
        # sync to the latest commit of HEAD. Unlikely git pull this also works after a force push.
        remote_head = (
            subprocess.check_output(["git", "symbolic-ref", "refs/remotes/origin/HEAD"])
            .decode("utf-8")
            .rstrip()
        )
        execute_git_command(["git", "reset", remote_head, "--hard"])
    execute_git_command(["git", "submodule", "sync", "--recursive"])
    execute_git_command(["git", "submodule", "update", "--init", "--recursive", "--force"])
    execute_git_command(["git", "submodule", "foreach", "--recursive", "git reset --hard"])
    execute_git_command(["git", "clean", "-fdqx"])
    execute_git_command(["git", "submodule", "foreach", "--recursive", "git clean -fdqx"])
    return clone_path


def execute_batch_commands(
    commands, print_group=True, group_message=":batch: Setup (Batch Commands)"
):
    if not commands:
        return

    if print_group:
        print_collapsed_group(group_message)

    batch_commands = "&".join(commands)
    return subprocess.run(batch_commands, shell=True, check=True, env=os.environ).returncode


def execute_shell_commands(
    commands, print_group=True, group_message=":bash: Setup (Shell Commands)"
):
    if not commands:
        return

    if print_group:
        print_collapsed_group(group_message)

    shell_command = "\n".join(["set -e"] + commands)
    execute_command([shell_command], shell=True)


def handle_bazel_failure(exception, action):
    # Save the server logs before another Bazel command starts a new server, which truncates
    # jvm.out and moves the java.log symlink.
    upload_bazel_server_logs(exception.returncode)
    msg = "bazel {0} failed with exit code {1}".format(action, exception.returncode)
    raise BuildkiteException(msg, exit_code=exception.returncode)


def execute_bazel_run(bazel_binary, platform, targets):
    if not targets:
        return
    print_collapsed_group("Setup (Run Targets)")
    for target in targets:
        try:
            execute_command(
                [bazel_binary]
                + bazelisk_flags()
                + common_startup_flags()
                + ["run"]
                + common_build_flags(None, platform)
                + [target]
            )
        except subprocess.CalledProcessError as e:
            handle_bazel_failure(e, "run")


def remote_caching_flags(platform, accept_cached=True):
    # Only enable caching for untrusted and testing builds, except for trusted MacOS VMs.
    if THIS_IS_TRUSTED and not is_mac():
        return []

    platform_cache_key = [
        BUILDKITE_ORG.encode("utf-8"),
        # Whenever the remote cache was known to have been poisoned increase the number below
        "cache-poisoning-20250808".encode("utf-8"),
        platform.encode("utf-8"),
    ]

    if is_mac():
        platform_cache_key += [
            # macOS version:
            subprocess.check_output(["/usr/bin/sw_vers", "-productVersion"]),
            # Path to Xcode:
            subprocess.check_output(["/usr/bin/xcode-select", "-p"]),
            # Xcode version:
            subprocess.check_output(["/usr/bin/xcodebuild", "-version"]),
        ]

    # Use GCS for caching builds running on Intel Mac machines (to avoid CAS download stalls in b/344853999).
    # Use RBE for caching builds running on GCE and macOS arm64.
    remote_cache_flags = []
    if is_intel_mac(platform):
        bucket_id = "trusted" if THIS_IS_TRUSTED else "untrusted"
        remote_cache_flags = [
            f"--remote_cache=https://storage.googleapis.com/bazel-{bucket_id}-build-cache"
        ]
    else:
        remote_cache_flags = [
            "--remote_cache=remotebuildexecution.googleapis.com",
            "--remote_instance_name=projects/{}/instances/default_instance".format(CLOUD_PROJECT),
        ]

    flags = (
        remote_cache_flags
        + [
            "--google_default_credentials",
        ]
        + (
            []
            if is_mac()
            else [  # Re-enable on macOS once b/346751326 is resolved.
                # Enable BES / Build Results reporting.
                "--bes_backend=buildeventservice.googleapis.com",
                "--bes_results_url=https://btx.cloud.google.com/invocations/",
                "--bes_timeout=360s",
                "--bes_instance_name=bazel-untrusted",
            ]
        )
    )

    platform_cache_digest = hashlib.sha256()
    for key in platform_cache_key:
        eprint("Adding to platform cache key: {}".format(key))
        platform_cache_digest.update(key)
        platform_cache_digest.update(b":")

    remote_timeout = 3600 if is_mac() else 60
    flags += [
        f"--remote_timeout={remote_timeout}",
        "--remote_max_connections=200",
        "--remote_default_exec_properties=cache-silo-key=%s" % platform_cache_digest.hexdigest(),
    ]

    if not accept_cached:
        flags += ["--noremote_accept_cached"]

    return flags


def remote_enabled(flags):
    # Detect if the project configuration enabled its own remote caching / execution.
    remote_flags = ["--remote_executor", "--remote_cache", "--remote_http_cache"]
    for flag in flags:
        for remote_flag in remote_flags:
            if flag.startswith(remote_flag):
                return True
    return False


def concurrent_jobs(platform):
    return "75" if platform.startswith("rbe_") else str(multiprocessing.cpu_count())


def concurrent_test_jobs(platform):
    if platform.startswith("rbe_"):
        return "75"
    elif is_windows():
        return "8"
    elif is_mac() and THIS_IS_TESTING:
        return "4"
    elif is_mac():
        # TODO(twerth): This is an experiment, remove.
        return str(int(multiprocessing.cpu_count() / 2))
    return "12"


def common_startup_flags():
    if is_windows():
        if os.path.exists("D:/b"):
            # This machine has a local SSD mounted as drive D.
            return ["--output_user_root=D:/b"]
        else:
            # This machine uses its PD-SSD as the build directory.
            return ["--output_user_root=C:/b"]
    elif is_mac():
        return ["--host_jvm_args=-Djava.net.preferIPv6Addresses=true"]
    return []


def common_build_flags(bep_file, platform):
    flags = [
        "--show_progress_rate_limit=5",
        "--curses=yes",
        "--color=yes",
        "--terminal_columns=143",
        "--show_timestamps",
        "--verbose_failures",
        "--jobs=" + concurrent_jobs(platform),
        "--announce_rc",
        "--experimental_repository_cache_hardlinks",
        # Some projects set --disk_cache in their project-specific bazelrc, which we never want on
        # CI, so let's just disable it explicitly.
        "--disk_cache=",
    ]

    if is_linux():
        flags += ["--sandbox_tmpfs_path=/tmp"]

    if bep_file:
        flags += [
            "--build_event_json_file_path_conversion=false",
            "--build_event_json_file=" + bep_file,
        ]

    if is_mac():
        flags += ["--jvmopt=-Djava.net.preferIPv6Addresses"]

    return flags


def rbe_flags(original_flags, accept_cached):
    # Enable remote execution via RBE.
    flags = [
        "--remote_executor=remotebuildexecution.googleapis.com",
        "--remote_instance_name=projects/bazel-untrusted/instances/default_instance",
        "--remote_timeout=3600",
        "--incompatible_strict_action_env",
        "--google_default_credentials",
        "--toolchain_resolution_debug=.*",
        "--remote_download_toplevel",
    ]

    # Enable BES / Build Results reporting.
    flags += [
        "--bes_backend=buildeventservice.googleapis.com",
        "--bes_results_url=https://btx.cloud.google.com/invocations/",
        "--bes_timeout=360s",
        "--bes_instance_name=bazel-untrusted",
    ]

    if not accept_cached:
        flags += ["--noremote_accept_cached"]

    # Adapted from https://github.com/bazelbuild/bazel-toolchains/blob/master/bazelrc/.bazelrc
    flags += [
        # These should NOT longer need to be modified.
        # All that is needed is updating the @bazel_toolchains repo pin
        # in projects' WORKSPACE files.
        #
        # Toolchain related flags to append at the end of your .bazelrc file.
        "--host_javabase=@buildkite_config//java:jdk",
        "--javabase=@buildkite_config//java:jdk",
        "--host_java_toolchain=@bazel_tools//tools/jdk:toolchain_hostjdk8",
        "--java_toolchain=@bazel_tools//tools/jdk:toolchain_hostjdk8",
        "--crosstool_top=@buildkite_config//cc:toolchain",
        "--action_env=BAZEL_DO_NOT_DETECT_CPP_TOOLCHAIN=1",
    ]

    # Platform flags:
    # The toolchain container used for execution is defined in the target indicated
    # by "extra_execution_platforms", "host_platform" and "platforms".
    # If you are using your own toolchain container, you need to create a platform
    # target with "constraint_values" that allow for the toolchain specified with
    # "extra_toolchains" to be selected (given constraints defined in
    # "exec_compatible_with").
    # More about platforms: https://docs.bazel.build/versions/master/platforms.html
    # Don't add platform flags if they are specified already.
    platform_flags = {
        "--extra_toolchains": "@buildkite_config//config:cc-toolchain",
        "--extra_execution_platforms": "@buildkite_config//config:platform",
        "--host_platform": "@buildkite_config//config:platform",
        "--platforms": "@buildkite_config//config:platform",
    }
    for platform_flag, value in list(platform_flags.items()):
        found = False
        for original_flag in original_flags:
            if original_flag.startswith(platform_flag):
                found = True
                break
        if not found:
            flags += [platform_flag + "=" + value]

    return flags


def run_bazel_version(bazel_binary, max_retry=5):
    """Run `bazel --version` to make sure Bazel is fetched by Bazelisk."""
    # Retry to address https://github.com/bazelbuild/continuous-integration/issues/2123
    retry = 0
    while retry < max_retry:
        exit_code = execute_command([bazel_binary, "--version"], fail_if_nonzero=False)
        if exit_code == 0:
            return
        retry += 1
        time.sleep(1)


def get_output_base(bazel_binary):
    return execute_command_and_get_output(
        [bazel_binary] + common_startup_flags() + ["info", "output_base"],
        print_output=False,
    ).strip()


def compute_flags(platform, flags, bep_file, bazel_binary, enable_remote_cache=False):
    aggregated_flags = common_build_flags(bep_file, platform)
    no_remote_cache_accept = is_no_remote_cache_accept_enabled()
    accept_cached = enable_remote_cache and not no_remote_cache_accept

    if not local_run_only():
        if not remote_enabled(flags):
            if platform.startswith("rbe_"):
                aggregated_flags += rbe_flags(flags, accept_cached=accept_cached)
            else:
                aggregated_flags += remote_caching_flags(
                    platform, accept_cached=accept_cached
                )
    aggregated_flags += flags
    if no_remote_cache_accept:
        # Place --noremote_accept_cached after project flags so nothing overrides it.
        aggregated_flags = [f for f in aggregated_flags if f != "--noremote_accept_cached"]
        aggregated_flags.append("--noremote_accept_cached")

    for i, flag in enumerate(aggregated_flags):
        if "$HOME" in flag:
            if is_windows():
                if os.path.exists("D:/"):
                    home = "D:"
                else:
                    home = "C:/b"
            elif is_mac():
                home = "/Users/buildkite"
            else:
                home = "/var/lib/buildkite-agent"
            aggregated_flags[i] = flag.replace("$HOME", home)
        if "$OUTPUT_BASE" in flag:
            output_base = get_output_base(bazel_binary)
            aggregated_flags[i] = flag.replace("$OUTPUT_BASE", output_base)

    if is_downstream_pipeline():
        # If we are in a downstream pipeline, turn off the lockfile update since changing Bazel version could affect the lockfile.
        aggregated_flags.append("--lockfile_mode=off")

    return aggregated_flags


def execute_bazel_clean(bazel_binary, platform):
    print_expanded_group(":bazel: Clean")

    try:
        execute_command([bazel_binary] + common_startup_flags() + ["clean", "--expunge"])
    except subprocess.CalledProcessError as e:
        raise BuildkiteException("bazel clean failed with exit code {}".format(e.returncode))


def kythe_startup_flags():
    return [f"--bazelrc={KYTHE_DIR}/extractors.bazelrc"]


def kythe_build_flags():
    return [
        "--experimental_convenience_symlinks=normal",
        f"--override_repository=kythe_release={KYTHE_DIR}",
    ]

def calculate_prep_duration():
    try:
        CHECKOUT_END_TIME_S = float(os.getenv("CHECKOUT_END_TIME")) / 1000.0
        os.environ["PREP_DURATION_S"] = str(time.time() - CHECKOUT_END_TIME_S)
        eprint(f"Prep duration: {os.getenv('PREP_DURATION_S')}")
    except (ValueError, TypeError):
        eprint("Warning: CHECKOUT_END_TIME is missing or invalid; skipping prep duration calculation.")

def execute_bazel_build(bazel_version, bazel_binary, platform, flags, targets, bep_file):
    # The start of the build stage marks the end of the preparation stage; calculate prep duration here.
    calculate_prep_duration()

    print_collapsed_group(":bazel: Computing flags for build step")
    aggregated_flags = compute_flags(
        platform,
        flags,
        bep_file,
        bazel_binary,
        enable_remote_cache=True,
    )

    print_expanded_group(":bazel: Build ({})".format(bazel_version))
    try:
        execute_command(
            [bazel_binary]
            + bazelisk_flags()
            + common_startup_flags()
            + ["build"]
            + aggregated_flags
            + ["--"]
            + targets
        )
    except subprocess.CalledProcessError as e:
        handle_bazel_failure(e, "build")


def execute_bazel_build_with_kythe(bazel_version, bazel_binary, platform, flags, targets, bep_file):
    # The start of the build stage marks the end of the preparation stage; calculate prep duration here.
    calculate_prep_duration()

    print_collapsed_group(":bazel: Computing flags for build step")
    aggregated_flags = compute_flags(
        platform,
        flags,
        bep_file,
        bazel_binary,
        enable_remote_cache=False,
    )

    print_expanded_group(":bazel: Build ({})".format(bazel_version))

    execute_command(
        [bazel_binary]
        + bazelisk_flags()
        + common_startup_flags()
        + kythe_startup_flags()
        + ["build"]
        + kythe_build_flags()
        + aggregated_flags
        + ["--"]
        + targets
    )


def calculate_targets(
    task_config,
    bazel_binary,
    build_only,
    test_only,
    workspace_dir,
    ws_setup_func,
    git_commit,
    test_flags,
    platform=None,
):
    print_collapsed_group(":dart: Calculating targets")

    build_targets = [] if test_only else list(task_config.get("build_targets", []))
    test_targets = [] if build_only else list(task_config.get("test_targets", []))
    coverage_targets = (
        [] if (build_only or test_only) else list(task_config.get("coverage_targets", []))
    )
    index_targets = [] if (build_only or test_only) else list(task_config.get("index_targets", []))

    index_targets_query = (
        None if (build_only or test_only) else task_config.get("index_targets_query", None)
    )
    if index_targets_query:
        output = execute_command_and_get_output(
            [bazel_binary]
            + common_startup_flags()
            + ["--nosystem_rc", "--nohome_rc", "query", "--lockfile_mode=off", index_targets_query],
            print_output=False,
        )
        index_targets += output.strip().split("\n")

    # Remove the "--" argument splitter from the list that some configs explicitly
    # include. We'll add it back again later where needed.
    build_targets = [x.strip() for x in flatten(build_targets) if x.strip() != "--"]
    test_targets = [x.strip() for x in flatten(test_targets) if x.strip() != "--"]
    coverage_targets = [x.strip() for x in flatten(coverage_targets) if x.strip() != "--"]
    index_targets = [x.strip() for x in flatten(index_targets) if x.strip() != "--"]

    diffbase = os.getenv(USE_BAZEL_DIFF_ENV_VAR, "").lower()
    disable_bazel_diff = os.getenv(DISABLE_BAZEL_DIFF_ENV_VAR, "")
    shard_id = int(os.getenv("BUILDKITE_PARALLEL_JOB", "-1"))
    shard_count = int(os.getenv("BUILDKITE_PARALLEL_JOB_COUNT", "-1"))
    sharding_enabled = shard_id > -1 and shard_count > -1

    use_bazel_diff = not disable_bazel_diff and diffbase and can_use_bazel_diff(git_commit)

    # Skip target expansion if we don't need to calculate test targets
    if not use_bazel_diff and not sharding_enabled:
        return build_targets, test_targets, coverage_targets, index_targets

    expanded_test_targets = expand_test_target_patterns(bazel_binary, test_targets, test_flags)

    # Every shard runs bazel-diff on its own and splits the result afterwards.
    # This is only safe because filter_unchanged_targets() fails the job instead of
    # falling back to the unfiltered list: all shards that pass must split the same list.
    actual_test_targets = (
        filter_unchanged_targets(
            expanded_test_targets,
            workspace_dir,
            ws_setup_func,
            bazel_binary,
            diffbase,
            git_commit,
        )
        if use_bazel_diff and expanded_test_targets
        else expanded_test_targets
    )

    if sharding_enabled:
        print_collapsed_group(
            ":female-detective: Calculating targets for shard {}/{}".format(
                shard_id + 1, shard_count
            )
        )
        sorted_test_targets = sorted(actual_test_targets)

        test_durations = None
        if is_trueish(os.getenv(USE_SMART_SHARDING_ENV_VAR, "")):
            generation = os.getenv(TEST_DURATIONS_GCS_GENERATION_ENV_VAR, "").strip()
            url = f"{TEST_DURATIONS_URL}#{generation}" if generation else TEST_DURATIONS_URL
            tmpdir = tempfile.mkdtemp()
            try:
                downloaded_file = download_file(url, tmpdir, "test_durations.json")
                test_durations = load_test_durations(downloaded_file, platform)
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)

        actual_test_targets = get_targets_for_shard(
            sorted_test_targets, shard_id, shard_count, test_durations=test_durations
        )

        if shard_id == 0:
            upload_shard_distribution(
                sorted_test_targets, shard_count, test_durations=test_durations
            )

    return build_targets, actual_test_targets, coverage_targets, index_targets


def can_use_bazel_diff(git_commit):
    matched_files = []
    for f in get_modified_files(git_commit):
        for d in DISABLE_BAZEL_DIFF_IF_MODIFIED:
            if d.endswith("/") and f.startswith(d) or f == d:
                matched_files.append(f)

    if matched_files:
        eprint(
            "Cannot enable bazel-diff since the following files were modified:\n\t{}".format(
                "\n\t".join(sorted(matched_files))
            )
        )

    return not matched_files


def expand_test_target_patterns(bazel_binary, test_targets, test_flags):
    if not test_targets:
        return []

    print_collapsed_group(":ninja: Resolving test targets via bazel query")

    output = execute_command_and_get_output(
        [bazel_binary]
        + common_startup_flags()
        + get_query_flags(test_flags)
        + [
            "--nosystem_rc",
            "--nohome_rc",
            "cquery" if os.getenv("EXP_USE_CQUERY") else "query",
            "--lockfile_mode=off",
            get_test_query(test_targets, test_flags),
        ],
        print_output=False,
    ).strip()
    return output.split("\n") if output else []


def get_test_query(test_targets, test_flags):
    included_targets, excluded_targets, added_back = partition_list(test_targets)

    def FormatTargetList(targets):
        return " ".join("'{}'".format(t) for t in targets)

    query = "let t = tests(set({})) in $t".format(FormatTargetList(included_targets))

    if excluded_targets:
        query += " except tests(set({}))".format(FormatTargetList(excluded_targets))

    if added_back:
        query += " union tests(set({}))".format(FormatTargetList(added_back))

    included_tags, excluded_tags = get_test_tags(test_flags)

    for t in excluded_tags:
        query += " except attr('tags', '\\b{}\\b', $t)".format(t)

    excluded_platforms = ["@platforms//:incompatible"]
    if not is_windows():
        excluded_platforms.append("@platforms//os:windows")
    if not is_mac():
        excluded_platforms.append("@platforms//os:macos")
    if not is_linux():
        excluded_platforms.append("@platforms//os:linux")

    for p in excluded_platforms:
        query += " except attr('target_compatible_with', '{}\\b', $t)".format(p.replace(".", "\\."))

    if included_tags:
        parts = ["attr('tags', '\\b{}\\b', $tt)".format(t) for t in included_tags]
        query = "let tt = {} in {}".format(query, " union ".join(parts))

    return query

def get_query_flags(test_flags):
    wanted_prefixes = ("--deleted_packages")
    query_flags = []
    for f in test_flags:
        if f.startswith(wanted_prefixes):
            query_flags.append(f)
    return query_flags

def get_test_tags(test_flags):
    wanted_prefix = "--test_tag_filters="

    for f in test_flags:
        if not f.startswith(wanted_prefix):
            continue

        tags = removeprefix(f, wanted_prefix).split(",")
        include, exclude, _ = partition_list(tags)

        # Skip tests tagged as "manual" by default, unless explicitly requested
        manual_tag = "manual"
        if manual_tag not in include and manual_tag not in exclude:
            exclude.append(manual_tag)

        return include, exclude

    exclude = ["manual"]
    # Workaround for --test_tag_filters in .bazelrc
    if is_mac():
        exclude.append("no_macos")
    elif is_windows():
        exclude.append("no_windows")

    return [], exclude


def removeprefix(s, prefix):
    def rp(p):
        if s.startswith(p):
            return s[len(p) :]
        return s

    func = getattr(s, "removeprefix", rp)
    return func(prefix)


def filter_unchanged_targets(
    expanded_test_targets, workspace_dir, ws_setup_func, bazel_binary, diffbase, git_commit
):
    print_collapsed_group(
        f":scissors: Filtering targets that haven't been affected since {diffbase}"
    )

    tmpdir = tempfile.mkdtemp()
    try:
        resolved_diffbase = resolve_diffbase(diffbase)
        eprint(f"Resolved diffbase to {resolved_diffbase}")

        eprint("Cloning comparison repository...")
        diffbase_repo_dir = os.path.join(tmpdir, resolved_diffbase)
        checkout_diffbase(resolved_diffbase, diffbase_repo_dir)

        eprint("Setting up comparison repository...")
        os.chdir(diffbase_repo_dir)
        ws_setup_func(False)

        eprint(f"Downloading bazel-diff to {tmpdir}")
        bazel_diff_path = download_file(BAZEL_DIFF_URL, tmpdir, "bazel-diff.jar")
        eprint(f"Running bazel-diff for {resolved_diffbase} and {git_commit}")

        affected_targets = run_bazel_diff(
            bazel_diff_path, diffbase_repo_dir, workspace_dir, bazel_binary, tmpdir
        )
    except (BuildkiteException, BuildkiteInfraException) as ex:
        # Don't fall back to the unfiltered target list: each shard runs bazel-diff on its own,
        # and a shard that falls back would split a different list than the other shards,
        # which drops or duplicates targets. Fail the job instead so Buildkite retries it.
        try:
            execute_command(
                [
                    "buildkite-agent",
                    "annotate",
                    "--style=error",
                    "--context",
                    "'diff_failed'",
                    "bazel-diff failed with an error, so this job fails and Buildkite "
                    "retries it:\n```\n{}\n```".format(ex),
                ]
            )
            execute_command(
                ["buildkite-agent", "annotation", "remove", "--context", BAZEL_DIFF_ANNOTATION_CTX]
            )
        except Exception:
            pass
        raise BuildkiteException(
            "bazel-diff failed: {}".format(ex), exit_code=BAZEL_DIFF_FAILURE_EXIT_CODE
        ) from ex
    finally:
        os.chdir(workspace_dir)
        try:
            shutil.rmtree(tmpdir)
        except:
            pass

    config_target_set = set(expanded_test_targets)
    remaining_targets = sorted(config_target_set.intersection(affected_targets))
    if len(remaining_targets) < len(expanded_test_targets):
        print_collapsed_group(
            ":scissors: Successfully reduced test targets from {} to {}".format(
                len(expanded_test_targets), len(remaining_targets)
            )
        )

        skipped_targets = sorted(config_target_set.difference(remaining_targets))
        eprint("Skipped targets:\n\t{}".format("\n\t".join(skipped_targets)))

        execute_command(
            [
                "buildkite-agent",
                "annotate",
                "--style=info",
                "--context",
                BAZEL_DIFF_ANNOTATION_CTX,
                "This run only contains test targets that have been changed since "
                "{} due to the `{}` env variable".format(resolved_diffbase, USE_BAZEL_DIFF_ENV_VAR),
            ]
        )

    return remaining_targets


def upload_shard_distribution(sorted_test_targets, shard_count, test_durations=None):
    tmpdir = tempfile.mkdtemp()
    try:
        partitions = (
            partition_targets_bin_packing(sorted_test_targets, shard_count, test_durations)
            if test_durations
            else None
        )
        data = {
            s + 1: partitions[s] if partitions else sorted_test_targets[s::shard_count]
            for s in range(shard_count)
        }
        base = f"{os.getenv('BUILDKITE_PIPELINE_SLUG')}_{os.getenv('BUILDKITE_BUILD_NUMBER')}_shards.json"
        path = os.path.join(tmpdir, base)
        with open(path, mode="w", encoding="utf-8") as fp:
            json.dump(data, fp, indent=2, sort_keys=True)

        execute_command(["buildkite-agent", "artifact", "upload", path], cwd=tmpdir)
    finally:
        shutil.rmtree(tmpdir)


def fetch_base_branch():
    """Fetch the base branch for the current build, set FETCH_HEAD for git."""
    execute_command(["git", "fetch", "origin", get_base_branch()])


def get_base_branch():
    base_branch = os.getenv("BUILDKITE_PULL_REQUEST_BASE_BRANCH", "")
    if base_branch:
        return base_branch

    # Check BUILDKITE_BRANCH to see whether this is a merge queue branch. For example,
    # for the merge queue branch
    # gh-readonly-queue/release-9.2.0/pr-30167-32f2fbec67b11bcd5a247b6e9a4e80f553e9ed4d
    # the base branch should be release-9.2.0
    # Ignore values with colons since they refer to branches in third party forks.
    branch = os.getenv("BUILDKITE_BRANCH", "")
    m = MERGE_QUEUE_BRANCH_RE.search(branch)
    if m and ":" not in branch:
        return m.group(1)

    # Fallback to the default branch for this repository if BUILDKITE_PULL_REQUEST_BASE_BRANCH is not set.
    return os.getenv("BUILDKITE_PIPELINE_DEFAULT_BRANCH", "")


def resolve_diffbase(diffbase):
    if diffbase in AUTO_DIFFBASE_VALUES:
        fetch_base_branch()
        return execute_command_and_get_output(["git", "merge-base", "HEAD", "FETCH_HEAD"]).strip()
    elif COMMIT_RE.fullmatch(diffbase):
        return diffbase

    raise BuildkiteException(
        "Invalid value '{}' for `{}` env variable. Must be a Git commit hash or one of {}".format(
            diffbase, ", ".join(AUTO_DIFFBASE_VALUES)
        )
    )


def checkout_diffbase(resolved_diffbase, dest_dir):
    try:
        if (
            execute_command(
                ["git", "cat-file", "-e", f"{resolved_diffbase}^{{commit}}"],
                fail_if_nonzero=False,
            )
            != 0
        ):
            execute_command(
                ["git", "fetch", "origin", resolved_diffbase],
                capture_stderr=True,
            )
        git_root = execute_command_and_get_output(
            ["git", "rev-parse", "--show-toplevel"],
            print_output=False,
        ).strip()
        execute_command(
            ["git", "clone", "--shared", "--no-checkout", git_root, dest_dir],
            capture_stderr=True,
        )
        execute_command(
            ["git", "-C", dest_dir, "checkout", "--detach", "--quiet", resolved_diffbase],
            capture_stderr=True,
        )
    except subprocess.CalledProcessError as ex:
        raise BuildkiteInfraException(
            "Failed to check out {} to {}: {}\n{}".format(
                resolved_diffbase, dest_dir, ex, ex.stderr
            )
        ) from ex


def download_file(url, dest_dir, dest_filename):
    local_path = os.path.join(dest_dir, dest_filename)
    try:
        if url.startswith("gs://"):
            for attempt in range(1, 4):
                try:
                    execute_command([gsutil_command(), "cp", url, local_path], capture_stderr=True)
                    break
                except subprocess.CalledProcessError:
                    if attempt == 3:
                        raise
                    time.sleep(2 * attempt)
        else:
            execute_command(["curl", *CURL_FLAGS, url, "-o", local_path], capture_stderr=True)
    except subprocess.CalledProcessError as ex:
        raise BuildkiteInfraException("Failed to download {}: {}\n{}".format(url, ex, ex.stderr))
    return local_path


def run_bazel_diff(bazel_diff_path, old_workspace_dir, new_workspace_dir, bazel_binary, data_dir):
    before_json = os.path.join(data_dir, "before.json")
    after_json = os.path.join(data_dir, "after.json")
    targets_file = os.path.join(data_dir, "targets.txt")

    try:
        for repo_dir, json_path in (
            (old_workspace_dir, before_json),
            (new_workspace_dir, after_json),
        ):
            execute_command(
                [
                    "java",
                    "-jar",
                    bazel_diff_path,
                    "generate-hashes",
                    "--excludeExternalTargets",
                    "-w",
                    repo_dir,
                    "-b",
                    bazel_binary,
                    "--bazelCommandOptions=--lockfile_mode=off",
                    json_path,
                ],
                capture_stderr=True,
            )

        execute_command(
            [
                "java",
                "-jar",
                bazel_diff_path,
                "get-impacted-targets",
                "-sh",
                before_json,
                "-fh",
                after_json,
                "-o",
                targets_file,
            ],
            capture_stderr=True,
        )
    except subprocess.CalledProcessError as ex:
        raise BuildkiteInfraException("Failed to run bazel-diff: {}\n{}".format(ex, ex.stderr))

    with open(targets_file, "rt") as f:
        contents = f.read()

    return contents.split("\n")


def partition_list(items):
    included, excluded, added_back = [], [], []
    for i in items:
        if i.startswith("-"):
            excluded.append(i[1:])
        elif i.startswith("+"):
            added_back.append(i[1:])
        else:
            included.append(i)

    return included, excluded, added_back


def resolve_gcs_generation(url):
    for attempt in range(1, 4):
        try:
            output = execute_command_and_get_output(
                [gsutil_command(), "stat", url], print_output=False
            )
            break
        except subprocess.CalledProcessError as ex:
            if attempt == 3:
                eprint(f"Warning: Failed to stat {url}, falling back to unpinned object: {ex}")
                return None
            time.sleep(2 * attempt)
    match = re.search(r"Generation:\s*([0-9]+)", output)
    if not match:
        eprint(f"Warning: Could not parse generation for {url}, falling back to unpinned object")
        return None
    return match.group(1)


def get_metrics_platform(platform):
    """Maps a bazelci platform or Buildkite queue name to its BigQuery metrics platform."""
    if not platform:
        return None
    queue = PLATFORMS[platform].get("queue", "default") if platform in PLATFORMS else platform
    return {"default": "linux", "arm64": "linux_arm64"}.get(queue, queue)


def load_test_durations(source, platform):
    """Loads test durations from a BigQuery export file (newline-delimited JSON)."""
    if not platform:
        return {}
    allowed_platforms = {platform, get_metrics_platform(platform)}
    durations = {}
    try:
        with open(source, mode="r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError(f"Expected JSON object, got {type(row).__name__}")
                val = float(row["duration"])
                if row["target"] and val > 0 and row.get("platform") in allowed_platforms:
                    # Exported by daily-ci-test-durations-export as the 14-day median of
                    # GREATEST(duration_s, SUM(shard_durations)) over PASSED runs — so for a
                    # sharded test target this is already the sum across its test shards, which
                    # reflects total load since all shards of a target run in the same CI job.
                    durations[row["target"]] = val
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as ex:
        raise BuildkiteInfraException(f"Failed to load test durations from {source}: {ex}")
    return durations


def partition_targets_bin_packing(sorted_test_targets, shard_count, test_durations):
    """Partitions targets across shards using LPT (Longest Processing Time first) bin packing."""
    fallback_dur = (
        statistics.median(test_durations.values())
        if test_durations
        else DEFAULT_TEST_DURATION_SECONDS
    )
    targets_by_duration = sorted(
        sorted_test_targets,
        key=lambda t: (-test_durations.get(t, fallback_dur), t),
    )

    heap = [(0.0, i) for i in range(shard_count)]
    shard_targets = {i: [] for i in range(shard_count)}
    for target in targets_by_duration:
        weight, shard_idx = heapq.heappop(heap)
        shard_targets[shard_idx].append(target)
        heapq.heappush(heap, (weight + test_durations.get(target, fallback_dur), shard_idx))

    return {s: sorted(targets) for s, targets in shard_targets.items()}


def get_targets_for_shard(sorted_test_targets, shard_id, shard_count, test_durations=None):
    if shard_id < 0 or shard_id >= shard_count:
        raise BuildkiteException(f"Invalid shard_id {shard_id} for shard_count {shard_count}")
    if not test_durations:
        return sorted_test_targets[shard_id::shard_count]
    return partition_targets_bin_packing(sorted_test_targets, shard_count, test_durations)[shard_id]


def execute_bazel_test(
    bazel_version,
    bazel_binary,
    platform,
    flags,
    targets,
    bep_file,
    monitor_flaky_tests,
):
    aggregated_flags = [
        "--flaky_test_attempts=3",
        "--build_tests_only",
        "--local_test_jobs=" + concurrent_test_jobs(platform),
    ]

    # Don't enable remote caching if the user enabled remote execution / caching themselves
    # or flaky test monitoring is enabled, as remote caching makes tests look less flaky than
    # they are.
    print_collapsed_group(":bazel: Computing flags for test step")
    aggregated_flags += compute_flags(
        platform,
        flags,
        bep_file,
        bazel_binary,
        enable_remote_cache=not monitor_flaky_tests,
    )

    if is_trueish(os.getenv(DISABLE_TEST_CACHE_ENV_VAR, "")):
        aggregated_flags.append("--nocache_test_results")

    print_expanded_group(":bazel: Test ({})".format(bazel_version))
    try:
        execute_command(
            [bazel_binary]
            + bazelisk_flags()
            + common_startup_flags()
            + ["test"]
            + aggregated_flags
            + ["--"]
            + targets
        )
    except subprocess.CalledProcessError as e:
        handle_bazel_failure(e, "test")


def execute_bazel_coverage(bazel_version, bazel_binary, platform, flags, targets):
    aggregated_flags = [
        "--build_tests_only",
        "--local_test_jobs=" + concurrent_test_jobs(platform),
        # TODO: Logs for failed tests should be collected in the
        # same way they are for `test` invocations.
        "--test_output=errors"
    ]
    print_collapsed_group(":bazel: Computing flags for coverage step")
    aggregated_flags += compute_flags(
        platform,
        flags,
        None,
        bazel_binary,
        enable_remote_cache=True,
    )

    print_expanded_group(":bazel: Coverage ({})".format(bazel_version))
    try:
        execute_command(
            [bazel_binary]
            + bazelisk_flags()
            + common_startup_flags()
            + ["coverage"]
            + aggregated_flags
            + ["--"]
            + targets
        )
    except subprocess.CalledProcessError as e:
        handle_bazel_failure(e, "coverage")


def upload_test_logs_from_bep(bep_file, tmpdir, monitor_flaky_tests, test_finished):
    """Uploads test logs while the test command runs.

    The uploader follows the BEP file and exits after Bazel writes the last event. It can run
    as long as the test command runs. After `test_finished` is set, the uploader gets a grace
    period to upload the remaining logs. If it is still running after that, it is killed.
    """
    if local_run_only():
        return

    bazelci_agent_binary = download_bazelci_agent(tmpdir)
    args = [
        bazelci_agent_binary,
        "artifact",
        "upload",
        "--debug",  # Force BEP upload for non-flaky failures
        "--mode=buildkite",
        "--build_event_json_file={}".format(bep_file),
    ] + (["--monitor_flaky_tests"] if monitor_flaky_tests else [])
    eprint(" ".join(args))
    process = subprocess.Popen(args, env=os.environ)
    try:
        test_finished.wait()
        returncode = process.wait(timeout=_BEP_UPLOAD_GRACE_PERIOD_SECONDS)
    except subprocess.TimeoutExpired:
        eprint(
            "Uploading test logs from BEP did not finish {} seconds after the tests ended. "
            "Some test logs may be missing.".format(_BEP_UPLOAD_GRACE_PERIOD_SECONDS)
        )
        return
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    if returncode != 0:
        raise subprocess.CalledProcessError(returncode, args)


def upload_log_file(log_file_path, tmpdir, timeout=None):
    if local_run_only():
        return
    if not os.path.exists(log_file_path):
        return
    print_collapsed_group(f":gcloud: Uploading log file: {log_file_path}")
    execute_command(
        ["buildkite-agent", "artifact", "upload", log_file_path], cwd=tmpdir, timeout=timeout
    )


def upload_corrupted_outputs(capture_corrupted_outputs_dir, tmpdir):
    if local_run_only():
        return
    if not os.path.exists(capture_corrupted_outputs_dir):
        return
    print_collapsed_group(":gcloud: Uploading corrupted outputs")
    execute_command(
        ["buildkite-agent", "artifact", "upload", "{}/**/*".format(capture_corrupted_outputs_dir)],
        cwd=tmpdir,
    )


def find_workspace_root(start_dir):
    """Returns the nearest directory at or above start_dir that is a Bazel workspace root.

    Returns start_dir if no directory has a workspace boundary file.
    """
    current = os.path.abspath(start_dir)
    while True:
        if any(os.path.isfile(os.path.join(current, f)) for f in _WORKSPACE_BOUNDARY_FILES):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return os.path.abspath(start_dir)
        current = parent


def collect_bazel_server_logs(dest_dir, output_base, workspace_root, since):
    """Copies the logs of the Bazel server into dest_dir.

    Ignores files that were last modified before `since` (seconds since the epoch), because
    they are from earlier jobs. Returns the paths of the copies, relative to dest_dir.
    """
    candidates = []  # Pairs of (source path, path relative to dest_dir).
    if output_base:
        # java.log is a symlink to the log of the newest server, and it does not exist on
        # Windows. Use the log files.
        for path in glob(os.path.join(output_base, "java.log.*")):
            candidates.append((path, os.path.basename(path)))
        # stdout and stderr of the server JVM.
        candidates.append((os.path.join(output_base, "server", "jvm.out"), "jvm.out"))

    # The JVM writes its fatal error log into its working directory. For the Bazel server,
    # this is the workspace root. If the JVM cannot write there, it uses the temp directory.
    for directory in (workspace_root, tempfile.gettempdir()):
        for path in glob(os.path.join(directory, "hs_err_pid*.log")):
            candidates.append((path, os.path.basename(path)))

    if is_mac():
        # Crash reports from macOS.
        for directory in (
            os.path.expanduser("~/Library/Logs/DiagnosticReports"),
            "/Library/Logs/DiagnosticReports",
        ):
            for path in glob(os.path.join(directory, "*")):
                candidates.append((path, os.path.join("DiagnosticReports", os.path.basename(path))))

    copied = []
    for source, relative_path in candidates:
        if relative_path in copied:
            continue
        try:
            if not os.path.isfile(source) or os.path.getmtime(source) < since:
                continue
            target = os.path.join(dest_dir, relative_path)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copyfile(source, target)
            copied.append(relative_path)
        except OSError as ex:
            eprint(f"Failed to copy {source}: {ex}")
    return copied


def upload_bazel_server_logs(exit_code):
    """Uploads the logs of the Bazel server after an unusual failure, such as a server crash.

    This function never raises an exception, so that it cannot hide the Bazel failure.
    """
    if local_run_only() or exit_code in _EXIT_CODES_WITHOUT_SERVER_LOGS:
        return
    try:
        print_collapsed_group(":gcloud: Uploading Bazel server logs")
        tmpdir = tempfile.mkdtemp()
        try:
            copied = collect_bazel_server_logs(
                os.path.join(tmpdir, _SERVER_LOGS_DIR),
                # Do not run `bazel info output_base` here: it starts a new server.
                os.environ.get("OUTPUT_BASE"),
                find_workspace_root(os.getcwd()),
                _PROCESS_START_TIME,
            )
            if not copied:
                eprint("Found no Bazel server logs.")
                return
            execute_command(
                ["buildkite-agent", "artifact", "upload", "{}/**/*".format(_SERVER_LOGS_DIR)],
                cwd=tmpdir,
                timeout=_SERVER_LOGS_UPLOAD_TIMEOUT_SECONDS,
            )
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    except Exception as ex:
        eprint(f"Failed to upload Bazel server logs: {ex}")


def execute_command_and_get_output(args, shell=False, fail_if_nonzero=True, print_output=True):
    eprint(" ".join(args))
    process = subprocess.run(
        args,
        shell=shell,
        check=fail_if_nonzero,
        env=os.environ,
        stdout=subprocess.PIPE,  # We cannot use capture_output since some workers run Python <3.7
        errors="replace",
        universal_newlines=True,
    )
    if print_output:
        eprint(process.stdout)

    return process.stdout


def execute_command(
    args,
    shell=False,
    fail_if_nonzero=True,
    cwd=None,
    print_output=True,
    capture_stderr=False,
    suppress_stdout=False,
    env=os.environ,
    timeout=None,
):
    if print_output:
        eprint(" ".join(args))
    return subprocess.run(
        args,
        shell=shell,
        check=fail_if_nonzero,
        env=env,
        cwd=cwd,
        errors="replace",
        stdout=(
            subprocess.DEVNULL if suppress_stdout else None
        ),  # suppress_stdout=True when we don't want the output to be printed
        stderr=(
            subprocess.PIPE if capture_stderr else None
        ),  # capture_stderr=True when we want exceptions to contain stderr
        timeout=timeout,
    ).returncode


def create_step(
    label,
    commands,
    platform,
    shards=1,
    soft_fail=None,
    concurrency=None,
    concurrency_group=None,
    priority=None,
    skip_checkout=False,
):
    if commands is not None:
        flat_commands = []
        for cmd in commands:
            if isinstance(cmd, list):
                flat_commands.extend(cmd)
            else:
                flat_commands.append(cmd)
        commands = flat_commands

    if "docker-image" in PLATFORMS[platform]:
        step = create_docker_step(
            label,
            image=PLATFORMS[platform]["docker-image"],
            commands=commands,
            queue=PLATFORMS[platform].get("queue", "default"),
        )
    else:
        step = {
            "label": label,
            "command": commands,
            "agents": {"queue": PLATFORMS[platform]["queue"]},
        }

    project_slug = "{}/{}".format(
        os.getenv("BUILDKITE_ORGANIZATION_SLUG"), os.getenv("BUILDKITE_PIPELINE_SLUG")
    )
    if priority is not None:
        step["priority"] = priority
    elif project_slug in _ELEVATED_PRIORITY_PIPELINES:
        step["priority"] = 1
    elif project_slug in _LOWERED_PRIORITY_PIPELINES or is_renovate_pr():
        step["priority"] = -1

    if shards > 1:
        # %N means shard counting starts at 1, not 0
        step["label"] += " (shard %N)"
        step["parallelism"] = shards

    if soft_fail is not None:
        step["soft_fail"] = soft_fail

    # Enforce a global 8 hour job timeout.
    step["timeout_in_minutes"] = 8 * 60

    step["checkout"] = {"skip": skip_checkout}

    # Automatically retry when an agent got lost (usually due to an infra flake).
    step["retry"] = {
        "automatic": [
            {"exit_status": -1, "limit": 3},  # Buildkite internal "agent lost" exit code
            {"exit_status": 137, "limit": 3},  # SIGKILL
            {"exit_status": 143, "limit": 3},  # SIGTERM
            # bazel-diff failed (e.g. a network error), see filter_unchanged_targets().
            {"exit_status": BAZEL_DIFF_FAILURE_EXIT_CODE, "limit": 2},
        ]
    }

    # Automatically retry on macOS platforms to work around flaky failures.
    # https://github.com/bazelbuild/continuous-integration/issues/2195
    if platform == "macos" or platform == "macos_arm64":
        step["retry"]["automatic"].append({"exit_status": 255, "limit": 1})
        step["retry"]["automatic"].append({"exit_status": 128, "limit": 1})
        step["retry"]["automatic"].append({"exit_status": 1, "limit": 1})

    if concurrency and concurrency_group:
        step["concurrency"] = concurrency
        step["concurrency_group"] = concurrency_group
        # Set concurrency_method to eager to respect priority within the same concurrency_group
        step["concurrency_method"] = "eager"

    return step


def create_docker_step(
    label,
    image,
    commands=None,
    additional_env_vars=None,
    queue="default",
    enable_soft_fail=False,
    skip_checkout=False,
):
    env = ["ANDROID_HOME", "ANDROID_NDK_HOME", "BUILDKITE_ARTIFACT_UPLOAD_DESTINATION", "CHECKOUT_DURATION_S", "CHECKOUT_END_TIME"]
    if THIS_IS_TRUSTED:
        # For the trusted Linux arm64 machine to upload artifacts
        env += ["GOOGLE_APPLICATION_CREDENTIALS"]
    if additional_env_vars:
        env += ["{}={}".format(k, v) for k, v in additional_env_vars.items()]

    docker_plugin_config = {
        "always-pull": True,
        "environment": env,
        "image": image,
        "network": "host",
        "propagate-environment": True,
        "propagate-uid-gid": True,
        "volumes": [
            "/etc/group:/etc/group:ro",
            "/etc/passwd:/etc/passwd:ro",
            "/etc/shadow:/etc/shadow:ro",
            "/opt/android-ndk-r15c:/opt/android-ndk-r15c:ro",
            "/opt/android-ndk-r25b:/opt/android-ndk-r25b:ro",
            "/opt/android-sdk-linux:/opt/android-sdk-linux:ro",
            "/var/lib/buildkite-agent:/var/lib/buildkite-agent",
            "/var/lib/gitmirrors:/var/lib/gitmirrors:ro",
        ],
    }
    security_opts = get_docker_security_opts()
    if security_opts is not None:
        docker_plugin_config["security-opts"] = security_opts
    else:
        docker_plugin_config["privileged"] = True

    step = {
        "label": label,
        "command": commands,
        "checkout": {"skip": skip_checkout},
        "agents": {"queue": queue},
        "plugins": {
            "docker#v3.14.0": docker_plugin_config,
        },
    }
    if enable_soft_fail:
        # Enable soft_fail for all non-zero exit codes as per
        # https://buildkite.com/docs/pipelines/configure/step-types/command-step
        step["soft_fail"] = "true"
    if not step["command"]:
        del step["command"]
    return step


def is_renovate_pr():
    return "renovate" in os.getenv("BUILDKITE_BUILD_CREATOR", "")


def print_project_pipeline(
    configs,
    project_name,
    http_config,
    file_config,
    git_repository,
    git_commit=None,
    monitor_flaky_tests=False,
    use_but=False,
    notify=False,
    print_shard_summary=False,
):
    task_configs = configs.get("tasks", None)
    if not task_configs:
        raise BuildkiteException("{0} pipeline configuration is empty.".format(project_name))

    pipeline_steps = create_initial_steps()
    # If the repository is hosted on Git-on-borg, we show the link to the commit Gerrit review
    buildkite_repo = os.getenv("BUILDKITE_REPO")
    if is_git_on_borg_repo(buildkite_repo):
        show_gerrit_review_link(buildkite_repo, pipeline_steps)

    is_downstream = is_downstream_pipeline() or use_but
    skipped_by_env = []
    task_configs = filter_tasks_that_should_be_skipped(
        task_configs,
        pipeline_steps,
        allow_empty=is_downstream,
        warn_unmatched=not is_downstream,
        annotate=not is_downstream,
        skipped_tasks=skipped_by_env if is_downstream else None,
    )

    # Skip Buildifier & Mintlify when we test downstream projects.
    if not is_downstream_pipeline():
        buildifier_config = configs.get("buildifier")
        if buildifier_config:
            pipeline_steps.append(
                create_buildifier_step(buildifier_config)
            )

        if configs.get("check_docs"):
            pipeline_steps.append(
                create_check_docs_step()
            )

    # In Bazel Downstream Project pipelines, we should test the project at the last green commit.
    if is_downstream_pipeline() and not git_commit and task_configs:
        git_commit = get_last_green_commit(project_name)

    config_hashes = set()
    skipped_downstream_tasks = []
    for task, task_config in skipped_by_env:
        platform = get_platform_for_task(task, task_config)
        task_name = task_config.get("name")
        label = (
            create_label(platform, project_name, task_name=task_name)
            if platform in PLATFORMS
            else ("{}: {}".format(project_name, task) if project_name else task)
        )
        skipped_downstream_tasks.append("{}: Skipped via {}.".format(label, SKIP_TASKS_ENV_VAR))
    has_sharded_task = False
    task_steps = []
    for task, task_config in task_configs.items():
        platform = get_platform_for_task(task, task_config)
        task_name = task_config.get("name")
        soft_fail = task_config.get("soft_fail")

        # We override the Bazel version in downstream pipelines. This means that two tasks that
        # only differ in the value of their explicit "bazel" field will be identical in the
        # downstream pipeline, thus leading to duplicate work.
        # Consequently, we filter those duplicate tasks here.
        if is_downstream_pipeline():
            h = hash_task_config(task, task_config)
            if h in config_hashes:
                skipped_downstream_tasks.append(
                    "{}: {}".format(
                        create_label(platform, project_name, task_name=task_name),
                        "The same task already exists after ignoring bazel version.",
                    )
                )
                continue

            config_hashes.add(h)

            # Skip tasks with `skip_in_bazel_downstream_pipeline` specified.
            skipped_reason = task_config.get("skip_in_bazel_downstream_pipeline", "")
            if skipped_reason:
                skipped_downstream_tasks.append(
                    "{}: {}".format(
                        create_label(platform, project_name, task_name=task_name),
                        skipped_reason,
                    )
                )
                continue

        shards = task_config.get("shards", "1")
        try:
            shards = int(shards)
        except ValueError:
            raise BuildkiteException("Task {} has invalid shard value '{}'".format(task, shards))

        if shards > 1:
            has_sharded_task = True

        step = runner_step(
            platform=platform,
            task=task,
            task_name=task_name,
            project_name=project_name,
            http_config=http_config,
            file_config=file_config,
            git_repository=git_repository,
            git_commit=git_commit,
            monitor_flaky_tests=monitor_flaky_tests,
            use_but=use_but,
            shards=shards,
            soft_fail=soft_fail,
        )
        task_steps.append(step)
        pipeline_steps.append(step)

    if has_sharded_task and is_trueish(os.getenv(USE_SMART_SHARDING_ENV_VAR, "")):
        generation = resolve_gcs_generation(TEST_DURATIONS_URL)
        if generation:
            for step in task_steps:
                step.setdefault("env", {})[TEST_DURATIONS_GCS_GENERATION_ENV_VAR] = generation

    if skipped_downstream_tasks:
        lines = ["\n- {}".format(s.replace("'", "'\\''")) for s in skipped_downstream_tasks]
        commands = [
            "buildkite-agent meta-data exists 'has-skipped-annotation' || buildkite-agent annotate --style=info 'The following tasks were skipped:\n' --context 'ctx-skipped_downstream_tasks'",
            "buildkite-agent meta-data set 'has-skipped-annotation' 'true'",
            "buildkite-agent annotate --style=info '{}' --append --context 'ctx-skipped_downstream_tasks'".format(
                "".join(lines)
            ),
        ]
        pipeline_steps.append(
            create_step(
                label=":pipeline: Print information about skipped tasks",
                commands=commands,
                platform=DEFAULT_PLATFORM,
            )
        )

    pipeline_slug = os.getenv("BUILDKITE_PIPELINE_SLUG")
    all_downstream_pipeline_slugs = []
    for _, config in DOWNSTREAM_PROJECTS.items():
        all_downstream_pipeline_slugs.append(config["pipeline_slug"])

    # We update last green commit in the following cases:
    #   1. This job runs on master, stable or main branch (could be a custom build launched manually)
    #   2. We intend to run the same job in downstream with Bazel@HEAD (eg. google-bazel-presubmit)
    #   3. This job is not:
    #      - a GitHub pull request
    #      - uses a custom built Bazel binary (in Bazel Downstream Projects pipeline)
    #      - testing incompatible flags
    #      - running `bazelisk --migrate` in a non-downstream pipeline
    should_update_last_green = (
        current_branch_is_main_branch()
        and pipeline_slug in all_downstream_pipeline_slugs
        and not (is_pull_request() or use_but or use_bazelisk_migrate())
    )

    actually_print_shard_summary = has_sharded_task and print_shard_summary

    if should_update_last_green or actually_print_shard_summary:
        pipeline_steps.append({"wait": None, "continue_on_failure": True})

    if should_update_last_green:
        # We need to call "Try Update Last Green Commit" even if there are failures,
        # since we don't want a failing Buildifier step to block the update of
        # the last green commit for this project.
        # try_update_last_green_commit() ensures that we don't update the commit
        # if any build or test steps fail.
        pipeline_steps.append(
            create_step(
                label="Try Update Last Green Commit",
                commands=[
                    fetch_ci_scripts_command(),
                    PLATFORMS[DEFAULT_PLATFORM]["python"]
                    + " bazelci.py try_update_last_green_commit",
                ],
                platform=DEFAULT_PLATFORM,
            )
        )

    if "validate_config" in configs and not is_downstream_pipeline():
        pipeline_steps += create_config_validation_steps(
            git_commit or os.getenv("BUILDKITE_COMMIT")
        )

    if use_bazelisk_migrate() and not is_downstream_pipeline():
        # Print results of bazelisk --migrate in project pipelines that explicitly set
        # the USE_BAZELISK_MIGRATE env var, but that are not being run as part of a
        # downstream pipeline.
        number = os.getenv("BUILDKITE_BUILD_NUMBER")
        pipeline_steps += get_steps_for_aggregating_migration_results(number, notify)

    if actually_print_shard_summary:
        pipeline_steps.append(
            create_step(
                label="Print Test Summary for Shards",
                commands=[
                    fetch_ci_scripts_command(),
                    PLATFORMS[DEFAULT_PLATFORM]["python"] + " bazelci.py print_shard_summary",
                ],
                platform=DEFAULT_PLATFORM,
                skip_checkout=True,
            )
        )

    # Inform user of EOL platforms
    eol_platforms_used = sorted(
        set(
            [
                get_platform_for_task(t, tc)
                for t, tc in task_configs.items()
                if get_platform_for_task(t, tc) in EOL_PLATFORMS
            ]
        )
    )
    eol_platforms_fmt = ", ".join(eol_platforms_used)
    if eol_platforms_used:
        pipeline_steps.append(
            create_step(
                label=":warning: WARNING: EOL platform detected!",
                commands=[
                    (
                        "buildkite-agent annotate --style=warning --context 'eol-platform' "
                        f"'WARNING!! You are using end-of-life platforms: {eol_platforms_fmt}. "
                        "We will stop supporting the platforms soon.'"
                    ),
                ],
                platform=DEFAULT_PLATFORM,
            )
        )

    if THIS_IS_TESTING:
        eprint(
            "Testing security env: "
            f"{DOCKER_SECURITY_MODE_ENV_VAR}={os.environ.get(DOCKER_SECURITY_MODE_ENV_VAR, '')!r}, "
            f"{DOCKER_SECURITY_PROBE_ENV_VAR}={os.environ.get(DOCKER_SECURITY_PROBE_ENV_VAR, '')!r}, "
            f"{NO_REMOTE_CACHE_ACCEPT_ENV_VAR}={os.environ.get(NO_REMOTE_CACHE_ACCEPT_ENV_VAR, '')!r}"
        )

    if is_docker_security_probe_enabled() and not is_downstream_pipeline():
        pipeline_steps += create_docker_security_probe_steps()

    print_pipeline_steps(pipeline_steps, handle_emergencies=not is_downstream_pipeline())
    return pipeline_steps


def require_pr_security_scan():
    return is_trueish(os.environ.get("BAZELCI_REQUIRE_PR_SECURITY_SCAN"))


def parse_github_repo_slug(repo_url):
    match = GITHUB_REPO_URL_RE.fullmatch(str(repo_url or "").strip())
    if not match:
        return None
    repo = match.group("repo")
    return None if any(p in ("", ".", "..") for p in repo.split("/")) else repo


def resolve_pr_commit_sha():
    commit = (os.getenv("BUILDKITE_COMMIT") or "").strip()
    if HEX_SHA_RE.fullmatch(commit):
        return commit
    try:
        resolved = execute_command_and_get_output(
            ["git", "rev-parse", "--verify", "HEAD"], print_output=False
        ).strip()
        return resolved if HEX_SHA_RE.fullmatch(resolved) else None
    except Exception as ex:  # pylint: disable=broad-except
        eprint(f"Warning: failed to resolve HEAD commit SHA: {ex}")
        return None


def get_pr_security_scan_github_token():
    try:
        return execute_command_and_get_output(
            [
                gcloud_command(),
                "secrets",
                "versions",
                "access",
                "latest",
                f"--secret={PR_SECURITY_SCAN_GITHUB_TOKEN_SECRET}",
                f"--project={CLOUD_PROJECT}",
            ],
            print_output=False,
        ).strip()
    except Exception as ex:  # pylint: disable=broad-except
        eprint(
            f"Warning: failed to read secret {PR_SECURITY_SCAN_GITHUB_TOKEN_SECRET!r}; "
            f"using unauthenticated GitHub API: {ex}"
        )
        return ""


def _parse_rate_limit_wait_seconds(headers):
    retry_after = headers.get("Retry-After")
    if retry_after is not None:
        try:
            return max(0.0, float(str(retry_after).strip()))
        except ValueError:
            pass
    reset = headers.get("X-RateLimit-Reset")
    if reset is not None:
        try:
            return max(0.0, float(str(reset).strip()) - time.time())
        except ValueError:
            pass
    return None


def fetch_github_commit_status(repo_slug, commit_sha, github_token="", max_wait_seconds=None):
    """Returns `(state, description, target_url)` for `PR_SECURITY_SCAN_CONTEXT` on `commit_sha`."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "bazelci-security-scan-gate",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    next_url = f"https://api.github.com/repos/{repo_slug}/commits/{commit_sha}/status?per_page=100"
    for _ in range(PR_SECURITY_SCAN_MAX_PAGES):
        if not next_url.startswith("https://api.github.com/"):
            return "transient_error", "Unexpected GitHub pagination URL", ""
        try:
            resp = requests.get(next_url, headers=headers, timeout=15)
        except requests.RequestException as ex:
            return "transient_error", f"GitHub API request failed: {ex}", ""
        if resp.status_code == 404:
            return "not_found", f"Commit {commit_sha[:10]} not found on {repo_slug}", ""
        if resp.status_code == 401:
            return "error", "GitHub API authentication failed (HTTP 401)", ""
        if resp.status_code == 403:
            is_rate_limit = (
                resp.headers.get("X-RateLimit-Remaining") == "0"
                or "Retry-After" in resp.headers
            )
            if not is_rate_limit:
                return "error", "GitHub API access forbidden (HTTP 403)", ""
            retry_after_s = _parse_rate_limit_wait_seconds(resp.headers)
            if (
                retry_after_s is not None
                and max_wait_seconds is not None
                and retry_after_s > max_wait_seconds
            ):
                return (
                    "error",
                    f"GitHub API rate limit exceeded (HTTP 403; resets in {int(retry_after_s)}s)",
                    "",
                )
            return "transient_error", "GitHub API rate limit exceeded (HTTP 403)", ""
        if resp.status_code != 200:
            return "transient_error", f"GitHub API returned HTTP {resp.status_code}", ""
        try:
            data = resp.json()
            if not isinstance(data, dict):
                return "transient_error", "Unexpected JSON payload from GitHub API", ""
            statuses = data.get("statuses")
            if statuses is None:
                statuses = []
            elif not isinstance(statuses, list):
                return "transient_error", "Unexpected statuses field from GitHub API", ""
        except ValueError as ex:
            return "transient_error", f"Invalid JSON from GitHub API: {ex}", ""

        for entry in statuses:
            if isinstance(entry, dict) and entry.get("context") == PR_SECURITY_SCAN_CONTEXT:
                state = str(entry.get("state") or "").strip().lower()
                desc = str(entry.get("description") or "").strip()
                target_url = str(entry.get("target_url") or "").strip()
                if state in ("success", "failure", "error", "pending"):
                    return state, desc, target_url
                return "error", f"Unrecognized commit status state {state!r}", target_url

        link_match = NEXT_LINK_RE.search(resp.headers.get("Link") or "")
        if not link_match:
            break
        next_url = link_match.group("url")
    return "missing", f"Status context '{PR_SECURITY_SCAN_CONTEXT}' not yet reported", ""


def wait_for_pr_security_scan_status(
    repo_slug,
    commit_sha,
    timeout_seconds=None,
    poll_interval_seconds=None,
    github_token="",
):
    """Polls GitHub commit status until terminal (`success`/`failure`/`error`/`not_found`) or timeout."""
    if timeout_seconds is None:
        timeout_seconds = PR_SECURITY_SCAN_TIMEOUT_SECONDS
    if poll_interval_seconds is None:
        poll_interval_seconds = PR_SECURITY_SCAN_POLL_INTERVAL_SECONDS
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    poll_interval = max(1.0, float(poll_interval_seconds))
    not_found_retries = 0
    while True:
        state, desc, target_url = fetch_github_commit_status(
            repo_slug,
            commit_sha,
            github_token=github_token,
            max_wait_seconds=max(0.0, deadline - time.monotonic()),
        )
        if state == "not_found" and not_found_retries < PR_SECURITY_SCAN_MAX_NOT_FOUND_RETRIES:
            not_found_retries += 1
        elif state in ("success", "failure", "error", "not_found"):
            eprint(
                f"PR security scan ({PR_SECURITY_SCAN_CONTEXT}) returned {state} for "
                f"{repo_slug}@{commit_sha[:10]}" + (f": {desc}" if desc else "")
            )
            return state, desc, target_url
        else:
            not_found_retries = 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            eprint(
                f"Timed out waiting for PR security scan ({PR_SECURITY_SCAN_CONTEXT}) on "
                f"{repo_slug}@{commit_sha[:10]} (last state={state}: {desc})"
            )
            return "timeout", desc or f"last state: {state}", target_url
        sleep_s = min(poll_interval, remaining)
        eprint(
            f"Waiting for PR security scan ({PR_SECURITY_SCAN_CONTEXT}) on "
            f"{repo_slug}@{commit_sha[:10]} (state={state}; retrying in {sleep_s:.0f}s)..."
        )
        time.sleep(sleep_s)


def create_pr_security_scan_block_step():
    """Returns a Buildkite block step unless `PR_SECURITY_SCAN_CONTEXT` is `success`."""
    repo_slug = parse_github_repo_slug(os.getenv("BUILDKITE_REPO", ""))
    commit_sha = resolve_pr_commit_sha() if repo_slug else None
    if not repo_slug or not commit_sha:
        return {
            "key": "pr-security-scan",
            "block": (
                f":shield: PR security scan ({PR_SECURITY_SCAN_CONTEXT}) could not verify "
                "repository or commit SHA. Please review the PR before unblocking."
            ),
        }

    state, desc, target_url = wait_for_pr_security_scan_status(
        repo_slug, commit_sha, github_token=get_pr_security_scan_github_token()
    )
    if state == "success":
        return None

    reasons = {
        "failure": "flagged security concerns",
        "error": "reported an error",
        "not_found": "could not find commit on GitHub",
        "timeout": "did not finish in time",
    }
    step = {
        "key": "pr-security-scan",
        "block": (
            f":shield: PR security scan ({PR_SECURITY_SCAN_CONTEXT}) "
            f"{reasons.get(state, state)} for {commit_sha[:10]}. "
            "Please review the PR before unblocking."
        ),
    }
    prompt_parts = [p for p in (desc, f"Details: {target_url}" if target_url else "") if p]
    if prompt_parts:
        step["prompt"] = "\n".join(prompt_parts)
    return step


def create_initial_steps():
    steps = []
    if THIS_IS_TRUSTED:
        return steps
    default_branch = os.getenv("BUILDKITE_PIPELINE_DEFAULT_BRANCH")
    branch = os.getenv("BUILDKITE_BRANCH")
    if not is_pull_request() and (
        branch == default_branch
        or (branch and RELEASE_BRANCH_RE.fullmatch(branch))
    ):
        return steps

    pr_security_scan = require_pr_security_scan()
    if not pr_security_scan and has_presubmit_auto_run_label():
        return steps

    real_cwd = os.path.realpath(os.getcwd())
    modified_files = sorted(
        {
            path.replace("\\", "/")
            for f in get_modified_files(os.getenv("BUILDKITE_COMMIT"))
            if f
            for path in (f, os.path.relpath(os.path.realpath(f), real_cwd))
        }
    )
    if any(
        ".buildkite" in f.split("/") or "buildkite-agent" in f.split("/")
        for f in modified_files
    ):
        raise BuildkiteException(
            "Pull requests modifying .buildkite are not allowed. If CI configuration "
            "changes are required, please file a PR in "
            "https://github.com/bazelbuild/continuous-integration."
        )

    if pr_security_scan:
        if is_pull_request():
            security_block_step = create_pr_security_scan_block_step()
            if security_block_step:
                steps.append(security_block_step)
        return steps

    modified_config_files = [f for f in modified_files if is_ci_config_file(f)]

    if os.getenv("BUILDKITE_PIPELINE_SLUG", "") == "bazel-central-registry":
        # BCR: Only block changes to BCR's own presubmit.yml file.
        # yml files in modules are checked by bcr_presubmit.py.
        modified_config_files = set([DEFAULT_PRESUBMIT_CONFIG_PATH]).intersection(
            modified_config_files
        )

    if modified_config_files:
        steps.append(
            {
                "block": "Please review changes to the following file(s) "
                f"before unblocking the build: {' ,'.join(modified_config_files)}"
            }
        )

    return steps


def has_presubmit_auto_run_label():
    return any(
        label in PRESUBMIT_AUTO_RUN_LABELS
        for label in os.getenv("BUILDKITE_PULL_REQUEST_LABELS", "").split(",")
    )


def is_ci_config_file(path):
    if path.startswith((".github")):
        return False
    return ".bazelci" in path or path.endswith(".yml")


def create_buildifier_step(buildifier_config):
    buildifier_env_vars = {}
    if isinstance(buildifier_config, str):
        # Simple format:
        # ---
        # buildifier: latest
        buildifier_env_vars["BUILDIFIER_VERSION"] = buildifier_config
    else:
        # Advanced format:
        # ---
        # buildifier:
        #   version: latest
        #   warnings: all
        if "version" in buildifier_config:
            buildifier_env_vars["BUILDIFIER_VERSION"] = buildifier_config["version"]
        if "warnings" in buildifier_config:
            buildifier_env_vars["BUILDIFIER_WARNINGS"] = buildifier_config["warnings"]

    if not buildifier_env_vars:
        raise BuildkiteException(
            'Invalid buildifier configuration entry "{}"'.format(buildifier_config)
        )

    return create_docker_step(
        "Buildifier",
        image=BUILDIFIER_DOCKER_IMAGE,
        additional_env_vars=buildifier_env_vars,
    )


def create_check_docs_step():
    return create_docker_step(
        ":passport_control: Check Docs",
        image=MINTLIFY_DOCKER_IMAGE,
        # TODO: make env variables configurable via yaml.
        additional_env_vars={
            "DOCS_DIR": "docs",
            "DOCS_JSON_URL": "https://raw.githubusercontent.com/bazel-contrib/bazel-docs/refs/heads/main/docs.json",
        },
        # Docs should not fail the post-submit pipeline.
        # TODO: come up with a better detection mechanism.
        enable_soft_fail=os.getenv("BUILDKITE_PIPELINE_SLUG")=="bazel-bazel",
    )


def show_gerrit_review_link(git_repository, pipeline_steps):
    host = re.search(r"https://(.+?)\.googlesource", git_repository).group(1)
    repo_name = re.search(r"googlesource.com/(.+?).git", git_repository).group(1)
    if not host:
        raise BuildkiteException("Couldn't get host name from %s" % git_repository)
    commit = os.getenv("BUILDKITE_COMMIT")
    line1 = f"The transformed code used in this pipeline can be found under https://{host}-review.googlesource.com/q/{commit}"
    line2 = f"\n\nFetch the source with `git fetch https://{host}.googlesource.com/{repo_name} {commit}  && git checkout FETCH_HEAD`"
    commands = [
        "buildkite-agent annotate --style=info '{}' --context 'gerrit'".format(line1),
        "buildkite-agent annotate --style=info '{}' --append --context 'gerrit'".format(line2),
    ]
    pipeline_steps.append(
        create_step(
            label=":pipeline: Print information about Gerrit Review Link",
            commands=commands,
            platform=DEFAULT_PLATFORM,
        )
    )


def is_git_on_borg_repo(git_repository):
    return git_repository and "googlesource.com" in git_repository


def hash_task_config(task_name, task_config):
    # Two task configs c1 and c2 have the same hash iff they lead to two functionally identical jobs
    # in the downstream pipeline. This function discards the "bazel" field (since it's being
    # overridden) and the "name" field (since it has no effect on the actual work).
    # Moreover, it adds an explicit "platform" field if that's missing.
    cpy = task_config.copy()
    cpy.pop("bazel", None)
    cpy.pop("name", None)
    if "platform" not in cpy:
        cpy["platform"] = task_name

    m = hashlib.md5()
    # Technically we should sort cpy[key] if it's a list of entries
    # whose order does not matter (e.g. targets).
    # However, this seems to be overkill for the current use cases.
    for key in sorted(cpy):
        value = "%s:%s;" % (key, cpy[key])
        m.update(value.encode("utf-8"))

    return m.digest()


def get_platform_for_task(task, task_config):
    # Most pipeline configurations have exactly one task per platform, which makes it
    # convenient to use the platform name as task ID. Consequently, we use the
    # task ID as platform if there is no explicit "platform" field.
    return task_config.get("platform", task)


def create_config_validation_steps(git_commit):
    config_files = [
        path
        for path in get_modified_files(git_commit)
        if path.startswith(".bazelci/") and os.path.splitext(path)[1] in CONFIG_FILE_EXTENSIONS
    ]
    return [
        create_step(
            label=":cop: Validate {}".format(f),
            commands=[
                fetch_ci_scripts_command(),
                "{} bazelci.py project_pipeline --file_config={}".format(
                    PLATFORMS[DEFAULT_PLATFORM]["python"], shlex.quote(f)
                ),
            ],
            platform=DEFAULT_PLATFORM,
        )
        for f in config_files
    ]


def get_modified_files(git_commit):
    if is_trueish(os.environ.get("DISABLE_MODIFIED_FILES_DETECTION", "false")):
        return []
    fetch_base_branch()
    merge_base_commit = execute_command_and_get_output(
        ["git", "merge-base", git_commit, "FETCH_HEAD"]
    ).strip()
    output = execute_command_and_get_output(
        [
            "git",
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "{}..{}".format(merge_base_commit, git_commit),
        ]
    )
    return output.split("\n")


def print_pipeline_steps(pipeline_steps, handle_emergencies=True):
    if handle_emergencies:
        emergency_step = create_emergency_announcement_step_if_necessary()
        if emergency_step:
            pipeline_steps.insert(0, emergency_step)

    print(yaml.dump({"steps": pipeline_steps}))


def create_emergency_announcement_step_if_necessary():
    style = "error"
    message, issue_url, last_good_bazel = None, None, None
    try:
        emergency_settings = load_remote_yaml_file(EMERGENCY_FILE_URL)
        message = emergency_settings.get("message")
        issue_url = emergency_settings.get("issue_url")
        last_good_bazel = emergency_settings.get("last_good_bazel")
    except urllib.error.HTTPError as ex:
        message = str(ex)
        style = "warning"

    if not any([message, issue_url, last_good_bazel]):
        return

    text = '<span class="h1">:rotating_light: Emergency :rotating_light:</span>\n'
    if message:
        text += "- {}\n".format(message)
    if issue_url:
        text += '- Please check this <a href="{}">issue</a> for more details.\n'.format(issue_url)
    if last_good_bazel:
        text += (
            "- Default Bazel version is *{}*, "
            "unless the pipeline configuration specifies an explicit version."
        ).format(last_good_bazel)

    return create_step(
        label=":rotating_light: Emergency :rotating_light:",
        commands=[
            'buildkite-agent annotate --append --style={} --context "omg" "{}"'.format(style, text)
        ],
        platform=DEFAULT_PLATFORM,
    )


def calculate_concurrency(platform, base_group, percentage):
    if not base_group or percentage <= 0:
        return None, None

    queue = PLATFORMS[platform].get("queue", "default")
    machine_num = CI_MACHINE_NUM.get(queue)
    if not machine_num:
        raise BuildkiteException(
            f"Queue '{queue}' for platform '{platform}' is not configured in CI_MACHINE_NUM."
        )

    concurrency = max(1, (percentage * machine_num) // 100)
    concurrency_group = f"{base_group}-{queue}"
    return concurrency, concurrency_group


def get_concurrency_settings(platform):
    base_group = os.getenv(CONCURRENCY_GROUP_ENV_VAR, "").strip()
    percentage_str = os.getenv(CI_RESOURCE_PERCENTAGE_ENV_VAR, "").strip()
    if not base_group:
        if percentage_str:
            raise BuildkiteException(
                f"{CI_RESOURCE_PERCENTAGE_ENV_VAR} is set, but {CONCURRENCY_GROUP_ENV_VAR} is missing."
            )
        return None, None

    if percentage_str:
        try:
            percentage = int(percentage_str)
        except ValueError:
            raise BuildkiteException(
                f"Invalid {CI_RESOURCE_PERCENTAGE_ENV_VAR} value: '{percentage_str}'"
            )
    else:
        percentage = DEFAULT_CI_RESOURCE_PERCENTAGE

    return calculate_concurrency(platform, base_group, percentage)


def runner_step(
    platform,
    task,
    task_name=None,
    project_name=None,
    http_config=None,
    file_config=None,
    git_repository=None,
    git_commit=None,
    monitor_flaky_tests=False,
    use_but=False,
    shards=1,
    soft_fail=None,
):
    py = PLATFORMS[platform]["python"]
    command = f"{py} {RUNNER_CMD} --task={quote_arg(platform, task)}"
    if http_config:
        command += " --http_config=" + quote_arg(platform, http_config)
    if file_config:
        command += " --file_config=" + quote_arg(platform, file_config)
    if git_repository:
        command += " --git_repository=" + quote_arg(platform, git_repository)
    if git_commit:
        command += " --git_commit=" + quote_arg(platform, git_commit)
    if monitor_flaky_tests:
        command += " --monitor_flaky_tests"
    if use_but:
        command += " --use_but"
    label = create_label(platform, project_name, task_name=task_name)
    commands = [fetch_ci_scripts_command(), command]
    if "macos" in platform:
        commands = [f"which {py}", f"{py} -V"] + commands
    concurrency, concurrency_group = get_concurrency_settings(platform)
    return create_step(
        label=label,
        commands=commands,
        platform=platform,
        shards=shards,
        soft_fail=soft_fail,
        concurrency=concurrency,
        concurrency_group=concurrency_group,
    )


def fetch_ci_scripts_command():
    return [
        curl_download_command("{0}?{1}".format(SCRIPT_URL, int(time.time())), "bazelci.py"),
        curl_download_command(
            "{0}?{1}".format(METRICS_SCRIPT_URL, int(time.time())), "collect_metrics.py"
        ),
    ]


def fetch_aggregate_incompatible_flags_test_result_command():
    return curl_download_command(
        AGGREGATE_INCOMPATIBLE_TEST_RESULT_URL, "aggregate_incompatible_flags_test_result.py"
    )


def upload_project_pipeline_step(
    project_name, git_repository, http_config, file_config, git_commit=None
):
    pipeline_command = "{0} bazelci.py project_pipeline --project_name={1} --git_repository={2}".format(
        PLATFORMS[DEFAULT_PLATFORM]["python"],
        shlex.quote(project_name),
        shlex.quote(git_repository),
    )
    pipeline_command += " --use_but"
    if http_config:
        pipeline_command += " --http_config=" + shlex.quote(http_config)
    if file_config:
        pipeline_command += " --file_config=" + shlex.quote(file_config)
    if git_commit:
        pipeline_command += " --git_commit=" + shlex.quote(git_commit)
    pipeline_command += " | tee /dev/tty | buildkite-agent pipeline upload --no-interpolation"

    return create_step(
        label="Setup {0}".format(project_name),
        commands=[fetch_ci_scripts_command(), pipeline_command],
        platform=DEFAULT_PLATFORM,
    )


def create_label(platform, project_name, build_only=False, test_only=False, task_name=None):
    if build_only and test_only:
        raise BuildkiteException("build_only and test_only cannot be true at the same time")
    platform_display_name = PLATFORMS[platform]["emoji-name"]

    if build_only:
        label = "Build "
    elif test_only:
        label = "Test "
    else:
        label = ""

    platform_label = (
        "{0} on {1}".format(task_name, platform_display_name)
        if task_name
        else platform_display_name
    )

    if project_name:
        # Update get_project_name_from_job in bazel_auto_sheriff.py if you change
        # the expected format of "Project Foo (Task bar on OS)"
        label += "{0} ({1})".format(project_name, platform_label)
    else:
        label += platform_label

    return label


def bazel_build_step(
    task,
    platform,
    project_name,
    http_config=None,
    file_config=None,
    build_only=False,
    test_only=False,
):
    py = PLATFORMS[platform]["python"]
    pipeline_command = f"{py} {RUNNER_CMD}"
    if build_only:
        pipeline_command += " --build_only --save_but"
    if test_only:
        pipeline_command += " --test_only"
    if http_config:
        pipeline_command += " --http_config=" + quote_arg(platform, http_config)
    if file_config:
        pipeline_command += " --file_config=" + quote_arg(platform, file_config)
    pipeline_command += " --task=" + quote_arg(platform, task)

    step = create_step(
        label=create_label(platform, project_name, build_only, test_only),
        commands=[fetch_ci_scripts_command(), pipeline_command],
        platform=platform,
    )
    # Always try to automatically retry the bazel build step, this will make
    # the publish bazel binaries pipeline more reliable.
    step["retry"] = {
        "automatic": [
            {"exit_status": "*", "limit": 3},
        ]
    }
    return step


def filter_tasks_that_should_be_skipped(
    task_configs,
    pipeline_steps,
    allow_empty=False,
    warn_unmatched=True,
    annotate=True,
    skipped_tasks=None,
):
    skip_tasks = get_skip_tasks()
    if not skip_tasks:
        return task_configs

    task_configs = dict(task_configs)
    actually_skipped = []
    skip_set = set(skip_tasks)
    matched_skip = set()
    for task in list(task_configs.keys()):
        task_config = task_configs[task]
        platform = get_platform_for_task(task, task_config)
        if task in skip_set or platform in skip_set:
            actually_skipped.append(task)
            if skipped_tasks is not None:
                skipped_tasks.append((task, task_config))
            del task_configs[task]
            if task in skip_set:
                matched_skip.add(task)
            if platform in skip_set:
                matched_skip.add(platform)

    unmatched_skip = sorted(skip_set - matched_skip)

    if not task_configs and not allow_empty:
        raise BuildkiteException(
            "Nothing to do since all tasks in the configuration should be skipped."
        )

    if annotate:
        annotations = []
        if actually_skipped:
            annotations.append(
                ("info", "Skipping the following task(s): {}".format(", ".join(actually_skipped)))
            )

        if warn_unmatched and unmatched_skip:
            annotations.append(
                (
                    "warning",
                    (
                        "The following tasks should have been skipped, "
                        "but were not part of the configuration: {}"
                    ).format(", ".join(unmatched_skip)),
                )
            )

        if annotations:
            print_skip_task_annotations(annotations, pipeline_steps)

    return task_configs


def get_skip_tasks():
    value = os.getenv(SKIP_TASKS_ENV_VAR, "")
    return [v.strip() for v in value.split(",") if v.strip()]


def print_skip_task_annotations(annotations, pipeline_steps):
    commands = [
        "buildkite-agent annotate --style={} '{}'  --context 'ctx-{}'".format(s, t, hash(t))
        for s, t in annotations
    ]
    pipeline_steps.append(
        create_step(
            label=":pipeline: Print information about skipped tasks",
            commands=commands,
            platform=DEFAULT_PLATFORM,
        )
    )


def print_bazel_publish_binaries_pipeline(task_configs, http_config, file_config):
    if not task_configs:
        raise BuildkiteException("Bazel publish binaries pipeline configuration is empty.")

    pipeline_steps = create_initial_steps()
    task_configs = filter_tasks_that_should_be_skipped(task_configs, pipeline_steps)

    platforms = [get_platform_for_task(t, tc) for t, tc in task_configs.items()]

    # These are the platforms that the bazel_publish_binaries.yml config is actually building.
    configured_platforms = set(filter(should_publish_binaries_for_platform, platforms))

    # These are the platforms that we want to build and publish according to this script.
    expected_platforms = set(filter(should_publish_binaries_for_platform, PLATFORMS))

    # We can skip this check if we're not on the main branch, because then we're probably
    # building a one-off custom debugging binary anyway.
    if current_branch_is_main_branch():
        missing = expected_platforms.difference(configured_platforms)
        if missing:
            raise BuildkiteException(
                (
                    "Bazel publish binaries pipeline needs to build Bazel for every commit on all publish_binary-enabled platforms. "
                    "Please add jobs for the missing platform(s) to the pipeline config: {}".format(
                        ", ".join(missing)
                    )
                )
            )

    # Build Bazel
    for task, task_config in task_configs.items():
        pipeline_steps.append(
            bazel_build_step(
                task,
                get_platform_for_task(task, task_config),
                "Bazel",
                http_config,
                file_config,
                build_only=True,
            )
        )

    pipeline_steps.append({"wait": None, "continue_on_failure": True})

    # If all builds succeed, publish the Bazel binaries to GCS.
    pipeline_steps.append(
        create_step(
            label="Publish Bazel Binaries",
            commands=[
                fetch_ci_scripts_command(),
                PLATFORMS[DEFAULT_PLATFORM]["python"] + " bazelci.py publish_binaries",
            ],
            platform=DEFAULT_PLATFORM,
        )
    )

    if current_branch_is_main_branch():
        pipeline_steps.append({"wait": None, "continue_on_failure": False})

        pipeline_steps.append(
            create_step(
                label="Update last green commit for Bazel",
                commands=[
                    fetch_ci_scripts_command(),
                    PLATFORMS[DEFAULT_PLATFORM]["python"]
                    + " bazelci.py try_update_last_green_commit",
                ],
                platform=DEFAULT_PLATFORM,
            )
        )

    print_pipeline_steps(pipeline_steps)


def should_publish_binaries_for_platform(platform):
    if platform not in PLATFORMS:
        raise BuildkiteException("Unknown platform '{}'".format(platform))

    return PLATFORMS[platform]["publish_binary"]


def print_disabled_projects_info_box_step():
    info_text = ["Downstream testing is disabled for the following projects :sadpanda:"]
    for project, config in DOWNSTREAM_PROJECTS.items():
        disabled_reason = config.get("disabled_reason", None)
        if disabled_reason:
            info_text.append("* **%s**: %s" % (project, disabled_reason))

    if len(info_text) == 1:
        return None
    return create_step(
        label=":sadpanda:",
        commands=[
            'buildkite-agent annotate --append --style=info "\n' + "\n".join(info_text) + '\n"'
        ],
        platform=DEFAULT_PLATFORM,
    )


def print_incompatible_flags_info_box_step(incompatible_flags_map):
    info_text = ["Build and test with the following incompatible flags:"]

    for flag in incompatible_flags_map:
        info_text.append("* **%s**: %s" % (flag, incompatible_flags_map[flag]))

    if len(info_text) == 1:
        return None
    return create_step(
        label="Incompatible flags info",
        commands=[
            'buildkite-agent annotate --append --style=info "\n' + "\n".join(info_text) + '\n"'
        ],
        platform=DEFAULT_PLATFORM,
    )


def fetch_incompatible_flags():
    """
    Return a list of incompatible flags to be tested. The key is the flag name and the value is its Github URL.
    """
    # If INCOMPATIBLE_FLAGS is set manually, we test those flags, leave the issue URL as "Unknown".
    if "INCOMPATIBLE_FLAGS" in os.environ:
        given_incompatible_flags = {}
        for flag in os.environ["INCOMPATIBLE_FLAGS"].split(","):
            given_incompatible_flags[flag] = "Unknown"
        return given_incompatible_flags

    output = subprocess.check_output(
        [
            # Query for open issues with "incompatible-change" and "migration-ready" label.
            "curl",
            *CURL_FLAGS,
            "https://api.github.com/search/issues?per_page=100&q=repo:bazelbuild/bazel+label:incompatible-change+label:migration-ready+state:open",
        ]
    ).decode("utf-8")
    issue_info = json.loads(output)

    FLAG_PATTERN = re.compile(r"^--[A-Za-z0-9_]+(=[A-Za-z0-9_./@+-]*)?$")
    incompatible_flags = {}
    for issue in issue_info["items"]:
        name = issue["title"].split(":")[0]
        name = name if name.startswith("--") else "--" + name
        url = issue["html_url"]
        if FLAG_PATTERN.fullmatch(name):
            incompatible_flags[name] = url
        else:
            eprint(
                f"{name} is not recognized as an incompatible flag, please modify the issue title "
                f'of {url} to "<incompatible flag name (without --)>:..."'
            )

    return incompatible_flags


def print_bazel_downstream_pipeline(
    task_configs, http_config, file_config, test_disabled_projects, notify
):
    pipeline_steps = create_initial_steps()

    info_box_step = print_disabled_projects_info_box_step()
    if info_box_step is not None:
        pipeline_steps.append(info_box_step)

    if not use_bazelisk_migrate():
        if not task_configs:
            raise BuildkiteException("Bazel downstream pipeline configuration is empty.")
        task_configs = filter_tasks_that_should_be_skipped(task_configs, pipeline_steps)
        for task, task_config in task_configs.items():
            pipeline_steps.append(
                bazel_build_step(
                    task,
                    get_platform_for_task(task, task_config),
                    "Bazel",
                    http_config,
                    file_config,
                    build_only=True,
                )
            )

        pipeline_steps.append("wait")
    else:
        incompatible_flags_map = fetch_incompatible_flags()
        if not incompatible_flags_map:
            step = create_step(
                label="No Incompatible flags info",
                commands=[
                    'buildkite-agent annotate --style=error "No incompatible flag issue is found on github for current version of Bazel." --context "noinc"'
                ],
                platform=DEFAULT_PLATFORM,
            )
            pipeline_steps.append(step)
            print_pipeline_steps(pipeline_steps)
            return

        info_box_step = print_incompatible_flags_info_box_step(incompatible_flags_map)
        if info_box_step is not None:
            pipeline_steps.append(info_box_step)

    for project, config in DOWNSTREAM_PROJECTS.items():
        disabled_reason = config.get("disabled_reason", None)
        # If test_disabled_projects is true, we add configs for disabled projects.
        # If test_disabled_projects is false, we add configs for not disabled projects.
        if (test_disabled_projects and disabled_reason) or (
            not test_disabled_projects and not disabled_reason
        ):
            git_commit = (
                "origin/" + config["git_branch"] if "git_branch" in config else None
            )
            pipeline_steps.append(
                upload_project_pipeline_step(
                    project_name=project,
                    git_repository=config["git_repository"],
                    http_config=config.get("http_config", None),
                    file_config=config.get("file_config", None),
                    git_commit=git_commit,
                )
            )

    if use_bazelisk_migrate():
        current_build_number = os.environ.get("BUILDKITE_BUILD_NUMBER", None)
        if not current_build_number:
            raise BuildkiteException("Not running inside Buildkite")

        pipeline_steps += get_steps_for_aggregating_migration_results(current_build_number, notify)

    if (
        not test_disabled_projects
        and not use_bazelisk_migrate()
        and not get_skip_tasks()
        and current_branch_is_main_branch()
    ):
        # Only update the last green downstream commit in the regular Bazel@HEAD + Downstream pipeline.
        pipeline_steps.append("wait")
        pipeline_steps.append(
            create_step(
                label="Try Update Last Green Downstream Commit",
                commands=[
                    fetch_ci_scripts_command(),
                    PLATFORMS[DEFAULT_PLATFORM]["python"]
                    + " bazelci.py try_update_last_green_downstream_commit",
                ],
                platform=DEFAULT_PLATFORM,
            )
        )

    print_pipeline_steps(pipeline_steps)


def get_steps_for_aggregating_migration_results(current_build_number, notify):
    parts = [
        PLATFORMS[DEFAULT_PLATFORM]["python"],
        "aggregate_incompatible_flags_test_result.py",
        "--build_number=%s" % current_build_number,
    ]
    if notify:
        parts.append("--notify")
    return [
        {"wait": "~", "continue_on_failure": "true"},
        create_step(
            label="Aggregate incompatible flags test result",
            commands=[
                fetch_ci_scripts_command(),
                fetch_aggregate_incompatible_flags_test_result_command(),
                " ".join(parts),
            ],
            platform=DEFAULT_PLATFORM,
        ),
    ]


def bazelci_builds_download_url(platform, git_commit):
    bucket_name = "bazel-testing-builds" if THIS_IS_TESTING else "bazel-builds"
    return "https://storage.googleapis.com/{}/artifacts/{}/{}/bazel".format(
        bucket_name, platform, git_commit
    )


def bazelci_builds_nojdk_download_url(platform, git_commit):
    bucket_name = "bazel-testing-builds" if THIS_IS_TESTING else "bazel-builds"
    return "https://storage.googleapis.com/{}/artifacts/{}/{}/bazel_nojdk".format(
        bucket_name, platform, git_commit
    )


def bazelci_builds_gs_url(platform, git_commit):
    bucket_name = "bazel-testing-builds" if THIS_IS_TESTING else "bazel-builds"
    return "gs://{}/artifacts/{}/{}/bazel".format(bucket_name, platform, git_commit)


def bazelci_builds_nojdk_gs_url(platform, git_commit):
    bucket_name = "bazel-testing-builds" if THIS_IS_TESTING else "bazel-builds"
    return "gs://{}/artifacts/{}/{}/bazel_nojdk".format(bucket_name, platform, git_commit)


def bazelci_latest_build_metadata_url():
    bucket_name = "bazel-testing-builds" if THIS_IS_TESTING else "bazel-builds"
    return "gs://{}/metadata/latest.json".format(bucket_name)


def bazelci_builds_metadata_url(git_commit):
    bucket_name = "bazel-testing-builds" if THIS_IS_TESTING else "bazel-builds"
    return "gs://{}/metadata/{}.json".format(bucket_name, git_commit)


def bazelci_last_green_commit_url(git_repository, pipeline_slug):
    bucket_name = (
        "bazel-builds"
        if THIS_IS_TRUSTED
        else "bazel-testing-builds" if THIS_IS_TESTING else "bazel-untrusted-last-green-commits"
    )
    return "gs://{}/last_green_commit/{}/{}".format(
        bucket_name, git_repository[len("https://") :], pipeline_slug
    )


def bazelci_last_green_downstream_commit_url():
    bucket_name = (
        "bazel-testing-builds" if THIS_IS_TESTING else "bazel-untrusted-last-green-commits"
    )
    return "gs://{}/last_green_commit/downstream_pipeline".format(bucket_name)


def get_last_green_commit_by_url(last_green_commit_url):
    try:
        commit = (
            subprocess.check_output(
                [gsutil_command(), "cat", last_green_commit_url], env=os.environ
            )
            .decode("utf-8")
            .strip()
        )
    except subprocess.CalledProcessError:
        return None
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        eprint(
            f"Warning: ignoring invalid last green commit value from {last_green_commit_url}: "
            f"{commit!r}"
        )
        return None
    return commit


def get_last_green_commit(project_name):
    # If a specific branch is configured for downstream testing, don't use the main branch's last green commit
    if DOWNSTREAM_PROJECTS.get(project_name, {}).get("git_branch"):
        return None
    last_green_commit_url = bazelci_last_green_commit_url(
        DOWNSTREAM_PROJECTS[project_name]["git_repository"],
        DOWNSTREAM_PROJECTS[project_name]["pipeline_slug"],
    )
    return get_last_green_commit_by_url(last_green_commit_url)


def try_update_last_green_commit():
    org_slug = os.getenv("BUILDKITE_ORGANIZATION_SLUG")
    pipeline_slug = os.getenv("BUILDKITE_PIPELINE_SLUG")
    build_number = os.getenv("BUILDKITE_BUILD_NUMBER")
    current_job_id = os.getenv("BUILDKITE_JOB_ID")

    client = BuildkiteClient(org=org_slug, pipeline=pipeline_slug)
    build_info = client.get_build_info(build_number)

    # Find any failing steps other than Buildifier and steps with soft_fail enabled then "try update last green".
    def has_failed(job):
        state = job.get("state")
        # Ignore steps that don't have a state (like "wait").
        return (
            state
            and state != "passed"
            and not job.get("soft_failed")
            and job["id"] != current_job_id
            and RUNNER_CMD in job.get("command", "")  # Only look at test steps
        )

    failing_jobs = [j["name"] for j in build_info["jobs"] if has_failed(j)]
    if failing_jobs:
        raise BuildkiteException(
            "Cannot update last green commit due to {} failing step(s): {}".format(
                len(failing_jobs), ", ".join(failing_jobs)
            )
        )

    git_repository = os.getenv("BUILDKITE_REPO")
    last_green_commit_url = bazelci_last_green_commit_url(git_repository, pipeline_slug)
    update_last_green_commit_if_newer(last_green_commit_url)


def update_last_green_commit_if_newer(last_green_commit_url):
    last_green_commit = get_last_green_commit_by_url(last_green_commit_url)
    current_commit = resolve_revision("HEAD")
    if last_green_commit:
        success = False
        try:
            execute_command(["git", "fetch", "-v", "origin", last_green_commit])
            success = True
        except subprocess.CalledProcessError:
            # If there was an error fetching the commit it typically means
            # that the commit does not exist anymore - due to a force push. In
            # order to recover from that assume that the current commit is the
            # newest commit.
            result = [current_commit]
        finally:
            if success:
                result = (
                    subprocess.check_output(
                        ["git", "rev-list", "%s..%s" % (last_green_commit, current_commit)]
                    )
                    .decode("utf-8")
                    .strip()
                )
    else:
        result = None

    # If current_commit is newer that last_green_commit, `git rev-list A..B` will output a bunch of
    # commits, otherwise the output should be empty.
    if not last_green_commit or result:
        execute_command(
            [
                "echo %s | %s -h 'Cache-Control: no-store' cp - %s"
                % (current_commit, gsutil_command(), last_green_commit_url)
            ],
            shell=True,
        )
    else:
        eprint(
            "Updating abandoned: last green commit (%s) is not older than current commit (%s)."
            % (last_green_commit, current_commit)
        )


def resolve_revision(rev):
    return subprocess.check_output(["git", "rev-parse", rev]).decode("utf-8").strip()


def try_update_last_green_downstream_commit():
    last_green_commit_url = bazelci_last_green_downstream_commit_url()
    update_last_green_commit_if_newer(last_green_commit_url)


def latest_generation_and_build_number():
    generation = None
    output = None
    for attempt in range(5):
        output = subprocess.check_output(
            [gsutil_command(), "stat", bazelci_latest_build_metadata_url()], env=os.environ
        )
        match = re.search("Generation:[ ]*([0-9]+)", output.decode("utf-8"))
        if not match:
            raise BuildkiteException("Couldn't parse generation. gsutil output format changed?")
        generation = match.group(1)

        match = re.search(r"Hash \(md5\):[ ]*([^\s]+)", output.decode("utf-8"))
        if not match:
            raise BuildkiteException("Couldn't parse md5 hash. gsutil output format changed?")
        expected_md5hash = base64.b64decode(match.group(1))

        output = subprocess.check_output(
            [gsutil_command(), "cat", bazelci_latest_build_metadata_url()], env=os.environ
        )
        hasher = hashlib.md5()
        hasher.update(output)
        actual_md5hash = hasher.digest()

        if expected_md5hash == actual_md5hash:
            break
    info = json.loads(output.decode("utf-8"))
    return generation, info["build_number"]


def sha256_hexdigest(filename):
    sha256 = hashlib.sha256()
    with open(filename, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            sha256.update(block)
    return sha256.hexdigest()


def print_shard_summary():
    tmpdir = tempfile.mkdtemp()
    try:
        print_collapsed_group("Fetching test artifacts...")
        all_test_artifacts = get_test_artifacts()
        print_collapsed_group("Downloading & parsing BEP files...")
        perf_stats = []
        for base_task, current_test_artifacts in all_test_artifacts.items():
            failures = []
            for test_artifact in current_test_artifacts:
                local_bep_path = test_artifact.download_bep(tmpdir)
                if not local_bep_path:
                    eprint(
                        f"Skipping step {test_artifact.job_id} since "
                        "{test_artifact.relative_bep_path} could not be downloaded..."
                    )
                    continue

                for test_execution in parse_bep(local_bep_path):
                    for shard in test_execution.shards:
                        perf_stats.append(shard.get_metrics(test_execution.label, test_artifact))

                    if test_execution.overall_status == "PASSED":
                        continue

                    failures.append(
                        test_execution.Format(test_artifact.job_id, test_artifact.is_windows)
                    )

            if failures:
                message = "\n".join(failures)
                execute_command(
                    [
                        "buildkite-agent",
                        "annotate",
                        "--style=error",
                        f"**{base_task} Failures**\n\n{message}",
                        "--context",
                        f"{base_task}",
                    ]
                )

        if perf_stats:
            slowest = sorted(perf_stats, key=lambda x: -x[0])
            message = "\n".join(
                f"{rank}. {tpl[1]}" for rank, tpl in enumerate(slowest[:_SLOWEST_N_TARGETS], 1)
            )
            execute_command(
                [
                    "buildkite-agent",
                    "annotate",
                    "--style=warning",
                    f"**Slowest {_SLOWEST_N_TARGETS} targets**\n\n{message}",
                    "--context",
                    "slowest_targets",
                ]
            )
    except Exception as ex:
        msg = f"Failed to print shard summary: {ex}"
        try:
            execute_command(
                [
                    "buildkite-agent",
                    "annotate",
                    "--style=warning",
                    msg,
                    "--context",
                    "shard_summary_failure",
                ]
            )
        except:
            eprint(msg)
    finally:
        shutil.rmtree(tmpdir)


class NoAliasDumper(yaml.Dumper):
    def ignore_aliases(self, _data):
        return True


def print_configs(configs):
    print(yaml.dump(configs, Dumper=NoAliasDumper))


def get_log_path_for_label(label, shard, total_shards, attempt, total_attempts, is_windows):
    parts = [label.lstrip("/").replace(":", "/")]
    if total_shards > 1:
        parts.append(f"shard_{shard}_of_{total_shards}")
    if total_attempts > 1:
        parts.append(f"test_attempts/attempt_{attempt}.log")
    else:
        parts.append("test.log")

    path = "/".join(parts)
    return path.replace("/", ESCAPED_BACKSLASH) if is_windows else path


def get_test_artifacts():
    org_slug = os.getenv("BUILDKITE_ORGANIZATION_SLUG")
    pipeline_slug = os.getenv("BUILDKITE_PIPELINE_SLUG")
    build_number = os.getenv("BUILDKITE_BUILD_NUMBER")

    client = BuildkiteClient(org=org_slug, pipeline=pipeline_slug)
    build_info = client.get_build_info(build_number)

    paths = collections.defaultdict(list)
    for job in build_info["jobs"]:
        state = job.get("state")
        if not state:  # Wait steps etc.
            continue

        job_name = job.get("name", "")
        # This is a bit hacky, but saves us one API request per job (to check for BUILDKITE_PARALLEL_JOB)
        match = _SHARD_RE.search(job_name)
        base_task = match.group(1) if match else job_name

        relative_bep_path, relative_log_paths = get_test_file_paths(job["id"])
        if not relative_bep_path:
            continue

        ta = TestArtifacts(
            job_id=job["id"],
            job_name=job_name,
            job_url=job.get("web_url"),
            relative_bep_path=relative_bep_path,
            relative_log_paths=relative_log_paths,
        )
        paths[base_task].append(ta)

    return paths


class TestArtifacts:
    def __init__(self, job_id, job_name, job_url, relative_bep_path, relative_log_paths) -> None:
        self.job_id = job_id
        self.job_name = job_name
        self.job_url = job_url
        self.relative_bep_path = relative_bep_path
        self.relative_log_paths = relative_log_paths

    def download_bep(self, dest_dir: str) -> str:
        if not LOG_BUCKET:
            return None

        job_dir = os.path.join(dest_dir, self.job_id)
        os.makedirs(job_dir)

        # We cannot use `buildkite agent download *` since it cannot handle backslashes in Windows artifact paths.
        # Consequently, we just escape all backslashes and download files directly from GCS.
        url = "/".join(
            [LOG_BUCKET, self.job_id, self.relative_bep_path.replace("\\", ESCAPED_BACKSLASH)]
        )
        try:
            return download_file(url, job_dir, _TEST_BEP_FILE)
        except:
            # TODO: handle exception
            return None

    @property
    def is_windows(self) -> bool:
        # Dirty hack
        return "\\" in self.relative_bep_path


def get_test_file_paths(job_id):
    bep_path = None
    log_paths = []

    output = execute_command_and_get_output(
        [
            "buildkite-agent",
            "artifact",
            "search",
            "*",
            "--step",
            job_id,
        ],
        fail_if_nonzero=False,
    ).strip()

    if not output or "no matches found" in output:
        return None, []

    for line in output.split("\n"):
        parts = line.split(" ")
        # Expected format:
        # JOB_ID FILE_PATH TIMESTAMP
        if len(parts) != 3:
            continue

        path = parts[1]
        if path.endswith(_TEST_BEP_FILE):
            bep_path = path
        elif path.endswith(".log"):
            log_paths.append(path)

    return bep_path, log_paths


def format_millis(millis):
    def fmt(ms):
        return "{:.1f}s".format(ms / 1000)

    if len(millis) == 1:
        return fmt(millis[0])

    total = sum(millis)
    return f"{fmt(total)} ({' + '.join(fmt(ms) for ms in millis)})"


def format_test_status(status):
    cls = {"PASSED": "green", "FLAKY": "purple"}.get(status, "red")
    return f"<span class='{cls}'>{status}</span>"


# TODO here and below: use @dataclasses.dataclass(frozen=True) once Python has been updated on Docker machines
class TestAttempt:
    def __init__(self, number, status, millis, root_cause) -> None:
        self.number = number
        self.status = status
        self.millis = millis
        self.root_cause = root_cause


class TestShard:
    def __init__(self, number, total_shards, attempts) -> None:
        self.number = number
        self.total_shards = total_shards
        self.attempts = attempts

    def _get_detailed_overall_status(self):
        counter = collections.Counter([a.status for a in self.attempts])
        passed = counter["PASSED"]
        no_attempts = len(self.attempts)
        if passed == no_attempts:
            return "PASSED", no_attempts, no_attempts
        elif passed and passed < no_attempts:
            return "FLAKY", no_attempts - passed, no_attempts
        elif counter["FAILED"]:
            return "FAILED", counter["FAILED"], no_attempts

        [(status, count)] = counter.most_common(1)
        return status, count, no_attempts

    def get_details(self):
        overall, bad_runs, total_runs = self._get_detailed_overall_status()
        qualifier = "" if not bad_runs else f"{bad_runs} out of "
        runs = f" in {qualifier}{total_runs} runs" if total_runs > 1 else ""
        time = f" in {format_millis(self.attempt_millis)}" if self.attempt_millis else ""
        cause = f" because of {self.root_cause}" if self.root_cause else ""
        return overall, f"{runs}{time}{cause}"

    def get_metrics(self, label, test_artifact):
        total_time = sum(self.attempt_millis)
        shard_info = "" if self.total_shards == 1 else f" (shard {self.number}/{self.total_shards})"
        overall, stats = self.get_details()
        return (
            total_time,
            f"{label}{shard_info} on {test_artifact.job_name}: {format_test_status(overall)} {stats} ([log]({test_artifact.job_url}))",
        )

    @property
    def overall_status(self):
        return self._get_detailed_overall_status()[0]

    @property
    def attempt_millis(self):
        return [a.millis for a in self.attempts]

    @property
    def root_cause(self):
        for a in self.attempts:
            if a.root_cause:
                return a.root_cause


class TestExecution:
    def __init__(self, label, shards) -> None:
        self.label = label
        self.shards = shards

    @property
    def overall_status(self):
        status_set = set(s.overall_status for s in self.shards)
        if len(status_set) > 1:
            for status in (
                "FAILED",
                "TIMEOUT",
                "NO_STATUS",
                "INCOMPLETE",
                "REMOTE_FAILURE",
                "FAILED_TO_BUILD",
                "PASSED",
            ):
                if status in status_set:
                    return status

        return next(iter(status_set))

    @property
    def critical_path(self):
        max_millis = 0
        path = None

        for s in self.shards:
            duration_millis = sum(s.attempt_millis)
            if duration_millis > max_millis:
                max_millis = duration_millis
                path = s.attempt_millis

        return format_millis(path)

    def Format(self, job_id: str, is_windows: bool) -> str:
        def get_log_url_for_shard(s):
            local_log_path = get_log_path_for_label(
                self.label,
                s.number,
                len(self.shards),
                1,
                len(s.attempts),
                is_windows,
            )
            # TODO: check in relative_log_paths if log really exists?
            return os.path.join(LOG_BUCKET, job_id, local_log_path)

        def format_shard(s):
            overall, statistics = s.get_details()
            # There are no per-target log files for FAILED_TO_BUILD tests, so we simply
            # link to the step's test log in this case.
            log = f"#{job_id}" if overall == "FAILED_TO_BUILD" else get_log_url_for_shard(s)
            return f"{format_test_status(overall)} {statistics}: [log]({log})"

        failing_shards = [s for s in self.shards if s.overall_status != "PASSED"]
        if len(failing_shards) == 1:
            [shard] = failing_shards
            # TODO: show log links for failing attempts > 1?
            return f"- {self.label} {format_shard(shard)}"

        shard_info = "\n".join(
            f"  - Shard {s.number}/{len(self.shards)}: {format_shard(s)}" for s in failing_shards
        )
        return f"- {self.label}\n{shard_info}"


def parse_bep(path):
    data = collections.defaultdict(dict)
    for test, shard, attempt, status, millis, root_cause in get_test_results_from_bep(path):
        ta = TestAttempt(number=attempt, status=status, millis=millis, root_cause=root_cause)
        if shard not in data[test]:
            data[test][shard] = []

        data[test][shard].append(ta)

    tests = []
    for test, attempts_per_shard in data.items():
        shards = [
            TestShard(
                number=shard, total_shards=len(data[test]), attempts=attempts_per_shard[shard]
            )
            for shard in sorted(attempts_per_shard.keys())
        ]
        tests.append(TestExecution(label=test, shards=shards))

    return tests


def get_test_results_from_bep(path):
    with open(path, "rt") as f:
        for line in f:
            data = json.loads(line)
            entry = data.get("id", {})
            test_result = entry.get("testResult")
            target_completed = entry.get("targetCompleted")

            if test_result:
                if "testResult" not in data:
                    continue

                yield (
                    test_result["label"],
                    test_result["shard"],
                    test_result["attempt"],
                    data["testResult"]["status"],
                    int(data["testResult"]["testAttemptDurationMillis"]),
                    None,
                )
            elif target_completed:
                # There are no "testResult" events for targets that fail to build,
                # so we have to check for targetCompleted events that have a failureDetail
                # message.
                if data.get("completed", {}).get("failureDetail"):
                    yield (
                        target_completed["label"],
                        1,
                        1,
                        "FAILED_TO_BUILD",
                        0,
                        get_root_cause(data),
                    )


def get_root_cause(bep_event):
    for c in bep_event.get("children", ()):
        for v in c.values():
            if "label" in v:
                return v["label"]


def upload_bazel_binaries():
    """
    Uploads all Bazel binaries to a deterministic URL based on the current Git commit.

    Returns maps of platform names to sha256 hashes of the corresponding bazel and bazel_nojdk binaries.
    """
    bazel_hashes = {}
    bazel_nojdk_hashes = {}
    error = None
    for platform_name, platform in PLATFORMS.items():
        if not should_publish_binaries_for_platform(platform_name):
            continue
        tmpdir = tempfile.mkdtemp()
        try:
            bazel_binary_path = download_bazel_binary(tmpdir, platform_name)
            # One platform that we build on can generate binaries for multiple platforms, e.g.
            # the rockylinux8 platform generates binaries for all the "linux" platform.
            for target_platform_name in platform["publish_binary"]:
                execute_command(
                    [
                        gsutil_command(),
                        "cp",
                        bazel_binary_path,
                        bazelci_builds_gs_url(target_platform_name, os.environ["BUILDKITE_COMMIT"]),
                    ]
                )
                bazel_hashes[target_platform_name] = sha256_hexdigest(bazel_binary_path)

            # Also publish bazel_nojdk binaries.
            bazel_nojdk_binary_path = download_bazel_nojdk_binary(tmpdir, platform_name)
            for target_platform_name in platform["publish_binary"]:
                execute_command(
                    [
                        gsutil_command(),
                        "cp",
                        bazel_nojdk_binary_path,
                        bazelci_builds_nojdk_gs_url(
                            target_platform_name, os.environ["BUILDKITE_COMMIT"]
                        ),
                    ]
                )
                bazel_nojdk_hashes[target_platform_name] = sha256_hexdigest(bazel_nojdk_binary_path)
        except subprocess.CalledProcessError as e:
            eprint(
                "Failured to download and publish Bazel binary for platform {}: {}".format(
                    platform_name, e
                )
            )
            error = e
        finally:
            shutil.rmtree(tmpdir)
    # If we're not on the main branch, we're probably building a custom one-off binary and
    # ignore failures for individual platforms (it's possible that we didn't build binaries
    # for all platforms).
    if error and current_branch_is_main_branch():
        raise error
    return bazel_hashes, bazel_nojdk_hashes


def try_publish_binaries(bazel_hashes, bazel_nojdk_hashes, build_number, expected_generation):
    """
    Uploads the info.json file that contains information about the latest Bazel commit that was
    successfully built on CI.
    """
    now = datetime.datetime.now()
    git_commit = os.environ["BUILDKITE_COMMIT"]
    info = {
        "build_number": build_number,
        "build_time": now.strftime("%d-%m-%Y %H:%M"),
        "git_commit": git_commit,
        "platforms": {},
    }
    for platform, sha256 in bazel_hashes.items():
        info["platforms"][platform] = {
            "url": bazelci_builds_download_url(platform, git_commit),
            "sha256": sha256,
            "nojdk_url": bazelci_builds_nojdk_download_url(platform, git_commit),
            "nojdk_sha256": bazel_nojdk_hashes[platform],
        }
    tmpdir = tempfile.mkdtemp()
    try:
        info_file = os.path.join(tmpdir, "info.json")
        with open(info_file, mode="w", encoding="utf-8") as fp:
            json.dump(info, fp, indent=2, sort_keys=True)

        try:
            execute_command(
                [
                    gsutil_command(),
                    "-h",
                    "x-goog-if-generation-match:" + expected_generation,
                    "-h",
                    "Content-Type:application/json",
                    "cp",
                    info_file,
                    bazelci_latest_build_metadata_url(),
                ]
            )
        except subprocess.CalledProcessError:
            raise BinaryUploadRaceException()

        execute_command(
            [
                gsutil_command(),
                "cp",
                bazelci_latest_build_metadata_url(),
                bazelci_builds_metadata_url(git_commit),
            ]
        )
    finally:
        shutil.rmtree(tmpdir)


def publish_binaries():
    """
    Publish Bazel binaries to GCS.
    """
    current_build_number = os.environ.get("BUILDKITE_BUILD_NUMBER", None)
    if not current_build_number:
        raise BuildkiteException("Not running inside Buildkite")
    current_build_number = int(current_build_number)

    # Upload the Bazel binaries for this commit.
    bazel_hashes, bazel_nojdk_hashes = upload_bazel_binaries()

    # Try to update the info.json with data about our build. This will fail (expectedly) if we're
    # not the latest build. Only do this if we're building binaries from the main branch to avoid
    # accidentally publishing a custom debug build as the "latest" Bazel binary.
    if current_branch_is_main_branch():
        for _ in range(5):
            latest_generation, latest_build_number = latest_generation_and_build_number()

            if current_build_number <= latest_build_number:
                eprint(
                    (
                        "Current build '{0}' is not newer than latest published '{1}'. "
                        + "Skipping publishing of binaries."
                    ).format(current_build_number, latest_build_number)
                )
                break

            try:
                try_publish_binaries(
                    bazel_hashes, bazel_nojdk_hashes, current_build_number, latest_generation
                )
            except BinaryUploadRaceException:
                # Retry.
                continue

            eprint(
                "Successfully updated '{0}' to binaries from build {1}.".format(
                    bazelci_latest_build_metadata_url(), current_build_number
                )
            )
            break
        else:
            raise BuildkiteException("Could not publish binaries, ran out of attempts.")


# This is so that multiline python strings are represented as YAML
# block strings.
def str_presenter(dumper, data):
    if len(data.splitlines()) > 1:  # check for multiline string
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


def log_retry():
    retry = int(os.getenv("BUILDKITE_RETRY_COUNT", "0"))
    if not retry:
        return

    tmpdir = tempfile.mkdtemp()
    print_collapsed_group(f":retry: Logging retry attempt #{retry}")
    try:
        basename = "_".join(
            (
                os.getenv("BUILDKITE_PIPELINE_SLUG"),
                os.getenv("BUILDKITE_BUILD_NUMBER"),
                sanitize_label(os.getenv("BUILDKITE_LABEL")),
                os.getenv("BUILDKITE_RETRY_COUNT"),
            )
        )
        path = os.path.join(tmpdir, f"{basename}.txt")
        with open(path, "wt") as f:
            f.write(f"{os.getenv('BUILDKITE_BUILD_URL')}#{os.getenv('BUILDKITE_JOB_ID')}")

        # Use -n and avoid basename in dest so that we don't need
        # storage.objects.list and storage.objects.delete permissions
        # (https://cloud.google.com/storage/docs/access-control/iam-gsutil).
        execute_command(
            [gsutil_command(), "cp", "-n", path, RETRY_LOGS_BUCKET], capture_stderr=True
        )
    except subprocess.CalledProcessError as ex:
        eprint(f"Failed to log retry attempt: {ex.stderr}")
    except Exception as ex:
        eprint(f"Failed to log retry attempt: {ex}")
    finally:
        try:
            shutil.rmtree(tmpdir)
        except:
            pass


def sanitize_label(label):
    return re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-")


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    yaml.add_representer(str, str_presenter)

    parser = argparse.ArgumentParser(description="Bazel Continuous Integration Script")
    parser.add_argument("--script", type=str)

    subparsers = parser.add_subparsers(dest="subparsers_name")

    bazel_publish_binaries_pipeline = subparsers.add_parser("bazel_publish_binaries_pipeline")
    bazel_publish_binaries_pipeline.add_argument("--file_config", type=str)
    bazel_publish_binaries_pipeline.add_argument("--http_config", type=str)
    bazel_publish_binaries_pipeline.add_argument("--git_repository", type=str)

    bazel_downstream_pipeline = subparsers.add_parser("bazel_downstream_pipeline")
    bazel_downstream_pipeline.add_argument("--file_config", type=str)
    bazel_downstream_pipeline.add_argument("--http_config", type=str)
    bazel_downstream_pipeline.add_argument("--git_repository", type=str)
    bazel_downstream_pipeline.add_argument(
        "--test_disabled_projects", type=bool, nargs="?", const=True
    )
    bazel_downstream_pipeline.add_argument("--notify", type=bool, nargs="?", const=True)

    project_pipeline = subparsers.add_parser("project_pipeline")
    project_pipeline.add_argument("--project_name", type=str)
    project_pipeline.add_argument("--file_config", type=str)
    project_pipeline.add_argument("--http_config", type=str)
    project_pipeline.add_argument("--git_repository", type=str)
    project_pipeline.add_argument(
        "--git_commit", type=str, help="Reset the git repository to this commit after cloning it"
    )
    project_pipeline.add_argument("--monitor_flaky_tests", type=bool, nargs="?", const=True)
    project_pipeline.add_argument("--use_but", type=bool, nargs="?", const=True)
    project_pipeline.add_argument("--notify", type=bool, nargs="?", const=True)
    project_pipeline.add_argument("--print_shard_summary", type=bool, nargs="?", const=True)

    runner = subparsers.add_parser("runner")
    runner.add_argument("--task", action="store", type=str, default="")
    runner.add_argument("--file_config", type=str)
    runner.add_argument("--http_config", type=str)
    runner.add_argument(
        "--overwrite_bazel_version",
        type=str,
        help="Overwrite the bazel version in the config file.",
    )
    runner.add_argument("--git_repository", type=str)
    runner.add_argument(
        "--git_commit", type=str, help="Reset the git repository to this commit after cloning it"
    )
    runner.add_argument(
        "--repo_location",
        type=str,
        help="Use an existing repository instead of cloning from github",
    )
    runner.add_argument("--use_but", type=bool, nargs="?", const=True)
    runner.add_argument("--save_but", type=bool, nargs="?", const=True)
    runner.add_argument("--needs_clean", type=bool, nargs="?", const=True)
    runner.add_argument("--build_only", type=bool, nargs="?", const=True)
    runner.add_argument("--test_only", type=bool, nargs="?", const=True)
    runner.add_argument("--monitor_flaky_tests", type=bool, nargs="?", const=True)

    subparsers.add_parser("publish_binaries")
    subparsers.add_parser("try_update_last_green_commit")
    subparsers.add_parser("try_update_last_green_downstream_commit")
    subparsers.add_parser("print_shard_summary")
    subparsers.add_parser("docker_security_probe")

    print_tasks = subparsers.add_parser("print_tasks")
    print_tasks.add_argument("--file_config", type=str)

    args = parser.parse_args(argv)

    if args.script:
        global SCRIPT_URL
        SCRIPT_URL = args.script

    try:
        if args.subparsers_name == "bazel_publish_binaries_pipeline":
            configs = fetch_configs(args.http_config, args.file_config)
            print_bazel_publish_binaries_pipeline(
                task_configs=configs.get("tasks", None),
                http_config=args.http_config,
                file_config=args.file_config,
            )
        elif args.subparsers_name == "bazel_downstream_pipeline":
            # If USE_BAZELISK_MIGRATE is true, we don't need to fetch task configs for Bazel
            # since we use Bazelisk to fetch Bazel binaries.
            configs = (
                {} if use_bazelisk_migrate() else fetch_configs(args.http_config, args.file_config)
            )
            print_bazel_downstream_pipeline(
                task_configs=configs.get("tasks", None),
                http_config=args.http_config,
                file_config=args.file_config,
                test_disabled_projects=args.test_disabled_projects,
                notify=args.notify,
            )
        elif args.subparsers_name == "project_pipeline":
            # Fetch the repo in case we need to use file_config.
            if args.git_repository:
                git_commit = (
                    args.git_commit
                    if args.git_commit
                    else (
                        get_last_green_commit(args.project_name)
                        if is_downstream_pipeline()
                        else None
                    )
                )
                clone_git_repository(args.git_repository, git_commit, suppress_stdout=True)

            configs = fetch_configs(args.http_config, args.file_config)
            print_project_pipeline(
                configs=configs,
                project_name=args.project_name,
                http_config=args.http_config,
                file_config=args.file_config,
                git_repository=args.git_repository,
                git_commit=args.git_commit,
                monitor_flaky_tests=args.monitor_flaky_tests,
                use_but=args.use_but,
                notify=args.notify,
                print_shard_summary=args.print_shard_summary,
            )
        elif args.subparsers_name == "runner":
            log_retry()
            # Fetch the repo in case we need to use file_config.
            if args.repo_location:
                os.chdir(args.repo_location)
            elif args.git_repository:
                clone_git_repository(args.git_repository, args.git_commit)

            # Maybe overwrite the bazel version for each task, we have to do it before the config expansion.
            bazel_version = args.overwrite_bazel_version
            configs = fetch_configs(args.http_config, args.file_config, bazel_version)
            tasks = configs.get("tasks", {})
            task_config = tasks.get(args.task)
            if not task_config:
                raise BuildkiteException(
                    "No such task '{}' in configuration. Available: {}".format(
                        args.task, ", ".join(tasks)
                    )
                )

            os.environ["BAZELCI_TASK"] = args.task

            platform = get_platform_for_task(args.task, task_config)

            # The value of `BUILDKITE_MESSAGE` defaults to the commit message, which can be too large
            # on Windows, therefore we truncate the value to 1000 characters.
            # See https://github.com/bazelbuild/continuous-integration/issues/1218
            if "BUILDKITE_MESSAGE" in os.environ:
                os.environ["BUILDKITE_MESSAGE"] = os.environ["BUILDKITE_MESSAGE"][:1000]

            # Give user a warning that the bazel version in the config file has been overridden.
            old_bazel = task_config.get("old_bazel")
            if old_bazel:
                new_bazel = task_config.get("bazel")
                print_collapsed_group(
                    f":bazel: Bazel version overridden from {old_bazel} to {new_bazel}"
                )

            execute_commands(
                task_config=task_config,
                platform=platform,
                use_but=args.use_but,
                save_but=args.save_but,
                needs_clean=args.needs_clean,
                build_only=args.build_only,
                test_only=args.test_only,
                monitor_flaky_tests=args.monitor_flaky_tests,
                bazel_version=task_config.get("bazel") or configs.get("bazel"),
            )
        elif args.subparsers_name == "publish_binaries":
            publish_binaries()
        elif args.subparsers_name == "try_update_last_green_commit":
            # Update the last green commit of a project pipeline
            try_update_last_green_commit()
        elif args.subparsers_name == "try_update_last_green_downstream_commit":
            # Update the last green commit of the downstream pipeline
            try_update_last_green_downstream_commit()
        elif args.subparsers_name == "print_shard_summary":
            print_shard_summary()
        elif args.subparsers_name == "docker_security_probe":
            run_docker_security_probe()
        elif args.subparsers_name == "print_tasks":
            print_configs(fetch_configs(None, args.file_config))
        else:
            parser.print_help()
            return 2
    except BuildkiteException as e:
        eprint(str(e))
        return e.exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main())
