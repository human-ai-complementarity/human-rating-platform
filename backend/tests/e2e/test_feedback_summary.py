"""The experiment feedback page: the response list and the AI summary."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from config import get_settings
from services.admin import feedback as feedback_service
from test_consent import _consent, _create_experiment, _headers, _start, _upload


def _leave_feedback(
    client: TestClient, experiment_id: int, pid: str, text: str, *, preview: bool = False
) -> int:
    payload = _start(client, experiment_id, pid, preview=preview)
    _consent(client, payload)
    response = client.post(
        "/api/raters/feedback", headers=_headers(payload), json={"feedback": text}
    )
    assert response.status_code == 200, response.text
    return payload["rater_id"]


def _write_summary(client: TestClient, experiment_id: int, timeout: float = 20.0) -> dict:
    response = client.post(f"/api/admin/experiments/{experiment_id}/feedback/summary")
    assert response.status_code == 202, response.text
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        page = client.get(f"/api/admin/experiments/{experiment_id}/feedback").json()
        if not page["summary_writing"]:
            return page
        time.sleep(0.1)
    raise AssertionError("the summary was still being written")


@pytest.fixture
def min_responses():
    settings = get_settings().feedback_summary
    original = settings.min_responses
    settings.min_responses = 2
    try:
        yield settings
    finally:
        settings.min_responses = original


@pytest.fixture
def fake_llm(monkeypatch):
    calls: list[list[dict]] = []
    reply: dict[str, str] = {"text": "{}"}

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return reply["text"]

    monkeypatch.setattr(feedback_service, "complete", fake_complete)
    return calls, reply


def test_the_feedback_list_holds_every_response_and_preview_only_on_request(
    client: TestClient, terms_source
):
    experiment_id = _create_experiment(client)
    _upload(client, experiment_id)
    first = _leave_feedback(client, experiment_id, "PID_A", "The timer was hard to see.")
    second = _leave_feedback(client, experiment_id, "PID_B", "  Loved it  ")
    _start(client, experiment_id, "PID_SILENT")  # no feedback
    _leave_feedback(client, experiment_id, "PID_PREVIEW", "Testing", preview=True)

    data = client.get(f"/api/admin/experiments/{experiment_id}/feedback").json()
    assert data["total_raters"] == 3
    assert {r["rater_id"]: r["feedback"] for r in data["responses"]} == {
        first: "The timer was hard to see.",
        second: "Loved it",
    }
    assert data["summary"] is None
    assert data["summary_response_count"] == 2
    assert data["summary_min_responses"] == get_settings().feedback_summary.min_responses
    assert data["summary_unavailable_reason"] is None

    with_preview = client.get(
        f"/api/admin/experiments/{experiment_id}/feedback", params={"include_preview": True}
    ).json()
    assert with_preview["total_raters"] == 4
    assert len(with_preview["responses"]) == 3
    # The summary never reads preview sessions, whatever the toggle says.
    assert with_preview["summary_response_count"] == 2


def test_a_summary_keeps_only_what_the_responses_back_up(
    client: TestClient, terms_source, min_responses, fake_llm
):
    calls, reply = fake_llm
    experiment_id = _create_experiment(client)
    _upload(client, experiment_id)
    timer = _leave_feedback(client, experiment_id, "PID_A", "The timer ran out on long questions.")
    liked = _leave_feedback(client, experiment_id, "PID_B", "Fun task, the timer was tight though.")
    _leave_feedback(client, experiment_id, "PID_PREVIEW", "Ignore me", preview=True)
    reply["text"] = json.dumps(
        {
            "overview": "Raters liked the task but found the timer short.",
            "themes": [
                {
                    "label": "Enjoyed the task",
                    "tone": "positive",
                    "rater_ids": [liked],
                    # Not what the rater wrote: dropped.
                    "quote": "Best study ever",
                },
                {
                    "label": "Timer too short",
                    "tone": "negative",
                    # A string id, a repeat and an id that is not a response.
                    "rater_ids": [f"R{timer}", timer, liked, timer, 99999],
                    "quote": "the timer   ran out on long questions",
                },
                {"label": "Nobody said this", "tone": "negative", "rater_ids": [99999]},
                {"label": "timer too short", "tone": "negative", "rater_ids": [liked]},
                {"label": "Odd tone", "tone": "angry", "rater_ids": [timer]},
            ],
        }
    )

    summary = _write_summary(client, experiment_id)["summary"]
    assert summary["overview"] == "Raters liked the task but found the timer short."
    assert summary["response_count"] == 2
    assert summary["stale"] is False
    assert summary["themes"] == [
        {
            "label": "Timer too short",
            "tone": "negative",
            "rater_ids": [timer, liked],
            "quote": "the timer   ran out on long questions",
        },
        {"label": "Enjoyed the task", "tone": "positive", "rater_ids": [liked], "quote": None},
        {"label": "Odd tone", "tone": "neutral", "rater_ids": [timer], "quote": None},
    ]

    # The model saw each response under its rater id, and no preview session.
    prompt = calls[0][1]["content"]
    assert f"[{timer}] The timer ran out on long questions." in prompt
    assert "Ignore me" not in prompt

    page = client.get(f"/api/admin/experiments/{experiment_id}/feedback").json()
    assert page["summary"]["themes"] == summary["themes"]
    assert page["summary"]["stale"] is False

    # New feedback marks the stored summary out of date.
    _leave_feedback(client, experiment_id, "PID_C", "Instructions were unclear.")
    page = client.get(f"/api/admin/experiments/{experiment_id}/feedback").json()
    assert page["summary"]["stale"] is True
    assert page["summary"]["response_count"] == 2
    assert page["summary"]["current_response_count"] == 3


def test_a_summary_needs_enough_responses(client: TestClient, terms_source, fake_llm):
    calls, _reply = fake_llm
    experiment_id = _create_experiment(client)
    _upload(client, experiment_id)
    _leave_feedback(client, experiment_id, "PID_A", "Only me.")

    response = client.post(f"/api/admin/experiments/{experiment_id}/feedback/summary")
    assert response.status_code == 409
    assert "at least" in response.json()["detail"]
    assert calls == []


def test_a_failed_summary_call_stores_nothing(
    client: TestClient, terms_source, min_responses, fake_llm
):
    _calls, reply = fake_llm
    experiment_id = _create_experiment(client)
    _upload(client, experiment_id)
    _leave_feedback(client, experiment_id, "PID_A", "One.")
    _leave_feedback(client, experiment_id, "PID_B", "Two.")
    reply["text"] = "not json"

    page = _write_summary(client, experiment_id)
    assert "Couldn't write the summary" in page["summary_error"]
    assert client.get(f"/api/admin/experiments/{experiment_id}/feedback").json()["summary"] is None


def test_no_api_key_means_no_summary(client: TestClient, terms_source, min_responses, monkeypatch):
    monkeypatch.setattr(get_settings().llm, "oai_api_key", "")
    experiment_id = _create_experiment(client)
    _upload(client, experiment_id)
    _leave_feedback(client, experiment_id, "PID_A", "One.")
    _leave_feedback(client, experiment_id, "PID_B", "Two.")

    page = client.get(f"/api/admin/experiments/{experiment_id}/feedback").json()
    assert "LLM__OAI_API_KEY" in page["summary_unavailable_reason"]
    response = client.post(f"/api/admin/experiments/{experiment_id}/feedback/summary")
    assert response.status_code == 503


def test_a_second_request_while_one_is_being_written_starts_nothing(
    client: TestClient, terms_source, min_responses, monkeypatch
):
    calls: list[int] = []

    async def slow_complete(messages, **_kwargs):
        calls.append(1)
        await asyncio.sleep(0.5)
        return json.dumps({"overview": "Done.", "themes": []})

    monkeypatch.setattr(feedback_service, "complete", slow_complete)
    experiment_id = _create_experiment(client)
    _upload(client, experiment_id)
    _leave_feedback(client, experiment_id, "PID_A", "One.")
    _leave_feedback(client, experiment_id, "PID_B", "Two.")

    first = client.post(f"/api/admin/experiments/{experiment_id}/feedback/summary")
    assert first.status_code == 202
    assert client.get(f"/api/admin/experiments/{experiment_id}/feedback").json()["summary_writing"]
    page = _write_summary(client, experiment_id)
    assert page["summary"]["overview"] == "Done."
    assert calls == [1]
