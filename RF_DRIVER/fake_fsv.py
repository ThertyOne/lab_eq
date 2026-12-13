"""Prosty symulator FSV3000 po raw socket (domyślnie port 5025).

Pozwala testować sterownik i GUI bez przyrządu:
    python tools/fake_fsv.py --port 5025
    python fsv_cli.py --ip 127.0.0.1 --protocol socket idn
"""
import argparse
import socketserver
import struct
import time

import numpy as np


class State:
    def __init__(self):
        self.s = {
            "FREQ:STAR": 0.0, "FREQ:STOP": 7.5e9,
            "DISP:WIND:TRAC:Y:RLEV": 0.0, "DISP:WIND:TRAC:Y:SCAL": 100.0,
            "INP:ATT": 10.0, "SENS:BAND:RES": 1e6, "SENS:BAND:VID": 1e6,
            "SENS:SWE:POIN": 1001, "SENS:SWE:TIME": 0.05,
        }
        self.errors = []

    def trace(self):
        n = int(self.s["SENS:SWE:POIN"])
        f = np.linspace(self.s["FREQ:STAR"], self.s["FREQ:STOP"], n)
        noise = -110 + 2 * np.random.randn(n)
        y = noise.copy()
        # sygnał testowy 1 GHz, -20 dBm, szerokość ~ RBW
        bw = max(self.s["SENS:BAND:RES"], 1.0)
        y = 10 * np.log10(10 ** (y / 10) + 10 ** ((-20 - ((f - 1e9) / bw) ** 2 * 3) / 10))
        return y.astype("<f4")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        st = State()
        for raw in self.rfile:
            line = raw.decode().strip()
            for cmd in line.split(";"):
                resp = self.exec(st, cmd.strip())
                if resp is not None:
                    self.wfile.write(resp)
                    self.wfile.flush()

    @staticmethod
    def exec(st, cmd):
        u = cmd.upper()
        if u == "*IDN?":
            return b"Rohde&Schwarz,FSV3007-SIM,000000/000,1.00\n"
        if u == "*OPC?":
            return b"1\n"
        if u == "SYST:ERR?":
            return b'0,"No error"\n'
        if u.startswith("TRAC?"):
            data = st.trace().tobytes()
            hdr = f"#{len(str(len(data)))}{len(data)}".encode()
            return hdr + data + b"\n"
        if u == "INIT:IMM":
            time.sleep(st.s["SENS:SWE:TIME"])
            return None
        if u.startswith("FREQ:CENT ") or u.startswith("FREQ:SPAN "):
            c = st.s.get("c", (st.s["FREQ:STAR"] + st.s["FREQ:STOP"]) / 2)
            sp = st.s.get("sp", st.s["FREQ:STOP"] - st.s["FREQ:STAR"])
            v = float(u.split()[1])
            if "CENT" in u:
                c = v
            else:
                sp = v
            st.s["c"], st.s["sp"] = c, sp
            st.s["FREQ:STAR"], st.s["FREQ:STOP"] = c - sp / 2, c + sp / 2
            return None
        if u == "FREQ:CENT?":
            return f'{(st.s["FREQ:STAR"] + st.s["FREQ:STOP"]) / 2}\n'.encode()
        if u == "FREQ:SPAN?":
            return f'{st.s["FREQ:STOP"] - st.s["FREQ:STAR"]}\n'.encode()
        if u.endswith("?"):
            key = u[:-1]
            if key in st.s:
                return f"{st.s[key]}\n".encode()
            return b"0\n"
        parts = u.split()
        if len(parts) == 2 and parts[0] in st.s:
            st.s[parts[0]] = float(parts[1])
        return None


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5025)
    a = ap.parse_args()
    with Server(("127.0.0.1", a.port), Handler) as srv:
        print(f"FSV simulator na 127.0.0.1:{a.port}")
        srv.serve_forever()
