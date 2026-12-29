"""From an uploaded folder to a spec, plus the list of things its author has to know."""
import difflib
import os
import posixpath
import re

import yaml

from . import flagfile, guess
from .archive import files, inside, read_text
from .compose import NAMES as COMPOSE_NAMES
from .compose import load_yaml, read_compose
from .dockerfile import final_stage, instructions, parse
from .errors import ApiError, issue
from .ignore import ignored
from .spec import clean_spec

CHALLENGE_KEYS = ("name", "author", "category", "description", "attribution", "value", "type", "extra", "flags", "topics", "tags", "files",
                  "hints", "requirements", "next", "state", "connection_info", "protocol", "attempts", "version", "logic")
INSTRUCTIONS = {"FROM", "RUN", "CMD", "LABEL", "EXPOSE", "ENV", "ADD", "COPY", "ENTRYPOINT", "VOLUME", "USER", "WORKDIR", "ARG", "ONBUILD", "STOPSIGNAL", "HEALTHCHECK", "SHELL", "MAINTAINER", "#SYNTAX"}
# They isolate players from each other with permissions over the whole server.
JAIL = re.compile(r"pwn\.red/jail|redpwn/jail|kctf-docker/", re.I)
NO_JAIL = "Parte de una imagen normal, como «ubuntu:24.04», y abre tu programa con socat, como en el ejemplo «Servicio de terminal». Cada jugador tiene su propia instancia, así que no hace falta separarlos."
# login and su stay silent, with a blank terminal, where processes cannot gain privileges.
CHANGES_USER = re.compile(r"(?:^|[\s;&|\"'\[,:])(?:/(?:usr/)?s?bin/)?(?:login\s+-|login[\"']\s*,|su\s+-|su\s+\w+\s+-c|runuser\b|sudo\b|doas\b)", re.M)
OFFICIAL_SYNTAX = re.compile(r"(docker\.io/)?docker/dockerfile(-upstream)?(:[\w.-]+)?(@sha256:[0-9a-f]{64})?\Z")


class Analyzer:
    def __init__(self, root, registries=()):
        self.root, self.registries = root, [r for r in registries if r]
        self.files = files(root)
        self.problems, self.warnings = [], []
        self.kind, self.challenge, self.plans, self.spec = "static", None, {}, None
        self.flag_files = []  # {service, file (in the container, None when it cannot be known), path (in the upload, or None)}

    def problem(self, code, message, hint=None, path=None):
        self.problems.append(issue(code, message, hint, path))

    def warn(self, code, message, hint=None, path=None):
        self.warnings.append(issue(code, message, hint, path))

    def result(self):
        return {"kind": self.kind, "name": (self.challenge or {}).get("name"), "spec": self.spec, "challenge": self.challenge,
                "files": self.files, "flag_files": self.flag_files, "problems": self.problems, "warnings": self.warnings}

    def run(self):
        image = self.read_challenge()
        folder = self.find_folder(image)
        if folder is None:
            if not self.challenge and not self.problems and not self.warnings:
                self.warn("nothing_to_deploy", "No hay ningún Dockerfile ni docker-compose.yml: el reto será solo de ficheros para descargar.",
                          "Si necesita un servidor, añade un Dockerfile a la carpeta y vuelve a subirla.")
            return self
        name = self.pick(folder, COMPOSE_NAMES)
        if name:
            self.kind = "compose"
            compose = read_compose(self.root, name)
            self.problems += compose.problems
            self.warnings += compose.warnings
            self.plans = compose.plans
            if compose.services:
                self.complete(compose.services, compose.expose)
        elif name := self.pick(folder, ("dockerfile",)):
            self.kind = "dockerfile"
            self.plans = {"web": {"build": {"context": folder or ".", "dockerfile": name, "inline": None, "target": None, "args": {}},
                                  "image": None, "copies": [], "udp": [], "user": None, "workdir": None}}
            self.complete([{"name": "web", "image": None, "env": {}, "ports": [], "resources": {}, "capabilities": []}], [])
        elif image:
            self.kind = "image"
            self.plans = {"web": {"build": None, "image": image, "copies": [], "udp": [], "user": None, "workdir": None}}
            port = guess.known_port(image)
            self.complete([{"name": "web", "image": image, "env": {}, "ports": [port] if port else [], "resources": {}, "capabilities": []}], [])
        return self

    def pick(self, folder, names):
        present = {f.lower(): f for f in os.listdir(os.path.join(self.root, folder)) if os.path.isfile(os.path.join(self.root, folder, f))}
        for name in names:
            if name in present and inside(self.root, os.path.join(folder, present[name])):
                return posixpath.join(folder, present[name])
        return None

    def find_folder(self, image):
        """Folder that holds the compose file or the Dockerfile. "" is the root."""
        wanted = [n for n in (*COMPOSE_NAMES, "dockerfile")]
        if self.pick("", wanted) or image:
            return ""
        if self.build_folder:
            return self.build_folder
        for names in (COMPOSE_NAMES, ("dockerfile",)):
            folders = sorted({os.path.dirname(f) for f in self.files if os.path.basename(f).lower() in names and f.count("/") <= 3})
            if len(folders) == 1:
                self.warn("nested_folder", f"Usamos lo que hay en la carpeta «{folders[0]}», donde está el {'docker-compose' if names is COMPOSE_NAMES else 'Dockerfile'}.")
                return folders[0]
            if folders:
                self.kind = "compose" if names is COMPOSE_NAMES else "dockerfile"
                self.problem("many_dockerfiles", f"Hay varios contenedores posibles: {', '.join(folders[:6])}.",
                             "Si es un solo reto, añade un docker-compose.yml en la raíz que los una. Si son varios retos, súbelos por separado.")
                return None
        lookalike = next((f for f in self.files if re.fullmatch(r"dockerfile\.(txt|docker)|docker-compose\.(yml|yaml)\.txt", os.path.basename(f).lower())), None)
        if lookalike:
            self.warn("dockerfile_name", f"«{lookalike}» parece un fichero de Docker, pero su nombre termina en «.{lookalike.rsplit('.', 1)[-1]}».", "Quítale esa terminación y vuelve a subirlo.", lookalike)
        return None

    build_folder = None

    def read_challenge(self):
        """ctfcli's challenge.yml. Returns the image it names, if it is not something to build."""
        name = self.pick("", ("challenge.yml", "challenge.yaml"))
        if not name:
            return None
        try:
            data = load_yaml(read_text(os.path.join(self.root, name)))
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            self.warn("challenge_invalid", f"No se entiende {name}{f' (línea {mark.line + 1})' if mark else ''}: tendrás que rellenar los datos a mano.", "Revisa la sangría de esa línea.", name)
            return None
        if not isinstance(data, dict):
            return None
        self.challenge = {k: data[k] for k in CHALLENGE_KEYS if data.get(k) is not None}
        for path in data.get("files") or []:
            if isinstance(path, str) and path not in self.files and posixpath.normpath(path) not in self.files:
                self.warn("file_missing", f"challenge.yml menciona «{path}», que no está en el ZIP.", "Inclúyelo o quítalo de la lista.", name)
        image = data.get("image")
        if not isinstance(image, str) or not image.strip():
            return None
        image = re.sub(r"^(docker|registry|library)://", "", image.strip())
        folder = inside(self.root, image)
        if folder and os.path.isdir(folder):
            self.build_folder = "" if image in (".", "./") else os.path.relpath(folder, os.path.realpath(self.root))
            self.build_folder = self.build_folder if self.pick(self.build_folder, ("dockerfile", *COMPOSE_NAMES)) else None
            return None
        if image.startswith((".", "/")):
            self.warn("image_missing", f"challenge.yml construye «{image}», que no está en el ZIP.", "Incluye esa carpeta y vuelve a subirlo.", name)
            return None
        return None if self.pick("", ("dockerfile", *COMPOSE_NAMES)) else image

    def complete(self, services, expose):
        flagged = any(s.get("flag") for s in services)
        seen = {}
        for service in services:
            plan = self.plans[service["name"]]
            seen[service["name"]] = self.inspect(service, plan)
        if not expose:
            expose = self.guess_expose(services, seen)
        published = []
        for name, port, udp in expose:
            service = next(s for s in services if s["name"] == name)
            image, start, code = seen[name]
            kind = "udp" if udp else guess.protocol(port, image, start, code)
            if port in (443, 8443) and not udp:
                self.warn("https_port", f"«{name}» publica el puerto {port}, que suele ser HTTPS. Nosotros ya ponemos el HTTPS por delante.", "Publica mejor el puerto HTTP de tu aplicación (normalmente 80 u 8080).")
            label = "Web" if kind == "http" else "Conexión"
            published.append({"service": name, "port": port, "protocol": kind, "label": label if len(expose) == 1 else f"{label} ({name}:{port})"})
        if not flagged and published:
            first = next(s for s in services if s["name"] == published[0]["service"])
            built = [s for s in services if self.plans[s["name"]]["build"]]
            # A proxy in front of the only service with code of its own has nothing to do with the flag.
            likely = built[0] if len(built) == 1 else first
            target = next((s for s in services if s.get("_flag_file")), likely)
            target["flag"] = {"env": "FLAG", "file": None}
        for s in services:
            if s.get("flag") and s.get("_flag_file"):
                s["flag"].update(s["_flag_file"])
                self.explain_flag_file(s)
        try:
            self.spec = clean_spec({"services": services, "expose": published, "internet": False}, images_required=False, expose_required=False)
        except ApiError as e:
            self.problem(e.code, e.message, e.hint)
            return
        if not published and not self.problems:
            self.problem("port_unknown", "No sabemos en qué puerto escucha tu reto.",
                         "Indícalo aquí, o añade «EXPOSE 8000» (con tu puerto) al Dockerfile. Es el número que usas al probarlo: en «docker run -p 8080:80» sería el 80.")

    def guess_expose(self, services, seen):
        candidates = [(s["name"], p, udp) for s in services for ports, udp in ((s["ports"], False), (self.plans[s["name"]]["udp"], True)) for p in ports]
        public = [c for c in candidates if c[2] or c[1] not in guess.INTERNAL_PORTS]
        if len(services) == 1 and len(public) > 1:
            # nginx-like images declare 80 and 443: the first plain one is the site.
            plain = [c for c in public if c[2] or c[1] not in (443, 8443)]
            return plain or public
        if len(public) == 1:
            if self.kind == "compose":
                self.warn("port_guessed", f"Ningún servicio publica puertos: abriremos el {public[0][1]} de «{public[0][0]}».", "Cámbialo si no es ese.")
            return public
        if len(services) == 1 and candidates:
            return candidates[:1]
        return []

    def inspect(self, service, plan):
        """Fill what the service's Dockerfile tells. Returns (image, start command, code) as evidence for later guesses."""
        build = plan["build"]
        if not build:
            image = plan["image"] or ""
            self.check_registry([image], None)
            service["resources"].setdefault("memory", guess.default_memory(image))
            self.check_jail(service, image, "", None)
            self.note_flag_files(service, plan, {})
            return image, " ".join((service.get("command") or []) + (service.get("args") or [])), ""
        path = build["dockerfile"]
        text = build["inline"] or read_text(os.path.join(self.root, path))
        for word, _, _ in instructions(text):
            if word not in INSTRUCTIONS:
                close = difflib.get_close_matches(word, INSTRUCTIONS, 1)
                self.problem("dockerfile_syntax", f"El Dockerfile tiene una línea que empieza por «{word[:40]}», y Docker no la entiende.",
                             f"¿Querías escribir «{close[0]}»?" if close else "Cada línea empieza por una instrucción como FROM, RUN, COPY o CMD. Si es la continuación de la anterior, a esa le falta «\\» al final.", path)
                break
        parsed = parse(text, build["args"])
        stage = final_stage(parsed, str(build["target"]) if build["target"] else None)
        if stage is None:
            if build["target"]:
                self.problem("target_missing", f"El Dockerfile no tiene la etapa «{build['target']}».", "Revisa «target» en el docker-compose.yml.", path)
            else:
                self.problem("dockerfile_empty", "El Dockerfile está vacío o no empieza por FROM.", "La primera línea tiene que decir de qué imagen partes, por ejemplo «FROM python:3.12-slim».", path)
            return "", "", ""
        if parsed.syntax and not OFFICIAL_SYNTAX.match(parsed.syntax):
            self.problem("syntax_forbidden", "El Dockerfile usa un intérprete propio en su línea «# syntax=».", "Borra esa línea.", path)
        self.check_registry([*parsed.images, *(build["args"] or {}).values(), text], path)
        context = os.path.join(self.root, build["context"])
        self.check_copies(stage, context, path)
        self.check_jail(service, stage.external_base, f"{stage.start}\n{chr(10).join(stage.all_runs())}", path)
        if service.get("command") or service.get("args"):
            stage.entrypoint = " ".join(service.get("command") or [stage.entrypoint])
            stage.command = " ".join(service.get("args") or ([] if service.get("command") else [stage.command]))
        image = stage.external_base
        start, code = guess.evidence(stage, context)
        service["resources"].setdefault("memory", guess.default_memory(image, start))
        if not service["ports"] and not plan["udp"]:
            service["ports"], plan["udp"] = list(stage.ports), list(stage.udp_ports)
        if not service["ports"] and not plan["udp"]:
            found = guess.ports(stage, start, code)
            if known := guess.known_port(image):
                service["ports"] = [known]
            elif len(found) == 1 or (found and guess.ports(stage, start, "")):
                service["ports"] = found[:1]
                self.warn("port_guessed", f"El Dockerfile no dice en qué puerto escucha «{service['name']}». Por el código parece el {found[0]}.", "Compruébalo antes de seguir. Puedes dejarlo fijo añadiendo «EXPOSE» al Dockerfile.", path)
        if guess.loopback_only(stage, start, code):
            self.warn("loopback_bind", "El programa parece escuchar solo en 127.0.0.1, así que nadie podrá conectarse desde fuera del contenedor.", "Haz que escuche en 0.0.0.0. En Flask: app.run(host=\"0.0.0.0\", port=5000).", path)
        runs = "\n".join(stage.all_runs())
        if re.search(r"\bsudo\b|chmod\s+(-\S+\s+)*([2467][0-7]{3}|[ugoa]*\+\w*s)\b|\bsetcap\b", runs) or CHANGES_USER.search(start) or any("sudoers" in d for _, d, _ in stage.all_copies()):
            service["capabilities"] = sorted({*service["capabilities"], "SETUID"})
            self.warn("privilege_escalation", "El reto usa sudo, login o programas con permisos especiales (setuid). Lo permitimos dentro de su contenedor.", "No tienes que hacer nada.", path)
        found = flagfile.in_stage(stage, parsed.stages, context, ignored(context, os.path.join(self.root, path) if path else None))
        self.note_flag_files(service, plan, {p: origin and posixpath.normpath(posixpath.join(build["context"], origin)) for p, origin in found.items()}, runs)
        return image, start, code

    def note_flag_files(self, service, plan, found, runs=""):
        """`found`: {path in the container: path in the upload}. What the compose file mounts goes on top."""
        for local, target in plan["copies"]:
            path = os.path.join(self.root, local)
            inner = {f: f for f in files(path)} if os.path.isdir(path) else {"": ""}
            found.update({posixpath.normpath(posixpath.join(target, f)): posixpath.normpath(posixpath.join(local, f)) for f in inner if flagfile.is_flag_file(os.path.join(path, f) if f else path)})
        if not found:
            return
        chosen = flagfile.choose(found)
        self.flag_files += [{"service": service["name"], "file": p, "path": origin} for p, origin in found.items()]
        if not chosen:
            return
        base = re.escape(posixpath.basename(chosen))
        only_root = re.search(rf"chmod\s+0?4[04]0\s+[^&;\n]*{base}", runs) and not re.search(rf"chown\s+[^&;\n]*{base}", runs)
        service["_flag_file"] = {"file": chosen, "mode": "0400"} if only_root else {"file": chosen}

    def explain_flag_file(self, service):
        chosen = service["flag"]["file"]
        own = [f for f in self.flag_files if f["service"] == service["name"]]
        path = next(f["path"] for f in own if f["file"] == chosen)
        self.warn("flag_replaced", f"El fichero «{chosen}» tendrá la flag que escribas en la plataforma, no la que hay en el ZIP.", "Así cada participante puede tener la suya.", path)
        # The same file in two places is not two flags.
        others = [f["file"] for f in own if f["file"] not in (None, chosen) and (f["path"] is None or f["path"] != path)]
        if others:
            self.warn("flag_files", f"Hay más ficheros de flag: {', '.join(f'«{o}»' for o in others[:5])}. Se quedan con lo que traen: solo cambiamos «{chosen}».",
                      "Si la flag buena está en otro, escribe su ruta en «Quién recibe la flag».", path)

    def check_registry(self, texts, path):
        for text in texts:
            if any(registry in (text or "") for registry in self.registries):
                self.problem("registry_forbidden", "El reto usa una imagen del almacén interno de la plataforma.", "Parte de una imagen pública, como «python:3.12-slim».", path)
                return

    def check_jail(self, service, image, start, path):
        if JAIL.search(image):
            self.problem("jail_base", f"«{image.split(':')[0]}» necesita permisos totales sobre el servidor, y aquí no arranca.", NO_JAIL, path)
        elif re.search(r"\bnsjail\b", start):
            self.warn("jail", f"«{service['name']}» parece usar nsjail, que necesita permisos totales sobre el servidor: lo más probable es que no arranque.", NO_JAIL, path)

    def check_copies(self, stage, context, path):
        real = os.path.realpath(context)
        skip, present = ignored(context, os.path.join(self.root, path) if path else None), files(context)
        lower = {f.lower(): f for f in present}
        for sources, _, origin in stage.all_copies():
            for source in sources:
                clean = posixpath.normpath(source.lstrip("/"))
                if origin or "://" in source or source.startswith("git@") or re.search(r"[*?\[$<]", source) or clean == ".":
                    continue
                target = inside(real, clean)
                if target and os.path.lexists(target):
                    taken = [f for f in present if f.startswith(clean + "/")] if os.path.isdir(target) else [clean]
                    if taken and all(map(skip, taken)):
                        self.problem("copy_ignored", f"El Dockerfile copia «{source}», pero tu .dockerignore lo excluye.", "Quita esa línea del .dockerignore.", path)
                    continue
                other = lower.get(clean.lower())
                hint = f"En el ZIP se llama «{other}»: en Linux importan las mayúsculas." if other else "Añade el fichero al ZIP o corrige el nombre en el Dockerfile."
                self.problem("copy_missing", f"El Dockerfile copia «{source}», pero no está en el ZIP.", hint, path)


def analyze(root, registries=()):
    return Analyzer(root, registries).run()
