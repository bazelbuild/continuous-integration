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
"""Shared constants, sanitizers, and helpers for PR security scanning."""

import json
import os
import re
import subprocess

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PR_NUMBER_RE = re.compile(r"^[1-9]\d*$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
GITHUB_MENTION_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9_-]{0,37}[A-Za-z0-9])?"
    r"(?:/[A-Za-z0-9](?:[A-Za-z0-9_-]{0,98}[A-Za-z0-9])?)?$"
)
GITHUB_USER_RE = re.compile(
    r"^(?!.*--)[A-Za-z0-9](?:[A-Za-z0-9_-]{0,37}[A-Za-z0-9])?(?:\[bot\])?$",
    re.IGNORECASE | re.ASCII,
)

TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
TRUSTED_BOTS = frozenset({"bazel-io", "bazel-skybot"})

DEFAULT_STATUS_CONTEXT = "bazelci/security-scan"
DEFAULT_BYPASS_LABEL = "presubmit-auto-run"
STEP_SUMMARY_HEADER = "### 🛡️ Gemini PR Security Scan"
GUARDRAIL_BANNER_PREFIX = "> ⚠️ **Automated Guardrail:**"

MAX_LABEL_LENGTH = 50
MAX_STATUS_CONTEXT_LENGTH = 100
MAX_STATUS_DESCRIPTION_LENGTH = 140


def _is_valid_non_control_str(value, max_len):
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped or len(stripped) > max_len:
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped)


def is_valid_label_name(label):
    return _is_valid_non_control_str(label, MAX_LABEL_LENGTH)


def is_valid_status_context(context):
    return _is_valid_non_control_str(context, MAX_STATUS_CONTEXT_LENGTH)


def parse_notify_mentions(raw):
    """Parses comma- or whitespace-separated GitHub users or org/team slugs into `@handle`s."""
    if not raw or not str(raw).strip():
        return ()
    mentions = []
    seen = set()
    for token in re.split(r"[\s,]+", str(raw).strip()):
        if not token:
            continue
        handle = token[1:] if token.startswith("@") else token
        if not GITHUB_MENTION_RE.fullmatch(handle):
            raise ValueError(f"Invalid GitHub user or team in notify_on_concern: {token!r}")
        key = handle.lower()
        if key not in seen:
            seen.add(key)
            mentions.append(f"@{handle}")
    return tuple(mentions)


def parse_trusted_users(raw):
    """Parses comma- or whitespace-separated GitHub usernames into a lowercase frozenset."""
    text = str(raw or "").strip(" \t\r\n")
    if not text:
        return frozenset()
    users = set()
    for token in re.split(r"[ \t\r\n,]+", text):
        if not token:
            continue
        if not GITHUB_USER_RE.fullmatch(token):
            raise ValueError(f"Invalid GitHub username in trusted_users: {token!r}")
        users.add(token.lower())
    return frozenset(users)


def truncate_status_description(text):
    """Truncates a GitHub commit status description to GitHub's 140-character limit."""
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    if len(cleaned) <= MAX_STATUS_DESCRIPTION_LENGTH:
        return cleaned
    return cleaned[: MAX_STATUS_DESCRIPTION_LENGTH - 3].rstrip() + "..."


def is_safe_repo_rel_path(path):
    """Returns True if path is a safe, normalized repository-relative file path."""
    if not isinstance(path, str) or not path or len(path) > 1024:
        return False
    if "\\" in path or "`" in path or "@{" in path or "\ufffd" in path:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    if path.startswith(("/", "-", ":")) or path.endswith("/"):
        return False
    return all(part and part not in (".", "..", ".git") for part in path.split("/"))


def sanitize_untrusted_str(value, max_len=200):
    text = str(value if value is not None else "")
    text = text.replace("\x00", "").replace("`", "'").replace("@", "@\u200b")
    text = re.sub(r"[\r\n\t]+", " ", text).strip()
    return text[:max_len] + "..." if len(text) > max_len else text


def sanitize_untrusted_multiline(value, max_len=2000):
    text = str(value if value is not None else "")
    text = (
        text.replace("\x00", "")
        .replace("```", "'''")
        .replace("@", "@\u200b")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip()
    )
    return text[:max_len] + "\n..." if len(text) > max_len else text


def append_step_summary(lines):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as sf:
        sf.write("\n".join([STEP_SUMMARY_HEADER, "", *lines]) + "\n")


def write_github_output(pairs):
    output_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as out:
        for key, value in pairs.items():
            clean_val = str(value).replace("\r", " ").replace("\n", " ")
            out.write(f"{key}={clean_val}\n")


def gh_api_request(method, endpoint, payload=None):
    cmd = ["gh", "api"]
    if method != "GET":
        cmd.extend(["--method", method])
    cmd.append(endpoint)
    input_str = None
    if payload is not None:
        cmd.extend(["--input", "-"])
        input_str = json.dumps(payload)
    return subprocess.run(
        cmd,
        input=input_str,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def build_run_url(repo, run_id):
    run_id_str = str(run_id or "").strip()
    return f"https://github.com/{repo}/actions/runs/{run_id_str}" if run_id_str.isdigit() else ""


def set_commit_status(repo, head_sha, *, state, context, description, target_url=""):
    payload = {
        "state": state,
        "context": context,
        "description": truncate_status_description(description),
    }
    if target_url:
        payload["target_url"] = target_url
    res = gh_api_request("POST", f"repos/{repo}/statuses/{head_sha}", payload=payload)
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to set commit status {context!r}={state!r} on {head_sha[:10]} "
            f"(exit {res.returncode}): {res.stderr.strip()} {res.stdout.strip()}"
        )


def record_outcome(outcome_line, verdict, status_context, commit_status, extra_outputs=None):
    lines = [f"- **Outcome:** {outcome_line}", f"- **Verdict:** `{verdict}`"]
    if commit_status:
        lines.append(f"- **Commit Status (`{status_context}`):** `{commit_status}`")
    append_step_summary(lines)
    outputs = {"verdict": verdict, "commit_status": commit_status}
    if extra_outputs:
        outputs.update(extra_outputs)
    write_github_output(outputs)
