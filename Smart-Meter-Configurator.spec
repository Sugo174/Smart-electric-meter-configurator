# -*- mode: python ; coding: utf-8 -*-
import os
import runpy
from pathlib import Path

app_constants = runpy.run_path(str(Path(SPECPATH) / "constants.py"))
app_version = app_constants["APP_VERSION"]

build_name = f"Smart-Meter-Configurator-v{app_version}"

internal_key_dir = os.environ.get("EMIS_INTERNAL_KEY_MODULE_DIR")
if internal_key_dir:
    build_name += "-EMIS-Internal"

a = Analysis(
    ['gui.py'],
    pathex=[internal_key_dir] if internal_key_dir else [],
    binaries=[],
    datas=[('app.ico', 'icons'), ('app.png', 'icons'), ('icons', 'icons'), ('images', 'images'), ('verification_template.xlsx', '.'), ('verification_template_single.xlsx', '.')],
    hiddenimports=["_cffi_backend"] + (["_emis_internal_snapshot_key"] if internal_key_dir else []),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=app_constants["APP_EXE_NAME"],
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['app.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name=build_name,
)
