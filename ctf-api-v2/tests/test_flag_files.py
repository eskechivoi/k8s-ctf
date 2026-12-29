"""Which file of the container the platform replaces with the real flag."""
import pytest

from .helpers import codes

RUN = "\nEXPOSE 5000\nCMD python app.py"
APP = {"app.py": "open('flag.txt')", "flag.txt": "CTF{x}\n"}


def flag(result, name="web"):
    return next(s for s in result["spec"]["services"] if s["name"] == name).get("flag")


@pytest.mark.parametrize("dockerfile,files,expected", [
    ("FROM python\nWORKDIR /app\nCOPY . .", APP, "/app/flag.txt"),
    ("FROM python\nWORKDIR /app\nCOPY ./ /srv/", APP, "/srv/flag.txt"),
    ("FROM python\nCOPY src /opt\nWORKDIR /opt", {"src/app.py": "", "src/data/flag": "x"}, "/opt/data/flag"),
    ("FROM python\nWORKDIR /a\nCOPY flag.txt .\nWORKDIR /b", APP, "/a/flag.txt"),
    ("FROM python\nWORKDIR /app\nCOPY *.txt ./", APP, "/app/flag.txt"),
    ("FROM python\nCOPY src/* /app/", {"src/data/flag.txt": "x"}, "/app/flag.txt"),
    ("FROM python AS build\nWORKDIR /src\nCOPY . .\nFROM python\nCOPY --from=build /src /app", APP, "/app/flag.txt"),
    ("FROM python AS build\nWORKDIR /src\nCOPY . .\nFROM python\nCOPY --from=0 /src/flag.txt /", APP, "/flag.txt"),
    ("FROM python AS base\nWORKDIR /src\nCOPY . .\nFROM base\nRUN true", APP, "/src/flag.txt"),
    ("FROM python\nWORKDIR /app\nCOPY . .\nRUN mv flag.txt /root", APP, "/root/flag.txt"),
    ("FROM python\nWORKDIR /app\nCOPY . .\nRUN mv flag.txt / && chmod 444 /flag.txt", APP, "/flag.txt"),
    ("FROM python\nWORKDIR /app\nRUN echo 'CTF{x}' > flag.txt", {"a": ""}, "/app/flag.txt"),
    ("FROM python\nCOPY <<EOF /home/flag\nx\nEOF", {"a": ""}, "/home/flag"),
    # Nothing that we can put in its place
    ("FROM python\nWORKDIR /app\nCOPY . .\nRUN mv flag.txt /root/secret", APP, None),
    ("FROM python\nCOPY . /app\nRUN rm /app/flag.txt", APP, None),
    ("FROM python\nWORKDIR /app\nCOPY . .\nRUN mv flag.txt /flag-$(md5sum flag.txt | cut -c1-8)", APP, None),
    ("FROM python\nWORKDIR /app\nCOPY . .", {**APP, ".dockerignore": "*.txt\n"}, None),
    ("FROM python\nWORKDIR /app\nCOPY . .", {**APP, ".dockerignore": "*\n!flag.txt\n!app.py\n"}, "/app/flag.txt"),
    ("FROM python\nWORKDIR /app\nCOPY . .", {"flag.png": "\x89PNG\0", "flag_checker.py": "", "docs/flags.md": ""}, None),
])
def test_where_it_lands(study, dockerfile, files, expected):
    result = study({"Dockerfile": dockerfile + RUN, **files})
    assert flag(result)["file"] == expected
    assert ("flag_replaced" in codes(result["warnings"])) == bool(expected)
    assert result["problems"] == []


def test_the_upload_and_the_container_are_told_apart(study):
    result = study({"reto/Dockerfile": f"FROM python\nWORKDIR /app\nCOPY . .{RUN}", "reto/sub/flag.txt": "x"})
    assert result["flag_files"] == [{"service": "web", "file": "/app/sub/flag.txt", "path": "sub/flag.txt"}]


def test_several_flag_files_are_explained(study):
    result = study({"Dockerfile": f"FROM python\nCOPY . /app{RUN}", "flag1.txt": "a", "flag.txt": "b"})
    assert flag(result)["file"] == "/app/flag.txt"
    text = next(w["message"] for w in result["warnings"] if w["code"] == "flag_files")
    assert "/app/flag1.txt" in text


def test_a_copy_of_the_same_file_is_not_another_flag(study):
    result = study({"Dockerfile": f"FROM python\nWORKDIR /app\nCOPY . .\nRUN cp flag.txt /flag.txt{RUN}", "flag.txt": "b"})
    assert flag(result)["file"] == "/flag.txt" and "flag_files" not in codes(result["warnings"])


def test_mounted_by_compose(study):
    compose = "services:\n  web:\n    image: nginx\n    ports: ['80:80']\n    volumes: ['./flag.txt:/srv/flag.txt', './html:/usr/share/nginx/html']\n"
    result = study({"docker-compose.yml": compose, "flag.txt": "x", "html/index.html": ""})
    assert flag(result)["file"] == "/srv/flag.txt"


def test_ignored_folder(study):
    assert "copy_ignored" in codes(study({"Dockerfile": f"FROM x\nCOPY web /w{RUN}", "web/a": "", ".dockerignore": "web"})["problems"])
    assert study({"Dockerfile": f"FROM x\nCOPY web /w{RUN}", "web/a": "", "web/b": "", ".dockerignore": "**\n!web/a"})["problems"] == []


def test_jails_are_explained_before_building(study):
    result = study({"Dockerfile": "FROM pwn.red/jail\nCOPY --from=ubuntu:24.04 / /srv\nCOPY chall /srv/app/run\nEXPOSE 5000", "chall": ""})
    assert codes(result["problems"]) == ["jail_base"] and "socat" in result["problems"][0]["hint"]
    assert result["spec"]["expose"][0]["protocol"] == "tcp"
    assert "jail" in codes(study({"Dockerfile": "FROM ubuntu\nEXPOSE 1337\nCMD nsjail -Ml --port 1337 -- /chall"})["warnings"])


def test_a_name_made_up_while_building_is_told(study):
    result = study({"Dockerfile": f"FROM python\nWORKDIR /app\nCOPY . .\nRUN mv flag.txt /flag-$(md5sum flag.txt | cut -c1-8).txt{RUN}", "flag.txt": "b"})
    assert result["flag_files"] == [{"service": "web", "file": None, "path": "flag.txt"}]
