"""What a model gets of a design, and what Cloudwright puts back into the answer to an edit.

A model can leave things out of an answer, so an omission is not a removal. A null is one.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from cloudwright.catalog.store import is_gcp_region
from cloudwright.deployment_regions import gcp_provider_region
from cloudwright.errors import SpecValueError
from cloudwright.exporter.terraform import module_components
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
_TEXT = re.compile(
    r"\b(?:descri\w*|purposes?|notes?|texts?|wording|explain\w*|explanations?|document\w*)\b", re.IGNORECASE
)
_ONE_OF_A_KIND = {"vpc", "subnet", "region", "account"}
_ALSO = re.compile(r"\b(?:also|another|too|as well|additional|extra|both)\b", re.IGNORECASE)
# "Add a second database link" asks for one more link. "Add TLS to the link" and "Add a cache" do not.
_ADD_LINK = re.compile(
    r"\b(?:add(?:s|ing)?|another|additional|extra|second|third)"
    r"(?:[ -]+(?!(?:to|on|in|for|of|from|between|with|and|that|which)\b)\w+){0,3}?"
    r"[ -]+(?:connections?|links?|ports?|listeners?|checks?)\b",
    re.IGNORECASE,
)
_REPLACE = re.compile(r"\b(?:replac\w*|swap\w*|switch\w*|instead)\b", re.IGNORECASE)
_MOVE = re.compile(r"\b(?:mov(?:e|es|ed|ing)|relocat\w*|transfer\w*|migrat\w*)\b", re.IGNORECASE)
# Cloudwright computes these again for the new design.
_COMPUTED = {"requirements", "design_pricing", "critique", "cost_stale", "template_name", "template_confidence"}
_SHOWN_TEXT = set().union(
    *_SAME_VALUE,
    _MEMORY_MB,
    _PLACES,
    INSTANCE_COUNTS,
    PRICING_QUANTITIES,
    "access_tier availability_type billing_mode cidr cidr_block compute_type cpu database_version engine".split(),
    "engine_version launch_type memory model runtime storage_class version volume_type".split(),
)
_SECRET_NAME = re.compile(r"pass|pwd|secret|token|cred|auth|key|pin|otp|mfa|code", re.IGNORECASE)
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
    config = {"__all__": {"config"}}
    hidden = {"metadata": True, "history": True, "alternatives": {"__all__": {"spec"}}}
    data = spec.model_dump(
        mode="json", exclude_none=True, exclude=hidden | {"components": config, "boundaries": config}
    )
    for group in ("components", "boundaries"):
        for part, shown in zip(getattr(spec, group), data[group], strict=True):
            shown["config"] = shown_settings(part.config)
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


def match_links(old: list[Connection], new: list[Connection], *, adds: bool = False) -> dict[int, int]:
    """Find the old link of each new one. Only links between the same two parts can match, and each link matches once.

    Two equally good matches are no match. The old links then stay, so an unclear answer does not lose one.
    ``adds`` says that the user asked for one more link, so a different label, port or protocol marks a new link.
    """
    groups: dict[tuple[str, str], tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
    for side, links in enumerate((old, new)):
        for number, link in enumerate(links):
            groups[link.source, link.target][side].append(number)
    found: dict[int, int] = {}
    for olds, news in groups.values():
        if not olds or not news:
            continue
        if len(olds) == len(news) == 1:
            b, a = olds[0], news[0]
            if not adds or _likeness(old[b], new[a], adds=True) is not None:
                found[a] = b
            continue
        scores = {(b, a): _likeness(old[b], new[a], adds=adds) for b in olds for a in news}
        free, waiting = set(olds), set(news)
        for score in sorted({score for score in scores.values() if score is not None}, reverse=True):
            best = [(b, a) for (b, a), value in scores.items() if value == score and b in free and a in waiting]
            old_signs, new_signs = defaultdict(set), defaultdict(set)
            for b, a in best:
                old_signs[a].add(_sign(old[b]))
                new_signs[b].add(_sign(new[a]))
            for b, a in best:
                if len(old_signs[a]) > 1 or len(new_signs[b]) > 1:
                    waiting.discard(a)
                elif b in free and a in waiting:
                    found[a] = b
                    free.discard(b)
                    waiting.discard(a)
    return found


def _sign(link: Connection) -> tuple[str, str, int | None]:
    return link.label, (link.protocol or "").upper(), link.port


def _likeness(old: Connection, new: Connection, *, adds: bool) -> int | None:
    """The port is the surest sign, then the label, then the protocol. An empty field says nothing."""
    (old_label, old_protocol, old_port), (label, protocol, port) = _sign(old), _sign(new)
    other_label = bool(label and old_label and label != old_label)
    other_port = port is not None and old_port is not None and port != old_port
    other_protocol = bool(protocol and old_protocol and protocol != old_protocol)
    if adds and (other_label or other_port or other_protocol):
        return None
    return (
        8 * (_sign(old) == _sign(new))
        + 4 * (port is not None and port == old_port)
        - 4 * other_port
        + 2 * bool(label and label == old_label)
        + bool(protocol and protocol == old_protocol)
    )


def keep_links(
    known: list[Connection], links: list[Connection], fields: Iterable[str], *, adds: bool = False
) -> list[Connection]:
    """Fill the empty fields of each link from its old one."""
    looks = Counter((_pair(link), _sign(link)) for link in known)
    filled = list(links)
    for number, old in match_links(known, links, adds=adds).items():
        if looks[_pair(known[old]), _sign(known[old])] > 1:
            continue  # Two old links look the same, so nothing says whose volume this is.
        empty = {name: getattr(known[old], name) for name in fields if getattr(links[number], name) in (None, "")}
        filled[number] = links[number].model_copy(update=empty)
    return filled


def _shape(part: Component) -> tuple[str, str, str, str]:
    return part.id, _plain(part.service), part.provider.lower(), repr(part.config)


def _end_modules(metadata: dict[str, Any], changed: set[str]) -> dict[str, Any]:
    """An approved module describes its old components. If one of them changes, an export uses the component itself."""
    modules = metadata.get("modules")
    instances = modules.get("instances") if isinstance(modules, dict) else None
    if not isinstance(instances, dict):
        return metadata
    marked = {}
    for name, module in instances.items():
        parts = module.get("component_ids") if isinstance(module, dict) else None
        ended = isinstance(parts, list) and any(part in changed for part in parts if isinstance(part, str))
        marked[name] = {**module, "partial": True} if ended else module
    return {**metadata, "modules": {**modules, "instances": marked}}


def _pair(link: Connection) -> tuple[str, str]:
    return link.source, link.target


def _plain(service: object) -> str:
    # The parser can rename a service, for example "postgres" or "aws_rds" to "rds".
    return re.sub(r"^(?:aws|gcp|azure|google)_", "", SERVICE_NORMALIZATION.get(str(service), str(service)))


@dataclass
class Edit:
    """The design before an edit, and what the user asked for."""

    before: ArchSpec
    instruction: str = ""
    # A large edit has two model steps, and the second one often rewords the text of each component.
    large: bool = False
    # The components that the answer left out and the user did not remove.
    restored: list[str] = field(default_factory=list)
    # The settings that the answer removes from each old component and boundary, by group and id.
    _nulls: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    @property
    def adds(self) -> bool:
        return bool(_ADD_LINK.search(self.instruction))

    def complete(self, data: dict[str, Any]) -> dict[str, Any]:
        """Fill what the answer leaves out, except for settings. ``keep`` puts those back after the checks."""
        names = {"name", "provider", "region", "connections", "boundaries"}
        if not data.keys() & {*names, "components"}:
            raise SpecValueError("The model did not return a design. Try the edit again.")
        # The parser can print a boundary in a warning, so it does not get the old settings.
        hidden = {"boundaries": {"__all__": {"config"}}}
        whole = self.before.model_dump(include=names, exclude=hidden, exclude_none=True)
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
        # A null parent takes a boundary out of its parent. Another empty field keeps the old value.
        given = {name: value for name, value in part.items() if value != "" and (value is not None or name == "parent")}
        return {**old, **given, "config": config}

    def keep(self, parsed: ArchSpec, checked: ArchSpec, *, encrypt: bool) -> ArchSpec:
        """Keep what the edit did not change. ``checked`` has the safe defaults, which only a new part gets."""
        left, computed = [], _COMPUTED
        if parsed.region != self.before.region:
            left = [self.before.region]
            if is_gcp_region(parsed.region):
                # A design keeps the AWS default region until someone sets one, so a Google part has its own region.
                left.append(gcp_provider_region(self.before))
                computed = _COMPUTED | {"gcp_region"}
        old_parts = {part.id: part for part in self.before.components if ("components", part.id) in self._nulls}
        components = []
        for part, safe in zip(parsed.components, checked.components, strict=True):
            if old := old_parts.get(part.id):
                config = self._keep_settings(old, part, self._nulls["components", part.id], left)
                # An edit cannot turn encryption off.
                config |= {
                    name: old.config[name] for name in _ENCRYPTION if old.config.get(name) and not config.get(name)
                }
                safe = part.model_copy(update={"config": config})
                same = (part.label, part.tier, config) == (old.label, old.tier, old.config)
                if self.large and same and not _TEXT.search(self.instruction):
                    safe.description = old.description
            components.append(safe)
        same = {_shape(part) for part in components}
        changed = {part.id for part in self.before.components if _shape(part) not in same}
        metadata = {name: value for name, value in self.before.metadata.items() if name not in computed}
        metadata = _end_modules(metadata, changed)
        if encrypt:  # The design lists a framework such as HIPAA.
            # An export uses the module and not these settings, so the design must not say that they are on.
            fixed = module_components(checked.model_copy(update={"components": components, "metadata": metadata}))
            components = [
                part.model_copy(update={"config": {**part.config, "encryption": True}})
                if part.service in DATA_STORE_SERVICES and part.id not in fixed and not part.config.get("encryption")
                else part
                for part in components
            ]
        return checked.model_copy(
            update={
                "components": components,
                "connections": self._keep_connections(checked.connections, components),
                "boundaries": self._keep_boundaries(checked.boundaries, {part.id for part in components}),
                "metadata": {**metadata, **checked.metadata},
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

        found = {*match_links(old, links, adds=self.adds).values()}
        missing = [link for number, link in enumerate(old) if number not in found and {*_pair(link)} <= present]
        now = steps(links)
        known = now & steps(old)
        routes = {part: reached(part, now) - reached(part, known) for part in {link.source for link in missing}}
        return links + [link for link in missing if link.target not in routes[link.source]]

    def _keep_boundaries(self, groups: list[Boundary], present: set[str]) -> list[Boundary]:
        """Restore omitted boundaries unless their components were removed or moved to a boundary of the same kind."""
        old = {group.id: group for group in self.before.boundaries}
        were = {(group.id, part) for group in old.values() for part in group.component_ids}
        # A component can be in many security groups and zones, so only the request can take it out of one.
        replaced = _REPLACE.search(self.instruction)
        moved = replaced or _MOVE.search(self.instruction) or not _ALSO.search(self.instruction)
        placed = {
            (group.kind, part)
            for group in groups
            if (moved if group.kind in _ONE_OF_A_KIND else replaced)
            for part in group.component_ids
            if (group.id, part) not in were
        }
        kept = []
        for group in groups:
            if match := old.pop(group.id, None):
                lost = {*match.component_ids} & {*self.restored} - {*group.component_ids}
                inside = [part for part in match.component_ids if part in lost and (group.kind, part) not in placed]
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
        self, old: Component | Boundary, new: Component | Boundary, nulls: set[str], left: Iterable[object] = ()
    ) -> dict[str, Any]:
        """Keep each old setting. It goes for a null, for a new value of the same setting, or with a region it left."""
        given = {name: value for name, value in new.config.items() if value is not None}
        changed = {name: value for name, value in given.items() if name not in old.config or old.config[name] != value}
        linked = {name: value for name, value in changed.items() if name in _LINKED}
        # The old region, or a zone in it.
        places = re.compile("|".join(rf"{re.escape(str(region))}(?:-?[a-z])?" for region in left) or r"(?!)")
        # A model can fill each name that it does not use with a null. Such a null means nothing.
        used = {name for name in nulls if name in old.config}
        result = {}
        for name, value in old.config.items():
            follows, new_value = _follow(name, linked) if name in _LINKED else (False, None)
            if name in changed:
                result[name] = changed[name]
            elif follows:
                if new_value is not None:
                    result[name] = new_value
            elif name in _PLACES and places.fullmatch(str(value)):
                continue
            elif not used & _same_value(name):
                result[name] = value
        result |= changed
        counts = [name for name in changed if name in _COUNTS]
        if counts and "initial_node_count" in old.config and "initial_node_count" not in result:
            result.setdefault("node_count", changed[counts[0]])  # The GKE export does not read "count".
        return result


def _same_value(name: str) -> set[str]:
    """The setting and its other names."""
    return {name}.union(*(group for group in (*_SAME_VALUE, _MEMORY_MB.keys()) if name in group))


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
