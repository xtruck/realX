# PyInstaller spec for building a standalone realX.exe (no Python install required for end users).
# Build: pyinstaller scripts/windows/realx.spec
from PyInstaller.utils.hooks import collect_data_files

block_cipher = None
datas = collect_data_files("realx.web")

a = Analysis(
    ["../../src/realx/cli.py"],
    pathex=["../../src"],
    binaries=[],
    datas=datas,
    hiddenimports=["realx.cloud_rental", "realx.server", "realx.vcam"],
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    cipher=block_cipher,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="realx",
    debug=False,
    strip=False,
    upx=True,
    console=True,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=True,
    name="realx",
)
