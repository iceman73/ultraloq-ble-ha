"""Normalize decoded U-Bolt activity records (no BLE transport or credentials)."""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

_SOURCES = {
    1: "pin", 10: "pin", 2: "fingerprint", 11: "fingerprint",
    3: "app", 13: "app", 5: "keycard", 12: "keycard",
    6: "auto_lock", 14: "alexa", 15: "google_home", 16: "ifttt",
    17: "smartthings", 18: "web_api", 19: "zwave", 20: "homekit",
    21: "matter", 24: "matter", 25: "matter", 22: "auto_unlock",
    23: "fingerprint",
}


@dataclass(frozen=True)
class ActivityRecord:
    """Decoded record; timestamp must already be timezone-aware."""

    record_id: int
    record_index: int
    timestamp: datetime
    event_type: str
    source_code: int
    user_id: int | None = None

    def normalize(self, users: Mapping[int, str]) -> dict:
        """Resolve only explicitly matched identities; never infer manual access."""
        if self.timestamp.utcoffset() is None:
            raise ValueError("Activity timestamp must include a timezone")
        operation = {
            "door_open": "unlock",
            "lock": "lock",
            "locked": "lock",
            "unlocked": "unlock",
            "auto_lock": "lock",
            "access_failed": "failed_access",
            "lock_failed": "failed_lock",
        }.get(self.event_type, "unknown")
        source = _SOURCES.get(self.source_code, "unknown")
        if self.source_code == 7:
            source = "manual" if self.event_type in ("locked", "unlocked") else "app"
        if self.source_code == 6 and self.event_type not in ("access_failed", "lock_failed"):
            operation = "lock"
        if self.source_code == 23:
            operation = "failed_access"
        if self.event_type == "auto_lock":
            source = "auto_lock"
        name = users.get(self.user_id) if self.user_id is not None else None
        if source in ("manual", "auto_lock"):
            name = None
        return {
            "record_id": self.record_id,
            "record_index": self.record_index,
            "timestamp": self.timestamp.isoformat(),
            "operation": operation,
            "operation_source": source,
            "user_id": self.user_id,
            "user_name": name or None,
        }

    @property
    def deduplication_key(self) -> tuple[int, int, str]:
        """Per-lock key; caller must scope the cache to a single device."""
        return self.record_id, self.record_index, self.timestamp.isoformat()
