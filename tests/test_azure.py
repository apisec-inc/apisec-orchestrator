import argparse
import json
import urllib.request

import pytest
from conftest import http_error

from apisec_orgscan import azure, azure_repos, ci, cli, settings, store

ORG_URL = "https://dev.azure.com/Contoso/"


class Resp:
    def __init__(self, body, headers=None, ctype="application/json; charset=utf-8"):
        self._body = json.dumps(body).encode()
        self.headers = {"Content-Type": ctype, **(headers or {})}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _repo(rid, name, project="Payments", default="refs/heads/main", disabled=False):
    r = {
        "id": rid,
        "name": name,
        "project": {"id": f"p-{project}", "name": project},
        "remoteUrl": f"https://Contoso@dev.azure.com/Contoso/{project}/_git/{name}",
        "isDisabled": disabled,
        "size": 1024,
    }
    if default:
        r["defaultBranch"] = default
    return r


REPOS = [
    _repo("g1", "orders-api"),
    _repo("g2", "web"),
    _repo("g3", "empty-one", default=None),
    _repo("g4", "old", disabled=True),
    _repo("g5", "apisec-orgscan"),
    _repo("g6", "no-commits"),
]
HEADS = {"g1": "aaa", "g2": "bbb", "g5": "eee"}


@pytest.fixture
def ado(monkeypatch):
    """Fake Azure DevOps: repositories in two pages, refs per repo."""
    seen = []

    def urlopen(req):
        url = req.full_url
        seen.append((url, req.get_header("Authorization")))
        if "/_apis/git/repositories?" in url:
            if "continuationToken=next" in url:
                return Resp({"value": REPOS[3:]})
            return Resp({"value": REPOS[:3]}, {"x-ms-continuationtoken": "next"})
        if "/refs?" in url:
            rid = url.split("/repositories/")[1].split("/")[0]
            head = HEADS.get(rid)
            # The filter matches by prefix; a look-alike branch must not count.
            value = [{"name": "refs/heads/main-old", "objectId": "zzz"}]
            if head:
                value.append({"name": "refs/heads/main", "objectId": head})
            return Resp({"value": value})
        raise AssertionError(url)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return seen


def test_org_name_from_both_url_forms():
    assert azure.org_name("https://dev.azure.com/Contoso/") == "Contoso"
    assert azure.org_name("https://contoso.visualstudio.com/") == "contoso"


def test_clean_remote_url_drops_the_user_part():
    url = "https://Contoso@dev.azure.com/Contoso/Payments/_git/orders-api"
    assert azure_repos.clean_remote_url(url) == "https://dev.azure.com/Contoso/Payments/_git/orders-api"


def test_list_repos_pages_and_normalizes(ado):
    found = {r["full_name"]: r for r in azure_repos.list_repos(ORG_URL, "pat-secret", "pat")}
    assert len(found) == 6
    api = found["Contoso/Payments/orders-api"]
    assert api["id"] == "g1"
    assert api["pushed_at"] == "aaa"
    assert api["remote_url"] == "https://dev.azure.com/Contoso/Payments/_git/orders-api"
    assert api["default_branch"] == "main"
    assert not api["empty"] and not api["disabled"]
    assert found["Contoso/Payments/empty-one"]["empty"]
    assert found["Contoso/Payments/no-commits"]["empty"]
    assert found["Contoso/Payments/old"]["disabled"] and not found["Contoso/Payments/old"]["empty"]
    # No refs lookup for a disabled repo or one without a default branch.
    refs = [u for u, _ in ado if "/refs?" in u]
    assert not any("/g3/" in u or "/g4/" in u for u in refs)


def test_pat_uses_basic_auth_and_job_token_bearer(ado):
    azure_repos.list_repos(ORG_URL, "pat-secret", "pat")
    assert ado[0][1].startswith("Basic ")
    ado.clear()
    azure_repos.list_repos(ORG_URL, "job-token", "bearer")
    assert ado[0][1] == "Bearer job-token"


def test_list_repos_per_project(ado):
    azure_repos.list_repos(ORG_URL, "t", "pat", ["Payments", "Mobile Apps"])
    listed = [u for u, _ in ado if "/_apis/git/repositories?" in u and "continuationToken" not in u]
    assert listed[0].startswith(f"{ORG_URL}Payments/_apis/git/repositories")
    assert listed[1].startswith(f"{ORG_URL}Mobile%20Apps/_apis/git/repositories")


def test_sign_in_page_instead_of_json_fails_loudly(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda req: Resp({}, ctype="text/html"))
    with pytest.raises(SystemExit) as exc:
        azure.get(f"{ORG_URL}_apis/git/repositories", "bad", "pat")
    assert "not accepted" in str(exc.value)


def test_throttling_is_retried(monkeypatch):
    calls = []

    def urlopen(req):
        calls.append(1)
        if len(calls) == 1:
            raise http_error(429, {"Retry-After": "0"})
        return Resp({"value": []})

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(azure.time, "sleep", lambda s: None)
    body, _ = azure.get(f"{ORG_URL}_apis/git/repositories", "t", "pat")
    assert body == {"value": []} and len(calls) == 2


def test_forbidden_exits_with_a_permissions_hint(monkeypatch):
    def urlopen(req):
        raise http_error(403)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(SystemExit) as exc:
        azure.get(f"{ORG_URL}_apis/git/repositories", "t", "pat")
    assert "ADO_READ_PAT" in str(exc.value)


# --- ci shim --------------------------------------------------------------


def test_provider_defaults_to_github_and_falls_back_on_unknown(capsys):
    assert ci.provider({}) == "github"
    assert ci.provider({"SCM_PROVIDER": ""}) == "github"
    assert ci.provider({"SCM_PROVIDER": " Azure "}) == "azure"
    assert ci.provider({"SCM_PROVIDER": "gitlab"}) == "github"
    assert ci.provider({"SCM_PROVIDER": "gitlab"}) == "github"
    err = capsys.readouterr().err
    assert err.count("::warning") == 1 and "gitlab" in err


def test_azure_outputs_are_logging_commands(capsys):
    ci.write_outputs({"count": "2", "matrix": '{"a":{"x":"1;2]"}}'}, {"SCM_PROVIDER": "azure"})
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "##vso[task.setvariable variable=count;isOutput=true]2"
    assert out[1] == '##vso[task.setvariable variable=matrix;isOutput=true]{"a":{"x":"1%3B2%5D"}}'


def test_azure_annotations_go_to_stdout(capsys):
    ci.warn("50% done\nnext", {"SCM_PROVIDER": "azure"})
    out = capsys.readouterr().out
    assert out == "##vso[task.logissue type=warning]APIsec Surface: 50%AZP25 done%0Anext\n"


# --- plan ---------------------------------------------------------------------


@pytest.fixture
def azure_plan_env(ado, monkeypatch):
    monkeypatch.setenv("SCM_PROVIDER", "azure")
    monkeypatch.setattr(settings, "newest_cli_version", lambda: "1.4.2")
    monkeypatch.setattr(store, "restore_azure", lambda env: False)
    return {
        "SCM_PROVIDER": "azure",
        "SYSTEM_COLLECTIONURI": ORG_URL,
        "SYSTEM_TEAMPROJECT": "Payments",
        "BUILD_REPOSITORY_NAME": "apisec-orgscan",
        "ADO_READ_PAT": "pat-secret",
    }


def _vso_outputs(stdout: str) -> dict:
    out = {}
    for line in stdout.splitlines():
        if line.startswith("##vso[task.setvariable variable="):
            key = line.split("variable=", 1)[1].split(";", 1)[0]
            out[key] = line.split("]", 1)[1]
    return out


def test_azure_plan_writes_a_named_matrix_skipping_host_empty_disabled(azure_plan_env, capsys):
    assert cli.cmd_plan(argparse.Namespace(), azure_plan_env) == 0
    captured = capsys.readouterr()
    outputs = _vso_outputs(captured.out)
    matrix = json.loads(outputs["matrix"])
    assert outputs["count"] == "2"
    assert sorted(c["repo_full_name"] for c in matrix.values()) == [
        "Contoso/Payments/orders-api",
        "Contoso/Payments/web",
    ]
    name, leg = next(iter(matrix.items()))
    assert name[0].isalpha() and all(ch.isalnum() or ch == "_" for ch in name) and len(name) <= 100
    assert leg["remote_url"].startswith("https://dev.azure.com/Contoso/")
    assert leg["default_branch"] == "main"
    assert "Skipping empty repos" in captured.err and "Skipping disabled repos" in captured.err


def test_azure_plan_skips_repos_whose_head_is_unchanged(azure_plan_env, capsys):
    store.save({"g1": {"pushed_at": "aaa"}, "g2": {"pushed_at": "old-sha"}})
    assert cli.cmd_plan(argparse.Namespace(), azure_plan_env) == 0
    matrix = json.loads(_vso_outputs(capsys.readouterr().out)["matrix"])
    assert [c["repo_full_name"] for c in matrix.values()] == ["Contoso/Payments/web"]


def test_azure_plan_never_exceeds_the_stage_job_limit(azure_plan_env, capsys, monkeypatch):
    many = [
        {"id": f"g{i}", "full_name": f"Contoso/P/r{i}", "name": f"r{i}", "pushed_at": "s", "remote_url": "u"}
        for i in range(400)
    ]
    monkeypatch.setattr(azure_repos, "list_repos", lambda *a, **k: many)
    assert cli.cmd_plan(argparse.Namespace(), azure_plan_env) == 0
    assert _vso_outputs(capsys.readouterr().out)["count"] == str(cli.AZURE_MATRIX_LIMIT)


def test_azure_plan_needs_a_token(azure_plan_env, capsys):
    env = {k: v for k, v in azure_plan_env.items() if k != "ADO_READ_PAT"}
    assert cli.cmd_plan(argparse.Namespace(), env) == 1
    assert "SYSTEM_ACCESSTOKEN" in capsys.readouterr().out


def test_azure_plan_falls_back_to_the_job_token(azure_plan_env, ado):
    env = {k: v for k, v in azure_plan_env.items() if k != "ADO_READ_PAT"}
    env["SYSTEM_ACCESSTOKEN"] = "job-token"
    assert cli.cmd_plan(argparse.Namespace(), env) == 0
    assert ado[0][1] == "Bearer job-token"


# --- scan ---------------------------------------------------------------------


@pytest.fixture
def ran(monkeypatch):
    calls = []

    def _call(cmd, env):
        calls.append((cmd, env))
        return 0

    monkeypatch.setattr(cli.subprocess, "call", _call)
    monkeypatch.setenv("SCM_PROVIDER", "azure")
    return calls


def _azure_scan(env, url="https://Contoso@dev.azure.com/Contoso/Payments/_git/orders-api"):
    return cli.cmd_scan(
        argparse.Namespace(
            path="repo",
            repo_id="g1",
            repo_full_name="Contoso/Payments/orders-api",
            repo_url=url,
            commit="aaa",
            branch="main",
        ),
        env,
    )


HOST_ENV = {
    "SCM_PROVIDER": "azure",
    "APISEC_ENDPOINT": "https://api.example",
    "APISEC_PAT": "t",
    "TF_BUILD": "True",
    # What Azure Pipelines sets for the repository running the org scan:
    "BUILD_REPOSITORY_URI": "https://Contoso@dev.azure.com/Contoso/Payments/_git/apisec-orgscan",
    "BUILD_SOURCEVERSION": "host-sha",
    "BUILD_SOURCEBRANCHNAME": "host-branch",
    "GITHUB_ACTIONS": "true",
    "GITHUB_REPOSITORY": "x/y",
    "APISEC_CANONICAL_REPO_ID": "github:x/y",
}


def test_azure_scan_points_surface_at_the_scanned_repo(ran):
    assert _azure_scan(dict(HOST_ENV)) == 0
    _, child = ran[0]
    assert child["TF_BUILD"] == "True"
    assert child["BUILD_REPOSITORY_URI"] == "https://dev.azure.com/Contoso/Payments/_git/orders-api"
    assert child["BUILD_SOURCEVERSION"] == "aaa"
    assert child["BUILD_SOURCEBRANCHNAME"] == "main"
    assert child["APISEC_CLIENT_SOURCE"] == "azure-pipelines"
    # The CLI's own parser decides the identity; nothing GitHub leaks in.
    assert "APISEC_CANONICAL_REPO_ID" not in child
    assert not any(k.startswith("GITHUB_") for k in child)


def test_azure_scan_requires_the_repo_url(ran, capsys):
    assert _azure_scan(dict(HOST_ENV), url="") == 1
    assert "--repo-url" in capsys.readouterr().out


def test_azure_scan_failure_is_returned_without_github_reporting(monkeypatch, capsys):
    monkeypatch.setenv("SCM_PROVIDER", "azure")
    monkeypatch.setattr(cli.subprocess, "call", lambda cmd, env: 4)

    def boom(*a, **k):
        raise AssertionError("scan-result is GitHub-only")

    monkeypatch.setattr(cli.integrations, "report_scan_failed", boom)
    assert _azure_scan(dict(HOST_ENV)) == 4
    assert "##vso[task.logissue type=error]" in capsys.readouterr().out


def test_remote_full_name_parses_azure_urls(monkeypatch, tmp_path):
    class Out:
        returncode = 0
        stdout = "https://Contoso@dev.azure.com/Contoso/Payments/_git/orders-api\n"

    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: Out())
    assert cli._remote_full_name(str(tmp_path)) == "Contoso/Payments/orders-api"


def test_azure_merge_does_not_call_github(monkeypatch):
    monkeypatch.setenv("SCM_PROVIDER", "azure")

    def boom(*a, **k):
        raise AssertionError("no Actions artifacts API on Azure")

    monkeypatch.setattr(store, "restore", boom)
    monkeypatch.setattr(store, "restore_azure", lambda env: False)
    assert cli.main(["record", "--repo-id", "g1", "--pushed-at", "aaa"]) == 0
    assert cli.main(["merge"]) == 0
    assert store.load()["g1"]["pushed_at"] == "aaa"


def test_an_undefined_pipeline_secret_is_treated_as_unset():
    env = {"ADO_READ_PAT": "$(ADO_READ_PAT)", "SYSTEM_ACCESSTOKEN": "job-token"}
    assert cli.azure_credential(env) == ("bearer", "job-token")


def test_job_token_that_sees_only_its_own_repo_fails_loudly(azure_plan_env, monkeypatch, capsys):
    env = {k: v for k, v in azure_plan_env.items() if k != "ADO_READ_PAT"}
    env["SYSTEM_ACCESSTOKEN"] = "job-token"
    host = {
        "id": "g5",
        "full_name": "Contoso/Payments/apisec-orgscan",
        "name": "apisec-orgscan",
        "pushed_at": "e",
    }
    monkeypatch.setattr(azure_repos, "list_repos", lambda *a, **k: [host])
    assert cli.cmd_plan(argparse.Namespace(), env) == 1
    out = capsys.readouterr().out
    assert "type=warning" in out and "ADO_READ_PAT" in out
    assert "type=error" in out and "only this pipeline's own repository" in out


def _zip(name, data):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"push-ts-store/{name}", data)
    return buf.getvalue()


def test_store_restores_from_the_newest_run_that_has_one(monkeypatch):
    """A failed run without a store must not lose it: look back past it."""

    class Raw:
        def __init__(self, data):
            self._d = data
            self.headers = {"Content-Type": "application/zip"}

        def read(self):
            return self._d

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def urlopen(req):
        url = req.full_url
        if "/_apis/build/builds?" in url:
            return Resp({"value": [{"id": 30}, {"id": 29}, {"id": 28}, {"id": 27}]})
        if "/builds/29/artifacts" in url or "/builds/30/artifacts" in url:
            return Resp({})  # failed run 29 published no store
        if "/builds/28/artifacts" in url:
            return Resp({"name": "push-ts-store", "resource": {"downloadUrl": "https://x/dl?format=zip"}})
        if url.startswith("https://x/dl"):
            return Raw(_zip("push-ts-store.json", json.dumps({"g1": {"pushed_at": "aaa"}})))
        raise AssertionError(url)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    env = {
        "SYSTEM_COLLECTIONURI": ORG_URL,
        "SYSTEM_TEAMPROJECTID": "p1",
        "SYSTEM_DEFINITIONID": "6",
        "BUILD_BUILDID": "30",
        "SYSTEM_ACCESSTOKEN": "job-token",
    }
    assert store.restore_azure(env) is True
    assert store.load() == {"g1": {"pushed_at": "aaa"}}


def test_store_restore_without_pipeline_variables_is_a_warning(capsys, monkeypatch):
    monkeypatch.setenv("SCM_PROVIDER", "azure")
    assert store.restore_azure({}) is False
    assert "type=warning" in capsys.readouterr().out


def test_an_entra_token_is_preferred_and_sent_as_bearer():
    env = {"ADO_ACCESS_TOKEN": "entra-token", "ADO_READ_PAT": "pat-secret", "SYSTEM_ACCESSTOKEN": "job"}
    assert cli.azure_credential(env) == ("entra", "entra-token")
    req = azure.request("https://dev.azure.com/Contoso/_apis/projects", "entra-token", "entra")
    assert req.unredirected_hdrs["Authorization"] == "Bearer entra-token"


def test_an_undefined_entra_token_falls_back_to_the_pat():
    env = {"ADO_ACCESS_TOKEN": "$(ADO_ACCESS_TOKEN)", "ADO_READ_PAT": "pat-secret"}
    assert cli.azure_credential(env) == ("pat", "pat-secret")


def test_an_entra_token_does_not_warn_about_the_job_token(azure_plan_env, monkeypatch, capsys):
    env = {k: v for k, v in azure_plan_env.items() if k != "ADO_READ_PAT"}
    env["ADO_ACCESS_TOKEN"] = "entra-token"
    seen = {}

    def fake_list(org_url, token, kind, projects=None):
        seen["auth"] = (token, kind)
        return []

    monkeypatch.setattr(azure_repos, "list_repos", fake_list)
    cli.cmd_plan(argparse.Namespace(), env)
    assert seen["auth"] == ("entra-token", "entra")
    assert "job token is used" not in capsys.readouterr().out
