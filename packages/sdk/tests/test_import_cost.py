"""Import guarantees checked in a fresh interpreter, including in base CI."""

import subprocess
import sys
from pathlib import Path

import pytest

_SDK = Path(__file__).resolve().parents[1]


def _run(script, *args):
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, *args],
        cwd=_SDK,
        check=False,
        capture_output=True,
        text=True,
        # Match the installed-SDK smoke test's Windows subprocess allowance.
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_base_import_keeps_optional_packages_unloaded():
    _run(
        """
import sys

import noinxtrace
import noinxtrace.integrations

assert not {
    name.split(".")[0] for name in sys.modules
} & {"langchain", "langchain_core", "langgraph", "litellm"}
"""
    )


@pytest.mark.parametrize(
    ("module", "dependency", "extra"),
    [
        ("langchain", "langchain_core", "langchain"),
        ("litellm", "litellm", "litellm"),
    ],
)
def test_missing_extra_import_error(module, dependency, extra):
    _run(
        """
import importlib
import sys

module, missing, extra = sys.argv[1:]
sys.modules[missing] = None
try:
    importlib.import_module("noinxtrace.integrations." + module)
except ImportError as error:
    assert "noinxtrace[" + extra + "]" in str(error)
else:
    raise AssertionError("Integration imported without the optional library")
""",
        module,
        dependency,
        extra,
    )
