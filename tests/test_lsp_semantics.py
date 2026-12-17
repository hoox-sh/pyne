# Copyright (C) 2024-2026 jango_blockchained
#
# This file is part of pynescript.
#
# pynescript is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# pynescript is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with pynescript.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Regression tests for the scope-aware LSP semantic layer.

These cover the production-readiness fixes that are easy to regress:
version-gated lint rules, comment/string masking, stale-AST protection,
scope-aware navigation, and non-destructive formatting.
"""

from __future__ import annotations

from lsprotocol import types as lsp

from pynescript.ast.helper import parse
from pynescript.ast.linter import lint_script
from pynescript.langserver.analysis import build_symbol_index
from pynescript.langserver.features.completion import handle_completion
from pynescript.langserver.features.convert import handle_code_action
from pynescript.langserver.features.definitions import handle_definition
from pynescript.langserver.features.formatting import handle_formatting
from pynescript.langserver.features.formatting import handle_on_type_formatting
from pynescript.langserver.features.formatting import handle_range_formatting
from pynescript.langserver.features.highlight import handle_document_highlight
from pynescript.langserver.features.inlay_hints import handle_inlay_hints
from pynescript.langserver.features.references import handle_references
from pynescript.langserver.features.rename import handle_rename
from pynescript.langserver.features.signature_help import handle_signature_help
from pynescript.langserver.server import PynescriptLanguageServer
from pynescript.langserver.workspace import Workspace
from pynescript.langserver.workspace_index import WorkspaceIndex


def _completion(source: str, line: int, character: int) -> list[lsp.CompletionItem]:
    return list(
        handle_completion(
            lsp.CompletionParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///semantics.pine"),
                position=lsp.Position(line=line, character=character),
            ),
            source,
        ).items
    )


def _position_after(source: str, needle: str, occurrence: int = 1) -> lsp.Position:
    index = -1
    for _ in range(occurrence):
        index = source.find(needle, index + 1)
    assert index >= 0, needle
    line = source.count("\n", 0, index)
    start = source.rfind("\n", 0, index) + 1
    return lsp.Position(line=line, character=index - start + len(needle))


# ---------------------------------------------------------------------------
# Linter precision
# ---------------------------------------------------------------------------


class TestLinterPrecision:
    def test_v5_transp_is_not_w104(self) -> None:
        src = '//@version=5\nindicator("T")\nplot(close, transp=50)\n'
        assert "W104" not in [warning.code for warning in lint_script(src)]

    def test_v6_transp_is_w104(self) -> None:
        src = '//@version=6\nindicator("T")\nplot(close, transp=50)\n'
        warning = next(w for w in lint_script(src) if w.code == "W104")
        assert warning.column == 12
        assert warning.end_column == 19

    def test_v5_numeric_condition_is_not_w105(self) -> None:
        src = '//@version=5\nindicator("T")\nif 1\n    x = 2\n'
        assert "W105" not in [warning.code for warning in lint_script(src)]

    def test_comment_and_string_do_not_trigger_c001(self) -> None:
        src = """//@version=6
indicator("T")
// old_name = ta.sma(close, 14)
s = "old_name = ta.sma(close, 14)"
foo_bar = ta.sma(close, 14)
"""
        warnings = [w for w in lint_script(src) if w.code == "C001"]
        assert len(warnings) == 1
        assert warnings[0].line == 5

    def test_security_in_comment_or_string_is_not_w101(self) -> None:
        src = """//@version=5
indicator("T")
// security('NASDAQ:AAPL')
s = "security('NASDAQ:AAPL')"
x = security('NASDAQ:AAPL')
"""
        warnings = [w for w in lint_script(src) if w.code == "W101"]
        assert len(warnings) == 1
        assert warnings[0].line == 5


# ---------------------------------------------------------------------------
# Workspace freshness
# ---------------------------------------------------------------------------


class TestWorkspaceFreshness:
    def test_changed_source_invalidates_ast_until_reparse(self) -> None:
        workspace = Workspace()
        doc = workspace.put_document("file:///fresh.pine", '//@version=6\nindicator("T")\nx = 1\n')
        assert doc.valid_ast is not None

        workspace.update_document(
            "file:///fresh.pine",
            [lsp.TextDocumentContentChangeWholeDocument(text='//@version=6\nindicator("U")\n')],
            version=2,
            relint=False,
        )
        assert doc.valid_ast is None
        assert doc.valid_analysis is None
        # The old tree is retained for tests/debugging but never served.
        assert doc.ast is not None

    def test_parse_error_range_is_non_empty(self) -> None:
        workspace = Workspace()
        doc = workspace.put_document("file:///broken.pine", '//@version=6\nindicator("T")\nplot(ta.\n')
        diagnostics = workspace._lint_warnings_to_diagnostics(doc)
        error = next(d for d in diagnostics if d.code == "E001")
        assert error.range.end.character > error.range.start.character


class TestWorkspaceIndex:
    def test_search_closed_pine_files(self, tmp_path) -> None:
        (tmp_path / "a.pine").write_text(
            '//@version=6\nindicator("A")\nmyFunction() => 1\n',
            encoding="utf-8",
        )
        (tmp_path / "b.pyne").write_text(
            '//@version=6\nindicator("B")\nlength = 14\n',
            encoding="utf-8",
        )
        index = WorkspaceIndex([tmp_path])
        names = {symbol.name for symbol in index.search("my")}
        assert "myFunction" in names
        names = {symbol.name for symbol in index.search("length")}
        assert "length" in names

    def test_ignored_directories_are_not_scanned(self, tmp_path) -> None:
        ignored = tmp_path / "node_modules"
        ignored.mkdir()
        (ignored / "hidden.pine").write_text(
            '//@version=6\nindicator("H")\nsecretFunction() => 1\n',
            encoding="utf-8",
        )
        index = WorkspaceIndex([tmp_path])
        assert index.search("secret") == []


# ---------------------------------------------------------------------------
# Scope-aware completion / navigation
# ---------------------------------------------------------------------------


class TestCompletionSemantics:
    SOURCE = """//@version=6
indicator("T")
type Point
    float x
    float y
method dist(Point self, Point other) =>
    math.sqrt(self.x)
p = Point.new(1, 2)
q = Point.new(3, 4)
d = p.
"""

    def test_udt_member_completion(self) -> None:
        items = _completion(self.SOURCE, 9, 6)
        labels = {item.label for item in items}
        assert {"x", "y", "dist"}.issubset(labels)
        method = next(item for item in items if item.label == "dist")
        assert method.insert_text == "dist(${1:other})"

    def test_user_symbols_are_offered(self) -> None:
        items = _completion(self.SOURCE, 9, 4)
        labels = {item.label for item in items}
        assert {"Point", "p", "q", "dist"}.issubset(labels)

    def test_snippets_can_be_disabled(self) -> None:
        result = handle_completion(
            lsp.CompletionParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///semantics.pine"),
                position=lsp.Position(line=2, character=0),
            ),
            '//@version=6\nindicator("T")\nplot(ta.sma(close, 14))\n',
            snippets=False,
        )
        sma = next(item for item in result.items if item.label == "ta.sma")
        assert sma.insert_text_format == lsp.InsertTextFormat.PlainText
        assert "${" not in str(sma.insert_text)


class TestNavigationSemantics:
    SOURCE = """//@version=6
indicator("T")
x = 1
f() =>
    x = 2
    x
plot(x)
"""

    def test_definition_respects_shadowing_and_precise_range(self) -> None:
        result = handle_definition(
            lsp.DefinitionParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///nav.pine"),
                position=lsp.Position(line=5, character=4),
            ),
            self.SOURCE,
            "file:///nav.pine",
        )
        assert result
        location = result[0]
        assert location.range.start.line == 4
        assert location.range.start.character == 4
        assert location.range.end.character == 5

    def test_references_do_not_cross_scopes(self) -> None:
        result = handle_references(
            lsp.ReferenceParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///nav.pine"),
                position=lsp.Position(line=5, character=4),
                context=lsp.ReferenceContext(include_declaration=True),
            ),
            self.SOURCE,
            "file:///nav.pine",
        )
        assert [(loc.range.start.line, loc.range.start.character) for loc in result] == [(4, 4), (5, 4)]

    def test_highlight_does_not_cross_scopes(self) -> None:
        result = handle_document_highlight(
            lsp.DocumentHighlightParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///nav.pine"),
                position=lsp.Position(line=5, character=4),
            ),
            self.SOURCE,
        )
        assert len(result) == 2

    def test_rename_local_only(self) -> None:
        result = handle_rename(
            lsp.RenameParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///nav.pine"),
                position=lsp.Position(line=5, character=4),
                new_name="y",
            ),
            self.SOURCE,
            "file:///nav.pine",
        )
        assert result is not None
        edits = result.changes["file:///nav.pine"]
        assert [(edit.range.start.line, edit.new_text) for edit in edits] == [(4, "y"), (5, "y")]


# ---------------------------------------------------------------------------
# Formatting safety
# ---------------------------------------------------------------------------


def _format(source: str) -> list[lsp.TextEdit]:
    return list(
        handle_formatting(
            lsp.DocumentFormattingParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///fmt.pine"),
                options=lsp.FormattingOptions(tab_size=4, insert_spaces=True),
            ),
            source,
        )
        or []
    )


def _formatted(source: str) -> str:
    edits = _format(source)
    return source if not edits else edits[0].new_text


class TestFormattingSafety:
    def test_prose_comment_is_pretty_printed_in_place(self) -> None:
        source = '//@version=6\nindicator("T")\n// keep this comment\nx=1\n'
        text = _formatted(source)
        assert text == '//@version=6\nindicator("T")\n// keep this comment\nx = 1\n'
        assert _formatted(text) == text

    def test_prose_comment_trims_trailing_whitespace(self) -> None:
        source = '//@version=6\nindicator("T")\n// keep this comment   \nx=1   \n'
        text = _formatted(source)
        assert text == '//@version=6\nindicator("T")\n// keep this comment\nx = 1\n'
        assert _formatted(text) == text

    def test_format_wraps_long_lines_and_clears_c002(self) -> None:
        source = (
            '//@version=6\nindicator("T")\n'
            'plot(ta.sma(close, 14), title="This is a very very very very very very very very very very very long title line that needs wrapping", '
            "color=color.red, linewidth=2)\n"
        )
        assert any(w.code == "C002" for w in lint_script(source))
        text = _formatted(source)
        assert not any(w.code == "C002" for w in lint_script(text))
        assert max(len(line.rstrip()) for line in text.split("\n")) <= 120
        assert _formatted(text) == text
        # Semantics are preserved (AST equality ignoring comments).
        from pynescript.ast.helper import dump

        assert dump(parse(text)) == dump(parse(source))

    def test_format_wraps_long_ternary_and_comment(self) -> None:
        ternary = (
            '//@version=6\nindicator("T")\n'
            "x = close > open and high > low and volume > ta.sma(volume, 20) "
            "? ta.sma(close, 14) + ta.ema(close, 21) + ta.wma(close, 34) "
            ": ta.rsi(close, 14) - ta.atr(14) - ta.stdev(close, 20)\nplot(x)\n"
        )
        text = _formatted(ternary)
        assert not any(w.code == "C002" for w in lint_script(text))
        assert _formatted(text) == text

        comment = '//@version=6\nindicator("T")\n// ' + ("word " * 40).rstrip() + "\nplot(close)\n"
        wrapped_comment = _formatted(comment)
        assert not any(w.code == "C002" for w in lint_script(wrapped_comment))
        assert wrapped_comment.count("// ") >= 2
        assert _formatted(wrapped_comment) == wrapped_comment

    def test_format_keeps_unbreakable_long_string_unchanged(self) -> None:
        long_title = "x" * 130
        source = f'//@version=6\nindicator("T")\nplot(close, title="{long_title}")\n'
        text = _formatted(source)
        assert long_title in text
        assert _formatted(text) == text
        # The long string literal itself remains over 120 (documented exception).
        assert any(w.code == "C002" for w in lint_script(text))

    def test_format_adds_final_newline_for_c004(self) -> None:
        source = '//@version=6\nindicator("T")\nx=1'
        assert any(w.code == "C004" for w in lint_script(source))
        text = _formatted(source)
        assert text.endswith("\n")
        assert not any(w.code == "C004" for w in lint_script(text))

    def test_trailing_block_and_hash_comments_round_trip(self) -> None:
        samples = [
            '//@version=6\nindicator("T")\nplot(ta.sma(close,14)) // trailing\n',
            '//@version=6\nindicator("T")\nx = close /* mid */ + open\n',
            '//@version=6\nindicator("T")\n/* block\n   note */\nx=1\n',
            '//@version=6\nindicator("T")\n# hash note\nx=close+1\n',
            '//@version=6\nindicator("T")\nf(x) =>\n    // note\n    x\n',
        ]
        for source in samples:
            once = _formatted(source)
            assert "//@version=6" in once
            assert _formatted(once) == once
        trailing = _formatted(samples[0])
        assert "plot(ta.sma(close, 14))  // trailing" in trailing
        inline = _formatted(samples[1])
        assert "close /* mid */ + open" in inline
        block = _formatted(samples[2])
        assert "/* block\n   note */" in block
        hashed = _formatted(samples[3])
        assert "# hash note" in hashed
        nested = _formatted(samples[4])
        assert "// note" in nested
        assert "f(x) =>" in nested

    def test_multiline_string_spaces_are_preserved(self) -> None:
        source = '//@version=6\nindicator("T")\ns = """\na   \nb\n"""\n// note\nplot(close)   \n'
        edits = _format(source)
        assert len(edits) == 1
        assert "a   \nb" in edits[0].new_text
        assert "// note" in edits[0].new_text
        assert edits[0].new_text.rstrip("\n").endswith("plot(close)")

    def test_range_formatting_with_comments_trims_only_the_range(self) -> None:
        source = '//@version=6\nindicator("T")\n// note\nplot(close)   \nplot(open)   \n'
        edits = handle_range_formatting(
            lsp.DocumentRangeFormattingParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///fmt.pine"),
                range=lsp.Range(start=lsp.Position(line=4, character=0), end=lsp.Position(line=4, character=0)),
                options=lsp.FormattingOptions(tab_size=4, insert_spaces=True),
            ),
            source,
        )
        assert edits
        assert edits[0].new_text == "plot(open)"

    def test_on_type_formatting_with_comments_trims_previous_line(self) -> None:
        source = '//@version=6\nindicator("T")\n// note\nplot(close)   \n'
        edits = handle_on_type_formatting(
            lsp.DocumentOnTypeFormattingParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///fmt.pine"),
                position=lsp.Position(line=4, character=0),
                ch="\n",
                options=lsp.FormattingOptions(tab_size=4, insert_spaces=True),
            ),
            source,
        )
        assert edits
        assert edits[0].new_text == "plot(close)"

    def test_preserved_annotations_still_format(self) -> None:
        source = '//@version=6\nindicator("T")\n//@function docs\nf(x) => x\n'
        edits = handle_formatting(
            lsp.DocumentFormattingParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///fmt.pine"),
                options=lsp.FormattingOptions(tab_size=4, insert_spaces=True),
            ),
            source,
        )
        assert edits
        assert "//@function docs" in edits[0].new_text


# ---------------------------------------------------------------------------
# Signature / inlay / semantic details
# ---------------------------------------------------------------------------


class TestSignatureAndInlaySemantics:
    def test_unknown_receiver_does_not_fall_back_to_builtin(self) -> None:
        source = '//@version=6\nindicator("T")\nobj.sma(close, 14)\n'
        result = handle_signature_help(
            lsp.SignatureHelpParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///sig.pine"),
                position=_position_after(source, "obj.sma(close,"),
            ),
            source,
        )
        assert result is None

    def test_inlay_hints_are_range_filtered(self) -> None:
        source = '//@version=6\nindicator("T")\nplot(ta.sma(close, 14))\nplot(ta.ema(close, 14))\n'
        hints = handle_inlay_hints(
            lsp.InlayHintParams(
                text_document=lsp.TextDocumentIdentifier(uri="file:///ih.pine"),
                range=lsp.Range(
                    start=lsp.Position(line=3, character=0),
                    end=lsp.Position(line=4, character=0),
                ),
            ),
            source,
        )
        assert hints is not None
        assert {hint.position.line for hint in hints} == {3}

    def test_symbol_index_infers_collection_element_type(self) -> None:
        source = """//@version=6
indicator("T")
a = array.new<float>(3, 0.0)
x = array.get(a, 0)
m = map.new<string, float>()
y = map.get(m, "a")
"""
        index = build_symbol_index(parse(source), source)
        assert index.resolve("a").type_label == "array<float>"
        assert index.resolve("x").type_label == "float"
        assert index.resolve("m").type_label == "map<string, float>"
        assert index.resolve("y").type_label == "float"

    def test_symbol_index_infers_udt_field_type(self) -> None:
        source = """//@version=6
indicator("T")
type Point
    float x
p = Point.new(1)
y = p.x
"""
        index = build_symbol_index(parse(source), source)
        symbol = index.resolve("y")
        assert symbol is not None
        assert symbol.type_label == "float"


# ---------------------------------------------------------------------------
# Opt-in semantic diagnostics
# ---------------------------------------------------------------------------


_SEMANTIC_SOURCE = """//@version=6
indicator("T")

type Point
    float x
    float y

enum Side
    Buy
    Sell

add(a, b) => a + b
addDefault(a, b = 2) => a + b

method describe(Point self) =>
    str.tostring(self.x)

p = Point.new(1.0, 2.0)
ok = p.x + p.y
badField = p.distnace
badEnum = Side.Selll
missing = add(1)
tooMany = add(1, 2, 3)
typoKwarg = add(1, lenght=2)
defaulted = addDefault(1)
builtin = ta.sma(close)
methodCall = p.describe(1)
plot(ok)
"""


def _semantic_diagnostics(*, enabled: bool) -> list[lsp.Diagnostic]:
    workspace = Workspace(style_diagnostics=False, semantic_diagnostics=enabled)
    workspace.put_document("file:///semantics.pine", _SEMANTIC_SOURCE)
    return workspace.get_all_diagnostics()["file:///semantics.pine"]


class TestSemanticDiagnostics:
    def test_off_by_default(self) -> None:
        assert not [diag for diag in _semantic_diagnostics(enabled=False) if str(diag.code).startswith("S")]

    def test_unknown_udt_member(self) -> None:
        diagnostic = next(diag for diag in _semantic_diagnostics(enabled=True) if diag.code == "S001")
        assert "distnace" in diagnostic.message
        assert "Point" in diagnostic.message
        assert diagnostic.range.start.line == 19
        assert diagnostic.range.start.character == _SEMANTIC_SOURCE.split("\n")[19].index("distnace")

    def test_semantic_ranges_are_utf16(self) -> None:
        """A non-BMP character before the squiggle must not shift the range."""
        source = '//@version=6\ntype P\n    float x\np = P.new()\ny = "🚀" + p.bad\n'
        workspace = Workspace(style_diagnostics=False, semantic_diagnostics=True)
        workspace.put_document("file:///utf16-sem.pine", source)
        diagnostic = next(d for d in workspace.get_all_diagnostics()["file:///utf16-sem.pine"] if d.code == "S001")
        line = source.split("\n")[4]
        codepoint = line.index("bad")
        # 🚀 is U+1F680, one Python code point and two UTF-16 units.
        assert diagnostic.range.start.character == codepoint + 1
        assert diagnostic.range.end.character == codepoint + 1 + len("bad")

    def test_unknown_enum_member(self) -> None:
        messages = [diag.message for diag in _semantic_diagnostics(enabled=True) if diag.code == "S001"]
        assert any("Selll" in message and "Side" in message for message in messages)

    def test_user_function_arity(self) -> None:
        messages = [diag.message for diag in _semantic_diagnostics(enabled=True) if diag.code == "S002"]
        assert any("missing required argument" in message and "'b'" in message for message in messages)
        assert any("expects at most 2" in message for message in messages)
        assert any("no parameter named 'lenght'" in message for message in messages)

    def test_valid_calls_and_builtins_are_quiet(self) -> None:
        diagnostics = [diag for diag in _semantic_diagnostics(enabled=True) if diag.code == "S002"]
        messages = " ".join(diag.message for diag in diagnostics)
        assert "addDefault" not in messages
        assert "ta.sma" not in messages
        assert "describe" not in messages

    def test_known_fields_and_enum_members_are_quiet(self) -> None:
        messages = " ".join(diag.message for diag in _semantic_diagnostics(enabled=True))
        assert "p.x" not in messages
        assert "'Buy'" not in messages


_QUALIFIER_SOURCE = """//@version=6
indicator("T")
simple int a = 1
b = a + 2
c = a + close
d = close + na
e = 1 + na
branch = bar_index > 0 ? 1 : 2
g = true ? na : close
h = true ? na : 1
bare = na
float adopted = na
simple float z = na
series float ok = close
simple float bad = close
const int n = bar_index
const int fixed = 1
fixed := close
ma = math.abs(1)
drift = math.abs(close)
ratio = 1 / 2
lag = close[1]
need_simple(simple int length) => length
need_simple(close)
need_simple(14)
"""


class TestQualifierPropagation:
    """Series contamination and ``na`` context, matching Pine's qualifier lattice."""

    def _index(self):
        return build_symbol_index(parse(_QUALIFIER_SOURCE), _QUALIFIER_SOURCE)

    def test_series_contaminates_simple(self) -> None:
        index = self._index()
        assert index.resolve("a").type_label == "simple int"
        assert index.resolve("b").type_label == "simple int"
        assert index.resolve("c").type_label == "series float"
        assert index.resolve("branch").type_label == "series int"
        assert index.resolve("lag").type_label == "series float"

    def test_na_adopts_context(self) -> None:
        index = self._index()
        assert index.resolve("d").type_label == "series float"
        assert index.resolve("e").type_label == "const int"
        assert index.resolve("g").type_label == "series float"
        assert index.resolve("h").type_label == "const int"
        assert index.resolve("adopted").type_label == "series float"
        assert index.resolve("z").type_label == "simple float"
        assert index.resolve("bare").type_label == "na"

    def test_user_function_return_uses_parameter_qualifiers(self) -> None:
        source = """//@version=6
indicator("T")
add_close(simple int length) => length + close
y = add_close(14)
keep(simple int length) => length + 1
z = keep(14)
"""
        index = build_symbol_index(parse(source), source)
        assert index.resolve("y").type_label == "series float"
        assert index.resolve("z").type_label == "simple int"

    def test_const_math_and_division(self) -> None:
        index = self._index()
        assert index.resolve("ma").type_label == "const float"
        assert index.resolve("drift").type_label == "series float"
        assert index.resolve("ratio").type_label == "const float"
        assert index.resolve("ok").type_label == "series float"

    def test_var_bindings_are_series_qualified(self) -> None:
        source = """//@version=6
indicator("T")
var float acc = 0.0
varip int n = 0
acc := close
n := bar_index
"""
        index = build_symbol_index(parse(source), source)
        assert index.resolve("acc").type_label == "series float"
        assert index.resolve("n").type_label == "series int"
        workspace = Workspace(style_diagnostics=False, semantic_diagnostics=True)
        workspace.put_document("file:///var.pine", source)
        diagnostics = workspace.get_all_diagnostics()["file:///var.pine"]
        assert not [diag for diag in diagnostics if diag.code == "S003"]

    def test_input_source_is_numeric_series_value(self) -> None:
        source = """//@version=6
indicator("T")
src = input.source(close, "Source")
var float acc = 0.0
acc := src
float point = src
"""
        index = build_symbol_index(parse(source), source)
        assert index.resolve("src").type_label == "input float"
        workspace = Workspace(style_diagnostics=False, semantic_diagnostics=True)
        workspace.put_document("file:///input.pine", source)
        diagnostics = workspace.get_all_diagnostics()["file:///input.pine"]
        assert not [diag for diag in diagnostics if diag.code == "S003"]

    def test_doc_prose_arrow_is_not_a_return_type(self) -> None:
        source = """//@version=6
indicator("T")
var label tag = na
if barstate.islast
    tag := label.new(bar_index, high, "Label")
"""
        index = build_symbol_index(parse(source), source)
        assert index.resolve("tag").type_label == "series label"
        workspace = Workspace(style_diagnostics=False, semantic_diagnostics=True)
        workspace.put_document("file:///label.pine", source)
        diagnostics = workspace.get_all_diagnostics()["file:///label.pine"]
        assert not [diag for diag in diagnostics if diag.code == "S003"]

    def test_diagnostics_for_weak_qualifier_and_bare_na(self) -> None:
        workspace = Workspace(style_diagnostics=False, semantic_diagnostics=True)
        workspace.put_document("file:///qual.pine", _QUALIFIER_SOURCE)
        diagnostics = workspace.get_all_diagnostics()["file:///qual.pine"]
        mismatches = [diag.message for diag in diagnostics if diag.code == "S003"]
        na_notes = [diag.message for diag in diagnostics if diag.code == "S004"]
        assert any("series float" in message and "simple float" in message for message in mismatches)
        assert any("series int" in message and "const int" in message for message in mismatches)
        assert any("simple int" in message and "series float" in message for message in mismatches)
        assert any("Cannot determine the type of 'na'" in message for message in na_notes)
        quiet = " ".join(mismatches)
        assert "series float ok" not in quiet
        assert "'const int' is required" in quiet
        # ``fixed := close`` is the const reassignment; ``const int n = bar_index`` is separate.
        assert sum("const int" in message for message in mismatches) >= 2


class TestSeriesSimpleSemanticTokens:
    def test_legend_and_emitted_types_match_the_extension(self) -> None:
        from pynescript.langserver.config import semantic_token_types
        from pynescript.langserver.features.semantic_tokens import handle_semantic_tokens

        legend = semantic_token_types()
        assert legend[-2:] == ("series", "simple")
        source = """//@version=6
indicator("T")
simple int length = 14
series float x = close
y = length + open
"""
        result = handle_semantic_tokens(
            lsp.SemanticTokensParams(text_document=lsp.TextDocumentIdentifier(uri="file:///tok.pine")),
            source,
        )
        assert result is not None
        lines = source.split("\n")
        found: dict[str, str] = {}
        line = 0
        column = 0
        data = result.data
        for index in range(0, len(data), 5):
            line += data[index]
            column = data[index + 1] if data[index] else column + data[index + 1]
            length = data[index + 2]
            token_type = legend[data[index + 3]]
            text = lines[line][column : column + length]
            found[f"{line}:{text}"] = token_type
        assert found["2:simple"] == "simple"
        assert found["2:length"] == "simple"
        assert found["3:series"] == "series"
        assert found["3:x"] == "series"
        assert found["3:close"] == "series"
        assert found["4:y"] == "series"
        assert found["4:length"] == "simple"
        assert found["4:open"] == "series"


# ---------------------------------------------------------------------------
# W104 / W105 quick fixes
# ---------------------------------------------------------------------------


def _apply_action(source: str, action: lsp.CodeAction) -> str:
    document_changes = action.edit.document_changes or []
    edits = document_changes[0].edits
    assert isinstance(edits, list)
    lines = source.split("\n")

    def offset(position: lsp.Position) -> int:
        return sum(len(text) + 1 for text in lines[: position.line]) + position.character

    edit = edits[0]
    return source[: offset(edit.range.start)] + edit.new_text + source[offset(edit.range.end) :]


def _actions_for(source: str) -> list[lsp.CodeAction]:
    tree = parse(source)
    warnings = lint_script(source, tree=tree)
    params = lsp.CodeActionParams(
        text_document=lsp.TextDocumentIdentifier(uri="file:///fixes.pine"),
        range=lsp.Range(start=lsp.Position(line=0, character=0), end=lsp.Position(line=0, character=0)),
        context=lsp.CodeActionContext(diagnostics=[]),
    )
    return handle_code_action(params, source, warnings, tree=tree)


class TestQuickFixes:
    def test_w101_rewrites_security(self) -> None:
        source = '//@version=6\nindicator("T")\nx = security("NASDAQ:AAPL", "D", close)\n'
        action = next(a for a in _actions_for(source) if a.title == "Use request.security()")
        fixed = _apply_action(source, action)
        assert 'x = request.security("NASDAQ:AAPL", "D", close)' in fixed

    def test_w104_removes_middle_argument(self) -> None:
        source = '//@version=6\nindicator("T")\nplot(close, transp=20, color=color.red)\n'
        action = next(a for a in _actions_for(source) if a.title == "Remove removed v6 argument")
        fixed = _apply_action(source, action)
        assert fixed == '//@version=6\nindicator("T")\nplot(close, color=color.red)\n'

    def test_w104_removes_last_argument(self) -> None:
        source = '//@version=6\nindicator("T")\nplot(close, transp=20)\n'
        action = next(a for a in _actions_for(source) if a.title == "Remove removed v6 argument")
        assert _apply_action(source, action) == '//@version=6\nindicator("T")\nplot(close)\n'

    def test_w104_removes_strategy_when(self) -> None:
        source = '//@version=6\nstrategy("T")\nstrategy.entry("L", strategy.long, when = close > open)\n'
        action = next(a for a in _actions_for(source) if a.title == "Remove removed v6 argument")
        fixed = _apply_action(source, action)
        assert fixed == '//@version=6\nstrategy("T")\nstrategy.entry("L", strategy.long)\n'

    def test_w104_refuses_to_delete_a_comment(self) -> None:
        source = '//@version=6\nindicator("T")\nplot(close, transp=20, // keep\n     color=color.red)\n'
        titles = [action.title for action in _actions_for(source)]
        assert "Remove removed v6 argument" not in titles

    def test_w104_absent_on_v5(self) -> None:
        source = '//@version=5\nindicator("T")\nplot(close, transp=20)\n'
        assert "Remove removed v6 argument" not in [action.title for action in _actions_for(source)]

    def test_w105_compares_with_zero(self) -> None:
        source = '//@version=6\nindicator("T")\nif 1\n    x = 2\n'
        action = next(a for a in _actions_for(source) if a.title == "Compare numeric condition with 0")
        assert _apply_action(source, action) == '//@version=6\nindicator("T")\nif 1 != 0\n    x = 2\n'

    def test_w105_ternary_literal(self) -> None:
        source = '//@version=6\nindicator("T")\ny = 1 ? 2 : 3\n'
        action = next(a for a in _actions_for(source) if a.title == "Compare numeric condition with 0")
        assert _apply_action(source, action) == '//@version=6\nindicator("T")\ny = 1 != 0 ? 2 : 3\n'

    def test_c002_format_keeps_prose_comments(self) -> None:
        source = (
            '//@version=6\nindicator("T")   \n// keep this comment\n'
            'plot(close, title="t", color=color.red, linewidth=2, style=plot.style_line, trackprice=true, histbase=0.0, display=display.none)   \n'
        )
        action = next(action for action in _actions_for(source) if action.title == "Format document")
        text = _apply_action(source, action)
        assert "// keep this comment" in text
        assert 'indicator("T")\n' in text
        assert "plot(" in text
        assert not any(w.code == "C002" for w in lint_script(text))

    def test_c002_format_not_offered_when_c002_remains(self) -> None:
        long_title = "x" * 130
        source = f'//@version=6\nindicator("T")\nplot(close, title="{long_title}")\n'
        actions = _actions_for(source)
        assert not any(action.title == "Format document" for action in actions)


# ---------------------------------------------------------------------------
# UTF-16 position handling
# ---------------------------------------------------------------------------


class TestUtf16Positions:
    def test_incremental_edit_after_emoji(self) -> None:
        source = 'x = "🚀" + 1\n'
        workspace = Workspace(style_diagnostics=False)
        workspace.put_document("file:///utf16.pine", source)
        # LSP counts UTF-16 code units: the emoji occupies two, so the literal
        # `1` starts at column 11 (Python index 10).
        workspace.update_document(
            "file:///utf16.pine",
            [
                lsp.TextDocumentContentChangePartial(
                    range=lsp.Range(
                        start=lsp.Position(line=0, character=11),
                        end=lsp.Position(line=0, character=12),
                    ),
                    text="2",
                )
            ],
            version=2,
        )
        assert workspace.get_source("file:///utf16.pine") == 'x = "🚀" + 2\n'

    def test_diagnostic_columns_are_utf16(self) -> None:
        source = '//@version=6\nindicator("T")\nplot(close, title="🚀", transp=20)\n'
        workspace = Workspace(style_diagnostics=False)
        workspace.put_document("file:///utf16.pine", source)
        diagnostic = next(diag for diag in workspace.get_all_diagnostics()["file:///utf16.pine"] if diag.code == "W104")
        line = source.split("\n")[2]
        assert diagnostic.range.start.character == line.index("transp") + 1

    def test_crlf_edit_does_not_consume_carriage_return(self) -> None:
        source = "plot(close)\r\nplot(open)\r\n"
        workspace = Workspace(style_diagnostics=False)
        workspace.put_document("file:///crlf.pine", source)
        workspace.update_document(
            "file:///crlf.pine",
            [
                lsp.TextDocumentContentChangePartial(
                    range=lsp.Range(
                        start=lsp.Position(line=0, character=11),
                        end=lsp.Position(line=0, character=11),
                    ),
                    text=" ",
                )
            ],
            version=2,
        )
        assert workspace.get_source("file:///crlf.pine") == "plot(close) \r\nplot(open)\r\n"

    def test_server_hover_and_completion_after_emoji(self) -> None:
        source = '//@version=6\nindicator("T")\nvalue = 14\ns = "🚀" + str.tostring(value)\nplot(s)\n'
        line = source.split("\n")[3]
        codepoint = line.index("value")
        utf16 = codepoint + 1
        server = PynescriptLanguageServer()
        server.text_document_publish_diagnostics = lambda _params: None  # type: ignore[method-assign]
        try:
            server.protocol.fm.features[lsp.TEXT_DOCUMENT_DID_OPEN](
                lsp.DidOpenTextDocumentParams(
                    text_document=lsp.TextDocumentItem(
                        uri="file:///utf16.pine",
                        language_id="pine",
                        version=1,
                        text=source,
                    )
                )
            )
            hover = server.protocol.fm.features[lsp.TEXT_DOCUMENT_HOVER](
                lsp.HoverParams(
                    text_document=lsp.TextDocumentIdentifier(uri="file:///utf16.pine"),
                    position=lsp.Position(line=3, character=utf16),
                )
            )
            assert hover is not None
            assert hover.range is not None
            assert hover.range.start.character == utf16
            assert hover.range.end.character == utf16 + len("value")

            completion = server.protocol.fm.features[lsp.TEXT_DOCUMENT_COMPLETION](
                lsp.CompletionParams(
                    text_document=lsp.TextDocumentIdentifier(uri="file:///utf16.pine"),
                    position=lsp.Position(line=3, character=utf16 + len("val")),
                )
            )
            assert "value" in [item.label for item in completion.items]

            tokens = server.protocol.fm.features[lsp.TEXT_DOCUMENT_SEMANTIC_TOKENS_FULL](
                lsp.SemanticTokensParams(
                    text_document=lsp.TextDocumentIdentifier(uri="file:///utf16.pine"),
                )
            )
            assert tokens is not None
            decoded: list[tuple[int, int, int]] = []
            line_no = 0
            column = 0
            data = tokens.data
            for index in range(0, len(data), 5):
                line_no += data[index]
                column = data[index + 1] if data[index] else column + data[index + 1]
                decoded.append((line_no, column, data[index + 2]))
            assert (3, utf16, len("value")) in decoded
        finally:
            for task in list(server._pending_diag_tasks.values()):
                if not task.done():
                    task.cancel()
            server._diag_executor.shutdown(wait=False, cancel_futures=True)
