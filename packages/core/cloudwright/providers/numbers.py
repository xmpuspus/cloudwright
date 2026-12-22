"""Read numbers from a component config, for exports and prices."""

import re

_NUMBER_TEXT = re.compile(r"\s*([0-9]{1,15})(\.[0-9]{1,6})?\s*")


def read_number(value: object) -> object:
    """Return the number in a text such as "3". Models and hand-written YAML often quote one.

    Any other value stays the same, so the caller can refuse it.
    """
    match = _NUMBER_TEXT.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return value
    return float(match[0]) if match[2] else int(match[1])
