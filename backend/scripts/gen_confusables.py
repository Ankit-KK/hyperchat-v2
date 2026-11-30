"""Generate app/audio/data/confusables_skeleton.json from the official Unicode TR39 confusables.txt.

Usage (from backend/): python -B scripts/gen_confusables.py <path to confusables.txt>
Source: https://www.unicode.org/Public/security/16.0.0/confusables.txt (pinned version; its sha256 is recorded).

Keeps only what the moderation filter can use: a single non-ASCII source character whose prototype, lower-cased,
is entirely ASCII letters or digits (ASCII sources such as m -> rn would break dictionary matching). Regional
indicator letters (not in TR39) are added as a/z. The hand table in moderation.py still wins over this one.
"""

import hashlib
import json
import sys
from pathlib import Path

SOURCE_URL = "https://www.unicode.org/Public/security/16.0.0/confusables.txt"
OUT = Path(__file__).resolve().parents[1] / "app" / "audio" / "data" / "confusables_skeleton.json"


def main(path: str) -> None:
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8-sig")
    version = next(ln.split(":", 1)[1].strip() for ln in text.splitlines() if ln.startswith("# Version:"))
    date = next(ln.split(":", 1)[1].strip() for ln in text.splitlines() if ln.startswith("# Date:"))
    if version != "16.0.0":
        raise SystemExit(f"expected confusables 16.0.0, got {version}")
    table = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        src, dst = (f.strip() for f in line.split(";")[:2])
        if " " in src:
            continue
        ch = chr(int(src, 16))
        target = "".join(chr(int(c, 16)) for c in dst.split()).lower()
        if ch.isascii() or not target.isascii() or not target.isalnum():
            continue
        table[ch] = target
    for i in range(26):  # regional indicator symbols A-Z (flag letters): not in TR39
        table[chr(0x1F1E6 + i)] = chr(ord("a") + i)
    out = {"_source": SOURCE_URL, "_unicode_version": version, "_file_date": date,
           "_sha256": hashlib.sha256(raw).hexdigest(),
           "_license": "Derived from Unicode data. Copyright Unicode, Inc. See https://www.unicode.org/license.txt",
           "_generator": "backend/scripts/gen_confusables.py",
           "map": dict(sorted(table.items()))}
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=0) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {len(table)} entries to {OUT}")


if __name__ == "__main__":
    main(sys.argv[1])
