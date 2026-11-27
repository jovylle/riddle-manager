# 0002. Standard library only

Status: accepted, 2026-11-26.

The Riddle Manager has no third-party runtime dependencies. This keeps it small enough to read in one sitting, avoids supply-chain exposure on a managed laptop, and lets it run on any machine with Python 3.11 or later. Dev tools (mypy, ruff, vulture) are installed in CI and are not imported by the manager.

`scripts/boundaries.py` fails on any import outside the standard library. To add a dependency, write a new ADR that supersedes this one, and get the owner's approval.
