import io
import os
import stat
import tarfile
import zipfile
from pathlib import Path

EXAMPLES = Path(os.environ.get("EXAMPLES", Path(__file__).resolve().parents[1] / "examples"))


def make_zip(files, links=(), executable=()):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, text in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFREG | (0o755 if name in executable else 0o644)) << 16
            z.writestr(info, text)
        for name, target in links:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, target)
    return out.getvalue()


def make_tar(members):
    """members: [(TarInfo options, bytes or None)]"""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as t:
        for options, data in members:
            info = tarfile.TarInfo(options.pop("name"))
            for key, value in options.items():
                setattr(info, key, value)
            info.size = len(data or b"")
            t.addfile(info, io.BytesIO(data) if data is not None else None)
    return out.getvalue()


def zip_folder(folder):
    folder = Path(folder)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                z.write(path, path.relative_to(folder.parent))
    return out.getvalue()


def codes(issues):
    return [i["code"] for i in issues]
