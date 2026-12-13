"""Sterownik lock-inów Zurich Instruments MFLI i UHFLI (LabOne Python API, zhinst-core).

Architektura (wg instrukcji MFLI/UHFLI, rozdz. 2.5-2.7): aplikacja nie rozmawia
z przyrządem bezpośrednio, tylko z LabOne Data Server (TCP, port 8004), który
zarządza przyrządem i rozsyła dane do klientów.

  MFLI : Data Server działa NA przyrządzie. host = adres przyrządu
         ("mf-dev3026", "dev3026" albo IP; USB i LAN działają tak samo).
  UHFLI: Data Server działa NA KOMPUTERZE (instalacja LabOne). host = "localhost",
         interface = "USB" albo "1GbE".

Wszystkie ustawienia to węzły drzewa, np. /dev3026/oscs/0/freq.
Jeden sterownik obsługuje oba przyrządy; różnice (wejście prądowe MFLI,
2 wejścia sygnałowe UHFLI, liczba demodulatorów) są wykrywane z przyrządu.
"""
from __future__ import annotations

import csv
import math
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator


import numpy as np


class LockinError(RuntimeError):
    pass


class LockinCancelled(LockinError):
    pass


# ----------------------------------------------------------------- pomocnicze (czysta matematyka)
def filter_bandwidth_3db(tc_s: float, order: int) -> float:
    """Pasmo -3 dB kaskady 'order' filtrów RC o stałej czasowej tc_s."""
    return math.sqrt(2 ** (1 / order) - 1) / (2 * math.pi * tc_s)


def settling_time(tc_s: float, order: int, residual: float = 0.01) -> float:
    """Czas, po którym odpowiedź skokowa filtra rzędu 'order' zbliży się do wartości
    ustalonej z błędem <= residual (np. 0.01 = 99 %). Odpowiedź kaskady n filtrów RC:
    residual(u) = exp(-u) * sum_{k<n} u^k/k!, u = t/tc."""
    def res(u: float) -> float:
        return math.exp(-u) * sum(u ** k / math.factorial(k) for k in range(order))
    lo, hi = 0.0, 200.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if res(mid) > residual:
            lo = mid
        else:
            hi = mid
    return hi * tc_s


def _scalar(v) -> float:
    return float(np.ravel(v)[0])


# ----------------------------------------------------------------- dane
@dataclass
class LockinData:
    t_s: np.ndarray
    x: np.ndarray
    y: np.ndarray
    frequency_hz: np.ndarray
    meta: dict = field(default_factory=dict)

    @property
    def r(self) -> np.ndarray:
        return np.hypot(self.x, self.y)

    @property
    def phase_deg(self) -> np.ndarray:
        return np.degrees(np.arctan2(self.y, self.x))

    def __len__(self) -> int:
        return len(self.t_s)

    def stats(self) -> dict:
        def ms(a):
            return float(np.mean(a)), float(np.std(a, ddof=1)) if len(a) > 1 else 0.0
        out = {}
        for name, arr in (("x", self.x), ("y", self.y), ("r", self.r), ("phase_deg", self.phase_deg)):
            out[name], out[name + "_std"] = ms(arr)
        out["n"] = len(self)
        return out

    def to_csv(self, path: str | Path) -> None:
        with Path(path).open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for k, v in self.meta.items():
                w.writerow([f"# {k}", v])
            w.writerow(["t_s", "x_V", "y_V", "r_V", "phase_deg", "frequency_Hz"])
            w.writerows(zip(self.t_s.tolist(), self.x.tolist(), self.y.tolist(),
                            self.r.tolist(), self.phase_deg.tolist(), self.frequency_hz.tolist()))


@dataclass
class FreqSweepResult:
    frequency_hz: np.ndarray
    x: np.ndarray
    y: np.ndarray
    x_std: np.ndarray
    y_std: np.ndarray
    meta: dict = field(default_factory=dict)

    @property
    def r(self):
        return np.hypot(self.x, self.y)

    @property
    def phase_deg(self):
        return np.degrees(np.arctan2(self.y, self.x))

    def to_csv(self, path: str | Path) -> None:
        with Path(path).open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for k, v in self.meta.items():
                w.writerow([f"# {k}", v])
            w.writerow(["frequency_Hz", "x_V", "y_V", "r_V", "phase_deg", "x_std", "y_std"])
            w.writerows(zip(self.frequency_hz.tolist(), self.x.tolist(), self.y.tolist(),
                            self.r.tolist(), self.phase_deg.tolist(),
                            self.x_std.tolist(), self.y_std.tolist()))


# ----------------------------------------------------------------- sterownik
DEFAULT_OUT_CHANNEL = {"UHFLI": 3, "MFLI": 1}   # [WERYFIKUJ] indeks mieszacza wyjściowego


class ZiLockin:
    def __init__(self, device: str, host: str = "localhost", port: int = 8004,
                 interface: str = "1GbE", api_level: int = 6, daq=None,
                 out_channel: int | None = None):
        """device: np. 'dev3026'. daq: gotowy obiekt ziDAQServer (lub symulator do testów)."""
        self.dev = device.lower()
        self.host, self.port, self.interface, self.api_level = host, port, interface, api_level
        self.daq = daq
        self.kind = ""
        self.n_demods = 0
        self.n_oscs = 0
        self.clockbase = 0.0
        self.out_channel = out_channel
        self.options = ""

    # ------------------------------------------------------------ połączenie
    def connect(self) -> dict:
        if self.daq is None:
            try:
                import zhinst.core as zi
            except ImportError as e:
                raise LockinError("brak pakietu zhinst-core: pip install zhinst-core") from e
            try:
                self.daq = zi.ziDAQServer(self.host, self.port, self.api_level)
            except Exception as e:
                raise LockinError(
                    f"nie można połączyć z LabOne Data Server {self.host}:{self.port}. "
                    f"UHFLI: uruchom LabOne na tym PC; MFLI: sprawdź adres przyrządu. ({e})") from e
        try:
            self.daq.connectDevice(self.dev, self.interface)
        except Exception:
            pass                                   # może być już połączony; weryfikujemy niżej
        if not self.daq.listNodes(self._p("features/devtype"), 0):
            raise LockinError(
                f"urządzenie {self.dev} niedostępne w Data Server (zła nazwa / interfejs "
                f"'{self.interface}' / zajęte przez inny Data Server?)")
        devtype = self.daq.getString(self._p("features/devtype")).upper()
        self.kind = "UHFLI" if devtype.startswith("UHF") else "MFLI" if devtype.startswith("MF") else devtype
        self.options = self.daq.getString(self._p("features/options"))
        self.n_demods = len(self.daq.listNodes(self._p("demods/*/enable"), 0))
        self.n_oscs = len(self.daq.listNodes(self._p("oscs/*/freq"), 0))
        self.clockbase = float(self.daq.getDouble(self._p("clockbase")))
        # indeks wzmocnienia wyjściowego (amplitudes/n)
        idx = sorted(int(n.rsplit("/", 1)[1]) for n in
                     self.daq.listNodes(self._p("sigouts/0/amplitudes/*"), 0))
        if not idx:
            raise LockinError("brak węzłów sigouts/0/amplitudes/*")
        want = self.out_channel if self.out_channel is not None else DEFAULT_OUT_CHANNEL.get(self.kind, idx[0])
        self.out_channel = want if want in idx else idx[0]
        return self.info()

    def info(self) -> dict:
        return {"device": self.dev, "type": self.kind, "options": self.options,
                "demods": self.n_demods, "oscs": self.n_oscs, "clockbase": self.clockbase,
                "out_channel": self.out_channel,
                "has_current_input": self.kind == "MFLI",
                "n_signal_inputs": 1 if self.kind == "MFLI" else 2}

    def close(self, outputs_off: bool = False) -> None:
        if self.daq is None:
            return
        try:
            if outputs_off:
                self.outputs_off()
        finally:
            try:
                self.daq.disconnect()
            except Exception:
                pass
            self.daq = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------ węzły
    def _p(self, rel: str) -> str:
        return f"/{self.dev}/{rel.lstrip('/')}"

    def set_nodes(self, items: list[tuple[str, float | int | str]]) -> None:
        """Atomowe ustawienie wielu węzłów; ścieżki względne (bez /devXXXX/)."""
        self.daq.set([(self._p(k), v) for k, v in items])
        self.daq.sync()

    def get_double(self, rel: str) -> float:
        return float(self.daq.getDouble(self._p(rel)))

    def get_int(self, rel: str) -> int:
        return int(self.daq.getInt(self._p(rel)))

    def _check_demod(self, d: int) -> None:
        if not 0 <= d < self.n_demods:
            raise ValueError(f"demodulator {d} poza zakresem 0..{self.n_demods - 1}")

    # ------------------------------------------------------------ wejścia
    def configure_signal_input(self, ch: int = 0, range_v: float | None = None, ac: bool = False,
                               imp50: bool = False, diff: bool = False, on: bool = True) -> None:
        """range_v=None => autorange. UHFLI: 2 wejścia (ch 0/1); MFLI: 1."""
        if ch >= self.info()["n_signal_inputs"]:
            raise ValueError(f"{self.kind} nie ma wejścia sygnałowego {ch}")
        items = [(f"sigins/{ch}/on", int(on)), (f"sigins/{ch}/ac", int(ac)),
                 (f"sigins/{ch}/imp50", int(imp50)), (f"sigins/{ch}/diff", int(diff))]
        if range_v is not None:
            items.append((f"sigins/{ch}/range", float(range_v)))
        self.set_nodes(items)
        if range_v is None:
            self.autorange_input(ch)

    def configure_current_input(self, range_a: float | None = None, floating: bool = False,
                                on: bool = True) -> None:
        """Tylko MFLI. UWAGA: przełączenie wejścia napięcie/prąd robi demodulator przez adcselect."""
        if self.kind != "MFLI":
            raise LockinError("wejście prądowe jest tylko w MFLI")
        items = [("currins/0/on", int(on)), ("currins/0/float", int(floating))]
        if range_a is not None:
            items.append(("currins/0/range", float(range_a)))
        self.set_nodes(items)
        if range_a is None:
            self.set_nodes([("currins/0/autorange", 1)])

    def autorange_input(self, ch: int = 0, wait_s: float = 2.0) -> float:
        self.set_nodes([(f"sigins/{ch}/autorange", 1)])
        time.sleep(wait_s)
        return self.get_double(f"sigins/{ch}/range")

    def input_headroom(self, ch: int = 0) -> dict:
        """Znormalizowane min/max sygnału wejściowego (zalecane |.|<0.9, inaczej przesterowanie)."""
        mx, mn = self.get_double(f"sigins/{ch}/max"), self.get_double(f"sigins/{ch}/min")
        peak = max(abs(mx), abs(mn))
        return {"max": mx, "min": mn, "peak": peak, "overload_risk": peak > 0.9,
                "too_small": peak < 0.05}

    # ------------------------------------------------------------ wyjście / oscylator
    def set_frequency(self, osc: int, hz: float) -> float:
        """Ustawia częstotliwość oscylatora; zwraca wartość faktycznie ustawioną."""
        if not 0 <= osc < self.n_oscs:
            raise ValueError(f"oscylator {osc} poza zakresem 0..{self.n_oscs - 1}")
        self.set_nodes([(f"oscs/{osc}/freq", float(hz))])
        return self.get_double(f"oscs/{osc}/freq")

    def configure_output(self, ch: int = 0, amplitude_v: float = 0.0, on: bool = False,
                         range_v: float | None = None, offset_v: float = 0.0,
                         imp50: bool = False) -> None:
        """Amplituda to wartość szczytowa [V] składowej generowanej przez oscylator
        przypisany do demodulatora self.out_channel. range_v=None => autorange."""
        n = self.out_channel
        items = [(f"sigouts/{ch}/imp50", int(imp50)), (f"sigouts/{ch}/offset", float(offset_v)),
                 (f"sigouts/{ch}/enables/{n}", 1), (f"sigouts/{ch}/amplitudes/{n}", float(amplitude_v))]
        if range_v is None:
            items.append((f"sigouts/{ch}/autorange", 1))
        else:
            items.append((f"sigouts/{ch}/range", float(range_v)))
        self.set_nodes(items)
        self.set_nodes([(f"sigouts/{ch}/on", int(on))])

    def output_on(self, on: bool, ch: int = 0) -> None:
        self.set_nodes([(f"sigouts/{ch}/on", int(on))])

    def outputs_off(self) -> None:
        for ch in range(len(self.daq.listNodes(self._p("sigouts/*/on"), 0))):
            self.set_nodes([(f"sigouts/{ch}/on", 0)])

    def output_overloaded(self, ch: int = 0) -> bool:
        return bool(self.get_int(f"sigouts/{ch}/over"))

    # ------------------------------------------------------------ demodulator
    def configure_demod(self, demod: int = 0, osc: int = 0, order: int = 4,
                        tc_s: float = 0.01, rate_hz: float | None = None, harmonic: int = 1,
                        adc: int | None = None, phase_deg: float = 0.0, sinc: bool = False,
                        enable: bool = True) -> dict:
        """rate_hz=None => 10 x pasmo -3 dB filtra (zalecenie 7-10x z instrukcji).
        adc: źródło sygnału (0 = Sig In 1; MFLI: 1 = Curr In 1; UHFLI: 1 = Sig In 2)."""
        self._check_demod(demod)
        if not 1 <= order <= 8:
            raise ValueError("rząd filtra 1..8")
        if tc_s <= 0:
            raise ValueError("stała czasowa musi być > 0")
        bw = filter_bandwidth_3db(tc_s, order)
        rate = 10 * bw if rate_hz is None else rate_hz
        items = [(f"demods/{demod}/oscselect", int(osc)), (f"demods/{demod}/harmonic", int(harmonic)),
                 (f"demods/{demod}/order", int(order)), (f"demods/{demod}/timeconstant", float(tc_s)),
                 (f"demods/{demod}/rate", float(rate)), (f"demods/{demod}/phaseshift", float(phase_deg)),
                 (f"demods/{demod}/sinc", int(sinc)), (f"demods/{demod}/trigger", 0),
                 (f"demods/{demod}/enable", int(enable))]
        if adc is not None:
            items.append((f"demods/{demod}/adcselect", int(adc)))
        self.set_nodes(items)
        return self.demod_settings(demod)

    def demod_settings(self, demod: int = 0) -> dict:
        self._check_demod(demod)
        order = self.get_int(f"demods/{demod}/order")
        tc = self.get_double(f"demods/{demod}/timeconstant")
        return {
            "demod": demod, "enable": self.get_int(f"demods/{demod}/enable"),
            "osc": self.get_int(f"demods/{demod}/oscselect"),
            "harmonic": self.get_int(f"demods/{demod}/harmonic"),
            "order": order, "tc_s": tc, "rate_hz": self.get_double(f"demods/{demod}/rate"),
            "phaseshift_deg": self.get_double(f"demods/{demod}/phaseshift"),
            "adc": self.get_int(f"demods/{demod}/adcselect"),
            "bw3db_hz": filter_bandwidth_3db(tc, order),
            "settle_99_s": settling_time(tc, order, 0.01),
            "frequency_hz": self.get_double(f"demods/{demod}/freq"),
        }

    def auto_phase(self, demod: int = 0, wait_s: float = 1.0) -> float:
        """Przesuwa fazę tak, by sygnał odczytywał 0°; zwraca nowe przesunięcie [deg]."""
        self._check_demod(demod)
        self.set_nodes([(f"demods/{demod}/phaseadjust", 1)])
        time.sleep(wait_s)
        return self.get_double(f"demods/{demod}/phaseshift")

    def set_external_reference(self, enable: bool, demod: int = 0, extref: int = 0) -> None:
        self.set_nodes([(f"extrefs/{extref}/demodselect", int(demod)),
                        (f"extrefs/{extref}/enable", int(enable))])

    def external_reference_locked(self, extref: int = 0) -> bool:
        return bool(self.get_int(f"extrefs/{extref}/locked"))

    # ------------------------------------------------------------ odczyt
    def get_sample(self, demod: int = 0) -> dict:
        """Pojedyncza próbka (X, Y w V; R i faza wyliczone)."""
        self._check_demod(demod)
        s = self.daq.getSample(self._p(f"demods/{demod}/sample"))
        x, y = _scalar(s["x"]), _scalar(s["y"])
        return {"x": x, "y": y, "r": math.hypot(x, y), "phase_deg": math.degrees(math.atan2(y, x)),
                "frequency_hz": _scalar(s["frequency"]), "timestamp_s": _scalar(s["timestamp"]) / self.clockbase}

    def stream(self, demods: list[int] | int = 0, chunk_s: float = 0.2,
               cancel: threading.Event | None = None,
               duration_s: float | None = None) -> Iterator[dict[int, LockinData]]:
        """Generator porcji danych {demod: LockinData}. Działa do cancel.set() lub duration_s.
        Czas t_s liczony jest od pierwszej próbki (zegar przyrządu, nie PC)."""
        demods = [demods] if isinstance(demods, int) else list(demods)
        for d in demods:
            self._check_demod(d)
        paths = {d: self._p(f"demods/{d}/sample") for d in demods}
        for p in paths.values():
            self.daq.subscribe(p)
        self.daq.sync()
        t0 = None
        t_start = time.monotonic()
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    return
                if duration_s is not None and time.monotonic() - t_start >= duration_s:
                    return
                raw = self.daq.poll(chunk_s, 500, 0, True)
                chunk = {}
                for d, p in paths.items():
                    node = raw.get(p) or raw.get(p.lower())
                    if node is None or len(node.get("timestamp", [])) == 0:
                        continue
                    ts = np.asarray(node["timestamp"], dtype=float)
                    if t0 is None:
                        t0 = ts[0]
                    chunk[d] = LockinData(
                        t_s=(ts - t0) / self.clockbase,
                        x=np.asarray(node["x"], dtype=float), y=np.asarray(node["y"], dtype=float),
                        frequency_hz=np.asarray(node["frequency"], dtype=float))
                if chunk:
                    yield chunk
        finally:
            for p in paths.values():
                try:
                    self.daq.unsubscribe(p)
                except Exception:
                    pass

    def acquire(self, duration_s: float, demods: list[int] | int = 0, chunk_s: float = 0.2,
                cancel: threading.Event | None = None, on_chunk=None) -> dict[int, LockinData]:
        """Zbiera dane przez duration_s i zwraca {demod: LockinData}. on_chunk(chunk) -> podgląd/postęp."""
        parts: dict[int, list[LockinData]] = {}
        for chunk in self.stream(demods, chunk_s, cancel, duration_s):
            for d, c in chunk.items():
                parts.setdefault(d, []).append(c)
            if on_chunk:
                on_chunk(chunk)
        if cancel is not None and cancel.is_set():
            raise LockinCancelled("przerwano")
        out = {}
        for d, lst in parts.items():
            out[d] = LockinData(
                t_s=np.concatenate([c.t_s for c in lst]), x=np.concatenate([c.x for c in lst]),
                y=np.concatenate([c.y for c in lst]),
                frequency_hz=np.concatenate([c.frequency_hz for c in lst]),
                meta={**self.demod_settings(d), "device": self.dev, "type": self.kind})
        if not out:
            raise LockinError("brak danych z demodulatora (czy demod jest włączony?)")
        return out

    def measure(self, demod: int = 0, duration_s: float = 1.0, settle_s: float | None = None,
                cancel: threading.Event | None = None) -> dict:
        """Odczekuje ustalenie filtra (domyślnie czas 99 %), potem uśrednia duration_s."""
        s = self.demod_settings(demod)
        wait = s["settle_99_s"] if settle_s is None else settle_s
        t_end = time.monotonic() + wait
        while time.monotonic() < t_end:
            if cancel is not None and cancel.is_set():
                raise LockinCancelled("przerwano")
            time.sleep(min(0.05, t_end - time.monotonic()))
        data = self.acquire(duration_s, demod, cancel=cancel)[demod]
        st = data.stats()
        st["frequency_hz"] = float(np.mean(data.frequency_hz))
        return st

    def frequency_sweep(self, start_hz: float, stop_hz: float, n_points: int, demod: int = 0,
                        osc: int | None = None, log: bool = False, avg_s: float = 0.5,
                        settle_s: float | None = None, cancel: threading.Event | None = None,
                        on_point=None) -> FreqSweepResult:
        """Programowy sweep częstotliwości: ustaw f -> odczekaj ustalenie filtra -> uśrednij."""
        if n_points < 2:
            raise ValueError("n_points >= 2")
        if osc is None:
            osc = self.demod_settings(demod)["osc"]
        freqs = np.geomspace(start_hz, stop_hz, n_points) if log else np.linspace(start_hz, stop_hz, n_points)
        xs, ys, sx, sy, fa = [], [], [], [], []
        for i, f in enumerate(freqs):
            if cancel is not None and cancel.is_set():
                raise LockinCancelled("przerwano")
            self.set_frequency(osc, float(f))
            m = self.measure(demod, avg_s, settle_s, cancel)
            xs.append(m["x"]); ys.append(m["y"]); sx.append(m["x_std"]); sy.append(m["y_std"])
            fa.append(m["frequency_hz"])
            if on_point:
                on_point(i, n_points, float(f), m)
        return FreqSweepResult(np.array(fa), np.array(xs), np.array(ys), np.array(sx), np.array(sy),
                               meta={**self.demod_settings(demod), "device": self.dev, "type": self.kind,
                                     "avg_s": avg_s})
