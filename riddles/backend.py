"""Model backends: a callable that takes a prompt and returns text. No API keys live here.

`cli_backend` runs a command that reads the prompt on stdin and prints the reply, for example a local
command-line model you are already signed in to. `shell=True` is on purpose: the command string comes from
the owner's own environment (RIDDLES_AI_CMD), never from a request or from riddle text.
"""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from typing import Any

Backend = Callable[[str], str]


def cli_backend(cmd: str, timeout: int = 300) -> Backend:
    def call(prompt: str) -> str:
        reply = subprocess.run(cmd, shell=True, input=prompt, capture_output=True, text=True, timeout=timeout,
                               check=False)
        if reply.returncode != 0:
            raise RuntimeError(f"model command failed: {reply.stderr[-300:]}")
        return reply.stdout

    return call


def parse_json(text: str) -> dict[str, Any]:
    """Pull the first JSON object out of a model reply; raise ValueError if none."""
    found = re.search(r"\{.*\}", text, re.S)
    if not found:
        raise ValueError(f"no JSON in reply: {text[:200]}")
    result: dict[str, Any] = json.loads(found.group(0))
    return result
