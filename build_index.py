#!/usr/bin/env python3
"""Run this after transcribing new audio to regenerate library/index.json for the static viewer."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LIBRARY = ROOT / "library"


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text())


def plain_text(data: dict) -> str:
    words = [str(w.get("word", "")).strip() for w in data.get("word_segments", [])]
    text = " ".join(w for w in words if w)
    if text:
        return text
    return " ".join(str(s.get("text", "")).strip() for s in data.get("segments", []))


def main() -> None:
    items = []
    for path in sorted(LIBRARY.iterdir()):
        if path.name.startswith(".") or not path.is_dir():
            continue
        meta = read_json(path / "metadata.json", {})
        if meta.get("status") != "completed":
            continue
        item: dict = {
            "id": path.name,
            "title": meta.get("title", path.name),
            "session_date": meta.get("session_date", ""),
            "duration_seconds": meta.get("duration_seconds"),
        }
        raw = read_json(path / "audio.16k.raw.json", {})
        if raw:
            item["searchText"] = plain_text(raw)
        items.append(item)

    items.sort(
        key=lambda x: (x.get("session_date", ""), x.get("id", "")),
        reverse=True,
    )

    out = LIBRARY / "index.json"
    out.write_text(json.dumps({"items": items}, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {len(items)} items → {out}")


if __name__ == "__main__":
    main()
