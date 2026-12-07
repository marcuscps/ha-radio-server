import { postControl } from "./api.js";

let controlToken = null;
let controlsEnabled = false;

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

function setControlMessage(text, isError = false) {
  const region = document.getElementById("control-message");
  if (!region) return;
  region.textContent = text || "";
  region.className = isError
    ? "control-message error"
    : "control-message muted";
}

async function requestToggle(button, check, side, control, refresh) {
  const verb = control.action === "start" ? "Start" : "Stop";
  const warning = control.action === "stop"
    ? " This will disconnect Zigbee or Thread devices until it is started again."
    : "";
  const confirmed = window.confirm(
    `${verb} ${check.label} on the ${side.label} Home Assistant?${warning}`,
  );
  if (!confirmed) return;

  const original = button.textContent;
  button.disabled = true;
  button.textContent = `${check.label}…`;
  setControlMessage(`${verb} requested for ${check.label} on ${side.label}…`);

  try {
    const result = await postControl({
      service: control.service || "home_assistant",
      check: check.id,
      action: control.action,
      token: controlToken,
    });
    setControlMessage(
      result.message || `${verb} ${check.label}: ${result.result}.`,
    );
    if (typeof refresh === "function") refresh();
  } catch (error) {
    setControlMessage(`${verb} ${check.label} failed: ${error.message}`, true);
  } finally {
    button.disabled = false;
    button.textContent = original;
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
        requestToggle(button, check, side, control, refresh);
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
  const line = element("div", `health-line ${statusClass(side.health)}`);
  line.title = side.detail;
  line.setAttribute("role", "img");
  line.setAttribute("aria-label", `${side.label}: ${side.health}. ${side.detail}`);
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

function renderServices(container, services, refresh) {
  const header = element("div", "switch-row switch-header");
  header.append(
    element("div", null, ""),
    element("div", "switch-cell", "Primary"),
    element("div", null, ""),
    element("div", "switch-cell", "Secondary"),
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
      serviceCell(service.primary, refresh),
      rocker(service.ownership),
      serviceCell(service.secondary, refresh),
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

export function renderStatus(data, refresh) {
  controlsEnabled = Boolean(data.control?.enabled);
  controlToken = data.control?.token || null;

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
  factList(ownership, {
    "Controller state": data.controller.state,
    "Active owner": data.controller.owner,
    "Last state update": data.controller.updated_at || "—",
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
  renderEvents(document.getElementById("events"), data.events);
}
