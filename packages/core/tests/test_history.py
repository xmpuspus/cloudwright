import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from cloudwright.history import HistoryArchive, HistoryEvent, HistoryInputs, ProjectHistory, architecture_digest
from cloudwright.spec import ArchSpec
from pydantic import ValidationError

NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)
EXAMPLE = Path(__file__).parents[3] / "examples" / "change-review" / "base.yaml"
INITIAL_DESIGN = ArchSpec.from_file(EXAMPLE)
INPUTS = HistoryInputs(
    architecture=architecture_digest(INITIAL_DESIGN),
    git_revision="a" * 40,
    policy="b" * 64,
    pricing="c" * 64,
    pattern="d" * 64,
    workload="e" * 64,
)


def event(kind, minutes_ago, *, inputs=INPUTS, **fields):
    data = {
        "kind": kind,
        "project": "north",
        "scope": "payments",
        "actor": "operator",
        "source": "local",
        "observed_at": NOW - timedelta(minutes=minutes_ago),
        "inputs": inputs,
    }
    return HistoryEvent.model_validate(data | fields)


def test_reconstruct_then_invalidate_review_on_each_input_and_replay(tmp_path):
    store = ProjectHistory(tmp_path / "history.db", "north")
    first = store.append(event("approval", 8, design=INITIAL_DESIGN), now=NOW)
    review = store.append(event("review", 7, review="f" * 64, evidence=("a" * 64,)), now=NOW)
    assert store.design(review.digest).model_dump(mode="json") == INITIAL_DESIGN.model_dump(mode="json")
    assert store.review_status(review.digest) == "matching-inputs"

    observed = INPUTS.model_copy(update={"inventory": "1" * 64})
    store.append(event("inventory", 6, inputs=observed), now=NOW)
    assert store.review_status(review.digest) == "historical"
    after_inventory = store.append(event("review", 5, inputs=observed, review="2" * 64), now=NOW)
    assert store.review_status(after_inventory.digest) == "matching-inputs"
    new_policy = observed.model_copy(update={"policy": "3" * 64})
    store.append(event("inputs", 4, inputs=new_policy), now=NOW)
    assert store.review_status(after_inventory.digest) == "historical"
    new_review = store.append(event("review", 3, inputs=new_policy, review="7" * 64), now=NOW)
    new_prices = new_policy.model_copy(update={"pricing": "4" * 64})
    store.append(event("inputs", 2, inputs=new_prices), now=NOW)
    assert store.review_status(new_review.digest) == "historical"
    restored = store.append(event("restore", 1, restores=first.digest), now=NOW)
    assert store.current_inputs("payments") == INPUTS
    assert store.design(restored.digest).name == INITIAL_DESIGN.name
    assert store.get(review.digest).event.evidence == ("a" * 64,)
    assert store.review_status(review.digest) == "historical"
    replay = store.append(event("review", 0, review="6" * 64), now=NOW)
    assert store.review_status(replay.digest) == "matching-inputs"


def test_export_restore_out_of_order_and_duplicate_is_idempotent(tmp_path):
    source = ProjectHistory(tmp_path / "history.db", "north")
    first = source.append(event("approval", 50, design=INITIAL_DESIGN), now=NOW)
    source.append(event("restore", 20, restores=first.digest), now=NOW)
    source.append(event("migration", 30, milestone="Wave 1"), now=NOW)
    source.append(event("calm", 40, evidence=("2" * 64,)), now=NOW)
    archive = source.export()
    copy = ProjectHistory(tmp_path / "restored" / "history.db", "north")
    scrambled = HistoryArchive.model_validate_json(archive.model_dump_json())
    scrambled.records.reverse()
    scrambled.records.append(scrambled.records[-1])
    assert copy.restore(scrambled, now=NOW) == 4
    assert copy.restore(archive, now=NOW) == 0
    assert copy.export().model_dump_json() == archive.model_dump_json()


def test_wrong_project_and_tampered_digest_leave_archive_empty(tmp_path):
    store = ProjectHistory(tmp_path / "history.db", "north")
    store.append(event("approval", 5, design=INITIAL_DESIGN), now=NOW)
    other = ProjectHistory(tmp_path / "history.db", "south")
    with pytest.raises(ValueError, match="different project"):
        other.restore(store.export(), now=NOW)
    assert other.export().records == []
    document = store.export().model_dump(mode="json")
    document["records"][0]["event"]["actor"] = "different"
    with pytest.raises(ValidationError, match="does not match"):
        HistoryArchive.model_validate(document)


def test_rejected_restore_rolls_back_and_database_refuses_destructive_edit(tmp_path):
    store = ProjectHistory(tmp_path / "history.db", "north")
    first = store.append(event("approval", 8, design=INITIAL_DESIGN), now=NOW)
    with pytest.raises(ValueError, match="earlier event in the same scope"):
        store.append(event("restore", 1, restores=first.digest, scope="different"), now=NOW)
    assert store.export().records == [first]
    with sqlite3.connect(store.database) as conn, pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM project_history WHERE digest=?", (first.digest,))


def test_future_observation_and_withheld_inputs_are_distinct(tmp_path):
    store = ProjectHistory(tmp_path / "history.db", "north")
    store.append(event("approval", 8, design=INITIAL_DESIGN), now=NOW)
    with pytest.raises(ValueError, match="future observations"):
        store.append(event("inventory", -1, inputs=INPUTS.model_copy(update={"inventory": "1" * 64})), now=NOW)
    readback = store.append(
        event(
            "review",
            3,
            inputs=INPUTS.model_copy(update={"workload": None, "withheld": ("workload",)}),
            review="f" * 64,
            observed_at=(NOW - timedelta(minutes=3)).astimezone(timezone(timedelta(hours=8))),
        ),
        now=NOW,
    )
    assert readback.event.observed_at.tzinfo is UTC
    assert store.review_status(readback.digest) == "incomplete"
    assert len(store.export().records) == 2


def test_read_only_project_history_never_creates_or_changes_database(tmp_path):
    database = tmp_path / "private-project" / "history.db"
    with pytest.raises(FileNotFoundError):
        ProjectHistory(database, "north", read_only=True)
    assert not database.parent.exists()
    store = ProjectHistory(database, "north")
    record = store.append(event("approval", 8, design=INITIAL_DESIGN), now=NOW)
    original_bytes = database.read_bytes()
    observer = ProjectHistory(database, "north", read_only=True)
    assert observer.get(record.digest).event.actor == "operator"
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        observer.append(event("calm", 4), now=NOW)
    assert database.read_bytes() == original_bytes
