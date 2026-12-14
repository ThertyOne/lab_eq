"""app.py — Warstwa wizualna (GUI) Laser Lab Orchestrator.

Cała logika pomiarowa, wątkowanie i komunikacja ze sprzętem znajdują się w:
    orchestrator.py
"""
from __future__ import annotations

import asyncio
import tkinter as tk
from tkinter import filedialog
from nicegui import ui

from orchestrator import MeasurementOrchestrator, StepResult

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
        "enabled": False,
        "interval_s": 1.0,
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
    "lockin": ("Lock-in Amplifier (WIP)", "tune", "orange"),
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
                def status_chip(key: str, label: str, wip: bool = False):
                    connected = state["connections"][key]
                    if wip:
                        color, dot, text = "warning", "text-amber-400", "WORK IN PROGRESS"
                    elif connected:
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
                status_chip("lockin", "Lock-in", wip=True)
                ui.button(
                    "Testuj połączenia",
                    icon="sync",
                    on_click=lambda: handle_check_conn(),
                ).props("dense outline color=sky-4")

        render_status_bar()

    # -----------------------------------------------------------------------
    # Główny obszar roboczy: Lewa kolumna (Pipeline + Wykres/Log) | Prawa (Harmonogram + Inspektor + CSV)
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
                        wip: bool = False,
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

                                    if wip:
                                        ui.badge("WIP", color="warning").classes("text-[9px]")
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

                    lockin_dt = f"co {state['lockin']['interval_s']}s | " if per_dev else ""
                    lockin_sum = f"{lockin_dt}Work in Progress"

                    with ui.column().classes("w-full items-center gap-1 py-1"):
                        node_card("laser", "[1] STEROWNIK LASERA", "Thorlabs CLD1015", laser_sum, "bolt", "blue")

                        ui.icon("south", size="18px").classes("text-slate-500")
                        ui.label(step_caption).classes("text-[11px] text-slate-400 -mt-1")

                        det_cards = {
                            "rf": ("ANALIZATOR RF", "R&S FSV3007", rf_sum, "graphic_eq", "emerald", False),
                            "osa": ("ANALIZATOR OSA", "Yokogawa AQ637x", osa_sum, "waves", "purple", False),
                            "lockin": ("LOCK-IN AMP", "Work in Progress", lockin_sum, "tune", "orange", True),
                        }
                        order = state["detector_order"]

                        if state["execution_mode"] == "parallel":
                            with ui.row().classes("w-full justify-center items-stretch gap-3 my-1"):
                                for idx_d, dev_id in enumerate(order):
                                    t_lbl, sub, sm, ic, acc, is_wip = det_cards[dev_id]
                                    node_card(dev_id, f"[{idx_d + 2}] {t_lbl}", sub, sm, ic, acc, wip=is_wip)
                        else:
                            with ui.column().classes("w-full max-w-md items-center gap-1 my-1"):
                                for idx_d, dev_id in enumerate(order):
                                    if idx_d > 0:
                                        ui.icon("south", size="16px").classes("text-slate-500")
                                    t_lbl, sub, sm, ic, acc, is_wip = det_cards[dev_id]
                                    node_card(
                                        dev_id,
                                        f"[{idx_d + 2}] {t_lbl}",
                                        sub,
                                        sm,
                                        ic,
                                        acc,
                                        wip=is_wip,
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

            # 2. PODGLĄD WYKRESU + BLOCZEK PIKU RF + STEROWANIE I LOGI
            with ui.card().classes("w-full bg-slate-900 border border-slate-700 p-4"):
                with ui.row().classes("w-full items-center justify-between mb-2"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("monitoring", size="22px").classes("text-emerald-400")
                        ui.label("2. Podgląd pomiaru").classes("text-base font-semibold text-slate-100")

                    with ui.tabs().props("dense") as tabs:
                        tab_rf = ui.tab("Widmo RF (FSV3007)")
                        tab_osa = ui.tab("Widmo OSA (AQ637x)")
                        tab_trend = ui.tab("Przebieg f_rep")

                # Wiersz: Wykres po lewej (flex-1) + Bloczek danych piku RF po prawej (w-60)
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
                        with ui.column().classes("w-full items-center p-3 bg-slate-950 rounded border border-amber-500/40"):
                            ui.icon("construction", size="32px").classes("text-amber-400")
                            ui.label("WORK IN PROGRESS").classes("text-sm font-bold text-amber-300")
                            if per_dev:
                                ui.number("Interwał pomiaru Lock-in Δt [s]", value=state["lockin"]["interval_s"], step=0.5, min=0.1,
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

                with ui.expansion("Lock-in Amplifier (Work in Progress)", icon="tune", value=False).classes(
                    "w-full bg-slate-800/50 rounded border border-slate-700"
                ):
                    with ui.column().classes("p-2 gap-1"):
                        ui.label("Work in Progress").classes("text-xs text-amber-300")
                        csv_checkbox("lockin_x_v", "Sygnał X [V] (WIP)")
                        csv_checkbox("lockin_y_v", "Sygnał Y [V] (WIP)")

    # -----------------------------------------------------------------------
    # Logika interfejsu
    # -----------------------------------------------------------------------
    trend_x: list[str] = []
    trend_y: list[float] = []
    rf_ref_peak_hz: list[float | None] = [None]

    def handle_step_data(res: StepResult) -> None:
        # Aktualizacja bocznego bloczka z pikiem RF (częstotliwość + amplituda + dryf)
        peak_hz = res.rf_frep_hz
        peak_dbm = getattr(res, "rf_peak_dbm", None)

        # Fallback: jeśli brak bezpośredniego f_rep/peak_dbm (np. tryb trace), wyznacz maksimum z widma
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

    def update_cfg(section: str, key: str, value) -> None:
        state[section][key] = value
        render_pipeline.refresh()

    def toggle_csv_field(key: str, val: bool) -> None:
        state["export"]["csv"][key] = val
        render_pipeline.refresh()

    async def handle_check_conn() -> None:
        if runner.is_running:
            log_box.push("[TEST] Pomiar w toku - test połączeń zablokowany (OSA obsługuje jedną sesję).")
            return
        log_box.push("[TEST] Sprawdzanie połączeń z aktywnymi urządzeniami...")
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, runner.check_connections, state)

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