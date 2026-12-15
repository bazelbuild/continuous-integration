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

import os
import re

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PR_NUMBER_RE = re.compile(r"^[1-9]\d*$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9-]+(?:\[bot\])?$")

# OWNER and MEMBER represent repo owners and org members. Outside COLLABORATOR
# includes read-only and triage-only collaborators, so it is intentionally not
# auto-trusted here without write/admin repository permission verification.
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER"})
TRUSTED_REPO_PERMISSIONS = frozenset({"admin", "write"})
DEFAULT_TRUSTED_BOTS = frozenset({"bazel-io", "bazel-skybot"})

DEFAULT_STATUS_CONTEXT = "bazelci/security-scan"
DEFAULT_BYPASS_LABEL = "presubmit-auto-run"
COMMENT_MARKER = "<!-- bazel-ci-pr-security-scan -->"
STEP_SUMMARY_HEADER = "### 🛡️ Gemini PR Security Scan"
GUARDRAIL_BANNER_PREFIX = "> ⚠️ **Automated Guardrail:**"

MAX_LABEL_LENGTH = 50
MAX_STATUS_CONTEXT_LENGTH = 100
MAX_STATUS_DESCRIPTION_LENGTH = 140


def is_valid_label_name(label):
    """Returns True if label is a valid, non-empty GitHub label name."""
    if not isinstance(label, str):
        return False
    stripped = label.strip()
    if not stripped or len(stripped) > MAX_LABEL_LENGTH:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        return False
    return True


def is_valid_status_context(context):
    """Returns True if context is a valid, non-empty GitHub commit status context."""
    if not isinstance(context, str):
        return False
    stripped = context.strip()
    if not stripped or len(stripped) > MAX_STATUS_CONTEXT_LENGTH:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        return False
    return True


def truncate_status_description(text):
    """Truncates a GitHub commit status description to GitHub's 140-character limit."""
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    if len(cleaned) <= MAX_STATUS_DESCRIPTION_LENGTH:
        return cleaned
    return cleaned[: MAX_STATUS_DESCRIPTION_LENGTH - 3].rstrip() + "..."


def parse_trusted_bots(raw_value):
    """Parses a comma-separated list of bot logins into a lowercase frozenset."""
    if not isinstance(raw_value, str):
        return DEFAULT_TRUSTED_BOTS
    bots = {item.strip().lower() for item in raw_value.split(",") if item.strip()}
    return frozenset(bots)


def parse_bool_env(raw_value, default=False):
    """Parses a GitHub Actions boolean string input."""
    if raw_value is None:
        return default
    text = str(raw_value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def is_safe_repo_rel_path(path):
    """Returns True if path is a safe, normalized repository-relative file path.

    Rejects path traversal (`..`, `.`), `.git` segments, leading/trailing `/`,
    backslashes, ASCII control characters, backticks, `@{` sequences,
    segment-leading `@`, and leading `-` or `:` (which Git can interpret as
    flags or pathspec magic).
    """
    if not isinstance(path, str) or not path or len(path) > 1024:
        return False
    if "\\" in path or "`" in path or "@{" in path:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    if path.startswith(("/", "-", ":")) or path.endswith("/"):
        return False
    for part in path.split("/"):
        if not part or part in (".", "..", ".git") or part.startswith("@"):
            return False
    return True


def sanitize_untrusted_str(value, max_len=200):
    """Sanitizes untrusted single-line strings before embedding in context.json."""
    text = str(value if value is not None else "")
    text = text.replace("\x00", "").replace("`", "'").replace("@", "@\u200b")
    text = re.sub(r"[\r\n\t]+", " ", text).strip()
    if len(text) > max_len:
        return text[:max_len] + "..."
    return text


def sanitize_untrusted_multiline(value, max_len=2000):
    """Sanitizes untrusted multi-line text while preserving line breaks."""
    text = str(value if value is not None else "")
    text = (
        text.replace("\x00", "")
        .replace("```", "'''")
        .replace("@", "@\u200b")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip()
    )
    if len(text) > max_len:
        return text[:max_len] + "\n..."
    return text


def append_step_summary(lines):
    """Appends markdown lines under STEP_SUMMARY_HEADER to $GITHUB_STEP_SUMMARY if set."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as sf:
        sf.write("\n".join([STEP_SUMMARY_HEADER, "", *lines]) + "\n")


def write_github_output(pairs):
    """Appends key=value pairs to $GITHUB_OUTPUT if set."""
    output_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as out:
        for key, value in pairs.items():
            clean_val = str(value).replace("\r", " ").replace("\n", " ")
            out.write(f"{key}={clean_val}\n")
