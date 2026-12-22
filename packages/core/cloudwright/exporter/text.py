"""Make user text safe to place in generated source code."""

from __future__ import annotations

import html
import json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cloudwright.spec import Component

# Controls, line separators, lone surrogates, two code points that YAML refuses, and the marks that change
# the order that an editor shows. Joiners stay, because emoji and some scripts need them.
_UNSAFE = re.compile(
    "[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff\ufffe\uffff\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)
# A diagram label drops these marks. They have no width, so a space in their place would show.
_DIRECTION_MARKS = re.compile("[\u061c\u200e\u200f]")
# What starts Markdown: an inline mark anywhere, or a list or a rule at the start of a line.
# An underscore inside a word starts nothing, see ``compliance_report.render_pdf``.
_MARKDOWN = re.compile(r"[\\`*\[\]|~#]|(?<![^\W_])_|_(?![^\W_])|^[-+=]")
# A number of up to nine digits and then "." or ")" starts a list.
_LIST_NUMBER = re.compile(r"^(\d{1,9})([.)])")
_HCL_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}

# The one-word names in d2ast/keywords.go of D2 0.7.1 and of its main branch on 2026-12-22.
_D2_KEYWORDS = frozenset(
    """
    3d animated annotation bold class classes constraint direction fill filled font height icon italic label layers
    layout left link multiple near opacity scenarios shadow shape steps stroke style tooltip top underline vars width
    """.split()
)


def quoted(value: object) -> str:
    """A double-quoted literal that both Python and JavaScript accept."""
    literal = json.dumps("" if value is None else str(value), ensure_ascii=False)
    return _UNSAFE.sub(lambda match: f"\\u{ord(match[0]):04x}", literal)


def _hcl_char(char: str) -> str:
    if char in _HCL_ESCAPES:
        return _HCL_ESCAPES[char]
    # HCL has no escape for a lone surrogate.
    if "\ud800" <= char <= "\udfff":
        return "\ufffd"
    return f"\\u{ord(char):04x}" if _UNSAFE.match(char) else char


def hcl_quoted(value: object) -> str:
    """A double-quoted HCL literal with no live template sequence."""
    escaped = "".join(map(_hcl_char, "" if value is None else str(value)))
    return '"' + escaped.replace("${", "$${").replace("%{", "%%{") + '"'


def d2_quoted(value: object) -> str:
    """A double-quoted D2 string with no live substitution. A line feed stays a line break in the label."""
    lines = _DIRECTION_MARKS.sub("", "" if value is None else str(value)).split("\n")
    return '"' + "\\n".join(re.sub(r'[\\"$]', r"\\\g<0>", comment_text(line)) for line in lines) + '"'


def d2_id(value: str) -> str:
    """A D2 key that names a node. D2 reads a keyword as a setting and a lone underscore as the parent."""
    # A cleaned name never has a dash, so "no-name" stays apart from the others.
    name = re.sub(r"[^a-zA-Z0-9_]", "_", value) or "no-name"
    # "link_" also gets one, so that it stays apart from "link".
    word = name.rstrip("_").lower()
    return f"{name}_" if word in _D2_KEYWORDS or not word else name


def _db_name(value: str) -> str:
    """``value`` changed to follow the AWS rules for a database identifier that an id can break."""
    name = re.sub(r"[-_]+", "-", value).strip("-")
    return name if name[:1].isalpha() else f"db-{name}".rstrip("-")


def db_identifier(component: Component, components: list[Component], *, lower: bool) -> str:
    """The AWS database identifier of ``component``. ``lower`` is for a tool that refuses capitals.

    An id that is valid as written keeps it. Of ids that differ only in case, the last one keeps it, because
    a stack of 1.10.1 holds that one. Another id that would get the same name gets a number.
    """
    databases = [c for c in components if c.service == "rds" and c.provider.lower() == "aws"]

    def wanted(identifier: str) -> str:
        # AWS allows 63 characters.
        return _db_name(identifier.lower() if lower else identifier)[:63].rstrip("-")

    # AWS ignores the case of an identifier.
    kept = {c.id.lower(): c for c in databases if wanted(c.id) == c.id}
    taken = set(kept)
    for other in databases:
        name = base = wanted(other.id)
        if kept.get(other.id.lower()) is not other:
            number = 2
            while name.lower() in taken:
                suffix = f"-{number}"
                name, number = base[: 63 - len(suffix)].rstrip("-") + suffix, number + 1
            taken.add(name.lower())
        if other is component:
            return name
    raise ValueError(f"{component.id!r} is not an AWS database of this design")


def markdown_text(value: str) -> str:
    """User text that Markdown and HTML show as written, on one line."""
    line = html.escape(comment_text(value).strip(), quote=False)
    line = _MARKDOWN.sub(lambda match: f"&#{ord(match[0])};", line)
    return _LIST_NUMBER.sub(lambda match: f"{match[1]}&#{ord(match[2])};", line)


def comment_text(value: str | None) -> str:
    """Text that stays on one comment line in Python, JavaScript, HCL and D2."""
    return _UNSAFE.sub(" ", value or "")


def plain_text(value: str | None) -> str:
    """Text from a design that cannot add a line, a terminal code or an HTML tag to a report."""
    return comment_text(value).replace("<", "\\u003c").replace(">", "\\u003e")


def quoted_names(names: list[str]) -> str:
    """At most ten names from a design. The quotes show a reader where each one starts and ends."""
    shown = ", ".join(plain_text(json.dumps(name[:60])) for name in names[:10])
    return f"{shown}, and {len(names) - 10} more" if len(names) > 10 else shown
