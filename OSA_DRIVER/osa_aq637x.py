"""Sterownik analizatorów widma optycznego Yokogawa AQ6370-series (AQ6370D, AQ6373B, AQ6375B, AQ6376 itp.).
 
Transport: surowe gniazdo TCP, port 10001 (bez VISA). Po połączeniu przyrząd
wymaga krótkiego logowania:
    >>  OPEN "anonymous"
    <<  AUTHENTICATE CRAM-MD5.
    >>  <hasło, dla anonymous dowolne, np. spacja>
    <<  READY
 
Zweryfikowano z instrukcją zdalnego sterowania Yokogawa (OSA_REMOT.pdf).
Wartości długości fali przyrząd podaje w metrach; sterownik przelicza na nm.
"""
from __future__ import annotations
 
import csv
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
 
import numpy as np
 
 
class OsaError(RuntimeError):
    """Błąd zgłoszony przez przyrząd lub błąd komunikacji."""
 
 
class OsaCancelled(OsaError):
    """Pomiar przerwany przez użytkownika."""
 
 
# Parametry modeli wg datasheetu (bulletin AQ6370SR-20EN)
MODEL_SPECS = {
    "AQ6370D": dict(wl=(600, 1700), span=(0.1, 1100), points=(101, 50001),
                    res=[0.02, 0.05, 0.1, 0.2, 0.5, 1, 2]),
    "AQ6373B": dict(wl=(350, 1200), span=(0.5, 850), points=(101, 50001),
                    res=[0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10]),
    "AQ6374": dict(wl=(350, 1750), span=(0.5, 1400), points=(101, 100001),
                   res=[0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10]),
    "AQ6375B": dict(wl=(1200, 2400), span=(0.5, 1200), points=(101, 50001),
                    res=[0.05, 0.1, 0.2, 0.5, 1, 2]),
    "AQ6376": dict(wl=(1500, 3400), span=(0.5, 1900), points=(101, 50001),
                   res=[0.1, 0.2, 0.5, 1, 2]),
    "AQ6377": dict(wl=(1900, 5500), span=(1.0, 3600), points=(101, 50001),
                   res=[0.2, 0.5, 1, 2, 5]),
}
 
# nazwy przyjazne -> mnemonik SCPI dla :SENSe:SENSe
SENSITIVITY = {
    "NORM_HOLD": "NHLD", "NHLD": "NHLD",
    "NORM_AUTO": "NAUT", "NAUT": "NAUT",
    "NORMAL": "NORMal", "NORM": "NORMal",
    "MID": "MID", "HIGH1": "HIGH1", "HIGH2": "HIGH2", "HIGH3": "HIGH3",
}
 
 
def _num(s: str) -> float:
    """Parsuje odpowiedź liczbową ('+1.55E-006', '-20.0DBM' itd.)."""
    s = s.strip().upper()
    for suf in ("DBM", "DB", "NM", "M", "W"):
        if s.endswith(suf) and len(s) > len(suf) and (s[-len(suf) - 1].isdigit() or s[-len(suf) - 1] == "."):
            s = s[: -len(suf)]
            break
    return float(s)
 
 
@dataclass
class OsaTrace:
    wavelength_nm: np.ndarray
    level: np.ndarray                 # dBm (przy skali log)
    meta: dict = field(default_factory=dict)
 
    def peak(self) -> tuple[float, float]:
        i = int(np.argmax(self.level))
        return float(self.wavelength_nm[i]), float(self.level[i])
 
    def fwhm_nm(self) -> float | None:
        """Szerokość -3 dB głównego piku (interpolacja liniowa); None jeśli nie da się wyznaczyć."""
        x, y = self.wavelength_nm, self.level
        i = int(np.argmax(y))
        half = y[i] - 3.0
        left = right = None
        for k in range(i, 0, -1):
            if y[k - 1] < half <= y[k]:
                left = x[k - 1] + (half - y[k - 1]) * (x[k] - x[k - 1]) / (y[k] - y[k - 1])
                break
        for k in range(i, len(y) - 1):
            if y[k + 1] < half <= y[k]:
                right = x[k] + (half - y[k]) * (x[k + 1] - x[k]) / (y[k + 1] - y[k])
                break
        return None if left is None or right is None else float(right - left)
 
    def smsr_db(self, exclude_nm: float = 1.0) -> float | None:
        """Prosty SMSR: pik główny minus najwyższy punkt poza ±exclude_nm od piku."""
        x, y = self.wavelength_nm, self.level
        i = int(np.argmax(y))
        mask = np.abs(x - x[i]) > exclude_nm
        if not mask.any():
            return None
        return float(y[i] - y[mask].max())
 
    def to_csv(self, path: str | Path) -> None:
        with Path(path).open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for k, v in self.meta.items():
                w.writerow([f"# {k}", v])
            w.writerow(["wavelength_nm", f"level_{self.meta.get('unit', 'dBm')}"])
            w.writerows(zip(self.wavelength_nm.tolist(), self.level.tolist()))
 
 
class AQ637x:
    def __init__(self, host: str, port: int = 10001, model: str | None = None,
                 timeout_s: float = 10.0, user: str = "anonymous", password: str = " "):
        """model: np. 'AQ6376'; None => rozpoznanie z *IDN?."""
        self.host, self.port = host, port
        self.model = model
        self.timeout_s = timeout_s
        self.user, self.password = user, password
        self._sock: socket.socket | None = None
        self._buf = b""
        self.spec = MODEL_SPECS.get(model) if model else None
        self.idn = ""
 
    # ------------------------------------------------------------ transport
    def _open_socket(self) -> None:
        self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._buf = b""
 
    def write(self, cmd: str) -> None:
        if self._sock is None:
            raise OsaError("brak połączenia z przyrządem")
        self._sock.sendall(cmd.encode("ascii") + b"\r\n")
 
    def readline(self, timeout_s: float | None = None,
                 cancel: threading.Event | None = None) -> str:
        if self._sock is None:
            raise OsaError("brak połączenia z przyrządem")
        timeout_s = self.timeout_s if timeout_s is None else timeout_s
        deadline = time.monotonic() + timeout_s
        while b"\n" not in self._buf:
            if cancel is not None and cancel.is_set():
                raise OsaCancelled("przerwano")
            left = deadline - time.monotonic()
            if left <= 0:
                raise OsaError(f"timeout ({timeout_s:.0f} s) przy oczekiwaniu na odpowiedź")
            self._sock.settimeout(min(0.25, left))
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                raise OsaError("przyrząd zamknął połączenie")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode("ascii", "replace").strip()
 
    def query(self, cmd: str, timeout_s: float | None = None,
              cancel: threading.Event | None = None) -> str:
        self.write(cmd)
        return self.readline(timeout_s, cancel)
 
    def query_float(self, cmd: str) -> float:
        return _num(self.query(cmd))
 
    # ------------------------------------------------------------ połączenie
    def connect(self) -> str:
        self._open_socket()
        self.write(f'OPEN "{self.user}"')
        resp = self.readline()
        if resp.upper().startswith("AUTHENTICATE"):
            self.write(self.password)
            resp = self.readline()
        if resp.upper() != "READY":
            raise OsaError(f"logowanie nieudane, odpowiedź: {resp!r}")
 
        self.write("CFORM1")              # wymuszenie natywnego trybu SCPI (zamiast AQ6317)
        self.idn = self.query("*IDN?")
        parts = [p.strip() for p in self.idn.split(",")]
        if self.model is None and len(parts) > 1:
            self.model = parts[1].upper()
            self.spec = MODEL_SPECS.get(self.model)
        self.write(":INIT:SMOD SING")      # pojedyncze przemiatania sterowane z PC
        self.write(":FORM:DATA ASCii")     # parser zakłada dane tekstowe (domyślny format)
        return self.idn
 
    def close(self) -> None:
        if self._sock is not None:
            try:
                self.write("CLOSE")        # zamknięcie sesji Ethernet (odpowiada BYE)
                self.readline(timeout_s=1.0)
            except (OSError, OsaError):    # przyrząd zwykle zamyka gniazdo bez odpowiedzi
                pass
            finally:
                self._sock.close()
                self._sock = None
 
    def __enter__(self):
        self.connect()
        return self
 
    def __exit__(self, *exc):
        self.close()
 
    def check_errors(self) -> None:
        errs = []
        for _ in range(20):
            resp = self.query(":SYST:ERR?")
            try:
                code = int(resp.split(",", 1)[0])
            except ValueError:
                break
            if code == 0:
                break
            errs.append(resp)
        if errs:
            raise OsaError("; ".join(errs))
 
    def reset(self) -> None:
        self.write("*RST")
        self.query("*OPC?", timeout_s=30)
        self.write("CFORM1")
        self.write(":INIT:SMOD SING")
        self.write(":FORM:DATA ASCii")
 
    # ------------------------------------------------------------ walidacja
    def _require_spec(self) -> dict:
        if self.spec is None:
            raise OsaError(f"nieznany model {self.model!r}; podaj model=... zgodny z MODEL_SPECS")
        return self.spec
 
    # ------------------------------------------------------------ długość fali
    def set_center_span(self, center_nm: float, span_nm: float) -> None:
        sp = self._require_spec()
        lo, hi = sp["wl"]
        smin, smax = sp["span"]
        if span_nm != 0 and not smin <= span_nm <= smax:
            raise ValueError(f"span {span_nm} nm poza zakresem {smin}..{smax} nm ({self.model})")
        if center_nm - span_nm / 2 < lo or center_nm + span_nm / 2 > hi:
            raise ValueError(f"zakres {center_nm - span_nm/2:.2f}..{center_nm + span_nm/2:.2f} nm "
                             f"poza zakresem {self.model}: {lo}..{hi} nm")
        self.write(f":SENS:WAV:CENT {center_nm:.4f}nm")
        self.write(f":SENS:WAV:SPAN {span_nm:.4f}nm")
        self.check_errors()
 
    def set_start_stop(self, start_nm: float, stop_nm: float) -> None:
        if stop_nm <= start_nm:
            raise ValueError("stop musi być większy niż start")
        self.set_center_span((start_nm + stop_nm) / 2, stop_nm - start_nm)
 
    def get_wavelength_setup(self) -> dict:
        nm = 1e9
        return {
            "start_nm": self.query_float(":SENS:WAV:STAR?") * nm,
            "stop_nm": self.query_float(":SENS:WAV:STOP?") * nm,
            "center_nm": self.query_float(":SENS:WAV:CENT?") * nm,
            "span_nm": self.query_float(":SENS:WAV:SPAN?") * nm,
        }
 
    # ------------------------------------------------------------ amplituda / wyświetlanie
    def set_ref_level(self, dbm: float) -> None:
        self.write(f":DISP:TRAC:Y1:RLEV {dbm:.2f}dBm")
        self.check_errors()
 
    def set_scale_per_div(self, db_per_div: float) -> None:
        self.write(f":DISP:TRAC:Y1:PDIV {db_per_div:.2f}dB")
        self.check_errors()
 
    def set_amplitude_window(self, ref_level_dbm: float, db_per_div: float = 10.0) -> None:
        self.set_ref_level(ref_level_dbm)
        self.set_scale_per_div(db_per_div)
 
    # ------------------------------------------------------------ rozdzielczość / czułość
    def set_resolution(self, res_nm: float) -> None:
        sp = self._require_spec()
        if not any(abs(res_nm - r) < 1e-9 for r in sp["res"]):
            raise ValueError(f"rozdzielczość {res_nm} nm niedostępna w {self.model}; "
                             f"dozwolone: {sp['res']}")
        self.write(f":SENS:BAND:RES {res_nm:.4f}nm")
        self.check_errors()
 
    def set_sensitivity(self, mode: str) -> None:
        """NORM_HOLD | NORM_AUTO | NORMAL | MID | HIGH1 | HIGH2 | HIGH3.
        Uwaga (datasheet): w AQ6376 HIGH1-3 działają tylko w trybie high dynamic (chop)."""
        key = mode.upper()
        if key not in SENSITIVITY:
            raise ValueError(f"czułość: {sorted(set(SENSITIVITY))}")
        self.write(f":SENS:SENS {SENSITIVITY[key]}")
        self.check_errors()
 
    def set_sweep_points(self, n: int | None = None) -> None:
        """n=None => AUTO."""
        if n is None:
            self.write(":SENS:SWE:POIN:AUTO ON")
        else:
            lo, hi = self._require_spec()["points"]
            if not lo <= n <= hi:
                raise ValueError(f"liczba punktów {lo}..{hi} ({self.model})")
            self.write(f":SENS:SWE:POIN {n}")
        self.check_errors()
 
    def set_averaging(self, count: int) -> None:
        if not 1 <= count <= 999:
            raise ValueError("uśrednianie 1..999")
        self.write(f":SENS:AVER:COUN {count}")
        self.check_errors()
 
    # ------------------------------------------------------------ kalibracje
    def zero_calibration(self, timeout_s: float = 120) -> None:
        """Jednorazowa kalibracja zera poziomu (w nowszych modelach odbywa się też automatycznie)."""
        self.write(":CAL:ZERO:AUTO ONCE")
        self.query("*OPC?", timeout_s=timeout_s)
        self.check_errors()
 
    def optical_alignment(self, timeout_s: float = 300) -> None:
        """Automatyczne justowanie optyczne wbudowanym źródłem."""
        self.write(":CAL:ALIG")
        self.query("*OPC?", timeout_s=timeout_s)
        self.check_errors()
 
    def wavelength_calibration(self, timeout_s: float = 300) -> None:
        """Kalibracja długości fali wbudowanym źródłem odniesienia."""
        self.write(":CAL:WAV:INT")
        self.query("*OPC?", timeout_s=timeout_s)
        self.check_errors()
 
    # ------------------------------------------------------------ pomiar
    def get_settings(self) -> dict:
        d = self.get_wavelength_setup()
        d.update({
            "resolution_nm": self.query_float(":SENS:BAND:RES?") * 1e9,
            "sensitivity": self.query(":SENS:SENS?"),
            "sweep_points": int(self.query_float(":SENS:SWE:POIN?")),
            "averaging": int(self.query_float(":SENS:AVER:COUN?")),
            "ref_level_dbm": self.query_float(":DISP:TRAC:Y1:RLEV?"),
            "db_per_div": self.query_float(":DISP:TRAC:Y1:PDIV?"),
            "unit": "dBm",
            "model": self.model or "",
        })
        return d
 
    def abort(self) -> None:
        self.write(":ABOR")
 
    def sweep(self, trace: str = "TRA", timeout_s: float = 600,
              cancel: threading.Event | None = None) -> OsaTrace:
        """Pojedyncze przemiatanie + odczyt przebiegu. Można przerwać przez cancel.set()."""
        trace = trace.upper()
        meta = self.get_settings()
        self.write("*CLS")
        # Przemiatanie zapisuje do trasy AKTYWNEJ w trybie WRITE. Wymuszamy, by była nią ta, którą
        # czytamy (komenda ustawia też trasę jako aktywną) - inaczej można odczytać starą trasę.
        self.write(f":TRAC:ATTR:{trace} WRIT")
        self.write(f":TRAC:STAT:{trace} ON")
        self.write(":INIT")
 
        # Zalecana w instrukcji Yokogawa metoda synchronizacji (bez blokowania kolejki przez *OPC?)
        deadline = time.monotonic() + timeout_s
        while True:
            if cancel is not None and cancel.is_set():
                self.abort()
                raise OsaCancelled("przerwano")
            if time.monotonic() > deadline:
                self.abort()
                raise OsaError(f"timeout przemiatania ({timeout_s:.0f} s)")
            if int(self.query(":STAT:OPER:EVEN?")) & 1:
                break
            time.sleep(0.1)
 
        n_pts = int(self.query_float(f":TRAC:DATA:SNUM? {trace}"))
        x = np.array([_num(v) for v in self.query(f":TRAC:DATA:X? {trace}", timeout_s=60).split(",")]) * 1e9
        y = np.array([_num(v) for v in self.query(f":TRAC:DATA:Y? {trace}", timeout_s=60).split(",")])
        if not (len(x) == len(y) == n_pts):
            raise OsaError(f"niezgodna liczba punktów: X={len(x)} Y={len(y)} POIN={n_pts}")
        # Kontrola spójności: oś X odczytanej trasy musi pokrywać się z nastawionym zakresem
        tol = 0.01 * (meta["stop_nm"] - meta["start_nm"]) + 0.05
        if abs(x[0] - meta["start_nm"]) > tol or abs(x[-1] - meta["stop_nm"]) > tol:
            raise OsaError(f"trasa {trace} nie pochodzi z tego przemiatania: dane {x[0]:.2f}..{x[-1]:.2f} nm, "
                           f"nastawa {meta['start_nm']:.2f}..{meta['stop_nm']:.2f} nm")
        self.check_errors()
        meta["sweep_points"] = n_pts
        return OsaTrace(wavelength_nm=x, level=y, meta=meta)