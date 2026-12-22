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
"""Prepares context.json and prompt.md for PR security scanning."""

import base64
import json
import os
import pathlib
import re
import subprocess
import sys

import scan_common
from scan_common import (
    DEFAULT_BYPASS_LABEL,
    DEFAULT_STATUS_CONTEXT,
    PR_NUMBER_RE,
    REPO_RE,
    SHA_RE,
    TRUSTED_AUTHOR_ASSOCIATIONS,
    TRUSTED_BOTS,
    append_step_summary,
    build_run_url,
    is_safe_repo_rel_path,
    is_valid_label_name,
    is_valid_status_context,
    parse_notify_mentions,
    parse_trusted_users,
    record_outcome,
    sanitize_untrusted_multiline,
    sanitize_untrusted_str,
    set_commit_status,
    write_github_output,
)

MAX_SCANNED_FILES = 500
MAX_OMITTED_NOTES = 20
MAX_DIFF_BYTES = 512 * 1024
DIFF_CONTEXT_LINES = 10
SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")


def is_safe_git_ref(ref_name):
    if not isinstance(ref_name, str) or not ref_name or len(ref_name) > 256:
        return False
    if not SAFE_GIT_REF_RE.fullmatch(ref_name):
        return False
    return not (
        ref_name.startswith(("-", "/"))
        or ref_name.endswith(("/", ".", ".lock"))
        or ".." in ref_name
        or "@{" in ref_name
        or "//" in ref_name
    )


def gh_api_get(endpoint):
    res = scan_common.gh_api_request("GET", endpoint)
    if res.returncode != 0:
        raise RuntimeError(
            f"gh api {endpoint} failed (exit {res.returncode}): {res.stderr.strip()}"
        )
    return json.loads(res.stdout)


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


def run_git(args, check=False, env=None):
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def read_bounded_git_diff(args, max_bytes, env=None):
    """Streams `git diff` output up to `max_bytes`, terminating early if exceeded."""
    proc = subprocess.Popen(
        ["git", "-c", "core.quotePath=false", *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    chunks = []
    total = 0
    truncated = False
    try:
        while True:
            chunk = proc.stdout.read(min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                truncated = True
                break
    finally:
        if truncated:
            proc.terminate()
        stderr_bytes = proc.stderr.read() if not truncated else b""
        proc.stdout.close()
        proc.stderr.close()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if not truncated and proc.returncode != 0:
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed (exit {proc.returncode}): {stderr_text}")
    raw = b"".join(chunks)[:max_bytes]
    has_nul = b"\x00" in raw
    decode_raw = raw
    if truncated:
        # Avoid flagging valid UTF-8 solely because the byte cap cut a multi-byte sequence.
        for trim in range(1, min(4, len(raw) + 1)):
            byte = raw[-trim]
            if (byte & 0xC0) == 0x80:
                continue
            expected_len = (
                2 if (byte & 0xE0) == 0xC0 else 3 if (byte & 0xF0) == 0xE0 else 4 if (byte & 0xF8) == 0xF0 else 1
            )
            if expected_len > trim:
                decode_raw = raw[:-trim]
            break
    try:
        text = decode_raw.decode("utf-8")
        has_invalid_utf8 = False
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
        has_invalid_utf8 = True
    if has_nul:
        text = text.replace("\x00", "\\x00")
    return text, truncated, has_nul or has_invalid_utf8


def resolve_commit_sha(sha):
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha.strip()):
        return None
    res = run_git(["rev-parse", "--verify", f"{sha.strip()}^{{commit}}"])
    full = res.stdout.strip() if res.returncode == 0 else ""
    return full if SHA_RE.fullmatch(full) else None


def iter_diff_tree_records(from_sha, to_sha):
    """Parses `git diff-tree -r --no-renames -z` into `(path, prev_path, old_mode, new_mode, status)` tuples."""
    res = run_git(
        ["diff-tree", "-r", "--no-renames", "-z", from_sha, to_sha],
        env=_git_fetch_env(),
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"git diff-tree failed for {from_sha[:12]}..{to_sha[:12]} "
            f"(exit {res.returncode}): {res.stderr.strip()}"
        )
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
        st = parts[4][0]
        if st in ("R", "C") and idx + 2 < len(tokens):
            prev_path, path = tokens[idx + 1], tokens[idx + 2]
            idx += 3
        else:
            prev_path, path = "", tokens[idx + 1]
            idx += 2
        if path:
            records.append((path, prev_path, parts[0], parts[1], st))
    return records


def stage_pr_diff(base_sha, head_sha, stage_dir=None):
    """Stages the PR unified diff (`diff.patch`) and changed-file metadata safely."""
    if stage_dir is None:
        stage_dir = pathlib.Path(os.environ.get("SCAN_STAGE_DIR") or ".pr-security-scan-diff")
    stage_dir.mkdir(parents=True, exist_ok=True)
    diff_path = stage_dir / "diff.patch"

    records = iter_diff_tree_records(base_sha, head_sha)
    files_truncated = len(records) > MAX_SCANNED_FILES
    status_map = {"A": "added", "D": "removed", "R": "renamed", "C": "copied", "T": "type_changed"}

    diff_pathspecs = []
    omitted_notes = []
    changed_files = []
    has_unsafe_paths = False
    unsafe_path_count = 0
    has_submodule_changes = False
    deleted_paths = set()

    for idx, (raw_fn, raw_prev, old_mode, new_mode, st_letter) in enumerate(records):
        if st_letter == "D" or new_mode == "000000":
            deleted_paths.add(raw_fn)
        if new_mode == "160000":
            has_submodule_changes = True
        is_safe = is_safe_repo_rel_path(raw_fn) and (
            not raw_prev or is_safe_repo_rel_path(raw_prev)
        )
        if not is_safe:
            has_unsafe_paths = True
            unsafe_path_count += 1
        record_path = (
            raw_fn if is_safe_repo_rel_path(raw_fn) else sanitize_untrusted_str(raw_fn, max_len=200)
        )
        if not is_safe:
            if unsafe_path_count <= MAX_OMITTED_NOTES:
                omitted_notes.append(f"# Unsafe path omitted from diff.patch: {record_path}")
        elif idx < MAX_SCANNED_FILES:
            diff_pathspecs.append(raw_fn)
            if raw_prev and raw_prev != raw_fn:
                diff_pathspecs.append(raw_prev)

        if idx < MAX_SCANNED_FILES:
            entry = {
                "path": record_path,
                "status": status_map.get(st_letter, "modified"),
                "old_mode": old_mode,
                "new_mode": new_mode,
                "is_symlink": old_mode == "120000" or new_mode == "120000",
                "is_submodule": old_mode == "160000" or new_mode == "160000",
            }
            if not is_safe:
                entry["unsafe_path"] = True
            changed_files.append(entry)

    if unsafe_path_count > MAX_OMITTED_NOTES:
        omitted_notes.append(
            f"# ... and {unsafe_path_count - MAX_OMITTED_NOTES} more unsafe path(s) omitted."
        )

    if files_truncated:
        omitted_notes.append(
            f"# PR touches {len(records)} files (limit {MAX_SCANNED_FILES}); file list truncated."
        )

    diff_body = ""
    diff_truncated = False
    has_binary_files = False
    if diff_pathspecs:
        unique_pathspecs = list(dict.fromkeys(diff_pathspecs))
        fetch_env = _git_fetch_env()
        numstat_res = run_git(
            [
                "--literal-pathspecs",
                "diff",
                "--numstat",
                "-z",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                base_sha,
                head_sha,
                "--",
                *unique_pathspecs,
            ],
            env=fetch_env,
        )
        if numstat_res.returncode != 0:
            raise RuntimeError(
                f"git diff --numstat failed for {base_sha[:12]}..{head_sha[:12]} "
                f"(exit {numstat_res.returncode}): {numstat_res.stderr.strip()}"
            )
        binary_paths = set()
        for token in numstat_res.stdout.split("\0"):
            if not token:
                continue
            parts = token.split("\t", 2)
            if len(parts) == 3 and parts[0] == "-" and parts[1] == "-" and parts[2] not in deleted_paths:
                binary_paths.add(parts[2])
        if binary_paths:
            has_binary_files = True
            for entry in changed_files:
                if entry["path"] in binary_paths:
                    entry["is_binary"] = True

        diff_body, diff_truncated, has_binary_diff = read_bounded_git_diff(
            [
                "--literal-pathspecs",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                f"-U{DIFF_CONTEXT_LINES}",
                "-M",
                base_sha,
                head_sha,
                "--",
                *unique_pathspecs,
            ],
            MAX_DIFF_BYTES,
            env=fetch_env,
        )
        if has_binary_diff:
            has_binary_files = True
        if diff_truncated:
            omitted_notes.append(f"# Diff truncated at {MAX_DIFF_BYTES} bytes.")

    if omitted_notes:
        diff_body = (
            (diff_body.rstrip("\n") + "\n\n" if diff_body else "")
            + "\n".join(omitted_notes)
            + "\n"
        )
    diff_path.write_text(diff_body, encoding="utf-8")
    return (
        str(diff_path.resolve()),
        changed_files,
        files_truncated,
        diff_truncated,
        has_unsafe_paths,
        has_binary_files,
        has_submodule_changes,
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


def _state_dir():
    return pathlib.Path(os.environ.get("SCAN_STATE_DIR") or ".pr-security-scan-state")


def render_scan_prompt(context_json_str, out_path=None):
    if out_path is None:
        out_path = _state_dir() / "prompt.md"
    template_path = pathlib.Path(__file__).resolve().parent / "prompt_template.md"
    rendered = template_path.read_text(encoding="utf-8").replace(
        "@{context.json}", context_json_str.strip()
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")


def _write_context(data, out_path=None):
    if out_path is None:
        out_path = _state_dir() / "context.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2)
    out_path.write_text(text, encoding="utf-8")
    return text


def main():
    repo = os.environ["REPOSITORY"].strip()
    pr_number = str(os.environ["PR_NUMBER"]).strip()
    event_name = os.environ.get("EVENT_NAME", "").strip()
    event_action = os.environ.get("EVENT_ACTION", "").strip()
    event_label = os.environ.get("EVENT_LABEL", "").strip()
    run_id = os.environ.get("RUN_ID", "").strip()
    status_context = os.environ.get("STATUS_CONTEXT", DEFAULT_STATUS_CONTEXT).strip()
    bypass_label = os.environ.get("BYPASS_LABEL", DEFAULT_BYPASS_LABEL).strip()
    raw_trusted_users = os.environ.get("TRUSTED_USERS", "")
    gemini_api_key_set = os.environ.get("GEMINI_API_KEY_SET", "").strip().lower() == "true"

    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"Invalid repository identifier: {repo!r}")
    if not PR_NUMBER_RE.fullmatch(pr_number):
        raise ValueError(f"Invalid pull request number: {pr_number!r}")
    if not is_valid_status_context(status_context):
        raise ValueError(f"Invalid status_context: {status_context!r}")
    if bypass_label and not is_valid_label_name(bypass_label):
        raise ValueError(f"Invalid bypass_label: {bypass_label!r}")
    parse_notify_mentions(os.environ.get("NOTIFY_ON_CONCERN", ""))

    def skip_run(log_msg, summary_msg):
        print(log_msg)
        append_step_summary([f"- **Outcome:** ⏭️ {summary_msg}"])
        write_github_output({"should_run": "false", "verdict": "SKIPPED", "commit_status": ""})
        return 0

    is_label_event = event_name == "pull_request_target" and event_action in ("labeled", "unlabeled")
    is_bypass_label_event = is_label_event and bool(bypass_label) and event_label == bypass_label
    if is_label_event and not is_bypass_label_event:
        safe_lbl = sanitize_untrusted_str(event_label, max_len=60)
        return skip_run(
            f"Skipping PR #{pr_number}: {event_action} label {safe_lbl!r} is not bypass label {bypass_label!r}.",
            f"Skipped PR #{pr_number} ({event_action} label `{safe_lbl}` is not bypass label)",
        )
    is_labeled_bypass = is_bypass_label_event and event_action == "labeled"

    pr_info = gh_api_get(f"repos/{repo}/pulls/{pr_number}")
    pr_state = str(pr_info.get("state") or "").strip().lower()
    if pr_state != "open":
        return skip_run(
            f"Skipping PR #{pr_number} (state={pr_state}, event={event_name}).",
            f"Skipped PR #{pr_number} (`state={pr_state}`)",
        )

    base_ref = str((pr_info.get("base") or {}).get("ref") or "").strip()
    base_sha = str((pr_info.get("base") or {}).get("sha") or "").strip()
    head_sha = str((pr_info.get("head") or {}).get("sha") or "").strip()
    if not SHA_RE.fullmatch(head_sha) or not SHA_RE.fullmatch(base_sha):
        raise ValueError(f"Invalid commit SHA from GitHub PR API: base={base_sha!r}, head={head_sha!r}")

    existing_labels = {
        str(lbl.get("name") or "")
        for lbl in (pr_info.get("labels") or [])
        if isinstance(lbl, dict) and lbl.get("name")
    }
    has_bypass_label = bool(bypass_label and bypass_label in existing_labels)

    raw_author = str((pr_info.get("user") or {}).get("login") or "")
    author_type = str((pr_info.get("user") or {}).get("type") or "").strip()
    safe_author = sanitize_untrusted_str(raw_author, max_len=80)
    author_assoc = sanitize_untrusted_str(pr_info.get("author_association") or "", max_len=40).upper()
    run_url = build_run_url(repo, run_id)

    if is_labeled_bypass and not has_bypass_label:
        return skip_run(
            f"Skipping PR #{pr_number}: bypass label {bypass_label!r} was removed.",
            f"Skipped PR #{pr_number} (bypass label `{bypass_label}` was removed)",
        )

    if has_bypass_label:
        set_commit_status(
            repo,
            head_sha,
            state="success",
            context=status_context,
            description=f"Skipped scan: PR has '{bypass_label}' label",
            target_url=run_url,
        )
        record_outcome(
            f"✅ Bypassed scan via manual label `{bypass_label}` (`{head_sha[:10]}`)",
            "BYPASSED",
            status_context,
            "success",
            {"should_run": "false", "pr_number": pr_number},
        )
        return 0

    try:
        extra_trusted_users = parse_trusted_users(raw_trusted_users)
    except ValueError as exc:
        print(f"Invalid TRUSTED_USERS configuration for PR #{pr_number}: {exc}", file=sys.stderr)
        try:
            set_commit_status(
                repo,
                head_sha,
                state="error",
                context=status_context,
                description="Invalid trusted_users workflow configuration",
                target_url=run_url,
            )
        except Exception as status_exc:  # pylint: disable=broad-except
            print(
                f"Warning: could not publish error commit status on PR #{pr_number}: {status_exc}",
                file=sys.stderr,
            )
        record_outcome(
            f"❌ Invalid `trusted_users` configuration (`{exc}`)",
            "CONCERN",
            status_context,
            "error",
            {"should_run": "false", "pr_number": pr_number},
        )
        return 1

    author_lower = raw_author.strip().lower()
    if author_assoc in TRUSTED_AUTHOR_ASSOCIATIONS:
        trust_source = f"author_association={author_assoc}"
    elif author_lower in TRUSTED_BOTS:
        trust_source = "TRUSTED_BOTS"
    elif author_lower in extra_trusted_users and (
        not author_lower.endswith("[bot]") or author_type == "Bot"
    ):
        trust_source = "trusted_users"
    else:
        trust_source = ""

    if trust_source:
        print(f"Skipping PR #{pr_number}: trusted author {safe_author!r} ({trust_source}).")
        set_commit_status(
            repo,
            head_sha,
            state="success",
            context=status_context,
            description=f"Skipped scan: trusted author ({safe_author})",
            target_url=run_url,
        )
        record_outcome(
            f"✅ Skipped scan for trusted author `{safe_author}` "
            f"via `{trust_source}` (`{head_sha[:10]}`)",
            "TRUSTED",
            status_context,
            "success",
            {"should_run": "false", "pr_number": pr_number},
        )
        return 0

    if not gemini_api_key_set:
        set_commit_status(
            repo,
            head_sha,
            state="error",
            context=status_context,
            description="Security scan unavailable: GEMINI_API_KEY is not configured",
            target_url=run_url,
        )
        record_outcome(
            f"⚠️ Skipped PR #{pr_number} (`GEMINI_API_KEY` not configured)",
            "SKIPPED",
            status_context,
            "error",
            {"should_run": "false", "pr_number": pr_number},
        )
        return 0

    try:
        set_commit_status(
            repo,
            head_sha,
            state="pending",
            context=status_context,
            description="Running automated PR security scan...",
            target_url=run_url,
        )
        fetch_pr_refs(base_ref, base_sha, head_sha, pr_number)
        if not resolve_commit_sha(head_sha) or not resolve_commit_sha(base_sha):
            raise RuntimeError(f"Could not resolve base ({base_sha}) or head ({head_sha}) commit locally")

        effective_base_sha = compute_effective_base_sha(base_sha, head_sha)
        (
            diff_path,
            changed_files,
            files_truncated,
            diff_truncated,
            has_unsafe_paths,
            has_binary_files,
            has_submodule_changes,
        ) = stage_pr_diff(effective_base_sha, head_sha)

        context_json_str = _write_context(
            {
                "repository": repo,
                "pull_request_number": int(pr_number),
                "head_sha": head_sha,
                "run_id": run_id,
                "status_context": status_context,
                "bypass_label": bypass_label,
                "pr_author": safe_author,
                "pr_author_association": author_assoc,
                "workspace_root": str(pathlib.Path.cwd().resolve()),
                "base_ref": sanitize_untrusted_str(base_ref, max_len=120),
                "base_sha": effective_base_sha,
                "pr_title": sanitize_untrusted_str(pr_info.get("title") or "", max_len=250),
                "pr_body": sanitize_untrusted_multiline(pr_info.get("body") or "", max_len=3000),
                "files_truncated": files_truncated,
                "diff_truncated": diff_truncated,
                "has_unsafe_paths": has_unsafe_paths,
                "has_binary_files": has_binary_files,
                "has_submodule_changes": has_submodule_changes,
                "pr_diff_path": diff_path,
                "changed_files": changed_files,
            }
        )
        render_scan_prompt(context_json_str)
    except Exception as exc:  # pylint: disable=broad-except
        print(f"Error preparing security scan context for PR #{pr_number}: {exc}", file=sys.stderr)
        try:
            set_commit_status(
                repo,
                head_sha,
                state="error",
                context=status_context,
                description="Failed to prepare PR security scan; manual review required",
                target_url=run_url,
            )
        except Exception as status_exc:  # pylint: disable=broad-except
            print(
                f"Warning: could not publish error commit status on PR #{pr_number}: {status_exc}",
                file=sys.stderr,
            )
        record_outcome(
            f"❌ Failed to prepare PR #{pr_number} security scan (`{exc}`)",
            "CONCERN",
            status_context,
            "error",
            {"should_run": "false", "pr_number": pr_number},
        )
        return 1
    write_github_output({"should_run": "true", "pr_number": pr_number})
    return 0


if __name__ == "__main__":
    sys.exit(main())
