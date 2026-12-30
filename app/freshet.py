#!/usr/bin/env python3
"""
Freshet - a personal download manager.

  python freshet.py              start it (or bring up the window if it is already running)
  python freshet.py URL [URL..]  start it and queue these links
  python freshet.py --no-window  start without opening a window (for start-up)
  python freshet.py --setup-extension  show how to add the browser extension
  python freshet.py --quit       stop it; unfinished downloads continue next time

Standard-library Python 3.9+ only. Everything stays on this computer: the app listens on
127.0.0.1 and every request needs the secret token kept in ~/.freshet/config.json.
"""

import hashlib
import http.client
import json
import os
import plistlib
import re
import secrets
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.3.0.1"
HERE = Path(__file__).resolve().parent
FROZEN = getattr(sys, "frozen", False)   # running as the app that packaging/build_*.py makes
MAC_APP = FROZEN and sys.platform == "darwin"
THIS_APP = [sys.executable] if FROZEN else [sys.executable, str(Path(__file__).resolve())]
HOME = Path(os.environ.get("FRESHET_HOME") or Path.home() / ".freshet")
# A browser can't load an extension from inside a Mac app, so there we keep a copy with the settings.
EXTENSION = (HOME if MAC_APP else Path(sys.executable).parent if FROZEN else HERE.parent) / "extension"
MAC_ID = "io.github.ther3xsec.freshet"
LOGIN_ITEM = Path.home() / "Library" / "LaunchAgents" / (MAC_ID + ".plist")
CONFIG_FILE = HOME / "config.json"
STATE_FILE = HOME / "downloads.json"
OLD_HOME = Path.home() / ".downpour"    # Freshet was called Downpour before its first release
PART = ".freshet"                       # added to the name of an unfinished file

CHUNK = 64 * 1024
MIN_SPLIT = 1024 * 1024          # never split a piece with less than twice this left
TIMEOUT = 30                     # seconds without data before a connection is retried
MAX_RETRIES = 8                  # in a row, with no progress, on the last connection standing
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

DEFAULTS = {
    "port": 9614,
    "folder": str(Path.home() / "Downloads"),
    "sort_by_type": True,
    "ask": True,                 # ask where to save each download
    "connections": 8,
    "max_active": 3,
    "speed_limit_kb": 0,         # 0 = unlimited
}

CATEGORIES = {
    "Video": "mp4 mkv avi mov webm m4v wmv flv ts mpg mpeg",
    "Music": "mp3 flac wav aac ogg m4a opus wma",
    "Pictures": "jpg jpeg png gif webp svg bmp tif tiff heic avif",
    "Documents": "pdf doc docx xls xlsx ppt pptx txt csv epub md odt rtf",
    "Archives": "zip rar 7z tar gz bz2 xz zst tgz",
    "Programs": "exe msi deb rpm apk dmg appimage pkg msix",
    "Disk images": "iso img vhd vhdx vmdk ova qcow2",
}
EXT_TO_CATEGORY = {e: c for c, exts in CATEGORIES.items() for e in exts.split()}


def category(name):
    """The type of a file, by its name: one of those above, or Other. The window has an icon for each."""
    return EXT_TO_CATEGORY.get(os.path.splitext(name)[1][1:].lower(), "Other")


class Stopped(Exception):
    """The person paused or removed the download."""


class Fatal(Exception):
    """Retrying will not help."""


class NoRanges(Exception):
    """The server ignored our range request, so the file has to come down in one piece."""


# --------------------------------------------------------------------------- helpers

def replace(src, dst):
    """os.replace, patient with Windows antivirus briefly holding a file open."""
    for wait in (0.1, 0.3, 1, 2, None):
        try:
            return os.replace(src, dst)
        except PermissionError:
            if wait is None or os.name != "nt":
                raise
            time.sleep(wait)


def create_empty(path, size):
    """Reserve the file. On Windows mark it sparse, or writing near the end of a big file
    would first make the disk fill everything before it with zeros."""
    with open(path, "wb") as f:
        if os.name == "nt":
            try:
                import ctypes
                import msvcrt
                ctypes.windll.kernel32.DeviceIoControl(
                    ctypes.c_void_p(msvcrt.get_osfhandle(f.fileno())), 0x900C4,
                    None, 0, None, 0, ctypes.byref(ctypes.c_ulong()), None)
            except (OSError, AttributeError):
                pass
        f.truncate(size)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    replace(tmp, path)


def read_json(path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError):
        try:
            os.replace(path, path.with_name(path.name + ".damaged"))
        except OSError:
            pass
        return fallback


def clean_name(name):
    """Turn whatever the server says into a name that is safe on Windows, macOS and Linux."""
    name = re.split(r"[\\/]", name)[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f\x7f]', "_", name).strip(" .")
    if re.match(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", name):
        name = "_" + name
    stem, ext = os.path.splitext(name)
    while len((stem + ext).encode("utf-8")) > 200 and stem:
        stem = stem[:-1]
    return (stem + ext) or "download"


def name_from(headers, url):
    disposition = headers.get("Content-Disposition", "")
    if disposition:
        # Python's own header parser understands both filename= and filename*=UTF-8''...
        msg = Message()
        try:
            msg["Content-Disposition"] = disposition.encode("latin-1").decode("utf-8")
        except UnicodeError:
            msg["Content-Disposition"] = disposition
        try:
            found = msg.get_filename()
        except Exception:
            found = None
        if found:
            return clean_name(urllib.parse.unquote(found) if "%" in found else found)
    path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
    return clean_name(path.rstrip("/").rsplit("/", 1)[-1])


def tidy_url(url):
    """Make a pasted link fit for a request, or explain why it can't be used."""
    url = url.strip()
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("That isn't an http or https link: %s" % url[:120])
    if not parts.netloc.isascii():      # accented names travel in the xn--... form
        user, at, address = parts.netloc.rpartition("@")
        host, colon, port = address.partition(":")
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise ValueError("That site name isn't valid: %s" % host[:120])
        url = urllib.parse.urlunsplit(parts._replace(netloc=user + at + host + colon + port))
    # Spaces and accents are common in pasted links but not allowed in requests.
    return urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]")


def usable_folder(text):
    """The folder somebody typed or picked, created if needed, or a reason why it won't do."""
    folder = Path(text.strip().strip('"')).expanduser()
    if not folder.is_absolute():
        raise ValueError("Give the full folder path.")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            pass
    except OSError as e:
        raise ValueError("Can't save in that folder: %s" % (e.strerror or e))
    return str(folder)


def mark_from_internet(path, url):
    """Tag the file like browsers do, so SmartScreen (Windows) or Gatekeeper (macOS) checks it."""
    if sys.platform == "darwin":
        try:
            subprocess.run(["/usr/bin/xattr", "-w", "com.apple.quarantine",
                            "0081;%x;Freshet;" % int(time.time()), str(path)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    if os.name == "nt":
        try:
            with open(str(path) + ":Zone.Identifier", "w", encoding="utf-8") as f:
                f.write("[ZoneTransfer]\nZoneId=3\nHostUrl=%s\n" % url.split("?")[0])
        except OSError:
            pass


class SafeRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never carry cookies to a different site or leave http(s)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme not in ("http", "https"):
            raise Fatal("The link redirects to something that isn't http or https.")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.remove_header("Cookie")
        return new


def trusted_sites():
    """The usual certificate checks, also for Python from python.org on a Mac, which has no
    certificates of its own until a separate installer step is run. macOS keeps a set here."""
    context = ssl.create_default_context()
    context.set_alpn_protocols(["http/1.1"])
    if sys.platform == "darwin" and not context.cert_store_stats()["x509_ca"]:
        try:
            context.load_verify_locations("/etc/ssl/cert.pem")
        except OSError:
            pass
    return context


opener = urllib.request.build_opener(SafeRedirects,
                                     urllib.request.HTTPSHandler(context=trusted_sites()))


class Limiter:
    """One speed limit shared by every connection."""

    def __init__(self):
        self.lock = threading.Lock()
        self.rate = 0
        self.free_at = 0.0

    def take(self, n, stop):
        if not self.rate:
            return
        with self.lock:
            now = time.monotonic()
            self.free_at = max(now - 0.25, self.free_at) + n / self.rate
            wait = self.free_at - now
        if wait > 0:
            stop.wait(wait)


# --------------------------------------------------------------------------- one download

class Run:
    """One attempt at a download, from start to pause/finish/failure."""

    def __init__(self):
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.alive = 0
        self.error = None
        self.no_ranges = False
        self.sockets = set()
        self.thread = None

    def halt(self):
        self.stop.set()
        with self.lock:
            socks = list(self.sockets)
        for resp in socks:              # wake up reads that are blocked waiting for data
            try:
                resp.fp.raw._sock.shutdown(2)
            except (AttributeError, OSError):
                pass


class Download:
    SAVED = ("id url final_url name folder size ranges etag modified segments status error "
             "added finished sha256 referrer agent ask").split()

    def __init__(self, url, folder="", name="", sha256="", referrer="", agent="", cookie=""):
        self.id = uuid.uuid4().hex[:12]
        self.url = url
        self.final_url = ""
        self.name = name
        self.folder = folder
        self.size = None                # None = the server doesn't say
        self.ranges = None              # None = not checked yet
        self.etag = self.modified = ""
        self.segments = []              # [start, next byte to fetch, last byte]
        self.status = "queued"
        self.error = ""
        self.added = time.time()
        self.finished = None
        self.sha256 = sha256
        self.referrer = referrer
        self.agent = agent
        self.ask = False                # find out what it is, then wait to be told where it goes
        self.shown = False              # has a window that is in view had the chance to ask?
        self.cookie = cookie            # kept in memory only, never written to disk
        self.received = 0               # used when the size is unknown
        self.lock = threading.Lock()
        self.claimed = set()
        self.run = None
        self.speed = 0.0
        self.last_bytes = 0

    # -- saving and showing

    def to_dict(self):
        with self.lock:
            d = {k: getattr(self, k) for k in self.SAVED}
            d["segments"] = [list(s) for s in self.segments]
        return d

    @classmethod
    def from_dict(cls, d):
        self = cls(d["url"])
        for k in cls.SAVED:
            if k in d:
                setattr(self, k, d[k])
        if self.status in ("downloading", "checking"):
            self.status = "queued"      # the app was closed or killed part-way: carry on
        self.last_bytes = self.done
        self.shown = True               # don't pop up old questions; they wait in the list
        return self

    @property
    def done(self):
        if self.status == "done" and self.size is not None:
            return self.size
        if self.segments:
            return sum(s[1] - s[0] for s in self.segments)
        return self.received

    def view(self):
        with self.lock:
            done = self.done
            segs = [[s[0], s[1], s[2]] for s in self.segments]
            active = len(self.claimed)
        left = (self.size - done) if self.size else None
        return {
            "id": self.id, "url": self.url, "name": self.name or self.url, "folder": self.folder,
            "size": self.size, "done": done, "status": self.status, "error": self.error,
            "speed": self.speed, "eta": left / self.speed if left and self.speed > 1 else None,
            "segments": segs, "connections": active, "ranges": self.ranges, "added": self.added,
            "type": category(self.name or urllib.parse.urlsplit(self.url).path),
        }

    @property
    def path(self):
        return Path(self.folder) / self.name

    @property
    def part(self):
        return Path(self.folder) / (self.name + PART)

    # -- talking to the server

    def request(self, url, byte_range=None, if_range=True):
        headers = {"User-Agent": self.agent or DEFAULT_UA, "Accept": "*/*",
                   "Accept-Encoding": "identity"}
        if self.referrer:
            headers["Referer"] = self.referrer
        # Cookies belong to the site the link came from, not to wherever it redirected.
        if self.cookie and urllib.parse.urlsplit(url).netloc == urllib.parse.urlsplit(self.url).netloc:
            headers["Cookie"] = self.cookie
        if byte_range:
            headers["Range"] = "bytes=%d-%d" % byte_range
            check = self.etag if self.etag and not self.etag.startswith("W/") else self.modified
            if check and if_range:
                headers["If-Range"] = check
        return opener.open(urllib.request.Request(url, headers=headers), timeout=TIMEOUT)

    def probe(self):
        """Ask for the first byte to learn the name, the size and whether ranges work."""
        try:
            resp = self.request(self.url, (0, 0), if_range=False)
        except urllib.error.HTTPError as e:
            e.close()
            if e.code != 416:           # 416 = an empty file has no first byte
                raise
            resp = self.request(self.url)
        with resp:
            h = resp.headers
            self.final_url = resp.geturl()
            total = re.match(r"bytes 0-0/(\d+)$", h.get("Content-Range", "").strip())
            if resp.status == 206 and total:
                self.ranges, self.size = True, int(total.group(1))
            else:
                self.ranges = False
                length = h.get("Content-Length", "")
                self.size = int(length) if length.isdigit() and resp.status == 200 else None
            self.etag, self.modified = h.get("ETag", ""), h.get("Last-Modified", "")
            if not self.name:
                self.name = name_from(h, self.final_url)
            return h.get_content_type()

    # -- dividing up the work

    def plan(self):
        with self.lock:
            self.received = 0
            self.segments = [[0, 0, self.size - 1]] if self.size else []
            self.claimed = set()

    def claim(self):
        """Take an unclaimed piece, or split the biggest one that somebody is working on."""
        with self.lock:
            open_segs = [i for i, s in enumerate(self.segments) if s[1] <= s[2]]
            for i in open_segs:
                if i not in self.claimed:
                    self.claimed.add(i)
                    return i
            if not open_segs:
                return None
            big = max(open_segs, key=lambda i: self.segments[i][2] - self.segments[i][1])
            s = self.segments[big]
            left = s[2] - s[1] + 1
            if left < 2 * MIN_SPLIT:
                return None
            middle = s[1] + left // 2
            self.segments.append([middle, middle, s[2]])
            s[2] = middle - 1
            i = len(self.segments) - 1
            self.claimed.add(i)
            return i

    def release(self, i):
        with self.lock:
            self.claimed.discard(i)

    # -- moving bytes

    def fetch(self, i, run, limiter):
        """Download piece i until it is complete. Safe to call again after any failure."""
        seg = self.segments[i]
        with self.lock:
            first, last = seg[1], seg[2]
        resp = self.request(self.final_url or self.url, (first, last))
        with run.lock:
            run.sockets.add(resp)
        try:
            with resp, open(self.part, "r+b", buffering=0) as out:
                if resp.status != 206:
                    same = (resp.headers.get("ETag", "") == self.etag
                            and resp.headers.get("Last-Modified", "") == self.modified)
                    if not same:
                        raise Fatal("The file changed on the server. Try again to start over.")
                    raise NoRanges()
                got = re.match(r"bytes (\d+)-\d+/(\d+|\*)", resp.headers.get("Content-Range", ""))
                if not got or int(got.group(1)) != first:
                    raise NoRanges()
                if got.group(2) != "*" and int(got.group(2)) != self.size:
                    raise Fatal("The file changed on the server. Try again to start over.")
                out.seek(first)
                while True:
                    if run.stop.is_set():
                        raise Stopped()
                    data = resp.read1(CHUNK)
                    if not data:
                        with self.lock:
                            if seg[1] > seg[2]:
                                return
                        raise OSError("The connection closed early.")
                    with self.lock:     # the piece may have been split since we asked for it
                        data = data[:seg[2] - seg[1] + 1]
                    self.write_all(out, data)
                    with self.lock:
                        seg[1] += len(data)
                        finished = seg[1] > seg[2]
                    if finished:
                        return
                    limiter.take(len(data), run.stop)
        finally:
            with run.lock:
                run.sockets.discard(resp)

    @staticmethod
    def write_all(out, data):
        view = memoryview(data)
        while view:
            view = view[out.write(view):]

    def worker(self, run, limiter):
        failures = 0
        while not run.stop.is_set():
            i = self.claim()
            if i is None:
                break
            before = self.segments[i][1]
            problem = None
            try:
                self.fetch(i, run, limiter)
            except Stopped:
                pass
            except NoRanges:
                run.no_ranges = True
                run.halt()
            except Fatal as e:
                run.error = str(e)
                run.halt()
            except urllib.error.HTTPError as e:
                e.close()
                problem = e
            except (OSError, http.client.HTTPException, ValueError) as e:
                problem = e
            finally:
                self.release(i)
            if problem is None or run.stop.is_set():
                continue
            if isinstance(problem, OSError) and getattr(problem, "errno", None) in (28, 112):
                run.error = "The disk is full."
                run.halt()
                break
            failures = 1 if self.segments[i][1] > before else failures + 1
            with run.lock:
                # Many servers cap connections. If others are still working, step aside
                # and let them have this piece.
                if failures >= 2 and run.alive > 1:
                    run.alive -= 1
                    return
            if failures > MAX_RETRIES or (failures > 2 and is_permanent(problem)):
                run.error = explain(problem)
                run.halt()
                break
            if isinstance(problem, urllib.error.HTTPError):
                self.final_url = self.url       # a temporary link may have expired
            run.stop.wait(min(20, 0.5 * 2 ** failures))
        with run.lock:
            run.alive -= 1

    def fetch_whole(self, run, limiter):
        """One connection, start to finish, for servers that can't resume."""
        failures = 0
        while True:
            self.plan()
            try:
                resp = self.request(self.url)
                with run.lock:
                    run.sockets.add(resp)
                try:
                    with resp, open(self.part, "wb", buffering=0) as out:
                        while True:
                            if run.stop.is_set():
                                raise Stopped()
                            data = resp.read1(CHUNK)
                            if not data:
                                break
                            self.write_all(out, data)
                            with self.lock:
                                self.received += len(data)
                                if self.segments:
                                    self.segments[0][1] = self.received
                            limiter.take(len(data), run.stop)
                finally:
                    with run.lock:
                        run.sockets.discard(resp)
                if run.stop.is_set():
                    raise Stopped()
                if self.size is not None and self.received != self.size:
                    raise OSError("The connection closed early.")
                self.size = self.received
                return
            except (Stopped, Fatal):
                raise
            except (OSError, http.client.HTTPException, ValueError) as e:
                if run.stop.is_set():
                    raise Stopped()
                failures += 1
                if getattr(e, "errno", None) in (28, 112):
                    raise Fatal("The disk is full.")
                if failures > 3 or is_permanent(e):
                    raise Fatal(explain(e))
                run.stop.wait(2 ** failures)


def is_permanent(e):
    return isinstance(e, urllib.error.HTTPError) and e.code in (400, 401, 403, 404, 405, 410, 451)


def explain(e):
    if isinstance(e, urllib.error.HTTPError):
        known = {401: "The site wants you to sign in (401). Download it from the browser instead.",
                 403: "The site refused the download (403). The link may have expired; get a fresh one.",
                 404: "The file isn't there any more (404).",
                 410: "The file isn't there any more (410).",
                 429: "The site says too many requests (429). Wait a while, or use fewer connections."}
        return known.get(e.code, "The server answered with error %d." % e.code)
    reason = getattr(e, "reason", e)
    text = str(reason)
    if "CERTIFICATE" in text:
        return "The site's security certificate couldn't be verified."
    if isinstance(reason, socket.gaierror):     # the wording differs on every system
        return "Couldn't find that site. Check the link and your connection."
    if "timed out" in text:
        return "The server stopped responding."
    return "The connection failed: %s" % text


# --------------------------------------------------------------------------- the manager

class Manager:
    def __init__(self):
        HOME.mkdir(parents=True, exist_ok=True)
        self.config = {**DEFAULTS, **read_json(CONFIG_FILE, {})}
        if not self.config.get("token"):
            self.config["token"] = secrets.token_urlsafe(24)
        write_json(CONFIG_FILE, self.config)
        if MAC_APP:
            try:
                shutil.copytree(HERE / "extension", EXTENSION, dirs_exist_ok=True)
            except OSError as e:
                print("Could not copy the extension:", e, file=sys.stderr)
        self.lock = threading.RLock()
        self.items = [Download.from_dict(d) for d in read_json(STATE_FILE, [])]
        self.limiter = Limiter()
        self.limiter.rate = self.config["speed_limit_kb"] * 1024
        self.closing = threading.Event()
        self.saved = None
        self.seen = self.popped = float("-inf")     # when a window was last visible / opened to ask
        self.extension = False          # has the browser extension been in touch?
        self.refused = None             # the last download we had to leave with the browser
        self.ticker = threading.Thread(target=self.tick, daemon=True)
        self.ticker.start()

    def save(self):
        with self.lock:
            data = [d.to_dict() for d in self.items]
            if data != self.saved:
                write_json(STATE_FILE, data)
                self.saved = data

    def tick(self):
        last, last_save = time.monotonic(), 0
        while not self.closing.wait(0.4):
            now = time.monotonic()
            with self.lock:
                for d in self.items:
                    done = d.done
                    rate = max(0, done - d.last_bytes) / (now - last)
                    d.last_bytes = done
                    d.speed = d.speed * 0.7 + rate * 0.3 if d.status == "downloading" else 0.0
                busy = sum(d.status in ("downloading", "checking") for d in self.items)
                for d in self.items:
                    if busy >= self.config["max_active"]:
                        break
                    # After a quick pause/resume the old run may still be winding down.
                    if d.status == "queued" and not (d.run and d.run.thread.is_alive()):
                        self.start(d)
                        busy += 1
            self.show_question()
            last = now
            if now - last_save > 2:
                last_save = now
                try:
                    self.save()
                except OSError as e:
                    print("Could not save the list:", e, file=sys.stderr)

    def start(self, d):
        d.status, d.error, d.run = "downloading", "", Run()
        d.run.thread = threading.Thread(target=self.execute, args=(d, d.run), daemon=True)
        d.run.thread.start()

    def execute(self, d, run):
        try:
            self.carry_out(d, run)
        except Stopped:
            pass
        except Fatal as e:
            run.error = str(e)
        except urllib.error.HTTPError as e:
            e.close()
            run.error = explain(e)
        except (OSError, http.client.HTTPException, ValueError) as e:
            run.error = explain(e)
        except Exception as e:
            run.error = "Something unexpected went wrong: %r" % e
        with self.lock:
            if d.run is run and run.error and d.status in ("downloading", "checking"):
                d.status, d.error = "error", run.error

    def carry_out(self, d, run):
        if d.ranges is None:
            for attempt in range(3):
                try:
                    d.probe()
                    break
                except urllib.error.HTTPError as e:
                    if is_permanent(e) or attempt == 2:
                        raise
                    e.close()
                except (OSError, http.client.HTTPException):
                    if attempt == 2:
                        raise
                if run.stop.wait(2 ** attempt):
                    raise Stopped()
            if d.ask:
                with self.lock:
                    if d.run is run and d.status == "downloading":
                        d.status = "asking"
                return
            self.settle_place(d)
            d.plan()
        elif d.ranges and d.segments and not d.part.exists():
            d.plan()                    # the partial file was deleted: begin again
        if run.stop.is_set():
            raise Stopped()

        Path(d.folder).mkdir(parents=True, exist_ok=True)
        if d.size:
            need = d.size - (d.part.stat().st_blocks * 512 if os.name != "nt" and d.part.exists()
                             else d.done)
            if shutil.disk_usage(d.folder).free < need:
                raise Fatal("Not enough disk space: this needs %.1f GB more." % (need / 1e9))

        if d.ranges and d.size:
            if not d.part.exists():
                create_empty(d.part, d.size)
            count = max(1, min(32, int(self.config["connections"])))
            run.alive = count
            threads = [threading.Thread(target=d.worker, args=(run, self.limiter), daemon=True)
                       for _ in range(count)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            if run.no_ranges:
                # The server said it could do ranges and then didn't. Start over in one piece.
                d.ranges = False
                fresh = Run()
                fresh.thread = run.thread
                with self.lock:
                    if d.run is not run or d.status != "downloading":
                        raise Stopped()
                    d.run = fresh
                try:
                    d.fetch_whole(fresh, self.limiter)
                except Fatal as e:
                    with self.lock:
                        if d.status == "downloading":
                            d.status, d.error = "error", str(e)
                    return
                return self.finish(d, fresh)
            if run.error or run.stop.is_set():
                raise Stopped()
            if any(s[1] <= s[2] for s in d.segments):
                raise Fatal("Some pieces are missing. Try again to fetch them.")
        else:
            d.fetch_whole(run, self.limiter)
        self.finish(d, run)

    def finish(self, d, run):
        if d.part.stat().st_size != d.size:
            raise Fatal("The finished file has the wrong size. Remove it and try again.")
        if d.sha256:
            d.status = "checking"
            h = hashlib.sha256()
            with open(d.part, "rb") as f:
                while block := f.read(1024 * 1024):
                    if run.stop.is_set():
                        raise Stopped()
                    h.update(block)
            if h.hexdigest() != d.sha256.lower():
                d.ranges, d.segments = None, []
                self.drop_part(d)
                raise Fatal("The checksum doesn't match, so the file is damaged or not the one "
                            "you expected. It was not kept as finished.")
        mark_from_internet(d.part, d.url)       # before it gets its real name
        with self.lock:
            if run.stop.is_set():
                raise Stopped()
            if d.path.exists():         # something else took the name while we were busy
                old = d.part
                d.name = self.free_name(d.folder, d.name, d)
                replace(old, d.path)
            else:
                replace(d.part, d.path)
            d.status, d.finished, d.cookie = "done", time.time(), ""

    # -- names and places

    def free_name(self, folder, name, me):
        taken = {d.name.lower() for d in self.items if d is not me and d.folder == folder}
        stem, ext = os.path.splitext(name)
        candidate, n = name, 1
        while (candidate.lower() in taken or (Path(folder) / candidate).exists()
               or (Path(folder) / (candidate + PART)).exists()):
            candidate = "%s (%d)%s" % (stem, n, ext)
            n += 1
        return candidate

    def usual_folder(self, name):
        base = Path(self.config["folder"]).expanduser()
        if self.config["sort_by_type"]:
            base = base / category(name)
        return str(base)

    def settle_place(self, d):
        with self.lock:
            d.folder = d.folder or self.usual_folder(d.name)
            d.name = self.free_name(d.folder, d.name, d)

    def show_question(self):
        """If something needs a place and no window is in view to ask, open a small one."""
        with self.lock:
            now = time.monotonic()
            if (now - self.seen < 1.5 or now - self.popped < 5      # one is there or on its way
                    or not any(d.status == "asking" and not d.shown for d in self.items)):
                return
            self.popped = now
        open_window(self.config, asking=True)

    def place(self, id_, folder, name="", stop_asking=False):
        """The answer: save this download here."""
        d, folder = self.find(id_), usable_folder(folder)
        with self.lock:
            if d.status != "asking":
                raise ValueError("That download already has a place.")
            d.folder, d.ask = folder, False
            if name.strip():
                d.name = clean_name(name)
            self.settle_place(d)
            d.plan()
            d.status = "queued"
            if stop_asking:
                self.config["ask"] = False
                write_json(CONFIG_FILE, self.config)

    # -- what the window and the extension can ask for

    def add(self, *urls, ask=False, **kw):
        """Queue these links: all of them, or none if there is something wrong with one."""
        urls = [tidy_url(u) for u in urls]
        if kw.get("name"):
            kw["name"] = clean_name(kw["name"])
        if kw.get("folder"):
            kw["folder"] = usable_folder(kw["folder"])
        if kw.get("sha256") and not re.fullmatch(r"[0-9a-fA-F]{64}", kw["sha256"]):
            raise ValueError("A SHA-256 checksum is 64 letters and digits.")
        new = [Download(u, **kw) for u in urls]
        for d in new:
            d.ask = bool(ask and self.config["ask"] and not d.folder)
        with self.lock:
            self.items.extend(new)
        return new

    def capture(self, url, mime="", size=0, **kw):
        """The browser offers a download. Take it only if we'd get the same file it is getting."""
        url = tidy_url(url)
        trial = Download(url, **kw)
        kind = trial.probe()
        browser_kind = (mime or "").split(";")[0].strip().lower()
        if kind == "text/html" and browser_kind not in ("text/html", ""):
            raise ValueError("The site gave a web page instead of the file")
        if size and size > 0 and trial.size is not None and trial.size != size:
            raise ValueError("The site gave a different file")
        if not self.config["ask"]:
            return self.add(url, **kw)[0]
        trial.ask, trial.status = True, "asking"    # we already know what it is, so ask right away
        with self.lock:
            self.items.append(trial)
        return trial

    def refuse(self, url, why):
        """Remember why a browser download wasn't taken, so the window can say so."""
        parts = urllib.parse.urlsplit(url)
        name = urllib.parse.unquote(parts.path.rstrip("/").rsplit("/", 1)[-1])
        self.refused = {"at": time.time(), "name": name[:100], "site": parts.hostname or "",
                        "why": why.rstrip(".")}

    def find(self, id_):
        for d in self.items:
            if d.id == id_:
                return d
        raise ValueError("That download is no longer in the list.")

    def pause(self, d):
        with self.lock:
            if d.status in ("queued", "downloading", "checking"):
                d.status = "paused"
                run = d.run
            else:
                return
        if run:
            run.halt()

    def resume(self, d):
        with self.lock:
            if d.status == "error" and "changed on the server" in d.error:
                d.ranges, d.segments = None, []
                self.drop_part(d)
            if d.status in ("paused", "error"):
                d.status, d.error = "queued", ""

    @staticmethod
    def drop_part(d):
        if d.name and d.folder:
            try:
                d.part.unlink()
            except OSError:
                pass

    def remove(self, d, delete_file=False):
        self.pause(d)
        if d.run and d.run.thread.is_alive():
            d.run.thread.join(5)
        with self.lock:
            if d in self.items:
                self.items.remove(d)
        if d.status != "done":
            self.drop_part(d)
        elif delete_file:
            try:
                d.path.unlink()
            except FileNotFoundError:
                pass

    def action(self, name, id_=None):
        if name == "pause_all":
            for d in list(self.items):
                self.pause(d)
        elif name == "resume_all":
            for d in list(self.items):
                self.resume(d)
        elif name == "clear_done":
            with self.lock:
                self.items = [d for d in self.items if d.status != "done"]
        elif name in ("pause", "resume"):
            getattr(self, name)(self.find(id_))
        elif name == "remove":
            self.remove(self.find(id_))
        elif name == "delete":
            self.remove(self.find(id_), delete_file=True)
        elif name == "folder":
            d = self.find(id_)
            show_in_folder(d.path if d.path.exists() else Path(d.folder or "."))
        elif name == "extension":
            show_in_folder(EXTENSION)
        elif name == "guide":
            open_guide(self.config, id_ or "")
        else:
            raise ValueError("Unknown action")

    def change_settings(self, new):
        limits = {"connections": (1, 32), "max_active": (1, 20), "speed_limit_kb": (0, 10**7)}
        checked = {}
        for key, (low, high) in limits.items():
            if key in new:
                value = int(new[key])
                if not low <= value <= high:
                    raise ValueError("%s must be between %d and %d."
                                     % (key.replace("_", " ").capitalize(), low, high))
                checked[key] = value
        for key in ("sort_by_type", "ask"):
            if key in new:
                checked[key] = bool(new[key])
        if new.get("folder"):
            checked["folder"] = usable_folder(new["folder"])
        if MAC_APP and "login" in new:
            open_at_login(bool(new["login"]))
        with self.lock:
            self.config.update(checked)
            write_json(CONFIG_FILE, self.config)
            self.limiter.rate = self.config["speed_limit_kb"] * 1024

    def state(self, visible=False):
        with self.lock:
            if visible:
                self.seen = time.monotonic()
                for d in self.items:
                    d.shown = d.shown or d.status == "asking"
            items = [d.view() for d in self.items]
            for i in items:
                if i["status"] == "asking":
                    i["folder"] = self.usual_folder(i["name"])      # a suggestion, not decided yet
        shown = {k: self.config[k] for k in DEFAULTS if k != "port"}
        if MAC_APP:
            shown["login"] = LOGIN_ITEM.exists()
        return {"version": VERSION, "pid": os.getpid(), "items": items, "settings": shown,
                "speed": sum(i["speed"] for i in items), "refused": self.refused}

    def close(self):
        """Stop everything but remember it as running, so it continues next time."""
        self.closing.set()
        self.ticker.join(3)
        runs = [d.run for d in self.items if d.run and d.run.thread.is_alive()]
        for r in runs:
            r.halt()
        for r in runs:
            r.thread.join(5)
        self.save()


def show_in_folder(target):
    if os.name == "nt":
        if target.is_file():
            subprocess.Popen('explorer /select,"%s"' % target)
        else:
            os.startfile(target)
    else:
        folder = target.parent if target.is_file() else target
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def folder_window(start, title, answer):
    """The whole job of a separate copy of Freshet: show a folder window, write down the choice."""
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    chosen = filedialog.askdirectory(parent=root, initialdir=start, title=title)
    Path(answer).write_text(chosen or "", encoding="utf-8")


picking = threading.Lock()


def pick_folder(start):
    """Show the system's own folder window. Returns the choice, or "" if it was cancelled."""
    title = "Choose where to save"
    start = Path(start.strip().strip('"') or ".").expanduser()
    while not start.is_dir() and start != start.parent:
        start = start.parent            # the suggested folder may not exist yet
    start = str(start)
    fd, answer = tempfile.mkstemp(prefix="freshet-")    # a program without a console can't print
    os.close(fd)
    tk = THIS_APP + ["--pick-folder", start, title, answer]
    if sys.platform == "darwin":
        commands = [["osascript", "-e", "on run argv", "-e", "activate", "-e",
                     "POSIX path of (choose folder with prompt (item 2 of argv) "
                     "default location (POSIX file (item 1 of argv)))", "-e", "end run", start, title]]
    elif os.name == "nt":
        commands = [tk]
    else:
        commands = [["zenity", "--file-selection", "--directory", "--title=" + title,
                     "--filename=" + start + "/"],
                    ["kdialog", "--title", title, "--getexistingdirectory", start], tk]
    if not picking.acquire(blocking=False):
        raise ValueError("A folder window is already open. It may be behind this one.")
    try:
        for command in commands:
            if not shutil.which(command[0]):
                continue
            done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE)
            chosen = (Path(answer).read_text(encoding="utf-8") if command is tk
                      else done.stdout.decode("utf-8", "replace").rstrip("\r\n"))
            if done.returncode == 0 and chosen:
                return str(Path(chosen))
            if command is not tk or done.returncode == 0:
                return ""               # the others also report "cancelled" as a failure
    finally:
        picking.release()
        os.unlink(answer)
    raise ValueError("Couldn't open a folder window here. Type the folder path instead.")


# --------------------------------------------------------------------------- local web server

class Handler(BaseHTTPRequestHandler):
    manager = None
    server_version = "Freshet"

    def log_message(self, *args):
        pass

    def reply(self, code, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        # The Host check stops other websites reaching us through DNS tricks; the token stops
        # any page or program that doesn't have it.
        port = self.server.server_address[1]
        if self.headers.get("Host") not in ("127.0.0.1:%d" % port, "localhost:%d" % port):
            self.reply(403, {"error": "Not allowed"})
            return False
        if self.path.startswith("/api/") and not secrets.compare_digest(
                self.headers.get("X-Token", "").encode(), self.manager.config["token"].encode()):
            self.reply(401, {"error": "Wrong or missing key"})
            return False
        return True

    def do_GET(self):
        if not self.allowed():
            return
        path, _, query = self.path.partition("?")
        if path == "/":
            self.reply(200, (HERE / "window.html").read_bytes(), "text/html")
        elif path == "/guide":
            self.reply(200, (HERE / "guide.html").read_bytes(), "text/html")
        elif path == "/api/guide":
            self.reply(200, {"folder": str(EXTENSION), "browsers": [name for name, _ in browsers()],
                             "connected": self.manager.extension})
        elif path == "/api/state":
            self.manager.extension = self.manager.extension or query == "extension"
            self.reply(200, self.manager.state(visible=query == "visible"))
        else:
            self.reply(404, {"error": "Not found"})

    def do_POST(self):
        if not self.allowed():
            return
        m = self.manager
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > 2_000_000:
                raise ValueError("Too much data")
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/add":
                urls = [u for u in body.get("urls", []) if u.strip()]
                if not urls:
                    raise ValueError("Paste at least one link.")
                extra = {k: body[k] for k in ("folder", "name", "sha256") if body.get(k)}
                if len(urls) > 1 and ("name" in extra or "sha256" in extra):
                    raise ValueError("A file name or checksum only works with one link at a time.")
                added = [d.id for d in m.add(*urls, ask=bool(body.get("ask")), **extra)]
                self.reply(200, {"added": added})
            elif self.path == "/api/capture":
                extra = {k: str(body.get(k) or "") for k in ("referrer", "agent", "cookie")}
                try:
                    d = m.capture(body["url"], body.get("mime"), int(body.get("size") or 0), **extra)
                except (OSError, http.client.HTTPException, ValueError, Fatal) as e:
                    why = explain(e) if isinstance(e, (OSError, http.client.HTTPException)) else str(e)
                    m.refuse(body["url"], why)
                    raise ValueError(why)
                m.refused = None
                self.reply(200, {"added": [d.id]})
            elif self.path == "/api/action":
                m.action(body.get("name"), body.get("id"))
                self.reply(200, {})
            elif self.path == "/api/place":
                m.place(body.get("id"), str(body.get("folder") or ""), str(body.get("name") or ""),
                        bool(body.get("stop_asking")))
                self.reply(200, {})
            elif self.path == "/api/pick":
                self.reply(200, {"folder": pick_folder(str(body.get("folder") or ""))})
            elif self.path == "/api/settings":
                m.change_settings(body)
                self.reply(200, {})
            elif self.path == "/api/quit":
                self.reply(200, {})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.reply(404, {"error": "Not found"})
        except (ValueError, KeyError, TypeError, AttributeError, OSError, Fatal) as e:
            self.reply(400, {"error": str(e)})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows the default would let a second copy share the port silently.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        # The usual version also looks up this computer's name on the network, which we don't use
        # and which can hold up the start for half a minute on a Mac.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        # A window that closes before its answer arrives is nothing to report.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def browsers():
    """The browsers on this computer that can take the extension and show a plain window."""
    if os.environ.get("FRESHET_BROWSER"):       # a Chrome-like browser of your choice
        return [("your browser", os.environ["FRESHET_BROWSER"])]
    if sys.platform == "darwin":
        places = [(name, str(folder / (app + ".app")))
                  for name, app in (("Brave", "Brave Browser"), ("Chrome", "Google Chrome"),
                                    ("Edge", "Microsoft Edge"), ("Chromium", "Chromium"))
                  for folder in (Path("/Applications"), Path.home() / "Applications")]
    elif os.name == "nt":
        roots = [os.environ.get(v) for v in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        places = [(name, os.path.join(root, tail)) for name, tail in (
            ("Brave", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
            ("Chrome", r"Google\Chrome\Application\chrome.exe"),
            ("Edge", r"Microsoft\Edge\Application\msedge.exe")) for root in roots if root]
    else:
        places = [(name, shutil.which(program)) for name, program in (
            ("Brave", "brave-browser"), ("Chrome", "google-chrome"), ("Chromium", "chromium"),
            ("Chromium", "chromium-browser"), ("Edge", "microsoft-edge"))]
    found = {}
    for name, place in places:
        if place and os.path.exists(place):
            found.setdefault(name, place)
    return list(found.items())


def app_window_commands(url, size="1040,720"):
    """Ways to open a plain window with no tabs or address bar, for the browsers found here."""
    options = ["--app=" + url, "--window-size=" + size]
    mac = sys.platform == "darwin" and not os.environ.get("FRESHET_BROWSER")
    return [(["open", "-na", place, "--args"] if mac else [place]) + options for _, place in browsers()]


def open_guide(config, browser=""):
    """Show how to add the extension, in the browser it is for: the one named, or the usual one."""
    url = "http://127.0.0.1:%d/guide#%s" % (config["port"], config["token"])
    if os.environ.get("FRESHET_BROWSER"):
        browser = "your browser"
    for name, place in browsers():
        if name == browser:
            mac = sys.platform == "darwin" and name != "your browser"
            subprocess.Popen((["open", "-a", place] if mac else [place]) + [url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
    webbrowser.open(url)


def keep_question_on_top():
    """Windows opens the small window behind the one in use, where nobody would see it. Lift it
    above the others, without taking the keyboard away from whatever is being typed."""
    import ctypes
    user32 = ctypes.WinDLL("user32")
    user32.FindWindowW.restype = ctypes.c_void_p
    for _ in range(100):
        window = user32.FindWindowW(None, "Freshet needs a folder")     # its title in window.html
        if window:                      # -1: always on top; 0x13: same place and size, not active
            user32.SetWindowPos(ctypes.c_void_p(window), ctypes.c_void_p(-1), 0, 0, 0, 0, 0x13)
            return
        time.sleep(0.1)


def open_window(config, asking=False):
    url = "http://127.0.0.1:%d/%s#%s" % (config["port"], "?ask" if asking else "", config["token"])
    for command in app_window_commands(url, "600,480" if asking else "1040,720"):
        try:
            subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            continue
        if asking and os.name == "nt":
            threading.Thread(target=keep_question_on_top, daemon=True).start()
        return
    webbrowser.open(url)


def call_running(config, path, body=None):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (config["port"], path),
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-Token": config.get("token", "")})
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with local.open(req, timeout=3) as r:
        return json.loads(r.read())


def open_at_login(wanted):
    """Mac: start with the computer, without a window. The Windows installer has its own option."""
    if not wanted:
        LOGIN_ITEM.unlink(missing_ok=True)
        return
    LOGIN_ITEM.parent.mkdir(parents=True, exist_ok=True)
    LOGIN_ITEM.write_bytes(plistlib.dumps({
        "Label": MAC_ID, "ProgramArguments": [sys.executable, "--no-window"], "RunAtLoad": True,
        "AssociatedBundleIdentifiers": [MAC_ID]}))


def step_aside():
    """Mac: opening an app that is already running does nothing, so nobody could get the window back.
    The app that was opened only starts the real one and ends; opening it again then works."""
    if sys.executable.startswith("/Volumes/") or "/AppTranslocation/" in sys.executable:
        give_up("Drag Freshet to your Applications folder first, then open it from there.")
    subprocess.Popen([sys.executable, "--stay"], start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})


def give_up(text):
    if MAC_APP:
        subprocess.run(["osascript", "-e", "on run argv", "-e", "activate", "-e",
                        'display dialog (item 1 of argv) with title "Freshet" buttons {"OK"} '
                        "default button 1", "-e", "end run", text],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name == "nt" and sys.stderr is None:          # started without a console
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "Freshet", 0x30)
    sys.exit(text)


def quit_running():
    """Stop the copy that is running, if there is one, and wait until it is really gone."""
    config = {**DEFAULTS, **read_json(CONFIG_FILE, {})}
    try:
        pid = call_running(config, "/api/state").get("pid")
        if os.name == "nt" and pid:
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32")
            kernel32.OpenProcess.restype = ctypes.c_void_p
            process = kernel32.OpenProcess(0x100000, False, pid)        # only allowed to wait for it
            call_running(config, "/api/quit", {})
            if process:
                kernel32.WaitForSingleObject(ctypes.c_void_p(process), 20000)
                kernel32.CloseHandle(ctypes.c_void_p(process))
            return
        call_running(config, "/api/quit", {})
        for _ in range(100):
            time.sleep(0.2)
            if pid:
                os.kill(pid, 0)         # sends nothing; fails once the process is gone
            else:
                call_running(config, "/api/state")
    except (OSError, ValueError):
        pass


def adopt_old_settings():
    """Carry settings, the extension key and unfinished downloads over from Downpour."""
    if (os.environ.get("FRESHET_HOME") or CONFIG_FILE.exists()
            or not (OLD_HOME / "config.json").exists()):
        return
    config = {**DEFAULTS, **read_json(OLD_HOME / "config.json", {})}
    try:
        call_running(config, "/api/state")
    except (OSError, ValueError):
        pass                            # good, the old version isn't running
    else:
        give_up("Downpour, the old version of Freshet, is still running. Quit it from its "
                "Settings, then start Freshet again.")
    items = read_json(OLD_HOME / "downloads.json", [])
    for d in items:
        if d.get("status") != "done" and d.get("name") and d.get("folder"):
            old = Path(d["folder"]) / (d["name"] + ".downpour")
            new = Path(d["folder"]) / (d["name"] + PART)
            try:
                if old.exists() and not new.exists():
                    replace(old, new)
            except OSError:
                pass                    # it will simply be downloaded again
    write_json(STATE_FILE, items)
    write_json(CONFIG_FILE, config)     # last: this is what says the move is complete


def hand_over(config, urls, window, guide):
    """If Freshet is already running, let that copy do the work."""
    try:
        running = call_running(config, "/api/state")
    except (OSError, ValueError):
        return False
    if running.get("version") != VERSION:
        quit_running()                  # Freshet was updated: the new version takes over
        return False
    if urls:
        try:
            call_running(config, "/api/add", {"urls": urls, "ask": window})
        except urllib.error.HTTPError as e:
            give_up(json.loads(e.read())["error"])
    if window:
        open_window(config)
    if guide:
        open_guide(config)
    return True


def main():
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(__doc__)
        return
    if args[:1] == ["--pick-folder"]:
        try:
            folder_window(*args[1:])
        except Exception:               # no tkinter or no screen
            sys.exit(1)
        return
    if "--quit" in args:
        quit_running()
        return
    if FROZEN and os.name == "nt":      # don't make the browser we open look for its parts here
        import ctypes
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    if MAC_APP and not args:
        step_aside()
        return
    guide = "--setup-extension" in args
    window = "--no-window" not in args and not guide
    urls = [a for a in args if not a.startswith("--")]

    adopt_old_settings()
    give_up_at = time.monotonic() + 6
    while True:
        config = {**DEFAULTS, **read_json(CONFIG_FILE, {})}
        if hand_over(config, urls, window, guide):
            return
        try:
            server = Server(("127.0.0.1", config["port"]), Handler)
            break
        except OSError:                 # perhaps another copy that is still starting: ask it again
            if time.monotonic() > give_up_at:
                give_up("Port %d is in use by another program. Change \"port\" in %s and in the "
                        "extension's options." % (config["port"], CONFIG_FILE))
            time.sleep(0.3)
    manager = Handler.manager = Manager()
    for u in urls:
        try:
            manager.add(u, ask=window)
        except ValueError as e:
            print(e, file=sys.stderr)
    if window:
        manager.popped = time.monotonic()
        threading.Timer(0.3, open_window, [manager.config]).start()
    if guide:
        threading.Timer(0.3, open_guide, [manager.config]).start()
    print("Freshet is running. Extension key: %s" % manager.config["token"])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    manager.close()


if __name__ == "__main__":
    main()
