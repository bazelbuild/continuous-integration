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
    PR_NUMBER_RE,
    REPO_RE,
    SHA_RE,
    TRUSTED_AUTHOR_ASSOCIATIONS,
    TRUSTED_BOTS,
    append_step_summary,
    is_safe_repo_rel_path,
    is_valid_label_name,
    is_valid_status_context,
    sanitize_untrusted_multiline,
    sanitize_untrusted_str,
    write_github_output,
)

MAX_SCANNED_FILES = 500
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


def gh_api(endpoint):
    res = subprocess.run(
        ["gh", "api", endpoint],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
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


def resolve_commit_sha(sha):
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha.strip()):
        return None
    res = run_git(["rev-parse", "--verify", f"{sha.strip()}^{{commit}}"])
    full = res.stdout.strip() if res.returncode == 0 else ""
    return full if SHA_RE.fullmatch(full) else None


def iter_diff_tree_records(from_sha, to_sha):
    """Parses `git diff-tree -r -M -z` into `(path, prev_path, old_mode, new_mode, status)` tuples."""
    res = run_git(
        ["diff-tree", "-r", "-M", "-z", from_sha, to_sha],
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


def stage_pr_diff(base_sha, head_sha, stage_dir=pathlib.Path("gemini-artifacts/pr")):
    """Stages the PR unified diff (`diff.patch`) and changed-file metadata safely."""
    stage_dir.mkdir(parents=True, exist_ok=True)
    diff_path = stage_dir / "diff.patch"

    records = iter_diff_tree_records(base_sha, head_sha)
    files_truncated = len(records) > MAX_SCANNED_FILES
    status_map = {"A": "added", "D": "removed", "R": "renamed"}

    diff_pathspecs = []
    omitted_notes = []
    changed_files = []
    has_unsafe_paths = False

    for idx, (raw_fn, raw_prev, old_mode, new_mode, st_letter) in enumerate(records):
        is_safe = is_safe_repo_rel_path(raw_fn) and (
            not raw_prev or is_safe_repo_rel_path(raw_prev)
        )
        if not is_safe:
            has_unsafe_paths = True
        record_path = (
            raw_fn if is_safe_repo_rel_path(raw_fn) else sanitize_untrusted_str(raw_fn, max_len=200)
        )
        if not is_safe:
            omitted_notes.append(f"# Unsafe path omitted from diff.patch: {record_path}")
        elif idx < MAX_SCANNED_FILES:
            diff_pathspecs.append(raw_fn)
            if raw_prev and raw_prev != raw_fn:
                diff_pathspecs.append(raw_prev)

        if idx < MAX_SCANNED_FILES or not is_safe:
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

    if files_truncated:
        omitted_notes.append(
            f"# PR touches {len(records)} files (limit {MAX_SCANNED_FILES}); file list truncated."
        )

    diff_body = ""
    if diff_pathspecs:
        diff_res = run_git(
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
                *list(dict.fromkeys(diff_pathspecs)),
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
            f"# Diff truncated at {MAX_DIFF_BYTES} bytes (original size: {len(diff_bytes)} bytes)."
        )

    if omitted_notes:
        diff_body = (
            (diff_body.rstrip("\n") + "\n\n" if diff_body else "")
            + "\n".join(omitted_notes)
            + "\n"
        )
    diff_path.write_text(diff_body, encoding="utf-8")
    return str(diff_path.resolve()), changed_files, files_truncated, diff_truncated, has_unsafe_paths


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


def render_scan_prompt(context_json_str, out_path=pathlib.Path(".gemini/prompt.md")):
    template_path = pathlib.Path(__file__).resolve().parent / "prompt_template.md"
    rendered = template_path.read_text(encoding="utf-8").replace(
        "@{.gemini/context.json}", context_json_str.strip()
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")


def _write_context(data):
    os.makedirs(".gemini", exist_ok=True)
    text = json.dumps(data, indent=2)
    pathlib.Path(".gemini/context.json").write_text(text, encoding="utf-8")
    return text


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
    gemini_api_key_set = os.environ.get("GEMINI_API_KEY_SET", "").strip().lower() == "true"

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

    is_labeled_bypass = (
        event_name == "pull_request_target"
        and event_action == "labeled"
        and bool(bypass_label)
        and event_label == bypass_label
    )
    if event_name == "pull_request_target" and event_action == "labeled" and not is_labeled_bypass:
        safe_lbl = sanitize_untrusted_str(event_label, max_len=60)
        return skip_run(
            f"Skipping PR #{pr_number}: label {safe_lbl!r} is not bypass label {bypass_label!r}.",
            f"Skipped PR #{pr_number} (label `{safe_lbl}` is not bypass label)",
        )

    pr_info = gh_api(f"repos/{repo}/pulls/{pr_number}")
    pr_state = str(pr_info.get("state") or "").strip().lower()
    is_draft = bool(pr_info.get("draft"))
    is_manual = event_name == "workflow_dispatch" or is_labeled_bypass
    if pr_state != "open" or (is_draft and not is_manual):
        return skip_run(
            f"Skipping PR #{pr_number} (state={pr_state}, draft={is_draft}, event={event_name}).",
            f"Skipped PR #{pr_number} (`state={pr_state}`, `draft={is_draft}`)",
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
    author_assoc = sanitize_untrusted_str(pr_info.get("author_association") or "", max_len=40).upper()
    is_trusted = raw_author.strip().lower() in TRUSTED_BOTS or author_assoc in TRUSTED_AUTHOR_ASSOCIATIONS

    base_meta = {
        "repository": repo,
        "pull_request_number": int(pr_number),
        "head_sha": head_sha,
        "run_id": run_id,
        "status_context": status_context,
        "bypass_label": bypass_label,
        "pr_author": sanitize_untrusted_str(raw_author, max_len=80),
        "pr_author_association": author_assoc,
        "trusted_author": is_trusted,
    }

    if is_labeled_bypass:
        if not has_bypass_label:
            return skip_run(
                f"Skipping PR #{pr_number}: bypass label {bypass_label!r} was removed.",
                f"Skipped PR #{pr_number} (bypass label `{bypass_label}` was removed)",
            )
        if not SHA_RE.fullmatch(event_head_sha) or event_head_sha != head_sha:
            return skip_run(
                f"Refusing label bypass on PR #{pr_number}: head SHA mismatch "
                f"(event={event_head_sha[:10]}, live={head_sha[:10]}).",
                f"Skipped label bypass on PR #{pr_number} (PR head changed after labeling)",
            )
        _write_context({**base_meta, "head_sha": event_head_sha, "bypass_reason": "label"})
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
        _write_context({**base_meta, "bypass_reason": "label"})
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

    if is_trusted:
        _write_context({**base_meta, "bypass_reason": "trusted_author"})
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
        _write_context({**base_meta, "missing_api_key": True})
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
    if not resolve_commit_sha(head_sha) or not resolve_commit_sha(base_sha):
        raise RuntimeError(f"Could not resolve base ({base_sha}) or head ({head_sha}) commit locally")

    effective_base_sha = compute_effective_base_sha(base_sha, head_sha)
    diff_path, changed_files, files_truncated, diff_truncated, has_unsafe_paths = stage_pr_diff(
        effective_base_sha, head_sha
    )

    context_json_str = _write_context(
        {
            **base_meta,
            "workspace_root": str(pathlib.Path.cwd().resolve()),
            "base_ref": sanitize_untrusted_str(base_ref, max_len=120),
            "base_sha": effective_base_sha,
            "pr_title": sanitize_untrusted_str(pr_info.get("title") or "", max_len=250),
            "pr_body": sanitize_untrusted_multiline(pr_info.get("body") or "", max_len=3000),
            "files_truncated": files_truncated,
            "diff_truncated": diff_truncated,
            "has_unsafe_paths": has_unsafe_paths,
            "pr_diff_path": diff_path,
            "changed_files": changed_files,
        }
    )
    render_scan_prompt(context_json_str)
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
