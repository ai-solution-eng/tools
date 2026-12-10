"""Hardlinker base-ignore resolution tests.

The shared base ignore list used to load only from a hardcoded path in the
original operator's home directory, so another machine silently ran without
the fleet's credential-protection rules. These tests pin the resolution order:
$PCAI_UTILS_DIR, then a sibling ``pcai_utils`` checkout, then the canonical
default, then a copy next to the script.

Run: python3 -m pytest tests/test_hardlinker.py -q
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_hardlinker():
    spec = importlib.util.spec_from_file_location("hardlinker_under_test", ROOT / "hardlinker.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def hardlinker():
    return _load_hardlinker()


def test_base_ignores_candidates_env_wins(hardlinker, monkeypatch, tmp_path):
    monkeypatch.setenv("PCAI_UTILS_DIR", str(tmp_path))
    candidates = hardlinker._base_ignores_candidates()
    assert candidates[0] == tmp_path / hardlinker.BASE_IGNORES_FILENAME
    # the canonical default and the script-adjacent copy stay as fallbacks
    assert hardlinker._BASE_IGNORES_DEFAULT in candidates
    assert candidates[-1] == ROOT / hardlinker.BASE_IGNORES_FILENAME


def test_base_ignores_candidates_without_env(hardlinker, monkeypatch):
    monkeypatch.delenv("PCAI_UTILS_DIR", raising=False)
    candidates = hardlinker._base_ignores_candidates()
    assert candidates[0] == ROOT.parent / "pcai_utils" / hardlinker.BASE_IGNORES_FILENAME
    assert hardlinker._BASE_IGNORES_DEFAULT in candidates
    assert candidates[-1] == ROOT / hardlinker.BASE_IGNORES_FILENAME


def test_load_base_ignores_reads_env_override(hardlinker, monkeypatch, tmp_path):
    target = tmp_path / hardlinker.BASE_IGNORES_FILENAME
    target.write_text(json.dumps({"ignore": ["env-rule", "second-rule"]}), encoding="utf-8")
    monkeypatch.setenv("PCAI_UTILS_DIR", str(tmp_path))
    patterns, path = hardlinker.load_base_ignores()
    assert patterns == ["env-rule", "second-rule"]
    assert path == str(target)


def test_load_base_ignores_reports_missing(hardlinker, monkeypatch, tmp_path):
    monkeypatch.setattr(hardlinker, "_base_ignores_candidates", lambda: [tmp_path / "nope.json"])
    assert hardlinker.load_base_ignores() == ([], None)


def test_secret_scan_candidates_env_wins(hardlinker, monkeypatch, tmp_path):
    monkeypatch.setenv("PCAI_UTILS_DIR", str(tmp_path))
    candidates = hardlinker._secret_scan_candidates()
    assert candidates[0] == tmp_path / hardlinker.SECRET_SCAN_NAME
    # the canonical default and the script-adjacent copy stay as fallbacks
    assert hardlinker._SECRET_SCAN_DEFAULT in candidates
    assert candidates[-1] == ROOT / hardlinker.SECRET_SCAN_NAME


def test_secret_scan_candidates_without_env(hardlinker, monkeypatch):
    monkeypatch.delenv("PCAI_UTILS_DIR", raising=False)
    candidates = hardlinker._secret_scan_candidates()
    assert candidates[0] == ROOT.parent / "pcai_utils" / hardlinker.SECRET_SCAN_NAME
    assert hardlinker._SECRET_SCAN_DEFAULT in candidates
    assert candidates[-1] == ROOT / hardlinker.SECRET_SCAN_NAME


def test_find_secret_scan_prefers_env_override(hardlinker, monkeypatch, tmp_path):
    scanner = tmp_path / "my-scan.sh"
    scanner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setenv("SECRET_SCAN", str(scanner))
    assert hardlinker.find_secret_scan() == str(scanner)


def test_find_secret_scan_uses_pci_utils_dir(hardlinker, monkeypatch, tmp_path):
    scanner = tmp_path / hardlinker.SECRET_SCAN_NAME
    scanner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setenv("PCAI_UTILS_DIR", str(tmp_path))
    monkeypatch.delenv("SECRET_SCAN", raising=False)
    assert hardlinker.find_secret_scan() == str(scanner)


def test_find_secret_scan_ignores_missing_env_path(hardlinker, monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_SCAN", str(tmp_path / "nope.sh"))
    monkeypatch.setattr(hardlinker, "_secret_scan_candidates", lambda: [tmp_path / "also-nope.sh"])
    assert hardlinker.find_secret_scan() is None
