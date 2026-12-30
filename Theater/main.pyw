import sys, os, math, logging, ctypes, traceback
from pathlib import Path
ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
for extra in ('codecs', 'deps'):
    p = ROOT / extra
    if p.is_dir():
        sys.path.insert(0, str(p))
sys.dont_write_bytecode = True
for stream in ('stdout', 'stderr'):
    if getattr(sys, stream) is None:
        setattr(sys, stream, open(os.devnull, 'w'))
from logging.handlers import RotatingFileHandler
logging.basicConfig(level=logging.WARNING, handlers=[RotatingFileHandler(ROOT / 'theater.log', maxBytes=300000, backupCount=1, encoding='utf8')])
title = '深渊剧场 · Dot Abyss'
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.CreateMutexW.restype = ctypes.c_void_p
mutex = kernel.CreateMutexW(None, False, r'Local\DotAbyssLocalTheater')
if ctypes.get_last_error() == 183:
    win = ctypes.windll.user32.FindWindowW(None, title)
    if win:
        ctypes.windll.user32.ShowWindow(win, 9)
        ctypes.windll.user32.SetForegroundWindow(win)
    sys.exit()
try:
    import winreg
    import webview
    from library import Theater, STATE, read as read_json
    from server import start_server

    class _RECT(ctypes.Structure):
        _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long), ('right', ctypes.c_long), ('bottom', ctypes.c_long)]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ('cbSize', ctypes.c_uint),
            ('rcMonitor', _RECT),
            ('rcWork', _RECT),
            ('dwFlags', ctypes.c_uint),
        ]

    def _work_area(hwnd=None):
        if hwnd:
            try:
                user32 = ctypes.windll.user32
                user32.MonitorFromWindow.restype = ctypes.c_void_p
                hmon = user32.MonitorFromWindow(ctypes.c_void_p(int(hwnd)), 2)
                if hmon:
                    mi = _MONITORINFO()
                    mi.cbSize = ctypes.sizeof(_MONITORINFO)
                    if user32.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi)):
                        rc = mi.rcWork
                        return rc.left, rc.top, max(800, rc.right - rc.left), max(480, rc.bottom - rc.top)
            except Exception:
                pass
        rc = _RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0):
            return rc.left, rc.top, max(800, rc.right - rc.left), max(480, rc.bottom - rc.top)
        return 0, 0, ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1)

    def _detect_game_client_size():
        # 1) Prefer currently running game window's exact client area
        hwnd = ctypes.windll.user32.FindWindowW(None, 'ドットアビスX')
        if hwnd:
            rc = _RECT()
            if ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(rc)):
                cw, ch = rc.right - rc.left, rc.bottom - rc.top
                if cw >= 640 and ch >= 360:
                    return cw, ch, True
        # 2) Fallback to Unity PlayerPrefs Screenmanager registry values
        for subkey in (r'Software\EXNOA LLC.\ドットアビスX', r'Software\EXNOA LLC_\ドットアビスX'):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                    vals = {}
                    i = 0
                    while True:
                        try:
                            name, val, _ = winreg.EnumValue(key, i)
                            vals[name] = val
                            i += 1
                        except OSError:
                            break
                    def pick(prefix):
                        for k, v in vals.items():
                            if k.startswith(prefix) and isinstance(v, int) and v > 0:
                                return v
                        return 0
                    gw = pick('Screenmanager Resolution Window Width_') or pick('Screenmanager Resolution Width_')
                    gh = pick('Screenmanager Resolution Window Height_') or pick('Screenmanager Resolution Height_')
                    if gw >= 640 and gh >= 360:
                        return gw, gh, False
            except OSError:
                continue
        return 1280, 720, False

    api = Theater()
    api._monitor()
    def render_html(token):
        style_css = (ROOT / 'theme.css').read_text('utf8')
        for extra_css in ('caption.css', 'preview.css'):
            p = ROOT / extra_css
            if p.is_file():
                style_css += '\n' + p.read_text('utf8')
        return (
            (ROOT / 'index.html').read_text('utf8')
            .replace('/*STYLE*/', style_css)
            .replace('/*SCRIPT*/', f'window.__TOKEN__={token!r};\n' + (ROOT / 'ui.js').read_text('utf8'))
        )
    httpd, base_url, token = start_server(api, render_html)
    wl, wt, work_w, work_h = _work_area()
    prefs = read_json(STATE / 'reader.json')
    init_w = int(prefs.get('winW') or min(1380, int(work_w * .90)))
    init_h = int(prefs.get('winH') or min(820, int(work_h * .86)))
    init_w = max(820, min(work_w, init_w))
    init_h = max(490, min(work_h, init_h))
    window = webview.create_window(
        title, url=f'{base_url}/?t={token}', js_api=api,
        width=init_w, height=init_h,
        min_size=(800, 480), background_color='#10141e', text_select=False,
    )
    user_muted = [False]
    mute_hooked = [False]

    def _sync_webview_mute():
        try:
            from System import Action
            def apply():
                wv = getattr(window.native, 'webview', None)
                core = getattr(wv, 'CoreWebView2', None)
                if core is None:
                    return
                if not mute_hooked[0]:
                    mute_hooked[0] = True
                    def on_muted_changed(_sender, _args):
                        if core.IsMuted != user_muted[0]:
                            core.IsMuted = user_muted[0]
                    core.IsMutedChanged += on_muted_changed
                if core.IsMuted != user_muted[0]:
                    core.IsMuted = user_muted[0]
            if window.native is not None:
                window.native.Invoke(Action(apply))
        except Exception:
            logging.exception('WebView2 mute sync')

    def set_audio_muted(muted=False):
        user_muted[0] = bool(muted)
        _sync_webview_mute()

    def fullscreen():
        window.toggle_fullscreen()

    def _native_metrics():
        wl_, wt_, ww, wh = _work_area()
        info = {
            'clientW': int(window.width), 'clientH': int(window.height),
            'bw': 16, 'bh': 39,
            'x': wl_, 'y': wt_,
            'wl': wl_, 'wt': wt_, 'workW': ww, 'workH': wh,
        }
        try:
            from System import Action
            def read_sz():
                f = window.native
                if f is None:
                    return
                hwnd = int(f.Handle.ToInt64()) if hasattr(f, 'Handle') else None
                mwl, mwt, mww, mwh = _work_area(hwnd)
                cs = f.ClientSize
                info['clientW'] = int(cs.Width)
                info['clientH'] = int(cs.Height)
                info['bw'] = max(0, int(f.Width) - int(cs.Width))
                info['bh'] = max(0, int(f.Height) - int(cs.Height))
                info['x'] = int(f.Location.X)
                info['y'] = int(f.Location.Y)
                info['wl'], info['wt'], info['workW'], info['workH'] = mwl, mwt, mww, mwh
            if window.native is not None:
                window.native.Invoke(Action(read_sz))
        except Exception:
            pass
        return info

    def get_window_info():
        m = _native_metrics()
        gw, gh, glive = _detect_game_client_size()
        return {
            'clientW': m['clientW'], 'clientH': m['clientH'],
            'workW': m['workW'], 'workH': m['workH'],
            'maxClientW': max(800, m['workW'] - m['bw']),
            'maxClientH': max(450, m['workH'] - m['bh']),
            'x': m['x'], 'y': m['y'],
            'gameW': gw, 'gameH': gh, 'gameLive': glive,
            'fullscreen': bool(getattr(window, 'fullscreen', False)),
        }

    def _apply_client_size(client_w, client_h, keep_center=False):
        try:
            if getattr(window, 'fullscreen', False):
                window.toggle_fullscreen()
        except Exception:
            pass
        tw = max(800, int(round(float(client_w))))
        th = max(450, int(round(float(client_h))))
        m = _native_metrics()
        wl_, wt_, ww, wh = m['wl'], m['wt'], m['workW'], m['workH']
        res = [tw, th, ww, wh]
        try:
            from System import Action
            from System.Drawing import Size, Point
            def apply_sz():
                f = window.native
                if f is None:
                    return
                hwnd = int(f.Handle.ToInt64()) if hasattr(f, 'Handle') else None
                mwl, mwt, mww, mwh = _work_area(hwnd)
                old_cx = int(f.Location.X) + int(f.Width) // 2
                old_cy = int(f.Location.Y) + int(f.Height) // 2
                bw = max(0, int(f.Width) - int(f.ClientSize.Width))
                bh = max(0, int(f.Height) - int(f.ClientSize.Height))
                max_cw = max(800, mww - bw)
                max_ch = max(450, mwh - bh)
                cw, ch = tw, th
                if cw > max_cw or ch > max_ch:
                    scale = min(max_cw / cw, max_ch / ch)
                    cw = max(800, int(round(cw * scale)))
                    ch = max(450, int(round(ch * scale)))
                f.ClientSize = Size(cw, ch)
                if keep_center:
                    tx = old_cx - int(f.Width) // 2
                    ty = old_cy - int(f.Height) // 2
                else:
                    tx = mwl + (mww - int(f.Width)) // 2
                    ty = mwt + (mwh - int(f.Height)) // 2
                nx = max(mwl, min(mwl + mww - int(f.Width), tx))
                ny = max(mwt, min(mwt + mwh - int(f.Height), ty))
                f.Location = Point(nx, ny)
                res[0], res[1], res[2], res[3] = int(f.ClientSize.Width), int(f.ClientSize.Height), mww, mwh
            if window.native is not None:
                window.native.Invoke(Action(apply_sz))
        except Exception:
            logging.exception('resize_window')
            window.resize(min(ww, tw), min(wh, th))
        return {'clientW': res[0], 'clientH': res[1], 'workW': res[2], 'workH': res[3]}

    def resize_window(client_w, client_h):
        return _apply_client_size(client_w, client_h, keep_center=False)

    def fit_aspect_16_9():
        m = _native_metrics()
        max_cw = max(800, m['workW'] - m['bw'])
        max_ch = max(450, m['workH'] - m['bh'])
        max_k = max(50, min(max_cw // 16, max_ch // 9))
        area_k = round(math.sqrt(max(1, m['clientW'] * m['clientH']) / 144.0))
        k = max(50, min(max_k, area_k))
        return _apply_client_size(k * 16, k * 9, keep_center=True)

    def scale_window(factor=1.1):
        try:
            fac = float(factor)
        except (TypeError, ValueError):
            fac = 1.0
        fac = max(0.5, min(2.0, fac))
        m = _native_metrics()
        max_cw = max(800, m['workW'] - m['bw'])
        max_ch = max(450, m['workH'] - m['bh'])
        max_k = max(50, min(max_cw // 16, max_ch // 9))
        cur_k = max(50, min(max_k, round(m['clientW'] / 16.0)))
        target_k = round((m['clientW'] * fac) / 16.0)
        if fac > 1.001 and target_k <= cur_k:
            target_k = cur_k + 4
        elif fac < 0.999 and target_k >= cur_k:
            target_k = cur_k - 4
        k = max(50, min(max_k, target_k))
        return _apply_client_size(k * 16, k * 9, keep_center=True)

    def move_window(dx, dy):
        try:
            ix, iy = int(round(float(dx))), int(round(float(dy)))
        except (TypeError, ValueError):
            ix, iy = 0, 0
        m = _native_metrics()
        res = [m['x'], m['y']]
        try:
            from System import Action
            from System.Drawing import Point
            def apply_pos():
                f = window.native
                if f is None:
                    return
                hwnd = int(f.Handle.ToInt64()) if hasattr(f, 'Handle') else None
                mwl, mwt, mww, mwh = _work_area(hwnd)
                nx = max(mwl - int(f.Width) + 120, min(mwl + mww - 120, int(f.Location.X) + ix))
                ny = max(mwt, min(mwt + mwh - 60, int(f.Location.Y) + iy))
                f.Location = Point(nx, ny)
                res[0], res[1] = int(f.Location.X), int(f.Location.Y)
            if window.native is not None:
                window.native.Invoke(Action(apply_pos))
        except Exception:
            logging.exception('move_window')
        return {'x': res[0], 'y': res[1]}

    def pick_save_pack(default_name='dotabyss_pack.dabpack'):
        name = str(default_name or 'dotabyss_pack.dabpack').strip() or 'dotabyss_pack.dabpack'
        name = ''.join('_' if c in '<>:"/\\|?*' else c for c in name)
        if not name.lower().endswith(('.dabpack', '.zip')):
            name += '.dabpack'
        try:
            dlg_type = webview.FileDialog.SAVE if hasattr(webview, 'FileDialog') else webview.SAVE_DIALOG
            chosen = window.create_file_dialog(
                dlg_type,
                save_filename=name,
                file_types=('深渊剧场资源包 (*.dabpack)', 'All files (*.*)'),
            )
            if isinstance(chosen, (list, tuple)):
                path = str(chosen[0]) if chosen else ''
            else:
                path = str(chosen or '')
            path = path.strip()
            if path and not path.lower().endswith(('.dabpack', '.zip')):
                path += '.dabpack'
            return path
        except Exception:
            logging.exception('pick_save_pack')
            return ''

    def pick_open_pack(allow_multiple=True):
        try:
            dlg_type = webview.FileDialog.OPEN if hasattr(webview, 'FileDialog') else webview.OPEN_DIALOG
            chosen = window.create_file_dialog(
                dlg_type,
                allow_multiple=bool(allow_multiple),
                file_types=('深渊剧场资源包 (*.dabpack;*.zip)', 'All files (*.*)'),
            )
            if not chosen:
                return []
            if isinstance(chosen, (list, tuple)):
                return [str(p).strip() for p in chosen if str(p or '').strip()]
            s = str(chosen).strip()
            return [s] if s else []
        except Exception:
            logging.exception('pick_open_pack')
            return []

    def pick_game_folder():
        try:
            chosen = window.create_file_dialog(webview.FileDialog.FOLDER, allow_multiple=False)
            if not chosen:
                return None
            folder = chosen[0] if isinstance(chosen, (list, tuple)) else chosen
            return api._select_game_folder(folder)
        except Exception:
            logging.exception('pick_game_folder')
            return dict(ok=False, message='无法读取或保存游戏目录，请检查文件夹权限。')

    window.expose(
        fullscreen, set_audio_muted, get_window_info, resize_window,
        fit_aspect_16_9, scale_window, move_window,
        pick_save_pack, pick_open_pack, pick_game_folder,
    )
    window.events.loaded += lambda: _sync_webview_mute()
    webview.settings['ALLOW_DOWNLOADS'] = False
    try:
        webview.start(gui='edgechromium', private_mode=True)
    finally:
        httpd.shutdown()
except Exception:
    logging.exception('Application startup')
    ctypes.windll.user32.MessageBoxW(None, '打开失败：' + traceback.format_exc().splitlines()[-1] + '\n详见 ' + str(ROOT / 'theater.log'), title, 16)
