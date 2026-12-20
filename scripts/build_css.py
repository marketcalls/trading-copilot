"""Build app/static/css/app.css with the Tailwind standalone CLI.

Cross-platform: picks the right binary for this OS and CPU, downloads the
pinned release into tools/ when missing (tools/ is gitignored), then runs it.
No Node.js is needed.

Usage:
    uv run python scripts/build_css.py [--watch] [--no-minify]
"""

from __future__ import annotations

import argparse
import platform
import stat
import subprocess
import sys
import urllib.request
from pathlib import Path

TAILWIND_VERSION = "v3.4.17"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = PROJECT_ROOT / "tools"
CONFIG = PROJECT_ROOT / "tailwind" / "tailwind.config.js"
INPUT = PROJECT_ROOT / "tailwind" / "input.css"
OUTPUT = PROJECT_ROOT / "app" / "static" / "css" / "app.css"
RELEASE_URL = "https://github.com/tailwindlabs/tailwindcss/releases/download/{version}/{asset}"


def _asset_name() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "x64"
    if system == "windows":
        return f"tailwindcss-windows-{arch}.exe"
    if system == "darwin":
        return f"tailwindcss-macos-{arch}"
    if system == "linux":
        return f"tailwindcss-linux-{arch}"
    raise SystemExit(f"Unsupported platform: {system} {machine}")


def binary_path() -> Path:
    name = "tailwindcss.exe" if platform.system() == "Windows" else "tailwindcss"
    return TOOLS_DIR / name


def ensure_binary() -> Path:
    path = binary_path()
    if path.exists():
        return path
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    url = RELEASE_URL.format(version=TAILWIND_VERSION, asset=_asset_name())
    print(f"Downloading Tailwind CLI {TAILWIND_VERSION} from {url}")
    tmp = path.with_suffix(path.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as response, tmp.open("wb") as out:  # noqa: S310
        while chunk := response.read(1024 * 1024):
            out.write(chunk)
    tmp.replace(path)
    if platform.system() != "Windows":
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Tailwind CSS.")
    parser.add_argument("--watch", action="store_true", help="Rebuild on template changes.")
    parser.add_argument("--no-minify", action="store_true", help="Readable output for debugging.")
    args = parser.parse_args(argv)

    cmd = [str(ensure_binary()), "-c", str(CONFIG), "-i", str(INPUT), "-o", str(OUTPUT)]
    if not args.no_minify:
        cmd.append("--minify")
    if args.watch:
        cmd.append("--watch")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    return subprocess.call(cmd, cwd=PROJECT_ROOT)  # noqa: S603  (fixed local binary)


if __name__ == "__main__":
    sys.exit(main())
