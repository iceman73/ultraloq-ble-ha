"""Local activity metadata; never stores lock credentials."""
import asyncio
from datetime import datetime, timedelta
from time import monotonic
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from .utecio.api import UtecClient

from homeassistant.helpers.storage import Store
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event, async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.helpers import device_registry as dr
import logging

_LOGGER = logging.getLogger(__name__)
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .utecio.activity import activity_key, LCM_EVENTS, parse_lcm_event, correlate_lcm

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
        self.cloud_mutex = asyncio.Lock()
        self.last_cloud_attempt = float('-inf')
        self.cloud_unsubscribe = None
        self.stopping = False
        self.unsubscribe = None
        self.lcm_unsubscribes = []
        self.pending_lcm = []
        self.recent_rows = {}
        self.cancel_delay = None
        self.tasks = set()
        self.entry = None
        self.generation = 0
        self.data = {"users": {}, "seen": [], "latest": None, "last_unlock": None, "trigger_entity": None, "cloud_users": {}, "cloud_refreshed_at": None, "cloud_status": "not_attempted", "lcm_names": {}}

    async def async_load(self):
        saved = await self.store.async_load()
        if isinstance(saved, dict):
            self.data.update(saved)
        self.lock.last_activity = self.data["latest"]
        self.lock.last_unlock = self.data["last_unlock"]

    @property
    def cloud_enabled(self):
        return bool(self.entry and self.entry.data.get("cloud_access", True)
                    and self.entry.data.get(CONF_EMAIL) and self.entry.data.get(CONF_PASSWORD))

    @property
    def names(self):
        return {**self.data["cloud_users"], **self.data["users"]}

    def resolve_name(self, row):
        if row["operation_source"] == "matter":
            return self.data["lcm_names"].get(activity_key(row))
        uid = row.get("user_id")
        if not uid or uid in (0xF0000000, 0xFFFFFFFF) or row["operation_source"] in ("manual", "auto_lock", "auto_unlock", "matter"):
            return None
        return self.names.get(str(uid))

    def _update_cached_names(self):
        for row in (self.data["latest"], self.data["last_unlock"]):
            if row:
                row["user_name"] = self.resolve_name(row)
                if row["operation_source"] == "matter" and row["user_name"]:
                    row["identity_source"] = "lock_code_manager"

    def _spawn(self, coroutine, title):
        task = self.entry.async_create_background_task(self.hass, coroutine, title)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def start_cloud(self):
        if not self.cloud_enabled:
            return
        self._spawn(self.async_refresh_users(), "Ultraloq startup user refresh")
        @callback
        def refresh(_now):
            if not self.stopping:
                self._spawn(self.async_refresh_users(), "Ultraloq daily user refresh")
        self.cloud_unsubscribe = async_track_time_interval(self.hass, refresh, timedelta(hours=24))

    async def async_refresh_users(self, force=False):
        async with self.cloud_mutex:
            if self.stopping or not self.cloud_enabled:
                return {"status": "disabled", "user_count": len(self.names)}
            if not force and monotonic() - self.last_cloud_attempt < 300:
                return {"status": "rate_limited", "user_count": len(self.names)}
            self.last_cloud_attempt = monotonic()
            try:
                client = UtecClient(self.entry.data[CONF_EMAIL], self.entry.data[CONF_PASSWORD],
                                    session=async_get_clientsession(self.hass))
                client.timeout = 20
                async with asyncio.timeout(65):
                    users = await client.get_activity_users(self.lock.config["uuid"])
            except Exception as err:
                async with self.mutex:
                    self.data["cloud_status"] = "error:" + type(err).__name__
                    await self.store.async_save(self.data)
                _LOGGER.warning("Ultraloq user refresh failed (%s); keeping cached names", type(err).__name__)
                async_dispatcher_send(self.hass, activity_signal(self.lock))
                return {"status": self.data["cloud_status"], "user_count": len(self.names)}
            async with self.mutex:
                self.data["cloud_users"] = users
                self.data["cloud_refreshed_at"] = dt_util.utcnow().isoformat()
                self.data["cloud_status"] = "ok"
                self._update_cached_names()
                await self.store.async_save(self.data)
                async_dispatcher_send(self.hass, activity_signal(self.lock))
            return {"status": "ok", "user_count": len(users),
                    "users": [{"uid": int(uid), "name": name} for uid, name in users.items()]}

    async def async_read(self, limit, device_id):
        async with self.read_mutex:
            result = await self.lock.async_get_activity_logs(limit, dt_util.now())
            processed = await self.async_process(result, device_id)
        if self.cloud_enabled and not self.stopping and any(
            row.get("user_id") not in (None, 0, 0xF0000000, 0xFFFFFFFF)
            and row["operation_source"] in ("fingerprint", "pin", "keycard")
            and not row.get("user_name") for row in processed["records"]
        ) and monotonic() - self.last_cloud_attempt >= 300:
            self._spawn(self.async_refresh_users(), "Ultraloq unknown user refresh")
        return processed

    def start_trigger(self, entry):
        self.entry = entry
        self.stop_trigger()
        entity = self.data.get("trigger_entity")
        if entity:
            self.unsubscribe = async_track_state_change_event(
                self.hass, [entity], self._state_changed
            )
            self.lcm_unsubscribes = [self.hass.bus.async_listen(kind, self._lcm_event) for kind in LCM_EVENTS]

    @callback
    def stop_trigger(self):
        self.generation += 1
        for unsubscribe in self.lcm_unsubscribes:
            unsubscribe()
        self.lcm_unsubscribes.clear()
        self.pending_lcm.clear()
        self.recent_rows.clear()
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        if self.cancel_delay:
            self.cancel_delay()
            self.cancel_delay = None

    async def async_stop(self):
        self.stopping = True
        self.stop_trigger()
        if self.cloud_unsubscribe:
            self.cloud_unsubscribe()
            self.cloud_unsubscribe = None
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)

    async def async_set_trigger(self, entity):
        async with self.mutex:
            self.data["trigger_entity"] = entity or None
            await self.store.async_save(self.data)
        self.start_trigger(self.entry)

    @callback
    def _lcm_event(self, event):
        entity = self.data.get("trigger_entity")
        parsed = parse_lcm_event(event.event_type, event.data, entity, event.time_fired)
        if parsed and not self.stopping:
            self._spawn(self._accept_lcm(parsed, entity), "Ultraloq LCM correlation")

    def _correlate(self, records):
        now = dt_util.utcnow()
        for row in records:
            if abs((now - datetime.fromisoformat(row["timestamp"])).total_seconds()) <= 60:
                self.recent_rows[activity_key(row)] = dict(row)
        self.recent_rows = {key: row for key, row in self.recent_rows.items()
                            if abs((now - datetime.fromisoformat(row["timestamp"])).total_seconds()) <= 60}
        self.pending_lcm = [item for item in self.pending_lcm
                            if abs((now - datetime.fromisoformat(item["timestamp"])).total_seconds()) <= 60]
        matches, used = correlate_lcm(self.recent_rows.values(), self.pending_lcm, self.data["lcm_names"])
        self.data["lcm_names"].update(matches)
        self.data["lcm_names"] = dict(list(self.data["lcm_names"].items())[-256:])
        self.pending_lcm = [item for idx, item in enumerate(self.pending_lcm) if idx not in used]
        return bool(matches)

    async def _accept_lcm(self, parsed, entity):
        async with self.mutex:
            if self.stopping or entity != self.data.get("trigger_entity"):
                return
            if parsed not in self.pending_lcm:
                self.pending_lcm.append(parsed)
                self.pending_lcm = self.pending_lcm[-32:]
            if self._correlate([]):
                self._update_cached_names()
                await self.store.async_save(self.data)
                async_dispatcher_send(self.hass, activity_signal(self.lock))
                return
        # A named keypad use can occur without a state transition.
        if not self.cancel_delay:
            self._schedule_refresh(parsed["operation"], datetime.fromisoformat(parsed["timestamp"]))

    @callback
    def _state_changed(self, event):
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if not old or not new or new.state not in ("locked", "unlocked") or old.state == new.state or old.state in ("unknown", "unavailable"):
            return
        self._schedule_refresh("lock" if new.state == "locked" else "unlock", new.last_changed)

    @callback
    def _schedule_refresh(self, expected, timestamp):
        self.generation += 1
        if self.cancel_delay:
            self.cancel_delay()
        generation = self.generation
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
            self._update_cached_names()
            await self.store.async_save(self.data)
            async_dispatcher_send(self.hass, activity_signal(self.lock))

    async def async_process(self, result, device_id):
        async with self.mutex:
            records = result["records"]
            self._correlate(records)
            self._update_cached_names()
            for row in records:
                row["user_name"] = self.resolve_name(row)
                if row["operation_source"] == "matter" and row["user_name"]:
                    row["identity_source"] = "lock_code_manager"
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
            result["username_source"] = "local_and_cloud_uid_cache_and_lcm"
            result["cloud_user_status"] = self.data["cloud_status"]
            result["new_events"] = len(fresh)
            return result
