"""Mermaid flowchart exporter for ArchSpec."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from cloudwright.exporter.text import comment_text
from cloudwright.icons import get_icon_or_default

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec

_TIER_LABELS: dict[int, str] = {
    0: "Edge",
    1: "Ingress",
    2: "Compute",
    3: "Data",
    4: "Storage",
}

_CLASSDEFS = """\
    classDef compute fill:#1e293b,stroke:#10b981,color:#f8fafc
    classDef database fill:#1e293b,stroke:#8b5cf6,color:#f8fafc
    classDef storage fill:#1e293b,stroke:#6366f1,color:#f8fafc
    classDef network fill:#1e293b,stroke:#3b82f6,color:#f8fafc
    classDef serverless fill:#1e293b,stroke:#f59e0b,color:#f8fafc
    classDef security fill:#1e293b,stroke:#ef4444,color:#f8fafc
    classDef cache fill:#1e293b,stroke:#8b5cf6,color:#f8fafc
    classDef queue fill:#1e293b,stroke:#f97316,color:#f8fafc
    classDef cdn fill:#1e293b,stroke:#3b82f6,color:#f8fafc
    classDef monitoring fill:#1e293b,stroke:#06b6d4,color:#f8fafc
    classDef ml fill:#1e293b,stroke:#ec4899,color:#f8fafc
    classDef analytics fill:#1e293b,stroke:#a855f7,color:#f8fafc"""


# Words that Mermaid 11 does not read as a node or subgraph id.
_KEYWORDS = frozenset(
    """
    end subgraph graph flowchart class classdef click style linkstyle default interpolate direction href call
    _self _blank _parent _top
    __proto__ constructor tostring valueof hasownproperty __definegetter__
    """.split()
)

# Mermaid reads "direction TB" in a label as a command, so the space becomes an entity code.
# The JavaScript of Mermaid also counts U+FEFF as a space.
_DIRECTION = r"(?<=direction)[\s\ufeff](?=[\s\ufeff]*(?:TB|TD|BT|RL|LR))"
# What ends a quoted label or starts markup, an entity, Markdown, math or a comment.
# An underscore inside a word starts nothing.
_MARKUP = re.compile(r'["#&<>`\\$%*~]|(?<![^\W_])_|_(?![^\W_])|' + _DIRECTION)


def _safe_id(raw: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", raw)


def _unique_ids(raw_ids: list[str]) -> list[str]:
    ids: list[str] = []
    used: set[str] = set()
    last: dict[str, int] = {}
    for raw in raw_ids:
        base = _safe_id(raw)
        if base.lower() in _KEYWORDS:
            base += "_"
        candidate, number = base, last.get(base, 1)
        while candidate in used:
            number += 1
            candidate = f"{base}_{number}"
        last[base] = number
        used.add(candidate)
        ids.append(candidate)
    return ids


def _quoted(value: str, markup: re.Pattern[str] = _MARKUP) -> str:
    """A Mermaid label that shows ``value`` as written. A line feed stays a line break."""
    text = "<br/>".join(
        markup.sub(lambda match: f"#{ord(match[0])};", comment_text(line)) for line in value.split("\n")
    )
    # Mermaid cuts the ";" off an entity code after "style:" or "classDef:", and "fa:fa-car" draws an icon.
    if "#" in text or re.search(r"fa[bklrs]?:fa-", text):
        text = text.replace(":", "#58;")
    # Mermaid refuses an empty label.
    return f'"{text or " "}"'


def _edge_label(conn) -> str:
    parts = []
    if conn.protocol:
        parts.append(conn.protocol)
    if conn.port:
        parts.append(str(conn.port))
    if conn.label:
        # Use connection label when present; append port/protocol if also set
        label = conn.label
        if parts:
            label = f"{label} ({'/'.join(parts)})"
        return label
    return "/".join(parts) if parts else ""


def _node_syntax(node_id: str, label: str, shape: str) -> str:
    label = _quoted(label)
    if shape == "cylinder":
        return f"{node_id}[({label})]"
    if shape == "hexagon":
        return f"{node_id}{{{{{label}}}}}"
    if shape == "stadium":
        return f"{node_id}([{label}])"
    if shape == "parallelogram":
        return f"{node_id}[/{label}/]"
    return f"{node_id}[{label}]"


def render(spec: "ArchSpec") -> str:
    lines: list[str] = [
        "%% Designed with Cloudwright (https://github.com/xmpuspus/cloudwright)",
        "flowchart TD",
    ]
    lines.append(_CLASSDEFS)

    # Each group is (id, label, positions of its components). A loose component is in no group.
    if spec.boundaries:
        owner = {cid: number for number, b in enumerate(spec.boundaries) for cid in b.component_ids}
        groups = [
            (b.id, b.label or b.id, [i for i, c in enumerate(spec.components) if owner.get(c.id) == number])
            for number, b in enumerate(spec.boundaries)
        ]
        loose = [i for i, c in enumerate(spec.components) if c.id not in owner]
    else:
        # Tier-based grouping (fallback)
        tiers: dict[int, list[int]] = {}
        for i, c in enumerate(spec.components):
            tiers.setdefault(c.tier, []).append(i)
        groups = [
            (f"tier_{tier}", f"Tier {tier} - {_TIER_LABELS.get(tier, f'Tier {tier}')}", tiers[tier])
            for tier in sorted(tiers)
        ]
        loose = []

    # Components come first, so that a group gets the suffix when both want one id.
    ids = _unique_ids([c.id for c in spec.components] + [group_id for group_id, _, _ in groups])
    node_ids, group_ids = ids[: len(spec.components)], ids[len(spec.components) :]

    def node_lines(position: int, indent: str) -> list[str]:
        c, node_id = spec.components[position], node_ids[position]
        icon = get_icon_or_default(c.provider, c.service)
        return [f"{indent}{_node_syntax(node_id, c.label, icon.shape)}", f"{indent}class {node_id} {icon.category}"]

    for group_id, (_, label, members) in zip(group_ids, groups):
        lines.append(f"    subgraph {group_id}[{_quoted(label)}]")
        for position in members:
            lines += node_lines(position, "        ")
        lines.append("    end")

    for position in loose:
        lines += node_lines(position, "    ")

    if spec.connections:
        lines.append("")

    node_by_id = {c.id: node_id for c, node_id in zip(spec.components, node_ids)}
    for conn in spec.connections:
        src = node_by_id[conn.source]
        tgt = node_by_id[conn.target]
        label = _edge_label(conn)
        if label:
            lines.append(f"    {src} -->|{_quoted(label)}| {tgt}")
        else:
            lines.append(f"    {src} --> {tgt}")

    # linkStyle directives for edge coloring
    if spec.connections:
        for i in range(len(spec.connections)):
            lines.append(f"    linkStyle {i} stroke:#475569,stroke-width:2px")

    return "\n".join(lines)
