"""Pricing layout in the admin console: each config card sits above its own table.

REPORTED (2026-12-15): the "Usage & cost" tab stacked BOTH pricing editors above
BOTH tables — model-price card, default-price card, then #costs-defaults,
#costs-unpriced and #costs-table. The operator could not tell which card wrote
which table, and #costs-unpriced sat under the wrong table. The pairing is now:

  h2 Pricing (USD per 1M units)
  model price card      (#c-model, #c-unit, #c-in, #c-out, #c-cached, #c-save)
  p#costs-unpriced
  table#costs-table
  h2 Default prices by model type
  p#cost-defaults-note
  default price card    (#cd-type, #cd-unit, #cd-in, #cd-out, #cd-cached, #cd-save)
  table#costs-defaults

Pinned here as source-shape assertions over the checked-in admin.html (same
house style as tests/test_audit_20261110_ui.py and tests/test_usage_sort.py):
no browser/network dependency, no exact indentation/whitespace coupling, and
comments are stripped before matching so commented-out markup cannot satisfy a pin.
"""

from __future__ import annotations

import re
from pathlib import Path

ADMIN = Path(__file__).resolve().parents[1] / "src" / "pcai_llm" / "ui" / "admin.html"

PRICING_HEADING = "Pricing (USD per 1M units)"
DEFAULTS_HEADING = "Default prices by model type"
LEDGER_HEADING = "Recent usage (ledger)"

MODEL_FIELDS = ("c-model", "c-unit", "c-in", "c-out", "c-cached")
DEFAULT_FIELDS = ("cd-type", "cd-unit", "cd-in", "cd-out", "cd-cached")
MODEL_CARD_IDS = MODEL_FIELDS + ("c-save",)
DEFAULT_CARD_IDS = DEFAULT_FIELDS + ("cd-save",)

EXPECTED_TAGS = {
    "c-model": "select",
    "c-unit": "select",
    "c-in": "input",
    "c-out": "input",
    "c-cached": "input",
    "c-save": "button",
    "cd-type": "select",
    "cd-unit": "select",
    "cd-in": "input",
    "cd-out": "input",
    "cd-cached": "input",
    "cd-save": "button",
    "costs-unpriced": "p",
    "cost-defaults-note": "p",
    "costs-table": "table",
    "costs-defaults": "table",
}


def _read() -> str:
    return ADMIN.read_text(encoding="utf-8")


_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_HEADING_RE = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1>", re.IGNORECASE | re.DOTALL)
_DIV_OPEN_RE = re.compile(r"<div\b[^>]*>", re.IGNORECASE)
_CLASS_ATTR_RE = re.compile(r'(?<![\w-])class\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE)


def _strip_comments(raw: str) -> str:
    return _COMMENT_RE.sub("", raw)


def _tab_usage(src: str) -> str:
    """Inner HTML of <section id="tab-usage">, with HTML comments removed."""
    m = re.search(r'<section\b[^>]*\bid\s*=\s*["\']tab-usage["\'][^>]*>', src, re.IGNORECASE)
    assert m, 'admin.html: <section id="tab-usage"> not found'
    start = m.end()
    depth = 1
    for t in re.finditer(r"<(/?)section\b[^>]*>", src[start:], re.IGNORECASE):
        if t.group(1):
            depth -= 1
            if depth == 0:
                return _strip_comments(src[start : start + t.start()])
        else:
            depth += 1
    raise AssertionError("admin.html: #tab-usage <section> is never closed")


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", _TAG_RE.sub(" ", text)).strip()


def _headings(html_text: str) -> list[tuple[int, int, str]]:
    return [(m.start(), m.end(), _normalise(m.group(2))) for m in _HEADING_RE.finditer(html_text)]


def _heading(html_text: str, prefix: str) -> tuple[int, int, str]:
    found = [h for h in _headings(html_text) if h[2].startswith(prefix)]
    assert len(found) == 1, (
        f"admin.html: expected exactly one heading starting {prefix!r}, found {[h[2] for h in found]!r}"
    )
    return found[0]


def _pricing_region() -> str:
    """#tab-usage sliced from the Pricing heading to the Recent-usage heading."""
    tab = _tab_usage(_read())
    pricing = _heading(tab, PRICING_HEADING)
    ledger = _heading(tab, LEDGER_HEADING)
    assert pricing[0] < ledger[0], f"{PRICING_HEADING!r} must precede {LEDGER_HEADING!r} inside #tab-usage"
    return tab[pricing[0] : ledger[0]]


def _id_pattern(element_id: str) -> str:
    """Match a real id attribute (never data-id=), in either quote style."""
    return r'(?<![\w-])id\s*=\s*["\']' + re.escape(element_id) + r'["\']'


def _find_element(html_text: str, element_id: str) -> tuple[int, str]:
    """(offset, lowercase tag name) of the opening tag carrying this id."""
    m = re.search(r"<([a-zA-Z][\w:-]*)\b[^>]*?" + _id_pattern(element_id), html_text)
    assert m, f"admin.html: no element with id={element_id!r} in the pricing region"
    return m.start(), m.group(1).lower()


def _id_count(src: str, element_id: str) -> int:
    return len(re.findall(_id_pattern(element_id), src))


def _positions(region: str) -> dict[str, int]:
    return {eid: _find_element(region, eid)[0] for eid in EXPECTED_TAGS}


def _div_end(html_text: str, open_start: int) -> int:
    depth = 0
    for m in re.finditer(r"<(/?)div\b[^>]*>", html_text[open_start:], re.IGNORECASE):
        if m.group(1):
            depth -= 1
            if depth == 0:
                return open_start + m.end()
        else:
            depth += 1
    raise AssertionError(f"admin.html: <div> at offset {open_start} is never closed")


def _cards(html_text: str) -> list[tuple[int, int]]:
    """(start, end) spans of every <div class="card ..."> in source order."""
    cards: list[tuple[int, int]] = []
    for m in _DIV_OPEN_RE.finditer(html_text):
        cls = _CLASS_ATTR_RE.search(m.group(0))
        if cls and "card" in cls.group(1).split():
            cards.append((m.start(), _div_end(html_text, m.start())))
    return cards


def _contains(span: tuple[int, int], offset: int) -> bool:
    return span[0] <= offset < span[1]


def _closing_tag_end(html_text: str, start: int, tag: str) -> int:
    m = re.compile(rf"</{tag}\s*>", re.IGNORECASE).search(html_text, start)
    assert m, f"admin.html: <{tag}> at offset {start} is never closed"
    return m.end()


def _js_block(src: str, marker: str) -> str:
    """Extract the balanced-brace JS block starting at `marker`."""
    assert marker in src, f"admin.html: JS marker not found: {marker!r}"
    i = src.index(marker)
    j = src.find("{", i)
    assert j != -1, f"admin.html: no opening brace after {marker!r}"
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i : k + 1]
    raise AssertionError(f"admin.html: unclosed JS block from {marker!r}")


# ---------------------------------------------------------------------------
# The target DOM order: card -> table, per section, with notes in their section
# ---------------------------------------------------------------------------


def test_model_price_card_sits_above_its_table() -> None:
    region = _pricing_region()
    pricing = _heading(region, PRICING_HEADING)
    pos = _positions(region)
    cards = _cards(region)
    assert len(cards) >= 2, (
        f"expected the model + default config cards in the pricing region, found {len(cards)} .card block(s)"
    )
    model_card = cards[0]
    assert pricing[1] <= model_card[0], f"the model price card must follow the {PRICING_HEADING!r} heading"
    for eid in MODEL_CARD_IDS:
        assert _contains(model_card, pos[eid]), (
            f"#{eid} must live inside the model price card (the first .card after the heading)"
        )
    assert pos["c-model"] < pos["c-save"] < pos["costs-unpriced"] < pos["costs-table"], (
        "order must be c-model < c-save < #costs-unpriced < #costs-table; got "
        f"c-model@{pos['c-model']}, c-save@{pos['c-save']}, "
        f"costs-unpriced@{pos['costs-unpriced']}, costs-table@{pos['costs-table']}"
    )
    assert model_card[1] <= pos["costs-unpriced"], (
        "#costs-unpriced must sit after the model price card closes, not inside it"
    )


def test_default_price_card_and_note_sit_between_costs_table_and_costs_defaults() -> None:
    region = _pricing_region()
    defaults = _heading(region, DEFAULTS_HEADING)
    pos = _positions(region)
    cards = _cards(region)
    assert len(cards) >= 2, (
        f"expected the model + default config cards in the pricing region, found {len(cards)} .card block(s)"
    )
    default_card = cards[1]
    costs_table_end = _closing_tag_end(region, pos["costs-table"], "table")
    assert costs_table_end <= defaults[0], (
        f"the {DEFAULTS_HEADING!r} heading must come after #costs-table closes; "
        f"table ends @{costs_table_end}, heading starts @{defaults[0]}"
    )
    assert defaults[1] <= pos["cost-defaults-note"] < default_card[0], (
        "#cost-defaults-note must sit between the Default prices heading and the default price card; "
        f"heading ends @{defaults[1]}, note @{pos['cost-defaults-note']}, card starts @{default_card[0]}"
    )
    for eid in DEFAULT_CARD_IDS:
        assert _contains(default_card, pos[eid]), f"#{eid} must live inside the default price card (the second .card)"
    assert pos["cost-defaults-note"] < pos["cd-type"] < pos["cd-save"] < pos["costs-defaults"], (
        "order must be #cost-defaults-note < cd-type < cd-save < #costs-defaults; got "
        f"note@{pos['cost-defaults-note']}, cd-type@{pos['cd-type']}, "
        f"cd-save@{pos['cd-save']}, costs-defaults@{pos['costs-defaults']}"
    )
    assert default_card[1] <= pos["costs-defaults"], "the default price card must close before #costs-defaults opens"


def test_config_cards_are_not_adjacent_and_tables_are_not_adjacent() -> None:
    region = _pricing_region()
    pos = _positions(region)
    cards = _cards(region)
    assert len(cards) >= 2, (
        f"expected the model + default config cards in the pricing region, found {len(cards)} .card block(s)"
    )
    model_card, default_card = cards[0], cards[1]
    assert _contains(model_card, pos["c-model"]), (
        "the first .card after the Pricing heading must be the model price card"
    )
    assert not _contains(model_card, pos["cd-type"]), "the default-price controls must not sit in the model price card"
    assert _contains(default_card, pos["cd-type"]), "the next .card must be the default price card"
    assert not _contains(default_card, pos["c-model"]), (
        "the model-price controls must not sit in the default price card"
    )
    costs_table_end = _closing_tag_end(region, pos["costs-table"], "table")
    assert costs_table_end <= default_card[0], (
        "the default price card must come AFTER #costs-table; two config cards must not be "
        f"stacked above both tables (table ends @{costs_table_end}, card starts @{default_card[0]})"
    )
    defaults = _heading(region, DEFAULTS_HEADING)
    between = [c for c in cards if costs_table_end <= c[0] and c[1] <= pos["costs-defaults"]]
    assert between, (
        "expected the default price card between #costs-table and #costs-defaults (the two tables must not be adjacent)"
    )
    assert costs_table_end <= defaults[0] < pos["costs-defaults"], (
        "expected the Default prices heading between #costs-table and #costs-defaults"
    )


# ---------------------------------------------------------------------------
# IDs and JS wiring: a future reorder must not silently drop handlers
# ---------------------------------------------------------------------------


def test_pricing_ids_are_unique_and_keep_their_element_types() -> None:
    src = _read()
    region = _pricing_region()
    for eid, expected_tag in EXPECTED_TAGS.items():
        count = _id_count(src, eid)
        assert count == 1, f"admin.html: expected exactly one id={eid!r}, found {count}"
        _offset, tag = _find_element(region, eid)
        assert tag == expected_tag, f"admin.html: #{eid} must remain a <{expected_tag}> element, found <{tag}>"


def test_pricing_js_wiring_still_targets_the_paired_elements() -> None:
    src = _read()

    load_usage = _js_block(src, "async function loadUsage() {")
    assert "$('costs-table').querySelector('tbody').innerHTML = renderCostsTable(costRows," in load_usage, (
        "loadUsage must keep rendering model prices into #costs-table"
    )
    assert "paintUnpricedModels(costs)" in load_usage, "loadUsage must keep painting #costs-unpriced"

    paint = _js_block(src, "function paintUnpricedModels(cresp) {")
    assert "$('costs-unpriced')" in paint, "paintUnpricedModels must keep targeting #costs-unpriced"

    load_editor = _js_block(src, "async function loadCostsEditor() {")
    for eid in ("c-model", "c-unit"):
        assert f"$('{eid}')" in load_editor, f"loadCostsEditor must keep targeting #{eid}"
    assert "$('costs-table').querySelector('tbody').innerHTML = renderCostsTable(costRows," in load_editor, (
        "loadCostsEditor must keep rendering model prices into #costs-table"
    )
    assert "paintUnpricedModels(costs)" in load_editor, "loadCostsEditor must keep painting #costs-unpriced"
    assert "await loadCostDefaults();" in load_editor, (
        "loadCostsEditor must keep loading the paired default-price table"
    )

    load_defaults = _js_block(src, "async function loadCostDefaults() {")
    assert "$('cost-defaults-note')" in load_defaults, "loadCostDefaults must keep targeting #cost-defaults-note"
    assert "$('costs-defaults').querySelector('tbody')" in load_defaults, (
        "loadCostDefaults must keep rendering defaults into #costs-defaults"
    )
    for eid in DEFAULT_FIELDS:
        assert f"$('{eid}')" in load_defaults, f"loadCostDefaults must keep targeting #{eid}"

    c_save = _js_block(src, "$('c-save').onclick = guarded('c-save'")
    assert "await api('/costs', { method: 'POST'" in c_save, (
        "the #c-save handler must keep POSTing model prices to /costs"
    )
    for eid in MODEL_FIELDS:
        assert f"$('{eid}')" in c_save, f"the #c-save handler must keep reading #{eid}"
    assert "loadCostsEditor()" in c_save, "saving a model price must reload the model-price table"

    cd_save = _js_block(src, "$('cd-save').onclick = guarded('cd-save'")
    assert "await api('/costs/defaults', { method: 'POST'" in cd_save, (
        "the #cd-save handler must keep POSTing defaults to /costs/defaults"
    )
    for eid in DEFAULT_FIELDS:
        assert f"$('{eid}')" in cd_save, f"the #cd-save handler must keep reading #{eid}"
    assert "loadCostDefaults()" in cd_save, "saving a default must reload the default-price table"

    # Row switches keep each editor in sync with its select, and the Usage tab
    # activation still fires the paired loaders (editor first, then the ledger).
    assert "$('c-model').addEventListener('change'" in src
    assert "$('cd-type').addEventListener('change'" in src
    assert "if (name === 'usage') loadCostsEditor().then(() => loadUsage())" in src
