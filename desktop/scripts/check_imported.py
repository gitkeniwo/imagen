#!/usr/bin/env python3
"""Import-as-Imported and Uploaded ⇄ Imported conversion checks.

Runs the API in-process (FastAPI TestClient) on a throwaway data directory.
No provider is called.

    uv run --project backend python desktop/scripts/check_imported.py
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
data_dir = Path(tempfile.mkdtemp(prefix="imagen-imported-"))
os.environ["IMAGEN_DATA_DIR"] = str(data_dir)
sys.path.insert(0, str(REPO / "backend"))

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from app import db  # noqa: E402
from app.main import app  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str) -> None:
    print(("ok   " if cond else "FAIL ") + label)
    if not cond:
        failures.append(label)


def png(seed: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 3), (seed % 256, (seed * 7) % 256, 9)).save(buf, "PNG")
    return buf.getvalue()


def files(*seeds: int):
    return [("files", (f"f{s}.png", png(s), "image/png")) for s in seeds]


def records(conn, image_id: int):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM generations WHERE output_image_id = ? ORDER BY id", (image_id,)
    ).fetchall()]


with TestClient(app, base_url="http://127.0.0.1") as c:
    tag = c.post("/api/tags", json={"name": "imp"}).json()
    # An ordinary upload first: importing the same bytes must skip it.
    up = c.post("/api/images", files=files(1)).json()["images"][0]

    before = datetime.now(timezone.utc)
    r = c.post("/api/images/import", files=files(1, 2, 3, 2), data={"tagId": str(tag["id"])})
    check(r.status_code == 200, f"import 200 ({r.status_code} {r.text[:120]})")
    body = r.json()
    check(body["imported"] == 2 and body["skipped"] == 2, f"imported 2, skipped 2: {body['imported']}/{body['skipped']}")
    new_ids = body["ids"]
    with db.get_conn() as conn:
        for iid in new_ids:
            img = conn.execute("SELECT * FROM images WHERE id = ?", (iid,)).fetchone()
            recs = records(conn, iid)
            check(img["source"] == "generated", f"#{iid} source generated")
            check(len(recs) == 1 and recs[0]["source"] == "manual" and recs[0]["status"] == "success",
                  f"#{iid} one manual success record")
            g = recs[0]
            check(g["prompt"] == "" and g["model"] == "gemini-3-pro-image" and g["aspect_ratio"] == "1:1"
                  and g["resolution"] == "1K" and g["provider"] == "vertex", f"#{iid} composer defaults")
            at = datetime.fromisoformat(g["created_at"])
            check(abs((at - before).total_seconds()) < 60, f"#{iid} created_at is now")
            check(conn.execute("SELECT COUNT(*) c FROM generation_inputs WHERE generation_id = ?",
                               (g["id"],)).fetchone()["c"] == 0, f"#{iid} no inputs")
            check(conn.execute("SELECT 1 FROM image_tags WHERE image_id = ? AND tag_id = ?",
                               (iid, tag["id"])).fetchone() is not None, f"#{iid} tagged")
        check(records(conn, up["id"]) == [], "existing upload got no record")
        check(conn.execute("SELECT 1 FROM image_tags WHERE image_id = ?", (up["id"],)).fetchone() is None,
              "existing upload got no tag")
    imp = c.get("/api/images", params={"source": "imported"}).json()
    check({i["id"] for i in imp["images"]} == set(new_ids), "Library Imported filter lists them")

    # No tag → no tag.
    body = c.post("/api/images/import", files=files(4)).json()
    with db.get_conn() as conn:
        check(conn.execute("SELECT 1 FROM image_tags WHERE image_id = ?",
                           (body["ids"][0],)).fetchone() is None, "import without tag adds none")
    check(c.post("/api/images/import", files=files(5), data={"tagId": "99999"}).status_code == 404,
          "unknown tag 404")
    bad = c.post("/api/images/import", files=[("files", ("x.png", b"not an image", "image/png")), *files(11)]).json()
    check(bad["failed"] == 1 and bad["imported"] == 1, f"a bad file fails alone ({bad})")
    # Big id lists are chunked (> 500 ids, mostly missing).
    r = c.post("/api/images/convert", json={"imageIds": list(range(100000, 101200)), "to": "imported"}).json()
    check(r["skipped"]["missing"] == 1200, "1200 missing ids in one request")
    r = c.get("/api/images/records", params={"ids": ",".join(map(str, range(1, 1201)))})
    check(r.status_code == 200 and len(r.json()["items"]) == 1200, "records for 1200 ids")

    # In-app image: a vertex record.
    inapp = c.post("/api/images", files=files(6)).json()["images"][0]["id"]
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO generations (prompt, model, status, output_image_id, created_at, source, provider) "
            "VALUES ('x', 'gemini-3-pro-image', 'success', ?, ?, 'vertex', 'vertex')",
            (inapp, db.now_timestamp()),
        )
        conn.execute("UPDATE images SET source = 'generated' WHERE id = ?", (inapp,))
        conn.commit()
    # Orphan output: generated without any record.
    orphan = c.post("/api/images", files=files(7)).json()["images"][0]["id"]
    c.patch(f"/api/images/{orphan}", json={"source": "generated"})

    r = c.post("/api/images/convert", json={"imageIds": [up["id"], orphan, inapp, new_ids[0], 123456], "to": "imported"}).json()
    check(r["converted"] == 2, f"to imported converts upload + orphan ({r})")
    check(r["skipped"] == {"missing": 1, "has_records": 2, "in_app": 0, "no_records": 0}, f"to imported skips ({r['skipped']})")
    with db.get_conn() as conn:
        for iid in (up["id"], orphan):
            recs = records(conn, iid)
            check(len(recs) == 1 and recs[0]["source"] == "manual" and recs[0]["prompt"] == "", f"#{iid} bare record")

    # A rich manual record on a new upload, filed in a series with a pick.
    rich = c.post("/api/images", files=files(8)).json()["images"][0]["id"]
    inp_a = c.post("/api/images", files=files(9)).json()["images"][0]["id"]
    inp_b = c.post("/api/images", files=files(10)).json()["images"][0]["id"]
    series = c.post("/api/series", json={"name": "S", "kind": "series"}).json()
    gen = c.post("/api/generations/manual", json={
        "prompt": "a cat", "model": "gemini-2.5-flash-image", "aspectRatio": "16:9",
        "status": "success", "inputImageIds": [inp_b, inp_a], "outputImageId": rich,
        "createdAt": "2025-01-02T03:04:05+00:00", "seriesId": series["id"], "tagIds": [tag["id"]],
    }).json()
    c.put(f"/api/series/{series['id']}/marks/{rich}", json={"kind": "pick"})
    with db.get_conn() as conn:
        snap_before = records(conn, rich)
        check(conn.execute("SELECT kind FROM series_marks WHERE image_id = ?", (rich,)).fetchone() is not None,
              "pick set up")

    r = c.post("/api/images/convert", json={"imageIds": [rich, inapp, inp_a], "to": "upload"}).json()
    check(r["converted"] == 1 and r["skipped"]["in_app"] == 1 and r["skipped"]["no_records"] == 1,
          f"to upload: 1 converted, in-app + no-record skipped ({r['skipped']})")
    with db.get_conn() as conn:
        check(records(conn, rich) == [], "records deleted")
        check(conn.execute("SELECT source FROM images WHERE id = ?", (rich,)).fetchone()["source"] == "upload",
              "image is upload")
        check(conn.execute("SELECT 1 FROM series_marks WHERE image_id = ?", (rich,)).fetchone() is None,
              "mark cleaned up")
        check(len(records(conn, inapp)) == 1, "in-app record untouched")

    u = c.post("/api/images/convert/undo", json={"snapshots": r["snapshots"]}).json()
    check(u["restored"] == 1, "undo restored 1")
    with db.get_conn() as conn:
        after = records(conn, rich)
        check(after == snap_before, "record rebuilt identically (id, prompt, params, series, time)")
        ins = [x["image_id"] for x in conn.execute(
            "SELECT image_id FROM generation_inputs WHERE generation_id = ? ORDER BY position",
            (gen["id"],)).fetchall()]
        check(ins == [inp_b, inp_a], f"input order kept {ins}")
        check(conn.execute("SELECT kind FROM series_marks WHERE image_id = ?", (rich,)).fetchone()["kind"] == "pick",
              "pick restored")
        check(conn.execute("SELECT source FROM images WHERE id = ?", (rich,)).fetchone()["source"] == "generated",
              "image generated again")
        check(conn.execute("SELECT 1 FROM image_tags WHERE image_id = ? AND tag_id = ?",
                           (rich, tag["id"])).fetchone() is not None, "tag kept")

    kinds = {i["id"]: i for i in c.get("/api/images/records", params={"ids": f"{rich},{inapp},{inp_a}"}).json()["items"]}
    check(kinds[rich]["kind"] == "imported" and kinds[rich]["latest"] == gen["id"], "records: imported + latest")
    check(kinds[inapp]["kind"] == "app" and kinds[inp_a]["kind"] == "none" and kinds[inp_a]["latest"] is None,
          "records: app / none")

    # Bulk round trip: imported → upload for several at once.
    r = c.post("/api/images/convert", json={"imageIds": new_ids + [orphan], "to": "upload"}).json()
    check(r["converted"] == 3 and len(r["snapshots"]) == 3, "bulk to upload")
    imp = c.get("/api/images", params={"source": "imported"}).json()["images"]
    check(not ({i["id"] for i in imp} & set(new_ids + [orphan])), "gone from Imported")

    # ---------- batch edit of records (newest record per image) ----------
    a = c.post("/api/images", files=files(20)).json()["images"][0]["id"]
    b = c.post("/api/images", files=files(21)).json()["images"][0]["id"]
    bare = c.post("/api/images", files=files(22)).json()["images"][0]["id"]
    i1 = c.post("/api/images", files=files(23)).json()["images"][0]["id"]
    i2 = c.post("/api/images", files=files(24)).json()["images"][0]["id"]
    i3 = c.post("/api/images", files=files(25)).json()["images"][0]["id"]
    s2 = c.post("/api/series", json={"name": "S2", "kind": "series"}).json()

    def manual(out, prompt, inputs, at):
        return c.post("/api/generations/manual", json={
            "prompt": prompt, "model": "gemini-3-pro-image", "aspectRatio": "1:1", "status": "success",
            "inputImageIds": inputs, "outputImageId": out, "createdAt": at}).json()["id"]

    old_a = manual(a, "old a", [], "2024-01-01T00:00:00+00:00")
    new_a = manual(a, "new a", [i1], "2025-01-01T00:00:00+00:00")
    gen_b = manual(b, "b", [], "2025-02-01T00:00:00+00:00")
    summ = c.post("/api/generations/batch-summary", json={"imageIds": [a, b, bare]}).json()
    check(summ["records"] == 2 and summ["noRecord"] == 1, f"summary counts {summ['records']}/{summ['noRecord']}")
    check(summ["fields"]["model"] == {"mixed": False, "value": "gemini-3-pro-image"}, "summary shared model")
    check(summ["fields"]["prompt"]["mixed"] and summ["fields"]["inputIds"]["mixed"], "summary mixed prompt/inputs")

    r = c.post("/api/generations/batch-edit", json={
        "imageIds": [a, b, bare], "prompt": {"mode": "append", "text": "sunset"},
        "aspectRatio": "16:9", "inputs": {"mode": "append", "imageIds": [i2, i1]},
        "seriesId": s2["id"]}).json()
    check(r["updated"] == 2 and r["skipped"] == 1 and r["series"] == [s2["id"]], f"batch edit result {r}")
    with db.get_conn() as conn:
        g = {row["id"]: dict(row) for row in conn.execute(
            "SELECT * FROM generations WHERE id IN (?, ?, ?)", (old_a, new_a, gen_b)).fetchall()}
        inp = lambda gid: [x["image_id"] for x in conn.execute(
            "SELECT image_id FROM generation_inputs WHERE generation_id = ? ORDER BY position", (gid,)).fetchall()]
        check(g[new_a]["prompt"] == "new a sunset" and g[gen_b]["prompt"] == "b sunset", "prompt appended")
        check(g[old_a]["prompt"] == "old a" and g[old_a]["aspect_ratio"] == "1:1", "older record untouched")
        check(g[new_a]["aspect_ratio"] == "16:9" and g[new_a]["model"] == "gemini-3-pro-image", "only sent fields change")
        check(inp(new_a) == [i1, i2] and inp(gen_b) == [i2, i1], f"inputs appended {inp(new_a)} {inp(gen_b)}")
        check(g[new_a]["series_id"] == s2["id"] and g[new_a]["series_pos"] is not None, "filed with a position")
        check(g[old_a]["series_id"] is None, "older record not filed")

    r = c.post("/api/generations/batch-edit", json={
        "imageIds": [a, b], "prompt": {"mode": "replace", "text": "same"},
        "inputs": {"mode": "replace", "imageIds": [i3, i1]}, "status": "error", "seriesId": None}).json()
    check(r["series"] == [s2["id"]], "unfiling reports the old series")
    with db.get_conn() as conn:
        rows = [dict(x) for x in conn.execute(
            "SELECT * FROM generations WHERE id IN (?, ?)", (new_a, gen_b)).fetchall()]
        check(all(x["prompt"] == "same" and x["status"] == "error" and x["series_id"] is None
                  and x["series_pos"] is None for x in rows), "replace prompt, status, unfile")
        for gid in (new_a, gen_b):
            check([x["image_id"] for x in conn.execute(
                "SELECT image_id FROM generation_inputs WHERE generation_id = ? ORDER BY position",
                (gid,)).fetchall()] == [i3, i1], f"inputs replaced on {gid}")
    check(c.post("/api/generations/batch-edit", json={"imageIds": [a], "status": "bogus"}).status_code == 400,
          "bad status 400")

print()
if failures:
    print(f"IMPORTED CHECK FAIL ({len(failures)})")
    sys.exit(1)
print("IMPORTED CHECK PASS")
