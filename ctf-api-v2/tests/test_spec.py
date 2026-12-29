import pytest

from app.compose import dotenv
from app.errors import ApiError
from app.interpolate import interpolate
from app.spec import clean_spec, mebibytes, millicores, service_name


def spec(**service):
    return {"services": [{"name": "web", "image": "nginx:1.27", "ports": [80], **service}], "expose": [{"service": "web", "port": 80, "protocol": "http"}]}


def test_minimal_spec_gets_defaults():
    clean = clean_spec(spec())
    assert clean == {
        "services": [{"name": "web", "image": "nginx:1.27", "command": None, "args": None, "env": {}, "ports": [80], "resources": {"cpu": "250m", "memory": "256Mi"},
                      "run_as_root": True, "read_only": False, "capabilities": [], "flag": {"env": "FLAG", "file": None}}],
        "expose": [{"service": "web", "port": 80, "protocol": "http", "label": "Web"}], "internet": False}
    assert clean_spec(clean) == clean


def test_a_missing_flag_can_be_deliberate():
    assert "flag" not in clean_spec(spec(flag=None))["services"][0]


def test_networks():
    assert clean_spec(spec(networks=["inner", "dmz", "dmz"]))["services"][0]["networks"] == ["dmz", "inner"]
    for common in ([], None, ["default"]):
        assert "networks" not in clean_spec(spec(networks=common))["services"][0]
    clean = clean_spec(spec(networks=["default", "dmz"]))
    assert clean["services"][0]["networks"] == ["default", "dmz"] and clean_spec(clean) == clean


def test_unknown_fields_disappear():
    assert "privileged" not in clean_spec(spec(privileged=True, hostPath="/"))["services"][0]


@pytest.mark.parametrize("service", [
    {"name": "Web"}, {"name": "a/../b"}, {"name": "arena-gate"}, {"image": "x y"}, {"image": "a\nb"}, {"image": None}, {"ports": [0]}, {"ports": [70000]}, {"ports": ["a"]},
    {"ports": [True]}, {"capabilities": ["SYS_ADMIN"]}, {"capabilities": ["ALL"]}, {"env": {"A B": "x"}}, {"env": ["x"]}, {"resources": {"cpu": "lots"}},
    {"resources": {"memory": "900Gi"}}, {"resources": {"cpu": "1m"}}, {"flag": {"file": "../x"}}, {"flag": {"file": "/proc/1/x"}}, {"flag": {"file": "/a/../etc/x"}}, {"flag": "x"},
    {"depends_on": ["nobody"]}, {"depends_on": ["web"]}, {"command": "sh"}, {"empty_dirs": ["relative"]}, {"aliases": ["a b"]}, {"networks": "dmz"}, {"networks": ["DMZ"]}, {"networks": [1]}, {"networks": [f"n{i}" for i in range(11)]}, "text",
])
def test_refused(service):
    raw = spec()
    raw["services"][0] = {**raw["services"][0], **service} if isinstance(service, dict) else service
    with pytest.raises(ApiError) as e:
        clean_spec(raw)
    assert e.value.status == 422 and e.value.message


@pytest.mark.parametrize("raw", [None, [], {}, {"services": []}, {**spec(), "expose": []}, {**spec(), "expose": [{"service": "x", "port": 1}]},
                                 {**spec(), "expose": [{"service": "web", "port": 80, "protocol": "sctp"}]}, {**spec(), "services": spec()["services"] * 2}])
def test_refused_as_a_whole(raw):
    with pytest.raises(ApiError):
        clean_spec(raw)


def test_labels_carry_no_markup():
    raw = spec()
    raw["expose"][0]["label"] = "<b>Hola</b>\n"
    assert clean_spec(raw)["expose"][0]["label"] == "bHola/b"


def test_units():
    assert (millicores("0.5"), millicores("250m"), millicores(1)) == (500, 250, 1000)
    assert (mebibytes("1g"), mebibytes("256Mi"), mebibytes("512M"), mebibytes(268435456)) == (1024, 256, 512, 256)
    assert (service_name("my_db"), service_name("1st"), service_name("ñ")) == ("my-db", "s-1st", "servicio")


def test_interpolation():
    values, missing = {"A": "1", "E": ""}, set()
    assert interpolate("$A ${A} ${E:-x} ${E-x} ${N:-$A} ${A:+y} $$A \\$A $N", values, missing) == "1 1 x  1 y $A $A "
    assert missing == {"N"}


def test_dotenv():
    assert dotenv("A=1 # note\nB='$A #x'\nC=\"$A\"\n#D=1\nexport E = 5\nbad") == {"A": "1", "B": "$A #x", "C": "1", "E": "5"}


def test_a_udp_port_is_never_tried_over_tcp():
    """The studio only changes the type of a port that the analysis took for TCP."""
    raw = spec(ports=[9000, 80])
    raw["expose"] = [{"service": "web", "port": 9000, "protocol": "udp"}]
    clean = clean_spec(raw)
    assert clean["services"][0]["ports"] == [80] and clean["expose"] == [{"service": "web", "port": 9000, "protocol": "udp", "label": "Conexión"}]
    raw["expose"].append({"service": "web", "port": 9000, "protocol": "tcp"})
    clean = clean_spec(raw)
    assert clean["services"][0]["ports"] == [9000, 80] and [e["protocol"] for e in clean["expose"]] == ["udp", "tcp"]
