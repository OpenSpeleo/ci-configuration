const activity = document.getElementById("activity");
const statusLine = document.getElementById("refresh");
const installer = document.querySelector(".worker-install");
if (installer) {
  const feedback = document.getElementById("install-feedback");
  const hint = feedback.textContent;
  installer.addEventListener("change", () => { feedback.textContent = hint; });
  for (const field of installer.querySelectorAll(".install-command")) {
    const button = field.querySelector("button");
    const status = button.querySelector("[role=status]");
    let reset;
    button.addEventListener("click", async () => {
      clearTimeout(reset);
      try {
        await copyCommand(field.querySelector("code").textContent);
        feedback.textContent = hint;
        status.textContent = "Copied";
        button.setAttribute("aria-label", "Copied");
      } catch {
        feedback.textContent = "Select the command and copy it manually.";
        status.textContent = "";
        button.setAttribute("aria-label", "Copy command");
        return;
      }
      reset = setTimeout(() => {
        status.textContent = "";
        button.setAttribute("aria-label", "Copy command");
      }, 2000);
    });
  }
}
async function copyCommand(text) {
  if (navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // The browser can deny clipboard access even on HTTPS.
    }
  }
  // LAN dashboards served over HTTP use the copy event without selecting page text.
  let handled = false;
  const onCopy = (event) => {
    if (event.clipboardData) {
      event.clipboardData.setData("text/plain", text);
      event.preventDefault();
      handled = true;
    }
  };
  document.addEventListener("copy", onCopy);
  try {
    if (!document.execCommand("copy") || !handled) throw new Error("Copy unavailable");
  } finally {
    document.removeEventListener("copy", onCopy);
  }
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
