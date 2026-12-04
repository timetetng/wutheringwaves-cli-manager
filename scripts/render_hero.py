"""生成 README 门面图。

页面里的标题、副标题、卡片命令都是固定文案，改设计时改下面的常量即可。
中英文各一套文案，分别输出 docs/images/hero.webp 与 docs/images/hero.en.webp。
需要 chromium、magick，以及 Noto Sans、Noto Sans CJK SC、Maple Mono NF CN 三款字体；
缺 chromium 或 magick 时报错退出，不写任何文件。

用法：
  uv run python scripts/render_hero.py       # 生成中英文两张
  uv run python scripts/render_hero.py zh    # 只生成中文
  uv run python scripts/render_hero.py en    # 只生成英文
"""

import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
IMAGES = ROOT / "docs" / "images"

WIDTH = 1600
HEIGHT = 860

COPY_ZH: Dict[str, str] = {
    "eyebrow": "WUTHERING WAVES · CLI MANAGER",
    "title": "ww-manager",
    "chinese": "鸣潮命令行管理器",
    "feature": "Linux 原生 · 无 GUI · 无启动器依赖",
}

COPY_EN: Dict[str, str] = {
    "eyebrow": "WUTHERING WAVES · CLI MANAGER",
    "title": "ww-manager",
    "chinese": "Command-line manager for Wuthering Waves",
    "feature": "Linux native · No GUI · No launcher dependency",
}

# 英文字幕用 Noto Sans，中文保持 CJK 字体并保留原有字距。
CSS_EN = """
  .chinese { font-family: "Noto Sans", sans-serif; font-weight: 700; letter-spacing: .01em; }
"""


@dataclass(frozen=True)
class Layout:
    """一套文案及其输出文件名。"""

    language: str
    output: str
    copy: Dict[str, str]
    extra_css: str = ""


LAYOUTS: Tuple[Layout, ...] = (
    Layout("zh", "hero.webp", COPY_ZH),
    Layout("en", "hero.en.webp", COPY_EN, CSS_EN),
)

# 卡片里的命令行：子命令、参数。子命令用主题色，其余用白色。
COMMANDS: Tuple[Tuple[str, str], ...] = (
    ("download", "cn hd"),
    ("checkout", "global"),
    ("resource", "uhd"),
)

ACCENT = "#8fd9b3"

# 背景烟雾团：中心 x、中心 y、宽、高、颜色、模糊半径、旋转角度（度）。
SMOKE: Tuple[Tuple[int, int, int, int, str, int, int], ...] = (
    (1180, 430, 1000, 620, "rgba(88, 200, 155, .13)", 130, -14),
    (1300, 620, 720, 400, "rgba(58, 168, 128, .09)", 120, 6),
    (280, 130, 940, 580, "rgba(42, 138, 106, .12)", 140, 12),
    (1570, 80, 640, 420, "rgba(52, 165, 128, .09)", 120, 16),
    (560, 810, 840, 400, "rgba(34, 115, 90, .11)", 130, -5),
)

BACKGROUND = (
    "radial-gradient(150% 120% at 46% -26%, rgba(24, 54, 44, .72) 0%, rgba(6, 11, 9, 0) 60%),"
    "linear-gradient(180deg, #0a1310 0%, #070b09 55%, #050807 100%)"
)

TITLE_GRADIENT = "linear-gradient(97deg,#ebf9f0,#93d9b6 43%,#2b8a63)"

# 噪点纹理：挪到外部拼接，避免写进 CSS 时把一行拉得过长。
GRAIN = (
    "url(\"data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='160' height='160'>"
    "<filter id='n'><feTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='3'/></filter>"
    "<rect width='160' height='160' filter='url(%23n)'/></svg>\")"
)

CSS = """
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { width: 1600px; height: 860px; overflow: hidden; }
  body { position: relative; background: #06080d; font-family: "Maple Mono NF CN", monospace; }
  .bg { position: absolute; inset: 0; }
  .grain { position: absolute; inset: 0; opacity: .04; mix-blend-mode: overlay; background-image: $grain; }
  .smoke { position: absolute; border-radius: 50%; filter: blur(var(--b));
           background: radial-gradient(closest-side, var(--c) 0%, var(--c) 42%, transparent 78%); }
  .stage { position: absolute; inset: 0; display: flex; align-items: center; padding: 0 92px 0 100px; gap: 60px; }
  .copy { width: 660px; }
  .eyebrow { color: #77839b; font-size: 12.5px; letter-spacing: .30em; text-transform: uppercase; }
  .title { font-family: "Noto Sans Black", "Noto Sans", sans-serif; font-weight: 900; font-size: 104px;
           line-height: 1.06; letter-spacing: -.045em; white-space: nowrap; display: inline-block;
           padding: .02em .10em .12em .02em; margin-left: -.02em;
           background-image: linear-gradient(97deg,#ebf9f0,#93d9b6 43%,#2b8a63);
           -webkit-background-clip: text; background-clip: text; color: transparent; }
  .chinese { font-family: "Noto Sans CJK SC", sans-serif; font-weight: 700; font-size: 26px;
             letter-spacing: .06em; color: #e6f3ea; }
  .feature { font-family: "Noto Sans CJK SC", sans-serif; font-size: 17px; letter-spacing: .10em;
             margin-top: 12px; color: #7d9189; }

  .card { position: relative; flex: 0 0 auto; width: 646px; margin-left: auto; border-radius: 16px;
    overflow: hidden; background: linear-gradient(180deg, #22262f 0%, #15171d 32%, #0f1116 100%);
    box-shadow: 0 0 0 1px rgba(255,255,255,.12), inset 0 1px 0 rgba(255,255,255,.22),
                0 60px 110px -28px rgba(0,0,0,.92), 0 20px 50px -20px rgba(0,0,0,.85);
    transform: perspective(2000px) rotateY(-11deg) rotateX(5deg) rotateZ(-.8deg); }
  .sheen { position: absolute; inset: 0; pointer-events: none;
    background: linear-gradient(108deg, rgba(255,255,255,.09) 0%, rgba(255,255,255,0) 32%,
                rgba(255,255,255,0) 74%, rgba(255,255,255,.045) 100%); }
  .bar { position: relative; height: 36px; display: flex; align-items: center; padding: 0 15px;
         background: rgba(255,255,255,.045); border-bottom: 1px solid rgba(255,255,255,.08); }
  .dots { display: flex; gap: 8px; }
  .dot { width: 12px; height: 12px; border-radius: 50%; }
  .bar-title { position: absolute; left: 0; right: 0; text-align: center; font-size: 12.5px; color: #868da0; }
  .screen { background: #0a0c11; padding: 32px 36px 34px; font-size: 25px; line-height: 2.05; color: #e9edf4; }
  .prompt { color: #8fd9b3; font-weight: 700; }
  .command { color: #8fd9b3; font-weight: 700; }
"""


def smoke_layers() -> str:
    """按 SMOKE 配置铺出背景烟雾团。"""
    layers = []
    for x, y, width, height, color, blur, rotate in SMOKE:
        layers.append(
            f'<div class="smoke" style="--c:{color}; --b:{blur}px; left:{x - width / 2}px; '
            f'top:{y - height / 2}px; width:{width}px; height:{height}px; transform: rotate({rotate}deg)"></div>'
        )
    return "\n".join(layers)


def command_lines() -> str:
    """生成卡片里的三行命令，只有子命令用主题色。"""
    lines = []
    for sub, args in COMMANDS:
        lines.append(f'<div><span class="prompt">❯ </span>ww <span class="command">{sub}</span> {args}</div>')
    return "\n".join(lines)


def build_page(layout: Layout) -> str:
    """拼出整页 HTML。"""
    copy = layout.copy
    style = CSS.replace("$grain", GRAIN) + layout.extra_css
    return f"""<!doctype html>
<html lang="{layout.language}"><head><meta charset="utf-8"><style>{style}</style></head><body>
<div class="bg" style="background:{BACKGROUND}"></div>
{smoke_layers()}
<div class="grain"></div>
<div class="stage">
  <div class="copy">
    <div class="eyebrow">{copy["eyebrow"]}</div>
    <div class="title" style="margin-top:20px">{copy["title"]}</div>
    <div style="margin-top:34px">
      <div class="chinese">{copy["chinese"]}</div>
      <div class="feature">{copy["feature"]}</div>
    </div>
  </div>
  <div class="card">
    <div class="sheen"></div>
    <div class="bar">
      <div class="dots">
        <span class="dot" style="background:#ff5f57"></span>
        <span class="dot" style="background:#febc2e"></span>
        <span class="dot" style="background:#28c840"></span>
      </div>
      <div class="bar-title">{copy["title"]}</div>
    </div>
    <div class="screen">{command_lines()}</div>
  </div>
</div></body></html>
"""


def render(layout: Layout) -> Path:
    """渲染指定文案并写出 webp，返回输出路径。"""
    if not (shutil.which("chromium") and shutil.which("magick")):
        raise SystemExit("[render-hero] 需要 chromium 与 magick")
    output = IMAGES / layout.output
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        html_path = workdir / "hero.html"
        png_path = workdir / "hero.png"
        html_path.write_text(build_page(layout), encoding="utf-8")
        subprocess.run(
            [
                "chromium",
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                "--force-device-scale-factor=2",
                f"--window-size={WIDTH},{HEIGHT}",
                f"--screenshot={png_path}",
                f"file://{html_path}",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(["magick", str(png_path), "-quality", "94", str(output)], check=True)
    return output


def main(argv: Sequence[str]) -> int:
    wanted = set(argv) or {layout.language for layout in LAYOUTS}
    unknown = wanted - {layout.language for layout in LAYOUTS}
    if unknown:
        raise SystemExit(f"[render-hero] 未知语言: {', '.join(sorted(unknown))}，可选 zh、en")
    for layout in LAYOUTS:
        if layout.language in wanted:
            print(f"[render-hero] {render(layout).relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
