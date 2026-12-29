"""What each machine is for, over the same machines that BACKEND=memory simulates."""
from dataclasses import replace

import pytest

from app import nodes
from app.connectivity import clean, describe
from app.errors import ApiError
from app.memory import machine

CONTROL = {"node-role.kubernetes.io/control-plane": "true"}
CHALLENGES, BUILDS = {nodes.CHALLENGES: "true"}, {nodes.BUILDS: "true"}
pytestmark = pytest.mark.anyio


def cluster(*labels):
    return [machine("control", "10.0.0.1", 4, 8, CONTROL), *(machine(f"n{i}", f"10.0.0.{i + 1}", 4, 8, x) for i, x in enumerate(labels, 1))]


def changed(config, machines, name, **wanted):
    patch = nodes.change(config, machines, name, wanted)
    return [nodes.merged(n, patch) if n["metadata"]["name"] == name else n for n in machines]


def test_where_things_go(config):
    assert nodes.for_challenges(config, cluster({}, {})) == {} == nodes.for_builds(config, cluster({}, {}))
    marked = cluster(CHALLENGES, {})
    assert nodes.for_challenges(config, marked) == CHALLENGES == nodes.for_builds(config, marked)  # a stranger's program, away from the control
    assert nodes.for_builds(config, cluster(CHALLENGES, BUILDS)) == BUILDS
    own = replace(config, node_selector={"zone": "a"})
    assert nodes.for_challenges(own, marked) == {"zone": "a"} and nodes.for_builds(own, cluster(CHALLENGES, BUILDS)) == BUILDS


def test_a_machine_changes(config):
    after = changed(config, cluster({}, {}), "n1", role="challenges")
    assert [nodes.role(n) for n in after] == ["control", "challenges", "any"]
    after = changed(config, changed(config, after, "n2", role="challenges"), "n1", role="builds", accepting=False)
    assert [(nodes.role(n), nodes.is_accepting(n)) for n in after] == [("control", True), ("builds", False), ("challenges", True)]
    after = changed(config, after, "n1", role="any", accepting=True)
    assert after[1] == cluster({}, {})[1]  # as if nothing had happened


def test_only_what_is_ours_is_written(config):
    patch = nodes.change(config, cluster({}, {}), "n1", {"role": "builds", "accepting": False})
    assert patch == {"metadata": {"labels": {nodes.CHALLENGES: None, nodes.BUILDS: "true"}}, "spec": {"unschedulable": True}}


@pytest.mark.parametrize("name,wanted,status,code", [
    ("nope", {"accepting": True}, 404, "not_found"), ("../x", {"accepting": True}, 404, "not_found"), ("control", {"role": "challenges"}, 409, "control_node"),
    ("n1", {"accepting": False}, 409, "last_node"), ("n1", {"role": "challenges", "accepting": False}, 409, "last_node"),
    ("n1", {}, 422, "invalid_request"), ("n1", {"role": "control"}, 422, "invalid_request"), ("n1", {"role": None}, 422, "invalid_request"), ("n1", {"role": ["any"]}, 422, "invalid_request"),
    ("n1", {"accepting": "no"}, 422, "invalid_request"), ("n1", {"taints": []}, 422, "invalid_request"),
])
def test_refused_changes(config, name, wanted, status, code):
    with pytest.raises(ApiError) as e:
        nodes.change(config, cluster(CHALLENGES, {}), name, wanted)
    assert (e.value.status, e.value.code) == (status, code) and e.value.message and e.value.hint


def test_the_last_one(config):
    machines = cluster(CHALLENGES, CHALLENGES)
    machines[2]["status"]["conditions"][0]["status"] = "Unknown"  # it is off
    with pytest.raises(ApiError):
        nodes.change(config, machines, "n1", {"accepting": False})
    machines[1]["status"]["conditions"][0]["status"] = "False"
    nodes.change(config, machines, "n1", {"accepting": False})  # nothing works already: it cannot get worse
    alone = cluster()
    assert [nodes.role(n) for n in changed(config, alone, "control", role="challenges")] == ["challenges"]


def test_users_of_their_own(config):
    machines = cluster(CHALLENGES, {})
    assert nodes.own_users(config, machines)
    machines[2]["status"]["nodeInfo"]["kernelVersion"] = "5.15.0-100-generic"
    assert nodes.own_users(config, machines) and not nodes.own_users(config, machines[2:])  # only the ones that receive challenges matter
    machines[1]["status"]["runtimeHandlers"] = [{"name": "", "features": {}}, {"name": "runsc", "features": {"userNamespaces": True}}]
    assert not nodes.own_users(config, machines) and nodes.own_users(replace(config, user_namespaces="on"), machines)
    del machines[1]["status"]["runtimeHandlers"]
    assert not nodes.own_users(config, machines) and not nodes.own_users(config, [])
    assert not nodes.own_users(replace(config, user_namespaces="off"), cluster()) and not nodes.own_users(replace(config, runtime_class="gvisor"), cluster())


def test_what_is_shown(config):
    n = cluster(CHALLENGES)[1]
    n["status"]["conditions"][1]["status"] = "True"
    v = nodes.view(n, {"cpu": 100, "memory": 200, "instances": {"a"}, "builds": 2})
    assert v == {"name": "n1", "ready": True, "role": "challenges", "control": False, "accepting": True, "roles": ["worker"], "address": "10.0.0.2", "version": "v1.36.8+k3s1",
                 "os": "Ubuntu 24.04.3 LTS", "kernel": "6.8.0-90-generic", "pressure": ["disk"], "cpu_capacity": "4000m", "cpu_requested": "100m", "memory_capacity": "8192Mi",
                 "memory_requested": "200Mi", "instances": 1, "builds": 2}


# -- through the API, simulated

async def test_api(api):
    data = (await api.get("/v1/cluster")).json()
    assert [n["role"] for n in data["nodes"]] == ["control", "any", "any"] and data["isolation"] == {"user_namespaces": True, "runtime_class": None, "vpn_only": False}
    r = await api.patch("/v1/nodes/ctf-retos-2", json={"role": "challenges"})
    assert r.status_code == 200 and r.json()["role"] == "challenges"
    spec = {"services": [{"name": "web", "image": "x", "ports": [80]}], "expose": [{"service": "web", "port": 80}]}
    for n in range(3):
        i = (await api.post("/v1/instances", json={"challenge": "1", "owner": f"u{n}", "spec": spec, "ttl_seconds": 60})).json()
        assert i["node"] == "ctf-retos-2"
    assert [n["instances"] for n in (await api.get("/v1/cluster")).json()["nodes"]] == [0, 0, 3]
    r = await api.patch("/v1/nodes/ctf-retos-2", json={"accepting": False})
    assert r.status_code == 409 and r.json()["error"]["code"] == "last_node"
    assert (await api.patch("/v1/nodes/nope", json={"accepting": False})).status_code == 404
    assert (await api.patch("/v1/nodes/nope", content="x")).status_code == 400
    assert (await api.patch("/v1/nodes/ctf-retos-1", json={"accepting": False}, headers={"Authorization": "Bearer no"})).status_code == 401
    assert (await api.patch("/v1/nodes/ctf-retos-1", json={"accepting": False})).json()["accepting"] is False
    seen = (await api.get("/v1/connectivity")).json()
    assert seen["nodes"] == ["ctf-control", "ctf-retos-1", "ctf-retos-2"] and len(seen["links"]) == 6 and len(seen["services"]) == 9 and seen["checked_at"]
    assert [(s["from"], s["service"]) for s in seen["services"] if s["problem"]] == [("ctf-retos-1", "internet")]


# -- what the probes say

def report(**peers):
    return {"checked_at": "2026-01-02T10:00:00Z", "peers": {a.replace("_", "."): p for a, p in peers.items()}, "services": {"registry": True, "dns": True, "internet": False}}


def test_connections_are_told_in_words():
    fine, cut = {"ok": True, "ms": 1.5, "problem": None}, {"ok": False, "ms": None, "problem": "timeout"}
    result = describe({"a": "1", "b": "2", "c": "3", "d": None}, {"a": report(**{"2": fine, "3": cut}), "b": {**report(**{"1": fine}), "checked_at": "2026-01-02T09:59:00Z"}})
    links = {(x["from"], x["to"]): x for x in result["links"]}
    assert result["checked_at"] == "2026-01-02T09:59:00Z" and len(links) == 12
    assert links["a", "b"] == {"from": "a", "to": "b", "ok": True, "ms": 1.5, "problem": None}
    assert "8472" in links["a", "c"]["problem"] and "todavía" in links["b", "c"]["problem"]
    assert "«d»" in links["a", "d"]["problem"] and "«c»" in links["c", "a"]["problem"] and not any("{" in (x["problem"] or "") for x in result["links"] + result["services"])
    assert [s["ok"] for s in result["services"][:3]] == [True, True, False]
    assert describe({"a": "1"}, {})["checked_at"] is None


def test_a_probe_is_not_believed():
    """Its machine may be in the hands of a player."""
    for bad in ([], {}, {"peers": [], "services": {}, "checked_at": "2026-01-02T10:00:00Z"}, {**report(), "checked_at": "soon"}, {**report(), "checked_at": None}, {**report(), "peers": {"1": "x"}}):
        with pytest.raises(ValueError):
            clean(bad)
    seen = clean({**report(**{"1": {"ok": "yes", "ms": "<b>", "problem": "<script>"}}), "checked_at": "2999-01-01T00:00:00Z"})
    assert seen["checked_at"] < "2999" and seen["peers"]["1"]["ok"] is False and seen["peers"]["1"]["ms"] is None
    assert "script" not in str(describe({"a": "0", "b": "1"}, {"a": seen}))
