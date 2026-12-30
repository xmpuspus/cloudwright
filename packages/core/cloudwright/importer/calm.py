"""Recover a FINOS CALM source and map its selected topology without inferring infrastructure."""

from __future__ import annotations

import hashlib
import json
import os
import re
from base64 import b64decode, b64encode
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from cloudwright.registry import get_registry
from cloudwright.spec import CALM_UNMAPPED_SERVICE, ArchSpec, Component, Connection

_CALM_SCHEMA = "https://calm.finos.org/release/1.3/meta/calm.json"
_MAX_BYTES = 8 * 1024 * 1024
_SAFE_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,127}")
_NODE_TYPES = {"actor", "ecosystem", "system", "service", "database", "network", "ldap", "webclient", "data-asset"}
_KINDS = {"sync_request", "async_event", "stream", "replication", "batch"}
_PROFILE_SIZING = {
    "engine",
    "instance_class",
    "instance_type",
    "machine_type",
    "sku",
    "vm_size",
    "auto_scaling",
    "multi_az",
    "encryption",
    "backup",
    "point_in_time_recovery",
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
}


@dataclass(frozen=True)
class CalmImportResult:
    """A selected view, independent source bytes and an explicit projection report."""

    spec: ArchSpec
    original: bytes
    report: dict

    def supported_projection(self) -> ArchSpec:
        """Return an explicit mapped-only scope for recheck, pricing and export."""
        components = [row for row in self.spec.components if row.service != CALM_UNMAPPED_SERVICE]
        ids = {row.id for row in components}
        return self.spec.model_copy(
            update={
                "components": components,
                "connections": [row for row in self.spec.connections if row.source in ids and row.target in ids],
                "cost_estimate": None,
            }
        )


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def _finite_number(raw: str) -> float:
    value = float(raw)
    if not float("-inf") < value < float("inf"):
        raise ValueError("Nonfinite JSON number")
    return value


def _read(path: Path) -> tuple[bytes, dict]:
    with path.open("rb") as stream:
        raw = stream.read(_MAX_BYTES + 1)
    return raw, _decode(raw, path.name)


def _decode(raw: bytes, name: str) -> dict:
    if len(raw) > _MAX_BYTES:
        raise ValueError(f"{name} exceeds the 8 MiB CALM input limit")
    try:
        value = json.loads(
            raw, object_pairs_hook=_unique_object, parse_float=_finite_number, parse_constant=_finite_number
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid CALM JSON in {name}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"CALM JSON in {name} must contain an object")
    return value


def _schema(declared: object, schema_map: str | Path | None) -> dict:
    if declared == _CALM_SCHEMA:
        return {"uri": declared, "version": "1.3", "resolution": "base"}
    if schema_map is None or not isinstance(declared, str):
        raise ValueError(f"Unsupported CALM schema {declared!r}. Provide a local CALM 1.3 schema map for a pattern")
    path = Path(schema_map)
    _, aliases = _read(path)
    filename = aliases.get(declared)
    if not isinstance(filename, str):
        raise ValueError(f"Unsupported CALM schema {declared!r}. No local pattern is mapped")
    parent = path.resolve().parent
    pattern_path = (parent / filename).resolve()
    if not pattern_path.is_relative_to(parent) or Path(filename).is_absolute():
        raise ValueError("CALM pattern path must be relative to and contained in the schema map directory")
    raw, pattern = _read(pattern_path)
    canonical = pattern.get("$id")
    if pattern.get("$schema") != _CALM_SCHEMA or not isinstance(canonical, str) or aliases.get(canonical) != filename:
        raise ValueError("Local pattern must declare CALM 1.3 and its canonical ID in the schema map")
    return {
        "uri": declared,
        "version": "1.3",
        "resolution": "local-pattern",
        "pattern_id": canonical,
        "pattern_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _index(document: dict, field: str) -> dict[str, dict]:
    records = document.get(field, [])
    if not isinstance(records, list):
        raise ValueError(f"CALM {field} must be an array")
    result = {}
    for row in records:
        identifier = row.get("unique-id") if isinstance(row, dict) else None
        if not isinstance(identifier, str) or not _SAFE_ID.fullmatch(identifier):
            raise ValueError(f"CALM {field} requires a usable unique-id: {identifier!r}")
        if identifier in result:
            raise ValueError(f"Duplicate CALM {field} ID: {identifier}")
        result[identifier] = row
    return result


def _select(records: dict, ids: Collection[str] | None, category: str) -> set[str]:
    if ids is None:
        return set(records)
    chosen = set(ids)
    if unknown := chosen - records.keys():
        raise ValueError(f"Unknown CALM {category}: {', '.join(sorted(unknown))}")
    return chosen


def _profile(document: dict) -> dict:
    metadata = document.get("metadata")
    profile = metadata.get("cloudwright") if isinstance(metadata, dict) else None
    return profile if isinstance(profile, dict) else {}


def _node_mapping(row: dict, provider: str) -> tuple[str, str, dict]:
    service = row.get("service")
    role = row.get("role")
    provider = row.get("provider", provider)
    config = row.get("config", {})
    if not isinstance(provider, str) or not provider or not isinstance(config, dict):
        raise ValueError("CALM deployment mapping requires a provider name and object config")
    if service and role:
        raise ValueError("A CALM deployment mapping must choose a service or a non-deployment role")
    if service is None:
        if role is not None and (not isinstance(role, str) or not role):
            raise ValueError("CALM non-deployment role must be a non-empty string")
        return CALM_UNMAPPED_SERVICE, "non-deployment" if role else "unresolved", {}
    if not isinstance(service, str) or get_registry().get(provider, service) is None:
        raise ValueError(f"Unknown deployment service {service!r} for CALM mapping provider {provider!r}")
    return service, "mapped", config


def _connect(row: dict, endpoint_data: dict, interfaces: dict, profile: dict) -> tuple[Connection, list[dict]]:
    endpoints = [endpoint_data.get(side) for side in ("source", "destination")]
    if any(not isinstance(side, dict) or not isinstance(side.get("node"), str) for side in endpoints):
        raise ValueError(f"CALM connects relationship {row['unique-id']} requires source and destination nodes")
    source, destination = endpoints
    notes = []
    destination_ports = []
    for side in (source, destination):
        refs = side.get("interfaces", [])
        if side is destination and "destination_interface" in profile:
            refs = [*refs, profile["destination_interface"]] if isinstance(refs, list) else refs
        if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
            raise ValueError(f"CALM relationship {row['unique-id']} requires string interface references")
        for ref in dict.fromkeys(refs):
            interface = interfaces.get(side["node"], {}).get(ref)
            port = interface.get("port") if interface else None
            if type(port) is not int or not 0 <= port <= 65535:
                notes.append({"code": "unmapped-interface", "node": side["node"], "interface": ref})
            elif side is destination:
                destination_ports.append(port)
            else:
                notes.append({"code": "source-interface-retained", "node": side["node"], "interface": ref})
    port = profile.get("port")
    if port is None and len(set(destination_ports)) == 1:
        port = destination_ports[0]
    if port is None and len(set(destination_ports)) > 1:
        notes.append({"code": "ambiguous-destination-port", "node": destination["node"]})
    if port is not None and (type(port) is not int or not 0 <= port <= 65535):
        raise ValueError(f"Invalid CALM profile port for relationship {row['unique-id']}")
    kind = profile.get("kind")
    if kind is not None and (not isinstance(kind, str) or kind not in _KINDS):
        raise ValueError(f"Invalid CALM profile connection kind for relationship {row['unique-id']}")
    transfer = profile.get("estimated_monthly_gb")
    if transfer is not None and (type(transfer) not in (int, float) or transfer < 0):
        raise ValueError(f"Invalid CALM profile transfer volume for relationship {row['unique-id']}")
    label = profile.get("label", row.get("description", ""))
    protocol = profile.get("protocol", row.get("protocol"))
    if not isinstance(label, str) or (protocol is not None and not isinstance(protocol, str)):
        raise ValueError(f"Invalid CALM label or protocol for relationship {row['unique-id']}")
    return Connection(
        source=source["node"],
        target=destination["node"],
        label=label,
        protocol=protocol,
        port=port,
        kind=kind,
        estimated_monthly_gb=transfer,
    ), notes


def import_calm(
    source: str | Path,
    *,
    mapping: str | Path | None = None,
    schema_map: str | Path | None = None,
    node_ids: Collection[str] | None = None,
    relationship_ids: Collection[str] | None = None,
) -> CalmImportResult:
    """Read a CALM 1.3 architecture locally and produce a selected, loss-aware view."""
    path = Path(source)
    original, document = _read(path)
    mapping_raw, deployment = _read(Path(mapping)) if mapping is not None else (None, {})
    return _import_document(
        original, document, path.stem, deployment, mapping_raw, schema_map, node_ids, relationship_ids
    )


def import_calm_artifacts(
    original_base64: str,
    *,
    filename: str = "architecture.json",
    mapping: dict | None = None,
    node_ids: Collection[str] | None = None,
    relationship_ids: Collection[str] | None = None,
) -> dict:
    """Return the visible draft, recovery envelope, and supported projection to local clients."""
    if len(original_base64) > 4 * ((_MAX_BYTES + 2) // 3):
        raise ValueError("CALM document exceeds the 8 MiB input limit")
    if not filename or len(filename) > 255 or any(ch in filename for ch in "/\\\0\r\n"):
        raise ValueError("Supply a CALM filename without a directory")
    try:
        original = b64decode(original_base64, validate=True)
    except ValueError as exc:
        raise ValueError("CALM document must be valid base64") from exc
    document = _decode(original, filename)
    mapping_raw = (
        json.dumps(mapping, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if mapping is not None
        else None
    )
    if mapping_raw is not None and len(mapping_raw) > _MAX_BYTES:
        raise ValueError("CALM deployment mapping exceeds the 8 MiB input limit")
    schema_map = os.environ.get("CLOUDWRIGHT_CALM_IMPORT_SCHEMA_MAP")
    result = _import_document(
        original, document, Path(filename).stem, mapping or {}, mapping_raw, schema_map, node_ids, relationship_ids
    )
    return {
        "spec": result.spec.model_dump(mode="json"),
        "report": result.report,
        "supported_projection": result.supported_projection().model_dump(mode="json"),
        "original_base64": b64encode(result.original).decode("ascii"),
    }


def _import_document(
    original: bytes,
    document: dict,
    source_name: str,
    deployment: dict,
    mapping_raw: bytes | None,
    schema_map: str | Path | None,
    node_ids: Collection[str] | None,
    relationship_ids: Collection[str] | None,
) -> CalmImportResult:
    schema = _schema(document.get("$schema"), schema_map)
    nodes = _index(document, "nodes")
    relationships = _index(document, "relationships")
    if conflict := nodes.keys() & relationships.keys():
        raise ValueError(f"CALM node and relationship IDs collide: {', '.join(sorted(conflict))}")
    selected_nodes = _select(nodes, node_ids, "node IDs")
    if not selected_nodes:
        raise ValueError("At least one CALM node must be selected")
    selected_edges = _select(relationships, relationship_ids, "relationship IDs")
    profile = _profile(document)
    use_profile = profile.get("profile") == "1.0"
    provider = deployment.get("provider", profile.get("provider") if use_profile else None)
    region = deployment.get("region", profile.get("region") if use_profile else None)
    if provider is not None and (not isinstance(provider, str) or not provider):
        raise ValueError("CALM deployment provider must be a non-empty string")
    if region is not None and (not isinstance(region, str) or not region):
        raise ValueError("CALM deployment region must be a non-empty string")
    mapped_nodes = deployment.get("nodes", {})
    if not isinstance(mapped_nodes, dict) or any(not isinstance(row, dict) for row in mapped_nodes.values()):
        raise ValueError("CALM deployment mapping nodes must be an object of node mappings")
    if unknown := mapped_nodes.keys() - nodes.keys():
        raise ValueError(f"CALM deployment mapping contains unknown nodes: {', '.join(sorted(unknown))}")
    if any("service" in row for row in mapped_nodes.values()) and not (provider and region):
        raise ValueError("CALM deployment mappings require explicit provider and region")

    components = []
    node_report = []
    interfaces = {}
    for identifier, node in nodes.items():
        node_type = node.get("node-type")
        if not isinstance(node_type, str) or not node_type:
            raise ValueError(f"CALM node {identifier} requires a node-type")
        interfaces[identifier] = _index(node, "interfaces")
        node_profile = _profile(node) if use_profile else {}
        choice = mapped_nodes.get(identifier)
        mapping_source = "explicit" if choice is not None else None
        if choice is None and node_profile and provider and region:
            profile_config = node_profile.get("config", {})
            if not isinstance(profile_config, dict):
                raise ValueError(f"CALM profile config for {identifier} must be an object")
            choice = {
                **node_profile,
                "config": {key: value for key, value in profile_config.items() if key in _PROFILE_SIZING},
            }
            if node_profile.get("region") and node_profile["region"] != region:
                choice["config"]["region"] = node_profile["region"]
            mapping_source = "cloudwright-profile"
        choice = choice or {}
        included = identifier in selected_nodes
        service, status, config = (
            _node_mapping(choice, provider or "unmapped")
            if included
            else (
                CALM_UNMAPPED_SERVICE,
                "excluded",
                {},
            )
        )
        notes = []
        if node_type not in _NODE_TYPES:
            notes.append("unknown-node-type")
        if node.get("interfaces"):
            notes.append("interface-fields-retained-in-source")
        if status == "unresolved":
            notes.append("deployment-mapping-required")
        component_provider = choice.get("provider", provider) if status == "mapped" else None
        if component_provider and (not isinstance(component_provider, str) or component_provider != provider):
            raise ValueError(f"CALM node {identifier} requires the architecture deployment provider")
        if included:
            components.append(
                Component(
                    id=identifier,
                    service=service,
                    provider=component_provider or "unmapped",
                    label=node.get("name") or identifier,
                    description=node.get("description", ""),
                    tier=choice.get("tier", 2) if status == "mapped" else 2,
                    config=config,
                )
            )
        node_report.append(
            {
                "id": identifier,
                "node_type": node_type,
                "status": status,
                "role": choice.get("role"),
                "mapping_source": mapping_source,
                "service": service if status == "mapped" else None,
                "notes": notes,
                "authored": node,
            }
        )

    connections = []
    edge_report = []
    mapped_ids = {comp.id for comp in components if comp.service != CALM_UNMAPPED_SERVICE}
    for identifier, row in relationships.items():
        types = row.get("relationship-type")
        if not isinstance(types, dict) or len(types) != 1:
            raise ValueError(f"CALM relationship {identifier} requires one relationship type")
        kind, details = next(iter(types.items()))
        status = "excluded"
        notes = []
        endpoints = set()
        if identifier in selected_edges:
            status = "retained-in-source"
            if kind == "connects":
                if not isinstance(details, dict):
                    raise ValueError(f"Invalid CALM connects relationship {identifier}")
                connection, notes = _connect(row, details, interfaces, _profile(row) if use_profile else {})
                endpoints = {connection.source, connection.target}
                if missing := endpoints - nodes.keys():
                    raise ValueError(
                        f"CALM relationship {identifier} references unknown nodes: {', '.join(sorted(missing))}"
                    )
                if endpoints <= selected_nodes:
                    status = "projected"
                    connections.append(connection)
                elif relationship_ids is not None:
                    raise ValueError(f"Selected CALM relationship {identifier} requires selecting both endpoints")
                else:
                    status = "excluded-by-node-selection"
            elif kind == "deployed-in":
                container = details.get("container") if isinstance(details, dict) else None
                members = details.get("nodes") if isinstance(details, dict) else None
                if (
                    not isinstance(container, str)
                    or not isinstance(members, list)
                    or not members
                    or any(not isinstance(member, str) for member in members)
                ):
                    raise ValueError(f"CALM deployed-in relationship {identifier} requires a container and nodes")
                endpoints = {container, *members}
                if missing := endpoints - nodes.keys():
                    raise ValueError(
                        f"CALM relationship {identifier} references unknown nodes: {', '.join(sorted(missing))}"
                    )
                if not endpoints <= selected_nodes:
                    if relationship_ids is not None:
                        raise ValueError(
                            f"Selected CALM relationship {identifier} requires selecting its container and nodes"
                        )
                    status = "excluded-by-node-selection"
                notes.append({"code": "deployment-group-retained", "container": container, "nodes": members})
            else:
                notes.append({"code": "relationship-type-retained", "type": kind})
        edge_report.append(
            {
                "id": identifier,
                "type": kind,
                "status": status,
                "notes": notes,
                "authored": row,
                "in_supported_projection": status == "projected" and endpoints <= mapped_ids,
            }
        )

    source_sha = hashlib.sha256(original).hexdigest()
    name = profile.get("name") if use_profile else None
    spec = ArchSpec(
        name=name or source_name,
        provider=provider or "unmapped",
        region=region or "unmapped",
        components=components,
        connections=connections,
        metadata={"calm_import": {"source_sha256": source_sha, "schema": schema["uri"]}},
    )
    report = {
        "version": "1.0",
        "source_sha256": source_sha,
        "source_bytes": len(original),
        "schema": schema,
        "validation": "local-format-and-projection-checks",
        "control_evidence": "authored references only",
        "deployment": {
            "provider": provider,
            "region": region,
            "profile": deployment.get("profile", "1.0" if use_profile else None),
            "scope": deployment.get("scope"),
            "mapping_sha256": hashlib.sha256(mapping_raw).hexdigest() if mapping_raw is not None else None,
        },
        "nodes": node_report,
        "relationships": edge_report,
        "retained": {key: value for key, value in document.items() if key not in {"$schema", "nodes", "relationships"}},
    }
    return CalmImportResult(spec=spec, original=original, report=report)
