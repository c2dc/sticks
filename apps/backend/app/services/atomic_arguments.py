"""Pure substitution of Atomic Red Team ``#{name}`` placeholders (Req. 11, 12).

``resolve_command`` replaces every ``#{name}`` of a stored command with the
``default`` of the matching Atomic input argument, in a single regex pass: text
that was just substituted is never scanned again. A placeholder without a usable
default (unknown name, missing/null default) is kept intact and its name is
reported in ``unresolved_arguments``.

``PathToAtomicsFolder`` / ``$PathToAtomicsFolder`` is the synthetic Path_Argument:
it is never substituted, neither in the command nor inside substituted defaults.
When the token appears in the result, ``PathToAtomicsFolder`` is reported once in
``unresolved_arguments`` (the agent decides the folder). ``with_path_argument``
adds the synthetic argument metadata to a copy of the arguments map.

``build_command`` builds the final command from known argument values instead of
reading values back from LLM-written text (Req. 10.1-10.6). Task 1.1 found the
advisor's ``passw0rd`` defect in the read-back path: ``extract_argument_values``
matches the final command against the template with a lazy regex group
(``(.*?)``) per placeholder, and when two placeholders sit next to each other, or
a value happens to look like a prefix of another token, the lazy groups split the
text at the wrong boundary (for example ``#{domain}/#{username}:#{password}@#{remote_host}``
with ``password='P@ssw0rd1'`` reads back as ``password='P'`` and
``remote_host='ssw0rd1@...'``). ``build_command`` never re-parses the command it
just produced: it substitutes the known values directly, so the value inserted is
always the value reported.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

PATH_ARGUMENT_NAME = "PathToAtomicsFolder"
PATH_ARGUMENT_SPEC: dict[str, str | None] = {
    "default": None,
    "description": "Folder where the payload files live in the target container",
    "type": "path",
}

_PATH_RE = re.compile(r"\$?PathToAtomicsFolder")
# One alternation so placeholders and the path token keep their order of appearance.
_TOKEN_RE = re.compile(r"#\{([^{}]+)\}|(\$?PathToAtomicsFolder)")


@dataclass(frozen=True)
class ResolvedCommand:
    """Result of ``resolve_command``."""

    command: str
    arguments_used: dict[str, str] = field(default_factory=dict)
    unresolved_arguments: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BuiltParameter:
    """One argument of a command built by :func:`build_command`.

    ``origin`` is one of ``"placeholder_table"``, ``"atomic_default"``,
    ``"agent_inferred"`` or ``"unresolved"`` (Req. 10.6).
    """

    name: str
    value: str | None
    origin: str


@dataclass(frozen=True)
class BuiltCommand:
    """Result of :func:`build_command`."""

    command: str
    parameters: list[BuiltParameter] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)


def _default_of(spec: Any) -> str | None:
    """Return the argument default as text, or ``None`` when absent/null."""
    if not isinstance(spec, Mapping):
        return None
    value = spec.get("default")
    if value is None:
        return None
    return str(value)


def with_path_argument(command: str, input_arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a copy of the arguments plus the synthetic Path_Argument.

    The Path_Argument is added only when the command or any default contains the
    ``PathToAtomicsFolder`` token. The input mapping is never mutated.
    """
    arguments: dict[str, Any] = (
        dict(input_arguments) if isinstance(input_arguments, Mapping) else {}
    )
    present = bool(_PATH_RE.search(command or "")) or any(
        (default := _default_of(spec)) is not None and _PATH_RE.search(default)
        for spec in arguments.values()
    )
    if present and PATH_ARGUMENT_NAME not in arguments:
        arguments[PATH_ARGUMENT_NAME] = dict(PATH_ARGUMENT_SPEC)
    return arguments


def extract_argument_values(template: str, final: str) -> dict[str, str]:
    """Recover the value each argument took in ``final`` from its ``template``.

    Matches ``final`` against the template with every token turned into a lazy
    capture group. Returns the first captured value per argument name, or an empty
    dict when ``final`` does not follow the template shape (for example when the
    agent rewrote text around the placeholders).
    """
    pattern = ""
    names: list[str] = []
    position = 0
    for match in _TOKEN_RE.finditer(template or ""):
        pattern += re.escape(template[position : match.start()]) + "(.*?)"
        names.append(PATH_ARGUMENT_NAME if match.group(2) is not None else match.group(1))
        position = match.end()
    pattern += re.escape((template or "")[position:])
    found = re.fullmatch(pattern, final or "", flags=re.DOTALL)
    if found is None:
        return {}
    values: dict[str, str] = {}
    for name, value in zip(names, found.groups(), strict=True):
        values.setdefault(name, value)
    return values


def detect_argument_names(command: str) -> list[str]:
    """Return the distinct argument names found in ``command``, in order.

    Covers ``#{name}`` placeholders and the synthetic ``PathToAtomicsFolder``.
    """
    names: list[str] = []
    for match in _TOKEN_RE.finditer(command or ""):
        name = PATH_ARGUMENT_NAME if match.group(2) is not None else match.group(1)
        if name not in names:
            names.append(name)
    return names


def resolve_command(
    command: str,
    input_arguments: Mapping[str, Any] | None,
) -> ResolvedCommand:
    """Substitute ``#{name}`` placeholders of ``command`` in one pass."""
    arguments = input_arguments if isinstance(input_arguments, Mapping) else {}
    used: dict[str, str] = {}
    unresolved: list[str] = []

    def mark_unresolved(name: str) -> None:
        if name not in unresolved:
            unresolved.append(name)

    def replace(match: re.Match[str]) -> str:
        if match.group(2) is not None:
            mark_unresolved(PATH_ARGUMENT_NAME)
            return match.group(0)
        name = match.group(1)
        default = _default_of(arguments.get(name))
        if default is None:
            mark_unresolved(name)
            return match.group(0)
        if _PATH_RE.search(default):
            mark_unresolved(PATH_ARGUMENT_NAME)
        used[name] = default
        return default

    resolved = _TOKEN_RE.sub(replace, command or "")
    return ResolvedCommand(command=resolved, arguments_used=used, unresolved_arguments=unresolved)


def build_command(
    template: str,
    values: Mapping[str, str] | None,
    input_arguments: Mapping[str, Any] | None,
    table: Any | None = None,
) -> BuiltCommand:
    """Build the final command from known argument values, in a single pass.

    This is the fix for the read-back defect found in task 1.1: the command is
    never re-parsed to recover what was inserted. For each ``#{name}`` of
    ``template`` the value is chosen, in order, from ``values`` (the LLM's
    answer), then the Atomic default of ``input_arguments``, otherwise the
    placeholder is left in place and ``name`` is reported in ``unresolved``.

    When ``table`` (an ``address_placeholders.PlaceholderTable``, or any object
    exposing an ``entries: dict[str, str]`` attribute, or a plain ``dict``) is
    given, any ``{{...}}`` Address_Placeholder inside the chosen value is
    resolved against it before insertion; a value that resolves this way gets
    the origin ``"placeholder_table"`` regardless of where the value itself
    came from.

    Substitution is a single ``re.sub`` with a function replacer, so inserted
    text (backslashes, ``$``, ``&``, digit runs) is literal and is never
    rescanned for placeholders (Req. 10.1, 10.2, 10.3). The origin of every
    parameter is known by construction, not read back from the built command
    (Req. 10.4, 10.6).
    """
    provided = values if isinstance(values, Mapping) else {}
    specs = input_arguments if isinstance(input_arguments, Mapping) else {}

    entries: dict[str, str] = {}
    if isinstance(table, Mapping):
        entries = dict(table)
    elif table is not None:
        maybe_entries = getattr(table, "entries", None)
        if isinstance(maybe_entries, Mapping):
            entries = dict(maybe_entries)

    def _resolve_placeholders(value: str) -> tuple[str, bool]:
        if not entries or "{{" not in value:
            return value, False
        used_table = False

        def _sub(match: re.Match[str]) -> str:
            nonlocal used_table
            token = match.group(0)
            if token in entries:
                used_table = True
                return entries[token]
            return token

        resolved = re.sub(r"\{\{[^{}]+\}\}", _sub, value)
        return resolved, used_table

    built: dict[str, BuiltParameter] = {}
    unresolved: list[str] = []

    def mark_unresolved(name: str) -> None:
        if name not in unresolved:
            unresolved.append(name)
        built[name] = BuiltParameter(name=name, value=None, origin="unresolved")

    def replace(match: re.Match[str]) -> str:
        if match.group(2) is not None:
            mark_unresolved(PATH_ARGUMENT_NAME)
            return match.group(0)

        name = match.group(1)
        default = _default_of(specs.get(name))

        if name in provided and provided[name] is not None:
            raw_value = str(provided[name])
            resolved_value, used_table = _resolve_placeholders(raw_value)
            if used_table:
                origin = "placeholder_table"
            elif default is not None and resolved_value == default:
                origin = "atomic_default"
            else:
                origin = "agent_inferred"
        elif default is not None:
            resolved_value, used_table = _resolve_placeholders(default)
            origin = "placeholder_table" if used_table else "atomic_default"
        else:
            mark_unresolved(name)
            return match.group(0)

        if _PATH_RE.search(resolved_value):
            mark_unresolved(PATH_ARGUMENT_NAME)
        built[name] = BuiltParameter(name=name, value=resolved_value, origin=origin)
        return resolved_value

    command = _TOKEN_RE.sub(replace, template or "")
    parameters = [built[name] for name in built]
    return BuiltCommand(command=command, parameters=parameters, unresolved=unresolved)
