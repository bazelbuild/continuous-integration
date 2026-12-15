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

# OWNER and MEMBER represent repo owners and org members. Outside COLLABORATOR
# includes read-only and triage-only collaborators and is intentionally excluded.
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER"})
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
    if "\\" in path or "`" in path or "@{" in path:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return False
    if path.startswith(("/", "-", ":")) or path.endswith("/"):
        return False
    return all(part and part not in (".", "..", ".git") and not part.startswith("@") for part in path.split("/"))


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
