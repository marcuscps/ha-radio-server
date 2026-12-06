import { fetchStatus } from "./api.js";
import { renderStatus } from "./ui.js";

const REFRESH_MS = 10000;
const refreshed = document.getElementById("refreshed");
let inFlight = false;

async function refresh() {
  if (inFlight) return;
  inFlight = true;

  try {
    const data = await fetchStatus();
    renderStatus(data, refresh);
    refreshed.textContent =
      `Last refreshed: ${new Date(data.generated_at).toLocaleString()}`;
  } catch (error) {
    refreshed.textContent = `Unable to retrieve status: ${error.message}`;
  } finally {
    inFlight = false;
  }
}

refresh();
setInterval(refresh, REFRESH_MS);
