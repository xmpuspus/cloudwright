"""Text for generated single-line comments."""


def line_comment(value: str | None) -> str:
    """Flatten Python, TypeScript and HCL line separators in comment text."""
    return " ".join((value or "").replace("\x00", "").splitlines())
