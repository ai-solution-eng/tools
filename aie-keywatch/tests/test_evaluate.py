from __future__ import annotations

from datetime import timedelta

from aie_keywatch.evaluate import due_alerts, next_state, parse_thresholds

from .conftest import NOW, make_key

T = [5, 3, 1, 0]
GRACE = timedelta(hours=24)


def alerts(keys, state=None, projects=None, models=None):
    return due_alerts(keys, state or {}, NOW, T, projects or [], models or [], GRACE)


def test_far_future_key_is_silent() -> None:
    assert alerts([make_key(days=27)]) == []


def test_five_day_warning_fires_once() -> None:
    a = alerts([make_key(days=4.9)])
    assert [(x.key.name, x.threshold) for x in a] == [("isvc-ep-1", 5)]
    assert alerts([make_key(days=4.9)], state={"isvc-ep-1": 5}) == []


def test_next_threshold_fires_after_previous_was_sent() -> None:
    assert [x.threshold for x in alerts([make_key(days=2.5)], {"isvc-ep-1": 5})] == [3]
    assert alerts([make_key(days=2.5)], {"isvc-ep-1": 3}) == []


def test_key_first_seen_late_gets_one_alert_for_the_most_urgent_threshold() -> None:
    a = alerts([make_key(days=0.5)])
    assert len(a) == 1 and a[0].threshold == 1


def test_expired_key_alerts_with_threshold_zero_then_stops() -> None:
    a = alerts([make_key(days=-0.2)], {"isvc-ep-1": 1})
    assert len(a) == 1 and a[0].threshold == 0 and a[0].expired
    assert alerts([make_key(days=-0.2)], {"isvc-ep-1": 0}) == []


def test_long_expired_keys_are_ignored() -> None:
    assert alerts([make_key(days=-3)]) == []


def test_boundary_exactly_five_days_counts() -> None:
    assert len(alerts([make_key(days=5.0)])) == 1


def test_filters_by_project_and_model_globs() -> None:
    keys = [
        make_key("a", 2, model="ministral", project="project-models"),
        make_key("b", 2, model="gemma3-1b", project="project-user-skoch"),
    ]
    assert [x.key.name for x in alerts(keys, projects=["project-models"])] == ["a"]
    assert [x.key.name for x in alerts(keys, models=["gemma*"])] == ["b"]
    assert [x.key.name for x in alerts(keys, projects=["project-user-*"], models=["gemma*"])] == [
        "b"
    ]
    assert alerts(keys, projects=["nope"]) == []


def test_alerts_sorted_most_urgent_first() -> None:
    a = alerts([make_key("late", 4), make_key("soon", 0.5)])
    assert [x.key.name for x in a] == ["soon", "late"]


def test_next_state_records_and_prunes_deleted_keys() -> None:
    keys = [make_key("a", 2)]
    new = next_state({"a": 5, "gone": 1}, alerts(keys, {"a": 5}), keys)
    assert new == {"a": 3}


def test_parse_thresholds() -> None:
    assert parse_thresholds("1, 5,3 ,0,5") == [5, 3, 1, 0]
