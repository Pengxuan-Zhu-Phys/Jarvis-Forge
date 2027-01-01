"""Small, data-only vector panels for Jarvis-PLOT's publication_pdf source."""
from __future__ import annotations

import math

from ..storage import ForgeError


def render(series, destination):
    try:
        from matplotlib.figure import Figure
        from matplotlib import rc_context
    except ImportError as exc:
        raise ForgeError("This report's vector panels require Matplotlib in the report environment.") from exc
    if (len({len(v) for v in series.values()}) != 1 or not series["x"] or
            any(type(x) not in (int, float) or not math.isfinite(x) for col in series.values() for x in col)):
        raise ForgeError("Expected aligned finite measurements in each panel.")
    navy, green, gold = "#153D60", "#087964", "#B25E16"
    with rc_context({"font.size": 8, "pdf.fonttype": 42, "axes.labelcolor": navy, "text.color": navy,
                     "xtick.color": navy, "ytick.color": navy, "text.usetex": False}):
        # 12 columns and 36 cells in the Forge A4 report frame.
        fig = Figure(figsize=(513 / 72, 195 / 72))
        left, center, right = fig.subplots(1, 3)
        fig.subplots_adjust(left=.068, right=.978, bottom=.22, top=.79, wspace=.48)
        for ax, title in zip((left, center, right), ("Coordinates", "Agreement", "Absolute error")):
            ax.set_title(title, fontsize=10, fontweight="bold", pad=13)
            ax.spines[["top", "right"]].set_visible(False)
            ax.spines[["bottom", "left"]].set_color("#A6B9CA")
            ax.grid(color="#E3EAF0", linewidth=.6)
            ax.set_axisbelow(True)
            ax.tick_params(length=2, labelsize=7)
            ax.locator_params(nbins=3)
        left.scatter(series["x"], series["y"], color=green, s=22)
        left.set(xlabel="x", ylabel="y")
        left.set_aspect("equal", adjustable="datalim")
        values = series["expected"] + series["actual"]
        line = [min(values), max(values)]
        center.plot(line, line, color=navy, lw=1, ls="--")
        center.scatter(series["expected"], series["actual"], s=27, facecolor="white", edgecolor=green)
        center.set(xlabel="Standard", ylabel="Observed")
        right.scatter(range(1, len(series["error"]) + 1), series["error"], color=gold, s=19)
        right.set_xlabel("Sample index")
        if not any(series["error"]):
            right.set_ylim(-0.1, 1)
            right.set_yticks([0])
            right.text(.5, .61, "All zero", color=gold, transform=right.transAxes, ha="center")
        fig.savefig(destination, format="pdf", metadata={"CreationDate": None})


def render_comparison(rows, destination):
    """Use the existing report panel for ordered, like-for-like SR comparisons."""
    try:
        from matplotlib.figure import Figure
        from matplotlib import rc_context
    except ImportError as exc:
        raise ForgeError("Install Matplotlib in the report environment for vector panels.") from exc
    with rc_context({"pdf.fonttype": 42, "font.size": 9, "text.usetex": False}):
        fig = Figure(figsize=(513 / 72, 195 / 72), layout="constrained")
        axis = fig.subplots()
        indices = list(range(1, len(rows) + 1))
        for offset, label, color, marker, values, errors in (
            (-.09, "Simulation", "#087964", "o", [r["actual"] for r in rows],
             [r["error"] for r in rows]),
            (.09, "Reference", "#153D60", "s", [r["reference"]["value"] for r in rows],
             [r["reference"].get("uncertainty", 0) for r in rows]),
        ):
            axis.errorbar([x + offset for x in indices], values, yerr=errors, label=label,
                          fmt=marker, ms=5, color=color, capsize=3)
        axis.set(xticks=indices, xlim=(.5, len(rows) + .5), ylabel="Events")
        axis.spines[["top", "right"]].set_visible(False)
        axis.grid(axis="y", color="#DEE8EC")
        axis.set_axisbelow(True)
        axis.legend(loc="lower center", bbox_to_anchor=(.5, 1.), ncol=2, frameon=False)
        fig.savefig(destination, format="pdf", metadata={"CreationDate": None})
