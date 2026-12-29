// Hands browser downloads to Freshet. If the app isn't running, or it can't get the same
// file, nothing is cancelled and the browser simply carries on with its own download.

const DEFAULTS = {key: "", port: 9614, catchAll: true, minMB: 1};
const settings = () => chrome.storage.local.get(DEFAULTS);

async function send(path, body) {
  const {key, port} = await settings();
  const r = await fetch(`http://127.0.0.1:${port}/api/${path}`, {
    method: "POST", headers: {"X-Token": key}, body: JSON.stringify(body),
  });
  const data = await r.json();
  if (!r.ok) throw new Error(data.error);
  return data;
}

async function cookiesFor(url) {
  try {
    return (await chrome.cookies.getAll({url})).map(c => `${c.name}=${c.value}`).join("; ");
  } catch { return ""; }
}

// Show what happened on the icon, and keep it for the options page.
let tick;
function report(ok, url, text) {
  let name = url;
  try { name = decodeURIComponent(new URL(url).pathname.split("/").pop()) || new URL(url).host; } catch {}
  chrome.storage.local.set({last: {ok, name, text, at: Date.now()}});
  chrome.action.setTitle({title: `Freshet: ${text}`});
  chrome.action.setBadgeText({text: ok ? "\u2713" : "!"});
  chrome.action.setBadgeBackgroundColor({color: ok ? "#2c7a55" : "#a8352a"});
  clearTimeout(tick);
  if (ok) tick = setTimeout(() => chrome.action.setBadgeText({text: ""}), 4000);
}
const reason = e => e instanceof TypeError ? "Freshet isn't running" : e.message === "Wrong or missing key"
  ? "the extension key is wrong; copy it again from Freshet's settings" : e.message;

async function capture(url, extra) {
  await send("capture", {
    url, agent: navigator.userAgent, cookie: await cookiesFor(url), ...extra,
  });
  report(true, url, "Sent to Freshet");
}

chrome.downloads.onCreated.addListener(async item => {
  const s = await settings();
  if (!s.catchAll || item.state !== "in_progress") return;
  if (item.byExtensionId || item.incognito || !/^https?:/i.test(item.url)) return;
  if (item.totalBytes >= 0 && item.totalBytes < s.minMB * 1048576) return;
  if (!s.key) {
    report(false, item.url, "Left with the browser: no extension key yet. Click the icon to add it");
    return;
  }
  try {
    await capture(item.url, {
      referrer: item.referrer, mime: item.mime, size: Math.max(0, item.totalBytes),
    });
  } catch (e) {
    report(false, item.url, "Left with the browser: " + reason(e));
    return;
  }
  // The app has it. Drop the browser's copy, including the small-file case where it finished first.
  const [now] = await chrome.downloads.search({id: item.id});
  if (now?.state === "complete") await chrome.downloads.removeFile(item.id).catch(() => {});
  else await chrome.downloads.cancel(item.id).catch(() => {});
  await chrome.downloads.erase({id: item.id});
});

// Freshet's setup guide is open while somebody adds the extension, and its address holds the key.
// Use it, so nothing has to be copied. This only happens when the extension is added or reloaded,
// or when it starts without a key.
async function connectThroughGuide() {
  for (const tab of await chrome.tabs.query({url: "http://127.0.0.1/guide"})) {
    try {
      const {port, hash} = new URL(tab.url), key = hash.slice(1);
      const r = await fetch(`http://127.0.0.1:${port}/api/state?extension`, {headers: {"X-Token": key}});
      if (!r.ok) continue;
      await chrome.storage.local.set({key, port: +port});
      await chrome.tabs.update(tab.id, {active: true});
      return true;
    } catch {}
  }
  return false;
}

settings().then(s => s.key || connectThroughGuide());

chrome.runtime.onInstalled.addListener(async ({reason}) => {
  chrome.contextMenus.removeAll(() => chrome.contextMenus.create({
    id: "send", title: "Download with Freshet", contexts: ["link", "image", "video", "audio"],
  }));
  if (!await connectThroughGuide() && reason === "install") chrome.runtime.openOptionsPage();
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const url = info.linkUrl || info.srcUrl;
  try {
    await capture(url, {referrer: info.pageUrl});
  } catch (e) {
    report(false, url, "Couldn't send it: " + reason(e));
  }
});

chrome.action.onClicked.addListener(async () => {
  const {key, port} = await settings();
  if (key) chrome.tabs.create({url: `http://127.0.0.1:${port}/#${key}`});
  else chrome.runtime.openOptionsPage();
});
