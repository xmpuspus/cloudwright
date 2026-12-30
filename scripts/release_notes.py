"""Print the dated changelog section that belongs to a release tag."""

import re
import sys
from pathlib import Path


def notes(changelog: str, tag: str) -> str:
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("Expected a version tag such as v1.11.0")
    sections = re.split(r"(?m)^## ", changelog)[1:]
    heading = re.compile(rf"\[{re.escape(tag[1:])}\] - \d{{4}}-\d{{2}}-\d{{2}}")
    matches = [
        body.strip() for section in sections for title, _, body in [section.partition("\n")] if heading.fullmatch(title)
    ]
    if len(matches) != 1 or not matches[0]:
        raise ValueError(f"Expected one nonempty dated section for {tag}")
    return matches[0]


if __name__ == "__main__":
    print(notes(Path("CHANGELOG.md").read_text(encoding="utf-8"), sys.argv[1]))
