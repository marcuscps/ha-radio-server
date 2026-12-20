import { postControl, postLogout } from "./api.js";

let controlToken = null;
let csrfToken = null;
let controlsEnabled = false;
let authEnabled = false;
let logoutWired = false;
let vipWired = false;
let currentVip = null;
let currentVipRefresh = null;

function statusClass(value) {
  const name = String(value ?? "UNKNOWN")
    .trim()
    .toUpperCase()
    .replace(/[^A-Z_]+/g, "_");
  return name || "UNKNOWN";
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function factList(container, entries) {
  container.replaceChildren();
  for (const [label, value] of Object.entries(entries)) {
    const structured = value && typeof value === "object";
    const text = structured ? value.text : value;
    const status = structured ? value.status : value;
    const row = element("div", "item");
    row.append(element("span", null, label));
    row.append(element("strong", `status ${statusClass(status)}`, text));
    container.append(row);
  }
}

function formatTimestamp(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function setControlMessage(text, isError = false) {
  const region = document.getElementById("control-message");
  if (!region) return;
  region.textContent = text || "";
  region.className = isError
    ? "control-message error"
    : "control-message muted";
}

let controlDialog = null;
let controlDialogState = null;
let controlDialogBusy = false;

function ensureControlDialog() {
  if (controlDialog) return controlDialog;

  const dialog = document.getElementById("control-dialog");
  if (!dialog) return null;

  controlDialog = {
    dialog,
    form: document.getElementById("control-form"),
    title: document.getElementById("control-dialog-title"),
    description: document.getElementById("control-dialog-description"),
    current: document.getElementById("control-dialog-current"),
    warning: document.getElementById("control-dialog-warning"),
    confirmLabel: document.getElementById("control-confirm-label"),
    confirmName: document.getElementById("control-confirm-name"),
    confirmInput: document.getElementById("control-confirm-input"),
    error: document.getElementById("control-dialog-error"),
    submit: document.getElementById("control-submit"),
    cancel: document.getElementById("control-cancel"),
  };

  controlDialog.form.addEventListener("submit", submitControlDialog);
  controlDialog.confirmInput.addEventListener("input", updateControlDialog);
  controlDialog.cancel.addEventListener("click", () => {
    if (!controlDialogBusy) controlDialog.dialog.close();
  });
  controlDialog.dialog.addEventListener("cancel", (event) => {
    if (controlDialogBusy) event.preventDefault();
  });
  controlDialog.dialog.addEventListener("close", resetControlDialog);
  controlDialog.dialog.addEventListener("click", (event) => {
    if (event.target === controlDialog.dialog && !controlDialogBusy) {
      controlDialog.dialog.close();
    }
  });

  return controlDialog;
}

function resetControlDialog() {
  controlDialogState = null;
  controlDialogBusy = false;
  if (!controlDialog) return;
  controlDialog.form.reset();
  controlDialog.confirmInput.value = "";
  controlDialog.confirmInput.disabled = false;
  controlDialog.cancel.disabled = false;
  controlDialog.confirmLabel.hidden = true;
  controlDialog.error.textContent = "";
  controlDialog.warning.textContent = "";
  controlDialog.submit.disabled = true;
  controlDialog.submit.textContent = "Confirm";
  controlDialog.submit.classList.remove("primary", "danger");
}

function updateControlDialog() {
  const refs = ensureControlDialog();
  const state = controlDialogState;
  if (!refs || !state) return;

  if (state.mode === "vip") {
    refs.confirmLabel.hidden = true;
    const owner = state.control.owner_address || "the active host address";
    refs.warning.textContent =
      `Set ${state.control.addon} owner_address to ${owner} on the ${state.side.label} side, then restart it to assert ${state.control.address}. This does not move the VIP to another host.`;
    refs.submit.disabled = controlDialogBusy;
    refs.submit.textContent = "Set owner and re-assert";
    refs.submit.classList.remove("danger");
    refs.submit.classList.add("primary");
    return;
  }

  const action = state.running ? "stop" : "start";
  const requireTyping = action === "stop";

  refs.confirmLabel.hidden = !requireTyping;
  refs.confirmName.textContent = state.confirmName;

  refs.warning.textContent = action === "stop"
    ? `Stopping ${state.confirmName} will disconnect devices until it is started again.`
    : `Starting ${state.confirmName} will reconnect devices if the radio is available.`;

  const typed = refs.confirmInput.value.trim().toLowerCase()
    === state.confirmName.toLowerCase();
  refs.submit.disabled = controlDialogBusy
    || (requireTyping && !typed);
  refs.submit.textContent = action === "stop"
    ? `Stop ${state.confirmName}`
    : `Start ${state.confirmName}`;
  refs.submit.classList.toggle("danger", action === "stop");
  refs.submit.classList.toggle("primary", action === "start");
}

function openControlDialog(check, side, control, refresh) {
  const refs = ensureControlDialog();
  if (!refs) {
    setControlMessage("The control dialog is unavailable.", true);
    return;
  }
  if (refs.dialog.open) return;

  const running = control.action === "stop";
  controlDialogState = {
    mode: "check",
    check,
    side,
    control,
    refresh,
    running,
    confirmName: control.confirm_name || check.label,
  };
  controlDialogBusy = false;

  refs.title.textContent = `Control ${controlDialogState.confirmName}`;
  refs.description.textContent =
    `${side.label} Home Assistant · ${check.label}`;
  refs.current.textContent = running ? "Running" : "Stopped";
  refs.current.className = running ? "HEALTHY" : "UNKNOWN";
  refs.confirmInput.value = "";
  refs.confirmInput.disabled = false;
  refs.cancel.disabled = false;
  refs.error.textContent = "";
  refs.submit.classList.remove("primary", "danger");

  refs.dialog.showModal();
  updateControlDialog();
  if (running) {
    refs.confirmInput.focus();
  } else {
    refs.submit.focus();
  }
}

function openVipDialog(vip, refresh) {
  const refs = ensureControlDialog();
  if (!refs) {
    setControlMessage("The control dialog is unavailable.", true);
    return;
  }
  if (refs.dialog.open) return;

  controlDialogState = {
    mode: "vip",
    action: "vip",
    check: { id: "vip", label: "HA VIP" },
    side: { label: vip.side || "active" },
    control: vip,
    refresh,
    running: false,
    confirmName: "HA VIP",
  };
  controlDialogBusy = false;

  const present = Boolean(vip.observed && vip.observed === vip.side);
  refs.title.textContent = "Re-assert HA VIP";
  refs.description.textContent =
    `Active Home Assistant (${vip.side || "unknown"}) · ${vip.address || "HA VIP"}`;
  refs.current.textContent = present ? "Present" : "Not detected";
  refs.current.className = present ? "HEALTHY" : "UNKNOWN";
  refs.confirmInput.value = "";
  refs.confirmInput.disabled = false;
  refs.cancel.disabled = false;
  refs.error.textContent = "";
  refs.submit.classList.remove("primary", "danger");

  refs.dialog.showModal();
  updateControlDialog();
  refs.submit.focus();
}

async function submitControlDialog(event) {
  event.preventDefault();
  const refs = ensureControlDialog();
  const state = controlDialogState;
  if (!refs || !state || controlDialogBusy) return;

  const isVip = state.mode === "vip";
  const action = isVip ? "vip" : (state.running ? "stop" : "start");
  const typed = refs.confirmInput.value.trim().toLowerCase()
    === state.confirmName.toLowerCase();
  if (action === "stop" && !typed) {
    refs.error.textContent = `Type ${state.confirmName} to confirm.`;
    return;
  }

  controlDialogBusy = true;
  refs.confirmInput.disabled = true;
  refs.cancel.disabled = true;
  refs.error.textContent = "";
  refs.submit.disabled = true;
  refs.submit.textContent = "Requesting…";

  try {
    const result = await postControl(
      isVip
        ? {
          action: "vip",
          csrf: csrfToken,
          token: controlToken,
        }
        : {
          service: state.control.service || "home_assistant",
          check: state.check.id,
          action,
          csrf: csrfToken,
          token: controlToken,
        },
    );
    if (isVip) {
      setControlMessage(
        result.message || `Requested HA VIP re-assert on ${state.side.label}.`,
      );
    } else {
      let verb = action === "start" ? "Started" : "Stopped";
      if (result.result === "already_running") verb = "Already running";
      if (result.result === "already_stopped") verb = "Already stopped";
      setControlMessage(
        result.message || `${verb} ${state.confirmName}.`,
      );
    }
    refs.dialog.close();
    if (typeof state.refresh === "function") state.refresh();
  } catch (error) {
    controlDialogBusy = false;
    refs.confirmInput.disabled = false;
    refs.cancel.disabled = false;
    refs.error.textContent = error.message;
    updateControlDialog();
  }
}

function checkPills(checks, side, refresh) {
  const pills = element("div", "check-pills");
  for (const check of checks) {
    const control = check.control;
    const classes = `check-pill ${statusClass(check.health)}`;

    if (control?.enabled) {
      const button = element("button", `${classes} control`, check.label);
      button.type = "button";
      button.title = `${check.label}: ${check.health}. Click to ${control.action}.`;
      button.setAttribute(
        "aria-label",
        `${check.label}: ${check.health}. ${control.action === "start" ? "Start" : "Stop"} ${check.label} on ${side.label}.`,
      );
      button.addEventListener("click", () => {
        openControlDialog(check, side, control, refresh);
      });
      pills.append(button);
      continue;
    }

    const pill = element("span", classes, check.label);
    const reason = control?.reason;
    if (reason) {
      pill.classList.add("control-disabled");
    }
    pill.title = reason
      ? `${check.label}: ${check.health}. ${reason}`
      : `${check.label}: ${check.health}`;
    pill.setAttribute("aria-label", pill.title);
    pills.append(pill);
  }
  return pills;
}

function healthCell(side, refresh) {
  const cell = element("div", "switch-cell");
  cell.append(element("span", "switch-cell-label", side.label));
  const detail = side.detail || side.reason || side.health;
  const line = element("div", `health-line ${statusClass(side.health)}`);
  line.title = detail;
  line.setAttribute("role", "img");
  line.setAttribute("aria-label", `${side.label}: ${side.health}. ${detail}`);
  cell.append(line);
  if (Array.isArray(side.checks) && side.checks.length) {
    cell.append(checkPills(side.checks, side, refresh));
  }
  return cell;
}

function serviceCell(side, refresh) {
  if (!side) {
    const cell = element("div", "switch-cell");
    cell.append(element("span", "switch-cell-label", "—"));
    const line = element("div", "health-line unmonitored");
    line.title = "No independent probe is configured for this side.";
    line.setAttribute("role", "img");
    line.setAttribute("aria-label", "Not monitored independently");
    cell.append(line);
    return cell;
  }
  return healthCell(side, refresh);
}

function rocker(ownership) {
  const note = ownership?.note || "Ownership is not recorded for this service.";
  if (!ownership || !ownership.owner) {
    const placeholder = element("div", "rocker unmanaged", "—");
    placeholder.title = note;
    placeholder.setAttribute("role", "img");
    placeholder.setAttribute("aria-label", note);
    return placeholder;
  }

  const control = element("div", `rocker selected-${ownership.owner}`);
  control.title = note;
  control.setAttribute("role", "img");
  control.setAttribute("aria-label", note);
  control.append(element("span", "rocker-knob"));
  return control;
}

function ownerPill(marker) {
  let suffix = "";
  if (!marker.owner) suffix = " ?";
  else if (marker.problem) suffix = " !";
  const kind = String(marker.kind || marker.label || "owner").toLowerCase();
  const classes = [
    "owner-pill",
    kind,
    statusClass(marker.status),
    marker.problem ? "problem" : "",
  ].filter(Boolean).join(" ");
  const pill = element("span", classes, `${marker.label || "OWNER"}${suffix}`);
  const note = marker.note || `${marker.label || "Owner"}: state unavailable.`;
  pill.title = note;
  pill.setAttribute("role", "img");
  pill.setAttribute("aria-label", note);
  return pill;
}

function rowMarkers(service) {
  return [service.vip, service.radio].filter(
    (marker) => marker && typeof marker === "object",
  );
}

function markerWing(service, side) {
  const wing = element("div", `owner-wing owner-wing-${side}`);
  for (const marker of rowMarkers(service)) {
    if (marker.owner === side) wing.append(ownerPill(marker));
  }
  return wing;
}

function rockerCell(service) {
  const cell = element("div", "rocker-cell");
  cell.append(rocker(service.ownership));
  for (const marker of rowMarkers(service)) {
    if (marker.owner !== "primary" && marker.owner !== "secondary") {
      cell.append(ownerPill(marker));
    }
  }
  return cell;
}

function renderServices(container, services, refresh) {
  const header = element("div", "switch-row switch-header");
  header.append(
    element("div", null, ""),
    element("div", "owner-wing", ""),
    element("div", "switch-cell", "Primary"),
    element("div", null, ""),
    element("div", "switch-cell", "Secondary"),
    element("div", "owner-wing", ""),
  );

  container.replaceChildren(header);
  let previousRow = null;
  for (const service of services) {
    const row = element("div", "switch-row");
    if (service.id === "host") row.classList.add("host-row");
    if (service.separator) {
      row.classList.add("separator-row");
      if (previousRow) previousRow.classList.add("no-border");
    }
    row.setAttribute("role", "row");
    row.append(
      element("div", "switch-label", service.label),
      markerWing(service, "primary"),
      serviceCell(service.primary, refresh),
      rockerCell(service),
      serviceCell(service.secondary, refresh),
      markerWing(service, "secondary"),
    );
    container.append(row);
    previousRow = row;
  }
}

function renderEvents(container, events) {
  container.replaceChildren();
  if (!events.length) {
    container.className = "muted";
    container.textContent = "No controller events available";
    return;
  }

  container.className = "";
  for (const event of events) {
    const text = [
      event.timestamp,
      event.event,
      event.state,
      event.active_owner,
      event.reason,
    ].filter(Boolean).join(" · ");
    container.append(element("p", null, text));
  }
}

async function logout() {
  const button = document.getElementById("logout-button");
  if (button) button.disabled = true;
  try {
    await postLogout(csrfToken);
    window.location = "/login";
  } catch (error) {
    if (button) button.disabled = false;
    setControlMessage(`Sign out failed: ${error.message}`, true);
  }
}

function wireLogout() {
  if (logoutWired) return;
  const button = document.getElementById("logout-button");
  if (!button) return;
  button.addEventListener("click", logout);
  logoutWired = true;
}

function renderVipControl(vip, refresh) {
  const box = document.getElementById("vip-control");
  if (!box) return;
  box.hidden = !vip;
  currentVip = vip || null;
  currentVipRefresh = refresh;
  if (!vip) return;

  const address = document.getElementById("vip-control-address");
  if (address) address.textContent = vip.address || "";
  const reason = document.getElementById("vip-control-reason");
  if (reason) reason.textContent = vip.enabled ? "" : (vip.reason || "");

  const button = document.getElementById("vip-control-button");
  if (!button) return;
  button.disabled = !vip.enabled;
  button.title = vip.enabled ? "" : (vip.reason || "");
  if (!vipWired) {
    button.addEventListener("click", () => {
      if (currentVip?.enabled) {
        openVipDialog(currentVip, currentVipRefresh);
      }
    });
    vipWired = true;
  }
}

export function renderStatus(data, refresh) {
  controlsEnabled = Boolean(data.control?.enabled);
  controlToken = data.control?.token || null;
  authEnabled = Boolean(data.auth?.enabled);
  csrfToken = data.auth?.csrf || null;

  const sessionBar = document.getElementById("session-bar");
  if (sessionBar) {
    sessionBar.hidden = !authEnabled;
    if (authEnabled) {
      const user = document.getElementById("session-user");
      if (user) {
        user.textContent =
          `${data.auth.user || "unknown"} (${data.auth.role || "unknown"})`;
      }
      wireLogout();
    }
  }

  const sub = document.querySelector(".sub");
  if (sub) {
    if (!controlsEnabled) {
      sub.textContent = "Read-only system overview · Pi controller";
    } else if (data.control?.active) {
      const source = data.control.source === "observed"
        ? " · active side inferred from VIP and radio"
        : "";
      sub.textContent = `System overview · HA radio app controls enabled${source}`;
    } else {
      sub.textContent = `Controls enabled but unavailable · ${data.control?.reason || "no active owner"}`;
    }
  }

  const ownership = document.getElementById("ownership");
  ownership.replaceChildren();

  const controller = data.controller || {};
  const ownershipInfo = data.ownership || {};
  const controllerUpdated = formatTimestamp(
    ownershipInfo.recorded_updated_at || controller.updated_at,
  );
  const ownershipChecked = formatTimestamp(ownershipInfo.radio_checked_at);
  const effectiveOwner = ownershipInfo.effective_owner;
  const ownerSource = ownershipInfo.source;

  factList(ownership, {
    "Controller state": controller.state,
    "Active owner": {
      text: effectiveOwner
        ? `${effectiveOwner} (${ownerSource === "recorded" ? "recorded" : "observed"})`
        : "UNKNOWN",
      status: effectiveOwner ? "HEALTHY" : "UNKNOWN",
    },
    "Last state update": {
      text: controllerUpdated || "never recorded",
      status: "UNKNOWN",
    },
    "Last ownership check": {
      text: ownershipChecked
        ? (ownershipInfo.radio_fresh === false
          ? `${ownershipChecked} (stale)`
          : ownershipChecked)
        : "not available",
      status: "UNKNOWN",
    },
  });

  const monitorRow = element("div", "item");
  monitorRow.append(element("span", null, "Monitor service"));
  monitorRow.append(element("strong", "status", data.monitor));
  ownership.append(monitorRow);

  renderServices(
    document.getElementById("switchboard"),
    data.services,
    refresh,
  );
  factList(document.getElementById("infrastructure"), data.infrastructure);
  renderVipControl(data.control?.vip, refresh);
  renderEvents(document.getElementById("events"), data.events);
}
