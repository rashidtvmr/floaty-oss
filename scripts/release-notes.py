#!/usr/bin/env python3
"""Generate release notes for a SocketStream version tag.

Combines curated release metadata (source commit, artifacts and checksums,
signing status, platform support) with the change list. The change list prefers
GitHub's own generated notes (the same API behind `gh release create
--generate-notes`); when that is unavailable it falls back to the local git log.

Curated feature notes are included when present: a `RELEASE-HIGHLIGHTS.md`
`## <version>` section becomes a "Highlights" section, and a `CHANGELOG.md`
`## <version>` section becomes a "Changelog" section. Both are auto-detected.

The script is deterministic and offline-safe: with no network or no `gh` it
still produces complete notes from the manifests and the local git history.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

PLATFORM_ORDER = {"macOS": 0, "Linux": 1}


def run(args: list[str]) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            args, capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return completed.returncode, completed.stdout.strip()


def load_manifests(paths: list[str]) -> list[dict]:
    manifests: list[dict] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            candidates = sorted(path.glob("release-manifest-*.json"))
        else:
            candidates = [path]
        for candidate in candidates:
            if not candidate.is_file():
                continue
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if "platforms" in data:
                manifests.extend(data["platforms"])
            else:
                manifests.append(data)
    return manifests


def github_generated_notes(repo: str | None, tag: str, previous: str | None) -> str:
    if not repo:
        return ""
    args = [
        "gh", "api", "--method", "POST",
        f"repos/{repo}/releases/generate-notes",
        "-f", f"tag_name={tag}",
        "--jq", ".body",
    ]
    if previous:
        args += ["-f", f"previous_tag_name={previous}"]
    code, out = run(args)
    if code != 0 or not out:
        return ""
    return out


def git_log_fallback(previous: str | None) -> str:
    if previous:
        code, out = run(["git", "log", "--no-merges", "--pretty=- %s (%h)", f"{previous}..HEAD"])
        if code == 0 and out:
            return out
    code, out = run(["git", "log", "--no-merges", "--pretty=- %s (%h)", "-20"])
    return out if code == 0 else ""


def version_section(path: str | None, version: str) -> str:
    """Return the markdown body of the `## <version>` section, if present."""
    if not path:
        return ""
    file = Path(path)
    if not file.is_file():
        return ""
    text = file.read_text(encoding="utf-8")
    lines = text.splitlines()
    collected: list[str] = []
    capturing = False
    for line in lines:
        if line.startswith("## "):
            if capturing:
                break
            heading = line[3:].strip()
            if version in heading:
                capturing = True
                continue
        if capturing:
            collected.append(line)
    return "\n".join(collected).strip()


def render(args: argparse.Namespace) -> str:
    manifests = load_manifests(args.manifest)
    manifests.sort(key=lambda m: PLATFORM_ORDER.get(m.get("os", ""), 99))

    commit = args.commit
    if not commit:
        code, out = run(["git", "rev-parse", "HEAD"])
        commit = out if code == 0 else "unknown"

    lines: list[str] = []
    lines.append(f"# SocketStream {args.tag}")
    lines.append("")
    lines.append(
        f"SocketStream {args.version} — a permission-based screen-text and audio "
        "assistant for authorized practice and development workflows."
    )
    lines.append("")

    lines.append("## Release artifacts")
    lines.append("")
    lines.append("| Platform | Architecture | Artifact | SHA-256 | Signing |")
    lines.append("| --- | --- | --- | --- | --- |")
    for manifest in manifests:
        for artifact in manifest.get("artifacts", []):
            lines.append(
                "| {os} | {arch} | `{name}` | `{sha}` | {signing} |".format(
                    os=manifest.get("os", "?"),
                    arch=manifest.get("arch", "?"),
                    name=artifact.get("name", "?"),
                    sha=artifact.get("sha256", "?"),
                    signing=manifest.get("signing", "unspecified"),
                )
            )
    if not manifests:
        lines.append("| — | — | (no manifests supplied) | — | — |")
    lines.append("")

    lines.append("## Verify your download")
    lines.append("")
    lines.append("```sh")
    lines.append("# macOS / Linux: compare against the published SHA256SUMS")
    lines.append("shasum -a 256 -c SHA256SUMS")
    lines.append("# or a single artifact")
    for manifest in manifests:
        for artifact in manifest.get("artifacts", []):
            lines.append(f"shasum -a 256 {artifact.get('name', '<artifact>')}")
    lines.append("```")
    lines.append("")

    lines.append("## Source")
    lines.append("")
    lines.append(f"- Commit: `{commit}`")
    if args.repo:
        base = f"https://github.com/{args.repo}"
        if args.previous_tag:
            lines.append(f"- Compare: {base}/compare/{args.previous_tag}...{args.tag}")
        lines.append(f"- Tree: {base}/tree/{args.tag}")
    lines.append("")

    lines.append("## Signing and platform support")
    lines.append("")
    lines.append(
        "- macOS bundles are developer builds signed ad-hoc or with a local "
        "identity. They are **not notarized** and no Apple Developer ID is used, "
        "so Gatekeeper may require an explicit open the first time."
    )
    lines.append(
        "- Linux bundles are portable archives for x86_64 with no platform code "
        "signing; verify the SHA-256 before running."
    )
    lines.append(
        "- Only the architectures listed above are built and validated by this "
        "release. Do not assume other architectures or platforms are supported."
    )
    lines.append("")

    highlights = version_section(args.highlights, args.version)
    if highlights:
        lines.append("## Highlights")
        lines.append("")
        lines.append(highlights)
        lines.append("")

    lines.append("## Changes")
    lines.append("")
    generated = "" if args.no_network else github_generated_notes(args.repo, args.tag, args.previous_tag)
    if generated:
        lines.append(generated)
    else:
        fallback = git_log_fallback(args.previous_tag)
        lines.append(fallback or "See the commit history for this tag.")
    lines.append("")

    curated = version_section(args.changelog, args.version)
    if curated:
        lines.append("## Changelog")
        lines.append("")
        lines.append(curated)
        lines.append("")

    lines.append("---")
    lines.append(
        f"Generated {datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
        " by scripts/release-notes.py."
    )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, help="Release tag, e.g. v0.1.0")
    parser.add_argument("--version", required=True, help="Version without the leading v")
    parser.add_argument("--commit", default="", help="Source commit (defaults to git HEAD)")
    parser.add_argument("--manifest", action="append", default=[], help="Platform manifest file or directory (repeatable)")
    parser.add_argument("--out", default="", help="Write notes here instead of stdout")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""), help="owner/name for generated notes")
    parser.add_argument("--previous-tag", default="", help="Previous release tag for the compare link")
    parser.add_argument(
        "--changelog",
        default="",
        help="Optional CHANGELOG.md path (auto-detected when present)",
    )
    parser.add_argument(
        "--highlights",
        default="",
        help="Optional curated feature highlights file (auto-detects RELEASE-HIGHLIGHTS.md)",
    )
    parser.add_argument("--no-network", action="store_true", help="Skip GitHub-generated notes")
    args = parser.parse_args()

    # Curated sources are picked up automatically when a maintainer adds them,
    # without requiring a workflow edit.
    if not args.changelog and Path("CHANGELOG.md").is_file():
        args.changelog = "CHANGELOG.md"
    if not args.highlights and Path("RELEASE-HIGHLIGHTS.md").is_file():
        args.highlights = "RELEASE-HIGHLIGHTS.md"

    notes = render(args)
    if args.out:
        Path(args.out).write_text(notes, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        sys.stdout.write(notes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
