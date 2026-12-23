"""Security events reach stderr in a process that configured no logging."""

import subprocess
import sys

SCRIPT = """
import logging
from app.main import enable_event_log
enable_event_log()
enable_event_log()
logging.getLogger("noinxtrace.sessions").info("login rejected request_id=synthetic")
"""


def test_events_are_written_once_without_a_logging_setup():
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT], capture_output=True, text=True, check=True
    )
    assert result.stderr.count("login rejected request_id=synthetic") == 1
    assert "INFO noinxtrace.sessions" in result.stderr
