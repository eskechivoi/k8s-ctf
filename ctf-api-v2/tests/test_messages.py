"""Real error texts, and what we tell people about them."""
import pytest

from app import diagnose
from app.explain import build_problem

SOLVE = "error: failed to solve: "


@pytest.mark.parametrize("error,log,code,word", [
    (SOLVE + 'failed to compute cache key: failed to calculate checksum of ref abc::def: "/app.py": not found', [], "copy_missing", "app.py"),
    (SOLVE + "pyton:3.12: failed to resolve source metadata for docker.io/library/pyton:3.12: pull access denied, repository does not exist or may require authorization", [], "base_image_missing", "pyton:3.12"),
    (SOLVE + "dockerfile parse error on line 3: unknown instruction: COPI (did you mean COPY?)", [], "dockerfile_syntax", "3"),
    (SOLVE + 'process "/bin/sh -c apt-get install -y foo" did not complete successfully: exit code: 100', ["E: Unable to locate package foo"], "apt_package", "foo"),
    (SOLVE + 'process "/bin/sh -c pip install flsk" did not complete successfully: exit code: 1', ["ERROR: No matching distribution found for flsk"], "pip_package", "flsk"),
    (SOLVE + 'process "/bin/sh -c pip install -r r.txt" did not complete successfully: exit code: 1', ["ERROR: Could not open requirements file: [Errno 2] No such file or directory: 'r.txt'"], "pip_file", "r.txt"),
    (SOLVE + 'process "/bin/sh -c gcc a.c" did not complete successfully: exit code: 127', ["/bin/sh: 1: gcc: not found"], "compiler_missing", "gcc"),
    (SOLVE + 'process "/bin/sh -c foo" did not complete successfully: exit code: 127', ["/bin/sh: 1: foo: not found"], "command_missing", "foo"),
    (SOLVE + 'process "/bin/sh -c npm ci" did not complete successfully: exit code: 1', ["npm error code EUSAGE", "npm error The `npm ci` command can only install with an existing package-lock.json"], "npm_lock", ""),
    (SOLVE + 'process "/bin/sh -c ./x.sh" did not complete successfully: exit code: 126', ["/bin/sh: 1: ./x.sh: Permission denied"], "permission", ""),
    (SOLVE + 'process "/bin/sh -c make" did not complete successfully: exit code: 2', ["main.c:3: error: expected ';'", "make: *** [all] Error 1"], "command_failed", "make"),
    ('error: listing workers for Build: failed to list workers: Unavailable: connection error: desc = "transport: dial tcp 1.2.3.4:1234: connect: connection refused"', [], "builder_down", ""),
    ("something new", [], "build_failed", ""),
])
def test_build_errors(error, log, code, word):
    problem = build_problem(error, log)
    assert problem["code"] == code and word in problem["message"] and problem["hint"] and "{1}" not in problem["message"]


def test_the_cause_travels_with_the_message():
    assert build_problem("exit", ["ok", "E: Unable to locate package foo", "bye"])["detail"] == "E: Unable to locate package foo"


@pytest.mark.parametrize("log,code,word", [
    (" * Running on http://127.0.0.1:5000", "only_localhost", "0.0.0.0"), ("Listening on port 3000", "port_closed", "3000"), ("", "port_closed", "0.0.0.0"),
    ("[INFO] Listening at: http://0.0.0.0:8001 (1)", "port_closed", "8001"), ("Uvicorn running on http://0.0.0.0:9000", "port_closed", "9000"),
])
def test_port(log, code, word):
    problem = diagnose.port_closed("web", 5000, log)
    assert problem["code"] == code and word in problem["hint"]


def test_crashes():
    assert "flask" in diagnose.crash("web", 1, "ModuleNotFoundError: No module named 'flask'")["hint"]
    assert diagnose.crash("web", 0, "")["code"] == "exits"
    assert "chmod" in diagnose.crash("web", 126, "")["hint"]


@pytest.mark.parametrize("message,text", [
    ('failed to pull: pull access denied, repository does not exist', "no existe"), ("429 toomanyrequests", "limitado"), ("dial tcp: i/o timeout", "No se puede descargar"),
])
def test_image_pull(message, text):
    assert text in diagnose.image_pull("web", "x", message)["message"]


def test_jails_that_need_the_whole_server():
    problem = diagnose.crash("web", 1, "error: unshare cgroup: operation not permitted (is the container not privileged?)")
    assert "ubuntu:24.04" in problem["hint"] and "socat" in problem["hint"]


def test_colours_do_not_reach_the_page():
    log = "\x1b[31m\x1b[1mWARNING: dev server\x1b[0m\r\n\x1b[33mPress CTRL+C to quit\x1b[0m\n\x1b]0;title\x07\x1b(Bok [31m]"
    assert diagnose.plain(log) == "WARNING: dev server\nPress CTRL+C to quit\nok [31m]"
