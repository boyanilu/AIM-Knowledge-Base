"""Desktop sidecar entry point."""

from __future__ import annotations

import multiprocessing
import os
import sys
from pathlib import Path

import uvicorn


def _initialize_windows_profile(directory: Path) -> None:
    """Seed new AIM profiles once. An existing database may use any embedding space."""
    from sag_api.core.edition import in_edition
    from sag_api.core.embedding_presets import QUICK_SETUP_EMBEDDINGS

    path = directory / ".env"
    data = (directory / os.environ.get("SAG_DATA_DIR", "./.data/engine")).parent
    if "SAG_EDITION_FILE" in os.environ or in_edition(directory) or in_edition(data):
        return
    if path.exists() or (directory / ".data").exists():
        return
    if any((data / name).exists() for name in ("sag.db", "engine", "uploads", ".storage-upgrades")):
        return
    defaults = {"max_upload_mb": 256, "mineru_poll_timeout": 7200}
    # A partial custom connection must never be combined with another provider's endpoint.
    if not any(name.startswith("SAG_EMBEDDING_") for name in os.environ):
        defaults.update(QUICK_SETUP_EMBEDDINGS["bailian_vl"])
        defaults["embedding_max_tokens"] = 8192
    with path.open("x", encoding="utf-8") as profile:
        for key, value in defaults.items():
            profile.write(f"SAG_{key.upper()}={value}\n")


def _port() -> int:
    value = os.getenv("SAG_DESKTOP_PORT", "8000")
    try:
        port = int(value)
    except ValueError as error:
        raise RuntimeError("SAG_DESKTOP_PORT must be an integer") from error
    if not 1 <= port <= 65535:
        raise RuntimeError("SAG_DESKTOP_PORT must be between 1 and 65535")
    return port


def main() -> None:
    # PyInstaller children re-enter this executable. Dispatch multiprocessing
    # bootstrap arguments before Uvicorn starts, otherwise an OCTX worker would
    # launch a second API server and collide with the desktop sidecar port.
    multiprocessing.freeze_support()
    if os.name == "nt" and os.environ.get("SAG_DESKTOP_PROFILE") == "aim":
        # PyInstaller ignores PYTHONIOENCODING. Electron decodes both log pipes as UTF-8.
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        _initialize_windows_profile(Path.cwd())
    control_token = os.environ.pop("SAG_DESKTOP_CONTROL_TOKEN", None)
    if control_token:
        from sag_api.desktop_control import DesktopControl, has_background_work
        from sag_api.desktop_process import contain_windows_children

        contain_windows_children()
        from sag_api.main import app

        def shutdown() -> None:
            server.should_exit = True

        controlled_app = DesktopControl(app, control_token, lambda: has_background_work(app), shutdown)
        server = uvicorn.Server(
            uvicorn.Config(
                controlled_app,
                host=os.getenv("SAG_DESKTOP_HOST", "127.0.0.1"),
                port=_port(),
                log_level="info",
                access_log=False,
                timeout_graceful_shutdown=5,
            )
        )
        server.run()
        return
    uvicorn.run(
        "sag_api.main:app",
        host=os.getenv("SAG_DESKTOP_HOST", "127.0.0.1"),
        port=_port(),
        log_level="info",
        access_log=False,
    )


if __name__ == "__main__":
    main()
