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
"""Deterministically validates PR security scan output, publishes commit status, and posts findings."""

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

from scan_common import (
    COMMENT_MARKER,
    GUARDRAIL_BANNER_PREFIX,
    REPO_RE,
    SHA_RE,
    append_step_summary,
    is_safe_repo_rel_path,
    is_valid_status_context,
    parse_bool_env,
    sanitize_untrusted_str,
    truncate_status_description,
    write_github_output,
)

ALLOWED_VERDICTS = frozenset({"SAFE", "CONCERN"})
ALLOWED_CONFIDENCES = frozenset({"HIGH", "MEDIUM", "LOW"})
ALLOWED_SEVERITIES = frozenset({"CRITICAL", "HIGH", "MEDIUM", "LOW"})
BLOCKING_SEVERITIES = frozenset({"CRITICAL", "HIGH"})
ALLOWED_CLI_STATUSES = frozenset({"SUCCESS", "OK"})

SEVERITY_RANK = {
    "CRITICAL": 0,
    "HIGH": 1,
    "MEDIUM": 2,
    "LOW": 3,
}

MAX_FINDINGS = 20
MAX_PARSED_FINDINGS = 200
MAX_SUMMARY_CHARS = 2000
MAX_EXPLANATION_CHARS = 1500
MAX_COMMENT_CHARS = 60000

SEVERITY_EMOJI = {
    "CRITICAL": "🔴",
    "HIGH": "🟠",
    "MEDIUM": "🟡",
    "LOW": "🔵",
}

CLI_LOG_FILES = (
    ("gemini-artifacts/stderr.log", "Antigravity CLI stderr.log"),
    ("gemini-artifacts/cli.log", "Antigravity CLI cli.log (tail)"),
)

FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(file://[^)]+\)")
MARKDOWN_CODE_SPAN_RE = re.compile(
    r"((?:^|\n)[ \t]*`{3,}.*?\n[ \t]*`{3,}|(?:^|\n)[ \t]*~{3,}.*?\n["
    r" \t]*~{3,}|`+[^`]*`+)",
    re.DOTALL,
)
BARE_AT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.\-/])@(?=[A-Za-z0-9])")
FENCED_JSON_BLOCK_RE = re.compile(
    r"(?:^|\n)[ \t]*(`{3,}|~{3,})(?:json|JSON)?[ \t]*\r?\n(.*?)\r?\n[ \t]*\1["
    r" \t]*(?=\r?\n|$)",
    re.DOTALL,
)


def gh_api_request(method, endpoint, payload=None, *, paginate=False):
    """Calls `gh api` with the specified HTTP method and optional JSON payload."""
    cmd = ["gh", "api"]
    if paginate:
        cmd.extend(["--paginate", "--jq", ".[]"])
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


def get_live_pr_state(repo, pr_number):
    """Fetches current PR state, head SHA, and label names from GitHub."""
    res = gh_api_request("GET", f"repos/{repo}/pulls/{pr_number}")
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to fetch PR #{pr_number} state (exit {res.returncode}): "
            f"{res.stderr.strip()}"
        )
    data = json.loads(res.stdout)
    state = str(data.get("state") or "").strip().lower()
    head_sha = str((data.get("head") or {}).get("sha") or "").strip()
    labels = {
        str(lbl.get("name") or "")
        for lbl in (data.get("labels") or [])
        if isinstance(lbl, dict) and lbl.get("name")
    }
    return state, head_sha, labels


def build_run_url(repo, run_id):
    run_id_str = str(run_id or "").strip()
    if run_id_str.isdigit():
        return f"https://github.com/{repo}/actions/runs/{run_id_str}"
    return ""


def set_commit_status(repo, head_sha, *, state, context, description, target_url=""):
    """Publishes a GitHub commit status on `head_sha`."""
    payload = {
        "state": state,
        "context": context,
        "description": truncate_status_description(description),
    }
    if target_url:
        payload["target_url"] = target_url
    res = gh_api_request(
        "POST",
        f"repos/{repo}/statuses/{head_sha}",
        payload=payload,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to set commit status {context!r}={state!r} on {head_sha[:10]} "
            f"(exit {res.returncode}): {res.stderr.strip()} {res.stdout.strip()}"
        )


def get_authenticated_login():
    """Returns lowercase login of current GitHub token, or '' for installation tokens."""
    res = gh_api_request("GET", "user")
    if res.returncode == 0 and res.stdout.strip():
        try:
            login = str(json.loads(res.stdout).get("login") or "").strip().lower()
            if login:
                return login
        except json.JSONDecodeError:
            pass
    return ""


def find_existing_scan_comment(repo, pr_number, bot_login):
    """Returns the ID of the most recent scan comment authored by this bot, or None.

    When `bot_login` is known (PAT), matches `user.login == bot_login`. When
    `bot_login` is empty (GitHub Actions `GITHUB_TOKEN` or GitHub App
    installation token where `GET /user` returns 403), matches only `Bot`
    accounts (`user.type == "Bot"` or login ending in `[bot]`) so human
    attackers cannot spoof `COMMENT_MARKER` into getting their own comment
    edited.
    """
    res = gh_api_request(
        "GET",
        f"repos/{repo}/issues/{pr_number}/comments?per_page=100",
        paginate=True,
    )
    if res.returncode != 0:
        return None
    existing_id = None
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        try:
            comment = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(comment, dict):
            continue
        user = comment.get("user") or {}
        author = str(user.get("login") or "").strip().lower()
        user_type = str(user.get("type") or "").strip()
        is_owner = (
            author == bot_login
            if bot_login
            else (user_type == "Bot" or author.endswith("[bot]"))
        )
        body = str(comment.get("body") or "")
        if is_owner and COMMENT_MARKER in body:
            cid = comment.get("id")
            if isinstance(cid, int) and cid > 0:
                existing_id = cid
    return existing_id


def upsert_scan_comment(repo, pr_number, body, *, existing_id=None):
    """Creates or updates this bot's security scan comment on the PR."""
    if existing_id is None:
        bot_login = get_authenticated_login()
        existing_id = find_existing_scan_comment(repo, pr_number, bot_login)
    if existing_id is not None:
        res = gh_api_request(
            "PATCH",
            f"repos/{repo}/issues/comments/{existing_id}",
            payload={"body": body},
        )
        if res.returncode == 0:
            try:
                return json.loads(res.stdout).get("html_url") or ""
            except json.JSONDecodeError:
                return ""
    res = gh_api_request(
        "POST",
        f"repos/{repo}/issues/{pr_number}/comments",
        payload={"body": body},
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to post PR comment on #{pr_number} (exit {res.returncode}): "
            f"{res.stderr.strip()} {res.stdout.strip()}"
        )
    try:
        return json.loads(res.stdout).get("html_url") or ""
    except json.JSONDecodeError:
        return ""


def strip_runner_file_links(markdown_text):
    """Replaces `[label](file:///...)` runner links with `` `label` `` code spans."""
    if not isinstance(markdown_text, str) or "file://" not in markdown_text:
        return markdown_text
    return FILE_LINK_RE.sub(lambda m: f"`{m.group(1).strip('`')}`", markdown_text)


def neutralize_at_mentions(markdown_text):
    """Inserts a zero-width space after bare @mentions outside fenced or inline code spans."""
    if not isinstance(markdown_text, str) or "@" not in markdown_text:
        return markdown_text
    parts = MARKDOWN_CODE_SPAN_RE.split(markdown_text)
    for idx in range(0, len(parts), 2):
        parts[idx] = BARE_AT_MENTION_RE.sub("@\u200b", parts[idx])
    return "".join(parts)


def sanitize_markdown(text, *, max_len=0):
    cleaned = neutralize_at_mentions(strip_runner_file_links(str(text or "").strip()))
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def load_gemini_output():
    """Returns `(structured_output_or_none, response_text, envelope_dict)` from `gemini-artifacts/stdout.log`."""
    stdout_log = pathlib.Path("gemini-artifacts/stdout.log")
    if not stdout_log.is_file():
        raise FileNotFoundError("gemini-artifacts/stdout.log not found")
    raw = stdout_log.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return None, "", {}
    try:
        envelope = json.loads(raw, strict=False)
    except json.JSONDecodeError:
        envelope = None
        decoder = json.JSONDecoder(strict=False)
        for idx in range(len(raw) - 1, -1, -1):
            if raw[idx] == "{":
                try:
                    parsed, end_pos = decoder.raw_decode(raw[idx:])
                except json.JSONDecodeError:
                    continue
                if raw[idx + end_pos :].strip() == "" and isinstance(parsed, dict):
                    envelope = parsed
                    break
    if isinstance(envelope, dict) and (
        "status" in envelope
        or "response" in envelope
        or "structured_output" in envelope
    ):
        structured = envelope.get("structured_output")
        response = (
            envelope.get("response")
            if isinstance(envelope.get("response"), str)
            else ""
        )
        return (
            (structured if isinstance(structured, dict) else None),
            response,
            envelope,
        )
    return None, raw, {}


def extract_scan_json(text):
    """Fallback parser when `structured_output` is absent."""
    text = (text or "").strip()
    if not text:
        dump_gemini_diagnostics(text)
        raise ValueError(
            "Gemini output contained neither structured_output nor response text"
        )
    decoder = json.JSONDecoder(strict=False)
    candidates = [
        m.group(2).strip()
        for m in reversed(list(FENCED_JSON_BLOCK_RE.finditer(text)))
    ]
    trimmed = re.sub(r"\s*(?:`{3,}|~{3,})\s*$", "", text)
    candidates.extend(trimmed[idx:] for idx, ch in enumerate(trimmed) if ch == "{")
    for cand in candidates:
        if not cand.startswith("{"):
            continue
        try:
            parsed, end_pos = decoder.raw_decode(cand)
        except json.JSONDecodeError:
            continue
        if (
            cand[end_pos:].strip() == ""
            and isinstance(parsed, dict)
            and "verdict" in parsed
        ):
            return parsed
    dump_gemini_diagnostics(text)
    raise ValueError("Could not find valid security scan JSON object in Gemini output")


def format_cli_stats(envelope):
    """Formats a single-line summary of Antigravity CLI execution statistics."""
    if not isinstance(envelope, dict) or not envelope:
        return ""
    parts = []
    if envelope.get("status"):
        parts.append(f"status={envelope['status']}")
    duration = envelope.get("duration_seconds")
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        parts.append(f"duration={duration:.1f}s")
    num_turns = envelope.get("num_turns")
    if isinstance(num_turns, int) and not isinstance(num_turns, bool):
        parts.append(f"turns={num_turns}")
    usage = envelope.get("usage")
    if isinstance(usage, dict):
        token_keys = (
            ("input_tokens", "in"),
            ("output_tokens", "out"),
            ("thinking_tokens", "thinking"),
            ("cache_read_tokens", "cached"),
            ("total_tokens", "total"),
        )
        token_parts = [
            f"{label}={usage[k]}"
            for k, label in token_keys
            if isinstance(usage.get(k), int) and not isinstance(usage.get(k), bool)
        ]
        if token_parts:
            parts.append(f"tokens({', '.join(token_parts)})")
    denied = envelope.get("denied_actions")
    if isinstance(denied, list) and denied:
        parts.append(f"denied_actions={len(denied)}")
    return ", ".join(parts)


def _read_log_file(log_name):
    log_path = pathlib.Path(log_name)
    return (
        log_path.read_text(encoding="utf-8", errors="replace").strip()
        if log_path.is_file()
        else ""
    )


def print_cli_debug_logs(envelope, display_output):
    """Prints CLI stats and collapsible debug groups to stdout for GitHub Actions logs."""
    stats_line = format_cli_stats(envelope)
    if stats_line:
        print(f"Antigravity CLI stats: {stats_line}")
    if display_output:
        print(f"::group::Gemini security scan response\n{display_output}\n::endgroup::")
    for log_name, title in CLI_LOG_FILES:
        log_text = _read_log_file(log_name)
        if log_text:
            tail = "\n".join(log_text.splitlines()[-100:])
            print(f"::group::{title}\n{tail}\n::endgroup::")


def dump_gemini_diagnostics(response_text):
    """Logs CLI stderr/log tails and response tail when JSON parsing fails."""
    for log_name, _ in CLI_LOG_FILES:
        log_text = _read_log_file(log_name)
        if log_text:
            sys.stderr.write(f"=== {log_name} ===\n{log_text[-4000:]}\n")
    sys.stderr.write(
        f"=== Gemini response_text (len={len(response_text)}) ===\n{response_text[-4000:]}\n"
    )


def normalize_findings(raw_findings, workspace_root=""):
    """Validates, sanitizes, and severity-sorts findings returned by the model.

    Never drops findings with missing explanations and always sorts highest
    severity first before capping at `MAX_FINDINGS` so `CRITICAL`/`HIGH`
    findings cannot be pushed out by lower-severity noise.
    """
    normalized = []
    if not isinstance(raw_findings, list):
        return normalized
    for idx, item in enumerate(raw_findings[:MAX_PARSED_FINDINGS]):
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "MEDIUM").strip().upper()
        if severity not in ALLOWED_SEVERITIES:
            severity = "MEDIUM"
        category = sanitize_untrusted_str(item.get("category") or "OTHER", max_len=60).upper()
        raw_path = str(item.get("path") or "").replace("\u200b", "").strip()
        if raw_path.startswith("file://"):
            raw_path = raw_path[len("file://") :]
        raw_path = raw_path.split("#", 1)[0]
        for marker in ("gemini-artifacts/pr/head/", "gemini-artifacts/pr/base/"):
            marker_idx = raw_path.find(marker)
            if marker_idx != -1:
                raw_path = raw_path[marker_idx + len(marker) :]
        if workspace_root:
            ws_prefix = workspace_root.rstrip("/") + "/"
            if raw_path.startswith(ws_prefix):
                raw_path = raw_path[len(ws_prefix) :]
        raw_path = raw_path.lstrip("/")
        safe_path = (
            raw_path
            if is_safe_repo_rel_path(raw_path)
            else sanitize_untrusted_str(raw_path, max_len=200)
        )
        raw_line = item.get("line")
        line_num = (
            raw_line
            if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line > 0
            else 0
        )
        explanation = (
            sanitize_markdown(item.get("explanation") or "", max_len=MAX_EXPLANATION_CHARS)
            or "(no explanation provided)"
        )
        normalized.append(
            (
                SEVERITY_RANK.get(severity, 99),
                idx,
                {
                    "severity": severity,
                    "category": category or "OTHER",
                    "path": safe_path,
                    "line": line_num,
                    "explanation": explanation,
                },
            )
        )
    normalized.sort(key=lambda t: (t[0], t[1]))
    return [item for _, _, item in normalized[:MAX_FINDINGS]]


def evaluate_guardrails(context, raw_verdict, confidence, findings, *, envelope=None):
    """Enforces fail-closed deterministic guardrails over the model's verdict.

    Returns `(final_verdict, guardrail_reasons)`.
    """
    reasons = []
    if context.get("has_unsafe_paths"):
        reasons.append("PR contains unsafe repository-relative file path(s)")
    if context.get("files_truncated"):
        reasons.append("PR changed file count exceeded the automated scan limit")
    if context.get("diff_truncated"):
        reasons.append("PR diff size exceeded the automated scan limit")
    if isinstance(envelope, dict):
        denied = envelope.get("denied_actions")
        if isinstance(denied, list) and denied:
            reasons.append(
                f"Antigravity CLI denied {len(denied)} tool action(s) (possible prompt injection)"
            )
    if raw_verdict not in ALLOWED_VERDICTS:
        reasons.append(
            f"model returned unrecognized verdict `{sanitize_untrusted_str(raw_verdict, 40)}`"
        )
    if confidence == "LOW" or confidence not in ALLOWED_CONFIDENCES:
        reasons.append(
            f"model confidence was `{sanitize_untrusted_str(confidence or 'UNKNOWN', 40)}`"
        )
    if any(f["severity"] in BLOCKING_SEVERITIES for f in findings):
        if raw_verdict == "SAFE":
            reasons.append("CRITICAL or HIGH severity finding(s) were reported")

    if raw_verdict != "SAFE" or reasons:
        return "CONCERN", reasons
    return "SAFE", []


def format_concern_comment(
    *,
    head_sha,
    status_context,
    bypass_label,
    summary,
    findings,
    guardrail_reasons,
):
    """Formats the PR comment posted when security concerns are detected (capped < 65536 chars)."""
    short_sha = head_sha[:10]
    override_hint = (
        f"unblock the build in Buildkite or add the `{bypass_label}` label"
        if bypass_label
        else "unblock the build in Buildkite"
    )
    lines = [
        COMMENT_MARKER,
        "## 🛡️ Automated PR Security Scan — Manual Review Required",
        "",
        f"Commit `{short_sha}` failed the `{status_context}` check. "
        f"A repository maintainer can review the changes and {override_hint} "
        "if the PR is safe to run on CI.",
        "",
    ]
    if guardrail_reasons:
        joined = "; ".join(guardrail_reasons)
        lines.append(
            f"{GUARDRAIL_BANNER_PREFIX} Blocked by deterministic fail-closed policy ({joined})."
        )
        lines.append("")
    if summary:
        lines.append(f"**Summary:** {summary}")
        lines.append("")
    if findings:
        lines.append("### Findings")
        lines.append("")
        for f in findings:
            emoji = SEVERITY_EMOJI.get(f["severity"], "⚠️")
            loc = ""
            if f["path"]:
                loc = f" (`{f['path']}:{f['line']}`)" if f["line"] else f" (`{f['path']}`)"
            lines.append(
                f"- {emoji} **{f['severity']}** — `{f['category']}`{loc}: {f['explanation']}"
            )
        lines.append("")
    body = "\n".join(lines).rstrip() + "\n"
    if len(body) > MAX_COMMENT_CHARS:
        suffix = "\n\n... *(comment truncated due to GitHub length limit; see workflow summary for full details)*\n"
        body = body[: MAX_COMMENT_CHARS - len(suffix)].rstrip() + suffix
    return body


def format_cleared_comment(*, head_sha, status_context, reason_text):
    """Formats an update to an earlier concern comment when a commit passes or is bypassed."""
    short_sha = head_sha[:10]
    return (
        f"{COMMENT_MARKER}\n"
        "## 🛡️ Automated PR Security Scan — Cleared\n\n"
        f"Commit `{short_sha}` marked `success` for `{status_context}` ({reason_text}).\n"
    )


def write_step_summary(
    *,
    outcome_line,
    verdict="",
    status_context="",
    commit_status="",
    summary="",
    findings=None,
    guardrail_reasons=None,
    envelope=None,
    raw_output="",
):
    lines = [f"- **Outcome:** {outcome_line}"]
    if verdict:
        lines.append(f"- **Verdict:** `{verdict}`")
    if status_context and commit_status:
        lines.append(f"- **Commit Status (`{status_context}`):** `{commit_status}`")
    stats_line = format_cli_stats(envelope or {})
    if stats_line:
        lines.append(f"- **CLI Stats:** `{stats_line}`")
    lines.append("")

    if guardrail_reasons:
        lines.append("**Guardrail Overrides:**")
        for r in guardrail_reasons:
            lines.append(f"- {r}")
        lines.append("")
    if summary:
        lines.append(f"**Summary:** {summary}")
        lines.append("")
    if findings:
        lines.append("**Findings:**")
        for f in findings:
            emoji = SEVERITY_EMOJI.get(f["severity"], "⚠️")
            loc = f" (`{f['path']}`)" if f["path"] else ""
            lines.append(
                f"- {emoji} **{f['severity']}** `{f['category']}`{loc}: {f['explanation']}"
            )
        lines.append("")
    if raw_output:
        fence = "````"
        while fence in raw_output:
            fence += "`"
        lines.extend(
            [
                "<details>",
                "<summary><strong>Raw Model Output</strong></summary>",
                "",
                f"{fence}text",
                raw_output,
                fence,
                "",
                "</details>",
                "",
            ]
        )
    append_step_summary(lines)


def _load_validated_context():
    context_path = pathlib.Path(".gemini/context.json")
    if not context_path.is_file():
        raise FileNotFoundError(".gemini/context.json not found")
    context = json.loads(context_path.read_text(encoding="utf-8"))
    repo = str(context.get("repository") or "").strip()
    pr_number = int(context["pull_request_number"])
    head_sha = str(context.get("head_sha") or "").strip()
    status_context = str(context.get("status_context") or "").strip()
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"Invalid repository in context.json: {repo!r}")
    if pr_number <= 0:
        raise ValueError(f"Invalid pull_request_number in context.json: {pr_number!r}")
    if not SHA_RE.fullmatch(head_sha):
        raise ValueError(f"Invalid head_sha in context.json: {head_sha!r}")
    if not is_valid_status_context(status_context):
        raise ValueError(f"Invalid status_context in context.json: {status_context!r}")
    return context, repo, pr_number, head_sha, status_context


def _clear_existing_comment_if_present(repo, pr_number, head_sha, status_context, reason_text):
    try:
        bot_login = get_authenticated_login()
        existing_id = find_existing_scan_comment(repo, pr_number, bot_login)
        if existing_id is not None:
            upsert_scan_comment(
                repo,
                pr_number,
                format_cleared_comment(
                    head_sha=head_sha,
                    status_context=status_context,
                    reason_text=reason_text,
                ),
                existing_id=existing_id,
            )
    except Exception as exc:  # pylint: disable=broad-except
        print(
            f"Warning: failed to clear previous scan comment on PR #{pr_number}: {exc}",
            file=sys.stderr,
        )


def handle_pending():
    context, repo, _, head_sha, status_context = _load_validated_context()
    run_url = build_run_url(repo, context.get("run_id"))
    set_commit_status(
        repo,
        head_sha,
        state="pending",
        context=status_context,
        description="Running automated PR security scan...",
        target_url=run_url,
    )
    print(f"Published pending status `{status_context}` on {head_sha[:10]}.")
    return 0


def handle_missing_key():
    context, repo, pr_number, head_sha, status_context = _load_validated_context()
    if context.get("missing_api_key") is not True:
        raise RuntimeError(
            "Refusing --missing-key mode: context.json does not confirm missing_api_key"
        )
    run_url = build_run_url(repo, context.get("run_id"))
    set_commit_status(
        repo,
        head_sha,
        state="error",
        context=status_context,
        description="Security scan unavailable: GEMINI_API_KEY is not configured",
        target_url=run_url,
    )
    print(
        f"Published error status `{status_context}` on PR #{pr_number} ({head_sha[:10]}): "
        "GEMINI_API_KEY is not configured."
    )
    write_step_summary(
        outcome_line=f"⚠️ Skipped PR #{pr_number} (`GEMINI_API_KEY` is not configured; reported `error` status)",
        verdict="SKIPPED",
        status_context=status_context,
        commit_status="error",
    )
    write_github_output({"verdict": "SKIPPED", "commit_status": "error"})
    return 0


def handle_bypass():
    context, repo, pr_number, head_sha, status_context = _load_validated_context()
    bypass_reason = str(context.get("bypass_reason") or "").strip()
    bypass_label = str(context.get("bypass_label") or "").strip()
    run_url = build_run_url(repo, context.get("run_id"))

    if bypass_reason not in ("label", "trusted_author"):
        raise RuntimeError(
            f"Refusing --bypass mode with unexpected bypass_reason={bypass_reason!r}"
        )

    live_state, live_head_sha, live_labels = get_live_pr_state(repo, pr_number)
    if live_state != "open":
        print(f"Skipping bypass status on PR #{pr_number}: state is {live_state!r}.")
        write_step_summary(
            outcome_line=f"⏭️ Skipped PR #{pr_number} (state is `{live_state}`)",
            verdict="SKIPPED",
            status_context=status_context,
            commit_status="",
        )
        write_github_output({"verdict": "SKIPPED", "commit_status": ""})
        return 0

    if bypass_reason == "label":
        if not bypass_label or bypass_label not in live_labels:
            print(
                f"Skipping label bypass on PR #{pr_number}: label {bypass_label!r} is no longer present."
            )
            write_step_summary(
                outcome_line=f"⏭️ Skipped PR #{pr_number} (bypass label `{bypass_label}` was removed)",
                verdict="SKIPPED",
                status_context=status_context,
                commit_status="",
            )
            write_github_output({"verdict": "SKIPPED", "commit_status": ""})
            return 0
        if live_head_sha != head_sha:
            print(
                f"Refusing label bypass on PR #{pr_number}: PR head changed "
                f"(approved={head_sha[:10]}, live={live_head_sha[:10]})."
            )
            write_step_summary(
                outcome_line=(
                    f"⏭️ Skipped label bypass on PR #{pr_number} "
                    f"(PR head changed from `{head_sha[:10]}` to `{live_head_sha[:10]}`)"
                ),
                verdict="SKIPPED",
                status_context=status_context,
                commit_status="",
            )
            write_github_output({"verdict": "SKIPPED", "commit_status": ""})
            return 0
        desc = f"Skipped scan: PR has '{bypass_label}' label"
        verdict = "BYPASSED"
        reason_text = f"manual bypass label `{bypass_label}` present"
        outcome = f"✅ Bypassed scan via manual label `{bypass_label}` (`{head_sha[:10]}`)"
    else:
        if context.get("trusted_author") is not True:
            raise RuntimeError(
                "Refusing trusted_author bypass: context.json does not confirm trusted_author"
            )
        author = sanitize_untrusted_str(context.get("pr_author") or "", max_len=80)
        desc = f"Skipped scan: trusted author ({author})"
        verdict = "TRUSTED"
        reason_text = f"trusted author `{author}`"
        outcome = f"✅ Skipped scan for trusted author `{author}` (`{head_sha[:10]}`)"

    # Always stamp the exact verified `head_sha` (never swap for `live_head_sha`).
    set_commit_status(
        repo,
        head_sha,
        state="success",
        context=status_context,
        description=desc,
        target_url=run_url,
    )
    print(f"Published success status `{status_context}` on PR #{pr_number} ({head_sha[:10]}): {desc}")

    if live_head_sha == head_sha:
        _clear_existing_comment_if_present(
            repo, pr_number, head_sha, status_context, reason_text
        )

    write_step_summary(
        outcome_line=outcome,
        verdict=verdict,
        status_context=status_context,
        commit_status="success",
    )
    write_github_output({"verdict": verdict, "commit_status": "success"})
    return 0


def _fail_closed_on_error(
    repo, pr_number, head_sha, status_context, run_url, outcome_line, *, envelope=None, raw_output=""
):
    """Publishes an `error` commit status on `head_sha`, logs summary, and outputs CONCERN."""
    try:
        set_commit_status(
            repo,
            head_sha,
            state="error",
            context=status_context,
            description="Automated security scan failed; manual review required",
            target_url=run_url,
        )
        print(
            f"Published error status `{status_context}` on PR #{pr_number} ({head_sha[:10]}) (fail-closed)."
        )
    except Exception as exc:  # pylint: disable=broad-except
        print(f"Warning: could not publish error commit status: {exc}", file=sys.stderr)

    write_step_summary(
        outcome_line=outcome_line,
        verdict="CONCERN",
        status_context=status_context,
        commit_status="error",
        envelope=envelope,
        raw_output=raw_output,
    )
    write_github_output({"verdict": "CONCERN", "commit_status": "error"})


def main(argv=None):
    parser = argparse.ArgumentParser()
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--pending", action="store_true")
    mode_group.add_argument("--bypass", action="store_true")
    mode_group.add_argument("--missing-key", action="store_true")
    args = parser.parse_args(argv)

    if args.pending:
        return handle_pending()
    if args.bypass:
        return handle_bypass()
    if args.missing_key:
        return handle_missing_key()

    context, repo, pr_number, head_sha, status_context = _load_validated_context()
    workspace_root = str(context.get("workspace_root") or "").strip()
    bypass_label = str(context.get("bypass_label") or "").strip()
    run_url = build_run_url(repo, context.get("run_id"))
    comment_on_concern = parse_bool_env(os.environ.get("COMMENT_ON_CONCERN"), default=True)
    fail_on_concern = parse_bool_env(os.environ.get("FAIL_ON_CONCERN"), default=False)
    cli_failed = parse_bool_env(os.environ.get("CLI_FAILED"), default=False)

    if cli_failed:
        print_cli_debug_logs({}, "")
        _fail_closed_on_error(
            repo,
            pr_number,
            head_sha,
            status_context,
            run_url,
            "❌ Antigravity CLI exited with an error (fail-closed)",
        )
        return 1

    try:
        structured_output, response_text, envelope = load_gemini_output()
    except OSError as exc:
        print_cli_debug_logs({}, "")
        _fail_closed_on_error(
            repo,
            pr_number,
            head_sha,
            status_context,
            run_url,
            f"❌ Failed to read Antigravity CLI output (`{exc}`; fail-closed)",
        )
        return 1

    raw_display = (
        json.dumps(structured_output, indent=2)
        if structured_output is not None
        else response_text
    )
    print_cli_debug_logs(envelope, raw_display)

    cli_status = str(envelope.get("status") or "").strip().upper()
    if cli_status and cli_status not in ALLOWED_CLI_STATUSES:
        _fail_closed_on_error(
            repo,
            pr_number,
            head_sha,
            status_context,
            run_url,
            f"❌ Antigravity CLI reported non-success status `{sanitize_untrusted_str(cli_status, 40)}` (fail-closed)",
            envelope=envelope,
            raw_output=raw_display,
        )
        return 1

    try:
        scan_data = (
            structured_output
            if structured_output is not None
            else extract_scan_json(response_text)
        )
    except ValueError as exc:
        _fail_closed_on_error(
            repo,
            pr_number,
            head_sha,
            status_context,
            run_url,
            f"❌ Failed to parse security scan JSON (`{exc}`; fail-closed)",
            envelope=envelope,
            raw_output=raw_display,
        )
        return 1

    raw_verdict = str(scan_data.get("verdict") or "").strip().upper()
    confidence = str(scan_data.get("confidence") or "").strip().upper()
    summary = sanitize_markdown(scan_data.get("summary") or "", max_len=MAX_SUMMARY_CHARS)
    findings = normalize_findings(scan_data.get("findings") or [], workspace_root=workspace_root)
    final_verdict, guardrail_reasons = evaluate_guardrails(
        context, raw_verdict, confidence, findings, envelope=envelope
    )

    live_state, live_head_sha, _ = get_live_pr_state(repo, pr_number)
    if live_state != "open":
        print(f"PR #{pr_number} is no longer open (state={live_state!r}); taking no action.")
        write_step_summary(
            outcome_line=f"⏭️ PR #{pr_number} is no longer open (`state={live_state}`)",
            verdict="SKIPPED",
            status_context=status_context,
            commit_status="",
            envelope=envelope,
        )
        write_github_output({"verdict": "SKIPPED", "commit_status": ""})
        return 0

    is_current_head = live_head_sha == head_sha

    if final_verdict == "SAFE":
        set_commit_status(
            repo,
            head_sha,
            state="success",
            context=status_context,
            description="No CI security concerns found",
            target_url=run_url,
        )
        print(
            f"Security scan passed for PR #{pr_number} ({head_sha[:10]}); "
            f"published success status `{status_context}`."
        )
        if is_current_head:
            _clear_existing_comment_if_present(
                repo,
                pr_number,
                head_sha,
                status_context,
                "passed automated security scan",
            )
        write_step_summary(
            outcome_line=f"✅ No security concerns found for `{head_sha[:10]}`",
            verdict="SAFE",
            status_context=status_context,
            commit_status="success",
            summary=summary,
            envelope=envelope,
            raw_output=raw_display,
        )
        write_github_output({"verdict": "SAFE", "commit_status": "success"})
        return 0

    comment_url = ""
    if comment_on_concern and is_current_head:
        comment_body = format_concern_comment(
            head_sha=head_sha,
            status_context=status_context,
            bypass_label=bypass_label,
            summary=summary,
            findings=findings,
            guardrail_reasons=guardrail_reasons,
        )
        try:
            comment_url = upsert_scan_comment(repo, pr_number, comment_body)
            print(f"Posted security concern comment on PR #{pr_number}: {comment_url}")
        except Exception as exc:  # pylint: disable=broad-except
            print(
                f"Warning: failed to post security concern comment on PR #{pr_number}: {exc}",
                file=sys.stderr,
            )

    desc = (
        f"Blocked by guardrail: {guardrail_reasons[0]}"
        if guardrail_reasons
        else f"Security concern(s) detected ({len(findings)} finding(s)); manual review required"
        if findings
        else "Security concern(s) detected; manual review required"
    )
    set_commit_status(
        repo,
        head_sha,
        state="failure",
        context=status_context,
        description=desc,
        target_url=comment_url or run_url,
    )
    print(
        f"Security concerns detected on PR #{pr_number} ({head_sha[:10]}); "
        f"published failure status `{status_context}`."
    )

    outcome = f"🚨 Security concerns detected on `{head_sha[:10]}`"
    if comment_url:
        outcome += f" ([view comment]({comment_url}))"
    write_step_summary(
        outcome_line=outcome,
        verdict="CONCERN",
        status_context=status_context,
        commit_status="failure",
        summary=summary,
        findings=findings,
        guardrail_reasons=guardrail_reasons,
        envelope=envelope,
        raw_output=raw_display,
    )
    write_github_output({"verdict": "CONCERN", "commit_status": "failure"})
    return 1 if fail_on_concern else 0


if __name__ == "__main__":
    sys.exit(main())
