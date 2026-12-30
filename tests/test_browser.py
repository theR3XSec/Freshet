#!/usr/bin/env python3
"""
Uses the window and the extension in a real browser, the way a person would.

  pip install playwright && python -m playwright install chromium
  python tests/test_browser.py            everything
  python tests/test_browser.py Extension  one group

The browser is a separate copy with an empty profile and nothing appears on screen.
Set SHOTS to a folder to keep screenshots, and TEST_BROWSER to the full path of another
Chrome-like browser to use that one, also with an empty profile.
"""

import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_freshet import App, DATA, ROOT, Site, free_port, start_site

try:
    from playwright.sync_api import Error, expect, sync_playwright
except ImportError:
    raise unittest.SkipTest("Playwright isn't installed") if __name__ != "__main__" else SystemExit(__doc__)

SHOTS = os.environ.get("SHOTS")
BROWSER = {"executable_path": os.environ["TEST_BROWSER"]} if os.environ.get("TEST_BROWSER") else {
    "channel": "chromium"}
SMALL = DATA[:200_000]


class Shop(Site):
    """The awkward server, plus a page with links and a file that needs a cookie."""

    def serve(self, path, busy):
        if path == "/page":
            body = "".join('<p><a href="%s">%s</a></p>' % (p, p) for p in (
                "/ext.zip", "/kept.zip", "/small.zip", "/private.zip", "/refused.zip", "/menu.zip")).encode()
            self.head(200, len(body), Content_Type="text/html", Set_Cookie="member=yes; Path=/")
            return self.wfile.write(body)
        if path == "/small.zip":
            self.head(200, len(SMALL), Content_Type="application/zip")
            return self.wfile.write(SMALL)
        if path == "/private.zip" and "member=yes" not in self.headers.get("Cookie", ""):
            return self.head(403)
        if path == "/refused.zip" and "Range" in self.headers:      # it only likes the browser
            return self.head(403)
        super().serve(path, busy)


class BrowserCase(unittest.TestCase):
    EXTENSION = False
    ASK = False

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="freshet-test-"))
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        self.site = start_site(Shop)
        self.addCleanup(self.site.server_close)
        self.addCleanup(self.site.shutdown)
        self.play = sync_playwright().start()
        self.addCleanup(self.play.stop)
        self.app = App(self.work / "app", {"FRESHET_BROWSER": self.popup_browser()})
        self.addCleanup(lambda: self.app.proc and self.app.proc.poll() is None and self.app.proc.kill())
        self.app.start()
        self.app.api("settings", {"ask": self.ASK})
        extension = str(ROOT / "extension")
        self.browser = self.play.chromium.launch_persistent_context(
            str(self.work / "profile"), **BROWSER, headless=True, accept_downloads=True,
            viewport={"width": 1040, "height": 720}, downloads_path=str(self.work / "browser"),
            args=["--disable-extensions-except=" + extension, "--load-extension=" + extension]
            if self.EXTENSION else [])
        self.addCleanup(self.browser.close)
        self.problems = []
        self.browser.on("weberror", lambda e: self.problems.append(str(e.error)))

    def tearDown(self):
        self.assertEqual(self.problems, [], "errors in the page")
        self.assertEqual(self.app.quit(), 0)
        self.assertEqual(self.app.errors.read_text(), "")

    def popup_browser(self):
        return sys.executable           # not a browser: nothing opens

    def open(self):
        page = self.browser.new_page()
        page.goto("http://127.0.0.1:%d/#tok" % self.app.port)
        return page

    def shot(self, page, name):
        if SHOTS:
            page.wait_for_timeout(200)
            page.screenshot(path=str(Path(SHOTS) / (name + ".png")))

    def assertSaved(self, path, data=DATA):
        end = time.monotonic() + 30
        while not path.exists() and time.monotonic() < end:
            time.sleep(0.1)
        self.assertTrue(path.exists(), "%s never arrived" % path)
        self.assertTrue(path.read_bytes() == data, "the content differs")


class Window(BrowserCase):
    def test_add_links(self):
        page = self.open()
        expect(page.get_by_text("Nothing to download yet")).to_be_visible()
        self.shot(page, "empty")
        page.get_by_role("button", name="Add links").first.click()
        box = page.locator("#add")
        expect(box.locator("[name=folder]")).to_have_value(str(self.app.folder))
        box.locator("[name=urls]").fill("ftp://nope/x")
        box.get_by_role("button", name="Download", exact=True).click()
        expect(box.get_by_role("alert")).to_contain_text("isn't an http or https link")
        self.shot(page, "add")
        box.locator("[name=urls]").fill(self.site.url + "/usual.zip")
        box.get_by_role("button", name="Download", exact=True).click()
        expect(box).to_be_hidden()
        expect(page.locator("article.done")).to_have_count(1, timeout=30000)
        self.assertSaved(self.app.folder / "Archives" / "usual.zip")

        page.get_by_role("button", name="Add links").first.click()
        box.locator("[name=urls]").fill(self.site.url + "/other.zip")
        box.locator("[name=folder]").fill(str(self.work / "picked"))
        box.get_by_role("button", name="Download", exact=True).click()
        expect(page.locator("article.done")).to_have_count(2, timeout=30000)
        self.assertSaved(self.work / "picked" / "other.zip")

        page.get_by_role("button", name="More for other.zip").click()
        page.get_by_role("menuitem", name="Delete file").click()
        page.locator("#confirm").get_by_role("button", name="Delete file").click()
        expect(page.locator("article")).to_have_count(1)
        self.assertFalse((self.work / "picked" / "other.zip").exists())

    def test_icons_and_types(self):
        kinds = {"usual.zip": "zip", "song.mp3": "music", "film.mp4": "video", "table.csv": "sheet", "plain.xyz": "other"}
        self.app.api("add", {"urls": [self.site.url + "/" + name for name in kinds]})
        page = self.open()
        expect(page.locator("article.done")).to_have_count(5, timeout=30000)
        for name, kind in kinds.items():
            icon = page.locator("article").filter(has_text=name).locator(".icon")
            expect(icon).to_have_attribute("data-kind", kind)
            expect(icon.locator("svg")).to_be_visible()
        self.shot(page, "types")

        types = page.locator("#filters")
        types.get_by_role("button", name="Music").click()
        expect(page.get_by_role("heading", level=1)).to_have_text("Music")
        expect(page.locator("article .name")).to_have_text(["song.mp3"])
        page.get_by_role("button", name="Clear finished").click()       # only what is in view
        expect(page.get_by_text("Nothing in the list is of this type.")).to_be_visible()
        types.get_by_role("button", name="Documents").click()           # a table is a document too
        expect(page.locator("article .name")).to_have_text(["table.csv"])
        types.get_by_role("button", name="All downloads").click()
        expect(page.locator("article")).to_have_count(4)

        more = page.get_by_role("button", name="More for film.mp4")
        more.press("Enter")
        expect(page.get_by_role("menuitem", name="Remove from list")).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(page.get_by_role("menuitem", name="Delete file")).to_be_focused()
        page.keyboard.press("Escape")
        expect(page.get_by_role("menu")).to_be_hidden()
        expect(more).to_be_focused()
        more.click()
        page.get_by_role("menuitem", name="Remove from list").click()
        expect(page.locator("article")).to_have_count(3)
        self.assertSaved(self.app.folder / "Video" / "film.mp4")        # off the list, still on the disk
        page.get_by_role("button", name="Clear finished").click()
        expect(page.get_by_text("Nothing to download yet")).to_be_visible()

    def test_paste_pause_resume_and_settings(self):
        page = self.open()
        expect(page.get_by_text("Nothing to download yet")).to_be_visible()
        page.evaluate("""text => { const d = new DataTransfer(); d.setData("text", text);
            dispatchEvent(new ClipboardEvent("paste", {clipboardData: d})); }""", self.site.url + "/slow.bin")
        page.locator("#add").get_by_role("button", name="Download", exact=True).click()
        expect(page.locator("article .facts")).to_contain_text("connections", timeout=10000)
        self.shot(page, "downloading")
        page.get_by_role("button", name="Pause slow.bin").click()
        expect(page.locator("article.paused")).to_be_visible()
        page.get_by_role("button", name="Settings").click()
        box = page.locator("#settings")
        self.shot(page, "settings")
        box.locator("[name=connections]").fill("4")
        box.locator("[name=ask]").check()
        box.get_by_role("button", name="Save settings").click()
        expect(box).to_be_hidden()
        settings = self.app.api("state")[1]["settings"]
        self.assertEqual((settings["connections"], settings["ask"]), (4, True))
        page.get_by_role("button", name="Resume slow.bin").click()
        expect(page.locator("article.done")).to_be_visible(timeout=30000)
        self.assertSaved(self.app.folder / "Other" / "slow.bin")


class Question(BrowserCase):
    ASK = True

    def capture(self, path):
        code, reply = self.app.api("capture", {"url": self.site.url + path})
        self.assertEqual(code, 200, reply)
        return reply["added"][0]

    def test_asked_one_at_a_time(self):
        page, box = self.open(), None
        box = page.locator("#place")
        self.capture("/one.zip")
        expect(box).to_contain_text("one.zip, 12.0 MB")
        self.capture("/two.zip")
        expect(box.locator("[name=folder]")).to_have_value(str(self.app.folder / "Archives"))
        self.shot(page, "question")
        box.locator("[name=folder]").fill("not a full path")
        page.wait_for_timeout(1200)             # the list refreshes; typing must survive it
        expect(box.locator("[name=folder]")).to_have_value("not a full path")
        box.get_by_role("button", name="Save here").click()
        expect(box.get_by_role("alert")).to_contain_text("full folder path")
        box.locator("[name=folder]").fill(str(self.work / "picked"))
        box.locator("[name=name]").fill("renamed.zip")
        box.get_by_role("button", name="Save here").click()
        self.assertSaved(self.work / "picked" / "renamed.zip")
        expect(box).to_contain_text("two.zip, 12.0 MB")
        page.keyboard.press("Escape")           # not now
        expect(box).to_be_hidden()
        page.wait_for_timeout(1200)
        expect(box).to_be_hidden()
        page.get_by_role("button", name="Choose folder two.zip").click()
        box.get_by_role("button", name="Don't download").click()
        expect(page.locator("article")).to_have_count(1)


class SmallWindow(BrowserCase):
    """No window is open, so the app has to open one by itself."""
    ASK = True

    def popup_browser(self):
        self.debug_port = free_port()
        options = ["--headless=new", "--user-data-dir=%s" % (self.work / "popup"), "--no-first-run",
                   "--remote-debugging-port=%d" % self.debug_port]
        if sys.platform.startswith("linux"):
            options.append("--no-sandbox")
        program = self.play.chromium.executable_path
        edge = Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if os.name == "nt" and edge.exists():   # the test browser sometimes gets stuck starting there
            program = str(edge)
        command = " ".join('"%s"' % part for part in [program] + options)
        if os.name == "nt":
            script = self.work / "browser.bat"
            script.write_text("@%s %%*\n" % command)
        else:
            script = self.work / "browser.sh"
            script.write_text('#!/bin/sh\nexec %s "$@"\n' % command)
            script.chmod(0o755)
        return str(script)

    def test_opens_asks_and_closes(self):
        self.assertEqual(self.app.api("capture", {"url": self.site.url + "/popup.zip"})[0], 200)
        # Connecting while the browser is still starting can hang, so first wait for it to say
        # that our page is there.
        address, end, titles = "http://127.0.0.1:%d" % self.debug_port, time.monotonic() + 40, []
        while "Freshet needs a folder" not in titles:
            self.assertLess(time.monotonic(), end, "no window asked: %s" % titles)
            time.sleep(0.3)
            try:
                with App.local.open(address + "/json", timeout=5) as r:
                    titles = [t["title"] for t in json.load(r) if t["type"] == "page"]
            except OSError:
                pass
        popup = self.play.chromium.connect_over_cdp(address)
        # A hidden browser stays on after its last window closes, so tell it to go.
        self.addCleanup(lambda: popup.new_browser_cdp_session().send("Browser.close"))
        page = next(p for c in popup.contexts for p in c.pages if "?ask" in p.url)
        box = page.locator("#place")
        expect(box).to_contain_text("popup.zip")
        expect(page.locator("header")).to_be_hidden()
        expect(page).to_have_title("Freshet needs a folder")    # freshet.py finds it by this name
        self.shot(page, "small-window")
        box.locator("[name=folder]").fill(str(self.work / "picked"))
        with page.expect_event("close", timeout=10000):
            box.get_by_role("button", name="Save here").click()
        self.assertSaved(self.work / "picked" / "popup.zip")


class Extension(BrowserCase):
    EXTENSION = True

    def setUp(self):
        super().setUp()
        workers = self.browser.service_workers
        self.worker = workers[0] if workers else self.browser.wait_for_event("serviceworker")
        self.id = self.worker.url.split("/")[2]
        self.options = self.browser.new_page()
        for last in (False, False, True):
            try:
                self.options.goto("chrome-extension://%s/options.html" % self.id)
                break
            except Error:               # a new extension opens this page itself, maybe just now
                if last:
                    raise
                self.options.wait_for_timeout(500)
        expect(self.options.locator("#port")).to_have_value("9614")     # it has loaded its settings

    def connect(self, key="tok"):
        self.options.locator("#key").fill(key)
        self.options.locator("#port").fill(str(self.app.port))
        self.options.get_by_role("button", name="Save and test").click()

    def click(self, path):
        page = self.browser.new_page()
        page.goto(self.site.url + "/page")
        page.get_by_text(path).click()
        return page

    def browser_downloads(self):
        return self.worker.evaluate("chrome.downloads.search({}).then(l => l.map(d => [d.url, d.state]))")

    def wait_for_browser(self, path):
        end = time.monotonic() + 20
        while [self.site.url + path, "complete"] not in self.browser_downloads():
            self.assertLess(time.monotonic(), end, self.browser_downloads())
            time.sleep(0.2)

    def test_options_page(self):
        self.connect("wrong")
        expect(self.options.locator("#result")).to_contain_text("that key is wrong")
        self.connect()
        expect(self.options.locator("#result")).to_have_text("Saved. Connected to Freshet.")
        self.shot(self.options, "extension-options")

    def test_guide_connects_by_itself(self):
        guide = self.browser.new_page()
        guide.goto("http://127.0.0.1:%d/guide#tok" % self.app.port)
        folder = guide.locator("#folder")
        expect(folder).to_have_value(re.compile("extension$"))
        self.assertTrue((Path(folder.input_value()) / "manifest.json").exists())
        expect(guide.locator("#status")).to_contain_text("Waiting")
        self.shot(guide, "guide")
        # The browser runs this when the extension is added, which a hidden browser can't be told to do.
        self.assertTrue(self.worker.evaluate("connectThroughGuide()"))
        expect(guide.locator("#status")).to_contain_text("Connected", timeout=15000)
        self.shot(guide, "guide-done")
        self.click("/ext.zip")
        self.assertSaved(self.app.folder / "Archives" / "ext.zip")

    def test_download_goes_to_the_app(self):
        self.connect()
        expect(self.options.locator("#result")).to_have_text("Saved. Connected to Freshet.")
        self.click("/ext.zip")
        self.assertSaved(self.app.folder / "Archives" / "ext.zip")
        expect(self.options.locator("#last")).to_contain_text("ext.zip. Sent to Freshet")
        self.assertEqual(self.browser_downloads(), [], "the browser kept its own copy too")
        self.click("/private.zip")              # needs the site's cookie
        self.assertSaved(self.app.folder / "Archives" / "private.zip")

    def test_asks_when_told_to(self):
        self.app.api("settings", {"ask": True})
        self.connect()
        expect(self.options.locator("#result")).to_have_text("Saved. Connected to Freshet.")
        self.click("/ext.zip")
        page = self.open()
        box = page.locator("#place")
        expect(box).to_contain_text("ext.zip")
        box.locator("[name=folder]").fill(str(self.work / "picked"))
        box.get_by_role("button", name="Save here").click()
        self.assertSaved(self.work / "picked" / "ext.zip")

    def test_browser_keeps_what_the_app_cannot_take(self):
        self.connect()
        expect(self.options.locator("#result")).to_have_text("Saved. Connected to Freshet.")
        self.click("/small.zip")                # under the size limit
        self.wait_for_browser("/small.zip")
        self.click("/refused.zip")
        self.wait_for_browser("/refused.zip")
        expect(self.options.locator("#last")).to_contain_text("Left with the browser")
        self.assertEqual(self.app.items, [])
        expect(self.open().locator("#left")).to_contain_text("The browser kept refused.zip")

    def test_app_not_running(self):
        self.connect()
        expect(self.options.locator("#result")).to_have_text("Saved. Connected to Freshet.")
        self.assertEqual(self.app.quit(), 0)
        self.click("/kept.zip")
        self.wait_for_browser("/kept.zip")
        expect(self.options.locator("#last")).to_contain_text("Freshet isn't running")
        self.app.start()


if __name__ == "__main__":
    unittest.main()
