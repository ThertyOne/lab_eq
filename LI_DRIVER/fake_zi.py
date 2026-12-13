"""Symulator ziDAQServer (MFLI / UHFLI) do testów bez przyrządu i bez LabOne.

Udaje drzewo węzłów i strumień próbek demodulatora. Mierzony "obiekt" ma rezonans
50 kHz o szerokości 2 kHz (odpowiedź Lorentza) i stałe przesunięcie fazy 20°,
więc sweep częstotliwości daje sensowny wynik.

    from tools.fake_zi import FakeDAQ
    lock = ZiLockin("dev9999", daq=FakeDAQ("MFLI"))
"""
from __future__ import annotations

import fnmatch
import math
import time

import numpy as np

F0, WIDTH, PHASE0_DEG = 50e3, 2e3, 20.0


class FakeDAQ:
    def __init__(self, kind: str = "MFLI", dev: str = "dev9999"):
        self.kind, self.dev = kind.upper(), dev.lower()
        n_dem = 4 if self.kind == "MFLI" else 8
        n_osc = 4 if self.kind == "MFLI" else 2
        self.clockbase = 60e6 if self.kind == "MFLI" else 1.8e9
        d = f"/{self.dev}"
        s: dict[str, object] = {
            f"{d}/features/devtype": self.kind, f"{d}/features/options": "FAKE",
            f"{d}/clockbase": self.clockbase,
        }
        for i in range(n_osc):
            s[f"{d}/oscs/{i}/freq"] = 1000.0
        for i in range(n_dem):
            s.update({f"{d}/demods/{i}/enable": 0, f"{d}/demods/{i}/oscselect": 0,
                      f"{d}/demods/{i}/harmonic": 1, f"{d}/demods/{i}/order": 4,
                      f"{d}/demods/{i}/timeconstant": 0.01, f"{d}/demods/{i}/rate": 1000.0,
                      f"{d}/demods/{i}/phaseshift": 0.0, f"{d}/demods/{i}/sinc": 0,
                      f"{d}/demods/{i}/adcselect": 0, f"{d}/demods/{i}/trigger": 0,
                      f"{d}/demods/{i}/freq": 1000.0, f"{d}/demods/{i}/phaseadjust": 0,
                      f"{d}/demods/{i}/sample": 0})
        n_in = 1 if self.kind == "MFLI" else 2
        for i in range(n_in):
            s.update({f"{d}/sigins/{i}/on": 1, f"{d}/sigins/{i}/ac": 0, f"{d}/sigins/{i}/imp50": 0,
                      f"{d}/sigins/{i}/diff": 0, f"{d}/sigins/{i}/range": 1.0,
                      f"{d}/sigins/{i}/autorange": 0, f"{d}/sigins/{i}/max": 0.3,
                      f"{d}/sigins/{i}/min": -0.3})
        if self.kind == "MFLI":
            s.update({f"{d}/currins/0/on": 0, f"{d}/currins/0/float": 0,
                      f"{d}/currins/0/range": 1e-6, f"{d}/currins/0/autorange": 0})
        out_idx = [0, 1, 2, 3] if self.kind == "MFLI" else list(range(8))
        s.update({f"{d}/sigouts/0/on": 0, f"{d}/sigouts/0/range": 1.0, f"{d}/sigouts/0/offset": 0.0,
                  f"{d}/sigouts/0/imp50": 0, f"{d}/sigouts/0/autorange": 0, f"{d}/sigouts/0/over": 0})
        for i in out_idx:
            s[f"{d}/sigouts/0/amplitudes/{i}"] = 0.0
            s[f"{d}/sigouts/0/enables/{i}"] = 0
        s.update({f"{d}/extrefs/0/enable": 0, f"{d}/extrefs/0/demodselect": 0, f"{d}/extrefs/0/locked": 0})
        self.s = s
        self._sub: set[str] = set()
        self._ticks = 0
        self.rng = np.random.default_rng(1)

    def preset_demo(self, freq: float = 50e3, amp: float = 0.5):
        """Stan startowy do demo: wyjście ON, demod 0 aktywny, szybkie próbkowanie."""
        d = f"/{self.dev}"
        n = 1 if self.kind == "MFLI" else 3
        self.s[f"{d}/oscs/0/freq"] = freq
        self.s[f"{d}/demods/0/freq"] = freq
        self.s[f"{d}/sigouts/0/on"] = 1
        self.s[f"{d}/sigouts/0/amplitudes/{n}"] = amp
        self.s[f"{d}/sigouts/0/enables/{n}"] = 1
        self.s[f"{d}/demods/0/enable"] = 1
        self.s[f"{d}/demods/0/rate"] = 200.0
        self.s[f"{d}/demods/0/timeconstant"] = 0.01

    # ---- węzły
    def connectDevice(self, dev, interface, params=""):
        pass

    def disconnect(self):
        pass

    def sync(self):
        pass

    def _set(self, path, val):
        path = path.lower()
        if path not in self.s:
            raise RuntimeError(f"ZIAPINotFoundException: {path}")
        self.s[path] = val
        d = f"/{self.dev}"
        if path.endswith("/autorange") and path.startswith(f"{d}/sigins"):
            self.s[path.replace("autorange", "range")] = 0.3
        if path.endswith("/phaseadjust"):
            demod = path.split("/")[-2]
            z = self._z(int(demod), noise=False, ignore_shift=True)
            self.s[f"{d}/demods/{demod}/phaseshift"] = math.degrees(math.atan2(z.imag, z.real))
        if "/oscs/" in path and path.endswith("/freq"):
            osc = int(path.split("/")[-2])
            for i in range(sum(1 for k in self.s if k.endswith("/oscselect"))):
                if self.s[f"{d}/demods/{i}/oscselect"] == osc:
                    self.s[f"{d}/demods/{i}/freq"] = val * self.s[f"{d}/demods/{i}/harmonic"]

    def set(self, *args):
        if len(args) == 1:
            for p, v in args[0]:
                self._set(p, v)
        else:
            self._set(args[0], args[1])

    def setInt(self, p, v): self._set(p, int(v))
    def setDouble(self, p, v): self._set(p, float(v))

    def _get(self, p):
        p = p.lower()
        if p not in self.s:
            raise RuntimeError(f"ZIAPINotFoundException: {p}")
        return self.s[p]

    def getInt(self, p): return int(self._get(p))
    def getDouble(self, p): return float(self._get(p))
    def getString(self, p): return str(self._get(p))

    def listNodes(self, pattern, flags=0):
        pat = pattern.lower()
        return sorted(k for k in self.s if fnmatch.fnmatch(k, pat))

    # ---- sygnał
    def _z(self, demod: int, noise: bool = True, ignore_shift: bool = False) -> complex:
        d = f"/{self.dev}"
        osc = self.s[f"{d}/demods/{demod}/oscselect"]
        f = self.s[f"{d}/oscs/{osc}/freq"] * self.s[f"{d}/demods/{demod}/harmonic"]
        out_on = self.s[f"{d}/sigouts/0/on"]
        amp = 0.0
        for k, v in self.s.items():
            if f"{d}/sigouts/0/amplitudes/" in k:
                n = k.rsplit("/", 1)[1]
                if self.s[f"{d}/sigouts/0/enables/{n}"]:
                    amp += v
        amp *= out_on
        h = 1 / (1 + 1j * (f - F0) / WIDTH)
        z = amp * h * np.exp(1j * math.radians(PHASE0_DEG))
        if not ignore_shift:
            z *= np.exp(-1j * math.radians(self.s[f"{d}/demods/{demod}/phaseshift"]))
        if noise:
            tc = self.s[f"{d}/demods/{demod}/timeconstant"]
            sig = 2e-5 / math.sqrt(max(tc, 1e-4) * 100)
            z += complex(self.rng.normal(0, sig), self.rng.normal(0, sig))
        return complex(z)

    def getSample(self, path):
        demod = int(path.lower().split("/demods/")[1].split("/")[0])
        z = self._z(demod)
        f = self.s[f"/{self.dev}/demods/{demod}/freq"]
        return {"timestamp": np.array([self._ticks]), "x": np.array([z.real]), "y": np.array([z.imag]),
                "frequency": np.array([f]), "phase": np.array([0.0])}

    def subscribe(self, path): self._sub.add(path.lower())
    def unsubscribe(self, path): self._sub.discard(path.lower())

    def poll(self, recording_time_s, timeout_ms, flags=0, flat=False):
        time.sleep(recording_time_s)
        out = {}
        for p in self._sub:
            demod = int(p.split("/demods/")[1].split("/")[0])
            if not self.s[f"/{self.dev}/demods/{demod}/enable"]:
                continue
            rate = self.s[f"/{self.dev}/demods/{demod}/rate"]
            n = max(1, int(rate * recording_time_s))
            step = int(self.clockbase / rate)
            ts = self._ticks + step * np.arange(1, n + 1)
            zs = np.array([self._z(demod) for _ in range(n)])
            out[p] = {"timestamp": ts.astype(np.uint64), "x": zs.real, "y": zs.imag,
                      "frequency": np.full(n, self.s[f"/{self.dev}/demods/{demod}/freq"]),
                      "phase": np.zeros(n)}
        self._ticks += int(self.clockbase * recording_time_s)
        return out
