#!/usr/bin/env bash
# Keep upstream sources in separate, managed Git checkouts.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEV="$HOME/.local/lib/diakonos-dev"
CLONE="$ROOT/upstream"
TAG=idea/262.8665.337
BUILD=262.8665.337
IDEA_COMMIT=15645ead6f20019cc2537dbbd43df4eb344423a8
ANDROID_COMMIT=6981f7a1ea6f09d96771149ad28d3c8b4c60e9f3
mkdir -p "$DEV/logs" "$DEV/tmp"
export PYTHONDONTWRITEBYTECODE=1

heavy() {
  local label="$1"; shift
  # The lock is held until systemd-run and all scoped children exit.
  (
    flock -n 9 || { echo 'another diakonos heavy step is running' >&2; exit 1; }
    systemd-run --user --scope --quiet -p MemoryMax=12G -p MemorySwapMax=0 \
      python3 "$ROOT/scripts/guard.py" "$label" -- "$@"
  ) 9>"$DEV/heavy.lock"
}

fetch_source() {
  local repo="$1" path="$2" commit="$3"
  if [[ ! -d "$path/.git" ]]; then
    git clone --depth 1 --branch "$TAG" "https://github.com/JetBrains/$repo.git" "$path"
  fi
  if [[ "$(git -C "$path" rev-parse HEAD)" != "$commit" ]]; then
    echo "$repo: expected $TAG at $commit. Move the upstream directory aside and retry fetch." >&2
    exit 1
  fi
}

fetch_impl() {
  fetch_source intellij-community "$CLONE" "$IDEA_COMMIT"
  fetch_source android "$CLONE/android" "$ANDROID_COMMIT"
}

overlay() {
  mkdir -p "$ROOT/patches"
  [[ -d "$CLONE/.git" ]] || { echo 'run fetch first' >&2; exit 1; }
  [[ ! -e "$CLONE/diakonos" || -L "$CLONE/diakonos" ]] || { echo 'unexpected upstream/diakonos directory' >&2; exit 1; }
  ln -sfn ../src "$CLONE/diakonos"
  python3 - "$CLONE" <<'PY'
from pathlib import Path
import sys
root = Path(sys.argv[1])
exclude = root / '.git/info/exclude'
text = exclude.read_text()
if '/diakonos\n' not in text:
    exclude.write_text(text + '\n/diakonos\n')
path = root / '.idea/modules.xml'
text = path.read_text()
for area, part in [('product', 'customization'), ('product', 'build'), ('modules', 'supervisor'), ('modules', 'agents')]:
    module = f'intellij.diakonos.{part}'
    file = f'diakonos/{area}/{part}/{module}.iml'
    entry = f'      <module fileurl="file://$PROJECT_DIR$/{file}" filepath="$PROJECT_DIR$/{file}" />\n'
    if entry not in text:
        text = text.replace('    </modules>', entry + '    </modules>', 1)
path.write_text(text)
PY
  local patch
  for patch in "$ROOT"/patches/*.patch; do
    [[ -e "$patch" ]] || continue
    if ! git -C "$CLONE" apply --reverse --check "$patch" 2>/dev/null; then
      git -C "$CLONE" apply "$patch"
    fi
  done
}

bazel_binary() {
  local version=1.29.0
  local sha=5a408715e932c0250d28bd84555f12edbf70117de42f9181691c736eacc4a992
  local path="$DEV/tools/bazelisk-$version-linux-amd64"
  if [[ ! -x "$path" ]]; then
    mkdir -p "$DEV/tools" || return 1
    curl -fL --retry 2 "https://github.com/bazelbuild/bazelisk/releases/download/v$version/bazelisk-linux-amd64" -o "$path.tmp" || return 1
    printf '%s  %s\n' "$sha" "$path.tmp" | sha256sum --check --status || {
      echo 'Bazelisk download failed SHA-256 verification' >&2
      return 1
    }
    chmod +x "$path.tmp" && mv "$path.tmp" "$path" || return 1
  fi
  printf '%s  %s\n' "$sha" "$path" | sha256sum --check --status || {
    echo "Bazelisk SHA-256 mismatch at $path" >&2
    return 1
  }
  printf '%s\n' "$path"
}

build_impl() {
  local bazel cache
  bazel="$(bazel_binary)"
  [[ -x "$bazel" ]] || { echo "missing Bazel/Bazelisk binary: $bazel" >&2; exit 1; }
  cache="$DEV/disk-cache"
  mkdir -p "$cache"
  cd "$CLONE"
  local command=("$bazel" --batch --host_jvm_args="-Xmx$DIAKONOS_HEAP" \
    --host_jvm_args="-Djava.io.tmpdir=$TMPDIR" --output_user_root="$DEV/bazel" \
    run //diakonos/product/build:diakonos_build_target \
    --disk_cache="$cache" --experimental_disk_cache_gc_max_size=8G \
    --jobs="$DIAKONOS_JOBS" --local_resources="memory=$DIAKONOS_RAM_MB" \
    --local_resources="cpu=$DIAKONOS_JOBS" --worker_max_instances="$DIAKONOS_WORKERS" \
    --worker_max_multiplex_instances="JvmCompile=$DIAKONOS_WORKERS" \
    --experimental_total_worker_memory_limit_mb=4096 --experimental_worker_metrics_poll_interval=2s \
    --repository_cache="$DEV/repository-cache" -- \
    "--jvm_flag=-Djava.io.tmpdir=$TMPDIR" "--jvm_flag=-Dbuild.number=$BUILD" \
    --jvm_flag=-Dintellij.build.target.os=linux --jvm_flag=-Dintellij.build.dev.mode=true)
  "${command[@]}" 2>&1 | tee "$DEV/logs/bazel-latest.log"
}

install_impl() {
  local archive
  archive="$(find "$CLONE/out/diakonos/artifacts" -maxdepth 1 -name '*.tar.gz' -type f -printf '%T@ %p\n' | sort -nr | head -1 | cut -d' ' -f2-)"
  [[ -n "$archive" ]] || { echo 'no built Linux archive; run build first' >&2; exit 1; }
  python3 "$ROOT/scripts/channels.py" install "$archive"
}

generate_impl() {
  git -C "$CLONE" diff --quiet -- build/bazel-generated-file-list.txt || {
    echo 'generated-file inventory has unrelated changes; refusing to overwrite' >&2; exit 1;
  }
  trap 'git -C "$CLONE" restore -- build/bazel-generated-file-list.txt' EXIT
  cd "$CLONE"
  "$(bazel_binary)" --batch --host_jvm_args="-Xmx$DIAKONOS_HEAP" \
    --host_jvm_args="-Djava.io.tmpdir=$TMPDIR" --output_user_root="$DEV/bazel" \
    run @jps_to_bazel//:jps-to-bazel --disk_cache="$DEV/disk-cache" \
    --experimental_disk_cache_gc_max_size=8G --repository_cache="$DEV/repository-cache" \
    --jobs="$DIAKONOS_JOBS" --worker_max_instances=1 --worker_max_multiplex_instances=1 \
    --experimental_total_worker_memory_limit_mb=4096 --local_resources="memory=$DIAKONOS_RAM_MB" \
    -- --workspace_directory="$CLONE" --run_without_ultimate_root=true
}

case "${1:-all}" in
  fetch) heavy fetch "$0" _fetch ;;
  overlay) overlay ;;
  build) heavy build "$0" _build ;;
  install) heavy install "$0" _install ;;
  agents) heavy agents python3 "$ROOT/scripts/install-agents.py" ;;
  generate) heavy generate "$0" _generate ;;
  promote) python3 "$ROOT/scripts/channels.py" promote ;;
  rollback) python3 "$ROOT/scripts/channels.py" rollback "${2:-}" ;;
  migrate) python3 "$ROOT/scripts/channels.py" migrate ;;
  all) "$0" fetch; overlay; "$0" agents; "$0" build; "$0" install ;;
  _fetch) fetch_impl ;;
  _build) build_impl ;;
  _install) install_impl ;;
  _generate) generate_impl ;;
  *) echo "usage: $0 [fetch|overlay|agents|generate|build|install|promote|rollback stable|rollback dev|migrate|all]" >&2; exit 2 ;;
esac
