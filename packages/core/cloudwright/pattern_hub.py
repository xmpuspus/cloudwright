"""Read-only, exact-version CALM Hub discovery and canonical pattern documents."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cloudwright.calm import CALM_SCHEMA, ApprovedPattern

PUBLIC_HUB = "https://hub.calm.finos.org"
MAX_BYTES = 1024 * 1024
WORKSHOP_DIGEST = "bd788088d50bbb9c6d2c5fb7163553636405f629beeef2749f1907bbfde58331"
KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}")
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}(?:-[a-zA-Z0-9][a-zA-Z0-9.-]{0,38})?")


class PatternUnavailable(RuntimeError):
    """A read could not reach the selected catalog."""


class PatternNotFound(LookupError):
    """The catalog does not list the exact requested identity."""


class PatternIntegrityError(ValueError):
    """Document bytes or identity do not match the selected pattern."""


def identifier(value: str) -> str:
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ValueError("Invalid pattern identifier")
    return value


def exact_version(value: str) -> str:
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError("Select an exact CALM pattern version")
    return value


@dataclass(frozen=True)
class PatternRef:
    namespace: str
    lookup_id: str
    version: str

    def __post_init__(self) -> None:
        identifier(self.namespace)
        identifier(self.lookup_id)
        exact_version(self.version)


def _decode(raw: bytes) -> dict:
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise PatternIntegrityError("CALM JSON contains duplicate keys")
        return value

    if len(raw) > MAX_BYTES:
        raise PatternIntegrityError("CALM JSON exceeds its size limit")
    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise PatternIntegrityError("CALM JSON could not be read") from exc
    if not isinstance(value, dict):
        raise PatternIntegrityError("CALM JSON must be an object")
    return value


@dataclass(frozen=True)
class PatternDocument:
    ref: PatternRef
    authored_id: str
    source: Literal["local", "hub"]
    approved_pattern: ApprovedPattern

    @classmethod
    def from_bytes(cls, ref: PatternRef, raw: bytes, *, source: Literal["local", "hub"] = "local") -> PatternDocument:
        if source not in ("local", "hub"):
            raise PatternIntegrityError("CALM pattern source must be local or Hub")
        value = _decode(raw)
        authored_id = value.get("$id")
        if (
            not isinstance(authored_id, str)
            or not authored_id
            or len(authored_id) > 350
            or value.get("$schema") != CALM_SCHEMA
            or not isinstance(value.get("properties"), dict)
        ):
            raise PatternIntegrityError("Expected a CALM 1.3 pattern with an authored identifier")
        try:
            authored_path = urlsplit(authored_id).path
        except ValueError as exc:
            raise PatternIntegrityError("The authored pattern identifier is invalid") from exc
        if (source == "hub" or "/versions/" in authored_path) and not authored_path.endswith(
            f"/versions/{ref.version}"
        ):
            raise PatternIntegrityError("The authored pattern claims a different version")
        try:
            canonical = json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise PatternIntegrityError("CALM JSON cannot be represented canonically") from exc
        if len(canonical) > MAX_BYTES:
            raise PatternIntegrityError("Canonical CALM JSON exceeds its size limit")
        digest = hashlib.sha256(canonical).hexdigest()
        return cls(ref, authored_id, source, ApprovedPattern(canonical, digest))

    @classmethod
    def from_file(cls, ref: PatternRef, path: Path) -> PatternDocument:
        with path.open("rb") as handle:
            return cls.from_bytes(ref, handle.read(MAX_BYTES + 1))


def workshop_pattern() -> PatternDocument:
    ref = PatternRef("workshop", "2", "1.0.0")
    path = Path(__file__).parent / "data" / "calm" / "workshop" / "signup.pattern.json"
    document = PatternDocument.from_file(ref, path)
    if document.approved_pattern.digest != WORKSHOP_DIGEST:
        raise PatternIntegrityError("Bundled workshop pattern differs from its pinned revision")
    return document


@dataclass(frozen=True)
class HubPattern:
    lookup_id: str
    name: str
    versions: tuple[str, ...]


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class FinosPatternHub:
    def __init__(self, origin: str = PUBLIC_HUB, *, timeout: float = 4):
        url = urlsplit(origin)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
            or re.search(r"[\x00-\x20\x7f]", origin)
            or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))
        ):
            raise ValueError("Configure an HTTPS CALM Hub origin or a loopback HTTP test origin")
        if not 0 < timeout <= 30 or url.port == 0:
            raise ValueError("Configure a bounded CALM Hub timeout and valid origin port")
        self.origin = origin.rstrip("/")
        self.timeout = timeout
        self._opener = build_opener(_RejectRedirects)

    def _read(self, path: str) -> bytes:
        request = Request(f"{self.origin}/api/calm/namespaces/{path}", headers={"Accept": "application/json"})
        deadline = time.monotonic() + self.timeout
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                value = bytearray()
                while len(value) <= MAX_BYTES:
                    if time.monotonic() >= deadline:
                        raise PatternUnavailable("The CALM Hub read exceeded its time limit")
                    chunk = response.read1(min(8192, MAX_BYTES + 1 - len(value)))
                    if not chunk:
                        break
                    value.extend(chunk)
        except HTTPError as exc:
            if exc.code == 404:
                raise PatternNotFound("The CALM Hub does not have the exact resource") from None
            if exc.code in (408, 429) or exc.code >= 500:
                raise PatternUnavailable("The CALM Hub could not complete the read") from None
            raise PatternIntegrityError("The configured CALM Hub rejected the read") from None
        except (OSError, URLError):
            raise PatternUnavailable("The CALM Hub did not respond") from None
        if len(value) > MAX_BYTES:
            raise PatternIntegrityError("CALM Hub response exceeds its size limit")
        return bytes(value)

    def discover(self, namespace: str, name: str) -> HubPattern:
        entries = _decode(self._read(f"{identifier(namespace)}/patterns")).get("values")
        if not isinstance(entries, list) or len(entries) > 1000 or any(not isinstance(row, dict) for row in entries):
            raise PatternIntegrityError("Unexpected CALM Hub pattern catalog")
        matches = [row for row in entries if row.get("name") == name]
        if len(matches) != 1:
            raise PatternNotFound("The named pattern is missing or ambiguous in this CALM namespace")
        lookup_id = identifier(matches[0].get("id"))
        entries = _decode(self._read(f"{namespace}/patterns/{lookup_id}/versions")).get("values")
        if not isinstance(entries, list) or len(entries) > 1000:
            raise PatternIntegrityError("Unexpected CALM Hub pattern versions")
        versions = tuple(exact_version(entry) for entry in entries)
        if len(versions) != len(set(versions)):
            raise PatternIntegrityError("CALM Hub returned duplicate pattern versions")
        return HubPattern(lookup_id, name, versions)

    def fetch(self, ref: PatternRef) -> PatternDocument:
        raw = self._read(f"{ref.namespace}/patterns/{ref.lookup_id}/versions/{ref.version}")
        return PatternDocument.from_bytes(ref, raw, source="hub")
