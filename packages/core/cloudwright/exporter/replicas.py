"""Share replica naming rules across infrastructure exporters."""

import re
from hashlib import sha256
from typing import TYPE_CHECKING

from cloudwright.errors import SpecValueError
from cloudwright.providers import vm_count

if TYPE_CHECKING:
    from cloudwright.spec import ArchSpec

_REPLICA_SUFFIX = re.compile(r"(.+)-replica(?:-(\d+))?-\d+\Z")
_NAME_LIMITS = {("gcp", "compute_engine"): 63, ("azure", "virtual_machines"): 64}


class ReplicaNames:
    """Reserve each declared component name when numbering additional replicas."""

    def __init__(self, spec: "ArchSpec") -> None:
        self._used: dict[str, set[str]] = {}
        reserved: set[str] = set()
        for component in spec.components:
            name = component.id.lower().replace("_", "-")
            stem, _, number = name.rpartition("-")
            if number.isascii() and number.isdigit():
                reserved.add(f"{stem}-")
            match = _REPLICA_SUFFIX.fullmatch(name)
            if match:
                self._used.setdefault(match[1], set()).add(match[2] or "")

        self._bounded: dict[str, str] = {}
        for component in sorted(spec.components, key=lambda component: component.id):
            name_limit = _NAME_LIMITS.get(((component.provider or spec.provider).lower(), component.service))
            if name_limit is None:
                continue
            count = vm_count(component.config)
            if count <= 1:
                continue
            name = component.id.lower().replace("_", "-")
            # Leave room for at least three digits so ordinary scaling keeps names stable.
            limit = name_limit - max(3, len(str(count)))
            if len(self._normal_prefix(name)) > limit:
                self._bounded[name] = self._bounded_prefix(name, limit, reserved, component.id)
                reserved.add(self._bounded[name])

    def _normal_prefix(self, name: str) -> str:
        stem = f"{name}-replica"
        used = self._used.get(name.lower().replace("_", "-"))
        if not used or "" not in used:
            return f"{stem}-"
        slot = 1
        while str(slot) in used:
            slot += 1
        return f"{stem}-{slot}-"

    @staticmethod
    def _bounded_prefix(name: str, limit: int, reserved: set[str], component_id: str) -> str:
        fingerprint = sha256(name.encode()).hexdigest()[:10]
        suffix = f"-cw-{fingerprint}-"
        slot = 0
        while True:
            space = limit - len(suffix)
            if space < 1:
                raise SpecValueError(f"The VM count leaves no room for unique replica names. Check {component_id}.")
            candidate = f"{name[:space].rstrip('-')}{suffix}"
            if candidate not in reserved:
                return candidate
            slot += 1
            suffix = f"-cw-{fingerprint}-{slot}-"

    def prefix(self, name: str) -> str:
        return self._bounded.get(name.lower().replace("_", "-")) or self._normal_prefix(name)
