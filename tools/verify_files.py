"""Compare your local files with the reference manifest, ignoring harmless differences (CRLF line endings, missing final newline).

    python tools/verify_files.py CHECKSUMS_NORMALIZED.txt

Prints, per file: OK, SAME-AFTER-NORMALIZING (only line endings/final newline differ), DIFFERENT (real content difference; shows how many
lines you have vs expected, so you can tell an older version from an edited one), or MISSING. Run from the project root.
"""
import hashlib
import pathlib
import sys


def normalize(raw: bytes) -> bytes:
    t = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return t if (not t or t.endswith(b"\n")) else t + b"\n"


def main(manifest: str) -> int:
    bad = 0
    for line in pathlib.Path(manifest).read_text().splitlines():
        if not line.strip():
            continue
        sha, lines, path = line.split(None, 2)
        p = pathlib.Path(path)
        if not p.exists():
            print(f"MISSING    {path}")
            bad += 1
            continue
        raw = p.read_bytes()
        n = normalize(raw)
        if hashlib.sha256(n).hexdigest() == sha:
            print(("OK         " if raw == n else "SAME-AFTER-NORMALIZING (line endings / final newline)  ") + path)
        else:
            have = n.count(b"\n")
            print(f"DIFFERENT  {path}   (your lines: {have}, expected: {lines})")
            bad += 1
    print("\nAll content matches." if not bad else f"\n{bad} file(s) are missing or really different.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "CHECKSUMS_NORMALIZED.txt"))