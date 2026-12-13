"""CLI do analizatora widma optycznego Yokogawa AQ637x (np. AQ6376).

Przykłady:
  python osa_cli.py --host 192.168.1.60 idn
  python osa_cli.py --host 192.168.1.60 sweep --center 2000 --span 100 --res 0.5 \\
                    --sens MID --ref -20 --csv widmo.csv
  python osa_cli.py --host 192.168.1.60 live --start 1950 --stop 2050 --res 0.2
  python osa_cli.py --host 192.168.1.60 zero          # kalibracja zera [WERYFIKUJ]
  python osa_cli.py --host 127.0.0.1 sweep --center 2010 --span 20   # symulator

Wszystkie długości fal w nm.
"""
import argparse
import sys
import threading

from osa_aq637x import AQ637x, MODEL_SPECS


def apply_setup(osa: AQ637x, a) -> None:
    if a.center is not None and a.span is not None:
        osa.set_center_span(a.center, a.span)
    elif a.start is not None and a.stop is not None:
        osa.set_start_stop(a.start, a.stop)
    if a.ref is not None:
        osa.set_amplitude_window(a.ref, a.scale)
    if a.res is not None:
        osa.set_resolution(a.res)
    if a.sens is not None:
        osa.set_sensitivity(a.sens)
    if a.points is not None:
        osa.set_sweep_points(None if a.points == 0 else a.points)  # 0 => AUTO
    if a.avg is not None:
        osa.set_averaging(a.avg)


def describe(tr) -> str:
    wl, p = tr.peak()
    s = f"{len(tr.level)} pkt, peak: {wl:.3f} nm, {p:.2f} dBm"
    fw = tr.fwhm_nm()
    if fw is not None:
        s += f", FWHM(-3 dB): {fw:.3f} nm"
    sm = tr.smsr_db()
    if sm is not None:
        s += f", SMSR(±1 nm): {sm:.1f} dB"
    return s


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=10001)
    p.add_argument("--model", choices=sorted(MODEL_SPECS), help="domyślnie z *IDN?")
    p.add_argument("cmd", choices=["idn", "sweep", "live", "zero", "align"])
    p.add_argument("--center", type=float, help="nm")
    p.add_argument("--span", type=float, help="nm")
    p.add_argument("--start", type=float, help="nm")
    p.add_argument("--stop", type=float, help="nm")
    p.add_argument("--ref", type=float, help="poziom odniesienia [dBm]")
    p.add_argument("--scale", type=float, default=10.0, help="dB/działkę")
    p.add_argument("--res", type=float, help="rozdzielczość [nm]")
    p.add_argument("--sens", help="NORM_HOLD|NORM_AUTO|NORMAL|MID|HIGH1|HIGH2|HIGH3")
    p.add_argument("--points", type=int, help="liczba punktów, 0 = AUTO")
    p.add_argument("--avg", type=int, help="uśrednianie 1..999")
    p.add_argument("--csv")
    a = p.parse_args()

    with AQ637x(a.host, a.port, model=a.model) as osa:
        if a.cmd == "idn":
            print(osa.idn)
            return 0
        if a.cmd == "zero":
            osa.zero_calibration()
            print("kalibracja zera zakończona")
            return 0
        if a.cmd == "align":
            osa.optical_alignment()
            print("justowanie zakończone")
            return 0

        apply_setup(osa, a)

        if a.cmd == "sweep":
            tr = osa.sweep()
            print(describe(tr))
            if a.csv:
                tr.to_csv(a.csv)
                print("zapisano", a.csv)
            return 0

        import matplotlib.pyplot as plt
        plt.ion()
        fig, ax = plt.subplots()
        line, = ax.plot([], [])
        ax.set_xlabel("Długość fali [nm]")
        ax.set_ylabel("Poziom [dBm]")
        ax.grid(True)
        cancel = threading.Event()
        fig.canvas.mpl_connect("close_event", lambda e: cancel.set())
        try:
            while not cancel.is_set():
                tr = osa.sweep(cancel=cancel)
                line.set_data(tr.wavelength_nm, tr.level)
                ax.set_xlim(tr.wavelength_nm[0], tr.wavelength_nm[-1])
                top = tr.meta["ref_level_dbm"]
                ax.set_ylim(top - 8 * tr.meta["db_per_div"], top)
                ax.set_title(describe(tr), fontsize=9)
                fig.canvas.draw_idle()
                plt.pause(0.01)
        except KeyboardInterrupt:
            pass
        except Exception as e:           # zamknięcie okna w trakcie przemiatania
            if not cancel.is_set():
                raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
