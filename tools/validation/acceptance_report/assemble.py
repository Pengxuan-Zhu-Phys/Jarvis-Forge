"""Attach clickable navigation to the native JarvisPLOT sheets and verify destinations."""

import json
import os
from pathlib import Path

import fitz


def load(f):
    return json.loads(Path(f).read_text())


def finish(kind, nav, deck, links):
    pdf = fitz.open()
    for chunk in deck:
        with fitz.open(chunk.with_name(chunk.stem + "-" + kind + ".pdf")) as part:
            pdf.insert_pdf(part, links=False, annots=False)
    if len(pdf) != len(nav):
        raise ValueError("Unexpected number of sheets")
    toc = []
    for i, info in enumerate(nav):
        if info["kind"] == "case":
            toc.append([2, info["title"], i + 1])
        elif info["kind"] == "overview" or info["group"] != nav[i - 1].get("group"):
            toc.append([1, info["title"], i + 1])
        p = pdf[i]
        for x, y, w, h, n in links[i]:
            p.insert_link(
                dict(
                    kind=fitz.LINK_GOTO,
                    **{"from": fitz.Rect(x, y, x + w, y + h)},
                    page=n - 1,
                    to=fitz.Point(0, 0),
                )
            )
    pdf.set_toc(toc, collapse=1)
    pdf.set_metadata(
        {
            "title": load("acceptance.json")["title"],
            "author": "Jarvis-HEP",
            "subject": "Full acceptance suite",
            "creator": "JarvisPLOT",
        }
    )
    path = "Jarvis-HEP-Acceptance" + ("" if kind == "Print" else "-Design") + ".pdf"
    pdf.save(path, garbage=1, deflate=True)
    pdf.close()
    with fitz.open(path) as check:
        assert check.get_toc() == toc
        for k, item in enumerate(nav):
            p = check[k]
            expected = [row[-1] for row in links[k]]
            found = [link["page"] + 1 for link in p.get_links()]
            assert expected == found, (k, expected, found)
            if kind == "Print":
                text = " ".join(p.get_text().split())
                assert f"{k + 1:02} of {len(nav)}" in text, (k, text[-130:])
                if item["kind"] == "case":
                    assert (
                        item["number"] + " " in text and item["status"].upper() in text
                    )
        print(
            path,
            len(check),
            "pages",
            len(toc),
            "bookmarks",
            sum(map(len, links)),
            "links",
            flush=True,
        )


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    nav = load("navigation.json")
    deck = sorted(Path("segments").glob("*.json"))
    links = [a for chunk in deck for a in load(chunk)]
    assert len(nav) == len(links)
    for mode in ("Print", "Design"):
        finish(mode, nav, deck, links)
