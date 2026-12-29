"""Where the flag files of an upload end up inside the container, so that the platform can put the real flag on top."""
import os
import posixpath
import re

from .archive import files
from .ignore import pattern

NAME = re.compile(r"\.?flag[\w.-]*\Z", re.I)
CODE = (".py", ".c", ".cpp", ".h", ".js", ".ts", ".sh", ".go", ".php", ".rb", ".java", ".rs", ".pl", ".html", ".css", ".sql", ".json", ".yml", ".yaml", ".md")
USUAL = ("flag", "flag.txt")
FOLDER = re.compile(r"/(root|opt|tmp|srv|app|etc|var|usr|home(/[^/]+)?|var/www(/html)?)\Z")
MAX_SIZE = 4096
ARGUMENT = r"[^\s;&|<>]+"


def is_flag_file(path):
    """A small text called flag, flag.txt, flag2.txt… and not a program or a picture with that name."""
    name = os.path.basename(path)
    if not NAME.match(name) or name.lower().endswith(CODE) or not os.path.isfile(path) or os.path.getsize(path) > MAX_SIZE:
        return False
    with open(path, "rb") as f:
        return b"\0" not in f.read(MAX_SIZE)


def _into(dest, name, many=False):
    """Where Docker leaves a file copied to `dest`, which may be a folder that only the base image knows about."""
    folder = dest.endswith("/") or many or (not posixpath.splitext(dest)[1] and posixpath.splitext(name)[1] and not NAME.match(posixpath.basename(dest)))
    return posixpath.normpath(posixpath.join(dest, name) if folder else dest)


def _copied(sources, dest, present):
    """{place in the container: origin} for the files of `present` ({path: origin}) that this COPY takes."""
    found = {}
    for source in sources:
        source = posixpath.normpath(source.lstrip("/") or ".")
        rule = pattern(source)
        for path, origin in present.items():
            if source == ".":
                found[posixpath.normpath(posixpath.join(dest, path))] = origin
            elif m := rule.match(path):
                inside = m["inside"]
                found[posixpath.normpath(dest + inside) if inside else _into(dest, posixpath.basename(path), len(sources) > 1)] = origin
    return found


def in_stage(stage, stages, context, skip):
    """{path in the container: path in the context, or None when the Dockerfile writes it}, the last one written at the end.

    The key None is a file that ends in a place that cannot be known."""
    own = {f: f for f in files(context) if is_flag_file(os.path.join(context, f)) and not skip(f)}

    def walk(stage, depth=0):
        found = dict(walk(stage.parent, depth + 1)) if stage.parent else {}
        for sources, dest, origin in stage.copies:
            if origin == "<<":
                present = {posixpath.basename(dest): None} if NAME.match(posixpath.basename(dest)) else {}
                found.update({dest: None for _ in present})
                continue
            present = own
            if origin:
                before = next((s for n, s in enumerate(stages) if origin.lower() == s.name or origin == str(n)), None)
                present = {p.lstrip("/"): o for p, o in walk(before, depth + 1).items() if p} if before and before is not stage and depth < 20 else {}
            found.update(_copied(sources, dest, present))
        for run in stage.runs:
            _follow(run, stage.workdir, found)
        return found

    return walk(stage)


def _follow(run, workdir, found):
    """The orders of a RUN that write, move or delete a flag file."""
    def place(path):
        path = path.strip("\"'")
        whole = posixpath.normpath(posixpath.join(workdir, path))
        return f"{whole}/" if whole != "/" and path.endswith(("/", ".")) else whole

    def known(path):
        """Whether it is clear that the order leaves the file there, or in that folder. A wrong guess would not let the challenge start."""
        name = posixpath.basename(path)
        return path.endswith("/") or path == workdir or bool(NAME.match(name) or posixpath.splitext(name)[1] or FOLDER.match(path))

    for m in re.finditer(rf">\s*([\"']?[\w./-]*\bflag[\w.-]*)|\b(mv|cp|rm)\s+(?:-\S+\s+)*({ARGUMENT})(?:[ \t]+({ARGUMENT}))?", run, re.I):
        written, order, source, dest = m.groups()
        if written:
            if not written.lower().endswith(CODE):
                found[place(written)] = None
        elif place(source) in found:
            origin = found[place(source)] if order == "cp" else found.pop(place(source))
            if order == "rm":
                continue
            if dest and "$" not in dest and "`" not in dest and known(place(dest)):
                target = _into(place(dest), posixpath.basename(source))
                found.pop(target, None)
                found[target] = origin
            elif order == "mv":  # such as «/flag-$(md5sum…)»
                found[None] = origin


def choose(found):
    """The one that gets the flag: the last that has the usual name. None when its place is not known."""
    places = [p for p in found if p]
    usual = [p for p in places if posixpath.basename(p).lower() in USUAL]
    return (usual or places or [None])[-1]
