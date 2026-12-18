from pathlib import Path

import yaml

TEMPLATE = Path(__file__).parent.parent / "templates" / "azure-pipelines" / "apisec-scan.yml"


def _pipeline():
    return yaml.safe_load(TEMPLATE.read_text())


def _jobs():
    return {j["job"]: j for j in _pipeline()["jobs"]}


def test_runs_nightly_even_without_changes_and_never_on_push():
    p = _pipeline()
    assert p["trigger"] == "none" and p["pr"] == "none"
    assert p["schedules"][0]["always"] is True


def test_plan_scan_and_store_jobs_share_one_stage():
    jobs = _jobs()
    assert list(jobs) == ["plan", "scan", "update_store"]
    # The documented dynamic-matrix form reads a job output in the same stage.
    assert jobs["scan"]["strategy"]["matrix"] == "$[ dependencies.plan.outputs['plan.matrix'] ]"
    assert any(s.get("name") == "plan" for s in jobs["plan"]["steps"])


def test_store_is_republished_on_every_run_the_plan_succeeds():
    cond = _jobs()["update_store"]["condition"]
    assert "always()" in cond and "dependencies.plan.result" in cond
    assert "plan.count" not in cond
    # A first run has no store to restore, so plan ends SucceededWithIssues.
    assert "SucceededWithIssues" in cond


def test_only_a_successful_upload_is_recorded():
    analyze = next(s for s in _jobs()["scan"]["steps"] if "apisec-orgscan scan" in s.get("bash", ""))
    script = analyze["bash"]
    assert "set -euo pipefail" in script
    assert script.index("apisec-orgscan scan") < script.index("apisec-orgscan record")
    assert analyze["continueOnError"] is True


def test_scan_passes_what_the_cli_needs_for_azure():
    analyze = next(s for s in _jobs()["scan"]["steps"] if "apisec-orgscan scan" in s.get("bash", ""))
    for flag in ("--repo-url", "--commit", "--branch", "--repo-full-name", "--repo-id"):
        assert flag in analyze["bash"]
    assert analyze["env"]["APISEC_PAT"] == "$(APISEC_TOKEN)"
    assert "SCM_PROVIDER" in {v["name"] for v in _pipeline()["variables"] if "name" in v}


def _bash_steps():
    return [s["bash"] for j in _jobs().values() for s in j["steps"] if "bash" in s]


def test_installs_use_python3_in_a_virtual_environment():
    # Ubuntu has no "python" command and refuses system-wide pip installs (PEP 668).
    installs = [b for b in _bash_steps() if "pip install" in b]
    assert len(installs) == 3
    for script in installs:
        assert "python -m pip" not in script
        assert "python3 -m venv" in script
        assert "task.prependpath" in script


def test_later_jobs_install_the_orgscan_version_the_plan_job_used():
    jobs = _jobs()
    plan_step = next(s for s in jobs["plan"]["steps"] if s.get("name") == "plan")
    assert "variable=orgscan_version;isOutput=true" in plan_step["bash"]
    for name in ("scan", "update_store"):
        expected = "$[ dependencies.plan.outputs['plan.orgscan_version'] ]"
        assert jobs[name]["variables"]["ORGSCAN_VERSION"] == expected
        install = next(s["bash"] for s in jobs[name]["steps"] if "pip install" in s.get("bash", ""))
        assert '"apisec-orgscan==$ORGSCAN_VERSION"' in install


MI_IF = "${{ if eq(parameters.adoAuth, 'serviceConnection') }}"


def test_pat_stays_the_default_and_a_managed_identity_is_opt_in():
    params = {p["name"]: p for p in _pipeline()["parameters"]}
    assert params["adoAuth"]["default"] == "pat"
    assert params["adoAuth"]["values"] == ["pat", "serviceConnection"]
    jobs = _jobs()
    for name in ("plan", "scan"):
        block = next(s[MI_IF] for s in jobs[name]["steps"] if MI_IF in s)
        task = block[0]
        assert task["task"] == "AzureCLI@3"
        assert task["inputs"]["connectionType"] == "azureDevOps"
        assert (
            task["inputs"]["azureDevOpsServiceConnection"] == "${{ parameters.azureDevOpsServiceConnection }}"
        )
        script = task["inputs"]["inlineScript"]
        assert "--resource 499b84ac-1321-427f-aa17-267ca6975798" in script
        assert "variable=ADO_ACCESS_TOKEN;issecret=true" in script
    # The store job reads only its own pipeline's artifacts: the job token is enough.
    assert not any(MI_IF in s for s in jobs["update_store"]["steps"])


def test_the_token_step_runs_before_the_steps_that_use_it():
    jobs = _jobs()
    plan_steps = jobs["plan"]["steps"]
    token_at = next(i for i, s in enumerate(plan_steps) if MI_IF in s)
    plan_at = next(i for i, s in enumerate(plan_steps) if s.get("name") == "plan")
    assert token_at < plan_at
    assert plan_steps[plan_at]["env"]["ADO_ACCESS_TOKEN"] == "$(ADO_ACCESS_TOKEN)"
    scan_steps = jobs["scan"]["steps"]
    token_at = next(i for i, s in enumerate(scan_steps) if MI_IF in s)
    clone_at = next(i for i, s in enumerate(scan_steps) if "git -c http.extraheader" in s.get("bash", ""))
    assert token_at < clone_at
    clone = scan_steps[clone_at]
    assert clone["env"]["ADO_ACCESS_TOKEN"] == "$(ADO_ACCESS_TOKEN)"
    # Managed identity first, then PAT, then the job token.
    script = clone["bash"]
    assert script.index("bearer $ADO_ACCESS_TOKEN") < script.index("basic") < script.index("bearer $SYSTEM")


def test_every_job_starts_with_a_clean_workspace():
    for job in _jobs().values():
        assert job["workspace"] == {"clean": "all"}


def test_python_task_only_on_microsoft_hosted_pools_and_version_checked():
    for job in _jobs().values():
        assert not any(s.get("task") == "UsePythonVersion@0" for s in job["steps"])
        assert any("${{ if parameters.pool.vmImage }}" in s for s in job["steps"])
    installs = [b for b in _bash_steps() if "pip install" in b]
    assert all("(3, 11) <= v <= (3, 14)" in b for b in installs)
