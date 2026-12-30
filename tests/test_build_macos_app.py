import plistlib
import subprocess
import zipfile
from pathlib import Path

from releases import RELEASES

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_build_macos_app_creates_valid_bundle_and_zip(tmp_path):
    script = PROJECT_ROOT / "scripts" / "build_macos_app.sh"
    assert script.is_file(), "scripts/build_macos_app.sh must exist"

    out_dir = tmp_path / "dist"
    result = subprocess.run(
        ["bash", str(script), str(out_dir)],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"Build failed:\n{result.stdout}\n{result.stderr}"

    app_dir = out_dir / "Etrade Portfolio.app"
    assert app_dir.is_dir()

    plist_path = app_dir / "Contents" / "Info.plist"
    assert plist_path.is_file()
    with plist_path.open("rb") as fh:
        plist = plistlib.load(fh)
    assert plist["CFBundleName"] == "Etrade Portfolio"
    assert plist["CFBundleIdentifier"] == "com.webbo.etrade-info"
    assert plist["CFBundleShortVersionString"] == RELEASES[0]["version"]
    assert plist["CFBundleExecutable"] == "Etrade Portfolio"

    executable = app_dir / "Contents" / "MacOS" / "Etrade Portfolio"
    assert executable.is_file()
    assert executable.stat().st_mode & 0o111

    icon_file = app_dir / "Contents" / "Resources" / "AppIcon.icns"
    assert icon_file.is_file()
    assert icon_file.stat().st_size > 0

    bundled_app = app_dir / "Contents" / "Resources" / "app"
    assert (bundled_app / "desktop_app.py").is_file()
    assert (bundled_app / "pyproject.toml").is_file()
    assert (bundled_app / "uv.lock").is_file()
    tailwind_css = bundled_app / "static" / "css" / "tailwind.css"
    assert tailwind_css.is_file()
    assert tailwind_css.stat().st_size > 0
    assert not (bundled_app / "db.sqlite3").exists()
    assert not (bundled_app / "conftest.py").exists()

    file_result = subprocess.run(
        ["file", str(executable)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Mach-O universal binary" in file_result.stdout
    assert "arm64" in file_result.stdout
    assert "x86_64" in file_result.stdout

    codesign_result = subprocess.run(
        ["codesign", "--verify", "--strict", str(app_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert codesign_result.returncode == 0, codesign_result.stderr

    setup_script = app_dir / "Contents" / "Resources" / "launch_setup.sh"
    assert setup_script.is_file()
    assert setup_script.stat().st_mode & 0o111
    setup_text = setup_script.read_text(encoding="utf-8")
    assert "tailwind build" not in setup_text
    assert "aprirà automaticamente" in setup_text
    assert "display dialog" in setup_text

    zip_path = out_dir / "EtradePortfolio-macOS.zip"
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
    assert "Etrade Portfolio.app/Contents/MacOS/Etrade Portfolio" in names
    assert "Etrade Portfolio.app/Contents/Resources/launch_setup.sh" in names
    assert "Etrade Portfolio.app/Contents/Info.plist" in names
