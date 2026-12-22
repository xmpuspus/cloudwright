"""Make user text safe to place in generated source code."""

from __future__ import annotations

import json
import re
import unicodedata

# These change the order that an editor shows, so a reviewer can misread the line.
_BIDI = "\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069"
# json.dumps leaves these raw. They are controls, line separators, lone surrogates or two code points that YAML refuses.
_RAW_IN_JSON = re.compile(f"[\x7f-\x9f\u2028\u2029\ud800-\udfff\ufffe\uffff{_BIDI}]")
_RAW_IN_HCL = re.compile(f"[\x00-\x1f\x7f-\x9f\u2028\u2029{_BIDI}]")
_HCL_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def quoted(value: object) -> str:
    """A double-quoted literal that both Python and JavaScript accept."""
    literal = json.dumps("" if value is None else str(value), ensure_ascii=False)
    return _RAW_IN_JSON.sub(lambda match: f"\\u{ord(match[0]):04x}", literal)


def _hcl_char(char: str) -> str:
    if char in _HCL_ESCAPES:
        return _HCL_ESCAPES[char]
    # HCL has no escape for a lone surrogate.
    if unicodedata.category(char) == "Cs":
        return "\ufffd"
    return f"\\u{ord(char):04x}" if _RAW_IN_HCL.match(char) else char


def hcl_quoted(value: object) -> str:
    """A double-quoted HCL literal with no live template sequence."""
    escaped = "".join(map(_hcl_char, "" if value is None else str(value)))
    return '"' + escaped.replace("${", "$${").replace("%{", "%%{") + '"'


def d2_quoted(value: object) -> str:
    """A double-quoted D2 string with no live substitution. A line feed stays a line break in the label."""
    lines = ("" if value is None else str(value)).split("\n")
    return '"' + "\\n".join(re.sub(r'[\\"$]', r"\\\g<0>", comment_text(line)) for line in lines) + '"'


def comment_text(value: str | None) -> str:
    """Text that stays on one comment line in Python, JavaScript, HCL and D2."""
    return "".join(
        " " if unicodedata.category(char)[0] == "C" or char in "\u2028\u2029" else char for char in value or ""
    )
