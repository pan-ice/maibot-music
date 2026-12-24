"""在临时目录打包并验证音乐插件，运行方式为 python -I -B .github/scripts/check_package.py。"""

from contextlib import chdir
from importlib import import_module
from importlib.metadata import version
from maibot_sdk import MaiBotPlugin
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, Set
from zipfile import ZIP_DEFLATED, ZipFile

import json
import re
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "maibot-music"
REQUIRED = {
    "LICENSE", "README.md", "__init__.py", "plugin.py", "_manifest.json", "config.example.toml",
    "webui.json", "webui.html", "icon-square.png", "docs/credential-refresh.md",
}


def build_package(archive: Path) -> Set[str]:
    """仅打包 Git 跟踪的运行时代码、资源和说明，排除本地配置、测试和 CI 文件。"""
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode("utf-8").split("\0")
    files = {
        name for name in tracked if name in REQUIRED or ("/" not in name and name.endswith(".py"))
        or (name.startswith("docs/") and name.endswith(".md"))
    }
    if missing := REQUIRED - files:
        raise ValueError(f"必要文件未纳入版本控制：{sorted(missing)}")
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as package:
        for name in sorted(files):
            source = ROOT / name
            if source.resolve() != source or not source.is_file() or not source.stat().st_size:
                raise ValueError(f"文件缺失、为空或是链接：{name}")
            package.write(source, f"{PACKAGE}/{name}")
    return files


def check_installation(directory: Path, files: Set[str]) -> None:
    root = directory / PACKAGE
    manifest = json.loads((root / "_manifest.json").read_text(encoding="utf-8"))
    if (
        manifest["manifest_version"] != 2 or manifest["id"] != "github.pan-ice.music"
        or manifest["plugin_type"] != "media"
    ):
        raise ValueError("插件清单格式、插件 ID 或类型不正确")
    for item in manifest["dependencies"]:
        if item["type"] != "python_package" or version(item["name"]) not in SpecifierSet(item["version_spec"]):
            raise ValueError(f"依赖声明与安装环境不符：{item['name']}")

    icon = manifest["display"]["icon"]
    webui = json.loads((root / "webui.json").read_text(encoding="utf-8"))
    if icon["type"] != "local" or icon["value"] not in files or not icon["value"].endswith(".png"):
        raise ValueError("插件清单引用的本地图标未打包")
    if webui["schema_version"] != 2 or not webui["pages"] or any(
        page["entry"] not in files or not page["entry"].endswith(".html") for page in webui["pages"]
    ):
        raise ValueError("控制台声明或页面入口无效")

    # 只从解压后的目录加载插件，不启动宿主、访问平台或读取用户配置。
    with chdir(directory):
        sys.path.insert(0, str(directory))
        try:
            plugin = import_module(f"{PACKAGE}.plugin").create_plugin()
        finally:
            sys.path.pop(0)
    if not isinstance(plugin, MaiBotPlugin):
        raise TypeError("create_plugin() 必须返回 MaiBotPlugin 实例")
    template = tomllib.loads((root / "config.example.toml").read_text(encoding="utf-8"))
    plugin.config_model.model_validate(template)
    config_version = plugin.config_model().plugin.config_version
    if template["plugin"]["config_version"] != config_version:
        raise ValueError("配置模板与配置模型的 config_version 不一致")
    check_versions(manifest, config_version, (root / "README.md").read_text(encoding="utf-8"))
    print(f"安装包检查通过，插件 {manifest['version']}，配置 {config_version}，共 {len(files)} 个文件")


def check_versions(manifest: Dict[str, Any], config_version: str, readme: str) -> None:
    plugin_version = manifest["version"]
    for value in (plugin_version, config_version):
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
            raise ValueError(f"应使用三段式版本号：{value}")
    declarations = [f"当前插件版本为 **{plugin_version}**", f"`plugin.config_version` 为 **{config_version}**"]
    for key, label in (("host_application", "MaiBot"), ("sdk", "插件 SDK")):
        low, high = manifest[key]["min_version"], manifest[key]["max_version"]
        if Version(low) > Version(high):
            raise ValueError(f"{label} 版本范围无效")
        if key == "sdk" and not Version(low) <= Version(version("maibot-plugin-sdk")) <= Version(high):
            raise ValueError("当前测试 SDK 不在插件声明的兼容范围内")
        declarations.append(f"{label} **{low} 至 {high}**")
    for declaration in declarations:
        if declaration not in readme:
            raise ValueError(f"README.md 缺少对应版本声明：{declaration}")


def main() -> None:
    with TemporaryDirectory(prefix="music-package-") as temporary:
        directory = Path(temporary)
        archive = directory / "plugin.zip"
        files = build_package(archive)
        with ZipFile(archive) as package:
            if sorted(package.namelist()) != sorted(f"{PACKAGE}/{name}" for name in files):
                raise ValueError("ZIP 目录布局或文件清单不正确")
            package.extractall(directory)
        for name in files:
            if (directory / PACKAGE / name).read_bytes() != (ROOT / name).read_bytes():
                raise ValueError(f"打包前后文件内容不一致：{name}")
        check_installation(directory, files)


if __name__ == "__main__":
    main()
