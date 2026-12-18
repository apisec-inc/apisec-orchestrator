"""The CI system running the org scan: GitHub Actions (default) or Azure Pipelines.

``SCM_PROVIDER`` picks it. Only the parts that differ between the two live
here: how a step hands outputs to later jobs and how it raises a warning or an
error in the run summary.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

GITHUB = "github"
AZURE = "azure"
PROVIDERS = (GITHUB, AZURE)
TITLE = "APIsec Surface"


_warned: set[str] = set()


def provider(env: Mapping[str, str] | None = None) -> str:
    """``azure`` only when SCM_PROVIDER says so; anything else runs the GitHub path.

    An unrecognised value falls back to GitHub with one warning rather than failing,
    so a GitHub org scan never breaks on an unrelated SCM_PROVIDER variable.
    """
    env = os.environ if env is None else env
    value = (env.get("SCM_PROVIDER") or GITHUB).strip().lower() or GITHUB
    if value not in PROVIDERS:
        if value not in _warned:
            _warned.add(value)
            print(
                f"::warning title={TITLE}::SCM_PROVIDER is '{value}', which is not one of "
                f"{', '.join(PROVIDERS)}; running as GitHub Actions.",
                file=sys.stderr,
            )
        return GITHUB
    return value


def _azure_escape(value: str) -> str:
    # Azure Pipelines logging commands end at a newline and decode %AZP25.
    return (
        value.replace("%", "%AZP25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace(";", "%3B")
        .replace("]", "%5D")
    )


def write_outputs(outputs: Mapping[str, str], env: Mapping[str, str] | None = None) -> None:
    env = os.environ if env is None else env
    if provider(env) == AZURE:
        for key, value in outputs.items():
            print(f"##vso[task.setvariable variable={key};isOutput=true]{_azure_escape(str(value))}")
        return
    lines = "".join(f"{k}={v}\n" for k, v in outputs.items())
    path = env.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(lines)
    else:
        sys.stdout.write(lines)


def annotate(level: str, message: str, env: Mapping[str, str] | None = None) -> None:
    """``level`` is ``warning`` or ``error``."""
    env = os.environ if env is None else env
    if provider(env) == AZURE:
        # Logging commands must go to stdout to be picked up.
        print(f"##vso[task.logissue type={level}]{TITLE}: {_azure_escape(message)}")
    else:
        print(f"::{level} title={TITLE}::{message}", file=sys.stderr)


def warn(message: str, env: Mapping[str, str] | None = None) -> None:
    annotate("warning", message, env)


def error(message: str, env: Mapping[str, str] | None = None) -> int:
    annotate("error", message, env)
    return 1
