"""What a model gets of a design, and what Cloudwright puts back into the answer to an edit.

A model can leave things out of an answer, so an omission is not a removal. A null is one.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from cloudwright.deployment_regions import gcp_provider_region
from cloudwright.errors import SpecValueError
from cloudwright.logging import get_logger
from cloudwright.prompts import DATA_STORE_SERVICES, SERVICE_NORMALIZATION
from cloudwright.quantities import INSTANCE_COUNTS, PRICING_QUANTITIES
from cloudwright.spec import ArchSpec, Boundary, Component, Connection

log = get_logger(__name__)


_COUNTS = set("count desired_count instance_count node_count num_cache_nodes num_nodes num_workers".split())
# Names for the same value. An export reads only one of them, so a new value under one name goes to the others too.
_SAME_VALUE = (
    _COUNTS,
    set("instance_type machine_type instance_class node_type node_type_id node_instance_type size vm_size".split()),
    {"tier", "instance_class"},
    {"sku", "sku_name"},
    {"storage_gb", "allocated_storage", "size_gb"},
    {"cluster_size", "workload_size", "size"},
)
_MEMORY_MB = {"memory_mb": 1, "memory_gb": 1024, "memory_size_gb": 1024}
# Settings with another meaning or form, and the names whose new value replaces them.
_REPLACED_BY = (
    ({"initial_node_count"}, _COUNTS),
    (_COUNTS, {"initial_node_count"}),
    ({"memory"}, _MEMORY_MB.keys()),
    (_MEMORY_MB.keys(), {"memory"}),
    ({"multi_az"}, {"availability_type"}),
    ({"availability_type"}, {"multi_az"}),
    ({"read_capacity", "write_capacity"}, {"billing_mode"}),
)
_LINKED = set().union(*_SAME_VALUE, _MEMORY_MB, *(olds | news for olds, news in _REPLACED_BY))
_PLACES = {"region", "zone", "location"}
_ENCRYPTION = ("encryption", "encryption_at_rest", "storage_encrypted")
_QUEUES = {"sqs", "sns", "kinesis", "eventbridge", "pub_sub", "service_bus", "event_hubs"}
_SHOWN_TEXT = set().union(
    *_SAME_VALUE,
    _MEMORY_MB,
    _PLACES,
    INSTANCE_COUNTS,
    PRICING_QUANTITIES,
    "access_tier availability_type billing_mode cidr cidr_block compute_type cpu database_version engine".split(),
    "engine_version launch_type memory model runtime storage_class version volume_type".split(),
)
_SECRET_NAME = re.compile(r"pass|pwd|secret|token|cred|auth|key|pin|otp|code", re.IGNORECASE)
_REMOVE_WORDS = ("remove", "delete", "drop", "eliminate", "get rid of")
_CUT = re.compile(r"\b(?:remove|delete|drop|eliminate|get rid of|cut|stop|no longer)\b", re.IGNORECASE)
_LINK = re.compile(r"\b(?:connections?|links?|edges?|traffic|access|calls?|talk|talking|directly)\b", re.IGNORECASE)
_GROUP = re.compile(r"\b(?:boundary|boundaries|vpcs?|subnets?|networks?|zones?|groups?)\b", re.IGNORECASE)


def shown_settings(config: dict[str, Any]) -> dict[str, Any]:
    """The settings that go to a model: numbers, switches and known texts. Any other text can be a password."""
    return {
        name: value
        for name, value in config.items()
        if isinstance(value, bool)
        or (isinstance(value, int | float) and not _SECRET_NAME.search(name))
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
    # The components that the answer left out and the user did not remove.
    restored: list[str] = field(default_factory=list)
    # The settings that the answer removes from each old component and boundary, by group and id.
    _nulls: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    def complete(self, data: dict[str, Any]) -> dict[str, Any]:
        """Fill what the answer leaves out, except for settings. ``keep`` puts those back after the checks."""
        names = {"name", "provider", "region", "connections", "boundaries"}
        if not data.keys() & {*names, "components"}:
            raise SpecValueError("The model did not return a design. Try the edit again.")
        whole = self.before.model_dump(include=names, exclude_none=True)
        data = {**whole, **{name: value for name, value in data.items() if value is not None}}
        given = data.get("components") or []
        # An answer without components does not remove each of them.
        if not given or not any(word in self.instruction.lower() for word in _REMOVE_WORDS):
            present = {str(part.get("id")) for part in given}
            self.restored = [part.id for part in self.before.components if part.id not in present]
            data["components"] = [*given, *({"id": name} for name in self.restored)]
        if self.restored:
            log.warning("Restored %d dropped components: %s", len(self.restored), self.restored)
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
                # An edit cannot turn encryption off.
                config |= {
                    name: old.config[name] for name in _ENCRYPTION if old.config.get(name) and not config.get(name)
                }
                safe = part.model_copy(update={"config": config})
            components.append(safe)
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
                "connections": self._keep_connections(checked.connections, components),
                "boundaries": self._keep_boundaries(checked.boundaries, {part.id for part in components}),
                "metadata": {**places, **checked.metadata},
            }
        )

    def _keep_connections(self, links: list[Connection], components: list[Component]) -> list[Connection]:
        """Put back each link that the answer left out, unless a new link gives its two parts another route."""
        text, old = self.instruction, self.before.connections
        if re.search(r"\bdisconnect", text, re.IGNORECASE) or (_CUT.search(text) and _LINK.search(text)):
            return links  # The user asked to remove a link.
        present = {part.id for part in components}
        queues = {part.id for part in components if part.service in _QUEUES}

        def steps(links: list[Connection]) -> set[tuple[str, str]]:
            # A link from a worker to its queue can also mean that the worker reads from the queue.
            pairs = {_pair(link) for link in links}
            return pairs | {(target, source) for source, target in pairs if target in queues}

        labels, old_labels = ({_labelled(link) for link in group} for group in (links, old))
        missing = [link for link in old if _labelled(link) not in labels and {*_pair(link)} <= present]
        lost = Counter(_pair(link) for link in missing)
        # A new label can be a new name for an old link, but not for two of them.
        renamed = Counter(_pair(link) for link in links if _labelled(link) not in old_labels)
        now = steps(links)
        known = now & steps(old)
        routes = {part: reached(part, now) - reached(part, known) for part in {link.source for link in missing}}
        return links + [
            link
            for link in missing
            if renamed[_pair(link)] < lost[_pair(link)] and link.target not in routes[link.source]
        ]

    def _keep_boundaries(self, groups: list[Boundary], present: set[str]) -> list[Boundary]:
        """Put back each boundary that the answer left out, unless its parts are gone or in a new one of its kind."""
        old = {group.id: group for group in self.before.boundaries}
        placed = {(group.kind, part) for group in groups if group.id not in old for part in group.component_ids}
        kept = []
        for group in groups:
            if match := old.pop(group.id, None):
                lost = {*match.component_ids} & {*self.restored} - {*group.component_ids}
                inside = [part for part in match.component_ids if part in lost]
                config = self._keep_settings(match, group, self._nulls.get(("boundaries", group.id), set()))
                group = group.model_copy(update={"config": config, "component_ids": [*group.component_ids, *inside]})
            kept.append(group)
        if _CUT.search(self.instruction) and _GROUP.search(self.instruction):
            return kept  # The user asked to remove a boundary.
        inside = {
            group.id: [part for part in group.component_ids if part in present and (group.kind, part) not in placed]
            for group in old.values()
        }
        used = [*kept, *(group for group in old.values() if inside[group.id] or not group.component_ids)]
        # A boundary also stays for the boundaries in it.
        steps = [("", group.id) for group in used]
        steps += [(group.id, group.parent) for group in [*kept, *old.values()] if group.parent]
        used = reached("", steps)
        return kept + [
            group.model_copy(update={"component_ids": inside[group.id]}) for group in old.values() if group.id in used
        ]

    def _keep_settings(
        self, old: Component | Boundary, new: Component | Boundary, nulls: set[str], *, moved: bool = False
    ) -> dict[str, Any]:
        """Keep each old setting. It goes only for a null, for a new value of the same setting, or in a move."""
        given = {name: value for name, value in new.config.items() if value is not None}
        changed = {name: value for name, value in given.items() if name not in old.config or old.config[name] != value}
        linked = {name: value for name, value in changed.items() if name in _LINKED}
        # A design keeps the AWS default region until someone sets one, so a Google part has its own region.
        left = "|".join(re.escape(str(place)) for place in (self.before.region, gcp_provider_region(self.before)))
        result = {}
        for name, value in old.config.items():
            follows, new_value = _follow(name, linked) if name in _LINKED else (False, None)
            if name in changed:
                result[name] = changed[name]
            elif follows:
                if new_value is not None:
                    result[name] = new_value
            elif moved and name in _PLACES and re.fullmatch(rf"(?:{left})(?:-?[a-z])?", str(value)):
                continue  # The old region, or a zone in it.
            elif name in given or name not in nulls:
                result[name] = value
        result |= changed
        counts = [name for name in changed if name in _COUNTS]
        if counts and "initial_node_count" in old.config and "initial_node_count" not in result:
            result.setdefault("node_count", changed[counts[0]])  # The GKE export does not read "count".
        return result


def _follow(name: str, changed: dict[str, Any]) -> tuple[bool, Any]:
    """Tell if a change under another name also changes this setting, and to which value. None removes it."""
    for other, value in changed.items():
        if any({name, other} <= group for group in _SAME_VALUE):
            return True, value
        if {name, other} <= _MEMORY_MB.keys() and isinstance(value, int | float):
            amount = value * _MEMORY_MB[other] / _MEMORY_MB[name]
            return True, int(amount) if amount == int(amount) else amount
        if str(value).upper() == "PROVISIONED":
            continue  # This billing mode uses the capacities.
        if any(name in olds and other in news for olds, news in _REPLACED_BY):
            return True, None
    return False, None


def _is_same(old: dict[str, Any], part: dict[str, Any]) -> bool:
    if "service" not in old:
        return True  # A boundary has only its id.
    service = part.get("service") or part.get("type") or part.get("service_key")
    provider = part.get("provider")
    return (not service or _plain(service) == _plain(old["service"])) and (
        not provider or str(provider).lower() == old["provider"].lower()
    )
