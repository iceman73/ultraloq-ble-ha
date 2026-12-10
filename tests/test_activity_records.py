"""Offline regression tests for decoded activity records."""
import importlib.util
from pathlib import Path
import sys
import unittest
from datetime import datetime, timezone

# Load the pure module without importing Home Assistant.
path = Path(__file__).resolve().parents[1] / "custom_components/ultraloq_ble/utecio/activity.py"
spec = importlib.util.spec_from_file_location("ultraloq_activity_test", path)
activity = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = activity
spec.loader.exec_module(activity)


class ActivityTests(unittest.TestCase):
    def record(self, event="door_open", source=2, uid=42):
        return activity.ActivityRecord(1, 2, datetime(2026, 1, 1, tzinfo=timezone.utc), event, source, uid)

    def test_fingerprint(self):
        for code in (2, 11):
            data = self.record(source=code).normalize({42: "Example User"})
            self.assertEqual(data["operation"], "unlock")
            self.assertEqual(data["operation_source"], "fingerprint")
            self.assertEqual(data["user_name"], "Example User")

    def test_unknown_is_not_manual(self):
        data = self.record().normalize({})
        self.assertIsNone(data["user_name"])
        self.assertEqual(data["operation_source"], "fingerprint")

    def test_manual_requires_operation_type(self):
        self.assertEqual(self.record("unlocked", 7).normalize({})["operation_source"], "manual")
        self.assertEqual(self.record("door_open", 7).normalize({})["operation_source"], "app")

    def test_auto_lock(self):
        data = self.record("lock", 6).normalize({42: "Example User"})
        self.assertEqual(data["operation"], "lock")
        self.assertIsNone(data["user_name"])

    def test_failure(self):
        self.assertEqual(self.record("access_failed", 23).normalize({})["operation"], "failed_access")

    def test_matter(self):
        for code in (21, 24, 25):
            self.assertEqual(self.record(source=code).normalize({})["operation_source"], "matter")

    def test_deduplication_key(self):
        self.assertEqual(self.record().deduplication_key, self.record().deduplication_key)

    def test_naive_timestamp_rejected(self):
        record = activity.ActivityRecord(1, 2, datetime(2026, 1, 1), "door_open", 2)
        with self.assertRaises(ValueError):
            record.normalize({})


    def test_decode_native_fingerprint(self):
        packed = (26 << 26) | (12 << 22) | (4 << 17) | (16 << 12) | (30 << 6)
        payload = (
            (1).to_bytes(4, "little") + (123).to_bytes(4, "little")
            + packed.to_bytes(4, "little") + bytes([33, 129])
            + (42).to_bytes(4, "little")
        )
        record = activity.decode_activity_payload(payload, timezone.utc)
        self.assertEqual(record.timestamp, datetime(2026, 12, 4, 16, 30, tzinfo=timezone.utc))
        self.assertEqual(record.record_index, 123)
        self.assertEqual(record.normalize({42: "Example User"})["operation_source"], "fingerprint")
        self.assertEqual(record.normalize({42: "Example User"})["user_name"], "Example User")

    def test_decode_rejects_truncated_payload(self):
        with self.assertRaises(ValueError):
            activity.decode_activity_payload(bytes(17), timezone.utc)


    def test_history_position_is_not_identity(self):
        from dataclasses import replace
        first = self.record()
        shifted = replace(first, record_id=9, record_index=9)
        self.assertEqual(first.deduplication_key, shifted.deduplication_key)
        self.assertEqual(activity.activity_key(first.normalize({})),
                         activity.activity_key(shifted.normalize({})))

    def test_activity_label(self):
        self.assertEqual(activity.activity_label(self.record().normalize({42: "Example User"})),
                         "Unlocked by Example User")
        self.assertEqual(activity.activity_label(self.record().normalize({})),
                         "Unlocked by Unknown User")
        self.assertEqual(activity.activity_label(self.record("locked", 7).normalize({})),
                         "Locked Manually")


    def test_user_names_only(self):
        self.assertEqual(activity.parse_user_names([
            {"uid": "9605870", "name": "Example User", "passwords": ["discard"]},
            {"uid": 0xF0000000, "name": "Admin"},
        ]), {"9605870": "Example User"})

    def test_ambiguous_uid_rejected(self):
        with self.assertRaises(ValueError):
            activity.parse_user_names([{"uid": 42, "name": "A"}, {"uid": 42, "name": "B"}])

    def test_malformed_users_rejected(self):
        for records in (None, {}, [{"uid": True, "name": "A"}], [{"uid": 42}]):
            with self.assertRaises(ValueError):
                activity.parse_user_names(records)

    def test_actual_uid_byte_order(self):
        self.assertEqual(int.from_bytes((9605870).to_bytes(4, "little"), "little"), 9605870)


    def test_modern_lcm_event(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        data = {"source": "lock.front", "target": "lock.front",
                "credential_type": "pin", "operation": "unlock", "name": "Guest"}
        event = activity.parse_lcm_event(activity.LCM_EVENTS[0], data, "lock.front", now)
        self.assertEqual(event["name"], "Guest")
        self.assertIsNone(activity.parse_lcm_event(activity.LCM_EVENTS[0],
                         {**data, "source": "sensor.external"}, "lock.front", now))
        self.assertIsNone(activity.parse_lcm_event(activity.LCM_EVENTS[0], data, "lock.other", now))

    def test_legacy_lcm_event(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        data = {"entity_id": "lock.front", "code_slot": 1, "code_slot_name": "Guest", "to": "unlocked"}
        self.assertEqual(activity.parse_lcm_event(activity.LCM_EVENTS[1], data, "lock.front", now)["operation"], "unlock")

    def test_lcm_preserves_native_identity(self):
        matter = self.record(source=21, uid=0xF0000000).normalize({})
        fingerprint = self.record().normalize({42: "Native"})
        event = {"timestamp": matter["timestamp"], "operation": "unlock", "name": "Guest"}
        matches, used = activity.correlate_lcm([matter, fingerprint], [event], {})
        self.assertEqual(matches, {activity.activity_key(matter): "Guest"})
        self.assertEqual(used, {0})
        self.assertEqual(fingerprint["user_name"], "Native")

    def test_lcm_rejects_ambiguity(self):
        from datetime import timedelta
        matter = self.record(source=21, uid=0xF0000000).normalize({})
        other = {**matter, "timestamp": (datetime.fromisoformat(matter["timestamp"]) + timedelta(seconds=3)).isoformat()}
        event = {"timestamp": matter["timestamp"], "operation": "unlock", "name": "Guest"}
        self.assertEqual(activity.correlate_lcm([matter, other], [event], {}), ({}, set()))
        self.assertEqual(activity.correlate_lcm([matter], [event, {**event, "name": "Other"}], {}), ({}, set()))
        self.assertEqual(activity.correlate_lcm([matter, other], [event], {activity.activity_key(matter): "Guest"}), ({}, set()))

    def test_lcm_repeated_event_does_not_replace_name(self):
        matter = self.record(source=21).normalize({})
        event = {"timestamp": matter["timestamp"], "operation": "unlock", "name": "Other"}
        self.assertEqual(activity.correlate_lcm([matter], [event], {activity.activity_key(matter): "Guest"}), ({}, {0}))

    def test_lcm_rejects_manual_and_old_events(self):
        from datetime import timedelta
        matter = self.record(source=21).normalize({})
        manual = self.record("unlocked", 7).normalize({})
        event = {"timestamp": matter["timestamp"], "operation": "unlock", "name": "Guest"}
        self.assertEqual(activity.correlate_lcm([manual], [event], {}), ({}, set()))
        event["timestamp"] = (datetime.fromisoformat(matter["timestamp"]) + timedelta(seconds=11)).isoformat()
        self.assertEqual(activity.correlate_lcm([matter], [event], {}), ({}, set()))


    def test_automation_context(self):
        known = {"run": {"automation_name": "Night Lock", "automation_entity_id": "automation.night_lock"}}
        origin = activity.command_origin(("child", "run"), None, known)
        self.assertEqual(origin["initiated_by"], "automation")
        self.assertEqual(origin["automation_name"], "Night Lock")
        self.assertIsNone(activity.command_origin(("child", "unrelated"), None, known))
        self.assertEqual(activity.command_origin(("child",), "user", known), {"initiated_by": "ha_user"})

    def test_automation_labels(self):
        row = self.record("lock", 21).normalize({})
        row.update(activity.activity_origin(row, {"initiated_by": "automation", "automation_name": "Night Lock"}))
        self.assertEqual(activity.activity_label(row), "Locked by Automation: Night Lock")
        self.assertTrue(row["is_automation"])
        self.assertFalse(row["is_auto_lock"])
        row.update(activity.activity_origin(row, {"initiated_by": "ha_user"}))
        self.assertEqual(activity.activity_label(row), "Locked via App")

    def test_internal_auto_lock_priority(self):
        row = self.record("lock", 6).normalize({})
        row.update(activity.activity_origin(row, {"initiated_by": "automation"}))
        self.assertEqual(activity.activity_label(row), "Locked Automatically")
        self.assertTrue(row["is_auto_lock"])
        self.assertFalse(row["is_automation"])

    def test_credential_priority(self):
        row = self.record(source=21).normalize({})
        row["user_name"] = "Guest"
        row.update(activity.activity_origin(row, {"initiated_by": "automation"}))
        self.assertEqual(activity.activity_label(row), "Unlocked by Guest")
        self.assertFalse(row["is_automation"])

    def test_command_matching(self):
        matter = self.record(source=21).normalize({})
        manual = self.record("unlocked", 7).normalize({})
        origin = {"initiated_by": "automation"}
        event = {"timestamp": matter["timestamp"], "operation": "unlock", "origin": origin}
        self.assertEqual(activity.correlate_commands([matter, manual], [event], {}),
                         ({activity.activity_key(matter): origin}, {0}))
        self.assertEqual(activity.correlate_commands([manual], [event], {}), ({}, set()))
        self.assertEqual(activity.correlate_commands([matter], [event, event], {}), ({}, set()))

    def test_unknown_matter_not_automation(self):
        row = self.record("lock", 21).normalize({})
        row.update(activity.activity_origin(row))
        self.assertEqual(activity.activity_label(row), "Locked via Matter")
        self.assertFalse(row["is_automation"])
        self.assertFalse(row["is_auto_lock"])


    def test_direct_named_lcm(self):
        transition = {"id": "one", "timestamp": self.record().timestamp.isoformat(),
                      "operation": "unlock", "origin": None}
        event = {"timestamp": transition["timestamp"], "operation": "unlock", "name": "Guest"}
        row = activity.direct_activity(transition, [event], [transition])
        self.assertEqual(activity.activity_label(row), "Unlocked by Guest")
        self.assertEqual(row["activity_source"], "matter_lcm")
        self.assertIsNone(row["user_id"])

    def test_direct_automation(self):
        transition = {"id": "one", "timestamp": self.record().timestamp.isoformat(),
                      "operation": "lock", "origin": {"initiated_by": "automation", "automation_name": "Night Lock"}}
        row = activity.direct_activity(transition, [], [transition])
        self.assertEqual(activity.activity_label(row), "Locked by Automation: Night Lock")
        self.assertTrue(row["is_automation"])

    def test_unknown_transition_needs_ble(self):
        transition = {"id": "one", "timestamp": self.record().timestamp.isoformat(),
                      "operation": "unlock", "origin": None}
        self.assertIsNone(activity.direct_activity(transition, [], [transition]))

    def test_ambiguous_lcm_needs_ble(self):
        transition = {"id": "one", "timestamp": self.record().timestamp.isoformat(),
                      "operation": "unlock", "origin": None}
        event = {"timestamp": transition["timestamp"], "operation": "unlock", "name": "Guest"}
        self.assertIsNone(activity.direct_activity(transition, [event, {**event, "name": "Other"}], [transition]))
        self.assertIsNone(activity.direct_activity(transition, [event], [transition, {**transition, "id": "two"}]))

    def test_direct_history_alias(self):
        matter = self.record(source=21).normalize({})
        native = self.record().normalize({})
        transition = {"id": "one", "timestamp": matter["timestamp"], "operation": "unlock",
                      "origin": {"initiated_by": "ha_user"}}
        row = activity.direct_activity(transition, [], [transition])
        self.assertEqual(activity.match_direct_history([matter, native], [row]), {activity.activity_key(matter): row})
        self.assertEqual(activity.match_direct_history([matter], [row, {**row, "transition_id": "two"}]), {})


    def test_cache_first_cloud_policy(self):
        from datetime import timedelta
        now = datetime(2026, 1, 2, tzinfo=timezone.utc)
        old = (now - timedelta(days=2)).isoformat()
        recent = (now - timedelta(seconds=30)).isoformat()
        self.assertTrue(activity.cloud_refresh_due(now, None, None, 0, initial=True))
        self.assertFalse(activity.cloud_refresh_due(now, old, None, 0, initial=True))
        self.assertFalse(activity.cloud_refresh_due(now, old, None, 0))
        self.assertTrue(activity.cloud_refresh_due(now, old, None, 24))
        self.assertFalse(activity.cloud_refresh_due(now, old, None, 168))
        self.assertFalse(activity.cloud_refresh_due(now, None, recent, 0, initial=True))
        self.assertFalse(activity.cloud_refresh_due(now, old, recent, 24))

    def test_unknown_user_refresh_only_recent_successful_credentials(self):
        from datetime import timedelta
        now = datetime(2026, 1, 2, tzinfo=timezone.utc)
        row = {"timestamp": now.isoformat(), "operation": "unlock",
               "operation_source": "fingerprint", "user_id": 42, "user_name": None}
        self.assertEqual(activity.unknown_native_users([row], now), {"42"})
        self.assertEqual(activity.unknown_native_users([
            {**row, "user_name": "Known"},
            {**row, "timestamp": (now - timedelta(minutes=3)).isoformat()},
            {**row, "user_id": 0xF0000000},
            {**row, "operation_source": "matter"},
            {**row, "operation": "failed_access"}
        ], now), set())


if __name__ == "__main__":
    unittest.main()
