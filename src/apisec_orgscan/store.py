"""The push-timestamp store: which commit of each repo was last scanned.

It lives as the ``push-ts-store`` artifact in the repo that runs the scan, so
the next run only scans repos pushed to since.
"""

from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.request
import zipfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from . import azure, ci, github

ARTIFACT = "push-ts-store"
STORE_PATH = Path(".cache/push-ts-store.json")
UPDATES_DIR = Path("ts-updates")


def load(path: Path = STORE_PATH) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print("  Warning: store is corrupt; treating as empty.", file=sys.stderr)
        return {}


def save(store: dict, path: Path = STORE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(store, indent=2, sort_keys=True), encoding="utf-8")


def restore(repo: str, token: str, path: Path = STORE_PATH) -> bool:
    """Download the newest unexpired store artifact. False when there is none."""
    try:
        with urllib.request.urlopen(
            github.request(f"{github.API}/repos/{repo}/actions/artifacts?name={ARTIFACT}&per_page=10", token)
        ) as resp:
            artifacts = [a for a in json.loads(resp.read()).get("artifacts", []) if not a.get("expired")]
        if not artifacts:
            print("No previous store; every repo counts as changed.", file=sys.stderr)
            return False
        with urllib.request.urlopen(github.request(artifacts[0]["archive_download_url"], token)) as resp:
            archive = zipfile.ZipFile(io.BytesIO(resp.read()))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(archive.read(path.name))
        print(f"Restored store from run {artifacts[0].get('workflow_run', {}).get('id')}", file=sys.stderr)
        return True
    except (urllib.error.URLError, KeyError, zipfile.BadZipFile) as exc:
        print(
            f"::warning title=APIsec Surface::Could not restore the scan store ({exc}); "
            f"every repo counts as changed this run.",
            file=sys.stderr,
        )
        return False


def restore_azure(env: Mapping[str, str], path: Path = STORE_PATH, lookback: int = 25) -> bool:
    """Newest ``push-ts-store`` among this pipeline's recent runs. False when there is none.

    Looking back past the latest run means one failed run does not lose the
    store, as on GitHub, where the newest unexpired artifact is used.
    """
    base = azure.org_url(env.get("SYSTEM_COLLECTIONURI", ""))
    project = env.get("SYSTEM_TEAMPROJECTID", "").strip()
    definition = env.get("SYSTEM_DEFINITIONID", "").strip()
    current = env.get("BUILD_BUILDID", "").strip()
    token = env.get("SYSTEM_ACCESSTOKEN", "").strip()
    if not (base and project and definition and token) or token.startswith("$("):
        ci.warn(
            "Could not restore the scan store (pipeline variables missing); every repo counts as changed."
        )
        return False
    try:
        builds, _ = azure.get(
            azure.with_query(
                f"{base}{project}/_apis/build/builds",
                definitions=definition,
                statusFilter="completed",
                queryOrder="finishTimeDescending",
                **{"$top": str(lookback), "api-version": azure.API_VERSION},
            ),
            token,
            "bearer",
        )
        for build in (builds or {}).get("value", []):
            if str(build.get("id")) == current:
                continue
            art, _ = azure.get(
                azure.with_query(
                    f"{base}{project}/_apis/build/builds/{build['id']}/artifacts",
                    artifactName=ARTIFACT,
                    **{"api-version": azure.API_VERSION},
                ),
                token,
                "bearer",
            )
            url = ((art or {}).get("resource") or {}).get("downloadUrl")
            if not url:
                continue
            with urllib.request.urlopen(azure.request(url, token, "bearer")) as resp:
                archive = zipfile.ZipFile(io.BytesIO(resp.read()))
            member = next(n for n in archive.namelist() if n.endswith(path.name))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.read(member))
            print(f"Restored store from run {build['id']}", file=sys.stderr)
            return True
    except (urllib.error.URLError, KeyError, StopIteration, zipfile.BadZipFile) as exc:
        ci.warn(f"Could not restore the scan store ({exc}); every repo counts as changed this run.")
        return False
    print("No previous store; every repo counts as changed.", file=sys.stderr)
    return False


def record(repo_id: str, pushed_at: str, updates_dir: Path = UPDATES_DIR) -> Path:
    updates_dir.mkdir(parents=True, exist_ok=True)
    out = updates_dir / f"{repo_id}.json"
    scanned_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out.write_text(json.dumps({"repo_id": str(repo_id), "pushed_at": pushed_at, "scanned_at": scanned_at}))
    return out


def merge(store: dict, updates_dir: Path = UPDATES_DIR) -> int:
    """Fold per-repo update files into ``store``. Returns how many applied."""
    applied = 0
    for update_path in sorted(updates_dir.glob("*.json")) if updates_dir.is_dir() else []:
        try:
            update = json.loads(update_path.read_text(encoding="utf-8"))
            store[str(update["repo_id"])] = {
                "pushed_at": update["pushed_at"],
                "scanned_at": update.get("scanned_at", ""),
            }
            applied += 1
        except (KeyError, json.JSONDecodeError, OSError) as exc:
            print(f"  Skipping malformed update {update_path}: {exc}", file=sys.stderr)
    return applied
