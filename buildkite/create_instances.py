#!/usr/bin/env python3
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

import argparse
from concurrent import futures
from datetime import datetime
import multiprocessing
import os
import sys
import yaml

import gcloud


def create_instance_group(config):
    try:
        # We take a few keys out of the config. The rest is passed
        # as-is to create_instance_template() and thus to the gcloud
        # command line tool.
        count = config.pop("count")
        instance_group_name = config.pop("name")
        project = config.pop("project")
        zone = config.pop("zone", None)
        region = config.pop("region", None)
        zones = config.pop("zones", None)
        target_distribution_shape = config.pop("target_distribution_shape", None)
        health_check = config.pop("health_check", None)
        initial_delay = config.pop("initial_delay", None)
        on_repair_allow_changing_zone = config.pop("on_repair_allow_changing_zone", False)
        update_mode = config.pop("update_mode", None)

        if not project:
            raise Exception("Invalid instance config, no project name set")

        if not zone and not region:
            raise Exception("Invalid instance config, either zone or region must be specified")

        timestamp = datetime.now().strftime("%Y%m%dt%H%M%S")
        template_name = "{}-{}".format(instance_group_name, timestamp)

        # Pass region when subnet is configured so gcloud attaches the right
        # regional subnetwork without prompting.
        template_kwargs = dict(config)
        if "subnet" in template_kwargs:
            template_region = region or (zone.rsplit("-", 1)[0] if zone else None)
            if template_region:
                template_kwargs["region"] = template_region

        # Create the new instance template before deleting the existing MIG so a
        # template creation failure never leaves the MIG missing.
        gcloud.create_instance_template(template_name, project=project, **template_kwargs)
        print(f"Created instance template {template_name}")

        if update_mode != "in_place" and zone is not None:
            if (
                gcloud.delete_instance_group(
                    instance_group_name, project=project, zone=zone
                ).returncode
                == 0
            ):
                print(f"Deleted existing instance group: {instance_group_name}")
        elif update_mode != "in_place" and region is not None:
            if (
                gcloud.delete_instance_group(
                    instance_group_name, project=project, region=region
                ).returncode
                == 0
            ):
                print(f"Deleted existing instance group: {instance_group_name}")

        # in_place only swaps the template; VMs pick it up per job; other changes need recreating.
        if update_mode == "in_place":
            loc = {"zone": zone} if zone is not None else {"region": region}
            res = gcloud.set_instance_template(
                instance_group_name, project=project, template=template_name, **loc
            )
            if res.returncode == 0:
                gcloud.resize_instance_group(
                    instance_group_name, project=project, size=count, **loc
                )
                print(f"Updated instance group {instance_group_name} to {template_name}")
                return 0

        # Create instance groups with the new template.
        kwargs = {
            "project": project,
            "base_instance_name": instance_group_name,
            "size": count,
            "template": template_name,
        }
        if zone:
            kwargs["zone"] = zone
        elif region:
            kwargs["region"] = region
            if zones:
                kwargs["zones"] = zones
            if target_distribution_shape:
                kwargs["target_distribution_shape"] = target_distribution_shape
            if on_repair_allow_changing_zone:
                # VMs power off after each job and the MIG repairs them by recreating them.
                # Let the MIG recreate them in another zone if their zone ran out of capacity.
                # GCE requires force_update_on_repair for this.
                kwargs["force_update_on_repair"] = True
                kwargs["on_repair_allow_changing_zone"] = "yes"
        if health_check:
            kwargs["health_check"] = health_check
        if initial_delay:
            kwargs["initial_delay"] = initial_delay
        gcloud.create_instance_group(instance_group_name, **kwargs)
        print(f"Created instance group {instance_group_name}")
        return 0
    except Exception as ex:
        print(f"Failed to create {instance_group_name}: {ex}", file=sys.stderr)
        return 1


def read_config_file():
    path = os.path.join(os.getcwd(), "instances.yml")
    with open(path, "rb") as fd:
        content = fd.read().decode("utf-8")
    return yaml.safe_load(content)


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(description="Bazel CI Instance Creation")
    parser.add_argument(
        "names",
        type=str,
        nargs="*",
        help="List of instance (group) names that should be created. "
        'These values must correspond to "name" entries in the '
        'Yaml configuration, e.g. "bk-docker".',
    )

    args = parser.parse_args(argv)

    config = read_config_file()
    valid_names = [item["name"] for item in config["instance_groups"]]

    if not args.names:
        parser.print_help()
        print("\nValid instance names are: {}".format(" ".join(valid_names)))
        return 1

    # Handle multiple args as well as a single-arg comma-delimited list.
    names = args.names if len(args.names) > 1 else args.names[0].split(",")

    # Verify names passed on the command-line.
    for name in names:
        if name not in valid_names:
            print("Unknown instance name: {}!".format(name))
            print("\nValid instance names are: {}".format(" ".join(valid_names)))
            return 1

    selected_instances = [i for i in config["instance_groups"] if i["name"] in names]

    # Mimic v3.5 default of
    # https://docs.python.org/3/library/concurrent.futures.html#threadpoolexecutor
    max_workers = multiprocessing.cpu_count() * 5
    with futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        tasks = [
            pool.submit(create_instance_group, config={**config["default_vm"], **i})
            for i in selected_instances
        ]
        return max(list(t.result() for t in futures.as_completed(tasks)))


if __name__ == "__main__":
    sys.exit(main())
