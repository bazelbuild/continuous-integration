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
"""Validates PR security scan output, publishes commit status, and posts findings on concerns."""

import json
import os
import pathlib
import re
import sys

import scan_common
from scan_common import (
    GUARDRAIL_BANNER_PREFIX,
    REPO_RE,
    SHA_RE,
    build_run_url,
    is_safe_repo_rel_path,
    is_valid_status_context,
    parse_notify_mentions,
    record_outcome,
    sanitize_untrusted_str,
    set_commit_status,
)

ALLOWED_VERDICTS = frozenset({"SAFE", "CONCERN"})
ALLOWED_CONFIDENCES = frozenset({"HIGH", "MEDIUM", "LOW"})
ALLOWED_SEVERITIES = frozenset({"CRITICAL", "HIGH", "MEDIUM", "LOW"})
ALLOWED_CLI_STATUSES = frozenset({"SUCCESS", "OK"})
SEVERITY_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
SEVERITY_EMOJI = {"CRITICAL": "🔴", "HIGH": "🟠", "MEDIUM": "🟡", "LOW": "🔵"}

MAX_FINDINGS = 20
MAX_PARSED_FINDINGS = 200
MAX_SUMMARY_CHARS = 2000
MAX_EXPLANATION_CHARS = 1500
MAX_COMMENT_CHARS = 60000

FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(file://[^)]+\)")
MARKDOWN_CODE_SPAN_RE = re.compile(
    r"(?:^|\n)[ \t]*(?P<fence>`{3,}|~{3,})[^\n]*\n.*?\n[ \t]*(?P=fence)[ \t]*(?=\n|$)"
    r"|(?<!`)(?P<ticks>`+)(?!`).+?(?<!`)(?P=ticks)(?!`)",
    re.DOTALL,
)
BARE_AT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.\-/])@(?=[A-Za-z0-9])")


def get_live_pr_state(repo, pr_number):
    res = scan_common.gh_api_request("GET", f"repos/{repo}/pulls/{pr_number}")
    if res.returncode != 0:
        raise RuntimeError(f"Failed to fetch PR #{pr_number} (exit {res.returncode}): {res.stderr.strip()}")
    data = json.loads(res.stdout)
    state = str(data.get("state") or "").strip().lower()
    head_sha = str((data.get("head") or {}).get("sha") or "").strip()
    labels = {
        str(lbl.get("name") or "")
        for lbl in (data.get("labels") or [])
        if isinstance(lbl, dict) and lbl.get("name")
    }
    return state, head_sha, labels


def post_concern_comment(repo, pr_number, body):
    res = scan_common.gh_api_request("POST", f"repos/{repo}/issues/{pr_number}/comments", payload={"body": body})
    if res.returncode != 0:
        raise RuntimeError(
            f"Failed to post PR comment on #{pr_number} (exit {res.returncode}): {res.stderr.strip()}"
        )
    try:
        return json.loads(res.stdout).get("html_url") or ""
    except json.JSONDecodeError:
        return ""


def sanitize_markdown(text, *, max_len=0):
    cleaned = str(text or "").strip()
    if "file://" in cleaned:
        cleaned = FILE_LINK_RE.sub(lambda m: f"`{m.group(1).strip('`')}`", cleaned)
    if "@" in cleaned:
        out = []
        last = 0
        for match in MARKDOWN_CODE_SPAN_RE.finditer(cleaned):
            out.append(BARE_AT_MENTION_RE.sub("@\u200b", cleaned[last : match.start()]))
            out.append(match.group(0))
            last = match.end()
        out.append(BARE_AT_MENTION_RE.sub("@\u200b", cleaned[last:]))
        cleaned = "".join(out)
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def _validate_scan_data(data):
    if not isinstance(data, dict):
        raise ValueError("Scan result is not a JSON object")
    for field in ("verdict", "confidence", "summary"):
        if not isinstance(data.get(field), str):
            raise ValueError(f"Scan result missing or non-string {field!r} field")
    findings = data.get("findings")
    if not isinstance(findings, list) or not all(isinstance(item, dict) for item in findings):
        raise ValueError("Scan result 'findings' must be a JSON array of objects")
    return data


def _state_dir():
    return pathlib.Path(os.environ.get("SCAN_STATE_DIR") or ".pr-security-scan-state")


def load_gemini_output():
    """Loads `(scan_data_dict, envelope_dict)` from `stdout.log` in the scan state directory."""
    stdout_path = _state_dir() / "stdout.log"
    raw = stdout_path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        raise ValueError("stdout.log is empty")
    envelope = json.loads(raw, strict=False)
    if not isinstance(envelope, dict):
        raise ValueError("Antigravity CLI output is not a JSON object")

    cli_status = str(envelope.get("status") or "").strip().upper()
    if cli_status not in ALLOWED_CLI_STATUSES:
        raise ValueError(f"Antigravity CLI reported non-success status {cli_status!r}")

    finished_reason = str(envelope.get("finished_reason") or "").strip()
    if finished_reason:
        raise ValueError(f"Antigravity CLI stopped early (finished_reason={finished_reason!r})")

    if "structured_output" in envelope and envelope["structured_output"] is not None:
        return _validate_scan_data(envelope["structured_output"]), envelope

    response = envelope.get("response")
    if isinstance(response, str) and response.strip():
        parsed = json.loads(response.strip(), strict=False)
        return _validate_scan_data(parsed), envelope
    raise ValueError("Antigravity CLI output did not contain structured_output JSON")


def normalize_findings(raw_findings, workspace_root=""):
    """Validates, sanitizes, and severity-sorts findings before capping at `MAX_FINDINGS`."""
    if not isinstance(raw_findings, list):
        return []
    normalized = []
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
        if workspace_root:
            ws_prefix = workspace_root.rstrip("/") + "/"
            if raw_path.startswith(ws_prefix):
                raw_path = raw_path[len(ws_prefix) :]
        raw_path = raw_path.lstrip("/")
        safe_path = (
            raw_path if is_safe_repo_rel_path(raw_path) else sanitize_untrusted_str(raw_path, max_len=200)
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
    """Enforces fail-closed deterministic guardrails over the model's verdict."""
    reasons = []
    if context.get("has_unsafe_paths"):
        reasons.append("PR contains unsafe repository-relative file path(s)")
    if context.get("files_truncated"):
        reasons.append("PR changed file count exceeded the automated scan limit")
    if context.get("diff_truncated"):
        reasons.append("PR diff size exceeded the automated scan limit")
    if context.get("has_binary_files"):
        reasons.append("PR adds or modifies binary file(s) whose contents cannot be inspected as text")
    if context.get("has_submodule_changes"):
        reasons.append("PR adds or modifies git submodule pointer(s)")
    if isinstance(envelope, dict):
        denied = envelope.get("denied_actions")
        if isinstance(denied, list) and denied:
            reasons.append(f"Antigravity CLI denied {len(denied)} tool action(s)")
    if raw_verdict not in ALLOWED_VERDICTS:
        reasons.append(f"unrecognized verdict `{sanitize_untrusted_str(raw_verdict, 40)}`")
    if confidence == "LOW" or confidence not in ALLOWED_CONFIDENCES:
        reasons.append(f"model confidence was `{sanitize_untrusted_str(confidence or 'UNKNOWN', 40)}`")
    if raw_verdict == "SAFE" and findings:
        reasons.append("model returned SAFE despite reporting security finding(s)")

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
    notify_mentions=(),
):
    override_hint = (
        f"unblock the build in Buildkite for this commit only, or add the `{bypass_label}` label "
        "for trusted contributors to pass the GitHub check and skip scanning on future commits"
        if bypass_label
        else "unblock the build in Buildkite"
    )
    mentions = ("@bazelbuild/bazel-oss",) + tuple(
        m for m in notify_mentions if m.lower() != "@bazelbuild/bazel-oss"
    )
    cc_suffix = f" (cc {' '.join(mentions)})"
    lines = [
        "## 🛡️ Automated PR Security Scan — Manual Review Required",
        "",
        f"Commit `{head_sha[:10]}` failed the `{status_context}` check{cc_suffix}. "
        f"A repository maintainer can review the changes and {override_hint} "
        "if the PR is safe to run on CI.",
        "",
    ]
    if guardrail_reasons:
        lines.extend([f"{GUARDRAIL_BANNER_PREFIX} {'; '.join(guardrail_reasons)}.", ""])
    if summary:
        lines.extend([f"**Summary:** {summary}", ""])
    if findings:
        lines.extend(["### Findings", ""])
        for f in findings:
            emoji = SEVERITY_EMOJI.get(f["severity"], "⚠️")
            loc = ""
            if f["path"]:
                loc = f" (`{f['path']}:{f['line']}`)" if f["line"] else f" (`{f['path']}`)"
            lines.append(f"- {emoji} **{f['severity']}** — `{f['category']}`{loc}: {f['explanation']}")
        lines.append("")
    body = "\n".join(lines).rstrip() + "\n"
    if len(body) > MAX_COMMENT_CHARS:
        suffix = "\n\n... *(comment truncated due to GitHub length limit)*\n"
        body = body[: MAX_COMMENT_CHARS - len(suffix)].rstrip() + suffix
    return body


def _load_validated_context():
    context = json.loads((_state_dir() / "context.json").read_text(encoding="utf-8"))
    repo = str(context.get("repository") or "").strip()
    pr_number = int(context["pull_request_number"])
    head_sha = str(context.get("head_sha") or "").strip()
    status_context = str(context.get("status_context") or "").strip()
    if not REPO_RE.fullmatch(repo) or pr_number <= 0 or not SHA_RE.fullmatch(head_sha):
        raise ValueError("Invalid repository, PR number, or head_sha in context.json")
    if not is_valid_status_context(status_context):
        raise ValueError(f"Invalid status_context in context.json: {status_context!r}")
    return context, repo, pr_number, head_sha, status_context


def _fail_closed_on_error(repo, pr_number, head_sha, status_context, run_url, outcome_line):
    try:
        set_commit_status(
            repo,
            head_sha,
            state="error",
            context=status_context,
            description="Automated security scan failed; manual review required",
            target_url=run_url,
        )
    except Exception as exc:  # pylint: disable=broad-except
        print(f"Warning: could not publish error commit status on PR #{pr_number}: {exc}", file=sys.stderr)
    record_outcome(outcome_line, "CONCERN", status_context, "error")


def main():
    context, repo, pr_number, head_sha, status_context = _load_validated_context()
    notify_mentions = parse_notify_mentions(os.environ.get("NOTIFY_ON_CONCERN", ""))
    run_url = build_run_url(repo, context.get("run_id"))
    if os.environ.get("CLI_FAILED", "").strip().lower() == "true":
        _fail_closed_on_error(
            repo, pr_number, head_sha, status_context, run_url, "❌ Antigravity CLI exited with an error"
        )
        return 1

    try:
        scan_data, envelope = load_gemini_output()
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _fail_closed_on_error(
            repo, pr_number, head_sha, status_context, run_url, f"❌ Invalid CLI output (`{exc}`)"
        )
        return 1

    raw_verdict = str(scan_data.get("verdict") or "").strip().upper()
    confidence = str(scan_data.get("confidence") or "").strip().upper()
    summary = sanitize_markdown(scan_data.get("summary") or "", max_len=MAX_SUMMARY_CHARS)
    findings = normalize_findings(
        scan_data.get("findings") or [],
        workspace_root=str(context.get("workspace_root") or "").strip(),
    )
    final_verdict, guardrail_reasons = evaluate_guardrails(
        context, raw_verdict, confidence, findings, envelope=envelope
    )

    try:
        live_state, live_head_sha, live_labels = get_live_pr_state(repo, pr_number)
    except Exception as exc:  # pylint: disable=broad-except
        _fail_closed_on_error(
            repo, pr_number, head_sha, status_context, run_url, f"❌ Failed to read live PR state (`{exc}`)"
        )
        return 1
    if live_state != "open":
        record_outcome(f"⏭️ PR #{pr_number} is no longer open (`state={live_state}`)", "SKIPPED", status_context, "")
        return 0

    bypass_label = str(context.get("bypass_label") or "").strip()
    if bypass_label and bypass_label in live_labels:
        if live_head_sha == head_sha:
            set_commit_status(
                repo,
                head_sha,
                state="success",
                context=status_context,
                description=f"Skipped scan: PR has '{bypass_label}' label",
                target_url=run_url,
            )
            record_outcome(
                f"✅ PR #{pr_number} gained `{bypass_label}` label during scan (`{head_sha[:10]}`)",
                "BYPASSED",
                status_context,
                "success",
            )
        else:
            record_outcome(
                f"⏭️ PR #{pr_number} now has `{bypass_label}` label on a newer commit",
                "SKIPPED",
                status_context,
                "",
            )
        return 0

    if final_verdict == "SAFE":
        set_commit_status(
            repo,
            head_sha,
            state="success",
            context=status_context,
            description="No CI security concerns found",
            target_url=run_url,
        )
        record_outcome(f"✅ No security concerns found for `{head_sha[:10]}`", "SAFE", status_context, "success")
        return 0

    comment_url = ""
    if live_head_sha == head_sha:
        comment_body = format_concern_comment(
            head_sha=head_sha,
            status_context=status_context,
            bypass_label=bypass_label,
            summary=summary,
            findings=findings,
            guardrail_reasons=guardrail_reasons,
            notify_mentions=notify_mentions,
        )
        try:
            comment_url = post_concern_comment(repo, pr_number, comment_body)
        except Exception as exc:  # pylint: disable=broad-except
            print(f"Warning: failed to post comment on PR #{pr_number}: {exc}", file=sys.stderr)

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
    outcome = f"🚨 Security concerns detected on `{head_sha[:10]}`"
    if comment_url:
        outcome += f" ([view comment]({comment_url}))"
    record_outcome(outcome, "CONCERN", status_context, "failure")
    return 0


if __name__ == "__main__":
    sys.exit(main())
