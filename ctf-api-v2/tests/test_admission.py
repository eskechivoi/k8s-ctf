"""The list of capabilities is written twice: what spec.py lets through has to be what the cluster admits."""
import json
import re
from pathlib import Path

import pytest

from app.spec import CAPABILITIES

POLICY = Path(__file__).resolve().parents[2] / "deploy/chart/templates/instances.yaml"


@pytest.mark.skipif(not POLICY.exists(), reason="only the folder of the orchestrator is here")
def test_the_cluster_admits_the_same_capabilities():
    written = re.search(r"\$capabilities := list (.+?) }}", POLICY.read_text())[1]
    assert set(json.loads(f"[{written.replace(' ', ',')}]")) == CAPABILITIES
