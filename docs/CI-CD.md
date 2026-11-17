# CI/CD

This document describes the continuous integration and release pipeline for
SocketStream: what runs where, the security model, the required repository
settings, and the exact steps to stand up the two self-hosted release runners.

Everything in this document is **preparation**. Registering the runners and
enabling releases is a separate, human-confirmed step; see
[Runner setup](#runner-setup) and the
[read-only runner inventory](#runner-inventory-read-only-unverified).

## Current authorization status

- The owner has confirmed that this repository (`rashidtvmr/floaty-oss`) is
  **private**. The public-repository warning below is therefore conditional on
  visibility ever changing; it does not apply today.
- No authenticated GitHub session has been used, so the repository settings and
  permissions in
  [Required repository settings](#required-repository-settings-owner-action)
  remain **unverified**.
- Runner registration and release enablement are **deferred by the owner** and
  have **not** been performed. The owner does not want any GitHub login or setup
  done now. Implementing and reviewing this pipeline is preparation only; it is
  **not** an implicit approval to deploy, activate runners, or publish a
  release. No workflow execution or real release has been verified here.

## Architecture at a glance

| Concern | Runner | Trigger | Purpose |
| --- | --- | --- | --- |
| Trusted gates | GitHub-hosted (`ubuntu-latest`, `macos-latest`) | every `push`, every `pull_request` | Rust fmt/clippy/test, Python unit + acceptance, macOS Swift syntax, headless GTK checks (startup, features, global shortcuts) |
| Release builds | Self-hosted macOS arm64 and Linux x86_64 | version tag `v*`, or authorized `workflow_dispatch` | Build and validate the two platform bundles |
| Publish | GitHub-hosted (`ubuntu-latest`) | after **both** release builds pass | Verify checksums and the tag commit, generate notes, publish atomically via a draft |
| Runner diagnostics | Self-hosted (manual, `release` environment) | `workflow_dispatch` only | Read-only tool/architecture preflight |

| Platform | Architecture | Runner labels | Bundle |
| --- | --- | --- | --- |
| macOS | arm64 (Apple Silicon) | `self-hosted, macOS, ARM64, socketstream` | `SocketStream.app` → `socket_stream-<version>-macos-arm64.zip` |
| Linux | x86_64 | `self-hosted, Linux, X64, socketstream` | portable archive → `socket_stream-<version>-linux-x86_64.tar.gz` |

Only these two combinations are built and validated. They are the architectures
that the native Moonshine runtime (`scripts/build-moonshine.py`) supports on the
available hosts: Moonshine's pinned macOS wheel requires macOS 15+ Apple
Silicon, and the Linux archive needs a **native** Linux Moonshine build for the
matching machine (`PLATFORM.json`). Do not manufacture a bundle for an
architecture that was not built and tested on that architecture.

### Adding another architecture later

The pipeline is intentionally a matrix of concrete, verified hosts rather than a
guess. To add, for example, Linux arm64 or macOS x86_64:

1. Register a runner on a host of that architecture with a distinct label
   (for example `socketstream-linux-arm64`).
2. Add a build job with that runner label and pass the matching `--arch` to
   `scripts/ci-verify-bundle.sh`.
3. Build the native Moonshine runtime on that host so `PLATFORM.json` matches.
4. Add the new artifact to the expected list in
   `scripts/ci-verify-release-assets.sh` and to the publish step.

Until a host genuinely exists, the workflow must not claim support for it.

## Workflows

### `.github/workflows/ci.yml` — trusted gates on every push and PR

Runs entirely on GitHub-hosted runners. Jobs:

- **rust** (`ubuntu-latest`, `macos-latest`): `cargo fmt --all -- --check`,
  `cargo clippy --workspace --all-targets -- -D warnings`,
  `cargo test --workspace`.
- **python** (`ubuntu-latest`): builds the current CLI, then runs the Python
  unit suite and the acceptance suite via `scripts/ci-run-python-tests.sh --all`.
- **macos-swift** (`macos-latest`): `swiftc -typecheck` for the native helpers.
- **linux-gtk-smoke** (`ubuntu-latest`): installs GTK/Xvfb/`xdotool`/`xprop` and
  runs `scripts/ci-gtk-smoke.sh`, which builds the current CLI and then runs
  three layers on an isolated Xvfb display: a startup smoke (the window must
  stay open), the real GTK feature checks in `tests/gtk_workspace_checks.py`
  (conversation feed, pinning, history, copy, appearance, provider dialogs, and
  the native-CLI loopback), and the global-shortcut checks in
  `tests/gtk_global_shortcut_checks.py` (controller wiring plus real X11
  `XGrabKey` passive grabs). The session is forced to X11 with the Wayland
  display cleared, so no shortcut is ever registered on a user's desktop.

Concurrency cancels superseded branch/PR runs but never a run for a release tag.
Default permissions are `contents: read`.

### `.github/workflows/release.yml` — validated release on version tags

Triggers: `push` of a tag matching `v[0-9]*`, or `workflow_dispatch` with an
existing tag. It never triggers on `pull_request`.

Jobs:

1. **guard** (hosted): resolves the tag, enforces anchored strict semver
   (`v1.2.3`, `v1.2.3-rc1`, `v1.2.3+build`), rejects any tag containing
   non-printable or shell-special characters, and reports whether the tag is a
   prerelease.
2. **build-macos-arm64** (self-hosted, `environment: release`, `contents: read`):
   scoped clean → runner preflight (`--strict`) → Rust gates → Python unit +
   acceptance → `scripts/build-macos-app.sh --no-install --release` → zip →
   `scripts/ci-verify-bundle.sh macos ...` → upload artifacts.
3. **build-linux-x86_64** (self-hosted, `environment: release`, `contents: read`):
   scoped clean → runner preflight (`--strict`) → Rust gates → Python unit +
   acceptance → headless GTK checks → native Moonshine build → 
   `scripts/build-linux-release.sh x86_64` → versioned copy →
   `scripts/ci-verify-bundle.sh linux ...` → upload artifacts.
4. **publish** (hosted, `environment: release`, `contents: write`): downloads
   both platforms' artifacts, resolves the commit the tag points at
   (`git rev-parse "$TAG^{commit}"`), runs `scripts/ci-verify-release-assets.sh`
   (fail-closed: exact asset set, checksums, and every manifest's
   `source_commit` must equal that tag commit), generates notes with
   `scripts/release-notes.py`, and then publishes **atomically**:
   1. create an **empty draft** release (`gh release create --draft
      --verify-tag`), then write an ownership marker;
   2. upload the explicit verified asset list to the draft;
   3. confirm the draft contains exactly the expected assets;
   4. publish the draft (`gh release edit --draft=false`), marking a prerelease
      tag with `--prerelease --latest=false` so it is never the latest stable
      release.

   It refuses to overwrite an existing release. A cleanup step runs on **any**
   non-successful outcome, including **cancellation** (an `always()` step, not
   only `failure()`), so a cancelled run cannot leave an orphan draft. It is a
   no-op unless this run's own ownership marker exists, and before deleting it
   queries the release and deletes **only** if it is still a draft. A failure in
   a step *after* a successful publish therefore cannot delete the now-public
   release; an existing release or another run's draft is never touched.

`publish` `needs` both build jobs, so a partial release is never presented as
complete; and because assets are uploaded to a draft, a failure mid-upload
leaves a hidden draft rather than a visible partial release.

### `.github/workflows/runner-diagnostics.yml` — manual, read-only

`workflow_dispatch` only. A hosted `guard` job refuses any ref other than the
repository default branch, and **both self-hosted jobs use the `release`
environment**, so a required reviewer must approve the run before any
self-hosted host is touched. `scripts/ci-runner-diagnostics.sh` then reports
tooling and architecture. It installs nothing, registers nothing and reads no
secrets.

**The default-branch guard is defense-in-depth, not a security boundary.** A
`workflow_dispatch` can only be started by a user with write access, and the
guard blocks accidental dispatch from a feature branch. It **cannot** protect
against a maintainer who dispatches a branch whose workflow file has itself been
modified, because that modified file *is* the guard. The controls that actually
protect the runners are the `release` environment's required reviewers, the
repository-level runner scope, protected branches and tags, and maintainer
discipline. See
[Repository-level runners](#repository-level-runners).

## Security model

The release runners are self-hosted, so the following rules are enforced by the
workflow files and by tests in `tests/test_release_pipeline.py`. The owner has
confirmed this repository is **private**, and these rules are kept in force for
a private repository; they would still hold if visibility ever changed (see
[Runner inventory](#runner-inventory-read-only-unverified)):

- **No untrusted code on self-hosted runners.** `release.yml` and
  `runner-diagnostics.yml` have no `pull_request` or `pull_request_target`
  trigger. No `pull_request`-triggered workflow references a self-hosted label.
- **Fork pull requests never reach a private machine.** CI for `push` and
  `pull_request` runs only on GitHub-hosted runners.
- **Manual authorization.** Both self-hosted release jobs and the publisher use
  the `release` environment, which must be configured with required reviewers.
  Tag pushes are additionally protected by a `v*` tag ruleset.
- **Least privilege.** Builders have `contents: read`. Only the hosted
  publisher has `contents: write`, and it is the only job that receives
  `GITHUB_TOKEN` in its environment.
- **No persisted credentials.** Every `actions/checkout` uses
  `persist-credentials: false`, so no token is written into `.git/config` on a
  self-hosted machine.
- **Pinned actions.** Every third-party action is pinned to a verified 40-char
  commit SHA (no floating tags, no guessed SHAs).
- **No CI-time `sudo` on self-hosted hosts.** Required tooling is installed once
  by the operator; `ci-runner-diagnostics.sh --strict` fails the release job if
  something is missing.
- **Scoped cleanup.** `scripts/ci-clean-build-outputs.sh` removes only the
  outputs this pipeline creates. It never clears `dist/` or `target/` wholesale,
  so user builds and other agents' artifacts survive.
- **No automatic agents.** CI runs tests and builds only. It never launches an
  AI agent or the agent runner.
- **Fail closed.** A missing bundle, missing native helper, architecture
  mismatch, missing release asset, unexpected extra asset, checksum mismatch, or
  a manifest whose `source_commit` differs from the commit the tag resolves to
  aborts the run.
- **Atomic publish.** Assets are uploaded to a draft release and only made
  public after the upload is confirmed complete. A failure or cancellation
  leaves a hidden draft that only this run will delete, and only while it is
  still a draft; a visible partial release cannot occur, and an existing release
  or another run's draft is never deleted.
- **Tag integrity.** The publisher resolves the commit from the tag
  (`git rev-parse "$TAG^{commit}"`), never `HEAD`, and refuses to publish unless
  every platform manifest records that exact commit.
- **Prerelease honesty.** A semver prerelease tag (`v1.2.3-rc1`) is published
  with `--prerelease --latest=false`, so it is never presented as the latest
  stable release.
- **No secrets in logs.** Build scripts are not passed credentials; the release
  notes contain only public metadata and checksums.

### Required repository settings (owner action)

These settings are the primary control that keeps fork code off the self-hosted
runners. They cannot be set from a workflow file. The owner has confirmed this
repository is private, but the settings themselves have **not** been verified
(no authenticated GitHub session has been used). Apply them regardless, and do
not disable the fork-PR or environment protections while the repository is
private or if its visibility ever changes.

1. **Actions → General → Fork pull request workflows**: require approval for
   **all** outside collaborators. This is the setting that keeps an untrusted
   fork PR from scheduling work on the self-hosted machines.
2. **Actions → General → Workflow permissions**: read-only by default.
3. **Environments**: create `release` with required reviewers, restricted to
   protected branches/tags. It gates both self-hosted release jobs, the
   publisher, and both self-hosted diagnostics jobs.
4. **Rulesets**: protect `v*` tags so only maintainers can create release tags,
   and protect the default branch so workflow changes need review.
5. Confirm the self-hosted runners are repository-scoped and not shared with any
   other repository.

### Repository-level runners

`rashidtvmr/floaty-oss` is owned by a **personal user account**, not an
organization. Organization-level runner groups and organization runner
allowlists **do not exist** for this repository and are **not** part of this
design; do not promise or rely on organization-group isolation.

Register the two runners **at the repository level** (Settings → Actions →
Runners → New self-hosted runner, which is repository-scoped for a personal
account):

- Keep both runners attached to `rashidtvmr/floaty-oss` only. Do not add a
  runner to any other repository and do not share the host.
- Register them with the `socketstream` custom label. The release workflow
  selects them by that label plus the OS/architecture labels.
- GitHub recommends **against** self-hosted runners on public repositories. The
  owner has confirmed this repository is private, so that warning is not
  currently triggered; **if its visibility ever changes to public**, the risk is
  real: a fork pull request can propose workflow changes that request a private
  label (see [Runner inventory](#runner-inventory-read-only-unverified)). The
  controls that mitigate this here are the repository fork-PR approval setting
  above, the `release` environment's required reviewers, and the fact that no
  `pull_request`-triggered workflow references a self-hosted label. Keep the
  fork-PR approval and the environment reviewers even if the repository is (or
  becomes) private: do not turn the protections off.
- Never attach a self-hosted runner to a repository that accepts untrusted
  contributions without the fork-PR approval setting above.

### Maintainer risk

The remaining trust boundary is the maintainer. Anyone who can merge a workflow
change to the default branch, push a `v*` tag, dispatch a workflow, or approve
the `release` environment can run code on the self-hosted machines. This is a
residual **trusted-workflow** risk: a maintainer who merges a workflow change is
trusted to have reviewed it, and no workflow YAML can remove that trust.
Mitigations:

- Protect `v*` tags and the default branch with rulesets; require review.
- Require reviewers on the `release` environment.
- Keep the runners on dedicated hosts with a dedicated unprivileged user and a
  dedicated work directory, never the interactive desktop, and give that user no
  interactive secrets (no personal tokens, no unlocked keychain, no logged-in
  desktop session).
- Because the repository belongs to a personal account, there is no
  organization runner group to isolate it. Repository-level runner scoping plus
  the fork-PR approval setting are the only runner-scope controls available;
  do not describe them as organization-group isolation.
- Review any change that adds a `pull_request` trigger to a workflow containing
  a self-hosted label; `tests/test_release_pipeline.py` fails such a change.

## Release process

1. Ensure `main` is green and the version is decided (for example `v0.1.0`).
2. Create and push the tag: `git tag v0.1.0 && git push origin v0.1.0`.
   (Alternatively, run the **Release** workflow manually with the existing tag.)
3. Approve the `release` environment when prompted (build macOS, build Linux,
   then publish).
4. Both builds must pass. The publisher then:
   - resolves the commit the tag points at and re-verifies every checksum, both
     manifests, and that each manifest's `source_commit` equals that commit,
   - merges the manifests into `release-manifest.json`,
   - writes `SHA256SUMS`,
   - generates `release-notes.md`,
   - creates an **empty draft** release, uploads the two bundles, both
     `.sha256` sidecars, `SHA256SUMS` and `release-manifest.json`, confirms the
     upload is complete, and only then publishes the draft (as a prerelease if
     the tag is one).

### Release assets

```
socket_stream-<version>-macos-arm64.zip
socket_stream-<version>-macos-arm64.zip.sha256
socket_stream-<version>-linux-x86_64.tar.gz
socket_stream-<version>-linux-x86_64.tar.gz.sha256
SHA256SUMS
release-manifest.json
release-notes.md   (release body, not an uploaded asset)
```

Asset names always carry the version and architecture. Assets are never
overwritten: a second run for an existing tag fails.

### Signing and platform support (honest status)

- macOS bundles are **developer builds**. Without an Apple Developer ID and
  notarization secrets they are signed ad-hoc or with a local identity, and are
  **not notarized**. Gatekeeper may require an explicit open the first time.
  The manifest records the actual signing status.
- Linux bundles are portable archives with no platform code signing; verify the
  SHA-256 before running.
- Only the listed architectures are built and validated. Other platforms and
  architectures are **not** supported by these artifacts.

### Release notes

`scripts/release-notes.py` prefers GitHub's own generated notes (via the
`releases/generate-notes` API, the same source as `gh release create
--generate-notes`), falls back to the local git log when offline or when `gh` is
unavailable, and adds curated sections when those files exist:

- `RELEASE-HIGHLIGHTS.md` → a **Highlights** section with the `## <version>`
  body (curated features the user should notice).
- `CHANGELOG.md` → a **Changelog** section with the `## <version>` body.

Both are auto-detected; a maintainer adds the file and the notes pick it up
without a workflow change. The notes always include the source commit, the
artifact/checksum table and the signing/platform-support statement above.

## Runner setup

`scripts/ci-runner-setup.sh` prints the exact per-host commands (it does not run
them). The essentials:

**macOS arm64** (`socketstream-macos-arm64`)

- Dedicated unprivileged user, runner under `~/actions-runner`, work dir
  `~/actions-runner/_work`.
- `./config.sh --url https://github.com/rashidtvmr/floaty-oss --token <TOKEN>
  --name socketstream-macos-arm64 --labels socketstream --unattended`
- Tooling: Xcode command line tools, rustup + stable (rustfmt, clippy),
  `python3.12`, `python3` with PyYAML (the unit suite imports it), `git`.

**Linux x86_64** (`socketstream-linux-x86_64`)

- Dedicated user, runner under `~/actions-runner`.
- `./config.sh --url https://github.com/rashidtvmr/floaty-oss --token <TOKEN>
  --name socketstream-linux-x86_64 --labels socketstream --unattended`
- Tooling: rustup + stable (rustfmt, clippy, `x86_64-unknown-linux-musl`),
  `cargo-zigbuild` + `zig`, `python3.12` (required by name: the release job runs
  `python3.12 scripts/build-moonshine.py`), `python3` with PyYAML (the unit suite
  imports it), `python3` with `python3-gi` and
  `gir1.2-gtk-3.0`, `xvfb` + `xauth`, `xdotool` + `xprop` (GTK feature and
  global-shortcut checks), `shasum` (`libdigest-sha-perl`), `file`, `tar`,
  `git`.

The self-hosted builders do **not** call `gh`: the only pipeline step that uses
it is the hosted publisher, and GitHub-hosted runners ship `gh` preinstalled.
The preflight (`ci-runner-diagnostics.sh --strict`) therefore does not require
it. The operator's guided setup on macOS does use an **authenticated** `gh` to
verify the repository settings (visibility is already owner-confirmed private)
and to read the official runner release asset metadata (see
[Installing the runner](#installing-the-runner-print-only)).

The registration token is created in the GitHub UI (Settings → Actions →
Runners → New self-hosted runner) and passed in by the operator. It is never
read from, or written to, a file by any script in this repository.

Verify each host with:

```sh
./scripts/ci-runner-diagnostics.sh --platform macos --strict   # or --platform linux
```

### Runner inventory (read-only, unverified)

The following was observed read-only from the development Mac and is recorded so
the gap is explicit. Nothing was registered, installed, authenticated or
changed.

- **Repository visibility: owner-confirmed private.** The git remote is still
  `git@github.com:rashidtvmr/floaty-oss.git`. An **unauthenticated** GitHub API
  and HTML request for that repository returns 404, which on its own could mean
  private or renamed — but the **owner has now confirmed it is private**. This
  has **not** been re-checked with an authenticated GitHub session, so the
  repository settings in
  [Required repository settings](#required-repository-settings-owner-action)
  remain **unverified**: no GitHub login or permission check has been performed.
- **`gh` authentication.** On the Linux host `gh` is installed but **not
  authenticated**. On the macOS host `gh` is **not installed**. Neither host has
  the dedicated unprivileged `socketstream-ci` account, and each host needs its
  own toolchain setup under that account.
- **Runner activation is deferred by the owner.** Registration is **not done**:
  there has been no GitHub login, no runner install and no release enablement.
  The owner explicitly deferred all of this and does not want login or setup
  performed now. If it is ever authorized, registration is a guided,
  review-first step the owner performs; it is never performed by an agent.

Each host needs its **own** copies of the strict tooling (a shared toolchain is
not enough):

- **Linux x86_64**: `rustup` + stable toolchain, `python3.12`, `zig`,
  `cargo-zigbuild`, plus the GTK/Xvfb/input tooling listed above.
- **macOS arm64**: `rustup` + stable toolchain, `python3.12`, PyYAML for
  `python3`, and an **authenticated** `gh` for the owner's setup and
  verification steps.

### Installing the runner (print-only)

`scripts/ci-runner-setup.sh` only prints commands; it never downloads, verifies
or runs an installer. When the owner does install the runner:

- Download it only from the **official** GitHub "Actions runner" release, and
  read the version and its published SHA-256 from the **authenticated official
  release asset metadata** at install time.
- **Verify the SHA-256 of the downloaded archive before extracting or running
  it.** This document deliberately does not pin a runner version or hash: a
  guessed URL, version or checksum is worse than none, so obtain them from the
  official source and verify before execution.
- Install it as a service under the dedicated unprivileged user, never as the
  interactive desktop user, and never with `sudo` at CI time.

## Running the gates locally

```sh
# Rust
cargo fmt --all -- --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace

# Python unit + acceptance (builds the current CLI first)
# Requires PyYAML importable by the interpreter; the script fails closed if not.
./scripts/ci-run-python-tests.sh --all

# Headless GTK checks (Linux: needs xvfb-run, xdotool, xprop, python3-gi)
./scripts/ci-gtk-smoke.sh

# Pipeline contract and helper-script tests
python3 -m unittest tests.test_release_pipeline -v
```

## Verification status

What has been verified locally on this Mac:

- All workflow files parse as YAML and satisfy the security contract asserted in
  `tests/test_release_pipeline.py` (78 tests).
- The release guard's tag validation is executed for real against good,
  malformed, prerelease, build-metadata and newline/injection tags.
- `scripts/ci-verify-bundle.sh` accepts a well-formed macOS and Linux bundle,
  writes the checksum sidecar and manifest, and fails closed on a missing
  component, an architecture mismatch, an absolute or `..` tar member, a
  lookalike path, and a symlink masquerading as a required file (synthetic
  fixtures).
- `scripts/ci-verify-release-assets.sh` passes for a complete two-platform asset
  set and fails closed on a missing asset, an unexpected extra asset, an
  unexpected hidden (dot) asset, a tampered artifact, disagreeing source
  commits, and a manifest that does not match the commit the tag resolves to.
- The publisher's draft cleanup is executed against a mock `gh`: it is a no-op
  without this run's ownership marker, deletes a draft this run created, and
  refuses to delete a release that is already published or has disappeared.
- `scripts/ci-run-python-tests.sh` fails closed when PyYAML is not importable by
  the interpreter that runs the unit suite, and its syntax gate passes paths
  null-delimited.
- `scripts/ci-gtk-smoke.sh` clears `SOCKET_STREAM_GTK_UINPUT_FD` before any GTK
  subprocess, so an inherited environment cannot reach a physical input device.
- `scripts/release-notes.py` produces complete offline notes and extracts a
  curated highlights and changelog section.
- `scripts/ci-clean-build-outputs.sh` removes only pipeline outputs and leaves
  unrelated user builds and `target/debug` intact.
- `scripts/ci-runner-diagnostics.sh` reports tooling and architecture and exits
  non-zero under `--strict` when something is missing.
- `scripts/ci-runner-setup.sh` prints the per-host preparation steps only: it
  downloads, installs, registers and authenticates nothing, and pins no guessed
  runner version or checksum.

What is **not** verified here and must be confirmed after registration and push:

- The **authenticated** repository settings and permissions (fork-PR approval,
  workflow permissions, `release` environment reviewers, rulesets, runner
  scope): visibility is owner-confirmed private, but no authenticated GitHub
  session has been used to verify any of these settings. See
  [Runner inventory](#runner-inventory-read-only-unverified).
- Actual execution of these workflows on GitHub-hosted and self-hosted runners.
- A real end-to-end release for a `v*` tag (build, checksum, draft, publish).
- Runner registration, the `release` environment, fork-PR approval and tag
  protection settings.
- The GTK feature and global-shortcut checks have not run on a real Linux host
  with the full GTK/Xvfb/`xdotool` toolchain: the runner script is
  contract-tested here, but the checks themselves are unverified on this arm64
  macOS machine.
- The Wayland `org.freedesktop.portal.GlobalShortcuts` path is not exercised by
  the GTK checks; only the X11 path is.
- Real macOS signing/notarization (no Developer ID or notarization secrets are
  used; bundles are ad-hoc/local-identity developer builds).

## Risk notes

- **Fork PRs and self-hosted runners.** The repository is owner-confirmed
  private, so this risk is currently low; **if it ever became public**, GitHub
  would run a fork PR's workflow file, so a malicious PR could request a private
  runner label (see
  [Runner inventory](#runner-inventory-read-only-unverified)). The mandatory
  mitigations are the repository fork-PR approval setting, the `release`
  environment's required reviewers, and the fact that no PR-triggered workflow
  in this repository references a self-hosted label. Keep these while the
  repository is private and if it ever becomes public. Review any future change
  that adds a `pull_request` trigger to a workflow containing `self-hosted`.
- **`clean: false` on self-hosted checkouts.** Self-hosted checkouts do not
  `git clean` the work directory, to avoid deleting user files. This relies on
  the runner work directory being dedicated. If a runner is ever shared, revisit
  this and the scoped-clean script.
- **Moonshine build needs network.** `scripts/build-moonshine.py` downloads
  pinned wheels and the English model at build time. A runner without network
  access cannot build the Linux bundle; the job fails closed rather than
  shipping a bundle without the native helper.
- **Heavy gates on self-hosted hosts.** The release jobs run the full Rust and
  Python suites on the runner. This is intentional (the exact tag is validated)
  but makes a release slower; it does not affect per-push CI.
- **No notarization.** Without Apple secrets, macOS bundles cannot be notarized.
  This is stated in every release's notes rather than implied away.
- **GTK feature checks are X11-only.** The CI GTK checks force an isolated X11
  session under Xvfb. They exercise the real GTK controller and real `XGrabKey`
  grabs, but they do **not** exercise the Wayland
  `org.freedesktop.portal.GlobalShortcuts` path, which needs a live compositor
  with the portal and remains unverified.
- **Draft cleanup is marker-based and draft-only.** The publisher deletes a
  failed or cancelled run's draft only when its own ownership marker exists, and
  only after confirming the release is still a draft (`gh release view --json
  isDraft`). A step failure after a successful publish leaves the public release
  untouched. If `gh release create --draft` itself were to create a draft and
  then fail before the marker is written, that draft would be left for a
  maintainer to remove; it is never auto-deleted, because deleting an unknown
  draft could destroy another run's work.
