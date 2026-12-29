"""The registry client against a small registry in memory, with folders as a hostile builder could leave them."""
import hashlib
import json
import os

import httpx
import pytest

from app.registry import LayoutError, Registry

pytestmark = pytest.mark.anyio


class Shelf:
    def __init__(self):
        self.blobs, self.tags, self.uploads = {}, {}, 0

    async def __call__(self, request):
        path, body = request.url.path, await request.aread()
        if "/blobs/uploads/" in path and request.method == "POST":
            return httpx.Response(202, headers={"location": f"http://registry:5000{path}one?state=x"})
        if "/blobs/uploads/" in path:
            digest = request.url.params["digest"]
            if digest != sha(body) or request.url.params["state"] != "x":
                return httpx.Response(400)
            self.blobs[digest], self.uploads = body, self.uploads + 1
            return httpx.Response(201)
        if "/blobs/" in path:
            found = self.blobs.get(path.rsplit("/", 1)[1])
            return httpx.Response(404) if found is None else httpx.Response(200, content=found)
        if request.method == "PUT":
            self.tags[path] = body
            return httpx.Response(201)
        if path not in self.tags:
            return httpx.Response(404)
        return httpx.Response(200, content=self.tags[path], headers={"docker-content-digest": sha(self.tags[path]), "content-type": "application/vnd.oci.image.manifest.v1+json"})


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def put(layout, data):
    folder = layout / "blobs" / "sha256"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / sha(data)[7:]).write_bytes(data)
    return {"digest": sha(data), "size": len(data)}


def image(layout, *layers):
    return put(layout, json.dumps({"config": put(layout, b"{}"), "layers": [put(layout, x) for x in layers]}).encode())["digest"]


@pytest.fixture
def shelf():
    return Shelf()


@pytest.fixture
async def registry(config, shelf):
    r = Registry(config)
    await r.http.aclose()
    r.http = httpx.AsyncClient(base_url="http://registry:5000/v2/", transport=httpx.MockTransport(shelf))
    yield r
    await r.close()


async def test_there_and_back(registry, shelf, tmp_path):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    digest = image(a, b"base" * 500000, b"app 1")
    await registry.push("web-1/web", "cache", a, digest)
    assert shelf.uploads == 3
    await registry.push("web-1/web", "cache", a, image(a, b"base" * 500000, b"app 2"))
    assert shelf.uploads == 4  # only the layer that changed
    await registry.push("web-1/web", "cache", a, digest)
    assert await registry.pull("web-1/web", "cache", b, 1 << 30) == digest
    assert sorted(os.listdir(b / "blobs" / "sha256")) == sorted(x[7:] for x in [digest, sha(b"{}"), sha(b"base" * 500000), sha(b"app 1")])
    assert json.loads((b / "index.json").read_text())["manifests"][0]["digest"] == digest
    assert await registry.pull("other-2/web", "cache", c, 1 << 30) is None


@pytest.mark.parametrize("digest", ["sha256:" + "a" * 64, "sha256:../../../../etc/passwd", "latest", None])
async def test_a_builder_cannot_point_elsewhere(registry, shelf, tmp_path, digest):
    """Neither at a file of ours nor at an image that is not in its folder."""
    image(tmp_path, b"x")
    with pytest.raises(LayoutError):
        await registry.push("web-1/web", "b1", tmp_path, digest)
    with pytest.raises(LayoutError):
        await registry.push("web-1/web", "b1", tmp_path, put(tmp_path, json.dumps({"config": {"digest": digest, "size": 1}, "layers": []}).encode())["digest"])
    assert not shelf.tags
