import argparse
import csv
import json
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib.lines import Line2D


HERE = Path(__file__).resolve().parent
RANK_COLORS = ("#3973B8", "#098271", "#C5541D")
METHOD_COLORS = (
    "#345789", "#643AA2", "#926436", "#007E86", "#3F6E37", "#B14468", "#BF5227", "#33705F"
)
METHOD_LABELS = {
    "rex": "Revised REX",
    "rex_cusum": "CUSUM",
    "rex_integral": "Integral",
    "rex_confirmed": "Confirmed",
    "rex_periodic": "Periodic",
    "omnilearn": "OmniLearn",
    "lbb": "LBB",
    "v6": "NGDS v6",
}


def read_journals(start, end, world_size):
    journals = []
    for rank in range(world_size):
        path = HERE / "data" / f"rank-{rank}.jsonl"
        with path.open(encoding="utf-8") as file:
            rows = [json.loads(line) for line in file]
        journals.append([row for row in rows if start <= row["step"] <= end])
    return journals


def read_events(results, summary, start, end):
    events = {
        name: {"proposals": [], "no_change": [], "profile_search": []}
        for name in summary["calculators"]
    }
    with (results / "decisions.csv").open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            step = int(row["step"])
            if not start <= step <= end:
                continue
            if row["decision"] == "NEW_COMPOSITION":
                event = events[row["calculator"]]
                event["proposals"].append(step)
                if "v6_profile_search" in json.loads(row["trigger_reasons"]):
                    event["profile_search"].append(step)
            elif row["decision"] == "NO_CHANGE":
                events[row["calculator"]]["no_change"].append(step)
    for name, event in events.items():
        focus = summary["calculators"][name]["focus"]
        first = min(event["proposals"], default=None)
        if len(event["proposals"]) != focus["proposals"] or first != focus["first_proposal_step"]:
            raise ValueError(f"CSV and summary disagree for {name}")
    return events


def plot_work(axis, journals):
    for rank, rows in enumerate(journals):
        color = RANK_COLORS[rank % len(RANK_COLORS)]
        steps = [row["step"] for row in rows]
        times = [row["local_work_seconds"] * 1000 for row in rows]
        filtered = [median(times[max(0, i - 4) : i + 5]) for i in range(len(times))]
        sizes = {row["local_batch_size"] for row in rows}
        label = f"Rank {rank} · median {median(times):.1f} ms"
        if len(sizes) == 1:
            label += f" · batch {next(iter(sizes))}"
        axis.plot(steps, times, color=color, alpha=0.18, linewidth=0.7)
        axis.plot(steps, filtered, color=color, linewidth=1.8, label=label)
    axis.set_title("Recorded worker time", loc="left", fontweight="bold", pad=12)
    axis.set_ylabel("Local work (ms)")
    axis.grid(axis="y", color="#e5e9ef", linewidth=0.8)
    axis.legend(loc="upper right", edgecolor="none", framealpha=0.95, fontsize=9)


def plot_decisions(axis, events):
    axis.set_title("Batch proposals by Calculator", loc="left", fontweight="bold", pad=12)
    show_no_change = any(event["no_change"] for event in events.values())
    for index, (name, event) in enumerate(events.items()):
        color = METHOD_COLORS[index % len(METHOD_COLORS)]
        proposals = event["proposals"]
        first = min(proposals, default=None)
        later = [step for step in proposals if step != first]
        if index % 2 == 0:
            axis.axhspan(index - 0.5, index + 0.5, color="#f2f5fa", linewidth=0)
        axis.scatter(
            event["no_change"],
            [index] * len(event["no_change"]),
            marker="|",
            color="#959fab",
            linewidths=0.8,
            zorder=2,
        )
        axis.scatter(
            later,
            [index] * len(later),
            marker="|",
            color=color,
            s=106,
            linewidths=1.4,
            zorder=3,
        )
        if first is not None:
            axis.scatter(first, index, color=color, edgecolors="white", s=40, zorder=4)
        if event["profile_search"]:
            axis.scatter(
                min(event["profile_search"]), index, color="#d17335",
                marker="D", edgecolors="white", s=43, zorder=5,
            )
        axis.text(
            1.04,
            index,
            str(first) if first is not None else "—",
            transform=axis.get_yaxis_transform(),
            va="center",
        )
        axis.text(
            1.18,
            index,
            str(len(proposals)),
            transform=axis.get_yaxis_transform(),
            va="center",
            fontweight="bold",
        )

    for x, label in ((1.04, "First step"), (1.18, "Count")):
        axis.text(x, 1.04, label, transform=axis.transAxes, fontsize=9, fontweight="bold")
    axis.set_yticks(
        range(len(events)),
        [METHOD_LABELS.get(name, name) for name in events],
    )
    axis.set_ylim(len(events) - 0.5, -0.5)
    axis.set_xlabel("Recorded global step")
    axis.tick_params(axis="y", length=0, pad=10)
    markers = [
        Line2D([], [], marker="o", linestyle="none", color="#345789", label="First proposal"),
        Line2D([], [], marker="|", linestyle="none", color="#345789", label="Later proposal"),
    ]
    if any(event["profile_search"] for event in events.values()):
        markers.append(
            Line2D([], [], marker="D", linestyle="none", color="#d17335", label="v6 first profile search")
        )
    if show_no_change:
        markers.append(
            Line2D([], [], marker="|", linestyle="none", color="#959fab", label="Trigger without a new batch")
        )
    axis.legend(
        handles=markers,
        loc="upper left",
        bbox_to_anchor=(0, -0.23),
        ncol=len(markers),
        frameon=False,
        fontsize=9,
    )


def main():
    parser = argparse.ArgumentParser(description="Plot the recorded batch allocation replay results.")
    parser.add_argument("--results", type=Path, default=HERE / "results")
    args = parser.parse_args()
    summary = json.loads((args.results / "summary.json").read_text(encoding="utf-8"))
    metadata = json.loads((HERE / "data" / "metadata.json").read_text(encoding="utf-8"))
    start, end = summary["focus"]["steps_inclusive"]
    journals = read_journals(start, end, metadata["source"]["world_size"])
    events = read_events(args.results, summary, start, end)

    plt.rcParams.update({"font.size": 11, "text.color": "#243449", "axes.labelcolor": "#243449"})
    fig, (work, decisions) = plt.subplots(
        2,
        1,
        sharex=True,
        figsize=(12, 7.3 + 0.34 * max(0, len(events) - 5)),
        gridspec_kw={"height_ratios": [1.15, len(events) / 5]},
    )
    fig.subplots_adjust(left=0.16, right=0.81, top=0.82, bottom=0.19, hspace=0.38)
    fig.text(0.16, 0.934, "Batch allocation replay · worker time and proposals", fontsize=19, fontweight="bold")
    fig.text(
        0.16,
        0.89,
        f"Steps {start}–{end}   |   Global batch {summary['global_batch_size']}   |   "
        f"Source {summary['source_run']}",
        fontsize=10,
        color="#526173",
    )
    plot_work(work, journals)
    plot_decisions(decisions, events)
    for axis in (work, decisions):
        axis.set_xlim(start - 0.5, end + 0.5)
        axis.spines[["top", "right", "left"]].set_visible(False)
        axis.spines["bottom"].set_color("#bdc7d3")
        axis.tick_params(colors="#526173")
    fig.text(
        0.16,
        0.055,
        "Faint lines show raw observations. Solid lines show a 9-step rolling median.",
        fontsize=9,
        color="#526173",
    )
    fig.text(
        0.16,
        0.034,
        "The replay uses the recorded allocation at every step. The marks show decisions to propose a change.",
        fontsize=9,
        color="#526173",
    )
    path = args.results / "replay_timeline.png"
    fig.savefig(path, dpi=170, facecolor="white")
    plt.close(fig)
    print(path)


if __name__ == "__main__":
    main()
