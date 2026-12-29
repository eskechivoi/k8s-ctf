"""docker-compose.yml -> our deployment spec. Explains in plain words whatever cannot be carried over."""
import os
import posixpath
import re

import yaml

from .archive import inside, read_text
from .dockerfile import FLAG_CONTENT, words
from .errors import issue
from .guess import INTERNAL_PORTS, known_port
from .interpolate import interpolate
from .spec import ALIAS, CAPABILITIES, COMMON, ENV_NAME, PATH, mebibytes, millicores, service_name

NAMES = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")
MAX_NODES = 20000
IGNORED = {  # harmless to drop, but worth telling
    "sysctls": "los ajustes del kernel (sysctls)", "ulimits": "los límites de proceso (ulimits)",
    "extra_hosts": "los nombres añadidos a mano (extra_hosts)", "dns": "el DNS propio", "gpus": "las GPU", "shm_size": "la memoria compartida (shm_size)",
}


class Loader(yaml.SafeLoader):
    """YAML 1.2 scalars, as Docker Compose reads them: 22:22 is text, not base 60, and «on» is not a boolean."""


Loader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag not in ("tag:yaml.org,2002:int", "tag:yaml.org,2002:bool", "tag:yaml.org,2002:timestamp", "tag:yaml.org,2002:float")]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))
Loader.add_implicit_resolver("tag:yaml.org,2002:int", re.compile(r"^[-+]?(?:0|[1-9][0-9]*)$"), list("-+0123456789"))
Loader.add_implicit_resolver("tag:yaml.org,2002:float", re.compile(r"^[-+]?[0-9]+\.[0-9]+$"), list("-+0123456789"))


def load_yaml(text):
    data, count = yaml.load(text, Loader), 0
    stack = [data]
    while stack:  # aliases are shared objects: walking them reveals a "billion laughs" document
        node = stack.pop()
        count += 1
        if count > MAX_NODES:
            raise yaml.YAMLError("too many nodes")
        if isinstance(node, dict):
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return data


def dotenv(text):
    values = {}
    for line in text.splitlines():
        line = line.strip().removeprefix("export ").strip()
        name, has, value = line.partition("=")
        if not has or line.startswith("#"):
            continue
        value = value.strip()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
            quote, value = value[0], value[1:value.find(value[0], 1)]
            if quote == '"':
                value = interpolate(value, values)
        else:
            value = interpolate(re.split(r"\s+#", value, maxsplit=1)[0], values)
        values[name.strip()] = value
    return values


def _fill(node, values, missing):
    if isinstance(node, str):
        return interpolate(node, values, missing)
    if isinstance(node, list):
        return [_fill(x, values, missing) for x in node]
    if isinstance(node, dict):
        return {k: _fill(v, values, missing) for k, v in node.items()}
    return node


def _as_list(value):
    return [] if value is None else value if isinstance(value, list) else [value]


def _mapping(value):
    """Compose accepts {A: b} and [A=b] for the same thing."""
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {k: (v if has else None) for k, has, v in (str(x).partition("=") for x in _as_list(value))}


def _command(value):
    if value is None or value == "":
        return None
    return [str(x) for x in value] if isinstance(value, list) else words(str(value))


def _ports(value):
    """[(container port, bound to loopback, udp)]"""
    found = []
    for item in _as_list(value):
        if isinstance(item, dict):
            target, host, kind = str(item.get("target", "")), str(item.get("host_ip", "")), str(item.get("protocol", "tcp"))
        else:
            text, _, kind = str(item).partition("/")
            host, _, target = text.rpartition(":")
        low, _, high = target.partition("-")
        if not low.isdigit():
            raise ValueError(str(item))
        for port in range(int(low), min(int(high or low), int(low) + 9) + 1):
            if not 1 <= port <= 65535:
                raise ValueError(str(item))
            found.append((port, host.startswith(("127.", "localhost", "[::1]")), kind.lower() == "udp"))
    return found


class Compose:
    def __init__(self, root, name):
        self.root, self.file = root, name
        self.folder = os.path.dirname(name)
        self.problems, self.warnings = [], []
        self.shared, self.data = {}, {}
        self.services, self.plans, self.expose = [], {}, []

    def problem(self, code, message, hint=None):
        self.problems.append(issue(code, message, hint, self.file))

    def warn(self, code, message, hint=None):
        self.warnings.append(issue(code, message, hint, self.file))

    def local(self, path):
        """Path relative to the root of the archive, or None when it is outside."""
        real = inside(self.root, os.path.join(self.folder, path))
        return None if real is None else os.path.relpath(real, os.path.realpath(self.root))

    def read(self):
        text = read_text(os.path.join(self.root, self.file))
        try:
            data = load_yaml(text)
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            where = f" (línea {mark.line + 1})" if mark else ""
            self.problem("compose_invalid", f"No se entiende {self.file}{where}.", "Revisa la sangría y los dos puntos de esa línea, o pruébalo con «docker compose config».")
            return self
        raw = data.get("services") if isinstance(data, dict) else None
        if not isinstance(raw, dict) or not raw:
            self.problem("compose_empty", f"{self.file} no tiene ningún servicio.", "Tiene que haber una sección «services» con al menos un contenedor.")
            return self
        env_path = inside(self.root, os.path.join(self.folder, ".env"))
        missing = set()
        data = _fill(data, dotenv(read_text(env_path)) if env_path else {}, missing)
        if missing:
            self.warn("variable_missing", f"Estas variables no tienen valor y se quedan vacías: {', '.join(sorted(missing))}.", "Ponles valor en un fichero .env junto al docker-compose.yml.")
        raw, self.data = data["services"], data
        active = {}
        for key, item in raw.items():
            if not isinstance(item, dict):
                self.problem("service_invalid", f"El servicio «{key}» está vacío o mal escrito.", "Ponle al menos «image» o «build».")
            elif item.get("profiles"):
                self.warn("profile_skipped", f"«{key}» solo arranca con un perfil, así que no lo desplegamos.", "Si lo necesitas, quítale «profiles».")
            else:
                active[str(key)] = item
        names = {}
        for key in active:
            name = service_name(key)
            name = f"s-{name}" if name.startswith("arena-") else name
            while name in names.values():
                name = f"{name[:38]}-2"
            names[key] = name
        for key, item in active.items():
            self.service(key, item, names)
        self.publish(active, names)
        self.networks(active, names)
        return self

    def service(self, key, item, names):
        name = names[key]
        plan = {"build": None, "image": None, "copies": [], "udp": [], "user": None, "workdir": None}
        spec = {"name": name, "image": None, "command": _command(item.get("entrypoint")), "args": _command(item.get("command")), "env": {}, "ports": [], "resources": {},
                "run_as_root": True, "read_only": item.get("read_only") is True, "capabilities": []}
        self.forbidden(key, item)
        if item.get("build"):
            plan["build"] = self.build(key, item["build"])
        elif item.get("image"):
            plan["image"] = spec["image"] = str(item["image"]).strip()
        else:
            self.problem("image_missing", f"El servicio «{key}» no dice qué imagen usar.", "Añádele «image: nombre» o «build: carpeta».")
        spec["env"], flag_env = self.environment(key, item)
        if flag_env:
            spec["flag"] = {"env": flag_env, "file": None}
        try:
            published = _ports(item.get("ports"))
            internal = _ports(item.get("expose"))
        except ValueError as e:
            self.problem("port_invalid", f"El puerto «{e}» de «{key}» no es válido.", "Escríbelo como \"8080:80\".")
            published = internal = []
        plan["published"] = published
        plan["udp"] = list(dict.fromkeys(p for p, _, udp in published + internal if udp))
        spec["ports"] = list(dict.fromkeys(p for p, _, udp in published + internal if not udp))
        if not spec["ports"] and not plan["udp"] and plan["image"] and (port := known_port(plan["image"])):
            spec["ports"] = [port]
        self.resources(key, item, spec)
        self.volumes(key, item, spec, plan)
        for cap in _as_list(item.get("cap_add")):
            cap = str(cap).upper().removeprefix("CAP_")
            if cap in CAPABILITIES:
                spec["capabilities"].append(cap)
            else:
                self.problem("capability_forbidden", f"«{key}» pide el permiso {cap}, que da acceso al servidor.", "Quítalo de «cap_add» y adapta el reto. Como cada jugador tiene su propia instancia, casi nunca hace falta.")
        aliases = [key, item.get("container_name"), item.get("hostname")]
        if isinstance(item.get("networks"), dict):
            for net in item["networks"].values():
                aliases += _as_list(net.get("aliases")) if isinstance(net, dict) else []
        aliases = [str(a) for a in dict.fromkeys(aliases) if a and str(a) != name and str(a) not in names.values() and ALIAS.match(str(a))]
        if aliases:
            spec["aliases"] = aliases[:10]
        needs = item.get("depends_on")
        needs = list(needs) if isinstance(needs, (list, dict)) else []
        if unknown := [n for n in needs if n not in names]:
            self.warn("dependency_missing", f"«{key}» espera a {', '.join(map(str, unknown))}, que no se despliega.")
        if needs := [names[n] for n in needs if n in names]:
            spec["depends_on"] = needs
        plan["user"] = str(item["user"]) if item.get("user") not in (None, "") else None
        plan["workdir"] = str(item["working_dir"]) if item.get("working_dir") else None
        for value, what in ((plan["user"], "user"), (plan["workdir"], "working_dir")):
            if value and not re.fullmatch(r"[\w./:@-]{1,200}", value):
                self.problem("service_invalid", f"El valor de «{what}» en «{key}» no es válido.")
        for option, text in IGNORED.items():
            if item.get(option):
                self.warn("option_ignored", f"En «{key}» no usamos {text}.", "Comprueba en la prueba que el reto funciona igual.")
        self.services.append(spec)
        self.plans[name] = plan

    def forbidden(self, key, item):
        because = "Eso daría acceso al servidor donde se ejecuta todo el CTF."
        if item.get("privileged") is True:
            self.problem("privileged", f"«{key}» pide permisos totales (privileged). {because}", "Quita «privileged: true». Si era para aislar a los jugadores (nsjail, jail), no hace falta: cada uno tiene su propia instancia. Pero cambia también la imagen base y abre el programa con socat, como en el ejemplo «Servicio de terminal»: sin ese permiso, la de antes no arranca.")
        for option in ("network_mode", "pid", "ipc", "userns_mode", "uts", "cgroup"):
            value = str(item.get(option) or "")
            if value == "host":
                self.problem(f"{option}_host", f"«{key}» usa «{option}: host». {because}", f"Quita «{option}: host». Los servicios ya se ven entre sí por su nombre.")
            elif value.startswith(("service:", "container:")):
                self.problem("shared_namespace", f"«{key}» comparte «{option}» con otro contenedor, y no podemos hacerlo.", "Haz que se comuniquen por el nombre del servicio en vez de por localhost.")
        if item.get("devices"):
            self.problem("devices", f"«{key}» usa dispositivos del servidor. {because}", "Quita «devices» del servicio.")
        if item.get("extends"):
            self.problem("extends_unsupported", f"«{key}» usa «extends», que no entendemos.", "Copia en este servicio la configuración que hereda.")
        for option in map(str, _as_list(item.get("security_opt"))):
            if "unconfined" in option:
                self.problem("security_opt", f"«{key}» desactiva una protección del servidor ({option}).", "Quita esa línea de «security_opt».")

    def build(self, key, build):
        if isinstance(build, str):
            build = {"context": build}
        if not isinstance(build, dict):
            self.problem("service_invalid", f"El «build» de «{key}» no es válido.")
            return None
        context = str(build.get("context") or ".")
        hint = "Incluye esa carpeta en el ZIP y usa una ruta relativa, como «build: ./web»."
        if "://" in context or context.startswith("git@"):
            self.problem("remote_context", f"«{key}» se construye desde una dirección de Internet.", hint)
            return None
        local = self.local(context)
        if local is None or not os.path.isdir(os.path.join(self.root, local)):
            self.problem("context_missing", f"La carpeta «{context}» de «{key}» no está en el ZIP.", hint)
            return None
        for option in ("additional_contexts", "ssh", "secrets", "entitlements", "privileged"):
            if build.get(option):
                self.problem("build_option", f"«{key}» usa la opción de construcción «{option}», que no admitimos.", "Quítala y copia lo que necesites en el Dockerfile.")
        inline = build.get("dockerfile_inline")
        dockerfile = None
        if not inline:
            wanted = str(build.get("dockerfile") or "Dockerfile")
            real = inside(self.root, os.path.join(local, wanted))
            if real is None or not os.path.isfile(real):
                self.problem("dockerfile_missing", f"No encontramos el Dockerfile de «{key}» ({posixpath.normpath(posixpath.join(local, wanted))}).", "Comprueba que está en el ZIP y que el nombre coincide, también en mayúsculas.")
                return None
            dockerfile = os.path.relpath(real, os.path.realpath(self.root))
        return {"context": local, "dockerfile": dockerfile, "inline": inline, "target": build.get("target"),
                "args": {k: str(v) for k, v in _mapping(build.get("args")).items() if v is not None}}

    def environment(self, key, item):
        env = {}
        for entry in _as_list(item.get("env_file")):
            path = entry.get("path") if isinstance(entry, dict) else entry
            local = self.local(str(path))
            if local is None or not os.path.isfile(os.path.join(self.root, local)):
                if not (isinstance(entry, dict) and entry.get("required") is False):
                    self.problem("env_file_missing", f"«{key}» lee sus variables de «{path}», que no está en el ZIP.", "Inclúyelo. Ojo: algunos programas no comprimen los ficheros que empiezan por punto.")
                continue
            env.update(dotenv(read_text(os.path.join(self.root, local))))
        env.update(_mapping(item.get("environment")))
        clean, flag_env = {}, None
        for name, value in env.items():
            if not ENV_NAME.match(name):
                self.warn("variable_invalid", f"La variable «{name[:60]}» de «{key}» no tiene un nombre válido y no la usamos.")
                continue
            value = "" if value is None else str(value).lower() if isinstance(value, bool) else str(value)
            if "FLAG" in name.upper() and FLAG_CONTENT.fullmatch(value.strip()):
                flag_env = flag_env or name
                self.warn("flag_replaced", f"La flag que venía en la variable «{name}» de «{key}» se sustituye por la que escribas en la plataforma.", "Así cada participante puede tener la suya.")
                continue
            clean[name] = value
        return clean, flag_env

    def resources(self, key, item, spec):
        limits = item.get("deploy") or {}
        for step in ("resources", "limits"):
            limits = limits.get(step) or {} if isinstance(limits, dict) else {}
        limits = limits if isinstance(limits, dict) else {}
        cpu, memory = limits.get("cpus") or item.get("cpus"), limits.get("memory") or item.get("mem_limit")
        try:
            if cpu:
                spec["resources"]["cpu"] = f"{max(millicores(cpu), 50)}m"
            if memory:
                spec["resources"]["memory"] = f"{max(mebibytes(memory), 32)}Mi"
        except ValueError:
            self.warn("resources_invalid", f"No entendemos el límite de CPU o memoria de «{key}» y usamos el normal.")

    def volumes(self, key, item, spec, plan):
        folders = [str(t).partition(":")[0] for t in _as_list(item.get("tmpfs"))]
        for entry in _as_list(item.get("volumes")):
            if isinstance(entry, dict):
                kind, source, target = entry.get("type", "volume"), str(entry.get("source") or ""), str(entry.get("target") or "")
            else:
                parts = str(entry).split(":")
                source, target = (parts[0], parts[1]) if len(parts) > 1 else ("", parts[0])
                kind = "bind" if source.startswith((".", "/", "~")) else "volume"
            if not PATH.match(target) or ".." in target.split("/"):
                self.problem("volume_invalid", f"El volumen «{entry}» de «{key}» no es válido.", "Escríbelo como «./carpeta:/ruta/en/el/contenedor».")
            elif kind == "bind":
                self.bind(key, source, target, plan)
            else:
                # The container's own disk already behaves like a fresh volume: starts with the image's files, dies with the instance.
                folders.append(target)
                if source:
                    self.shared.setdefault(source, []).append(key)
        for section in ("configs", "secrets"):
            defined = self.data.get(section) if isinstance(self.data.get(section), dict) else {}
            for entry in _as_list(item.get(section)):
                name = str(entry.get("source") if isinstance(entry, dict) else entry)
                target = str((entry.get("target") if isinstance(entry, dict) else None) or name)
                if not target.startswith("/"):
                    target = f"/run/secrets/{target}" if section == "secrets" else f"/{target}"
                source = defined.get(name)
                if not isinstance(source, dict) or not source.get("file"):
                    self.problem(f"{section}_unsupported", f"«{key}» usa «{name}», que no sale de un fichero del ZIP.", f"Defínelo en «{section}» con «file: ./fichero».")
                else:
                    self.bind(key, str(source["file"]), target, plan)
        if spec["read_only"] and folders:
            spec["empty_dirs"] = [f for f in dict.fromkeys(folders) if PATH.match(f)][:10]

    def bind(self, key, source, target, plan):
        if "docker.sock" in source or "docker.sock" in target:
            self.problem("docker_socket", f"«{key}» usa el control de Docker del servidor (docker.sock). Quien lo consiga controla el servidor entero.", "Quita ese volumen y busca otra forma de plantear el reto.")
            return
        local = None if source.startswith(("/", "~")) else self.local(source)
        if local is None:
            self.problem("host_mount", f"«{key}» usa «{source}», una carpeta de tu ordenador que no está en el ZIP.", "Mete esos ficheros en el ZIP y usa una ruta relativa, como «./datos:/datos».")
            return
        path = os.path.join(self.root, local)
        if not os.path.exists(path):
            self.warn("bind_missing", f"«{source}», que usa «{key}», no está en el ZIP: el contenedor verá una carpeta vacía.", "Si debía tener algo dentro, inclúyelo y vuelve a subirlo.")
            os.makedirs(path, exist_ok=True)
        plan["copies"].append((local, target))

    def publish(self, active, names):
        published = [(names[key], port, udp, loopback) for key in active for port, loopback, udp in self.plans.get(names[key], {}).get("published", [])]
        # A database published «to look at it from my laptop» should not be open to every player.
        main = [(s, p, udp) for s, p, udp, loopback in published if not loopback and (udp or p not in INTERNAL_PORTS)]
        main = main or [(s, p, udp) for s, p, udp, _ in published if udp or p not in INTERNAL_PORTS] or [x[:3] for x in published]
        for service, port, udp, _ in published:
            if (service, port, udp) not in main:
                self.warn("port_internal", f"El puerto {port} de «{service}» queda solo para uso interno del reto.", "Si los jugadores tienen que llegar a él, publícalo en el paso de conexión.")
        self.expose = list(dict.fromkeys(main))
        for source, users in self.shared.items():
            if len(set(users)) > 1:
                self.problem("volume_shared", f"{' y '.join(dict.fromkeys(users))} comparten el volumen «{source}», y cada contenedor tiene su propio disco.", "Junta esos servicios en uno o haz que se pasen los datos por la red.")

    def networks(self, active, names):
        """Only when they separate somebody: most files declare one network, or several that everybody shares."""
        used = {key: [str(n) for n in item["networks"]] if item.get("networks") and isinstance(item["networks"], (list, dict)) else [COMMON] for key, item in active.items()}
        if all(set(a) & set(b) for a in used.values() for b in used.values()):
            return
        clean = {COMMON: COMMON}
        for net in (n for nets in used.values() for n in nets):
            if net not in clean:
                name = service_name(net)
                clean[net] = name if name not in clean.values() else f"{name[:36]}-{len(clean)}"
        wanted = {names[key]: [clean[n] for n in nets] for key, nets in used.items()}
        for service in self.services:
            service["networks"] = wanted[service["name"]]


def read_compose(root, name):
    return Compose(root, name).read()
