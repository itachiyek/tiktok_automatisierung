"""Orchestrator: verbindet Ingest -> Highlight -> Edit -> Metadaten -> Review -> Upload."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from . import db
from .config import (
    Creator,
    DOWNLOAD_DIR,
    RENDER_DIR,
    Config,
    ensure_dirs,
    load_config,
    twitch_credentials,
    youtube_api_key,
)
from .edit import editor
from .highlight.selector import select_segments
from .ingest.downloader import download
from .ingest.twitch import TwitchClient
from .ingest.youtube import YouTubeClient
from .metadata import generator
from .models import Clip, Segment, SourceItem
from .review import quality_gate, virality
from .upload.tiktok import upload_clip


def _log(msg: str) -> None:
    print(f"[pipeline] {msg}", flush=True)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


# Füllwörter, auf denen ein Kurztitel nicht enden darf (sonst "…UND").
_STOP = {
    "und", "oder", "aber", "mit", "bei", "der", "die", "das", "den", "dem", "des",
    "ein", "eine", "einen", "einem", "einer", "im", "in", "am", "an", "auf", "aus",
    "für", "zu", "zum", "zur", "von", "vom", "&", "the", "a", "and", "with", "of",
    "to", "my", "is", "vs", "x",
}


def _short_hook(title: str, max_words: int = 5, max_chars: int = 34) -> str:
    """Sinnvolle 3–5-Wort-Kurzbeschreibung für oben im Clip.

    - alles nach dem ersten '|' abschneiden (dort steht oft Twitch-Command-Spam)
    - Chat-Befehle (!x/#x/@x) und Spam-Wörter ("WWWWWW", "?????") raus
    - nie auf einem Füllwort enden ("…UND")
    """
    head = generator._SPAM_RUN_RE.sub(" ", (title or "").split("|")[0])
    # Am ersten Satzende-Zeichen abschneiden, wenn dort schon ein sinnvoller
    # Teil steht (z. B. "Die beste Crew der Welt! SAND …" -> "Die beste Crew der Welt").
    first = re.split(r"[!?.:]", head)[0].strip()
    if len(first.split()) >= 3:
        head = first
    words = [
        w for w in re.split(r"\s+", head)
        if w and not w.startswith(("!", "#", "@")) and not generator._is_spam_word(w)
    ]
    if len(words) > max_words:
        return ""
    while words and words[-1].lower().strip(".,!?:;-") in _STOP:
        words.pop()
    hook = " ".join(words).strip(" -–—|:.,")
    return hook if len(hook) <= max_chars else ""


def _rfc3339_days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _overlaps(a0: float, a1: float, b0: float, b1: float) -> bool:
    return a0 < b1 and b0 < a1


def _next_free_window(
    duration: float, win: float, first_start: float,
    used: list[tuple[float, float]], max_cands: int = 40,
) -> Optional[float]:
    """Nächster Fensterstart, der keine bereits genutzte Stelle überlappt.

    Kandidaten: ab first_start in win-Schritten Richtung Stream-Ende, danach
    rückwärts vor first_start (bis min. 300s, Intro überspringen). None = VOD
    ausgeschöpft.
    """
    cands: list[float] = []
    s = first_start
    while s + win <= duration and len(cands) < max_cands:
        cands.append(s)
        s += win
    s = first_start - win
    while s >= 300 and len(cands) < max_cands:
        cands.append(s)
        s -= win
    for c in cands:
        if not any(_overlaps(c, c + win, u0, u1) for u0, u1 in used):
            return c
    return None


def gather_sources(
    creator: Creator,
    include_vods: bool,
    include_youtube: bool,
    limit: int,
    include_clips: bool = True,
) -> List[SourceItem]:
    sources: List[SourceItem] = []
    tw = creator.twitch
    if tw.get("login"):
        cid, csec = twitch_credentials()
        try:
            client = TwitchClient(cid or "", csec or "")
            if include_clips and tw.get("pull_existing_clips", True):
                sources += client.get_clips(
                    tw["login"], started_at=_rfc3339_days_ago(7), limit=limit
                )
            if include_vods and tw.get("pull_vods"):
                sources += client.get_vods(tw["login"], limit=limit)
        except Exception as exc:
            _log(f"Twitch-Ingest fehlgeschlagen ({creator.id}): {exc}")

    if include_youtube and creator.youtube.get("channel_id"):
        try:
            yt = YouTubeClient(youtube_api_key() or "")
            sources += yt.get_recent_uploads(creator.youtube["channel_id"], limit=limit)
        except Exception as exc:
            _log(f"YouTube-Ingest fehlgeschlagen ({creator.id}): {exc}")
    return sources


def process_source(
    conn, creator: Creator, source: SourceItem, auto_upload: bool, reuse: bool = False
) -> List[Clip]:
    """Quelle verarbeiten. reuse=True: bereits verarbeitete VODs erneut anzapfen –
    an einem noch nicht genutzten Fenster (kein neues Material verfügbar)."""
    if db.is_processed(conn, source.key) and not reuse:
        return []
    if reuse and source.is_pre_clipped:
        return []  # fertige Clips haben keine "andere Stelle"
    ensure_dirs()
    created: List[Clip] = []

    name = _safe(source.key)
    win = float(creator.clip.get("vod_window_sec", 720))
    win_start = float(creator.clip.get("vod_window_start_sec", 1800))
    window_threshold = float(creator.clip.get("window_if_longer_than_sec", 2700))
    # Sehr lange Quellen (z. B. mehrstündige Twitch-VODs) nur als Fenster laden,
    # statt mehrerer GB. Kürzere (YouTube-Uploads) komplett -> bessere Auswahl.
    needs_window = (not source.is_pre_clipped) and source.duration_sec > window_threshold
    used = db.used_ranges(conn, creator.id, source.key) if reuse else []

    offset = 0.0  # Fensterstart = Offset der Segmente im Gesamt-VOD
    if needs_window:
        if reuse:
            # Das Standard-Fenster gilt immer als verbraucht (Erstverarbeitung).
            occupied = used + [(win_start, win_start + win)]
            nxt = _next_free_window(source.duration_sec, win, win_start, occupied)
            if nxt is None:
                _log(f"Wiederverwendung: keine freien Fenster mehr ({source.key}).")
                return []
            start = nxt
            _log(f"Wiederverwendung: neues Fenster ab {start/60:.0f} min ({source.key}) …")
        else:
            start = min(win_start, max(0.0, source.duration_sec - win))
            _log(f"Langes Video: lade {win/60:.0f}-min-Fenster ab {start/60:.0f} min …")
        offset = start
        local = download(source.url, DOWNLOAD_DIR, f"{name}_w{int(start)}", start_sec=start, dur_sec=win)
    else:
        local = download(source.url, DOWNLOAD_DIR, name)
    if not local:
        _log(f"Download fehlgeschlagen: {source.url}")
        if not reuse:
            db.mark_processed(conn, source.key, creator.id)
        return []

    try:
        return _process_downloaded(
            conn, creator, source, auto_upload, reuse, local, offset, used, created
        )
    finally:
        # Große Quelldatei (VOD-Fenster, ~100–300 MB) nach Verarbeitung löschen –
        # sonst läuft die CI-Disk bei vielen Quellen pro Lauf voll.
        try:
            os.remove(local)
        except OSError:
            pass


def _process_downloaded(
    conn, creator: Creator, source: SourceItem, auto_upload: bool, reuse: bool,
    local: str, offset: float, used: list, created: List[Clip],
) -> List[Clip]:
    # Immer breit scannen (mind. 6 Kandidaten), damit das Gate auch bei hoher
    # Schwelle/kleinem Keep-Wert genug Auswahl hat – die besten gewinnen.
    max_clips = int(creator.clip.get("max_clips_per_source", 3))
    n_cand = max(6, max_clips * 3)
    candidates = select_segments(source, local, creator.clip, max_clips=n_cand)
    if reuse and used:
        candidates = [
            s for s in candidates
            if not any(_overlaps(s.start + offset, s.end + offset, u0, u1) for u0, u1 in used)
        ]
    if not candidates:
        _log(f"Keine (neuen) Kandidaten-Segmente: {source.key}")
        db.mark_processed(conn, source.key, creator.id)
        return []

    ranked = virality.rank(
        local, candidates,
        name=creator.name,
        niche=", ".join(creator.style.get("niche", []) or ["entertainment"]),
        language=creator.style.get("language", "de"),
        max_keep=max_clips,
        min_score=float(creator.clip.get("min_viral_score", 6.0)),
    )
    if not ranked:
        _log(f"Viralitäts-Gate: kein Segment über der Schwelle ({source.key}).")
        db.mark_processed(conn, source.key, creator.id)
        return []

    credit = f"Credit: {creator.name}"
    for seg, transcript, vscore in ranked:
        try:
            # In der DB in VOD-Absolutzeit speichern (Dedup über Fenster hinweg);
            # geschnitten wird relativ zur heruntergeladenen Fenster-Datei.
            abs_seg = Segment(round(seg.start + offset, 2), round(seg.end + offset, 2), seg.score)
            basename = _safe(f"{source.key}_{int(abs_seg.start)}")
            meta = generator.generate(creator.style, creator.name, source, transcript=transcript or None)
            # VOD-Titel beschreiben den Stream und können für den Ausschnitt falsch sein.
            title = meta.hook or (source.title if source.is_pre_clipped else "")
            top_title = _short_hook(title)
            final = editor.make_clip(
                local, seg, creator.clip, credit, str(RENDER_DIR),
                basename, language=creator.style.get("language", "de"),
                top_title=top_title,
            )
            clip = Clip(
                creator_id=creator.id, source_key=source.key, segment=abs_seg,
                path=final, meta=meta,
            )
            ok, reason = quality_gate.check(conn, clip, creator.clip)
            if not ok:
                _log(f"Clip verworfen ({reason}): {basename}")
                Path(final).unlink(missing_ok=True)
                continue
            clip.status = quality_gate.decide_status(creator.clip)
            if creator.clip.get("cloud_review_unscored"):
                clip.status = "approved" if vscore is not None else "pending_review"
            db.save_clip(conn, clip)
            created.append(clip)
            # Fürs manuelle Posten: Caption + Hashtags als .txt neben den Clip legen.
            try:
                Path(final).with_suffix(".txt").write_text(meta.tiktok_caption(), encoding="utf-8")
            except Exception:
                pass
            shown = f", viral {vscore:.1f}" if vscore is not None else ""
            _log(f"Clip erstellt #{clip.id} [{clip.status}{shown}]: {final}")

            token = creator.tiktok_access_token()
            if auto_upload and clip.status == "approved" and token and clip.id:
                _upload(conn, creator, clip, token)
        except Exception as exc:
            _log(f"Edit/Meta fehlgeschlagen ({source.key} @{seg.start:.0f}s): {exc}")

    db.mark_processed(conn, source.key, creator.id)
    return created


def _upload(conn, creator: Creator, clip: Clip, token: str) -> None:
    privacy = creator.posting.get("privacy_level", "SELF_ONLY")
    try:
        caption = clip.meta.tiktok_caption() if clip.meta else ""
        pid = upload_clip(token, clip.path, caption, privacy=privacy)
        db.update_status(conn, clip.id, "uploaded", tiktok_id=pid)
        _log(f"Hochgeladen #{clip.id} -> publish_id={pid} (privacy={privacy})")
    except Exception as exc:
        db.update_status(conn, clip.id, "failed")
        _log(f"Upload fehlgeschlagen #{clip.id}: {exc}")


def run(
    creator_id: Optional[str] = None,
    dry_run: bool = False,
    limit: int = 3,
    include_vods: bool = False,
    include_youtube: bool = False,
    auto_upload: bool = False,
    include_clips: bool = True,
    config: Optional[Config] = None,
    reuse_windows: bool = False,
) -> List[Clip]:
    cfg = config or load_config()
    conn = db.init_db()
    creators = [cfg.get(creator_id)] if creator_id else cfg.creators
    creators = [c for c in creators if c]
    if not creators:
        _log("Keine passenden Creator in der Config gefunden.")
        return []

    all_clips: List[Clip] = []
    for creator in creators:
        if not creator.consent:
            _log(f"Übersprungen (keine Einwilligung): {creator.id}")
            continue
        _log(f"=== {creator.name} ({creator.id}) ===")
        sources = gather_sources(creator, include_vods, include_youtube, limit, include_clips)
        _log(f"{len(sources)} Quelle(n) gefunden.")

        if dry_run:
            for s in sources[:limit]:
                _log(f"  [dry-run] würde verarbeiten: {s.platform} | {s.title!r} | {s.url}")
            continue

        for source in sources[:limit]:
            all_clips += process_source(conn, creator, source, auto_upload, reuse=reuse_windows)

    _log(f"Fertig. {len(all_clips)} Clip(s) erzeugt.")
    return all_clips


def upload_approved(creator_id: Optional[str] = None, public: bool = False) -> int:
    """Lädt alle Clips mit Status 'approved' hoch (z. B. nach manueller Freigabe)."""
    cfg = load_config()
    conn = db.init_db()
    count = 0
    for clip in db.list_clips(conn, status="approved", creator_id=creator_id):
        creator = cfg.get(clip.creator_id)
        if not creator:
            continue
        token = creator.tiktok_access_token()
        if not token:
            _log(f"Kein TikTok-Token für {creator.id} – #{clip.id} übersprungen.")
            continue
        if public:
            creator.posting["privacy_level"] = "PUBLIC_TO_EVERYONE"
        _upload(conn, creator, clip, token)
        count += 1
    return count
