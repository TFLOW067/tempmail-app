#!/usr/bin/env python3
"""Génère l'icône TempMail ( besoin de Pillow )."""
from PIL import Image, ImageDraw

SIZE = 256
image = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
draw = ImageDraw.Draw(image)

# Fond dégradé violet, coins arrondis.
for y in range(SIZE):
    t = y / (SIZE - 1)
    color = (int(102 + 40 * t), int(88 + 20 * t), int(232 - 30 * t), 255)
    draw.line((0, y, SIZE, y), fill=color)
mask = Image.new("L", (SIZE, SIZE), 0)
ImageDraw.Draw(mask).rounded_rectangle((8, 8, SIZE - 8, SIZE - 8), radius=58, fill=255)
image.putalpha(mask)

# Enveloppe blanche.
draw = ImageDraw.Draw(image)
draw.rounded_rectangle((52, 78, 204, 182), radius=18, outline=(255, 255, 255, 255), width=10)
draw.line((58, 88, 128, 136, 198, 88), fill=(255, 255, 255, 255), width=10, joint="curve")

image.save("tempmail.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
image.save("tempmail-icon.png")
