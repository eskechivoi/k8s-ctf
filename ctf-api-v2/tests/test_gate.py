import time

import httpx
import pytest
from redis.exceptions import ConnectionError

from app import telemetry
from app.gate import create_app

pytestmark = pytest.mark.anyio
ID = "abcdefghijkl"
BROWSER = {"Accept": "text/html,*/*", "User-Agent": "Firefox/146"}


def visit(gate, host="gate:8000", scheme="http"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=gate), base_url=f"{scheme}://{host}")


@pytest.fixture
async def gate(config, redis):
    from dataclasses import replace
    return create_app(replace(config, gate_max_per_minute=3), redis=redis)


async def state(redis, status, seconds=600):
    await redis.set(f"arena:state:{ID}", f"{status}|{int(time.time()) + seconds}")


async def check(gate, address="9.9.9.9", uri="/a?secret=1", **headers):
    async with visit(gate) as http:
        return await http.get(f"/check?i={ID}", headers={"X-Forwarded-For": address, "X-Forwarded-Uri": uri, **headers})


async def test_counts_without_keeping_who(gate, redis):
    await state(redis, "ready")
    assert (await check(gate, uri="/a?secret=1", **{"User-Agent": "python-requests/2.32"})).status_code == 200
    await check(gate, uri="/a?secret=2")
    await check(gate, address="8.8.8.8", uri="/b")
    data = await telemetry.read(redis, ID)
    assert (data["requests"], data["distinct_paths"], data["peak_per_minute"]) == (3, 2, 3)
    assert data["agents"]["python-requests/2.32"] == 1 and sorted(data["clients"].values()) == [1, 2]
    stored = " ".join([*await redis.keys("*"), str(data), str(await redis.hgetall(f"arena:tel:{ID}"))])
    assert "9.9.9.9" not in stored and "secret" not in stored
    assert all([await redis.ttl(k) > 0 for k in await redis.keys("arena:tel:*")])


async def test_limit_is_per_address(gate, redis):
    await state(redis, "ready")
    assert [(await check(gate)).status_code for _ in range(4)] == [200, 200, 200, 429]
    assert (await check(gate, address="8.8.8.8")).status_code == 200
    slow = await check(gate, **BROWSER)
    assert slow.status_code == 429 and slow.headers["retry-after"] and "peticiones" in slow.text


async def test_forged_forwarded_header_does_not_change_who_you_are(gate, redis):
    await state(redis, "ready")
    assert [(await check(gate, address=f"1.1.1.{n}, 9.9.9.9")).status_code for n in range(4)][-1] == 429


async def test_ended(gate, redis):
    await state(redis, "ready", seconds=-1)
    page = await check(gate, **BROWSER)
    assert page.status_code == 404 and "ya no existe" in page.text and "http://ctf.localhost:8080/challenges" in page.text
    await redis.set(f"arena:state:{ID}", "gone")
    assert (await check(gate)).status_code == 404


async def test_our_own_check_passes_once_and_is_not_counted(gate, redis):
    await state(redis, "starting")
    await redis.set("arena:probe:nonce", ID)
    assert [(await check(gate, **{"X-Arena-Probe": "nonce"})).status_code for _ in range(2)] == [200, 503]
    await redis.set("arena:probe:other", "zzzzzzzzzzzz")
    assert (await check(gate, **{"X-Arena-Probe": "other"})).status_code == 503
    assert (await telemetry.read(redis, ID))["requests"] == 0


async def test_unknown_state_passes(gate):
    assert (await check(gate)).status_code == 200


async def test_without_valkey_everything_passes(config):
    class Down:
        def register_script(self, _):
            async def fail(**_):
                raise ConnectionError
            return fail

        async def get(self, _):
            raise ConnectionError
    gate = create_app(config, redis=Down())
    assert [(await check(gate)).status_code for _ in range(5)] == [200] * 5


async def test_landing_pages(gate, redis):
    async def landing(name=ID, **headers):
        async with visit(gate, f"{name}.retos.localhost:8080") as http:
            return await http.get("/healthz", headers={**BROWSER, **headers})
    assert (await landing()).status_code == 404
    await state(redis, "starting")
    page = await landing()
    assert page.status_code == 503 and "arrancando" in page.text and 'http-equiv="refresh"' in page.text and page.headers["retry-after"]
    assert (await landing(f"{ID}-admin")).status_code == 503
    await state(redis, "failed")
    assert "no arranca" in (await landing()).text
    assert (await landing("<script>")).status_code == 404
    text = await landing(Accept="*/*")
    assert text.headers["content-type"].startswith("text/plain") and "<" not in text.text


async def test_pages_are_self_contained(gate):
    async with visit(gate, "x.retos.localhost") as http:
        r = await http.get("/", headers=BROWSER)
        assert (await http.head("/", headers=BROWSER)).content == b""
    assert "default-src 'none'" in r.headers["content-security-policy"] and "<script" not in r.text and "http://" not in r.text.replace("http://ctf.localhost:8080", "")
