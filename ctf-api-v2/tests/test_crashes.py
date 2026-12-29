"""When a service that crashes among others is to blame, and when it may be waiting for its database."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import manifests as m
from app.kubernetes import KubernetesBackend
from app.times import iso, now


def ago(seconds):
    return iso(now() - timedelta(seconds=seconds))


def pod(name, probed=True, **state):
    return {name: {"metadata": {"name": name, "uid": name, "labels": {m.SERVICE: name}, "creationTimestamp": ago(100), "deletionTimestamp": None}, "image": "x", "memory": "1Mi", "node": "n", "own_users": False, "probed": probed,
                   "status": {"phase": "Running", "reason": None, "message": None, "conditions": state.pop("conditions", []), "containerStatuses": [state]}}}


def crashed(name, restarts, began):
    return pod(name, restartCount=restarts, state={"waiting": {"reason": "CrashLoopBackOff"}}, lastState={"terminated": {"exitCode": 1, "startedAt": ago(began)}})


def up(name, started, ready=None, probed=True):
    return pod(name, probed, restartCount=0, ready=ready is not None, state={"running": {"startedAt": ago(started)}},
               conditions=[{"type": "Ready", "status": "True", "lastTransitionTime": ago(ready)}] if ready is not None else [])


@pytest.fixture
def judge(config, redis):
    def run(pods, waits=(), **service):
        backend = KubernetesBackend(config, redis)
        backend.pods = SimpleNamespace(of=lambda _: pods)
        backend.deployments = SimpleNamespace(of=lambda _: {name: {"waits": list(w), "refused": None} for name, w in dict(waits).items()})
        names = ["web", *[n for n in ("db", "worker") if n in pods or n in dict(waits)]]
        return backend._service_state("ns", {"name": "web", "ports": [80], "public": True, **service}, [{"name": n} for n in names])[0]
    return run


def test_alone_two_crashes_are_enough(judge):
    assert judge(crashed("web", 0, 1)) == "starting" and judge(crashed("web", 1, 1)) == "failed"


def test_kubernetes_is_slow_to_call_it_a_loop(judge):
    just = pod("web", restartCount=1, state={"terminated": {"exitCode": 1, "reason": "Error", "startedAt": ago(2)}})
    assert judge(just) == "failed" and judge({**just, **up("db", 12, ready=8)}) == "failed" and judge({**just, **up("db", 12)}) == "starting"


def test_with_a_database(judge):
    assert judge({**crashed("web", 1, 2), **up("db", 12)}) == "starting"  # still getting ready
    assert judge({**crashed("web", 2, 20), **up("db", 40, ready=15)}) == "starting"  # became ready after the last try
    assert judge({**crashed("web", 1, 2), **up("db", 12, ready=8)}) == "failed"  # it was ready and the web fell all the same
    assert judge({**crashed("web", 1, 2), **up("db", 12, ready=11, probed=False)}) == "starting"  # nobody knows when it is ready
    assert judge({**crashed("web", 2, 2), **up("db", 30, ready=29, probed=False)}) == "failed"
    assert judge({**crashed("web", 3, 2), **up("db", 70)}) == "failed"  # it never opens its port
    assert judge({**crashed("web", 5, 2), **up("db", 12)}) == "failed"  # no more excuses


def test_with_others_that_also_wait(judge):
    db = up("db", 40, ready=30)
    assert judge({**crashed("web", 1, 2), **crashed("worker", 1, 2), **db}) == "failed"
    assert judge({**crashed("web", 1, 2), **crashed("worker", 0, 2), **db}) == "starting"
    assert judge({**crashed("web", 1, 2), **crashed("worker", 1, 2), **up("db", 12)}) == "starting"


def test_with_others_that_have_not_begun(judge):
    pulling = pod("db", restartCount=0, state={"waiting": {"reason": "ContainerCreating"}})
    assert judge({**crashed("web", 2, 2), **pulling}) == "starting"
    assert judge(crashed("web", 1, 2), {"db": ["web"]}) == "failed"  # it is the other one that waits for the web
    assert judge(crashed("web", 1, 2), {"db": ["cache"]}) == "starting"


def test_a_udp_port_counts_as_open_after_a_moment(judge):
    udp = {"ports": [], "public": False, "udp": True}
    assert judge(up("web", 1, ready=1, probed=False), **udp) == "starting" and judge(up("web", 10, ready=10, probed=False), **udp) == "ready"
    assert judge(up("web", 1, probed=False), **udp) == "starting"  # Kubernetes has not said yet that it is ready
    assert judge(up("web", 1, ready=1), udp=True) == "ready"  # it also has a TCP port, and that one has answered
    assert judge(crashed("web", 2, 1), **udp) == "failed"
