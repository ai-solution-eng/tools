"""Unit tests for the MLIS API client (app/mlis_api.py).

Why these exist
---------------
MLIS owns deployment state; this app is only a client of its REST API.  Every
payload shape and error mapping pinned here is a contract with an upstream we
do not control, so the tests hold the conversion at the boundary: snake_case in,
camelCase out, and a tolerant read side (the API has emitted both spellings).
No cluster and no network -- every call runs through httpx.MockTransport, so a
red test means the contract changed, not the environment.
"""

import asyncio
import json

import httpx
import pytest

from model_manager.app import mlis_api as m

API = "http://mlis.test:8080"


def _config(**over):
    """A writes-enabled config so a write test fails on its assertion, not the gate."""
    base = {"api_url": API, "writes_enabled": True}
    base.update(over)
    return m.MlisConfig(**base)


def _call(handler, operation, *, config=None, token="test-token", read_token=""):
    """Drive one client operation over a MockTransport; return (result, requests).

    The requests list is what lets a gate test prove no request was even
    attempted -- a refusal that still dials upstream is not a refusal.
    """
    seen = []

    def _handle(request):
        seen.append(request)
        return handler(request)

    async def _go():
        client = m.MlisClient(config or _config(), token, transport=httpx.MockTransport(_handle), read_token=read_token)
        return await operation(client)

    return asyncio.run(_go()), seen


def _json(payload, status=200):
    return lambda request: httpx.Response(status, json=payload)


# ---------------------------------------------------------------------------
# resolve_api_url
# ---------------------------------------------------------------------------


def test_resolve_api_url_treats_empty_and_whitespace_as_unset():
    # An empty apiUrl is how a site turns the feature off; it must not become a
    # base_url of " " that httpx only rejects later, at request time.
    assert m.resolve_api_url("") == ""
    assert m.resolve_api_url("   ") == ""
    assert m.resolve_api_url(None) == ""


def test_resolve_api_url_strips_the_trailing_slash():
    # The client appends "/api/v1/..." itself, so a configured trailing slash
    # would produce "//api/v1" and a 404 that looks like a wrong version.
    assert m.resolve_api_url("http://mlis:8080/") == "http://mlis:8080"
    assert m.resolve_api_url("  http://mlis:8080//  ") == "http://mlis:8080"


def test_resolve_api_url_rejects_an_unsubstituted_placeholder():
    # PCAI substitutes ${DOMAIN_NAME} before rendering the chart; a render
    # outside PCAI leaves the literal.  Treating it as configured turns a
    # values mistake into a DNS error that looks like a cluster outage.
    placeholder = "https://mlis." + chr(36) + "{DOMAIN_NAME}"
    assert m.resolve_api_url(placeholder) == ""


def test_resolve_api_url_keeps_plain_http():
    # The in-cluster service is plain HTTP on purpose (no egress proxy, no
    # platform-CA TLS gap), so a plain http URL must survive untouched.
    url = "http://aioli-master-service-hpe-mlis.mlis.svc.cluster.local:8080"
    assert m.resolve_api_url(url) == url


# ---------------------------------------------------------------------------
# parse_bool / MlisConfig.from_env
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", [None, "maybe", "", "  "])
def test_parse_bool_falls_back_on_unrecognised_input(raw):
    # A typo in values must not silently flip a safety gate; the default wins.
    assert m.parse_bool(raw, True) is True
    assert m.parse_bool(raw, False) is False


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", " yes ", "on"])
def test_parse_bool_accepts_true_spellings(raw):
    assert m.parse_bool(raw, False) is True


@pytest.mark.parametrize("raw", ["0", "false", "False", " no ", "off"])
def test_parse_bool_accepts_false_spellings(raw):
    assert m.parse_bool(raw, True) is False


def test_from_env_defaults_match_the_chart_contract():
    # The chart defaults are the contract (mlis.* values); a drift here is a
    # silently disabled feature or, worse, silently enabled writes.
    cfg = m.MlisConfig.from_env({})
    assert cfg.enabled is True
    assert cfg.api_url == m.DEFAULT_API_URL
    assert cfg.verify_tls is True
    assert cfg.timeout == 15.0
    assert cfg.writes_enabled is False
    assert cfg.token_source == "caller"
    assert cfg.token_secret_name == ""
    assert cfg.token_secret_namespace == ""
    assert cfg.token_secret_key == "AUTH_TOKEN"
    assert cfg.configured is True


def test_from_env_reads_every_override():
    cfg = m.MlisConfig.from_env(
        {
            "MLIS_ENABLED": "false",
            "MLIS_API_URL": "https://mlis.example/api-root/",
            "MLIS_VERIFY_TLS": "false",
            "MLIS_TIMEOUT_SECONDS": "30",
            "MLIS_WRITES_ENABLED": "true",
            "MLIS_TOKEN_SOURCE": "SECRET",
            "MLIS_TOKEN_SECRET_NAME": "mlis-token",
            "MLIS_TOKEN_SECRET_NAMESPACE": "mlis",
            "MLIS_TOKEN_SECRET_KEY": "TOKEN",
        }
    )
    assert cfg.enabled is False
    assert cfg.api_url == "https://mlis.example/api-root"
    assert cfg.verify_tls is False
    assert cfg.timeout == 30.0
    assert cfg.writes_enabled is True
    assert cfg.token_source == "secret"
    assert cfg.token_secret_name == "mlis-token"
    assert cfg.token_secret_namespace == "mlis"
    assert cfg.token_secret_key == "TOKEN"


@pytest.mark.parametrize("raw", ["abc", "0", "-5", ""])
def test_from_env_garbage_timeout_falls_back_to_the_default(raw):
    # A zero/negative timeout would make every call fail instantly, which the
    # UI reports as "MLIS is down" -- the least diagnosable failure there is.
    assert m.MlisConfig.from_env({"MLIS_TIMEOUT_SECONDS": raw}).timeout == 15.0


def test_from_env_garbage_token_source_falls_back_to_caller():
    # An unknown tokenSource must not silently select the service-identity
    # path: it costs per-user attribution, so it is opt-in only.
    assert m.MlisConfig.from_env({"MLIS_TOKEN_SOURCE": "bogus"}).token_source == "caller"


def test_from_env_cannot_accidentally_enable_writes():
    # The writes gate guards destructive actions: only an explicit truthy
    # value may open it, and garbage must leave it closed.
    assert m.MlisConfig.from_env({"MLIS_WRITES_ENABLED": "maybe"}).writes_enabled is False
    assert m.MlisConfig.from_env({"MLIS_WRITES_ENABLED": ""}).writes_enabled is False
    assert m.MlisConfig.from_env({"MLIS_WRITES_ENABLED": "true"}).writes_enabled is True


def test_from_env_blank_api_url_disables_the_client():
    cfg = m.MlisConfig.from_env({"MLIS_API_URL": "   "})
    assert cfg.api_url == ""
    assert cfg.configured is False


# ---------------------------------------------------------------------------
# build_create_payload
# ---------------------------------------------------------------------------


def _create(**over):
    spec = {"name": "qwen-38-27b", "namespace": "project-user-x", "model": "qwen3.8-27b.v16"}
    spec.update(over)
    return m.build_create_payload(spec)


def test_create_payload_prefers_the_packaged_model_id():
    # A name cannot say WHICH version to deploy; the id can, and the object
    # model explicitly allows it.
    payload = _create(model_id="model-uuid", model="qwen3.8-27b.v16")
    assert payload["model"] == "model-uuid"


def test_create_payload_requires_name_and_namespace():
    with pytest.raises(ValueError, match="name is required"):
        _create(name="")
    with pytest.raises(ValueError, match="name is required"):
        _create(name="   ")
    with pytest.raises(ValueError, match="namespace is required"):
        _create(namespace="  ")
    with pytest.raises(ValueError, match="model_id"):
        m.build_create_payload({"name": "n", "namespace": "ns"})


def test_create_payload_rejects_a_name_that_is_not_a_dns_label():
    # The name becomes the InferenceService name and the endpoint's first
    # label.  Anything else is accepted by MLIS and then fails in the
    # controller with nothing in the UI to explain it, so it is refused here
    # -- before MLIS is called at all.
    for bad in ("deepseek-v41-flash-", "-leading", "Qwen-27b", "qwen.27b", "qwen_27b", "qwen 27b", "a" * 64):
        with pytest.raises(ValueError, match="lowercase letters, digits and dashes"):
            _create(name=bad)


def test_create_payload_keeps_digits_in_the_name():
    # Digits are legal in a DNS label, and every real deployment here has them.
    assert _create(name="llama-3-1-8b-instruct")["name"] == "llama-3-1-8b-instruct"


def test_create_payload_rejects_a_namespace_that_is_not_a_dns_label():
    with pytest.raises(ValueError, match="namespace must be lowercase letters, digits and dashes"):
        _create(namespace="project-user-X")


def test_create_payload_omits_a_blank_project():
    # MLIS derives the project from the namespace when it is absent; sending
    # "" would file the deployment under an empty project.
    assert "project" not in _create(project="  ")


def test_create_payload_drops_a_project_that_only_restates_the_namespace():
    # PCAI 1.10 MLIS answers "assigning a resource to project <name> is not
    # supported. Omit the project specification", and newer builds derive the
    # project from the namespace anyway -- so the redundant spelling must never
    # reach the wire.  It is exactly what the deploy dialog used to derive from
    # the namespace, which is why clearing the field did not help.
    assert "project" not in _create(namespace="project-user-x", project="user-x")
    assert "project" not in _create(namespace="project-user-x", project="project-user-x")
    assert "project" not in _create(namespace="project-user-x", project="  user-x  ")


def test_create_payload_still_sends_a_project_that_differs_from_the_namespace():
    # Filing a deployment under another project is the explicit caller choice;
    # only a build that supports project assignment can honour it, and MLIS
    # says which by name.  The prefixed spelling is canonicalised rather than
    # sent as a namespace, the same rule the catalog push applies.
    assert _create(namespace="project-user-x", project="shared")["project"] == "shared"
    assert _create(namespace="project-user-x", project="project-shared")["project"] == "shared"


def test_create_payload_defaults_authentication_to_required():
    # A deployed model is an endpoint: it must not become unauthenticated just
    # because the caller omitted the flag.
    assert _create()["security"] == {"authenticationRequired": True}
    assert _create(authentication_required=False)["security"] == {"authenticationRequired": False}


def test_create_payload_fills_autoscaling_from_the_fixed_one_defaults():
    # MLIS defaults to a fixed-1 deployment (min=max=1, rps, target 0).  A
    # partial block would let the server pick its own defaults for the rest,
    # so the client completes the block before sending it.
    payload = _create(auto_scaling={"min_replicas": 2})
    assert payload["autoScaling"] == {"minReplicas": 2, "maxReplicas": 2, "metric": "rps", "target": 0}


def test_create_payload_keeps_an_explicit_autoscaling_block():
    payload = _create(auto_scaling={"min_replicas": 1, "max_replicas": 4, "metric": "cpu", "target": 55})
    assert payload["autoScaling"] == {"minReplicas": 1, "maxReplicas": 4, "metric": "cpu", "target": 55}


def test_create_payload_omits_autoscaling_when_not_requested():
    # Absent means "MLIS own default", which is the same fixed-1 policy.  An
    # empty block would be a partial body instead.
    assert "autoScaling" not in _create()
    assert "autoScaling" not in _create(auto_scaling={})


def test_create_payload_defaults_canary_and_goal_status():
    payload = _create()
    assert payload["canaryTrafficPercent"] == 100
    assert payload["goalStatus"] == "Ready"


def test_create_payload_keeps_canary_zero():
    # 0 is falsy: an `or 100` here would silently undo "no canary traffic".
    assert _create(canary_traffic_percent=0)["canaryTrafficPercent"] == 0
    assert _create(canary_traffic_percent=25)["canaryTrafficPercent"] == 25


def test_create_payload_sends_numbers_as_integer_literals():
    # MLIS's request reader parses integer literals only: a float literal
    # such as 0.0 is a *parse* error there ("expected comma after object
    # element"), so the body never reaches MLIS's field checks and the 400
    # blames the syntax.  json.dumps writes every Python float with a
    # mandatory .0, which is how a correct form became an unreadable request.
    payload = _create(
        auto_scaling={"min_replicas": 1, "max_replicas": 2, "metric": "rps", "target": 0},
        canary_traffic_percent=100,
    )
    assert isinstance(payload["autoScaling"]["target"], int)
    assert isinstance(payload["canaryTrafficPercent"], int)
    body = json.dumps(payload, separators=(",", ":"))
    assert '"target":0.0' not in body
    assert '"canaryTrafficPercent":100.0' not in body


def test_create_payload_refuses_a_fractional_target():
    # A fractional target cannot be expressed to MLIS at all, so it is
    # refused with the field named rather than rounded (which would change
    # the policy) or sent (which MLIS cannot parse).
    with pytest.raises(ValueError, match="autoscaling target must be a whole number"):
        _create(auto_scaling={"min_replicas": 1, "max_replicas": 2, "target": 0.5})


def test_create_payload_refuses_a_fractional_canary():
    with pytest.raises(ValueError, match="canary traffic percent must be a whole number"):
        _create(canary_traffic_percent=12.5)


def test_create_payload_keeps_an_explicit_goal_status():
    assert _create(goal_status="Paused")["goalStatus"] == "Paused"
    assert _create(goal_status="  ")["goalStatus"] == "Ready"


def test_create_payload_omits_empty_environment_and_arguments():
    # An empty map/list is not the same as absent: MLIS would overwrite the
    # packaged model env/args with nothing.
    payload = _create(environment={}, arguments=[])
    assert "environment" not in payload
    assert "arguments" not in payload


def test_create_payload_carries_environment_and_arguments():
    payload = _create(environment={"K": "V", "": "ignored"}, arguments=["--flag", " "])
    assert payload["environment"] == {"K": "V"}
    assert payload["arguments"] == ["--flag"]


@pytest.mark.parametrize("value", [None, 0, 1, "1", "junk"])
def test_create_payload_omits_pipeline_parallel_size_at_one_or_below(value):
    # Sending 1 would tell MLIS to take the multi-node path for a single pod.
    assert "pipelineParallelSize" not in _create(pipeline_parallel_size=value)


def test_create_payload_carries_pipeline_parallel_size_above_one():
    assert _create(pipeline_parallel_size=4)["pipelineParallelSize"] == 4


def test_create_payload_carries_the_priority_class_name():
    assert _create(priority_class_name="model-manager-gpu-high-priority")["priorityClassName"] == (
        "model-manager-gpu-high-priority"
    )


def test_create_payload_omits_a_blank_priority_class_name():
    # Absent/blank means "MLIS default"; an empty priorityClassName is not a
    # class name and would fail downstream.
    assert "priorityClassName" not in _create()
    assert "priorityClassName" not in _create(priority_class_name="  ")


def test_create_payload_rejects_a_non_object_body():
    with pytest.raises(ValueError, match="JSON object"):
        m.build_create_payload([1, 2])


# ---------------------------------------------------------------------------
# build_update_payload
# ---------------------------------------------------------------------------


def test_update_payload_stays_partial():
    # PUT is a partial update on this API.  Echoing the whole object back would
    # rewrite fields the caller never touched -- e.g. unpause a paused rollout.
    assert m.build_update_payload({"goal_status": "Paused"}) == {"goalStatus": "Paused"}


def test_update_payload_preserves_canary_zero():
    # The regression this pins: an `if canary:` drops 0, so the caller can
    # never turn a canary off again.
    assert m.build_update_payload({"canary_traffic_percent": 0}) == {"canaryTrafficPercent": 0}


def test_update_payload_rejects_an_empty_body():
    with pytest.raises(ValueError, match="no supported fields"):
        m.build_update_payload({})
    with pytest.raises(ValueError, match="no supported fields"):
        m.build_update_payload({"unsupported": True})


def test_update_payload_sends_security_only_when_provided():
    # False must be expressible (turn auth off) without defaulting to true;
    # an absent key must stay absent.
    assert m.build_update_payload({"authentication_required": False}) == {"security": {"authenticationRequired": False}}
    assert "security" not in m.build_update_payload({"goal_status": "Ready"})


def test_update_payload_sends_explicitly_cleared_env_and_args():
    # On update an explicit empty map/list is a real instruction (clear it),
    # unlike create where it is noise.
    assert m.build_update_payload({"environment": {}}) == {"environment": {}}
    assert m.build_update_payload({"arguments": []}) == {"arguments": []}


def test_update_payload_maps_model_id_onto_model():
    assert m.build_update_payload({"model_id": "model-uuid"}) == {"model": "model-uuid"}


def test_update_payload_only_sends_pipeline_above_one():
    assert "pipelineParallelSize" not in m.build_update_payload({"goal_status": "Ready", "pipeline_parallel_size": 1})
    assert m.build_update_payload({"pipeline_parallel_size": 2}) == {"pipelineParallelSize": 2}


# ---------------------------------------------------------------------------
# normalize_deployment / normalize_model
# ---------------------------------------------------------------------------


def test_normalize_deployment_reads_camel_case():
    item = m.normalize_deployment(
        {
            "id": "dep-1",
            "name": "qwen3.8-27b",
            "namespace": "project-user-x",
            "project": "user-x",
            "model": "qwen3.8-27b.v16",
            "goalStatus": "Ready",
            "state": {
                "endpoint": "https://qwen.example/predict",
                "trafficPercentage": 100,
                "nativeAppName": "qwen-predictor-00001",
                "failureInfo": ["Pending GPU"],
            },
            "secondaryState": {"status": "Progressing"},
            "autoScaling": {"minReplicas": 1, "maxReplicas": 3},
            "security": {"authenticationRequired": True},
        }
    )
    assert item["id"] == "dep-1"
    assert item["name"] == "qwen3.8-27b"
    assert item["namespace"] == "project-user-x"
    assert item["project"] == "user-x"
    assert item["model"] == "qwen3.8-27b.v16"
    assert item["model_name"] == "qwen3.8-27b"
    assert item["goal_status"] == "Ready"
    assert item["endpoint"] == "https://qwen.example/predict"
    assert item["traffic_percentage"] == 100.0
    assert item["failure_info"] == ["Pending GPU"]
    assert item["native_app_name"] == "qwen-predictor-00001"
    assert item["min_replicas"] == 1
    assert item["max_replicas"] == 3
    assert item["authentication_required"] is True
    assert item["secondary_status"] == "Progressing"


def test_normalize_deployment_reads_snake_case():
    # The API has emitted both spellings across versions; a deployment must not
    # lose its endpoint because the key was snake_case that day.
    item = m.normalize_deployment(
        {
            "id": "dep-2",
            "goal_status": "Paused",
            "endpoint": "https://flat.example/predict",
            "state": {"traffic_percentage": "25", "native_app_name": "app", "failure_info": "oops"},
            "autoscaling": {"min_replicas": 2, "max_replicas": 2},
            "security": {"authentication_required": False},
        }
    )
    assert item["goal_status"] == "Paused"
    assert item["endpoint"] == "https://flat.example/predict"
    assert item["traffic_percentage"] == 25.0
    assert item["native_app_name"] == "app"
    assert item["failure_info"] == ["oops"]
    assert item["min_replicas"] == 2
    assert item["max_replicas"] == 2
    assert item["authentication_required"] is False


def test_normalize_deployment_exposes_the_priority_class_name():
    # "" is the API's shape for "no override"; the picker treats it as Default.
    assert m.normalize_deployment({"priorityClassName": "model-manager-gpu-high-priority"})["priority_class_name"] == (
        "model-manager-gpu-high-priority"
    )
    assert m.normalize_deployment({"priorityClassName": ""})["priority_class_name"] == ""
    assert m.normalize_deployment({})["priority_class_name"] == ""


def test_normalize_deployment_accepts_a_bare_string_model():
    assert m.normalize_deployment({"model": "qwen3.8-27b.v16"})["model_name"] == "qwen3.8-27b"


def test_normalize_deployment_accepts_a_dict_model():
    # Some versions inline the packaged model as an object rather than its name.
    item = m.normalize_deployment({"model": {"name": "qwen3.8-27b.v3"}})
    assert item["model"] == "qwen3.8-27b.v3"
    assert item["model_name"] == "qwen3.8-27b"


def test_normalize_deployment_is_total_for_an_empty_object():
    # A page render must not 500 because one deployment is mid-rollout and its
    # state block has not been written yet.
    item = m.normalize_deployment({})
    assert set(item) == {
        "id",
        "name",
        "namespace",
        "project",
        "model",
        "model_id",
        "model_name",
        "model_version",
        "status",
        "goal_status",
        "endpoint",
        "traffic_percentage",
        "failure_info",
        "native_app_name",
        "min_replicas",
        "max_replicas",
        "metric",
        "target",
        "pipeline_parallel_size",
        "priority_class_name",
        "canary_traffic_percent",
        "environment",
        "arguments",
        "authentication_required",
        "secondary_status",
    }
    assert item["id"] == ""
    assert item["model_name"] == ""
    assert item["traffic_percentage"] is None
    assert item["failure_info"] == []
    assert item["min_replicas"] is None
    assert item["authentication_required"] is None


@pytest.mark.parametrize("raw", [None, "garbage", [1, 2], 7])
def test_normalize_deployment_is_total_for_a_non_object(raw):
    assert m.normalize_deployment(raw)["id"] == ""
    assert m.normalize_deployment(raw)["failure_info"] == []


def test_normalize_deployment_wraps_a_non_list_failure_info():
    # failureInfo has been seen as a bare string; the UI renders a list, so a
    # string must become one item rather than be iterated character by character.
    assert m.normalize_deployment({"state": {"failureInfo": "Pending GPU"}})["failure_info"] == ["Pending GPU"]


def test_normalize_deployment_falls_back_to_the_requested_canary():
    # state.trafficPercentage is the LIVE split and wins; canaryTrafficPercent is
    # the REQUESTED one and is the only value a not-yet-reconciled object has.
    assert m.normalize_deployment({"canaryTrafficPercent": 40})["traffic_percentage"] == 40.0
    both = m.normalize_deployment({"canaryTrafficPercent": 40, "state": {"trafficPercentage": 10}})
    assert both["traffic_percentage"] == 10.0


def test_normalize_model_reads_the_dialog_fields():
    item = m.normalize_model(
        {
            "id": "m1",
            "name": "qwen3.8-27b",
            "version": "16",
            "image": {"name": "registry.example/qwen:16"},
            "project": "user-x",
            "description": "27B instruct",
            "updatedAt": "2026-12-02T14:00:00Z",
        }
    )
    assert item == {
        "id": "m1",
        "name": "qwen3.8-27b",
        "version": 16,
        "image": "registry.example/qwen:16",
        "project": "user-x",
        "description": "27B instruct",
        "last_modified": "2026-12-02T14:00:00Z",
    }


# The "last modified" field name is not in the documented object model, but the
# MLIS UI renders that column, so the value is definitely in the payload.  The
# lookup has to survive whichever spelling this release uses.


@pytest.mark.parametrize(
    "raw",
    [
        {"updatedAt": "2026-12-02T14:00:00Z"},
        {"updated_at": "2026-12-02T14:00:00Z"},
        {"lastModified": "2026-12-02T14:00:00Z"},
        {"last_modified": "2026-12-02T14:00:00Z"},
        {"modifiedAt": "2026-12-02T14:00:00Z"},
        {"createdAt": "2026-12-02T14:00:00Z"},
        {"timestamp": "2026-12-02T14:00:00Z"},
    ],
)
def test_normalize_model_finds_the_last_modified_field(raw):
    assert m.normalize_model(raw)["last_modified"] == "2026-12-02T14:00:00Z"


def test_normalize_model_prefers_modification_over_creation():
    item = m.normalize_model({"createdAt": "2026-11-01T00:00:00Z", "updatedAt": "2026-12-02T14:00:00Z"})
    assert item["last_modified"] == "2026-12-02T14:00:00Z"


def test_timestamp_text_accepts_epoch_seconds_and_milliseconds():
    # 1e11 ms is 1973, so anything larger cannot be seconds.
    assert m.timestamp_text(1764691200).startswith("2025-12-02")
    assert m.timestamp_text(1764691200000).startswith("2025-12-02")
    assert m.timestamp_text(None) is None
    assert m.timestamp_text("") is None
    assert m.timestamp_text(True) is None


def test_normalize_model_accepts_a_bare_image_string():
    assert m.normalize_model({"image": "registry.example/qwen:16"})["image"] == "registry.example/qwen:16"


def test_normalize_model_is_total():
    assert m.normalize_model({}) == {
        "id": "",
        "name": "",
        "version": None,
        "image": "",
        "project": "",
        "description": "",
        "last_modified": None,
    }
    assert m.normalize_model(None)["version"] is None


# ---------------------------------------------------------------------------
# MlisClient against httpx.MockTransport
# ---------------------------------------------------------------------------


def test_config_reads_the_read_token_secret_from_env():
    # A project-scoped MLIS hides other users' deployments from the caller's
    # token; the read token is the documented way to see the whole unit
    # without moving the write identity.
    cfg = m.MlisConfig.from_env(
        {
            "MLIS_READ_TOKEN_SECRET_NAME": "mlis-reader",
            "MLIS_READ_TOKEN_SECRET_NAMESPACE": "model-manager",
            "MLIS_READ_TOKEN_SECRET_KEY": "TOKEN",
        }
    )
    assert cfg.read_token_configured is True
    assert cfg.read_token_secret_name == "mlis-reader"
    assert cfg.read_token_secret_namespace == "model-manager"
    assert cfg.read_token_secret_key == "TOKEN"


def test_config_without_a_read_token_is_not_configured():
    # Empty name means reads keep using the caller token: the default must
    # not silently require a second Secret.
    assert m.MlisConfig.from_env({}).read_token_configured is False


def test_client_reads_with_the_read_token_and_writes_with_the_caller_token():
    # Reads may run as the service identity so the whole unit is visible;
    # writes must not, because MLIS's audit trail has to name the caller.

    def listed(request):
        return httpx.Response(200, json={"deployments": []})

    _, reads = _call(listed, lambda c: c.list_deployments(), read_token="reader-token")
    assert reads[0].headers["authorization"] == "Bearer reader-token"

    def created(request):
        return httpx.Response(201, json={"id": "dep-1"})

    _, writes = _call(created, lambda c: c.create_deployment({"name": "n"}), read_token="reader-token")
    assert writes[0].headers["authorization"] == "Bearer test-token"


def test_client_sends_the_bearer_token_and_json_accept():
    # MLIS authorizes with the CALLER token, so the header is the whole auth
    # story: without it every call is an anonymous 401.
    body, seen = _call(_json([{"id": "dep-1"}]), lambda c: c.list_deployments())
    assert body == [{"id": "dep-1"}]
    request = seen[0]
    assert request.method == "GET"
    assert str(request.url) == f"{API}/api/v1/deployments"
    assert request.headers["authorization"] == "Bearer test-token"
    assert request.headers["accept"] == "application/json"


def test_client_unwraps_a_bare_array_and_an_envelope():
    # The deployments endpoint has returned both a bare array and an object
    # wrapper depending on version; pinning one would break on an upgrade.
    bare, _ = _call(_json([{"id": "dep-1"}]), lambda c: c.list_deployments())
    wrapped, _ = _call(_json({"deployments": [{"id": "dep-2"}]}), lambda c: c.list_deployments())
    assert bare == [{"id": "dep-1"}]
    assert wrapped == [{"id": "dep-2"}]


def test_client_lists_models_from_the_models_path():
    models, seen = _call(_json({"models": [{"id": "m1"}]}), lambda c: c.list_models())
    assert models == [{"id": "m1"}]
    assert str(seen[0].url) == f"{API}/api/v1/models"


@pytest.mark.parametrize("status", [401, 403])
def test_client_maps_auth_failures_to_unauthorized(status):
    # 403 is an auth answer from MLIS RBAC, not a generic upstream error: the UI
    # renders it as "sign in again", not "MLIS is broken".
    with pytest.raises(m.MlisUnauthorized) as excinfo:
        _call(_json({"detail": "token expired"}, status=status), lambda c: c.list_deployments())
    assert excinfo.value.status == 401
    assert "token expired" in str(excinfo.value)


def test_client_maps_a_server_error_to_502():
    # The app must not forward an upstream 500 as its own 500: that reads as an
    # app bug instead of "MLIS is failing".
    with pytest.raises(m.MlisError) as excinfo:
        _call(_json({"detail": "boom"}, status=500), lambda c: c.list_deployments())
    assert type(excinfo.value) is m.MlisError
    assert excinfo.value.status == 502
    assert "500" in excinfo.value.message
    assert "boom" in str(excinfo.value)


def test_client_carries_mlis_detail_text_for_a_4xx():
    # MLIS own explanation ("a deployment named ... already exists") is the only
    # actionable thing in a 400, so it must survive the mapping verbatim.
    with pytest.raises(m.MlisError) as excinfo:
        _call(
            _json({"detail": "a deployment named qwen already exists"}, status=400),
            lambda c: c.create_deployment({"name": "qwen"}),
        )
    assert excinfo.value.status == 400
    assert "a deployment named qwen already exists" in str(excinfo.value)


def test_client_returns_an_empty_dict_for_204():
    # DELETE answers 204 with no body; a JSON parse there would turn a success
    # into a 502.
    body, _ = _call(lambda request: httpx.Response(204), lambda c: c.delete_deployment("dep-1"))
    assert body == {}


def test_client_maps_a_connect_error_to_502_with_an_actionable_hint():
    # The raw exception names TLS/DNS; the hint names the two values that fix
    # it, because the raw text sends people to the wrong place.

    def boom(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(m.MlisError) as excinfo:
        _call(boom, lambda c: c.list_deployments())
    assert excinfo.value.status == 502
    assert "mlis.apiUrl" in excinfo.value.hint
    assert "mlis.verifyTls" in excinfo.value.hint
    assert API in excinfo.value.message


@pytest.mark.parametrize(
    "operation",
    [
        lambda c: c.create_deployment({"name": "x"}),
        lambda c: c.update_deployment("dep-1", {"goalStatus": "Paused"}),
        lambda c: c.delete_deployment("dep-1"),
    ],
    ids=["create", "update", "delete"],
)
def test_client_refuses_writes_when_disabled_without_a_request(operation):
    # The gate must fail before the socket: a refusal that still dials MLIS is
    # not a gate, and the audit trail would show a request that never happened.
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={})

    with pytest.raises(m.MlisWritesDisabled) as excinfo:
        _call(handler, operation, config=_config(writes_enabled=False))
    assert excinfo.value.status == 403
    assert "writes are disabled" in str(excinfo.value)
    assert calls == []


def test_client_refuses_an_empty_token_without_a_request():
    # An empty bearer would be sent as "Bearer " and MLIS would answer 401 with
    # a message about an invalid token -- the app says what is actually wrong.
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=[])

    with pytest.raises(m.MlisUnauthorized) as excinfo:
        _call(handler, lambda c: c.list_deployments(), token="   ")
    assert excinfo.value.status == 401
    assert "no token" in str(excinfo.value)
    assert calls == []


# ---------------------------------------------------------------------------
# Full-document update bodies
#
# MLIS rejects a PUT that omits the namespace ("Changing the deployment
# namespace is not supported"), and anything else omitted would be reset if the
# server treats the body as a replace.  So the update payload is the current
# object with the requested fields changed.
# ---------------------------------------------------------------------------


CURRENT_DEPLOYMENT = {
    "id": "dep-1",
    "name": "qwen3.8-27b",
    "namespace": "project-user-x",
    "project": "user-x",
    "model": "qwen3.8-27b.v16",
    "goalStatus": "Ready",
    "canaryTrafficPercent": 100,
    "autoScaling": {"minReplicas": 1, "maxReplicas": 2, "metric": "rps", "target": 0},
    "security": {"authenticationRequired": True},
    "environment": {"HF_HOME": "/mnt/hf"},
    "arguments": ["--max-model-len", "8192"],
    "pipelineParallelSize": 2,
}


def test_update_payload_without_a_current_object_is_just_the_changes():
    # The validation pass uses this shape: it answers "is there anything to do"
    # before a round trip is spent fetching the object.
    assert m.build_update_payload({"goal_status": "Paused"}) == {"goalStatus": "Paused"}


def test_update_payload_echoes_identity_and_untouched_fields():
    payload = m.build_update_payload({"goal_status": "Paused"}, current=CURRENT_DEPLOYMENT)
    assert payload["goalStatus"] == "Paused"
    for key in ("name", "namespace", "project", "model"):
        assert payload[key] == CURRENT_DEPLOYMENT[key], key
    assert payload["autoScaling"] == CURRENT_DEPLOYMENT["autoScaling"]
    assert payload["security"] == CURRENT_DEPLOYMENT["security"]
    assert payload["canaryTrafficPercent"] == 100
    assert payload["environment"] == {"HF_HOME": "/mnt/hf"}
    assert payload["arguments"] == ["--max-model-len", "8192"]
    assert payload["pipelineParallelSize"] == 2


def test_update_payload_sets_and_clears_the_priority_class_name():
    # "" is a real value -- it clears the override back to MLIS's default -- so
    # it must survive as a key rather than be treated as "not supplied".
    assert m.build_update_payload({"priority_class_name": "model-manager-gpu-low-priority"}) == {
        "priorityClassName": "model-manager-gpu-low-priority"
    }
    assert m.build_update_payload({"priority_class_name": ""}) == {"priorityClassName": ""}


def test_update_payload_echoes_priority_and_node_selectors():
    # MLIS reads an omitted key as empty. A pause/scale/edit that drops these
    # would clear a priority set elsewhere (observed on the lab cluster), so
    # every update carries them back unchanged.
    current = {
        **CURRENT_DEPLOYMENT,
        "priorityClassName": "model-manager-gpu-high-priority",
        "nodeSelectors": {"kubernetes.io/arch": "amd64"},
    }
    payload = m.build_update_payload({"goal_status": "Paused"}, current=current)
    assert payload["priorityClassName"] == "model-manager-gpu-high-priority"
    assert payload["nodeSelectors"] == {"kubernetes.io/arch": "amd64"}


def test_update_payload_lets_an_explicit_priority_win_over_the_current_value():
    current = {**CURRENT_DEPLOYMENT, "priorityClassName": "model-manager-gpu-high-priority"}
    payload = m.build_update_payload({"priority_class_name": ""}, current=current)
    assert payload["priorityClassName"] == ""


def test_update_payload_lets_the_request_win_over_the_current_object():
    payload = m.build_update_payload(
        {"goal_status": "Ready", "canary_traffic_percent": 0, "environment": {"A": "1"}},
        current={**CURRENT_DEPLOYMENT, "goalStatus": "Paused"},
    )
    assert payload["goalStatus"] == "Ready"
    assert payload["canaryTrafficPercent"] == 0
    assert payload["environment"] == {"A": "1"}


def test_update_payload_omits_identity_fields_the_current_object_does_not_have():
    # Sending an empty namespace would be a change, which is the exact failure
    # this echo exists to avoid.
    payload = m.build_update_payload({"goal_status": "Paused"}, current={"id": "dep-2", "name": "x", "namespace": ""})
    assert "namespace" not in payload
    assert payload["name"] == "x"


def test_update_payload_ignores_unknown_current_fields():
    # Read-only state must not be echoed back: the server owns it.
    payload = m.build_update_payload(
        {"goal_status": "Paused"},
        current={**CURRENT_DEPLOYMENT, "status": "Ready", "state": {"endpoint": "https://x"}},
    )
    assert "status" not in payload
    assert "state" not in payload
    assert "id" not in payload


# ---------------------------------------------------------------------------
# probe_endpoint -- "will this token get through?"
#
# The verdict is the product: a refused token, an endpoint that answers, and an
# endpoint we could not reach are three different facts, and only the first two
# say anything about the credential.
# ---------------------------------------------------------------------------


def _probe(handler, token="test-token"):
    """Drive one probe over a MockTransport; return the result dict."""

    async def go():
        return await m.probe_endpoint("http://svc:80", token, transport=httpx.MockTransport(handler))

    return asyncio.run(go())


def test_probe_reports_authenticated_on_200():
    result = _probe(lambda request: httpx.Response(200, json={"data": []}))
    assert result["verdict"] == "authenticated"
    assert result["attempts"] == [{"path": "/v1/models", "status": 200, "error": ""}]


def test_probe_reports_rejected_on_401_and_stops():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(401, json={"detail": "no"})

    result = _probe(handler)
    assert result["verdict"] == "rejected"
    assert seen == ["/v1/models"], "a refusal is final; no second path is tried"


def test_probe_tries_health_when_the_first_path_is_missing():
    # 404 means the request cleared auth -- the path just is not served.
    def handler(request):
        if request.url.path == "/health":
            return httpx.Response(200, text="ok")
        return httpx.Response(404)

    result = _probe(handler)
    assert result["verdict"] == "authenticated"
    assert [attempt["path"] for attempt in result["attempts"]] == ["/v1/models", "/health"]


def test_probe_still_authenticates_when_no_path_exists():
    result = _probe(lambda request: httpx.Response(404))
    assert result["verdict"] == "authenticated"
    assert "no such path" in result["detail"]


def test_probe_reports_unreachable_on_a_transport_error():
    def handler(request):
        raise httpx.ConnectError("no route to host")

    result = _probe(handler)
    assert result["verdict"] == "unreachable"
    assert "ConnectError" in result["detail"]
    assert result["attempts"][0]["status"] is None


def test_probe_does_not_let_a_later_failure_overwrite_an_answer():
    # /v1/models answered 404 (so auth passed); /health then timed out.  The
    # verdict must stay "authenticated" -- the endpoint was reached.
    def handler(request):
        if request.url.path == "/health":
            raise httpx.ConnectError("connection reset")
        return httpx.Response(404)

    result = _probe(handler)
    assert result["verdict"] == "authenticated"
    assert len(result["attempts"]) == 2


def test_probe_sends_the_bearer_token():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200)

    _probe(handler, token="abc.def.ghi")
    assert seen["auth"] == "Bearer abc.def.ghi"


def test_client_refuses_when_unconfigured():
    # Disabled or no apiUrl is a 503 with the values to change, not a DNS error.
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=[])

    with pytest.raises(m.MlisNotConfigured) as excinfo:
        _call(handler, lambda c: c.list_deployments(), config=m.MlisConfig(api_url=""))
    assert excinfo.value.status == 503
    assert "mlis.apiUrl" in str(excinfo.value)
    assert calls == []


# ---------------------------------------------------------------------------
# Packaged-model resolution
#
# The live API sends the packaged-model ID in the deployment model field (the
# object model allows name or id, and this release sends the id). The table and
# the catalog join both key on the NAME, so the models list resolves it.
# ---------------------------------------------------------------------------


def test_resolve_models_maps_the_packaged_model_id_to_a_name():
    dep = m.normalize_deployment({"id": "d1", "model": "fec15c63-fdf0-41dd-a518-b650d2d2ed1a"})
    models = [{"id": "fec15c63-fdf0-41dd-a518-b650d2d2ed1a", "name": "qwen3.8-27b", "version": 16}]
    [resolved] = m.resolve_models([dep], models)
    assert resolved["model_id"] == "fec15c63-fdf0-41dd-a518-b650d2d2ed1a"
    assert resolved["model_name"] == "qwen3.8-27b"
    assert resolved["model_version"] == 16


def test_resolve_models_keeps_the_parsed_name_when_the_id_is_unknown():
    # A deployment can outlive the packaged model it references; the row must
    # still render with whatever name the string carried.
    dep = m.normalize_deployment({"id": "d1", "model": "glm-5.v9"})
    [resolved] = m.resolve_models([dep], [])
    assert resolved["model_id"] == ""
    assert resolved["model_name"] == "glm-5"
    assert resolved["model_version"] == 9


def test_resolve_models_tolerates_a_model_without_a_version():
    dep = m.normalize_deployment({"id": "d1", "model": "pm-1"})
    [resolved] = m.resolve_models([dep], [{"id": "pm-1", "name": "cohere-transcribe"}])
    assert resolved["model_name"] == "cohere-transcribe"
    assert resolved["model_version"] is None


def test_resolve_models_leaves_the_input_list_untouched():
    dep = m.normalize_deployment({"id": "d1", "model": "pm-1"})
    original = [dep]
    m.resolve_models(original, [{"id": "pm-1", "name": "x", "version": 2}])
    assert original[0]["model_name"] == "pm-1"


def test_client_rejects_a_non_json_success_body():
    # A 200 with HTML (a proxy login page, say) must surface as an MLIS error
    # with the status, not as a JSONDecodeError traceback in the page.
    with pytest.raises(m.MlisError) as excinfo:
        _call(lambda request: httpx.Response(200, text="<html>login</html>"), lambda c: c.list_deployments())
    assert excinfo.value.status == 502
    assert "non-JSON" in excinfo.value.message
