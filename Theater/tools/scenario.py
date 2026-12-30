# -*- coding: utf-8 -*-
"""剧情脚本解析:把命令式 ``.txt`` 脚本编译成离线播放用的紧凑事件流。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import UnityPy

from .catalog import BundleRecord

SCRIPT_KEY_RE = re.compile(r"_([a-z]{2,4}_[0-9a-z]+)_\1\.txt_", re.I)
ART_ID_RE = re.compile(r"^\d{6,}[A-Za-z]?$")
FACE_RE = re.compile(r"^(?:Face|Eye)[A-Za-z0-9]+$")
SLOT_RE = re.compile(r"^chara_\d+$")
VOICE_RE = re.compile(r"^[a-z]*v[a-z]?_\d+_\d+_\d+$", re.I)
L2D_SHOW_RE = re.compile(r"^l2d_(\d{8,14})$", re.I)
BG_PREFIX = "UI/BG/Novel/"

MAX_EVENTS = 40000
MAX_JUMPS = 400

PREFIX_SERIES = {"mas": "main", "men": "home", "hmn": "chara", "hmr": "tavern", "evs": "side"}


def load_script_text(data: Path) -> str | None:
    env = UnityPy.load(str(data))
    for obj in env.objects:
        if obj.type.name != "TextAsset":
            continue
        d = obj.read()
        raw = getattr(d, "m_Script", None)
        if raw is None:
            raw = getattr(d, "script", "")
        return raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
    return None


def scan_scripts(records: list[BundleRecord], cache_dir: Path) -> dict[str, tuple[BundleRecord, Path]]:
    found: dict[str, list[tuple[str, BundleRecord, Path]]] = {}
    for record in records:
        m = SCRIPT_KEY_RE.search(record.asset_hint or "")
        if not m:
            continue
        cdn_dir = cache_dir / record.cdn
        if not cdn_dir.is_dir():
            continue
        data = next((p / "__data" for p in cdn_dir.iterdir() if (p / "__data").is_file()), None)
        if data is None:
            continue
        found.setdefault(m.group(1), []).append((record.cdn, record, data))
    return {key: (sorted(v)[0][1], sorted(v)[0][2]) for key, v in found.items()}


def _num(text: str) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _pct_of_px(x: float) -> float:
    return round(50.0 + x / 19.2, 2)


def _pct_of_dot(x: float) -> float:
    return round(x * 5.0, 2)


def _face_of(parts: list[str]) -> str:
    for p in parts:
        if FACE_RE.match(p.strip()):
            return p.strip()
    return ""


def _voice_of(parts: list[str]) -> str:
    for p in reversed(parts):
        s = p.strip()
        if VOICE_RE.match(s):
            return s.lower()
    return ""


def _message_parts(parts: list[str]) -> tuple[str, str, str, str]:
    """解析 ``message`` 行,返回 (说话人, 文本, 角色槽, 语音id)。"""
    speaker = parts[1].strip() if len(parts) > 1 else ""
    slot = parts[-1].strip() if parts and SLOT_RE.match(parts[-1].strip()) else ""
    voice = _voice_of(parts[3:]) if len(parts) > 3 else ""
    if len(parts) >= 6 and slot:
        text = ",".join(parts[2:-3])
    elif len(parts) >= 5 and voice and parts[-1].strip().lower() == voice:
        text = ",".join(parts[2:-2])
    elif len(parts) > 2:
        text = parts[2]
    else:
        text = ""
    return speaker, text, slot, voice


def _l2d_message_parts(parts: list[str]) -> tuple[str, str, str]:
    """解析 ``l2dmessage`` 行,返回 (说话人, 文本, 语音id)。"""
    speaker = parts[1].strip() if len(parts) > 1 else ""
    voice = _voice_of(parts[3:]) if len(parts) > 3 else ""
    if len(parts) >= 5 and voice and parts[-1].strip().lower() == voice:
        text = ",".join(parts[2:-2])
    elif len(parts) > 2:
        text = parts[2]
    else:
        text = ""
    return speaker, text, voice


def parse_script(text: str, known_art: set[str] | None = None) -> dict[str, Any]:
    """把脚本文本编译成完整离线演出事件流(含立绘、背景、语音、BGM、BGV、SE、Live2D、淡入淡出)。"""
    known = known_art or set()
    lines = text.splitlines()
    labels: dict[str, int] = {}
    for i, raw in enumerate(lines):
        s = raw.strip().lstrip("\ufeff")
        if s.startswith(":") and len(s) > 1:
            labels[s[1:].strip()] = i

    ev: list[list[Any]] = []
    cast: dict[str, str] = {}
    bgs: set[str] = set()
    arts: set[str] = set()
    l2ds: set[str] = set()
    voices: list[str] = []
    bgms: set[str] = set()
    bgvs: set[str] = set()
    ignored: dict[str, int] = {}
    dot_stage = False
    i = 0
    jumps = 0
    while i < len(lines) and len(ev) < MAX_EVENTS:
        raw = lines[i].strip().lstrip("\ufeff")
        i += 1
        if not raw or raw.startswith("//") or raw.startswith(":"):
            continue
        parts = raw.split(",")
        cmd = parts[0].strip().lower()

        def arg(idx: int) -> str:
            return parts[idx].strip() if len(parts) > idx else ""

        if cmd == "bg":
            bg = arg(1)
            if bg:
                ev.append(["b", bg])
                bgs.add(bg)
        elif cmd == "subimage":
            path = arg(1)
            if path.startswith(BG_PREFIX):
                bg = path[len(BG_PREFIX):].strip("/")
                if bg:
                    ev.append(["b", bg])
                    bgs.add(bg)
        elif cmd == "dotbgload":
            dot_stage = True
        elif cmd == "charaload":
            slot, art, name = arg(1), arg(2), arg(3)
            if slot:
                ev.append(["+", slot, art, name, 0 if art in known else 1, 0])
                if art:
                    cast[slot] = f"{art}|{name}"
                    arts.add(art)
        elif cmd == "objectload" and arg(2).upper() == "CHARA":
            slot, art, name = arg(1), arg(3), arg(4)
            if slot:
                ev.append(["+", slot, art, name, 0 if art in known else 1, 1])
                if art:
                    cast[slot] = f"{art}|{name}"
                    arts.add(art)
        elif cmd in ("charashow", "charashowalpha", "asynccharashow", "asynccharashowalpha",
                     "objectshow", "asyncobjectshow"):
            if arg(1):
                ev.append(["sh", arg(1)])
        elif cmd in ("charahide", "asynccharahide", "objecthide", "asyncobjecthide"):
            if arg(1):
                ev.append(["h", arg(1)])
        elif cmd in ("charamove", "asynccharamove"):
            slot = arg(1)
            axis = next((k for k, p in enumerate(parts) if p.strip().lower() in ("x", "charaheight")), -1)
            if slot and axis >= 0 and len(parts) > axis + 1:
                v = _num(parts[axis + 1])
                if v is not None:
                    if parts[axis].strip().lower() == "x":
                        ev.append(["x", slot, _pct_of_px(v)])
                    else:
                        ev.append(["y", slot, v])
        elif cmd in ("dotmove", "asyncdotmove"):
            slot, v = arg(1), _num(arg(3))
            if slot and v is not None:
                ev.append(["x", slot, _pct_of_dot(v)])
        elif cmd in ("charascale", "asynccharascale"):
            slot, v = arg(1), _num(arg(2))
            if slot and v is not None:
                ev.append(["s", slot, v])
        elif cmd in ("charaface", "asynccharaface"):
            slot, face = arg(1), _face_of(parts[2:])
            if slot and face:
                ev.append(["f", slot, face])
        elif cmd == "charapose":
            slot, pnum = arg(1), _num(arg(2))
            if slot and pnum is not None:
                ev.append(["p", slot, int(pnum)])
        elif cmd in ("charaemo", "asynccharaemo", "objectemo", "asyncobjectemo"):
            slot, emo, mode = arg(1), arg(2), arg(3).upper()
            if slot and emo:
                ev.append(["e", slot, emo, "STOP" if mode == "STOP" else "CONT"])
        elif cmd == "emodelete":
            ev.append(["e", arg(1) or "*", "", "CONT"])
        elif cmd == "cleanall":
            scope = arg(1).upper() or "ALL"
            ev.append(["clr", scope])
        elif cmd == "l2dshow":
            m = L2D_SHOW_RE.match(arg(1))
            if m:
                mid = m.group(1)
                ev.append(["l2d", mid])
                l2ds.add(mid)
        elif cmd == "l2dhide":
            ev.append(["l2d", ""])
        elif cmd == "l2dmotion":
            mot = arg(1)
            if mot:
                ev.append(["lm", mot, 0.0])
        elif cmd == "asyncl2dmotion":
            mot = arg(1)
            delay = _num(arg(4)) or 0.0
            if mot:
                ev.append(["lm", mot, max(0.0, delay)])
        elif cmd == "bgmplay":
            bgm = arg(2).lower()
            fade = _num(arg(3)) or 0.5
            if bgm:
                ev.append(["bgm", bgm, fade])
                bgms.add(bgm)
        elif cmd == "bgmstop":
            fade = _num(arg(2)) or 0.5
            ev.append(["bgm", "", fade])
        elif cmd == "bgvplay":
            bgv = arg(2).lower()
            if bgv:
                ev.append(["bgv", bgv])
                bgvs.add(bgv)
        elif cmd == "bgvstop":
            ev.append(["bgv", ""])
        elif cmd == "seplay":
            se = arg(2).lower()
            if se:
                ev.append(["se", se, 0.0])
        elif cmd == "asyncseplay":
            se = arg(2).lower()
            delay = _num(arg(6)) or 0.0
            if se:
                ev.append(["se", se, max(0.0, delay)])
        elif cmd in ("fade", "asyncfade"):
            direction = arg(1).lower()
            color = arg(2).lower() or "black"
            dur = _num(arg(3)) or 0.5
            if direction in ("in", "out"):
                ev.append(["fade", direction, color, dur])
        elif cmd in ("transitionfade", "asynctransitionfade"):
            direction = arg(2).lower()
            color = arg(3).lower() or "black"
            dur = _num(arg(4)) or 0.5
            if direction in ("in", "out"):
                ev.append(["fade", direction, color, dur])
        elif cmd in ("blur", "asyncblur"):
            on = arg(1).lower() == "on"
            ev.append(["blur", 1 if on else 0])
        elif cmd == "screeneffect":
            kind = arg(1).upper()
            on = arg(2).lower() == "on"
            strength = _num(arg(3)) or 1.0
            if kind:
                ev.append(["fx", kind, 1 if on else 0, strength])
        elif cmd == "popupbgfade":
            r, g, b, a = _num(arg(2)) or 0, _num(arg(3)) or 0, _num(arg(4)) or 0, _num(arg(5)) or 0
            ev.append(["tint", int(r), int(g), int(b), round(a / 255.0, 3)])
        elif cmd in ("subimagefade", "asyncsubimagefade"):
            # subimagefade,<id>,<fromAlpha>,<toAlpha>,<dur>
            to_a = _num(arg(3))
            if to_a is not None:
                ev.append(["dim", round(max(0.0, min(0.85, to_a)), 3)])
        elif cmd == "subimagedelete":
            ev.append(["dim", 0.0])
        elif cmd == "bgcolor":
            r, g, b = _num(arg(1)), _num(arg(2)), _num(arg(3))
            if r is not None and g is not None and b is not None:
                ev.append(["bgc", int(r), int(g), int(b)])
        elif cmd == "linework":
            on = arg(1).lower() == "on"
            col = arg(2).lower() or "white"
            lvl = arg(3).lower() or "middle"
            ev.append(["lw", 1 if on else 0, col, lvl])
        elif cmd == "colorfade":
            dur = _num(arg(1)) or 0.25
            r, g, b = int(_num(arg(2)) or 255), int(_num(arg(3)) or 255), int(_num(arg(4)) or 255)
            ev.append(["flash", r, g, b, dur])
        elif cmd == "prefabshowall":
            pref = arg(2).lower()
            if "romanceshine" in pref:
                ev.append(["pt", "romance"])
            elif "snow" in pref:
                ev.append(["pt", "snow"])
            elif "teleport" in pref:
                ev.append(["pt", "teleport"])
        elif cmd == "prefabloadui":
            pref = arg(2).lower()
            if "speedlines" in pref:
                ev.append(["lw", 1, "white", "strong"])
            elif "monitorfilter" in pref:
                ev.append(["fx", "MONITOR", 1, 1.0])
        elif cmd == "prefabdeleteui":
            ev.append(["lw", 0, "white", "middle"])
            ev.append(["fx", "MONITOR", 0, 0.0])
        elif cmd == "adultui":
            ev.append(["aui", 1 if arg(1).lower() == "on" else 0])
        elif cmd == "message":
            speaker, body, slot, voice = _message_parts(parts)
            if body or speaker:
                ev.append(["m", speaker, body, slot, voice])
                if voice:
                    voices.append(voice)
        elif cmd == "dotmessage":
            speaker, body = arg(1), arg(2)
            obj = arg(8) if len(parts) > 12 else ""
            emo = arg(10) if len(parts) > 12 else ""
            voice = _voice_of(parts[3:])
            if obj and emo:
                ev.append(["f", obj, emo])
            ev.append(["m", speaker, body, obj, voice])
            if voice:
                voices.append(voice)
        elif cmd == "l2dmessage":
            speaker, body, voice = _l2d_message_parts(parts)
            if body:
                ev.append(["m", speaker, body, "", voice])
                if voice:
                    voices.append(voice)
        elif cmd in ("messagetextcenter", "messagetextunder"):
            body = arg(2)
            if body:
                ev.append(["n", body, "c"] if cmd == "messagetextcenter" else ["n", body])
        elif cmd == "labeljump":
            target = arg(1).strip()
            if target and target in labels and jumps < MAX_JUMPS:
                i = labels[target]
                jumps += 1
        else:
            ignored[cmd] = ignored.get(cmd, 0) + 1

    return {
        "ev": ev,
        "cast": cast,
        "bgs": sorted(bgs),
        "arts": sorted(arts),
        "l2ds": sorted(l2ds),
        "voices": voices,
        "bgms": sorted(bgms),
        "bgvs": sorted(bgvs),
        "dot_stage": dot_stage,
        "ignored": dict(sorted(ignored.items(), key=lambda kv: -kv[1])),
    }


def story_js(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return f'window.STORY=window.STORY||{{}};window.STORY[{json.dumps(payload["key"])}]={body};\n'


def build_story_payload(key: str, text: str, meta: dict[str, Any] | None,
                        known_art: set[str] | None = None) -> dict[str, Any]:
    parsed = parse_script(text, known_art)
    meta = meta or {}
    return {
        "key": key,
        "series": meta.get("series", ""),
        "title": meta.get("title", ""),
        "character": meta.get("character", ""),
        "chapter": meta.get("chapter_name", ""),
        "ev": parsed["ev"],
        "cast": parsed["cast"],
        "bgs": parsed["bgs"],
        "arts": parsed["arts"],
        "dot_stage": parsed["dot_stage"],
    }
