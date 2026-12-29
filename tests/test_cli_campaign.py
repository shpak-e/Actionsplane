"""`actionsplane campaign create` waits for the background preview and shows its result."""

from __future__ import annotations

import httpx
import pytest
from typer.testing import CliRunner

from actionsplane.cli import main
from actionsplane.config import Settings


def _campaign(status: str, target: str, **extra) -> dict:
    return {
        "id": 7,
        "name": "pin",
        "status": status,
        "targets": [{"repo_id": 11, "status": target, "pr_url": None, "error": None, **extra}],
    }


@pytest.fixture
def server(monkeypatch):
    """Answers in order; the last one repeats."""
    answers, seen = [], []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(main, "_POLL_SECONDS", 0)
    monkeypatch.setattr(main, "get_settings", lambda: Settings(api_token="secret"))
    monkeypatch.setattr(
        main,
        "_api",
        lambda: httpx.Client(
            transport=httpx.MockTransport(handle), base_url="http://t", headers=main._auth()
        ),
    )
    return answers, seen


def _create():
    return CliRunner().invoke(main.app, ["campaign", "create", "--name", "pin", "--repos", "11"])


def test_create_waits_for_the_preview(server):
    answers, seen = server
    answers += [
        httpx.Response(201, json=_campaign("pending", "pending")),
        httpx.Response(200, json=_campaign("pending", "previewing")),
        httpx.Response(200, json=_campaign("dry-run-ok", "dry-run-ok")),
    ]
    result = _create()
    assert result.exit_code == 0, result.output
    assert "dry-run-ok" in result.output
    assert len(seen) == 3
    assert seen[0].headers["authorization"] == "Bearer secret"


def test_create_shows_why_a_repo_failed_and_exits_1(server):
    server[0].append(httpx.Response(201, json=_campaign("failed", "failed", error="Not Found")))
    result = _create()
    assert result.exit_code == 1
    assert "Not Found" in result.output


def test_create_shows_the_servers_reason_when_it_refuses(server):
    server[0].append(httpx.Response(503, json={"detail": "GitHub App is not configured"}))
    result = _create()
    assert result.exit_code == 1
    assert "GitHub App is not configured" in result.output
