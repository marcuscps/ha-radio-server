#!/usr/bin/env python3
"""Read-only web dashboard for HA resilience diagnostics."""

import argparse
import concurrent.futures
import json
import logging
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIG = Path("/opt/ha-ha/config.json")
STATE_FILE = Path("/var/lib/ha-resilience/state.json")
JOURNAL = Path("/var/lib/ha-resilience/journal.jsonl")

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>HA Resilience</title>
<style>
:root{color-scheme:dark;font-family:system-ui,sans-serif}
body{margin:0;background:#101820;color:#e8edf2}
main{max-width:900px;margin:36px auto;padding:0 18px}
h1{font-size:1.7rem;margin-bottom:4px}
h2{font-size:1.05rem;margin:0 0 14px}
.sub{color:#aab7c4;margin-top:0}
.panel{background:#1c2935;border:1px solid #344454;
border-radius:12px;padding:18px;margin:16px 0}
.switchboard{display:flex;flex-direction:column;gap:0}
.switch-row{display:grid;
grid-template-columns:minmax(145px,1.3fr) minmax(95px,1fr) 76px minmax(95px,1fr);
align-items:center;gap:12px;padding:13px 0;border-bottom:1px solid #344454}
.switch-row:last-child{border-bottom:0}
.switch-header{padding-top:0;color:#aab7c4;font-size:.88rem;font-weight:700}
.switch-label{font-weight:650}
.switch-cell{min-width:0;text-align:center}
.switch-cell-label{display:block;font-weight:650}
.health-line{height:5px;border-radius:5px;margin:7px 5px 0;
background:#65717d;cursor:help}
.health-line.HEALTHY{background:#36d995}
.health-line.UNHEALTHY{background:#ff626b}
.health-line.UNKNOWN{background:#e7b84f}
.rocker{height:30px;width:68px;margin:auto;border-radius:18px;
background:#101820;border:1px solid #526170;display:flex;
align-items:center;justify-content:flex-start;position:relative;
color:#aab7c4;font-size:.68rem;font-weight:700;cursor:help}
.rocker-knob{position:absolute;width:24px;height:24px;border-radius:50%;
background:#687786;top:2px;left:2px;transition:left .15s,right .15s}
.rocker.selected-primary .rocker-knob{left:2px;background:#36d995}
.rocker.selected-secondary .rocker-knob{left:auto;right:2px;background:#36d995}
@media(max-width:560px){
.switch-row{grid-template-columns:minmax(105px,1.2fr) minmax(65px,1fr) 60px minmax(65px,1fr);gap:5px}
.switch-label{font-size:.83rem}
.switch-cell-label{font-size:.82rem}
.rocker{width:54px}
}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
.item{display:flex;justify-content:space-between;gap:12px;
padding:10px 0;border-bottom:1px solid #344454}
.item:last-child{border:0}
.status{font-weight:700}
.HEALTHY{color:#55d69e}.UNHEALTHY,.FAULT{color:#ff7777}
.UNKNOWN,.NOT_VERIFIED,.NOT_INITIALISED{color:#f3c969}
small,.muted{color:#aab7c4}
pre{white-space:pre-wrap;overflow-wrap:anywhere}
#events{font-size:.9rem}
footer{color:#8293a3;font-size:.8rem;margin:24px 0}
</style>
</head>
<body>
<main>
<h1>Home Assistant Resilience</h1>
<p class="sub">Read-only system overview · Pi controller</p>

<div class="panel">
<h2>Authoritative ownership</h2>
<div class="item"><span>Controller state</span><strong id="state">Loading</strong></div>
<div class="item"><span>Active owner</span><strong id="owner">Loading</strong></div>
<div class="item"><span>Last state update</span><strong id="updated">—</strong></div>
<div class="item"><span>Monitor service</span><strong id="monitor">—</strong></div>
</div>

<div class="panel">
<h2>Service ownership and health</h2>
<div id="switchboard" class="switchboard">
<div class="muted">Loading service status…</div>
</div>
<small>Rockers show recorded ownership only. They are not controls.</small>
</div>

<div class="panel">
<h2>Infrastructure verification</h2>
<div id="infrastructure"></div>
</div>

<div class="panel">
<h2>Recent controller events</h2>
<div id="events" class="muted">No events available</div>
</div>

<footer>
Live probes are instantaneous observations, not the monitor's debounced
health decisions. VIP and radio ownership are not yet independently verified.
This page cannot perform switching or control infrastructure.
<br><span id="refreshed">Waiting for first update</span>
</footer>
</main>
<script>
function statusClass(s){return s.replace(/[^A-Z_]/g,'')}
function item(name,value){
  const d=document.createElement('div');d.className='item';
  const a=document.createElement('span');a.textContent=name;
  const b=document.createElement('strong');
  b.className='status '+statusClass(value);b.textContent=value;
  d.append(a,b);return d;
}
function renderList(id,entries){
  const el=document.getElementById(id);el.replaceChildren();
  Object.entries(entries).forEach(([k,v])=>el.append(item(k,v)));
}
function healthCell(label,status,tooltip){
  const cell=document.createElement('div');
  cell.className='switch-cell';
  const text=document.createElement('span');
  text.className='switch-cell-label';
  text.textContent=label;
  const line=document.createElement('div');
  line.className='health-line '+statusClass(status);
  line.title=tooltip;
  line.setAttribute('role','img');
  line.setAttribute('aria-label',tooltip);
  cell.append(text,line);
  return cell;
}
function rocker(owner,tooltip){
  const el=document.createElement('div');
  el.className='rocker';
  if(owner==='primary')el.classList.add('selected-primary');
  if(owner==='secondary')el.classList.add('selected-secondary');
  el.title=tooltip;
  el.setAttribute('role','img');
  el.setAttribute('aria-label',tooltip);
  const knob=document.createElement('span');knob.className='rocker-knob';
  el.append(knob);
  return el;
}
function switchRow(label,leftLabel,leftStatus,leftTip,owner,ownerTip,
                   rightLabel,rightStatus,rightTip){
  const row=document.createElement('div');
  row.className='switch-row';
  const heading=document.createElement('div');
  heading.className='switch-label';
  heading.textContent=label;
  row.append(
    heading,
    healthCell(leftLabel,leftStatus,leftTip),
    rocker(owner,ownerTip),
    healthCell(rightLabel,rightStatus,rightTip)
  );
  return row;
}
function renderSwitchboard(d){
  const root=document.getElementById('switchboard');
  root.replaceChildren();
  const s=d.switchboard;
  const header=document.createElement('div');
  header.className='switch-row switch-header';
  const blank=document.createElement('div');
  const primary=document.createElement('div');
  primary.className='switch-cell';
  primary.textContent='Primary';
  const secondary=document.createElement('div');
  secondary.className='switch-cell';
  secondary.textContent='Secondary';
  header.append(blank,primary,document.createElement('div'),secondary);
  root.append(header);

  const components=d.controller.components||{};
  const npmOwner=components.nginx_proxy_manager?.active_owner||'UNKNOWN';
  const haOwner=components.home_assistant?.active_owner||'UNKNOWN';

  root.append(
    switchRow(
      'Host switch','Primary',s.primary.overall,s.primary.tooltips.overall,
      d.controller.owner.toLowerCase(),
      'Recorded overall controller ownership: '+d.controller.owner+
        '. This is a display only, not a switching control.',
      'Secondary',s.secondary.overall,s.secondary.tooltips.overall
    ),
    switchRow(
      'NginX Proxy Manager','Mini PC',s.primary.npm,s.primary.tooltips.npm,
      npmOwner,
      'NPM ownership: '+npmOwner+
        '. No selection means component ownership is not recorded.',
      'NAS',s.secondary.npm,s.secondary.tooltips.npm
    ),
    switchRow(
      'Home Assistant','Mini PC',s.primary.ha,s.primary.tooltips.ha,
      haOwner,
      'Home Assistant ownership: '+haOwner+
        '. No selection means component ownership is not recorded.',
      'NAS',s.secondary.ha,s.secondary.tooltips.ha
    )
  );
}
async function refresh(){
  try{
    const r=await fetch('/api/status',{cache:'no-store'});
    if(!r.ok)throw new Error('HTTP '+r.status);
    const d=await r.json();
    document.getElementById('state').textContent=d.controller.state;
    document.getElementById('owner').textContent=d.controller.owner;
    document.getElementById('updated').textContent=d.controller.updated_at||'—';
    document.getElementById('monitor').textContent=d.monitor;
    document.getElementById('monitor').className='status';
    renderSwitchboard(d);
    renderList('infrastructure',d.infrastructure);
    const events=document.getElementById('events');
    events.replaceChildren();
    if(d.events.length){
      d.events.forEach(e=>{
        const p=document.createElement('p');
        p.textContent=[e.timestamp,e.event,e.state,e.active_owner,e.reason]
          .filter(Boolean).join(' · ');
        events.append(p);
      });
    }else events.textContent='No controller events available';
    document.getElementById('refreshed').textContent=
      'Last refreshed: '+new Date(d.generated_at).toLocaleString();
  }catch(e){
    document.getElementById('refreshed').textContent=
      'Unable to retrieve status: '+e.message;
  }
}
refresh();setInterval(refresh,10000);
</script>
</body>
</html>
"""


def read_config():
    config = json.loads(CONFIG.read_text())
    required = {
        "interface", "gateway", "targets",
        "ha_http_port", "probe_timeout_seconds",
    }
    missing = required - set(config)
    if missing:
        raise ValueError("Missing config keys: " + ", ".join(sorted(missing)))
    return config


def ping(address):
    try:
        result = subprocess.run(
            ["/usr/bin/ping", "-n", "-c", "1", "-W", "2", address],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


def http_probe(address, port, timeout):
    request = urllib.request.Request(
        f"http://{address}:{port}/",
        headers={"User-Agent": "ha-resilience-dashboard/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def health(value):
    if value is True:
        return "HEALTHY"
    if value is False:
        return "UNHEALTHY"
    return "UNKNOWN"


def aggregate_health(*values):
    """AND health values: failure wins; unknown prevents a healthy result."""
    if any(value == "UNHEALTHY" for value in values):
        return "UNHEALTHY"
    if values and all(value == "HEALTHY" for value in values):
        return "HEALTHY"
    return "UNKNOWN"


def monitor_status():
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "ha-ha-monitor.service"],
            capture_output=True, text=True, timeout=3,
        )
        return result.stdout.strip() or "UNKNOWN"
    except (OSError, subprocess.TimeoutExpired):
        return "UNKNOWN"


# Load the controller library from the installed dashboard directory.
# Importing it does not run its CLI or perform controller operations.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import resilience as controller


def controller_snapshot(limit=10):
    """Return controller status and recent events from one validated read."""
    controller.STATE_FILE = STATE_FILE
    controller.JOURNAL = JOURNAL

    state_exists = STATE_FILE.exists()
    journal_exists = JOURNAL.exists()

    if not state_exists and not journal_exists:
        return (
            {
                "state": "NOT INITIALISED",
                "owner": "UNKNOWN",
                "updated_at": None,
                "validation": "NOT INITIALISED",
                "components": {},
            },
            [],
        )

    if state_exists != journal_exists:
        return (
            {
                "state": "INVALID",
                "owner": "UNKNOWN",
                "updated_at": None,
                "validation": "INVALID",
                "components": {},
            },
            [],
        )

    try:
        state = json.loads(STATE_FILE.read_text())
        controller.validate_state(state)

        events = controller.read_journal()
        journal_state = controller.state_from_journal(events)

        if state != journal_state:
            raise RuntimeError("State file and journal disagree")

        status = {
            "state": state["state"],
            "owner": state["active_owner"] or "UNKNOWN",
            "updated_at": state["updated_at"],
            "validation": "VALID",
            "components": state.get("components", {}),
        }

        recent = [
            {
                key: event.get(key)
                for key in (
                    "timestamp", "event", "state",
                    "active_owner", "reason",
                )
            }
            for event in events[-limit:]
        ]

        return status, recent

    except (OSError, ValueError, RuntimeError, json.JSONDecodeError):
        return (
            {
                "state": "INVALID",
                "owner": "UNKNOWN",
                "updated_at": None,
                "validation": "INVALID",
                "components": {},
            },
            [],
        )


def controller_status():
    return controller_snapshot()[0]


def recent_events(limit=10):
    return controller_snapshot(limit)[1]


def collect_status():
    config = read_config()
    targets = config["targets"]

    interface = config["interface"]
    try:
        interface_state = (
            "HEALTHY"
            if Path(f"/sys/class/net/{interface}/operstate")
            .read_text().strip() == "up"
            else "UNHEALTHY"
        )
    except OSError:
        interface_state = "UNKNOWN"

    gateway = ping(config["gateway"]) if interface_state == "HEALTHY" else None

    if gateway is True:
        jobs = {
            "proxmox": lambda: ping(targets["proxmox"]),
            "primary_ha_host": lambda: ping(targets["primary_ha"]),
            "primary_ha_http": lambda: http_probe(
                targets["primary_ha"], config["ha_http_port"],
                config["probe_timeout_seconds"],
            ),
            "nas": lambda: ping(targets["nas"]),
            "standby_ha_host": lambda: ping(targets["standby_ha"]),
            "standby_ha_http": lambda: http_probe(
                targets["standby_ha"], config["ha_http_port"],
                config["probe_timeout_seconds"],
            ),
            "primary_npm_http": lambda: http_probe(
                targets.get("primary_npm", "10.0.10.21"), 81,
                config["probe_timeout_seconds"],
            ),
            "secondary_npm_http": lambda: http_probe(
                targets.get("secondary_npm", "10.0.10.31"), 81,
                config["probe_timeout_seconds"],
            ),
        }
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = {name: pool.submit(fn) for name, fn in jobs.items()}
            results = {}
            for name, future in futures.items():
                try:
                    results[name] = health(future.result())
                except Exception:
                    results[name] = "UNKNOWN"
    else:
        results = {
            name: "UNKNOWN" for name in (
                "proxmox", "primary_ha_host", "primary_ha_http",
                "nas", "standby_ha_host", "standby_ha_http",
                "primary_npm_http", "secondary_npm_http",
            )
        }

    controller_data, events = controller_snapshot()

    primary_host = aggregate_health(
        results["proxmox"], results["primary_ha_host"]
    )
    secondary_host = aggregate_health(
        results["nas"], results["standby_ha_host"]
    )
    primary_ha = aggregate_health(
        results["primary_ha_host"], results["primary_ha_http"]
    )
    secondary_ha = aggregate_health(
        results["standby_ha_host"], results["standby_ha_http"]
    )

    primary_overall = aggregate_health(
        primary_host, results["primary_npm_http"], primary_ha
    )
    secondary_overall = aggregate_health(
        secondary_host, results["secondary_npm_http"], secondary_ha
    )

    switchboard = {
        "primary": {
            "overall": primary_overall,
            "npm": results["primary_npm_http"],
            "ha": primary_ha,
            "tooltips": {
                "overall": (
                    f"Mini PC side AND: Proxmox ping={results['proxmox']}; "
                    f"primary HAOS ping={results['primary_ha_host']}; "
                    f"NPM HTTP :81={results['primary_npm_http']}; "
                    f"Home Assistant HTTP={results['primary_ha_http']}"
                ),
                "npm": (
                    f"Primary NPM at "
                    f"{targets.get('primary_npm', '10.0.10.21')}:81 "
                    f"HTTP probe: {results['primary_npm_http']}"
                ),
                "ha": (
                    f"Primary HAOS ping={results['primary_ha_host']}; "
                    f"Home Assistant HTTP={results['primary_ha_http']}"
                ),
            },
        },
        "secondary": {
            "overall": secondary_overall,
            "npm": results["secondary_npm_http"],
            "ha": secondary_ha,
            "tooltips": {
                "overall": (
                    f"NAS side AND: NAS ping={results['nas']}; "
                    f"secondary HAOS ping={results['standby_ha_host']}; "
                    f"NPM HTTP :81={results['secondary_npm_http']}; "
                    f"Home Assistant HTTP={results['standby_ha_http']}"
                ),
                "npm": (
                    f"Secondary NPM at "
                    f"{targets.get('secondary_npm', '10.0.10.31')}:81 "
                    f"HTTP probe: {results['secondary_npm_http']}"
                ),
                "ha": (
                    f"Secondary HAOS ping={results['standby_ha_host']}; "
                    f"Home Assistant HTTP={results['standby_ha_http']}"
                ),
            },
        },
    }

    return {
        "switchboard": switchboard,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "controller": controller_data,
        "monitor": monitor_status(),
        "primary": {
            "Proxmox host": results["proxmox"],
            "HAOS host": results["primary_ha_host"],
            "Home Assistant HTTP": results["primary_ha_http"],
        },
        "secondary": {
            "NAS host": results["nas"],
            "HAOS host": results["standby_ha_host"],
            "Home Assistant HTTP": results["standby_ha_http"],
        },
        "infrastructure": {
            f"Pi interface ({interface})": interface_state,
            f"Gateway ({config['gateway']})": health(gateway),
            "HA VIP ownership": "NOT VERIFIED",
            "Radio ownership": "NOT VERIFIED",
        },
        "events": events,
        "mode": "READ_ONLY",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "HAResilienceDashboard/1.0"

    def do_GET(self):
        if self.path == "/":
            body = PAGE.encode()
            content_type = "text/html; charset=utf-8"
        elif self.path == "/api/status":
            try:
                body = json.dumps(
                    collect_status(), separators=(",", ":")
                ).encode()
            except Exception:
                logging.exception("Status collection failed")
                body = json.dumps({
                    "error": "Status collection failed",
                    "mode": "READ_ONLY",
                }).encode()
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            content_type = "application/json"
        else:
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.send_error(405, "Read-only dashboard")

    def log_message(self, fmt, *args):
        logging.info("%s - %s", self.address_string(), fmt % args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    logging.info("Read-only dashboard listening on %s:%s",
                 args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
