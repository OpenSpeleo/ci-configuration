const activity = document.getElementById("activity");
const statusLine = document.getElementById("refresh");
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
