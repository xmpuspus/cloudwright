"""Project a supported subset of ArchSpec to CALM 1.3."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cloudwright.calm import CALM_SCHEMA
from cloudwright.icons import get_icon_or_default
from cloudwright.spec import ArchSpec, Component, Connection, ConnectionKind

_NODE_TYPES = {
    "cache": "database",
    "cdn": "network",
    "database": "database",
    "network": "network",
    "storage": "data-asset",
}
_PROTOCOLS = {
    value.lower(): value
    for value in ("HTTP", "HTTPS", "FTP", "SFTP", "JDBC", "WebSocket", "SocketIO", "LDAP", "AMQP", "TLS", "mTLS", "TCP")
}
_SIZE_NUMBERS = frozenset(
    (
        "count",
        "estimated_gb",
        "storage_gb",
        "disk_size_gb",
        "cpu",
        "vcpu",
        "memory_gb",
        "iops",
        "min_count",
        "max_count",
    )
)
_SIZE_NAMES = frozenset(("engine", "instance_class", "instance_type", "machine_type", "sku", "vm_size"))
_SIZE_FLAGS = frozenset(("auto_scaling", "multi_az", "encryption", "backup", "point_in_time_recovery"))
_SAFE_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")


class CalmIdentityError(ValueError):
    """A relationship has no unambiguous durable identity."""


class CalmRelationshipKey(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str
    target: str
    label: str = ""
    protocol: str | None = None
    port: int | None = Field(default=None, ge=0, le=65535)
    kind: ConnectionKind | None = None

    @classmethod
    def from_connection(cls, connection: Connection) -> CalmRelationshipKey:
        return cls.model_validate(connection.model_dump(include=set(cls.model_fields)))


class CalmRelationshipBinding(CalmRelationshipKey):
    id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")

    def key(self) -> CalmRelationshipKey:
        return CalmRelationshipKey.model_validate(self.model_dump(exclude={"id"}))


class CalmRelationshipMap(BaseModel):
    """Versioned JSON sidecar. ArchSpec itself retains its existing connection format."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["1.0"] = "1.0"
    relationships: tuple[CalmRelationshipBinding, ...] = ()

    @model_validator(mode="after")
    def unique_bindings(self) -> CalmRelationshipMap:
        if len({row.id for row in self.relationships}) != len(self.relationships):
            raise ValueError("CALM mapping contains duplicate relationship IDs")
        if len({row.key() for row in self.relationships}) != len(self.relationships):
            raise ValueError("CALM mapping contains indistinguishable relationship selectors")
        return self

    @classmethod
    def from_file(cls, path: Path) -> CalmRelationshipMap:
        return cls.model_validate_json(path.read_bytes())


@dataclass(frozen=True)
class CalmProjection:
    architecture: dict
    relationships: CalmRelationshipMap

    def to_json(self) -> str:
        return json.dumps(self.architecture, ensure_ascii=False, indent=2) + "\n"


def _assign_relationships(
    keys: list[CalmRelationshipKey], mapping: CalmRelationshipMap | None, nodes: set[str]
) -> dict[CalmRelationshipKey, str]:
    if len(set(keys)) != len(keys):
        duplicate = next(key for key, count in Counter(keys).items() if count > 1)
        raise CalmIdentityError(
            f"Indistinguishable relationships from {duplicate.source} to {duplicate.target}; give them distinct labels"
        )
    previous = {row.key(): row.id for row in mapping.relationships} if mapping else {}
    ids = {key: previous[key] for key in keys if key in previous}
    removed = defaultdict(list)
    added = defaultdict(list)
    for key in previous.keys() - ids.keys():
        removed[key.label.strip().casefold()].append(key)
    for key in keys:
        if key not in ids:
            added[key.label.strip().casefold()].append(key)
    for label in sorted(removed.keys() & added.keys()):
        if not label or len(removed[label]) != 1 or len(added[label]) != 1:
            raise CalmIdentityError("Ambiguous CALM relationship update; associate the intended IDs in the sidecar")
        ids[added[label][0]] = previous[removed[label][0]]
    for key in keys:
        if key not in ids:
            digest = hashlib.sha256(key.model_dump_json().encode()).hexdigest()[:20]
            ids[key] = f"edge-{digest}"
    if nodes.intersection(ids.values()) or len(set(ids.values())) != len(ids):
        raise CalmIdentityError("CALM relationship IDs conflict with another relationship or node; update the sidecar")
    return ids


def _sizing(component: Component) -> dict:
    config = component.config
    sizing = {
        key: config[key]
        for key in sorted(_SIZE_NAMES)
        if isinstance(config.get(key), str) and _SAFE_TEXT.fullmatch(config[key])
    }
    sizing.update({key: config[key] for key in sorted(_SIZE_FLAGS) if isinstance(config.get(key), bool)})
    for key in sorted(_SIZE_NUMBERS):
        value = config.get(key)
        if type(value) is int and value >= 0 or type(value) is float and math.isfinite(value) and value >= 0:
            sizing[key] = value
    return sizing


def _node(spec: ArchSpec, component: Component, interfaces: dict[str, dict]) -> dict:
    category = get_icon_or_default(component.provider, component.service).category
    region = component.config.get("region")
    metadata = {
        "provider": component.provider,
        "region": region if isinstance(region, str) and _SAFE_TEXT.fullmatch(region) else spec.region,
        "service": component.service,
        "tier": component.tier,
        "config": _sizing(component),
    }
    node = {
        "unique-id": component.id,
        "name": component.label or component.id,
        "node-type": _NODE_TYPES.get(category, "service"),
        "description": component.description or component.label or component.id,
        "metadata": {"cloudwright": metadata},
    }
    if interfaces:
        node["interfaces"] = [interfaces[key] for key in sorted(interfaces)]
    return node


def _relationship(
    key: CalmRelationshipKey, relationship_id: str, interfaces: dict[str, dict], estimated_monthly_gb: float | None
) -> dict:
    protocol = _PROTOCOLS.get((key.protocol or "").lower())
    metadata = {"protocol": key.protocol, "port": key.port, "kind": key.kind}
    if estimated_monthly_gb is not None and math.isfinite(estimated_monthly_gb):
        metadata["estimated_monthly_gb"] = estimated_monthly_gb
    if key.port is not None:
        token = protocol.lower() if protocol else "port"
        if key.protocol and not protocol:
            token = "proto-" + hashlib.sha256(key.protocol.lower().encode()).hexdigest()[:12]
        interface_id = f"{key.target}-{token}-{key.port}"
        interfaces[interface_id] = {"unique-id": interface_id, "port": key.port}
        metadata["destination_interface"] = interface_id
    relationship = {
        "unique-id": relationship_id,
        "description": key.label or relationship_id,
        "relationship-type": {"connects": {"source": {"node": key.source}, "destination": {"node": key.target}}},
        "metadata": {"cloudwright": {field: value for field, value in metadata.items() if value is not None}},
    }
    if protocol:
        relationship["protocol"] = protocol
    return relationship


def project(spec: ArchSpec, mapping: CalmRelationshipMap | None = None) -> CalmProjection:
    """Return a CALM document and the updated relationship sidecar."""
    components = {component.id: component for component in spec.components}
    if len(components) != len(spec.components):
        raise ValueError("CALM projection requires unique component IDs")
    keys = [CalmRelationshipKey.from_connection(connection) for connection in spec.connections]
    if any(key.source not in components or key.target not in components for key in keys):
        raise ValueError("CALM relationship endpoints must identify existing components")
    identities = _assign_relationships(keys, mapping, set(components))
    interfaces: dict[str, dict[str, dict]] = defaultdict(dict)
    relationships = [
        _relationship(key, identities[key], interfaces[key.target], connection.estimated_monthly_gb)
        for key, connection in zip(keys, spec.connections, strict=True)
    ]
    architecture = {
        "$schema": CALM_SCHEMA,
        "metadata": {
            "cloudwright": {"profile": "1.0", "name": spec.name, "region": spec.region, "provider": spec.provider}
        },
        "nodes": [_node(spec, components[key], interfaces[key]) for key in sorted(components)],
        "relationships": sorted(relationships, key=lambda relationship: relationship["unique-id"]),
    }
    sidecar = [
        CalmRelationshipBinding(id=identity, **key.model_dump())
        for key, identity in sorted(identities.items(), key=lambda item: item[1])
    ]
    return CalmProjection(architecture, CalmRelationshipMap(relationships=tuple(sidecar)))


def render(spec: ArchSpec) -> str:
    """Render a snapshot using deterministic IDs for newly seen relationships."""
    return project(spec).to_json()
