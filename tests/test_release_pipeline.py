"""CI/CD pipeline contract and behaviour tests.

These tests guard two things that are easy to break silently:

  1. The workflow security contract. A fork pull request can propose workflow
     changes, so no pull_request-triggered workflow may reference a self-hosted
     runner, every action must be commit-pinned, builders must be read-only and
     only the hosted publisher may write.
  2. The release helper scripts. They are exercised against synthetic bundles so
     the checksum, manifest and fail-closed behaviour is verified without a real
     build, network access, secrets, screen, audio or user credentials.

Nothing here installs, registers or authenticates anything.
"""
from __future__ import annotations

import json
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPTS = ROOT / "scripts"

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - exercised only without PyYAML
    yaml = None

ACTION_USE_RE = re.compile(r"uses:\s*([^\s#]+)")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def workflow_paths() -> list[Path]:
    return sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def load(path: Path) -> dict | None:
    if yaml is None:
        return None
    data = yaml.safe_load(read(path))
    return data if isinstance(data, dict) else None


def triggers(data: dict) -> set[str]:
    """Return trigger names, tolerating PyYAML's boolean coercion of `on`."""
    raw = data.get("on", data.get(True))
    if raw is None:
        return set()
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, list):
        return set(raw)
    if isinstance(raw, dict):
        return {str(key) for key in raw}
    return set()


def job_steps(job: dict) -> list[dict]:
    steps = job.get("steps") or []
    return [step for step in steps if isinstance(step, dict)]


class ScriptInvocationMixin:
    def run_script(self, name: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        merged = dict(os.environ)
        if env:
            merged.update(env)
        return subprocess.run(
            [str(SCRIPTS / name), *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            env=merged,
            check=False,
        )


class WorkflowSecurityContract(unittest.TestCase):
    """Security invariants that must hold for every workflow file."""

    def test_workflows_exist(self):
        names = {path.name for path in workflow_paths()}
        self.assertIn("ci.yml", names)
        self.assertIn("release.yml", names)
        self.assertIn("runner-diagnostics.yml", names)
        # The stale Linux-only release workflow was superseded by release.yml.
        self.assertNotIn("linux-release.yml", names)

    def test_no_pull_request_target_anywhere(self):
        for path in workflow_paths():
            self.assertNotIn("pull_request_target", read(path), path.name)

    def test_no_self_hosted_runner_in_a_pr_triggered_workflow(self):
        for path in workflow_paths():
            text = read(path)
            data = load(path)
            if data is None:
                # Without a YAML parser, assert the conservative invariant:
                # no `runs-on` line in a PR-triggered file may request the
                # self-hosted label.
                if "pull_request" in text:
                    for line in text.splitlines():
                        if line.strip().startswith("runs-on:"):
                            self.assertNotIn("self-hosted", line, path.name)
                continue
            names = triggers(data)
            if not (names & {"pull_request", "pull_request_target"}):
                continue
            for job_name, job in (data.get("jobs") or {}).items():
                if not isinstance(job, dict):
                    continue
                runs_on = json.dumps(job.get("runs-on"))
                self.assertNotIn(
                    "self-hosted",
                    runs_on,
                    f"{path.name}:{job_name} is PR-triggered but requests a self-hosted runner",
                )

    def test_every_action_is_commit_pinned(self):
        for path in workflow_paths():
            for use in ACTION_USE_RE.findall(read(path)):
                if use.startswith("./") or use.startswith("docker://"):
                    continue
                _, _, ref = use.partition("@")
                self.assertTrue(
                    SHA_RE.match(ref),
                    f"{path.name}: action {use!r} is not pinned to a 40-char commit SHA",
                )

    def test_checkout_never_persists_credentials(self):
        for path in workflow_paths():
            text = read(path)
            if "actions/checkout@" not in text:
                continue
            self.assertIn("persist-credentials: false", text, path.name)

    def test_no_self_hosted_job_uses_sudo(self):
        for path in workflow_paths():
            text = read(path)
            if "self-hosted" not in text:
                continue
            data = load(path)
            if data is None:
                continue
            for name, job in (data.get("jobs") or {}).items():
                if not isinstance(job, dict):
                    continue
                runs_on = job.get("runs-on")
                if "self-hosted" not in json.dumps(runs_on):
                    continue
                for step in job_steps(job):
                    self.assertNotIn(
                        "sudo ",
                        step.get("run", ""),
                        f"{path.name}:{name} runs sudo on a self-hosted runner",
                    )

    def test_ci_runs_on_every_push_and_pull_request(self):
        data = load(WORKFLOWS / "ci.yml")
        self.assertIsNotNone(data, "PyYAML is required for this assertion")
        self.assertEqual(triggers(data), {"push", "pull_request"})
        self.assertEqual(data.get("permissions"), {"contents": "read"})

    def test_ci_never_cancels_a_tag_run(self):
        text = read(WORKFLOWS / "ci.yml")
        self.assertIn("cancel-in-progress:", text)
        self.assertIn("refs/tags/", text)

    def test_release_triggers_only_on_version_tags_and_dispatch(self):
        data = load(WORKFLOWS / "release.yml")
        self.assertIsNotNone(data, "PyYAML is required for this assertion")
        names = triggers(data)
        self.assertEqual(names, {"push", "workflow_dispatch"})
        self.assertNotIn("pull_request", names)
        on = data.get("on", data.get(True))
        push = on["push"]
        self.assertIn("tags", push)
        self.assertNotIn("branches", push)
        self.assertEqual(push["tags"], ["v[0-9]*"])

    def test_release_concurrency_never_cancels(self):
        data = load(WORKFLOWS / "release.yml")
        self.assertIsNotNone(data)
        concurrency = data.get("concurrency")
        self.assertIsInstance(concurrency, dict)
        self.assertIs(concurrency.get("cancel-in-progress"), False)

    def test_release_default_permissions_are_read_only(self):
        data = load(WORKFLOWS / "release.yml")
        self.assertIsNotNone(data)
        self.assertEqual(data.get("permissions"), {"contents": "read"})

    def test_release_builders_are_read_only_and_publisher_writes(self):
        data = load(WORKFLOWS / "release.yml")
        self.assertIsNotNone(data)
        jobs = data["jobs"]
        for name in ("build-macos-arm64", "build-linux-x86_64"):
            self.assertEqual(jobs[name]["permissions"], {"contents": "read"}, name)
            self.assertEqual(jobs[name]["environment"], "release", name)
            self.assertIn("self-hosted", json.dumps(jobs[name]["runs-on"]), name)
        publish = jobs["publish"]
        self.assertEqual(publish["permissions"], {"contents": "write"})
        self.assertNotIn("self-hosted", json.dumps(publish["runs-on"]))

    def test_publish_requires_every_platform_build(self):
        data = load(WORKFLOWS / "release.yml")
        self.assertIsNotNone(data)
        needs = data["jobs"]["publish"]["needs"]
        self.assertIn("build-macos-arm64", needs)
        self.assertIn("build-linux-x86_64", needs)

    def test_release_asset_names_carry_version_and_arch(self):
        text = read(WORKFLOWS / "release.yml")
        self.assertIn("socket_stream-$VERSION-macos-arm64.zip", text)
        self.assertIn("socket_stream-$VERSION-linux-x86_64.tar.gz", text)

    def test_release_never_overwrites_an_existing_release(self):
        text = read(WORKFLOWS / "release.yml")
        self.assertIn("gh release view", text)
        self.assertIn("--verify-tag", text)

    def test_diagnostics_is_dispatch_only_and_ref_guarded(self):
        data = load(WORKFLOWS / "runner-diagnostics.yml")
        self.assertIsNotNone(data, "PyYAML is required for this assertion")
        self.assertEqual(triggers(data), {"workflow_dispatch"})
        text = read(WORKFLOWS / "runner-diagnostics.yml")
        # A guard refuses non-default refs before any self-hosted job runs.
        self.assertIn("default_branch", text)
        self.assertIn("guard", data["jobs"])
        for name in ("macos", "linux"):
            self.assertIn("guard", data["jobs"][name]["needs"], name)

    def test_self_hosted_release_jobs_are_gated_by_the_guard(self):
        data = load(WORKFLOWS / "release.yml")
        self.assertIsNotNone(data)
        for name in ("build-macos-arm64", "build-linux-x86_64"):
            self.assertIn("guard", data["jobs"][name]["needs"], name)

    def test_ci_does_not_run_ai_agents(self):
        for path in workflow_paths():
            text = read(path)
            self.assertNotIn("dev_agent_runner", text, path.name)
            self.assertNotIn("agent_runner", text, path.name)

    def test_workflows_do_not_pin_test_counts(self):
        # Other agents add and remove tests; a pinned count would fail a green
        # tree or hide a regression.
        pattern = re.compile(r"\b(passed|ran)\s+\d+\s+tests?\b", re.IGNORECASE)
        for path in workflow_paths():
            self.assertIsNone(pattern.search(read(path)), path.name)


class HelperScriptContract(unittest.TestCase):
    def test_scripts_are_executable(self):
        for name in (
            "ci-run-python-tests.sh",
            "ci-gtk-smoke.sh",
            "ci-clean-build-outputs.sh",
            "ci-verify-bundle.sh",
            "ci-verify-release-assets.sh",
            "ci-runner-diagnostics.sh",
            "ci-runner-setup.sh",
            "release-notes.py",
        ):
            path = SCRIPTS / name
            self.assertTrue(path.is_file(), name)
            self.assertTrue(os.access(path, os.X_OK), f"{name} is not executable")

    def test_python_runner_covers_unit_and_acceptance(self):
        text = read(SCRIPTS / "ci-run-python-tests.sh")
        self.assertIn("discover -s tests ", text)
        self.assertIn("discover -s tests/acceptance", text)
        self.assertIn("cargo build", text)

    def test_runner_setup_is_print_only(self):
        text = read(SCRIPTS / "ci-runner-setup.sh")
        self.assertIn("config.sh", text)  # documented, not executed
        self.assertIn("socketstream", text)
        # It must not actually invoke registration or touch a token file.
        for forbidden in ("eval ", "curl ", "wget ", "export GITHUB_TOKEN", "cat .*token"):
            self.assertNotIn(forbidden, text)

    def test_runner_setup_does_not_pin_a_guessed_installer(self):
        text = read(SCRIPTS / "ci-runner-setup.sh")
        # No guessed runner version or checksum: the archive glob is unversioned.
        self.assertNotIn("actions-runner-osx-arm64-2", text)
        self.assertNotIn("actions-runner-linux-x64-2", text)
        # It must require verifying the official checksum before execution.
        self.assertIn("SHA-256", text)
        self.assertIn("official", text)
        self.assertIn("svc.sh", text)


class VerifyBundleTests(ScriptInvocationMixin, unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="socketstream-civtest-"))
        self.addCleanup(shutil.rmtree, self.temp, True)

    def make_linux_bundle(self, arch: str = "x86_64", omit: str | None = None) -> Path:
        root = self.temp / "linux"
        pkg = root / "socket_stream_linux-x86_64-20260101"
        files = {
            "bin/socket_stream": "#!/bin/sh\necho cli\n",
            "apps/socket_stream_desktop/ui/linux-gtk.py": "ui\n",
            "scripts/linux-portal-capture.py": "portal\n",
            "scripts/linux-accessibility.py": "a11y\n",
            "SOURCE-COMMIT.txt": "deadbeef\n",
            "target/native-helpers/moonshine/socket_stream_moonshine/PLATFORM.json":
                json.dumps({"system": "Linux", "machine": arch, "moonshine_voice": "0.1.6"}),
        }
        for relative, content in files.items():
            if omit and relative.endswith(omit):
                continue
            target = pkg / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        archive = root / "socket_stream-0.1.0-linux-x86_64.tar.gz"
        root.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive, "w:gz") as handle:
            handle.add(pkg, arcname=pkg.name)
        return archive

    def test_linux_bundle_passes_and_writes_checksum_and_manifest(self):
        archive = self.make_linux_bundle()
        manifest = self.temp / "release-manifest-linux-x86_64.json"
        result = self.run_script(
            "ci-verify-bundle.sh", "linux",
            "--archive", str(archive), "--arch", "x86_64",
            "--version", "0.1.0", "--manifest", str(manifest),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        sidecar = Path(str(archive) + ".sha256")
        self.assertTrue(sidecar.is_file())
        recorded = sidecar.read_text().split()
        self.assertEqual(len(recorded), 2)
        self.assertEqual(recorded[1], archive.name)
        data = json.loads(manifest.read_text())
        self.assertEqual(data["os"], "Linux")
        self.assertEqual(data["arch"], "x86_64")
        self.assertEqual(data["version"], "0.1.0")
        self.assertEqual(data["artifacts"][0]["sha256"], recorded[0])

    def test_linux_bundle_fails_closed_on_missing_component(self):
        archive = self.make_linux_bundle(omit="linux-portal-capture.py")
        result = self.run_script(
            "ci-verify-bundle.sh", "linux",
            "--archive", str(archive), "--arch", "x86_64",
            "--version", "0.1.0", "--manifest", str(self.temp / "m.json"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing", result.stderr.lower())

    def test_linux_bundle_fails_closed_on_wrong_architecture(self):
        archive = self.make_linux_bundle(arch="x86_64")
        result = self.run_script(
            "ci-verify-bundle.sh", "linux",
            "--archive", str(archive), "--arch", "aarch64",
            "--version", "0.1.0", "--manifest", str(self.temp / "m.json"),
        )
        self.assertNotEqual(result.returncode, 0)

    @unittest.skipUnless(sys.platform == "darwin", "macOS bundle checks need ditto/plutil")
    def make_macos_bundle(self, arch: str = "arm64", omit: str | None = None) -> tuple[Path, Path]:
        app = self.temp / "SocketStream.app"
        contents = app / "Contents"
        (contents / "MacOS").mkdir(parents=True)
        helpers = contents / "Resources" / "target" / "native-helpers"
        moonshine = helpers / "moonshine" / "socket_stream_moonshine"
        moonshine.mkdir(parents=True)
        (contents / "MacOS" / "SocketStream").write_text("gui\n")
        (contents / "MacOS" / "socket_stream").write_text("cli\n")
        for helper in ("socket_stream_a11y", "socket_stream_ocr", "socket_stream_system_audio", "socket_stream_audio_stream"):
            if omit and helper == omit:
                continue
            (helpers / helper).write_text("helper\n")
        (moonshine / "PLATFORM.json").write_text(
            json.dumps({"system": "Darwin", "machine": arch, "moonshine_voice": "0.1.6"})
        )
        (contents / "Info.plist").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict><key>CFBundleName</key>'
            '<string>SocketStream</string></dict></plist>\n'
        )
        zip_path = self.temp / "socket_stream-0.1.0-macos-arm64.zip"
        subprocess.run(
            ["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app), str(zip_path)],
            check=True,
        )
        return app, zip_path

    @unittest.skipUnless(sys.platform == "darwin", "macOS bundle checks need ditto/plutil")
    def test_macos_bundle_passes(self):
        app, zip_path = self.make_macos_bundle()
        manifest = self.temp / "release-manifest-macos-arm64.json"
        result = self.run_script(
            "ci-verify-bundle.sh", "macos",
            "--app", str(app), "--zip", str(zip_path), "--arch", "arm64",
            "--version", "0.1.0", "--manifest", str(manifest),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(manifest.read_text())
        self.assertEqual(data["os"], "macOS")
        self.assertEqual(data["arch"], "arm64")
        # No Developer ID is available in CI, so the honest label is recorded.
        self.assertIn("not notarized", data["signing"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS bundle checks need ditto/plutil")
    def test_macos_bundle_fails_closed_on_missing_helper(self):
        app, zip_path = self.make_macos_bundle(omit="socket_stream_ocr")
        result = self.run_script(
            "ci-verify-bundle.sh", "macos",
            "--app", str(app), "--zip", str(zip_path), "--arch", "arm64",
            "--version", "0.1.0", "--manifest", str(self.temp / "m.json"),
        )
        self.assertNotEqual(result.returncode, 0)


class ReleaseAssetGateTests(ScriptInvocationMixin, unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="socketstream-assets-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.assets = self.temp / "release-assets"
        self.assets.mkdir()
        self.commit = "a" * 40

    def sha256(self, path: Path) -> str:
        result = subprocess.run(["shasum", "-a", "256", str(path)], capture_output=True, text=True, check=True)
        return result.stdout.split()[0]

    def add_platform(self, os_name: str, arch: str, artifact: str, commit: str) -> None:
        blob = self.assets / artifact
        blob.write_bytes(f"{os_name}-{arch}-payload".encode())
        digest = self.sha256(blob)
        (self.assets / f"{artifact}.sha256").write_text(f"{digest}  {artifact}\n")
        manifest = {
            "schema": 1,
            "product": "socket_stream",
            "version": "0.1.0",
            "os": os_name,
            "arch": arch,
            "source_commit": commit,
            "signing": "test",
            "artifacts": [{"name": artifact, "sha256": digest}],
        }
        suffix = "macos-arm64" if os_name == "macOS" else "linux-x86_64"
        (self.assets / f"release-manifest-{suffix}.json").write_text(json.dumps(manifest))

    def populate(self, commit: str | None = None) -> None:
        commit = commit or self.commit
        self.add_platform("macOS", "arm64", "socket_stream-0.1.0-macos-arm64.zip", commit)
        self.add_platform("Linux", "x86_64", "socket_stream-0.1.0-linux-x86_64.tar.gz", commit)

    def gate(self, commit: str | None = None) -> subprocess.CompletedProcess:
        return self.run_script(
            "ci-verify-release-assets.sh", str(self.assets), "0.1.0", commit or self.commit
        )

    def test_complete_assets_pass_and_merge(self):
        self.populate()
        result = self.gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.assets / "SHA256SUMS").is_file())
        merged = json.loads((self.assets / "release-manifest.json").read_text())
        self.assertEqual(len(merged["platforms"]), 2)
        self.assertEqual(merged["source_commit"], self.commit)

    def test_missing_asset_fails_closed(self):
        self.populate()
        (self.assets / "release-manifest-macos-arm64.json").unlink()
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("incomplete", result.stderr.lower())

    def test_tampered_artifact_fails_closed(self):
        self.populate()
        with (self.assets / "socket_stream-0.1.0-linux-x86_64.tar.gz").open("ab") as handle:
            handle.write(b"tamper")
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checksum mismatch", result.stderr.lower())

    def test_disagreeing_source_commits_fail_closed(self):
        self.add_platform("macOS", "arm64", "socket_stream-0.1.0-macos-arm64.zip", "a" * 40)
        self.add_platform("Linux", "x86_64", "socket_stream-0.1.0-linux-x86_64.tar.gz", "b" * 40)
        result = self.gate(commit="a" * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match the commit the tag resolves to", result.stderr)

    def test_wrong_tag_commit_fails_closed(self):
        # Both platform manifests agree with each other but not with the commit
        # the tag resolves to: the release must still be refused.
        self.populate(commit="c" * 40)
        result = self.gate(commit="d" * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match the commit the tag resolves to", result.stderr)

    def test_extra_asset_fails_closed(self):
        self.populate()
        (self.assets / "surprise-extra.bin").write_text("unexpected")
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected", result.stderr.lower())

    def test_hidden_extra_asset_fails_closed(self):
        # A bare `*` glob would skip dotfiles, so an unexpected hidden asset must
        # still be rejected rather than silently shipped.
        self.populate()
        (self.assets / ".DS_Store").write_text("junk")
        result = self.gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected", result.stderr.lower())
        self.assertIn(".DS_Store", result.stderr)

    def test_commit_argument_is_required_and_must_be_a_full_object_id(self):
        self.populate()
        missing = self.run_script("ci-verify-release-assets.sh", str(self.assets), "0.1.0")
        self.assertEqual(missing.returncode, 2)
        short = self.gate(commit="abc123")
        self.assertEqual(short.returncode, 2)
        newline = self.gate(commit="a" * 39 + "\n")
        self.assertEqual(newline.returncode, 2)


class GuardTagValidationTests(unittest.TestCase):
    """The guard's tag validation is executed for real against crafted tags."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="socketstream-guard-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        data = load(WORKFLOWS / "release.yml")
        self.assertIsNotNone(data, "PyYAML is required for this assertion")
        self.script = self.temp / "guard.sh"
        self.script.write_text(data["jobs"]["guard"]["steps"][0]["run"])

    def run_guard(self, tag: str, event: str = "workflow_dispatch"):
        output = self.temp / "github_output"
        output.write_text("")
        env = {
            **os.environ,
            "EVENT_NAME": event,
            "REF_NAME": tag,
            "INPUT_TAG": tag if event == "workflow_dispatch" else "",
            "GITHUB_OUTPUT": str(output),
        }
        result = subprocess.run(
            ["bash", str(self.script)], capture_output=True, text=True, env=env, cwd=str(ROOT)
        )
        parsed = {}
        for line in output.read_text().splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                parsed[key] = value
        return result, parsed

    def test_good_stable_tags_are_accepted(self):
        for tag in ("v0.1.0", "v1.2.3", "v10.20.30"):
            result, out = self.run_guard(tag)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(out["version"], tag[1:])
            self.assertEqual(out["prerelease"], "false")

    def test_prerelease_and_build_metadata_tags(self):
        result, out = self.run_guard("v1.2.3-rc1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out["prerelease"], "true")
        result, out = self.run_guard("v1.2.3-rc.1+build.5")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out["prerelease"], "true")
        result, out = self.run_guard("v1.2.3+build.5")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out["prerelease"], "false")

    def test_malformed_tags_are_rejected(self):
        for tag in ("v1.2", "v1.2.3.4", "v1.", "vabc", "v1abc", "1.2.3", "main", "release-1.0", "v1.2.3-"):
            result, _ = self.run_guard(tag)
            self.assertNotEqual(result.returncode, 0, f"{tag!r} should be rejected")

    def test_newline_and_shell_injection_are_rejected(self):
        for tag in ("v1.2.3\nmalicious", "v1.2.3 $(touch pwned)", "v1.2.3; rm -rf /"):
            result, _ = self.run_guard(tag)
            self.assertNotEqual(result.returncode, 0, f"{tag!r} should be rejected")

    def test_push_event_uses_the_ref_name(self):
        result, out = self.run_guard("v2.0.0", event="push")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out["tag"], "v2.0.0")


class ReleasePublishContractTests(unittest.TestCase):
    def setUp(self):
        self.data = load(WORKFLOWS / "release.yml")
        self.assertIsNotNone(self.data, "PyYAML is required for this assertion")
        self.text = read(WORKFLOWS / "release.yml")
        self.publish = self.data["jobs"]["publish"]
        self.temp = Path(tempfile.mkdtemp(prefix="socketstream-publish-"))
        self.addCleanup(shutil.rmtree, self.temp, True)

    def step_run(self, name: str) -> str:
        for step in job_steps(self.publish):
            if step.get("name") == name:
                return step.get("run", "")
        self.fail(f"publish step {name!r} not found")

    def test_publish_is_draft_first_then_upload_then_publish(self):
        order = [
            "Create an empty draft release",
            "Upload the verified assets to the draft",
            "Verify the upload is complete before publishing",
            "Publish the draft",
        ]
        positions = [self.text.index(name) for name in order]
        self.assertEqual(positions, sorted(positions), "publish steps are out of order")
        draft = self.step_run("Create an empty draft release")
        self.assertIn("--draft", draft)
        self.assertNotIn("gh release upload", draft)

    def test_draft_ownership_marker_and_scoped_cleanup(self):
        self.assertIn(".release-draft-created", self.text)
        cleanup = next(
            (s for s in job_steps(self.publish) if "Clean up" in (s.get("name") or "")), None
        )
        self.assertIsNotNone(cleanup, "a cleanup step is required")
        # Runs on failure AND cancellation, not only failure.
        condition = cleanup.get("if") or ""
        self.assertIn("always()", condition)
        self.assertIn(".release-draft-created", cleanup["run"])
        self.assertIn("gh release delete", cleanup["run"])
        # Deletes only a release that is still a draft.
        self.assertIn("isDraft", cleanup["run"])

    def _cleanup_script(self) -> Path:
        cleanup = next(s for s in job_steps(self.publish) if "Clean up" in (s.get("name") or ""))
        script = self.temp / "cleanup.sh"
        script.write_text(cleanup["run"])
        return script

    def _mock_gh(self) -> tuple[Path, Path]:
        bindir = self.temp / "bin"
        bindir.mkdir(exist_ok=True)
        log = self.temp / "gh.log"
        gh = bindir / "gh"
        gh.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$GH_LOG"\n'
            'if [ "$1" = "release" ] && [ "$2" = "view" ]; then\n'
            '  if [ "${GH_VIEW_FAILS:-0}" = "1" ]; then exit 1; fi\n'
            '  printf "%s\\n" "${GH_IS_DRAFT:-true}"\n'
            "fi\n"
        )
        gh.chmod(0o755)
        return bindir, log

    def _run_cleanup(self, script: Path, bindir: Path, log: Path, **extra: str) -> None:
        env = {
            **os.environ,
            "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
            "GH_TOKEN": "x",
            "TAG": "v0.1.0",
            "GH_LOG": str(log),
            **extra,
        }
        subprocess.run(["sh", str(script)], cwd=str(self.temp), env=env, check=True)

    def test_cleanup_deletes_only_when_its_own_marker_is_present(self):
        # Run the real cleanup shell against a mock `gh` and prove it never
        # deletes an existing release or another run's draft.
        script = self._cleanup_script()
        bindir, log = self._mock_gh()
        # No marker: nothing is deleted, even though the release is a draft.
        self._run_cleanup(script, bindir, log, GH_IS_DRAFT="true")
        self.assertFalse(log.exists() and "delete" in log.read_text())
        # Marker present and still a draft: the draft this run created is deleted.
        (self.temp / ".release-draft-created").write_text("v0.1.0\n")
        self._run_cleanup(script, bindir, log, GH_IS_DRAFT="true")
        self.assertIn("release delete v0.1.0", log.read_text())

    def test_cleanup_never_deletes_an_already_published_release(self):
        # A post-publish step failure must not delete the now-public release.
        script = self._cleanup_script()
        bindir, log = self._mock_gh()
        (self.temp / ".release-draft-created").write_text("v0.1.0\n")
        self._run_cleanup(script, bindir, log, GH_IS_DRAFT="false")
        self.assertNotIn("release delete", log.read_text())

    def test_cleanup_is_a_noop_when_the_release_is_gone(self):
        script = self._cleanup_script()
        bindir, log = self._mock_gh()
        (self.temp / ".release-draft-created").write_text("v0.1.0\n")
        self._run_cleanup(script, bindir, log, GH_VIEW_FAILS="1")
        self.assertNotIn("release delete", log.read_text())

    def test_publish_resolves_the_tag_commit_not_head(self):
        self.assertIn('git rev-parse "$TAG^{commit}"', self.text)
        self.assertNotIn("git rev-parse HEAD", self.text)
        self.assertIn("EXPECTED_COMMIT", self.step_run("Verify release assets (fail closed)"))
        self.assertIn("COMMIT", self.step_run("Generate release notes"))

    def test_publish_uploads_sha256_sidecars(self):
        upload = self.step_run("Upload the verified assets to the draft")
        self.assertIn("socket_stream-$VERSION-macos-arm64.zip.sha256", upload)
        self.assertIn("socket_stream-$VERSION-linux-x86_64.tar.gz.sha256", upload)
        self.assertIn("SHA256SUMS", upload)
        self.assertIn("release-manifest.json", upload)

    def test_prerelease_is_published_as_prerelease_not_latest(self):
        publish = self.step_run("Publish the draft")
        self.assertIn("--prerelease", publish)
        self.assertIn("--latest=false", publish)
        self.assertIn("PRERELEASE", publish)
        self.assertIn("prerelease", self.data["jobs"]["guard"]["outputs"])

    def test_build_clean_uses_the_same_dist_dir_as_the_build(self):
        for name in ("build-macos-arm64", "build-linux-x86_64"):
            steps = job_steps(self.data["jobs"][name])
            clean = next(s for s in steps if "clean" in (s.get("name") or "").lower())
            dist = clean.get("env", {}).get("SOCKET_STREAM_DIST_DIR")
            self.assertIsNotNone(dist, f"{name} clean step has no SOCKET_STREAM_DIST_DIR")
            build_dists = [
                s.get("env", {}).get("SOCKET_STREAM_DIST_DIR")
                for s in steps
                if s.get("env", {}).get("SOCKET_STREAM_DIST_DIR")
            ]
            self.assertTrue(all(value == dist for value in build_dists), name)


class LinuxArchiveHardeningTests(ScriptInvocationMixin, unittest.TestCase):
    """The Linux archive gate rejects unsafe or lookalike tar members."""

    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="socketstream-tar-"))
        self.addCleanup(shutil.rmtree, self.temp, True)

    def required_entries(self, prefix: str = "pkg") -> dict:
        return {
            f"{prefix}/bin/socket_stream": b"#!/bin/sh\n",
            f"{prefix}/apps/socket_stream_desktop/ui/linux-gtk.py": b"ui\n",
            f"{prefix}/scripts/linux-portal-capture.py": b"portal\n",
            f"{prefix}/scripts/linux-accessibility.py": b"a11y\n",
            f"{prefix}/SOURCE-COMMIT.txt": b"deadbeef\n",
            f"{prefix}/target/native-helpers/moonshine/socket_stream_moonshine/PLATFORM.json":
                json.dumps({"system": "Linux", "machine": "x86_64"}).encode(),
        }

    def build_archive(self, entries: dict, name: str = "archive.tar.gz") -> Path:
        archive = self.temp / name
        with tarfile.open(archive, "w:gz") as handle:
            for member_name, payload in entries.items():
                info = tarfile.TarInfo(member_name)
                if payload is None:  # symlink masquerading as a required file
                    info.type = tarfile.SYMTYPE
                    info.linkname = "target"
                    handle.addfile(info)
                else:
                    info.size = len(payload)
                    handle.addfile(info, io.BytesIO(payload))
        return archive

    def verify(self, archive: Path) -> subprocess.CompletedProcess:
        return self.run_script(
            "ci-verify-bundle.sh", "linux",
            "--archive", str(archive), "--arch", "x86_64",
            "--version", "0.1.0", "--manifest", str(self.temp / "m.json"),
        )

    def test_wellformed_archive_passes(self):
        result = self.verify(self.build_archive(self.required_entries()))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_absolute_member_is_rejected(self):
        entries = self.required_entries()
        entries["/etc/passwd"] = b"root\n"
        result = self.verify(self.build_archive(entries))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("absolute", result.stderr)

    def test_parent_traversal_member_is_rejected(self):
        entries = self.required_entries()
        entries["pkg/../escape.txt"] = b"escape\n"
        result = self.verify(self.build_archive(entries))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("escapes", result.stderr)

    def test_symlink_masquerading_as_required_file_is_rejected(self):
        entries = self.required_entries()
        entries["pkg/bin/socket_stream"] = None  # symlink
        result = self.verify(self.build_archive(entries))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a regular file", result.stderr)

    def test_two_top_level_directories_are_rejected(self):
        entries = self.required_entries()
        entries["other/stray.txt"] = b"stray\n"
        result = self.verify(self.build_archive(entries))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("top-level", result.stderr)

    def test_substring_lookalike_path_does_not_satisfy_a_required_file(self):
        entries = self.required_entries()
        entries.pop("pkg/bin/socket_stream")
        entries["pkg/decoy/bin/socket_stream"] = b"#!/bin/sh\n"
        result = self.verify(self.build_archive(entries))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing required path", result.stderr)


class GtkFeatureCheckContractTests(unittest.TestCase):
    def test_gtk_script_runs_real_feature_checks(self):
        text = read(SCRIPTS / "ci-gtk-smoke.sh")
        self.assertIn("tests/gtk_workspace_checks.py", text)
        self.assertIn("tests/gtk_global_shortcut_checks.py", text)
        self.assertIn("SOCKET_STREAM_GTK_NATIVE_E2E=1", text)
        self.assertIn("SOCKET_STREAM_GTK_POINTER_CHECKS=1", text)
        self.assertIn("SOCKET_STREAM_CLI", text)
        self.assertIn("XDG_SESSION_TYPE=x11", text)
        self.assertIn("WAYLAND_DISPLAY", text)
        self.assertIn("XDG_CURRENT_DESKTOP", text)

    def test_gtk_script_keeps_the_startup_smoke(self):
        text = read(SCRIPTS / "ci-gtk-smoke.sh")
        self.assertIn("timeout", text)
        self.assertIn("124", text)

    def test_gtk_script_never_inherits_a_real_uinput_device(self):
        # An inherited SOCKET_STREAM_GTK_UINPUT_FD from a self-hosted host could
        # point the input checks at a physical /dev/uinput device. It must be
        # unset before the first GTK subprocess (the startup smoke).
        text = read(SCRIPTS / "ci-gtk-smoke.sh")
        self.assertIn("unset SOCKET_STREAM_GTK_UINPUT_FD", text)
        unset_pos = text.index("unset SOCKET_STREAM_GTK_UINPUT_FD")
        smoke_pos = text.index('timeout "${TIMEOUT}s"')
        self.assertLess(unset_pos, smoke_pos, "the uinput fd must be unset before the smoke")

    def test_ci_and_release_both_invoke_the_gtk_script(self):
        for name in ("ci.yml", "release.yml"):
            self.assertIn("ci-gtk-smoke.sh", read(WORKFLOWS / name), name)

    def test_ci_installs_gtk_feature_dependencies(self):
        text = read(WORKFLOWS / "ci.yml")
        for package in ("python3-gi", "gir1.2-gtk-3.0", "xvfb", "xdotool", "xprop"):
            self.assertIn(package, text)


class GtkConfigIsolationTests(unittest.TestCase):
    """The GTK smoke must never read or write the invoking user's config.

    These are static contract checks on the helper script. On macOS (and any
    dev box) there is no Xvfb, so the tests deliberately do not launch GTK.
    """

    def text(self) -> str:
        return read(SCRIPTS / "ci-gtk-smoke.sh")

    def test_gtk_script_isolates_config_runtime_and_uses_mock_provider(self):
        text = self.text()
        self.assertIn("mktemp -d", text)
        self.assertIn('export XDG_CONFIG_HOME="$CONFIG_HOME"', text)
        self.assertIn('export SOCKET_STREAM_CONFIG="$CONFIG_FILE"', text)
        self.assertIn('export XDG_RUNTIME_DIR="$RUNTIME_DIR"', text)
        self.assertIn("chmod 0700", text)
        self.assertIn("chmod 0600", text)
        self.assertIn('"SOCKET_STREAM_PROVIDER":"mock"', text)

    def test_gtk_script_does_not_override_home_or_write_a_user_credential(self):
        text = self.text()
        self.assertIsNone(re.search(r"(?m)^\s*export\s+HOME=", text))
        # The only provider value written is the credential-free mock one; no
        # API key is ever placed in the private config.
        self.assertNotIn('"SOCKET_STREAM_API_KEY"', text)

    def test_private_isolation_is_created_after_build_before_startup(self):
        text = self.text()
        build = text.index("cargo build")
        private = text.index("mktemp -d")
        config = text.index('export XDG_CONFIG_HOME="$CONFIG_HOME"')
        runtime = text.index('export XDG_RUNTIME_DIR="$RUNTIME_DIR"')
        startup = text.index('timeout "${TIMEOUT}s"')
        self.assertLess(build, private, "private config must be created after cargo build")
        self.assertLess(private, config)
        self.assertLess(config, startup, "config export must precede the startup smoke")
        self.assertLess(runtime, startup, "runtime export must precede the startup smoke")

    def test_isolation_exports_cover_all_gtk_subprocesses(self):
        # A single top-level export is inherited by every later GTK process.
        text = self.text()
        runtime = text.index('export XDG_RUNTIME_DIR="$RUNTIME_DIR"')
        for check in (
            'run_xvfb "$PYTHON" "$WORKSPACE_CHECKS"',
            'run_xvfb "$PYTHON" "$SHORTCUT_CHECKS"',
        ):
            self.assertLess(runtime, text.index(check), f"{check} must inherit the isolated env")

    def test_cleanup_removes_only_the_created_private_dir(self):
        text = self.text()
        self.assertIn("trap cleanup_private_dir EXIT", text)
        # Signals exit, which in turn fires the EXIT trap and cleans the dir.
        self.assertIn("trap 'exit 1' HUP INT TERM", text)
        rm_lines = [line for line in text.splitlines() if "rm -rf" in line]
        self.assertTrue(rm_lines, "a cleanup removal is required")
        for line in rm_lines:
            self.assertIn("PRIVATE_DIR", line, f"unsafe cleanup target: {line}")
            self.assertNotIn("$HOME", line)
            self.assertNotIn("~", line)

    def test_startup_log_artifact_and_preflight_are_preserved(self):
        text = self.text()
        self.assertIn('>"$LOG" 2>&1', text)
        self.assertIn("SOCKET_STREAM_GTK_LOG", text)
        self.assertIn('command -v "$tool"', text)
        self.assertIn("124", text)


class PythonSyntaxDiscoveryTests(unittest.TestCase):
    def test_syntax_gate_discovers_all_shipped_modules(self):
        text = read(SCRIPTS / "ci-run-python-tests.sh")
        self.assertIn("find scripts apps/socket_stream_desktop/ui", text)
        self.assertIn("py_compile", text)
        # release-notes.py lives in scripts/ and is therefore covered.
        self.assertTrue((SCRIPTS / "release-notes.py").is_file())

    def test_syntax_gate_is_null_safe(self):
        # Paths are passed null-delimited, never as an unquoted shell wordlist.
        text = read(SCRIPTS / "ci-run-python-tests.sh")
        self.assertIn("-print0", text)
        self.assertIn("xargs -0", text)
        self.assertNotIn("py_compile $SYNTAX_TARGETS", text)

    def test_full_suite_requires_pyyaml_for_its_interpreter(self):
        # tests/test_release_pipeline.py imports yaml; the interpreter that runs
        # the suite must be checked, and the script must not install anything.
        text = read(SCRIPTS / "ci-run-python-tests.sh")
        self.assertIn("import yaml", text)
        self.assertIn("PyYAML", text)
        self.assertNotIn('"$PYTHON" -m pip install', text)

    def test_diagnostics_require_python312_and_input_tools_on_linux(self):
        text = read(SCRIPTS / "ci-runner-diagnostics.sh")
        self.assertIn("python3.12", text)
        self.assertIn("xdotool", text)
        self.assertIn("xprop", text)

    def test_diagnostics_does_not_require_gh_on_self_hosted_builders(self):
        # Only the hosted publisher uses `gh`; the self-hosted builders must not
        # fail their preflight for a tool they never call.
        text = read(SCRIPTS / "ci-runner-diagnostics.sh")
        self.assertNotIn('check "gh"', text)

    def test_diagnostics_checks_pyyaml_for_the_unit_suite(self):
        text = read(SCRIPTS / "ci-runner-diagnostics.sh")
        self.assertIn("import yaml", text)


class ReleaseNotesTests(ScriptInvocationMixin, unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="socketstream-notes-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.assets = self.temp / "assets"
        self.assets.mkdir()
        (self.assets / "release-manifest-macos-arm64.json").write_text(json.dumps({
            "schema": 1, "product": "socket_stream", "version": "0.1.0",
            "os": "macOS", "arch": "arm64", "source_commit": "abc123",
            "signing": "ad-hoc or local identity (not notarized)",
            "artifacts": [{"name": "socket_stream-0.1.0-macos-arm64.zip", "sha256": "a" * 64}],
        }))
        (self.assets / "release-manifest-linux-x86_64.json").write_text(json.dumps({
            "schema": 1, "product": "socket_stream", "version": "0.1.0",
            "os": "Linux", "arch": "x86_64", "source_commit": "abc123",
            "signing": "portable Linux archive (no platform code signing)",
            "artifacts": [{"name": "socket_stream-0.1.0-linux-x86_64.tar.gz", "sha256": "b" * 64}],
        }))

    def test_notes_include_version_commit_checksums_and_signing(self):
        out = self.temp / "notes.md"
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "release-notes.py"),
             "--tag", "v0.1.0", "--version", "0.1.0", "--commit", "abc123",
             "--manifest", str(self.assets), "--no-network", "--out", str(out)],
            cwd=str(ROOT), capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        notes = out.read_text()
        self.assertIn("v0.1.0", notes)
        self.assertIn("abc123", notes)
        self.assertIn("socket_stream-0.1.0-macos-arm64.zip", notes)
        self.assertIn("socket_stream-0.1.0-linux-x86_64.tar.gz", notes)
        self.assertIn("a" * 64, notes)
        self.assertIn("not notarized", notes)
        self.assertIn("SHA256SUMS", notes)

    def test_changelog_section_is_extracted(self):
        changelog = self.temp / "CHANGELOG.md"
        changelog.write_text(
            "# Changelog\n\n## 0.0.9\n\n- old\n\n## 0.1.0\n\n- new feature\n- another\n\n## 0.2.0\n\n- future\n"
        )
        out = self.temp / "notes.md"
        subprocess.run(
            [sys.executable, str(SCRIPTS / "release-notes.py"),
             "--tag", "v0.1.0", "--version", "0.1.0", "--commit", "abc123",
             "--manifest", str(self.assets), "--no-network",
             "--changelog", str(changelog), "--out", str(out)],
            cwd=str(ROOT), capture_output=True, text=True, check=True,
        )
        notes = out.read_text()
        self.assertIn("- new feature", notes)
        self.assertNotIn("- future", notes)
        self.assertNotIn("- old", notes)

    def test_highlights_section_is_extracted(self):
        highlights = self.temp / "RELEASE-HIGHLIGHTS.md"
        highlights.write_text(
            "# Highlights\n\n## 0.1.0\n\n- Readable answer panel\n- Global shortcuts\n\n## 0.2.0\n\n- future\n"
        )
        out = self.temp / "notes.md"
        subprocess.run(
            [sys.executable, str(SCRIPTS / "release-notes.py"),
             "--tag", "v0.1.0", "--version", "0.1.0", "--commit", "abc123",
             "--manifest", str(self.assets), "--no-network",
             "--highlights", str(highlights), "--out", str(out)],
            cwd=str(ROOT), capture_output=True, text=True, check=True,
        )
        notes = out.read_text()
        self.assertIn("## Highlights", notes)
        self.assertIn("- Readable answer panel", notes)
        self.assertIn("- Global shortcuts", notes)
        self.assertNotIn("- future", notes)


class CleanScriptTests(unittest.TestCase):
    def test_clean_removes_only_known_outputs(self):
        temp = Path(tempfile.mkdtemp(prefix="socketstream-clean-"))
        self.addCleanup(shutil.rmtree, temp, True)
        scripts = temp / "scripts"
        scripts.mkdir()
        shutil.copy(SCRIPTS / "ci-clean-build-outputs.sh", scripts / "ci-clean-build-outputs.sh")
        dist = temp / "dist"
        (dist / "SocketStream.app").mkdir(parents=True)
        (dist / "audio-flow-release").mkdir()
        (dist / "audio-flow-release" / "keep.txt").write_text("keep")
        (dist / "user-build.tar.gz").write_text("keep")
        (dist / "socket_stream_linux-x86_64-20260101.tar.gz").write_text("remove")
        (temp / "target" / "native-helpers" / "moonshine").mkdir(parents=True)
        (temp / "target" / "debug").mkdir(parents=True)
        (temp / "target" / "debug" / "socket_stream").write_text("keep")

        result = subprocess.run(
            [str(scripts / "ci-clean-build-outputs.sh")],
            cwd=str(temp), capture_output=True, text=True, check=False,
            env={**os.environ, "SOCKET_STREAM_DIST_DIR": str(dist)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((dist / "SocketStream.app").exists())
        self.assertFalse((dist / "socket_stream_linux-x86_64-20260101.tar.gz").exists())
        self.assertFalse((temp / "target" / "native-helpers" / "moonshine").exists())
        # Unrelated user builds must survive.
        self.assertTrue((dist / "audio-flow-release" / "keep.txt").is_file())
        self.assertTrue((dist / "user-build.tar.gz").is_file())
        self.assertTrue((temp / "target" / "debug" / "socket_stream").is_file())


class RunnerDiagnosticsTests(ScriptInvocationMixin, unittest.TestCase):
    def test_diagnostics_reports_without_installing(self):
        result = self.run_script("ci-runner-diagnostics.sh", "--platform", "auto")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Runner diagnostics", result.stdout)
        self.assertIn("arch", result.stdout)

    def test_self_hosted_diagnostics_jobs_require_the_release_environment(self):
        data = load(WORKFLOWS / "runner-diagnostics.yml")
        self.assertIsNotNone(data, "PyYAML is required for this assertion")
        for name in ("macos", "linux"):
            self.assertEqual(data["jobs"][name].get("environment"), "release", name)


class RunnerScopeDocumentationTests(unittest.TestCase):
    """rashidtvmr/floaty-oss is a personal user account: no org runner groups."""

    def _flat(self, text: str) -> str:
        return " ".join(text.split())

    def test_docs_are_repository_level_and_honest_about_org_groups(self):
        text = read(ROOT / "docs" / "CI-CD.md")
        self.assertIn("personal user account", text)
        self.assertIn("Repository-level runners", text)
        # Organization runner groups / allowlists must be stated as non-existent.
        self.assertIn("do not exist", text)
        # GitHub's own recommendation about public-repo self-hosted runners.
        self.assertIn("recommends **against** self-hosted runners on public", text)
        # The residual trusted-workflow risk must be named.
        self.assertIn("trusted-workflow", text)

    def test_workflow_comments_are_repository_level(self):
        text = read(WORKFLOWS / "runner-diagnostics.yml")
        self.assertIn("repository-level runner scope", text)
        self.assertIn("personal user account", text)

    def test_docs_assert_owner_confirmed_private_without_false_public_claim(self):
        # The owner confirmed the repository is private. The old false claim that
        # it is public must never reappear, and the unauthenticated 404 must not
        # be presented as proof of visibility on its own.
        text = read(ROOT / "docs" / "CI-CD.md")
        self.assertNotIn("The repository is public and the release runners", text)
        self.assertIn("owner-confirmed private", text)
        self.assertIn("Runner inventory", text)
        self.assertIn("unauthenticated", text)

    def test_docs_keep_authenticated_settings_unverified(self):
        # Visibility is owner-confirmed, but no authenticated GitHub session has
        # verified the repository settings/permissions.
        flat = self._flat(read(ROOT / "docs" / "CI-CD.md"))
        self.assertIn("have **not** been verified", flat)
        self.assertIn("no GitHub login or permission check has been performed", flat)
        self.assertIn("no authenticated GitHub session has been used", flat)

    def test_docs_defer_runner_activation_and_no_implicit_approval(self):
        flat = self._flat(read(ROOT / "docs" / "CI-CD.md"))
        self.assertIn("deferred by the owner", flat)
        self.assertIn("Registration is **not done**", flat)
        self.assertIn("does not want login or setup", flat)
        self.assertIn("an implicit approval to deploy", flat)
        self.assertIn("No workflow execution or real release has been verified", flat)

    def test_docs_public_warning_is_conditional(self):
        # The public-repo self-hosted warning applies only if visibility changes.
        flat = self._flat(read(ROOT / "docs" / "CI-CD.md"))
        self.assertIn("if its visibility ever changes to public", flat)
        self.assertIn("if it ever became public", flat)

    def test_docs_keep_fork_protections_even_if_private(self):
        flat = self._flat(read(ROOT / "docs" / "CI-CD.md"))
        self.assertIn("even if the repository is (or becomes) private", flat)
        self.assertIn("do not turn the protections off", flat)

    def test_docs_require_a_verified_official_installer(self):
        flat = self._flat(read(ROOT / "docs" / "CI-CD.md"))
        self.assertIn(
            "Verify the SHA-256 of the downloaded archive before extracting or running it",
            flat,
        )
        self.assertIn("authenticated official release asset metadata", flat)
        # It must not pin a guessed version or hash.
        self.assertIn("does not pin a runner version or hash", flat)


if __name__ == "__main__":
    unittest.main()
