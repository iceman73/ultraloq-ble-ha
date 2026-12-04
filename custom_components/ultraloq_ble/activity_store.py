"""Local activity metadata; never stores lock credentials."""
import asyncio
from datetime import datetime

from homeassistant.helpers.storage import Store
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .utecio.activity import activity_key

EVENT_ACTIVITY = "ultraloq_ble_lock_activity"


def activity_signal(lock):
    return f"ultraloq_ble_activity_{lock.mac_uuid}"


class ActivityStore:
    def __init__(self, hass, lock):
        self.hass = hass
        self.lock = lock
        self.store = Store(hass, 1, f"ultraloq_ble.activity.{lock.mac_uuid}")
        self.mutex = asyncio.Lock()
        self.data = {"users": {}, "seen": [], "latest": None, "last_unlock": None, "trigger_entity": None}

    async def async_load(self):
        saved = await self.store.async_load()
        if isinstance(saved, dict):
            self.data.update(saved)
        self.lock.last_activity = self.data["latest"]
        self.lock.last_unlock = self.data["last_unlock"]

    async def async_set_name(self, uid, name):
        async with self.mutex:
            if name:
                self.data["users"][str(uid)] = name
            else:
                self.data["users"].pop(str(uid), None)
            for latest in (self.data["latest"], self.data["last_unlock"]):
                if latest and latest.get("user_id") == uid and latest["operation_source"] not in ("manual", "auto_lock", "matter"):
                    latest["user_name"] = name or None
            await self.store.async_save(self.data)
            async_dispatcher_send(self.hass, activity_signal(self.lock))

    async def async_process(self, result, device_id):
        async with self.mutex:
            records = result["records"]
            for row in records:
                uid = row.get("user_id")
                if uid and uid != 0xF0000000 and row["operation_source"] not in ("manual", "auto_lock"):
                    row["user_name"] = self.data["users"].get(str(uid), row.get("user_name"))
            seen = set(self.data["seen"])
            fresh = []
            initialized = self.data["latest"] is not None
            latest = self.data["latest"]
            last_unlock = self.data["last_unlock"]
            for row in reversed(records):
                key = activity_key(row)
                if key not in seen:
                    seen.add(key)
                    self.data["seen"].append(key)
                    if initialized and datetime.fromisoformat(row["timestamp"]) >= datetime.fromisoformat(latest["timestamp"]):
                        fresh.append(row)
                if latest is None or row["timestamp"] >= latest["timestamp"]:
                    latest = dict(row)
                if row["operation"] == "unlock" and (last_unlock is None or datetime.fromisoformat(row["timestamp"]) >= datetime.fromisoformat(last_unlock["timestamp"])):
                    last_unlock = dict(row)
            self.data["seen"] = self.data["seen"][-256:]
            self.data["latest"] = latest
            self.lock.last_activity = latest
            self.data["last_unlock"] = last_unlock
            self.lock.last_unlock = last_unlock
            await self.store.async_save(self.data)
            async_dispatcher_send(self.hass, activity_signal(self.lock))
            for row in fresh:
                self.hass.bus.async_fire(EVENT_ACTIVITY, {"device_id": device_id, **row})
            result["username_source"] = "local_uid_cache_and_account_metadata"
            result["new_events"] = len(fresh)
            return result
