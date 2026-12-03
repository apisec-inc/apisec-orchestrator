"""List Azure Repos repositories in the shape ``repos.select_candidates`` expects.

Azure Repos has no "last pushed" time on a repository, so the head commit of
the default branch stands in for ``pushed_at``: the store only compares it for
equality, and a new commit on the default branch changes it.
"""

from __future__ import annotations

import sys
import urllib.parse

from . import azure


def full_name(org: str, project: str, repo: str) -> str:
    return f"{org}/{project}/{repo}"


def _branch_head(base: str, project_id: str, repo_id: str, branch_ref: str, token: str, kind: str) -> str:
    branch = branch_ref.removeprefix("refs/")  # heads/main
    url = azure.with_query(
        f"{base}{project_id}/_apis/git/repositories/{repo_id}/refs",
        filter=branch,
        **{"api-version": azure.API_VERSION},
    )
    body, _ = azure.get(url, token, kind)
    for ref in (body or {}).get("value", []):
        if ref.get("name") == branch_ref:
            return ref.get("objectId", "")
    return ""


def clean_remote_url(url: str) -> str:
    """The clone URL without the ``user@`` part Azure DevOps puts in ``remoteUrl``."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        parsed = parsed._replace(netloc=host)
    return urllib.parse.urlunsplit(parsed)


def list_repos(org_url: str, token: str, kind: str, projects: list[str] | None = None) -> list[dict]:
    """Every repository the token can read, normalized, in the order Azure DevOps lists them.

    Each dict has ``id``, ``full_name`` (org/project/repo), ``name``,
    ``pushed_at`` (default-branch head commit), ``disabled``, ``archived``,
    ``empty`` and ``remote_url``.
    """
    base = azure.org_url(org_url)
    org = azure.org_name(base)
    params = {"api-version": azure.API_VERSION}
    if projects:
        raw: list[dict] = []
        for project in projects:
            quoted = urllib.parse.quote(project, safe="")
            url = azure.with_query(f"{base}{quoted}/_apis/git/repositories", **params)
            raw.extend(azure.get_all(url, token, kind))
    else:
        raw = azure.get_all(azure.with_query(f"{base}_apis/git/repositories", **params), token, kind)

    out = []
    for repo in raw:
        project = repo.get("project") or {}
        disabled = bool(repo.get("isDisabled"))
        default_branch = repo.get("defaultBranch") or ""
        head = ""
        if not disabled and default_branch:
            head = _branch_head(base, project.get("id", ""), repo["id"], default_branch, token, kind)
        out.append(
            {
                "id": repo["id"],
                "full_name": full_name(org, project.get("name", ""), repo.get("name", "")),
                "name": repo.get("name", ""),
                "pushed_at": head,
                "disabled": disabled,
                "archived": False,
                # No default branch, or a default branch with no commit: nothing to scan.
                "empty": not disabled and not head,
                "remote_url": clean_remote_url(repo.get("remoteUrl", "")),
                "default_branch": default_branch.removeprefix("refs/heads/"),
            }
        )
    print(f"  Azure Repos: {len(out)} repositories in '{org}'.", file=sys.stderr)
    return out
