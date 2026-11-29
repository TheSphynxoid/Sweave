"""Security primitives shared across the sweave runtime and web surface.

2026-10-02 security pass. One owner for the invariant that a
caller-supplied identifier is path-safe **before** it is ever
interpolated into a filesystem path or a subprocess argv (see
``docs/GOTCHAS.md`` — security group).

Two validators, deliberately distinct:

* :func:`require_safe_identifier` — the lenient rule. Rejects the
  *dangerous* forms (traversal, separators, drive letters, NTFS
  alternate streams, ``..``, leading flag-dashes, Windows reserved
  names) while still accepting everything a human may have legitimately
  named a project (spaces, ``+``, parentheses, non-ASCII). Use it for
  identifiers that derive from **project names** — session ids embed
  them (``{project}-{ts}-{hex}``), so undo traces and session files
  ride the same rule.
* :func:`require_strict_identifier` — the slug rule for
  machine-generated or machine-consumed identifiers (delegation ids,
  task ids, agent names): ``[A-Za-z0-9._-]`` only.

The attack these close (live-confirmed 2026-10-02 against a running
server): ``GET /api/delegations/..%5C..%5Csecret/detail`` — Starlette
path params pass backslashes and absolute paths through untouched, so
an unvalidated id reached ``trace_dir / f"{id}.jsonl"`` and read
arbitrary ``*.jsonl`` files on disk. Every identifier→path site now
routes through a validator, and the trace path shape itself has one
writer (:meth:`sweave.runtime.trace_log.TraceLog.path_for`) with named
projections consuming it.

Both validators raise :class:`UnsafeIdentifier` (a ``ValueError``):
routers map it to a 400 with a clean message, internal choke points let
it propagate (an unsafe id there is corruption, not user input).
"""

from __future__ import annotations

import re

__all__ = [
    "UnsafeIdentifier",
    "require_safe_identifier",
    "require_strict_identifier",
    "slugify",
    "redact_secrets",
]


class UnsafeIdentifier(ValueError):
    """A caller-supplied identifier failed the path-safety check.

    Carries ``field`` so route-level handlers can name the offending
    parameter without echoing the raw value back into an error page.
    """

    def __init__(self, field: str, reason: str) -> None:
        self.field = field
        self.reason = reason
        super().__init__(f"unsafe identifier for '{field}': {reason}")


#: Windows reserved device names — ``CON``, ``NUL``, ``COM1`` … A path
#: like ``projects/CON`` is a device on Windows even with an extension.
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

#: Characters Windows forbids in filenames. Rejected in both modes —
#: an id carrying one of these could not have produced a working
#: on-disk project anyway, so no legacy name is orphaned by the check.
_WINDOWS_ILLEGAL = set('<>:"|?*')

#: Strict charset: slug-shaped machine identifiers only.
_STRICT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_DEFAULT_MAX_LEN = 255


def _check_common(value: object, *, field: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise UnsafeIdentifier(field, "must be a string")
    v = value
    if not v.strip():
        raise UnsafeIdentifier(field, "empty or whitespace-only")
    if len(v) > max_len:
        raise UnsafeIdentifier(field, f"longer than {max_len} chars")
    for ch in v:
        if ord(ch) < 32 or ord(ch) == 127:
            raise UnsafeIdentifier(field, "contains a control character")
    for bad in _WINDOWS_ILLEGAL:
        if bad in v:
            raise UnsafeIdentifier(field, f"contains '{bad}'")
    for sep in ("/", "\\"):
        if sep in v:
            raise UnsafeIdentifier(field, f"contains path separator '{sep}'")
    if ":" in v:
        # Drive letters (C:\...) and NTFS alternate data streams
        # (file.txt:ads) — both escape the intended directory.
        raise UnsafeIdentifier(field, "contains ':'")
    if ".." in v:
        raise UnsafeIdentifier(field, "contains '..'")
    if v.startswith("-"):
        raise UnsafeIdentifier(field, "starts with '-' (argv flag injection)")
    if v.startswith("."):
        raise UnsafeIdentifier(field, "starts with '.'")
    if v.endswith(".") or v.endswith(" "):
        raise UnsafeIdentifier(field, "ends with '.' or a space")
    stem = v.split(".")[0]
    if stem.upper() in _RESERVED_NAMES:
        raise UnsafeIdentifier(field, "is a reserved device name")
    return v


def require_safe_identifier(
    value: object,
    *,
    field: str,
    max_len: int = _DEFAULT_MAX_LEN,
) -> str:
    """Validate a human-named identifier before it becomes a path.

    Lenient by design: spaces, ``+``, ``()``, and non-ASCII pass
    (legitimate legacy project names can carry them); every form that
    can *escape a directory or inject an argument* fails. Returns the
    value on success; raises :class:`UnsafeIdentifier` otherwise.
    """
    return _check_common(value, field=field, max_len=max_len)


def require_strict_identifier(
    value: object,
    *,
    field: str,
    max_len: int = 128,
) -> str:
    """Validate a machine/slug identifier (delegation/task/agent ids).

    ``[A-Za-z0-9._-]`` only, no leading digit-rule violations, capped
    at 128 chars, plus every common danger rule above.
    """
    v = _check_common(value, field=field, max_len=max_len)
    if not _STRICT_RE.fullmatch(v):
        raise UnsafeIdentifier(
            field, "may only contain letters, digits, '.', '_' and '-'"
        )
    return v


def slugify(value: object, *, field: str, max_len: int = 64) -> str:
    """Best-effort *transformation* (not rejection) into a safe slug.

    For names that already exist in stores and must keep working even
    if they contain exotic characters (e.g. the specialist name inside
    a temp log filename): collapse everything outside
    ``[A-Za-z0-9._-]`` to ``_`` and cap the length. Never raises for
    content reasons — only for non-strings/emptiness.
    """
    if not isinstance(value, str):
        raise UnsafeIdentifier(field, "must be a string")
    if not value.strip():
        raise UnsafeIdentifier(field, "empty or whitespace-only")
    out = re.sub(r"[^A-Za-z0-9._-]+", "_", value)[:max_len].strip("._")
    if not out:
        raise UnsafeIdentifier(field, "reduces to an empty slug")
    return out


# ---------------------------------------------------------------------------
# Secret-value redaction (moved from sweave.runtime.review_bundle
# 2026-10-02 so the trace writer can share the one primitive — A1:
# the copy already existed; this makes it the single owner).
# ---------------------------------------------------------------------------

#: (kind, compiled pattern) pairs. Order matters: specific shapes
#: first, the generic assignment catch-all last. Every pattern MUST
#: capture the secret value in group 1 (or be a full-value match for
#: the block kinds) — the replacer keeps the surrounding text.
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("aws_access", re.compile(r"\b(AKIA[0-9A-Z]{16})\b")),
    ("github_token",
     re.compile(r"\b((?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{10,})\b")),
    ("slack_token", re.compile(r"\b(xox[baprs]-[A-Za-z0-9-]{10,})\b")),
    # Anthropic console keys (sk-ant-api03-..., admin sk-ant-admin01-...):
    # the engine's `anthropic` provider reads one from ANTHROPIC_API_KEY.
    ("anthropic_key", re.compile(r"\b(sk-ant-[A-Za-z0-9_-]{20,})")),
    ("bearer", re.compile(
        r"(?i)\b(bearer\s+)([A-Za-z0-9\-._~+/=]{12,})")),
    # JSON-serialised key/value pairs: `"api_key": "ghp_…"`. The
    # review-diff assignment pattern below cannot see these (a quote
    # sits between name and colon), so trace/config JSONL needs this
    # shape. Group 1 = key text (incl. optional closing quote),
    # group 2 = the quoted value body.
    ("json_kv", re.compile(
        r"(?i)((?:password|passwd|secret|api[_-]?key|access[_-]?token|"
        r"auth[_-]?token|private[_-]?key|client[_-]?secret|token)"
        r"\"?)\s*:\s*\"([^\"]{4,})\"")),
    # Generic `name = value` / `name: value` assignments for
    # secret-ish names (quoted or bare values). Group 1 = the FULL
    # key, group 2 = value. Review diffs (`.env` shapes) and env
    # dumps (`export SWEAVE_MCP_TOKEN=…`). The key rule is a
    # *suffix* match — keys ENDING in the vocabulary, the prefix
    # optional so keyword-initial keys (`password = …`) still match —
    # so underscore-joined keys (`SWEAVE_MCP_TOKEN`) match where the
    # old `\b`-anchored keyword alternation could not (no word
    # boundary before `TOKEN` inside the key), while keys merely
    # CONTAINING it (`tokens_used`, `max_tokens`) still survive: the
    # keyword must end immediately before the separator.
    # 2026-10-06 audit.
    ("assignment", re.compile(
        r"(?i)([A-Za-z_]?[\w.-]*(?:password|passwd|secret|api[_-]?key|"
        r"access[_-]?token|auth[_-]?token|private[_-]?key|client[_-]?secret|"
        r"token))"
        r"\s*[:=]\s*"
        r"(?:\"([^\"]{4,})\"|'([^']{4,})'|([A-Za-z0-9\-._~+/=]{4,}))")),
    ("pem_block", re.compile(
        r"(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)"
        r".*?"
        r"(-----END [A-Z0-9 ]*PRIVATE KEY-----)", re.DOTALL)),
]


def redact_secrets(text: str) -> tuple[str, int]:
    """Redact known secret shapes in *text*.

    Returns ``(redacted_text, count)``. Values become
    ``[REDACTED:<kind>]``; surrounding text (names, structure) is
    kept so diffs and traces stay reviewable. Never raises on odd
    input — the callers (review bundles, trace writes) must not fail
    a transition because redaction hiccupped.
    """
    import logging

    count = 0

    def _one(kind: str, pattern: re.Pattern[str], body: str) -> str:
        nonlocal count

        def _repl(m: re.Match[str]) -> str:
            nonlocal count
            count += 1
            if kind == "json_kv":
                return f"{m.group(1)}: \"[REDACTED:{kind}]\""
            if kind == "assignment":
                name = m.group(1)
                return f"{name}=[REDACTED:{kind}]"
            if kind == "bearer":
                return f"{m.group(1)}[REDACTED:{kind}]"
            if kind == "pem_block":
                return f"{m.group(1)}\n[REDACTED:{kind}]\n{m.group(2)}"
            return f"[REDACTED:{kind}]"

        try:
            return pattern.sub(_repl, body)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).warning(
                "redact_secrets: pattern pass %s failed", kind
            )
            return body

    out = text
    for kind, pattern in _SECRET_PATTERNS:
        out = _one(kind, pattern, out)
    return out, count


#: Keys whose VALUES are secrets whenever they appear in a config
#: dump (``GET /api/config`` must never carry live values — the
#: credentials router established the pattern: fingerprints only).
_SECRET_KEY_EXACT = {
    "token", "password", "passwd", "secret", "client_secret",
    "private_key", "auth_token", "access_token",
}


def redact_secret_values(node: object) -> object:
    """Recursively replace secret-shaped values in a config-like tree.

    Exact secret keys (``token``, ``api_key``, …) and any ``env``
    mapping have their values replaced with ``"[REDACTED]"``; keys
    and structure survive so the response stays a valid config
    document. Pure function: returns a new tree, never mutates.
    """
    if isinstance(node, dict):
        out: dict = {}
        for k, v in node.items():
            key = str(k).lower()
            if (
                key in _SECRET_KEY_EXACT
                or "api_key" in key
                or (key == "env" and isinstance(v, dict))
            ):
                out[k] = (
                    {ek: "[REDACTED]" for ek in v}
                    if isinstance(v, dict)
                    else "[REDACTED]"
                )
            else:
                out[k] = redact_secret_values(v)
        return out
    if isinstance(node, list):
        return [redact_secret_values(item) for item in node]
    return node
