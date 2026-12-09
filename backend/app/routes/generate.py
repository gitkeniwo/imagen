"""Generation entry point: assemble inputs, call a provider, persist lineage."""
import asyncio
import json
import logging
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .. import provider_config, providers, remote, storage, tagging
from ..db import SERIES_POS_STEP, get_conn, now_timestamp
from ..models import GenerateRequest
from ..remote_gate import is_lan
from .series import require_leaf

router = APIRouter(prefix="/api", tags=["generate"])
logger = logging.getLogger("imagen.generate")
_MARKER_COLORS = {"red", "orange", "yellow", "green", "blue", "purple", "pink"}

# WebKit drops idle HTTP responses at ~61 s (stage-0 spike), and a real Vertex
# call can stay silent for minutes, so /api/generate streams a keep-alive space
# before the result. Whitespace is valid leading JSON, so `res.json()` in the
# frontend needs no change.
KEEPALIVE_INTERVAL_S = 15.0

# Strong references to the detached generation tasks. Starlette cancels the
# response generator when the client disconnects, so the work must live in its
# own task; without this set the event loop could garbage-collect it mid-flight.
_ACTIVE_TASKS: set[asyncio.Task] = set()

# Ephemeral, best-effort live progress per client queue-task id (set by the
# frontend as clientTaskId). Holds the latest gemini event ({"phase": ...}) so
# the UI can poll while a request is in flight. Not durable: cleared when the
# request settles and lost on restart — mirrors the client's in-memory queue.
PROGRESS: dict[str, dict] = {}

# Client task ids the user asked to cancel. The in-flight /api/generate request
# keeps reading this (via should_abort) and stops retrying cooperatively, then
# returns its real final result — so the request stays open and the frontend
# learns the true outcome (success-kept / aborted) instead of a closed socket.
#
# A cancel can reach the server before its generation request has finished
# validation and registered itself. Keep it for a short grace period so that
# an immediate cancel is not lost. Client task ids are uuid4, so a delayed
# signal cannot affect another request.
CANCELLED: dict[str, float] = {}
CANCEL_GRACE_S = 60.0
_CANCEL_LOCK = threading.Lock()


def _is_cancelled(cid: str | None) -> bool:
    if not cid:
        return False
    with _CANCEL_LOCK:
        return cid in CANCELLED


def _clear_cancelled(cid: str | None) -> None:
    if not cid:
        return
    with _CANCEL_LOCK:
        CANCELLED.pop(cid, None)


def _now() -> str:
    return now_timestamp()


# Detached generations (body.detach). Browsers open at most ~6 HTTP/1.1
# connections per origin, and the streaming POST holds one per running task
# for minutes, so five running tasks left a single socket for thumbnails and
# every other API call, and a sixth long request blocked the page entirely.
# A detached POST answers 202 as soon as the work task exists; the client
# then collects results (and live progress) for all of its tasks through one
# long-poll, GET /generate/wait.
#
# DETACHED[cid] = {"seen": monotonic of the last wait that
# listed cid, "result": payload | None, "done_at": monotonic | None}.
# A loopback task nobody waits for (tab closed) stops retrying after
# WAIT_LEASE_S, the same as a disconnect of the streaming POST; LAN tasks
# only stop on an explicit cancel, as before. Results are kept RESULT_TTL_S
# after they finish, so a lost wait response can be re-asked.
DETACHED: dict[str, dict] = {}
WAIT_LEASE_S = 45.0
WAIT_TIMEOUT_S = 20.0  # well under WebKit's ~61 s idle drop: no keep-alive needed
WAIT_TICK_S = 0.2
RESULT_TTL_S = 600.0
# Bumped on every progress event and finished detached task; a waiter
# returns as soon as it differs from the client's `since`.
_REVISION = {"v": 0}


def _bump() -> None:
    _REVISION["v"] += 1


def _purge_detached(now: float) -> None:
    for key in [k for k, d in DETACHED.items()
                if d["done_at"] is not None and now - d["done_at"] > RESULT_TTL_S]:
        DETACHED.pop(key, None)


@router.get("/generate/progress/{cid}")
def generate_progress(cid: str):
    """Latest in-flight phase for a queue task (sent / retrying / unknown)."""
    return PROGRESS.get(cid) or {"phase": "unknown"}


@router.get("/generate/wait")
async def generate_wait(ids: str = "", since: int = -1, timeout: float = WAIT_TIMEOUT_S):
    """Long-poll for detached generations: one request for every task.

    Returns as soon as one of ``ids`` has a result or any progress changed
    since revision ``since``, else after ``timeout`` (max WAIT_TIMEOUT_S).
    ``results`` holds the same payload the streaming POST ends with;
    ``unknown`` lists ids this backend has never seen (e.g. it restarted).
    While a wait is open it keeps the lease of every listed task alive.
    """
    cids = [c for c in dict.fromkeys(ids.split(",")) if c][:100]
    deadline = time.monotonic() + max(0.0, min(timeout, WAIT_TIMEOUT_S))
    while True:
        now = time.monotonic()
        _purge_detached(now)
        results, unknown = {}, []
        for c in cids:
            d = DETACHED.get(c)
            if d is None:
                unknown.append(c)
                continue
            d["seen"] = now
            if d["result"] is not None:
                results[c] = d["result"]
        rev = _REVISION["v"]
        if results or unknown or rev != since or now >= deadline:
            progress = {c: PROGRESS[c] for c in cids if c in PROGRESS}
            return {"revision": rev, "results": results, "progress": progress,
                    "unknown": unknown}
        await asyncio.sleep(WAIT_TICK_S)


@router.post("/generate/cancel/{cid}")
def cancel_generate(cid: str):
    """Signal a running generation to stop retrying (cooperative cancel)."""
    now = time.monotonic()
    with _CANCEL_LOCK:
        for stale in [key for key, at in CANCELLED.items() if now - at > CANCEL_GRACE_S]:
            CANCELLED.pop(stale, None)
        CANCELLED[cid] = now
    return {"ok": True}


_NOT_CONFIGURED = {
    "vertex": "Vertex project not set. Please enter your Project ID in Settings.",
    "gemini": "Gemini API key not set. Add it in Settings › Providers.",
}


def _validate_provider(body: GenerateRequest) -> tuple:
    """Resolve (provider module, model spec, resolution) or raise a 4xx.

    Runs before the stream starts so every failure is plain JSON.
    """
    mod = providers.get(body.provider)
    if mod is None:
        raise HTTPException(status_code=400, detail=f"Unknown provider: {body.provider}")
    if not provider_config.is_enabled(body.provider):
        raise HTTPException(status_code=400, detail=f"{mod.LABEL} is turned off in Settings.")
    if not mod.status().get("configured"):
        raise HTTPException(status_code=400, detail=_NOT_CONFIGURED[body.provider])
    spec = providers.model_spec(body.provider, body.model)
    if spec is None:
        raise HTTPException(
            status_code=400, detail=f"Model {body.model} is not available on {mod.LABEL}."
        )
    if body.outputFormat not in spec.output_formats:
        raise HTTPException(status_code=400, detail=f"Unsupported output format: {body.outputFormat}")
    # Models without a resolution knob store NULL, as Flash always has.
    resolution = body.resolution if spec.resolutions else None
    return mod, spec, resolution


def _payload(
    status: str,
    message: str | None,
    text: str | None,
    generation: dict | None,
    output_image: dict | None,
    input_ids: list[int],
) -> dict:
    return {
        "status": status,
        "message": message,
        "text": text,
        "generation": generation,
        "outputImage": storage.public_image(output_image) if output_image else None,
        "inputImageIds": input_ids,
    }


@router.post("/generate")
async def generate(body: GenerateRequest, request: Request):
    """Run one generation and stream its result.

    Validation, the provider checks and input existence checks all happen
    before the response starts, so failures still return plain 4xx JSON. The
    success path is a StreamingResponse: the heavy work runs in a detached task
    (strong-referenced in ``_ACTIVE_TASKS``) while this generator emits a
    keep-alive space every 15 s and finally the same JSON body as before.
    """
    provider, spec, resolution = _validate_provider(body)
    model = spec.id
    if body.detach and not body.clientTaskId:
        raise HTTPException(status_code=400, detail="detach needs a clientTaskId")
    previous = DETACHED.get(body.clientTaskId) if body.detach else None
    if previous is not None and previous["result"] is None:
        raise HTTPException(status_code=409, detail="clientTaskId is still running")
    if body.markerColor is not None and body.markerColor not in _MARKER_COLORS:
        raise HTTPException(status_code=400, detail="Invalid marker color")

    # Ordered, de-duplicated input image ids: library refs first, then uploads.
    ordered_ids: list[int] = []
    for i in [*body.inputImageIds, *body.uploadImageIds]:
        if i not in ordered_ids:
            ordered_ids.append(i)

    # Resolve rows first (fast DB reads); the file reads happen off the event
    # loop so a batch of large inputs can't stall concurrent requests.
    input_rows: list[dict] = []
    with get_conn() as conn:
        require_leaf(conn, body.seriesId)
        for img_id in ordered_ids:
            row = storage.get_image(conn, img_id)
            if not row:
                raise HTTPException(status_code=404, detail=f"Input image {img_id} does not exist.")
            input_rows.append(row)

    def _read_inputs() -> list[providers.InputImage]:
        return [
            providers.InputImage(data=storage.file_on_disk(r).read_bytes(), mime=r["mime"])
            for r in input_rows
        ]

    input_images = await asyncio.to_thread(_read_inputs)

    # Persist a History placeholder only once the request is ready to be sent.
    # Pending client-side queue items never reach this endpoint, so they remain
    # session-only. A crash/closed window can no longer lose the task prompt.
    # source='vertex' means "a real call from this app" for every provider;
    # the provider itself is its own column.
    def _create_running() -> int:
        with get_conn() as conn:
            cur = conn.execute(
                """INSERT INTO generations
                   (prompt, model, aspect_ratio, resolution, status, error_message,
                    raw_finish, output_image_id, created_at, source,
                    client_task_id, marker_color, provider, series_id, series_pos)
                   VALUES (?, ?, ?, ?, 'running', NULL, NULL, NULL, ?, 'vertex', ?, ?, ?, ?,
                           CASE WHEN ? IS NULL THEN NULL ELSE
                           (SELECT COALESCE(MAX(series_pos), 0) + ? FROM generations
                            WHERE series_id = ?) END)""",
                (body.prompt, model, body.aspectRatio, resolution, _now(),
                 body.clientTaskId, body.markerColor, provider.ID, body.seriesId,
                 # New attempts always go last in the series (series-v2 §3).
                 body.seriesId, SERIES_POS_STEP, body.seriesId),
            )
            gen_id = cur.lastrowid
            for pos, img_id in enumerate(ordered_ids):
                conn.execute(
                    "INSERT INTO generation_inputs (generation_id, image_id, position) "
                    "VALUES (?, ?, ?)",
                    (gen_id, img_id, pos),
                )
            return gen_id

    gen_id = await asyncio.to_thread(_create_running)

    # Cooperative cancel: stop signal comes from POST /generate/cancel/{cid}
    # (CANCELLED) — the request stays open so we can return the true result.
    # A client disconnect is the fallback (tab closed / the window navigated
    # away): StreamingResponse cancels this generator, which sets the flag
    # below. The provider's generate checks should_abort at retry boundaries, so it
    # finishes the current in-flight attempt (keeping a completed/billable
    # result) but skips all further retries. The work task is NEVER cancelled
    # on disconnect — it must run to completion so the history row is honest.
    cid = body.clientTaskId
    detach = body.detach
    disconnected = {"v": False}
    attempts_seen = 0
    # iPad Safari drops long connections when the tab goes to the background;
    # that must not stop the retries. LAN requests only cancel explicitly.
    lan = is_lan(request.scope)
    owner = remote.session_started(request.scope["state"].get("remote_session")) if lan else None

    def on_event(ev: dict) -> None:
        nonlocal attempts_seen
        if cid:
            PROGRESS[cid] = ev
            _bump()
        if ev.get("phase") == "sent":
            try:
                sent_attempt = int(ev.get("attempt") or 0)
            except (TypeError, ValueError):
                sent_attempt = 0
            attempts_seen = max(attempts_seen, sent_attempt)

    def _should_abort() -> bool:
        # A detached loopback task whose waiter went away counts as a
        # disconnect (sticky, like the stream's flag).
        if detach and not lan and not disconnected["v"]:
            seen = DETACHED.get(cid, {}).get("seen", 0.0)
            if time.monotonic() - seen > WAIT_LEASE_S:
                disconnected["v"] = True
        return disconnected["v"] or _is_cancelled(cid)

    # Persist in a worker thread (Pillow decode + thumbnail are CPU-bound and
    # would otherwise stall the event loop). The thread opens its own
    # connection — sqlite3 connections are bound to their creating thread.
    def _persist(
        result: providers.GenResult,
        explicitly_cancelled: bool,
        duration_ms: int,
        attempts: int,
    ) -> tuple[str, str | None, dict | None, dict | None]:
        status, message = result.status, result.message
        output_image = None
        with get_conn() as conn:
            if explicitly_cancelled and result.status != "success":
                status = "aborted"
                message = "User cancelled."
            elif result.status == "aborted":
                status = "error"
                message = "Client disconnected before a response was stored."
            if result.status == "success":
                try:
                    ext = "jpg" if (result.image_mime or "").endswith("jpeg") else "png"
                    output_image = storage.store_image(
                        conn, result.image_bytes, f"gen-{_now()}.{ext}",
                        result.image_mime or "image/png", source="generated",
                    )
                except Exception as e:  # noqa: BLE001
                    # The (billable) call succeeded but we couldn't keep the
                    # bytes — still record the generation so history is honest.
                    status = "error"
                    message = f"Image generated but could not be stored: {e}"

            conn.execute(
                """UPDATE generations
                   SET status = ?, error_message = ?, raw_finish = ?, output_image_id = ?,
                       duration_ms = ?, attempts = ?
                   WHERE id = ?""",
                (status, message,
                 "ABORTED" if explicitly_cancelled and result.status != "success"
                 else "CLIENT_DISCONNECTED" if result.status == "aborted"
                 else result.raw_finish,
                 output_image["id"] if output_image else None, duration_ms, attempts, gen_id),
            )
            # Auto-archive into chosen tags only on success: output + input images.
            if body.tagIds and output_image:
                targets = [*ordered_ids, output_image["id"]]
                tagging.apply_tags(conn, targets, body.tagIds)
            conn.commit()
            if output_image:
                tagging.attach_tags(conn, [output_image])
            generation = dict(
                conn.execute("SELECT * FROM generations WHERE id = ?", (gen_id,)).fetchone()
            )
        return status, message, generation, output_image

    async def _run_generation() -> dict:
        """Detached worker: call the provider, persist the row, return the payload.

        Runs in its own task so a client disconnect (which cancels the response
        generator) does not cancel the generation. Never raises: any crash is
        turned into a valid `status="error"` payload so the stream can always
        finish with parseable JSON.
        """
        started = time.monotonic()
        try:
            result = await provider.generate(
                model=spec,
                prompt=body.prompt,
                aspect_ratio=body.aspectRatio,
                resolution=resolution,
                images=input_images,
                output_mime=body.outputFormat,
                on_event=on_event,
                should_abort=_should_abort,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — last-resort guard for the row
            logger.exception("generation task crashed (gen_id=%s)", gen_id)
            result = providers.GenResult(
                status="error", message=f"Unexpected backend error: {exc}"
            )
        duration_ms = max(0, round((time.monotonic() - started) * 1000))

        explicitly_cancelled = _is_cancelled(cid)
        try:
            status, message, generation, output_image = await asyncio.to_thread(
                _persist, result, explicitly_cancelled, duration_ms, attempts_seen
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("failed to persist generation (gen_id=%s)", gen_id)
            status, message, output_image = "error", f"Failed to store result: {exc}", None
            try:
                with get_conn() as conn:
                    conn.execute(
                        """UPDATE generations
                           SET status = 'error', error_message = ?,
                               duration_ms = ?, attempts = ?
                           WHERE id = ?""",
                        (message, duration_ms, attempts_seen, gen_id),
                    )
                    conn.commit()
                    generation = dict(
                        conn.execute("SELECT * FROM generations WHERE id = ?", (gen_id,)).fetchone()
                    )
            except Exception:  # noqa: BLE001
                generation = None

        try:
            text = result.text
        except Exception:  # noqa: BLE001
            text = None
        return _payload(status, message, text, generation, output_image, ordered_ids)

    async def _run() -> dict:
        """Own the lifecycle sets: they must clear even if the response was
        cancelled and nobody is left to read the payload."""
        try:
            return await _run_generation()
        finally:
            remote.generation_finished()
            if owner is not None:
                remote.session_finished(owner)
            if cid:
                PROGRESS.pop(cid, None)
                _clear_cancelled(cid)

    def _final_payload() -> dict:
        if task.cancelled():
            return _payload(
                "error", "Generation was cancelled.", None, None, None, ordered_ids
            )
        try:
            return task.result()
        except Exception as exc:  # noqa: BLE001
            logger.exception("generation task raised (gen_id=%s)", gen_id)
            return _payload(
                "error", f"Unexpected backend error: {exc}", None, None, None, ordered_ids
            )

    # Counted only here: every earlier return is a 4xx validation failure that
    # never reaches Vertex. Paired with generation_finished() in _run's finally,
    # so success, error, block and cancel all decrement exactly once.
    if detach:
        DETACHED[cid] = {"seen": time.monotonic(), "result": None, "done_at": None}
    remote.generation_started()
    task = asyncio.create_task(_run())
    _ACTIVE_TASKS.add(task)
    task.add_done_callback(_ACTIVE_TASKS.discard)

    if detach:
        def _store(_t: asyncio.Task) -> None:
            entry = DETACHED.get(cid)
            if entry is not None:
                entry["result"] = _final_payload()
                entry["done_at"] = time.monotonic()
            _bump()

        task.add_done_callback(_store)
        return JSONResponse({"accepted": True, "clientTaskId": cid}, status_code=202)

    async def _stream():
        try:
            yield b" "  # flush headers/first byte immediately
            while True:
                done, _ = await asyncio.wait({task}, timeout=KEEPALIVE_INTERVAL_S)
                if task in done:
                    break
                yield b" "
        except (asyncio.CancelledError, GeneratorExit):
            # Starlette cancels this generator when the client goes away. Detect
            # the disconnect here (request.is_disconnected() is unreliable once
            # the response has started) and let the work task stop cooperatively
            # at its next retry boundary. The task itself is left running.
            if not lan:
                disconnected["v"] = True
            raise

        payload = _final_payload()
        yield json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")

    # No `finally` cleanup here: the work task owns PROGRESS/CANCELLED so they
    # stay accurate even when this response is cancelled mid-stream.
    return StreamingResponse(_stream(), media_type="application/json")
