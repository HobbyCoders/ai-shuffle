"""Write the app's theme colours for the computer-use layers drawn on the Windows desktop.

Those layers are painted by the worker, which has no CSS. This resolves the
theme tokens they use, from app.css and the style presets, into plain hex.

    python scripts/generate_overlay_theme.py
"""
import json
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = ROOT / "frontend/src/app.css"
PRESETS = ROOT / "frontend/src/lib/themes/presets.json"
OUTPUT = ROOT / "app/mcp/computer_use/theme_colors.json"
TOKENS = ("popover", "foreground", "primary", "primary-foreground", "destructive")


def _oklab(value):
    if match := re.fullmatch(r"oklch\(([\d.]+) ([\d.]+) ([\d.]+)\)", value):
        lightness, chroma, hue = map(float, match.groups())
        return lightness, chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        raise ValueError(f"Unsupported theme colour: {value}")
    r, g, b = (c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4
               for c in (int(value[i:i + 2], 16) / 255 for i in (1, 3, 5)))
    x = math.cbrt(.4122214708 * r + .5363325363 * g + .0514459929 * b)
    y = math.cbrt(.2119034982 * r + .6806995451 * g + .1073969566 * b)
    z = math.cbrt(.0883024619 * r + .2817188376 * g + .6299787005 * b)
    return (.2104542553 * x + .7936177850 * y - .0040720468 * z,
            1.9779984951 * x - 2.4285922050 * y + .4505937099 * z,
            .0259040371 * x + .7827717662 * y - .8086757660 * z)


def _hex(lab):
    lightness, a, b = lab
    x = (lightness + .3963377774 * a + .2158037573 * b) ** 3
    y = (lightness - .1055613458 * a - .0638541728 * b) ** 3
    z = (lightness - .0894841775 * a - 1.2914855480 * b) ** 3
    rgb = (4.0767416621 * x - 3.3077115913 * y + .2309699292 * z,
           -1.2684380046 * x + 2.6097574011 * y - .3413193965 * z,
           -.0041960863 * x - .7034186147 * y + 1.7076147010 * z)
    return "#" + "".join(
        f"{round(255 * min(1, max(0, 12.92 * c if c <= .0031308 else 1.055 * c ** (1 / 2.4) - .055))):02x}"
        for c in rgb)


def contrast(one, two):
    def luminance(color):
        r, g, b = (c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4
                   for c in (int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)))
        return .2126 * r + .7152 * g + .0722 * b
    dark, light = sorted((luminance(one), luminance(two)))
    return (light + .05) / (dark + .05)


def _colors(tokens):
    surface, ink, accent, on_accent, stop = (_oklab(tokens[name]) for name in TOKENS)
    # Some presets mean their red only as a fill. The Stop mark must stay visible.
    if contrast(_hex(stop), _hex(surface)) < 3:
        stop = ink

    def over(color, share):
        return _hex(tuple(c * share + s * (1 - share) for c, s in zip(color, surface)))

    # The same mixes as the in-app bar: --float-edge and --live-dot-off.
    return {"surface": _hex(surface), "ink": _hex(ink), "edge": over(ink, .11), "halo": over(accent, .18),
            "accent": _hex(accent), "on_accent": _hex(on_accent), "stop": _hex(stop)}


def _css_tokens(css, selector):
    block = re.search(rf"^\t{re.escape(selector)} \{{\n(.*?)^\t\}}", css, re.M | re.S)[1]
    return dict(re.findall(r"^\t\t--([\w-]+): ([^;]+);", block, re.M))


def build():
    css = CSS.read_text(encoding="utf-8")
    themes = {"default": {mode: _colors(_css_tokens(css, f".{mode}")) for mode in ("light", "dark")}}
    for preset in json.loads(PRESETS.read_text(encoding="utf-8")):
        themes[preset["id"]] = {mode: _colors(preset["styles"][mode]) for mode in ("light", "dark")}
    rows = (f" {json.dumps(name)}: {{\n" + ",\n".join(
        f"  {json.dumps(mode)}: {json.dumps(colors)}" for mode, colors in modes.items()) + "\n }"
        for name, modes in themes.items())
    return "{\n" + ",\n".join(rows) + "\n}\n"


if __name__ == "__main__":
    OUTPUT.write_text(build(), encoding="utf-8", newline="\n")
    print(f"Wrote {OUTPUT.relative_to(ROOT)}")
