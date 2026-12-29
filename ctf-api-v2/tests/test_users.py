"""Users of its own for each instance: an extra barrier that must never stop a challenge, nor be taken away by a player."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app import manifests as m
from app.kubernetes import KubernetesBackend, _users_key
from app.memory import machine
from app.times import after, iso, now

from .test_crashes import ago, crashed, pod, up

pytestmark = pytest.mark.anyio
PLACED = {"type": "PodScheduled", "status": "True", "lastTransitionTime": ago(60)}


class Cluster:
    def __init__(self, config, redis, pods, reached=False):
        extra = {"services": [{"name": "web", "ports": [80], "public": True}], "endpoints": []}
        notes = {m.META: json.dumps(extra), m.EXPIRES: iso(after(600)), m.CREATED: ago(60), **({m.REACHED: ago(30)} if reached else {})}
        self.ns = {"metadata": {"name": "arena-i-1", "uid": "u", "labels": {m.INSTANCE: "abcdefghijkl"}, "annotations": notes}}
        self.patches, self.log = [], []
        self.backend = KubernetesBackend(config, redis, self)
        self.backend.pods = SimpleNamespace(of=lambda _="": pods, items={"arena-i-1": pods})
        self.backend.deployments = SimpleNamespace(of=lambda _="": {"web": {"waits": [], "refused": None, "replicas": 1, "host_users": True}}, put=self.log.append)
        self.backend.namespaces = SimpleNamespace(of=lambda _="": {"arena-i-1": self.ns}, put=self.log.append)

    async def merge(self, path, body):
        self.patches.append((path, body))
        return body

    async def request(self, *args, **kwargs):
        return ""


def own(pods):
    pods["web"]["own_users"] = True
    return pods


def broken(reason, **conditions):
    return pod("web", restartCount=0, state={"waiting": {"reason": reason, "message": "idmap: invalid argument"}}, conditions=[PLACED])


@pytest.mark.parametrize("pods", [
    broken("CreateContainerError"), crashed("web", 1, 2),
    pod("web", restartCount=1, state={"terminated": {"reason": "StartError", "message": "setuid: invalid argument"}}),
    pod("web", restartCount=0, state={"waiting": {"reason": "ContainerCreating"}}, conditions=[PLACED, {"type": "PodReadyToStartContainers", "status": "False"}]),
])
async def test_it_is_started_again_without_them(config, redis, pods):
    cluster = Cluster(config, redis, own(pods))
    assert cluster.backend._inspect(cluster.ns)[0] == "starting"  # nobody is told that it has failed
    await cluster.backend._attend(cluster.ns)
    assert [b["spec"] for p, b in cluster.patches if p.endswith("/deployments/web")] == [{"template": {"spec": {"hostUsers": None}}}]


@pytest.mark.parametrize("pods", [
    pod("web", restartCount=0, state={"waiting": {"reason": "ImagePullBackOff"}}), pod("web", restartCount=0, state={"waiting": {"reason": "ContainerCreating"}}, conditions=[PLACED]),
    up("web", 200),
])
async def test_other_faults_have_nothing_to_do(config, redis, pods):
    cluster = Cluster(config, redis, own(pods))
    await cluster.backend._attend(cluster.ns)
    assert cluster.patches == []


async def test_without_them_a_fault_is_told(config, redis):
    pods = broken("CreateContainerError")
    pods["web"]["own_users"] = False
    cluster = Cluster(config, redis, pods)
    assert cluster.backend._inspect(cluster.ns)[0] == "failed"


async def test_a_player_cannot_take_the_barrier_away(config, redis):
    """Making the challenge crash once inside is easy."""
    cluster = Cluster(config, redis, own(crashed("web", 5, 2)), reached=True)
    await cluster.backend._attend(cluster.ns)
    pods = own(up("web", 5, ready=4))
    quick = Cluster(config, redis, pods)  # before we have written down that it can be reached
    quick.backend.reach = SimpleNamespace(answers=None)
    assert not quick.backend._needs_host_users("arena-i-1", {"name": "web", "ports": [80], "public": True}, [{"name": "web"}])
    pods.update(own(crashed("web", 5, 2)))
    await quick.backend._attend(quick.ns)
    assert cluster.patches == quick.patches == []


async def test_what_did_not_work_is_remembered(config, redis):
    cluster = Cluster(config, redis, {"web": {**up("web", 5, ready=4)["web"], "own_users": False}})
    await redis.set(_users_key("other"), "1")
    assert await cluster.backend._host_users([{"image": "x"}, {"image": "other"}]) == {"other"}
    cluster.get = lambda path, **_: _nodes([])

    async def yes(*_):
        return True
    cluster.backend.reach = SimpleNamespace(answers=yes)
    await cluster.backend._confirm(cluster.ns)
    assert await cluster.backend._host_users([{"image": "x"}]) == {"x"}


async def _nodes(items):
    return {"items": items}


async def test_ports_know_who_comes_only_when_there_is_one_door(config, redis):
    """Otherwise another machine passes the connection on and hides the player, and nobody could get in."""
    one, two = machine("n1", "10.0.0.1", 1, 1, {"arena/retos": "true"}), machine("n2", "10.0.0.2", 1, 1)
    door = lambda host, *nodes: KubernetesBackend(replace(config, tcp_host=host), redis)._only_door(list(nodes))  # noqa: E731
    assert await door("10.0.0.1", one, two) == "10.0.0.1"
    assert await door("10.0.0.2", one, two) is None  # players arrive at a machine without challenges
    assert await door("10.0.0.1", one, {**two, "metadata": {"name": "n2", "labels": {"arena/retos": "true"}}}) is None
    assert await door("no-such-name.invalid", one) is None


async def test_an_id_is_not_given_twice_when_the_token_changes(config, redis):
    from app.errors import ApiError
    cluster = Cluster(replace(config, token="another-token-for-tests"), redis, {})
    cluster.get = lambda path, **_: _nodes([])
    with pytest.raises(ApiError) as e:
        await cluster.backend.create("abcdefghijkl", "1", "u1", {"services": [], "expose": []}, None, 60)
    assert e.value.code == "id_taken" and cluster.backend._namespace("abcdefghijkl") is cluster.ns
