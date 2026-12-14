"""Offline validation of CALM documents and independently approved patterns."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urldefrag, urljoin

SCHEMA_ROOT = "https://calm.finos.org/release/1.3/meta/"
CALM_SCHEMA = f"{SCHEMA_ROOT}calm.json"
SCHEMA_DIGEST = "75b94dadad753299bc4d81e8ba3f0051812ef7860d7ff06ab1381394517bc25a"
VALIDATOR_VERSION = "1.75.0"
_SCHEMAS = Path(__file__).parent / "data" / "calm" / "1.3"
_SAFE_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,127}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_SKIPPED = "No approved pattern selected"
_MAX_DOCUMENT_BYTES = 1024 * 1024
_VALIDATOR_ENV = ("PATH", "PATHEXT", "SystemRoot", "WINDIR")
_BLOCK_NETWORK = """
const blocked = () => { throw new Error("Cloudwright CALM validation disallows network lookups"); };
for (const name of ["node:http", "node:https"]) {
  const module = require(name);
  module.request = blocked;
  module.get = blocked;
}
require("node:net").Socket.prototype.connect = blocked;
globalThis.fetch = blocked;
"""


@dataclass(frozen=True)
class ApprovedPattern:
    """Pattern bytes and an expected digest from the project's approval record."""

    content: bytes
    digest: str

    def document(self) -> dict:
        if not _DIGEST.fullmatch(self.digest) or hashlib.sha256(self.content).hexdigest() != self.digest:
            raise ValueError("Approved CALM pattern digest does not match the supplied bytes")
        if len(self.content) > _MAX_DOCUMENT_BYTES:
            raise ValueError("Approved CALM pattern exceeds the local document size limit")
        value = json.loads(self.content)
        if not isinstance(value, dict):
            raise ValueError("Approved CALM pattern must be a JSON object")
        return value

    @classmethod
    def from_file(cls, path: Path, expected_digest: str) -> ApprovedPattern:
        with path.open("rb") as source:
            return cls(source.read(_MAX_DOCUMENT_BYTES + 1), expected_digest)


@dataclass(frozen=True)
class CalmDiagnostic:
    code: str
    subject: str
    expected: tuple[str, str]
    actual: tuple[str, str]
    connection_index: int | None = None


@dataclass(frozen=True)
class CalmCheck:
    state: Literal["passed", "failed", "unavailable", "error", "skipped"]
    reason: str
    errors: int = 0
    warnings: int = 0
    diagnostics: tuple[CalmDiagnostic, ...] = ()


@dataclass(frozen=True)
class CalmValidation:
    schema: CalmCheck
    pattern: CalmCheck
    validator_version: str | None = None
    schema_digest: str = SCHEMA_DIGEST
    pattern_digest: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _schema_files() -> dict[str, str]:
    digest = hashlib.sha256()
    mapping: dict[str, str] = {}
    for path in sorted(_SCHEMAS.glob("*.json")):
        raw = path.read_bytes()
        digest.update(path.name.encode() + b"\0" + raw + b"\0")
        mapping[f"{SCHEMA_ROOT}{path.name}"] = str(path.resolve())
    if digest.hexdigest() != SCHEMA_DIGEST:
        raise ValueError("Pinned CALM 1.3 schema files are missing or have changed")
    return mapping


def _strict_check(command: list[str], report: Path, work: Path, env: dict[str, str], timeout: float) -> CalmCheck:
    try:
        result = subprocess.run(
            command, cwd=work, env=env, capture_output=True, text=True, timeout=timeout, check=False
        )
        payload = json.loads(report.read_bytes())
    except subprocess.TimeoutExpired:
        return CalmCheck("unavailable", "CALM validation timed out")
    except FileNotFoundError:
        return CalmCheck("unavailable", "CALM validator did not produce its local report")
    except (OSError, UnicodeError, ValueError):
        return CalmCheck("error", "CALM validator could not return a readable JSON report")
    report_fields = ("jsonSchemaValidationOutputs", "spectralSchemaValidationOutputs")
    if not isinstance(payload, dict) or any(not isinstance(payload.get(key), list) for key in report_fields):
        return CalmCheck("error", "CALM validator returned an unrecognized report")
    findings = [item for key in report_fields for item in payload[key] if isinstance(item, dict)]
    errors = sum(item.get("severity") == "error" for item in findings)
    warnings = sum(item.get("severity") == "warning" for item in findings)
    has_errors = payload.get("hasErrors")
    has_warnings = payload.get("hasWarnings")
    if (
        type(has_errors) is not bool
        or type(has_warnings) is not bool
        or has_errors != bool(errors)
        or has_warnings != bool(warnings)
        or result.returncode not in (0, 1)
    ):
        return CalmCheck("error", "CALM validator returned inconsistent status or findings")
    if result.returncode == 0 and not (has_errors or has_warnings):
        return CalmCheck("passed", "Strict CALM validation passed")
    if result.returncode == 1 and (has_errors or has_warnings):
        return CalmCheck("failed", "Strict CALM validation reported errors or warnings", errors, warnings)
    return CalmCheck("error", "CALM validator exit status disagreed with its strict report")


def _nodes(connects: dict) -> tuple[str, str] | None:
    try:
        src = connects["connects"]["source"]["node"]
        dst = connects["connects"]["destination"]["node"]
        if _SAFE_ID.fullmatch(src) and _SAFE_ID.fullmatch(dst):
            return src, dst
    except (KeyError, TypeError):
        pass
    return None


def _endpoint_diagnostics(architecture: dict, pattern: dict) -> tuple[CalmDiagnostic, ...]:
    """Explain the fixed by-ID relationship rule without emitting the CLI's alternative branches."""
    try:
        branches = pattern["properties"]["relationships"]["items"]["oneOf"]
    except (KeyError, TypeError):
        return ()
    if not isinstance(branches, list):
        return ()
    actual = {item.get("unique-id"): item.get("relationship-type") for item in architecture.get("relationships", [])}
    changes: dict[str, CalmDiagnostic] = {}
    for branch in branches:
        try:
            fields = branch["properties"]
            subject = fields["unique-id"]["const"]
            expected = _nodes(fields["relationship-type"]["const"])
        except (KeyError, TypeError):
            continue
        if not isinstance(subject, str) or not _SAFE_ID.fullmatch(subject):
            continue
        observed = _nodes(actual.get(subject))
        if expected and observed and expected != observed:
            changes[subject] = CalmDiagnostic("relationship_endpoints_changed", subject, expected, observed)
    return tuple(changes[key] for key in sorted(changes)[:10])


def _references_are_local(pattern: dict, mapping: dict[str, str]) -> bool:
    base = pattern.get("$id", "")
    current = [pattern]
    while current:
        item = current.pop()
        if isinstance(item, list):
            current.extend(item)
        if isinstance(item, dict):
            for field in ("$ref", "$dynamicRef"):
                reference = item.get(field)
                if isinstance(reference, str) and not reference.startswith("#"):
                    target = urldefrag(urljoin(base, reference))[0]
                    if target not in mapping:
                        return False
            current.extend(item.values())
    return True


def _run_validation(
    binary: str,
    architecture: dict,
    pattern: ApprovedPattern | None,
    pattern_document: dict,
    timeout: float,
) -> CalmValidation:
    skipped = CalmCheck("skipped", _SKIPPED)
    pattern_digest = pattern.digest if pattern else None
    with TemporaryDirectory(prefix="cloudwright-calm-") as directory:
        work = Path(directory)
        offline = work / "offline.cjs"
        offline.write_text(_BLOCK_NETWORK, encoding="utf-8")
        env = {key: os.environ[key] for key in _VALIDATOR_ENV if key in os.environ}
        env["NODE_OPTIONS"] = f"--require {json.dumps(str(offline))}"
        try:
            version = subprocess.run(
                [binary, "--version"], cwd=work, env=env, capture_output=True, text=True, timeout=timeout, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            unavailable = CalmCheck("unavailable", "Pinned FINOS CALM validator could not start")
            return CalmValidation(unavailable, unavailable if pattern else skipped, pattern_digest=pattern_digest)
        if version.returncode != 0 or version.stdout.strip() != VALIDATOR_VERSION:
            unavailable = CalmCheck("unavailable", f"FINOS CALM validator {VALIDATOR_VERSION} is required")
            return CalmValidation(unavailable, unavailable if pattern else skipped, pattern_digest=pattern_digest)

        mapping = _schema_files()
        pattern_id = pattern_document.get("$id")
        pattern_path = work / "approved-pattern.json"
        if pattern:
            if pattern_id in mapping:
                raise ValueError("Approved pattern ID conflicts with the pinned CALM schema bundle")
            pattern_path.write_bytes(pattern.content)
            if isinstance(pattern_id, str):
                mapping[pattern_id] = str(pattern_path)
        if architecture.get("$schema") not in {CALM_SCHEMA, pattern_id} - {None}:
            unavailable = CalmCheck(
                "unavailable", "CALM document schema is absent or is outside the pinned local mapping"
            )
            return CalmValidation(
                unavailable, unavailable if pattern else skipped, VALIDATOR_VERSION, pattern_digest=pattern_digest
            )
        architecture_path = work / "architecture.json"
        architecture_path.write_text(
            json.dumps({**architecture, "$schema": CALM_SCHEMA}, allow_nan=False), encoding="utf-8"
        )
        mapping_path = work / "url-map.json"
        mapping_path.write_text(json.dumps(mapping), encoding="utf-8")
        report = work / "schema-result.json"
        command = [
            binary,
            "validate",
            "--strict",
            "-f",
            "json",
            "-s",
            str(_SCHEMAS.resolve()),
            "-u",
            str(mapping_path),
            "-a",
            str(architecture_path),
        ]
        schema = _strict_check([*command, "-o", str(report)], report, work, env, timeout)
        if not pattern:
            return CalmValidation(schema, skipped, VALIDATOR_VERSION)
        if schema.state != "passed":
            blocked = CalmCheck("skipped", "Approved pattern check requires passing CALM schema validation")
            return CalmValidation(schema, blocked, VALIDATOR_VERSION, pattern_digest=pattern_digest)
        if not _references_are_local(pattern_document, mapping):
            unavailable = CalmCheck(
                "unavailable", "Approved pattern references a schema absent from the pinned local mapping"
            )
            return CalmValidation(schema, unavailable, VALIDATOR_VERSION, pattern_digest=pattern_digest)
        report = work / "pattern-result.json"
        verdict = _strict_check([*command, "-p", str(pattern_path), "-o", str(report)], report, work, env, timeout)
        if verdict.state == "failed":
            verdict = CalmCheck(
                verdict.state,
                verdict.reason,
                verdict.errors,
                verdict.warnings,
                _endpoint_diagnostics(architecture, pattern_document),
            )
        return CalmValidation(schema, verdict, VALIDATOR_VERSION, pattern_digest=pattern_digest)


def validate(
    architecture: dict,
    pattern: ApprovedPattern | None = None,
    *,
    executable: str | Path | None = None,
    timeout: float = 15,
) -> CalmValidation:
    """Validate against pinned CALM 1.3 schemas and an optionally required approved pattern."""
    pattern_doc = {}
    if pattern:
        try:
            pattern_doc = pattern.document()
        except (UnicodeError, ValueError):
            schema_only = validate(architecture, executable=executable, timeout=timeout)
            failed = CalmCheck("error", "Approved CALM pattern could not be read or did not match its pinned digest")
            return CalmValidation(
                schema_only.schema, failed, schema_only.validator_version, pattern_digest=pattern.digest
            )
    binary = shutil.which(str(executable or os.environ.get("CLOUDWRIGHT_CALM_BIN") or "calm"))
    if binary is None:
        unavailable = CalmCheck("unavailable", f"FINOS CALM validator {VALIDATOR_VERSION} is unavailable")
        return CalmValidation(
            unavailable,
            unavailable if pattern else CalmCheck("skipped", _SKIPPED),
            pattern_digest=pattern.digest if pattern else None,
        )
    try:
        if not isinstance(architecture, dict) or len(json.dumps(architecture).encode()) > _MAX_DOCUMENT_BYTES:
            raise ValueError("CALM architecture must be a JSON object within the local document size limit")
        return _run_validation(str(Path(binary).resolve()), architecture, pattern, pattern_doc, timeout)
    except (OSError, TypeError, ValueError):
        unavailable = CalmCheck("error", "CALM input or pinned local validation data could not be read")
        return CalmValidation(
            unavailable,
            unavailable if pattern else CalmCheck("skipped", _SKIPPED),
            pattern_digest=pattern.digest if pattern else None,
        )
