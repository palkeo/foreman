import subprocess
from pathlib import Path

__version__ = "0.1.0"


def _detect_commit() -> str:
    """Return the short git commit hash, or 'unknown' outside a checkout."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            cwd=Path(__file__).parent,
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except Exception:
        return "unknown"


__commit__ = _detect_commit()
