"""Build the self-contained Windows x64 Portable Green Package (`深渊剧场_绿色便携版.zip`).

Assembles a clean, zero-install `深渊剧场/` directory with:
  - Updated portable launcher (`深渊剧场.exe`) & `使用说明.md`
  - Theater Python scripts, web UI, `tools/`, `deps/`, `codecs/`
  - Minimal portable Python 3.12 x64 runtime (`Theater/python/`)
  - Standalone AbyssMod config (`Theater/config/AbyssMod.cfg`)
  - Custom mod replacements folder (`Theater/mods/放自定义替换图说明.txt`)
  - Live2D Cubism Core runtime (`Theater/packs/runtime/Live2DCubismCore.dll`)
  - Lightweight static Chinese translations (`Theater/packs/Translations/zh_Hans/*.json`)

Explicitly excludes personal state (`state/*`, `assets.json`, `theater.log`),
`bridge/`, and game caches. Self-tests the bundled portable Python before zipping.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

CORE_THEATER_FILES = (
    'main.pyw',
    'library.py',
    'bundles.py',
    'cubism.py',
    'soundbank.py',
    'server.py',
    'pack.py',
    'index.html',
    'theme.css',
    'caption.css',
    'preview.css',
    'ui.js',
    'supplement.json',
)

PYTHON_TOP_FILES = (
    'python.exe',
    'pythonw.exe',
    'python3.dll',
    'python312.dll',
    'vcruntime140.dll',
    'vcruntime140_1.dll',
    'LICENSE.txt',
)

PYTHON_DLL_SKIP_PREFIXES = ('tcl', 'tk', '_tkinter', '_test')
PYTHON_DLL_SKIP_SUFFIXES = ('.ico', '.pdb')

PYTHON_LIB_SKIP_DIRS = {
    'site-packages',
    'test',
    'tests',
    'idlelib',
    'tkinter',
    'turtledemo',
    'ensurepip',
    'venv',
    'lib2to3',
    'pydoc_data',
    '__pycache__',
}

STATIC_TRANS_FILES = ('manifest.json', 'static.json', 'names.json', 'ui_texts.json')

FORBIDDEN_ZIP_SUBSTRINGS = (
    'reader.json',
    'download.json',
    'pack_deps_cache.json',
    'assets.json',
    'theater.log',
    '/bridge/',
    '/Caches/',
    '__pycache__',
)

MODS_README = """深渊剧场 · 自定义替换图与独立 Mod 目录说明
================================================

本目录（Theater\\mods\\）用于存放自定义图片替换或独立版 AbyssMod 资源，
无需安装本体游戏即可直接生效：

1. 直接放入自定义替换图片（支持 .png / .webp / .jpg，递归扫描子目录）：
   - 文件名（不含扩展名，不区分大小写）对应资源 ID，例如：
     * 剧情背景替换：ABG11000A.png
     * 角色头像替换：COMMON_CHARAICON_M_100101000G.png
   - 放入后点击界面刷新或重启深渊剧场即可自动生效。

2. 放入 AbyssMod 汉化/替换包目录结构：
   - 支持直接拖入符合 `mods/<插件名>/cache/zh_Hans/...` 或
     `mods/<插件名>/cache/replacements/...` 结构的目录。

3. 配置文件：
   - 独立版配置文件位于 `Theater\\config\\AbyssMod.cfg`，可自行调整
     去马赛克（DynamicMosaic）、语音连续（VoiceInterruption）、
     Live2D 缩放比例（NovelLive2DScale）以及在线汉化源（CDN）。
"""


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _copy_tree_filtered(src_root: Path, dst_root: Path, skip_dirs: set[str], skip_file_fn=None) -> int:
    count = 0
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        rel_dir = Path(dirpath).relative_to(src_root)
        target_dir = dst_root / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            if fname.endswith(('.pyc', '.pyo')):
                continue
            src_f = Path(dirpath) / fname
            if skip_file_fn and skip_file_fn(src_f):
                continue
            shutil.copy2(src_f, target_dir / fname)
            count += 1
    return count


def _assemble_portable_python(py_src: Path, py_dst: Path) -> int:
    count = 0
    py_dst.mkdir(parents=True, exist_ok=True)
    for fname in PYTHON_TOP_FILES:
        src_f = py_src / fname
        if src_f.is_file():
            _copy_file(src_f, py_dst / fname)
            count += 1

    # DLLs/ (keep _ssl, libssl, libcrypto, _ctypes, libffi, sqlite3, etc.; drop tcl/tk/_test)
    dlls_src = py_src / 'DLLs'
    if dlls_src.is_dir():
        def _skip_dll(p: Path) -> bool:
            low = p.name.lower()
            return low.startswith(PYTHON_DLL_SKIP_PREFIXES) or low.endswith(PYTHON_DLL_SKIP_SUFFIXES)
        count += _copy_tree_filtered(dlls_src, py_dst / 'DLLs', {'__pycache__'}, skip_file_fn=_skip_dll)

    # Lib/ (standard library only, excluding site-packages/test/tkinter/idlelib/etc.)
    lib_src = py_src / 'Lib'
    if lib_src.is_dir():
        count += _copy_tree_filtered(lib_src, py_dst / 'Lib', PYTHON_LIB_SKIP_DIRS)

    return count


def _verify_portable_stage(stage_root: Path) -> None:
    """Self-test the staged portable Python runtime in a clean isolated environment."""
    theater_dir = stage_root / 'Theater'
    py_exe = theater_dir / 'python' / 'python.exe'
    if not py_exe.is_file():
        raise RuntimeError(f'Portable python.exe missing: {py_exe}')

    probe = (
        "import sys, os; from pathlib import Path; "
        "root = Path(sys.argv[1]); "
        "sys.path.insert(0, str(root / 'codecs')); "
        "sys.path.insert(0, str(root / 'deps')); "
        "sys.path.insert(0, str(root)); "
        "import clr, webview, UnityPy, PIL.Image, cridecoder, lz4.block, ssl, urllib.request, winreg, ctypes; "
        "import pack, bundles, cubism, soundbank, server, library; "
        "print('PORTABLE_IMPORTS_OK', sys.executable, len(sys.modules))"
    )
    env = {
        'SYSTEMROOT': os.environ.get('SYSTEMROOT', r'C:\Windows'),
        'WINDIR': os.environ.get('WINDIR', r'C:\Windows'),
        'TEMP': os.environ.get('TEMP', ''),
        'TMP': os.environ.get('TMP', ''),
        'PATH': os.environ.get('SYSTEMROOT', r'C:\Windows') + r'\System32;' + os.environ.get('SYSTEMROOT', r'C:\Windows'),
        'LOCALAPPDATA': os.environ.get('LOCALAPPDATA', ''),
        'USERPROFILE': os.environ.get('USERPROFILE', ''),
    }
    res = subprocess.run(
        [str(py_exe), '-X', 'utf8', '-E', '-s', '-B', '-c', probe, str(theater_dir)],
        cwd=str(theater_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if res.returncode != 0 or 'PORTABLE_IMPORTS_OK' not in res.stdout:
        raise RuntimeError(
            f'Portable Python import self-test failed (rc={res.returncode}):\n'
            f'STDOUT: {res.stdout}\nSTDERR: {res.stderr}'
        )
    print('[self-test]', res.stdout.strip())


def build_portable(
    game_dir: Path,
    theater_src: Path,
    dest_zip: Path,
    python_dir: Path,
) -> dict[str, int | str]:
    launcher_src = game_dir / '深渊剧场.exe'
    if not launcher_src.is_file():
        raise FileNotFoundError(f'Missing portable launcher: {launcher_src}')

    readme_src = theater_src / '使用说明.md'
    if not readme_src.is_file():
        readme_src = game_dir / 'Theater' / '使用说明.md'

    cfg_src = game_dir / 'BepInEx' / 'config' / 'AbyssMod.cfg'
    cubism_src = game_dir / 'ドットアビスX_Data' / 'Plugins' / 'x86_64' / 'Live2DCubismCore.dll'
    trans_src = game_dir / 'BepInEx' / 'plugins' / 'AbyssMod' / 'cache' / 'zh_Hans'

    with tempfile.TemporaryDirectory(prefix='dotabyss_portable_stage_') as td:
        stage = Path(td) / '深渊剧场'
        t_dst = stage / 'Theater'
        t_dst.mkdir(parents=True, exist_ok=True)

        # 1) Root launcher & readme
        _copy_file(launcher_src, stage / '深渊剧场.exe')
        if readme_src.is_file():
            _copy_file(readme_src, stage / '使用说明.md')

        # 2) Core Theater scripts & web UI
        for fname in CORE_THEATER_FILES:
            src_f = theater_src / fname
            if not src_f.is_file():
                raise FileNotFoundError(f'Missing core Theater file: {src_f}')
            _copy_file(src_f, t_dst / fname)

        bridge = theater_src / 'bridge' / 'TheaterBridge.dll'
        if bridge.is_file():
            _copy_file(bridge, t_dst / 'bridge' / bridge.name)

        # 3) Theater/tools (exclude build_portable.py & __pycache__)
        tools_src = theater_src / 'tools'
        if tools_src.is_dir():
            _copy_tree_filtered(
                tools_src,
                t_dst / 'tools',
                {'__pycache__'},
                skip_file_fn=lambda p: p.name == 'build_portable.py',
            )

        # 4) deps/ & codecs/
        for sub in ('deps', 'codecs'):
            src_sub = theater_src / sub
            if not src_sub.is_dir():
                src_sub = game_dir / 'Theater' / sub
            if not src_sub.is_dir():
                raise FileNotFoundError(f'Missing Theater/{sub}: {src_sub}')
            _copy_tree_filtered(src_sub, t_dst / sub, {'__pycache__'})

        # 5) Portable Python 3.12 x64 runtime
        py_files = _assemble_portable_python(python_dir, t_dst / 'python')
        print(f'[stage] Assembled portable Python ({py_files} files) from {python_dir}')

        # 6) Standalone AbyssMod config
        if cfg_src.is_file():
            _copy_file(cfg_src, t_dst / 'config' / 'AbyssMod.cfg')
        else:
            print(f'[warn] AbyssMod.cfg not found at {cfg_src}')

        # 7) Custom mods folder + guide
        mods_dir = t_dst / 'mods'
        mods_dir.mkdir(parents=True, exist_ok=True)
        (mods_dir / '放自定义替换图说明.txt').write_text(MODS_README, encoding='utf-8')

        # 8) Live2D Cubism Core DLL
        if cubism_src.is_file():
            _copy_file(cubism_src, t_dst / 'packs' / 'runtime' / 'Live2DCubismCore.dll')
        else:
            raise FileNotFoundError(f'Missing Live2DCubismCore.dll: {cubism_src}')

        # 9) Lightweight static Chinese translations only (no individual novels)
        if trans_src.is_dir():
            for fname in STATIC_TRANS_FILES:
                sf = trans_src / fname
                if sf.is_file():
                    _copy_file(sf, t_dst / 'packs' / 'Translations' / 'zh_Hans' / fname)

        # 10) Self-test bundled portable Python imports before archiving
        _verify_portable_stage(stage)

        # 11) Pack atomically into dest_zip
        dest_zip.parent.mkdir(parents=True, exist_ok=True)
        tmp_zip = dest_zip.with_suffix('.zip.tmp')
        file_count = 0
        raw_bytes = 0
        try:
            with zipfile.ZipFile(tmp_zip, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
                all_files = sorted(p for p in stage.rglob('*') if p.is_file())
                for fpath in all_files:
                    arc = fpath.relative_to(stage.parent).as_posix()
                    for bad in FORBIDDEN_ZIP_SUBSTRINGS:
                        if bad in arc:
                            raise RuntimeError(f'Forbidden file leaked into stage: {arc}')
                    st = fpath.stat()
                    raw_bytes += st.st_size
                    dt = datetime.fromtimestamp(st.st_mtime)
                    zinfo = zipfile.ZipInfo(
                        filename=arc,
                        date_time=(max(1980, dt.year), dt.month, dt.day, dt.hour, dt.minute, dt.second),
                    )
                    zinfo.compress_type = zipfile.ZIP_DEFLATED
                    zinfo.external_attr = 0o100644 << 16
                    with fpath.open('rb') as fin, zf.open(zinfo, 'w') as fout:
                        shutil.copyfileobj(fin, fout, length=1024 * 1024)
                    file_count += 1
            tmp_zip.replace(dest_zip)
        except BaseException:
            tmp_zip.unlink(missing_ok=True)
            raise

    zip_bytes = dest_zip.stat().st_size
    print(
        f'[done] Built {dest_zip}\n'
        f'       files={file_count}, unzipped={raw_bytes / 1048576:.2f} MB, zipped={zip_bytes / 1048576:.2f} MB'
    )
    return {
        'path': str(dest_zip),
        'fileCount': file_count,
        'unzippedBytes': raw_bytes,
        'zipBytes': zip_bytes,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description='Build Dot Abyss Theater Portable Green Package (.zip)')
    parser.add_argument('--game-dir', default=r'D:\Games\dotabyss_x_cl', help='Installed game root directory')
    parser.add_argument('--theater-src', default=r'D:\Games\dotabyss_x_cl\Theater', help='Deployed Theater source dir')
    parser.add_argument('--dest', default=r'D:\Games\dotabyss_x_cl\深渊剧场_绿色便携版.zip', help='Output ZIP path')
    parser.add_argument('--python-dir', default=str(Path(sys.executable).parent), help='Python 3.12 x64 source dir')
    args = parser.parse_args()
    build_portable(
        game_dir=Path(args.game_dir),
        theater_src=Path(args.theater_src),
        dest_zip=Path(args.dest),
        python_dir=Path(args.python_dir),
    )


if __name__ == '__main__':
    main()
