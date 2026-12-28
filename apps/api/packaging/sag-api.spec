import json
import os
import sys
import tomllib
from importlib.metadata import distribution
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_submodules,
    copy_metadata,
)

project_root = Path(SPECPATH).parent

# In a venv based on Conda, _ssl.pyd and the OpenSSL DLLs live in
# different directories. Resolve dependencies from that interpreter before
# searching unrelated installations inherited from the build host.
conda_bin = Path(sys.base_prefix) / "Library" / "bin"
if sys.platform == "win32" and conda_bin.is_dir():
    os.environ["PATH"] = os.pathsep.join((str(conda_bin), os.environ.get("PATH", "")))

# Different AIM commits can share a version. Check the locked source before
# collecting modules, including when PyInstaller is invoked without Electron.
with (project_root / "uv.lock").open("rb") as lock_file:
    packages = tomllib.load(lock_file)["package"]
engine_pin, = (pkg for pkg in packages if pkg["name"] == "aimlab-sag")
engine_dist = distribution("aimlab-sag")
engine_origin = json.loads(engine_dist.read_text("direct_url.json") or "{}")
if engine_dist.version != engine_pin["version"] or engine_origin.get("url") != engine_pin["source"]["url"]:
    raise SystemExit(
        "The installed aimlab-sag version or source differs from apps/api/uv.lock. "
        "Run uv sync --frozen --extra desktop in apps/api before packaging."
    )

# Responses configuration reads this policy file at runtime beside its module.
datas = [
    (str(project_root / "sag_api" / "core" / "responses_thinking.json"), "sag_api/core"),
]
binaries = []
hiddenimports = [
    "aiosqlite",
    "sqlalchemy.dialects.sqlite",
    "sqlalchemy.dialects.sqlite.aiosqlite",
    "tiktoken_ext.openai_public",
]

def is_runtime_submodule(name):
    return ".tests" not in name and not name.startswith("onnxruntime.quantization")


for package in (
    "jieba",
    "lancedb",
    "magika",
    "markitdown",
    "tiktoken",
    "tokenizers",
    "octx",
    "aimlab.sag",
):
    package_datas, package_binaries, package_imports = collect_all(
        package,
        filter_submodules=is_runtime_submodule,
    )
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_imports

# LiteLLM supports many providers and an optional proxy server. SAG only exposes
# OpenAI, Anthropic, and Gemini, so freezing every LiteLLM module would pull
# unrelated server/CLI dependencies into the desktop sidecar.
datas += collect_data_files("litellm")
datas += collect_data_files("certifi")
for package in (
    "litellm.litellm_core_utils",
    "litellm.types",
    "litellm.llms.base_llm",
    "litellm.llms.custom_httpx",
    "litellm.llms.openai",
    "litellm.llms.anthropic",
    "litellm.llms.gemini",
):
    hiddenimports += collect_submodules(package)
hiddenimports += ["litellm.integrations.custom_logger"]

# The application uses MCP clients and FastMCP servers, but not mcp.cli. The CLI
# has optional Typer dependencies and should not become part of the app runtime.
datas += collect_data_files("mcp")
for package in (
    "mcp.client",
    "mcp.server",
    "mcp.shared",
    "mcp.os",
):
    hiddenimports += collect_submodules(package)

for package in (
    "jieba-py",
    "sag-api",
    "aimlab-sag",
    "lancedb",
    "litellm",
    "markitdown",
    "mcp",
    "octx",
):
    datas += copy_metadata(package, recursive=True)

hiddenimports += collect_submodules("sag_api")
hiddenimports += collect_submodules("sag_agent")

a = Analysis(
    [str(project_root / "sag_api" / "desktop.py")],
    pathex=[str(project_root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[str(project_root / "packaging" / "hooks" / "rthook_certificates.py")],
    excludes=[
        "onnxruntime.backend",
        "onnxruntime.quantization",
        "onnxruntime.tools",
        "onnxruntime.transformers",
        "pip",
        "pyarrow.tests",
        "pytest",
        "ruff",
        "setuptools",
        "wheel",
    ],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="sag-api",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    # Electron uses windowsHide and pipes. Preserve stdout/stderr for Uvicorn
    # and report startup errors in the desktop log instead of a modal dialog.
    console=sys.platform == "win32",
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="sag-api",
)
