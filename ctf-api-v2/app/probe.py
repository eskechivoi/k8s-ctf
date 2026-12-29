"""Third process: one copy on every machine, looking at what can be reached from there.

It knows no password and has no access to Kubernetes, because a player who escapes from a challenge owns the machine and everything on it.
So it does not write its results anywhere: it keeps them, and the API comes to ask (connectivity.py).
"""
import asyncio
import itertools
import json
import logging
import os
import socket
import time

from .times import iso, now

log = logging.getLogger("arena.probe")
PORT, EVERY, PATIENCE = 8000, 30, 3
OUTSIDE = ("registry-1.docker.io", 443)  # what every machine needs from Internet: the public images


async def knock(host, port):
    """How long it takes to open a connection, or why it cannot be opened."""
    begun = time.monotonic()
    try:
        async with asyncio.timeout(PATIENCE):
            _, writer = await asyncio.open_connection(host, port)
        writer.close()
    except TimeoutError:
        return {"ok": False, "ms": None, "problem": "timeout"}
    except OSError as e:
        return {"ok": False, "ms": None, "problem": "refused" if isinstance(e, ConnectionRefusedError) else "timeout"}
    return {"ok": True, "ms": round((time.monotonic() - begun) * 1000, 1), "problem": None}


async def resolve(name):
    """Every address behind a name, or None if the DNS does not answer."""
    try:
        async with asyncio.timeout(PATIENCE):
            found = await asyncio.get_running_loop().getaddrinfo(name, None, type=socket.SOCK_STREAM)
    except (OSError, TimeoutError):
        return None
    return sorted({a[4][0] for a in found})


class Probe:
    def __init__(self, peers, registry):
        self.peers, self.registry = peers, registry
        self.known, self.seen = [], None

    async def look(self):
        found = await resolve(self.peers)
        self.known = found or self.known  # without DNS the others are still where they were
        host, port = self.registry.rsplit(":", 1)
        *links, registry, internet = await asyncio.gather(*(knock(a, PORT) for a in self.known), knock(host, int(port)), knock(*OUTSIDE))
        self.seen = {"checked_at": iso(now()), "peers": dict(zip(self.known, links)), "services": {"registry": registry["ok"], "dns": found is not None, "internet": internet["ok"]}}

    async def run(self):
        for turn in itertools.count():
            try:
                await self.look()
            except Exception as e:
                log.warning("could not look around: %r", e)
            await asyncio.sleep(EVERY if turn > 5 else 5)  # the first ones start before the rest

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            task = asyncio.create_task(self.run())
            await send({"type": "lifespan.startup.complete"})
            await receive()
            task.cancel()
            return await send({"type": "lifespan.shutdown.complete"})
        if scope["type"] != "http":
            return
        status, body = {"/healthz": (200, {"ok": True}), "/seen": (200, self.seen) if self.seen else (503, {})}.get(scope["path"], (404, {}))
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(body).encode()})


def create_app():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return Probe(os.environ["PROBE_PEERS"], os.environ["PROBE_REGISTRY"])
