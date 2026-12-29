import io
import os
import stat
import tarfile
import zipfile

import pytest

from app.errors import ApiError

from .helpers import codes, make_tar, make_zip


def names(root):
    return sorted(os.listdir(root))


@pytest.mark.parametrize("name", ["../evil", "a/../../evil", "/etc/passwd", "C:/evil", "..\\evil", "a" * 500])
def test_names_that_escape_are_refused(unpack, tmp_path, name):
    with pytest.raises(ApiError):
        unpack(make_zip({name: "x", "ok": "x"}))
    assert not (tmp_path / "evil").exists()


@pytest.mark.parametrize("target", ["/etc/passwd", "../../secret", ".."])
def test_links_that_leave_are_refused(unpack, target):
    with pytest.raises(ApiError, match="fuera"):
        unpack(make_zip({"Dockerfile": "FROM x"}, links=[("link", target)]))


def test_chained_links_that_leave_are_refused(unpack):
    with pytest.raises(ApiError):
        unpack(make_zip({"a/b/f": "x"}, links=[("a/b/up", ".."), ("a/b/out", "up/../../..")]))


def test_a_file_never_goes_through_a_link(unpack, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(ApiError):
        unpack(make_zip({"dir/file": "x"}, links=[("dir", str(outside)), ("other", str(outside))]))
    assert not list(outside.iterdir())


def test_links_inside_are_kept(unpack):
    root, _ = unpack(make_zip({"a.txt": "hola", "b/c": "x"}, links=[("b/link", "../a.txt")]))
    assert open(os.path.join(root, "b/link")).read() == "hola"


def test_special_files_and_hard_links(unpack):
    with pytest.raises(ApiError, match="normal"):
        unpack(make_tar([({"name": "null", "type": tarfile.CHRTYPE, "devmajor": 1, "devminor": 3}, None)]))
    with pytest.raises(ApiError):
        unpack(make_tar([({"name": "x", "type": tarfile.LNKTYPE, "linkname": "../../etc/passwd"}, None)]))


def test_a_hard_link_does_not_follow_symbolic_links_outside(unpack):
    with pytest.raises(ApiError):
        unpack(make_tar([({"name": "s", "type": tarfile.SYMTYPE, "linkname": "/etc/passwd"}, None), ({"name": "h", "type": tarfile.LNKTYPE, "linkname": "s"}, None)]))


def test_limits(unpack):
    with pytest.raises(ApiError) as e:
        unpack(make_zip({"zeros": b"\0" * 3000}), max_bytes=2000)
    assert e.value.code == "too_big"


def test_too_many_files(unpack):
    with pytest.raises(ApiError) as e:
        unpack(make_zip({f"f{i}": "" for i in range(5001)}))
    assert e.value.code == "too_many_files"


def test_lying_size_does_not_help(unpack):
    data = bytearray(make_zip({"zeros": b"\0" * 5000}))
    where = data.rfind(b"PK\x01\x02") + 24
    data[where:where + 4] = (10).to_bytes(4, "little")
    with pytest.raises(ApiError):
        unpack(bytes(data), max_bytes=2000)


@pytest.mark.parametrize("data", [b"", b"hola", b"PK\x03\x04garbage", b"\x1f\x8bgarbage", b"Rar!\x1a\x07"])
def test_not_an_archive(unpack, data):
    with pytest.raises(ApiError) as e:
        unpack(data)
    assert e.value.status == 422 and e.value.hint


def test_password(unpack):
    data = bytearray(make_zip({"a": "x"}))
    for magic, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        data[data.find(magic) + offset] |= 1
    with pytest.raises(ApiError, match="contraseña"):
        unpack(bytes(data))


def test_empty(unpack):
    with pytest.raises(ApiError, match="vacío"):
        unpack(make_zip({}))


def test_wrapping_folders_and_mac_junk_disappear(unpack):
    root, _ = unpack(make_zip({"reto/reto/Dockerfile": "FROM x", "__MACOSX/reto/._Dockerfile": "x", "reto/.DS_Store": "x"}))
    assert names(root) == ["Dockerfile"]


def test_file_and_folder_with_the_same_name(unpack):
    with pytest.raises(ApiError):
        unpack(make_zip({"a": "x", "a/b": "x"}))


def test_windows_zip_is_repaired(unpack):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        info = zipfile.ZipInfo("reto\\start.sh")
        info.create_system, info.external_attr = 0, 0x20
        z.writestr(info, "#!/bin/sh\r\necho hola\r\n")
        z.writestr("reto\\Dockerfile", "FROM x")
    root, warnings = unpack(out.getvalue())
    path = os.path.join(root, "start.sh")
    assert open(path, "rb").read() == b"#!/bin/sh\necho hola\n"
    assert os.stat(path).st_mode & stat.S_IXUSR
    assert codes(warnings) == ["crlf_fixed"]


def test_setuid_bits_are_dropped_and_executable_kept(unpack):
    root, _ = unpack(make_tar([({"name": "run", "mode": 0o4755}, b"x"), ({"name": "b", "mode": 0o644}, b"x")]))
    assert stat.S_IMODE(os.stat(os.path.join(root, "run")).st_mode) == 0o755
