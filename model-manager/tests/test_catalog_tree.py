"""Tests for the lab > model > configuration grouping in app.catalog.

The catalog is stored as a flat list of configurations; the tree is derived.
These tests pin the derivation rules that the catalog page depends on, and
guard the two failure modes that matter: an entry going MISSING from the tree,
and two configurations of one model becoming INDISTINGUISHABLE in the UI.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src" / "model_manager"))

from app.catalog import (  # noqa: E402
    HUGE_PAGES_DOC_URL,
    Catalog,
    config_label,
    entry_caveats,
    entry_cu12_vllm_pin,
    entry_engram_host_table,
    entry_framework,
    entry_hicache,
    entry_hicache_storage_backend,
    entry_lab,
    entry_mooncake,
    entry_quant,
    entry_requires_cuda13,
    entry_rust_frontend,
    entry_shared_gpu,
    extract_model_id,
    model_key,
    model_node_name,
)

SEED = json.loads((REPO / "src" / "model_manager" / "app" / "seed_catalog.json").read_text())


def _catalog(entries):
    """Build a Catalog over an explicit entry list (no disk, no seed merge)."""
    cat = Catalog.__new__(Catalog)
    cat.entries = entries
    return cat


def _entry(**overrides):
    base = {
        "catalog_id": "t-1",
        "tier": "h200",
        "name": "Qwen3.8-27B-vllm-FP8",
        "version": 1,
        "uri": "pvc://models-pvc/large-models/Qwen/Qwen3.8-27B-FP8?containerPath=/mnt/models",
        "image": "vllm/vllm-openai:latest",
        "arguments": ["Qwen/Qwen3.8-27B-FP8", "--port", "8080"],
        "metadata": {"tags": "", "modelCategory": "llm"},
    }
    base.update(overrides)
    return base


# ---- grouping invariants over the real seed data ----


def test_every_seed_entry_appears_exactly_once():
    tree = _catalog(SEED).tree()
    ids = [cfg["entry"]["catalog_id"] for lab in tree for model in lab["models"] for cfg in model["configs"]]
    assert len(ids) == len(SEED)
    assert sorted(ids) == sorted(e["catalog_id"] for e in SEED)


def test_counts_are_consistent_with_children():
    for lab in _catalog(SEED).tree():
        assert lab["model_count"] == len(lab["models"])
        assert lab["config_count"] == sum(len(m["configs"]) for m in lab["models"])


def test_no_two_configurations_of_one_model_share_a_label():
    """A duplicate label means a user cannot tell two configs apart."""
    for lab in _catalog(SEED).tree():
        for model in lab["models"]:
            labels = [cfg["label"] for cfg in model["configs"]]
            assert len(labels) == len(set(labels)), (
                f"duplicate config label under {lab['name']} / {model['name']}: {labels}"
            )


def test_seed_labs_are_the_expected_families():
    labs = [lab["name"] for lab in _catalog(SEED).tree()]
    assert labs == sorted(labs, key=lambda n: (n == "Other", n.lower()))
    # Labs come from the model family, not the URI org: the Qwen re-uploads live
    # under Inferact / RamManavalan / RedHatAI but belong to their real labs.
    assert "Qwen" in labs
    # NVIDIA's own Nemotron family: the org fallback would title-case the lab
    # header to "Nvidia", so the curated prefix is what keeps it branded.
    assert "NVIDIA" in labs
    assert "Nvidia" not in labs
    # Thinking Machines: the org segment is "thinkingmachines", so the curated
    # prefix is what brands the Inkling lab correctly.
    assert "Thinking Machines" in labs
    assert "Thinkingmachines" not in labs
    assert "Inferact" not in labs
    assert "RamManavalan" not in labs
    assert "RedHatAI" not in labs


# ---- seed-file integrity ----


def test_seed_catalog_ids_are_unique():
    """A duplicate catalog_id silently drops an entry from a fresh catalog.

    The seed merge is first-wins on catalog_id, so two entries sharing one id
    means only the first survives: a fresh deployment seeded 37 of 39 entries.
    A duplicate also makes two leaves share one selection key in the UI, so
    checking one toggled both.
    """
    ids = [e["catalog_id"] for e in SEED]
    duplicates = {i for i in ids if ids.count(i) > 1}
    assert not duplicates, f"duplicate catalog_id(s) in seed_catalog.json: {sorted(duplicates)}"


def test_fresh_catalog_seeds_every_seed_entry(tmp_path):
    """A brand-new catalog must contain the whole seed file."""
    catalog = Catalog(str(tmp_path / "catalog.json"))
    assert len(catalog.entries) == len(SEED)


def test_tree_selection_keys_are_unique():
    """Every leaf must be individually selectable (catalog_id is the key)."""
    ids = [
        cfg["entry"]["catalog_id"]
        for lab in _catalog(SEED).tree()
        for model in lab["models"]
        for cfg in model["configs"]
    ]
    assert len(ids) == len(set(ids))


# ---- GPU class filter support ----


def test_every_tier_in_the_filter_is_a_real_tier():
    """The radio group is built from TIERS; a tier with no entries is a dead control."""
    from app.catalog import TIERS

    present = {str(e.get("tier") or "") for e in SEED}
    assert set(TIERS) <= present | set(TIERS)
    for tier in TIERS:
        assert any(e.get("tier") == tier for e in SEED), f"tier {tier!r} has no seed entries"


def test_tier_filter_partitions_the_catalog_exactly():
    """Filtering by GPU class must partition every config, never drop or duplicate one."""
    from app.catalog import TIERS

    by_tier = {t: 0 for t in TIERS}
    for entry in SEED:
        by_tier[str(entry.get("tier") or "")] += 1
    assert sum(by_tier.values()) == len(SEED)
    for tier, count in by_tier.items():
        subset = [e for e in SEED if e.get("tier") == tier]
        assert len(subset) == count


def test_tier_labels_cover_every_tier():
    from app.catalog import TIER_LABELS, TIERS

    for tier in TIERS:
        assert tier in TIER_LABELS, f"no display label for tier {tier!r}"


# ---- lab derivation ----


@pytest.mark.parametrize(
    "uri,expected",
    [
        ("pvc://models-pvc/large-models/Inferact/Qwen3.8-27B-NVFP4?containerPath=/mnt/models", "Qwen"),
        ("pvc://models-pvc/large-models/RamManavalan/Qwen3-VL-Embedding-8B-FP8?x=1", "Qwen"),
        ("pvc://models-pvc/large-models/RedHatAI/gemma-4-31B-it-FP8-block?x=1", "Google"),
        ("pvc://models-pvc/large-models/Firworks/gemma-4-26B-A4B-it-fp8?x=1", "Google"),
        ("pvc://models-pvc/large-models/zai-org/GLM-5.3-Flash?x=1", "Z.ai"),
        ("pvc://models-pvc/large-models/deepseek-ai/DeepSeek-V4-Flash-0731?x=1", "DeepSeek"),
        ("pvc://models-pvc/large-models/CohereLabs/cohere-transcribe-03-2026?x=1", "Cohere"),
        ("pvc://models-pvc/large-models/openai/whisper-large-v3-turbo?x=1", "OpenAI"),
        ("pvc://models-pvc/large-models/fishaudio/s2-pro?x=1", "Fish Audio"),
        ("pvc://models-pvc/large-models/vllm-sr/d3-turbo?x=1", "vLLM Project"),
    ],
)
def test_lab_comes_from_model_family_not_uri_org(uri, expected):
    assert entry_lab(_entry(uri=uri)) == expected


def test_unknown_family_falls_back_to_uri_org():
    """A brand-new model must still land in a sensible lab, not vanish."""
    entry = _entry(
        uri="pvc://models-pvc/large-models/acme-labs/newmodel-7b?x=1",
        name="newmodel-7b",
        arguments=[],
    )
    assert entry_lab(entry) == "Acme Labs"


def test_lab_without_uri_is_other():
    entry = _entry(uri="", name="mystery", arguments=[])
    assert entry_lab(entry) == "Other"


# ---- model derivation ----


def test_model_key_strips_variants_so_they_share_one_node():
    keys = {
        model_key(_entry(uri=f"pvc://models-pvc/large-models/Qwen/Qwen3.8-27B{s}?x=1"))
        for s in ("", "-FP8", "-FP8-block", "-NVFP4")
    }
    assert keys == {"qwen3.8-27b"}


def test_model_key_does_not_strip_it_suffix():
    """ "-it" is part of real model names (gemma-4-31B-it), not a variant."""
    assert model_key(_entry(uri="pvc://models-pvc/large-models/RedHatAI/gemma-4-31B-it?x=1")) == ("gemma-4-31b-it")


def test_model_node_name_drops_variant_but_keeps_casing():
    entry = _entry(uri="pvc://models-pvc/large-models/Qwen/Qwen3.8-27B-FP8?x=1")
    assert model_node_name(entry) == "Qwen3.8-27B"


def test_model_node_name_falls_back_when_stripping_empties_it():
    entry = _entry(uri="pvc://models-pvc/large-models/x/FP8?x=1", name="FP8")
    assert model_node_name(entry) == "FP8"


def test_extract_model_id_handles_pvc_s3_and_arguments():
    assert extract_model_id(_entry(uri="pvc://p/prefix/org/M?x=1")) == "org/M"
    assert extract_model_id(_entry(uri="s3://bucket/a/b/model?x=1")) == "a/b/model"
    assert extract_model_id(_entry(uri="", arguments=["org/M", "--port", "1"])) == "org/M"
    assert extract_model_id(_entry(uri="", arguments=["--port", "1"])) == ""


# ---- configuration leaf attributes ----


@pytest.mark.parametrize(
    "image,expected",
    [
        ("lmsysorg/sglang:latest", "SGLang"),
        ("vllm/vllm-openai:latest", "vLLM"),
        ("andrewbydlon/vllmaudio:v0.22.1", "vLLM-Audio"),
        ("ghcr.io/vllm-project/semantic-router/vllm-sr-cuda:latest", "vLLM-SR"),
        ("busybox:latest", "Other"),
    ],
)
def test_framework_from_image(image, expected):
    assert entry_framework(_entry(image=image)) == expected


def test_hicache_comes_from_arguments_not_caching_enabled():
    """caching_enabled is a broad flag; HiCache is what the args actually do."""
    entry = _entry(
        caching_enabled=True,
        arguments=["sglang", "serve", "--enable-hierarchical-cache", "--hicache-size", "720"],
    )
    assert entry_hicache(entry) is True

    # caching_enabled set, but nothing in the args enables HiCache.
    assert entry_hicache(_entry(caching_enabled=True, arguments=["--port", "8080"])) is False


def test_shared_gpu_from_name_or_tag():
    assert entry_shared_gpu(_entry(name="Qwen3-VL-Embedding-8B-shared")) is True
    assert entry_shared_gpu(_entry(name="plain", metadata={"tags": "shared_gpu"})) is True
    assert entry_shared_gpu(_entry(name="plain", metadata={"tags": ""})) is False


def test_rust_frontend_is_derived_from_the_environment():
    """SGLANG_RUST_SERVER=1 is the only switch (no CLI flag in 1.0), and the
    Rust frontend is a different request path -- so it earns a label dimension
    and an A/B entry must not render the same label as its Python sibling."""
    on = _entry(environment={"SGLANG_RUST_SERVER": "1"})
    assert entry_rust_frontend(on) is True
    assert "Rust frontend" in config_label(on)
    for off_value in ("0", "false", "no", "off", ""):
        assert entry_rust_frontend(_entry(environment={"SGLANG_RUST_SERVER": off_value})) is False
    assert entry_rust_frontend(_entry()) is False

    by_id = {e["catalog_id"]: e for e in SEED}
    rust = by_id["seed-h200-qwen38-27b-dflash2-rust"]
    parent = by_id["seed-h200-qwen38-27b-dflash2-nohicache"]
    assert entry_rust_frontend(rust) is True
    assert entry_rust_frontend(parent) is False
    # Same recipe, one different dimension: the labels must differ.
    assert config_label(rust) != config_label(parent)


def test_quant_ignores_kv_cache_dtype():
    """--kv-cache-dtype fp8 quantizes the CACHE, not the weights."""
    entry = _entry(
        name="Qwen3-VL-Embedding-8B",
        uri="pvc://models-pvc/large-models/Qwen/Qwen3-VL-Embedding-8B?x=1",
        arguments=["--kv-cache-dtype", "fp8"],
    )
    assert entry_quant(entry) == ""


def test_quant_detected_from_model_path():
    assert entry_quant(_entry(uri="pvc://p/models-pvc/large-models/x/M-NVFP4?x=1")) == "NVFP4"
    assert entry_quant(_entry(uri="pvc://p/large-models/x/M-FP8?x=1")) == "FP8"


def test_config_label_carries_the_distinguishing_dimensions():
    entry = _entry(
        tier="h200",
        image="lmsysorg/sglang:latest",
        uri="pvc://models-pvc/large-models/Qwen/Qwen3.8-27B-FP8?x=1",
        resource_limit_gpu="4",
        arguments=["--enable-hierarchical-cache"],
    )
    label = config_label(entry)
    assert "H200" in label
    assert "SGLang" in label
    assert "FP8" in label
    assert "4 GPU" in label
    assert "HiCache" in label


# ---- Mooncake L3 tier ----
#
# A Mooncake configuration is the same model + GPU + framework + HiCache flag as
# the L2-only entry it was cloned from, so before the L3 tier was labelled the
# two rendered an IDENTICAL leaf and the RDMA caveat had nowhere to live.


def _mooncake_entry(**overrides):
    """An SGLang HiCache config whose L3 tier is the Mooncake store."""
    base = {
        "arguments": [
            "sglang",
            "serve",
            "--enable-hierarchical-cache",
            "--hicache-ratio",
            "3",
            "--hicache-storage-backend",
            "mooncake",
        ],
        "environment": {
            "MOONCAKE_MASTER": "mooncake-master.mooncake.svc.cluster.local:50051",
            "MOONCAKE_PROTOCOL": "tcp",
        },
    }
    base.update(overrides)
    return _entry(**base)


def test_mooncake_from_storage_backend_argument():
    """The arg SGLang reads, in both spellings, case-insensitively."""
    assert entry_mooncake(_mooncake_entry()) is True
    assert entry_mooncake(_entry(arguments=["--hicache-storage-backend=mooncake"])) is True
    assert entry_mooncake(_entry(arguments=["--hicache-storage-backend", "Mooncake"])) is True
    assert entry_hicache_storage_backend(_mooncake_entry()) == "mooncake"


def test_mooncake_from_client_environment_without_the_arg():
    """A hand-added entry may carry only the MOONCAKE_* client env."""
    entry = _entry(
        arguments=["--enable-hierarchical-cache", "--hicache-ratio", "3"],
        environment={"MOONCAKE_MASTER": "mooncake-master:50051"},
    )
    assert entry_mooncake(entry) is True


def test_mooncake_env_without_hicache_is_not_mooncake():
    """MOONCAKE_* on an entry with no hierarchical cache is inert, not L3."""
    entry = _entry(environment={"MOONCAKE_MASTER": "mooncake-master:50051"})
    assert entry_mooncake(entry) is False
    assert entry_caveats(entry) == []


def test_plain_hicache_is_not_mooncake():
    entry = _entry(arguments=["--enable-hierarchical-cache", "--hicache-ratio", "3"])
    assert entry_mooncake(entry) is False
    assert entry_caveats(entry) == []
    assert entry_hicache_storage_backend(entry) == ""


def test_mooncake_label_distinguishes_the_l3_tier():
    """The regression: base HiCache and HiCache+Mooncake read identically."""
    base = _entry(arguments=["--enable-hierarchical-cache", "--hicache-ratio", "3"])
    moon = _mooncake_entry(catalog_id="t-2", name="Qwen3.8-27B-vllm-FP8-mooncake")
    base_label, moon_label = config_label(base), config_label(moon)
    assert base_label != moon_label
    assert "HiCache" in moon_label and "Mooncake" in moon_label
    assert "Mooncake" not in base_label


def test_mooncake_caveat_names_the_patch_script_and_the_transport():
    """The note must be actionable: which script, which protocol, how to verify."""
    (caveat,) = entry_caveats(_mooncake_entry())
    assert caveat["id"] == "mooncake-rdma"
    assert "patch-model-mooncake.sh" in caveat["body"]
    assert "RDMA" in caveat["body"] and "TCP" in caveat["body"]
    commands = " ".join(cmd["command"] for cmd in caveat["commands"])
    assert "--protocol rdma" in commands
    assert "ibv_devices" in commands or "tcp_transport" in commands


def test_mooncake_caveat_is_ui_only():
    """The caveat is derived, never stored: the push payload stays unchanged."""
    entry = _mooncake_entry()
    (cfg,) = _catalog([entry]).tree()[0]["models"][0]["configs"]
    assert cfg["caveats"] and cfg["mooncake"] is True
    assert "caveats" not in cfg["entry"]
    assert cfg["entry"] == entry


def test_caveats_are_copies_not_the_module_constant():
    """A caller mutating the returned note must not poison later requests."""
    first = entry_caveats(_mooncake_entry())[0]
    first["body"] = "mutated"
    first["commands"][0]["command"] = "mutated"
    second = entry_caveats(_mooncake_entry())[0]
    assert second["body"] != "mutated"
    assert second["commands"][0]["command"] != "mutated"


def test_seed_mooncake_entries_are_labelled_and_caveated():
    """Every seeded Mooncake config must be distinguishable and carry the note."""
    mooncake_ids = {e["catalog_id"] for e in SEED if entry_mooncake(e)}
    assert mooncake_ids, "seed carries no Mooncake configuration"
    tree = _catalog(SEED).tree()
    seen = set()
    for lab in tree:
        for model in lab["models"]:
            for cfg in model["configs"]:
                if cfg["entry"]["catalog_id"] not in mooncake_ids:
                    # A non-Mooncake configuration may carry a DIFFERENT caveat
                    # (e.g. the Local Inference Lab pod caveat); what must never
                    # appear on it is the Mooncake RDMA one.
                    assert "mooncake-rdma" not in [c["id"] for c in cfg["caveats"]]
                    continue
                seen.add(cfg["entry"]["catalog_id"])
                assert "Mooncake" in cfg["label"], cfg["label"]
                # A second, unrelated caveat may legitimately sit beside the
                # RDMA note (the Engram huge-pages one on the DeepSeek entry);
                # what this test pins is that the RDMA note is never missing.
                assert "mooncake-rdma" in [c["id"] for c in cfg["caveats"]]
    assert seen == mooncake_ids


def test_seed_local_inference_entry_carries_the_pod_caveat():
    """The GLM-5.3-Flash FP4-Local seed runs the Local Inference Lab container,
    whose published recipe needs pod-level --ipc host / --shm-size and a
    writable /cache -- none of which the AIOLI packaged_models row can carry,
    so the requirement has to surface as a caveat instead."""
    entry = next(e for e in SEED if e["catalog_id"] == "seed-rtx-glm53-flash")
    caveat = next(c for c in entry_caveats(entry) if c["id"] == "local-inference-pod")
    assert "/dev/shm" in caveat["body"] and "/cache" in caveat["body"]
    commands = " ".join(cmd["command"] for cmd in caveat["commands"])
    assert "/dev/shm" in commands
    # It must be a caveat, never part of the pushed config.
    assert "local-inference-pod" not in json.dumps(entry)


def test_local_inference_pod_caveat_absent_for_stock_vllm():
    # A cu13-era stock tag on purpose: a cu12-tagged image legitimately carries
    # the "vLLM latest after PCAI 1.12.0" info note, which is a different
    # caveat and would hide the one this test is about.
    entry = {
        "catalog_id": "t-stock",
        "tier": "rtx-pro-6000",
        "name": "x",
        "image": "vllm/vllm-openai:v0.34.0",
        "arguments": [],
        "environment": {},
    }
    assert entry_caveats(entry) == []


def test_local_inference_pod_caveat_is_ui_only_and_copied():
    entry = next(e for e in SEED if e["catalog_id"] == "seed-rtx-glm53-flash")
    first = entry_caveats(entry)
    first[0]["chip"] = "mutated"
    first[0]["commands"][0]["command"] = "mutated"
    second = entry_caveats(entry)
    assert second[0]["chip"] == "shm + /cache"
    assert second[0]["commands"][0]["command"] != "mutated"


# ---- Engram host table: node-level huge pages ----
#
# The table is served from host memory, and SGLang's madvise(MADV_HUGEPAGE) is a
# silent no-op on a node whose transparent_hugepage/shmem_enabled is "never".
# Nothing in the catalog or the chart can set that knob, so the entries that
# depend on it must point at the runbook before the first benchmark.


def test_seed_engram_entries_carry_the_hugepages_caveat_and_the_runbook_link():
    engram = [e for e in SEED if entry_engram_host_table(e)]
    assert engram, "seed carries no Engram host-table configuration"
    for entry in engram:
        caveat = next(c for c in entry_caveats(entry) if c["id"] == "engram-hugepages")
        assert caveat["chip"] == "hugepages"
        # Actionable: the knob, the restart requirement, the success marker.
        assert "shmem_enabled" in caveat["body"]
        assert "restart" in caveat["body"].lower()
        assert "100% huge pages" in caveat["body"]
        # The link is the whole point of this caveat.
        assert caveat["link"]["url"] == HUGE_PAGES_DOC_URL
        assert caveat["link"]["url"].endswith("documentation/gpu-node-hugepages.md")
        assert "huge pages" in caveat["link"]["label"].lower()


def test_hugepages_caveat_absent_without_a_host_table():
    """A device-resident Engram table never touches the kernel page allocator,
    so badging it would point the user at a knob that cannot change anything."""
    assert entry_engram_host_table(_entry(environment={"SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE": "0"})) is False
    assert entry_engram_host_table(_entry(arguments=["--enable-hierarchical-cache"])) is False
    assert entry_caveats(_entry(arguments=["--enable-hierarchical-cache"])) == []
    # The negative env value must not earn the chip either.
    off = _entry(environment={"SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE": "false"})
    assert "engram-hugepages" not in [c["id"] for c in entry_caveats(off)]


def test_engram_host_table_is_derived_from_the_1_0_engram_config_too():
    """SGLang 1.0 removed the env var and took the placement as JSON.

    If the chip only followed the env spelling, every 1.0 entry would
    silently lose the huge-pages warning -- the failure this test exists to
    prevent.
    """
    cpu = _entry(arguments=["sglang", "serve", "--engram-config", '{"placement":"cpu"}'])
    assert entry_engram_host_table(cpu) is True
    assert "engram-hugepages" in [c["id"] for c in entry_caveats(cpu)]
    # The --flag=value form is equally legal on a command line.
    assert entry_engram_host_table(_entry(arguments=['--engram-config={"placement":"cpu"}'])) is True
    # An omitted key takes the first value (gpu), so anything else is NOT host.
    assert entry_engram_host_table(_entry(arguments=["--engram-config", '{"placement":"gpu"}'])) is False
    assert entry_engram_host_table(_entry(arguments=["--engram-config", '{"replication":"per_node"}'])) is False
    # A malformed or missing payload is treated as absent, never as host.
    assert entry_engram_host_table(_entry(arguments=["--engram-config", "not-json"])) is False
    assert entry_engram_host_table(_entry(arguments=["--engram-config"])) is False


def test_seed_engram_entries_use_the_1_0_spelling_not_the_removed_env():
    """The removed 0.5.x env var must not reappear on a 1.0 entry: 1.0
    rejects it at startup even when set to "0"."""
    engram = [e for e in SEED if entry_engram_host_table(e)]
    assert engram, "seed carries no Engram host-table configuration"
    for entry in engram:
        env = {str(key).upper() for key in (entry.get("environment") or {})}
        assert not any("ENGRAM_HOST_TABLE" in key for key in env), entry["catalog_id"]


# ---- unified memory pool (SGLang 1.0) ----
#
# The unified pool replaces the static KV/state split on hybrid models. v1.0.0
# gates it at startup by model family and backend, so the catalog carries it only
# where the engine accepts it -- and drops the static-split knobs alongside it,
# because the pool owns the split (those flags are boot targets at best).
#
# An exclusion here is a decision record with its reason, not a backlog: an entry
# leaves the dict only when the gate that excludes it goes away.
UNIFIED_MEMORY_EXCLUDED = {
    # DSA is allowed under the unified pool only via flashmla_kv, and HiCache is
    # refused with EAGLE -- these entries pin tilelang DSA and EAGLE.
    "seed-h200-glm53-flash-sglang": "tilelang DSA + EAGLE + HiCache",
    "seed-h200-glm53-flash-sglang-mooncake": "tilelang DSA + EAGLE + HiCache",
    # NEXTN resolves to EAGLE, and HiCache is refused with EAGLE/EAGLE3.
    "seed-rtx-qwen38-flashnext-hicache": "NEXTN-as-EAGLE + HiCache",
}


def _unified_memory_entries():
    return [e for e in SEED if "--enable-unified-memory" in (e.get("arguments") or [])]


def test_unified_memory_sits_only_on_hybrid_models():
    """The pool replaces the KV-vs-state split, so a non-hybrid entry carrying
    the flag would be a config the engine refuses at startup."""
    entries = _unified_memory_entries()
    assert entries, "expected the unified-memory entries in the seed"
    for entry in entries:
        args = [str(a) for a in entry.get("arguments") or []]
        assert any("mamba" in a or "linear-attn" in a for a in args), (
            f"{entry['catalog_id']}: --enable-unified-memory on a non-hybrid model"
        )
        assert entry["catalog_id"] not in UNIFIED_MEMORY_EXCLUDED


def test_unified_memory_entries_do_not_keep_the_static_split_knobs():
    """The pool owns the split. Keeping a static share/slot pin next to it is
    the hand-tuning this flag exists to remove (and the knobs change meaning)."""
    for entry in _unified_memory_entries():
        args = [str(a) for a in entry.get("arguments") or []]
        for knob in ("--mamba-full-memory-ratio", "--max-mamba-cache-size"):
            assert knob not in args, f"{entry['catalog_id']}: {knob} alongside the unified pool"


def test_unified_memory_exclusions_are_real_and_reasoned():
    """A stale exclusion (the entry left the catalog) or an exclusion that now
    carries the flag has to fail here, so the decision set cannot rot."""
    on = {e["catalog_id"] for e in _unified_memory_entries()}
    by_id = {e["catalog_id"]: e for e in SEED}
    for catalog_id in UNIFIED_MEMORY_EXCLUDED:
        assert catalog_id in by_id, f"stale UNIFIED_MEMORY_EXCLUDED entry {catalog_id!r}"
        assert catalog_id not in on, f"{catalog_id!r} is excluded but carries the flag"


def test_engram_hugepages_caveat_is_ui_only_and_copied():
    entry = next(e for e in SEED if e["catalog_id"] == "seed-h200-deepseek-v41-flash-1017")
    first = next(c for c in entry_caveats(entry) if c["id"] == "engram-hugepages")
    first["link"]["url"] = "mutated"
    first["commands"][0]["command"] = "mutated"
    second = next(c for c in entry_caveats(entry) if c["id"] == "engram-hugepages")
    assert second["link"]["url"] == HUGE_PAGES_DOC_URL
    assert second["commands"][0]["command"] != "mutated"
    assert "engram-hugepages" not in json.dumps(entry)


# ---- CUDA 13 floor: PCAI 1.12.1+ ----
#
# The Local Inference Lab runtime is built against CUDA 13 for the SM120
# (RTX Pro 6000 Blackwell) kernels; a PCAI unit at 1.11 or earlier ships CUDA
# 12.9, so the predictor cannot initialise there.  That is a property of the
# UNIT, which is exactly why it can only be a caveat.


def test_seed_rtx_glm53_carries_the_pcai_version_caveat():
    entry = next(e for e in SEED if e["catalog_id"] == "seed-rtx-glm53-flash")
    caveat = next(c for c in entry_caveats(entry) if c["id"] == "cuda13-pcai")
    assert caveat["chip"] == "PCAI 1.12.1+"
    sentence = "PCAI 1.12.1+ only. CUDA 13+ is required and only 12.9 is available on 1.11-"
    # The operator-facing sentence, verbatim, both as the hover text and as the
    # first line of the expanded panel.
    assert caveat["hover"] == sentence
    assert caveat["body"].startswith(sentence)
    # And it must not have displaced the pod caveat the row already carried.
    assert [c["id"] for c in entry_caveats(entry)] == ["local-inference-pod", "cuda13-pcai"]


def test_cuda13_caveat_absent_for_a_cu12_stock_vllm():
    """A cu129 image runs on the unit we have today, so it is not the CUDA 13
    caveat -- it carries the upgrade note instead (see below)."""
    entry = _entry(image="vllm/vllm-openai:v0.23.0-cu129")
    assert entry_requires_cuda13(entry) is False
    assert [c["id"] for c in entry_caveats(entry)] == ["vllm-latest-after-pcai-112"]


def test_cuda13_caveat_from_the_sm120_arch_target():
    """An explicit SM120 target is what actually fails on an older unit, so it
    is sufficient on its own -- even for an image that is not the LIL runtime."""
    for env in ({"CUTE_DSL_ARCH": "sm_120a"}, {"TORCH_CUDA_ARCH_LIST": "12.0a"}):
        entry = _entry(image="vllm/vllm-openai:v0.23.0-cu130", environment=env)
        assert entry_requires_cuda13(entry) is True
        assert "cuda13-pcai" in [c["id"] for c in entry_caveats(entry)]


# ---- cu12.9 pins: vllm/vllm-openai:latest once the unit is 1.12.0+ ----
#
# The L40S configurations pin vllm/vllm-openai:v0.23.0-cu129 because PCAI 1.11
# and earlier ship CUDA 12.9 -- the cu13 images cannot start there.  That is a
# platform floor, not a preference, and it lifts on 1.12.0; unsaid, the pin
# reads as the catalog being behind upstream.


def test_seed_cu12_pins_carry_the_vllm_latest_note():
    pinned = [e for e in SEED if entry_cu12_vllm_pin(e)]
    assert pinned, "seed carries no cu12-pinned vLLM configuration"
    for entry in pinned:
        caveat = next(c for c in entry_caveats(entry) if c["id"] == "vllm-latest-after-pcai-112")
        # INFO: nothing is wrong with these entries, so they must not wear the
        # hazard styling the RDMA / pod / CUDA-13 caveats carry.
        assert caveat["kind"] == "info"
        assert "PCAI 1.12.0 or later" in caveat["body"]
        assert "vllm/vllm-openai:latest" in caveat["body"]
        # The hover is the one-liner the user reads without clicking.
        assert "PCAI 1.12.0 or later" in caveat["hover"]


def test_vllm_latest_note_absent_outside_the_cu12_pin():
    """Only a STOCK vLLM image on a cu12 tag earns the note."""
    assert entry_cu12_vllm_pin(_entry(image="vllm/vllm-openai:v0.34.0")) is False
    assert entry_cu12_vllm_pin(_entry(image="lmsysorg/sglang:v1.0.0-cu130")) is False
    # A downstream rebuild carries its own CUDA constraint; telling the user to
    # swap it for vllm/vllm-openai would be wrong.
    assert entry_cu12_vllm_pin(_entry(image="andrewbydlon/vllmaudio:v0.22.1")) is False
    # A registry port is not a tag separator.
    assert entry_cu12_vllm_pin(_entry(image="registry.local:5000/vllm/vllm-openai:v0.23.0-cu129")) is True


def test_vllm_latest_note_is_ui_only():
    entry = next(e for e in SEED if entry_cu12_vllm_pin(e))
    assert "vllm-latest-after-pcai-112" not in json.dumps(entry)


# ---- collision handling ----


def test_same_model_from_two_publishers_gets_distinct_labels():
    """Real case: Firworks and RedHatAI quants of one Gemma, identical config."""
    a = _entry(
        catalog_id="a",
        name="gemma-4-26B-A4B-it",
        tier="l40s",
        uri="pvc://models-pvc/large-models/Firworks/gemma-4-26B-A4B-it-fp8?x=1",
        image="vllm/vllm-openai:gemma4-cu130",
        resource_limit_gpu="1",
        arguments=["--port", "8080"],
    )
    b = _entry(
        catalog_id="b",
        name="gemma-4-26B-A4B-it-FP8-dynamic",
        tier="l40s",
        uri="pvc://models-pvc/large-models/RedHatAI/gemma-4-26B-A4B-it-FP8-dynamic?x=1",
        image="vllm/vllm-openai:gemma4-cu130",
        resource_limit_gpu="1",
        arguments=["--port", "8080"],
    )
    tree = _catalog([a, b]).tree()
    configs = tree[0]["models"][0]["configs"]
    labels = [c["label"] for c in configs]
    assert len(labels) == 2
    assert len(set(labels)) == 2
    assert "Firworks" in labels[0] or "Firworks" in labels[1]
    assert "RedHatAI" in labels[0] or "RedHatAI" in labels[1]


def test_single_config_model_does_not_show_publisher():
    entry = _entry(uri="pvc://models-pvc/large-models/Qwen/Qwen3.8-27B-FP8?x=1")
    tree = _catalog([entry]).tree()
    assert tree[0]["models"][0]["configs"][0]["label"] == config_label(entry)


# ---- robustness ----


def test_entry_without_uri_or_name_is_not_dropped():
    entry = {"catalog_id": "orphan", "tier": "h200", "name": "", "image": "vllm/vllm-openai:latest"}
    tree = _catalog([entry]).tree()
    ids = [c["entry"]["catalog_id"] for lab in tree for m in lab["models"] for c in m["configs"]]
    assert ids == ["orphan"]


def test_empty_catalog_renders_empty_tree():
    assert _catalog([]).tree() == []


def test_other_lab_sorts_last():
    other = _entry(catalog_id="o", uri="", name="mystery", arguments=[])
    qwen = _entry(catalog_id="q")
    labs = [lab["name"] for lab in _catalog([other, qwen]).tree()]
    assert labs[-1] == "Other"
