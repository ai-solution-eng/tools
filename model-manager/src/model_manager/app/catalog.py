"""PVC-backed model catalog with GPU-tier grouping.

The catalog is a JSON file on a small dedicated PVC.  If the file is
missing it is seeded from seed_catalog.json bundled in the image.  On
every start, seed entries not yet present (and not explicitly removed)
are merged in, so new seed entries ship with an image upgrade without
overwriting user edits or resurrecting removed entries.  Each entry is a
full packaged_models config plus a catalog_id (uuid or seed-* name) and
a tier (h200 | rtx-pro-6000 | l40s).  An entry may also carry an optional
catalog-only ``eval`` block recording the measured quality of a quantised
variant (see the EVAL section below): it is validated when the entry enters
the catalog, surfaced as an "unvalidated" badge when absent on a quantised
entry, and never pushed to MLIS.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from datetime import datetime
from pathlib import Path

SEED_FILE = Path(__file__).parent / "seed_catalog.json"
TIERS = ["h200", "rtx-pro-6000", "l40s"]
TIER_LABELS = {"h200": "H200", "rtx-pro-6000": "RTX Pro 6000", "l40s": "L40S"}

# ---- Lab / model / configuration derivation for the hierarchical catalog ----
#
# The catalog is authored as a FLAT list of configurations: one entry per
# (model, GPU, serving framework, quant, cache mode) combination.  The UI
# presents it as a three-level tree -- lab > model > configuration -- so the
# grouping below is pure derivation: it adds no fields to the stored entries
# and is recomputed on every request.  That keeps the on-disk catalog (and the
# Push-to-MLIS payload) byte-identical to what users authored.
#
# Lab is keyed off the MODEL FAMILY, deliberately NOT off the org segment of
# the URI.  The org is often a quantizer or a personal re-upload rather than
# the lab: Inferact/Qwen3.8-27B-NVFP4 and
# RamManavalan/Qwen3-VL-Embedding-8B-FP8 are Qwen models, and
# RedHatAI/gemma-4-31B-it-FP8-block is Google Gemma.  Grouping by org would
# scatter one lab across several "labs" and put two labs under one.  Curated
# prefixes fix that; anything unmatched falls back to the org so a newly added
# model is never dropped or misfiled.
LAB_PREFIXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("qwen",), "Qwen"),
    (("glm",), "Z.ai"),
    (("deepseek",), "DeepSeek"),
    (("gemma",), "Google"),
    (("cohere",), "Cohere"),
    (("whisper",), "OpenAI"),
    (("fishaudio", "s2-"), "Fish Audio"),
    (("d3-turbo", "vllm-sr"), "vLLM Project"),
    # Thinking Machines publishes Inkling from the org "thinkingmachines", so
    # the org fallback would title-case the lab header to "Thinkingmachines".
    (("inkling",), "Thinking Machines"),
    # Meta publishes Muse from the org "meta-models": the org fallback would
    # title-case the lab header to "Meta Models" and the family key starts with
    # "muse", not "meta".
    (("muse",), "Meta"),
    # Mistral publishes the Mistral 5 preview family as mistralai/NemoChonk-*,
    # so the org fallback would title-case the lab header to "Mistralai" and
    # the family key starts with "nemochonk", not "mistral".  Both prefixes are
    # listed so either the codename or a future Mistral-* repo files under the
    # lab; neither collides with the NVIDIA "nemotron" prefix below.
    (("mistral", "nemochonk"), "Mistral"),
    # NVIDIA publishes its own Nemotron family as nvidia/NVIDIA-Nemotron-*, and
    # the org fallback would render that lab as "Nvidia".  "nemotron" alone
    # never matches today (the family key starts with "nvidia-"), but it is
    # listed so a future nemotron-* repo files under the same lab.
    (("nemotron", "nvidia-nemotron"), "NVIDIA"),
)

# Trailing tokens stripped when reducing a model path to its base-model key,
# so every quant / engine / cache / placement variant of one model lands under
# a single model node.  The strip loop repeats until stable, which is what
# handles chains like -FP8-block.
#
# "it" is intentionally absent: it is part of real model names
# (gemma-4-31B-it), not a variant suffix -- stripping it would merge the
# instruction-tuned Gemma with an unrelated base model.
VARIANT_TOKENS = (
    "fp8",
    "nvfp4",
    "mxfp4",
    "fp4",
    "bf16",
    "fp16",
    "int8",
    "int4",
    "awq",
    "gptq",
    "gguf",
    "block",
    "dynamic",
    "e4m3",
    "e5m2",
    "vllm",
    "sglang",
    "hicache",
    "hicachex3",
    "nohicache",
    "shared",
    "dedicated",
    "replicas",
)
_VARIANT_RE = re.compile(
    r"-?(?:" + "|".join(re.escape(t) for t in VARIANT_TOKENS) + r")(?:x\d+)?$",
    re.IGNORECASE,
)

# Weight-quantization levels, matched ONLY against the model path and the entry
# name.  Deliberately not matched against arguments: a vLLM config carrying
# --kv-cache-dtype fp8 is FP8 in its KV CACHE, not in its weights, and
# labelling it "FP8" would misdescribe the model.
QUANT_RE = re.compile(
    r"(?<![A-Za-z0-9])(NVFP4|MXFP4|FP8|FP4|BF16|FP16|INT8|INT4|AWQ|GPTQ|GGUF)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

FRAMEWORKS: tuple[tuple[str, str], ...] = (
    ("semantic-router", "vLLM-SR"),
    ("vllmaudio", "vLLM-Audio"),
    ("sglang", "SGLang"),
    ("vllm", "vLLM"),
)


def extract_model_id(entry: dict) -> str:
    """Model path from the entry URI, mirroring the JS helper.

    pvc://pvc-name/prefix/org/Model -> org/Model; s3://bucket/key -> key.
    Falls back to the first org/name-shaped argument, which is how an entry
    without a URI names its model.
    """
    uri = entry.get("uri") or ""
    m = re.match(r"^pvc://[^/?]+/[^/]+/([^?]+)", uri)
    if m:
        return m.group(1).rstrip("/")
    m = re.match(r"^s3://[^/?]+/([^?]+)", uri)
    if m:
        # Strip any ?query the way the pvc branch does: an s3 URI can carry
        # the same ?containerPath-style suffix, and leaving it in would put
        # "model?x=1" in the model path and split one model into two nodes.
        return m.group(1).rstrip("/")
    for arg in entry.get("arguments") or []:
        if isinstance(arg, str) and re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", arg):
            return arg
    return ""


def model_display_name(entry: dict) -> str:
    """Human-facing model name: the URI model path without the org segment."""
    model_id = extract_model_id(entry)
    if model_id:
        return model_id.rsplit("/", 1)[-1]
    return str(entry.get("name") or "")


def _strip_variants(name: str) -> str:
    """Drop trailing variant tokens, keeping the original casing."""
    key = re.sub(r"[\s_]+", "-", name)
    previous = None
    while previous != key:
        previous = key
        key = _VARIANT_RE.sub("", key)
    return key.strip("-")


def model_key(entry: dict) -> str:
    """Stable grouping key for the model node (variant suffixes stripped)."""
    key = _strip_variants(model_display_name(entry) or str(entry.get("name") or ""))
    return key.lower() or str(entry.get("catalog_id") or "")


def model_node_name(entry: dict) -> str:
    """Display name for the model node: base model, variants removed.

    The node represents the MODEL, not one packaging of it, so its label must
    not carry a quant/engine suffix -- otherwise "Qwen3.8-27B-FP8" would sit
    above configs that include an NVFP4 build.  Falls back to the raw name
    when stripping would leave nothing (a model genuinely named "FP8").
    """
    raw = model_display_name(entry) or str(entry.get("name") or "")
    stripped = _strip_variants(raw)
    return stripped or raw


def entry_quant(entry: dict) -> str:
    """Weight-quant level of the model, or "" when the entry does not say."""
    blob = model_display_name(entry) + " " + str(entry.get("name") or "")
    found = QUANT_RE.search(blob)
    return found.group(1).upper() if found else ""


def entry_framework(entry: dict) -> str:
    image = str(entry.get("image") or "").lower()
    for needle, label in FRAMEWORKS:
        if needle in image:
            return label
    return "Other"


# Image tags that are ALIASES rather than versions: they keep their name while
# the artifact under them moves, so a catalog row "pinned" to one of these
# still deploys whatever the registry happened to serve that day.  A reference
# with no tag at all implies latest and is treated the same way.
_FLOATING_TAGS = frozenset(
    {"latest", "stable", "main", "master", "dev", "devel", "edge", "nightly", "rolling", "current"}
)


def image_is_pinned(image: str) -> bool:
    """True when the image reference names an immutable artifact.

    A digest (repo@sha256:...) is pinned by definition.  A tag is pinned when
    it is anything other than a floating alias -- v1.0.0-cu130 yes, latest no
    -- and an untagged reference is latest by convention.

    Only the LAST path component is inspected, so a registry port
    (host:5000/repo:tag) is never mistaken for a tag separator.
    """
    ref = (image or "").strip()
    if not ref:
        return False
    if "@" in ref:
        return True
    last = ref.rsplit("/", 1)[-1]
    if ":" not in last:
        return False
    tag = last.rsplit(":", 1)[1]
    return bool(tag) and tag.lower() not in _FLOATING_TAGS


def entry_pinned(entry: dict) -> bool:
    """True when the entry's image is pinned to a version tag or a digest.

    Drives the catalog UI's "unpinned" badge and the MLIS push warning.  A
    floating tag means two operators deploying the same catalog row on
    different days get different inference engines, and nothing in MLIS
    records which one ran.
    """
    return image_is_pinned(str(entry.get("image") or ""))


def entry_hicache(entry: dict) -> bool:
    """True when the serving args actually enable the hierarchical cache.

    Derived from the arguments rather than caching_enabled because that field
    is a broad "model caching is on" flag set on most entries, including ones
    that never enable HiCache.
    """
    for arg in entry.get("arguments") or []:
        text = str(arg).lower()
        if "hierarchical" in text or "hicache" in text:
            return True
    return False


def entry_hicache_storage_backend(entry: dict) -> str:
    """L3 (storage) backend named by --hicache-storage-backend, or "".

    HiCache L2 lives in host memory and needs no L3 backend at all, so this is
    deliberately separate from entry_hicache(): the backend is what tells two
    otherwise identical HiCache configurations apart (kernel/CPU pool vs the
    shared Mooncake store).
    """
    args = [str(arg).strip() for arg in entry.get("arguments") or []]
    for i, arg in enumerate(args):
        lowered = arg.lower()
        if lowered == "--hicache-storage-backend" and i + 1 < len(args):
            return args[i + 1].lower()
        if lowered.startswith("--hicache-storage-backend="):
            return arg.split("=", 1)[1].strip().lower()
    return ""


def entry_mooncake(entry: dict) -> bool:
    """True when the HiCache L3 tier is the Mooncake store.

    Either signal is enough: the storage-backend argument is what SGLang
    actually reads, and the MOONCAKE_* client environment is what a hand-added
    entry (or an entry copied from a live ISVC) is likely to carry.
    """
    if entry_hicache_storage_backend(entry) == "mooncake":
        return True
    # An env-only signal is trusted only when HiCache is actually enabled:
    # MOONCAKE_* vars on an entry with no hierarchical cache are inert, and
    # labelling that entry "Mooncake" (plus the RDMA caveat) would be a lie.
    if not entry_hicache(entry):
        return False
    environment = entry.get("environment") or {}
    return any(str(key).upper().startswith("MOONCAKE_") for key in environment)


# Catalog-only caveat attached to Mooncake configurations.  DERIVED, never
# stored: the seed merge only ADDS entries, so a caveat authored into
# seed_catalog.json would never reach a catalog that already holds the entry --
# and it would ride into the Push-to-MLIS payload.  Deriving it from the
# arguments makes it appear for existing catalogs and keeps the pushed config
# byte-identical to what the user authored.
MOONCAKE_RDMA_CAVEAT: dict = {
    "id": "mooncake-rdma",
    "chip": "RDMA setup",
    "title": "Mooncake needs a patch script for RDMA",
    "body": (
        "The catalog cannot express an RDMA client: the serving pod needs "
        "/dev/infiniband, IPC_LOCK and its own MOONCAKE_LOCAL_HOSTNAME/HOST_ID. "
        "Run scripts/patch-model-mooncake.sh against the deployed ISVC before "
        "you rely on the L3 tier. Without it Mooncake runs over TCP "
        "(MOONCAKE_PROTOCOL=tcp): functional, but not zero-copy -- and it "
        "falls back silently."
    ),
    "commands": [
        {
            "label": "enable RDMA",
            "command": "scripts/patch-model-mooncake.sh --isvc <isvc> --protocol rdma",
        },
        {
            "label": "verify transport",
            "command": ('kubectl -n mooncake logs mooncake-store-0 | grep -iE "tcp_transport|memcpy|infiniband"'),
        },
    ],
}

# Catalog-only caveat for the combination that CANNOT work: a Mooncake L3 tier
# on a hybrid mamba/GDN/KDA model.  DERIVED like the RDMA chip, and for the same
# reasons (a stored caveat never reaches a catalog that already holds the entry,
# and it would ride into the Push-to-MLIS payload).
#
# Observed 2026-12-04 on lmsysorg/sglang:qwen4 with Qwen4-35B-A3B: the Mooncake
# store transfers zero-copy, so it asks each host pool for registered page
# buffer metadata -- and the mamba host pool raises NotImplementedError("Mamba
# storage zero-copy does not carry registered slot side states; use a
# whole-page storage backend").  A hybrid cache page carries KV *and* recurrent
# state, so every transfer hits that pool and the whole batch fails: the L3 tier
# never fills and each write-through logs a traceback.  L2 is untouched.
MOONCAKE_L3_MAMBA_CAVEAT: dict = {
    "id": "mooncake-l3-mamba",
    "chip": "Mooncake L3 no-op",
    "title": "Mooncake L3 cannot back up a mamba/GDN host pool",
    "body": (
        "On a hybrid mamba/GDN/KDA model a HiCache page carries both KV and "
        "recurrent state, and the Mooncake store transfers zero-copy: it asks "
        "each host pool for registered page-buffer metadata. The mamba host "
        "pool cannot provide it (NotImplementedError: Mamba storage zero-copy "
        "does not carry registered slot side states; use a whole-page storage "
        "backend), so the whole transfer fails and the L3 tier NEVER fills -- "
        "every write-through logs HiCache backup failed after 0 tokens / wrote "
        "0 of N tokens. Serving and the L2 host pool are unaffected: L2 is an "
        "in-process copy and never takes this path. Confirmed 2026-12-04 on "
        "lmsysorg/sglang:qwen4 with Qwen4-35B-A3B. The v0.5.23-era Mooncake "
        "entries used the older copy path, and the Mooncake entries moved to "
        "lmsysorg/sglang:v1.0.0-cu130 on 2026-12-08 are still UNVERIFIED for "
        "this, so check the log line before trusting L3 on any hybrid model. "
        "Fix: a whole-page backend "
        "(--hicache-storage-backend file or hf3fs) or drop the L3 tier."
    ),
    "commands": [
        {
            "label": "is L3 actually failing?",
            "command": ('kubectl -n <ns> logs <predictor-pod> -c kserve-container | grep -c "HiCache backup failed"'),
        },
        {
            "label": "is L2 still filling?",
            "command": (
                "kubectl -n <ns> exec <predictor-pod> -- curl -s localhost:8080/metrics | "
                'grep -E "hicache_host_(used|total)_tokens"'
            ),
        },
    ],
}

# Catalog-only caveat attached to the Local Inference Lab vLLM containers.
# DERIVED for the same reason as the Mooncake caveat: one authored into
# seed_catalog.json would never reach a catalog that already holds the entry
# (the seed merge only ADDS), and it would ride into the Push-to-MLIS payload.
#
# NVIDIA publishes this container family's recipes as `docker run` commands
# that pass POD-level settings the AIOLI packaged_models row has no column for
# (db.COLUMNS carries no shm/ipc/volume field): --ipc host, --shm-size 16-32g,
# and a writable /cache volume.  A default Kubernetes pod gets 64 MiB of
# /dev/shm -- which breaks NCCL and vLLM's shared-memory paths -- and a
# read-only rootfs fails on /cache.  MLIS, not this catalog, builds the pod.
LOCAL_INFERENCE_POD_CAVEAT: dict = {
    "id": "local-inference-pod",
    "chip": "shm + /cache",
    "title": "This container needs host IPC and a writable /cache",
    "body": (
        "The published recipe runs under `docker run --ipc host --shm-size 32g` "
        "and mounts a named volume at /cache, but the catalog has no field for "
        "pod-level settings -- MLIS builds the pod from its own template. A "
        "default pod gives /dev/shm 64 MiB, which breaks NCCL and vLLM's "
        "shared-memory paths, and a read-only rootfs fails on /cache. Check the "
        "deployed predictor, then have MLIS supply hostIPC (or a memory-backed "
        "emptyDir of at least 32Gi at /dev/shm) and a writable /cache."
    ),
    "commands": [
        {
            "label": "inspect the predictor pod",
            "command": "kubectl -n <ns> get pod <predictor-pod> -o jsonpath='{.spec.hostIPC} {.spec.volumes}'",
        },
        {
            "label": "check /dev/shm and /cache inside the pod",
            "command": "kubectl -n <ns> exec <predictor-pod> -- df -h /dev/shm /cache",
        },
    ],
}


def entry_local_inference_pod(entry: dict) -> bool:
    """True for the Local Inference Lab vLLM container family."""
    return "local-inference-lab/vllm" in str(entry.get("image") or "").lower()


# Catalog-only caveat attached to configurations that keep the Engram table in
# HOST memory.  DERIVED for the same reason as the two above, and here the
# argument is even stronger: the tuning it names is a NODE-level sysfs knob
# (/sys/kernel/mm/transparent_hugepage/shmem_enabled), which is neither a chart
# value nor a catalog field -- the pod belongs to MLIS, the node belongs to
# whoever provisioned it.  SGLang already asks the kernel for 2 MiB pages; an
# untuned node refuses the madvise SILENTLY, so the model serves fine while
# every number taken on it is quietly incomparable to ours.  The user has to
# meet the requirement before the first benchmark, not after it.
HUGE_PAGES_DOC_URL = (
    "https://github.com/ai-solution-eng/tools/blob/main/model-manager/documentation/gpu-node-hugepages.md"
)

ENGRAM_HUGEPAGES_CAVEAT: dict = {
    "id": "engram-hugepages",
    "chip": "hugepages",
    "hover": (
        "The Engram host table only gets 2 MiB pages when the node's "
        "transparent_hugepage/shmem_enabled is 'advise' -- a node-level knob, "
        "not a catalog field. Click for the runbook."
    ),
    "title": "Engram host table needs huge pages on the serving node",
    "body": (
        "This configuration serves the Engram table from host memory: SGLang "
        "1.0 spells that --engram-config {'placement':'cpu'}, while 0.5.x "
        "used SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE=1 (removed in 1.0). "
        "SGLang asks the kernel for 2 MiB pages via madvise(MADV_HUGEPAGE); "
        "on a node whose "
        "/sys/kernel/mm/transparent_hugepage/shmem_enabled is 'never' that "
        "request is a NO-OP -- no error, no warning -- and the ~97 GiB table "
        "runs on 4 KiB pages. The model still serves; the lookup path is the "
        "part that pays, and any benchmark taken there is not comparable. "
        "The table is allocated at boot, so set the knob and then RESTART the "
        "serving pod. Success is the pod's own boot line: 'engram host table "
        "layer 1: ... 100% huge pages' (0.5.x printed layout=shared; 1.0 "
        "derives the layout from --engram-config, so match the tail)."
    ),
    "link": {
        "url": HUGE_PAGES_DOC_URL,
        "label": "GPU node huge pages: procedure, success marker, rollback",
    },
    "commands": [
        {
            "label": "read the knob on the node",
            "command": "cat /sys/kernel/mm/transparent_hugepage/shmem_enabled",
        },
        {
            "label": "confirm the table got huge pages",
            "command": 'kubectl -n <ns> logs <predictor-pod> | grep -i "engram host table"',
        },
    ],
}


def _env_truthy(value: object) -> bool:
    """False for the ways an env var says "off"; true for everything else."""
    return str(value).strip().lower() not in {"", "0", "false", "no", "off"}


def entry_engram_host_table(entry: dict) -> bool:
    """True when the serving config keeps the Engram table in HOST memory.

    The host table is what the node's THP setting governs: a device-resident
    Engram table never touches the kernel's page allocator, so badging that
    configuration "hugepages" would point the user at a knob that cannot
    change its behaviour.
    """
    for key, value in (entry.get("environment") or {}).items():
        name = str(key).upper()
        if "ENGRAM" in name and "HOST_TABLE" in name and _env_truthy(value):
            return True
    args = [str(a) for a in (entry.get("arguments") or [])]
    for i, arg in enumerate(args):
        lowered = arg.lower()
        if "engram-host-table" in lowered:
            return True
        # SGLang 1.0 removed SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE (the 1.0
        # resolver rejects it outright) and took the placement as JSON:
        #   --engram-config {"placement":"cpu"}   or   --engram-config={...}
        # An omitted key takes the first value, gpu, so only an explicit cpu
        # means the tables are in host memory and the THP knob applies.
        if "--engram-config" in lowered:
            payload = arg.split("=", 1)[1] if "=" in arg else (args[i + 1] if i + 1 < len(args) else "")
            if _engram_placement_is_host(payload):
                return True
    return False


def _engram_placement_is_host(payload: str) -> bool:
    """True when a --engram-config JSON payload selects HOST placement."""
    try:
        cfg = json.loads(payload)
    except (TypeError, ValueError):
        return False
    if not isinstance(cfg, dict):
        return False
    return str(cfg.get("placement", "")).strip().lower() in {"cpu", "host"}


# Catalog-only caveat attached to configurations whose runtime needs CUDA 13.
# The Local Inference Lab container is built against CUDA 13 for the SM120
# (RTX Pro 6000 Blackwell) kernels -- its own notes record CUTE_DSL_ARCH=sm_120a
# / TORCH_CUDA_ARCH_LIST=12.0a -- and a PCAI unit at 1.11 or earlier ships CUDA
# 12.9, so the predictor cannot initialise there.  That is a property of the
# UNIT, not of the entry, so it can only be a caveat.
CUDA13_PCAI_CAVEAT: dict = {
    "id": "cuda13-pcai",
    "chip": "PCAI 1.12.1+",
    "hover": ("PCAI 1.12.1+ only. CUDA 13+ is required and only 12.9 is available on 1.11-"),
    "title": "PCAI 1.12.1+ only: this container needs CUDA 13",
    "body": (
        "PCAI 1.12.1+ only. CUDA 13+ is required and only 12.9 is available on "
        "1.11-. This configuration runs a container built against CUDA 13 for "
        "the SM120 kernels (CUTE_DSL_ARCH=sm_120a, TORCH_CUDA_ARCH_LIST=12.0a), "
        "so a unit on PCAI 1.11 or earlier -- which ships CUDA 12.9 -- fails "
        "at runtime initialisation rather than degrading. Check the unit's "
        "version before you deploy."
    ),
    "commands": [
        {
            "label": "CUDA the pod actually runs",
            "command": 'kubectl -n <ns> exec <predictor-pod> -- python -c "import torch; print(torch.version.cuda)"',
        },
    ],
}


def entry_requires_cuda13(entry: dict) -> bool:
    """True when the configuration's runtime needs a CUDA 13 unit.

    Two signals, either sufficient: the container family (the Local Inference
    Lab runtime is built for CUDA 13), and an explicit SM120 arch target in the
    environment -- which is what actually fails on an older unit, so it is
    trusted even when the image is something else.
    """
    if entry_local_inference_pod(entry):
        return True
    environment = {str(key).upper(): str(value).lower() for key, value in (entry.get("environment") or {}).items()}
    for name in ("CUTE_DSL_ARCH", "TORCH_CUDA_ARCH_LIST"):
        if "120a" in environment.get(name, "") or "12.0a" in environment.get(name, ""):
            return True
    return False


# Catalog-only caveat attached to configurations pinned to a CUDA 12.x vLLM
# image.  The pin is not a mistake -- PCAI 1.11 and earlier ship CUDA 12.9, so a
# cu129 build is the only one that starts there -- but it stops being a
# constraint once the unit moves to 1.12.0 or later, which ships CUDA 13.  Said
# out loud, the user knows the pin is a platform floor rather than the catalog
# being behind upstream.  It is INFO, not a warning: nothing is wrong, and
# nothing has to be done on the unit they have today.
VLLM_LATEST_AFTER_PCAI_CAVEAT: dict = {
    "id": "vllm-latest-after-pcai-112",
    "kind": "info",
    "chip": "vLLM latest",
    "hover": (
        "Pinned to a CUDA 12.9 vLLM image because PCAI 1.11- ships CUDA 12.9. "
        "On PCAI 1.12.0 or later, vllm/vllm-openai:latest runs -- click for the "
        "upgrade path."
    ),
    "title": "cu12.9 pin: vllm/vllm-openai:latest works on PCAI 1.12.0+",
    "body": (
        "The image is pinned to a CUDA 12.9 build (a 'cu129' tag) because a "
        "PCAI unit at 1.11 or earlier ships CUDA 12.9 -- the cu13 images cannot "
        "start there. That pin is a platform floor, not a preference. On PCAI "
        "1.12.0 or later the unit provides CUDA 13 and the stock "
        "vllm/vllm-openai:latest image runs, so the pin can be dropped: edit "
        "this entry's image. Prefer a specific cu13 tag over 'latest' -- "
        "'latest' floats, the catalog badges it 'unpinned', and a redeploy can "
        "then silently pick up a different engine release."
    ),
}


_CUDA12_TAG = re.compile(r"cu12\d", re.IGNORECASE)


def entry_cu12_vllm_pin(entry: dict) -> bool:
    """True for a stock vLLM image pinned to a CUDA 12.x tag.

    Only the upstream repo is matched.  A downstream rebuild (vllmaudio, a
    vendor container) may carry its own CUDA constraint, and telling the user to
    swap that for vllm/vllm-openai would be wrong.
    """
    image = str(entry.get("image") or "").strip()
    if not image:
        return False
    head, _, last = image.rpartition("/")
    name, _, tag = last.partition(":")
    repo = (head + "/" + name) if head else name
    if not repo.lower().endswith("vllm/vllm-openai"):
        return False
    return bool(_CUDA12_TAG.search(tag))


# Catalog-only caveat attached while a Mistral 5 row still pins the Day-0 image.
# The Day-0 build (PR #59465 only) has no SM90 MoE path: its mistral5_hook.py
# falls through to the Triton runner, which dequantizes the MXFP4 routed experts
# to BF16 during process_weights_after_loading, and the BF16 weights do not fit
# an H200 (Nano TP1 about 177 GiB, Flash TP4 about 193 GiB against 139.81 GiB).
# The 2026-12-20 Mistral-5-Nano TP1 deployment OOM'd exactly there.  PR #59565
# carries the Hopper path (SM90 defaults fa3 + humming W4A8, experts stay
# 4-bit); until its rebuilt tag is published and the entry's engine.digest is
# re-pinned, the row cannot boot on H200.  Deriving the caveat from the digest
# means re-pinning the digest is what clears it -- no separate edit.
MISTRAL5_DAY0_DIGEST = "sha256:2a8851e6d4ebc37acedaa249d0925a0aec593659f161e90671016309179ae690"

MISTRAL5_HOPPER_IMAGE_CAVEAT: dict = {
    "id": "mistral5-hopper-image",
    "chip": "H200 needs #59565",
    "hover": (
        "Pinned mistral5 digest is the Day-0 build (PR #59465 only): on H200 its "
        "SM90 hook picks Triton MoE and dequantizes the MXFP4 experts to BF16, "
        "which OOMs at load. Wait for the rebuilt tag carrying PR #59565, then "
        "re-pin the digest."
    ),
    "title": "Pinned mistral5 image is the Day-0 build -- H200 boot OOMs until it is rebuilt",
    "body": (
        "The pinned digest sha256:2a8851e6... is the 2026-12-18 Day-0 image (PR #59465 "
        "only). PR #59565 -- the Hopper path (SM90 defaults --attention-backend fa3 + "
        "--moe-runner-backend humming W4A8: the MXFP4 experts stay 4-bit) -- was still "
        "open on 2026-12-20 and no rebuilt tag had been published. On SM90 the Day-0 "
        "hook resolves moe_runner_backend=triton, whose MoE runner dequantizes the MXFP4 "
        "routed experts to BF16 during process_weights_after_loading; the BF16 weights "
        "do not fit an H200: Nano at TP1 needs about 177 GiB and Flash at TP4 about "
        "193 GiB against 139.81 GiB. The 2026-12-20 Mistral-5-Nano TP1 deployment OOM'd "
        "there (mxfp4.py:1487 _dequant_mxfp4_to_bf16; 137.89 GiB in use, 3.00 GiB "
        "requested, 1.91 GiB free) -- a capacity wall, not a mem-fraction or HiCache "
        "setting, so do not retune flags and retry. The rows pass no --attention-backend "
        "pin, so on the Day-0 digest a launch now resolves the SM90 default "
        "attention_backend=trtllm_mha (no SM90 kernels) and fails before weight load: "
        "the Day-0 image is unusable either way. Wait for the rebuilt "
        "lmsysorg/sglang:mistral5 tag (verify its digest differs from 2a8851e6 and its "
        "push time is after 2026-12-19T04:20Z), re-pin engine.digest to it and boot "
        "once: the launch defaults line must then print attention_backend=fa3 and "
        "moe_runner_backend=humming. Re-pinning the digest is what clears this caveat. "
        "Nano on Hopper is still not validated by PR #59565 ('Not validated: Nano on "
        "Hopper (its cells are unchanged)')."
    ),
    "link": {
        "url": "https://github.com/sgl-project/sglang/pull/59565",
        "label": "sgl-project/sglang PR #59565 - Serve Mistral 5 Flash on Hopper",
    },
    "commands": [
        {
            "label": "is the pod still on the Day-0 build?",
            "command": "kubectl -n <ns> get pod <predictor-pod> -o jsonpath='{.status.containerStatuses[0].imageID}'",
        },
        {
            "label": "which backends did the launch resolve?",
            "command": "kubectl -n <ns> logs <predictor-pod> -c kserve-container | grep -E 'Mistral 5 launch defaults|Load weight (begin|end)'",
        },
    ],
}


def entry_requires_mistral5_hopper_image(entry: dict) -> bool:
    """True while a Mistral 5 row still pins the Day-0 image digest.

    Keyed on the digest rather than the tag: the rebuilt image is expected to
    re-push the same lmsysorg/sglang:mistral5 tag with a new digest, and
    re-pinning engine.digest is the action that makes the row bootable, so it
    must also clear the caveat.  A missing/malformed engine block or a digest
    on a non-Mistral row is simply "not Day-0" (entry_engine is defensive by
    design).
    """
    image = str(entry.get("image") or "").strip().lower()
    if "mistral5" not in image:
        return False
    engine = entry_engine(entry) or {}
    return (engine.get("digest") or "") in ("", MISTRAL5_DAY0_DIGEST)


def entry_mamba_model(entry: dict) -> bool:
    """True when the serving args configure a hybrid recurrent/linear-attention model.

    A mamba/GDN/KDA stack keeps a second host pool for recurrent state next to
    the KV pool, and that pool is what the Mooncake zero-copy L3 path cannot
    export (see MOONCAKE_L3_MAMBA_CAVEAT).  Derived from the arguments rather
    than the model name: SGLang names the group --mamba-* (ssm dtype, radix
    strategy, full-memory ratio, cache size, track interval) and, in the newer
    linear-attention spelling, --linear-attn-*.
    """
    for arg in entry.get("arguments") or []:
        text = str(arg).lower()
        if "mamba" in text or "linear-attn" in text:
            return True
    return False


def entry_mooncake_l3_unsupported(entry: dict) -> bool:
    """True when a Mooncake L3 tier sits on a hybrid mamba/GDN model.

    That combination cannot back up: the store asks the mamba host pool for
    registered page-buffer metadata and the pool raises NotImplementedError, so
    the L3 tier never fills.  Both halves are derived, so the warning appears on
    catalogs that already hold the entry.
    """
    return entry_mooncake(entry) and entry_mamba_model(entry)


def entry_caveats(entry: dict) -> list[dict]:
    """Operational caveats the UI shows for a configuration (never pushed).

    A caveat is something the catalog cannot express in the config itself, so
    the user has to do it by hand after deploy.  Returned as a copy so callers
    cannot mutate the module constants.
    """
    caveats: list[dict] = []
    for detected, template in (
        (entry_mooncake(entry), MOONCAKE_RDMA_CAVEAT),
        (entry_mooncake_l3_unsupported(entry), MOONCAKE_L3_MAMBA_CAVEAT),
        (entry_local_inference_pod(entry), LOCAL_INFERENCE_POD_CAVEAT),
        (entry_engram_host_table(entry), ENGRAM_HUGEPAGES_CAVEAT),
        (entry_requires_cuda13(entry), CUDA13_PCAI_CAVEAT),
        (entry_cu12_vllm_pin(entry), VLLM_LATEST_AFTER_PCAI_CAVEAT),
        (entry_requires_mistral5_hopper_image(entry), MISTRAL5_HOPPER_IMAGE_CAVEAT),
    ):
        if detected:
            caveat = dict(
                template,
                commands=[dict(command) for command in template.get("commands") or []],
            )
            # "link" is a nested dict too: copying the outer dict alone would
            # let one caller's mutation reach every later request.
            if template.get("link"):
                caveat["link"] = dict(template["link"])
            caveats.append(caveat)
    return caveats


# ---------------------------------------------------------------------------
# Superseded model families (MODEL SUPERSEDED marker)
# ---------------------------------------------------------------------------
# A family the catalog still carries -- the seed merge only ADDS entries, so a
# catalog that was seeded with it keeps it -- but which nobody should pick for a
# NEW deployment.  DERIVED and never stored, for the same two reasons the
# caveats are derived: a marker authored into seed_catalog.json would never
# reach a catalog that already holds the entry, and the field would ride into
# the Push-to-MLIS payload.  Keyed by the model node key (model_key), so one
# chip on the MODEL marks every configuration of the family -- including rows a
# user cloned by hand -- instead of repeating the same chip on each leaf.
#
# This is a pointer, not a deprecation with a deadline: the successor may need a
# different engine and a fresh deploy, so "superseded" tells the user which row
# to choose next time, never that the running pod stops working.
#
# Records may carry two display/verification overrides beyond by/since/why:
#   by_label       -- how the successor is named in the hover/title/body.  "by"
#                     must stay the model_key the tree checks against, which for
#                     a repo whose name differs from its product name (NemoChonk
#                     vs Mistral 5) is not what a user should read.
#   successor_grep -- the grep term for the "is the successor deployed?" command;
#                     defaults to the model_key.  Pod/ISVC names follow the
#                     packaged-model name, not the repo key.
SUPERSEDED_MODELS: dict[str, dict] = {
    "cohere-transcribe-03-2026": {
        "by": "cohere-transcribe-2.0",
        "since": "2026-12-09",
        "why": "the same lab's current 2B ASR model, on Cohere's day-0 vLLM engine",
    },
    # 2026-12-19: the Mistral 5 preview family replaces the two H200 models it
    # is sized for -- Flash takes Inkling-2-Small's 4xH200 / 675Gi-835Gi HiCache
    # slot and Nano takes Qwen4-35B-A3B's 1xH200 / 192Gi-256Gi slot.
    # 2026-12-20: the slots stand, but the pinned Day-0 mistral5 digest cannot
    # boot the H200 rows (no #59565 Hopper MoE path -> BF16 dequant of the MXFP4
    # experts; Nano TP1 OOM'd at 137.89 GiB in use). They carry the derived
    # mistral5-hopper-image caveat until the rebuilt tag lands and engine.digest
    # is re-pinned; the pointers below stay because both are still the designed
    # replacements once that image is published.
    "inkling-2-small": {
        "by": "nemochonk-flash-422b-a24b-preview",
        "by_label": "Mistral 5 Flash",
        "since": "2026-12-19",
        "why": "Mistral 5 Flash is sized for the same 4xH200 / 675Gi-835Gi HiCache slot",
        "successor_grep": "-iE '(mistral-5-flash|nemochonk-flash)'",
    },
    "qwen4-35b-a3b": {
        "by": "nemochonk-nano-95b-a7b-preview",
        "by_label": "Mistral 5 Nano",
        "since": "2026-12-19",
        "why": "Mistral 5 Nano is sized for the same 1xH200 / 192Gi-256Gi HiCache slot",
        "successor_grep": "-iE '(mistral-5-nano|nemochonk-nano)'",
    },
}


def entry_superseded(entry: dict) -> dict | None:
    """The model-level "superseded" marker for an entry's family, or None.

    Defensive like every other entry_* derivation: an unknown family is simply
    current, so a rogue or newly added model can never crash the tree render.
    """
    family = model_key(entry)
    record = SUPERSEDED_MODELS.get(family)
    if record is None:
        return None
    successor = record["by"]
    display = record.get("by_label", successor)
    since = record["since"]
    return {
        "by": successor,
        "by_label": display,
        "since": since,
        "chip": "Superseded",
        "hover": f"Superseded by {display} ({since}) -- {record['why']}. Click for what to do.",
        "title": f"Superseded by {display}",
        "body": (
            "This family is still in the catalog on purpose: the seed merge only "
            "ADDS entries, so a catalog that was seeded with it keeps it until the "
            "row is deleted here, and the seed file carries both generations so a "
            "fresh deployment can compare them. Nothing is broken and nothing has "
            f"to be done today -- but a NEW deployment should use the successor row "
            f"this marker names ({display}; model key '{successor}'), which sits in "
            "this catalog, possibly under a different lab. It is not a drop-in "
            "swap: the successor is a new serving recipe (and may need a different "
            "image), so moving to it is a new deploy, not an image bump on this "
            "row. Deleting these rows is what retires them, and a deleted seed row "
            "is recorded in removed_seeds.json so a later upgrade cannot resurrect "
            "it. A predictor already serving this model keeps running until it is "
            "redeployed onto the successor."
        ),
        "commands": [
            {
                "label": "is anything still serving it?",
                "command": f"kubectl get inferenceservices -A | grep {family}",
            },
            {
                "label": "is the successor deployed?",
                "command": f"kubectl get inferenceservices -A | grep {record.get('successor_grep', successor)}",
            },
        ],
    }


# ---------------------------------------------------------------------------
# Optional quality evaluation (eval) block
# ---------------------------------------------------------------------------
#
# Catalog entries carry deployment facts (uri, image, args, env, resources,
# format, tier) — nothing in them says whether a quantised variant
# (FP8/NVFP4/...) is actually as good as the bf16 original, so an entry
# without a score is silently treated as equivalent.  The optional ``eval``
# object closes that gap:
#
#     "eval": {
#         "suite": "mmlu",                # required: which benchmark
#         "score": 84.2,                  # required: finite number, 0..100
#         "baseline_bf16": 86.0,          # optional: bf16 reference on the suite
#         "run_id": "20261028T120000Z",   # optional: the run that measured it
#         "date": "2026-10-28"            # optional: ISO date of the measurement
#     }
#
# The block is stored verbatim and is CATALOG-ONLY: it never rides into the
# Push-to-MLIS payload (db.COLUMNS has no "eval" column) and is not part of
# the configuration fingerprint (versioning.FINGERPRINT_COLUMNS), so adding
# one to an entry changes neither its MLIS identity nor its version.
#
# Full-precision entries (BF16/FP16) ARE the reference a quantised variant is
# judged against — they need no eval — so only a QUANTISED entry without one
# is "unvalidated" (badge in the UI, warning on push).


def _eval_score_ok(value, label: str, name: str) -> None:
    """Sanity-check one score-shaped eval field: a finite number in 0..100
    (both the 0-1 fraction and the 0-100 percent conventions are legal
    scores).  Raises ValueError naming the entry and the field."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(  # noqa: TRY004 - the catalog's validation idiom is ValueError (see validate_eval)
            f"{name!r}: eval.{label} must be a number, got {value!r}"
        )
    if not math.isfinite(value):
        raise ValueError(f"{name!r}: eval.{label} must be a finite number, got {value!r}")
    if not 0 <= value <= 100:
        raise ValueError(f"{name!r}: eval.{label} must be in 0..100, got {value!r}")


def validate_eval(eval_block, name: str = "") -> None:
    """Validate an entry's optional eval block, raising ValueError (naming the
    entry and the offending field) when malformed.  Absent/None is always
    valid — the field is optional.

    This is the catalog's validation idiom: a plain ValueError that the API
    layer turns into a 4xx/502 with a clear message (catalog add/batch and
    the GitHub refresh both surface it).  Unknown extra keys are allowed
    (forward compatibility with future eval sub-fields); the known keys are
    enforced.
    """
    if eval_block is None:
        return
    if not isinstance(eval_block, dict):
        raise ValueError(f"{name!r}: eval must be an object, got {eval_block!r}")  # noqa: TRY004
    suite = eval_block.get("suite")
    if not isinstance(suite, str) or not suite.strip():
        raise ValueError(f"{name!r}: eval.suite is required (non-empty string)")
    score = eval_block.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError(f"{name!r}: eval.score is required (finite number in 0..100)")  # noqa: TRY004
    _eval_score_ok(score, "score", name)
    # baseline_bf16 is OPTIONAL (the documented shape is float|None): only
    # validate it when the entry actually carries one. Passing the absent
    # key's None through the score check rejected every entry that omitted
    # the baseline — which is most of them.
    baseline = eval_block.get("baseline_bf16")
    if baseline is not None:
        _eval_score_ok(baseline, "baseline_bf16", name)
    run_id = eval_block.get("run_id")
    if run_id is not None and not isinstance(run_id, str):
        raise ValueError(f"{name!r}: eval.run_id must be a string when present, got {run_id!r}")
    date = eval_block.get("date")
    if date is not None:
        if not isinstance(date, str):
            raise ValueError(f"{name!r}: eval.date must be an ISO date (YYYY-MM-DD) string, got {date!r}")
        try:
            # Format validation only: a date literal has no timezone, so
            # there is nothing to localise (DTZ007 is about aware instants).
            datetime.strptime(date, "%Y-%m-%d")  # noqa: DTZ007
        except ValueError:
            raise ValueError(f"{name!r}: eval.date {date!r} is not a valid ISO date (YYYY-MM-DD)") from None


def entry_eval(entry: dict) -> dict | None:
    """The entry's eval block, or None when absent or malformed.

    Defensive by design, like every other entry_* derivation: a bad block is
    treated as absent here so a rogue entry can never crash the tree render
    or the push path — REJECTION happens at the entry boundary
    (validate_eval in Catalog.add / merge_entries), not at render time.
    """
    eval_block = entry.get("eval")
    if not isinstance(eval_block, dict):
        return None
    suite = eval_block.get("suite")
    score = eval_block.get("score")
    if not isinstance(suite, str) or not suite.strip():
        return None
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
        return None
    return eval_block


# Weight levels that ARE the model itself (full precision) — the reference a
# quantised variant is judged against.  Everything else entry_quant() can
# detect is a quantised/derived variant.
_FULL_PRECISION_QUANTS = frozenset({"BF16", "FP16"})


def entry_unvalidated(entry: dict) -> bool:
    """True when the entry is a QUANTISED variant with no recorded eval.

    A full-precision entry (BF16/FP16) is the baseline itself, and an entry
    whose quant cannot be determined ("") is not claimed to be quantised —
    neither earns the badge.  This drives both the catalog UI's
    "unvalidated" badge and the MLIS push warning.
    """
    quant = entry_quant(entry)
    if not quant or quant in _FULL_PRECISION_QUANTS:
        return False
    return entry_eval(entry) is None


# ---------------------------------------------------------------------------
# Optional engine provenance block (ENGINE)
# ---------------------------------------------------------------------------
#
# An image tag says which artifact to pull; it does not say which inference
# engine release that artifact IS, nor whether anyone ever booted the pair.
# lmsysorg/sglang:latest moving from v0.5.22 to v0.5.23 and then to v1.0.0
# under a fixed catalog row is exactly the drift this block records:
#
#     "engine": {
#         "version": "v1.0.0-cu130",        # release tag, "" when unknown
#         "digest": "sha256:02dea624...",   # resolved digest, "" when unknown
#         "validated": "",                  # ISO date of the last BOOT that
#                                           # verified it, "" when never
#         "source": "registry-manifest"     # free-text provenance
#     }
#
# Resolving a tag to a digest is PROVENANCE, not validation: it proves which
# artifact the row will pull, not that the configuration boots.  Record the
# resolution date in the entry's notes and leave ``validated`` empty until a
# boot reproduces the recorded ledger.
#
# The block is stored verbatim and is CATALOG-ONLY: it never rides into the
# Push-to-MLIS payload (db.COLUMNS has no "engine" column) and is not part of
# the configuration fingerprint (versioning.FINGERPRINT_COLUMNS), so recording
# provenance never mints an MLIS version on its own -- changing the image tag
# is what does that.  Same contract as the eval block.

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def validate_engine(engine_block, name: str = "") -> None:
    """Validate an entry's optional engine block, raising ValueError (naming
    the entry and the offending field) when malformed.  Absent/None is always
    valid -- the field is optional.

    Same idiom as validate_eval: a plain ValueError the API layer turns into a
    4xx/502 with a clear message (catalog add/batch and the GitHub refresh both
    surface it).  Unknown extra keys are allowed for forward compatibility;
    the known keys are enforced.
    """
    if engine_block is None:
        return
    if not isinstance(engine_block, dict):
        raise ValueError(f"{name!r}: engine must be an object, got {engine_block!r}")  # noqa: TRY004
    for key in ("version", "digest", "validated", "source"):
        value = engine_block.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(  # noqa: TRY004 - the catalog's validation idiom is ValueError (see validate_eval)
                f"{name!r}: engine.{key} must be a string, got {value!r}"
            )
    digest = engine_block.get("digest") or ""
    if digest and not digest.startswith("sha256:"):
        raise ValueError(f"{name!r}: engine.digest must be a sha256: digest, got {digest!r}")
    validated = engine_block.get("validated") or ""
    if validated and not _ISO_DATE_RE.match(validated):
        raise ValueError(f"{name!r}: engine.validated must be an ISO date (YYYY-MM-DD), got {validated!r}")


def entry_engine(entry: dict) -> dict | None:
    """The entry's engine block, or None when absent or malformed.

    Defensive by design, like every other entry_* derivation: a bad block is
    treated as absent here so a rogue entry can never crash the tree render or
    the push path -- REJECTION happens at the entry boundary (validate_engine
    in Catalog.add / merge_entries), not at render time.
    """
    engine = entry.get("engine")
    if not isinstance(engine, dict):
        return None
    for key in ("version", "digest", "validated", "source"):
        value = engine.get(key)
        if value is not None and not isinstance(value, str):
            return None
    return engine


def entry_rust_frontend(entry: dict) -> bool:
    """True when the entry switches SGLang's HTTP frontend to the Rust server.

    SGLang 1.0 has no CLI flag for it: SGLANG_RUST_SERVER=1 is the only switch.
    The Rust frontend replaces the request path (tokenizer, chat template,
    multimodal preprocessing, access log) while the scheduler stays Python, so
    it is a dimension a user chooses between -- not a detail of the recipe.
    """
    environment = {str(key).upper(): str(value) for key, value in (entry.get("environment") or {}).items()}
    value = environment.get("SGLANG_RUST_SERVER")
    return value is not None and _env_truthy(value)


def entry_shared_gpu(entry: dict) -> bool:
    """True when the config is meant to share a GPU with other models."""
    tags = str((entry.get("metadata") or {}).get("tags") or "").lower()
    name = str(entry.get("name") or "").lower()
    return "shared" in name or "shared_gpu" in tags


def entry_lab(entry: dict) -> str:
    """Lab that publishes the model family (falls back to the URI org)."""
    family = model_key(entry)
    for prefixes, label in LAB_PREFIXES:
        if any(family.startswith(p) for p in prefixes):
            return label
    model_id = extract_model_id(entry)
    if "/" in model_id:
        org = model_id.split("/", 1)[0]
        return org.replace("-", " ").replace("_", " ").title()
    return "Other"


def entry_gpus(entry: dict) -> str:
    for field in ("resource_limit_gpu", "resource_request_gpu"):
        value = entry.get(field)
        if value not in (None, ""):
            return str(value)
    return "0"


def entry_gpu_count(entry: dict) -> int:
    """Integer GPU count a configuration reserves (0 when it reserves none).

    The resource fields are free-form JSON (a string "4" or a number 4 both
    occur), so an unparseable or negative value degrades to 0 -- the same
    fail-safe as entry_gpus, which keeps a rogue entry from crashing the tree
    render or the GPU-count filter.  The count is DERIVED, never stored, and
    drives the catalog's min/max window: 0 means a shared configuration that
    reserves no whole GPU, not a configuration without a GPU.
    """
    try:
        value = float(entry_gpus(entry))
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(value) or value < 0:
        return 0
    return int(value)


def entry_publisher(entry: dict) -> str:
    """Org segment of the model path (the repo the weights came from).

    Shown only when two configurations of the same model are otherwise
    indistinguishable: the catalog really does carry the same model from two
    different publishers (e.g. a Firworks FP8 quant and a RedHatAI
    compressed-tensors quant of gemma-4-26B-A4B-it, same served-model-name),
    and without the publisher the two leaves would read identically.
    """
    model_id = extract_model_id(entry)
    return model_id.split("/", 1)[0] if "/" in model_id else ""


def config_label(entry: dict, *, with_publisher: bool = False) -> str:
    """Compact one-line label for a configuration leaf.

    Carries the dimensions a user actually chooses between -- GPU class,
    serving framework, quantization, GPU count, HiCache, its L3 backend
    (Mooncake), shared-GPU -- so two leaves under one model node are
    distinguishable without opening either.
    """
    tier = str(entry.get("tier") or "")
    parts = [TIER_LABELS.get(tier, tier or "\u2014"), entry_framework(entry)]
    quant = entry_quant(entry)
    if quant:
        parts.append(quant)
    parts.append(entry_gpus(entry) + " GPU")
    if entry_hicache(entry):
        parts.append("HiCache")
    # L3 tier: without it a Mooncake config and the L2-only config it was
    # cloned from render the same label, and the user cannot tell which one
    # carries the RDMA caveat.
    if entry_mooncake(entry):
        parts.append("Mooncake")
    # Frontend: the Rust server is a different request path (and access log),
    # so an A/B entry must not render the same label as its Python sibling.
    if entry_rust_frontend(entry):
        parts.append("Rust frontend")
    if entry_shared_gpu(entry):
        parts.append("Shared")
    if with_publisher:
        publisher = entry_publisher(entry)
        if publisher:
            parts.append(publisher)
    return " \u00b7 ".join(parts)


# Per-GPU specs shown in the catalog tier headers: the quantization levels the
# card supports and its VRAM. NVFP4 needs Blackwell tensor cores, so only the
# RTX Pro 6000 lists it; H200 (Hopper) and L40S (Ada) do FP8.  H200 also lists
# MXFP4: the Mistral 5 preview checkpoints are mixed MXFP4-expert / MXFP8-or-
# BF16-dense, and the H200 rows serve them (BF16-dequant or W4A8, never NVFP4).
# BF16 is listed for H200 since the Muse Glimmer 1.5 rows: its H200 recipe is
# the BF16 checkpoint (the NVFP4 checkpoint is Blackwell-only).
TIER_INFO = {
    "h200": {"quants": ["FP8", "MXFP4", "BF16"], "vram_gb": 141},
    "rtx-pro-6000": {"quants": ["FP8", "NVFP4"], "vram_gb": 96},
    "l40s": {"quants": ["FP8"], "vram_gb": 48},
}

# Default GPU-count window for the catalog's min/max filter, per GPU class.
# H200 nodes are provisioned with four GPUs and RTX Pro 6000 / L40S nodes with
# two, so the catalog opens on the configurations that fit one of those nodes
# instead of every configuration in the file.  The "" key is the All view.
# These are DEFAULTS ONLY: the page's two number inputs are editable, blank
# means that end is unbounded, and the UI re-seeds them from here whenever the
# GPU class changes.  A count of 0 (a shared configuration that reserves no
# whole GPU) sits outside the default window, so it is reached by lowering the
# minimum to 0.
GPU_COUNT_DEFAULTS: dict[str, dict[str, int]] = {
    "": {"min": 1, "max": 4},
    "h200": {"min": 1, "max": 4},
    "rtx-pro-6000": {"min": 1, "max": 2},
    "l40s": {"min": 1, "max": 2},
}


class Catalog:
    def __init__(self, path: str):
        self.path = Path(path)
        self.removed_path = self.path.with_name("removed_seeds.json")
        self.entries: list[dict] = []
        self._removed_seed_ids: set[str] = set()
        self._seed_ids: set[str] = set()
        self._load()

    def _load(self) -> None:
        self._removed_seed_ids = self._read_removed_seeds()
        if self.path.exists():
            self.entries = json.loads(self.path.read_text())
        else:
            self.entries = []
        changed = self._normalize_versions()
        changed = self._merge_seed() or changed
        if changed or not self.path.exists():
            self._save()

    def _normalize_versions(self) -> bool:
        """Force every entry's version to 1 (MLIS assigns the real one at push).

        Entries pulled from a local MLIS arrive carrying that instance's
        version (v9 for DeepSeek, v8 for GLM), which made the same model a
        different version on every unit.  The version is an MLIS-side sequence
        now (versioning.plan_push), so the catalog stores 1 and the push result
        reports what was actually assigned.  Returns True when anything
        changed, so the caller saves the normalised catalog.
        """
        changed = False
        for entry in self.entries:
            if entry.get("version") != 1:
                entry["version"] = 1
                changed = True
        return changed

    def _read_removed_seeds(self) -> set[str]:
        if self.removed_path.exists():
            return set(json.loads(self.removed_path.read_text()))
        return set()

    def _write_removed_seeds(self) -> None:
        self.removed_path.parent.mkdir(parents=True, exist_ok=True)
        self.removed_path.write_text(json.dumps(sorted(self._removed_seed_ids), indent=2))

    def _merge_seed(self) -> bool:
        if not SEED_FILE.exists():
            return False
        seed_entries = json.loads(SEED_FILE.read_text())
        self._seed_ids = {e.get("catalog_id") for e in seed_entries if e.get("catalog_id")}
        return bool(self.merge_entries(seed_entries, source="seed")["added"])

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.entries, indent=2))

    def merge_entries(self, entries: list[dict], source: str = "seed") -> dict:
        """Merge external catalog entries (seed file or GitHub refresh).

        Same rules as the on-start seed merge: add only entries whose
        catalog_id is not present and not explicitly removed, so a refresh
        ships new entries without overwriting user edits or resurrecting
        removed ones.  Returns counters for the API response.
        """
        if not isinstance(entries, list):
            raise TypeError("catalog payload must be a JSON array of entries")
        present = {e.get("catalog_id") for e in self.entries}
        added = skipped = removed = 0
        for entry in entries:
            if not isinstance(entry, dict):
                skipped += 1
                continue
            cid = entry.get("catalog_id")
            if not cid:
                skipped += 1
                continue
            if cid in present:
                skipped += 1
            elif cid in self._removed_seed_ids:
                removed += 1
            else:
                # EVAL: a bad block in a seed/GitHub payload is a LOUD startup
                # failure (seed) or a 502 "invalid catalog JSON from GitHub" —
                # never a silently skipped entry.
                validate_eval(entry.get("eval"), str(entry.get("name") or ""))
                validate_engine(entry.get("engine"), str(entry.get("name") or ""))
                # Same normalisation as the on-load pass: a seed file or a
                # GitHub refresh may carry an inherited MLIS version.
                entry = dict(entry)
                entry["version"] = 1
                self.entries.append(entry)
                present.add(cid)
                added += 1
        if added:
            self._save()
        return {"source": source, "added": added, "skipped": skipped, "removed": removed}

    def all(self) -> list[dict]:
        return list(self.entries)

    def list_by_tier(self) -> dict[str, list[dict]]:
        by: dict[str, list[dict]] = {t: [] for t in TIERS}
        for e in self.entries:
            tier = e.get("tier", "")
            by.setdefault(tier, []).append(e)
        for tier, entries in by.items():
            entries.sort(key=lambda e: (e.get("name", "").lower(), e.get("catalog_id", "")))
        return by

    def tree(self) -> list[dict]:
        """Group entries into lab > model > configuration nodes.

        Returns a list of labs (alphabetical, "Other" last) each holding its
        models (alphabetical) each holding its configuration entries sorted by
        the displayed leaf label.  Every entry appears exactly once: entries
        that fail to derive a lab or model key fall into the "Other" lab /
        their own single-config model node rather than being dropped.
        """
        labs: dict[str, dict[str, list[dict]]] = {}
        for entry in self.entries:
            lab = entry_lab(entry)
            key = model_key(entry) or str(entry.get("catalog_id") or "")
            labs.setdefault(lab, {}).setdefault(key, []).append(entry)

        out: list[dict] = []
        for lab in sorted(labs, key=lambda name: (name == "Other", name.lower())):
            # Annotated because the node dicts now carry MIXED value types
            # (str / int / list / dict|None for the superseded marker), and
            # without it mypy infers one union for every key -- which turns
            # len(m["configs"]) below into an error on untouched code.
            models: list[dict] = []
            for key in sorted(labs[lab]):
                entries = sorted(
                    labs[lab][key],
                    key=lambda e: (config_label(e).lower(), str(e.get("catalog_id") or "")),
                )
                models.append(
                    {
                        "key": key,
                        "name": model_node_name(entries[0]) or key,
                        # MODEL SUPERSEDED: derived marker for a family still
                        # packaged but no longer the one to pick (None when the
                        # family is current).  Model-level, not per config: the
                        # whole family is superseded together.
                        "superseded": entry_superseded(entries[0]),
                        "configs": self._config_nodes(entries),
                    }
                )
            out.append(
                {
                    "name": lab,
                    "model_count": len(models),
                    "config_count": sum(len(m["configs"]) for m in models),
                    "models": models,
                }
            )
        return out

    @staticmethod
    def _config_nodes(entries: list[dict]) -> list[dict]:
        """Build the configuration leaves for one model node.

        Leaves are labelled by their distinguishing dimensions.  When two of
        them still collide (the catalog genuinely carries the same model from
        two publishers), the publisher is appended to BOTH labels -- so a user
        can always tell two leaves apart, and a label never changes just
        because a sibling was added.
        """
        labels = [config_label(e) for e in entries]
        counts: dict[str, int] = {}
        for label in labels:
            counts[label] = counts.get(label, 0) + 1
        nodes = []
        for entry, label in zip(entries, labels):
            if counts[label] > 1:
                label = config_label(entry, with_publisher=True)
            nodes.append(
                {
                    "label": label,
                    "framework": entry_framework(entry),
                    "quant": entry_quant(entry),
                    "hicache": entry_hicache(entry),
                    "mooncake": entry_mooncake(entry),
                    "caveats": entry_caveats(entry),
                    # EVAL: the stored block (None when absent) plus the
                    # derived "unvalidated" flag the UI badges on.
                    "eval": entry_eval(entry),
                    "unvalidated": entry_unvalidated(entry),
                    # ENGINE: provenance of the pinned image plus the derived
                    # "pinned" flag the UI badges on.
                    "engine": entry_engine(entry),
                    "pinned": entry_pinned(entry),
                    "shared_gpu": entry_shared_gpu(entry),
                    "gpus": entry_gpus(entry),
                    # Numeric form of "gpus" for the min/max window: the UI
                    # filters on this, not on the display string.
                    "gpu_count": entry_gpu_count(entry),
                    "publisher": entry_publisher(entry),
                    "model_id": extract_model_id(entry),
                    "entry": entry,
                }
            )
        return nodes

    def add(self, entry: dict) -> dict:
        entry = dict(entry)
        # EVAL: reject a malformed block at the entry boundary (clear error
        # naming the entry and field) instead of storing it and discovering
        # the problem at render/push time.
        validate_eval(entry.get("eval"), str(entry.get("name") or ""))
        # ENGINE: same boundary rule -- reject a malformed engine block here
        # rather than storing it and discovering it at render/push time.
        validate_engine(entry.get("engine"), str(entry.get("name") or ""))
        entry["catalog_id"] = uuid.uuid4().hex[:12]
        if entry.get("tier") not in TIERS:
            entry["tier"] = TIERS[0]
        # MLIS assigns the real version at push time (versioning.plan_push);
        # storing an authored one here is what made one model v9 on one unit
        # and v1 on another.
        entry["version"] = 1
        if entry.get("metadata") is None:
            entry["metadata"] = {"tags": "", "modelCategory": "other"}
        if entry.get("environment") is None:
            entry["environment"] = {}
        if entry.get("arguments") is None:
            entry["arguments"] = []
        if entry.get("project") is None:
            entry["project"] = ""
        if entry.get("caching_enabled") is None:
            entry["caching_enabled"] = False
        if entry.get("registry") is None:
            entry["registry"] = None
        self.entries.append(entry)
        self._save()
        return entry

    def remove(self, catalog_id: str) -> bool:
        before = len(self.entries)
        self.entries = [e for e in self.entries if e.get("catalog_id") != catalog_id]
        if len(self.entries) < before:
            if catalog_id in self._seed_ids:
                self._removed_seed_ids.add(catalog_id)
                self._write_removed_seeds()
            self._save()
            return True
        return False
