#!/bin/bash
#
# Copyright 2018 The Bazel Authors. All rights reserved.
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

# Fail on errors.
# Fail when using undefined variables.
# Print all executed commands.
# Fail when any command in a pipe fails.
set -euxo pipefail

### Prevent dpkg / apt-get / debconf from trying to access stdin.
export DEBIAN_FRONTEND="noninteractive"

### Mount tmpfs to buildkite-agent's home.
AGENT_HOME="/var/lib/buildkite-agent"
mkdir -p "${AGENT_HOME}/.cache/bazel/_bazel_buildkite-agent"
chown -R buildkite-agent:buildkite-agent "${AGENT_HOME}"
chmod 0755 "${AGENT_HOME}"

### Get configuration parameters.
IS_TESTING="false"
case $(hostname -f) in
  *.bazel-public.*)
    ARTIFACT_BUCKET="bazel-trusted-buildkite-artifacts"
    TOKEN_SECRET_NAME="bazel-trusted-buildkite-agent-token"
    TOKEN_PROJECT="bazel-public"
    ;;
  *.bazel-untrusted.*)
    case $(hostname -f) in
      *-testing-*)
        IS_TESTING="true"
        ARTIFACT_BUCKET="bazel-testing-buildkite-artifacts"
        TOKEN_SECRET_NAME="bazel-testing-buildkite-agent-token"
        TOKEN_PROJECT="bazel-untrusted"
        ;;
      *)
        ARTIFACT_BUCKET="bazel-untrusted-buildkite-artifacts"
        TOKEN_SECRET_NAME="bazel-buildkite-agent-token"
        TOKEN_PROJECT="bazel-untrusted"
        ;;
    esac
esac

if [[ "${IS_TESTING}" == "true" ]]; then
  ### Install testing-only Docker seccomp and AppArmor profiles if provided via metadata.
  METADATA_BASE="http://metadata.google.internal/computeMetadata/v1/instance/attributes"
  TMP_PROFILE=$(mktemp)
  for pair in \
      "docker-seccomp-logonly:/etc/docker/seccomp/docker-default-log-only.json" \
      "docker-seccomp-enforce:/etc/docker/seccomp/bazel-linux-sandbox.json"; do
    attr="${pair%%:*}"
    dest="${pair#*:}"
    if curl -fsS -H "Metadata-Flavor: Google" "${METADATA_BASE}/${attr}" -o "${TMP_PROFILE}"; then
      install -d -m 0755 /etc/docker/seccomp
      install -m 0644 "${TMP_PROFILE}" "${dest}"
    fi
  done
  for pair in \
      "docker-apparmor-complain:/etc/apparmor.d/bazel-ci-sandbox-complain" \
      "docker-apparmor-enforce:/etc/apparmor.d/bazel-ci-sandbox"; do
    attr="${pair%%:*}"
    dest="${pair#*:}"
    if curl -fsS -H "Metadata-Flavor: Google" "${METADATA_BASE}/${attr}" -o "${TMP_PROFILE}"; then
      install -d -m 0755 /etc/apparmor.d
      install -m 0644 "${TMP_PROFILE}" "${dest}"
      if command -v apparmor_parser >/dev/null 2>&1; then
        apparmor_parser -r -W "${dest}" \
          || echo "Warning: failed to load AppArmor profile ${dest}" >&2
      fi
    fi
  done
  rm -f "${TMP_PROFILE}"
  # Disable kernel printk rate limiting on testing VMs so seccomp/AppArmor audit lines are not suppressed.
  sysctl -w kernel.printk_ratelimit=0 kernel.printk_ratelimit_burst=10000 || true
  # Allow buildkite-agent to read kernel audit logs in the pre-exit hook during testing runs.
  usermod -aG systemd-journal,adm buildkite-agent || true
fi

### Configure and start Docker.
systemctl start docker

### Ensure that Docker images can be downloaded from GCR.
gcloud auth configure-docker --quiet
sudo -H -u buildkite-agent gcloud auth configure-docker --quiet

QUEUE="default"
if [[ "$(uname -m)" == "aarch64" ]]; then
  QUEUE="arm64"
fi

### Remove any Git hooks from the local Git mirror directory.
if [[ -d /var/lib/gitmirrors ]]; then
  find /var/lib/gitmirrors -type d -name hooks -exec rm -rf {} + || true
fi

### Write the Buildkite agent configuration.
# Run in a subshell with command tracing disabled so the agent token is neither
# printed to the startup log nor retained in shell state.
(
  set +x
  BUILDKITE_TOKEN=$(gcloud secrets versions access latest --secret="${TOKEN_SECRET_NAME}" --project "${TOKEN_PROJECT}")
  cat > /etc/buildkite-agent/buildkite-agent.cfg <<EOF
token="${BUILDKITE_TOKEN}"
name="%hostname"
tags="queue=${QUEUE},kind=docker,os=linux"
build-path="/var/lib/buildkite-agent/builds"
git-mirrors-path="/var/lib/gitmirrors"
git-clone-mirror-flags="-v --bare"
protect-dangerous-git-environment-variables=true
hooks-path="/etc/buildkite-agent/hooks"
plugins-path="/etc/buildkite-agent/plugins"
no-local-hooks=true
no-plugins=false
disconnect-after-job=true
health-check-addr=0.0.0.0:8080
EOF
)

### Add the Buildkite agent hooks.
cat > /etc/buildkite-agent/hooks/environment <<EOF
#!/bin/bash
set -euo pipefail
export BUILDKITE_ARTIFACT_UPLOAD_DESTINATION="gs://${ARTIFACT_BUCKET}/\${BUILDKITE_JOB_ID}"
# google-bazel-presubmit, google-rules-cc-presubmit, and google-rules-java-presubmit
# build unsubmitted Gerrit changes with branch=master/main, which never pass
# Buildkite agent v4's strict commit verification. This has to be set from a
# hook: under the default checkout-override-mode (from-job), the agent ignores
# BUILDKITE_GIT_COMMIT_VERIFICATION from pipeline/step env.
case "\${BUILDKITE_PIPELINE_SLUG:-}" in
  google-bazel-presubmit|google-rules-cc-presubmit|google-rules-java-presubmit)
    export BUILDKITE_GIT_COMMIT_VERIFICATION=off
    ;;
esac
EOF

### 1. Capture Job Start Time
cat > /etc/buildkite-agent/hooks/pre-checkout <<'EOF'
#!/bin/bash
NOW=$(date +%s%3N)
echo "JOB_START_TIME: ${NOW}"
buildkite-agent env set "JOB_START_TIME=$NOW"
EOF

### 2. Calculate Checkout Duration
cat > /etc/buildkite-agent/hooks/post-checkout <<'EOF'
#!/bin/bash
CHECKOUT_END_TIME=$(date +%s%3N)
START_TIME=$(buildkite-agent env get JOB_START_TIME)
if [[ -z "${START_TIME}" || ! "${START_TIME}" =~ ^[0-9]+$ ]]; then
  echo "JOB_START_TIME is missing or non-numeric; skipping checkout duration metrics."
  exit 0
fi
DIFF=$((CHECKOUT_END_TIME - START_TIME))
CHECKOUT_DURATION_S=$(printf "%d.%03d" $((DIFF / 1000)) $((DIFF % 1000)))
echo "CHECKOUT_END_TIME: ${CHECKOUT_END_TIME}"
echo "CHECKOUT_DURATION_S: ${CHECKOUT_DURATION_S}"
buildkite-agent env set "CHECKOUT_END_TIME=${CHECKOUT_END_TIME}"
buildkite-agent env set "CHECKOUT_DURATION_S=${CHECKOUT_DURATION_S}"
EOF

if [[ "${IS_TESTING}" == "true" ]]; then
  ### 3. Upload kernel seccomp/AppArmor audit logs before VM poweroff (opt-in testing only).
  cat > /etc/buildkite-agent/hooks/pre-exit <<'EOF'
#!/bin/bash
if [[ -n "${BAZELCI_DOCKER_SECURITY_MODE:-}" ]]; then
  AUDIT_DIR=$(mktemp -d)
  journalctl -k -o cat 2>/dev/null \
    | grep -E 'type=1326|apparmor="(ALLOWED|DENIED)"|kauditd_printk_skb' \
    > "${AUDIT_DIR}/seccomp-apparmor-audit.log" || true
  if [[ -s "${AUDIT_DIR}/seccomp-apparmor-audit.log" ]]; then
    (cd "${AUDIT_DIR}" && buildkite-agent artifact upload "seccomp-apparmor-audit.log") || true
  fi
  rm -rf "${AUDIT_DIR}"
fi
exit 0
EOF
fi


### Fix permissions of the Buildkite agent configuration files and hooks.
chmod 0400 /etc/buildkite-agent/buildkite-agent.cfg
chmod 0500 /etc/buildkite-agent/hooks/*
chown -R buildkite-agent:buildkite-agent /etc/buildkite-agent

### Start the Buildkite agent service.
systemctl start buildkite-agent

exit 0
