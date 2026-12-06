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

function checkPills(checks) {
  const pills = element("div", "check-pills");
  for (const check of checks) {
    const pill = element(
      "span",
      `check-pill ${statusClass(check.health)}`,
      check.label,
    );
    pill.title = `${check.label}: ${check.health}`;
    pill.setAttribute("aria-label", `${check.label}: ${check.health}`);
    pills.append(pill);
  }
  return pills;
}

function healthCell(side) {
  const cell = element("div", "switch-cell");
  cell.append(element("span", "switch-cell-label", side.label));
  const line = element("div", `health-line ${statusClass(side.health)}`);
  line.title = side.detail;
  line.setAttribute("role", "img");
  line.setAttribute("aria-label", `${side.label}: ${side.health}. ${side.detail}`);
  cell.append(line);
  if (Array.isArray(side.checks) && side.checks.length) {
    cell.append(checkPills(side.checks));
  }
  return cell;
}

function serviceCell(side) {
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
  return healthCell(side);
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

function renderServices(container, services) {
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
      serviceCell(service.primary),
      rocker(service.ownership),
      serviceCell(service.secondary),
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

export function renderStatus(data) {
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

  renderServices(document.getElementById("switchboard"), data.services);
  factList(document.getElementById("infrastructure"), data.infrastructure);
  renderEvents(document.getElementById("events"), data.events);
}
