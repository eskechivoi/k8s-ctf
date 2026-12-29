"""What each machine is for. It is written in the machine itself: two labels and «unschedulable», all that the platform may change there.

Pure functions over the nodes as Kubernetes describes them, so that the simulated cluster behaves like the real one.
"""
import re

from .errors import ApiError, invalid

CHALLENGES, BUILDS = "arena/retos", "arena/construcciones"
ROLES = {"challenges": CHALLENGES, "builds": BUILDS, "any": None}
PRESSURE = {"DiskPressure": "disk", "MemoryPressure": "memory", "PIDPressure": "pids"}
USERNS_KERNEL = (6, 3)  # the first one that can mount secrets and temporary folders for a pod with its own users


def labels(node):
    return node["metadata"].get("labels") or {}


def marked(node, label):
    return labels(node).get(label) == "true"


def is_control(node):
    return any(f"node-role.kubernetes.io/{r}" in labels(node) for r in ("control-plane", "master"))


def is_ready(node):
    return any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"].get("conditions", []))


def is_accepting(node):
    return not node["spec"].get("unschedulable")


def role(node):
    return "challenges" if marked(node, CHALLENGES) else "builds" if marked(node, BUILDS) else "control" if is_control(node) else "any"


def addresses(node):
    return [a["address"] for a in node["status"].get("addresses", []) if a["type"] in ("InternalIP", "ExternalIP")]


def address(node):
    return next((a["address"] for a in node["status"].get("addresses", []) if a["type"] == "InternalIP"), None)


# -- where things go

def for_challenges(config, nodes):
    """Labels a machine needs to receive instances: as soon as one is marked, the rest stop receiving them."""
    return config.node_selector or ({CHALLENGES: "true"} if any(marked(n, CHALLENGES) for n in nodes) else {})


def for_builds(config, nodes):
    """Without machines of their own, builds go where the challenges: a stranger's program stays away from the rest."""
    return {BUILDS: "true"} if any(marked(n, BUILDS) for n in nodes) else for_challenges(config, nodes)


def matching(nodes, selector):
    return [n for n in nodes if selector.items() <= labels(n).items()]


def open_for_challenges(config, nodes):
    return [n for n in matching(nodes, for_challenges(config, nodes)) if is_ready(n) and is_accepting(n)]


def own_users(config, nodes):
    """Whether instances get users of their own: root inside is nobody outside.

    Each kubelet asks its container runtime and writes the answer in the node, but nobody checks the kernel, so we do. Every machine where an
    instance may land has to pass. What cannot be known from here (its disk, an image with odd users) is found out by trying: a service
    that does not start this way is started again without it (kubernetes.py)."""
    if config.user_namespaces != "auto":
        return config.user_namespaces == "on"
    where = matching(nodes, for_challenges(config, nodes))
    # The answer is per runtime. With gVisor there is a stronger barrier already, and we do not know which of the answers is about it.
    return bool(where) and not config.runtime_class and all(_has_own_users(n) for n in where)


def _has_own_users(node):
    default = next((h for h in node["status"].get("runtimeHandlers") or [] if not h.get("name")), {})
    kernel = re.match(r"(\d+)\.(\d+)", node["status"]["nodeInfo"]["kernelVersion"])
    return (default.get("features") or {}).get("userNamespaces") is True and bool(kernel) and (int(kernel[1]), int(kernel[2])) >= USERNS_KERNEL


# -- changing them

def merged(target, patch):
    """A JSON merge patch, as Kubernetes would apply it."""
    result = dict(target)
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merged(result.get(key) or {}, value) if isinstance(value, dict) else value
    return result


def change(config, nodes, name, wanted):
    """The merge patch that leaves the machine `name` as asked, or an error if the CTF would stop working."""
    node = next((n for n in nodes if n["metadata"]["name"] == name), None)
    if node is None:
        raise ApiError(404, "not_found", "Esa máquina no está en el clúster.", "Actualiza la página: puede que la hayan quitado.")
    if not wanted or set(wanted) - {"role", "accepting"} or wanted.get("role", "any") not in list(ROLES) or not isinstance(wanted.get("accepting", True), bool):
        raise invalid("Ese cambio en la máquina no es válido.", "Elige para qué sirve la máquina, o si acepta retos nuevos.", "invalid_request")
    patch = {}
    if "role" in wanted:
        if wanted["role"] == "challenges" and is_control(node) and len(nodes) > 1:
            raise ApiError(409, "control_node", f"«{name}» manda en las demás máquinas, así que no puede dedicarse a los retos: quien se escapara de uno tendría el control de todo.",
                           "Dedica a los retos cualquiera de las otras.")
        patch["metadata"] = {"labels": {label: "true" if label == ROLES[wanted["role"]] else None for label in (CHALLENGES, BUILDS)}}
    if "accepting" in wanted:
        patch["spec"] = {"unschedulable": None if wanted["accepting"] else True}
    after = [merged(n, patch) if n is node else n for n in nodes]
    # Only if this is what closes the last one: with everything closed already, any change has to be possible.
    if open_for_challenges(config, nodes) and not open_for_challenges(config, after):
        raise ApiError(409, "last_node", "Con ese cambio no quedaría ninguna máquina donde arrancar retos.", "Antes, haz que otra máquina encendida acepte retos.")
    return patch


# -- showing them

def view(node, used):
    """`used`: what is already promised in it, {"cpu": millicores, "memory": MiB, "instances": set of ids, "builds": number}."""
    status, info = node["status"], node["status"]["nodeInfo"]
    return {
        "name": node["metadata"]["name"], "ready": is_ready(node), "role": role(node), "control": is_control(node), "accepting": is_accepting(node),
        "roles": [k.split("/")[1] for k in labels(node) if k.startswith("node-role.kubernetes.io/")] or ["worker"],
        "address": address(node) or "", "version": info["kubeletVersion"], "os": info["osImage"], "kernel": info["kernelVersion"],
        "pressure": [PRESSURE[c["type"]] for c in status.get("conditions", []) if c["type"] in PRESSURE and c["status"] == "True"],
        "cpu_capacity": f"{cpu(status['allocatable']['cpu'])}m", "cpu_requested": f"{used['cpu']}m",
        "memory_capacity": f"{memory(status['allocatable']['memory'])}Mi", "memory_requested": f"{used['memory']}Mi",
        "instances": len(used["instances"]), "builds": used["builds"]}


def nothing():
    return {"cpu": 0, "memory": 0, "instances": set(), "builds": 0}


def isolation(config, nodes):
    return {"user_namespaces": own_users(config, nodes), "runtime_class": config.runtime_class or None, "vpn_only": bool(config.allowed_networks)}


def cpu(text):
    return int(text[:-1]) if text.endswith("m") else int(float(text) * 1000)


def memory(text):
    """MiB from any Kubernetes quantity."""
    units = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1024**2, "k": 1000 / 1048576, "M": 1e6 / 1048576, "G": 1e9 / 1048576, "m": 1e-3 / 1048576}
    m = re.fullmatch(r"([\d.]+)([A-Za-z]*)", text)
    return int(float(m[1]) * units.get(m[2], 1 / 1048576))
