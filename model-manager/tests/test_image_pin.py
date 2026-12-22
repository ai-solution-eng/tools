"""Tests for image pinning and the optional ``engine`` provenance block (ENGINE).

A catalog row names an image to pull, but a floating tag (``:latest``,
``:stable``) does not say WHICH build that is: the same row deploys different
inference engines on different days.  These tests pin down four things:

* image_is_pinned / entry_pinned -- digest and version-tag references count as
  pinned, floating aliases and untagged references do not, and a registry port
  is never mistaken for a tag separator;
* the seed catalog is fully pinned apart from an explicit, reasoned allowlist,
  so adding a new floating entry is a decision rather than an accident;
* the engine block is stored verbatim, validated at the entry boundary
  (Catalog.add / merge_entries), and surfaced on the config node;
* the engine block is OUTSIDE the MLIS configuration fingerprint -- recording
  provenance must never mint an MLIS version on its own; changing the image is
  what does that;
* the seed fleet is on current official releases (v1.0.0-cu130 for most rows
  since 2026-12-08; the Qwen4 rows moved to v1.0.1 on 2026-12-22), apart from
  the day-0 custom images named in CUSTOM_SGLANG_IMAGES: nothing slips back to
  the superseded engine, and no entry on a current 1.0 image keeps a flag
  spelling 1.0 removed or narrowed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src" / "model_manager"))

from app.catalog import (  # noqa: E402
    Catalog,
    entry_engine,
    entry_pinned,
    image_is_pinned,
    validate_engine,
)
from app.versioning import FINGERPRINT_COLUMNS, config_fingerprint  # noqa: E402

SEED = json.loads((REPO / "src" / "model_manager" / "app" / "seed_catalog.json").read_text())

PINNED_IMAGE = "lmsysorg/sglang:v1.0.0-cu130"
SGLANG_DIGEST = "sha256:02dea624d027bf1ecd8bbab4638b7c8481f8bb90a882c5b187e609c6b7110c97"

# Qwen4-35B-A3B shipped in SGLang v1.0.1 (GitHub release 2026-12-22; the image
# tag was pushed 2026-12-19), so the Qwen4 rows moved off the day-0 :qwen4 tag
# and onto it.  v1.0.0-cu130 predates Qwen4 and must not carry these rows.
QWEN4_IMAGE = "lmsysorg/sglang:v1.0.1"
QWEN4_DIGEST = "sha256:a5e89fd879e37fe08dedf8f764c3a9af54a018350b5e316b73f4dea3942f1850"

# Official SGLang releases the seed may carry, mapped to the engine block they
# require.  The rest of the fleet is still on the v1.0.0-cu130 pin.
OFFICIAL_SGLANG_RELEASES = {
    PINNED_IMAGE: ("v1.0.0-cu130", SGLANG_DIGEST),
    QWEN4_IMAGE: ("v1.0.1", QWEN4_DIGEST),
}

VALID_ENGINE = {
    "version": "v1.0.0-cu130",
    "digest": SGLANG_DIGEST,
    "validated": "2026-12-08",
    "source": "registry-manifest",
}

# The engine the seed catalog was moved off on 2026-12-08.  Kept as a named
# constant so "nothing slipped back to it" is a test, not a grep.
SUPERSEDED_IMAGE = "lmsysorg/sglang:v0.5.23-cu130"
SUPERSEDED_DIGEST = "sha256:f832b5c39559c9caa900b22ad37c76fcce66470676855c42052102c537812f1f"

# Images that are DELIBERATELY not an official release tag: day-0 model builds
# whose support is not in an upstream release yet.  An entry leaves this set
# only when upstream ships the model, not because the tag looks stale.
CUSTOM_SGLANG_IMAGES = {
    # Mistral 5 support is sgl-project/sglang PR #59465 (open, unreleased), so
    # the Mistral 5 entries carry the day-0 mistral5 tag instead of
    # v1.0.0-cu130 (index digest sha256:2a8851e6..., pushed 2026-12-18).
    # H200 boot needs the rebuilt tag carrying PR #59565 (still open
    # 2026-12-20): the pinned digest is the Day-0 build and OOMs at load.
    "lmsysorg/sglang:mistral5",
    # Muse Glimmer 1.5 support is sgl-project/sglang PR #59492, merged into
    # the muse-glimmer-1.5 integration branch (umbrella PR #59635 is open
    # against main; no SGLang release contains it), so the Muse Glimmer 1.5
    # entries carry the day-0 dev-muse-glimmer-15 tag instead of
    # v1.0.0-cu130 (built from 871b8b40; index digest sha256:b3bf08e7...,
    # pushed 2026-12-18 23:27Z).
    "lmsysorg/sglang:dev-muse-glimmer-15",
    # Inkling-2-Small is a custom build published by its author, not upstream.
    "jeffoxenberg/sglang:dev-inkling-2-small-pcie1",
}

# Flag spellings the 1.0 argument definitions removed or narrowed.  A seed
# entry on the 1.0 image that still passes one fails at startup -- argparse
# rejects --cuda-graph-max-bs as ambiguous between the -decode/-prefill
# forms, and --tp is not a declared alias (abbreviation-only at best).
# --ep IS still a declared alias in 1.0; it is in this set only because the
# canonical --ep-size is what the catalog should carry.
CANONICAL_FLAG_SPELLINGS = {"--cuda-graph-max-bs", "--tp", "--ep"}

# Floating tags that are DELIBERATE, not oversights.  This set is a decision
# record, not a backlog: an entry lands here only when someone decided that
# tracking a moving tag is better than freezing a version, and the reason is
# recorded on the entry's own notes.  The "unpinned" badge stays visible on
# them by design -- it is telling the truth, not flagging a defect.
# Empty as of 2026-11-20. The two d3-turbo entries were the only deliberate
# floaters: upstream semantic-router was very new and moving fast, so a version
# pin would have gone stale faster than it could be validated (decision
# 2026-11-19).
#
# That trade-off no longer applies. Both entries now point at
# ghcr.io/ai-solution-eng/d3-turbo-router:v0.2.0, a wrapper we own that freezes
# the upstream base by commit tag AND platform digest. Pinning is now cheaper
# than floating, so the allowlist is empty by design -- not because nothing
# floats, but because nothing needs to.
KNOWN_UNPINNED: set[str] = set()


def _entry(**overrides):
    base = {
        "catalog_id": "t-pin-1",
        "tier": "h200",
        "name": "Qwen3.8-27B-sglang-FP8",
        "version": 1,
        "uri": "pvc://models-pvc/large-models/Qwen/Qwen3.8-27B-FP8?containerPath=/mnt/models",
        "image": PINNED_IMAGE,
        "arguments": ["Qwen/Qwen3.8-27B-FP8", "--port", "8080"],
        "metadata": {"tags": "", "modelCategory": "llm"},
    }
    base.update(overrides)
    return base


def _catalog(entries):
    """Build a Catalog over an explicit entry list (no disk, no seed merge)."""
    cat = Catalog.__new__(Catalog)
    cat.entries = entries
    cat._removed_seed_ids = set()
    return cat


def _config_node(entry):
    return Catalog._config_nodes([entry])[0]


# ---------------------------------------------------------------------------
# image_is_pinned: what counts as a pin
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "image",
    [
        "lmsysorg/sglang:v1.0.0-cu130",
        "vllm/vllm-openai:v0.23.0-cu129",
        "andrewbydlon/vllmaudio:omni-v24.0",
        "vllm/vllm-openai:gemma4-cu130",
        "ghcr.io/local-inference-lab/vllm:release-10152026",
        f"lmsysorg/sglang@{SGLANG_DIGEST}",
        "host:5000/team/model:v1.2.3",  # registry port is not the tag
    ],
)
def test_version_tags_and_digests_are_pinned(image):
    assert image_is_pinned(image) is True


@pytest.mark.parametrize(
    "image",
    [
        "lmsysorg/sglang:latest",
        "vllm/vllm-openai:stable",
        "team/model:edge",
        "team/model:nightly",
        "team/model",  # untagged implies :latest
        "host:5000/team/model",  # port, still untagged
        "",
        "   ",
    ],
)
def test_floating_and_untagged_references_are_not_pinned(image):
    assert image_is_pinned(image) is False


def test_entry_pinned_reads_the_image_field():
    assert entry_pinned(_entry()) is True
    assert entry_pinned(_entry(image="vllm/vllm-openai:latest")) is False
    assert entry_pinned({"name": "no-image"}) is False


# ---------------------------------------------------------------------------
# The seed catalog: pinned, apart from the explicit backlog
# ---------------------------------------------------------------------------


def test_seed_catalog_is_pinned_except_the_allowlist():
    floating = {e["catalog_id"] for e in SEED if not entry_pinned(e)}
    assert floating == KNOWN_UNPINNED, (
        "a seed entry changed its pinning state; if this is a new floating entry, "
        "pin it or add it to KNOWN_UNPINNED with the reason"
    )


def test_allowlist_entries_still_exist_and_still_float():
    by_id = {e["catalog_id"]: e for e in SEED}
    for catalog_id in KNOWN_UNPINNED:
        assert catalog_id in by_id, f"stale allowlist entry {catalog_id!r}"
        assert entry_pinned(by_id[catalog_id]) is False, f"{catalog_id!r} is now pinned -- drop it from KNOWN_UNPINNED"


def test_every_official_sglang_entry_is_on_a_current_release():
    """The fleet runs current official SGLang releases; a partial upgrade is a bug.

    Every seed entry on an lmsysorg/sglang image must carry one of the current
    official release tags and its matching digest, apart from the documented
    day-0 builds in CUSTOM_SGLANG_IMAGES.  Most rows stay on the v1.0.0-cu130
    fleet pin; the Qwen4 rows are on v1.0.1, the first release carrying Qwen4
    and its DFlash2 support.
    """
    official = [
        e for e in SEED if "sglang" in str(e.get("image") or "").lower() and e.get("image") not in CUSTOM_SGLANG_IMAGES
    ]
    assert official, "expected the official sglang entries in the seed"
    for entry in official:
        assert entry["image"] in OFFICIAL_SGLANG_RELEASES, (
            f"{entry['catalog_id']!r}: unknown official image {entry['image']!r}"
        )
        expected_version, expected_digest = OFFICIAL_SGLANG_RELEASES[entry["image"]]
        engine = entry_engine(entry)
        assert engine is not None, f"{entry['catalog_id']!r}: pinned without an engine block"
        assert engine["version"] == expected_version
        assert engine["digest"] == expected_digest
        # validated is either an ISO date (boot-verified) or empty (not yet).

        # Only the boot-tested entries carry a date (the DeepSeek-V4.1 Mooncake
        # one since 2026-12-08); everything else is resolved provenance only --
        # see each entry's notes.
        assert engine["validated"] == "" or len(engine["validated"]) == 10


def test_qwen4_entries_are_on_v1_0_1():
    """v1.0.0-cu130 predates Qwen4; the Qwen4 rows must stay on v1.0.1."""
    qwen4 = [e for e in SEED if "qwen4" in str(e.get("catalog_id") or "")]
    assert qwen4, "expected the Qwen4 seed rows"
    for entry in qwen4:
        assert entry["image"] == QWEN4_IMAGE, f"{entry['catalog_id']!r}: not on {QWEN4_IMAGE}"
        engine = entry_engine(entry)
        assert engine is not None, f"{entry['catalog_id']!r}: pinned without an engine block"
        assert engine["version"] == "v1.0.1"
        assert engine["digest"] == QWEN4_DIGEST


def test_custom_sglang_images_still_exist_and_stay_off_the_release_pin():
    """CUSTOM_SGLANG_IMAGES is a decision record, not a backlog: a stale entry
    (the image left the catalog) has to fail here so it gets removed."""
    images = {e.get("image") for e in SEED}
    for image in CUSTOM_SGLANG_IMAGES:
        assert image in images, f"stale CUSTOM_SGLANG_IMAGES entry {image!r}"


def test_seed_carries_no_superseded_sglang_engine():
    """Nothing may slip back to the engine the 2026-12-08 upgrade replaced."""
    for entry in SEED:
        assert entry.get("image") != SUPERSEDED_IMAGE, f"{entry['catalog_id']!r}: superseded image"
        engine = entry_engine(entry) or {}
        assert engine.get("digest") != SUPERSEDED_DIGEST, f"{entry['catalog_id']!r}: superseded digest"


def test_seed_1_0_entries_use_canonical_flag_spellings():
    """1.0 removed/narrowed these spellings; a seed entry that still passes one
    would fail at startup (argparse: unknown or ambiguous option)."""
    for entry in SEED:
        if entry.get("image") not in OFFICIAL_SGLANG_RELEASES:
            continue
        args = [str(a) for a in entry.get("arguments") or []]
        offenders = CANONICAL_FLAG_SPELLINGS.intersection(args)
        assert not offenders, f"{entry['catalog_id']!r}: removed 1.0 spelling(s) {sorted(offenders)}"


# ---------------------------------------------------------------------------
# validate_engine: the entry boundary
# ---------------------------------------------------------------------------


def test_validate_engine_accepts_none_and_valid_blocks():
    validate_engine(None)
    validate_engine(dict(VALID_ENGINE))
    # an unvalidated pin records empty strings, not None
    validate_engine({"version": "v1.0.0-cu130", "digest": SGLANG_DIGEST, "validated": "", "source": "unvalidated"})
    # unknown extra keys are forward-compatible
    validate_engine(dict(VALID_ENGINE, future_key=1))


@pytest.mark.parametrize(
    "block",
    [
        "not-an-object",
        ["nope"],
        {"version": 5},  # wrong type
        {"digest": "f832b5c3"},  # not a sha256: digest
        {"digest": "sha512:abc"},  # wrong algorithm
        {"validated": "02-11-2026"},  # not ISO
    ],
)
def test_validate_engine_rejects_malformed(block):
    with pytest.raises(ValueError):
        validate_engine(block, "Qwen3.8-27B")


def test_validate_engine_names_the_entry():
    with pytest.raises(ValueError, match="Qwen3.8-27B"):
        validate_engine({"validated": "yesterday"}, "Qwen3.8-27B")


# ---------------------------------------------------------------------------
# Catalog.add / merge_entries: stored verbatim, rejected when malformed
# ---------------------------------------------------------------------------


def test_add_stores_engine_verbatim(tmp_path):
    cat = Catalog(str(tmp_path / "catalog.json"))
    added = cat.add(_entry(engine=dict(VALID_ENGINE)))
    assert added["engine"] == VALID_ENGINE
    assert entry_engine(added) == VALID_ENGINE
    node = _config_node(added)
    assert node["engine"] == VALID_ENGINE
    assert node["pinned"] is True


def test_add_without_engine_invents_nothing(tmp_path):
    cat = Catalog(str(tmp_path / "catalog.json"))
    added = cat.add(_entry())
    assert "engine" not in added  # not invented, not defaulted
    assert entry_engine(added) is None


def test_add_rejects_malformed_engine(tmp_path):
    cat = Catalog(str(tmp_path / "catalog.json"))
    before = len(cat.entries)
    with pytest.raises(ValueError, match="engine.digest"):
        cat.add(_entry(engine={"digest": "not-a-digest"}))
    assert len(cat.entries) == before  # nothing half-added


def test_merge_entries_rejects_malformed_engine_and_adds_nothing():
    cat = _catalog([])
    with pytest.raises(ValueError, match="engine"):
        cat.merge_entries([_entry(engine={"version": 7})], source="test")
    assert cat.entries == []


def test_config_node_flags_unpinned():
    node = _config_node(_entry(image="vllm/vllm-openai:latest"))
    assert node["pinned"] is False
    assert node["engine"] is None


# ---------------------------------------------------------------------------
# The split that makes this safe: image is fingerprinted, provenance is not
# ---------------------------------------------------------------------------


def test_engine_block_is_outside_the_mlis_fingerprint():
    assert "engine" not in FINGERPRINT_COLUMNS
    base = _entry()
    with_engine = _entry(engine=dict(VALID_ENGINE))
    assert config_fingerprint(base) == config_fingerprint(with_engine)


def test_changing_the_image_does_mint_a_new_mlis_version():
    assert "image" in FINGERPRINT_COLUMNS
    floating = _entry(image="lmsysorg/sglang:latest")
    pinned = _entry(image=PINNED_IMAGE)
    assert config_fingerprint(floating) != config_fingerprint(pinned)


# ---------------------------------------------------------------------------
# The push path warns (never blocks) on an unpinned image
# ---------------------------------------------------------------------------


def _import_main(tmp_path, monkeypatch):
    if "psycopg2" not in sys.modules:  # pragma: no cover - environment shim
        _pg = types.ModuleType("psycopg2")
        _pg.__path__ = []
        _pg.connect = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db in tests"))
        _ext = types.ModuleType("psycopg2.extensions")
        _ext.ISOLATION_LEVEL_AUTOCOMMIT = 0
        _extras = types.ModuleType("psycopg2.extras")
        _extras.Json = lambda value: value
        sys.modules["psycopg2"] = _pg
        sys.modules["psycopg2.extensions"] = _ext
        sys.modules["psycopg2.extras"] = _extras
    monkeypatch.setenv("JOB_TEMPLATE_CONFIGMAP", "test-template")
    monkeypatch.setenv("JOB_TEMPLATE_CONFIGMAP_NAMESPACE", "test-ns")
    monkeypatch.setenv("CATALOG_PATH", str(tmp_path / "pin-test-catalog.json"))
    monkeypatch.setenv("STORAGE_BACKEND", "pvc")
    from model_manager.app import main as md

    return md


def test_push_warns_only_on_unpinned_images(monkeypatch, tmp_path, caplog):
    md = _import_main(tmp_path, monkeypatch)

    pushed = {}

    class _DB:
        async def push_batch(self, configs, project=""):
            pushed["configs"] = configs
            return [
                {"status": "pushed", "name": c.get("name"), "version": 1, "bumped": False, "detail": ""}
                for c in configs
            ]

    monkeypatch.setattr(md, "aioli_db", _DB())

    class _Req:
        def __init__(self, payload):
            self._p = payload

        async def json(self):
            return self._p

    unpinned = {"name": "qwen-floating", "image": "vllm/vllm-openai:latest"}
    pinned = {"name": "qwen-pinned", "image": PINNED_IMAGE}
    digested = {"name": "qwen-digest", "image": f"lmsysorg/sglang@{SGLANG_DIGEST}"}

    with caplog.at_level(logging.WARNING, logger="model_manager.app.main"):
        out = asyncio.run(md.push_models(_Req([unpinned, pinned, digested])))

    # the warning never blocks: all three still push
    assert out["pushed"] == 3
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING and "UNPINNED" in r.message]
    assert len(warnings) == 1
    assert "qwen-floating" in warnings[0]
    assert "vllm/vllm-openai:latest" in warnings[0]
