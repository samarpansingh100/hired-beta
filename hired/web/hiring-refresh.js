if (document.body.dataset.feedRefreshing === "true") {
  const startedAt = Date.now();

  async function checkFeedStatus() {
    if (Date.now() - startedAt > 90_000) return;
    try {
      const response = await fetch("/hiring-status", { cache: "no-store", credentials: "same-origin" });
      if (response.ok) {
        const status = await response.json();
        if (!status.refreshing) {
          window.location.reload();
          return;
        }
      }
    } catch (_) {
      // Keep the company directory usable if the optional status check fails.
    }
    window.setTimeout(checkFeedStatus, 2500);
  }

  window.setTimeout(checkFeedStatus, 1500);
}
