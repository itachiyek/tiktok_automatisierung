"""ffmpeg-Orchestrierung: Segment schneiden -> 9:16 -> Untertitel + Creator-Credit."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Optional

from ..models import Segment
from . import facecam, subtitles, title_card

# Obertitel: Abstand der Titel-Box von der Oberkante (bei 1080x1920).
TITLE_Y = 260
# Im Split-Layout sitzt der Titel ganz oben – das Gesicht darunter bleibt frei.
TITLE_Y_SPLIT = 44
# Beim einzelnen Sprecher-Crop bleibt die Karte ebenfalls am oberen Rand.
TITLE_Y_FOCUS = 44
# Beim Gameplay-PIP bleibt der Hook oberhalb der kleinen Kamera.
TITLE_Y_GAMEPLAY = 44

# Adaptive is the default. FACE_SPLIT remains available as an explicit override.
ADAPTIVE = "adaptive"
FACE_SPLIT = "face_split"

# 9:16-Filter, blur_pad: Original mittig auf unscharfem, formatfüllendem Hintergrund.
BLUR_PAD = (
    "[0:v]split=2[bg][fg];"
    "[bg]scale=1080:1920:force_original_aspect_ratio=increase,"
    "crop=1080:1920,boxblur=24[bg];"
    "[fg]scale=1080:1920:force_original_aspect_ratio=decrease[fg];"
    "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1"
)
# crop: mittiger 9:16-Ausschnitt (Inhalt am Rand geht verloren).
CROP = "crop=ih*9/16:ih,scale=1080:1920,setsar=1"


def ffprobe_duration(path: str) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", path],
            capture_output=True, text=True, check=True,
        ).stdout
        return float(json.loads(out)["format"]["duration"])
    except Exception:
        return 0.0


def _run(cmd: list, cwd: Optional[str] = None) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg fehlgeschlagen: {proc.stderr[-800:]}")


def build_reframe(src: str, seg: Segment, mode: str, clip_cfg: Optional[dict] = None) -> tuple[str, bool, int]:
    """Filtergraph für den 9:16-Zuschnitt: (graph, ist_filter_complex, title_y).

    adaptive entscheidet pro Clip zwischen vertikalem Gameplay mit kompakter
    Facecam-PIP, einem einzelnen Sprecher-Crop und einem kontexttreuen Vollbild.
    face_split bleibt nur als erzwungener Legacy-Modus verfügbar.
    """
    cfg = clip_cfg or {}
    if mode == ADAPTIVE:
        decision = facecam.adaptive_plan_for_clip(src, seg.start, seg.end, cfg)
        if decision.mode == facecam.LAYOUT_GAMEPLAY and decision.gameplay:
            return facecam.build_gameplay_pip_filter(decision.gameplay), True, TITLE_Y_GAMEPLAY
        if decision.mode == facecam.LAYOUT_SPLIT and decision.split:
            return facecam.build_filter(decision.split), True, TITLE_Y_SPLIT
        if decision.mode == facecam.LAYOUT_FOCUS and decision.focus:
            return facecam.build_focus_filter(decision.focus), False, TITLE_Y_FOCUS
        return BLUR_PAD, True, TITLE_Y
    if mode == FACE_SPLIT:
        layout = facecam.plan_for_clip(src, seg.start, seg.end, cfg)
        if layout:
            return facecam.build_filter(layout), True, TITLE_Y_SPLIT
        print("[edit] Kein Gesicht gefunden -> Vollbild-Layout (blur_pad).", flush=True)
        mode = "blur_pad"
    if mode == "crop":
        return CROP, False, TITLE_Y
    return BLUR_PAD, True, TITLE_Y


def cut_and_reframe(
    src: str, seg: Segment, out: str, mode: str = ADAPTIVE, clip_cfg: Optional[dict] = None,
) -> tuple[str, int]:
    """Schneidet das Segment und bringt es ins 9:16-Format. -> (Pfad, title_y)"""
    graph, is_complex, title_y = build_reframe(src, seg, mode, clip_cfg)
    cmd = ["ffmpeg", "-y", "-ss", str(seg.start), "-to", str(seg.end), "-i", src]
    cmd += ["-filter_complex", graph] if is_complex else ["-vf", graph]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        "-loglevel", "error", out,
    ]
    _run(cmd)
    return out, title_y


def burn(
    src: str,
    out: str,
    ass_path: Optional[str],
    credit: Optional[str],
    title_png: Optional[str] = None,
    title_y: int = TITLE_Y,
) -> str:
    filters = []
    cwd = None
    if ass_path:
        # ffmpeg im Ordner der .ass ausführen und nur den Dateinamen referenzieren.
        # So entfällt das Windows-Pfad-Problem (Laufwerk-':' bricht den Filtergraph).
        ass_p = Path(ass_path)
        cwd = str(ass_p.parent)
        filters.append(f"ass={_escape(ass_p.name)}")
    if credit:
        txt = credit.replace(":", r"\:").replace("'", "")
        filters.append(
            "drawtext=text='" + txt + "':fontcolor=white:fontsize=40:"
            "x=(w-text_w)/2:y=h-150:box=1:boxcolor=black@0.45:boxborderw=12"
        )
    if not filters and not title_png:
        # nichts zu brennen -> nur kopieren
        _run(["ffmpeg", "-y", "-i", src, "-c", "copy", "-loglevel", "error", out])
        return out

    enc = [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "copy", "-movflags", "+faststart", "-loglevel", "error", out,
    ]
    if title_png:
        # Titel-Karte (PNG mit runden Ecken) mittig oben auflegen. Das PNG ist ein
        # normaler Input (kein Filtergraph-Pfad) – kein cwd-Trick nötig.
        png_p = Path(title_png)
        base = f"[0:v]{','.join(filters)}[base];" if filters else ""
        label = "[base]" if filters else "[0:v]"
        fc = f"{base}{label}[1:v]overlay=(W-w)/2:{title_y}:enable='lt(t,4)'"
        cmd = [
            "ffmpeg", "-y", "-i", src, "-i", str(png_p), "-filter_complex", fc,
            "-map", "0:a?",
        ] + enc
    else:
        cmd = ["ffmpeg", "-y", "-i", src, "-vf", ",".join(filters)] + enc
    _run(cmd, cwd=cwd)
    return out


def _escape(name: str) -> str:
    # Filtergraph-Sonderzeichen im (reinen) Dateinamen maskieren.
    return name.replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


def make_clip(
    source_path: str,
    seg: Segment,
    clip_cfg: dict,
    credit_text: Optional[str],
    work_dir: str,
    basename: str,
    language: str = "de",
    top_title: str = "",
) -> str:
    """Voller Edit-Pfad: Rückgabe = Pfad zur fertigen 9:16-MP4.

    Keine gesprochenen Untertitel mehr – nur ein kurzer Titel (3–5 Wörter) oben.
    """
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    mode = clip_cfg.get("reframe_mode", ADAPTIVE)

    inter = str(work / f"{basename}_reframe.mp4")
    _, title_y = cut_and_reframe(source_path, seg, inter, mode=mode, clip_cfg=clip_cfg)

    ass_path = None
    title_png = None
    if top_title:
        try:
            title_png = title_card.render_title_card(top_title, str(work / f"{basename}_title.png"))
        except Exception:
            try:  # Fallback ohne Pillow: ASS-Box (eckig, sonst gleicher Look)
                dur = ffprobe_duration(inter) or (seg.end - seg.start)
                ass_path = subtitles.write_title_ass(
                    top_title, str(work / f"{basename}.ass"), min(dur, 4), margin_v=title_y
                )
            except Exception:
                ass_path = None  # Titel optional – Clip trotzdem erzeugen

    credit = credit_text if clip_cfg.get("show_creator_credit", False) else None
    final = str(work / f"{basename}.mp4")
    burn(inter, final, ass_path, credit, title_png=title_png, title_y=title_y)
    # Zwischendateien löschen (Disk sparen – auf CI-Runnern knapp).
    for tmp in (inter, title_png, ass_path):
        try:
            if tmp:
                os.remove(tmp)
        except OSError:
            pass
    return final
