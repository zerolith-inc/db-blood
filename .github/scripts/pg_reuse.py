"""Find the exact PR suite behind a two-parent push to main."""
import json
import os
import subprocess
import sys
from http.client import HTTPException
from urllib.request import Request, urlopen


def artifact_name(base, tree, attempt):
    return f"pg-official-{attempt}-{base}-{tree}"


def matching_run(api, repo, base, tree, parents):
    if len(parents) != 2 or parents[0] != base:
        return None
    head = parents[1]
    runs = api(f"workflows/pg-official.yml/runs?event=pull_request&head_sha={head}&per_page=1")
    if not runs["workflow_runs"]:
        return None
    run = runs["workflow_runs"][0]
    if (run["event"] != "pull_request" or run["path"] != ".github/workflows/pg-official.yml"
            or run["head_repository"]["full_name"] != repo or run["head_sha"] != head
            or run["status"] != "completed" or run["conclusion"] != "success"):
        return None
    # The run's head is the PR tip, not the tested merge tree. Bind the
    # artifact to the checked-out tree and the exact floor comparison base.
    name = artifact_name(base, tree, run["run_attempt"])
    artifacts = api(f"runs/{run['id']}/artifacts")["artifacts"]
    if any(a["name"] == name and a["expired"] is False and a["size_in_bytes"] > 0 for a in artifacts):
        return int(run["id"])
    return None


def api(path):
    url = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"
    request = Request(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"]})
    with urlopen(request, timeout=8) as response:
        return json.load(response)


if __name__ == "__main__":
    tree, *parents = subprocess.check_output(
        ["git", "show", "-s", "--format=%T %P", "HEAD"], text=True).split()
    try:
        run = matching_run(api, os.environ["GITHUB_REPOSITORY"], os.environ["BASE_REF"], tree, parents)
    except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError) as error:
        print(f"PR evidence unavailable ({type(error).__name__}), running all suites.", file=sys.stderr)
    else:
        if run:
            print(f"run={run}")
