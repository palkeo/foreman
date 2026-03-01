"""Convert markdown to plain text + Signal body ranges.

Signal does not support markdown.  It uses body-range metadata for five
inline styles: bold, italic, monospace, strikethrough, and spoiler.
The ``signal-cli`` CLI accepts these as ``--text-style start:length:STYLE``
arguments (offsets in **UTF-16 code units**).

This module parses markdown, strips all syntax, and returns clean text
paired with a list of ``start:length:STYLE`` strings ready for signal-cli.

Usage::

    from signal_format import markdown_to_signal

    text, styles = markdown_to_signal(agent_markdown)
    # text  = "Hello world"
    # styles = ["0:5:BOLD", "6:5:ITALIC"]
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# UTF-16 helpers — Signal body ranges use UTF-16 code-unit offsets.
# ---------------------------------------------------------------------------


def _utf16_len(s: str) -> int:
    """Return the length of *s* in UTF-16 code units."""
    return len(s.encode("utf-16-le")) // 2


# ---------------------------------------------------------------------------
# Style builder — accumulates plain text + body ranges.
# ---------------------------------------------------------------------------


class _Builder:
    """Incrementally builds plain text and collects body-range styles."""

    __slots__ = ("styles", "text")

    def __init__(self) -> None:
        self.text: str = ""
        self.styles: list[str] = []

    def pos(self) -> int:
        """Current cursor position in UTF-16 code units."""
        return _utf16_len(self.text)

    def append(self, s: str) -> None:
        """Append literal text (no styling)."""
        self.text += s

    def append_styled(self, s: str, style: str) -> None:
        """Append *s* and record a body range of *style* covering it."""
        start = self.pos()
        self.text += s
        length = self.pos() - start
        if length > 0:
            self.styles.append(f"{start}:{length}:{style}")

    def newline(self) -> None:
        self.text += "\n"


# ---------------------------------------------------------------------------
# Inline markdown → body ranges
# ---------------------------------------------------------------------------

# Order matters: longer markers first so ``***`` is matched before ``**``.
_INLINE_RE = re.compile(
    r"(?P<code>`[^`]+`)"  # inline code
    r"|(?P<bold_italic>\*{3}(?!\s).+?(?<!\s)\*{3})"  # ***bold+italic***
    r"|(?P<bold>\*{2}(?!\s).+?(?<!\s)\*{2})"  # **bold**
    r"|(?P<italic>(?<!\*)\*(?!\s)(?!\*)(.+?)(?<!\s)(?<!\*)\*(?!\*))"  # *italic*
    r"|(?P<strike>~~.+?~~)"  # ~~strikethrough~~
    r"|(?P<ubold>__(?!\s).+?(?<!\s)__)"  # __bold__
    r"|(?P<uitalic>(?<!\w)_(?!\s)([^_]+?)(?<!\s)_(?!\w))"  # _italic_
    r"|(?P<image>!\[[^\]]*\]\([^)]+\))"  # ![alt](url)
    r"|(?P<link>\[[^\]]+\]\([^)]+\))"  # [text](url)
    r"|(?P<html></?[a-zA-Z][^>]*>)",  # <tag>
)


def _process_inline(text: str, builder: _Builder) -> None:
    """Parse inline markdown in *text* and append to *builder*."""
    pos = 0
    for m in _INLINE_RE.finditer(text):
        # Literal text before this match.
        builder.append(text[pos : m.start()])

        if m.group("code"):
            inner = m.group("code")[1:-1]
            builder.append_styled(inner, "MONOSPACE")
        elif m.group("bold_italic"):
            inner = m.group("bold_italic")[3:-3]
            start = builder.pos()
            builder.append(inner)
            length = builder.pos() - start
            if length > 0:
                builder.styles.append(f"{start}:{length}:BOLD")
                builder.styles.append(f"{start}:{length}:ITALIC")
        elif m.group("bold"):
            inner = m.group("bold")[2:-2]
            builder.append_styled(inner, "BOLD")
        elif m.group("italic"):
            inner = m.group("italic")[1:-1]
            builder.append_styled(inner, "ITALIC")
        elif m.group("strike"):
            inner = m.group("strike")[2:-2]
            builder.append_styled(inner, "STRIKETHROUGH")
        elif m.group("ubold"):
            inner = m.group("ubold")[2:-2]
            builder.append_styled(inner, "BOLD")
        elif m.group("uitalic"):
            inner = m.group("uitalic")[1:-1]
            builder.append_styled(inner, "ITALIC")
        elif m.group("image"):
            # ![alt](url) → just the alt text.
            alt = re.match(r"!\[([^\]]*)\]", m.group("image"))
            if alt:
                builder.append(alt.group(1))
        elif m.group("link"):
            # [text](url) → "text (url)"
            lm = re.match(r"\[([^\]]+)\]\(([^)]+)\)", m.group("link"))
            if lm:
                builder.append(f"{lm.group(1)} ({lm.group(2)})")
        elif m.group("html"):
            pass  # strip HTML tags

        pos = m.end()

    # Remaining literal text after the last match.
    builder.append(text[pos:])


# ---------------------------------------------------------------------------
# Block-level patterns
# ---------------------------------------------------------------------------

_FENCED_CODE_RE = re.compile(r"^`{3,}.*$")
_HEADER_RE = re.compile(r"^(#{1,6})\s+(.*)")
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)")
_OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)")
_BQ_RE = re.compile(r"^>\s?(.*)")
_HR_RE = re.compile(r"^[-*_]{3,}\s*$")


def _is_table_separator(line: str) -> bool:
    stripped = line.strip()
    return bool(
        re.match(r"^[|\s:-]+$", stripped) and "|" in stripped and "-" in stripped
    )


def _parse_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _render_table(rows: list[list[str]], builder: _Builder) -> None:
    """Render *rows* as monospace-formatted text with MONOSPACE body ranges."""
    if not rows:
        return

    num_cols = max(len(row) for row in rows)
    col_widths = [0] * num_cols
    for row in rows:
        for i, cell in enumerate(row):
            if i < num_cols:
                col_widths[i] = max(col_widths[i], len(cell))

    rendered: list[str] = []
    for row_idx, row in enumerate(rows):
        parts = []
        for i in range(num_cols):
            cell = row[i] if i < len(row) else ""
            parts.append(cell.ljust(col_widths[i]))
        rendered.append(" | ".join(parts))

        # Separator after header row.
        if row_idx == 0 and len(rows) > 1:
            sep_parts = ["\u2500" * w for w in col_widths]
            rendered.append("\u2500+\u2500".join(sep_parts))

    table_text = "\n".join(rendered)
    builder.append_styled(table_text, "MONOSPACE")


# ---------------------------------------------------------------------------
# Message splitting — must carry styles across chunks
# ---------------------------------------------------------------------------

# Signal messages can be long but we split at a reasonable limit.
MAX_SIGNAL_MSG_LEN = 4000


def split_styled(
    text: str, styles: list[str], max_len: int = MAX_SIGNAL_MSG_LEN
) -> list[tuple[str, list[str]]]:
    """Split *text* + *styles* into chunks that fit within *max_len* chars.

    Style offsets are adjusted to be relative to each chunk.  Styles that
    span a split boundary are clipped to the chunk boundary.
    """
    if len(text) <= max_len:
        return [(text, styles)]

    # Pre-parse styles into (start, length, name) tuples.
    parsed = []
    for s in styles:
        parts = s.split(":")
        parsed.append((int(parts[0]), int(parts[1]), parts[2]))

    chunks: list[tuple[str, list[str]]] = []
    char_pos = 0  # current character offset into *text*

    while char_pos < len(text):
        remaining = len(text) - char_pos
        if remaining <= max_len:
            chunk_text = text[char_pos:]
        else:
            cut = text.rfind("\n", char_pos, char_pos + max_len)
            if cut <= char_pos:
                cut = char_pos + max_len
            chunk_text = text[char_pos:cut]

        chunk_utf16_start = _utf16_len(text[:char_pos])
        chunk_utf16_end = chunk_utf16_start + _utf16_len(chunk_text)

        chunk_styles: list[str] = []
        for s_start, s_len, s_name in parsed:
            s_end = s_start + s_len
            # Skip styles that don't overlap this chunk.
            if s_end <= chunk_utf16_start or s_start >= chunk_utf16_end:
                continue
            adj_start = max(s_start, chunk_utf16_start) - chunk_utf16_start
            adj_end = min(s_end, chunk_utf16_end) - chunk_utf16_start
            adj_len = adj_end - adj_start
            if adj_len > 0:
                chunk_styles.append(f"{adj_start}:{adj_len}:{s_name}")

        chunks.append((chunk_text, chunk_styles))
        char_pos += len(chunk_text)
        # Skip leading newlines at cut point.
        while char_pos < len(text) and text[char_pos] == "\n":
            char_pos += 1

    return chunks


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def markdown_to_signal(md: str) -> tuple[str, list[str]]:
    """Convert markdown to plain text + Signal body ranges.

    Returns ``(text, styles)`` where *styles* is a list of
    ``"start:length:STYLE"`` strings with UTF-16 code-unit offsets,
    ready to pass as ``signal-cli --text-style`` arguments.
    """
    if not md:
        return ("", [])

    builder = _Builder()
    lines = md.split("\n")
    i = 0
    first_block = True

    while i < len(lines):
        line = lines[i]

        # Emit newline between blocks (but not before the first one).
        if not first_block and builder.text and not builder.text.endswith("\n"):
            builder.newline()
        first_block = False

        # Blank lines pass through to preserve paragraph spacing.
        if line == "":
            if not builder.text.endswith("\n\n"):
                builder.newline()
            i += 1
            continue

        # -- Fenced code blocks ---------------------------------------------
        if _FENCED_CODE_RE.match(line.strip()):
            i += 1
            code_lines: list[str] = []
            while i < len(lines) and not _FENCED_CODE_RE.match(lines[i].strip()):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1  # skip closing fence
            code_text = "\n".join(code_lines)
            builder.append_styled(code_text, "MONOSPACE")
            continue

        # -- Tables ---------------------------------------------------------
        if (
            line.strip().startswith("|")
            and i + 1 < len(lines)
            and _is_table_separator(lines[i + 1])
        ):
            table_rows: list[list[str]] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                if _is_table_separator(lines[i]):
                    i += 1
                    continue
                table_rows.append(_parse_table_row(lines[i]))
                i += 1
            _render_table(table_rows, builder)
            continue

        # -- Headers --------------------------------------------------------
        m = _HEADER_RE.match(line)
        if m:
            header_builder = _Builder()
            _process_inline(m.group(2), header_builder)
            # Record BOLD for the entire header text, plus carry over
            # any inline styles (adjusted to the main builder's position).
            start = builder.pos()
            builder.append(header_builder.text)
            length = builder.pos() - start
            if length > 0:
                builder.styles.append(f"{start}:{length}:BOLD")
            for s in header_builder.styles:
                parts = s.split(":")
                adj_start = int(parts[0]) + start
                builder.styles.append(f"{adj_start}:{parts[1]}:{parts[2]}")
            i += 1
            continue

        # -- Unordered list items -------------------------------------------
        m = _UL_RE.match(line)
        if m:
            depth = len(m.group(1)) // 2
            builder.append("  " * depth + "\u2022 ")
            _process_inline(m.group(2), builder)
            i += 1
            continue

        # -- Ordered list items ---------------------------------------------
        m = _OL_RE.match(line)
        if m:
            depth = len(m.group(1)) // 2
            builder.append("  " * depth + m.group(2) + ". ")
            _process_inline(m.group(3), builder)
            i += 1
            continue

        # -- Block quotes ---------------------------------------------------
        m = _BQ_RE.match(line)
        if m:
            builder.append("\u2503 ")
            _process_inline(m.group(1), builder)
            i += 1
            continue

        # -- Horizontal rules -----------------------------------------------
        if _HR_RE.match(line.strip()):
            builder.append("\u2500" * 20)
            i += 1
            continue

        # -- Regular text ---------------------------------------------------
        _process_inline(line, builder)
        i += 1

    return builder.text, builder.styles
