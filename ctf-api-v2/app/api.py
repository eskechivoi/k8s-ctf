import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException

from . import telemetry
from .analyze import analyze
from .archive import discard, extract
from .builds import Builds
from .config import Config
from .endpoints import build_endpoints
from .errors import ApiError, invalid, not_found
from .memory import MemoryBackend, MemoryRunner
from .spec import clean_spec

log = logging.getLogger("arena.api")
INSTANCE_ID = re.compile(r"[a-z][a-z0-9]{11}\Z")
LABEL = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?\Z")
MAX_TTL = 48 * 3600
ALPHABET = "abcdefghijklmnopqrstuvwxyz"


def new_id():
    return secrets.choice(ALPHABET) + "".join(secrets.choice(ALPHABET + "0123456789") for _ in range(11))


def _ttl(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TTL:
        raise invalid("La duración de la instancia no es válida.", "Tiene que estar entre un segundo y 48 horas.", "invalid_ttl")
    return value


def _text(value, what):
    if not LABEL.match(str(value or "")):
        raise invalid(f"El dato «{what}» no es válido.", code="invalid_request")
    return str(value)


def _flag(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 512 or re.search(r"[\x00-\x1f\x7f]", value):
        raise invalid("La flag no es válida.", "Usa como mucho 512 caracteres, en una sola línea.", "invalid_flag")
    return value


async def _json(request):
    try:
        data = json.loads(await _body(request, 1 << 20))
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_request", "La petición no tiene el formato esperado.")
    return data


async def _body(request, limit):
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise ApiError(413, "too_big", "La petición es demasiado grande.")
    return body


def create_app(config=None, backend=None, runner=None, redis=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = config or Config.from_env()
    if len(config.token) < 16:
        raise SystemExit("ORCHESTRATOR_TOKEN must have at least 16 characters")
    if config.token_previous and len(config.token_previous) < 16:
        raise SystemExit("ORCHESTRATOR_TOKEN_PREVIOUS must have at least 16 characters, or be empty")
    if config.user_namespaces not in ("auto", "on", "off"):
        raise SystemExit("USER_NAMESPACES must be auto, on or off")
    if config.backend not in ("kubernetes", "memory"):
        raise SystemExit("BACKEND must be kubernetes or memory")
    redis = redis or Redis.from_url(config.redis_url, decode_responses=True, socket_timeout=5, socket_connect_timeout=3, health_check_interval=30)
    if backend is None and config.backend == "memory":
        backend, runner = MemoryBackend(config, lambda *a: build_endpoints(config, *a)), MemoryRunner()
    elif backend is None:
        from .buildkit import BuildkitRunner
        from .kubernetes import KubernetesBackend

        backend = KubernetesBackend(config, redis)
        runner = BuildkitRunner(config, backend)
    builds = Builds(config, redis, runner)
    analyses = asyncio.Semaphore(4)
    tokens = [t.encode() for t in (config.token, config.token_previous) if t]

    @asynccontextmanager
    async def lifespan(_):
        await backend.start()
        await builds.start()
        yield
        await builds.stop()
        await backend.stop()
        await redis.aclose()

    async def authorised(request: Request):
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not any([hmac.compare_digest(given.strip().encode(), t) for t in tokens]):
            raise ApiError(401, "unauthorized", "Falta el permiso para usar este servicio.", "Revisa que ORCHESTRATOR_TOKEN sea el mismo en los dos lados.")

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    secured = [Depends(authorised)]

    @app.exception_handler(ApiError)
    async def on_api_error(_, e):
        return JSONResponse(e.body(), e.status)

    @app.exception_handler(HTTPException)
    async def on_http_error(_, e):
        text = {404: "Esa dirección no existe.", 405: "Esa operación no existe."}.get(e.status_code, "La petición no es válida.")
        return JSONResponse(ApiError(e.status_code, "http_error", text, detail=str(e.detail)).body(), e.status_code)

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(_, e):
        where = ", ".join(".".join(map(str, x["loc"])) for x in e.errors())
        return JSONResponse(ApiError(422, "invalid_request", "Algún dato de la petición no es válido.", detail=where).body(), 422)

    @app.exception_handler(RedisError)
    async def on_redis_error(_, e):
        log.error("valkey: %s", type(e).__name__)
        return JSONResponse(ApiError(503, "store_unavailable", "La plataforma no puede atender esto ahora mismo.", "Vuelve a intentarlo en un minuto.", "Valkey no responde").body(), 503)

    @app.exception_handler(Exception)
    async def on_error(_, e):
        return JSONResponse(ApiError(500, "internal", "Ha fallado algo en la plataforma.", "Vuelve a intentarlo. Si se repite, avisa a la organización.", type(e).__name__).body(), 500)

    @asynccontextmanager
    async def uploaded(request):
        """The multipart fields and the archive on disk, removed at the end."""
        limit = config.max_archive_mb << 20
        too_big = ApiError(413, "too_big", f"El comprimido pesa más de {config.max_archive_mb} MB.", "Quita lo que no haga falta, o descárgalo desde el Dockerfile.")
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > limit + (1 << 20):
            raise too_big
        received, receive = 0, request._receive

        async def counted():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit + (1 << 20):
                raise too_big
            return message

        request._receive = counted
        async with request.form(max_files=1, max_fields=10, max_part_size=1 << 20) as form:
            archive = form.get("archive")
            if not hasattr(archive, "file"):
                raise ApiError(400, "archive_missing", "No ha llegado ningún fichero.", "Elige el ZIP de tu reto y vuelve a subirlo.")
            folder = tempfile.mkdtemp(prefix="upload-")
            path = os.path.join(folder, "archive")

            def copy():
                with open(path, "wb") as out:
                    shutil.copyfileobj(archive.file, out, 1 << 20)

            try:
                await asyncio.to_thread(copy)
                yield path, form
            finally:
                await asyncio.to_thread(discard, folder)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.post("/v1/analyze", dependencies=secured)
    async def post_analyze(request: Request):
        async with uploaded(request) as (path, _), analyses:
            def work():
                folder = path + ".d"
                root, warnings = extract(path, folder, config.max_unpacked_mb << 20)
                result = analyze(root, (config.registry_push, config.registry_pull)).result()
                result["warnings"] = warnings + result["warnings"]
                return result

            return await asyncio.to_thread(work)

    @app.post("/v1/builds", status_code=202, dependencies=secured)
    async def post_build(request: Request):
        async with uploaded(request) as (path, form):
            raw = form.get("spec")
            try:
                override = json.loads(raw) if raw else None
            except (ValueError, TypeError):
                raise invalid("La configuración de despliegue no tiene el formato esperado.")
            return await builds.create(path, form.get("key"), override)

    @app.get("/v1/builds/{build_id}", dependencies=secured)
    async def get_build(build_id: str, log_from: int = 0):
        return await builds.get(build_id, log_from)

    @app.delete("/v1/builds/{build_id}", status_code=204, dependencies=secured)
    async def delete_build(build_id: str):
        await builds.cancel(build_id)
        return Response(status_code=204)

    def known(instance_id):
        if not INSTANCE_ID.match(instance_id):
            raise not_found()
        return instance_id

    @app.post("/v1/instances", status_code=202, dependencies=secured)
    async def post_instance(request: Request):
        data = await _json(request)
        instance_id = data.get("id") or new_id()
        if not isinstance(instance_id, str) or not INSTANCE_ID.match(instance_id):
            raise invalid("El identificador de la instancia no es válido.", code="invalid_request")
        instance, created = await backend.create(instance_id, _text(data.get("challenge"), "challenge"), _text(data.get("owner"), "owner"),
                                                 clean_spec(data.get("spec")), _flag(data.get("flag")), _ttl(data.get("ttl_seconds")))
        if not created:
            raise ApiError(409, "already_exists", "Ya tienes una instancia de este reto en marcha.", "Úsala, o párala y arranca otra.", instance)
        return instance

    @app.get("/v1/instances", dependencies=secured)
    async def list_instances(owner: str | None = None, challenge: str | None = None):
        return {"instances": await backend.list(owner, challenge)}

    @app.get("/v1/instances/{instance_id}", dependencies=secured)
    async def get_instance(instance_id: str):
        return await backend.get(known(instance_id))

    @app.post("/v1/instances/{instance_id}/extend", dependencies=secured)
    async def extend_instance(instance_id: str, request: Request):
        return await backend.extend(known(instance_id), _ttl((await _json(request)).get("ttl_seconds")))

    @app.delete("/v1/instances/{instance_id}", status_code=204, dependencies=secured)
    async def delete_instance(instance_id: str):
        if INSTANCE_ID.match(instance_id):
            await backend.delete(instance_id)
        return Response(status_code=204)

    @app.get("/v1/instances/{instance_id}/logs", dependencies=secured)
    async def get_logs(instance_id: str, service: str | None = None, tail: int = 200):
        return {"services": await backend.logs(known(instance_id), service, min(max(tail, 1), 2000))}

    @app.get("/v1/instances/{instance_id}/telemetry", dependencies=secured)
    async def get_telemetry(instance_id: str):
        known(instance_id)
        if config.backend == "memory":
            data = await backend.telemetry(instance_id)
            if data is None:
                raise not_found()
            return data
        data = await telemetry.read(redis, instance_id)
        if not data["requests"]:
            await backend.get(instance_id)
        return data

    @app.get("/v1/cluster", dependencies=secured)
    async def get_cluster():
        cluster, builder, registry = await asyncio.gather(backend.cluster(), runner.ok(), runner.registry_ok())
        return {**cluster, "builder": {"ok": builder}, "registry": {"ok": registry}}

    @app.patch("/v1/nodes/{name}", dependencies=secured)
    async def patch_node(name: str, request: Request):
        return await backend.change_node(name, await _json(request))

    @app.get("/v1/connectivity", dependencies=secured)
    async def get_connectivity():
        return await backend.connectivity()

    return app
