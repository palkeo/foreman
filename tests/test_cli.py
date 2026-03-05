import subprocess
import sys


def test_help():
    result = subprocess.run(
        [sys.executable, "-m", "foreman", "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "short-lived LLM tasks" in result.stdout
    assert "--config" in result.stdout


def test_version():
    result = subprocess.run(
        [sys.executable, "-m", "foreman", "--version"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "foreman 0.1.0" in result.stdout
