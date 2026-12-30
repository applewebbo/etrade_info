"""GitHub Releases update checker and atomic macOS .app self-updater."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess  # nosec B404
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from django.http import HttpRequest

from releases import RELEASES

GITHUB_LATEST_RELEASE_URL = "https://api.github.com/repos/applewebbo/etrade_info/releases/latest"
MACOS_ASSET_NAME = "EtradePortfolio-macOS.zip"
CACHE_TTL = timedelta(hours=6)


class UpdateError(RuntimeError):
    """Raised when downloading, validating, or staging an app update fails."""


@dataclass(frozen=True)
class UpdateInfo:
    """Result of checking for a newer Etrade Portfolio release."""

    current_version: str
    latest_version: str
    release_url: str
    download_url: str | None
    update_available: bool


def get_current_version() -> str:
    """Return the current app version from releases.py."""
    return RELEASES[0]["version"] if RELEASES else "0.0"


def get_data_dir() -> Path:
    """Return the persistent data directory."""
    return Path(os.environ.get("ETRADE_DATA_DIR", ".")).expanduser()


def parse_version(tag: str) -> tuple[int, ...]:
    """Parse a release tag like 'v2026.2' or '2026.2.1' into a comparable integer tuple."""
    cleaned = tag.strip().lstrip("vV")
    if not cleaned or not re.fullmatch(r"\d+(?:\.\d+)*", cleaned):
        return ()
    return tuple(int(part) for part in cleaned.split("."))


def _is_newer(latest_tag: str, current_version: str) -> bool:
    latest_parts = parse_version(latest_tag)
    current_parts = parse_version(current_version)
    return bool(latest_parts and current_parts and latest_parts > current_parts)


def get_app_bundle_path() -> Path | None:
    """Return the enclosing Etrade Portfolio.app bundle path when running inside it."""
    raw = os.environ.get("ETRADE_APP_BUNDLE", "").strip()
    if not raw:
        return None
    bundle = Path(raw)
    if bundle.suffix == ".app" and bundle.is_dir():
        return bundle
    return None


def get_cached_update_info(
    *,
    current_version: str | None = None,
    data_dir: Path | None = None,
) -> UpdateInfo | None:
    """Read cached update metadata from disk without making any network requests."""
    cur = current_version or get_current_version()
    target_dir = data_dir or get_data_dir()
    cache_file = target_dir / "update_check.json"
    if not cache_file.is_file():
        return None
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        latest = str(data.get("latest_version", "")).strip()
        release_url = str(data.get("release_url", "")).strip()
        download_url = data.get("download_url")
    except (OSError, ValueError, TypeError):
        return None

    if not latest:
        return None

    return UpdateInfo(
        current_version=cur,
        latest_version=latest,
        release_url=release_url,
        download_url=str(download_url) if download_url else None,
        update_available=_is_newer(latest, cur),
    )


def get_whats_new_release(*, data_dir: Path | None = None) -> dict | None:
    """Return the latest RELEASES entry if the user has not dismissed this version yet."""
    if not RELEASES:
        return None
    latest = RELEASES[0]
    current = latest["version"]
    target_dir = data_dir or get_data_dir()
    seen_file = target_dir / "last_seen_version"
    if not seen_file.is_file():
        return latest

    seen = seen_file.read_text(encoding="utf-8").strip()
    seen_parts = parse_version(seen)
    current_parts = parse_version(current)
    if seen_parts and current_parts:
        return latest if current_parts > seen_parts else None
    return latest if seen != current else None


def dismiss_whats_new(*, data_dir: Path | None = None) -> None:
    """Persist the current version as seen so the post-update banner stays hidden."""
    target_dir = data_dir or get_data_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "last_seen_version").write_text(get_current_version(), encoding="utf-8")


def update_status(request: HttpRequest) -> dict:
    """Context processor: expose cached update status, bundle capability, and what's new."""
    return {
        "update_info": get_cached_update_info(),
        "can_auto_update": get_app_bundle_path() is not None,
        "whats_new_release": get_whats_new_release(),
    }


def check_for_update(
    *,
    current_version: str | None = None,
    data_dir: Path | None = None,
    api_url: str = GITHUB_LATEST_RELEASE_URL,
    timeout: float = 5.0,
    force: bool = False,
) -> UpdateInfo | None:
    """Check GitHub Releases for a newer version, using a 6-hour on-disk cache."""
    cur = current_version or get_current_version()
    target_dir = data_dir or get_data_dir()
    cache_file = target_dir / "update_check.json"

    if not force and cache_file.is_file():
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            checked_at = datetime.fromisoformat(raw["checked_at"])
            if datetime.now(UTC) - checked_at < CACHE_TTL:
                return get_cached_update_info(current_version=cur, data_dir=target_dir)
        except (OSError, ValueError, KeyError, TypeError):
            pass

    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "EtradePortfolio-Updater",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None

    latest_tag = str(payload.get("tag_name", "")).strip()
    release_url = str(payload.get("html_url", "")).strip()
    download_url: str | None = None
    for asset in payload.get("assets", []):
        if asset.get("name") == MACOS_ASSET_NAME:
            download_url = asset.get("browser_download_url")
            break

    if not latest_tag:
        return None

    target_dir.mkdir(parents=True, exist_ok=True)
    cache_payload = {
        "checked_at": datetime.now(UTC).isoformat(),
        "latest_version": latest_tag,
        "release_url": release_url,
        "download_url": download_url,
    }
    cache_file.write_text(json.dumps(cache_payload), encoding="utf-8")

    return UpdateInfo(
        current_version=cur,
        latest_version=latest_tag,
        release_url=release_url,
        download_url=download_url,
        update_available=_is_newer(latest_tag, cur),
    )


def download_and_stage_update(
    download_url: str,
    *,
    staging_root: Path | None = None,
    timeout: float = 60.0,
) -> Path:
    """Download EtradePortfolio-macOS.zip, extract it, and validate the .app bundle."""
    root = staging_root or (get_data_dir() / "updates")
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)

    zip_path = root / MACOS_ASSET_NAME
    extract_dir = root / "extracted"

    req = urllib.request.Request(download_url, headers={"User-Agent": "EtradePortfolio-Updater"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
            zip_path.write_bytes(resp.read())
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"Download failed: {exc}") from exc

    try:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(extract_dir)
    except (zipfile.BadZipFile, OSError) as exc:
        raise UpdateError(f"Invalid update archive: {exc}") from exc

    staged_app = extract_dir / "Etrade Portfolio.app"
    launcher = staged_app / "Contents" / "MacOS" / "Etrade Portfolio"
    if not staged_app.is_dir() or not launcher.is_file():
        raise UpdateError("Archive does not contain a valid Etrade Portfolio.app bundle")

    launcher.chmod(launcher.stat().st_mode | 0o755)
    return staged_app


def build_apply_script(
    staged_app: Path,
    target_app: Path,
    *,
    pid: int,
    script_dir: Path | None = None,
) -> Path:
    """Write a detached shell script that swaps Etrade Portfolio.app atomically and relaunches."""
    if target_app.suffix != ".app" or not target_app.is_dir():
        raise UpdateError("Target path is not an existing .app bundle")

    out_dir = script_dir or (get_data_dir() / "updates")
    out_dir.mkdir(parents=True, exist_ok=True)
    script_path = out_dir / "apply_update.sh"
    backup_app = target_app.with_name(f"{target_app.name}.bak")

    lsregister = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"

    script_content = "\n".join(
        [
            "#!/bin/bash",
            "set -euo pipefail",
            f"PID={pid}",
            f"STAGED={shlex.quote(str(staged_app))}",
            f"TARGET={shlex.quote(str(target_app))}",
            f"BACKUP={shlex.quote(str(backup_app))}",
            f"LSREGISTER={shlex.quote(lsregister)}",
            "",
            'while kill -0 "$PID" 2>/dev/null; do',
            "    sleep 0.2",
            "done",
            "",
            'rm -rf "$BACKUP"',
            'mv "$TARGET" "$BACKUP"',
            'if ! mv "$STAGED" "$TARGET"; then',
            '    mv "$BACKUP" "$TARGET"',
            "    exit 1",
            "fi",
            'rm -rf "$BACKUP"',
            'if [ -x "$LSREGISTER" ]; then',
            '    "$LSREGISTER" -f "$TARGET" || true',
            "fi",
            'open "$TARGET"',
            "",
        ]
    )
    script_path.write_text(script_content, encoding="utf-8")
    script_path.chmod(0o755)
    return script_path


def apply_staged_update_and_restart(staged_app: Path, target_app: Path) -> None:
    """Spawn the detached swap script and request clean desktop app shutdown."""
    import desktop_app

    script_path = build_apply_script(staged_app, target_app, pid=os.getpid())
    subprocess.Popen(  # nosec B603
        ["/bin/bash", str(script_path)],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    desktop_app.request_shutdown()
