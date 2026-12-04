"""Local activity metadata; never stores lock credentials."""
import asyncio
from datetime import datetime

from homeassistant.helpers.storage import Store
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event, async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.helpers import device_registry as dr
import logging

_LOGGER = logging.getLogger(__name__)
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
        self.read_mutex = asyncio.Lock()
        self.unsubscribe = None
        self.cancel_delay = None
        self.tasks = set()
        self.entry = None
        self.generation = 0
        self.data = {"users": {}, "seen": [], "latest": None, "last_unlock": None, "trigger_entity": None}

    async def async_load(self):
        saved = await self.store.async_load()
        if isinstance(saved, dict):
            self.data.update(saved)
        self.lock.last_activity = self.data["latest"]
        self.lock.last_unlock = self.data["last_unlock"]

    async def async_read(self, limit, device_id):
        async with self.read_mutex:
            result = await self.lock.async_get_activity_logs(limit, dt_util.now())
            return await self.async_process(result, device_id)

    def start_trigger(self, entry):
        self.entry = entry
        self.stop_trigger()
        entity = self.data.get("trigger_entity")
        if entity:
            self.unsubscribe = async_track_state_change_event(
                self.hass, [entity], self._state_changed
            )

    @callback
    def stop_trigger(self):
        self.generation += 1
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        if self.cancel_delay:
            self.cancel_delay()
            self.cancel_delay = None

    async def async_stop(self):
        self.stop_trigger()
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)

    async def async_set_trigger(self, entity):
        async with self.mutex:
            self.data["trigger_entity"] = entity or None
            await self.store.async_save(self.data)
        self.start_trigger(self.entry)

    @callback
    def _state_changed(self, event):
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if not old or not new or new.state not in ("locked", "unlocked") or old.state == new.state or old.state in ("unknown", "unavailable"):
            return
        self.generation += 1
        if self.cancel_delay:
            self.cancel_delay()
        generation = self.generation
        expected = "lock" if new.state == "locked" else "unlock"
        timestamp = new.last_changed
        @callback
        def launch(_now):
            self.cancel_delay = None
            task = self.entry.async_create_background_task(
                self.hass, self._refresh(generation, expected, timestamp),
                "Ultraloq activity refresh"
            )
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        self.cancel_delay = async_call_later(self.hass, 5, launch)

    async def _refresh(self, generation, expected, timestamp):
        device = dr.async_get(self.hass).async_get_device(
            identifiers={("ultraloq_ble", self.lock.mac_uuid)}
        )
        if not device:
            return
        for attempt in range(2):
            if generation != self.generation:
                return
            try:
                result = await self.async_read(5, device.id)
                if any(row["operation"] == expected and
                       abs((datetime.fromisoformat(row["timestamp"]) - timestamp).total_seconds()) <= 20
                       for row in result["records"]):
                    return
            except Exception:
                _LOGGER.debug("Activity refresh failed; attempt %s", attempt + 1)
            if attempt == 0:
                await asyncio.sleep(5)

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
            watermark = latest
            last_unlock = self.data["last_unlock"]
            for row in reversed(records):
                key = activity_key(row)
                if key not in seen:
                    seen.add(key)
                    self.data["seen"].append(key)
                    if initialized and datetime.fromisoformat(row["timestamp"]) >= datetime.fromisoformat(watermark["timestamp"]):
                        fresh.append(row)
                if latest is None or datetime.fromisoformat(row["timestamp"]) >= datetime.fromisoformat(latest["timestamp"]):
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
