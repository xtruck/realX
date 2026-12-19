# PyInstaller spec for building a standalone realX Windows package (no Python install required).
# Build: pyinstaller --noconfirm --clean scripts/windows/realx.spec
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files

block_cipher = None
repo_root = Path(SPECPATH).resolve().parents[1]

datas = collect_data_files("realx.web")
datas += [
    (str(repo_root / "scripts" / "windows" / "realX-app.ps1"), "."),
    (str(repo_root / "scripts" / "windows" / "realX-app.cmd"), "."),
    (str(repo_root / "scripts" / "windows" / "Register-realX-Camera.cmd"), "."),
]

binaries = []
mf_dir = repo_root / "native" / "vcam_mf" / "build" / "Release"
for fname in ("realx_vcam_mf.dll", "realx_vcam_register.exe"):
    fpath = mf_dir / fname
    if fpath.exists():
        binaries.append((str(fpath), "vcam_mf"))

a = Analysis(
    [str(repo_root / "src" / "realx" / "cli.py")],
    pathex=[str(repo_root / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=[
        "realx.cloud_rental",
        "realx.hardware",
        "realx.mfcam",
        "realx.server",
        "realx.vcam",
        "realx.vidu",
        "realx.ws",
        "realx.safety.facemesh_consent",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=["pytest", "playwright", "modal", "tkinter"],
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
    upx=False,
    console=True,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="realx",
)
