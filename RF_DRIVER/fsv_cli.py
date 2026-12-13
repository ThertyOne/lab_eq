"""CLI do analizatora R&S FSV3000.

Przykłady:
  python fsv_cli.py --ip 192.168.1.50 idn
  python fsv_cli.py --ip 192.168.1.50 sweep --center 1e9 --span 100e6 --ref -20 --range 100 --csv wynik.csv
  python fsv_cli.py --ip 192.168.1.50 live  --start 900e6 --stop 1100e6 --ref -10
  python fsv_cli.py --ip 127.0.0.1 --protocol socket idn      # symulator
"""
import argparse
import sys

from fsv3000 import FSV3000


def apply_setup(fsv: FSV3000, a) -> None:
    if a.center is not None and a.span is not None:
        fsv.set_center_span(a.center, a.span)
    elif a.start is not None and a.stop is not None:
        fsv.set_start_stop(a.start, a.stop)
    if a.ref is not None:
        fsv.set_amplitude_window(a.ref, a.range)
    if a.att is not None:
        fsv.set_attenuation(None if a.att < 0 else a.att)  # <0 => auto
    if a.rbw is not None:
        fsv.set_rbw(a.rbw)
    if a.vbw is not None:
        fsv.set_vbw(a.vbw)
    if a.points is not None:
        fsv.set_sweep_points(a.points)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--ip", required=True)
    p.add_argument("--protocol", default="hislip", choices=["hislip", "vxi11", "socket"])
    p.add_argument("--backend", default="", help="'' auto, '@py' = pyvisa-py")
    p.add_argument("cmd", choices=["idn", "sweep", "live", "track"])
    p.add_argument("--center", type=float)
    p.add_argument("--span", type=float)
    p.add_argument("--start", type=float)
    p.add_argument("--stop", type=float)
    p.add_argument("--ref", type=float, help="poziom odniesienia [dBm]")
    p.add_argument("--range", type=float, default=100.0, help="zakres osi Y [dB]")
    p.add_argument("--att", type=float, help="tłumienie RF [dB], -1 = auto")
    p.add_argument("--rbw", type=float)
    p.add_argument("--vbw", type=float)
    p.add_argument("--points", type=int)
    p.add_argument("--csv")
    a = p.parse_args()

    with FSV3000.from_ip(a.ip, a.protocol, visa_backend=a.backend) as fsv:
        if a.cmd == "idn":
            print(fsv.query("*IDN?"))
            return 0

        apply_setup(fsv, a)

        if a.cmd == "sweep":
            tr = fsv.sweep()
            f0, p0 = tr.peak()
            print(f"{len(tr.level)} pkt, peak: {f0/1e6:.4f} MHz, {p0:.2f} dBm")
            if a.csv:
                tr.to_csv(a.csv)
                print("zapisano", a.csv)
            return 0

        if a.cmd == "track":
            import time
            fsv.write("CALC:MARK1:STAT ON")
            t0 = time.perf_counter()
            try:
                while True:
                    f_hz, p_dbm = fsv.fast_peak()
                    dt = time.perf_counter() - t0
                    print(f"\r[{dt:7.2f} s] f_rep = {f_hz/1e6:.6f} MHz | P = {p_dbm:.2f} dBm   ", end="", flush=True)
            except KeyboardInterrupt:
                print()
            return 0

        # live
        import matplotlib.pyplot as plt
        plt.ion()
        fig, ax = plt.subplots()
        line, = ax.plot([], [], lw=1.2)
        peak_dot, = ax.plot([], [], "ro", markersize=6)
        ax.set_xlabel("Częstotliwość [MHz]")
        ax.set_ylabel("Poziom [dBm]")
        ax.grid(True)
        try:
            while plt.fignum_exists(fig.number):
                tr = fsv.sweep()
                f0, p0 = tr.peak()
                line.set_data(tr.freq_hz / 1e6, tr.level)
                peak_dot.set_data([f0 / 1e6], [p0])
                ax.set_xlim(tr.freq_hz[0] / 1e6, tr.freq_hz[-1] / 1e6)
                top = tr.meta["ref_level_dbm"]
                ax.set_ylim(top - tr.meta["y_range_db"], top)
                ax.set_title(f"Peak (f_rep): {f0/1e6:.6f} MHz | {p0:.2f} dBm | RBW: {tr.meta['rbw_hz']/1e3:.1f} kHz")
                print(f"\rf_rep = {f0/1e6:.6f} MHz | P = {p0:.2f} dBm   ", end="", flush=True)
                fig.canvas.draw_idle()
                plt.pause(0.01)
        except KeyboardInterrupt:
            print()


if __name__ == "__main__":
    sys.exit(main())
