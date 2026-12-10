<h1 align="center">Ultraloq BLE</h1>

<p align="center"><b>Control your Bluetooth capable U-Tec locks locally and natively in Home Assistant.</b>
</p>

---

This is a [forked](https://github.com/maeneak/utecio-ha) Home Assistant custom integration for Ultraloq / U-Tec / Xthings BLE locks.

I really wanted to have local control over my U-Bolt Pro locks, and the original integration wouldn't even start the config process. So I forked it and fixed the biggest bugs, then did extensive testing and iterating with the help of Codex. In addition to extending lock support, battery, door, and sound status are now first-class entities, along with full controls for auto-lock and lock mode. This integration should have all of the original features for non U-Bolt Pro locks, *plus* full support for the U-Bolt Pro locks and Ultraloq UL3-BT (SmartLockByBle) lever locks.

## Native lock activity and unified user identification (activity beta)

This fork adds native activity history to the existing local BLE controls. On the tested Ultraloq Bolt SE (API model `Bolt`, BT264, firmware 01.54.0043), it retrieves the lock's own activity records, identifies native fingerprint users, and distinguishes manual, automatic and Matter operations. Beta 5 adds experimental Lock Code Manager (LCM) correlation for Matter keypad users.

| Operation | Identity source |
| --- | --- |
| Native fingerprint / PIN / keycard | Native BLE UID and cached U-tec username (fingerprint hardware-tested; PIN/keycard require validation) |
| Matter PIN | Named LCM credential-use event correlated to a native Matter activity record |
| Manual / automatic operation | Native BLE operation source, never guessed from a missing name |
| Matter / remote operation without a named match | Operation source only; no invented username |

### Cache-first username discovery (Beta 8)

Existing cached native user names are loaded locally on HA restart or integration reload, without an automatic Xthings login. An empty directory from a successful previous refresh is also a valid cache. Cloud access is needed only for initial discovery if no successful directory exists, recent unknown native credentials, explicit manual refresh, or optional scheduled refresh.

In Settings → Devices & services → Ultraloq BLE → Configure:

- **Automatic activity user discovery**: enabled by default; disable to prevent all automatic user-directory requests, including initial discovery. Cached and manually mapped names continue to work. Explicit refresh remains available when cloud access is enabled.
- **Cloud user refresh interval**: 0 (disabled, default), 24 hours (daily), or 168 hours (weekly). Scheduled checks only run when automatic discovery is enabled and the cached directory is due. They do not force a startup login.

Automatic attempts are separated by at least five minutes across restarts; repeat unresolved native UIDs are retried at most once per day per UID, using a bounded persistent cache. Only recent successful credential operations (last two minutes) trigger discovery, not old history or failed attempts. Manual refresh bypasses these limits. Failed refreshes preserve existing names. Renamed/deleted cloud users may require manual or scheduled refresh. Mapped Users exposes the automatic policy, refresh interval, last attempt and last successful refresh.

This reduces Xthings login notifications; it does not disable account security alerts or change Cloud Battery Level polling, metadata refresh, initial account setup or reauthentication. Those operations may still log in separately. No cloud token is persisted by this feature.

### Matter-first activity (Beta 7)

Confirmed Matter operations no longer require an activity-history BLE connection. With the existing linked Matter entity, a real lock-state transition waits three seconds for a named Lock Code Manager credential event. A unique matching LCM name, or an explicitly context-verified HA lock command, updates Last Action / Last Unlock directly. LCM helper changes without a state transition do not generate independent activity.

Unresolved transitions (including apparent manual operations that could be fingerprints) use BLE history as fallback, with up to three attempts, 5/10-second retry delays and ten records per read. Separate transitions are retained rather than canceling the previous transition. No periodic activity polling is introduced. Existing integration status/battery polling is unchanged. Native auto-lock and manual operations are identified by BLE unless independently verified by a future Matter source adapter; raw Matter operation-source codes are not assumed reliable on this hardware.

Direct activity records have `activity_source: matter_lcm` or `matter_context`, a transition ID, and no fabricated BLE record index or native UID. BLE activity records have `activity_source: ble`. A later manual or fallback history read reconciles unique matching Matter records within five seconds without emitting a duplicate event. Timing ambiguity, clock skew, repeated same-operation events and missed Matter transitions can prevent reconciliation; manual history retrieval remains available. Direct events use HA transition time, not a hardware timestamp. Beta 7 requires live validation of the no-BLE path and fallback behavior.

### Activity entities

Supported Bolt locks expose **Last Action**, **Last Unlock** and **Mapped Users**. Last Unlock retains the most recent unlock even after the door locks again. Mapped Users counts native cloud and manual UID mappings, not the separate Matter directory. Its attributes report cloud refresh status. Activity sensors persist across Home Assistant restarts.

### Setup and usage

Install the activity beta prerelease from [this fork](https://github.com/iceman73/ultraloq-ble-ha/releases) in HACS and restart Home Assistant. In Developer Tools → Actions, select the BLE device (not the Matter device) for each action below. Replace the example device ID and lock entity with your actual values.

```yaml
action: ultraloq_ble.refresh_activity_users
data:
  device_id: YOUR_BLE_DEVICE_ID
```

This read-only action returns native user names and UIDs. Beta 8 uses cached names at startup, discovers recent unknown native credentials on demand and disables scheduled refresh by default. The manual action bypasses that rate limit. Successful refreshes replace the cloud directory; failures preserve the cache. Manual UID mappings take precedence.

```yaml
action: ultraloq_ble.set_activity_trigger
data:
  device_id: YOUR_BLE_DEVICE_ID
  entity_id: lock.front_door_matter
```

Link the existing Matter lock to the BLE lock once. In Beta 7, a lock-state transition first attempts direct Matter/LCM attribution, falling back to BLE only when unresolved. This is event-driven, not continuous activity polling. Omit `entity_id` to disable the link. No Lock Code Manager installation is required for native BLE activity.

For Matter keypad identification, configure [Lock Code Manager](https://github.com/raman325/lock_code_manager) to manage the same Matter entity. Beta 5 listens for its modern `lock_code_manager_credential_used` and legacy `lock_code_manager_lock_state_changed` bus events. Modern events must identify the linked lock as both source and target, with PIN credential type. Legacy events must carry a positive slot and name. A named event can resolve an unambiguous matching state transition directly (Beta 7); unresolved activity may be correlated with native Matter history. Unmatched or ambiguous records remain unnamed. Native fingerprint identities and explicit manual operations are never overridden. No Matter slot-to-native-UID conversion is attempted. Names are obtained from actual use events, not a full enumeration of Matter users.

```yaml
action: ultraloq_ble.get_activity_logs
data:
  device_id: YOUR_BLE_DEVICE_ID
  limit: 10
```

Returns one to ten records with timestamps, operation, source, UID, resolved name, and completeness/acknowledgement diagnostics. Matter's reserved administrator UID is not a personal identity. LCM-correlated rows retain the native Matter source and include `identity_source: lock_code_manager`. The integration retains a bounded set of correlation results and deduplication keys. New native activity emits `ultraloq_ble_lock_activity`; first history import does not replay old events. A late LCM name can update the sensors without emitting a duplicate activity event, so event consumers may initially see an unnamed record.

Optional native UID override:

```yaml
action: ultraloq_ble.set_activity_user
data:
  device_id: YOUR_BLE_DEVICE_ID
  user_id: 123456
  name: Example User
```

Use an empty name to remove an override. Do not map reserved administrator IDs.

### Automation versus internal auto-lock (Beta 6)

With the existing Matter trigger entity configured, Last Action and Last Unlock distinguish a verified Home Assistant automation from the lock's own auto-lock operation.

| Example sensor state | Meaning |
| --- | --- |
| Locked Automatically | Native lock auto-lock source |
| Locked by Automation: Night Lock | Matching HA automation, lock service call and state context |
| Locked via App | Matching authenticated HA user command |
| Locked via Matter | Matter operation without verified attribution |
| Unlocked by Guest | Named credential; takes precedence over command attribution |

The sensors and activity records expose `initiated_by` (automation, ha_user, device, manual, credential or unknown), `automation_name`, `automation_entity_id`, `is_automation` and `is_auto_lock`. The original `operation_source` is preserved. False automation flags mean no verified automation attribution, not proof that an external automation was absent.

Beta 6 observes HA automation_triggered and call_service events. It requires an explicit lock.lock or lock.unlock entity target matching the linked Matter lock and a matching state transition context within 30 seconds. Beta 7 can use that verified transition directly without BLE. It does not attribute operations solely from timestamps or parent IDs. Native manual, auto-lock and named credentials take precedence. Context loss, area/device-only targets, indirect scripts or external controllers may leave the source as Matter. HA user attribution does not prove which frontend or API client was used. No additional configuration is necessary for explicit entity-targeted calls. Attribution is experimental until hardware tested.

### Privacy, offline operation and validation

The new activity cache retains usernames, native IDs, timestamps and correlation metadata only; it does not persist PIN values, fingerprint templates or cloud session tokens from user discovery. Existing integration authentication/device metadata is unchanged. BLE reads use the existing authenticated connection. Username refresh uses the existing U-tec account over HTTPS; cached names remain usable offline. Matter/LCM correlation uses local HA events and does not require a cloud user refresh.

Beta 4 was hardware-tested for complete history retrieval, native user discovery, historical fingerprint naming and automatic live fingerprint sensor updates for two users. Offline cache and newly added user testing remain outstanding. Beta 5 correlation is experimental pending physical Matter keypad tests. Activity history is currently enabled only for API model Bolt with BT264 framing; other models retain existing controls. Clock skew, rapid repeated operations, unavailable BLE, missing LCM events or differences in firmware event source can prevent correlation. No historical Matter names are reconstructed from events that occurred before the integration observed them.

## Requirements

- Active (GATT) Bluetooth support in Home Assistant, whether through [your host's built in Bluetooth](https://www.home-assistant.io/integrations/bluetooth/), a [local USB adapter](https://a.co/d/09RioHgV), or an [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy/).
- Internet connection on initial setup to get lock info from the Xthings API - this will be user controlled in the future.

## Features

Entities currently exposed per lock (when supported by your lock):

- `lock.name_of_lock`
- `sensor.battery_level`
- `sensor.cloud_battery_level` (optional, requires enabling cloud polling)
- `sensor.autolock_time`
- `sensor.autolock_mode`
- `sensor.last_successful_communication`
- `sensor.model`
- `sensor.firmware_version`
- `binary_sensor.door`
- `binary_sensor.sound`
- `select.lock_mode`
- `switch.mute` (`mdi:volume-mute`; on means sounds are muted)
- `button.rescan`
- `button.restart`

Actions:

- `ultraloq_ble.refresh_locks`: refreshes cached lock metadata from the cloud; reloads entries when needed.
- `ultraloq_ble.get_activity_logs`: reads native BLE history with resolved usernames.
- `ultraloq_ble.refresh_activity_users`: refreshes native UID/name mappings.
- `ultraloq_ble.set_activity_user`: adds or removes a manual native UID override.
- `ultraloq_ble.set_activity_trigger`: links an existing lock entity for event-driven activity reads and optional LCM correlation.
- `ultraloq_ble.get_device_information`: queries all supported information from a selected lock over BLE.
- `ultraloq_ble.set_device_time`: sets a selected lock's clock from Home Assistant's local time or a supplied date and time.
- `ultraloq_ble.set_device_autolock`: configures auto-lock time, door-sensor mode, and enabled state, or sends a manual hex payload.

Important Bluetooth note:

- Passive advertisement-only proxies are not enough for lock control
- Shelly Bluetooth proxy sightings can help discovery, but active GATT connectivity is what actually matters for operating the lock
- If HA decides that the advertisement is not connectable, it will cause status updates and lock controls to fail

## Install

You can install using HACS:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=iceman73&repository=ultraloq-ble-ha&category=integration)

Or manually:

1. Open your Home Assistant config directory.
1. Create `custom_components` if it does not already exist.
1. Copy the `custom_components/ultraloq_ble/` folder from this repository into your Home Assistant config directory.
1. Restart Home Assistant.

## Notes

### UL3-BT (SmartLockByBle)

- API model `UL3-BT` maps to `SmartLockByBle`.
- Unlock over BLE is **momentary** (same as the official app). Use **Lock Mode → Passage** for sustained unlock, then **Normal** to exit.
- Lock state starts unknown and is assumed after an acknowledged action. Battery and clock reads do not confirm whether the lock is locked.
- Restart and clock writes are unavailable on the original UL3-BT until support is verified. Battery and clock reads remain available.
- Battery level is byte 4 of the UL3 `GET_BATTERY` reply (no separate status byte). Optional read failures are counted; after repeated failures the sensor goes unknown and exposes `last_battery_read` / `battery_read_failures`.
- Unplug the official Ultraloq Wi‑Fi bridge while using this integration — it fights for the exclusive GATT session.
- Put an ESPHome Bluetooth proxy (active GATT) close to the lock; back-to-back commands can still fail with `ESP_GATT_ERROR` if the previous session has not finished tearing down.

### Speed and Reliability

Known models select an explicit legacy, BT264, or UL3 protocol independently of their feature capabilities. Unrecognized models retain the historical BT264 fallback, but restart and clock writes require an explicitly supported model.

This integration relies on a direct, active BLE connection to the lock. Ultraloq locks are VERY stingy about BLE connections, even with the offical WiFi bridge. This means that updates may occasionally fail, and the update speed will be much lower than a normal Zigbee/WiFi lock.

### Offline-ish Behavior

This integration is designed so the cloud is used only when needed:

- first setup
- credential reauthentication
- manual lock metadata refresh
- optional Cloud Battery Level polling, only when explicitly enabled
- native activity username discovery on supported Bolt locks when cloud access is enabled (initial discovery, on-demand unknown-user refresh and optional scheduled refresh)

Normal operation such as:

- lock
- unlock
- state updates
- reading battery/autolock/mode values
- setting the auto-lock timer

is intended to happen locally over BLE.

I am working on a local only version, but I am still exploring whether it's viable for normal users.

### Entities

Each lock may expose:

- `sensor.battery_level`: reports High, Medium, Low, or Critical.
- `sensor.cloud_battery_level`: optional cloud-reported battery percentage, named Cloud Battery Level.
- `sensor.autolock_time`: read-only auto-lock delay in whole seconds.
- `sensor.autolock_mode`: reports Immediate or Door Sensor mode.
- `sensor.last_successful_communication`: timestamp of the last valid, successful BLE response from the lock.
- `sensor.model`: diagnostic model identification from BLE when supported, otherwise the configured model. The original Pro firmware reports the family name `U-Bolt`; this does not change the integration's model capability mapping.
- `sensor.firmware_version`: diagnostic firmware version, initially from cached cloud metadata when present. Models with model-read support attempt a BLE identification read once after the first successful status poll per integration load; **Get device information** can retry it. Unsupported or malformed responses retain the existing version.
- `binary_sensor.door`: reports open or closed on models with door-sensor support.
- `binary_sensor.sound`: reports whether lock sounds are enabled on models with mute-mode support.
- `select.lock_mode`: contains only the modes supported by that model.
- `switch.mute`: mutes sounds when on, using admin login followed by a write and confirmation read. It is created for models declaring mute support; the existing Sound binary sensor remains available.
- `button.rescan`: immediately requests fresh state over BLE.
- `button.restart`: reboots the lock over BLE.

Notes:

- Availability is shared across a lock's BLE entities, except the Rescan and Restart buttons, which remain available so recovery can be attempted. Model, Firmware Version, Last Successful Communication, and Cloud Battery Level remain visible independently of BLE availability.
- Capability-dependent entities are only created when the model mapping reports support.
- The work-mode framing and auto-lock field corrections apply to all models marked `bt264` in the capability table, including the generic fallback for unknown models. Non-`bt264` models retain their existing layouts. The corrections were derived from official U-Bolt `02.28.0020` firmware; their application to the rest of the `bt264` family still needs hardware validation.

The auto-lock enabled binary sensor has been removed for all models because the response field was incorrectly interpreted as an enabled flag. Existing entity registry entries are removed on integration reload; automations referencing that sensor need updating.

### Cloud Battery Level (optional)

In the integration's **Configure** options, enable **Cloud Battery Level** and choose a cloud poll interval of 6, 12, or 24 hours (default: 12). It is off by default. Enabling it adds a percentage sensor alongside each lock's existing Bluetooth battery-level sensor, with the `mdi:battery-plus-variant` icon.

Each refresh performs a U-tec cloud login and fetches the account's device metadata once for all locks. It does not reload the integration or change BLE polling. Cloud failures leave BLE control unaffected and retain the last successful reading. The sensor's `last_successful_cloud_fetch` and `cloud_update_success` attributes show whether that reading may be stale. With no successful reading, the state is unknown; missing values and invalid percentages (including `-99`) are also unknown. Zero percent is accepted unless the same cloud response's categorical `battery` level is Medium or High; some locks report `0` alongside a High level, so that contradictory zero is reported as unknown.

The first cloud fetch runs in the background so local sensors can load immediately. To request another fetch without reloading, call `homeassistant.update_entity` for a Cloud Battery Level sensor. Requests share the account's coordinator, which prevents simultaneous fetches and batches overlapping refresh requests.

The percentage is whatever the cloud reports; a successful fetch does not guarantee a recent measurement from the lock or bridge. The sensor remains available independently of Bluetooth. Cloud polling is unavailable for local-only installations.

If the sensor is unknown despite a successful fetch, its `cloud_battery_status` attribute distinguishes `percentage_missing`, `percentage_invalid`, `percentage_zero_contradicted` (0% reported alongside a Medium or High cloud level), and `device_not_returned` (no matching cloud device). A usable reading reports `percentage_valid`. After a failed fetch, this status describes the last successful response.

### Actions

`ultraloq_ble.set_device_autolock` configures auto-lock locally over BLE. After a successful write, it reads the setting back from the lock and immediately updates `sensor.autolock_time` and `sensor.autolock_mode`.

- `device_id`: lock to configure.
- `duration`: delay before automatically locking.
- `door_sensor`: when enabled, lock immediately after the door sensor reports closed; when disabled, use timer mode.
- `enabled`: turn auto-lock on or off.
- `manual`: optional raw hexadecimal `SET_AUTOLOCK` payload. This overrides `duration`, `door_sensor`, and `enabled`.

### Known Limitations

- Bluetooth quality matters a lot. Weak or non-connectable advertisements will cause timeouts or unavailable entities. You will need active-capable Bluetooth nodes very close to each lock.
- Some lock models may still need extra command or capability tuning.
- State updates after a lock or unlock are very slow and dependent on refresh interval. Perhaps there is a way to subscribe to Ultraloq BLE pushes, but I do not have the tools to reverse engineer such a thing.
- Shelly Bluetooth proxies are incapable of starting an active GATT BLE connection, so you will need either a USB Bluetooth adapter or an ESPHome device with `active: true` enabled in the Bluetooth configuration.
- There is a Bleak depreciation warning in the debug logs. I am aware of this but I'd like to get the rest of the implementation stable before attacking that.
- Some locks randomly go offline due to them not responding to `ADMIN_LOGIN`. I am working on a fix, but it only happens occasionally.

### Lock shows up but will not operate

Check:

- the lock is in Bluetooth range
- your Home Assistant Bluetooth adapter or ESPHome proxy can make active connections
- the lock is not only being seen as `connectable: false`
- Unsupported device, in which case you could try reporting an issue here

*Full disclaimer: Most of the improvements from the original were by GPT 5.6 Sol and GPT 5.4 Codex. However, I personally use this integration and I am happy with it, so I am sharing it in case it could be useful to anyone else.*
