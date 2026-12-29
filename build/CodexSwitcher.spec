# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller 打包规范（Windows x64 精简 onedir 模式，仅含原生 Edge WebView2 运行时）
用法：在仓库根目录执行 `python -m PyInstaller build/CodexSwitcher.spec --noconfirm`
"""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).parent

# 仅收集 Windows WebView2 必需数据与动态库，避免打包 Qt / GTK 等无关重型框架
wv_datas = collect_data_files("webview", excludes=["**/*.pyc", "**/__pycache__/*"])
wv_binaries = collect_dynamic_libs("webview")
for pkg in ("clr_loader", "pythonnet"):
    try:
        wv_datas += collect_data_files(pkg)
        wv_binaries += collect_dynamic_libs(pkg)
    except Exception:
        pass

extra_datas = [
    (str(ROOT / "ui" / "index.html"), "ui"),
    (str(ROOT / "assets" / "icon.ico"), "assets"),
]

hidden_imports = [
    "extensions_core",
    "local_proxy",
    "tray_win32",
    "webview",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "bottle",
    "proxy_tools",
    "clr",
]
for pkg in ("clr_loader", "pythonnet"):
    try:
        hidden_imports += collect_submodules(pkg)
    except Exception:
        pass

excludes = [
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "qtpy",
    "gi",
    "wx",
    "gtk",
    "objc",
    "Foundation",
    "AppKit",
    "WebKit",
    "webview.platforms.qt",
    "webview.platforms.gtk",
    "webview.platforms.cocoa",
    "webview.platforms.android",
    "tkinter",
    "unittest",
    "test",
    "matplotlib",
    "numpy",
    "scipy",
    "pandas",
    "PIL",
    "IPython",
    "torch",
    "cv2",
]

a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
    binaries=wv_binaries,
    datas=wv_datas + extra_datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CodexSwitcher",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "assets" / "icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CodexSwitcher",
)
