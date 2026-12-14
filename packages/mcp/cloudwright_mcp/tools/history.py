"""Read records from a locally configured Cloudwright history project."""

from __future__ import annotations

from cloudwright.history import ProjectHistory


def register(mcp) -> None:
    @mcp.tool()
    def get_history_record(digest: str) -> dict:
        """Read a history record by digest in the host's configured project."""
        store = ProjectHistory.configured(read_only=True)
        if store is None:
            raise ValueError("Project history storage is unavailable")
        record = store.get(digest)
        result = record.model_dump(mode="json", exclude={"event": {"design"}})
        if record.event.kind == "review":
            result["status"] = store.review_status(digest)
        return result
