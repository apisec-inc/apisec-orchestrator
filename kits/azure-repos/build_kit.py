"""Build the self-contained Azure Repos kit: the pipeline plus every package it installs.

    python kits/azure-repos/build_kit.py --orgscan-version 1.2.0rc2 --cli-version 1.8.1

Writes dist/azure-repos-kit/ (README.md, apisec-scan.yml, LICENSE, packages/, SHA256SUMS) and
dist/azure-repos-kit.zip. The pipeline is templates/azure-pipelines/apisec-scan.yml with an
offline block added: installs come only from packages/, with both versions pinned.

Wheels are resolved per Python version with a real interpreter of that version (uv-managed),
so environment markers are evaluated correctly (libcst needs pyyaml-ft only on 3.13). An
extra pass for 3.14.1 picks up packages that exclude that exact release (networkx).
Needs: uv, network access to PyPI.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
TEMPLATE = ROOT / "templates/azure-pipelines/apisec-scan.yml"
PYTHONS = ["3.11", "3.12", "3.13", "3.14"]
# pip treats --platform literally: list every manylinux tag up to glibc 2.28.
PLATFORMS = [
    "manylinux_2_28_x86_64",
    "manylinux_2_17_x86_64",
    "manylinux2014_x86_64",
    "manylinux_2_5_x86_64",
    "manylinux1_x86_64",
]

HEADER_OLD = """# Commit this file to a repository in your Azure DevOps project (for example
# "apisec-orgscan") and create a pipeline from it."""
HEADER_NEW = """# Self-contained kit. Commit this file, together with the packages/ folder
# next to it, to a repository in your Azure DevOps project (for example
# "apisec-orgscan") and create a pipeline from it. Everything installs from
# packages/; nothing is downloaded from a package index at install time."""
# Template-only knobs that the kit pins instead.
DROP_HEADER_LINES = ("#   APISEC_CLI_VERSION", "#   APISEC_LLM_ENRICHMENT", "#   ORGSCAN_SPEC")


def kit_pipeline(template: str, orgscan_version: str, cli_version: str) -> str:
    """The template with installs pinned to the bundled packages."""
    if HEADER_OLD not in template:
        raise SystemExit("template header changed; update HEADER_OLD")
    text = template.replace(
        "# APIsec Surface org scan for Azure Repos.", "# APIsec Surface org scan for Azure Repos (kit)."
    )
    text = text.replace(HEADER_OLD, HEADER_NEW)
    text = "".join(line for line in text.splitlines(keepends=True) if not line.startswith(DROP_HEADER_LINES))
    spec_old = "  - name: ORGSCAN_DEFAULT_SPEC\n    value: 'apisec-orgscan>=1.2,<2'\n"
    if spec_old not in text:
        raise SystemExit("ORGSCAN_DEFAULT_SPEC changed; update build_kit.py")
    text = text.replace(
        spec_old,
        "  # Install only from the packages/ folder of this repository. Each install\n"
        "  # step runs from the repository root, so the relative path resolves there.\n"
        f"  - name: ORGSCAN_DEFAULT_SPEC\n    value: 'apisec-orgscan=={orgscan_version}'\n"
        f"  - name: APISEC_CLI_VERSION\n    value: '{cli_version}'\n"
        "  - name: PIP_NO_INDEX\n    value: '1'\n"
        "  - name: PIP_FIND_LINKS\n    value: './packages'\n"
        "  - name: PIP_DISABLE_PIP_VERSION_CHECK\n    value: '1'\n",
    )
    count = text.count('"${ORGSCAN_SPEC:-$ORGSCAN_DEFAULT_SPEC}"')
    if count != 3:
        raise SystemExit(f"expected 3 install specs, found {count}")
    return text.replace('"${ORGSCAN_SPEC:-$ORGSCAN_DEFAULT_SPEC}"', '"$ORGSCAN_DEFAULT_SPEC"')


def run(*cmd: str | Path) -> None:
    subprocess.run([str(c) for c in cmd], check=True)


def build_orgscan_wheel(version: str, dest: Path, work: Path) -> None:
    src = work / "src"
    shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(".git", ".venv", "dist", "build", "*.egg-info"))
    init = src / "src/apisec_orgscan/__init__.py"
    init.write_text(
        "".join(
            f'__version__ = "{version}"\n' if line.startswith("__version__") else line
            for line in init.read_text().splitlines(keepends=True)
        )
    )
    run(sys.executable, "-m", "pip", "wheel", "--quiet", "--no-deps", "-w", dest, src)


def download_wheels(cli_version: str, orgscan_wheel_dir: Path, dest: Path, work: Path) -> None:
    platform_args = [a for p in PLATFORMS for a in ("--platform", p)]
    passes = [(v, v) for v in PYTHONS] + [("3.14", "3.14.1")]
    for interp, target in passes:
        venv = work / f"venv{interp}"
        if not venv.exists():
            run("uv", "venv", "-q", "--seed", "--python", interp, venv)
        run(
            venv / "bin/python", "-m", "pip", "download", "--quiet", "--disable-pip-version-check",
            "-d", dest, "--only-binary=:all:", "--implementation", "cp", "--python-version", target,
            *platform_args, "--find-links", orgscan_wheel_dir, f"apisec-surface=={cli_version}",
        )  # fmt: skip


def source_commit() -> str:
    """The commit the kit is built from. Refuses a dirty tree, so a kit always matches a commit."""
    dirty = subprocess.run(
        ["git", "-C", str(ROOT), "status", "--porcelain", "--", "src", "templates", "kits", "pyproject.toml"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if dirty:
        raise SystemExit(f"uncommitted changes; commit before building the kit:\n{dirty}")
    return subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--orgscan-version", required=True, help="version stamped on the bundled apisec-orgscan")
    ap.add_argument("--cli-version", required=True, help="apisec-surface version to bundle")
    ap.add_argument("--out", type=Path, default=ROOT / "dist")
    args = ap.parse_args()
    commit = source_commit()

    kit = args.out / "azure-repos-kit"
    shutil.rmtree(kit, ignore_errors=True)
    packages = kit / "packages"
    packages.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        build_orgscan_wheel(args.orgscan_version, packages, work)
        download_wheels(args.cli_version, packages, packages, work)

    (kit / "apisec-scan.yml").write_text(
        kit_pipeline(TEMPLATE.read_text(), args.orgscan_version, args.cli_version)
    )
    readme = (HERE / "README.md").read_text()
    readme = readme.replace("{{ORGSCAN_VERSION}}", args.orgscan_version).replace(
        "{{CLI_VERSION}}", args.cli_version
    )
    (kit / "README.md").write_text(readme)
    (kit / "SOURCE").write_text(f"apisec-inc/apisec-orchestrator@{commit}\n")
    shutil.copy(ROOT / "LICENSE", kit / "LICENSE")

    files = sorted(p for p in kit.rglob("*") if p.is_file())
    (kit / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(kit).as_posix()}\n" for p in files
        )
    )
    archive = args.out / "azure-repos-kit.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(kit.rglob("*")):
            if p.is_file():
                z.write(p, f"azure-repos-kit/{p.relative_to(kit).as_posix()}")
    wheels = len(list(packages.glob("*.whl")))
    print(f"{kit} ({wheels} wheels, from {commit}), {archive} ({archive.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
