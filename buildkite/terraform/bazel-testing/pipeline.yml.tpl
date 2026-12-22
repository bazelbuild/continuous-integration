env:
  GIT_HTTP_LOW_SPEED_LIMIT: "102400"
  GIT_HTTP_LOW_SPEED_TIME: "180"
%{ for key, value in envs ~}
  ${key}: ${key == "LC_ALL" ? value : jsonencode(value)}
%{ endfor ~}

steps:
  - command: |-
%{ for command in steps.commands ~}
      ${command}
%{ endfor ~}
    label: "${try(steps.label, ":pipeline:")}"
    agents:
      - "queue=${try(steps.queue, "default")}"%{ if try(length(steps.artifact_paths), 0) > 0 }
    artifact_paths:%{ for artifact_path in steps.artifact_paths }
      - "${artifact_path}"%{ endfor }%{ endif }
    plugins:
      - docker#v3.8.0:
          always-pull: true
          environment: ${jsonencode(sort(distinct(concat(jsondecode(file("../docker_env_allowlist.json")), [
            "BAZELCI_AGENT_REPO",
            "BAZELCI_AGENT_VERSION",
            "BAZELCI_GITHUB_REF",
          ]))))}
          image: "gcr.io/bazel-public/ubuntu2404@sha256:03d719907b8464043884cfcc483c37c4eb0458a06e02b486b1e5f614c9aa6a5c"
          network: "host"
          privileged: true
          propagate-environment: false
          propagate-uid-gid: true
          volumes:
            - "/etc/group:/etc/group:ro"
            - "/etc/passwd:/etc/passwd:ro"
            - "/etc/shadow:/etc/shadow:ro"
            - "/opt/android-ndk-r15c:/opt/android-ndk-r15c:ro"
            - "/opt/android-ndk-r25b:/opt/android-ndk-r25b:ro"
            - "/opt/android-sdk-linux:/opt/android-sdk-linux:ro"
            - "/var/lib/buildkite-agent:/var/lib/buildkite-agent"
            - "/var/lib/gitmirrors:/var/lib/gitmirrors:ro"
