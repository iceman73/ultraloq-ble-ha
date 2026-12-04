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


if __name__ == "__main__":
    unittest.main()
