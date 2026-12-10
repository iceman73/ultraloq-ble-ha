"""Normalize decoded U-Bolt activity records (no BLE transport or credentials)."""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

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
    def deduplication_key(self) -> tuple:
        """Per-lock key; caller must scope the cache to a single device."""
        return (self.timestamp.astimezone(timezone.utc).isoformat(), self.event_type,
                self.source_code, self.user_id)


def decode_activity_payload(data: bytes, timezone) -> ActivityRecord:
    """Decode one successful activity response, excluding its status byte.

    The count is transport metadata, not a unique record identifier.
    The device clock is local wall time; caller supplies the lock timezone.
    """
    if len(data) != 18:
        raise ValueError("Unexpected activity record length")
    index = int.from_bytes(data[4:8], "little")
    packed = int.from_bytes(data[8:12], "little")
    timestamp = datetime(
        2000 + ((packed >> 26) & 63), (packed >> 22) & 15,
        (packed >> 17) & 31, (packed >> 12) & 31,
        (packed >> 6) & 63, packed & 63, tzinfo=timezone,
    )
    event = {33: "door_open", 34: "access_failed", 35: "lock",
             36: "lock_failed", 38: "locked", 39: "unlocked"}.get(data[12], "unknown")
    info = data[13]
    if info & 128:
        info = {0: 10, 1: 11, 2: 12, 3: 13, 4: 14, 5: 15,
                6: 16, 7: 17, 8: 18, 9: 19, 10: 20, 11: 21,
                13: 22, 14: 23, 15: 24, 16: 25}.get(info & 127, 0)
    elif info > 7:
        info = 0
    uid = int.from_bytes(data[14:18], "little")
    return ActivityRecord(index, index, timestamp, event, info, uid or None)


def activity_key(row: Mapping) -> str:
    """History positions shift as new records arrive; exclude them from identity."""
    import json
    return json.dumps([
        datetime.fromisoformat(row["timestamp"]).astimezone(timezone.utc).isoformat(),
        row["operation"], row["operation_source"], row.get("user_id"),
    ], separators=(",", ":"))


def activity_label(row: Mapping) -> str:
    operation = row["operation"]
    source = row["operation_source"]
    name = row.get("user_name")
    if operation == "failed_access":
        return "Failed access attempt"
    if operation == "failed_lock":
        return "Failed lock attempt"
    if operation not in ("lock", "unlock"):
        return "Unknown activity"
    verb = "Locked" if operation == "lock" else "Unlocked"
    if source == "manual":
        return verb + " Manually"
    if source in ("auto_lock", "auto_unlock"):
        return verb + " Automatically"
    if name:
        return verb + " by " + name
    if source in ("fingerprint", "pin", "keycard"):
        return verb + " by Unknown User"
    if source == "matter" and row.get("initiated_by") == "automation":
        name = row.get("automation_name")
        return (verb + " by Automation" + (": " + name if name else ""))[:255]
    if source == "matter" and row.get("initiated_by") == "ha_user":
        return verb + " via App"
    return verb + " via " + {"matter": "Matter", "app": "App"}.get(source, source.replace("_", " ").title())


def parse_user_names(records):
    """Extract identity metadata only; reject ambiguous or malformed listings."""
    if not isinstance(records, list):
        raise ValueError("Expected a user list")
    users = {}
    for row in records:
        if not isinstance(row, dict):
            raise ValueError("Invalid user record")
        uid = row.get("uid")
        if isinstance(uid, bool) or not isinstance(uid, (int, str)):
            raise ValueError("Invalid user UID")
        uid = int(uid)
        if not 0 < uid <= 0xFFFFFFFF:
            raise ValueError("Invalid user UID")
        if uid in (0xF0000000, 0xFFFFFFFF):
            continue
        name = row.get("name")
        if not isinstance(name, str):
            raise ValueError("Invalid user name")
        name = name.strip()
        if not name:
            continue
        key = str(uid)
        if key in users and users[key] != name:
            raise ValueError("Ambiguous user UID")
        users[key] = name
    return users


LCM_EVENTS = ("lock_code_manager_credential_used", "lock_code_manager_lock_state_changed")


def parse_lcm_event(event_type, data, entity, timestamp):
    """Accept named credential uses observed by the configured lock only."""
    if not entity or timestamp.utcoffset() is None:
        return None
    if event_type == LCM_EVENTS[0]:
        if data.get("source") != entity or data.get("target") != entity or data.get("credential_type") != "pin":
            return None
        name = data.get("name")
        operation = data.get("operation")
    elif event_type == LCM_EVENTS[1]:
        if data.get("entity_id") != entity:
            return None
        slot = data.get("code_slot")
        if isinstance(slot, bool) or not isinstance(slot, (int, str)) or not str(slot).isdigit() or int(slot) <= 0:
            return None
        name = data.get("code_slot_name")
        operation = {"locked": "lock", "unlocked": "unlock"}.get(data.get("to") or data.get("state"))
    else:
        return None
    if not isinstance(name, str) or not name.strip() or operation not in ("lock", "unlock"):
        return None
    return {"timestamp": timestamp.isoformat(), "operation": operation, "name": name.strip()}


def correlate_lcm(rows, events, existing, window=10):
    """Match only unique, mutually unambiguous Matter records to named PIN events.

    Never replace native fingerprint/PIN identities, or label manual operations.
    Keep the native key unchanged so repeat history reads cannot emit duplicates.
    """
    available = {activity_key(row): row for row in rows
                 if row["operation_source"] == "matter"}
    candidates = {}
    for idx, event in enumerate(events):
        when = datetime.fromisoformat(event["timestamp"])
        candidates[idx] = [key for key, row in available.items()
                           if row["operation"] == event["operation"]
                           and abs((datetime.fromisoformat(row["timestamp"]) - when).total_seconds()) <= window]
    matches = {}
    used = set()
    for idx, keys in candidates.items():
        if len(keys) == 1 and sum(keys[0] in other for other in candidates.values()) == 1:
            if keys[0] not in existing:
                matches[keys[0]] = events[idx]["name"]
            used.add(idx)
    return matches, used


def command_origin(context_ids, user_id, automations):
    """Require an observed automation context, not just an arbitrary parent ID."""
    matches = [automations[key] for key in context_ids if key and key in automations]
    if matches:
        # Closest known automation context wins.
        return {"initiated_by": "automation", **matches[0]}
    if user_id:
        return {"initiated_by": "ha_user"}
    return None


def correlate_commands(rows, observations, existing, window=10):
    """Correlate a context-verified command/state transition to unique Matter history."""
    available = {activity_key(row): row for row in rows
                 if row["operation_source"] == "matter"}
    candidates = {}
    for idx, event in enumerate(observations):
        when = datetime.fromisoformat(event["timestamp"])
        candidates[idx] = [key for key, row in available.items()
                           if row["operation"] == event["operation"]
                           and abs((datetime.fromisoformat(row["timestamp"]) - when).total_seconds()) <= window]
    matches, used = {}, set()
    for idx, keys in candidates.items():
        if len(keys) == 1 and sum(keys[0] in other for other in candidates.values()) == 1:
            if keys[0] not in existing:
                matches[keys[0]] = observations[idx]["origin"]
            used.add(idx)
    return matches, used


def activity_origin(row, origin=None):
    """Keep attribution separate from the native source and deduplication key."""
    source = row["operation_source"]
    initiated_by = "unknown"
    automation = {}
    if source in ("auto_lock", "auto_unlock"):
        initiated_by = "device"
    elif source == "manual":
        initiated_by = "manual"
    elif row.get("user_name") or source in ("fingerprint", "pin", "keycard"):
        initiated_by = "credential"
    elif source == "matter" and origin and row["operation"] in ("lock", "unlock"):
        initiated_by = origin["initiated_by"]
        if initiated_by == "automation":
            automation = origin
    return {
        "initiated_by": initiated_by,
        "automation_name": automation.get("automation_name"),
        "automation_entity_id": automation.get("automation_entity_id"),
        "is_automation": initiated_by == "automation",
        "is_auto_lock": source == "auto_lock" and row["operation"] == "lock",
    }


def direct_activity(transition, lcm_events, transitions, window=5):
    """Resolve a real state transition without a BLE read when evidence is unique."""
    when = datetime.fromisoformat(transition["timestamp"])
    def nearby(event, state):
        return (event["operation"] == state["operation"]
                and abs((datetime.fromisoformat(event["timestamp"]) -
                         datetime.fromisoformat(state["timestamp"])).total_seconds()) <= window)
    candidates = [event for event in lcm_events if nearby(event, transition)]
    names = {event["name"] for event in candidates}
    if candidates and (len(names) != 1 or any(
        sum(nearby(event, state) for state in transitions) != 1 for event in candidates
    )):
        return None
    origin = transition.get("origin")
    if not candidates and not origin:
        return None
    row = {"record_id": None, "record_index": None, "timestamp": when.isoformat(),
           "operation": transition["operation"], "operation_source": "matter",
           "user_id": None, "user_name": next(iter(names)) if candidates else None,
           "activity_source": "matter_lcm" if candidates else "matter_context",
           "transition_id": transition["id"]}
    if candidates:
        row["identity_source"] = "lock_code_manager"
    row.update(activity_origin(row, origin))
    return row


def match_direct_history(rows, direct_rows, window=5):
    """Only reconcile unique same-operation Matter records; never native biometrics."""
    candidates = {}
    for row in rows:
        if row["operation_source"] != "matter":
            continue
        when = datetime.fromisoformat(row["timestamp"])
        candidates[activity_key(row)] = [direct for direct in direct_rows
            if direct["operation"] == row["operation"]
            and abs((when - datetime.fromisoformat(direct["timestamp"])).total_seconds()) <= window]
    return {key: matches[0] for key, matches in candidates.items()
            if len(matches) == 1 and sum(
                any(item["transition_id"] == matches[0]["transition_id"] for item in others)
                for others in candidates.values()) == 1}


def cloud_refresh_due(now, last_success, last_attempt, interval_hours, *, initial=False):
    """Use persistent timestamps across reloads; an empty successful directory is valid."""
    def elapsed(value):
        if not value:
            return float("inf")
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.utcoffset() is None:
                return float("inf")
            return max(0, (now - stamp).total_seconds())
        except (ValueError, TypeError):
            return float("inf")
    if elapsed(last_attempt) < 300:
        return False
    if initial:
        return not last_success
    return bool(interval_hours and elapsed(last_success) >= interval_hours * 3600)


def unknown_native_users(records, now, max_age=120):
    """Only recent unresolved successful credential operations warrant auto discovery."""
    users = set()
    for row in records:
        uid = row.get("user_id")
        if (uid in (None, 0, 0xF0000000, 0xFFFFFFFF)
                or row.get("user_name")
                or row.get("operation") not in ("lock", "unlock")
                or row.get("operation_source") not in ("fingerprint", "pin", "keycard")):
            continue
        age = (now - datetime.fromisoformat(row["timestamp"])).total_seconds()
        if -10 <= age <= max_age:
            users.add(str(uid))
    return users
