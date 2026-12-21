"""Model-root markers for the Downloaded-models inventory (S3 source).

The S3 download Job uploads a repo's files flat to
``s3://<bucket>/<prefix>/<org>/<Model>/<file>``; ``storage.scan_s3`` identifies
a model by a metadata marker sitting at that model root. ``config.json`` covers
HuggingFace-transformers repos; Mistral-Large-3 and the Mistral 5 preview repos
(e.g. mistralai/NemoChonk-*) ship NO ``config.json`` — their model root carries
``params.json`` + ``tekken.json`` + ``consolidated.safetensors.index.json``.
Both layouts must be recognized; non-markers and wrong depth are skipped.
"""

from model_manager.app.storage import MODEL_ROOT_MARKERS, _s3_model_from_key

PREFIX = "large-models/"


def test_config_json_marks_model_root():
    assert _s3_model_from_key("large-models/acme/Model/config.json", PREFIX) == "acme/Model"


def test_mistral_native_markers_mark_model_root():
    # Mistral-Large-3 / Mistral 5 preview: the repo ships no config.json.
    repo = "mistralai/NemoChonk-Nano-95B-A7B-Preview"
    for name in ("params.json", "tekken.json", "consolidated.safetensors.index.json"):
        assert name in MODEL_ROOT_MARKERS
        assert _s3_model_from_key(f"large-models/{repo}/{name}", PREFIX) == repo


def test_mistral_native_gate_files_are_markers():
    # The downloader Job's completion gate accepts params.json + tekken.json
    # for Mistral-native snapshots; both must be recognized by the S3 scan too.
    assert {"params.json", "tekken.json"} <= MODEL_ROOT_MARKERS


def test_non_marker_files_do_not_mark_model_root():
    for name in ("README.md", "LICENSE.md", "consolidated-00001-of-00004.safetensors"):
        assert _s3_model_from_key(f"large-models/acme/Model/{name}", PREFIX) == ""


def test_wrong_depth_is_skipped():
    # A marker directly under the prefix or one segment short is not a model.
    assert _s3_model_from_key("large-models/config.json", PREFIX) == ""
    assert _s3_model_from_key("large-models/org/config.json", PREFIX) == ""


def test_nested_file_under_model_root_still_maps_to_org_model():
    # e.g. an image/ or subdirectory marker: the model id stays the two
    # segments after the prefix (pre-existing behaviour).
    assert _s3_model_from_key("large-models/acme/Model/sub/config.json", PREFIX) == "acme/Model"


def test_no_prefix():
    assert _s3_model_from_key("mistralai/M/params.json", "") == "mistralai/M"
