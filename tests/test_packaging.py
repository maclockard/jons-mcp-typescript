"""Packaging behavior tests."""

import subprocess
import zipfile
from email.parser import Parser
from importlib.metadata import version as metadata_version
from pathlib import Path

import jons_mcp_typescript


def test_pyproject_uses_dynamic_setuptools_scm_version():
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    project_section = pyproject.split("[project]", 1)[1].split("\n[", 1)[0]
    optional_dependencies = pyproject.split("[project.optional-dependencies]", 1)[
        1
    ].split("\n[", 1)[0]

    assert 'dynamic = ["version"]' in project_section
    assert "\nversion =" not in project_section
    assert '"setuptools-scm>=8"' in pyproject
    assert "[tool.setuptools_scm]" in pyproject
    assert 'license-files = ["LICENSE"]' in project_section
    assert '"Topic :: Software Development :: Code Generators"' not in project_section
    assert "\ndev = [" not in optional_dependencies


def test_runtime_version_matches_installed_metadata():
    assert jons_mcp_typescript.__version__ == metadata_version("jons-mcp-typescript")


def test_wheel_includes_daemon_sources_and_excludes_node_modules(tmp_path):
    result = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    wheel_path = next(tmp_path.glob("*.whl"))

    with zipfile.ZipFile(wheel_path) as wheel:
        names = set(wheel.namelist())
        metadata_path = next(
            name for name in names if name.endswith(".dist-info/METADATA")
        )
        metadata = wheel.read(metadata_path).decode("utf-8")

    parsed_metadata = Parser().parsestr(metadata)

    assert "jons_mcp_typescript/daemon/index.js" in names
    assert "jons_mcp_typescript/daemon/prettier-manager.js" in names
    assert "jons_mcp_typescript/daemon/eslint-manager.js" in names
    assert "jons_mcp_typescript/daemon/linter-manager.js" in names
    assert "jons_mcp_typescript/daemon/package.json" in names
    assert not any("node_modules" in name for name in names)
    assert any(name.endswith(".dist-info/licenses/LICENSE") for name in names)

    version_line = next(
        line for line in metadata.splitlines() if line.startswith("Version: ")
    )
    assert version_line.removeprefix("Version: ").strip()
    assert (
        parsed_metadata["Summary"]
        == "Model Context Protocol (MCP) server for TypeScript tooling via vtsls, Prettier, ESLint, and oxlint"
    )
    assert parsed_metadata["License-Expression"] == "MIT"
    assert parsed_metadata.get_all("License-File") == ["LICENSE"]
    assert parsed_metadata.get_all("Provides-Extra") == ["test"]
    assert {
        "Homepage, https://github.com/jonmmease/jons-mcp-typescript",
        "Repository, https://github.com/jonmmease/jons-mcp-typescript",
        "Issues, https://github.com/jonmmease/jons-mcp-typescript/issues",
        "Changelog, https://github.com/jonmmease/jons-mcp-typescript/releases",
    }.issubset(set(parsed_metadata.get_all("Project-URL", [])))
    assert {
        "Environment :: Console",
        "Operating System :: OS Independent",
        "Programming Language :: Python :: 3 :: Only",
        "Topic :: Software Development :: Build Tools",
        "Topic :: Software Development :: Quality Assurance",
    }.issubset(set(parsed_metadata.get_all("Classifier", [])))
