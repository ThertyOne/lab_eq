"""CLI do lock-inów Zurich Instruments (MFLI / UHFLI) oparte na zhinst.toolkit.

Przykłady:
  # 1. Test offline na symulatorze:
  python zi_cli.py --sim uhfli info
  python zi_cli.py --sim mfli get

  # 2. Prawdziwy UHFLI (Data Server na PC):
  python zi_cli.py --host localhost --device dev2345 --interface USB info

  # 3. Prawdziwy MFLI (Data Server na przyrządzie):
  python zi_cli.py --host mf-dev3026 --device dev3026 info

  # 4. Konfiguracja i pomiar:
  python zi_cli.py --host localhost --device dev2345 setup --freq 50e3 --amp 0.2 --out on --tc 0.01
  python zi_cli.py --host localhost --device dev2345 headroom
  python zi_cli.py --host localhost --device dev2345 get
  python zi_cli.py --host localhost --device dev2345 fsweep --start 40e3 --stop 60e3 --points 41 --hw --csv sweep.csv
  python zi_cli.py --host localhost --device dev2345 off
"""
import argparse
import sys
import threading
from collections import deque

import numpy as np

from zi_lockin import LockinError, ZiLockin


def make_lockin(a) -> ZiLockin:
    device = "dev9999" if a.sim else a.device
    if not device:
        sys.exit("Podaj --device (np. dev2345) albo --sim mfli|uhfli")
    return ZiLockin(
        device=device,
        host=a.host,
        port=a.port,
        interface=a.interface,
        out_channel=a.out_ch,
        max_output_v=a.max_amp,
        safe_exit=a.safe_exit,
        sim_kind=a.sim,
    )


def cmd_setup(lk: ZiLockin, a) -> None:
    if any(v is not None for v in (a.range, a.input)) or a.ac or a.imp50 or a.diff:
        rng = None if (a.range is None or a.range == "auto") else float(a.range)
        if a.input == "current":
            res = lk.configure_current_input(rng)
            print("wejście prądowe:", res)
        else:
            res = lk.configure_signal_input(0, rng, ac=a.ac, imp50=a.imp50, diff=a.diff)
            print("wejście napięciowe:", res)

    if a.freq is not None:
        print(f"częstotliwość (osc {a.osc}): {lk.set_frequency(a.osc, a.freq):.3f} Hz")

    if a.amp is not None or a.out is not None:
        cur_on = (a.out == "on") if a.out is not None else bool(lk.get_node("sigouts/0/on"))
        cur_amp = a.amp if a.amp is not None else lk.get_output_amplitude(0)
        out_info = lk.configure_output(0, amplitude_v=cur_amp, on=cur_on, imp50=a.out_imp50)
        print("wyjście:", out_info)

    if any(v is not None for v in (a.tc, a.order, a.rate)) or a.input is not None:
        adc = None
        if a.input is not None:
            adc = 1 if a.input == "current" else 0
        st = lk.configure_demod(
            a.demod,
            osc=a.osc,
            order=a.order or 4,
            tc_s=a.tc or 0.01,
            rate_hz=a.rate,
            adc=adc,
        )
        print("demodulator:", {k: (round(v, 5) if isinstance(v, float) else v) for k, v in st.items()})


def save_png(path: str, title: str, series, xlabel: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axs = plt.subplots(len(series), 1, sharex=True, figsize=(7, 2.6 * len(series)))
    axs = np.atleast_1d(axs)
    for ax, (label, x, y) in zip(axs, series):
        ax.plot(x, y)
        ax.set_ylabel(label)
        ax.grid(True)
    axs[-1].set_xlabel(xlabel)
    axs[0].set_title(title)
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    print("zapisano", path)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--host", default="localhost", help="localhost (UHFLI) lub adres MFLI (np. mf-dev3026)")
    p.add_argument("--port", type=int, default=8004)
    p.add_argument("--device", help="np. dev2345 lub dev3026")
    p.add_argument("--interface", default=None, help="USB | 1GbE (opcjonalne; przydatne dla UHFLI)")
    p.add_argument("--sim", choices=["mfli", "uhfli"], help="symulator offline zamiast sprzętu")
    p.add_argument("--out-ch", type=int, help="indeks mieszacza wyjściowego (domyślnie 0)")
    p.add_argument("--max-amp", type=float, default=1.0, help="limit bezpieczeństwa wyjścia [V peak] (domyślnie 1.0)")
    p.add_argument("--safe-exit", action="store_true", help="wyłącz wyjścia przy zamykaniu programu")

    p.add_argument(
        "cmd",
        choices=["info", "headroom", "setup", "get", "acquire", "live", "fsweep", "autophase", "off"],
    )
    p.add_argument("--demod", type=int, default=0)
    p.add_argument("--osc", type=int, default=0)
    p.add_argument("--freq", type=float, help="częstotliwość [Hz]")
    p.add_argument("--amp", type=float, help="amplituda wyjścia [V peak]")
    p.add_argument("--out", choices=["on", "off"])
    p.add_argument("--out-imp50", action="store_true")
    p.add_argument("--tc", type=float, help="stała czasowa [s]")
    p.add_argument("--order", type=int, help="rząd filtra 1..8")
    p.add_argument("--rate", type=float, help="częstotliwość próbkowania demodulatora [Sa/s]")
    p.add_argument("--range", help="zakres wejścia [V lub A] albo 'auto'")
    p.add_argument("--input", choices=["voltage", "current"], help="źródło sygnału (current tylko MFLI)")
    p.add_argument("--ac", action="store_true")
    p.add_argument("--imp50", action="store_true")
    p.add_argument("--diff", action="store_true", help="wejście różnicowe (tylko MFLI)")
    p.add_argument("--duration", type=float, default=5.0)
    p.add_argument("--start", type=float)
    p.add_argument("--stop", type=float)
    p.add_argument("--points", type=int, default=21)
    p.add_argument("--log", action="store_true")
    p.add_argument("--avg", type=float, default=0.3, help="czas uśredniania na punkt [s]")
    p.add_argument("--hw", action="store_true", help="użyj sprzętowego modułu LabOne Sweeper")
    p.add_argument("--csv")
    p.add_argument("--png")
    a = p.parse_args()

    try:
        with make_lockin(a) as lk:
            if a.cmd == "info":
                for k, v in lk.info().items():
                    print(f"{k:>20}: {v}")
                for d in range(lk.n_demods):
                    s = lk.demod_settings(d)
                    if s["enable"]:
                        print(f"demod {d}:", {k: (round(v, 5) if isinstance(v, float) else v) for k, v in s.items()})
                return 0

            if a.cmd == "headroom":
                for ch in range(lk.n_sigins):
                    print(f"Sig In {ch}:", lk.input_headroom(ch))
                print("Out 0 overload:", lk.output_overloaded(0))
                return 0

            if a.cmd == "off":
                lk.outputs_off()
                print("wyjścia wyłączone")
                return 0

            if a.cmd == "setup":
                cmd_setup(lk, a)
                return 0

            if a.cmd == "autophase":
                print(f"przesunięcie fazy: {lk.auto_phase(a.demod):.3f}°")
                return 0

            if a.cmd == "get":
                s = lk.get_sample(a.demod)
                print(
                    f"X={s['x']:.6e} V  Y={s['y']:.6e} V  R={s['r']:.6e} V  "
                    f"θ={s['phase_deg']:.3f}°  f={s['frequency_hz']:.3f} Hz"
                )
                return 0

            if a.cmd == "acquire":
                d = lk.acquire(a.duration, a.demod)[a.demod]
                st = d.stats()
                print(
                    f"{st['n']} próbek: R={st['r']:.6e}±{st['r_std']:.1e} V, "
                    f"θ={st['phase_deg']:.3f}±{st['phase_deg_std']:.3f}°"
                )
                if a.csv:
                    d.to_csv(a.csv)
                    print("zapisano", a.csv)
                if a.png:
                    save_png(
                        a.png,
                        f"{lk.dev} demod {a.demod}",
                        [("R [V]", d.t_s, d.r), ("faza [deg]", d.t_s, d.phase_deg)],
                        "t [s]",
                    )
                return 0

            if a.cmd == "fsweep":
                if a.start is None or a.stop is None:
                    sys.exit("fsweep wymaga --start i --stop")
                if a.hw:
                    res = lk.hw_frequency_sweep(a.start, a.stop, a.points, a.demod, a.osc, a.log, a.avg)
                else:
                    res = lk.frequency_sweep(
                        a.start,
                        a.stop,
                        a.points,
                        a.demod,
                        a.osc,
                        a.log,
                        a.avg,
                        on_point=lambda i, n, f, m: print(
                            f"[{i + 1}/{n}] {f:12.2f} Hz  R={np.hypot(m['x'], m['y']):.4e} V",
                            flush=True,
                        ),
                    )
                k = int(np.argmax(res.r))
                print(f"maksimum R={res.r[k]:.4e} V przy {res.frequency_hz[k]:.2f} Hz")
                if a.csv:
                    res.to_csv(a.csv)
                    print("zapisano", a.csv)
                if a.png:
                    save_png(
                        a.png,
                        f"sweep {lk.dev}",
                        [("R [V]", res.frequency_hz, res.r), ("faza [deg]", res.frequency_hz, res.phase_deg)],
                        "f [Hz]",
                    )
                return 0

            # live
            import matplotlib.pyplot as plt
            plt.ion()
            fig, (ax1, ax2) = plt.subplots(2, 1, sharex=True)
            l1, = ax1.plot([], [])
            l2, = ax2.plot([], [])
            ax1.set_ylabel("R [V]")
            ax2.set_ylabel("faza [deg]")
            ax2.set_xlabel("t [s]")
            ax1.grid(True)
            ax2.grid(True)
            T, R, TH = deque(maxlen=20000), deque(maxlen=20000), deque(maxlen=20000)
            cancel = threading.Event()
            fig.canvas.mpl_connect("close_event", lambda e: cancel.set())
            for chunk in lk.stream(a.demod, 0.1, cancel):
                c = chunk[a.demod]
                T.extend(c.t_s)
                R.extend(c.r)
                TH.extend(c.phase_deg)
                l1.set_data(T, R)
                l2.set_data(T, TH)
                for ax in (ax1, ax2):
                    ax.relim()
                    ax.autoscale_view()
                ax1.set_title(f"R={R[-1]:.4e} V  θ={TH[-1]:.2f}°", fontsize=9)
                fig.canvas.draw_idle()
                plt.pause(0.001)
            return 0

    except LockinError as e:
        print("BŁĄD:", e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nPrzerwano przez użytkownika.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())