const membership = document.getElementById("repository-status");
let previous = null;
async function refreshMembership() {
  try {
    const response = await fetch("/repositories/status", {cache: "no-store", signal: AbortSignal.timeout(8000)});
    if (response.status === 401) {
      window.location.replace("/login");
      return;
    }
    if (response.ok) {
      const html = await response.text();
      if (html !== previous && !membership.contains(document.activeElement)) {
        membership.innerHTML = html;
        previous = html;
      }
    }
  } catch {
    // Keep the last confirmed membership during transient transport failures.
  } finally {
    setTimeout(refreshMembership, 5000);
  }
}
if (membership) setTimeout(refreshMembership, 5000);
