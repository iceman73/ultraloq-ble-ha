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


if __name__ == "__main__":
    unittest.main()
