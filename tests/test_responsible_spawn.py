"""The channel Reader runs as its own privacy-responsible process, with the
``subprocess.run`` behaviour its caller relies on."""

import subprocess
import sys

import pytest

from app import responsible_spawn


def test_captures_stdout_stderr_and_exit_code():
    done = responsible_spawn.run(
        [sys.executable, "-c", "import sys; print('out'); sys.stderr.write('err'); sys.exit(3)"],
        capture_output=True, text=True, timeout=30,
    )
    assert (done.returncode, done.stdout, done.stderr) == (3, "out\n", "err")


def test_drains_both_streams_past_the_pipe_buffer():
    script = "import sys; sys.stderr.write('e' * 300000); sys.stdout.write('o' * 300000)"
    done = responsible_spawn.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert (len(done.stdout), len(done.stderr), done.returncode) == (300000, 300000, 0)


def test_stdin_is_empty_and_arguments_pass_through():
    done = responsible_spawn.run(
        [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()), sys.argv[1:])", "a b", "中文"],
        capture_output=True, text=True, timeout=30,
    )
    assert done.stdout.strip() == "'' ['a b', '中文']"


def test_timeout_kills_the_child():
    with pytest.raises(subprocess.TimeoutExpired):
        responsible_spawn.run([sys.executable, "-c", "import time; time.sleep(30)"],
                              capture_output=True, text=True, timeout=0.5)


def test_missing_program_is_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        responsible_spawn.run([str(tmp_path / "absent")], capture_output=True, text=True, timeout=5)
