"""Build the installable AstrBot ZIP, keeping the v0.7.7 package layout."""

import argparse
import io
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
ROOT_FILES = (
    "ARCHITECTURE.md", "CHANGELOG.md", "README.md", "_conf_schema.json",
    "logo.png", "main.py", "metadata.yaml", "requirements.txt", "admin-guide.md", "user-guide.md",
)
VIEW_FILES = tuple(
    f"views/diary-book/{name}" for name in (
        "index.html", "app.js", "style.css", "share-editor.js", "share-layout.js", "share.css",
    )
)
MAX_ZIP_BYTES = 16 * 1024 * 1024


def check_readmes(version):
    full = (ROOT / "docs/README.md").read_text(encoding="utf-8")
    short = (ROOT / "README.md").read_text(encoding="utf-8")
    version_line = re.search(r"^> 当前插件版本 .*", full, re.MULTILINE)
    expected = f"> 当前插件版本 **{version}**"
    if not version_line or not version_line[0].startswith(expected) or version_line[0] not in short.splitlines():
        raise ValueError("metadata.yaml and both README version summaries must match")
    for heading in ("更新说明", "🤝 共建者招募"):
        label = f"## {heading}\n"
        for document in (full, short):
            if document.count(label) != 1:
                raise ValueError(f"Expected one {heading} section in each README")
        full_section = full.split(label, 1)[1].split("\n## ", 1)[0].strip()
        short_section = short.split(label, 1)[1].split("\n## ", 1)[0].strip()
        if heading == "更新说明" and version not in full_section:
            raise ValueError("README update notes do not mention the current version")
        if short_section != full_section:
            raise ValueError(f"Sync {heading} from docs/README.md into README.md")


def check_repository_archive(names):
    # AstrBot may install the default branch archive directly from GitHub.
    archive = subprocess.check_output(["git", "archive", "--format=zip", "HEAD"], cwd=ROOT)
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        source_names = {entry.filename for entry in source.infolist() if not entry.is_dir()}
    if source_names != names:
        raise ValueError(f"Git archive and release ZIP disagree: {sorted(source_names ^ names)}")


def build(output_dir, tag, check_source):
    metadata = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))
    name = metadata["name"]
    version = metadata["version"]
    if name != "astrbot_plugin_memory_diary" or not re.fullmatch(r"v\d+\.\d+\.\d+", version):
        raise ValueError("Invalid plugin identity or release version in metadata.yaml")
    check_readmes(version)
    if tag and (tag != version or not (ROOT / f"RELEASE_NOTES_{tag}.md").is_file()):
        raise ValueError("The tag, metadata.yaml version and release notes must match")
    if tag:
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        if not re.search(rf"^## \[{re.escape(tag)}\]", changelog, re.MULTILINE):
            raise ValueError(f"Missing CHANGELOG.md entry for {tag}")

    files = [ROOT / n for n in (*ROOT_FILES, *VIEW_FILES, ".astrbot-plugin/i18n/zh-CN.json")]
    for folder in ("adapter", "memory_diary"):
        sources = sorted((ROOT / folder).glob("*.py"))
        if ROOT / folder / "__init__.py" not in sources:
            raise ValueError(f"Missing runtime package: {folder}")
        files.extend(sources)

    if check_source:
        check_repository_archive({path.relative_to(ROOT).as_posix() for path in files})

    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"{name}_{version}.zip"
    with tempfile.TemporaryDirectory(dir=output_dir) as tmp:
        candidate = Path(tmp) / target.name
        with zipfile.ZipFile(candidate, "w") as archive:
            for path in files:
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"Missing or invalid runtime file: {path}")
                relative = path.relative_to(ROOT).as_posix()
                entry = zipfile.ZipInfo(f"{name}/{relative}")
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                archive.writestr(entry, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
        if candidate.stat().st_size > MAX_ZIP_BYTES:
            raise ValueError("Package exceeds the AstrBot marketplace ZIP limit (16 MiB)")
        with zipfile.ZipFile(candidate) as archive:
            if archive.testzip() is not None or len(archive.namelist()) != len(files):
                raise ValueError("Release ZIP verification failed")
        os.replace(candidate, target)
    print(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    parser.add_argument("--tag", help="Verify the pushed release tag and release notes")
    parser.add_argument("--check-source", action="store_true", help="Compare package files with git archive HEAD")
    args = parser.parse_args()
    build(args.output_dir, args.tag, args.check_source)
