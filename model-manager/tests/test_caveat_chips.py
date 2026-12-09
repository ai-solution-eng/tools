"""UI contract tests for the per-caveat chips on the catalog tree.

A configuration carries one chip PER manual step the catalog cannot express --
Mooncake RDMA, host IPC + a writable /cache, huge pages for the Engram host
table, a CUDA 13 unit.  The contract these tests pin:

  * one chip per caveat, never a collapsed "N caveats" chip (two different
    manual steps must stay two readable things);
  * the chip hover text is the caveat's own one-line summary;
  * a click expands THAT caveat's panel (aria-controls points at its id);
  * a caveat that names an external procedure carries a real, safely-targeted
    link -- and the huge-pages link points at a document that exists here.

Static substring checks cover catalog.js and style.css, the same way
test_mlis_link.py and test_gpu_count_filter.py cover their UI contract.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src" / "model_manager"))

from app.catalog import (  # noqa: E402
    HUGE_PAGES_DOC_URL,
    entry_caveats,
    entry_engram_host_table,
    entry_mooncake_l3_unsupported,
    entry_requires_cuda13,
)

STATIC = REPO / "src" / "model_manager" / "app" / "static"
SEED = json.loads((REPO / "src" / "model_manager" / "app" / "seed_catalog.json").read_text())


def _read(path: Path) -> str:
    return path.read_text()


def _seed_caveats():
    for entry in SEED:
        for caveat in entry_caveats(entry):
            yield entry, caveat


# ---- the caveat contract the UI renders ----


def test_every_seed_caveat_carries_the_fields_the_ui_renders():
    """A caveat missing one of these renders a chip with nothing behind it."""
    seen = set()
    for entry, caveat in _seed_caveats():
        seen.add(caveat["id"])
        for field in ("id", "chip", "title", "body"):
            assert caveat.get(field), f"{entry['catalog_id']} caveat {caveat.get('id')} has no {field}"
        # The chip is a button, so its label has to stay short.
        assert len(caveat["chip"]) <= 24, caveat["chip"]
        # The hover text is what "scroll over the button" shows.
        assert caveat.get("hover") or caveat.get("title")
        assert isinstance(caveat.get("commands", []), list)
        link = caveat.get("link")
        if link is not None:
            assert link["url"].startswith("https://"), link["url"]
            assert link["label"], "a link with no label is an unlabelled URL"
    # The seed must actually exercise the mechanism, including the two newest.
    assert {"mooncake-rdma", "local-inference-pod", "engram-hugepages", "cuda13-pcai", "mooncake-l3-mamba"} <= seen


def test_one_chip_per_caveat_never_a_collapsed_count():
    """Two manual steps stay two chips; "2 caveats" hides both of them."""
    js = _read(STATIC / "catalog.js")
    assert "caveats.length > 1" not in js
    assert "caveats.map((c, i) =>" in js
    # Each chip carries its own panel id and expands its own panel.
    assert "aria-controls=" in js
    assert "const caveatPanelId = (caveat, i) =>" in js
    assert "panel.id = caveatPanelId(c, i);" in js


def test_chip_hover_shows_the_caveats_own_one_liner():
    js = _read(STATIC / "catalog.js")
    assert "esc(c.hover || c.title || 'Deployment caveat')" in js


def test_caveat_link_is_rendered_as_a_safe_outbound_anchor():
    js = _read(STATIC / "catalog.js")
    assert "c.link && c.link.url" in js
    assert 'target="_blank"' in js
    assert 'rel="noopener noreferrer"' in js
    # The link is styled as a link, not as body text.
    css = _read(STATIC / "style.css")
    assert ".tree-config-caveat .caveat-link a {" in css
    assert "text-decoration: underline;" in css


# ---- the huge-pages link has to point somewhere real ----


def test_hugepages_link_targets_the_published_runbook():
    """The chip's whole job is to reach the procedure, so the URL must name a
    document that exists in this tree -- the tools repo publishes it from here."""
    assert HUGE_PAGES_DOC_URL == (
        "https://github.com/ai-solution-eng/tools/blob/main/model-manager/documentation/gpu-node-hugepages.md"
    )
    published = REPO / "documentation" / "gpu-node-hugepages.md"
    assert published.is_file(), published
    # ...and it is the document that explains the knob the caveat names.
    doc = _read(published)
    assert "transparent_hugepage/shmem_enabled" in doc
    assert "100% huge pages" in doc or "100 % huge pages" in doc


def test_only_engram_host_table_configurations_carry_the_hugepages_chip():
    """The chip points at a node knob, so it belongs only where that knob
    changes behaviour: an Engram table in HOST memory."""
    for entry in SEED:
        ids = [c["id"] for c in entry_caveats(entry)]
        assert ("engram-hugepages" in ids) == entry_engram_host_table(entry), entry["catalog_id"]


def test_mooncake_l3_mamba_chip_sits_on_the_combinations_that_cannot_back_up():
    """The chip is a verification prompt on a COMBINATION, not a model badge.

    A Mooncake L3 tier on a hybrid mamba/GDN model cannot fill: the zero-copy
    store asks the mamba host pool for registered page-buffer metadata and the
    pool refuses.  Deriving it from the arguments keeps the warning on catalogs
    that already hold the entry, and keeps it off Mooncake configs that have no
    recurrent host pool.
    """
    for entry in SEED:
        ids = [c["id"] for c in entry_caveats(entry)]
        assert ("mooncake-l3-mamba" in ids) == entry_mooncake_l3_unsupported(entry), entry["catalog_id"]


def test_mooncake_l3_mamba_chip_needs_both_halves():
    serve = ["sglang", "serve"]
    moon = ["--enable-hierarchical-cache", "--hicache-storage-backend", "mooncake"]
    mamba = ["--mamba-ssm-dtype", "bfloat16"]
    assert entry_mooncake_l3_unsupported({"arguments": serve + mamba}) is False
    assert entry_mooncake_l3_unsupported({"arguments": serve + moon}) is False
    assert entry_mooncake_l3_unsupported({"arguments": serve + moon + mamba}) is True


def test_cuda13_chip_sits_on_the_configs_that_need_it():
    for entry in SEED:
        ids = [c["id"] for c in entry_caveats(entry)]
        assert ("cuda13-pcai" in ids) == entry_requires_cuda13(entry), entry["catalog_id"]


# ---- live app wiring: the JSON the browser actually receives ----


_TMP = tempfile.mkdtemp(prefix="md-caveat-chips-")
os.environ.setdefault("JOB_TEMPLATE_CONFIGMAP", "test-template")
os.environ.setdefault("JOB_TEMPLATE_CONFIGMAP_NAMESPACE", "test-ns")
# The app seeds its catalog on import; point it at a throwaway path so an
# off-cluster import never touches /mnt.
os.environ.setdefault("CATALOG_PATH", os.path.join(_TMP, "catalog.json"))


def _install_psycopg2_shim() -> None:
    if "psycopg2" in sys.modules:  # pragma: no cover - already provided
        return

    def _no_db(*_args, **_kwargs):
        raise RuntimeError("no db in tests")

    _pg = types.ModuleType("psycopg2")
    _pg.__path__ = []  # mark as a package so psycopg2.extras resolves
    _pg.connect = _no_db  # type: ignore[attr-defined]
    _ext = types.ModuleType("psycopg2.extensions")
    _ext.ISOLATION_LEVEL_AUTOCOMMIT = 0  # type: ignore[attr-defined]
    _extras = types.ModuleType("psycopg2.extras")
    _extras.Json = lambda value: value  # type: ignore[attr-defined]
    sys.modules["psycopg2"] = _pg
    sys.modules["psycopg2.extensions"] = _ext
    sys.modules["psycopg2.extras"] = _extras


@pytest.fixture(scope="module")
def client():
    _install_psycopg2_shim()
    try:
        from fastapi.testclient import TestClient

        from model_manager.app import main as md
    except Exception as exc:  # pragma: no cover - dev box without app deps
        pytest.skip(f"app import unavailable: {exc}")
    return TestClient(md.app)


def _configs(client):
    data = client.get("/api/catalog").json()
    return [cfg for lab in data["tree"] for model in lab["models"] for cfg in model["configs"]]


def test_api_serves_the_hover_text_and_the_link_the_chip_renders(client):
    """The chip is client-side; the hover text and the runbook URL have to
    survive the JSON hop, or the button renders with nothing behind it."""
    nodes = _configs(client)
    engram = next(c for c in nodes if c["entry"]["catalog_id"] == "seed-h200-deepseek-v41-flash-1017")
    (caveat,) = engram["caveats"]
    assert caveat["chip"] == "hugepages"
    assert caveat["hover"]
    assert caveat["link"]["url"] == HUGE_PAGES_DOC_URL

    glm = next(c for c in nodes if c["entry"]["catalog_id"] == "seed-rtx-glm53-flash")
    by_id = {c["id"]: c for c in glm["caveats"]}
    assert set(by_id) == {"local-inference-pod", "cuda13-pcai"}
    assert by_id["cuda13-pcai"]["chip"] == "PCAI 1.12.1+"
    assert by_id["cuda13-pcai"]["hover"].startswith("PCAI 1.12.1+ only.")


def test_api_marks_the_cu12_upgrade_note_as_info(client):
    """The chip's styling hangs off "kind", so it has to survive the JSON hop."""
    nodes = _configs(client)
    l40s = next(c for c in nodes if c["entry"]["catalog_id"] == "seed-l40s-qwen38-27b")
    caveat = next(c for c in l40s["caveats"] if c["id"] == "vllm-latest-after-pcai-112")
    assert caveat["kind"] == "info"
    assert caveat["chip"] == "vLLM latest"
    assert "vllm/vllm-openai:latest" in caveat["body"]


def test_api_never_ships_a_caveat_inside_the_pushed_entry(client):
    """A caveat is UI-only: the Push-to-MLIS payload must stay byte-identical
    to what the user authored."""
    for node in _configs(client):
        assert "caveats" not in node["entry"]
        assert "engram-hugepages" not in json.dumps(node["entry"])
        assert "cuda13-pcai" not in json.dumps(node["entry"])


# ---- info caveats: a note, not a hazard ----


def test_info_caveat_gets_its_own_glyph_and_chip_class():
    """An upgrade note must not wear the hazard marker: the glyph is the first
    thing read on the row."""
    js = _read(STATIC / "catalog.js")
    assert "c.kind === 'info'" in js
    assert "(info ? '\\u24d8 ' : '\\u26a0 ')" in js
    assert "caveat-btn-info" in js
    assert "tree-config-caveat-info" in js
    css = _read(STATIC / "style.css")
    assert ".caveat-btn-info {" in css
    assert ".tree-config-caveat-info { border-left-color: var(--hpe-green); }" in css


def test_info_caveat_is_the_only_kind_that_is_not_a_warning():
    """kind defaults to a warning; only an explicitly-marked note renders green."""
    for entry, caveat in _seed_caveats():
        assert caveat.get("kind", "warn") in {"warn", "info"}, caveat["id"]
