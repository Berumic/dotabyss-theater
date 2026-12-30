from pathlib import Path
from functools import lru_cache
import base64, configparser, json, re, logging, io, os, uuid, time, threading, urllib.request, subprocess, winreg, ctypes
from concurrent.futures import ThreadPoolExecutor
from PIL import Image
import UnityPy
from tools.extract import _UiBundle, RectTransformTree
from tools.scenario import load_script_text, parse_script
from tools.masterdata import load_master_data
from tools.story import StoryIndex
from bundles import inventory
from soundbank import cue_wav, bgm_wav, clear_caches as clear_audio_caches
from cubism import Live2DSession
import pack as pack_mod

ROOT = Path(__file__).resolve().parent
MASTER = Path.home() / 'AppData/LocalLow/EXNOA LLC_/ドットアビスX/DownloadCache'
LOCAL_CFG = ROOT / 'config' / 'AbyssMod.cfg'
LOCAL_MODS = ROOT / 'mods'
PACKS = ROOT / 'packs'
_DEFAULT_PACKS = PACKS
PACKS_CACHE = PACKS / 'Caches'
PACKS_MASTER = PACKS / 'Master'
PACKS_TRANS = PACKS / 'Translations'
PACKS_CUBISM = PACKS / 'runtime' / 'Live2DCubismCore.dll'
STATE = ROOT / 'state'
STATE.mkdir(exist_ok=True)
SERIES = {'hmr': '酒馆', 'hmn': '角色', 'men': '日常', 'mas': '主线', 'evs': '活动与支线'}


def _packs_cache():
    return (PACKS / 'Caches') if PACKS != _DEFAULT_PACKS else PACKS_CACHE


def _packs_master():
    return (PACKS / 'Master') if PACKS != _DEFAULT_PACKS else PACKS_MASTER


def _packs_trans():
    return (PACKS / 'Translations') if PACKS != _DEFAULT_PACKS else PACKS_TRANS


def _packs_cubism():
    return (PACKS / 'runtime' / 'Live2DCubismCore.dll') if PACKS != _DEFAULT_PACKS else PACKS_CUBISM


def active_cubism_dll():
    if CUBISM_DLL.is_file():
        return CUBISM_DLL
    pc = _packs_cubism()
    if pc.is_file():
        return pc
    return CUBISM_DLL

MOTION_GROUPS = (
    ('scene', re.compile(r'^scene\d+', re.I)),
    ('faceangle', re.compile(r'^faceangle', re.I)),
    ('bodyangle', re.compile(r'^bodyangle', re.I)),
    ('faceemotion', re.compile(r'^faceemotion', re.I)),
    ('eyeopen', re.compile(r'^eyeopen', re.I)),
    ('eyeemotion', re.compile(r'^eyeemotion', re.I)),
    ('blush', re.compile(r'^blush', re.I)),
    ('eyebrowemotion', re.compile(r'^eyebrowemotion', re.I)),
    ('mouthemotion', re.compile(r'^mouthemotion', re.I)),
    ('exemotion', re.compile(r'^exemotion', re.I)),
)

def _motion_group(name):
    for grp, pat in MOTION_GROUPS:
        if pat.match(name):
            return grp
    return ''

def read(path):
    try:
        value = json.loads(path.read_text('utf-8-sig'))
        return value if isinstance(value, dict) else {}
    except (ValueError, OSError):
        return {}

def atomic(path, s):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(s, 'utf8')
    tmp.replace(path)

def _game_exists(folder):
    return (folder / 'ドットアビスX.exe').is_file() and (folder / 'ドットアビスX_Data').is_dir()


def _locate_game():
    saved = read(STATE / 'game.json').get('folder')
    if isinstance(saved, str) and Path(saved).is_absolute() and _game_exists(Path(saved)):
        return Path(saved)
    return ROOT.parent if _game_exists(ROOT.parent) else Path('D:/Games/dotabyss_x_cl')


def _use_game(folder):
    global GAME, CACHE, CUBISM_DLL, PLUGINS, BEPINEX_CFG, BRIDGE_STATE
    GAME = folder
    CACHE = GAME / 'ドットアビスX_Data/Caches'
    CUBISM_DLL = GAME / 'ドットアビスX_Data/Plugins/x86_64/Live2DCubismCore.dll'
    PLUGINS = GAME / 'BepInEx/plugins'
    BEPINEX_CFG = GAME / 'BepInEx/config'
    # Bridge.cs uses Paths.GameRootPath even when the player is on another drive.
    BRIDGE_STATE = GAME / 'Theater/state'


_use_game(_locate_game())


def _download_problem():
    if not _game_exists(GAME):
        return '请在「下载中心 → 游戏目录」选择已安装的游戏文件夹。未安装游戏请导入资源包。'
    if not (PLUGINS / 'TheaterBridge.dll').is_file():
        return '游戏缺少下载插件。请将 Theater/bridge/TheaterBridge.dll 放入游戏的 BepInEx/plugins 后启动游戏。'
    return ''


def flatten(obj):
    for k, v in obj.items():
        if isinstance(v, dict):
            yield from flatten(v)
        elif k and isinstance(v, str) and v:
            yield k, v

def read_abyssmod_config():
    """Read BepInEx/config/AbyssMod.cfg (or standalone Theater/config/AbyssMod.cfg) so Theater mirrors AbyssMod settings."""
    game_cfg = BEPINEX_CFG / 'AbyssMod.cfg'
    local_cfg = LOCAL_CFG
    path = game_cfg if game_cfg.is_file() else (local_cfg if local_cfg.is_file() else game_cfg)
    cfg = {
        'installed': (PLUGINS / 'AbyssMod' / 'AbyssMod.dll').is_file() or local_cfg.is_file(),
        'dynamicMosaic': False,
        'voiceInterruption': False,
        'novelLive2DScale': 1.0,
        'translationEnabled': True,
        'cdn': 'https://raw.githubusercontent.com/anosu/dotabyss-translation/refs/heads/main/translations',
        'language': 'zh_Hans',
        'cryptoTag': 'ENC:',
        'cryptoKey': 'woshitonghuadawang',
    }
    if not path.is_file():
        return cfg
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read_string(path.read_text('utf-8-sig'))
        if cp.has_section('General'):
            cfg['dynamicMosaic'] = cp.getboolean('General', 'DynamicMosaic', fallback=cfg['dynamicMosaic'])
            cfg['voiceInterruption'] = cp.getboolean('General', 'VoiceInterruption', fallback=cfg['voiceInterruption'])
            cfg['novelLive2DScale'] = max(0.3, min(4.0, cp.getfloat('General', 'NovelLive2DScale', fallback=1.0)))
        if cp.has_section('Translation'):
            cfg['translationEnabled'] = cp.getboolean('Translation', 'Enabled', fallback=True)
            cfg['cdn'] = cp.get('Translation', 'CDN', fallback=cfg['cdn']).strip().rstrip('/')
            cfg['language'] = cp.get('Translation', 'Language', fallback=cfg['language']).strip() or 'zh_Hans'
        if cp.has_section('Translation.Crypto'):
            cfg['cryptoTag'] = cp.get('Translation.Crypto', 'Tag', fallback=cfg['cryptoTag']).strip()
            cfg['cryptoKey'] = cp.get('Translation.Crypto', 'Key', fallback=cfg['cryptoKey']).strip()
    except Exception:
        logging.warning('Cannot parse AbyssMod.cfg', exc_info=True)
    return cfg

def _decrypt_abyssmod(raw_text, mod_cfg):
    s = raw_text.lstrip('\ufeff').strip()
    tag = mod_cfg.get('cryptoTag') or ''
    key = (mod_cfg.get('cryptoKey') or '').encode('utf8')
    if tag and key and s.startswith(tag):
        cipher = base64.b64decode(s[len(tag):])
        s = bytes(b ^ key[i % len(key)] for i, b in enumerate(cipher)).decode('utf8')
    return s

def fetch_novel_translation(key, mod_cfg):
    """Fetch a single story translation from AbyssMod's configured CDN into AbyssMod's local cache."""
    if not mod_cfg.get('translationEnabled') or not mod_cfg.get('cdn'):
        return None
    lang = mod_cfg.get('language') or 'zh_Hans'
    url = f"{mod_cfg['cdn']}/novels/{key}/{lang}.json"
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'AbyssMod/1.1.2'})
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status != 200:
                return None
            plain = _decrypt_abyssmod(resp.read().decode('utf8', 'replace'), mod_cfg)
        data = json.loads(plain)
        if not isinstance(data, dict) or not data:
            return None
        if (PLUGINS / 'AbyssMod').is_dir():
            dest = PLUGINS / 'AbyssMod' / 'cache' / lang / 'novels' / f'{key}.json'
        else:
            dest = _packs_trans() / lang / 'novels' / f'{key}.json'
        atomic(dest, json.dumps(data, ensure_ascii=False, separators=(',', ':')))
        return dest, data
    except Exception:
        logging.debug('Failed to fetch AbyssMod translation for %s', key, exc_info=True)
        return None

def mod_data(mod_cfg):
    zh = read(ROOT / 'supplement.json')
    novels = {}
    manifest_novels = set()
    replacements = {}
    mods = []
    lang = mod_cfg.get('language') or 'zh_Hans'
    img_exts = ('.png', '.jpg', '.jpeg', '.webp')

    def _load_plugin_cache(cache, mod_name):
        old = cache / 'translations'
        loc = cache / lang
        if loc.is_dir() or old.is_dir():
            if mod_name and mod_name not in mods:
                mods.append(mod_name)
        manifest = read(loc / 'manifest.json')
        if isinstance(manifest.get('novels'), dict):
            manifest_novels.update(manifest['novels'].keys())
        for part in ('static', 'names', 'ui_texts'):
            for file in (old / part / f'{lang}.json', loc / (part + '.json')):
                if file.is_file():
                    zh.update(flatten(read(file)))
        for folder in (old / 'novels' / lang, loc / 'novels'):
            if folder.is_dir():
                novels.update({p.stem: p for p in folder.glob('*.json')})
        base = cache / 'replacements'
        rmanifest = read(base / 'manifest.json')
        for field in ('novelBackgrounds', 'addressableSprites', 'spriteNames'):
            for k, v in (rmanifest.get(field) or {}).items():
                f = v.get('file') if isinstance(v, dict) else v
                if isinstance(f, str):
                    p = (base / f).resolve()
                    if p.is_relative_to(base.resolve()) and p.is_file() and p.suffix.lower() in img_exts:
                        replacements[Path(k).stem.upper()] = p
        imgs_dir = cache / 'images'
        if imgs_dir.is_dir():
            for p in imgs_dir.rglob('*'):
                if p.is_file() and p.suffix.lower() in img_exts:
                    replacements[p.stem.upper()] = p

    # 1) Load standalone pack translations first (plugins/local mods override if present)
    pack_loc = _packs_trans() / lang
    if pack_loc.is_dir():
        manifest = read(pack_loc / 'manifest.json')
        if isinstance(manifest.get('novels'), dict):
            manifest_novels.update(manifest['novels'].keys())
        for part in ('static', 'names', 'ui_texts'):
            file = pack_loc / (part + '.json')
            if file.is_file():
                zh.update(flatten(read(file)))
        nov_dir = pack_loc / 'novels'
        if nov_dir.is_dir():
            novels.update({p.stem: p for p in nov_dir.glob('*.json')})

    # 2) Load standalone Theater/mods/ (dropped plugin caches + custom replacement images)
    custom_img_count = 0
    if LOCAL_MODS.is_dir():
        cache_roots = []
        for cache in sorted(LOCAL_MODS.glob('*/cache')):
            if cache.is_dir():
                cache_roots.append(cache.resolve())
                _load_plugin_cache(cache, cache.parent.name)
        for p in sorted(LOCAL_MODS.rglob('*')):
            if not p.is_file() or p.suffix.lower() not in img_exts:
                continue
            rp = p.resolve()
            if any(rp.is_relative_to(cr) for cr in cache_roots):
                continue
            replacements[p.stem.upper()] = p
            custom_img_count += 1

    # 3) Load BepInEx plugin caches if game plugins directory exists
    has_game_plugins = False
    if PLUGINS.is_dir():
        for cache in sorted(PLUGINS.glob('*/cache')):
            if cache.is_dir():
                has_game_plugins = True
                _load_plugin_cache(cache, cache.parent.name)

    if not has_game_plugins and LOCAL_CFG.is_file() and not any('AbyssMod' in m for m in mods):
        mods.append('AbyssMod (独立配置)')
    if custom_img_count:
        mods.append(f'自定义替换图 ({custom_img_count})')
    if not mods and pack_loc.is_dir() and (novels or len(zh) > 20):
        mods.append('资源包汉化')
    return zh, novels, manifest_novels, replacements, mods

def metadata():
    candidates = []
    for d in (MASTER, _packs_master()):
        if d.is_dir():
            for file in d.glob('*.dat'):
                try:
                    candidates.append((file.stat().st_mtime, d, file))
                except OSError:
                    continue
    candidates.sort(key=lambda t: t[0], reverse=True)
    for _mtime, parent_dir, file in candidates:
        try:
            md = load_master_data(parent_dir, file)
            if md.tables.get('m_characters'):
                return {e['key']: e for e in StoryIndex(md).entries}, md
        except Exception:
            logging.warning('Cannot read master %s', file)
    return {}, None

def label(s, zh):
    return zh.get(s) or zh.get(s.split('<')[0]) or s

def preferred(choices, art):
    for suffix in (art, art[:6] + '000', art[:6]):
        hits = [k for k in choices if k.startswith(suffix)]
        if hits:
            return min(hits, key=lambda k: (not k.endswith('G'), k))
    return ''

def icon(avatars, art):
    for prefix in ('M_', 'L_', 'S_', ''):
        best = preferred([k[len(prefix):] for k in avatars if k.startswith(prefix)], art)
        if best:
            return prefix + best
    return ''

_SCRIPT_ART_NAMES = {}
_MASTER_CACHE = [None]


def _merged_inventory(progress):
    assets = {k: {} for k in ('story', 'art', 'dot', 'bg', 'avatar', 'moc', 'l2d', 'bgm', 'sound', 'vol')}
    count = 0
    if CACHE.is_dir():
        g_assets, g_count = inventory(CACHE, ROOT / 'assets.json', progress)
        for k, mapping in g_assets.items():
            assets[k].update(mapping)
        count += g_count
    pc = _packs_cache()
    if pc.is_dir():
        p_assets, p_count = inventory(pc, PACKS / 'assets.json', progress)
        for k, mapping in p_assets.items():
            for ak, av in mapping.items():
                assets[k].setdefault(ak, av)
        count += p_count
    return assets, count


def build(progress):
    assets, count = _merged_inventory(progress)
    meta, md = metadata()
    _MASTER_CACHE[0] = md
    _SCRIPT_ART_NAMES.clear()
    mod_cfg = read_abyssmod_config()
    zh, novels, manifest_novels, replacements, mods = mod_data(mod_cfg)
    sound_keys = assets['sound']
    dll = active_cubism_dll()
    l2d_ready_ids = set(assets['l2d']) & set(assets['moc']) if dll.is_file() else set()
    entries = []
    profiles = {}
    issues = []
    for k, path in sorted(assets['story'].items()):
        pref = k[:3]
        art = k[4:13] if pref in ('hmn', 'hmr', 'men') else ''
        parent = k[:-1] + '1' if pref == 'hmr' else k
        e = meta.get(k) or meta.get(parent) or {}
        name = e.get('character', '')
        if art:
            if not name and md:
                skin = md.skin_by_art(art + 'G')
                if skin:
                    name = skin.character_name
            group = 'c' + str(e.get('character_id') or art[:6])
            name = name or art
        else:
            group = pref + str(e.get('chapter') if e else k[4:10])
            name = e.get('chapter_name') or ('序章' if e.get('chapter') == 0 else SERIES[pref])
        try:
            script = load_script_text(path)
            parsed = parse_script(script)
            for _val in parsed.get('cast', {}).values():
                if '|' in _val:
                    _aid, _nm = _val.split('|', 1)
                    if _aid and _nm:
                        _SCRIPT_ART_NAMES.setdefault(_aid.upper(), _nm)
            lines = [x[2] if x[0] == 'm' else x[1] for x in parsed['ev'] if x[0] in ('m', 'n')]
            if not lines:
                raise ValueError('no dialogue')
        except Exception:
            logging.exception('Cannot parse %s', k)
            issues.append(k)
            continue
        tr = read(novels[k]) if k in novels else {}
        hits = sum(bool(tr.get(t)) for t in lines)
        av = icon(assets['avatar'], art) if art else ''
        hero = preferred(assets['art'], art) if art else ''
        bg = next((b.upper() for b in parsed['bgs'] if b.upper() in assets['bg'] and b.upper() != 'ABG18200A'), '')
        title = e.get('title') or k
        section = 'cast' if art else pref
        if group not in profiles:
            profiles[group] = dict(
                id=group, name=label(name, zh), jp=name, avatar=av,
                hero=hero, bg=bg, section=section, art=art,
            )
        p = profiles[group]
        p['bg'] = p['bg'] or bg
        p['avatar'] = p['avatar'] or av
        p['hero'] = p['hero'] or hero
        l2d_ids = parsed.get('l2ds', [])
        live = bool(l2d_ids)
        live_ready = bool(l2d_ids) and all(mid in l2d_ready_ids for mid in l2d_ids)
        vcs = parsed.get('voices', [])
        vc_have = sum(v in sound_keys for v in vcs)
        bgv_have = sum(b in sound_keys for b in parsed.get('bgvs', []))
        entries.append(dict(
            key=k, title=label(title, zh), jp=title, group=group, series=SERIES[pref],
            num=int(k[-1]) if pref == 'hmr' and k[-1].isdigit() else 0,
            desc=label(e.get('desc', ''), zh), lines=len(lines), zh=hits,
            zhOnline=(k in manifest_novels and hits == 0 and mod_cfg['translationEnabled']),
            live=live, liveReady=live_ready, voiceHave=vc_have, voiceTotal=len(vcs),
            bgvHave=bgv_have, cached=True,
            needsDownload=bool((live and not live_ready) or (vcs and vc_have < len(vcs))),
            order=e.get('order') or 0, bg=bg, art=art,
        ))
    # Also include uncached stories from MasterData so users can pick any character/story to download via the logged-in game
    cached_keys = {e['key'] for e in entries}
    for mk, e in sorted(meta.items()):
        pref = mk[:3]
        if pref not in SERIES:
            continue
        expand = [mk[:-1] + s for s in ('1', '2', '3')] if (pref == 'hmr' and mk.endswith('1')) else [mk]
        for k in expand:
            if k in cached_keys:
                continue
            cached_keys.add(k)
            art = k[4:13] if pref in ('hmn', 'hmr', 'men') else ''
            name = e.get('character', '')
            if art:
                if not name and md:
                    skin = md.skin_by_art(art + 'G')
                    if skin:
                        name = skin.character_name
                group = 'c' + str(e.get('character_id') or art[:6])
                name = name or art
            else:
                group = pref + str(e.get('chapter') if e else k[4:10])
                name = e.get('chapter_name') or ('序章' if e.get('chapter') == 0 else SERIES[pref])
            av = icon(assets['avatar'], art) if art else ''
            hero = preferred(assets['art'], art) if art else ''
            title = e.get('title') or k
            section = 'cast' if art else pref
            if group not in profiles:
                profiles[group] = dict(
                    id=group, name=label(name, zh), jp=name, avatar=av,
                    hero=hero, bg='', section=section, art=art,
                )
            p = profiles[group]
            p['avatar'] = p['avatar'] or av
            p['hero'] = p['hero'] or hero
            entries.append(dict(
                key=k, title=label(title, zh), jp=title, group=group, series=SERIES[pref],
                num=int(k[-1]) if pref == 'hmr' and k[-1].isdigit() else 0,
                desc=label(e.get('desc', ''), zh), lines=0, zh=0,
                zhOnline=(k in manifest_novels and mod_cfg['translationEnabled']),
                live=(pref == 'hmr' and k.endswith('2')), liveReady=False,
                voiceHave=0, voiceTotal=0, bgvHave=0, cached=False, needsDownload=True,
                order=e.get('order') or 0, bg='', art=art,
            ))
    groups = sorted(profiles.values(), key=lambda g: (not bool(g['avatar'] or g['hero']), g['art'], g['id']))
    entries.sort(key=lambda e: (('日常', '角色', '酒馆', '主线', '活动与支线').index(e['series']), e['order'], e['key']))
    cached_entries = [x for x in entries if x['cached']]
    installed_packs = len(pack_mod.list_installed_packs(PACKS))
    game_installed = _game_exists(GAME)
    public = dict(
        entries=entries, groups=groups, mods=mods, files=count, issues=issues,
        backdrops=sorted(assets['bg']),
        cachedTotal=len(cached_entries),
        translated=sum(x['zh'] > 0 for x in cached_entries),
        missingTranslations=sum(x['zhOnline'] for x in cached_entries),
        liveReady=sum(x['liveReady'] for x in cached_entries),
        voiced=sum(x['voiceHave'] > 0 for x in cached_entries),
        gameInstalled=game_installed,
        gameFolder=str(GAME) if game_installed else '',
        standaloneMode=not game_installed,
        installedPacks=installed_packs,
        modConfig=dict(
            installed=mod_cfg['installed'],
            dynamicMosaic=mod_cfg['dynamicMosaic'],
            voiceInterruption=mod_cfg['voiceInterruption'],
            novelLive2DScale=mod_cfg['novelLive2DScale'],
            translationEnabled=mod_cfg['translationEnabled'],
        ),
    )
    return public, assets, zh, novels, manifest_novels, replacements, mod_cfg


POSE_RE = re.compile(r'^Pose0*(\d+)$', re.I)
_FACE_PRIORITY = {
    'normal': 0, 'happy': 1, 'fun': 2, 'smile': 3, 'shy': 4,
    'sad': 5, 'anger': 6, 'surprise': 7,
}


def _face_sort_key(name, default_face=''):
    if default_face and name == default_face:
        return (-1, 0, name)
    if name in _FACE_PRIORITY:
        return (0, _FACE_PRIORITY[name], name)
    m = re.match(r'^unique0*(\d+)$', name)
    if m:
        return (1, int(m.group(1)), name)
    return (2, 0, name)


# Novel.unity: NovelCharaPosBase / _heightRootList (Tall, Mid, Short, TallPlus, Tiny).
# Keep the reference canvas coordinates available even in standalone packs.
STAND_ROOT_Y = {0: 160, 1: 102, 2: 44, 3: 210, 4: -126}


def _stand_rect(ui, center, size):
    return dict(rootY=STAND_ROOT_Y.get(ui.height_type, 102),
                cx=center[0], top=center[1] + size[1] / 2, height=size[1])


@lru_cache(16)
def layers(path, kind):
    ui = _UiBundle(path)
    tree = RectTransformTree(ui.rt_nodes)
    dot = kind == 'dot'
    body = next(x for x in ui.images if (x[0].startswith(('DotNovelCharaIcon', 'BalloonFace')) if dot else x[0] == 'Body'))
    body_img = ui.sprite_image(body[2], untrim=True)
    body_center, body_size = tree.drawn_rect(body[3])
    scale = body_size[0] / body_img.width
    root = ui.rt_of_go('Face' if dot else 'FaceContent')

    def to_body_box(sprite_id, rt_id):
        pos, dim = tree.drawn_rect(rt_id)
        w = max(1, round(dim[0] / scale))
        h = max(1, round(dim[1] / scale))
        im = ui.sprite_image(sprite_id, untrim=True).resize((w, h), Image.Resampling.LANCZOS)
        x = round((body_img.width - w) / 2 + (pos[0] - body_center[0]) / scale)
        y = round((body_img.height - h) / 2 - (pos[1] - body_center[1]) / scale)
        return im, x, y

    faces = {}
    default_face = ''
    for name, active, sprite, rt in ui.images:
        if root is None or not tree.is_descendant(rt, root):
            continue
        if name == 'Closed' and not active:
            continue
        lname = name.strip().lower()
        if not lname:
            continue
        im, x, y = to_body_box(sprite, rt)
        faces[lname] = (im, x, y)
        if active:
            faces['default'] = faces[lname]
            default_face = lname
    if not default_face and faces:
        default_face = 'normal' if 'normal' in faces else next(iter(faces))
        faces.setdefault('default', faces[default_face])

    face_names = sorted((k for k in faces if k != 'default'), key=lambda k: _face_sort_key(k, default_face))
    if not face_names:
        face_names = ['default']

    if dot:
        return dict(
            w=body_img.width, h=body_img.height,
            back=[], body=(body_img, 0, 0), front=[],
            faces=faces, face_names=face_names, default_face=default_face or 'default',
            poses=set(), default_pose=0,
        )

    # Traverse RectTransform hierarchy in exact Unity Canvas DFS draw order
    img_by_rt = {rt: (name, sprite) for name, _act, sprite, rt in ui.images}
    back_layers = []
    front_layers = []
    seen_body = False
    available_poses = set()
    default_pose = 0
    seen_ids = {}

    def walk(rt_id, anc_active=True, pose_num=0, pose_active=True):
        nonlocal seen_body, default_pose
        node = ui.rt_nodes.get(rt_id)
        if node is None:
            return
        if root is not None and rt_id == root:
            return
        gname = ui.go_name.get(node.game_object, '').strip()
        gact = ui.go_active.get(node.game_object, True)
        m = POSE_RE.match(gname)
        cur_pose = pose_num
        cur_pose_act = pose_active
        if m:
            cur_pose = int(m.group(1))
            available_poses.add(cur_pose)
            cur_pose_act = anc_active
            if anc_active and gact and not default_pose:
                default_pose = cur_pose
        eff_active = anc_active and gact
        if rt_id == body[3]:
            seen_body = True
        elif rt_id in img_by_rt:
            _nm, sp = img_by_rt[rt_id]
            im, x, y = to_body_box(sp, rt_id)
            side = 'front' if seen_body else 'back'
            clean_name = gname or _nm.strip() or f'Layer{len(back_layers) + len(front_layers) + 1}'
            base_id = f'{side}:{clean_name}'
            idx_n = seen_ids.get(base_id, 0) + 1
            seen_ids[base_id] = idx_n
            part_id = base_id if idx_n == 1 else f'{base_id}#{idx_n}'
            entry = dict(
                id=part_id,
                name=clean_name,
                img=im, x=x, y=y,
                pose=cur_pose,
                is_pose_node=bool(m),
                default_active=eff_active,
                pose_ok=cur_pose_act and (gact if not m else True),
                layer=side,
            )
            (front_layers if seen_body else back_layers).append(entry)
        for ch_rt in ui.rt_children.get(rt_id, ()):
            walk(ch_rt, eff_active, cur_pose, cur_pose_act and (True if m else gact))

    roots = [pid for pid, nd in ui.rt_nodes.items() if not nd.father or nd.father not in ui.rt_nodes]
    for r in roots:
        walk(r)
    if not default_pose and len(available_poses) > 1:
        default_pose = min(available_poses)
    return dict(
        w=body_img.width, h=body_img.height,
        stand=_stand_rect(ui, body_center, body_size) if not dot else None,
        back=back_layers, body=(body_img, 0, 0), front=front_layers,
        faces=faces, face_names=face_names, default_face=default_face or 'default',
        poses=available_poses, default_pose=default_pose,
    )


def _compose_sprite(data, face='default', pose=0, parts_state=None):
    use_pose = pose if pose and pose in data['poses'] else 0
    overrides = parts_state if isinstance(parts_state, dict) else None

    def pick_layers(items):
        out = []
        for item in items:
            if item['is_pose_node']:
                if use_pose:
                    show = (item['pose'] == use_pose and item['pose_ok'])
                else:
                    show = item['default_active']
            else:
                if overrides is not None and item['id'] in overrides:
                    show = bool(overrides[item['id']])
                elif overrides is not None and item['name'] in overrides:
                    show = bool(overrides[item['name']])
                elif use_pose:
                    pnum = item['pose']
                    show = (pnum == 0 and item['default_active']) or (pnum == use_pose and item['pose_ok'])
                else:
                    show = item['default_active']
            if show:
                out.append((item['img'], item['x'], item['y']))
        return out

    backs = pick_layers(data['back'])
    fronts = pick_layers(data['front'])
    face_key = (face or 'default').strip().lower().removeprefix('face')
    face_layer = data['faces'].get(face_key) or data['faces'].get('default') or data['faces'].get('normal')

    # Compute union canvas box so back-wings/arms/accessories extending beyond Body never clip
    x0, y0, x1, y1 = 0, 0, data['w'], data['h']
    for item in backs + fronts + ([face_layer] if face_layer else []):
        img, x, y = item
        if x < x0:
            x0 = x
        if y < y0:
            y0 = y
        if x + img.width > x1:
            x1 = x + img.width
        if y + img.height > y1:
            y1 = y + img.height
    im = Image.new('RGBA', (x1 - x0, y1 - y0), (0, 0, 0, 0))
    for img, x, y in backs:
        im.alpha_composite(img, (x - x0, y - y0))
    bimg, bx, by = data['body']
    im.alpha_composite(bimg, (bx - x0, by - y0))
    if face_layer:
        fimg, fx, fy = face_layer
        im.alpha_composite(fimg, (fx - x0, fy - y0))
    for img, x, y in fronts:
        im.alpha_composite(img, (x - x0, y - y0))
    # Keep the prefab origin stable when a pose or accessory expands the canvas.
    stand = data.get('stand')
    if stand:
        unit = stand['height'] / data['h']
        stand = dict(stand, cx=stand['cx'] + (x0 + x1 - data['w']) * unit / 2,
                     top=stand['top'] - y0 * unit, height=im.height * unit)
    return im, stand


def _stand_bytes(im):
    # In lossless mode quality controls encoder effort, not visual fidelity.
    out = io.BytesIO()
    im.save(out, 'WEBP', lossless=True, exact=True, method=0, quality=0)
    return out.getvalue()


@lru_cache(24)
def _render_preview_webp(path, kind, face, pose, parts_key):
    data = layers(path, kind)
    use_pose = pose if (pose and pose in data['poses']) else (data['default_pose'] if len(data['poses']) > 1 else 0)
    parts_state = dict(parts_key) if parts_key else None
    im, _ = _compose_sprite(data, face=face or 'default', pose=use_pose, parts_state=parts_state)
    return _stand_bytes(im)


def _load_bg_image(path, override):
    if override:
        with Image.open(override) as source:
            return source.convert('RGBA')
    env = UnityPy.load(str(path))
    sprites = [o for o in env.objects if o.type.name == 'Sprite']
    obj = sprites[0] if sprites else next(o for o in env.objects if o.type.name == 'Texture2D')
    return obj.read().image.convert('RGBA')


@lru_cache(128)
def _render_bg_thumb_webp(path, override):
    im = _load_bg_image(path, override)
    # Center-crop/fit to crisp 240x135 16:9 thumbnail
    tw, th = 240, 135
    src_ratio = im.width / max(1, im.height)
    dst_ratio = tw / th
    if src_ratio > dst_ratio:
        nw = round(im.height * dst_ratio)
        left = max(0, (im.width - nw) // 2)
        im = im.crop((left, 0, left + nw, im.height))
    elif src_ratio < dst_ratio:
        nh = round(im.width / dst_ratio)
        top = max(0, (im.height - nh) // 2)
        im = im.crop((0, top, im.width, top + nh))
    im = im.resize((tw, th), Image.Resampling.BILINEAR)
    out = io.BytesIO()
    im.save(out, 'WEBP', quality=78, method=0)
    return out.getvalue()


@lru_cache(48)
def _render_bg_webp(path, override):
    im = _load_bg_image(path, override)
    im.thumbnail((1520, 1520), Image.Resampling.BILINEAR)
    out = io.BytesIO()
    im.save(out, 'WEBP', quality=86, method=0)
    return out.getvalue()


QUEUE_KEY_RE = re.compile(r'^(?:(?:mas|men|hmn|hmr|evs)_[0-9a-z]{6,20}|art:[0-9a-z]{6,20})$', re.I)


def _ver_ge(ver, target=(1, 2, 1)):
    m = re.match(r'^v?(\d+)\.(\d+)(?:\.(\d+))?', str(ver or '').strip(), re.I)
    if not m:
        return False
    tup = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
    return tup >= target


def detect_dmm_launch():
    """Detect the legitimate DMM Game Player URI/executable for Dot Abyss X."""
    uri = ''
    # 1) Check Desktop .url shortcuts created by DMM Game Player
    desktop = Path.home() / 'Desktop'
    if desktop.is_dir():
        for p in desktop.glob('*.url'):
            try:
                txt = p.read_text('utf-8', 'ignore')
                m = re.search(r'^\s*URL\s*=\s*(dmmgameplayer://[^\r\n]+)', txt, re.I | re.M)
                if m and 'dotabyss' in m.group(1).lower():
                    uri = m.group(1).strip()
                    break
            except OSError:
                continue

    # 2) Check Windows Registry for registered dmmgameplayer:// protocol handler
    protocol_cmd = ''
    for root, sub in (
        (winreg.HKEY_CLASSES_ROOT, r'dmmgameplayer\shell\open\command'),
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Classes\dmmgameplayer\shell\open\command'),
        (winreg.HKEY_CURRENT_USER, r'Software\Classes\dmmgameplayer\shell\open\command'),
    ):
        try:
            with winreg.OpenKey(root, sub) as k:
                val, _ = winreg.QueryValueEx(k, '')
                if isinstance(val, str) and val.strip():
                    protocol_cmd = val.strip()
                    break
        except OSError:
            continue

    if not uri and protocol_cmd:
        uri = 'dmmgameplayer://play/ACL/dotabyss_x_cl/cl/win'

    exe = ''
    for cand in (
        Path(r'C:\Program Files\DMMGamePlayer\DMMGamePlayer.exe'),
        Path(r'C:\Program Files (x86)\DMMGamePlayer\DMMGamePlayer.exe'),
        Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'DMMGamePlayer' / 'DMMGamePlayer.exe',
    ):
        if cand.is_file():
            exe = str(cand)
            break

    return dict(uri=uri, protocolRegistered=bool(protocol_cmd), exe=exe)


@lru_cache(32)
def _picture_bytes(path, kind, face, override):
    stand = None
    if override:
        with Image.open(override) as source:
            im = source.convert('RGBA')
        if kind == 'art':
            try:
                ui = _UiBundle(path)
                body = ui.rt_of_go('Body')
                stand = _stand_rect(ui, *RectTransformTree(ui.rt_nodes).drawn_rect(body))
            except Exception:
                logging.debug('No prefab anchor for replacement %s', path, exc_info=True)
    elif kind in ('art', 'dot'):
        pose = 0
        if '#p' in face:
            face, _, pstr = face.partition('#p')
            if pstr.isdigit():
                pose = int(pstr)
        data = layers(path, kind)
        im, stand = _compose_sprite(data, face=face, pose=pose, parts_state=None)
    else:
        env = UnityPy.load(str(path))
        sprites = [o for o in env.objects if o.type.name == 'Sprite']
        obj = sprites[0] if sprites else next(o for o in env.objects if o.type.name == 'Texture2D')
        im = obj.read().image
    if kind in ('art', 'dot'):
        return _stand_bytes(im), stand
    limit = {'avatar': 220, 'bg': 1520}[kind]
    im.thumbnail((limit, limit), Image.Resampling.BILINEAR)
    out = io.BytesIO()
    im.save(out, 'WEBP', quality=88, method=1)
    return out.getvalue(), stand

def frames(key, assets, zh, novels, manifest_novels, mod_cfg):
    parsed = parse_script(load_script_text(assets['story'][key]))
    trans = read(novels[key]) if key in novels else {}
    # If AbyssMod translation is enabled and this story is listed in manifest but not cached yet, fetch on demand
    if not trans and mod_cfg.get('translationEnabled') and (not manifest_novels or key in manifest_novels):
        fetched = fetch_novel_translation(key, mod_cfg)
        if fetched:
            dest, trans = fetched
            novels[key] = dest
    sound_keys = assets['sound']
    bgm_keys = assets['bgm']
    l2d_ready_ids = set(assets['l2d']) & set(assets['moc']) if active_cubism_dll().is_file() else set()

    cast = {}
    bg = ''
    bgm = ''
    bgv = ''
    l2d = ''
    l2d_scene = 'scene01_loop'
    l2d_scene_changed = False
    l2d_pose = {}
    pending_motions = []
    pending_se = []
    pending_fade = None
    pending_flash = None
    fx_blur = False
    fx_dim = 0.0
    fx_tint = None
    fx_bgc = None
    fx_screen = {}
    fx_lw = None
    fx_pt = ''
    adult_ui = False
    pages = []

    for op, *a in parsed['ev']:
        slot = a[0] if a else ''
        if op == 'b':
            if slot.upper() != 'ABG18200A':
                bg = slot.upper()
                fx_bgc = None
        elif op == 'clr':
            scope = (a[0] if a else 'ALL').upper()
            if scope in ('', 'ALL', 'CHARA'):
                cast = {}
            if scope in ('', 'ALL', 'EFFECT'):
                fx_tint = None
                fx_lw = None
                fx_pt = ''
                fx_screen = {}
                fx_blur = False
            if scope in ('', 'ALL', 'SUBIMAGE'):
                fx_dim = 0.0
            if scope in ('', 'ALL'):
                adult_ui = False
        elif op == 'aui':
            adult_ui = bool(a[0])
        elif op == '+':
            art = a[1].upper()
            kind = 'dot' if parsed['dot_stage'] and art in assets['dot'] else 'art'
            name = art if art in assets[kind] else preferred(assets[kind], art) if len(art) >= 6 else ''
            if not name and len(art) >= 6:
                kind = 'avatar'
                name = icon(assets['avatar'], art)
            cast[slot] = dict(id=name, kind=kind, show=False, face='normal', pose=0, x=50, scale=1, who=a[2])
        elif op == 'l2d':
            mid = a[0]
            l2d = mid if mid and mid in l2d_ready_ids else ''
            l2d_scene = 'scene01_loop'
            l2d_scene_changed = bool(l2d)
            l2d_pose = {}
            pending_motions = []
        elif op == 'lm':
            mot, delay = a[0], float(a[1])
            pending_motions.append([mot, delay])
            grp = _motion_group(mot)
            if grp == 'scene':
                l2d_scene = mot.lower()
                l2d_scene_changed = True
            elif grp and delay == 0.0:
                if mot.lower().endswith('reset'):
                    l2d_pose.pop(grp, None)
                else:
                    l2d_pose[grp] = mot
        elif op == 'bgm':
            bname = a[0]
            bgm = bname if bname and bname in bgm_keys else ''
        elif op == 'bgv':
            vname = a[0]
            bgv = vname if vname and vname in sound_keys else ''
        elif op == 'se':
            sname, delay = a[0], float(a[1])
            if sname in sound_keys:
                pending_se.append([sname, delay])
        elif op == 'fade':
            direction, color, dur = a[0], a[1], float(a[2])
            if direction == 'in':
                pending_fade = [color, min(2.0, max(0.25, dur))]
        elif op == 'blur':
            fx_blur = bool(a[0])
        elif op == 'dim':
            fx_dim = float(a[0])
        elif op == 'tint':
            fx_tint = a if a[3] > 0.005 else None
        elif op == 'bgc':
            fx_bgc = None if (a[0] >= 250 and a[1] >= 250 and a[2] >= 250) else a
        elif op == 'fx':
            kind, on, strength = a[0], bool(a[1]), float(a[2])
            if on:
                fx_screen[kind] = strength
            else:
                fx_screen.pop(kind, None)
        elif op == 'lw':
            fx_lw = [a[1], a[2]] if a[0] else None
        elif op == 'flash':
            pending_flash = a
        elif op == 'pt':
            fx_pt = a[0]
        elif op in ('m', 'n'):
            if op == 'm':
                speaker, body = a[0], a[1]
                active = a[2] if len(a) > 2 else ''
                voice_id = a[3] if len(a) > 3 else ''
                is_center = False
            else:
                speaker, body, active, voice_id = '', a[0], '', ''
                is_center = len(a) > 1 and a[1] == 'c'
            if not body.strip():
                continue
            chars = [
                dict(
                    s,
                    face=(f"{s['face']}#p{s['pose']}" if s.get('pose') else s['face']),
                    active=bool(k == active or (speaker and s['who'] == speaker)),
                )
                for k, s in cast.items()
                if s['show'] and s['id'] and -15 < s['x'] < 115
            ]
            pose_snapshot = list(l2d_pose.values())
            for mot, delay in pending_motions:
                if delay > 0.0:
                    grp = _motion_group(mot)
                    if grp == 'scene':
                        l2d_scene = mot.lower()
                    elif grp:
                        if mot.lower().endswith('reset'):
                            l2d_pose.pop(grp, None)
                        else:
                            l2d_pose[grp] = mot
            page = dict(
                jp=body, cn=trans.get(body, ''), name=speaker, zh=label(speaker, zh),
                bg=bg if bg in assets['bg'] else '', cast=chars,
                voice=voice_id if voice_id and voice_id in sound_keys else '',
                bgm=bgm, bgv=bgv,
            )
            if pending_se:
                page['se'] = pending_se
            if pending_fade:
                page['fade'] = pending_fade
            fx = {}
            if fx_blur:
                fx['blur'] = True
            if fx_dim > 0.01:
                fx['dim'] = fx_dim
            if fx_tint:
                fx['tint'] = fx_tint
            if fx_bgc:
                fx['bgc'] = fx_bgc
            if fx_screen:
                fx['screen'] = dict(fx_screen)
            if fx_lw:
                fx['lw'] = fx_lw
            if fx_pt:
                fx['pt'] = fx_pt
            if pending_flash:
                fx['flash'] = pending_flash
            if fx:
                page['fx'] = fx
            if is_center:
                page['center'] = True
            if adult_ui or l2d:
                page['adultUi'] = True
            if l2d:
                page['l2d'] = l2d
                page['scene'] = l2d_scene
                if l2d_scene_changed:
                    page['sceneChange'] = True
                if pending_motions:
                    page['motions'] = pending_motions
                if pose_snapshot:
                    page['pose'] = pose_snapshot
            pages.append(page)
            pending_motions = []
            pending_se = []
            pending_fade = None
            pending_flash = None
            l2d_scene_changed = False
        elif slot in cast:
            s = cast[slot]
            if op in ('sh', 'h'):
                s['show'] = op == 'sh'
            elif op == 'x':
                s['x'] = a[1]
            elif op == 'y':
                s['y'] = a[1]
            elif op == 's':
                s['scale'] = a[1]
            elif op == 'f' and not a[1].startswith('Eye'):
                s['face'] = a[1].lower().removeprefix('face')
            elif op == 'p':
                s['pose'] = int(a[1])
    return pages


class Theater:
    def __init__(self):
        self._data = None
        self._progress = '正在读取本机资源…'
        self._scan = threading.Lock()
        self._image = threading.Lock()
        self._preview_lock = threading.Lock()
        self._warm_gen = 0
        self._bg_lock = threading.Lock()
        self._save = threading.Lock()
        self._l2d_lock = threading.Lock()
        self._l2d_sessions = {}
        self._last_change = 0
        self._native_busy = threading.Lock()
        self._bridge_lock = threading.Lock()
        self._watched_folders = set()
        self._rev = 0
        self._media_url = ''
        self._media_token = ''
        self._preview_cache = None
        # Persistent download queue state
        self._q_lock = threading.Lock()
        self._q_wakeup = threading.Event()
        self._q_state = 'idle'
        self._q_items = []
        self._q_active = ''
        self._q_active_progress = {}
        self._q_message = ''
        self._q_needs_refresh = False
        self._q_cancel_req = False
        self._q_auto_launch = False
        self._q_launched_at = 0.0
        self._q_finished_at = 0.0
        self._q_worker_started = False
        self._q_game_online = False
        self._q_game_ready = False
        self._q_probe_at = 0.0
        # Resource pack export/import state
        self._pack_lock = threading.Lock()
        self._pack_cancel_ev = threading.Event()
        self._pack_op = {
            'op': 'idle', 'state': 'idle',
            'done': 0, 'total': 0, 'bytes': 0, 'percent': 0.0,
            'message': '', 'error': '', 'result': None, 'needsRefresh': False,
        }
        self._pack_finished_at = 0.0

    def set_media(self, url, token):
        self._media_url = url
        self._media_token = token

    def media_info(self):
        return {'url': self._media_url, 'token': self._media_token}

    def progress(self):
        return self._progress

    def library(self, force=False):
        with self._scan:
            if not self._data or force:
                def update(n):
                    self._progress = f'已检查 {n:,} 个本地文件…'
                self._progress = '正在读取本机资源…'
                fresh = build(update)
                if self._data:
                    with self._image:
                        _picture_bytes.cache_clear()
                        layers.cache_clear()
                    with self._preview_lock:
                        self._warm_gen += 1
                        _render_preview_webp.cache_clear()
                    with self._bg_lock:
                        _render_bg_thumb_webp.cache_clear()
                        _render_bg_webp.cache_clear()
                    clear_audio_caches()
                    with self._l2d_lock:
                        self._l2d_sessions.clear()
                self._data = fresh
                self._preview_cache = None
                self._progress = ''
            return self._data[0]

    def sync_translations(self):
        """Download all missing story translations listed in AbyssMod manifest into AbyssMod cache."""
        if not self._data:
            return {'fetched': 0, 'total': 0}
        pub, assets, _, novels, manifest_novels, _, mod_cfg = self._data
        if not mod_cfg.get('translationEnabled'):
            return {'fetched': 0, 'total': 0}
        missing = [e['key'] for e in pub['entries'] if e['cached'] and e['key'] not in novels and (not manifest_novels or e['key'] in manifest_novels)]
        if not missing:
            return {'fetched': 0, 'total': 0}
        fetched = 0
        done = 0
        self._progress = f'正在从 AbyssMod 源补全汉化 (0/{len(missing)})…'
        def job(k):
            return k, fetch_novel_translation(k, mod_cfg)
        try:
            with ThreadPoolExecutor(max_workers=6) as pool:
                for k, res in pool.map(job, missing):
                    done += 1
                    if res:
                        fetched += 1
                    self._progress = f'正在从 AbyssMod 源补全汉化 ({done}/{len(missing)})…'
        finally:
            self._progress = ''
        if fetched:
            self.library(force=True)
        return {'fetched': fetched, 'total': len(missing)}

    def _image_data(self, kind, name, face='normal'):
        if kind not in ('art', 'avatar', 'bg', 'dot') or not name:
            return b'', None
        _, assets, _, _, _, repl, _ = self._data
        path = assets[kind].get(name)
        if not path:
            return b'', None
        token = ('COMMON_CHARAICON_' + name if kind == 'avatar' else name).upper()
        try:
            with self._image:
                return _picture_bytes(path, kind, face if kind in ('art', 'dot') else '', repl.get(token))
        except Exception:
            logging.exception('Image %s %s', kind, name)
            return b'', None

    def image(self, kind, name, face='normal', with_layout=False):
        raw, stand = self._image_data(kind, name, face)
        if not raw:
            return ''
        url = 'data:image/webp;base64,' + base64.b64encode(raw).decode('ascii')
        return dict(url=url, stand=stand) if with_layout else url

    def preview_catalog(self):
        if not self._data:
            self.library(False)
        if self._preview_cache is not None:
            return self._preview_cache
        pub, assets, zh, _, _, _, _ = self._data
        md = _MASTER_CACHE[0]
        if md is None:
            _, md = metadata()
            _MASTER_CACHE[0] = md

        group_by_prefix = {}
        for g in pub.get('groups', []):
            if g.get('section') == 'cast' and g.get('art'):
                group_by_prefix.setdefault(g['art'][:6], g)

        chars = {}
        for kind in ('art', 'dot'):
            for aid in sorted(assets[kind]):
                prefix = aid[:6]
                skin = None
                if md is not None:
                    skin = md.skin_by_art(aid) or md.skin_by_art(aid + 'G') or md.skin_by_art(prefix + '000G')
                g_match = group_by_prefix.get(prefix)
                if g_match:
                    gid = g_match['id']
                    jp_name = g_match.get('jp') or ''
                    cn_name = g_match.get('name') or ''
                    avatar = g_match.get('avatar') or ''
                else:
                    gid = ('c' + str(skin.character_id)) if (skin and skin.character_id) else ('c' + prefix)
                    jp_name = (skin.character_name if skin else '') or _SCRIPT_ART_NAMES.get(aid) or _SCRIPT_ART_NAMES.get(prefix + '000') or ''
                    if not jp_name and prefix == '199901':
                        jp_name = '主人公'
                    cn_name = ('指挥官' if jp_name == '主人公' else label(jp_name, zh)) if jp_name else aid
                    avatar = ''
                av = icon(assets['avatar'], aid)
                if gid not in chars:
                    chars[gid] = dict(
                        id=gid,
                        name=cn_name or aid,
                        jp=jp_name,
                        avatar=avatar or av,
                        stands=[],
                        _sort_key=aid,
                    )
                entry = chars[gid]
                if not entry['avatar'] and av:
                    entry['avatar'] = av
                if entry['name'] == entry['_sort_key'] and cn_name and cn_name != aid:
                    entry['name'] = cn_name
                if not entry['jp'] and jp_name:
                    entry['jp'] = jp_name

                skin_exact = md.skin_by_art(aid) if md is not None else None
                skin_lbl = label(skin_exact.skin_name, zh) if (skin_exact and skin_exact.skin_name) else ''
                variant = aid[6:] if len(aid) > 6 else ''
                if kind == 'dot':
                    if skin_lbl:
                        slabel = f'像素 · {skin_lbl}'
                    elif variant and variant not in ('000', '000G'):
                        slabel = f'像素 · {variant}'
                    else:
                        slabel = '像素立绘'
                else:
                    if skin_lbl:
                        slabel = f'{skin_lbl} (特别)' if aid.endswith('X') else skin_lbl
                    elif aid.endswith('X'):
                        slabel = '特别衣装 (X)'
                    elif variant and variant not in ('000', '000G'):
                        slabel = f'立绘 · {variant}'
                    else:
                        slabel = '标准立绘'
                entry['stands'].append(dict(id=aid, kind=kind, label=slabel))

        def _char_order(c):
            sk = c['_sort_key']
            if sk.startswith('1999'):
                cat = 2
            elif sk.startswith('1'):
                cat = 0
            elif sk.startswith('3'):
                cat = 1
            else:
                cat = 3
            return (cat, sk, c['id'])

        characters = []
        for c in sorted(chars.values(), key=_char_order):
            c['stands'].sort(key=lambda s: (0 if s['kind'] == 'art' else 1, s['id']))
            characters.append(dict(
                id=c['id'],
                name=c['name'],
                jp=c['jp'],
                avatar=c['avatar'],
                stands=c['stands'],
            ))

        backgrounds = [
            dict(id=bg_id, label=bg_id)
            for bg_id in sorted(assets['bg'])
            if bg_id != 'ABG18200A'
        ]
        if 'ABG18200A' in assets['bg']:
            backgrounds.append(dict(id='ABG18200A', label='ABG18200A (暗幕)'))

        self._preview_cache = dict(characters=characters, backgrounds=backgrounds)
        return self._preview_cache

    def sprite_options(self, kind, art_id):
        if not self._data:
            self.library(False)
        if kind not in ('art', 'dot') or not art_id:
            return dict(faces=[], defaultFace='default', poses=[], defaultPose=0, parts=[])
        _, assets, _, _, _, _, _ = self._data
        path = assets[kind].get(art_id)
        if not path:
            return dict(faces=[], defaultFace='default', poses=[], defaultPose=0, parts=[])
        try:
            with self._image:
                data = layers(path, kind)
        except Exception:
            logging.exception('sprite_options %s %s', kind, art_id)
            return dict(faces=[], defaultFace='default', poses=[], defaultPose=0, parts=[])
        poses = sorted(data['poses']) if len(data['poses']) > 1 else []
        default_pose = data['default_pose'] if poses else 0
        parts = [
            dict(
                id=item['id'],
                name=item['name'],
                defaultOn=bool(item['default_active']),
                layer=item['layer'],
            )
            for item in (data['back'] + data['front'])
            if not item['is_pose_node']
        ]
        # Warm the default accessory combination used by the preview UI.
        self._warm_gen += 1
        gen = self._warm_gen
        faces_to_warm = list(data['face_names'])[:8]
        defaults = tuple(sorted((pt['id'], pt['defaultOn']) for pt in parts))
        threading.Thread(
            target=self._prewarm_sprite,
            args=(gen, path, kind, faces_to_warm, default_pose, defaults),
            name='SpritePrewarm',
            daemon=True,
        ).start()
        return dict(
            faces=list(data['face_names']),
            defaultFace=data['default_face'],
            poses=poses,
            defaultPose=default_pose,
            parts=parts,
        )

    def _prewarm_sprite(self, gen, path, kind, faces, pose, defaults):
        try:
            for f in faces:
                if gen != self._warm_gen:
                    return
                with self._preview_lock:
                    if gen != self._warm_gen:
                        return
                    _render_preview_webp(path, kind, f, pose, defaults)
                time.sleep(0.005)
        except Exception:
            pass

    def preview_sprite_webp(self, kind, art_id, face='default', pose=0, parts_state=None):
        if not self._data:
            self.library(False)
        if kind not in ('art', 'dot') or not art_id:
            return b''
        _, assets, _, _, _, _, _ = self._data
        path = assets[kind].get(art_id)
        if not path:
            return b''
        try:
            pnum = int(pose) if pose else 0
        except (TypeError, ValueError):
            pnum = 0
        if isinstance(parts_state, dict) and parts_state:
            parts_key = tuple(sorted((str(k), bool(v)) for k, v in parts_state.items()))
        else:
            parts_key = ()
        face_key = (face or 'default').strip().lower()
        try:
            with self._preview_lock:
                return _render_preview_webp(path, kind, face_key, pnum, parts_key)
        except Exception:
            logging.exception('preview_sprite_webp %s %s', kind, art_id)
            return b''

    def preview_bg_thumb_webp(self, bg_id):
        if not self._data:
            self.library(False)
        if not bg_id:
            return b''
        _, assets, _, _, _, repl, _ = self._data
        key = str(bg_id).upper()
        path = assets['bg'].get(key)
        if not path:
            return b''
        try:
            with self._bg_lock:
                return _render_bg_thumb_webp(path, repl.get(key))
        except Exception:
            logging.exception('preview_bg_thumb_webp %s', bg_id)
            return b''

    def preview_bg_webp(self, bg_id):
        if not self._data:
            self.library(False)
        if not bg_id:
            return b''
        _, assets, _, _, _, repl, _ = self._data
        key = str(bg_id).upper()
        path = assets['bg'].get(key)
        if not path:
            return b''
        try:
            with self._bg_lock:
                return _render_bg_webp(path, repl.get(key))
        except Exception:
            logging.exception('preview_bg_webp %s', bg_id)
            return b''

    def preview_image(self, kind, art_id, face='default', pose=0, parts_state=None):
        raw = self.preview_sprite_webp(kind, art_id, face=face, pose=pose, parts_state=parts_state)
        if not raw:
            return ''
        return 'data:image/webp;base64,' + base64.b64encode(raw).decode('ascii')

    def audio_wav(self, kind, cue):
        if not self._data or not cue:
            return b''
        _, assets, _, _, _, _, _ = self._data
        key = cue.lower()
        try:
            if kind == 'bgm':
                path = assets['bgm'].get(key)
                return bgm_wav(path) if path else b''
            path = assets['sound'].get(key)
            return cue_wav(path, key) if path else b''
        except Exception:
            logging.exception('Audio decode failed %s %s', kind, cue)
            return b''

    def l2d_session(self, model_id):
        dll = active_cubism_dll()
        if not self._data or not model_id or not dll.is_file():
            return None
        with self._l2d_lock:
            sess = self._l2d_sessions.get(model_id)
            if sess is not None:
                return sess
            _, assets, _, _, _, _, _ = self._data
            moc = assets['moc'].get(model_id)
            prefab = assets['l2d'].get(model_id)
            if not moc or not prefab:
                return None
            if len(self._l2d_sessions) >= 2:
                oldest = next(iter(self._l2d_sessions))
                self._l2d_sessions.pop(oldest, None)
            sess = Live2DSession(dll, moc, prefab, vol_map=assets.get('vol'))
            self._l2d_sessions[model_id] = sess
            return sess

    def play(self, key):
        pub, assets, zh, novels, manifest_novels, _, mod_cfg = self._data
        was_cached = key in novels
        result = frames(key, assets, zh, novels, manifest_novels, mod_cfg)
        if not was_cached and key in novels:
            hits = sum(bool(p['cn']) for p in result)
            for e in pub['entries']:
                if e['key'] == key:
                    e['zh'] = hits
                    e['zhOnline'] = False
                    break
            pub['translated'] = sum(x['zh'] > 0 for x in pub['entries'])
            pub['missingTranslations'] = sum(x['zhOnline'] for x in pub['entries'])
        return result

    def preferences(self):
        return read(STATE / 'reader.json')

    def save(self, rev, value):
        with self._save:
            if rev > self._rev:
                atomic(STATE / 'reader.json', json.dumps(value, ensure_ascii=False))
                self._rev = rev

    def native(self, key):
        if not self._native_busy.acquire(blocking=False):
            return 'busy'
        try:
            return self._native_play(key)
        finally:
            self._native_busy.release()

    def _select_game_folder(self, folder):
        folder = Path(folder).resolve()
        if not _game_exists(folder):
            return dict(ok=False, message='请选择包含 ドットアビスX.exe 和 ドットアビスX_Data 的游戏根目录。')
        with self._scan, self._bridge_lock, self._q_lock, self._pack_lock:
            if self._q_state in ('launching', 'waiting_login', 'downloading') or self._pack_op['state'] == 'running':
                return dict(ok=False, message='请先结束下载或资源包任务，再切换游戏目录。')
            atomic(STATE / 'game.json', json.dumps({'folder': str(folder)}, ensure_ascii=False))
            _use_game(folder)
            self._q_game_online = self._q_game_ready = False
            self._q_probe_at = self._q_launched_at = 0
            self._monitor()
        return dict(ok=True, message=_download_problem() or '已关联游戏目录：' + str(folder))

    def _bridge_alive(self):
        if not _game_exists(GAME):
            return False
        kernel = ctypes.WinDLL('kernel32')
        kernel.OpenEventW.restype = ctypes.c_void_p
        handle = kernel.OpenEventW(0x100000, False, r'Local\DotAbyssTheaterBridge')
        if not handle:
            return False
        kernel.CloseHandle(ctypes.c_void_p(handle))
        return True

    def _game_hwnd(self):
        try:
            return ctypes.windll.user32.FindWindowW(None, 'ドットアビスX') or 0
        except Exception:
            return 0

    def _bridge_cmd_with_id(self, payload, wait_sec=5.0):
        with self._bridge_lock:
            if not self._bridge_alive():
                return '', 'offline'
            ident = uuid.uuid4().hex
            try:
                atomic(BRIDGE_STATE / 'request.txt', ident + ' ' + payload)
            except OSError:
                logging.exception('Cannot write to game bridge directory %s', BRIDGE_STATE)
                return '', 'unwritable'
            steps = max(1, int(wait_sec / 0.12))
            for _ in range(steps):
                time.sleep(0.12)
                try:
                    text = (BRIDGE_STATE / 'reply.txt').read_text('utf-8-sig').strip()
                    if text.startswith(ident + ' '):
                        return ident, text.split(' ', 1)[1]
                except OSError:
                    pass
            return ident, 'timeout'

    def _bridge_cmd(self, payload, wait_sec=5.0):
        _, res = self._bridge_cmd_with_id(payload, wait_sec=wait_sec)
        return res

    def _probe_bridge(self):
        """Probe bridge plugin status. Returns (online, ready, version, state)."""
        if not self._bridge_alive():
            return False, False, '', 'offline'
        res = self._bridge_cmd('ping 1', wait_sec=1.6)
        if res in ('offline', 'timeout', 'unwritable'):
            return False, False, '', res
        if ':' in res:
            ver, _, st = res.partition(':')
            st_low = st.strip().lower()
            ready = st_low in ('home', 'ready', 'outgame', 'ok')
            return True, ready, ver.strip(), st_low
        if res == 'v1.1.4' or res.startswith('v1.2'):
            return True, True, res.strip(), 'ready'
        return True, False, res.strip(), 'legacy'

    def bridge_status(self):
        online, ready, ver, st = self._probe_bridge()
        if not online:
            return 'offline'
        if ready:
            return 'ready'
        if ver.startswith('v1.2'):
            return 'loading'
        return 'legacy'

    def launch_game(self, dry_run=False):
        """Legitimately wake or launch Dot Abyss X via DMM Game Player (never bypasses auth)."""
        info = detect_dmm_launch()
        hwnd = self._game_hwnd()
        if self._bridge_alive() or hwnd:
            if hwnd and not dry_run:
                try:
                    ctypes.windll.user32.ShowWindow(hwnd, 9)
                except Exception:
                    pass
            return {
                'ok': True,
                'method': 'already_running',
                'uri': info['uri'],
                'message': '游戏已在运行中',
            }
        if info['uri']:
            try:
                if not dry_run:
                    os.startfile(info['uri'])
                return {
                    'ok': True,
                    'method': 'dmm_uri',
                    'uri': info['uri'],
                    'message': '已通过 DMM Game Player 唤醒游戏，请在游戏窗口完成登录',
                }
            except Exception as e:
                logging.warning('Failed to launch via DMM URI %s: %s', info['uri'], e)
        if info['exe']:
            try:
                if not dry_run:
                    subprocess.Popen([info['exe']], close_fds=True)
                return {
                    'ok': True,
                    'method': 'dmm_exe',
                    'uri': info['exe'],
                    'message': '已打开 DMM Game Player，请从中启动并登录游戏',
                }
            except Exception as e:
                logging.warning('Failed to launch DMMGamePlayer.exe: %s', e)
        return {
            'ok': False,
            'method': 'none',
            'uri': '',
            'message': '未检测到 DMM Game Player，请手动通过 DMM 启动并登录游戏',
        }

    def _story_title(self, key):
        k = str(key or '').strip().lower()
        if k.startswith('art:'):
            raw = k[4:].upper()
            prefix = raw[:6]
            cname = ''
            if self._data:
                pub, _, zh, _, _, _, _ = self._data
                for g in pub.get('groups', []):
                    if g.get('section') == 'cast' and g.get('art', '')[:6] == prefix:
                        cname = g.get('name') or ''
                        break
                if not cname:
                    md = _MASTER_CACHE[0]
                    if md is not None:
                        skin = md.skin_by_art(raw) or md.skin_by_art(raw + 'G') or md.skin_by_art(prefix + '000G')
                        if skin and skin.character_name:
                            cname = label(skin.character_name, zh)
                if not cname:
                    jp = _SCRIPT_ART_NAMES.get(raw) or _SCRIPT_ART_NAMES.get(prefix + '000') or ''
                    if jp:
                        cname = label(jp, zh)
                    elif prefix == '199901':
                        cname = '指挥官'
            return f'角色立绘 · {cname or raw}'
        if self._data:
            pub = self._data[0]
            entries = pub.get('entries', [])
            groups = {g['id']: g['name'] for g in pub.get('groups', [])}
            for e in entries:
                if e['key'] == k:
                    gname = groups.get(e.get('group', ''), '')
                    t = e.get('title') or k
                    num = e.get('num') or 0
                    suffix = (' · ' + ('', '前篇', '中篇', '后篇')[num]) if 1 <= num <= 3 else ''
                    return f'{gname} · {t}{suffix}' if gname else f'{t}{suffix}'
        return k

    def download_center(self):
        """Return structured Download Center inventory across 5 top categories:
        art (立绘), tavern (角色寝室), chara (角色剧情), main (主线), event (活动与支线).
        """
        if not self._data:
            self.library(False)
        pub, assets, zh, _, _, _, _ = self._data
        md = _MASTER_CACHE[0]
        if md is None:
            _, md = metadata()
            _MASTER_CACHE[0] = md

        groups_by_id = {g['id']: g for g in pub.get('groups', [])}
        group_order = {g['id']: i for i, g in enumerate(pub.get('groups', []))}

        def _make_stats(items):
            c = sum(1 for it in items if it['status'] == 'complete')
            inc = sum(1 for it in items if it['status'] == 'incomplete')
            m = sum(1 for it in items if it['status'] == 'missing')
            return {'total': len(items), 'complete': c, 'incomplete': inc, 'missing': m}

        # 1) Category: art (立绘) — all MasterData characters + cached-only NPC stands
        art_groups = []
        covered_prefixes = set()
        skins_by_cid = {}
        if md is not None:
            for row in md.tables.get('m_character_skins', []):
                try:
                    cid = int(row[1])
                    aid = str(row[11]).strip().upper()
                    if aid:
                        skins_by_cid.setdefault(cid, []).append(aid)
                except (IndexError, ValueError, TypeError):
                    continue
            for row in md.tables.get('m_characters', []):
                try:
                    cid = int(row[0])
                    jp = str(row[1])
                except (IndexError, ValueError, TypeError):
                    continue
                skin_aids = skins_by_cid.get(cid) or []
                if not skin_aids:
                    continue
                # Prefer *000G as primary base stand
                skin_aids.sort(key=lambda a: (not a.endswith('000G'), not a.endswith('G'), a))
                primary_aid = skin_aids[0]
                prefix = primary_aid[:6]
                covered_prefixes.add(prefix)
                base_id = primary_aid.rstrip('GX')
                if not base_id.endswith('000'):
                    z_hit = next((a.rstrip('GX') for a in skin_aids if a.rstrip('GX').endswith('000')), '')
                    if z_hit:
                        base_id = z_hit

                cached_arts = sorted(k for k in assets['art'] if k.startswith(prefix))
                cached_dots = sorted(k for k in assets['dot'] if k.startswith(prefix))
                av = icon(assets['avatar'], base_id)
                has_art = bool(cached_arts)
                has_dot = bool(cached_dots)
                has_av = bool(av)
                tags = []
                if has_art:
                    tags.append('标准立绘')
                    if any(k.endswith('X') for k in cached_arts):
                        tags.append('特别衣装')
                if has_dot:
                    tags.append('像素立绘')
                if has_av:
                    tags.append('头像')
                if not has_art:
                    tags.append('未缓存')
                status = 'complete' if has_art else 'missing'
                title_parts = [t for t in tags if t != '未缓存']
                gid = 'c' + str(cid)
                g_pub = groups_by_id.get(gid)
                cn = (g_pub['name'] if g_pub else '') or label(jp, zh)
                item = {
                    'key': 'art:' + base_id.lower(),
                    'title': ' / '.join(title_parts) if title_parts else '标准立绘 / 像素 / 头像',
                    'status': status,
                    'tags': tags,
                    'artId': cached_arts[0] if cached_arts else '',
                    'hasArt': has_art,
                    'hasDot': has_dot,
                    'hasAvatar': has_av,
                }
                st = _make_stats([item])
                art_groups.append({
                    'id': gid,
                    'name': cn,
                    'jp': jp,
                    'avatar': av or (g_pub['avatar'] if g_pub else ''),
                    'total': st['total'],
                    'complete': st['complete'],
                    'incomplete': st['incomplete'],
                    'missing': st['missing'],
                    'stats': st,
                    'items': [item],
                    '_sort': (0, base_id, gid),
                })

        # Add cached-only NPC stands (e.g. 300201000 Alicia, 300301000 Lydia, 300801000 Aura, 199901, 4xxx)
        npc_by_prefix = {}
        for kind in ('art', 'dot'):
            for aid in sorted(assets[kind]):
                prefix = aid[:6]
                if prefix in covered_prefixes:
                    continue
                npc_by_prefix.setdefault(prefix, {'art': [], 'dot': []})[kind].append(aid)
        for prefix, d in sorted(npc_by_prefix.items()):
            cached_arts = sorted(d['art'])
            cached_dots = sorted(d['dot'])
            first_aid = (cached_arts or cached_dots)[0]
            base_id = first_aid.rstrip('GX')
            av = icon(assets['avatar'], base_id)
            has_art = bool(cached_arts)
            has_dot = bool(cached_dots)
            has_av = bool(av)
            jp = _SCRIPT_ART_NAMES.get(first_aid) or _SCRIPT_ART_NAMES.get(base_id) or _SCRIPT_ART_NAMES.get(prefix + '000') or ''
            if not jp and prefix == '199901':
                jp = '主人公'
            cn = ('指挥官' if jp == '主人公' else label(jp, zh)) if jp else base_id
            tags = []
            if has_art:
                tags.append('标准立绘')
            if has_dot:
                tags.append('像素立绘')
            if has_av:
                tags.append('头像')
            if not has_art:
                tags.append('未缓存')
            status = 'complete' if has_art else 'missing'
            title_parts = [t for t in tags if t != '未缓存']
            gid = 'c' + prefix
            item = {
                'key': 'art:' + base_id.lower(),
                'title': ' / '.join(title_parts) if title_parts else '标准立绘 / 像素 / 头像',
                'status': status,
                'tags': tags,
                'artId': cached_arts[0] if cached_arts else '',
                'hasArt': has_art,
                'hasDot': has_dot,
                'hasAvatar': has_av,
            }
            st = _make_stats([item])
            cat_ord = 1 if prefix.startswith('3') else (2 if prefix.startswith('1999') else 3)
            art_groups.append({
                'id': gid,
                'name': cn,
                'jp': jp,
                'avatar': av,
                'total': st['total'],
                'complete': st['complete'],
                'incomplete': st['incomplete'],
                'missing': st['missing'],
                'stats': st,
                'items': [item],
                '_sort': (cat_ord, base_id, gid),
            })

        art_groups.sort(key=lambda g: g['_sort'])
        for g in art_groups:
            g.pop('_sort', None)

        def _story_item(e):
            if not e['cached']:
                status = 'missing'
            elif e['needsDownload']:
                status = 'incomplete'
            else:
                status = 'complete'
            tags = []
            if e['live']:
                tags.append('Live2D' if e['liveReady'] else '缺Live2D')
            if e['voiceTotal'] > 0:
                if e['voiceHave'] >= e['voiceTotal']:
                    tags.append('全语音')
                elif e['voiceHave'] > 0:
                    tags.append(f"语音 {e['voiceHave']}/{e['voiceTotal']}")
                else:
                    tags.append('缺语音')
            if e['zh'] > 0:
                tags.append('简中' if e['zh'] >= e['lines'] else '部分汉化')
            elif e['zhOnline']:
                tags.append('可补汉化')
            return {
                'key': e['key'],
                'title': e['title'],
                'num': e['num'],
                'series': e['series'],
                'status': status,
                'cached': e['cached'],
                'needsDownload': e['needsDownload'],
                'live': e['live'],
                'liveReady': e['liveReady'],
                'voiceHave': e['voiceHave'],
                'voiceTotal': e['voiceTotal'],
                'zh': e['zh'],
                'lines': e['lines'],
                'zhOnline': e['zhOnline'],
                'tags': tags,
            }

        def _build_story_groups(entries_slice, sort_by_order=False):
            buckets = {}
            min_ord = {}
            for e in entries_slice:
                gid = e['group']
                buckets.setdefault(gid, []).append(e)
                cur = (e.get('order') or 0, e['key'])
                if gid not in min_ord or cur < min_ord[gid]:
                    min_ord[gid] = cur
            out_groups = []
            for gid, raw_items in buckets.items():
                raw_items.sort(key=lambda e: (
                    0 if e['series'] == '日常' else (1 if e['series'] == '角色' else 2),
                    e.get('order') or 0,
                    e['key'],
                ))
                items = [_story_item(e) for e in raw_items]
                st = _make_stats(items)
                g_pub = groups_by_id.get(gid) or {}
                out_groups.append({
                    'id': gid,
                    'name': g_pub.get('name') or gid,
                    'jp': g_pub.get('jp') or '',
                    'avatar': g_pub.get('avatar') or '',
                    'total': st['total'],
                    'complete': st['complete'],
                    'incomplete': st['incomplete'],
                    'missing': st['missing'],
                    'stats': st,
                    'items': items,
                    '_ord': min_ord[gid] if sort_by_order else (group_order.get(gid, 99999), gid),
                })
            out_groups.sort(key=lambda g: g['_ord'])
            for g in out_groups:
                g.pop('_ord', None)
            return out_groups

        entries = pub.get('entries', [])
        tavern_groups = _build_story_groups([e for e in entries if e['key'].startswith('hmr_')], sort_by_order=False)
        chara_groups = _build_story_groups([e for e in entries if e['key'].startswith(('hmn_', 'men_'))], sort_by_order=False)
        main_groups = _build_story_groups([e for e in entries if e['key'].startswith('mas_')], sort_by_order=True)
        event_groups = _build_story_groups([e for e in entries if e['key'].startswith('evs_')], sort_by_order=True)

        def _cat_obj(cid, clabel, grps):
            all_items = [it for g in grps for it in g['items']]
            return {
                'id': cid,
                'label': clabel,
                'stats': _make_stats(all_items),
                'groups': grps,
            }

        categories = [
            _cat_obj('art', '立绘', art_groups),
            _cat_obj('tavern', '角色寝室', tavern_groups),
            _cat_obj('chara', '角色剧情', chara_groups),
            _cat_obj('main', '主线', main_groups),
            _cat_obj('event', '活动与支线', event_groups),
        ]
        summary = {
            'total': sum(c['stats']['total'] for c in categories),
            'complete': sum(c['stats']['complete'] for c in categories),
            'incomplete': sum(c['stats']['incomplete'] for c in categories),
            'missing': sum(c['stats']['missing'] for c in categories),
            'artMissing': categories[0]['stats']['missing'],
            'tavernMissing': categories[1]['stats']['missing'] + categories[1]['stats']['incomplete'],
        }
        return {'summary': summary, 'categories': categories}

    def _ensure_queue_worker(self):
        if not self._q_worker_started:
            self._q_worker_started = True
            threading.Thread(target=self._queue_loop, name='DownloadQueue', daemon=True).start()

    def enqueue_downloads(self, keys, auto_launch=True):
        problem = _download_problem()
        if problem:
            return dict(status='unavailable', message=problem, added=0, total=0)
        if isinstance(keys, str):
            keys = [keys]
        if not isinstance(keys, list) or not keys:
            return {'status': 'invalid', 'added': 0, 'total': 0}
        valid = []
        seen = set()
        for raw in keys:
            k = str(raw).strip().lower()
            if QUEUE_KEY_RE.fullmatch(k) and k not in seen:
                seen.add(k)
                valid.append(k)
        if not valid:
            return {'status': 'invalid', 'added': 0, 'total': 0}

        need_launch = False
        added = 0
        with self._q_lock:
            if self._q_state in ('idle', 'done', 'cancelled'):
                # Start a fresh batch cleanly if previous queue already completed
                self._q_items = [it for it in self._q_items if it['status'] in ('queued', 'active')]
            existing_live = {it['key'] for it in self._q_items if it['status'] in ('queued', 'active')}
            failed_map = {it['key']: it for it in self._q_items if it['status'] == 'failed'}
            for k in valid:
                if k in existing_live:
                    continue
                if k in failed_map:
                    failed_map[k]['status'] = 'queued'
                    failed_map[k]['error'] = ''
                    added += 1
                    continue
                self._q_items.append({'key': k, 'title': self._story_title(k), 'status': 'queued', 'error': ''})
                added += 1
            self._q_cancel_req = False
            if auto_launch:
                self._q_auto_launch = True
            if self._q_state in ('idle', 'done', 'cancelled') and any(it['status'] == 'queued' for it in self._q_items):
                if not self._bridge_alive():
                    self._q_state = 'launching'
                    self._q_message = '等待游戏启动并连接桥接插件…'
                    if auto_launch and (time.monotonic() - self._q_launched_at > 25.0):
                        need_launch = True
                        self._q_launched_at = time.monotonic()
                else:
                    self._q_state = 'waiting_login'
                    self._q_message = '正在检查游戏登录状态…'
            self._ensure_queue_worker()
            self._q_wakeup.set()

        launch_res = None
        if need_launch:
            launch_res = self.launch_game()
            with self._q_lock:
                if self._q_state == 'launching':
                    self._q_message = launch_res.get('message', self._q_message)

        status = self.queue_status()
        return {
            'status': 'queued',
            'added': added,
            'total': status['totalCount'],
            'launched': launch_res,
            'queue': status,
        }

    def queue_status(self):
        now = time.monotonic()
        with self._q_lock:
            q_busy = self._q_state in ('launching', 'waiting_login', 'downloading')
            need_probe = (not q_busy) and (now - self._q_probe_at > 2.0)
        if need_probe:
            if not self._bridge_alive():
                online, ready = False, False
            else:
                online, ready, _, _ = self._probe_bridge()
            with self._q_lock:
                self._q_game_online = online
                self._q_game_ready = ready
                self._q_probe_at = time.monotonic()
        with self._q_lock:
            done_cnt = sum(1 for it in self._q_items if it['status'] == 'done')
            fail_cnt = sum(1 for it in self._q_items if it['status'] == 'failed')
            return {
                'state': self._q_state,
                'active': self._q_active,
                'activeProgress': dict(self._q_active_progress),
                'queue': [
                    {'key': it['key'], 'title': it['title'], 'status': it['status']}
                    for it in self._q_items
                ],
                'doneCount': done_cnt,
                'failCount': fail_cnt,
                'totalCount': len(self._q_items),
                'gameOnline': self._q_game_online,
                'gameReady': self._q_game_ready,
                'message': self._q_message,
                'needsRefresh': self._q_needs_refresh,
            }

    def remove_queue_item(self, key):
        k = str(key or '').strip().lower()
        cancel_active = False
        with self._q_lock:
            if k and k == self._q_active:
                cancel_active = True
            self._q_items = [it for it in self._q_items if it['key'] != k]
            if not self._q_items and self._q_state not in ('downloading',):
                self._q_state = 'idle'
                self._q_active = ''
                self._q_active_progress = {}
                self._q_message = ''
        if cancel_active and self._bridge_alive():
            self._bridge_cmd('cancel 1', wait_sec=2.0)
        self._q_wakeup.set()
        return self.queue_status()

    def clear_queue(self):
        cancel_active = False
        with self._q_lock:
            if self._q_active:
                cancel_active = True
            self._q_cancel_req = True
            self._q_items = []
            self._q_active = ''
            self._q_active_progress = {}
            self._q_state = 'idle'
            self._q_message = ''
            self._q_auto_launch = False
            self._q_finished_at = time.monotonic()
        if cancel_active and self._bridge_alive():
            self._bridge_cmd('cancel 1', wait_sec=2.0)
        self._q_wakeup.set()
        return self.queue_status()

    def ack_queue_refresh(self):
        with self._q_lock:
            self._q_needs_refresh = False
        self._last_change = 0
        return {'ok': True}

    def _queue_loop(self):
        while True:
            self._q_wakeup.wait(timeout=1.0)
            self._q_wakeup.clear()
            while True:
                with self._q_lock:
                    if self._q_cancel_req:
                        had_done = any(it['status'] == 'done' for it in self._q_items)
                        self._q_items = [it for it in self._q_items if it['status'] == 'done']
                        self._q_active = ''
                        self._q_active_progress = {}
                        self._q_state = 'cancelled' if had_done or self._q_state != 'idle' else 'idle'
                        if self._q_state == 'cancelled':
                            self._q_message = '已取消下载'
                        self._q_cancel_req = False
                        self._q_auto_launch = False
                        self._q_finished_at = time.monotonic()
                        if had_done:
                            self._q_needs_refresh = True
                        break
                    nxt = next((it for it in self._q_items if it['status'] == 'queued'), None)
                    if nxt is None:
                        if self._q_state in ('launching', 'waiting_login', 'downloading'):
                            done_cnt = sum(1 for it in self._q_items if it['status'] == 'done')
                            fail_cnt = sum(1 for it in self._q_items if it['status'] == 'failed')
                            legacy_art = any(it.get('error') == 'legacy_art' for it in self._q_items)
                            tot = len(self._q_items)
                            self._q_active = ''
                            self._q_active_progress = {}
                            self._q_state = 'done' if tot > 0 else 'idle'
                            self._q_auto_launch = False
                            self._q_finished_at = time.monotonic()
                            if done_cnt > 0:
                                self._q_needs_refresh = True
                            if legacy_art and done_cnt == 0:
                                self._q_message = '新版立绘下载插件 v1.2.1 已安装，重启游戏后即可下载立绘'
                            elif tot > 0:
                                self._q_message = f'队列完成（成功 {done_cnt}/{tot}' + (f'，失败 {fail_cnt}' if fail_cnt else '') + '）'
                            else:
                                self._q_message = ''
                        break
                    auto_launch = self._q_auto_launch

                # Probe bridge before starting next queued story
                online, ready, ver, st = self._probe_bridge()
                with self._q_lock:
                    self._q_game_online = online
                    self._q_game_ready = ready
                    self._q_probe_at = time.monotonic()

                if not online:
                    need_launch = False
                    with self._q_lock:
                        self._q_state = 'launching'
                        if st == 'unwritable':
                            self._q_message = '无法写入游戏的 Theater/state，请检查目录权限或清空队列后重选游戏目录。'
                        elif st == 'timeout':
                            self._q_message = '插件未响应，请确认所选游戏目录与正在运行的游戏一致。'
                        elif auto_launch and (time.monotonic() - self._q_launched_at > 30.0):
                            need_launch = True
                            self._q_launched_at = time.monotonic()
                        elif not self._q_message:
                            self._q_message = '等待游戏启动并连接桥接插件…'
                    if need_launch:
                        lres = self.launch_game()
                        with self._q_lock:
                            if self._q_state == 'launching':
                                self._q_message = lres.get('message', self._q_message)
                    self._q_wakeup.wait(timeout=1.5)
                    self._q_wakeup.clear()
                    continue

                if not ready:
                    with self._q_lock:
                        self._q_state = 'waiting_login'
                        if st == 'legacy':
                            self._q_message = '检测到旧版桥接插件，请重启游戏使新版插件生效'
                        else:
                            self._q_message = '游戏已启动，请在游戏内登录进入主页后自动继续下载…'
                    self._q_wakeup.wait(timeout=1.2)
                    self._q_wakeup.clear()
                    continue

                # Start downloading this single item (story or art:<id>) via bridge
                key = nxt['key']
                title_str = nxt['title']
                if key.startswith('art:') and not _ver_ge(ver, (1, 2, 1)):
                    with self._q_lock:
                        if nxt in self._q_items:
                            nxt['status'] = 'failed'
                            nxt['error'] = 'legacy_art'
                        self._q_active = ''
                        self._q_message = '新版立绘下载插件 v1.2.1 已安装，重启游戏后即可下载立绘'
                    continue
                with self._q_lock:
                    # Re-check item still exists and not cancelled
                    if self._q_cancel_req or nxt not in self._q_items:
                        continue
                    nxt['status'] = 'active'
                    self._q_active = key
                    self._q_state = 'downloading'
                    self._q_active_progress = {
                        'state': 'resolving', 'story': key, 'percent': 0.0,
                        'message': f'正在请求下载 {title_str}…',
                    }
                    self._q_message = f'正在下载 {title_str}…'

                ident, res = self._bridge_cmd_with_id('download ' + key, wait_sec=5.0)
                if res == 'busy':
                    # Previous bridge job still wrapping up; re-queue and wait briefly
                    with self._q_lock:
                        if nxt in self._q_items:
                            nxt['status'] = 'queued'
                        self._q_active = ''
                    self._q_wakeup.wait(timeout=1.0)
                    self._q_wakeup.clear()
                    continue
                if res == 'loading':
                    # Game transitioned to loading/login screen; re-queue and wait for ready
                    with self._q_lock:
                        if nxt in self._q_items:
                            nxt['status'] = 'queued'
                        self._q_active = ''
                        self._q_game_ready = False
                        self._q_state = 'waiting_login'
                        self._q_message = '游戏正在加载中，等待进入主页后自动继续下载…'
                    self._q_wakeup.wait(timeout=1.2)
                    self._q_wakeup.clear()
                    continue
                if res in ('offline', 'timeout'):
                    with self._q_lock:
                        if nxt in self._q_items:
                            nxt['status'] = 'queued'
                        self._q_active = ''
                        self._q_state = 'launching'
                        self._q_message = '游戏连接中断，等待重新连接…'
                    self._q_wakeup.wait(timeout=1.5)
                    self._q_wakeup.clear()
                    continue
                if res != 'started':
                    with self._q_lock:
                        if nxt in self._q_items:
                            nxt['status'] = 'failed'
                            nxt['error'] = 'legacy_art' if (key.startswith('art:') and res == 'invalid') else res
                        if key.startswith('art:') and res == 'invalid':
                            self._q_message = '新版立绘下载插件 v1.2.1 已安装，重启游戏后即可下载立绘'
                        self._q_active = ''
                    continue

                # Poll download.json until this story finishes
                last_change_t = time.monotonic()
                last_sig = None
                while True:
                    time.sleep(0.35)
                    with self._q_lock:
                        removed = nxt not in self._q_items
                        cancelled = self._q_cancel_req
                    if cancelled or removed:
                        if self._bridge_alive():
                            self._bridge_cmd('cancel 1', wait_sec=2.0)
                        with self._q_lock:
                            self._q_active = ''
                        break
                    if not self._bridge_alive():
                        with self._q_lock:
                            if nxt in self._q_items:
                                nxt['status'] = 'queued'
                            self._q_active = ''
                            self._q_game_online = False
                            self._q_game_ready = False
                            self._q_state = 'launching'
                            self._q_message = '游戏已退出，等待重新启动后继续队列…'
                        break
                    dl = self.download_progress()
                    if dl and dl.get('id') == ident:
                        st_dl = str(dl.get('state') or '')
                        sig = (st_dl, dl.get('keyDone'), dl.get('percent'), dl.get('message'))
                        if sig != last_sig:
                            last_sig = sig
                            last_change_t = time.monotonic()
                        with self._q_lock:
                            self._q_active_progress = dl
                            if dl.get('message'):
                                self._q_message = dl['message']
                        if st_dl == 'done':
                            with self._q_lock:
                                if nxt in self._q_items:
                                    nxt['status'] = 'done'
                                self._q_active = ''
                            break
                        if st_dl == 'cancelled' or st_dl.startswith('error'):
                            with self._q_lock:
                                if nxt in self._q_items:
                                    nxt['status'] = 'failed'
                                    nxt['error'] = dl.get('message') or st_dl
                                self._q_active = ''
                            break
                    elif time.monotonic() - last_change_t > 120.0:
                        with self._q_lock:
                            if nxt in self._q_items:
                                nxt['status'] = 'failed'
                                nxt['error'] = 'timeout'
                            self._q_active = ''
                        break

    def download_stories(self, keys):
        res = self.enqueue_downloads(keys, auto_launch=True)
        if res.get('status') == 'invalid':
            return {'status': 'invalid'}
        return {'status': 'started', 'count': res.get('added') or res.get('total') or 0}

    def download_progress(self):
        return read(BRIDGE_STATE / 'download.json')

    def cancel_download(self):
        with self._q_lock:
            self._q_cancel_req = True
            self._q_auto_launch = False
            self._q_finished_at = time.monotonic()
        self._q_wakeup.set()
        if self._bridge_alive():
            return self._bridge_cmd('cancel 1', wait_sec=2.0)
        return 'cancelled'

    def _native_play(self, key):
        return self._bridge_cmd('play ' + key, wait_sec=7.0)

    def _watch(self, folder, extensions):
        import struct
        if not folder.is_dir():
            return
        kernel = ctypes.WinDLL('kernel32')
        kernel.CreateFileW.restype = ctypes.c_void_p
        h = kernel.CreateFileW(str(folder), 1, 7, None, 3, 0x02000000, None)
        if h in (None, ctypes.c_void_p(-1).value):
            return
        handle = ctypes.c_void_p(h)
        buf = ctypes.create_string_buffer(32768)
        length = ctypes.c_ulong()
        try:
            while kernel.ReadDirectoryChangesW(handle, buf, len(buf), True, 0x11, ctypes.byref(length), None, None):
                pos = 0
                if not length.value:
                    self._last_change = time.monotonic()
                while pos + 12 <= length.value:
                    step, action, n = struct.unpack_from('<III', buf, pos)
                    name = buf[pos + 12:pos + 12 + n].decode('utf-16le', 'replace').lower()
                    if name.endswith(extensions) or '.awb_' in name:
                        self._last_change = time.monotonic()
                    if not step:
                        break
                    pos += step
        finally:
            kernel.CloseHandle(handle)

    def _pack_roots(self):
        cache_roots = [p for p in (CACHE, _packs_cache()) if p.is_dir()]
        master_dirs = [p for p in (MASTER, _packs_master()) if p.is_dir()]
        plugin_dirs = [p for p in (PLUGINS, _packs_trans()) if p.is_dir()]
        dll = active_cubism_dll()
        index_paths = [p for p in (ROOT / 'assets.json', PACKS / 'assets.json') if p.is_file()]
        return cache_roots, master_dirs, plugin_dirs, (dll if dll.is_file() else None), index_paths

    def pack_estimate(self, keys=None, options=None):
        if not self._data:
            self.library(False)
        _, assets, _, _, _, _, mod_cfg = self._data
        cache_roots, master_dirs, plugin_dirs, dll, index_paths = self._pack_roots()
        opts = dict(options) if isinstance(options, dict) else {}
        opts.setdefault('language', mod_cfg.get('language') or 'zh_Hans')
        opts['index_paths'] = index_paths
        try:
            split_mb = max(0, int(opts.get('split_mb') or 0))
        except (TypeError, ValueError):
            split_mb = 0
        opts['split_mb'] = split_mb
        try:
            return pack_mod.estimate_pack(
                keys, assets, cache_roots, master_dirs, plugin_dirs, dll,
                options=opts, split_mb=split_mb,
            )
        except Exception as e:
            logging.exception('pack_estimate failed')
            return {'error': str(e), 'bundleCount': 0, 'storyCount': 0, 'totalBytes': 0, 'splitMb': split_mb, 'estimatedParts': 1}

    def pack_export_start(self, dest_path, keys=None, title='', options=None):
        dest_str = str(dest_path or '').strip()
        if not dest_str:
            return {'ok': False, 'error': '未选择保存路径'}
        dest = Path(dest_str)
        if dest.suffix.lower() not in ('.dabpack', '.zip'):
            dest = dest.with_suffix('.dabpack')
        with self._pack_lock:
            if self._pack_op['state'] == 'running':
                return {'ok': False, 'error': 'busy'}
            self._pack_cancel_ev.clear()
            self._pack_op = {
                'op': 'export', 'state': 'running',
                'done': 0, 'total': 0, 'bytes': 0, 'percent': 0.0,
                'message': '正在扫描依赖资源…', 'error': '', 'result': None, 'needsRefresh': False,
            }
        if not self._data:
            self.library(False)
        _, assets, _, _, _, _, mod_cfg = self._data
        cache_roots, master_dirs, plugin_dirs, dll, index_paths = self._pack_roots()
        opts = dict(options) if isinstance(options, dict) else {}
        opts.setdefault('language', mod_cfg.get('language') or 'zh_Hans')
        opts['index_paths'] = index_paths
        try:
            split_mb = max(0, int(opts.get('split_mb') or 0))
        except (TypeError, ValueError):
            split_mb = 0
        opts['split_mb'] = split_mb

        def worker():
            try:
                plan = pack_mod.collect_pack_files(
                    keys, assets, cache_roots, master_dirs, plugin_dirs, dll, options=opts,
                )
                if self._pack_cancel_ev.is_set():
                    raise pack_mod.PackCancelled('已取消导出')
                def on_prog(done, total, written, msg):
                    with self._pack_lock:
                        self._pack_op.update({
                            'done': int(done), 'total': int(total), 'bytes': int(written),
                            'percent': round(done / total, 4) if total else 0.0,
                            'message': str(msg or ''),
                        })
                manifest = pack_mod.export_pack(
                    dest, plan, title=str(title or '').strip(),
                    progress_cb=on_prog, cancel_event=self._pack_cancel_ev,
                    split_mb=split_mb,
                )
                part_count = int(manifest.get('partCount') or 1)
                parts = list(manifest.get('parts') or [str(dest)])
                done_msg = (
                    f'打包完成：共生成 {part_count} 个分包'
                    if part_count > 1 else
                    f'打包完成：{Path(parts[0]).name}'
                )
                with self._pack_lock:
                    self._pack_op.update({
                        'state': 'done', 'percent': 1.0,
                        'message': done_msg,
                        'result': {
                            **manifest,
                            'path': parts[0],
                            'dir': str(dest.parent),
                            'partCount': part_count,
                            'parts': parts,
                        },
                    })
                    self._pack_finished_at = time.monotonic()
            except pack_mod.PackCancelled:
                with self._pack_lock:
                    self._pack_op.update({'state': 'cancelled', 'message': '已取消打包'})
                    self._pack_finished_at = time.monotonic()
            except Exception as e:
                logging.exception('pack_export_start failed')
                with self._pack_lock:
                    self._pack_op.update({'state': 'error', 'error': str(e), 'message': f'打包失败：{e}'})
                    self._pack_finished_at = time.monotonic()

        threading.Thread(target=worker, name='PackExport', daemon=True).start()
        return {'ok': True, 'status': 'started', 'destPath': str(dest), 'splitMb': split_mb}

    def pack_inspect(self, pack_path):
        try:
            return pack_mod.inspect_pack(pack_path)
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def pack_import_start(self, pack_paths):
        if isinstance(pack_paths, (list, tuple)):
            paths = [str(p).strip() for p in pack_paths if str(p or '').strip()]
        else:
            s = str(pack_paths or '').strip()
            paths = [s] if s else []
        if not paths:
            return {'ok': False, 'error': '未选择资源包文件'}
        with self._pack_lock:
            if self._pack_op['state'] == 'running':
                return {'ok': False, 'error': 'busy'}
            self._pack_cancel_ev.clear()
            self._pack_op = {
                'op': 'import', 'state': 'running',
                'done': 0, 'total': 0, 'bytes': 0, 'percent': 0.0,
                'message': f'正在校验 {len(paths)} 个资源包…' if len(paths) > 1 else '正在校验资源包…',
                'error': '', 'result': None, 'needsRefresh': False,
            }

        def worker():
            try:
                def on_prog(done, total, written, msg):
                    with self._pack_lock:
                        self._pack_op.update({
                            'done': int(done), 'total': int(total), 'bytes': int(written),
                            'percent': round(done / total, 4) if total else 0.0,
                            'message': str(msg or ''),
                        })
                res = pack_mod.import_packs(
                    paths, PACKS,
                    existing_cache_dir=CACHE if CACHE.is_dir() else None,
                    progress_cb=on_prog, cancel_event=self._pack_cancel_ev,
                )
                with self._pack_lock:
                    self._pack_op.update({'message': '正在载入资源索引…'})
                self.library(force=True)
                cnt = int(res.get('count') or len(paths))
                first_title = ''
                if res.get('imported'):
                    first_title = (res['imported'][0].get('manifest') or {}).get('title') or ''
                done_msg = (
                    f'导入完成：共导入 {cnt} 个分包'
                    if cnt > 1 else
                    f'导入完成：{first_title or Path(paths[0]).stem}'
                )
                with self._pack_lock:
                    self._pack_op.update({
                        'state': 'done', 'percent': 1.0,
                        'message': done_msg,
                        'result': res, 'needsRefresh': True,
                    })
                    self._pack_finished_at = time.monotonic()
            except pack_mod.PackCancelled:
                with self._pack_lock:
                    self._pack_op.update({'state': 'cancelled', 'message': '已取消导入'})
                    self._pack_finished_at = time.monotonic()
            except Exception as e:
                logging.exception('pack_import_start failed')
                with self._pack_lock:
                    self._pack_op.update({'state': 'error', 'error': str(e), 'message': f'导入失败：{e}'})
                    self._pack_finished_at = time.monotonic()

        threading.Thread(target=worker, name='PackImport', daemon=True).start()
        return {'ok': True, 'status': 'started', 'count': len(paths)}

    def pack_op_status(self):
        with self._pack_lock:
            return dict(self._pack_op)

    def pack_op_ack(self):
        with self._pack_lock:
            self._pack_op['needsRefresh'] = False
        self._last_change = 0
        return {'ok': True}

    def pack_op_cancel(self):
        self._pack_cancel_ev.set()
        return {'ok': True}

    def pack_list(self):
        return pack_mod.list_installed_packs(PACKS)

    def pack_remove(self, pack_id):
        res = pack_mod.remove_installed_pack(PACKS, pack_id)
        if res.get('ok'):
            self.library(force=True)
            self._last_change = 0
        return res

    def _monitor(self):
        for folder, ext in (
            (CACHE, ('__data',)),
            (MASTER, ('.dat',)),
            (PLUGINS, ('.json', '.png', '.webp')),
            (BEPINEX_CFG, ('.cfg',)),
            (LOCAL_MODS, ('.json', '.png', '.jpg', '.jpeg', '.webp')),
            (LOCAL_CFG.parent, ('.cfg',)),
        ):
            if folder.is_dir() and folder not in self._watched_folders:
                self._watched_folders.add(folder)
                threading.Thread(target=self._watch, args=(folder, ext), daemon=True).start()

    def changed(self):
        with self._q_lock:
            q_busy = self._q_state in ('launching', 'waiting_login', 'downloading')
            q_recent = self._q_finished_at and (time.monotonic() - self._q_finished_at < 5.0)
            q_pending_ack = self._q_needs_refresh
        with self._pack_lock:
            p_busy = self._pack_op['state'] == 'running'
            p_recent = self._pack_finished_at and (time.monotonic() - self._pack_finished_at < 5.0)
            p_pending_ack = self._pack_op['needsRefresh']
        if q_busy or q_recent or q_pending_ack or p_busy or p_recent or p_pending_ack:
            self._last_change = 0
            return False
        if self._last_change and time.monotonic() - self._last_change > 4:
            self._last_change = 0
            return True
        return False
