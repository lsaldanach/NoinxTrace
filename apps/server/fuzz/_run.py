"""Start a harness with its input limits and a throwaway seed corpus."""

import shlex
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path

import atheris


def run(
    test_one_input: Callable[[bytes], None],
    seeds: Iterable[bytes] = (),
    *,
    max_len: int,
    timeout: int = 5,
    mutator: Callable[[bytes, int, int], bytes] | None = None,
) -> None:
    arguments = sys.argv[1:]
    # Later libFuzzer flags win, so the command line can override the limits.
    options = [f"-max_len={max_len}", f"-timeout={timeout}", *arguments]
    # A file argument replays that input only; libFuzzer rejects a directory with it.
    if not any(
        not argument.startswith("-") and Path(argument).is_file()
        for argument in arguments
    ):
        # libFuzzer adds new inputs to the first directory, so a corpus given on
        # the command line stays ahead of the seeds.
        directory = Path(tempfile.mkdtemp(prefix="fuzz-seeds-"))
        for index, seed in enumerate(seeds):
            (directory / f"seed-{index}").write_bytes(seed)
        options.append(str(directory))
    # libFuzzer runs this command again to minimize a crashing input.
    command = shlex.join([sys.executable, sys.argv[0]])
    atheris.Setup([command, *options], test_one_input, custom_mutator=mutator)
    atheris.Fuzz()
