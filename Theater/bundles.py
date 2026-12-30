"""Incremental inventory of UnityFS cache entries, including Live2D models, VolumeProfiles, and audio banks."""
import os, re, struct, json, logging
from pathlib import Path
from lz4.block import decompress
import UnityPy
from soundbank import fast_cue_names

SCHEMA_VERSION = 3
KEY = re.compile(r'(?:hmn|men|hmr|mas|evs)_[0-9a-z]+', re.I)
NAMES = re.compile(rb'\x00\x00\x00((?:hmn|men|hmr|mas|evs)_[0-9a-z]{6,20}|Common_CharaIcon_(?:[LMS]_)?\d{9}[a-z]?|(?:DotNovelCharaIcon|CharaStand)\d{6,12}[a-z]?|[a-z]{0,4}bg\d{3,8}[a-z]?)', re.I)
L2D_ID = re.compile(rb'l2d_(\d{8,14})', re.I)
BGM_AWB = re.compile(r'^(bgm\d+)\.awb_[0-9a-f]+$', re.I)

def inflate(raw, size, flags):
    if size > 32 << 20:
        raise ValueError('block too large')
    if flags & 63 in (2, 3):
        return decompress(raw, uncompressed_size=size)
    if flags & 63 == 0:
        return raw
    raise ValueError('unsupported compression')

def first_blocks(path):
    with path.open('rb') as f:
        head = f.read(128)
        if not head.startswith(b'UnityFS\0'):
            raise ValueError('not UnityFS')
        off = head.index(b'\0', head.index(b'\0', 12) + 1) + 1
        total, packed, size, flags = struct.unpack_from('>QIII', head, off)
        if packed > 2**22 or total != os.fstat(f.fileno()).st_size:
            raise ValueError('incomplete file')
        start = (off + 35) & ~15
        f.seek(total - packed if flags & 128 else start)
        table = inflate(f.read(packed), size, flags)
        start = start if flags & 128 else f.tell()
        f.seek((start + 15) & ~15 if flags & 512 else start)
        chunks = []
        for i in range(min(4, struct.unpack_from('>I', table, 16)[0])):
            u, c, mode = struct.unpack_from('>IIH', table, 20 + 10 * i)
            if c > 32 << 20:
                raise ValueError('invalid block')
            chunks.append(inflate(f.read(c), u, mode))
        return b''.join(chunks)

def _extract_volume_profile(path):
    env = UnityPy.load(str(path))
    profile_pids = []
    bloom = None
    ca = 0.0
    vignette = None
    for obj in env.objects:
        if obj.type.name != 'MonoBehaviour':
            continue
        try:
            tt = obj.read_typetree()
        except Exception:
            continue
        if 'components' in tt and isinstance(tt['components'], list):
            profile_pids.append(str(obj.path_id))
        nm = tt.get('m_Name', '')
        if nm == 'Bloom' and tt.get('active', 1):
            def val(k, default):
                d = tt.get(k)
                return d['m_Value'] if isinstance(d, dict) and d.get('m_OverrideState') else default
            tint = val('tint', {'r': 1.0, 'g': 1.0, 'b': 1.0})
            bloom = {
                'threshold': round(float(val('threshold', 0.9)), 3),
                'intensity': round(float(val('intensity', 0.0)), 3),
                'scatter': round(float(val('scatter', 0.7)), 3),
                'tint': [round(float(tint.get('r', 1.0)), 4), round(float(tint.get('g', 1.0)), 4), round(float(tint.get('b', 1.0)), 4)],
            }
        elif nm == 'ChromaticAberration' and tt.get('active', 1):
            d = tt.get('intensity')
            if isinstance(d, dict) and d.get('m_OverrideState'):
                ca = round(float(d['m_Value']), 4)
        elif nm == 'Vignette' and tt.get('active', 1):
            d = tt.get('intensity')
            if isinstance(d, dict) and d.get('m_OverrideState'):
                c = tt.get('color', {}).get('m_Value', {'r': 0, 'g': 0, 'b': 0})
                vignette = {
                    'intensity': round(float(d['m_Value']), 3),
                    'color': [round(float(c.get('r', 0)), 3), round(float(c.get('g', 0)), 3), round(float(c.get('b', 0)), 3)],
                }
    if not profile_pids or (bloom is None and ca <= 0 and vignette is None):
        return None
    data = {}
    if bloom:
        data['bloom'] = bloom
    if ca > 0:
        data['ca'] = ca
    if vignette:
        data['vignette'] = vignette
    return {'pids': profile_pids, 'data': data}

def classify(path, size=0):
    raw = first_blocks(path)
    for m in NAMES.finditer(raw):
        name = m[1].decode('ascii').upper()
        if raw[m.start(1) - 4:m.start(1)] != struct.pack('<I', len(name)):
            continue
        if KEY.fullmatch(name):
            if b'message' in raw.lower():
                return 'story', name.lower()
        elif name.startswith('COMMON_CHARAICON_'):
            return 'avatar', name[17:]
        elif name.startswith('DOTNOVELCHARAICON'):
            return 'dot', name[17:]
        elif name.startswith('CHARASTAND'):
            return 'art', name[10:]
        else:
            return 'bg', name
    if b'MOC3' in raw:
        m = L2D_ID.search(raw)
        if m:
            return 'moc', m[1].decode('ascii')
    if b'@UTF' in raw and b'CueNameTable' in raw:
        try:
            names = fast_cue_names(raw)
            if names:
                return 'sound', names
        except Exception:
            logging.warning('Cannot parse cue names: %s', path)
    if b'Cubism' in raw or (b'm_MuscleClip' in raw and b'FaceAngle' in raw):
        try:
            env = UnityPy.load(str(path))
            for obj in env.objects:
                if obj.type.name == 'GameObject':
                    nm = obj.peek_name()
                    if nm and nm.lower().startswith('l2d_'):
                        return 'l2d', nm[4:]
        except Exception:
            logging.warning('Cannot inspect Live2D bundle: %s', path)
    if size < 200000 and (b'VolumeProfile' in raw or b'Bloom' in raw):
        try:
            vol = _extract_volume_profile(path)
            if vol:
                return 'vol', vol
        except Exception:
            logging.debug('Cannot inspect VolumeProfile: %s', path)
    return '', ''

def inventory(cache, index, progress):
    result = {k: {} for k in ('story', 'art', 'dot', 'bg', 'avatar', 'moc', 'l2d', 'bgm', 'sound', 'vol')}
    cache = Path(cache)
    index = Path(index)
    if not cache.is_dir():
        return result, 0
    try:
        loaded = json.loads(index.read_text('utf8'))
        if isinstance(loaded, dict) and loaded.get('_v') == SCHEMA_VERSION and isinstance(loaded.get('entries'), dict):
            old = loaded['entries']
            upgraded = True
        elif isinstance(loaded, dict) and isinstance(loaded.get('entries'), dict):
            old = loaded['entries']
            upgraded = False
        elif isinstance(loaded, dict):
            old = loaded
            upgraded = False
        else:
            old = {}
            upgraded = False
    except (OSError, ValueError):
        old = {}
        upgraded = False
    out = {}
    for top in os.scandir(cache):
        if not top.is_dir(follow_symlinks=False):
            continue
        try:
            for sub in os.scandir(top.path):
                if not sub.is_dir(follow_symlinks=False):
                    continue
                try:
                    for entry in os.scandir(sub.path):
                        fname = entry.name
                        if fname == '__data':
                            path = Path(entry.path)
                            st = entry.stat()
                            key = top.name + '/' + sub.name
                            stamp = [st.st_mtime_ns, st.st_size]
                            prev = old.get(key)
                            # On schema upgrade from v2->v3, only re-inspect small unclassified bundles for VolumeProfiles
                            keep = prev and prev[:2] == stamp and (upgraded or prev[2] or st.st_size >= 200000)
                            if keep:
                                out[key] = prev
                            else:
                                out[key] = stamp + list(classify(path, st.st_size))
                            if len(out) % 150 == 0:
                                progress(len(out))
                        else:
                            bm = BGM_AWB.match(fname)
                            if bm:
                                st = entry.stat()
                                key = top.name + '/' + sub.name + '/' + fname
                                out[key] = [st.st_mtime_ns, st.st_size, 'bgm', bm[1].lower()]
                except FileNotFoundError:
                    continue
                except Exception:
                    logging.warning('Unreadable bundle in %s', sub.path, exc_info=True)
        except OSError:
            continue
    index.parent.mkdir(parents=True, exist_ok=True)
    temp = index.with_suffix('.new')
    temp.write_text(json.dumps({'_v': SCHEMA_VERSION, 'entries': out}, separators=(',', ':')), 'utf8')
    temp.replace(index)
    for key, entry in sorted(out.items(), key=lambda pair: pair[1][0]):
        kind, payload = entry[2], entry[3]
        if not kind:
            continue
        if kind == 'bgm':
            result['bgm'][payload] = cache / key
        elif kind == 'sound':
            bundle_path = cache / key / '__data'
            for cue in payload:
                result['sound'][cue] = bundle_path
        elif kind == 'vol':
            if isinstance(payload, dict) and payload.get('pids'):
                for pid in payload['pids']:
                    result['vol'][pid] = payload['data']
        else:
            result[kind][payload] = cache / key / '__data'
    return result, len(out)
