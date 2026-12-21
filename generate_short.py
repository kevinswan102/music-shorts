#!/usr/bin/env python3
"""
generate_short.py — Main entry point for music-shorts pipeline.

1. Scan source channel for tracks
2. Pick next unprocessed track
3. Download audio, analyze beats, find multiple best sections
4. For each section: fetch footage, render beat-synced video, upload
5. Update archive.txt
"""

import os
import sys
import logging
import gc
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
import requests

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("generate_short")

from music_source import list_channel_videos, pick_next_track, download_audio, save_to_archive
from beat_analyzer import SilentAudioError, analyze_track, extract_audio_segment, get_beat_intervals
from footage_fetcher import fetch_footage
from video_renderer import render_short
import overlay_content


import re

ARTIST_NAME = os.getenv("ARTIST_NAME", "Unknown Artist")
NUM_SHORTS = int(os.getenv("NUM_SHORTS", "2"))

# Publishing slots in UTC hours — 10am / 1pm / 6pm / 9pm ET
# 21:00 and 01:00 UTC = 4pm and 8pm ET, when the audience is scrolling.
_PUBLISH_SLOTS_UTC = [21, 1, 17, 14]


def _post_business_metric(payload: dict) -> None:
    """Optionally log upload records to the shared business dashboard."""
    url = os.getenv("BUSINESS_METRICS_URL", "").strip()
    token = os.getenv("BUSINESS_METRICS_TOKEN", "").strip()
    if not url:
        return
    headers = {}
    if token:
        headers["Authorization"] = token
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=12)
        if resp.status_code >= 400:
            logger.warning("Business metric post failed: %s %s", resp.status_code, resp.text[:160])
    except Exception as exc:
        logger.warning("Business metric post skipped: %s", exc)


def _get_publish_schedule(n: int) -> list:
    """Return n UTC ISO8601 publish times spread across today's schedule.
    Slots in _PUBLISH_SLOTS_UTC order (first two: 4pm and 8pm ET).
    Any slot already in the past is bumped to tomorrow at the same hour.
    Returns empty list if SCHEDULE_UPLOADS env var is not 'true'.
    """
    if os.getenv("SCHEDULE_UPLOADS", "true").lower() != "true":
        return []
    now = datetime.now(timezone.utc)
    times = []
    for h in _PUBLISH_SLOTS_UTC[:n]:
        # Slot 01 is after midnight UTC — always the next calendar day
        offset_days = 1 if h < 6 else 0
        candidate = now.replace(hour=h, minute=0, second=0, microsecond=0) + timedelta(days=offset_days)
        if candidate <= now:
            candidate += timedelta(days=1)
        times.append(candidate.strftime("%Y-%m-%dT%H:%M:%SZ"))
    return times


def clean_song_title(raw_title: str) -> str:
    """
    Strip artist prefix, suffixes like '(Official Visualizer)', and common clutter.
    'Star Drift - Star Gazing (Synthwave Visualizer)' → 'Star Gazing'
    '[FREE] Mac Miller x Jaden Type Beat | "Summer Love"' → 'Summer Love'
    """
    title = raw_title.strip()
    # Strip "Artist - " prefix (anything before first " - ")
    if " - " in title:
        title = title.split(" - ", 1)[1].strip()
    # Strip parenthetical suffixes like (Official Visualizer), (Slowed), (Sped Up)
    title = re.sub(r'\s*\((?:Official\s+)?(?:Visualizer|Audio|Video|Lyric(?:s)?|Music\s+Video)(?:\s+\w+)?\)\s*$', '', title, flags=re.IGNORECASE)
    # Strip [FREE], [FREE FOR PROFIT], [FREE DOWNLOAD] prefixes
    title = re.sub(r'^\[(?:FREE(?:\s+(?:FOR\s+PROFIT|DOWNLOAD))?)\]\s*', '', title, flags=re.IGNORECASE)
    # Strip "No Copyright Song:" type prefixes
    title = re.sub(r'^(?:No\s+Copyright\s+Song:\s*)', '', title, flags=re.IGNORECASE)
    # Strip "Type Beat" suffixes and everything before the pipe/dash
    if " Type Beat" in title:
        # "[FREE] Future Type Beat - Royal Payne" → "Royal Payne"
        for sep in [' - ', ' | ']:
            if sep in title:
                title = title.split(sep)[-1].strip()
                break
        title = re.sub(r'\s*Type\s+Beat.*$', '', title, flags=re.IGNORECASE)
    # Strip surrounding quotes
    title = title.strip('"\'')
    return title.strip() or raw_title.strip()


def generate_description(track_name: str, genre: str) -> str:
    """Generate a short personal-sounding blurb about the track."""
    try:
        from llm_client import get_llm_client, llm_available
        if not llm_available():
            return ""

        client, model = get_llm_client()
        resp = client.chat.completions.create(
            model=model,
            messages=[{
                "role": "user",
                "content": (
                    f"Write 1-2 SHORT sentences as if you're the artist casually telling "
                    f"people about your track \"{track_name}\". Sound natural and human, "
                    f"like a real person typing a quick note — NOT like AI or marketing copy. "
                    f"No hashtags, no emojis, no \"subscribe\", no exclamation marks. "
                    f"Keep it chill and genuine. Examples of the tone:\n"
                    f"- \"made this one late at night, just vibes\"\n"
                    f"- \"been sitting on this beat for a minute, felt right to drop it\"\n"
                    f"- \"made this while testing out a darker sound\"\n"
                    f"Reply with ONLY the 1-2 sentences, nothing else."
                ),
            }],
            max_tokens=80,
            temperature=0.9,
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        logger.warning(f"LLM description generation failed: {e}")
        return ""


_BLOCKED = {
    "fuck", "shit", "ass", "damn", "hell", "dick", "bitch",
    "sex", "porn", "kill", "die", "dead", "nsfw", "rape", "suicide",
    "murder", "drug", "heroin", "cocaine", "meth",
}

# Must match the renderer's wrap width (22 chars) so line count is accurate
_OVERLAY_MAX_CHARS = 22
_OVERLAY_MAX_LINES = int(os.getenv("OVERLAY_MAX_LINES", "5"))


def generate_overlay_text(track_name: str = "", genre: str = "",
                          bpm: float = 0, energy: str = "",
                          brightness: str = "", texture: str = "",
                          short_num: int = 1,
                          max_lines: int = None) -> list:
    """
    Generate varied overlay text for the video.
    Keep Shorts focused on useful/interesting text instead of direct song promo.
    The song CTA lives in the bottom label rendered by video_renderer.py.
    """
    max_lines = max_lines or _OVERLAY_MAX_LINES
    mode = _pick_overlay_mode(short_num=short_num)
    if mode == "none":
        return []
    if mode == "beatstore":
        return _beat_store_overlay(max_lines=max_lines)
    if mode == "vibe":
        return _vibe_overlay(track_name=track_name, short_num=short_num)
    if mode == "protip":
        lines = _pro_tip_overlay(max_lines=max_lines)
        if lines:
            return lines
    if mode == "fact":
        lines = _fact_overlay(max_lines=max_lines)
        if lines:
            return lines
    if mode == "reddit":
        reddit_lines = _random_reddit_overlay(max_lines=max_lines)
        if reddit_lines:
            return reddit_lines
    return _fallback_facts(max_lines=max_lines)


def generate_multiple_overlay_texts(n: int) -> list:
    """
    Generate n distinct overlay text blocks for long-form content (livestream).
    Each block is useful/interesting text; direct song promo stays in the
    persistent bottom label.
    """
    import random
    texts = []
    seen: set = set()
    attempts = 0
    while len(texts) < n and attempts < n * 3:
        attempts += 1
        lines = generate_overlay_text(short_num=attempts)
        key = " ".join(lines)
        if key not in seen:
            seen.add(key)
            texts.append(lines)
    # Pad with fallbacks if needed
    while len(texts) < n:
        texts.append(_fallback_facts())
    return texts


def _pick_overlay_mode(short_num: int = 1) -> str:
    """Rotate formats so a 4x/day channel does not feel templated."""
    import random

    env_modes = os.getenv("OVERLAY_MODE_ROTATION", "").strip()
    if env_modes:
        modes = [m.strip().lower() for m in env_modes.split(",") if m.strip()]
    else:
        # "reddit" is back in the rotation as of 2026-07-28. It was dropped
        # when live Reddit fetches started returning nothing; it now serves
        # from the local overlay pool (overlay_content.py) and never needs
        # the network, so it is a real fifth format again.
        # 2026-11-22: the best Shorts (1.2-1.5k views) were bright footage
        # with fast cuts and almost no text; typical ones (~34) carried an
        # off-topic fact that also slowed the cuts. "vibe" is a short,
        # music-related prompt that keeps fast cuts. The on-screen beat-store
        # ad is out of the daily rotation (the weekly promo Short remains).
        modes = ["vibe", "none", "vibe", "reddit", "none"]

    day_offset = datetime.now(timezone.utc).timetuple().tm_yday
    idx = (day_offset + max(0, short_num - 1)) % len(modes)
    mode = modes[idx]
    if mode == "random":
        mode = random.choice(["protip", "reddit", "fact"])
    aliases = {
        "lpt": "protip",
        "tips": "protip",
        "tip": "protip",
        "facts": "fact",
        "interesting": "reddit",
        "clean": "none",
        "visual": "none",
        "notext": "none",
    }
    mode = aliases.get(mode, mode)
    return mode if mode in {"vibe", "protip", "reddit", "fact", "none", "beatstore"} else "vibe"


# Short, playful, music-related prompts. One or two lines so the cuts stay
# fast. Comment prompts ("rate it", "which part") drive engagement.
_VIBE_PROMPTS = [
    # Mood/scene prompts only: nothing that asks viewers to comment or
    # answer a question (owner: invites trolling).
    ["POV: 2am drive", "and this comes on"],
    ["turn your volume up"],
    ["wait for it..."],
    ["save this for", "your next road trip"],
    ["POV: main character", "walking to class"],
    ["POV: the bass", "hits at 3am"],
    ["headphones on", "for this one"],
    ["POV: you're in the", "movie montage now"],
    ["POV: you finally", "finished your homework"],
    ["loop it. trust me."],
    ["POV: windows down", "on the highway"],
    ["late-night", "study session"],
    ["POV: city lights", "after midnight"],
    ["this one is", "for the gym"],
    ["POV: last day", "of summer"],
    ["sunset playlist", "starts here"],
]


def _vibe_overlay(track_name: str = "", short_num: int = 1) -> list:
    """Pick a prompt that changes daily and differs between the day's Shorts."""
    day = datetime.now(timezone.utc).timetuple().tm_yday
    return list(_VIBE_PROMPTS[(day * 3 + short_num * 7) % len(_VIBE_PROMPTS)])


def _overlay_max_lines_for_duration(duration: float) -> int:
    """Keep the renderer ready for five readable lines on normal Shorts."""
    return _OVERLAY_MAX_LINES


def _with_label(label: str, lines: list, max_lines: int = _OVERLAY_MAX_LINES) -> list:
    if not lines:
        return []
    return _normalize_overlay_lines([label] + lines, max_lines=max_lines)


def _pro_tip_overlay(max_lines: int = _OVERLAY_MAX_LINES) -> list:
    # Pool first (2026-07-28): the live LifeProTips call returns nothing from
    # CI most days, and the six hardcoded tips it fell through to were showing
    # up repeatedly on a 4x/day channel.
    lines = _pool_overlay(topic="music", max_lines=max_lines)
    if lines:
        return lines
    return _fallback_pro_tips(max_lines=max_lines)


def _fact_overlay(max_lines: int = _OVERLAY_MAX_LINES) -> list:
    lines = _pool_overlay(topic="general", max_lines=max_lines)
    if lines:
        return lines
    return _fallback_facts(max_lines=max_lines)


def _pool_overlay(topic: str = "", max_lines: int = _OVERLAY_MAX_LINES) -> list:
    """
    Serve one line from the local overlay pool (2026-07-28).

    The pool is cache-only by design: no OAuth, no live call in the render
    path. Live sources may top it up out of band, but a render never depends
    on one answering.
    """
    try:
        entry = overlay_content.pick(topic=topic)
    except Exception as exc:
        logger.warning("Overlay pool unavailable: %s", exc)
        return []
    if not entry.get("text"):
        return []
    label = entry.get("label", "")
    if label:
        lines = _fit_overlay_text(entry["text"], max_lines=max(1, max_lines - 1))
        return _with_label(label, lines, max_lines=max_lines) if lines else []
    return _fit_overlay_text(entry["text"], max_lines=max_lines)


def _random_reddit_overlay(max_lines: int = _OVERLAY_MAX_LINES) -> list:
    """Mixed music/general line from the pool — the old Reddit format's slot."""
    return _pool_overlay(max_lines=max_lines) or _fallback_facts(max_lines=max_lines)


def refresh_overlay_pool() -> int:
    """
    Opportunistically top the pool up from public sources.

    Called out of band (see ``--refresh-overlays``), never from a render.
    Every source is best-effort: Reddit refuses unauthenticated traffic most
    days, and that must cost a run nothing.
    """
    added = 0
    for sub, prefix in overlay_content.MUSIC_SUBREDDITS:
        try:
            lines = _reddit_top_facts(sub, strip_prefix=prefix)
            if lines:
                added += overlay_content.add_lines(
                    [" ".join(lines)], topic="music", label="PRODUCER TIP")
        except Exception as exc:
            logger.debug("Overlay refresh %s failed: %s", sub, exc)

    general = [
        (_life_pro_tips, "PRO TIP"),
        (_til_reddit, "DID YOU KNOW?"),
        (_ysk, "PRO TIP"),
        (_interesting_facts, "DID YOU KNOW?"),
        (_useless_fact_api, "DID YOU KNOW?"),
        (_numbers_fact_api, "DID YOU KNOW?"),
    ]
    for source, label in general:
        try:
            lines = source()
            if lines:
                added += overlay_content.add_lines(
                    [" ".join(lines)], topic="general", label=label)
        except Exception as exc:
            logger.debug("Overlay refresh %s failed: %s", source.__name__, exc)

    logger.info("Overlay pool refresh added %d line(s)", added)
    return added


def _normalize_overlay_lines(lines: list, max_chars: int = _OVERLAY_MAX_CHARS,
                             max_lines: int = _OVERLAY_MAX_LINES) -> list:
    wrapped = []
    for line in lines:
        wrapped.extend(_split_text(str(line), max_chars=max_chars))
    return wrapped[:max_lines]


def _fit_overlay_text(text: str, max_chars: int = _OVERLAY_MAX_CHARS,
                      max_lines: int = _OVERLAY_MAX_LINES) -> list:
    """Return wrapped lines only when the complete text fits on screen."""
    lines = _split_text(text, max_chars=max_chars, max_lines=None)
    return lines if 0 < len(lines) <= max_lines else []


_last_reddit_fetch = 0.0

def _reddit_top_facts(subreddit: str, strip_prefix: str = "") -> list:
    """
    Shared helper: fetch top posts from a subreddit, return one as split lines.
    Tries JSON API first (browser UA), then RSS feed as fallback — both are
    public endpoints that don't need auth.
    strip_prefix: e.g. "LPT: " to remove from the start of post titles.
    """
    import requests, random, time
    global _last_reddit_fetch
    elapsed = time.time() - _last_reddit_fetch
    if elapsed < 2.0:
        time.sleep(2.0 - elapsed)
    _last_reddit_fetch = time.time()

    # Reddit blocks generic bot UAs. Use a browser-like UA to get through.
    _HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/html, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }

    posts = []

    # ── Try 1: JSON API ───────────────────────────────────────────────────────
    try:
        resp = requests.get(
            f"https://www.reddit.com/r/{subreddit}/top.json?t=week&limit=50",
            headers=_HEADERS,
            timeout=10,
        )
        if resp.status_code == 200:
            try:
                posts = resp.json().get("data", {}).get("children", [])
            except Exception:
                posts = []
        else:
            logger.debug(f"Reddit JSON {subreddit}: HTTP {resp.status_code}, trying RSS")
    except Exception as e:
        logger.debug(f"Reddit JSON {subreddit} request failed: {e}, trying RSS")

    # ── Try 2: RSS feed (much less restricted than JSON API) ──────────────────
    if not posts:
        try:
            import xml.etree.ElementTree as ET
            rss_resp = requests.get(
                f"https://www.reddit.com/r/{subreddit}/top/.rss?t=week&limit=50",
                headers={**_HEADERS, "Accept": "application/rss+xml, application/xml, */*"},
                timeout=10,
            )
            if rss_resp.status_code == 200:
                root = ET.fromstring(rss_resp.text)
                ns = {"atom": "http://www.w3.org/2005/Atom"}
                titles = []
                for entry in root.findall(".//atom:entry", ns):
                    title_el = entry.find("atom:title", ns)
                    if title_el is not None and title_el.text:
                        titles.append(title_el.text.strip())
                if titles:
                    # Convert to fake "post children" format so rest of code works
                    posts = [{"data": {"title": t, "over_18": False}} for t in titles]
                    logger.debug(f"Reddit RSS {subreddit}: got {len(posts)} posts")
        except Exception as e:
            logger.debug(f"Reddit RSS {subreddit} failed: {e}")

    if not posts:
        return []

    candidates = []
    for post in posts:
        d = post.get("data", {})
        title = d.get("title", "")
        if d.get("over_18"):
            continue
        # Strip common prefixes
        for pfx in ["TIL that ", "TIL ", strip_prefix]:
            if title.lower().startswith(pfx.lower()):
                title = title[len(pfx):]
                break
        # Clean up — take first sentence only (facts can be very long)
        for sep in [". ", "! ", "? "]:
            if sep in title:
                title = title.split(sep)[0] + sep.strip()
                break
        title = title.strip()
        if len(title) < 20 or len(title) > 115:
            continue
        words = set(title.lower().split())
        if words & _BLOCKED:
            continue
        lines = _fit_overlay_text(title)
        if not lines:
            continue
        candidates.append(lines)

    if not candidates:
        return []

    return random.choice(candidates[:15])


def _til_reddit() -> list:
    return _reddit_top_facts("todayilearned")


def _mildly_interesting() -> list:
    return _reddit_top_facts("mildlyinteresting")


def _showerthoughts() -> list:
    return _reddit_top_facts("Showerthoughts")


def _interesting_facts() -> list:
    return _reddit_top_facts("Damnthatsinteresting")


def _life_pro_tips() -> list:
    return _reddit_top_facts("LifeProTips", strip_prefix="LPT: ")


def _unpopular_opinion() -> list:
    return _reddit_top_facts("unpopularopinion")


def _explain_like_five() -> list:
    return _reddit_top_facts("explainlikeimfive")


def _get_motivated() -> list:
    return _reddit_top_facts("GetMotivated")


def _no_stupid_questions() -> list:
    return _reddit_top_facts("NoStupidQuestions")


def _ysk() -> list:
    return _reddit_top_facts("YouShouldKnow", strip_prefix="YSK: ")


def _useless_fact_api() -> list:
    """uselessfacts.jsph.pl — free fun facts API, no key needed."""
    import requests
    resp = requests.get(
        "https://uselessfacts.jsph.pl/api/v2/facts/random",
        params={"language": "en"},
        timeout=8,
    )
    resp.raise_for_status()
    text = resp.json().get("text", "").strip()
    if not text or len(text) < 20:
        return []
    words = set(text.lower().split())
    if words & _BLOCKED:
        return []
    # Trim to first sentence if long
    for sep in [". ", "! ", "? "]:
        if sep in text[20:]:
            text = text.split(sep)[0] + sep.strip()
            break
    return _fit_overlay_text(text[:120])


def _numbers_fact_api() -> list:
    """catfact.ninja — free random cat facts, no key needed (numbersapi is dead)."""
    import requests
    resp = requests.get(
        "https://catfact.ninja/fact",
        timeout=8,
    )
    resp.raise_for_status()
    text = resp.json().get("fact", "").strip()
    if not text or len(text) < 20:
        return []
    words = set(text.lower().split())
    if words & _BLOCKED:
        return []
    return _fit_overlay_text(text[:120])


def _fallback_facts(max_lines: int = _OVERLAY_MAX_LINES) -> list:
    """Hardcoded fun facts — last resort when all APIs are down."""
    import random
    facts = [
        "Honey basically never expires.",
        "A day on Venus is longer than its year.",
        "Sharks are older than trees.",
        "Oxford University is older than the Aztec Empire.",
        "The average cloud weighs over a million pounds.",
        "Bananas are berries. Strawberries are not.",
        "Nintendo started as a playing card company.",
        "The moon drifts away about 3.8cm each year.",
        "Octopuses have three hearts and blue blood.",
        "The word stewardesses can be typed with one hand.",
    ]
    return _fit_overlay_text(random.choice(facts), max_lines=max_lines)


def _fallback_pro_tips(max_lines: int = _OVERLAY_MAX_LINES) -> list:
    import random
    tips = [
        "If a task takes under two minutes, do it before it becomes clutter.",
        "Put your phone across the room when you need one focused hour.",
        "Write the first bad version fast, then edit it slowly.",
        "Use one playlist for focus so your brain learns the cue.",
        "Before buying something, wait one day and see if you still care.",
        "When you feel stuck, shrink the task until it has one obvious next move.",
    ]
    lines = _fit_overlay_text(random.choice(tips), max_lines=max(1, max_lines - 1))
    return _with_label("PRO TIP", lines, max_lines=max_lines)


def _split_text(text: str, max_chars: int = 22, max_lines: int = 5) -> list:
    """Split text into lines of max_chars, breaking at word boundaries."""
    words = text.split()
    lines = []
    current = ""
    for word in words:
        if len(word) > max_chars:
            if current:
                lines.append(current)
                current = ""
            lines.append(word[:max_chars])
            continue
        test = f"{current} {word}".strip()
        if len(test) <= max_chars:
            current = test
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines if max_lines is None else lines[:max_lines]


# -- Original poem generator (disabled — kept for reference) --
# def generate_poem(track_name: str, genre: str) -> list:
#     """Generate a 4-line poem/quote for engagement overlay."""
#     ... (see git history for full implementation)


def render_and_upload_short(audio_path: str, analysis: dict,
                             window_start: float, window_end: float,
                             song_title: str, genre: str,
                             bpm: float, energy: str, brightness: str,
                             texture: str, short_num: int,
                             publish_at: str = None) -> bool:
    """Render and upload a single short from a specific audio window.
    Returns True on success."""
    logger.info(f"--- Short {short_num}: {window_start:.1f}s - {window_end:.1f}s ---")

    segment_path = f"/tmp/audio_segment_{short_num}.wav"
    extract_audio_segment(audio_path, window_start, window_end, segment_path)

    segment_duration = window_end - window_start

    # Pick the overlay before cut pacing. Text-heavy Shorts need calmer visuals;
    # low-text Shorts can let the background move more.
    overlay_max_lines = _overlay_max_lines_for_duration(segment_duration)
    overlay_mode = _pick_overlay_mode(short_num=short_num)
    skip_text = (overlay_mode == "none")
    if skip_text:
        poem_lines = []
        logger.info(f"Short {short_num}: clean visuals (no text overlay)")
    else:
        poem_lines = generate_overlay_text(
            track_name=song_title,
            genre=genre,
            bpm=bpm,
            energy=energy,
            brightness=brightness,
            texture=texture,
            short_num=short_num,
            max_lines=overlay_max_lines,
        )
        if poem_lines:
            logger.info(f"Overlay text {short_num}: {poem_lines}")

    if overlay_mode == "vibe" and len(poem_lines) <= 2 and \
            genre in ("phonk", "hype", "trap", "electronic", "rock", "dark", "trippy"):
        # One-glance prompt: keep the fast cuts the best Shorts had
        cut_kwargs = {"min_interval": 0.6, "max_interval": 1.6, "skip_ratio": 0.25}
    elif poem_lines and overlay_mode == "vibe":
        cut_kwargs = {"min_interval": 1.0, "max_interval": 2.2, "skip_ratio": 0.45}
    elif poem_lines:
        # Text on screen — hold clips longer so viewer can read
        cut_kwargs = {"min_interval": 1.5, "max_interval": 3.0, "skip_ratio": 0.60}
    elif genre in ("phonk", "hype", "trap", "electronic", "rock", "dark", "trippy"):
        # No text + high-energy genre — rapid cuts on nearly every beat
        cut_kwargs = {"min_interval": 0.5, "max_interval": 1.4, "skip_ratio": 0.20}
    elif genre in ("chill", "lofi", "ambient", "rnb", "orchestral"):
        # No text + chill genre — still moves but with breathing room
        cut_kwargs = {"min_interval": 0.8, "max_interval": 2.2, "skip_ratio": 0.35}
    else:
        cut_kwargs = {"min_interval": 0.6, "max_interval": 1.8, "skip_ratio": 0.30}

    beat_intervals = get_beat_intervals(
        [b for b in analysis["all_beat_times"] if window_start <= b <= window_end],
        start_offset=window_start,
        segment_duration=segment_duration,
        **cut_kwargs,
    )
    logger.info(f"Beat intervals: {len(beat_intervals)} cuts")

    # Fetch fresh footage for each short (different clips)
    logger.info(f"Fetching footage for short {short_num}...")
    footage_paths = fetch_footage(song_title, bpm=bpm, energy=energy,
                                   brightness=brightness, texture=texture,
                                   genre_override=genre)
    if not footage_paths:
        logger.error(f"No footage for short {short_num}. Skipping.")
        return False

    # Render
    final_video = render_short(
        audio_segment_path=segment_path,
        footage_paths=footage_paths,
        beat_intervals=beat_intervals,
        track_name=song_title,
        artist=ARTIST_NAME,
        genre=genre,
        poem_lines=poem_lines,
        bpm=bpm,
        overlay_max_lines=overlay_max_lines,
        skip_text_overlay=skip_text,
        overlay_mode=overlay_mode,
    )
    if not final_video:
        logger.error(f"Render failed for short {short_num}. Skipping.")
        return False
    logger.info(f"Short {short_num} rendered: {final_video}")

    # Generate description + upload
    description_text = generate_description(song_title, genre)
    from youtube_uploader import YouTubeUploader
    uploader = YouTubeUploader()
    upload_payload = {
        "video_path": final_video,
        "track_name": song_title,
        "artist": ARTIST_NAME,
        "genre": genre,
        "description_text": description_text,
        "short_num": short_num,
    }
    if publish_at:
        upload_payload["publish_at"] = publish_at
        logger.info(f"Short {short_num} scheduled for: {publish_at}")
    result = uploader.upload_video(upload_payload)

    success = False
    if result.get("success"):
        logger.info(f"Short {short_num} uploaded: {result.get('video_url')}")
        success = True
        _post_business_metric({
            "channel": "music",
            "format_label": "music_short",
            "video_id": result.get("video_id", ""),
            "url": result.get("video_url", ""),
            "title": result.get("title") or song_title,
            "published_at": publish_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "notes": f"{genre}; short {short_num}; bpm {bpm:.0f}; {energy}/{brightness}/{texture}",
        })
    elif result.get("mock_upload"):
        logger.info(f"Short {short_num} mock upload: {result.get('would_upload', {}).get('title', '')}")
        success = os.getenv("ARCHIVE_MOCK_UPLOADS", "false").lower() == "true"
        if not success:
            logger.info("Mock upload does not count as uploaded; archive will not advance.")
    else:
        logger.error(f"Short {short_num} upload failed: {result.get('error')}")

    # Cleanup
    for path in [segment_path, final_video] + footage_paths:
        try:
            os.unlink(path)
        except OSError:
            pass
    gc.collect()

    return success


def _beat_store_overlay(max_lines: int = 5) -> list:
    """Overlay text for the beat store promo short."""
    import random
    # CTA points at the channel bio, not the profile picture (2026-07-28).
    # "Click my profile picture" describes a gesture that does not exist on
    # every surface Shorts plays on, so the instruction was dead copy for a
    # chunk of viewers. The BeatStars link lives in the channel bio — say that.
    promos = [
        [
            "ARTISTS: need a beat?",
            "free downloads available",
            "",
            "BeatStars link in my channel bio",
        ],
        [
            "FREE BEATS",
            "mixed, mastered, ready to record",
            "",
            "grab them from the BeatStars link",
            "in my channel bio",
        ],
        [
            "rappers & singers:",
            "free beats available now",
            "",
            "BeatStars link in my channel bio",
        ],
        [
            "looking for your next beat?",
            "free downloads available",
            "",
            "check the BeatStars link",
            "in my channel bio",
        ],
        [
            "new beats every week",
            "all genres",
            "",
            "BeatStars link in my channel bio",
        ],
    ]
    lines = random.choice(promos)
    return lines[:max_lines]


def render_and_upload_promo_short(audio_path: str, analysis: dict,
                                  song_title: str, genre: str,
                                  bpm: float, energy: str, brightness: str,
                                  texture: str, publish_at: str = None) -> bool:
    """Render a beat store promo short using the same track but with promo overlay."""
    logger.info("--- Beat store promo short ---")

    windows = analysis.get("all_windows", [(analysis["best_start"], analysis["best_end"])])
    ws, we = windows[0]
    segment_path = "/tmp/audio_segment_promo.wav"
    extract_audio_segment(audio_path, ws, we, segment_path)
    segment_duration = we - ws

    overlay_max_lines = _overlay_max_lines_for_duration(segment_duration)
    promo_lines = _beat_store_overlay(max_lines=overlay_max_lines)

    beat_intervals = get_beat_intervals(
        [b for b in analysis["all_beat_times"] if ws <= b <= we],
        start_offset=ws,
        segment_duration=segment_duration,
        min_interval=1.5, max_interval=3.0, skip_ratio=0.60,
    )

    footage_paths = fetch_footage(song_title, bpm=bpm, energy=energy,
                                   brightness=brightness, texture=texture,
                                   genre_override=genre)
    if not footage_paths:
        logger.error("No footage for promo short. Skipping.")
        return False

    final_video = render_short(
        audio_segment_path=segment_path,
        footage_paths=footage_paths,
        beat_intervals=beat_intervals,
        track_name=song_title,
        artist=ARTIST_NAME,
        genre=genre,
        poem_lines=promo_lines,
        bpm=bpm,
        overlay_max_lines=overlay_max_lines,
        skip_text_overlay=False,
    )
    if not final_video:
        logger.error("Promo short render failed.")
        return False

    desc = (
        "Looking for beats? Free beat downloads available.\n"
        "All beats are mixed, mastered, and ready to record over.\n\n"
        "Grab free downloads from the BeatStars link in my channel bio.\n\n"
        "DM for custom beats or collabs.\n\n"
        "#freebeats #typebeat #beats #producer #beatstore #shorts #music "
        "#rapbeats #hiphopbeats #newbeats #beatsforsale #freetype"
    )

    from youtube_uploader import YouTubeUploader
    uploader = YouTubeUploader()

    import random
    titles = [
        "need a beat? free downloads in my bio #shorts #freebeats",
        "artists looking for beats? free downloads #shorts #typebeat",
        "free beats for artists - mixed and mastered #shorts #freebeats",
        "rappers and singers need beats? link in bio #shorts #producer",
        "free beats available now for your next track #shorts #typebeat",
    ]
    random.seed(datetime.now(timezone.utc).timetuple().tm_yday)
    title = random.choice(titles)

    upload_payload = {
        "video_path": final_video,
        "title": title,
        "track_name": title.split("#")[0].strip(),
        "artist": ARTIST_NAME,
        "genre": genre,
        "description_text": desc,
    }
    if publish_at:
        upload_payload["publish_at"] = publish_at

    result = uploader.upload_video(upload_payload)
    success = False
    if result.get("success"):
        logger.info(f"Promo short uploaded: {result.get('video_url')}")
        success = True
    elif result.get("mock_upload"):
        logger.info(f"Promo short mock upload: {result.get('would_upload', {}).get('title', '')}")
    else:
        logger.error(f"Promo short upload failed: {result.get('error')}")

    for path in [segment_path, final_video] + footage_paths:
        try:
            os.unlink(path)
        except OSError:
            pass
    gc.collect()
    return success


def render_and_upload_shop_ad(audio_path, analysis, genre, publish_at=None):
    """Product ad Short (see shop_ad.py). Only runs when SHOP_AD_SHORTS=true."""
    import shop_ad
    slug = shop_ad.pick_product()
    out = f"/tmp/shop_ad_{slug}.mp4"
    try:
        shop_ad.build_ad(audio_path, slug, out, start=analysis.get("best_start", 0.0))
    except Exception as e:
        logger.error(f"Shop ad render failed: {e}")
        return False
    from youtube_uploader import YouTubeUploader
    payload = shop_ad.ad_payload(slug, out, genre)
    if publish_at:
        payload["publish_at"] = publish_at
    result = YouTubeUploader().upload_video(payload)
    ok = bool(result.get("success"))
    if ok:
        shop_ad.record_use(slug)
    logger.info(f"Shop ad ({slug}): {'uploaded ' + str(result.get('video_url')) if ok else result.get('error') or 'mock/skipped'}")
    try:
        os.unlink(out)
    except OSError:
        pass
    return ok


def main():
    logger.info("=" * 60)
    logger.info(f"MUSIC SHORTS GENERATOR (NUM_SHORTS={NUM_SHORTS})")
    logger.info("=" * 60)

    # Step 1: Scan channel
    logger.info("Step 1: Scanning source channel...")
    videos = list_channel_videos()
    if not videos:
        logger.error("No videos found on channel. Exiting.")
        sys.exit(0)
    logger.info(f"Found {len(videos)} videos on channel")

    # Step 2: Pick next track
    logger.info("Step 2: Picking next unprocessed track...")
    track = pick_next_track(videos)
    if not track:
        logger.info("All tracks have been processed. Nothing to do.")
        sys.exit(0)
    raw_title = track["title"]
    song_title = clean_song_title(raw_title)
    logger.info(f"Selected: {raw_title} → display as: {song_title} (ID: {track['id']})")

    # Step 3: Download audio
    logger.info("Step 3: Downloading audio...")
    audio_path = download_audio(track["url"])
    if not audio_path:
        logger.error("Failed to download audio. Exiting.")
        sys.exit(1)
    logger.info(f"Audio downloaded: {audio_path}")

    # Step 4: Analyze beats — finds multiple windows
    logger.info("Step 4: Analyzing beats and finding best sections...")
    try:
        analysis = analyze_track(audio_path)
    except SilentAudioError as e:
        # Skip the track so tomorrow's run moves on instead of retrying it forever.
        logger.error(f"{e}. Skipping track {track['id']} and exiting.")
        save_to_archive(track["id"])
        sys.exit(1)
    bpm = analysis["bpm"]
    energy = analysis.get("energy", "")
    brightness = analysis.get("brightness", "")
    texture = analysis.get("texture", "")

    # Step 5: Classify genre
    from footage_fetcher import classify_genre_llm
    genre = classify_genre_llm(song_title, bpm=bpm, energy=energy,
                                brightness=brightness, texture=texture)
    logger.info(f"Genre: {genre} (BPM: {bpm:.0f}, {energy}/{brightness}/{texture})")

    # Step 6: Render + upload each short from different windows
    windows = analysis.get("all_windows", [(analysis["best_start"], analysis["best_end"])])
    logger.info(f"Generating {len(windows)} shorts from different sections")

    # Staggered publish times (see _PUBLISH_SLOTS_UTC)
    publish_schedule = _get_publish_schedule(len(windows))
    if publish_schedule:
        logger.info(f"Publish schedule: {publish_schedule}")
    else:
        logger.info("Uploading immediately (SCHEDULE_UPLOADS not enabled)")

    successes = 0
    archived = False
    for i, (ws, we) in enumerate(windows):
        publish_at = publish_schedule[i] if i < len(publish_schedule) else None
        ok = render_and_upload_short(
            audio_path, analysis, ws, we,
            song_title, genre, bpm, energy, brightness, texture,
            short_num=i + 1,
            publish_at=publish_at,
        )
        if ok:
            successes += 1
            if not archived:
                # Archive as soon as one Short is live. A crash later in the run
                # used to leave the track unarchived, so it was re-posted day
                # after day (one track went up 12 times in July).
                save_to_archive(track["id"])
                archived = True

    # Step 6b: Beat store promo short (daily)
    promo_enabled = os.getenv("BEAT_STORE_PROMO", "true").lower() in {"1", "true", "yes", "on"}
    # Weekly, not daily: promo Shorts had the lowest median views (26 vs 34)
    # and a daily ad reads as spam. Default 6 = Sunday (UTC); -1 = every day.
    promo_day = int(os.getenv("BEAT_STORE_PROMO_WEEKDAY", "6"))
    if promo_day >= 0 and datetime.now(timezone.utc).weekday() != promo_day:
        promo_enabled = False
    if promo_enabled and os.getenv("BEATSTARS_URL", ""):
        logger.info("Step 6b: Rendering beat store promo short...")
        promo_publish = publish_schedule[-1] if publish_schedule else None
        promo_ok = render_and_upload_promo_short(
            audio_path, analysis, song_title, genre,
            bpm, energy, brightness, texture,
            publish_at=promo_publish,
        )
        if promo_ok:
            successes += 1

    # Step 6c: product ad Short (off unless SHOP_AD_SHORTS=true)
    if os.getenv("SHOP_AD_SHORTS", "false").lower() in {"1", "true", "yes", "on"}:
        if render_and_upload_shop_ad(audio_path, analysis, genre,
                                     publish_schedule[-1] if publish_schedule else None):
            successes += 1

    # Step 7: Update archive — only if at least one short uploaded successfully.
    # Previously this archived the track even on upload failure, burning through
    # the track list while posting nothing to YouTube.
    logger.info("Step 7: Updating archive...")
    if successes > 0:
        if not archived:
            save_to_archive(track["id"])
        logger.info(f"Archived: {track['id']} ({successes}/{len(windows)} shorts uploaded)")
    else:
        logger.warning(f"NOT archiving {track['id']} — 0/{len(windows)} shorts uploaded. Will retry next run.")

    # Final cleanup
    try:
        os.unlink(audio_path)
    except OSError:
        pass

    gc.collect()
    logger.info(f"DONE. {successes}/{len(windows)} shorts generated and uploaded.")


if __name__ == "__main__":
    # Out-of-band pool top-up. Kept off the render path on purpose: a render
    # must never wait on Reddit, which refuses unauthenticated traffic.
    if "--refresh-overlays" in sys.argv:
        refresh_overlay_pool()
        sys.exit(0)
    main()
