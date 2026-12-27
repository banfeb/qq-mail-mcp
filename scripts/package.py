"""Reproducible, allowlist-only release archives. Run from the development environment."""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from qqmail import __version__
from qqmail.server import _description
from qqmail.tools import SPECS

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "qq-mail"
DIST = ROOT / "dist"


def package_files() -> list[Path]:
    return [
        PLUGIN / "plugin.json",
        PLUGIN / "mcp.json",
        PLUGIN / "pyproject.toml",
        PLUGIN / "uv.lock",
        PLUGIN / "skills" / "qq-mail" / "SKILL.md",
        *sorted((PLUGIN / "src" / "qqmail").glob("*.py")),
    ]


def project_files() -> list[Path]:
    return [
        ROOT / ".agents" / "plugins" / "marketplace.json",
        ROOT / ".github" / "workflows" / "tests.yml",
        ROOT / ".gitignore",
        ROOT / "README.md",
        ROOT / "docs" / "feasibility.md",
        ROOT / "docs" / "testing.md",
        ROOT / "setup.cmd",
        ROOT / "permissions.cmd",
        ROOT / "scripts" / "manage.py",
        ROOT / "scripts" / "package.py",
        ROOT / "scripts" / "smoke.py",
        *sorted((ROOT / "tests").glob("*.py")),
        *package_files(),
    ]


def archive(path: Path, base: Path, files: list[Path]) -> None:
    with ZipFile(path, "w") as target:
        for file in files:
            if file.is_symlink() or not file.resolve().is_relative_to(base) or not file.is_file():
                raise ValueError("Invalid release input")
            name = file.relative_to(base).as_posix()
            data = file.read_bytes()
            if any(p in data for p in (str(ROOT).encode(), str(Path.home()).encode())):
                raise ValueError(f"Local filesystem reference in {name}")
            entry = ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            target.writestr(entry, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    with ZipFile(path) as built:
        assert built.testzip() is None and len(built.namelist()) == len(set(built.namelist()))


def release() -> None:
    manifest = json.loads((PLUGIN / "plugin.json").read_bytes())
    config = tomllib.loads((PLUGIN / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["project"]["version"] == manifest["version"] == __version__
    transport = json.loads((PLUGIN / "mcp.json").read_bytes())["mcpServers"]["qq-mail"]
    assert transport["env"]["UV_PROJECT_ENVIRONMENT"] == "${PLUGIN_DATA}/venv-" + __version__
    assert transport["cwd"] == "${PLUGIN_DATA}"
    assert len(SPECS) == len({spec.name for spec in SPECS})
    DIST.mkdir(exist_ok=True)
    prefix = f"qq-mail-{__version__}"
    bundle = DIST / f"{prefix}.zip"
    plugin = DIST / f"{prefix}-plugin.zip"
    catalog = DIST / f"{prefix}-tools.json"
    archive(bundle, ROOT, project_files())
    archive(plugin, PLUGIN, package_files())
    schemas = [_description(s).model_dump(by_alias=True, exclude_none=True) for s in SPECS]
    catalog.write_text(
        json.dumps({"tools": schemas}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    lines = []
    for path in [bundle, plugin, catalog]:
        lines.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n")
        print(f"{path.name}  {path.stat().st_size} bytes")
    (DIST / "SHA256SUMS.txt").write_text("".join(lines), encoding="ascii", newline="\n")


if __name__ == "__main__":
    release()
