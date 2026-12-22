"""Make user text safe to place in generated source code."""

from __future__ import annotations

import json
import re
import unicodedata

# json.dumps leaves these raw. They are controls, line separators or lone surrogates.
_RAW_IN_JSON = re.compile("[\x7f-\x9f\u2028\u2029\ud800-\udfff]")
_HCL_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def quoted(value: object) -> str:
    """A double-quoted literal that both Python and JavaScript accept."""
    literal = json.dumps("" if value is None else str(value), ensure_ascii=False)
    return _RAW_IN_JSON.sub(lambda match: f"\\u{ord(match[0]):04x}", literal)


def _hcl_char(char: str) -> str:
    if char in _HCL_ESCAPES:
        return _HCL_ESCAPES[char]
    category = unicodedata.category(char)
    # HCL has no escape for a lone surrogate.
    if category == "Cs":
        return "\ufffd"
    return f"\\u{ord(char):04x}" if category in ("Cc", "Zl", "Zp") else char


def hcl_quoted(value: object) -> str:
    """A double-quoted HCL literal with no live template sequence."""
    escaped = "".join(map(_hcl_char, "" if value is None else str(value)))
    return '"' + escaped.replace("${", "$${").replace("%{", "%%{") + '"'


def comment_text(value: str | None) -> str:
    """Text that stays on one comment line in Python, JavaScript and HCL."""
    return "".join(
        " " if unicodedata.category(char)[0] == "C" or char in "\u2028\u2029" else char for char in value or ""
    )
