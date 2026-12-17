"""A portable, script-free waterfall rendered from local SDK envelopes."""

from html import escape


def panel(mode, run, spans, scale):
    root = next(s for s in spans if s["is_segment"])
    rows = []
    for s in sorted(spans, key=lambda row: row["start_timestamp"]):
        a = {k: v["value"] for k, v in s["attributes"].items()}
        start = 1000 * (s["start_timestamp"] - root["start_timestamp"])
        duration = 1000 * (s["end_timestamp"] - s["start_timestamp"])
        op = a["gen_ai.operation.name"]
        label = a.get("gen_ai.tool.name", op)
        detail = ""
        if op == "chat":
            label = f'chat {a["triage.turn"]}'
            detail = f'{a["gen_ai.usage.input_tokens"]:,} in'
        elif op == "execute_tool":
            detail = f'{a["triage.context_bytes"]:,} B'
        rows.append(f"""<div class="row {op}" title="Start {start:.1f} ms">
          <span>{escape(label)}</span><div class="track"><i style="left:{start/scale:.3%};
          width:{duration/scale:.3%}"></i></div><small>{duration:.0f} ms</small>
          <small>{detail}</small></div>""")
    return f"""<article><h3>{mode} &nbsp; / &nbsp; {run['latency_ms']:.0f} ms
        &nbsp; / &nbsp; {run['total_tokens']:,} tokens</h3>{''.join(rows)}
        <footer>{escape(run['decision']['cause'])} · {escape(run['decision']['release'])}
        · trace {escape(run['trace_id'])}</footer></article>"""


def render(report, spans):
    groups = {}
    for s in spans:
        groups.setdefault(s["trace_id"], []).append(s)
    sections = []
    results = report["results"]
    for idx, case in enumerate(next(iter(results.values()))["runs"]):
        runs = {mode: value["runs"][idx] for mode, value in results.items()}
        scale = max(r["latency_ms"] for r in runs.values()) * 1.01
        panels = "".join(panel(mode, r, groups[r["trace_id"]], scale) for mode, r in runs.items())
        sections.append(f"""<details {'open' if not idx else ''}>
            <summary>{escape(case['service'])} / {scale:.0f} ms scale</summary>{panels}</details>""")
    return """<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Incident triage | SDK span replay</title>
    <style>
    body{background:#101622;color:#e0ebf9;font:15px system-ui;margin:4vw auto;
      max-width:1050px;padding:0 18px}h1{letter-spacing:-1px;margin:8px 0}
    header,summary{color:#7ddcc6;letter-spacing:2px;text-transform:uppercase}
    summary{cursor:pointer;padding:16px 0;font-weight:bold}details{border-top:1px solid #344356;
      overflow:auto}article{background:#192334;margin:0 0 16px;padding:15px;min-width:635px}
    h3{margin:0 0 12px;text-transform:uppercase;font-size:14px;letter-spacing:1px}
    .row{display:grid;grid-template-columns:190px 1fr 66px 82px;align-items:center;
      font:13px/23px monospace}.row:hover{background:#2d3a50}
    .track{position:relative;height:10px;background:#263448}
    i{position:absolute;height:100%;background:#96a6c4;border-radius:2px;min-width:2px}
    .chat i{background:#ffbe72}.execute_tool i{background:#61d8c3}
    small{text-align:right;font-size:12px}footer,p{color:#b1bfd5}footer{font:12px monospace;
      margin-top:12px}header{font:bold 12px monospace}
    </style><header>LOCAL REPLAY · SENTRY SDK ENVELOPES</header>
    <h1>Incident triage</h1><p>""" + escape(report["model"]) + """ · Orange shows model calls
    and input tokens. Mint shows reads and bytes retained for the model.
    Each pair shares a clock scale. Hover a row for its start time.</p>""" + "".join(sections) + "</html>"
