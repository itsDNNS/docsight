"""The standalone manifest contract stays authoritative and pure stdlib."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.manifest_contract import validate_manifest_contract


ROOT = Path(__file__).resolve().parents[1]


def _valid_manifest() -> dict:
    return {
        "id": "community.sample",
        "name": "Sample",
        "description": "Sample module",
        "version": "1.0.0",
        "author": "Test",
        "minAppVersion": "2026.2",
        "type": "integration",
        "contributes": {},
        "config": {"sample_token": ""},
        "config_secrets": ["sample_token"],
    }


def test_dialogs_are_a_template_contribution():
    manifest = _valid_manifest()
    manifest["contributes"] = {"dialogs": "templates/dialogs.html"}
    assert validate_manifest_contract(manifest) == []


@pytest.mark.parametrize(("field", "value", "errors"), [
    ("trustedTypes", True, []), ("trustedTypes", False, []),
    ("trustedTypes", "true", ["'trustedTypes' must be true or false"]),
    ("trustedTypes", 1, ["'trustedTypes' must be true or false"]),
    ("type", [], ["Invalid type '[]': must be one of ['analysis', 'driver', 'integration', 'theme']"]),
])
def test_field_values_are_reported_not_raised(field, value, errors):
    assert validate_manifest_contract({**_valid_manifest(), field: value}) == errors


def test_contract_cli_validates_manifests_without_loading_application(tmp_path):
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(_valid_manifest()), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(ROOT / "app" / "manifest_contract.py"), str(manifest_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Manifest validation passed" in result.stdout


def test_contract_loaded_by_path_keeps_the_callers_import_path(tmp_path):
    script = (
        "import runpy, sys; sys.path.insert(0, 'caller'); "
        f"runpy.run_path({str(ROOT / 'app' / 'manifest_contract.py')!r}); print(sys.path[0])"
    )
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "caller"


def test_contract_function_rejects_unknown_capability():
    manifest = _valid_manifest()
    manifest["configVault"] = {"provider": "example"}

    errors = validate_manifest_contract(manifest, builtin=False)

    assert errors == ["Unsupported manifest fields: configVault"]


def test_contract_rejects_non_string_secret_defaults():
    for default in (False, 0, 1, [], {}):
        manifest = _valid_manifest()
        manifest["config"]["sample_token"] = default

        errors = validate_manifest_contract(manifest, builtin=False)

        assert "'config_secrets' defaults must be strings" in errors


def test_contract_cli_does_not_print_undeclared_secret_names(tmp_path):
    secret_marker = "private_token_name_marker"
    manifest = _valid_manifest()
    manifest["config_secrets"] = [secret_marker]
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(ROOT / "app" / "manifest_contract.py"), str(manifest_path)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "'config_secrets' references undeclared config keys" in result.stderr
    assert secret_marker not in result.stdout
    assert secret_marker not in result.stderr
