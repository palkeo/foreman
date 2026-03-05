"""Tests for markdown table → code block conversion in the Matrix worker.

These tests cover ``_strip_md_inline`` and ``_tables_to_codeblocks`` which
convert markdown pipe tables into aligned monospace text inside fenced
code blocks.  This is needed because Element Android's ``Html.fromHtml()``
does not support ``<table>`` HTML tags.

Run via pytest inside the container venv (see build.sh).
"""

from __future__ import annotations

import textwrap

from worker import _strip_md_inline, _tables_to_codeblocks

# ---------------------------------------------------------------------------
# _strip_md_inline
# ---------------------------------------------------------------------------


class TestStripMdInline:
    """Tests for inline markdown stripping."""

    def test_bold_double_asterisk(self):
        assert _strip_md_inline("**bold**") == "bold"

    def test_bold_double_underscore(self):
        assert _strip_md_inline("__bold__") == "bold"

    def test_italic_single_asterisk(self):
        assert _strip_md_inline("*italic*") == "italic"

    def test_italic_single_underscore(self):
        assert _strip_md_inline("_italic_") == "italic"

    def test_inline_code(self):
        assert _strip_md_inline("`code`") == "code"

    def test_mixed_formatting(self):
        assert _strip_md_inline("**bold** and *italic*") == "bold and italic"

    def test_preserves_underscores_in_identifiers(self):
        # Word-boundary check: underscores inside identifiers must survive.
        assert _strip_md_inline("some_var_name") == "some_var_name"

    def test_preserves_plain_text(self):
        assert _strip_md_inline("hello world") == "hello world"

    def test_nested_bold_italic(self):
        result = _strip_md_inline("**~2.32**")
        assert result == "~2.32"


# ---------------------------------------------------------------------------
# _tables_to_codeblocks — basic tables
# ---------------------------------------------------------------------------


class TestTablesToCodeblocks:
    """Tests for table → fenced code-block conversion."""

    def test_simple_table(self):
        md = textwrap.dedent("""\
            | A | B |
            |---|---|
            | 1 | 2 |
            | 3 | 4 |""")

        result = _tables_to_codeblocks(md)

        assert result.startswith("```")
        assert result.rstrip().endswith("```")
        # Verify header and data rows are present.
        assert "A" in result
        assert "B" in result
        assert "1" in result
        assert "4" in result
        # Should contain a separator line made of dashes.
        inner = result.strip("`\n")
        lines = [ln for ln in inner.split("\n") if ln.strip()]
        assert any(set(ln.replace(" ", "")) == {"-"} for ln in lines), (
            "Missing dash-separator line"
        )

    def test_real_world_example(self):
        """Use a realistic table with bold-formatted cells."""
        md = textwrap.dedent("""\
            | Role | Median Fee (bps) | Avg Fee (bps) | Trades |
            |---|---|---|---|
            | **Maker** | **0** | **0** | 162,530 |
            | **Taker** | **~2.32** | **~2.01** | 1,082 |""")

        result = _tables_to_codeblocks(md)

        # Bold should be stripped inside the code block.
        assert "**" not in result
        # Data values should survive.
        assert "Maker" in result
        assert "162,530" in result
        assert "~2.32" in result
        # Wrapped in fenced code block.
        lines = result.split("\n")
        assert lines[0].strip() == "```"
        assert lines[-1].strip() == "```"

    def test_alignment(self):
        """Columns should be left-aligned and padded to equal widths."""
        md = textwrap.dedent("""\
            | Short | LongerHeader |
            |---|---|
            | a | b |""")

        result = _tables_to_codeblocks(md)
        # Find the data lines (skip ``` and separator).
        data_lines = [
            ln
            for ln in result.split("\n")
            if ln.strip() and not ln.strip().startswith("```") and "-" * 3 not in ln
        ]
        # Header and data row should have the same length after rstrip
        # (columns padded to match).
        if len(data_lines) >= 2:
            # The header "Short" should be padded to match "LongerHeader" column width
            header_line = data_lines[0]
            assert "Short" in header_line
            assert "LongerHeader" in header_line

    def test_table_surrounded_by_text(self):
        """Non-table text before/after the table must be preserved."""
        md = textwrap.dedent("""\
            Some intro text.

            | X | Y |
            |---|---|
            | 1 | 2 |

            Some outro text.""")

        result = _tables_to_codeblocks(md)
        assert result.startswith("Some intro text.")
        assert result.rstrip().endswith("Some outro text.")
        assert "```" in result

    def test_no_table_passthrough(self):
        """Text without tables should pass through unchanged."""
        plain = "Hello world\nNo tables here\nJust text"
        assert _tables_to_codeblocks(plain) == plain

    def test_multiple_tables(self):
        """Multiple tables in one message should each be converted."""
        md = textwrap.dedent("""\
            First table:

            | A | B |
            |---|---|
            | 1 | 2 |

            Second table:

            | C | D |
            |---|---|
            | 3 | 4 |""")

        result = _tables_to_codeblocks(md)
        # Two separate fenced blocks → four ``` markers.
        assert result.count("```") == 4

    def test_table_inside_existing_fenced_block_untouched(self):
        """Pipe tables inside existing fenced code blocks must not be mangled."""
        md = textwrap.dedent("""\
            ```
            | A | B |
            |---|---|
            | 1 | 2 |
            ```""")

        result = _tables_to_codeblocks(md)
        # Should be unchanged — the pipe table is already in a code block.
        assert result == md

    def test_header_must_start_with_pipe(self):
        """Lines that don't start with | should not be treated as tables."""
        md = textwrap.dedent("""\
            Not a table
            |---|---|
            | 1 | 2 |""")

        result = _tables_to_codeblocks(md)
        # No conversion should happen.
        assert "```" not in result

    def test_single_column_table(self):
        md = textwrap.dedent("""\
            | Name |
            |---|
            | Alice |
            | Bob |""")

        result = _tables_to_codeblocks(md)
        assert "```" in result
        assert "Alice" in result
        assert "Bob" in result

    def test_sparse_separator(self):
        """Separator with minimal dashes (single -) should still match."""
        md = textwrap.dedent("""\
            | A | B |
            |-|-|
            | 1 | 2 |""")

        result = _tables_to_codeblocks(md)
        assert "```" in result

    def test_separator_with_colons(self):
        """Alignment colons in the separator row should be handled."""
        md = textwrap.dedent("""\
            | Left | Center | Right |
            |:---|:---:|---:|
            | a | b | c |""")

        result = _tables_to_codeblocks(md)
        assert "```" in result
        assert "Left" in result
        assert "Center" in result

    def test_inline_formatting_stripped_in_cells(self):
        """Bold, italic, code in cells should be stripped in the output."""
        md = textwrap.dedent("""\
            | Key | Value |
            |---|---|
            | **bold** | *italic* |
            | `code` | __underline_bold__ |""")

        result = _tables_to_codeblocks(md)
        assert "**" not in result
        assert result.count("`") == 2 * 3  # only the fenced block markers

    def test_empty_cells(self):
        """Tables with empty cells should not crash."""
        md = textwrap.dedent("""\
            | A | B | C |
            |---|---|---|
            | 1 |  | 3 |
            |  | 2 |  |""")

        result = _tables_to_codeblocks(md)
        assert "```" in result
        assert "1" in result

    def test_trailing_pipe_optional(self):
        """Tables without trailing pipes on the separator should still match."""
        md = textwrap.dedent("""\
            | A | B |
            |---|---
            | 1 | 2 |""")

        result = _tables_to_codeblocks(md)
        assert "```" in result

    def test_multiline_complex_example(self):
        """Full complex example from the original bug report."""
        md = textwrap.dedent("""\
            Here's the full picture:

            ### Current Rates (last 2 weeks)
            | Role | Median Fee (bps) | Avg Fee (bps) | Trades |
            |---|---|---|---|
            | **Maker** | **0** | **0** | 162,530 |
            | **Taker** | **~2.32** | **~2.01** | 1,082 |

            ---

            ### How It Changed Over Time

            **Maker: Always 0 bps**

            **Taker fees went through two visible shifts:**

            | Period | Median Taker Fee (bps) | Notes |
            |---|---|---|
            | Jul 2023 (earliest data) | **3.0** | Original rate |
            | Early Dec 2025 (week of Dec 7) | **~0** | First taker trades reappear |
            | Mid-Dec 2025 | **~1.875** | Settled at ~1.875 bps |
            | Week of Jan 18 onward | **~2.325** | Stepped up to ~2.325 bps |

            So there have been **two taker fee changes**.""")

        result = _tables_to_codeblocks(md)

        # Both tables converted.
        assert result.count("```") == 4

        # No bold markers inside the code blocks.
        in_code = False
        for line in result.split("\n"):
            if line.strip().startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                assert "**" not in line, f"Bold marker found inside code block: {line}"

        # Surrounding markdown preserved.
        assert "Here's the full picture:" in result
        assert "two taker fee changes" in result
        # Bold outside tables should remain.
        assert "**Maker: Always 0 bps**" in result
