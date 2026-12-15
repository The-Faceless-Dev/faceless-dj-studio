from __future__ import annotations

import argparse
import logging
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version

import uvicorn

from .config import StudioConfig


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the local Faceless DJ broadcaster.")
    parser.add_argument("--host", help="Loopback bind address (default: FACELESS_DJ_HOST or 127.0.0.1).")
    parser.add_argument("--port", type=int, help="Local UI port (default: FACELESS_DJ_PORT or 7878).")
    parser.add_argument("--version", action="version", version=_version())
    args = parser.parse_args()
    config = StudioConfig.from_env()
    config = replace(
        config,
        host=args.host or config.host,
        port=args.port or config.port,
    )
    if config.host not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("The Studio control API may only bind to loopback.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    print(f"Faceless DJ Studio: http://{config.host}:{config.port}")
    uvicorn.run("faceless_dj_studio.app:create_app", factory=True, host=config.host, port=config.port)


def _version() -> str:
    try:
        return version("faceless-dj-studio")
    except PackageNotFoundError:
        return "0.1.0"
