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


def main():
    env = os.environ
    repo = env["GITHUB_REPOSITORY"]
    base = env["BASE_REF"]
    tree, *parents = subprocess.check_output(
        ["git", "show", "-s", "--format=%T %P", "HEAD"], text=True).split()
    print("artifact=" + artifact_name(base, tree, env["GITHUB_RUN_ATTEMPT"]))
    if env["GITHUB_EVENT_NAME"] != "push" or env["GITHUB_REF"] != "refs/heads/main":
        return

    def api(path):
        headers = {"Authorization": "Bearer " + env["GH_TOKEN"]}
        req = Request(f"{env['GITHUB_API_URL']}/repos/{repo}/actions/{path}", headers=headers)
        with urlopen(req, timeout=8) as response:
            return json.load(response)

    try:
        run = matching_run(api, repo, base, tree, parents)
    except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError) as error:
        print(f"PR evidence unavailable ({type(error).__name__}), running all suites.", file=sys.stderr)
        return
    if run:
        url = f"{env['GITHUB_SERVER_URL']}/{repo}/actions/runs/{run}"
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print(f"Reused [PR official suites]({url}) for tree `{tree}` against `{base}`.", file=summary)
        print("reused=true")


if __name__ == "__main__":
    main()
