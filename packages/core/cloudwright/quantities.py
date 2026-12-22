"""Read the settings of a component once, so exports, prices and checks see the same values."""

import re
from typing import Any

from cloudwright.errors import SpecValueError

# The settings that hold a number. Prices read the first group, and only exports or checks read the second one.
PRICING_QUANTITIES = {
    "allocated_storage",
    "avg_duration_ms",
    "count",
    "dbu_per_hour",
    "desired_count",
    "estimated_gb",
    "hosted_zones",
    "hours_per_month",
    "initial_node_count",
    "instance_count",
    "memory_gb",
    "memory_mb",
    "min_instances",
    "min_tasks",
    "monthly_active_users",
    "monthly_queries",
    "monthly_query_tb",
    "monthly_requests",
    "node_count",
    "num_nodes",
    "policies",
    "price_per_hour",
    "read_capacity",
    "rules",
    "shards",
    "storage_gb",
    "throughput_units",
    "write_capacity",
}
_OTHER_QUANTITIES = {"max_instances", "min_count", "num_cache_nodes", "replicas", "shard_count"}
_QUANTITIES = PRICING_QUANTITIES | _OTHER_QUANTITIES
# The settings that say how many instances, nodes or tasks a component has.
INSTANCE_COUNTS = {
    "count",
    "desired_count",
    "initial_node_count",
    "instance_count",
    "max_instances",
    "max_workers",
    "min_count",
    "min_instances",
    "min_tasks",
    "min_workers",
    "node_count",
    "num_cache_nodes",
    "num_nodes",
    "num_workers",
    "replicas",
    "shard_count",
    "shards",
}

_NUMBER_TEXT = re.compile(r"\s*([0-9]{1,15})(\.[0-9]{1,6})?\s*")


def _read_number(value: object) -> object:
    match = _NUMBER_TEXT.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return value
    return float(match[0]) if match[2] else int(match[1])


def whole_number(value: object, name: str) -> int:
    """Return a count or a size that an export can write, or refuse it."""
    if type(value) not in (int, float) or value < 0 or value % 1:
        raise SpecValueError(f"{name} must be a whole number, zero or more.")
    return int(value)


def read_settings(config: dict[str, Any]) -> dict[str, Any]:
    """Leave out a null and a blank text, and read a number in quotes.

    Models and hand-written YAML often write ``count: "3"``. A value such as "3 nodes" stays the same, so the code
    that needs a number can refuse it.
    """
    return {
        key: _read_number(value) if key in _QUANTITIES else value
        for key, value in config.items()
        if value is not None and not (isinstance(value, str) and not value.strip())
    }
