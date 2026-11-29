#!/usr/bin/env python3
"""Box art for the Games page. For every game without a cover, fetch the picture of the same name
from the libretro-thumbnails collection (it uses the same No-Intro names as most ROM sets), shrink
it and keep it in covers/<system>/<name>.jpg. A picture the owner puts next to the game (same name,
.png .jpg .jpeg or .webp) is used instead, and nothing is fetched for it. Games that have no
picture there are tried again after 30 days. Usage: covers.py GAMES_DIR   (GAMES_DIR has roms/)"""
import io
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

# EmulatorJS core (= ROM folder name) -> libretro-thumbnails repository
REPOS = {
    "snes": "Nintendo_-_Super_Nintendo_Entertainment_System",
    "nes": "Nintendo_-_Nintendo_Entertainment_System",
    "gb": "Nintendo_-_Game_Boy",
    "gbc": "Nintendo_-_Game_Boy_Color",
    "gba": "Nintendo_-_Game_Boy_Advance",
    "segaMD": "Sega_-_Mega_Drive_-_Genesis",
    "segaMS": "Sega_-_Master_System_-_Mark_III",
    "segaGG": "Sega_-_Game_Gear",
}
URL = "https://raw.githubusercontent.com/libretro-thumbnails/{}/master/Named_Boxarts/{}.png"
IMAGES = (".png", ".jpg", ".jpeg", ".webp")
HEIGHT = 160                     # shown at about 56 px; enough for sharp phone screens
MAX_BYTES = 8 << 20              # their pictures are 0.2-2 MB
RETRY = 30 * 86400
Image.MAX_IMAGE_PIXELS = 40_000_000


def tries(base):
    """The game's own name, then without its last (...) tags one at a time: "X (USA) (Rev 1)" -> "X (USA)"."""
    out, n = [], base
    while True:
        # libretro's file names have _ for the characters that file systems don't allow
        out.append("".join("_" if c in '&*/:`<>?\\|"' else c for c in n))
        if not n.endswith(")") or "(" not in n:
            return out
        n = n[:n.rindex("(")].rstrip()
        if not n:
            return out


def fetch(url, hops=3):
    req = urllib.request.Request(url, headers={"User-Agent": "EmergencyBox-covers"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("picture too big")
    # Some pictures are links to another one in the collection: GitHub sends the link's text
    if hops and len(data) < 1024 and not data.startswith(b"\x89PNG"):
        target = data.decode("utf-8", "replace").strip()
        if target.endswith(".png") and "\n" not in target:
            return fetch(urllib.parse.urljoin(url, urllib.parse.quote(target)), hops - 1)
    return data


def save(data, path):
    img = Image.open(io.BytesIO(data))
    img.load()
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    img = img.convert("RGB")
    img.thumbnail((HEIGHT * 2, HEIGHT))
    tmp = path + ".part"
    img.save(tmp, "JPEG", quality=82, optimize=True)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def main():
    games = sys.argv[1]
    roms, covers = os.path.join(games, "roms"), os.path.join(games, "covers")
    now, got, missing, have = time.time(), 0, 0, 0
    for system in sorted(os.listdir(roms)):
        src = os.path.join(roms, system)
        if system not in REPOS or not os.path.isdir(src):
            continue
        out = os.path.join(covers, system)
        os.makedirs(out, mode=0o755, exist_ok=True)
        files = [f for f in os.listdir(src) if not f.startswith(".") and os.path.isfile(os.path.join(src, f))]
        own = {os.path.splitext(f)[0] for f in files if f.lower().endswith(IMAGES)}
        bases = {os.path.splitext(f)[0] for f in files if not f.lower().endswith(IMAGES)}
        # games tried before without a picture: name -> when
        missf = os.path.join(out, ".missing")
        misses = {}
        try:
            with open(missf, encoding="utf-8") as f:
                for line in f:
                    name, _, t = line.rstrip("\n").rpartition("\t")
                    if name in bases and now - float(t or 0) < RETRY:
                        misses[name] = float(t)
        except (OSError, ValueError):
            pass
        for base in sorted(bases):
            dst = os.path.join(out, base + ".jpg")
            if base in own or os.path.exists(dst):
                have += 1
                continue
            if base in misses:
                missing += 1
                continue
            for name in tries(base):
                try:
                    data = fetch(URL.format(REPOS[system], urllib.parse.quote(name)))
                    save(data, dst)
                    got += 1
                    break
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        print(f"{system}/{base}: {e}", file=sys.stderr)
                        break
                except urllib.error.URLError as e:
                    sys.exit(f"no connection to GitHub ({e.reason}); covers not fetched")
                except (OSError, ValueError, Image.DecompressionBombError) as e:
                    print(f"{system}/{base}: {e}", file=sys.stderr)
                    break
            else:
                misses[base] = now
                missing += 1
        # a cover whose game is gone goes too
        for f in os.listdir(out):
            if f.endswith(".jpg") and f[:-4] not in bases:
                os.remove(os.path.join(out, f))
        with open(missf, "w", encoding="utf-8") as f:
            f.writelines(f"{n}\t{t:.0f}\n" for n, t in sorted(misses.items()))
    print(f"covers: {got} new, {have} already there, {missing} not in the collection")


if __name__ == "__main__":
    main()
