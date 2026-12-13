"""Symulator AQ6376 po TCP (domyślnie port 10001) z procedurą OPEN/READY.

    python tools/fake_osa.py --port 10001
    python osa_cli.py --host 127.0.0.1 idn
"""
import argparse
import re
import socketserver
import time

import numpy as np

ALIAS = {"BWI": "BAN"}


def norm(cmd: str) -> str:
    """':SENSe:WAVelength:CENTer' -> 'SEN:WAV:CEN' (pierwsze 3 litery każdego węzła)."""
    nodes = []
    for n in cmd.upper().strip(":").split(":"):
        m = re.match(r"([A-Z]+)(\d*)", n)
        w = ALIAS.get(m.group(1)[:3], m.group(1)[:3]) + m.group(2)
        nodes.append(w)
    return ":".join(nodes)


def val(s: str) -> float:
    m = re.match(r"\s*([-+0-9.Ee]+)\s*([A-Za-z]*)", s)
    x, unit = float(m.group(1)), m.group(2).upper()
    return x * 1e-9 if unit == "NM" else x * 1e-6 if unit == "UM" else x


class Session:
    def __init__(self):
        self.s = {
            "SEN:WAV:CEN": 2000e-9, "SEN:WAV:SPA": 100e-9,
            "SEN:BAN:RES": 0.5e-9, "SEN:SEN": "NORM",
            "SEN:SWE:POI": 1001.0, "SEN:AVE:COU": 1.0,
            "DIS:TRA:Y1:RLE": -10.0, "DIS:TRA:Y1:PDI": 10.0,
        }

    def edges(self):
        c, sp = self.s["SEN:WAV:CEN"], self.s["SEN:WAV:SPA"]
        return c - sp / 2, c + sp / 2

    def x(self):
        lo, hi = self.edges()
        return np.linspace(lo, hi, int(self.s["SEN:SWE:POI"]))

    def y(self):
        xn = self.x() * 1e9
        res = self.s["SEN:BAN:RES"] * 1e9
        floor = -62 + 1.5 * np.random.randn(len(xn))
        main = -12 - ((xn - 2010.0) / (res * 0.6)) ** 2 * 3
        side = -45 - ((xn - 2012.5) / (res * 0.6)) ** 2 * 3
        lin = 10 ** (floor / 10) + 10 ** (main / 10) + 10 ** (side / 10)
        return 10 * np.log10(lin)


class Handler(socketserver.StreamRequestHandler):
    def send(self, text):
        self.wfile.write(text.encode() + b"\r\n")
        self.wfile.flush()

    def handle(self):
        ss = Session()
        line = self.rfile.readline().decode().strip()
        if not line.upper().startswith("OPEN"):
            return
        self.send("AUTHENTICATE CRAM-MD5.")
        self.rfile.readline()
        self.send("READY")
        for raw in self.rfile:
            cmd = raw.decode().strip()
            if cmd.upper() == "CLOSE":
                return
            self.handle_cmd(ss, cmd)

    def handle_cmd(self, ss, cmd):
        up = cmd.upper()
        if up == "*IDN?":
            return self.send("YOKOGAWA,AQ6376,SIM000000,1.00")
        if up == "*OPC?":
            return self.send("1")
        if up in ("*CLS", "*RST", ":ABOR") or up.startswith(":INIT:SMOD"):
            return
        if up == ":INIT":
            time.sleep(0.3)
            return
        if up == ":SYST:ERR?":
            return self.send('0,"No error"')
        head, _, arg = cmd.partition(" ")
        key = norm(head.rstrip("?"))
        if head.endswith("?"):
            if key == "TRA:POI":
                return self.send(str(int(ss.s["SEN:SWE:POI"])))
            if key == "TRA:X":
                return self.send(",".join(f"{v:.9E}" for v in ss.x()))
            if key == "TRA:Y":
                return self.send(",".join(f"{v:.3f}" for v in ss.y()))
            if key == "SEN:WAV:STA":
                return self.send(f"{ss.edges()[0]:.9E}")
            if key == "SEN:WAV:STO":
                return self.send(f"{ss.edges()[1]:.9E}")
            v = ss.s.get(key, 0)
            return self.send(v if isinstance(v, str) else f"{v:.9E}")
        if key in ss.s:
            ss.s[key] = arg.strip() if key == "SEN:SEN" else val(arg)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=10001)
    a = ap.parse_args()
    with Server(("127.0.0.1", a.port), Handler) as srv:
        print(f"OSA simulator na 127.0.0.1:{a.port}")
        srv.serve_forever()
