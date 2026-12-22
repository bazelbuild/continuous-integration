---
env:
  GIT_HTTP_LOW_SPEED_LIMIT: "102400"
  GIT_HTTP_LOW_SPEED_TIME: "180"
%{ for key, value in envs ~}
  ${key}: "${value}"
%{ endfor ~}

priority: ${try(priority, 0)}
steps:
  - command: |-%{ for command in steps.commands }
      ${command}%{ endfor }%{ if try(steps.retry, false) }
    retry:
      automatic:
        - exit_status: -1  # Agent was lost
          limit: 2
        - exit_status: 1
          limit: 2%{ endif }
    label: "${try(steps.label, ":pipeline:")}"
    agents:
      - "queue=default"%{ if try(length(steps.artifact_paths), 0) > 0 }
    artifact_paths:%{ for artifact_path in steps.artifact_paths }
      - "${artifact_path}"%{ endfor }%{ endif }
    plugins:
      - docker#v3.8.0:
          always-pull: true
          environment: ${jsonencode(sort(distinct(concat(jsondecode(file("../docker_env_allowlist.json")), [
            "BAZEL_PROD_INSTANCE_GROUPS",
            "BAZEL_REFRESH_VM_IMAGE",
            "BAZEL_TEST_VM_NAMES",
            "BAZEL_VM_NAMES",
            "release_name",
          ]))))}
          image: "${try(steps.image, "gcr.io/bazel-public/ubuntu2404@sha256:6f583984bc775015a0a5ec00e62f83d69a8cce5914003e3e23d7441b1db7fe3a")}"
          network: "host"
          privileged: true
          propagate-environment: false
          propagate-uid-gid: true
          volumes:
            - "/etc/group:/etc/group:ro"
            - "/etc/passwd:/etc/passwd:ro"
            - "/etc/shadow:/etc/shadow:ro"
            - "/opt/android-ndk-r15c:/opt/android-ndk-r15c:ro"
            - "/opt/android-sdk-linux:/opt/android-sdk-linux:ro"
            - "/var/lib/buildkite-agent:/var/lib/buildkite-agent"
            - "/var/lib/gitmirrors:/var/lib/gitmirrors:ro"
