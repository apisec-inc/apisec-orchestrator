"""``apisec-orgscan``: the commands each job of the org-scan workflow runs.

  plan    restore the store, list the org, write the scan matrix and settings
  scan    run Surface analysis on one checked-out repo
  record  note a successful scan of one repo
  merge   fold this run's notes into the store

Everything is read from environment variables the workflow maps from inputs,
secrets and org variables, so nothing tenant-specific lives in this package.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from urllib.parse import urlparse

from . import __version__, azure, azure_repos, ci, integrations, repos, settings, store


def _write_outputs(outputs: Mapping[str, str]) -> None:
    ci.write_outputs(outputs)


def _warn(message: str) -> None:
    ci.warn(message)


def _error(message: str) -> int:
    return ci.error(message)


def github_credential(env: Mapping[str, str]) -> tuple[str, str]:
    """(kind, token) for listing repos: GitHub App token, then PAT, then the job token."""
    if env.get("APP_TOKEN"):
        return "app", env["APP_TOKEN"]
    if env.get("ORG_READ_TOKEN"):
        return "pat", env["ORG_READ_TOKEN"]
    return "job", env.get("GITHUB_TOKEN", "")


def azure_credential(env: Mapping[str, str]) -> tuple[str, str]:
    """(kind, token) for Azure DevOps, in order of preference.

    ``entra``: ADO_ACCESS_TOKEN, a Microsoft Entra access token for Azure DevOps that the
    pipeline gets at run time for a managed identity or service principal (no stored secret).
    ``pat``: ADO_READ_PAT. ``bearer``: the job's own System.AccessToken.
    """
    entra = _defined(env.get("ADO_ACCESS_TOKEN", ""))
    if entra:
        return "entra", entra
    pat = _defined(env.get("ADO_READ_PAT", ""))
    if pat:
        return "pat", pat
    return "bearer", _defined(env.get("SYSTEM_ACCESSTOKEN", ""))


def _defined(value: str) -> str:
    """Azure Pipelines passes an undefined variable through as the literal ``$(NAME)``."""
    value = value.strip()
    return "" if value.startswith("$(") and value.endswith(")") else value


# A stage holds at most 256 jobs, and the plan and merge jobs share the stage
# with the scan legs; leave headroom.
AZURE_MATRIX_LIMIT = 250


def azure_matrix(candidates: list[dict]) -> dict:
    """Azure Pipelines wants a matrix as named configurations, not a list.

    Names may use letters, digits and underscores, start with a letter and run
    to 100 characters.
    """
    matrix = {}
    for i, c in enumerate(candidates):
        slug = "".join(ch if ch.isalnum() else "_" for ch in c["repo_name"])[:40]
        matrix[f"r{i:03d}_{slug}"] = c
    return matrix


def _plan_azure(env: Mapping[str, str]) -> int:
    org_url = (env.get("ADO_ORG_URL") or env.get("SYSTEM_COLLECTIONURI") or "").strip()
    if not org_url:
        return _error(
            "ADO_ORG_URL is empty and SYSTEM_COLLECTIONURI is not set; refusing to guess the organization."
        )
    kind, token = azure_credential(env)
    if not token:
        return _error(
            "No Azure DevOps token: set adoAuth to serviceConnection (managed identity), set the "
            "ADO_READ_PAT secret, or map SYSTEM_ACCESSTOKEN: $(System.AccessToken) into the plan step."
        )
    run_settings, warnings = settings.resolve(env)
    for warning in warnings:
        _warn(warning)

    store.restore_azure(env)
    cache = store.load()
    print(f"Store: {len(cache)} repos known.", file=sys.stderr)

    if kind == "bearer":
        _warn(
            "Neither a managed identity token nor ADO_READ_PAT is set, so the job token is used. With "
            "'Protect access to repositories in YAML pipelines' on (the Azure DevOps default) it reaches "
            "only this pipeline's own repository; use a managed identity (adoAuth: serviceConnection) or "
            "set ADO_READ_PAT (Code: Read) to scan the organization."
        )
    projects = [p.strip() for p in env.get("ADO_PROJECTS", "").split(",") if p.strip()]
    org_repos = azure_repos.list_repos(org_url, token, kind, projects or None)

    org = azure.org_name(azure.org_url(org_url))
    exclude = {name.strip() for name in env.get("EXCLUDE_REPOS", "").split(",") if name.strip()}
    host_project = env.get("SYSTEM_TEAMPROJECT", "").strip()
    host_name = env.get("BUILD_REPOSITORY_NAME", "").strip()
    if host_project and host_name:
        exclude.add(azure_repos.full_name(org, host_project, host_name))
    if org_repos and all(r["full_name"] in exclude for r in org_repos) and kind == "bearer":
        return _error(
            "The job token can see only this pipeline's own repository, so there is nothing to scan. "
            "Use a managed identity (adoAuth: serviceConnection), set the ADO_READ_PAT secret "
            "(Code: Read), or turn off 'Protect access to repositories in YAML pipelines' and grant the "
            "build service Read on the repositories."
        )
    empty = frozenset(r["full_name"] for r in org_repos if r.get("empty"))
    if empty:
        print(f"Skipping empty repos: {', '.join(sorted(empty))}", file=sys.stderr)
    disabled = sorted(r["full_name"] for r in org_repos if r.get("disabled"))
    if disabled:
        print(f"Skipping disabled repos: {', '.join(disabled)}", file=sys.stderr)

    limit = settings.max_repos(env)
    cap = min(limit, AZURE_MATRIX_LIMIT) if limit else AZURE_MATRIX_LIMIT
    force = settings.truthy(env.get("FORCE_FULL_SCAN"))
    candidates = repos.select_candidates(org_repos, cache, force, cap, frozenset(exclude), empty)
    print(
        f"Scan plan: {len(candidates)} repo(s), max-parallel {run_settings['throughput']}, "
        f"Surface CLI {run_settings['cli_version']}"
        f"{' (full scan)' if force else ''}",
        file=sys.stderr,
    )
    for c in candidates:
        print(f"  {c['repo_full_name']}", file=sys.stderr)
    matrix = json.dumps(azure_matrix(candidates), separators=(",", ":"), ensure_ascii=True)
    _write_outputs({"count": str(len(candidates)), "matrix": matrix, **run_settings})
    return 0


def cmd_plan(_: argparse.Namespace, env: Mapping[str, str]) -> int:
    if ci.provider(env) == ci.AZURE:
        return _plan_azure(env)
    org = env.get("TARGET_ORG", "").strip()
    if not org:
        return _error("TARGET_ORG is empty; refusing to guess which org to scan.")
    kind, token = github_credential(env)
    if kind != "app" and env.get("ORCHESTRATOR_APP_ID", "").strip():
        # A caller workflow from before 1.1 doesn't pass the key to this workflow.
        _warn(
            "ORCHESTRATOR_APP_ID is set, but ORCHESTRATOR_APP_PRIVATE_KEY didn't reach this workflow, "
            "so the GitHub App isn't used. Add "
            "'ORCHESTRATOR_APP_PRIVATE_KEY: ${{ secrets.ORCHESTRATOR_APP_PRIVATE_KEY }}' "
            "under secrets: in your workflow file, or copy the current template."
        )
    if kind == "job":
        _warn(
            "Neither a GitHub App (ORCHESTRATOR_APP_ID + ORCHESTRATOR_APP_PRIVATE_KEY) nor "
            "ORG_READ_TOKEN is set; only public repos and this repo can be scanned."
        )

    run_settings, warnings = settings.resolve(env)
    for warning in warnings:
        _warn(warning)

    host_repo = env.get("GITHUB_REPOSITORY", "").strip()
    store.restore(host_repo, env.get("GITHUB_TOKEN", ""))
    cache = store.load()
    print(f"Store: {len(cache)} repos known.", file=sys.stderr)

    if kind == "app":
        org_repos = repos.list_installation_repos(token)
        print(f"GitHub App installation on '{org}': {len(org_repos)} repos selected.", file=sys.stderr)
        if not org_repos:
            return _error(
                f"The GitHub App installation on '{org}' has no repositories selected; "
                "choose the repos to scan in the app's installation settings."
            )
    else:
        org_repos = repos.list_org_repos(org, token)
        print(
            f"Org '{org}': {len(org_repos)} repos ({'ORG_READ_TOKEN' if kind == 'pat' else 'job token'}).",
            file=sys.stderr,
        )

    exclude = {name.strip() for name in env.get("EXCLUDE_REPOS", "").split(",") if name.strip()}
    if host_repo:
        exclude.add(host_repo)
    empty = repos.find_empty(org_repos, token)
    if empty:
        print(f"Skipping empty repos: {', '.join(sorted(empty))}", file=sys.stderr)

    limit = settings.max_repos(env)
    cap = min(limit, repos.MATRIX_HARD_LIMIT) if limit else repos.MATRIX_HARD_LIMIT
    force = settings.truthy(env.get("FORCE_FULL_SCAN"))
    apisec_plan = integrations.plan_candidates(
        env,
        scan_mode=run_settings.get("scan_mode", "default"),
        max_repos=cap,
        force_full_scan=force,
    )
    if apisec_plan is not None:
        candidates = apisec_plan
    else:
        candidates = repos.select_candidates(org_repos, cache, force, cap, frozenset(exclude), empty)

    print(
        f"Scan plan: {len(candidates)} repo(s), max-parallel {run_settings['throughput']}, "
        f"Surface CLI {run_settings['cli_version']}"
        f"{' (full scan)' if force else ''}",
        file=sys.stderr,
    )
    for c in candidates:
        print(f"  {c['repo_full_name']}", file=sys.stderr)

    matrix = json.dumps({"include": candidates}, separators=(",", ":"), ensure_ascii=True)
    _write_outputs({"count": str(len(candidates)), "matrix": matrix, **run_settings})
    return 0


# The Surface CLI keeps the application id here and uploads to that application
# when the file exists. A copy committed to a scanned repo must not decide where
# this scan goes.
CLI_STATE_FILE = os.path.join("apisec-code-bolt", "state.yaml")


def repo_id(full_name: str, server_url: str = "") -> str:
    """``github:<owner>/<repo>`` as Surface CLI 1.2 derives it in GitHub Actions (core/ci_identity.py)."""
    owner, name = full_name.strip().lower().split("/", 1)
    server = (server_url or "https://github.com").strip().rstrip("/")
    host = (urlparse(server if "://" in server else f"https://{server}").hostname or "github.com").lower()
    return f"github:{owner}/{name}" if host == "github.com" else f"github:{host}/{owner}/{name}"


def _remote_full_name(path: str) -> str:
    """``owner/repo`` from the checkout's origin URL, as actions/checkout sets it."""
    try:
        out = subprocess.run(
            ["git", "-C", path, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    url = out.stdout.strip() if out.returncode == 0 else ""
    parts = url.removesuffix(".git").rstrip("/").replace(":", "/").split("/")
    if "_git" in parts:
        # Azure Repos: https://dev.azure.com/<org>/<project>/_git/<repo>
        i = parts.index("_git")
        if i >= 2 and i + 1 < len(parts):
            return "/".join([parts[i - 2], parts[i - 1], parts[i + 1]])
    return "/".join(parts[-2:]) if len(parts) >= 2 and all(parts[-2:]) else ""


def azure_child_env(env: Mapping[str, str], repo_url: str, commit: str = "", branch: str = "") -> dict:
    """The Surface CLI's environment for one scanned Azure Repos repository.

    Surface CLI 1.2+ recognises Azure Pipelines by TF_BUILD and derives the
    application identity, ``azure:<org>/<project>/<repo>``, from
    BUILD_REPOSITORY_URI (core/ci_identity.py). The pipeline sets that to the
    repository running the org scan, so point it at the scanned one instead; a
    per-repository pipeline on the same repository then lands in the same
    application. No explicit canonical id is set, so the CLI's own parser stays
    the single source of the identity.
    """
    child = {k: v for k, v in env.items() if not k.startswith("GITHUB_")}
    child.pop("APISEC_CANONICAL_REPO_ID", None)
    child["TF_BUILD"] = "True"
    child["BUILD_REPOSITORY_URI"] = azure_repos.clean_remote_url(repo_url.strip()) if repo_url.strip() else ""
    # Used by the CLI only when git metadata is unavailable; never the host repo's.
    for key, value in (("BUILD_SOURCEVERSION", commit), ("BUILD_SOURCEBRANCHNAME", branch)):
        if value.strip():
            child[key] = value.strip()
        else:
            child.pop(key, None)
    child["APISEC_CLIENT_SOURCE"] = "azure-pipelines"
    return child


def cmd_scan(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    endpoint = env.get("APISEC_ENDPOINT", "").strip()
    if not endpoint:
        return _error("Set the APISEC_ENDPOINT org variable to your APIsec API URL.")
    dry_run = settings.truthy(env.get("DRY_RUN"))
    pat = env.get("APISEC_PAT", "")
    if not dry_run and not pat:
        return _error("Set the APISEC_TOKEN secret, or run with dry_run.")

    # Workflows from before 1.1 do not pass the name; the checkout knows it.
    full_name = args.repo_full_name.strip() or _remote_full_name(args.path)
    if not full_name:
        return _error(f"{args.path} was not scanned: could not tell which repository it is.")

    on_azure = ci.provider(env) == ci.AZURE
    if on_azure:
        child = azure_child_env(env, args.repo_url, args.commit, args.branch)
        if not child.get("BUILD_REPOSITORY_URI"):
            return _error(f"{args.path} was not scanned: --repo-url is required on Azure Pipelines.")
    else:
        child = dict(env)
        # GITHUB_REPOSITORY names the repo running this workflow, not the one
        # scanned. The explicit id is the one Surface CLI 1.2 derives from it; CLI
        # 1.1 has no such step and, without an id, creates a new app on every scan.
        child["GITHUB_REPOSITORY"] = full_name
        child["APISEC_CANONICAL_REPO_ID"] = repo_id(full_name, env.get("GITHUB_SERVER_URL", ""))
        if env.get("APISEC_INTEGRATIONS_URL", "").strip():
            child["APISEC_INTEGRATIONS_URL"] = env["APISEC_INTEGRATIONS_URL"].strip()
        child["APISEC_CLIENT_SOURCE"] = "github-actions"
    child["APISEC_REGISTRATION_CODE"] = settings.registration_code(env)
    child["APISEC_RUN_PROFILE"] = env.get("RUN_PROFILE") or "surface"
    if env.get("APISEC_LLM_ENRICHMENT", "").strip():
        child["APISEC_SURFACE_LLM_EXTRACTION"] = env["APISEC_LLM_ENRICHMENT"].strip()

    state = os.path.join(args.path, CLI_STATE_FILE)
    if os.path.isfile(state):
        os.remove(state)
        print(f"Ignoring {CLI_STATE_FILE} committed to {full_name}.", file=sys.stderr)

    cmd = [
        "apisec-surface",
        "analyze",
        args.path,
        "--no-detect-monorepo",
        "--skip-if-no-routes",
        "--api-url",
        endpoint,
    ]
    if dry_run:
        cmd.append("--dry-run")
    print(f"profile={child['APISEC_RUN_PROFILE']} dry_run={dry_run} repo={full_name}", file=sys.stderr)
    rc = subprocess.call(cmd, env=child)
    if rc:
        if dry_run:
            _error(f"{args.path} failed to analyze (exit {rc}).")
        else:
            if not on_azure:
                # The scan-result endpoint is GitHub-only.
                integrations.report_scan_failed(
                    env,
                    repo_id=args.repo_id,
                    full_name=full_name,
                    repo_path=args.path,
                    exit_code=rc,
                    message=f"Surface analyze exited {rc}",
                )
            _error(f"{args.path} was not uploaded (exit {rc}); it is retried next run.")
    return rc


def cmd_record(args: argparse.Namespace, _: Mapping[str, str]) -> int:
    store.record(args.repo_id, args.pushed_at)
    return 0


def cmd_merge(_: argparse.Namespace, env: Mapping[str, str]) -> int:
    if ci.provider(env) == ci.AZURE:
        store.restore_azure(env)
    else:
        store.restore(env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_TOKEN", ""))
    current = store.load()
    applied = store.merge(current)
    store.save(current)
    print(f"Store: {applied} update(s) applied, {len(current)} repos known.", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apisec-orgscan")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan").set_defaults(fn=cmd_plan)
    scan = sub.add_parser("scan")
    scan.add_argument("path")
    scan.add_argument("--repo-id", required=True)
    scan.add_argument("--repo-full-name", default="")
    scan.add_argument("--repo-url", default="", help="Azure Pipelines: the repository's clone URL")
    scan.add_argument("--commit", default="", help="Azure Pipelines: the commit scanned")
    scan.add_argument("--branch", default="", help="Azure Pipelines: the branch scanned")
    scan.set_defaults(fn=cmd_scan)
    record = sub.add_parser("record")
    record.add_argument("--repo-id", required=True)
    record.add_argument("--pushed-at", required=True)
    record.set_defaults(fn=cmd_record)
    sub.add_parser("merge").set_defaults(fn=cmd_merge)
    args = parser.parse_args(argv)
    return args.fn(args, os.environ)


if __name__ == "__main__":
    sys.exit(main())
