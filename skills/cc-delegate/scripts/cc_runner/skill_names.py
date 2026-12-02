"""Names of tools, skills and subagents: what the receipt may show, and what a caller may prescribe."""

import re

from .common import redact_secrets

# Names are reported as written by the native stream.
TOOL_NAME = re.compile(r"[A-Za-z0-9_:.-]{1,64}")
USAGE_LIMITS = {"tools": 12, "skills": 8, "subagents": 4, "prescribed": 8}


def reportable_name(name) -> bool:
    """A name the receipt may show as written: well-formed, and not something redaction would
    rewrite. A redacted name would read as a skill that never ran, so it is dropped instead."""
    return isinstance(name, str) and bool(TOOL_NAME.fullmatch(name)) and redact_secrets(name) == name


def leaf(name: str) -> str:
    """Namespace is lenient, the name is strict: a:b:tdd and tdd are the same skill."""
    return name.strip().strip("/").rsplit(":", 1)[-1]


def bare_skill(name):
    """The name without whitespace and a leading slash, or None. A leading dash is a mistyped
    option, never a skill: it would reach the executor's prompt."""
    if not isinstance(name, str):
        return None
    bare = name.strip().lstrip("/")
    return bare if reportable_name(bare) and not bare.startswith("-") else None


def unique_by_leaf(names):
    """Names in order, each last segment kept once: a:b:tdd and tdd are the same skill."""
    seen = set()
    # seen.add returns None, so the second clause is true exactly for a first occurrence.
    return [name for name in names if leaf(name) not in seen and not seen.add(leaf(name))]


def prescribed_skills(skills) -> list[str]:
    """Validate and normalise the skills the caller named. A malformed name is an error for the
    caller, never dropped: the field is explicit, so a typo should fail where it was written."""
    if skills is not None and not isinstance(skills, list):
        raise ValueError("invalid skills field: expected a list of names")
    for index, name in enumerate(skills or []):
        if bare_skill(name) is None:
            # The position, never the value: a name is often rejected because it looks like a secret.
            raise ValueError(f"invalid skill name at position {index + 1}")
    return unique_by_leaf(bare_skill(name) for name in skills or [])[:USAGE_LIMITS["prescribed"]]
