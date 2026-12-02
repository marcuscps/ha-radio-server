#!/usr/bin/env python3
"""Read-only HA resilience diagnostics and controller state foundation."""

import argparse
import fcntl
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

CONFIG = Path(os.environ.get(
    "HA_RESILIENCE_CONFIG", "/opt/ha-ha/config.json"
))
STATE_DIR = Path(os.environ.get(
    "HA_RESILIENCE_STATE_DIR", "/var/lib/ha-resilience"
))
STATE_FILE = STATE_DIR / "state.json"
JOURNAL = STATE_DIR / "journal.jsonl"
LOCK_FILE = STATE_DIR / "controller.lock"


def now():
    return datetime.now(timezone.utc).isoformat()


COMPONENT_STATES = {
    "UNKNOWN",
    "PRIMARY_ACTIVE",
    "SWITCH_PENDING",
    "SECONDARY_ACTIVE",
    "FAULT",
}

MASTER_OPERATION_STATES = {
    "PREPARING",
    "RUNNING",
    "COMPLETED",
    "PARTIAL_FAILURE",
    "ABORTED",
}


def validate_timestamp(value, description):
    if not isinstance(value, str) or not value:
        raise ValueError(f"Missing {description}")

    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {description}") from exc

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{description} must include a timezone")


def new_component_state(timestamp=None):
    if timestamp is None:
        timestamp = now()

    return {
        "state": "UNKNOWN",
        "active_owner": None,
        "transition": None,
        "updated_at": timestamp,
    }


COMPONENT_ALLOWED_TRANSITIONS = {
    "UNKNOWN": {"PRIMARY_ACTIVE", "SECONDARY_ACTIVE", "FAULT"},
    "PRIMARY_ACTIVE": {"SWITCH_PENDING", "FAULT"},
    "SWITCH_PENDING": {"PRIMARY_ACTIVE", "SECONDARY_ACTIVE", "FAULT"},
    "SECONDARY_ACTIVE": {"SWITCH_PENDING", "FAULT"},
    "FAULT": {"UNKNOWN"},
}



def validate_transition(current, proposed, event_type="STATE_UPDATED"):
    validate_state(current)
    validate_state(proposed)

    old_state = current["state"]
    new_state = proposed["state"]

    if new_state not in ALLOWED_TRANSITIONS[old_state]:
        raise ValueError(
            f"Transition {old_state} -> {new_state} is not permitted"
        )

    validate_component_updates(
        current["components"],
        proposed["components"],
    )

    validate_master_operation_updates(
        current["master_operation"],
        proposed["master_operation"],
    )

    old_owner = current["active_owner"]
    new_owner = proposed["active_owner"]

    if new_state == "FAULT" and new_owner != old_owner:
        raise ValueError(
            "FAULT transition must preserve the last recorded owner"
        )

    if old_state == "FAULT" or new_state == "UNKNOWN":
        if event_type != "FAULT_RESET":
            raise ValueError(
                "Transitions out of FAULT or into UNKNOWN "
                "require FAULT_RESET"
            )

    elif event_type == "FAULT_RESET":
        raise ValueError(
            "FAULT_RESET is only valid when resetting FAULT to UNKNOWN"
        )


def validate_component_state(component):
    if not isinstance(component, dict):
        raise ValueError("Component state must be an object")

    required_fields = {
        "state", "active_owner", "transition", "updated_at",
    }
    if set(component) != required_fields:
        raise ValueError("Component state has invalid fields")

    state_name = component["state"]
    if not isinstance(state_name, str) or state_name not in COMPONENT_STATES:
        raise ValueError("Invalid component state")

    owner = component["active_owner"]
    if owner is not None and (
        not isinstance(owner, str)
        or owner not in {"primary", "secondary"}
    ):
        raise ValueError("Invalid component owner")

    required_owners = {
        "UNKNOWN": {None},
        "PRIMARY_ACTIVE": {"primary"},
        "SWITCH_PENDING": {"primary", "secondary"},
        "SECONDARY_ACTIVE": {"secondary"},
        "FAULT": {None, "primary", "secondary"},
    }
    if owner not in required_owners[state_name]:
        raise ValueError(
            f"Invalid owner {owner!r} for component state {state_name}"
        )

    validate_timestamp(component["updated_at"], "component timestamp")

    transition = component["transition"]
    if transition is not None:
        if not isinstance(transition, dict):
            raise ValueError("Component transition must be an object or null")

        required = {
            "from_state", "to_state", "event", "timestamp", "reason",
        }
        if set(transition) != required:
            raise ValueError("Component transition has invalid fields")

        if (
            not isinstance(transition["from_state"], str)
            or transition["from_state"] not in COMPONENT_STATES
        ):
            raise ValueError("Invalid component transition source")

        if transition["to_state"] != state_name:
            raise ValueError("Component transition destination mismatch")

        if state_name not in COMPONENT_ALLOWED_TRANSITIONS[
            transition["from_state"]
        ]:
            raise ValueError(
                "Component transition is not permitted: "
                f"{transition['from_state']} -> {state_name}"
            )

        if not isinstance(transition["event"], str) or not transition["event"]:
            raise ValueError("Invalid component transition event")

        if not isinstance(transition["reason"], str) or not transition["reason"].strip():
            raise ValueError("Component transition reason is required")

        if transition["timestamp"] != component["updated_at"]:
            raise ValueError("Component transition timestamp mismatch")

        validate_timestamp(
            transition["timestamp"], "component transition timestamp"
        )


def validate_master_operation(operation, components):
    if operation is None:
        return

    if not isinstance(operation, dict):
        raise ValueError("Master operation must be an object or null")

    required = {
        "operation_id", "target_owner", "status", "component_ids",
        "completed_components", "failed_components", "started_at",
        "updated_at", "reason",
    }
    if set(operation) != required:
        raise ValueError("Master operation has invalid fields")

    if not isinstance(operation["operation_id"], str) or not operation["operation_id"].strip():
        raise ValueError("Invalid master operation ID")

    if (
        not isinstance(operation["target_owner"], str)
        or operation["target_owner"] not in {"primary", "secondary"}
    ):
        raise ValueError("Invalid master operation target")

    status = operation["status"]
    if (
        not isinstance(status, str)
        or status not in MASTER_OPERATION_STATES
    ):
        raise ValueError("Invalid master operation status")

    ids = operation["component_ids"]
    completed = operation["completed_components"]
    failed = operation["failed_components"]

    if not isinstance(ids, list) or not ids:
        raise ValueError("Master operation requires components")

    if any(not isinstance(item, str) or not item.strip() for item in ids):
        raise ValueError("Invalid master operation component ID")

    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate master operation component ID")

    if not isinstance(completed, list):
        raise ValueError("Completed components must be a list")

    if any(not isinstance(item, str) for item in completed):
        raise ValueError("Invalid completed component ID")

    if any(item not in ids for item in completed):
        raise ValueError("Unknown completed component")

    if len(completed) != len(set(completed)):
        raise ValueError("Duplicate completed component")

    if not isinstance(failed, dict):
        raise ValueError("Failed components must be an object")

    for component_id, reason in failed.items():
        if component_id not in ids:
            raise ValueError("Unknown failed component")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Failed component requires a reason")

    if set(completed) & set(failed):
        raise ValueError("Component cannot be both completed and failed")

    if status == "PREPARING" and (completed or failed):
        raise ValueError(
            "Preparing operation cannot contain completed or failed components"
        )

    if status == "RUNNING" and failed:
        raise ValueError(
            "Running operation cannot contain failed components"
        )

    if status == "ABORTED":
        if failed:
            raise ValueError(
                "Aborted operation cannot contain failed components"
            )
        if set(completed) == set(ids):
            raise ValueError(
                "Fully completed operation cannot be marked aborted"
            )

    if status == "COMPLETED":
        if set(completed) != set(ids) or failed:
            raise ValueError("Completed operation has unfinished components")

    if status == "PARTIAL_FAILURE" and not failed:
        raise ValueError("Partial failure requires a failed component")

    if not isinstance(operation["reason"], str) or not operation["reason"].strip():
        raise ValueError("Master operation reason is required")

    validate_timestamp(operation["started_at"], "master operation start time")
    validate_timestamp(operation["updated_at"], "master operation update time")

    started = datetime.fromisoformat(operation["started_at"])
    updated = datetime.fromisoformat(operation["updated_at"])
    if updated < started:
        raise ValueError("Master operation timestamps are out of order")

    for component_id in ids:
        if component_id not in components:
            raise ValueError(
                f"Master operation references unknown component: {component_id}"
            )


def new_state(timestamp=None):
    if timestamp is None:
        timestamp = now()

    return {
        "schema_version": 2,
        "state": "UNKNOWN",
        "active_owner": None,
        "transition": None,
        "components": {
            "nginx_proxy_manager": new_component_state(timestamp),
            "home_assistant": new_component_state(timestamp),
        },
        "master_operation": None,
        "updated_at": timestamp,
    }


def validate_state(state):
    if not isinstance(state, dict):
        raise ValueError("State must be a JSON object")

    if state.get("schema_version") != 2:
        raise ValueError("Unsupported state schema")

    components = state.get("components")
    if not isinstance(components, dict):
        raise ValueError("Components must be an object")

    for component_id, component in components.items():
        if (
            not isinstance(component_id, str)
            or not component_id.strip()
            or any(char.isspace() for char in component_id)
        ):
            raise ValueError("Invalid component ID")
        validate_component_state(component)

    validate_master_operation(state.get("master_operation"), components)

    state_name = state.get("state")
    if not isinstance(state_name, str):
        raise ValueError("Invalid controller state")

    allowed_states = {
        "UNKNOWN",
        "PRIMARY_ACTIVE",
        "FAILOVER_PENDING",
        "SECONDARY_ACTIVE",
        "FAILBACK_PENDING",
        "FAULT",
    }
    if state_name not in allowed_states:
        raise ValueError("Invalid controller state")

    owner = state.get("active_owner")
    if owner is not None and (
        not isinstance(owner, str)
        or owner not in {"primary", "secondary"}
    ):
        raise ValueError("Invalid active owner")

    required_owners = {
        "UNKNOWN": {None},
        "PRIMARY_ACTIVE": {"primary"},
        "FAILOVER_PENDING": {"primary"},
        "SECONDARY_ACTIVE": {"secondary"},
        "FAILBACK_PENDING": {"secondary"},
        "FAULT": {None, "primary", "secondary"},
    }

    if owner not in required_owners[state_name]:
        raise ValueError(
            f"Invalid owner {owner!r} for state {state_name}"
        )

    validate_timestamp(state.get("updated_at"), "state timestamp")

    transition = state.get("transition")
    if transition is not None:
        if not isinstance(transition, dict):
            raise ValueError("Transition must be an object or null")

        required_fields = {
            "from_state", "to_state", "event", "timestamp", "reason",
        }
        if set(transition) != required_fields:
            raise ValueError("Transition metadata has invalid fields")

        if transition["to_state"] != state_name:
            raise ValueError("Transition destination does not match state")

        if not isinstance(transition["from_state"], str):
            raise ValueError("Transition source state is invalid")

        if not isinstance(transition["event"], str) or not transition["event"]:
            raise ValueError("Transition event is invalid")

        if not isinstance(transition["reason"], str) or not transition["reason"].strip():
            raise ValueError("Transition reason is required")

        if transition["timestamp"] != state["updated_at"]:
            raise ValueError("Transition timestamp does not match state")

        validate_timestamp(transition["timestamp"], "transition timestamp")

def atomic_write(path, content):
    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}-", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)

        directory_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def initialise():
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    with LOCK_FILE.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        if STATE_FILE.exists():
            raise RuntimeError(
                f"State already exists: {STATE_FILE}"
            )

        if JOURNAL.exists():
            lines = JOURNAL.read_text().splitlines()
            if not lines:
                raise RuntimeError("Existing journal is empty")

            try:
                events = [json.loads(line) for line in lines]
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    "Existing journal is invalid"
                ) from exc

            if (
                len(events) != 1
                or events[0].get("event") != "INITIALISED"
                or events[0].get("state") != "UNKNOWN"
                or events[0].get("active_owner") is not None
                or "snapshot" in events[0]
            ):
                raise RuntimeError(
                    "Existing journal has an unexpected history"
                )

            timestamp = events[0].get("timestamp")
            validate_timestamp(timestamp, "initialisation timestamp")
            state = new_state(timestamp)

        else:
            state = new_state()
            event = {
                "timestamp": state["updated_at"],
                "event": "INITIALISED",
                "state": "UNKNOWN",
                "active_owner": None,
            }

            JOURNAL.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(
                JOURNAL,
                json.dumps(event) + "\n",
            )

        atomic_write(
            STATE_FILE,
            json.dumps(state, indent=2) + "\n",
        )

    print(f"Initialised controller state: {STATE_FILE}")
    print(f"Initialised transition journal: {JOURNAL}")
    print("Ownership: UNKNOWN (no owner assumed)")


def append_journal_event(event):
    JOURNAL.parent.mkdir(parents=True, exist_ok=True)

    with JOURNAL.open("a") as journal:
        journal.write(json.dumps(event, sort_keys=True) + "\n")
        journal.flush()
        os.fsync(journal.fileno())

    directory_fd = os.open(JOURNAL.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def read_journal():
    if not JOURNAL.exists():
        raise RuntimeError(f"Journal does not exist: {JOURNAL}")

    lines = JOURNAL.read_text().splitlines()
    if not lines:
        raise RuntimeError("Journal is empty")

    try:
        events = [json.loads(line) for line in lines]
    except json.JSONDecodeError as exc:
        raise RuntimeError("Journal contains invalid JSON") from exc

    if not all(isinstance(event, dict) for event in events):
        raise RuntimeError("Journal entries must be objects")

    previous_timestamp = None
    replay_state = None

    for index, event in enumerate(events):
        timestamp = event.get("timestamp")
        if not isinstance(timestamp, str):
            raise RuntimeError("Journal event has no timestamp")

        try:
            parsed_timestamp = datetime.fromisoformat(timestamp)
        except ValueError as exc:
            raise RuntimeError("Journal timestamp is invalid") from exc

        if parsed_timestamp.tzinfo is None:
            raise RuntimeError("Journal timestamp must include a timezone")

        if (
            previous_timestamp is not None
            and parsed_timestamp < previous_timestamp
        ):
            raise RuntimeError("Journal timestamps are out of order")

        previous_timestamp = parsed_timestamp

        if index == 0:
            if (
                event.get("event") != "INITIALISED"
                or event.get("state") != "UNKNOWN"
                or event.get("active_owner") is not None
                or "snapshot" in event
            ):
                raise RuntimeError(
                    "Journal does not begin with a valid INITIALISED event"
                )

            replay_state = new_state(timestamp)
            continue

        event_type = event.get("event")
        if not isinstance(event_type, str) or not event_type:
            raise RuntimeError("Journal event type is invalid")
        if event_type == "INITIALISED":
            raise RuntimeError("Journal contains duplicate INITIALISED event")

        snapshot = event.get("snapshot")
        if not isinstance(snapshot, dict):
            raise RuntimeError("State-change event has no snapshot")

        validate_state(snapshot)

        if snapshot.get("updated_at") != timestamp:
            raise RuntimeError(
                "Journal timestamp does not match snapshot timestamp"
            )

        if (
            event.get("state") != snapshot["state"]
            or event.get("active_owner") != snapshot["active_owner"]
        ):
            raise RuntimeError(
                "Journal metadata does not match its snapshot"
            )

        try:
            validate_transition(replay_state, snapshot, event_type)
        except ValueError as exc:
            raise RuntimeError(
                "Journal contains an invalid state transition"
            ) from exc

        metadata = snapshot.get("transition")
        if (
            metadata is None
            or metadata["from_state"] != replay_state["state"]
            or metadata["to_state"] != snapshot["state"]
            or metadata["event"] != event_type
            or metadata["timestamp"] != timestamp
            or metadata["reason"] != event.get("reason")
        ):
            raise RuntimeError(
                "Journal transition metadata is missing or inconsistent"
            )

        replay_state = snapshot

    return events

def state_from_journal(events):
    latest = None

    for event in events:
        snapshot = event.get("snapshot")

        if event.get("event") == "INITIALISED":
            if snapshot is not None:
                raise RuntimeError(
                    "INITIALISED event must not contain a snapshot"
                )
            continue

        if not isinstance(snapshot, dict):
            raise RuntimeError(
                "State-change journal event has no state snapshot"
            )

        validate_state(snapshot)

        if (
            event.get("state") != snapshot["state"]
            or event.get("active_owner") != snapshot["active_owner"]
        ):
            raise RuntimeError(
                "Journal event metadata does not match its snapshot"
            )

        latest = snapshot

    if latest is not None:
        return latest

    initial = events[0]
    return new_state(initial["timestamp"])



ALLOWED_TRANSITIONS = {
    "UNKNOWN": {"PRIMARY_ACTIVE", "SECONDARY_ACTIVE", "FAULT"},
    "PRIMARY_ACTIVE": {"FAILOVER_PENDING", "FAULT"},
    "FAILOVER_PENDING": {
        "SECONDARY_ACTIVE", "PRIMARY_ACTIVE", "FAULT",
    },
    "SECONDARY_ACTIVE": {"FAILBACK_PENDING", "FAULT"},
    "FAILBACK_PENDING": {
        "PRIMARY_ACTIVE", "SECONDARY_ACTIVE", "FAULT",
    },
    "FAULT": {"UNKNOWN"},
}


def validate_component_updates(current_components, proposed_components):
    """Validate component changes against the previous persisted snapshot."""
    removed = set(current_components) - set(proposed_components)
    if removed:
        raise ValueError(
            "Component removal requires explicit lifecycle handling: "
            + ", ".join(sorted(removed))
        )

    for component_id, proposed in proposed_components.items():
        previous = current_components.get(component_id)

        if previous is None:
            if (
                proposed["state"] == "UNKNOWN"
                and proposed["active_owner"] is None
                and proposed["transition"] is None
            ):
                continue

            transition = proposed["transition"]
            if transition is None or transition["from_state"] != "UNKNOWN":
                raise ValueError(
                    f"New component {component_id} requires an explicit "
                    "transition from UNKNOWN"
                )
            continue

        state_changed = previous["state"] != proposed["state"]
        owner_changed = previous["active_owner"] != proposed["active_owner"]

        if not state_changed and not owner_changed:
            continue

        transition = proposed["transition"]
        if transition is None:
            raise ValueError(
                f"Component {component_id} changed without transition metadata"
            )

        if transition["from_state"] != previous["state"]:
            raise ValueError(
                f"Component {component_id} transition source does not match "
                "the previous state"
            )

        if transition["to_state"] != proposed["state"]:
            raise ValueError(
                f"Component {component_id} transition destination mismatch"
            )

        if proposed["state"] == "SWITCH_PENDING":
            if proposed["active_owner"] != previous["active_owner"]:
                raise ValueError(
                    f"Component {component_id} cannot change owner "
                    "while entering SWITCH_PENDING"
                )

        if proposed["state"] == "FAULT":
            if proposed["active_owner"] != previous["active_owner"]:
                raise ValueError(
                    f"Component {component_id} must preserve its last "
                    "recorded owner when entering FAULT"
                )


MASTER_OPERATION_TRANSITIONS = {
    "PREPARING": {"RUNNING", "ABORTED"},
    "RUNNING": {"COMPLETED", "PARTIAL_FAILURE", "ABORTED"},
    "COMPLETED": set(),
    "PARTIAL_FAILURE": set(),
    "ABORTED": set(),
}


def validate_master_operation_updates(current, proposed):
    """Validate master-operation lifecycle and monotonic progress."""

    if current is None:
        if proposed is None:
            return

        if proposed["status"] != "PREPARING":
            raise ValueError(
                "A new master operation must start in PREPARING"
            )
        return

    if proposed is None:
        raise ValueError(
            "Master operation history cannot be removed"
        )

    old_id = current["operation_id"]
    new_id = proposed["operation_id"]

    if old_id != new_id:
        if current["status"] not in {
            "COMPLETED", "PARTIAL_FAILURE", "ABORTED",
        }:
            raise ValueError(
                "An active master operation cannot be replaced"
            )

        if proposed["status"] != "PREPARING":
            raise ValueError(
                "A replacement master operation must start in PREPARING"
            )

        return

    immutable_fields = (
        "target_owner",
        "component_ids",
        "started_at",
        "reason",
    )

    for field in immutable_fields:
        if current[field] != proposed[field]:
            raise ValueError(
                f"Master operation {field} cannot be changed"
            )

    old_status = current["status"]
    new_status = proposed["status"]

    if old_status != new_status:
        if new_status not in MASTER_OPERATION_TRANSITIONS[old_status]:
            raise ValueError(
                f"Master operation transition "
                f"{old_status} -> {new_status} is not permitted"
            )

    old_completed = current["completed_components"]
    new_completed = proposed["completed_components"]

    if new_completed[:len(old_completed)] != old_completed:
        raise ValueError(
            "Completed component progress cannot be removed or reordered"
        )

    old_failed = current["failed_components"]
    new_failed = proposed["failed_components"]

    for component_id, reason in old_failed.items():
        if new_failed.get(component_id) != reason:
            raise ValueError(
                "Failed component records cannot be removed or changed"
            )

    old_updated = datetime.fromisoformat(current["updated_at"])
    new_updated = datetime.fromisoformat(proposed["updated_at"])

    if new_updated < old_updated:
        raise ValueError(
            "Master operation update timestamp cannot move backwards"
        )

    if old_status in {
        "COMPLETED", "PARTIAL_FAILURE", "ABORTED",
    }:
        if current != proposed:
            raise ValueError(
                "Terminal master operations cannot be modified"
            )


def handover_evidence_report(
    current_owner,
    target_owner,
    evidence,
    max_age_seconds=15,
    now_at=None,
    future_tolerance_seconds=2,
):
    """Return an independent PASS/FAIL result for each handover safety gate.

    This function performs no network, VM, VIP, or radio operations.
    """
    if current_owner not in {"primary", "secondary"}:
        raise ValueError("Current owner is invalid")

    if target_owner not in {"primary", "secondary"}:
        raise ValueError("Target owner is invalid")

    if current_owner == target_owner:
        raise ValueError("Handover target must differ from current owner")

    if (
        isinstance(max_age_seconds, bool)
        or not isinstance(max_age_seconds, (int, float))
        or not math.isfinite(max_age_seconds)
        or max_age_seconds <= 0
    ):
        raise ValueError("Maximum evidence age must be positive and finite")

    if (
        isinstance(future_tolerance_seconds, bool)
        or not isinstance(future_tolerance_seconds, (int, float))
        or not math.isfinite(future_tolerance_seconds)
        or future_tolerance_seconds < 0
    ):
        raise ValueError("Future timestamp tolerance must be finite and non-negative")

    if not isinstance(evidence, dict):
        raise ValueError("Handover evidence must be an object")

    required = {
        "election", "fencing", "target", "vip", "radio", "sessions",
    }
    if set(evidence) != required:
        raise ValueError(
            "Handover evidence is incomplete or contains unknown items"
        )

    if now_at is None:
        reference_time = datetime.now(timezone.utc)
    elif isinstance(now_at, str):
        try:
            reference_time = datetime.fromisoformat(now_at)
        except ValueError as exc:
            raise ValueError("Reference timestamp is invalid") from exc
    elif isinstance(now_at, datetime):
        reference_time = now_at
    else:
        raise ValueError("Reference time must be a datetime or ISO timestamp")

    if (
        reference_time.tzinfo is None
        or reference_time.utcoffset() is None
    ):
        raise ValueError("Reference time must include a timezone")

    def check_timestamp(item, label):
        if not isinstance(item, dict):
            raise ValueError(f"{label} evidence must be an object")

        timestamp = item.get("timestamp")
        if not isinstance(timestamp, str):
            raise ValueError(f"{label} evidence has no timestamp")

        try:
            parsed = datetime.fromisoformat(timestamp)
        except ValueError as exc:
            raise ValueError(
                f"{label} evidence timestamp is invalid"
            ) from exc

        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(
                f"{label} evidence timestamp must include a timezone"
            )

        age = (reference_time - parsed).total_seconds()

        if age < -future_tolerance_seconds:
            raise ValueError(f"{label} evidence is future-dated")

        if age > max_age_seconds:
            raise ValueError(f"{label} evidence is stale")

    def evaluate(name, check):
        try:
            check_timestamp(evidence[name], name)
            check(evidence[name])
            return {"passed": True, "reason": "Verified"}
        except ValueError as exc:
            return {"passed": False, "reason": str(exc)}

    def check_election(item):
        if item.get("winner") != target_owner:
            raise ValueError("Election does not select the intended owner")

    def check_fencing(item):
        if (
            item.get("guest") != current_owner
            or item.get("stopped") is not True
            or item.get("verified") is not True
        ):
            raise ValueError("Previous HAOS guest is not positively fenced")

    def check_target(item):
        if (
            item.get("owner") != target_owner
            or item.get("ready") is not True
        ):
            raise ValueError("Target HAOS guest is not confirmed ready")

    def check_vip(item):
        if (
            item.get("owner") != target_owner
            or item.get("exclusive") is not True
        ):
            raise ValueError("HA VIP ownership is not exclusively verified")

    def check_radio(item):
        if (
            item.get("owner") != target_owner
            or item.get("exclusive") is not True
        ):
            raise ValueError("Radio ownership is not exclusively verified")

    def check_sessions(item):
        remaining = item.get("remaining")
        if (
            item.get("previous_owner") != current_owner
            or item.get("checked") is not True
            or isinstance(remaining, bool)
            or not isinstance(remaining, int)
            or remaining != 0
        ):
            raise ValueError(
                "Previous owner's radio sessions have not been cleared"
            )

    return {
        "election": evaluate("election", check_election),
        "fencing": evaluate("fencing", check_fencing),
        "target": evaluate("target", check_target),
        "vip": evaluate("vip", check_vip),
        "radio": evaluate("radio", check_radio),
        "sessions": evaluate("sessions", check_sessions),
    }


def validate_handover_evidence(
    current_owner,
    target_owner,
    evidence,
    max_age_seconds=15,
    now_at=None,
    future_tolerance_seconds=2,
):
    """Raise ValueError unless every handover safety gate passes."""
    report = handover_evidence_report(
        current_owner,
        target_owner,
        evidence,
        max_age_seconds=max_age_seconds,
        now_at=now_at,
        future_tolerance_seconds=future_tolerance_seconds,
    )

    failures = [
        f"{name}: {result['reason']}"
        for name, result in report.items()
        if not result["passed"]
    ]

    if failures:
        raise ValueError("Handover preflight failed: " + "; ".join(failures))

    return True


def save_state(new_state, expected_state, event_type="STATE_UPDATED", reason=None):
    if not isinstance(event_type, str) or not event_type:
        raise ValueError("Event type must be a non-empty string")
    if event_type == "INITIALISED":
        raise ValueError("INITIALISED is reserved for controller initialisation")

    validate_state(expected_state)

    if not isinstance(new_state, dict):
        raise ValueError("State must be a JSON object")

    # The caller supplies the desired state, not transition metadata.
    # Always generate fresh metadata from the actual current state.
    snapshot = json.loads(json.dumps(new_state))
    snapshot["transition"] = None
    validate_state(snapshot)

    if reason is None:
        reason = event_type
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Transition reason must be a non-empty string")

    with LOCK_FILE.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        if not STATE_FILE.exists():
            raise RuntimeError("Controller state has not been initialised")

        current = json.loads(STATE_FILE.read_text())
        validate_state(current)

        if current != expected_state:
            raise RuntimeError(
                "State changed since this update was prepared; reload and retry"
            )

        validate_transition(current, snapshot, event_type)

        events = read_journal()
        if state_from_journal(events) != current:
            raise RuntimeError(
                "State file and journal disagree; recover before updating"
            )

        timestamp = now()
        snapshot["updated_at"] = timestamp
        snapshot["transition"] = {
            "from_state": current["state"],
            "to_state": snapshot["state"],
            "event": event_type,
            "timestamp": timestamp,
            "reason": reason.strip(),
        }
        validate_state(snapshot)

        event = {
            "timestamp": timestamp,
            "event": event_type,
            "state": snapshot["state"],
            "active_owner": snapshot["active_owner"],
            "reason": reason.strip(),
            "snapshot": snapshot,
        }

        append_journal_event(event)
        atomic_write(
            STATE_FILE,
            json.dumps(snapshot, indent=2) + chr(10),
        )

    return snapshot

def recover_state():
    with LOCK_FILE.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        events = read_journal()
        recovered = state_from_journal(events)

        atomic_write(
            STATE_FILE,
            json.dumps(recovered, indent=2) + "\n",
        )

    print(f"Recovered controller state: {STATE_FILE}")
    print(f"State: {recovered['state']}")
    print(f"Owner: {recovered['active_owner']}")
    return recovered


def load_config():
    config = json.loads(CONFIG.read_text())
    required = {
        "interval_seconds", "failure_threshold",
        "recovery_seconds", "failback_stability_seconds",
        "interface", "gateway", "targets",
        "ha_http_port", "probe_timeout_seconds",
    }
    missing = required - set(config)
    if missing:
        raise ValueError(
            "Missing configuration keys: " + ", ".join(sorted(missing))
        )
    return config


def ping(address):
    executable = shutil.which("ping")
    if not executable:
        return None
    try:
        result = subprocess.run(
            [executable, "-n", "-c", "1", "-W", "2", address],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def http_healthy(address, port, timeout):
    request = urllib.request.Request(
        f"http://{address}:{port}/",
        headers={"User-Agent": "ha-resilience-check/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def interface_up(interface):
    try:
        return (
            Path(f"/sys/class/net/{interface}/operstate")
            .read_text().strip() == "up"
        )
    except OSError:
        return False


def collect_checks(config):
    interface = config["interface"]
    gateway = config["gateway"]
    targets = config["targets"]

    network_ok = interface_up(interface)
    gateway_ok = ping(gateway) if network_ok else None

    results = {
        f"interface:{interface}":
            "HEALTHY" if network_ok else "UNHEALTHY",
        f"gateway:{gateway}":
            ("HEALTHY" if gateway_ok else "UNHEALTHY")
            if gateway_ok is not None else "UNKNOWN",
    }

    if not network_ok or gateway_ok is not True:
        for name in (
            "proxmox", "primary_ha_host", "primary_ha_http",
            "nas", "standby_ha_host", "standby_ha_http",
        ):
            results[name] = "UNKNOWN"
        return results

    jobs = {
        "proxmox": lambda: ping(targets["proxmox"]),
        "primary_ha_host": lambda: ping(targets["primary_ha"]),
        "primary_ha_http": lambda: http_healthy(
            targets["primary_ha"],
            config["ha_http_port"],
            config["probe_timeout_seconds"],
        ),
        "nas": lambda: ping(targets["nas"]),
        "standby_ha_host": lambda: ping(targets["standby_ha"]),
        "standby_ha_http": lambda: http_healthy(
            targets["standby_ha"],
            config["ha_http_port"],
            config["probe_timeout_seconds"],
        ),
    }

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {
            name: pool.submit(probe)
            for name, probe in jobs.items()
        }
        for name, future in futures.items():
            try:
                result = future.result()
                results[name] = (
                    "HEALTHY" if result is True else
                    "UNKNOWN" if result is None else "UNHEALTHY"
                )
            except Exception:
                results[name] = "UNKNOWN"

    return results


def service_state():
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "ha-ha-monitor.service"],
            capture_output=True, text=True, timeout=5,
        )
        return result.stdout.strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def show_status(config, results):
    print("HA RESILIENCE STATUS")
    print("====================")
    print(f"Monitor service: {service_state()}")
    print()

    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text())
        validate_state(state)
        print(f"Controller state: {state['state']}")
        print(f"Active owner:     {state['active_owner'] or 'UNKNOWN'}")
        print(f"Updated:          {state['updated_at']}")
    else:
        print("Controller state: NOT INITIALISED")
        print("Active owner:     UNKNOWN")

    print()
    print("LIVE HEALTH CHECKS")
    print("------------------")
    for name, result in results.items():
        print(f"{name:24} {result}")

    print()
    print("No VM, VIP, radio or failover actions are performed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("init", "status", "check", "preflight")
    )
    parser.add_argument("--current-owner", choices=("primary", "secondary"))
    parser.add_argument("--target-owner", choices=("primary", "secondary"))
    parser.add_argument("--evidence", type=Path)

    args = parser.parse_args()

    try:
        if args.command == "init":
            initialise()
            return 0

        if args.command == "preflight":
            if not args.current_owner or not args.target_owner:
                parser.error(
                    "preflight requires --current-owner and --target-owner"
                )
            if args.evidence is None:
                parser.error("preflight requires --evidence")

            with args.evidence.open("r", encoding="utf-8") as handle:
                evidence = json.load(handle)

            report = handover_evidence_report(
                args.current_owner,
                args.target_owner,
                evidence,
            )

            print("HA RESILIENCE HANDOVER PREFLIGHT")
            print("=================================")
            print(f"Current owner: {args.current_owner}")
            print(f"Target owner:  {args.target_owner}")
            print()

            for name, result in report.items():
                status = "PASS" if result["passed"] else "FAIL"
                print(f"{name:12} {status:4}  {result['reason']}")

            passed = all(result["passed"] for result in report.values())

            print()
            if passed:
                print("All evidence gates passed.")
            else:
                print("Preflight FAILED. Handover must not proceed.")

            print("This command does not perform a handover.")
            return 0 if passed else 1

        config = load_config()
        results = collect_checks(config)

        if args.command == "status":
            show_status(config, results)
        else:
            print("HA RESILIENCE DIAGNOSTIC")
            print("=======================")
            for name, result in results.items():
                print(f"{name:24} {result}")

        return 1 if any(
            value != "HEALTHY" for value in results.values()
        ) else 0

    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
