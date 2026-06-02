"""Daemon linter runner discovery and oxlint normalization tests."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

DAEMON_DIR = Path(__file__).parent.parent / "src" / "jons_mcp_typescript" / "daemon"
NODE_AVAILABLE = shutil.which("node") is not None


def run_linter_manager_script(script_body: str, *args: str) -> Any:
    script = f"""
import {{ pathToFileURL }} from 'url';
const modulePath = pathToFileURL(process.argv[1]).href;
const mod = await import(modulePath);
{script_body}
"""
    result = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            script,
            str(DAEMON_DIR / "linter-manager.js"),
            *args,
        ],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"node script failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return json.loads(result.stdout)


def discover_runner(project_root: Path, filepath: Path) -> dict[str, Any]:
    return run_linter_manager_script(
        """
const manager = new mod.LinterManager(process.argv[2]);
console.log(JSON.stringify(manager.discoverRunner(process.argv[3])));
""",
        str(project_root),
        str(filepath),
    )


@pytest.mark.skipif(not NODE_AVAILABLE, reason="Node.js not available")
def test_linter_discovery_prefers_eslint_in_same_directory(tmp_path: Path):
    source = tmp_path / "src" / "index.ts"
    source.parent.mkdir()
    source.write_text("const value = 1;\n", encoding="utf-8")
    (tmp_path / "eslint.config.js").write_text("export default [];\n", encoding="utf-8")
    (tmp_path / "oxlint.config.mjs").write_text("export default {};\n", encoding="utf-8")

    result = discover_runner(tmp_path, source)

    assert result["runner"] == "eslint"
    assert Path(result["configPath"]).name == "eslint.config.js"


@pytest.mark.skipif(not NODE_AVAILABLE, reason="Node.js not available")
def test_linter_discovery_uses_oxlint_when_no_nearer_eslint(tmp_path: Path):
    package = tmp_path / "packages" / "app"
    source = package / "src" / "index.ts"
    source.parent.mkdir(parents=True)
    source.write_text("const value = 1;\n", encoding="utf-8")
    (tmp_path / "eslint.config.js").write_text("export default [];\n", encoding="utf-8")
    (package / "oxlint.config.mjs").write_text("export default {};\n", encoding="utf-8")

    result = discover_runner(tmp_path, source)

    assert result["runner"] == "oxlint"
    assert Path(result["configPath"]).name == "oxlint.config.mjs"


@pytest.mark.skipif(not NODE_AVAILABLE, reason="Node.js not available")
def test_linter_discovery_detects_package_json_eslint_config(tmp_path: Path):
    source = tmp_path / "src" / "index.ts"
    source.parent.mkdir()
    source.write_text("const value = 1;\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(
        json.dumps({"eslintConfig": {"rules": {}}}),
        encoding="utf-8",
    )

    result = discover_runner(tmp_path, source)

    assert result["runner"] == "eslint"
    assert Path(result["configPath"]).name == "package.json"


@pytest.mark.skipif(not NODE_AVAILABLE, reason="Node.js not available")
def test_linter_discovery_skips_when_no_linter_config(tmp_path: Path):
    source = tmp_path / "src" / "index.ts"
    source.parent.mkdir()
    source.write_text("const value = 1;\n", encoding="utf-8")

    result = discover_runner(tmp_path, source)

    assert result == {
        "runner": None,
        "configPath": None,
        "skipped": True,
        "reason": "no ESLint or oxlint config found",
    }


@pytest.mark.skipif(not NODE_AVAILABLE, reason="Node.js not available")
def test_oxlint_diagnostics_normalize_to_existing_issue_shape():
    result = run_linter_manager_script(
        """
const diagnostics = [
  {
    message: '`debugger` statement is not allowed',
    code: 'eslint(no-debugger)',
    severity: 'error',
    labels: [{ span: { line: 5, column: 1 } }],
  },
];
console.log(JSON.stringify(mod.normalizeOxlintDiagnostics(diagnostics)));
"""
    )

    assert result == [
        {
            "ruleId": "eslint(no-debugger)",
            "severity": "error",
            "message": "`debugger` statement is not allowed",
            "line": 5,
            "column": 1,
            "fixable": False,
        }
    ]
