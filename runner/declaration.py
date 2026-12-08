# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Brafford Labs, LLC
"""Adapter self-declaration (CONF-CLAIM-001 inputs), read from the ``capabilities`` response.

Everything here is SELF-DECLARED by the adapter. The runner validates the shape only; it
never inspects the implementation, its source or how it was built."""

from __future__ import annotations

import re
from typing import Any

from runner.d22.referee import as_token, compile_grammar
from runner.privacy import ABS_PATH_LABEL, COMMIT_HASH_LABEL, LOCAL_LABEL

# A claim-supporting bundle needs a concrete implementation version. Third-party version
# formats vary, so semantic versioning is not required; only empty values and these
# placeholder prefixes (case-insensitive) are refused.
PLACEHOLDER_VERSION_PREFIXES = ("unversioned", "unknown", "dev")


# The name and version are the only adapter text a claim states outright. They are limited to
# one word of these characters, so that they cannot read as wording of the claim, and are
# quoted there. A label that default redaction writes is allowed among those characters. It
# counts in full towards the length, and labels alone are no name or version.
IDENTITY_MAX_LENGTH = {"name": 128, "version": 64}
_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/@:-]*")


def identity_problem(field: str, value: object) -> str | None:
    """Why ``value`` cannot be the implementation ``field`` (name or version) in a claim, or
    None. The message does not repeat an unfit value."""
    if not isinstance(value, str) or not value.strip():
        return f"implementation {field} is empty"
    text, rest = value, value
    for label in (ABS_PATH_LABEL, LOCAL_LABEL, COMMIT_HASH_LABEL):
        text, rest = text.replace(label, "x"), rest.replace(label, "")
    if not rest.strip():
        return f"implementation {field} cannot appear in a claim: it holds nothing but redaction labels"
    limit = IDENTITY_MAX_LENGTH[field]
    if len(value) > limit or not _IDENTITY.fullmatch(text):
        return (f"implementation {field} cannot appear in a claim: it must be at most {limit} characters, "
                "begin with an ASCII letter or digit and hold only ASCII letters, digits and . _ + - / @ :")
    return None


def version_problem(version: object) -> str | None:
    """Why ``version`` cannot appear in a claim, or None if it is a concrete version."""
    problem = identity_problem("version", version)
    if problem:
        return problem
    lowered = version.strip().lower()
    for prefix in PLACEHOLDER_VERSION_PREFIXES:
        if lowered.startswith(prefix):
            return f"implementation version {version!r} is a placeholder (starts with {prefix!r})"
    return None


# Optional adapter-supplied metadata about how the adapter or implementation was built.
# The runner records it verbatim and never uses it to judge validity.
OPTIONAL_BUILD_KEY = "build"


def extract_declaration(caps: dict[str, Any], manifest: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return (declaration, problems). ``problems`` empty means the declaration is complete
    and names the revision this suite targets."""
    problems: list[str] = []
    impl = caps.get("implementation")
    name = version = None
    if not isinstance(impl, dict):
        problems.append("capabilities.implementation is missing (object with name and version expected)")
    else:
        name, version = impl.get("name"), impl.get("version")
        for key, val in (("name", name), ("version", version)):
            if not isinstance(val, str) or not val.strip():
                problems.append(f"capabilities.implementation.{key} must be a non-empty string")
    revision = caps.get("spec_revision")
    expected = manifest["spec_revision_label"]
    if revision != expected:
        problems.append(f"capabilities.spec_revision is {revision!r}, this suite targets {expected!r}")
    spec_version = caps.get("spec_version")
    if spec_version != manifest["spec_version"]:
        problems.append(f"capabilities.spec_version is {spec_version!r}, this suite targets {manifest['spec_version']!r}")
    if caps.get("core_claimed") is not True:
        problems.append("capabilities.core_claimed must be true to run the Core target")
    profiles = caps.get("profiles_claimed")
    if not isinstance(profiles, list) or not all(isinstance(p, str) for p in profiles):
        problems.append("capabilities.profiles_claimed must be a list of profile names (possibly empty)")
        profiles = []
    # Both values change how evidence is read, so their shape is checked.
    if "never_issued_version_token" in caps and as_token(caps["never_issued_version_token"]) is None:
        problems.append("capabilities.never_issued_version_token must be an integer or a non-empty string")
    grammar_problem = compile_grammar(caps.get("version_token_grammar"))[1]
    if grammar_problem:
        problems.append(f"capabilities.{grammar_problem}")
    declaration = {
        "self_declared": True,
        "implementation": {"name": name, "version": version},
        "spec_version": spec_version,
        "spec_revision": revision,
        "core_claimed": caps.get("core_claimed"),
        "profiles_claimed": profiles,
        # Conditional-capability claims are the remaining capability fields (replay_types,
        # restoration, create_with_relationships, ...), which the scenarios' applicability
        # triggers read. They are kept in the verbatim capabilities record.
        "optional_build_metadata": caps.get(OPTIONAL_BUILD_KEY),
    }
    return declaration, problems


# The boolean conditional-capability fields scenarios trigger on (docs/adapter-guide.md).
# Non-boolean fields (version_token_grammar, declared_refusals, actors, ...) are parameters
# of a claimed capability, not claims of their own, and are not named here.
CONDITIONAL_CAPABILITY_FIELDS = (
    "replay",
    "mutable_objects",
    "unconditional_mutation",
    "relationship_add",
    "relationship_remove",
    "restart",
    "governance_reconfiguration",
    "harness_clock",
    "restoration",
    "create_with_relationships",
    "expected_version_required",
    "type_version_exposed",
    "semantic_portability_view",
    "concurrent_invocation",
)


def claimed_capabilities(caps: dict[str, Any]) -> list[str]:
    """Conditional capabilities the adapter claimed (CONF-CLAIM-001 item 3: the claim text
    must name each conditional capability claimed)."""
    return sorted(name for name in CONDITIONAL_CAPABILITY_FIELDS if caps.get(name) is True)
