"""Builds images with buildctl on the machine of that build (workers.py) and stores them in the registry (registry.py).

What travels between both is one folder, an OCI layout: it starts with the cache of the previous build of that service and ends
with the image and its new cache. BuildKit only asks for the layers it lacks and only sends the new ones.
"""
import asyncio
import base64
import collections
import json
import logging
import os
import re
import shutil
import tempfile
import time
from contextlib import asynccontextmanager

import httpx

from .builds import BuildError
from .diagnose import plain
from .errors import issue
from .explain import build_problem
from .registry import DIGEST, LayoutError, Registry, read_json
from .workers import Workers

log = logging.getLogger("arena.buildkit")
STEP = re.compile(r"^\[(?:[\w.-]+ )?\s*(\d+)/(\d+)\]")
CACHE = "cache"
MAX_STEPS = 5000


REGISTRY_DOWN = issue("registry_unavailable", "El almacén donde guardamos los retos construidos no responde.", "No es culpa de tu reto. Espera unos minutos y vuelve a construir. Si se repite, avisa a la organización.")


class BuildkitRunner:
    def __init__(self, config, backend):
        self.config, self.registry, self.workers = config, Registry(config), Workers(config, backend)
        self.running, self.discard, self.ok, self.registry_ok = self.workers.running, self.workers.discard, self.workers.ok, self.registry.ok

    async def close(self):
        await self.registry.close()

    @asynccontextmanager
    async def open(self, build_id, folder):
        """The machine for one build, gone at the end whatever happens."""
        if not await self.registry.ok():  # better now than after building everything
            raise BuildError(REGISTRY_DOWN)
        keys = tempfile.mkdtemp(prefix="keys-", dir=folder)
        try:
            address = await self.workers.start(build_id, keys)
            yield Builder(self, build_id, folder, keys, address)
        finally:
            await asyncio.shield(self.workers.discard(build_id))


class Builder:
    def __init__(self, runner, build_id, folder, keys, address):
        self.config, self.registry, self.workers = runner.config, runner.registry, runner.workers
        self.build_id, self.folder = build_id, folder
        self.base = ["buildctl", "--addr", address, "--tlsservername", "server", "--tlscacert", f"{keys}/server.pem", "--tlscert", f"{keys}/client.pem", "--tlskey", f"{keys}/client.key"]
        # The other side is not trusted and may ask buildctl for credentials: it runs with an empty home and nothing of our environment.
        home = tempfile.mkdtemp(prefix="home-", dir=folder)
        # No build can reach our registry; this only says so at once and clearly.
        self.policy = os.path.join(home, "policy.json")
        with open(self.policy, "w") as f:
            json.dump({"rules": [{"action": "DENY", "selector": {"identifier": f"docker-image://{address.split('/')[0]}/*", "matchType": "WILDCARD"}}
                                 for address in (self.config.registry_push, self.config.registry_pull)]}, f)
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "DOCKER_CONFIG": home}

    async def build(self, root, plan, repository, emit, progress):
        """Returns (image pinned by digest, ports its configuration declares)."""
        build, image = plan["build"], plan["image"]
        extra = plan["copies"] or plan["user"] or plan["workdir"]
        layout = tempfile.mkdtemp(prefix="layout-", dir=self.folder)
        digest = None
        if build:
            if build["inline"]:
                dockerfile = os.path.join(tempfile.mkdtemp(dir=self.folder), "Dockerfile")
                with open(dockerfile, "w") as f:
                    f.write(build["inline"])
            else:
                dockerfile = os.path.join(root, build["dockerfile"])
            # BUILDKIT_* arguments change how the builder itself works.
            options = {f"build-arg:{k}": v for k, v in build["args"].items() if not k.startswith("BUILDKIT_")}
            if build["target"]:
                options["target"] = str(build["target"])
            previous = await self._previous(repository, layout)
            more = [f"--source-policy-file={self.policy}", f"--export-cache=type=local,dest={layout},tag={CACHE},mode=max,ignore-error=true"]
            if previous:
                more.append(f"--import-cache=type=local,src={layout},digest={previous}")
            data = await self._solve(os.path.join(root, build["context"]), dockerfile, options, layout, more, emit, lambda f, s: progress(f * (0.8 if extra else 0.95), s))
            digest = data["containerimage.digest"]
            await self._keep(repository, layout, data.get("cache.manifest"))
        if extra:
            # Bind mounts, «user» and «working_dir» of the compose file become a last layer of the image.
            context, dockerfile = await asyncio.to_thread(self._wrap, root, self.folder, plan, "base" if build else image)
            base = [f"--oci-layout=base={layout}", f"--opt=context:base=oci-layout://base@{digest}"] if build else []
            data = await self._solve(context, dockerfile, {}, layout, base, emit, lambda f, s: progress((0.8 if build else 0) + f * (0.15 if build else 0.95), s))
            digest = data["containerimage.digest"]
        await progress(0.97, "Guardando la imagen")
        try:
            await self.registry.push(repository, f"b{int(time.time())}", layout, digest)
        except httpx.HTTPError as e:
            raise BuildError({**REGISTRY_DOWN, "detail": repr(e)[:1000]})
        host = self.config.registry_pull
        return f"{host if '/' in host else host + '/arena'}/{repository}@{digest}", _ports(layout, digest)

    async def _previous(self, repository, layout):
        try:
            return await self.registry.pull(repository, CACHE, layout, self.config.max_image_mb << 19)
        except (httpx.HTTPError, LayoutError, OSError, ValueError) as e:
            log.warning("build %s goes without cache: %r", self.build_id, e)
        shutil.rmtree(layout)
        os.mkdir(layout)

    async def _keep(self, repository, layout, described):
        try:
            await self.registry.push(repository, CACHE, layout, json.loads(described)["digest"])
        except Exception as e:  # it only makes the next one slower
            log.warning("build %s leaves no cache: %r", self.build_id, e)

    @staticmethod
    def _wrap(root, folder, plan, image):
        work = tempfile.mkdtemp(dir=folder)
        context, lines = os.path.join(work, "context"), [f"FROM {image}"]
        os.mkdir(context)
        for number, (source, target) in enumerate(plan["copies"]):
            origin, name = os.path.join(root, source), str(number)
            _copy(origin, os.path.join(context, name))
            lines.append("COPY " + json.dumps([f"{name}/" if os.path.isdir(origin) else name, target.rstrip("/") + ("/" if os.path.isdir(origin) else "")]))
        if plan["workdir"]:
            lines.append(f"WORKDIR {plan['workdir']}")
        if plan["user"]:
            lines.append(f"USER {plan['user']}")
        dockerfile = os.path.join(work, "Dockerfile")
        with open(dockerfile, "w") as f:
            f.write("\n".join(lines) + "\n")
        return context, dockerfile

    async def _solve(self, context, dockerfile, options, layout, more, emit, progress):
        """Runs one build and leaves the image in `layout`. Returns what buildctl says about it."""
        fd, metadata = tempfile.mkstemp(prefix="meta-", dir=self.folder)
        os.close(fd)
        args = self.base + ["build", "--progress=rawjson", "--frontend=dockerfile.v0", f"--local=context={context}", f"--local=dockerfile={os.path.dirname(dockerfile)}",
                            f"--opt=filename={os.path.basename(dockerfile)}", f"--output=type=oci,tar=false,dest={layout}", f"--metadata-file={metadata}", *more]
        args += [f"--opt={k}={v}" for k, v in options.items()]
        process = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                                                       env=self.env, limit=1 << 24)
        guard = asyncio.create_task(self._guard(process, layout))
        try:
            error, lines = await self._follow(process.stderr, emit, progress)
            code = await process.wait()
            if guard.done() and guard.result():
                raise BuildError(guard.result())
            if code:
                emit(error or "La construcción ha fallado.")
                problem = build_problem(error, lines)
                if problem["code"] == "builder_down":
                    problem = await self._post_mortem() or problem
                raise BuildError(problem)
            with open(metadata) as f:
                data = json.load(f)
            if not DIGEST.match(str(data.get("containerimage.digest"))):
                raise LayoutError("the builder did not say which image it made")
            return data
        finally:
            guard.cancel()
            if process.returncode is None:
                process.kill()
                await process.wait()

    async def _guard(self, process, layout):
        """Stops a build that sends too much or whose machine is gone. Returns why."""
        turn = 0
        while True:
            await asyncio.sleep(0.5)
            turn += 1
            problem = None
            if await asyncio.to_thread(_weight, layout) > self.config.max_image_mb << 20:
                problem = issue("image_too_big", f"La imagen del reto pesa más de {self.config.max_image_mb} MB comprimida.", "Parte de una imagen más pequeña (las «slim» o «alpine») y borra lo que solo haga falta para construir.")
            elif turn % 10 == 0:
                problem = await self.workers.ended(self.build_id)
            if problem:
                if process.returncode is None:
                    process.kill()
                return problem

    async def _post_mortem(self):
        for _ in range(16):  # Kubernetes takes a moment to write down why it stopped
            if problem := await self.workers.ended(self.build_id):
                return problem
            await asyncio.sleep(0.5)

    async def _follow(self, stream, emit, progress):
        """Turn buildctl's JSON events into log lines and progress. Returns (final error, last lines)."""
        announced, done, tail, error = set(), {}, collections.deque(maxlen=200), []
        partial = {}  # the output of a step arrives cut anywhere, even in the middle of a word

        def say(raw):
            if line := plain(raw.decode("utf-8", "replace")).rstrip():
                tail.append(line)
                emit(f"  {line}")
        async for raw in stream:
            try:
                event = json.loads(raw)
            except ValueError:
                if not raw.startswith(b"time="):  # notes of buildctl to itself
                    error.append(raw.decode("utf-8", "replace").strip())
                continue
            if not isinstance(event, dict):
                continue
            if len(done) + len(partial) > MAX_STEPS:
                raise BuildError(issue("build_failed", "La construcción tiene demasiados pasos.", "Junta varias órdenes en una sola línea RUN."))
            step = None
            for vertex in event.get("vertexes") or []:
                name, digest = vertex.get("name", ""), vertex["digest"]
                done[digest] = bool(vertex.get("completed"))
                if name.startswith("[internal]") or name.startswith(("importing cache", "exporting cache", "[auth]")):
                    continue
                if vertex.get("started") and digest not in announced:
                    announced.add(digest)
                    emit(name.replace("exporting to oci image format", "Guardando la imagen"))
                    step = "Guardando la imagen" if name.startswith("exporting") else f"Paso {m[1]} de {m[2]}" if (m := STEP.match(name)) else "Descargando la imagen base"
                if vertex.get("cached"):
                    emit("  ya estaba hecho de antes")
            for entry in event.get("logs") or []:
                source = (entry.get("vertex"), entry.get("stream"))
                *whole, partial[source] = (partial.get(source, b"") + base64.b64decode(entry.get("data") or "")).split(b"\n")
                for line in whole:
                    say(line)
                if len(partial[source]) > 1 << 16:
                    say(partial.pop(source))
            if done:
                await progress(sum(done.values()) / (len(done) + 1), step or "Construyendo")
        for line in partial.values():
            say(line)
        return "\n".join(line for line in error if line)[-4000:], list(tail)


def _ports(layout, digest):
    """[(port, udp)] as the finished image declares them with EXPOSE, including what it inherits from its base. The TCP ones go first."""
    try:
        declared = read_json(layout, read_json(layout, digest)[1]["config"]["digest"])[1]["config"].get("ExposedPorts") or {}
        return sorted(((int(p.split("/")[0]), p.endswith("/udp")) for p in declared), key=lambda x: (x[1], x[0]))
    except (LayoutError, KeyError, TypeError, ValueError, AttributeError):
        return []


def _weight(folder):
    """Bytes on disk, counting at least a block per file so that a million empty ones weigh too."""
    total = 0
    for place, _, files in os.walk(folder):
        for name in files:
            try:
                total += max(os.lstat(os.path.join(place, name)).st_size, 4096)
            except FileNotFoundError:
                pass
    return total


def _copy(origin, target):
    if os.path.isdir(origin):
        shutil.copytree(origin, target, symlinks=True)
    else:
        shutil.copy2(origin, target)

