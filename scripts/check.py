"""Portable, offline checks for the source distribution."""
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SUITES = (
    "codex_package", "event_inbox", "product_tracker", "ready", "collaboration",
    "browser_profiles", "agent_states", "git_bridge", "hooks", "sessions_queue",
    "provider_ingress", "youtrack", "ignored_merge_paths", "tab_titles",
)


def main():
    for folder in (ROOT / "src", ROOT / "scripts"):
        for path in folder.rglob("*"):
            if path.suffix == ".py" or path.name.endswith(".py.in"):
                compile(path.read_bytes(), str(path), "exec")
            elif path.suffix == ".sh":
                subprocess.run(["bash", "-n", path], check=True)

    suite = unittest.defaultTestLoader.loadTestsFromNames(
        [f"test_{name}" for name in SUITES]
    )
    suite.addTests(unittest.defaultTestLoader.loadTestsFromName(
        "test_agents.AgentTest.test_exec_uses_login_not_inherited_api_billing_or_launcher_flags"
    ))
    return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
