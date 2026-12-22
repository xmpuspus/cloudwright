"""C4 model exporter for ArchSpec.

Supports L1 (System Context), L2 (Container), L3 (Component) diagrams
in both D2 and Mermaid output formats.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from cloudwright.exporter.mermaid import _DIRECTION, _quoted, _safe_id, _unique_ids
from cloudwright.exporter.text import comment_text, d2_id, d2_quoted

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec, Component

# Services whose icon category implies a database shape in Mermaid C4
_DB_SERVICES = {
    "rds",
    "dynamodb",
    "cloud_sql",
    "azure_sql",
    "cosmos_db",
    "redshift",
    "bigquery",
    "elasticache",
    "memorystore",
    "azure_cache",
}

# Services whose config may carry sub-resources worth expanding at L3
_EXPANDABLE_SERVICES = {"ecs", "eks", "lambda", "cloud_run", "azure_functions"}

# C4 blue palette
_C4_BLUE = "#1168bd"
_C4_LIGHT = "#438dd5"
_C4_EXTERNAL = "#999999"
_C4_DB = "#23648c"


# What Mermaid C4 does not show as written: a quote ends the label, "#" starts an entity, "%%" starts a
# comment, "<" and "&" are markup in a title, ";" ends a title, and "direction TB" is read as a command.
# C4 has no Markdown or math.
_C4_MARKUP = re.compile(r'["#%&;<>]|' + _DIRECTION)


def _c4_quoted(value: object) -> str:
    text = str(value)
    return _quoted(text, _C4_MARKUP) if text else '""'


def _c4_title(name: str, kind: str) -> str:
    # A title has no quotes around it, and it is one line.
    return f"  title {_c4_quoted(comment_text(f'{name} - {kind}'))[1:-1]}"


def _edge_label(conn) -> str:
    parts = []
    if conn.protocol:
        parts.append(conn.protocol)
    if conn.port:
        parts.append(str(conn.port))
    if conn.label:
        label = conn.label
        if parts:
            label = f"{label} ({'/'.join(parts)})"
        return label
    return ":".join(parts) if parts else ""


def _tech_label(c: Component) -> str:
    """Short technology string for C4 diagrams (e.g. 'CloudFront', 'RDS PostgreSQL')."""
    svc = c.service.replace("_", " ").title()
    engine = c.config.get("engine", "")
    if engine:
        return f"{svc} {engine.title()}"
    return svc


def _description(c: Component) -> str:
    if c.description:
        return c.description
    return c.label


# ---------------------------------------------------------------------------
# D2 renderers
# ---------------------------------------------------------------------------


def _d2_node_label(c: Component) -> str:
    return d2_quoted(f"{c.label}\n[{_tech_label(c)}]")


def _d2_l1(spec: ArchSpec) -> str:
    """L1 System Context in D2."""
    lines: list[str] = [
        f"# C4 Level 1 - System Context: {comment_text(spec.name)}",
        "",
        f"title: {d2_quoted(f'{spec.name} - System Context')}",
        "",
    ]

    # Tier-0 components are external actors; everything else is the system
    external = [c for c in spec.components if c.tier == 0]
    internal_ids = {c.id for c in spec.components if c.tier != 0}

    # External actors
    for c in external:
        lines.append(f"{d2_id(c.id)}: {_d2_node_label(c)} {{")
        lines.append(f'  style.fill: "{_C4_EXTERNAL}"')
        lines.append('  style.font-color: "#ffffff"')
        lines.append("}")

    if external:
        lines.append("")

    # System boundary
    sys_id = d2_id(spec.name)
    lines.append(f"{sys_id}: {d2_quoted(spec.name)} {{")
    lines.append(f'  style.fill: "{_C4_BLUE}"')
    lines.append('  style.font-color: "#ffffff"')
    lines.append("}")
    lines.append("")

    # Connections involving external actors
    for conn in spec.connections:
        src_external = conn.source not in internal_ids
        tgt_external = conn.target not in internal_ids

        src_id = d2_id(conn.source) if src_external else sys_id
        tgt_id = d2_id(conn.target) if tgt_external else sys_id

        if src_id == tgt_id:
            continue

        label = _edge_label(conn)
        if label:
            lines.append(f"{src_id} -> {tgt_id}: {d2_quoted(label)}")
        else:
            lines.append(f"{src_id} -> {tgt_id}")

    return "\n".join(lines)


def _d2_l2(spec: ArchSpec) -> str:
    """L2 Container Diagram in D2."""
    lines: list[str] = [
        f"# C4 Level 2 - Container Diagram: {comment_text(spec.name)}",
        "",
        f"title: {d2_quoted(f'{spec.name} - Container Diagram')}",
        "",
    ]

    sys_id = d2_id(spec.name)
    lines.append(f"{sys_id}: {d2_quoted(spec.name)} {{")
    lines.append(f'  style.fill: "{_C4_BLUE}"')
    lines.append('  style.font-color: "#ffffff"')
    lines.append("")

    for c in spec.components:
        fill = _C4_DB if c.service in _DB_SERVICES else _C4_LIGHT
        lines.append(f"  {d2_id(c.id)}: {_d2_node_label(c)} {{")
        lines.append(f'    style.fill: "{fill}"')
        lines.append('    style.font-color: "#ffffff"')
        lines.append("  }")

    lines.append("}")
    lines.append("")

    for conn in spec.connections:
        src = f"{sys_id}.{d2_id(conn.source)}"
        tgt = f"{sys_id}.{d2_id(conn.target)}"
        label = _edge_label(conn)
        if label:
            lines.append(f"{src} -> {tgt}: {d2_quoted(label)}")
        else:
            lines.append(f"{src} -> {tgt}")

    return "\n".join(lines)


def _d2_l3(spec: ArchSpec) -> str:
    """L3 Component Diagram in D2.

    Expands ECS/Lambda/etc. containers into their config sub-resources.
    Falls back to L2 layout if nothing is expandable.
    """
    expandable = [c for c in spec.components if c.service in _EXPANDABLE_SERVICES and _l3_subcomponents(c)]

    if not expandable:
        return _d2_l2(spec)

    lines: list[str] = [
        f"# C4 Level 3 - Component Diagram: {comment_text(spec.name)}",
        "",
        f"title: {d2_quoted(f'{spec.name} - Component Diagram')}",
        "",
    ]

    expandable_ids = {c.id for c in expandable}
    sys_id = d2_id(spec.name)
    lines.append(f"{sys_id}: {d2_quoted(spec.name)} {{")
    lines.append(f'  style.fill: "{_C4_BLUE}"')
    lines.append('  style.font-color: "#ffffff"')
    lines.append("")

    for c in spec.components:
        node_id = d2_id(c.id)
        if c.id in expandable_ids:
            lines.append(f"  {node_id}: {_d2_node_label(c)} {{")
            lines.append(f'    style.fill: "{_C4_LIGHT}"')
            lines.append('    style.font-color: "#ffffff"')
            lines.append("")
            for sub_id, sub_label in _l3_subcomponents(c):
                lines.append(f"    {d2_id(sub_id)}: {d2_quoted(sub_label)} {{")
                lines.append(f'      style.fill: "{_C4_LIGHT}"')
                lines.append('      style.font-color: "#ffffff"')
                lines.append("    }")
            lines.append("  }")
        else:
            fill = _C4_DB if c.service in _DB_SERVICES else _C4_LIGHT
            lines.append(f"  {node_id}: {_d2_node_label(c)} {{")
            lines.append(f'    style.fill: "{fill}"')
            lines.append('    style.font-color: "#ffffff"')
            lines.append("  }")

    lines.append("}")
    lines.append("")

    for conn in spec.connections:
        src = f"{sys_id}.{d2_id(conn.source)}"
        tgt = f"{sys_id}.{d2_id(conn.target)}"
        label = _edge_label(conn)
        if label:
            lines.append(f"{src} -> {tgt}: {d2_quoted(label)}")
        else:
            lines.append(f"{src} -> {tgt}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Mermaid renderers
# ---------------------------------------------------------------------------


def _mermaid_l1(spec: ArchSpec) -> str:
    """L1 System Context in Mermaid C4Context."""
    lines: list[str] = [
        "C4Context",
        _c4_title(spec.name, "System Context"),
        "",
    ]

    # The last id is for the system. Components come first, so that it gets the suffix when both want one id.
    *node_ids, sys_id = _unique_ids([c.id for c in spec.components] + [spec.name or "system"])
    external_ids: dict[str, str] = {}

    for c, node_id in zip(spec.components, node_ids):
        if c.tier == 0:
            external_ids[c.id] = node_id
            lines.append(f"  System_Ext({node_id}, {_c4_quoted(c.label)}, {_c4_quoted(_tech_label(c))})")

    lines.append(f'  System({sys_id}, {_c4_quoted(spec.name)}, "Cloud architecture system")')
    lines.append("")

    seen_pairs: set[tuple[str, str]] = set()
    for conn in spec.connections:
        src_id = external_ids.get(conn.source, sys_id)
        tgt_id = external_ids.get(conn.target, sys_id)

        if src_id == tgt_id:
            continue
        pair = (src_id, tgt_id)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)

        lines.append(f"  Rel({src_id}, {tgt_id}, {_c4_quoted(_edge_label(conn))})")

    return "\n".join(lines)


def _mermaid_element(c: Component, node_id: str) -> str:
    shape = "ContainerDb" if c.service in _DB_SERVICES else "Container"
    texts = ", ".join(map(_c4_quoted, (c.label, _tech_label(c), _description(c))))
    return f"    {shape}({node_id}, {texts})"


def _mermaid_relations(spec: ArchSpec, ends: dict[str, str]) -> list[str]:
    return [f"  Rel({ends[c.source]}, {ends[c.target]}, {_c4_quoted(_edge_label(c))})" for c in spec.connections]


def _mermaid_l2(spec: ArchSpec) -> str:
    """L2 Container Diagram in Mermaid C4Container."""
    lines: list[str] = [
        "C4Container",
        _c4_title(spec.name, "Container Diagram"),
        "",
        f"  Container_Boundary(system, {_c4_quoted(spec.name)}) {{",
    ]

    # "system" is the boundary.
    node_ids = _unique_ids(["system"] + [c.id for c in spec.components])[1:]
    lines += [_mermaid_element(c, node_id) for c, node_id in zip(spec.components, node_ids)]
    lines.append("  }")
    lines.append("")
    lines += _mermaid_relations(spec, {c.id: node_id for c, node_id in zip(spec.components, node_ids)})

    return "\n".join(lines)


def _mermaid_l3(spec: ArchSpec) -> str:
    """L3 Component Diagram in Mermaid C4Component.

    Expands ECS/Lambda/etc. into sub-components from config.
    Falls back to L2 layout if nothing to expand.
    """
    parts = [_l3_subcomponents(c) if c.service in _EXPANDABLE_SERVICES else [] for c in spec.components]

    if not any(parts):
        return _mermaid_l2(spec)

    lines: list[str] = [
        "C4Component",
        _c4_title(spec.name, "Component Diagram"),
        "",
        f"  Container_Boundary(system, {_c4_quoted(spec.name)}) {{",
    ]

    # An expanded component is a boundary, so its id gets "_b".
    wanted = ["system"] + [f"{c.id}_b" if subs else c.id for c, subs in zip(spec.components, parts)]
    wanted += [sub_id for subs in parts for sub_id, _ in subs]
    ids = _unique_ids(wanted)
    node_ids, sub_ids = ids[1 : len(spec.components) + 1], iter(ids[len(spec.components) + 1 :])
    ends: dict[str, str] = {}

    for c, node_id, subs in zip(spec.components, node_ids, parts):
        ends[c.id] = node_id
        if not subs:
            lines.append(_mermaid_element(c, node_id))
            continue
        lines.append(f"    Container_Boundary({node_id}, {_c4_quoted(c.label)}) {{")
        for number, (_, sub_label) in enumerate(subs):
            sub_id = next(sub_ids)
            # Mermaid cannot draw a connection to a boundary, so it goes to the first part.
            if not number:
                ends[c.id] = sub_id
            texts = f"{_c4_quoted(sub_label)}, {_c4_quoted(_tech_label(c))}"
            lines.append(f'      Component({sub_id}, {texts}, "")')
        lines.append("    }")

    lines.append("  }")
    lines.append("")
    lines += _mermaid_relations(spec, ends)

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# L3 sub-component expansion
# ---------------------------------------------------------------------------


def _l3_subcomponents(c: Component) -> list[tuple[str, str]]:
    """Return (id, label) pairs for sub-resources in a component's config.

    Handles:
    - containers: list of str/dict
    - functions: list of str/dict
    - count: int (generates numbered replicas)
    """
    cfg = c.config
    results: list[tuple[str, str]] = []

    # Named containers or functions
    for key in ("containers", "functions", "tasks"):
        items = cfg.get(key)
        if not items:
            continue
        if isinstance(items, list):
            for i, item in enumerate(items):
                if isinstance(item, dict):
                    name = item.get("name", f"{c.id}_{key}_{i}")
                    label = item.get("label", name)
                elif isinstance(item, str):
                    name = item
                    label = item
                else:
                    continue
                results.append((_safe_id(f"{c.id}_{name}"), label))
        return results

    # count-based replicas (only expand if > 1 and <= 8 — avoid noise for large clusters)
    count = cfg.get("count") or cfg.get("desired_count")
    if isinstance(count, int) and 1 < count <= 8:
        for i in range(1, count + 1):
            results.append((_safe_id(f"{c.id}_{i}"), f"{c.label} {i}"))

    return results


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def render(spec: ArchSpec, *, level: int = 2, output_format: str = "d2") -> str:
    """Render an ArchSpec as a C4 model diagram.

    Args:
        spec: The architecture specification.
        level: C4 level (1=System Context, 2=Container, 3=Component).
        output_format: ``"d2"`` or ``"mermaid"``.

    Returns:
        Diagram source as a string.
    """
    fmt = output_format.lower().strip()

    if fmt == "d2":
        if level == 1:
            return _d2_l1(spec)
        if level == 3:
            return _d2_l3(spec)
        return _d2_l2(spec)

    if fmt == "mermaid":
        if level == 1:
            return _mermaid_l1(spec)
        if level == 3:
            return _mermaid_l3(spec)
        return _mermaid_l2(spec)

    raise ValueError(f"Unknown C4 output format: {fmt!r}. Supported: d2, mermaid")
