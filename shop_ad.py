"""Shop ad Shorts: product photos in phone-shaped frames over a Stardrift track.

Plain ad style ("these icons are so cute"), link in description + pinned comment.
Off by default; enable with SHOP_AD_SHORTS=true. Build a local test clip with:
    python3 shop_ad.py <audio_file> [product_slug]
"""
import os, random, subprocess, tempfile
from datetime import datetime, timezone
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(HERE, "ad_assets")
W, H = 1080, 1920
SEC = 2.6  # seconds per photo

# slug -> hook, caption lines (one per photo), listing url, title, tags
PRODUCTS = {
    "pastel": {
        "hook": "these icons are SO cute",
        "lines": ["1000+ kawaii app icons", "pastel home screen, done", "iPhone + Android", "matching widgets", "instant download"],
        "url": "https://www.etsy.com/listing/4629021742",
        "title": "these app icons are so cute #shorts #aesthetic #homescreen",
        "tags": "#appicons #iphoneaesthetic #kawaii #homescreen #pastel #shorts",
    },
    "coquette": {
        "hook": "coquette phone, but make it easy",
        "lines": ["400+ pink bow icons", "soft girl home screen", "iPhone + Android", "wallpapers included", "instant download"],
        "url": "https://www.etsy.com/listing/4633934105",
        "title": "coquette app icons for your phone #shorts #coquette #aesthetic",
        "tags": "#coquette #appicons #pinkbow #iphoneaesthetic #homescreen #shorts",
    },
    "apothecary": {
        "hook": "dark academia home screen",
        "lines": ["810 apothecary icons", "5 colour palettes", "iPhone + Android", "matching wallpapers", "instant download"],
        "url": "https://www.etsy.com/listing/4634288014",
        "title": "apothecary app icons for iPhone and Android #shorts #darkacademia",
        "tags": "#darkacademia #appicons #apothecary #iphoneaesthetic #homescreen #shorts",
    },
    "planner": {
        "hook": "your 2027 planner, ready to go",
        "lines": ["hyperlinked digital planner", "day, week and month pages", "iPad, Kindle Scribe, reMarkable", "light + dark covers", "instant download"],
        "url": "https://www.etsy.com/listing/4634306383",
        "title": "2027 digital planner for iPad and Kindle Scribe #shorts #planner",
        "tags": "#digitalplanner #goodnotes #kindlescribe #ipadplanner #2027planner #shorts",
    },
    "ebmat": {
        "hook": "mahjong night just got prettier",
        "lines": ["floral mahjong mat", "31.5 in, smooth surface", "non-slip rubber base", "scalloped edge, storage bag", "great gift for mahjong lovers"],
        "url": "https://www.ebay.com/itm/860237609823",
        "title": "this mahjong mat is so pretty #shorts #mahjong #gift",
        "tags": "#mahjong #mahjongmat #giftideas #floral #gamenight #shorts",
    },
    "ebdesk": {
        "hook": "desk setup upgrade",
        "lines": ["cherry blossom desk mat", "XL 35 x 16 in", "smooth, non-slip base", "Mount Fuji sunset", "cozy desk, done"],
        "url": "https://www.ebay.com/itm/860247574415",
        "title": "cherry blossom desk mat for a cozy setup #shorts #desksetup",
        "tags": "#desksetup #deskmat #cherryblossom #cozydesk #aesthetic #shorts",
    },
    "ebtumbler": {
        "hook": "teacher gift idea",
        "lines": ["yellow pencil tumbler", "20oz insulated", "lid and straw included", "No. 2 and proud", "gift for teachers"],
        "url": "https://www.ebay.com/itm/860238749732",
        "title": "pencil tumbler teacher gift idea #shorts #teachergift",
        "tags": "#teachergift #tumbler #pencil #teacherlife #giftideas #shorts",
    },
    "ebmug": {
        "hook": "this mug has a secret",
        "lines": ["heat-reveal dragon mug", "pour in something hot", "the dragon appears", "11oz ceramic", "fantasy fan gift"],
        "url": "https://www.ebay.com/itm/860237737108",
        "title": "color changing dragon mug reveal #shorts #fantasy #giftideas",
        "tags": "#dragon #colorchangingmug #fantasy #giftideas #coffee #shorts",
    },
}

HISTORY = os.path.join(HERE, "ad_history.txt")

_FONTS = ["/System/Library/Fonts/Supplemental/Arial Rounded Bold.ttf",
          "/usr/share/fonts/truetype/montserrat/Montserrat-ExtraBold.ttf",
          "/usr/share/fonts/truetype/montserrat/Montserrat-Bold.ttf",
          "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]


def _font(size):
    for p in _FONTS:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _history():
    try:
        return [l.strip() for l in open(HISTORY) if l.strip() in PRODUCTS]
    except OSError:
        return []


def pick_product(history=None):
    """Least-recently-used product, so the same one never repeats until every other has run.
    Ties (never shown) go in a random order, mixing Etsy and eBay items."""
    hist = _history() if history is None else history
    last = {s: i for i, s in enumerate(hist)}
    slugs = list(PRODUCTS)
    random.shuffle(slugs)
    return min(slugs, key=lambda s: last.get(s, -1))


def record_use(slug):
    with open(HISTORY, "a") as f:
        f.write(slug + "\n")


def _frame(photo_path, caption, hook, out):
    im = Image.open(photo_path).convert("RGB")
    bg = im.resize((W, H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(40))
    bg = Image.blend(bg, Image.new("RGB", (W, H), (255, 255, 255)), 0.25)
    pw = W - 120
    ph = int(im.height * pw / im.width)
    card = im.resize((pw, ph), Image.LANCZOS)
    x, y = 60, (H - ph) // 2 + 20
    sh = Image.new("RGBA", (pw + 80, ph + 80), (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((40, 40, pw + 40, ph + 40), 40, fill=(0, 0, 0, 90))
    bg.paste(sh.filter(ImageFilter.GaussianBlur(20)), (x - 40, y - 30), sh.filter(ImageFilter.GaussianBlur(20)))
    mask = Image.new("L", card.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, pw, ph), 36, fill=255)
    bg.paste(card, (x, y), mask)
    d = ImageDraw.Draw(bg)

    def centered(text, cy, size, fill):
        f = _font(size)
        while d.textlength(text, font=f) > W - 100 and size > 30:
            size -= 4; f = _font(size)
        tw = d.textlength(text, font=f)
        d.text(((W - tw) / 2, cy), text, font=f, fill=fill, stroke_width=6, stroke_fill=(255, 255, 255) if fill != (255, 255, 255) else (60, 40, 70))

    centered(hook, 190, 78, (70, 45, 90))
    centered(caption, y + ph + 70, 64, (70, 45, 90))
    centered("link in description", H - 230, 48, (110, 80, 130))
    bg.save(out, quality=90)


def build_ad(audio_path, slug, out_path, start=0.0):
    p = PRODUCTS[slug]
    photos = [f for f in (os.path.join(ASSETS, f"{slug}_{i}.jpg") for i in range(1, 7)) if os.path.exists(f)][:5]
    if not photos:
        raise FileNotFoundError(f"no ad photos for {slug}")
    total = SEC * len(photos)
    with tempfile.TemporaryDirectory() as td:
        listing = []
        for i, ph in enumerate(photos):
            fr = os.path.join(td, f"f{i}.jpg")
            _frame(ph, p["lines"][i % len(p["lines"])], p["hook"], fr)
            listing += ["-framerate", "30", "-loop", "1", "-t", f"{SEC}", "-i", fr]
        n = len(photos)
        filt = "".join(f"[{i}:v]scale={W}:{H},zoompan=z='min(zoom+0.0006,1.06)':d=1:s={W}x{H}:fps=30,setsar=1[v{i}];" for i in range(n))
        filt += "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0,format=yuv420p[v]"
        cmd = ["ffmpeg", "-y", "-loglevel", "error", *listing, "-ss", f"{start}", "-t", f"{total}", "-i", audio_path,
               "-filter_complex", filt, "-map", "[v]", "-map", f"{n}:a", "-af", f"afade=t=out:st={total-1.2}:d=1.2",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "aac", "-b:a", "160k", "-shortest", out_path]
        subprocess.run(cmd, check=True)
    return out_path


def ad_payload(slug, video_path, genre="Electronic"):
    p = PRODUCTS[slug]
    desc = (f"{p['hook']}\n\n" + "\n".join(f"- {l}" for l in p["lines"]) +
            f"\n\nGet them here: {p['url']}\n\n{p['tags']}\n\nMusic: Stardrift")
    return {"video_path": video_path, "title": p["title"][:100], "track_name": p["title"].split("#")[0].strip(),
            "artist": os.getenv("ARTIST_NAME", "Stardrift"), "genre": genre, "description_text": desc, "ad_link": p["url"]}


if __name__ == "__main__":
    import sys
    audio = sys.argv[1]
    slug = sys.argv[2] if len(sys.argv) > 2 else pick_product()
    out = os.path.join(tempfile.gettempdir(), f"shop_ad_{slug}.mp4")
    print(build_ad(audio, slug, out, start=20.0))
