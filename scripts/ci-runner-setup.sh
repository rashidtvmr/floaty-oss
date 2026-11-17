#!/bin/sh
# PREPARATION ONLY.
#
# Prints the exact per-host steps to stand up a dedicated GitHub Actions
# self-hosted runner for SocketStream releases. It does NOT download, install,
# register, start or authenticate anything, and it never reads or writes a
# GitHub token. A human copies and runs the printed commands, then confirms the
# runner appears online before the release workflow is enabled.
#
# The registration token is created in the GitHub UI (Settings -> Actions ->
# Runners -> New self-hosted runner) and passed in by the operator. Do not paste
# it into a file, log or shell history.
set -eu

cat <<'EOF'
========================================================================
SocketStream self-hosted release runners (preparation only)
========================================================================

Two dedicated runners are expected:

  * macOS arm64   labels: self-hosted, macOS, ARM64, socketstream
  * Linux x86_64  labels: self-hosted, Linux, X64, socketstream

Each runner must be a dedicated user/work directory on a machine that is NOT
the interactive desktop you use for everyday work. The release workflow runs
only on version tags and manual dispatches behind the `release` environment,
but a dedicated host keeps build outputs away from user files.

------------------------------------------------------------------------
1. GitHub UI (once per machine)
------------------------------------------------------------------------
  Repository -> Settings -> Actions -> Runners -> New self-hosted runner
  Choose the matching OS/architecture, then copy the registration token shown.
  Keep the token out of files, shell history and logs.

------------------------------------------------------------------------
2. macOS arm64 host
------------------------------------------------------------------------
  # Create a dedicated unprivileged user, then log in as it.
  # Install the runner under ~/actions-runner (never under the repo worktree).
  mkdir -p ~/actions-runner && cd ~/actions-runner
  # Download the runner archive ONLY from the official GitHub "Actions runner"
  # release for osx-arm64 (the URL is shown in the UI). Read its version and its
  # published SHA-256 from the authenticated official release asset metadata, then
  # verify BEFORE extracting or running anything:
  #   shasum -a 256 -c <(echo "<OFFICIAL_SHA256>  <ARCHIVE_NAME>")
  # This script deliberately does not pin a version or hash: a guessed value is
  # worse than none. Never run an unverified archive.
  tar xzf actions-runner-osx-arm64-*.tar.gz
  ./config.sh --url https://github.com/rashidtvmr/floaty-oss \
              --token <REGISTRATION_TOKEN_FROM_GITHUB_UI> \
              --name socketstream-macos-arm64 \
              --labels socketstream \
              --work ~/actions-runner/_work \
              --unattended
  # Run in the foreground, or install as a launchd service:
  ./run.sh        # or: ./svc.sh install && ./svc.sh start

  CI tooling (checked by --strict; install once as the runner user, no CI-time sudo):
    - Xcode command line tools (swiftc, codesign, plutil, ditto, shasum)
    - rustup + stable toolchain with rustfmt and clippy
    - python3.12 (Moonshine build) and python3 with PyYAML (the unit suite)
    - git
  Operator tooling (NOT checked by CI; used for setup and verification):
    - an authenticated `gh` (confirm repository visibility, read the official
      runner release asset metadata)
  Verify with: ./scripts/ci-runner-diagnostics.sh --platform macos --strict

------------------------------------------------------------------------
3. Linux x86_64 host
------------------------------------------------------------------------
  mkdir -p ~/actions-runner && cd ~/actions-runner
  # Download the runner archive ONLY from the official GitHub "Actions runner"
  # release for linux-x64 (the URL is shown in the UI). Read its version and its
  # published SHA-256 from the authenticated official release asset metadata, then
  # verify BEFORE extracting or running anything:
  #   sha256sum -c <(echo "<OFFICIAL_SHA256>  <ARCHIVE_NAME>")
  # This script deliberately does not pin a version or hash: a guessed value is
  # worse than none. Never run an unverified archive.
  tar xzf actions-runner-linux-x64-*.tar.gz
  ./config.sh --url https://github.com/rashidtvmr/floaty-oss \
              --token <REGISTRATION_TOKEN_FROM_GITHUB_UI> \
              --name socketstream-linux-x86_64 \
              --labels socketstream \
              --work ~/actions-runner/_work \
              --unattended
  # Run in the foreground, or install as a systemd service:
  ./run.sh        # or: ./svc.sh install && ./svc.sh start

  CI tooling (checked by --strict; install once as the runner user, no CI-time sudo):
    - rustup + stable toolchain with rustfmt, clippy and the
      x86_64-unknown-linux-musl target
    - cargo-zigbuild and zig (cargo install cargo-zigbuild)
    - python3.12 (Moonshine build), python3 with PyYAML (the unit suite),
      python3-gi + gir1.2-gtk-3.0
    - xvfb and xauth (headless GTK smoke)
    - libdigest-sha-perl (provides shasum), file, tar, git
  Operator tooling (NOT checked by CI): an authenticated `gh` for setup and
  verification
  Verify with: ./scripts/ci-runner-diagnostics.sh --platform linux --strict

------------------------------------------------------------------------
4. Repository settings (owner action, once)
------------------------------------------------------------------------
  * Actions -> General -> Fork pull request workflows:
      require approval for ALL outside collaborators.
  * Actions -> General -> Workflow permissions: read-only by default.
  * Environments -> create `release` with required reviewers, and restrict it
    to protected branches/tags. Both release build jobs and the publisher use
    it, so a self-hosted job cannot start without human approval.
  * Tags: protect `v*` (Rulesets) so only maintainers can create release tags.
  * Confirm the self-hosted runners are repository-scoped and NOT shared with
    any other repository.

------------------------------------------------------------------------
5. Confirmation checklist (after setup, before enabling releases)
------------------------------------------------------------------------
  [ ] Both runners show Idle in Settings -> Actions -> Runners.
  [ ] `ci-runner-diagnostics.sh --strict` passes on each host.
  [ ] The `release` environment exists with required reviewers.
  [ ] Fork PR approval and tag protection are configured.
  [ ] A `workflow_dispatch` run of "Runner diagnostics" succeeds on each host.
EOF
