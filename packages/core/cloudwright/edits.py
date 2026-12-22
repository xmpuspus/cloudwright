"""What a model gets of a design, and what Cloudwright puts back into the answer to an edit.

A model can leave things out of an answer, so an omission is not a removal. A null is one.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from cloudwright.logging import get_logger
from cloudwright.prompts import DATA_STORE_SERVICES, SERVICE_NORMALIZATION
from cloudwright.quantities import INSTANCE_COUNTS, PRICING_QUANTITIES
from cloudwright.spec import ArchSpec, Boundary, Component, Connection

log = get_logger(__name__)


def _groups(*lines: str) -> tuple[set[str], ...]:
    return tuple(set(line.split()) for line in lines)


# Names for the same value. An export reads only one of them, so an edit under a new name sets the old name too.
_SAME_VALUE = _groups(
    "count desired_count instance_count node_count num_cache_nodes num_nodes num_workers",
    "instance_type machine_type instance_class node_type node_type_id node_instance_type size vm_size",
    "tier sku sku_name instance_class",
    "storage_gb allocated_storage size_gb",
    "memory_gb memory_size_gb",
    "cluster_size workload_size size",
)
# Names with another unit or form. If an edit uses a new name, the old one goes.
_SAME_MEANING = _groups(
    "initial_node_count count desired_count instance_count node_count num_nodes",
    "memory memory_gb memory_mb memory_size_gb",
    "multi_az availability_type",
)
_PLACES = {"region", "zone", "location"}
_CAPACITY = {"read_capacity", "write_capacity"}
_SHOWN_TEXT = set().union(
    *_SAME_VALUE,
    *_SAME_MEANING,
    _PLACES,
    INSTANCE_COUNTS,
    PRICING_QUANTITIES,
    "access_tier billing_mode cidr cidr_block compute_type cpu database_version engine engine_version".split(),
    "launch_type model runtime storage_class version volume_type".split(),
)
_SECRET_NAME = re.compile(r"pass|pwd|secret|token|cred|key|pin|otp|code", re.IGNORECASE)
_REMOVE_WORDS = ("remove", "delete", "drop", "eliminate", "get rid of")
_TAKES_AWAY = re.compile(
    r"\b(?:remove|delete|drop|eliminate|get rid of|turn off|switch off|disable|disconnect|stop|unset|clear|no longer)\b",
    re.IGNORECASE,
)


def shown_settings(config: dict[str, Any]) -> dict[str, Any]:
    """The settings that go to a model: numbers, switches and known texts. Any other text can be a password."""
    return {
        name: value
        for name, value in config.items()
        if (isinstance(value, bool | int | float) and not _SECRET_NAME.search(name))
        or (isinstance(value, str) and name in _SHOWN_TEXT)
    }


def model_view(spec: ArchSpec) -> dict[str, Any]:
    """The design as a model gets it, without the places that can hold a password."""
    hidden = {"metadata": True, "history": True, "alternatives": {"__all__": {"spec"}}}
    data = spec.model_dump(mode="json", exclude_none=True, exclude=hidden)
    for part in [*data["components"], *data["boundaries"]]:
        part["config"] = shown_settings(part["config"])
    return data


def reached(start: str, links: Iterable[tuple[str, str]]) -> set[str]:
    """Return the part and each part that its connections lead to."""
    following = defaultdict(set)
    for source, target in links:
        following[source].add(target)
    found, waiting = {start}, [start]
    while waiting:
        new = following[waiting.pop()] - found
        found |= new
        waiting += new
    return found


def keep_links(known: list[Connection], links: list[Connection], fields: Iterable[str]) -> list[Connection]:
    """Fill the empty fields of a link from the old one, if its two parts and its label, or its two parts, name one."""
    matches: dict[tuple[str, ...], Connection] = {}
    for key in (_pair, _labelled):
        before, now = (Counter(key(link) for link in group) for group in (known, links))
        matches |= {key(link): link for link in known if before[key(link)] == now[key(link)] == 1}
    filled = []
    for link in links:
        if match := matches.get(_labelled(link)) or matches.get(_pair(link)):
            link = link.model_copy(
                update={name: getattr(match, name) for name in fields if getattr(link, name) in (None, "")}
            )
        filled.append(link)
    return filled


def _pair(link: Connection) -> tuple[str, str]:
    return link.source, link.target


def _labelled(link: Connection) -> tuple[str, str, str]:
    return link.source, link.target, link.label


def _plain(service: object) -> str:
    # The parser can rename a service, for example "postgres" or "aws_rds" to "rds".
    return re.sub(r"^(?:aws|gcp|azure|google)_", "", SERVICE_NORMALIZATION.get(str(service), str(service)))


@dataclass
class Edit:
    """The design before an edit, and what the user asked for."""

    before: ArchSpec
    instruction: str = ""
    restored: bool = False  # The answer left out a component that the user did not remove.
    # The settings that the answer removes from each old component and boundary, by group and id.
    _nulls: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    def complete(self, data: dict[str, Any]) -> dict[str, Any]:
        """Fill what the answer leaves out, except for settings. ``keep`` puts those back after the checks."""
        names = {"name", "provider", "region", "connections", "boundaries"}
        whole = self.before.model_dump(include=names, exclude_none=True)
        data = {**whole, **{name: value for name, value in data.items() if value is not None}}
        for group, olds in (("components", self.before.components), ("boundaries", self.before.boundaries)):
            known = {part.id: part.model_dump(exclude={"config"}) for part in olds}
            data[group] = [self._complete_part(group, known, part) for part in data.get(group, [])]
        return data

    def _complete_part(self, group: str, known: dict[str, dict[str, Any]], part: dict[str, Any]) -> dict[str, Any]:
        old = known.get(str(part.get("id")))
        if old is None or not _is_same(old, part):
            return part
        config = part.get("config") or {}
        # The parser refuses a config of another type.
        settings = config.items() if isinstance(config, dict) else ()
        self._nulls[group, old["id"]] = {name for name, value in settings if value is None}
        given = {name: value for name, value in part.items() if value is not None and value != ""}
        return {**old, **given, "config": config}

    def keep(self, parsed: ArchSpec, checked: ArchSpec, *, encrypt: bool) -> ArchSpec:
        """Keep what the edit did not change. ``checked`` has the safe defaults, which only a new part gets."""
        moved = parsed.region != self.before.region
        old_parts = {part.id: part for part in self.before.components if ("components", part.id) in self._nulls}
        components = []
        for part, safe in zip(parsed.components, checked.components, strict=True):
            if old := old_parts.get(part.id):
                config = self._keep_settings(old, part, self._nulls["components", part.id], moved=moved)
                if old.config.get("encryption"):
                    config["encryption"] = old.config["encryption"]  # An edit cannot turn encryption off.
                safe = part.model_copy(update={"config": config})
            components.append(safe)
        lost = self._lost_parts(components)
        self.restored = bool(lost)
        components += lost
        if encrypt:  # The design lists a framework such as HIPAA.
            components = [
                part.model_copy(update={"config": {**part.config, "encryption": True}})
                if part.service in DATA_STORE_SERVICES and not part.config.get("encryption")
                else part
                for part in components
            ]
        # The exports read these two. A new region in the edit replaces the saved Google region.
        names = {"gcp_project"} if moved else {"gcp_project", "gcp_region"}
        places = {name: self.before.metadata[name] for name in names if name in self.before.metadata}
        return checked.model_copy(
            update={
                "components": components,
                "connections": self._keep_connections(checked.connections, {part.id for part in components}),
                "boundaries": self._keep_boundaries(checked.boundaries, {part.id for part in lost}),
                "metadata": {**places, **checked.metadata},
            }
        )

    def _lost_parts(self, components: list[Component]) -> list[Component]:
        present = {part.id for part in components}
        lost = [part for part in self.before.components if part.id not in present]
        if not lost or any(word in self.instruction.lower() for word in _REMOVE_WORDS):
            return []
        log.warning("Restored %d dropped components: %s", len(lost), [part.id for part in lost])
        return lost

    def _keep_connections(self, links: list[Connection], present: set[str]) -> list[Connection]:
        """Put back each link that the answer left out, unless the two parts now connect in another way."""
        removes_part = any(part.id not in present for part in self.before.components)
        if _TAKES_AWAY.search(self.instruction) and not removes_part:
            return links  # The user can mean this link.
        now = {_pair(link) for link in links}
        # Two parts can also meet at a new part, as when a caller and a worker now share a queue.
        added = now - {_pair(link) for link in self.before.connections}
        added |= {(target, source) for source, target in added}
        missing = [link for link in self.before.connections if _pair(link) not in now and {*_pair(link)} <= present]
        return links + [
            link for link in missing if link.target not in reached(link.source, now) | reached(link.source, added)
        ]

    def _keep_boundaries(self, groups: list[Boundary], lost: set[str]) -> list[Boundary]:
        old = {group.id: group for group in self.before.boundaries}
        kept = []
        for group in groups:
            if match := old.pop(group.id, None):
                inside = [part for part in match.component_ids if part in lost and part not in group.component_ids]
                config = self._keep_settings(match, group, self._nulls.get(("boundaries", group.id), set()))
                group = group.model_copy(update={"config": config, "component_ids": [*group.component_ids, *inside]})
            kept.append(group)
        return kept if _TAKES_AWAY.search(self.instruction) else [*kept, *old.values()]

    def _keep_settings(
        self, old: Component | Boundary, new: Component | Boundary, nulls: set[str], *, moved: bool = False
    ) -> dict[str, Any]:
        given = new.config
        result = {
            name: value
            for name, value in old.config.items()
            if name in given or not (name in nulls or self._takes_away(name) or (moved and name in _PLACES))
        }
        for name, value in given.items():
            result[name] = value
            if name in old.config:
                continue
            same = set().union(*(group for group in _SAME_VALUE if name in group))
            near = set().union(*(group for group in _SAME_MEANING if name in group))
            for other in (same | near) & result.keys() - given.keys():
                if other in same:
                    result[other] = value
                else:
                    del result[other]
        if result.get("billing_mode") != old.config.get("billing_mode"):
            result = {name: value for name, value in result.items() if name in given or name not in _CAPACITY}
        return result

    def _takes_away(self, name: str) -> bool:
        """Tell if the request removes this setting by its name, as in "turn off multi-AZ"."""
        words = r"[\s_-]*".join(re.escape(word) for word in name.removesuffix("s").split("_"))
        mentioned = re.search(rf"\b{words}s?\b", self.instruction, re.IGNORECASE)
        return bool(mentioned and _TAKES_AWAY.search(self.instruction))


def _is_same(old: dict[str, Any], part: dict[str, Any]) -> bool:
    if "service" not in old:
        return True  # A boundary has only its id.
    service = part.get("service") or part.get("type") or part.get("service_key")
    provider = part.get("provider")
    return (not service or _plain(service) == _plain(old["service"])) and (
        not provider or str(provider).lower() == old["provider"].lower()
    )
