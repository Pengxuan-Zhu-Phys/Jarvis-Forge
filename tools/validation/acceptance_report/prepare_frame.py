"""Bind report metadata to the stock JarvisPLOT A4 frame. No body or style changes."""

import json
from importlib.resources import files
from pathlib import Path


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def field(text):
    if (
        not isinstance(text, str)
        or not text.strip()
        or any(c in text for c in "{}\r\n")
    ):
        raise ValueError(f"Expected a single-line field, got {text!r}")
    return text.strip()


def prepare(root):
    meta = load(root / "acceptance.json")
    source = files("jarvisplot") / "cards/report"
    frame = load(source / "a4-frame.json")
    frame.update(
        id="acceptance-a4", title=field(meta["title"]), subtitle=field(meta["record"])
    )
    folder = root / "frame"
    catalog = load(source / frame["components"])
    catalog["content"].update(layout=field(meta["result"]), paper=field(meta["scope"]))
    pages = Path(frame["components"]).parent
    for key, name in catalog["formats"].items():
        component = load(source / str(pages / name))
        if key == "footer":
            cells = component["style"]["children"]
            if len(meta["footer"]) != len(cells) - 1:
                raise ValueError(
                    f"Expected {len(cells) - 1} metadata fields before the automatic page count"
                )
            frame["footer"] = []
            for slot, entry in zip(cells[:-1], meta["footer"], strict=True):
                slot["field"] = field(entry["id"])
                slot["value"] = field(entry["value"])
                frame["footer"].append(
                    dict(id=slot["field"], label=field(entry["label"]))
                )
            frame["footer"].append(dict(id="page", label="PAGE"))
            cells[-1].update(field="page", value="{page} of {total}")
        write(folder / pages / name, component)
    write(folder / frame["components"], catalog)
    write(folder / "a4-frame.json", frame)


if __name__ == "__main__":
    prepare(Path(__file__).resolve().parent)
