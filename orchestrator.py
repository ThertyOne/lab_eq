"""orchestrator.py — Silnik pomiarowy (Backend) dla Laser Lab Orchestrator.

Obsługuje:
- Wspólny takt pomiarowy (globalny interwał lub sweep prądowy lasera),
- Niezależne interwały czasowe dla każdego przyrządu z osobna,
- Kolejność wykonywania pomiarów zdefiniowaną w GUI (detector_order) w trybie szeregowym i równoległym,
- Automatyczne wymuszanie pełnego widma RF, gdy zaznaczony jest eksport pliku widma,
- Odporność na brak połączenia z zaznaczonym urządzeniem (nigdy nie przerywa pracy),
- Zapis zsynchronizowanych wierszy do summary.csv oraz plików widm.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import csv
import datetime as dt
import math
import random
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    from RF_DRIVER.fsv3000 import FSV3000
except ImportError:
    FSV3000 = None

try:
    from OSA_DRIVER.osa_aq637x import AQ637x, OsaCancelled
except ImportError:
    AQ637x = None

    class OsaCancelled(Exception):  # zaślepka, gdy brak sterownika OSA
        pass

try:
    from LD_DRIVER.cld_driver import CLD1015Driver
    from LD_DRIVER.visa_scan import find_cld1015_resource
except ImportError:
    try:
        from LD_DRIVER.cld_driver import CLD1015Driver
        from LD_DRIVER.visa_scan import find_cld1015_resource
    except ImportError:
        CLD1015Driver = None
        find_cld1015_resource = None


@dataclass
class StepResult:
    step: int
    timestamp: str
    elapsed_s: float = 0.0
    # Laser
    ld_i_set_ma: float | None = None
    ld_i_act_ma: float | None = None
    ld_temp_c: float | None = None
    # RF
    rf_frep_hz: float | None = None
    rf_peak_dbm: float | None = None
    rf_freq_mhz: list[float] = field(default_factory=list)
    rf_level_dbm: list[float] = field(default_factory=list)
    rf_trace_file: str = ""
    # OSA
    osa_peak_nm: float | None = None
    osa_peak_dbm: float | None = None
    osa_fwhm_nm: float | None = None
    osa_smsr_db: float | None = None
    osa_wl_nm: list[float] = field(default_factory=list)
    osa_level_dbm: list[float] = field(default_factory=list)
    osa_trace_file: str = ""
    # Lock-in (WIP)
    lockin_x_v: float | None = None
    lockin_y_v: float | None = None


class MeasurementOrchestrator:
    def __init__(
        self,
        on_log: Callable[[str], None],
        on_progress: Callable[[float], None],
        on_step_data: Callable[[StepResult], None],
        on_status_change: Callable[[dict[str, bool]], None],
    ) -> None:
        self.on_log = on_log
        self.on_progress = on_progress
        self.on_step_data = on_step_data
        self.on_status_change = on_status_change

        self._cancel_event = threading.Event()
        self._is_running = False

    @property
    def is_running(self) -> bool:
        return self._is_running

    def stop(self) -> None:
        if self._is_running:
            self._cancel_event.set()
            self.on_log("[STOP] Wysłano żądanie zatrzymania pomiaru...")

    def _resolve_laser_resource(self, raw_res: str) -> str:
        res = (raw_res or "").strip()
        if (not res or res.upper() == "AUTO") and find_cld1015_resource is not None:
            return find_cld1015_resource(verbose=False)
        return res

    # -----------------------------------------------------------------------
    # 1. Test połączeń (bezpieczny przy braku kabla)
    # -----------------------------------------------------------------------
    def check_connections(self, cfg: dict[str, Any]) -> dict[str, bool]:
        status = {"laser": False, "rf": False, "osa": False, "lockin": False}

        if cfg["laser"]["enabled"] and CLD1015Driver is not None:
            try:
                res_name = self._resolve_laser_resource(cfg["laser"]["visa_resource"])
                max_a = float(cfg["laser"].get("max_ld_ma", 100.0)) / 1000.0
                with CLD1015Driver(res_name, max_ld_current_a=max_a, max_tec_current_a=2.0) as ld:
                    idn = ld.identify()
                    safety = ld.check_safety()
                    status["laser"] = True
                    self.on_log(f"[OK] Laser połączony ({res_name}): {idn} | Safe={safety['safe']}")
                    if not safety["safe"]:
                        self.on_log(f"[WARN] Aktywne zabezpieczenia CLD1015: {safety['active_protections']}")
            except Exception as exc:
                self.on_log(f"[WARN] Brak połączenia z CLD1015: {exc}")

        if cfg["rf"]["enabled"] and FSV3000 is not None:
            try:
                with FSV3000.from_ip(cfg["rf"]["ip"], cfg["rf"]["protocol"], visa_backend="@py") as fsv:
                    idn = fsv.query("*IDN?")
                    status["rf"] = True
                    self.on_log(f"[OK] RF połączony: {idn}")
            except Exception as exc:
                self.on_log(f"[WARN] Brak połączenia z RF ({cfg['rf']['ip']}): {exc}")

        if cfg["osa"]["enabled"] and AQ637x is not None:
            try:
                with AQ637x(cfg["osa"]["host"], cfg["osa"]["port"], timeout_s=3.0) as osa:
                    status["osa"] = True
                    self.on_log(f"[OK] OSA połączony: {osa.idn}")
            except Exception as exc:
                self.on_log(f"[WARN] Brak połączenia z OSA ({cfg['osa']['host']}): {exc}")

        self.on_status_change(status)
        return status

    # -----------------------------------------------------------------------
    # 2. Uruchomienie scenariusza
    # -----------------------------------------------------------------------
    async def run_scenario(self, cfg: dict[str, Any], simulate: bool = False) -> None:
        if self._is_running:
            return
        self._is_running = True
        self._cancel_event.clear()

        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, self._execute_blocking, cfg, simulate)
        finally:
            self._is_running = False

    def _execute_blocking(self, cfg: dict[str, Any], simulate: bool) -> None:
        e_cfg = cfg["export"]
        sched = cfg["schedule"]

        series_dir = Path(e_cfg["output_dir"]) / e_cfg["series_name"]
        series_dir.mkdir(parents=True, exist_ok=True)
        summary_path = series_dir / "summary.csv"

        if e_cfg["csv"].get("rf_trace_file"):
            (series_dir / "rf_traces").mkdir(exist_ok=True)
        if e_cfg["csv"].get("osa_trace_file"):
            (series_dir / "osa_traces").mkdir(exist_ok=True)

        ld_dev, fsv_dev, osa_dev = (None, None, None)
        if not simulate:
            ld_dev, fsv_dev, osa_dev = self._open_instruments(cfg)

        try:
            self._init_summary_csv(summary_path, e_cfg["csv"])
            self.on_log(f"[START] Zapis serii do: {summary_path}")

            if sched["timing_mode"] == "per_device":
                self._run_per_device_loop(cfg, ld_dev, fsv_dev, osa_dev, series_dir, summary_path, simulate)
            else:
                self._run_global_loop(cfg, ld_dev, fsv_dev, osa_dev, series_dir, summary_path, simulate)

            self.on_log(f"[DONE] Zakończono pomiar. Dane zapisane w {summary_path}")

        finally:
            if ld_dev is not None:
                try:
                    if cfg["laser"]["mode"] == "sweep" and cfg["laser"].get("auto_enable_ld", False):
                        ld_dev.disable_laser()
                        self.on_log("[SAFETY] Wyjście lasera wyłączone po zakończeniu sweepu.")
                except Exception:
                    pass
                try:
                    ld_dev.disconnect()
                except Exception:
                    pass
            for dev in (fsv_dev, osa_dev):
                if dev is not None:
                    try:
                        dev.close()
                    except Exception:
                        pass

    # -----------------------------------------------------------------------
    # 2A. Tryb A: Wspólny takt (Globalny interwał lub Sweep prądowy)
    # -----------------------------------------------------------------------
    def _run_global_loop(
        self,
        cfg: dict[str, Any],
        ld_dev,
        fsv_dev,
        osa_dev,
        series_dir: Path,
        summary_path: Path,
        simulate: bool,
    ) -> None:
        l_cfg = cfg["laser"]
        sched = cfg["schedule"]
        e_cfg = cfg["export"]

        if l_cfg["enabled"] and l_cfg["mode"] == "sweep":
            currents = []
            cur = float(l_cfg["i_start_ma"])
            step_ma = max(0.05, float(l_cfg["i_step_ma"]))
            while cur <= float(l_cfg["i_stop_ma"]) + 1e-9:
                currents.append(round(cur, 3))
                cur += step_ma
            steps = list(enumerate(currents, start=1))
            has_limit = True
        else:
            n_samp = int(sched["n_samples"])
            total = n_samp if n_samp > 0 else 10_000_000
            steps = [(i + 1, float(l_cfg["i_const_ma"])) for i in range(total)]
            has_limit = n_samp > 0

        t0 = time.monotonic()
        for idx, target_ma in steps:
            if self._cancel_event.is_set():
                self.on_log("[STOP] Scenariusz przerwany przez użytkownika.")
                break

            t_step_start = time.monotonic()
            res = StepResult(
                step=idx,
                timestamp=dt.datetime.now().isoformat(timespec="milliseconds"),
                elapsed_s=round(t_step_start - t0, 3),
            )

            if l_cfg["enabled"]:
                self._step_laser(res, target_ma, l_cfg, ld_dev, simulate)

            # Respektuje kolejność ustaloną strzałkami na schemacie
            order = cfg.get("detector_order", ["rf", "osa", "lockin"])
            enabled_list = [d for d in order if cfg[d]["enabled"]]
            self._run_selected_detectors(res, cfg, enabled_list, fsv_dev, osa_dev, series_dir, simulate)

            self._append_summary_row(summary_path, e_cfg["csv"], res)
            self.on_step_data(res)
            if has_limit:
                self.on_progress(idx / len(steps))
            self._log_step_summary(idx, len(steps) if has_limit else None, res)

            # Czekamy na globalny interwał Δt (działa i przy stałym prądzie, i przy sweepie)
            if not self._cancel_event.is_set():
                elapsed = time.monotonic() - t_step_start
                sleep_left = max(0.0, float(sched["global_interval_s"]) - elapsed)
                if sleep_left > 0:
                    self._cancel_event.wait(timeout=sleep_left)
                    
    # -----------------------------------------------------------------------
    # 2B. Tryb B: Niezależny interwał Δt dla każdego przyrządu z osobna
    # -----------------------------------------------------------------------
    def _run_per_device_loop(
        self,
        cfg: dict[str, Any],
        ld_dev,
        fsv_dev,
        osa_dev,
        series_dir: Path,
        summary_path: Path,
        simulate: bool,
    ) -> None:
        sched = cfg["schedule"]
        e_cfg = cfg["export"]
        duration_s = float(sched["total_duration_s"])  # 0 = bez limitu (do STOP)

        intervals = {
            "laser": max(0.05, float(cfg["laser"]["interval_s"])),
            "rf": max(0.05, float(cfg["rf"]["interval_s"])),
            "osa": max(0.05, float(cfg["osa"]["interval_s"])),
            "lockin": max(0.05, float(cfg["lockin"]["interval_s"])),
        }
        next_due = {k: 0.0 for k in intervals}

        t0 = time.monotonic()
        step_idx = 0

        while not self._cancel_event.is_set():
            now_rel = time.monotonic() - t0
            if duration_s > 0 and now_rel >= duration_s:
                break

            order = cfg.get("detector_order", ["rf", "osa", "lockin"])
            due_devices = [
                dev for dev in (["laser"] + order)
                if cfg[dev]["enabled"] and now_rel >= next_due[dev]
            ]

            if due_devices:
                step_idx += 1
                res = StepResult(
                    step=step_idx,
                    timestamp=dt.datetime.now().isoformat(timespec="milliseconds"),
                    elapsed_s=round(now_rel, 3),
                )

                for dev in due_devices:
                    next_due[dev] = now_rel + intervals[dev]

                if "laser" in due_devices:
                    self._step_laser(res, float(cfg["laser"]["i_const_ma"]), cfg["laser"], ld_dev, simulate)

                detectors_due = [d for d in due_devices if d in order]
                if detectors_due:
                    self._run_selected_detectors(res, cfg, detectors_due, fsv_dev, osa_dev, series_dir, simulate)

                self._append_summary_row(summary_path, e_cfg["csv"], res)
                self.on_step_data(res)
                self._log_step_summary(step_idx, None, res)

            if duration_s > 0:
                self.on_progress(min(1.0, (time.monotonic() - t0) / duration_s))

            self._cancel_event.wait(timeout=0.05)

    # -----------------------------------------------------------------------
    # 3. Otwarcie i bezpieczne odpytywanie urządzeń
    # -----------------------------------------------------------------------
    def _open_instruments(self, cfg: dict[str, Any]):
        ld_dev = None
        fsv_dev = None
        osa_dev = None

        if cfg["laser"]["enabled"] and CLD1015Driver is not None:
            try:
                l = cfg["laser"]
                res_name = self._resolve_laser_resource(l["visa_resource"])
                max_ld_a = float(l.get("max_ld_ma", 100.0)) / 1000.0
                ld_dev = CLD1015Driver(res_name, max_ld_current_a=max_ld_a, max_tec_current_a=2.0)
                ld_dev.connect()
                if l.get("auto_enable_ld", False):
                    if ld_dev.get_laser_output_state():
                        ld_dev.disable_laser()
                    ld_dev.set_current_limit(max_ld_a)
                    if l["mode"] == "constant":
                        ld_dev.set_current_setpoint(float(l["i_const_ma"]) / 1000.0)
                        ld_dev.enable_laser(confirm=True)
                self.on_log("[HW] CLD1015 połączony.")
            except Exception as exc:
                self.on_log(f"[WARN] Pomijam CLD1015 (brak połączenia): {exc}")
                ld_dev = None

        if cfg["rf"]["enabled"] and FSV3000 is not None:
            try:
                fsv_dev = FSV3000.from_ip(cfg["rf"]["ip"], cfg["rf"]["protocol"], visa_backend="@py")
                fsv_dev.connect()
                r = cfg["rf"]
                fsv_dev.set_center_span(r["center_mhz"] * 1e6, r["span_mhz"] * 1e6)
                fsv_dev.set_rbw(r["rbw_khz"] * 1e3)
                fsv_dev.set_sweep_points(int(r["points"]))
                fsv_dev.write("CALC:MARK1:STAT ON")
                self.on_log("[HW] FSV3007 połączony.")
            except Exception as exc:
                self.on_log(f"[WARN] Pomijam FSV3007 (brak połączenia): {exc}")
                fsv_dev = None

        if cfg["osa"]["enabled"] and AQ637x is not None:
            try:
                osa_dev = AQ637x(cfg["osa"]["host"], int(cfg["osa"]["port"]))
                osa_dev.connect()
                o = cfg["osa"]
                osa_dev.set_center_span(o["center_nm"], o["span_nm"])
                osa_dev.set_resolution(o["res_nm"])
                osa_dev.set_sensitivity(o["sens"])
                osa_dev.set_sweep_points(None if o["points"] == 0 else int(o["points"]))
                osa_dev.set_averaging(int(o["avg"]))
                self.on_log("[HW] OSA AQ637x połączony.")
            except Exception as exc:
                self.on_log(f"[WARN] Pomijam OSA AQ637x: {exc}")
                if osa_dev is not None:        # zwolnienie sesji, gdy konfiguracja się nie powiodła
                    try:
                        osa_dev.close()
                    except Exception:
                        pass
                osa_dev = None

        return ld_dev, fsv_dev, osa_dev

    def _step_laser(self, res: StepResult, target_ma: float, l_cfg: dict[str, Any], ld_dev, simulate: bool) -> None:
        res.ld_i_set_ma = target_ma
        if simulate or ld_dev is None:
            res.ld_i_act_ma = round(target_ma + random.uniform(-0.05, 0.05), 3)
            res.ld_temp_c = round(float(l_cfg["temp_set_c"]) + random.uniform(-0.02, 0.02), 3)
            return

        try:
            if l_cfg["mode"] == "sweep" and l_cfg.get("auto_enable_ld", False):
                if ld_dev.get_laser_output_state():
                    ld_dev.disable_laser()
                ld_dev.set_current_setpoint(target_ma / 1000.0)
                ld_dev.enable_laser(confirm=True)
                settle = float(l_cfg.get("settle_s", 0.5))
                if settle > 0:
                    self._cancel_event.wait(timeout=settle)

            res.ld_i_set_ma = round(ld_dev.get_current_setpoint() * 1000.0, 4)
            res.ld_i_act_ma = round(ld_dev.measure_ld_current() * 1000.0, 4)
            res.ld_temp_c = round(ld_dev.get_temperature(), 4)
        except Exception as exc:
            self.on_log(f"[WARN] Błąd odczytu CLD1015 w kroku {res.step}: {exc}")

    def _run_selected_detectors(
        self,
        res: StepResult,
        cfg: dict[str, Any],
        detectors: list[str],
        fsv_dev,
        osa_dev,
        series_dir: Path,
        simulate: bool,
    ) -> None:
        tasks = []
        for det in detectors:
            if det == "rf":
                tasks.append(lambda: self._acquire_rf(res, cfg, fsv_dev, series_dir, simulate))
            elif det == "osa":
                tasks.append(lambda: self._acquire_osa(res, cfg, osa_dev, series_dir, simulate))
            elif det == "lockin":
                tasks.append(lambda: self._acquire_lockin(res, cfg, simulate))

        if not tasks:
            return

        if cfg["execution_mode"] == "parallel" and len(tasks) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
                for fut in concurrent.futures.as_completed([pool.submit(fn) for fn in tasks]):
                    fut.result()
        else:
            for fn in tasks:
                fn()

    def _acquire_rf(self, res: StepResult, cfg: dict[str, Any], fsv_dev, series_dir: Path, simulate: bool) -> None:
        r_cfg = cfg["rf"]
        need_full_trace = r_cfg["acq_mode"] == "full_trace" or cfg["export"]["csv"].get("rf_trace_file", False)

        if simulate or fsv_dev is None:
            if not simulate and fsv_dev is None:
                return  # Urządzenie odłączone -> pomijamy bez błędu
            time.sleep(0.1)
            f_mhz = round(r_cfg["center_mhz"] + random.uniform(-0.0006, 0.0006), 6)
            res.rf_frep_hz = round(f_mhz * 1e6, 2)
            res.rf_peak_dbm = round(-58.5 + random.uniform(-0.3, 0.3), 2)
            if need_full_trace:
                res.rf_freq_mhz = [
                    round(r_cfg["center_mhz"] - r_cfg["span_mhz"] / 2 + k * (r_cfg["span_mhz"] / 100), 4)
                    for k in range(101)
                ]
                res.rf_level_dbm = [
                    round(
                        -85
                        + 30 * math.exp(-((x - f_mhz) ** 2) / (2 * (r_cfg["span_mhz"] / 12) ** 2))
                        + random.uniform(-0.8, 0.8),
                        2,
                    )
                    for x in res.rf_freq_mhz
                ]
        else:
            try:
                if not need_full_trace:
                    f_hz, p_dbm = fsv_dev.fast_peak()
                    res.rf_frep_hz = f_hz
                    res.rf_peak_dbm = p_dbm
                else:
                    tr = fsv_dev.sweep()
                    f_hz, p_dbm = tr.peak()
                    res.rf_frep_hz = f_hz
                    res.rf_peak_dbm = p_dbm
                    res.rf_freq_mhz = (tr.freq_hz / 1e6).tolist()
                    res.rf_level_dbm = tr.level.tolist()
            except Exception as exc:
                self.on_log(f"[WARN] Błąd odczytu FSV3007 w kroku {res.step}: {exc}")
                return

        if cfg["export"]["csv"].get("rf_trace_file") and res.rf_freq_mhz:
            rel_path = f"rf_traces/rf_step_{res.step:04d}.csv"
            with (series_dir / rel_path).open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["freq_mhz", "level_dbm"])
                w.writerows(zip(res.rf_freq_mhz, res.rf_level_dbm))
            res.rf_trace_file = rel_path

    def _acquire_osa(self, res: StepResult, cfg: dict[str, Any], osa_dev, series_dir: Path, simulate: bool) -> None:
        o_cfg = cfg["osa"]
        if simulate or osa_dev is None:
            if not simulate and osa_dev is None:
                return  # Urządzenie odłączone -> pomijamy bez błędu
            time.sleep(0.15)
            wl0 = round(o_cfg["center_nm"] + random.uniform(-0.02, 0.02), 3)
            res.osa_peak_nm = wl0
            res.osa_peak_dbm = round(-14.2 + random.uniform(-0.2, 0.2), 2)
            res.osa_fwhm_nm = round(0.45 + random.uniform(-0.01, 0.01), 3)
            res.osa_smsr_db = round(42.5 + random.uniform(-0.5, 0.5), 1)
            res.osa_wl_nm = [
                round(o_cfg["center_nm"] - o_cfg["span_nm"] / 2 + k * (o_cfg["span_nm"] / 100), 3)
                for k in range(101)
            ]
            res.osa_level_dbm = [
                round(
                    -72
                    + 58 * math.exp(-((x - wl0) ** 2) / (2 * (o_cfg["span_nm"] / 14) ** 2))
                    + random.uniform(-0.5, 0.5),
                    2,
                )
                for x in res.osa_wl_nm
            ]
        else:
            try:
                tr = osa_dev.sweep(cancel=self._cancel_event)
                wl, p_dbm = tr.peak()
                res.osa_peak_nm = wl
                res.osa_peak_dbm = p_dbm
                res.osa_fwhm_nm = tr.fwhm_nm()
                res.osa_smsr_db = tr.smsr_db()
                res.osa_wl_nm = tr.wavelength_nm.tolist()
                res.osa_level_dbm = tr.level.tolist()
            except OsaCancelled:
                return  # STOP użytkownika w trakcie przemiatania
            except Exception as exc:
                self.on_log(f"[WARN] Błąd odczytu OSA w kroku {res.step}: {exc}")
                return

        if cfg["export"]["csv"].get("osa_trace_file") and res.osa_wl_nm:
            rel_path = f"osa_traces/osa_step_{res.step:04d}.csv"
            with (series_dir / rel_path).open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["wavelength_nm", "level_dbm"])
                w.writerows(zip(res.osa_wl_nm, res.osa_level_dbm))
            res.osa_trace_file = rel_path

    def _acquire_lockin(self, res: StepResult, cfg: dict[str, Any], simulate: bool) -> None:
        res.lockin_x_v = 0.0
        res.lockin_y_v = 0.0

    # -----------------------------------------------------------------------
    # 4. Zapis do summary.csv
    # -----------------------------------------------------------------------
    CSV_COLUMN_MAP = [
        ("ld_i_set", "ld_i_set_ma", lambda r: r.ld_i_set_ma),
        ("ld_i_act", "ld_i_act_ma", lambda r: r.ld_i_act_ma),
        ("ld_temp", "ld_temp_c", lambda r: r.ld_temp_c),
        ("rf_frep", "rf_frep_hz", lambda r: r.rf_frep_hz),
        ("rf_peak_dbm", "rf_peak_dbm", lambda r: r.rf_peak_dbm),
        ("rf_trace_file", "rf_trace_file", lambda r: r.rf_trace_file),
        ("osa_peak_nm", "osa_peak_nm", lambda r: r.osa_peak_nm),
        ("osa_peak_dbm", "osa_peak_dbm", lambda r: r.osa_peak_dbm),
        ("osa_fwhm_nm", "osa_fwhm_nm", lambda r: r.osa_fwhm_nm),
        ("osa_smsr_db", "osa_smsr_db", lambda r: r.osa_smsr_db),
        ("osa_trace_file", "osa_trace_file", lambda r: r.osa_trace_file),
        ("lockin_x_v", "lockin_x_v", lambda r: r.lockin_x_v),
        ("lockin_y_v", "lockin_y_v", lambda r: r.lockin_y_v),
    ]

    def _init_summary_csv(self, path: Path, csv_flags: dict[str, bool]) -> None:
        headers = ["step", "timestamp", "elapsed_s"] + [
            col_name for flag_key, col_name, _ in self.CSV_COLUMN_MAP if csv_flags.get(flag_key)
        ]
        with path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(headers)

    def _append_summary_row(self, path: Path, csv_flags: dict[str, bool], res: StepResult) -> None:
        row: list[Any] = [res.step, res.timestamp, res.elapsed_s]
        for flag_key, _, getter in self.CSV_COLUMN_MAP:
            if csv_flags.get(flag_key):
                val = getter(res)
                row.append("" if val is None else val)
        with path.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(row)

    def _log_step_summary(self, idx: int, total: int | None, res: StepResult) -> None:
        tot_str = f"/{total}" if total is not None else ""
        parts = [f"Krok {idx}{tot_str} (+{res.elapsed_s:.1f}s)"]
        if res.ld_i_act_ma is not None:
            parts.append(f"I={res.ld_i_act_ma:.2f}mA")
        if res.rf_frep_hz is not None:
            parts.append(f"f_rep={res.rf_frep_hz/1e6:.6f}MHz")
        if res.osa_peak_nm is not None:
            parts.append(f"λ={res.osa_peak_nm:.3f}nm")
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.on_log(f"[{ts}] {' | '.join(parts)}")