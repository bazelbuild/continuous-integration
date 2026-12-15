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

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

from scan_common import (
    GUARDRAIL_BANNER_PREFIX,
    REPO_RE,
    SHA_RE,
    append_step_summary,
    is_safe_repo_rel_path,
    is_valid_status_context,
    sanitize_untrusted_str,
    truncate_status_description,
    write_github_output,
)

ALLOWED_VERDICTS = frozenset({"SAFE", "CONCERN"})
ALLOWED_CONFIDENCES = frozenset({"HIGH", "MEDIUM", "LOW"})
ALLOWED_SEVERITIES = frozenset({"CRITICAL", "HIGH", "MEDIUM", "LOW"})
BLOCKING_SEVERITIES = frozenset({"CRITICAL", "HIGH"})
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
    r"((?:^|\n)[ \t]*`{3,}.*?\n[ \t]*`{3,}|(?:^|\n)[ \t]*~{3,}.*?\n[ \t]*~{3,}|`+[^`]*`+)",
    re.DOTALL,
)
BARE_AT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.\-/])@(?=[A-Za-z0-9])")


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


def get_live_pr_state(repo, pr_number):
    res = gh_api_request("GET", f"repos/{repo}/pulls/{pr_number}")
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


def post_concern_comment(repo, pr_number, body):
    res = gh_api_request("POST", f"repos/{repo}/issues/{pr_number}/comments", payload={"body": body})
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
        parts = MARKDOWN_CODE_SPAN_RE.split(cleaned)
        for idx in range(0, len(parts), 2):
            parts[idx] = BARE_AT_MENTION_RE.sub("@\u200b", parts[idx])
        cleaned = "".join(parts)
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def load_gemini_output():
    """Loads `(scan_data_dict, envelope_dict)` from `gemini-artifacts/stdout.log`."""
    raw = pathlib.Path("gemini-artifacts/stdout.log").read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        raise ValueError("gemini-artifacts/stdout.log is empty")
    envelope = json.loads(raw, strict=False)
    if not isinstance(envelope, dict):
        raise ValueError("Antigravity CLI output is not a JSON object")

    cli_status = str(envelope.get("status") or "").strip().upper()
    if cli_status and cli_status not in ALLOWED_CLI_STATUSES:
        raise ValueError(f"Antigravity CLI reported non-success status {cli_status!r}")

    structured = envelope.get("structured_output")
    if isinstance(structured, dict):
        return structured, envelope

    response = envelope.get("response")
    if isinstance(response, str) and response.strip():
        parsed = json.loads(response.strip(), strict=False)
        if isinstance(parsed, dict) and "verdict" in parsed:
            return parsed, envelope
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
    if isinstance(envelope, dict):
        denied = envelope.get("denied_actions")
        if isinstance(denied, list) and denied:
            reasons.append(f"Antigravity CLI denied {len(denied)} tool action(s)")
    if raw_verdict not in ALLOWED_VERDICTS:
        reasons.append(f"unrecognized verdict `{sanitize_untrusted_str(raw_verdict, 40)}`")
    if confidence == "LOW" or confidence not in ALLOWED_CONFIDENCES:
        reasons.append(f"model confidence was `{sanitize_untrusted_str(confidence or 'UNKNOWN', 40)}`")
    if raw_verdict == "SAFE" and any(f["severity"] in BLOCKING_SEVERITIES for f in findings):
        reasons.append("CRITICAL or HIGH severity finding(s) were reported")

    if raw_verdict != "SAFE" or reasons:
        return "CONCERN", reasons
    return "SAFE", []


def format_concern_comment(*, head_sha, status_context, bypass_label, summary, findings, guardrail_reasons):
    override_hint = (
        f"unblock the build in Buildkite or add the `{bypass_label}` label"
        if bypass_label
        else "unblock the build in Buildkite"
    )
    lines = [
        "## 🛡️ Automated PR Security Scan — Manual Review Required",
        "",
        f"Commit `{head_sha[:10]}` failed the `{status_context}` check. "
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
    context = json.loads(pathlib.Path(".gemini/context.json").read_text(encoding="utf-8"))
    repo = str(context.get("repository") or "").strip()
    pr_number = int(context["pull_request_number"])
    head_sha = str(context.get("head_sha") or "").strip()
    status_context = str(context.get("status_context") or "").strip()
    if not REPO_RE.fullmatch(repo) or pr_number <= 0 or not SHA_RE.fullmatch(head_sha):
        raise ValueError("Invalid repository, PR number, or head_sha in context.json")
    if not is_valid_status_context(status_context):
        raise ValueError(f"Invalid status_context in context.json: {status_context!r}")
    return context, repo, pr_number, head_sha, status_context


def _record_outcome(outcome_line, verdict, status_context, commit_status):
    lines = [f"- **Outcome:** {outcome_line}", f"- **Verdict:** `{verdict}`"]
    if commit_status:
        lines.append(f"- **Commit Status (`{status_context}`):** `{commit_status}`")
    append_step_summary(lines)
    write_github_output({"verdict": verdict, "commit_status": commit_status})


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
    _record_outcome(outcome_line, "CONCERN", status_context, "error")


def handle_pending():
    context, repo, _, head_sha, status_context = _load_validated_context()
    set_commit_status(
        repo,
        head_sha,
        state="pending",
        context=status_context,
        description="Running automated PR security scan...",
        target_url=build_run_url(repo, context.get("run_id")),
    )
    return 0


def handle_missing_key():
    context, repo, pr_number, head_sha, status_context = _load_validated_context()
    if context.get("missing_api_key") is not True:
        raise RuntimeError("context.json does not confirm missing_api_key")
    set_commit_status(
        repo,
        head_sha,
        state="error",
        context=status_context,
        description="Security scan unavailable: GEMINI_API_KEY is not configured",
        target_url=build_run_url(repo, context.get("run_id")),
    )
    _record_outcome(
        f"⚠️ Skipped PR #{pr_number} (`GEMINI_API_KEY` not configured)",
        "SKIPPED",
        status_context,
        "error",
    )
    return 0


def handle_bypass():
    context, repo, pr_number, head_sha, status_context = _load_validated_context()
    bypass_reason = str(context.get("bypass_reason") or "").strip()
    bypass_label = str(context.get("bypass_label") or "").strip()
    if bypass_reason not in ("label", "trusted_author"):
        raise RuntimeError(f"Unexpected bypass_reason={bypass_reason!r}")

    live_state, live_head_sha, live_labels = get_live_pr_state(repo, pr_number)
    if live_state != "open":
        _record_outcome(f"⏭️ Skipped PR #{pr_number} (`state={live_state}`)", "SKIPPED", status_context, "")
        return 0

    if bypass_reason == "label":
        if not bypass_label or bypass_label not in live_labels or live_head_sha != head_sha:
            _record_outcome(
                f"⏭️ Skipped label bypass on PR #{pr_number} (label removed or head SHA changed)",
                "SKIPPED",
                status_context,
                "",
            )
            return 0
        desc = f"Skipped scan: PR has '{bypass_label}' label"
        verdict = "BYPASSED"
        outcome = f"✅ Bypassed scan via manual label `{bypass_label}` (`{head_sha[:10]}`)"
    else:
        if context.get("trusted_author") is not True:
            raise RuntimeError("context.json does not confirm trusted_author")
        author = sanitize_untrusted_str(context.get("pr_author") or "", max_len=80)
        desc = f"Skipped scan: trusted author ({author})"
        verdict = "TRUSTED"
        outcome = f"✅ Skipped scan for trusted author `{author}` (`{head_sha[:10]}`)"

    set_commit_status(
        repo,
        head_sha,
        state="success",
        context=status_context,
        description=desc,
        target_url=build_run_url(repo, context.get("run_id")),
    )
    _record_outcome(outcome, verdict, status_context, "success")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--pending", action="store_true")
    mode.add_argument("--bypass", action="store_true")
    mode.add_argument("--missing-key", action="store_true")
    args = parser.parse_args(argv)

    if args.pending:
        return handle_pending()
    if args.bypass:
        return handle_bypass()
    if args.missing_key:
        return handle_missing_key()

    context, repo, pr_number, head_sha, status_context = _load_validated_context()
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
        _record_outcome(f"⏭️ PR #{pr_number} is no longer open (`state={live_state}`)", "SKIPPED", status_context, "")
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
            _record_outcome(
                f"✅ PR #{pr_number} gained `{bypass_label}` label during scan (`{head_sha[:10]}`)",
                "BYPASSED",
                status_context,
                "success",
            )
        else:
            _record_outcome(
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
        _record_outcome(f"✅ No security concerns found for `{head_sha[:10]}`", "SAFE", status_context, "success")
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
    _record_outcome(outcome, "CONCERN", status_context, "failure")
    return 0


if __name__ == "__main__":
    sys.exit(main())
