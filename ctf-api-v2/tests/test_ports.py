"""The port of a terminal challenge is all that somebody needs to enter: not guessable by order, and not somebody else's a minute ago."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app import manifests as m
from app.kubernetes import KubernetesBackend


@pytest.mark.anyio
async def test_ports_are_random_and_rest(config, redis):
    backend = KubernetesBackend(replace(config, tcp_ports=(30000, 30019)), redis)
    alive = {}
    backend.namespaces = SimpleNamespace(of=lambda: alive)

    async def create(path, body):
        return body

    backend.kube = SimpleNamespace(create=create)
    item = {"service": "web", "port": 1337, "protocol": "tcp"}
    given = []
    for n in range(12):  # one instance at a time, each ends before the next one starts
        port = await backend._open_port("/x", m.place(config, f"a{n:011}"), item)
        given.append(port)
        alive["ns"] = {"metadata": {"annotations": {m.META: json.dumps({"endpoints": [{"port": port}]})}}}
        backend._note_ports()
        alive.clear()
    assert len(set(given)) == 12, "a port that has just been released is not given again"
    assert given != sorted(given)
    for n in range(12):  # with all of them used lately, there is still one
        assert await backend._open_port("/x", m.place(config, f"b{n:011}"), item)
