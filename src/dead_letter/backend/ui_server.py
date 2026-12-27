"""UI server entrypoint for dead-letter."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import uvicorn
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dead_letter.backend.api import _TRUSTED_API_HOSTS, create_app


class _NoCacheMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_no_cache(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", b"no-store"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_no_cache)


def _default_frontend_root() -> Path:
    return Path(__file__).resolve().parent.parent / "frontend"


def create_ui_app(*, frontend_root: Path | None = None):
    app = create_app()
    root = (frontend_root or _default_frontend_root()).resolve()

    app.add_middleware(_NoCacheMiddleware)
    app.mount("/static", StaticFiles(directory=root / "static"), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(root / "index.html")

    return app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dead-letter-ui",
        description="Run the local dead-letter UI server.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host")
    parser.add_argument("--port", type=int, default=8765, help="Bind port")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    normalized_host = args.host.strip().strip("[]").rstrip(".").lower()
    if normalized_host not in _TRUSTED_API_HOSTS:
        print(
            f"Warning: binding dead-letter-ui to non-loopback host {args.host!r} is unsupported; "
            "/api/* and UI routes reject non-loopback Host headers.",
            file=sys.stderr,
        )

    uvicorn.run(create_ui_app(), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
