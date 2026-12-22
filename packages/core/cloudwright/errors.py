"""Errors that Cloudwright raises on purpose."""


class SpecValueError(ValueError):
    """A value of a design that pricing or export refuses. Its text is safe to show to the caller."""

    def __init__(self, message: str) -> None:
        # The text can repeat a part of the design, and a half of a surrogate pair does not fit in a web answer.
        super().__init__(message.encode("utf-8", "backslashreplace").decode())
