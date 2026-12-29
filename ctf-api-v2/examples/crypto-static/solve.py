#!/usr/bin/env python3
"""Uso: python3 solve.py [mensaje.txt]"""
import math
import pathlib
import re
import sys

path = sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).parent / "files" / "mensaje.txt"
v = {name: int(value) for name, value in re.findall(r"^(\w+) = (\d+)", pathlib.Path(path).read_text(), re.M)}
p = math.gcd(v["n1"], v["n2"])  # the prime both keys share
q = v["n1"] // p
m = pow(v["c"], pow(v["e"], -1, (p - 1) * (q - 1)), v["n1"])
print(m.to_bytes((m.bit_length() + 7) // 8, "big").decode())
