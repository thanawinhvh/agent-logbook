"""agent-logbook viewer: generate a single self-contained HTML report that
compares one or more project logbook databases side by side — savings
metrics plus a searchable table of the actual stored memories.

Run:  agent-logbook-viewer path/to/logbook.db [more/logbook.db ...]
Or:   agent-logbook-viewer --dir /path/to/projects
"""

from __future__ import annotations

import argparse
import html
import sys
from pathlib import Path

from agent_logbook import db as memdb

METRIC_LABELS = [
    ("total", "total memories"),
    ("live", "live memories"),
    ("recall_count", "recalls"),
    ("avg_tokens_per_recall", "avg tokens / recall"),
    ("total_tokens_served", "total tokens served"),
    ("live_corpus_tokens", "live corpus tokens"),
    ("savings_ratio", "savings ratio"),
]


def discover_dbs(paths: list[str], search_dir: str | None) -> dict[str, str]:
    """Map a project label to a db file path, from explicit paths and/or a
    directory to search for known db locations: .agent-logbook/logbook.db
    (the current default, used by init for Cursor/Copilot and any new Claude
    Code setup), plus the older .claude/logbook.db and .claude/memory.db
    conventions still in use by existing projects."""
    found: dict[str, str] = {}

    def label_for(db_path: Path) -> str:
        if db_path.parent.name in (".claude", ".agent-logbook"):
            return db_path.parent.parent.name
        return db_path.stem

    for p in paths:
        path = Path(p)
        found[label_for(path)] = str(path)

    if search_dir:
        root = Path(search_dir)
        for pattern in ("**/.agent-logbook/logbook.db", "**/.claude/logbook.db", "**/.claude/memory.db"):
            for db_path in sorted(root.glob(pattern)):
                found.setdefault(label_for(db_path), str(db_path))

    return found


def collect(db_path: str) -> dict:
    conn = memdb.connect(db_path)
    stats = memdb.stats(conn)
    memories = [m.to_dict() for m in memdb.all_live(conn)]
    conn.close()
    return {"path": db_path, "stats": stats, "memories": memories}


def _fmt(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


def _bar_chart(labels: list[str], values: list[float], color: str, unit: str = "") -> str:
    width, bar_h, gap, left_pad, right_pad, top_pad = 640, 26, 10, 200, 90, 10
    n = len(labels)
    height = top_pad * 2 + max(n, 1) * (bar_h + gap)
    max_val = max(values) if values and max(values) > 0 else 1
    plot_w = width - left_pad - right_pad
    parts = [(f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img" '
               f'aria-label="Bar chart comparing {html.escape(unit or "values")} across projects">')]
    for i, (lab, val) in enumerate(zip(labels, values)):
        y = top_pad + i * (bar_h + gap)
        w = (val / max_val) * plot_w if max_val else 0
        parts.append(f'<text x="{left_pad - 10}" y="{y + bar_h / 2 + 4}" text-anchor="end" '
                      f'font-size="13" fill="#4A5C54">{html.escape(lab)}</text>')
        parts.append(f'<rect x="{left_pad}" y="{y}" width="{w:.1f}" height="{bar_h}" rx="4" fill="{color}"/>')
        parts.append(f'<text x="{left_pad + w + 8:.1f}" y="{y + bar_h / 2 + 4}" '
                      f'font-size="12" fill="#16211C">{_fmt(val)}{unit}</text>')
    parts.append("</svg>")
    return "".join(parts)


def render_html(projects: dict[str, dict]) -> str:
    labels = list(projects.keys())

    summary_rows = []
    for label, data in projects.items():
        s = data["stats"]
        cells = "".join(f"<td>{html.escape(_fmt(s.get(key)))}</td>" for key, _ in METRIC_LABELS)
        summary_rows.append(f"<tr><th>{html.escape(label)}</th>{cells}</tr>")
    summary_header = "".join(f"<th>{html.escape(title)}</th>" for _, title in METRIC_LABELS)

    savings_values = [(projects[lbl]["stats"].get("savings_ratio") or 0) for lbl in labels]
    served_values = [(projects[lbl]["stats"].get("total_tokens_served") or 0) for lbl in labels]
    corpus_values = [(projects[lbl]["stats"].get("live_corpus_tokens") or 0) for lbl in labels]

    savings_chart = _bar_chart(labels, savings_values, "#1F5D50", "×")
    served_chart = _bar_chart(labels, served_values, "#8C3F20", " tok")
    corpus_chart = _bar_chart(labels, corpus_values, "#1F5D50", " tok")

    project_sections = []
    for i, (label, data) in enumerate(projects.items()):
        rows = []
        for m in data["memories"]:
            rows.append(
                f'<tr class="mem-row" data-search="{html.escape((m["entity"] or "") + " " + m["content"]).lower()}">'
                f'<td>{html.escape(m["type"])}</td>'
                f'<td>{html.escape(m["entity"] or "—")}</td>'
                f'<td>{html.escape(m["content"])}</td>'
                f'<td>{_fmt(m["salience"])}</td>'
                f'<td>{html.escape(m["status"])}</td>'
                f"</tr>"
            )
        project_sections.append(f"""
<section class="project">
  <h2>{html.escape(label)} <span class="path">{html.escape(data["path"])}</span></h2>
  <input type="text" class="search" placeholder="Filter memories…" data-target="mem-table-{i}"
         oninput="filterTable(this)">
  <div class="tbl-wrap">
    <table id="mem-table-{i}">
      <tr><th>type</th><th>entity</th><th>content</th><th>salience</th><th>status</th></tr>
      {"".join(rows) if rows else '<tr><td colspan="5" class="empty">no live memories</td></tr>'}
    </table>
  </div>
</section>""")

    return f"""<!doctype html>
<html><head><meta charset="utf-8">
<title>agent-logbook viewer</title>
<style>
  body {{ font-family: -apple-system, "Segoe UI", sans-serif; color: #16211C; background: #EEF2F0;
         margin: 0; padding: 2rem 1.5rem 4rem; }}
  .wrap {{ max-width: 900px; margin: 0 auto; }}
  h1 {{ font-size: 1.7rem; margin: 0 0 0.3rem; }}
  .sub {{ color: #4A5C54; margin: 0 0 2rem; }}
  h2 {{ font-size: 1.15rem; margin: 0 0 0.6rem; }}
  h2 .path {{ font-family: ui-monospace, monospace; font-size: 0.75rem; color: #7C8B84; font-weight: normal; }}
  h3 {{ font-size: 0.95rem; color: #4A5C54; margin: 1.6rem 0 0.5rem; }}
  section {{ background: #fff; border: 0.5px solid #c3c2b7; border-radius: 10px;
             padding: 1.2rem 1.4rem; margin-bottom: 1.5rem; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; }}
  th, td {{ text-align: left; padding: 0.45rem 0.6rem; border-bottom: 0.5px solid #e1e0d9; vertical-align: top; }}
  th {{ font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.04em; color: #7C8B84; font-weight: 500; }}
  .tbl-wrap {{ overflow-x: auto; }}
  .summary th:first-child, .summary td:first-child {{ font-weight: 500; }}
  input.search {{ width: 100%; box-sizing: border-box; padding: 0.5rem 0.7rem; margin-bottom: 0.8rem;
                  border: 0.5px solid #c3c2b7; border-radius: 6px; font-size: 0.9rem; }}
  .empty {{ color: #7C8B84; font-style: italic; }}
  .mem-row.hidden {{ display: none; }}
</style></head>
<body><div class="wrap">
  <h1>agent-logbook viewer</h1>
  <p class="sub">Comparing {len(projects)} project{"s" if len(projects) != 1 else ""}</p>

  <section>
    <h2>Savings summary</h2>
    <div class="tbl-wrap">
      <table class="summary">
        <tr><th>project</th>{summary_header}</tr>
        {"".join(summary_rows)}
      </table>
    </div>
    <h3>Savings ratio (live corpus ÷ avg tokens per recall — higher is better)</h3>
    {savings_chart}
    <h3>Total tokens served by recall() (lifetime)</h3>
    {served_chart}
    <h3>Live corpus size (tokens)</h3>
    {corpus_chart}
  </section>

  {"".join(project_sections)}
</div>
<script>
function filterTable(input) {{
  var q = input.value.toLowerCase();
  var table = document.getElementById(input.dataset.target);
  var rows = table.querySelectorAll("tr.mem-row");
  rows.forEach(function(row) {{
    row.classList.toggle("hidden", q.length > 0 && row.dataset.search.indexOf(q) === -1);
  }});
}}
</script>
</body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate a local HTML report comparing agent-logbook databases across projects."
    )
    parser.add_argument("db_paths", nargs="*", help="Paths to one or more logbook.db files")
    parser.add_argument("--dir", help="Recursively discover .claude/logbook.db files under this directory")
    parser.add_argument("--out", default="agent-logbook-report.html", help="Output HTML file path")
    args = parser.parse_args()

    projects_paths = discover_dbs(args.db_paths, args.dir)
    if not projects_paths:
        parser.error("no databases found — pass one or more paths, or use --dir to search a folder")

    projects = {label: collect(path) for label, path in projects_paths.items()}
    out_path = Path(args.out)
    out_path.write_text(render_html(projects), encoding="utf-8")
    print(f"wrote {out_path} ({len(projects)} project(s): {', '.join(projects)})", file=sys.stderr)


if __name__ == "__main__":
    main()
