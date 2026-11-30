from __future__ import annotations

import csv
import importlib.util
import io
import json
import logging
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from models import ExperimentRound
from services.participant_groups import _slugify_for_prolific

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _migrate_separator_questions(connection):
    """Load the frozen Alembic rewrite so tests exercise the version file."""
    path = BACKEND_DIR / "alembic/versions/20260823000000_migrate_separator_questions.py"
    spec = importlib.util.spec_from_file_location("separator_migration_rev", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.migrate_separator_questions(connection)


def _unique_name(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:10]}"


# Fields the #96 launch gate requires before a study can be created. Most
# tests here exercise Prolific plumbing rather than card completeness, so they
# take the defaults; a test about the gate itself omits them deliberately.
_LAUNCHABLE_FIELDS = {
    "internal_name": "internal",
    "description": "Rater instructions.",
}


def _make_launchable(client: TestClient, experiment_id: int) -> None:
    """Fill in what the launch gate requires, for tests that then run a pilot.

    Only fills blanks, so a test that set a value deliberately keeps it, and
    uploads `_upload_questions`'s two only when the test uploaded none.
    """
    current = client.get(f"/api/admin/experiments/{experiment_id}").json()
    if current["question_count"] == 0:
        _upload_questions(client, experiment_id)
    fields = {k: v for k, v in _LAUNCHABLE_FIELDS.items() if not current.get(k)}
    if not fields:
        return
    response = client.patch(
        f"/api/admin/experiments/{experiment_id}",
        json={"assistance_method": current["assistance_method"], **fields},
    )
    assert response.status_code == 200, response.text


def _create_experiment(client: TestClient, *, completion_url: str | None = None) -> dict:
    response = client.post(
        "/api/admin/experiments",
        json={
            "name": _unique_name("experiment"),
            "num_ratings_per_question": 2,
            "prolific_completion_url": completion_url,
        },
    )
    assert response.status_code == 200
    return response.json()


def _mark_experiment_status(sync_engine, experiment_id: int, status: str) -> None:
    """Force an experiment's `status` column for tests that need to bypass
    the natural lifecycle (e.g. setting up a FINISHED experiment to reference
    as an exclusion target without running the full pilot -> launch -> close
    -> finish sequence)."""
    with sync_engine.begin() as conn:
        conn.execute(
            text("UPDATE experiments SET status = :status WHERE id = :id"),
            {"status": status, "id": experiment_id},
        )


def _insert_round(
    sync_engine,
    *,
    experiment_id: int,
    round_number: int,
    status: str = "COMPLETED",
    total_cost: int | None = None,
) -> None:
    """Insert an experiment round directly, for tests that need controlled
    round state (status / Prolific total_cost) without driving the Prolific
    create/publish/close flow."""
    with sync_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO experiment_rounds (
                    experiment_id, round_number, prolific_study_id,
                    prolific_study_status, description, estimated_completion_time,
                    reward, device_compatibility, places_requested, total_cost
                ) VALUES (
                    :experiment_id, :round_number, :study_id, :status, :description,
                    :ect, :reward, :device, :places, :total_cost
                )
                """
            ),
            {
                "experiment_id": experiment_id,
                "round_number": round_number,
                "study_id": f"STUDY_{experiment_id}_{round_number}",
                "status": status,
                "description": "seeded round",
                "ect": 10,
                "reward": 100,
                "device": '["desktop"]',
                "places": 3,
                "total_cost": total_cost,
            },
        )


def _upload_questions(client: TestClient, experiment_id: int) -> None:
    csv_data = (
        "question_id,question_text,gt_answer,options,question_type\n"
        "q1,Is this useful?,Yes,Yes|No,MC\n"
        "q2,Explain why,,,"
    )
    response = client.post(
        f"/api/admin/experiments/{experiment_id}/upload",
        files={"file": ("questions.csv", csv_data, "text/csv")},
    )
    assert response.status_code == 200


def _start_session(client: TestClient, experiment_id: int, prolific_pid: str = "PID_A") -> dict:
    response = client.post(
        "/api/raters/start",
        params={
            "experiment_id": experiment_id,
            "PROLIFIC_PID": prolific_pid,
            "STUDY_ID": "STUDY_1",
            "SESSION_ID": f"SESSION_{prolific_pid}",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    # Questions are refused until the rater has agreed to the consent
    # statement; these tests are about what happens after that. The consent
    # step itself is covered in test_consent.py.
    consent = client.post("/api/raters/consent", headers=_rater_headers(payload))
    assert consent.status_code == 200
    # The clock starts at consent and the token is reissued from it; the
    # start token stops working, so hand back the post-consent view of the
    # session (new token, moved clock) as what callers work with.
    payload.update(consent.json())
    return payload


def _rater_headers(session_payload: dict) -> dict[str, str]:
    return {"X-Rater-Session": session_payload["rater_session_token"]}


def _seed_export_dataset(sync_engine, experiment_id: int, row_count: int) -> None:
    with sync_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO questions (
                    experiment_id,
                    question_id,
                    question_text,
                    gt_answer,
                    options,
                    question_type,
                    extra_data
                )
                SELECT
                    :experiment_id,
                    CONCAT('bulk-', gs::text),
                    CONCAT('Bulk question ', gs::text),
                    '',
                    '',
                    'MC',
                    '{}'
                FROM generate_series(1, :row_count) AS gs
                """
            ),
            {"experiment_id": experiment_id, "row_count": row_count},
        )

        rater_id = conn.execute(
            text(
                """
                INSERT INTO raters (
                    prolific_id,
                    study_id,
                    session_id,
                    experiment_id,
                    session_start,
                    is_active
                )
                VALUES (
                    'PID_EXPORT',
                    'STUDY_EXPORT',
                    'SESSION_EXPORT',
                    :experiment_id,
                    NOW(),
                    true
                )
                RETURNING id
                """
            ),
            {"experiment_id": experiment_id},
        ).scalar_one()

        conn.execute(
            text(
                """
                INSERT INTO ratings (
                    question_id,
                    rater_id,
                    answer,
                    confidence,
                    time_started,
                    time_submitted
                )
                SELECT
                    q.id,
                    :rater_id,
                    'Yes',
                    3,
                    NOW(),
                    NOW()
                FROM questions q
                WHERE q.experiment_id = :experiment_id
                """
            ),
            {"experiment_id": experiment_id, "rater_id": rater_id},
        )


def test_health_endpoint_smoke(client: TestClient):
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert "version" in body
    assert "commit" in body


def test_list_experiments_returns_empty_list_initially(client: TestClient):
    response = client.get("/api/admin/experiments")
    assert response.status_code == 200
    assert response.json() == []


def test_create_experiment_then_list_contains_it(client: TestClient):
    created = _create_experiment(client)

    response = client.get("/api/admin/experiments")
    assert response.status_code == 200
    items = response.json()

    assert len(items) == 1
    assert items[0]["id"] == created["id"]
    assert items[0]["question_count"] == 0
    assert items[0]["rating_count"] == 0


def test_new_experiment_is_not_archived(client: TestClient):
    created = _create_experiment(client)
    assert created["archived_at"] is None


def test_archive_hides_from_default_list_and_shows_under_archived(client: TestClient):
    keep = _create_experiment(client)
    target = _create_experiment(client)

    archive = client.post(f"/api/admin/experiments/{target['id']}/archive")
    assert archive.status_code == 200
    assert archive.json()["archived_at"] is not None

    active = client.get("/api/admin/experiments").json()
    active_ids = {item["id"] for item in active}
    assert target["id"] not in active_ids
    assert keep["id"] in active_ids

    archived = client.get("/api/admin/experiments", params={"archived": True}).json()
    archived_ids = {item["id"] for item in archived}
    assert archived_ids == {target["id"]}


def test_unarchive_returns_experiment_to_active_list(client: TestClient):
    target = _create_experiment(client)
    client.post(f"/api/admin/experiments/{target['id']}/archive")

    unarchive = client.post(f"/api/admin/experiments/{target['id']}/unarchive")
    assert unarchive.status_code == 200
    assert unarchive.json()["archived_at"] is None

    active_ids = {item["id"] for item in client.get("/api/admin/experiments").json()}
    assert target["id"] in active_ids
    archived = client.get("/api/admin/experiments", params={"archived": True}).json()
    assert archived == []


def test_get_experiment_returns_single_by_id(client: TestClient):
    created = _create_experiment(client)

    response = client.get(f"/api/admin/experiments/{created['id']}")
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == created["id"]
    assert body["question_count"] == 0
    assert body["rating_count"] == 0


def test_get_experiment_resolves_archived_experiment(client: TestClient):
    created = _create_experiment(client)
    client.post(f"/api/admin/experiments/{created['id']}/archive")

    # The list hides archived rows, but a direct fetch must still resolve one
    # so the detail page can open it.
    response = client.get(f"/api/admin/experiments/{created['id']}")
    assert response.status_code == 200
    assert response.json()["archived_at"] is not None


def test_get_experiment_missing_returns_404(client: TestClient):
    response = client.get("/api/admin/experiments/999999")
    assert response.status_code == 404
    assert response.json()["detail"] == "Experiment not found"


def test_list_filters_by_status(client: TestClient, sync_engine):
    draft = _create_experiment(client)
    launched = _create_experiment(client)
    _mark_experiment_status(sync_engine, launched["id"], "LAUNCH")

    launch_only = client.get("/api/admin/experiments", params={"status": "LAUNCH"}).json()
    assert {item["id"] for item in launch_only} == {launched["id"]}

    draft_only = client.get("/api/admin/experiments", params={"status": "DRAFT"}).json()
    assert {item["id"] for item in draft_only} == {draft["id"]}


def test_list_filters_by_name_search(client: TestClient):
    match = client.post(
        "/api/admin/experiments",
        json={"name": "Factuality study", "num_ratings_per_question": 2},
    ).json()
    client.post(
        "/api/admin/experiments",
        json={"name": "Sentiment study", "num_ratings_per_question": 2},
    )

    # Case-insensitive substring match on the public name.
    hits = client.get("/api/admin/experiments", params={"search": "factual"}).json()
    assert {item["id"] for item in hits} == {match["id"]}


def test_list_search_matches_internal_name(client: TestClient):
    match = client.post(
        "/api/admin/experiments",
        json={
            "name": "Public label",
            "internal_name": "Q3 pilot — Sander",
            "num_ratings_per_question": 2,
        },
    ).json()
    client.post(
        "/api/admin/experiments",
        json={"name": "Another public label", "num_ratings_per_question": 2},
    )

    hits = client.get("/api/admin/experiments", params={"search": "q3 pilot"}).json()
    assert {item["id"] for item in hits} == {match["id"]}


def test_list_include_archived_returns_active_and_archived(client: TestClient):
    active = _create_experiment(client)
    archived = _create_experiment(client)
    assert client.post(f"/api/admin/experiments/{archived['id']}/archive").status_code == 200

    # include_archived returns both, unlike the default (active only) or the
    # archived=true filter (archived only).
    both = client.get("/api/admin/experiments", params={"include_archived": True}).json()
    assert {item["id"] for item in both} == {active["id"], archived["id"]}

    default = client.get("/api/admin/experiments").json()
    assert {item["id"] for item in default} == {active["id"]}


def test_list_spend_sums_round_total_cost(client: TestClient, sync_engine):
    exp = _create_experiment(client)
    _insert_round(sync_engine, experiment_id=exp["id"], round_number=0, total_cost=620)
    _insert_round(sync_engine, experiment_id=exp["id"], round_number=1, total_cost=240)
    # A round Prolific has not costed yet (NULL total_cost) contributes nothing.
    _insert_round(sync_engine, experiment_id=exp["id"], round_number=2, total_cost=None)

    item = next(i for i in client.get("/api/admin/experiments").json() if i["id"] == exp["id"])
    assert item["spend_minor_units"] == 860


def test_list_spend_zero_without_synced_rounds(client: TestClient):
    exp = _create_experiment(client)
    item = next(i for i in client.get("/api/admin/experiments").json() if i["id"] == exp["id"])
    assert item["spend_minor_units"] == 0


def test_upload_questions_records_upload_and_stats(client: TestClient):
    experiment = _create_experiment(client)
    experiment_id = experiment["id"]

    _upload_questions(client, experiment_id)

    uploads_response = client.get(f"/api/admin/experiments/{experiment_id}/uploads")
    stats_response = client.get(f"/api/admin/experiments/{experiment_id}/stats")

    assert uploads_response.status_code == 200
    assert len(uploads_response.json()) == 1
    assert uploads_response.json()[0]["question_count"] == 2

    assert stats_response.status_code == 200
    stats_payload = stats_response.json()
    assert stats_payload["total_questions"] == 2
    assert stats_payload["total_ratings"] == 0


def test_upload_rejects_non_csv_file(client: TestClient):
    experiment = _create_experiment(client)

    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("questions.txt", "nope", "text/plain")},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "csv" in detail and "parquet" in detail


def _csv_with_meta(meta: dict | str) -> str:
    meta_str = meta if isinstance(meta, str) else json.dumps(meta)
    return (
        f"#META: {meta_str}\n"
        "question_id,question_text,gt_answer,options,question_type\n"
        "q1,Is this useful?,Yes,Yes|No,MC\n"
        "q2,Explain why,,,\n"
    )


def _fetch_experiment(client: TestClient, experiment_id: int) -> dict:
    # No GET-by-id endpoint exists; pull the list and pick ours out.
    items = client.get("/api/admin/experiments").json()
    return next(item for item in items if item["id"] == experiment_id)


def test_upload_with_meta_header_populates_experiment(client: TestClient):
    experiment = _create_experiment(client)
    meta = {
        "description": "Pilot dataset on x.",
        "system_prompt": "You are an evaluator.",
        "human_prompt_prefix": "When you see the text below, do you think x or y?",
        "human_prompt_suffix": "Pick the option that best matches.",
        "prolific_pool": "uk_representative_sample",
    }

    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("with_meta.csv", _csv_with_meta(meta), "text/csv")},
    )
    assert response.status_code == 200
    body = response.json()
    assert sorted(body["meta_applied"]) == sorted(meta.keys())
    assert body["meta_conflicts"] == []

    refreshed = _fetch_experiment(client, experiment["id"])
    for key, value in meta.items():
        assert refreshed[key] == value

    uploads = client.get(f"/api/admin/experiments/{experiment['id']}/uploads").json()
    assert uploads[0]["dataset_meta"] == meta


def test_upload_second_csv_with_differing_meta_keeps_existing(client: TestClient):
    experiment = _create_experiment(client)
    client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("first.csv", _csv_with_meta({"description": "first"}), "text/csv")},
    )
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("second.csv", _csv_with_meta({"description": "second"}), "text/csv")},
    )
    assert response.status_code == 200
    body = response.json()
    # Second upload's value disagreed — reported as a conflict, not applied.
    assert body["meta_applied"] == []
    assert body["meta_conflicts"] == ["description"]

    refreshed = _fetch_experiment(client, experiment["id"])
    assert refreshed["description"] == "first"


def test_upload_second_csv_with_identical_meta_reports_neither_applied_nor_conflict(
    client: TestClient,
):
    # Re-declaring the same value the experiment already has is a no-op: not a
    # conflict (nothing disagrees) and not "applied" (nothing was written).
    experiment = _create_experiment(client)
    client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("first.csv", _csv_with_meta({"description": "same"}), "text/csv")},
    )
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("second.csv", _csv_with_meta({"description": "same"}), "text/csv")},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["meta_applied"] == []
    assert body["meta_conflicts"] == []


def test_upload_handles_utf8_bom_in_csv(client: TestClient):
    # Excel "Save As CSV UTF-8" and pandas' `encoding="utf-8-sig"` both emit a
    # leading BOM. The parser must consume it so the `#META:` line is recognised.
    experiment = _create_experiment(client)
    csv_body = "\ufeff" + _csv_with_meta({"description": "from bom file"})
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("bom.csv", csv_body.encode("utf-8"), "text/csv")},
    )
    assert response.status_code == 200
    assert response.json()["meta_applied"] == ["description"]
    refreshed = _fetch_experiment(client, experiment["id"])
    assert refreshed["description"] == "from bom file"


def test_upload_rejects_invalid_meta_json(client: TestClient):
    experiment = _create_experiment(client)
    csv_body = "#META: not json at all\nquestion_id,question_text\nq1,hello\n"
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("bad.csv", csv_body, "text/csv")},
    )
    assert response.status_code == 400
    assert "Invalid #META: JSON" in response.json()["detail"]


def test_upload_rejects_unknown_meta_keys(client: TestClient):
    experiment = _create_experiment(client)
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("bad.csv", _csv_with_meta({"description": "ok", "wat": 1}), "text/csv")},
    )
    assert response.status_code == 400
    assert "Unknown dataset metadata keys" in response.json()["detail"]
    assert "wat" in response.json()["detail"]


def test_upload_without_meta_header_still_works(client: TestClient):
    # Backwards-compat: legacy CSVs without a #META: line must parse exactly as before.
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    refreshed = _fetch_experiment(client, experiment["id"])
    assert refreshed["description"] is None
    assert refreshed["system_prompt"] is None
    uploads = client.get(f"/api/admin/experiments/{experiment['id']}/uploads").json()
    assert uploads[0]["dataset_meta"] is None


def test_rater_session_exposes_prefix_and_suffix(client: TestClient):
    # Prefix + suffix travel with the rater session (constant for the session,
    # not per-question) so the question-fetch payload stays small.
    experiment = _create_experiment(client)
    client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={
            "file": (
                "with_meta.csv",
                _csv_with_meta(
                    {
                        "human_prompt_prefix": "When you see the text below, do you think x or y?",
                        "human_prompt_suffix": "Pick the option that best matches.",
                    }
                ),
                "text/csv",
            )
        },
    )
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_HP")
    assert (
        session_payload["human_prompt_prefix"]
        == "When you see the text below, do you think x or y?"
    )
    assert session_payload["human_prompt_suffix"] == "Pick the option that best matches."


def test_rater_session_prefix_suffix_null_when_unset(client: TestClient):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_NO_HP")
    assert session_payload["human_prompt_prefix"] is None
    assert session_payload["human_prompt_suffix"] is None


def test_rater_session_serves_description_as_markdown(client: TestClient):
    # The description reaches the splash as the Markdown the researcher wrote;
    # the frontend renders it. Only Prolific gets the converted HTML subset.
    experiment = _create_experiment(client)
    client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={
            "file": (
                "with_meta.csv",
                _csv_with_meta({"description": "# Heading\n\n**Bold** paragraph."}),
                "text/csv",
            )
        },
    )
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_MD")
    assert session_payload["experiment_description_markdown"] == "# Heading\n\n**Bold** paragraph."


def test_update_experiment_edits_dataset_metadata(client: TestClient):
    experiment = _create_experiment(client)
    response = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={
            "assistance_method": "none",
            "description": "Manually set",
            "system_prompt": "Be precise.",
            "prolific_pool": "us_balanced",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["description"] == "Manually set"
    assert body["system_prompt"] == "Be precise."
    assert body["prolific_pool"] == "us_balanced"
    assert body["human_prompt_prefix"] is None  # untouched fields stay null
    assert body["human_prompt_suffix"] is None


def test_update_experiment_edits_public_name(client: TestClient):
    experiment = _create_experiment(client)
    response = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", "name": "  Renamed task  "},
    )
    assert response.status_code == 200, response.text
    # Whitespace is trimmed, mirroring the create path.
    assert response.json()["name"] == "Renamed task"


def test_update_experiment_rejects_empty_public_name(client: TestClient):
    experiment = _create_experiment(client)
    response = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", "name": "   "},
    )
    assert response.status_code == 400
    assert "Public name" in response.json()["detail"]


def test_update_experiment_clears_internal_name_with_empty_string(client: TestClient):
    experiment = _create_experiment(client)
    client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", "internal_name": "Working title"},
    )
    response = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", "internal_name": ""},
    )
    assert response.status_code == 200, response.text
    assert response.json()["internal_name"] is None


# ── Parquet upload ───────────────────────────────────────────────────────────
# Parquet shares the upload endpoint, the meta-conflict logic and the Question
# writer with CSV — the tests below check the format-specific bits: schema
# metadata parsing, typed-column serialisation, and extension dispatch.


def _build_parquet_bytes(
    *,
    rows: list[dict] | None = None,
    meta: dict | None = None,
) -> bytes:
    import pyarrow as pa
    import pyarrow.parquet as pq

    if rows is None:
        rows = [
            {"question_id": "q1", "question_text": "Is this useful?", "question_type": "MC"},
            {"question_id": "q2", "question_text": "Explain why", "question_type": "FT"},
        ]
    table = pa.Table.from_pylist(rows)
    if meta is not None:
        merged = {
            **(table.schema.metadata or {}),
            b"dataset_meta": json.dumps(meta).encode("utf-8"),
        }
        table = table.replace_schema_metadata(merged)
    buf = io.BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue()


def test_upload_parquet_with_dataset_meta_populates_experiment(client: TestClient):
    experiment = _create_experiment(client)
    meta = {
        "description": "Parquet pilot",
        "system_prompt": "You are an evaluator.",
        "human_prompt_prefix": "When you see the text below, do you think x or y?",
        "prolific_pool": "uk_representative_sample",
    }
    parquet_bytes = _build_parquet_bytes(meta=meta)

    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("with_meta.parquet", parquet_bytes, "application/octet-stream")},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert sorted(body["meta_applied"]) == sorted(meta.keys())
    assert body["meta_conflicts"] == []

    refreshed = _fetch_experiment(client, experiment["id"])
    for key, value in meta.items():
        assert refreshed[key] == value


def test_upload_parquet_without_meta_still_works(client: TestClient):
    experiment = _create_experiment(client)
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("no_meta.parquet", _build_parquet_bytes(), "application/octet-stream")},
    )
    assert response.status_code == 200
    assert response.json()["meta_applied"] == []

    refreshed = _fetch_experiment(client, experiment["id"])
    assert refreshed["description"] is None
    uploads = client.get(f"/api/admin/experiments/{experiment['id']}/uploads").json()
    assert uploads[0]["dataset_meta"] is None


def test_upload_parquet_serialises_list_options_and_dict_metadata(client: TestClient):
    # The colab notebook writes `options` as a typed list and `metadata` as a
    # struct. The reader must produce the same DB string forms a CSV upload
    # would: pipe-joined options and JSON-encoded metadata.
    experiment = _create_experiment(client)
    rows = [
        {
            "question_id": "q1",
            "question_text": "Is this useful?",
            "gt_answer": "Yes",
            "options": ["Yes", "No"],
            "question_type": "MC",
            "metadata": {"topic": "x", "difficulty": 2},
        }
    ]
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={
            "file": (
                "typed.parquet",
                _build_parquet_bytes(rows=rows),
                "application/octet-stream",
            )
        },
    )
    assert response.status_code == 200, response.text

    session = _start_session(client, experiment["id"], prolific_pid="PID_PQ")
    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session),
    ).json()
    # Confirms the canonical pipe-separated form reached the rater payload.
    assert question["options"] == "Yes|No"


def test_upload_parquet_rejects_unknown_meta_keys(client: TestClient):
    experiment = _create_experiment(client)
    parquet_bytes = _build_parquet_bytes(meta={"description": "ok", "wat": 1})
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("bad.parquet", parquet_bytes, "application/octet-stream")},
    )
    assert response.status_code == 400
    assert "wat" in response.json()["detail"]


def test_upload_parquet_missing_required_column(client: TestClient):
    experiment = _create_experiment(client)
    rows = [{"question_id": "q1"}]  # no question_text
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={
            "file": (
                "bad.parquet",
                _build_parquet_bytes(rows=rows),
                "application/octet-stream",
            )
        },
    )
    assert response.status_code == 400
    assert "question_text" in response.json()["detail"]


def test_upload_rejects_unsupported_extension(client: TestClient):
    # Only `.csv` and `.parquet` are accepted; anything else gets a clean 400.
    experiment = _create_experiment(client)
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("questions.json", "{}", "application/json")},
    )
    assert response.status_code == 400
    assert "csv" in response.json()["detail"]
    assert "parquet" in response.json()["detail"]


def test_upload_accepts_large_question_text_fields(client: TestClient):
    experiment = _create_experiment(client)
    large_question_text = "x" * 200_000

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["question_id", "question_text", "gt_answer", "options", "question_type"])
    writer.writerow(["long-q", large_question_text, "Yes", "Yes|No", "MC"])

    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("long_questions.csv", output.getvalue(), "text/csv")},
    )

    assert response.status_code == 200
    assert response.json()["message"] == "Uploaded 1 questions"

    stats_response = client.get(f"/api/admin/experiments/{experiment['id']}/stats")
    assert stats_response.status_code == 200
    assert stats_response.json()["total_questions"] == 1


def test_start_session_creates_new_rater_session(client: TestClient):
    experiment = _create_experiment(
        client,
        completion_url="https://app.prolific.com/submissions/complete?cc=ABCD1234",
    )

    payload = _start_session(client, experiment["id"], prolific_pid="PID_1")

    assert payload["rater_id"] > 0
    assert payload["experiment_name"] == experiment["name"]
    assert payload["completion_url"].startswith("https://app.prolific.com/")


def test_start_session_twice_resumes_same_active_session(client: TestClient):
    experiment = _create_experiment(client)

    first = _start_session(client, experiment["id"], prolific_pid="PID_RESUME")
    second = _start_session(client, experiment["id"], prolific_pid="PID_RESUME")

    assert first["rater_id"] == second["rater_id"]
    assert first["session_start"] == second["session_start"]


def test_start_session_rejects_after_end_session(client: TestClient):
    experiment = _create_experiment(client)
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_DONE")

    end_response = client.post(
        "/api/raters/end-session",
        headers=_rater_headers(session_payload),
    )
    restart_response = client.post(
        "/api/raters/start",
        params={
            "experiment_id": experiment["id"],
            "PROLIFIC_PID": "PID_DONE",
            "STUDY_ID": "STUDY_1",
            "SESSION_ID": "SESSION_PID_DONE_RESTART",
        },
    )

    assert end_response.status_code == 200
    assert restart_response.status_code == 403


def test_next_question_returns_eligible_question(client: TestClient):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_NEXT")

    response = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["question_text"] in {"Is this useful?", "Explain why"}


# ── Deep-linking one question (admin analytics -> rater preview) ─────────────
# GET /raters/questions/{id} serves a named question instead of whatever
# selection would pick. Preview sessions only: a real rater naming a question
# would consume a rating slot outside the per-experiment assignment lock.


def _question_text_by_db_id(sync_engine, experiment_id: int) -> dict[int, str]:
    """Map primary key to question_text for an experiment's questions.

    Keyed on text, not the dataset-provided question_id, because that field is
    being dropped from the rater-facing payload; question_text is uniquely
    identifying in these fixtures either way.
    """
    with sync_engine.begin() as conn:
        rows = conn.execute(
            text("SELECT id, question_text FROM questions WHERE experiment_id = :experiment_id"),
            {"experiment_id": experiment_id},
        ).all()
    return {row[0]: row[1] for row in rows}


def _start_preview_session(client: TestClient, experiment_id: int, prolific_pid: str) -> dict:
    response = client.post(
        "/api/raters/start",
        params={
            "experiment_id": experiment_id,
            "PROLIFIC_PID": prolific_pid,
            "STUDY_ID": "preview",
            "SESSION_ID": "preview",
            "preview": "true",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    consent = client.post("/api/raters/consent", headers=_rater_headers(payload))
    assert consent.status_code == 200, consent.text
    payload.update(consent.json())
    return payload


def test_preview_session_opens_the_requested_question(client: TestClient, sync_engine):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_preview_session(client, experiment["id"], "PID_PIN")
    questions = _question_text_by_db_id(sync_engine, experiment["id"])
    assert len(questions) == 2, "fixture should offer a choice, else 'requested' proves nothing"

    for db_id, question_text in questions.items():
        response = client.get(
            f"/api/raters/questions/{db_id}",
            headers=_rater_headers(session_payload),
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["id"] == db_id
        assert payload["question_text"] == question_text


def test_open_specific_question_rejected_for_real_raters(client: TestClient, sync_engine):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_NOT_PREVIEW")
    db_id = next(iter(_question_text_by_db_id(sync_engine, experiment["id"])))

    response = client.get(
        f"/api/raters/questions/{db_id}",
        headers=_rater_headers(session_payload),
    )

    assert response.status_code == 403


def test_open_specific_question_rejects_other_experiments_question(
    client: TestClient,
    sync_engine,
):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    other = _create_experiment(client)
    _upload_questions(client, other["id"])
    session_payload = _start_preview_session(client, experiment["id"], "PID_CROSS")
    foreign_id = next(iter(_question_text_by_db_id(sync_engine, other["id"])))

    response = client.get(
        f"/api/raters/questions/{foreign_id}",
        headers=_rater_headers(session_payload),
    )

    assert response.status_code == 400


def test_open_specific_question_404s_for_unknown_id(client: TestClient):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_preview_session(client, experiment["id"], "PID_MISSING")

    response = client.get(
        "/api/raters/questions/99999999",
        headers=_rater_headers(session_payload),
    )

    assert response.status_code == 404


def test_submit_rating_success_then_duplicate_rejected(client: TestClient):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_SUBMIT")

    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    submit_payload = {
        "question_id": question["id"],
        "answer": "Yes",
        "confidence": 4,
        "time_started": datetime.now(UTC).isoformat(),
    }

    first = client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json=submit_payload,
    )
    duplicate = client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json=submit_payload,
    )

    assert first.status_code == 200
    assert first.json()["success"] is True
    assert duplicate.status_code == 400


def test_submit_rating_rejects_invalid_confidence(client: TestClient):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_CONF")

    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    response = client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 9,
            "time_started": datetime.now(UTC).isoformat(),
        },
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert any(error["loc"][-1] == "confidence" for error in detail)


def test_session_status_reflects_completed_questions(client: TestClient):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_STATUS")

    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()
    client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json={
            "question_id": question["id"],
            "answer": "No",
            "confidence": 3,
            "time_started": datetime.now(UTC).isoformat(),
        },
    )

    response = client.get(
        "/api/raters/session-status",
        headers=_rater_headers(session_payload),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["questions_completed"] == 1
    assert payload["time_remaining_seconds"] > 0


def test_next_question_marks_expired_session_inactive(
    client: TestClient,
    backdate_rater_session,
):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_EXPIRED")

    backdate_rater_session(session_payload["rater_id"])

    expired_response = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    )
    status_response = client.get(
        "/api/raters/session-status",
        headers=_rater_headers(session_payload),
    )

    assert expired_response.status_code == 403
    assert expired_response.json()["detail"] == "Session expired"
    assert status_response.status_code == 200
    assert status_response.json()["is_active"] is False


def test_new_questions_stop_at_the_deadline(
    client: TestClient,
    backdate_rater_session,
):
    """Once the clock runs out the rater is served nothing new — but is NOT
    closed out, because the grace window is for finishing what they hold.

    The rater here submits first, so they hold no reservation; a rater who
    still has one gets it re-served instead (see the refresh test below).
    """
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_GRACE_SERVE")

    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()
    client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 3,
            "time_started": datetime.now(UTC).isoformat(),
        },
    )

    backdate_rater_session(session_payload["rater_id"], 61)  # 1 min past a 60 min deadline

    next_question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    )
    status = client.get("/api/raters/session-status", headers=_rater_headers(session_payload))

    assert next_question.status_code == 403
    assert next_question.json()["detail"] == "Session expired"
    assert status.json()["is_active"] is True
    assert status.json()["time_remaining_seconds"] == 0
    assert status.json()["grace_seconds_remaining"] > 0


def _realistic_headers(session_payload: dict, experiment_id: int, minutes_ago: int) -> dict:
    """Headers whose token was minted from the rater's real session_start.

    `backdate_rater_session` moves the rater row but not the token the test is
    already holding, leaving a token issued seconds ago for a session that began
    an hour back — a combination production never produces. Anything asserting
    about token expiry has to mint the token the way start_session did.
    """
    from config import get_settings
    from services.rater.session_token import issue_rater_session_token
    from session_policy import SessionPolicy

    token = issue_rater_session_token(
        get_settings(),
        rater_id=session_payload["rater_id"],
        experiment_id=experiment_id,
        session_start=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        policy=SessionPolicy(),
    )
    return {"X-Rater-Session": token}


def test_a_timed_out_session_is_actually_closed_out(
    client: TestClient,
    backdate_rater_session,
    sync_engine,
):
    """Expiry is lazy, so the only chance to record a timeout is a request that
    lands after the hard deadline. That request has to get past the token gate
    in routers/deps.py first — if the token died at the hard deadline too, the
    session would stay active forever and no timeout would ever be recorded.
    """
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_CLOSEOUT")

    # Past the hard deadline (60 + 5), with a token minted the way production does.
    backdate_rater_session(session_payload["rater_id"], 70)
    headers = _realistic_headers(session_payload, experiment["id"], 70)

    response = client.get("/api/raters/session-status", headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["is_active"] is False

    with sync_engine.begin() as conn:
        ended = conn.execute(
            text("SELECT session_end IS NOT NULL FROM raters WHERE id = :id"),
            {"id": session_payload["rater_id"]},
        ).scalar_one()
    assert ended is True


def test_refreshing_inside_the_grace_window_re_serves_the_same_question(
    client: TestClient,
    backdate_rater_session,
):
    """A refresh during grace must return the question the rater already holds.

    The frontend does not restore the question from sessionStorage — it asks
    for the next one — so a rater who reloads inside the grace window goes
    through get_next_question. Refusing them there loses exactly the answer the
    grace window exists to save. Re-serving a reservation they already hold is
    not new work, so it survives the deadline.
    """
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_GRACE_REFRESH")

    served = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    backdate_rater_session(session_payload["rater_id"], 61)

    refreshed = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    )

    assert refreshed.status_code == 200
    assert refreshed.json()["id"] == served["id"]


def test_refreshing_past_the_grace_window_is_still_refused(
    client: TestClient,
    backdate_rater_session,
):
    """Re-serving survives the deadline, not the end of the session."""
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_PAST_REFRESH")

    client.get("/api/raters/next-question", headers=_rater_headers(session_payload))
    backdate_rater_session(session_payload["rater_id"])

    refreshed = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    )

    assert refreshed.status_code == 403


def test_in_flight_question_can_be_submitted_inside_the_grace_window(
    client: TestClient,
    backdate_rater_session,
):
    """The answer being typed when the clock ran out is saved rather than
    discarded. Before issue #102 this worked only by accident, for raters who
    happened to have re-entered, and only until some other call noticed the
    session had expired."""
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_GRACE_SUBMIT")

    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    backdate_rater_session(session_payload["rater_id"], 61)

    # Polling status first must not close the session out from under the submit.
    client.get("/api/raters/session-status", headers=_rater_headers(session_payload))

    response = client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 4,
            "time_started": datetime.now(UTC).isoformat(),
        },
    )

    assert response.status_code == 200
    assert response.json()["success"] is True


def test_submit_past_the_grace_window_is_rejected(
    client: TestClient,
    backdate_rater_session,
):
    """Grace buys time to finish one question, not to keep working."""
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_PAST_GRACE")

    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    backdate_rater_session(session_payload["rater_id"])  # past the hard deadline

    response = client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 4,
            "time_started": datetime.now(UTC).isoformat(),
        },
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "Session expired"


def test_resume_does_not_extend_the_session(
    client: TestClient,
    backdate_rater_session,
):
    """Re-entering via the Prolific link re-mints a token, but against the
    original session_start — so it cannot hand out time the session has already
    spent. This was the drift that produced the accidental grace period."""
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_RESUME")

    backdate_rater_session(session_payload["rater_id"], 61)
    resumed = _start_session(client, experiment["id"], prolific_pid="PID_RESUME")

    # Still inside grace: re-entry is allowed, but buys no new questions.
    assert resumed["rater_id"] == session_payload["rater_id"]
    next_question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(resumed),
    )
    assert next_question.status_code == 403


def test_timeout_is_recorded_distinctly_from_completion(
    client: TestClient,
    backdate_rater_session,
    sync_engine,
):
    """A timed-out session and a finished one used to leave identical rows —
    `is_active = False` plus a `session_end` stamp — so the rate at which the
    clock cuts raters off could not be measured (issue #102, open question 1).
    """
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])

    timed_out = _start_session(client, experiment["id"], prolific_pid="PID_TIMEOUT")
    backdate_rater_session(timed_out["rater_id"])
    client.get("/api/raters/session-status", headers=_rater_headers(timed_out))

    finished = _start_session(client, experiment["id"], prolific_pid="PID_FINISHED")
    client.post("/api/raters/end-session", headers=_rater_headers(finished))

    with sync_engine.begin() as conn:
        rows = {
            row[0]: row[1]
            for row in conn.execute(
                text("SELECT id, timed_out FROM raters WHERE id = ANY(:ids)"),
                {"ids": [timed_out["rater_id"], finished["rater_id"]]},
            ).all()
        }

    assert rows[timed_out["rater_id"]] is True
    assert rows[finished["rater_id"]] is False


def test_restarting_a_preview_clears_a_previous_timeout(
    client: TestClient,
    backdate_rater_session,
    sync_engine,
):
    """A preview rater that timed out once must not stay timed out forever.

    `expire_rater_if_past_grace` has no preview guard, so an admin who leaves a
    preview tab open past the deadline gets the flag set. The preview-restart
    branch resets is_active, session_start and session_end — the flag has to
    travel with them, or the "Ran Out Of Time" tile counts a run that has since
    completed cleanly.
    """
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])

    first = _start_preview_session(client, experiment["id"], "PID_PREVIEW_TIMEOUT")
    backdate_rater_session(first["rater_id"])
    client.get("/api/raters/session-status", headers=_rater_headers(first))

    with sync_engine.begin() as conn:
        assert (
            conn.execute(
                text("SELECT timed_out FROM raters WHERE id = :id"), {"id": first["rater_id"]}
            ).scalar_one()
            is True
        ), "precondition: the idle preview session was marked timed out"

    # The admin reopens the preview link and runs it through cleanly.
    second = _start_preview_session(client, experiment["id"], "PID_PREVIEW_TIMEOUT")
    client.post("/api/raters/end-session", headers=_rater_headers(second))

    analytics = client.get(
        f"/api/admin/experiments/{experiment['id']}/analytics",
        params={"include_preview": "true"},
    ).json()

    assert analytics["overview"]["timed_out_raters"] == 0


def test_analytics_counts_raters_who_timed_out_with_nothing_submitted(
    client: TestClient,
    backdate_rater_session,
):
    """The case most worth seeing is also the one ratings-derived analytics
    cannot show: a rater who turned up, ran out of time, and submitted nothing
    never appears in the ratings join at all."""
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])

    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_ZERO_RATINGS")
    backdate_rater_session(session_payload["rater_id"])
    client.get("/api/raters/session-status", headers=_rater_headers(session_payload))

    analytics = client.get(f"/api/admin/experiments/{experiment['id']}/analytics").json()

    assert analytics["overview"]["total_ratings"] == 0
    assert analytics["overview"]["timed_out_raters"] == 1


def test_create_experiment_accepts_a_session_duration(client: TestClient):
    response = client.post(
        "/api/admin/experiments",
        json={
            "name": _unique_name("long-task"),
            "num_ratings_per_question": 2,
            "session_duration_minutes": 120,
        },
    )

    assert response.status_code == 200
    assert response.json()["session_duration_minutes"] == 120


def test_create_experiment_defaults_to_one_hour(client: TestClient):
    """Experiments that say nothing behave exactly as they did before the
    session length became configurable."""
    assert _create_experiment(client)["session_duration_minutes"] == 60


@pytest.mark.parametrize("duration", [0, 1, 121, 241, 10000, -30])
def test_create_experiment_rejects_out_of_range_durations(client: TestClient, duration: int):
    response = client.post(
        "/api/admin/experiments",
        json={"name": _unique_name("bad-duration"), "session_duration_minutes": duration},
    )

    assert response.status_code == 422


def test_questions_are_served_past_the_default_hour_on_a_long_experiment(
    client: TestClient,
    backdate_rater_session,
):
    """The point of the whole change: at 120 minutes a rater 90 minutes in is
    still working, where before every clock cut them off at 60."""
    experiment = client.post(
        "/api/admin/experiments",
        json={
            "name": _unique_name("two-hour"),
            "num_ratings_per_question": 2,
            "session_duration_minutes": 120,
        },
    ).json()
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_LONG")

    backdate_rater_session(session_payload["rater_id"], 90)

    response = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    )
    status = client.get("/api/raters/session-status", headers=_rater_headers(session_payload))

    assert response.status_code == 200
    assert status.json()["is_active"] is True
    # 120 - 90 = 30 minutes left, not a negative number against a 60 minute clock.
    assert status.json()["time_remaining_seconds"] > 20 * 60


def test_long_experiment_token_outlives_the_default_hour(
    client: TestClient,
    backdate_rater_session,
):
    """The token is derived from the session length, so it cannot be the thing
    that cuts a long session off at 60 minutes."""
    experiment = client.post(
        "/api/admin/experiments",
        json={"name": _unique_name("token-long"), "session_duration_minutes": 120},
    ).json()
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_TOKEN_LONG")

    backdate_rater_session(session_payload["rater_id"], 100)

    # A token minted as `now + 3600` would have died 40 minutes ago.
    assert (
        client.get("/api/raters/next-question", headers=_rater_headers(session_payload)).status_code
        == 200
    )


def test_update_session_duration_is_locked_after_launch(client: TestClient, sync_engine):
    """Raters already in a session hold a session_end_time computed from the
    old value and will never hear about a change."""
    experiment = _create_experiment(client)
    _mark_experiment_status(sync_engine, experiment["id"], "LAUNCH")

    response = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", "session_duration_minutes": 120},
    )

    assert response.status_code == 400
    assert "session_duration_minutes" in response.json()["detail"]


def test_update_session_duration_allowed_while_draft(client: TestClient):
    experiment = _create_experiment(client)

    response = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", "session_duration_minutes": 120},
    )

    assert response.status_code == 200
    assert response.json()["session_duration_minutes"] == 120


# Columns duplicate_experiment deliberately does not carry over. Anything else
# must be copied — the duplicate is built with an explicit field-by-field
# constructor, so a column left out is silently dropped rather than erroring.
_NOT_COPIED_ON_DUPLICATE = {
    "id",
    "name",
    "internal_name",
    "created_at",
    "status",
    "archived_at",
    "prolific_completion_url",
    "prolific_participant_group_id",
    # Pre-existing: assistance config is re-chosen on the copy.
    "assistance_method",
    "assistance_params",
}


def test_duplicate_copies_every_column_it_should(client: TestClient, sync_engine):
    """Guard against the silent-data-loss trap: add a column to Experiment and
    forget duplicate_experiment, and the copy quietly gets the default."""
    from models import Experiment

    experiment = client.post(
        "/api/admin/experiments",
        json={
            "name": _unique_name("dup-source"),
            "num_ratings_per_question": 4,
            "session_duration_minutes": 110,
        },
    ).json()
    client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={
            "assistance_method": "none",
            "description": "desc",
            "system_prompt": "sys",
            "human_prompt_prefix": "pre",
            "human_prompt_suffix": "suf",
            "prolific_pool": "pool",
        },
    )

    copy_response = client.post(f"/api/admin/experiments/{experiment['id']}/duplicate")
    assert copy_response.status_code == 200
    copy_id = copy_response.json()["id"]

    columns = [c.name for c in Experiment.__table__.columns]
    checked = [c for c in columns if c not in _NOT_COPIED_ON_DUPLICATE]
    assert "session_duration_minutes" in checked

    with sync_engine.begin() as conn:
        rows = {
            row[0]: row
            for row in conn.execute(
                text(f"SELECT id, {', '.join(checked)} FROM experiments WHERE id = ANY(:ids)"),
                {"ids": [experiment["id"], copy_id]},
            ).all()
        }

    assert rows[experiment["id"]][1:] == rows[copy_id][1:]


def test_export_ratings_streams_large_dataset_in_chunks(client: TestClient, sync_engine):
    settings = get_settings()
    row_count = settings.testing.export_seed_row_count
    experiment = _create_experiment(client)
    _seed_export_dataset(sync_engine, experiment["id"], row_count=row_count)

    with client.stream("GET", f"/api/admin/experiments/{experiment['id']}/export") as response:
        assert response.status_code == 200
        assert "text/csv" in response.headers["content-type"]
        chunks = list(response.iter_text())

    assert len(chunks) >= 1

    parsed_rows = list(csv.reader(io.StringIO("".join(chunks))))
    assert parsed_rows[0][0] == "rating_id"
    assert "parent_question_id" in parsed_rows[0]
    assert "parent_row_id" in parsed_rows[0]
    assert "parent_question_text" not in parsed_rows[0]
    assert len(parsed_rows) == row_count + 1


def test_analytics_endpoint_returns_expected_payload_shape(client: TestClient):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_ANALYTICS")

    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    submit_response = client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 4,
            "time_started": datetime.now(UTC).isoformat(),
        },
    )
    assert submit_response.status_code == 200

    analytics_response = client.get(f"/api/admin/experiments/{experiment['id']}/analytics")
    assert analytics_response.status_code == 200

    payload = analytics_response.json()
    overview = payload["overview"]
    assert payload["experiment_name"] == experiment["name"]
    assert overview["total_questions"] == 2
    assert overview["total_ratings"] == 1
    assert overview["total_raters"] == 1
    assert isinstance(payload["questions"], list) and len(payload["questions"]) == 1
    assert isinstance(payload["raters"], list) and len(payload["raters"]) == 1
    assert payload["questions"][0]["answer_distribution"] == {"Yes": 1}
    # Primary key rides along beside the dataset-provided question_id so the
    # admin table can deep-link into the rater preview.
    assert payload["questions"][0]["question_db_id"] == question["id"]


def test_migration_runner_current_and_history_commands_succeed():
    revision_pattern = re.compile(r'^revision:\s*str\s*=\s*"([^"]+)"', re.MULTILINE)
    down_pattern = re.compile(r"^down_revision:\s*.*=\s*(.+)$", re.MULTILINE)
    revisions: set[str] = set()
    down_revisions: set[str] = set()

    for path in (BACKEND_DIR / "alembic" / "versions").glob("*.py"):
        if path.name == "__init__.py":
            continue
        content = path.read_text()
        revision_match = revision_pattern.search(content)
        assert revision_match is not None
        revisions.add(revision_match.group(1))

        down_match = down_pattern.search(content)
        assert down_match is not None
        down_raw = down_match.group(1).strip()
        if down_raw == "None":
            continue
        for revision in re.findall(r'"([^"]+)"', down_raw):
            down_revisions.add(revision)

    assert revisions
    head_revisions = sorted(revisions - down_revisions)
    assert len(head_revisions) == 1, f"alembic has more than one head: {head_revisions}"

    current = subprocess.run(
        ["sh", "scripts/migrate.sh", "current"],
        cwd=BACKEND_DIR,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
    )
    history = subprocess.run(
        ["sh", "scripts/migrate.sh", "history"],
        cwd=BACKEND_DIR,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
    )

    assert current.returncode == 0
    assert history.returncode == 0

    current_output = f"{current.stdout}\n{current.stderr}"
    history_output = f"{history.stdout}\n{history.stderr}"
    assert "(head)" in current_output
    assert any(rev in current_output for rev in head_revisions)
    for revision_id in revisions:
        assert revision_id in history_output


def test_app_creation_succeeds_with_default_env():
    env = os.environ.copy()
    env.setdefault("APP_SECRET_KEY", "test-secret")

    result = subprocess.run(
        [sys.executable, "-c", "from main import create_app; create_app(); print('ok')"],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "ok" in result.stdout


# ── Prolific integration tests ──────────────────────────────────────────────
# These use respx to mock outbound httpx calls to the Prolific API, verifying
# the full path: TestClient → FastAPI → service → Prolific client → mock.

PROLIFIC_BASE = "https://api.prolific.com/api/v1"
PROLIFIC_STUDY_ID = "65abc123def456"


@pytest.fixture()
def enable_prolific():
    """Temporarily enable Prolific by setting an API token on the cached settings.

    Also sets a project_id since participant-group creation requires it; without
    this the fixture is non-hermetic and passes locally only when the dev .env
    happens to set PROLIFIC__PROJECT_ID.
    """
    settings = get_settings()
    original_token = settings.prolific.api_token
    original_project_id = settings.prolific.project_id
    settings.prolific.api_token = "test-token"
    settings.prolific.project_id = "test-project"
    yield settings
    settings.prolific.api_token = original_token
    settings.prolific.project_id = original_project_id


def _prolific_experiment_payload() -> dict:
    return {
        "name": _unique_name("prolific-exp"),
        "num_ratings_per_question": 2,
        "prolific_completion_url": None,
    }


def _pilot_payload() -> dict:
    return {
        "description": "Test study",
        "estimated_completion_time": 10,
        "reward": 500,
        "pilot_places": 5,
        "device_compatibility": ["desktop"],
    }


def _mock_create_study(*, status: int = 200, study_id: str = PROLIFIC_STUDY_ID) -> respx.Route:
    body = {"id": study_id, "status": "UNPUBLISHED"} if status == 200 else {}
    # Every round launch (including pilot) now ensures the experiment's own
    # participant group exists — attach a default mock so tests that don't
    # care about groups don't have to register one explicitly.
    _install_default_participant_group_mock()
    return respx.post(f"{PROLIFIC_BASE}/studies/").mock(return_value=Response(status, json=body))


def _install_default_participant_group_mock() -> respx.Route:
    """Register a side-effect mock that echoes each request's `name` field as
    the returned group ID. Lets tests that need to distinguish groups derive
    expected IDs from the experiment they belong to."""

    def responder(request):
        body = json.loads(request.content.decode())
        name = body.get("name", "test-group")
        return Response(200, json={"id": name, "name": name, "project_id": "p"})

    return respx.post(f"{PROLIFIC_BASE}/participant-groups/").mock(side_effect=responder)


def _mock_publish_study(*, study_id: str = PROLIFIC_STUDY_ID) -> respx.Route:
    # Publishing now refreshes the study description first, so the time-limit
    # note cannot go stale between round creation and the listing going live.
    # Attach a default mock for that PATCH so tests that don't care about the
    # description don't each have to register one — same reasoning as the
    # participant-group mock on _mock_create_study.
    # Registered after any mock the test set up itself, so respx's first-match
    # ordering leaves an explicit one in charge.
    _mock_update_study(study_id=study_id)
    return respx.post(f"{PROLIFIC_BASE}/studies/{study_id}/transition/").mock(
        return_value=Response(200, json={"id": study_id, "status": "ACTIVE"})
    )


def _mock_close_study(
    *,
    study_id: str = PROLIFIC_STUDY_ID,
    closed_status: str = "AWAITING_REVIEW",
) -> respx.Route:
    return respx.post(f"{PROLIFIC_BASE}/studies/{study_id}/transition/").mock(
        return_value=Response(200, json={"id": study_id, "status": closed_status})
    )


def _mock_delete_study(*, study_id: str = PROLIFIC_STUDY_ID, status: int = 204) -> respx.Route:
    body = {} if status == 204 else {"error": "fail"}
    return respx.delete(f"{PROLIFIC_BASE}/studies/{study_id}/").mock(
        return_value=Response(status, json=body)
    )


def _mock_get_study(
    *,
    study_id: str = PROLIFIC_STUDY_ID,
    study_status: str = "ACTIVE",
    total_cost: int | None = None,
    fees_percentage: float | None = None,
    vat_percentage: float | None = None,
    fees_per_submission: float | None = None,
    status: int = 200,
) -> respx.Route:
    body = {"id": study_id, "status": study_status} if status == 200 else {"error": "fail"}
    if status == 200 and total_cost is not None:
        body["total_cost"] = total_cost
    if status == 200 and fees_percentage is not None:
        body["fees_percentage"] = fees_percentage
        body["vat_percentage"] = vat_percentage if vat_percentage is not None else 0.0
        body["fees_per_submission"] = (
            fees_per_submission if fees_per_submission is not None else 0.0
        )
    return respx.get(f"{PROLIFIC_BASE}/studies/{study_id}/").mock(
        return_value=Response(status, json=body)
    )


def _mock_project(
    *,
    project_id: str,
    workspace_id: str | None = "WS_ABC",
    status: int = 200,
) -> respx.Route:
    if status == 200:
        body: dict = {"id": project_id}
        if workspace_id is not None:
            body["workspace"] = workspace_id
    else:
        body = {}
    return respx.get(f"{PROLIFIC_BASE}/projects/{project_id}/").mock(
        return_value=Response(status, json=body)
    )


def _mock_workspace_balance(
    *,
    workspace_id: str,
    currency_code: str = "USD",
    status: int = 200,
) -> respx.Route:
    body = (
        {
            "currency_code": currency_code,
            "total_balance": 0,
            "available_balance": 0,
        }
        if status == 200
        else {}
    )
    return respx.get(f"{PROLIFIC_BASE}/workspaces/{workspace_id}/balance/").mock(
        return_value=Response(status, json=body)
    )


def _mock_update_study(
    *,
    study_id: str = PROLIFIC_STUDY_ID,
    status: int = 200,
) -> respx.Route:
    body = {"id": study_id, "status": "UNPUBLISHED"} if status == 200 else {"error": "fail"}
    return respx.patch(f"{PROLIFIC_BASE}/studies/{study_id}/").mock(
        return_value=Response(status, json=body)
    )


def _mock_submissions(
    *,
    study_id: str = PROLIFIC_STUDY_ID,
    statuses: list[str] | None = None,
    count: int | None = None,
    status: int = 200,
    results_key: bool = True,
) -> respx.Route:
    """Mock a study's submission list, one entry per status in `statuses`.

    `results_key=False` sends a 200 with no submission list, the malformed-body
    case that must not be mistaken for a study with zero submissions.
    """
    results = [{"id": f"SUB_{i}", "status": st} for i, st in enumerate(statuses or [])]
    if status != 200:
        body: dict = {"error": "fail"}
    elif not results_key:
        body = {"results": None, "meta": {"count": 0}}
    else:
        body = {"results": results, "meta": {"count": count if count is not None else len(results)}}
    return respx.get(f"{PROLIFIC_BASE}/studies/{study_id}/submissions/").mock(
        return_value=Response(status, json=body)
    )


def _mock_current_user(
    *,
    fees_percentage: float | None = 0.3333333333333333,
    vat_percentage: float = 0.0,
    fees_per_submission: float = 0.0,
    status: int = 200,
) -> respx.Route:
    body: dict = {"id": "USER_ABC"}
    if status == 200 and fees_percentage is not None:
        body["fees_percentage"] = fees_percentage
        body["vat_percentage"] = vat_percentage
        body["fees_per_submission"] = fees_per_submission
    return respx.get(f"{PROLIFIC_BASE}/users/me/").mock(return_value=Response(status, json=body))


@pytest.fixture(autouse=True)
def _reset_prolific_currency_cache():
    # Module-level cache in services.admin.prolific persists across tests in
    # the same process; reset it so each test sees a clean lookup state.
    from services.admin.prolific import _reset_currency_cache, _reset_pricing_cache

    _reset_currency_cache()
    _reset_pricing_cache()
    yield
    _reset_currency_cache()
    _reset_pricing_cache()


def _patch_commit_to_fail_for_round(
    monkeypatch: pytest.MonkeyPatch,
    *,
    round_number: int,
) -> None:
    original_commit = AsyncSession.commit
    state = {"failed": False}

    async def failing_commit(self: AsyncSession, *args, **kwargs):
        pending_rounds = [
            obj
            for obj in self.sync_session.new
            if isinstance(obj, ExperimentRound) and obj.round_number == round_number
        ]
        if pending_rounds and not state["failed"]:
            state["failed"] = True
            raise IntegrityError(
                "forced experiment_round conflict",
                params=None,
                orig=Exception("forced experiment_round conflict"),
            )
        return await original_commit(self, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "commit", failing_commit)


def _create_prolific_experiment(client: TestClient) -> tuple[dict, dict]:
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()
    _make_launchable(client, experiment["id"])

    _mock_create_study()
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 200, pilot_resp.text
    return experiment, pilot_resp.json()


@respx.mock
def test_prolific_create_stores_study_id(client: TestClient, enable_prolific):
    experiment, pilot = _create_prolific_experiment(client)

    assert pilot["prolific_study_id"] == PROLIFIC_STUDY_ID
    assert pilot["prolific_study_status"] == "UNPUBLISHED"
    assert pilot["prolific_study_url"] is not None
    assert PROLIFIC_STUDY_ID in pilot["prolific_study_url"]

    experiments = client.get("/api/admin/experiments").json()
    stored = next(item for item in experiments if item["id"] == experiment["id"])
    assert stored["prolific_completion_url"] is not None
    rounds = client.get(f"/api/admin/experiments/{experiment['id']}/prolific/rounds").json()
    assert [round_["round_number"] for round_ in rounds] == [0]


@respx.mock
def test_prolific_round_names_include_round_label(client: TestClient, enable_prolific):
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    pilot_route = _mock_create_study(study_id="PILOT_STUDY")
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 200, pilot_resp.text
    assert pilot_route.called
    pilot_payload = json.loads(pilot_route.calls[-1].request.content.decode())
    assert pilot_payload["name"] == f"{experiment['name']} - Pilot"

    _mock_publish_study(study_id="PILOT_STUDY")
    publish_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/publish"
    )
    assert publish_resp.status_code == 200

    _mock_close_study(study_id="PILOT_STUDY")
    close_resp = client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/close")
    assert close_resp.status_code == 200

    round_route = _mock_create_study(study_id="ROUND_1_STUDY")
    round_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds",
        json={"places": 4},
    )
    assert round_resp.status_code == 200, round_resp.text
    assert round_route.called
    round_payload = json.loads(round_route.calls[-1].request.content.decode())
    assert round_payload["name"] == f"{experiment['name']} - Round 1"


@respx.mock
def test_prolific_create_failure_returns_502(client: TestClient, enable_prolific):
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    _mock_create_study(status=500)

    _make_launchable(client, experiment["id"])
    resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )

    assert resp.status_code == 502

    # Experiment remains, but no rounds were created and no study is linked.
    experiments = client.get("/api/admin/experiments").json()
    stored = next(item for item in experiments if item["id"] == experiment["id"])
    assert stored["prolific_completion_url"] is None
    rounds = client.get(f"/api/admin/experiments/{experiment['id']}/prolific/rounds").json()
    assert rounds == []


@respx.mock
def test_prolific_create_includes_project_when_set(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(get_settings().prolific, "project_id", "PROJ_ABC")
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    sent = json.loads(route.calls[-1].request.content.decode())
    assert sent["project"] == "PROJ_ABC"


@respx.mock
def test_prolific_create_omits_project_when_unset(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    # When project_id is empty, the field must be absent from the payload —
    # sending an empty string would 400 from Prolific.
    monkeypatch.setattr(get_settings().prolific, "project_id", "")
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    sent = json.loads(route.calls[-1].request.content.decode())
    assert "project" not in sent


@respx.mock
def test_prolific_create_failure_propagates_message(client: TestClient, enable_prolific):
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    # Pilot launch now ensures the experiment's own participant group before
    # creating the study — mock the group create so the study POST is what
    # actually returns the 400 we want to test.
    _install_default_participant_group_mock()
    respx.post(f"{PROLIFIC_BASE}/studies/").mock(
        return_value=Response(
            400,
            json={"error": {"detail": "Reward must be at least 100"}},
        )
    )

    _make_launchable(client, experiment["id"])
    resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert resp.status_code == 502
    assert "Reward must be at least 100" in resp.json()["detail"]


@respx.mock
def test_prolific_second_pilot_is_rejected(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)

    _make_launchable(client, experiment["id"])
    resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "A pilot study has already been run for this experiment"


@respx.mock
def test_prolific_pilot_commit_conflict_deletes_orphaned_study(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    _patch_commit_to_fail_for_round(monkeypatch, round_number=0)
    create_route = _mock_create_study(study_id="PILOT_ORPHAN")
    delete_route = _mock_delete_study(study_id="PILOT_ORPHAN")

    _make_launchable(client, experiment["id"])
    resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == "A pilot study has already been run for this experiment"
    assert create_route.called
    assert delete_route.called

    rounds = client.get(f"/api/admin/experiments/{experiment['id']}/prolific/rounds").json()
    assert rounds == []


@respx.mock
def test_prolific_recommendation_returns_zeros_before_ratings(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)

    resp = client.get(f"/api/admin/experiments/{experiment['id']}/prolific/recommend")

    assert resp.status_code == 200
    assert resp.json() == {
        "avg_time_per_question_seconds": 0.0,
        "remaining_rating_actions": 0,
        "total_hours_remaining": 0.0,
        "recommended_places": 0,
        "is_complete": False,
    }


@respx.mock
def test_prolific_recommendation_updates_after_pilot_rating(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_PILOT_RATER")

    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    started_at = datetime.now(UTC) - timedelta(seconds=45)
    submit_resp = client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 4,
            "time_started": started_at.isoformat(),
        },
    )
    assert submit_resp.status_code == 200

    resp = client.get(f"/api/admin/experiments/{experiment['id']}/prolific/recommend")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["avg_time_per_question_seconds"] > 0
    assert payload["remaining_rating_actions"] == 3
    assert payload["total_hours_remaining"] > 0
    # 2 questions at target 2 with 1 rating collected: the unrated question
    # still needs 2 ratings from distinct raters, so 2 places is the floor
    # regardless of how fast raters are.
    assert payload["recommended_places"] == 2
    assert payload["is_complete"] is False


@respx.mock
def test_prolific_recommendation_honors_include_preview(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)

    response = client.post(
        "/api/raters/start",
        params={
            "experiment_id": experiment["id"],
            "PROLIFIC_PID": "PID_PREVIEW",
            "STUDY_ID": "STUDY_PREVIEW",
            "SESSION_ID": "SESSION_PREVIEW",
            "preview": "true",
        },
    )
    assert response.status_code == 200
    session_payload = response.json()
    consent = client.post("/api/raters/consent", headers=_rater_headers(session_payload))
    assert consent.status_code == 200
    session_payload.update(consent.json())

    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    submit_resp = client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 4,
            "time_started": (datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
        },
    )
    assert submit_resp.status_code == 200

    default_resp = client.get(f"/api/admin/experiments/{experiment['id']}/prolific/recommend")
    preview_resp = client.get(
        f"/api/admin/experiments/{experiment['id']}/prolific/recommend?include_preview=true"
    )

    assert default_resp.status_code == 200
    assert default_resp.json()["avg_time_per_question_seconds"] == 0.0
    assert preview_resp.status_code == 200
    assert preview_resp.json()["avg_time_per_question_seconds"] > 0


@respx.mock
def test_prolific_round_requires_pilot(client: TestClient, enable_prolific):
    experiment = _create_experiment(client)

    resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds",
        json={"places": 4},
    )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Run a pilot study first before launching a main round"


@respx.mock
def test_prolific_round_creation_requires_closing_previous_round(
    client: TestClient,
    enable_prolific,
):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    before_publish = client.post(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds",
        json={"places": 4},
    )
    assert before_publish.status_code == 400
    assert (
        before_publish.json()["detail"] == "Close the previous round before launching a new round"
    )

    _mock_publish_study()
    publish_resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish")
    assert publish_resp.status_code == 200

    while_active = client.post(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds",
        json={"places": 4},
    )
    assert while_active.status_code == 400
    assert while_active.json()["detail"] == "Close the previous round before launching a new round"

    _mock_close_study()
    close_resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/close")
    assert close_resp.status_code == 200
    assert close_resp.json()["status"] == "AWAITING_REVIEW"

    _mock_create_study(study_id="ROUND_STUDY")
    first_round = client.post(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds",
        json={"places": 4},
    )
    assert first_round.status_code == 200, first_round.text
    assert first_round.json()["round_number"] == 1


@respx.mock
def test_prolific_round_commit_conflict_deletes_orphaned_study(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_publish_study()
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish").status_code
        == 200
    )
    _mock_close_study()
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/close").status_code
        == 200
    )

    _patch_commit_to_fail_for_round(monkeypatch, round_number=1)
    create_route = _mock_create_study(study_id="ROUND_ORPHAN")
    delete_route = _mock_delete_study(study_id="ROUND_ORPHAN")

    resp = client.post(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds",
        json={"places": 4},
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == "A round with this number already exists for this experiment"
    assert create_route.called
    assert delete_route.called

    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()
    assert [round_["round_number"] for round_ in rounds] == [0]


@respx.mock
def test_prolific_round_commit_conflict_preserves_409_when_cleanup_fails(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_publish_study()
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish").status_code
        == 200
    )
    _mock_close_study()
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/close").status_code
        == 200
    )

    _patch_commit_to_fail_for_round(monkeypatch, round_number=1)
    _mock_create_study(study_id="ROUND_ORPHAN_DELETE_FAIL")
    delete_route = _mock_delete_study(study_id="ROUND_ORPHAN_DELETE_FAIL", status=500)

    resp = client.post(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds",
        json={"places": 4},
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == "A round with this number already exists for this experiment"
    assert delete_route.called
    assert "Failed to clean up orphaned Prolific study after local DB failure" in caplog.text


@respx.mock
def test_prolific_round_history_and_completion_url_progression(
    client: TestClient,
    enable_prolific,
):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]
    initial_experiment = next(
        item for item in client.get("/api/admin/experiments").json() if item["id"] == experiment_id
    )
    initial_completion_url = initial_experiment["prolific_completion_url"]

    _mock_publish_study()
    publish_pilot = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish")
    assert publish_pilot.status_code == 200

    _mock_close_study()
    close_pilot = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/close")
    assert close_pilot.status_code == 200

    _mock_create_study(study_id="ROUND_STUDY_1")
    round_one = client.post(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds",
        json={"places": 4},
    )
    assert round_one.status_code == 200

    _mock_publish_study(study_id="ROUND_STUDY_1")
    publish_round_one = client.post(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds/2/publish"
    )
    assert publish_round_one.status_code == 200

    _mock_close_study(study_id="ROUND_STUDY_1", closed_status="COMPLETED")
    close_round_one = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/2/close")
    assert close_round_one.status_code == 200

    _mock_create_study(study_id="ROUND_STUDY_2")
    round_two = client.post(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds",
        json={"places": 2},
    )
    assert round_two.status_code == 200

    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()
    assert [round_["round_number"] for round_ in rounds] == [0, 1, 2]
    assert [round_["places_requested"] for round_ in rounds] == [5, 4, 2]

    stored = next(
        item for item in client.get("/api/admin/experiments").json() if item["id"] == experiment_id
    )
    assert stored["prolific_completion_url"] == initial_completion_url


@respx.mock
def test_prolific_round_publish_updates_status(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    route = _mock_publish_study()
    resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish")

    assert resp.status_code == 200
    assert route.called
    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()
    assert rounds[0]["prolific_study_status"] == "ACTIVE"


@respx.mock
def test_prolific_round_edit_updates_db_and_calls_prolific(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    route = _mock_update_study()
    resp = client.patch(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds/1",
        json={"description": "Updated description", "reward": 1500, "places": 7},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["description"] == "Updated description"
    assert body["reward"] == 1500
    assert body["places_requested"] == 7
    assert route.called

    sent = json.loads(route.calls[0].request.content)
    # Description is converted to Prolific's HTML subset on the wire; the raw
    # markdown is what we store back in the DB and return in the response.
    assert sent.pop("description").startswith("<p>Updated description</p>")
    assert sent == {
        "reward": 1500,
        "total_available_places": 7,
    }


@respx.mock
def test_study_description_states_the_time_limit_before_raters_accept(
    client: TestClient, enable_prolific
):
    """Issue #102 decision 5: the study listing is the only surface a rater
    sees *before* accepting, so the time commitment has to be there. The rater
    intro screen comes after they have already taken the study, which is too
    late to stop a return.
    """
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    experiment = create_resp.json()
    route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json={**_pilot_payload(), "description": "Read the article."},
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    sent = json.loads(route.calls[-1].request.content.decode())

    assert "<b>Time limit:</b>" in sent["description"]
    assert "1 hour" in sent["description"]
    assert "5 more minutes" in sent["description"]


@respx.mock
def test_study_description_note_follows_the_experiments_session_length(
    client: TestClient, enable_prolific
):
    payload = _prolific_experiment_payload()
    payload["session_duration_minutes"] = 110
    experiment = client.post("/api/admin/experiments", json=payload).json()

    route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json={**_pilot_payload(), "description": "Read the article."},
    )

    sent = json.loads(route.calls[-1].request.content.decode())

    assert "1 hour 50 minutes" in sent["description"]


@respx.mock
def test_publishing_a_main_round_does_not_resend_the_description(
    client: TestClient, enable_prolific
):
    """The refresh only runs while the experiment can still change.

    Once the pilot's publish flips the experiment out of DRAFT the session
    length is locked, and a round's own description edits already carry the
    note — so for a main round the resend would be byte-identical. Skipping it
    keeps a transient Prolific failure from blocking a publish that has nothing
    to correct.
    """
    experiment = client.post("/api/admin/experiments", json=_prolific_experiment_payload()).json()
    _make_launchable(client, experiment["id"])

    _mock_create_study(study_id="PILOT_STUDY")
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/pilot", json=_pilot_payload())
    _mock_publish_study(study_id="PILOT_STUDY")
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/publish")
    _mock_close_study(study_id="PILOT_STUDY")
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/close")

    _mock_create_study(study_id="ROUND_1_STUDY")
    round_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds", json={"places": 4}
    )
    assert round_resp.status_code == 200, round_resp.text

    # A fresh PATCH mock, so anything it catches came from this publish alone.
    refresh = _mock_update_study(study_id="ROUND_1_STUDY")
    _mock_publish_study(study_id="ROUND_1_STUDY")
    publish_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/"
        f"{round_resp.json()['id']}/publish"
    )

    assert publish_resp.status_code == 200, publish_resp.text
    assert not refresh.called, "a locked experiment cannot have drifted, so nothing to resend"


@respx.mock
def test_publishing_refreshes_a_time_limit_note_that_went_stale(
    client: TestClient, enable_prolific
):
    """Session length stays editable until the first publish, but the note was
    baked into the Prolific description when the round was created. Publishing
    is the moment the listing becomes visible and the last moment the two can
    drift, so the description is regenerated there.

    The harmful direction is shortening: a listing promising 2 hours while the
    session gives 1 would have raters running out of time believing they had
    twice as long.
    """
    payload = _prolific_experiment_payload()
    payload["session_duration_minutes"] = 120
    experiment = client.post("/api/admin/experiments", json=payload).json()

    create_route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json={**_pilot_payload(), "description": "Read the article."},
    )
    created = json.loads(create_route.calls[-1].request.content.decode())
    assert "2 hours" in created["description"]

    # Still DRAFT, so the length is editable — and nothing has touched Prolific.
    patch_resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", "session_duration_minutes": 60},
    )
    assert patch_resp.status_code == 200, patch_resp.text

    update_route = _mock_update_study()
    _mock_publish_study()
    publish_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/publish"
    )
    assert publish_resp.status_code == 200, publish_resp.text

    assert update_route.called, "publish must resend the description"
    sent = json.loads(update_route.calls[-1].request.content.decode())
    assert "1 hour" in sent["description"]
    assert "2 hours" not in sent["description"]
    # The researcher's own words survive the regeneration.
    assert sent["description"].startswith("<p>Read the article.</p>")


@respx.mock
def test_editing_a_round_description_keeps_the_time_limit_note(client: TestClient, enable_prolific):
    """The note is generated on the way out, so an edit cannot drop it."""
    experiment, _pilot = _create_prolific_experiment(client)

    route = _mock_update_study()
    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1",
        json={"description": "Rewritten description"},
    )
    assert resp.status_code == 200, resp.text

    sent = json.loads(route.calls[-1].request.content.decode())

    assert sent["description"].startswith("<p>Rewritten description</p>")
    assert "<b>Time limit:</b>" in sent["description"]
    # The DB keeps the researcher's own words, unpolluted.
    assert resp.json()["description"] == "Rewritten description"


@respx.mock
def test_the_rater_intro_shows_the_instructions_not_the_round_listing(
    client: TestClient, enable_prolific
):
    experiment, pilot = _create_prolific_experiment(client)
    instructions = client.get(f"/api/admin/experiments/{experiment['id']}").json()["description"]
    assert pilot["description"] == "Test study"
    assert instructions and instructions != pilot["description"]

    response = client.post(
        "/api/raters/start",
        params={
            "experiment_id": experiment["id"],
            "PROLIFIC_PID": "PID_INTRO",
            "STUDY_ID": "preview",
            "SESSION_ID": "preview",
            "preview": "true",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["experiment_description_markdown"] == instructions


@respx.mock
def test_prolific_round_edit_updates_study_label_and_screeners(
    client: TestClient,
    enable_prolific,
):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    route = _mock_update_study()
    resp = client.patch(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds/1",
        json={"study_label": "survey", "screeners": ["fact_checkers"]},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["study_label"] == "survey"
    assert body["screeners"] == ["fact_checkers"]
    assert route.called

    sent = json.loads(route.calls[0].request.content)
    assert sent["study_labels"] == ["survey"]
    # The filter list always carries the experiment's own participant group so
    # raters from one round can't take another round of the same experiment.
    assert sent["filters"] == [
        {"filter_id": "fact-checkers", "selected_values": ["0"]},
        {
            "filter_id": "participant_group_blocklist",
            "selected_values": [_expected_group_id(experiment)],
        },
    ]

    # Confirm the change persisted and is reflected on round list.
    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()
    assert rounds[0]["study_label"] == "survey"
    assert rounds[0]["screeners"] == ["fact_checkers"]


@respx.mock
def test_prolific_round_edit_can_clear_all_screeners(
    client: TestClient,
    enable_prolific,
):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    route = _mock_update_study()
    resp = client.patch(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds/1",
        json={"screeners": []},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["screeners"] == []
    sent = json.loads(route.calls[0].request.content)
    # Clearing screeners leaves the own-group blocklist filter in place — the
    # own-group filter is independent of screener config.
    assert sent["filters"] == [
        {
            "filter_id": "participant_group_blocklist",
            "selected_values": [_expected_group_id(experiment)],
        },
    ]


@respx.mock
def test_prolific_round_edit_rejects_when_published(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_publish_study()
    publish_resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish")
    assert publish_resp.status_code == 200

    resp = client.patch(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds/1",
        json={"description": "Cannot edit"},
    )

    assert resp.status_code == 400
    assert "unpublished" in resp.json()["detail"].lower()


@respx.mock
def test_prolific_round_edit_rejects_empty_payload(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    resp = client.patch(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds/1",
        json={},
    )

    assert resp.status_code == 400


@respx.mock
def test_prolific_round_edit_returns_404_for_missing_round(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    resp = client.patch(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds/9999",
        json={"description": "x"},
    )

    assert resp.status_code == 404


@respx.mock
def test_prolific_round_edit_returns_502_when_prolific_fails(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_update_study(status=500)
    resp = client.patch(
        f"/api/admin/experiments/{experiment_id}/prolific/rounds/1",
        json={"description": "x"},
    )

    assert resp.status_code == 502


@respx.mock
def test_prolific_round_list_refreshes_transient_status_from_prolific(
    client: TestClient,
    enable_prolific,
):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_update_study()  # publish refreshes the description first
    respx.post(f"{PROLIFIC_BASE}/studies/{PROLIFIC_STUDY_ID}/transition/").mock(
        return_value=Response(200, json={"id": PROLIFIC_STUDY_ID, "status": "PUBLISHING"})
    )
    publish_resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish")
    assert publish_resp.status_code == 200
    assert publish_resp.json()["status"] == "PUBLISHING"

    route = _mock_get_study(study_status="ACTIVE")
    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()

    assert route.called
    assert rounds[0]["prolific_study_status"] == "ACTIVE"


@respx.mock
def test_prolific_round_sync_captures_total_cost_into_list_spend(
    client: TestClient,
    enable_prolific,
):
    experiment, pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_update_study()  # publish refreshes the description first
    respx.post(f"{PROLIFIC_BASE}/studies/{PROLIFIC_STUDY_ID}/transition/").mock(
        return_value=Response(200, json={"id": PROLIFIC_STUDY_ID, "status": "PUBLISHING"})
    )
    assert (
        client.post(
            f"/api/admin/experiments/{experiment_id}/prolific/rounds/{pilot['id']}/publish"
        ).status_code
        == 200
    )

    # Listing rounds triggers the Prolific status sync, which also stores the
    # study's total_cost on the round; the experiment list then sums it as spend.
    _mock_get_study(study_status="ACTIVE", total_cost=1860)
    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()

    # The per-round figure is exposed too, so the round card can show Prolific's
    # own cost instead of a reward-only subtotal.
    assert [r["total_cost"] for r in rounds] == [1860]

    item = next(i for i in client.get("/api/admin/experiments").json() if i["id"] == experiment_id)
    assert item["spend_minor_units"] == 1860


@respx.mock
def test_prolific_round_sync_captures_submission_counts(
    client: TestClient,
    enable_prolific,
):
    experiment, pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_update_study()  # publish refreshes the description first
    respx.post(f"{PROLIFIC_BASE}/studies/{PROLIFIC_STUDY_ID}/transition/").mock(
        return_value=Response(200, json={"id": PROLIFIC_STUDY_ID, "status": "PUBLISHING"})
    )
    assert (
        client.post(
            f"/api/admin/experiments/{experiment_id}/prolific/rounds/{pilot['id']}/publish"
        ).status_code
        == 200
    )

    _mock_get_study(study_status="ACTIVE")
    # Returned and timed-out submissions release their place, so they count
    # toward neither bucket and their places read as open again.
    _mock_submissions(
        statuses=[
            "APPROVED",
            "APPROVED",
            "AWAITING REVIEW",
            "ACTIVE",
            "RETURNED",
            "TIMED-OUT",
        ]
    )

    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()

    assert rounds[0]["submissions_completed"] == 3
    assert rounds[0]["submissions_in_progress"] == 1


@respx.mock
def test_prolific_round_sync_keeps_counts_when_submissions_fetch_fails(
    client: TestClient,
    enable_prolific,
):
    experiment, pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_update_study()  # publish refreshes the description first
    respx.post(f"{PROLIFIC_BASE}/studies/{PROLIFIC_STUDY_ID}/transition/").mock(
        return_value=Response(200, json={"id": PROLIFIC_STUDY_ID, "status": "PUBLISHING"})
    )
    client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/{pilot['id']}/publish")

    _mock_get_study(study_status="ACTIVE")
    _mock_submissions(statuses=["APPROVED", "ACTIVE"])
    client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds")

    # A failing submissions call must not blank the counts or break the status
    # refresh: the round keeps its last-known numbers and the new status lands.
    _mock_get_study(study_status="AWAITING_REVIEW")
    _mock_submissions(status=500)

    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()

    assert rounds[0]["prolific_study_status"] == "AWAITING_REVIEW"
    assert rounds[0]["submissions_completed"] == 1
    assert rounds[0]["submissions_in_progress"] == 1

    # A 200 carrying no submission list is unusable, not a study with zero
    # submissions, so it must not overwrite the counts either.
    _mock_submissions(results_key=False)

    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()

    assert rounds[0]["submissions_completed"] == 1
    assert rounds[0]["submissions_in_progress"] == 1


@respx.mock
def test_sync_spend_hydrates_terminal_rounds_and_sums(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """sync-spend refreshes every round's cost — including already-closed rounds
    that the status sync skips — sums them, and persists so the list reflects it."""
    experiment = _create_experiment(client)
    experiment_id = experiment["id"]
    # Two closed rounds with no cost captured yet.
    _insert_round(sync_engine, experiment_id=experiment_id, round_number=0, status="COMPLETED")
    _insert_round(sync_engine, experiment_id=experiment_id, round_number=1, status="COMPLETED")
    _mock_get_study(study_id=f"STUDY_{experiment_id}_0", study_status="COMPLETED", total_cost=1500)
    _mock_get_study(study_id=f"STUDY_{experiment_id}_1", study_status="COMPLETED", total_cost=900)

    resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/sync-spend")
    assert resp.status_code == 200, resp.text
    assert resp.json()["spend_minor_units"] == 2400

    item = next(i for i in client.get("/api/admin/experiments").json() if i["id"] == experiment_id)
    assert item["spend_minor_units"] == 2400


@respx.mock
def test_sync_spend_keeps_cached_cost_when_study_fetch_fails(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """A round whose Prolific study can't be fetched keeps its last-known cost."""
    experiment = _create_experiment(client)
    experiment_id = experiment["id"]
    _insert_round(
        sync_engine,
        experiment_id=experiment_id,
        round_number=0,
        status="COMPLETED",
        total_cost=777,
    )
    _mock_get_study(study_id=f"STUDY_{experiment_id}_0", status=404)

    resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/sync-spend")
    assert resp.status_code == 200, resp.text
    assert resp.json()["spend_minor_units"] == 777


@respx.mock
def test_prolific_round_close_updates_status(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_publish_study()
    publish_resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish")
    assert publish_resp.status_code == 200

    route = _mock_close_study(closed_status="AWAITING_REVIEW")
    close_resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/close")

    assert close_resp.status_code == 200
    assert close_resp.json()["status"] == "AWAITING_REVIEW"
    assert route.called

    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()
    assert rounds[0]["prolific_study_status"] == "AWAITING_REVIEW"


@respx.mock
def test_prolific_round_close_handles_space_separated_status(client: TestClient, enable_prolific):
    # Prolific's STOP transition returns the status space-separated
    # ("AWAITING REVIEW"), which must not 500 the close endpoint.
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_publish_study()
    publish_resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish")
    assert publish_resp.status_code == 200

    route = _mock_close_study(closed_status="AWAITING REVIEW")
    close_resp = client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/close")

    assert close_resp.status_code == 200, close_resp.text
    assert close_resp.json()["status"] == "AWAITING_REVIEW"
    assert route.called

    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()
    assert rounds[0]["prolific_study_status"] == "AWAITING_REVIEW"


@respx.mock
def test_prolific_round_awaiting_review_advances_to_completed(
    client: TestClient,
    enable_prolific,
):
    # AWAITING_REVIEW is terminal for round creation but not on Prolific's side:
    # approving the submissions moves the study to COMPLETED. Keep polling so the
    # stored status follows, instead of pinning at AWAITING_REVIEW forever.
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_publish_study()
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish").status_code
        == 200
    )

    _mock_close_study(closed_status="AWAITING_REVIEW")
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/close").status_code
        == 200
    )

    # Approving the submissions on Prolific settles both the status and the
    # final cost; the review-window refresh is what lets either land.
    route = _mock_get_study(study_status="COMPLETED", total_cost=1500)
    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()

    assert route.called
    assert rounds[0]["prolific_study_status"] == "COMPLETED"

    item = next(i for i in client.get("/api/admin/experiments").json() if i["id"] == experiment_id)
    assert item["spend_minor_units"] == 1500


@respx.mock
def test_prolific_round_completed_is_not_refetched(client: TestClient, enable_prolific):
    # COMPLETED is the genuine end state: no further Prolific fetch should happen.
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_publish_study()
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish").status_code
        == 200
    )

    _mock_close_study(closed_status="COMPLETED")
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/close").status_code
        == 200
    )

    route = _mock_get_study(study_status="ACTIVE")
    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()

    assert not route.called
    assert rounds[0]["prolific_study_status"] == "COMPLETED"


@respx.mock
def test_prolific_round_completed_refreshes_until_no_submission_is_in_progress(
    client: TestClient, enable_prolific
):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_publish_study()
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish").status_code
        == 200
    )

    _mock_get_study(study_status="COMPLETED")
    _mock_submissions(statuses=["APPROVED", "ACTIVE"])
    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()
    assert rounds[0]["prolific_study_status"] == "COMPLETED"
    assert rounds[0]["submissions_in_progress"] == 1

    _mock_submissions(statuses=["APPROVED", "TIMED-OUT"])
    rounds = client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds").json()
    assert rounds[0]["submissions_in_progress"] == 0

    route = _mock_get_study(study_status="COMPLETED")
    fetches = route.call_count
    client.get(f"/api/admin/experiments/{experiment_id}/prolific/rounds")
    assert route.call_count == fetches


@respx.mock
def test_prolific_delete_calls_prolific_api_for_all_rounds(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_publish_study()
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/publish").status_code
        == 200
    )
    _mock_close_study()
    assert (
        client.post(f"/api/admin/experiments/{experiment_id}/prolific/rounds/1/close").status_code
        == 200
    )
    _mock_create_study(study_id="ROUND_STUDY_DELETE")
    assert (
        client.post(
            f"/api/admin/experiments/{experiment_id}/prolific/rounds",
            json={"places": 4},
        ).status_code
        == 200
    )

    pilot_delete = _mock_delete_study(study_id=PROLIFIC_STUDY_ID)
    round_delete = _mock_delete_study(study_id="ROUND_STUDY_DELETE")

    resp = client.delete(f"/api/admin/experiments/{experiment_id}")

    assert resp.status_code == 200
    assert pilot_delete.called
    assert round_delete.called

    experiments = client.get("/api/admin/experiments").json()
    assert all(e["id"] != experiment_id for e in experiments)


@respx.mock
def test_prolific_delete_succeeds_when_api_fails(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_delete_study(status=500)

    resp = client.delete(f"/api/admin/experiments/{experiment_id}")

    # Local delete succeeds even when Prolific API fails.
    assert resp.status_code == 200


@respx.mock
def test_prolific_delete_handles_404(client: TestClient, enable_prolific):
    experiment, _pilot = _create_prolific_experiment(client)
    experiment_id = experiment["id"]

    _mock_delete_study(status=404)

    resp = client.delete(f"/api/admin/experiments/{experiment_id}")

    assert resp.status_code == 200


def test_platform_status_reflects_prolific_enabled(client: TestClient, enable_prolific):
    resp = client.get("/api/admin/platform-status")
    assert resp.status_code == 200
    assert resp.json()["prolific_enabled"] is True


def test_platform_status_disabled_by_default(client: TestClient):
    settings = get_settings()
    original = settings.prolific.api_token
    settings.prolific.api_token = ""
    try:
        resp = client.get("/api/admin/platform-status")
        assert resp.status_code == 200
        assert resp.json()["prolific_enabled"] is False
    finally:
        settings.prolific.api_token = original


@respx.mock
def test_platform_status_returns_workspace_currency(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(get_settings().prolific, "project_id", "PROJ_ABC")

    _mock_project(project_id="PROJ_ABC", workspace_id="WS_ABC")
    _mock_workspace_balance(workspace_id="WS_ABC", currency_code="USD")

    resp = client.get("/api/admin/platform-status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["currency_code"] == "USD"
    assert body["currency_symbol"] == "$"


@respx.mock
def test_platform_status_pricing_comes_from_an_existing_study(
    client: TestClient,
    enable_prolific,
    sync_engine,
    monkeypatch: pytest.MonkeyPatch,
):
    # A study's `total_cost` is rewards + fee + VAT, so the round form needs the
    # fee/VAT rates to estimate it before a study exists. Prolific only carries
    # them on a study, and the most recent round's study is the reference.
    monkeypatch.setattr(get_settings().prolific, "project_id", "")
    exp = _create_experiment(client)
    _insert_round(sync_engine, experiment_id=exp["id"], round_number=0)
    _mock_get_study(
        study_id=f"STUDY_{exp['id']}_0",
        fees_percentage=0.333333,
        vat_percentage=0.2,
        fees_per_submission=0.0,
    )

    body = client.get("/api/admin/platform-status").json()

    assert body["pricing"] == {
        "fees_percentage": 0.333333,
        "vat_percentage": 0.2,
        "fees_per_submission": 0.0,
    }


@respx.mock
def test_platform_status_pricing_falls_back_to_the_researcher(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    # No rounds yet, so there is no study to read rates off; the researcher's
    # own rates are the fallback.
    monkeypatch.setattr(get_settings().prolific, "project_id", "")
    _mock_current_user(fees_percentage=0.25, vat_percentage=0.2, fees_per_submission=1.0)

    body = client.get("/api/admin/platform-status").json()

    assert body["pricing"] == {
        "fees_percentage": 0.25,
        "vat_percentage": 0.2,
        "fees_per_submission": 1.0,
    }


@respx.mock
def test_platform_status_pricing_null_when_prolific_has_no_rates(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    # Rates missing everywhere leaves pricing null rather than a zero-fee
    # estimate, so the UI shows the reward subtotal instead of a wrong total.
    monkeypatch.setattr(get_settings().prolific, "project_id", "")
    _mock_current_user(fees_percentage=None)

    body = client.get("/api/admin/platform-status").json()

    assert body["pricing"] is None


def test_platform_status_pricing_null_when_prolific_disabled(client: TestClient):
    settings = get_settings()
    original = settings.prolific.api_token
    settings.prolific.api_token = ""
    try:
        body = client.get("/api/admin/platform-status").json()
        assert body["pricing"] is None
    finally:
        settings.prolific.api_token = original


@respx.mock
def test_platform_status_pricing_upgrades_from_researcher_to_study_rates(
    client: TestClient,
    enable_prolific,
    sync_engine,
    monkeypatch: pytest.MonkeyPatch,
):
    # A pre-pilot lookup can only read the researcher's own rates, which carry
    # the wrong VAT for a workspace billed in another jurisdiction. Caching that
    # would pin it for the life of the process, so the first study to exist has
    # to win.
    monkeypatch.setattr(get_settings().prolific, "project_id", "")
    _mock_current_user(fees_percentage=0.333333, vat_percentage=0.0)

    before = client.get("/api/admin/platform-status").json()
    assert before["pricing"]["vat_percentage"] == 0.0

    exp = _create_experiment(client)
    _insert_round(sync_engine, experiment_id=exp["id"], round_number=0)
    _mock_get_study(
        study_id=f"STUDY_{exp['id']}_0",
        fees_percentage=0.333333,
        vat_percentage=0.2,
    )

    after = client.get("/api/admin/platform-status").json()
    assert after["pricing"]["vat_percentage"] == 0.2


def test_platform_status_currency_null_when_project_id_unset(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(get_settings().prolific, "project_id", "")

    resp = client.get("/api/admin/platform-status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["currency_code"] is None
    assert body["currency_symbol"] is None


@respx.mock
def test_platform_status_currency_null_when_project_lookup_fails(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(get_settings().prolific, "project_id", "PROJ_NOT_FOUND")

    _mock_project(project_id="PROJ_NOT_FOUND", status=404)
    balance_route = _mock_workspace_balance(workspace_id="WS_ABC")

    resp = client.get("/api/admin/platform-status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["currency_code"] is None
    assert body["currency_symbol"] is None
    # Project lookup fails before we learn the workspace, so balance is never queried.
    assert not balance_route.called


@respx.mock
def test_platform_status_currency_null_when_balance_fails(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(get_settings().prolific, "project_id", "PROJ_ABC")

    _mock_project(project_id="PROJ_ABC", workspace_id="WS_ABC")
    _mock_workspace_balance(workspace_id="WS_ABC", status=500)

    resp = client.get("/api/admin/platform-status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["currency_code"] is None
    assert body["currency_symbol"] is None


@respx.mock
def test_platform_status_currency_cached_across_calls(
    client: TestClient,
    enable_prolific,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(get_settings().prolific, "project_id", "PROJ_ABC")

    project_route = _mock_project(project_id="PROJ_ABC", workspace_id="WS_ABC")
    balance_route = _mock_workspace_balance(workspace_id="WS_ABC", currency_code="GBP")

    resp1 = client.get("/api/admin/platform-status")
    resp2 = client.get("/api/admin/platform-status")

    assert resp1.json()["currency_code"] == "GBP"
    assert resp1.json()["currency_symbol"] == "£"
    assert resp2.json()["currency_code"] == "GBP"
    assert project_route.call_count == 1
    assert balance_route.call_count == 1


# ── parent_question_id (sub-questions) ────────────────────────────────────────

PARENT_TEXT = "Customer review: arrived late but exceeded expectations."
# The rater payload carries no external question id, so served rows are
# identified by their text.
CHILD_TEXTS = {
    "Does the review express satisfaction?",
    "Does the review describe a delivery problem?",
}


def _upload_parent_and_children(client: TestClient, experiment_id: int) -> None:
    csv_data = (
        "question_id,question_text,gt_answer,options,question_type,parent_question_id\n"
        f'parent1,"{PARENT_TEXT}",,,,\n'
        "sub_satisfied,Does the review express satisfaction?,Yes,Yes|No,MC,parent1\n"
        "sub_problem,Does the review describe a delivery problem?,Yes,Yes|No,MC,parent1\n"
    )
    response = client.post(
        f"/api/admin/experiments/{experiment_id}/upload",
        files={"file": ("questions.csv", csv_data, "text/csv")},
    )
    assert response.status_code == 200, response.text


def test_upload_with_parent_question_id_attaches_context_to_children(client: TestClient):
    experiment = _create_experiment(client)
    _upload_parent_and_children(client, experiment["id"])

    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_PARENT_CTX")
    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    # Both eligible questions are children; either should carry the parent text.
    assert question["question_text"] in CHILD_TEXTS
    assert question["parent_question_text"] == PARENT_TEXT


def test_upload_without_parent_question_id_returns_null_context(client: TestClient):
    """Backwards compat: standalone questions still have parent_question_text == None."""
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])  # legacy CSV without the column

    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_LEGACY")
    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()

    assert question["parent_question_text"] is None


def test_upload_rejects_self_referential_parent(client: TestClient):
    experiment = _create_experiment(client)
    csv_data = "question_id,question_text,parent_question_id\nloop,Self-referential question,loop\n"
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("self_ref.csv", csv_data, "text/csv")},
    )
    assert response.status_code == 400
    assert "cannot reference itself" in response.json()["detail"]


def test_upload_rejects_unresolvable_parent_reference(client: TestClient):
    experiment = _create_experiment(client)
    csv_data = (
        "question_id,question_text,parent_question_id\n"
        "orphan,Child without a parent,does_not_exist\n"
    )
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("orphan.csv", csv_data, "text/csv")},
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "does_not_exist" in detail
    assert "orphan" in detail


def test_upload_rejects_separator_shaped_question_text(client: TestClient):
    experiment = _create_experiment(client)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["question_id", "question_text"])
    writer.writerow(["q1", "Document line\n\n--- QUESTION ---\nWhat follows?"])

    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("separator.csv", output.getvalue(), "text/csv")},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "q1" in detail
    assert "parent_question_id" in detail
    assert "--- QUESTION ---" in detail


def test_upload_parent_ref_binds_to_latest_duplicate_question_id(client: TestClient, sync_engine):
    """Highest questions.id wins when the same question_id string already exists.

    The separator guard only sees the current file; the resolver must still
    attach the child to this upload's Q1, not a pre-existing one.
    """
    experiment = _create_experiment(client)
    first = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={
            "file": (
                "first.csv",
                "question_id,question_text,parent_question_id\nQ1,old document,\n",
                "text/csv",
            )
        },
    )
    assert first.status_code == 200, first.text

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["question_id", "question_text", "parent_question_id"])
    writer.writerow(["Q1", "Keep me intact\n\n--- QUESTION ---\nstill the document", ""])
    writer.writerow(["child1", "actual question", "Q1"])
    second = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("second.csv", output.getvalue(), "text/csv")},
    )
    assert second.status_code == 200, second.text

    with sync_engine.begin() as conn:
        rows = (
            conn.execute(
                text(
                    """
                SELECT id, question_id, question_text, parent_question_id
                FROM questions
                WHERE experiment_id = :experiment_id
                ORDER BY id
                """
                ),
                {"experiment_id": experiment["id"]},
            )
            .mappings()
            .all()
        )

    q1_rows = [row for row in rows if row["question_id"] == "Q1"]
    child = next(row for row in rows if row["question_id"] == "child1")
    latest_q1 = q1_rows[-1]
    assert len(q1_rows) == 2
    assert "Keep me intact" in latest_q1["question_text"]
    assert child["parent_question_id"] == latest_q1["id"]
    assert child["parent_question_id"] != q1_rows[0]["id"]


def test_upload_rejects_concatenated_duplicate_of_a_referenced_parent(client: TestClient):
    """A child pointing at Q1 must not exempt an earlier concatenated Q1 row."""
    experiment = _create_experiment(client)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["question_id", "question_text", "parent_question_id"])
    writer.writerow(["Q1", "BigDoc\n\n--- QUESTION ---\nWhat is X?", ""])
    writer.writerow(["Q1", "other doc", ""])
    writer.writerow(["child1", "actual question", "Q1"])

    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("dup_parent.csv", output.getvalue(), "text/csv")},
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "Q1" in detail
    assert "parent_question_id" in detail


def test_upload_accepts_parent_document_that_contains_the_delimiter(client: TestClient):
    experiment = _create_experiment(client)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["question_id", "question_text", "parent_question_id"])
    writer.writerow(
        [
            "parent1",
            "Keep me intact\n\n--- QUESTION ---\nthis is still the document",
            "",
        ]
    )
    writer.writerow(["child1", "What follows from the document?", "parent1"])

    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("parent_delimiter.csv", output.getvalue(), "text/csv")},
    )
    assert response.status_code == 200, response.text

    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_PARENT_DELIM")
    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()
    # question_id isn't served to raters; question_text identifies the child.
    assert question["question_text"] == "What follows from the document?"
    assert question["parent_question_text"] == (
        "Keep me intact\n\n--- QUESTION ---\nthis is still the document"
    )


def test_upload_rejects_separator_on_a_blank_question_id(client: TestClient):
    experiment = _create_experiment(client)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["question_id", "question_text"])
    writer.writerow(["", "Document line\n\n--- QUESTION ---\nWhat follows?"])

    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("blank_id.csv", output.getvalue(), "text/csv")},
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "row 1" in detail
    assert "parent_question_id" in detail


def test_export_ratings_reference_parent_id_not_document_text(client: TestClient):
    experiment = _create_experiment(client)
    _upload_parent_and_children(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_EXPORT_PARENT")
    headers = _rater_headers(session_payload)
    question = client.get("/api/raters/next-question", headers=headers).json()
    submit = client.post(
        "/api/raters/submit",
        headers=headers,
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 4,
            "time_started": datetime.now(UTC).isoformat(),
        },
    )
    assert submit.status_code == 200

    with client.stream("GET", f"/api/admin/experiments/{experiment['id']}/export") as response:
        assert response.status_code == 200
        ratings_body = "".join(response.iter_text())

    rating_rows = list(csv.DictReader(io.StringIO(ratings_body)))
    assert len(rating_rows) == 1
    assert rating_rows[0]["parent_question_id"] == "parent1"
    assert rating_rows[0]["parent_row_id"]
    assert "parent_question_text" not in rating_rows[0]
    assert PARENT_TEXT not in ratings_body
    assert rating_rows[0]["question_text"] == question["question_text"]

    with client.stream(
        "GET", f"/api/admin/experiments/{experiment['id']}/export/documents"
    ) as response:
        assert response.status_code == 200
        documents_body = "".join(response.iter_text())

    document_rows = list(csv.DictReader(io.StringIO(documents_body)))
    assert len(document_rows) == 1
    assert document_rows[0]["question_id"] == "parent1"
    assert document_rows[0]["question_text"] == PARENT_TEXT
    assert document_rows[0]["row_id"] == rating_rows[0]["parent_row_id"]


def test_export_joins_duplicate_parent_question_ids_by_row_id(client: TestClient, sync_engine):
    """question_id strings are not unique; the join key is the numeric PK."""
    experiment = _create_experiment(client)
    parent_a = _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="dup-parent",
        question_text="Document A",
    )
    parent_b = _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="dup-parent",
        question_text="Document B",
    )
    _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="child_a",
        question_text="Question about A?",
        parent_db_id=parent_a,
    )
    _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="child_b",
        question_text="Question about B?",
        parent_db_id=parent_b,
    )

    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_EXPORT_DUP_PARENT")
    for _ in range(2):
        question = _get_next_question(client, session_payload)
        assert question is not None
        _submit(client, session_payload, question)

    with client.stream("GET", f"/api/admin/experiments/{experiment['id']}/export") as response:
        assert response.status_code == 200
        ratings_body = "".join(response.iter_text())
    with client.stream(
        "GET", f"/api/admin/experiments/{experiment['id']}/export/documents"
    ) as response:
        assert response.status_code == 200
        documents_body = "".join(response.iter_text())

    rating_rows = list(csv.DictReader(io.StringIO(ratings_body)))
    document_rows = list(csv.DictReader(io.StringIO(documents_body)))
    ratings_by_question = {row["question_id"]: row for row in rating_rows}
    docs_by_row_id = {row["row_id"]: row for row in document_rows}

    assert {row["question_id"] for row in document_rows} == {"dup-parent"}
    assert len(document_rows) == 2
    assert ratings_by_question["child_a"]["parent_question_id"] == "dup-parent"
    assert ratings_by_question["child_b"]["parent_question_id"] == "dup-parent"
    assert ratings_by_question["child_a"]["parent_row_id"] == str(parent_a)
    assert ratings_by_question["child_b"]["parent_row_id"] == str(parent_b)
    assert docs_by_row_id[str(parent_a)]["question_text"] == "Document A"
    assert docs_by_row_id[str(parent_b)]["question_text"] == "Document B"


def _insert_question(
    sync_engine,
    *,
    experiment_id: int,
    question_id: str,
    question_text: str,
    parent_db_id: int | None = None,
) -> int:
    with sync_engine.begin() as conn:
        db_id = conn.execute(
            text(
                """
                INSERT INTO questions (
                    experiment_id, question_id, question_text,
                    gt_answer, options, question_type, extra_data,
                    parent_question_id
                )
                VALUES (
                    :experiment_id, :question_id, :question_text,
                    '', '', 'MC', '{}',
                    :parent_question_id
                )
                RETURNING id
                """
            ),
            {
                "experiment_id": experiment_id,
                "question_id": question_id,
                "question_text": question_text,
                "parent_question_id": parent_db_id,
            },
        ).scalar_one()
    return int(db_id)


def test_migrate_separator_questions_rewrites_legacy_rows(
    client: TestClient, sync_engine, caplog: pytest.LogCaptureFixture
):
    experiment = _create_experiment(client)
    shared_doc = "Shared document body"
    unique_doc = "Unique document body"

    _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="a1",
        question_text=f"{shared_doc}\n\n--- QUESTION ---\nQuestion A1?",
    )
    _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="a2",
        question_text=f"{shared_doc}\n\n--- QUESTION ---\nQuestion A2?",
    )
    _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="b1",
        question_text=f"{unique_doc}\n\n--- QUESTION ---\nQuestion B1?",
    )
    # Already parent-shaped: the document happens to contain the marker as
    # content, and must not be split.
    parent_db_id = _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="real_parent",
        question_text="Keep me intact\n\n--- QUESTION ---\nthis is still the document",
    )
    _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="real_child",
        question_text="Already a child?",
        parent_db_id=parent_db_id,
    )
    # Near-miss: single newline, which the old frontend also refused to split.
    _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="near_miss",
        question_text="Document\n--- QUESTION ---\nNot a split?",
    )
    # Both mechanisms on one child: skipped (already has a parent) and warned.
    _insert_question(
        sync_engine,
        experiment_id=experiment["id"],
        question_id="dual_child",
        question_text=f"{shared_doc}\n\n--- QUESTION ---\nShould not split?",
        parent_db_id=parent_db_id,
    )

    with caplog.at_level(logging.WARNING):
        with sync_engine.begin() as conn:
            parents, children = _migrate_separator_questions(conn)
            again = _migrate_separator_questions(conn)

    assert parents == 2
    assert children == 3
    assert again == (0, 0)
    assert "already have a parent" in caplog.text

    listed = client.get("/api/admin/experiments").json()
    matching = next(item for item in listed if item["id"] == experiment["id"])
    assert matching["question_count"] == 6

    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_SEP_MIG")
    headers = _rater_headers(session_payload)
    # Keyed on question_text: the rater payload doesn't carry question_id, and
    # every row in this fixture has a distinct text.
    seen: dict[str, dict] = {}
    for _ in range(6):
        resp = client.get("/api/raters/next-question", headers=headers)
        assert resp.status_code == 200
        question = resp.json()
        seen[question["question_text"]] = question
        submit = client.post(
            "/api/raters/submit",
            headers=headers,
            json={
                "question_id": question["id"],
                "answer": "Yes",
                "confidence": 4,
                "time_started": datetime.now(UTC).isoformat(),
            },
        )
        assert submit.status_code == 200

    real_parent_text = "Keep me intact\n\n--- QUESTION ---\nthis is still the document"
    assert seen["Question A1?"]["parent_question_text"] == shared_doc
    assert seen["Question A2?"]["parent_question_text"] == shared_doc
    assert seen["Question B1?"]["parent_question_text"] == unique_doc
    assert seen["Document\n--- QUESTION ---\nNot a split?"]["parent_question_text"] is None
    assert real_parent_text not in seen
    assert seen["Already a child?"]["parent_question_text"] == real_parent_text
    assert (
        seen[f"{shared_doc}\n\n--- QUESTION ---\nShould not split?"]["parent_question_text"]
        == real_parent_text
    )


def test_next_question_never_returns_parent_rows(client: TestClient):
    """Parents are header rows; the rater should only ever see children."""
    experiment = _create_experiment(client)
    _upload_parent_and_children(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_NO_PARENT")
    headers = _rater_headers(session_payload)

    seen_questions: set[str] = set()
    for _ in range(2):
        resp = client.get("/api/raters/next-question", headers=headers)
        assert resp.status_code == 200
        question = resp.json()
        seen_questions.add(question["question_text"])
        client.post(
            "/api/raters/submit",
            headers=headers,
            json={
                "question_id": question["id"],
                "answer": "Yes",
                "confidence": 4,
                "time_started": datetime.now(UTC).isoformat(),
            },
        )

    assert seen_questions == CHILD_TEXTS
    assert PARENT_TEXT not in seen_questions


def test_next_question_groups_siblings_together(client: TestClient):
    """Once a rater starts a parent group, remaining picks should be siblings
    of that group before any question from a different group is served."""
    experiment = _create_experiment(client)
    csv_data = (
        "question_id,question_text,gt_answer,options,question_type,parent_question_id\n"
        'pA,"Parent A context",,,,\n'
        "a1,Child A1?,Yes,Yes|No,MC,pA\n"
        "a2,Child A2?,Yes,Yes|No,MC,pA\n"
        'pB,"Parent B context",,,,\n'
        "b1,Child B1?,Yes,Yes|No,MC,pB\n"
        "b2,Child B2?,Yes,Yes|No,MC,pB\n"
    )
    response = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("two_groups.csv", csv_data, "text/csv")},
    )
    assert response.status_code == 200, response.text

    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_GROUPING")
    headers = _rater_headers(session_payload)

    sibling_of = {
        "Child A1?": "Child A2?",
        "Child A2?": "Child A1?",
        "Child B1?": "Child B2?",
        "Child B2?": "Child B1?",
    }
    served_order: list[str] = []
    for _ in range(4):
        question = client.get("/api/raters/next-question", headers=headers).json()
        served_order.append(question["question_text"])
        submit = client.post(
            "/api/raters/submit",
            headers=headers,
            json={
                "question_id": question["id"],
                "answer": "Yes",
                "confidence": 4,
                "time_started": datetime.now(UTC).isoformat(),
            },
        )
        assert submit.status_code == 200

    # First two picks (whichever group came first) must be siblings; same for last two.
    assert served_order[1] == sibling_of[served_order[0]], served_order
    assert served_order[3] == sibling_of[served_order[2]], served_order
    assert set(served_order) == set(sibling_of)


def test_stats_total_questions_excludes_parent_rows(client: TestClient):
    experiment = _create_experiment(client)
    _upload_parent_and_children(client, experiment["id"])

    stats = client.get(f"/api/admin/experiments/{experiment['id']}/stats").json()
    # parent1 + 2 children uploaded, but parent1 is not ratable.
    assert stats["total_questions"] == 2


def test_list_experiments_question_count_excludes_parent_rows(client: TestClient):
    experiment = _create_experiment(client)
    _upload_parent_and_children(client, experiment["id"])

    items = client.get("/api/admin/experiments").json()
    matching = next(item for item in items if item["id"] == experiment["id"])
    assert matching["question_count"] == 2


def test_recommendation_remaining_actions_excludes_parent_rows(client: TestClient):
    """Bug guard: ghost parent rows used to inflate recommended_places."""
    experiment = _create_experiment(client)
    _upload_parent_and_children(client, experiment["id"])

    # num_ratings_per_question defaults to 2 in _create_experiment, 2 children → 4 actions total.
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_REC")
    headers = _rater_headers(session_payload)
    question = client.get("/api/raters/next-question", headers=headers).json()
    submit = client.post(
        "/api/raters/submit",
        headers=headers,
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 4,
            "time_started": (datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
        },
    )
    assert submit.status_code == 200

    resp = client.get(f"/api/admin/experiments/{experiment['id']}/prolific/recommend")
    assert resp.status_code == 200
    payload = resp.json()
    # 2 children × 2 ratings - 1 submitted = 3. (Pre-fix this was 5: 3 questions × 2 - 1.)
    assert payload["remaining_rating_actions"] == 3


@respx.mock
def test_prolific_create_converts_description_markdown_to_html(
    client: TestClient,
    enable_prolific,
):
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json={
            **_pilot_payload(),
            "description": "Read the article.\n\n- Be fair\n- Be quick",
        },
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    sent = json.loads(route.calls[-1].request.content.decode())
    # The researcher's markdown converts as before, and the platform's time-limit
    # note is appended after it rather than replacing or reordering anything.
    assert sent["description"].startswith(
        "<p>Read the article.</p><ul><li>Be fair</li><li>Be quick</li></ul>"
    )
    assert "<b>Time limit:</b>" in sent["description"]


@respx.mock
def test_prolific_create_sends_internal_name_when_set(
    client: TestClient,
    enable_prolific,
):
    create_resp = client.post(
        "/api/admin/experiments",
        json={
            "name": _unique_name("public-exp"),
            "internal_name": "Internal Q2 Eval",
            "num_ratings_per_question": 2,
            "prolific_completion_url": None,
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()
    assert experiment["internal_name"] == "Internal Q2 Eval"

    route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    sent = json.loads(route.calls[-1].request.content.decode())
    assert sent["internal_name"] == "Internal Q2 Eval - Pilot"
    # `annotation` is the schema default, so study_labels is still emitted.
    assert sent["study_labels"] == ["annotation"]


@respx.mock
def test_pilot_is_refused_without_an_internal_name(
    client: TestClient,
    enable_prolific,
):
    """#96 makes the internal study name mandatory before a study launches.

    `_build_round_internal_name` still handles a blank — rows created before
    the gate existed can still run later rounds — but the API no longer
    produces one. That branch is covered in tests/unit/test_round_names.py.
    """
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()
    assert experiment["internal_name"] is None

    _mock_create_study()
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 400
    assert "internal study name" in pilot_resp.json()["detail"]


@respx.mock
def test_prolific_create_sends_chosen_study_label(
    client: TestClient,
    enable_prolific,
):
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json={**_pilot_payload(), "study_label": "survey"},
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    sent = json.loads(route.calls[-1].request.content.decode())
    assert sent["study_labels"] == ["survey"]


@respx.mock
def test_prolific_round_inherits_pilot_study_label(
    client: TestClient,
    enable_prolific,
):
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200
    experiment = create_resp.json()

    _mock_create_study(study_id="PILOT_S")
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json={**_pilot_payload(), "study_label": "decision_making_task"},
    )
    assert pilot_resp.status_code == 200, pilot_resp.text
    _mock_publish_study(study_id="PILOT_S")
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/publish")
    _mock_close_study(study_id="PILOT_S")
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/close")

    round_route = _mock_create_study(study_id="R1_S")
    round_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds",
        json={"places": 3},
    )
    assert round_resp.status_code == 200, round_resp.text
    sent = json.loads(round_route.calls[-1].request.content.decode())
    assert sent["study_labels"] == ["decision_making_task"]


@respx.mock
def test_prolific_create_sends_default_screeners(
    client: TestClient,
    enable_prolific,
):
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    sent = json.loads(route.calls[-1].request.content.decode())
    filters = sent["filters"]
    assert {"filter_id": "ai-taskers", "selected_values": ["0"]} in filters
    assert {"filter_id": "fact-checkers", "selected_values": ["0"]} in filters
    assert {
        "filter_id": "approval_rate",
        "selected_range": {"lower": 80, "upper": 100},
    } in filters


@respx.mock
def test_prolific_create_sends_only_own_group_when_screeners_empty(
    client: TestClient,
    enable_prolific,
):
    """With no screeners and no explicit exclusions, the round still ships a
    filter list containing the experiment's own participant group."""
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200, create_resp.text
    experiment = create_resp.json()

    route = _mock_create_study()
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json={**_pilot_payload(), "screeners": []},
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    sent = json.loads(route.calls[-1].request.content.decode())
    assert sent["filters"] == [
        {
            "filter_id": "participant_group_blocklist",
            "selected_values": [_expected_group_id(experiment)],
        },
    ]


@respx.mock
def test_prolific_round_inherits_pilot_screeners(
    client: TestClient,
    enable_prolific,
):
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert create_resp.status_code == 200
    experiment = create_resp.json()

    _mock_create_study(study_id="PILOT_SCR")
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json={**_pilot_payload(), "screeners": ["ai_taskers"]},
    )
    assert pilot_resp.status_code == 200, pilot_resp.text
    _mock_publish_study(study_id="PILOT_SCR")
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/publish")
    _mock_close_study(study_id="PILOT_SCR")
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/close")

    round_route = _mock_create_study(study_id="R1_SCR")
    round_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds",
        json={"places": 3},
    )
    assert round_resp.status_code == 200, round_resp.text
    sent = json.loads(round_route.calls[-1].request.content.decode())
    assert sent["filters"] == [
        {"filter_id": "ai-taskers", "selected_values": ["0"]},
        {
            "filter_id": "participant_group_blocklist",
            "selected_values": [_expected_group_id(experiment)],
        },
    ]


def _expected_group_id(experiment: dict) -> str:
    """Reproduces the ID that `_install_default_participant_group_mock`
    returns for `experiment` — the participant group name as computed by
    services.participant_groups.participant_group_name, including the
    PROLIFIC__ENV_LABEL prefix that dev environments set."""
    prefix = get_settings().prolific.env_label.strip()
    parts = [prefix] if prefix else []
    parts.extend(["exp", str(experiment["id"]), _slugify_for_prolific(experiment["name"])])
    return "-".join(parts)


def _blocklist_values(filters: list[dict]) -> list[str]:
    for entry in filters:
        if entry.get("filter_id") == "participant_group_blocklist":
            return entry.get("selected_values", [])
    return []


@respx.mock
def test_prolific_pilot_with_exclusion_creates_group_and_sends_blocklist(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """Launching a pilot with `excluded_experiment_ids` should create groups
    for both the current experiment and the excluded one, and include both
    in the `participant_group_blocklist` filter on the create-study payload."""
    excluded_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert excluded_resp.status_code == 200, excluded_resp.text
    excluded = excluded_resp.json()
    _mark_experiment_status(sync_engine, excluded["id"], "FINISHED")

    new_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    assert new_resp.status_code == 200, new_resp.text
    new = new_resp.json()

    study_route = _mock_create_study(study_id="PILOT_EXCL")
    _make_launchable(client, new["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{new['id']}/prolific/pilot",
        json={**_pilot_payload(), "excluded_experiment_ids": [excluded["id"]]},
    )
    assert pilot_resp.status_code == 200, pilot_resp.text
    sent = json.loads(study_route.calls[-1].request.content.decode())
    # Blocklist should contain the current experiment's own group (so raters
    # of one round can't take another round of the same experiment) plus the
    # explicitly excluded experiment's group.
    assert set(_blocklist_values(sent["filters"])) == {
        _expected_group_id(new),
        _expected_group_id(excluded),
    }
    assert pilot_resp.json()["excluded_experiment_ids"] == [excluded["id"]]


@respx.mock
def test_prolific_pilot_reuses_existing_group_no_duplicate_creation(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """Second pilot referencing the same excluded experiment should not create
    a new participant group for that experiment — its group ID is persisted on
    first use and reused thereafter."""
    excluded_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    excluded = excluded_resp.json()
    _mark_experiment_status(sync_engine, excluded["id"], "FINISHED")

    exp1_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    exp1 = exp1_resp.json()
    exp2_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    exp2 = exp2_resp.json()

    # Record every requested group name so we can distinguish per-experiment
    # creates from reuses. Register the spy AFTER `_mock_create_study` (which
    # installs a default group mock as a companion) so the spy takes precedence
    # for the subsequent calls — respx resolves later-registered routes first.
    created_names: list[str] = []

    def _spy(request):
        body = json.loads(request.content.decode())
        name = body.get("name", "test-group")
        created_names.append(name)
        return Response(200, json={"id": name, "name": name, "project_id": "p"})

    _mock_create_study(study_id="PILOT_A")
    respx.post(f"{PROLIFIC_BASE}/participant-groups/").mock(side_effect=_spy)
    _make_launchable(client, exp1["id"])
    resp1 = client.post(
        f"/api/admin/experiments/{exp1['id']}/prolific/pilot",
        json={**_pilot_payload(), "excluded_experiment_ids": [excluded["id"]]},
    )
    assert resp1.status_code == 200, resp1.text

    _mock_create_study(study_id="PILOT_B")
    respx.post(f"{PROLIFIC_BASE}/participant-groups/").mock(side_effect=_spy)
    _make_launchable(client, exp2["id"])
    resp2 = client.post(
        f"/api/admin/experiments/{exp2['id']}/prolific/pilot",
        json={**_pilot_payload(), "excluded_experiment_ids": [excluded["id"]]},
    )
    assert resp2.status_code == 200, resp2.text

    # Expected group creations across both pilots: exp1's own, excluded's own
    # (created on first use as an exclusion source), exp2's own. The excluded
    # experiment's group must not be re-created for pilot 2.
    assert created_names == [
        _expected_group_id(exp1),
        _expected_group_id(excluded),
        _expected_group_id(exp2),
    ]


@respx.mock
def test_prolific_round_edit_adds_exclusion(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """Adding exclusions to an unpublished round should PATCH the study with
    combined screener + participant-group filters, including the current
    experiment's own group."""
    excluded_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    excluded = excluded_resp.json()
    _mark_experiment_status(sync_engine, excluded["id"], "FINISHED")

    experiment, _pilot = _create_prolific_experiment(client)

    update_route = _mock_update_study()
    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1",
        json={"excluded_experiment_ids": [excluded["id"]]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["excluded_experiment_ids"] == [excluded["id"]]

    sent = json.loads(update_route.calls[0].request.content.decode())
    assert set(_blocklist_values(sent["filters"])) == {
        _expected_group_id(experiment),
        _expected_group_id(excluded),
    }


@respx.mock
def test_prolific_round_edit_drops_deleted_exclusion_target(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """A round that excludes an experiment which is later deleted must stay
    editable. The deleted target has no group to block and can't be unselected
    in the picker, so the edit should drop it silently (not 400), send a
    blocklist with only the survivors, and self-heal the stored list."""
    excluded_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    excluded = excluded_resp.json()
    _mark_experiment_status(sync_engine, excluded["id"], "FINISHED")

    experiment, _pilot = _create_prolific_experiment(client)

    # Attach the exclusion while the target still exists.
    _mock_update_study()
    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1",
        json={"excluded_experiment_ids": [excluded["id"]]},
    )
    assert resp.status_code == 200, resp.text

    # The target experiment is hard-deleted; its ID lingers in the round's
    # stored exclusion list.
    delete_resp = client.delete(f"/api/admin/experiments/{excluded['id']}")
    assert delete_resp.status_code == 200, delete_resp.text

    # Re-submitting the form (still holding the ghost ID) must succeed. This is
    # the path that previously raised "Excluded experiment N does not exist."
    update_route = _mock_update_study()
    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1",
        json={"excluded_experiment_ids": [excluded["id"]]},
    )
    assert resp.status_code == 200, resp.text
    # Stored list self-heals: the deleted target is gone.
    assert resp.json()["excluded_experiment_ids"] == []

    # Blocklist sent to Prolific carries only the experiment's own group.
    sent = json.loads(update_route.calls[-1].request.content.decode())
    assert _blocklist_values(sent["filters"]) == [_expected_group_id(experiment)]


@respx.mock
def test_prolific_main_round_inherits_pilot_exclusions(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    excluded_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    excluded = excluded_resp.json()
    _mark_experiment_status(sync_engine, excluded["id"], "FINISHED")

    new_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    new = new_resp.json()

    _mock_create_study(study_id="PILOT_INH")
    _make_launchable(client, new["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{new['id']}/prolific/pilot",
        json={**_pilot_payload(), "excluded_experiment_ids": [excluded["id"]]},
    )
    assert pilot_resp.status_code == 200, pilot_resp.text
    _mock_publish_study(study_id="PILOT_INH")
    client.post(f"/api/admin/experiments/{new['id']}/prolific/rounds/1/publish")
    _mock_close_study(study_id="PILOT_INH")
    client.post(f"/api/admin/experiments/{new['id']}/prolific/rounds/1/close")

    round_route = _mock_create_study(study_id="R1_INH")
    round_resp = client.post(
        f"/api/admin/experiments/{new['id']}/prolific/rounds",
        json={"places": 3},
    )
    assert round_resp.status_code == 200, round_resp.text
    sent = json.loads(round_route.calls[-1].request.content.decode())
    assert set(_blocklist_values(sent["filters"])) == {
        _expected_group_id(new),
        _expected_group_id(excluded),
    }
    assert round_resp.json()["excluded_experiment_ids"] == [excluded["id"]]


def _mock_group_create_refused() -> respx.Route:
    return respx.post(f"{PROLIFIC_BASE}/participant-groups/").mock(
        return_value=Response(400, json={"error": {"detail": "Group limit reached"}})
    )


@respx.mock
def test_prolific_main_round_reports_a_failed_group_create_as_502(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """A main round creates any participant group its blocklist still lacks
    (here: the pilot ran before PROLIFIC__PROJECT_ID was set). If Prolific
    refuses, that is a 502 with Prolific's message, as for the pilot."""
    excluded = client.post("/api/admin/experiments", json=_prolific_experiment_payload()).json()
    _mark_experiment_status(sync_engine, excluded["id"], "FINISHED")
    new = client.post("/api/admin/experiments", json=_prolific_experiment_payload()).json()

    enable_prolific.prolific.project_id = ""
    studies = _mock_create_study(study_id="PILOT_GRP")
    _make_launchable(client, new["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{new['id']}/prolific/pilot",
        json={**_pilot_payload(), "excluded_experiment_ids": [excluded["id"]]},
    )
    assert pilot_resp.status_code == 200, pilot_resp.text
    _mock_publish_study(study_id="PILOT_GRP")
    assert client.post(f"/api/admin/experiments/{new['id']}/prolific/rounds/1/publish").is_success
    _mock_close_study(study_id="PILOT_GRP")
    assert client.post(f"/api/admin/experiments/{new['id']}/prolific/rounds/1/close").is_success

    enable_prolific.prolific.project_id = "test-project"
    _mock_group_create_refused()
    resp = client.post(f"/api/admin/experiments/{new['id']}/prolific/rounds", json={"places": 3})

    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"] == (
        "Failed to create round on Prolific. Prolific said: Group limit reached"
    )
    assert studies.call_count == 1  # the pilot's only
    rounds = client.get(f"/api/admin/experiments/{new['id']}/prolific/rounds").json()
    assert [round_["round_number"] for round_ in rounds] == [0]


@respx.mock
def test_prolific_round_edit_reports_a_failed_group_create_as_502(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """Adding an exclusion whose experiment has no participant group yet
    creates one; if Prolific refuses, the edit is a 502 with its message."""
    excluded = client.post("/api/admin/experiments", json=_prolific_experiment_payload()).json()
    _mark_experiment_status(sync_engine, excluded["id"], "FINISHED")
    experiment, _pilot = _create_prolific_experiment(client)

    _mock_group_create_refused()
    update_route = _mock_update_study()
    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1",
        json={"excluded_experiment_ids": [excluded["id"]]},
    )

    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"] == (
        "Failed to update study on Prolific. Prolific said: Group limit reached"
    )
    assert not update_route.called
    rounds = client.get(f"/api/admin/experiments/{experiment['id']}/prolific/rounds").json()
    assert rounds[0]["excluded_experiment_ids"] == []


@respx.mock
def test_prolific_pilot_blocks_own_group_by_default(
    client: TestClient,
    enable_prolific,
):
    """Even without any explicit exclusions, every round launch should include
    the experiment's own group in the blocklist. Groups are dynamic, so this
    is what keeps raters from one round out of every other round of the same
    experiment."""
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    experiment = create_resp.json()

    study_route = _mock_create_study(study_id="PILOT_OWN")
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json={**_pilot_payload(), "screeners": []},
    )
    assert pilot_resp.status_code == 200, pilot_resp.text
    sent = json.loads(study_route.calls[-1].request.content.decode())
    assert _blocklist_values(sent["filters"]) == [_expected_group_id(experiment)]


@respx.mock
def test_prolific_pilot_dedupes_excluded_ids(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """Duplicate IDs in `excluded_experiment_ids` should be collapsed at the
    API boundary — the study payload must not repeat a group in its blocklist,
    and the round response echoes the deduped list."""
    excluded_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    excluded = excluded_resp.json()
    _mark_experiment_status(sync_engine, excluded["id"], "FINISHED")

    new_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    new = new_resp.json()

    study_route = _mock_create_study(study_id="PILOT_DEDUP")
    _make_launchable(client, new["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{new['id']}/prolific/pilot",
        json={
            **_pilot_payload(),
            "excluded_experiment_ids": [excluded["id"], excluded["id"]],
        },
    )
    assert pilot_resp.status_code == 200, pilot_resp.text
    assert pilot_resp.json()["excluded_experiment_ids"] == [excluded["id"]]
    sent = json.loads(study_route.calls[-1].request.content.decode())
    values = _blocklist_values(sent["filters"])
    assert len(values) == len(set(values))


@respx.mock
def test_rater_start_session_adds_participant_to_group(
    client: TestClient,
    enable_prolific,
):
    """A non-preview rater starting a session should be POSTed to the
    experiment's participant group so later experiments can blocklist them."""
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    experiment = create_resp.json()
    _upload_questions(client, experiment["id"])

    _mock_create_study(study_id="PILOT_ADD")
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    expected_group = _expected_group_id(experiment)
    add_route = respx.post(
        f"{PROLIFIC_BASE}/participant-groups/{expected_group}/participants/"
    ).mock(return_value=Response(200, json={"participant_ids": ["PID_R1"]}))

    start_resp = client.post(
        "/api/raters/start",
        params={
            "experiment_id": experiment["id"],
            "PROLIFIC_PID": "PID_R1",
            "STUDY_ID": "STUDY_ADD",
            "SESSION_ID": "SESSION_R1",
        },
    )
    assert start_resp.status_code == 200, start_resp.text
    assert add_route.called, "expected rater to be POSTed to the participant group"
    body = json.loads(add_route.calls[-1].request.content.decode())
    assert body == {"participant_ids": ["PID_R1"]}


@respx.mock
def test_rater_start_session_tolerates_prolific_add_failure(
    client: TestClient,
    enable_prolific,
):
    """Adding a rater to the participant group is best-effort — a failure from
    Prolific must never block rater entry, and the rater must still get a
    valid session token back."""
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    experiment = create_resp.json()
    _upload_questions(client, experiment["id"])

    _mock_create_study(study_id="PILOT_ADDFAIL")
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    expected_group = _expected_group_id(experiment)
    respx.post(f"{PROLIFIC_BASE}/participant-groups/{expected_group}/participants/").mock(
        return_value=Response(400, json={"error": {"error_code": 140003}}),
    )

    start_resp = client.post(
        "/api/raters/start",
        params={
            "experiment_id": experiment["id"],
            "PROLIFIC_PID": "PID_R_BAD",
            "STUDY_ID": "STUDY_ADDFAIL",
            "SESSION_ID": "SESSION_R_BAD",
        },
    )
    assert start_resp.status_code == 200, start_resp.text
    assert start_resp.json().get("rater_session_token")


@respx.mock
def test_rater_start_session_skips_group_add_for_preview(
    client: TestClient,
    enable_prolific,
):
    """Preview raters aren't real Prolific participants — the group-add call
    would 400 with an unknown participant ID, so we skip it entirely."""
    create_resp = client.post("/api/admin/experiments", json=_prolific_experiment_payload())
    experiment = create_resp.json()
    _upload_questions(client, experiment["id"])

    _mock_create_study(study_id="PILOT_PREVIEW")
    _make_launchable(client, experiment["id"])
    pilot_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/pilot",
        json=_pilot_payload(),
    )
    assert pilot_resp.status_code == 200, pilot_resp.text

    expected_group = _expected_group_id(experiment)
    add_route = respx.post(
        f"{PROLIFIC_BASE}/participant-groups/{expected_group}/participants/"
    ).mock(return_value=Response(200, json={"participant_ids": []}))

    start_resp = client.post(
        "/api/raters/start",
        params={
            "experiment_id": experiment["id"],
            "PROLIFIC_PID": "PID_PREVIEW",
            "STUDY_ID": "STUDY_PREVIEW",
            "SESSION_ID": "SESSION_PREVIEW",
            "preview": "true",
        },
    )
    assert start_resp.status_code == 200, start_resp.text
    assert not add_route.called, "preview raters should not be added to the group"


# ── Experiment lifecycle state machine ───────────────────────────────────────
# DRAFT -> LAUNCH (auto, on first main round) -> FINISHED (manual). Delete
# stays legal in every state. Once past DRAFT, experiment-level config is
# locked; exclusion targets must be FINISHED (with grandfathering for IDs
# already on a round when its target's status changed).


def test_new_experiment_starts_in_draft(client: TestClient):
    experiment = _create_experiment(client)
    assert experiment["status"] == "DRAFT"


@respx.mock
def test_experiment_transitions_to_launch_on_first_publish(
    client: TestClient,
    enable_prolific,
):
    experiment, _pilot = _create_prolific_experiment(client)
    stored = next(
        item
        for item in client.get("/api/admin/experiments").json()
        if item["id"] == experiment["id"]
    )
    # Creating the pilot alone leaves the experiment in DRAFT — nothing is live
    # on Prolific until publish, so config stays editable.
    assert stored["status"] == "DRAFT"

    _mock_publish_study()
    publish_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/publish",
    )
    assert publish_resp.status_code == 200, publish_resp.text

    # Publishing the first round — even the pilot — flips DRAFT to LAUNCH:
    # participants may start rating any moment, so config freezes.
    stored = next(
        item
        for item in client.get("/api/admin/experiments").json()
        if item["id"] == experiment["id"]
    )
    assert stored["status"] == "LAUNCH"


@respx.mock
def test_experiment_launch_is_idempotent_on_subsequent_publishes(
    client: TestClient,
    enable_prolific,
):
    """Second and later publishes must not disturb an already-LAUNCH status."""
    experiment, _pilot = _create_prolific_experiment(client)
    _mock_publish_study()
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/publish")
    _mock_close_study()
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1/close")

    _mock_create_study(study_id="R1")
    client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds",
        json={"places": 3},
    )
    _mock_publish_study(study_id="R1")
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/2/publish")

    stored = next(
        item
        for item in client.get("/api/admin/experiments").json()
        if item["id"] == experiment["id"]
    )
    assert stored["status"] == "LAUNCH"


def test_update_experiment_locked_after_launch(client: TestClient, sync_engine):
    experiment = _create_experiment(client)
    _mark_experiment_status(sync_engine, experiment["id"], "LAUNCH")

    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "top_n", "assistance_params": {"n": 4}},
    )
    assert resp.status_code == 400
    assert "assistance_method" in resp.json()["detail"]


def test_update_experiment_allows_unchanged_locked_fields(
    client: TestClient,
    sync_engine,
):
    """The frontend often re-sends unchanged locked fields alongside the one
    field it's editing. Only actual value changes should trip the lock."""
    experiment = _create_experiment(client)
    _mark_experiment_status(sync_engine, experiment["id"], "LAUNCH")

    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={
            "assistance_method": experiment["assistance_method"],
            "assistance_params": experiment["assistance_params"],
            "internal_name": "renamed",
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["internal_name"] == "renamed"


def test_update_experiment_merges_partial_assistance_params(client: TestClient):
    """The confidence dropdown PATCHes `{"confidence_method": ...}` alone; keys
    it doesn't name, like `max_rounds` set at create, must survive."""
    created = client.post(
        "/api/admin/experiments",
        json={
            "name": _unique_name("experiment"),
            "assistance_method": "human_as_a_tool",
            "assistance_params": {"confidence_method": "self_report", "max_rounds": 2},
        },
    ).json()

    resp = client.patch(
        f"/api/admin/experiments/{created['id']}",
        json={
            "assistance_method": "human_as_a_tool",
            "assistance_params": {"confidence_method": "sampling"},
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["assistance_params"] == {"confidence_method": "sampling", "max_rounds": 2}


def test_update_experiment_lock_compares_merged_assistance_params(
    client: TestClient,
    sync_engine,
):
    """Under merge semantics a partial that restates a stored value is a no-op,
    and one that changes a value is still a locked-field edit."""
    created = client.post(
        "/api/admin/experiments",
        json={
            "name": _unique_name("experiment"),
            "assistance_method": "top_n",
            "assistance_params": {
                "n": 3,
                "assistance_models": {
                    "top_n": {
                        "model": "openrouter/openai/gpt-4o",
                        "reasoning_effort": None,
                        "text_verbosity": None,
                        "temperature": 0,
                    }
                },
            },
        },
    ).json()
    _mark_experiment_status(sync_engine, created["id"], "LAUNCH")
    url = f"/api/admin/experiments/{created['id']}"

    restated = client.patch(url, json={"assistance_method": "top_n", "assistance_params": {"n": 3}})
    assert restated.status_code == 200, restated.text

    changed = client.patch(url, json={"assistance_method": "top_n", "assistance_params": {"n": 4}})
    assert changed.status_code == 400
    assert "assistance_params" in changed.json()["detail"]


def test_upload_questions_locked_after_launch(client: TestClient, sync_engine):
    experiment = _create_experiment(client)
    _mark_experiment_status(sync_engine, experiment["id"], "LAUNCH")

    csv_data = "question_id,question_text\nq1,Is this ok?"
    resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/upload",
        files={"file": ("questions.csv", csv_data, "text/csv")},
    )
    assert resp.status_code == 400
    assert "LAUNCH" in resp.json()["detail"]


def test_delete_allowed_in_every_state(client: TestClient, sync_engine):
    for status in ("DRAFT", "LAUNCH", "FINISHED"):
        experiment = _create_experiment(client)
        _mark_experiment_status(sync_engine, experiment["id"], status)
        resp = client.delete(f"/api/admin/experiments/{experiment['id']}")
        assert resp.status_code == 200, f"delete failed in {status}: {resp.text}"


@respx.mock
def test_finish_experiment_requires_all_rounds_terminal(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    experiment, pilot = _create_prolific_experiment(client)
    # LAUNCH the experiment by hand — we don't need a real round for the
    # finish-precondition check itself, just the state transition.
    _mark_experiment_status(sync_engine, experiment["id"], "LAUNCH")

    # Pilot is still UNPUBLISHED → non-terminal → cannot finish.
    resp = client.post(f"/api/admin/experiments/{experiment['id']}/finish")
    assert resp.status_code == 400
    assert "Non-terminal" in resp.json()["detail"]

    _mock_publish_study()
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{pilot['id']}/publish")
    _mock_close_study()
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{pilot['id']}/close")

    resp = client.post(f"/api/admin/experiments/{experiment['id']}/finish")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "FINISHED"


def test_finish_requires_launch_state(client: TestClient):
    experiment = _create_experiment(client)  # still DRAFT
    resp = client.post(f"/api/admin/experiments/{experiment['id']}/finish")
    assert resp.status_code == 400


def test_finish_is_terminal(client: TestClient, sync_engine):
    experiment = _create_experiment(client)
    _mark_experiment_status(sync_engine, experiment["id"], "FINISHED")
    resp = client.post(f"/api/admin/experiments/{experiment['id']}/finish")
    assert resp.status_code == 400
    assert "already finished" in resp.json()["detail"].lower()


@respx.mock
def test_pilot_exclusion_rejects_non_finished_target(
    client: TestClient,
    enable_prolific,
):
    """Fresh DRAFT target must be rejected as an exclusion source; only
    FINISHED experiments are valid pickers on new writes."""
    draft_target = client.post("/api/admin/experiments", json=_prolific_experiment_payload()).json()

    new = client.post("/api/admin/experiments", json=_prolific_experiment_payload()).json()
    _mock_create_study(study_id="PILOT_REJ")
    _make_launchable(client, new["id"])
    resp = client.post(
        f"/api/admin/experiments/{new['id']}/prolific/pilot",
        json={**_pilot_payload(), "excluded_experiment_ids": [draft_target["id"]]},
    )
    assert resp.status_code == 400
    assert "finished" in resp.json()["detail"].lower()


@respx.mock
def test_round_update_grandfathers_existing_exclusion(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    """A target that was FINISHED when added to a round stays valid even if
    its status later changes — grandfathering keeps unrelated edits from
    tripping on stale IDs."""
    target = client.post("/api/admin/experiments", json=_prolific_experiment_payload()).json()
    _mark_experiment_status(sync_engine, target["id"], "FINISHED")

    experiment, _pilot = _create_prolific_experiment(client)

    _mock_update_study()
    add_resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1",
        json={"excluded_experiment_ids": [target["id"]]},
    )
    assert add_resp.status_code == 200, add_resp.text

    # Target regresses out of FINISHED — a re-write of the same list must
    # still succeed for the grandfathered ID.
    _mark_experiment_status(sync_engine, target["id"], "DRAFT")
    keep_resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1",
        json={"excluded_experiment_ids": [target["id"]]},
    )
    assert keep_resp.status_code == 200, keep_resp.text


@respx.mock
def test_round_update_rejects_newly_added_non_finished_target(
    client: TestClient,
    enable_prolific,
):
    draft_target = client.post("/api/admin/experiments", json=_prolific_experiment_payload()).json()
    experiment, _pilot = _create_prolific_experiment(client)

    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/1",
        json={"excluded_experiment_ids": [draft_target["id"]]},
    )
    assert resp.status_code == 400
    assert "finished" in resp.json()["detail"].lower()


@respx.mock
def test_cannot_launch_new_round_after_finished(
    client: TestClient,
    enable_prolific,
    sync_engine,
):
    experiment, _pilot = _create_prolific_experiment(client)
    _mark_experiment_status(sync_engine, experiment["id"], "FINISHED")

    resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds",
        json={"places": 3},
    )
    assert resp.status_code == 400
    assert "finished" in resp.json()["detail"].lower()


@respx.mock
def test_finish_end_to_end_from_draft(
    client: TestClient,
    enable_prolific,
):
    """Full lifecycle without `_mark_experiment_status`: pilot → publish →
    close → main round (natural DRAFT to LAUNCH) → publish → close → finish.
    Guards the transition invariants that the shortcut bypasses."""
    experiment, pilot = _create_prolific_experiment(client)

    _mock_publish_study()
    publish_pilot = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{pilot['id']}/publish"
    )
    assert publish_pilot.status_code == 200, publish_pilot.text
    _mock_close_study()
    close_pilot = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{pilot['id']}/close"
    )
    assert close_pilot.status_code == 200, close_pilot.text

    _mock_create_study(study_id="MAIN")
    main_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds",
        json={"places": 3},
    )
    assert main_resp.status_code == 200, main_resp.text
    main_round = main_resp.json()

    stored = next(
        item
        for item in client.get("/api/admin/experiments").json()
        if item["id"] == experiment["id"]
    )
    assert stored["status"] == "LAUNCH"

    # Main round still UNPUBLISHED — finish must reject.
    early_finish = client.post(f"/api/admin/experiments/{experiment['id']}/finish")
    assert early_finish.status_code == 400
    assert "Non-terminal" in early_finish.json()["detail"]

    _mock_publish_study(study_id="MAIN")
    client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{main_round['id']}/publish"
    )
    _mock_close_study(study_id="MAIN")
    client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{main_round['id']}/close"
    )

    finish_resp = client.post(f"/api/admin/experiments/{experiment['id']}/finish")
    assert finish_resp.status_code == 200, finish_resp.text
    assert finish_resp.json()["status"] == "FINISHED"


# ── Duplicate experiment ──────────────────────────────────────────────────────


def test_duplicate_copies_dataset_instructions_and_ratings_target(client: TestClient):
    base_name = _unique_name("dup-source")
    created = client.post(
        "/api/admin/experiments",
        json={
            "name": base_name,
            "internal_name": f"{base_name}-internal",
            "num_ratings_per_question": 4,
        },
    ).json()
    meta = {
        "description": "Pilot dataset on x.",
        "system_prompt": "You are an evaluator.",
        "human_prompt_prefix": "Consider the text below.",
        "human_prompt_suffix": "Pick the best option.",
        "prolific_pool": "uk_representative_sample",
    }
    client.post(
        f"/api/admin/experiments/{created['id']}/upload",
        files={"file": ("with_meta.csv", _csv_with_meta(meta), "text/csv")},
    )

    response = client.post(f"/api/admin/experiments/{created['id']}/duplicate")
    assert response.status_code == 200, response.text
    copy = response.json()

    assert copy["id"] != created["id"]
    assert copy["name"] == f"{base_name} COPY"
    assert copy["internal_name"] == f"{base_name}-internal COPY"
    assert copy["num_ratings_per_question"] == 4
    for key, value in meta.items():
        assert copy[key] == value
    assert copy["question_count"] == 2
    assert copy["rating_count"] == 0

    # Everything else resets to defaults.
    assert copy["status"] == "DRAFT"
    assert copy["assistance_method"] == "none"
    assert copy["assistance_params"] is None
    assert copy["prolific_completion_url"] is None

    # Upload provenance travels with the dataset.
    uploads = client.get(f"/api/admin/experiments/{copy['id']}/uploads").json()
    assert [u["filename"] for u in uploads] == ["with_meta.csv"]
    assert uploads[0]["dataset_meta"] == meta


def test_duplicate_bumps_suffix_on_repeated_copies(client: TestClient):
    created = _create_experiment(client)

    first = client.post(f"/api/admin/experiments/{created['id']}/duplicate").json()
    second = client.post(f"/api/admin/experiments/{created['id']}/duplicate").json()

    assert first["name"] == f"{created['name']} COPY"
    assert second["name"] == f"{created['name']} COPY (2)"


def test_duplicate_preserves_parent_question_links(client: TestClient):
    created = _create_experiment(client)
    _upload_parent_and_children(client, created["id"])

    copy = client.post(f"/api/admin/experiments/{created['id']}/duplicate").json()
    # Parent rows don't count as ratable questions, so only the two children.
    assert copy["question_count"] == 2

    session_payload = _start_session(client, copy["id"], prolific_pid="PID_DUP_PARENT")
    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()
    assert question["question_text"] in CHILD_TEXTS
    assert question["parent_question_text"] == PARENT_TEXT


def test_duplicate_finished_experiment_yields_draft(client: TestClient, sync_engine):
    created = _create_experiment(client)
    _mark_experiment_status(sync_engine, created["id"], "FINISHED")

    response = client.post(f"/api/admin/experiments/{created['id']}/duplicate")
    assert response.status_code == 200
    assert response.json()["status"] == "DRAFT"


def test_duplicate_missing_experiment_returns_404(client: TestClient):
    response = client.post("/api/admin/experiments/999999/duplicate")
    assert response.status_code == 404


def test_duplicate_batches_long_context_rows_across_multiple_inserts(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Copying long-context rows splits into several INSERTs, parent refs intact.

    The upload path batches, but duplicate flushed every clone in one statement,
    which OOM-killed the production database on a 760-row longbenchv2 copy. The
    payload cap is lowered here so a small fixture crosses batch boundaries,
    including between a parent and its children.
    """
    monkeypatch.setattr(get_settings().uploads, "max_insert_payload_bytes", 2048)

    document = "D" * 3000  # on its own exceeds the cap, so it batches alone
    rows = [
        "question_id,question_text,gt_answer,options,question_type,parent_question_id",
        f'parent1,"{document}",,,,',
    ]
    rows += [f"sub{i},Question {i} about the document?,Yes,Yes|No,MC,parent1" for i in range(10)]

    source = _create_experiment(client)
    upload = client.post(
        f"/api/admin/experiments/{source['id']}/upload",
        files={"file": ("long_context.csv", "\n".join(rows), "text/csv")},
    )
    assert upload.status_code == 200, upload.text

    with caplog.at_level(logging.INFO, logger="services.admin.experiments"):
        response = client.post(f"/api/admin/experiments/{source['id']}/duplicate")

    assert response.status_code == 200, response.text
    copy = response.json()
    assert copy["question_count"] == 10  # parent rows aren't ratable

    # Guards against passing vacuously: the copy must actually have crossed a
    # batch boundary, otherwise it proves nothing about batching.
    batch_counts = [
        record.attributes["insert_batches"]
        for record in caplog.records
        if getattr(record, "attributes", {}).get("insert_batches") is not None
    ]
    assert batch_counts and batch_counts[0] > 1, batch_counts

    # Parent refs must survive being remapped across batch boundaries.
    session_payload = _start_session(client, copy["id"], prolific_pid="PID_DUP_LONG")
    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()
    assert question["parent_question_text"] == document


def _list_entry(client: TestClient, experiment_id: int) -> dict:
    return next(
        item for item in client.get("/api/admin/experiments").json() if item["id"] == experiment_id
    )


@respx.mock
def test_list_experiments_surfaces_pending_action_flag(
    client: TestClient,
    enable_prolific,
):
    """The list endpoint flags experiments with a pending admin action so the
    dashboard can show an attention dot: an unpublished draft round, then
    (after all rounds close with the target unmet) a prompt to launch another
    round. Terminal / actively-collecting states carry no flag."""
    experiment, pilot = _create_prolific_experiment(client)  # 2 questions × target 2

    # Pilot draft sits UNPUBLISHED → publish it.
    entry = _list_entry(client, experiment["id"])
    assert entry["needs_attention"] is True
    assert "publish" in entry["attention_reason"].lower()

    _mock_publish_study()
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{pilot['id']}/publish")
    _mock_close_study()
    client.post(f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{pilot['id']}/close")

    _mock_create_study(study_id="MAIN")
    main_round = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds",
        json={"places": 3},
    ).json()

    _mock_publish_study(study_id="MAIN")
    client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{main_round['id']}/publish"
    )

    # Main round is ACTIVE (still collecting) → nothing to do, no flag.
    entry = _list_entry(client, experiment["id"])
    assert entry["needs_attention"] is False
    assert entry["attention_reason"] is None

    _mock_close_study(study_id="MAIN")
    client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{main_round['id']}/close"
    )

    # All rounds closed, no ratings collected → target unmet → launch another round.
    entry = _list_entry(client, experiment["id"])
    assert entry["needs_attention"] is True
    assert "launch another round" in entry["attention_reason"].lower()

    finish_resp = client.post(f"/api/admin/experiments/{experiment['id']}/finish")
    assert finish_resp.status_code == 200, finish_resp.text

    # Finished experiments are terminal → never flagged.
    entry = _list_entry(client, experiment["id"])
    assert entry["needs_attention"] is False
    assert entry["attention_reason"] is None


# ---------------------------------------------------------------------------
# Question assignment (reservation) behavior
# ---------------------------------------------------------------------------


def _create_experiment_with_target(client: TestClient, target: int) -> dict:
    response = client.post(
        "/api/admin/experiments",
        json={
            "name": _unique_name("experiment"),
            "num_ratings_per_question": target,
        },
    )
    assert response.status_code == 200
    return response.json()


def _get_next_question(client: TestClient, session_payload: dict) -> dict | None:
    response = client.get("/api/raters/next-question", headers=_rater_headers(session_payload))
    assert response.status_code == 200
    return response.json()


def _submit(client: TestClient, session_payload: dict, question: dict) -> None:
    response = client.post(
        "/api/raters/submit",
        headers=_rater_headers(session_payload),
        json={
            "question_id": question["id"],
            "answer": "Yes",
            "confidence": 4,
            "time_started": datetime.now(UTC).isoformat(),
        },
    )
    assert response.status_code == 200, response.text


def test_concurrent_raters_get_distinct_questions_via_reservations(client: TestClient):
    # Target 1 with 2 questions: serving a question reserves its only slot,
    # so a second rater must get the other question even though nothing has
    # been submitted yet. A third rater joins as backfill on the least-covered
    # in-flight question rather than being sent home while ratings are still
    # unsubmitted.
    experiment = _create_experiment_with_target(client, target=1)
    _upload_questions(client, experiment["id"])

    session_a = _start_session(client, experiment["id"], prolific_pid="PID_RES_A")
    question_a = _get_next_question(client, session_a)

    session_b = _start_session(client, experiment["id"], prolific_pid="PID_RES_B")
    question_b = _get_next_question(client, session_b)

    assert question_a is not None and question_b is not None
    assert question_a["id"] != question_b["id"]

    session_c = _start_session(client, experiment["id"], prolific_pid="PID_RES_C")
    question_c = _get_next_question(client, session_c)
    assert question_c is not None
    assert question_c["id"] in {question_a["id"], question_b["id"]}


def _upload_single_question(client: TestClient, experiment_id: int) -> None:
    csv_data = (
        "question_id,question_text,gt_answer,options,question_type\n"
        "only,The only question,Yes,Yes|No,MC"
    )
    response = client.post(
        f"/api/admin/experiments/{experiment_id}/upload",
        files={"file": ("single.csv", csv_data, "text/csv")},
    )
    assert response.status_code == 200


def test_extra_raters_backfill_inflight_question_and_overshoot_is_accepted(client: TestClient):
    # One question, target 1. The first rater reserves the slot; later raters
    # join the same question as backfill (a reserving rater may never submit,
    # and their sessions are already paid for either way).
    experiment = _create_experiment_with_target(client, target=1)
    _upload_single_question(client, experiment["id"])

    sessions = [
        _start_session(client, experiment["id"], prolific_pid=f"PID_BF_{i}") for i in range(3)
    ]
    served = [_get_next_question(client, session) for session in sessions]
    assert all(question is not None for question in served)
    assert len({question["id"] for question in served}) == 1

    # A backfiller submits first: the committed target is met, yet both the
    # original holder's late rating and a fresh in-session rater's extra are
    # still accepted (flagged for truncation in the export).
    _submit(client, sessions[1], served[1])
    _submit(client, sessions[0], served[0])

    session_late = _start_session(client, experiment["id"], prolific_pid="PID_BF_LATE")
    late_question = _get_next_question(client, session_late)
    assert late_question is not None
    _submit(client, session_late, late_question)
    # Only exhaustion ends the session: the late rater has now rated
    # everything, so nothing further is served.
    assert _get_next_question(client, session_late) is None


def test_next_question_reserves_and_is_stable_across_refreshes(client: TestClient):
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_REFRESH")

    first = _get_next_question(client, session_payload)
    second = _get_next_question(client, session_payload)

    assert first is not None and second is not None
    assert first["id"] == second["id"]


def test_rater_keeps_rating_after_target_until_exhausted(client: TestClient):
    experiment = _create_experiment_with_target(client, target=1)
    _upload_questions(client, experiment["id"])

    session_a = _start_session(client, experiment["id"], prolific_pid="PID_TGT_A")
    for _ in range(2):
        question = _get_next_question(client, session_a)
        assert question is not None
        _submit(client, session_a, question)
    # Rater A has personally rated everything; only then are they done.
    assert _get_next_question(client, session_a) is None

    # Every question is at target, but a rater already in session is paid
    # either way — keep serving them; their extras are flagged in the export
    # and can substitute for quality-filtered ratings.
    session_b = _start_session(client, experiment["id"], prolific_pid="PID_TGT_B")
    for _ in range(2):
        question = _get_next_question(client, session_b)
        assert question is not None
        _submit(client, session_b, question)
    assert _get_next_question(client, session_b) is None


def test_end_session_releases_reserved_slot(client: TestClient):
    experiment = _create_experiment_with_target(client, target=1)
    _upload_questions(client, experiment["id"])

    session_a = _start_session(client, experiment["id"], prolific_pid="PID_REL_A")
    question_a = _get_next_question(client, session_a)
    session_b = _start_session(client, experiment["id"], prolific_pid="PID_REL_B")
    question_b = _get_next_question(client, session_b)
    assert question_a is not None and question_b is not None

    # A walks away without answering; their reserved slot must become
    # servable again immediately.
    end_response = client.post("/api/raters/end-session", headers=_rater_headers(session_a))
    assert end_response.status_code == 200

    session_c = _start_session(client, experiment["id"], prolific_pid="PID_REL_C")
    question_c = _get_next_question(client, session_c)
    assert question_c is not None
    assert question_c["id"] == question_a["id"]

    # The ended rater can't be served (and re-reserve) anything either —
    # mirrors submit_rating's is_active check.
    rejected = client.get("/api/raters/next-question", headers=_rater_headers(session_a))
    assert rejected.status_code == 403


def test_feedback_is_saved_after_the_session_ends_and_shown_in_analytics(client: TestClient):
    experiment = _create_experiment_with_target(client, target=1)
    _upload_questions(client, experiment["id"])
    session = _start_session(client, experiment["id"], prolific_pid="PID_FEEDBACK")
    _submit(client, session, _get_next_question(client, session))
    headers = _rater_headers(session)
    assert client.post("/api/raters/end-session", headers=headers).status_code == 200

    def stored_feedback() -> str | None:
        analytics = client.get(f"/api/admin/experiments/{experiment['id']}/analytics").json()
        return analytics["raters"][0]["feedback"]

    assert stored_feedback() is None

    # The screen comes after the last question, so an ended session must
    # still be able to post.
    saved = client.post(
        "/api/raters/feedback", headers=headers, json={"feedback": "  Question 2 was unclear.\n"}
    )
    assert saved.status_code == 200, saved.text
    assert stored_feedback() == "Question 2 was unclear."

    export = client.get(f"/api/admin/experiments/{experiment['id']}/export")
    rows = list(csv.DictReader(io.StringIO(export.text)))
    assert [row["rater_feedback"] for row in rows] == ["Question 2 was unclear."]

    too_long = client.post("/api/raters/feedback", headers=headers, json={"feedback": "x" * 5001})
    assert too_long.status_code == 422
    assert client.post("/api/raters/feedback", json={"feedback": "no session"}).status_code == 422


def _start_preview_session(client: TestClient, experiment_id: int, prolific_pid: str) -> dict:
    response = client.post(
        "/api/raters/start",
        params={
            "experiment_id": experiment_id,
            "PROLIFIC_PID": prolific_pid,
            "STUDY_ID": "preview",
            "SESSION_ID": f"SESSION_{prolific_pid}",
            "preview": "true",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    consent = client.post("/api/raters/consent", headers=_rater_headers(payload))
    assert consent.status_code == 200, consent.text
    payload.update(consent.json())
    return payload


def test_preview_ratings_do_not_count_toward_target(client: TestClient):
    experiment = _create_experiment_with_target(client, target=1)
    _upload_questions(client, experiment["id"])

    preview_session = _start_preview_session(client, experiment["id"], "PID_PREV_BLOCK")
    for _ in range(2):
        question = _get_next_question(client, preview_session)
        assert question is not None
        _submit(client, preview_session, question)

    # Both questions carry a preview rating, but real work must still be served.
    real_session = _start_session(client, experiment["id"], prolific_pid="PID_PREV_REAL")
    assert _get_next_question(client, real_session) is not None


def test_preview_rater_can_walk_flow_when_target_met(client: TestClient):
    experiment = _create_experiment_with_target(client, target=1)
    _upload_questions(client, experiment["id"])

    real_session = _start_session(client, experiment["id"], prolific_pid="PID_WALK_REAL")
    for _ in range(2):
        question = _get_next_question(client, real_session)
        assert question is not None
        _submit(client, real_session, question)

    # Real raters are done, but a preview session still gets served so the
    # admin can always demo the flow.
    preview_session = _start_preview_session(client, experiment["id"], "PID_WALK_PREV")
    assert _get_next_question(client, preview_session) is not None


def _fetch_question_db_ids(sync_engine, experiment_id: int) -> list[int]:
    with sync_engine.begin() as conn:
        rows = conn.execute(
            text("SELECT id FROM questions WHERE experiment_id = :experiment_id ORDER BY id"),
            {"experiment_id": experiment_id},
        ).all()
    return [row[0] for row in rows]


def _seed_rating_from_new_rater(
    sync_engine,
    *,
    experiment_id: int,
    question_db_id: int,
    prolific_id: str,
) -> None:
    with sync_engine.begin() as conn:
        rater_id = conn.execute(
            text(
                """
                INSERT INTO raters (
                    prolific_id, study_id, session_id, experiment_id,
                    session_start, is_active
                ) VALUES (
                    :prolific_id, 'STUDY_SEED', :session_id, :experiment_id,
                    NOW(), true
                ) RETURNING id
                """
            ),
            {
                "prolific_id": prolific_id,
                "session_id": f"SESSION_{prolific_id}",
                "experiment_id": experiment_id,
            },
        ).scalar_one()
        conn.execute(
            text(
                """
                INSERT INTO ratings (
                    question_id, rater_id, answer, confidence,
                    time_started, time_submitted
                ) VALUES (:question_id, :rater_id, 'Yes', 3, NOW(), NOW())
                """
            ),
            {"question_id": question_db_id, "rater_id": rater_id},
        )


def test_stats_effective_ratings_cap_overshoot_per_question(client: TestClient, sync_engine):
    # Target 2. q1 overshoots to 3 ratings, q2 has only 1: raw total (4)
    # reads as target met, effective total (min-capped per question) must not.
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    q1_id, q2_id = _fetch_question_db_ids(sync_engine, experiment["id"])

    for index in range(3):
        _seed_rating_from_new_rater(
            sync_engine,
            experiment_id=experiment["id"],
            question_db_id=q1_id,
            prolific_id=f"PID_CAP_Q1_{index}",
        )
    _seed_rating_from_new_rater(
        sync_engine,
        experiment_id=experiment["id"],
        question_db_id=q2_id,
        prolific_id="PID_CAP_Q2_0",
    )

    stats = client.get(f"/api/admin/experiments/{experiment['id']}/stats").json()
    assert stats["total_ratings"] == 4
    assert stats["effective_ratings"] == 3  # min(3, 2) + min(1, 2)
    assert stats["questions_complete"] == 1


def test_export_flags_ratings_beyond_target(client: TestClient, sync_engine):
    # Target 2 with 3 ratings on one question: the first two by submission
    # order count toward the target, the third is flagged for truncation.
    experiment = _create_experiment(client)
    _upload_questions(client, experiment["id"])
    q1_id, _q2_id = _fetch_question_db_ids(sync_engine, experiment["id"])

    for index in range(3):
        _seed_rating_from_new_rater(
            sync_engine,
            experiment_id=experiment["id"],
            question_db_id=q1_id,
            prolific_id=f"PID_TRUNC_{index}",
        )

    with client.stream("GET", f"/api/admin/experiments/{experiment['id']}/export") as response:
        assert response.status_code == 200
        body = "".join(response.iter_text())

    rows = list(csv.DictReader(io.StringIO(body)))
    assert len(rows) == 3
    rows.sort(key=lambda row: int(row["rating_id"]))
    assert [row["counts_toward_target"] for row in rows] == ["True", "True", "False"]


@respx.mock
def test_submit_auto_stops_active_round_when_target_met(client: TestClient, enable_prolific):
    # The pilot needs the questions, so they are in before the publish that
    # locks experiment config.
    experiment, pilot = _create_prolific_experiment(client)
    _mock_publish_study()
    publish_resp = client.post(
        f"/api/admin/experiments/{experiment['id']}/prolific/rounds/{pilot['id']}/publish"
    )
    assert publish_resp.status_code == 200

    stop_route = _mock_close_study()

    # Target 2 × 2 questions: two raters each rating both questions meet the
    # target on the final submit, which must stop the still-ACTIVE study.
    for prolific_pid in ("PID_STOP_A", "PID_STOP_B"):
        session_payload = _start_session(client, experiment["id"], prolific_pid=prolific_pid)
        for _ in range(2):
            question = _get_next_question(client, session_payload)
            assert question is not None
            _submit(client, session_payload, question)

    assert stop_route.called

    rounds = client.get(f"/api/admin/experiments/{experiment['id']}/prolific/rounds").json()
    assert rounds[0]["prolific_study_status"] == "AWAITING_REVIEW"


# ── Long-context uploads (batched inserts) ────────────────────────────────────


def test_upload_batches_long_context_rows_across_multiple_inserts(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Rows too large for one INSERT still land, with parent refs intact.

    A single statement carrying every row is what OOM-killed the production
    database on a longbenchv2 upload. The payload cap is lowered here so a small
    fixture crosses several batch boundaries, including between a parent and its
    children.
    """
    monkeypatch.setattr(get_settings().uploads, "max_insert_payload_bytes", 2048)

    document = "D" * 3000  # on its own exceeds the cap, so it batches alone
    rows = [
        "question_id,question_text,gt_answer,options,question_type,parent_question_id",
        f'parent1,"{document}",,,,',
    ]
    rows += [f"sub{i},Question {i} about the document?,Yes,Yes|No,MC,parent1" for i in range(10)]
    csv_data = "\n".join(rows)

    experiment = _create_experiment(client)
    with caplog.at_level(logging.INFO, logger="services.admin.uploads"):
        response = client.post(
            f"/api/admin/experiments/{experiment['id']}/upload",
            files={"file": ("long_context.csv", csv_data, "text/csv")},
        )

    assert response.status_code == 200, response.text
    assert response.json()["message"] == "Uploaded 11 questions"

    # Guards against the test passing vacuously: the fixture must actually have
    # crossed a batch boundary, otherwise it proves nothing about batching.
    batch_counts = [
        record.attributes["insert_batches"]
        for record in caplog.records
        if getattr(record, "attributes", {}).get("insert_batches") is not None
    ]
    assert batch_counts and batch_counts[0] > 1, batch_counts

    uploads_listed = client.get(f"/api/admin/experiments/{experiment['id']}/uploads").json()
    assert uploads_listed[0]["question_count"] == 11

    # Parent refs resolved even though parent and children landed in different
    # batches, and the long document survived intact.
    session_payload = _start_session(client, experiment["id"], prolific_pid="PID_LONG_CTX")
    question = client.get(
        "/api/raters/next-question",
        headers=_rater_headers(session_payload),
    ).json()
    assert question["question_text"].endswith("about the document?")
    assert question["parent_question_text"] == document


@pytest.mark.parametrize("field", ["is_markdown", "render_math"])
def test_rendering_flag_round_trips_to_rater_question_payload(client: TestClient, field):
    experiment = _create_experiment(client)
    assert experiment[field] is False

    response = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", field: True},
    )
    assert response.status_code == 200, response.text
    assert response.json()[field] is True

    response = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", field: False},
    )
    assert response.status_code == 200, response.text
    assert response.json()[field] is False

    # Omitting the field leaves it unchanged.
    client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", field: True},
    )
    response = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": "none", "description": "unrelated edit"},
    )
    assert response.status_code == 200, response.text
    assert response.json()[field] is True
    assert _fetch_experiment(client, experiment["id"])[field] is True

    _upload_questions(client, experiment["id"])
    copy = client.post(f"/api/admin/experiments/{experiment['id']}/duplicate").json()
    assert copy[field] is True

    session = _start_session(client, experiment["id"], prolific_pid=f"PID_{field}")
    question = client.get("/api/raters/next-question", headers=_rater_headers(session)).json()
    assert question[field] is True


@pytest.mark.parametrize(
    "field", ["is_markdown", "render_math", "block_copy_paste", "forbid_outside_tools"]
)
def test_update_experiment_locks_rendering_flag_after_launch(
    client: TestClient, sync_engine, field
):
    experiment = _create_experiment(client)
    _mark_experiment_status(sync_engine, experiment["id"], "LAUNCH")

    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={"assistance_method": experiment["assistance_method"], field: True},
    )
    assert resp.status_code == 400
    assert field in resp.json()["detail"]

    resp = client.patch(
        f"/api/admin/experiments/{experiment['id']}",
        json={
            "assistance_method": experiment["assistance_method"],
            field: experiment[field],
            "internal_name": "renamed",
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["internal_name"] == "renamed"
