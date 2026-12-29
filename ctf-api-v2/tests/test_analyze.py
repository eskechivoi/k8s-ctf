"""What the platform understands, and says, about what people upload."""
import shutil

import pytest

from .helpers import EXAMPLES, codes, zip_folder

FLASK = "from flask import Flask\napp = Flask(__name__)\napp.run(host='0.0.0.0', port=5000)\n"


def endpoint(result):
    return [(e["service"], e["port"], e["protocol"]) for e in result["spec"]["expose"]]


def service(result, name="web"):
    return next(s for s in result["spec"]["services"] if s["name"] == name)


# -- the examples of the repository

@pytest.mark.parametrize("name,kind,expected", [
    ("web-redirect", "dockerfile", [("web", 8000, "http")]), ("web-php", "dockerfile", [("web", 80, "http")]),
    ("web-database", "compose", [("web", 8000, "http")]), ("pwn-tcp", "dockerfile", [("web", 1337, "tcp")]),
])
def test_examples(study, name, kind, expected):
    result = study(zip_folder(EXAMPLES / name))
    assert (result["kind"], endpoint(result), result["problems"]) == (kind, expected, [])
    assert result["name"] and result["challenge"]["flags"]


def test_static_example(study):
    result = study(zip_folder(EXAMPLES / "crypto-static"))
    assert (result["kind"], result["spec"], result["problems"]) == ("static", None, [])


def test_broken_examples(study, tmp_path):
    found = {}
    for folder in sorted((EXAMPLES / "broken").iterdir()):
        if folder.is_dir():
            result = study(zip_folder(folder))
            found[folder.name[0]] = (codes(result["problems"]), codes(result["warnings"]))
            shutil.rmtree(tmp_path / "out")
    assert found["1"] == ([], ["port_guessed"])
    assert found["2"][0] == ["dockerfile_syntax"]
    assert found["3"] == ([], ["loopback_bind"])
    assert set(found["4"][0]) == {"privileged", "docker_socket"}
    assert found["5"][0] == []
    assert found["6"] == ([], ["nothing_to_deploy"])


# -- Dockerfile

@pytest.mark.parametrize("dockerfile,files,expected", [
    ("FROM python:3.12\nEXPOSE 5000\nCMD python app.py", {"app.py": FLASK}, ("5000", "http")),
    ("FROM nginx:1.27\nCOPY . /usr/share/nginx/html", {"index.html": "x"}, ("80", "http")),
    ("FROM python:3.12\nCMD [\"python\",\"app.py\"]", {"app.py": FLASK}, ("5000", "http")),
    ("FROM ubuntu:24.04\nEXPOSE 1337\nCMD socat TCP-LISTEN:1337,fork EXEC:./chall", {}, ("1337", "tcp")),
    ("FROM ubuntu:24.04\nEXPOSE 9999\nCMD xinetd -dontfork", {"ctf.xinetd": "port = 9999"}, ("9999", "tcp")),
    ("FROM ubuntu:24.04\nCMD ynetd -p 1024 ./chall", {}, ("1024", "tcp")),
    ("FROM ubuntu:24.04\nCMD ncat -lvkp 4444 -e ./chall", {}, ("4444", "tcp")),
    ("FROM python:3.12\nEXPOSE 1337\nCMD gunicorn -b 0.0.0.0:1337 app:app", {}, ("1337", "http")),
    ("FROM python:3.12\nEXPOSE 31337\nCMD python server.py", {"server.py": "import socketserver"}, ("31337", "tcp")),
    ("FROM node:22 AS build\nEXPOSE 9000\nFROM node:22\nARG P=3000\nEXPOSE $P/tcp\nCMD node s.js", {"s.js": ""}, ("3000", "http")),
    ("FROM debian:12\nRUN apt-get install -y openssh-server\nEXPOSE 22\nCMD /usr/sbin/sshd -D", {}, ("22", "tcp")),
])
def test_port_and_protocol(study, dockerfile, files, expected):
    result = study({"Dockerfile": dockerfile, **files})
    assert result["problems"] == []
    assert [(str(p), k) for _, p, k in endpoint(result)] == [expected]


def test_unknown_port_asks(study):
    result = study({"Dockerfile": "FROM debian:12\nCMD ./server"})
    assert codes(result["problems"]) == ["port_unknown"]
    assert "EXPOSE" in result["problems"][0]["hint"]
    assert result["spec"]["services"] and result["spec"]["expose"] == []


@pytest.mark.parametrize("dockerfile,files,code", [
    ("FROM x\nCOPY App.py /app.py\nEXPOSE 80", {"app.py": ""}, "copy_missing"),
    ("FROM x\nCOPY secret.txt /\nEXPOSE 80", {"secret.txt": "", ".dockerignore": "secret.txt"}, "copy_ignored"),
    ("", {}, "dockerfile_empty"),
    ("RUN x", {}, "dockerfile_empty"),
    ("FROM x\nEXPSE 80", {}, "dockerfile_syntax"),
    ("# syntax=evil/frontend\nFROM x\nEXPOSE 80", {}, "syntax_forbidden"),
    ("FROM registry:5000/arena/other-web\nEXPOSE 80", {}, "registry_forbidden"),
    ("ARG R=registry:5000\nFROM $R/arena/other\nEXPOSE 80", {}, "registry_forbidden"),
])
def test_dockerfile_problems(study, dockerfile, files, code):
    result = study({"Dockerfile": dockerfile, "x/keep": "", **files})
    assert code in codes(result["problems"])
    assert all(p["message"] and p["hint"] for p in result["problems"])


def test_copy_that_differs_in_case_says_so(study):
    result = study({"Dockerfile": "FROM x\nCOPY App.py /\nEXPOSE 80", "app.py": ""})
    assert "«app.py»" in result["problems"][0]["hint"]


def test_heredoc_and_continuations(study):
    result = study({"Dockerfile": "FROM python:3.12\nRUN <<EOF\nCOPI x\nEOF\nRUN a && \\\n  # note\n  b\nCOPY <<EOF /x.conf\nlisten 1\nEOF\nEXPOSE 8000", "a": ""})
    assert result["problems"] == [] and [e[1] for e in endpoint(result)] == [8000]


def test_flag_file_is_replaced_and_keeps_its_mode(study):
    result = study({"Dockerfile": "FROM ubuntu\nWORKDIR /home/ctf\nCOPY flag.txt .\nRUN chmod 400 flag.txt\nCMD socat TCP-LISTEN:1337 EXEC:./x\nEXPOSE 1337", "flag.txt": "X{y}"})
    assert service(result)["flag"] == {"env": "FLAG", "file": "/home/ctf/flag.txt", "mode": "0400"}
    assert "flag_replaced" in codes(result["warnings"])


def test_setuid_programs_get_what_they_need(study):
    result = study({"Dockerfile": "FROM ubuntu\nRUN chmod u+s /readflag\nEXPOSE 1337", "a": ""})
    assert service(result)["capabilities"] == ["SETUID"]


def test_nested_and_ambiguous_folders(study):
    assert "nested_folder" in codes(study({"README.md": "", "src/Dockerfile": "FROM nginx"})["warnings"])


def test_several_dockerfiles_without_compose(study):
    assert codes(study({"a/Dockerfile": "FROM x", "b/Dockerfile": "FROM x"})["problems"]) == ["many_dockerfiles"]


def test_dockerfile_txt(study):
    assert codes(study({"Dockerfile.txt": "FROM x", "a": ""})["warnings"]) == ["dockerfile_name"]


# -- compose

def test_compose_forms(study):
    result = study({
        "docker-compose.yml": """
x-common: &common
  restart: always
services:
  web_app:
    <<: *common
    build: {context: ./web, dockerfile: prod.Dockerfile, args: {VERSION: "3.12"}, target: final}
    ports:
      - target: 8000
        published: 80
        protocol: tcp
    env_file: vars.env
    environment:
      - DB_HOST=my_db
      - EMPTY
      - PRICE=$$5
      - NAME=${NAME:-ana}
      - GAME_FLAG=SUGUS{de_prueba}
    depends_on: {my_db: {condition: service_healthy}}
    command: gunicorn -b "0.0.0.0:8000" app:app
    tmpfs: /tmp
    deploy: {resources: {limits: {cpus: "0.5", memory: 128M}}}
    healthcheck: {test: [CMD, "true"]}
  my_db:
    image: mariadb:11
    volumes: [data:/var/lib/mysql, "./init.sql:/docker-entrypoint-initdb.d/init.sql:ro"]
    ports: ["127.0.0.1:3306:3306"]
volumes: {data: {}}
""",
        "vars.env": "A='1'\nexport B=\"x $A\" \n# note\n", "init.sql": "", "web/prod.Dockerfile": "FROM python:3.12 AS final\n",
    })
    assert result["problems"] == []
    web, db = service(result, "web-app"), service(result, "my-db")
    assert web["env"] == {"A": "1", "B": "x 1", "DB_HOST": "my_db", "EMPTY": "", "PRICE": "$5", "NAME": "ana"}
    assert web["flag"] == {"env": "GAME_FLAG", "file": None}
    assert web["args"] == ["gunicorn", "-b", "0.0.0.0:8000", "app:app"] and web["command"] is None
    assert web["resources"] == {"cpu": "500m", "memory": "128Mi"} and web["depends_on"] == ["my-db"]
    assert db["aliases"] == ["my_db"] and db["resources"]["memory"] == "512Mi"
    assert endpoint(result) == [("web-app", 8000, "http")]
    assert "port_internal" in codes(result["warnings"])


def test_udp_in_compose(study):
    result = study({"docker-compose.yml": "services:\n  game:\n    image: x/quake\n    ports: ['9000:9000/udp', '53:53', '53:53/udp']\n    expose: ['7000/udp']\n"})
    assert endpoint(result) == [("game", 9000, "udp"), ("game", 53, "http"), ("game", 53, "udp")] and result["problems"] == []
    assert service(result, "game")["ports"] == [53]
    long = study({"docker-compose.yml": "services:\n  game:\n    image: x/quake\n    ports: [{target: 27960, published: 27960, protocol: udp}]\n"})
    assert endpoint(long) == [("game", 27960, "udp")] and service(long, "game")["ports"] == []


@pytest.mark.parametrize("text,expected", [
    ("EXPOSE 9000/udp", [("web", 9000, "udp")]), ("EXPOSE 8080 9000/udp", [("web", 8080, "http"), ("web", 9000, "udp")]),
    ("EXPOSE 53/tcp 53/UDP", [("web", 53, "http"), ("web", 53, "udp")]),
])
def test_udp_in_a_dockerfile(study, text, expected):
    result = study({"Dockerfile": f"FROM python:3.13\nCOPY s.py /\n{text}\nCMD python s.py", "s.py": "s.bind(('0.0.0.0', 9000))"})
    assert endpoint(result) == expected and "port_guessed" not in codes(result["warnings"])


def test_ports_are_not_read_in_base_sixty(study):
    result = study({"compose.yml": "services:\n  ssh:\n    image: x/sshd\n    ports:\n      - 22:22\n"})
    assert endpoint(result) == [("ssh", 22, "tcp")]


@pytest.mark.parametrize("text,code", [
    ("privileged: true", "privileged"), ("network_mode: host", "network_mode_host"), ("pid: host", "pid_host"),
    ("volumes: ['/var/run/docker.sock:/var/run/docker.sock']", "docker_socket"), ("volumes: ['/etc:/host']", "host_mount"),
    ("volumes: ['../other:/x']", "host_mount"), ("cap_add: [SYS_ADMIN]", "capability_forbidden"), ("devices: ['/dev/kvm']", "devices"),
    ("security_opt: ['seccomp:unconfined']", "security_opt"), ("network_mode: 'service:db'", "shared_namespace"),
    ("extends: {file: a.yml, service: b}", "extends_unsupported"), ("ports: ['abc']", "port_invalid"),
    ("env_file: nope.env", "env_file_missing"),
])
def test_compose_problems(study, text, code):
    result = study({"docker-compose.yml": f"services:\n  web:\n    image: nginx\n    {text}\n"})
    assert code in codes(result["problems"])
    assert all(p["message"] and p["hint"] for p in result["problems"])


@pytest.mark.parametrize("text,code", [
    ("services:\n  web:\n   image: [", "compose_invalid"), ("version: '3'", "compose_empty"), ("- a", "compose_empty"),
    ("services: {web: {}}", "image_missing"), ("services: {web: {build: ./nope}}", "context_missing"), ("services: {web: {build: ../..}}", "context_missing"),
    ("services: {web: {build: .}}", "dockerfile_missing"), ("services: {web: {build: 'https://x/y.git'}}", "remote_context"),
])
def test_compose_that_makes_no_sense(study, text, code):
    assert code in codes(study({"docker-compose.yml": text})["problems"])


def test_billion_laughs(study):
    lines = ["a0: &a0 [x,x,x,x,x,x,x,x,x]"] + [f"a{i}: &a{i} [{','.join([f'*a{i - 1}'] * 9)}]" for i in range(1, 10)]
    assert codes(study({"docker-compose.yml": "\n".join(lines)})["problems"]) == ["compose_invalid"]


def test_shared_volume_is_explained(study):
    result = study({"docker-compose.yml": "services:\n  a: {image: nginx, volumes: ['d:/x']}\n  b: {image: redis, volumes: ['d:/y']}\nvolumes: {d: }"})
    assert codes(result["problems"]) == ["volume_shared"]


PIVOT = """services:
  web: {image: nginx, ports: ["80:80"], networks: [front]}
  app: {image: python, expose: [8000], networks: {front: {aliases: [api]}, back_end: null}}
  db: {image: postgres, networks: [back_end]}
  log: {image: redis}
networks: {front: , back_end: {internal: true}}
"""


def test_separate_networks_stay_separate(study):
    result = study({"docker-compose.yml": PIVOT})
    assert {s["name"]: s.get("networks") for s in result["spec"]["services"]} == {"web": ["front"], "app": ["back-end", "front"], "db": ["back-end"], "log": None}
    assert result["problems"] == [] and not [c for c in codes(result["warnings"]) if "network" in c]
    assert "api" in result["spec"]["services"][1]["aliases"]


@pytest.mark.parametrize("nets", ["", "networks: [one]", "networks: {one: {}, two: {}}", "networks: [default]"])
def test_networks_that_separate_nobody_are_not_mentioned(study, nets):
    result = study({"docker-compose.yml": f"services:\n  web:\n    image: nginx\n    {nets}\n  db:\n    image: redis\n    {nets}\n"})
    assert all("networks" not in s for s in result["spec"]["services"])


def test_networks_with_names_that_look_alike(study):
    result = study({"docker-compose.yml": "services:\n  a: {image: nginx, networks: [my_net]}\n  b: {image: redis, networks: [my-net]}\n  c: {image: redis, networks: [Default]}\n  d: {image: redis}\n"})
    nets = {s["name"]: tuple(s.get("networks", ["default"])) for s in result["spec"]["services"]}
    assert len(set(nets.values())) == 4 and nets["d"] == ("default",)


# -- challenge.yml

def test_challenge_yml(study):
    result = study({"challenge.yml": "name: Reto\ncategory: Web\nvalue: 100\nflags:\n  - X{a}\nimage: ./src\nfiles: [dist/a.zip, nope.txt]\nunknown: 1",
                    "src/Dockerfile": "FROM nginx", "dist/a.zip": ""})
    assert (result["name"], result["kind"]) == ("Reto", "dockerfile")
    assert "unknown" not in result["challenge"] and codes(result["warnings"]) == ["file_missing"]


def test_only_an_image(study):
    result = study({"challenge.yml": "name: Reto\nimage: nginx:1.27\n", "a": ""})
    assert (result["kind"], endpoint(result)) == ("image", [("web", 80, "http")])
    assert service(result)["image"] == "nginx:1.27"


def test_broken_challenge_yml_does_not_stop_the_rest(study):
    result = study({"challenge.yml": "name: a: b", "Dockerfile": "FROM nginx"})
    assert codes(result["warnings"]) == ["challenge_invalid"] and result["problems"] == []


def test_node_port_from_the_environment(study):
    server = 'const app = require("express")();\napp.listen(process.env.PORT || 3000);\n'
    files = {"package.json": '{"scripts":{"start":"node server.js"}}', "server.js": server}
    plain = study({"Dockerfile": 'FROM node:22\nCOPY . .\nCMD ["npm","start"]\n', **files})
    assert [e["port"] for e in plain["spec"]["expose"]] == [3000]
    fixed = study({"Dockerfile": 'FROM node:22\nENV PORT=4000\nCOPY . .\nCMD ["npm","start"]\n', **files})
    assert [e["port"] for e in fixed["spec"]["expose"]] == [4000]


def test_flag_goes_to_the_code_behind_a_proxy(study):
    result = study({"docker-compose.yml": 'services:\n  proxy:\n    image: nginx:alpine\n    ports: ["80:80"]\n  app:\n    build: ./app\n',
                    "app/Dockerfile": "FROM python:3.13-slim\nCOPY app.py .\nEXPOSE 5000\nCMD python app.py\n", "app/app.py": "import flask\n"})
    assert {s["name"]: bool(s.get("flag")) for s in result["spec"]["services"]} == {"proxy": False, "app": True}


def test_flag_with_braces_as_default_value(study):
    result = study({"docker-compose.yml": 'services:\n  app:\n    image: nginx\n    ports: ["80:80"]\n    environment:\n      FLAG: ${FLAG:-SUGUS{fake_flag}}\n'})
    assert result["spec"]["services"][0]["env"] == {} and result["spec"]["services"][0]["flag"]["env"] == "FLAG"


@pytest.mark.parametrize("line,allowed", [
    ("ttyd -p 7681 -W login -f player", True), ("exec su - ctf -c ./run", True), ("su ctf -c ./run", True), ("/usr/bin/sudo -u ctf ./run", True),
    ("curl http://web/login", False), ("python app.py # login page", False), ("echo result", False),
])
def test_programs_that_change_user(study, line, allowed):
    result = study({"Dockerfile": 'FROM debian\nCOPY start.sh /\nEXPOSE 7681\nCMD ["/start.sh"]\n', "start.sh": f"#!/bin/bash\n{line}\n"})
    assert ("SETUID" in service(result)["capabilities"]) is allowed
