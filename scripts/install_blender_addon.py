"""Install or verify only the project-owned Blender add-on."""

from __future__ import annotations

import argparse
import csv
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from stability_common import (
    ADDON_SOURCE,
    addon_file_hashes,
    addon_install_path,
    addon_metadata,
    verify_addon_files,
)


def _blender_is_running() -> bool:
    if os.name != "nt":
        return False
    result = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq blender.exe", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("Could not determine whether Blender is running; add-on installation was not attempted.")
    return any(
        row and row[0].casefold() == "blender.exe"
        for row in csv.reader(result.stdout.splitlines())
    )


def _verify(blender_version: str) -> bool:
    try:
        report = verify_addon_files(blender_version)
    except (OSError, RuntimeError, SyntaxError, ValueError) as exc:
        print(f"ADDON_VERIFY=FAIL error={exc}")
        return False
    print(f"source_version={report['source']['version']} source_build={report['source']['build_id']}")
    print(f"installed_version={report['installed']['version']} installed_build={report['installed']['build_id']}")
    print(f"installed_path={report['path']}")
    for name in sorted(report["source_hashes"]):
        print(
            f"{name} source_sha256={report['source_hashes'][name]} "
            f"installed_sha256={report['installed_hashes'].get(name, 'MISSING')}"
        )
    for label in ("missing", "changed", "extra"):
        if report[label]:
            print(f"{label}_files={','.join(report[label])}")
    print(f"ADDON_VERIFY={'PASS' if report['matches'] else 'FAIL'}")
    return report["matches"]


def _install(blender_version: str) -> None:
    source_metadata = addon_metadata(ADDON_SOURCE)
    source_hashes = addon_file_hashes(ADDON_SOURCE)
    if not source_hashes or "__init__.py" not in source_hashes:
        raise RuntimeError("Project add-on source is incomplete; no files were installed.")

    destination = addon_install_path(blender_version)
    if _blender_is_running():
        raise RuntimeError("Blender is running. Close Blender before installing so no files change under a loaded add-on.")

    if destination.is_symlink():
        raise RuntimeError("The project add-on target is a symlink; installation was refused.")
    if destination.exists():
        installed_metadata = addon_metadata(destination)
        if installed_metadata["name"] != source_metadata["name"]:
            raise RuntimeError("Target directory is not the project-owned add-on; installation was refused.")
        if installed_metadata["version_tuple"] > source_metadata["version_tuple"]:
            raise RuntimeError(
                f"Installed add-on version {installed_metadata['version']} is newer than source "
                f"{source_metadata['version']}; refusing to downgrade."
            )
        unexpected_python_files = sorted(set(addon_file_hashes(destination)) - set(source_hashes))
        if unexpected_python_files:
            raise RuntimeError(
                "Unexpected Python files exist in the project add-on directory and were preserved: "
                + ", ".join(unexpected_python_files)
            )

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.mkdir(parents=True, exist_ok=True)
    print(
        f"Installing {source_metadata['name']} {source_metadata['version']} "
        f"(build {source_metadata['build_id']}) to {destination}"
    )

    with tempfile.TemporaryDirectory(prefix="modelgen-addon-update-", dir=destination.parent) as temp_name:
        staging = Path(temp_name)
        staged = staging / "staged"
        staged.mkdir()
        previous: dict[str, bytes | None] = {}
        for name in sorted(source_hashes):
            source_file = ADDON_SOURCE / name
            staged_file = staged / name
            shutil.copyfile(source_file, staged_file)
            installed_file = destination / name
            previous[name] = installed_file.read_bytes() if installed_file.is_file() else None

        written: list[str] = []
        temporary_targets: list[Path] = []
        try:
            for name in sorted(source_hashes):
                temporary_target = destination / f".{name}.{uuid.uuid4().hex}.tmp"
                temporary_targets.append(temporary_target)
                shutil.copyfile(staged / name, temporary_target)
                previous_file = destination / name
                updated_time_ns = time.time_ns()
                if previous_file.exists():
                    updated_time_ns = max(updated_time_ns, previous_file.stat().st_mtime_ns + 2_000_000_000)
                os.utime(temporary_target, ns=(updated_time_ns, updated_time_ns))
                os.replace(temporary_target, destination / name)
                written.append(name)
        except OSError as exc:
            rollback_failures: list[str] = []
            for temporary_target in temporary_targets:
                try:
                    temporary_target.unlink(missing_ok=True)
                except OSError:
                    rollback_failures.append(temporary_target.name)
            for name in reversed(written):
                installed_file = destination / name
                old_content = previous[name]
                try:
                    if old_content is None:
                        installed_file.unlink(missing_ok=True)
                    else:
                        restore = destination / f".{name}.{uuid.uuid4().hex}.restore"
                        restore.write_bytes(old_content)
                        os.replace(restore, installed_file)
                except OSError:
                    rollback_failures.append(name)
            if rollback_failures:
                raise RuntimeError(
                    "Add-on update failed and rollback was incomplete for: "
                    + ", ".join(rollback_failures)
                ) from exc
            raise RuntimeError("Add-on update failed; the prior installed files were restored.") from exc

    if not _verify(blender_version):
        raise RuntimeError("Installed add-on verification failed; inspect the reported file differences.")
    print("Restart Blender before testing; Python modules already loaded in Blender do not update on disk changes.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "verify"))
    parser.add_argument("--blender-version", default="5.2", help="Blender user configuration version folder (default: 5.2)")
    args = parser.parse_args()
    if not args.blender_version or any(character not in "0123456789." for character in args.blender_version):
        parser.error("--blender-version must contain only digits and periods.")

    try:
        if args.action == "verify":
            return 0 if _verify(args.blender_version) else 1
        _install(args.blender_version)
        return 0
    except (OSError, RuntimeError, SyntaxError, ValueError) as exc:
        print(f"ADDON_INSTALL=FAIL component=Blender add-on error={exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
