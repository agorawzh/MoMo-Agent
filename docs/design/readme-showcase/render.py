#!/usr/bin/env python3
"""Render the README product showcase images (EN + ZH).

Usage:
  python3 docs/design/readme-showcase/render.py --bezels /path/to/apple-bezels

The bezel directory must contain `iphone-17-pro-silver.png` (1350x2760, screen
1206x2622 at 72,69) and `watch-s11-slate.png` (560x880, screen 416x496 at
72,192) from Apple Design Resources. Bezels are not committed; see README.md.
Writes docs/assets/watch-and-iphone-{en,zh}.png and mac-agent-{en,zh}.png.
"""
import argparse
import pathlib
import subprocess
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parents[2]
SCREENS = HERE / "screens"
ASSETS = REPO / "docs/assets"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

COPY = {
    "en": {
        "lang": "en",
        "mobile_title": "Captured on your wrist. Moved forward by MoMo.",
        "mobile_sub": "Stop repeating yourself—everyday talk becomes ready drafts, briefings, and lasting context.",
        "watch": ("Capture", "All-day ambient input"),
        "chat": ("Proactive", "Drafted and ready to confirm"),
        "today": ("Today", "Briefing, to-dos, reading"),
        "transcripts": ("Look back", "Audio timeline and stickers"),
        "memories": ("Context", "Self-organizing memory"),
        "mac_title": "Your Mac runs the agent. Your life stays home.",
        "mac_sub": "Speech, memory, and daily briefings run on your own Mac, with the AI plan you already have.",
        "mac_today": ("Today", "Morning briefing, pulse, and work & personal to-dos"),
        "mac_memories": ("Memory Vault", "Linked Markdown notes that cite the original audio"),
    },
    "zh": {
        "lang": "zh-CN",
        "mobile_title": "手表听见日常，MoMo 替你主动推进。",
        "mobile_sub": "告别反复交代背景——日常对话里的承诺与偏好，自动变成待确认的方案与今日待办。",
        "watch": ("感知", "全天候无感采集"),
        "chat": ("主动推进", "拟好方案，确认即办"),
        "today": ("今日", "晨间脉络与待办"),
        "transcripts": ("回看", "原音时间线与贴纸"),
        "memories": ("上下文", "自我生长的长期记忆"),
        "mac_title": "Agent 跑在你的 Mac 上，生活数据留在家里。",
        "mac_sub": "语音识别、今日简报与记忆整理都在你的 Mac 上运行，复用已有的 AI 订阅。",
        "mac_today": ("今日", "晨间脉络、工作与生活待办"),
        "mac_memories": ("记忆库", "双向链接与原声引用"),
    },
}

BASE_CSS = """
* { margin: 0; padding: 0; box-sizing: border-box; }
html, body { width: 1000px; height: %(h)dpx; overflow: hidden; background: #f5f5f7; }
body { font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", sans-serif;
       color: #1d1d1f; -webkit-font-smoothing: antialiased; position: relative; }
header { position: absolute; top: 48px; left: 0; right: 0; text-align: center; }
h1 { font-size: 34px; font-weight: 600; letter-spacing: -0.022em; line-height: 1.15; }
header p { margin: 12px auto 0; max-width: 820px; text-wrap: balance; font-size: 16px; line-height: 1.45;
           color: #6e6e73; letter-spacing: -0.01em; }
.cap { position: absolute; text-align: center; width: 200px; margin-left: -100px; }
.cap b { display: block; font-size: 15px; font-weight: 600; letter-spacing: -0.015em; }
.cap span { display: block; margin-top: 4px; font-size: 12px; color: #6e6e73; letter-spacing: -0.005em; }
"""


def caption(cx, top, pair):
    return f'<div class="cap" style="left:{cx}px;top:{top}px"><b>{pair[0]}</b><span>{pair[1]}</span></div>'


def mobile_html(loc, bezels):
    c = COPY[loc]
    phone_w = 166.0
    phone_h = phone_w * 2760 / 1350
    sx = phone_w / 1350
    watch_scale = 124 / 416  # watch screen 124 CSS px wide
    watch_w, watch_h = 560 * watch_scale, 880 * watch_scale
    row_top = 150
    gap = 22
    total = watch_w + 4 * phone_w + 4 * gap
    x = (1000 - total) / 2
    parts, caps = [], []
    cap_top = row_top + phone_h + 30
    # Watch, vertically centred on the phones.
    wy = row_top + (phone_h - watch_h) / 2
    parts.append(f"""
<div class="dev watch" style="left:{x}px;top:{wy}px;width:{watch_w}px;height:{watch_h}px">
  <img class="scr" src="{SCREENS}/watch-recording-{loc}.png"
       style="left:{72*watch_scale}px;top:{192*watch_scale}px;width:{416*watch_scale}px;height:{496*watch_scale}px;border-radius:{20*watch_scale}px">
  <img class="bez" src="{bezels}/watch-s11-slate.png">
</div>""")
    caps.append(caption(x + watch_w / 2, cap_top, c["watch"]))
    x += watch_w + gap
    for key in ("chat", "today", "transcripts", "memories"):
        parts.append(f"""
<div class="dev phone" style="left:{x}px;top:{row_top}px;width:{phone_w}px;height:{phone_h}px">
  <div class="under" style="left:{66*sx}px;top:{63*sx}px;width:{1218*sx}px;height:{2634*sx}px;border-radius:{230*sx}px"></div>
  <img class="scr" src="{SCREENS}/iphone-{key}-{loc}.png"
       style="left:{72*sx}px;top:{69*sx}px;width:{1206*sx}px;height:{2622*sx}px;border-radius:{220*sx}px">
  <img class="bez" src="{bezels}/iphone-17-pro-silver.png">
</div>""")
        caps.append(caption(x + phone_w / 2, cap_top, c[key]))
        x += phone_w + gap
    height = int(cap_top + 44 + 44)
    css = BASE_CSS % {"h": height} + """
.dev { position: absolute; }
.dev img, .dev .under { position: absolute; }
.dev .bez { left: 0; top: 0; width: 100%; height: 100%; }
.phone { filter: drop-shadow(0 18px 28px rgba(0,0,0,.10)) drop-shadow(0 2px 4px rgba(0,0,0,.06)); }
.watch { filter: drop-shadow(0 16px 24px rgba(0,0,0,.14)); }
.under { background: #000; }
"""
    body = f"<header><h1>{c['mobile_title']}</h1><p>{c['mobile_sub']}</p></header>" + "".join(parts) + "".join(caps)
    return page(c["lang"], css, body), height


def mac_html(loc):
    c = COPY[loc]
    w = 480.0
    h = w * 1504 / 2120  # source is 2120x1504 (2x of 1060x752)
    overlap = round(w * 0.0715)  # front window hides only the back window's duplicate icon rail
    total = 2 * w - overlap
    left_x = (1000 - total) / 2
    right_x = left_x + w - overlap
    top = 152

    win = """
<div class="win" style="left:{x}px;top:{y}px;width:{w}px;height:{h}px">
  <img src="{src}">
</div>"""
    body = f"<header><h1>{c['mac_title']}</h1><p>{c['mac_sub']}</p></header>"
    body += win.format(x=right_x, y=top, w=w, h=h, src=f"{SCREENS}/mac-memories-{loc}.png")
    body += win.format(x=left_x, y=top, w=w, h=h, src=f"{SCREENS}/mac-today-{loc}.png")
    cap_top = top + h + 30
    body += caption(left_x + w / 2, cap_top, c["mac_today"])
    body += caption(right_x + overlap + (w - overlap) / 2, cap_top, c["mac_memories"])
    height = int(cap_top + 44 + 44)
    css = BASE_CSS % {"h": height} + """
.win { position: absolute; border-radius: 10px; overflow: hidden; background: #fff;
       box-shadow: 0 0 0 0.5px rgba(0,0,0,.16), 0 22px 48px rgba(0,0,0,.14), 0 4px 12px rgba(0,0,0,.06); }
.win img { display: block; width: 100%; height: 100%; }
.cap { width: 320px; margin-left: -160px; }
"""
    return page(c["lang"], css, body), height


def page(lang, css, body):
    return f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><style>{css}</style></head><body>{body}</body></html>'


def render(html, height, out):
    with tempfile.TemporaryDirectory() as tmp:
        src = pathlib.Path(tmp) / "page.html"
        src.write_text(html, encoding="utf-8")
        shot = pathlib.Path(tmp) / "shot.png"
        subprocess.run([
            CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--allow-file-access-from-files",
            f"--user-data-dir={tmp}/profile", "--force-device-scale-factor=2",
            f"--window-size=1000,{height}", f"--screenshot={shot}", src.as_uri(),
        ], check=True, capture_output=True)
        # Re-encode as an optimized palette-free PNG.
        from PIL import Image
        Image.open(shot).convert("RGB").save(out, optimize=True)
    print("wrote", out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bezels", required=True, type=pathlib.Path)
    ap.add_argument("--out", type=pathlib.Path, default=ASSETS)
    a = ap.parse_args()
    for loc in ("en", "zh"):
        render(*mobile_html(loc, a.bezels.resolve()), a.out / f"watch-and-iphone-{loc}.png")
        render(*mac_html(loc), a.out / f"mac-agent-{loc}.png")


if __name__ == "__main__":
    main()
