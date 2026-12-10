"""Reading and saving prog_points/<SHORT>.json. Saving keeps every key the editor does not edit (`fflogs`,
`display_name`, ...), validates with bot/progpoints.py before touching the disk, and backs up the old file."""
import json
import os
import shutil
from pathlib import Path

from bot import progpoints as pp

EDITED = ("encounter", "encounter_id", "encounter_name")


def load_raw(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def build(raw, edited):
    """The document to write: the raw file with the edited parts replaced. Raises ProgPointError when invalid."""
    out = {"version": pp.VERSION, **raw}
    for k in EDITED:
        if k in edited:
            out[k] = edited[k]
    points = [{"phase": p.get("phase") or "", "name": p.get("name") or "", "mode": p.get("mode") or "all",
               "conditions": p.get("conditions") or [], "tags": p.get("tags") or [], "idx": i}
              for i, p in enumerate(edited.get("points") or [])]
    rules = {k: {"min": int(v["min"]), "of": int(v["of"])} for k, v in (edited.get("tag_rules") or {}).items()}
    out["points"] = points
    out.pop("tag_rules", None)
    if rules:
        out["tag_rules"] = rules
    for p, e in zip(points, edited.get("points") or []):
        if e.get("gate"):
            p["gate"] = e["gate"]
    norm = pp.load_points(out)                               # validates; raises ProgPointError
    for p, n in zip(points, norm["points"]):
        p["conditions"], p["tags"] = n["conditions"], n["tags"]
        if n["gate"]:
            p["gate"] = n["gate"]
    return out


def save_points(path, edited, backup_dir, now):
    path, backup_dir = Path(path), Path(backup_dir)
    raw = load_raw(path) if path.is_file() else {}
    doc = build(raw, edited)
    if path.is_file():
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup_dir / f"{path.stem}-{now:%Y%m%dT%H%M%S}.json")
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return doc
