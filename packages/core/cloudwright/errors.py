"""Errors that Cloudwright raises on purpose."""


class SpecValueError(ValueError):
    """A value of a design that pricing or export refuses. Its text is safe to show to the caller."""
