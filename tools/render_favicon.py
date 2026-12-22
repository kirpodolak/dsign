"""Render the DSign favicon (PNG sizes + multi-res .ico) to match favicon.svg.

Screen + play glyph on an indigo->violet gradient, drawn at 4x and
downsampled with LANCZOS for clean edges.
"""
import os
from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "dsign", "static")
SS = 4
CANVAS = 64 * SS

C1 = (74, 107, 255)   # #4a6bff
C2 = (124, 58, 237)   # #7c3aed


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def base_image():
    img = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    grad = Image.new("RGBA", (CANVAS, CANVAS))
    px = grad.load()
    for y in range(CANVAS):
        for x in range(CANVAS):
            t = (x + y) / (2 * (CANVAS - 1))
            px[x, y] = (*lerp(C1, C2, t), 255)
    mask = Image.new("L", (CANVAS, CANVAS), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, CANVAS - 1, CANVAS - 1], radius=14 * SS, fill=255
    )
    img.paste(grad, (0, 0), mask)
    return img


def draw_glyph(img):
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        [13 * SS, 14 * SS, 51 * SS, 41 * SS], radius=5 * SS, fill="#ffffff"
    )
    d.polygon(
        [(27.5 * SS, 20 * SS), (27.5 * SS, 35 * SS), (40 * SS, 27.5 * SS)],
        fill=lerp(C1, C2, 0.55),
    )
    d.rounded_rectangle(
        [24 * SS, 46 * SS, 40 * SS, 50.5 * SS], radius=2.25 * SS, fill="#ffffff"
    )
    return img


def render(size):
    img = draw_glyph(base_image())
    return img.resize((size, size), Image.LANCZOS)


os.makedirs(OUT, exist_ok=True)

render(32).save(os.path.join(OUT, "favicon-32x32.png"))
render(192).save(os.path.join(OUT, "favicon-192x192.png"))
render(512).save(os.path.join(OUT, "favicon-512x512.png"))

# Apple touch icon: full-bleed background (iOS rounds the corners itself).
apple = Image.new("RGBA", (CANVAS, CANVAS))
grad = Image.new("RGBA", (CANVAS, CANVAS))
px = grad.load()
for y in range(CANVAS):
    for x in range(CANVAS):
        t = (x + y) / (2 * (CANVAS - 1))
        px[x, y] = (*lerp(C1, C2, t), 255)
apple.paste(grad, (0, 0))
draw_glyph(apple).resize((180, 180), Image.LANCZOS).save(
    os.path.join(OUT, "apple-touch-icon.png")
)

# Multi-resolution .ico for legacy browsers / default /favicon.ico requests.
sizes = [(16, 16), (32, 32), (48, 48)]
frames = [render(s) for s, s in sizes]
frames[1].save(
    os.path.join(OUT, "favicon.ico"),
    sizes=sizes,
    append_images=[frames[0], frames[2]],
)
print("favicons written to", OUT)
