"""app.py — Warstwa wizualna (GUI) Laser Lab Orchestrator.

Cała logika pomiarowa RF/OSA/Laser znajduje się w:
    orchestrator.py
Obsługa na żywo wzmacniacza lock-in (Zurich Instruments UHFLI/MFLI) korzysta z:
    LI_DRIVER/zi_lockin.py
"""
from __future__ import annotations

import asyncio
import csv
import math
import sys
import threading
import time
import tkinter as tk
from collections import deque
from datetime import datetime
from pathlib import Path
from tkinter import filedialog
from typing import Any

import numpy as np
from nicegui import app, ui

from orchestrator import MeasurementOrchestrator, StepResult

# Dodanie folderu LI_DRIVER do ścieżki importów
BASE_DIR = Path(__file__).resolve().parent
LI_DRIVER_DIR = BASE_DIR / "LI_DRIVER"
if str(LI_DRIVER_DIR) not in sys.path:
    sys.path.insert(0, str(LI_DRIVER_DIR))

from zi_lockin import LockinError, ZiLockin  # noqa: E402

# Mapowanie harmonicznych na stałe indeksy demodulatorów UHFLI/MFLI
HARMONIC_DEMOD_MAP = {
    1: 0,  # 1f -> demod 0
    2: 1,  # 2f -> demod 1
    3: 2,  # 3f -> demod 2
}

LOCKIN_COLORS = {
    "1f_r": "#38bdf8",
    "1f_x": "#0284c7",
    "1f_y": "#7dd3fc",
    "1f_phase": "#bae6fd",
    "2f_r": "#a855f7",
    "2f_x": "#7e22ce",
    "2f_y": "#d8b4fe",
    "2f_phase": "#f3e8ff",
    "3f_r": "#f97316",
    "3f_x": "#c2410c",
    "3f_y": "#fdba74",
    "3f_phase": "#ffedd5",
    "ratio_2f_1f": "#22c55e",
    "ratio_3f_1f": "#eab308",
}


# ---------------------------------------------------------------------------
# Kontroler Lock-In Live (1f / 2f / 3f + ExtRef)
# ---------------------------------------------------------------------------
class LiveLockinController:
    def __init__(self, cfg: dict[str, Any], on_status_cb=None, on_log_cb=None) -> None:
        self.cfg = cfg
        self.on_status_cb = on_status_cb
        self.on_log_cb = on_log_cb

        self.visible: dict[str, bool] = {
            "1f_r": True, "1f_x": False, "1f_y": False, "1f_phase": False,
            "2f_r": True, "2f_x": False, "2f_y": False, "2f_phase": False,
            "3f_r": True, "3f_x": False, "3f_y": False, "3f_phase": False,
            "ratio_2f_1f": False, "ratio_3f_1f": False,
        }

        self.running = False
        self.recording = False
        self.recorded_rows: list[list[Any]] = []
        self.status_text = "Rozłączony"
        self.headroom_ratio = 0.0
        self.ext_ref_locked = False
        self.measured_ref_hz = 0.0
        self.latest_values: dict[int, dict[str, float]] = {
            1: {"x": 0.0, "y": 0.0, "r": 0.0, "phase": 0.0},
            2: {"x": 0.0, "y": 0.0, "r": 0.0, "phase": 0.0},
            3: {"x": 0.0, "y": 0.0, "r": 0.0, "phase": 0.0},
        }

        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending_autophase: int | None = None
        self._pending_apply = False

        self.buffers: dict[str, deque[tuple[float, float]]] = {
            k: deque(maxlen=2000) for k in self.visible
        }

    def _log(self, msg: str) -> None:
        if self.on_log_cb:
            self.on_log_cb(f"[LOCK-IN] {msg}")

    def _set_conn_status(self, connected: bool) -> None:
        if self.on_status_cb:
            self.on_status_cb(connected)

    def _make_driver(self) -> ZiLockin:
        sim_kind = "uhfli" if self.cfg.get("sim") else None
        dev = "dev9999" if sim_kind else str(self.cfg.get("device", "dev2743")).strip()
        return ZiLockin(
            device=dev,
            host=str(self.cfg.get("host", "localhost")).strip(),
            port=int(self.cfg.get("port", 8004)),
            interface=self.cfg.get("interface") or None,
            max_output_v=1.0,
            safe_exit=True,
            sim_kind=sim_kind,
        )

    def _configure_harmonics(self, lk: ZiLockin) -> None:
        osc = int(self.cfg.get("osc", 0))
        use_ext_ref = bool(self.cfg.get("ext_ref", False))

        # Gdy ExtRef jest wyłączony, ustawiamy ręcznie częstotliwość wewnętrznego oscylatora
        if not use_ext_ref:
            lk.set_frequency(osc, float(self.cfg.get("freq_hz", 2000.0)))

        lk.configure_output(
            ch=0,
            amplitude_v=float(self.cfg.get("amp_v", 0.1)),
            on=bool(self.cfg.get("output_on", False)),
        )
        for harm, demod in HARMONIC_DEMOD_MAP.items():
            lk.configure_demod(
                demod=demod,
                osc=osc,
                order=int(self.cfg.get("order", 4)),
                tc_s=float(self.cfg.get("tc_s", 0.03)),
                rate_hz=float(self.cfg.get("rate_hz", 200.0)),
                harmonic=harm,
                enable=True,
            )

        # Przełączanie zewnętrznej referencji (jeśli sprzęt udostępnia węzeł extrefs)
        if not self.cfg.get("sim"):
            try:
                lk.set_external_reference(use_ext_ref, demod=HARMONIC_DEMOD_MAP[1], extref=0)
            except LockinError as e:
                self._log(f"ExtRef niedostępny: {e}")

    def test_connection(self) -> bool:
        try:
            with self._make_driver() as lk:
                info = lk.info()
                msg = f"Połączono: {info['type']} ({info['device']})"
                self.status_text = msg
                self._set_conn_status(True)
                self._log(msg)
                return True
        except Exception as e:
            self.status_text = f"Błąd: {e}"
            self._set_conn_status(False)
            self._log(f"Błąd połączenia: {e}")
            return False

    def start(self) -> None:
        if self.running:
            return
        self._cancel.clear()
        with self._lock:
            for buf in self.buffers.values():
                buf.clear()

        def _worker() -> None:
            self.running = True
            self.status_text = "Łączenie..."
            try:
                with self._make_driver() as lk:
                    self._configure_harmonics(lk)
                    self.status_text = f"Live: {lk.kind} ({lk.dev})"
                    self._set_conn_status(True)
                    ref_mode = "ExtRef" if self.cfg.get("ext_ref") else "IntRef"
                    self._log(f"Start Live ({lk.kind} {lk.dev}, 1f/2f/3f, {ref_mode})")
                    demod_list = list(HARMONIC_DEMOD_MAP.values())
                    last_diag_check = 0.0

                    for chunk in lk.stream(demods=demod_list, chunk_s=0.1, cancel=self._cancel):
                        if self._pending_apply:
                            self._pending_apply = False
                            self._configure_harmonics(lk)
                            self._log("Zastosowano nowe parametry w locie.")

                        if self._pending_autophase is not None:
                            h_target = self._pending_autophase
                            self._pending_autophase = None
                            ph = lk.auto_phase(HARMONIC_DEMOD_MAP[h_target], wait_s=0.4)
                            self._log(f"Auto-phase {h_target}f: {ph:.2f}°")

                        now = time.monotonic()
                        if now - last_diag_check > 1.0:
                            last_diag_check = now
                            try:
                                self.headroom_ratio = lk.input_headroom(0)["peak_ratio"]
                            except Exception:
                                pass
                            if self.cfg.get("ext_ref") and not self.cfg.get("sim"):
                                try:
                                    self.ext_ref_locked = lk.external_reference_locked(0)
                                except Exception:
                                    self.ext_ref_locked = False
                            else:
                                self.ext_ref_locked = False

                        t_ref: float | None = None
                        step_vals: dict[int, dict[str, float]] = {}

                        for harm, demod in HARMONIC_DEMOD_MAP.items():
                            if demod not in chunk or len(chunk[demod]) == 0:
                                continue
                            d = chunk[demod]
                            if t_ref is None:
                                t_ref = float(d.t_s[-1])
                            if harm == 1 and len(d.frequency_hz) > 0:
                                self.measured_ref_hz = float(np.mean(d.frequency_hz))
                            x_val = float(np.mean(d.x))
                            y_val = float(np.mean(d.y))
                            r_val = math.hypot(x_val, y_val)
                            ph_val = math.degrees(math.atan2(y_val, x_val))
                            step_vals[harm] = {"x": x_val, "y": y_val, "r": r_val, "phase": ph_val}

                        if t_ref is None or not step_vals:
                            continue

                        with self._lock:
                            for harm, vals in step_vals.items():
                                self.latest_values[harm] = vals
                                self.buffers[f"{harm}f_x"].append((t_ref, vals["x"]))
                                self.buffers[f"{harm}f_y"].append((t_ref, vals["y"]))
                                self.buffers[f"{harm}f_r"].append((t_ref, vals["r"]))
                                self.buffers[f"{harm}f_phase"].append((t_ref, vals["phase"]))

                            r1 = self.latest_values[1]["r"]
                            r2 = self.latest_values[2]["r"]
                            r3 = self.latest_values[3]["r"]
                            ratio21 = (r2 / r1) if r1 > 1e-12 else 0.0
                            ratio31 = (r3 / r1) if r1 > 1e-12 else 0.0
                            self.buffers["ratio_2f_1f"].append((t_ref, ratio21))
                            self.buffers["ratio_3f_1f"].append((t_ref, ratio31))

                            if self.recording:
                                v1 = self.latest_values[1]
                                v2 = self.latest_values[2]
                                v3 = self.latest_values[3]
                                self.recorded_rows.append([
                                    round(t_ref, 6),
                                    round(self.measured_ref_hz, 3),
                                    v1["x"], v1["y"], v1["r"], v1["phase"],
                                    v2["x"], v2["y"], v2["r"], v2["phase"],
                                    v3["x"], v3["y"], v3["r"], v3["phase"],
                                    ratio21, ratio31,
                                ])
            except LockinError as e:
                self.status_text = f"Błąd: {e}"
                self._set_conn_status(False)
                self._log(f"Błąd: {e}")
            except Exception as e:
                self.status_text = f"Błąd: {e}"
                self._set_conn_status(False)
                self._log(f"Błąd nieoczekiwany: {e}")
            finally:
                self.running = False
                if not self.status_text.startswith("Błąd"):
                    self.status_text = "Zatrzymany"
                    self._log("Zatrzymano strumień Live.")

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._cancel.set()

    def request_apply(self) -> None:
        self._pending_apply = True

    def request_autophase(self, harmonic: int) -> None:
        self._pending_autophase = harmonic

    def clear_buffers(self) -> None:
        with self._lock:
            for b in self.buffers.values():
                b.clear()

    def toggle_recording(self, base_output_dir: str = "./pomiary") -> str | None:
        if not self.recording:
            with self._lock:
                self.recorded_rows = []
                self.recording = True
            self._log("Rozpoczęto nagrywanie 1f/2f/3f do CSV...")
            return None
        with self._lock:
            self.recording = False
            rows = list(self.recorded_rows)
        if not rows:
            return None
        out_dir = Path(base_output_dir) / "lockin_live"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"lockin_1f2f3f_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([
                "t_s", "ref_freq_Hz",
                "1f_X_V", "1f_Y_V", "1f_R_V", "1f_phase_deg",
                "2f_X_V", "2f_Y_V", "2f_R_V", "2f_phase_deg",
                "3f_X_V", "3f_Y_V", "3f_R_V", "3f_phase_deg",
                "ratio_2f_1f", "ratio_3f_1f",
            ])
            w.writerows(rows)
        self._log(f"Zapisano {len(rows)} wierszy do {path}")
        return str(path)


# ---------------------------------------------------------------------------
# Stan aplikacji (konfiguracja klocków + harmonogram + eksport CSV)
# ---------------------------------------------------------------------------
state = {
    "selected_node": "laser",       # 'laser' | 'rf' | 'osa' | 'lockin' | 'export'
    "execution_mode": "parallel",   # 'parallel' | 'serial'
    "detector_order": ["rf", "osa", "lockin"],
    "schedule": {
        "timing_mode": "global",    # 'global' | 'per_device'
        "global_interval_s": 2.0,
        "n_samples": 30,            # 0 = bez limitu (aż do STOP)
        "total_duration_s": 60.0,   # dla trybu per_device (0 = do STOP)
    },
    "connections": {
        "laser": False,
        "rf": False,
        "osa": False,
        "lockin": False,
    },
    "laser": {
        "enabled": True,
        "visa_resource": "AUTO",
        "max_ld_ma": 100.0,
        "auto_enable_ld": False,
        "mode": "constant",         # 'constant' | 'sweep'
        "i_const_ma": 10.0,
        "interval_s": 2.0,
        "i_start_ma": 10.0,
        "i_stop_ma": 100.0,
        "i_step_ma": 5.0,
        "settle_s": 0.5,
        "temp_set_c": 25.0,
    },
    "rf": {
        "enabled": True,
        "ip": "169.254.161.233",
        "protocol": "vxi11",
        "acq_mode": "fast_peak",    # 'fast_peak' | 'full_trace'
        "center_mhz": 47.22,
        "span_mhz": 2.0,
        "rbw_khz": 100.0,
        "points": 201,
        "ref_dbm": -20.0,
        "interval_s": 1.0,
    },
    "osa": {
        "enabled": False,
        "host": "10.112.161.229",
        "port": 10001,
        "center_nm": 1000.0,
        "span_nm": 50.0,
        "res_nm": 0.5,
        "sens": "MID",
        "points": 1001,
        "avg": 1,
        "interval_s": 10.0,
    },
    "lockin": {
        "enabled": True,
        "interval_s": 1.0,
        "host": "localhost",
        "port": 8004,
        "device": "dev2743",
        "interface": "1GbE",
        "sim": False,
        "ext_ref": False,
        "osc": 0,
        "freq_hz": 2000.0,
        "amp_v": 0.1,
        "output_on": False,
        "tc_s": 0.03,
        "order": 4,
        "rate_hz": 200.0,
        "window_s": 15.0,
    },
    "export": {
        "output_dir": "./pomiary",
        "series_name": "seria_laser_01",
        "csv": {
            "ld_i_set": True,
            "ld_i_act": True,
            "ld_temp": True,
            "rf_frep": True,
            "rf_peak_dbm": True,
            "rf_trace_file": False,
            "osa_peak_nm": True,
            "osa_peak_dbm": True,
            "osa_fwhm_nm": True,
            "osa_smsr_db": True,
            "osa_trace_file": True,
            "lockin_x_v": False,
            "lockin_y_v": False,
        },
    },
}

NODE_META = {
    "laser": ("Sterownik Lasera (CLD1015)", "bolt", "blue"),
    "rf": ("Analizator RF (FSV3007)", "graphic_eq", "emerald"),
    "osa": ("Analizator OSA (AQ637x)", "waves", "purple"),
    "lockin": ("Lock-in Amplifier (UHFLI/MFLI)", "tune", "orange"),
    "export": ("Agregacja i Zapis CSV", "save", "amber"),
}


def pick_folder_dialog() -> str | None:
    """Otwiera systemowe okno wyboru katalogu w Windows."""
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    folder = filedialog.askdirectory(title="Wybierz katalog do zapisu pomiarów")
    root.destroy()
    return folder if folder else None


def build_ui() -> None:
    ui.dark_mode().enable()
    ui.colors(primary="#38bdf8", secondary="#818cf8", accent="#34d399")

    # -----------------------------------------------------------------------
    # Górny pasek narzędzi i statusu przyrządów
    # -----------------------------------------------------------------------
    with ui.header().classes("items-center justify-between bg-slate-900 border-b border-slate-700 px-6 py-3"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("science", size="28px").classes("text-sky-400")
            ui.label("Laser Lab Orchestrator").classes("text-lg font-bold tracking-wide text-slate-100")

        @ui.refreshable
        def render_status_bar() -> None:
            with ui.row().classes("items-center gap-3"):
                def status_chip(key: str, label: str):
                    connected = state["connections"][key]
                    if connected:
                        color, dot, text = "positive", "text-emerald-400", "POŁĄCZONO"
                    else:
                        color, dot, text = "grey", "text-slate-400", "OFFLINE (bezpieczne)"
                    with ui.row().classes("items-center gap-2 bg-slate-800 px-3 py-1 rounded-full border border-slate-700"):
                        ui.icon("circle", size="10px").classes(dot)
                        ui.label(f"{label}:").classes("text-xs font-semibold text-slate-300")
                        ui.badge(text, color=color).classes("text-[10px]")

                status_chip("laser", "CLD1015")
                status_chip("rf", "FSV3007")
                status_chip("osa", "OSA")
                status_chip("lockin", "Lock-in")
                ui.button(
                    "Testuj połączenia",
                    icon="sync",
                    on_click=lambda: handle_check_conn(),
                ).props("dense outline color=sky-4")

        render_status_bar()

    # -----------------------------------------------------------------------
    # Główny obszar roboczy
    # -----------------------------------------------------------------------
    with ui.row().classes("w-full max-w-[1650px] mx-auto p-4 gap-4 items-start no-wrap"):

        # ===================================================================
        # LEWA STRONA (65%): Scenariusz + Podgląd + Sterowanie
        # ===================================================================
        with ui.column().classes("w-2/3 gap-4"):

            # 1. BLOK SCENARIUSZA POMIAROWEGO
            with ui.card().classes("w-full bg-slate-900 border border-slate-700 p-4"):
                with ui.row().classes("w-full items-center justify-between mb-2"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("account_tree", size="22px").classes("text-sky-400")
                        ui.label("1. Scenariusz pomiarowy").classes("text-base font-semibold text-slate-100")

                    ui.toggle(
                        {"parallel": "Równolegle", "serial": "Szeregowo"},
                        value=state["execution_mode"],
                        on_change=lambda e: set_exec_mode(e.value),
                    ).props("dense no-caps outline color=sky-4")

                @ui.refreshable
                def render_pipeline() -> None:
                    def node_card(
                        node_id: str,
                        title: str,
                        subtitle: str,
                        summary: str,
                        icon: str,
                        accent: str,
                        toggleable: bool = True,
                        order_idx: int | None = None,
                        order_len: int = 0,
                    ):
                        active = state["selected_node"] == node_id
                        enabled = state[node_id].get("enabled", True) if toggleable else True

                        if not enabled:
                            border = (
                                f"border-2 border-{accent}-400/60 bg-slate-900/50 opacity-60"
                                if active
                                else "border border-slate-800 bg-slate-900/40 opacity-55 hover:opacity-80"
                            )
                        elif active:
                            border = f"border-2 border-{accent}-400 bg-slate-800 shadow-lg"
                        else:
                            border = "border border-slate-700 bg-slate-800/70 hover:border-slate-500"

                        with ui.card().classes(
                            f"cursor-pointer transition-all p-3 {border} min-w-[215px] flex-1 w-full"
                        ).on("click", lambda _, nid=node_id: select_node(nid)):
                            with ui.row().classes("w-full items-center justify-between no-wrap gap-1"):
                                with ui.row().classes("items-center gap-1.5"):
                                    ui.icon(icon, size="19px").classes(f"text-{accent}-400")
                                    ui.label(title).classes("font-bold text-xs text-slate-100")
                                with ui.row().classes("items-center gap-1"):
                                    if order_idx is not None:
                                        btn_up = ui.button(
                                            icon="arrow_upward",
                                            on_click=lambda _, i=order_idx: move_detector(i, -1),
                                        ).props("flat dense round size=xs color=sky-4")
                                        btn_up.set_enabled(order_idx > 0)
                                        btn_up.on("click.stop", lambda: None)

                                        btn_dn = ui.button(
                                            icon="arrow_downward",
                                            on_click=lambda _, i=order_idx: move_detector(i, 1),
                                        ).props("flat dense round size=xs color=sky-4")
                                        btn_dn.set_enabled(order_idx < order_len - 1)
                                        btn_dn.on("click.stop", lambda: None)

                                    if toggleable:
                                        sw = ui.switch(
                                            value=enabled,
                                            on_change=lambda e, nid=node_id: toggle_device(nid, bool(e.value)),
                                        ).props("dense color=positive")
                                        sw.on("click.stop", lambda: None)

                            ui.label(subtitle).classes("text-[11px] text-slate-400 mt-0.5")
                            ui.separator().classes("my-1.5 bg-slate-700")
                            if not enabled:
                                ui.label("POMINIĘTY W POMIARZE (wyłączony)").classes(
                                    "text-[11px] font-mono text-slate-500"
                                )
                            else:
                                ui.label(summary).classes("text-[11px] font-mono text-sky-300")

                    l_cfg = state["laser"]
                    r_cfg = state["rf"]
                    o_cfg = state["osa"]
                    li_cfg = state["lockin"]
                    e_cfg = state["export"]
                    sched = state["schedule"]
                    per_dev = sched["timing_mode"] == "per_device"

                    if l_cfg["mode"] == "constant":
                        dt_txt = f" | co {l_cfg['interval_s']}s" if per_dev else ""
                        laser_sum = f"Stały I={l_cfg['i_const_ma']:.1f} mA | T={l_cfg['temp_set_c']:.1f}°C{dt_txt}"
                    else:
                        n_steps = max(
                            1,
                            int(round((l_cfg["i_stop_ma"] - l_cfg["i_start_ma"]) / max(0.1, l_cfg["i_step_ma"]))) + 1,
                        )
                        laser_sum = (
                            f"Sweep {l_cfg['i_start_ma']:.0f}->{l_cfg['i_stop_ma']:.0f} mA "
                            f"(ΔI={l_cfg['i_step_ma']:.0f} mA, {n_steps} pkt)"
                        )

                    if per_dev:
                        step_caption = "niezależne interwały czasowe dla każdego urządzenia:"
                    elif l_cfg["enabled"] and l_cfg["mode"] == "sweep":
                        step_caption = "dla każdego kroku prądu I_LD:"
                    else:
                        lim = f"{sched['n_samples']} próbek" if sched["n_samples"] > 0 else "do STOP"
                        step_caption = f"wspólny takt co Δt = {sched['global_interval_s']} s ({lim}):"

                    rf_mode_txt = "Fast Peak" if r_cfg["acq_mode"] == "fast_peak" else f"Trace ({r_cfg['points']} pkt)"
                    rf_dt = f" | co {r_cfg['interval_s']}s" if per_dev else ""
                    rf_sum = f"C={r_cfg['center_mhz']} MHz | Span={r_cfg['span_mhz']} MHz | {rf_mode_txt}{rf_dt}"

                    osa_dt = f" | co {o_cfg['interval_s']}s" if per_dev else ""
                    osa_sum = f"C={o_cfg['center_nm']} nm | Span={o_cfg['span_nm']} nm | Res={o_cfg['res_nm']} nm{osa_dt}"

                    li_mode = "SIM" if li_cfg.get("sim") else f"{li_cfg['device']} ({li_cfg['interface']})"
                    li_ref = "ExtRef" if li_cfg.get("ext_ref") else f"f={li_cfg['freq_hz']:.0f} Hz"
                    lockin_dt = f" | co {li_cfg['interval_s']}s" if per_dev else ""
                    lockin_sum = f"{li_mode} | {li_ref} | 1f/2f/3f{lockin_dt}"

                    with ui.column().classes("w-full items-center gap-1 py-1"):
                        node_card("laser", "[1] STEROWNIK LASERA", "Thorlabs CLD1015", laser_sum, "bolt", "blue")

                        ui.icon("south", size="18px").classes("text-slate-500")
                        ui.label(step_caption).classes("text-[11px] text-slate-400 -mt-1")

                        det_cards = {
                            "rf": ("ANALIZATOR RF", "R&S FSV3007", rf_sum, "graphic_eq", "emerald"),
                            "osa": ("ANALIZATOR OSA", "Yokogawa AQ637x", osa_sum, "waves", "purple"),
                            "lockin": ("LOCK-IN AMP", "Zurich Instruments", lockin_sum, "tune", "orange"),
                        }
                        order = state["detector_order"]

                        if state["execution_mode"] == "parallel":
                            with ui.row().classes("w-full justify-center items-stretch gap-3 my-1"):
                                for idx_d, dev_id in enumerate(order):
                                    t_lbl, sub, sm, ic, acc = det_cards[dev_id]
                                    node_card(dev_id, f"[{idx_d + 2}] {t_lbl}", sub, sm, ic, acc)
                        else:
                            with ui.column().classes("w-full max-w-md items-center gap-1 my-1"):
                                for idx_d, dev_id in enumerate(order):
                                    if idx_d > 0:
                                        ui.icon("south", size="16px").classes("text-slate-500")
                                    t_lbl, sub, sm, ic, acc = det_cards[dev_id]
                                    node_card(
                                        dev_id,
                                        f"[{idx_d + 2}] {t_lbl}",
                                        sub,
                                        sm,
                                        ic,
                                        acc,
                                        order_idx=idx_d,
                                        order_len=len(order),
                                    )

                        ui.icon("south", size="18px").classes("text-slate-500")

                        active_cols = sum(1 for v in e_cfg["csv"].values() if v)
                        node_card(
                            "export",
                            "[5] AGREGACJA I ZAPIS CSV",
                            f"Folder: {e_cfg['output_dir']}/{e_cfg['series_name']}/",
                            f"summary.csv ({active_cols} pól) + opcjonalne widma",
                            "save",
                            "amber",
                            toggleable=False,
                        )

                render_pipeline()

            # 2. PODGLĄD WYKRESU + BLOCZEK PIKU RF + ZAKŁADKA LOCK-IN LIVE
            with ui.card().classes("w-full bg-slate-900 border border-slate-700 p-4"):
                with ui.row().classes("w-full items-center justify-between mb-2"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("monitoring", size="22px").classes("text-emerald-400")
                        ui.label("2. Podgląd pomiaru").classes("text-base font-semibold text-slate-100")

                    with ui.tabs().props("dense") as tabs:
                        tab_rf = ui.tab("Widmo RF (FSV3007)")
                        tab_osa = ui.tab("Widmo OSA (AQ637x)")
                        tab_trend = ui.tab("Przebieg f_rep")
                        tab_lockin = ui.tab("Lock-In Live (1f/2f/3f)")

                with ui.row().classes("w-full items-stretch gap-3 no-wrap"):
                    with ui.tab_panels(tabs, value=tab_rf).classes("flex-1 bg-slate-950 rounded border border-slate-800"):
                        with ui.tab_panel(tab_rf).classes("p-2"):
                            rf_chart = ui.echart(
                                {
                                    "backgroundColor": "transparent",
                                    "tooltip": {"trigger": "axis"},
                                    "grid": {"left": 55, "right": 20, "top": 25, "bottom": 35},
                                    "xAxis": {"type": "value", "name": "MHz", "scale": True},
                                    "yAxis": {"type": "value", "name": "dBm", "scale": True},
                                    "series": [
                                        {
                                            "type": "line",
                                            "showSymbol": False,
                                            "lineStyle": {"color": "#34d399", "width": 2},
                                            "data": [],
                                        }
                                    ],
                                }
                            ).classes("w-full h-52")

                        with ui.tab_panel(tab_osa).classes("p-2"):
                            osa_chart = ui.echart(
                                {
                                    "backgroundColor": "transparent",
                                    "tooltip": {"trigger": "axis"},
                                    "grid": {"left": 55, "right": 20, "top": 25, "bottom": 35},
                                    "xAxis": {"type": "value", "name": "nm", "scale": True},
                                    "yAxis": {"type": "value", "name": "dBm", "scale": True},
                                    "series": [
                                        {
                                            "type": "line",
                                            "showSymbol": False,
                                            "lineStyle": {"color": "#c084fc", "width": 2},
                                            "data": [],
                                        }
                                    ],
                                }
                            ).classes("w-full h-52")

                        with ui.tab_panel(tab_trend).classes("p-2"):
                            trend_chart = ui.echart(
                                {
                                    "backgroundColor": "transparent",
                                    "tooltip": {"trigger": "axis"},
                                    "grid": {"left": 65, "right": 20, "top": 25, "bottom": 35},
                                    "xAxis": {"type": "category", "name": "Czas / Krok", "data": []},
                                    "yAxis": {"type": "value", "name": "f_rep [MHz]", "scale": True},
                                    "series": [
                                        {
                                            "type": "line",
                                            "lineStyle": {"color": "#38bdf8", "width": 2},
                                            "itemStyle": {"color": "#38bdf8"},
                                            "data": [],
                                        }
                                    ],
                                }
                            ).classes("w-full h-52")

                        # --- ZAKŁADKA: LOCK-IN LIVE (1f / 2f / 3f + ExtRef) ---
                        with ui.tab_panel(tab_lockin).classes("p-3 gap-2"):
                            with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                                with ui.row().classes("items-center gap-2"):
                                    ui.button("Start Live", icon="play_arrow", color="positive",
                                              on_click=lambda: li_ctrl.start()).props("dense")
                                    ui.button("Stop Live", icon="stop", color="negative",
                                              on_click=lambda: li_ctrl.stop()).props("dense outline")

                                    def on_li_rec_click() -> None:
                                        saved = li_ctrl.toggle_recording(state["export"]["output_dir"])
                                        if li_ctrl.recording:
                                            li_rec_btn.props("color=warning icon=fiber_manual_record")
                                            li_rec_btn.text = "Zapisz CSV..."
                                            ui.notify("Nagrywanie 1f/2f/3f aktywne", type="info")
                                        else:
                                            li_rec_btn.props("color=secondary icon=save")
                                            li_rec_btn.text = "Nagraj CSV"
                                            if saved:
                                                ui.notify(f"Zapisano: {saved}", type="positive")

                                    li_rec_btn = ui.button("Nagraj CSV", icon="save", color="secondary",
                                                           on_click=on_li_rec_click).props("dense outline")
                                    ui.button("Wyczyść", icon="delete_sweep",
                                              on_click=lambda: li_ctrl.clear_buffers()).props("dense flat size=sm")

                                with ui.row().classes("items-center gap-2"):
                                    li_ref_lbl = ui.label("Ref: Int").classes("text-xs font-mono text-slate-400")
                                    li_hr_lbl = ui.label("ADC: 0%").classes("text-xs text-slate-400")
                                    li_status_badge = ui.badge("Rozłączony", color="grey").classes("text-[10px]")

                            # Kafelki KPI 1f / 2f / 3f
                            li_kpi_labels: dict[int, ui.label] = {}
                            with ui.row().classes("w-full gap-2"):
                                for harm, c_cls in ((1, "text-sky-400"), (2, "text-purple-400"), (3, "text-orange-400")):
                                    with ui.card().classes("flex-1 bg-slate-900 border border-slate-800 px-3 py-1.5"):
                                        with ui.row().classes("w-full justify-between items-center"):
                                            ui.label(f"{harm}f (demod {HARMONIC_DEMOD_MAP[harm]})").classes(f"text-[11px] font-bold {c_cls}")
                                            ui.button(
                                                "Auto-phase",
                                                on_click=lambda h=harm: (li_ctrl.request_autophase(h), ui.notify(f"Auto-phase {h}f")),
                                            ).props("flat dense size=xs color=sky")
                                        li_kpi_labels[harm] = ui.label("R=0.00e+00 V | θ=0.0°").classes("text-[11px] font-mono text-slate-200")

                            # Wykres amplitud / stosunków
                            li_amp_chart = ui.echart({
                                "backgroundColor": "transparent",
                                "animation": False,
                                "tooltip": {"trigger": "axis"},
                                "legend": {"top": 0, "textStyle": {"color": "#cbd5e1", "fontSize": 10}},
                                "grid": {"left": 60, "right": 55, "top": 30, "bottom": 25},
                                "xAxis": {"type": "value", "name": "t [s]", "min": "dataMin", "max": "dataMax"},
                                "yAxis": [
                                    {"type": "value", "name": "V", "scale": True},
                                    {"type": "value", "name": "2f/1f, 3f/1f", "scale": True, "splitLine": {"show": False}},
                                ],
                                "series": [],
                            }).classes("w-full h-56")

                            # Wykres fazy (pokazywany gdy zaznaczony jest dowolny checkbox Faza)
                            li_phase_chart = ui.echart({
                                "backgroundColor": "transparent",
                                "animation": False,
                                "tooltip": {"trigger": "axis"},
                                "legend": {"top": 0, "textStyle": {"color": "#cbd5e1", "fontSize": 10}},
                                "grid": {"left": 60, "right": 20, "top": 28, "bottom": 25},
                                "xAxis": {"type": "value", "name": "t [s]", "min": "dataMin", "max": "dataMax"},
                                "yAxis": {"type": "value", "name": "°", "min": -180, "max": 180},
                                "series": [],
                            }).classes("w-full h-40")

                    # BOCZNY BLOCZEK Z DANYMI PIKU RF
                    with ui.column().classes("w-60 shrink-0 bg-slate-950 rounded border border-slate-800 p-3 justify-center gap-2"):
                        with ui.row().classes("items-center gap-1.5"):
                            ui.icon("cell_tower", size="18px").classes("text-emerald-400")
                            ui.label("Pik RF (FSV3007)").classes("text-xs font-bold text-slate-200")
                        with ui.column().classes("w-full bg-slate-900/90 border border-slate-800 rounded px-3 py-2.5 gap-2"):
                            with ui.row().classes("w-full justify-between items-baseline"):
                                ui.label("Częstotliwość:").classes("text-[11px] text-slate-400")
                                rf_peak_freq_lbl = ui.label("— MHz").classes("text-xs font-mono font-bold text-emerald-400")
                            with ui.row().classes("w-full justify-between items-baseline"):
                                ui.label("Amplituda:").classes("text-[11px] text-slate-400")
                                rf_peak_amp_lbl = ui.label("— dBm").classes("text-xs font-mono font-bold text-sky-300")
                            with ui.row().classes("w-full justify-between items-baseline"):
                                ui.label("Przesunięcie Δf:").classes("text-[11px] text-slate-400")
                                rf_peak_drift_lbl = ui.label("— kHz").classes("text-[11px] font-mono text-slate-300")

                with ui.row().classes("w-full items-center gap-3 mt-3"):
                    ui.button("Uruchom pomiar (Sprzęt)", icon="play_arrow", color="positive",
                              on_click=lambda: start_run(simulate=False))
                    ui.button("Symulacja (bez sprzętu)", icon="science", color="sky-500",
                              on_click=lambda: start_run(simulate=True)).props("outline")
                    ui.button("STOP", icon="stop", color="negative",
                              on_click=lambda: runner.stop()).props("outline")
                    progress_bar = ui.linear_progress(value=0.0, show_value=False).classes("flex-1 h-3 rounded")
                    progress_lbl = ui.label("0%").classes("text-xs font-mono text-slate-300 w-10 text-right")

                log_box = ui.log(max_lines=60).classes(
                    "w-full h-28 mt-2 bg-slate-950 text-xs font-mono text-slate-300 border border-slate-800 rounded p-2"
                )
                log_box.push("[READY] Odłączone urządzenia są bezpiecznie pomijane.")

        # ===================================================================
        # PRAWA STRONA (35%): Harmonogram ogólny + Inspektor + Eksport CSV
        # ===================================================================
        with ui.column().classes("w-1/3 gap-4"):

            # A. OGÓLNY HARMONOGRAM I INTERWAŁ POMIARÓW
            with ui.card().classes("w-full bg-slate-900 border border-slate-700 p-4"):
                with ui.row().classes("w-full items-center gap-2 mb-2"):
                    ui.icon("schedule", size="22px").classes("text-sky-400")
                    ui.label("Ogólny harmonogram i interwały").classes("text-base font-semibold text-slate-100")

                @ui.refreshable
                def render_schedule_panel() -> None:
                    sched = state["schedule"]
                    ui.toggle(
                        {
                            "global": "Wspólny takt (wszystkie razem)",
                            "per_device": "Osobny interwał dla każdego",
                        },
                        value=sched["timing_mode"],
                        on_change=lambda e: set_timing_mode(e.value),
                    ).props("dense no-caps spread outline color=sky-4").classes("w-full mb-2")

                    if sched["timing_mode"] == "global":
                        with ui.row().classes("w-full gap-2"):
                            ui.number("Interwał ogólny Δt [s]", value=sched["global_interval_s"], step=0.5, min=0.05,
                                      on_change=lambda e: update_cfg("schedule", "global_interval_s", float(e.value or 1))).classes("flex-1")
                            ui.number("Liczba pomiarów (0 = do STOP)", value=sched["n_samples"], step=5, min=0,
                                      on_change=lambda e: update_cfg("schedule", "n_samples", int(e.value or 0))).classes("flex-1")
                    else:
                        ui.number("Całkowity czas serii [s] (0 = do STOP)", value=sched["total_duration_s"], step=10, min=0,
                                  on_change=lambda e: update_cfg("schedule", "total_duration_s", float(e.value or 0))).classes("w-full")
                        ui.label("Interwały Δt ustawiasz indywidualnie w parametrach każdego klocka poniżej.").classes(
                            "text-xs text-sky-300 mt-1"
                        )

                render_schedule_panel()

            # B. INSPEKTOR PARAMETRÓW WYBRANEGO KLOCKA
            with ui.card().classes("w-full bg-slate-900 border border-slate-700 p-4"):
                @ui.refreshable
                def render_inspector() -> None:
                    nid = state["selected_node"]
                    title, icon, accent = NODE_META[nid]
                    per_dev = state["schedule"]["timing_mode"] == "per_device"

                    with ui.row().classes("w-full items-center justify-between mb-3"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon(icon, size="22px").classes(f"text-{accent}-400")
                            ui.label(f"Parametry: {title}").classes("text-base font-semibold text-slate-100")

                        if nid in ("laser", "rf", "osa", "lockin"):
                            ui.switch(
                                "Aktywny",
                                value=state[nid]["enabled"],
                                on_change=lambda e, n=nid: toggle_device(n, bool(e.value)),
                            ).props("dense color=positive")

                    if nid == "laser":
                        cfg = state["laser"]
                        ui.input("Adres VISA (CLD1015)", value=cfg["visa_resource"],
                                 on_change=lambda e: update_cfg("laser", "visa_resource", e.value)).classes("w-full")
                        with ui.row().classes("w-full items-center gap-2"):
                            ui.number("Limit prądu LD [mA]", value=cfg["max_ld_ma"], step=10,
                                      on_change=lambda e: update_cfg("laser", "max_ld_ma", float(e.value or 500))).classes("flex-1")
                            ui.switch("Steruj wyjściem LD (ON/OFF)", value=cfg["auto_enable_ld"],
                                      on_change=lambda e: update_cfg("laser", "auto_enable_ld", bool(e.value))).props("dense color=warning")

                        ui.toggle(
                            {"constant": "Stały prąd", "sweep": "Pętla prądowa (Sweep)"},
                            value=cfg["mode"],
                            on_change=lambda e: set_laser_mode(e.value),
                        ).props("dense no-caps spread outline color=blue-4").classes("w-full my-1")

                        if cfg["mode"] == "constant":
                            with ui.row().classes("w-full gap-2"):
                                ui.number("Stały prąd I_LD [mA]", value=cfg["i_const_ma"], step=5,
                                          on_change=lambda e: update_cfg("laser", "i_const_ma", float(e.value or 0))).classes("flex-1")
                                ui.number("Temp. TEC [°C]", value=cfg["temp_set_c"], step=0.1,
                                          on_change=lambda e: update_cfg("laser", "temp_set_c", float(e.value or 25))).classes("flex-1")
                            if per_dev:
                                ui.number("Interwał odczytu lasera Δt [s]", value=cfg["interval_s"], step=0.5, min=0.1,
                                          on_change=lambda e: update_cfg("laser", "interval_s", float(e.value or 1))).classes("w-full")
                        else:
                            with ui.row().classes("w-full gap-2"):
                                ui.number("I_start [mA]", value=cfg["i_start_ma"], step=5,
                                          on_change=lambda e: update_cfg("laser", "i_start_ma", float(e.value or 0))).classes("flex-1")
                                ui.number("I_stop [mA]", value=cfg["i_stop_ma"], step=5,
                                          on_change=lambda e: update_cfg("laser", "i_stop_ma", float(e.value or 0))).classes("flex-1")
                            with ui.row().classes("w-full gap-2"):
                                ui.number("Krok ΔI [mA]", value=cfg["i_step_ma"], step=1,
                                          on_change=lambda e: update_cfg("laser", "i_step_ma", float(e.value or 1))).classes("flex-1")
                                ui.number("Stabilizacja [s]", value=cfg["settle_s"], step=0.1,
                                          on_change=lambda e: update_cfg("laser", "settle_s", float(e.value or 0))).classes("flex-1")

                    elif nid == "rf":
                        cfg = state["rf"]
                        with ui.row().classes("w-full gap-2"):
                            ui.input("IP FSV3007", value=cfg["ip"],
                                     on_change=lambda e: update_cfg("rf", "ip", e.value)).classes("flex-1")
                            ui.select(["vxi11", "hislip", "socket"], label="Protokół", value=cfg["protocol"],
                                      on_change=lambda e: update_cfg("rf", "protocol", e.value)).classes("w-28")
                        ui.radio(
                            {"fast_peak": "Szybki odczyt piku (Marker)", "full_trace": "Pełne przemiatanie (Trace)"},
                            value=cfg["acq_mode"],
                            on_change=lambda e: update_cfg("rf", "acq_mode", e.value),
                        ).props("inline")
                        with ui.row().classes("w-full gap-2"):
                            ui.number("Center [MHz]", value=cfg["center_mhz"], format="%.4f",
                                      on_change=lambda e: update_cfg("rf", "center_mhz", float(e.value or 0))).classes("flex-1")
                            ui.number("Span [MHz]", value=cfg["span_mhz"], format="%.4f",
                                      on_change=lambda e: update_cfg("rf", "span_mhz", float(e.value or 0))).classes("flex-1")
                        with ui.row().classes("w-full gap-2"):
                            ui.number("RBW [kHz]", value=cfg["rbw_khz"],
                                      on_change=lambda e: update_cfg("rf", "rbw_khz", float(e.value or 1))).classes("flex-1")
                            ui.number("Points", value=cfg["points"], step=100,
                                      on_change=lambda e: update_cfg("rf", "points", int(e.value or 201))).classes("flex-1")
                        if per_dev:
                            ui.number("Interwał pomiaru RF Δt [s]", value=cfg["interval_s"], step=0.2, min=0.05,
                                      on_change=lambda e: update_cfg("rf", "interval_s", float(e.value or 1))).classes("w-full")

                    elif nid == "osa":
                        cfg = state["osa"]
                        with ui.row().classes("w-full gap-2"):
                            ui.input("Host / IP OSA", value=cfg["host"],
                                     on_change=lambda e: update_cfg("osa", "host", e.value)).classes("flex-1")
                            ui.number("Port", value=cfg["port"],
                                      on_change=lambda e: update_cfg("osa", "port", int(e.value or 10001))).classes("w-24")
                        with ui.row().classes("w-full gap-2"):
                            ui.number("Center [nm]", value=cfg["center_nm"], format="%.2f",
                                      on_change=lambda e: update_cfg("osa", "center_nm", float(e.value or 0))).classes("flex-1")
                            ui.number("Span [nm]", value=cfg["span_nm"], format="%.2f",
                                      on_change=lambda e: update_cfg("osa", "span_nm", float(e.value or 0))).classes("flex-1")
                        with ui.row().classes("w-full gap-2"):
                            ui.select([0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0], label="Res [nm]", value=cfg["res_nm"],
                                      on_change=lambda e: update_cfg("osa", "res_nm", float(e.value))).classes("flex-1")
                            ui.select(["NORM_HOLD", "NORM_AUTO", "MID", "HIGH1", "HIGH2", "HIGH3"],
                                      label="Czułość", value=cfg["sens"],
                                      on_change=lambda e: update_cfg("osa", "sens", e.value)).classes("flex-1")
                        with ui.row().classes("w-full gap-2"):
                            ui.number("Points (0=AUTO)", value=cfg["points"],
                                      on_change=lambda e: update_cfg("osa", "points", int(e.value or 0))).classes("flex-1")
                            ui.number("Averaging", value=cfg["avg"], min=1, max=999,
                                      on_change=lambda e: update_cfg("osa", "avg", int(e.value or 1))).classes("flex-1")
                        if per_dev:
                            ui.number("Interwał pomiaru OSA Δt [s]", value=cfg["interval_s"], step=1.0, min=0.5,
                                      on_change=lambda e: update_cfg("osa", "interval_s", float(e.value or 5))).classes("w-full")

                    elif nid == "lockin":
                        cfg = state["lockin"]
                        with ui.row().classes("w-full gap-2 items-center"):
                            ui.input("Device", value=cfg["device"],
                                     on_change=lambda e: update_cfg("lockin", "device", e.value)).classes("flex-1")
                            ui.select(["1GbE", "USB"], label="Interfejs", value=cfg["interface"],
                                      on_change=lambda e: update_cfg("lockin", "interface", e.value)).classes("w-24")
                            ui.switch("Sim", value=cfg["sim"],
                                      on_change=lambda e: update_cfg("lockin", "sim", bool(e.value))).props("dense")

                        with ui.row().classes("w-full gap-2 items-center justify-between pt-1"):
                            ui.switch(
                                "Zewn. ref (ExtRef)",
                                value=cfg["ext_ref"],
                                on_change=lambda e: set_lockin_ext_ref(bool(e.value)),
                            ).props("dense color=sky-4")
                            if cfg["ext_ref"]:
                                ui.label("f śledzona z wejścia ref").classes("text-[11px] text-sky-300")

                        with ui.row().classes("w-full gap-2"):
                            freq_inp = ui.number("Freq [Hz]", value=cfg["freq_hz"], format="%.1f",
                                                 on_change=lambda e: update_cfg("lockin", "freq_hz", float(e.value or 2000))).classes("flex-1")
                            if cfg["ext_ref"]:
                                freq_inp.disable()
                            ui.number("Amp [V]", value=cfg["amp_v"], step=0.01, format="%.3f",
                                      on_change=lambda e: update_cfg("lockin", "amp_v", float(e.value or 0.0))).classes("flex-1")

                        with ui.row().classes("w-full gap-2"):
                            ui.number("TC [s]", value=cfg["tc_s"], step=0.005, format="%.4f",
                                      on_change=lambda e: update_cfg("lockin", "tc_s", float(e.value or 0.03))).classes("flex-1")
                            ui.number("Rate [Sa/s]", value=cfg["rate_hz"], format="%.0f",
                                      on_change=lambda e: update_cfg("lockin", "rate_hz", float(e.value or 200))).classes("flex-1")

                        with ui.row().classes("w-full gap-2 items-center justify-between pt-1"):
                            ui.switch("Wyjście ON", value=cfg["output_on"],
                                      on_change=lambda e: update_cfg("lockin", "output_on", bool(e.value))).props("dense color=orange")
                            ui.number("Okno [s]", value=cfg["window_s"], min=2, max=120,
                                      on_change=lambda e: update_cfg("lockin", "window_s", float(e.value or 15))).classes("w-24").props("dense")

                        with ui.row().classes("w-full gap-2 pt-2"):
                            ui.button("Zastosuj w locie", icon="tune",
                                      on_click=lambda: (li_ctrl.request_apply(), ui.notify("Wysłano nowe parametry"))).props("dense outline color=orange-4")
                            ui.button("Testuj Lock-In", icon="sync",
                                      on_click=lambda: handle_test_lockin()).props("dense outline color=sky-4")
                            ui.button("Pokaż wykres", icon="ssid_chart",
                                      on_click=lambda: tabs.set_value(tab_lockin)).props("dense flat color=orange-4")

                        ui.separator().classes("my-2 bg-slate-700")
                        ui.label("Widoczne serie na wykresie Live:").classes("text-xs font-semibold text-orange-300")
                        for harm in (1, 2, 3):
                            with ui.row().classes("w-full items-center gap-2"):
                                ui.label(f"{harm}f:").classes("text-xs font-bold w-6")
                                ui.checkbox("R").bind_value(li_ctrl.visible, f"{harm}f_r").props("dense")
                                ui.checkbox("X").bind_value(li_ctrl.visible, f"{harm}f_x").props("dense")
                                ui.checkbox("Y").bind_value(li_ctrl.visible, f"{harm}f_y").props("dense")
                                ui.checkbox("Faza").bind_value(li_ctrl.visible, f"{harm}f_phase").props("dense")
                        with ui.row().classes("w-full items-center gap-3 pt-1"):
                            ui.checkbox("Stosunek 2f/1f").bind_value(li_ctrl.visible, "ratio_2f_1f").props("dense")
                            ui.checkbox("Stosunek 3f/1f").bind_value(li_ctrl.visible, "ratio_3f_1f").props("dense")

                        if per_dev:
                            ui.number("Interwał pomiaru Lock-in Δt [s]", value=cfg["interval_s"], step=0.5, min=0.1,
                                      on_change=lambda e: update_cfg("lockin", "interval_s", float(e.value or 1))).classes("w-full mt-2")

                    elif nid == "export":
                        cfg = state["export"]
                        with ui.row().classes("w-full items-end gap-2"):
                            dir_inp = ui.input("Katalog bazowy zapisu", value=cfg["output_dir"],
                                               on_change=lambda e: update_cfg("export", "output_dir", e.value)).classes("flex-1")
                            ui.button("Wybierz...", icon="folder_open",
                                      on_click=lambda: choose_dir(dir_inp)).props("outline color=amber-4")
                        ui.input("Nazwa serii pomiarowej", value=cfg["series_name"],
                                 on_change=lambda e: update_cfg("export", "series_name", e.value)).classes("w-full")

                def on_li_status(connected: bool) -> None:
                    state["connections"]["lockin"] = connected
                    render_status_bar.refresh()

                li_ctrl = LiveLockinController(
                    cfg=state["lockin"],
                    on_status_cb=on_li_status,
                    on_log_cb=log_box.push,
                )
                app.on_shutdown(li_ctrl.stop)

                render_inspector()

            # C. CHECKBOXY: CO ZAPISYWAĆ DO CSV?
            with ui.card().classes("w-full bg-slate-900 border border-slate-700 p-4"):
                with ui.row().classes("w-full items-center justify-between mb-2"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("checklist", size="22px").classes("text-amber-400")
                        ui.label("Wybór danych do eksportu CSV").classes("text-base font-semibold text-slate-100")
                    ui.button("Folder zapisu", icon="folder_open",
                              on_click=lambda: choose_dir(None)).props("dense flat color=amber-4")

                def csv_checkbox(key: str, label: str):
                    ui.checkbox(
                        label,
                        value=state["export"]["csv"][key],
                        on_change=lambda e, k=key: toggle_csv_field(k, bool(e.value)),
                    ).props("dense")

                with ui.expansion("Sterownik lasera (CLD1015)", icon="bolt", value=True).classes(
                    "w-full bg-slate-800/50 rounded border border-slate-700 mb-2"
                ):
                    with ui.column().classes("p-2 gap-1"):
                        csv_checkbox("ld_i_set", "Prąd zadany I_set [mA]")
                        csv_checkbox("ld_i_act", "Prąd zmierzony I_act [mA]")
                        csv_checkbox("ld_temp", "Temperatura lasera T [°C]")

                with ui.expansion("Analizator RF (FSV3007)", icon="graphic_eq", value=True).classes(
                    "w-full bg-slate-800/50 rounded border border-slate-700 mb-2"
                ):
                    with ui.column().classes("p-2 gap-1"):
                        csv_checkbox("rf_frep", "Częstotliwość repetycji f_rep [Hz]")
                        csv_checkbox("rf_peak_dbm", "Moc piku RF P_peak [dBm]")
                        csv_checkbox("rf_trace_file", "Pełne widmo RF (osobny plik CSV / krok)")

                with ui.expansion("Analizator optyczny OSA (AQ637x)", icon="waves", value=False).classes(
                    "w-full bg-slate-800/50 rounded border border-slate-700 mb-2"
                ):
                    with ui.column().classes("p-2 gap-1"):
                        csv_checkbox("osa_peak_nm", "Długość fali piku λ_peak [nm]")
                        csv_checkbox("osa_peak_dbm", "Moc piku optycznego [dBm]")
                        csv_checkbox("osa_fwhm_nm", "Szerokość widmowa FWHM (-3 dB) [nm]")
                        csv_checkbox("osa_smsr_db", "Współczynnik tłumienia SMSR [dB]")
                        csv_checkbox("osa_trace_file", "Pełne widmo OSA (osobny plik CSV / krok)")

                with ui.expansion("Lock-in Amplifier (UHFLI/MFLI)", icon="tune", value=False).classes(
                    "w-full bg-slate-800/50 rounded border border-slate-700"
                ):
                    with ui.column().classes("p-2 gap-1"):
                        csv_checkbox("lockin_x_v", "Sygnał X [V]")
                        csv_checkbox("lockin_y_v", "Sygnał Y [V]")

    # -----------------------------------------------------------------------
    # Odświeżanie wykresów Lock-In Live (co 150 ms)
    # -----------------------------------------------------------------------
    def refresh_lockin_ui() -> None:
        li_status_badge.text = li_ctrl.status_text
        li_status_badge.props(
            f"color={'positive' if li_ctrl.running else ('negative' if li_ctrl.status_text.startswith('Błąd') else 'grey')}"
        )
        hr_pct = int(li_ctrl.headroom_ratio * 100)
        li_hr_lbl.text = f"ADC: {hr_pct}%"
        li_hr_lbl.classes(replace="text-xs font-bold text-red-400" if hr_pct > 90 else "text-xs text-slate-400")

        if state["lockin"].get("ext_ref"):
            lock_txt = "LOCKED" if li_ctrl.ext_ref_locked else ("SIM" if state["lockin"].get("sim") else "NO LOCK")
            li_ref_lbl.text = f"Ref: EXT ({lock_txt}) | {li_ctrl.measured_ref_hz:.1f} Hz"
            li_ref_lbl.classes(
                replace="text-xs font-mono font-bold text-emerald-400"
                if (li_ctrl.ext_ref_locked or state["lockin"].get("sim"))
                else "text-xs font-mono font-bold text-amber-400"
            )
        else:
            f_disp = li_ctrl.measured_ref_hz if li_ctrl.running else float(state["lockin"].get("freq_hz", 0.0))
            li_ref_lbl.text = f"Ref: INT | {f_disp:.1f} Hz"
            li_ref_lbl.classes(replace="text-xs font-mono text-slate-400")

        if not li_ctrl.running and tabs.value != tab_lockin:
            return

        for harm in (1, 2, 3):
            v = li_ctrl.latest_values[harm]
            li_kpi_labels[harm].text = f"R={v['r']:.3e} V | X={v['x']:.2e} | θ={v['phase']:.1f}°"

        win_s = float(state["lockin"].get("window_s", 15.0))
        amp_series = []
        phase_series = []

        with li_ctrl._lock:
            for key, is_on in li_ctrl.visible.items():
                if not is_on:
                    continue
                pts = list(li_ctrl.buffers[key])
                if not pts:
                    continue
                t_max = pts[-1][0]
                pts_win = [[round(t, 3), val] for t, val in pts if (t_max - t) <= win_s]

                if key.endswith("_phase"):
                    label = key.replace("_phase", " Faza [°]")
                    phase_series.append({
                        "name": label,
                        "type": "line",
                        "showSymbol": False,
                        "lineStyle": {"width": 1.8, "color": LOCKIN_COLORS[key]},
                        "data": pts_win,
                    })
                else:
                    is_ratio = key.startswith("ratio_")
                    label = (
                        "2f / 1f" if key == "ratio_2f_1f"
                        else "3f / 1f" if key == "ratio_3f_1f"
                        else key.replace("_", " ").upper()
                    )
                    amp_series.append({
                        "name": label,
                        "type": "line",
                        "yAxisIndex": 1 if is_ratio else 0,
                        "showSymbol": False,
                        "lineStyle": {"width": 2.0, "color": LOCKIN_COLORS[key]},
                        "data": pts_win,
                    })

        li_amp_chart.options["series"] = amp_series
        li_amp_chart.update()

        li_phase_chart.set_visibility(len(phase_series) > 0)
        if phase_series:
            li_phase_chart.options["series"] = phase_series
            li_phase_chart.update()

    ui.timer(0.15, refresh_lockin_ui)

    # -----------------------------------------------------------------------
    # Logika interfejsu (RF / OSA / Laser)
    # -----------------------------------------------------------------------
    trend_x: list[str] = []
    trend_y: list[float] = []
    rf_ref_peak_hz: list[float | None] = [None]

    def handle_step_data(res: StepResult) -> None:
        peak_hz = res.rf_frep_hz
        peak_dbm = getattr(res, "rf_peak_dbm", None)

        if (peak_hz is None or peak_dbm is None) and res.rf_freq_mhz and res.rf_level_dbm:
            idx_max = max(range(len(res.rf_level_dbm)), key=lambda i: res.rf_level_dbm[i])
            if peak_hz is None:
                peak_hz = float(res.rf_freq_mhz[idx_max]) * 1e6
            if peak_dbm is None:
                peak_dbm = float(res.rf_level_dbm[idx_max])

        if peak_hz is not None:
            rf_peak_freq_lbl.text = f"{peak_hz / 1e6:.4f} MHz"
            if rf_ref_peak_hz[0] is None:
                rf_ref_peak_hz[0] = peak_hz
            drift_khz = (peak_hz - rf_ref_peak_hz[0]) / 1e3
            rf_peak_drift_lbl.text = f"{drift_khz:+.2f} kHz"

        if peak_dbm is not None:
            rf_peak_amp_lbl.text = f"{peak_dbm:.2f} dBm"

        if res.rf_frep_hz is not None:
            trend_x.append(f"{res.elapsed_s:.1f}s")
            trend_y.append(round(res.rf_frep_hz / 1e6, 6))
            trend_chart.options["xAxis"]["data"] = trend_x
            trend_chart.options["series"][0]["data"] = trend_y
            trend_chart.update()

        if res.rf_freq_mhz:
            rf_chart.options["series"][0]["data"] = [
                [float(x), float(y)] for x, y in zip(res.rf_freq_mhz, res.rf_level_dbm)
            ]
            rf_chart.update()

        if res.osa_wl_nm:
            osa_chart.options["series"][0]["data"] = [
                [float(x), float(y)] for x, y in zip(res.osa_wl_nm, res.osa_level_dbm)
            ]
            osa_chart.update()

    def handle_progress(frac: float) -> None:
        progress_bar.value = frac
        progress_lbl.text = f"{int(frac * 100)}%"

    def handle_status_change(new_status: dict[str, bool]) -> None:
        state["connections"].update(new_status)
        render_status_bar.refresh()

    runner = MeasurementOrchestrator(
        on_log=log_box.push,
        on_progress=handle_progress,
        on_step_data=handle_step_data,
        on_status_change=handle_status_change,
    )

    async def choose_dir(dir_inp) -> None:
        loop = asyncio.get_running_loop()
        chosen = await loop.run_in_executor(None, pick_folder_dialog)
        if chosen:
            state["export"]["output_dir"] = chosen
            if dir_inp is not None:
                dir_inp.value = chosen
            render_pipeline.refresh()
            log_box.push(f"[PATH] Wybrano katalog zapisu: {chosen}")

    def select_node(node_id: str) -> None:
        state["selected_node"] = node_id
        render_pipeline.refresh()
        render_inspector.refresh()

    def toggle_device(node_id: str, enabled: bool) -> None:
        state[node_id]["enabled"] = enabled
        render_pipeline.refresh()
        render_inspector.refresh()

    def set_exec_mode(mode: str) -> None:
        state["execution_mode"] = mode
        render_pipeline.refresh()

    def move_detector(index: int, direction: int) -> None:
        order = state["detector_order"]
        new_idx = index + direction
        if 0 <= new_idx < len(order):
            order[index], order[new_idx] = order[new_idx], order[index]
            render_pipeline.refresh()
            log_box.push(f"[ORDER] Nowa kolejność szeregowa: {' -> '.join(d.upper() for d in order)}")

    def set_timing_mode(mode: str) -> None:
        state["schedule"]["timing_mode"] = mode
        render_schedule_panel.refresh()
        render_pipeline.refresh()
        render_inspector.refresh()

    def set_laser_mode(mode: str) -> None:
        state["laser"]["mode"] = mode
        render_pipeline.refresh()
        render_inspector.refresh()

    def set_lockin_ext_ref(enabled: bool) -> None:
        state["lockin"]["ext_ref"] = enabled
        render_pipeline.refresh()
        render_inspector.refresh()
        if li_ctrl.running:
            li_ctrl.request_apply()

    def update_cfg(section: str, key: str, value) -> None:
        state[section][key] = value
        render_pipeline.refresh()

    def toggle_csv_field(key: str, val: bool) -> None:
        state["export"]["csv"][key] = val
        render_pipeline.refresh()

    async def handle_test_lockin() -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, li_ctrl.test_connection)

    async def handle_check_conn() -> None:
        if runner.is_running:
            log_box.push("[TEST] Pomiar w toku - test połączeń zablokowany (OSA obsługuje jedną sesję).")
            return
        log_box.push("[TEST] Sprawdzanie połączeń z aktywnymi urządzeniami...")
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, runner.check_connections, state)
        if state["lockin"]["enabled"]:
            await loop.run_in_executor(None, li_ctrl.test_connection)

    def start_run(simulate: bool) -> None:
        if runner.is_running:
            return
        trend_x.clear()
        trend_y.clear()
        rf_ref_peak_hz[0] = None
        rf_peak_freq_lbl.text = "— MHz"
        rf_peak_amp_lbl.text = "— dBm"
        rf_peak_drift_lbl.text = "— kHz"
        progress_bar.value = 0.0
        progress_lbl.text = "0%"
        asyncio.create_task(runner.run_scenario(state, simulate=simulate))


build_ui()
ui.run(title="LAB - EQ", host="127.0.0.1", port=8085, show=True, reload=False)