"""Sterownik analizatora widma R&S FSV3000 (SCPI, tryb Spectrum).

Transport: pyvisa. Obsługiwane protokoły LAN (wg R&S "Remote Control via SCPI"):
  - "hislip"  -> TCPIP0::<ip>::hislip0::INSTR   (port 4880, zalecany)
  - "vxi11"   -> TCPIP0::<ip>::inst0::INSTR     (port 111)
  - "socket"  -> TCPIP0::<ip>::5025::SOCKET     (raw socket, bez VISA od NI)

Sterownik nie zawiera żadnego UI, dzięki czemu można go użyć w skryptach,
w scenariuszach pomiarowych i w aplikacji z GUI.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pyvisa


class FsvError(RuntimeError):
    """Błąd zgłoszony przez analizator (kolejka SYST:ERR)."""


@dataclass
class Trace:
    """Jeden przebieg: oś częstotliwości [Hz] i poziom (jednostka w meta['unit'])."""
    freq_hz: np.ndarray
    level: np.ndarray
    meta: dict = field(default_factory=dict)

    def peak(self) -> tuple[float, float]:
        i = int(np.argmax(self.level))
        return float(self.freq_hz[i]), float(self.level[i])

    def to_csv(self, path: str | Path) -> None:
        path = Path(path)
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for k, v in self.meta.items():
                w.writerow([f"# {k}", v])
            w.writerow(["freq_hz", f"level_{self.meta.get('unit', 'dBm')}"])
            w.writerows(zip(self.freq_hz.tolist(), self.level.tolist()))


class FSV3000:
    # Zakresy z datasheetu R&S FSV3007 (zmień dla innych modeli)
    F_MIN_HZ = 10.0
    F_MAX_HZ = 7.5e9

    def __init__(self, resource: str, timeout_ms: int = 10_000, visa_backend: str = ""):
        """resource: pełny napis VISA, np. 'TCPIP0::192.168.1.50::hislip0::INSTR'.
        visa_backend: '' = auto (NI-VISA jeśli jest, inaczej pyvisa-py), '@py' = wymuś pyvisa-py.
        """
        self.resource = resource
        self._default_timeout = timeout_ms
        self._rm = pyvisa.ResourceManager(visa_backend)
        self._inst = None
        self.n_points = 0

    # ------------------------------------------------------------ połączenie
    @classmethod
    def from_ip(cls, ip: str, protocol: str = "hislip", **kw) -> "FSV3000":
        res = {
            "hislip": f"TCPIP0::{ip}::hislip0::INSTR",
            "vxi11": f"TCPIP0::{ip}::inst0::INSTR",
            "socket": f"TCPIP0::{ip}::5025::SOCKET",
        }.get(protocol.lower())
        if res is None:
            raise ValueError("protocol musi być: hislip | vxi11 | socket")
        return cls(res, **kw)

    def connect(self) -> str:
        self._inst = self._rm.open_resource(self.resource)
        self._inst.timeout = self._default_timeout
        self._inst.write_termination = "\n"
        self._inst.read_termination = "\n"
        idn = self.query("*IDN?")
        self.write("FORM REAL,32")      # binarne float32 dla TRAC?
        # self.write("FORM:BORD SWAP")    # little-endian (domyślne dla R&S)
        self.write("INIT:CONT OFF")     # pojedyncze przemiatania, sterowane z PC
        self.check_errors()
        return idn

    def close(self) -> None:
        if self._inst is not None:
            try:
                self._inst.close()
            finally:
                self._inst = None
        self._rm.close()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------ SCPI niskopoziomowo
    def write(self, cmd: str) -> None:
        self._inst.write(cmd)

    def query(self, cmd: str) -> str:
        return self._inst.query(cmd).strip()

    def query_float(self, cmd: str) -> float:
        return float(self.query(cmd))

    def check_errors(self) -> None:
        """Opróżnia kolejkę błędów; rzuca FsvError jeśli coś w niej było."""
        errs = []
        for _ in range(20):
            resp = self.query("SYST:ERR?")
            code = int(resp.split(",", 1)[0])
            if code == 0:
                break
            errs.append(resp)
        if errs:
            raise FsvError("; ".join(errs))

    def reset(self) -> None:
        self.write("*RST")
        self.query("*OPC?")
        self.write("FORM REAL,32")
        # self.write("FORM:BORD SWAP")
        self.write("INIT:CONT OFF")

    # ------------------------------------------------------------ częstotliwość
    def set_center_span(self, center_hz: float, span_hz: float) -> None:
        self._check_freq(center_hz - span_hz / 2, center_hz + span_hz / 2)
        self.write(f"FREQ:CENT {center_hz:.6f}")
        self.write(f"FREQ:SPAN {span_hz:.6f}")
        self.check_errors()

    def set_start_stop(self, start_hz: float, stop_hz: float) -> None:
        self._check_freq(start_hz, stop_hz)
        if stop_hz <= start_hz:
            raise ValueError("stop musi być większy niż start")
        self.write(f"FREQ:STAR {start_hz:.6f}")
        self.write(f"FREQ:STOP {stop_hz:.6f}")
        self.check_errors()

    def get_freq_setup(self) -> dict:
        return {
            "start_hz": self.query_float("FREQ:STAR?"),
            "stop_hz": self.query_float("FREQ:STOP?"),
            "center_hz": self.query_float("FREQ:CENT?"),
            "span_hz": self.query_float("FREQ:SPAN?"),
        }

    def _check_freq(self, lo: float, hi: float) -> None:
        if lo < 0 or hi > self.F_MAX_HZ:
            raise ValueError(
                f"Zakres {lo/1e6:.3f}..{hi/1e6:.3f} MHz poza możliwościami "
                f"przyrządu (0..{self.F_MAX_HZ/1e9:.2f} GHz)")

    # ------------------------------------------------------------ amplituda
    def set_ref_level(self, dbm: float) -> None:
        self.write(f"DISP:WIND:TRAC:Y:RLEV {dbm:.2f}")
        self.check_errors()

    def set_y_range(self, db: float) -> None:
        """Zakres osi Y w dB (np. 100 => od RefLevel w dół o 100 dB)."""
        self.write(f"DISP:WIND:TRAC:Y:SCAL {db:.2f}")
        self.check_errors()

    def set_attenuation(self, db: float | None = None) -> None:
        """db=None => auto; inaczej stałe tłumienie RF (kroki 5 dB bez B25)."""
        if db is None:
            self.write("INP:ATT:AUTO ON")
        else:
            self.write("INP:ATT:AUTO OFF")
            self.write(f"INP:ATT {db:.0f}")
        self.check_errors()

    def set_preamp(self, on: bool) -> None:
        """Wymaga opcji FSV3-B24."""
        self.write(f"INP:GAIN:STAT {'ON' if on else 'OFF'}")
        self.check_errors()

    def set_amplitude_window(self, ref_level_dbm: float, y_range_db: float = 100.0) -> None:
        self.set_ref_level(ref_level_dbm)
        self.set_y_range(y_range_db)

    # ------------------------------------------------------------ pasmo / przemiatanie
    def set_rbw(self, hz: float | None = None) -> None:
        """hz=None => auto."""
        if hz is None:
            self.write("SENS:BAND:RES:AUTO ON")
        else:
            self.write("SENS:BAND:RES:AUTO OFF")
            self.write(f"SENS:BAND:RES {hz:.3f}")
        self.check_errors()

    def set_vbw(self, hz: float | None = None) -> None:
        if hz is None:
            self.write("SENS:BAND:VID:AUTO ON")
        else:
            self.write("SENS:BAND:VID:AUTO OFF")
            self.write(f"SENS:BAND:VID {hz:.3f}")
        self.check_errors()

    def set_sweep_points(self, n: int) -> None:
        if not 101 <= n <= 100_001:
            raise ValueError("liczba punktów: 101..100001 (datasheet)")
        self.write(f"SENS:SWE:POIN {n}")
        self.check_errors()

    def set_sweep_time(self, seconds: float | None = None) -> None:
        if seconds is None:
            self.write("SENS:SWE:TIME:AUTO ON")
        else:
            self.write("SENS:SWE:TIME:AUTO OFF")
            self.write(f"SENS:SWE:TIME {seconds:.6f}")
        self.check_errors()

    def set_detector(self, det: str = "APE") -> None:
        """APE (auto peak), POS, NEG, SAMP, RMS, AVER."""
        self.write(f"SENS:DET {det}")
        self.check_errors()

    def set_trace_mode(self, mode: str = "WRIT") -> None:
        """WRIT | AVER | MAXH | MINH | VIEW."""
        self.write(f"DISP:WIND:TRAC1:MODE {mode}")
        self.check_errors()

    def set_averaging(self, count: int) -> None:
        """Uśrednianie na przebiegu 1 (count <= 1 wyłącza)."""
        if count <= 1:
            self.set_trace_mode("WRIT")
        else:
            self.write(f"SENS:AVER:COUN {count}")
            self.set_trace_mode("AVER")

    # ------------------------------------------------------------ pomiar
    def get_settings(self) -> dict:
        d = self.get_freq_setup()
        d.update({
            "ref_level_dbm": self.query_float("DISP:WIND:TRAC:Y:RLEV?"),
            "y_range_db": self.query_float("DISP:WIND:TRAC:Y:SCAL?"),
            "att_db": self.query_float("INP:ATT?"),
            "rbw_hz": self.query_float("SENS:BAND:RES?"),
            "vbw_hz": self.query_float("SENS:BAND:VID?"),
            "sweep_points": int(self.query_float("SENS:SWE:POIN?")),
            "sweep_time_s": self.query_float("SENS:SWE:TIME?"),
            "unit": "dBm",
        })
        return d

    def sweep(self, trace: int = 1, meta: dict | None = None) -> Trace:
        """Jedno pełne przemiatanie (nieblokujące VISA timeout) i odczyt przebiegu."""
        if meta is None:
            meta = self.get_settings()

        self.write("*CLS")
        self.write("INIT:IMM;*OPC")

        # Czekaj aż bit 0 rejestru Event Status Register (OPC) zmieni się na 1
        import time
        while True:
            if int(self.query("*ESR?")) & 1:
                break
            time.sleep(0.05)

        y = self._inst.query_binary_values(
            f"TRAC? TRACE{trace}", datatype="f", is_big_endian=False,
            container=np.array)
        self.check_errors()
        n = len(y)
        f = np.linspace(meta["start_hz"], meta["stop_hz"], n)
        meta["sweep_points"] = n
        return Trace(freq_hz=f, level=y.astype(float), meta=meta)

    def marker_peak(self, marker: int = 1) -> tuple[float, float]:
        """Ustawia marker na maksimum i zwraca (f_Hz, poziom)."""
        self.write(f"CALC:MARK{marker}:STAT ON")
        self.write(f"CALC:MARK{marker}:MAX")
        self.query("*OPC?")
        return (self.query_float(f"CALC:MARK{marker}:X?"),
                self.query_float(f"CALC:MARK{marker}:Y?"))
    
    def measure_frep(self, marker: int = 1, track: bool = True) -> dict:
        """Wykonuje przemiatanie, mierzy pik markerem i zwraca komplet danych."""
        self.query("INIT:IMM;*OPC?")
        f_hz, p_dbm = self.marker_peak(marker=marker)
        if track:
            # Przesuwa środek okna na aktualny pik, żeby nie zgubić dryfującego f_rep
            self.write(f"FREQ:CENT {f_hz:.6f}")
        data = self.get_settings()
        data.update({
            "f_rep_hz": f_hz,
            "peak_dbm": p_dbm,
        })
        return data

    def fast_peak(self, marker: int = 1) -> tuple[float, float]:
        """Wyzwala skan, ustawia marker na maksimum i zwraca (f_Hz, poziom_dBm)."""
        self.query("INIT:IMM;*OPC?")
        self.write(f"CALC:MARK{marker}:MAX")
        f_hz = self.query_float(f"CALC:MARK{marker}:X?")
        p_dbm = self.query_float(f"CALC:MARK{marker}:Y?")
        return f_hz, p_dbm