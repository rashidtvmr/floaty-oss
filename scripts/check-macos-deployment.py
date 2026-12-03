#!/usr/bin/env python3
"""Reject app bundles with arm64 code incompatible with their stated minimum OS."""
import plistlib
import re
import subprocess
import sys
from pathlib import Path


def version(value):
    parts = tuple(map(int, value.split(".")))
    return parts + (0,) * (3 - len(parts))


def minimums(output):
    for command in re.split(r"^Load command \d+\s*$", output, flags=re.M):
        if re.search(r"^\s*cmd LC_BUILD_VERSION\s*$", command, re.M):
            if re.search(r"^\s*platform (?:MACOS|1)\s*$", command, re.M):
                yield re.search(r"^\s*minos ([\d.]+)\s*$", command, re.M)[1]
        elif re.search(r"^\s*cmd LC_VERSION_MIN_MACOSX\s*$", command, re.M):
            yield re.search(r"^\s*version ([\d.]+)\s*$", command, re.M)[1]


def main(bundle):
    with (bundle / "Contents/Info.plist").open("rb") as plist:
        floor = plistlib.load(plist)["LSMinimumSystemVersion"]
    failures = []
    checked = 0
    for binary in sorted(bundle.rglob("*")):
        if binary.is_symlink() or not binary.is_file():
            continue
        # `file` distinguishes Mach-O fat files from other formats sharing
        # their magic number (e.g. Java class files).
        description = subprocess.check_output(["/usr/bin/file", "-b", str(binary)], text=True)
        if not description.startswith("Mach-O"):
            continue
        result = subprocess.run(
            ["/usr/bin/otool", "-arch", "arm64", "-l", str(binary)], capture_output=True, text=True
        )
        targets = list(minimums(result.stdout)) if not result.returncode else []
        if not targets:
            failures.append(f"{binary.relative_to(bundle)}: no arm64 macOS deployment target")
        elif any(version(target) > version(floor) for target in targets):
            failures.append(f"{binary.relative_to(bundle)}: requires macOS {max(targets, key=version)}")
        checked += 1
    if not checked:
        failures.append("No Mach-O code found in bundle")
    if failures:
        sys.exit(f"Bundle declares macOS {floor}, but failed compatibility checks:\n" + "\n".join(failures))
    print(f"Checked {checked} arm64 Mach-O files against macOS {floor}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
