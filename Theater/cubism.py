"""Drive the installed Cubism Core from the original cached Unity Animator & AnimationClips."""
import base64, bisect, ctypes as c, io, math, random, re, struct, threading, zlib
from array import array
from functools import lru_cache
from pathlib import Path
import UnityPy

P = c.POINTER
I = c.c_int
B = c.c_ubyte
F = c.c_float
V = c.c_void_p

TEX_INDEX_RE = re.compile(r'texture_(\d+)', re.I)

def b64(raw):
    return base64.b64encode(raw).decode('ascii')

def aligned(size):
    storage = c.create_string_buffer(size + 64)
    return storage, (c.addressof(storage) + 63) & ~63

@lru_cache(1)
def core(path):
    lib = c.CDLL(str(Path(path).resolve()))
    def bind(name, restype, *args):
        fn = getattr(lib, 'csm' + name)
        fn.restype = restype
        fn.argtypes = args or [V]
        setattr(lib, name, fn)
    bind('ReviveMocInPlace', V, V, c.c_uint)
    bind('GetSizeofModel', c.c_uint)
    bind('InitializeModelInPlace', V, V, V, c.c_uint)
    bind('UpdateModel', None)
    bind('ResetDrawableDynamicFlags', None)
    bind('ReadCanvasInfo', None, V, P(F), P(F), P(F))
    for prefix in ('Parameter', 'Part', 'Drawable'):
        bind('Get' + prefix + 'Count', I)
        bind('Get' + prefix + 'Ids', P(c.c_char_p))
    for n in ('Values', 'DefaultValues', 'MinimumValues', 'MaximumValues'):
        bind('GetParameter' + n, P(F))
    bind('GetPartOpacities', P(F))
    for n, t in [
        ('VertexCounts', P(I)), ('VertexUvs', P(P(F))), ('VertexPositions', P(P(F))),
        ('IndexCounts', P(I)), ('Indices', P(P(c.c_ushort))), ('MaskCounts', P(I)),
        ('Masks', P(P(I))), ('RenderOrders', P(I)), ('TextureIndices', P(I)),
        ('Opacities', P(F)), ('ConstantFlags', P(B)), ('DynamicFlags', P(B)),
    ]:
        bind('GetDrawable' + n, t)
    return lib

def model_bytes(path):
    for obj in UnityPy.load(str(path)).objects:
        if obj.type.name == 'MonoBehaviour':
            data = obj.get_raw_data()
            start = data.find(b'MOC3')
            if start < 4:
                continue
            length = struct.unpack_from('<I', data, start - 4)[0]
            if 0 < length <= len(data) - start:
                return data[start:start + length]
    raise ValueError('missing moc3')


class Model:
    def __init__(self, dll, path):
        lib = self.lib = core(dll)
        data = model_bytes(path)
        self.mocbuf, ptr = aligned(len(data))
        c.memmove(ptr, data, len(data))
        moc = lib.ReviveMocInPlace(ptr, len(data))
        if not moc:
            raise ValueError('Cubism rejected model')
        size = lib.GetSizeofModel(moc)
        self.buf, ptr = aligned(size)
        m = self.m = lib.InitializeModelInPlace(moc, ptr, size)
        if not m:
            raise ValueError('Cubism initialization failed')
        csize = (F * 2)()
        origin = (F * 2)()
        ppu = F()
        lib.ReadCanvasInfo(m, csize, origin, c.byref(ppu))
        self.canvas = [csize[0], csize[1], origin[0], origin[1], ppu.value]
        self.count = n = lib.GetDrawableCount(m)
        self.values = lib.GetParameterValues(m)
        self.parts = lib.GetPartOpacities(m)
        pn = lib.GetParameterCount(m)
        part_n = lib.GetPartCount(m)
        self.param_count = pn
        self.part_count = part_n
        self.names = [x.decode('utf8', 'replace') for x in lib.GetParameterIds(m)[:pn]]
        self.name_to_idx = {nm: i for i, nm in enumerate(self.names)}
        self.part_names = [x.decode('utf8', 'replace') for x in lib.GetPartIds(m)[:part_n]]
        self.bindings = {zlib.crc32(('Parameters/' + x).encode()): ('param', i) for i, x in enumerate(self.names)}
        self.bindings.update({zlib.crc32(('Parts/' + x).encode()): ('part', i) for i, x in enumerate(self.part_names)})
        self.defaults = list(lib.GetParameterDefaultValues(m)[:pn])
        self.mins = list(lib.GetParameterMinimumValues(m)[:pn])
        self.maxs = list(lib.GetParameterMaximumValues(m)[:pn])
        self.part_defaults = list(self.parts[:part_n])
        self._default_values_c = (F * pn)(*self.defaults)
        self._part_defaults_c = (F * part_n)(*self.part_defaults)
        self.vcounts = list(lib.GetDrawableVertexCounts(m)[:n])
        self.vertices = lib.GetDrawableVertexPositions(m)
        self.orders = lib.GetDrawableRenderOrders(m)
        self.alphas = lib.GetDrawableOpacities(m)
        self.flags = lib.GetDrawableDynamicFlags(m)
        self.update({}, {})

    def layout(self, mosaic_map=None):
        lib, m, n = self.lib, self.m, self.count
        masks = lib.GetDrawableMasks(m)
        counts = lib.GetDrawableMaskCounts(m)
        uv = lib.GetDrawableVertexUvs(m)
        indices = lib.GetDrawableIndices(m)
        icounts = list(lib.GetDrawableIndexCounts(m)[:n])
        mosaic_map = mosaic_map or {}
        return dict(
            canvas=self.canvas,
            tex=list(lib.GetDrawableTextureIndices(m)[:n]),
            flags=list(lib.GetDrawableConstantFlags(m)[:n]),
            mosaic=[mosaic_map.get(i, 0) for i in range(n)],
            masks=[list(masks[i][:counts[i]]) if counts[i] else [] for i in range(n)],
            vc=self.vcounts,
            ic=icounts,
            uv=b64(b''.join(c.string_at(uv[i], v * 8) for i, v in enumerate(self.vcounts))),
            indices=b64(b''.join(c.string_at(indices[i], v * 2) for i, v in enumerate(icounts))),
        )

    def update(self, params, parts=None):
        c.memmove(self.values, self._default_values_c, c.sizeof(self._default_values_c))
        c.memmove(self.parts, self._part_defaults_c, c.sizeof(self._part_defaults_c))
        mins, maxs = self.mins, self.maxs
        values = self.values
        for i, v in params.items():
            if v < mins[i]:
                v = mins[i]
            elif v > maxs[i]:
                v = maxs[i]
            values[i] = v
        if parts:
            pbuf = self.parts
            for i, v in parts.items():
                pbuf[i] = 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)
        self.lib.ResetDrawableDynamicFlags(self.m)
        self.lib.UpdateModel(self.m)

    def frame_bytes(self):
        """Pack dynamic frame data into a compact binary payload for WebGL."""
        n = self.count
        chunks = [
            struct.pack('<I', n),
            c.string_at(self.alphas, n * 4),
            c.string_at(self.orders, n * 4),
        ]
        verts = self.vertices
        for i, vc in enumerate(self.vcounts):
            if vc:
                chunks.append(c.string_at(verts[i], vc * 8))
        return b''.join(chunks)


class Clip:
    __slots__ = ('name', 'duration', 'loop', 'stream', 'dense', 'const')

    def __init__(self, tt, bindings_map):
        self.name = tt.get('m_Name', '')
        mc = tt['m_MuscleClip']
        self.duration = max(0.0, float(mc.get('m_StopTime', 0.0)))
        self.loop = bool(mc.get('m_LoopTime', False))
        gbinds = tt['m_ClipBindingConstant']['genericBindings']
        targets = [bindings_map.get(b['path']) for b in gbinds]

        data = mc['m_Clip']['data']
        sc = data['m_StreamedClip']
        n_stream = int(sc.get('curveCount', 0))
        dc = data['m_DenseClip']
        n_dense = int(dc.get('m_CurveCount', 0))
        cc = data['m_ConstantClip']['data']

        # Parse StreamedClip cubic Hermite segments
        self.stream = []
        if n_stream and sc.get('data'):
            raw = array('I', sc['data']).tobytes()
            per_t = [[] for _ in range(n_stream)]
            per_c = [[] for _ in range(n_stream)]
            pos = 0
            limit = len(raw)
            while pos + 8 <= limit:
                ft, num = struct.unpack_from('<fi', raw, pos)
                pos += 8
                if num < 0 or pos + num * 20 > limit:
                    break
                if ft > 1e30 or math.isnan(ft):
                    pos += num * 20
                    continue
                is_init = ft < -1e30
                t_val = 0.0 if is_init else ft
                for _ in range(num):
                    cidx, a, b, cc_, d = struct.unpack_from('<iffff', raw, pos)
                    pos += 20
                    if 0 <= cidx < n_stream and targets[cidx] is not None:
                        ts = per_t[cidx]
                        cs = per_c[cidx]
                        if ts and ts[-1] == t_val:
                            cs[-1] = (a, b, cc_, d)
                        else:
                            ts.append(t_val)
                            cs.append((a, b, cc_, d))
            for ci in range(n_stream):
                if per_t[ci]:
                    self.stream.append((targets[ci], per_t[ci], per_c[ci]))

        # Parse DenseClip linear samples
        self.dense = []
        if n_dense and dc.get('m_SampleArray'):
            begin = float(dc.get('m_BeginTime', 0.0))
            rate = float(dc.get('m_SampleRate', 30.0)) or 30.0
            frames = int(dc.get('m_FrameCount', 0))
            samples = dc['m_SampleArray']
            if frames > 0 and len(samples) >= frames * n_dense:
                for ci in range(n_dense):
                    tgt = targets[n_stream + ci] if n_stream + ci < len(targets) else None
                    if tgt is not None:
                        vals = [samples[f * n_dense + ci] for f in range(frames)]
                        self.dense.append((tgt, begin, rate, vals))

        # Parse ConstantClip
        self.const = []
        base = n_stream + n_dense
        for ci, val in enumerate(cc):
            if base + ci < len(targets) and targets[base + ci] is not None:
                self.const.append((targets[base + ci], float(val)))

    def evaluate(self, t, loop=None):
        is_loop = self.loop if loop is None else loop
        dur = self.duration
        if dur > 0.0:
            if is_loop:
                t = t % dur
            else:
                if t < 0.0:
                    t = 0.0
                elif t > dur:
                    t = dur
        else:
            t = 0.0

        params = {}
        parts = {}
        se = {}

        def store(tgt, val):
            kind = tgt[0]
            if kind == 'param':
                params[tgt[1]] = val
            elif kind == 'part':
                parts[tgt[1]] = val
            elif kind == 'se':
                se[tgt[1]] = (val, tgt[2])

        for tgt, ts, cs in self.stream:
            k = bisect.bisect_right(ts, t) - 1
            if k < 0:
                k = 0
            dt = t - ts[k]
            if dt < 0.0:
                dt = 0.0
            a, b, c_, d = cs[k]
            store(tgt, ((a * dt + b) * dt + c_) * dt + d)

        for tgt, begin, rate, vals in self.dense:
            f = (t - begin) * rate
            if f <= 0.0:
                val = vals[0]
            elif f >= len(vals) - 1:
                val = vals[-1]
            else:
                i0 = int(f)
                frac = f - i0
                val = vals[i0] * (1.0 - frac) + vals[i0 + 1] * frac
            store(tgt, val)

        for tgt, val in self.const:
            store(tgt, val)

        return params, parts, se


class LayerRuntime:
    def __init__(self, spec):
        self.name = spec['name']
        self.weight = spec['weight']
        self.additive = spec['additive']
        self.states = spec['states']
        self.any_transitions = spec['any_transitions']
        self.default_idx = spec['default_idx']
        self.state_by_name = {s['name'].lower(): i for i, s in enumerate(self.states)}
        self.reset()

    def reset(self):
        self.cur_idx = self.default_idx
        self.cur_time = 0.0
        self.prev_idx = None
        self.prev_time = 0.0
        self.trans_elapsed = 0.0
        self.trans_duration = 0.0

    def _start_transition(self, dest, duration, fixed=True):
        if dest < 0 or dest >= len(self.states):
            return
        cur_state = self.states[self.cur_idx]
        dur = float(duration)
        if not fixed and cur_state['clip'] and cur_state['clip'].duration > 0:
            dur *= cur_state['clip'].duration
        if dur <= 0.001:
            self.prev_idx = None
            self.cur_idx = dest
            self.cur_time = 0.0
            self.trans_elapsed = 0.0
            self.trans_duration = 0.0
        else:
            self.prev_idx = self.cur_idx
            self.prev_time = self.cur_time
            self.cur_idx = dest
            self.cur_time = 0.0
            self.trans_elapsed = 0.0
            self.trans_duration = dur

    def trigger(self, name_lower):
        cur = self.states[self.cur_idx]
        for tr in cur['transitions']:
            if name_lower in tr['triggers']:
                self._start_transition(tr['dest'], tr['duration'], tr['fixed'])
                return True
        for tr in self.any_transitions:
            if name_lower in tr['triggers']:
                self._start_transition(tr['dest'], tr['duration'], tr['fixed'])
                return True
        dest = self.state_by_name.get(name_lower)
        if dest is not None:
            default_dur = 0.45 if self.name.lower() == 'scene' else 0.30
            self._start_transition(dest, default_dur, True)
            return True
        return False

    def jump(self, name_lower, prefer_loop=False):
        if prefer_loop:
            loop_idx = self.state_by_name.get(name_lower + '_loop')
            if loop_idx is not None:
                self.prev_idx = None
                self.cur_idx = loop_idx
                self.cur_time = 0.0
                return True
        idx = self.state_by_name.get(name_lower)
        if idx is not None:
            self.prev_idx = None
            self.cur_idx = idx
            self.cur_time = 0.0
            return True
        return False

    def step(self, dt):
        cur = self.states[self.cur_idx]
        self.cur_time += dt * cur['speed']
        if self.prev_idx is not None:
            prev = self.states[self.prev_idx]
            self.prev_time += dt * prev['speed']
            self.trans_elapsed += dt
            if self.trans_elapsed >= self.trans_duration:
                self.prev_idx = None
                self.trans_elapsed = 0.0
                self.trans_duration = 0.0
        if self.prev_idx is None:
            clip = cur['clip']
            for tr in cur['transitions']:
                if tr['has_exit_time'] and not tr['triggers']:
                    if clip and clip.duration > 0:
                        norm = self.cur_time / clip.duration
                    else:
                        norm = 1.0
                    if norm >= tr['exit_time']:
                        self._start_transition(tr['dest'], tr['duration'], tr['fixed'])
                        break

    def _eval_state(self, idx, t):
        st = self.states[idx]
        clip = st['clip']
        if clip is None:
            return None, None, None
        # States with an automatic exit transition play once into the exit transition
        has_auto_exit = any(tr['has_exit_time'] and not tr['triggers'] for tr in st['transitions'])
        return clip.evaluate(t, loop=(False if has_auto_exit else st['loop']))

    def apply(self, params, parts, defaults, part_defaults, se_out):
        if self.weight <= 0.0:
            return
        w = self.weight
        cp, cpa, cse = self._eval_state(self.cur_idx, self.cur_time)
        if self.prev_idx is not None and self.trans_duration > 0.0:
            alpha = min(1.0, max(0.0, self.trans_elapsed / self.trans_duration))
            pp, ppa, pse = self._eval_state(self.prev_idx, self.prev_time)
        else:
            alpha = 1.0
            pp = ppa = pse = None

        if cse:
            se_out.update(cse)
        if pse:
            for k, v in pse.items():
                if k not in se_out:
                    se_out[k] = v

        if cp is None and pp is None:
            return

        if self.additive:
            keys = set(cp or ()) | set(pp or ())
            for k in keys:
                d = defaults[k]
                v_prev = (pp[k] - d) if (pp is not None and k in pp) else 0.0
                v_cur = (cp[k] - d) if (cp is not None and k in cp) else 0.0
                delta = v_prev * (1.0 - alpha) + v_cur * alpha
                params[k] = params.get(k, d) + delta * w
        else:
            # Override layer
            pkeys = set(cp or ()) | set(pp or ())
            for k in pkeys:
                base = params.get(k, defaults[k])
                v_prev = pp[k] if (pp is not None and k in pp) else base
                v_cur = cp[k] if (cp is not None and k in cp) else base
                blended = v_prev * (1.0 - alpha) + v_cur * alpha
                params[k] = base * (1.0 - w) + blended * w
            pakeys = set(cpa or ()) | set(ppa or ())
            for k in pakeys:
                base = parts.get(k, part_defaults[k])
                v_prev = ppa[k] if (ppa is not None and k in ppa) else base
                v_cur = cpa[k] if (cpa is not None and k in cpa) else base
                blended = v_prev * (1.0 - alpha) + v_cur * alpha
                parts[k] = base * (1.0 - w) + blended * w


def _load_prefab(prefab_path, model, vol_map=None):
    env = UnityPy.load(str(prefab_path))
    gos = {}
    mats = {}
    tex_by_pid = {}
    tex_images = {}
    go_drawable = {}
    go_mats = {}
    param_go = {}
    extra_param_go = {}
    se_bindings = {}
    blink_cfg = {'blend': 2, 'mean': 6.0, 'dev': 2.0, 'scale': 6.0, 'params': []}
    mouth_cfg = {'blend': 1, 'gain': 100.0, 'smooth': 0.45, 'params': []}
    vol_profile = None
    blur_circle = None

    for o in env.objects:
        tname = o.type.name
        if tname == 'GameObject':
            gos[o.path_id] = o.peek_name()
        elif tname == 'Material':
            nm = o.peek_name() or ''
            mats[o.path_id] = nm
            if nm == 'BlurCircle':
                try:
                    fl = dict(o.read_typetree().get('m_SavedProperties', {}).get('m_Floats', []))
                    blur_circle = {'blur': round(float(fl.get('_BlurValue', 0.9)), 3), 'rule': round(float(fl.get('_RuleValue', 1.6)), 3)}
                except Exception:
                    pass
        elif tname == 'Texture2D':
            tex_by_pid[o.path_id] = o

    # Extract textures mapped by texture_(\d+)
    for pid, o in tex_by_pid.items():
        nm = o.peek_name() or ''
        m = TEX_INDEX_RE.search(nm)
        if m:
            idx = int(m.group(1))
            im = o.read().image
            out = io.BytesIO()
            im.save(out, 'PNG', compress_level=1)
            tex_images[idx] = out.getvalue()

    # Inspect MonoBehaviours & MeshRenderers
    for o in env.objects:
        if o.type.name == 'MeshRenderer':
            tt = o.read_typetree()
            gid = tt['m_GameObject']['m_PathID']
            go_mats[gid] = [mats.get(m['m_PathID'], '') for m in tt.get('m_Materials', [])]
        elif o.type.name == 'MonoBehaviour':
            try:
                tt = o.read_typetree()
            except Exception:
                continue
            gid = tt.get('m_GameObject', {}).get('m_PathID')
            if '_unmanagedIndex' in tt and '_screenColor' in tt:
                go_drawable[gid] = int(tt['_unmanagedIndex'])
            elif '_unmanagedIndex' in tt and 'Value' in tt:
                param_go[gid] = int(tt['_unmanagedIndex'])
            elif '_cueName' in tt and gid in gos:
                cue = str(tt['_cueName']).strip().lower()
                vol = float(tt.get('_volume', 1.0))
                if cue:
                    se_bindings[zlib.crc32(('EffectObject/' + gos[gid]).encode())] = ('se', cue, vol)
            elif 'EyeOpening' in tt and 'BlendMode' in tt:
                blink_cfg['blend'] = int(tt['BlendMode'])
            elif 'Mean' in tt and 'MaximumDeviation' in tt and 'Timescale' in tt:
                blink_cfg['mean'] = float(tt['Mean'])
                blink_cfg['dev'] = float(tt['MaximumDeviation'])
                blink_cfg['scale'] = float(tt['Timescale'])
            elif 'MouthOpening' in tt and 'BlendMode' in tt:
                mouth_cfg['blend'] = int(tt['BlendMode'])
            elif 'Gain' in tt and 'Smoothing' in tt:
                mouth_cfg['gain'] = float(tt['Gain'])
                mouth_cfg['smooth'] = float(tt['Smoothing'])
            elif 'sharedProfile' in tt and isinstance(tt['sharedProfile'], dict):
                pid = str(tt['sharedProfile'].get('m_PathID', ''))
                if vol_map and pid in vol_map:
                    vol_profile = dict(vol_map[pid])
                    vol_profile['weight'] = float(tt.get('weight', 1.0))
            elif gid in gos:
                keys = [k for k in tt if not k.startswith('m_')]
                if not keys or keys == ['isMouthForm']:
                    extra_param_go.setdefault(gid, []).append(keys)

    # Identify Mosaic drawables
    mosaic_map = {}
    for gid, mlist in go_mats.items():
        if gid in go_drawable:
            if any('Mosaic' in mn for mn in mlist):
                mosaic_map[go_drawable[gid]] = 1

    # Identify EyeBlink & Mouth parameters
    for gid, pidx in param_go.items():
        nm = gos.get(gid, '')
        extras = extra_param_go.get(gid, [])
        if any(e == ['isMouthForm'] for e in extras) or nm == 'ParamMouthOpenY':
            if pidx not in mouth_cfg['params']:
                mouth_cfg['params'].append(pidx)
        if nm in ('ParamEyeLOpen', 'ParamEyeROpen'):
            if pidx not in blink_cfg['params']:
                blink_cfg['params'].append(pidx)

    # Full bindings map: Cubism params + parts + EffectObject SE triggers
    bindings_map = dict(model.bindings)
    bindings_map.update(se_bindings)

    # Parse AnimationClips
    clips_by_pid = {}
    clips_by_name = {}
    for o in env.objects:
        if o.type.name == 'AnimationClip':
            tt = o.read_typetree()
            clip = Clip(tt, bindings_map)
            clips_by_pid[o.path_id] = clip
            clips_by_name[clip.name.lower()] = clip

    # Parse AnimatorController
    layer_specs = []
    for o in env.objects:
        if o.type.name != 'AnimatorController':
            continue
        tt = o.read_typetree()
        tos = dict(tt.get('m_TOS', []))
        clip_list = [clips_by_pid.get(c_ref['m_PathID']) for c_ref in tt.get('m_AnimationClips', [])]
        ctrl = tt['m_Controller']
        sms = ctrl.get('m_StateMachineArray', [])
        for li, raw_lay in enumerate(ctrl.get('m_LayerArray', [])):
            lay = raw_lay.get('data', raw_lay)
            sm_idx = lay['m_StateMachineIndex']
            sm = sms[sm_idx].get('data', sms[sm_idx])
            raw_states = sm.get('m_StateConstantArray', [])

            def parse_trans(tr_list):
                out = []
                for tr_raw in tr_list:
                    tr = tr_raw.get('data', tr_raw)
                    conds = set()
                    for c_raw in tr.get('m_ConditionConstantArray', []):
                        cd = c_raw.get('data', c_raw)
                        ev_name = tos.get(cd.get('m_EventID'))
                        if ev_name:
                            conds.add(str(ev_name).lower())
                    out.append(dict(
                        dest=int(tr.get('m_DestinationState', 0)),
                        has_exit_time=bool(tr.get('m_HasExitTime', False)),
                        exit_time=float(tr.get('m_ExitTime', 1.0)),
                        duration=float(tr.get('m_TransitionDuration', 0.25)),
                        fixed=bool(tr.get('m_HasFixedDuration', True)),
                        triggers=conds,
                    ))
                return out

            states = []
            for raw_st in raw_states:
                st = raw_st.get('data', raw_st)
                sname = str(tos.get(st['m_NameID'], st['m_NameID']))
                clip = None
                bt = st.get('m_BlendTreeConstantArray', [])
                if bt:
                    nodes = bt[0].get('data', bt[0]).get('m_NodeArray', [])
                    if nodes:
                        cidx = nodes[0].get('data', nodes[0]).get('m_ClipID')
                        if isinstance(cidx, int) and 0 <= cidx < len(clip_list):
                            clip = clip_list[cidx]
                if clip is None and sname.lower() in clips_by_name:
                    clip = clips_by_name[sname.lower()]
                states.append(dict(
                    name=sname,
                    clip=clip,
                    loop=bool(st.get('m_Loop', False)),
                    speed=float(st.get('m_Speed', 1.0)) or 1.0,
                    transitions=parse_trans(st.get('m_TransitionConstantArray', [])),
                ))

            lname = str(tos.get(lay.get('m_Binding'), f'Layer{li}'))
            weight = 1.0 if li == 0 else float(lay.get('m_DefaultWeight', 1.0))
            additive = int(lay.get('(int&)m_LayerBlendingMode', 0)) == 1
            layer_specs.append(dict(
                name=lname,
                weight=weight,
                additive=additive,
                default_idx=int(sm.get('m_DefaultState', 0)),
                states=states,
                any_transitions=parse_trans(sm.get('m_AnyStateTransitionConstantArray', [])),
            ))
        break

    pp = vol_profile or {'bloom': {'threshold': 1.0, 'intensity': 1.8, 'scatter': 0.7, 'tint': [1.0, 0.84, 0.74]}, 'ca': 0.015, 'weight': 1.0}
    if blur_circle:
        pp['blurCircle'] = blur_circle

    return dict(
        textures=tex_images,
        mosaic=mosaic_map,
        layers=layer_specs,
        blink=blink_cfg,
        mouth=mouth_cfg,
        pp=pp,
    )


class Live2DSession:
    def __init__(self, dll, moc_path, prefab_path, vol_map=None):
        self._lock = threading.Lock()
        self.model = Model(dll, moc_path)
        self.prefab = _load_prefab(prefab_path, self.model, vol_map=vol_map)
        self.layers = [LayerRuntime(spec) for spec in self.prefab['layers']]
        self.textures = self.prefab['textures']
        self.blink = self.prefab['blink']
        self.mouth = self.prefab['mouth']
        self._mouth_val = 0.0
        self._prev_se = set()
        self._blink_phase = 0.0
        self._blink_wait = random.uniform(2.0, 5.0)
        self._blink_active = False
        self.step(0.0)

    def layout(self):
        info = self.model.layout(self.prefab['mosaic'])
        info['texCount'] = max(self.textures.keys(), default=-1) + 1
        info['pp'] = self.prefab.get('pp') or {}
        return info

    def texture_png(self, idx):
        return self.textures.get(idx, b'')

    def _step_blink(self, dt):
        if not self.blink['params']:
            return 1.0
        if not self._blink_active:
            self._blink_wait -= dt
            if self._blink_wait <= 0.0:
                self._blink_active = True
                self._blink_phase = 0.0
            return 1.0
        self._blink_phase += dt * max(1.0, self.blink['scale'])
        if self._blink_phase >= math.pi:
            self._blink_active = False
            mean = max(1.5, self.blink['mean'])
            dev = min(mean * 0.6, max(0.2, self.blink['dev']))
            self._blink_wait = random.uniform(mean - dev, mean + dev)
            return 1.0
        return 1.0 - math.sin(self._blink_phase)

    def reset_to(self, scene=None, motions=None, prefer_loop=False):
        with self._lock:
            for layer in self.layers:
                layer.reset()
            self._prev_se.clear()
            if scene:
                s = scene.lower()
                if self.layers:
                    if not self.layers[0].jump(s, prefer_loop=prefer_loop):
                        self.layers[0].trigger(s)
            for mot in (motions or []):
                m = mot.lower()
                for layer in self.layers:
                    if layer.jump(m, prefer_loop=False):
                        break

    def step(self, dt, mouth=0.0, triggers=None):
        with self._lock:
            dt = max(0.0, min(0.1, float(dt)))
            for trig in (triggers or []):
                tl = str(trig).strip().lower()
                if not tl:
                    continue
                for layer in self.layers:
                    if layer.trigger(tl):
                        break
            for layer in self.layers:
                layer.step(dt)

            params = {}
            parts = {}
            se_now = {}
            defaults = self.model.defaults
            part_defaults = self.model.part_defaults
            for layer in self.layers:
                layer.apply(params, parts, defaults, part_defaults, se_now)

            # Auto EyeBlink
            eye_open = self._step_blink(dt)
            bmode = self.blink['blend']
            for pidx in self.blink['params']:
                cur = params.get(pidx, defaults[pidx])
                if bmode == 2:
                    params[pidx] = cur * eye_open
                elif bmode == 0:
                    params[pidx] = eye_open
                else:
                    params[pidx] = cur + (eye_open - 1.0)

            # Voice-driven LipSync
            target_m = max(0.0, min(1.0, float(mouth)))
            smooth = max(0.05, min(0.95, self.mouth['smooth']))
            alpha = 1.0 - math.pow(1.0 - smooth, dt * 60.0) if dt > 0 else 1.0
            self._mouth_val += (target_m - self._mouth_val) * alpha
            if self._mouth_val > 0.002:
                mmode = self.mouth['blend']
                for pidx in self.mouth['params']:
                    cur = params.get(pidx, defaults[pidx])
                    if mmode == 1:
                        params[pidx] = cur + self._mouth_val
                    elif mmode == 2:
                        params[pidx] = cur * self._mouth_val
                    else:
                        params[pidx] = max(cur, self._mouth_val)

            # Rising-edge EffectObject SE triggers
            active_now = {cue for cue, (val, _vol) in se_now.items() if val > 0.5}
            fired = [(cue, se_now[cue][1]) for cue in active_now if cue not in self._prev_se]
            self._prev_se = active_now

            self.model.update(params, parts)
            return self.model.frame_bytes(), fired
