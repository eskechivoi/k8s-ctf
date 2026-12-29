"""The part of the registry protocol we need: finished images go from a folder (an OCI layout) to the registry, and the cache comes back.

Only this process knows the password. The folder was filled by a machine that ran an author's code, so nothing in it is believed:
the registry checks every digest, and what is not in the folder has to be already in the same repository.
"""
import asyncio
import json
import os
import re

import httpx

DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
MANIFESTS = "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"
MAX_MANIFEST = 4 << 20
CHUNK = 1 << 20


class LayoutError(Exception):
    pass


def blob(layout, digest):
    if not isinstance(digest, str) or not DIGEST.match(digest):
        raise LayoutError("invalid digest")
    return os.path.join(layout, "blobs", "sha256", digest[7:])


def read_json(layout, digest):
    try:
        with open(blob(layout, digest), "rb") as f:
            raw = f.read(MAX_MANIFEST + 1)
        data = json.loads(raw) if len(raw) <= MAX_MANIFEST else None
    except (OSError, ValueError) as e:
        raise LayoutError(f"cannot read {digest}") from e
    if not isinstance(data, dict):
        raise LayoutError(f"{digest} is not a manifest")
    return raw, data


def parts(manifest):
    """Digest and size of everything a manifest points to."""
    try:
        return {d["digest"]: int(d["size"]) for d in [manifest["config"], *manifest["layers"]]}
    except (KeyError, TypeError, ValueError) as e:
        raise LayoutError("not an image manifest") from e


class Registry:
    def __init__(self, config):
        self.host, _, self.prefix = config.registry_push.partition("/")
        self.prefix = self.prefix or "arena"
        auth = (config.registry_username, config.registry_password) if config.registry_username else None
        self.http = httpx.AsyncClient(base_url=f"{'http' if config.registry_insecure else 'https'}://{self.host}/v2/", auth=auth, follow_redirects=True,
                                      trust_env=False, timeout=httpx.Timeout(60, connect=5))

    async def close(self):
        await self.http.aclose()

    async def ok(self):
        for wait in (0.5, 0):
            try:
                return (await self.http.get("", timeout=3)).status_code == 200
            except httpx.HTTPError:
                await asyncio.sleep(wait)
        return False

    async def pull(self, repository, tag, layout, limit):
        """Fills an empty folder with what the tag holds. Returns its digest, or None if there is nothing to use."""
        name, folder = f"{self.prefix}/{repository}", os.path.join(layout, "blobs", "sha256")
        os.makedirs(folder)
        answer = await self.http.get(f"{name}/manifests/{tag}", headers={"Accept": MANIFESTS})
        if answer.status_code == 404:
            return None
        answer.raise_for_status()
        digest, found = answer.headers.get("docker-content-digest"), parts(answer.json())
        if sum(found.values()) > limit:
            return None
        turns = asyncio.Semaphore(4)

        async def fetch(part):
            async with turns, self.http.stream("GET", f"{name}/blobs/{part}") as r:
                r.raise_for_status()
                with open(blob(layout, part), "wb") as f:
                    async for chunk in r.aiter_bytes(CHUNK):
                        await asyncio.to_thread(f.write, chunk)

        await _together(fetch(part) for part in found)
        with open(blob(layout, digest), "wb") as f:
            f.write(answer.content)
        media = answer.headers.get("content-type", "")
        for file, data in (("oci-layout", {"imageLayoutVersion": "1.0.0"}), ("index.json", {"schemaVersion": 2, "manifests": [{"mediaType": media, "digest": digest, "size": len(answer.content)}]})):
            with open(os.path.join(layout, file), "w") as f:
                json.dump(data, f)
        return digest

    async def push(self, repository, tag, layout, digest):
        name = f"{self.prefix}/{repository}"
        raw, manifest = read_json(layout, digest)
        turns = asyncio.Semaphore(4)

        async def send(part):
            path = blob(layout, part)
            async with turns:
                if (await self.http.head(f"{name}/blobs/{part}")).status_code == 200:
                    return
                if not os.path.isfile(path):
                    raise LayoutError(f"{part} is missing")
                place = (await self.http.post(f"{name}/blobs/uploads/")).raise_for_status().headers["location"]
                r = await self.http.put(httpx.URL(place).copy_merge_params({"digest": part}), content=_read(path), headers={"Content-Length": str(os.path.getsize(path)), "Content-Type": "application/octet-stream"})
                r.raise_for_status()

        await _together(send(part) for part in parts(manifest))
        media = manifest.get("mediaType") or "application/vnd.oci.image.manifest.v1+json"
        (await self.http.put(f"{name}/manifests/{tag}", content=raw, headers={"Content-Type": str(media)})).raise_for_status()


async def _together(calls):
    """All of them, or the first failure once the rest have stopped."""
    tasks = [asyncio.create_task(c) for c in calls]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _read(path):
    with open(path, "rb") as f:
        while chunk := await asyncio.to_thread(f.read, CHUNK):
            yield chunk
