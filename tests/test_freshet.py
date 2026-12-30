#!/usr/bin/env python3
"""
Runs the real app against an awkward web server on this computer.

  python tests/test_freshet.py            everything
  python tests/test_freshet.py Resume     one group

Uses temporary settings and folders, never your own. FRESHET_ONLINE=1 adds one small download
from a real HTTPS site. TEST_APP tests a packaged
program instead: the path of Freshet.exe, or of Freshet.app/Contents/MacOS/Freshet.
"""

import hashlib
import http.client
import importlib.util
import json
import os
import plistlib
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app" / "freshet.py"
EXE = os.environ.get("TEST_APP")        # test this packaged program instead of the Python file
RUN = [EXE] if EXE else [sys.executable, str(APP)]
spec = importlib.util.spec_from_file_location("freshet", APP)
freshet = importlib.util.module_from_spec(spec)
spec.loader.exec_module(freshet)

DATA = random.Random(1).randbytes(12 * 1024 * 1024)
DATA2 = random.Random(2).randbytes(12 * 1024 * 1024)
ETAGS = {id(d): '"%s"' % hashlib.md5(d).hexdigest() for d in (DATA, DATA2)}
PAUSES = {"/slow.bin": 0.04, "/swap.bin": 0.04, "/kill.bin": 0.08}      # after every 32 KB
ONLINE = os.environ.get("FRESHET_ONLINE") == "1"


# ------------------------------------------------------------------------- the awkward server

class Site(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        path, site = self.path.split("?")[0], self.server
        self.close_connection = True
        with site.lock:
            site.busy += 1
            site.peak = max(site.peak, site.busy)
            site.log.append((path, self.headers.get("Cookie"), self.headers.get("Range")))
            busy = site.busy
        try:
            self.serve(path, busy)
        except OSError:
            pass
        finally:
            with site.lock:
                site.busy -= 1

    def head(self, code, length=0, **headers):
        self.send_response(code)
        if length is not None:
            self.send_header("Content-Length", str(length))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()

    def serve(self, path, busy):
        if path == "/missing.bin":
            return self.head(404)
        if path == "/capped.bin" and busy > 2:
            return self.head(503)
        if path == "/away.bin":
            return self.head(302, Location="http://localhost:%d/landed.bin" % self.server.server_port)
        if path == "/empty.txt":
            return self.head(200)
        if path == "/chunked.bin":
            self.head(200, None, Transfer_Encoding="chunked")
            for i in range(0, len(DATA), 65536):
                piece = DATA[i:i + 65536]
                self.wfile.write(b"%x\r\n" % len(piece) + piece + b"\r\n")
            return self.wfile.write(b"0\r\n\r\n")

        data = DATA2 if path == "/swap.bin" and self.server.swapped else DATA
        etag, headers = ETAGS[id(data)], {}
        wanted = re.match(r"bytes=(\d+)-(\d+)$", self.headers.get("Range", ""))
        if self.headers.get("If-Range") not in (None, etag) or path == "/noranges.bin":
            wanted = None
        first, last = 0, len(data) - 1
        if wanted:
            first, last = int(wanted[1]), min(int(wanted[2]), last)
            headers["Content_Range"] = "bytes %d-%d/%d" % (first, last, len(data))
        if path == "/named":
            headers["Content_Disposition"] = ("attachment; filename*=UTF-8''"
                                              "r%C3%A9sum%C3%A9%20%E6%97%A5%E6%9C%AC.pdf")
        if path == "/evil":
            headers["Content_Disposition"] = 'attachment; filename="..\\\\..\\\\../../CON.txt"'
        self.head(206 if wanted else 200, last - first + 1, ETag=etag, **headers)
        sent = 0
        for i in range(first, last + 1, 32768):
            sent += self.wfile.write(data[i:min(i + 32768, last + 1)])
            time.sleep(PAUSES.get(path, 0))
            if path == "/flaky.bin" and sent >= 700_000:
                return self.connection.shutdown(socket.SHUT_RDWR)


def start_site(handler=Site):
    site = freshet.Server(("127.0.0.1", 0), handler)
    site.lock, site.busy, site.peak, site.log, site.swapped = threading.Lock(), 0, 0, [], False
    site.url = "http://127.0.0.1:%d" % site.server_port
    threading.Thread(target=site.serve_forever, daemon=True).start()
    return site


# ----------------------------------------------------------------------------- driving the app

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class App:
    """A copy of Freshet with its own settings folder and port."""
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __init__(self, work, env=None):
        self.work, self.home, self.folder = work, work / "home", work / "downloads"
        self.port, self.proc = free_port(), None
        self.home.mkdir(parents=True)
        self.errors = work / "errors.txt"
        self.settings = {"port": self.port, "folder": str(self.folder), "token": "tok",
                         "ask": False}
        (self.home / "config.json").write_text(json.dumps(self.settings), encoding="utf-8")
        self.env = {**os.environ, "FRESHET_HOME": str(self.home), **(env or {})}

    def start(self):
        with open(self.errors, "a") as errors:
            self.proc = subprocess.Popen([*RUN, "--no-window"], env=self.env,
                                         stdout=subprocess.DEVNULL, stderr=errors)
        self.wait_until_up()
        return self

    def wait_until_up(self):
        for _ in range(150):
            try:
                return self.api("state")
            except OSError:
                time.sleep(0.1)
        raise AssertionError("The app didn't start: "
                             + (self.errors.read_text() if self.errors.exists() else "no message"))

    def command(self, *args):
        return subprocess.run([*RUN, "--no-window", *args], env=self.env,
                              timeout=30, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)

    def api(self, path, body=None, token="tok", **headers):
        req = urllib.request.Request("http://127.0.0.1:%d/api/%s" % (self.port, path),
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Token": token, **headers})
        try:
            with self.local.open(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    @property
    def items(self):
        return self.api("state")[1]["items"]

    def get(self, id_):
        return next(d for d in self.items if d["id"] == id_)

    def add(self, url, **extra):
        code, reply = self.api("add", {"urls": [url], **extra})
        assert code == 200, reply
        return reply["added"][0]

    def act(self, name, id_=None):
        code, reply = self.api("action", {"name": name, "id": id_})
        assert code == 200, reply

    def wait(self, id_, *wanted, seconds=60):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            d = self.get(id_)
            if d["status"] in wanted:
                return d
            if d["status"] == "error":
                raise AssertionError("The download failed: " + d["error"])
            time.sleep(0.1)
        raise AssertionError("Still %(status)s after a long wait, %(done)s of %(size)s" % d)

    def wait_for_bytes(self, id_, count):
        end = time.monotonic() + 30
        while self.get(id_)["done"] < count:
            assert time.monotonic() < end, "The download never got going"
            time.sleep(0.05)

    def quit(self):
        self.api("quit", {})
        return self.proc.wait(20)


class AppCase(unittest.TestCase):
    ENV = {}

    @classmethod
    def setUpClass(cls):
        cls.work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        cls.addClassCleanup(shutil.rmtree, cls.work, ignore_errors=True)
        cls.site = start_site()
        cls.addClassCleanup(cls.site.server_close)
        cls.addClassCleanup(cls.site.shutdown)
        cls.app = App(cls.work / "app", cls.ENV)
        cls.addClassCleanup(lambda: cls.app.proc and cls.app.proc.poll() is None and cls.app.proc.kill())
        cls.app.start()

    @classmethod
    def tearDownClass(cls):
        code, errors = cls.app.quit(), cls.app.errors.read_text()
        assert code == 0 and not errors, "The app ended with %s: %s" % (code, errors)

    def assertGood(self, d, data=DATA):
        path = Path(d["folder"]) / d["name"]
        self.assertTrue(path.read_bytes() == data, "the content differs")
        self.assertFalse(Path(str(path) + freshet.PART).exists(), "a partial file was left behind")
        return path

    def download(self, path, data=DATA, **extra):
        return self.assertGood(self.app.wait(self.app.add(self.site.url + path, **extra), "done"), data)


# ---------------------------------------------------------------------------------- the tests

class Files(AppCase):
    def test_several_connections_and_checksum(self):
        self.download("/file.zip", sha256=hashlib.sha256(DATA).hexdigest())
        self.assertGreater(self.site.peak, 2)

    def test_wrong_checksum_is_not_kept(self):
        d = self.app.wait(self.app.add(self.site.url + "/sum.bin", sha256="0" * 64), "error")
        self.assertIn("checksum", d["error"])
        self.assertFalse((Path(d["folder"]) / d["name"]).exists())

    def test_server_without_ranges(self):
        self.download("/noranges.bin")

    def test_unknown_size(self):
        self.download("/chunked.bin")

    def test_empty_file(self):
        self.download("/empty.txt", b"")

    def test_same_name_twice(self):
        self.assertEqual([self.download("/twice.zip").name for _ in range(2)],
                         ["twice.zip", "twice (1).zip"])

    def test_unicode_name(self):
        self.assertEqual(self.download("/named").name, "r\u00e9sum\u00e9 \u65e5\u672c.pdf")

    def test_hostile_name_stays_in_the_folder(self):
        path = self.download("/evil")
        self.assertEqual(path.name, "_CON.txt")
        self.assertIn(self.app.folder.resolve(), path.resolve().parents)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_marked_for_smartscreen(self):
        path = self.download("/mark.exe")
        self.assertIn("ZoneId=3", Path(str(path) + ":Zone.Identifier").read_text())

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_marked_for_gatekeeper(self):
        mark = subprocess.check_output(["/usr/bin/xattr", "-p", "com.apple.quarantine",
                                        str(self.download("/mark.dmg"))])
        self.assertTrue(mark.startswith(b"0081;"), mark)


class Network(AppCase):
    def test_dropped_connections(self):
        self.download("/flaky.bin")

    def test_server_that_caps_connections(self):
        self.download("/capped.bin")

    def test_missing_file(self):
        self.assertIn("404", self.app.wait(self.app.add(self.site.url + "/missing.bin"), "error")["error"])

    def test_cookies_stay_on_their_site(self):
        code, reply = self.app.api("capture", {"url": self.site.url + "/away.bin", "cookie": "secret=1"})
        self.assertEqual(code, 200, reply)
        self.assertGood(self.app.wait(reply["added"][0], "done"))
        sent = {path: [c for p, c, _ in self.site.log if p == path] for path in ("/away.bin", "/landed.bin")}
        self.assertEqual(sent["/away.bin"][0], "secret=1")
        self.assertTrue(sent["/landed.bin"])
        self.assertFalse(any(sent["/landed.bin"]), "the cookie leaked to another site")

    def test_speed_limit(self):
        self.app.api("settings", {"speed_limit_kb": 4096})
        try:
            began = time.monotonic()
            self.download("/limited.bin")
            took = time.monotonic() - began
        finally:
            self.app.api("settings", {"speed_limit_kb": 0})
        self.assertGreater(took, 2)             # 12 MB at 4 MB/s should take about 3 s
        self.assertLess(took, 10)


class Resume(AppCase):
    def test_pause_and_resume(self):
        id_ = self.app.add(self.site.url + "/slow.bin")
        self.app.wait_for_bytes(id_, 1_000_000)
        self.app.act("pause", id_)
        time.sleep(0.5)
        before = self.app.get(id_)
        time.sleep(1)
        after = self.app.get(id_)
        self.assertEqual((after["status"], after["done"]), ("paused", before["done"]))
        self.app.act("resume", id_)
        self.assertGood(self.app.wait(id_, "done"))

    def test_continues_after_being_killed(self):
        id_ = self.app.add(self.site.url + "/kill.bin")
        end = time.monotonic() + 30
        while True:                             # until some progress has been saved to disk
            saved = freshet.read_json(self.app.home / "downloads.json", [])
            if any(s[1] > s[0] for d in saved if d["id"] == id_ for s in d["segments"]):
                break
            self.assertLess(time.monotonic(), end, "progress was never saved")
            time.sleep(0.1)
        self.app.proc.kill()
        self.app.proc.wait()
        asked_before = len(self.site.log)
        self.app.start()
        self.assertGood(self.app.wait(id_, "done"))
        first = [r for p, _, r in self.site.log[asked_before:] if p == "/kill.bin"]
        self.assertNotIn("bytes=0-0", first, "it started over instead of continuing")

    def test_never_mixes_two_versions_of_a_file(self):
        id_ = self.app.add(self.site.url + "/swap.bin")
        self.app.wait_for_bytes(id_, 1_000_000)
        self.app.act("pause", id_)
        time.sleep(0.5)
        self.site.swapped = True
        self.app.act("resume", id_)
        self.assertIn("changed", self.app.wait(id_, "error")["error"])
        self.app.act("resume", id_)
        self.assertGood(self.app.wait(id_, "done"), DATA2)


class Requests(AppCase):
    def test_window_page(self):
        with App.local.open("http://127.0.0.1:%d/" % self.app.port, timeout=10) as r:
            self.assertIn("<title>Freshet</title>", r.read().decode("utf-8"))

    def test_window_closed_before_the_answer(self):
        now = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)      # hang up without a goodbye
        for _ in range(20):
            with socket.create_connection(("127.0.0.1", self.app.port), timeout=10) as window:
                window.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, now)
                window.sendall(b"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nX-Token: tok\r\n\r\n"
                               % self.app.port)
        self.assertEqual(self.app.api("state")[0], 200)
        time.sleep(0.5)
        self.assertEqual(self.app.errors.read_text(), "")

    def test_setup_guide(self):
        with App.local.open("http://127.0.0.1:%d/guide" % self.app.port, timeout=10) as r:
            self.assertIn("Add Freshet to your browser", r.read().decode("utf-8"))
        guide = self.app.api("guide")[1]
        self.assertFalse(guide["connected"])
        self.assertTrue((Path(guide["folder"]) / "manifest.json").exists(), guide["folder"])
        self.app.api("state?extension", token="bad")
        self.assertFalse(self.app.api("guide")[1]["connected"])
        self.app.api("state?extension")
        self.assertTrue(self.app.api("guide")[1]["connected"])

    def test_token_and_host_are_checked(self):
        self.assertEqual(self.app.api("state", token="bad")[0], 401)
        self.assertEqual(self.app.api("state", Host="evil.example")[0], 403)

    def test_wrong_key_gets_a_clear_answer(self):
        for _ in range(20):
            try:
                code = self.app.api("capture", {"url": "http://x/", "cookie": "c" * 60000}, token="bad")[0]
            except (OSError, http.client.HTTPException) as e:
                self.fail("the connection broke instead of answering 401: %r" % e)
            self.assertEqual(code, 401)

    def test_one_bad_link_queues_nothing(self):
        before = len(self.app.items)
        code, reply = self.app.api("add", {"urls": [self.site.url + "/a.bin", "ftp://nope/x"]})
        self.assertEqual(code, 400)
        self.assertIn("ftp://nope/x", reply["error"])
        self.assertEqual(len(self.app.items), before)

    def test_several_links_at_once(self):
        code, reply = self.app.api("add", {"urls": [self.site.url + "/a.bin", self.site.url + "/b.bin"]})
        self.assertEqual((code, len(reply["added"])), (200, 2))
        for id_ in reply["added"]:
            self.assertGood(self.app.wait(id_, "done"))

    def test_second_copy_hands_its_links_over(self):
        before = len(self.app.items)
        self.assertEqual(self.app.command(self.site.url + "/second.bin").returncode, 0)
        self.assertEqual(len(self.app.items), before + 1)
        self.assertGood(self.app.wait(self.app.items[-1]["id"], "done"))

    @unittest.skipIf(EXE, "without a console this is a message box")
    def test_second_copy_explains_a_bad_link(self):
        done = self.app.command("ftp://nope/x")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("isn't an http or https link", done.stderr)


class StartedTwice(unittest.TestCase):
    def test_at_the_same_moment(self):
        """The installer can start the app and the guide together, before any settings exist."""
        work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        app = App(work / "app", {"FRESHET_BROWSER": sys.executable})      # nothing appears
        app.settings.pop("token")
        (app.home / "config.json").write_text(json.dumps(app.settings), encoding="utf-8")
        copies = [subprocess.Popen([*RUN, option], env=app.env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL) for option in ("--no-window", "--setup-extension")]
        for copy in copies:
            self.addCleanup(lambda copy=copy: copy.poll() is None and copy.kill())
            threading.Thread(target=copy.wait, daemon=True).start()     # so it really disappears
        end = time.monotonic() + 20
        while all(copy.poll() is None for copy in copies) and time.monotonic() < end:
            time.sleep(0.1)
        self.assertEqual(sorted(copy.poll() is None for copy in copies), [False, True])
        self.assertEqual([copy.poll() for copy in copies if copy.poll() is not None], [0])
        self.assertEqual(app.command("--quit").returncode, 0)


class Quit(unittest.TestCase):
    def test_from_the_command_line(self):
        work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        app = App(work / "app")
        self.assertEqual(app.command("--quit").returncode, 0, "nothing was running")
        app.start()
        self.addCleanup(lambda: app.proc.poll() is None and app.proc.kill())
        threading.Thread(target=app.proc.wait, daemon=True).start()     # so it really disappears
        self.assertEqual(app.command("--quit").returncode, 0)
        self.assertEqual(app.proc.wait(1), 0)


@unittest.skipUnless(os.name == "nt", "Windows only")
class WindowsFolderWindow(AppCase):
    """Opens the real folder window for a moment and presses its buttons."""

    def pick(self, start, button):
        import ctypes
        user32, answers = ctypes.WinDLL("user32"), []
        user32.FindWindowW.restype = ctypes.c_void_p
        asking = threading.Thread(target=lambda: answers.append(self.app.api("pick", {"folder": str(start)})))
        asking.start()
        window, end = None, time.monotonic() + 20
        while not window and time.monotonic() < end:
            time.sleep(0.2)
            window = user32.FindWindowW(None, "Choose where to save")
        self.assertTrue(window, "no folder window appeared")
        time.sleep(1)
        user32.PostMessageW(ctypes.c_void_p(window), 0x111, button, None)
        asking.join(10)
        return answers[0]

    def test_choose_and_cancel(self):
        folder = (self.work / "f\u00f6lder \u65e5\u672c").resolve()
        folder.mkdir()
        self.assertEqual(self.pick(folder / "not" / "made yet", 1), (200, {"folder": str(folder)}))
        self.assertEqual(self.pick(folder, 2), (200, {"folder": ""}))


class Asking(AppCase):
    """Downloads that wait to be told where to go."""

    # Should a window be opened after all, this isn't a browser and nothing appears.
    ENV = {"FRESHET_BROWSER": sys.executable}

    def setUp(self):
        self.app.api("settings", {"ask": True})

    def capture(self, path):
        code, reply = self.app.api("capture", {"url": self.site.url + path})
        self.assertEqual(code, 200, reply)
        return self.app.get(reply["added"][0])

    def test_saved_where_told(self):
        d = self.capture("/choose.zip")
        self.assertEqual((d["status"], d["size"]), ("asking", len(DATA)))
        self.assertEqual(Path(d["folder"]), self.app.folder / "Archives")
        time.sleep(1)
        self.assertEqual(self.app.get(d["id"])["status"], "asking", "it started without an answer")
        chosen = self.work / "my f\u00f6lder" / "new"
        code, reply = self.app.api("place", {"id": d["id"], "folder": str(chosen), "name": "mine.zip"})
        self.assertEqual(code, 200, reply)
        self.assertEqual(self.assertGood(self.app.wait(d["id"], "done")), chosen / "mine.zip")
        self.assertEqual(self.app.api("place", {"id": d["id"], "folder": str(chosen)})[0], 400)

    def test_unknown_size(self):
        d = self.capture("/chunked.bin")
        self.app.api("place", {"id": d["id"], "folder": str(self.work / "chunked")})
        self.assertGood(self.app.wait(d["id"], "done"))

    def test_unusable_folder_asks_again(self):
        d = self.capture("/again.zip")
        blocked = self.work / "a file"
        blocked.write_text("x")
        for bad in ("", "relative/folder", str(blocked / "inside")):
            with self.subTest(bad):
                self.assertEqual(self.app.api("place", {"id": d["id"], "folder": bad})[0], 400)
        self.assertEqual(self.app.get(d["id"])["status"], "asking")
        self.app.act("remove", d["id"])

    def test_saying_no_leaves_other_downloads_alone(self):
        folder = self.app.folder / "Archives"
        folder.mkdir(parents=True, exist_ok=True)
        other = folder / ("no.zip" + freshet.PART)
        other.write_text("somebody else's")
        self.app.act("remove", self.capture("/no.zip")["id"])
        self.assertEqual(other.read_text(), "somebody else's")

    def test_question_survives_a_restart(self):
        d = self.capture("/restart.zip")
        self.assertEqual(self.app.quit(), 0)
        self.app.start()
        self.assertEqual(self.app.get(d["id"])["status"], "asking")
        self.app.api("place", {"id": d["id"], "folder": str(self.work / "restart")})
        self.assertGood(self.app.wait(d["id"], "done"))

    def test_dont_ask_again(self):
        d = self.capture("/last.zip")
        self.app.api("place", {"id": d["id"], "folder": str(self.work / "last"), "stop_asking": True})
        d = self.capture("/unasked.zip")
        self.assertNotEqual(d["status"], "asking")
        self.assertGood(self.app.wait(d["id"], "done"))

    def test_links_from_the_command_line(self):
        code, reply = self.app.api("add", {"urls": [self.site.url + "/cli.zip"], "ask": True})
        self.assertEqual(code, 200, reply)
        self.app.wait(reply["added"][0], "asking")
        self.app.act("remove", reply["added"][0])


class Popup(unittest.TestCase):
    def test_small_window_only_when_needed(self):
        work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        with mock.patch.multiple(freshet, HOME=work, CONFIG_FILE=work / "c.json", STATE_FILE=work / "s.json"), \
                mock.patch.object(freshet, "open_window") as opened:
            manager = freshet.Manager()
            manager.closing.set()               # no background work: this test does the ticking
            manager.ticker.join(5)

            def ask():
                d = freshet.Download("http://example.com/x")
                d.status = "asking"
                manager.items.append(d)
                manager.show_question()
                return opened.call_count

            manager.show_question()
            self.assertEqual(opened.call_count, 0, "there was nothing to ask")
            self.assertEqual(ask(), 1)
            self.assertTrue(opened.call_args[1]["asking"])
            self.assertEqual(ask(), 1, "several questions share one window")
            manager.state(visible=True)         # the window shows both, then closes
            manager.seen -= 10
            manager.popped -= 10
            manager.show_question()
            self.assertEqual(opened.call_count, 1, "a question that was seen doesn't come back")
            self.assertEqual(ask(), 2, "a new one does")
            manager.popped -= 10
            manager.seen = time.monotonic()
            self.assertEqual(ask(), 2, "a window was already in view")


@unittest.skipIf(os.name == "nt", "Windows has a different folder window")
class FolderWindow(unittest.TestCase):
    """A stand-in for the system's folder window, which would wait for a person."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        path = mock.patch.dict(os.environ, PATH="%s:/usr/bin:/bin" % self.work)
        path.start()
        self.addCleanup(path.stop)

    def stand_in(self, script):
        program = self.work / ("osascript" if sys.platform == "darwin" else "zenity")
        program.write_text('#!/bin/sh\necho "$@" > "%s/asked"\n%s\n' % (self.work, script))
        program.chmod(0o755)

    def test_choice(self):
        self.stand_in("echo '/some where/ch\u00f6sen/'")
        self.assertEqual(freshet.pick_folder(str(self.work / "not" / "made yet")), "/some where/ch\u00f6sen")
        self.assertIn(str(self.work), (self.work / "asked").read_text())

    def test_cancelled(self):
        self.stand_in("exit 1")
        self.assertEqual(freshet.pick_folder(str(self.work)), "")

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_mac_script_is_valid(self):
        with mock.patch.object(freshet.subprocess, "run") as run:
            run.return_value.stdout, run.return_value.returncode = b"/x\n", 0
            freshet.pick_folder("/")
        command = run.call_args[0][0]
        script = command[1:len(command) - 2]
        subprocess.check_call(["/usr/bin/osacompile", "-o", str(self.work / "x.scpt")] + script)


class Extension(unittest.TestCase):
    def test_folder_is_where_the_window_says(self):
        self.assertTrue((freshet.EXTENSION / "manifest.json").exists())


class Links(unittest.TestCase):
    def test_tidy_url(self):
        for given, wanted in {
            "http://b\u00fccher.example/file.zip": "http://xn--bcher-kva.example/file.zip",
            "http://b\u00fccher.example:8080/\u00e9?q=1": "http://xn--bcher-kva.example:8080/%C3%A9?q=1",
            " https://example.com/a b.zip ": "https://example.com/a%20b.zip",
            "https://example.com/a%20b.zip?x=1&y=2#z": "https://example.com/a%20b.zip?x=1&y=2#z",
            "http://[::1]:81/x": "http://[::1]:81/x",
        }.items():
            with self.subTest(given):
                self.assertEqual(freshet.tidy_url(given), wanted)

    def test_unusable_links(self):
        for bad in ("ftp://example.com/x", "file:///etc/passwd", "hello", "http://", "http://\u00fc..example/"):
            with self.subTest(bad), self.assertRaises(ValueError):
                freshet.tidy_url(bad)

    def test_starting_needs_no_name_lookup(self):
        with mock.patch.object(socket, "getfqdn", side_effect=AssertionError("this can be very slow")):
            freshet.Server(("127.0.0.1", 0), freshet.Handler).server_close()

    def test_unknown_site_message(self):
        for wording in ("getaddrinfo failed", "nodename nor servname provided, or not known"):
            error = urllib.error.URLError(socket.gaierror(8, wording))
            self.assertIn("Couldn't find that site", freshet.explain(error))

    def test_mac_app_window(self):
        home = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        app = home / "Applications" / "Chromium.app"
        app.mkdir(parents=True)
        with mock.patch.object(freshet.sys, "platform", "darwin"), \
                mock.patch.object(freshet.Path, "home", return_value=home):
            commands = freshet.app_window_commands("http://x/")
        self.assertIn(["open", "-na", str(app), "--args", "--app=http://x/", "--window-size=1040,720"],
                      commands)


class ComingFromDownpour(unittest.TestCase):
    """People who used the app under its old name keep their key, settings and downloads."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        self.app = App(self.work / "app")
        self.addCleanup(lambda: self.app.proc and self.app.proc.poll() is None and self.app.proc.kill())
        self.person = self.work / "person"
        self.old = self.person / ".downpour"
        self.person.mkdir()
        shutil.move(str(self.app.home), str(self.old))
        self.app.env.update(HOME=str(self.person), USERPROFILE=str(self.person))
        del self.app.env["FRESHET_HOME"]

    def test_everything_carries_over(self):
        site = start_site()
        self.addCleanup(site.server_close)
        self.addCleanup(site.shutdown)
        half, folder = len(DATA) // 2, self.app.folder
        folder.mkdir()
        (folder / "old.bin.downpour").write_bytes(DATA[:half] + bytes(len(DATA) - half))
        item = {"id": "abc", "url": site.url + "/old.bin", "name": "old.bin", "folder": str(folder),
                "size": len(DATA), "ranges": True, "etag": ETAGS[id(DATA)], "status": "downloading",
                "segments": [[0, half, len(DATA) - 1]]}
        (self.old / "downloads.json").write_text(json.dumps([item]), encoding="utf-8")
        self.app.start()                        # answers on the old port to the old key
        self.app.wait("abc", "done")
        self.assertTrue((folder / "old.bin").read_bytes() == DATA)
        self.assertEqual([p.name for p in folder.iterdir()], ["old.bin"])
        starts = [int(re.match(r"bytes=(\d+)", r)[1]) for _, _, r in site.log]
        self.assertGreaterEqual(min(starts), half, "it downloaded the first half again")
        self.assertTrue((self.old / "config.json").exists(), "the old settings should stay as they were")
        self.assertEqual(self.app.quit(), 0)

    @unittest.skipIf(EXE, "without a console this is a message box")
    def test_waits_for_the_old_version_to_quit(self):
        old = App(self.work / "old")
        self.addCleanup(lambda: old.proc and old.proc.poll() is None and old.proc.kill())
        shutil.copy(str(old.home / "config.json"), str(self.old / "config.json"))
        old.start()
        done = self.app.command()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("still running", done.stderr)
        self.assertFalse((self.person / ".freshet").exists())
        self.assertEqual(old.quit(), 0)


class Update(unittest.TestCase):
    def test_new_version_takes_over(self):
        work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, work, ignore_errors=True)
        shutil.copytree(str(APP.parent), str(work / "old"))
        source = work / "old" / "freshet.py"
        source.write_text(re.sub(r'(?m)^VERSION = .*', 'VERSION = "0.9"', source.read_text(encoding="utf-8")),
                          encoding="utf-8")
        app = App(work / "app")
        old = subprocess.Popen([sys.executable, str(source), "--no-window"], env=app.env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: old.poll() is None and old.kill())
        threading.Thread(target=old.wait, daemon=True).start()          # so it really disappears
        self.assertEqual(app.wait_until_up()[1]["version"], "0.9")
        app.proc = subprocess.Popen([*RUN, "--no-window"], env=app.env, stdout=subprocess.DEVNULL)
        self.addCleanup(lambda: app.proc.poll() is None and app.proc.kill())
        self.assertEqual(old.wait(20), 0)
        self.assertEqual(app.wait_until_up()[1]["version"], freshet.VERSION)
        self.assertEqual(app.quit(), 0)


class MacAppCode(unittest.TestCase):
    """The lines only the Mac app runs, tried on any computer."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        for patch in (mock.patch.object(sys, "platform", "darwin"),
                      mock.patch.object(sys, "frozen", True, create=True),
                      mock.patch.object(sys, "executable", "/Applications/Freshet.app/Contents/MacOS/Freshet"),
                      mock.patch.dict(os.environ, FRESHET_HOME=str(self.work / "home"))):
            patch.start()
            self.addCleanup(patch.stop)
        again = importlib.util.spec_from_file_location("freshet_mac", APP)
        self.mac = importlib.util.module_from_spec(again)
        again.loader.exec_module(self.mac)
        self.mac.HERE = ROOT                    # in the app, the extension sits beside the program
        self.mac.LOGIN_ITEM = self.work / "agents" / "freshet.plist"

    def test_extension_is_copied_and_login_can_be_switched(self):
        manager = self.mac.Manager()
        manager.closing.set()
        manager.ticker.join(5)
        self.assertEqual(self.mac.EXTENSION, self.work / "home" / "extension")
        self.assertTrue((self.mac.EXTENSION / "manifest.json").exists())
        for wanted in (True, False, False):
            manager.change_settings({"login": wanted})
            self.assertEqual(manager.state()["settings"]["login"], wanted)

    def test_opened_app_starts_the_real_one(self):
        with mock.patch.object(self.mac.subprocess, "Popen") as started, \
                mock.patch.object(sys, "argv", ["Freshet"]):
            self.mac.main()
        self.assertEqual(started.call_args[0][0], [sys.executable, "--stay"])

    def test_must_be_in_applications(self):
        for place in ("/Volumes/Freshet/Freshet.app", "/private/var/folders/x/AppTranslocation/y/d/Freshet.app"):
            with self.subTest(place), mock.patch.object(sys, "executable", place + "/Contents/MacOS/Freshet"), \
                    mock.patch.object(self.mac.subprocess, "run") as message, \
                    mock.patch.object(self.mac.subprocess, "Popen") as started:
                with self.assertRaises(SystemExit):
                    self.mac.step_aside()
                self.assertIn("Applications", message.call_args[0][0][-1])
                started.assert_not_called()


@unittest.skipUnless(sys.platform == "darwin" and EXE, "needs the Mac app")
class MacApp(unittest.TestCase):
    """Opens the app the way Finder does. A stand-in browser writes down what it is asked to show."""

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        self.shown = self.work / "shown"
        browser = self.work / "browser"
        browser.write_text('#!/bin/sh\necho "$@" >> "%s"\n' % self.shown)
        browser.chmod(0o755)
        self.app = App(self.work / "app")
        self.env = {"FRESHET_HOME": str(self.app.home), "FRESHET_BROWSER": str(browser),
                    "HOME": str(self.work)}
        self.bundle = Path(EXE).parents[2]

    def open(self):
        subprocess.check_call(["open", str(self.bundle)]
                              + [x for k, v in self.env.items() for x in ("--env", "%s=%s" % (k, v))])

    def wait_for_windows(self, count):
        end = time.monotonic() + 30
        while not self.shown.exists() or len(self.shown.read_text().splitlines()) < count:
            self.assertLess(time.monotonic(), end, "the window didn't open")
            time.sleep(0.2)

    def test_open_and_open_again(self):
        self.open()
        self.app.wait_until_up()
        self.addCleanup(self.app.api, "quit", {})
        self.wait_for_windows(1)
        pid = self.app.api("state")[1]["pid"]
        time.sleep(3)                           # the app Finder opened is long gone; Freshet stays
        self.open()
        self.wait_for_windows(2)
        self.assertEqual(self.app.api("state")[1]["pid"], pid)
        folder = Path(self.app.api("guide")[1]["folder"])
        self.assertNotIn(".app", str(folder))   # a browser can't load it from inside an app
        self.assertTrue((folder / "manifest.json").exists())

    def test_open_at_login(self):
        self.app.env.update(self.env)
        self.app.start()
        self.addCleanup(lambda: self.app.proc.poll() is None and self.app.proc.kill())
        item = self.work / "Library" / "LaunchAgents" / (freshet.MAC_ID + ".plist")
        self.assertFalse(self.app.api("state")[1]["settings"]["login"])
        self.assertEqual(self.app.api("settings", {"login": True})[0], 200)
        self.assertTrue(self.app.api("state")[1]["settings"]["login"])
        subprocess.check_call(["plutil", "-lint", str(item)])
        self.assertEqual(plistlib.loads(item.read_bytes())["ProgramArguments"], [EXE, "--no-window"])
        self.app.api("settings", {"login": False})
        self.assertFalse(item.exists())
        self.assertEqual(self.app.quit(), 0)


@unittest.skipUnless(ONLINE, "set FRESHET_ONLINE=1 to use the internet")
class RealSite(AppCase):
    def test_https_download(self):
        id_ = self.app.add("https://raw.githubusercontent.com/python/cpython/v3.13.0/LICENSE")
        d = self.app.wait(id_, "done")
        self.assertIn("PYTHON SOFTWARE FOUNDATION LICENSE",
                      (Path(d["folder"]) / d["name"]).read_text(encoding="utf-8"))


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class RealSiteWithoutCertificates(RealSite):
    """Like Python from python.org before its Install Certificates step has been run."""
    ENV = {"SSL_CERT_FILE": "/nonexistent", "SSL_CERT_DIR": "/nonexistent"}


if __name__ == "__main__":
    unittest.main()
