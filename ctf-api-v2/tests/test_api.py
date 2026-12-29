"""The HTTP contract, with BACKEND=memory: what the CTFd plugin relies on."""
import asyncio
import json

import httpx
import pytest

from app.api import create_app
from app.builds import DEAD_AFTER

from .helpers import make_zip

pytestmark = pytest.mark.anyio
SPEC = {"services": [{"name": "web", "image": "nginx", "ports": [80]}], "expose": [{"service": "web", "port": 80, "protocol": "http"}]}


def ask(**changes):
    return {"challenge": "12", "owner": "u7", "spec": SPEC, "flag": "SUGUS{x}", "ttl_seconds": 600, **changes}


def upload(files, **data):
    return {"files": {"archive": ("reto.zip", files if isinstance(files, bytes) else make_zip(files))}, "data": data}


async def finished(api, build_id):
    for _ in range(200):
        build = (await api.get(f"/v1/builds/{build_id}")).json()
        if build["status"] not in ("queued", "building"):
            return build
        await asyncio.sleep(0.05)
    raise AssertionError("the build never ended")


async def test_token(api, config, redis):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(config, redis=redis)), base_url="http://api") as nobody:
        for method, path in (("GET", "/v1/instances"), ("POST", "/v1/builds"), ("POST", "/v1/analyze"), ("DELETE", "/v1/instances/abcdefghijkl"), ("GET", "/v1/cluster")):
            for header in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "a-token-for-the-tests"}):
                r = await nobody.request(method, path, headers=header)
                assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorized"
        assert (await nobody.get("/healthz")).json() == {"ok": True}
        assert (await nobody.get("/docs")).status_code == 404


def test_a_weak_token_does_not_start(config):
    from dataclasses import replace
    with pytest.raises(SystemExit):
        create_app(replace(config, token="short"))


async def test_analyze(api):
    r = await api.post("/v1/analyze", **upload({"reto/Dockerfile": "FROM nginx"}))
    assert r.status_code == 200
    assert set(r.json()) == {"kind", "name", "spec", "challenge", "files", "flag_files", "problems", "warnings"}
    assert r.json()["files"] == ["Dockerfile"]


async def test_analyze_errors(api):
    r = await api.post("/v1/analyze", **upload(b"not a zip"))
    assert r.status_code == 422 and set(r.json()["error"]) == {"code", "message", "hint", "detail"}
    assert (await api.post("/v1/analyze", data={"a": "b"})).json()["error"]["code"] == "archive_missing"
    assert (await api.post("/v1/analyze", content=b"x")).status_code == 400


async def test_the_previous_token_is_accepted_while_it_changes(config, redis):
    from dataclasses import replace
    app = create_app(replace(config, token="the-new-token-of-tests", token_previous=config.token), redis=redis)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as api:
        async def ask_with(token):
            return (await api.get("/v1/instances", headers={"Authorization": f"Bearer {token}"})).status_code
        assert [await ask_with(t) for t in ("the-new-token-of-tests", config.token, "", "none", config.token + "x")] == [200, 200, 401, 401, 401]
    for wrong in ({"token_previous": "short"}, {"user_namespaces": "maybe"}):
        with pytest.raises(SystemExit):
            create_app(replace(config, **wrong), redis=redis)


async def test_upload_limit(config, redis):
    from dataclasses import replace
    app = create_app(replace(config, max_archive_mb=1), redis=redis)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api", headers={"Authorization": f"Bearer {config.token}"}) as api:
        assert (await api.post("/v1/analyze", **upload(b"x" * (3 << 20)))).status_code == 413

        async def chunks():  # no Content-Length to trust
            yield b"--b\r\nContent-Disposition: form-data; name=\"archive\"; filename=\"a\"\r\n\r\n"
            for _ in range(30):
                yield b"x" * 100_000
            yield b"\r\n--b--\r\n"
        r = await api.post("/v1/analyze", content=chunks(), headers={"Content-Type": "multipart/form-data; boundary=b"})
        assert r.status_code == 413 and r.json()["error"]["code"] == "too_big"


async def test_build(api):
    r = await api.post("/v1/builds", **upload({"Dockerfile": "FROM nginx\nRUN echo hola"}, key="Mi reto ñ"))
    assert r.status_code == 202
    first = r.json()
    assert first["status"] in ("queued", "building") and first["key"] == "mi-reto"
    build = await finished(api, first["id"])
    assert (build["status"], build["progress"], build["error"]) == ("succeeded", 100, None)
    assert "@sha256:" in build["spec"]["services"][0]["image"]
    tail = (await api.get(f"/v1/builds/{first['id']}?log_from=1")).json()
    assert tail["log"] == build["log"][1:] and tail["next_log"] == len(build["log"])


async def test_build_failure_and_cancel(api):
    bad = (await api.post("/v1/builds", **upload({"Dockerfile": "FROM nginx\nRUN false"}, key="a"))).json()
    slow = (await api.post("/v1/builds", **upload({"Dockerfile": "FROM nginx\n" + "RUN echo x\n" * 11}, key="b"))).json()
    assert (await api.delete(f"/v1/builds/{slow['id']}")).status_code == 204
    assert (await finished(api, slow["id"]))["status"] == "cancelled"
    build = await finished(api, bad["id"])
    assert build["status"] == "failed" and build["error"]["message"] and build["spec"] is None
    await asyncio.sleep(0.5)
    assert (await finished(api, slow["id"]))["status"] == "cancelled"
    assert (await api.get("/v1/builds/none")).status_code == 404


async def test_the_author_corrects_the_analysis(api):
    archive = make_zip({"Dockerfile": "FROM debian\nCMD ./x"})
    assert (await api.post("/v1/builds", **upload(archive, key="a"))).json()["error"]["code"] == "port_unknown"
    spec = (await api.post("/v1/analyze", **upload(archive))).json()["spec"]
    spec["expose"] = [{"service": "web", "port": 4321, "protocol": "tcp", "label": "Terminal"}]
    build = await finished(api, (await api.post("/v1/builds", **upload(archive, key="a", spec=json.dumps(spec)))).json()["id"])
    assert build["spec"]["expose"] == spec["expose"] and build["spec"]["services"][0]["ports"] == [4321]


@pytest.mark.parametrize("change", [
    {"spec": "{"}, {"spec": "[]"}, {"key": "¿?"}, {"spec": json.dumps({"services": [{"name": "other"}]})},
])
async def test_build_refused(api, change):
    r = await api.post("/v1/builds", **upload({"Dockerfile": "FROM nginx"}, **{"key": "a", **change}))
    assert r.status_code == 422 and r.json()["error"]["message"]


async def test_an_author_cannot_smuggle_an_image(api):
    """The images of a build come from the archive, whatever the corrections say."""
    archive = make_zip({"Dockerfile": "FROM nginx"})
    spec = {**SPEC, "services": [{**SPEC["services"][0], "image": "localhost:31500/arena/other@sha256:" + "0" * 64}]}
    build = await finished(api, (await api.post("/v1/builds", **upload(archive, key="mine", spec=json.dumps(spec)))).json()["id"])
    assert "arena/mine/web@" in build["spec"]["services"][0]["image"]


async def test_interrupted_build(api, redis):
    build = (await api.post("/v1/builds", **upload({"Dockerfile": "FROM nginx"}, key="a"))).json()
    await finished(api, build["id"])
    name = f"arena:build:{build['id']}"
    await redis.hset(name, mapping={"status": "building", "beat": 0, "progress": 40})
    lost = (await api.get(f"/v1/builds/{build['id']}")).json()
    assert DEAD_AFTER and lost["status"] == "failed" and lost["error"]["code"] == "build_interrupted"


async def test_a_build_is_closed_when_the_replica_stops(config, redis):
    app = create_app(config, redis=redis)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api", headers={"Authorization": f"Bearer {config.token}"}) as api:
            build = (await api.post("/v1/builds", **upload({"Dockerfile": "FROM nginx\n" + "RUN echo x\n" * 11}, key="a"))).json()
            await asyncio.sleep(0.5)
    data = await redis.hgetall(f"arena:build:{build['id']}")
    assert data["status"] == "failed" and json.loads(data["error"])["code"] == "build_interrupted"


async def test_life_of_an_instance(api):
    r = await api.post("/v1/instances", json=ask())
    assert r.status_code == 202
    i = r.json()
    assert set(i) == {"id", "challenge", "owner", "status", "created_at", "expires_at", "endpoints", "problem", "node"}
    assert i["status"] == "starting" and i["expires_at"].endswith("Z")
    assert i["endpoints"][0]["url"] == f"http://{i['id']}.retos.localhost:8080/"
    again = await api.post("/v1/instances", json=ask())
    assert again.status_code == 409 and again.json()["error"]["code"] == "already_exists" and again.json()["error"]["detail"]["id"] == i["id"]
    assert (await api.get("/v1/instances", params={"owner": "u7"})).json()["instances"][0]["id"] == i["id"]
    assert (await api.get("/v1/instances", params={"owner": "u8"})).json()["instances"] == []
    longer = (await api.post(f"/v1/instances/{i['id']}/extend", json={"ttl_seconds": 7200})).json()
    assert longer["expires_at"] > i["expires_at"]
    assert (await api.get(f"/v1/instances/{i['id']}/telemetry")).json()["requests"] > 0
    assert list((await api.get(f"/v1/instances/{i['id']}/logs")).json()["services"]) == ["web"]
    for _ in range(2):
        assert (await api.delete(f"/v1/instances/{i['id']}")).status_code == 204
    assert (await api.get(f"/v1/instances/{i['id']}")).status_code == 404


async def test_ports_of_the_machines_are_never_shared(api):
    spec = {"services": [{"name": "web", "image": "x"}], "expose": [{"service": "web", "port": 53, "protocol": "udp"}, {"service": "web", "port": 53, "protocol": "tcp"}]}
    made = [(await api.post("/v1/instances", json=ask(owner=f"u{n}", spec=spec))).json()["endpoints"] for n in range(3)]
    assert len({e["port"] for ends in made for e in ends}) == 6
    assert made[0][0]["protocol"] == "udp" and made[0][0]["command"] == f"nc -u localhost {made[0][0]['port']}"


async def test_capacity_and_ids(api):
    made = [(await api.post("/v1/instances", json=ask(owner=f"u{n}"))).json() for n in range(5)]
    assert len({i["id"] for i in made}) == 5 and all(i["id"][0].isalpha() and len(i["id"]) == 12 for i in made)
    full = await api.post("/v1/instances", json=ask(owner="u99"))
    assert full.status_code == 429 and full.json()["error"]["code"] == "capacity"


@pytest.mark.parametrize("change", [{"ttl_seconds": 0}, {"ttl_seconds": "60"}, {"ttl_seconds": True}, {"ttl_seconds": 10**9}, {"owner": "a b"}, {"owner": None}, {"challenge": "x" * 80},
                                    {"flag": "a\nb"}, {"flag": 5}, {"id": "UPPER"}, {"id": "../../nodes"}, {"spec": None}])
async def test_instance_refused(api, change):
    r = await api.post("/v1/instances", json=ask(**change))
    assert r.status_code == 422 and r.json()["error"]["message"]


async def test_bad_bodies(api):
    for body in (b"", b"[]", b"{", b"\xff"):
        assert (await api.post("/v1/instances", content=body)).status_code == 400
    assert (await api.get("/v1/instances/..%2F..%2Fnodes")).status_code == 404


async def test_cluster(api):
    data = (await api.get("/v1/cluster")).json()
    assert data["instances"] == {"running": 0, "starting": 0, "limit": 5} and data["builder"]["ok"] and data["registry"]["ok"]
    assert data["nodes"][0]["cpu_capacity"] == "8000m" and data["nodes"][0]["memory_capacity"] == "16384Mi"
