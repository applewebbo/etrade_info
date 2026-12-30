import html
import json
import subprocess
import threading
import zipfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import time_machine
from django.test import Client

import desktop_app
import updater


@contextmanager
def _test_server(handler_cls):
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def _make_valid_app_zip(zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Etrade Portfolio.app/Contents/Info.plist", "<plist/>")
        zf.writestr(
            "Etrade Portfolio.app/Contents/MacOS/Etrade Portfolio",
            "#!/bin/bash\necho ok\n",
        )


def test_parse_version():
    assert updater.parse_version("2026.2") > updater.parse_version("2026.1")
    assert updater.parse_version("v2026.2.1") > updater.parse_version("2026.2")
    assert updater.parse_version("v2026.1") == updater.parse_version("2026.1")
    assert updater.parse_version("non-numeric") == ()


def test_check_for_update_detects_newer_release_and_caches(tmp_path):
    calls = {"count": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls["count"] += 1
            payload = {
                "tag_name": "2099.1",
                "html_url": "https://github.com/applewebbo/etrade_info/releases/tag/2099.1",
                "assets": [
                    {
                        "name": "EtradePortfolio-macOS.zip",
                        "browser_download_url": "http://127.0.0.1/EtradePortfolio-macOS.zip",
                    }
                ],
            }
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    with _test_server(Handler) as base_url:
        t0 = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
        with time_machine.travel(t0, tick=False) as traveller:
            info = updater.check_for_update(
                current_version="2026.3",
                data_dir=tmp_path,
                api_url=f"{base_url}/releases/latest",
            )
            assert info is not None
            assert info.update_available is True
            assert info.latest_version == "2099.1"
            assert info.download_url == "http://127.0.0.1/EtradePortfolio-macOS.zip"
            assert calls["count"] == 1

            # Cached within TTL -> no extra HTTP call
            cached = updater.check_for_update(
                current_version="2026.3",
                data_dir=tmp_path,
                api_url=f"{base_url}/releases/latest",
            )
            assert cached is not None
            assert cached.latest_version == "2099.1"
            assert calls["count"] == 1

            # Advance past 6h TTL -> refreshes
            traveller.move_to(t0 + timedelta(hours=7))
            refreshed = updater.check_for_update(
                current_version="2099.1",
                data_dir=tmp_path,
                api_url=f"{base_url}/releases/latest",
            )
            assert refreshed is not None
            assert refreshed.update_available is False
            assert calls["count"] == 2


def test_check_for_update_offline_returns_none(tmp_path):
    info = updater.check_for_update(
        current_version="2026.3",
        data_dir=tmp_path,
        api_url="http://127.0.0.1:9/unreachable",
        timeout=0.1,
    )
    assert info is None


def test_download_and_stage_update_valid_and_invalid(tmp_path):
    valid_zip = tmp_path / "valid.zip"
    _make_valid_app_zip(valid_zip)
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("Other.txt", "nope")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = valid_zip.read_bytes() if self.path == "/valid.zip" else bad_zip.read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            return

    with _test_server(Handler) as base_url:
        staging_root = tmp_path / "updates"
        staged_app = updater.download_and_stage_update(
            f"{base_url}/valid.zip",
            staging_root=staging_root,
        )
        assert staged_app.is_dir()
        assert (staged_app / "Contents" / "MacOS" / "Etrade Portfolio").is_file()

        with pytest.raises(updater.UpdateError, match="Etrade Portfolio.app"):
            updater.download_and_stage_update(
                f"{base_url}/bad.zip",
                staging_root=staging_root,
            )


def test_build_apply_script_validates_target_and_writes_script(tmp_path):
    staged = tmp_path / "staged" / "Etrade Portfolio.app"
    (staged / "Contents" / "MacOS").mkdir(parents=True)
    (staged / "Contents" / "MacOS" / "Etrade Portfolio").write_text(
        "#!/bin/bash\n", encoding="utf-8"
    )

    not_a_bundle = tmp_path / "plain_dir"
    not_a_bundle.mkdir()
    with pytest.raises(updater.UpdateError, match=".app"):
        updater.build_apply_script(staged, not_a_bundle, pid=12345, script_dir=tmp_path)

    target_app = tmp_path / "Applications" / "Etrade Portfolio.app"
    target_app.mkdir(parents=True)
    script_path = updater.build_apply_script(staged, target_app, pid=12345, script_dir=tmp_path)
    assert script_path.is_file()
    assert script_path.stat().st_mode & 0o111
    content = script_path.read_text(encoding="utf-8")
    assert "12345" in content
    assert str(target_app) in content
    assert "lsregister" in content
    assert '"$LSREGISTER" -f "$TARGET"' in content
    assert 'open "$TARGET"' in content
    assert "open -n" not in content


def test_get_app_bundle_path_and_corrupt_cache(tmp_path, monkeypatch):
    monkeypatch.delenv("ETRADE_APP_BUNDLE", raising=False)
    assert updater.get_app_bundle_path() is None

    not_bundle = tmp_path / "folder"
    not_bundle.mkdir()
    monkeypatch.setenv("ETRADE_APP_BUNDLE", str(not_bundle))
    assert updater.get_app_bundle_path() is None

    app_bundle = tmp_path / "Etrade Portfolio.app"
    app_bundle.mkdir()
    monkeypatch.setenv("ETRADE_APP_BUNDLE", str(app_bundle))
    assert updater.get_app_bundle_path() == app_bundle

    cache_file = tmp_path / "update_check.json"
    cache_file.write_text("{bad json", encoding="utf-8")
    assert updater.get_cached_update_info(current_version="2026.3", data_dir=tmp_path) is None

    cache_file.write_text(json.dumps({"latest_version": ""}), encoding="utf-8")
    assert updater.get_cached_update_info(current_version="2026.3", data_dir=tmp_path) is None


def test_check_for_update_handles_corrupt_cache_and_empty_tag(tmp_path):
    cache_file = tmp_path / "update_check.json"
    cache_file.write_text("{corrupt", encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"tag_name": "", "assets": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    with _test_server(Handler) as base_url:
        assert (
            updater.check_for_update(
                current_version="2026.3",
                data_dir=tmp_path,
                api_url=f"{base_url}/releases/latest",
            )
            is None
        )


def test_download_and_stage_update_network_and_bad_zip_errors(tmp_path):
    with pytest.raises(updater.UpdateError, match="Download failed"):
        updater.download_and_stage_update(
            "http://127.0.0.1:9/missing.zip",
            staging_root=tmp_path / "updates",
            timeout=0.1,
        )

    not_a_zip = tmp_path / "not_a_zip.bin"
    not_a_zip.write_bytes(b"not a zip archive")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = not_a_zip.read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            return

    with _test_server(Handler) as base_url:
        with pytest.raises(updater.UpdateError, match="Invalid update archive"):
            updater.download_and_stage_update(
                f"{base_url}/not_a_zip.bin",
                staging_root=tmp_path / "updates",
            )


def test_apply_staged_update_and_restart_spawns_helper_and_exits(tmp_path, monkeypatch):
    monkeypatch.setenv("ETRADE_DATA_DIR", str(tmp_path))
    staged = tmp_path / "staged" / "Etrade Portfolio.app"
    (staged / "Contents" / "MacOS").mkdir(parents=True)
    (staged / "Contents" / "MacOS" / "Etrade Portfolio").write_text(
        "#!/bin/bash\n", encoding="utf-8"
    )
    target = tmp_path / "Applications" / "Etrade Portfolio.app"
    target.mkdir(parents=True)

    spawned = {}
    shutdown_called = {"ok": False}

    def fake_popen(cmd, **kwargs):
        spawned["cmd"] = cmd
        return None

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        desktop_app, "request_shutdown", lambda: shutdown_called.__setitem__("ok", True)
    )

    updater.apply_staged_update_and_restart(staged, target)
    assert spawned["cmd"][0] == "/bin/bash"
    assert shutdown_called["ok"] is True


@pytest.mark.django_db
def test_update_endpoints_and_banner(tmp_path, monkeypatch):
    monkeypatch.setenv("ETRADE_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ETRADE_APP_BUNDLE", raising=False)

    cache_file = tmp_path / "update_check.json"
    cache_file.write_text(
        json.dumps(
            {
                "checked_at": datetime.now(UTC).isoformat(),
                "latest_version": "2099.1",
                "release_url": "https://github.com/applewebbo/etrade_info/releases/tag/2099.1",
                "download_url": "https://github.com/applewebbo/etrade_info/releases/download/2099.1/EtradePortfolio-macOS.zip",
            }
        ),
        encoding="utf-8",
    )

    client = Client()
    resp = client.get("/novita/")
    assert resp.status_code == 200
    assert "2099.1" in resp.content.decode("utf-8")

    apply_resp = client.post("/update/apply/")
    assert apply_resp.status_code == 400


@pytest.mark.django_db
def test_update_check_and_apply_views_all_branches(tmp_path, monkeypatch):
    monkeypatch.setenv("ETRADE_DATA_DIR", str(tmp_path))
    client = Client()

    monkeypatch.setattr(updater, "check_for_update", lambda force=True: None)
    resp_err = client.post("/update/check/")
    assert resp_err.status_code == 503

    info_no_update = updater.UpdateInfo(
        current_version="2026.3",
        latest_version="2026.3",
        release_url="https://example.com",
        download_url=None,
        update_available=False,
    )
    monkeypatch.setattr(updater, "check_for_update", lambda force=True: info_no_update)
    resp_ok = client.post("/update/check/")
    assert resp_ok.status_code == 200
    assert resp_ok.json()["update_available"] is False

    bundle = tmp_path / "Etrade Portfolio.app"
    bundle.mkdir()
    monkeypatch.setenv("ETRADE_APP_BUNDLE", str(bundle))

    # No update available -> 400
    resp_none = client.post("/update/apply/")
    assert resp_none.status_code == 400

    info_with_update = updater.UpdateInfo(
        current_version="2026.3",
        latest_version="2099.1",
        release_url="https://example.com",
        download_url="https://example.com/EtradePortfolio-macOS.zip",
        update_available=True,
    )
    monkeypatch.setattr(updater, "check_for_update", lambda force=True: info_with_update)

    def raise_update_error(_url):
        raise updater.UpdateError("boom")

    monkeypatch.setattr(updater, "download_and_stage_update", raise_update_error)
    resp_fail = client.post("/update/apply/")
    assert resp_fail.status_code == 502

    monkeypatch.setattr(updater, "download_and_stage_update", lambda _url: tmp_path / "staged")
    monkeypatch.setattr(updater, "apply_staged_update_and_restart", lambda _s, _t: None)
    resp_apply_ok = client.post("/update/apply/")
    assert resp_apply_ok.status_code == 200
    assert resp_apply_ok.json()["restarting"] is True


@pytest.mark.django_db
def test_whats_new_banner_and_dismiss(tmp_path, monkeypatch):
    from releases import RELEASES

    monkeypatch.setenv("ETRADE_DATA_DIR", str(tmp_path))
    current = RELEASES[0]["version"]

    # Fresh or upgraded install without last_seen_version shows latest release notes
    assert updater.get_whats_new_release() == RELEASES[0]

    # Older seen version also shows latest release notes
    seen_file = tmp_path / "last_seen_version"
    seen_file.write_text("2026.1\n", encoding="utf-8")
    assert updater.get_whats_new_release() == RELEASES[0]

    client = Client()
    resp = client.get("/novita/")
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert 'id="whats-new-banner"' in body
    assert f"Novità della versione {current}" in body
    assert html.escape(RELEASES[0]["notes"][0]) in body

    # Dismissing persists current version and hides banner
    dismiss_resp = client.post("/update/whats-new/dismiss/")
    assert dismiss_resp.status_code == 200
    assert dismiss_resp.json() == {"ok": True}
    assert seen_file.read_text(encoding="utf-8").strip() == current
    assert updater.get_whats_new_release() is None

    resp_after = client.get("/novita/")
    assert 'id="whats-new-banner"' not in resp_after.content.decode("utf-8")

    # Unparseable last_seen_version falls back safely
    seen_file.write_text("invalid", encoding="utf-8")
    assert updater.get_whats_new_release() == RELEASES[0]

    monkeypatch.setattr(updater, "RELEASES", [])
    assert updater.get_whats_new_release() is None
