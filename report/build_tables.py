"""Build LaTeX tables directly from the grader and trajectory-analysis outputs."""

import argparse
import csv
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def value(v, digits=0):
    return "---" if v is None else f"{v:,.{digits}f}"


def table(rows, columns):
    return "\\begin{tabular}{" + columns + "}\n\\hline\n" + (
        " \\\\\n").join(" & ".join(map(str, r)) for r in rows) + " \\\\\hline\n\\end{tabular}"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--analysis", type=Path, required=True)
    p.add_argument("--results", type=Path, default=ROOT / "results")
    p.add_argument("--out", type=Path, default=ROOT / "report" / "tables.tex")
    args = p.parse_args()
    summary = json.loads((args.analysis / "summary.json").read_text())
    with (args.analysis / "runs.csv").open(encoding="utf-8", newline="") as file:
        detail = list(csv.DictReader(file))
    scores = [["Arm", "Graded", "Solved", "Pass@1", "Steps$^a$"]]
    costs = [["Arm", "Prompt", "Output", "Actions", "Seconds$^b$"]]
    for arm, name in (("baseline-16k", "16K"), ("baseline-32k", "32K"),
                      ("intervention-16k", "16K + proxy")):
        row = summary[arm]["all"]
        rate = "---" if row["pass_at_1"] is None else value(row["pass_at_1"]*100, 1) + r"\%"
        scores.append([name, f"{row['graded']}/{row['planned']}", row["resolved"], rate,
                       value(row["mean_steps_resolved"], 1)])
        costs.append([name, value(row["total_prompt_tokens"]), value(row["total_completion_tokens"]),
                      value(row["mean_steps"], 1), value(row["mean_wall_seconds"], 1)])
    controls = [["PR", "Failing on base", "Passing on gold", "Gold failures"]]
    for file in sorted((args.results / "controls").glob("*/grade.json")):
        row = json.loads(file.read_text())
        counts = row.get("counts", {})
        if row["status"] == "controls_validated":
            controls.append([row["instance_id"].split("-")[-1], counts["base"]["failure"],
                             counts["gold"]["pass"], counts["gold"].get("failure", 0)])
    cases = [["Issue", "Calls adapted", "Actions", "Patch (B)", "Solved"]]
    for row in detail:
        if row["arm"] != "intervention-16k":
            continue
        key = row["instance_id"]
        name = key.replace("django__django-", "Django ").replace("sympy__sympy-", "SymPy ")
        name = name.replace("psf__requests-", "Requests ").replace("click-", "Click ")
        patch = args.results / row["arm"] / key / "candidate.patch"
        cases.append([name, row["proxy_repairs"] or "---", row["steps"] or "---",
                      value(patch.stat().st_size) if patch.is_file() else "---",
                      {"True": "yes", "False": "no"}.get(row["resolved"], "---")])
    content = "\n".join("\\newcommand{\\" + macro + "}{" + table(rows, layout) + "}\n"
                        for macro, rows, layout in (("scoretable", scores, "lrrrr"),
                                                    ("costtable", costs, "lrrrr"),
                                                    ("controltable", controls, "rrrr"),
                                                    ("casetable", cases, "lrrrr")))
    args.out.write_text(content, encoding="utf-8")


if __name__ == "__main__":
    main()
