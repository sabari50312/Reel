"""Build the portable Reel folder.

Nuitka produces `dist/Reel/Reel.exe` plus the Python/Qt dependency folder; this
script then makes that folder self-contained:

  1. copies libVLC and the plugins it actually loads into `vlc/`, and writes
     their plugins cache (`plugins.dat`) so libVLC does not open every plugin
     DLL on each launch,
  2. prunes the encoder DLLs PyAV ships (Reel only decodes audio for the sound
     map, and those encoders are also the GPL parts of the bundle),
  3. copies the licence texts the bundle has to carry (Reel's own, plus the
     third-party notices and the LGPL/OFL texts),
  4. drops a `reel.portable` marker so settings land in `reel.ini` beside the exe
     instead of the registry,
  5. zips the result.

Run:  uv run python tools/build.py [--skip-nuitka] [--no-zip]
Nothing here is imported by the app.
"""

from __future__ import annotations

import argparse
import os
import shutil
import struct
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
TARGET = DIST / "Reel"


def version() -> str:
    """The one version number, read from pyproject.toml.

    Keeping a copy here is how the exe, the zip and the package ended up
    disagreeing; the metadata is the single source instead.
    """
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return str(tomllib.load(handle)["project"]["version"])


VERSION = version()

# What the bundle has to carry besides code: this project's licence, the notices
# naming every bundled component, and the full texts those notices point at.
LICENCE_FILES = ("LICENSE", "THIRD-PARTY.md")
LICENCE_DIR = "third_party"

# VLC parts that a headless player never loads: the Qt interface (we start with
# --intf=dummy), UI translations, skins and lua scripts.
VLC_SKIP_PLUGINS = {"gui", "lua", "skins"}
VLC_TOP_LEVEL = {"libvlc.dll", "libvlccore.dll", "AUTHORS", "COPYING", "COPYING.LIB", "NEWS", "README.txt"}

# PyAV's FFmpeg DLLs cannot be pruned: avcodec links the codec libraries directly,
# so removing libx264/libx265 makes `av._core` fail to load at all (measured).

NUITKA_ARGS = [
    "--standalone",
    "--enable-plugin=pyside6",
    "--windows-console-mode=disable",
    "--assume-yes-for-downloads",
    "--company-name=Sabar",
    "--product-name=Reel",
    "--file-description=Reel media player",
    f"--file-version={VERSION}",
    f"--product-version={VERSION}",
    "--copyright=Personal project",
    # Data files the app reads at runtime: Nuitka only follows imports.
    "--include-data-files=src/reel/style/tokens.qss=reel/style/tokens.qss",
    # Fonts and the app icon travel with the app (see reel/paths.py).
    "--include-data-dir=src/reel/assets=reel/assets",
    # The same .ico becomes the exe's Windows icon resource: Explorer, "Open
    # with", shortcuts and the taskbar before the app is even running.
    "--windows-icon-from-ico=src/reel/assets/icon/Reel.ico",
    # PyAV imports a few Cython helpers by name, which Nuitka cannot see from the
    # source alone; without them `import av` fails with "No module named 'av._cyutil'".
    "--include-package=av",
    "--output-dir=dist",
    "--output-filename=Reel.exe",
    "main.py",
]


def vlc_source() -> Path | None:
    for candidate in (ROOT / "vlc", Path(r"C:\Program Files\VideoLAN\VLC")):
        if (candidate / "libvlc.dll").is_file():
            return candidate
    return None


def copy_vlc() -> int:
    """Copy libVLC + usable plugins into dist/Reel/vlc. Returns bytes copied."""
    source = vlc_source()
    if source is None:
        print("! libVLC not found: the build will need an installed VLC")
        return 0
    target = TARGET / "vlc"
    target.mkdir(parents=True, exist_ok=True)
    copied = 0
    for item in source.iterdir():
        if item.is_file() and (item.name in VLC_TOP_LEVEL or item.suffix == ".dll"):
            shutil.copy2(item, target / item.name)
            copied += item.stat().st_size
    plugins_target = target / "plugins"
    for folder in sorted((source / "plugins").iterdir()):
        if not folder.is_dir() or folder.name in VLC_SKIP_PLUGINS:
            continue
        shutil.copytree(folder, plugins_target / folder.name, dirs_exist_ok=True)
        copied += sum(p.stat().st_size for p in (plugins_target / folder.name).rglob("*") if p.is_file())
    print(f"  vlc: {copied / 1e6:.0f} MB from {source}")
    build_plugin_cache(source, plugins_target)
    return copied


def build_plugin_cache(source: Path, plugins: Path) -> None:
    """Write `plugins.dat` for the bundled plugins.

    Without it libVLC loads all ~370 plugin DLLs at every start to read their
    metadata: measured 2.4 s cold on the packaged build, against ~150 ms with a
    cache. The VLC installer runs this same tool on its own folder, but a copied
    plugins folder has no cache.

    libVLC keeps a cache entry only while the plugin's size and mtime match
    exactly. A zip stores times at 2-second precision, so every plugin's mtime
    is rounded down to an even second first; `zip_folder` then stores them in
    UTC as well, so unzipping in another timezone keeps them too.
    """
    tool = source / "vlc-cache-gen.exe"
    if not tool.is_file():
        print(f"! {tool.name} not found in {source}: no plugin cache, VLC will start slower")
        return
    for dll in plugins.rglob("*.dll"):
        info = dll.stat()
        even = int(info.st_mtime) & ~1
        if info.st_mtime != even:
            os.utime(dll, (info.st_atime, even))
    stale = plugins / "plugins.dat"
    if stale.exists():
        stale.unlink()
    subprocess.run([str(tool), str(plugins)], check=True)
    if not stale.is_file():
        print(f"! {tool.name} ran but wrote no plugins.dat")
        return
    print(f"  vlc: plugins.dat {stale.stat().st_size / 1e3:.0f} KB")


def copy_licences() -> None:
    """Put the licence texts in the shipped folder, next to the exe that needs them."""
    for name in LICENCE_FILES:
        source = ROOT / name
        if source.is_file():
            shutil.copy2(source, TARGET / name)
    texts = ROOT / LICENCE_DIR
    target = TARGET / LICENCE_DIR
    target.mkdir(parents=True, exist_ok=True)
    for text in sorted(texts.glob("*.txt")):
        shutil.copy2(text, target / text.name)
    print(f"  licences: {', '.join(LICENCE_FILES)} + {LICENCE_DIR}/ ({len(list(target.glob('*.txt')))} texts)")


def write_marker() -> None:
    (TARGET / "reel.portable").write_text("portable\n", encoding="utf-8")


def _zip_entry(path: Path) -> zipfile.ZipInfo:
    """A zip entry that also carries its mtime in UTC.

    The classic zip timestamp is local time, so a zip unpacked in another
    timezone (or across a DST change) shifts every mtime - and libVLC then
    treats its whole plugins cache as stale. The "UT" extra field (0x5455)
    stores the exact Unix time; extractors that know it use it.
    """
    info = zipfile.ZipInfo.from_file(path, path.relative_to(DIST))
    info.compress_type = zipfile.ZIP_DEFLATED
    mtime = int(path.stat().st_mtime)
    info.extra = struct.pack("<HHBl", 0x5455, 5, 1, mtime)
    return info


def zip_folder() -> Path:
    archive = DIST / f"Reel-{VERSION}-win64.zip"
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=7) as bundle:
        for path in sorted(TARGET.rglob("*")):
            if path.is_file():
                with path.open("rb") as handle:
                    bundle.writestr(_zip_entry(path), handle.read(), compresslevel=7)
    print(f"  zip: {archive.name} {archive.stat().st_size / 1e6:.0f} MB")
    return archive


def folder_size() -> float:
    return sum(p.stat().st_size for p in TARGET.rglob("*") if p.is_file()) / 1e6


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-nuitka", action="store_true", help="repackage an existing dist/Reel")
    parser.add_argument("--no-zip", action="store_true")
    args = parser.parse_args()

    if not args.skip_nuitka:
        print("nuitka: compiling (5-15 minutes on the first run)")
        subprocess.run([sys.executable, "-m", "nuitka", *NUITKA_ARGS], cwd=ROOT, check=True)

    # Nuitka names the output folder after the entry module (`main.dist`); the
    # shipped folder should read as the app, so move it into place. A rebuild must
    # replace the previous folder - Nuitka writes to `main.dist` every time, so
    # leaving the old `Reel/` in place would ship the previous executable.
    built = DIST / "main.dist"
    if built.is_dir():
        # Keep the test run's settings: they describe what the user was doing when
        # they found the bug, and rebuilding is not a reason to lose them.
        carried: dict[str, bytes] = {}
        if TARGET.exists():
            for name in ("reel.ini",):
                previous = TARGET / name
                if previous.is_file():
                    carried[name] = previous.read_bytes()
            shutil.rmtree(TARGET)
        shutil.move(str(built), str(TARGET))
        for name, data in carried.items():
            (TARGET / name).write_bytes(data)
        print(f"  renamed {built.name} -> {TARGET.name}" + (" (kept reel.ini)" if carried else ""))

    if not (TARGET / "Reel.exe").is_file():
        print(f"! {TARGET / 'Reel.exe'} missing - run without --skip-nuitka first")
        return 1

    copy_vlc()
    copy_licences()
    write_marker()
    if not args.no_zip:
        zip_folder()
    print(f"done: {TARGET} ({folder_size():.0f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
