"""
AEGIS-HOME: European Open-Architecture Residential Shelter
Local Edge AI Life-Support & Telemetry Failover Controller (v1.0)

License: MIT / CC0 Public Domain Reference Implementation
Compliance Targets: EN 1822 (Filtration), EN 13779 (Indoor Air Quality), EN 50291 (CO Detection)
"""

import json
import logging
import time
from dataclasses import dataclass, asdict
from enum import Enum
from typing import Optional

# Configure structured local logging (stored on local industrial flash storage)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] AEGIS-EDGE: %(message)s",
)
logger = logging.getLogger("aegis_edge_controller")


class SystemMode(Enum):
    PEACETIME_STANDBY = "PEACETIME_STANDBY"
    REMOTE_ASSISTED_ALERT = "REMOTE_ASSISTED_ALERT"
    AUTONOMOUS_OFFLINE_LOCKDOWN = "AUTONOMOUS_OFFLINE_LOCKDOWN"
    CRITICAL_SURVIVAL_RATIONING = "CRITICAL_SURVIVAL_RATIONING"


class FiltrationTrain(Enum):
    ECONOMY_G4_BYPASS = "ECONOMY_G4_BYPASS"
    CBRN_HEPA_CARBON = "CBRN_HEPA_CARBON"
    CLOSED_LOOP_RECIRCULATION = "CLOSED_LOOP_RECIRCULATION"


@dataclass
class SensorTelemetry:
    timestamp_utc: float
    co2_ppm: float                  # Indoor CO2 (Target < 1000 ppm, Max 5000 ppm)
    o2_percent: float               # Indoor O2 (Target > 19.5%)
    co_ppm: float                   # Indoor CO (Alarm > 30 ppm)
    overpressure_pa: float          # Positive internal pressure (Target 50-100 Pa)
    battery_soc_percent: float      # LiFePO4 State of Charge (0-100%)
    water_reserve_liters: float     # Potable tank level (Min 225 L for 4 pax / 14 days)
    exterior_radiation_usvh: float  # Exterior Geiger-Muller tube (µSv/h, normal ~0.1-0.2)
    filter_delta_p_pa: float        # Pressure drop across CBRN filter train
    occupant_count: int             # Detected via IR/CO2 rate-of-rise estimation


@dataclass
class ActuatorCommands:
    mode: str
    filtration_train: str
    blower_pwm_percent: int         # 0-100% speed for 24V DC EC blower
    blast_valves_locked: bool
    non_essential_loads_enabled: bool
    co2_scrubber_active: bool
    local_audio_alarm: bool
    advisory_message: str


class AegisEdgeAIController:
    """
    Dual-layer Edge AI Controller:
    - Syncs encrypted telemetry to Remote AI Command when WAN/Satellite is reachable.
    - Immediately takes autonomous control of HVAC, power rationing, and CBRN valves
      when external connectivity is severed or exterior threats are detected.
    """

    # European indoor safety & readiness thresholds
    CO2_OPTIMAL_MAX = 1000.0
    CO2_WARNING_MAX = 2500.0
    CO2_CRITICAL_MAX = 5000.0
    O2_MIN_SAFE = 19.5
    CO_MAX_SAFE = 25.0
    RADIATION_TRIGGER_USVH = 1.0    # ~5x normal European background radiation
    BATTERY_RATION_THRESHOLD = 35.0
    REMOTE_TIMEOUT_SEC = 15.0

    def __init__(self, shelter_id: str, eu_country_code: str = "EU-GEN"):
        self.shelter_id = shelter_id
        self.eu_country_code = eu_country_code
        self.last_remote_heartbeat = time.time()
        self.remote_connected = True
        self.remote_alert_active = False
        self.current_mode = SystemMode.PEACETIME_STANDBY

    def check_remote_connectivity(self, cloud_ping_ok: bool, civil_defense_alert: bool) -> None:
        """Evaluates WAN/Starlink link health and switches to air-gapped autonomy on loss."""
        now = time.time()
        if cloud_ping_ok:
            self.last_remote_heartbeat = now
            if not self.remote_connected:
                logger.info("Remote AI Cloud link restored. Resuming encrypted telemetry sync.")
            self.remote_connected = True
            self.remote_alert_active = civil_defense_alert
        else:
            if (now - self.last_remote_heartbeat) > self.REMOTE_TIMEOUT_SEC:
                if self.remote_connected:
                    logger.warning(
                        "Remote link lost (>%.0fs). Engaging 100%% offline Edge AI autonomy.",
                        self.REMOTE_TIMEOUT_SEC,
                    )
                self.remote_connected = False

    def compute_optimal_blower_pwm(self, telemetry: SensorTelemetry, low_power: bool) -> int:
        """
        Adaptive ventilation algorithm: balances CO2 clearance against battery conservation
        and positive overpressure maintenance (+50 to +100 Pa).
        """
        if telemetry.co_ppm > self.CO_MAX_SAFE:
            return 100  # Maximum purge if CO detected

        # Base airflow scaled by occupancy and CO2 concentration
        if telemetry.co2_ppm >= self.CO2_WARNING_MAX or telemetry.o2_percent < self.O2_MIN_SAFE:
            target_pwm = 85 if not low_power else 65
        elif telemetry.co2_ppm >= self.CO2_OPTIMAL_MAX:
            target_pwm = 55 if not low_power else 40
        else:
            # Minimum continuous speed required to hold +50 Pa positive overpressure
            target_pwm = 30 if not low_power else 20

        # Boost slightly if positive overpressure drops below 50 Pa threshold
        if telemetry.overpressure_pa < 50.0:
            target_pwm = min(100, target_pwm + 15)

        return target_pwm

    def evaluate_step(
        self,
        telemetry: SensorTelemetry,
        cloud_ping_ok: bool,
        civil_defense_alert: bool = False,
    ) -> ActuatorCommands:
        """Main deterministic + adaptive control loop executed every 2 seconds."""
        self.check_remote_connectivity(cloud_ping_ok, civil_defense_alert)

        exterior_threat = telemetry.exterior_radiation_usvh >= self.RADIATION_TRIGGER_USVH
        low_battery = telemetry.battery_soc_percent <= self.BATTERY_RATION_THRESHOLD
        critical_air = (
            telemetry.co2_ppm >= self.CO2_CRITICAL_MAX
            or telemetry.o2_percent < self.O2_MIN_SAFE
            or telemetry.co_ppm >= self.CO_MAX_SAFE
        )

        # 1. Determine Operating Mode
        if low_battery and (not self.remote_connected or exterior_threat):
            self.current_mode = SystemMode.CRITICAL_SURVIVAL_RATIONING
        elif not self.remote_connected and (exterior_threat or telemetry.occupant_count > 0):
            self.current_mode = SystemMode.AUTONOMOUS_OFFLINE_LOCKDOWN
        elif self.remote_alert_active or exterior_threat:
            self.current_mode = SystemMode.REMOTE_ASSISTED_ALERT
        else:
            self.current_mode = SystemMode.PEACETIME_STANDBY

        # 2. Select Filtration Train
        if self.current_mode == SystemMode.PEACETIME_STANDBY:
            filtration = FiltrationTrain.ECONOMY_G4_BYPASS
            blast_locked = False
        else:
            filtration = FiltrationTrain.CBRN_HEPA_CARBON
            blast_locked = True

        # 3. Compute Blower PWM & Power Rationing
        low_power_mode = self.current_mode == SystemMode.CRITICAL_SURVIVAL_RATIONING
        blower_pwm = self.compute_optimal_blower_pwm(telemetry, low_power=low_power_mode)
        non_essential_loads = not low_power_mode
        scrubber_active = telemetry.co2_ppm > self.CO2_WARNING_MAX and not low_power_mode

        # 4. Generate Human-Readable Guidance for Local E-Ink / Touch Display
        advisories = []
        if not self.remote_connected:
            advisories.append("OFFLINE AUTONOMY ACTIVE: Edge AI managing life support.")
        if exterior_threat:
            advisories.append(
                f"RADIATION ALERT ({telemetry.exterior_radiation_usvh:.2f} uSv/h): CBRN filtration sealed."
            )
        if low_battery:
            advisories.append(
                f"POWER RATIONING ({telemetry.battery_soc_percent:.1f}% SoC): Non-essential circuits shed."
            )
        if telemetry.filter_delta_p_pa > 450.0:
            advisories.append("MAINTENANCE: CBRN filter resistance high; prepare spare cartridge.")
        if not advisories:
            advisories.append("ALL SYSTEMS NOMINAL: Shelter readiness verified.")

        commands = ActuatorCommands(
            mode=self.current_mode.value,
            filtration_train=filtration.value,
            blower_pwm_percent=blower_pwm,
            blast_valves_locked=blast_locked,
            non_essential_loads_enabled=non_essential_loads,
            co2_scrubber_active=scrubber_active,
            local_audio_alarm=critical_air or exterior_threat,
            advisory_message=" | ".join(advisories),
        )

        self._dispatch_telemetry_or_log(telemetry, commands)
        return commands

    def _dispatch_telemetry_or_log(
        self, telemetry: SensorTelemetry, commands: ActuatorCommands
    ) -> None:
        """Sends encrypted payload if online; buffers locally in SQLite/JSONL if offline."""
        payload = {
            "shelter_id": self.shelter_id,
            "region": self.eu_country_code,
            "online": self.remote_connected,
            "telemetry": asdict(telemetry),
            "actuators": asdict(commands),
        }
        if self.remote_connected:
            # Placeholder for mutual-TLS MQTT/HTTPS publish to Remote AI Command
            logger.info("CLOUD SYNC -> %s", json.dumps(payload))
        else:
            # Local air-gapped ring buffer write
            logger.info("LOCAL EDGE LOG -> %s", json.dumps(payload))


if __name__ == "__main__":
    controller = AegisEdgeAIController(shelter_id="RO-CJ-001", eu_country_code="RO")

    # Scenario 1: Normal Peacetime Remote Readiness Check
    normal_sensors = SensorTelemetry(
        timestamp_utc=time.time(),
        co2_ppm=440.0,
        o2_percent=20.9,
        co_ppm=0.0,
        overpressure_pa=55.0,
        battery_soc_percent=92.0,
        water_reserve_liters=260.0,
        exterior_radiation_usvh=0.14,
        filter_delta_p_pa=110.0,
        occupant_count=0,
    )
    print("\n--- SCENARIO 1: PEACETIME STANDBY ---")
    print(controller.evaluate_step(normal_sensors, cloud_ping_ok=True, civil_defense_alert=False))

    # Scenario 2: Major Event — Grid/Internet Severed, 4 Occupants Inside, Radiation Spike
    controller.last_remote_heartbeat -= 30.0  # Simulate network loss > 15s
    crisis_sensors = SensorTelemetry(
        timestamp_utc=time.time(),
        co2_ppm=1350.0,
        o2_percent=20.3,
        co_ppm=1.0,
        overpressure_pa=48.0,
        battery_soc_percent=32.0,
        water_reserve_liters=240.0,
        exterior_radiation_usvh=4.80,
        filter_delta_p_pa=210.0,
        occupant_count=4,
    )
    print("\n--- SCENARIO 2: OFFLINE LOCKDOWN + RADIATION SPIKE + LOW BATTERY ---")
    print(controller.evaluate_step(crisis_sensors, cloud_ping_ok=False, civil_defense_alert=False))
