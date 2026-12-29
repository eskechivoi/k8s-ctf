"""Puts together what the probes have seen (probe.py) and says it in plain words.

A probe runs on a machine that a player may have taken over: from its answer we only take numbers and codes that we know.
"""
import asyncio
import json
import logging

import httpx

from .probe import PORT
from .times import iso, now, parse

log = logging.getLogger("arena.connectivity")
PATIENCE, MAX_ANSWER = 4, 256 << 10

LINK = {
    "timeout": "«{origin}» no llega a «{to}»: algo corta la conexión por el camino. Abre entre las dos máquinas el puerto 8472 (UDP) en el cortafuegos.",
    "refused": "«{to}» rechaza la conexión de «{origin}». Si se acaba de encender, espera un minuto.",
}
SERVICE = {
    "registry": "«{origin}» no llega al almacén de imágenes: ahí no arrancarán los retos que tenga que descargar. Mira si la máquina de control está encendida y se ve desde ella.",
    "dns": "«{origin}» no puede traducir nombres: los retos de esa máquina no se encontrarán entre sí. Mira si la máquina de control está encendida y se ve desde ella.",
    "internet": "«{origin}» no sale a Internet: no podrá descargar imágenes públicas. Revisa la salida por el 443 (TCP) en el cortafuegos y en el router.",
}
SILENT = "«{silent}» no contesta: no sabemos qué ve. Puede estar apagada, arrancando, o con la red interna cortada."
UNKNOWN = "«{origin}» todavía no ha probado la conexión con «{to}». Espera un minuto."


def describe(names, reports):
    """`names`: {machine: address of its probe or None}. `reports`: {machine: what its probe answered}."""
    links, services, times = [], [], []
    for origin in names:
        report = reports.get(origin)
        if report is None:
            links += [{"from": origin, "to": to, "ok": False, "ms": None, "problem": SILENT.format(silent=origin)} for to in names if to != origin]
            services += [{"from": origin, "service": s, "ok": False, "problem": SILENT.format(silent=origin)} for s in SERVICE]
            continue
        times.append(report["checked_at"])
        for to, address in names.items():
            if to == origin:
                continue
            seen = report["peers"].get(address)
            problem = SILENT if not address else UNKNOWN if not seen else None if seen["ok"] else LINK.get(seen["problem"], LINK["timeout"])
            links.append({"from": origin, "to": to, "ok": problem is None, "ms": seen["ms"] if problem is None else None, "problem": problem and problem.format(origin=origin, to=to, silent=to)})
        for service, text in SERVICE.items():
            ok = report["services"].get(service) is True
            services.append({"from": origin, "service": service, "ok": ok, "problem": None if ok else text.format(origin=origin)})
    return {"checked_at": min(times, default=None), "nodes": list(names), "links": links, "services": services}


def clean(raw):
    """Only what we expect, or ValueError."""
    if not isinstance(raw, dict) or not isinstance(raw.get("peers"), dict) or not isinstance(raw.get("services"), dict):
        raise ValueError("not a report")
    when = parse(str(raw.get("checked_at")))
    peers = {}
    for address, seen in raw["peers"].items():
        if not isinstance(seen, dict):
            raise ValueError("not a report")
        ms = seen.get("ms")
        peers[address] = {"ok": seen.get("ok") is True, "ms": round(float(ms), 1) if isinstance(ms, (int, float)) and 0 <= ms < 60000 else None, "problem": str(seen.get("problem"))}
    return {"checked_at": iso(min(when, now())), "peers": peers, "services": raw["services"]}


class Connectivity:
    def __init__(self, config):
        self.path = f"/api/v1/namespaces/{config.system_namespace}/pods"
        self.http = httpx.AsyncClient(timeout=PATIENCE, trust_env=False)

    async def close(self):
        await self.http.aclose()

    async def read(self, kube, nodes):
        pods = (await kube.get(self.path, labelSelector="app.kubernetes.io/name=arena,app.kubernetes.io/component=probe"))["items"]
        found = {p["spec"].get("nodeName"): p["status"].get("podIP") for p in pods if not p["metadata"].get("deletionTimestamp")}
        names = {n["metadata"]["name"]: found.get(n["metadata"]["name"]) for n in nodes}
        answers = await asyncio.gather(*(self._ask(a) for a in names.values()))
        return describe(names, {n: a for n, a in zip(names, answers) if a})

    async def _ask(self, address):
        if not address:
            return None
        try:
            async with asyncio.timeout(PATIENCE), self.http.stream("GET", f"http://{f'[{address}]' if ':' in address else address}:{PORT}/seen") as r:
                body = b""
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_ANSWER:
                        raise ValueError("too long")
            return clean(json.loads(body)) if r.status_code == 200 else None
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError) as e:
            log.info("the probe at %s: %r", address, e)
            return None
