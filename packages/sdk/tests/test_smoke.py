import subprocess
import sys


def test_installed_sdk_imports_outside_checkout(tmp_path):
    script = (
        "from importlib.metadata import requires; "
        "import noinxtrace; "
        "assert not requires('noinxtrace')"
    )
    subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=tmp_path,
        check=True,
        timeout=30,
    )
