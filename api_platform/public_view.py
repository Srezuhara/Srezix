"""
api_platform/public_view.py — what a build's owner is sent about its steps

A step's stored payload is written for the operator: a failed step keeps the
platform's own traceback, and messages name folders on the server. An admin
still gets it whole. Everyone else gets the same facts without either.
"""
from __future__ import annotations

import json
import os
from typing import Any

import config

#: What a caller reads when the server itself failed. The log has the rest.
SERVER_ERROR = "Something went wrong on our side. Please try again."

_DROPPED = ("traceback", "readme_path")


def _folders() -> list[str]:
    app = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    names = {str(config.OUTPUT_DIR), os.path.abspath(config.OUTPUT_DIR), app}
    # Longest first: the output folder sits inside the app's on a dev machine.
    return sorted((n.rstrip("/\\") for n in names if len(n) > 3), key=len, reverse=True)


def _scrub(value: Any, folders: list[str]) -> Any:
    if isinstance(value, str):
        for folder in folders:
            for text in (folder, folder.replace("\\", "/")):
                value = value.replace(text + "/", "").replace(text + "\\", "").replace(text, "")
        return value
    if isinstance(value, dict):
        return {k: _scrub(v, folders) for k, v in value.items() if k not in _DROPPED}
    if isinstance(value, list):
        return [_scrub(v, folders) for v in value]
    return value


def step_data(data: Any, admin: bool) -> Any:
    """A step's payload, in the form it came in (a JSON string or a dict)."""
    if admin or data is None:
        return data
    if not isinstance(data, str):
        return _scrub(data, _folders())
    try:
        return json.dumps(_scrub(json.loads(data), _folders()), ensure_ascii=False)
    except (ValueError, TypeError):
        return None


def project_view(project: dict, admin: bool) -> dict:
    """A build row without where it is stored on the server."""
    if admin:
        return project
    return {k: v for k, v in project.items() if k != "output_path"}
