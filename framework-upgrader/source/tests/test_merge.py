import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import merge as M

OLD = {"ezua": {"virtualService": {"endpoint": "app.${DOMAIN_NAME}"}},
       "image": {"repository": "r/app", "tag": "1.0.0"},
       "db": {"password": "default"}, "env": {"A": "1", "B": "2"},
       "volumes": [{"name": "ca"}], "old": {"key": True}}
NEW = {"ezua": {"virtualService": {"endpoint": "app.${DOMAIN_NAME}"}},
       "image": {"repository": "r/app", "tag": "2.0.0"},
       "db": {"password": "default"}, "env": {"A": "1", "B": "3", "C": "new"},
       "volumes": [{"name": "ca"}, {"name": "extra"}], "newkey": {"on": True}}
CUR = {"ezua": {"virtualService": {"endpoint": "app.${DOMAIN_NAME}"}},
       "image": {"repository": "r/app", "tag": "1.0.0"},          # copy of old default
       "db": {"password": "SiteSecret"},                           # site change
       "env": {"A": "1", "B": "2"},                                 # copy
       "volumes": [{"name": "ca"}], "old": {"key": False}}          # copy / site change on removed key

def test_full_mode():
    plan = M.build_plan(CUR, OLD, NEW)
    paths = {M.path_str(s["path"]) for s in plan["site"]}
    assert paths == {"db.password", "old.key"}
    r = M.apply_plan(plan, NEW, {s["path"] for s in plan["site"] if M.default_keep(s)}, "full")
    assert r["image"]["tag"] == "2.0.0"            # new image arrives
    assert r["db"]["password"] == "SiteSecret"     # secret kept
    assert r["env"] == {"A": "1", "B": "3", "C": "new"}  # new defaults arrive
    assert r["volumes"] == [{"name": "ca"}, {"name": "extra"}]
    assert r["old"]["key"] is False and r["newkey"]["on"] is True
    assert [s for s in plan["site"] if M.path_str(s["path"]) == "old.key"][0]["missing_in_new"]

def test_image_pin_dropped_by_default():
    cur = dict(CUR, image={"repository": "r/app", "tag": "0.9.0"})
    plan = M.build_plan(cur, OLD, NEW)
    pin = [s for s in plan["site"] if M.path_str(s["path"]) == "image.tag"][0]
    assert pin["is_image"] and not M.default_keep(pin)
    r = M.apply_plan(plan, NEW, {s["path"] for s in plan["site"] if M.default_keep(s)})
    assert r["image"]["tag"] == "2.0.0"

def test_minimal_mode_keeps_placeholders_and_site():
    plan = M.build_plan(CUR, OLD, NEW)
    r = M.apply_plan(plan, NEW, {s["path"] for s in plan["site"]}, "minimal")
    assert r == {"ezua": {"virtualService": {"endpoint": "app.${DOMAIN_NAME}"}},
                 "db": {"password": "SiteSecret"}, "old": {"key": False}}

def test_no_old_chart_keeps_everything():
    plan = M.build_plan(CUR, {}, NEW)
    assert plan["no_old_chart"] and len(plan["site"]) == len(M.flatten(CUR))

def test_version_sort():
    assert sorted(["1.9.0", "1.10.0", "1.10.0-rc1", "0.4.11"], key=M.version_key) == ["0.4.11", "1.9.0", "1.10.0-rc1", "1.10.0"]

def test_dump_roundtrip_multiline_and_placeholder():
    d = {"cmd": "until nc -z ${RELEASE_NAME}-pg 5432; do\n  sleep 3\ndone\n", "x": "${DOMAIN_NAME}"}
    assert M.load(M.dump(d)) == d and "|" in M.dump(d)
