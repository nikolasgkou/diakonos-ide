#!/usr/bin/env python3
"""Immutable installations, atomic channel pointers, and conservative retention."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

CHANNELS = ("stable", "dev")
M1_DATA = ("config", "system", "log", "plugins", "desktop-cache", "runtime-tmp")


def atomic_file(path, text, mode=0o644):
    """Do not rewrite unchanged control files or user-editable channel VM options."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.read_text() == text and path.stat().st_mode & 0o777 == mode:
        return
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        with temp.open("x") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        temp.chmod(mode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def size(path):
    if path.is_symlink():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


class ChannelStore:
    def __init__(self, home=None, proc=Path("/proc")):
        self.home = Path.home() if home is None else Path(home)
        self.root = (self.home / ".local/lib/diakonos").resolve()
        self.builds = self.root / "builds"
        self.logs = self.home / ".local/lib/diakonos-dev/logs/m2"
        self.proc = proc

    @contextmanager
    def locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".channels.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def record(self, name, data):
        atomic_file(self.logs / name, json.dumps(data, indent=2) + "\n")

    def target(self, name):
        path = self.root / name
        if not path.is_symlink():
            if path.exists():
                raise RuntimeError(f"Refusing to replace non-symlink {path}")
            return None
        target = path.resolve(strict=True)
        if target.parent != self.builds.resolve() or not self.is_build(target):
            raise RuntimeError(f"Invalid build target: {path} -> {target}")
        return target

    @staticmethod
    def is_build(path):
        if path.is_symlink() or not path.is_dir():
            return False
        try:
            info = json.loads((path / "product-info.json").read_text())
            return info["name"] == "Diakonos" and info["productCode"] == "DK" and (path / "bin/diakonos").is_file()
        except (OSError, ValueError, KeyError):
            return False

    def link(self, name, target):
        path = self.root / name
        if path.exists() and not path.is_symlink():
            raise RuntimeError(f"Refusing to replace non-symlink {path}")
        temp = self.root / f".{name}.{uuid.uuid4().hex}"
        try:
            temp.symlink_to(os.path.relpath(target, self.root))
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    def switch(self, channel, target):
        old = self.target(channel)
        if old == target:
            return False
        if old is not None:
            self.link(f"{channel}.previous", old)
        self.link(channel, target)
        return True

    def running(self):
        """Canonical executable paths cover both the native launcher and bundled Java."""
        found = {}
        unknown = []
        for process in self.proc.glob("[0-9]*"):
            try:
                if process.stat().st_uid != os.getuid():
                    continue
                executable = str((process / "exe").readlink()).removesuffix(" (deleted)")
                path = Path(executable)
                if path.name.startswith("python"):
                    # Legacy Air listeners reference an immutable build. New launchers
                    # invoke the adapter through the channel link. Inspect only the
                    # interpreter and script fields; never retain or log other argv.
                    with (process / "cmdline").open("rb") as argv:
                        fields = argv.read(8192).split(b"\0", 2)
                    if len(fields) >= 3:
                        script = Path(os.fsdecode(fields[1]))
                        if script.is_relative_to(self.builds):
                            parts = script.relative_to(self.builds).parts
                            if len(parts) == 4 and parts[1:] == ("bin", "air", "codex"):
                                found[process.name] = script
                if path.is_relative_to(self.root):
                    found[process.name] = path
                    if path == self.root / 'tools/dtach-0.9/bin/dtach':
                        # dtach retains the installed controller argv after its child
                        # execs the CLI. Hooks/settings still refer to that immutable build.
                        # Inspect only our own dtach and never record its arguments.
                        arguments = (process / 'cmdline').read_bytes().split(b'\0')
                        for argument in arguments:
                            candidate = Path(os.fsdecode(argument))
                            if candidate.is_absolute() and candidate.is_relative_to(self.builds) and candidate.name == 'diakonos-agent.py':
                                found[process.name] = candidate
                                break
            except FileNotFoundError:
                continue
            except PermissionError:
                # Non-dumpable desktop/system processes can hide exe. Inspect only
                # argv[0], never log arguments. Our launchers pin bundled Java.
                try:
                    first = os.fsdecode((process / "cmdline").read_bytes().split(b"\0", 1)[0])
                    if first and Path(first).is_absolute():
                        path = Path(first).resolve()
                        if path.is_relative_to(self.root):
                            found[process.name] = path
                    else:
                        comm = (process / "comm").read_text().strip()
                        if comm in ("java", "diakonos", "diakonos.sh") or "diakonos" in first:
                            unknown.append(process.name)
                except FileNotFoundError:
                    continue
                except OSError:
                    unknown.append(process.name)
            except OSError:
                continue
        return found, unknown

    def prune(self):
        protected = {self.target(name) for channel in CHANNELS for name in (channel, f"{channel}.previous")}
        protected.discard(None)
        running, unknown = self.running()
        for executable in running.values():
            if executable.is_relative_to(self.builds):
                protected.add(self.builds / executable.relative_to(self.builds).parts[0])
        removed = []
        if not unknown:
            for build in self.builds.iterdir():
                if build not in protected and self.is_build(build):
                    shutil.rmtree(build)
                    removed.append(build.name)
        result = {"protected": sorted(p.name for p in protected), "running_pids": sorted(running),
                  "unreadable_same_user_pids": unknown, "removed": sorted(removed)}
        self.record("retention-latest.json", result)
        return result

    def integrations(self):
        template = Path(__file__).with_name("launcher.py.in").read_text()
        for channel in CHANNELS:
            build = self.target(channel)
            if build is None:
                build = self.target("dev") or self.target("stable")
            if build is None:
                continue
            toolchain = build / "bin/toolchain.json"
            if toolchain.is_file():
                version = json.loads(toolchain.read_text())["directory"]
                if not isinstance(version, str) or Path(version).name != version or version in (".", ".."):
                    raise RuntimeError("Invalid toolchain manifest")
                assets = self.root / "agents" / version
                if not all((assets / "bin" / name).is_file() for name in ("claude", "codex")):
                    raise RuntimeError("Run build.sh agents before installing this product")
                link = self.root / "agents" / channel
                if not link.is_symlink() or link.resolve() != assets.resolve():
                    if link.exists() and not link.is_symlink():
                        raise RuntimeError(f"Refusing to replace {link}")
                    pending = link.with_name(f".{link.name}.{uuid.uuid4().hex}")
                    try:
                        pending.symlink_to(version)
                        os.replace(pending, link)
                    finally:
                        pending.unlink(missing_ok=True)
            info = json.loads((build / "product-info.json").read_text())
            selector = info["dataDirectoryName"] + ("-dev" if channel == "dev" else "")
            properties = [
                f"# Diakonos {channel}: channel-specific paths only",
                f"diakonos.channel={channel}",
                f"idea.config.path=${{user.home}}/.config/Diakonos/{selector}",
                f"idea.system.path=${{user.home}}/.cache/Diakonos/{selector}",
                f"idea.log.path=${{user.home}}/.cache/Diakonos/{selector}/log",
                f"idea.plugins.path=${{user.home}}/.local/share/Diakonos/{selector}",
            ]
            if channel == "dev":
                properties.append("ide.config.folder.in.title=true")
            atomic_file(self.root / f"{channel}.properties", "\n".join(properties) + "\n")
            name = "diakonos" + ("-dev" if channel == "dev" else "")
            atomic_file(self.home / ".local/bin" / name, template.replace("@CHANNEL@", channel), 0o755)
            # Desktop Entry quoted values escape shell-sensitive characters but use no shell.
            wrapper = str(self.home / ".local/bin" / name)
            quoted = '"' + wrapper.replace('\\', '\\\\').replace('"', '\\"').replace('`', '\\`').replace('$', '\\$') + '"'
            desktop = ("[Desktop Entry]\nType=Application\nVersion=1.0\n"
                       f"Name=Diakonos{' (Dev)' if channel == 'dev' else ''}\n"
                       f"Exec={quoted} %F\nIcon={self.root / channel / 'bin/diakonos.svg'}\n"
                       "Terminal=false\nCategories=Development;IDE;\nStartupWMClass=jetbrains-diakonos\n")
            atomic_file(self.home / ".local/share/applications" / f"{name}.desktop", desktop)

        attach = """#!/usr/bin/env python3
import argparse
import os
from pathlib import Path
parser = argparse.ArgumentParser(description="Attach to a running Diakonos agent")
parser.add_argument("--channel", choices=["stable", "dev"], default="stable")
parser.add_argument("project")
parser.add_argument("agent", choices=["claude", "codex"])
args = parser.parse_args()
tool = Path.home() / ".local/lib/diakonos" / args.channel / "bin/diakonos-agent.py"
if not tool.is_file():
    parser.error("No agent support in this channel; use --channel dev while testing M3")
os.execv("/usr/bin/python3", ["python3", str(tool), "attach", args.project, args.agent, "--channel", args.channel])
"""
        atomic_file(self.home / ".local/bin/diakonos-attach", attach, 0o755)
        build_wrapper = Path(__file__).with_name("build-launcher.py.in").read_text()
        atomic_file(self.home / ".local/bin/diakonos-build", build_wrapper, 0o755)
        collab = Path(__file__).with_name("collab-launcher.py.in").read_text()
        atomic_file(self.home / ".local/bin/diakonos-collab", collab, 0o755)
        ready_wrapper = Path(__file__).with_name("ready-launcher.py.in").read_text()
        atomic_file(self.home / ".local/bin/diakonos-ready", ready_wrapper, 0o755)

    def compile_frame(self, build):
        """Compile bin/diakonos-frame from the shipped C sources. A failure is not fatal: the browser uses grim."""
        source = build / "bin/browser"
        temporary = build / "bin/.diakonos-frame.new"
        try:
            with tempfile.TemporaryDirectory() as work:
                subprocess.run(["sh", str(source / "build.sh"), work], check=True, capture_output=True, timeout=600)
                shutil.copy2(Path(work) / "diakonos-frame", temporary)
            os.replace(temporary, build / "bin/diakonos-frame")
        except (OSError, subprocess.SubprocessError) as failure:
            temporary.unlink(missing_ok=True)
            detail = failure.returncode if isinstance(failure, subprocess.CalledProcessError) else type(failure).__name__
            print(f"diakonos: frame helper not built (exit {detail}); the browser will use screenshots instead",
                  file=sys.stderr)

    def install(self, archive):
        self.builds.mkdir(parents=True, exist_ok=True)
        stage = self.builds / f".install-{uuid.uuid4().hex}"
        stage.mkdir()
        try:
            with tarfile.open(archive) as tar:
                # Extract trusted local build output with the stdlib's path/link safety filter.
                tar.extractall(stage, filter="data")
            entries = list(stage.iterdir())
            if len(entries) != 1 or not self.is_build(entries[0]):
                raise RuntimeError("Archive must contain exactly one Diakonos distribution")
            info = json.loads((entries[0] / "product-info.json").read_text())
            build = self.builds / f"{info['buildNumber']}-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
            if not build.name.startswith("262."):
                raise RuntimeError("Unexpected build number")
            entries[0].rename(build)
            self.compile_frame(build)
            self.switch("dev", build)
            self.integrations()
            self.prune()
            return build
        finally:
            shutil.rmtree(stage)

    def promote(self):
        build = self.target("dev")
        if build is None:
            raise RuntimeError("No dev build to promote")
        changed = self.switch("stable", build)
        self.integrations()
        self.prune()
        return changed

    def rollback(self, channel):
        previous = self.target(f"{channel}.previous")
        if previous is None:
            raise RuntimeError(f"No previous {channel} build")
        self.switch(channel, previous)
        self.integrations()
        return previous

    def migrate(self):
        """One-time M1 migration; normal install never creates or moves stable."""
        legacy = sorted(p for p in self.root.iterdir() if self.is_build(p))
        current = self.root / "current"
        data = [self.root / name for name in M1_DATA]
        if not legacy and not current.is_symlink() and not any(p.exists() or p.is_symlink() for p in data):
            return {"already_migrated": True}
        running, unknown = self.running()
        if running or unknown:
            raise RuntimeError(f"M1 migration waits for Diakonos to exit; running={list(running)}, unreadable={unknown}. No program was stopped.")
        if not current.is_symlink():
            raise RuntimeError("M1 migration requires its current symlink")
        old_name = Path(current.readlink()).name
        self.builds.mkdir(parents=True, exist_ok=True)
        for old in legacy:
            destination = self.builds / old.name
            if destination.exists():
                raise RuntimeError(f"Migration destination already exists: {destination}")
            old.rename(destination)
        former_current = self.builds / old_name
        if not self.is_build(former_current):
            raise RuntimeError("M1 current build is missing")
        if self.target("stable") is None:
            self.link("stable", former_current)
            others = sorted(p for p in self.builds.iterdir() if p != former_current and self.is_build(p))
            if others:
                self.link("stable.previous", others[-1])
        self.integrations()
        record = {"sizes_bytes": {p.name: size(p) for p in data if p.exists() or p.is_symlink()},
                  "migrated_builds": [p.name for p in legacy], "stable": str(self.target("stable")), "complete": False}
        self.record("migration.json", record)
        for path in data:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
        current.unlink()
        record["complete"] = True
        self.record("migration.json", record)
        self.prune()
        return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["install", "promote", "rollback", "migrate"])
    parser.add_argument("argument", nargs="?")
    args = parser.parse_args()
    if args.command == "rollback" and args.argument not in CHANNELS:
        parser.error("rollback requires stable or dev")
    if args.command == "install" and not args.argument:
        parser.error("install requires an archive")
    store = ChannelStore()
    try:
        with store.locked():
            if args.command == "install":
                result = str(store.install(Path(args.argument)))
            elif args.command == "rollback":
                result = str(store.rollback(args.argument))
            else:
                result = getattr(store, args.command)()
        print(json.dumps({"command": args.command, "result": result}))
    except (OSError, RuntimeError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"diakonos: {error}\n")


if __name__ == "__main__":
    main()
