"""Local activity metadata; never stores lock credentials."""
import asyncio
from datetime import datetime, timedelta
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from .utecio.api import UtecClient
from .const import CONF_ACTIVITY_USER_DISCOVERY, CONF_ACTIVITY_USER_REFRESH_INTERVAL

from homeassistant.helpers.storage import Store
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event, async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.helpers import device_registry as dr
import logging

_LOGGER = logging.getLogger(__name__)
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .utecio.activity import (
    activity_key, LCM_EVENTS, parse_lcm_event, correlate_lcm,
    command_origin, correlate_commands, activity_origin,
    direct_activity, match_direct_history, cloud_refresh_due, unknown_native_users,
)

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
        self.cloud_unsubscribe = None
        self.stopping = False
        self.unsubscribe = None
        self.lcm_unsubscribes = []
        self.pending_lcm = []
        self.context_unsubscribes = []
        self.automation_contexts = {}
        self.command_contexts = []
        self.pending_commands = []
        self.transitions = []
        self.transition_tasks = {}
        self.fallback_mutex = asyncio.Lock()
        self.recent_rows = {}
        self.tasks = set()
        self.entry = None
        self.generation = 0
        self.data = {"users": {}, "seen": [], "latest": None, "last_unlock": None, "trigger_entity": None, "cloud_users": {}, "cloud_refreshed_at": None, "cloud_status": "not_attempted", "cloud_last_attempt_at": None, "unknown_user_attempts": {}, "lcm_names": {}, "command_origins": {}, "direct_rows": [], "direct_aliases": {}}

    async def async_load(self):
        saved = await self.store.async_load()
        if isinstance(saved, dict):
            self.data.update(saved)
        self.lock.last_activity = self.data["latest"]
        self.lock.last_unlock = self.data["last_unlock"]
        self._update_cached_names()

    @property
    def cloud_enabled(self):
        return bool(self.entry and self.entry.data.get("cloud_access", True)
                    and self.entry.data.get(CONF_EMAIL) and self.entry.data.get(CONF_PASSWORD))

    @property
    def automatic_discovery(self):
        return self.cloud_enabled and self.entry.options.get(CONF_ACTIVITY_USER_DISCOVERY, True)

    @property
    def user_refresh_interval(self):
        return self.entry.options.get(CONF_ACTIVITY_USER_REFRESH_INTERVAL, 0) if self.entry else 0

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

    def _decorate(self, row):
        if row.get("activity_source") in ("matter_lcm", "matter_context"):
            return
        row["user_name"] = self.resolve_name(row)
        if row["operation_source"] == "matter" and row["user_name"]:
            row["identity_source"] = "lock_code_manager"
        row.update(activity_origin(row, self.data["command_origins"].get(activity_key(row))))

    def _update_cached_names(self):
        for row in (self.data["latest"], self.data["last_unlock"]):
            if row:
                self._decorate(row)

    def _spawn(self, coroutine, title):
        task = self.entry.async_create_background_task(self.hass, coroutine, title)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def start_cloud(self):
        if not self.automatic_discovery:
            return
        if not self.data["cloud_refreshed_at"] and not self.data["cloud_users"]:
            self._spawn(self.async_refresh_users(reason="initial"), "Ultraloq initial user discovery")
        if self.user_refresh_interval:
            @callback
            def refresh(_now):
                if not self.stopping:
                    self._spawn(self.async_refresh_users(reason="scheduled"), "Ultraloq scheduled user refresh")
            # Check cached timestamps hourly, without logging in unless actually due.
            self.cloud_unsubscribe = async_track_time_interval(self.hass, refresh, timedelta(hours=1))

    async def async_refresh_users(self, force=False, reason="initial", unknown_uids=()):
        async with self.cloud_mutex:
            if self.stopping or not self.cloud_enabled or (not force and not self.automatic_discovery):
                return {"status": "disabled", "user_count": len(self.names)}
            now = dt_util.utcnow()
            last_attempt = self.data["cloud_last_attempt_at"]
            if not force:
                if reason == "unknown":
                    unknown_uids = [uid for uid in unknown_uids if uid not in self.names and
                        cloud_refresh_due(now, None, self.data["unknown_user_attempts"].get(uid), 0, initial=True)
                        and (not self.data["unknown_user_attempts"].get(uid) or
                             (now - datetime.fromisoformat(self.data["unknown_user_attempts"][uid])).total_seconds() >= 86400)]
                    allowed = bool(unknown_uids) and cloud_refresh_due(now, None, last_attempt, 0, initial=True)
                else:
                    allowed = cloud_refresh_due(now, self.data["cloud_refreshed_at"], last_attempt,
                                                self.user_refresh_interval, initial=reason == "initial")
                if not allowed:
                    return {"status": "cached", "user_count": len(self.names)}
            # Persist before network access so restarts cannot reset the cooldown.
            async with self.mutex:
                self.data["cloud_last_attempt_at"] = now.isoformat()
                for uid in unknown_uids:
                    self.data["unknown_user_attempts"][uid] = now.isoformat()
                self.data["unknown_user_attempts"] = dict(list(self.data["unknown_user_attempts"].items())[-256:])
                await self.store.async_save(self.data)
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
        if self.automatic_discovery and not self.stopping:
            unknown = unknown_native_users(processed["records"], dt_util.utcnow())
            if unknown:
                self._spawn(self.async_refresh_users(reason="unknown", unknown_uids=unknown),
                            "Ultraloq unknown user refresh")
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
            self.context_unsubscribes = [
                self.hass.bus.async_listen("automation_triggered", self._automation_triggered),
                self.hass.bus.async_listen("call_service", self._command_called),
            ]

    @callback
    def stop_trigger(self):
        self.generation += 1
        for unsubscribe in self.lcm_unsubscribes:
            unsubscribe()
        self.lcm_unsubscribes.clear()
        for unsubscribe in self.context_unsubscribes:
            unsubscribe()
        self.context_unsubscribes.clear()
        self.automation_contexts.clear()
        self.command_contexts.clear()
        self.pending_commands.clear()
        self.transitions.clear()
        for cancel in self.transition_tasks.values():
            cancel()
        self.transition_tasks.clear()
        self.pending_lcm.clear()
        self.recent_rows.clear()
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None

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
        self.pending_commands = [item for item in self.pending_commands
                                 if abs((now - datetime.fromisoformat(item["timestamp"])).total_seconds()) <= 60]
        origins, consumed = correlate_commands(self.recent_rows.values(), self.pending_commands,
                                               self.data["command_origins"])
        self.data["command_origins"].update(origins)
        self.data["command_origins"] = dict(list(self.data["command_origins"].items())[-256:])
        self.pending_commands = [item for idx, item in enumerate(self.pending_commands) if idx not in consumed]
        return bool(matches or origins)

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
        # Require a real state transition; helper updates alone are not activity.

    @callback
    def _automation_triggered(self, event):
        entity = event.data.get("entity_id")
        if not isinstance(entity, str) or not entity.startswith("automation."):
            return
        state = self.hass.states.get(entity)
        self.automation_contexts[event.context.id] = {
            "automation_entity_id": entity,
            "automation_name": event.data.get("name") or (state.name if state else entity),
        }
        # Long-running automations can issue commands later; bound by count.
        self.automation_contexts = dict(list(self.automation_contexts.items())[-512:])

    @callback
    def _command_called(self, event):
        data = event.data
        if data.get("domain") != "lock" or data.get("service") not in ("lock", "unlock"):
            return
        targets = data.get("service_data", {}).get("entity_id", [])
        if isinstance(targets, str):
            targets = [targets]
        if not isinstance(targets, (list, tuple)) or self.data.get("trigger_entity") not in targets:
            return
        context = event.context
        origin = command_origin((context.id, context.parent_id), context.user_id,
                                self.automation_contexts)
        if not origin:
            return
        now = event.time_fired
        self.command_contexts = [item for item in self.command_contexts
                                 if 0 <= (now - item["time"]).total_seconds() <= 60]
        self.command_contexts.append({"context_id": context.id, "time": now,
                                      "operation": data["service"], "origin": origin})
        self.command_contexts = self.command_contexts[-32:]

    @callback
    def _state_changed(self, event):
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if not old or not new or new.state not in ("locked", "unlocked") or old.state == new.state or old.state in ("unknown", "unavailable"):
            return
        operation = "lock" if new.state == "locked" else "unlock"
        context = new.context
        # Require a matching explicit lock service call and shared context.
        candidates = [item for item in self.command_contexts
                      if item["operation"] == operation
                      and item["context_id"] in (context.id, context.parent_id)
                      and 0 <= (new.last_changed - item["time"]).total_seconds() <= 30]
        origin = None
        if len(candidates) == 1:
            item = candidates[0]
            origin = item["origin"]
            self.command_contexts.remove(item)
            self.pending_commands.append({"timestamp": new.last_changed.isoformat(),
                                          "operation": operation, "origin": item["origin"]})
            self.pending_commands = self.pending_commands[-32:]
        transition = {"id": context.id + ":" + new.last_changed.isoformat(),
                      "timestamp": new.last_changed.isoformat(), "operation": operation,
                      "origin": origin}
        now = dt_util.utcnow()
        self.transitions = [item for item in self.transitions
                            if abs((now - datetime.fromisoformat(item["timestamp"])).total_seconds()) <= 60]
        self.transitions.append(transition)
        generation = self.generation
        @callback
        def launch(_now):
            self.transition_tasks.pop(transition["id"], None)
            self._spawn(self._resolve_transition(transition, generation), "Ultraloq Matter-first activity")
        self.transition_tasks[transition["id"]] = async_call_later(self.hass, 3, launch)

    async def _resolve_transition(self, transition, generation):
        if self.stopping or generation != self.generation:
            return
        device = dr.async_get(self.hass).async_get_device(
            identifiers={("ultraloq_ble", self.lock.mac_uuid)}
        )
        if not device:
            return
        async with self.mutex:
            row = direct_activity(transition, self.pending_lcm, self.transitions)
            if row:
                direct_rows = self.data["direct_rows"]
                if any(item["transition_id"] == row["transition_id"] for item in direct_rows):
                    return
                direct_rows.append(dict(row))
                if row.get("user_name"):
                    self.pending_lcm = [item for item in self.pending_lcm if not (
                        item["operation"] == row["operation"] and item["name"] == row["user_name"]
                        and abs((datetime.fromisoformat(item["timestamp"]) - datetime.fromisoformat(row["timestamp"])).total_seconds()) <= 5)]
                self.data["direct_rows"] = direct_rows[-256:]
                when = datetime.fromisoformat(row["timestamp"])
                for key, attribute in (("latest", "last_activity"), ("last_unlock", "last_unlock")):
                    if key == "last_unlock" and row["operation"] != "unlock":
                        continue
                    previous = self.data[key]
                    if previous is None or when >= datetime.fromisoformat(previous["timestamp"]):
                        self.data[key] = dict(row)
                        setattr(self.lock, attribute, self.data[key])
                await self.store.async_save(self.data)
                async_dispatcher_send(self.hass, activity_signal(self.lock))
                self.hass.bus.async_fire(EVENT_ACTIVITY, {"device_id": device.id, **row})
                return
        # Each unresolved transition retains its own bounded retry, serialized per lock.
        async with self.fallback_mutex:
            if self.stopping or generation != self.generation:
                return
            await self._refresh(generation, transition["operation"],
                                datetime.fromisoformat(transition["timestamp"]))

    async def _refresh(self, generation, expected, timestamp):
        device = dr.async_get(self.hass).async_get_device(
            identifiers={("ultraloq_ble", self.lock.mac_uuid)}
        )
        if not device:
            return
        for attempt in range(3):
            if generation != self.generation:
                return
            try:
                result = await self.async_read(10, device.id)
                if any(row["operation"] == expected and
                       abs((datetime.fromisoformat(row["timestamp"]) - timestamp).total_seconds()) <= 5
                       for row in result["records"]):
                    return
            except Exception:
                _LOGGER.debug("Activity refresh failed; attempt %s", attempt + 1)
            if attempt < 2:
                await asyncio.sleep(5 * (attempt + 1))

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
            matches = match_direct_history(records, self.data["direct_rows"])
            for key, direct in matches.items():
                self.data["direct_aliases"][key] = direct["transition_id"]
                if direct.get("user_name"):
                    self.data["lcm_names"][key] = direct["user_name"]
                elif direct.get("initiated_by") in ("automation", "ha_user"):
                    self.data["command_origins"][key] = {field: direct.get(field) for field in ("initiated_by", "automation_name", "automation_entity_id")}
            self.data["direct_aliases"] = dict(list(self.data["direct_aliases"].items())[-256:])
            self._update_cached_names()
            for row in records:
                row["activity_source"] = "ble"
                self._decorate(row)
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
                    if key not in self.data["direct_aliases"] and initialized and datetime.fromisoformat(row["timestamp"]) >= datetime.fromisoformat(watermark["timestamp"]):
                        fresh.append(row)
                if latest is None or (key in matches and latest.get("transition_id") == matches[key]["transition_id"]) or datetime.fromisoformat(row["timestamp"]) >= datetime.fromisoformat(latest["timestamp"]):
                    latest = dict(row)
                if row["operation"] == "unlock" and (last_unlock is None or (key in matches and last_unlock.get("transition_id") == matches[key]["transition_id"]) or datetime.fromisoformat(row["timestamp"]) >= datetime.fromisoformat(last_unlock["timestamp"])):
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
