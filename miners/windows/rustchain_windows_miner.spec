# -*- mode: python ; coding: utf-8 -*-
import os


# Tcl/Tk data files for tkinter GUI support. PyInstaller's tkinter hook
# normally collects these, but the bundle must also work on machines where
# the hook is skipped (e.g. cross-builds under Wine), so collect them
# explicitly here.
def _tcl_tk_datas():
    datas = []
    try:
        import tkinter
        tk_root = os.path.dirname(tkinter.__file__)
        tcl_dir = os.path.join(tk_root, "tcl")
        if os.path.isdir(tcl_dir):
            for name in os.listdir(tcl_dir):
                path = os.path.join(tcl_dir, name)
                if os.path.isdir(path):
                    datas.append((path, os.path.join("tcl", name)))
    except Exception:
        pass
    return datas


a = Analysis(
    ['rustchain_windows_miner.py'],
    pathex=[],
    binaries=[],
    datas=_tcl_tk_datas(),
    hiddenimports=[
        'tkinter',
        'tkinter.ttk',
        'tkinter.messagebox',
        'tkinter.scrolledtext',
        'tkinter.filedialog',
        'tkinter.constants',
    ],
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
    a.binaries,
    a.datas,
    [],
    name='rustchain_windows_miner',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
