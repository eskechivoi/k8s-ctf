#!/usr/bin/env python3
"""Vuelve a crear files/mensaje.txt con llaves nuevas. Uso: python3 generate.py"""
import pathlib
import secrets

SECRET = "c0mp4rt1r_pr1m0s_s4l3_c4r0"
E = 65537


def is_prime(n, rounds=40):
    if n < 4 or n % 2 == 0:
        return n in (2, 3)
    d, s = n - 1, 0
    while d % 2 == 0:
        d, s = d // 2, s + 1
    for _ in range(rounds):
        x = pow(secrets.randbelow(n - 3) + 2, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = x * x % n
            if x == n - 1:
                break
        else:
            return False
    return True


def prime(bits):
    while True:
        n = secrets.randbits(bits) | (3 << (bits - 2)) | 1
        if n % E != 1 and is_prime(n):
            return n


shared, p1, p2 = prime(1024), prime(1024), prime(1024)
n1, n2 = shared * p1, shared * p2
c = pow(int.from_bytes(SECRET.encode(), "big"), E, n1)
target = pathlib.Path(__file__).parent / "files" / "mensaje.txt"
target.write_text(f"# Llave pública de la sede 1\nn1 = {n1}\n\n# Llave pública de la sede 2\nn2 = {n2}\n\n# Exponente de las dos\ne = {E}\n\n# Mensaje cifrado para la sede 1\nc = {c}\n")
