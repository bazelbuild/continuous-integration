
# TODO(https://github.com/bazelbuild/continuous-integration/issues/3129):
# Confirm with @hvadehra whether this archived pipeline can be deleted.
removed {
  from = buildkite_pipeline.rules-java-release

  lifecycle {
    destroy = false
  }
}

resource "buildkite_pipeline" "rules-platform-release" {
  name           = "rules_platform release"
  repository     = "https://github.com/bazelbuild/rules_platform.git"
  description    = "Build and release rules_platform"
  default_branch = "main"
  steps = templatefile("pipeline.yml.tpl", {
    envs = {},
    priority = 0,
    steps = {
      commands = [
        "bash -c 'set -euo pipefail; curl -s \"https://raw.githubusercontent.com/bazelbuild/continuous-integration/master/pipelines/rules_platform-release.yml?$(date +%s)\" | tee /dev/tty | buildkite-agent pipeline upload --replace'"
      ],
      label = ":pipeline:"
    }
  })
  allow_rebuilds             = true
  cancel_intermediate_builds = false
  skip_intermediate_builds   = false
  tags                       = []
  branch_configuration       = null
  cluster_id                 = null
  color                      = null
  default_team_id            = null
  emoji                      = null
  pipeline_template_id       = null
  provider_settings = {
    # GitHub activities are disabled for this pipeline
    trigger_mode = "none"
  }
}

