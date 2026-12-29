"""Instances on Kubernetes. The namespace of an instance is its record: who, which challenge, until when.

Every replica runs the same supervisor loop over its own cached view. Each action in it is idempotent, so
they can all do the same work at once without stepping on each other.
"""
import asyncio
import hashlib
import json
import logging
import re
import secrets
import socket
import time

from . import diagnose
from . import manifests as m
from . import nodes
from .connectivity import Connectivity
from .endpoints import build_endpoints
from .errors import ApiError, capacity, not_found
from .kube import Cache, Kube, KubeError
from .reach import Reach
from .times import after, iso, now, parse
from .workers import BUILD

log = logging.getLogger("arena.instances")

UNLOCK = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"
# «reaching» is a guess that another replica may already have settled: it never overwrites «ready».
PUBLISH = """
if ARGV[1] == 'reaching' then
  if string.sub(redis.call('GET', KEYS[1]) or '', 1, 6) == 'ready|' then return end
  ARGV[1] = 'starting'
end
redis.call('SET', KEYS[1], ARGV[1] .. '|' .. ARGV[2], 'EX', 30)
"""
# Room for one more? Counts what exists plus what every replica is creating right now, so the limit holds under a stampede.
RESERVE = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
local used, seen = 0, {}
for i = 5, #ARGV do seen[ARGV[i]] = true; used = used + 1 end
for _, id in ipairs(redis.call('ZRANGE', KEYS[1], 0, -1)) do if not seen[id] then used = used + 1 end end
if used >= tonumber(ARGV[3]) then return 0 end
redis.call('ZADD', KEYS[1], ARGV[2], ARGV[4])
return 1
"""
STARTS = "arena:starts"  # id -> when to forget it
ABANDONED = 180  # seconds after which a half-created instance is removed
DEPENDENCY_PATIENCE = 90
INNER_PATIENCE = 45  # what an inner service has to open its port before the instance goes on without it
UDP_SETTLE = 8  # nobody can tell from outside whether a UDP port listens: this long in motion counts as ready
PORT_REST = 1800  # seconds a released port waits before going to somebody else, if there are others
CRASHES = 5  # after so many nothing excuses a service
SETTLE, SETTLE_BLIND = 2, 20  # seconds from «ready» until others can count on a service: its port answers, or it has none to try
SANDBOX_PATIENCE = 25  # what a pod with its own users has to get its network before trying without them
REACH_PATIENCE = 25  # after this, a healthy container is announced even if our own check cannot reach it


def _slim_pod(pod):
    meta, status = pod["metadata"], pod.get("status", {})
    container = pod["spec"]["containers"][0]
    return {
        "metadata": {k: meta.get(k) for k in ("name", "namespace", "uid", "resourceVersion", "labels", "creationTimestamp", "deletionTimestamp")},
        "status": {k: status.get(k) for k in ("phase", "reason", "message", "conditions", "containerStatuses")},
        "image": container["image"], "memory": container["resources"]["limits"]["memory"], "node": pod["spec"].get("nodeName"), "own_users": pod["spec"].get("hostUsers") is False, "probed": "readinessProbe" in container,
    }


def _slim_deployment(item):
    meta, status = item["metadata"], item.get("status", {})
    return {"metadata": {k: meta.get(k) for k in ("name", "namespace", "uid", "resourceVersion", "creationTimestamp")},
            "host_users": m.HOST_USERS in meta.get("annotations", {}),
            "waits": [w for w in meta.get("annotations", {}).get(m.WAITS, "").split(",") if w],
            "replicas": item["spec"].get("replicas", 1), "ready": status.get("readyReplicas", 0),
            "refused": next((c.get("message") for c in status.get("conditions", []) if c["type"] == "ReplicaFailure" and c["status"] == "True"), None)}


def _crashing(state):
    """Kubernetes may take over a minute to go from «terminated» to «CrashLoopBackOff»; what never ends by itself is crashing already."""
    current = state.get("state", {})
    return bool(current.get("terminated")) or (current.get("waiting") or {}).get("reason") == "CrashLoopBackOff"


def _stuck(pod):
    """It has a machine, but not even its network after a while: the pod itself cannot be created."""
    conditions = {c["type"]: c for c in pod["status"]["conditions"] or []}
    placed = conditions.get("PodScheduled", {})
    return placed.get("status") == "True" and conditions.get("PodReadyToStartContainers", {}).get("status") == "False" and _age(placed["lastTransitionTime"]) > SANDBOX_PATIENCE


def _users_key(image):
    return "arena:host-users:" + hashlib.sha256(image.encode()).hexdigest()[:32]


def _age(stamp):
    return (now() - parse(stamp)).total_seconds() if stamp else 0


class KubernetesBackend:
    def __init__(self, config, redis, kube=None):
        self.config, self.redis, self.kube = config, redis, kube
        self.unlock, self.publish = redis.register_script(UNLOCK), redis.register_script(PUBLISH)
        self.reserve = redis.register_script(RESERVE)
        self.wake, self.tasks = asyncio.Event(), []
        self.logs_seen = {}  # (pod uid, restarts) -> last lines, for explanations
        self.worked = set()  # uid of the pods with their own users that got to be ready
        self.ports_used, self.ports_seen = set(), {}  # port -> when it was last in use
        self.published = {}  # id -> (state, when)
        self.usage = (0, None)
        self.reach, self.connections, self.confirming = Reach(config, redis), Connectivity(config), {}

    async def start(self):
        self.kube = self.kube or Kube()
        mine = "app.kubernetes.io/managed-by=arena," + m.INSTANCE
        self.namespaces = Cache(self.kube, "/api/v1/namespaces", mine, self.wake.set)
        self.pods = Cache(self.kube, "/api/v1/pods", mine, self.wake.set, _slim_pod)
        self.deployments = Cache(self.kube, "/apis/apps/v1/deployments", mine, self.wake.set, _slim_deployment)
        caches = (self.namespaces, self.pods, self.deployments)
        self.tasks = [asyncio.create_task(c.run()) for c in caches]
        try:
            async with asyncio.timeout(60):
                await asyncio.gather(*(c.synced.wait() for c in caches))
        except TimeoutError:
            raise RuntimeError("the Kubernetes API does not answer, or the service account lacks permissions")
        self.tasks.append(asyncio.create_task(self._supervise()))

    async def stop(self):
        tasks = [*self.tasks, *self.confirming.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.reach.close()
        await self.connections.close()
        await self.kube.close()

    # -- reading, always from memory

    def _namespace(self, instance_id):
        return self.namespaces.of().get(m.place(self.config, instance_id).namespace) or next(
            (ns for ns in self.namespaces.of().values() if ns["metadata"]["labels"][m.INSTANCE] == instance_id), None)

    def _view(self, ns):
        meta = ns["metadata"]
        extra = json.loads(meta["annotations"].get(m.META, "{}"))
        status, problem, _ = self._inspect(ns)
        status = "starting" if status == "reaching" else status
        return {"id": meta["labels"][m.INSTANCE], "challenge": meta["labels"][m.CHALLENGE], "owner": meta["labels"][m.OWNER], "status": status,
                "created_at": meta["annotations"][m.CREATED], "expires_at": meta["annotations"][m.EXPIRES], "endpoints": extra.get("endpoints", []), "problem": problem,
                "node": ", ".join(sorted({p["node"] for p in self.pods.of(meta["name"]).values() if p["node"]})) or None}

    def _inspect(self, ns):
        """(status, problem, log to fetch for a better explanation). «reaching»: healthy, but not yet seen from outside."""
        meta = ns["metadata"]
        if meta.get("deletionTimestamp") or ns.get("status", {}).get("phase") == "Terminating" or parse(meta["annotations"][m.EXPIRES]) <= now():
            return "stopping", None, None
        if m.META not in meta["annotations"]:
            return "starting", None, None
        extra = json.loads(meta["annotations"][m.META])
        results = [("starting", None, None) if m.REACHED not in meta["annotations"] and self._needs_host_users(meta["name"], s, extra["services"]) else self._service_state(meta["name"], s, extra["services"]) for s in extra["services"]]
        # When two crash together it is usually because the inner one, the database, drags the web down.
        failed = [r for _, r in sorted(zip((s["public"] for s in extra["services"]), results), key=lambda x: x[0]) if r[0] == "failed"]
        chosen = next(iter(failed), None) or next((r for r in results if r[0] != "ready"), None)
        return chosen or ("ready" if m.REACHED in meta["annotations"] else "reaching", None, None)

    def _needs_host_users(self, namespace, service, services):
        """Whether it fails in a way that having users of its own may explain: a disk or an image that does not admit them. A challenge comes
        before an extra barrier, so it is started again without it. If the fault was its own, it will fail the same way and then it is said.

        Never once it has worked: a player could make it crash on purpose to take the barrier away."""
        pod = self._pod(namespace, service["name"])
        if pod is None or not pod["own_users"] or pod["metadata"]["uid"] in self.worked:
            return False
        status, problem, _ = self._service_state(namespace, service, services)
        if status == "ready":
            self.worked.add(pod["metadata"]["uid"])
        return _stuck(pod) or (status == "failed" and problem["code"] in ("cannot_start", "crash"))

    def _service_state(self, namespace, service, services):
        name, ports, public = service["name"], service["ports"], service["public"]
        deployment = self.deployments.of(namespace).get(name)
        pod, starting = self._pod(namespace, name), ("starting", None, None)
        if pod is None:
            if deployment and deployment["refused"] and _age(deployment["metadata"]["creationTimestamp"]) > 10:
                return "failed", diagnose.rejected(deployment["refused"]), None
            return starting
        status = pod["status"]
        conditions = {c["type"]: c for c in status["conditions"] or []}
        if status["phase"] == "Failed" and status["reason"] == "Evicted":
            return "failed", diagnose.disk_full(name) if "ephemeral" in (status["message"] or "") else diagnose.no_room(status["message"]), None
        scheduled = conditions.get("PodScheduled", {})
        if scheduled.get("status") == "False" and _age(pod["metadata"]["creationTimestamp"]) > 10:
            return "failed", diagnose.no_room(scheduled.get("message")), None
        state = next(iter(status["containerStatuses"] or []), None)
        if state is None:
            return starting
        running = state.get("state", {}).get("running")
        if running and service.get("udp") and not ports and _age(running.get("startedAt")) < UDP_SETTLE:
            return starting
        if state.get("ready"):
            return "ready", None, None
        waiting, stopped = state.get("state", {}).get("waiting") or {}, state.get("state", {}).get("terminated")
        ended = stopped or state.get("lastState", {}).get("terminated") or {}
        reason, restarts, key = waiting.get("reason", ""), state.get("restartCount", 0), (pod["metadata"]["uid"], state.get("restartCount", 0))
        fetch = None if key in self.logs_seen else (namespace, pod["metadata"]["name"], key, not stopped)
        if reason in ("ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull"):
            return "failed", diagnose.image_pull(name, pod["image"], waiting.get("message")), None
        if reason in ("CreateContainerConfigError", "CreateContainerError"):
            return "failed", diagnose.cannot_start(name, waiting.get("message")), None
        if ended.get("reason") == "OOMKilled" and restarts:
            return "failed", diagnose.out_of_memory(name, pod["memory"]), None
        if ended.get("reason") in ("StartError", "ContainerCannotRun"):
            return "failed", diagnose.cannot_start(name, ended.get("message")), None
        others = [s["name"] for s in services if s["name"] != name]
        if _crashing(state) and restarts and (restarts >= CRASHES or not any(self._excuses(namespace, name, other, ended.get("startedAt")) for other in others)):
            return "failed", diagnose.crash(name, ended.get("exitCode"), self.logs_seen.get(key) or ended.get("message")), fetch
        if running and ports:
            waited = _age(running.get("startedAt"))
            text = self.logs_seen.get(key)
            live = (namespace, pod["metadata"]["name"], key, False)
            if waited > self.config.startup_timeout:
                if not public:  # nobody promised that an inner port is open: do not block the instance for it
                    return "ready", None, None
                return "failed", diagnose.port_closed(name, ports[0], text), live if text is None else None
            if public and waited > 15:
                if text and diagnose.conclusive(text, ports[0]):
                    return "failed", diagnose.port_closed(name, ports[0], text), None
                return "starting", None, live if int(waited) % 10 < 2 else None
            if not public and waited > INNER_PATIENCE:
                return "ready", None, None
        if running and not ports:
            return "ready", None, None
        return starting

    def _pod(self, namespace, service):
        pods = [p for p in self.pods.of(namespace).values() if p["metadata"]["labels"].get(m.SERVICE) == service and not p["metadata"]["deletionTimestamp"]]
        return max(pods, key=lambda p: p["metadata"]["creationTimestamp"], default=None)

    def _excuses(self, namespace, crashed, other, began):
        """Whether `crashed`, whose last try began at `began`, may have ended only because `other` was not ready yet."""
        pod = self._pod(namespace, other)
        if pod is None:
            return crashed not in self.deployments.of(namespace).get(other, {}).get("waits", ())  # unless it is `other` who waits
        state = next(iter(pod["status"]["containerStatuses"] or []), None) or {}
        if _crashing(state) and state["restartCount"]:
            return False  # it is not getting ready either
        running = state.get("state", {}).get("running")
        if not running or not began:
            return True
        ready = next((c for c in pod["status"]["conditions"] or [] if c["type"] == "Ready" and c["status"] == "True"), None)
        # Without a port to try, or if it never opens, being ready is a guess.
        settled = _age(ready["lastTransitionTime"]) - SETTLE if ready and pod["probed"] else _age(running["startedAt"]) - (SETTLE_BLIND if ready else INNER_PATIENCE)
        return settled < _age(began)

    async def list(self, owner=None, challenge=None):
        labels = lambda ns: ns["metadata"]["labels"]  # noqa: E731
        return [self._view(ns) for ns in list(self.namespaces.of().values()) if owner in (None, labels(ns)[m.OWNER]) and challenge in (None, labels(ns)[m.CHALLENGE])]

    async def get(self, instance_id):
        return self._view(await self._find(instance_id))

    async def _find(self, instance_id):
        ns = self._namespace(instance_id)
        if ns is None:  # another replica may have created it a moment ago
            try:
                found = (await self.kube.get("/api/v1/namespaces", labelSelector=f"app.kubernetes.io/managed-by=arena,{m.INSTANCE}={instance_id}"))["items"]
            except KubeError as e:
                raise self._broken(e)
            if not found:
                raise not_found()
            ns = found[0]
            self.namespaces.put(ns)
        return ns

    async def logs(self, instance_id, service, tail):
        meta = (await self._find(instance_id))["metadata"]
        names = [s["name"] for s in json.loads(meta["annotations"].get(m.META, '{"services": []}'))["services"] if service in (None, s["name"])]

        async def one(name):
            pods = [p for p in self.pods.of(meta["name"]).values() if p["metadata"]["labels"].get(m.SERVICE) == name]
            if not pods:
                return ""
            pod = max(pods, key=lambda p: p["metadata"]["creationTimestamp"])["metadata"]["name"]
            text = await self._log(meta["name"], pod, False, tail)
            return text or await self._log(meta["name"], pod, True, tail)

        return dict(zip(names, await asyncio.gather(*(one(n) for n in names))))

    async def _log(self, namespace, pod, previous, tail):
        params = {"tailLines": tail, "limitBytes": 262144, **({"previous": "true"} if previous else {})}
        try:
            return diagnose.plain(await self.kube.request("GET", f"/api/v1/namespaces/{namespace}/pods/{pod}/log", params=params, text=True))
        except KubeError:
            return ""

    # -- changing

    @staticmethod
    def _broken(error):
        log.error("kubernetes: %s", error)
        return ApiError(503, "cluster_unavailable", "Los servidores de retos no responden ahora mismo.", "Vuelve a intentarlo en un minuto.", str(error)[:1000])

    async def create(self, instance_id, challenge, owner, spec, flag, ttl):
        lock, mine = m.lock_name(challenge, owner), secrets.token_hex(8)
        deadline = time.monotonic() + 30
        while not await self.redis.set(lock, mine, nx=True, ex=90):
            if time.monotonic() > deadline:
                raise ApiError(409, "busy", "Tu instancia se está preparando.", "Espera unos segundos.")
            await asyncio.sleep(0.15)
        try:
            return await self._create(instance_id, challenge, owner, spec, flag, ttl)
        except KubeError as e:
            raise self._broken(e)
        finally:
            await self.unlock(keys=[lock], args=[mine])

    async def _create(self, instance_id, challenge, owner, spec, flag, ttl):
        found = await self.kube.get("/api/v1/namespaces", labelSelector=f"app.kubernetes.io/managed-by=arena,{m.CHALLENGE}={challenge},{m.OWNER}={owner}")
        for ns in found["items"]:
            self.namespaces.put(ns)
            if self._inspect(ns)[0] != "stopping":
                return self._view(ns), False
        if self._namespace(instance_id):  # by its label: the name changes with the token
            raise ApiError(409, "id_taken", "Ese identificador ya está en uso.", "Vuelve a intentarlo.")
        await self._reserve(instance_id)
        created, where = now(), m.place(self.config, instance_id)
        body = m.namespace(where, challenge, owner, iso(created), iso(after(ttl)), m.baseline(spec))
        try:
            ns = await self.kube.create("/api/v1/namespaces", body)
        except KubeError as e:
            await self.redis.zrem(STARTS, instance_id)
            if e.status == 409:
                raise ApiError(409, "id_taken", "Ese identificador ya está en uso.", "Vuelve a intentarlo.")
            raise
        try:
            machines = await self.machines()
            direct = any(e["protocol"] != "http" for e in spec["expose"])
            door = await self._only_door(machines) if direct and self.config.allowed_networks else None
            endpoints = await self._populate(where, spec, flag, machines, door)
            extra = {"endpoints": endpoints, "door": door, "services": [self._summary(s, spec) for s in spec["services"]]}
            ns = await self.kube.merge(f"/api/v1/namespaces/{where.namespace}", {"metadata": {"annotations": {m.META: json.dumps(extra, ensure_ascii=False)}}})
        except BaseException:
            await asyncio.shield(self._remove(ns))
            raise
        self.namespaces.put(ns)
        await self.redis.zadd(STARTS, {instance_id: time.time() + 10})  # by then every replica has seen it
        await self._publish(instance_id, "starting", ns["metadata"]["annotations"][m.EXPIRES])
        log.info("instance %s created: challenge %s, owner %s", instance_id, challenge, owner)
        return self._view(ns), True

    @staticmethod
    def _summary(service, spec):
        public = [e for e in spec["expose"] if e["service"] == service["name"] and e["protocol"] != "udp"]
        udp = any(e["service"] == service["name"] and e["protocol"] == "udp" for e in spec["expose"])
        ports = [e["port"] for e in public] + [p for p in service["ports"] if p not in [e["port"] for e in public]]
        return {"name": service["name"], "ports": ports, "public": bool(public), "udp": udp}

    async def _reserve(self, instance_id):
        alive = [ns["metadata"]["labels"][m.INSTANCE] for ns in self.namespaces.of().values()]
        if not await self.reserve(keys=[STARTS], args=[time.time(), time.time() + 90, self.config.max_instances, instance_id, *alive]):
            raise capacity()

    async def _host_users(self, services):
        """Images that did not start with users of their own."""
        found = await self.redis.mget([_users_key(s["image"]) for s in services])
        return {s["image"] for s, known in zip(services, found) if known}

    async def _populate(self, where, spec, flag, machines, door):
        """`door`: see _only_door."""
        base, addresses = f"/namespaces/{where.namespace}", [a for n in machines for a in nodes.addresses(n)]
        ourselves = await self._ourselves() if self.config.allowed_networks else []
        # Our own check arrives from the address of a machine or of a replica.
        direct_sources = [*self.config.allowed_networks, *ourselves, *(f"{a}/{128 if ':' in a else 32}" for a in addresses)] if door else []
        core, net = f"/api/v1{base}", f"/apis/networking.k8s.io/v1{base}"
        calls = [self.kube.create(f"{net}/networkpolicies", p) for p in m.network_policies(self.config, where, spec, addresses, direct_sources)]
        calls.append(self.kube.create(f"{core}/resourcequotas", m.quota(where, spec)))
        if flag is not None:
            calls.append(self.kube.create(f"{core}/secrets", m.flag_secret(where, flag)))
        if self.config.registry_username:
            calls.append(self.kube.create(f"{core}/secrets", m.registry_secret(self.config, where)))
        calls += [self.kube.create(f"{core}/services", s) for s in m.internal_services(where, spec)]
        calls += [self.kube.create(f"{core}/services", m.web_service(where, e)) for e in spec["expose"] if e["protocol"] == "http"]
        if web := m.ingress(self.config, where, spec):
            calls += [self.kube.create(f"/apis/traefik.io/v1alpha1{base}/middlewares", x) for x in m.middlewares(self.config, where, ourselves)]
        await _all(calls)
        ports = {}
        for item in spec["expose"]:
            if item["protocol"] != "http":
                ports[(item["service"], item["port"], item["protocol"])] = await self._open_port(core, where, item, bool(door))
        aliases = {}
        for service in spec["services"]:
            if m.odd_aliases(service) and service["ports"]:
                made = await self.kube.create(f"{core}/services", m.alias_service(where, service))
                aliases[service["name"]] = made["spec"]["clusterIP"]
        if aliases:
            await self.kube.create(f"{core}/secrets", m.hosts_secret(where, spec, aliases))
        fit = m.Fit(nodes.for_challenges(self.config, machines), nodes.own_users(self.config, machines))
        without = await self._host_users(spec["services"]) if fit.own_users else ()
        calls = [self.kube.create(f"/apis/apps/v1{base}/deployments", m.deployment(self.config, where, spec, s, flag, bool(aliases), fit._replace(own_users=fit.own_users and s["image"] not in without)))
                 for s in spec["services"]]
        if web:  # after what it points to, or Traefik fills its log with errors
            calls.append(self.kube.create(f"{net}/ingresses", web))
        await _all(calls)
        return build_endpoints(self.config, where.id, spec, ports)

    async def _open_port(self, core, where, item, keep_source=False):
        low, high = self.config.tcp_ports
        self._note_ports()
        # One that has just been released goes last: somebody may still have its address written down.
        fresh = time.monotonic() - PORT_REST
        free = [p for p in range(low, high + 1) if p not in self.ports_used]
        secrets.SystemRandom().shuffle(free)
        free.sort(key=lambda p: max(self.ports_seen.get(p, fresh), fresh))
        for port in free[:40]:
            try:
                await self.kube.create(f"{core}/services", m.direct_service(where, item, port, keep_source))
                return port
            except KubeError as e:
                if e.status != 422 or "allocated" not in e.message:
                    raise
        raise capacity("No queda ningún puerto libre para retos de conexión directa.", f"TCP_PORT_RANGE {low}-{high} is exhausted")

    def _note_ports(self):
        self.ports_used = {e["port"] for ns in self.namespaces.of().values() for e in json.loads(ns["metadata"]["annotations"].get(m.META, "{}")).get("endpoints", []) if e["port"]}
        self.ports_seen.update(dict.fromkeys(self.ports_used, time.monotonic()))

    async def machines(self):
        """Asked every time: what goes where is decided with the machines of this moment."""
        return (await self.kube.get("/api/v1/nodes"))["items"]

    async def _ourselves(self):
        """Addresses of every replica: any of them may be the one that checks an instance."""
        pods = await self.kube.get(f"/api/v1/namespaces/{self.config.system_namespace}/pods", labelSelector="app.kubernetes.io/name=arena,app.kubernetes.io/component=orchestrator")
        return [f"{a}/{128 if ':' in a else 32}" for p in pods["items"] if (a := p["status"].get("podIP"))]

    async def _only_door(self, machines):
        """The machine where players arrive, if it is also the only one that runs challenges. Otherwise None.

        A port of nc is open in every machine, and the one that receives the player hides their address when it passes the connection on to
        another. So the network policy of an instance can only tell who comes from the VPN when both are the same machine. In any other case
        that port is open to whoever reaches the machine, and who reaches it is up to the firewall of the machines and the router."""
        candidates = nodes.matching(machines, nodes.for_challenges(self.config, machines))
        if len(candidates) != 1:
            return None
        try:
            async with asyncio.timeout(3):
                found = await asyncio.get_running_loop().getaddrinfo(self.config.tcp_host, None, type=socket.SOCK_STREAM)
        except (OSError, TimeoutError):
            return None
        return nodes.address(candidates[0]) if {a[4][0] for a in found} <= set(nodes.addresses(candidates[0])) else None

    async def extend(self, instance_id, ttl):
        ns = await self._find(instance_id)
        if self._inspect(ns)[0] == "stopping":
            raise not_found()
        try:
            ns = await self.kube.merge(f"/api/v1/namespaces/{ns['metadata']['name']}", {"metadata": {"uid": ns["metadata"]["uid"], "annotations": {m.EXPIRES: iso(after(ttl))}}})
        except KubeError as e:
            raise not_found() if e.status in (404, 409) else self._broken(e)
        self.namespaces.put(ns)
        return self._view(ns)

    async def delete(self, instance_id):
        try:
            ns = await self._find(instance_id)
        except ApiError as e:
            if e.status == 404:
                return
            raise
        await self._remove(ns)

    async def _remove(self, ns, unless_changed=False):
        """`unless_changed`: do nothing if someone extended the instance after we looked."""
        meta = ns["metadata"]
        if not re.fullmatch(m.PREFIX + r"[a-z0-9]{12,20}", meta["name"]):
            raise RuntimeError(f"refusing to delete {meta['name']}")
        conditions = {"uid": meta["uid"], **({"resourceVersion": meta["resourceVersion"]} if unless_changed else {})}
        try:
            gone = await self.kube.delete(f"/api/v1/namespaces/{meta['name']}", {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions": conditions})
            if gone.get("kind") == "Namespace":
                self.namespaces.put(gone)
        except KubeError as e:
            if e.status not in (404, 409):
                raise self._broken(e)
            if e.status == 409:
                return
        try:  # now, not when the namespace gets to it: without its services, Traefik would log errors meanwhile
            await self.kube.delete(f"/apis/networking.k8s.io/v1/namespaces/{meta['name']}/ingresses/arena")
        except KubeError as e:
            if e.status != 404:
                log.warning("%s: %s", meta["name"], e)
        instance_id = meta["labels"][m.INSTANCE]
        self.published.pop(instance_id, None)
        await self.redis.zrem(STARTS, instance_id)
        await self.redis.set(f"arena:state:{instance_id}", "gone", ex=7 * 86400)

    # -- supervisor

    async def _supervise(self):
        while True:
            try:
                async with asyncio.timeout(2):
                    await self.wake.wait()
            except TimeoutError:
                pass
            self.wake.clear()
            self._note_ports()
            for ns in list(self.namespaces.of().values()):
                try:
                    await self._attend(ns)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("%s: %s", ns["metadata"]["name"], getattr(e, "detail", None) or e)
            alive = {p["metadata"]["uid"] for group in self.pods.items.values() for p in group.values()}
            self.logs_seen = {k: v for k, v in self.logs_seen.items() if k[0] in alive}
            self.worked &= alive
            await asyncio.sleep(0.2)

    async def _attend(self, ns):
        meta = ns["metadata"]
        if meta.get("deletionTimestamp"):
            return
        instance_id, expires = meta["labels"][m.INSTANCE], meta["annotations"][m.EXPIRES]
        if parse(expires) <= now() or (m.META not in meta["annotations"] and _age(meta["annotations"][m.CREATED]) > ABANDONED):
            log.info("instance %s has ended", instance_id)
            return await self._remove(ns, unless_changed=True)
        if m.META not in meta["annotations"]:
            return
        deployments = self.deployments.of(meta["name"])
        for name, item in deployments.items():
            if item["waits"] and item["replicas"] == 0:
                ready = all(deployments.get(w, {}).get("ready") for w in item["waits"])
                if ready or _age(item["metadata"]["creationTimestamp"]) > DEPENDENCY_PATIENCE:
                    self.deployments.put(await self.kube.merge(f"/apis/apps/v1/namespaces/{meta['name']}/deployments/{name}", {"spec": {"replicas": 1}}))
        services = json.loads(meta["annotations"][m.META])["services"]
        for name in [s["name"] for s in services if m.REACHED not in meta["annotations"] and self._needs_host_users(meta["name"], s, services)]:
            log.info("%s of instance %s does not start with users of its own: trying without them", name, instance_id)
            self.deployments.put(await self.kube.merge(f"/apis/apps/v1/namespaces/{meta['name']}/deployments/{name}",
                                                       {"metadata": {"annotations": {m.HOST_USERS: "true"}}, "spec": {"template": {"spec": {"hostUsers": None}}}}))
        status, _, fetch = self._inspect(ns)
        if fetch:
            namespace, pod, key, previous = fetch
            self.logs_seen[key] = await self._log(namespace, pod, previous, 40) or (await self._log(namespace, pod, False, 40) if previous else "")
        if status == "reaching" and instance_id not in self.confirming:
            task = self.confirming[instance_id] = asyncio.create_task(self._confirm(ns))
            task.add_done_callback(lambda _: self.confirming.pop(instance_id, None))
        await self._publish(instance_id, status, expires)

    async def _confirm(self, ns):
        """Writes down that players can get in. It is kept in the namespace, so every replica says the same."""
        meta = ns["metadata"]
        extra = json.loads(meta["annotations"][m.META])
        instance_id, endpoints, deadline = meta["labels"][m.INSTANCE], extra["endpoints"], time.monotonic() + REACH_PATIENCE
        try:
            doors = [extra["door"]] if extra.get("door") else [a for n in await self.machines() if nodes.is_ready(n) and (a := nodes.address(n))]
            while not await self.reach.answers(instance_id, endpoints, doors):
                if time.monotonic() > deadline:
                    log.warning("instance %s is healthy, but our own check cannot reach it", instance_id)
                    break
                current = self._namespace(instance_id)
                if current is None or m.REACHED in current["metadata"]["annotations"] or self._inspect(current)[0] != "reaching":
                    return
                await asyncio.sleep(0.4)
            await self._publish(instance_id, "ready", meta["annotations"][m.EXPIRES])  # first the gate, so nobody is told «ready» and then «starting»
            self.namespaces.put(await self.kube.merge(f"/api/v1/namespaces/{meta['name']}", {"metadata": {"uid": meta["uid"], "annotations": {m.REACHED: iso(now())}}}))
            changed = [name for name, d in self.deployments.of(meta["name"]).items() if d["host_users"]]
            for image in {p["image"] for name in changed if (p := self._pod(meta["name"], name))}:  # next time it goes straight
                await self.redis.set(_users_key(image), "1", ex=7 * 86400)
        except KubeError as e:
            if e.status not in (404, 409):
                log.warning("instance %s: %s", instance_id, e)

    async def _publish(self, instance_id, status, expires):
        """Tells the gate what to show. Short-lived, so a stale «starting» can never block a healthy instance."""
        value = (status, int(parse(expires).timestamp()))
        last, when = self.published.get(instance_id, (None, 0))
        if last != value or time.monotonic() - when > 10:
            await self.publish(keys=[f"arena:state:{instance_id}"], args=value)
            self.published[instance_id] = (value, time.monotonic())

    async def cluster(self):
        when, usage = self.usage
        if usage is None or time.monotonic() - when > 5:
            usage = await self._usage()
            self.usage = (time.monotonic(), usage)
        states = [self._inspect(ns)[0] for ns in self.namespaces.of().values()]
        return {**usage, "instances": {"running": states.count("ready"), "starting": states.count("starting") + states.count("reaching"), "limit": self.config.max_instances}}

    async def _usage(self):
        try:
            machines, pods = await asyncio.gather(self.machines(), self.kube.get("/api/v1/pods", resourceVersion="0"))
        except KubeError as e:
            raise self._broken(e)
        used = {n["metadata"]["name"]: nodes.nothing() for n in machines}
        for pod in pods["items"]:
            entry = used.get(pod["spec"].get("nodeName"))
            if entry is None or pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
                continue
            for container in pod["spec"]["containers"]:
                asked = container.get("resources", {}).get("requests", {})
                entry["cpu"] += nodes.cpu(asked.get("cpu", "0"))
                entry["memory"] += nodes.memory(asked.get("memory", "0"))
            labels = pod["metadata"].get("labels", {})
            if instance := labels.get(m.INSTANCE):
                entry["instances"].add(instance)
            entry["builds"] += BUILD in labels
        return {"nodes": [nodes.view(n, used[n["metadata"]["name"]]) for n in machines], "isolation": nodes.isolation(self.config, machines)}

    async def change_node(self, name, wanted):
        try:
            patch = nodes.change(self.config, await self.machines(), name, wanted)
            await self.kube.merge(f"/api/v1/nodes/{name}", patch)
        except KubeError as e:
            raise self._broken(e)
        log.info("machine %s: %s", name, wanted)
        self.usage = (0, None)
        return next(n for n in (await self.cluster())["nodes"] if n["name"] == name)

    async def connectivity(self):
        try:
            return await self.connections.read(self.kube, await self.machines())
        except KubeError as e:
            raise self._broken(e)


async def _all(calls):
    """Wait for every call before failing, so nothing is still being created while we clean up."""
    for result in await asyncio.gather(*calls, return_exceptions=True):
        if isinstance(result, BaseException):
            raise result

