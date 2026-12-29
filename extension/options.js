const $ = id => document.getElementById(id);
const DEFAULTS = {key: "", port: 9614, catchAll: true, minMB: 1};

chrome.storage.local.get(DEFAULTS).then(s => {
  $("key").value = s.key; $("port").value = s.port;
  $("minMB").value = s.minMB; $("catchAll").checked = s.catchAll;
});

document.querySelector("form").onsubmit = async e => {
  e.preventDefault();
  const s = {key: $("key").value.trim(), port: +$("port").value || 9614,
             minMB: +$("minMB").value || 0, catchAll: $("catchAll").checked};
  await chrome.storage.local.set(s);
  try {
    const r = await fetch(`http://127.0.0.1:${s.port}/api/state?extension`, {headers: {"X-Token": s.key}});
    $("result").textContent = r.ok ? "Saved. Connected to Freshet."
      : "Saved, but that key is wrong. Copy it again from Freshet's settings.";
  } catch {
    $("result").textContent = "Saved, but Freshet isn't running.";
  }
};

function showLast({last}) {
  if (!last) return;
  $("last").hidden = false;
  const time = new Date(last.at).toLocaleTimeString("en-GB", {hour: "2-digit", minute: "2-digit"});
  $("last").textContent = `Last download, ${time}: ${last.name}. ${last.text}.`;
}
chrome.storage.local.get("last").then(showLast);
chrome.storage.onChanged.addListener(c => c.last && showLast({last: c.last.newValue}));
