"""Build queue. The work runs in the replica that received the archive; progress lives in Valkey, so any replica can answer."""
import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
import time

from .analyze import analyze
from .archive import discard, extract
from .errors import ApiError, invalid, issue
from .spec import clean_spec
from .times import iso, now

log = logging.getLogger("arena.builds")

KEEP = 24 * 3600
BEAT, DEAD_AFTER, SWEEP = 5, 30, 20
MAX_LINES, MAX_LINE = 5000, 2000
SLOTS = "arena:builds:slots"
ACTIVE = ("queued", "building")
CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]")

TAKE_SLOT = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then return 0 end
redis.call('ZADD', KEYS[1], ARGV[3], ARGV[4])
return 1
"""
# A build ends once: whoever comes second (cancel against finish) changes nothing.
FINISH = """
local status = redis.call('HGET', KEYS[1], 'status')
if status ~= 'queued' and status ~= 'building' then return 0 end
for i = 1, #ARGV, 2 do redis.call('HSET', KEYS[1], ARGV[i], ARGV[i + 1]) end
return 1
"""

INTERRUPTED = issue("build_interrupted", "La construcción se cortó porque la plataforma se reinició.", "Vuelve a lanzarla: no tienes que subir nada otra vez.")


class BuildError(Exception):
    def __init__(self, problem):
        super().__init__(problem["message"])
        self.problem = problem


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:60].strip("-")


def merge(analysis, override):
    """The author's corrections win; what they do not mention comes from the archive."""
    spec = analysis["spec"]
    if override is None:
        if analysis["problems"]:
            raise blocked(analysis["problems"][0])
        return clean_spec(spec, images_required=False)
    hard = [p for p in analysis["problems"] if p["code"] != "port_unknown"]
    if hard:
        raise blocked(hard[0])
    if not isinstance(override, dict) or not isinstance(override.get("services"), list):
        raise invalid("La configuración de despliegue no tiene el formato esperado.")
    known = {s["name"]: s for s in (spec or {}).get("services", [])}
    services = []
    for service in override["services"]:
        base = known.get(service.get("name")) if isinstance(service, dict) else None
        if base is None:
            raise invalid("Hay un servicio que no está en el ZIP.", "Vuelve a analizar el ZIP antes de construir.")
        services.append({**{k: v for k, v in base.items() if k in ("depends_on", "aliases", "empty_dirs", "command", "args", "ports", "networks")}, **service, "image": base["image"]})
    return clean_spec({**override, "services": services}, images_required=False, expose_required=False)


def blocked(problem):
    return ApiError(422, problem["code"], problem["message"], problem["hint"])


class Builds:
    def __init__(self, config, redis, runner):
        self.config, self.redis, self.runner = config, redis, runner
        self.tasks, self.turn, self.stopping = {}, asyncio.Lock(), False
        self.take_slot, self.finish_script = redis.register_script(TAKE_SLOT), redis.register_script(FINISH)

    async def start(self):
        self.sweeper = asyncio.create_task(self._sweep())

    async def stop(self):
        self.stopping = True
        self.sweeper.cancel()
        for task in list(self.tasks.values()):
            task.cancel()
        await asyncio.gather(self.sweeper, *self.tasks.values(), return_exceptions=True)
        await self.runner.close()

    # -- requests

    async def create(self, archive, key, override):
        key = slug(key)
        if not key:
            raise invalid("Falta el nombre corto del reto.", "Ponle un nombre con letras o números.", "invalid_key")
        folder = tempfile.mkdtemp(prefix="build-")
        try:
            root, _ = await asyncio.to_thread(extract, archive, os.path.join(folder, "src"), self.config.max_unpacked_mb << 20)
            result = await asyncio.to_thread(analyze, root, (self.config.registry_push, self.config.registry_pull))
            if result.kind == "static":
                problem = next(iter(result.problems), None)
                raise blocked(problem) if problem else ApiError(422, "nothing_to_build", "En el ZIP no hay ningún Dockerfile ni docker-compose.yml.", "Añade un Dockerfile, o publica el reto solo con ficheros.")
            spec = merge(result.result(), override)
            build_id = "b" + secrets.token_hex(12)
            name = f"arena:build:{build_id}"
            async with self.redis.pipeline() as pipe:
                pipe.hset(name, mapping={"id": build_id, "key": key, "status": "queued", "progress": 0, "step": "En cola", "created_at": iso(now()), "beat": time.time()})
                pipe.expire(name, KEEP)
                await pipe.execute()
        except BaseException:
            discard(folder)
            raise
        task = asyncio.create_task(self._run(build_id, key, folder, root, result.plans, spec))
        self.tasks[build_id] = task
        task.add_done_callback(lambda _: (self.tasks.pop(build_id, None), discard(folder)))
        return await self.get(build_id)

    async def get(self, build_id, log_from=0):
        name = f"arena:build:{build_id}"
        async with self.redis.pipeline() as pipe:
            pipe.hgetall(name)
            pipe.lrange(f"{name}:log", max(log_from, 0), -1)
            data, lines = await pipe.execute()
        if not data:
            raise ApiError(404, "build_not_found", "Esa construcción ya no existe.", "Vuelve a lanzarla.")
        if data["status"] in ACTIVE and time.time() - float(data["beat"]) > DEAD_AFTER:
            await self._finish(build_id, "failed", error=INTERRUPTED)
            return await self.get(build_id, log_from)
        return {
            "id": data["id"], "key": data["key"], "status": data["status"], "progress": int(data["progress"]), "step": data["step"],
            "log": lines, "next_log": max(log_from, 0) + len(lines),
            "spec": json.loads(data["spec"]) if data.get("spec") else None, "error": json.loads(data["error"]) if data.get("error") else None,
            "created_at": data["created_at"], "finished_at": data.get("finished_at"),
        }

    async def cancel(self, build_id):
        await self.get(build_id)
        await self._finish(build_id, "cancelled")
        if task := self.tasks.get(build_id):
            task.cancel()

    # -- work

    async def _finish(self, build_id, status, spec=None, error=None):
        steps = {"succeeded": "Construido", "failed": "Ha fallado", "cancelled": "Cancelado"}
        fields = {"status": status, "step": steps[status], "finished_at": iso(now())}
        if status == "succeeded":
            fields.update(progress=100, spec=json.dumps(spec))
        if error:
            fields["error"] = json.dumps(error)
        await self.finish_script(keys=[f"arena:build:{build_id}"], args=[x for pair in fields.items() for x in pair])

    async def _beat(self, build_id, owner):
        """Proves this replica is alive, and notices a cancellation asked to another one."""
        name = f"arena:build:{build_id}"
        while True:
            try:
                if await self.redis.hget(name, "status") not in ACTIVE:
                    owner.cancel()
                    return
                await self.redis.hset(name, "beat", time.time())
                await self.redis.zadd(SLOTS, {build_id: time.time() + DEAD_AFTER}, xx=True)
            except Exception:
                log.warning("build %s: heartbeat failed", build_id)
            await asyncio.sleep(BEAT / 2)

    async def _sweep(self):
        """Removes the machines of builds that ended without anybody to tidy up, such as those of a replica that died."""
        while True:
            try:
                for build_id in await self.runner.running():
                    status, beat = await self.redis.hmget(f"arena:build:{build_id}", "status", "beat")
                    if build_id not in self.tasks and (status not in ACTIVE or time.time() - float(beat) > DEAD_AFTER):
                        log.info("build %s: removing its machine", build_id)
                        await self.runner.discard(build_id)
            except Exception as e:
                log.warning("sweep of builds: %s", e)
            await asyncio.sleep(SWEEP)

    async def _run(self, build_id, key, folder, root, plans, spec):
        name = f"arena:build:{build_id}"
        writer = LogWriter(self.redis, name)
        beat = asyncio.create_task(self._beat(build_id, asyncio.current_task()))
        try:
            async with self.turn:
                while not await self.take_slot(keys=[SLOTS], args=[time.time(), self.config.build_concurrency, time.time() + DEAD_AFTER, build_id]):
                    await asyncio.sleep(0.5)
            await self.redis.hset(name, mapping={"status": "building", "step": "Preparando"})
            async with asyncio.timeout(self.config.build_timeout):
                async with self.runner.open(build_id, folder) as builder:
                    spec = await self._build_all(builder, key, root, plans, spec, writer)
            await writer.flush()
            await self._finish(build_id, "succeeded", spec=spec)
        except asyncio.CancelledError:
            if self.stopping:
                await self._finish(build_id, "failed", error=INTERRUPTED)
        except TimeoutError:
            await writer.flush()
            await self._finish(build_id, "failed", error=issue("build_timeout", f"La construcción ha pasado de {self.config.build_timeout // 60} minutos y la hemos parado.", "Usa una imagen base más pequeña o quita descargas largas del Dockerfile."))
        except BuildError as e:
            await writer.flush()
            await self._finish(build_id, "failed", error=e.problem)
        except Exception:
            log.exception("build %s failed", build_id)
            await self._finish(build_id, "failed", error=issue("build_internal", "La construcción ha fallado por un problema de la plataforma, no de tu reto.", "Inténtalo de nuevo. Si se repite, avisa a la organización."))
        finally:
            beat.cancel()
            try:
                await writer.flush()
                await self.redis.zrem(SLOTS, build_id)
            except Exception:
                log.warning("build %s: could not release its slot", build_id)

    async def _build_all(self, builder, key, root, plans, spec, writer):
        pending = [s for s in spec["services"] if needs_build(plans[s["name"]])]
        ports = {}
        for index, service in enumerate(pending):
            async def progress(fraction, step, index=index, label=service["name"]):
                await writer.progress(int(95 * (index + min(fraction, 1)) / len(pending)), f"{label}: {step}")

            def emit(line, label=service["name"]):
                writer.line(f"[{label}] {line}" if len(pending) > 1 else line)

            # The slash keeps «a-b» with «c» apart from «a» with «b-c»: the cache of a challenge is only for that challenge.
            service["image"], ports[service["name"]] = await builder.build(root, plans[service["name"]], f"{key}/{service['name']}", emit, progress)
        if not spec["expose"]:
            for name, found in ports.items():
                if found:
                    port, udp = found[0]
                    writer.line(f"La imagen dice que escucha en el puerto {port}{' (UDP)' if udp else ''}.")
                    spec["expose"] = [{"service": name, "port": port, "protocol": "udp" if udp else "http" if port not in (22, 1337, 9999) else "tcp", "label": ""}]
                    break
        try:
            return clean_spec(spec)
        except ApiError as e:
            raise BuildError(issue(e.code, e.message, e.hint))


def needs_build(plan):
    return bool(plan["build"] or plan["copies"] or plan["user"] or plan["workdir"])


class LogWriter:
    """Batches lines so a chatty build does not mean one round trip per line."""

    def __init__(self, redis, name):
        self.redis, self.name = redis, name
        self.pending, self.total, self.percent, self.step, self.last = [], 0, 0, "", 0.0

    def line(self, text):
        for part in str(text).split("\n"):
            part = CONTROL.sub("", part.rsplit("\r", 1)[-1] if part.rstrip("\r").count("\r") else part).rstrip()
            if not part or self.total > MAX_LINES:
                continue
            self.total += 1
            self.pending.append(part[:MAX_LINE] if self.total <= MAX_LINES else "… el registro sigue, pero es demasiado largo para mostrarlo entero.")

    async def progress(self, percent, step):
        self.percent, self.step = max(percent, self.percent), step[:200]
        if time.monotonic() - self.last > 0.4:
            await self.flush()

    async def flush(self):
        self.last = time.monotonic()
        lines, self.pending = self.pending, []
        async with self.redis.pipeline() as pipe:
            if lines:
                pipe.rpush(f"{self.name}:log", *lines)
                pipe.expire(f"{self.name}:log", KEEP)
            if self.step:
                pipe.hset(self.name, mapping={"progress": self.percent, "step": self.step})
                self.step = ""
            await pipe.execute()
