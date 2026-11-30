"""Engine step 3 tests: build_context() hook (server-side, additive).

Covers the session-stable basics under their frozen ecosystem
standards (sources: docs/CUSTOM_ENGINE_PLAN.md "basics standards"
appendix — AGENTS.md LF standard, SKILL.md agentskills.io spec,
opencode compaction mechanics, opencode todowrite shape):

* Instruction discovery: global -> project -> worktree walk,
  root-down, one file per dir (AGENTS.md wins, CLAUDE.md fallback),
  project==worktree deduped.
* Chain load: blank-joined, empty skipped with reason, 32 KiB cap
  with truncation recorded, unreadable never raises.
* CLAUDE.md @-import resolution (one level, .md only).
* Session cache: injected -> cached -> injected-on-change ->
  injected-after-invalidate; hashes recorded.
* Skills: valid discovered (project shadows global), invalid ->
  skipped rows; L1 index capped; L2 body fetch.
* ContextBuilder: no-budget keeps all + audit shape; over-budget
  drops lowest priority first with a recorded reason.
* Composer integration: new sections ride the body in canonical
  order; default (no files) leaves the body byte-identical to the
  pre-step-3 composition; an explicit total budget drops whole
  sections lowest-priority-first with dropped_* + context_audit.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from sweave.chat import context as ctx
from sweave.chat.context import (
    PACKAGE_SKILLS_DIR,
    PRIORITY_MEMORY,
    PRIORITY_SKILLS,
    ContextBuilder,
    InstructionCache,
    build_context,
    discover_instruction_files,
    discover_skills,
    load_instruction_chain,
    read_skill_body,
    render_skill_index,
)
from sweave.chat.transcript import compose_turn_prompt
from sweave.projects import Session


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _session(sid: str = "s1") -> Session:
    return Session(id=sid, project_name="p", name="n")


# ---------------------------------------------------------------------------
# Instruction discovery + chain
# ---------------------------------------------------------------------------


def test_discovery_order_is_global_project_worktree(tmp_path):
    proj = tmp_path / "proj"
    work = proj / "pkg" / "sub"
    _write(work / "AGENTS.md", "worktree rules")
    _write(proj / "AGENTS.md", "project rules")
    glob = tmp_path / "home"
    _write(glob / "AGENTS.md", "global rules")
    chain = discover_instruction_files(proj, work, global_dir=glob)
    assert chain == [
        glob / "AGENTS.md",
        proj / "AGENTS.md",
        work / "AGENTS.md",
    ]


def test_claude_md_is_fallback_not_peer(tmp_path):
    proj = tmp_path / "proj"
    _write(proj / "AGENTS.md", "agents")
    _write(proj / "CLAUDE.md", "claude")
    ghost = tmp_path / "noghome" / "AGENTS.md"
    chain = discover_instruction_files(
        proj, proj, global_dir=tmp_path / "noghome"
    )
    assert chain == [ghost, proj / "AGENTS.md"]
    (proj / "AGENTS.md").unlink()
    chain = discover_instruction_files(
        proj, proj, global_dir=tmp_path / "noghome"
    )
    assert chain == [ghost, proj / "CLAUDE.md"]


def test_project_equals_worktree_dedupes(tmp_path):
    proj = tmp_path / "proj"
    _write(proj / "AGENTS.md", "rules")
    chain = discover_instruction_files(
        proj, proj, global_dir=tmp_path / "noghome"
    )
    assert chain == [tmp_path / "noghome" / "AGENTS.md", proj / "AGENTS.md"]


def test_chain_concatenates_root_down_blank_joined(tmp_path):
    a = _write(tmp_path / "a.md", "AAA")
    b = _write(tmp_path / "b.md", "BBB")
    chain = load_instruction_chain([a, b])
    assert chain.text == "AAA\n\nBBB"
    assert all(f["included"] for f in chain.files)
    assert chain.sha != ""


def test_empty_and_missing_files_skipped_with_reason(tmp_path):
    empty = _write(tmp_path / "empty.md", "   \n")
    missing = tmp_path / "gone.md"
    chain = load_instruction_chain([empty, missing])
    assert chain.text == ""
    reasons = {f["path"]: f["reason"] for f in chain.files}
    assert reasons[str(empty)] == "empty"
    assert reasons[str(missing)] == "unreadable"


def test_chain_cap_truncates_and_records(tmp_path, monkeypatch):
    monkeypatch.setattr(ctx, "INSTRUCTION_MAX_BYTES", 10)
    big = _write(tmp_path / "big.md", "0123456789ABCDEF")
    chain = load_instruction_chain([big])
    assert chain.truncated is True
    assert len(chain.text.encode("utf-8")) <= 10
    assert chain.files[0]["included"] is True
    assert chain.files[0]["truncated"] is True


def test_claude_import_inlines_agents_md(tmp_path):
    _write(tmp_path / "AGENTS.md", "shared rules")
    _write(tmp_path / "CLAUDE.md", "@AGENTS.md\n\nExtra.")
    chain = load_instruction_chain([tmp_path / "CLAUDE.md"])
    assert "shared rules" in chain.text
    assert "Extra." in chain.text


# ---------------------------------------------------------------------------
# Session cache
# ---------------------------------------------------------------------------


def test_cache_injected_then_cached_then_change_reinjects(tmp_path):
    proj = tmp_path / "proj"
    agents = _write(proj / "AGENTS.md", "v1")
    cache = InstructionCache()
    first = cache.get("s1", proj, proj, global_dir=tmp_path / "gh")
    assert first.status == "injected"
    assert "v1" in first.text
    second = cache.get("s1", proj, proj, global_dir=tmp_path / "gh")
    assert second.status == "cached"
    assert second.sha == first.sha
    agents.write_text("v2", encoding="utf-8")
    third = cache.get("s1", proj, proj, global_dir=tmp_path / "gh")
    assert third.status == "injected"
    assert "v2" in third.text


def test_cache_invalidate_and_session_isolation(tmp_path):
    proj = tmp_path / "proj"
    _write(proj / "AGENTS.md", "rules")
    cache = InstructionCache()
    assert cache.get("s1", proj, proj).status == "injected"
    assert cache.get("s1", proj, proj).status == "cached"
    assert cache.get("s2", proj, proj).status == "injected"
    cache.invalidate("s1")
    assert cache.get("s1", proj, proj).status == "injected"


# ---------------------------------------------------------------------------
# Skills (SKILL.md spec)
# ---------------------------------------------------------------------------

_VALID_SKILL = """---
name: plan
description: Persist plans across sessions. Use when planning work.
---

# Plan skill
"""


def _skill_body(name: str, description: str) -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n# {name} skill\n"


def _skill(root: Path, name: str, body: str | None = None) -> Path:
    if body is None:
        body = _skill_body(name, f"Skill {name} does things. Use when testing.")
    return _write(root / "skills" / name / "SKILL.md", body)


def test_valid_skill_discovered_project_shadows_global(tmp_path):
    proj = tmp_path / "proj"
    glob = tmp_path / "gh"
    _skill(proj, "plan")
    _skill(glob, "plan", _VALID_SKILL.replace("Persist plans", "Global plans"))
    _skill(glob, "tickets", _skill_body("tickets", "Track tickets. Use when triaging."))
    skills, skipped = discover_skills(proj, global_dir=glob)
    by_name = {s.name: s for s in skills}
    # Step 6: skills that ship with Sweave are discovered for
    # every project, so the package's own sweave-harness rides
    # along with the tmp fixtures.
    assert {"plan", "tickets", "sweave-harness"} <= set(by_name)
    assert by_name["plan"].source == "project"
    assert by_name["tickets"].source == "global"
    assert by_name["sweave-harness"].source == "builtin"
    assert any(s["reason"].startswith("shadowed") for s in skipped)


@pytest.mark.parametrize(
    "name,body_reason",
    [
        ("BadName", "invalid name"),
        ("-lead", "invalid name"),
        ("a" * 65, "invalid name"),
        ("ok", "missing required frontmatter: description"),
    ],
)
def test_invalid_skills_skipped_with_reason(tmp_path, name, body_reason):
    proj = tmp_path / "proj"
    if "description" in body_reason:
        body = "---\nname: ok\n---\n\nBody.\n"
    else:
        body = f"---\nname: {name}\ndescription: D.\n---\n\nBody.\n"
    _write(proj / "skills" / "whatever" / "SKILL.md", body)
    skills, skipped = discover_skills(proj, global_dir=tmp_path / "gh")
    # Step 6: the builtin root is always present, so the invalid
    # project skill is a skip row while the built-in record rides
    # along; the invalid one is the only PROJECT row.
    assert all(s.source == "builtin" for s in skills)
    project_rows = [s for s in skipped if s["path"].startswith(str(proj))]
    assert len(project_rows) == 1
    assert body_reason in project_rows[0]["reason"]


def test_skill_name_must_match_directory(tmp_path):
    proj = tmp_path / "proj"
    _write(
        proj / "skills" / "other" / "SKILL.md",
        "---\nname: plan\ndescription: D.\n---\n",
    )
    skills, skipped = discover_skills(proj, global_dir=tmp_path / "gh")
    # Step 6: builtin root rides along; the bad project row is the
    # only project entry.
    assert all(s.source == "builtin" for s in skills)
    project_rows = [s for s in skipped if s["path"].startswith(str(proj))]
    assert len(project_rows) == 1
    assert "!= directory" in project_rows[0]["reason"]


def test_skill_index_capped_with_drops(tmp_path):
    proj = tmp_path / "proj"
    for i in range(5):
        _skill(proj, f"skill-{i}")
    skills, _ = discover_skills(proj, global_dir=tmp_path / "gh")
    text, dropped = render_skill_index(skills, budget=40)
    assert text.startswith("## Skills")
    assert dropped  # over the tiny budget, some skills drop by name
    assert all(isinstance(name, str) for name in dropped)


def test_read_skill_body_l2(tmp_path):
    proj = tmp_path / "proj"
    _skill(proj, "plan")
    body = read_skill_body("plan", proj, global_dir=tmp_path / "gh")
    assert body is not None and "# plan skill" in body
    assert "---" not in body.splitlines()[0]
    assert read_skill_body("nope", proj, global_dir=tmp_path / "gh") is None


# ---------------------------------------------------------------------------
# Step 6: the built-in skill root (`sweave/skills/`, ships with Sweave
# itself) + the shipped `sweave-harness` skill
# ---------------------------------------------------------------------------


def test_builtin_root_is_the_repo_package_sweave_skills(tmp_path, monkeypatch):
    """The builtin root resolves from the sweave package itself.

    No mocking of the root: point project + global at empty tmp dirs
    and run in the real repo so only the package's own ``skills/`` is
    discovered (the path follows the package, never the cwd, so it
    works in worktrees and installed checkouts too).
    """
    skills, skipped = discover_skills(tmp_path, global_dir=tmp_path / "gh")
    by_name = {s.name: s for s in skills}
    assert "sweave-harness" in by_name
    rec = by_name["sweave-harness"]
    assert rec.source == "builtin"
    assert Path(rec.path).is_absolute()
    assert Path(rec.path).parent.name == "sweave-harness"
    assert Path(rec.path).parent.parent.name == "skills"
    assert all("shadowed by builtin" not in s["reason"] for s in skipped)


def test_project_shadows_global_shadows_builtin(tmp_path):
    """A name present in all three roots keeps the project copy.

    The skip rows name which source shadowed each loser.
    """
    proj = tmp_path / "proj"
    glob = tmp_path / "gh"
    _skill(proj, "sweave-harness", _skill_body("sweave-harness", "Project copy."))
    _skill(glob, "sweave-harness", _skill_body("sweave-harness", "Global copy."))
    skills, skipped = discover_skills(proj, global_dir=glob)
    by_name = {s.name: s for s in skills}
    assert set(by_name) == {"sweave-harness"}
    assert by_name["sweave-harness"].source == "project"
    # The shadow rows name the record HOLDING the name (the
    # existing logic, which builtin follows): with a project copy
    # present, both lower roots report "shadowed by project".
    shadowed = {
        Path(s["path"]).parent.parent.parent.name: s["reason"]
        for s in skipped
        if "shadowed by" in s["reason"]
    }
    assert shadowed["gh"] == "shadowed by project"
    assert shadowed["sweave"] == "shadowed by project"
    # Global-only shadow: the builtin copy reports the global
    # record as its shadower.
    _skill(glob, "plan")
    _skills_g, _skip_g = discover_skills(tmp_path / "p2", global_dir=glob)
    assert any(
        "shadowed by global" in s["reason"]
        and s["path"].startswith(str(PACKAGE_SKILLS_DIR))
        for s in _skip_g
    )


# Result prefixes sweave-engine/src/sweave.js can return today (the
# source of truth; Steps 4/5 extend this list and the skill
# together — this guard fails until both move):
#   defer (joined)   -> done: | failed: | timeout: | rejected: | error:
#   defer (queued)   -> queued: | rejected: | error:
#   hand_off         -> queued: | escalated: | rejected: | error:
#   report_back      -> reported: | rejected: | error:
#   ask_human        -> Human answer: | Human answers: |
#                       Question <status> — proceed with best judgment. |
#                       rejected: | error:
#   escalate         -> escalated: | rejected: | error:
#   list_specialists -> plain text lines | (no specialists available)
#   unknown tool     -> rejected: unknown sweave tool: <name>
_EXPECTED_RESULT_PREFIXES = (
    "queued:",
    "done:",
    "failed:",
    "timeout:",
    "escalated:",
    "reported:",
    "verdict:",
    "rejected:",
    "error:",
    "Human answer:",
    "Human answers:",
    "Question ",
    "(no specialists available)",
)

# Stable marker phrases the skill's remedy table must carry (the test
# and the skill define them together; the wording is ours).
_REMEDY_MARKERS = (
    "fix the call and retry",
    "harness fault",
    "follow-up turn",
)

# Locked reject strings: the full verbatim line the skill's remedy row
# quotes AND both defer mirrors (MCP server + engine) return. A locked
# string may not drift apart independently — the skill body and the
# tools are pinned to the same bytes (N3, review-choice patch
# 2026-12-01; the same discipline the ask_human batch rejections
# follow).
_LOCKED_REJECT_STRINGS = (
    "rejected: 'review_reason' is required when review is false",
)


def _shipped_skill_record():
    """The sweave-harness record as bare discovery finds it."""
    with TemporaryDirectory() as td:
        tmp = Path(td)
        skills, _ = discover_skills(tmp, global_dir=tmp / "gh")
    by_name = {s.name: s for s in skills}
    return by_name["sweave-harness"]


def test_drift_guard_every_result_prefix_in_skill_body():
    """Every prefix sweave.js can return appears in the skill body.

    Drift guard (plan Step 6): if sweave.js later gains a result
    prefix, this fails until the skill is updated. Hardcoded list on
    purpose — see _EXPECTED_RESULT_PREFIXES above.
    """
    record = _shipped_skill_record()
    assert record.source == "builtin"  # frontmatter valid per _parse_skill
    body = read_skill_body("sweave-harness", Path(tempfile.gettempdir()))
    assert body is not None
    for prefix in _EXPECTED_RESULT_PREFIXES:
        assert prefix in body, f"missing result prefix {prefix!r}"


def test_drift_guard_remedy_classes_present():
    """The skill's remedy table names all three remedy classes."""
    record = _shipped_skill_record()
    body = Path(record.path).read_text(encoding="utf-8")
    for marker in _REMEDY_MARKERS:
        assert marker in body, f"missing remedy class {marker!r}"


def test_drift_guard_locked_reject_strings_in_skill_and_both_mirrors():
    """A locked reject string appears verbatim in the skill body AND in
    both defer mirrors' sources — none of the three can drift alone.

    The skill is what agents read; the MCP server and the engine are
    what they call. One accept/reject decision, spelled once: the
    string lives in both tool surfaces (hand-mirrored, the ask_human
    batch parity discipline) and is quoted by the remedy row the
    drift guards already pin.
    """
    record = _shipped_skill_record()
    skill_body = Path(record.path).read_text(encoding="utf-8")
    repo = Path(__file__).resolve().parents[1]
    mcp_source = (repo / "sweave" / "mcp" / "__init__.py").read_text(
        encoding="utf-8"
    )
    engine_source = (repo / "sweave-engine" / "src" / "sweave.js").read_text(
        encoding="utf-8"
    )
    for locked in _LOCKED_REJECT_STRINGS:
        assert locked in skill_body, f"skill body lost the locked string {locked!r}"
        assert locked in mcp_source, f"MCP mirror lost the locked string {locked!r}"
        assert locked in engine_source, f"engine mirror lost the locked string {locked!r}"


def test_skill_index_lists_builtin_for_bare_project(tmp_path):
    """A bare project still sees sweave-harness in the L1 index."""
    skills, _ = discover_skills(tmp_path, global_dir=tmp_path / "gh")
    text, dropped = render_skill_index(skills)
    assert any(
        line.startswith("- sweave-harness:") for line in text.splitlines()
    )
    assert "sweave-harness" not in dropped


def test_read_skill_body_returns_builtin_body(tmp_path):
    body = read_skill_body(
        "sweave-harness", tmp_path, global_dir=tmp_path / "gh"
    )
    assert body is not None
    assert "queued:" in body
    assert "---" not in body.splitlines()[0]


# ---------------------------------------------------------------------------
# Concurrent tools Step 3: keyed-on-result defer contract (wording parity)
# ---------------------------------------------------------------------------

# The contract is keyed on what the call RETURNS, never on a harness
# name or a blocking/waits absolute. These phrases must appear in every
# span that teaches the defer contract; the old absolutes ("never
# blocks", "returns immediately") must be gone from them.
_KEYED_ON_RESULT_PHRASES = (
    "returns `done:`",
    "returns `queued:`",
    "Never poll",
)
_OLD_ABSOLUTE_PHRASES = (
    "never blocks",
    "returns immediately",
    "the defer is async",
)


def _orchestrator_prompt() -> str:
    import yaml

    text = Path(
        "sweave/agents/orchestrator/config.yaml"
    ).read_text(encoding="utf-8")
    return yaml.safe_load(text)["prompt"]


def test_defer_contract_keyed_on_result_in_skill_and_prompt():
    """Wording parity (plan Step 3 done gate): the shipped skill and
    the orchestrator prompt teach the SAME keyed-on-result contract.

    One contract, three named projections (AGENTS.md A3): the server's
    response text is the owner; SKILL.md + config.yaml + sweave.js's
    tool descriptions are consumers. This test fails until BOTH move —
    the skill and the prompt in the same commit (AGENTS.md: delegation
    contract changes update the skill in the same commit). The
    old-absolute check is case-insensitive: the prompt used to shout
    "NEVER blocks inside your turn" (config.yaml), and the replaced
    absolute must be gone regardless of case.
    """
    record = _shipped_skill_record()
    skill = Path(record.path).read_text(encoding="utf-8")
    prompt = _orchestrator_prompt()
    for span_name, span in (("skill", skill), ("config.yaml prompt", prompt)):
        for phrase in _KEYED_ON_RESULT_PHRASES:
            assert phrase in span, (
                f"{span_name} is missing the keyed-on-result phrase "
                f"{phrase!r}"
            )
        lowered = span.lower()
        for old in _OLD_ABSOLUTE_PHRASES:
            assert old not in lowered, (
                f"{span_name} still teaches the replaced absolute "
                f"{old!r}"
            )


def test_defer_tool_descriptions_keyed_on_result():
    """sweave.js's defer/blocking descriptions are keyed on the result
    too (ONE description serving both harnesses — opencode/MCP keeps
    `queued:`, engine joins). Read the file as text: zero-dep Node
    cannot be imported from pytest, so the wording rides the source
    (the header-comment mirror precedent)."""
    src = Path("sweave-engine/src/sweave.js").read_text(encoding="utf-8")
    # The defer tool description + the blocking param description.
    defer_span = src[src.index("Hand implementation work"):src.index('"list_specialists"')]
    for phrase in _KEYED_ON_RESULT_PHRASES:
        assert phrase in defer_span, (
            f"sweave.js defer descriptions missing {phrase!r}"
        )
    for old in _OLD_ABSOLUTE_PHRASES:
        assert old not in defer_span, (
            f"sweave.js defer descriptions still carry {old!r}"
        )


# ---------------------------------------------------------------------------
# ContextBuilder budget + audit
# ---------------------------------------------------------------------------


def test_builder_no_budget_keeps_all_with_audit():
    builder = ContextBuilder()
    builder.add("memory", "m", PRIORITY_MEMORY)
    builder.add("skills", "s", PRIORITY_SKILLS)
    result = builder.finalize()
    assert result.kept == ["memory", "skills"]
    assert result.dropped == []
    assert result.audit["sections"] == {"memory": 1, "skills": 1}
    assert result.audit["tokens"] == 2
    assert result.text == "m\n\ns"


def test_builder_over_budget_drops_lowest_priority_first():
    builder = ContextBuilder()
    builder.add("memory", "memory text here", PRIORITY_MEMORY)
    builder.add("skills", "skills text here", PRIORITY_SKILLS)
    # Each line is 3 words -> 4 tokens; total 8. Budget 5 drops the
    # lower-priority skills section first and then fits.
    result = builder.finalize(total_budget=5)
    assert result.kept == ["memory"]
    assert result.dropped == [
        {"section": "skills", "reason": "over total budget"}
    ]
    assert "skills" not in result.audit["sections"]


def test_builder_skips_empty_sections_silently():
    builder = ContextBuilder()
    builder.add("memory", "", PRIORITY_MEMORY)
    result = builder.finalize()
    assert result.kept == []
    assert result.text == ""


def test_build_context_merges_stable_and_extra(tmp_path):
    proj = tmp_path / "proj"
    _write(proj / "AGENTS.md", "Be kind.")
    _skill(proj, "plan")
    text, audit, snapshot = build_context(
        session_key="s1",
        project_dir=proj,
        extra_sections=[("memory", "recall this", PRIORITY_MEMORY)],
        global_dir=tmp_path / "gh",
    )
    assert "Be kind." in text
    assert "plan" in text
    assert "recall this" in text
    assert audit["instructions_status"] == "injected"
    assert audit["instructions_sha"] == snapshot.sha
    assert set(audit["sections"]) == {"instructions", "skills", "memory"}


# ---------------------------------------------------------------------------
# Composer integration
# ---------------------------------------------------------------------------


async def _compose(tmp_path, **kwargs):
    return await compose_turn_prompt(
        session=_session(),
        user_message="do it",
        project_dir=tmp_path / "proj",
        memory_bank_id=None,
        memory_backend=None,
        git_snapshotter=None,
        children=None,
        transcript_messages=None,
        context_cache=InstructionCache(),
        **kwargs,
    )


def test_composer_default_body_unchanged_without_files(tmp_path):
    import asyncio

    (tmp_path / "proj").mkdir()
    composed = asyncio.run(_compose(tmp_path))
    # Step 6: skills that ship with Sweave are discovered for every
    # project, so even a bare project carries the built-in index
    # (the instructions section stays empty — nothing to read).
    assert composed.instructions_section == ""
    assert "- sweave-harness:" in composed.skills_section
    assert composed.to_body() == composed.skills_section + "\n\ndo it"
    assert composed.context_audit is not None
    assert composed.context_audit["dropped"] == []


def test_composer_sections_ride_body_in_canonical_order(tmp_path):
    import asyncio

    proj = tmp_path / "proj"
    _write(proj / "AGENTS.md", "INSTRUCTIONS")
    _skill(proj, "plan")
    composed = asyncio.run(_compose(tmp_path))
    body = composed.to_body()
    assert body.index("INSTRUCTIONS") < body.index("plan")
    assert body.index("plan") < body.index("do it")


def test_composer_total_budget_drops_whole_section(tmp_path):
    import asyncio

    proj = tmp_path / "proj"
    _write(proj / "AGENTS.md", "INSTRUCTIONS " * 50)
    composed = asyncio.run(_compose(tmp_path, context_budget=1))
    # Everything drops at budget 1 except nothing fits: user message
    # is not budgeted (unbounded by design — the request always rides).
    assert composed.to_body() == "do it"
    assert composed.dropped_instructions == ["over total budget"]
    assert composed.context_audit is not None
    sections = {d["section"] for d in composed.context_audit["dropped"]}
    assert "instructions" in sections


def test_composer_explicit_texts_skip_loading(tmp_path):
    import asyncio

    composed = asyncio.run(
        _compose(
            tmp_path,
            instructions_text="EXPLICIT",
            skills_text="",
            worktree_dir=None,
        )
    )
    assert composed.instructions_section == "EXPLICIT"
    assert composed.context_audit["instructions_status"] == "provided"
