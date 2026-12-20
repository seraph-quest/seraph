"""Export the Coach OpenAPI fragment for the frontend contract generator (#1519).

Builds the application under the hermetic test settings factory (the backend
root ``conftest.py``: no dotenv file, ambient settings variables removed, a
private temporary workspace, the test deployment environment) and writes the
``/api/coach/*`` subset of ``app.openapi()`` to ``frontend/src/lib/coach.schema.json``.

Schema generation only reads route declarations: no inference, no provider
call and no transport is reached, and no ambient credential or operator
workspace value can enter the process. The JSON is written with sorted keys
and stable indentation, so a backend contract change produces a visible diff
when ``npm run generate:coach-contracts`` reruns.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
sys.path.insert(0, str(BACKEND_ROOT))

# Never inherit the caller's workspace: the test settings factory creates and
# owns a private one when these are unset.
os.environ.pop("WORKSPACE_DIR", None)
os.environ.pop("SERAPH_TEST_OWNED_WORKSPACE_DIR", None)

import conftest as _test_settings_factory  # noqa: E402  hermetic test settings (#1219)

COACH_PREFIX = "/api/coach"
OUTPUT = REPO_ROOT / "frontend" / "src" / "lib" / "coach.schema.json"


def _schema_refs(node):
    """Yield every component schema name referenced inside an OpenAPI node."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith("#/components/schemas/"):
                yield value.rsplit("/", 1)[1]
            else:
                yield from _schema_refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from _schema_refs(item)


def main() -> None:
    from tests.support.application import serving_app

    app = serving_app()
    schema = app.openapi()
    paths = {path: spec for path, spec in schema["paths"].items() if path.startswith(COACH_PREFIX)}
    if not paths:
        raise SystemExit("the OpenAPI export contains no /api/coach paths")

    schemas = schema["components"]["schemas"]
    keep: set[str] = set()
    stack = list(_schema_refs(paths))
    while stack:
        name = stack.pop()
        if name in keep:
            continue
        keep.add(name)
        stack.extend(_schema_refs(schemas.get(name, {})))

    exported = {
        "openapi": schema["openapi"],
        "info": schema["info"],
        "paths": paths,
        "components": {"schemas": {name: schemas[name] for name in sorted(keep)}},
    }
    OUTPUT.write_text(json.dumps(exported, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    operations = sum(len(spec) for spec in paths.values())
    print(f"wrote {OUTPUT.relative_to(REPO_ROOT)}: {len(paths)} coach paths, {operations} operations, {len(keep)} schemas")


if __name__ == "__main__":
    workspace = _test_settings_factory._SESSION_WORKSPACE
    try:
        main()
    finally:
        if workspace:
            shutil.rmtree(workspace, ignore_errors=True)