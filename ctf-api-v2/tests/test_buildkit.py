import base64
import json

import pytest

from app.buildkit import Builder

pytestmark = pytest.mark.anyio


async def lines(*events):
    for e in events:
        yield json.dumps(e).encode() + b"\n"


def log(text, vertex="v"):
    return {"logs": [{"vertex": vertex, "stream": 1, "data": base64.b64encode(text).decode()}]}


async def test_lines_cut_in_the_middle_are_joined():
    said, steps = [], []

    async def progress(fraction, step):
        steps.append((fraction, step))
    start = {"vertexes": [{"digest": "v", "name": "[2/3] RUN x", "started": "now"}, {"digest": "i", "name": "[internal] load", "started": "now"}]}
    stream = lines(start, log(b"/bin/sh: ord"), log(b"otra\n", "w"), log(b"en: not found\na\xc3"), log(b"\xb1o"))
    error, tail = await Builder._follow(None, stream, said.append, progress)
    assert tail == ["otra", "/bin/sh: orden: not found", "año"] and error == ""
    assert said[0] == "[2/3] RUN x" and steps[0][1] == "Paso 2 de 3"
