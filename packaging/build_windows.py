#!/usr/bin/env python3
"""
Makes dist/Freshet-Setup-<version>.exe, the Windows installer.

  pip install pyinstaller
  Inno Setup from https://jrsoftware.org/isinfo.php (or set ISCC to the path of its ISCC.exe)
  python packaging/build_windows.py
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BUILD, DIST = ROOT / "build", ROOT / "dist"
VERSION = re.search(r'^VERSION = "([\d.]+)"', (ROOT / "app" / "freshet.py").read_text(encoding="utf-8"), re.M)[1]

DETAILS = """VSVersionInfo(
  ffi=FixedFileInfo(filevers=%(n)s, prodvers=%(n)s, mask=0x3f, flags=0, OS=0x40004, fileType=1),
  kids=[StringFileInfo([StringTable("040904B0", [
    StringStruct("FileDescription", "Freshet download manager"), StringStruct("ProductName", "Freshet"),
    StringStruct("FileVersion", "%(v)s"), StringStruct("ProductVersion", "%(v)s"),
    StringStruct("OriginalFilename", "Freshet.exe")])]),
  VarFileInfo([VarStruct("Translation", [1033, 1200])])])
"""


def find_iscc():
    places = [os.environ.get("ISCC"), shutil.which("ISCC")]
    for base in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        for version in ("7", "6"):
            places.append(os.path.join(os.environ.get(base, ""), "Programs" if base == "LOCALAPPDATA" else "",
                                       "Inno Setup " + version, "ISCC.exe"))
    for place in places:
        if place and os.path.isfile(place):
            return place
    sys.exit("Inno Setup wasn't found.\n" + __doc__)


def main():
    iscc = find_iscc()
    BUILD.mkdir(exist_ok=True)
    numbers = tuple((list(map(int, VERSION.split("."))) + [0, 0, 0])[:4])
    details = BUILD / "version.txt"
    details.write_text(DETAILS % {"n": numbers, "v": VERSION}, encoding="utf-8")
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--log-level=WARN",
                    "--windowed", "--name=Freshet", "--icon=%s" % (HERE / "freshet.ico"),
                    "--version-file=%s" % details, "--add-data=%s;." % (ROOT / "app" / "window.html"),
                    "--add-data=%s;." % (ROOT / "app" / "guide.html"),
                    "--distpath=%s" % BUILD, "--workpath=%s" % (BUILD / "work"), "--specpath=%s" % BUILD,
                    str(ROOT / "app" / "freshet.py")], check=True)
    # Beside Freshet.exe, where people can find it from the browser.
    shutil.copytree(ROOT / "extension", BUILD / "Freshet" / "extension", dirs_exist_ok=True)
    subprocess.run([iscc, "/Q", "/DVersion=" + VERSION, "/O" + str(DIST), str(HERE / "freshet.iss")], check=True)
    made = DIST / ("Freshet-Setup-%s.exe" % VERSION)
    print("Made %s (%.1f MB)" % (made, made.stat().st_size / 1e6))


if __name__ == "__main__":
    main()
