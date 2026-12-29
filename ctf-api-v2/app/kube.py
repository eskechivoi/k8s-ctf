"""Minimal asynchronous Kubernetes client: a handful of verbs over plain dictionaries, plus a watch-backed cache."""
import asyncio
import base64
import json
import logging
import os
import ssl
import tempfile
import time

import httpx
import yaml

log = logging.getLogger("arena.kube")
ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"


class KubeError(Exception):
    def __init__(self, status, reason, message):
        super().__init__(f"{status} {reason}: {message}")
        self.status, self.reason, self.message = status, reason, message


def _from_kubeconfig(path):
    with open(path) as f:
        data = yaml.safe_load(f)
    context = next(c["context"] for c in data["contexts"] if c["name"] == data["current-context"])
    cluster = next(c["cluster"] for c in data["clusters"] if c["name"] == context["cluster"])
    user = next(u["user"] for u in data["users"] if u["name"] == context["user"])
    tls = ssl.create_default_context(cadata=base64.b64decode(cluster["certificate-authority-data"]).decode())
    if "client-certificate-data" in user:
        with tempfile.TemporaryDirectory() as folder:
            names = []
            for key in ("client-certificate-data", "client-key-data"):
                names.append(os.path.join(folder, key))
                with open(names[-1], "wb", opener=lambda p, f: os.open(p, f, 0o600)) as f:
                    f.write(base64.b64decode(user[key]))
            tls.load_cert_chain(*names)
    return cluster["server"], tls, lambda: user.get("token")


def _in_cluster():
    host, port = os.environ["KUBERNETES_SERVICE_HOST"], os.environ["KUBERNETES_SERVICE_PORT"]
    state = {"token": None, "read": 0.0}

    def token():  # rotated by the kubelet
        if time.monotonic() - state["read"] > 60:
            with open(f"{ACCOUNT}/token") as f:
                state.update(token=f.read().strip(), read=time.monotonic())
        return state["token"]

    return f"https://{f'[{host}]' if ':' in host else host}:{port}", ssl.create_default_context(cafile=f"{ACCOUNT}/ca.crt"), token


class Kube:
    def __init__(self):
        path = os.environ.get("KUBECONFIG")
        server, tls, self.token = _from_kubeconfig(path) if path else _in_cluster()
        self.http = httpx.AsyncClient(base_url=server, verify=tls, timeout=httpx.Timeout(20, connect=5, pool=20), trust_env=False,
                                      limits=httpx.Limits(max_connections=60, max_keepalive_connections=20))

    async def close(self):
        await self.http.aclose()

    def _headers(self, extra=None):
        token = self.token()
        return {**({"Authorization": f"Bearer {token}"} if token else {}), **(extra or {})}

    async def request(self, method, path, body=None, params=None, content_type="application/json", text=False):
        for attempt in range(4):
            try:
                r = await self.http.request(method, path, params=params, content=None if body is None else json.dumps(body), headers=self._headers({"Content-Type": content_type}))
            except httpx.ConnectError as e:
                if attempt == 3:
                    raise KubeError(503, "Unreachable", str(e))
                await asyncio.sleep(0.3 * 2**attempt)
                continue
            except httpx.HTTPError as e:
                raise KubeError(503, "Unreachable", type(e).__name__)
            if r.status_code in (429, 503) and attempt < 3:
                await asyncio.sleep(min(float(r.headers.get("retry-after", 0) or 0) or 0.3 * 2**attempt, 3))
                continue
            break
        if r.status_code >= 400:
            try:
                data = r.json()
            except ValueError:
                data = {}
            raise KubeError(r.status_code, data.get("reason", ""), data.get("message", r.text[:300]))
        return r.text if text else r.json()

    async def get(self, path, **params):
        return await self.request("GET", path, params=params)

    async def create(self, path, body):
        return await self.request("POST", path, body)

    async def merge(self, path, body):
        return await self.request("PATCH", path, body, content_type="application/merge-patch+json")

    async def delete(self, path, body=None):
        return await self.request("DELETE", path, body)

    async def watch(self, path, params):
        timeout = httpx.Timeout(20, read=330)
        async with self.http.stream("GET", path, params={**params, "watch": "true", "timeoutSeconds": "300", "allowWatchBookmarks": "true"}, headers=self._headers(), timeout=timeout) as r:
            if r.status_code >= 400:
                raise KubeError(r.status_code, "", "watch refused")
            async for line in r.aiter_lines():
                if line:
                    yield json.loads(line)


class Cache:
    """Objects of one kind selected by label, kept current by a watch. `items` is {namespace: {name: object}}."""

    def __init__(self, kube, path, selector, on_change, slim=lambda o: o):
        self.kube, self.path, self.selector, self.on_change, self.slim = kube, path, selector, on_change, slim
        self.items, self.synced = {}, asyncio.Event()

    def of(self, namespace=""):
        return self.items.get(namespace, {})

    def put(self, obj):
        """Also called with the answer to our own writes, so that a client reads what it has just written."""
        meta = obj["metadata"]
        group = self.items.setdefault(meta.get("namespace", ""), {})
        current = group.get(meta["name"], {}).get("metadata")
        if current and current["uid"] == meta["uid"] and int(current["resourceVersion"]) > int(meta["resourceVersion"]):
            return
        group[meta["name"]] = self.slim(obj)
        self.on_change()

    def drop(self, obj):
        namespace = obj["metadata"].get("namespace", "")
        group = self.items.get(namespace, {})
        group.pop(obj["metadata"]["name"], None)
        if not group:
            self.items.pop(namespace, None)
        self.on_change()

    async def run(self):
        delay = 0.5
        while True:
            try:
                data = await self.kube.get(self.path, labelSelector=self.selector)
                fresh = {}
                for obj in data["items"]:
                    fresh.setdefault(obj["metadata"].get("namespace", ""), {})[obj["metadata"]["name"]] = self.slim(obj)
                self.items = fresh
                self.synced.set()
                self.on_change()
                version, delay = data["metadata"]["resourceVersion"], 0.5
                while True:
                    started = time.monotonic()
                    async for event in self.kube.watch(self.path, {"labelSelector": self.selector, "resourceVersion": version}):
                        obj = event["object"]
                        if event["type"] == "ERROR":
                            raise KubeError(obj.get("code", 500), obj.get("reason", ""), "watch expired")
                        version = obj["metadata"]["resourceVersion"]
                        if event["type"] == "DELETED":
                            self.drop(obj)
                        elif event["type"] != "BOOKMARK":
                            self.put(obj)
                    if time.monotonic() - started < 1:
                        await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("watch %s: %s", self.path, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15)
