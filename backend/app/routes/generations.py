"""Generation history with lineage (input images + output image)."""

from fastapi import APIRouter, HTTPException, Query

from .. import imported, providers, series_marks, series_order, storage, tagging
from ..db import GENERATION_SORT_AT, canonical_timestamp, get_conn, now_timestamp
from ..models import BatchImages, BatchRecordEdit, ManualGenerationRequest, MarkerPatch
from ..timeline import MAX_IDS_LIMIT, query_timeline

router = APIRouter(prefix="/api/generations", tags=["generations"])

_STATUSES = {"success", "blocked", "error"}
_SOURCES = {"vertex", "manual"}
_MARKER_COLORS = {"red", "orange", "yellow", "green", "blue", "purple", "pink"}
# The unary + keeps SQLite from driving this filter through
# idx_generations_output_image_id (one probe per live image, then a sort of
# every match); History reads newest first along idx_generations_sort instead
# and stops after the page, checking each row against the live-image list.
_LIVE_OUTPUT_CLAUSE = (
    "+output_image_id IN (SELECT id FROM images WHERE deleted_at IS NULL)"
)
# History filter by outcome. "error" also covers cancelled requests, which the
# UI shows as failures too; "running" placeholders match no outcome filter.
_RESULT_FILTERS = {
    "success": ("success",),
    "blocked": ("blocked",),
    "error": ("error", "aborted"),
}
# Newest first by when the generation happened. Manual records may carry a
# past `created_at` with a larger id, so id only breaks ties. created_at is
# stored as canonical UTC ISO text (db.canonical_timestamp), so text order is
# time order; unparsable values and NULLs sort last (db.GENERATION_SORT_AT).
_SORT_AT = GENERATION_SORT_AT
_ORDER = f"{_SORT_AT} DESC, id DESC"


def _generations_where(
    *,
    tag: int | None,
    q: str | None,
    starred: bool | None,
    kind: str | None,
    status: str | None,
    model: str | None,
    provider: str | None,
    with_output: bool,
    series: str | None,
) -> tuple[list[str], list[object]]:
    """Filters shared by History's list, timeline and ids endpoints.

    Legacy notes stay hidden everywhere. Every filter here must be applied by
    all three callers, or an offset from one endpoint points at another row.
    """
    clauses: list[str] = ["status != 'note'"]
    params: list[object] = []
    if tag is not None:
        clauses.append(
            "output_image_id IN "
            "(SELECT image_id FROM image_tags WHERE tag_id = ?)"
        )
        params.append(tag)
    if starred:
        clauses.append(
            "output_image_id IN "
            "(SELECT id FROM images WHERE starred = 1 AND deleted_at IS NULL)"
        )
    if kind == "vertex":
        clauses.append("source = ?")
        params.append("vertex")
    elif kind == "manual":
        clauses.append("source = ? AND status != ?")
        params.extend(["manual", "note"])
    if q and q.strip():
        clauses.append("prompt LIKE ?")
        params.append(f"%{q.strip()}%")
    if status:
        if status not in _RESULT_FILTERS:
            raise HTTPException(status_code=400, detail=f"Invalid status: {status}")
        wanted = _RESULT_FILTERS[status]
        clauses.append(f"status IN ({','.join('?' * len(wanted))})")
        params.extend(wanted)
    if model:
        # Old rows may still carry a preview id that maps to this model.
        wanted = providers.normalize_model(model)
        aliases = [wanted, *(a for a, m in providers.MODEL_ALIASES.items() if m == wanted)]
        clauses.append(f"model IN ({','.join('?' * len(aliases))})")
        params.extend(aliases)
    if provider:
        clauses.append("provider = ?")
        params.append(provider)
    if series:
        # "none" = not in any series; otherwise one series id.
        if series == "none":
            clauses.append("series_id IS NULL")
        else:
            try:
                clauses.append("series_id = ?")
                params.append(int(series))
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Invalid series: {series}")
    if with_output:
        # Only retain records with a live output image. This deliberately
        # excludes running, blocked, cancelled, failed, and deleted-output
        # records while remaining compatible with all other filters.
        clauses.append(_LIVE_OUTPUT_CLAUSE)
    return clauses, params


def _where_sql(clauses: list[str]) -> str:
    return f"WHERE {' AND '.join(clauses)}" if clauses else ""


def _now() -> str:
    return now_timestamp()


def _inputs_for(conn, gen_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT i.* FROM generation_inputs gi
           JOIN images i ON i.id = gi.image_id
           WHERE gi.generation_id = ?
           ORDER BY gi.position""",
        (gen_id,),
    ).fetchall()
    return storage.public_images(
        tagging.attach_tags(conn, [dict(r) for r in rows])
    )


def _hydrate(conn, gens: list[dict]) -> list[dict]:
    """Attach `inputs` + `outputImage` to a page of generations with a fixed
    number of queries (inputs, outputs, tags) instead of 3+ per row."""
    if not gens:
        return gens
    gen_ids = [g["id"] for g in gens]
    ph = ",".join("?" * len(gen_ids))
    input_rows = conn.execute(
        f"""SELECT gi.generation_id AS gen_id, i.* FROM generation_inputs gi
            JOIN images i ON i.id = gi.image_id
            WHERE gi.generation_id IN ({ph})
            ORDER BY gi.generation_id, gi.position""",
        gen_ids,
    ).fetchall()
    inputs_by_gen: dict[int, list[dict]] = {}
    all_images: list[dict] = []
    for r in input_rows:
        d = dict(r)
        gen_id = d.pop("gen_id")
        inputs_by_gen.setdefault(gen_id, []).append(d)
        all_images.append(d)

    output_ids = [g["output_image_id"] for g in gens if g["output_image_id"]]
    outputs: dict[int, dict] = {}
    if output_ids:
        ph = ",".join("?" * len(output_ids))
        outputs = {
            r["id"]: dict(r)
            for r in conn.execute(
                f"SELECT * FROM images WHERE id IN ({ph})", output_ids
            ).fetchall()
        }
    all_images.extend(outputs.values())

    tagging.attach_tags(conn, all_images)
    for g in gens:
        g["inputs"] = storage.public_images(inputs_by_gen.get(g["id"], []))
        output = outputs.get(g["output_image_id"])
        g["outputImage"] = storage.public_image(output) if output else None
    return gens


def _output_for(conn, output_image_id) -> dict | None:
    if not output_image_id:
        return None
    row = conn.execute(
        "SELECT * FROM images WHERE id = ?", (output_image_id,)
    ).fetchone()
    if not row:
        return None
    return storage.public_image(tagging.attach_tags(conn, [dict(row)])[0])


def _validate_manual_body(body: ManualGenerationRequest) -> None:
    if body.status not in _STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status: {body.status}")
    if body.source not in _SOURCES:
        raise HTTPException(status_code=400, detail=f"Invalid source: {body.source}")
    # History may belong to a provider that is off or not set up.
    if providers.get(body.provider) is None:
        raise HTTPException(status_code=400, detail=f"Unknown provider: {body.provider}")
    if body.status == "success" and not body.outputImageId:
        # A success without an output renders as "deleted" in History.
        raise HTTPException(
            status_code=400, detail="A successful record needs an output image."
        )
    if body.createdAt:
        try:
            body.createdAt = canonical_timestamp(body.createdAt)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid createdAt: {body.createdAt}")


def _resolved_source(body: ManualGenerationRequest) -> str:
    return body.source


def _check_images_exist(conn, body: ManualGenerationRequest) -> None:
    from .series import require_leaf  # late import: series imports this module

    require_leaf(conn, body.seriesId)
    for img_id in [*body.inputImageIds, *([body.outputImageId] if body.outputImageId else [])]:
        if not storage.get_image(conn, img_id):
            raise HTTPException(status_code=404, detail=f"Image {img_id} does not exist.")


def _mark_output_generated(conn, output_image_id) -> None:
    # The output of a generation is a generated image — flip an uploaded image's
    # source so it's classified like a real Vertex result (it was uploaded with
    # source='upload' when logging the record manually).
    if output_image_id:
        conn.execute(
            "UPDATE images SET source = 'generated' WHERE id = ?", (output_image_id,)
        )


@router.post("/manual")
def create_manual_generation(body: ManualGenerationRequest):
    """Record a generation that happened elsewhere (no provider call) so it shows
    up in History alongside real generations."""
    _validate_manual_body(body)
    created_at = body.createdAt or _now()

    with get_conn() as conn:
        _check_images_exist(conn, body)

        cur = conn.execute(
            """INSERT INTO generations
               (prompt, model, aspect_ratio, resolution, status, error_message,
                raw_finish, output_image_id, created_at, source, provider, series_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (body.prompt, body.model, body.aspectRatio, body.resolution,
             body.status, body.errorMessage, None, body.outputImageId, created_at,
             _resolved_source(body), body.provider, body.seriesId),
        )
        gen_id = cur.lastrowid
        _mark_output_generated(conn, body.outputImageId)
        for pos, img_id in enumerate(body.inputImageIds):
            conn.execute(
                "INSERT INTO generation_inputs (generation_id, image_id, position) "
                "VALUES (?, ?, ?)",
                (gen_id, img_id, pos),
            )
        if body.tagIds:
            targets = [*body.inputImageIds, *([body.outputImageId] if body.outputImageId else [])]
            tagging.apply_tags(conn, targets, body.tagIds)
        conn.commit()

        row = conn.execute("SELECT * FROM generations WHERE id = ?", (gen_id,)).fetchone()
        g = dict(row)
        g["inputs"] = _inputs_for(conn, gen_id)
        g["outputImage"] = _output_for(conn, g["output_image_id"])
    return g


_BATCH_COLUMNS = {
    "model": "model",
    "aspectRatio": "aspect_ratio",
    "resolution": "resolution",
    "provider": "provider",
    "status": "status",
}


def _latest_gen_ids(conn, image_ids: list[int]) -> tuple[list[int], int]:
    """Newest record per image (as Edit record picks it) and how many of
    the images have none."""
    ids = list(dict.fromkeys(image_ids))
    latest = imported.latest_records(conn, ids, _SORT_AT)
    gen_ids = list(dict.fromkeys(latest[i] for i in ids if i in latest))
    return gen_ids, sum(1 for i in ids if i not in latest)


@router.post("/batch-summary")
def batch_summary(body: BatchImages):
    """What a batch edit of these images would touch: the newest record per
    image, how many images have none, and per field either the one shared
    value or ``mixed``."""
    with get_conn() as conn:
        gen_ids, no_record = _latest_gen_ids(conn, body.imageIds)
        rows: list[dict] = []
        inputs: dict[int, list[int]] = {}
        for part in imported.chunks(gen_ids):
            ph = ",".join("?" * len(part))
            rows.extend(dict(r) for r in conn.execute(
                f"""SELECT id, prompt, model, aspect_ratio, resolution, provider,
                           status, series_id FROM generations WHERE id IN ({ph})""",
                part,
            ).fetchall())
            for r in conn.execute(
                f"""SELECT generation_id, image_id FROM generation_inputs
                    WHERE generation_id IN ({ph}) ORDER BY generation_id, position""",
                part,
            ).fetchall():
                inputs.setdefault(r["generation_id"], []).append(r["image_id"])
    fields = {
        "prompt": "prompt", "model": "model", "aspectRatio": "aspect_ratio",
        "resolution": "resolution", "provider": "provider", "status": "status",
        "seriesId": "series_id",
    }
    common: dict[str, dict] = {}
    for key, col in fields.items():
        values = {r[col] for r in rows}
        common[key] = (
            {"mixed": False, "value": next(iter(values))}
            if len(values) == 1 else {"mixed": len(values) > 1, "value": None}
        )
    input_sets = {tuple(inputs.get(r["id"], [])) for r in rows}
    common["inputIds"] = (
        {"mixed": False, "value": list(next(iter(input_sets)))}
        if len(input_sets) == 1 else {"mixed": len(input_sets) > 1, "value": []}
    )
    return {"records": len(rows), "noRecord": no_record, "fields": common}


@router.post("/batch-edit")
def batch_edit(body: BatchRecordEdit):
    """Edit the newest record of every image in one transaction; only the
    fields present in the body change. Images without a record are skipped.
    Returns the touched series so the client reloads only those."""
    from .series import _assign, require_leaf  # late import: series imports this module

    sets = {k: getattr(body, k) for k in _BATCH_COLUMNS if getattr(body, k) is not None}
    if "status" in sets and sets["status"] not in _STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status: {sets['status']}")
    if "provider" in sets and providers.get(sets["provider"]) is None:
        raise HTTPException(status_code=400, detail=f"Unknown provider: {sets['provider']}")
    series_set = "seriesId" in body.model_fields_set
    with get_conn() as conn:
        if series_set and body.seriesId is not None:
            require_leaf(conn, body.seriesId)
        if body.inputs:
            missing = [i for i in body.inputs.imageIds if not storage.get_image(conn, i)]
            if missing:
                raise HTTPException(status_code=404, detail=f"Image {missing[0]} does not exist.")
        gen_ids, skipped = _latest_gen_ids(conn, body.imageIds)
        touched: set[int] = set()
        for part in imported.chunks(gen_ids):
            ph = ",".join("?" * len(part))
            touched.update(
                r["series_id"] for r in conn.execute(
                    f"SELECT DISTINCT series_id FROM generations "
                    f"WHERE id IN ({ph}) AND series_id IS NOT NULL",
                    part,
                ).fetchall()
            )
            if sets:
                cols = ", ".join(f"{_BATCH_COLUMNS[k]} = ?" for k in sets)
                conn.execute(
                    f"UPDATE generations SET {cols} WHERE id IN ({ph})",
                    (*sets.values(), *part),
                )
            if body.prompt is not None:
                if body.prompt.mode == "replace":
                    conn.execute(
                        f"UPDATE generations SET prompt = ? WHERE id IN ({ph})",
                        (body.prompt.text, *part),
                    )
                elif body.prompt.text:
                    # Append; a space joins it to a prompt that doesn't end in one.
                    conn.execute(
                        f"""UPDATE generations SET prompt = CASE
                                WHEN prompt IS NULL OR prompt = '' THEN ?
                                WHEN substr(prompt, -1) IN (' ', char(10)) THEN prompt || ?
                                ELSE prompt || ' ' || ? END
                            WHERE id IN ({ph})""",
                        (body.prompt.text, body.prompt.text, body.prompt.text, *part),
                    )
            if body.inputs is not None:
                new_inputs = list(dict.fromkeys(body.inputs.imageIds))
                if body.inputs.mode == "replace":
                    conn.execute(
                        f"DELETE FROM generation_inputs WHERE generation_id IN ({ph})", part
                    )
                    conn.executemany(
                        "INSERT INTO generation_inputs (generation_id, image_id, position) "
                        "VALUES (?, ?, ?)",
                        [(g, img, pos) for g in part for pos, img in enumerate(new_inputs)],
                    )
                else:
                    ends = {
                        r["generation_id"]: r["n"]
                        for r in conn.execute(
                            f"""SELECT generation_id, MAX(position) + 1 AS n
                                FROM generation_inputs WHERE generation_id IN ({ph})
                                GROUP BY generation_id""",
                            part,
                        ).fetchall()
                    }
                    rows = []
                    for g in part:
                        pos = ends.get(g) or 0
                        for img in new_inputs:
                            rows.append((g, img, pos))
                            pos += 1
                    # An image already among a record's inputs stays where it is.
                    conn.executemany(
                        "INSERT OR IGNORE INTO generation_inputs "
                        "(generation_id, image_id, position) VALUES (?, ?, ?)",
                        rows,
                    )
            if series_set:
                _assign(conn, body.seriesId, part, [])
        if series_set and body.seriesId is not None:
            touched.add(body.seriesId)
        conn.commit()
    return {"updated": len(gen_ids), "skipped": skipped, "series": sorted(touched)}


@router.patch("/{gen_id}")
def update_generation(gen_id: int, body: ManualGenerationRequest):
    """Edit any history record's fields (prompt, images, model, params,
    status/source, timestamp) in place — works for both manual and
    real-Vertex records. `raw_finish` (the original Vertex finish reason, if
    any) is left untouched."""
    _validate_manual_body(body)

    with get_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM generations WHERE id = ?", (gen_id,)
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Generation not found")

        _check_images_exist(conn, body)
        created_at = body.createdAt or existing["created_at"]
        old_output = (existing["series_id"], existing["output_image_id"])

        conn.execute(
            """UPDATE generations
               SET prompt = ?, model = ?, aspect_ratio = ?, resolution = ?,
                   status = ?, error_message = ?, output_image_id = ?, created_at = ?,
                   source = ?, provider = ?
               WHERE id = ?""",
            (body.prompt, body.model, body.aspectRatio, body.resolution,
             body.status, body.errorMessage, body.outputImageId, created_at,
             _resolved_source(body), body.provider, gen_id),
        )
        if "seriesId" in body.model_fields_set:
            conn.execute(
                "UPDATE generations SET series_id = ? WHERE id = ?", (body.seriesId, gen_id)
            )
        series_marks.cleanup_detached_outputs(conn, [old_output])
        _mark_output_generated(conn, body.outputImageId)
        conn.execute("DELETE FROM generation_inputs WHERE generation_id = ?", (gen_id,))
        for pos, img_id in enumerate(body.inputImageIds):
            conn.execute(
                "INSERT INTO generation_inputs (generation_id, image_id, position) "
                "VALUES (?, ?, ?)",
                (gen_id, img_id, pos),
            )
        if body.tagIds:
            targets = [*body.inputImageIds, *([body.outputImageId] if body.outputImageId else [])]
            tagging.apply_tags(conn, targets, body.tagIds)
        conn.commit()

        row = conn.execute("SELECT * FROM generations WHERE id = ?", (gen_id,)).fetchone()
        g = dict(row)
        g["inputs"] = _inputs_for(conn, gen_id)
        g["outputImage"] = _output_for(conn, g["output_image_id"])
    return g


@router.get("")
def list_generations(
    limit: int = Query(40, ge=1, le=200),
    offset: int = Query(0, ge=0),
    tag: int | None = None,
    q: str | None = None,
    starred: bool | None = None,
    kind: str | None = None,
    status: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    with_output: bool = False,
    unique_outputs: bool = False,
    series: str | None = None,
):
    base_clauses, base_params = _generations_where(
        tag=tag,
        q=q,
        starred=starred,
        kind=kind,
        status=status,
        model=model,
        provider=provider,
        with_output=False,
        series=series,
    )
    clauses, params = _generations_where(
        tag=tag,
        q=q,
        starred=starred,
        kind=kind,
        status=status,
        model=model,
        provider=provider,
        with_output=with_output or unique_outputs,
        series=series,
    )
    where = _where_sql(clauses)
    base_where = _where_sql(base_clauses)
    output_where = _where_sql([*base_clauses, _LIVE_OUTPUT_CLAUSE])
    # The viewer navigates images, not generation records. Several records may
    # deliberately point at one output image (manual reuse or SHA-256 dedup),
    # so each live output takes the place of the newest matching generation
    # that uses it (newest in the same created_at/id order as the list).
    # Walking the matching records in that order, an output's viewer index is
    # the number of distinct outputs seen before its first record. Both modes
    # below walk only as far as the page needs, newest first along
    # idx_generations_sort, instead of ranking every output in the library.
    with get_conn() as conn:
        output_total = conn.execute(
            f"SELECT COUNT(DISTINCT output_image_id) c FROM generations {output_where}",
            params,
        ).fetchone()["c"]
        if unique_outputs:
            # One row per live output, at its newest record; generation_offset
            # is that record's place among all records matching the filters.
            walk = conn.execute(
                f"SELECT id, output_image_id, {_LIVE_OUTPUT_CLAUSE} AS live "
                f"FROM generations {base_where} ORDER BY {_ORDER}",
                params,
            )
            seen: set[int] = set()
            picked: list[tuple[int, int, int]] = []
            for generation_offset, row in enumerate(walk):
                if not row["live"] or row["output_image_id"] in seen:
                    continue
                seen.add(row["output_image_id"])
                if len(seen) > offset:
                    picked.append((row["id"], generation_offset, len(seen) - 1))
                    if len(picked) == limit:
                        break
            walk.close()
            by_id: dict[int, dict] = {}
            if picked:
                ph = ",".join("?" * len(picked))
                by_id = {
                    r["id"]: dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM generations WHERE id IN ({ph})",
                        [gen_id for gen_id, _, _ in picked],
                    ).fetchall()
                }
            rows = []
            for gen_id, generation_offset, output_index in picked:
                g = by_id[gen_id]
                g["generation_offset"] = generation_offset
                g["output_index"] = output_index
                rows.append(g)
            total = output_total
            output_offset = offset
            out = _hydrate(conn, rows)
        else:
            gens = conn.execute(
                f"SELECT *, {_SORT_AT} AS sort_at FROM generations {where} "
                f"ORDER BY {_ORDER} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            total = conn.execute(
                f"SELECT COUNT(*) c FROM generations {where}", params
            ).fetchone()["c"]
            output_offset = 0
            output_indexes: dict[int, int] = {}
            if gens:
                # output_offset counts the outputs used above this page (their
                # newest record sorts before the page's first row). A live
                # output on the page has its newest record no later than that
                # row, so the walk can stop after the page's last row.
                first = (gens[0]["sort_at"], gens[0]["id"])
                last = (gens[-1]["sort_at"], gens[-1]["id"])
                wanted = {g["output_image_id"] for g in gens if g["output_image_id"]}
                walk = conn.execute(
                    f"SELECT id, {_SORT_AT} AS sort_at, output_image_id "
                    f"FROM generations {output_where} ORDER BY {_ORDER}",
                    params,
                )
                seen = set()
                above_page = None
                for row in walk:
                    key = (row["sort_at"], row["id"])
                    if above_page is None and key <= first:
                        above_page = len(seen)
                    if key < last:
                        break
                    output_id = row["output_image_id"]
                    if output_id not in seen:
                        if output_id in wanted:
                            output_indexes[output_id] = len(seen)
                        seen.add(output_id)
                walk.close()
                output_offset = len(seen) if above_page is None else above_page
            out = _hydrate(conn, [
                {k: g[k] for k in g.keys() if k != "sort_at"} for g in gens
            ])
            for i, g in enumerate(out):
                g["generation_offset"] = offset + i
                if g["output_image_id"]:
                    g["output_index"] = output_indexes.get(g["output_image_id"])
    return {
        "generations": out,
        "total": total,
        "output_total": output_total,
        "output_offset": output_offset,
    }


@router.get("/timeline")
def generations_timeline(
    tag: int | None = None,
    q: str | None = None,
    starred: bool | None = None,
    kind: str | None = None,
    status: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    with_output: bool = False,
    series: str | None = None,
    tz: int = Query(0, ge=-1440, le=1440),
):
    clauses, params = _generations_where(
        tag=tag,
        q=q,
        starred=starred,
        kind=kind,
        status=status,
        model=model,
        provider=provider,
        with_output=with_output,
        series=series,
    )
    return query_timeline(
        source="generations",
        where=_where_sql(clauses),
        params=params,
        order=_ORDER,
        date_expr=f"date({_SORT_AT}, ?)",
        tz=tz,
    )


@router.get("/ids")
def list_generation_ids(
    offset: int = Query(0, ge=0),
    limit: int = Query(MAX_IDS_LIMIT, ge=1, le=MAX_IDS_LIMIT),
    tag: int | None = None,
    q: str | None = None,
    starred: bool | None = None,
    kind: str | None = None,
    status: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    with_output: bool = False,
    series: str | None = None,
):
    """Ids only, same filters and order as the History list."""
    clauses, params = _generations_where(
        tag=tag,
        q=q,
        starred=starred,
        kind=kind,
        status=status,
        model=model,
        provider=provider,
        with_output=with_output,
        series=series,
    )
    where = _where_sql(clauses)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id FROM generations {where} ORDER BY {_ORDER} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) c FROM generations {where}", params
        ).fetchone()["c"]
    return {"ids": [row["id"] for row in rows], "total": total}


# --- Series context (series-v2 B1a) -------------------------------------------
# Read-only helpers for the series badge, info card and Viewer. Membership is
# derived: an image belongs to every series whose records use it, as the output
# or as an input. A record's position (#N) and version (vK) come from
# `series_order.series_info` (custom order, B2; cached until the next write).

_MAX_CONTEXT_IDS = 500


def _parse_ids(raw: str) -> list[int]:
    try:
        ids = [int(x) for x in raw.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid ids")
    return list(dict.fromkeys(i for i in ids if i > 0))[:_MAX_CONTEXT_IDS]


def _series_positions(conn, gen_ids: list[int]) -> dict[int, dict]:
    """`{generation_id: {series_id, seq, total}}` for records filed in a series.

    #N is 1-based over every attempt in the series (notes excluded), the same
    numbering as the series timeline. Records outside a series are omitted.
    """
    if not gen_ids:
        return {}
    ph = ",".join("?" * len(gen_ids))
    rows = conn.execute(
        f"""SELECT id, series_id, output_image_id FROM generations
            WHERE id IN ({ph}) AND series_id IS NOT NULL AND status != 'note'""",
        gen_ids,
    ).fetchall()
    out = {}
    for r in rows:
        info = series_order.series_info(conn, r["series_id"])
        if r["id"] not in info.seq:
            # Filed by a write that committed after the cached copy was read.
            info = series_order.series_info(conn, r["series_id"], cached=False)
            if r["id"] not in info.seq:
                continue
        out[r["id"]] = {
            "series_id": r["series_id"],
            "output_image_id": r["output_image_id"],
            "seq": info.seq[r["id"]],
            "total": len(info.rows),
        }
    return out


def _image_uses(conn, image_ids: list[int], *, series_only: bool) -> list[dict]:
    """Every record that uses one of these images, newest first (History order).

    A record that uses the same image as output and input appears once, as the
    output.
    """
    if not image_ids:
        return []
    ph = ",".join("?" * len(image_ids))
    series_sql = "AND g.series_id IS NOT NULL" if series_only else ""
    rows = conn.execute(
        f"""SELECT * FROM (
                SELECT g.*, g.output_image_id AS image_ref, 'output' AS role
                FROM generations g
                WHERE g.output_image_id IN ({ph}) AND g.status != 'note' {series_sql}
                UNION ALL
                SELECT g.*, gi.image_id AS image_ref, 'input' AS role
                FROM generation_inputs gi JOIN generations g ON g.id = gi.generation_id
                WHERE gi.image_id IN ({ph}) AND g.status != 'note' {series_sql}
                  AND (g.output_image_id IS NULL OR g.output_image_id != gi.image_id)
            )
            ORDER BY {_ORDER}, role DESC""",
        (*image_ids, *image_ids),
    ).fetchall()
    seen: set[tuple[int, int]] = set()
    out = []
    for r in rows:
        key = (r["image_ref"], r["id"])
        if key in seen:  # the same image used twice as an input
            continue
        seen.add(key)
        out.append(dict(r))
    return out


@router.get("/series-position")
def series_position(ids: str = Query("")):
    """#N and vK of each record inside its series (vK = its version in the
    Changes view, see ``GET /api/series/{id}/versions``)."""
    gen_ids = _parse_ids(ids)
    with get_conn() as conn:
        pos = _series_positions(conn, gen_ids)
        versions = series_order.version_numbers(conn, [p["series_id"] for p in pos.values()])
        output_ids = [p["output_image_id"] for p in pos.values() if p["output_image_id"]]
        marks = (
            {
                (r["series_id"], r["image_id"]): r["kind"]
                for r in conn.execute(
                    "SELECT series_id, image_id, kind FROM series_marks "
                    f"WHERE image_id IN ({','.join('?' * len(output_ids))})",
                    output_ids,
                ).fetchall()
            }
            if output_ids
            else {}
        )
    return {
        "items": [
            {
                "generationId": gid,
                "seriesId": pos[gid]["series_id"] if gid in pos else None,
                "seq": pos[gid]["seq"] if gid in pos else None,
                "total": pos[gid]["total"] if gid in pos else None,
                "version": versions.get(gid),
                "mark": (
                    marks.get((pos[gid]["series_id"], pos[gid]["output_image_id"]))
                    if gid in pos and pos[gid]["output_image_id"]
                    else None
                ),
            }
            for gid in gen_ids
        ]
    }


@router.get("/image-series")
def image_series(ids: str = Query("")):
    """The series each image belongs to, most recently used first.

    One entry per series. ``role`` is ``output`` when a record of that series
    produced the image (``generationId``/``seq`` then point at the newest such
    record), otherwise ``input`` (the newest record that used it as an input).
    The first entry is the primary series: the series of the newest record that
    uses the image at all.
    """
    image_ids = _parse_ids(ids)
    with get_conn() as conn:
        uses = _image_uses(conn, image_ids, series_only=True)
        pos = _series_positions(conn, list({u["id"] for u in uses}))
        versions = series_order.version_numbers(conn, [p["series_id"] for p in pos.values()])
        marks = (
            {
                (r["series_id"], r["image_id"]): r["kind"]
                for r in conn.execute(
                    "SELECT series_id, image_id, kind FROM series_marks "
                    f"WHERE image_id IN ({','.join('?' * len(image_ids))})",
                    image_ids,
                ).fetchall()
            }
            if image_ids
            else {}
        )
    per_image: dict[int, dict[int, dict]] = {i: {} for i in image_ids}
    for u in uses:
        entries = per_image[u["image_ref"]]
        sid = u["series_id"]
        entry = entries.get(sid)
        if entry is None:
            entries[sid] = {
                "seriesId": sid,
                "generationId": u["id"],
                "role": u["role"],
                "seq": pos.get(u["id"], {}).get("seq"),
                "total": pos.get(u["id"], {}).get("total"),
                "version": versions.get(u["id"]),
            }
        elif entry["role"] == "input" and u["role"] == "output":
            # Keep the series' place (most recent use) but prefer the output.
            entry.update(
                generationId=u["id"], role="output", seq=pos.get(u["id"], {}).get("seq"),
                version=versions.get(u["id"]),
            )
    return {
        "items": [
            {
                "imageId": i,
                "series": [
                    {**entry, "mark": marks.get((entry["seriesId"], i))}
                    for entry in per_image[i].values()
                ],
            }
            for i in image_ids
        ]
    }


@router.get("/by-image/{image_id}")
def generations_by_image(image_id: int):
    """Every record that uses this image, as output or input, newest first.

    Rows carry ``role`` ('output' | 'input') and ``series_id``; prompts and
    lineage are not hydrated (use ``/{id}`` for one record).
    """
    with get_conn() as conn:
        uses = _image_uses(conn, [image_id], series_only=False)
        pos = _series_positions(conn, [u["id"] for u in uses if u["series_id"]])
    out = []
    for u in uses:
        u.pop("image_ref", None)
        p = pos.get(u["id"])
        u["seq"] = p["seq"] if p else None
        out.append(u)
    return {"generations": out}


@router.get("/by-output/{image_id}")
def generation_by_output(image_id: int):
    """The most recent generation that produced this output image, or null.
    Lets the image lightbox surface the prompt behind a generated image."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM generations WHERE output_image_id = ? AND status != 'note' "
            f"ORDER BY {_ORDER} LIMIT 1",
            (image_id,),
        ).fetchone()
        if not row:
            return None
        g = dict(row)
        g["inputs"] = _inputs_for(conn, g["id"])
        g["outputImage"] = _output_for(conn, g["output_image_id"])
    return g


@router.patch("/by-client/{client_task_id}/marker")
def update_generation_marker(client_task_id: str, body: MarkerPatch):
    if body.markerColor is not None and body.markerColor not in _MARKER_COLORS:
        raise HTTPException(status_code=400, detail="Invalid marker color")
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM generations WHERE client_task_id = ?", (client_task_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Generation not found")
        conn.execute(
            "UPDATE generations SET marker_color = ? WHERE id = ?",
            (body.markerColor, row["id"]),
        )
    return {"updated": row["id"], "markerColor": body.markerColor}


@router.get("/{gen_id}")
def get_generation(gen_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM generations WHERE id = ?", (gen_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Generation not found")
        g = dict(row)
        g["inputs"] = _inputs_for(conn, gen_id)
        g["outputImage"] = _output_for(conn, g["output_image_id"])
    return g
