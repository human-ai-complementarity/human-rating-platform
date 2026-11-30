"""The fold-`block_copy_paste`-into-`forbid_outside_tools` migration, run against the database."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text

_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic/versions/20261130000000_fold_block_copy_paste_into_forbid_outside_tools.py"
)


def _migration():
    spec = importlib.util.spec_from_file_location("fold_block_copy_paste_rev_db", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _experiment(client: TestClient, sync_engine, *, block: bool, forbid: bool) -> int:
    resp = client.post("/api/admin/experiments", json={"name": "Fold", "assistance_method": "none"})
    assert resp.status_code == 200, resp.text
    experiment_id = resp.json()["id"]
    with sync_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE experiments SET block_copy_paste = :block, "
                "forbid_outside_tools = :forbid WHERE id = :id"
            ),
            {"block": block, "forbid": forbid, "id": experiment_id},
        )
    return experiment_id


def _flags(sync_engine) -> dict[int, tuple[bool, bool]]:
    with sync_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT id, block_copy_paste, forbid_outside_tools FROM experiments")
        ).all()
    return {row[0]: (row[1], row[2]) for row in rows}


def test_upgrade_turns_the_ban_on_only_where_copy_was_blocked(client: TestClient, sync_engine):
    neither = _experiment(client, sync_engine, block=False, forbid=False)
    block_only = _experiment(client, sync_engine, block=True, forbid=False)
    forbid_only = _experiment(client, sync_engine, block=False, forbid=True)
    both = _experiment(client, sync_engine, block=True, forbid=True)

    with sync_engine.begin() as conn:
        changed = _migration().fold_block_copy_paste(conn)
        again = _migration().fold_block_copy_paste(conn)

    assert (changed, again) == (1, 0)
    assert _flags(sync_engine) == {
        neither: (False, False),
        block_only: (True, True),
        forbid_only: (False, True),
        both: (True, True),
    }
    resp = client.get(f"/api/admin/experiments/{block_only}")
    assert resp.json()["forbid_outside_tools"] is True


def test_downgrade_blocks_copy_wherever_the_ban_is_on(client: TestClient, sync_engine):
    off = _experiment(client, sync_engine, block=False, forbid=False)
    on = _experiment(client, sync_engine, block=False, forbid=True)

    with sync_engine.begin() as conn:
        assert _migration().restore_block_copy_paste(conn) == 1

    assert _flags(sync_engine) == {off: (False, False), on: (True, True)}
