import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).parents[1] / "scripts/ha-ha/resilience.py"
SPEC = importlib.util.spec_from_file_location("resilience", MODULE_PATH)
resilience = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(resilience)


class ResilienceTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)

        self.patches = [
            patch.object(resilience, "STATE_DIR", self.directory),
            patch.object(resilience, "STATE_FILE", self.directory / "state.json"),
            patch.object(resilience, "JOURNAL", self.directory / "journal.jsonl"),
            patch.object(resilience, "LOCK_FILE", self.directory / "controller.lock"),
        ]

        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_new_state_starts_unknown(self):
        state = resilience.new_state()
        resilience.validate_state(state)

        self.assertEqual(state["state"], "UNKNOWN")
        self.assertIsNone(state["active_owner"])
        self.assertIsNone(state["transition"])


    def test_new_state_contains_component_model(self):
        state = resilience.new_state()
        resilience.validate_state(state)

        self.assertEqual(state["schema_version"], 2)
        self.assertEqual(
            set(state["components"]),
            {"nginx_proxy_manager", "home_assistant"},
        )

        for component in state["components"].values():
            self.assertEqual(component["state"], "UNKNOWN")
            self.assertIsNone(component["active_owner"])
            self.assertIsNone(component["transition"])
            self.assertEqual(
                component["updated_at"],
                state["updated_at"],
            )

        self.assertIsNone(state["master_operation"])


    def test_component_state_validation(self):
        component = resilience.new_component_state()
        resilience.validate_component_state(component)

        component["state"] = "PRIMARY_ACTIVE"
        component["active_owner"] = "primary"
        resilience.validate_component_state(component)

        component["state"] = "SECONDARY_ACTIVE"
        component["active_owner"] = "secondary"
        resilience.validate_component_state(component)



    def test_component_rejects_non_string_state(self):
        component = resilience.new_component_state()
        component["state"] = []

        with self.assertRaises(ValueError):
            resilience.validate_component_state(component)

    def test_controller_rejects_non_string_state(self):
        state = resilience.new_state()
        state["state"] = {}

        with self.assertRaises(ValueError):
            resilience.validate_state(state)

    def test_master_operation_rejects_non_string_status(self):
        state = resilience.new_state()
        state["components"] = {
            "ha": resilience.new_component_state(),
        }
        timestamp = resilience.now()
        state["master_operation"] = {
            "operation_id": "test-malformed-status",
            "target_owner": "secondary",
            "status": [],
            "component_ids": ["ha"],
            "completed_components": [],
            "failed_components": {},
            "started_at": timestamp,
            "updated_at": timestamp,
            "reason": "Malformed status test",
        }

        with self.assertRaises(ValueError):
            resilience.validate_state(state)

    def test_master_operation_rejects_non_string_completed_id(self):
        state = resilience.new_state()
        state["components"] = {
            "ha": resilience.new_component_state(),
        }
        timestamp = resilience.now()
        state["master_operation"] = {
            "operation_id": "test-malformed-completed",
            "target_owner": "secondary",
            "status": "RUNNING",
            "component_ids": ["ha"],
            "completed_components": [[]],
            "failed_components": {},
            "started_at": timestamp,
            "updated_at": timestamp,
            "reason": "Malformed completed ID test",
        }

        with self.assertRaises(ValueError):
            resilience.validate_state(state)

    def test_component_rejects_inconsistent_owner(self):
        component = resilience.new_component_state()
        component["state"] = "PRIMARY_ACTIVE"
        component["active_owner"] = "secondary"

        with self.assertRaises(ValueError):
            resilience.validate_component_state(component)

    def test_controller_rejects_invalid_component(self):
        state = resilience.new_state()
        state["components"] = {
            "home_assistant": {
                "state": "PRIMARY_ACTIVE",
                "active_owner": "secondary",
                "transition": None,
                "updated_at": resilience.now(),
            }
        }

        with self.assertRaises(ValueError):
            resilience.validate_state(state)

    def test_master_operation_rejects_unknown_component(self):
        state = resilience.new_state()
        state["master_operation"] = {
            "operation_id": "test-1",
            "target_owner": "secondary",
            "status": "PREPARING",
            "component_ids": ["unknown"],
            "completed_components": [],
            "failed_components": {},
            "started_at": resilience.now(),
            "updated_at": resilience.now(),
            "reason": "Test operation",
        }

        with self.assertRaisesRegex(ValueError, "unknown component"):
            resilience.validate_state(state)

    def test_master_operation_rejects_completed_with_failures(self):
        state = resilience.new_state()
        component = resilience.new_component_state()
        state["components"] = {"ha": component}
        timestamp = resilience.now()
        state["master_operation"] = {
            "operation_id": "test-2",
            "target_owner": "secondary",
            "status": "COMPLETED",
            "component_ids": ["ha"],
            "completed_components": [],
            "failed_components": {"ha": "Failed"},
            "started_at": timestamp,
            "updated_at": timestamp,
            "reason": "Test operation",
        }

        with self.assertRaises(ValueError):
            resilience.validate_state(state)

    def test_invalid_state_rejected(self):
        state = resilience.new_state()
        state["state"] = "BOTH_ACTIVE"

        with self.assertRaises(ValueError):
            resilience.validate_state(state)

    def test_invalid_owner_rejected(self):
        state = resilience.new_state()
        state["active_owner"] = "both"

        with self.assertRaises(ValueError):
            resilience.validate_state(state)

    def test_state_owner_consistency(self):
        cases = [
            ("UNKNOWN", None),
            ("PRIMARY_ACTIVE", "primary"),
            ("FAILOVER_PENDING", "primary"),
            ("SECONDARY_ACTIVE", "secondary"),
            ("FAILBACK_PENDING", "secondary"),
            ("FAULT", None),
            ("FAULT", "primary"),
            ("FAULT", "secondary"),
        ]

        for state_name, owner in cases:
            with self.subTest(state=state_name, owner=owner):
                state = resilience.new_state()
                state["state"] = state_name
                state["active_owner"] = owner
                resilience.validate_state(state)

    def test_inconsistent_state_owner_rejected(self):
        cases = [
            ("UNKNOWN", "primary"),
            ("PRIMARY_ACTIVE", None),
            ("PRIMARY_ACTIVE", "secondary"),
            ("FAILOVER_PENDING", "secondary"),
            ("SECONDARY_ACTIVE", "primary"),
            ("FAILBACK_PENDING", "primary"),
        ]

        for state_name, owner in cases:
            with self.subTest(state=state_name, owner=owner):
                state = resilience.new_state()
                state["state"] = state_name
                state["active_owner"] = owner

                with self.assertRaises(ValueError):
                    resilience.validate_state(state)

    def test_invalid_transition_type_rejected(self):
        state = resilience.new_state()
        state["transition"] = "failover"

        with self.assertRaises(ValueError):
            resilience.validate_state(state)

    def test_initialise_creates_state_and_journal(self):
        resilience.initialise()

        state = json.loads(resilience.STATE_FILE.read_text())
        resilience.validate_state(state)

        events = [
            json.loads(line)
            for line in resilience.JOURNAL.read_text().splitlines()
        ]

        self.assertEqual(state["state"], "UNKNOWN")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "INITIALISED")

    def test_initialise_recovers_interrupted_initialisation(self):
        # Simulate a crash after the initial journal entry was written,
        # but before state.json was created.
        initial_event = {
            "timestamp": "2026-12-02T00:00:00+00:00",
            "event": "INITIALISED",
            "state": "UNKNOWN",
            "active_owner": None,
        }
        resilience.JOURNAL.parent.mkdir(parents=True, exist_ok=True)
        resilience.JOURNAL.write_text(
            json.dumps(initial_event) + "\n"
        )

        resilience.initialise()

        state = json.loads(resilience.STATE_FILE.read_text())
        resilience.validate_state(state)

        events = [
            json.loads(line)
            for line in resilience.JOURNAL.read_text().splitlines()
        ]

        self.assertEqual(state["state"], "UNKNOWN")
        self.assertIsNone(state["active_owner"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "INITIALISED")

    def test_initialise_does_not_overwrite_existing_state(self):
        resilience.initialise()
        original = resilience.STATE_FILE.read_text()

        with self.assertRaises(RuntimeError):
            resilience.initialise()

        self.assertEqual(resilience.STATE_FILE.read_text(), original)

    def test_save_state_commits_journal_and_state(self):
        resilience.initialise()

        expected = json.loads(resilience.STATE_FILE.read_text())
        state = dict(expected)
        state["state"] = "PRIMARY_ACTIVE"
        state["active_owner"] = "primary"

        saved = resilience.save_state(state, expected_state=expected)

        stored = json.loads(resilience.STATE_FILE.read_text())
        events = resilience.read_journal()

        self.assertEqual(saved, stored)
        self.assertEqual(stored["state"], "PRIMARY_ACTIVE")
        self.assertEqual(stored["active_owner"], "primary")
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["event"], "STATE_UPDATED")
        self.assertEqual(events[-1]["snapshot"], stored)

    def test_journal_failure_does_not_change_state(self):
        resilience.initialise()
        original = resilience.STATE_FILE.read_text()

        expected = json.loads(original)
        state = dict(expected)
        state["state"] = "PRIMARY_ACTIVE"
        state["active_owner"] = "primary"

        with patch.object(
            resilience,
            "append_journal_event",
            side_effect=OSError("simulated journal failure"),
        ):
            with self.assertRaises(OSError):
                resilience.save_state(state, expected_state=expected)

        self.assertEqual(resilience.STATE_FILE.read_text(), original)
        self.assertEqual(len(resilience.read_journal()), 1)

    def test_recovery_restores_state_after_state_write_failure(self):
        resilience.initialise()

        expected = json.loads(resilience.STATE_FILE.read_text())
        state = dict(expected)
        state["state"] = "PRIMARY_ACTIVE"
        state["active_owner"] = "primary"

        with patch.object(
            resilience,
            "atomic_write",
            side_effect=OSError("simulated state-file failure"),
        ):
            with self.assertRaises(OSError):
                resilience.save_state(state, expected_state=expected)

        # The journal contains the committed snapshot, while state.json
        # still contains the old UNKNOWN state.
        self.assertEqual(
            json.loads(resilience.STATE_FILE.read_text())["state"],
            "UNKNOWN",
        )
        self.assertEqual(
            resilience.state_from_journal(resilience.read_journal())["state"],
            "PRIMARY_ACTIVE",
        )

        recovered = resilience.recover_state()

        self.assertEqual(recovered["state"], "PRIMARY_ACTIVE")
        self.assertEqual(recovered["active_owner"], "primary")
        self.assertEqual(
            json.loads(resilience.STATE_FILE.read_text()),
            recovered,
        )

    def test_stale_state_update_is_rejected(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        first = dict(expected)
        first["state"] = "PRIMARY_ACTIVE"
        first["active_owner"] = "primary"
        resilience.save_state(first, expected_state=expected)

        stale = dict(expected)
        stale["state"] = "FAULT"

        with self.assertRaises(RuntimeError):
            resilience.save_state(stale, expected_state=expected)

        stored = json.loads(resilience.STATE_FILE.read_text())
        self.assertEqual(stored["state"], "PRIMARY_ACTIVE")
        self.assertEqual(len(resilience.read_journal()), 2)

    def test_duplicate_initialisation_event_rejected(self):
        resilience.initialise()
        initial = resilience.JOURNAL.read_text().strip()
        with resilience.JOURNAL.open("a") as journal:
            journal.write(initial + chr(10))

        with self.assertRaises(RuntimeError):
            resilience.read_journal()

    def test_invalid_journal_timestamp_rejected(self):
        resilience.initialise()
        event = {
            "timestamp": "not-a-timestamp",
            "event": "STATE_UPDATED",
            "state": "PRIMARY_ACTIVE",
            "active_owner": "primary",
            "snapshot": {
                "schema_version": 2,
                "state": "PRIMARY_ACTIVE",
                "components": {},
                "master_operation": None,
                "active_owner": "primary",
                "transition": None,
                "updated_at": "not-a-timestamp",
            },
        }
        with resilience.JOURNAL.open("a") as journal:
            journal.write(json.dumps(event) + chr(10))

        with self.assertRaises(RuntimeError):
            resilience.read_journal()

    def test_recovery_does_not_overwrite_state_with_corrupt_journal(self):
        resilience.initialise()
        original = resilience.STATE_FILE.read_text()
        with resilience.JOURNAL.open("a") as journal:
            journal.write("{invalid json}" + chr(10))

        with self.assertRaises(RuntimeError):
            resilience.recover_state()

        self.assertEqual(resilience.STATE_FILE.read_text(), original)

    def test_concurrent_updates_reject_stale_writer(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())
        barrier = Barrier(2)

        def update(state_name, owner):
            proposed = dict(expected)
            proposed["state"] = state_name
            proposed["active_owner"] = owner
            barrier.wait()
            try:
                resilience.save_state(proposed, expected_state=expected)
                return "saved"
            except RuntimeError:
                return "stale"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda args: update(*args),
                [
                    ("PRIMARY_ACTIVE", "primary"),
                    ("SECONDARY_ACTIVE", "secondary"),
                ],
            ))

        self.assertEqual(results.count("saved"), 1)
        self.assertEqual(results.count("stale"), 1)
        self.assertEqual(len(resilience.read_journal()), 2)

        stored = json.loads(resilience.STATE_FILE.read_text())
        resilience.validate_state(stored)
        self.assertIn(
            (stored["state"], stored["active_owner"]),
            {
                ("PRIMARY_ACTIVE", "primary"),
                ("SECONDARY_ACTIVE", "secondary"),
            },
        )

    def valid_handover_evidence(self):
        timestamp = resilience.now()
        return {
            "election": {
                "winner": "secondary",
                "timestamp": timestamp,
            },
            "fencing": {
                "guest": "primary",
                "stopped": True,
                "verified": True,
                "timestamp": timestamp,
            },
            "target": {
                "owner": "secondary",
                "ready": True,
                "timestamp": timestamp,
            },
            "vip": {
                "owner": "secondary",
                "exclusive": True,
                "timestamp": timestamp,
            },
            "radio": {
                "owner": "secondary",
                "exclusive": True,
                "timestamp": timestamp,
            },
            "sessions": {
                "previous_owner": "primary",
                "remaining": 0,
                "checked": True,
                "timestamp": timestamp,
            },
        }

    def test_valid_handover_evidence_is_accepted(self):
        evidence = self.valid_handover_evidence()
        self.assertTrue(
            resilience.validate_handover_evidence(
                "primary", "secondary", evidence
            )
        )

    def test_handover_rejects_missing_evidence(self):
        evidence = self.valid_handover_evidence()
        del evidence["fencing"]

        with self.assertRaises(ValueError):
            resilience.validate_handover_evidence(
                "primary", "secondary", evidence
            )

    def test_handover_rejects_stale_evidence(self):
        evidence = self.valid_handover_evidence()
        evidence["vip"]["timestamp"] = "2000-01-01T00:00:00+00:00"

        with self.assertRaisesRegex(ValueError, "stale"):
            resilience.validate_handover_evidence(
                "primary", "secondary", evidence
            )

    def test_handover_rejects_future_dated_evidence(self):
        evidence = self.valid_handover_evidence()
        evidence["radio"]["timestamp"] = "2999-01-01T00:00:00+00:00"

        with self.assertRaisesRegex(ValueError, "future-dated"):
            resilience.validate_handover_evidence(
                "primary", "secondary", evidence
            )

    def test_handover_rejects_unfenced_previous_guest(self):
        evidence = self.valid_handover_evidence()
        evidence["fencing"]["stopped"] = False

        with self.assertRaisesRegex(ValueError, "not positively fenced"):
            resilience.validate_handover_evidence(
                "primary", "secondary", evidence
            )

    def test_handover_rejects_conflicting_vip_owner(self):
        evidence = self.valid_handover_evidence()
        evidence["vip"]["owner"] = "primary"

        with self.assertRaisesRegex(ValueError, "HA VIP ownership"):
            resilience.validate_handover_evidence(
                "primary", "secondary", evidence
            )

    def test_handover_rejects_nonexclusive_radio_ownership(self):
        evidence = self.valid_handover_evidence()
        evidence["radio"]["exclusive"] = False

        with self.assertRaisesRegex(ValueError, "Radio ownership"):
            resilience.validate_handover_evidence(
                "primary", "secondary", evidence
            )

    def test_handover_rejects_remaining_radio_sessions(self):
        evidence = self.valid_handover_evidence()
        evidence["sessions"]["remaining"] = 1

        with self.assertRaisesRegex(ValueError, "sessions"):
            resilience.validate_handover_evidence(
                "primary", "secondary", evidence
            )

    def test_handover_rejects_wrong_election_winner(self):
        evidence = self.valid_handover_evidence()
        evidence["election"]["winner"] = "primary"

        with self.assertRaisesRegex(ValueError, "does not select"):
            resilience.validate_handover_evidence(
                "primary", "secondary", evidence
            )

    def test_handover_rejects_same_current_and_target_owner(self):
        evidence = self.valid_handover_evidence()

        with self.assertRaises(ValueError):
            resilience.validate_handover_evidence(
                "primary", "primary", evidence
            )

    def test_component_transition_rules_reject_direct_owner_switch(self):
        timestamp = resilience.now()
        component = {
            "state": "SECONDARY_ACTIVE",
            "active_owner": "secondary",
            "updated_at": timestamp,
            "transition": {
                "from_state": "PRIMARY_ACTIVE",
                "to_state": "SECONDARY_ACTIVE",
                "event": "SWITCH",
                "timestamp": timestamp,
                "reason": "Test direct switch",
            },
        }

        with self.assertRaisesRegex(ValueError, "not permitted"):
            resilience.validate_component_state(component)

    def test_component_transition_requires_previous_state_match(self):
        current = resilience.new_state()
        current["state"] = "PRIMARY_ACTIVE"
        current["active_owner"] = "primary"
        current["components"] = {
            "ha": {
                "state": "PRIMARY_ACTIVE",
                "active_owner": "primary",
                "transition": None,
                "updated_at": resilience.now(),
            }
        }

        proposed = json.loads(json.dumps(current))
        proposed["state"] = "FAILOVER_PENDING"
        timestamp = resilience.now()
        proposed["components"]["ha"] = {
            "state": "SWITCH_PENDING",
            "active_owner": "primary",
            "updated_at": timestamp,
            "transition": {
                "from_state": "PRIMARY_ACTIVE",
                "to_state": "SWITCH_PENDING",
                "event": "SWITCH_REQUESTED",
                "timestamp": timestamp,
                "reason": "Test component transition",
            },
        }

        resilience.validate_transition(current, proposed)

    def test_component_cannot_change_owner_while_entering_pending(self):
        current = resilience.new_state()
        current["state"] = "PRIMARY_ACTIVE"
        current["active_owner"] = "primary"
        current["components"] = {
            "ha": {
                "state": "PRIMARY_ACTIVE",
                "active_owner": "primary",
                "transition": None,
                "updated_at": resilience.now(),
            }
        }

        proposed = json.loads(json.dumps(current))
        proposed["state"] = "FAILOVER_PENDING"
        timestamp = resilience.now()
        proposed["components"]["ha"] = {
            "state": "SWITCH_PENDING",
            "active_owner": "secondary",
            "updated_at": timestamp,
            "transition": {
                "from_state": "PRIMARY_ACTIVE",
                "to_state": "SWITCH_PENDING",
                "event": "SWITCH_REQUESTED",
                "timestamp": timestamp,
                "reason": "Test premature ownership change",
            },
        }

        with self.assertRaisesRegex(ValueError, "cannot change owner"):
            resilience.validate_transition(current, proposed)

    def test_component_removal_is_rejected(self):
        current = {"ha": resilience.new_component_state()}

        with self.assertRaisesRegex(ValueError, "Component removal"):
            resilience.validate_component_updates(current, {})

    def test_master_operation_preparing_rejects_progress(self):
        timestamp = resilience.now()
        operation = {
            "operation_id": "test-1",
            "target_owner": "secondary",
            "status": "PREPARING",
            "component_ids": ["ha"],
            "completed_components": ["ha"],
            "failed_components": {},
            "started_at": timestamp,
            "updated_at": timestamp,
            "reason": "Test operation",
        }

        with self.assertRaisesRegex(ValueError, "Preparing operation"):
            resilience.validate_master_operation(
                operation, {"ha": resilience.new_component_state()}
            )

    def test_master_operation_running_rejects_recorded_failure(self):
        timestamp = resilience.now()
        operation = {
            "operation_id": "test-2",
            "target_owner": "secondary",
            "status": "RUNNING",
            "component_ids": ["ha"],
            "completed_components": [],
            "failed_components": {"ha": "Target not ready"},
            "started_at": timestamp,
            "updated_at": timestamp,
            "reason": "Test operation",
        }

        with self.assertRaisesRegex(ValueError, "Running operation"):
            resilience.validate_master_operation(
                operation, {"ha": resilience.new_component_state()}
            )

    def test_master_operation_partial_failure_is_valid(self):
        timestamp = resilience.now()
        operation = {
            "operation_id": "test-3",
            "target_owner": "secondary",
            "status": "PARTIAL_FAILURE",
            "component_ids": ["ha", "radio"],
            "completed_components": ["ha"],
            "failed_components": {"radio": "Target not ready"},
            "started_at": timestamp,
            "updated_at": timestamp,
            "reason": "Test partial failure",
        }

        self.assertIsNone(
            resilience.validate_master_operation(
                operation,
                {
                    "ha": resilience.new_component_state(),
                    "radio": resilience.new_component_state(),
                },
            )
        )

    def test_master_operation_aborted_rejects_failures(self):
        timestamp = resilience.now()
        operation = {
            "operation_id": "test-4",
            "target_owner": "secondary",
            "status": "ABORTED",
            "component_ids": ["ha"],
            "completed_components": [],
            "failed_components": {"ha": "Failure"},
            "started_at": timestamp,
            "updated_at": timestamp,
            "reason": "Test aborted operation",
        }

        with self.assertRaisesRegex(ValueError, "Aborted operation"):
            resilience.validate_master_operation(
                operation, {"ha": resilience.new_component_state()}
            )

    def test_all_permitted_transitions(self):
        cases = [
            ("UNKNOWN", None, "PRIMARY_ACTIVE", "primary"),
            ("UNKNOWN", None, "SECONDARY_ACTIVE", "secondary"),
            ("PRIMARY_ACTIVE", "primary", "FAILOVER_PENDING", "primary"),
            ("FAILOVER_PENDING", "primary", "SECONDARY_ACTIVE", "secondary"),
            ("FAILOVER_PENDING", "primary", "PRIMARY_ACTIVE", "primary"),
            ("SECONDARY_ACTIVE", "secondary", "FAILBACK_PENDING", "secondary"),
            ("FAILBACK_PENDING", "secondary", "PRIMARY_ACTIVE", "primary"),
            ("FAILBACK_PENDING", "secondary", "SECONDARY_ACTIVE", "secondary"),
            ("UNKNOWN", None, "FAULT", None),
            ("PRIMARY_ACTIVE", "primary", "FAULT", "primary"),
            ("FAILOVER_PENDING", "primary", "FAULT", "primary"),
            ("SECONDARY_ACTIVE", "secondary", "FAULT", "secondary"),
            ("FAILBACK_PENDING", "secondary", "FAULT", "secondary"),
        ]

        for old_state, old_owner, new_state, new_owner in cases:
            with self.subTest(old=old_state, new=new_state):
                current = resilience.new_state()
                current["state"] = old_state
                current["active_owner"] = old_owner

                proposed = resilience.new_state()
                proposed["state"] = new_state
                proposed["active_owner"] = new_owner

                resilience.validate_transition(current, proposed)

    def test_forbidden_transitions_rejected(self):
        cases = [
            ("UNKNOWN", None, "FAILOVER_PENDING", "primary"),
            ("PRIMARY_ACTIVE", "primary", "SECONDARY_ACTIVE", "secondary"),
            ("SECONDARY_ACTIVE", "secondary", "PRIMARY_ACTIVE", "primary"),
            ("FAILOVER_PENDING", "primary", "FAILBACK_PENDING", "secondary"),
            ("FAILBACK_PENDING", "secondary", "FAILOVER_PENDING", "primary"),
            ("PRIMARY_ACTIVE", "primary", "UNKNOWN", None),
            ("FAULT", None, "PRIMARY_ACTIVE", "primary"),
        ]

        for old_state, old_owner, new_state, new_owner in cases:
            with self.subTest(old=old_state, new=new_state):
                current = resilience.new_state()
                current["state"] = old_state
                current["active_owner"] = old_owner

                proposed = resilience.new_state()
                proposed["state"] = new_state
                proposed["active_owner"] = new_owner

                with self.assertRaises(ValueError):
                    resilience.validate_transition(current, proposed)

    def test_fault_preserves_owner_and_requires_explicit_reset(self):
        current = resilience.new_state()
        current["state"] = "PRIMARY_ACTIVE"
        current["active_owner"] = "primary"

        wrong_owner = resilience.new_state()
        wrong_owner["state"] = "FAULT"
        wrong_owner["active_owner"] = "secondary"

        with self.assertRaises(ValueError):
            resilience.validate_transition(current, wrong_owner)

        fault = resilience.new_state()
        fault["state"] = "FAULT"
        fault["active_owner"] = "primary"
        resilience.validate_transition(current, fault)

        unknown = resilience.new_state()

        with self.assertRaises(ValueError):
            resilience.validate_transition(fault, unknown)

        resilience.validate_transition(
            fault, unknown, event_type="FAULT_RESET"
        )

    def test_save_state_rejects_forbidden_transition(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        proposed = dict(expected)
        proposed["state"] = "FAILOVER_PENDING"
        proposed["active_owner"] = "primary"

        with self.assertRaises(ValueError):
            resilience.save_state(proposed, expected_state=expected)

        self.assertEqual(
            json.loads(resilience.STATE_FILE.read_text()),
            expected,
        )
        self.assertEqual(len(resilience.read_journal()), 1)

    def test_save_state_requires_explicit_fault_reset(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        fault = dict(expected)
        fault["state"] = "FAULT"
        resilience.save_state(
            fault,
            expected_state=expected,
            event_type="FAULT",
        )

        current = json.loads(resilience.STATE_FILE.read_text())
        unknown = dict(current)
        unknown["state"] = "UNKNOWN"
        unknown["active_owner"] = None

        with self.assertRaises(ValueError):
            resilience.save_state(unknown, expected_state=current)

        resilience.save_state(
            unknown,
            expected_state=current,
            event_type="FAULT_RESET",
        )

        stored = json.loads(resilience.STATE_FILE.read_text())
        self.assertEqual(stored["state"], "UNKNOWN")
        self.assertIsNone(stored["active_owner"])

    def test_journal_rejects_impossible_transition(self):
        resilience.initialise()

        snapshot = resilience.new_state()
        snapshot["state"] = "FAILOVER_PENDING"
        snapshot["active_owner"] = "primary"

        event = {
            "timestamp": snapshot["updated_at"],
            "event": "STATE_UPDATED",
            "state": snapshot["state"],
            "active_owner": snapshot["active_owner"],
            "reason": "Test impossible transition",
            "snapshot": snapshot,
        }
        snapshot["transition"] = {
            "from_state": "UNKNOWN",
            "to_state": "FAILOVER_PENDING",
            "event": "STATE_UPDATED",
            "timestamp": snapshot["updated_at"],
            "reason": "Test impossible transition",
        }

        with resilience.JOURNAL.open("a") as journal:
            journal.write(json.dumps(event) + "\n")

        with self.assertRaisesRegex(
            RuntimeError, "invalid state transition"
        ):
            resilience.read_journal()

    def test_journal_replays_fault_reset_history(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        fault = dict(expected)
        fault["state"] = "FAULT"

        resilience.save_state(
            fault,
            expected_state=expected,
            event_type="FAULT",
        )

        current = json.loads(resilience.STATE_FILE.read_text())
        unknown = dict(current)
        unknown["state"] = "UNKNOWN"
        unknown["active_owner"] = None

        resilience.save_state(
            unknown,
            expected_state=current,
            event_type="FAULT_RESET",
        )

        events = resilience.read_journal()
        recovered = resilience.state_from_journal(events)

        self.assertEqual(recovered["state"], "UNKNOWN")
        self.assertIsNone(recovered["active_owner"])
        self.assertEqual(len(events), 3)

    def test_network_failure_marks_remote_targets_unknown(self):
        config = {
            "interface": "eth0",
            "gateway": "10.0.10.1",
            "targets": {
                "proxmox": "10.0.10.20",
                "primary_ha": "10.0.10.24",
                "nas": "10.0.10.30",
                "standby_ha": "10.0.10.34",
            },
            "ha_http_port": 8123,
            "probe_timeout_seconds": 3,
        }

        with patch.object(resilience, "interface_up", return_value=False):
            with patch.object(resilience, "ping") as ping:
                results = resilience.collect_checks(config)

        ping.assert_not_called()
        self.assertEqual(results["interface:eth0"], "UNHEALTHY")
        self.assertEqual(results["gateway:10.0.10.1"], "UNKNOWN")
        self.assertTrue(all(
            value == "UNKNOWN"
            for key, value in results.items()
            if key not in {
                "interface:eth0",
                "gateway:10.0.10.1",
            }
        ))

    def test_healthy_network_checks_all_targets(self):
        config = {
            "interface": "eth0",
            "gateway": "10.0.10.1",
            "targets": {
                "proxmox": "10.0.10.20",
                "primary_ha": "10.0.10.24",
                "nas": "10.0.10.30",
                "standby_ha": "10.0.10.34",
            },
            "ha_http_port": 8123,
            "probe_timeout_seconds": 3,
        }

        with patch.object(resilience, "interface_up", return_value=True):
            with patch.object(resilience, "ping", return_value=True):
                with patch.object(resilience, "http_healthy", return_value=True):
                    results = resilience.collect_checks(config)

        self.assertTrue(all(value == "HEALTHY" for value in results.values()))

    def test_saved_transition_contains_metadata(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        proposed = dict(expected)
        proposed["state"] = "PRIMARY_ACTIVE"
        proposed["active_owner"] = "primary"

        saved = resilience.save_state(
            proposed,
            expected_state=expected,
            event_type="INITIAL_OWNERSHIP",
            reason="Primary ownership independently verified",
        )

        metadata = saved["transition"]
        self.assertEqual(metadata["from_state"], "UNKNOWN")
        self.assertEqual(metadata["to_state"], "PRIMARY_ACTIVE")
        self.assertEqual(metadata["event"], "INITIAL_OWNERSHIP")
        self.assertEqual(
            metadata["reason"],
            "Primary ownership independently verified",
        )
        self.assertEqual(metadata["timestamp"], saved["updated_at"])

    def test_journal_rejects_inconsistent_transition_metadata(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        proposed = dict(expected)
        proposed["state"] = "PRIMARY_ACTIVE"
        proposed["active_owner"] = "primary"

        resilience.save_state(
            proposed,
            expected_state=expected,
            reason="Test transition",
        )

        events = resilience.read_journal()
        events[-1]["snapshot"]["transition"]["from_state"] = "SECONDARY_ACTIVE"

        resilience.JOURNAL.write_text(
            "".join(json.dumps(event) + "\n" for event in events)
        )

        with self.assertRaisesRegex(RuntimeError, "transition metadata"):
            resilience.read_journal()

    def test_transition_reason_must_not_be_empty(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        proposed = dict(expected)
        proposed["state"] = "PRIMARY_ACTIVE"
        proposed["active_owner"] = "primary"

        with self.assertRaises(ValueError):
            resilience.save_state(
                proposed,
                expected_state=expected,
                reason="   ",
            )


    def test_handover_report_passes_all_six_gates(self):
        evidence = self.valid_handover_evidence()

        report = resilience.handover_evidence_report(
            "primary", "secondary", evidence
        )

        self.assertEqual(len(report), 6)
        self.assertTrue(all(item["passed"] for item in report.values()))

    def test_handover_report_identifies_multiple_failures(self):
        evidence = self.valid_handover_evidence()
        evidence["vip"]["exclusive"] = False
        evidence["radio"]["exclusive"] = False

        report = resilience.handover_evidence_report(
            "primary", "secondary", evidence
        )

        self.assertTrue(report["election"]["passed"])
        self.assertFalse(report["vip"]["passed"])
        self.assertFalse(report["radio"]["passed"])

    def test_handover_report_identifies_stale_evidence(self):
        evidence = self.valid_handover_evidence()
        evidence["fencing"]["timestamp"] = "2020-01-01T00:00:00+00:00"

        report = resilience.handover_evidence_report(
            "primary", "secondary", evidence
        )

        self.assertFalse(report["fencing"]["passed"])
        self.assertIn("stale", report["fencing"]["reason"])

    def test_handover_validator_rejects_nan_age(self):
        evidence = self.valid_handover_evidence()

        with self.assertRaises(ValueError):
            resilience.validate_handover_evidence(
                "primary",
                "secondary",
                evidence,
                max_age_seconds=float("nan"),
            )

    def test_handover_validator_rejects_infinite_future_tolerance(self):
        evidence = self.valid_handover_evidence()

        with self.assertRaises(ValueError):
            resilience.validate_handover_evidence(
                "primary",
                "secondary",
                evidence,
                future_tolerance_seconds=float("inf"),
            )

class MasterOperationLifecycleTests(unittest.TestCase):

    def setUp(self):
        self.timestamp = resilience.now()

    def setUp(self):
        self.timestamp = "2026-12-02T12:00:00+00:00"

        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)

        self.patches = [
            patch.object(resilience, "STATE_DIR", self.directory),
            patch.object(resilience, "STATE_FILE", self.directory / "state.json"),
            patch.object(resilience, "JOURNAL", self.directory / "journal.jsonl"),
            patch.object(resilience, "LOCK_FILE", self.directory / "controller.lock"),
        ]

        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def operation(
        self,
        status="PREPARING",
        completed=None,
        failed=None,
        operation_id="operation-1",
    ):
        return {
            "operation_id": operation_id,
            "target_owner": "secondary",
            "status": status,
            "component_ids": [
                "nginx_proxy_manager",
                "home_assistant",
            ],
            "completed_components": completed or [],
            "failed_components": failed or {},
            "started_at": self.timestamp,
            "updated_at": self.timestamp,
            "reason": "Test operation",
        }

    def test_new_operation_must_start_preparing(self):
        operation = self.operation(status="RUNNING")

        with self.assertRaisesRegex(ValueError, "start in PREPARING"):
            resilience.validate_master_operation_updates(None, operation)

    def test_new_preparing_operation_is_valid(self):
        operation = self.operation()

        resilience.validate_master_operation_updates(None, operation)

    def test_active_operation_cannot_be_removed(self):
        current = self.operation()

        with self.assertRaisesRegex(ValueError, "cannot be removed"):
            resilience.validate_master_operation_updates(current, None)

    def test_active_operation_cannot_be_replaced(self):
        current = self.operation(status="RUNNING")
        proposed = self.operation(operation_id="operation-2")

        with self.assertRaisesRegex(ValueError, "cannot be replaced"):
            resilience.validate_master_operation_updates(
                current, proposed
            )

    def test_preparing_can_become_running(self):
        current = self.operation()
        proposed = self.operation(status="RUNNING")

        resilience.validate_master_operation_updates(current, proposed)

    def test_running_can_become_completed(self):
        current = self.operation(status="RUNNING")
        proposed = self.operation(
            status="COMPLETED",
            completed=[
                "nginx_proxy_manager",
                "home_assistant",
            ],
        )

        resilience.validate_master_operation_updates(current, proposed)

    def test_completed_progress_cannot_regress(self):
        current = self.operation(
            status="RUNNING",
            completed=["nginx_proxy_manager"],
        )
        proposed = self.operation(status="RUNNING")

        with self.assertRaisesRegex(ValueError, "cannot be removed"):
            resilience.validate_master_operation_updates(
                current, proposed
            )

    def test_failed_progress_cannot_be_removed(self):
        current = self.operation(
            status="PARTIAL_FAILURE",
            completed=["nginx_proxy_manager"],
            failed={"home_assistant": "Not ready"},
        )
        proposed = self.operation(
            status="PARTIAL_FAILURE",
            completed=["nginx_proxy_manager"],
        )

        with self.assertRaisesRegex(ValueError, "cannot be removed"):
            resilience.validate_master_operation_updates(
                current, proposed
            )

    def test_target_cannot_change(self):
        current = self.operation()
        proposed = self.operation()
        proposed["target_owner"] = "primary"

        with self.assertRaisesRegex(ValueError, "target_owner"):
            resilience.validate_master_operation_updates(
                current, proposed
            )

    def test_component_list_cannot_change(self):
        current = self.operation()
        proposed = self.operation()
        proposed["component_ids"] = ["home_assistant"]

        with self.assertRaisesRegex(ValueError, "component_ids"):
            resilience.validate_master_operation_updates(
                current, proposed
            )

    def test_terminal_operation_can_be_replaced(self):
        current = self.operation(
            status="ABORTED",
        )
        proposed = self.operation(
            operation_id="operation-2",
        )

        resilience.validate_master_operation_updates(
            current, proposed
        )

    def test_terminal_operation_cannot_be_modified(self):
        current = self.operation(
            status="ABORTED",
        )
        proposed = self.operation(
            status="ABORTED",
        )
        proposed["reason"] = "Changed reason"

        with self.assertRaisesRegex(ValueError, "cannot be changed"):
            resilience.validate_master_operation_updates(
                current, proposed
            )

    def test_terminal_operation_cannot_be_reopened(self):
        current = self.operation(status="COMPLETED")
        proposed = self.operation(status="RUNNING")

        with self.assertRaisesRegex(ValueError, "not permitted"):
            resilience.validate_master_operation_updates(
                current, proposed
            )



    def persisted_operation(self, operation_id="operation-1"):
        timestamp = resilience.now()
        return {
            "operation_id": operation_id,
            "target_owner": "secondary",
            "status": "PREPARING",
            "component_ids": [
                "nginx_proxy_manager",
                "home_assistant",
            ],
            "completed_components": [],
            "failed_components": {},
            "started_at": timestamp,
            "updated_at": timestamp,
            "reason": "Test failover operation",
        }

    def test_save_state_enforces_master_operation_lifecycle(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        # Start a valid operation while establishing primary ownership.
        proposed = json.loads(json.dumps(expected))
        proposed["state"] = "PRIMARY_ACTIVE"
        proposed["active_owner"] = "primary"
        proposed["master_operation"] = self.persisted_operation()

        current = resilience.save_state(
            proposed,
            expected_state=expected,
            event_type="INITIAL_OWNERSHIP",
        )

        # A valid PREPARING -> RUNNING transition.
        proposed = json.loads(json.dumps(current))
        proposed["state"] = "FAILOVER_PENDING"
        proposed["master_operation"]["status"] = "RUNNING"
        proposed["master_operation"]["updated_at"] = resilience.now()

        current = resilience.save_state(
            proposed,
            expected_state=current,
            event_type="FAILOVER_STARTED",
        )

        self.assertEqual(
            current["master_operation"]["status"],
            "RUNNING",
        )

        # A valid RUNNING -> COMPLETED transition.
        proposed = json.loads(json.dumps(current))
        proposed["state"] = "SECONDARY_ACTIVE"
        proposed["active_owner"] = "secondary"
        proposed["master_operation"]["status"] = "COMPLETED"
        proposed["master_operation"]["completed_components"] = [
            "nginx_proxy_manager",
            "home_assistant",
        ]
        proposed["master_operation"]["updated_at"] = resilience.now()

        saved = resilience.save_state(
            proposed,
            expected_state=current,
            event_type="FAILOVER_COMPLETED",
        )

        self.assertEqual(
            saved["master_operation"]["status"],
            "COMPLETED",
        )
        self.assertEqual(
            resilience.state_from_journal(resilience.read_journal()),
            saved,
        )

    def test_save_state_rejects_master_operation_removal_and_replacement(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        proposed = json.loads(json.dumps(expected))
        proposed["state"] = "PRIMARY_ACTIVE"
        proposed["active_owner"] = "primary"
        proposed["master_operation"] = self.persisted_operation()

        current = resilience.save_state(
            proposed,
            expected_state=expected,
            event_type="INITIAL_OWNERSHIP",
        )

        # An active operation cannot be removed.
        proposed = json.loads(json.dumps(current))
        proposed["state"] = "FAILOVER_PENDING"
        proposed["master_operation"] = None

        with self.assertRaisesRegex(ValueError, "cannot be removed"):
            resilience.save_state(
                proposed,
                expected_state=current,
            )

        # Nor can it be replaced by another operation.
        proposed["master_operation"] = self.persisted_operation(
            "operation-2"
        )

        with self.assertRaisesRegex(ValueError, "cannot be replaced"):
            resilience.save_state(
                proposed,
                expected_state=current,
            )

        # Neither rejected update may have been persisted.
        persisted = json.loads(resilience.STATE_FILE.read_text())
        self.assertEqual(persisted, current)
        self.assertEqual(len(resilience.read_journal()), 2)

    def test_journal_replay_rejects_master_operation_mutation(self):
        resilience.initialise()
        expected = json.loads(resilience.STATE_FILE.read_text())

        proposed = json.loads(json.dumps(expected))
        proposed["state"] = "PRIMARY_ACTIVE"
        proposed["active_owner"] = "primary"
        proposed["master_operation"] = self.persisted_operation()

        current = resilience.save_state(
            proposed,
            expected_state=expected,
            event_type="INITIAL_OWNERSHIP",
        )

        proposed = json.loads(json.dumps(current))
        proposed["state"] = "FAILOVER_PENDING"
        proposed["master_operation"]["status"] = "RUNNING"
        proposed["master_operation"]["updated_at"] = resilience.now()

        resilience.save_state(
            proposed,
            expected_state=current,
            event_type="FAILOVER_STARTED",
        )

        # Tamper with an immutable field in the second snapshot.
        events = resilience.read_journal()
        events[-1]["snapshot"]["master_operation"]["target_owner"] = "primary"

        resilience.JOURNAL.write_text(
            "".join(json.dumps(event) + "\n" for event in events)
        )

        with self.assertRaisesRegex(
            RuntimeError,
            "invalid state transition",
        ):
            resilience.read_journal()


if __name__ == "__main__":
    unittest.main()
