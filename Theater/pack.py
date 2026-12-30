"""Export & import standalone `.dabpack` resource packs for Dot Abyss Theater.

A `.dabpack` file is a standard ZIP archive (`format: "dabpack-v1"`) containing:
  - manifest.json                  (ZIP_DEFLATED) Pack metadata, contents, and stats
  - bundles/<h1>/<h2>/<file>       (ZIP_STORED)   Deduplicated UnityFS `__data` and `bgm*.awb_*` bundles
  - master/<name>.dat              (ZIP_DEFLATED) MasterData `.dat` tables
  - translations/<lang>/...        (ZIP_DEFLATED) AbyssMod static + novel translation JSON files
  - runtime/Live2DCubismCore.dll   (ZIP_STORED)   Live2D Cubism Core runtime DLL

Imported packs unpack into `<pack_root>/` (`Caches/`, `Master/`, `Translations/`,
`runtime/`, `installed.json`), allowing Dot Abyss Theater to run standalone with
full Live2D (including VolumeProfile HDR Bloom and EffectObject SE), voices, BGM,
portraits, backdrops, and Chinese translations even on PCs without the game installed.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
import gc
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import threading
import time
import uuid
import zipfile
import zlib
from typing import Any, Callable, Iterable

PACK_FORMAT = 'dabpack-v1'
PACK_EXT = '.dabpack'
INSTALLED_VERSION = 1
_COPY_CHUNK = 1024 * 1024  # 1 MiB streaming chunks for smooth progress/cancel
_ALLOWED_ZIP_ROOTS = ('manifest.json', 'bundles/', 'master/', 'translations/', 'runtime/')
_AVATAR_PREFIXES = ('M_', 'L_', 'S_', '')

DEFAULT_OPTIONS: dict[str, Any] = {
    'include_trans': True,
    'include_master': True,
    'include_cubism': True,
    'include_shared_bgs': False,
    'language': 'zh_Hans',
    'split_mb': 0,
}


class PackError(Exception):
    """Raised when a `.dabpack` archive is invalid, unsafe, or cannot be processed."""


class PackCancelled(PackError):
    """Raised when an export or import operation is cancelled via `cancel_event`."""


def _normalize_dirs(paths: Path | str | Iterable[Path | str] | None) -> list[Path]:
    if paths is None:
        return []
    if isinstance(paths, (str, Path)):
        p = Path(paths)
        return [p] if str(p).strip() else []
    out: list[Path] = []
    for item in paths:
        if item is None:
            continue
        p = Path(item)
        if str(p).strip():
            out.append(p)
    return out


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), 'utf-8')
    tmp.replace(path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        val = json.loads(path.read_text('utf-8-sig'))
        return val if isinstance(val, dict) else {}
    except (OSError, ValueError):
        return {}


def _preferred(choices: Iterable[str], art: str) -> str:
    items = list(choices)
    for suffix in (art, art[:6] + '000', art[:6]):
        if not suffix:
            continue
        hits = [k for k in items if k.startswith(suffix)]
        if hits:
            return min(hits, key=lambda k: (not k.endswith('G'), k))
    return ''


def _icon(avatars: dict[str, Path], art: str) -> str:
    for prefix in _AVATAR_PREFIXES:
        stripped = [k[len(prefix):] for k in avatars if k.startswith(prefix)]
        best = _preferred(stripped, art)
        if best:
            return prefix + best
    return ''


def _make_root_prefixes(roots: list[Path]) -> tuple[list[tuple[str, int]], list[Path]]:
    """Precompute fast normalized string prefixes + resolved Paths for zero-syscall `_rel_cache_key`."""
    prefixes: list[tuple[str, int]] = []
    seen_pfx: set[str] = set()
    resolved_roots: list[Path] = []
    for r in roots:
        raw_s = os.path.normcase(os.path.normpath(str(r))).rstrip('/\\') + os.sep
        if raw_s not in seen_pfx:
            seen_pfx.add(raw_s)
            prefixes.append((raw_s, len(raw_s)))
        try:
            rr = r.resolve()
        except OSError:
            rr = r
        resolved_roots.append(rr)
        res_s = os.path.normcase(os.path.normpath(str(rr))).rstrip('/\\') + os.sep
        if res_s not in seen_pfx:
            seen_pfx.add(res_s)
            prefixes.append((res_s, len(res_s)))
    return prefixes, resolved_roots


def _rel_cache_key(
    abs_path: Path,
    root_prefixes: list[tuple[str, int]],
    resolved_roots: list[Path],
) -> str:
    """Compute canonical POSIX cache key `<hash1>/<hash2>/<filename>` relative to cache roots."""
    raw_str = str(abs_path)
    norm_str = os.path.normcase(raw_str)
    for pfx, plen in root_prefixes:
        if norm_str.startswith(pfx):
            rel = raw_str[plen:].replace('\\', '/').lstrip('/')
            if rel and '/' in rel:
                return rel
    # Slow fallback (e.g. unnormalized `..` or symlinks)
    try:
        resolved = abs_path.resolve()
    except OSError:
        resolved = abs_path
    for root in resolved_roots:
        try:
            rel = resolved.relative_to(root).as_posix()
            if rel and '/' in rel:
                return rel
        except ValueError:
            continue
    parts = abs_path.parts
    if len(parts) >= 3:
        return '/'.join(parts[-3:]).replace('\\', '/')
    return abs_path.name


def _safe_zip_member(raw_name: str, is_dir: bool = False) -> str:
    """Validate a ZIP member path against zip-slip, absolute paths, and drive letters.

    Returns the normalized POSIX path (no trailing slash for files) or raises `PackError`.
    """
    if not raw_name or '\x00' in raw_name:
        raise PackError(f'Unsafe archive path: {raw_name!r}')
    if '\\' in raw_name:
        raise PackError(f'Backslash not permitted in archive path: {raw_name!r}')
    if raw_name.startswith('/'):
        raise PackError(f'Absolute archive path rejected: {raw_name!r}')
    trimmed = raw_name.rstrip('/') if is_dir else raw_name
    if not trimmed:
        raise PackError(f'Empty archive path: {raw_name!r}')
    segments = trimmed.split('/')
    for seg in segments:
        if seg in ('', '.', '..'):
            raise PackError(f'Path traversal segment rejected: {raw_name!r}')
        if ':' in seg:
            raise PackError(f'Drive/colon character rejected in archive path: {raw_name!r}')
        if any(ord(ch) < 32 for ch in seg):
            raise PackError(f'Control character rejected in archive path: {raw_name!r}')
    if not is_dir:
        if not (trimmed == 'manifest.json' or any(trimmed.startswith(p) for p in _ALLOWED_ZIP_ROOTS[1:])):
            raise PackError(f'Unexpected top-level archive path: {raw_name!r}')
    return trimmed


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == 0o120000


def _validate_zip_members(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """Validate every member in `zf` against zip-slip, symlinks, and disallowed prefixes."""
    infos = zf.infolist()
    seen: set[str] = set()
    for info in infos:
        if _is_zip_symlink(info):
            raise PackError(f'Symlink entry rejected in archive: {info.filename!r}')
        norm = _safe_zip_member(info.filename, is_dir=info.is_dir())
        if not info.is_dir():
            if norm in seen:
                raise PackError(f'Duplicate archive entry rejected: {norm!r}')
            seen.add(norm)
    return infos


def _safe_target_path(base_dir: Path, rel_posix: str) -> Path:
    """Resolve `base_dir / rel_posix` and ensure it cannot escape `base_dir`."""
    base_res = base_dir.resolve()
    parts = [p for p in rel_posix.split('/') if p]
    if not parts or any(p in ('.', '..') or ':' in p or '\\' in p for p in parts):
        raise PackError(f'Unsafe extraction path: {rel_posix!r}')
    target = (base_res.joinpath(*parts)).resolve()
    if not target.is_relative_to(base_res):
        raise PackError(f'Extraction path escapes target root: {rel_posix!r}')
    return target


_DEPS_CACHE_VERSION = 1
_DEPS_CACHE_LOCK = threading.Lock()
_DEPS_CACHE_LOADED = False
_DEPS_STORY_CACHE: dict[str, list[Any]] = {}
_DEPS_L2D_CACHE: dict[str, list[Any]] = {}
_DEPS_CACHE_DIRTY = False
_STORY_NAME_RE = re.compile(rb'((?:hmr|hmn|men|mas|evs)_[0-9a-z]{6,20})', re.I)


def _deps_cache_path() -> Path:
    return Path(__file__).resolve().parent / 'state' / 'pack_deps_cache.json'


def _ensure_deps_cache_loaded() -> None:
    global _DEPS_CACHE_LOADED
    if _DEPS_CACHE_LOADED:
        return
    with _DEPS_CACHE_LOCK:
        if _DEPS_CACHE_LOADED:
            return
        data = _read_json(_deps_cache_path())
        if data.get('_v') == _DEPS_CACHE_VERSION:
            stories = data.get('stories')
            l2ds = data.get('l2ds')
            if isinstance(stories, dict):
                _DEPS_STORY_CACHE.update(stories)
            if isinstance(l2ds, dict):
                _DEPS_L2D_CACHE.update(l2ds)
        _DEPS_CACHE_LOADED = True


def _flush_deps_cache() -> None:
    global _DEPS_CACHE_DIRTY
    with _DEPS_CACHE_LOCK:
        if not _DEPS_CACHE_DIRTY:
            return
        payload = {
            '_v': _DEPS_CACHE_VERSION,
            'stories': dict(_DEPS_STORY_CACHE),
            'l2ds': dict(_DEPS_L2D_CACHE),
        }
        _DEPS_CACHE_DIRTY = False
    try:
        p = _deps_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(',', ':')), 'utf-8')
        tmp.replace(p)
    except OSError:
        logging.debug('Cannot write pack_deps_cache.json', exc_info=True)


def _fast_story_text(path: Path) -> str | None:
    """Extract Unity TextAsset script directly from LZ4 first_blocks (~17x faster than UnityPy)."""
    try:
        from bundles import first_blocks
        raw = first_blocks(path)
    except Exception:
        return None
    m = _STORY_NAME_RE.search(raw)
    if not m:
        return None
    name_bytes = m.group(1)
    pat = struct.pack('<I', len(name_bytes)) + name_bytes
    pos = raw.find(pat)
    while pos != -1:
        after_name = (pos + 4 + len(name_bytes) + 3) & ~3
        if after_name + 4 <= len(raw):
            slen = struct.unpack_from('<I', raw, after_name)[0]
            if 20 <= slen <= len(raw) - (after_name + 4):
                cand = raw[after_name + 4:after_name + 4 + slen]
                low = cand.lower()
                if b',' in cand and (b'message' in low or b'bg,' in low or b'l2d' in low):
                    return cand.decode('utf-8', 'replace')
        pos = raw.find(pat, pos + 1)
    return None


def _parse_story_deps_uncached(path: Path) -> dict[str, Any]:
    from tools.scenario import load_script_text, parse_script

    text = _fast_story_text(path)
    if text is None:
        text = load_script_text(path)
    if not text:
        return {
            'bgs': (), 'arts': (), 'l2ds': (),
            'voices': (), 'bgvs': (), 'se': (), 'bgms': (),
            'dot_stage': False,
        }
    parsed = parse_script(text)
    se_set = {
        str(ev[1]).strip().lower()
        for ev in parsed.get('ev', ())
        if ev and ev[0] == 'se' and len(ev) > 1 and ev[1]
    }
    return {
        'bgs': tuple(sorted({str(b).strip().upper() for b in parsed.get('bgs', ()) if b})),
        'arts': tuple(sorted({str(a).strip().upper() for a in parsed.get('arts', ()) if a})),
        'l2ds': tuple(sorted({str(m).strip() for m in parsed.get('l2ds', ()) if m})),
        'voices': tuple(sorted({str(v).strip().lower() for v in parsed.get('voices', ()) if v})),
        'bgvs': tuple(sorted({str(v).strip().lower() for v in parsed.get('bgvs', ()) if v})),
        'se': tuple(sorted(se_set)),
        'bgms': tuple(sorted({str(b).strip().lower() for b in parsed.get('bgms', ()) if b})),
        'dot_stage': bool(parsed.get('dot_stage', False)),
    }


def _parse_story_deps(story_path: Path, rel_key: str = '') -> dict[str, Any]:
    global _DEPS_CACHE_DIRTY
    _ensure_deps_cache_loaded()
    st = story_path.stat()
    ckey = rel_key or str(story_path)
    with _DEPS_CACHE_LOCK:
        hit = _DEPS_STORY_CACHE.get(ckey)
        if hit and len(hit) == 3 and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return hit[2]
    deps = _parse_story_deps_uncached(story_path)
    serializable = {
        'bgs': list(deps['bgs']),
        'arts': list(deps['arts']),
        'l2ds': list(deps['l2ds']),
        'voices': list(deps['voices']),
        'bgvs': list(deps['bgvs']),
        'se': list(deps['se']),
        'bgms': list(deps['bgms']),
        'dot_stage': bool(deps['dot_stage']),
    }
    with _DEPS_CACHE_LOCK:
        _DEPS_STORY_CACHE[ckey] = [st.st_mtime_ns, st.st_size, serializable]
        _DEPS_CACHE_DIRTY = True
    return serializable


def _inspect_l2d_prefab_uncached(path: Path) -> tuple[list[str], list[str]]:
    """Extract VolumeProfile `sharedProfile` PathIDs and EffectObject `_cueName` SE cues from a Live2D prefab."""
    import UnityPy

    vol_pids: set[str] = set()
    se_cues: set[str] = set()
    try:
        env = UnityPy.load(path.read_bytes())
        for obj in env.objects:
            if obj.type.name != 'MonoBehaviour':
                continue
            try:
                tt = obj.read_typetree()
            except Exception:
                continue
            sp = tt.get('sharedProfile')
            if isinstance(sp, dict):
                pid = str(sp.get('m_PathID', '')).strip()
                if pid and pid != '0':
                    vol_pids.add(pid)
            if '_cueName' in tt:
                cue = str(tt.get('_cueName') or '').strip().lower()
                if cue:
                    se_cues.add(cue)
    except Exception:
        logging.debug('Cannot inspect Live2D prefab %s for VolumeProfile/SE deps', path, exc_info=True)
    return sorted(vol_pids), sorted(se_cues)


def _inspect_l2d_prefab(prefab_path: Path, rel_key: str = '') -> tuple[list[str], list[str]]:
    global _DEPS_CACHE_DIRTY
    _ensure_deps_cache_loaded()
    st = prefab_path.stat()
    ckey = rel_key or str(prefab_path)
    with _DEPS_CACHE_LOCK:
        hit = _DEPS_L2D_CACHE.get(ckey)
        if hit and len(hit) == 4 and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return hit[2], hit[3]
    pids, cues = _inspect_l2d_prefab_uncached(prefab_path)
    with _DEPS_CACHE_LOCK:
        _DEPS_L2D_CACHE[ckey] = [st.st_mtime_ns, st.st_size, pids, cues]
        _DEPS_CACHE_DIRTY = True
    return pids, cues


@lru_cache(maxsize=16)
def _read_index_vol_entries(idx_path_str: str, mtime_ns: int, size: int) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Return cached `((rel_key, (pid, ...)), ...)` for all `'vol'` entries in an `assets.json`."""
    loaded = _read_json(Path(idx_path_str))
    entries = loaded.get('entries') if isinstance(loaded.get('entries'), dict) else loaded
    if not isinstance(entries, dict):
        return ()
    out: list[tuple[str, tuple[str, ...]]] = []
    for rel_key, entry in entries.items():
        if not (isinstance(entry, list) and len(entry) >= 4 and entry[2] == 'vol'):
            continue
        payload = entry[3]
        if isinstance(payload, dict) and payload.get('pids'):
            pids = tuple(str(pid) for pid in payload['pids'] if pid)
            if pids:
                out.append((str(rel_key), pids))
    return tuple(out)


def _build_vol_resolver(
    assets: dict[str, Any],
    cache_roots: list[Path],
    index_paths: Iterable[Path] = (),
) -> tuple[Callable[[str], Path | None], Callable[[], list[Path]]]:
    """Build lazy VolumeProfile PathID -> `__data` Path resolver (zero redundant disk stats)."""
    direct_paths: dict[str, Path] = {}

    raw_vol_paths = assets.get('vol_paths')
    if isinstance(raw_vol_paths, dict):
        for pid, p in raw_vol_paths.items():
            if p:
                direct_paths[str(pid)] = Path(p)

    raw_vol = assets.get('vol')
    if isinstance(raw_vol, dict):
        for pid, val in raw_vol.items():
            spid = str(pid)
            if spid in direct_paths:
                continue
            if isinstance(val, (str, Path)):
                direct_paths[spid] = Path(val)
            elif isinstance(val, dict) and val.get('path'):
                direct_paths[spid] = Path(val['path'])

    # Map pid -> rel_key from cached assets.json entries (pure in-memory on warm calls)
    pid_to_rel: dict[str, str] = {}
    unique_rels: list[str] = []
    seen_rels: set[str] = set()

    candidates: list[Path] = []
    seen_idx: set[str] = set()
    for p in list(index_paths) + [Path(__file__).resolve().parent / 'assets.json'] + [
        r.parent / 'assets.json' for r in cache_roots
    ] + [r / 'assets.json' for r in cache_roots]:
        k = os.path.normcase(os.path.normpath(str(p)))
        if k not in seen_idx and p.is_file():
            seen_idx.add(k)
            candidates.append(p)

    for idx_path in candidates:
        try:
            st = idx_path.stat()
        except OSError:
            continue
        for rel_key, pids in _read_index_vol_entries(str(idx_path), st.st_mtime_ns, st.st_size):
            if rel_key not in seen_rels:
                seen_rels.add(rel_key)
                unique_rels.append(rel_key)
            for pid in pids:
                if pid not in pid_to_rel:
                    pid_to_rel[pid] = rel_key

    def _find_rel(rel_key: str) -> Path | None:
        for root in cache_roots:
            cand = root / rel_key / '__data'
            if cand.is_file():
                return cand
        return None

    def resolve_pid(pid: str) -> Path | None:
        spid = str(pid)
        dp = direct_paths.get(spid)
        if dp is not None and dp.is_file():
            return dp
        rel_key = pid_to_rel.get(spid)
        if rel_key:
            return _find_rel(rel_key)
        return None

    def all_vol_paths() -> list[Path]:
        out: list[Path] = []
        seen_p: set[str] = set()
        for dp in direct_paths.values():
            k = os.path.normcase(str(dp))
            if k not in seen_p and dp.is_file():
                seen_p.add(k)
                out.append(dp)
        for rel_key in unique_rels:
            found = _find_rel(rel_key)
            if found is not None:
                k = os.path.normcase(str(found))
                if k not in seen_p:
                    seen_p.add(k)
                    out.append(found)
        return out

    return resolve_pid, all_vol_paths


def _collect_translations(
    plugins_dirs: list[Path],
    selected_stories: set[str],
    lang: str,
    export_all: bool,
) -> list[tuple[str, Path]]:
    """Collect AbyssMod static translations and selected novel translation JSONs.

    Supports both:
      - `<plugins_dir>/*/cache/<lang>/...` (and legacy `*/cache/translations/...`)
      - `<translations_root>/<lang>/...` (e.g. `packs/Translations/zh_Hans/...`)
    Returns sorted deduplicated list of `(rel_posix_path, abs_path)`, where
    `rel_posix_path` is rooted at `<lang>/...` (stored under `translations/` in ZIP).
    """
    by_rel: dict[str, Path] = {}

    def _scan_lang_roots(loc_dir: Path, old_dir: Path | None = None) -> None:
        manifest_file = loc_dir / 'manifest.json'
        if manifest_file.is_file():
            by_rel[f'{lang}/manifest.json'] = manifest_file

        for part in ('static', 'names', 'ui_texts'):
            if old_dir is not None:
                legacy = old_dir / part / f'{lang}.json'
                if legacy.is_file():
                    by_rel[f'{lang}/{part}.json'] = legacy
            modern = loc_dir / f'{part}.json'
            if modern.is_file():
                by_rel[f'{lang}/{part}.json'] = modern

        novel_dirs: list[Path] = []
        if old_dir is not None and (old_dir / 'novels' / lang).is_dir():
            novel_dirs.append(old_dir / 'novels' / lang)
        if (loc_dir / 'novels').is_dir():
            novel_dirs.append(loc_dir / 'novels')

        for ndir in novel_dirs:
            if export_all:
                for p in sorted(ndir.glob('*.json')):
                    if p.is_file():
                        by_rel[f'{lang}/novels/{p.name}'] = p
            else:
                for sk in selected_stories:
                    p = ndir / f'{sk}.json'
                    if p.is_file():
                        by_rel[f'{lang}/novels/{sk}.json'] = p

    for base in plugins_dirs:
        if not base.is_dir():
            continue
        # 1) Direct Translations directory layout: <base>/<lang>/...
        if (base / lang).is_dir():
            _scan_lang_roots(base / lang, None)
        # 2) Direct language directory passed itself: <base>/static.json or <base>/novels/
        if base.name == lang and ((base / 'novels').is_dir() or (base / 'static.json').is_file()):
            _scan_lang_roots(base, None)
        # 3) BepInEx/plugins/*/cache layout
        for cache in sorted(base.glob('*/cache')):
            if not cache.is_dir():
                continue
            loc = cache / lang
            old = cache / 'translations'
            if loc.is_dir() or old.is_dir():
                _scan_lang_roots(loc, old if old.is_dir() else None)

    return sorted(by_rel.items(), key=lambda pair: pair[0])


def _collect_master_files(master_dirs: list[Path]) -> list[tuple[str, Path]]:
    """Collect `*.dat` MasterData files, deduplicated by filename (newest wins)."""
    by_name: dict[str, Path] = {}
    for mdir in master_dirs:
        if not mdir.is_dir():
            continue
        for p in sorted(mdir.glob('*.dat'), key=lambda f: f.stat().st_mtime):
            if p.is_file():
                by_name[p.name] = p
    return sorted(by_name.items(), key=lambda pair: pair[0])


def collect_pack_files(
    keys: Iterable[str] | str | None,
    assets: dict[str, Any],
    cache_roots: Path | str | Iterable[Path | str] | None,
    master_dir: Path | str | Iterable[Path | str] | None,
    plugins_dir: Path | str | Iterable[Path | str] | None,
    cubism_dll: Path | str | None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect all deduplicated bundles and supporting files for a `.dabpack` export.

    Args:
        keys: List of story keys (`hmr_*`, `mas_*`, `hmn_*`, `men_*`, `evs_*`),
            portrait keys (`art:<baseId>`), or `None` / `'*'` / `['*']` to include
            ALL currently cached stories, portraits, backdrops, and avatars.
        assets: Asset index dict produced by `bundles.inventory()` (`story`, `art`,
            `dot`, `bg`, `avatar`, `moc`, `l2d`, `bgm`, `sound`, `vol`).
        cache_roots: One or more cache root directories used to compute canonical
            relative bundle keys (`<hash1>/<hash2>/__data` or `<hash1>/<hash2>/bgm*.awb_*`).
        master_dir: Directory (or directories) containing MasterData `*.dat` files.
        plugins_dir: `BepInEx/plugins` and/or `packs/Translations` directory(s).
        cubism_dll: Path to `Live2DCubismCore.dll` (or `None`).
        options: Optional dict overriding `DEFAULT_OPTIONS`:
            - `include_trans` (bool, default True)
            - `include_master` (bool, default True)
            - `include_cubism` (bool, default True)
            - `include_shared_bgs` (bool, default False)
            - `language` (str, default `'zh_Hans'`)
            - `index_paths` (optional Iterable[Path|str] of `assets.json` files)

    Returns:
        Structured plan dict:
            {
                'bundles': [(rel_key, abs_path), ...],
                'master': [(rel_name, abs_path), ...],
                'trans': [(rel_path, abs_path), ...],
                'cubism': Path | None,
                'stories': [...],
                'arts': [...],
                'stats': {
                    'bundleCount', 'storyCount', 'l2dCount', 'volCount',
                    'soundCount', 'bgmCount', 'artCount', 'bgCount',
                    'avatarCount', 'masterCount', 'transCount',
                    'hasCubism', 'totalBytes',
                },
            }
    """
    opts = dict(DEFAULT_OPTIONS)
    if isinstance(options, dict):
        opts.update(options)

    roots = _normalize_dirs(cache_roots)
    root_prefixes, resolved_roots = _make_root_prefixes(roots)

    idx_paths = _normalize_dirs(opts.get('index_paths') or opts.get('index_path'))
    resolve_vol_pid, get_all_vol_paths = _build_vol_resolver(assets, roots, idx_paths)

    story_map: dict[str, Path] = assets.get('story') or {}
    art_map: dict[str, Path] = assets.get('art') or {}
    dot_map: dict[str, Path] = assets.get('dot') or {}
    bg_map: dict[str, Path] = assets.get('bg') or {}
    avatar_map: dict[str, Path] = assets.get('avatar') or {}
    l2d_map: dict[str, Path] = assets.get('l2d') or {}
    moc_map: dict[str, Path] = assets.get('moc') or {}
    sound_map: dict[str, Path] = assets.get('sound') or {}
    bgm_map: dict[str, Path] = assets.get('bgm') or {}

    if keys is None:
        export_all = True
        raw_keys: list[str] = []
    elif isinstance(keys, str):
        export_all = keys.strip() == '*'
        raw_keys = [] if export_all else [keys.strip()]
    else:
        raw_keys = [str(k).strip() for k in keys if str(k).strip()]
        export_all = '*' in raw_keys

    bundles_by_rel: dict[str, Path] = {}
    bundle_sizes: dict[str, int] = {}
    bundle_cats: dict[str, set[str]] = {}
    bundle_story_keys: dict[str, set[str]] = {}
    bundle_art_keys: dict[str, set[str]] = {}
    bundle_l2d_ids: dict[str, set[str]] = {}
    counted_l2d_ids: set[str] = set()
    counted_vol_rels: set[str] = set()
    counted_sound_rels: set[str] = set()
    counted_bgm_rels: set[str] = set()
    counted_art_rels: set[str] = set()
    counted_bg_rels: set[str] = set()
    counted_avatar_rels: set[str] = set()

    included_stories: set[str] = set()
    included_arts: set[str] = set()

    def add_bundle(
        path_obj: Path | str | None,
        category: str,
        story_key: str = '',
        art_key: str = '',
        l2d_id: str = '',
    ) -> str | None:
        if not path_obj:
            return None
        p = path_obj if isinstance(path_obj, Path) else Path(path_obj)
        rel = _rel_cache_key(p, root_prefixes, resolved_roots)
        if rel not in bundles_by_rel:
            try:
                st = os.stat(p)
            except OSError:
                return None
            if not stat.S_ISREG(st.st_mode):
                return None
            bundles_by_rel[rel] = p
            bundle_sizes[rel] = st.st_size
            bundle_cats[rel] = set()
        bundle_cats[rel].add(category)
        if story_key:
            bundle_story_keys.setdefault(rel, set()).add(story_key)
        if art_key:
            bundle_art_keys.setdefault(rel, set()).add(art_key)
        if l2d_id:
            bundle_l2d_ids.setdefault(rel, set()).add(l2d_id)
        if category == 'vol':
            counted_vol_rels.add(rel)
        elif category == 'sound':
            counted_sound_rels.add(rel)
        elif category == 'bgm':
            counted_bgm_rels.add(rel)
        elif category in ('art', 'dot'):
            counted_art_rels.add(rel)
        elif category == 'bg':
            counted_bg_rels.add(rel)
        elif category == 'avatar':
            counted_avatar_rels.add(rel)
        return rel

    def add_art_family(art_token: str) -> bool:
        """Add art, dot, and avatar bundles matching a specific art ID or character prefix."""
        au = art_token.strip().upper()
        if not au:
            return False
        matched = False
        a_key = au if au in art_map else _preferred(art_map, au)
        if a_key and a_key in art_map:
            if add_bundle(art_map[a_key], 'art'):
                matched = True
        d_key = au if au in dot_map else _preferred(dot_map, au)
        if d_key and d_key in dot_map:
            if add_bundle(dot_map[d_key], 'dot'):
                matched = True
        av_key = _icon(avatar_map, au)
        if av_key and av_key in avatar_map:
            if add_bundle(avatar_map[av_key], 'avatar'):
                matched = True
        return matched

    def add_portrait_group(base_id: str) -> bool:
        """For `art:<baseId>`, include all cached art, dot, and avatar variants of that character."""
        raw_u = base_id.strip().upper()
        if not raw_u:
            return False
        clean = raw_u.rstrip('GX')
        prefix = clean[:6] if len(clean) >= 6 else clean
        canonical_art = 'art:' + clean.lower()
        matched = False

        for k, p in art_map.items():
            if k == raw_u or k.startswith(clean) or (prefix and k.startswith(prefix)):
                if add_bundle(p, 'art', art_key=canonical_art):
                    matched = True
        for k, p in dot_map.items():
            if k == raw_u or k.startswith(clean) or (prefix and k.startswith(prefix)):
                if add_bundle(p, 'dot', art_key=canonical_art):
                    matched = True
        for k, p in avatar_map.items():
            stripped = k
            for pfx in ('M_', 'L_', 'S_'):
                if stripped.startswith(pfx):
                    stripped = stripped[len(pfx):]
                    break
            if stripped == raw_u or stripped.startswith(clean) or (prefix and stripped.startswith(prefix)):
                if add_bundle(p, 'avatar', art_key=canonical_art):
                    matched = True
        return matched

    pending_l2d_prefabs: list[tuple[str, Path, str]] = []

    def add_l2d_model(mid: str) -> None:
        prefab_path = l2d_map.get(mid)
        moc_path = moc_map.get(mid)
        has_any = False
        prefab_rel = None
        if prefab_path:
            prefab_rel = add_bundle(prefab_path, 'l2d', l2d_id=mid)
            if prefab_rel:
                has_any = True
        if moc_path and add_bundle(moc_path, 'moc', l2d_id=mid):
            has_any = True
        if has_any:
            counted_l2d_ids.add(mid)
        if prefab_rel and prefab_path:
            pending_l2d_prefabs.append((mid, Path(prefab_path), prefab_rel))

    def _apply_story_deps(sk: str, story_path: Path, deps: dict[str, Any]) -> None:
        for bg in deps['bgs']:
            if bg in bg_map:
                add_bundle(bg_map[bg], 'bg')

        for art_id in deps['arts']:
            add_art_family(art_id)

        for mid in deps['l2ds']:
            add_l2d_model(mid)

        for cue in (*deps['voices'], *deps['bgvs'], *deps['se']):
            if cue in sound_map:
                add_bundle(sound_map[cue], 'sound')

        for bgm in deps['bgms']:
            if bgm in bgm_map:
                add_bundle(bgm_map[bgm], 'bgm')

    def _collect_explicit_stories(story_keys: list[str]) -> None:
        valid_stories: list[tuple[str, Path, str]] = []
        for sk in story_keys:
            story_path = story_map.get(sk)
            if not story_path:
                continue
            sp = story_path if isinstance(story_path, Path) else Path(story_path)
            rel = add_bundle(sp, 'story', story_key=sk)
            if not rel:
                continue
            included_stories.add(sk)
            valid_stories.append((sk, sp, rel))

            # Character card avatar & hero stand for character stories (hmr/hmn/men)
            if sk[:3] in ('hmr', 'hmn', 'men') and len(sk) >= 13:
                char_art = sk[4:13].upper()
                av_key = _icon(avatar_map, char_art)
                if av_key and av_key in avatar_map:
                    add_bundle(avatar_map[av_key], 'avatar')
                hero_key = _preferred(art_map, char_art)
                if hero_key and hero_key in art_map:
                    add_bundle(art_map[hero_key], 'art')

        if not valid_stories:
            return

        # Pre-warm uncached story deps in parallel when > 10 stories need parsing
        _ensure_deps_cache_loaded()
        uncached: list[tuple[Path, str]] = []
        with _DEPS_CACHE_LOCK:
            for _, sp, rel in valid_stories:
                if rel not in _DEPS_STORY_CACHE:
                    uncached.append((sp, rel))
        if len(uncached) > 10:
            def _warm_one(item: tuple[Path, str]) -> None:
                try:
                    _parse_story_deps(item[0], item[1])
                except Exception:
                    pass
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(_warm_one, uncached))

        for sk, sp, rel in valid_stories:
            try:
                deps = _parse_story_deps(sp, rel)
            except Exception:
                logging.warning('Cannot parse story %s while collecting pack files', sk, exc_info=True)
                continue
            _apply_story_deps(sk, sp, deps)

    def _resolve_pending_l2d_deps() -> None:
        if not pending_l2d_prefabs:
            return
        # Deduplicate by prefab rel_key
        unique_prefabs: dict[str, Path] = {}
        for _, p, rel in pending_l2d_prefabs:
            unique_prefabs[rel] = p

        # For large Live2D batches (> 8 models, e.g. 282 tavern scenes), reading hundreds of
        # 5-10 MB prefab bundles off disk just to pick ~85/94 VolumeProfiles (~0.5 MB total)
        # and the 1 shared adult_* SE sound bundle (~1.8 MB) is needlessly slow.
        # Directly include all cached VolumeProfiles + adult_* SE bundles in < 1ms!
        if len(unique_prefabs) > 8:
            for vp in get_all_vol_paths():
                add_bundle(vp, 'vol')
            adult_bundles: set[Path] = set()
            for cue, sp in sound_map.items():
                if cue.startswith('adult_'):
                    adult_bundles.add(sp)
            for sp in adult_bundles:
                add_bundle(sp, 'sound')
            return

        for rel, p in unique_prefabs.items():
            vol_pids, se_cues = _inspect_l2d_prefab(p, rel)
            for pid in vol_pids:
                vpath = resolve_vol_pid(pid)
                if vpath:
                    add_bundle(vpath, 'vol')
            for cue in se_cues:
                spath = sound_map.get(cue)
                if spath:
                    add_bundle(spath, 'sound')

    if export_all:
        # Fast-path: include all cached bundles directly with ZERO UnityPy decompression!
        for sk, p in story_map.items():
            sk_l = sk.lower()
            if add_bundle(p, 'story', story_key=sk_l):
                included_stories.add(sk_l)
        seen_art_prefixes: set[str] = set()
        for k, p in art_map.items():
            pfx = k.rstrip('GX')
            p6 = pfx[:6] if len(pfx) >= 6 else pfx
            ak = 'art:' + (f'{p6}000' if len(p6) == 6 else p6).lower()
            if add_bundle(p, 'art', art_key=ak):
                seen_art_prefixes.add(p6)
        for k, p in dot_map.items():
            pfx = k.rstrip('GX')
            p6 = pfx[:6] if len(pfx) >= 6 else pfx
            ak = 'art:' + (f'{p6}000' if len(p6) == 6 else p6).lower()
            if add_bundle(p, 'dot', art_key=ak):
                seen_art_prefixes.add(p6)
        for pfx in seen_art_prefixes:
            base_k = f'{pfx}000' if len(pfx) == 6 else pfx
            included_arts.add('art:' + base_k.lower())
        for p in avatar_map.values():
            add_bundle(p, 'avatar')
        for p in bg_map.values():
            add_bundle(p, 'bg')
        for mid, p in l2d_map.items():
            if add_bundle(p, 'l2d', l2d_id=mid):
                counted_l2d_ids.add(mid)
        for mid, p in moc_map.items():
            if add_bundle(p, 'moc', l2d_id=mid):
                counted_l2d_ids.add(mid)
        for vp in get_all_vol_paths():
            add_bundle(vp, 'vol')
        for p in bgm_map.values():
            add_bundle(p, 'bgm')
        for p in set(sound_map.values()):
            add_bundle(p, 'sound')
    else:
        explicit_stories: list[str] = []
        seen_story_req: set[str] = set()
        for k in raw_keys:
            kl = k.lower()
            if kl.startswith('art:'):
                base_id = k[4:].strip()
                if add_portrait_group(base_id):
                    included_arts.add('art:' + base_id.rstrip('GXgx').lower())
            elif kl not in seen_story_req:
                seen_story_req.add(kl)
                explicit_stories.append(kl)
        _collect_explicit_stories(explicit_stories)
        _resolve_pending_l2d_deps()
        _flush_deps_cache()

    if opts.get('include_shared_bgs'):
        for p in bg_map.values():
            add_bundle(p, 'bg')

    bundles = sorted(bundles_by_rel.items(), key=lambda pair: pair[0])

    master_files: list[tuple[str, Path]] = []
    if opts.get('include_master', True):
        master_files = _collect_master_files(_normalize_dirs(master_dir))

    trans_files: list[tuple[str, Path]] = []
    if opts.get('include_trans', True):
        lang = str(opts.get('language') or 'zh_Hans').strip() or 'zh_Hans'
        trans_files = _collect_translations(
            _normalize_dirs(plugins_dir),
            included_stories,
            lang,
            export_all=export_all,
        )

    cubism_path: Path | None = None
    if opts.get('include_cubism', True) and cubism_dll:
        cand = Path(cubism_dll)
        if cand.is_file():
            cubism_path = cand

    total_bytes = sum(bundle_sizes.values())
    for _, p in master_files:
        total_bytes += p.stat().st_size
    for _, p in trans_files:
        total_bytes += p.stat().st_size
    if cubism_path is not None:
        total_bytes += cubism_path.stat().st_size

    stats = {
        'bundleCount': len(bundles),
        'storyCount': len(included_stories),
        'l2dCount': len(counted_l2d_ids),
        'volCount': len(counted_vol_rels),
        'soundCount': len(counted_sound_rels) + len(counted_bgm_rels),
        'bgmCount': len(counted_bgm_rels),
        'artCount': len(counted_art_rels),
        'bgCount': len(counted_bg_rels),
        'avatarCount': len(counted_avatar_rels),
        'masterCount': len(master_files),
        'transCount': len(trans_files),
        'hasCubism': cubism_path is not None,
        'totalBytes': total_bytes,
    }

    bundle_meta = {
        rel: {
            'size': bundle_sizes.get(rel, 0),
            'categories': sorted(bundle_cats.get(rel, ())),
            'stories': sorted(bundle_story_keys.get(rel, ())),
            'arts': sorted(bundle_art_keys.get(rel, ())),
            'l2dIds': sorted(bundle_l2d_ids.get(rel, ())),
        }
        for rel, _ in bundles
    }

    return {
        'bundles': bundles,
        'master': master_files,
        'trans': trans_files,
        'cubism': cubism_path,
        'stories': sorted(included_stories),
        'arts': sorted(included_arts),
        'stats': stats,
        '_bundleMeta': bundle_meta,
    }


def _normalize_split_mb(split_mb: Any) -> int:
    try:
        val = int(float(split_mb or 0))
    except (TypeError, ValueError):
        return 0
    return val if val > 0 else 0


def _partition_plan(plan: dict[str, Any], split_mb: int) -> list[dict[str, Any]]:
    """Partition a `collect_pack_files` plan into 1 or N sequential bundle-aware parts.

    Part 1 always carries `master`, `trans`, and `cubism` (deducting their estimated
    archive footprint from Part 1's byte budget). Every individual bundle stays intact;
    a single bundle exceeding `limit_bytes` gets its own part rather than failing.
    """
    bundles: list[tuple[str, Path]] = list(plan.get('bundles') or [])
    master_files: list[tuple[str, Path]] = list(plan.get('master') or [])
    trans_files: list[tuple[str, Path]] = list(plan.get('trans') or [])
    cubism_raw = plan.get('cubism')
    cubism_path = Path(cubism_raw) if cubism_raw else None
    if cubism_path is not None and not cubism_path.is_file():
        cubism_path = None

    s_mb = _normalize_split_mb(split_mb)
    if s_mb <= 0:
        return [{
            'bundles': bundles,
            'master': master_files,
            'trans': trans_files,
            'cubism': cubism_path,
        }]

    limit_bytes = s_mb * 1024 * 1024
    bmeta: dict[str, dict[str, Any]] = plan.get('_bundleMeta') or {}

    def _bsize(rel: str, p: Path) -> int:
        meta = bmeta.get(rel)
        if meta and 'size' in meta:
            return int(meta['size'])
        try:
            return os.stat(p).st_size
        except OSError:
            return 0

    # MasterData (.dat) & translations (.json) are ZIP_DEFLATED (~20-25% on disk);
    # deduct a conservative 35% estimate + full ZIP_STORED cubism DLL from Part 1 budget.
    master_raw = sum(os.stat(p).st_size for _, p in master_files if Path(p).is_file())
    trans_raw = sum(os.stat(p).st_size for _, p in trans_files if Path(p).is_file())
    cubism_raw_sz = os.stat(cubism_path).st_size if cubism_path is not None else 0
    part1_overhead = int((master_raw + trans_raw) * 0.35) + cubism_raw_sz + 65536

    if not bundles:
        return [{
            'bundles': [],
            'master': master_files,
            'trans': trans_files,
            'cubism': cubism_path,
        }]

    chunks: list[list[tuple[str, Path]]] = []
    cur: list[tuple[str, Path]] = []
    cur_bytes = part1_overhead
    is_part1 = True

    for rel, p in bundles:
        sz = _bsize(rel, Path(p))
        if cur_bytes + sz > limit_bytes:
            if cur or (is_part1 and (master_files or trans_files or cubism_path is not None)):
                chunks.append(cur)
                cur = [(rel, p)]
                cur_bytes = sz
                is_part1 = False
            else:
                # Single bundle exceeds limit_bytes; place it alone in this part
                cur = [(rel, p)]
                chunks.append(cur)
                cur = []
                cur_bytes = 0
                is_part1 = False
        else:
            cur.append((rel, p))
            cur_bytes += sz

    if cur or not chunks:
        chunks.append(cur)

    parts: list[dict[str, Any]] = []
    for idx, chunk in enumerate(chunks):
        parts.append({
            'bundles': chunk,
            'master': master_files if idx == 0 else [],
            'trans': trans_files if idx == 0 else [],
            'cubism': cubism_path if idx == 0 else None,
        })
    return parts


def _build_part_stats_and_keys(
    part: dict[str, Any],
    plan: dict[str, Any],
    is_first: bool,
    is_multi: bool,
) -> tuple[list[str], list[str], dict[str, Any]]:
    """Compute accurate per-part `stories`, `arts`, and `stats` from `_bundleMeta`."""
    bundles: list[tuple[str, Path]] = part['bundles']
    master_files: list[tuple[str, Path]] = part['master']
    trans_files: list[tuple[str, Path]] = part['trans']
    cubism_path: Path | None = part['cubism']

    if not is_multi:
        return (
            list(plan.get('stories') or []),
            list(plan.get('arts') or []),
            dict(plan.get('stats') or {}),
        )

    bmeta: dict[str, dict[str, Any]] = plan.get('_bundleMeta') or {}
    if not bmeta:
        total_b = sum(os.stat(p).st_size for _, p in bundles if Path(p).is_file())
        total_b += sum(os.stat(p).st_size for _, p in master_files if Path(p).is_file())
        total_b += sum(os.stat(p).st_size for _, p in trans_files if Path(p).is_file())
        if cubism_path is not None and cubism_path.is_file():
            total_b += cubism_path.stat().st_size
        p_stories = list(plan.get('stories') or []) if is_first else []
        p_arts = list(plan.get('arts') or []) if is_first else []
        return p_stories, p_arts, {
            'bundleCount': len(bundles),
            'storyCount': len(p_stories),
            'l2dCount': 0,
            'volCount': 0,
            'soundCount': 0,
            'bgmCount': 0,
            'artCount': len(p_arts),
            'bgCount': 0,
            'avatarCount': 0,
            'masterCount': len(master_files),
            'transCount': len(trans_files),
            'hasCubism': cubism_path is not None,
            'totalBytes': total_b,
        }

    plan_arts = set(plan.get('arts') or ())
    p_stories_set: set[str] = set()
    p_arts_set: set[str] = set()
    p_l2ds: set[str] = set()
    p_vols: set[str] = set()
    p_sounds: set[str] = set()
    p_bgms: set[str] = set()
    p_art_rels: set[str] = set()
    p_bgs: set[str] = set()
    p_avatars: set[str] = set()
    total_b = 0

    for rel, p in bundles:
        m = bmeta.get(rel)
        if m:
            total_b += int(m.get('size', 0))
            cats = set(m.get('categories') or ())
            p_stories_set.update(m.get('stories') or ())
            for ak in m.get('arts') or ():
                if not plan_arts or ak in plan_arts:
                    p_arts_set.add(ak)
            p_l2ds.update(m.get('l2dIds') or ())
            if 'vol' in cats:
                p_vols.add(rel)
            if 'sound' in cats:
                p_sounds.add(rel)
            if 'bgm' in cats:
                p_bgms.add(rel)
            if 'art' in cats or 'dot' in cats:
                p_art_rels.add(rel)
            if 'bg' in cats:
                p_bgs.add(rel)
            if 'avatar' in cats:
                p_avatars.add(rel)
        else:
            try:
                total_b += os.stat(p).st_size
            except OSError:
                pass

    for _, p in master_files:
        total_b += os.stat(p).st_size
    for _, p in trans_files:
        total_b += os.stat(p).st_size
    if cubism_path is not None and cubism_path.is_file():
        total_b += cubism_path.stat().st_size

    p_stories = sorted(p_stories_set)
    p_arts = sorted(p_arts_set)
    p_stats = {
        'bundleCount': len(bundles),
        'storyCount': len(p_stories),
        'l2dCount': len(p_l2ds),
        'volCount': len(p_vols),
        'soundCount': len(p_sounds) + len(p_bgms),
        'bgmCount': len(p_bgms),
        'artCount': len(p_art_rels),
        'bgCount': len(p_bgs),
        'avatarCount': len(p_avatars),
        'masterCount': len(master_files),
        'transCount': len(trans_files),
        'hasCubism': cubism_path is not None,
        'totalBytes': total_b,
    }
    return p_stories, p_arts, p_stats


_ESTIMATE_CACHE_LOCK = threading.Lock()
_PLAN_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_ESTIMATE_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_ESTIMATE_TTL_SEC = 10.0


def _freeze_keys(keys: Iterable[str] | str | None) -> tuple[str, ...]:
    if keys is None:
        return ('*',)
    if isinstance(keys, str):
        k = keys.strip()
        return ('*',) if k == '*' else ((k.lower(),) if k else ())
    out = sorted({str(k).strip().lower() for k in keys if str(k).strip()})
    return ('*',) if '*' in out else tuple(out)


def _freeze_opts(options: dict[str, Any] | None, drop_split: bool = False) -> tuple[tuple[str, Any], ...]:
    opts = dict(DEFAULT_OPTIONS)
    if isinstance(options, dict):
        opts.update(options)
    if drop_split:
        opts.pop('split_mb', None)
    items: list[tuple[str, Any]] = []
    for k, v in sorted(opts.items()):
        if isinstance(v, (list, tuple, set)):
            v = tuple(str(x) for x in v)
        elif isinstance(v, Path):
            v = str(v)
        items.append((str(k), v))
    return tuple(items)


def estimate_pack(
    keys: Iterable[str] | str | None,
    assets: dict[str, Any],
    cache_roots: Path | str | Iterable[Path | str] | None,
    master_dir: Path | str | Iterable[Path | str] | None,
    plugins_dir: Path | str | Iterable[Path | str] | None,
    cubism_dll: Path | str | None,
    options: dict[str, Any] | None = None,
    split_mb: int = 0,
) -> dict[str, Any]:
    """Fast dry-run estimating pack counts, total bytes, and split part count before exporting."""
    eff_split_mb = _normalize_split_mb(split_mb)
    if eff_split_mb <= 0 and isinstance(options, dict):
        eff_split_mb = _normalize_split_mb(options.get('split_mb', 0))

    plan_key = (
        id(assets),
        len(assets.get('story') or ()),
        len(assets.get('art') or ()),
        len(assets.get('sound') or ()),
        _freeze_keys(keys),
        _freeze_opts(options, drop_split=True),
        tuple(str(p) for p in _normalize_dirs(cache_roots)),
        tuple(str(p) for p in _normalize_dirs(master_dir)),
        tuple(str(p) for p in _normalize_dirs(plugins_dir)),
        str(cubism_dll or ''),
    )
    cache_key = (plan_key, eff_split_mb)
    now = time.monotonic()
    plan: dict[str, Any] | None = None
    with _ESTIMATE_CACHE_LOCK:
        hit = _ESTIMATE_CACHE.get(cache_key)
        if hit is not None and (now - hit[0]) < _ESTIMATE_TTL_SEC:
            return dict(hit[1])
        phit = _PLAN_CACHE.get(plan_key)
        if phit is not None and (now - phit[0]) < _ESTIMATE_TTL_SEC:
            plan = phit[1]

    if plan is None:
        plan = collect_pack_files(
            keys, assets, cache_roots, master_dir, plugins_dir, cubism_dll, options=options
        )
        with _ESTIMATE_CACHE_LOCK:
            if len(_PLAN_CACHE) >= 8:
                _PLAN_CACHE.pop(next(iter(_PLAN_CACHE)), None)
            _PLAN_CACHE[plan_key] = (time.monotonic(), plan)

    parts = _partition_plan(plan, eff_split_mb)
    stats = dict(plan['stats'])
    stats['splitMb'] = eff_split_mb
    stats['estimatedParts'] = max(1, len(parts))
    with _ESTIMATE_CACHE_LOCK:
        if len(_ESTIMATE_CACHE) >= 32:
            expired = [k for k, (ts, _) in _ESTIMATE_CACHE.items() if (now - ts) >= _ESTIMATE_TTL_SEC]
            for k in expired:
                _ESTIMATE_CACHE.pop(k, None)
            if len(_ESTIMATE_CACHE) >= 32:
                _ESTIMATE_CACHE.pop(next(iter(_ESTIMATE_CACHE)), None)
        _ESTIMATE_CACHE[cache_key] = (time.monotonic(), dict(stats))
    return stats


def _default_pack_title(plan: dict[str, Any]) -> str:
    stories = plan.get('stories') or []
    arts = plan.get('arts') or []
    parts: list[str] = []
    if stories:
        parts.append(f'{len(stories)} 篇剧情')
    if arts:
        parts.append(f'{len(arts)} 组立绘')
    return 'Dot Abyss 资源包 (' + ' / '.join(parts) + ')' if parts else 'Dot Abyss 资源包'


def _write_file_to_zip(
    zf: zipfile.ZipFile,
    src_path: Path,
    arcname: str,
    compress_type: int,
    cancel_event: threading.Event | None,
) -> int:
    """Stream `src_path` into `zf` at `arcname`, honoring `cancel_event`."""
    st = src_path.stat()
    dt = datetime.fromtimestamp(st.st_mtime)
    zip_dt = (
        max(1980, dt.year), dt.month, dt.day,
        dt.hour, dt.minute, dt.second,
    )
    zinfo = zipfile.ZipInfo(filename=arcname, date_time=zip_dt)
    zinfo.compress_type = compress_type
    zinfo.external_attr = 0o100644 << 16

    written = 0
    with src_path.open('rb') as fin, zf.open(zinfo, 'w') as fout:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise PackCancelled('Export cancelled')
            chunk = fin.read(_COPY_CHUNK)
            if not chunk:
                break
            fout.write(chunk)
            written += len(chunk)
    return written


_PART_SUFFIX_RE = re.compile(r'\.part\d+$', re.I)


def _part_output_paths(dest: Path, part_count: int) -> list[Path]:
    if part_count <= 1:
        return [dest]
    name = dest.name
    lower = name.lower()
    if lower.endswith(PACK_EXT):
        stem = name[:-len(PACK_EXT)]
    elif lower.endswith('.zip'):
        stem = name[:-4]
    else:
        stem = dest.stem
    stem = _PART_SUFFIX_RE.sub('', stem) or 'dotabyss_pack'
    pad = 3 if part_count >= 100 else 2
    return [dest.parent / f'{stem}.part{i:0{pad}d}{PACK_EXT}' for i in range(1, part_count + 1)]


def export_pack(
    dest_path: Path | str,
    plan: dict[str, Any],
    title: str = '',
    progress_cb: Callable[[int, int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
    split_mb: int = 0,
) -> dict[str, Any]:
    """Write standalone `.dabpack` archive(s) atomically from a `collect_pack_files` plan.

    Uses `ZIP_STORED` for `bundles/*` and `runtime/Live2DCubismCore.dll` and
    `ZIP_DEFLATED` for `manifest.json`, `master/*`, and `translations/*`.
    When `split_mb > 0` and the plan spans multiple parts, writes
    `<stem>.part01.dabpack`, `<stem>.part02.dabpack`, ..., each an independently
    valid `dabpack-v1` archive, atomically one part at a time. On cancel or error,
    deletes any `.tmp` and already-written partial part files cleanly.
    """
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    eff_split_mb = _normalize_split_mb(split_mb)
    parts = _partition_plan(plan, eff_split_mb)
    part_count = len(parts)
    is_multi = part_count >= 2
    out_paths = _part_output_paths(dest, part_count)
    base_title = str(title or '').strip() or _default_pack_title(plan)
    created_at = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    part_group_id = str(uuid.uuid4())

    # Pre-build ordered file lists per part so we know exact total item count upfront
    part_jobs: list[tuple[int, Path, dict[str, Any], list[tuple[str, Path, int, str]]]] = []
    total = 0
    for idx, (part, out_path) in enumerate(zip(parts, out_paths), start=1):
        p_bundles: list[tuple[str, Path]] = part['bundles']
        p_master: list[tuple[str, Path]] = part['master']
        p_trans: list[tuple[str, Path]] = part['trans']
        p_cubism: Path | None = part['cubism']

        p_stories, p_arts, p_stats = _build_part_stats_and_keys(
            part, plan, is_first=(idx == 1), is_multi=is_multi
        )
        part_title = f'{base_title} (分包 {idx}/{part_count})' if is_multi else base_title
        manifest: dict[str, Any] = {
            'format': PACK_FORMAT,
            'id': str(uuid.uuid4()),
            'title': part_title,
            'createdAt': created_at,
            'stories': p_stories,
            'arts': p_arts,
            'stats': p_stats,
            'bundleKeys': [rel for rel, _ in p_bundles],
            'hasMaster': bool(p_master),
            'hasTrans': bool(p_trans),
            'hasCubism': p_cubism is not None,
        }
        if is_multi:
            manifest['partIndex'] = idx
            manifest['partTotal'] = part_count
            manifest['partGroupId'] = part_group_id

        items: list[tuple[str, Path, int, str]] = []
        for rel, p in p_bundles:
            arc = 'bundles/' + rel.lstrip('/')
            _safe_zip_member(arc, is_dir=False)
            items.append((arc, Path(p), zipfile.ZIP_STORED, f'写入资源 {rel}'))
        for rel, p in p_master:
            arc = 'master/' + rel.lstrip('/')
            _safe_zip_member(arc, is_dir=False)
            items.append((arc, Path(p), zipfile.ZIP_DEFLATED, f'写入主数据 {rel}'))
        for rel, p in p_trans:
            arc = 'translations/' + rel.lstrip('/')
            _safe_zip_member(arc, is_dir=False)
            items.append((arc, Path(p), zipfile.ZIP_DEFLATED, f'写入汉化 {rel}'))
        if p_cubism is not None:
            items.append(('runtime/Live2DCubismCore.dll', p_cubism, zipfile.ZIP_STORED, '写入 Live2D 核心库'))

        part_jobs.append((idx, out_path, manifest, items))
        total += len(items) + 1  # +1 for manifest.json

    done = 0
    bytes_written = 0
    written_paths: list[Path] = []
    current_tmp: Path | None = None

    def notify(msg: str) -> None:
        if progress_cb is not None:
            progress_cb(done, total, bytes_written, msg)

    try:
        if cancel_event is not None and cancel_event.is_set():
            raise PackCancelled('Export cancelled')
        notify('准备打包…')

        for idx, out_path, manifest, items in part_jobs:
            if cancel_event is not None and cancel_event.is_set():
                raise PackCancelled('Export cancelled')
            tmp = out_path.with_suffix('.dabpack.tmp') if not is_multi else out_path.with_name(out_path.name + '.tmp')
            current_tmp = tmp
            manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8')

            with zipfile.ZipFile(tmp, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
                zinfo = zipfile.ZipInfo(filename='manifest.json', date_time=datetime.now().timetuple()[:6])
                zinfo.compress_type = zipfile.ZIP_DEFLATED
                zinfo.external_attr = 0o100644 << 16
                zf.writestr(zinfo, manifest_bytes)
                done += 1
                bytes_written += len(manifest_bytes)
                notify(
                    f'正在写入分包 {idx}/{part_count} ({done}/{total})…'
                    if is_multi else '写入清单 manifest.json'
                )

                for arc, src, ctype, msg in items:
                    if cancel_event is not None and cancel_event.is_set():
                        raise PackCancelled('Export cancelled')
                    bytes_written += _write_file_to_zip(zf, src, arc, ctype, cancel_event)
                    done += 1
                    notify(
                        f'正在写入分包 {idx}/{part_count} ({done}/{total})…'
                        if is_multi else msg
                    )

            if cancel_event is not None and cancel_event.is_set():
                raise PackCancelled('Export cancelled')

            tmp.replace(out_path)
            current_tmp = None
            written_paths.append(out_path)

        total_disk_bytes = sum(p.stat().st_size for p in written_paths)
        notify(f'分包导出完成（共 {part_count} 个分包）' if is_multi else '打包完成')

        first_manifest = part_jobs[0][2]
        if not is_multi:
            res = dict(first_manifest)
            res['partCount'] = 1
            res['parts'] = [str(written_paths[0])]
            res['totalWrittenBytes'] = total_disk_bytes
            return res

        summary = dict(first_manifest)
        summary['title'] = base_title
        summary['stories'] = list(plan.get('stories') or [])
        summary['arts'] = list(plan.get('arts') or [])
        summary['stats'] = dict(plan.get('stats') or {})
        summary['partCount'] = part_count
        summary['parts'] = [str(p) for p in written_paths]
        summary['totalWrittenBytes'] = total_disk_bytes
        return summary
    except BaseException:
        if current_tmp is not None:
            try:
                current_tmp.unlink(missing_ok=True)
            except OSError:
                pass
        for wp in written_paths:
            try:
                wp.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _parse_and_validate_manifest(zf: zipfile.ZipFile) -> dict[str, Any]:
    try:
        raw = zf.read('manifest.json')
    except KeyError as exc:
        raise PackError('Archive is missing manifest.json') from exc
    try:
        manifest = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PackError('Invalid JSON in manifest.json') from exc
    if not isinstance(manifest, dict):
        raise PackError('manifest.json must be a JSON object')
    if manifest.get('format') != PACK_FORMAT:
        raise PackError(f"Unsupported pack format: {manifest.get('format')!r} (expected {PACK_FORMAT!r})")
    if not str(manifest.get('id') or '').strip():
        raise PackError('manifest.json is missing required field: id')
    return manifest


def inspect_pack(pack_path: Path | str) -> dict[str, Any]:
    """Open a `.dabpack`/`.zip` safely, validate zip-slip & `manifest.json`, and return manifest + fileSize."""
    p = Path(pack_path)
    if not p.is_file():
        raise PackError(f'Pack file does not exist: {p}')
    try:
        with zipfile.ZipFile(p, 'r') as zf:
            infos = _validate_zip_members(zf)
            manifest = _parse_and_validate_manifest(zf)
            file_count = sum(1 for info in infos if not info.is_dir())
    except zipfile.BadZipFile as exc:
        raise PackError(f'Not a valid ZIP/.dabpack archive: {p}') from exc
    except OSError as exc:
        raise PackError(f'Cannot read pack archive {p}: {exc}') from exc

    result = dict(manifest)
    result['fileSize'] = p.stat().st_size
    result['fileCount'] = file_count
    return result


def _file_crc32(path: Path) -> int:
    crc = 0
    with path.open('rb') as f:
        while True:
            chunk = f.read(_COPY_CHUNK)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
    return crc & 0xFFFFFFFF


def _extract_member_atomic(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    target: Path,
    cancel_event: threading.Event | None,
) -> int:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + '.tmp')
    written = 0
    try:
        with zf.open(info, 'r') as fin, tmp.open('wb') as fout:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise PackCancelled('Import cancelled')
                chunk = fin.read(_COPY_CHUNK)
                if not chunk:
                    break
                fout.write(chunk)
                written += len(chunk)
        tmp.replace(target)
        return written
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _load_installed_db(pack_root: Path) -> dict[str, Any]:
    db_path = pack_root / 'installed.json'
    data = _read_json(db_path)
    packs = data.get('packs')
    if not isinstance(packs, list):
        packs = []
    return {'version': INSTALLED_VERSION, 'packs': [p for p in packs if isinstance(p, dict) and p.get('id')]}


def import_pack(
    pack_path: Path | str,
    pack_root: Path | str,
    existing_cache_dir: Path | str | Iterable[Path | str] | None = None,
    progress_cb: Callable[[int, int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Safely validate and import a `.dabpack` archive into `pack_root`.

    Creates `<pack_root>/{Caches,Master,Translations/zh_Hans,runtime}` and records
    installed metadata + owned file paths in `<pack_root>/installed.json`.
    Skips copying bundles when an identical-size file already exists in
    `existing_cache_dir` or `<pack_root>/Caches`.
    """
    src = Path(pack_path)
    if not src.is_file():
        raise PackError(f'Pack file does not exist: {src}')

    root = Path(pack_root)
    caches_dir = root / 'Caches'
    master_dir = root / 'Master'
    trans_dir = root / 'Translations'
    runtime_dir = root / 'runtime'
    for d in (caches_dir, master_dir, trans_dir / 'zh_Hans', runtime_dir):
        d.mkdir(parents=True, exist_ok=True)

    existing_caches = [d for d in _normalize_dirs(existing_cache_dir) if d.is_dir()]

    try:
        zf = zipfile.ZipFile(src, 'r')
    except zipfile.BadZipFile as exc:
        raise PackError(f'Not a valid ZIP/.dabpack archive: {src}') from exc
    except OSError as exc:
        raise PackError(f'Cannot open pack archive {src}: {exc}') from exc

    extracted = 0
    skipped_existing = 0
    bytes_written = 0
    owned_files: dict[str, list[str]] = {
        'bundles': [],
        'master': [],
        'trans': [],
        'runtime': [],
    }

    with zf:
        infos = _validate_zip_members(zf)
        manifest = _parse_and_validate_manifest(zf)

        work = [info for info in infos if not info.is_dir() and info.filename != 'manifest.json']
        total = len(work)
        done = 0

        def notify(msg: str) -> None:
            if progress_cb is not None:
                progress_cb(done, total, bytes_written, msg)

        notify('开始校验并导入资源包…')

        for info in work:
            if cancel_event is not None and cancel_event.is_set():
                raise PackCancelled('Import cancelled')

            arc = info.filename
            if arc.startswith('bundles/'):
                rel = arc[len('bundles/'):]
                target = _safe_target_path(caches_dir, rel)
                owned_files['bundles'].append(rel)

                already_present = False
                if target.is_file() and target.stat().st_size == info.file_size:
                    already_present = True
                else:
                    for ext_cache in existing_caches:
                        try:
                            ext_path = _safe_target_path(ext_cache, rel)
                        except PackError:
                            continue
                        if ext_path.is_file() and ext_path.stat().st_size == info.file_size:
                            already_present = True
                            break

                if already_present:
                    skipped_existing += 1
                    done += 1
                    notify(f'已存在，跳过 {rel}')
                    continue

                bytes_written += _extract_member_atomic(zf, info, target, cancel_event)
                extracted += 1
                done += 1
                notify(f'导入资源 {rel}')

            elif arc.startswith('master/'):
                rel = arc[len('master/'):]
                target = _safe_target_path(master_dir, rel)
                owned_files['master'].append(rel)
                if target.is_file() and target.stat().st_size == info.file_size:
                    skipped_existing += 1
                else:
                    bytes_written += _extract_member_atomic(zf, info, target, cancel_event)
                    extracted += 1
                done += 1
                notify(f'导入主数据 {rel}')

            elif arc.startswith('translations/'):
                rel = arc[len('translations/'):]
                target = _safe_target_path(trans_dir, rel)
                owned_files['trans'].append(rel)
                if (
                    target.is_file()
                    and target.stat().st_size == info.file_size
                    and _file_crc32(target) == info.CRC
                ):
                    skipped_existing += 1
                else:
                    bytes_written += _extract_member_atomic(zf, info, target, cancel_event)
                    extracted += 1
                done += 1
                notify(f'导入汉化 {rel}')

            elif arc.startswith('runtime/'):
                rel = arc[len('runtime/'):]
                target = _safe_target_path(runtime_dir, rel)
                owned_files['runtime'].append(rel)
                if target.is_file() and target.stat().st_size == info.file_size:
                    skipped_existing += 1
                else:
                    bytes_written += _extract_member_atomic(zf, info, target, cancel_event)
                    extracted += 1
                done += 1
                notify(f'导入运行库 {rel}')

        notify('正在写入安装记录…')

    db = _load_installed_db(root)
    pack_id = str(manifest['id'])
    record = {
        'id': pack_id,
        'title': str(manifest.get('title') or src.stem),
        'format': PACK_FORMAT,
        'createdAt': manifest.get('createdAt') or '',
        'installedAt': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'sourceFile': src.name,
        'packSize': src.stat().st_size,
        'stories': list(manifest.get('stories') or []),
        'arts': list(manifest.get('arts') or []),
        'stats': dict(manifest.get('stats') or {}),
        'hasMaster': bool(manifest.get('hasMaster')),
        'hasTrans': bool(manifest.get('hasTrans')),
        'hasCubism': bool(manifest.get('hasCubism')),
        'partIndex': int(manifest.get('partIndex') or 0),
        'partTotal': int(manifest.get('partTotal') or 0),
        'partGroupId': str(manifest.get('partGroupId') or ''),
        'files': {k: sorted(set(v)) for k, v in owned_files.items()},
    }
    db['packs'] = [p for p in db['packs'] if p.get('id') != pack_id]
    db['packs'].append(record)
    _atomic_write_json(root / 'installed.json', db)

    if progress_cb is not None:
        progress_cb(total, total, bytes_written, '导入完成')

    return {
        'ok': True,
        'manifest': manifest,
        'extracted': extracted,
        'skippedExisting': skipped_existing,
    }


def _natural_sort_key(text: str) -> list[tuple[int, int | str]]:
    parts = re.split(r'(\d+)', str(text or '').lower())
    out: list[tuple[int, int | str]] = []
    for tok in parts:
        if tok.isdigit():
            out.append((0, int(tok)))
        elif tok:
            out.append((1, tok))
    return out


def import_packs(
    pack_paths: Path | str | Iterable[Path | str],
    pack_root: Path | str,
    existing_cache_dir: Path | str | Iterable[Path | str] | None = None,
    progress_cb: Callable[[int, int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Validate and sequentially import one or more `.dabpack` files (including multi-part `.part*.dabpack`).

    Sorts parts naturally (with `partGroupId` + `partIndex` taking precedence so Part 1
    always imports first), pre-validates every archive with `inspect_pack`, and forwards
    unified progress across all parts via `progress_cb(done, total, bytes_done, message)`.
    """
    raw_list = _normalize_dirs(pack_paths)
    deduped: list[Path] = []
    seen_p: set[str] = set()
    for p in raw_list:
        k = os.path.normcase(os.path.normpath(str(p)))
        if k not in seen_p:
            seen_p.add(k)
            deduped.append(p)
    if not deduped:
        raise PackError('No pack files specified for import')

    if cancel_event is not None and cancel_event.is_set():
        raise PackCancelled('Import cancelled')

    # Pre-validate every archive and collect manifest/file counts before extracting anything
    inspected: list[tuple[Path, dict[str, Any]]] = []
    for p in deduped:
        if cancel_event is not None and cancel_event.is_set():
            raise PackCancelled('Import cancelled')
        inspected.append((p, inspect_pack(p)))

    # Sort so multi-part packs always import in part order (Part 1 first), then natural filename order
    inspected.sort(key=lambda item: (
        str(item[1].get('partGroupId') or ''),
        int(item[1].get('partIndex') or 0),
        _natural_sort_key(item[0].name),
    ))

    n = len(inspected)
    grand_total = sum(max(1, int(info.get('fileCount') or 1) - 1) for _, info in inspected)
    completed_files = 0
    completed_bytes = 0
    results: list[dict[str, Any]] = []
    total_extracted = 0
    total_skipped = 0

    if progress_cb is not None:
        progress_cb(0, grand_total, 0, f'准备导入 {n} 个分包…' if n > 1 else '开始校验并导入资源包…')

    for idx, (p, info) in enumerate(inspected, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise PackCancelled('Import cancelled')

        part_expected = max(1, int(info.get('fileCount') or 1) - 1)
        last_part_bytes = 0
        last_part_done = 0

        def _part_progress(p_done: int, p_total: int, p_bytes: int, p_msg: str) -> None:
            nonlocal last_part_bytes, last_part_done
            last_part_done = p_done
            last_part_bytes = p_bytes
            if progress_cb is not None:
                ov_done = min(grand_total, completed_files + p_done)
                ov_bytes = completed_bytes + p_bytes
                msg = f'正在导入第 {idx}/{n} 个分包… ({ov_done}/{grand_total})' if n > 1 else p_msg
                progress_cb(ov_done, grand_total, ov_bytes, msg)

        res = import_pack(
            p,
            pack_root,
            existing_cache_dir=existing_cache_dir,
            progress_cb=_part_progress if progress_cb is not None else None,
            cancel_event=cancel_event,
        )
        results.append(res)
        total_extracted += int(res.get('extracted') or 0)
        total_skipped += int(res.get('skippedExisting') or 0)
        completed_files += max(last_part_done, part_expected)
        completed_bytes += last_part_bytes

    if progress_cb is not None:
        progress_cb(
            grand_total,
            grand_total,
            completed_bytes,
            f'批量导入完成（共 {n} 个分包）' if n > 1 else '导入完成',
        )

    return {
        'ok': True,
        'count': len(results),
        'imported': results,
        'totalExtracted': total_extracted,
        'totalSkipped': total_skipped,
    }


def list_installed_packs(pack_root: Path | str) -> list[dict[str, Any]]:
    """Return metadata summaries for all installed packs in `<pack_root>/installed.json`."""
    root = Path(pack_root)
    db = _load_installed_db(root)
    out: list[dict[str, Any]] = []
    for rec in db['packs']:
        files = rec.get('files') if isinstance(rec.get('files'), dict) else {}
        out.append({
            'id': rec.get('id', ''),
            'title': rec.get('title', ''),
            'format': rec.get('format', PACK_FORMAT),
            'createdAt': rec.get('createdAt', ''),
            'installedAt': rec.get('installedAt', ''),
            'sourceFile': rec.get('sourceFile', ''),
            'packSize': int(rec.get('packSize') or 0),
            'stories': list(rec.get('stories') or []),
            'arts': list(rec.get('arts') or []),
            'stats': dict(rec.get('stats') or {}),
            'hasMaster': bool(rec.get('hasMaster')),
            'hasTrans': bool(rec.get('hasTrans')),
            'hasCubism': bool(rec.get('hasCubism')),
            'partIndex': int(rec.get('partIndex') or 0),
            'partTotal': int(rec.get('partTotal') or 0),
            'partGroupId': str(rec.get('partGroupId') or ''),
            'fileCounts': {
                'bundles': len(files.get('bundles') or []),
                'master': len(files.get('master') or []),
                'trans': len(files.get('trans') or []),
                'runtime': len(files.get('runtime') or []),
            },
        })
    return out


def _prune_empty_parents(path: Path, stop_at: Path) -> None:
    stop_res = stop_at.resolve()
    cur = path.parent
    while True:
        try:
            cur_res = cur.resolve()
        except OSError:
            break
        if cur_res == stop_res or not cur_res.is_relative_to(stop_res):
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def remove_installed_pack(pack_root: Path | str, pack_id: str) -> dict[str, Any]:
    """Remove an installed pack and delete only files not referenced by any other installed pack."""
    root = Path(pack_root)
    db = _load_installed_db(root)
    pid = str(pack_id or '').strip()
    target = next((p for p in db['packs'] if p.get('id') == pid), None)
    if target is None:
        return {'ok': False, 'error': 'not_found', 'id': pid, 'removedFiles': 0, 'keptShared': 0, 'lockedFiles': []}

    remaining = [p for p in db['packs'] if p.get('id') != pid]

    shared_refs: dict[str, set[str]] = {'bundles': set(), 'master': set(), 'trans': set(), 'runtime': set()}
    for other in remaining:
        ofiles = other.get('files') if isinstance(other.get('files'), dict) else {}
        for cat in shared_refs:
            shared_refs[cat].update(ofiles.get(cat) or ())

    cat_dirs = (
        ('bundles', root / 'Caches'),
        ('master', root / 'Master'),
        ('trans', root / 'Translations'),
        ('runtime', root / 'runtime'),
    )

    tfiles = target.get('files') if isinstance(target.get('files'), dict) else {}
    removed_files = 0
    kept_shared = 0
    locked_files: list[str] = []

    for cat, base_dir in cat_dirs:
        if not base_dir.is_dir():
            continue
        for rel in tfiles.get(cat) or ():
            if rel in shared_refs[cat]:
                kept_shared += 1
                continue
            try:
                fpath = _safe_target_path(base_dir, rel)
            except PackError:
                continue
            if fpath.is_file():
                try:
                    fpath.unlink()
                    removed_files += 1
                    _prune_empty_parents(fpath, base_dir)
                except PermissionError:
                    # Release any lingering uncollected UnityPy/file handles on Windows and retry once
                    gc.collect()
                    try:
                        fpath.unlink()
                        removed_files += 1
                        _prune_empty_parents(fpath, base_dir)
                    except OSError:
                        locked_files.append(f'{base_dir.name}/{rel}')
                        logging.warning('Failed to remove pack file %s (may be in use)', fpath)
                except OSError:
                    locked_files.append(f'{base_dir.name}/{rel}')
                    logging.warning('Failed to remove pack file %s (may be in use)', fpath)

    db['packs'] = remaining
    _atomic_write_json(root / 'installed.json', db)

    return {
        'ok': True,
        'id': pid,
        'removedFiles': removed_files,
        'keptShared': kept_shared,
        'lockedFiles': locked_files,
    }
