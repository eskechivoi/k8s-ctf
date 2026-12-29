"""The machine where one build runs: a pod with its own BuildKit, alive only as long as that build.

Every process in it belongs to the author as far as security goes: a RUN line may leave something behind that takes over buildkitd.
So the pod never gets a password nor sees another author's work. It receives one upload and hands back an image, which the
orchestrator checks and stores (registry.py).
"""
import asyncio
import json
import logging
import os
import re
import time

from . import nodes
from .builds import BuildError
from .errors import issue
from .kube import KubeError
from .manifests import MANAGED, PRIVATE

log = logging.getLogger("arena.workers")
BUILD = "arena.build"
PORT = 1234
START_PATIENCE = 240  # the first one on a node also downloads BuildKit
ROOM_PATIENCE = 90

DOWN = issue("builder_down", "El servicio de construcción no responde.", "No es culpa de tu reto. Espera un minuto y vuelve a intentarlo.")
NO_ROOM = issue("builder_no_room", "Ahora mismo no queda sitio en los servidores para construir el reto.", "Espera unos minutos y vuelve a construir. Si pasa a menudo, avisa a la organización: hay que añadir un servidor.")


def pod(config, build_id, selector):
    limits, requests = dict(config.build_resources.get("limits", {})), dict(config.build_resources.get("requests", {}))
    body = {
        "restartPolicy": "Never", "automountServiceAccountToken": False, "enableServiceLinks": False, "terminationGracePeriodSeconds": 0,
        "activeDeadlineSeconds": config.build_timeout + START_PATIENCE,  # even if nobody is left to delete it
        "securityContext": {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000},
        "containers": [{
            "name": "buildkitd", "image": config.build_image,
            "args": ["--config=/etc/buildkit/buildkitd.toml", f"--addr=tcp://0.0.0.0:{PORT}", "--tlscacert=/etc/buildkit/client.pem", "--tlscert=/etc/buildkit/server.pem",
                     "--tlskey=/etc/buildkit/server.key", "--oci-worker-no-process-sandbox"],
            "resources": {"limits": {**limits, "ephemeral-storage": config.build_disk}, "requests": {**requests, "ephemeral-storage": "1Gi"}},
            # Rootless: root inside is user 1000 outside. It creates user namespaces, which the default seccomp and AppArmor profiles forbid.
            "securityContext": {"privileged": False, "seccompProfile": {"type": "Unconfined"}, "appArmorProfile": {"type": "Unconfined"}},
            "volumeMounts": [{"name": "own", "mountPath": "/etc/buildkit", "readOnly": True}, {"name": "work", "mountPath": "/home/user/.local/share/buildkit"}],
        }],
        "volumes": [{"name": "own", "secret": {"secretName": build_id, "defaultMode": 0o440}}, {"name": "work", "emptyDir": {"sizeLimit": config.build_disk}}],
    }
    if selector:
        body["nodeSelector"] = selector
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": build_id, "labels": {**MANAGED, BUILD: build_id}}, "spec": body}


def _owned(made, kind, version, **rest):
    """Kubernetes deletes it by itself when the pod goes away."""
    meta = made["metadata"]
    return {"apiVersion": version, "kind": kind, "metadata": {"name": meta["name"], "labels": meta["labels"], "ownerReferences": [
        {"apiVersion": "v1", "kind": "Pod", "name": meta["name"], "uid": meta["uid"]}]}, **rest}


def settings(config, made, keys):
    """Valid for this build only: its own certificate, and the only client it answers to."""
    toml = "[worker.oci]\n  gc = false\n  max-parallelism = 4\n"
    if mirror := config.docker_mirror:
        toml += f"[registry.\"docker.io\"]\n  mirrors = [{json.dumps(mirror)}]\n[registry.{json.dumps(mirror)}]\n  http = true\n"
    return _owned(made, "Secret", "v1", type="Opaque", immutable=True, stringData={"buildkitd.toml": toml, **{k: keys[k] for k in ("client.pem", "server.pem", "server.key")}})


def internet(made, node_addresses):
    """Added to the closed network of the namespace, which only lets in the orchestrator and only lets out to DNS and the mirror."""
    blocked = PRIVATE + sorted(f"{a}/32" for a in node_addresses if ":" not in a)
    return _owned(made, "NetworkPolicy", "networking.k8s.io/v1", spec={"podSelector": {"matchLabels": {BUILD: made["metadata"]["name"]}}, "policyTypes": ["Egress"],
                                                                      "egress": [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": blocked}}]}]})


async def certificates(folder):
    """Two self-signed certificates, each side trusting exactly the other one. Returns {file name: text}."""
    async def make(name, usage):
        process = await asyncio.create_subprocess_exec(
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-noenc", "-days", "2", "-subj", f"/CN={name}", "-addext", f"subjectAltName=DNS:{name}",
            "-addext", f"extendedKeyUsage={usage}", "-keyout", os.path.join(folder, f"{name}.key"), "-out", os.path.join(folder, f"{name}.pem"),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, error = await process.communicate()
        if process.returncode:
            raise RuntimeError(error.decode(errors="replace")[-500:])

    await asyncio.gather(make("server", "serverAuth"), make("client", "clientAuth"))
    result = {}
    for name in ("client.pem", "server.pem", "server.key"):
        with open(os.path.join(folder, name)) as f:
            result[name] = f.read()
    return result


class Workers:
    """`backend` gives the connection to Kubernetes and the machines."""

    def __init__(self, config, backend):
        self.config, self.backend = config, backend
        self.base = f"/api/v1/namespaces/{config.build_namespace}"
        self.health = (0, False)

    @property
    def kube(self):
        return self.backend.kube

    async def start(self, build_id, folder):
        """Returns the address of its BuildKit once it answers. `folder` gets the keys."""
        keys, machines = await asyncio.gather(certificates(folder), self.backend.machines())
        made = await self._create(build_id, nodes.for_builds(self.config, machines))
        await asyncio.gather(self.kube.create(f"{self.base}/secrets", settings(self.config, made, keys)),
                             self.kube.create(f"/apis/networking.k8s.io/v1/namespaces/{self.config.build_namespace}/networkpolicies", internet(made, [a for n in machines for a in nodes.addresses(n)])))
        begun = time.monotonic()
        while True:
            status = (await self.kube.get(f"{self.base}/pods/{build_id}")).get("status", {})
            waited = time.monotonic() - begun
            if status.get("phase") in ("Failed", "Succeeded"):
                raise self._down(build_id, status)
            if address := status.get("podIP"):
                try:
                    async with asyncio.timeout(1):
                        _, writer = await asyncio.open_connection(address, PORT)
                    writer.close()
                    return f"tcp://{f'[{address}]' if ':' in address else address}:{PORT}"
                except (OSError, TimeoutError):
                    pass
            unplaced = any(c["type"] == "PodScheduled" and c["status"] == "False" for c in status.get("conditions", []))
            if unplaced and waited > ROOM_PATIENCE:
                raise BuildError({**NO_ROOM, "detail": json.dumps(status.get("conditions"))[:1000]})
            if waited > START_PATIENCE:
                raise self._down(build_id, status)
            await asyncio.sleep(0.2)

    async def _create(self, build_id, selector):
        for _ in range(ROOM_PATIENCE):
            try:
                return await self.kube.create(f"{self.base}/pods", pod(self.config, build_id, selector))
            except KubeError as e:
                if "exceeded quota" not in e.message:
                    raise
            await asyncio.sleep(1)  # the previous ones are still going away
        raise BuildError(NO_ROOM)

    @staticmethod
    def _down(build_id, status):
        log.error("the machine of build %s did not work: %s", build_id, json.dumps(status)[:2000])
        return BuildError({**DOWN, "detail": json.dumps(status.get("containerStatuses") or status.get("conditions"))[:1000]})

    async def ended(self, build_id):
        """Why its machine is no longer there, or None if it goes on."""
        try:
            status = (await self.kube.get(f"{self.base}/pods/{build_id}")).get("status", {})
        except KubeError as e:
            return DOWN if e.status == 404 else None
        if status.get("phase") not in ("Failed", "Succeeded"):
            return None
        ended = next(iter(status.get("containerStatuses") or []), {}).get("state", {}).get("terminated") or {}
        if status.get("reason") == "Evicted":
            if re.search("ephemeral|emptydir", status.get("message", ""), re.I):
                return issue("build_disk", f"La construcción ha ocupado más disco del que hay para cada una ({self.config.build_disk}).", "Usa una imagen base más pequeña y borra lo que descargues en la misma línea RUN.")
            return NO_ROOM
        if ended.get("reason") == "OOMKilled":
            limit = self.config.build_resources.get("limits", {}).get("memory", "")
            return issue("build_memory", f"La construcción se ha quedado sin memoria ({limit}).", "Si compilas algo grande, hazlo con menos procesos a la vez (por ejemplo «make -j2») o usa un paquete ya compilado.")
        return {**DOWN, "detail": json.dumps(status)[:1000]}

    async def discard(self, build_id):
        try:
            await self.kube.delete(f"{self.base}/pods/{build_id}", {"apiVersion": "v1", "kind": "DeleteOptions", "gracePeriodSeconds": 0})
        except KubeError as e:
            if e.status != 404:
                log.warning("the machine of build %s stays for the next sweep: %s", build_id, e)

    async def running(self):
        return [p["metadata"]["name"] for p in (await self.kube.get(f"{self.base}/pods", labelSelector=BUILD))["items"]]

    async def ok(self):
        """Whether a build could start now, asked with a rehearsal: permissions, admission policy and namespace."""
        when, healthy = self.health
        if when and time.monotonic() - when < 20:
            return healthy
        try:
            await self.kube.request("POST", f"{self.base}/pods", pod(self.config, "rehearsal", {}), params={"dryRun": "All"})
            healthy = True
        except KubeError as e:
            healthy = "exceeded quota" in e.message
            if not healthy:
                log.error("builds cannot start: %s", e)
        self.health = (time.monotonic(), healthy)
        return healthy
