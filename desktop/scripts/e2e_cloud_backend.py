#!/usr/bin/env python3
"""Test-only cloud backend + in-process moto S3 server for Playwright cloud E2E.

Never bundled into the desktop app or Docker runtime image.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
REPO = SCRIPTS.parents[1]
BACKEND_DIR = REPO / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import boto3  # noqa: E402
from moto.server import ThreadedMotoServer  # noqa: E402
import uvicorn  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Imagen cloud backend with moto S3 for E2E.")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--setup-code", default="test-setup-code-1234567890")
    parser.add_argument("--bucket", default="imagen-media")
    args = parser.parse_args()

    if not (47901 <= args.port <= 47999):
        raise SystemExit(f"Port {args.port} must be in 47901-47999")

    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    moto_server = ThreadedMotoServer(ip_address="127.0.0.1", port=0)
    moto_server.start()
    moto_port = moto_server._server.server_port
    endpoint = f"http://127.0.0.1:{moto_port}"

    access_key = "test-access-key-1234"
    secret_key = "test-secret-key-5678"
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
    )
    client.create_bucket(Bucket=args.bucket)

    os.environ["IMAGEN_DATA_DIR"] = str(data_dir)
    os.environ["IMAGEN_MODE"] = "cloud"
    os.environ["IMAGEN_CLOUD_DEV"] = "1"
    os.environ["IMAGEN_BIND_HOST"] = "127.0.0.1"
    os.environ["IMAGEN_PUBLIC_URL"] = f"http://localhost:{args.port}"
    os.environ["IMAGEN_SETUP_CODE"] = args.setup_code
    os.environ["IMAGEN_S3_ENDPOINT"] = endpoint
    os.environ["IMAGEN_S3_REGION"] = "us-east-1"
    os.environ["IMAGEN_S3_BUCKET"] = args.bucket
    os.environ["IMAGEN_S3_PATH_STYLE"] = "1"
    os.environ["IMAGEN_S3_ACCESS_KEY_ID"] = access_key
    os.environ["IMAGEN_S3_SECRET_ACCESS_KEY"] = secret_key
    # Ensure no real generation credentials leak into the test process.
    os.environ.pop("IMAGEN_GEMINI_API_KEY", None)
    os.environ.pop("IMAGEN_GOOGLE_CREDENTIALS_JSON", None)
    os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)

    def _shutdown(*_args) -> None:
        moto_server.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        uvicorn.run(
            "app.main:app",
            host="127.0.0.1",
            port=args.port,
            log_level="warning",
        )
    finally:
        moto_server.stop()


if __name__ == "__main__":
    main()
