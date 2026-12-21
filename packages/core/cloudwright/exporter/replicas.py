"""Share replica naming rules across infrastructure exporters."""

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec

_REPLICA_SUFFIX = re.compile(r"-replica(?:-(\d+))?-\d+\Z")


def replica_prefix(name: str, spec: "ArchSpec") -> str:
    """Select a suffix that avoids all declared component names in the spec."""
    used = set()
    for component in spec.components:
        match = _REPLICA_SUFFIX.search(component.id.lower().replace("_", "-"))
        if match:
            used.add(match[1] or "")
    slot = 0
    qualifier = ""
    while qualifier in used:
        slot += 1
        qualifier = str(slot)
    return f"{name}-replica{'-' + qualifier if qualifier else ''}-"
