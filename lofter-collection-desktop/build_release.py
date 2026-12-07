"""在 Windows 上构建和验证 LOFTER 合集便携版。"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from playwright.sync_api import sync_playwright

APP_NAME = "LOFTER 合集"
PROJECT = Path(__file__).resolve().parent


def _include_source_and_notices(app_dir: Path) -> None:
    # Keep licensing material and buildable application sources beside the bundle.
    target = app_dir / "_internal" / "source-and-notices"
    target.mkdir()
    sources = [
        PROJECT / name for name in (
            "desktop.py", "collection_app.py", "config.py", "verify_package.py",
            "build_release.py", "requirements.txt", "README.md", "app.ico", "使用说明.txt",
        )
    ]
    sources.extend((PROJECT / "downloader").glob("*.py"))
    sources.extend(path for path in (PROJECT / "web" / "collection").iterdir() if path.is_file())
    for path in sources:
        local = target / "project" / path.relative_to(PROJECT)
        local.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, local)

    deps = {
        "Flask", "Werkzeug", "blinker", "click", "itsdangerous", "Jinja2", "MarkupSafe",
        "playwright", "greenlet", "pyee", "beautifulsoup4", "soupsieve", "lxml", "httpx",
        "httpcore", "anyio", "h11", "idna", "certifi", "markdownify", "six", "EbookLib",
        "Pillow", "typing-extensions", "PyInstaller",
    }
    versions = []
    for name in sorted(deps, key=str.lower):
        distribution = metadata.distribution(name)
        versions.append(f"{distribution.metadata['Name']}=={distribution.version}")
        for file in distribution.files or ():
            is_notice = (
                "licenses" in file.parts
                or file.name.upper().startswith(("LICENSE", "NOTICE", "COPYING"))
            )
            is_epub_source = name == "EbookLib" and file.parts[0] == "ebooklib" and file.suffix == ".py"
            if not is_notice and not is_epub_source:
                continue
            path = Path(distribution.locate_file(file))
            if path.is_file():
                copy_to = target / name / (Path(*file.parts) if is_epub_source else file.name)
                copy_to.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, copy_to)
    python_notice = Path(sys.base_prefix) / "LICENSE.txt"
    if python_notice.is_file():
        shutil.copyfile(python_notice, target / "Python-LICENSE.txt")
    (target / "bundled-versions.txt").write_text(
        f"Python {sys.version.split()[0]}\n" + "\n".join(versions) +
        "\n\nChromium source: https://chromium.googlesource.com/chromium/src/\n"
        "Chromium component notices are available at chrome://credits in the bundled browser.\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    work = args.work.resolve()
    output = args.output.resolve()
    work.mkdir(parents=True)
    output.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = Path(playwright.chromium.executable_path)
    if not browser.is_file():
        raise SystemExit("请先运行 python -m playwright install chromium")
    chromium = browser.parent.parent

    subprocess.run(
        [
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--onedir", "--windowed",
            "--name", APP_NAME, "--icon", str(PROJECT / "app.ico"),
            "--distpath", str(work / "dist"), "--workpath", str(work / "build"),
            "--specpath", str(work), "--exclude-module", "tkinter",
            "--add-data", f"{PROJECT / 'web' / 'collection'};web/collection",
            "--add-data", f"{chromium};browsers/{chromium.name}",
            str(PROJECT / "desktop.py"),
        ],
        cwd=PROJECT,
        check=True,
    )
    app_dir = work / "dist" / APP_NAME
    (app_dir / "使用说明.txt").write_text(
        (PROJECT / "使用说明.txt").read_text(encoding="utf-8"), encoding="utf-8-sig"
    )
    _include_source_and_notices(app_dir)
    temp_output = output.with_suffix(".zip.partial")
    with ZipFile(temp_output, "w", ZIP_DEFLATED, compresslevel=4) as archive:
        for path in sorted(app_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(app_dir.parent))

    verify_dir = work / "验证解压"
    with ZipFile(temp_output) as archive:
        archive.extractall(verify_dir)
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() not in {"PYTHONPATH", "PYTHONHOME", "PLAYWRIGHT_BROWSERS_PATH", "PLAYWRIGHT_NODEJS_PATH"}
    }
    system_root = Path(os.environ["SystemRoot"])
    env["PATH"] = os.pathsep.join((str(system_root / "System32"), str(system_root)))
    env["LOFTER_DESKTOP_DATA_DIR"] = str(work / "verify-data")
    subprocess.run(
        [str(verify_dir / APP_NAME / (APP_NAME + ".exe")), "--verify-package"],
        cwd=verify_dir,
        env=env,
        timeout=120,
        check=True,
    )
    temp_output.replace(output)
    print(f"Verified portable ZIP: {output}", flush=True)


if __name__ == "__main__":
    main()
