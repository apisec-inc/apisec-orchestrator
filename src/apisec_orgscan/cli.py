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

from . import __version__, integrations, repos, settings, store


def _write_outputs(outputs: Mapping[str, str]) -> None:
    lines = "".join(f"{k}={v}\n" for k, v in outputs.items())
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(lines)
    else:
        sys.stdout.write(lines)


def _warn(message: str) -> None:
    print(f"::warning title=APIsec Surface::{message}", file=sys.stderr)


def _error(message: str) -> int:
    print(f"::error title=APIsec Surface::{message}", file=sys.stderr)
    return 1


def github_credential(env: Mapping[str, str]) -> tuple[str, str]:
    """(kind, token) for listing repos: GitHub App token, then PAT, then the job token."""
    if env.get("APP_TOKEN"):
        return "app", env["APP_TOKEN"]
    if env.get("ORG_READ_TOKEN"):
        return "pat", env["ORG_READ_TOKEN"]
    return "job", env.get("GITHUB_TOKEN", "")


def cmd_plan(_: argparse.Namespace, env: Mapping[str, str]) -> int:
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
    return "/".join(parts[-2:]) if len(parts) >= 2 and all(parts[-2:]) else ""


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

    child = dict(env)
    # GITHUB_REPOSITORY names the repo running this workflow, not the one
    # scanned. The explicit id is the one Surface CLI 1.2 derives from it; CLI
    # 1.1 has no such step and, without an id, creates a new app on every scan.
    child["GITHUB_REPOSITORY"] = full_name
    child["APISEC_CANONICAL_REPO_ID"] = repo_id(full_name, env.get("GITHUB_SERVER_URL", ""))
    if env.get("APISEC_INTEGRATIONS_URL", "").strip():
        child["APISEC_INTEGRATIONS_URL"] = env["APISEC_INTEGRATIONS_URL"].strip()
    child["APISEC_CLIENT_SOURCE"] = "github-actions"
    code = settings.registration_code(env, settings.installed_cli_version())
    if code:
        child["APISEC_REGISTRATION_CODE"] = code
    else:
        child.pop("APISEC_REGISTRATION_CODE", None)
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
