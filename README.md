# Freshet

A free download manager for Windows, macOS and Linux. It fetches each file over several
connections at once, picks up where it left off after a pause, crash or restart, and takes over
downloads from your browser.

![Freshet downloading several files](docs/window.png)

- **Fast:** up to 32 connections per file, with a speed limit if you want one
- **Doesn't start over:** pause and resume, even after a restart, on sites that allow it
- **Asks where to save**, or sorts files into folders by type
- **Works from the browser:** Chrome, Brave, Edge and Chromium, including downloads that need you
  to be signed in
- **Checks SHA-256** when you give it a checksum
- **Private:** no account, no ads and no tracking; everything stays on your computer

## Install

### Windows

1. Download **Freshet-Setup** from the [latest release](../../releases/latest) and open it. It
   doesn't need an administrator password.
2. On the last page, leave **Add Freshet to my browser** ticked. A short guide opens and takes you
   through it.

Windows may say it doesn't know the publisher, because the installer isn't signed. Choose
**More info**, then **Run anyway**.

### macOS

Install Python 3.9 or newer from [python.org](https://www.python.org/downloads/macos/), download
this project (**Code > Download ZIP**), and double-click `Start Freshet.command`. If macOS won't open
it, run `python3 app/freshet.py` in Terminal from the project folder.

### Linux

With Python 3.9 or newer, run `python3 app/freshet.py` in the project folder.

## Add it to your browser

In Freshet, open **Settings** and press **Set up extension**. The guide shows three steps and
connects the extension for you. Leave the browser's Developer mode on afterwards.

Downloads over 1 MB then go to Freshet. If it isn't running, or it can't get the same file, the
browser downloads as usual. You can also right-click a link and choose **Download with Freshet**.

## Choose where things are saved

![Freshet asking where to save a file](docs/save.png)

When a download arrives from the browser, Freshet asks where to put it. To stop the questions, tick
**Don't ask again**, or turn off **Ask where to save each download** in Settings. Everything then goes
to your usual folder.

## Good to know

- Closing the window leaves downloads running. To stop, use **Settings > Quit Freshet**.
  Unfinished downloads carry on next time.
- To start it with the computer: on Windows, leave that option ticked in the installer. On macOS, add
  `Start Freshet.command` under System Settings > General > Login Items. On Linux, add
  `python3 /path/to/app/freshet.py --no-window` to your startup applications.
- If a site complains or slows down, lower **Connections per file**.
- Settings and the download list are in `.freshet` in your home folder. Uninstalling leaves them there.
- The extension passes a site's cookies along so that signed-in downloads work. They are kept in
  memory only, so after a restart such a download may need starting again from the browser.
- Freshet's window opens in Brave, Chrome, Edge or Chromium, whichever it finds first. To use
  another Chrome-like browser, set `FRESHET_BROWSER` to the full path of its program.

## For developers

| Folder | What's in it |
|---|---|
| `app` | The program: one Python file with no dependencies, and its two pages |
| `extension` | The browser extension |
| `packaging` | The Windows installer |
| `tests` | The tests, which GitHub Actions runs on Windows, macOS and Linux |

**Tests:** `python tests/test_freshet.py` runs the app against an awkward test server, with temporary
settings. `python tests/test_browser.py` uses the window and extension in a hidden browser; it needs
`pip install playwright` and `python -m playwright install chromium` first.

**Windows installer:** install [Inno Setup](https://jrsoftware.org/isinfo.php), then run
`pip install pyinstaller` and `python packaging/build_windows.py`. The result is in `dist`.

## License

[MIT](LICENSE)
