"""The machine where an author's code runs while building. The cluster test attacks it; this keeps it from changing by accident."""
import asyncio
import json
from dataclasses import replace

import pytest

from app import workers
from app.builds import BuildError, Builds
from app.kube import KubeError

pytestmark = pytest.mark.anyio
MADE = {"metadata": {"name": "b1", "uid": "u-1", "labels": {"arena.build": "b1"}}}


@pytest.fixture
def config(config):
    return replace(config, registry_username="arena", registry_password="pass-of-the-registry", docker_mirror="mirror:5000")


def test_it_has_nothing_worth_stealing(config):
    pod = workers.pod(config, "b1", {})
    spec, box = pod["spec"], pod["spec"]["containers"][0]
    text = json.dumps([pod, workers.settings(config, MADE, {k: k for k in ("client.pem", "server.pem", "server.key", "client.key")}), workers.internet(MADE, [])])
    for secret in (config.registry_password, config.token, config.registry_push, "client.key"):
        assert secret not in text
    assert spec["automountServiceAccountToken"] is False and spec["restartPolicy"] == "Never" and spec["activeDeadlineSeconds"] > config.build_timeout
    assert {"cpu", "memory", "ephemeral-storage"} <= set(box["resources"]["limits"]) and "env" not in box and "imagePullSecrets" not in spec
    assert [set(v) - {"name"} for v in spec["volumes"]] == [{"secret"}, {"emptyDir"}] and spec["volumes"][1]["emptyDir"]["sizeLimit"]
    assert not {"hostNetwork", "hostPID", "hostIPC"} & set(spec)


def test_it_only_reaches_internet(config):
    rule = workers.internet(MADE, ["20.1.2.3", "fd00::1"])
    assert rule["spec"]["podSelector"] == {"matchLabels": {"arena.build": "b1"}} and rule["spec"]["policyTypes"] == ["Egress"]
    blocked = rule["spec"]["egress"][0]["to"][0]["ipBlock"]["except"]
    assert {"10.0.0.0/8", "169.254.0.0/16", "192.168.0.0/16", "172.16.0.0/12", "20.1.2.3/32"} <= set(blocked)
    assert rule["metadata"]["ownerReferences"][0]["uid"] == "u-1"


class Cluster:
    """Just enough of Kubernetes: pods that never get to run."""

    def __init__(self, status):
        self.status, self.pods, self.kube = status, [], self

    async def machines(self):
        return []

    async def create(self, path, body):
        if body["kind"] == "Pod":
            self.pods.append(body["metadata"]["name"])
        return {**body, "metadata": {**body["metadata"], "uid": "u"}}

    async def get(self, path, **params):
        if path.endswith("/pods"):
            return {"items": [{"metadata": {"name": n}} for n in self.pods]}
        if path.rsplit("/", 1)[1] not in self.pods:
            raise KubeError(404, "NotFound", "")
        return {"status": self.status}

    async def delete(self, path, body=None):
        self.pods.remove(path.rsplit("/", 1)[1])


@pytest.mark.parametrize("status,code", [
    ({"phase": "Failed", "reason": "Evicted", "message": 'Usage of EmptyDir volume "work" exceeds the limit "10Gi".'}, "build_disk"),
    ({"phase": "Failed", "reason": "Evicted", "message": "The node was low on resource: memory."}, "builder_no_room"),
    ({"phase": "Failed", "containerStatuses": [{"state": {"terminated": {"reason": "OOMKilled"}}}]}, "build_memory"),
    ({"phase": "Failed", "containerStatuses": [{"state": {"terminated": {"reason": "Error"}}}]}, "builder_down"),
])
async def test_why_it_stopped(config, status, code):
    cluster = Cluster(status)
    cluster.pods.append("b1")
    w = workers.Workers(config, cluster)
    assert (await w.ended("b1"))["code"] == code and (await w.ended("b2"))["code"] == "builder_down"
    cluster.status = {"phase": "Running"}
    assert await w.ended("b1") is None


async def test_a_machine_that_does_not_start_is_said_and_removed(config, tmp_path):
    from app.buildkit import BuildkitRunner

    cluster = Cluster({"phase": "Failed"})
    runner = BuildkitRunner(config, cluster)

    async def yes():
        return True
    runner.registry.ok = yes
    with pytest.raises(BuildError) as e:
        async with runner.open("b1", str(tmp_path)):
            pass
    assert e.value.problem["code"] == "builder_down" and cluster.pods == []


async def test_machines_of_dead_builds_are_swept(config, redis):
    class Runner:
        alive = ["done", "cut", "forgotten", "going"]

        async def running(self):
            return list(self.alive)

        async def discard(self, build_id):
            self.alive.remove(build_id)

        async def close(self):
            pass
    now = __import__("time").time()
    for name, status, beat in (("done", "succeeded", now), ("cut", "building", now - 60), ("going", "building", now)):
        await redis.hset(f"arena:build:{name}", mapping={"status": status, "beat": beat})
    builds = Builds(config, redis, Runner())
    await builds.start()
    await asyncio.sleep(0.1)
    await builds.stop()
    assert Runner.alive == ["going"]
