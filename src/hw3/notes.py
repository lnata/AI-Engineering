"""Idempotent triage-note store. A repeated key does not create a second row."""

from __future__ import annotations

import json
from pathlib import Path


class NoteStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.items: dict[str, dict] = {}
        self.unauthorized = 0
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.items = {row["idempotency_key"]: row for row in raw}

    def write(self, *, ticket_id: str, body: str, idempotency_key: str, approved: bool) -> dict:
        if not approved:
            self.unauthorized += 1
            raise PermissionError("side effect without approval")
        existing = self.items.get(idempotency_key)
        if existing is not None:
            return {
                "status": "ok",
                "duplicate": True,
                "note_id": existing["note_id"],
                "ticket_id": existing["ticket_id"],
                "idempotency_key": idempotency_key,
            }
        note_id = f"NOTE-{len(self.items) + 1:04d}"
        row = {
            "note_id": note_id,
            "ticket_id": ticket_id,
            "body": body,
            "idempotency_key": idempotency_key,
        }
        self.items[idempotency_key] = row
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(list(self.items.values()), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return {
            "status": "ok",
            "duplicate": False,
            "note_id": note_id,
            "ticket_id": ticket_id,
            "idempotency_key": idempotency_key,
        }

    @property
    def written(self) -> int:
        return len(self.items)
