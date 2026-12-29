"""Unpacks what an author uploads. The archive is hostile until proven otherwise."""
import os
import shutil
import stat
import tarfile
import zipfile

from .errors import issue, ApiError

MAX_FILES = 5000
MAX_PATH = 400
JUNK = {"__MACOSX", ".DS_Store", "Thumbs.db", "desktop.ini"}
CHUNK = 1 << 20


def bad(message, hint=None, code="bad_archive"):
    return ApiError(422, code, message, hint)


def _clean(name):
    """Relative POSIX path, or None for something to skip."""
    name = name.replace("\\", "/")
    if "\0" in name or len(name) > MAX_PATH:
        raise bad("El comprimido tiene un nombre de fichero no válido.", "Acorta o cambia el nombre de los ficheros y vuelve a comprimir.")
    if name.startswith("/") or name[1:2] == ":":
        raise bad(f"El comprimido usa una ruta absoluta: «{name}».", "Comprime la carpeta del reto directamente, sin rutas completas del disco.")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise bad(f"El comprimido intenta salirse de su carpeta: «{name}».", "Quita las rutas con «..» y vuelve a comprimir.")
    if not parts or JUNK & set(parts) or parts[-1].startswith("._"):
        return None
    return "/".join(parts)


class _Unpacker:
    def __init__(self, dest, max_bytes):
        self.dest, self.left, self.max_bytes = dest, max_bytes, max_bytes
        self.count, self.links = 0, []

    def path(self, name):
        self.count += 1
        if self.count > MAX_FILES:
            raise bad(f"El comprimido tiene más de {MAX_FILES} ficheros.", "Quita carpetas que no hagan falta, como node_modules, .venv o .git.", "too_many_files")
        target = os.path.join(self.dest, name)
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
        except OSError:
            raise bad(f"«{name}» aparece a la vez como fichero y como carpeta.", "Vuelve a crear el comprimido.")
        return target

    def folder(self, name):
        try:
            os.makedirs(self.path(name), exist_ok=True)
        except OSError:
            raise bad(f"«{name}» aparece a la vez como fichero y como carpeta.", "Vuelve a crear el comprimido.")

    def file(self, name, source, mode):
        target = self.path(name)
        if os.path.isdir(target):
            raise bad(f"«{name}» aparece a la vez como fichero y como carpeta.", "Vuelve a crear el comprimido.")
        with open(target, "wb") as out:
            while chunk := source.read(CHUNK):
                self.left -= len(chunk)
                if self.left < 0:
                    raise bad(f"Descomprimido ocupa más de {self.max_bytes >> 20} MB.", "Quita lo que no haga falta o descárgalo desde el Dockerfile.", "too_big")
                out.write(chunk)
        os.chmod(target, (mode & 0o777) | 0o600)

    def link(self, name, target):
        self.links.append((name, target))

    def finish(self):
        """Links go last, so no file can be written through one, and are checked for real once they all exist."""
        root, made = os.path.realpath(self.dest), []
        for name, target in self.links:
            path = self.path(name)
            if os.path.lexists(path):
                continue
            os.symlink(target, path)
            made.append((name, path))
        for name, path in made:
            real = os.path.realpath(path)
            if os.path.isabs(os.readlink(path)) or (real != root and not real.startswith(root + os.sep)):
                raise bad(f"El enlace «{name}» apunta fuera del comprimido.", "Sustituye el enlace por el fichero de verdad y vuelve a comprimir.")


def _unzip(path, out):
    needs_mode = set()
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            name = _clean(info.filename)
            if name is None:
                continue
            if info.flag_bits & 1:
                raise bad("El ZIP tiene contraseña.", "Vuelve a comprimirlo sin contraseña.")
            mode = info.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if info.is_dir() or info.filename.endswith("\\"):
                out.folder(name)
            elif kind == stat.S_IFLNK:
                if info.file_size > MAX_PATH:
                    raise bad(f"El enlace «{name}» no es válido.")
                out.link(name, z.read(info).decode("utf-8", "replace"))
            elif kind not in (0, stat.S_IFREG):
                raise bad(f"«{name}» no es un fichero normal.", "Quita dispositivos, tuberías y sockets del comprimido.")
            else:
                with z.open(info) as source:
                    out.file(name, source, mode or 0o644)
                if not mode & 0o777:
                    needs_mode.add(name)
    return needs_mode


def _untar(path, out):
    with tarfile.open(path, "r:gz") as t:
        for member in t:
            name = _clean(member.name)
            if name is None:
                continue
            if member.isdir():
                out.folder(name)
            elif member.issym():
                out.link(name, member.linkname)
            elif member.isreg():
                out.file(name, t.extractfile(member), member.mode)
            elif member.islnk():
                origin = os.path.join(out.dest, _clean(member.linkname) or "")
                if not os.path.isfile(origin):
                    raise bad(f"El enlace «{name}» apunta a un fichero que no está.", "Sustituye el enlace por el fichero de verdad.")
                with open(origin, "rb") as source:
                    out.file(name, source, member.mode)
            else:
                raise bad(f"«{name}» no es un fichero normal.", "Quita dispositivos, tuberías y sockets del comprimido.")
    return set()


def _repair(root, needs_mode):
    """Windows drops the executable bit and may write CRLF: either makes a script fail with a baffling error."""
    fixed = []
    # Some tools store every file as private. Docker would keep that, and a challenge that does not run as root could not read them.
    paths = [os.path.join(folder, file) for folder, _, files in os.walk(root) for file in files]
    paths = [p for p in paths if not os.path.islink(p)]
    if not any(os.stat(p).st_mode & 0o004 for p in paths):
        for p in paths:
            mode = os.stat(p).st_mode & 0o777
            os.chmod(p, mode | 0o044 | (0o011 if mode & 0o100 else 0))
    for folder, _, files in os.walk(root):
        for file in files:
            path = os.path.join(folder, file)
            if os.path.islink(path):
                continue
            with open(path, "rb") as f:
                head = f.read(256)
            rel = os.path.relpath(path, root)
            if rel in needs_mode and head.startswith((b"#!", b"\x7fELF")):
                os.chmod(path, 0o755)
            if head.startswith(b"#!") and head.split(b"\n", 1)[0].endswith(b"\r") and os.path.getsize(path) < CHUNK:
                with open(path, "rb") as f:
                    data = f.read()
                with open(path, "wb") as f:
                    f.write(data.replace(b"\r\n", b"\n"))
                fixed.append(rel)
    if not fixed:
        return []
    return [issue("crlf_fixed", f"Hemos corregido los saltos de línea de Windows en {', '.join(sorted(fixed)[:5])}.",
                  "No tienes que hacer nada. Para evitarlo, guarda los scripts con saltos de línea «LF».")]


def extract(path, dest, max_bytes):
    """Unpack into `dest`. Returns (root folder of the challenge, warnings)."""
    os.makedirs(dest, exist_ok=True)
    out = _Unpacker(dest, max_bytes)
    try:
        with open(path, "rb") as f:
            magic = f.read(4)
        if magic[:2] == b"PK":
            needs_mode = _unzip(path, out)
        elif magic[:2] == b"\x1f\x8b":
            needs_mode = _untar(path, out)
        else:
            raise bad("Ese fichero no es un ZIP ni un .tar.gz.", "Comprime la carpeta de tu reto en formato ZIP y súbela otra vez.")
        out.finish()
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, OSError, NotImplementedError, RuntimeError, ValueError) as e:
        raise ApiError(422, "bad_archive", "No hemos podido abrir el comprimido: parece dañado.", "Vuelve a crear el ZIP y súbelo otra vez.", str(e))
    except Exception as e:
        if isinstance(e, ApiError):
            raise
        raise ApiError(422, "bad_archive", "No hemos podido abrir el comprimido: parece dañado.", "Vuelve a crear el ZIP y súbelo otra vez.", str(e))
    warnings = _repair(dest, needs_mode)
    entries = os.listdir(dest)
    if not entries:
        raise bad("El comprimido está vacío.", "Mete dentro los ficheros del reto y súbelo otra vez.")
    root = dest
    # A folder zipped from outside, sometimes twice ("reto/reto/Dockerfile").
    while len(entries) == 1 and os.path.isdir(os.path.join(root, entries[0])) and not os.path.islink(os.path.join(root, entries[0])):
        root = os.path.join(root, entries[0])
        entries = os.listdir(root)
    return root, warnings


def files(root):
    found = []
    for folder, _, names in os.walk(root):
        found += [os.path.relpath(os.path.join(folder, n), root) for n in names]
    return sorted(found)


def inside(root, relative):
    """Absolute path of `relative`, or None if it would leave `root`."""
    if not isinstance(relative, str) or "\0" in relative:
        return None
    base, path = os.path.realpath(root), os.path.realpath(os.path.join(root, relative))
    return path if path == base or path.startswith(base + os.sep) else None


def read_text(path, limit=256 * 1024):
    try:
        with open(path, "rb") as f:
            return f.read(limit).decode("utf-8-sig", "replace")
    except OSError:
        return ""


def discard(path):
    shutil.rmtree(path, ignore_errors=True)
