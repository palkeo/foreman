"""Tests for the Signal markdown → plain text + body ranges converter."""

from __future__ import annotations

from signal_format import (
    _Builder,
    _process_inline,
    _utf16_len,
    markdown_to_signal,
    split_styled,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _has_style(styles: list[str], style_type: str) -> bool:
    """Return True if any style in *styles* has the given type."""
    return any(s.endswith(f":{style_type}") for s in styles)


def _style_text(text: str, styles: list[str], style_type: str) -> list[str]:
    """Extract the text covered by each style of *style_type*.

    Uses UTF-16 offsets to slice from the UTF-16 encoding, then decodes.
    """
    encoded = text.encode("utf-16-le")
    result = []
    for s in styles:
        parts = s.split(":")
        if parts[2] != style_type:
            continue
        start = int(parts[0])
        length = int(parts[1])
        # Byte offsets (2 bytes per UTF-16 code unit).
        span = encoded[start * 2 : (start + length) * 2]
        result.append(span.decode("utf-16-le"))
    return result


# ---------------------------------------------------------------------------
# _utf16_len
# ---------------------------------------------------------------------------


class TestUtf16Len:
    def test_ascii(self):
        assert _utf16_len("hello") == 5

    def test_emoji(self):
        # 💩 (U+1F4A9) is a surrogate pair → 2 UTF-16 code units.
        assert _utf16_len("💩") == 2

    def test_mixed(self):
        assert _utf16_len("hi💩") == 4  # 2 + 2


# ---------------------------------------------------------------------------
# _Builder
# ---------------------------------------------------------------------------


class TestBuilder:
    def test_append(self):
        b = _Builder()
        b.append("hello")
        assert b.text == "hello"
        assert b.styles == []

    def test_append_styled(self):
        b = _Builder()
        b.append_styled("bold", "BOLD")
        assert b.text == "bold"
        assert b.styles == ["0:4:BOLD"]

    def test_pos_tracks_utf16(self):
        b = _Builder()
        b.append("💩")
        assert b.pos() == 2  # surrogate pair


# ---------------------------------------------------------------------------
# _process_inline
# ---------------------------------------------------------------------------


class TestProcessInline:
    def test_bold(self):
        b = _Builder()
        _process_inline("hello **world**", b)
        assert b.text == "hello world"
        assert _style_text(b.text, b.styles, "BOLD") == ["world"]

    def test_italic(self):
        b = _Builder()
        _process_inline("hello *world*", b)
        assert b.text == "hello world"
        assert _style_text(b.text, b.styles, "ITALIC") == ["world"]

    def test_inline_code(self):
        b = _Builder()
        _process_inline("use `a * b` here", b)
        assert b.text == "use a * b here"
        assert _style_text(b.text, b.styles, "MONOSPACE") == ["a * b"]

    def test_link(self):
        b = _Builder()
        _process_inline("see [docs](https://example.com)", b)
        assert b.text == "see docs (https://example.com)"
        assert b.styles == []

    def test_image(self):
        b = _Builder()
        _process_inline("![logo](img.png)", b)
        assert b.text == "logo"

    def test_strikethrough(self):
        b = _Builder()
        _process_inline("~~deleted~~", b)
        assert b.text == "deleted"
        assert _style_text(b.text, b.styles, "STRIKETHROUGH") == ["deleted"]

    def test_bold_italic(self):
        b = _Builder()
        _process_inline("***emphasis***", b)
        assert b.text == "emphasis"
        assert _has_style(b.styles, "BOLD")
        assert _has_style(b.styles, "ITALIC")

    def test_underscore_bold(self):
        b = _Builder()
        _process_inline("__bold text__", b)
        assert b.text == "bold text"
        assert _style_text(b.text, b.styles, "BOLD") == ["bold text"]

    def test_underscore_italic(self):
        b = _Builder()
        _process_inline("_italic text_", b)
        assert b.text == "italic text"
        assert _style_text(b.text, b.styles, "ITALIC") == ["italic text"]

    def test_underscore_in_identifier_not_converted(self):
        b = _Builder()
        _process_inline("my_variable_name", b)
        assert b.text == "my_variable_name"
        assert b.styles == []

    def test_html_tags_stripped(self):
        b = _Builder()
        _process_inline("hello<br>world", b)
        assert b.text == "helloworld"

    def test_literal_asterisk_preserved(self):
        # A lone * in prose should NOT be treated as italic.
        b = _Builder()
        _process_inline("2 * 3 = 6", b)
        assert b.text == "2 * 3 = 6"

    def test_tilde_in_path_preserved(self):
        b = _Builder()
        _process_inline("edit ~/config.yaml", b)
        assert b.text == "edit ~/config.yaml"
        assert b.styles == []  # no strikethrough!


# ---------------------------------------------------------------------------
# markdown_to_signal — block-level elements
# ---------------------------------------------------------------------------


class TestMarkdownToSignalBlocks:
    def test_header_h1(self):
        text, styles = markdown_to_signal("# Title")
        assert text == "Title"
        assert _style_text(text, styles, "BOLD") == ["Title"]

    def test_header_h2(self):
        text, styles = markdown_to_signal("## Section")
        assert text == "Section"
        assert _style_text(text, styles, "BOLD") == ["Section"]

    def test_header_with_inline_bold(self):
        text, styles = markdown_to_signal("# **Already bold**")
        assert text == "Already bold"
        bold_spans = _style_text(text, styles, "BOLD")
        assert "Already bold" in bold_spans

    def test_unordered_list(self):
        text, _styles = markdown_to_signal("- first\n- second\n- third")
        assert "\u2022 first" in text
        assert "\u2022 second" in text
        assert "\u2022 third" in text

    def test_unordered_list_star(self):
        text, _ = markdown_to_signal("* alpha\n* beta")
        assert "\u2022 alpha" in text
        assert "\u2022 beta" in text

    def test_ordered_list(self):
        text, _ = markdown_to_signal("1. first\n2. second")
        assert "1. first" in text
        assert "2. second" in text

    def test_nested_unordered_list(self):
        text, _ = markdown_to_signal("- top\n  - nested")
        lines = text.split("\n")
        assert lines[0] == "\u2022 top"
        assert lines[1] == "  \u2022 nested"

    def test_blockquote(self):
        text, _ = markdown_to_signal("> quoted text")
        assert "\u2503 quoted text" in text

    def test_horizontal_rule_dashes(self):
        text, _ = markdown_to_signal("---")
        assert "\u2500" in text

    def test_horizontal_rule_stars(self):
        text, _ = markdown_to_signal("***")
        assert "\u2500" in text


# ---------------------------------------------------------------------------
# Fenced code blocks
# ---------------------------------------------------------------------------


class TestFencedCodeBlocks:
    def test_basic_code_block(self):
        text, styles = markdown_to_signal("```\nhello\nworld\n```")
        assert text == "hello\nworld"
        assert _style_text(text, styles, "MONOSPACE") == ["hello\nworld"]

    def test_code_block_with_lang(self):
        text, styles = markdown_to_signal("```python\nx = 1\n```")
        assert text == "x = 1"
        assert _has_style(styles, "MONOSPACE")

    def test_code_block_no_markdown_inside(self):
        # **bold** inside code should NOT produce BOLD style.
        text, styles = markdown_to_signal("```\n**not bold**\n```")
        assert text == "**not bold**"
        assert not _has_style(styles, "BOLD")
        assert _has_style(styles, "MONOSPACE")

    def test_code_block_preserves_structure(self):
        md = "before\n```\ncode line 1\ncode line 2\n```\nafter"
        text, _ = markdown_to_signal(md)
        assert "before" in text
        assert "after" in text
        assert "code line 1" in text
        assert "code line 2" in text


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------


class TestTables:
    def test_simple_table(self):
        md = "| A | B |\n|---|---|\n| 1 | 2 |"
        text, styles = markdown_to_signal(md)
        # Entire table should have MONOSPACE style.
        assert _has_style(styles, "MONOSPACE")
        assert "A" in text
        assert "B" in text
        assert "1" in text
        assert "2" in text

    def test_table_alignment(self):
        md = "| Name | Value |\n|------|-------|\n| x | 1 |\n| long | 2 |"
        text, styles = markdown_to_signal(md)
        assert _has_style(styles, "MONOSPACE")
        lines = text.split("\n")
        # Header + separator + 2 data rows = 4 lines.
        assert len(lines) == 4

    def test_pipe_in_prose_not_treated_as_table(self):
        md = "Use a | b in your code\n|---|---|\n| x | y |"
        text, _ = markdown_to_signal(md)
        assert text.startswith("Use a")


# ---------------------------------------------------------------------------
# split_styled
# ---------------------------------------------------------------------------


class TestSplitStyled:
    def test_short_message_no_split(self):
        chunks = split_styled("hello", ["0:5:BOLD"])
        assert len(chunks) == 1
        assert chunks[0] == ("hello", ["0:5:BOLD"])

    def test_long_message_split(self):
        # Build text with a newline near the max limit.
        line1 = "a" * 3000
        line2 = "b" * 3000
        text = f"{line1}\n{line2}"
        styles = [f"0:{_utf16_len(line1)}:BOLD"]

        chunks = split_styled(text, styles, max_len=4000)
        assert len(chunks) >= 2
        # First chunk should have the BOLD style.
        _, first_styles = chunks[0]
        assert _has_style(first_styles, "BOLD")

    def test_style_clipped_at_boundary(self):
        text = "aaa\nbbb"
        # BOLD covers the entire text (0:7).
        styles = [f"0:{_utf16_len(text)}:BOLD"]
        chunks = split_styled(text, styles, max_len=4)
        assert len(chunks) == 2
        # Both chunks should get a (clipped) BOLD style.
        assert _has_style(chunks[0][1], "BOLD")
        assert _has_style(chunks[1][1], "BOLD")


# ---------------------------------------------------------------------------
# Integration: full document
# ---------------------------------------------------------------------------


class TestFullDocument:
    def test_mixed_content(self):
        md = (
            "# Welcome\n"
            "\n"
            "This is **bold** and *italic*.\n"
            "\n"
            "- item 1\n"
            "- item 2\n"
            "\n"
            "```python\n"
            "print('hello')\n"
            "```\n"
            "\n"
            "Visit [example](https://example.com).\n"
        )
        text, styles = markdown_to_signal(md)

        # Header: "Welcome" is in text and has BOLD.
        assert "Welcome" in text
        assert _style_text(text, styles, "BOLD") != []
        # Inline: "bold" has BOLD style.
        bold_spans = _style_text(text, styles, "BOLD")
        assert any("bold" in s for s in bold_spans)
        # Inline: "italic" has ITALIC style.
        assert _has_style(styles, "ITALIC")
        # List items.
        assert "\u2022 item 1" in text
        # Code block has MONOSPACE.
        assert _has_style(styles, "MONOSPACE")
        assert "print('hello')" in text
        # Link converted to text.
        assert "example (https://example.com)" in text
        # No raw markdown syntax remains.
        assert "```" not in text
        assert "# " not in text

    def test_plain_text_passes_through(self):
        text, styles = markdown_to_signal("Just a normal message.")
        assert text == "Just a normal message."
        assert styles == []

    def test_empty_string(self):
        text, styles = markdown_to_signal("")
        assert text == ""
        assert styles == []

    def test_multiline_plain(self):
        text, styles = markdown_to_signal("line 1\nline 2\nline 3")
        assert text == "line 1\nline 2\nline 3"
        assert styles == []

    def test_strikethrough_in_context(self):
        text, styles = markdown_to_signal("This is ~~deleted~~ text.")
        assert text == "This is deleted text."
        assert _style_text(text, styles, "STRIKETHROUGH") == ["deleted"]

    def test_path_with_tilde(self):
        text, styles = markdown_to_signal("Edit ~/config.yaml")
        assert "~/config.yaml" in text
        assert not _has_style(styles, "STRIKETHROUGH")

    def test_utf16_offsets_with_emoji(self):
        # Ensure emoji don't break offset calculations.
        text, styles = markdown_to_signal("💩 **bold**")
        assert text == "💩 bold"
        bold_spans = _style_text(text, styles, "BOLD")
        assert bold_spans == ["bold"]

    def test_multiple_styles_in_single_message(self):
        """All inline styles in one message: bold, italic, monospace,
        strikethrough, and bold-italic.  Each must get its own correctly
        offset body range."""
        md = (
            "Here is **bold**, then *italic*, then `monospace`, "
            "then ~~strikethrough~~, and finally ***bold-italic***."
        )
        text, styles = markdown_to_signal(md)

        # Plain text should have no markdown syntax left.
        assert "**" not in text
        assert "~~" not in text
        assert "`" not in text
        assert "***" not in text

        # Each styled word must be present and correctly tagged.
        assert _style_text(text, styles, "BOLD") != []
        assert "bold" in _style_text(text, styles, "BOLD")[0]
        assert _style_text(text, styles, "ITALIC") != []
        assert "italic" in _style_text(text, styles, "ITALIC")[0]
        assert _style_text(text, styles, "MONOSPACE") == ["monospace"]
        assert _style_text(text, styles, "STRIKETHROUGH") == ["strikethrough"]

        # bold-italic should produce both BOLD and ITALIC ranges.
        bold_spans = _style_text(text, styles, "BOLD")
        italic_spans = _style_text(text, styles, "ITALIC")
        assert any("bold-italic" in s for s in bold_spans)
        assert any("bold-italic" in s for s in italic_spans)

        # All four distinct style types must be present (bold-italic
        # decomposes into separate BOLD + ITALIC ranges).
        style_types = {s.split(":")[2] for s in styles}
        assert style_types == {"BOLD", "ITALIC", "MONOSPACE", "STRIKETHROUGH"}
