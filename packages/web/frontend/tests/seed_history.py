"""Create a local history database and expected browser results."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from cloudwright.history import HistoryEvent, HistoryInputs, ProjectHistory, architecture_digest
from cloudwright.spec import ArchSpec

PROJECT = "history-browser-fixture"
SCOPE = "release-review"
SOURCE = "browser history fixture"


def seed(output: Path) -> None:
    output.mkdir()
    store = ProjectHistory(output / "history.db", PROJECT)
    now = datetime.now(UTC)
    design = ArchSpec(name="History browser fixture")
    inputs = HistoryInputs(architecture=architecture_digest(design), policy=sha256(b"original policy").hexdigest())
    evidence = (sha256(b"saved review evidence").hexdigest(), sha256(b"checked inventory").hexdigest())

    approval = HistoryEvent(
        project=PROJECT,
        scope=SCOPE,
        actor="fixture reviewer",
        source=SOURCE,
        observed_at=now - timedelta(minutes=3),
        kind="approval",
        inputs=inputs,
        design=design,
    )
    review = HistoryEvent(
        project=PROJECT,
        scope=SCOPE,
        actor="fixture reviewer",
        source=SOURCE,
        observed_at=now - timedelta(minutes=2),
        kind="review",
        inputs=inputs,
        review=sha256(b"recorded review").hexdigest(),
        evidence=evidence,
    )
    changed = HistoryEvent(
        project=PROJECT,
        scope=SCOPE,
        actor="fixture reviewer",
        source=SOURCE,
        observed_at=now - timedelta(minutes=1),
        kind="inputs",
        inputs=inputs.model_copy(update={"policy": sha256(b"updated policy").hexdigest()}),
    )
    store.append(approval, now=now)
    record = store.append(review, now=now)
    store.append(changed, now=now)
    fixture = {
        "project": PROJECT,
        "scope": SCOPE,
        "source": SOURCE,
        "record": record.digest,
        "architecture": inputs.architecture,
        "policy": inputs.policy,
        "evidence": list(evidence),
    }
    (output / "fixture.json").write_text(json.dumps(fixture, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for the database and fixture JSON")
    seed(parser.parse_args().output)


if __name__ == "__main__":
    main()
