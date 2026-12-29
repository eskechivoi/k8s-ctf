"""BACKEND=memory: the same API with nothing behind it, for developing the plugin and testing it without a cluster.

To rehearse errors: an image containing "no-existe" cannot be pulled; the variable ARENA_SIMULATE set to "crash",
"port" or "slow" on any service crashes it, never opens its port, or takes 20 s to start; a Dockerfile with
«RUN false» or «RUN exit 1» does not build. The three machines change as real ones would, and one that does not accept
challenges has no way out to Internet, to see how a broken connection looks.
"""
import asyncio
import hashlib
import os
import re
import time
from contextlib import asynccontextmanager

from . import diagnose, nodes
from .archive import read_text
from .builds import BuildError
from .connectivity import SERVICE, describe
from .errors import capacity, not_found
from .explain import build_problem
from .times import after, iso, now


class MemoryRunner:
    @asynccontextmanager
    async def open(self, build_id, folder):
        yield self

    async def running(self):
        return []

    async def close(self):
        pass

    async def build(self, root, plan, repository, emit, progress):
        build = plan["build"]
        text = (build["inline"] or read_text(os.path.join(root, build["dockerfile"]))) if build else f"FROM {plan['image']}"
        steps = [line.strip() for line in text.splitlines() if re.match(r"\s*(FROM|RUN|COPY|ADD|WORKDIR)\b", line, re.I)][:12]
        for number, step in enumerate(steps, 1):
            emit(f"[{number}/{len(steps)}] {step}")
            await progress(number / (len(steps) + 1), f"Paso {number} de {len(steps)}")
            await asyncio.sleep(0.4)
            if re.fullmatch(r"RUN\s+(false|exit 1)", step, re.I):
                raise BuildError(build_problem(f'failed to solve: process "/bin/sh -c {step[4:]}" did not complete successfully: exit code: 1', [step]))
        await progress(1, "Guardando la imagen")
        await asyncio.sleep(0.4)
        return f"registry.invalid/arena/{repository}@sha256:{hashlib.sha256(text.encode()).hexdigest()}", []

    async def ok(self):
        return True

    async def registry_ok(self):
        return True


def machine(name, address, cpu, memory, labels={}):
    """As Kubernetes describes it."""
    return {"metadata": {"name": name, "labels": labels}, "spec": {}, "status": {
        "addresses": [{"type": "InternalIP", "address": address}], "allocatable": {"cpu": str(cpu), "memory": f"{memory}Gi"},
        "conditions": [{"type": "Ready", "status": "True"}, *({"type": t, "status": "False"} for t in nodes.PRESSURE)],
        "runtimeHandlers": [{"name": "", "features": {"userNamespaces": True}}],
        "nodeInfo": {"kubeletVersion": "v1.36.8+k3s1", "osImage": "Ubuntu 24.04.3 LTS", "kernelVersion": "6.8.0-90-generic"}}}


class MemoryBackend:
    def __init__(self, config, endpoints):
        self.config, self.endpoints = config, endpoints
        self.nodes = [machine("ctf-control", "10.47.0.20", 8, 16, {"node-role.kubernetes.io/control-plane": "true"}),
                      machine("ctf-retos-1", "10.47.0.31", 8, 16), machine("ctf-retos-2", "10.47.0.32", 8, 16)]
        self.items = {}

    async def start(self):
        pass

    async def stop(self):
        pass

    def _view(self, item):
        age, problem, status = time.time() - item["started"], None, "ready"
        simulate = {s["env"].get("ARENA_SIMULATE") for s in item["spec"]["services"]}
        service = item["spec"]["expose"][0]
        if any("no-existe" in s["image"] for s in item["spec"]["services"]):
            status, problem = "failed", diagnose.image_pull(service["service"], "no-existe", "not found")
        elif "crash" in simulate:
            status, problem = "failed", diagnose.crash(service["service"], 1, "ModuleNotFoundError: No module named 'flask'")
        elif "port" in simulate:
            status, problem = "failed", diagnose.port_closed(service["service"], service["port"], "")
        if age < (20 if "slow" in simulate else 2):
            status, problem = "starting", None
        return {"id": item["id"], "challenge": item["challenge"], "owner": item["owner"], "status": status, "created_at": item["created_at"],
                "expires_at": iso(item["expires"]), "endpoints": item["endpoints"], "problem": problem, "node": item["node"]}

    def _alive(self):
        self.items = {k: v for k, v in self.items.items() if v["expires"] > now()}
        return self.items

    async def create(self, instance_id, challenge, owner, spec, flag, ttl):
        alive = self._alive()
        existing = next((i for i in alive.values() if i["id"] == instance_id or (i["challenge"], i["owner"]) == (challenge, owner)), None)
        if existing:
            return self._view(existing), False
        if len(alive) >= self.config.max_instances:
            raise capacity()
        low, high = self.config.tcp_ports
        free = iter(sorted(set(range(low, high + 1)) - {e["port"] for i in alive.values() for e in i["endpoints"]}))
        try:
            ports = {(e["service"], e["port"], e["protocol"]): next(free) for e in spec["expose"] if e["protocol"] != "http"}
        except StopIteration:
            raise capacity("No queda ningún puerto libre para retos de conexión directa.")
        where = nodes.open_for_challenges(self.config, self.nodes) or self.nodes
        item = {"id": instance_id, "node": where[len(alive) % len(where)]["metadata"]["name"], "challenge": challenge, "owner": owner, "spec": spec, "started": time.time(), "created_at": iso(now()),
                "expires": after(ttl), "endpoints": self.endpoints(instance_id, spec, ports)}
        alive[instance_id] = item
        return self._view(item), True

    async def list(self, owner=None, challenge=None):
        return [self._view(i) for i in self._alive().values() if owner in (None, i["owner"]) and challenge in (None, i["challenge"])]

    async def get(self, instance_id):
        item = self._alive().get(instance_id)
        if item is None:
            raise not_found()
        return self._view(item)

    async def extend(self, instance_id, ttl):
        await self.get(instance_id)
        self.items[instance_id]["expires"] = after(ttl)
        return await self.get(instance_id)

    async def delete(self, instance_id):
        self.items.pop(instance_id, None)

    async def logs(self, instance_id, service, tail):
        await self.get(instance_id)
        names = [s["name"] for s in self.items[instance_id]["spec"]["services"]]
        return {n: f"[simulado] {n} en marcha\n" for n in names if service in (None, n)}

    async def telemetry(self, instance_id):
        """Grows with the age of the instance, so screens have something to draw."""
        item = self._alive().get(instance_id)
        if item is None:
            return None
        minutes = int(time.time() - item["started"]) // 60 + 1
        per_minute = {time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(item["started"] + 60 * m)): 10 + (m * 7) % 23 for m in range(minutes)}
        total = sum(per_minute.values())
        return {"requests": total, "first_at": item["created_at"], "last_at": iso(now()), "peak_per_minute": max(per_minute.values()), "per_minute": per_minute,
                "distinct_paths": min(total, 14), "agents": {"Mozilla/5.0 (X11; Linux x86_64) Firefox/146.0": total - total // 4, "python-requests/2.32": total // 4},
                "clients": {hashlib.sha256(item["owner"].encode()).hexdigest()[:16]: total}}

    async def cluster(self):
        views, used = await self.list(), {n["metadata"]["name"]: nodes.nothing() for n in self.nodes}
        for v in views:
            entry = used[v["node"]]
            entry["cpu"] += 50
            entry["memory"] += 128
            entry["instances"].add(v["id"])
        return {"nodes": [nodes.view(n, used[n["metadata"]["name"]]) for n in self.nodes], "isolation": nodes.isolation(self.config, self.nodes),
                "instances": {"running": sum(v["status"] == "ready" for v in views), "starting": sum(v["status"] == "starting" for v in views), "limit": self.config.max_instances}}

    async def change_node(self, name, wanted):
        patch = nodes.change(self.config, self.nodes, name, wanted)
        self.nodes = [nodes.merged(n, patch) if n["metadata"]["name"] == name else n for n in self.nodes]
        return next(n for n in (await self.cluster())["nodes"] if n["name"] == name)

    async def connectivity(self):
        names = {n["metadata"]["name"]: nodes.address(n) for n in self.nodes}
        reports = {n["metadata"]["name"]: {"checked_at": iso(now()), "peers": {a: {"ok": True, "ms": 0.4, "problem": None} for a in names.values()},
                                           "services": {s: s != "internet" or nodes.is_accepting(n) for s in SERVICE}} for n in self.nodes}
        return describe(names, reports)
