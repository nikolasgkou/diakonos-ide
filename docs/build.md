# Build Diakonos on Linux x86-64

The local build is experimental. A fresh installation from this export has
not been verified. Use a disposable user account for first-time testing.
The installer updates the user’s dev channel, launchers and desktop entries.

## Prerequisites

- A systemd user session with cgroup v2 memory and swap controls.
- Bash, Git, curl, GNU coreutils, flock, procps, Python 3.12 or newer,
  Make, and GCC at `/usr/bin/gcc`.
- Network access for upstream Git repositories, build tools, dependencies
  and agent downloads.

The build runs heavy steps in a 12 GiB memory scope with swap disabled.
The guard checks for 5 GiB of available memory and 15 GB free on `/home`
before starting. Allow additional space for sources, caches and artifacts.
The guard can stop a build under resource pressure.

## Build and check

From the repository root, run as your normal user.

```bash
scripts/build.sh all
python3 scripts/verify-install.py dev
~/.local/bin/diakonos-dev
```

The `all` command runs these stages in order.

1. `fetch` shallow-clones IntelliJ Community and Android at
   `idea/262.8665.337` and checks both HEADs against pinned commits.
2. `overlay` links `src/`, registers modules and applies `patches/`.
3. `agents` downloads pinned Claude Code, Codex and dtach assets and builds dtach.
4. `build` verifies Bazelisk 1.29.0 by SHA-256 and runs the upstream Bazel
   build for Linux. Archives appear in `upstream/out/diakonos/artifacts/`.
5. `install` selects the newest archive there and installs it under
   `~/.local/lib/diakonos/`.

For an archive alone, run `scripts/build.sh fetch`, then
`scripts/build.sh overlay` and `scripts/build.sh build`.
Keep `upstream/` dedicated to this script. Existing source edits are
preserved and may affect the build. Move that directory aside for a fresh
checkout. See `~/.local/lib/diakonos-dev/logs/bazel-latest.log` for build output.

## Runtime limits

The installation check inspects packaged files. Verify GUI startup separately.
Agent sessions need provider access and a configured local Incus environment.
`scripts/provision-dev-base.py` assumes an existing Incus project named
`diakonos-m5`, noninteractive sudo access to local Incus and the Ubuntu image
identified in `scripts/dev-base.lock.json`. The default image alias is
`diakonos-dev-base-m5-v2`. Fresh Incus provisioning remains unverified.

Browser support requires a separately installed CloakBrowser executable at
`~/.local/lib/diakonos-browser/current/chrome`. To use another location, set
`DIAKONOS_CLOAK_BINARY` to its absolute path before launching the IDE.
