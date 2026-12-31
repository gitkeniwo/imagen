"""Minimal backend smoke tests for local mode."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient


def test_health_local_mode_does_not_import_boto3(tmp_path: Path, monkeypatch) -> None:
    """Local mode serves /api/health using an isolated data dir without importing boto3."""
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(tmp_path))
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))

    from app import db
    from app.main import app

    assert db.DATA_DIR == tmp_path
    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp = client.get("/api/health")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "app": "imagen", "token": None}
    assert (tmp_path / "app.db").is_file()
    assert "boto3" not in sys.modules
