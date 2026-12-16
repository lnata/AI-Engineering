"""Publish an approved triage note to Jira Cloud.

Credentials are read at runtime from the env file. They are not logged and not
committed. A missing or incomplete file keeps the local NoteStore: that is the
demo path.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from src.hw3.notes import NoteStore

DEFAULT_CREDENTIALS_PATH = Path(
    "/cursor/stores/bc-f9b0c5ae-328d-48cc-9b33-59c1927249ac/internal/atlassian-api-token.env"
)
EXPECTED_SITE = "https://nlamonova.atlassian.net"
_KEYS = ("ATLASSIAN_SITE", "ATLASSIAN_EMAIL", "ATLASSIAN_API_TOKEN", "ATLASSIAN_PROJECT_KEY")


@dataclass
class AtlassianCredentials:
    site: str
    email: str
    api_token: str
    project_key: str

    def __repr__(self) -> str:
        return f"AtlassianCredentials(site={self.site!r}, project_key={self.project_key!r})"


class JiraPublishError(ValueError):
    """The comment was not published. The message does not include the token."""


def load_credentials(path: Path | None = None) -> AtlassianCredentials | None:
    target = DEFAULT_CREDENTIALS_PATH if path is None else path
    if not target.is_file():
        return None
    found: dict[str, str] = {}
    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        found[key.strip()] = value.strip().strip('"').strip("'")
    if any(not found.get(key) for key in _KEYS):
        return None
    site = found["ATLASSIAN_SITE"].rstrip("/")
    if site != EXPECTED_SITE:
        return None
    email = found["ATLASSIAN_EMAIL"]
    if "@" not in email:
        return None
    return AtlassianCredentials(
        site=site,
        email=email,
        api_token=found["ATLASSIAN_API_TOKEN"],
        project_key=found["ATLASSIAN_PROJECT_KEY"],
    )


class JiraPublisher:
    """One comment per new note. The token stays in this object and off the logs."""

    def __init__(
        self,
        credentials: AtlassianCredentials,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.credentials = credentials
        self._transport = transport

    def __repr__(self) -> str:
        return f"JiraPublisher(project_key={self.credentials.project_key!r})"

    def publish(self, *, ticket_id: str, body: str) -> str:
        project = self.credentials.project_key
        if not ticket_id.startswith(f"{project}-"):
            raise JiraPublishError("ticket is outside the configured project")
        url = f"{self.credentials.site}/rest/api/3/issue/{ticket_id}/comment"
        payload = {"body": _adf(body)}
        try:
            with httpx.Client(transport=self._transport, timeout=20.0) as client:
                response = client.post(
                    url,
                    json=payload,
                    auth=(self.credentials.email, self.credentials.api_token),
                    headers={"Accept": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise JiraPublishError(f"jira comment was not published ({type(exc).__name__})") from None
        if response.status_code not in {200, 201}:
            raise JiraPublishError(f"jira comment was not published (HTTP {response.status_code})")
        try:
            comment_id = str((response.json() or {}).get("id") or "")
        except json.JSONDecodeError:
            raise JiraPublishError("jira comment was not published (bad response)") from None
        if not comment_id or self.credentials.api_token in comment_id:
            raise JiraPublishError("jira comment was not published (missing id)")
        return comment_id


def open_note_store(path: Path, credentials_file: Path | None = None) -> NoteStore:
    """Local notes, plus a Jira comment when the runtime file has every key."""
    creds = load_credentials(credentials_file)
    publisher = JiraPublisher(creds) if creds is not None else None
    return NoteStore(path, publisher=publisher)


def _adf(body: str) -> dict[str, Any]:
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": body}],
            }
        ],
    }
