"""Exercise the official-suite lookup from the workflow against local API responses."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


def verify(steps):
    lookup = next(s for s in steps if s.get("id") == "source")
    assert lookup["continue-on-error"]
    suite = next(s for s in steps if s.get("id") == "run")
    assert suite["if"] == "steps.source.outcome != 'success' || steps.source.outputs.run == ''"
    assert steps[-1]["with"]["name"] == "pg-official-${{ github.run_attempt }}-${{ env.BASE_REF }}-${{ steps.tree.outputs.sha }}"
    source = dict(id=42, event="pull_request", path=".github/workflows/pg-official.yml",
                  head_repository={"full_name": "owner/db"}, head_sha="tip",
                  status="completed", conclusion="success", run_attempt=2)
    evidence = dict(name="pg-official-2-base-tree", expired=False, size_in_bytes=4096)

    def match(*, run=source, artifact=evidence, base="base", tree="tree", parents=("base", "tip")):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            api = root / "repos/owner/db/actions"
            runs = api / "workflows/pg-official.yml/runs"
            artifacts = api / "runs/42/artifacts"
            for path, response in [(runs, {"workflow_runs": [run]}), (artifacts, {"artifacts": [artifact]})]:
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps(response))
            output = root / "output"
            output.touch()
            env = dict(os.environ, GITHUB_API_URL=root.as_uri(), GITHUB_REPOSITORY="owner/db",
                       GH_TOKEN="fixture", GITHUB_OUTPUT=str(output), TREE=tree, BASE_REF=base,
                       PARENTS=" ".join(parents))
            subprocess.run(["bash", "-euo", "pipefail", "-c", lookup["run"]], env=env, check=True)
            return output.read_text()

    assert match() == "run=42\n"
    assert match(parents=("base",)) == ""
    assert match(parents=("other", "tip")) == ""
    assert match(tree="changed") == ""
    assert match(base="other", parents=("other", "tip")) == ""
    for change in (dict(conclusion="failure"), dict(status="in_progress"), dict(run_attempt=3),
                   dict(head_repository={"full_name": "fork/db"}), dict(head_sha="other"),
                   dict(event="push"), dict(path="different.yml")):
        assert match(run=source | change) == ""
    for change in (dict(name="pg-official-2"), dict(expired=True), dict(size_in_bytes=0)):
        assert match(artifact=evidence | change) == ""
