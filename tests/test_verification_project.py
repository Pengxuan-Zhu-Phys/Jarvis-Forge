"""Project location, playlists and the read-only boundary of static compilation."""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from jarvis_forge.verification import VerificationError, compile_target
from verification_examples import ARITHMETIC_RECORD, write_arithmetic, write_atlas, write_text


def _codes(target, **kwargs) -> list[str]:
    with pytest.raises(VerificationError) as caught:
        compile_target(target, **kwargs)
    return [item.code for item in caught.value.diagnostics]


def _snapshot(root: Path) -> dict[str, str]:
    found = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            found[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def test_short_name_resolves_under_bin(tmp_path):
    root = write_arithmetic(tmp_path, playlist=True)
    nested = root / "notes"
    nested.mkdir()
    plan = compile_target("arithmetic", cwd=nested, plan="check")
    assert plan["source"]["path"] == "bin/arithmetic.yaml"
    assert plan["selection"] == {"plan": "check", "cases": ["addition"]}
    assert _codes("arithmetic.yml", cwd=root) == ["project.short-name"]
    assert _codes("./arithmetic.yaml", cwd=root) == ["yaml.read"]


def test_upward_search_stops_at_a_hep_project(tmp_path):
    hep = tmp_path / "hep"
    child = hep / "work"
    child.mkdir(parents=True)
    (hep / "jarvis.project.yaml").write_text("name: hep\n")
    assert _codes("arithmetic", cwd=child) == ["project.hep"]
    assert _codes(hep) == ["project.hep"]
    explicit = hep / "bin"
    explicit.mkdir()
    (explicit / "arithmetic.yaml").write_text(ARITHMETIC_RECORD)
    plan = compile_target(explicit / "arithmetic.yaml", plan="check")
    assert plan["source"]["name"] == "arithmetic"


def test_explicit_record_ignores_a_broken_sibling(tmp_path):
    root = write_arithmetic(tmp_path)
    write_text(root, "bin/broken.yaml", "a: 1\na: 2\n")
    plan = compile_target(root / "bin" / "arithmetic.yaml", plan="daily")
    assert plan["selection"]["cases"] == ["addition"]
    assert _codes(root / "bin" / "broken.yaml") == ["yaml.duplicate-key"]


def test_playlist_plans_good_members_and_reports_bad_ones(tmp_path):
    root = write_arithmetic(tmp_path)
    write_text(root, "bin/broken.yaml", "schema_version: 1\nkind: record\n")
    write_text(
        root,
        "jarvis.forge.yaml",
        "schema_version: 1\n"
        "kind: playlist\n"
        "name: workshop\n"
        "revision: \"1\"\n"
        "title: Workshop playlist\n"
        "records:\n"
        "  - {card: bin/arithmetic.yaml, plan: daily}\n"
        "  - {card: bin/broken.yaml, plan: check}\n",
    )
    draft = compile_target(root / "jarvis.forge.yaml")
    assert draft["schema"] == "jforge.verification.playlist-draft/1"
    assert draft["ok"] is False
    assert [item["status"] for item in draft["members"]] == ["planned", "invalid"]
    assert draft["members"][0]["plan"]["source"]["name"] == "arithmetic"
    assert draft["members"][1]["diagnostics"]


def test_check_is_not_silently_replaced(tmp_path):
    root = write_arithmetic(tmp_path)
    text = ARITHMETIC_RECORD.replace("check: [addition]\n", "")
    write_text(root, "bin/arithmetic.yaml", text)
    assert _codes(root / "bin" / "arithmetic.yaml", plan="check") == ["select.no-check"]
    daily = compile_target(root / "bin" / "arithmetic.yaml")
    assert daily["selection"]["plan"] == "daily"
    write_text(root, "bin/arithmetic.yaml", ARITHMETIC_RECORD)
    assert _codes(root / "bin" / "arithmetic.yaml", plan="check", cases=[]) == ["select.empty"]
    assert _codes(root / "bin" / "arithmetic.yaml", plan="check", cases=["missing"]) == ["select.unknown-plan"]


def test_empty_playlist_carries_a_notice(tmp_path):
    write_text(
        tmp_path,
        "jarvis.forge.yaml",
        "schema_version: 1\nkind: playlist\nname: workshop\nrevision: \"1\"\n"
        "title: Empty\nrecords: []\n",
    )
    draft = compile_target(tmp_path)
    assert draft["ok"] is True
    assert draft["members"] == []
    assert draft["notices"][0]["code"] == "project.empty-playlist"


def test_compilation_does_not_execute_or_write(tmp_path, monkeypatch):
    root = write_atlas(tmp_path)
    before = _snapshot(root)
    before_modules = set(sys.modules)
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: calls.append("popen"))
    monkeypatch.setattr(socket, "socket", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("socket")))
    monkeypatch.setattr(
        socket, "create_connection", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("connect"))
    )
    plan = compile_target(root / "bin" / "atlas.yaml", plan="physics")
    assert calls == []
    assert _snapshot(root) == before
    added = set(sys.modules) - before_modules
    assert not any(name == "jarvishep" or name.startswith("jarvishep.") or name.startswith("jarvis_hep") for name in added)
    assert "operator" not in added
    assert plan["environment"]["status"] == "pending"
    assert all(item["content"] == "pending" for item in plan["resources"])
    assert all(node["implementation"] == "pending" for node in plan["nodes"])


def test_digests_are_stable_across_copies(tmp_path):
    first = write_arithmetic(tmp_path / "one")
    second = write_arithmetic(tmp_path / "two")
    left = compile_target(first / "bin" / "arithmetic.yaml", plan="check")
    again = compile_target(first / "bin" / "arithmetic.yaml", plan="check")
    right = compile_target(second / "bin" / "arithmetic.yaml", plan="check")
    assert json.dumps(left) == json.dumps(again)
    assert left["digest"] == right["digest"]
    assert str(tmp_path) not in json.dumps(left)
    payload = {key: value for key, value in left.items() if key != "digest"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    assert hashlib.sha256(canonical.encode()).hexdigest() == left["digest"]


def test_symlink_escape_fails_before_selection(tmp_path):
    root = write_atlas(tmp_path / "project")
    outside = tmp_path / "outside.hepmc.gz"
    outside.write_bytes(b"")
    smoke = root / "data/smoke-cases/atlas-bh/smoke.hepmc.gz"
    smoke.unlink()
    smoke.symlink_to(outside)
    assert "path.symlink" in _codes(root / "bin" / "atlas.yaml", plan="physics")
    (tmp_path / "outside.yaml").write_text(ARITHMETIC_RECORD)
    escaped = root / "bin" / "escape.yaml"
    escaped.symlink_to(tmp_path / "outside.yaml")
    assert _codes(escaped) == ["path.symlink"]
