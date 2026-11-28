"""Regenerate the embedded container.cpp inside AppBox.py from appbox_native/container.cpp.
Run after editing the C++ source:  python embed_container.py"""
import base64, os, re, sys, textwrap, zlib
here = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(here, "appbox_native", "container.cpp"), "rb").read()
blob = base64.b64encode(zlib.compress(src, 9)).decode()
body = "\n".join(textwrap.wrap(blob, 100))
p = os.path.join(here, "AppBox.py")
s = open(p, encoding="utf-8").read()
new, n = re.subn(r'(_CONTAINER_B64 = "".join\(""")(.*?)(""".split\(\)\))', lambda m: m.group(1) + "\n" + body + "\n" + m.group(3), s, flags=re.S)
assert n == 1, "marker not found"
open(p, "w", encoding="utf-8").write(new)
print(f"embedded container.cpp ({len(src)} bytes -> {len(blob)} base64 chars)")
