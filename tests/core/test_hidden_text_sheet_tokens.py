"""Conformance checks for the sheet scanner and selector cascade."""

import time

import pytest

from dead_letter.core._html_parser import parse_html
from dead_letter.core.hidden_text import (
    _sheet_rules,
    _specificity,
    _split_declarations,
    matched_sheet_styles,
)


@pytest.mark.parametrize(("selector", "specificity"), [
    (r".chapter\.one", (0, 1, 0)),
    (r".\63 hapter", (0, 1, 0)),
    (r".chapter\:\:before", (0, 1, 0)),
    (r"#\78 ", (1, 0, 0)),
    ('[title="Index:: A,B"]', (0, 1, 0)),
    ("li:nth-child(2n of :where(.entry), #index)", (1, 1, 1)),
    ("li:nth-last-child(odd of .entry, :is(article, section.note))", (0, 2, 2)),
])
def test_selector_specificity(selector, specificity):
    assert _specificity(selector) == specificity


@pytest.mark.parametrize("value", [
    r'"part\";two"',
    '"part\\\ntwo"',
    '"part<!--two-->"',
    r'u\72 l(art;one.svg)',
    'url(art/*one.svg)',
    'url(art"one.svg)',
    'fn([{a;b}])',
    'fn(})',
    '[}]',
    '{one;two}',
])
def test_declaration_boundaries(value):
    body = f"--art:{value};color:blue"
    assert _split_declarations(body) == [f"--art:{value}", "color:blue"]
    assert _sheet_rules(f"<!--p{{{body}}}-->") == [("p", body)]


@pytest.mark.parametrize(("sheet", "applies"), [
    ('<style type="TEXT/CSS">p{color:blue}</style>', True),
    ('<style type=" text/css">p{color:blue}</style>', False),
    ('<template><style>p{color:blue}</style></template>', False),
    ('<math><style>p{color:blue}</style></math>', False),
    ('<math><mi><style>p{color:blue}</style></mi></math>', True),
    ('<svg><style>p{color:blue}</style></svg>', True),
    ('<style title="day"></style><style title="night">p{color:blue}</style>', False),
    ('<style title="day"></style><style title="day">p{color:blue}</style>', True),
])
def test_applicable_sheet(sheet, applies):
    tree = parse_html(sheet + "<p>Index</p>")
    assert (tree.css_first("p").mem_id in matched_sheet_styles(tree)) == applies


def test_long_string_boundaries():
    value = '"' + "page;" * 40_000 + '"'
    start = time.perf_counter()
    test_declaration_boundaries(value)
    assert time.perf_counter() - start < 2.0


def test_rule_prelude_boundaries():
    tree = parse_html(
        "<style>@import url(art/*); @foo (a;b) {} "
        "p{color:red}} p{color:blue}</style><p>Index</p>"
    )
    assert matched_sheet_styles(tree)[tree.css_first("p").mem_id] == "color:red"


@pytest.mark.parametrize("prefix", ['@import "a;b";', '@media print{p{x:"}"}}', '@foo (a;b) {}'])
@pytest.mark.parametrize("separator", ["", ";"])
def test_rule_after_at_rule(prefix, separator):
    rules = _sheet_rules(prefix + separator + ".note{color:blue}")
    assert rules == [(separator + ".note", "color:blue")]


def test_selector_budget_before_normalization(monkeypatch):
    import dead_letter.core.hidden_text as css

    def unexpected(selector):
        pytest.fail("over-budget list reached selector normalization")

    monkeypatch.setattr(css, "_normalized_selector", unexpected)
    tree = parse_html("<style>" + "p," * 100_000 + "p{color:red}</style><p>Index</p>")
    assert matched_sheet_styles(tree) == {}
