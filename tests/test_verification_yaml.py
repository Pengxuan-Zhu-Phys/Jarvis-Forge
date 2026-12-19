"""Strict YAML and packaged schemas for the static compiler."""

from __future__ import annotations

import pytest

from jarvis_forge.verification import VerificationError, schema_texts
from jarvis_forge.verification.yamlutil import load_yaml_bytes


def _load(text: str):
    return load_yaml_bytes(text.encode(), "sample.yaml")


def _fail(text: str) -> list[str]:
    with pytest.raises(VerificationError) as caught:
        _load(text)
    return [item.code for item in caught.value.diagnostics]


def test_plain_scalars_match_the_json_model():
    document = _load(
        "revision: \"1\"\n"
        "flag: false\n"
        "zero: 0\n"
        "empty:\n"
        "text: \"\"\n"
        "yes: yes\n"
        "octal: 010\n"
        "whole: 1\n"
        "real: 1.0\n"
        "power: 1e2\n"
        "fraction: .5\n"
        "date: 2020-01-01\n"
    )
    assert document.data == {
        "revision": "1",
        "flag": False,
        "zero": 0,
        "empty": None,
        "text": "",
        "yes": "yes",
        "octal": "010",
        "whole": 1,
        "real": 1.0,
        "power": 100.0,
        "fraction": 0.5,
        "date": "2020-01-01",
    }
    assert document.locate("/flag").line == 2


def test_quoted_scalars_and_non_finite_numbers():
    document = _load("unit: \"1\"\ntext: \".inf\"\nflag: \"true\"\n")
    assert document.data == {"unit": "1", "text": ".inf", "flag": "true"}
    assert _fail("value: .nan\n") == ["yaml.non-finite"]
    assert _fail("value: .inf\n") == ["yaml.non-finite"]
    assert _fail("revision: 1\n") == ["yaml.unquoted-revision"]


def test_duplicate_merge_cycle_and_custom_tags():
    assert _fail("a: 1\na: 2\n") == ["yaml.duplicate-key"]
    assert _fail("a: {<<: {b: 1}}\n") == ["yaml.merge"]
    assert "yaml.cycle" in _fail("a: &id\n  b: *id\n")
    reused = _load("a: &id {b: 1}\nc: *id\n")
    assert reused.data == {"a": {"b": 1}, "c": {"b": 1}}
    assert _fail("a: !!python/object {}\n") == ["yaml.tag"]
    assert _fail("a: !!binary aGVsbG8=\n") == ["yaml.tag"]
    assert _fail("a: !custom 1\n") == ["yaml.tag"]
    assert _fail("") == ["yaml.empty"]
    assert _fail("a: 1\n---\nb: 2\n") == ["yaml.syntax"]


def test_packaged_schemas_cover_the_three_documents():
    texts = schema_texts()
    assert set(texts) == {
        "playlist",
        "record",
        "module",
        "descriptor",
        "plan-draft",
        "playlist-draft",
    }
    assert all(text.startswith("{") for text in texts.values())
