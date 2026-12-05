const activity = document.getElementById("activity");
const statusLine = document.getElementById("refresh");
let previous = null;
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
    setTimeout(refresh, 3000);
  }
}
setTimeout(refresh, 3000);
