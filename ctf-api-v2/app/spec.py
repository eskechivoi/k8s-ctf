"""Validation of the deployment spec (CONTRATO.md). Nothing reaches the cluster without passing here.

Optional service fields beyond the contract, only present when needed:
  depends_on: names of services that must be up first     aliases: other names the service answers to
  empty_dirs: writable folders of a read-only container   flag.mode: "0400" when only root may read the flag
  ports: only the TCP ones, which can be tried from outside. A UDP one is only in `expose`.
  networks: it only sees the services that share one with it. Without the field it is in the common one, COMMON.
"""
import re

from .errors import invalid

CAPABILITIES = {
    "NET_BIND_SERVICE", "CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE", "FOWNER", "SYS_CHROOT", "KILL",
    "SETPCAP", "SETFCAP", "AUDIT_WRITE", "MKNOD", "NET_RAW", "FSETID", "SYS_PTRACE",
}
# What Docker grants by default, minus NET_RAW and MKNOD.
DEFAULT_CAPABILITIES = {
    "NET_BIND_SERVICE", "CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE", "FOWNER", "SYS_CHROOT", "KILL",
    "SETPCAP", "SETFCAP", "AUDIT_WRITE", "FSETID",
}
MAX_SERVICES, MAX_EXPOSE, MAX_NETWORKS = 10, 10, 10
COMMON = "default"
MAX_CPU, MAX_MEMORY = 4000, 4096  # millicores and MiB, for the whole instance
DEFAULT_RESOURCES = {"cpu": "250m", "memory": "256Mi"}

NAME = re.compile(r"[a-z]([a-z0-9-]{0,38}[a-z0-9])?\Z")
ALIAS = re.compile(r"[A-Za-z0-9_]([A-Za-z0-9_.-]{0,61}[A-Za-z0-9_])?\Z")
IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-/:]*(@sha256:[0-9a-f]{64})?\Z")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}\Z")
PATH = re.compile(r"/[^\0:]{1,254}\Z")
UNITS = {"k": 1 / 1024, "ki": 1 / 1024, "m": 1, "mi": 1, "mb": 1, "g": 1024, "gi": 1024, "gb": 1024, "": 1 / 1048576, "b": 1 / 1048576}


def service_name(raw):
    """Closest valid name: compose allows «my_db», the cluster does not."""
    name = re.sub(r"[^a-z0-9]+", "-", str(raw).lower()).strip("-")[:40].strip("-")
    if not name:
        return "servicio"
    return name if name[0].isalpha() else f"s-{name}"[:40].strip("-")


def millicores(value):
    text = str(value).strip()
    if re.fullmatch(r"\d+m", text):
        return int(text[:-1])
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return int(float(text) * 1000)
    raise ValueError(value)


def mebibytes(value):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-zA-Z]*)", str(value).strip())
    if not m or m[2].lower() not in UNITS:
        raise ValueError(value)
    return int(float(m[1]) * UNITS[m[2].lower()])


def _list(value, what):
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise invalid(f"{what} tiene que ser una lista.")
    return value


def _port(value, where):
    if isinstance(value, bool) or not str(value).isdigit() or not 1 <= int(value) <= 65535:
        raise invalid(f"El puerto «{value}» de {where} no es válido.", "Escribe un número entre 1 y 65535.")
    return int(value)


def _command(value, name):
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(x, (str, int, float)) for x in value) or len(value) > 200:
        raise invalid(f"La orden de arranque de «{name}» no es válida.", "Tiene que ser una lista de textos.")
    return [str(x) for x in value] or None


def _path(value, what):
    if not isinstance(value, str) or not PATH.match(value) or ".." in value.split("/") or value.startswith(("/proc", "/sys", "/dev/")):
        raise invalid(f"La ruta «{value}» de {what} no es válida.", "Usa una ruta completa dentro del contenedor, por ejemplo /flag.txt.")
    return value


def _service(raw, images_required):
    if not isinstance(raw, dict):
        raise invalid("Hay un servicio con un formato que no se entiende.")
    name = raw.get("name")
    if not isinstance(name, str) or not NAME.match(name) or name.startswith("arena-"):
        raise invalid(f"El nombre de servicio «{name}» no es válido.", "Usa minúsculas, números y guiones, empezando por una letra (por ejemplo, web).")
    image = raw.get("image") or None
    if image is None and images_required:
        raise invalid(f"Al servicio «{name}» le falta la imagen.", "Construye el reto antes de arrancarlo.", "image_missing")
    if image is not None and (not isinstance(image, str) or len(image) > 512 or not IMAGE.match(image)):
        raise invalid(f"La imagen «{image}» de «{name}» no es válida.", "Escríbela como en Docker, por ejemplo nginx:1.27.")
    env = raw.get("env") or {}
    if not isinstance(env, dict) or len(env) > 200:
        raise invalid(f"Las variables de entorno de «{name}» no son válidas.")
    for key, value in env.items():
        if not isinstance(key, str) or not ENV_NAME.match(key):
            raise invalid(f"La variable «{key}» de «{name}» no tiene un nombre válido.", "Usa letras, números y guion bajo.")
        if len(str(value)) > 32768:
            raise invalid(f"La variable «{key}» de «{name}» es demasiado larga.")
    ports = list(dict.fromkeys(_port(p, f"«{name}»") for p in _list(raw.get("ports"), "Los puertos")))
    if len(ports) > 20:
        raise invalid(f"«{name}» tiene demasiados puertos.", "Deja solo los que se usan.")
    resources = {**DEFAULT_RESOURCES, **{k: v for k, v in (raw.get("resources") or {}).items() if v}}
    try:
        cpu, memory = millicores(resources["cpu"]), mebibytes(resources["memory"])
    except ValueError:
        raise invalid(f"La CPU o la memoria de «{name}» no es válida.", "Usa valores como 250m de CPU y 256Mi de memoria.")
    if cpu < 10 or memory < 16:
        raise invalid(f"«{name}» tiene muy poca CPU o memoria para arrancar.", "Usa al menos 50m de CPU y 32Mi de memoria.")
    capabilities = sorted({str(c).upper().removeprefix("CAP_") for c in _list(raw.get("capabilities"), "Los permisos")})
    if unknown := set(capabilities) - CAPABILITIES:
        raise invalid(f"«{name}» pide un permiso que no damos por seguridad: {', '.join(sorted(unknown))}.",
                      "Quita ese permiso y adapta el reto para que no lo necesite.", "capability_forbidden")
    service = {
        "name": name, "image": image,
        "command": _command(raw.get("command"), name), "args": _command(raw.get("args"), name),
        "env": {k: "" if v is None else str(v) for k, v in env.items()},
        "ports": ports,
        "resources": {"cpu": f"{cpu}m", "memory": f"{memory}Mi"},
        "run_as_root": raw.get("run_as_root") is not False,
        "read_only": raw.get("read_only") is True,
        "capabilities": capabilities,
    }
    if flag := raw.get("flag"):
        if not isinstance(flag, dict):
            raise invalid(f"La configuración de la flag de «{name}» no es válida.")
        clean = {"env": flag.get("env") or None, "file": flag.get("file") or None}
        if clean["env"] and not ENV_NAME.match(str(clean["env"])):
            raise invalid(f"La variable de la flag «{clean['env']}» no es válida.", "Usa un nombre como FLAG.")
        if clean["file"]:
            _path(clean["file"], "la flag")
        if str(flag.get("mode") or "") in ("0400", "400"):
            clean["mode"] = "0400"
        if clean["env"] or clean["file"]:
            service["flag"] = clean
            service["env"].pop(clean["env"], None)
    if aliases := _list(raw.get("aliases"), "Los alias"):
        if len(aliases) > 10 or not all(isinstance(a, str) and ALIAS.match(a) for a in aliases):
            raise invalid(f"Los otros nombres de «{name}» no son válidos.")
        service["aliases"] = [a for a in dict.fromkeys(aliases) if a != name]
    if folders := _list(raw.get("empty_dirs"), "Las carpetas temporales"):
        if len(folders) > 10:
            raise invalid(f"«{name}» tiene demasiadas carpetas temporales.")
        service["empty_dirs"] = list(dict.fromkeys(_path(f, "la carpeta temporal") for f in folders))
    if nets := _list(raw.get("networks"), "Las redes"):
        if len(nets) > MAX_NETWORKS or not all(isinstance(n, str) and NAME.match(n) for n in nets):
            raise invalid(f"Las redes de «{name}» no son válidas.", f"Usa como mucho {MAX_NETWORKS}, con nombres en minúsculas, números y guiones (por ejemplo, interna).")
        if set(nets) != {COMMON}:
            service["networks"] = sorted(set(nets))
    if needs := _list(raw.get("depends_on"), "Las dependencias"):
        service["depends_on"] = list(dict.fromkeys(str(n) for n in needs))
    return service


def _check_cycles(services):
    needs = {s["name"]: set(s.get("depends_on", [])) for s in services}
    while ready := [n for n, waits in needs.items() if not waits]:
        for name in ready:
            del needs[name]
        for waits in needs.values():
            waits.difference_update(ready)
    if needs:
        raise invalid(f"Hay servicios que se esperan entre sí: {', '.join(sorted(needs))}.", "Quita uno de los depends_on.")


def clean_spec(raw, images_required=True, expose_required=True):
    if not isinstance(raw, dict):
        raise invalid("La configuración de despliegue no tiene el formato esperado.")
    services = [_service(s, images_required) for s in _list(raw.get("services"), "Los servicios")]
    if not services:
        raise invalid("El reto no tiene ningún contenedor que arrancar.", "Sube un ZIP con un Dockerfile o indica una imagen.")
    if len(services) > MAX_SERVICES:
        raise invalid(f"El reto tiene más de {MAX_SERVICES} contenedores.", "Junta servicios o quita los que no hagan falta.")
    by_name = {s["name"]: s for s in services}
    if len(by_name) != len(services):
        raise invalid("Hay dos servicios con el mismo nombre.", "Cambia el nombre de uno de ellos.")
    for service in services:
        if unknown := set(service.get("depends_on", [])) - set(by_name):
            raise invalid(f"«{service['name']}» depende de un servicio que no existe: {', '.join(sorted(unknown))}.")
        taken = [a for a in service.get("aliases", []) if a in by_name]
        service["aliases"] = [a for a in service.get("aliases", []) if a not in taken]
        if not service["aliases"]:
            del service["aliases"]
    _check_cycles(services)
    if sum(millicores(s["resources"]["cpu"]) for s in services) > MAX_CPU or sum(mebibytes(s["resources"]["memory"]) for s in services) > MAX_MEMORY:
        raise invalid(f"El reto pide demasiados recursos: el máximo es {MAX_CPU // 1000} CPU y {MAX_MEMORY // 1024} GB de memoria en total.",
                      "Baja la CPU o la memoria de sus servicios.", "too_many_resources")
    expose, seen = [], set()
    for item in _list(raw.get("expose"), "Los puertos publicados"):
        if not isinstance(item, dict) or item.get("service") not in by_name:
            raise invalid("Hay un puerto publicado de un servicio que no existe.", "Elige uno de los servicios del reto.")
        service, port = by_name[item["service"]], _port(item.get("port"), f"«{item['service']}»")
        protocol = item.get("protocol") or "http"
        if protocol not in ("http", "tcp", "udp"):
            raise invalid(f"El tipo de conexión «{protocol}» no es válido.", "Elige http (web), tcp (nc) o udp (nc -u).")
        if (service["name"], port, protocol == "udp") in seen:
            continue
        seen.add((service["name"], port, protocol == "udp"))
        if protocol != "udp" and port not in service["ports"]:
            service["ports"].append(port)
        label = re.sub(r"[\x00-\x1f<>]", "", str(item.get("label") or "")).strip()[:60]
        expose.append({"service": service["name"], "port": port, "protocol": protocol, "label": label or ("Web" if protocol == "http" else "Conexión")})
    for name, port, udp in seen:  # nobody would answer there over TCP, and the instance would never be ready
        if udp and (name, port, False) not in seen and port in by_name[name]["ports"]:
            by_name[name]["ports"].remove(port)
    if expose_required and not expose:
        raise invalid("No sabemos en qué puerto escucha el reto.", "Indica el puerto de tu aplicación, el mismo que usas al probarla en tu ordenador.", "port_unknown")
    if len(expose) > MAX_EXPOSE:
        raise invalid(f"El reto publica más de {MAX_EXPOSE} puertos.", "Publica solo los que necesiten los jugadores.")
    if expose and not any(s.get("flag") for s in services) and not any("flag" in s for s in raw["services"]):
        by_name[expose[0]["service"]]["flag"] = {"env": "FLAG", "file": None}
    return {"services": services, "expose": expose, "internet": raw.get("internet") is True}
