"""Minimal recursive YAML 1.2 block emitter for Markdown front matter.

Emits a deterministic subset of YAML 1.2 block syntax whose valid Unicode
scalars and collections round-trip identically under both YAML 1.2 Core Schema
loaders and PyYAML (``yaml.safe_load``). Lone surrogates are ``\\uXXXX``-escaped
into valid UTF-8 (round-tripping in pure-Python ``yaml.SafeLoader``; strict
UTF-8 YAML 1.2 and LibYAML scanners reject lone surrogate code points by spec).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

# Characters outside YAML 1.2 printable single-line text: C0 controls (including
# tab and CR/LF/VT/FF/FS/GS/RS), DEL, C1 controls (including NEL U+0085),
# Unicode line/paragraph separators, lone surrogates, BOM, and BMP noncharacters.
# Non-BMP printable characters (e.g. emoji U+1F355) are intentionally excluded so
# they stay raw UTF-8 instead of being escaped.
_DOUBLE_QUOTE_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff\ufeff\ufffe\uffff]"
)
_DOUBLE_QUOTE_ESCAPE_RE = re.compile(
    r'[\\"\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff\ufeff\ufffe\uffff]'
)
_NAMED_ESCAPES: dict[str, str] = {
    "\\": r"\\",
    '"': r"\"",
    "\x00": r"\0",
    "\x07": r"\a",
    "\x08": r"\b",
    "\x09": r"\t",
    "\x0a": r"\n",
    "\x0b": r"\v",
    "\x0c": r"\f",
    "\x0d": r"\r",
    "\x1b": r"\e",
    "\x85": r"\N",
    "\u2028": r"\L",
    "\u2029": r"\P",
}

# Leading characters forbidden at the start of a YAML plain scalar.
_PLAIN_FORBIDDEN_FIRST = frozenset(",[]{}#&*!|>'\"%@`")
# Internal sequences that start a mapping value or comment in plain scalars.
_PLAIN_FORBIDDEN_SEQ_RE = re.compile(r":\s|\s#")

# Case-insensitive YAML 1.1 + 1.2 reserved non-string words, plus merge/value keys.
_AMBIGUOUS_WORDS = frozenset(
    {"~", "=", "<<", "null", "true", "false", "yes", "no", "on", "off", "y", "n"}
)
# Union of YAML 1.1 and YAML 1.2 integer, float, scientific (including 1e3 /
# 3900e128), radix (0b/0o/0x), sexagesimal, and inf/nan scalar forms.
_YAML_NUMBER_RE = re.compile(
    r"^[+-]?(?:"
    r"(?:\.[0-9][0-9_]*|[0-9][0-9_]*(?:\.[0-9_]*)?)(?:[eE][+-]?[0-9]+)?"
    r"|0(?:[bB][0-1_]+|[oO][0-7_]+|[xX][0-9a-fA-F_]+)"
    r"|[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?"
    r"|(?i:\.(?:inf|nan))"
    r")\Z"
)
# YAML 1.1 ISO-8601 date and timestamp forms.
_YAML_TIMESTAMP_RE = re.compile(
    r"^[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}"
    r"(?:(?:[Tt]|[ \t]+)[0-9]{1,2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]*)?"
    r"(?:[ \t]*(?:[Zz]|[+-][0-9]{1,2}(?::[0-9]{2})?))?)?\Z"
)

# YAML 1.2 / LibYAML limit implicit simple keys to 1024 bytes/characters.
_MAX_IMPLICIT_KEY_BYTES = 1000
_MAX_DEPTH = 128


def _replace_escape(match: re.Match[str]) -> str:
    ch = match.group(0)
    named = _NAMED_ESCAPES.get(ch)
    if named is not None:
        return named
    cp = ord(ch)
    if cp < 0x100:
        return f"\\x{cp:02X}"
    if cp < 0x10000:
        return f"\\u{cp:04X}"
    return f"\\U{cp:08X}"


def _is_plain_safe(value: str) -> bool:
    if not value:
        return False
    first = value[0]
    if first.isspace() or value[-1].isspace():
        return False
    if first in _PLAIN_FORBIDDEN_FIRST:
        return False
    if first in "-?:" and (len(value) == 1 or value[1].isspace()):
        return False
    if value.startswith(("---", "...")):
        return False
    if value.endswith(":"):
        return False
    if _PLAIN_FORBIDDEN_SEQ_RE.search(value) is not None:
        return False
    if value.lower() in _AMBIGUOUS_WORDS:
        return False
    if first in "0123456789+-." and _YAML_NUMBER_RE.match(value) is not None:
        return False
    if len(value) >= 8 and first in "0123456789" and _YAML_TIMESTAMP_RE.match(value) is not None:
        return False
    return True


def _format_str(value: str) -> str:
    if _DOUBLE_QUOTE_RE.search(value) is not None:
        return '"' + _DOUBLE_QUOTE_ESCAPE_RE.sub(_replace_escape, value) + '"'
    if _is_plain_safe(value):
        return value
    if "'" in value and '"' not in value and "\\" not in value:
        return f'"{value}"'
    return "'" + value.replace("'", "''") + "'"


def _format_float(value: float) -> str:
    if math.isnan(value):
        return ".nan"
    if math.isinf(value):
        return ".inf" if value > 0 else "-.inf"
    text = repr(value)
    # PyYAML 1.1 requires a decimal point on scientific floats (e.g. 1.0e-05,
    # not 1e-05), whereas YAML 1.2 accepts both.
    if ("e" in text or "E" in text) and "." not in text:
        sep = "e" if "e" in text else "E"
        mantissa, _, exponent = text.partition(sep)
        text = f"{mantissa}.0{sep}{exponent}"
    return text


def _format_scalar(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_float(value)
    if isinstance(value, str):
        return _format_str(value)
    raise TypeError(f"Unsupported YAML front matter type: {type(value).__name__}")


def _needs_explicit_key(formatted_key: str) -> bool:
    return len(formatted_key.encode("utf-8", "surrogatepass")) > _MAX_IMPLICIT_KEY_BYTES


def _emit_mapping(
    mapping: Mapping[object, object],
    *,
    indent: int,
    lines: list[str],
    active: set[int],
    depth: int,
    inline_prefix: str | None = None,
) -> None:
    if depth > _MAX_DEPTH:
        raise ValueError("YAML front matter exceeds maximum nesting depth")
    obj_id = id(mapping)
    if obj_id in active:
        raise ValueError("Circular reference in YAML front matter")
    active.add(obj_id)
    try:
        pad = " " * indent
        for idx, (raw_key, val) in enumerate(mapping.items()):
            fkey = _format_scalar(raw_key)
            prefix = inline_prefix if (idx == 0 and inline_prefix is not None) else pad
            explicit = _needs_explicit_key(fkey)

            if isinstance(val, Mapping):
                if not val:
                    if explicit:
                        lines.append(f"{prefix}? {fkey}")
                        lines.append(f"{pad}: {{}}")
                    else:
                        lines.append(f"{prefix}{fkey}: {{}}")
                else:
                    if explicit:
                        lines.append(f"{prefix}? {fkey}")
                        lines.append(f"{pad}:")
                    else:
                        lines.append(f"{prefix}{fkey}:")
                    _emit_mapping(val, indent=indent + 2, lines=lines, active=active, depth=depth + 1)
            elif isinstance(val, (list, tuple)):
                if not val:
                    if explicit:
                        lines.append(f"{prefix}? {fkey}")
                        lines.append(f"{pad}: []")
                    else:
                        lines.append(f"{prefix}{fkey}: []")
                else:
                    if explicit:
                        lines.append(f"{prefix}? {fkey}")
                        lines.append(f"{pad}:")
                        _emit_sequence(val, indent=indent + 2, lines=lines, active=active, depth=depth + 1)
                    else:
                        lines.append(f"{prefix}{fkey}:")
                        # Indentless block sequence under implicit mapping key.
                        _emit_sequence(val, indent=indent, lines=lines, active=active, depth=depth + 1)
            else:
                fval = _format_scalar(val)
                if explicit:
                    lines.append(f"{prefix}? {fkey}")
                    lines.append(f"{pad}: {fval}")
                else:
                    lines.append(f"{prefix}{fkey}: {fval}")
    finally:
        active.discard(obj_id)


def _emit_sequence(
    sequence: list[object] | tuple[object, ...],
    *,
    indent: int,
    lines: list[str],
    active: set[int],
    depth: int,
) -> None:
    if depth > _MAX_DEPTH:
        raise ValueError("YAML front matter exceeds maximum nesting depth")
    obj_id = id(sequence)
    if obj_id in active:
        raise ValueError("Circular reference in YAML front matter")
    active.add(obj_id)
    try:
        pad = " " * indent
        for item in sequence:
            if isinstance(item, Mapping):
                if not item:
                    lines.append(f"{pad}- {{}}")
                else:
                    first_fkey = _format_scalar(next(iter(item)))
                    if _needs_explicit_key(first_fkey):
                        lines.append(f"{pad}-")
                        _emit_mapping(item, indent=indent + 2, lines=lines, active=active, depth=depth + 1)
                    else:
                        _emit_mapping(
                            item,
                            indent=indent + 2,
                            lines=lines,
                            active=active,
                            depth=depth + 1,
                            inline_prefix=f"{pad}- ",
                        )
            elif isinstance(item, (list, tuple)):
                if not item:
                    lines.append(f"{pad}- []")
                else:
                    lines.append(f"{pad}-")
                    _emit_sequence(item, indent=indent + 2, lines=lines, active=active, depth=depth + 1)
            else:
                lines.append(f"{pad}- {_format_scalar(item)}")
    finally:
        active.discard(obj_id)


def dump_yaml(value: object) -> str:
    """Serialize ``value`` to deterministic YAML 1.2 block text ending in ``\\n``."""
    lines: list[str] = []
    active: set[int] = set()
    if isinstance(value, Mapping):
        if not value:
            return "{}\n"
        _emit_mapping(value, indent=0, lines=lines, active=active, depth=0)
    elif isinstance(value, (list, tuple)):
        if not value:
            return "[]\n"
        _emit_sequence(value, indent=0, lines=lines, active=active, depth=0)
    else:
        return f"{_format_scalar(value)}\n"
    return "\n".join(lines) + "\n"
