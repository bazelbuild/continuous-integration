# PR Security Scan Action

Scans untrusted GitHub pull requests for CI security risks before Bazel CI executes presubmit builds, and publishes a commit-SHA-bound GitHub commit status (default: `bazelci/security-scan`).

- **Trusted authors** skip scanning and receive `success` immediately. `prepare_context.py` fetches the PR from GitHub's REST API (`GET /repos/{owner}/{repo}/pulls/{pr_number}`) and trusts the author only if:
  - `author_association` is `OWNER` (repository owner) or `MEMBER` (organization member), or
  - `user.login` matches a built-in trusted bot (`bazel-io` or `bazel-skybot`).
  - Outside collaborators (`COLLABORATOR`, which includes read-only and triage-only users), `CONTRIBUTOR`, `FIRST_TIME_CONTRIBUTOR`, and `NONE` are always scanned.
- **Manual reviewer bypass:** When a reviewer adds `bypass_label` (default: `presubmit-auto-run`), that exact commit SHA is marked `success` without scanning. Subsequent `synchronize` pushes by untrusted authors are still scanned. The action never adds or removes labels.
- **Untrusted PRs:** Publishes `pending` while scanning, `success` when no security concerns are found, `failure` (plus a PR comment with findings) on concerns or fail-closed guardrails, and `error` on CLI or configuration failures.

## Usage

### Reusable workflow (recommended)

Add `.github/workflows/pr-security-scan.yml` to any repository using Bazel CI, pinned to a commit SHA of `bazelbuild/continuous-integration`:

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
    secrets:
      gemini_api_key: ${{ secrets.GEMINI_API_KEY }}
```

### Inputs & Outputs

| Input | Default | Description |
| :--- | :--- | :--- |
| `github_token` | *(action only)* | GitHub token for reading PR metadata, publishing commit statuses, and posting comments. Never passed to Antigravity CLI. |
| `pr_number` | *(triggering PR)* | Pull request number to scan. |
| `status_context` | `bazelci/security-scan` | Commit status context published on the PR head SHA. |
| `bypass_label` | `presubmit-auto-run` | Manual reviewer label that skips scanning for the current commit SHA (`''` disables). |
| `gemini_api_key` | `''` | Gemini API key (untrusted PRs publish `error` if unset). |
| `gemini_model` | `gemini-4-neon` | Gemini model name. |

Outputs: `verdict` (`SAFE`, `CONCERN`, `TRUSTED`, `BYPASSED`, or `SKIPPED`) and `commit_status` (`success`, `failure`, `error`, or empty).

## Enabling the Gate in Bazel CI (`bazelci.py`)

Enable commit-status gating per pipeline via Buildkite Terraform `envs`:

```hcl
envs = {
  REQUIRE_PR_SECURITY_SCAN = "true"
}
```

To raise the GitHub API rate limit from 60 to 5,000 requests/hour, store a public-read GitHub PAT (e.g. from `bazel-skybot`) in GCP Secret Manager under the fixed secret name `bazelci-github-readonly-token` in `bazel-untrusted`. If the secret is absent, `bazelci.py` falls back to unauthenticated requests.
