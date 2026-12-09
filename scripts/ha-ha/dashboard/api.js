export async function fetchStatus() {
  const response = await fetch("/api/status", { cache: "no-store" });
  if (response.status === 401) {
    window.location = "/login";
    throw new Error("Authentication required");
  }
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}`);
  }
  return response.json();
}

export async function postControl({ service, check, action, csrf, token }) {
  const headers = { "Content-Type": "application/json" };
  if (csrf) headers["X-CSRF-Token"] = csrf;
  if (token) headers["X-HA-Control-Token"] = token;

  const response = await fetch("/api/control", {
    method: "POST",
    cache: "no-store",
    headers,
    body: JSON.stringify({ service, check, action }),
  });

  let payload = {};
  try {
    payload = await response.json();
  } catch {
    payload = {};
  }

  if (response.status === 401) {
    window.location = "/login";
    throw new Error("Authentication required");
  }
  if (!response.ok) {
    throw new Error(payload.error || `HTTP ${response.status}`);
  }
  return payload;
}

export async function postLogout(csrf) {
  const response = await fetch("/api/logout", {
    method: "POST",
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": csrf || "",
    },
    body: "{}",
  });

  if (!response.ok && response.status !== 401) {
    let payload = {};
    try {
      payload = await response.json();
    } catch {
      payload = {};
    }
    throw new Error(payload.error || `HTTP ${response.status}`);
  }
  return true;
}
