import logging
import subprocess
from pathlib import Path

__version__ = "0.1.0"

logger = logging.getLogger(__name__)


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
        if result.returncode == 0:
            return result.stdout.strip()
        logger.warning(
            "Could not detect git commit: git rev-parse failed (rc=%d): %s",
            result.returncode,
            result.stderr.strip(),
        )
        return "unknown"
    except Exception as exc:
        logger.warning("Could not detect git commit: %s", exc)
        return "unknown"


__commit__ = _detect_commit()
