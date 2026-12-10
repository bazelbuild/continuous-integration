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

from concurrent import futures
from datetime import datetime
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

import gcloud
import gcloud_utils
import bazelci

DEBUG = False
DEFAULT_MACHINE_TYPE = "c3d-standard-8"
DEFAULT_BOOT_DISK_TYPE = "pd-ssd"
SETUP_TIMEOUT_SECONDS = 2 * 60 * 60

IMAGE_CREATION_VMS = {
    "bk-testing-docker": {
        "project": "bazel-public",
        "region": "us-central1",
        "address": False,
        "source_image_project": "ubuntu-os-cloud",
        "source_image_family": "ubuntu-2204-lts",
        "setup_script": "setup-docker.sh",
        "guest_os_features": ["VIRTIO_SCSI_MULTIQUEUE", "GVNIC"],
        "licenses": [
            "https://www.googleapis.com/compute/v1/projects/vm-options/global/licenses/enable-vmx"
        ],
    },
    "bk-testing-docker-arm64": {
        "project": "bazel-public",
        "region": "us-central1",
        "address": False,
        "source_image_project": "ubuntu-os-cloud",
        "source_image_family": "ubuntu-2204-lts-arm64",
        "setup_script": "setup-docker.sh",
        "guest_os_features": ["VIRTIO_SCSI_MULTIQUEUE", "GVNIC"],
        "licenses": [
            "https://www.googleapis.com/compute/v1/projects/vm-options/global/licenses/enable-vmx"
        ],
        "machine_type": "c4a-standard-8",
        "boot_disk_type": "hyperdisk-balanced",
    },
    "bk-testing-windows": {
        "project": "bazel-public",
        "region": "us-central1",
        "address": False,
        "source_image_project": "windows-cloud",
        "source_image_family": "windows-2025", # vs build tools failed to install on windows-2022-core
        "setup_script": "setup-windows.ps1",
        "guest_os_features": ["VIRTIO_SCSI_MULTIQUEUE", "GVNIC"],
    },
    "windows-playground": {
        "project": "di-cloud-exp",
        "region": "us-central1",
        "network": "default",
        "source_image_project": "windows-cloud",
        "source_image_family": "windows-2025",
        "setup_script": "setup-windows.ps1",
        "guest_os_features": ["VIRTIO_SCSI_MULTIQUEUE", "GVNIC"],
    },
}


def preprocess_setup_script(setup_script, is_windows):
    output_file = tempfile.mkstemp()[1]
    newline = "\r\n" if is_windows else "\n"
    with open(output_file, "w", newline=newline) as f:
        with open(setup_script, "r") as setup_script_file:
            if is_windows:
                f.write("$setup_script = @'\n")
            f.write(setup_script_file.read() + "\n")
            if is_windows:
                f.write("'@\n")
                f.write('[System.IO.File]::WriteAllLines("c:\\setup.ps1", $setup_script)\n')
                f.write("$ts = Get-Date -Format 'yyyyMMdd-HHmmss'\n")
                f.write('Start-Process -FilePath "powershell.exe" -ArgumentList "-File c:\\setup.ps1" -RedirectStandardOutput "c:\\setup-stdout-$ts.log" -RedirectStandardError "c:\\setup-stderr-$ts.log" -NoNewWindow\n')
    return output_file


def create_instance(instance_name, params, refresh=False):
    is_windows = "windows" in instance_name
    setup_script = preprocess_setup_script(params["setup_script"], is_windows)
    try:
        if is_windows:
            startup_script = "windows-startup-script-ps1=" + setup_script
        else:
            startup_script = "startup-script=" + setup_script

        if refresh:
            image = {
                "image-project": params["project"],
                "image-family": instance_name.split("-image-")[0].replace("-testing", ""),
            }
        elif "source_image" in params:
            image = {"image": params["source_image"]}
        else:
            image = {
                "image-project": params["source_image_project"],
                "image-family": params["source_image_family"],
            }

        extra_kwargs = {}
        if "address" in params:
            extra_kwargs["address"] = params["address"]

        return gcloud.bulk_create_instances(
            project=params["project"],
            region=params["region"],
            target_distribution_shape="ANY",
            predefined_names=instance_name,
            machine_type=params.get("machine_type", DEFAULT_MACHINE_TYPE),
            network=params.get("network", "default"),
            subnet=params.get("subnet", "default"),
            metadata_from_file=startup_script,
            boot_disk_type=params.get("boot_disk_type", DEFAULT_BOOT_DISK_TYPE),
            boot_disk_size=params.get("boot_disk_size", "500GB"),
            format="value(instances[0].zone.basename())",
            **extra_kwargs,
            **image,
        ).stdout.strip()
    finally:
        os.remove(setup_script)


def workflow(name, params, refresh=False):
    instance_name = "%s-image-%s" % (name, int(datetime.now().timestamp()))
    project = params["project"]

    leftover_vms = gcloud.gcloud(
        "compute",
        "instances",
        "list",
        project=project,
        filter=f"name ~ ^{name}-image-",
        format="value(name,zone.basename())",
    ).stdout.splitlines()
    for line in leftover_vms:
        vm, vm_zone = line.split()
        with gcloud.PRINT_LOCK:
            print(f"Deleting leftover image VM {vm} from a previous run")
        gcloud.delete_instance(vm, project=project, zone=vm_zone)

    # Create the VM and record the zone GCE placed it in.
    zone = create_instance(instance_name, params, refresh=refresh)
    if not zone:
        raise Exception(f"Could not determine zone for created image VM {instance_name}")
    with gcloud.PRINT_LOCK:
        print(f"Created image VM {instance_name} in zone {zone}")

    try:
        # Wait for the VM to become ready.
        gcloud_utils.wait_for_instance(instance_name, project=project, zone=zone, status="RUNNING")

        deadline = time.monotonic() + SETUP_TIMEOUT_SECONDS
        try:
            # Continuously print the serial console (blocks until the VM shuts down or errors).
            fail_on = (
                "[setup-windows.ps1]: FATAL:"
                if "windows" in instance_name
                else "startup-script: FATAL:"
            )
            gcloud_utils.tail_serial_console(
                instance_name, project=project, zone=zone, deadline=deadline, fail_on=fail_on
            )

            # Wait for the VM to completely shutdown.
            gcloud_utils.wait_for_instance(
                instance_name, project=project, zone=zone, status="TERMINATED", deadline=deadline
            )
        except TimeoutError as e:
            raise TimeoutError(
                "Setup did not finish within 2h (last progress line is in the log above); "
                "the VM was deleted."
            ) from e

        # Create a new image from our VM.
        gcloud.create_image(
            instance_name,
            project=project,
            family=name,
            source_disk=instance_name,
            source_disk_zone=zone,
            licenses=params.get("licenses", []),
            guest_os_features=params.get("guest_os_features", []),
        )
        if os.environ.get("BUILDKITE") and shutil.which("buildkite-agent"):
            subprocess.run(
                ["buildkite-agent", "meta-data", "set", f"vm-image-{name}", instance_name],
                check=True,
            )
    finally:
        gcloud.delete_instance(instance_name, project=project, zone=zone)


def annotate_error(message):
    if os.environ.get("BUILDKITE") and shutil.which("buildkite-agent"):
        subprocess.run(
            [
                "buildkite-agent",
                "annotate",
                "--style=error",
                "--context=image-creation-failed",
                message,
            ],
            check=False,
        )


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        print("Usage: create_images.py {}".format(" ".join(IMAGE_CREATION_VMS.keys())))
        return 1

    # Handle multiple args as well as a single-arg comma-delimited list.
    names = argv if len(argv) > 1 else argv[0].split(",")

    unknown_args = set(names).difference(IMAGE_CREATION_VMS.keys())
    if unknown_args:
        print(
            "Unknown platforms: {}\nAvailable platforms: {}".format(
                ", ".join(unknown_args), ", ".join(IMAGE_CREATION_VMS.keys())
            )
        )
        return 1

    names = list(dict.fromkeys(names))
    refresh = bazelci.is_trueish(os.environ.get("BAZEL_REFRESH_VM_IMAGE"))
    failed = []
    with futures.ThreadPoolExecutor(max_workers=len(names)) as pool:
        tasks = {
            n: pool.submit(workflow, n, IMAGE_CREATION_VMS[n], refresh=refresh)
            for n in names
        }
        for n, task in tasks.items():
            try:
                task.result()
            except Exception as e:
                failed.append((n, e))

    if failed:
        for n, e in failed:
            print(f"Failed to create image {n}:", file=sys.stderr)
            traceback.print_exception(type(e), e, e.__traceback__, file=sys.stderr)
        print(
            "Image creation failed for: {}".format(", ".join(n for n, _ in failed)),
            file=sys.stderr,
        )
        summary = [
            f"- `{n}`: {next((line for line in str(e).splitlines() if line.strip()), type(e).__name__)}"
            for n, e in failed
        ]
        annotate_error("Image creation failed:\n" + "\n".join(summary))
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
