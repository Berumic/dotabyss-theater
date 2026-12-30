"""Read CRI Atom cue tables and decode local voice, BGV, SE, and BGM clips in memory."""
import struct
from functools import lru_cache
from pathlib import Path
import UnityPy
import cridecoder

def utf(buf, off=0):
    if buf[off:off+4] != b'@UTF':
        raise ValueError('not a cue table')
    origin = off + 8
    row, strings, blobs, _, columns, width, count = struct.unpack_from('>IIIIHHI', buf, origin)
    row = origin + (row & 65535)
    strings += origin
    blobs += origin
    def string(i):
        start = strings + i
        return buf[start:buf.index(b'\0', start)].decode('utf8', 'replace')
    formats = ['B', 'b', 'H', 'h', 'I', 'i', 'Q', 'q', 'f', 'd', 'I', 'II', '16s']
    def get(typ, at):
        fmt = '>' + formats[typ]
        val = struct.unpack_from(fmt, buf, at)
        if typ == 10:
            out = string(val[0])
        elif typ == 11:
            out = (blobs + val[0], val[1])
        else:
            out = val[0]
        return out, at + struct.calcsize(fmt)
    cursor = off + 32
    fixed = {}
    per = []
    if count > 200000 or columns > 1024:
        raise ValueError('unexpected table dimensions')
    for _ in range(columns):
        flags, index = struct.unpack_from('>BI', buf, cursor)
        cursor += 5
        key = string(index)
        typ = flags & 15
        if flags & 0x40:
            per.append((key, typ))
        elif flags & 0x20:
            fixed[key], cursor = get(typ, cursor)
        else:
            fixed[key] = 0
    rows = []
    for i in range(count):
        d = dict(fixed)
        cur = row + i * width
        for key, typ in per:
            d[key], cur = get(typ, cur)
        rows.append(d)
    return rows

def bank(path):
    env = UnityPy.load(str(path))
    for obj in env.objects:
        if obj.type.name != 'MonoBehaviour':
            continue
        data = obj.get_raw_data()
        i = data.find(b'@UTF')
        if i >= 0 and b'AFS2' in data:
            return data[i:]
    raise ValueError('no embedded voice bank')

def tables(data):
    header = utf(data)[0]
    return {
        k: utf(data, p[0])
        for k, p in header.items()
        if k.endswith('Table') and isinstance(p, tuple) and p[1] and data[p[0]:p[0]+4] == b'@UTF'
    }

def fast_cue_names(raw):
    """Extract lowercase cue names directly from the first decompressed UnityFS blocks."""
    i = raw.find(b'@UTF')
    if i < 0:
        return []
    t = tables(raw[i:])
    return [r['CueName'].lower() for r in t.get('CueNameTable', []) if r.get('CueName')]

def awb(data):
    off = data.index(b'AFS2')
    _, width, id_width, _, count, alignment, _ = struct.unpack_from('<BBBBIHH', data, off + 4)
    if count > 50000 or not alignment or width not in (2, 4, 8) or id_width not in (2, 4):
        raise ValueError('AWB header')
    def numbers(start, n, size):
        return [int.from_bytes(data[i:i+size], 'little') for i in range(start, start + n * size, size)]
    ids = numbers(off + 16, count, id_width)
    pos = numbers(off + 16 + count * id_width, count + 1, width)
    return {key: (off + (pos[i] + alignment - 1) // alignment * alignment, off + pos[i + 1]) for i, key in enumerate(ids)}

def cues(data):
    t = tables(data)
    offsets = awb(data)
    def blob(pair):
        a, n = pair
        return data[a:a+n]
    result = {}
    for named in t.get('CueNameTable', []):
        name = named['CueName']
        cue = t['CueTable'][named['CueIndex']]
        typ, index = cue['ReferenceType'], cue['ReferenceIndex']
        if typ in (3, 8):
            if typ == 8:
                block = t['BlockSequenceTable'][index]
                block_id = struct.unpack_from('>H', blob(block['BlockIndex']))[0]
                sequence = t['BlockTable'][block_id]
            else:
                sequence = t['SequenceTable'][index]
            track = struct.unpack_from('>H', blob(sequence['TrackIndex']))[0]
            event = t['TrackTable'][track]['EventIndex']
            if event < len(t['TrackEventTable']):
                cmd = blob(t['TrackEventTable'][event]['Command'])
                cursor = 0
                while cursor + 3 <= len(cmd):
                    code, n = struct.unpack_from('>HB', cmd, cursor)
                    if code in (2000, 2003) and n >= 4:
                        typ, index = struct.unpack_from('>HH', cmd, cursor + 3)
                        break
                    cursor += 3 + n
        if typ == 2:
            ref = blob(t['SynthTable'][index]['ReferenceItems'])
            if len(ref) >= 4:
                typ, index = struct.unpack_from('>HH', ref)
        if typ != 1:
            continue
        waveinfo = t['WaveformTable'][index]
        ident = waveinfo.get('MemoryAwbId', waveinfo.get('Id'))
        if ident in offsets and not waveinfo['Streaming']:
            lo, hi = offsets[ident]
            if data[lo:lo+4] == b'HCA\0':
                result[name.lower()] = (lo, hi, waveinfo['NumSamples'])
    return result

def decode_hca_wav(payload):
    """Decode CRI HCA bytes into standard PCM RIFF WAVE bytes via cridecoder."""
    if not payload.startswith(b'HCA\0'):
        return b''
    return bytes(cridecoder.decode_hca_bytes(payload))

@lru_cache(8)
def opened(path):
    data = bank(path)
    return data, cues(data)

@lru_cache(40)
def cue_wav(path, key):
    data, entries = opened(path)
    entry = entries.get(key.lower())
    if not entry:
        return b''
    lo, hi, _samples = entry
    return decode_hca_wav(data[lo:hi])

@lru_cache(4)
def bgm_wav(path):
    raw = Path(path).read_bytes()
    offsets = awb(raw)
    if not offsets:
        return b''
    first_id = min(offsets)
    lo, hi = offsets[first_id]
    return decode_hca_wav(raw[lo:hi])

def clear_caches():
    opened.cache_clear()
    cue_wav.cache_clear()
    bgm_wav.cache_clear()
