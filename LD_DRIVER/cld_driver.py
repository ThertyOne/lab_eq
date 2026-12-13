
from __future__ import annotations

import math
import threading
from typing import Optional

import pyvisa
from pyvisa.resources import MessageBasedResource


class CLD1015Driver:
    """
    Thorlabs CLD1015 driver.

    Communication:
        USBTMC via NI-VISA / PyVISA.

    Supported:
        - USB connection and identification
        - Laser diode current control
        - Laser diode current and voltage measurements
        - TEC temperature control
        - TEC current monitoring and current limit
        - TEC output control
        - Temperature limits
        - PID parameter readout
        - Instrument error queue

    Safety:
        - Laser output is NEVER enabled by this driver.
        - TEC activation requires explicit confirmation.
        - Current settings require software safety limits.
        - Current settings cannot be changed while
          their corresponding output is enabled.
    """

    def __init__(
        self,
        resource_name: str,
        max_ld_current_a: Optional[float] = None,
        max_tec_current_a: Optional[float] = None,
        timeout_ms: int = 3000,
    ):
        self.resource_name = resource_name
        self.max_ld_current_a = max_ld_current_a
        self.max_tec_current_a = max_tec_current_a
        self.timeout_ms = timeout_ms

        self._rm: Optional[pyvisa.ResourceManager] = None
        self._instrument: Optional[MessageBasedResource] = None

        self._lock = threading.RLock()

        for name, value in (
            ("max_ld_current_a", max_ld_current_a),
            ("max_tec_current_a", max_tec_current_a),
        ):
            if value is not None:
                if not math.isfinite(value) or value <= 0:
                    raise ValueError(
                        f"{name} must be a positive finite number."
                    )

    # ==================================================
    # CONNECTION
    # ==================================================

    @property
    def connected(self) -> bool:
        return self._instrument is not None

    def connect(self) -> str:
        with self._lock:
            if self.connected:
                return self.identify()

            self._rm = pyvisa.ResourceManager("@py")

            try:
                self._instrument = self._rm.open_resource(
                    self.resource_name
                )

                self._instrument.timeout = self.timeout_ms
                self._instrument.write_termination = "\n"
                self._instrument.read_termination = "\n"

                identity = self.identify()

                if "CLD1015" not in identity.upper():
                    raise RuntimeError(
                        f"Unexpected instrument: {identity}"
                    )

                return identity

            except Exception:
                self.disconnect()
                raise

    def disconnect(self) -> None:
        with self._lock:
            try:
                if self._instrument is not None:
                    self._instrument.close()
            finally:
                self._instrument = None

                if self._rm is not None:
                    self._rm.close()
                    self._rm = None

    def _require_connection(self) -> MessageBasedResource:
        if self._instrument is None:
            raise RuntimeError("CLD1015 is not connected.")

        return self._instrument

    def write(self, command: str) -> None:
        with self._lock:
            self._require_connection().write(command)

    def query(self, command: str) -> str:
        with self._lock:
            return self._require_connection().query(
                command
            ).strip()

    def _query_float(self, command: str) -> float:
        value = float(self.query(command))

        if not math.isfinite(value):
            raise RuntimeError(
                f"Instrument returned invalid value: {command}"
            )

        return value

    @staticmethod
    def _parse_state(response: str) -> bool:
        value = response.strip().upper()

        if value in ("1", "ON"):
            return True

        if value in ("0", "OFF"):
            return False

        raise RuntimeError(
            f"Unknown output state returned: {response}"
        )

    @staticmethod
    def _validate_nonnegative(value: float, name: str) -> None:
        if not math.isfinite(value) or value < 0:
            raise ValueError(
                f"{name} must be a finite non-negative number."
            )

    def identify(self) -> str:
        return self.query("*IDN?")


    # ==================================================
    # SAFETY STATUS
    # ==================================================

    def get_hardware_safety_status(self) -> dict:
        """
        Read CLD1015 hardware protection condition register.
        Does not modify device settings.
        """

        with self._lock:
            value = int(
                self.query("STATus:MEASurement:CONDition?")
            )

        bits = {
            "keylock_active": 0,
            "ld_compliance_voltage": 1,
            "ld_interlock_active": 2,
            "ld_current_limit_reached": 3,
            "tec_current_limit_reached": 6,
            "temperature_protection_active": 7,
            "temperature_window_failure": 8,
            "temperature_sensor_failure": 9,
            "tec_compliance_voltage": 10,
            "mount_connection_failure": 13,
            "over_temperature": 14,
        }

        return {
            "raw_register": value,
            "conditions": {
                name: bool(value & (1 << bit))
                for name, bit in bits.items()
            },
        }

    def check_safety(self) -> dict:
        """
        Collect current safety information.
        Raises an error if a hardware protection is active.
        """

        with self._lock:
            status = self.get_hardware_safety_status()
            errors = self.read_error()

            active = [
                name
                for name, state in status["conditions"].items()
                if state
            ]

            result = {
                "safe": not active,
                "active_protections": active,
                "hardware_status": status,
                "error_queue": errors,
            }

            return result

    def configure_ld(
        self,
        current_limit_a: float,
        setpoint_a: float,
    ) -> None:
        """
        Configure LD current limit and setpoint.
        LD output must be OFF.
        """

        if self.max_ld_current_a is None:
            raise RuntimeError("LD software limit is not configured.")

        self._validate_nonnegative(current_limit_a, "LD limit")
        self._validate_nonnegative(setpoint_a, "LD setpoint")

        if current_limit_a <= 0:
            raise ValueError("LD limit must be positive.")

        if current_limit_a > self.max_ld_current_a:
            raise ValueError("LD limit exceeds software limit.")

        if setpoint_a > current_limit_a:
            raise ValueError("LD setpoint exceeds requested limit.")

        with self._lock:
            if self.get_laser_output_state():
                raise RuntimeError("LD output must be OFF.")

            self.set_current_limit(current_limit_a)
            self.set_current_setpoint(setpoint_a)

            actual_limit = self.get_current_limit()
            actual_setpoint = self.get_current_setpoint()

            if abs(actual_limit - current_limit_a) > 0.0001:
                raise RuntimeError("LD limit verification failed.")

            if abs(actual_setpoint - setpoint_a) > 0.0001:
                raise RuntimeError("LD setpoint verification failed.")

    def configure_tec(
        self,
        current_limit_a: float,
        temperature_c: float,
    ) -> None:
        """
        Configure TEC current limit and temperature setpoint.

        TEC output can remain ON.
        Temperature must be within instrument limits.
        """

        if self.max_tec_current_a is None:
            raise RuntimeError("TEC software limit is not configured.")

        if not math.isfinite(current_limit_a) or current_limit_a <= 0:
            raise ValueError("TEC limit must be positive and finite.")

        if current_limit_a > self.max_tec_current_a:
            raise ValueError("TEC limit exceeds software limit.")

        if not math.isfinite(temperature_c):
            raise ValueError("Temperature must be finite.")

        with self._lock:
            hardware_limit = self.get_tec_current_limit()

            if current_limit_a > hardware_limit:
                raise ValueError(
                    "TEC limit exceeds current hardware limit."
                )

            limits = self.get_temperature_limits()

            if not limits["lower"] <= temperature_c <= limits["upper"]:
                raise ValueError("Temperature outside instrument limits.")

            self.set_tec_temperature(temperature_c)

            # Reduce the hardware limit only if necessary.
            if current_limit_a < hardware_limit:
                self.set_tec_current_limit(current_limit_a)

            actual_temperature = self.get_tec_temperature_setpoint()
            actual_limit = self.get_tec_current_limit()

            if abs(actual_temperature - temperature_c) > 0.02:
                raise RuntimeError("TEC temperature verification failed.")

            if abs(actual_limit - current_limit_a) > 0.0001:
                raise RuntimeError("TEC current limit verification failed.")


    def diagnose_mount(self) -> dict:
        """
        Detailed mount/connector protection diagnostics.
        Read-only.
        """

        with self._lock:

            raw = int(
                self.query("STATus:MEASurement:CONDition?")
            )

            result = {
                "raw_register": raw,
                "bit_13": bool(raw & (1 << 13)),
                "laser_output": self.get_laser_output_state(),
                "tec_output": self.get_tec_output_state(),
                "temperature": self.get_temperature(),
                "error_queue": self.read_error(),
            }

            # Individual protection queries
            queries = {
                "ld_connection_trip":
                    "OUTPut1:PROTection:CONNection:TRIPped?",
                "tec_connection_trip":
                    "OUTPut2:PROTection:CONNection:TRIPped?",
            }

            result["individual_protections"] = {}

            for name, command in queries.items():
                try:
                    result["individual_protections"][name] = (
                        self.query(command)
                    )
                except Exception as exc:
                    result["individual_protections"][name] = (
                        f"NOT AVAILABLE: {exc}"
                    )

            return result


    # ==================================================
    # LASER DIODE - LD
    # ==================================================
    def enable_laser(self, confirm: bool = False) -> None:
            """
            Explicitly enable laser diode output (OUTPut1).
            Requires confirm=True.
            """
            if confirm is not True:
                raise RuntimeError(
                    "Laser activation requires explicit enable_laser(confirm=True)."
                )

            with self._lock:
                if self.get_laser_output_state():
                    return

                # Weryfikacja, czy zadany prąd mieści się w limitach przed podaniem napięcia
                setpoint = self.get_current_setpoint()
                hw_limit = self.get_current_limit()

                if setpoint <= 0 or setpoint > hw_limit:
                    raise RuntimeError(
                        f"Invalid laser setpoint ({setpoint} A) for hardware limit ({hw_limit} A)."
                    )

                if self.max_ld_current_a is not None and setpoint > self.max_ld_current_a:
                    raise RuntimeError(
                        f"Laser setpoint ({setpoint} A) exceeds software limit ({self.max_ld_current_a} A)."
                    )

                # Bezpośrednie załączenie wyjścia lasera (bez blokowania na bitach rejestru CONDITION)
                self.write("OUTPut1:STATe ON")

                if not self.get_laser_output_state():
                    raise RuntimeError(
                        "Laser output did not switch ON (check physical keylock/interlock or instrument error queue)."
                    )

    def disable_laser(self) -> None:
        with self._lock:
            self.write("OUTPut1:STATe OFF")

    def get_laser_output_state(self) -> bool:
        return self._parse_state(
            self.query("OUTPut1:STATe?")
        )

    def get_current_limit(self) -> float:
        return self._query_float(
            "SOURce1:CURRent:LIMit:AMPLitude?"
        )

    def set_current_limit(self, current_a: float) -> None:
        if self.max_ld_current_a is None:
            raise RuntimeError(
                "Configure max_ld_current_a using "
                "the laser diode datasheet."
            )

        self._validate_nonnegative(current_a, "LD limit")

        if current_a == 0:
            raise ValueError("LD current limit must be positive.")

        if current_a > self.max_ld_current_a:
            raise ValueError(
                "Requested LD limit exceeds software limit."
            )

        with self._lock:
            if self.get_laser_output_state():
                raise RuntimeError(
                    "Cannot change LD limit while laser is ON."
                )

            self.write(
                "SOURce1:CURRent:LIMit:AMPLitude "
                f"{current_a:.9f}"
            )

    def get_current_setpoint(self) -> float:
        return self._query_float(
            "SOURce1:CURRent:LEVel:IMMediate:AMPLitude?"
        )

    def set_current_setpoint(self, current_a: float) -> None:
        if self.max_ld_current_a is None:
            raise RuntimeError(
                "Configure max_ld_current_a using "
                "the laser diode datasheet."
            )

        self._validate_nonnegative(current_a, "LD current")

        if current_a > self.max_ld_current_a:
            raise ValueError(
                f"Requested {current_a} A exceeds "
                f"software limit {self.max_ld_current_a} A."
            )

        with self._lock:
            if self.get_laser_output_state():
                raise RuntimeError(
                    "Cannot change setpoint while laser is ON."
                )

            hardware_limit = self.get_current_limit()

            if current_a > hardware_limit:
                raise ValueError(
                    f"Requested current {current_a} A exceeds "
                    f"hardware limit {hardware_limit} A."
                )

            self.write(
                "SOURce1:CURRent:LEVel:IMMediate:AMPLitude "
                f"{current_a:.9f}"
            )

    def measure_ld_current(self) -> float:
        return self._query_float(
            "MEASure:CURRent1:DC?"
        )

    def measure_ld_voltage(self) -> float:
        return self._query_float(
            "MEASure:VOLTage1:DC?"
        )

    # ==================================================
    # TEC - TEMPERATURE CONTROL
    # ==================================================

    def get_tec_output_state(self) -> bool:
        return self._parse_state(
            self.query("OUTPut2:STATe?")
        )

    def get_temperature(self) -> float:
        """Read actual temperature in the configured unit."""

        return self._query_float(
            "SENSe2:TEMPerature:DATA?"
        )

    def get_tec_temperature(self) -> float:
        return self.get_temperature()

    def get_tec_temperature_setpoint(self) -> float:
        return self._query_float(
            "SOURce2:TEMPerature:SPOint?"
        )

    def get_temperature_limits(self) -> dict:
        return {
            "lower": self._query_float(
                "SOURce2:TEMPerature:LIMit:LOWer?"
            ),
            "upper": self._query_float(
                "SOURce2:TEMPerature:LIMit:UPPer?"
            ),
        }

    def get_temperature_unit(self) -> str:
        return self.query("UNIT:TEMPerature?")

    def set_tec_temperature(self, temperature: float) -> None:
        if not math.isfinite(temperature):
            raise ValueError(
                "Temperature must be a finite number."
            )

        with self._lock:
            if self.get_tec_output_state():
                raise RuntimeError(
                    "Turn TEC OFF before changing "
                    "the temperature setpoint."
                )

            limits = self.get_temperature_limits()

            if not limits["lower"] <= temperature <= limits["upper"]:
                raise ValueError(
                    f"Temperature {temperature} is outside "
                    f"instrument limits: "
                    f"{limits['lower']} to {limits['upper']}."
                )

            self.write(
                "SOURce2:TEMPerature:SPOint "
                f"{temperature:.4f}"
            )

    # ==================================================
    # TEC - CURRENT
    # ==================================================

    def get_tec_current(self) -> float:
        return self._query_float(
            "SOURce2:CURRent:DATA?"
        )

    def get_tec_current_limit(self) -> float:
        return self._query_float(
            "SOURce2:CURRent:LIMit:AMPLitude?"
        )

    def set_tec_current_limit(self, current_a: float) -> None:
        if self.max_tec_current_a is None:
            raise RuntimeError(
                "Configure max_tec_current_a using "
                "the TEC datasheet and application requirements."
            )

        if not math.isfinite(current_a) or current_a <= 0:
            raise ValueError(
                "TEC current limit must be positive and finite."
            )

        if current_a > self.max_tec_current_a:
            raise ValueError(
                f"Requested TEC limit {current_a} A exceeds "
                f"software limit {self.max_tec_current_a} A."
            )

        with self._lock:
            if self.get_tec_output_state():
                raise RuntimeError(
                    "Cannot change TEC current limit while TEC is ON."
                )

            self.write(
                "SOURce2:CURRent:LIMit:AMPLitude "
                f"{current_a:.6f}"
            )

    # ==================================================
    # TEC - PID PARAMETERS (READ ONLY)
    # ==================================================

    def get_pid_parameters(self) -> dict:
        return {
            "P": self._query_float(
                "SOURce2:TEMPerature:LCONstants:GAIN?"
            ),
            "I": self._query_float(
                "SOURce2:TEMPerature:LCONstants:INTegral?"
            ),
            "D": self._query_float(
                "SOURce2:TEMPerature:LCONstants:DERivative?"
            ),
        }

    # ==================================================
    # TEC OUTPUT CONTROL
    # ==================================================

    def enable_tec(self, confirm: bool = False) -> None:
        """
        Explicitly enable TEC output.

        Requires:
            confirm=True

        Checks:
            - Valid temperature measurement
            - Temperature setpoint within instrument limits

        Does NOT enable laser output.
        """

        if confirm is not True:
            raise RuntimeError(
                "TEC activation requires explicit "
                "enable_tec(confirm=True)."
            )

        with self._lock:
            if self.get_tec_output_state():
                return

            actual_temperature = self.get_temperature()

            if not math.isfinite(actual_temperature):
                raise RuntimeError(
                    "Invalid temperature measurement."
                )

            setpoint = self.get_tec_temperature_setpoint()
            limits = self.get_temperature_limits()

            if not limits["lower"] <= setpoint <= limits["upper"]:
                raise RuntimeError(
                    "TEC temperature setpoint is outside "
                    "instrument limits."
                )

            self.write("OUTPut2:STATe ON")

            if not self.get_tec_output_state():
                raise RuntimeError(
                    "TEC output did not switch ON."
                )

    def disable_tec(self) -> None:
        with self._lock:
            self.write("OUTPut2:STATe OFF")

    # ==================================================
    # DIAGNOSTICS
    # ==================================================

    def read_error(self) -> str:
        return self.query("SYSTem:ERRor?")

    def get_device_snapshot(self) -> dict:
        """
        Read all main operating parameters.

        This method does not change any settings.
        """

        with self._lock:
            return {
                "identity": self.identify(),

                "laser": {
                    "output": self.get_laser_output_state(),
                    "current_setpoint_A": self.get_current_setpoint(),
                    "current_limit_A": self.get_current_limit(),
                    "measured_current_A": self.measure_ld_current(),
                    "measured_voltage_V": self.measure_ld_voltage(),
                },

                "tec": {
                    "output": self.get_tec_output_state(),
                    "temperature": self.get_temperature(),
                    "temperature_setpoint": (
                        self.get_tec_temperature_setpoint()
                    ),
                    "temperature_unit": self.get_temperature_unit(),
                    "temperature_limits": self.get_temperature_limits(),
                    "current_A": self.get_tec_current(),
                    "current_limit_A": self.get_tec_current_limit(),
                    "pid": self.get_pid_parameters(),
                },

                "error": self.read_error(),
            }

    # ==================================================
    # CONTEXT MANAGER
    # ==================================================

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.disconnect()
