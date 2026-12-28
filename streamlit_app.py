"""Local Streamlit entry point for the CloudRCA incident dashboard."""

from __future__ import annotations

import html
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Literal, cast

import streamlit as st
from cloudrca_backend.api import Artifact, Dataset, Job, Page
from cloudrca_backend.dashboard import (
    BackendClient,
    BackendClientError,
    DashboardSettings,
    agent_walkthrough,
    display_label,
    incident_evidence,
    incident_summary,
    job_run_summary,
    layer_state,
)

SAMPLE_DATASET = Path(__file__).parent / "config" / "samples" / "redis_vm_cpu_incident.jsonl"
LAYERS = (("Application", "application"), ("Database", "database"), ("VM", "vm_guest_os"), ("Hypervisor", "host_hypervisor"))
PIPELINE_STEPS = (
    ("Upload", "JSON or JSONL logs and metrics"),
    ("Group", "Events are cleaned and grouped into incidents"),
    ("Specialists", "Database, VM and hypervisor agents read the evidence"),
    ("Correlate", "Signals from each layer are linked in time"),
    ("Report", "The main RCA agent names a root cause and cites evidence IDs"),
)
STYLE = """
<style>
@import url("https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap");
/* Operator console: flat panels, thin borders, one blue accent; red, amber and green carry meaning only */
:root {
  --bg: #0e1013; --panel: #15181d; --panel-2: #1b1f25; --line: #262b33; --line-2: #333944;
  --ink: #e6e9ee; --text: #c3c9d2; --muted: #858d99; --accent: #6ea8fe; --accent-soft: rgba(110, 168, 254, .12);
  --ok: #3fb27f; --ok-soft: rgba(63, 178, 127, .12); --bad: #e5534b; --bad-soft: rgba(229, 83, 75, .12);
  --warn: #d29922; --warn-soft: rgba(210, 153, 34, .12); --brand: var(--accent); --mono: "JetBrains Mono", ui-monospace, Menlo, monospace;
}
html, body, [class*="css"], .stMarkdown, .stText, button, input, textarea {font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;}
.stApp {background: var(--bg);}
#MainMenu, footer, [data-testid="stDecoration"] {display: none;}
header[data-testid="stHeader"] {background: transparent;}
.block-container {padding-top: 1.8rem; max-width: 1200px;}
h1, h2, h3 {color: var(--ink); letter-spacing: -.01em; font-weight: 600;}
h3 {font-size: 1.05rem !important; text-transform: none;}
p, li {color: var(--text);}
[data-testid="stCaptionContainer"] p {color: var(--muted);}
[data-testid="stAlert"] {border-radius: 6px;}

/* Widgets */
.stButton button, .stDownloadButton button {border-radius: 6px; font-weight: 500; border: 1px solid var(--line-2); background: var(--panel-2); color: var(--ink);}
.stButton button:hover, .stDownloadButton button:hover {border-color: var(--accent); color: var(--ink);}
button[data-testid="stBaseButton-primary"] {background: var(--accent); border-color: var(--accent); color: #0b1220;}
button[data-testid="stBaseButton-primary"]:hover {background: #8ab9ff; border-color: #8ab9ff; color: #0b1220;}
button[data-testid="stBaseButton-primary"] p {color: #0b1220; font-weight: 600;}
[data-testid="stFileUploaderDropzone"] {background: var(--panel-2); border: 1px dashed var(--line-2); border-radius: 6px;}
[data-baseweb="select"] > div {border-radius: 6px; background: var(--panel-2); border-color: var(--line-2);}
[data-testid="stExpander"] details {border: 1px solid var(--line); border-radius: 6px; background: var(--panel);}
[data-testid="stVerticalBlockBorderWrapper"] {border-radius: 6px;}
div[data-testid="stVerticalBlockBorderWrapper"]:has(.option-title) {background: var(--panel); border-color: var(--line);}
.option-title {font-weight: 600; color: var(--ink); font-size: 1rem; margin-bottom: .15rem;}
.option-text {color: var(--muted); font-size: .88rem; margin-bottom: .6rem;}
@media (prefers-reduced-motion: no-preference) {.pulse {animation: pulse 1.6s ease-in-out infinite;}}
@keyframes pulse {0%, 100% {opacity: 1;} 50% {opacity: .45;}}

/* Sidebar */
section[data-testid="stSidebar"] {background: #0b0d10; border-right: 1px solid var(--line);}
section[data-testid="stSidebar"] * {color: #9aa3af;}
section[data-testid="stSidebar"] [role="radiogroup"] {gap: .1rem;}
section[data-testid="stSidebar"] [role="radiogroup"] label {width: 100%; padding: .5rem .75rem; border-radius: 6px; margin: 0; border-left: 2px solid transparent;}
section[data-testid="stSidebar"] [role="radiogroup"] label:hover {background: #15181d;}
section[data-testid="stSidebar"] [role="radiogroup"] label[data-selected="true"] {background: #171b21; border-left-color: var(--accent); border-radius: 0 6px 6px 0;}
section[data-testid="stSidebar"] [role="radiogroup"] label[data-selected="true"] * {color: #fff; font-weight: 600;}
section[data-testid="stSidebar"] [data-testid="stRadioOption"] > div > div:first-child:not([data-testid]) {display: none;}
section[data-testid="stSidebar"] [data-testid="stRadioOption"] p {font-size: .92rem; display: flex; align-items: center;}
section[data-testid="stSidebar"] [data-testid="stRadioOption"] p::before {content: ""; width: 1rem; height: 1rem; margin-right: .65rem;
  background: currentColor; -webkit-mask: var(--icon) no-repeat center / contain; mask: var(--icon) no-repeat center / contain; flex: none;}
section[data-testid="stSidebar"] [role="radiogroup"] > div:nth-child(1) {--icon: url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><rect x='3' y='3' width='7' height='7' rx='1.5'/><rect x='14' y='3' width='7' height='7' rx='1.5'/><rect x='3' y='14' width='7' height='7' rx='1.5'/><rect x='14' y='14' width='7' height='7' rx='1.5'/></svg>");}
section[data-testid="stSidebar"] [role="radiogroup"] > div:nth-child(2) {--icon: url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><path d='M12 15V4M7.5 8.5 12 4l4.5 4.5M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3'/></svg>");}
section[data-testid="stSidebar"] [role="radiogroup"] > div:nth-child(3) {--icon: url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><path d='M10.3 3.9 2.4 18a2 2 0 0 0 1.7 3h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0zM12 9v4M12 17h.01'/></svg>");}
section[data-testid="stSidebar"] [role="radiogroup"] > div:nth-child(4) {--icon: url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><circle cx='11' cy='11' r='7'/><path d='m20 20-3.5-3.5M8 11h6M11 8v6'/></svg>");}
section[data-testid="stSidebar"] .stButton button {background: transparent;}
.side-status {display: flex; align-items: center; gap: .5rem; font-size: .8rem; margin: 1.1rem 0 .5rem 0; font-family: var(--mono);}
.side-status i {width: .45rem; height: .45rem; border-radius: 50%; background: var(--ok); display: inline-block;}
.brand {display: flex; align-items: center; gap: .6rem; margin: .1rem 0 .25rem 0;}
.brand b {color: #fff; font-size: 1.1rem; font-weight: 700; letter-spacing: -.01em;}
.brand-sub {color: #6b7280 !important; font-size: .78rem; margin: 0 0 1.3rem 0;}

/* Page header */
.rca-head {padding-bottom: .9rem; margin-bottom: 1.2rem; border-bottom: 1px solid var(--line);}
.rca-head .eyebrow, .eyebrow {font-family: var(--mono); font-size: .7rem; letter-spacing: .08em; text-transform: uppercase; color: var(--muted);}
.rca-head h1 {font-size: 1.6rem; color: #fff; margin: .15rem 0 .2rem 0; padding: 0; font-weight: 600;}
.rca-head p {color: var(--muted); margin: 0; font-size: .95rem;}

/* Status strip */
.strip {display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); border: 1px solid var(--line); border-radius: 6px; background: var(--panel); margin-bottom: 1.4rem;}
.strip > div {padding: .8rem 1rem; border-right: 1px solid var(--line);} .strip > div:last-child {border-right: none;}
.strip small {display: block; color: var(--muted); font-size: .72rem; text-transform: uppercase; letter-spacing: .06em;}
.strip b {display: block; color: #fff; font-size: 1.35rem; font-weight: 600; margin-top: .15rem; font-variant-numeric: tabular-nums;}
.strip b.small {font-size: .95rem; font-family: var(--mono); font-weight: 500; padding-top: .35rem;}
@media (max-width: 800px) {.strip {grid-template-columns: repeat(2, minmax(0, 1fr));} .strip > div:nth-child(2) {border-right: none;}}

/* Incident map */
.map {background: var(--panel); border: 1px solid var(--line); border-radius: 6px; padding: .8rem 1rem .4rem; margin: .3rem 0 1rem 0;}
.map-head {display: flex; justify-content: space-between; align-items: baseline; gap: 1rem; flex-wrap: wrap;}
.map-legend {display: flex; gap: 1rem; font-size: .76rem; color: var(--muted);}
.map-legend i {display: inline-block; width: .55rem; height: .55rem; border-radius: 2px; margin-right: .35rem;}
.map svg {width: 100%; height: auto; display: block;}
.spot-head {display: flex; align-items: baseline; justify-content: space-between; gap: 1rem;}
.spot-meta {color: var(--muted); font-size: .8rem; font-family: var(--mono);}

/* Pipeline flow */
.rca-flow {display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); border: 1px solid var(--line); border-radius: 6px; background: var(--panel);
  margin: .3rem 0 1.6rem 0; overflow: hidden;}
.rca-flow .step {padding: .9rem 1rem; border-right: 1px solid var(--line);} .rca-flow .step:last-child {border-right: none;}
.rca-flow .num {font-family: var(--mono); color: var(--accent); font-size: .75rem; margin-bottom: .35rem;}
.rca-flow b {display: block; color: var(--ink); font-size: .9rem; margin-bottom: .2rem; font-weight: 600;}
.rca-flow span {color: var(--muted); font-size: .82rem; line-height: 1.45;}

/* Stats (kept for other pages) */
.rca-stats {display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: .75rem; margin: .3rem 0 1rem 0;}
.rca-stat {background: var(--panel); border: 1px solid var(--line); border-radius: 6px; padding: .8rem 1rem;}
.rca-stat small {color: var(--muted); font-size: .72rem; text-transform: uppercase; letter-spacing: .06em;}
.rca-stat div {font-size: 1.5rem; font-weight: 600; color: #fff; margin-top: .15rem;}

/* Incident list */
.rca-list {background: var(--panel); border: 1px solid var(--line); border-radius: 6px; overflow: hidden;}
.rca-row {display: flex; align-items: center; gap: 1rem; padding: .7rem 1rem; border-bottom: 1px solid var(--line);}
.rca-row:last-child {border-bottom: none;}
.rca-row .text {flex: 1; color: var(--ink); font-size: .9rem; line-height: 1.45;}
.rca-row .meta {display: flex; gap: .4rem; align-items: center; white-space: nowrap;}
.rca-row time {color: var(--muted); font-size: .76rem; min-width: 8.5rem; text-align: right; font-family: var(--mono);}
.pill {display: inline-block; font-size: .72rem; font-weight: 500; padding: .1rem .5rem; border-radius: 4px;}
.pill.ok {background: var(--ok-soft); color: var(--ok);} .pill.bad {background: var(--bad-soft); color: var(--bad);}
.pill.warn {background: var(--warn-soft); color: var(--warn);} .pill.layer, .pill.sev {background: var(--panel-2); color: var(--text); border: 1px solid var(--line);}
.rca-empty {background: var(--panel); border: 1px dashed var(--line-2); border-radius: 6px; padding: 1.2rem; color: var(--muted); text-align: center;}

/* Root cause and fixes */
.rca-root {background: var(--panel); border: 1px solid var(--line); border-left: 3px solid var(--bad); border-radius: 6px; padding: 1rem 1.2rem; margin: .4rem 0 1rem 0;}
.rca-root small {color: var(--bad); font-weight: 600; text-transform: uppercase; letter-spacing: .06em; font-size: .7rem;}
.rca-root p {font-size: 1.05rem; margin: .35rem 0 0 0; color: #fff; line-height: 1.5;}
.rca-fixes {margin-top: 1rem; border-top: 1px solid var(--line); padding-top: .8rem;}
.rca-fixes small {color: var(--muted);}
.rca-fixes ol {margin: .45rem 0 0 0; padding-left: 1.2rem;} .rca-fixes li {margin-bottom: .55rem; color: var(--ink);}
.fix-kind {display: inline-block; font-size: .66rem; font-weight: 500; text-transform: uppercase; font-family: var(--mono); color: var(--accent);
  background: var(--accent-soft); border-radius: 3px; padding: .05rem .4rem; margin-right: .4rem;}
.fix-why {color: var(--muted); font-size: .85rem;}

/* Agent walkthrough */
.rca-walk {margin: .3rem 0 1.2rem 0; border: 1px solid var(--line); border-radius: 6px; background: var(--panel); padding: .9rem 1rem .3rem;}
.rca-step {display: flex; gap: .85rem; position: relative; padding-bottom: .85rem;}
.rca-step:not(:last-child)::before {content: ""; position: absolute; left: .7rem; top: 1.6rem; bottom: .1rem; width: 1px; background: var(--line-2);}
.rca-dot {flex: 0 0 1.45rem; height: 1.45rem; border-radius: 4px; display: flex; align-items: center; justify-content: center; font-family: var(--mono);
  font-size: .72rem; color: var(--accent); background: var(--accent-soft); z-index: 1;}
.rca-dot.skipped {color: var(--muted); background: var(--panel-2);} .rca-dot.failed {color: var(--bad); background: var(--bad-soft);}
.rca-body {flex: 1; min-width: 0;}
.rca-body b {color: var(--ink); font-weight: 600; font-size: .92rem;} .rca-body .tag {font-size: .68rem; color: var(--muted); margin-left: .5rem; font-family: var(--mono);}
.rca-body ul {margin: .25rem 0 0 0; padding-left: 1.05rem;} .rca-body li {color: var(--text); font-size: .87rem; margin-bottom: .1rem;}
[data-testid="stMetric"] {background: var(--panel); border: 1px solid var(--line); border-radius: 6px; padding: .7rem .9rem;}
[data-testid="stMetricValue"] {color: #fff;}

/* Detail page */
.chips {display: flex; flex-wrap: wrap; gap: .5rem; margin: .2rem 0 1rem 0;}
.chip {background: var(--panel); border: 1px solid var(--line); border-radius: 4px; padding: .2rem .6rem; font-size: .82rem; color: var(--muted); font-family: var(--mono);}
.chip b {color: var(--ink); font-weight: 500;}
.incident-head {background: var(--panel); border: 1px solid var(--line); border-radius: 6px; padding: .9rem 1.1rem; margin-bottom: .3rem;}
.incident-head .meta {display: flex; flex-wrap: wrap; gap: .5rem; align-items: center;}
.incident-head .when {color: var(--muted); font-size: .78rem; margin-left: .3rem; font-family: var(--mono);}
.incident-head h2 {font-size: 1.1rem; line-height: 1.45; margin: .55rem 0 .7rem 0; padding: 0; font-weight: 600; color: #fff;}
.layers {display: flex; flex-wrap: wrap; gap: .45rem;}
.layer-chip {display: inline-flex; align-items: center; gap: .4rem; border: 1px solid var(--line); border-radius: 4px; padding: .2rem .55rem;
  font-size: .8rem; color: var(--ink); background: var(--panel-2);}
.layer-chip em {font-style: normal; color: var(--muted);}
.layer-chip i {width: .45rem; height: .45rem; border-radius: 50%; background: #4b5563;}
.layer-chip.available i {background: var(--ok);}
.rca-grid {display: grid; grid-template-columns: minmax(0, 3fr) minmax(0, 2fr); gap: .9rem; margin: .2rem 0 1rem 0;}
@media (max-width: 900px) {.rca-grid {grid-template-columns: 1fr;}}
.rca-grid .stack {display: flex; flex-direction: column; gap: .9rem;}
.rca-panel {background: var(--panel); border: 1px solid var(--line); border-radius: 6px; padding: .85rem 1rem;}
.rca-panel small {color: var(--muted); font-weight: 600; text-transform: uppercase; letter-spacing: .06em; font-size: .68rem;}
.rca-panel ul {margin: .4rem 0 0 0; padding-left: 1.1rem;} .rca-panel li {font-size: .88rem; color: var(--text); margin-bottom: .3rem;}
.rca-panel p {font-size: .87rem; color: var(--text); margin: .4rem 0 0 0; line-height: 1.55;}
.rca-panel.unsure {border-left: 3px solid var(--warn);} .rca-panel.unsure small {color: var(--warn);}
.rca-panel.chain ol {list-style: none; padding: 0; margin: .55rem 0 0 0;}
.rca-panel.chain li {display: flex; gap: .7rem; position: relative; padding-bottom: .8rem; font-size: .88rem; color: var(--ink);}
.rca-panel.chain li span {flex: 0 0 1.35rem; height: 1.35rem; border-radius: 4px; background: var(--accent-soft); color: var(--accent);
  font-size: .7rem; display: flex; align-items: center; justify-content: center; z-index: 1; font-family: var(--mono);}
.rca-panel.chain li:not(:last-child)::before {content: ""; position: absolute; left: .67rem; top: 1.4rem; bottom: 0; width: 1px; background: var(--line-2);}
.rca-timeline {list-style: none; padding: 0; margin: .2rem 0 1rem 0; background: var(--panel); border: 1px solid var(--line); border-radius: 6px; overflow: hidden;}
.rca-timeline li {display: flex; gap: 1rem; padding: .55rem 1rem; border-bottom: 1px solid var(--line); font-size: .88rem;}
.rca-timeline li:last-child {border-bottom: none;}
.rca-timeline time {font-family: var(--mono); color: var(--muted); font-size: .78rem; flex: 0 0 4.5rem; padding-top: .1rem;}
.rca-timeline span {color: var(--ink);}
</style>
"""
BRAND = """
<div class="brand"><svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true"><rect width="26" height="26" rx="5" fill="#1b2230" stroke="#333944"/>
<path d="M8 17h10a3.2 3.2 0 0 0 .4-6.4A4.5 4.5 0 0 0 9.8 10 3.6 3.6 0 0 0 8 17z" fill="none" stroke="#6ea8fe" stroke-width="1.6" stroke-linejoin="round"/></svg>
<b>CloudRCA</b></div>
<p class="brand-sub">Cross-layer root cause analysis</p>
"""
SUBTITLES = {
    "Overview": "Logs and metrics in; an evidence-backed root cause and fixes out.",
    "Analyze": "Upload logs and metrics, then let the agents find the root cause.",
    "Incidents": "Every incident CloudRCA has grouped, with filters.",
    "Evidence": "The RCA report, findings and the exact events behind them.",
}


def render() -> None:
    st.set_page_config(page_title="CloudRCA", page_icon="🔎", layout="wide")
    st.markdown(STYLE, unsafe_allow_html=True)
    settings = DashboardSettings.from_environment()
    request_client = client(settings)
    if not request_client.authenticated or request_client.user is None:
        st.title("Sign in to RootTrace")
        st.info("Sign in with your GitHub account to access your own analysis data.")
        st.link_button("Sign in with GitHub", f"{settings.backend_url}/auth/github")
        st.stop()
        return
    st.sidebar.caption(f"Signed in as {request_client.user.get('name') or request_client.user.get('login')} · {request_client.user.get('role')}")

    with st.sidebar:
        st.markdown(BRAND, unsafe_allow_html=True)
        pages = ("Overview", "Analyze", "Incidents", "Evidence") if request_client.can_analyze else ("Overview", "Incidents", "Evidence")
        page = st.radio("Navigate", pages, label_visibility="collapsed", key="nav")
        where = "AWS backend (Sydney)" if "amazonaws.com" in settings.backend_url else "Local backend"
        st.markdown(f'<div class="side-status"><i></i>{where}</div>', unsafe_allow_html=True)
        if st.button("Check backend connection", use_container_width=True):
            try:
                status = BackendClient(settings).health().get("status", "unknown")
            except BackendClientError as error:
                st.error(str(error))
            else:
                st.success(f"Backend status: {display_label(str(status))}")
        st.caption("All times are UTC.")

    st.markdown(
        f'<div class="rca-head"><div class="eyebrow">CloudRCA / {page.lower()}</div><h1>{page}</h1><p>{SUBTITLES[page]}</p></div>',
        unsafe_allow_html=True,
    )
    if page == "Overview":
        render_overview(settings)
    elif page == "Analyze":
        render_analysis(settings)
    elif page == "Incidents":
        render_incidents(settings)
    else:
        render_detail(settings)


def client(settings: DashboardSettings) -> BackendClient:
    session_cookie = st.session_state.get("_roottrace_session_cookie")
    if not isinstance(session_cookie, str) or not session_cookie:
        try:
            session_cookie = st.context.cookies.get("roottrace_session")
        except (AttributeError, RuntimeError):
            session_cookie = None
    return BackendClient(settings, session_cookie if isinstance(session_cookie, str) else None)


OUTCOME_PILL = {"rca_reported": "ok", "no_anomaly_detected": "ok", "insufficient_evidence": "warn"}
FRIENDLY = {
    "rca_reported": "Root cause found", "rca_failed": "Analysis failed", "insufficient_evidence": "Not enough evidence",
    "no_anomaly_detected": "No problem found", "not_analyzed": "Not analyzed", "vm_guest_os": "VM", "host_hypervisor": "Hypervisor",
    "database": "Database", "application": "Application", "cross_layer": "Cross-layer",
}


def friendly(value: str) -> str:
    return FRIENDLY.get(value, display_label(value))


def short_time(value: object) -> str:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime("%d %b %Y, %H:%M")
    except ValueError:
        return ""


def incident_rows(items: list[Artifact]) -> str:
    rows = []
    for item in items:
        outcome = str(item.payload.get("analysis_outcome", "unknown"))
        layer = str(item.payload.get("layer") or "unknown")
        rows.append(
            f'<div class="rca-row"><div class="text">{html.escape(incident_summary(item.payload))}</div>'
            f'<div class="meta"><span class="pill {OUTCOME_PILL.get(outcome, "bad")}">{html.escape(friendly(outcome))}</span>'
            f'<span class="pill layer">{html.escape(friendly(layer))}</span></div>'
            f'<time>{short_time(item.payload.get("timestamp"))}</time></div>'
        )
    return f'<div class="rca-list">{"".join(rows)}</div>'


def render_overview(settings: DashboardSettings) -> None:
    flow = "".join(
        f'<div class="step"><div class="num">0{number}</div><b>{name}</b><span>{text}</span></div>'
        for number, (name, text) in enumerate(PIPELINE_STEPS, 1)
    )
    try:
        page: Page | None = client(settings).list_incidents({})
    except BackendClientError:
        page = None
    job = st.session_state.get("job")
    if isinstance(job, Job):
        st.info(f"Latest analysis: {display_label(job.status.value)}. Open Analyze to see its results.")
    elif page is None or not page.items:
        st.info("No analysis is selected. Upload data to begin a local RCA run.")
    if page is not None:
        reported = sum(item.payload.get("analysis_outcome") == "rca_reported" for item in page.items)
        layers = {str(item.payload.get("layer")) for item in page.items if item.payload.get("layer")}
        latest = max((str(item.payload.get("timestamp", "")) for item in page.items), default="")
        cells = (("Incidents", str(page.total), ""), ("Root cause found", str(reported), ""), ("Layers involved", str(len(layers)), ""),
                 ("Latest incident", short_time(latest) or "none", "small"))
        st.markdown('<div class="strip">' + "".join(f'<div><small>{label}</small><b class="{cls}">{value}</b></div>' for label, value, cls in cells)
                    + "</div>", unsafe_allow_html=True)
        render_spotlight(settings)
    st.subheader("Recent incidents")
    if page is None:
        st.caption("The backend is not reachable, so recent incidents cannot be shown.")
    elif page.items:
        st.markdown(incident_rows(list(page.items[:10])), unsafe_allow_html=True)
    else:
        st.markdown('<div class="rca-empty">No incidents yet. Open <b>Analyze</b> and try the sample incident.</div>', unsafe_allow_html=True)
    st.subheader("How it works")
    st.markdown(f'<div class="rca-flow">{flow}</div>', unsafe_allow_html=True)


MAP_LAYERS = (
    ("application", "Application", "app & API", "M-9 -6h18v12h-18z M-9 -2h18"),
    ("database", "Database", "queries & pool", "M-8 -6a8 3 0 1 0 16 0a8 3 0 1 0 -16 0 M-8 -6v12a8 3 0 0 0 16 0v-12 M-8 0a8 3 0 0 0 16 0"),
    ("vm_guest_os", "VM", "CPU, memory, disk", "M-9 -7h18v11h-18z M-4 8h8 M0 4v4"),
    ("host_hypervisor", "Host", "hypervisor", "M-9 -7h18v5h-18z M-9 2h18v5h-18z M-5 -4.5h.01 M-5 4.5h.01"),
)


def incident_map(incident: dict[str, object], report: dict[str, object] | None) -> str:
    """The incident's stack as a flat diagram: root-cause layer in red, other affected layers in amber."""
    affected = incident.get("affected_layers", incident.get("layer"))
    affected_set = set(affected) if isinstance(affected, list) else {affected} if isinstance(affected, str) else set()
    root = str(report.get("root_cause_layer")) if report else ""
    parts = []
    for index, (layer, name, detail, icon) in enumerate(MAP_LAYERS):
        x = 12 + index * 186
        state = "root" if layer == root else "hit" if layer in affected_set else "idle"
        color = {"root": "#e5534b", "hit": "#d29922", "idle": "#4b5563"}[state]
        label = {"root": "root cause", "hit": "affected", "idle": "no data"}[state]
        dash = ' stroke-dasharray="4 4"' if state == "idle" else ""
        fill = {"root": "rgba(229,83,75,.08)", "hit": "rgba(210,153,34,.06)", "idle": "#15181d"}[state]
        parts.append(
            f'<rect x="{x}" y="14" width="160" height="86" rx="6" fill="{fill}" stroke="{color}" stroke-width="{2 if state == "root" else 1.2}"{dash}/>'
            f'<g transform="translate({x + 26} 46) scale(1.15)" fill="none" stroke="{color}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="{icon}"/></g>'
            f'<text x="{x + 46}" y="42" fill="#e6e9ee" font-size="14" font-weight="600">{name}</text>'
            f'<text x="{x + 46}" y="59" fill="#858d99" font-size="11">{detail}</text>'
            f'<text x="{x + 14}" y="88" fill="{color}" font-size="10.5" font-family="JetBrains Mono, monospace">{label}</text>'
        )
        if index:
            parts.append(f'<path d="M{x - 24} 57h18" stroke="#4b5563" stroke-width="1.4"/><path d="M{x - 10} 53l4 4-4 4" fill="none" stroke="#4b5563" stroke-width="1.4"/>')
    legend = ('<div class="map-legend"><span><i style="background:#e5534b"></i>root cause</span>'
              '<span><i style="background:#d29922"></i>affected</span><span><i style="background:#4b5563"></i>no data</span></div>')
    return (
        f'<div class="map"><div class="map-head"><span class="eyebrow">Incident map · app → database → VM → host</span>{legend}</div>'
        f'<svg viewBox="0 0 760 112" role="img" aria-label="Stack diagram: root cause layer {html.escape(root or "unknown")}">{"".join(parts)}</svg></div>'
    )


def all_incidents(settings: DashboardSettings, page_size: int = 50) -> list[Artifact]:
    """Every incident across all pages, so the newest one is never hidden behind pagination."""
    items: list[Artifact] = []
    while True:
        page = client(settings).list_incidents({}, offset=len(items), limit=page_size)
        items.extend(page.items)
        if not page.items or len(items) >= page.total:
            return items


def render_spotlight(settings: DashboardSettings) -> None:
    try:
        items = all_incidents(settings)
    except BackendClientError:
        return
    reported = sorted(
        (item for item in items if item.payload.get("analysis_outcome") == "rca_reported"),
        key=lambda item: str(item.payload.get("timestamp", "")), reverse=True,
    )
    if not reported:
        return
    latest = reported[0]
    try:
        report = incident_evidence(latest, client(settings).job_artifacts(latest.job_id)).report
    except BackendClientError:
        return
    if report is None:
        return
    st.markdown(
        f'<div class="spot-head"><h3>Latest root cause</h3><span class="spot-meta">{short_time(latest.payload.get("timestamp"))} UTC</span></div>',
        unsafe_allow_html=True,
    )
    st.markdown(incident_map(latest.payload, report.payload), unsafe_allow_html=True)
    render_root_cause(report.payload)
    st.button("Open the full analysis →", key="spotlight-open", on_click=open_incident, args=(latest.artifact_id,), type="primary")


def upload(settings: DashboardSettings, filename: str, content: bytes, content_type: str) -> None:
    with st.spinner("Validating dataset…"):
        try:
            st.session_state["dataset"] = client(settings).upload_dataset(filename, content, content_type)
            st.session_state.pop("job", None)
        except BackendClientError as error:
            st.error(str(error))


def render_analysis(settings: DashboardSettings) -> None:
    own, sample = st.columns([3, 2], gap="medium")
    with own.container(border=True):
        st.markdown('<div class="option-title">Analyze your own logs</div><div class="option-text">A JSON or JSONL file of logs and '
                    'metrics, for example the incident.jsonl the Splitwise collector writes.</div>', unsafe_allow_html=True)
        uploaded = st.file_uploader("Dataset", type=("json", "jsonl"), help="Upload a JSON or JSONL local log dataset.", label_visibility="collapsed")
        if uploaded is not None and st.button("Upload and validate", type="primary"):
            upload(settings, uploaded.name, uploaded.getvalue(), uploaded.type or "application/octet-stream")
    if SAMPLE_DATASET.exists():
        with sample.container(border=True):
            st.markdown('<div class="option-title">Try the sample incident</div><div class="option-text">A small made-up incident: a Redis '
                        'database slowed down because its VM ran out of CPU. Good for a quick demo.</div>', unsafe_allow_html=True)
            if st.button("Load the sample", use_container_width=True):
                upload(settings, SAMPLE_DATASET.name, SAMPLE_DATASET.read_bytes(), "application/json")

    dataset = st.session_state.get("dataset")
    if isinstance(dataset, Dataset):
        st.success(f"Validated {dataset.filename}")
        facts = {"Records": dataset.validation.get("record_count"), "Format": dataset.validation.get("format"),
                 "Size": f"{int(str(dataset.validation.get('size_bytes') or 0)) / 1024:.1f} KB"}
        st.markdown(
            '<div class="chips">' + "".join(f'<span class="chip"><b>{html.escape(str(value))}</b> {label}</span>'
                                              for label, value in facts.items() if value is not None) + "</div>",
            unsafe_allow_html=True,
        )
        if st.button("Start analysis", type="primary"):
            try:
                st.session_state["job"] = client(settings).start_analysis(dataset.dataset_id)
            except BackendClientError as error:
                st.error(str(error))
    else:
        st.info("Upload a dataset to view validation feedback and begin analysis.")

    job = st.session_state.get("job")
    if isinstance(job, Job):
        render_job(settings, job)


def render_job(settings: DashboardSettings, job: Job) -> None:
    status = job.status.value
    st.subheader("Analysis progress")
    state: Literal["running", "complete", "error"] = "running" if status in {"queued", "running"} else "error" if status == "failed" else "complete"
    st.status(f"Status: {display_label(status)}", state=state)
    st.caption(f"Job: {job.job_id}")
    refresh, cancel, retry = st.columns(3)
    if refresh.button("Refresh", use_container_width=True):
        try:
            st.session_state["job"] = client(settings).get_job(job.job_id)
            st.rerun()
        except BackendClientError as error:
            st.error(str(error))
    if status in {"queued", "running"} and cancel.button("Cancel", use_container_width=True):
        try:
            st.session_state["job"] = client(settings).cancel_job(job.job_id)
            st.rerun()
        except BackendClientError as error:
            st.error(str(error))
    if status in {"failed", "cancelled"} and retry.button("Retry", use_container_width=True):
        try:
            st.session_state["job"] = client(settings).retry_job(job.job_id)
            st.rerun()
        except BackendClientError as error:
            st.error(str(error))
    if status == "partial":
        st.warning("Analysis completed partially. Available incidents remain safe to inspect.")
        if job.error:
            st.caption(job.error)
    elif status == "failed":
        st.error(job.error or "Analysis failed.")
    if status in {"completed", "partial", "failed"}:
        render_job_results(settings, job)
    elif st.toggle("Refresh automatically", value=True):
        st.markdown('<p class="pulse" style="color:#6ea8fe;font-weight:600;margin:.2rem 0">The agents are working. This page '
                    'checks again every 5 seconds; a run usually takes 3 to 10 minutes.</p>', unsafe_allow_html=True)
        time.sleep(5)
        try:
            st.session_state["job"] = client(settings).get_job(job.job_id)
        except BackendClientError as error:
            st.error(str(error))
            return
        st.rerun()


def render_job_results(settings: DashboardSettings, job: Job) -> None:
    try:
        artifacts = client(settings).job_artifacts(job.job_id)
    except BackendClientError as error:
        st.error(str(error))
        return
    summary = job_run_summary(artifacts)
    normalization = summary.get("normalization")
    if isinstance(normalization, dict):
        accepted, rejected, duplicates = st.columns(3)
        accepted.metric("Events analyzed", normalization.get("accepted", 0))
        rejected.metric("Records rejected", normalization.get("rejected", 0))
        duplicates.metric("Duplicates skipped", normalization.get("duplicates", 0))
    for report in (item for item in artifacts if item.kind.value == "report"):
        render_root_cause(report.payload)
    incidents = [item for item in artifacts if item.kind.value == "incident"]
    st.subheader("Incidents from this analysis")
    if not incidents:
        st.info("This analysis produced no incidents.")
        return
    st.dataframe(
        [
            {
                "summary": incident_summary(item.payload),
                "outcome": display_label(str(item.payload.get("analysis_outcome", "unknown"))),
                "severity": item.payload.get("severity"),
                "layer": item.payload.get("layer"),
                "start (UTC)": item.payload.get("timestamp"),
            }
            for item in incidents
        ],
        use_container_width=True,
        hide_index=True,
    )
    st.subheader("How the agents worked it out")
    ordered = sorted(incidents, key=lambda item: item.payload.get("analysis_outcome") != "rca_reported")
    chosen = ordered[0]
    if len(ordered) > 1:
        labels = [incident_summary(item.payload)[:90] for item in ordered]
        chosen = ordered[labels.index(st.selectbox("Incident to walk through", labels))]
    render_walkthrough(chosen, artifacts)
    for item in incidents:
        st.button(f"Open: {incident_summary(item.payload)[:80]}", key=f"job-{item.artifact_id}", on_click=open_incident, args=(item.artifact_id,))


def open_incident(artifact_id: str) -> None:
    st.session_state["selected_incident_id"] = artifact_id
    st.session_state["nav"] = "Evidence"


SEVERITIES = ("", "critical", "error", "warning", "high", "medium", "low", "info", "debug", "unknown")
EVENT_ID = re.compile(r"\(?\bevent-[0-9a-f]{12,}\b\)?")


def tidy(text: str) -> str:
    """Drop long event hashes from model prose; the evidence list below keeps every ID."""
    return re.sub(r"\s{2,}", " ", EVENT_ID.sub("", text)).replace(" ,", ",").replace(" .", ".").strip()


def render_incidents(settings: DashboardSettings) -> None:
    severity, status, layer, sort = st.columns(4)
    filters = {
        "severity": severity.selectbox("Severity", SEVERITIES, format_func=lambda v: display_label(v) if v else "Any"),
        "status": status.selectbox("Status", ("", "open", "investigating", "resolved"), format_func=lambda v: display_label(v) if v else "Any"),
        "layer": layer.selectbox(
            "Layer", ("", "application", "database", "vm_guest_os", "host_hypervisor"), format_func=lambda v: friendly(v) if v else "Any"
        ),
    }
    sort_key = sort.selectbox("Sort by", ("timestamp", "severity", "summary"), format_func=lambda v: "Newest first" if v == "timestamp" else display_label(v))
    offset = int(st.session_state.get("incident_offset", 0))
    try:
        with st.spinner("Loading incidents…"):
            page = client(settings).list_incidents(filters, offset=offset)
    except BackendClientError as error:
        st.error(str(error))
        return
    if not isinstance(page, Page) or not page.items:
        st.info("No incidents match the selected filters.")
        return
    incidents = sorted(page.items, key=lambda item: str(item.payload.get(sort_key, "")), reverse=sort_key == "timestamp")
    st.caption(f"{page.total} incident{'s' if page.total != 1 else ''}")
    for item in incidents:
        text, action = st.columns([12, 2], vertical_alignment="center")
        text.markdown(incident_rows([item]), unsafe_allow_html=True)
        action.button("Open →", key=item.artifact_id, on_click=open_incident, args=(item.artifact_id,), use_container_width=True)
    if page.total > 20:
        previous, next_page = st.columns(2)
        if previous.button("Previous", disabled=offset == 0, use_container_width=True):
            st.session_state["incident_offset"] = max(0, offset - 20)
            st.rerun()
        if next_page.button("Next", disabled=offset + 20 >= page.total, use_container_width=True):
            st.session_state["incident_offset"] = offset + 20
            st.rerun()


def pick_incident(settings: DashboardSettings) -> str | None:
    """Default to the chosen incident, else the newest one with a root cause, and let the viewer switch."""
    try:
        found = all_incidents(settings)
    except BackendClientError:
        st.info("The backend is not reachable, so no incident can be shown. Check the connection in the sidebar.")
        return None
    items = sorted(found, key=lambda item: str(item.payload.get("timestamp", "")), reverse=True)
    if not items:
        st.markdown('<div class="rca-empty">No incidents yet. Open <b>Analyze</b> and try the sample incident.</div>', unsafe_allow_html=True)
        return None
    ids = [item.artifact_id for item in items]
    chosen = st.session_state.get("selected_incident_id")
    if chosen not in ids:
        reported = [item.artifact_id for item in items if item.payload.get("analysis_outcome") == "rca_reported"]
        chosen = reported[0] if reported else ids[0]
    labels = {
        item.artifact_id: f"{short_time(item.payload.get('timestamp'))} · {friendly(str(item.payload.get('analysis_outcome', 'unknown')))} · {incident_summary(item.payload)[:90]}"
        for item in items
    }
    if isinstance(st.session_state.get("selected_incident_id"), str) and st.session_state["selected_incident_id"] not in ids:
        ids.insert(0, st.session_state["selected_incident_id"])
        labels[ids[0]] = "Selected incident"
        chosen = ids[0]
    picked = st.selectbox("Incident", ids, index=ids.index(chosen), format_func=lambda value: labels.get(value, value))
    st.session_state["selected_incident_id"] = picked
    return str(picked)


def render_detail(settings: DashboardSettings) -> None:
    incident_id = pick_incident(settings)
    if incident_id is None:
        return
    try:
        incident = client(settings).incident(incident_id)
        job_artifacts = client(settings).job_artifacts(incident.job_id)
        scoped = incident_evidence(incident, job_artifacts)
    except BackendClientError as error:
        st.error(str(error))
        return
    payload = incident.payload
    outcome = str(payload.get("analysis_outcome", "unknown"))
    window_value = payload.get("time_window")
    window: dict[str, object] = window_value if isinstance(window_value, dict) else {}
    affected_components = payload.get("affected_components")
    components = [str(item.get("component_id")) for item in affected_components if isinstance(item, dict)] if isinstance(affected_components, list) else []
    title = f"Incident on {', '.join(dict.fromkeys(components[:3]))}" if components and scoped.report else incident_summary(payload)
    layers = "".join(
        f'<span class="layer-chip {layer_state(payload, identifier)}"><i></i>{name}<em>{html.escape(display_label(layer_state(payload, identifier)))}</em></span>'
        for name, identifier in LAYERS
    )
    st.markdown(
        f'<div class="incident-head"><div class="meta"><span class="pill {OUTCOME_PILL.get(outcome, "bad")}">{html.escape(friendly(outcome))}</span>'
        f'<span class="pill sev">{html.escape(display_label(str(payload.get("severity", "unknown"))))}</span>'
        f'<span class="when">{short_time(window.get("start"))} → {short_time(window.get("end"))} UTC</span></div>'
        f'<h2>{html.escape(title)}</h2><div class="layers">{layers}</div></div>',
        unsafe_allow_html=True,
    )
    st.caption(f"Incident ID: {incident.artifact_id} · Analysis job: {incident.job_id}")
    st.markdown(incident_map(payload, scoped.report.payload if scoped.report else None), unsafe_allow_html=True)
    reported = render_report(settings, payload, scoped.report)
    uncertainty = payload.get("uncertainty")
    if not reported and isinstance(uncertainty, str) and uncertainty:
        st.warning(uncertainty)
    st.subheader("How the agents worked it out")
    render_walkthrough(incident, job_artifacts)
    render_timeline(payload)
    st.subheader("Findings")
    st.caption("What each specialist agent reported, in full.")
    if not scoped.findings:
        st.info("No specialist findings were persisted for this incident.")
    for finding in scoped.findings:
        with st.expander(incident_summary(finding.payload)):
            st.json(finding.payload, expanded=False)
    st.subheader("Evidence and provenance")
    st.caption("The exact log lines and metrics the analysis cites, with where each one came from.")
    if not scoped.events:
        st.info("No persisted evidence is available for this incident.")
    for event in sorted(scoped.events, key=lambda item: str(item.payload.get("timestamp", ""))):
        event_payload = event.payload
        label = f"{short_time(event_payload.get('timestamp'))} · {friendly(str(event_payload.get('layer', '')))} · {str(event_payload.get('message', event_payload.get('event_id', '')))[:110]}"
        with st.expander(label):
            st.caption(str(event_payload.get("event_id", event.artifact_id)))
            st.json(event_payload, expanded=False)


def card_list(title: str, items: list[str]) -> str:
    rows = "".join(f"<li>{html.escape(item)}</li>" for item in items)
    return f'<div class="rca-panel"><small>{title}</small><ul>{rows}</ul></div>'


def _dict_items(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [cast(dict[str, object], item) for item in value if isinstance(item, dict)]


def render_report(settings: DashboardSettings, incident: dict[str, object], persisted: Artifact | None = None) -> bool:
    report_id = persisted.artifact_id if persisted else incident.get("report_id")
    if not isinstance(report_id, str):
        st.info("No RCA report was generated for this incident; see the analysis outcome above.")
        return False
    try:
        report = persisted.payload if persisted else client(settings).report(report_id).payload
    except BackendClientError as error:
        st.error(str(error))
        return False
    st.subheader("RCA report")
    render_root_cause(report)
    confidence = report.get("confidence")
    if isinstance(confidence, dict):
        confidence_map = cast(dict[str, object], confidence)
        st.caption(f"Model confidence: {confidence_map.get('level', 'unknown')} ({confidence_map.get('score', 'n/a')})")
    elif confidence is not None:
        st.caption(f"Model confidence: {confidence}")
    chain = _dict_items(report.get("causal_chain"))
    alternatives = _dict_items(report.get("alternative_hypotheses"))
    panels = []
    if chain:
        steps = "".join(f'<li><span>{index}</span>{html.escape(tidy(str(item.get("summary", ""))))}</li>' for index, item in enumerate(chain, 1))
        panels.append(f'<div class="rca-panel chain"><small>How it happened</small><ol>{steps}</ol></div>')
    side = []
    if alternatives:
        side.append(card_list("Ruled less likely", [f"{tidy(str(item.get('summary', '')))} ({_level(item.get('confidence'))})" for item in alternatives]))
    if isinstance(report.get("uncertainty"), str):
        side.append(f'<div class="rca-panel unsure"><small>What it could not check</small><p>{html.escape(tidy(str(report["uncertainty"])))}</p></div>')
    if side:
        panels.append(f'<div class="stack">{"".join(side)}</div>')
    if panels:
        st.markdown(f'<div class="rca-grid">{"".join(panels)}</div>', unsafe_allow_html=True)
    exported = json.dumps(report, indent=2, sort_keys=True, default=str)
    rendered = report.get("markdown")
    root = report.get("probable_root_cause")
    markdown = rendered if isinstance(rendered, str) else f"# RCA report\n\n## Probable root cause (hypothesis)\n\n{root or 'Not available'}\n\n## Evidence\n\n{exported}\n"
    json_button, md_button, _ = st.columns([2, 2, 5])
    json_button.download_button("Download JSON", exported, file_name=f"{report_id}.json", mime="application/json", use_container_width=True)
    md_button.download_button("Download Markdown", markdown, file_name=f"{report_id}.md", mime="text/markdown", use_container_width=True)
    return True


def _level(value: object) -> str:
    return str(value.get("level", "n/a")) if isinstance(value, dict) else "n/a"


def render_walkthrough(incident: Artifact, job_artifacts: list[Artifact]) -> None:
    st.caption("Built only from what this run saved: each step shows what that part of the pipeline actually did.")
    tags = {"done": "done", "skipped": "skipped", "failed": "failed"}
    html_steps = []
    for number, step in enumerate(agent_walkthrough(incident, job_artifacts), 1):
        items = "".join(f"<li>{html.escape(line)}</li>" for line in step.lines)
        html_steps.append(
            f'<div class="rca-step"><div class="rca-dot {step.status}">{number}</div><div class="rca-body">'
            f'<b>{html.escape(step.title)}</b><span class="tag">{tags.get(step.status, step.status)}</span><ul>{items}</ul></div></div>'
        )
    st.markdown(f'<div class="rca-walk">{"".join(html_steps)}</div>', unsafe_allow_html=True)


def render_root_cause(report: dict[str, object]) -> None:
    root = report.get("probable_root_cause")
    if not isinstance(root, str):
        return
    confidence = report.get("confidence")
    level = confidence.get("level") if isinstance(confidence, dict) else confidence
    note = f" (hypothesis) · confidence {html.escape(str(level))}" if level is not None else " (hypothesis)"
    fixes = _dict_items(report.get("remediations"))
    rows = "".join(
        f'<li><span class="fix-kind">{html.escape(str(item.get("kind", "")))}</span> {html.escape(tidy(str(item.get("action", ""))))}'
        f'<br><span class="fix-why">{html.escape(tidy(str(item.get("rationale", ""))))}</span></li>'
        for item in fixes
    )
    fixes_html = f'<div class="rca-fixes"><small>Suggested fixes</small><ol>{rows}</ol></div>' if rows else ""
    st.markdown(
        f'<div class="rca-root"><small>Probable root cause{note}</small><p>{html.escape(root)}</p>{fixes_html}</div>',
        unsafe_allow_html=True,
    )


def render_timeline(payload: dict[str, object]) -> None:
    timeline = _dict_items(payload.get("timeline"))
    st.subheader("Timeline")
    if not timeline:
        st.info("No canonical timeline is persisted for this incident.")
        return
    ordered = sorted(timeline, key=lambda item: str(item.get("timestamp", "")))
    rows = "".join(
        f'<li><time>{html.escape(str(item.get("timestamp", ""))[11:19])}</time><span>{html.escape(tidy(str(item.get("summary", ""))))}</span></li>'
        for item in ordered
    )
    st.markdown(f'<ol class="rca-timeline">{rows}</ol>', unsafe_allow_html=True)


render()
