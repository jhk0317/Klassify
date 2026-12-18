"""Lets the AgentDojo tests run off macOS (the Linux CI job).

The environment refuses any platform but macOS, because its lock holds macOS wheels only. The tests drive a fake
Python and never install a real wheel, so off macOS they replace that check with the wheel-tag check alone, for this
machine's CPU. A lock without this CPU's tag (test_unavailable_platform's riscv64 lock) still reads as "platform".
On macOS nothing is replaced.
"""

import platform
import sys
from unittest import mock

from klass_app import agentdojo_env

_patcher = None


def _as_on_macos(info):
    machine = {"aarch64": "arm64", "amd64": "x86_64"}.get(platform.machine().lower(), platform.machine())
    tag = "macosx_13_0_" + machine
    return None if tag in info["platforms"] else "the lock has no wheels for %s" % tag


def start():
    global _patcher
    if sys.platform != "darwin" and _patcher is None:
        _patcher = mock.patch.object(agentdojo_env, "_platform_problem", _as_on_macos)
        _patcher.start()


def stop():
    global _patcher
    if _patcher is not None:
        _patcher.stop()
        _patcher = None
