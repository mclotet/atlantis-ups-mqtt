from __future__ import annotations

import subprocess

from ups_mqtt.domain.exceptions import NutUnavailable
from ups_mqtt.domain.models import BatteryMetrics, UpsReading
from ups_mqtt.ports.ups_port import IUpsPort

_BATTERY_FIELDS = (
    "battery.charge",
    "battery.charge.low",
    "battery.runtime",
    "battery.runtime.low",
    "battery.voltage",
    "battery.voltage.nominal",
)


# Upper bound for one `upsc` call (PLAT-339). upsd can accept the TCP connection
# and never answer; without a timeout the poll loop blocks forever and the
# retained UPS availability topic stays stale. The loop waits the sample rate
# *after* a poll returns, so this does not need to be below it.
DEFAULT_UPSC_TIMEOUT_S = 10.0


class NutAdapter(IUpsPort):
    def __init__(
        self,
        ups_name: str,
        ups_host: str,
        ups_port: str,
        timeout_s: float = DEFAULT_UPSC_TIMEOUT_S,
    ) -> None:
        self._target = f"{ups_name}@{ups_host}:{ups_port}"
        self._timeout_s = timeout_s

    def read(self) -> UpsReading:
        raw = self._run_upsc()
        return self._parse(raw)

    def _run_upsc(self) -> dict[str, str]:
        try:
            result = subprocess.run(
                ["upsc", self._target],
                capture_output=True,
                text=True,
                timeout=self._timeout_s,
            )
        except subprocess.TimeoutExpired as e:
            # Same path as any other upsc failure: poll_and_publish logs it and
            # returns None, so availability goes offline and the loop retries.
            raise NutUnavailable(
                f"upsc timed out after {self._timeout_s:g}s waiting for {self._target}"
            ) from e
        except Exception as e:
            raise NutUnavailable(f"upsc subprocess failed: {e}") from e

        if result.returncode != 0:
            raise NutUnavailable(
                f"upsc exited with code {result.returncode}: {result.stderr.strip()}"
            )

        data: dict[str, str] = {}
        for line in result.stdout.splitlines():
            try:
                key, value = line.split(":", 1)
                data[key.strip()] = value.strip()
            except ValueError:
                pass
        return data

    @staticmethod
    def _parse(data: dict[str, str]) -> UpsReading:
        battery: BatteryMetrics | None
        try:
            battery = BatteryMetrics(
                charge=float(data["battery.charge"]),
                charge_low=float(data["battery.charge.low"]),
                # LIMITATION: battery.runtime reports 0 s when the battery is new or
                # recently replaced and the UPS firmware has not yet produced an estimate.
                # Fix: run a runtime calibration cycle via `upsrw` or the APC management
                # interface; the firmware will report a valid value after the calibration
                # discharge/recharge completes.
                runtime=float(data["battery.runtime"]),
                runtime_low=float(data["battery.runtime.low"]),
                voltage=float(data["battery.voltage"]),
                voltage_nominal=float(data["battery.voltage.nominal"]),
            )
        except (KeyError, ValueError):
            battery = None

        return UpsReading(
            status=data.get("ups.status", ""),
            # LIMITATION: ups.load is not exposed over USB HID by the usbhid-ups driver
            # for the APC Smart-UPS 750, so this always falls back to 0.
            # Workaround A: switch to the apcsmart driver via the RJ45 serial port
            #   (requires APC RJ45-to-DB9 cable + USB-to-serial adapter).
            # Workaround B: derive load from a Shelly Pro EM50 clamp on the output
            #   circuit: load_pct = (act_power_W / 500) * 100 (rated ~500 W).
            load=_safe_float(data.get("ups.load", "0")),
            beeper_status=data.get("ups.beeper.status", ""),
            delay_shutdown=_safe_float(data.get("ups.delay.shutdown", "0")),
            battery=battery,
        )


def _safe_float(value: str) -> float:
    try:
        return float(value)
    except (ValueError, TypeError):
        return 0.0
