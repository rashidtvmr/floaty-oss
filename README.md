# SocketStream installers

Rebuilt from source commit [`9e3b35d`](https://github.com/rashidtvmr/floaty-oss/commit/9e3b35d) (main with the verified-integration merge). Files are split to stay under GitHub's per-file size limit.

Download [this branch as a ZIP](https://github.com/rashidtvmr/floaty-oss/archive/refs/heads/installers.zip) or clone it, then run the assembler for your platform; it verifies the SHA-256 before creating the final installer.

## macOS (Apple Silicon, macOS 15+)

```sh
sh assemble.sh macos        # rebuilds SocketStream-0.1.0.pkg
sh assemble.sh macos-zip    # rebuilds the .zip backup instead
```

- **PKG**: double-click `SocketStream-0.1.0.pkg` to install. Unsigned; right-click → Open if Gatekeeper complains.
- **ZIP**: `socket_stream_macos-arm64-20261202.zip` — unzip and move `SocketStream.app` to Applications. Signature-verified and self-tested after extraction.

## Linux x86-64

The Linux archive (20261126, commit `9757fb8`) is current for this build.

```sh
sh assemble.sh linux        # rebuilds socket_stream_linux-x86_64-20261126.tar.gz
```

Extract it, run `./check-dependencies.sh`, then `./socket_stream`. Desktop UI passed GTK startup and speech integration tests in a Debian container; real microphone/screen capture still needs an on-device check.

Windows: no desktop build yet.
