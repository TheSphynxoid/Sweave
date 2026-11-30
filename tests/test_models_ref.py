"""One reader of legacy ``+variant`` strings (model variants plan, Task 4).

Question: what does a stored ``provider/model+variant`` string mean?
Owner: ``sweave/models_ref.py`` (``parse_model_string`` / ``split_variant``).
Seven parsers used to answer this and disagreed (the opencode harness cut at
the FIRST ``+``; the engine harness did not check for ``/`` in the tail). The
rule kept is the specialist store's, the strictest: split on the LAST ``+``,
and the tail is a variant only when non-empty and free of ``/``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from sweave.models_ref import parse_model_string, qualified, split_variant


@pytest.mark.parametrize(
    "raw,expected",
    [
        (
            "opencode-go/glm-5.3-flash+max",
            {"provider": "opencode-go", "model_id": "glm-5.3-flash", "variant": "max"},
        ),
        ("inkling:free+low", {"provider": None, "model_id": "inkling:free", "variant": "low"}),
        ("x/a+b/c", {"provider": "x", "model_id": "a+b/c"}),
        ("p/m+", {"provider": "p", "model_id": "m+"}),
        ("p/m", {"provider": "p", "model_id": "m"}),
        ("nvidia/z-ai/glm-5.3-flash+high", {"provider": "nvidia", "model_id": "z-ai/glm-5.3-flash", "variant": "high"}),
    ],
)
def test_parse_model_string(raw, expected):
    assert parse_model_string(raw) == expected


def test_empty_is_none():
    assert parse_model_string(None) is None
    assert parse_model_string("") is None


def test_split_variant_on_a_model_part():
    assert split_variant("z-ai/glm-5.3-flash+high") == ("z-ai/glm-5.3-flash", "high")
    assert split_variant("a+b/c") == ("a+b/c", None)


def test_qualified_never_writes_plus():
    assert qualified({"provider": "p", "model_id": "m", "variant": "high"}) == "p/m"
    assert qualified({"provider": None, "model_id": "m", "variant": "high"}) == "m"


def test_no_other_plus_parser_remains():
    root = Path(__file__).resolve().parents[1] / "sweave"
    pattern = re.compile(r"""(rpartition|rsplit|split|partition)\(\s*["']\+["']""")
    offenders = [
        f"{p.relative_to(root)}:{i}"
        for p in root.rglob("*.py")
        if p.name != "models_ref.py"
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert offenders == []
