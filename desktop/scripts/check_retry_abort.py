#!/usr/bin/env python3
"""Unit check: a cancel during retry backoff must not send another request.

No network, no SDK calls: a fake gate/call drive run_with_retry. Run with the
backend venv:  backend/.venv/bin/python desktop/scripts/check_retry_abort.py
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.providers import genai_common as gc  # noqa: E402
from app.providers.base import GenResult, Gate  # noqa: E402


class FakeServerError(Exception):
    code = 503


class FakeAPIError(Exception):
    code = 400


async def _fake_sdk():
    return SimpleNamespace(errors=SimpleNamespace(ServerError=FakeServerError, APIError=FakeAPIError))


def run_case(fail_times: int, abort_after_s: float | None):
    calls = []

    async def call():
        calls.append(time.monotonic())
        if len(calls) <= fail_times:
            raise FakeServerError("boom")
        return "ok"

    t0 = time.monotonic()
    aborted = lambda: abort_after_s is not None and time.monotonic() - t0 >= abort_after_s
    gate = Gate(0.0)
    res = asyncio.run(gc.run_with_retry(
        call, gate=gate, tid="t", model_label="m",
        error_message=lambda c, m: m, should_abort=aborted,
    ))
    return res, calls, time.monotonic() - t0, gate


def main() -> int:
    gc.load_sdk = _fake_sdk
    gc.parse_response = lambda r: GenResult(status="success")
    gc._retry_delay = lambda attempt, code: 3.0  # long backoff, short test

    # 1. Cancel lands 0.7s into a 3s backoff: no second call, returns promptly.
    res, calls, took, gate = run_case(fail_times=1, abort_after_s=0.7)
    assert res.status == "aborted", res
    assert len(calls) == 1, f"sent {len(calls)} calls, expected 1"
    assert took < 1.8, f"abort took {took:.1f}s, should stop within ~one poll slice"
    assert gate._next_at - time.monotonic() > 0, "backoff push_back must stay in force"

    # 2. No cancel: retries unchanged (waits the backoff, second call succeeds).
    res, calls, took, _ = run_case(fail_times=1, abort_after_s=None)
    assert res.status == "success" and len(calls) == 2, (res, len(calls))
    assert took >= 2.9, f"backoff skipped ({took:.1f}s)"

    # 3. Aborting wait_slot does not reserve the slot.
    g = Gate(5.0)
    assert asyncio.run(g.wait_slot(lambda: True)) is False
    assert g._next_at == 0.0
    assert asyncio.run(g.wait_slot()) is True and g._next_at > 0

    print("check_retry_abort: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
