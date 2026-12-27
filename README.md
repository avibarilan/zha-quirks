# ZHA quirks

Custom [ZHA](https://www.home-assistant.io/integrations/zha/) quirks for Home Assistant.

| File | Device | Zigbee model |
|---|---|---|
| `aqara_fp310.py` | Aqara Presence Multi-Sensor FP310 (China-market model) | `lumi.sensor_occupy.acn1` |

## Aqara FP310

Version 2.1, written for zha-quirks 2.4.x (Home Assistant 2026.11). In use on two FP310 sensors.

It adds:

- Presence, sensitivity, absence delay and detection range (0-6 m)
- A working battery level (the sensor's standard battery report always says 0 %)
- AI interference identification and AI adaptive sensitivity
- Temperature, humidity and light sampling settings
- LED night mode
- Spatial learning and restart buttons
- Target distance, fine-tuning settings and LED hours (disabled by default)

The FP310 has no PIR sensor, so there are no PIR entities.

### Install

1. Create a folder for custom quirks, for example `/config/custom_zha_quirks`, and copy `aqara_fp310.py` into it.
2. Add this to `configuration.yaml`:

   ```yaml
   zha:
     custom_quirks_path: /config/custom_zha_quirks
   ```

3. Restart Home Assistant fully (reloading ZHA is not enough).
4. Open the FP310's device page and choose **Reconfigure**. Press the button on the sensor every couple of seconds while it runs, so the sensor stays awake.

### Known limits

- The sensor runs on battery and sleeps. Press its button just before you change a setting, or the change may fail.
- Some Zigbee2MQTT users suspect that the detection range setting can make presence freeze ([issue #32189](https://github.com/Koenkk/zigbee2mqtt/issues/32189)). This is not confirmed. Watch presence for a while after you change it.
- The battery percentage is calculated from the voltage (2.85-3.00 V), so it is an estimate.
