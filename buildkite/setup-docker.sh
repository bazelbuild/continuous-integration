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

### Setup script for an Ubuntu 18.04 LTS based Docker host.

# Fail on errors.
# Fail when using undefined variables.
# Print all executed commands.
# Fail when any command in a pipe fails.
set -euxo pipefail

### Prevent dpkg / apt-get / debconf from trying to access stdin.
export DEBIAN_FRONTEND="noninteractive"

sanitize_git_mirrors() {
  # Defense-in-depth: strip hooks, reject symlinks, and reset bare-repo configs
  # so unpacked mirror archives cannot execute arbitrary Git hooks or helpers.
  if [[ -n "$(find /var/lib/gitmirrors -type l -print -quit)" ]]; then
    echo "Symlinks found in /var/lib/gitmirrors; aborting." >&2
    exit 1
  fi
  for repo_dir in /var/lib/gitmirrors/*; do
    if [[ -d "${repo_dir}" ]]; then
      rm -rf "${repo_dir}/hooks"
      if [[ -f "${repo_dir}/config" ]]; then
        remote_url=$(git config --file "${repo_dir}/config" --get remote.origin.url || true)
        cat > "${repo_dir}/config" <<'GITCFG'
[core]
	repositoryformatversion = 0
	filemode = true
	bare = true
[pack]
	compression = 9
GITCFG
        if [[ "${remote_url}" =~ ^(https://|git@[A-Za-z0-9][A-Za-z0-9._-]*:) ]]; then
          git config --file "${repo_dir}/config" -- remote.origin.url "${remote_url}"
          git config --file "${repo_dir}/config" -- remote.origin.fetch "+refs/heads/*:refs/heads/*"
        fi
      fi
    fi
  done
}

# If /var/lib/gitmirrors already exists, this VM booted from a previous image (incremental refresh), so skip initial OS/SDK setup and only refresh the mirrors.
if [[ ! -d /var/lib/gitmirrors ]]; then

### Install base packages.
{
  apt-get -y update
  apt-get -y dist-upgrade
  apt-get -y install python-is-python3 openjdk-11-jdk-headless unzip
}

### Disable automatic upgrades, as they can interfere with our startup scripts.
{
  cat > /etc/apt/apt.conf.d/10periodic <<'EOF'
APT::Periodic::Enable "0";
EOF
}

### Increase file descriptor limits
{
  cat >> /etc/security/limits.conf <<'EOF'
*                soft    nofile          100000
*                hard    nofile          100000
EOF
}

### Patch the filesystem options to increase I/O performance
{
  if [[ "$(uname -m)" != "aarch64" ]]; then
    ROOT_DEV=$(findmnt -n -o SOURCE /)
    tune2fs -o ^acl,journal_data_writeback,nobarrier "${ROOT_DEV}"
    cat > /etc/fstab <<'EOF'
LABEL=cloudimg-rootfs    /            ext4    defaults,noatime,commit=300,journal_async_commit    0 0
LABEL=UEFI               /boot/efi    vfat    defaults,noatime                                    0 0
EOF
  fi
}

### Install the Buildkite Agent on production images.
{
  apt-key adv --keyserver hkp://keyserver.ubuntu.com:80 \
      --recv-keys 32A37959C2FA5C3C99EFBC32A79206696452D198
  add-apt-repository -y "deb https://apt.buildkite.com/buildkite-agent stable main"
  apt-get -y update
  apt-get -y install buildkite-agent

  # Disable the Buildkite agent service, as the startup script has to mount /var/lib/buildkite-agent
  # first.
  systemctl disable buildkite-agent

  mkdir -p /etc/systemd/system/buildkite-agent.service.d
  cat > /etc/systemd/system/buildkite-agent.service.d/10-oneshot-agent.conf <<'EOF'
[Service]
# Only run one job, then shutdown the machine (so that the instance group replaces it with a fresh one).
Restart=no
PermissionsStartOnly=true
ExecStopPost=/bin/systemctl poweroff
EOF

  cat > /etc/systemd/system/buildkite-agent.service.d/10-disable-tasks-accounting.conf <<'EOF'
[Service]
# Disable tasks accounting, because Bazel is prone to run into resource limits there.
# This fixes the "cgroup: fork rejected by pids controller" error that some CI jobs triggered.
TasksAccounting=no
EOF

  cat > /etc/systemd/system/buildkite-agent.service.d/10-environment.conf <<'EOF'
[Service]
# Setup some environment variables that we need.
Environment=ANDROID_HOME=/opt/android-sdk-linux
Environment=ANDROID_NDK_HOME=/opt/android-ndk-r15c
Environment=CLOUDSDK_PYTHON=/usr/bin/python
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
EOF
}

### Let 'localhost' resolve to '::1', otherwise one of Envoy's tests fails.
{
  sed -i 's/^::1 .*/::1 localhost ip6-localhost ip6-loopback/' /etc/hosts
}

### Install Docker.
{
  apt-get -y install apt-transport-https ca-certificates

  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /usr/share/keyrings/docker-archive-keyring.gpg
  echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/docker-archive-keyring.gpg] https://download.docker.com/linux/ubuntu \
      $(lsb_release -cs) stable" | tee /etc/apt/sources.list.d/docker.list > /dev/null

  apt-get -y update
  apt-get -y install docker-ce docker-ce-cli containerd.io

  # Disable the Docker service, as the startup script has to mount /var/lib/docker first.
  systemctl disable docker
  systemctl stop docker

  # Add buildkite-agent to the docker group to grant it permissions to the Docker socket
  usermod -aG docker buildkite-agent
}

## Add our minimum uptime enforcer.
{
  cat > /etc/systemd/system/minimum-uptime.service <<'EOF'
[Unit]
Description=Ensures that the VM is running for at least one minute.

[Service]
Type=simple
ExecStart=/usr/bin/nohup sleep 60
TimeoutSec=60
KillSignal=SIGHUP

[Install]
WantedBy=multi-user.target
EOF
  systemctl enable minimum-uptime.service
}

### Get rid of Ubuntu's snapd stuff and install the Google Cloud SDK the traditional way.
{
  apt-get -y remove --purge snapd
  echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" | \
      tee -a /etc/apt/sources.list.d/google-cloud-sdk.list
  apt-get -y install apt-transport-https ca-certificates
  curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg | \
      apt-key --keyring /usr/share/keyrings/cloud.google.gpg add -
  apt-get -y update
  apt-get -y install google-cloud-cli
}

### Preseed our Git mirrors.
{
  mkdir -p /var/lib/gitmirrors
  curl -fsSL https://storage.googleapis.com/bazel-git-mirror/bazelbuild-mirror.tar | \
      tar x -C /var/lib/gitmirrors --strip=1
  sanitize_git_mirrors
  chown -R buildkite-agent:buildkite-agent /var/lib/gitmirrors
  chmod -R 0755 /var/lib/gitmirrors
}

### Install Android NDK.
{
  cd /opt
  curl -fsSL -o android-ndk-r15c.zip https://dl.google.com/android/repository/android-ndk-r15c-linux-x86_64.zip
  unzip android-ndk-r15c.zip > /dev/null
  rm android-ndk-r15c.zip
  curl -fsSL -o android-ndk-r25b.zip https://dl.google.com/android/repository/android-ndk-r25b-linux.zip
  unzip android-ndk-r25b.zip > /dev/null
  rm android-ndk-r25b.zip
}

### Install Android SDK.
{
  mkdir -p /opt/android-sdk-linux/cmdline-tools
  cd /opt/android-sdk-linux/cmdline-tools
  curl -fsSL -o android-sdk.zip https://dl.google.com/android/repository/commandlinetools-linux-7302050_latest.zip
  unzip android-sdk.zip > /dev/null
  rm android-sdk.zip
  mv cmdline-tools latest
  yes | latest/bin/sdkmanager --licenses > /dev/null || true
  latest/bin/sdkmanager --update
  latest/bin/sdkmanager \
      "build-tools;36.1.0" \
      "extras;android;m2repository" \
      "platform-tools" \
      "platforms;android-24" \
      "platforms;android-28" \
      "platforms;android-29" \
      "platforms;android-30" \
      "platforms;android-31" \
      "platforms;android-32" > /dev/null
}

### Fix permissions in /opt.
{
  chown -R root:root /opt
}

### Clean up apt lists.
{
  rm -rf /var/lib/apt/lists/*
}

### Enable containerd image store.
{
  cat > /etc/docker/daemon.json <<'EOF'
{
  "features": {
    "containerd-snapshotter": true
  }
}
EOF
}

else

### Refresh our Git mirrors when starting from an existing image.
{
  sanitize_git_mirrors

  update_mirror() {
    local repo_dir="$1"
    git -c safe.bareRepository=all -c safe.directory='*' -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.sshCommand=false -C "${repo_dir}" config -- remote.origin.fetch "+refs/heads/*:refs/heads/*"
    git -c safe.bareRepository=all -c safe.directory='*' -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.sshCommand=false -C "${repo_dir}" fetch --prune --tags origin || echo "Warning: failed to fetch ${repo_dir}"
  }
  export -f update_mirror

  find /var/lib/gitmirrors -mindepth 1 -maxdepth 1 -type d -print0 \
      | xargs -0 -n 1 -P 16 bash -c 'update_mirror "$@"' _

  chown -R buildkite-agent:buildkite-agent /var/lib/gitmirrors
  chmod -R 0755 /var/lib/gitmirrors
}

fi

### Configure and start Docker.
systemctl start docker
docker info -f '{{ .DriverStatus }}'

### Ensure that Docker images can be downloaded from GCR.
gcloud auth configure-docker --quiet

### Pull the Docker images that we need in production.

if [[ "$(uname -m)" == "aarch64" ]]; then
  DOCKER_IMAGES=(
    "gcr.io/bazel-public/rockylinux8@sha256:1da18b8ffdbc94ca2aa4ac9c6cc7679438846fd68ed6aacfe9e6ea60804d65b0"
    "gcr.io/bazel-public/rockylinux8-java11@sha256:ad3ebceb04698dce23bdb705ebd08026dd03bc5a315bcd3e4fe779426df71791"
    "gcr.io/bazel-public/rockylinux8-java11-devtoolset10@sha256:45967dd2331a043cd7b1a813a69b88c80b2c17768bc98dc81b841be6305191ba"
    "gcr.io/bazel-public/rockylinux8-releaser@sha256:56043ad5b6f14f064a8592f06ea0b4421166e3a97d62e91514c85cff2b27af8a"
    "gcr.io/bazel-public/debian12@sha256:0d67f3e55aa67a2f3ef4f46bf41aab69b539f83a1277f5053884c5e9f7176797"
    "gcr.io/bazel-public/debian13@sha256:31bb129e9efd9f0891f0a34607f348b3f1095099b1c0c59c9572b1340f7fe405"
    "gcr.io/bazel-public/ubuntu2004-java11@sha256:51962774622467357982690143105843a387e6c99d465778c212eecdd047f039"
    "gcr.io/bazel-public/ubuntu2004@sha256:91b7cac1ac7ccc22a7c814a37bb7e6c4c1cb8ccf6080d6a9136afd19f31d9a85"
    "gcr.io/bazel-public/ubuntu2204-kythe@sha256:5d2fcf3d384d712880c5ba016d1e171bcc149ffa784745ac826aa87111b08da8"
    "gcr.io/bazel-public/ubuntu2404-kythe@sha256:564784263673c239d0e98d6bf8c31a0cb9fa604d6e0273ddfe807bddad7de42e"
    "gcr.io/bazel-public/ubuntu2204-java17@sha256:5d2af24b9959afe7d97d2f057cc2f03352fe078fe5415d32f017e47881eab4fe"
    "gcr.io/bazel-public/ubuntu2204@sha256:9c5aef5d5e121d69de41150bc8bc2ab9c8e7e8518d4ffbdce9eb8389f72e33a3"
    "gcr.io/bazel-public/ubuntu2404@sha256:7dbceaecf8328036e544d327aa525e6f32963e6b2355c7d7a969ab871f86fda4"
    "gcr.io/bazel-public/ubuntu2604@sha256:c867466560199e69ee6933c809a1e774bd7523af04fd7b3f9c1ca401c5e51f15"
  )
else
  DOCKER_IMAGES=(
    "gcr.io/bazel-public/rockylinux8@sha256:2432a0fa4871e7996d00473e5d2ae58edaf3ed06b6427e633b3fb248515a3ece"
    "gcr.io/bazel-public/rockylinux8-java11@sha256:6bef0e6b34f3b74727dc8eb1d86203e00cf325436fd84a86100dbf29d819e713"
    "gcr.io/bazel-public/rockylinux8-java11-devtoolset10@sha256:ff0cc07b05576663700b6cc3f81bfdbfbb966a95973d74458bc84e4dcd36a05e"
    "gcr.io/bazel-public/rockylinux8-releaser@sha256:e772bfbe50a74d02a44d0299d50b336dec92db7ee81976482476af900c1aa8f1"
    "gcr.io/bazel-public/debian10-java11@sha256:0dc39ba765974299b4aa27ee1fbc1adea110d39814ba071f144a1e9134201e78"
    "gcr.io/bazel-public/debian11-java17@sha256:42da27bb2aa6101b3e03728c0f18e20772e70f708e84d708e4f3a28ea40560d8"
    "gcr.io/bazel-public/debian12@sha256:6ebf38b8cf3bb6d46b6eb776b6178e0f1144339df76db4fe114b54449b220c5b"
    "gcr.io/bazel-public/debian13@sha256:16ba3ed7ab9788d2afe4fdc090029de3e73da0a41ebd4e2c0877f05866cd7597"
    "gcr.io/bazel-public/ubuntu1804-java11@sha256:25cbb00de12a00485b215440d4ef58469ba305afa54283e40f5b7a8b8ca13c0f"
    "gcr.io/bazel-public/ubuntu2004-java11@sha256:da0038022a8173e05549fcd003d0af97f7e89a1ee29c6f2e19db10ae7d8dc328"
    "gcr.io/bazel-public/ubuntu2004@sha256:ffa90e8bad9b3952a40a0f0a9a42e3438faf0002aaa3f20cba6dd2a258ec1a56"
    "gcr.io/bazel-public/ubuntu2004-kythe@sha256:3862183a7674064e7e36ab851166e5a20eaccb47c8dd7205354fc8de6a6be0e9"
    "gcr.io/bazel-public/ubuntu2204-kythe@sha256:7c79eac6dad941076db5e2ecd5c6d9b4cc908c5cb1f1ae969c72ba6129ab07a1"
    "gcr.io/bazel-public/ubuntu2404-kythe@sha256:e0319bb50f04c917af70f78c06999f43813262a28ca0f8362ca97ae87f66b2c6"
    "gcr.io/bazel-public/ubuntu2604-kythe@sha256:bb2d4502571ef02f0a4e3ac4c9eed851201fed48be925c1a2573dc76070fcf94"
    "gcr.io/bazel-public/ubuntu2204-java17@sha256:7740dbe6b5857c7793918bafb2a0d678cef60314b99f21581994396e215bfc9b"
    "gcr.io/bazel-public/ubuntu2204@sha256:fb2ce7e6b5f2f91189ba0a8ad4ab6ef0dae06fdbfb5c68c12a1f9158b52990d9"
    "gcr.io/bazel-public/ubuntu2404@sha256:6f583984bc775015a0a5ec00e62f83d69a8cce5914003e3e23d7441b1db7fe3a"
    "gcr.io/bazel-public/ubuntu2604@sha256:bb8130d4ce985cec3867ce1d920ad6acb8725006475d4484bf735e55f5aa8a87"
    "gcr.io/bazel-public/fedora43-java25@sha256:cedbeabe1d973d435d8e7778a03ac449eda55306639967bfa1ca0bf0d67d7946"
    "gcr.io/bazel-public/fedora45-java25@sha256:cba953ab5ff16ca639566d620a0c1886317e8353f19d6dab85e7496c108818cb"
  )
fi
for img in "${DOCKER_IMAGES[@]}"; do
  docker pull "${img}" &
done
wait

### Remove stale Docker images not in the current pull list.
{
  while read -r existing; do
    if [[ -z "${existing}" || "${existing}" == *"<none>"* ]]; then
      continue
    fi
    keep=0
    for img in "${DOCKER_IMAGES[@]}"; do
      if [[ "${existing}" == "${img}" ]]; then
        keep=1
        break
      fi
    done
    if [[ "${keep}" -eq 0 ]]; then
      docker rmi "${existing}" || echo "Warning: failed to remove ${existing}"
    fi
  done < <(docker images --digests --format '{{.Repository}}@{{.Digest}}' | sort -u)
}

### Pre-warm / refresh the Bazel repository cache.
{
  REPO_CACHE_DIR="/var/lib/buildkite-agent/bazeltest/repo_cache"
  mkdir -p "${REPO_CACHE_DIR}"
  UBUNTU_IMAGE=$(docker images --digests --format '{{.Repository}}@{{.Digest}}' gcr.io/bazel-public/ubuntu2404 | head -n 1)
  docker run --rm \
      -v /var/lib/gitmirrors:/var/lib/gitmirrors:ro \
      -v "${REPO_CACHE_DIR}:${REPO_CACHE_DIR}" \
      "${UBUNTU_IMAGE}" \
      bash -c "git config --global --add safe.directory '*' && git clone /var/lib/gitmirrors/https---github-com-bazelbuild-bazel-git /tmp/bazel && cd /tmp/bazel && bazel --batch fetch --config=ci-linux --repo_contents_cache= //src:bazel //src:test_repos" \
      || { echo "FATAL: Bazel repository cache warm-up failed (exit $?)"; exit 1; }
  echo "Pre-warmed repository cache: $(du -sh "${REPO_CACHE_DIR}")"
  chown -R buildkite-agent:buildkite-agent /var/lib/buildkite-agent/bazeltest
}

### Trim the filesystem to reduce the final image size.
{
  fstrim -v /
  sleep 3
}

poweroff
