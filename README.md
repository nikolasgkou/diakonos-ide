<p align="center"><img src="docs/brand/diakonos.svg" width="100" alt="Diakonos"></p>

# Diakonos IDE

[![CI](https://github.com/nikolasgkou/diakonos-ide/actions/workflows/ci.yml/badge.svg)](https://github.com/nikolasgkou/diakonos-ide/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache%202.0-884322)](LICENSE)

**Run Claude Code and Codex side by side. Review the commit that actually ships.**

Diakonos is a Linux IDE built on the IntelliJ Platform. Give two agents separate Git worktrees, keep both native terminals beside your editor, and follow their work from the Sessions window.

In a managed YouTrack issue, one agent writes and the other reviews. Approval belongs to a specific commit and a specific revision of the acceptance criteria. If either changes, the author needs a fresh review.

![YouTrack issue, author, reviewer, merge and verified writeback](docs/diagrams/review.svg)

## Try it locally

The [offline walkthrough](docs/youtrack.md#try-a-plan-offline) takes a sample issue through planning, application and replay with Python alone. It uses a temporary tracker and requires no accounts.

For the portable test suite, use Linux, Python 3.13, a JDK 25, Git, Bash and OpenSSH.

```sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements-test.txt
python3 -B scripts/check.py
python3 scripts/check_privacy.py
```

The desktop is an experimental source build for Linux x86-64. The [build guide](docs/build.md) covers upstream checkouts, required tools and the separate Incus setup. Managed agents can run commands unattended inside the project environment. Use a disposable project when testing.

## Explore the design

| Question | Guide |
| --- | --- |
| What survives closing the IDE? | [Architecture and session lifecycle](docs/architecture.md) |
| What happens when the author pushes another commit? | [YouTrack, review and recovery](docs/youtrack.md) |
| Which instructions reach each agent? | [Instruction layers](docs/design/instructions.md) |
| Can agents safely share memory and indexing? | [Serena experiments and decision register](docs/design/serena.md) |
| What still needs validation? | [Roadmap](docs/roadmap.md) |

## License

[Apache 2.0](LICENSE) · [Third-party notices](THIRD_PARTY.md)
