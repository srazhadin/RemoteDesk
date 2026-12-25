"""Generates assets/icon.ico and assets/icon.png for Windows, macOS and Linux."""
import os
from PIL import Image, ImageDraw

os.makedirs("assets", exist_ok=True)
S = 256
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((8, 8, S - 8, S - 8), radius=48, fill=(239, 68, 59, 255))
c = S // 2
r = 78
d.polygon([(c, c - r), (c + r, c), (c, c + r), (c - r, c)], fill=(255, 255, 255, 255))
r2 = 34
d.polygon([(c, c - r2), (c + r2, c), (c, c + r2), (c - r2, c)], fill=(239, 68, 59, 255))

img.save("assets/icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
img.save("assets/icon.png", "PNG")
print("assets/icon.ico and assets/icon.png created")
