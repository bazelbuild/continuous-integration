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
# pylint: disable=line-too-long
# pylint: disable=missing-function-docstring
# pylint: disable=unspecified-encoding
# pylint: disable=invalid-name
"""The CI script for Bazel Central Registry Presubmit."""


import argparse
import base64
import json
import os
import pathlib
import re
import shlex
import sys
import subprocess
import shutil
import tempfile
import time
import urllib.parse
import yaml

import bazelci

BCR_REPO_DIR = pathlib.Path(os.getcwd())

# Bazel module name / version character sets, per
# https://bazel.build/external/module#module_name and #version. Anything
# outside these sets is not a name/version Bzlmod itself would ever accept,
# so rejecting it here is safe for legitimate modules and closes every sink
# in this file (shell command construction, generated MODULE.bazel content,
# and the modules/<name>/<version>/ path getters below) to a single choke
# point instead of escaping/quoting at each call site individually.
MODULE_NAME_RE = re.compile(r"^[a-z]([a-z0-9._-]*[a-z0-9])?$")
MODULE_VERSION_RE = re.compile(r"^[A-Za-z0-9]+(?:[._+-][A-Za-z0-9]+)*$")


def is_valid_module_identifier(module_name, module_version):
    return bool(MODULE_NAME_RE.match(module_name)) and bool(
        MODULE_VERSION_RE.match(module_version)
    )

SCRIPT_URL = "https://raw.githubusercontent.com/bazelbuild/continuous-integration/{}/buildkite/bazel-central-registry/bcr_presubmit.py?{}".format(
    bazelci.GITHUB_REF, int(time.time())
)

# The percentage of CI resource that can be used by bcr-presubmit and bcr-compatibility pipelines.
CI_RESOURCE_PERCENTAGE = int(os.environ.get('CI_RESOURCE_PERCENTAGE', -1))


def fetch_bcr_presubmit_py_command():
    return bazelci.curl_download_command(SCRIPT_URL, "bcr_presubmit.py")


class BcrPipelineException(Exception):
    """Raised whenever something goes wrong and we should exit with an error."""


def error(msg):
    bazelci.eprint("\x1b[31mERROR\x1b[0m: {}\n".format(msg))
    raise BcrPipelineException("BCR Presubmit failed!")


def get_target_modules():
    """
    Calculate target modules based on changed files from the main branch.
    """
    # Get the list of changed files compared to the main branch
    output = subprocess.check_output(
        ["git", "diff", "main...HEAD", "--name-only", "-z", "--pretty=format:"]
    )
    modules = set()
    # Matching modules/<name>/<version>/
    # `git diff -z --name-only` delimits affected files with \0 and outputs paths verbatim
    # (without quoting unusual characters), so split on \0 instead of whitespace.
    for line in output.decode("utf-8").split("\0"):
        if not line:
            continue
        s = re.match(r"modules\/([^\/]+)\/([^\/]+)\/", line)
        if s:
            module_name, module_version = s.groups()
            # [^\/]+ only excludes "/", so a crafted PR path can smuggle
            # shell/Starlark metacharacters into module_name/module_version
            # (e.g. quotes, backticks, semicolons) that later get interpolated
            # into generated commands and MODULE.bazel content elsewhere in
            # this file. Reject anything that isn't a name/version Bzlmod
            # itself would accept, rather than trusting the path shape alone.
            if not is_valid_module_identifier(module_name, module_version):
                raise BcrPipelineException(
                    "Invalid module name or version derived from changed path %r: "
                    "module_name=%r module_version=%r"
                    % (line, module_name, module_version)
                )
            modules.add((module_name, module_version))

    return sorted(modules)


def get_modules_with_metadata_change():
    """
    Calculate modules with metadata change from the main branch.
    """
    # Get the list of changed files compared to the main branch
    output = subprocess.check_output(
        ["git", "diff", "main...HEAD", "--name-only", "-z", "--pretty=format:"]
    )
    modules = set()
    # Matching modules/<name>/metadata.json
    for line in output.decode("utf-8").split("\0"):
        if not line:
            continue
        s = re.match(r"modules\/([^\/]+)\/metadata\.json", line)
        if s:
            module_name = s.groups()[0]
            if not MODULE_NAME_RE.match(module_name):
                raise BcrPipelineException(
                    "Invalid module name derived from changed path %r: module_name=%r"
                    % (line, module_name)
                )
            modules.add(module_name)

    return sorted(modules)


def get_metadata_json(module_name):
    return BCR_REPO_DIR.joinpath("modules/%s/metadata.json" % module_name)


def get_presubmit_yml(module_name, module_version):
    return BCR_REPO_DIR.joinpath("modules/%s/%s/presubmit.yml" % (module_name, module_version))


def get_module_dot_bazel(module_name, module_version):
    return BCR_REPO_DIR.joinpath("modules/%s/%s/MODULE.bazel" % (module_name, module_version))


def get_source_json(module_name, module_version):
    return BCR_REPO_DIR.joinpath("modules/%s/%s/source.json" % (module_name, module_version))


def get_patch_file(module_name, module_version, patch):
    return BCR_REPO_DIR.joinpath("modules/%s/%s/patches/%s" % (module_name, module_version, patch))

def get_overlay_file(module_name, module_version, filename):
    return BCR_REPO_DIR.joinpath("modules/%s/%s/overlay/%s" % (module_name, module_version, filename))

def get_anonymous_module_task_config(module_name, module_version, bazel_version=None):
    return bazelci.load_config(http_url=None,
                               file_config=get_presubmit_yml(module_name, module_version),
                               allow_imports=False,
                               bazel_version=bazel_version)

def get_test_module_task_config(module_name, module_version, bazel_version=None):
    orig_presubmit = yaml.safe_load(open(get_presubmit_yml(module_name, module_version), "r"))
    if "bcr_test_module" in orig_presubmit:
        config = orig_presubmit["bcr_test_module"]
        bazelci.maybe_overwrite_bazel_version(bazel_version, config)
        bazelci.expand_task_config(config)
        return config
    return {}


# task_id is the YAML key under tasks: in a module's presubmit.yml, which is
# attacker-controllable on every PR. Restrict the chars we accept and the chars
# we'll embed into a Buildkite command line.
VALID_TASK_ID_RE = re.compile(r"\A[A-Za-z0-9_.\-]+\Z")


def add_presubmit_jobs(module_name, module_version, task_configs, pipeline_steps, is_test_module=False, overwrite_bazel_version=None, low_priority=False):
    for task_id, task_config in task_configs.items():
        if not VALID_TASK_ID_RE.match(task_id):
            raise bazelci.BuildkiteException(
                "Invalid task id %r in %s@%s presubmit.yml: task ids must match %s"
                % (task_id, module_name, module_version, VALID_TASK_ID_RE.pattern)
            )
        platform_name = get_platform(task_id, task_config)
        platform_label = bazelci.PLATFORMS[platform_name]["emoji-name"]
        task_name = task_config.get("name", "")
        label = f"{module_name}@{module_version} - {platform_label} - {task_name}"
        # The bazel version should always be set in the task config due to https://github.com/bazelbuild/bazel-central-registry/pull/1387
        # But fall back to empty string for more robustness.
        bazel_version = task_config.get("bazel", "")
        if bazel_version and not overwrite_bazel_version:
            label = f":bazel:{bazel_version} - {label}"
        command = (
            '%s bcr_presubmit.py %s --module_name=%s --module_version=%s --task=%s %s'
            % (
                bazelci.PLATFORMS[platform_name]["python"],
                "test_module_runner" if is_test_module else "anonymous_module_runner",
                shlex.quote(module_name),
                shlex.quote(module_version),
                shlex.quote(task_id),
                "--overwrite_bazel_version=%s" % overwrite_bazel_version if overwrite_bazel_version else ""
            )
        )
        commands = [bazelci.fetch_ci_scripts_command(), fetch_bcr_presubmit_py_command(), command]
        concurrency, concurrency_group = bazelci.calculate_concurrency(
            platform_name, "bcr-presubmit-test-queue", CI_RESOURCE_PERCENTAGE
        )
        if low_priority:
            queue = bazelci.PLATFORMS[platform_name].get("queue", "default")
            concurrency = 5 if concurrency is None else min(5, concurrency)
            concurrency_group = f"bcr-presubmit-test-queue-{queue}-low-priority"
        pipeline_steps.append(bazelci.create_step(label, commands, platform_name, concurrency=concurrency, concurrency_group=concurrency_group, priority=-100 if low_priority else None))


def get_platform(task_id, task_config):
    original = bazelci.get_platform_for_task(task_id, task_config)
    # TODO(#2272): delete once centos references have been removed
    # from all module configs.
    return original.replace("centos7", "rockylinux8")


def scratch_file(root, relative_path, lines=None, mode="w"):
    """Creates a file under the root directory"""
    if not relative_path:
        return None
    abspath = pathlib.Path(root).joinpath(relative_path)
    with open(abspath, mode) as f:
        if lines:
            for l in lines:
                f.write(l)
                f.write('\n')
    return abspath


def create_anonymous_repo(module_name, module_version, root=None, distdir=None):
    """Create an anonymous Bazel module which depends on the target module."""
    if not root:
        root = pathlib.Path(bazelci.get_repositories_root())
    root.mkdir(exist_ok=True, parents=True)
    scratch_file(root, "WORKSPACE")
    scratch_file(root, "BUILD")
    scratch_file(root, "MODULE.bazel", ["bazel_dep(name = '%s', version = '%s')" % (module_name, module_version)])
    bazelrc = [
        "common --enable_bzlmod",
        "common --registry=%s" % BCR_REPO_DIR.as_uri(),
    ]
    if distdir:
        bazelrc.append("common --distdir=%s" % distdir.as_posix())
    scratch_file(root, ".bazelrc", bazelrc)
    return root


def get_source_artifact_dir(module_name, module_version):
    return f"bcr_sources/{module_name}/{module_version}"


def fetch_source(module_name, module_version):
    """Uploads the module's source archive, so the test jobs don't each download it."""
    with open(get_source_json(module_name, module_version), "r") as f:
        source = json.load(f)
    if "integrity" not in source:
        return
    root = create_anonymous_repo(module_name, module_version)
    # Bazel rejects a repository cache inside the main repo.
    cache = pathlib.Path(tempfile.mkdtemp())
    bazelci.execute_command(["bazel", "--batch"] + bazelci.common_startup_flags()
                            + ["fetch", f"--repository_cache={cache}", "--lockfile_mode=off", "--repo", f"@{module_name}"],
                            cwd=root)
    # Bazel looks an archive up in a --distdir by the base name of its URL.
    artifact = "%s/%s" % (get_source_artifact_dir(module_name, module_version), urllib.parse.urlparse(source["url"]).path.rsplit("/", 1)[-1])
    algorithm, _, digest = source["integrity"].partition("-")
    root.joinpath(artifact).parent.mkdir(parents=True)
    shutil.copy(cache.joinpath("content_addressable", algorithm, base64.b64decode(digest).hex(), "file"), root.joinpath(artifact))
    bazelci.execute_command(["buildkite-agent", "artifact", "upload", artifact], cwd=root)


def download_source(module_name, module_version):
    """Returns a --distdir with the archive fetch_source uploaded, if it did."""
    root = pathlib.Path(tempfile.mkdtemp())
    artifact_dir = get_source_artifact_dir(module_name, module_version)
    # Artifact paths use forward slashes, also on Windows.
    bazelci.execute_command(["buildkite-agent", "artifact", "download", f"{artifact_dir}/*", str(root)], fail_if_nonzero=False)
    distdir = root.joinpath(artifact_dir)
    distdir.mkdir(parents=True, exist_ok=True)
    return distdir


def read(path):
    with open(path, "r") as file:
        return file.read()


def bazel_major_version(version):
    """Returns the leading integer major of a Bazel version, or 0 if there is none.

    Bazelisk allows a "<fork>/" prefix (e.g. "devhusdk/9.3.3-dx.1"); the prefix
    is not part of the version, so it is stripped before parsing.
    """
    version = version.rsplit("/", 1)[-1]
    major = version.split(".", 1)[0]
    return int(major) if major.isdigit() else 0


def prepare_test_module_repo(module_name, module_version, overwrite_bazel_version=None, root=None, suppress_log=False, distdir=None):
    """Prepare the test module repo and the presubmit yml file it should use"""
    suppress_log or bazelci.print_collapsed_group(":information_source: Prepare test module repo")
    if not root:
        root = pathlib.Path(bazelci.get_repositories_root())

    # Prepare the source tree by vendoring the module's repo so we get the exact source tree generated by Bazel.
    # Use the highest Bazel version from the presubmit config rather than
    # "latest", because module graph resolution is version-sensitive (e.g.
    # bazel_tools bundles different dependency versions across Bazel majors).
    if overwrite_bazel_version:
        vendor_bazel_version = overwrite_bazel_version
    else:
        presubmit = yaml.safe_load(open(get_presubmit_yml(module_name, module_version), "r"))
        bazel_versions = set()
        if "matrix" in presubmit and "bazel" in presubmit.get("matrix", {}):
            bazel_versions.update(presubmit["matrix"]["bazel"])
        if "bcr_test_module" in presubmit:
            tm = presubmit["bcr_test_module"]
            if "matrix" in tm and "bazel" in tm.get("matrix", {}):
                bazel_versions.update(tm["matrix"]["bazel"])
        for task_config in presubmit.get("tasks", {}).values():
            if isinstance(task_config, dict) and "bazel" in task_config:
                v = task_config["bazel"]
                if isinstance(v, str) and not v.startswith("$"):
                    bazel_versions.add(v)
        if bazel_versions:
            # Pick the highest major version listed and request its latest minor
            # via "<major>.*". Versions in the matrix may use any of "9.x",
            # "9.0.0", or "9.0.0rc1"; comparing them as strings is not
            # semver-aware (e.g. "10.x" < "9.x" lexicographically). Comparing
            # by leading-integer major fixes that, and the trailing ".*"
            # bazelisk syntax avoids having to pick a specific minor. Unlike
            # ".x", it also matches release candidates, so it still resolves
            # for a major that has no release yet.
            vendor_bazel_version = "%d.*" % max(bazel_major_version(v) for v in bazel_versions)
        else:
            vendor_bazel_version = "latest"
    suppress_log or bazelci.eprint(f"* Preparing test module source with Bazel {vendor_bazel_version}")
    anonymous_module_root = create_anonymous_repo(module_name, module_version, root = root.joinpath(".temp_anonymous_module"), distdir=distdir)

    # vendoring requires plus in repo names, which is off by default in Bazel 7.x, so
    # always pass the --incompatible_use_plus_in_repo_names explicitly
    bazelci.execute_command(["bazel", "--batch"] + bazelci.common_startup_flags()
                            + ["vendor", "--incompatible_use_plus_in_repo_names", "--vendor_dir=./vendor_src", "--repository_cache=", "--lockfile_mode=off", "--repo", f"@{module_name}"],
                            cwd=anonymous_module_root,
                            env={**os.environ, "USE_BAZEL_VERSION": vendor_bazel_version})
    source_root = root.joinpath("module_src")
    suppress_log or bazelci.eprint(f"* Moving vendored module source to {source_root}")
    shutil.move(anonymous_module_root.joinpath(f"vendor_src/{module_name}+"), source_root)

    # Generate the presubmit.yml file for the test module, it should be the content under "bcr_test_module"
    orig_presubmit = yaml.safe_load(open(get_presubmit_yml(module_name, module_version), "r"))
    test_module_presubmit = root.joinpath("presubmit.yml")
    with open(test_module_presubmit, "w") as f:
        yaml.dump(orig_presubmit["bcr_test_module"], f)
    suppress_log or bazelci.eprint("* Generate test module presubmit.yml:\n%s\n" % read(test_module_presubmit))

    # Write necessary options to the .bazelrc file
    test_module_root = source_root.joinpath(orig_presubmit["bcr_test_module"]["module_path"])

    # Check if test_module_root is a directory
    if not test_module_root.is_dir():
        error("The test module directory does not exist in the source archive: %s" % test_module_root)

    scratch_file(test_module_root, ".bazelrc", [
        # .bazelrc may not end with a newline.
        "",
        "common --enable_bzlmod",
        "common --registry=%s" % BCR_REPO_DIR.as_uri(),
        # In case the test module sets --check_direct_dependencies=error and a different Bazel version may trigger the error.
        "common --check_direct_dependencies=warning" if overwrite_bazel_version else "",
    ], mode="a")
    suppress_log or bazelci.eprint("* Append Bzlmod flags to .bazelrc file:\n%s\n" % read(test_module_root.joinpath(".bazelrc")))

    suppress_log or bazelci.eprint("* Test module ready: %s\n" % test_module_root)
    return test_module_root, test_module_presubmit


def run_test(repo_location, task_config_file, task, overwrite_bazel_version=None):
    try:
        return_code = bazelci.main(
            [
                "runner",
                "--task=" + task,
                "--file_config=%s" % task_config_file,
                "--repo_location=%s" % repo_location,
            ] + (["--overwrite_bazel_version=%s" % overwrite_bazel_version] if overwrite_bazel_version else [])
        )
        if return_code == 73 and os.environ.get("ENABLE_BAZELISK_MIGRATE"):
            bazelci.eprint(
            "\n\x1b[31mERROR\x1b[0m: BCR presubmit failed with incompatible flags.\n"
            "Please consider migrating your project for the incompatible flags.\n"
            "You can bypass this test by commenting '@bazel-io skip_check incompatible_flags' in the PR or override the list of flags in your presubmit.yml file.\n"
            "See more details at https://github.com/bazelbuild/bazel-central-registry/blob/main/docs/README.md#testing-incompatible-flags"
            )
        return return_code
    except subprocess.CalledProcessError as e:
        bazelci.eprint(str(e))
        return 1


def validate_existing_modules_are_not_modified():
    # Get all files that are not newly added (Modified, Deleted, Type-changed, etc.).
    # Disable rename detection so renamed files are reported as Deleted at their original path.
    bazelci.print_expanded_group("Checking if existing modules are not modified")
    output = subprocess.check_output(
        [
            "git",
            "diff",
            "main...HEAD",
            "--no-renames",
            # Lowercase 'a' excludes Added (A) files, so git reports all changes to
            # existing files including Modified (M), Deleted (D), and Type-changed (T,
            # e.g. replacing a regular file with a symlink).
            "--diff-filter=a",
            "--name-only",
            "-z",
            "--pretty=format:",
        ]
    )

    # Check if any of the source.json, MODULE.bazel, or patch files are changed for an existing module.
    NO_CHANGE_FILE_PATTERNS = [
        re.compile(r"modules\/([^\/]+)\/([^\/]+)\/source.json"),
        re.compile(r"modules\/([^\/]+)\/([^\/]+)\/MODULE.bazel"),
        re.compile(r"modules\/([^\/]+)\/([^\/]+)\/patches"),
        re.compile(r"modules\/([^\/]+)\/([^\/]+)\/overlay"),
    ]
    changed_modules = []
    for line in output.decode("utf-8").split("\0"):
        if not line:
            continue
        for p in NO_CHANGE_FILE_PATTERNS:
            s = p.match(line)
            if s:
                bazelci.eprint(line, "was changed")
                changed_modules.append(s.groups())
    if changed_modules:
        error("Existing modules should not be changed:\n" + "\n".join([f"{name}@{version}" for name,version in changed_modules]))
    else:
        bazelci.eprint("No existing module was changed.")


def validate_files_outside_of_modules_dir_are_not_modified(
    modules, modules_with_metadata_change=None
):
    # Skip this check when neither modules nor metadata files are changed.
    if not modules and not modules_with_metadata_change:
        return
    bazelci.print_expanded_group("Checking if any file changes outside of modules/")
    output = subprocess.check_output(
        ["git", "diff", "main...HEAD", "--name-only", "-z", "--pretty=format:", ":!modules"]
    ).decode("utf-8")
    changed_files = [f for f in output.split("\0") if f]
    if changed_files:
        error(
            "The following files should not be changed when modifying modules:\n"
            + "\n".join(changed_files)
        )
    else:
        bazelci.eprint("Nothing changed outside of modules/")


def get_labels_from_pr():
    """Get the labels from the PR using Buildkite's environment variable."""

    # This variable is a comma-separated string of label names.
    labels_str = os.environ.get("BUILDKITE_PULL_REQUEST_LABELS")

    if not labels_str:
        # Covers cases where the var is missing (e.g., not a PR build)
        # or is an empty string (no labels).
        return []

    # Split the comma-separated string into a list
    return labels_str.split(',')


def should_bcr_validation_block_presubmit(modules, modules_with_metadata_change, pr_labels):
    bazelci.print_collapsed_group("Running BCR validations:")
    if not modules and not modules_with_metadata_change:
        bazelci.eprint("No modules to validate.")
        return False
    skip_validation_flags = []
    if "skip-source-repo-check" in pr_labels:
        skip_validation_flags.append("--skip_validation=source_repo")
    if "skip-url-stability-check" in pr_labels:
        skip_validation_flags.append("--skip_validation=url_stability")
    if "skip-compatibility-level-check" in pr_labels:
        skip_validation_flags.append("--skip_validation=compatibility_level")
    if any(label in bazelci.PRESUBMIT_AUTO_RUN_LABELS for label in pr_labels):
        skip_validation_flags.append("--skip_validation=presubmit_yml")
    returncode = subprocess.run(
        ["bazel", "run", "//tools:bcr_validation", "--"]
        + [f"--check_metadata={module}" for module in modules_with_metadata_change]
        + [f"--check={name}@{version}" for name, version in modules] + skip_validation_flags,
    ).returncode
    # When a BCR maintainer view is required, the script should return 42.
    if returncode == 42:
        return True
    if returncode != 0:
        raise BcrPipelineException("BCR validation failed!")
    return False


def file_exists_in_main_branch(file_path):
    # Run the git ls-tree command to check for the file in the main branch
    result = subprocess.run(
        ["git", "ls-tree", "-r", "main", "--name-only", file_path],
        capture_output=True, text=True, check=True
    )
    return result.stdout.strip() != ""


VALID_GIT_FILE_MODES = frozenset({"100644", "100755"})


def validate_no_symlinks_in_modules():
    bazelci.print_expanded_group("Checking that modules/ contains no symlinks")
    output = subprocess.check_output(
        ["git", "ls-tree", "-r", "-z", "HEAD", "--", "modules", ".gitmodules"]
    ).decode("utf-8")
    disallowed = []
    for entry in output.split("\0"):
        if not entry:
            continue
        metadata, path = entry.split("\t", 1)
        mode = metadata.split(" ", 1)[0]
        if path == ".gitmodules" or mode not in VALID_GIT_FILE_MODES:
            disallowed.append(f"{path} (mode {mode})")
    if disallowed:
        error(
            "Only regular files are allowed under modules/ (no symlinks or submodules):\n"
            + "\n".join(disallowed)
        )
    else:
        bazelci.eprint("No symlinks or submodules found under modules/.")


def should_wait_bcr_maintainer_review(modules, pr_labels):
    """Validate the changes and decide whether the presubmit should wait for a BCR maintainer review.
    Returns False if all changes look good and the presubmit can proceed.
    Returns True if the changes should block follow up presubmit jobs until a BCR maintainer triggers them.
    Throws an error if the changes violate BCR policies or the BCR validations fail.
    """
    # Reject symlinks under modules/ before inspecting module files.
    validate_no_symlinks_in_modules()

    # If existing modules are changed, fail the presubmit.
    validate_existing_modules_are_not_modified()

    # Get modules with metadata.json changes.
    modules_with_metadata_change = get_modules_with_metadata_change()

    # If files outside of the modules/ directory are changed, fail the presubmit.
    validate_files_outside_of_modules_dir_are_not_modified(modules, modules_with_metadata_change)

    # Run BCR validations on target modules and decide if the presubmit jobs should be blocked.
    return should_bcr_validation_block_presubmit(modules, modules_with_metadata_change, pr_labels)


def get_bazel_version_for_task(config_file, task, overwrite_bazel_version=None):
    """
    Determine the Bazel version to use for a specific task.
    """
    if overwrite_bazel_version:
        return overwrite_bazel_version
    configs = bazelci.fetch_configs(None, config_file)
    task_config = configs.get("tasks", {}).get(task, {})
    bazelci.eprint(f"Task config for '{task}':")
    bazelci.eprint(yaml.dump(task_config, default_flow_style=False))
    bazel_version = task_config.get("bazel", "latest")
    return bazel_version


def fetch_incompatible_flags(module_name, module_version, bazel_version):
    """
    Fetch incompatible flags for a given module and version.
    """
    bazelci.print_collapsed_group(":information_source: Fetching incompatible flags")
    incompatible_flags = []
    for file_path in [get_presubmit_yml(module_name, module_version), BCR_REPO_DIR.joinpath("incompatible_flags.yml")]:
        if file_path.exists():
            with open(file_path, "r") as file:
                data = yaml.safe_load(file)
            if isinstance(data.get("incompatible_flags"), dict):
                for flag, versions in data["incompatible_flags"].items():
                    if bazel_version in versions:
                        incompatible_flags.append(flag)
                bazelci.eprint(f"Fetched incompatible flags from {file_path} for Bazel version {bazel_version}: {incompatible_flags}")
                return incompatible_flags
    return []


def maybe_enable_bazelisk_migrate(module_name, module_version, overwrite_bazel_version, task, config_file):
    # Only try to set up bazelisk --migrate when ENABLE_BAZELISK_MIGRATE is specified.
    # ENABLE_BAZELISK_MIGRATE should be set for the BCR presubmit pipeline but not for the BCR compatibility test pipeline, which also depends on bcr_presubmit.py
    if not os.environ.get("ENABLE_BAZELISK_MIGRATE"):
        return

    bazelci.print_collapsed_group(":triangular_flag_on_post: Set up env vars for incompatible flags test if enabled")
    pr_labels = get_labels_from_pr()
    if "skip-incompatible-flags-test" in pr_labels:
        bazelci.eprint("Skipping incompatible flags test as 'skip-incompatible-flags-test' label is attached to this PR.")
        return

    bazel_version = get_bazel_version_for_task(config_file, task, overwrite_bazel_version)
    incompatible_flags = fetch_incompatible_flags(module_name, module_version, bazel_version)
    if not incompatible_flags:
        bazelci.eprint(f"No incompatible flags found for Bazel version {bazel_version}.")
        return

    os.environ["USE_BAZELISK_MIGRATE"] = "1"
    os.environ["INCOMPATIBLE_FLAGS"] = ",".join(incompatible_flags)
    bazelci.eprint(f"USE_BAZELISK_MIGRATE is set to {os.environ['USE_BAZELISK_MIGRATE']}")
    bazelci.eprint(f"INCOMPATIBLE_FLAGS are set to {os.environ['INCOMPATIBLE_FLAGS']}")


def maybe_prepend_pr_security_scan_block_step(pipeline_steps):
    """Prepend a PR security scan block step when required and not bypassed."""
    if (
        not pipeline_steps
        or not bazelci.require_pr_security_scan()
        or not bazelci.is_pull_request()
        or bazelci.has_presubmit_auto_run_label()
    ):
        return False
    security_block_step = bazelci.create_pr_security_scan_block_step()
    if security_block_step:
        pipeline_steps.insert(0, security_block_step)
        return True
    return False


def upload_jobs_to_pipeline(pipeline_steps):
    """Upload jobs to Buildkite in batches."""
    BATCH_SIZE = 2000

    # Steps don't wait for block or wait steps from an earlier upload, so if
    # we need multiple batches, make each step depend on the last of them
    # explicitly. A step with depends_on would skip a wait step, so it has to
    # depend on the wait step too.
    if len(pipeline_steps) > BATCH_SIZE:
        key = None
        for step in pipeline_steps:
            if "block" in step:
                key = step.setdefault("key", "wait_for_approval")
            elif "wait" in step:
                key = step.setdefault("key", "wait_for_sources")
            elif key:
                step["depends_on"] = key

    for i in range(0, len(pipeline_steps), BATCH_SIZE):
        batch = pipeline_steps[i:i + BATCH_SIZE]
        # Upload the batch to Buildkite
        bazelci.eprint(f"Uploading batch {i // BATCH_SIZE + 1} of {len(pipeline_steps) // BATCH_SIZE + 1}")
        try:
            subprocess.run(
                ["buildkite-agent", "pipeline", "upload", "--no-interpolation"],
                input=yaml.dump({"steps": batch}).encode(),
                check=True,
            )
        except subprocess.CalledProcessError as e:
            error(f"Failed to upload batch {i // BATCH_SIZE + 1} to Buildkite: {e}")


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(description="Bazel Central Registry Presubmit Test Generator")

    subparsers = parser.add_subparsers(dest="subparsers_name")

    subparsers.add_parser("bcr_presubmit")

    fetch_source_parser = subparsers.add_parser("fetch_source")
    fetch_source_parser.add_argument("--module_name", type=str)
    fetch_source_parser.add_argument("--module_version", type=str)

    anonymous_module_runner = subparsers.add_parser("anonymous_module_runner")
    anonymous_module_runner.add_argument("--module_name", type=str)
    anonymous_module_runner.add_argument("--module_version", type=str)
    anonymous_module_runner.add_argument("--overwrite_bazel_version", type=str)
    anonymous_module_runner.add_argument("--task", type=str)

    test_module_runner = subparsers.add_parser("test_module_runner")
    test_module_runner.add_argument("--module_name", type=str)
    test_module_runner.add_argument("--module_version", type=str)
    test_module_runner.add_argument("--overwrite_bazel_version", type=str)
    test_module_runner.add_argument("--task", type=str)

    args = parser.parse_args(argv)

    if args.subparsers_name == "bcr_presubmit":
        modules = get_target_modules()
        if not modules:
            bazelci.eprint("No target module versions detected in this branch!")

        pr_labels = get_labels_from_pr()
        wait_bcr_maintainer_review = should_wait_bcr_maintainer_review(modules, pr_labels)
        low_priority = "low-ci-priority" in pr_labels
        # BCR checkouts from before the script was added don't have the check.
        check_toolchain_registrations = (
            "skip-toolchain-registrations-check" not in pr_labels
            and BCR_REPO_DIR.joinpath("tools", "toolchain_registrations.py").exists()
        )
        pipeline_steps = []
        fetch_source_steps = []
        for module_name, module_version in modules:
            platform_name = bazelci.DEFAULT_PLATFORM
            command = '%s bcr_presubmit.py fetch_source --module_name="%s" --module_version="%s"' % (bazelci.PLATFORMS[platform_name]["python"], module_name, module_version)
            step = bazelci.create_step(f"{module_name}@{module_version} - fetch source", [bazelci.fetch_ci_scripts_command(), fetch_bcr_presubmit_py_command(), command], platform_name)
            # If this fails, the test jobs download the archive themselves.
            step["soft_fail"] = True
            fetch_source_steps.append(step)

            previous_size = len(pipeline_steps)
            configs = get_anonymous_module_task_config(module_name, module_version)
            add_presubmit_jobs(module_name, module_version, configs.get("tasks", {}), pipeline_steps, low_priority=low_priority)
            configs = get_test_module_task_config(module_name, module_version)
            add_presubmit_jobs(module_name, module_version, configs.get("tasks", {}), pipeline_steps, is_test_module=True, low_priority=low_priority)

            if len(pipeline_steps) == previous_size:
                error("No pipeline steps generated for %s@%s. Please check the configuration." % (module_name, module_version))

            if check_toolchain_registrations:
                # Fails if the module's non-dev toolchain registrations are for types it doesn't own.
                platform_name = bazelci.DEFAULT_PLATFORM
                command = '%s tools/toolchain_registrations.py --check="%s@%s"' % (bazelci.PLATFORMS[platform_name]["python"], module_name, module_version)
                concurrency, concurrency_group = bazelci.calculate_concurrency(platform_name, "bcr-presubmit-test-queue", CI_RESOURCE_PERCENTAGE)
                pipeline_steps.append(bazelci.create_step(f"{module_name}@{module_version} - toolchain registrations", [command], platform_name, concurrency=concurrency, concurrency_group=concurrency_group))

        if fetch_source_steps:
            pipeline_steps = fetch_source_steps + [{"wait": None, "continue_on_failure": True}] + pipeline_steps
        if (
            not maybe_prepend_pr_security_scan_block_step(pipeline_steps)
            and wait_bcr_maintainer_review
        ):
            pipeline_steps.insert(
                0, {"block": "Wait on BCR maintainer review", "blocked_state": "running"}
            )

        upload_jobs_to_pipeline(pipeline_steps)
    elif args.subparsers_name == "fetch_source":
        fetch_source(args.module_name, args.module_version)
    elif args.subparsers_name == "anonymous_module_runner":
        repo_location = create_anonymous_repo(args.module_name, args.module_version, distdir=download_source(args.module_name, args.module_version))
        config_file = get_presubmit_yml(args.module_name, args.module_version)
        maybe_enable_bazelisk_migrate(args.module_name, args.module_version, args.overwrite_bazel_version, args.task, config_file)
        return run_test(repo_location, config_file, args.task, args.overwrite_bazel_version)
    elif args.subparsers_name == "test_module_runner":
        repo_location, config_file = prepare_test_module_repo(args.module_name, args.module_version, args.overwrite_bazel_version, distdir=download_source(args.module_name, args.module_version))
        maybe_enable_bazelisk_migrate(args.module_name, args.module_version, args.overwrite_bazel_version, args.task, config_file)
        return run_test(repo_location, config_file, args.task, args.overwrite_bazel_version)
    else:
        parser.print_help()
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
