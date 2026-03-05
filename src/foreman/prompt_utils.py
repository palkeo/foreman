"""Prompt template loading utilities.

All prompt templates live as ``.txt`` files in ``src/foreman/prompts/``.
Use :func:`read_prompt` to load them — it reads from disk on every call
so that edits are picked up without restarting foreman.

Use :func:`eval_prompt` when the template contains ``$var`` placeholders
that need substituting (most of them do).
"""

from __future__ import annotations

from pathlib import Path
from string import Template

PROMPTS_DIR = Path(__file__).parent / "prompts"


def read_prompt(filename: str) -> str:
    """Read a raw prompt template from the prompts directory.

    Files are read from disk on every call so that prompt changes are
    picked up without restarting foreman.  Trailing whitespace is
    stripped so that editors adding a final newline don't affect output.

    For templates with ``$var`` placeholders, prefer :func:`eval_prompt`.
    """
    return (PROMPTS_DIR / filename).read_text().rstrip()


def eval_prompt(filename: str, **kwargs: str) -> str:
    """Read a prompt template and substitute ``$var`` placeholders.

    Combines :func:`read_prompt` with :class:`string.Template` substitution
    in a single call.  Raises :class:`KeyError` / :class:`ValueError` on
    unmatched placeholders so typos are caught early.  Use ``$$`` in
    templates to produce a literal ``$`` in the output.
    """
    return Template(read_prompt(filename)).substitute(**kwargs)
