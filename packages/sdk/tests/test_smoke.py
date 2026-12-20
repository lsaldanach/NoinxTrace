import subprocess
import sys


def test_installed_sdk_imports_outside_checkout(tmp_path):
    # Optional extras are allowed; every requirement must be gated by an extra.
    script = (
        "from importlib.metadata import requires; "
        "import noinxtrace; "
        "assert all('extra ==' in r for r in (requires('noinxtrace') or ()))"
    )
    subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=tmp_path,
        check=True,
        timeout=30,
    )
