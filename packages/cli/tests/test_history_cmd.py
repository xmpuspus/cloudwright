import json
from datetime import UTC, datetime

from cloudwright.history import HistoryEvent, HistoryInputs, architecture_digest
from cloudwright.spec import ArchSpec
from cloudwright_cli.main import app
from typer.testing import CliRunner


def test_project_history_cli_exports_and_restores_to_a_separate_directory(tmp_path):
    design = ArchSpec(name="Legacy design", provider="aws")
    event = HistoryEvent(
        project="north",
        scope="web",
        actor="reviewer",
        source="cli",
        kind="approval",
        observed_at=datetime.now(UTC),
        inputs=HistoryInputs(architecture=architecture_digest(design)),
        design=design,
    )
    fixture = tmp_path / "event.json"
    fixture.write_text(event.model_dump_json())
    database = tmp_path / "source/history.db"
    backup = tmp_path / "history.json"
    restored = tmp_path / "restored/history.db"
    runner = CliRunner()

    def history(database, *args):
        result = runner.invoke(
            app, ["--json", "history", "--database", str(database), "--project", "north", *map(str, args)]
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)["data"]["history"]

    saved = history(database, "record", fixture)
    assert saved["event"]["design"]["name"] == "Legacy design"
    linked = history(database, "link", saved["digest"], "http://127.0.0.1:8080/")
    assert linked["url"] == f"http://127.0.0.1:8080/?project=north&history={saved['digest']}"
    assert history(database, "export", backup)["records"] == 1
    assert backup.stat().st_mode & 0o777 == 0o600
    assert history(restored, "restore", backup)["inserted_records"] == 1
    assert history(restored, "restore", backup)["inserted_records"] == 0
    assert history(restored, "design", saved["digest"])["design"]["name"] == "Legacy design"
