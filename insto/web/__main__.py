"""CLI entrypoint (`insto-web` / `python -m insto.web`) running Uvicorn."""

from __future__ import annotations

import argparse
import os

import uvicorn

from insto.web.app import create_app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the insto Persian Web Dashboard")
    parser.add_argument("--host", default=os.environ.get("INSTO_WEB_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("INSTO_WEB_PORT", "9190")),
    )
    parser.add_argument(
        "--root-path",
        default=os.environ.get("INSTO_WEB_ROOT_PATH", "/insto"),
    )
    args = parser.parse_args(argv)
    app = create_app(root_path=args.root_path)
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
