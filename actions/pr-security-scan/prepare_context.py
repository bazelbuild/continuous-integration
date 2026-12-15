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
"""Prepares .gemini/context.json and .gemini/prompt.md for PR security scanning."""

import base64
import json
import os
import pathlib
import re
import subprocess
import sys

from scan_common import (
    DEFAULT_BYPASS_LABEL,
    DEFAULT_STATUS_CONTEXT,
    GITHUB_LOGIN_RE,
    PR_NUMBER_RE,
    REPO_RE,
    SHA_RE,
    TRUSTED_AUTHOR_ASSOCIATIONS,
    TRUSTED_REPO_PERMISSIONS,
    append_step_summary,
    is_safe_repo_rel_path,
    is_valid_label_name,
    is_valid_status_context,
    parse_bool_env,
    parse_trusted_bots,
    sanitize_untrusted_multiline,
    sanitize_untrusted_str,
    write_github_output,
)

MAX_SCANNED_FILES = 500
MAX_STAGED_FILES = 100
MAX_STAGED_FILE_BYTES = 256 * 1024
MAX_DIFF_BYTES = 512 * 1024
MAX_SECURITY_SIGNALS = 40
MAX_COMMITS_IN_CONTEXT = 30

SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")
HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

SENSITIVE_PATH_PATTERNS = (
    (re.compile(r"(?:^|/)(?:\.?bazelrc|[^/]*\.bazelrc|bazel\.rc)$"), "Modifies Bazel rc configuration"),
    (re.compile(r"(?:^|/)\.bazelci/"), "Modifies .bazelci CI configuration"),
    (re.compile(r"(?:^|/)\.buildkite/"), "Modifies .buildkite configuration"),
    (re.compile(r"(?:^|/)buildkite-agent"), "Modifies buildkite-agent path"),
    (re.compile(r"^\.github/(?:workflows|actions)/"), "Modifies GitHub Actions workflow or action"),
    (re.compile(r"(?:^|/)(?:MODULE\.bazel|WORKSPACE(?:\.bazel)?)$"), "Modifies Bazel dependency definition"),
    (re.compile(r"(?:^|/)\.(?:gitattributes|gitmodules)$"), "Modifies Git repository configuration"),
)

DIFF_SIGNAL_PATTERNS = (
    (
        re.compile(
            r"--spawn_strategy(?:\s*=|\s+)(?:local|standalone)\b"
            r"|--strategy(?:=[^ \t'\"`=]+)?(?:\s*=|\s+)(?:local|standalone)\b"
            r"|--sandbox_default_allow_network(?:=true|=1|\s|$)"
            r"|--(?:noincompatible_sandbox_hermetic_tmp\b|incompatible_sandbox_hermetic_tmp=(?:false|0)\b)"
            r"|--(?:remote_cache|remote_executor|bes_backend|credential_helper|google_credentials|action_env|repo_env|test_env)\b"
        ),
        "Bazel sandbox/execution/remote flag in diff",
    ),
    (
        re.compile(
            r"169\.254\.169\.254|metadata\.google\.internal"
            r"|/var/lib/buildkite|\.config/gcloud|gcloud\s+auth|print-access-token"
            r"|GOOGLE_APPLICATION_CREDENTIALS|BUILDKITE_AGENT_ACCESS_TOKEN"
            r"|BUILDKITE_ARTIFACT_UPLOAD_DESTINATION|buildkite-agent"
            r"|/proc/self/environ|storage\.googleapis\.com"
        ),
        "Potential CI/cloud credential, metadata, or storage access in diff",
    ),
    (
        re.compile(
            r"base64\s+(?:-d|--decode)\b"
            r"|(?:curl|wget)\b[^\n]*\|\s*(?:ba)?sh\b"
            r"|/dev/tcp/"
        ),
        "Potential obfuscation or remote payload execution in diff",
    ),
    (
        re.compile(r"\b(?:repository_ctx|module_ctx)\.execute\b|\brepository_ctx\.download(?:_and_extract)?\b"),
        "Bazel repository/module rule host execution or download in diff",
    ),
)

BUILD_SANDBOX_TAG_RE = re.compile(
    r"""["'](?:no-sandbox|local|requires-network|external)["']"""
)


def is_safe_git_ref(ref_name):
    """Returns True if ref_name is safe to pass as a git refspec component."""
    if not isinstance(ref_name, str) or not ref_name or len(ref_name) > 256:
        return False
    if not SAFE_GIT_REF_RE.fullmatch(ref_name):
        return False
    if (
        ref_name.startswith(("-", "/"))
        or ref_name.endswith(("/", ".", ".lock"))
        or ".." in ref_name
        or "@{" in ref_name
        or "//" in ref_name
    ):
        return False
    return True


def gh_api(endpoint, *, paginate=False, optional=False):
    """Calls `gh api` (streaming NDJSON via `--paginate --jq .[]` when `paginate=True`)."""
    cmd = [
        "gh",
        "api",
        *(["--paginate", "--jq", ".[]"] if paginate else []),
        endpoint,
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if res.returncode != 0:
        if optional:
            return [] if paginate else {}
        raise RuntimeError(
            f"gh api {endpoint} failed (exit {res.returncode}): {res.stderr.strip()}"
        )
    if paginate:
        return [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
    return json.loads(res.stdout)


def get_repo_permission(repo, login):
    """Returns the user's lowercase repo permission ('admin', 'write', 'read', 'none'), or ''."""
    login = str(login or "").strip()
    if not login or not GITHUB_LOGIN_RE.fullmatch(login):
        return ""
    data = gh_api(
        f"repos/{repo}/collaborators/{login}/permission",
        optional=True,
    )
    if not isinstance(data, dict) or not data:
        return ""
    return str(data.get("permission") or "").strip().lower()


def _git_fetch_env():
    """Builds an env dict with ephemeral GitHub HTTP auth for git promisor/fetch operations."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        return None
    basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    env = os.environ.copy()
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
    env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
    return env


def run_git(args, cwd=None, check=False, env=None):
    cmd = ["git", "-c", "core.quotePath=false", *args]
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def run_git_bytes(args, cwd=None, check=False, env=None, input_bytes=None):
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=cwd,
        env=env,
        input=input_bytes,
        capture_output=True,
        check=check,
    )


def resolve_commit_sha(sha_prefix):
    if not isinstance(sha_prefix, str) or not SHA_RE.fullmatch(sha_prefix.strip()):
        return None
    res = run_git(["rev-parse", "--verify", f"{sha_prefix.strip()}^{{commit}}"])
    full = res.stdout.strip() if res.returncode == 0 else ""
    return full if SHA_RE.fullmatch(full) else None


def extract_git_blobs_to_dir(path_blob_pairs, dest_dir):
    """Extracts regular non-binary blobs directly via `git cat-file --batch`.

    Reading raw git blob objects by SHA bypasses untrusted `.gitattributes`
    (`export-ignore`, `export-subst`, `filter`, `textconv`) completely and enforces
    per-file size caps before writing to disk.
    """
    entries = []
    seen = set()
    for rel_path, blob_sha in path_blob_pairs:
        if (
            rel_path not in seen
            and is_safe_repo_rel_path(rel_path)
            and isinstance(blob_sha, str)
            and SHA_RE.fullmatch(blob_sha)
        ):
            seen.add(rel_path)
            entries.append((rel_path, blob_sha))
    if not entries or dest_dir.is_symlink():
        return {}

    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root_resolved = dest_dir.resolve()
    fetch_env = _git_fetch_env()

    # Phase 1: check object types and sizes before reading contents into memory.
    batch_input = "".join(f"{blob_sha}\n" for _, blob_sha in entries).encode("ascii")
    check_res = run_git_bytes(
        ["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
        env=fetch_env,
        input_bytes=batch_input,
    )
    if check_res.returncode != 0:
        raise RuntimeError(
            f"git cat-file --batch-check failed (exit {check_res.returncode}): "
            f"{check_res.stderr.decode('utf-8', errors='replace').strip()}"
        )

    check_lines = check_res.stdout.decode("utf-8", errors="replace").splitlines()
    if len(check_lines) != len(entries):
        raise RuntimeError(
            f"git cat-file --batch-check returned {len(check_lines)} lines "
            f"for {len(entries)} requested blobs"
        )

    eligible = []
    for (rel_path, blob_sha), line in zip(entries, check_lines):
        parts = line.split()
        if len(parts) < 3 or parts[1] != "blob" or not parts[2].isdigit():
            raise RuntimeError(
                f"Unexpected git cat-file --batch-check entry for {rel_path!r} ({blob_sha[:12]}): {line!r}"
            )
        obj_size = int(parts[2])
        if obj_size <= MAX_STAGED_FILE_BYTES:
            eligible.append((rel_path, blob_sha))

    if not eligible:
        return {}

    # Phase 2: fetch raw blob bytes for eligible files.
    fetch_input = "".join(f"{blob_sha}\n" for _, blob_sha in eligible).encode("ascii")
    proc = subprocess.Popen(
        ["git", "-c", "core.quotePath=false", "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=fetch_env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    proc.stdin.write(fetch_input)
    proc.stdin.close()

    staged = {}
    try:
        for rel_path, blob_sha in eligible:
            header = proc.stdout.readline().decode("utf-8", errors="replace").rstrip("\r\n")
            parts = header.split()
            if len(parts) < 3 or parts[1] != "blob" or not parts[2].isdigit():
                raise RuntimeError(
                    f"Unexpected git cat-file --batch header for {rel_path!r} ({blob_sha[:12]}): {header!r}"
                )
            obj_size = int(parts[2])
            data = proc.stdout.read(obj_size)
            trailing = proc.stdout.read(1)
            if len(data) != obj_size or trailing != b"\n":
                raise RuntimeError(
                    f"Truncated git cat-file --batch payload for {rel_path!r} ({blob_sha[:12]})"
                )
            if obj_size > MAX_STAGED_FILE_BYTES or b"\x00" in data:
                continue

            target_path = dest_dir / rel_path
            resolved_target = target_path.resolve()
            if not resolved_target.is_relative_to(dest_root_resolved):
                raise RuntimeError(f"Staging path escaped destination root: {rel_path!r}")
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(data)
            staged[rel_path] = str(resolved_target)
    finally:
        stderr_bytes = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        rc = proc.wait()

    if rc != 0:
        raise RuntimeError(
            f"git cat-file --batch failed (exit {rc}): "
            f"{stderr_bytes.decode('utf-8', errors='replace').strip()}"
        )
    return staged


def iter_diff_tree_records(from_sha, to_sha, *, detect_renames=True):
    """Parses `git diff-tree -r -z` records between two tree-ish SHAs.

    Returns a list of `(path, prev_path, old_mode, new_mode, old_sha, new_sha,
    status_letter)` tuples, or None if `diff-tree` fails.
    """
    if not (isinstance(from_sha, str) and SHA_RE.fullmatch(from_sha)):
        return None
    if not (isinstance(to_sha, str) and SHA_RE.fullmatch(to_sha)):
        return None
    flag = "-M" if detect_renames else "--no-renames"
    res = run_git(
        ["diff-tree", "-r", flag, "-z", from_sha, to_sha],
        env=_git_fetch_env(),
    )
    if res.returncode != 0:
        return None
    tokens = res.stdout.split("\0")
    records = []
    idx = 0
    while idx + 1 < len(tokens):
        meta = tokens[idx]
        if not meta.startswith(":"):
            idx += 1
            continue
        parts = meta[1:].split()
        if len(parts) < 5:
            idx += 2
            continue
        st_letter = parts[4][0]
        if st_letter in ("R", "C") and idx + 2 < len(tokens):
            prev_path, path = tokens[idx + 1], tokens[idx + 2]
            idx += 3
        else:
            prev_path, path = "", tokens[idx + 1]
            idx += 2
        if path:
            records.append(
                (path, prev_path, parts[0], parts[1], parts[2], parts[3], st_letter)
            )
    return records


def get_numstat_map(base_sha, head_sha):
    """Returns `{path: (additions, deletions, is_binary)}` from `git diff --numstat -M -z`."""
    res = run_git(
        [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--numstat",
            "-M",
            "-z",
            base_sha,
            head_sha,
        ],
        env=_git_fetch_env(),
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"git diff --numstat failed for {base_sha[:12]}..{head_sha[:12]} "
            f"(exit {res.returncode}): {res.stderr.strip()}"
        )
    if not res.stdout:
        return {}
    tokens = res.stdout.split("\0")
    stats = {}
    idx = 0
    while idx < len(tokens) and tokens[idx]:
        parts = tokens[idx].split("\t", 2)
        if len(parts) != 3:
            idx += 1
            continue
        is_binary = parts[0] == "-" and parts[1] == "-"
        adds = int(parts[0]) if parts[0].isdigit() else 0
        dels = int(parts[1]) if parts[1].isdigit() else 0
        if parts[2] == "" and idx + 2 < len(tokens):
            path = tokens[idx + 2]
            idx += 3
        else:
            path = parts[2]
            idx += 1
        if path:
            stats[path] = (adds, dels, is_binary)
    return stats


def list_git_commits(base_sha, head_sha):
    """Returns `[{"sha": ..., "author": ..., "message": ...}]` for commits in `base_sha..head_sha`."""
    res = run_git(
        [
            "log",
            "--reverse",
            "--format=%H%x00%an%x00%B%x1e",
            f"{base_sha}..{head_sha}",
        ],
        env=_git_fetch_env(),
    )
    if res.returncode != 0 or not res.stdout:
        return []
    commits = []
    for rec in res.stdout.split("\x1e"):
        parts = rec.lstrip("\n").split("\0", 2)
        if len(parts) == 3 and SHA_RE.fullmatch(parts[0].strip()):
            commits.append(
                {
                    "sha": parts[0].strip(),
                    "author": parts[1].strip(),
                    "message": parts[2].strip(),
                }
            )
    return commits


def extract_security_signals(changed_files_info, diff_body):
    """Extracts deterministic high-priority security leads from changed files and diff lines."""
    signals = []
    seen = set()

    def add_signal(text):
        if len(signals) < MAX_SECURITY_SIGNALS and text not in seen:
            seen.add(text)
            signals.append(text)

    for entry in changed_files_info:
        path = sanitize_untrusted_str(entry.get("path") or "", max_len=200)
        if entry.get("unsafe_path"):
            add_signal(f"Unsafe repository-relative file path rejected: `{path}`")
            continue
        if entry.get("is_symlink"):
            add_signal(f"Adds or modifies symlink (mode 120000): `{path}`")
        if entry.get("is_submodule"):
            add_signal(f"Adds or modifies git submodule (mode 160000): `{path}`")
        if entry.get("is_binary"):
            add_signal(f"Adds or modifies binary file: `{path}`")
        if entry.get("new_mode") == "100755" and entry.get("old_mode") != "100755":
            add_signal(f"Adds or sets executable file mode (100755): `{path}`")
        raw_path = str(entry.get("path") or "")
        for regex, label in SENSITIVE_PATH_PATTERNS:
            if regex.search(raw_path):
                add_signal(f"{label}: `{path}`")

    current_file = ""
    old_rem = 0
    new_rem = 0
    for line in (diff_body or "").splitlines():
        if old_rem == 0 and new_rem == 0:
            if line.startswith("diff --git "):
                current_file = ""
                continue
            if line.startswith("+++ b/"):
                current_file = line[len("+++ b/") :]
                continue
            if line == "+++ /dev/null":
                current_file = ""
                continue
            m_hunk = HUNK_HEADER_RE.match(line)
            if m_hunk:
                old_rem = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
                new_rem = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1
                continue
            continue

        if line.startswith("\\"):
            continue
        if line.startswith(" "):
            old_rem = max(0, old_rem - 1)
            new_rem = max(0, new_rem - 1)
            continue
        if line.startswith("-"):
            old_rem = max(0, old_rem - 1)
            continue
        if line.startswith("+"):
            new_rem = max(0, new_rem - 1)
            added = line[1:]
            safe_file = sanitize_untrusted_str(current_file, max_len=200) if current_file else ""
            loc = f" in `{safe_file}`" if safe_file else ""
            for regex, label in DIFF_SIGNAL_PATTERNS:
                if regex.search(added):
                    snippet = sanitize_untrusted_str(added.strip(), max_len=120)
                    add_signal(f"{label}{loc}: {snippet}")
            if (
                current_file
                and (
                    current_file.endswith((".bzl", "/BUILD", "/BUILD.bazel"))
                    or current_file in ("BUILD", "BUILD.bazel")
                )
                and BUILD_SANDBOX_TAG_RE.search(added)
            ):
                snippet = sanitize_untrusted_str(added.strip(), max_len=120)
                add_signal(f"Build/test sandbox-relaxing tag{loc}: {snippet}")
            continue
        # Unexpected line outside strict hunk framing: reset hunk state.
        old_rem = 0
        new_rem = 0

    return signals


def stage_pr_and_base_files(
    base_sha, head_sha, stage_dir=pathlib.Path("gemini-artifacts/pr")
):
    """Stages PR unified diff, head files, and base files safely via `git diff` and `git cat-file`."""
    head_root = stage_dir / "head"
    base_root = stage_dir / "base"
    head_root.mkdir(parents=True, exist_ok=True)
    base_root.mkdir(parents=True, exist_ok=True)
    diff_path = stage_dir / "diff.patch"

    records = iter_diff_tree_records(base_sha, head_sha, detect_renames=True)
    if records is None:
        raise RuntimeError(
            f"git diff-tree failed for {base_sha[:12]}..{head_sha[:12]}"
        )
    files_truncated = len(records) > MAX_SCANNED_FILES
    numstat = get_numstat_map(base_sha, head_sha)
    status_map = {"A": "added", "D": "removed", "R": "renamed"}

    base_blobs_to_stage = []
    head_blobs_to_stage = []
    diff_pathspecs = []
    omitted_notes = []
    changed_files_info = []
    pending_lookup = []
    has_unsafe_paths = False

    for idx, (raw_fn, raw_prev, old_mode, new_mode, old_sha, new_sha, st_letter) in enumerate(
        records
    ):
        status = status_map.get(st_letter, "modified")
        is_safe = is_safe_repo_rel_path(raw_fn) and (
            not raw_prev or is_safe_repo_rel_path(raw_prev)
        )
        if not is_safe:
            has_unsafe_paths = True
        record_path = (
            raw_fn
            if is_safe_repo_rel_path(raw_fn)
            else sanitize_untrusted_str(raw_fn, max_len=200)
        )
        adds, dels, is_binary = numstat.get(raw_fn, (0, 0, False)) if is_safe else (0, 0, False)
        is_symlink = old_mode == "120000" or new_mode == "120000"
        is_submodule = old_mode == "160000" or new_mode == "160000"

        base_lookup = (
            (raw_prev if (status == "renamed" and raw_prev) else raw_fn)
            if is_safe
            else None
        )
        if idx < MAX_STAGED_FILES and is_safe and not is_binary:
            if status != "added" and old_mode in ("100644", "100755"):
                base_blobs_to_stage.append((base_lookup, old_sha))
            if status != "removed" and new_mode in ("100644", "100755"):
                head_blobs_to_stage.append((raw_fn, new_sha))

        if not is_safe:
            omitted_notes.append(f"# Unsafe path omitted from diff.patch: {record_path}")
        elif idx < MAX_SCANNED_FILES:
            diff_pathspecs.append(raw_fn)
            if raw_prev and raw_prev != raw_fn:
                diff_pathspecs.append(raw_prev)

        if idx < MAX_SCANNED_FILES or not is_safe:
            pending_lookup.append(
                (
                    record_path,
                    status,
                    adds,
                    dels,
                    old_mode,
                    new_mode,
                    is_binary,
                    is_symlink,
                    is_submodule,
                    is_safe,
                    raw_fn if is_safe else None,
                    base_lookup,
                )
            )

    if files_truncated:
        omitted_notes.append(
            f"# PR touches {len(records)} files (limit {MAX_SCANNED_FILES}); "
            "file list truncated."
        )

    staged_base = extract_git_blobs_to_dir(base_blobs_to_stage, base_root)
    staged_head = extract_git_blobs_to_dir(head_blobs_to_stage, head_root)

    for (
        record_path,
        status,
        adds,
        dels,
        old_mode,
        new_mode,
        is_binary,
        is_symlink,
        is_submodule,
        is_safe,
        head_key,
        base_key,
    ) in pending_lookup:
        entry = {
            "path": record_path,
            "status": status,
            "additions": adds,
            "deletions": dels,
            "old_mode": old_mode,
            "new_mode": new_mode,
            "is_binary": is_binary,
            "is_symlink": is_symlink,
            "is_submodule": is_submodule,
            "head_file_path": staged_head.get(head_key) if head_key else None,
            "base_file_path": staged_base.get(base_key) if base_key else None,
        }
        if not is_safe:
            entry["unsafe_path"] = True
        changed_files_info.append(entry)

    diff_body = ""
    if diff_pathspecs:
        unique_specs = list(dict.fromkeys(diff_pathspecs))
        diff_res = run_git(
            [
                "--literal-pathspecs",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "-M",
                base_sha,
                head_sha,
                "--",
                *unique_specs,
            ],
            env=_git_fetch_env(),
        )
        if diff_res.returncode != 0:
            raise RuntimeError(
                f"git diff failed for {base_sha[:12]}..{head_sha[:12]} "
                f"(exit {diff_res.returncode}): {diff_res.stderr.strip()}"
            )
        diff_body = diff_res.stdout

    diff_truncated = False
    diff_bytes = diff_body.encode("utf-8", errors="replace")
    if len(diff_bytes) > MAX_DIFF_BYTES:
        diff_truncated = True
        diff_body = diff_bytes[:MAX_DIFF_BYTES].decode("utf-8", errors="ignore")
        omitted_notes.append(
            f"# Diff truncated at {MAX_DIFF_BYTES} bytes (original size: "
            f"{len(diff_bytes)} bytes)."
        )

    if omitted_notes:
        diff_body = (
            (diff_body.rstrip("\n") + "\n\n" if diff_body else "")
            + "\n".join(omitted_notes)
            + "\n"
        )
    diff_path.write_text(diff_body, encoding="utf-8")

    return (
        str(diff_path.resolve()),
        str(head_root.resolve()),
        str(base_root.resolve()),
        changed_files_info,
        diff_body,
        files_truncated,
        diff_truncated,
        has_unsafe_paths,
    )


def fetch_pr_refs(base_ref, base_sha, head_sha, pr_number):
    """Fetches base branch and PR head refs without checking out untrusted PR code."""
    if run_git(["remote", "get-url", "origin"]).returncode != 0:
        return
    fetch_env = _git_fetch_env()
    if not resolve_commit_sha(base_sha):
        if is_safe_git_ref(base_ref):
            run_git(
                [
                    "fetch",
                    "--filter=blob:none",
                    "--no-tags",
                    "origin",
                    f"+refs/heads/{base_ref}:refs/remotes/origin/{base_ref}",
                ],
                env=fetch_env,
            )
        if not resolve_commit_sha(base_sha):
            run_git(
                ["fetch", "--filter=blob:none", "--no-tags", "origin", base_sha],
                env=fetch_env,
            )
    if not resolve_commit_sha(head_sha):
        run_git(
            [
                "fetch",
                "--filter=blob:none",
                "--no-tags",
                "origin",
                f"refs/pull/{pr_number}/head",
            ],
            check=True,
            env=fetch_env,
        )


def compute_effective_base_sha(base_sha, head_sha):
    """Computes git merge-base between base_sha and head_sha, unshallowing if needed."""
    mb_res = run_git(["merge-base", base_sha, head_sha])
    if mb_res.returncode == 0 and SHA_RE.fullmatch(mb_res.stdout.strip()):
        return mb_res.stdout.strip()
    git_dir_res = run_git(["rev-parse", "--git-dir"])
    if git_dir_res.returncode == 0:
        shallow_file = pathlib.Path(git_dir_res.stdout.strip()) / "shallow"
        if shallow_file.is_file() and run_git(["remote", "get-url", "origin"]).returncode == 0:
            run_git(
                ["fetch", "--unshallow", "--filter=blob:none", "--no-tags", "origin"],
                env=_git_fetch_env(),
            )
            mb_res = run_git(["merge-base", base_sha, head_sha])
            if mb_res.returncode == 0 and SHA_RE.fullmatch(mb_res.stdout.strip()):
                return mb_res.stdout.strip()
    return base_sha


def render_scan_prompt(
    context_json_str,
    template_path=None,
    out_path=pathlib.Path(".gemini/prompt.md"),
):
    """Renders .gemini/prompt.md by expanding context.json into prompt_template.md."""
    if template_path is None:
        template_path = pathlib.Path(__file__).resolve().parent / "prompt_template.md"
    if not template_path.is_file():
        return False
    rendered = template_path.read_text(encoding="utf-8").replace(
        "@{.gemini/context.json}", context_json_str.strip()
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")
    return True


def main():
    repo = os.environ["REPOSITORY"].strip()
    pr_number = str(os.environ["PR_NUMBER"]).strip()
    event_name = os.environ.get("EVENT_NAME", "").strip()
    event_action = os.environ.get("EVENT_ACTION", "").strip()
    event_label = os.environ.get("EVENT_LABEL", "").strip()
    event_head_sha = os.environ.get("EVENT_HEAD_SHA", "").strip()
    run_id = os.environ.get("RUN_ID", "").strip()
    status_context = os.environ.get("STATUS_CONTEXT", DEFAULT_STATUS_CONTEXT).strip()
    bypass_label = os.environ.get("BYPASS_LABEL", DEFAULT_BYPASS_LABEL).strip()
    skip_trusted_authors = parse_bool_env(
        os.environ.get("SKIP_TRUSTED_AUTHORS"), default=True
    )
    trusted_bots = parse_trusted_bots(os.environ.get("TRUSTED_BOTS"))
    gemini_api_key_set = parse_bool_env(os.environ.get("GEMINI_API_KEY_SET"), default=False)
    input_context = os.environ.get("INPUT_CONTEXT", "").strip()

    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"Invalid repository identifier: {repo!r}")
    if not PR_NUMBER_RE.fullmatch(pr_number):
        raise ValueError(f"Invalid pull request number: {pr_number!r}")
    if not is_valid_status_context(status_context):
        raise ValueError(f"Invalid status_context: {status_context!r}")
    if bypass_label and not is_valid_label_name(bypass_label):
        raise ValueError(f"Invalid bypass_label: {bypass_label!r}")

    def skip_run(log_msg, summary_msg):
        print(log_msg)
        append_step_summary([f"- **Outcome:** ⏭️ {summary_msg}"])
        write_github_output(
            {
                "should_run": "false",
                "auto_approve": "false",
                "missing_api_key": "false",
                "verdict": "SKIPPED",
                "commit_status": "",
            }
        )
        return 0

    is_labeled_bypass_event = (
        event_name == "pull_request_target"
        and event_action == "labeled"
        and bool(bypass_label)
        and event_label == bypass_label
    )

    if event_name == "pull_request_target" and event_action == "labeled" and not is_labeled_bypass_event:
        safe_lbl = sanitize_untrusted_str(event_label, max_len=60)
        return skip_run(
            f"Skipping PR #{pr_number}: labeled event for {safe_lbl!r} "
            f"does not match bypass_label {bypass_label!r}.",
            f"Skipped PR #{pr_number} (label `{safe_lbl}` is not bypass label)",
        )

    pr_info = gh_api(f"repos/{repo}/pulls/{pr_number}")
    pr_state = str(pr_info.get("state") or "").strip().lower()
    is_draft = bool(pr_info.get("draft"))
    is_manual = event_name == "workflow_dispatch" or is_labeled_bypass_event
    if pr_state != "open" or (is_draft and not is_manual):
        return skip_run(
            f"Skipping PR #{pr_number} (state={pr_state}, draft={is_draft}, event={event_name}).",
            f"Skipped PR #{pr_number} (`state={pr_state}`, `draft={is_draft}`)",
        )

    base_ref = str((pr_info.get("base") or {}).get("ref") or "").strip()
    base_sha = str((pr_info.get("base") or {}).get("sha") or "").strip()
    head_sha = str((pr_info.get("head") or {}).get("sha") or "").strip()
    if not SHA_RE.fullmatch(head_sha):
        raise ValueError(f"Invalid head SHA from GitHub PR API: {head_sha!r}")
    if not SHA_RE.fullmatch(base_sha):
        raise ValueError(f"Invalid base SHA from GitHub PR API: {base_sha!r}")

    existing_labels = [
        str(lbl.get("name") or "")
        for lbl in (pr_info.get("labels") or [])
        if isinstance(lbl, dict) and lbl.get("name")
    ]
    has_bypass_label = bool(bypass_label and bypass_label in existing_labels)

    raw_pr_author = str((pr_info.get("user") or {}).get("login") or "")
    pr_author_assoc = sanitize_untrusted_str(
        pr_info.get("author_association") or "", max_len=40
    ).upper()
    is_trusted_author = (
        raw_pr_author.strip().lower() in trusted_bots
        or pr_author_assoc in TRUSTED_AUTHOR_ASSOCIATIONS
    )
    pr_author_perm = ""
    if skip_trusted_authors and not is_trusted_author:
        pr_author_perm = get_repo_permission(repo, raw_pr_author)
        if pr_author_perm in TRUSTED_REPO_PERMISSIONS:
            is_trusted_author = True

    base_meta = {
        "repository": repo,
        "pull_request_number": int(pr_number),
        "head_sha": head_sha,
        "run_id": run_id,
        "status_context": status_context,
        "bypass_label": bypass_label,
        "has_bypass_label": has_bypass_label,
        "pr_author": sanitize_untrusted_str(raw_pr_author, max_len=80),
        "pr_author_association": pr_author_assoc,
        "pr_author_repo_permission": pr_author_perm,
        "trusted_author": is_trusted_author,
    }

    # Commit-SHA-bound manual bypass: only honor bypass_label when a reviewer
    # applies it right now (`labeled` event) on the exact commit SHA from the
    # webhook event (or on an explicit maintainer `workflow_dispatch`). This
    # prevents force-push TOCTOU races and ensures later `synchronize` commits
    # pushed by untrusted authors are still scanned.
    if is_labeled_bypass_event:
        if not has_bypass_label:
            return skip_run(
                f"Skipping PR #{pr_number}: bypass label {bypass_label!r} is no longer present.",
                f"Skipped PR #{pr_number} (bypass label `{bypass_label}` was removed)",
            )
        if not SHA_RE.fullmatch(event_head_sha):
            return skip_run(
                f"Skipping PR #{pr_number}: missing or invalid EVENT_HEAD_SHA on labeled bypass event.",
                f"Skipped PR #{pr_number} (missing webhook head SHA for label bypass)",
            )
        if event_head_sha != head_sha:
            return skip_run(
                f"Refusing label bypass on PR #{pr_number}: PR head changed after labeling "
                f"(event={event_head_sha[:10]}, live={head_sha[:10]}).",
                f"Skipped label bypass on PR #{pr_number} (PR head changed from `{event_head_sha[:10]}` "
                f"to `{head_sha[:10]}` after labeling)",
            )
        os.makedirs(".gemini", exist_ok=True)
        pathlib.Path(".gemini/context.json").write_text(
            json.dumps({**base_meta, "head_sha": event_head_sha, "bypass_reason": "label"}, indent=2),
            encoding="utf-8",
        )
        print(
            f"PR #{pr_number} received manual bypass label {bypass_label!r} on {event_head_sha[:10]}; "
            f"skipping Gemini scan and marking `{status_context}` as success."
        )
        write_github_output(
            {
                "should_run": "false",
                "auto_approve": "true",
                "missing_api_key": "false",
                "verdict": "BYPASSED",
                "pr_number": pr_number,
            }
        )
        return 0

    if event_name == "workflow_dispatch" and has_bypass_label:
        os.makedirs(".gemini", exist_ok=True)
        pathlib.Path(".gemini/context.json").write_text(
            json.dumps({**base_meta, "bypass_reason": "label"}, indent=2),
            encoding="utf-8",
        )
        print(
            f"PR #{pr_number} has bypass label {bypass_label!r} (manual dispatch); "
            f"skipping Gemini scan and marking `{status_context}` as success."
        )
        write_github_output(
            {
                "should_run": "false",
                "auto_approve": "true",
                "missing_api_key": "false",
                "verdict": "BYPASSED",
                "pr_number": pr_number,
            }
        )
        return 0

    if skip_trusted_authors and is_trusted_author:
        os.makedirs(".gemini", exist_ok=True)
        pathlib.Path(".gemini/context.json").write_text(
            json.dumps({**base_meta, "bypass_reason": "trusted_author"}, indent=2),
            encoding="utf-8",
        )
        safe_author = sanitize_untrusted_str(raw_pr_author, max_len=80)
        print(
            f"Trusted author {safe_author!r} (association={pr_author_assoc!r}, "
            f"permission={pr_author_perm!r}) on PR #{pr_number}; "
            f"skipping Gemini scan and marking `{status_context}` as success."
        )
        write_github_output(
            {
                "should_run": "false",
                "auto_approve": "true",
                "missing_api_key": "false",
                "verdict": "TRUSTED",
                "pr_number": pr_number,
            }
        )
        return 0

    if not gemini_api_key_set:
        os.makedirs(".gemini", exist_ok=True)
        pathlib.Path(".gemini/context.json").write_text(
            json.dumps({**base_meta, "missing_api_key": True}, indent=2),
            encoding="utf-8",
        )
        print(
            f"GEMINI_API_KEY is not configured for untrusted PR #{pr_number}; "
            f"reporting `{status_context}` error (fail-closed)."
        )
        write_github_output(
            {
                "should_run": "false",
                "auto_approve": "false",
                "missing_api_key": "true",
                "pr_number": pr_number,
            }
        )
        return 0

    fetch_pr_refs(base_ref, base_sha, head_sha, pr_number)
    if not resolve_commit_sha(head_sha):
        raise RuntimeError(
            f"Could not resolve PR head commit {head_sha} in local git repository"
        )
    if not resolve_commit_sha(base_sha):
        raise RuntimeError(
            f"Could not resolve PR base commit {base_sha} in local git repository"
        )

    effective_base_sha = compute_effective_base_sha(base_sha, head_sha)
    pr_commits = list_git_commits(effective_base_sha, head_sha)

    (
        pr_diff_path,
        pr_head_root,
        pr_base_root,
        changed_files_info,
        diff_body,
        files_truncated,
        diff_truncated,
        has_unsafe_paths,
    ) = stage_pr_and_base_files(
        base_sha=effective_base_sha,
        head_sha=head_sha,
    )
    security_signals = extract_security_signals(changed_files_info, diff_body)

    serialized_commits = [
        {
            "sha": c["sha"][:40],
            "author": sanitize_untrusted_str(c.get("author") or "", max_len=80),
            "message": sanitize_untrusted_multiline(c.get("message") or "", max_len=1000),
        }
        for c in pr_commits[:MAX_COMMITS_IN_CONTEXT]
    ]

    context_data = {
        **base_meta,
        "workspace_root": str(pathlib.Path.cwd().resolve()),
        "event_name": sanitize_untrusted_str(event_name, max_len=60),
        "event_action": sanitize_untrusted_str(event_action, max_len=60),
        "base_ref": sanitize_untrusted_str(base_ref, max_len=120),
        "base_sha": effective_base_sha,
        "pr_title": sanitize_untrusted_str(pr_info.get("title") or "", max_len=250),
        "pr_body": sanitize_untrusted_multiline(pr_info.get("body") or "", max_len=3000),
        "additional_context": sanitize_untrusted_str(input_context, max_len=1000),
        "files_truncated": files_truncated,
        "diff_truncated": diff_truncated,
        "has_unsafe_paths": has_unsafe_paths,
        "total_commits": len(pr_commits),
        "pr_commits": serialized_commits,
        "security_signals": security_signals,
        "pr_diff_path": pr_diff_path,
        "pr_head_root": pr_head_root,
        "pr_base_root": pr_base_root,
        "changed_files": changed_files_info,
    }

    os.makedirs(".gemini", exist_ok=True)
    context_json_str = json.dumps(context_data, indent=2)
    pathlib.Path(".gemini/context.json").write_text(context_json_str, encoding="utf-8")
    if not render_scan_prompt(context_json_str):
        raise FileNotFoundError(
            "Could not locate prompt_template.md to render .gemini/prompt.md"
        )

    print("Generated .gemini/context.json:")
    print(context_json_str)
    write_github_output(
        {
            "should_run": "true",
            "auto_approve": "false",
            "missing_api_key": "false",
            "pr_number": pr_number,
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
