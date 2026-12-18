import difflib
import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
SPEC = importlib.util.spec_from_file_location("build_kit", ROOT / "kits/azure-repos/build_kit.py")
build_kit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build_kit)
TEMPLATE = (ROOT / "templates/azure-pipelines/apisec-scan.yml").read_text()


def _kit():
    return build_kit.kit_pipeline(TEMPLATE, "9.9.9rc1", "1.8.1")


def test_kit_installs_only_from_bundled_packages():
    variables = {v["name"]: v["value"] for v in yaml.safe_load(_kit())["variables"] if "name" in v}
    assert variables["PIP_NO_INDEX"] == "1"
    assert variables["PIP_FIND_LINKS"] == "./packages"
    assert variables["ORGSCAN_DEFAULT_SPEC"] == "apisec-orgscan==9.9.9rc1"
    assert variables["APISEC_CLI_VERSION"] == "1.8.1"
    assert "ORGSCAN_SPEC:-" not in _kit()


def test_kit_differs_from_the_template_only_in_header_and_install_pins():
    changed = [
        line[1:]
        for line in difflib.unified_diff(TEMPLATE.splitlines(), _kit().splitlines(), lineterm="", n=0)
        if line[:1] in "+-" and not line.startswith(("+++", "---"))
    ]
    allowed = ("#", "  - name:", "    value:", "  #")
    for line in changed:
        stripped = line.strip()
        assert line.startswith(allowed) or "ORGSCAN_DEFAULT_SPEC" in stripped or stripped == "", line


def test_kit_keeps_both_authentication_modes_with_pat_as_default():
    params = {p["name"]: p for p in yaml.safe_load(_kit())["parameters"]}
    assert params["adoAuth"]["default"] == "pat"
