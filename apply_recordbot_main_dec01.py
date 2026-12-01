#!/usr/bin/env python3
"""RECORDBOT_MAIN_DEC01: Check Record served from recordbot's pre-built cache.

Problem (user, 2026-12-01): channel record takes ~20s (on-demand video
render inside the main bot + blocked event loop). Recordbot (separate
service) pre-builds every channel's record - text pages + video - into
/opt/recordbot/out/<channel>/<view>/.

Fix (this patch, main bot only - leaderboard.py):
E1: add RECORDBOT_OUT_DIR / RECORDBOT_MAX_AGE + _recordbot_serve() before
    send_record(). It reads cap.html + page_N.html + video.mp4 + meta.json
    and sends them EXACTLY like send_record does (video + caption first,
    buttons only on the last message). Returns True when served.
E2: send_record() tries the cache first and returns early on a hit.
    On ANY cache miss / stale cache / send error it falls through to the
    existing on-demand path untouched (slow but correct). The video is
    only trusted when meta.json says has_video AND video.mp4 exists; a
    missing video falls back to text (caption prepended so nothing is lost).
Freshness: cache older than RECORDBOT_MAX_AGE (600s) is treated as a miss
(recordbot rebuilds within ~30s of a data change, so a 10-min-old cache
means recordbot is down).

Idempotent: marker RECORDBOT_MAIN_DEC01. GitHub code, repo wizu.
"""
import sys

MARKER = "RECORDBOT_MAIN_DEC01"

OLD1 = """async def send_record(msg, channel, calls, kind="overview", days=0, wait_msg=None):
    kb = record_keyboard(channel)"""
NEW1 = """# RECORDBOT_MAIN_DEC01: recordbot pre-builds every channel's record into
# /opt/recordbot/out/<channel>/<view>/ (cap.html + page_N.html + video.mp4
# + meta.json). Serve it when fresh; fall back to on-demand on any miss.
RECORDBOT_OUT_DIR = os.environ.get("RECORDBOT_OUT_DIR", "/opt/recordbot/out")
RECORDBOT_MAX_AGE = 600  # seconds - older cache means recordbot is down


async def _recordbot_serve(msg, channel, kind, days, wait_msg):
    \"\"\"Send a pre-built record from recordbot's cache. True when served.\"\"\"
    try:
        name = kind if kind != "period" else "period_%d" % days
        vdir = os.path.join(RECORDBOT_OUT_DIR, channel.lower(), name)
        with open(os.path.join(vdir, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
        built = datetime.fromisoformat(str(meta["built_at"]).replace("Z", ""))
        if (datetime.utcnow() - built).total_seconds() > RECORDBOT_MAX_AGE:
            return False
        with open(os.path.join(vdir, "cap.html"), encoding="utf-8") as f:
            cap = f.read()
        pages = []
        i = 1
        while True:
            p = os.path.join(vdir, "page_%d.html" % i)
            if not os.path.exists(p):
                break
            with open(p, encoding="utf-8") as f:
                pages.append(f.read())
            i += 1
        kb = record_keyboard(channel)
        video_path = os.path.join(vdir, "video.mp4")
        video_sent = False
        if meta.get("has_video") and os.path.exists(video_path):
            await _wait_clear(wait_msg)
            try:
                with open(video_path, "rb") as f:
                    await msg.reply_video(f, caption=cap, parse_mode="HTML",
                                          reply_markup=(kb if not pages else None),
                                          width=1536, height=592, duration=3, supports_streaming=True)
                video_sent = True
            except Exception as e:
                logger.warning(f"recordbot video send @{channel} failed, text fallback: {e}")
        await _wait_clear(wait_msg)
        if video_sent:
            send_pages = pages
        elif meta.get("has_video"):
            send_pages = [cap] + pages  # video expected but failed - keep the caption
        else:
            send_pages = pages
        for i, p in enumerate(send_pages):
            await msg.reply_text(p, parse_mode="HTML",
                                 reply_markup=(kb if i == len(send_pages) - 1 else None),
                                 disable_web_page_preview=True)
        return True
    except Exception as e:
        logger.warning(f"recordbot cache miss @{channel} ({kind}): {e}")
        return False


async def send_record(msg, channel, calls, kind="overview", days=0, wait_msg=None):
    if await _recordbot_serve(msg, channel, kind, days, wait_msg):
        return
    kb = record_keyboard(channel)"""

EDITS = [(OLD1, NEW1, "E1")]


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "leaderboard.py"
    with open(path, encoding="utf-8") as f:
        src = f.read()
    if MARKER in src:
        print(f"{MARKER} already applied - nothing to do.")
        return 0
    with open(path + ".bak_" + MARKER, "w", encoding="utf-8") as f:
        f.write(src)
    print(f"Backup: {path}.bak_{MARKER}")
    n = 0
    for old, new, tag in EDITS:
        if src.count(old) != 1:
            print(f"{tag} FAILED: anchor count {src.count(old)} (want 1)")
            return 1
        src = src.replace(old, new)
        print(f"{tag} OK")
        n += 1
    with open(path, "w", encoding="utf-8") as f:
        f.write(src)
    print(f"DONE {MARKER}: {n} edit(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
