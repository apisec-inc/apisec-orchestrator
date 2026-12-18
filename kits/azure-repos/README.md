# APIsec org scan for Azure Repos: setup kit

This kit sets up the APIsec org scan in one Azure DevOps organization. It is one Azure Pipeline.
Each night it lists the organization's repositories, scans the ones whose default branch has
changed since the last run, and uploads the results to APIsec. Each repository with at least one
commit appears as an application in your APIsec tenant.

The kit is self-contained. Everything the pipeline installs is in `packages/`; nothing is
downloaded from a package index at install time.

## What's in the kit

| File | What it is |
|---|---|
| `apisec-scan.yml` | The pipeline |
| `packages/` | APIsec org scan {{ORGSCAN_VERSION}}, APIsec Surface CLI {{CLI_VERSION}} and their dependencies, for Linux x86_64 with Python 3.11 to 3.14 |
| `SHA256SUMS` | Checksums of every file in the kit |
| `SOURCE` | The APIsec source commit the kit was built from |
| `LICENSE` | License for the org scan |
| `README.md` | These instructions |

Check the files before you commit them:

```bash
sha256sum -c SHA256SUMS
```

## Before you start

You need the prerequisites from *Org scan in Azure Repos: prerequisites*:

- **Azure DevOps read access**, one of:
  - **A personal access token** with scope **Code (Read)** only, for the pilot organization,
    created by a user with Basic access who can read every repository in scope; or
  - **A managed identity** (or service principal) in Microsoft Entra ID, with no stored secret.
    See [Using a managed identity instead of a personal access token](#using-a-managed-identity-instead-of-a-personal-access-token).
- **APIsec token:** an API credential from your APIsec tenant (**API Credentials**), created by a
  USER or ADMIN, with **Create App** and **Get App**.
- **Your APIsec registration code.**
- **A Linux build agent:** Microsoft-hosted, or your own Linux x86_64 agents with glibc 2.28 or
  later (for example Ubuntu 20.04+ or RHEL 8+), Python 3.11 to 3.14 as `python3` with its venv
  module (Ubuntu: `python3-venv`), and git.
- **Outbound HTTPS** from the agent to:
  - `dev.azure.com` (listing and cloning repositories);
  - Azure DevOps artifact storage, `*.artifacts.visualstudio.com`, `*.vsblob.visualstudio.com`
    and `*.blob.core.windows.net` (the pipeline keeps its scan record there between runs);
  - `pypi.org` and `repo1.maven.org` (package version lookups during analysis);
  - `api.apisecapps.com` (results).

  Your own agents also need the standard Azure Pipelines agent domains.
- **Permission** to create a repository, a pipeline and a variable group in the host project.

## Setup

### 1. Create the host repository

In the project that will hold the pipeline, create an empty repository, for example
`apisec-orgscan`. Then push the kit to its `main` branch, either from the GitHub repository
APIsec shared with you:

```bash
git clone <kit repository URL> apisec-orgscan
cd apisec-orgscan
sha256sum -c SHA256SUMS
git remote set-url origin https://dev.azure.com/<organization>/<project>/_git/apisec-orgscan
git push origin HEAD:main
```

or from the zip APIsec sent you:

```bash
git clone https://dev.azure.com/<organization>/<project>/_git/apisec-orgscan
cd apisec-orgscan
cp -R <kit folder>/. .
git add -A
git commit -m "APIsec org scan"
git push origin main
```

The pipeline never scans its own repository.

### 2. Create the variable group

In **Pipelines > Library**, add a variable group named exactly `apisec-surface`:

| Variable | Value | Secret |
|---|---|---|
| `APISEC_TOKEN` | The APIsec token | Yes |
| `ADO_READ_PAT` | The Azure DevOps read token. Leave it out if you use a managed identity. | Yes |
| `APISEC_ENDPOINT` | `https://api.apisecapps.com` | No |
| `APISEC_REGISTRATION_CODE` | Your registration code. Leave it as a normal variable: the pipeline can't read it if it is marked secret. | No |
| `ADO_PROJECTS` (optional) | Project names to scan, comma-separated. Leave it out to scan every project the token can read. | No |
| `EXCLUDE_REPOS` (optional) | Repositories to skip, comma-separated, written `organization/project/repository` exactly as Azure DevOps shows the names (the match is case-sensitive), for example `myorg/MyProject/my-repo` | No |

### 3. Choose the agent pool

The pipeline runs on Microsoft-hosted agents (`ubuntu-latest`) by default. To use your own
agents, edit the `pool` parameter in `apisec-scan.yml`:

```yaml
  - name: pool
    displayName: Agent pool
    type: object
    default:
      name: <your agent pool>
```

Commit and push the change. The nightly run always uses this default, so set it here rather than
choosing a pool when you start a run. On your own agents the pipeline uses the agent's `python3`
and installs into a temporary virtual environment, so nothing is installed system-wide.

### 4. Create the pipeline

**Pipelines > New pipeline > Azure Repos Git**, select the host repository, choose **Existing
Azure Pipelines YAML file** and pick `/apisec-scan.yml`. Save it without running it.

### 5. Do a dry run

Select **Run pipeline**, tick **Dry run (analyze, upload nothing)** and run it. On the first run,
Azure DevOps may ask to permit the pipeline to use the `apisec-surface` variable group. Select
**Permit**.

What success looks like:

- The **Plan** job's log shows `Scan plan: N repo(s)`, where N is the number of repositories to
  scan this run (at most 250; empty, disabled and excluded repositories are left out).
- One **Scan** job per repository. Each job clones the repository and analyzes it, and uploads
  nothing.

### 6. Run it for real

Run the pipeline again without the dry run. When it finishes, the scanned repositories appear as
applications in your APIsec tenant.

From then on the pipeline runs every night at 02:00 UTC from the `main` branch and scans only the
repositories whose default branch changed. To change the time, edit the `schedules` entry in
`apisec-scan.yml`.

## Choosing what to scan

Each run scans the repositories that pass all of these filters:

1. **What the credential can read.** A personal access token sees what its creator can read. A
   managed identity sees the projects where it is a Reader.
2. **`ADO_PROJECTS`**, if set: only these projects. Leave it out to scan every project the
   credential can read.
3. **`EXCLUDE_REPOS`**, if set: these repositories are skipped.
4. Empty and disabled repositories are always skipped.

There is no list of repositories to include. To scan a few repositories, name their projects in
`ADO_PROJECTS` and exclude the rest with `EXCLUDE_REPOS`. Only each repository's default branch
is scanned.

For a first test, set **Most repositories this run** to a small number, for example 5, when you
start a run by hand. The dry run's `Scan plan` lists exactly which repositories a run would
scan, so you can check the scope before uploading anything.

## Using a managed identity instead of a personal access token

The pipeline can read your repositories as a Microsoft Entra managed identity (or service
principal) instead of with a personal access token. Each job gets a short-lived token at run time
through an Azure DevOps service connection that uses workload identity federation, so no secret
is stored. Personal access tokens remain supported; use whichever your organization allows.

Requirements:

- Your Azure DevOps organization is connected to Microsoft Entra ID, and the identity is in the
  same tenant.
- The identity takes **Basic** access (or higher) in the organization, which uses one paid license
  there. Stakeholder access can't read Azure Repos.
- Your own agents need the Azure CLI with its `azure-devops` extension (the task installs the
  extension if it's missing and the agent can download it), and outbound HTTPS to
  `login.microsoftonline.com` and `management.azure.com`. Microsoft-hosted agents have all of this.
- Microsoft released the **Azure DevOps** service connection type as a preview.

Steps (an Entra administrator and an Azure DevOps administrator):

1. **Create the identity.** In the Azure portal, create a user-assigned managed identity (no
   role assignments are needed; creating it, and its federated credential in step 3, needs Azure
   rights), or use an existing service principal.
2. **Add it to the organization.** **Organization settings > Users > Add users**: enter the
   identity's name or client ID, choose access level **Basic**, and add it to the **Readers**
   group of every project to scan.
3. **Create the service connection.** In the host project, **Project settings > Service
   connections > New service connection > Azure DevOps**. Select the identity and name the
   connection `apisec-orgscan-identity`.
4. **Switch the pipeline to it.** In `apisec-scan.yml`, set the default of the `adoAuth`
   parameter to `serviceConnection` (and of `azureDevOpsServiceConnection`, if you chose another
   name), then commit and push. The nightly run always uses these defaults.
5. **Run it.** On the first run, Azure DevOps may ask to permit the pipeline to use the service
   connection. Select **Permit**; it covers every later run of the pipeline.

You can remove `ADO_READ_PAT` from the variable group afterwards. The identity can read exactly
the projects it is a Reader of, so the scan covers those projects.

## Running it by hand

**Run pipeline** offers these options:

| Option | What it does |
|---|---|
| Dry run | Analyzes, and uploads nothing |
| Rescan every repository | Scans every repository in scope, changed or not |
| Most repositories this run | Limits the run, for example to 5 for a first test. 0 means up to 250. |
| Repositories scanned at once | How many scan jobs run in parallel. The default is 2, limited by your parallel jobs. |

One run scans up to 250 repositories, in the order Azure DevOps lists them. Repositories not reached
are picked up by later runs. A repository that keeps failing is retried every run and takes one of
the 250 places.

## If something fails

| Where | Message | What to do |
|---|---|---|
| Plan | `the token was not accepted` or `Azure DevOps API error 401` | `ADO_READ_PAT` is invalid, expired or lacks Code (Read). Renew it and update the variable group. |
| Plan | `The job token can see only this pipeline's own repository` | Set `ADO_READ_PAT` in the variable group. |
| Plan | `Set the APISEC_REGISTRATION_CODE variable` | `APISEC_REGISTRATION_CODE` is missing or marked secret. Set it as a normal variable in the variable group. |
| Plan | `TF401444` or `Azure DevOps API error 401`, with a managed identity | Add the identity to the organization with Basic access (managed identity step 2). |
| Get Azure DevOps token | `AADSTS700223` or `AADSTS700238` | Workload identity federation is disabled or restricted in your Entra tenant. An Entra administrator allows it for your Azure DevOps organization. |
| Plan | `404 on https://dev.azure.com/<org>/<project>/_apis/git/repositories…; skipping` | A project named in `ADO_PROJECTS` can't be read with the credential, so it is left out. With a managed identity, add it to the project's Readers group. Without `ADO_PROJECTS`, projects the credential can't read are left out with no message. |
| Plan | The run waits for permission | Permit the pipeline to use the `apisec-surface` variable group (step 5) and, with a managed identity, the service connection. |
| Install | `This kit supports Python 3.11 to 3.14 on the agent` | The agent's `python3` is outside that range. The step prints the version it found. |
| Install | `No matching distribution found` | The agent is not Linux x86_64, or its glibc is older than 2.28. |
| Install | `ensurepip is not available` | Install the venv module on the agent (Ubuntu: `sudo apt install python3-venv`). |
| Analyze | `Upload failed:` with a server error for `/v1/applications/surface` | One cause: the organization, project or repository name contains a character other than ASCII letters, digits, `.`, `_` or `-`, for example a space. Add the repository to `EXCLUDE_REPOS`, or leave its project out of `ADO_PROJECTS`, and tell APIsec. |

A repository that fails to analyze doesn't stop the others: the run shows as partially succeeded,
and the next run tries it again. If a repository fails to clone or install, or runs past 60
minutes, the run shows as failed; the other repositories are still scanned and recorded.

## Renewing the Azure DevOps token

Before `ADO_READ_PAT` expires, create a new token with the same scope and replace the value in
the `apisec-surface` variable group. Nothing else changes. A managed identity has nothing to
renew.

## Updating the kit

APIsec will send a new kit when there is an update. Replace `apisec-scan.yml` and `packages/` in
the host repository with the new ones (keep your `pool` change) and push. The scan record carries
over within the same pipeline, so the next run scans only what changed. A newly created pipeline
starts with a full scan.
