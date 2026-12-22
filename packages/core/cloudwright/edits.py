"""What a model gets of a design in an edit, and what Cloudwright puts back into its answer."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from cloudwright.logging import get_logger
from cloudwright.prompts import SERVICE_NORMALIZATION
from cloudwright.quantities import INSTANCE_COUNTS, PRICING_QUANTITIES
from cloudwright.spec import ArchSpec, Component, Connection

log = get_logger(__name__)

# Each group holds the names of one setting. If an edit sets one name, the old value under another name goes.
_SAME_SETTING = tuple(
    set(names.split())
    for names in (
        "count desired_count initial_node_count instance_count node_count num_cache_nodes num_nodes num_workers",
        "instance_type machine_type instance_class node_type node_type_id node_instance_type size vm_size tier sku "
        "sku_name cluster_size workload_size",
        "storage_gb allocated_storage size_gb",
        "memory memory_gb memory_mb memory_size_gb",
        "region zone location",
        "multi_az availability_type",
        "billing_mode read_capacity write_capacity",
    )
)
_SHOWN_TEXT = set().union(
    *_SAME_SETTING,
    INSTANCE_COUNTS,
    PRICING_QUANTITIES,
    "access_tier compute_type cpu database_version engine engine_version launch_type model runtime storage_class".split(),
    "version volume_type".split(),
)
_REMOVE_WORDS = ("remove", "delete", "drop", "eliminate", "get rid of")
_SECRET_NAME = re.compile(r"pass|pwd|secret|token|cred|key|(?:^|_)pin(?:_|$)", re.IGNORECASE)
_TAKES_AWAY = re.compile(
    r"\b(?:remove|delete|drop|eliminate|get rid of|turn off|switch off|disable|without|unset|clear|no longer)\b",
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


def keep_original(
    before: ArchSpec, data: dict, parsed: ArchSpec, checked: ArchSpec, instruction: str, encrypt: bool
) -> ArchSpec:
    """Keep what an edit did not change. ``checked`` has the safe defaults, which only a new part gets."""
    originals = {part.id: part for part in before.components}
    answers = {part["id"]: part for part in data.get("components", [])}
    components = []
    for part, safe in zip(parsed.components, checked.components, strict=True):
        old, answer = originals.get(part.id), answers[part.id]
        if old is None or not _same_service(old, part, answer):
            components.append(safe)
            continue
        config = _keep_settings(old.config, part.config, takes_away=bool(_TAKES_AWAY.search(instruction)))
        # An edit cannot turn encryption off, and a framework such as HIPAA turns it on.
        if (encrypt or old.config.get("encryption")) and "encryption" in safe.config:
            config["encryption"] = safe.config["encryption"]
        missing = {name for name in ("label", "tier", "description") if answer.get(name) in (None, "")}
        components.append(part.model_copy(update={**{name: getattr(old, name) for name in missing}, "config": config}))
    # The exports read these two. A new region in the edit replaces the saved Google region.
    names = {"gcp_project", "gcp_region"} if parsed.region == before.region else {"gcp_project"}
    places = {name: before.metadata[name] for name in names if name in before.metadata}
    return checked.model_copy(update={"components": components, "metadata": {**places, **checked.metadata}})


def restore_parts(before: ArchSpec, updated: ArchSpec, instruction: str) -> ArchSpec:
    """Put back each component that the model left out without a request to remove one, with its links and groups."""
    lost = {part.id for part in before.components} - {part.id for part in updated.components}
    if not lost or any(word in instruction.lower() for word in _REMOVE_WORDS):
        return updated
    log.warning("Restored %d dropped components: %s", len(lost), lost)
    components = [*updated.components, *(part for part in before.components if part.id in lost)]
    present = {part.id for part in components}
    ends = [({link.source, link.target}, link) for link in before.connections]
    links = [link for pair, link in ends if pair & lost and pair <= present]
    inside = {group.id: [part for part in group.component_ids if part in lost] for group in before.boundaries}
    boundaries = [
        group.model_copy(update={"component_ids": [*group.component_ids, *inside.get(group.id, [])]})
        for group in updated.boundaries
    ]
    return updated.model_copy(
        update={"components": components, "connections": [*updated.connections, *links], "boundaries": boundaries}
    )


def _same_service(old: Component, part: Component, answer: dict) -> bool:
    # The parser can rename a service, for example "postgres" to "rds".
    names = {part.service, answer.get("service") or answer.get("type") or answer.get("service_key")}
    known = {old.service, SERVICE_NORMALIZATION.get(old.service, old.service)}
    return old.provider.lower() == part.provider.lower() and not known.isdisjoint(names)


def _keep_settings(old: dict[str, Any], new: dict[str, Any], *, takes_away: bool) -> dict[str, Any]:
    """Add each old setting that the model did not get, or left out without a reason."""
    shown = shown_settings(old)
    changed = {name for name, value in new.items() if name not in shown or shown[name] != value}
    replaced = set().union(*(group for group in _SAME_SETTING if group & changed))
    kept = {
        name: value
        for name, value in old.items()
        if name in new or name not in shown or not (takes_away or name in replaced)
    }
    return {**kept, **new}


def keep_links(
    known: list[Connection],
    links: list[Connection],
    fields: tuple[str, ...] = ("label", "protocol", "port", "estimated_monthly_gb", "kind"),
) -> list[Connection]:
    """Fill the empty fields of a link from the old one, if one link joins the two parts before and after."""
    before, now = (Counter((link.source, link.target) for link in group) for group in (known, links))
    old = {pair: link for link in known if before[pair := (link.source, link.target)] == now[pair] == 1}
    filled = []
    for link in links:
        if match := old.get((link.source, link.target)):
            empty = {name: getattr(match, name) for name in fields if getattr(link, name) in (None, "")}
            link = link.model_copy(update=empty)
        filled.append(link)
    return filled
