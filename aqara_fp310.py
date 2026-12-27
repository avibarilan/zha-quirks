"""ZHA custom quirk for the Aqara Presence Multi-Sensor FP310 (lumi.sensor_occupy.acn1).

Version 2.1 - written for zha-quirks 2.4.x (Home Assistant 2026.11).

The FP310 is the China-market, 24 GHz mmWave-only sibling of the FP300. It has no PIR
sensor, so the PIR entities of the FP300 do not exist here. Everything else lives on the
Aqara manufacturer cluster 0xFCC0, with the same attribute ids as the FP300.

What this quirk adds on top of plain ZHA:
  * Presence (0xFCC0 / 0x0142), with attribute reporting configured so the sensor keeps
    sending presence on its own (the CN firmware can otherwise go quiet after idling).
  * Working battery: voltage comes from tag 23 of the Aqara 0x00F7 report. The standard
    battery cluster of this device always says 0 %, so its reports are ignored.
  * Presence sensitivity, absence delay, detection range (0-6 m).
  * AI interference identification / AI adaptive sensitivity.
  * Target distance + the button that starts distance tracking.
  * Temperature / humidity / light sampling and reporting settings.
  * LED night mode and its schedule.
  * Spatial learning and restart buttons.

Attribute names of the entities that existed in version 1 (presence, sensitivity,
absence_delay_timer, target_distance, spatial_learning, restart_device) are unchanged,
so the existing entities keep their entity ids and history.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final

from zigpy import types as t
from zigpy.typing import UNDEFINED, AddressingMode, UndefinedType
from zigpy.zcl import (
    AttributeReadEvent,
    AttributeReportedEvent,
    AttributeUpdatedEvent,
    foundation,
)
from zigpy.zcl.foundation import (
    BaseAttributeDefs,
    DataTypeId,
    ZCLAttributeDef,
    ZCLHeader,
)

from zhaquirks import LocalDataCluster
from zhaquirks.builder import (
    PERCENTAGE,
    BinarySensorDeviceClass,
    EntityType,
    NumberDeviceClass,
    QuirkBuilder,
    ReportingConfig,
    SensorDeviceClass,
    SensorStateClass,
    UnitOfLength,
    UnitOfTemperature,
    UnitOfTime,
)
from zhaquirks.const import BatterySize
from zhaquirks.xiaomi import (
    BATTERY_QUANTITY_ATTR,
    BATTERY_SIZE_ATTR,
    BATTERY_VOLTAGE_MV,
    XIAOMI_AQARA_ATTRIBUTE_E1,
    XiaomiAqaraE1Cluster,
    XiaomiPowerConfiguration,
)

_LOGGER = logging.getLogger(__name__)

AQARA_MFG_CODE: Final = 0x115F

# Tags inside the Aqara 0x00F7 report that carry the battery state on the FP300/FP310
TLV_BATTERY_VOLTAGE: Final = "0xff01-23"  # millivolts


class FP310Sensitivity(t.enum8):
    """Presence detection sensitivity."""

    LOW = 1
    MEDIUM = 2
    HIGH = 3


class FP310Sampling(t.enum8):
    """Sampling frequency of the temperature/humidity and light sensors."""

    OFF = 0
    LOW = 1
    MEDIUM = 2
    HIGH = 3
    CUSTOM = 4


class FP310ReportMode(t.enum8):
    """What triggers a report when sampling is set to Custom."""

    THRESHOLD = 1
    INTERVAL = 2
    THRESHOLD_AND_INTERVAL = 3


class FP310PowerConfiguration(XiaomiPowerConfiguration):
    """Battery level calculated from the voltage in the Aqara 0x00F7 report.

    Two CR2450 cells in parallel: 3.00 V is full, 2.85 V is empty (same curve as
    Zigbee2MQTT uses for the FP310).
    """

    MIN_VOLTS_MV = 2850
    MAX_VOLTS_MV = 3000

    def __init__(self, *args, **kwargs) -> None:
        """Init."""
        super().__init__(*args, **kwargs)
        self._CONSTANT_ATTRIBUTES = {
            BATTERY_QUANTITY_ATTR: 2,
            BATTERY_SIZE_ATTR: BatterySize.CR2450,
        }

    def battery_percent_reported(self, battery_percent: int) -> None:
        """Ignore percentage values, the voltage is the single source of truth."""

    def _last_reported_millivolts(self) -> int | None:
        """Battery voltage from the last Aqara report the device sent (it is cached)."""
        manu = getattr(self.endpoint, AqaraFP310ManuCluster.ep_attribute, None)
        if manu is None:
            return None
        try:
            blob = manu.get(XIAOMI_AQARA_ATTRIBUTE_E1)
            if not blob:
                return None
            return manu._parse_aqara_attributes(bytes(blob)).get(BATTERY_VOLTAGE_MV)
        except Exception:  # noqa: BLE001
            return None

    def get(self, key: int | str, default: Any | None = None) -> Any:
        """Answer voltage and percentage from the cached Aqara report.

        The values calculated at the moment a report arrives are lost when Home
        Assistant restarts, the cached report itself is not. Reading it here makes the
        battery correct straight after a restart instead of showing 0 %.
        """
        try:
            attr_id = self.find_attribute(key).id
        except KeyError:
            return super().get(key, default)
        if attr_id in (self.BATTERY_VOLTAGE_ATTR, self.BATTERY_PERCENTAGE_REMAINING):
            millivolts = self._last_reported_millivolts()
            if millivolts is not None:
                if attr_id == self.BATTERY_VOLTAGE_ATTR:
                    return round(millivolts / 100, 1)
                clamped = max(self.MIN_VOLTS_MV, min(self.MAX_VOLTS_MV, millivolts))
                return round((clamped - self.MIN_VOLTS_MV) * self._slope)
        return super().get(key, default)

    def handle_cluster_general_request(
        self,
        hdr: ZCLHeader,
        args: list,
        *,
        dst_addressing: AddressingMode | None = None,
    ) -> None:
        """Drop the device's own battery reports, they are always 0 %."""
        if hdr.command_id == foundation.GeneralCommand.Report_Attributes:
            if not hdr.frame_control.disable_default_response:
                self.send_default_rsp(hdr, foundation.Status.SUCCESS)
            return
        super().handle_cluster_general_request(hdr, args, dst_addressing=dst_addressing)


class AqaraFP310ManuCluster(XiaomiAqaraE1Cluster):
    """Aqara manufacturer cluster (0xFCC0) of the FP310."""

    class AttributeDefs(BaseAttributeDefs):
        """Manufacturer specific attributes."""

        # --- Aqara multi-value report (battery lives in here) ---
        aqara_attributes: Final = ZCLAttributeDef(
            id=XIAOMI_AQARA_ATTRIBUTE_E1,
            type=t.LVBytes,
            manufacturer_code=AQARA_MFG_CODE,
        )

        # --- Presence ---
        presence: Final = ZCLAttributeDef(
            id=0x0142,
            type=t.Bool,
            zcl_type=DataTypeId.uint8,
            access="rp",
            manufacturer_code=AQARA_MFG_CODE,
        )
        sensitivity: Final = ZCLAttributeDef(
            id=0x010C,
            type=FP310Sensitivity,
            zcl_type=DataTypeId.uint8,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        absence_delay_timer: Final = ZCLAttributeDef(
            id=0x0197,
            type=t.uint32_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        # 5 bytes: 0x00 0x03 + 24-bit mask, one bit per 0.25 m slice starting at the sensor
        detection_range_raw: Final = ZCLAttributeDef(
            id=0x019A,
            type=t.LVBytes,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )

        # --- AI helpers ---
        ai_sensitivity_adaptive: Final = ZCLAttributeDef(
            id=0x015D,
            type=t.uint8_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        ai_interference_source_selfidentification: Final = ZCLAttributeDef(
            id=0x015E,
            type=t.uint8_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )

        # --- Target distance ---
        target_distance: Final = ZCLAttributeDef(
            id=0x015F,
            type=t.uint32_t,
            access="rp",
            manufacturer_code=AQARA_MFG_CODE,
        )
        track_target_distance: Final = ZCLAttributeDef(
            id=0x0198,
            type=t.uint8_t,
            access="w",
            manufacturer_code=AQARA_MFG_CODE,
        )

        # --- Temperature & humidity sampling / reporting ---
        temp_humidity_sampling: Final = ZCLAttributeDef(
            id=0x0170,
            type=FP310Sampling,
            zcl_type=DataTypeId.uint8,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        temp_humidity_sampling_period: Final = ZCLAttributeDef(
            id=0x0162,
            type=t.uint32_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        temp_reporting_interval: Final = ZCLAttributeDef(
            id=0x0163,
            type=t.uint32_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        temp_reporting_threshold: Final = ZCLAttributeDef(
            id=0x0164,
            type=t.uint16_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        temp_reporting_mode: Final = ZCLAttributeDef(
            id=0x0165,
            type=FP310ReportMode,
            zcl_type=DataTypeId.uint8,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        humidity_reporting_interval: Final = ZCLAttributeDef(
            id=0x016A,
            type=t.uint32_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        humidity_reporting_threshold: Final = ZCLAttributeDef(
            id=0x016B,
            type=t.uint16_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        humidity_reporting_mode: Final = ZCLAttributeDef(
            id=0x016C,
            type=FP310ReportMode,
            zcl_type=DataTypeId.uint8,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )

        # --- Light sampling / reporting ---
        light_sampling: Final = ZCLAttributeDef(
            id=0x0192,
            type=FP310Sampling,
            zcl_type=DataTypeId.uint8,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        light_sampling_period: Final = ZCLAttributeDef(
            id=0x0193,
            type=t.uint32_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        light_reporting_interval: Final = ZCLAttributeDef(
            id=0x0194,
            type=t.uint32_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        light_reporting_threshold: Final = ZCLAttributeDef(
            id=0x0195,
            type=t.uint16_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        light_reporting_mode: Final = ZCLAttributeDef(
            id=0x0196,
            type=FP310ReportMode,
            zcl_type=DataTypeId.uint8,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )

        # --- LED ---
        led_disabled_night: Final = ZCLAttributeDef(
            id=0x0203,
            type=t.Bool,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )
        # start hour | start minute << 8 | end hour << 16 | end minute << 24
        led_schedule_raw: Final = ZCLAttributeDef(
            id=0x023E,
            type=t.uint32_t,
            access="rw",
            manufacturer_code=AQARA_MFG_CODE,
        )

        # --- Maintenance actions ---
        spatial_learning: Final = ZCLAttributeDef(
            id=0x0157,
            type=t.uint8_t,
            access="w",
            manufacturer_code=AQARA_MFG_CODE,
        )
        restart_device: Final = ZCLAttributeDef(
            id=0x00E8,
            type=t.Bool,
            access="w",
            manufacturer_code=AQARA_MFG_CODE,
        )

    def __init__(self, *args, **kwargs) -> None:
        """Init."""
        super().__init__(*args, **kwargs)
        for event_type in (
            AttributeReportedEvent.event_type,
            AttributeUpdatedEvent.event_type,
            AttributeReadEvent.event_type,
        ):
            self.on_event(event_type, self._forward_packed_settings)

    def _forward_packed_settings(
        self, event: AttributeReportedEvent | AttributeUpdatedEvent | AttributeReadEvent
    ) -> None:
        """Unpack the two packed attributes into the friendly settings cluster."""
        settings = getattr(self.endpoint, FP310SettingsCluster.ep_attribute, None)
        if settings is None or event.value is None:
            return
        if event.attribute_id == self.AttributeDefs.detection_range_raw.id:
            settings.detection_range_received(event.value)
        elif event.attribute_id == self.AttributeDefs.led_schedule_raw.id:
            settings.led_schedule_received(event.value)

    def _parse_aqara_attributes(self, value: Any) -> dict[str, Any]:
        """Parse the 0x00F7 report and pick the battery voltage out of tag 23."""
        attributes = super()._parse_aqara_attributes(value)
        if TLV_BATTERY_VOLTAGE in attributes:
            attributes[BATTERY_VOLTAGE_MV] = attributes.pop(TLV_BATTERY_VOLTAGE)
        return attributes

    async def apply_custom_configuration(self, *args, **kwargs) -> None:
        """Runs on pairing and on 'Reconfigure': fetch what no entity reads by itself."""
        try:
            await self.read_attributes(
                [
                    self.AttributeDefs.aqara_attributes.id,
                    self.AttributeDefs.detection_range_raw.id,
                    self.AttributeDefs.led_schedule_raw.id,
                ]
            )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("FP310: initial read of battery/range/LED failed: %r", exc)


class FP310SettingsCluster(LocalDataCluster):
    """Virtual cluster that turns two packed attributes into normal numbers.

    Nothing in here is sent to the device as is. A write is translated into a write of
    the packed attribute on the manufacturer cluster (0xFCC0).
    """

    cluster_id = 0xFCF0
    ep_attribute = "aqara_fp310_settings"

    SLICE_CM: Final = 25  # one bit of the detection mask is 0.25 m
    SLICE_COUNT: Final = 24  # 24 slices = 6 m
    RANGE_PREFIX: Final = b"\x00\x03"
    DEFAULT_LED_SCHEDULE: Final = 0x00090015  # 21:00 -> 09:00

    class AttributeDefs(BaseAttributeDefs):
        """Friendly attributes."""

        # Maximum detection distance in centimetres (0 - 600)
        detection_range: Final = ZCLAttributeDef(id=0x0000, type=t.uint16_t)
        led_off_start_hour: Final = ZCLAttributeDef(id=0x0001, type=t.uint8_t)
        led_off_end_hour: Final = ZCLAttributeDef(id=0x0002, type=t.uint8_t)

    _VALID_ATTRIBUTES = {0x0000, 0x0001, 0x0002}

    def __init__(self, *args, **kwargs) -> None:
        """Init."""
        super().__init__(*args, **kwargs)
        self._write_lock = asyncio.Lock()

    @property
    def _manu(self) -> AqaraFP310ManuCluster:
        return getattr(self.endpoint, AqaraFP310ManuCluster.ep_attribute)

    # ----- device -> Home Assistant -----

    @classmethod
    def _decode_range(cls, raw: Any) -> int | None:
        """Detection mask -> distance in centimetres."""
        if raw is None:
            return None
        raw = bytes(raw)
        if len(raw) != 5:
            return None
        return int.from_bytes(raw[2:5], "little").bit_length() * cls.SLICE_CM

    def _current(self, attr_id: int) -> int | None:
        """Work a friendly value out of what the manufacturer cluster has cached."""
        manu_defs = AqaraFP310ManuCluster.AttributeDefs
        if attr_id == self.AttributeDefs.detection_range.id:
            return self._decode_range(self._manu.get(manu_defs.detection_range_raw.id))
        packed = self._manu.get(manu_defs.led_schedule_raw.id)
        if packed is None:
            return None
        if attr_id == self.AttributeDefs.led_off_start_hour.id:
            return int(packed) & 0xFF
        if attr_id == self.AttributeDefs.led_off_end_hour.id:
            return (int(packed) >> 16) & 0xFF
        return None

    def get(self, key: int | str, default: Any | None = None) -> Any:
        """Always answer from the device's own (cached) packed attributes.

        This cluster is not stored by Home Assistant, so after a restart it would be
        empty. The packed attributes on 0xFCC0 are stored, so decode them on demand.
        """
        try:
            attr_id = self.find_attribute(key).id
            value = self._current(attr_id)
        except Exception:  # noqa: BLE001
            return super().get(key, default)
        return value if value is not None else super().get(key, default)

    def detection_range_received(self, raw: bytes) -> None:
        """Tell the entity that the detection range changed."""
        centimetres = self._decode_range(raw)
        if centimetres is None:
            self.debug("Unexpected detection range payload: %r", raw)
            return
        self._update_attribute(self.AttributeDefs.detection_range.id, centimetres)

    def led_schedule_received(self, raw: int) -> None:
        """Tell the entities that the LED schedule changed."""
        raw = int(raw)
        self._update_attribute(self.AttributeDefs.led_off_start_hour.id, raw & 0xFF)
        self._update_attribute(
            self.AttributeDefs.led_off_end_hour.id, (raw >> 16) & 0xFF
        )

    # ----- Home Assistant -> device -----

    async def write_attributes(
        self,
        attributes: dict[str | int | foundation.ZCLAttributeDef, Any],
        manufacturer: int | UndefinedType | None = UNDEFINED,
        **kwargs,
    ) -> list[list[foundation.WriteAttributesStatusRecord]]:
        """Translate a friendly value into the packed attribute and send that."""
        defs = self.AttributeDefs
        manu_defs = AqaraFP310ManuCluster.AttributeDefs
        wanted = {self.find_attribute(a).id: v for a, v in attributes.items()}
        result = [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]

        async with self._write_lock:
            if defs.detection_range.id in wanted:
                centimetres = max(0, min(600, int(wanted[defs.detection_range.id])))
                slices = min(self.SLICE_COUNT, round(centimetres / self.SLICE_CM))
                mask = (1 << slices) - 1
                raw = t.LVBytes(self.RANGE_PREFIX + mask.to_bytes(3, "little"))
                result = await self._manu.write_attributes(
                    {manu_defs.detection_range_raw.id: raw}
                )
                if self._succeeded(result):
                    self.detection_range_received(raw)

            if (
                defs.led_off_start_hour.id in wanted
                or defs.led_off_end_hour.id in wanted
            ):
                packed = self._manu.get(manu_defs.led_schedule_raw.id)
                if packed is None:
                    packed = self.DEFAULT_LED_SCHEDULE
                packed = int(packed)
                if defs.led_off_start_hour.id in wanted:
                    hour = max(0, min(23, int(wanted[defs.led_off_start_hour.id])))
                    packed = (packed & ~0xFF) | hour
                if defs.led_off_end_hour.id in wanted:
                    hour = max(0, min(23, int(wanted[defs.led_off_end_hour.id])))
                    packed = (packed & ~(0xFF << 16)) | (hour << 16)
                result = await self._manu.write_attributes(
                    {manu_defs.led_schedule_raw.id: packed}
                )
                if self._succeeded(result):
                    self.led_schedule_received(packed)

        return result

    @staticmethod
    def _succeeded(result: list) -> bool:
        return all(
            record.status == foundation.Status.SUCCESS
            for group in result
            for record in group
        )


MANU: Final = AqaraFP310ManuCluster.AttributeDefs
MANU_ID: Final = AqaraFP310ManuCluster.cluster_id
SETTINGS: Final = FP310SettingsCluster.AttributeDefs
SETTINGS_ID: Final = FP310SettingsCluster.cluster_id

(
    QuirkBuilder("Aqara", "lumi.sensor_occupy.acn1")
    .friendly_name(manufacturer="Aqara", model="Presence Multi-Sensor FP310")
    .replaces(AqaraFP310ManuCluster)
    .replaces(FP310PowerConfiguration)
    .adds(FP310SettingsCluster)
    # ------------------------------------------------------------------ presence
    .binary_sensor(
        attribute_name=MANU.presence.name,
        cluster_id=MANU_ID,
        device_class=BinarySensorDeviceClass.OCCUPANCY,
        entity_type=EntityType.STANDARD,
        reporting_config=ReportingConfig(
            min_interval=0, max_interval=900, reportable_change=1
        ),
        translation_key="presence",
        fallback_name="Presence",
    )
    .enum(
        attribute_name=MANU.sensitivity.name,
        enum_class=FP310Sensitivity,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        translation_key="presence_sensitivity",
        fallback_name="Presence sensitivity",
    )
    .number(
        attribute_name=MANU.absence_delay_timer.name,
        cluster_id=MANU_ID,
        device_class=NumberDeviceClass.DURATION,
        entity_type=EntityType.CONFIG,
        min_value=10,
        max_value=300,
        step=5,
        unit=UnitOfTime.SECONDS,
        translation_key="absence_delay_timer",
        fallback_name="Absence delay timer",
    )
    .number(
        attribute_name=SETTINGS.detection_range.name,
        cluster_id=SETTINGS_ID,
        device_class=NumberDeviceClass.DISTANCE,
        entity_type=EntityType.CONFIG,
        min_value=0,
        max_value=6,
        step=0.25,
        multiplier=0.01,
        unit=UnitOfLength.METERS,
        translation_key="detection_range",
        fallback_name="Detection range",
    )
    # ------------------------------------------------------------------------ AI
    .switch(
        attribute_name=MANU.ai_interference_source_selfidentification.name,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        translation_key="ai_interference_source_selfidentification",
        fallback_name="AI interference source self-identification",
    )
    .switch(
        attribute_name=MANU.ai_sensitivity_adaptive.name,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        translation_key="ai_sensitivity_adaptive",
        fallback_name="AI adaptive sensitivity",
    )
    # ----------------------------------------------------------- target distance
    .sensor(
        attribute_name=MANU.target_distance.name,
        cluster_id=MANU_ID,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfLength.METERS,
        divisor=100,
        suggested_display_precision=2,
        entity_type=EntityType.DIAGNOSTIC,
        initially_disabled=True,
        translation_key="target_distance",
        fallback_name="Target distance",
    )
    .write_attr_button(
        attribute_name=MANU.track_target_distance.name,
        attribute_value=1,
        cluster_id=MANU_ID,
        entity_type=EntityType.DIAGNOSTIC,
        initially_disabled=True,
        translation_key="track_target_distance",
        fallback_name="Start target distance tracking",
    )
    # --------------------------------------------------------------- maintenance
    .write_attr_button(
        attribute_name=MANU.spatial_learning.name,
        attribute_value=1,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        translation_key="spatial_learning",
        fallback_name="Start spatial learning",
    )
    .write_attr_button(
        attribute_name=MANU.restart_device.name,
        attribute_value=0,  # the device restarts when 0 (false) is written
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        translation_key="restart_device",
        fallback_name="Restart device",
    )
    # ----------------------------------------------- temperature & humidity
    .enum(
        attribute_name=MANU.temp_humidity_sampling.name,
        enum_class=FP310Sampling,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        translation_key="temp_humidity_sampling",
        fallback_name="Temp & humidity sampling",
    )
    .number(
        attribute_name=MANU.temp_humidity_sampling_period.name,
        cluster_id=MANU_ID,
        device_class=NumberDeviceClass.DURATION,
        entity_type=EntityType.CONFIG,
        min_value=0.5,
        max_value=3600,
        step=0.5,
        multiplier=0.001,
        unit=UnitOfTime.SECONDS,
        initially_disabled=True,
        translation_key="temp_humidity_sampling_period",
        fallback_name="Temp & humidity sampling period",
    )
    .number(
        attribute_name=MANU.temp_reporting_interval.name,
        cluster_id=MANU_ID,
        device_class=NumberDeviceClass.DURATION,
        entity_type=EntityType.CONFIG,
        min_value=600,
        max_value=3600,
        step=600,
        multiplier=0.001,
        unit=UnitOfTime.SECONDS,
        initially_disabled=True,
        translation_key="temp_reporting_interval",
        fallback_name="Temperature reporting interval",
    )
    .number(
        attribute_name=MANU.temp_reporting_threshold.name,
        cluster_id=MANU_ID,
        device_class=NumberDeviceClass.TEMPERATURE,
        entity_type=EntityType.CONFIG,
        min_value=0.2,
        max_value=3,
        step=0.1,
        multiplier=0.01,
        unit=UnitOfTemperature.CELSIUS,
        initially_disabled=True,
        translation_key="temp_reporting_threshold",
        fallback_name="Temperature reporting threshold",
    )
    .enum(
        attribute_name=MANU.temp_reporting_mode.name,
        enum_class=FP310ReportMode,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        initially_disabled=True,
        translation_key="temp_reporting_mode",
        fallback_name="Temperature reporting mode",
    )
    .number(
        attribute_name=MANU.humidity_reporting_interval.name,
        cluster_id=MANU_ID,
        device_class=NumberDeviceClass.DURATION,
        entity_type=EntityType.CONFIG,
        min_value=600,
        max_value=3600,
        step=600,
        multiplier=0.001,
        unit=UnitOfTime.SECONDS,
        initially_disabled=True,
        translation_key="humidity_reporting_interval",
        fallback_name="Humidity reporting interval",
    )
    .number(
        attribute_name=MANU.humidity_reporting_threshold.name,
        cluster_id=MANU_ID,
        device_class=NumberDeviceClass.HUMIDITY,
        entity_type=EntityType.CONFIG,
        min_value=2,
        max_value=15,
        step=0.5,
        multiplier=0.01,
        unit=PERCENTAGE,
        initially_disabled=True,
        translation_key="humidity_reporting_threshold",
        fallback_name="Humidity reporting threshold",
    )
    .enum(
        attribute_name=MANU.humidity_reporting_mode.name,
        enum_class=FP310ReportMode,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        initially_disabled=True,
        translation_key="humidity_reporting_mode",
        fallback_name="Humidity reporting mode",
    )
    # --------------------------------------------------------------------- light
    .enum(
        attribute_name=MANU.light_sampling.name,
        enum_class=FP310Sampling,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        translation_key="light_sampling",
        fallback_name="Light sampling",
    )
    .number(
        attribute_name=MANU.light_sampling_period.name,
        cluster_id=MANU_ID,
        device_class=NumberDeviceClass.DURATION,
        entity_type=EntityType.CONFIG,
        min_value=0.5,
        max_value=3600,
        step=0.5,
        multiplier=0.001,
        unit=UnitOfTime.SECONDS,
        initially_disabled=True,
        translation_key="light_sampling_period",
        fallback_name="Light sampling period",
    )
    .number(
        attribute_name=MANU.light_reporting_interval.name,
        cluster_id=MANU_ID,
        device_class=NumberDeviceClass.DURATION,
        entity_type=EntityType.CONFIG,
        min_value=20,
        max_value=3600,
        step=20,
        multiplier=0.001,
        unit=UnitOfTime.SECONDS,
        initially_disabled=True,
        translation_key="light_reporting_interval",
        fallback_name="Light reporting interval",
    )
    .number(
        attribute_name=MANU.light_reporting_threshold.name,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        min_value=3,
        max_value=20,
        step=0.5,
        multiplier=0.01,
        unit=PERCENTAGE,
        initially_disabled=True,
        translation_key="light_reporting_threshold",
        fallback_name="Light reporting threshold",
    )
    .enum(
        attribute_name=MANU.light_reporting_mode.name,
        enum_class=FP310ReportMode,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        initially_disabled=True,
        translation_key="light_reporting_mode",
        fallback_name="Light reporting mode",
    )
    # ----------------------------------------------------------------------- LED
    .switch(
        attribute_name=MANU.led_disabled_night.name,
        cluster_id=MANU_ID,
        entity_type=EntityType.CONFIG,
        translation_key="led_disabled_night",
        fallback_name="LED off at night",
    )
    .number(
        attribute_name=SETTINGS.led_off_start_hour.name,
        cluster_id=SETTINGS_ID,
        entity_type=EntityType.CONFIG,
        min_value=0,
        max_value=23,
        step=1,
        mode="box",
        initially_disabled=True,
        translation_key="led_off_start_hour",
        fallback_name="LED off start hour",
    )
    .number(
        attribute_name=SETTINGS.led_off_end_hour.name,
        cluster_id=SETTINGS_ID,
        entity_type=EntityType.CONFIG,
        min_value=0,
        max_value=23,
        step=1,
        mode="box",
        initially_disabled=True,
        translation_key="led_off_end_hour",
        fallback_name="LED off end hour",
    )
    .add_to_registry()
)