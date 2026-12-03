"""Draw the four figures used in the paper.

    python -m pip install matplotlib
    python paper/draw_figures.py

Writes the images to paper/figures/. The numbers come from the study's
published results and are listed at the bottom of this file.

One look for all four: black text, grey for secondary text and outlines, and
a single blue for the marks that carry the point.
"""
from pathlib import Path

from matplotlib import pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch

INK = "#1a1a1a"        # text
MUTED = "#6b6b6b"      # secondary text and arrows
LINE = "#b5b5b5"       # box outlines
SURFACE = "#ffffff"
BLUE = "#257de0"       # the one accent colour
TINT = "#eaf2fd"       # light blue fill for a highlighted box
WIDTH = 7.6            # inches; every figure is the same width

plt.rcParams.update({
    "figure.dpi": 100,
    "savefig.dpi": 200,
    "figure.facecolor": SURFACE,
    "axes.facecolor": SURFACE,
    "font.family": "sans-serif",
    "font.sans-serif": ["Arial", "Helvetica", "DejaVu Sans"],
    "font.size": 10,
    "text.color": INK,
})


def _canvas(height):
    """A blank drawing area measured in inches, so boxes keep their shape."""
    fig, ax = plt.subplots(figsize=(WIDTH, height))
    ax.set_xlim(0, WIDTH)
    ax.set_ylim(0, height)
    ax.set_aspect("equal")
    ax.axis("off")
    fig.subplots_adjust(left=0, right=1, top=1, bottom=0)
    return fig, ax


def _box(ax, x, y, width, height, title, body, highlight=False):
    ax.add_patch(FancyBboxPatch(
        (x, y), width, height, boxstyle="round,pad=0,rounding_size=0.07",
        facecolor=TINT if highlight else SURFACE,
        edgecolor=BLUE if highlight else LINE, linewidth=1.4 if highlight else 1.0))
    ax.text(x + width / 2, y + height - 0.27, title, ha="center", va="center",
            fontsize=11, fontweight="bold")
    ax.text(x + width / 2, y + (height - 0.42) / 2, body, ha="center", va="center",
            fontsize=9.5, linespacing=1.3)


def _arrow(ax, start, end, curve=0.0, color=MUTED):
    ax.add_patch(FancyArrowPatch(
        start, end, arrowstyle="-|>", mutation_scale=10, linewidth=1.2, color=color,
        connectionstyle=f"arc3,rad={curve}", shrinkA=0, shrinkB=0))


def _row_of_boxes(ax, steps, base, box_h):
    """Draw the steps left to right with arrows between them; return each box's left edge."""
    gap = 0.25
    box_w = (WIDTH - 0.1 - gap * (len(steps) - 1)) / len(steps)
    lefts = [0.05 + index * (box_w + gap) for index in range(len(steps))]
    for index, (x, (title, body, highlight)) in enumerate(zip(lefts, steps)):
        _box(ax, x, base, box_w, box_h, title, body, highlight)
        if index:
            _arrow(ax, (x - gap + 0.03, base + box_h / 2), (x - 0.03, base + box_h / 2))
    return lefts, box_w


def pipeline_flow():
    """Figure 1: the five steps one paper goes through."""
    steps = [
        ("1  Parse", "PDF into\npassages", False),
        ("2  Select", "Jev scores\neach passage", True),
        ("3  Extract", "one request\nper section", True),
        ("4  Check", "code checks,\nthen inclusion", False),
        ("5  Deliver", "Excel\nworkbook", False),
    ]
    requests = ["no request", "15 requests", "up to 15 requests", "code + 1 request", "no request"]
    base, box_h = 0.95, 1.15
    fig, ax = _canvas(2.4)
    lefts, box_w = _row_of_boxes(ax, steps, base, box_h)
    for x, note in zip(lefts, requests):
        ax.text(x + box_w / 2, base - 0.22, note, ha="center", va="center",
                fontsize=9, color=MUTED)
    for x, highlight, label in [(0.05, True, "sends requests to a hosted model"),
                                (2.75, False, "runs on your own machine")]:
        ax.add_patch(FancyBboxPatch(
            (x, 0.17), 0.24, 0.16, boxstyle="round,pad=0,rounding_size=0.03",
            facecolor=TINT if highlight else SURFACE,
            edgecolor=BLUE if highlight else LINE, linewidth=1.4 if highlight else 1.0))
        ax.text(x + 0.34, 0.25, label, ha="left", va="center", fontsize=9, color=MUTED)
    return fig


def golden_loop():
    """Figure 2: how the Golden Data Set turns reviewer decisions into rules."""
    steps = [
        ("Ground truth", "about 30 papers\nextracted or\nchecked by hand", False),
        ("Rules", "define the fields,\nwrite or revise\ntheir rules", False),
        ("Test run", "run those papers\nthrough the\npipeline", False),
        ("Compare", "answers against\nthe Golden\nData Set", False),
        ("Full run", "the remaining\npapers", False),
    ]
    base, box_h = 1.05, 1.3
    fig, ax = _canvas(2.9)
    lefts, box_w = _row_of_boxes(ax, steps, base, box_h)
    ax.text(lefts[0] + box_w / 2, base + box_h + 0.2, "the Golden Data Set", ha="center",
            va="center", fontsize=9, color=MUTED)
    ax.text(lefts[4] - 0.125, base + box_h + 0.2, "when consistent", ha="center", va="center",
            fontsize=9, color=MUTED)
    # The return path: a mismatch sends the work back to the rules.
    _arrow(ax, (lefts[3] + box_w / 2, base - 0.04), (lefts[1] + box_w / 2, base - 0.04),
           curve=-0.35, color=BLUE)
    ax.text((lefts[1] + lefts[3] + box_w) / 2, 0.2, "on a mismatch, revise and run again",
            ha="center", va="center", fontsize=9.5)
    return fig


def _bare_axes(ax):
    ax.set_xticks([])
    ax.tick_params(length=0)
    for side in ("top", "right", "bottom", "left"):
        ax.spines[side].set_visible(False)


def packet_share(shares, overall):
    """Figure 3: median share of a paper's text sent to extraction, by section."""
    rows = sorted(shares.items(), key=lambda item: item[1])
    labels = [name for name, _ in rows]
    values = [value for _, value in rows]
    fig, ax = plt.subplots(figsize=(WIDTH, 5.3))
    ax.barh(labels, values, height=0.5, color=BLUE)
    for position, value in enumerate(values):
        ax.text(value + 1, position, f"{value:.1f}%", ha="left", va="center", fontsize=10)
    ax.set_xlim(0, 80)
    ax.set_ylim(-0.6, len(rows) - 0.4)
    _bare_axes(ax)
    ax.tick_params(axis="y", labelsize=10, pad=6)
    fig.text(0.02, 0.955, "How much of each paper Jev passed to extraction", ha="left",
             va="center", fontsize=12.5, fontweight="bold")
    fig.text(0.02, 0.905, f"Median share of a paper's text, by section. All sections together: {overall}%",
             ha="left", va="center", fontsize=10, color=MUTED)
    fig.subplots_adjust(left=0.36, right=0.98, top=0.87, bottom=0.02)
    return fig


def section_calls(outcomes, total):
    """Figure 4: what happened to the section extractions that needed handling."""
    handled = sum(outcomes.values())
    fig, ax = plt.subplots(figsize=(WIDTH, 2.9))
    for row, (label, count) in enumerate(outcomes.items()):
        y = -row
        ax.text(0, y + 0.3, label, ha="left", va="center", fontsize=10)
        ax.barh(y, count, height=0.2, color=BLUE)
        ax.text(count + handled * 0.012, y, f"{count}", ha="left", va="center",
                fontsize=10, fontweight="bold")
    ax.set_xlim(0, handled * 0.75)
    ax.set_ylim(-len(outcomes) + 0.7, 0.55)
    ax.set_yticks([])
    _bare_axes(ax)
    fig.text(0.02, 0.92, f"What happened to the {handled} section extractions that needed handling",
             ha="left", va="center", fontsize=12.5, fontweight="bold")
    fig.text(0.02, 0.83, f"Out of {total:,}: 15 sections in each of 464 paper runs",
             ha="left", va="center", fontsize=10, color=MUTED)
    fig.subplots_adjust(left=0.02, right=0.98, top=0.74, bottom=0.03)
    return fig


MEDIAN_SHARE = {  # percent of the paper's parsed text, median across papers
    "Study characteristics": 69.8,
    "Meditation group": 52.6,
    "Neural measures": 49.4,
    "Psychological measures": 45.6,
    "Other study information": 43.4,
    "Control group": 41.8,
    "Biological measures": 41.5,
    "Participant characteristics": 41.0,
    "Meditation intervention": 37.9,
    "Comparator condition": 32.4,
    "Baseline and moderator measures": 31.8,
    "Comparator group 1": 31.6,
    "Comparator group 2": 30.5,
    "Control condition": 24.9,
    "Phenomenological assessment": 23.7,
}
OUTCOMES = {
    "Recovered automatically during the run": 138,
    "Left blank fields, filled later by Claude": 51,
    "Belonged to runs that were later replaced": 42,
}


def main():
    folder = Path(__file__).parent / "figures"
    folder.mkdir(exist_ok=True)
    drawings = {
        "fig1_pipeline_steps.png": pipeline_flow(),
        "fig2_golden_data_set_loop.png": golden_loop(),
        "fig3_text_sent_by_section.png": packet_share(MEDIAN_SHARE, overall=40.9),
        "fig4_section_extraction_outcomes.png": section_calls(OUTCOMES, total=6960),
    }
    for name, fig in drawings.items():
        fig.savefig(folder / name, facecolor=SURFACE)
        plt.close(fig)
        print(f"wrote {name}")


if __name__ == "__main__":
    main()
