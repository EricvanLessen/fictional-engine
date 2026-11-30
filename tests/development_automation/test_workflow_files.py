from __future__ import annotations

from pathlib import Path

import yaml  # type: ignore[import-untyped]


def test_dispatcher_workflow_is_retired_and_manual_only() -> None:
    workflow_path = (
        Path(__file__).resolve().parents[2]
        / ".github"
        / "workflows"
        / "development-automation-dispatcher.yml"
    )

    workflow = yaml.load(workflow_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)

    assert workflow["on"] == {"workflow_dispatch": ""}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"] == {
        "retired": {
            "runs-on": "ubuntu-latest",
            "steps": [
                {
                    "name": "Explain retired workflow",
                    "run": (
                        'echo "The Cline/OpenRouter dispatcher is retired."\n'
                        'echo "Development tasks are created as GitHub issues and assigned '
                        'directly to GitHub Copilot."\n'
                    ),
                }
            ],
        }
    }
