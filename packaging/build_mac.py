#!/usr/bin/env python3
"""
Makes dist/Freshet-<version>.dmg, for every Mac: Apple silicon and Intel.

Run this on a Mac, with Python from python.org. It is the one that has both kinds inside;
Homebrew's and Apple's don't.

  python3 -m pip install pyinstaller
  python3 packaging/build_mac.py
"""

import plistlib
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BUILD, DIST = ROOT / "build", ROOT / "dist"
SOURCE = (ROOT / "app" / "freshet.py").read_text(encoding="utf-8")
VERSION = re.search(r'^VERSION = "([\d.]+)"', SOURCE, re.M)[1]
MAC_ID = re.search(r'^MAC_ID = "([\w.]+)"', SOURCE, re.M)[1]
APP = BUILD / "Freshet.app"
WHY = "Freshet saves the downloads you send there."


def run(*command):
    subprocess.run([str(c) for c in command], check=True)


def main():
    if sys.platform != "darwin":
        sys.exit("This only works on a Mac.\n" + __doc__)
    BUILD.mkdir(exist_ok=True)
    DIST.mkdir(exist_ok=True)
    run(sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--log-level=WARN", "--windowed",
        "--name=Freshet", "--icon=%s" % (HERE / "freshet.icns"), "--target-arch=universal2",
        "--osx-bundle-identifier=" + MAC_ID, "--exclude-module=tkinter",
        "--add-data=%s:." % (ROOT / "app" / "window.html"), "--add-data=%s:." % (ROOT / "app" / "guide.html"),
        "--add-data=%s:extension" % (ROOT / "extension"),
        "--distpath=%s" % BUILD, "--workpath=%s" % (BUILD / "work"), "--specpath=%s" % BUILD,
        ROOT / "app" / "freshet.py")

    details = APP / "Contents" / "Info.plist"
    info = plistlib.loads(details.read_bytes())
    info.update({
        "CFBundleShortVersionString": VERSION, "CFBundleVersion": VERSION, "LSMinimumSystemVersion": "11.0",
        "LSUIElement": True,            # its window is a browser window, so it needs no Dock icon
        "NSDownloadsFolderUsageDescription": WHY, "NSDesktopFolderUsageDescription": WHY,
        "NSDocumentsFolderUsageDescription": WHY, "NSRemovableVolumesUsageDescription": WHY,
        "NSNetworkVolumesUsageDescription": WHY})
    details.write_bytes(plistlib.dumps(info))
    # Without an Apple developer account this can't say who made it, only that it is undamaged.
    run("codesign", "--force", "--deep", "--sign", "-", APP)
    run("codesign", "--verify", "--deep", "--strict", APP)

    disk = BUILD / "disk"
    shutil.rmtree(disk, ignore_errors=True)
    disk.mkdir()
    run("ditto", APP, disk / "Freshet.app")
    (disk / "Applications").symlink_to("/Applications")
    made = DIST / ("Freshet-%s.dmg" % VERSION)
    for attempts_left in (4, 3, 2, 1, 0):   # it sometimes says "Resource busy" for a moment
        try:
            run("hdiutil", "create", "-ov", "-volname", "Freshet", "-srcfolder", disk,
                "-fs", "HFS+", "-format", "UDZO", made)
            break
        except subprocess.CalledProcessError:
            if not attempts_left:
                raise
            time.sleep(5)
    print("Made %s (%.1f MB)" % (made, made.stat().st_size / 1e6))


if __name__ == "__main__":
    main()
