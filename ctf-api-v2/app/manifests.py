"""Spec -> Kubernetes objects. Pure functions: everything that isolates one instance from the rest is in this file."""
import base64
import hashlib
import hmac
import json
from typing import NamedTuple

from .endpoints import hosts
from .spec import ALIAS, COMMON, DEFAULT_CAPABILITIES, NAME, mebibytes, millicores

MANAGED = {"app.kubernetes.io/managed-by": "arena"}
INSTANCE, CHALLENGE, OWNER, SERVICE = "arena.instance", "arena.challenge", "arena.owner", "arena.service"
EXPIRES, CREATED, META, WAITS, REACHED = "arena.expires-at", "arena.created-at", "arena.meta", "arena.waits-for", "arena.reached-at"
NETWORK = "arena.network/"  # + name: the pod is in that network of its challenge
HOST_USERS = "arena.host-users"  # on a deployment: it did not start with users of its own
PREFIX = "arena-i-"
# Networks a challenge must never reach, even with Internet access.
PRIVATE = ["0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.168.0.0/16",
           "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"]


class Place(NamedTuple):
    """An instance and its namespace. Any pod can list the names of namespaces and services through DNS, and whoever knows the id of
    an instance can enter it. So the id only goes in labels and in what Traefik reads, never in a name."""
    id: str
    namespace: str


class Fit(NamedTuple):
    """What the machines of this moment allow (nodes.py)."""
    selector: dict = {}  # labels that a machine needs
    own_users: bool = False  # root inside is nobody outside


def place(config, instance_id):
    return Place(instance_id, PREFIX + hmac.new(config.token.encode(), f"namespace:{instance_id}".encode(), hashlib.sha256).hexdigest()[:20])


def namespace(where, challenge, owner, created, expires, restricted):
    return {
        "apiVersion": "v1", "kind": "Namespace",
        "metadata": {
            "name": where.namespace,
            "labels": {**MANAGED, INSTANCE: where.id, CHALLENGE: challenge, OWNER: owner, "pod-security.kubernetes.io/enforce": "baseline" if restricted else "privileged"},
            "annotations": {CREATED: created, EXPIRES: expires},
        },
    }


def _meta(name, where, labels=None, **extra):
    return {"name": name, "namespace": where.namespace, "labels": {**MANAGED, INSTANCE: where.id, **(labels or {})}, **extra}


def baseline(spec):
    """Whether the «baseline» pod security level allows this spec."""
    return not any({"NET_RAW", "SYS_PTRACE"} & set(s["capabilities"]) for s in spec["services"])


def quota(where, spec):
    cpu, memory = [millicores(s["resources"]["cpu"]) for s in spec["services"]], [mebibytes(s["resources"]["memory"]) for s in spec["services"]]
    return {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": _meta("arena", where), "spec": {"hard": {
        "pods": str(len(cpu) + 2), "limits.cpu": f"{sum(cpu) + max(cpu)}m", "limits.memory": f"{sum(memory) + max(memory)}Mi",
        "services.loadbalancers": "0", "persistentvolumeclaims": "0",
        "services.nodeports": str(sum(e["protocol"] != "http" for e in spec["expose"]))}}}


def transport(item):
    return "UDP" if item["protocol"] == "udp" else "TCP"


def networks(service):
    """Without any, it is in the common one. Compose calls it the same."""
    return service.get("networks") or [COMMON]


def network_policies(config, where, spec, node_addresses, direct_sources=()):
    """`direct_sources`: who may enter the ports of nc. Empty: anybody, because the address of the player does not get this far (kubernetes.py)."""
    def policy(name, selector, **rules):
        return {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": _meta(name, where), "spec": {"podSelector": selector, **rules}}

    dns = {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}, "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
           "ports": [{"protocol": p, "port": 53} for p in ("UDP", "TCP")]}
    policies = [policy("arena-closed", {}, policyTypes=["Ingress", "Egress"], egress=[dns])]
    for name in sorted({n for s in spec["services"] for n in networks(s)}):
        members = {"matchLabels": {NETWORK + name: "true"}}
        policies.append(policy(f"arena-net-{name}", members, policyTypes=["Ingress", "Egress"], ingress=[{"from": [{"podSelector": members}]}], egress=[{"to": [{"podSelector": members}]}]))
    for number, item in enumerate(spec["expose"]):
        source = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": config.ingress_namespace}}, "podSelector": {"matchLabels": config.ingress_pod_labels}}]
        rule = {"ports": [{"protocol": transport(item), "port": item["port"]}]}
        if item["protocol"] == "http":
            rule["from"] = source
        elif direct_sources:
            rule["from"] = [{"ipBlock": {"cidr": c}} for c in direct_sources]
        policies.append(policy(f"arena-expose-{number}", {"matchLabels": {SERVICE: item["service"]}}, policyTypes=["Ingress"], ingress=[rule]))
    if spec["internet"]:
        blocked = PRIVATE + sorted(f"{a}/32" for a in node_addresses if ":" not in a)
        policies.append(policy("arena-internet", {}, policyTypes=["Egress"], egress=[{"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": blocked}}]}]))
    return policies


def _service(name, where, target, ports, protocol="TCP", **spec):
    return {"apiVersion": "v1", "kind": "Service", "metadata": _meta(name, where, {SERVICE: target}), "spec": {
        "selector": {SERVICE: target}, "ports": [{"name": f"p{p}", "port": p, "targetPort": p, "protocol": protocol} for p in ports], **spec}}


def internal_services(where, spec):
    """Headless, so a container reaches any port of another by name, declared or not, just like in compose."""
    result = []
    names = {s["name"] for s in spec["services"]}
    for service in spec["services"]:
        aliases = [a for a in service.get("aliases", []) if NAME.match(a) and a not in names and not a.startswith("arena-")]
        names.update(aliases)
        for name in [service["name"], *aliases]:
            result.append(_service(name, where, service["name"], service["ports"], clusterIP="None", publishNotReadyAddresses=True))
    return result


def odd_aliases(service):
    """Names a Service cannot have, such as «my_db»: they go to /etc/hosts and need a fixed address."""
    return [a for a in service.get("aliases", []) if ALIAS.match(a) and not NAME.match(a)]


def alias_service(where, service):
    return _service(f"arena-alias-{service['name']}", where, service["name"], service["ports"], publishNotReadyAddresses=True)


def hosts_secret(where, spec, aliases):
    """/etc/hosts per service. `aliases`: {service: address}. The pod's own hostAliases refuse underscores."""
    named = "".join(f"{address} {' '.join(odd_aliases(s))}\n" for s in spec["services"] if (address := aliases.get(s["name"])))
    texts = {s["name"]: f"127.0.0.1 localhost\n::1 localhost\n127.0.1.1 {s['name']}\n{named}" for s in spec["services"]}
    return {"apiVersion": "v1", "kind": "Secret", "metadata": _meta("arena-hosts", where), "type": "Opaque", "immutable": True, "stringData": texts}


def web_service(where, item):
    return _service(f"arena-web-{item['service']}-{item['port']}", where, item["service"], [item["port"]])


def direct_service(where, item, node_port, keep_source=False):
    """A port of the machines, for nc. Kubernetes gives each number to one service only, whether it is TCP or UDP."""
    body = _service(f"arena-{item['protocol']}-{item['service']}-{item['port']}", where, item["service"], [item["port"]], transport(item), type="NodePort", **({"externalTrafficPolicy": "Local"} if keep_source else {}))
    body["spec"]["ports"][0]["nodePort"] = node_port
    return body


def middlewares(config, where, ourselves=()):
    """What every visit goes through, in order. `ourselves`: addresses of the orchestrator, which enters to check that it is possible (reach.py)."""
    def one(name, spec):
        return {"apiVersion": "traefik.io/v1alpha1", "kind": "Middleware", "metadata": _meta(name, where), "spec": spec}

    # The id travels in the address, not in a header the visitor could forge.
    gate = one("arena-gate", {"forwardAuth": {"address": f"{config.gate_address}?i={where.id}", "trustForwardHeader": True}})
    if not config.allowed_networks:
        return [gate]
    return [one("arena-networks", {"ipAllowList": {"sourceRange": [*config.allowed_networks, *ourselves]}}), gate]


def ingress(config, where, spec):
    rules = [{"host": host, "http": {"paths": [{"path": "/", "pathType": "Prefix", "backend": {"service": {"name": f"arena-web-{item['service']}-{item['port']}", "port": {"number": item["port"]}}}}]}}
             for item, host in zip(spec["expose"], hosts(config, where.id, spec)) if host]
    if not rules:
        return None
    chain = ",".join(f"{where.namespace}-{x['metadata']['name']}@kubernetescrd" for x in middlewares(config, where))
    annotations = {"traefik.ingress.kubernetes.io/router.middlewares": chain, "traefik.ingress.kubernetes.io/router.priority": "1000",  # above the wildcard page of the gate
                   "traefik.ingress.kubernetes.io/router.entrypoints": "web"}  # otherwise it would also answer in the door of the API
    if config.ingress_tls_secret or config.instance_scheme == "https":
        # Traefik picks the wildcard certificate by name; copying its private key next to a challenge would be reckless.
        annotations |= {"traefik.ingress.kubernetes.io/router.entrypoints": "websecure", "traefik.ingress.kubernetes.io/router.tls": "true"}
    return {"apiVersion": "networking.k8s.io/v1", "kind": "Ingress", "metadata": _meta("arena", where, annotations=annotations),
            "spec": {"ingressClassName": config.ingress_class, "rules": rules}}


def flag_secret(where, flag):
    return {"apiVersion": "v1", "kind": "Secret", "metadata": _meta("arena-flag", where), "type": "Opaque", "immutable": True, "stringData": {"flag": flag}}


def registry_secret(config, where):
    auth = base64.b64encode(f"{config.registry_username}:{config.registry_password}".encode()).decode()
    host = config.registry_pull.split("/")[0]
    return {"apiVersion": "v1", "kind": "Secret", "metadata": _meta("arena-registry", where), "type": "kubernetes.io/dockerconfigjson",
            "stringData": {".dockerconfigjson": json.dumps({"auths": {host: {"auth": auth}}})}}


def _literal(text):
    return text.replace("$(", "$$(")  # Kubernetes would expand $(NAME); Docker does not


def deployment(config, where, spec, service, flag, own_hosts=False, fit=Fit()):
    cpu, memory = millicores(service["resources"]["cpu"]), mebibytes(service["resources"]["memory"])
    extra = set(service["capabilities"])
    placement = service.get("flag") if flag is not None else None
    env = [{"name": k, "value": _literal(v)} for k, v in service["env"].items() if not placement or k != placement["env"]]
    volumes, mounts = [], []
    if placement and placement["env"]:
        env.append({"name": placement["env"], "valueFrom": {"secretKeyRef": {"name": "arena-flag", "key": "flag"}}})
    if placement and placement["file"]:
        volumes.append({"name": "flag", "secret": {"secretName": "arena-flag", "defaultMode": 0o400 if placement.get("mode") == "0400" else 0o444}})
        mounts.append({"name": "flag", "mountPath": placement["file"], "subPath": "flag", "readOnly": True})
    if own_hosts:
        volumes.append({"name": "hosts", "secret": {"secretName": "arena-hosts"}})
        mounts.append({"name": "hosts", "mountPath": "/etc/hosts", "subPath": service["name"], "readOnly": True})
    folders = list(service.get("empty_dirs", []))
    if service["read_only"] and "/tmp" not in folders:
        folders.append("/tmp")
    for number, folder in enumerate(folders if service["read_only"] else []):
        volumes.append({"name": f"dir-{number}", "emptyDir": {"sizeLimit": "256Mi"}})
        mounts.append({"name": f"dir-{number}", "mountPath": folder})
    container = {
        "name": service["name"], "image": service["image"], "env": env,
        "ports": [{"containerPort": p, "protocol": "TCP"} for p in service["ports"]],
        "resources": {"limits": {"cpu": f"{cpu}m", "memory": f"{memory}Mi", "ephemeral-storage": "1Gi"},
                      "requests": {"cpu": f"{max(cpu // 5, 10)}m", "memory": f"{max(memory // 2, 16)}Mi", "ephemeral-storage": "50Mi"}},
        "securityContext": {
            "privileged": False, "readOnlyRootFilesystem": service["read_only"],
            # setuid programs (sudo, su, readflag) need it; asking for these capabilities is how a challenge says so.
            "allowPrivilegeEscalation": bool(extra & {"SETUID", "SETGID", "SETPCAP", "SETFCAP"}),
            "capabilities": {"drop": ["ALL"], "add": sorted(DEFAULT_CAPABILITIES | extra)},
        },
        "terminationMessagePolicy": "FallbackToLogsOnError",
        "volumeMounts": mounts,
    }
    if service["command"]:
        container["command"] = [_literal(x) for x in service["command"]]
    if service["args"]:
        container["args"] = [_literal(x) for x in service["args"]]
    probed = next((e["port"] for e in spec["expose"] if e["service"] == service["name"] and e["protocol"] != "udp"), None) or next(iter(service["ports"]), None)
    if probed:
        container["readinessProbe"] = {"tcpSocket": {"port": probed}, "periodSeconds": 2, "timeoutSeconds": 2, "failureThreshold": 3}
    security = {"seccompProfile": {"type": "RuntimeDefault"}, "sysctls": [{"name": "net.ipv4.ip_unprivileged_port_start", "value": "0"}]}
    if not service["run_as_root"]:
        security |= {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001}
    pod = {
        "automountServiceAccountToken": False, "enableServiceLinks": False, "terminationGracePeriodSeconds": 2, "hostname": service["name"],
        "securityContext": security, "containers": [container], "volumes": volumes,
        "dnsConfig": {"options": [{"name": "ndots", "value": "1"}]},
        "topologySpreadConstraints": [{"maxSkew": 1, "topologyKey": "kubernetes.io/hostname", "whenUnsatisfiable": "ScheduleAnyway", "labelSelector": {"matchLabels": {INSTANCE: where.id}}}],
    }
    if fit.selector:
        pod["nodeSelector"] = fit.selector
    if config.runtime_class:
        pod["runtimeClassName"] = config.runtime_class
    if fit.own_users and "MKNOD" not in extra:  # the kernel only lets the real root create devices
        pod["hostUsers"] = False
    if config.registry_username:
        pod["imagePullSecrets"] = [{"name": "arena-registry"}]
    waits, labels = service.get("depends_on", []), {**MANAGED, INSTANCE: where.id, SERVICE: service["name"], **{NETWORK + n: "true" for n in networks(service)}}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": _meta(service["name"], where, {SERVICE: service["name"]}, annotations={WAITS: ",".join(waits)} if waits else {}),
            "spec": {"replicas": 0 if waits else 1, "revisionHistoryLimit": 0, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": {INSTANCE: where.id, SERVICE: service["name"]}},
                     "template": {"metadata": {"labels": labels}, "spec": pod}}}


def lock_name(challenge, owner):
    return "arena:lock:" + hashlib.sha256(f"{challenge}\0{owner}".encode()).hexdigest()[:32]
