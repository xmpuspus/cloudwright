"""Share replica naming rules across infrastructure exporters."""

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec

_REPLICA_SUFFIX = re.compile(r"(.+)-replica(?:-(\d+))?-\d+\Z")


class ReplicaNames:
    """Reserve each declared component name when numbering additional replicas."""

    def __init__(self, spec: "ArchSpec") -> None:
        self._used: dict[str, set[str]] = {}
        for component in spec.components:
            match = _REPLICA_SUFFIX.fullmatch(component.id.lower().replace("_", "-"))
            if match:
                self._used.setdefault(match[1], set()).add(match[2] or "")

    def prefix(self, name: str) -> str:
        stem = f"{name}-replica"
        used = self._used.get(name.lower().replace("_", "-"))
        if not used or "" not in used:
            return f"{stem}-"
        slot = 1
        while str(slot) in used:
            slot += 1
        return f"{stem}-{slot}-"
