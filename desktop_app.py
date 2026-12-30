"""Desktop launcher for Etrade Portfolio using pywebview and waitress."""

from __future__ import annotations

import os
import secrets
import socket
import threading
import time
from pathlib import Path

import webview

DEFAULT_DATA_DIR = Path.home() / ".etrade_info"


def ensure_data_dir(data_dir: Path | None = None) -> Path:
    """Ensure the persistent data directory and secret key exist."""
    target = (
        data_dir
        if data_dir is not None
        else Path(os.environ.get("ETRADE_DATA_DIR", str(DEFAULT_DATA_DIR))).expanduser()
    )
    target.mkdir(parents=True, exist_ok=True)

    secret_file = target / "secret_key"
    if not secret_file.exists():
        secret_file.write_text(secrets.token_hex(50), encoding="utf-8")
        secret_file.chmod(0o600)

    os.environ["ETRADE_DATA_DIR"] = str(target)
    os.environ["ETRADE_SECRET_KEY"] = secret_file.read_text(encoding="utf-8").strip()
    return target


def find_free_port(host: str = "127.0.0.1", start_port: int = 8000, max_tries: int = 100) -> int:
    """Find an available TCP port on the given host."""
    for port in range(start_port, start_port + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"No free port available in range {start_port}-{start_port + max_tries - 1}")


def wait_for_server(host: str, port: int, timeout: float = 10.0) -> bool:
    """Wait until the local HTTP server accepts TCP connections."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def build_wsgi_app():
    """Build the WSGI application with static file serving."""
    from django.contrib.staticfiles.handlers import StaticFilesHandler
    from django.core.wsgi import get_wsgi_application

    import app  # noqa: F401 - initializes nanodjango settings and URLs

    return StaticFilesHandler(get_wsgi_application())


def resolve_dock_icon_path() -> Path | None:
    """Return the macOS AppIcon.icns path inside the .app bundle, or the static app icon."""
    bundle = os.environ.get("ETRADE_APP_BUNDLE", "").strip()
    if bundle:
        icon = Path(bundle) / "Contents" / "Resources" / "AppIcon.icns"
        if icon.is_file():
            return icon
    fallback = Path(__file__).resolve().parent / "static" / "images" / "app-icon.png"
    return fallback if fallback.is_file() else None


def set_macos_dock_icon(icon_path: Path | None = None) -> None:
    """Set the macOS Dock icon on the shared NSApplication instance."""
    target = icon_path if icon_path is not None else resolve_dock_icon_path()
    if target is None or not target.is_file():
        return

    import AppKit

    ns_app = AppKit.NSApplication.sharedApplication()
    image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(target))
    if image is not None:
        ns_app.setApplicationIconImage_(image)


def request_shutdown() -> None:
    """Close all active pywebview windows to terminate the desktop app cleanly."""
    for window in list(webview.windows):
        window.destroy()


def main() -> None:
    """Initialize Django, start waitress in a background thread, and open pywebview."""
    set_macos_dock_icon()

    from django.core.management import call_command
    from waitress import serve

    ensure_data_dir()

    import app  # noqa: F401 - initializes nanodjango before migrate

    call_command("migrate", run_syncdb=True, interactive=False, verbosity=0)

    port = find_free_port()
    wsgi_app = build_wsgi_app()

    server_thread = threading.Thread(
        target=serve,
        args=(wsgi_app,),
        kwargs={"host": "127.0.0.1", "port": port, "threads": 4},
        daemon=True,
    )
    server_thread.start()

    if not wait_for_server("127.0.0.1", port, timeout=15.0):
        raise RuntimeError("Etrade Portfolio server failed to start within timeout")

    import updater

    threading.Thread(target=updater.check_for_update, daemon=True).start()

    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True

    webview.create_window(
        "Etrade Portfolio",
        f"http://127.0.0.1:{port}",
        width=1200,
        height=860,
        min_size=(900, 640),
    )
    webview.start(set_macos_dock_icon)


if __name__ == "__main__":  # pragma: no cover
    main()
