const form = document.getElementById("login-form");
const username = document.getElementById("login-username");
const password = document.getElementById("login-password");
const error = document.getElementById("login-error");
const submit = document.getElementById("login-submit");

function showError(message) {
  error.textContent = message || "";
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submit.disabled) return;

  const user = username.value.trim();
  if (!user || !password.value) {
    showError("Enter your username and password.");
    return;
  }

  submit.disabled = true;
  submit.textContent = "Signing in…";
  showError("");

  try {
    const response = await fetch("/api/login", {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: user,
        password: password.value,
      }),
    });

    let payload = {};
    try {
      payload = await response.json();
    } catch {
      payload = {};
    }

    if (response.ok) {
      window.location = "/";
      return;
    }

    if (response.status === 429) {
      const retry = Number(payload.retry_after || 0);
      showError(
        retry > 0
          ? `Too many failed attempts. Try again in ${retry} seconds.`
          : "Too many failed attempts. Try again later.",
      );
    } else if (response.status === 503) {
      showError("Sign-in is unavailable because the server has no valid credential file.");
    } else {
      showError(payload.error || "Sign-in failed.");
    }
  } catch (errorObject) {
    showError(`Sign-in failed: ${errorObject.message}`);
  } finally {
    submit.disabled = false;
    submit.textContent = "Sign in";
  }
});

username.focus();
