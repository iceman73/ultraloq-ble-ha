# Bolt SE activity history development

Status: protocol not verified; no new BLE commands or services enabled.

## Evidence

Owner reports that Xthings Home retrieves a fresh named fingerprint event with cellular and Wi-Fi disabled and Bluetooth enabled, while Bolt SE firmware 01.54.0043 remains in Matter mode. The U-tec firmware API and Matter DCL did not offer a firmware image for this device. These are owner observations, not automated hardware tests.

The existing integration has `ultraloq_ble.get_device_information` and an authenticated BLE request path in `utecio/ble/device.py`. `utecio/enums.py` does not currently define an activity-read command. Do not guess a command or send arbitrary payloads to a production lock.

## Baseline test

1. Keep Matter and LCM enabled. Close the official phone app to avoid competing BLE sessions.
2. In HA Developer Tools > Actions select `ultraloq_ble.get_device_information` and choose the Ultraloq BLE device (not the Matter device). Save only the model, firmware version, supported capabilities and query failure names; redact identifiers and raw responses.
3. Record a fingerprint unlock and a PIN unlock using the official app's offline history. Note expected user, time and operation; do not record PINs or credentials.
4. Confirm Matter and LCM continue working.

## Implementation gate

Obtain vendor documentation or an independently verified supported authenticated read-only activity interface. Confirm that the operation neither clears logs nor changes device state. Only then add a manual refresh action using the existing connection management. No automatic polling in the first implementation.

The planned result contains record identifier (if available), event timestamp, operation, credential type and resolved username. Treat missing data as unknown; do not infer manual operation from an absent user. Test duplicate suppression, new users, stale records and connection failures before enabling event-driven refresh.

## Acceptance

A fresh fingerprint event must return the correct name and timestamp without changing lock state or settings. Existing Matter and LCM functionality must remain intact. No firmware flashing, credential changes, or unverified commands are part of this work.
