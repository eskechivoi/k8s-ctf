"""The objects that isolate one instance from the rest. The cluster test proves them; this one keeps them from changing by accident."""
import json
from dataclasses import replace

from app import manifests as m
from app.endpoints import build_endpoints
from app.spec import clean_spec

ID = "abcdefghijkl"
AT = m.Place(ID, "arena-i-0123456789abcdef0123")


def spec(**changes):
    raw = {"services": [{"name": "web", "image": "x", "ports": [80, 81]}, {"name": "db", "image": "y", "ports": [5432], "aliases": ["my_db", "database"], "depends_on": []}],
           "expose": [{"service": "web", "port": 80, "protocol": "http"}, {"service": "web", "port": 81, "protocol": "http"}, {"service": "db", "port": 5432, "protocol": "tcp"}], **changes}
    return clean_spec(raw)


def pod(config, s, index=0, flag="X{y}", **options):
    return m.deployment(config, AT, s, s["services"][index], flag, **options)["spec"]["template"]["spec"]


def test_a_pod_is_hardened(config):
    p = pod(config, spec())
    c = p["containers"][0]
    assert p["automountServiceAccountToken"] is False and p["enableServiceLinks"] is False
    assert p["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert c["securityContext"]["privileged"] is False and c["securityContext"]["allowPrivilegeEscalation"] is False
    assert c["securityContext"]["capabilities"]["drop"] == ["ALL"] and "NET_RAW" not in c["securityContext"]["capabilities"]["add"]
    assert {"cpu", "memory", "ephemeral-storage"} <= set(c["resources"]["limits"])
    assert not any("hostPath" in v for v in p["volumes"]) and "hostNetwork" not in p


def test_options_of_the_cluster(config):
    fit = m.Fit({"a": "b"}, own_users=True)
    p = pod(replace(config, runtime_class="gvisor", registry_username="u"), spec(), fit=fit)
    assert (p["nodeSelector"], p["runtimeClassName"], p["hostUsers"], p["imagePullSecrets"]) == ({"a": "b"}, "gvisor", False, [{"name": "arena-registry"}])


def test_a_challenge_that_makes_devices_keeps_the_users_of_the_machine(config):
    s = spec(services=[{"name": "web", "image": "x", "ports": [80], "capabilities": ["MKNOD"]}, {"name": "db", "image": "y", "ports": [5432]}])
    fit = m.Fit(own_users=True)
    assert "hostUsers" not in pod(config, s, 0, fit=fit) and pod(config, s, 1, fit=fit)["hostUsers"] is False


def test_the_flag_is_never_written_in_the_deployment(config):
    s = spec(services=[{"name": "web", "image": "x", "ports": [80], "flag": {"env": "FLAG", "file": "/flag.txt"}}], expose=[{"service": "web", "port": 80}])
    body = m.deployment(config, AT, s, s["services"][0], "X{secret}")
    assert "secret}" not in json.dumps(body)
    assert body["spec"]["template"]["spec"]["containers"][0]["volumeMounts"] == [{"name": "flag", "mountPath": "/flag.txt", "subPath": "flag", "readOnly": True}]
    assert body["spec"]["template"]["spec"]["volumes"][0]["secret"]["defaultMode"] == 0o444
    assert pod(config, s, flag=None)["volumes"] == []


def test_network(config):
    policies = {p["metadata"]["name"]: p["spec"] for p in m.network_policies(config, AT, spec(internet=True), ["20.1.2.3", "fd00::1"])}
    assert policies["arena-closed"]["policyTypes"] == ["Ingress", "Egress"]
    assert "from" in policies["arena-expose-0"]["ingress"][0] and "from" not in policies["arena-expose-2"]["ingress"][0]
    blocked = policies["arena-internet"]["egress"][0]["to"][0]["ipBlock"]["except"]
    assert {"10.0.0.0/8", "169.254.0.0/16", "192.168.0.0/16", "172.16.0.0/12", "20.1.2.3/32"} <= set(blocked)
    assert "arena-internet" not in [p["metadata"]["name"] for p in m.network_policies(config, AT, spec(), [])]


def reachable(config, s):
    """Who can talk to whom inside an instance, worked out from its policies as Kubernetes does: both ends have to allow it."""
    policies = [p["spec"] for p in m.network_policies(config, AT, s, [])]
    labels = {x["name"]: m.deployment(config, AT, s, x, None)["spec"]["template"]["metadata"]["labels"] for x in s["services"]}
    picks = lambda selector, name: selector.get("matchLabels", {}).items() <= labels[name].items()  # noqa: E731

    def allowed(me, other, way, end):
        return any(picks(p["podSelector"], me) and any("podSelector" in x and "namespaceSelector" not in x and picks(x["podSelector"], other) for r in p.get(way, []) for x in r.get(end, [])) for p in policies)
    return {(a, b) for a in labels for b in labels if a != b and allowed(a, b, "egress", "to") and allowed(b, a, "ingress", "from")}


def test_networks_inside_a_challenge(config):
    names = {"web": ["dmz"], "app": ["dmz", "inner"], "db": ["inner"], "a": None, "b": ["default", "dmz"]}
    s = spec(services=[{"name": n, "image": "x", "ports": [80], **({"networks": nets} if nets else {})} for n, nets in names.items()], expose=[{"service": "db", "port": 80}])
    both = lambda *pairs: {p for a, b in pairs for p in ((a, b), (b, a))}  # noqa: E731
    assert reachable(config, s) == both(("web", "app"), ("app", "db"), ("web", "b"), ("app", "b"), ("a", "b"))
    published = next(p["spec"] for p in m.network_policies(config, AT, s, []) if p["metadata"]["name"] == "arena-expose-0")
    assert published["podSelector"] == {"matchLabels": {m.SERVICE: "db"}} and "namespaceSelector" in published["ingress"][0]["from"][0]
    s = spec()
    assert reachable(config, s) == both(("web", "db"))


def test_only_from_the_allowed_networks(config):
    s, closed = spec(), replace(config, allowed_networks=("10.48.0.0/22",))
    assert [x["metadata"]["name"] for x in m.middlewares(config, AT)] == ["arena-gate"]
    limits, gate = m.middlewares(closed, AT, ["10.42.0.9/32"])
    assert limits["spec"] == {"ipAllowList": {"sourceRange": ["10.48.0.0/22", "10.42.0.9/32"]}} and "forwardAuth" in gate["spec"]
    chain = m.ingress(closed, AT, s)["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.middlewares"]
    assert chain == f"{AT.namespace}-arena-networks@kubernetescrd,{AT.namespace}-arena-gate@kubernetescrd"
    policies = {p["metadata"]["name"]: p["spec"] for p in m.network_policies(closed, AT, s, [], ["10.48.0.0/22"])}
    assert policies["arena-expose-2"]["ingress"][0]["from"] == [{"ipBlock": {"cidr": "10.48.0.0/22"}}]
    assert m.direct_service(AT, s["expose"][2], 30000, True)["spec"]["externalTrafficPolicy"] == "Local"
    assert "externalTrafficPolicy" not in m.direct_service(AT, s["expose"][2], 30000)["spec"]


def test_instances_never_answer_in_the_door_of_the_api(config):
    for scheme, door in (("http", "web"), ("https", "websecure")):
        assert m.ingress(replace(config, instance_scheme=scheme), AT, spec())["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.entrypoints"] == door


def test_udp(config):
    s = spec(expose=[{"service": "web", "port": 9000, "protocol": "udp"}, {"service": "web", "port": 81, "protocol": "tcp"}])
    policy = next(p["spec"] for p in m.network_policies(config, AT, s, []) if p["metadata"]["name"] == "arena-expose-0")
    assert policy["ingress"] == [{"ports": [{"protocol": "UDP", "port": 9000}]}]
    service = m.direct_service(AT, s["expose"][0], 30005)
    assert service["metadata"]["name"] == "arena-udp-web-9000" and service["spec"]["ports"] == [{"name": "p9000", "port": 9000, "targetPort": 9000, "protocol": "UDP", "nodePort": 30005}]
    assert m.quota(AT, s)["spec"]["hard"]["services.nodeports"] == "2" and m.ingress(config, AT, s) is None
    assert pod(config, s)["containers"][0]["readinessProbe"]["tcpSocket"] == {"port": 81}
    ends = build_endpoints(config, ID, s, {("web", 9000, "udp"): 30005, ("web", 81, "tcp"): 30006})
    assert [(e["protocol"], e["command"]) for e in ends] == [("udp", "nc -u localhost 30005"), ("tcp", "nc localhost 30006")]
    only = spec(services=[{"name": "web", "image": "x", "ports": []}], expose=[{"service": "web", "port": 9000, "protocol": "udp"}])
    assert "readinessProbe" not in pod(config, only)["containers"][0]


def test_names_and_addresses(config):
    s = spec()
    assert [x["metadata"]["name"] for x in m.internal_services(AT, s)] == ["web", "db", "database"]
    assert m.odd_aliases(s["services"][1]) == ["my_db"]
    text = m.hosts_secret(AT, s, {"db": "10.0.0.9"})["stringData"]["web"]
    assert "10.0.0.9 my_db\n" in text and "127.0.1.1 web\n" in text
    ends = build_endpoints(config, ID, s, {("db", 5432, "tcp"): 30001})
    assert [e["url"] for e in ends] == [f"http://{ID}.retos.localhost:8080/", f"http://{ID}-web.retos.localhost:8080/", None]
    assert ends[2]["command"] == "nc localhost 30001"
    assert [r["host"] for r in m.ingress(config, AT, s)["spec"]["rules"]] == [f"{ID}.retos.localhost", f"{ID}-web.retos.localhost"]


def test_https(config):
    web = m.ingress(replace(config, instance_scheme="https"), AT, spec())
    assert web["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.tls"] == "true"


def test_kubernetes_does_not_expand_what_docker_would_not(config):
    s = spec(services=[{"name": "web", "image": "x", "ports": [80], "env": {"A": "$(FLAG)"}, "args": ["echo", "$(A)"]}], expose=[{"service": "web", "port": 80}])
    c = pod(config, s)["containers"][0]
    assert c["env"][0]["value"] == "$$(FLAG)" and c["args"][1] == "$$(A)"


def test_no_name_reveals_the_id(config):
    """Names of namespaces and services can be read through DNS from any pod. Only Traefik and the labels may know the id."""
    at = m.place(config, ID)
    assert ID not in at.namespace and at == m.place(config, ID) and at != m.place(replace(config, token="another-token-for-tests"), ID)
    s = spec(services=[{"name": "web", "image": "x", "ports": [80], "flag": {"env": "FLAG"}}], expose=[{"service": "web", "port": 80}, {"service": "web", "port": 81, "protocol": "tcp"}])
    made = [m.namespace(at, "1", "u1", "", "", True), m.quota(at, s), *m.network_policies(config, at, s, []), *m.internal_services(at, s), m.web_service(at, s["expose"][0]),
            m.direct_service(at, s["expose"][1], 30000), *m.middlewares(replace(config, allowed_networks=("10.0.0.0/8",)), at), m.ingress(config, at, s), m.flag_secret(at, "X{y}"), m.registry_secret(config, at)]
    for body in made:
        assert ID not in body["metadata"]["name"] + body["metadata"].get("namespace", ""), body["kind"]
    template = m.deployment(config, at, s, s["services"][0], "X{y}")["spec"]["template"]
    del template["metadata"]["labels"], template["spec"]["topologySpreadConstraints"]  # a pod cannot read either
    assert ID not in json.dumps(template)
