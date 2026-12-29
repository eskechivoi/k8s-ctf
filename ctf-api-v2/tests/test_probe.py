import asyncio

import httpx
import pytest

from app import probe

pytestmark = pytest.mark.anyio


async def test_it_looks_and_tells(monkeypatch):
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(probe, "PORT", port)
    monkeypatch.setattr(probe, "OUTSIDE", ("127.0.0.1", 1))
    p = probe.Probe("localhost", f"127.0.0.1:{port}")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p), base_url="http://probe") as http:
        assert (await http.get("/seen")).status_code == 503 and (await http.get("/healthz")).status_code == 200
        await p.look()
        seen = (await http.get("/seen")).json()
        assert seen["peers"]["127.0.0.1"]["ok"] and seen["peers"]["127.0.0.1"]["ms"] >= 0 and seen["services"] == {"registry": True, "dns": True, "internet": False}
        p.peers = "no-such-name.invalid"
        server.close()
        await p.look()
        seen = (await http.get("/seen")).json()
        assert seen["peers"]["127.0.0.1"] == {"ok": False, "ms": None, "problem": "refused"}  # it remembers where the others were
        assert seen["services"]["dns"] is False and (await http.get("/other")).status_code == 404
