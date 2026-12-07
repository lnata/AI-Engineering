"""Short-term dialogue budget and long-term user facts with TTL.

Long-term file stores role, report and feedback corrections.
On load, a fact older than its ttl_days is deleted and the file is rewritten.
Short-term history keeps the newest turns inside a token budget and folds the rest into a summary.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class MemoryStore:
    def __init__(self, path: Path, now: datetime | None = None) -> None:
        self.path = path
        self.now = now or datetime.now(timezone.utc)
        self.facts: dict[str, dict] = {}
        self.feedback: list[dict] = []
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        kept: dict[str, dict] = {}
        for key, fact in raw.get("facts", {}).items():
            updated = _parse_time(fact["updated_at"])
            ttl = int(fact.get("ttl_days", 30))
            if self.now - updated > timedelta(days=ttl):
                continue
            kept[key] = fact
        feedback = []
        for row in raw.get("feedback", []):
            updated = _parse_time(row["updated_at"])
            if self.now - updated > timedelta(days=int(row.get("ttl_days", 90))):
                continue
            feedback.append(row)
        self.facts = kept
        self.feedback = feedback
        if kept != raw.get("facts", {}) or feedback != raw.get("feedback", []):
            self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps({"facts": self.facts, "feedback": self.feedback}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def remember(self, key: str, value: str, ttl_days: int = 30) -> None:
        self.facts[key] = {
            "value": value,
            "updated_at": self.now.isoformat(),
            "ttl_days": ttl_days,
        }
        self.save()

    def get(self, key: str) -> str | None:
        fact = self.facts.get(key)
        return None if fact is None else str(fact["value"])

    def add_feedback(self, *, question: str, answer: str, rating: str, correction: str | None) -> None:
        row = {
            "question": question,
            "answer": answer[:400],
            "rating": rating,
            "correction": correction or "",
            "updated_at": self.now.isoformat(),
            "ttl_days": 90,
        }
        self.feedback.append(row)
        if correction:
            self.remember(f"correction:{len(self.feedback)}", correction, ttl_days=90)
        else:
            self.save()

    def corrections(self) -> list[str]:
        rows = [(key, fact) for key, fact in self.facts.items() if key.startswith("correction:")]
        rows.sort(key=lambda item: item[0])
        return [str(fact["value"]) for _key, fact in rows]


class Dialogue:
    """In-session history. Old turns are summarized once the token budget is exceeded."""

    def __init__(self, token_budget: int = 2000) -> None:
        self.token_budget = token_budget
        self.turns: list[dict[str, str]] = []
        self.summary = ""
        self.last_topic: str | None = None

    def estimate(self) -> int:
        text = self.summary + "".join(turn["content"] for turn in self.turns)
        return max(1, len(text) // 4) if text else 0

    def add(self, role: str, content: str) -> None:
        self.turns.append({"role": role, "content": content})
        while self.estimate() > self.token_budget and self.turns:
            old = self.turns.pop(0)
            snippet = old["content"].replace("\n", " ")[:160]
            self.summary += f"{old['role']}: {snippet}\n"
        if self.estimate() > self.token_budget and self.summary:
            self.summary = self.summary[: self.token_budget * 4]
