const activity = document.getElementById("activity");
const statusLine = document.getElementById("refresh");
const installer = document.querySelector(".worker-install");
if (installer) {
  const feedback = document.getElementById("install-feedback");
  const hint = feedback.textContent;
  installer.addEventListener("change", () => { feedback.textContent = hint; });
  document.getElementById("copy-install").addEventListener("click", async () => {
    const panel = document.getElementById("install-windows").checked ? ".windows" : ".unix";
    const code = installer.querySelector(panel + " code");
    try {
      await navigator.clipboard.writeText(code.textContent);
      feedback.textContent = "Command copied.";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      feedback.textContent = document.execCommand("copy") ? "Command copied." : "Command selected. Copy it to your clipboard.";
    }
  });
}
let previous = null;
const localTime = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "long"});
function renderTimes() {
  for (const el of activity.querySelectorAll("time[datetime]")) {
    el.textContent = localTime.format(new Date(el.dateTime));
  }
  for (const el of activity.querySelectorAll("time[data-heartbeat]")) {
    const seconds = Math.max(0, Math.floor(Date.now() / 1000) - Number(el.dataset.heartbeat));
    const [unit, size] = [["day", 86400], ["hour", 3600], ["minute", 60], ["second", 1]].find(([, size]) => seconds >= size) || ["second", 1];
    const value = Math.floor(seconds / size);
    el.textContent = value + " " + unit + (value === 1 ? "" : "s") + " ago";
  }
}
renderTimes();
async function refresh() {
  try {
    const response = await fetch("/activity", {cache: "no-store", signal: AbortSignal.timeout(8000)});
    if (response.status === 401) {
      window.location.replace("/login");
      return;
    }
    if (!response.ok) throw new Error("Dashboard unavailable");
    const html = await response.text();
    if (html !== previous) {
      activity.innerHTML = html;
      if (Boolean(activity.querySelector("#worker-setup")) !== Boolean(installer)) {
        window.location.reload();
        return;
      }
      previous = html;
    }
    statusLine.textContent = "Live · refreshes every 3s";
  } catch {
    statusLine.textContent = "Disconnected · retrying";
  } finally {
    renderTimes();
    setTimeout(refresh, 3000);
  }
}
setTimeout(refresh, 3000);
