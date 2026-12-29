"""Just enough of a Dockerfile parser to understand a challenge without building it."""
import json
import posixpath
import re
import shlex
from dataclasses import dataclass, field

from .interpolate import interpolate

HEREDOC = re.compile(r"<<-?\s*[\"']?([A-Za-z_]\w*)[\"']?")
FLAG_CONTENT = re.compile(r"\b[A-Za-z0-9_\-]{1,32}\{[^{}\s]{1,200}\}")


@dataclass
class Stage:
    name: str
    base: str
    parent: "Stage | None" = None
    ports: list = field(default_factory=list)
    udp_ports: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    workdir: str = "/"
    command: str = ""
    entrypoint: str = ""
    user: str = ""
    copies: list = field(default_factory=list)  # (sources, absolute destination, from_stage)
    runs: list = field(default_factory=list)
    unknown_port: bool = False

    @property
    def external_base(self):
        return self.parent.external_base if self.parent else self.base

    @property
    def start(self):
        return f"{self.entrypoint} {self.command}".strip()

    def all_copies(self):
        return (self.parent.all_copies() if self.parent else []) + self.copies

    def all_runs(self):
        return (self.parent.all_runs() if self.parent else []) + self.runs


@dataclass
class Dockerfile:
    stages: list
    images: list  # every image it takes from outside
    syntax: str = ""


def instructions(text):
    """(INSTRUCTION, arguments, heredoc bodies)"""
    lines = text.replace("\r\n", "\n").split("\n")
    escape, directives, i = "\\", True, 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if directives and (m := re.match(r"#\s*(\w+)\s*=\s*(\S+)", line)):
            if m[1].lower() == "escape" and m[2] in ("`", "\\"):
                escape = m[2]
            elif m[1].lower() == "syntax":
                yield "#SYNTAX", m[2], []
            continue
        directives = False
        if not line or line.startswith("#"):
            continue
        while line.endswith(escape) and i < len(lines):
            following = lines[i].strip()
            i += 1
            if following.startswith("#") or not following:
                continue
            line = line[:-1].rstrip() + " " + following
        if line.endswith(escape):
            line = line[:-1]
        word, _, rest = line.partition(" ")
        word, bodies = word.upper(), []
        if word in ("RUN", "COPY", "ADD"):
            for tag in HEREDOC.findall(rest):
                body = []
                while i < len(lines) and lines[i].strip() != tag:
                    body.append(lines[i])
                    i += 1
                i += 1
                bodies.append("\n".join(body))
        yield word, rest.strip(), bodies


def words(text):
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _exec(text):
    if text.startswith("["):
        try:
            return " ".join(str(x) for x in json.loads(text))
        except ValueError:
            pass
    return text


def _pairs(text):
    parts = words(text)
    if parts and "=" not in parts[0]:
        name, _, value = text.partition(" ")
        return [(name, value.strip())]
    return [tuple(p.split("=", 1)) for p in parts if "=" in p]


def _split_flags(rest):
    flags = {}
    while m := re.match(r"--([\w.-]+)(?:=(\S+))?\s+", rest):
        flags.setdefault(m[1], []).append(m[2] or "")
        rest = rest[m.end():]
    return flags, rest


def parse(text, build_args=None):
    build_args = {k: str(v) for k, v in (build_args or {}).items() if v is not None}
    global_args, stages, images, syntax = {}, [], [], ""
    stage, scope = None, {}

    def find(name):
        name = name.lower()
        for number, s in enumerate(stages):
            if s.name == name or str(number) == name:
                return s
        return None

    for word, rest, bodies in instructions(text):
        if word == "#SYNTAX":
            syntax = rest
        elif word == "ARG":
            for item in words(rest):
                name, has, default = item.partition("=")
                target = global_args if stage is None else scope
                value = build_args.get(name)
                if value is None:
                    value = interpolate(default, target) if has else global_args.get(name)
                if value is not None:
                    target[name] = value
        elif word == "FROM":
            _, rest = _split_flags(rest + " ")
            parts = interpolate(rest.strip(), global_args).split()
            base = parts[0] if parts else ""
            name = parts[2].lower() if len(parts) > 2 and parts[1].lower() == "as" else ""
            parent = find(base)
            if parent is None and base and base != "scratch":
                images.append(base)
            stage = Stage(name, base, parent)
            if parent:
                stage.ports, stage.udp_ports, stage.env = list(parent.ports), list(parent.udp_ports), dict(parent.env)
                stage.workdir, stage.command = parent.workdir, parent.command
                stage.entrypoint, stage.user, stage.unknown_port = parent.entrypoint, parent.user, parent.unknown_port
            stages.append(stage)
            scope = dict(stage.env)
        elif stage is None:
            continue
        elif word == "ENV":
            for name, value in _pairs(rest):
                stage.env[name] = scope[name] = interpolate(value, scope)
        elif word == "EXPOSE":
            missing = set()
            for item in interpolate(rest, scope, missing).split():
                port, _, kind = item.partition("/")
                low, _, high = port.partition("-")
                if not low.isdigit():
                    continue
                known = stage.udp_ports if kind.lower() == "udp" else stage.ports
                for number in range(int(low), min(int(high or low), int(low) + 9) + 1):
                    if number not in known:
                        known.append(number)
            stage.unknown_port = bool(missing) and not stage.ports
        elif word == "WORKDIR":
            stage.workdir = posixpath.normpath(posixpath.join(stage.workdir, interpolate(rest, scope).strip("\"'")))
        elif word == "USER":
            stage.user = interpolate(rest, scope)
        elif word == "CMD":
            stage.command = interpolate(_exec(rest), scope)
        elif word == "ENTRYPOINT":
            stage.entrypoint, stage.command = interpolate(_exec(rest), scope), ""
        elif word in ("COPY", "ADD"):
            flags, rest = _split_flags(rest)
            rest = interpolate(rest, scope)
            try:
                parts = json.loads(rest) if rest.startswith("[") else words(rest)
            except ValueError:
                parts = []
            origin = flags.get("from", [""])[0]
            if origin and find(origin) is None:
                images.append(origin)
            if len(parts) >= 2:
                dest = posixpath.normpath(posixpath.join(stage.workdir, parts[-1]))
                if (parts[-1] in (".", "..") or parts[-1].endswith(("/", "/.", "/.."))) and dest != "/":
                    dest += "/"
                stage.copies.append((parts[:-1], dest, origin or ("<<" if bodies else "")))
        elif word == "RUN":
            flags, rest = _split_flags(rest)
            for mount in flags.get("mount", []):
                if (m := re.search(r"(?:^|,)from=([^,]+)", mount)) and find(m[1]) is None:
                    images.append(interpolate(m[1], scope))
            stage.runs.append("\n".join([rest, *bodies]))
    return Dockerfile(stages, images, syntax)


def final_stage(parsed, target=None):
    if target:
        for number, s in enumerate(parsed.stages):
            if s.name == target.lower() or str(number) == target:
                return s
        return None
    return parsed.stages[-1] if parsed.stages else None
