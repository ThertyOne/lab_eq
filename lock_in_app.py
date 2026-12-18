"""Niezależna aplikacja NiceGUI do podglądu i testowania Zurich Instruments Lock-In (1f / 2f / 3f).

Uruchomienie:
    python lockin_live_app.py
"""
from __future__ import annotations

import csv
import math
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from nicegui import app, ui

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

SERIES_COLORS = {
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


class LiveLockinController:
    def __init__(self) -> None:
        self.cfg: dict[str, Any] = {
            "host": "localhost",
            "port": 8004,
            "device": "dev2743",
            "interface": "1GbE",
            "sim": False,
            "osc": 0,
            "freq_hz": 2000.0,
            "amp_v": 0.1,
            "output_on": False,
            "tc_s": 0.03,
            "order": 4,
            "rate_hz": 200.0,
            "window_s": 15.0,
            "max_points": 600,
        }

        # Checkboxy wyboru krzywych na wykresach
        self.visible: dict[str, bool] = {
            "1f_r": True,
            "1f_x": False,
            "1f_y": False,
            "1f_phase": False,
            "2f_r": True,
            "2f_x": False,
            "2f_y": False,
            "2f_phase": False,
            "3f_r": True,
            "3f_x": False,
            "3f_y": False,
            "3f_phase": False,
            "ratio_2f_1f": False,
            "ratio_3f_1f": False,
        }

        self.running = False
        self.recording = False
        self.recorded_rows: list[list[Any]] = []
        self.status_text = "Rozłączony"
        self.headroom_ratio = 0.0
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

        # Bufory kołowe danych do rysowania
        self.buffers: dict[str, deque[tuple[float, float]]] = {
            k: deque(maxlen=2000) for k in self.visible
        }

    def _make_driver(self) -> ZiLockin:
        sim_kind = "uhfli" if self.cfg["sim"] else None
        dev = "dev9999" if sim_kind else str(self.cfg["device"]).strip()
        return ZiLockin(
            device=dev,
            host=str(self.cfg["host"]).strip(),
            port=int(self.cfg["port"]),
            interface=self.cfg["interface"] or None,
            max_output_v=1.0,
            safe_exit=True,
            sim_kind=sim_kind,
        )

    def _configure_harmonics(self, lk: ZiLockin) -> None:
        osc = int(self.cfg["osc"])
        lk.set_frequency(osc, float(self.cfg["freq_hz"]))
        lk.configure_output(
            ch=0,
            amplitude_v=float(self.cfg["amp_v"]),
            on=bool(self.cfg["output_on"]),
        )
        for harm, demod in HARMONIC_DEMOD_MAP.items():
            lk.configure_demod(
                demod=demod,
                osc=osc,
                order=int(self.cfg["order"]),
                tc_s=float(self.cfg["tc_s"]),
                rate_hz=float(self.cfg["rate_hz"]),
                harmonic=harm,
                enable=True,
            )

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
                    self.status_text = f"Live: {lk.kind} ({lk.dev}) | 1f/2f/3f"
                    demod_list = list(HARMONIC_DEMOD_MAP.values())
                    last_hr_check = 0.0

                    for chunk in lk.stream(demods=demod_list, chunk_s=0.1, cancel=self._cancel):
                        if self._pending_apply:
                            self._pending_apply = False
                            self._configure_harmonics(lk)

                        if self._pending_autophase is not None:
                            h_target = self._pending_autophase
                            self._pending_autophase = None
                            lk.auto_phase(HARMONIC_DEMOD_MAP[h_target], wait_s=0.4)

                        now = time.monotonic()
                        if now - last_hr_check > 1.0:
                            last_hr_check = now
                            try:
                                self.headroom_ratio = lk.input_headroom(0)["peak_ratio"]
                            except Exception:
                                pass

                        # Bierzemy ostatnią (lub uśrednioną z paczki) próbkę dla płynności wykresu
                        t_ref: float | None = None
                        step_vals: dict[int, dict[str, float]] = {}

                        for harm, demod in HARMONIC_DEMOD_MAP.items():
                            if demod not in chunk or len(chunk[demod]) == 0:
                                continue
                            d = chunk[demod]
                            if t_ref is None:
                                t_ref = float(d.t_s[-1])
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
                                    v1["x"], v1["y"], v1["r"], v1["phase"],
                                    v2["x"], v2["y"], v2["r"], v2["phase"],
                                    v3["x"], v3["y"], v3["r"], v3["phase"],
                                    ratio21, ratio31,
                                ])
            except LockinError as e:
                self.status_text = f"Błąd: {e}"
            except Exception as e:
                self.status_text = f"Błąd nieoczekiwany: {e}"
            finally:
                self.running = False
                if not self.status_text.startswith("Błąd"):
                    self.status_text = "Zatrzymany"

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._cancel.set()

    def request_apply(self) -> None:
        self._pending_apply = True

    def request_autophase(self, harmonic: int) -> None:
        self._pending_autophase = harmonic

    def toggle_recording(self) -> str | None:
        if not self.recording:
            with self._lock:
                self.recorded_rows = []
                self.recording = True
            return None
        with self._lock:
            self.recording = False
            rows = list(self.recorded_rows)
        if not rows:
            return None
        out_dir = BASE_DIR / "pomiary" / "lockin_live"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"lockin_1f2f3f_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([
                "t_s",
                "1f_X_V", "1f_Y_V", "1f_R_V", "1f_phase_deg",
                "2f_X_V", "2f_Y_V", "2f_R_V", "2f_phase_deg",
                "3f_X_V", "3f_Y_V", "3f_R_V", "3f_phase_deg",
                "ratio_2f_1f", "ratio_3f_1f",
            ])
            w.writerows(rows)
        return str(path)


ctrl = LiveLockinController()
app.on_shutdown(ctrl.stop)


@ui.page("/")
def index() -> None:
    ui.dark_mode(True)
    ui.colors(primary="#38bdf8", secondary="#a855f7", accent="#f97316")

    # Górny pasek stanu i sterowania
    with ui.header().classes("items-center justify-between bg-slate-900 border-b border-slate-800 px-6 py-3"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("ssid_chart", size="md").classes("text-sky-400")
            ui.label("Zurich Instruments Lock-In Live (1f / 2f / 3f)").classes("text-lg font-bold tracking-wide")
            status_badge = ui.badge("Rozłączony", color="grey").classes("text-xs px-2 py-1")

        with ui.row().classes("items-center gap-2"):
            hr_label = ui.label("ADC: 0%").classes("text-xs text-slate-400 mr-2")
            ui.button("Start Live", icon="play_arrow", color="positive", on_click=ctrl.start).props("dense")
            ui.button("Stop", icon="stop", color="negative", on_click=ctrl.stop).props("dense")

            def on_rec_click() -> None:
                saved = ctrl.toggle_recording()
                if ctrl.recording:
                    rec_btn.props("color=warning icon=fiber_manual_record")
                    rec_btn.text = "Zapisz CSV (Nagrywanie...)"
                    ui.notify("Rozpoczęto buforowanie 1f/2f/3f do CSV", type="info")
                else:
                    rec_btn.props("color=secondary icon=save")
                    rec_btn.text = "Nagraj CSV"
                    if saved:
                        ui.notify(f"Zapisano: {saved}", type="positive")

            rec_btn = ui.button("Nagraj CSV", icon="save", color="secondary", on_click=on_rec_click).props("dense")

    # Główny układ: lewy panel ustawień i checkboxów | prawy panel wykresów
    with ui.row().classes("w-full no-wrap gap-4 p-4 items-start"):
        # --- LEWA KOLUMNA: Konfiguracja i Checkboxy ---
        with ui.column().classes("w-80 shrink-0 gap-3"):
            with ui.card().classes("w-full bg-slate-900 border border-slate-800 p-3 gap-2"):
                ui.label("Połączenie i generator").classes("text-sm font-semibold text-sky-400")
                with ui.row().classes("w-full gap-2"):
                    ui.input("Device", value=ctrl.cfg["device"]).bind_value(ctrl.cfg, "device").classes("w-28").props("dense outlined")
                    ui.select(["1GbE", "USB"], label="Interfejs", value=ctrl.cfg["interface"]).bind_value(ctrl.cfg, "interface").classes("w-24").props("dense outlined")
                    ui.switch("Sim").bind_value(ctrl.cfg, "sim").props("dense")

                with ui.row().classes("w-full gap-2"):
                    ui.number("Freq [Hz]", value=ctrl.cfg["freq_hz"], format="%.1f").bind_value(ctrl.cfg, "freq_hz").classes("w-36").props("dense outlined")
                    ui.number("Amp [V]", value=ctrl.cfg["amp_v"], step=0.01, format="%.3f").bind_value(ctrl.cfg, "amp_v").classes("w-32").props("dense outlined")

                with ui.row().classes("w-full gap-2 items-center"):
                    ui.number("TC [s]", value=ctrl.cfg["tc_s"], step=0.005, format="%.4f").bind_value(ctrl.cfg, "tc_s").classes("w-28").props("dense outlined")
                    ui.number("Rate [Sa/s]", value=ctrl.cfg["rate_hz"], format="%.0f").bind_value(ctrl.cfg, "rate_hz").classes("w-28").props("dense outlined")

                with ui.row().classes("w-full justify-between items-center pt-1"):
                    ui.switch("Wyjście ON").bind_value(ctrl.cfg, "output_on").props("dense color=orange")
                    ui.button(
                        "Zastosuj w locie",
                        icon="tune",
                        on_click=lambda: (ctrl.request_apply(), ui.notify("Zaktualizowano parametry", type="info")),
                    ).props("dense outline")

            # Karta z checkboxami dla 1f, 2f, 3f i stosunków
            with ui.card().classes("w-full bg-slate-900 border border-slate-800 p-3 gap-2"):
                ui.label("Wybór krzywych na wykresie").classes("text-sm font-semibold text-purple-400")

                for harm in (1, 2, 3):
                    with ui.row().classes("w-full items-center justify-between border-b border-slate-800 pb-1"):
                        ui.label(f"{harm}. harmoniczna ({harm}f)").classes("text-xs font-bold text-slate-300")
                        ui.button(
                            "Auto-phase",
                            on_click=lambda h=harm: (ctrl.request_autophase(h), ui.notify(f"Auto-phase {h}f")),
                        ).props("flat dense size=xs color=sky")

                    with ui.row().classes("w-full gap-2"):
                        ui.checkbox("R [V]").bind_value(ctrl.visible, f"{harm}f_r").props("dense")
                        ui.checkbox("X [V]").bind_value(ctrl.visible, f"{harm}f_x").props("dense")
                        ui.checkbox("Y [V]").bind_value(ctrl.visible, f"{harm}f_y").props("dense")
                        ui.checkbox("Faza [°]").bind_value(ctrl.visible, f"{harm}f_phase").props("dense")

                ui.separator().classes("my-1")
                ui.label("Dodatkowe (normalizacja WMS)").classes("text-xs font-bold text-emerald-400")
                with ui.row().classes("w-full gap-3"):
                    ui.checkbox("Stosunek 2f / 1f").bind_value(ctrl.visible, "ratio_2f_1f").props("dense")
                    ui.checkbox("Stosunek 3f / 1f").bind_value(ctrl.visible, "ratio_3f_1f").props("dense")

                with ui.row().classes("w-full items-center justify-between pt-2"):
                    ui.number("Okno czasu [s]", value=ctrl.cfg["window_s"], min=2, max=120).bind_value(ctrl.cfg, "window_s").classes("w-36").props("dense outlined")
                    ui.button("Wyczyść wykres", icon="delete_sweep", on_click=lambda: [b.clear() for b in ctrl.buffers.values()]).props("flat dense size=sm")

        # --- PRAWA KOLUMNA: Odczyty liczbowe + Wykresy ECharts ---
        with ui.column().classes("flex-1 gap-3"):
            # Karty z bieżącymi wartościami R i Fazy dla 1f, 2f, 3f
            kpi_labels: dict[int, ui.label] = {}
            with ui.row().classes("w-full gap-3"):
                for harm, color_cls in ((1, "text-sky-400"), (2, "text-purple-400"), (3, "text-orange-400")):
                    with ui.card().classes("flex-1 bg-slate-900 border border-slate-800 p-3"):
                        ui.label(f"Demod {HARMONIC_DEMOD_MAP[harm]} — {harm}f").classes(f"text-xs font-semibold {color_cls}")
                        kpi_labels[harm] = ui.label("R = 0.000e+00 V | θ = 0.0°").classes("text-sm font-mono font-bold mt-1")

            # Główny wykres amplitud / składowych [V] oraz stosunków
            amp_chart = ui.echart({
                "animation": False,
                "tooltip": {"trigger": "axis"},
                "legend": {"top": 0, "textStyle": {"color": "#cbd5e1"}},
                "grid": {"left": 65, "right": 65, "top": 38, "bottom": 30},
                "xAxis": {"type": "value", "name": "t [s]", "min": "dataMin", "max": "dataMax"},
                "yAxis": [
                    {"type": "value", "name": "Napięcie [V]", "scale": True},
                    {"type": "value", "name": "Stosunek 2f/1f, 3f/1f", "scale": True, "splitLine": {"show": False}},
                ],
                "series": [],
            }).classes("w-full h-80 bg-slate-900 rounded border border-slate-800 p-2")

            # Dolny wykres fazy [deg] (pokazywany automatycznie, gdy zaznaczony jest którykolwiek checkbox Faza)
            phase_chart = ui.echart({
                "animation": False,
                "tooltip": {"trigger": "axis"},
                "legend": {"top": 0, "textStyle": {"color": "#cbd5e1"}},
                "grid": {"left": 65, "right": 25, "top": 35, "bottom": 30},
                "xAxis": {"type": "value", "name": "t [s]", "min": "dataMin", "max": "dataMax"},
                "yAxis": {"type": "value", "name": "Faza [°]", "min": -180, "max": 180},
                "series": [],
            }).classes("w-full h-56 bg-slate-900 rounded border border-slate-800 p-2")

    # Pętla odświeżania UI co 150 ms
    def refresh_ui() -> None:
        status_badge.text = ctrl.status_text
        status_badge.props(
            f"color={'positive' if ctrl.running else ('negative' if ctrl.status_text.startswith('Błąd') else 'grey')}"
        )
        hr_pct = int(ctrl.headroom_ratio * 100)
        hr_label.text = f"ADC: {hr_pct}%"
        hr_label.classes(replace="text-xs font-bold text-red-400 mr-2" if hr_pct > 90 else "text-xs text-slate-400 mr-2")

        for harm in (1, 2, 3):
            v = ctrl.latest_values[harm]
            kpi_labels[harm].text = f"R = {v['r']:.4e} V  |  X = {v['x']:.3e} V  |  θ = {v['phase']:.1f}°"

        win_s = float(ctrl.cfg.get("window_s", 15.0))
        amp_series = []
        phase_series = []

        with ctrl._lock:
            for key, is_on in ctrl.visible.items():
                if not is_on:
                    continue
                pts = list(ctrl.buffers[key])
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
                        "lineStyle": {"width": 1.8, "color": SERIES_COLORS[key]},
                        "data": pts_win,
                    })
                else:
                    is_ratio = key.startswith("ratio_")
                    label = (
                        "2f / 1f" if key == "ratio_2f_1f"
                        else "3f / 1f" if key == "ratio_3f_1f"
                        else key.replace("_", " ").upper() + " [V]"
                    )
                    amp_series.append({
                        "name": label,
                        "type": "line",
                        "yAxisIndex": 1 if is_ratio else 0,
                        "showSymbol": False,
                        "lineStyle": {"width": 2.0, "color": SERIES_COLORS[key]},
                        "data": pts_win,
                    })

        amp_chart.options["series"] = amp_series
        amp_chart.update()

        phase_chart.set_visibility(len(phase_series) > 0)
        if phase_series:
            phase_chart.options["series"] = phase_series
            phase_chart.update()

    ui.timer(0.15, refresh_ui)


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(title="Lock-In Live 1f/2f/3f", port=8086, reload=False)