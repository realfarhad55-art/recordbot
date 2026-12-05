#!/usr/bin/env python3
"""RECORDBOT: pre-compute channel records (text + video) so Check Record answers in ~3s.

Problem (user, 2026-12-01): checking a channel's record takes ~20s.
Root cause (proven from code): send_record() renders the record video
ON-DEMAND inside the main bot (history_video: 75 PIL frames + ffmpeg,
up to 60s timeout), while the main bot's event loop is at ~82% CPU.
The text itself is fast; the VIDEO RENDER is the bottleneck.

Fix (this service, same split pattern as videobot/dipbot/xalertbot/monbot):
recordbot runs the REAL wizu record code (core.py + leaderboard.py, the
same files the main bot execs) in its own process, and pre-builds every
channel's record - text pages + video - into OUT_DIR. The main bot's
Check Record handler then only READS those files and sends them
(~1-3s), instead of computing + rendering (20s). If the cache is missing
or stale, the main bot falls back to the current on-demand path.

Why exec the real pieces instead of copying the logic: the record is the
bot's core product and its X values come from a delicate enrichment
(get_call_history: sent_milestones + pending_media_alerts + peak-ratio
caps + phantom guards). Copying that logic would drift and show wrong X.
Exec'ing the same files guarantees a byte-identical record.

Layout (OUT_DIR):
    <channel_lower>/<view>/cap.html        video caption (header+stats+first rows)
    <channel_lower>/<view>/page_1.html ... remaining text pages
    <channel_lower>/<view>/video.mp4       record video (when one was rendered)
    <channel_lower>/<view>/meta.json       {channel, kind, days, built_at, ...}
    status.json                            last cycle summary
Views: overview, period_7, period_15, period_30, period_60, top.

Loop: every REFRESH_SECONDS, re-exec the pieces (fresh code + fresh data),
rebuild every channel whose fingerprint changed (text is cheap, video is
rendered only for changed channels, one at a time). A failed exec or a
failed render never deletes good cached output.

Deploy: /opt/recordbot/, runs with /opt/bot/venv/bin/python (same venv as
the main bot, so python-telegram-bot + bs4 + PIL + numpy are available).
Pieces (core.py, leaderboard.py, history_video.py, champion_video.py,
points_banner.py + Poppins fonts) live in PIECES_DIR and are loaded from
there - keep them in sync with the live bot files.
"""
import asyncio
import gc
import hashlib
import json
import logging
import os
import shutil
import sys
import time
from datetime import datetime

MARKER = "RECORDBOT_PERM_DEC04"
# PERM_DEC04: never-delete video. A failed render keeps the old video.mp4
# and marks video_failed so the next cycle retries only the video.
# Videos are budgeted per cycle (overview first) so a cycle cannot
# monopolise the CPU for 60 min.
MAX_VIDEOS_PER_CYCLE = int(os.environ.get(
    "RECORDBOT_MAX_VIDEOS_PER_CYCLE", "12"))

DATA_DIR = os.environ.get("RECORDBOT_DATA_DIR", "/opt/bot/data")
PIECES_DIR = os.environ.get(
    "RECORDBOT_PIECES_DIR",
    os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.environ.get("RECORDBOT_OUT_DIR", "/opt/recordbot/out")
REFRESH_SECONDS = int(os.environ.get("RECORDBOT_REFRESH_SECONDS", "30"))

# DEC05 memory fix: the process leaks (~40MB/min — exec'd pieces + PIL video
# frames are never fully freed). Instead of growing to 10GB+, exit cleanly
# after a cycle once RSS passes the cap; systemd Restart=always brings it
# back in 10s and the on-disk cache keeps serving records meanwhile.
RECORDBOT_MAX_RSS_MB = int(os.environ.get("RECORDBOT_MAX_RSS_MB", "2048"))


def _self_rss_mb():
    try:
        with open("/proc/self/status") as _f:
            for _line in _f:
                if _line.startswith("VmRSS:"):
                    return int(_line.split()[1]) / 1024
    except Exception:
        pass
    return 0.0
HEARTBEAT_FILE = os.environ.get(
    "RECORDBOT_HEARTBEAT", "/opt/recordbot/heartbeat.json")

VIEWS = [("overview", 0), ("period", 7), ("period", 15), ("period", 30),
         ("period", 60), ("top", 0)]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("recordbot")


def _view_dir(channel, kind, days):
    name = kind if kind != "period" else "period_%d" % days
    return os.path.join(OUT_DIR, channel.lower(), name)


def _shim_call_peak_ratio(call):
    """Verbatim copy of x_alert.call_peak_ratio (x_alert.py:3363).
    leaderboard.get_call_history needs it, but recordbot does not exec the
    whole x_alert.py (heavy). Pure function, no dependencies."""
    try:
        pr = float(call.get("peak_ratio", 0) or 0)
    except (TypeError, ValueError):
        pr = 0.0
    try:
        lr = float(call.get("last_ratio", 0) or 0)
    except (TypeError, ValueError):
        lr = 0.0
    return max(pr, lr)


def _shim_complete_history_call(call, highest_x, current_x, current_mc):
    """Verbatim copy of x_alert._complete_history_call (x_alert.py:3622).
    Same reason as above - pure function, no dependencies."""
    try:
        entry_mc = float(call.get("entry_mc", 0) or 0)
    except (TypeError, ValueError):
        entry_mc = 0.0
    return bool(
        call.get("ca") and call.get("msg_id") is not None and call.get("symbol")
        and call.get("chain") and entry_mc > 0 and current_mc > 0
        and call.get("entry_fmt") not in ("", "N/A")
        and not call.get("dex_pending")
    )


def load_pieces():
    """Exec the real wizu pieces (core.py + leaderboard.py) into one shared
    namespace, exactly like the main bot's bot.py does with _PIECES.
    DATA_DIR is set before exec so the pieces read the live data files."""
    os.environ["DATA_DIR"] = DATA_DIR
    if PIECES_DIR not in sys.path:
        sys.path.insert(0, PIECES_DIR)
    ns = {"__name__": "recordbot_pieces"}
    for name in ("core.py", "leaderboard.py"):
        path = os.path.join(PIECES_DIR, name)
        with open(path, encoding="utf-8") as f:
            src = f.read()
        exec(compile(src, path, "exec"), ns)
        log.info("pieces: loaded %s", name)
    # Shims for names leaderboard.py needs from x_alert.py (not exec'd here).
    ns.setdefault("call_peak_ratio", _shim_call_peak_ratio)
    ns.setdefault("_complete_history_call", _shim_complete_history_call)
    # New-chain overlay (user, Nov 30): the pieces may predate the HYPE /
    # MONAD / ELYSIUM patches. Force the verified IDs in, so the record
    # never shows a wrong chain emoji for the new chains.
    try:
        _hist = ns.get("HISTORY_CHAIN_EMOJIS")
        if isinstance(_hist, dict):
            _hist.setdefault("HYPERLIQUID", 5796309870646926889)  # HYPE record
            _hist.setdefault("MONAD", 5796364322242307290)        # MONAD record
            _hist.setdefault("ELYSIUM", 5794016959406285194)      # ELYSIUM record
        _dex = ns.get("CHAIN_TO_DEXPATH")
        if isinstance(_dex, dict):
            _dex.setdefault("HYPERLIQUID", "hyperliquid")
            _dex.setdefault("MONAD", "monad")
            _dex.setdefault("ELYSIUM", "elysium")
    except Exception as e:
        log.warning("new-chain overlay failed: %s", e)
    return ns


def _fingerprint(ns, channel, calls):
    """Hash of everything that affects this channel's record output."""
    try:
        pts = ns["get_channel_points"](channel)
    except Exception:
        pts = 0
    parts = [str(pts)]
    for c in sorted(calls, key=lambda x: str(x.get("ca", ""))):
        parts.append("|".join(str(c.get(k, "")) for k in (
            "ca", "symbol", "chain", "entry_mc", "peak_mc", "current_x",
            "highest_x", "entry_fmt", "highest_mc_fmt", "msg_id",
            "tracked_since", "post_deleted", "kol_tg_link")))
    return hashlib.md5("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


async def _render_view_video(ns, channel, calls, kind, days):
    """Render one view's video. Returns (video_path_or_None, seconds, failed).
    Never deletes anything. Caller decides what to do with the result."""
    use = calls if kind == "top" else ns["apply_record_retention"](calls)
    vcalls = ([c for c in use
               if ns["_call_peak_x"](c) >= ns["RECORD_TOP_MIN_X"]]
              if kind == "top" else use)
    # PERM_DEC04: record_video_data() returns None when there is
    # legitimately nothing to show (e.g. no calls in the last N days
    # for a period view). That is NOT a render failure — text-only is
    # correct, and it must not be counted as failed or retried.
    if ns["record_video_data"](channel, vcalls, kind, days) is None:
        return None, 0.0, False
    t0 = time.time()
    try:
        video_path = await ns["_make_record_video"](
            channel, vcalls, kind, days)
    except Exception as e:
        log.warning("record video @%s (%s) failed: %s", channel, kind, e)
        return None, time.time() - t0, True
    if not video_path or not os.path.exists(video_path):
        log.warning("record video @%s (%s) failed: no output file",
                    channel, kind)
        return None, time.time() - t0, True
    return video_path, time.time() - t0, False


def _install_video(vdir, video_path):
    """Atomically replace video.mp4 with a freshly rendered video.
    On any error the old video.mp4 is left untouched."""
    tmp = os.path.join(vdir, "video.mp4.tmp.%d" % os.getpid())
    try:
        shutil.copyfile(video_path, tmp)
        os.replace(tmp, os.path.join(vdir, "video.mp4"))
        return True
    except Exception as e:
        log.warning("install video failed: %s", e)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False
    finally:
        try:
            os.remove(video_path)
        except Exception:
            pass


async def build_view(ns, channel, calls, kind, days, render_video=True):
    """Mirror send_record()'s logic, but write files instead of sending.
    Returns (meta_dict, video_render_seconds).
    PERM_DEC04: a failed render NEVER deletes the old video.mp4.
    has_video is kept from the old meta on failure, and video_failed=True
    is recorded so the next cycle retries only the video."""
    vdir = _view_dir(channel, kind, days)
    old_meta = _read_meta(channel, kind, days) or {}
    old_has_video = bool(old_meta.get("has_video")) and os.path.exists(
        os.path.join(vdir, "video.mp4"))
    use = calls if kind == "top" else ns["apply_record_retention"](calls)
    head, title, rows = ns["_record_parts"](channel, use, kind, days)
    if kind == "overview" and rows:
        n = ns["RECORD_OVERVIEW_CALLS"]
        while n > 1 and ns["_rlen"](head + title + "".join(rows)) > ns["CAPTION_MAX"]:
            n -= 1
            head, title, rows = ns["_record_parts"](
                channel, use, kind, days, overview_limit=n)
    cap, rest = ns["_split_caption"](head + title, rows)
    rest_pages = ns["_paginate"]("", rest) if rest else []
    video_path = None
    video_seconds = 0.0
    video_failed = False
    if rows and render_video:
        video_path, video_seconds, video_failed = await _render_view_video(
            ns, channel, calls, kind, days)
    elif rows and not render_video:
        # Video deferred by budget (overview-first / lazy period-top):
        # keep old video, mark failed so the next cycle retries it.
        video_failed = True
    if video_path:
        if _install_video(vdir, video_path):
            has_video = True
            video_failed = False
        else:
            has_video = old_has_video
            video_failed = True
        pages = rest_pages
    else:
        # No new video: serve the old one if it exists, else text only.
        # NEVER delete the old video.mp4 here.
        pages = rest_pages if old_has_video else (
            ns["_paginate"](head + title, rows) or [head])
        has_video = old_has_video
    os.makedirs(vdir, exist_ok=True)
    _write(os.path.join(vdir, "cap.html"), cap)
    for i, p in enumerate(pages, 1):
        _write(os.path.join(vdir, "page_%d.html" % i), p)
    # drop stale extra pages from a previous longer record
    i = len(pages) + 1
    while os.path.exists(os.path.join(vdir, "page_%d.html" % i)):
        os.remove(os.path.join(vdir, "page_%d.html" % i))
        i += 1
    meta = {
        "channel": channel, "kind": kind, "days": days,
        "built_at": datetime.utcnow().isoformat() + "Z",
        "calls_total": len(calls), "calls_shown": len(rows),
        "pages": len(pages), "has_video": has_video,
        "video_failed": bool(video_failed and rows),
        "video_seconds": round(video_seconds, 1),
    }
    # Preserve fingerprint if present (cycle() stamps it separately).
    if old_meta.get("fingerprint"):
        meta["fingerprint"] = old_meta["fingerprint"]
    _write(os.path.join(vdir, "meta.json"), json.dumps(meta, indent=2))
    return meta, video_seconds


async def _retry_failed_videos(ns, channel, calls):
    """Retry only the views whose video failed / is missing.
    Returns (videos_rendered, videos_failed)."""
    rendered = 0
    failed = 0
    for kind, days in VIEWS:
        meta = _read_meta(channel, kind, days) or {}
        if meta.get("video_failed") or not meta.get("has_video"):
            try:
                vpath, vs, vfailed = await _render_view_video(
                    ns, channel, calls, kind, days)
                if vpath and _install_video(_view_dir(channel, kind, days), vpath):
                    meta["has_video"] = True
                    meta["video_failed"] = False
                    meta["built_at"] = datetime.utcnow().isoformat() + "Z"
                    meta["video_seconds"] = round(vs, 1)
                    _write(os.path.join(_view_dir(channel, kind, days), "meta.json"),
                           json.dumps(meta, indent=2))
                    rendered += 1
                elif not vfailed:
                    # PERM_DEC04: no video to show for this view (empty
                    # period) — not a failure, do not count or retry.
                    meta["video_failed"] = False
                    _write(os.path.join(_view_dir(channel, kind, days), "meta.json"),
                           json.dumps(meta, indent=2))
                else:
                    meta["video_failed"] = True
                    _write(os.path.join(_view_dir(channel, kind, days), "meta.json"),
                           json.dumps(meta, indent=2))
                    failed += 1
            except Exception as e:
                log.warning("retry video @%s %s/%s failed: %s", channel, kind, days, e)
                failed += 1
    return rendered, failed


async def build_channel(ns, channel, calls, views=None, budget=None):
    """Build the given views for one channel.
    Returns (views_built, video_seconds, videos_rendered, videos_failed).
    budget is a mutable [remaining_videos] list; when exhausted, video
    rendering is deferred (old video kept, video_failed set)."""
    total_video = 0.0
    rendered = 0
    failed = 0
    for kind, days in (views or VIEWS):
        try:
            render_video = True
            if budget is not None and budget[0] <= 0:
                render_video = False
            meta, vs = await build_view(
                ns, channel, calls, kind, days, render_video=render_video)
            total_video += vs
            if meta.get("video_failed"):
                failed += 1
            elif vs > 0:
                rendered += 1
                if budget is not None:
                    budget[0] -= 1
        except Exception as e:
            log.warning("record view @%s %s/%s failed: %s", channel, kind, days, e)
            failed += 1
    gc.collect()
    return len(views or VIEWS), total_video, rendered, failed


def _touch_channel(channel):
    """Refresh built_at on all views' meta.json for an UNCHANGED channel.
    The data is identical (fingerprint match), so no rebuild is needed, but
    the timestamp must stay fresh or the main bot's MAX_AGE check treats a
    good cache as stale and falls back to slow on-demand. Only touches when
    older than 5 min, so a healthy cycle does not rewrite every file.
    (RECORDBOT_TOUCH_DEC01: the 10-min MAX_AGE made a 15-min-old acid_call
    cache look stale even though its data was still correct.)"""
    now = datetime.utcnow().isoformat() + "Z"
    for kind, days in VIEWS:
        mp = os.path.join(_view_dir(channel, kind, days), "meta.json")
        try:
            with open(mp, encoding="utf-8") as f:
                m = json.load(f)
            built = datetime.fromisoformat(
                str(m.get("built_at", "")).replace("Z", ""))
            if (datetime.utcnow() - built).total_seconds() < 300:
                continue
            m["built_at"] = now
            _write(mp, json.dumps(m, indent=2))
        except Exception:
            pass


def _read_meta(channel, kind, days):
    try:
        with open(os.path.join(_view_dir(channel, kind, days), "meta.json"),
                  encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


async def cycle():
    """One rebuild cycle. Returns a status dict."""
    t0 = time.time()
    try:
        ns = load_pieces()
    except Exception as e:
        log.error("pieces load failed (keeping old cache): %s: %s",
                  type(e).__name__, e)
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
                "seconds": round(time.time() - t0, 1)}
    try:
        tracked = ns["tracked_calls"]
    except Exception as e:
        log.error("no tracked_calls in pieces: %s", e)
        return {"ok": False, "error": "no tracked_calls",
                "seconds": round(time.time() - t0, 1)}
    channels = sorted({str(c.get("channel", "")).lstrip("@").lower()
                       for c in tracked.values() if c.get("channel")})
    rebuilt = 0
    videos = 0
    videos_failed = 0
    video_seconds = 0.0
    # Collect changed channels first, so overview (the view users
    # actually open) is built for ALL of them before period/top videos
    # consume the per-cycle video budget.
    changed = []
    for channel in channels:
        try:
            calls = ns["get_call_history"](channel)
        except Exception as e:
            log.warning("get_call_history @%s failed: %s", channel, e)
            continue
        try:
            fp = _fingerprint(ns, channel, calls)
        except Exception as e:
            log.warning("fingerprint @%s failed: %s", channel, e)
            fp = None
        old = _read_meta(channel, "overview", 0)
        if fp and old and old.get("fingerprint") == fp:
            # Unchanged text, but a video may have failed earlier:
            # retry only the video instead of treating it as done.
            needs_video = False
            for kind, days in VIEWS:
                m = _read_meta(channel, kind, days) or {}
                if m.get("video_failed") or not m.get("has_video"):
                    needs_video = True
                    break
            if needs_video:
                try:
                    r, f = await _retry_failed_videos(ns, channel, calls)
                    videos += r
                    videos_failed += f
                    log.info("record video retry @%s rendered=%d failed=%d",
                             channel, r, f)
                except Exception as e:
                    log.warning("video retry @%s failed: %s", channel, e)
            else:
                _touch_channel(channel)  # unchanged - keep cache fresh
            continue
        changed.append((channel, calls, fp))
    # WATCH_DEC04: rotate the changed list each cycle so the 12-video
    # budget is not always consumed by the same alphabetical head.
    # Without this, late-alphabet channels never get a fresh overview
    # video (69/94 stale, median 5.8h, worst 85h) because fingerprints
    # are never stamped while period/top videos stay deferred.
    if changed:
        try:
            _off = int(open(os.path.join(OUT_DIR, ".rotate_offset")).read().strip() or 0)
        except Exception:
            _off = 0
        _off %= len(changed)
        changed = changed[_off:] + changed[:_off]
        try:
            with open(os.path.join(OUT_DIR, ".rotate_offset"), "w") as _fh:
                _fh.write(str((_off + MAX_VIDEOS_PER_CYCLE) % len(changed)))
        except Exception:
            pass
    budget = [MAX_VIDEOS_PER_CYCLE]
    for channel, calls, fp in changed:
        try:
            # Pass 1: overview first (with video, budget permitting).
            _n, vs, r, f = await build_channel(
                ns, channel, calls, views=[("overview", 0)], budget=budget)
            video_seconds += vs
            videos += r
            videos_failed += f
            # Pass 2: period/top views (text always, video only while
            # budget remains; deferred views keep old video + video_failed).
            _n, vs, r, f = await build_channel(
                ns, channel, calls,
                views=[v for v in VIEWS if v != ("overview", 0)],
                budget=budget)
            video_seconds += vs
            videos += r
            videos_failed += f
            # Stamp fingerprint ONLY if no view video failed; otherwise
            # the next cycle retries the video (see fingerprint-match
            # path above). Text is still rebuilt and served meanwhile.
            any_failed = False
            for kind, days in VIEWS:
                m = _read_meta(channel, kind, days) or {}
                if m.get("video_failed"):
                    any_failed = True
                    break
            if not any_failed:
                for kind, days in VIEWS:
                    mp = os.path.join(_view_dir(channel, kind, days), "meta.json")
                    try:
                        with open(mp, encoding="utf-8") as fh:
                            m = json.load(fh)
                        m["fingerprint"] = fp
                        _write(mp, json.dumps(m, indent=2))
                    except Exception:
                        pass
            rebuilt += 1
            log.info("record rebuilt @%s (fp %s, video %.1fs, failed=%s)",
                     channel, fp, video_seconds, any_failed)
        except Exception as e:
            log.warning("build @%s failed: %s", channel, e)
        gc.collect()
    # Channels whose overview video is still missing (after this cycle).
    channels_missing_video = 0
    for channel in channels:
        m = _read_meta(channel, "overview", 0) or {}
        if not m.get("has_video"):
            channels_missing_video += 1
    status = {"ok": True, "ts": datetime.utcnow().isoformat() + "Z",
              "channels": len(channels), "rebuilt": rebuilt,
              "videos_rendered": videos,
              "videos_failed": videos_failed,
              "channels_missing_video": channels_missing_video,
              "video_seconds": round(video_seconds, 1),
              "seconds": round(time.time() - t0, 1)}
    _write(os.path.join(OUT_DIR, "status.json"), json.dumps(status, indent=2))
    try:
        _write(HEARTBEAT_FILE, json.dumps(
            {"ts": time.time(), "status": "ok"}, indent=2))
    except Exception:
        pass
    log.info("cycle done: %s", status)
    return status


async def main_loop():
    log.info("recordbot started. data=%s pieces=%s out=%s",
             DATA_DIR, PIECES_DIR, OUT_DIR)
    os.makedirs(OUT_DIR, exist_ok=True)
    while True:
        try:
            await cycle()
        except Exception as e:
            log.error("cycle error: %s: %s", type(e).__name__, e)
        # DEC05: exit cleanly once RSS passes the cap so systemd restarts
        # us fresh (cache keeps serving during the ~10s restart).
        _rss = _self_rss_mb()
        if _rss >= RECORDBOT_MAX_RSS_MB:
            log.info("recordbot RSS %.0fMB >= cap %dMB — exiting for fresh restart",
                     _rss, RECORDBOT_MAX_RSS_MB)
            return
        await asyncio.sleep(REFRESH_SECONDS)


def main():
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
