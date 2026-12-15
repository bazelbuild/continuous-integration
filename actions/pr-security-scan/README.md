# PR Security Scan Action

Scans untrusted GitHub pull requests for CI security risks before Bazel CI executes presubmit builds, and publishes a commit-SHA-bound GitHub commit status (default context: `bazelci/security-scan`).

- **Trusted actors** (repository owners, organization members, write/admin users, or trusted bots) skip scanning and receive `success` immediately. Outside `read`/`triage` collaborators are still scanned.
- **Manual reviewer bypass:** When a reviewer manually adds the configured bypass label (default: `presubmit-auto-run`), the action marks that exact commit SHA as `success` without scanning. Later `synchronize` pushes by untrusted authors are still scanned so a stale label cannot authorize new unreviewed commits. The action never adds or removes labels itself.
- **Untrusted PRs:** The action publishes `pending` while scanning, then `success` when no security concerns are found, or `failure` (plus a PR comment with detailed findings) when concerns are detected.

## Architecture

- **Safe staging (`prepare_context.py`):** Runs on `pull_request_target` with the repository's default branch checked out. Never checks out untrusted PR code. Fetches PR commits with git, extracts regular non-binary blobs directly via `git cat-file --batch` (immune to untrusted `.gitattributes` `export-ignore`/`export-subst`), and collects deterministic security signals.
- **Read-only AI analysis (Antigravity CLI):** Runs a pinned, SHA-512-verified Antigravity CLI binary with no GitHub token in its environment and read-only file permissions restricted to the workspace (denying `.git`, `/proc`, `/etc`, write, shell, URL, and MCP tools).
- **Fail-closed post-step (`apply_result.py`):** Validates structured JSON output, enforces deterministic guardrails (unsafe paths, truncated diffs/file lists, low confidence, blocking findings, and CLI/parse errors), publishes the commit status on `head_sha`, and posts or updates a PR comment on concerns.

## Usage

### Option 1: Reusable workflow (recommended)

Add `.github/workflows/pr-security-scan.yml` to any repository using Bazel CI, pinning to a commit SHA of `bazelbuild/continuous-integration`:

```yaml
name: PR Security Scan

on:
  pull_request_target:
    types: [opened, synchronize, reopened, ready_for_review, labeled]
  workflow_dispatch:
    inputs:
      pr_number:
        description: 'Pull request number to scan'
        required: true
        type: string

permissions:
  contents: read

jobs:
  security-scan:
    uses: bazelbuild/continuous-integration/.github/workflows/pr-security-scan.yml@<COMMIT_SHA>
    permissions:
      contents: read
      pull-requests: read
      issues: write
      statuses: write
    with:
      pr_number: ${{ inputs.pr_number }}
      status_context: bazelci/security-scan
      bypass_label: presubmit-auto-run
      gemini_model: ${{ vars.GEMINI_MODEL || 'gemini-4-neon' }}
    secrets:
      gemini_api_key: ${{ secrets.GEMINI_API_KEY }}
```

### Option 2: Composite action directly

Use `actions/pr-security-scan` directly if your workflow needs custom steps. Always use `step-security/harden-runner` with `egress-policy: block` and check out only the default branch (`persist-credentials: false`):

```yaml
jobs:
  security-scan:
    if: >-
      github.event_name != 'pull_request_target' ||
      github.event.action != 'labeled' ||
      github.event.label.name == 'presubmit-auto-run'
    runs-on: ubuntu-latest
    timeout-minutes: 15
    permissions:
      contents: read
      pull-requests: read
      issues: write
      statuses: write
    steps:
      - uses: step-security/harden-runner@46b06cea07f9e64621fdf066ba77ac6915163d43 # v2.22.3
        with:
          egress-policy: block
          allowed-endpoints: >
            generativelanguage.googleapis.com:443
            play.googleapis.com:443
            api.github.com:443
            github.com:443
            storage.googleapis.com:443

      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          ref: ${{ github.event.repository.default_branch || 'master' }}
          fetch-depth: 0
          filter: blob:none
          persist-credentials: false

      - uses: bazelbuild/continuous-integration/actions/pr-security-scan@<COMMIT_SHA>
        with:
          github_token: ${{ github.token }}
          status_token: ${{ secrets.BAZEL_IO_TOKEN || github.token }}
          pr_number: ${{ github.event.pull_request.number || inputs.pr_number }}
          status_context: bazelci/security-scan
          bypass_label: presubmit-auto-run
          gemini_api_key: ${{ secrets.GEMINI_API_KEY }}
```

## Inputs

| Input | Default | Description |
| :--- | :--- | :--- |
| `github_token` | *(required in action)* | Read-only token for reading PR metadata and fetching refs. Never passed to Antigravity CLI. |
| `status_token` | `github_token` | Token used in deterministic steps to publish commit statuses and post comments. Never passed to Antigravity CLI. |
| `pr_number` | *(triggering PR)* | Pull request number to scan. |
| `status_context` | `bazelci/security-scan` | GitHub commit status context name published on the PR head SHA. |
| `bypass_label` | `presubmit-auto-run` | Manual reviewer label that skips scanning and marks the commit status as `success`. Set to `''` to disable. |
| `skip_trusted_authors` | `true` | Skip scanning and mark commit status as `success` for owners, org members, write/admin users, and trusted bots. |
| `trusted_bots` | `bazel-io,bazel-skybot` | Comma-separated trusted bot logins. |
| `comment_on_concern` | `true` | Post or update a PR comment with security findings when concerns are detected. |
| `fail_on_concern` | `false` | Exit non-zero when security concerns are detected. |
| `additional_context` | `''` | Optional repo-specific security notes for the scanner. |
| `gemini_api_key` | `''` | Gemini API key. Untrusted PRs report `error` commit status (fail-closed) if unset. |
| `gemini_model` | `gemini-4-neon` | Gemini model name. |

## Outputs

| Output | Description |
| :--- | :--- |
| `verdict` | `SAFE`, `CONCERN`, `TRUSTED`, `BYPASSED`, or `SKIPPED`. |
| `commit_status` | `success`, `failure`, `error`, or empty when skipped. |

## Enabling the Gate in Bazel CI (`bazelci.py`)

Once a repository enables the workflow above, enable commit-status gating on its Buildkite pipeline via Terraform `envs`:

```hcl
envs = {
  REQUIRE_PR_SECURITY_SCAN              = "true"
  PR_SECURITY_SCAN_GITHUB_TOKEN_SECRET  = "bazelci-github-readonly-token" # Optional GCP Secret Manager secret (public-read PAT for 5,000 req/hr)
}
```

Optional environment variables in `bazelci.py`:

| Env var | Default | Description |
| :--- | :--- | :--- |
| `REQUIRE_PR_SECURITY_SCAN` | `false` | Enables polling and blocking on the PR commit status before uploading build/test steps. |
| `PR_SECURITY_SCAN_CONTEXT` | `bazelci/security-scan` | Commit status context to verify on `BUILDKITE_COMMIT`. |
| `PR_SECURITY_SCAN_TIMEOUT_SECONDS` | `300` | Max seconds to wait while the scan status is `pending` or not yet posted. |
| `PR_SECURITY_SCAN_POLL_INTERVAL_SECONDS` | `10` | Polling interval in seconds. |
| `PR_SECURITY_SCAN_GITHUB_TOKEN_SECRET` | `''` | Optional GCP Secret Manager secret name (in `CLOUD_PROJECT`) holding a read-only public-access GitHub PAT to raise the API rate limit from 60 to 5,000 req/hr. |
