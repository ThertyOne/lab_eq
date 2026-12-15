"""Sterownik lock-inów Zurich Instruments MFLI i UHFLI oparty na zhinst.toolkit.

Architektura LabOne:
  - UHFLI: LabOne Data Server działa na komputerze PC (host="localhost", interface="USB" lub "1GbE").
  - MFLI : LabOne Data Server działa bezpośrednio na przyrządzie (host="mf-devXXXX" lub IP).
"""
from __future__ import annotations

import csv
import math
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import numpy as np


class LockinError(RuntimeError):
    """Ogólny błąd komunikacji lub konfiguracji przyrządu."""


class LockinSafetyError(LockinError):
    """Naruszenie limitów bezpieczeństwa (np. przekroczone maksymalne napięcie wyjściowe)."""


class LockinCancelled(LockinError):
    """Przerwanie pomiaru przez użytkownika."""


# ----------------------------------------------------------------- matematyka filtrów
def filter_bandwidth_3db(tc_s: float, order: int) -> float:
    """Pasmo -3 dB kaskady 'order' filtrów RC o stałej czasowej tc_s."""
    return math.sqrt(2 ** (1 / order) - 1) / (2 * math.pi * tc_s)


def settling_time(tc_s: float, order: int, residual: float = 0.01) -> float:
    """Czas ustalania odpowiedzi skokowej filtra rzędu 'order' (np. residual=0.01 -> 99%)."""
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


def _scalar(v: Any) -> float:
    return float(np.ravel(v)[0])


# ----------------------------------------------------------------- struktury danych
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
        def ms(a: np.ndarray) -> tuple[float, float]:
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
            w.writerows(
                zip(
                    self.t_s.tolist(),
                    self.x.tolist(),
                    self.y.tolist(),
                    self.r.tolist(),
                    self.phase_deg.tolist(),
                    self.frequency_hz.tolist(),
                )
            )


@dataclass
class FreqSweepResult:
    frequency_hz: np.ndarray
    x: np.ndarray
    y: np.ndarray
    x_std: np.ndarray
    y_std: np.ndarray
    meta: dict = field(default_factory=dict)

    @property
    def r(self) -> np.ndarray:
        return np.hypot(self.x, self.y)

    @property
    def phase_deg(self) -> np.ndarray:
        return np.degrees(np.arctan2(self.y, self.x))

    def to_csv(self, path: str | Path) -> None:
        with Path(path).open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for k, v in self.meta.items():
                w.writerow([f"# {k}", v])
            w.writerow(["frequency_Hz", "x_V", "y_V", "r_V", "phase_deg", "x_std", "y_std"])
            w.writerows(
                zip(
                    self.frequency_hz.tolist(),
                    self.x.tolist(),
                    self.y.tolist(),
                    self.r.tolist(),
                    self.phase_deg.tolist(),
                    self.x_std.tolist(),
                    self.y_std.tolist(),
                )
            )


# ----------------------------------------------------------------- wbudowany symulator offline
class _SimNode:
    def __init__(self, path: str, store: dict[str, Any]):
        self._path = path
        self._store = store

    def __getitem__(self, item: str | int) -> "_SimNode":
        return _SimNode(f"{self._path}/{item}", self._store)

    def __getattr__(self, name: str) -> "_SimNode":
        if name.startswith("_"):
            raise AttributeError(name)
        return _SimNode(f"{self._path}/{name}", self._store)

    def __contains__(self, name: str) -> bool:
        prefix = f"{self._path}/{name}"
        return any(k == prefix or k.startswith(prefix + "/") for k in self._store)

    def __len__(self) -> int:
        indices = set()
        prefix = self._path + "/"
        for k in self._store:
            if k.startswith(prefix):
                part = k[len(prefix):].split("/", 1)[0]
                if part.isdigit():
                    indices.add(int(part))
        return len(indices)

    def __call__(self, value: Any = None) -> Any:
        if value is not None:
            self._store[self._path] = value
            return value
        if self._path.endswith("/sample"):
            f = float(self._store.get("/dev9999/oscs/0/freq", 50e3))
            amp = float(self._store.get("/dev9999/sigouts/0/amplitudes/0", 0.1))
            on = int(self._store.get("/dev9999/sigouts/0/on", 1))
            sig = (amp * 0.5 if on else 1e-6) * math.exp(-((f - 50e3) / 8e3) ** 2)
            noise_x = float(np.random.normal(0, 1e-6))
            noise_y = float(np.random.normal(0, 1e-6))
            phi = math.radians(25.0 - (f - 50e3) * 0.002)
            return {
                "timestamp": np.array([int(time.monotonic() * 60e6)]),
                "x": np.array([sig * math.cos(phi) + noise_x]),
                "y": np.array([sig * math.sin(phi) + noise_y]),
                "frequency": np.array([f]),
            }
        if self._path not in self._store:
            raise KeyError(f"Brak węzła symulatora: {self._path}")
        return self._store[self._path]

    def subscribe(self) -> None:
        self._store.setdefault("_subs", set()).add(self._path)

    def unsubscribe(self) -> None:
        self._store.get("_subs", set()).discard(self._path)

    def __str__(self) -> str:
        return self._path


class _SimTx:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _SimDevice(_SimNode):
    def __init__(self, kind: str = "UHFLI"):
        kind = kind.upper()
        n_demods = 8 if kind == "UHFLI" else 4
        n_oscs = 8 if kind == "UHFLI" else 4
        store: dict[str, Any] = {
            "/dev9999/features/devtype": kind,
            "/dev9999/features/options": "SIM" if kind == "UHFLI" else "MD",
            "/dev9999/clockbase": 1.8e9 if kind == "UHFLI" else 60e6,
            "/dev9999/sigins/0/on": 1,
            "/dev9999/sigins/0/ac": 0,
            "/dev9999/sigins/0/imp50": 0,
            "/dev9999/sigins/0/range": 1.0,
            "/dev9999/sigins/0/autorange": 0,
            "/dev9999/sigins/0/max": 0.25,
            "/dev9999/sigins/0/min": -0.25,
            "/dev9999/sigouts/0/on": 1,
            "/dev9999/sigouts/0/imp50": 0,
            "/dev9999/sigouts/0/offset": 0.0,
            "/dev9999/sigouts/0/range": 1.5,
            "/dev9999/sigouts/0/autorange": 0,
            "/dev9999/sigouts/0/over": 0,
        }
        if kind == "UHFLI":
            store.update({
                "/dev9999/sigins/1/on": 1,
                "/dev9999/sigins/1/ac": 0,
                "/dev9999/sigins/1/imp50": 0,
                "/dev9999/sigins/1/range": 1.0,
                "/dev9999/sigins/1/max": 0.01,
                "/dev9999/sigins/1/min": -0.01,
                "/dev9999/sigouts/1/on": 0,
            })
        else:
            store.update({
                "/dev9999/sigins/0/diff": 0,
                "/dev9999/currins/0/on": 0,
                "/dev9999/currins/0/float": 0,
                "/dev9999/currins/0/range": 1e-3,
                "/dev9999/currins/0/autorange": 0,
            })
        for i in range(n_oscs):
            store[f"/dev9999/oscs/{i}/freq"] = 50e3
        for d in range(n_demods):
            store.update({
                f"/dev9999/demods/{d}/enable": 1 if d == 0 else 0,
                f"/dev9999/demods/{d}/oscselect": 0,
                f"/dev9999/demods/{d}/harmonic": 1,
                f"/dev9999/demods/{d}/order": 4,
                f"/dev9999/demods/{d}/timeconstant": 0.01,
                f"/dev9999/demods/{d}/rate": 1000.0,
                f"/dev9999/demods/{d}/phaseshift": 0.0,
                f"/dev9999/demods/{d}/phaseadjust": 0,
                f"/dev9999/demods/{d}/sinc": 0,
                f"/dev9999/demods/{d}/trigger": 0,
                f"/dev9999/demods/{d}/adcselect": 0,
                f"/dev9999/demods/{d}/freq": 50e3,
            })
        for ch in range(4):
            store[f"/dev9999/sigouts/0/amplitudes/{ch}"] = 0.2 if ch == 0 else 0.0
            store[f"/dev9999/sigouts/0/enables/{ch}"] = 1 if ch == 0 else 0
        super().__init__("/dev9999", store)

    def set_transaction(self) -> _SimTx:
        return _SimTx()


class _SimSession:
    def __init__(self, kind: str = "UHFLI"):
        self.dev = _SimDevice(kind)
        self.devices = {"dev9999": self.dev}

    def connect_device(self, serial: str, interface: str | None = None) -> _SimDevice:
        return self.dev

    def poll(self, recording_time: float = 0.1, *args, **kwargs) -> dict[str, dict]:
        time.sleep(min(recording_time, 0.2))
        out = {}
        cb = float(self.dev._store["/dev9999/clockbase"])
        for path in list(self.dev._store.get("_subs", [])):
            n = max(5, int(recording_time * 200))
            t0 = int(time.monotonic() * cb)
            dt = int(cb / 200)
            s = _SimNode(path, self.dev._store)()
            out[path] = {
                "timestamp": t0 + np.arange(n) * dt,
                "x": np.full(n, s["x"][0]) + np.random.normal(0, 1e-6, n),
                "y": np.full(n, s["y"][0]) + np.random.normal(0, 1e-6, n),
                "frequency": np.full(n, s["frequency"][0]),
            }
        return out

    def disconnect(self) -> None:
        pass


# ----------------------------------------------------------------- główny sterownik
class ZiLockin:
    def __init__(
        self,
        device: str,
        host: str = "localhost",
        port: int = 8004,
        interface: str | None = None,
        out_channel: int | None = None,
        max_output_v: float = 1.0,
        safe_exit: bool = False,
        sim_kind: str | None = None,
    ):
        """
        device: identyfikator przyrządu, np. 'dev2345' (UHFLI) lub 'dev3026' (MFLI).
        host: 'localhost' dla UHFLI lub adres/hostname MFLI (np. 'mf-dev3026').
        interface: 'USB' lub '1GbE' (wymagane dla UHFLI; dla MFLI najlepiej zostawić None).
        max_output_v: twardy limit bezpieczeństwa napięcia wyjściowego [V peak].
        safe_exit: czy automatycznie wyłączyć wyjścia przy zamykaniu połączenia.
        """
        self.dev = device.lower()
        self.host = host
        self.port = port
        self.interface = interface
        self.out_channel = out_channel
        self.max_output_v = float(max_output_v)
        self.safe_exit = safe_exit
        self.sim_kind = sim_kind

        self.session: Any = None
        self.device: Any = None

        self.kind = ""
        self.options = ""
        self.n_demods = 0
        self.n_oscs = 0
        self.n_sigins = 0
        self.n_sigouts = 0
        self.has_current_input = False
        self.has_diff_input = False
        self.has_scope = False
        self.clockbase = 0.0

    # ------------------------------------------------------------ połączenie
    def connect(self) -> dict:
        if self.sim_kind:
            self.session = _SimSession(self.sim_kind)
            self.device = self.session.connect_device(self.dev)
        else:
            try:
                from zhinst.toolkit import Session
            except ImportError as e:
                raise LockinError(
                    "Brak biblioteki zhinst-toolkit. Zainstaluj: pip install zhinst-toolkit"
                ) from e

            try:
                self.session = Session(self.host, self.port)
            except Exception as e:
                raise LockinError(
                    f"Nie można połączyć z LabOne Data Server pod {self.host}:{self.port}. "
                    f"Dla UHFLI uruchom LabOne na tym PC; dla MFLI sprawdź IP/hostname przyrządu. ({e})"
                ) from e

            try:
                if self.dev in self.session.devices:
                    self.device = self.session.devices[self.dev]
                elif self.interface:
                    self.device = self.session.connect_device(self.dev, interface=self.interface)
                else:
                    self.device = self.session.connect_device(self.dev)
            except Exception as e:
                raise LockinError(
                    f"Nie udało się połączyć z urządzeniem '{self.dev}' "
                    f"(interface={self.interface or 'auto'}): {e}"
                ) from e

        # Odczyt możliwości bezpośrednio z drzewa węzłów przyrządu
        devtype = str(self.device.features.devtype()).upper()
        self.kind = "UHFLI" if devtype.startswith("UHF") else "MFLI" if devtype.startswith("MF") else devtype
        self.options = str(self.device.features.options())
        self.clockbase = float(self.device.clockbase())
        self.n_demods = len(self.device.demods)
        self.n_oscs = len(self.device.oscs)
        self.n_sigins = len(self.device.sigins) if "sigins" in self.device else 0
        self.n_sigouts = len(self.device.sigouts) if "sigouts" in self.device else 0
        self.has_current_input = "currins" in self.device
        self.has_diff_input = self.n_sigins > 0 and ("diff" in self.device.sigins[0])
        self.has_scope = "scopes" in self.device and len(self.device.scopes) > 0

        # Weryfikacja kanału mieszacza wyjściowego (domyślnie 0 -> spójny z demod=0)
        n_amp_ch = len(self.device.sigouts[0].amplitudes) if self.n_sigouts > 0 else 0
        if n_amp_ch == 0:
            raise LockinError("Brak kanałów amplitudy w sigouts/0/amplitudes.")
        if self.out_channel is None:
            self.out_channel = 0
        elif not 0 <= self.out_channel < n_amp_ch:
            raise ValueError(f"out_channel={self.out_channel} poza zakresem 0..{n_amp_ch - 1}")

        return self.info()

    def info(self) -> dict:
        return {
            "device": self.dev,
            "type": self.kind,
            "options": self.options,
            "demods": self.n_demods,
            "oscs": self.n_oscs,
            "clockbase_hz": self.clockbase,
            "n_signal_inputs": self.n_sigins,
            "n_signal_outputs": self.n_sigouts,
            "has_current_input": self.has_current_input,
            "has_diff_input": self.has_diff_input,
            "has_scope": self.has_scope,
            "out_channel": self.out_channel,
            "max_output_v": self.max_output_v,
        }

    def close(self, outputs_off: bool | None = None) -> None:
        if self.device is None and self.session is None:
            return
        should_turn_off = self.safe_exit if outputs_off is None else outputs_off
        try:
            if should_turn_off and self.device is not None:
                self.outputs_off()
        finally:
            try:
                if self.session is not None and hasattr(self.session, "disconnect"):
                    self.session.disconnect()
            except Exception:
                pass
            self.device = None
            self.session = None

    def __enter__(self) -> "ZiLockin":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------ walidacje i węzły
    def _check_demod(self, d: int) -> None:
        if not 0 <= d < self.n_demods:
            raise ValueError(f"Demodulator {d} poza zakresem 0..{self.n_demods - 1}")

    def _check_osc(self, osc: int) -> None:
        if not 0 <= osc < self.n_oscs:
            raise ValueError(f"Oscylator {osc} poza zakresem 0..{self.n_oscs - 1}")

    def get_node(self, rel_path: str) -> Any:
        """Odczyt dowolnego węzła po ścieżce względnej, np. 'oscs/0/freq'."""
        return self.device[rel_path.lstrip("/")]()

    def set_node(self, rel_path: str, value: Any) -> Any:
        """Zapis dowolnego węzła po ścieżce względnej."""
        return self.device[rel_path.lstrip("/")](value)

    # ------------------------------------------------------------ wejścia
    def configure_signal_input(
        self,
        ch: int = 0,
        range_v: float | None = None,
        ac: bool = False,
        imp50: bool = False,
        diff: bool = False,
        on: bool = True,
    ) -> dict:
        """Konfiguracja wejścia napięciowego (UHFLI: ch 0..1, MFLI: ch 0). range_v=None -> autorange."""
        if not 0 <= ch < self.n_sigins:
            raise ValueError(f"{self.kind} nie posiada wejścia sygnałowego {ch} (dostępne: 0..{self.n_sigins - 1})")
        if diff and not self.has_diff_input:
            raise LockinError(f"Przyrząd {self.kind} nie obsługuje wejścia różnicowego (diff=True).")

        sigin = self.device.sigins[ch]
        with self.device.set_transaction():
            sigin.on(int(on))
            if "ac" in sigin:
                sigin.ac(int(ac))
            if "imp50" in sigin:
                sigin.imp50(int(imp50))
            if self.has_diff_input:
                sigin.diff(int(diff))
            if range_v is not None:
                if range_v <= 0:
                    raise ValueError("Zakres wejściowy range_v musi być > 0.")
                sigin.range(float(range_v))

        if range_v is None and on:
            self.autorange_input(ch)

        return {
            "ch": ch,
            "on": int(sigin.on()),
            "range_v": float(sigin.range()),
            "ac": int(sigin.ac()) if "ac" in sigin else 0,
            "imp50": int(sigin.imp50()) if "imp50" in sigin else 0,
            "diff": int(sigin.diff()) if self.has_diff_input else 0,
        }

    def configure_current_input(
        self,
        range_a: float | None = None,
        floating: bool = False,
        on: bool = True,
    ) -> dict:
        """Konfiguracja wejścia prądowego (tylko MFLI). Przełączenie w demodulatorze wymaga adc=1."""
        if not self.has_current_input:
            raise LockinError(f"Wejście prądowe jest dostępne tylko w MFLI (wykryto: {self.kind}).")

        currin = self.device.currins[0]
        with self.device.set_transaction():
            currin.on(int(on))
            if "float" in currin:
                currin.float(int(floating))
            if range_a is not None:
                if range_a <= 0:
                    raise ValueError("Zakres prądowy range_a musi być > 0.")
                currin.range(float(range_a))

        if range_a is None and on:
            currin.autorange(1)
            time.sleep(1.5)

        return {
            "on": int(currin.on()),
            "range_a": float(currin.range()),
            "floating": int(currin.float()) if "float" in currin else 0,
        }

    def autorange_input(self, ch: int = 0, wait_s: float = 1.5) -> float:
        if not 0 <= ch < self.n_sigins:
            raise ValueError(f"Nieprawidłowy kanał wejściowy: {ch}")
        self.device.sigins[ch].autorange(1)
        time.sleep(wait_s)
        return float(self.device.sigins[ch].range())

    def input_headroom(self, ch: int = 0) -> dict:
        """Sprawdza wysterowanie przetwornika ADC (bezpiecznie: |peak| < 0.9)."""
        if not 0 <= ch < self.n_sigins:
            raise ValueError(f"Nieprawidłowy kanał wejściowy: {ch}")
        sigin = self.device.sigins[ch]
        mx = float(sigin.max())
        mn = float(sigin.min())
        peak = max(abs(mx), abs(mn))
        return {
            "ch": ch,
            "max": mx,
            "min": mn,
            "peak_ratio": peak,
            "overload_risk": peak > 0.9,
            "too_small": peak < 0.05,
        }

    # ------------------------------------------------------------ wyjście / oscylator
    def set_frequency(self, osc: int, hz: float) -> float:
        """Ustawia częstotliwość oscylatora [Hz] i zwraca wartość faktycznie zatwierdzoną przez sprzęt."""
        self._check_osc(osc)
        if hz < 0:
            raise ValueError("Częstotliwość nie może być ujemna.")
        self.device.oscs[osc].freq(float(hz))
        return float(self.device.oscs[osc].freq())

    def get_output_amplitude(self, ch: int = 0, mix_ch: int | None = None) -> float:
        m = self.out_channel if mix_ch is None else mix_ch
        return float(self.device.sigouts[ch].amplitudes[m]())

    def configure_output(
        self,
        ch: int = 0,
        amplitude_v: float = 0.0,
        on: bool = False,
        range_v: float | None = None,
        offset_v: float = 0.0,
        imp50: bool = False,
        mix_ch: int | None = None,
    ) -> dict:
        """Bezpieczna konfiguracja wyjścia sygnałowego [V peak] z kontrolą max_output_v."""
        if not 0 <= ch < self.n_sigouts:
            raise ValueError(f"Wyjście {ch} poza zakresem 0..{self.n_sigouts - 1}")
        if abs(amplitude_v) > self.max_output_v:
            raise LockinSafetyError(
                f"Żądana amplituda {amplitude_v} V przekracza limit bezpieczeństwa max_output_v={self.max_output_v} V!"
            )
        if abs(offset_v) > self.max_output_v:
            raise LockinSafetyError(
                f"Żądany offset {offset_v} V przekracza limit bezpieczeństwa max_output_v={self.max_output_v} V!"
            )

        m = self.out_channel if mix_ch is None else mix_ch
        sigout = self.device.sigouts[ch]

        if not on:
            sigout.on(0)

        with self.device.set_transaction():
            if "imp50" in sigout:
                sigout.imp50(int(imp50))
            if "offset" in sigout:
                sigout.offset(float(offset_v))
            sigout.enables[m](1)
            sigout.amplitudes[m](float(amplitude_v))
            if range_v is not None:
                sigout.range(float(range_v))

        if range_v is None and "autorange" in sigout:
            sigout.autorange(1)

        if on:
            sigout.on(1)

        # Informacja diagnostyczna: który oscylator steruje tym kanałem wyjściowym
        driven_by_osc = int(self.device.demods[m].oscselect()) if m < self.n_demods else None
        return {
            "ch": ch,
            "on": int(sigout.on()),
            "mix_ch": m,
            "driven_by_osc": driven_by_osc,
            "amplitude_v": float(sigout.amplitudes[m]()),
            "offset_v": float(sigout.offset()) if "offset" in sigout else 0.0,
            "range_v": float(sigout.range()),
            "imp50": int(sigout.imp50()) if "imp50" in sigout else 0,
        }

    def output_on(self, on: bool, ch: int = 0) -> None:
        if not 0 <= ch < self.n_sigouts:
            raise ValueError(f"Wyjście {ch} poza zakresem")
        if on:
            amp = self.get_output_amplitude(ch)
            if abs(amp) > self.max_output_v:
                raise LockinSafetyError(
                    f"Amplituda na wyjściu ({amp} V) przekracza max_output_v={self.max_output_v} V."
                )
        self.device.sigouts[ch].on(int(on))

    def outputs_off(self) -> None:
        """Natychmiast wyłącza wszystkie wyjścia sygnałowe."""
        for ch in range(self.n_sigouts):
            try:
                self.device.sigouts[ch].on(0)
            except Exception:
                pass

    def output_overloaded(self, ch: int = 0) -> bool:
        sigout = self.device.sigouts[ch]
        return bool(int(sigout.over())) if "over" in sigout else False

    # ------------------------------------------------------------ demodulator
    def configure_demod(
        self,
        demod: int = 0,
        osc: int = 0,
        order: int = 4,
        tc_s: float = 0.01,
        rate_hz: float | None = None,
        harmonic: int = 1,
        adc: int | None = None,
        phase_deg: float = 0.0,
        sinc: bool = False,
        enable: bool = True,
    ) -> dict:
        """Konfiguracja demodulatora. rate_hz=None -> 10x pasmo -3 dB filtra."""
        self._check_demod(demod)
        self._check_osc(osc)
        if not 1 <= order <= 8:
            raise ValueError("Rząd filtra musi być w zakresie 1..8.")
        if tc_s <= 0:
            raise ValueError("Stała czasowa tc_s musi być > 0.")
        if harmonic < 1:
            raise ValueError("Harmoniczna musi być >= 1.")

        bw = filter_bandwidth_3db(tc_s, order)
        rate = 10.0 * bw if rate_hz is None else float(rate_hz)

        dm = self.device.demods[demod]
        with self.device.set_transaction():
            dm.oscselect(int(osc))
            dm.harmonic(int(harmonic))
            dm.order(int(order))
            dm.timeconstant(float(tc_s))
            dm.rate(float(rate))
            dm.phaseshift(float(phase_deg))
            if "sinc" in dm:
                dm.sinc(int(sinc))
            if "trigger" in dm:
                dm.trigger(0)
            if adc is not None:
                dm.adcselect(int(adc))
            dm.enable(int(enable))

        return self.demod_settings(demod)

    def demod_settings(self, demod: int = 0) -> dict:
        self._check_demod(demod)
        dm = self.device.demods[demod]
        order = int(dm.order())
        tc = float(dm.timeconstant())
        return {
            "demod": demod,
            "enable": int(dm.enable()),
            "osc": int(dm.oscselect()),
            "harmonic": int(dm.harmonic()),
            "order": order,
            "tc_s": tc,
            "rate_hz": float(dm.rate()),
            "phaseshift_deg": float(dm.phaseshift()),
            "adc": int(dm.adcselect()),
            "bw3db_hz": filter_bandwidth_3db(tc, order),
            "settle_99_s": settling_time(tc, order, 0.01),
            "frequency_hz": float(dm.freq()),
        }

    def auto_phase(self, demod: int = 0, wait_s: float = 0.8) -> float:
        """Automatycznie zeruje składową Y (ustawia fazę odniesienia na 0°)."""
        self._check_demod(demod)
        self.device.demods[demod].phaseadjust(1)
        time.sleep(wait_s)
        return float(self.device.demods[demod].phaseshift())

    def set_external_reference(self, enable: bool, demod: int = 0, extref: int = 0) -> None:
        if "extrefs" not in self.device:
            raise LockinError("Ten przyrząd nie posiada węzła extrefs.")
        with self.device.set_transaction():
            self.device.extrefs[extref].demodselect(int(demod))
            self.device.extrefs[extref].enable(int(enable))

    def external_reference_locked(self, extref: int = 0) -> bool:
        if "extrefs" not in self.device:
            return False
        return bool(int(self.device.extrefs[extref].locked()))

    # ------------------------------------------------------------ odczyt i strumieniowanie
    def get_sample(self, demod: int = 0) -> dict:
        """Pobiera pojedynczą próbkę (X, Y, R, faza, częstotliwość)."""
        self._check_demod(demod)
        s = self.device.demods[demod].sample()
        x, y = _scalar(s["x"]), _scalar(s["y"])
        return {
            "x": x,
            "y": y,
            "r": math.hypot(x, y),
            "phase_deg": math.degrees(math.atan2(y, x)),
            "frequency_hz": _scalar(s["frequency"]),
            "timestamp_s": _scalar(s["timestamp"]) / self.clockbase,
        }

    def stream(
        self,
        demods: list[int] | int = 0,
        chunk_s: float = 0.2,
        cancel: threading.Event | None = None,
        duration_s: float | None = None,
    ) -> Iterator[dict[int, LockinData]]:
        """Generator porcji danych {demod: LockinData} z zegarem sprzętowym przyrządu."""
        demod_list = [demods] if isinstance(demods, int) else list(demods)
        for d in demod_list:
            self._check_demod(d)

        nodes = {d: self.device.demods[d].sample for d in demod_list}
        for node in nodes.values():
            node.subscribe()

        t0: float | None = None
        t_start = time.monotonic()
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    return
                if duration_s is not None and (time.monotonic() - t_start) >= duration_s:
                    return

                raw = self.session.poll(chunk_s)
                chunk: dict[int, LockinData] = {}
                for d, node in nodes.items():
                    path_str = str(node)
                    entry = raw.get(node) or raw.get(path_str) or raw.get(path_str.lower())
                    if entry is None or len(entry.get("timestamp", [])) == 0:
                        continue
                    ts = np.asarray(entry["timestamp"], dtype=float)
                    if t0 is None:
                        t0 = float(ts[0])
                    chunk[d] = LockinData(
                        t_s=(ts - t0) / self.clockbase,
                        x=np.asarray(entry["x"], dtype=float),
                        y=np.asarray(entry["y"], dtype=float),
                        frequency_hz=np.asarray(entry["frequency"], dtype=float),
                    )
                if chunk:
                    yield chunk
        finally:
            for node in nodes.values():
                try:
                    node.unsubscribe()
                except Exception:
                    pass

    def acquire(
        self,
        duration_s: float,
        demods: list[int] | int = 0,
        chunk_s: float = 0.2,
        cancel: threading.Event | None = None,
        on_chunk=None,
    ) -> dict[int, LockinData]:
        """Rejestruje dane przez duration_s sekund."""
        parts: dict[int, list[LockinData]] = {}
        for chunk in self.stream(demods, chunk_s, cancel, duration_s):
            for d, c in chunk.items():
                parts.setdefault(d, []).append(c)
            if on_chunk:
                on_chunk(chunk)

        if cancel is not None and cancel.is_set():
            raise LockinCancelled("Akwizycja przerwana.")

        out: dict[int, LockinData] = {}
        for d, lst in parts.items():
            out[d] = LockinData(
                t_s=np.concatenate([c.t_s for c in lst]),
                x=np.concatenate([c.x for c in lst]),
                y=np.concatenate([c.y for c in lst]),
                frequency_hz=np.concatenate([c.frequency_hz for c in lst]),
                meta={**self.demod_settings(d), "device": self.dev, "type": self.kind},
            )
        if not out:
            raise LockinError("Brak danych z demodulatora (upewnij się, że demodulator jest włączony: enable=1).")
        return out

    def measure(
        self,
        demod: int = 0,
        duration_s: float = 1.0,
        settle_s: float | None = None,
        cancel: threading.Event | None = None,
    ) -> dict:
        """Odczekuje czas ustalania filtra (99%), a następnie uśrednia wynik przez duration_s."""
        s = self.demod_settings(demod)
        wait = s["settle_99_s"] if settle_s is None else settle_s
        t_end = time.monotonic() + wait
        while time.monotonic() < t_end:
            if cancel is not None and cancel.is_set():
                raise LockinCancelled("Pomiar przerwany.")
            time.sleep(min(0.05, max(0.0, t_end - time.monotonic())))

        data = self.acquire(duration_s, demod, cancel=cancel)[demod]
        st = data.stats()
        st["frequency_hz"] = float(np.mean(data.frequency_hz))
        return st

    # ------------------------------------------------------------ sweep częstotliwości
    def frequency_sweep(
        self,
        start_hz: float,
        stop_hz: float,
        n_points: int,
        demod: int = 0,
        osc: int | None = None,
        log: bool = False,
        avg_s: float = 0.5,
        settle_s: float | None = None,
        cancel: threading.Event | None = None,
        on_point=None,
    ) -> FreqSweepResult:
        """Programowy sweep częstotliwości (działa na sprzęcie oraz w symulatorze)."""
        if n_points < 2:
            raise ValueError("n_points musi być >= 2.")
        if osc is None:
            osc = self.demod_settings(demod)["osc"]

        freqs = np.geomspace(start_hz, stop_hz, n_points) if log else np.linspace(start_hz, stop_hz, n_points)
        xs, ys, sx, sy, fa = [], [], [], [], []
        for i, f in enumerate(freqs):
            if cancel is not None and cancel.is_set():
                raise LockinCancelled("Sweep przerwany.")
            self.set_frequency(osc, float(f))
            m = self.measure(demod, avg_s, settle_s, cancel)
            xs.append(m["x"])
            ys.append(m["y"])
            sx.append(m["x_std"])
            sy.append(m["y_std"])
            fa.append(m["frequency_hz"])
            if on_point:
                on_point(i, n_points, float(f), m)

        return FreqSweepResult(
            np.array(fa),
            np.array(xs),
            np.array(ys),
            np.array(sx),
            np.array(sy),
            meta={**self.demod_settings(demod), "device": self.dev, "type": self.kind, "avg_s": avg_s},
        )

    def hw_frequency_sweep(
        self,
        start_hz: float,
        stop_hz: float,
        n_points: int,
        demod: int = 0,
        osc: int | None = None,
        log: bool = False,
        avg_s: float = 0.2,
        cancel: threading.Event | None = None,
    ) -> FreqSweepResult:
        """Szybki sprzętowy sweep za pomocą modułu LabOne Sweeper (session.modules.sweeper)."""
        if self.sim_kind or not hasattr(self.session, "modules"):
            return self.frequency_sweep(start_hz, stop_hz, n_points, demod, osc, log, avg_s, cancel=cancel)

        self._check_demod(demod)
        if osc is None:
            osc = self.demod_settings(demod)["osc"]
        self._check_osc(osc)

        sweeper = self.session.modules.sweeper
        sample_node = self.device.demods[demod].sample

        sweeper.device(self.device)
        sweeper.gridnode(self.device.oscs[osc].freq)
        sweeper.start(float(start_hz))
        sweeper.stop(float(stop_hz))
        sweeper.samplecount(int(n_points))
        sweeper.xmapping(1 if log else 0)
        sweeper.scan(0)
        sweeper.loopcount(1)
        sweeper.bandwidthcontrol(2)  # auto
        sweeper.settling.inaccuracy(0.001)
        sweeper.averaging.tc(15)
        sweeper.averaging.time(float(avg_s))
        sweeper.subscribe(sample_node)

        try:
            sweeper.execute()
            while not sweeper.finished():
                if cancel is not None and cancel.is_set():
                    sweeper.finish()
                    raise LockinCancelled("Sprzętowy sweep przerwany.")
                time.sleep(0.05)
            raw = sweeper.read()
        finally:
            try:
                sweeper.unsubscribe("*")
            except Exception:
                pass

        path_str = str(sample_node)
        node_data = raw.get(sample_node) or raw.get(path_str) or raw.get(path_str.lower())
        if not node_data:
            raise LockinError("Moduł Sweeper nie zwrócił danych.")
        entry = node_data[0][0] if isinstance(node_data[0], list) else node_data[0]

        freqs = np.asarray(entry["frequency"], dtype=float)
        x = np.asarray(entry["x"], dtype=float)
        y = np.asarray(entry["y"], dtype=float)
        sx = np.asarray(entry.get("stddevx", np.zeros_like(x)), dtype=float)
        sy = np.asarray(entry.get("stddevy", np.zeros_like(y)), dtype=float)

        return FreqSweepResult(
            freqs,
            x,
            y,
            sx,
            sy,
            meta={**self.demod_settings(demod), "device": self.dev, "type": self.kind, "mode": "hw_sweeper"},
        )

    # ------------------------------------------------------------ oscyloskop (Scope)
    def capture_scope(self, channel: int = 0, duration_s: float = 0.01) -> tuple[np.ndarray, np.ndarray]:
        """Jednorazowy zrzut przebiegu czasowego z wbudowanego oscyloskopu (Scope)."""
        if not self.has_scope:
            raise LockinError(f"Przyrząd {self.kind} nie udostępnia modułu Scope.")
        scope = self.device.scopes[0]
        with self.device.set_transaction():
            scope.enable(0)
            if "channels" in scope and len(scope.channels) > 0:
                scope.channels[0].inputselect(int(channel))
            scope.single(1)
        scope.enable(1)
        time.sleep(max(0.05, duration_s))
        wave = scope.wave()
        scope.enable(0)
        samples = np.asarray(wave[0]["wave"], dtype=float).ravel()
        dt = float(wave[0].get("dt", 1.0 / self.clockbase))
        t = np.arange(len(samples)) * dt
        return t, samples