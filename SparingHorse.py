#!/usr/bin/env python3
"""
Sparing Horse — a self-hosted, data-owning running companion built on Runalyze.

Single-file Flask + waitress app: an embedded vanilla SPA over a
locally-owned SQLite copy of the athlete's Runalyze data. Reuses Runalyze's computed
sports-science metrics ("current shape") and will grow a dynamic, objective-driven
training-plan engine on top (see PROJECT_LOG.md).

This file is the scaffold: config + SQLite store + Runalyze REST ETL + the dashboard
shell. The plan engine, objectives, and health-markers views come next.

Run locally:   RUNALYZE_TOKEN=... python3 SparingHorse.py   # http://127.0.0.1:8770
Production:    waitress-serve --listen=0.0.0.0:8770 SparingHorse:app
"""
import base64
import functools
import hashlib
import hmac
import ipaddress
import html
import io
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
import zlib
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse
import zoneinfo
from zoneinfo import ZoneInfo

import requests
from flask import Flask, g, jsonify, redirect, request, send_file
from flask import session as flask_session   # §AUTH — never bare `session`: the engine uses that name for a workout
from werkzeug.exceptions import HTTPException
from requests.adapters import HTTPAdapter, Retry

# ── The plan engine lives in sh_engine.py (TECH-12) ─────────────────────────
# Everything the PLAN is computed from left this file: the engine proper, the §FT
# feasibility model, the CTL/ATL projector, the pace/VDOT maths, and the handful of
# store/settings readers those need. The arrow is one-way — sh_engine imports nothing
# from here — so this file is the web/IO layer and that one is the deterministic core.
# Re-imported by name (not `*`) so this list IS the surface: the routes, the scheduler,
# the seed and every `S.<name>` in the battery keep resolving exactly where they did.
# ⚠ ENGINE_VERSION moved with the engine it stamps — bump it in sh_engine.py.
from sh_engine import (
    LIMITS_LAID_TOL, BAR_DIVERGE_TOL, RETIRE_ABSORB_MAX, RETIRE_ACWR_HEADROOM, RETIRE_AUTO_MIN_N, RETIRE_AUTO_BIAS,   # noqa: F401 — re-exported for the app and the battery
    ACWR_HARD, ACWR_SOFT, ACWR_SOFT_CTL_FLOOR, AV_HORIZON_DAYS, AV_MAX_STREAK, BANK_PLAN_SCAN,
    BASE_DOWN_EVERY, BASE_DOWN_FRAC, BASE_LONG_FRAC, BASE_QUALITY_CYCLE, BASE_RUNS,
    BASE_TEMPO_FRAC, BASE_THR_FRAC, BASE_VO2_LONG_REP_MIN,
    BASE_TEMPO_FROM_WEEK, BASE_TEMPO_ZONE, BASE_WEEKLY_RAMP, BIO_EQ_STEP, BIO_EQ_WINDOW,
    BUILD_DOWN_EVERY, BUILD_DOWN_FRAC, BUILD_INTERVAL_FRAC, BUILD_LONG_FRAC, BUILD_MP_FRAC,
    BUILD_WEEKLY_RAMP, COMPONENT_BY_KIND, CTL_RAMP_MAX, DAVIS_BASE_VO2_FRAC, DAY_NAMES,
    DAVIS_BASE_VO2_REP_MIN, DAVIS_BUILD_MP_END, DAVIS_BUILD_MP_START, DAVIS_INT_FRAC,
    DAVIS_PEAK_MP_END, DAVIS_PEAK_MP_START, EASY_LADDER_FLOOR, EASY_LADDER_STEP, EASY_PACE_FRAC,
    EASY_TRIMP_PER_MIN, ENGINE_VERSION, EQ_KM_FACTOR, FADE_CAP, FADE_PER_CTL, FT10_DISP_A0,
    FT10_DISP_H, FT10_DISP_K, FT10_DISP_MIN_W, FT10_DISP_P, FT2_CEIL_HEADROOM, FT2_EWMA_A, FT2_R,
    FT2_SHRINK_K, FT3_SIGMA_RACE_COLD, FT3_SIGMA_RACE_FLOOR, FT3_Z, FT5_PACE_SANE, FT5_RACE_TOL,
    FT5_SEED_TRAIL_DAYS, FT_ANCHOR_TRAIL_DAYS, FT_DUR_GAIN, FT_DUR_TAU, FT_LADDER_L,
    FT_LADDER_REF, FT_LADDER_RHO, FT_LADDER_TRAIL_DAYS, FT_MARA_TOL, FT_MIN_CTL, FT_SHRINK_K,
    FT_TILT_REF_VDOT, FT_VO2_MIN_KM, FULL_PEAK_ROLES, GOAL_MOVE_DAYS, H1_RESCUE_ACWR, HARD_ZONES,
    LONG_RUN_EASY_FRAC, LONG_RUN_MAX_FRAC, LONG_RUN_MAX_FRAC_BY_PHASE, LONG_RUN_MIN_KM,
    LONG_RUN_MIN_RATIO, _long_share_cap,
    LONG_RUN_STEP_CAP, LONG_RUN_STEP_WINDOW, LT1_5K_FRAC, MARATHON_PACE_FRAC, MESO_MAX_HARD,
    NEAR_CEILING_ACWR, PEAK_INTERVAL_FRAC, PEAK_LONG_FRAC, PEAK_MP_FRAC, PEAK_WEEKLY_RAMP,
    PHASE_HARD_CAP, POLARIZED_EASY_MIN, PROG_RAMP, QUALITY_CD_MIN, QUALITY_KINDS,
    QUALITY_WU_MIN, RACE_KM, TUNEUP_CLEAR_DAYS,
    RACE_RECOVERY_DEFAULT, RACE_RECOVERY_WEEKS, REBASE_GAP_WEEKS, REBASE_LONG_CAP, REBASE_SHAPE,
    REGIME_CLEAR_DAYS, RELAY_MAX_RUNS, RELAY_MAX_SEAM_STREAK, REST_SHED_MIN_KM,
    RESPONSE_MIN, RESPONSE_ONTRACK, RUN_DAY_LAYOUTS, RUN_FAMILY_SQL,
    RUN_MIN_KM, SESSION_EQ_STEP, SETTINGS_BY_KEY, SETTINGS_SPEC, SJ_MAX_GAP_MIN, SJ_PART_MIN_S,
    TAPER_BOTTOM, TAPER_LONG_FRAC, TAPER_SHARP_FRAC, TAPER_TOP, TAU_ATL, TAU_CTL,
    TRIMP_PER_MIN, WEEK_TRIMP_SEARCH_MAX, set_day_preferences, trimp_per_min,
    V5K_VVO2MAX_FRAC, _actual_week_caps, _adj_directive, _adj_fingerprint, _adj_summary,
    _apply_adjustment, _athlete_age, _av_blocked_dates, _av_run_days, _build_long_mp,
    _parse_day,
    _build_quality, _card_truth_elapsed, _current_week_actuals, _date, _derive_block_start,
    _distribute_week, _eow_soft, _eq_factor, _ewma_step, _fmt_hms, _ft_band, _ft_base_time,
    _ft_cold_start, _ft_correction, _ft_daniels_time, _ft_dispersion, _ft_endurance,
    _ft_plan_race_long, _ft_plan_weekly_trimps, _ft_prediction_score, _ft_project_evo2,
    _ft_race_corpus, _ft_reading_noise, _ft_scale_tilt, _ft_shrunk_correction, _ft_shrunk_slope,
    _ft_speed_state, _ft_state_at, _ft_transfer_correction, _ft_vo2_from_race, _ft_vo2_series,
    _ft_weekly_response_pairs, _ft_weekly_series, _full_peak, _hard_share, _is_down, _is_taper, _week_role, _week_phase,
    _laid_sessions, _mark_load_integrity, _max_streak, _max_week_trimp, _monday, _mp_prog,
    _now_iso, _phase_builds, _place_race, _plan_all_weeks, _plan_span, _prior_weeks_all,
    _prior_weeks_by_start, _project_finish_time, _project_week, _qblock, _race_seconds,
    _prescribed_at_start, _rebase_start, _recent_eq_km, _recent_long_runs, _recent_session_eq,
    _recovery_weeks,
    _resolve_setting, _run_days, _run_eq_km, _same_race, _seg_taper, _session_eq_km, _session_from_reps,
    _session_groups, _sj_col, _split_freeze, _trim_post_race, _v_at_vo2max, _vo2_at_v,
    _week_eq_km, _week_long_km, _zones_asof, active_adjustment, active_medical_halt, base_shape,
    build_shape, daily_trimp_series, diff_plans, dropped_ids, est_trimp, feasibility,
    find_duplicates, fmt_pace, generate_block, generate_plan, generate_rebase, get_meta,
    latest_snapshot, manual_ignores, pace_zones, peak_shape, periodize, periodize_chain,
    plan_baseline, plan_seed, project_forward, reconstruct_history, roll, score_finish,
    select_chain, set_meta, shape_response, taper_shape, training_regime, weeks_until)

# ── Config ──────────────────────────────────────────────────────────────────
PORT = int(os.environ.get("SH_PORT", "8770"))
DB_PATH = Path(os.environ.get("SH_DB", "sparinghorse.db"))
RUNALYZE_BASE = os.environ.get("RUNALYZE_BASE", "https://runalyze.com/api/v1")
# The window-settable values (the Runalyze token, the Claude key, the athlete context, the house
# link, the private URL, the timezone) live in the TECH-4 config snapshot below,
# not in module globals — `config().runalyze_token`, `config().athlete_context`, and so on.
# Default to the latest capable model; adaptive thinking + low effort for the light parsing/
# judgment tasks the engine hands off. Overridable for cost/latency experiments.
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-4-8")
# Public read-only mode (§ two-version deploy): the public container runs with SH_READONLY=1, a
# read-only DB mount, and NO tokens — so it physically can't sync/write. On top of that the app
# blocks every mutating endpoint, hides all inputs, and withholds the medical sections (blood
# markers + readiness). The private container (behind Cloudflare Access) runs without the flag.
READONLY = os.environ.get("SH_READONLY", "").lower() in ("1", "true", "yes")
# §DEMO — the PUBLIC DEMO container (`SH_DEMO=1`). Not the same thing as READONLY, and deliberately
# its opposite in spirit: READONLY serves the PUBLIC view (medical sections withheld, inputs hidden)
# over the real database, while DEMO serves the FULL PRIVATE console over a SYNTHETIC one, so a
# stranger can click everything the user can and watch the engine actually respond. It exists
# because the honest blocker on publishing this project was that nobody could see it work.
#
# WHAT A VISITOR MAY DO: regenerate the plan, post a readiness check-in, add or move an objective,
# mark an away week, propose and apply an adjustment, set rest days and the long-run day, note a
# session. Everything that makes the engine interesting, against data that belongs to nobody.
#
# WHAT IS REFUSED, and why each one (see `_demo_guard`):
#   · secrets (`/api/secrets`) — a demo box must never accept an API key from a stranger, and must
#     never hold one to leak. The five SECRET_SPEC keys are the whole point of that route.
#   · the identity settings — `private_url`, `house_url`, `house_name` — because they are the only
#     settings whose value is displayed to the NEXT visitor: a link and a name in the header. Left
#     writable, the demo is a defacement target and an open redirect.
#   · `/api/sync` and the Suunto routes — outbound calls to someone else's account. Tokenless they
#     already fail, but failing with "RUNALYZE_TOKEN is not set" reads like a broken app; refusing
#     with a demo message reads like a demo.
#   · `/api/selftest/run` — spawns a ~3-minute subprocess battery. An anonymous POST that burns three
#     minutes of CPU is a denial-of-service primitive, not a feature.
# Everything else is allowed and really runs, which is what makes the demo worth having.
DEMO = os.environ.get("SH_DEMO", "").lower() in ("1", "true", "yes")
# How often the demo database is restored to its seeded state. Visitors WILL leave it strange —
# that is the point of letting them touch it — so the reset is what makes the next visitor's first
# impression the intended one. There is also an explicit `POST /api/demo/reset` for the impatient.
DEMO_RESET_EVERY_S = int(os.environ.get("SH_DEMO_RESET_EVERY_S", "3600"))
# On the public page, an optional "Log in" link to the private (Access-protected) console
# (`config().private_url`); optional house branding — a back-link in the header — in
# `config().house_url` / `.house_name`; and an optional per-user athlete context injected into the
# LLM prompts (`config().athlete_context`, e.g. "post-illness rebuild, cleared by my doctor").
# Empty context = a neutral generic runner. The medical SAFETY net (cardiac/exertional symptom →
# halt + see a doctor) is always on regardless of what the context says.
RUNNING_SPORT = "Running"  # the canonical run sport name (used for seed/synthetic inserts)


def _is_run_family(sport):
    """True for any running-family sport name (Running, Trail Running, Treadmill Running, …)."""
    return "run" in (sport or "").lower()
# Runalyze sits behind a WAF. Two learned quirks: (1) a non-browser User-Agent gets
# tarpitted, so present a browser UA; (2) raw stdlib urllib stalls on the large chunked
# /activity response — `requests` (urllib3) handles it. We also pace requests (PAGE_DELAY)
# to stay polite and avoid the per-IP rate limiter.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 SparingHorse/0.1"
)
PAGE_DELAY = 0.6  # seconds between paginated activity requests (WAF politeness)
AUTO_SYNC_THROTTLE = 600  # seconds — opportunistic page-load sync no-ops if synced this recently
SCHED_STALE_HOURS = 26    # one boundary for boot catch-up, /healthz and the readiness freshness chip

# ── TECH-4 — the runtime config is ONE IMMUTABLE SNAPSHOT ───────────────────────────────────
# The window-settable values used to live in nine module globals that `apply_settings_overrides` and
# `apply_secret_overrides` REBOUND one at a time. Two problems with that, one live and one waiting:
#  · A save rebinds six names in sequence while request threads read them. There is no lock and no
#    barrier, so a thread can read the new house URL beside the old house name — a torn config. It
#    is a narrow window and nobody has seen it bite, which is exactly how it would stay until it did.
#  · The moment any of this moves into a package (the code-split's `config.py`), a reader that did
#    `from SparingHorse import RUNALYZE_TOKEN` holds a COPY of the binding, and every later save
#    updates a name that reader will never look at again. Rebinding module globals is a design that
#    only works while everything shares one module object.
# So: one immutable snapshot, swapped by a single assignment. A reader takes the snapshot ONCE and
# reads fields off it — whatever it does next, those fields are all from the same generation. The
# generation counter is what lets the cached HTTP session and LLM client notice they are stale;
# before this, `_http()` baked the token into its session headers at first build and never rebuilt
# it, so a Runalyze token changed in the Settings window kept authenticating REST calls with the OLD
# token until someone restarted the process. (`_mcp_headers` read the global per call, so MCP picked
# it up and REST did not — the inconsistency that gives that bug away.)
RuntimeConfig = namedtuple("RuntimeConfig",
                           "athlete_context house_url house_name private_url "
                           "sync_tz runalyze_token anthropic_api_key generation")

_config_lock = threading.Lock()   # serializes the read-modify-write of a swap, not the reads

_CONFIG = RuntimeConfig(
    athlete_context=os.environ.get("SH_ATHLETE_CONTEXT", "").strip(),
    house_url=os.environ.get("SH_HOUSE_URL", ""),
    house_name=os.environ.get("SH_HOUSE_NAME", ""),
    private_url=os.environ.get("SH_PRIVATE_URL", ""),
    sync_tz=None,                 # set just below, once ZoneInfo + the parser are defined
    runalyze_token=os.environ.get("RUNALYZE_TOKEN", ""),
    anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
    generation=0,
)


def config():
    """The current runtime config. Take it ONCE at the top of a request, a job or a helper and read
    every field off that one snapshot: a save swaps the whole object in a single assignment, so one
    snapshot is never half-old — while two separate `config().x` reads can still straddle a save."""
    return _CONFIG


def _config_swap(**changes):
    """Publish a NEW config: build it off the current one, bump the generation, assign once. The lock
    covers the read-modify-write (two concurrent saves must not each build off the same base); the
    assignment itself is what readers rely on, and that is atomic without them taking any lock."""
    global _CONFIG
    with _config_lock:
        _CONFIG = _CONFIG._replace(generation=_CONFIG.generation + 1, **changes)
    return _CONFIG


_session = None
_session_gen = -1        # the config generation `_session` was built for (TECH-4)


def _http():
    global _session, _session_gen
    cfg = config()
    # TECH-4 — the token rides in the session HEADERS, so the session belongs to the generation that
    # supplied it: a key changed in the Settings window must not keep authenticating with the old one.
    if _session is None or _session_gen != cfg.generation:
        s = requests.Session()
        retries = Retry(total=2, backoff_factor=0.8,
                        status_forcelist=(429, 500, 502, 503, 504),
                        allowed_methods=frozenset(["GET"]))
        s.mount("https://", HTTPAdapter(max_retries=retries))
        s.headers.update({
            "token": cfg.runalyze_token,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": USER_AGENT,
        })
        _session, _session_gen = s, cfg.generation
    return _session

# ── Runalyze REST client ────────────────────────────────────────────────────
class RunalyzeError(RuntimeError):
    pass


def _get(path, params=None, timeout=25):
    """GET a Runalyze Personal API endpoint as JSON. Auth via the `token` header."""
    if not config().runalyze_token:
        raise RunalyzeError("RUNALYZE_TOKEN is not set")
    url = f"{RUNALYZE_BASE}/{path.lstrip('/')}"
    try:
        r = _http().get(url, params=params, timeout=timeout)
    except requests.RequestException as e:
        raise RunalyzeError(f"network error on {path}: {e}") from e
    if r.status_code != 200:
        raise RunalyzeError(f"HTTP {r.status_code} on {path}: {r.text[:200]!r}")
    return r.json()


def fetch_statistics_current():
    """The 'current shape' object — all of Runalyze's computed metrics."""
    return _get("statistics/current")


# ── MCP client (only for per-point activity `streams`) ───────────────────────
# The REST trackdata endpoint is scope-gated (403); the per-point trace (HR/pace/cadence vs
# distance) is only reachable via the MCP server. Used solely for the latest-activity hover
# profiles — everything else stays on the REST path. Bearer auth = "pt#" + the personal token.
MCP_URL = "https://runalyze.com/mcp"
_mcp_session = None


def _mcp_headers():
    h = {"Authorization": f"Bearer pt#{config().runalyze_token}", "Content-Type": "application/json",
         "Accept": "application/json, text/event-stream", "User-Agent": USER_AGENT}
    if _mcp_session:
        h["Mcp-Session-Id"] = _mcp_session
        h["Mcp-Protocol-Version"] = "2025-06-18"
    return h


def _mcp_parse(text):
    if text.lstrip().startswith("{"):
        return json.loads(text)
    # SSE framing → concatenate data: lines
    data = "".join(l[5:] for l in text.splitlines() if l.startswith("data:"))
    return json.loads(data)


_mcp_lock = threading.Lock()    # TECH-4 — one initialize at a time (see _mcp_init)


def _mcp_init():
    """(Re)establish the MCP session. TECH-4 — SERIALIZED: a page-load profile fetch and the nightly
    sync can both find a dead session and re-initialize at once, and the two handshakes then race to
    assign `_mcp_session` — the loser's id is what sticks, pointing at a session the server has
    already been told to forget. Under the lock the second caller waits and then uses the first
    caller's fresh session, which is also one fewer handshake against Runalyze."""
    global _mcp_session
    with _mcp_lock:
        return _mcp_init_locked()


def _mcp_init_locked():
    global _mcp_session
    # A NEW InitializeRequest carries no Mcp-Session-Id (MCP spec) — and the stale id is exactly what a
    # re-init exists to shed. Before 0.27.1 the old id rode along on the new initialize and was never
    # cleared, so a session the server had expired stayed sticky until restart (Gemini review #7).
    _mcp_session = None
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "sparinghorse", "version": "0.1"}}}
    r = _http().post(MCP_URL, json=body, headers=_mcp_headers(), timeout=30)
    if r.status_code >= 400:
        raise RunalyzeError(f"MCP initialize HTTP {r.status_code}: {r.text[:200]!r}")
    _mcp_session = r.headers.get("Mcp-Session-Id")
    _http().post(MCP_URL, json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                 headers=_mcp_headers(), timeout=30)


def _mcp_post(body, timeout):
    """One JSON-RPC round trip → (parsed body, None) or (None, why). A non-2xx status or an unparseable
    body (a 404 'Not Found' for a dead session) is a reason to re-initialize, not a crash — before
    0.27.1 the parse raised ValueError BEFORE the re-init path, so one expired session failed every
    later MCP read (hover profiles, LTHR derive, §RD, the health/sleep sync) until restart."""
    r = _http().post(MCP_URL, json=body, headers=_mcp_headers(), timeout=timeout)
    if r.status_code >= 400:
        return None, f"HTTP {r.status_code}: {r.text[:120]!r}"
    try:
        return _mcp_parse(r.text), None
    except ValueError as e:
        return None, f"unparseable body: {e}"


def mcp_call(tool, args):
    """Call an MCP tool, returning its structuredContent. A dead session (non-2xx, non-JSON body, or a
    JSON-RPC error) re-initializes ONCE and retries; a second failure raises RunalyzeError — every
    caller catches it — rather than a KeyError/ValueError from inside the parse."""
    if not _mcp_session:
        _mcp_init()
    body = {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"name": tool, "arguments": args}}
    d, err = _mcp_post(body, 45)
    if err or "error" in d:                      # likely stale session → re-init once
        _mcp_init()
        d, err = _mcp_post(body, 45)
        if err:
            raise RunalyzeError(f"MCP {tool}: {err}")
        if "error" in d:
            raise RunalyzeError(f"MCP {tool}: {d['error']}")
    res = d.get("result", {})
    return res.get("structuredContent") or json.loads(res["content"][0]["text"])


CAD_ONE_LEG_BELOW = 120   # spm — nobody runs under it, no leg turns over that often a minute


def cadence_is_halved(values):
    """Runalyze relays running cadence as a one-leg count (strides a minute) from Suunto and from an
    uploaded COROS file alike, while other sources carry full steps per minute. So decide by magnitude,
    as `cadence_rows` and `parse_fit` already do: `values` is one reading or a stream, and a median under
    CAD_ONE_LEG_BELOW is a one-leg count. None, non-numbers and non-positive reads are ignored."""
    if not isinstance(values, (list, tuple)):
        values = [values]
    v = sorted(x for x in values
               if isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0)
    if not v:
        return False
    n = len(v)
    med = v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2
    return med < CAD_ONE_LEG_BELOW


# §RD2 — RUNALYZE'S MCP STOPPED SHIPPING STREAMS BY DEFAULT. Observed 2026-08-25 on the day's own
# run: every array empty, `streams_included: false`, `returned_points: 0` — while `streams_meta`
# listed ten recorded channels over 2090 samples. Nothing had failed; the tool simply grew an
# opt-in, because raw streams are too large to return unasked. Everything downstream of a stream
# (the route map, the pace/HR profile, the §RD read-back) went quietly blank on the next run.
# Fields not recorded for an activity are IGNORED by the server rather than rejected, so one list
# serves every device — `elevation_corrected` is absent from a Suunto upload and costs nothing.
# SH-39 — the belt's running dynamics (ground contact time, vertical oscillation) ride the same
# rule: a wrist-only run simply has no such stream, and the ask costs nothing there.
RD_STREAM_FIELDS = ("distance", "time", "heart_rate", "cadence",
                    "elevation_corrected", "elevation_original", "latitude", "longitude",
                    "ground_contact_time", "vertical_oscillation")
RD_STREAM_POINTS = 1000          # the documented maximum; the server trims to its own budget


def activity_details(activity_id, streams=True):
    """One activity from the MCP, WITH its per-sample streams unless a caller only wants the
    summary (the HR-zone distribution read, which would pay for streams it never opens)."""
    args = {"activity_id": int(activity_id)}
    if streams:
        args.update(include_streams=True, stream_fields=list(RD_STREAM_FIELDS),
                    max_stream_points=RD_STREAM_POINTS)
    det = mcp_call("get_activity_details", args)
    return det.get("activity", det)


def streams_are_final(act):
    """Did this read settle the question of whether the activity HAS streams? An empty read while
    `streams_meta.available` still lists channels is a NOT-YET (an upload still landing, an opt-in
    we forgot to send) — cache that as a verdict and the run stays mapless and unread forever, on a
    row nothing will ever revisit. An activity that genuinely records none (a manual entry) settles
    on the first read and must never be re-fetched on every view."""
    return bool(act.get("streams")) or not ((act.get("streams_meta") or {}).get("available"))


# Bump when activity_profile's shape changes (new channel etc.) so cached profiles in trackcache
# that predate the bump are re-fetched instead of served stale. v2 = elevation; v3 = route path
# (lat/long); v4 = belt running dynamics (GCT/VO); v5 = cadence unit decided by magnitude (a one-leg
# count cached as steps per minute).
PROFILE_VERSION = 5


def activity_profile(activity_id, n=120):
    """Downsampled pace/HR/cadence/elevation-vs-distance profile for one activity (via MCP streams).
    Returns {dist[], pace[], hr[], cadence[], elevation[], path[], gct[], vo[], hr_avg, v, has_*} —
    pace in sec/km, dist in km, elevation in metres, gct in ms, vo in cm (SH-39 belt dynamics)."""
    act = activity_details(activity_id)
    s = act.get("streams") or {}
    dist, tim, hr, cad = (s.get("distance") or [], s.get("time") or [],
                          s.get("heart_rate") or [], s.get("cadence") or [])
    cad_mult = 2 if cadence_is_halved(cad) else 1
    # SH-39 — the belt's running dynamics: ground contact time (ms) and vertical oscillation (mm,
    # normalised to cm below). Absent streams on wrist runs leave both lists empty.
    gcts, vos = s.get("ground_contact_time") or [], s.get("vertical_oscillation") or []
    # DEM/barometric-corrected altitude first, raw GPS altitude as fallback (metres). Pick the first
    # channel that actually carries values — a present-but-all-null list (no DEM correction happened)
    # must not shadow a populated original.
    elev = next((a for a in (s.get("elevation_corrected"), s.get("elevation_original"))
                 if a and any(v is not None for v in a)), [])
    lat, lon = s.get("latitude") or [], s.get("longitude") or []   # GPS track for the route map
    if not dist or not tim or len(dist) != len(tim):
        return {"dist": [], "pace": [], "hr": [], "cadence": [], "elevation": [], "path": [],
                "gct": [], "vo": [], "has_gct": False, "has_vo": False,
                "has_gps": False, "hr_avg": act.get("average_heart_rate"), "v": PROFILE_VERSION,
                "streams_final": streams_are_final(act)}
    total = dist[-1] or 1
    km = total > 100  # distance likely in metres if it exceeds 100 → normalise to km
    scale = 1000.0 if km else 1.0
    out_d, out_p, out_h, out_c, out_e, out_path = [], [], [], [], [], []
    out_g, out_v = [], []
    for i in range(n):
        target = total * i / (n - 1)
        # nearest index by distance
        j = min(range(len(dist)), key=lambda k: abs(dist[k] - target))
        j2 = min(len(dist) - 1, j + max(1, len(dist) // n))
        dd = (dist[j2] - dist[j]) / scale
        dt = tim[j2] - tim[j]
        pace = (dt / dd) if dd > 0 else None  # sec/km
        out_d.append(round(dist[j] / scale, 3))
        out_p.append(round(pace) if pace and pace < 1200 else None)
        out_h.append(hr[j] if j < len(hr) else None)
        cv = cad[j] if j < len(cad) else None
        out_c.append(cv * cad_mult if cv is not None else None)
        out_e.append(round(elev[j], 1) if j < len(elev) and elev[j] is not None else None)
        # a stopped/walking sample logs 0 → None, like the other channels' gaps
        gv = gcts[j] if j < len(gcts) else None
        out_g.append(int(gv) if gv is not None and gv > 0 else None)
        vv = vos[j] if j < len(vos) else None
        out_v.append(round(vv / 10, 1) if vv is not None and vv > 0 else None)
        if j < len(lat) and j < len(lon) and lat[j] is not None and lon[j] is not None:
            out_path.append([round(lat[j], 5), round(lon[j], 5)])   # ~1 m precision, small payload
    return {"dist": out_d, "pace": out_p, "hr": out_h, "cadence": out_c, "elevation": out_e,
            "path": out_path, "gct": out_g, "vo": out_v,
            "hr_avg": act.get("average_heart_rate"), "v": PROFILE_VERSION,
            "has_pace": any(p for p in out_p), "has_hr": any(h for h in out_h),
            "has_cadence": any(c for c in out_c),
            "has_elevation": any(e is not None for e in out_e),
            "has_gct": any(g is not None for g in out_g),
            "has_vo": any(v is not None for v in out_v),
            "has_gps": len({tuple(p) for p in out_path}) >= 2}   # ≥2 distinct points = a real route


# ── §RD — workout-structure classifier ("read the run back") ─────────────────
# Decode a recorded run's pace profile into the plan's OWN session vocabulary (easy/long/tempo/
# interval/long_mp). Two deliberately separate passes: STRUCTURE first by CONTRAST — a sustained
# relative pace shift opens a block, no pace table involved, so straddling a zone boundary can't
# split a rep — then NAMING, each block labeled against the runner's pace zones AS OF that date
# (zones move with fitness, so "what counts as tempo" tracks the athlete, not a constant).
# Pace-only structure (grade-adjusted where the elevation stream exists — hills must not fake
# intervals); HR rides along per segment for the private effort monitor but is never a structure
# input (HR lags short reps). Versioned in structcache; classified at sync for new runs, lazily on
# first view for old ones.
STRUCT_VERSION = 12  # v12: THE FINISH THAT CLEARS THE BAR. A long run with a finish by heart rate
#                      read as intervals (an opening surge plus the finish: two blocks over the 10 %
#                      bar) or as a tempo (a finish broken by short surges). `_mp_finish` now reads
#                      the unfused blocks, carries across short stumbles, and is taken beside the
#                      10 % pass when the blocks outside the finish are too short to be a session.
#                      Known limit: a smooth finish under about 5 % contrast opens no block and reads
#                      as a plain long run.
#                      v11 (2026-10-19): THE MP FINISH UNDER THE WORK BAR. My 18 Oct long_mp
#                      (46 min @5:41 after 2 h @6:10) read back as "Long run": the finish was 8.4%
#                      faster than the baseline and work needs 10%. A trailing marathon-zone stretch
#                      after a real easy base is now an MP finish at ≥ RD_FINISH_CONTRAST (5%),
#                      tried only when the 10% pass finds no work.
#                      v10 (2026-10-06): THE BASELINE WAS THE REPS. My 10×3min VO₂ session read back
#                      as "Easy run · 73min @5:38/km · 3× strides": its easy running was spread over
#                      several pace levels (warm-up, jogged then walked recoveries, a hard finish),
#                      none reaching the baseline floor, so the reps' own level became the baseline
#                      and nothing was 10% faster than it. A work-zone baseline now yields to the
#                      easy-named blocks, pooled, when they carry the floor between them.
#                      v9 (2026-08-26): THE DOUBLE-COUNT. My 4×2min VO₂ session read back as "3×
#                      reps + 4× strides" — the same 2 minutes counted on both axes, and one rep
#                      lost entirely. Two independent causes, one symptom:
#                      (1) A REP IS CONTIGUOUS WORK, NOT ONE BLOCK. Segmentation cuts on contrast,
#                      so rep 1 (out hard, then settling: 45s @4:51 + 90s @5:21) split in two, each
#                      fragment fell under RD_MIN_WORK_S alone, and both were re-labelled warm-up.
#                      Adjacent fast blocks carry no recovery between them, so they are one effort:
#                      fuse first, apply the length floor after. The lost rep was the SLOWEST, so
#                      the effort monitor's work pace read 4:53 instead of 4:58 and called an
#                      on-target session too_hard — by 0.04 s/km (§6m, my 2026-08-26 report).
#                      (2) THE PEAK INSIDE A REP IS NOT A STRIDE. The stride pass ran before the
#                      block grammar and counted peaks anywhere; a rep's summit clears every stride
#                      gate (short, prominent, cadence up). It now runs after work detection and
#                      skips the frames the reps already own.
#                      v8 (2026-07-23): the workout ENDS — a trailing work-zone block whose gap since
#                      the previous rep dwarfs the session's own rest scale (≥ RD_TAIL_REST_MIN_S and
#                      ≥ RD_TAIL_REST_FACTOR × the longest real inter-rep rest) is cooldown drift,
#                      not a rep. First live §SJ-era interval read (2026-07-22): the uphill run-home
#                      flattened for its last 800m, pace jumped ~50s/km at unchanged effort (HR still
#                      172 from the reps), and 1:45 @5:55 after 10min of easy running minted rep 3 of
#                      a 2-rep VO₂ session. The v5 baseline fix caught the same ghost when the
#                      CONTRAST was wrong; this catches it when the contrast is honest but the
#                      session grammar had no notion of "over".
#                      v7 (2026-07-20, same night): a SHORT stride-dense recording (≥4 counted
#                      strides in ≤ RD_STRIDES_SHORT_S) reads Strides regardless of base pace, and
#                      the strides check now precedes the wall-to-wall-hard return (which also
#                      carries the stride fields now) — the first live 1+1 part (6 strides, jog
#                      recovery, 6min) had read "tempo, no easy bracket" with stride_reps dropped.
#                      ALSO v7 (my ground truth: 10 run, 6 counted; my hint "look at
#                      cadence"): the cadence-burst pass — sub-frame rests alias strides into pace
#                      blends, the raw ~1Hz cadence stream doesn't; bursts ≥10% over the local
#                      cadence floor, 5–60s wide, pace-corroborated at half the stride bar,
#                      deduped against pace-counted centers. Pace stays primary.
#                      v6 (2026-07-20, §SJ/§SQ): per-stride execution detail (`stride_reps`: peak
#                      pace + pre-stride floor HR + post-peak HR in a lag window + recovery floor)
#                      computed AT CLASSIFY TIME — frames aren't persisted, so a view-time read
#                      would need a re-fetch; the version bump makes old cached reads lazily
#                      re-classify on first view (the v4→v5 rollout pattern).
#                      v5 (2026-07-14): baseline = the whole slowest LEVEL's time/distance pace, not
#                      the anchor block's own — a 2-min float anchored the baseline on the first live
#                      §RD read and promoted a marathon-pace run-home to work rep 3 (n_work 3, want 2).
#                      v4 (2026-07-05): fused stride clusters counted by INTERNAL peaks (a wide
#                      episode was discarded whole — 6 of my real 11 counted at full streams),
#                      dedicated "Strides" kind + set grouping "(5+6)" + strides-only pace, per the
#                      my spec. v3: cadence corroboration (GPS spikes). v2: honest pace.
RD_FRAME_S = 15            # analysis frame: one pace sample per 15s slab
RD_CONTRAST = 0.08         # relative sustained pace shift that opens a new block
RD_SUSTAIN_FRAMES = 3      # the shift must hold ~45s — GPS jitter and a 10s surge don't cut
RD_MIN_BLOCK_S = 45        # shorter blocks are absorbed into the nearer-pace neighbour
# Strides are counted the way I read the chart (my 2026-07-05 framing): a GLOBAL peak
# pass — short, prominent speed peaks over the local valley floor, width judged on the time axis,
# cadence countersigning. (The earlier incremental burst state leaked half a real session's
# strides through merges/voids/resets, then pace-only bars counted GPS spikes.)
RD_STRIDE_PEAK = 0.22      # a stride peak rides ≥22% over the local floor (raw grade-adjusted
#                            speed) — genuine strides run 25–40% over easy; 10–20% texture doesn't.
RD_STRIDE_MAX_S = 60       # a peak wider than this is a REP, not a stride — the block grammar owns
#                            it (plan vocabulary: reps ≥ ~2min; strides ≈ 15–30s + frame smear)
RD_STRIDE_FLOOR_WIN = 10   # ± frames (≈ ±2.5min) for the rolling-median valley floor — strides are
#                            short, so the local median sits on the easy/recovery floor around them
RD_STRIDE_CAD = 0.06       # cadence must corroborate: a stride is legs turning over faster
#                            (typically +10–20% spm), a GPS speed spike leaves cadence flat — pace
#                            alone counted 4 spikes on my no-strides 2026-07-04 run even at the
#                            22% bar. Applied only when the cadence stream is present; ratio-based,
#                            so one-leg (halved) cadence sources compare cleanly.
RD_STRIDE_DIP = 0.10       # inside a FUSED fast episode (strides bridged by a quick recovery),
#                            consecutive speed maxima separated by a ≥10% dip count individually —
#                            the athlete can't run two strides without slowing between; a wide episode was
#                            previously discarded whole (6 of my real 11 counted, 2026-07-05)
RD_STRIDES_SESSION_MIN = 4 # ≥ this many strides over a NON-easy base (slower than the easy zone's
#                            slow edge = walking/standing recovery, not an easy run) ⇒ the run IS
#                            a strides session — my spec: "Strides — 18min @7:53/km · 11× strides
#                            (5+6) @4:20/km". Strides sprinkled on a genuine easy run stay "Easy
#                            run · N× strides".
RD_STRIDES_SHORT_S = 720   # ≤ this long AND ≥ SESSION_MIN counted strides ⇒ Strides REGARDLESS of
#                            the base pace (§SJ, first live 1+1 2026-07-20): a 6-min jog-recovery
#                            strides part smears stride speed into every 15s block — the blend read
#                            "threshold wall-to-wall" and the tempo branch won its race against the
#                            stride count. Inside ~12min there is no easy run to protect, and a
#                            genuine short tempo counts ~0 stride peaks (width + cadence gates), so
#                            the counted-strides discriminator is decisive on its own.
RD_STRIDE_SET_GAP = 1.4    # a gap between strides > 1.4× the median gap (and >90s) starts a new
#                            SET — the "(5+6)" grouping; uniform gaps read as one set
# §RD v7 cadence-burst counting (my hint, 2026-07-20: I ran 10, frames counted 6 — rests
# shorter than the 15s grid alias every other stride into a blend; the RAW ~1Hz cadence stream
# still shows one distinct high-cadence run per stride). Pace stays PRIMARY; a cadence burst only
# counts with pace corroboration (half the stride bar), so a flat-pace cadence flutter never does.
RD_STRIDE_CAD_BURST = 0.10  # a burst rides ≥10% over the local cadence floor (strides +10–20% spm)
RD_STRIDE_BURST_MIN_S = 5   # … sustained ≥5s (a stride is 15–25s of fast legs; bounce is shorter)
RD_STRIDE_BURST_PAD = 20    # a burst within ±20s of a pace-counted stride IS that stride (dedupe):
#                             the pace center is frame-quantized (an episode's centre can sit ~15s
#                             off the burst midpoint), while real consecutive strides are ≥~30s
#                             apart — so ±20s merges duplicates without eating a neighbour
RD_MIN_RUN_S = 600         # under 10 minutes there's no structure worth reading
RD_LONG_MIN = 85           # a uniform easy run at/over this many minutes is a "long" run
RD_MP_BASE_MIN = 30        # long_mp needs at least this much easy base before the MP finish
RD_PAUSE_PACE = 1200       # slower than 20:00/km = standing/pause frame (breaks blocks)
RD_GOOD_VALID = 0.9        # ≥ this share of readable frames ⇒ "good" read; ≥0.7 ⇒ "rough"
RD_WORK_ZONES = ("marathon", "threshold", "interval")   # the zones a work block can be named
RD_WORK_CONTRAST = 0.10    # a WORK block must be ≥10% faster than the run's own easy baseline —
#                            a zone label alone is NOT work: at low fitness the athlete's ordinary easy-pace
#                            drift crosses easy_top (the easy-days-run-hard pattern the effort
#                            monitor owns), and calling that "intervals" misreads a plain easy run.
#                            Structure is what the athlete SEE in the pace chart: contrast. Zones only name it.
RD_BASE_MIN_SHARE = 0.25   # the baseline = the SLOWEST pace level carrying ≥ this share of the run
#                            (or ≥10min) — so a 15min wu + 30min tempo still baselines on the wu side
RD_MIN_WORK_S = 100        # a work REP is ≥ ~2min in the plan's vocabulary (DAVIS_BASE_VO2_REP_MIN);
#                            margin under 120 for frame quantization. Shorter fast blocks = surges/
#                            smeared strides, never session elements.
RD_MIN_TEMPO_S = 480       # a LONE continuous work block must be ≥ ~8min (the plan's smallest tempo/
#                            MP element) — a single 3min surge is not a tempo session
RD_FINISH_CONTRAST = 0.05  # §RD v11 — a trailing MARATHON-ZONE stretch (≥ RD_MIN_TEMPO_S, after ≥
#                            RD_MP_BASE_MIN of running) is an MP finish at ≥5% faster than the
#                            baseline: half the work bar, because the finish's place in the run and its
#                            zone name already rule out easy-day drift. A run with a 5–10% finish and
#                            no other work was "Long run" (18 Oct: 8.4%); a 2–3% marathon-zone tail
#                            (13 Sep, 6:15 after 6:24) stays an easy long run.
RD_FINISH_GAP_S = 45       # §RD v12 — a block this short or shorter does not break a finish that
#                            runs on either side of it (a gel, a crossing, a hill)
RD_TAIL_REST_MIN_S = 480   # a trailing "rep" is cooldown drift once the gap since the previous rep
#                            is ≥8min AND ≥ the factor × the session's own longest inter-rep rest —
#                            nobody floats 8 minutes between VO₂ reps (2026-07-22 live: the flat last
#                            800m of an uphill run-home read as rep 3 of a 2-rep session)
RD_TAIL_REST_FACTOR = 3    # …judged against the session's OWN rest scale, so long-recovery formats
#                            (5min jog VO₂ classics) keep their genuine final reps


def _rd_median(xs):
    s = sorted(xs)
    n = len(s)
    return None if not n else (s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0)


def _rd_frames(streams, min_s=RD_MIN_RUN_S):
    """Raw MCP streams → 15s frames of grade-adjusted pace (sec/km) + hr + km, by INTERPOLATING the
    cumulative distance/elevation/HR at the frame edges — so any sampling density works (1Hz Suunto,
    battery-save every 25s, whatever). A frame across a recording gap where the runner stood still
    reads slower than RD_PAUSE_PACE ⇒ None (pauses break blocks, never join them). Distance
    normalised with the same >100 ⇒ metres heuristic as activity_profile; grade adjustment is a
    Minetti-lite cost factor (1 + 0.029g + 0.0015g², g clamped ±15%) so a hill reads as its flat-
    equivalent effort pace. Returns (frames, valid_share)."""
    dist, tim, hr = streams.get("distance") or [], streams.get("time") or [], streams.get("heart_rate") or []
    cad = streams.get("cadence") or []
    elev = next((a for a in (streams.get("elevation_corrected"), streams.get("elevation_original"))
                 if a and any(v is not None for v in a)), [])
    pts = [(tim[i], dist[i],
            hr[i] if i < len(hr) else None,
            elev[i] if i < len(elev) else None,
            cad[i] if i < len(cad) else None)
           for i in range(min(len(dist), len(tim)))
           if tim[i] is not None and dist[i] is not None]
    pts = [p for i, p in enumerate(pts) if i == 0 or p[0] > pts[i - 1][0]]   # strictly increasing t
    if len(pts) < 2:
        return [], 0.0
    t0, total_t = pts[0][0], pts[-1][0] - pts[0][0]
    if not total_t or total_t < min_s:      # §SJ: a grouped part reads under a relaxed floor —
        return [], 0.0                      # the group supplies the context this bar demands
    m_scale = 1.0 if (pts[-1][1] or 0) > 100 else 1000.0     # metres already, or km → metres
    nf = int(total_t // RD_FRAME_S)
    import bisect
    times = [p[0] for p in pts]

    def interp(t, chan):
        i = max(0, min(len(pts) - 2, bisect.bisect_right(times, t) - 1))
        a, b = pts[i], pts[i + 1]
        va, vb = a[chan], b[chan]
        if va is None or vb is None:
            return va if vb is None else vb
        if b[0] == a[0]:
            return va
        w = (t - a[0]) / (b[0] - a[0])
        return va + (vb - va) * max(0.0, min(1.0, w))

    frames, valid = [], 0
    for k in range(nf):
        ta, tb = t0 + k * RD_FRAME_S, t0 + (k + 1) * RD_FRAME_S
        da = interp(ta, 1)
        db_ = interp(tb, 1)
        ea, eb = interp(ta, 3), interp(tb, 3)
        hm = interp((ta + tb) / 2.0, 2)
        cm = interp((ta + tb) / 2.0, 4)
        f = {"pace": None, "hr": round(hm) if hm else None,
             "cad": round(cm, 1) if cm else None, "km": 0.0, "t": ta}
        if da is not None and db_ is not None:
            dd = max(0.0, (db_ - da) * m_scale)
            f["km"] = dd / 1000.0
            if dd > 0:
                pace = RD_FRAME_S / dd * 1000.0              # sec/km, raw
                if ea is not None and eb is not None and dd > 5:
                    g = max(-15.0, min(15.0, (eb - ea) / dd * 100.0))
                    cost = max(0.6, min(1.6, 1 + 0.029 * g + 0.0015 * g * g))
                    pace /= cost                             # uphill ⇒ faster flat-equivalent
                if pace < RD_PAUSE_PACE:
                    f["pace"] = pace
                    valid += 1
        frames.append(f)
    for f in frames:
        f["raw"] = f["pace"]           # pre-smooth pace: STRIDE detection reads this — the median
    #                                    smooth below would flatten a genuine 1–2-frame burst into
    #                                    its neighbour mixture and cap its peak under any honest bar
    if len(frames) >= 3:                                     # 3-point median smooth (jitter, not shape)
        sm = [f["pace"] for f in frames]
        for i in range(1, len(frames) - 1):
            trio = [p for p in (sm[i - 1], sm[i], sm[i + 1]) if p is not None]
            if frames[i]["pace"] is not None and len(trio) == 3:
                frames[i] = {**frames[i], "pace": _rd_median(trio)}
    return frames, (valid / nf if nf else 0.0)


def _rd_strides(frames, cad_pts=None, exclude=None):
    """Strides counted the way I read the chart (my 2026-07-05 framing: 'count the
    peaks, look at the time axis'): a GLOBAL peak pass over the RAW grade-adjusted speed, not
    incremental burst state (which leaked half a real session's strides through merges and
    resets). Per frame the valley FLOOR is the rolling ±RD_STRIDE_FLOOR_WIN median — strides are
    short, so the local median sits on the easy/recovery floor. A maximal run of frames riding
    ≥ RD_STRIDE_PEAK over the floor, no wider than RD_STRIDE_MAX_S (wider = a rep, the block
    grammar owns it), countersigned by a cadence rise over the surrounding frames (GPS spikes
    leave cadence flat), counts as ONE stride — and a WIDER episode is a fused cluster whose
    internal dip-separated peaks each count (my real 5+6 session fused at full resolution).
    v7: `cad_pts` (raw (t, cadence) samples) adds the CADENCE-BURST pass — rests shorter than
    the 15s frame grid alias strides into pace blends (my real 10 counted 6), but the ~1Hz
    cadence stream keeps one distinct high-cadence run per stride; bursts are pace-corroborated
    (half the stride bar) and deduped against pace-counted centers, so pace stays primary and a
    flat-pace cadence flutter never counts. Returns {"n", "sets", "pace", "reps"}.
    v9: `exclude` — frame ranges [i0, i1) the BLOCK grammar has already claimed as work reps. The
    peak inside a rep is that rep's own summit, not a stride: it is short, it rides far over the
    local floor, and its cadence rises, so every gate here passes and the same 2 minutes got
    counted twice — once as a rep, once as a stride (my 4×2min VO₂ read back "3× reps + 4×
    strides", 2026-08-25)."""
    spd = [(1000.0 / f["raw"]) if f.get("raw") else None for f in frames]
    cads = [f.get("cad") for f in frames]
    n, W = len(frames), RD_STRIDE_FLOOR_WIN
    fast, floors = [False] * n, [None] * n
    for i in range(n):
        if spd[i] is None:
            continue
        loc = [s for s in spd[max(0, i - W):i + W + 1] if s is not None]
        floor = _rd_median(loc)
        floors[i] = floor
        if floor and spd[i] >= floor * (1 + RD_STRIDE_PEAK):
            fast[i] = True
    centers, ep_frames = [], []           # one center per counted stride + all counted fast frames
    i = 0
    while i < n:
        if not fast[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and fast[j + 1]:
            j += 1
        # cadence countersign at EPISODE level (GPS spikes don't come as dipped clusters)
        cref = [c for c in (cads[max(0, i - W):i] + cads[j + 1:j + W + 1]) if c]
        cpk = max((c for c in cads[i:j + 1] if c), default=None)
        if (cref and cpk) and cpk < _rd_median(cref) * (1 + RD_STRIDE_CAD):
            i = j + 1
            continue
        if (j - i + 1) * RD_FRAME_S <= RD_STRIDE_MAX_S:
            centers.append((i + j) / 2.0)
        else:
            # a FUSED cluster (strides bridged by a quick recovery): count the INTERNAL peaks —
            # local speed maxima separated by a ≥RD_STRIDE_DIP dip, the chart-read inside the blob
            maxima = [k for k in range(i, j + 1)
                      if spd[k] is not None
                      and (k == i or (spd[k - 1] or 0) <= spd[k])
                      and (k == j or spd[k] >= (spd[k + 1] or 0))]
            kept = []
            for m in maxima:
                if not kept:
                    kept.append(m)
                    continue
                between = [s for s in spd[kept[-1]:m + 1] if s is not None]
                dip_ok = between and min(between) <= min(spd[kept[-1]], spd[m]) * (1 - RD_STRIDE_DIP)
                if dip_ok:
                    kept.append(m)
                elif spd[m] > spd[kept[-1]]:
                    kept[-1] = m                             # same peak, better summit
            centers.extend(float(m) for m in kept)
        ep_frames.extend(range(i, j + 1))
        i = j + 1
    # ── the cadence-burst pass (v7) — recover strides the frame grid aliased away ──
    if cad_pts and any(cads):
        t_org = frames[0].get("t", 0.0)

        def _p25(vals):       # the RECOVERY-quartile floor: in a DENSE strides region (~50% of a
            s = sorted(vals)  # window is stride content) the rolling MEDIAN is itself stride-
            return s[len(s) // 4] if s else None   # polluted and the threshold inflates past the
        #                                            bursts it exists to find; p25 sits on recovery

        def cfloor(k):
            loc = [c for c in cads[max(0, k - W):k + W + 1] if c]
            return _p25(loc)

        runs, cur = [], None
        for t, c in cad_pts:
            k = max(0, min(n - 1, int((t - t_org) // RD_FRAME_S)))
            fl = cfloor(k)
            if fl and c >= fl * (1 + RD_STRIDE_CAD_BURST):
                cur = [t, t] if cur is None else [cur[0], t]
            elif cur:
                runs.append(cur)
                cur = None
        if cur:
            runs.append(cur)
        for a, b in runs:
            if not (RD_STRIDE_BURST_MIN_S <= b - a <= RD_STRIDE_MAX_S):
                continue          # too brief = bounce; too wide = a rep, the block grammar owns it
            fidx = max(0.0, min(n - 1.0, ((a + b) / 2.0 - t_org) / RD_FRAME_S))
            if any(abs(fidx - c0) * RD_FRAME_S <= RD_STRIDE_BURST_PAD for c0 in centers):
                continue          # the pace pass already counted this stride
            # pace corroboration at HALF the stride bar, against the recovery-quartile speed floor
            # (the median floor is blend-inflated in exactly the dense regions this pass serves).
            # Judged on the FASTEST frame the burst touches — a burst straddles two frames and the
            # rounded midpoint can land on the mostly-recovery one (the same aliasing again). The
            # blended frame under a real stride rides clearly over the recovery floor; a flat-pace
            # cadence flutter does not.
            f_lo = max(0, min(n - 1, int((a - t_org) // RD_FRAME_S)))
            f_hi = max(f_lo, min(n - 1, int((b - t_org) // RD_FRAME_S)))
            smax = max((s for s in spd[f_lo:f_hi + 1] if s is not None), default=None)
            p25f = _p25([s for s in spd[max(0, f_lo - W):f_hi + W + 1] if s is not None])
            if smax is None or not p25f or smax < p25f * (1 + RD_STRIDE_PEAK / 2):
                continue
            centers.append(fidx)
        centers.sort()
    # v9 — drop what the block grammar already owns. A rep's summit satisfies every stride gate
    # (short, prominent, cadence up), so without this the same effort is counted on both axes and
    # the strides-only pace is contaminated by rep frames.
    if exclude:
        def _claimed(k):
            return any(a <= k < b for a, b in exclude)
        centers = [c for c in centers if not _claimed(c)]
        ep_frames = [k for k in ep_frames if not _claimed(k)]
    if not centers:
        return {"n": 0, "sets": [], "pace": None, "reps": []}
    # set grouping: a gap clearly longer than the typical stride cadence starts a new set
    sets, cur_set = [], 1
    gaps = [(centers[k + 1] - centers[k]) * RD_FRAME_S for k in range(len(centers) - 1)]
    med_gap = _rd_median(gaps) if gaps else None
    for g in gaps:
        if med_gap and g > max(RD_STRIDE_SET_GAP * med_gap, 90):
            sets.append(cur_set)
            cur_set = 1
        else:
            cur_set += 1
    sets.append(cur_set)
    # strides-only pace: time over distance across the counted fast frames
    sec = len(ep_frames) * RD_FRAME_S
    km = sum(frames[k]["km"] for k in ep_frames)
    # §SQ — per-stride execution detail (computed HERE because frames aren't persisted): the peak
    # frame's raw pace, the pre-stride floor HR, the HR peak inside a +45–60s LAG window (a 15–20s
    # stride's cardiac peak lands in the recovery — HR is reported as RESPONSE, never as the effort
    # verdict), and the recovery floor before the next stride (a creeping floor = rest too short).
    reps = []
    for k, c in enumerate(centers):
        i0 = min(n - 1, max(0, int(round(c))))
        pre = [f["hr"] for f in frames[max(0, i0 - 6):max(0, i0 - 1)] if f.get("hr")]
        peak = [f["hr"] for f in frames[i0:min(n, i0 + 4)] if f.get("hr")]
        nxt = min(n - 1, max(0, int(round(centers[k + 1])))) if k + 1 < len(centers) else min(n, i0 + 10)
        rec = [f["hr"] for f in frames[min(n, i0 + 3):max(min(n, i0 + 3), nxt - 1)] if f.get("hr")]
        # the rep's pace = the FASTEST raw frame it touches (±1): a cadence-recovered stride's
        # centre frame can be mostly rest (an aliased rep once recorded 882 s/km — standing)
        pcand = [f["raw"] for f in frames[max(0, i0 - 1):min(n, i0 + 2)] if f.get("raw")]
        reps.append({"t": i0 * RD_FRAME_S,
                     "pace": round(min(pcand)) if pcand else None,
                     "hr_pre": round(_rd_median(pre)) if pre else None,
                     "hr_peak": max(peak) if peak else None,
                     "hr_rec": min(rec) if rec else None})
    return {"n": len(centers), "sets": sets, "pace": round(sec / km) if km > 0 else None,
            "reps": reps}


def _rd_blocks(frames):
    """Contrast segmentation: walk the frames keeping a running block; a pace shift beyond
    RD_CONTRAST vs the block median that HOLDS for RD_SUSTAIN_FRAMES (same direction) cuts a new
    block. A non-sustained outlier is kept out of the median (strides are counted separately by
    the _rd_strides global peak pass). Pause frames break blocks. Then a settle pass: merge
    adjacent same-pace blocks and absorb sub-minimum slivers into the nearer-pace neighbour.
    Returns blocks; each = {sec, km, pace, cad, hr, i0, i1}."""
    thr = math.log1p(RD_CONTRAST)
    raw, cur, outl = [], [], set()

    def flush():
        if cur:
            paces = [frames[j]["pace"] for j in cur if j not in outl and frames[j]["pace"]]
            if paces:
                lo, hi = cur[0], cur[-1] + 1
                hrs = [frames[j]["hr"] for j in range(lo, hi) if frames[j]["hr"]]
                cads = [frames[j]["cad"] for j in cur if j not in outl and frames[j].get("cad")]
                raw.append({"i0": lo, "i1": hi, "sec": (hi - lo) * RD_FRAME_S,
                            "km": round(sum(frames[j]["km"] for j in range(lo, hi)), 3),
                            "pace": _rd_median(paces),
                            "cad": _rd_median(cads) if cads else None,
                            "hr": round(sum(hrs) / len(hrs)) if hrs else None})
        del cur[:]
        outl.clear()

    i = 0
    while i < len(frames):
        p = frames[i]["pace"]
        if p is None:
            flush()                                          # a pause breaks the block
            i += 1
            continue
        if not cur:
            cur.append(i)
            i += 1
            continue
        med = _rd_median([frames[j]["pace"] for j in cur if j not in outl])
        dev = math.log(p / med)
        if abs(dev) > thr:
            k = 0                                            # does the shift sustain?
            while i + k < len(frames) and k < RD_SUSTAIN_FRAMES:
                pk = frames[i + k]["pace"]
                if pk is None or abs(math.log(pk / med)) <= thr or (pk > med) != (p > med):
                    break
                k += 1
            if k >= RD_SUSTAIN_FRAMES or (k >= 1 and i + k >= len(frames)):
                flush()
                continue                                     # this frame opens the next block
            outl.add(i)                                      # transient: out of the block median
            cur.append(i)
            i += 1
            continue
        cur.append(i)
        i += 1
    flush()

    def merged(a, b):
        sec = a["sec"] + b["sec"]
        return {"i0": a["i0"], "i1": b["i1"], "sec": sec,
                "km": round(a["km"] + b["km"], 3),
                "pace": (a["pace"] * a["sec"] + b["pace"] * b["sec"]) / sec,
                "hr": (round((a["hr"] * a["sec"] + b["hr"] * b["sec"]) / sec)
                       if a["hr"] and b["hr"] else a["hr"] or b["hr"])}

    blocks = raw
    for _ in range(len(raw) + 1):                            # settle to a fixed point (bounded)
        changed = False
        out = []
        for b in blocks:                                     # 1 — re-merge same-pace neighbours
            if out and abs(math.log(b["pace"] / out[-1]["pace"])) <= thr:
                out[-1] = merged(out[-1], b)
                changed = True
            else:
                out.append(b)
        blocks = out
        if len(blocks) > 1:                                  # 2 — absorb sub-minimum slivers
            j = min(range(len(blocks)), key=lambda k: blocks[k]["sec"])
            if blocks[j]["sec"] < RD_MIN_BLOCK_S:
                nb = [k for k in (j - 1, j + 1) if 0 <= k < len(blocks)]
                k = min(nb, key=lambda q: abs(math.log(blocks[q]["pace"] / blocks[j]["pace"])))
                a, b = sorted((j, k))
                blocks[a:b + 1] = [merged(blocks[a], blocks[b])]
                changed = True
        if not changed:
            break
    return blocks


def _rd_zone(pace, zones):
    """Name a block by the NEAREST plan-zone pace target in log-speed space (easy_top / marathon /
    threshold / interval — exactly the vocabulary sessions prescribe in). Slower than the easy
    target is easy by definition."""
    targets = [("easy", zones.get("easy_top")), ("marathon", zones.get("marathon")),
               ("threshold", zones.get("threshold")), ("interval", zones.get("interval"))]
    targets = [(z, p) for z, p in targets if p]
    if not targets:
        return "easy"
    easy_t = dict(targets).get("easy")
    if easy_t and pace >= easy_t:
        return "easy"
    return min(targets, key=lambda zp: abs(math.log(pace / zp[1])))[0]


def _rd_fmt_dur(sec):
    return f"{round(sec)}s" if sec < 120 else f"{round(sec / 60)}min"


def _rd_fmt_range(vals, fmt):
    lo, hi = min(vals), max(vals)
    a, b = fmt(lo), fmt(hi)
    return a if a == b else f"{a}–{b}"


def classify_structure(streams, zones, min_s=RD_MIN_RUN_S):
    """§RD entry point: raw activity streams + that-date pace zones → the detected workout.
    Returns {"v", "ok", "kind", "kind_label", "summary", "segments", "n_work", "strides",
    "confidence"} — or ok=False with a reason when the run is honestly unreadable (never force a
    label). Kinds are the PLAN vocabulary: easy / long / tempo / interval / long_mp.
    `min_s` relaxes the structure floor for a §SJ grouped PART (SJ_PART_MIN_S): a 6-min strides
    recording is readable because of the session it belongs to — never relaxed for lone runs."""
    frames, valid = _rd_frames(streams, min_s)
    if not frames:
        return {"v": STRUCT_VERSION, "ok": False, "reason": "no usable pace/distance streams"}
    if valid < 0.7:
        return {"v": STRUCT_VERSION, "ok": False,
                "reason": f"pace unreadable ({round(valid * 100)}% of frames usable)"}
    blocks = _rd_blocks(frames)
    tarr, carr = streams.get("time") or [], streams.get("cadence") or []
    cad_pts = [(tarr[k], carr[k]) for k in range(min(len(tarr), len(carr)))
               if tarr[k] is not None and carr[k] is not None]
    if not blocks:
        return {"v": STRUCT_VERSION, "ok": False, "reason": "no coherent pace blocks"}
    # v9 — the frame range each segment covers, kept alongside `segs` (which sheds i0/i1 so they
    # never leak into the cached payload). Fusion maintains it, and the stride pass reads it to see
    # which frames the block grammar has already claimed.
    span = [(b["i0"], b["i1"]) for b in blocks]
    segs = [{**b, "zone": _rd_zone(b["pace"], zones)} for b in blocks]
    for s in segs:
        s["pace"] = round(s["pace"])
        s.pop("i0"), s.pop("i1")
    conf = "good" if valid >= RD_GOOD_VALID else "rough"
    total_sec = sum(s["sec"] for s in segs)
    # The run's own easy BASELINE: cluster blocks by pace (within the segmentation contrast) and
    # take the SLOWEST level that carries real time (≥ RD_BASE_MIN_SHARE of the run, or ≥10min).
    # WORK then requires BOTH a work-zone name AND ≥ RD_WORK_CONTRAST vs that baseline — structure
    # is the contrast a human sees in the pace chart; the zone grid only supplies the name.
    thr = math.log1p(RD_CONTRAST)

    def level_sec(b):
        return sum(s["sec"] for s in segs if abs(math.log(s["pace"] / b["pace"])) <= thr)

    base_floor = min(max(RD_BASE_MIN_SHARE * total_sec, 600), 0.5 * total_sec)
    major = [b for b in segs if level_sec(b) >= base_floor]
    base_blk = max(major or segs, key=lambda b: (b["pace"], level_sec(b)))   # slowest qualifying level
    # The baseline pace is the whole LEVEL's time-over-distance, not the anchor block's own pace:
    # a 2-min recovery float can anchor the slowest qualifying level (its ±contrast neighbourhood
    # borrows the warm-up's minutes) and a float-pace baseline then hands a marathon-effort run-home
    # a >10% "work" contrast it never had vs the run's real easy pace (2026-07-14 live read: a 15min
    # @6:29 cool-down became work rep 3 of a 2-rep VO₂ session).
    base_members = [s for s in segs if abs(math.log(s["pace"] / base_blk["pace"])) <= thr]
    # v10 — the slowest qualifying level can be the REPS themselves when the easy running is spread
    # over several pace levels, none of which reaches the floor alone. My 10×3min VO₂ session of
    # 2026-10-06 (jogged recoveries, then walked ones, a warm-up at 5:33–6:15 and a 15-min hard
    # finish): 30 min of reps formed the only level over the 18-min floor, the baseline landed in the
    # INTERVAL zone, no block was 10% faster than it, and the session read "Easy run · 3× strides".
    # An easy baseline named after a work zone while the easy-named blocks together carry the floor
    # is that failure: baseline on those blocks, pooled. A run with no such easy time keeps its
    # work-zone baseline, so a wall-to-wall race or tempo still reads as one sustained effort.
    if base_blk["zone"] in RD_WORK_ZONES:
        easy_blks = [s for s in segs if s["zone"] not in RD_WORK_ZONES]
        if sum(s["sec"] for s in easy_blks) >= base_floor:
            base_members = easy_blks
    base_km = sum(s["km"] for s in base_members)
    baseline = (sum(s["sec"] for s in base_members) / base_km) if base_km else base_blk["pace"]
    fast_ix = [i for i, s in enumerate(segs)
               if s["zone"] in RD_WORK_ZONES
               and math.log(baseline / s["pace"]) >= math.log1p(RD_WORK_CONTRAST)]
    # v9 — A REP IS A CONTIGUOUS STRETCH OF WORK RUNNING, NOT A SINGLE BLOCK. The segmenter cuts on
    # CONTRAST, so a rep not held perfectly flat splits in two, and each fragment is then
    # measured against RD_MIN_WORK_S alone — so a real rep can vanish while its neighbours survive.
    # Live 2026-08-25, my 4×2min VO₂: rep 1 came out as 45s @4:51 + 90s @5:21 (I went out hard and
    # settled — a 10% shift, one frame over the sustain bar), both fragments under the 100s floor,
    # both re-labelled `warmup`. The session read "3× reps", and because the lost rep was the SLOWEST
    # one, the effort monitor's work pace came out 4:53 instead of 4:58 and graded the session
    # too_hard by 0.04 s/km. Fuse first, measure after: adjacent fast blocks have no recovery between
    # them, so they are one effort by construction. Fused pace is time-over-distance (the honest
    # number the baseline and overall pace already use), HR duration-weighted.
    def _fuse(segs, lo, hi):                                 # segs[lo..hi] → one rep
        parts = segs[lo:hi + 1]
        sec = sum(x["sec"] for x in parts)
        km = sum(x["km"] for x in parts)
        hrs = [(x["hr"], x["sec"]) for x in parts if x.get("hr")]
        cads = [x["cad"] for x in parts if x.get("cad")]
        pace = round(sec / km) if km else parts[0]["pace"]
        return {"sec": sec, "km": round(km, 3), "pace": pace,
                "cad": _rd_median(cads) if cads else None,
                "hr": round(sum(h * w for h, w in hrs) / sum(w for _, w in hrs)) if hrs else None,
                "zone": _rd_zone(pace, zones)}
    def _fuse_fast(segs, span, fast_ix):
        if not fast_ix:
            return segs, span, fast_ix
        _fast, _segs, _span, fast_ix = set(fast_ix), [], [], []
        i = 0
        while i < len(segs):
            if i in _fast:
                j = i
                while j + 1 < len(segs) and (j + 1) in _fast:
                    j += 1
                fast_ix.append(len(_segs))       # a fused rep stays FAST by construction — it is
                #                                  made only of blocks that already cleared both
                #                                  gates, so re-testing the average could drop a
                #                                  genuine rep that faded across its own halves.
                _segs.append(_fuse(segs, i, j) if j > i else segs[i])
                _span.append((span[i][0], span[j][1]))
                i = j + 1
            else:
                _segs.append(segs[i])
                _span.append(span[i])
                i += 1
        return _segs, _span, fast_ix

    def _mp_finish(segs):
        # v12 — the finish of a long run, read over the UNFUSED blocks. A finish is the last strong
        # block (a work-zone name and ≥ RD_FINISH_CONTRAST faster than the baseline) and what runs
        # back from it while the pace stays clearly faster than the baseline (half the finish
        # contrast) or the block is a short stumble (≤ RD_FINISH_GAP_S: a gel, a crossing, a hill).
        # The stretch must read as marathon pace overall (time over distance), sum to
        # ≥ RD_MIN_TEMPO_S, follow ≥ RD_MP_BASE_MIN of
        # running and be followed by at most the long_mp branch's cool-down allowance. A finish
        # broken by a threshold surge or a slow stumble is still one finish. [] when there is none.
        bar = math.log1p(RD_FINISH_CONTRAST)
        strong = [i for i, s in enumerate(segs) if s["zone"] in RD_WORK_ZONES
                  and math.log(baseline / s["pace"]) >= bar]
        if not strong:
            return []
        hi = lo = strong[-1]
        k = hi - 1
        carry = bar / 2                  # "faster than the baseline" by a margin: an easy block a
        #                                  percent under the baseline's mean is jitter, not the finish
        while k >= 0 and (math.log(baseline / segs[k]["pace"]) >= carry
                          or segs[k]["sec"] <= RD_FINISH_GAP_S):
            if k in strong:
                lo = k
            k -= 1
        part = segs[lo:hi + 1]
        sec = sum(s["sec"] for s in part)
        km = sum(s["km"] for s in part)
        pace = sec / km if km else None
        if pace and _rd_zone(pace, zones) == "marathon" \
                and math.log(baseline / pace) >= bar \
                and sec >= RD_MIN_TEMPO_S \
                and sum(s["sec"] for s in segs[:lo]) >= RD_MP_BASE_MIN * 60 \
                and sum(s["sec"] for s in segs[hi + 1:]) <= max(900, 0.2 * total_sec):
            return list(range(lo, hi + 1))
        return []

    segs0, span0 = segs, span
    fast0 = list(fast_ix)                                    # the raw 10 % blocks, before fusion
    segs, span, fast_ix = _fuse_fast(segs, span, fast_ix)
    work_ix = [i for i in fast_ix if segs[i]["sec"] >= RD_MIN_WORK_S]
    # (fast blocks too short to be reps — e.g. strides that segmented out on their own — are
    #  simply not work; the _rd_strides peak pass already counts them from the whole-run signal)
    if len(work_ix) == 1 and segs[work_ix[0]]["sec"] < RD_MIN_TEMPO_S:
        work_ix = []                                         # a lone short surge isn't a session
    # v11 — AN MP FINISH RUN SHORT OF MP IS STILL A FINISH. My 18 Oct long run (101 min @6:06,
    # 20 min @6:15, then 46 min @5:41 against a 5:34 MP) read back as "Long run · 168min @6:01/km":
    # the finish was 8.4% faster than the 6:10 baseline and work needs 10%. That bar protects easy
    # days whose drift crosses easy_top; a sustained marathon-zone stretch at the END of a run, after
    # a real easy base, is not drift. Taken only when the 10% pass found no work, so every session
    # with reps reads exactly as before.
    # v12 — …and a finish that clears the 10 % bar must not turn the run into intervals. The athlete's
    # newest finishes did: an opening surge in the warm-up plus the finish read as "2× reps", and a
    # finish broken by a few short surges read as a tempo with the rest of the finish as cool-down.
    # The finish is taken when (a) there is no work, (b) the 10 % blocks OUTSIDE it are too short to
    # be a session of their own (a warm-up surge), or (c) the one work block is the finish itself.
    fin = _mp_finish(segs0)
    use_fin = False
    if fin:
        outside = sum(segs0[i]["sec"] for i in fast0 if i not in fin)
        if not work_ix or (len(work_ix) >= 2 and outside < RD_MIN_TEMPO_S):
            use_fin = True
        elif len(work_ix) == 1 and segs[work_ix[0]]["zone"] == "marathon":
            w_i0, w_i1 = span[work_ix[0]]
            use_fin = span0[fin[0]][0] <= w_i0 and w_i1 <= span0[fin[-1]][1]
    if use_fin:
        segs, span, fast_ix = _fuse_fast(segs0, span0, fin)
        work_ix = [i for i in fast_ix if segs[i]["sec"] >= RD_MIN_WORK_S]
    # v8 — the workout ENDS: a trailing rep whose rest gap dwarfs the session's own observed rest
    # scale is cooldown drift (terrain letting go, legs rolling home), not a session element. Needs
    # ≥3 candidates: with only one real gap there is no scale to judge against, so a plain 2-rep
    # session can never lose its second rep. Iterative, so a run-home that segmented into TWO
    # work-zone blocks sheds both.
    while len(work_ix) >= 3:
        gaps = [sum(s["sec"] for s in segs[work_ix[k] + 1:work_ix[k + 1]])
                for k in range(len(work_ix) - 1)]
        if gaps[-1] >= max(RD_TAIL_REST_MIN_S, RD_TAIL_REST_FACTOR * max(gaps[:-1])):
            work_ix.pop()
        else:
            break

    # v9 — the stride pass runs HERE, after the block grammar has settled which frames are reps, and
    # is told to skip them. It used to run before segmentation and count peaks anywhere, so a rep's
    # own summit was counted a second time as a stride. Nothing above reads `strides`, and the
    # strides-SESSION branch below is reached only when `work_ix` is empty (no exclusion, so a
    # genuine strides session is untouched).
    sinfo = _rd_strides(frames, cad_pts,                     # global peak pass + v7 cadence bursts
                        exclude=[span[i] for i in work_ix])
    strides = sinfo["n"]

    def stride_note():
        # "11× strides (5+6) @4:20/km" — count, the set grouping when the gaps show one, and the
        # strides-only pace (the overall pace already covers the rest of the run — my spec)
        note = f"{strides}× strides"
        if len(sinfo["sets"]) > 1:
            note += f" ({'+'.join(str(x) for x in sinfo['sets'])})"
        if sinfo.get("pace"):
            note += f" @{fmt_pace(sinfo['pace'])}/km"
        return note

    def seg_roles():
        for i, s in enumerate(segs):
            if i in work_ix:
                s["role"] = "work"
            elif work_ix and i < work_ix[0]:
                s["role"] = "warmup"
            elif work_ix and i > work_ix[-1]:
                s["role"] = "cooldown"
            elif work_ix:
                s["role"] = "float"
            else:
                s["role"] = "easy"

    seg_roles()
    p = fmt_pace                                             # sec/km → "M:SS"
    if not work_ix:                                          # no contrast = one sustained effort
        total_km = sum(s["km"] for s in segs)
        # honest overall pace = time over distance — a time-weighted mean of BLOCK paces overweights
        # slow walking blocks (the strides session read @10:46 while the tile said 7:58)
        pace_all = round(total_sec / total_km) if total_km else segs[0]["pace"]
        z_all = _rd_zone(pace_all, zones)
        # a STRIDES SESSION — checked BEFORE the wall-to-wall-hard return (the 2026-07-20 first
        # live 1+1: 6 counted strides lost to a "threshold" blend verdict): enough strides over a
        # base too slow to be easy RUNNING (walking/standing recovery), OR a SHORT stride-dense
        # recording (a §SJ part: the blocks are stride-smeared, the peak count is the truth).
        # Strides on a genuine easy run stay "Easy run · N× strides".
        if strides >= RD_STRIDES_SESSION_MIN and \
                ((zones.get("easy") and baseline > zones["easy"]) or total_sec <= RD_STRIDES_SHORT_S):
            return {"v": STRUCT_VERSION, "ok": True, "kind": "strides", "kind_label": "Strides",
                    "summary": f"{_rd_fmt_dur(total_sec)} @{p(pace_all)}/km · {stride_note()}",
                    "segments": segs, "n_work": 0, "strides": strides,
                    "stride_sets": sinfo["sets"], "stride_pace": sinfo.get("pace"),
                    "stride_reps": sinfo.get("reps") or [], "confidence": conf}
        if z_all in ("threshold", "interval"):               # wall-to-wall HARD (race / straight tempo)
            return {"v": STRUCT_VERSION, "ok": True, "kind": "tempo", "kind_label": "Sustained effort",
                    "summary": f"{_rd_fmt_dur(total_sec)} @{p(pace_all)}/km {z_all}, no easy bracket",
                    "segments": segs, "n_work": 0, "strides": strides,
                    "stride_sets": sinfo["sets"], "stride_pace": sinfo.get("pace"),
                    "stride_reps": sinfo.get("reps") or [], "confidence": conf}
        # aerobic throughout — marathon-zone drift stays "easy" here BY DESIGN: whether an easy day
        # ran too hot is the effort monitor's verdict, not a structure claim
        kind = "long" if total_sec >= RD_LONG_MIN * 60 else "easy"
        summary = f"{_rd_fmt_dur(total_sec)} @{p(pace_all)}/km" + \
                  (f" · {stride_note()}" if strides else "")
        return {"v": STRUCT_VERSION, "ok": True, "kind": kind,
                "kind_label": "Long run" if kind == "long" else "Easy run",
                "summary": summary, "segments": segs, "n_work": 0, "strides": strides,
                "stride_sets": sinfo["sets"], "stride_pace": sinfo.get("pace"),
                "stride_reps": sinfo.get("reps") or [], "confidence": conf}

    works = [segs[i] for i in work_ix]
    wu = [s for s in segs if s["role"] == "warmup"]
    cd = [s for s in segs if s["role"] == "cooldown"]
    floats = [s for s in segs if s["role"] == "float"]
    parts = []
    if wu:
        parts.append(f"{_rd_fmt_dur(sum(s['sec'] for s in wu))} wu "
                     f"@{_rd_fmt_range([s['pace'] for s in wu], p)}")
    modal_zone = max(set(s["zone"] for s in works),
                     key=lambda z: sum(s["sec"] for s in works if s["zone"] == z))
    if len(works) >= 2:                                      # alternating reps ⇒ intervals
        kind, kind_label = "interval", "Intervals"
        rep = f"{len(works)}× {_rd_fmt_range([s['sec'] for s in works], _rd_fmt_dur)} " \
              f"@{_rd_fmt_range([s['pace'] for s in works], p)} {modal_zone}"
        if floats:
            rep += f" w/ {_rd_fmt_range([s['sec'] for s in floats], _rd_fmt_dur)} floats"
        parts.append(rep)
    else:
        w = works[0]
        easy_before = sum(s["sec"] for s in segs[:work_ix[0]])
        if w["zone"] == "marathon" and easy_before >= RD_MP_BASE_MIN * 60 and \
                sum(s["sec"] for s in segs[work_ix[0] + 1:]) <= max(900, 0.2 * total_sec):
            kind, kind_label = "long_mp", "Long run + MP finish"
            for s in segs[:work_ix[0]]:
                s["role"] = "easy_base"                      # the base IS the run, not a warm-up
            parts = [f"{_rd_fmt_dur(easy_before)} easy "
                     f"@{_rd_fmt_range([s['pace'] for s in segs[:work_ix[0]]], p)}",
                     f"{_rd_fmt_dur(w['sec'])} @{p(w['pace'])} MP finish"]
        else:
            kind, kind_label = "tempo", "Tempo"
            parts.append(f"{_rd_fmt_dur(w['sec'])} @{p(w['pace'])} {w['zone']}")
    if cd:
        parts.append(f"{_rd_fmt_dur(sum(s['sec'] for s in cd))} cd "
                     f"@{_rd_fmt_range([s['pace'] for s in cd], p)}")
    if strides:
        parts.append(stride_note())
    return {"v": STRUCT_VERSION, "ok": True, "kind": kind, "kind_label": kind_label,
            "summary": " · ".join(parts), "segments": segs, "n_work": len(works),
            "strides": strides, "stride_sets": sinfo["sets"], "stride_pace": sinfo.get("pace"),
            "stride_reps": sinfo.get("reps") or [], "confidence": conf}


def _structure_cached(db, aid, date_iso=None, fetch=True, min_s=RD_MIN_RUN_S, stale_ok=True):
    """§RD — the current-version detected structure for an activity: from structcache, else (when
    `fetch` allows) classified from freshly-pulled streams + stored. Mirrors _profile_cached:
    re-classifies on a VERSION mismatch, and on a fetch failure returns (stale_or_None, err).
    `fetch=False` = cached-only, for the public container (tokenless) and the effort monitor's
    bulk read (a panel load must never fan out into stream fetches). Tolerates a DB without the
    structcache table (minimal det fixtures) — absent reads as unclassified.
    §SJ: `min_s` < RD_MIN_RUN_S (a grouped part) also RETRIES a cached refusal — a short part
    refused as a lone run may be readable under the group's relaxed floor.

    §RD9b — `stale_ok=False` refuses a row from a SUPERSEDED `STRUCT_VERSION` in the cached-only
    path, where the mismatch would otherwise be served verbatim (there is no fetch to heal it). The
    version exists to say the decoder's semantics MOVED, so a caller that turns the structure into a
    JUDGEMENT must not read one written under the old ones: after the v8→v9 fix my 4×2min
    session had been re-read correctly on its own tile, while the effort panel — cached-only, and
    still holding the v8 row — went on grading it `too_hard` off the three reps v8 had found
    (2026-08-26, "is it dynamic?"). DISPLAY keeps the default: a slightly-old decode is descriptive,
    it self-heals the moment the private box views or re-syncs the run, and the public container
    shares this DB but can never fetch — blanking it there would strand the read-back with nothing
    to restore it."""
    try:
        row = db.execute("SELECT structure FROM structcache WHERE activity_id=?", (aid,)).fetchone()
    except sqlite3.OperationalError:
        return None, None
    cached = json.loads(row["structure"]) if row else None
    if cached and cached.get("v") == STRUCT_VERSION:
        # A refusal is a verdict only when the streams it refused were actually there to read (§RD2).
        # 'no usable pace/distance streams' over an EMPTY read is the read failing, not the run being
        # unreadable — and the read-back line would stay missing on a row nothing revisits.
        if cached.get("ok") or (min_s >= RD_MIN_RUN_S and cached.get("streams_final")):
            return cached, None
    if not fetch:
        if not stale_ok and cached and cached.get("v") != STRUCT_VERSION:
            return None, None          # §RD9b — superseded semantics are not evidence for a grade
        return cached, None
    try:
        act = activity_details(aid)
        streams = act.get("streams") or {}
        st = classify_structure(streams, _zones_asof(db, date_iso), min_s=min_s)
        st["streams_final"] = streams_are_final(act)
    except (RunalyzeError, requests.RequestException, KeyError, ValueError) as e:
        return cached, e
    db.execute("INSERT OR REPLACE INTO structcache (activity_id, structure, cached_at) "
               "VALUES (?,?,?)", (aid, json.dumps(st), _now_iso()))
    db.commit()
    return st, None


def classify_recent(db, days=14, cap=12):
    """§RD sync hook — classify any still-unclassified recent run (idempotent, so a failed attempt
    self-heals next sync). Recent-window only: history stays lazy (classified on first view), per
    the from-now-on rollout. Best-effort by design — a classification failure must never fail a
    sync. Returns the number classified."""
    from datetime import timedelta
    since = (datetime.now().date() - timedelta(days=days)).isoformat()
    rows = db.execute(
        "SELECT a.id, a.date, a.date_time, a.distance, a.duration, a.elapsed_time, "
        "s.activity_id AS done FROM activities a LEFT JOIN structcache s ON s.activity_id=a.id "
        "WHERE " + RUN_FAMILY_SQL.replace("sport", "a.sport") + " AND a.date>=? "
        "ORDER BY a.date DESC", (since,)).fetchall()
    # §SJ — eligibility is per SESSION, not per recording: a lone run still needs ≥2 km, but a
    # short PART of a 1+1 group classifies (relaxed floor) because its group carries the session.
    todo = []
    for grp in _session_groups(rows):
        gkm = sum((p["distance"] or 0) for p in grp)
        for p in grp:
            if p["done"] is None and ((p["distance"] or 0) >= 2 or (len(grp) > 1 and gkm >= 2)):
                todo.append((p, SJ_PART_MIN_S if len(grp) > 1 else RD_MIN_RUN_S))
    todo.sort(key=lambda t: t[0]["date"], reverse=True)
    n = 0
    for i, (r, ms) in enumerate(todo[:cap]):
        if i:
            time.sleep(PAGE_DELAY)                           # WAF politeness between stream pulls
        st, err = _structure_cached(db, r["id"], date_iso=r["date"], min_s=ms)
        if st is not None and not err:
            n += 1
    return n


def fetch_activities_page(page=1):
    """One page (100) of activities, newest first. Returns a list."""
    data = _get("activity", {"page": page})
    return data if isinstance(data, list) else data.get("items", data.get("data", []))


# ── SQLite store ────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    id            INTEGER PRIMARY KEY,
    date_time     TEXT,
    date          TEXT,           -- YYYY-MM-DD (local), for weekly aggregation
    sport         TEXT,
    sport_id      INTEGER,
    distance      REAL,           -- km
    duration      REAL,           -- seconds (moving)
    elapsed_time  REAL,
    hr_avg        INTEGER,
    hr_max        INTEGER,
    trimp         REAL,
    training_effect REAL,
    recovery_time REAL,
    raw           TEXT,           -- full activity JSON (source of truth for the rest)
    synced_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_activities_date ON activities(date);

-- One row per day: our owned time-series of "current shape" (the API only gives today's).
CREATE TABLE IF NOT EXISTS shape_snapshots (
    snapshot_date     TEXT PRIMARY KEY,   -- YYYY-MM-DD
    captured_at       TEXT,
    effective_vo2max  REAL,
    effective_vo2max_progress REAL,
    fitness           REAL,   -- CTL
    fatigue           REAL,   -- ATL
    performance       REAL,   -- TSB (form)
    fitness_pct       REAL,
    acwr              REAL,   -- RATIO (e.g. 0.95). Optimum band 0.8–1.3. (API mixes units!)
    marathon_shape    REAL,
    hrv_baseline      REAL,
    monotony          REAL,   -- §DIR-3 LEGACY: no longer written (wrong axis; see SHAPE_COLUMNS).
    training_strain   REAL,   --   Kept so the rows banked before 0.33.0 survive; readers = none.
    raw               TEXT
);

-- Health markers (manually entered lab values + body metrics), kept local — a metabolic marker
-- (e.g. triglycerides) can precede a performance change, so these overlay against training load.
-- One row per (marker, date).
CREATE TABLE IF NOT EXISTS health_markers (
    marker   TEXT NOT NULL,        -- key from MARKERS registry, e.g. 'triglycerides'
    date     TEXT NOT NULL,        -- YYYY-MM-DD
    value    REAL NOT NULL,
    source   TEXT,                 -- 'lab' | 'manual' | 'runalyze'
    note     TEXT,
    PRIMARY KEY (marker, date)
);

-- Objectives (races/goals). Add & remove are symmetric, both reshape the plan (§6b).
CREATE TABLE IF NOT EXISTS objectives (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    type       TEXT,                 -- 5k | 10k | half | marathon | custom
    label      TEXT,
    date       TEXT,                 -- YYYY-MM-DD (the peak point)
    target     TEXT,                 -- goal time string or 'finish'
    priority   TEXT DEFAULT 'A',     -- A | B | C
    status     TEXT DEFAULT 'upcoming',  -- upcoming | done | removed | lapsed
    created_at TEXT,
    outcome    TEXT,                 -- §RL: JSON result once resolved (finished/dnf/unrun/unverified)
    resolved_at TEXT,                -- §RL: when resolve_passed_races settled it
    removed_at  TEXT,                -- §OBJ3: when remove took it off the calendar (NULL once put back)
    start_time  TEXT,                -- §GUN: HH:MM local gun time (optional; NULL counts to midnight)
    start_tz    TEXT,                -- SH-64: IANA zone the gun time is in (optional; NULL = the viewer's own)
    raceday     TEXT,                -- SH-11: the race-day plan text (light markup); NULL = none; private only
    raceday_at  TEXT                 -- SH-11: ISO stamp of the plan's last save
);

-- Versioned training plans. Each generation is a new row → diff-able history (§4).
CREATE TABLE IF NOT EXISTS plans (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT,
    for_date   TEXT,                 -- 'today' the plan was generated from
    inputs     TEXT,                 -- JSON: shape + objectives it was built from
    plan       TEXT                  -- JSON: phases + weeks + sessions + pace zones
);

-- §TR — the track record (DIR-2). One row per SETTLED prediction, written by the nightly the first
-- time the outcome is knowable and NEVER rewritten (INSERT OR IGNORE): a prediction the athlete can re-score
-- after seeing the result is not a prediction. The live drift view already compares the CURRENT plan
-- against reality, but a re-plan replaces the prediction — so without this table the model's own
-- history is erased every night by the next forecast.
CREATE TABLE IF NOT EXISTS track_record (
    kind      TEXT NOT NULL,      -- 'ctl_week' | 'race_final' | 'race_t8'
    key       TEXT NOT NULL,      -- the week's Monday, or '<race date>|<type>'
    scored_at TEXT NOT NULL,
    lead_days INTEGER,            -- how far BEFORE the outcome the prediction was made
    predicted REAL,
    actual    REAL,
    err       REAL,               -- signed: CTL points, or log(actual/predicted) for a finish time
    in_band   INTEGER,            -- 1/0 for a banded finish prediction, NULL otherwise
    payload   TEXT,               -- the full scoring detail as JSON
    PRIMARY KEY (kind, key)
);

-- Daily readiness check-ins (§6d gate). The subjective inputs are the safety net — esp.
-- `stop_symptom` (a stop-the-run exertional symptom), which halts the plan and flags "see a doctor".
CREATE TABLE IF NOT EXISTS readiness (
    date         TEXT PRIMARY KEY,
    energy       TEXT,             -- good | ok | heavy
    sleep        TEXT,             -- good | ok | poor
    stop_symptom INTEGER DEFAULT 0,
    note         TEXT,
    created_at   TEXT
);

-- Cached per-activity profile (pace/HR/cadence vs distance), downsampled. Fetched from the
-- MCP `streams` (the REST trackdata endpoint is scope-gated) — for the latest-activity hover.
CREATE TABLE IF NOT EXISTS trackcache (
    activity_id INTEGER PRIMARY KEY,
    profile     TEXT,
    cached_at   TEXT
);

-- §RD — cached detected workout structure per activity (versioned JSON from classify_structure).
-- Written at sync for new runs, lazily on first view for older ones; the effort monitor reads it
-- cached-only (never fetches mid-panel).
CREATE TABLE IF NOT EXISTS structcache (
    activity_id INTEGER PRIMARY KEY,
    structure   TEXT,
    cached_at   TEXT
);

-- Qualitative adjustments (§6c). The athlete's free-text input ("knee's sore", "travelling")
-- is parsed by the LLM into a bounded directive, CLAMPED by the engine, and applied as a
-- forward window. Stored so the plan stays a pure function of (today, shape, objectives,
-- adjustments) and each change is versioned/diff-able.
CREATE TABLE IF NOT EXISTS adjustments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT,
    note         TEXT,              -- the athlete's raw words
    directive    TEXT,              -- JSON: the engine-clamped directive that was applied
    applies_from TEXT,              -- YYYY-MM-DD inclusive
    applies_until TEXT,             -- YYYY-MM-DD inclusive
    active       INTEGER DEFAULT 1, -- 0 once superseded/cleared
    medical      INTEGER DEFAULT 0, -- §H3 dominant medical hold: open-ended load + survives routine applies
    cleared_at   TEXT               -- §PRO3: date the hold stopped being in force (regime clean-window anchor)
);

-- Session log (the daily-workflow journal). A reflection on how a run felt attaches to its
-- day; it never changes the plan's forward load — that's what `adjustments` is for. "Done"
-- and actual-vs-planned are derived by matching synced `activities` to the planned session by
-- date, so only the free-text reflection needs storing here.
CREATE TABLE IF NOT EXISTS session_log (
    date       TEXT PRIMARY KEY,   -- YYYY-MM-DD the reflection is about
    note       TEXT,
    created_at TEXT
);

-- Manual data-quality ignore-list: activities the user flags as duplicates or mis-tagged
-- that the exact-match heuristic (find_duplicates) can't catch — e.g. a re-upload whose
-- timestamp drifted a few seconds. Honored everywhere the reconstruction de-dups
-- (dropped_ids), persisted across syncs. One-click from the latest-activity tile.
CREATE TABLE IF NOT EXISTS ignored_activities (
    id         INTEGER PRIMARY KEY,   -- the activity id to exclude from the reconstruction
    reason     TEXT,
    created_at TEXT
);

-- §AV — availability: away days the plan must lay AROUND (travel, life). Deterministic UI input
-- (no LLM in the path — must work on a keyless install), date-granular, inclusive range. The
-- layout derives from these rows (constraints-not-edits: the plan stays a pure function of
-- (today, shape, objectives, adjustments, availability)); past rows are naturally inert.
-- PRIVACY (H7-class): these rows and every derived marker are PRIVATE-ONLY — away dates on the
-- public box are an empty-house broadcast. The public plan shows only the resulting laid days.
CREATE TABLE IF NOT EXISTS availability (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT,
    date_from  TEXT,               -- YYYY-MM-DD inclusive
    date_to    TEXT,               -- YYYY-MM-DD inclusive
    note       TEXT,               -- optional, the athlete's words ("flight", "family week")
    active     INTEGER DEFAULT 1,  -- 0 once deleted
    removed_at TEXT                -- SH-49: when ✕ cleared it (NULL while active or once put back)
);

-- Self-test harness (§ diagnostics). Each run is one row: summary counts for quick listing
-- + the full JSON report (scenarios with verbatim inputs/outputs). The point is the key-gated
-- §6c paths run in-process on the tokened private instance and capture the *actual* LLM output,
-- so correctness can be judged from structured results instead of relayed by hand.
CREATE TABLE IF NOT EXISTS selftest_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT,
    source      TEXT,      -- 'server' | 'client' | 'combined'
    passed      INTEGER,
    failed      INTEGER,
    skipped     INTEGER,   -- scenarios gated out (e.g. llm/* with no key)
    needs_human INTEGER,   -- scenarios whose output is captured for human/AI judgment
    llm         INTEGER,   -- was ANTHROPIC_API_KEY available for this run
    report      TEXT       -- full JSON: {summary, env, scenarios:[...]}
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# A queryable per-run analysis table — one row per (non-dropped) run, every metric we capture, with
# the daily shape snapshot + HRV/weight joined on date. It's a VIEW, not a materialised table: the
# raw activity JSON + the owned shape_snapshots are already durable, so a join layer "re-runs itself"
# as data accrues and can never drift from them (the projector-snapshot-seam lesson). The exclusion
# clause faithfully mirrors dropped_ids(db) = find_duplicates ∪ manual_ignores, in pure SQL, so this
# table can't silently disagree with any other surface in the app. DROP+CREATE on every init so the
# column list tracks the code (a view has no data, so there's no cost). hr_cost = hr/speed is a
# known-nonlinear convenience column — the raw hr + speed_kmh sit beside it for a better metric later.
RUN_METRICS_VIEW = """
DROP VIEW IF EXISTS run_metrics;
CREATE VIEW run_metrics AS
SELECT
  a.id, a.date,
  json_extract(a.raw,'$.recurring_route.id')   AS route_id,
  a.distance                                    AS km,
  a.duration                                    AS dur_s,
  a.hr_avg                                       AS hr,
  a.hr_max                                       AS hr_max,
  a.trimp                                        AS trimp,
  a.training_effect                              AS te,
  json_extract(a.raw,'$.temperature')           AS temp_c,
  json_extract(a.raw,'$.humidity')              AS humidity,
  json_extract(a.raw,'$.uv_index')              AS uv,
  json_extract(a.raw,'$.wind_speed')            AS wind,
  json_extract(a.raw,'$.elevation_up')          AS elev_up,
  json_extract(a.raw,'$.percentage_hilly')      AS hilly_pct,
  json_extract(a.raw,'$.x_pace')                AS speed_kmh,
  json_extract(a.raw,'$.gap')                   AS gap_kmh,
  json_extract(a.raw,'$.cadence')               AS cadence,
  json_extract(a.raw,'$.stride_length')         AS stride,
  json_extract(a.raw,'$.aerobic_decoupling_pace') AS decoupling,
  json_extract(a.raw,'$.created_at')            AS raw_created_at,   -- unit key for decoupling_pct(); popped by run_metrics
  json_extract(a.raw,'$.vo2max')                AS run_vo2max,
  json_extract(a.raw,'$.subjective_feeling')    AS feel,
  json_extract(a.raw,'$.is_night')              AS is_night,
  ROUND(a.hr_avg * 1.0 / NULLIF(json_extract(a.raw,'$.x_pace'),0), 2) AS hr_cost,
  -- GAP-normalised cost: HR per unit GRADE-ADJUSTED speed, so a hilly route doesn't inflate the cost
  -- (raw hr_cost correlates +0.26 with elevation — a terrain confound this removes).
  ROUND(a.hr_avg * 1.0 / NULLIF(json_extract(a.raw,'$.gap'),0), 2) AS hr_cost_gap,
  -- daily shape snapshot, joined on date. Named *_snapshot (not *_start): the snapshot is the day's
  -- capture and leads the activity frontier by a day (the documented seam), so it's not a guaranteed
  -- pre-run reading — especially for the athlete's evening runs.
  s.fitness            AS ctl_snapshot,
  s.fatigue            AS atl_snapshot,
  s.acwr               AS acwr_snapshot,
  s.effective_vo2max   AS evo2_snapshot,
  s.hrv_baseline       AS hrv_baseline,
  hv.value             AS hrv_today,
  wt.value             AS weight_kg
FROM activities a
LEFT JOIN shape_snapshots s ON s.snapshot_date = a.date
LEFT JOIN health_markers hv ON hv.marker = 'hrv'    AND hv.date = a.date
LEFT JOIN health_markers wt ON wt.marker = 'weight' AND wt.date = a.date
WHERE LOWER(a.sport) LIKE '%run%'
  AND a.id NOT IN (SELECT id FROM ignored_activities)
  -- duplicate drop, mirroring find_duplicates: keep the lowest id per
  -- (date_time, distance@2dp, sport) group; never collapse blank-timestamp rows (it skips them).
  AND (COALESCE(a.date_time,'') = ''
       OR a.id = (SELECT MIN(b.id) FROM activities b
                  WHERE b.date_time = a.date_time
                    AND ROUND(COALESCE(b.distance,0),2) = ROUND(COALESCE(a.distance,0),2)
                    AND COALESCE(b.sport,'') = COALESCE(a.sport,'')));
"""

# Registry of trackable health markers: label, unit, reference band, and direction
# ("low" = lower is better, "high" = higher is better, "band" = stay within range).
# Generic clinical reference ranges only — no personal data here.
MARKERS = {
    "triglycerides":     {"label": "Triglycerides", "unit": "mg/dL", "ref": [None, 150], "good": "low"},
    "hdl":               {"label": "HDL cholesterol", "unit": "mg/dL", "ref": [55, None], "good": "high"},
    "ldl":               {"label": "LDL cholesterol", "unit": "mg/dL", "ref": [None, 115], "good": "low"},
    "total_cholesterol": {"label": "Total cholesterol", "unit": "mg/dL", "ref": [None, 200], "good": "low"},
    "weight":            {"label": "Weight", "unit": "kg", "ref": [None, None], "good": "band"},
    "vitamin_d":         {"label": "Vitamin D (25-OH)", "unit": "ng/mL", "ref": [30, 100], "good": "band"},
    "ferritin":          {"label": "Ferritin", "unit": "µg/L", "ref": [30, 400], "good": "band"},
    "systolic":          {"label": "Blood pressure (systolic)", "unit": "mmHg", "ref": [None, 130], "good": "low"},
    # Watch-recorded daily metrics, synced from Runalyze (no fixed clinical band — they're individual;
    # the trend vs the athlete's OWN history is the signal). HRV = sleeping RMSSD.
    "resting_hr":        {"label": "Resting HR", "unit": "bpm", "ref": [None, None], "good": "low"},
    "hrv":               {"label": "HRV (sleeping RMSSD)", "unit": "ms", "ref": [None, None], "good": "high"},
    # Sleep, synced from Runalyze's per-night summary. No clinical band — the trend vs the athlete's own history
    # is the signal; displayed alongside HRV/RHR, never a plan input. night_hr = overnight lowest HR
    # (a de-facto resting-HR that, unlike resting_hr, continues through the Suunto era).
    "sleep_duration":    {"label": "Sleep", "unit": "h", "ref": [None, None], "good": "high"},
    "sleep_quality":     {"label": "Sleep quality", "unit": "/10", "ref": [None, None], "good": "high"},
    "sleep_deep":        {"label": "Deep sleep", "unit": "min", "ref": [None, None], "good": "high"},
    "sleep_rem":         {"label": "REM sleep", "unit": "min", "ref": [None, None], "good": "high"},
    "night_hr":          {"label": "Overnight low HR", "unit": "bpm", "ref": [None, None], "good": "low"},
}


def connect_db():
    """One place to open a connection — WAL + a busy timeout so brief read/write
    overlaps wait instead of erroring with 'database is locked'. In public read-only mode the
    connection is hard-set query_only (a DB-layer guard on top of the request guard), and we don't
    touch journal_mode (that's a write — the private side already set WAL persistently)."""
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=15000")
    if READONLY:
        db.execute("PRAGMA query_only=ON")   # this connection physically cannot write
    else:
        db.execute("PRAGMA journal_mode=WAL")
    return db


def get_db():
    db = getattr(g, "_db", None)
    if db is None:
        db = g._db = connect_db()
    return db


def db_unwritable():
    """SH-60 — the database files this process cannot write; [] when all is well, and always [] on
    the public box (query_only by design). A host-side `sqlite3` session on the live file once left
    `-wal`/`-shm` owned by another user: reads kept working, every write failed, and /healthz said ok
    for two days. os.access asks the kernel the same question open(O_RDWR) does, without a lock."""
    if READONLY:
        return []
    bad = []
    d = DB_PATH.parent
    if not os.access(d, os.W_OK | os.X_OK):
        bad.append(f"{d}/")
    for p in (DB_PATH, DB_PATH.with_name(DB_PATH.name + "-wal"), DB_PATH.with_name(DB_PATH.name + "-shm")):
        if p.exists() and not os.access(p, os.W_OK):
            bad.append(p.name)
    return bad


def init_db():
    if READONLY:
        return   # public read-only: the private side owns the schema; never write here
    db = connect_db()
    db.executescript(SCHEMA)
    db.executescript(RUN_METRICS_VIEW)   # the queryable per-run analysis table (DROP+CREATE, tracks code)
    # §H3 migration: add the dominant-medical-track column to a pre-existing DB (idempotent) and
    # backfill it from the directive JSON, so a hold saved by the old code is recognised as medical
    # (dominant + open-ended) after the upgrade — not silently downgraded to a window-clamped ease.
    cols = {r["name"] for r in db.execute("PRAGMA table_info(adjustments)").fetchall()}
    if "medical" not in cols:
        db.execute("ALTER TABLE adjustments ADD COLUMN medical INTEGER DEFAULT 0")
        for row in db.execute("SELECT id, directive FROM adjustments").fetchall():
            try:
                if json.loads(row["directive"]).get("medical_flag"):
                    db.execute("UPDATE adjustments SET medical=1 WHERE id=?", (row["id"],))
            except (ValueError, TypeError):
                continue
    # §PRO3 migration: `cleared_at` — the date a hold actually stopped being in force, so the regime
    # gate's clean-window measures recency from when a (possibly long) medical hold ENDED, not from its
    # nominal `applies_until` (≤ raise+27d) which can lapse while the hold is still active.
    if "cleared_at" not in cols:
        db.execute("ALTER TABLE adjustments ADD COLUMN cleared_at TEXT")
    # §RL migration: race-lifecycle columns — a resolved race carries its outcome (JSON: finished
    # time / dnf km / goal comparison) and when the resolver settled it.
    ocols = {r["name"] for r in db.execute("PRAGMA table_info(objectives)").fetchall()}
    if "outcome" not in ocols:
        db.execute("ALTER TABLE objectives ADD COLUMN outcome TEXT")
    if "resolved_at" not in ocols:
        db.execute("ALTER TABLE objectives ADD COLUMN resolved_at TEXT")
    # §OBJ3 migration: `removed_at` — when remove took the row off the calendar, so a "put back"
    # control can be offered for 24 hours and then retired.
    if "removed_at" not in ocols:
        db.execute("ALTER TABLE objectives ADD COLUMN removed_at TEXT")
    # §GUN migration: `start_time` — the race's local gun time (HH:MM), what the objective bar's
    # countdown targets. NULL = the old semantics (count to midnight).
    if "start_time" not in ocols:
        db.execute("ALTER TABLE objectives ADD COLUMN start_time TEXT")
    # SH-64 migration: `start_tz` — the IANA zone the gun time is in, so a countdown abroad reads the
    # race's clock, not the viewer's. NULL = the old semantics (the viewer's own zone).
    if "start_tz" not in ocols:
        db.execute("ALTER TABLE objectives ADD COLUMN start_tz TEXT")
    # SH-11 migration: `raceday` — the athlete's race-day plan (display-only text) — and `raceday_at`,
    # the stamp of its last save. NULL = no plan.
    if "raceday" not in ocols:
        db.execute("ALTER TABLE objectives ADD COLUMN raceday TEXT")
    if "raceday_at" not in ocols:
        db.execute("ALTER TABLE objectives ADD COLUMN raceday_at TEXT")
    # SH-49 migration: the same stamp on away windows, so ✕ gets a 24 h put-back like a race.
    avcols = {r["name"] for r in db.execute("PRAGMA table_info(availability)").fetchall()}
    if "removed_at" not in avcols:
        db.execute("ALTER TABLE availability ADD COLUMN removed_at TEXT")
    # Self-healing migration: deactivate any legacy *active* no-op adjustment (multiplier ≥ 1,
    # no easy-only, no medical) saved before the §6c routing fix — those were reflections that
    # got stored as an "Active adjustment" and still render a pointless banner. New no-ops are
    # already blocked at /api/adjustment/apply; this clears the historical ones. Real ease/medical
    # adjustments are never touched.
    for row in db.execute("SELECT id, directive FROM adjustments WHERE active=1").fetchall():
        try:
            if is_noop_adjustment(json.loads(row["directive"])):
                db.execute("UPDATE adjustments SET active=0 WHERE id=?", (row["id"],))
        except (ValueError, TypeError):
            continue
    # 0.60.4 — the override ledger's denominator moved to the sheet (track_record_override_rescore):
    # rows scored against the old basis go once, and the scan re-writes the weeks that still qualify
    # now rather than at the next nightly pass. The scan is the nightly's own code; a failure here
    # must not keep the app from starting — the nightly will run it again.
    if track_record_override_rescore(db):
        try:
            track_record_scan(db)
        except Exception as e:                                   # noqa: BLE001 — start-up must survive
            print(f"[init_db] override re-score deferred to the nightly scan: {e}", file=sys.stderr)
    db.commit()
    db.close()


def _seconds_since(iso):
    """Seconds since an ISO timestamp written by _now_iso (UTC, tz-aware); inf if unparseable."""
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    except (ValueError, TypeError):
        return float("inf")


# §TZ — ONE CLOCK. "Today" is a CALENDAR DAY, and the engine's day must be the ATHLETE'S day.
# The scheduler was the only thing that knew that: it reads `SYNC_TZ` and is tz-aware, so the nightly
# job fires at the right wall-clock hour. Everything ELSE asks the process for the date — 58 naive
# `datetime.now()` / `date.today()` sites, from `today` in the plan generator down to the key
# `snapshot_shape` writes rows under — and the containers run UTC. So between 00:00 and 02:00
# Luxembourg time the whole engine believes it is YESTERDAY, while activity rows carry Runalyze's
# LOCAL date. Two clocks in one database: the §PRO20 defect class. MEASURED on my DB: 22 of 53
# shape snapshots (42%) were captured at 22:00–24:00Z — i.e. after local midnight — and filed under
# the previous day, and 3 of 79 plans were built for the wrong day outright.
#
# ⚠⚠ THE OBVIOUS FIX — `TZ=${SH_TZ:-UTC}` in docker-compose.yml — IS INERT IN THIS IMAGE, and would
# have been inert SILENTLY, exactly the way the missing SH_SYNC_AT pass-through was. `time.tzset()`
# reads glibc's database at /usr/share/zoneinfo, which python:3.12-slim does not ship (requirements.txt
# says so in as many words); the `tzdata` PyPI package we depend on serves Python's `zoneinfo` only.
# Given an unloadable name glibc does not fail — it parses "Europe/Luxembourg" as a POSIX abbreviation
# with a ZERO offset and runs on UTC, reporting tzname ('Europe', 'Europe'). Verified both ways here.
# So: point TZDIR at the tzdata package when the system database is absent, and then PROVE the change
# took by comparing the naive clock against the tz-aware one. A timezone fix that cannot say whether
# it worked is the same failure one layer up.
PROCESS_TZ = None        # the zone this process's NAIVE datetimes are on — set only once proven
PROCESS_TZ_NOTE = None   # why it is not SH_TZ, when it is not (surfaced by det/one-clock)


def _glibc_tzdir(system_has_db=None):
    """Where glibc's tzset() must be pointed to find the IANA database, or None to leave TZDIR as it
    is. python:3.12-slim ships NO /usr/share/zoneinfo (requirements.txt says so where it declares the
    `tzdata` wheel), and that wheel serves Python's `zoneinfo` only — so in the container the wheel's
    own database is the only thing tzset() can read, and without this the whole timezone fix is inert
    there. `system_has_db` is injectable so the CONTAINER's case can be constructed on a host that has
    the system database and would otherwise mask this limb entirely (it did: the first revert test
    passed here and would have failed on my NAS)."""
    if system_has_db is None:
        system_has_db = os.path.isdir("/usr/share/zoneinfo")
    if os.environ.get("TZDIR") or system_has_db:
        return None                      # already discoverable — never override an explicit TZDIR
    try:
        import tzdata
        d = os.path.join(os.path.dirname(tzdata.__file__), "zoneinfo")
        return d if os.path.isdir(d) else None
    except Exception:
        return None


def _process_tz_for(value, source):
    """The zone the PROCESS clock should be on for a resolved tz setting — None = leave the host clock
    alone. Extracted so the rule that actually matters is testable on its own rather than implied by
    an `if` at the call site: an UNCONFIGURED timezone must not move anything. The spec's default is
    "UTC", and applying that would drag `today` onto UTC on every host whose own clock was already the
    athlete's — a laptop, a NAS set to local time — which is this very defect pointed backwards."""
    return None if source == "default" else ((value or "").strip() or None)


def _apply_process_tz(tzname):
    """Put this process's naive clock on `tzname` and return it, or None (leaving the clock alone).
    Idempotent, and safe to call again when the setting changes. Never raises: a timezone that cannot
    be applied must degrade to the previous behaviour loudly, never take the app down."""
    global PROCESS_TZ, PROCESS_TZ_NOTE
    name = (tzname or "").strip()
    if not name:
        return PROCESS_TZ            # nothing requested ⇒ nothing changed, and say so truthfully:
        #                              clobbering PROCESS_TZ here would report a clock we never moved
    PROCESS_TZ_NOTE = None
    try:
        zone = ZoneInfo(name)
    except Exception:
        PROCESS_TZ, PROCESS_TZ_NOTE = None, f"{name!r} is not a resolvable IANA zone"
        print(f"[tz] {PROCESS_TZ_NOTE} — the engine's 'today' stays on the container clock")
        return None
    if not hasattr(time, "tzset"):                    # non-POSIX host (Windows): zoneinfo works, tzset doesn't
        PROCESS_TZ, PROCESS_TZ_NOTE = None, "time.tzset() is unavailable on this platform"
        print(f"[tz] {PROCESS_TZ_NOTE} — the engine's 'today' stays on the container clock")
        return None
    _tzdir = _glibc_tzdir()
    if _tzdir:
        os.environ["TZDIR"] = _tzdir
    os.environ["TZ"] = name
    time.tzset()
    # PROVE IT. glibc silently falls back to UTC for a name it cannot load, so the only honest test is
    # whether the naive clock now agrees with the tz-aware one. Both reads are microseconds apart and
    # every real UTC offset is ≥ 15 minutes, so 5 minutes is a wide, unambiguous margin.
    if abs((datetime.now() - datetime.now(zone).replace(tzinfo=None)).total_seconds()) > 300:
        PROCESS_TZ, PROCESS_TZ_NOTE = None, (
            f"tzset() would not load {name!r} (no IANA database on this host) — naive clock left on "
            f"{time.tzname[0]}")
        print(f"[tz] {PROCESS_TZ_NOTE}")
        return None
    PROCESS_TZ = name
    return name


_apply_process_tz(os.environ.get("SH_TZ", ""))   # bootstrap from env; the settings store re-applies
#                                                  the stored value once the DB is open (see
#                                                  apply_settings_overrides), which is authoritative




# ── Runtime settings, the PANEL side (the spec + resolver live in sh_engine.py) ───────────────
# Reading a setting is engine work — the plan needs the manual LTHR and the date of birth — so
# SETTINGS_SPEC and `_resolve_setting` went with the engine (TECH-12). What stays here is the part
# that is about the console: rendering the settable set with its provenance, validating what a human
# typed, and applying a save to the live process.
def current_settings(db):
    """The settable set with effective value + provenance — the GET /api/settings payload."""
    out = []
    for s in SETTINGS_SPEC:
        value, source = _resolve_setting(db, s)
        out.append({"key": s["key"], "label": s["label"], "kind": s["kind"],
                    "help": s["help"], "value": value, "source": source})
    return out


def _units_pref(db=None):
    """0.58.0 (U5) — 'km' or 'mi': the DISPLAY choice the page boots with (`window.SH.units`). The
    engine plans in kilometres and every API stays metric; the page converts at the edge."""
    spec = next(sp for sp in SETTINGS_SPEC if sp["key"] == "units")
    v, _ = _resolve_setting(db if db is not None else get_db(), spec)
    return "mi" if str(v or "").strip().lower() == "mi" else "km"


def validate_setting(key, value):
    """(ok, error) for one setting's raw string, BEFORE persisting. house_* land in header HTML (now
    escaped at the render site too — this is the friendlier first line of defence + a real http(s)
    scheme check); the rest get a format/parse check so a bad value can't silently disable the widget
    or the nightly sync."""
    value = value if isinstance(value, str) else ""
    if key in ("house_url", "house_name", "private_url") and any(c in value for c in '"<>'):
        return False, "cannot contain quotes or angle brackets"
    if key in ("house_url", "private_url") and value and not re.match(r"^https?://", value):
        return False, "must start with http:// or https://"
    if key.startswith("ai_") and value.strip() and value.strip() not in ("0", "1"):
        return False, "1 (on) or 0 (off)"
    if key == "units" and value.strip() and value.strip().lower() not in ("km", "mi"):
        return False, "km or mi"
    if key == "tz" and value.strip():
        try:
            ZoneInfo(value.strip())
        except Exception:
            return False, "not a valid IANA timezone (e.g. Europe/Luxembourg)"
    if key == "manual_lthr" and value.strip():
        v = value.strip()
        if not v.isdigit() or not (MANUAL_LTHR_RANGE[0] <= int(v) <= MANUAL_LTHR_RANGE[1]):
            return False, (f"a whole number {MANUAL_LTHR_RANGE[0]}–{MANUAL_LTHR_RANGE[1]} bpm "
                           "(or empty to derive from your runs)")
    if key == "taper_weeks" and value.strip() and value.strip() not in ("2", "3"):
        return False, "2 or 3 weeks (or empty for automatic: 3 on a road of 16 weeks or more, else 2)"
    if key == "athlete_age" and value.strip():
        v = value.strip()
        if not v.isdigit() or not (10 <= int(v) <= 100):
            return False, "a whole number of years, 10–100 (or empty for no prior)"
    # §DAYPREF — the engine's own parsers are deliberately FORGIVING (a stored typo must never stop
    # a plan being laid), so this is the layer that refuses one out loud, while the human is still
    # looking at the box they typed it into. Name the days back so the error teaches the format.
    _days = ", ".join(DAY_NAMES)
    if key == "long_run_day" and value.strip():
        if _parse_day(value) is None:
            return False, f"a weekday — one of {_days} (or empty for the default, sun)"
        if len(value.split()) > 1 or "," in value:
            return False, "one day only — the long run has a single home in the week"
    if key == "rest_day_rank" and value.strip():
        parts = value.replace(",", " ").split()
        bad = [w for w in parts if _parse_day(w) is None]
        if bad:
            return False, f"{bad[0]!r} is not a weekday — use {_days}, most wanted rest first"
        seen = [_parse_day(w) for w in parts]
        if len(set(seen)) != len(seen):
            return False, "each day can appear only once — this is a ranking, not a tally"
    return True, None


def apply_settings_overrides(db):
    """Resolve the effective (meta → env → default) values and publish them as ONE new config
    snapshot (TECH-4) — the read-sites take `config()`.
    Called once at startup and after every save. Single-process deployment (one waitress process, many
    threads sharing these globals), so a save is visible to every request thread at once. The scheduler
    thread reads the zone off the config live, but only re-arms its sleep on the NEXT cycle — so a tz
    change lands on the next scheduled sync (as the help text says), not the one already counting
    down. TECH-4: the values are resolved first and published in ONE swap, so no request thread can
    catch this half-applied."""
    tzval, tzsrc = _resolve_setting(db, SETTINGS_BY_KEY["tz"])
    tzname = tzval.strip() or "UTC"
    try:
        tz = ZoneInfo(tzname)
    except Exception:   # validated on save; a stored zone can still be absent from this host's tzdata
        tz = config().sync_tz
        print(f"[settings] ignoring unresolvable tz {tzname!r}; keeping {tz.key}")
    # TECH-4 — every value is resolved FIRST, then published in ONE swap: a request thread reading
    # the config while a save runs sees the whole old snapshot or the whole new one, never the new
    # house URL beside the old house name.
    _config_swap(
        athlete_context=_resolve_setting(db, SETTINGS_BY_KEY["athlete_context"])[0].strip(),
        house_url=_resolve_setting(db, SETTINGS_BY_KEY["house_url"])[0].strip(),
        house_name=_resolve_setting(db, SETTINGS_BY_KEY["house_name"])[0].strip(),
        private_url=_resolve_setting(db, SETTINGS_BY_KEY["private_url"])[0].strip(),
        sync_tz=tz,
    )
    # §DAYPREF — the week shape lives in the ENGINE, not in `config()`: `_run_days` is called deep
    # inside the week lay, far below anything holding a db handle, so the preference is published as
    # an engine module global (the pattern SETTINGS_SPEC's own contract describes — "the effective
    # value lives in the same module global each read-site already uses"). Both halves go in ONE
    # call, and `set_day_preferences` swaps them as ONE tuple, so a regeneration racing a save can
    # never lay a week from the new long-run day and the old rest ranking.
    # ⚠ This changes only how the NEXT plan is laid. A plan already generated keeps the shape it was
    # generated with until the athlete regenerates — the same staleness §FT7 already labels.
    set_day_preferences(
        _resolve_setting(db, SETTINGS_BY_KEY["long_run_day"])[0],
        _resolve_setting(db, SETTINGS_BY_KEY["rest_day_rank"])[0])
    # §TZ — the SAME zone owns the engine's calendar day, not just the nightly job's wall clock. This
    # is the authoritative apply: the import-time bootstrap only sees the env var, and the stored
    # setting overrides it. Applying it here also means a tz changed in the Settings window moves
    # "today" for the next request, not only the next scheduled sync.
    # ⚠ ONLY WHEN IT WAS ACTUALLY CHOSEN. The spec's default is "UTC", and forcing the process onto it
    # would move `today` on every host whose own clock was ALREADY the athlete's — a developer laptop,
    # a NAS set to local time — which is the same defect pointed the other way, and not byte-identical.
    # An unconfigured timezone means "keep the host clock", exactly as before this existed. The
    # scheduler's UTC default is unchanged and stays where it was: it needs a concrete zone to arm a
    # wall-clock alarm; the calendar day does not.
    _apply_process_tz(_process_tz_for(tzval, tzsrc))


def _stamp_manual_lthr(db, val):
    """Stamp the manual-LTHR entry date — its confidence DECAYS with age (guardrail #2: LTHR moves
    with fitness). Only a CHANGED value re-stamps: re-saving the same number doesn't re-freshen it
    (re-test, don't re-type)."""
    if val.strip() and val.strip() != (get_meta(db, "set:manual_lthr") or "").strip():
        set_meta(db, "manual_lthr_set_on", datetime.now().date().isoformat())


def save_settings(db, updates):
    """Validate + persist a {key: raw_string} map to meta, then re-apply the globals. Unknown keys
    are ignored; secrets can't be set (they aren't in SETTINGS_SPEC). All-or-nothing: if ANY value
    fails validation, nothing is written. Returns (ok, errors_by_key)."""
    errors, valid = {}, {}
    for key, val in (updates or {}).items():
        if key not in SETTINGS_BY_KEY:
            continue
        val = "" if val is None else str(val)
        ok, err = validate_setting(key, val)
        if ok:
            valid[key] = val
        else:
            errors[key] = err
    if errors:
        return False, errors
    for key, val in valid.items():
        if key == "manual_lthr":
            _stamp_manual_lthr(db, val)
        set_meta(db, "set:" + key, val)
    db.commit()
    apply_settings_overrides(db)
    return True, {}


# ── Secrets store (private-only; NEVER the shared ./data DB) ───────────────────
# The Runalyze token + Claude API key. Unlike SETTINGS_SPEC these are SECRETS, so they live in a
# SEPARATE store (SH_SECRETS_DB) the deploy mounts ONLY to the private container — the public
# read-only container shares ./data and would otherwise READ them (the same leak class as §H7). A
# self-hoster sets them in the private Settings window (no .env edit, no restart) and they apply live.
# WRITE-ONLY at the API: status (configured + provenance) is returned, never the value back. In
# READONLY the store is never touched — even a mis-mounted file is ignored on the public box.
SECRETS_DB = Path(os.environ.get("SH_SECRETS_DB", "secrets.db"))
# 0.56.0 (review S6) — values in the store are ENCRYPTED at rest (Fernet: AES-128-CBC + HMAC-SHA256).
# The key comes from SH_SECRET_KEY (scrypt-derived; keeps the key off the volume) or, absent that,
# from a random key file beside the store, created once with mode 0600. Theft of the store alone
# now yields ciphertext; theft of the store AND the key file (or the env) is the same exposure as
# before. Rows written by earlier releases are plaintext and are encrypted in place at boot.
SECRETS_KEY_FILE = Path(os.environ.get("SH_SECRETS_KEY_FILE") or str(SECRETS_DB.with_name("secrets.key")))
_ENC_PREFIX = "enc:v1:"
_fernet = None


def _secrets_fernet():
    global _fernet
    if _fernet is None:
        from cryptography.fernet import Fernet
        env = os.environ.get("SH_SECRET_KEY", "")
        if env:
            raw = hashlib.scrypt(env.encode("utf-8"), salt=b"sparinghorse/secrets/v1",
                                 n=2 ** 14, r=8, p=1, dklen=32, maxmem=2 ** 26)
        elif SECRETS_KEY_FILE.exists():
            raw = base64.urlsafe_b64decode(SECRETS_KEY_FILE.read_text(encoding="utf-8").strip())
        else:
            raw = os.urandom(32)
            fd = os.open(str(SECRETS_KEY_FILE), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(base64.urlsafe_b64encode(raw).decode("ascii"))
            print(f"[secrets] new encryption key written to {SECRETS_KEY_FILE} — set SH_SECRET_KEY "
                  f"to keep the key off the volume")
        _fernet = Fernet(base64.urlsafe_b64encode(raw))
    return _fernet


def _enc(value):
    return _ENC_PREFIX + _secrets_fernet().encrypt(value.encode("utf-8")).decode("ascii")


def _dec(stored):
    if not stored.startswith(_ENC_PREFIX):
        return stored                       # a row from before 0.56.0; _secrets_migrate rewrites it
    return _secrets_fernet().decrypt(stored[len(_ENC_PREFIX):].encode("ascii")).decode("utf-8")


def _secrets_get(key):
    """One decrypted value from the store, or None. Unlike `_stored_secret` this does NOT consult
    READONLY — it is the raw read the auth layer uses; the public box never calls it."""
    try:
        conn = _secrets_conn()
        row = conn.execute("SELECT value FROM secret WHERE key=?", (key,)).fetchone()
        conn.close()
    except Exception as e:
        print(f"[secrets] read {key} failed: {e}")
        return None
    if not row or not row[0]:
        return None
    try:
        return _dec(row[0])
    except Exception:
        print(f"[secrets] cannot decrypt {key!r} — SH_SECRET_KEY changed or the key file was "
              f"replaced; the stored value is unreadable and must be entered again")
        return None


def _secrets_put(key, value):
    """Write (or, for an empty value, delete) one value, encrypted."""
    conn = _secrets_conn()
    try:
        if value is None or value == "":
            conn.execute("DELETE FROM secret WHERE key=?", (key,))
        else:
            conn.execute("INSERT INTO secret(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, _enc(value)))
        conn.commit()
    finally:
        conn.close()


def _secrets_migrate():
    """Encrypt every plaintext row in place (the store as earlier releases wrote it). Returns the
    count. Rows that are encrypted but unreadable are reported, not touched."""
    conn = _secrets_conn()
    try:
        rows = conn.execute("SELECT key, value FROM secret").fetchall()
        n = 0
        for key, value in rows:
            if not value:
                continue
            if value.startswith(_ENC_PREFIX):
                try:
                    _dec(value)
                except Exception:
                    print(f"[secrets] {key!r} cannot be decrypted with the current key")
                continue
            conn.execute("UPDATE secret SET value=? WHERE key=?", (_enc(value), key))
            n += 1
        conn.commit()
        return n
    finally:
        conn.close()

SECRET_SPEC = [
    {"key": "runalyze_token", "env": "RUNALYZE_TOKEN", "label": "Runalyze API token",
     "help": "From Runalyze → Settings → Personal API. Required to sync your training data."},
    {"key": "anthropic_api_key", "env": "ANTHROPIC_API_KEY", "label": "Claude API key",
     "help": "Optional — turns on AI plan explanations and natural-language adjustments. Without it "
             "the deterministic engine still does all the planning and safety clamping."},
    # Suunto Cloud API (partner program) — the three app credentials from apizone.suunto.com. All
    # optional: without them the watch push is simply off. The user OAuth tokens are NOT here —
    # they're stored internally (see SUUNTO_TOKENS_KEY) after the one-time Connect authorization.
    {"key": "suunto_client_id", "env": "SUUNTO_CLIENT_ID", "label": "Suunto app client ID",
     "help": "From apizone.suunto.com → your OAuth app (auto-generated client id). Optional — enables "
             "pushing planned sessions to a Suunto watch as SuuntoPlus Guides."},
    {"key": "suunto_client_secret", "env": "SUUNTO_CLIENT_SECRET", "label": "Suunto app client secret",
     "help": "The client secret you set on the same OAuth app in apizone.suunto.com."},
    {"key": "suunto_subscription_key", "env": "SUUNTO_SUBSCRIPTION_KEY", "label": "Suunto subscription key",
     "help": "API Zone → your profile → subscriptions (primary or secondary key both work)."},
]
SECRET_BY_KEY = {s["key"]: s for s in SECRET_SPEC}
# §BEAT (0.61.0) — a module that adds secrets to the spec also owns their validity probe: key → fn(value)
# returning 'valid' | 'invalid' | 'unknown'. Consulted by validate_secret before its built-in cases.
SECRET_VALIDATORS = {}


def _secrets_conn():
    """Open (creating if needed) the private-only secrets store. Callers guarantee not-READONLY."""
    conn = sqlite3.connect(SECRETS_DB, timeout=15)
    try:                          # 0.27.0 — live credentials: owner-only on disk. Best-effort: an odd
        os.chmod(SECRETS_DB, 0o600)   # volume/Windows may refuse, and the store still works.
    except Exception:
        pass
    conn.execute("CREATE TABLE IF NOT EXISTS secret (key TEXT PRIMARY KEY, value TEXT)")
    return conn


def _stored_secret(key):
    """The window-set secret value, or None. ALWAYS None in READONLY — the public container must never
    read a secret even if the store is somehow present beside it."""
    if READONLY:
        return None
    return _secrets_get(key)


def _resolve_secret(spec):
    """Effective (value, source) for a secret: a window-set value wins, else the env var, else none."""
    v = _stored_secret(spec["key"])
    if v:
        return v, "saved"
    env = os.environ.get(spec["env"], "")
    if env:
        return env, "env"
    return "", "none"


def secret_fingerprint(value):
    """§SG — eight hex characters of sha256(value), or "" for an unset secret.

    The write-only field is the right posture (a key is never sent back to the browser), but it left
    the user unable to answer the one question a key box has to answer: *which* value is in there.
    After rotating a token, "configured" looks identical before and after — a save that silently
    failed and a save that worked are the same screen. A fingerprint is the smallest thing that
    distinguishes them, and it is not a leak: sha256 is one-way, eight hex characters of a
    high-entropy credential identify without describing, and the athlete can compute the same digest
    on their own machine to confirm the box holds the value they think it does:

        printf %s "$TOKEN" | sha256sum | cut -c1-8

    Unsalted on purpose — a salt would make it uncheckable, which is the whole point of having it."""
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def secret_status():
    """GET payload: per-secret configured flag, provenance and FINGERPRINT — never the value."""
    out = []
    for s in SECRET_SPEC:
        value, source = _resolve_secret(s)
        out.append({"key": s["key"], "label": s["label"], "help": s["help"],
                    "configured": bool(value), "source": source,
                    "fingerprint": secret_fingerprint(value)})
    return out


def apply_secret_overrides():
    """Resolve the effective (stored → env) secrets and publish them as ONE new config snapshot
    (TECH-4). The generation it bumps is what makes the cached LLM client AND the cached REST session
    rebuild, so a key change takes effect live on both. Called at startup and after each save. No-op
    in READONLY — the public container keeps its empty env and never holds a secret."""
    if READONLY:
        return
    # TECH-4 — one swap for both secrets, and the generation it bumps is what makes the cached HTTP
    # session and LLM client rebuild themselves: no explicit cache-busting to forget. (The old code
    # reset `_anthropic_client` by hand and never reset `_session`, so a new Runalyze token reached
    # MCP — which reads it per call — but not REST, which had baked it into the session headers.)
    _config_swap(runalyze_token=_resolve_secret(SECRET_BY_KEY["runalyze_token"])[0],
                 anthropic_api_key=_resolve_secret(SECRET_BY_KEY["anthropic_api_key"])[0])


def save_secret(key, value):
    """Set (or clear, when blank) one secret in the private store, then apply live. An empty value =
    clear → fall back to env. Returns (ok, error); NEVER echoes the value. Refused in READONLY."""
    if READONLY:
        return False, "not available on the public instance"
    if key not in SECRET_BY_KEY:
        return False, "unknown key"
    value = "" if value is None else str(value).strip()
    try:
        conn = _secrets_conn()
        if value:
            conn.execute("INSERT INTO secret(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, _enc(value)))
        else:
            conn.execute("DELETE FROM secret WHERE key=?", (key,))   # clear → env fallback
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[secrets] write {key} failed: {e}")
        return False, "could not save — check the server log"
    apply_secret_overrides()
    if key == "runalyze_token":
        start_scheduler()   # a freshly-set token enables the nightly sync (idempotent; no-op if on)
    return True, None


def validate_secret(key):
    """Live validity probe for one secret — lets the Settings window distinguish 'in use & valid' from
    'set but the provider rejected it' and 'not set'. Returns 'valid' | 'invalid' | 'unset' | 'unknown'
    ('unknown' = a network/transient error we can't pin on the key). Cheap: a single authenticated GET
    with NO generation cost — Runalyze `statistics/current`, Anthropic `GET /v1/models` (key check, not a
    completion). Always 'unset' in READONLY — the public box never holds a secret to test."""
    if READONLY or key not in SECRET_BY_KEY:
        return "unset"
    value = _resolve_secret(SECRET_BY_KEY[key])[0]
    if not value:
        return "unset"
    if key in SECRET_VALIDATORS:          # §BEAT — a module-owned key probes through its own module
        try:
            return SECRET_VALIDATORS[key](value)
        except Exception as e:
            print(f"[secrets] validate {key} failed: {e}")
            return "unknown"
    try:
        if key == "runalyze_token":
            r = requests.get(f"{RUNALYZE_BASE}/statistics/current",
                             headers={"token": value, "Accept": "application/json",
                                      "User-Agent": USER_AGENT}, timeout=8)
            if r.status_code == 200:
                return "valid"
            return "invalid" if r.status_code in (401, 403) else "unknown"
        if key == "anthropic_api_key":
            import anthropic
            try:
                # models.list() is a plain GET — validates the key, bills no tokens. max_retries=0 so a
                # bad key fails fast instead of backing off.
                anthropic.Anthropic(api_key=value, timeout=8.0, max_retries=0).models.list()
                return "valid"
            except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
                return "invalid"
            except Exception:
                return "unknown"
        if key.startswith("suunto_"):
            # The app credentials only prove themselves in the OAuth dance / an authorised call, so:
            # once CONNECTED we probe the guides list (exercises subscription key + access token);
            # before that the honest answer is "unknown" (badge shows plain "configured").
            if key == "suunto_subscription_key" and _suunto_tokens():
                tok = suunto_access_token()
                if not tok:
                    return "unknown"
                r = requests.get(f"{SUUNTO_API_BASE}/v2/guides/items",
                                 headers=_suunto_headers(tok, value), timeout=8)
                if r.status_code == 200:
                    return "valid"
                return "invalid" if r.status_code in (401, 403) else "unknown"
            return "unknown"
    except Exception as e:
        print(f"[secrets] validate {key} failed: {e}")
        return "unknown"
    return "unknown"


# ── Suunto Cloud API — SuuntoPlus Guides push (§SG) ─────────────────────────
# Partner-program integration (approved 2026-07-10): the plan's next few days are converted to
# SuuntoPlus Guides and pushed to the athlete's watch, so each prescribed session shows its steps,
# pace band, and HR band ON the wrist during the run. Three layers, cleanly separable:
#   1. OAuth2 (authorization-code + refresh) — one-time "Connect Suunto" in Settings; the user
#      token pair lives in the PRIVATE secrets store under an internal key (never in the UI spec).
#   2. session_to_guide() — a PURE converter: plan session dict → guide.zip bytes (det-testable).
#   3. push_guides() — idempotent upload of the next window via externalId (update, never duplicate).
SUUNTO_OAUTH_BASE = "https://cloudapi-oauth.suunto.com"
SUUNTO_API_BASE = "https://cloudapi.suunto.com"
SUUNTO_TOKENS_KEY = "suunto_oauth_tokens"   # internal secrets-store row (JSON); not in SECRET_SPEC
SUUNTO_PUSH_DAYS = int(os.environ.get("SH_SUUNTO_PUSH_DAYS", "7"))  # nightly horizon (today + N-1)
_suunto_oauth_state = {}                    # state nonce → issue time (single-user; CSRF guard)


def _suunto_conf():
    """Effective app credentials (stored → env), or '' where unset."""
    return {k: _resolve_secret(SECRET_BY_KEY[k])[0]
            for k in ("suunto_client_id", "suunto_client_secret", "suunto_subscription_key")}


def _suunto_tokens():
    """The stored user token pair {access_token, refresh_token, expires_at, user} or None."""
    raw = _stored_secret(SUUNTO_TOKENS_KEY)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _save_suunto_tokens(tok):
    """Persist (or clear, when None) the user token pair. Internal key — save_secret() refuses
    non-SECRET_SPEC keys on purpose, so this writes the store directly. Refused in READONLY."""
    if READONLY:
        return False
    try:
        conn = _secrets_conn()
        if tok:
            conn.execute("INSERT INTO secret(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (SUUNTO_TOKENS_KEY, _enc(json.dumps(tok))))
        else:
            conn.execute("DELETE FROM secret WHERE key=?", (SUUNTO_TOKENS_KEY,))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"[suunto] token store write failed: {e}")
        return False


def _jwt_user(access_token):
    """The Suunto username from the JWT's custom 'user' claim (display only — no verification
    needed: the token came straight from Suunto's token endpoint over TLS)."""
    try:
        payload = access_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("user")
    except Exception:
        return None


def _suunto_token_request(form):
    """One POST to the token endpoint (code exchange or refresh), basic-auth'd with the app
    credentials. Returns the stored-shape token dict, or raises with the provider's error text."""
    conf = _suunto_conf()
    r = requests.post(f"{SUUNTO_OAUTH_BASE}/oauth/token", data=form,
                      auth=(conf["suunto_client_id"], conf["suunto_client_secret"]),
                      headers={"Accept": "application/json"}, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"token endpoint {r.status_code}: {r.text[:200]}")
    d = r.json()
    return {"access_token": d["access_token"],
            # refresh responses may omit refresh_token → keep the old one (caller merges)
            "refresh_token": d.get("refresh_token"),
            "expires_at": time.time() + float(d.get("expires_in", 86400)),
            "user": _jwt_user(d["access_token"])}


def suunto_access_token():
    """A currently-valid access token, refreshing through the stored refresh_token when within
    2 minutes of expiry. None ⇒ not connected (or refresh failed — reconnect via Settings)."""
    tok = _suunto_tokens()
    if not tok:
        return None
    if time.time() < tok.get("expires_at", 0) - 120:
        return tok["access_token"]
    try:
        new = _suunto_token_request({"grant_type": "refresh_token",
                                     "refresh_token": tok["refresh_token"]})
        if not new.get("refresh_token"):
            new["refresh_token"] = tok["refresh_token"]
        if not new.get("user"):
            new["user"] = tok.get("user")
        _save_suunto_tokens(new)
        return new["access_token"]
    except Exception as e:
        print(f"[suunto] token refresh failed: {e}")
        return None


def _suunto_headers(access_token, sub_key=None):
    """Headers every Cloud-API call needs: the user JWT + the app's subscription key."""
    return {"Authorization": f"Bearer {access_token}",
            "Ocp-Apim-Subscription-Key": sub_key or _suunto_conf()["suunto_subscription_key"],
            "User-Agent": USER_AGENT}


def suunto_status():
    """Settings-window payload: app-credentials configured? user connected (as whom)? Never a token."""
    conf = _suunto_conf()
    tok = _suunto_tokens()
    return {"configured": all(conf.values()), "connected": bool(tok),
            "user": (tok or {}).get("user")}


# ── §SG guide converter (pure) ───────────────────────────────────────────────
# guide.json facts confirmed from apizone.suunto.com/suuntoplus-guide-description (2026-07-10):
# targetPace/targetSpeed are in m/s (NOT sec/km); stepDuration seconds / stepDistance metres;
# repeats exist but a flat 1–1000 step list is equally valid (our reps arrays are already flat,
# with per-rep detail text, so flat steps preserve more information than folding into `repeat`).
# Field/step title limits: step title ≤13 chars, field title ≤9 when several fields share a step;
# text field ≤54 chars; name ≤60, shortDescription ≤23, description ≤256, externalId ≤64.
# The guide's "more info" link shown in the Suunto app — cosmetic metadata. Overridable so a
# self-hoster can point it at their own instance; the neutral default is the project repo.
SUUNTO_GUIDE_URL = os.environ.get("SH_GUIDE_URL") or "https://github.com/dros74/sparinghorse"
SUUNTO_ACTIVITY_RUNNING = 1
# Plan intensity zone → the app's HR zone band (hr_zones() Z1–Z5 tuples). §SG5 (0.68.10) — "easy"
# is Z1 only: its top is the Z1/Z2 cutoff, the same ceiling (LTHR_EASY_FRAC × LTHR) the
# effort-discipline panel grades easy runs against, so the wrist band and the panel agree.
_SUUNTO_ZONE_TO_HRZ = {"easy": ("Z1", "Z1"), "easy_top": ("Z2", "Z2"), "lt1": ("Z2", "Z3"),
                       "marathon": ("Z3", "Z3"), "threshold": ("Z4", "Z4"),
                       "interval": ("Z5", "Z5"), "p5k": ("Z5", "Z5")}
_icon_png_cache = None


def _guide_txt(s, limit):
    """Clamp to the watch charset (the docs' minimum supported set) + a length limit. A character the
    device cannot render is TRANSLITERATED where it carries meaning and dropped where it is
    decoration. The distinction was learned the hard way: `@` is not in the set, the old code simply
    deleted it, and `2min @ interval` reached the wrist as `2min  interval` — the instruction with
    its preposition removed. The map below is the FULL out-of-charset inventory of the plan corpus
    (60 saved plans: @ — × ₂ – ✓ ≥), not a guess about what might show up; ✓ is the one that stays
    dropped, being a decoration on a note whose sentence reads the same without it."""
    s = s or ""
    for _bad, _good in (("@", "at"), ("×", "x"), ("₂", "2"), ("≥", ">="),
                        ("—", "-"), ("–", "-"), ("’", "'"), ("·", "-")):
        s = s.replace(_bad, _good)
    s = "".join(ch for ch in s if ch in
                " !\"#$%&'()*+,-./0123456789:;<=>?ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                "abcdefghijklmnopqrstuvwxyz|°")
    return s[:limit].strip()


def _icon_png():
    """A 300×300 solid-terracotta PNG built with stdlib only (no PIL in the image). Cached — it's
    byte-identical for every guide."""
    global _icon_png_cache
    if _icon_png_cache is None:
        w = h = 300
        rgb = bytes((0xb5, 0x54, 0x3b))                     # house terracotta accent
        raw = b"".join(b"\x00" + rgb * w for _ in range(h))  # filter 0 per row

        def chunk(tag, data):
            c = tag + data
            return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c))
        _icon_png_cache = (b"\x89PNG\r\n\x1a\n"
                           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                           + chunk(b"IDAT", zlib.compress(raw, 6))
                           + chunk(b"IEND", b""))
    return _icon_png_cache


def _pace_target(sec_per_km, band=0.05):
    """targetPace field from a sec/km pace: centre m/s with a ±band window."""
    if not sec_per_km:
        return None
    v = 1000.0 / sec_per_km
    return {"type": "targetPace", "title": "pace",
            "value": round(v, 3), "min": round(v * (1 - band), 3), "max": round(v * (1 + band), 3)}


def _pace_label(sec_per_km):
    """m:ss/km — the pace vocabulary the athlete reads on the plan. The wire format is m/s
    (`_pace_target`); nobody wants 3.333 shouted at them mid-rep."""
    if not sec_per_km:
        return None
    m, sec = divmod(int(round(sec_per_km)), 60)
    return f"{m}:{sec:02d}/km"


def _guide_notification(title, text, dur, pace_sec, hr):
    """The ~20-second popup the watch shows AT A STEP BOUNDARY — §SG3, and the reason the first
    guided workout guided nothing. Everything else a step carries (countdown, pace and HR targets,
    detail line) lives on the SuuntoPlus display, which is a SCREEN OF ITS OWN: on a Race S the user gets
    there by pressing the crown during the exercise, and the watch never switches to it for the athlete. So
    the transitions fired on time, the watch beeped at every boundary, and the athlete was told
    nothing — all the instructions were on a page nobody was looking at. This popup is the only part
    of a guide that arrives on whatever screen is actually in front of the user.

    Segments are appended whole while they fit the documented 54 characters: a target cut in half
    ('HR 169-1') is worse than a target left out. The duration is dropped when the detail already
    opens with it, so a rep does not announce itself as '2min - 2min at interval'."""
    segs = [seg for seg in ((dur if dur and (not text or dur not in text) else None), text,
                            _pace_label(pace_sec),
                            (f"HR {hr['min']}-{hr['max']}" if hr else None)) if seg]
    out = ""
    for seg in segs:
        cand = f"{out} - {seg}" if out else seg
        if len(cand) <= 54:
            out = cand
    return {"title": title, **({"text": out} if out else {})}


def _hr_target(zone, hrz):
    """targetHeartRate field for a plan zone, from the app's own hr_zones() grid. None when the
    grid is unavailable (no robust anchor) or the zone is unmapped — pace then guides alone."""
    if not hrz or not hrz.get("zones"):
        return None
    span = _SUUNTO_ZONE_TO_HRZ.get(zone)
    if not span:
        return None
    by_label = {z[0]: z for z in hrz["zones"]}
    lo_z, hi_z = by_label.get(span[0]), by_label.get(span[1])
    if not lo_z or not hi_z:
        return None
    lo = lo_z[1] if lo_z[1] is not None else max(60, (lo_z[2] or 200) - 40)   # Z1 has no floor
    hi = hi_z[2] if hi_z[2] is not None else (hi_z[1] or 150) + 15            # Z5 has no ceiling
    return {"type": "targetHeartRate", "title": "HR",
            "value": int(round((lo + hi) / 2)), "min": int(lo), "max": int(hi)}


def _rep_pace_sec(rep):
    """A rep's numeric sec/km, re-derived from its own km/minutes (the stored fields of record)."""
    if rep.get("km") and rep.get("minutes"):
        return rep["minutes"] * 60.0 / rep["km"]
    return None


def _pace_zone_sec(pace_zones, zone):
    """§SG4 (0.68.8) — a plan's `pace_zones` table (the m:ss/km strings shown on the plan, e.g.
    `{"interval": "4:55/km"}`) read back to sec/km for one zone, or None on any missing/unparseable
    value. `_rep_pace_sec` re-derives a rep's pace from its own km/minutes, but `_qblock` ROUNDS a
    rep's km to 0.1 — a 3-minute interval rep becomes 0.6 km, and re-deriving from that rounded km
    reads back as 5:00/km when the zone itself prices at 4:55/km. Reading the zone's own number
    skips that lossy round-trip entirely."""
    m = re.match(r"\s*(\d+):(\d\d)", str((pace_zones or {}).get(zone) or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def _guide_step(title, text, minutes=None, km=None, pace_sec=None, hr=None, lap=False, layout="easy",
                 cd_title="left", pace_band=None, hr_cap=None):
    """One fields step: countdown + optional pace/HR targets + a detail text line + the boundary
    popup (§SG3), advancing on its own duration (or distance, for the distance-framed simple runs).
    `text` arrives already composed (the rep counter and the "next" hand-over on a reps day are
    §SG4's job, in `session_to_guide`); this only clamps it to the watch's 54-char text field.

    §SG5 (0.68.10) — on the 16 Sep easy run the athlete watched the countdown move and the gauge
    track pace, while "HR 127" and the pace number both sat frozen. Suunto's guide.json spec explains
    both: only the FIRST field in a step's array is drawn as a gauge (live band vs target), so a
    second `target*` field just sits at its static `value` forever; and neither one was ever a live
    reading — a live number comes from a separate METRIC field type (`heartRate`, `pace`, …), which
    the step never sent. `layout` is the fix's dial: "easy" (the default — a simple run's single
    step, or a rep whose effort isn't "work") puts the `targetHeartRate` band first so it gets the
    gauge, then live `heartRate` and `pace` metric fields behind it — or, when `hr` is None (no HR
    grid to band), falls back to the old shape: `targetPace` for the gauge plus a live `heartRate`
    metric, so a self-hoster with no HR data still gets a moving gauge. "work" keeps `targetPace` as
    the gauge (a work rep is paced by definition) and adds only a live `heartRate` metric, no
    `targetHeartRate` field. `hr` still reaches this function on every layout regardless: the
    boundary popup (`_guide_notification`) keeps its HR band on any step that has one, whether or not
    the field itself was drawn.

    §SG6 (0.68.11) — the athlete looked at the §SG5 screen: the gauge on top, then four slots in
    array order, the first two in a large font, the last two small — countdown (large), the band's
    static midpoint "123" (large), live HR (small), live pace (small). Suunto's guide.json
    description is explicit that order is priority ("the watch will give best location / biggest
    size" to the first field) and that a target field is always drawn "as value and as gauge
    element" — so the static midpoint cannot be dropped without losing the gauge, only demoted.
    Easy-class steps with an HR band now send: live `heartRate`, live `pace`, the countdown,
    `targetHeartRate` (gauge), text. Work steps and the no-grid fallback keep their order
    (countdown, `targetPace`, live HR): a rep's target pace is a number worth the big slot.

    §SG7 — the athlete asked, after the 22 Sep 10×3, for the x/xx rep counter on screen
    DURING the reps; it was already in the step title and text (§SG4), but the Race S was measured
    on 23 Sep with two test guides to draw no `text` field at all, in any array position, while it
    does draw each value field's own small `title` label, up to ~10 characters before an ellipsis
    eats the middle. So the counter now rides the countdown field's `title` too — `cd_title`, passed
    in by `session_to_guide` on a multi-rep reps day ("3/9 left" on a work rep, "next 4/9" on the
    recovery before one) — while field order and everything else here is unchanged.

    A long run's finish that runs by heart rate (`finish_split`) is two steps, and each needs one thing
    the plain step cannot say. `pace_band=(fast_sec, slow_sec)` makes the `targetPace` window
    asymmetric — the opening minutes are held to "no faster than the marathon pace", and the
    symmetric ±5 % window of `_pace_target` would let the athlete run 5 % faster and stay in the
    gauge: `max` = 1000/fast, `min` = 1000/slow, the printed `value` the pace not to beat.
    `hr_cap` is the heart-rate step: the band field reads "HR max CAP" (the Race S draws a field's own
    title) with the cap as its value, and the live pace metric stays on screen with no pace target."""
    fields, cond, dur, cd = [], None, None, None
    if minutes:
        cd = {"type": "stepDurationCountdown", "title": cd_title, "value": round(minutes * 60.0, 1)}
        cond = {"type": "stepDuration", "value": round(minutes * 60.0, 1)}
        dur = f"{minutes:g}min"
    elif km:
        cd = {"type": "stepDistanceCountdown", "title": cd_title, "value": round(km * 1000.0, 1)}
        cond = {"type": "stepDistance", "value": round(km * 1000.0, 1)}
        dur = f"{km:g}km"
    pt = _pace_target(pace_sec)
    if pt and pace_band:
        pt = {**pt, "value": round(1000.0 / pace_band[0], 3), "max": round(1000.0 / pace_band[0], 3),
              "min": round(1000.0 / pace_band[1], 3)}
    live_hr = {"type": "heartRate", "title": "HR"}
    if layout == "work" or not hr:
        # the countdown leads, then the pace target (the gauge, and a number worth the big slot),
        # then the live HR
        fields = [f for f in (cd, pt) if f] + [live_hr]
    else:
        # §SG6 (0.68.11) — array order is slot size: live HR and live pace take the two big slots; the
        # countdown and the HR band's static midpoint go to the two small ones. The band field stays
        # in the array because it is what draws the gauge; its printed value is the least useful
        # number on the screen (the middle of a band whose only real edge is the top).
        band_f = {**hr, "title": f"HR max {hr_cap}", "value": hr_cap} if hr_cap else {**hr, "title": "HR band"}
        fields = [live_hr] + ([{"type": "pace", "title": "pace"}] if (pt or hr_cap) else []) \
            + ([cd] if cd else []) + [band_f]
    txt = _guide_txt(text, 54)
    if txt:
        fields.append({"type": "text", "value": txt})
    step = {"type": "fields", "title": _guide_txt(title, 13) or "Run", "fields": fields}
    step["notification"] = _guide_notification(step["title"], txt, dur, pace_sec, hr)
    if lap:
        step["createManualLap"] = True
    if cond:
        step["transitions"] = [{"condition": cond}]
    return step


def session_guide_external_id(session):
    """The idempotency key one session maps to — stable across regenerations of the same date+kind,
    so a re-push UPDATES the watch guide instead of stacking duplicates."""
    return f"sh-{session['date']}-{session.get('kind', 'run')}"[:64]


def guide_lap_offsets(session):
    """§BEAT15 — the activity-timer seconds at which the guide `session_to_guide` builds lays a lap.
    `_guide_step` marks every WORK rep `createManualLap`, and the watch cuts the lap when that step
    begins: at the end of the reps before it (the 20 Sep long run's lap at 5700.0 s is the 95-min
    easy base; the 15 Sep reps day's at 600, 900, …, 3000 s are the warm-up and each 3 + 2 min
    pair). A simple run — one distance-framed step, no reps — lays none. Kept beside the builder
    so that a change to which steps lap changes both."""
    out, t = [], 0.0
    for r in (session or {}).get("reps") or []:
        if r.get("effort") == "work":
            out.append(t)
        t += float(r.get("minutes") or 0) * 60.0
    return out


def session_to_guide(session, hrz=None, pace_zones=None):
    """PURE: one plan session dict → (guide_dict, zip_bytes). Structured sessions (reps arrays from
    _build_quality/_build_long_mp) become one step per rep — duration-framed, with the work reps
    lap-marked; simple easy/long runs become a single distance-framed step. Raises on a session
    with nothing to guide (km≤0).

    §SG4 (0.68.8) — three reps-day readability fixes, all in how a rep becomes a step:
      · the counter that used to live ONLY in the step TITLE ("Work 3/9", small on the watch) is
        folded into the step TEXT too ("Rep 3/9 - 3min at interval"), so it is on-screen with the
        pace gauge and not just the header;
      · a recovery step that is followed by another work rep names what's coming ("... - next 4/9"),
        so the athlete reads the hand-over instead of discovering it at the next beep;
      · the rep's pace target reads `pace_zones` (the plan's own m:ss/km table, passed by the
        caller) rather than re-deriving it from the rep's km/minutes — `_qblock` rounds a rep's km
        to 0.1, so that re-derivation used to read back a lossier pace than the zone actually prices
        (see `_pace_zone_sec`).

    §SG5 (0.68.10) — on the 16 Sep easy run the athlete's guide screen showed the distance countdown
    moving and the gauge tracking pace, while "HR 127" and the pace number both sat frozen the whole
    run. Suunto's guide.json spec explains it: a step's FIRST field is the only one drawn as a gauge,
    so the easy step's second target (`targetHeartRate`) just sat at its static midpoint value; and
    neither target was ever a live reading in the first place — a live number needs its own METRIC
    field type (`heartRate`, `pace`, …), which the step never sent. Now every step carries 4–5
    fields and the class of the rep (not the kind of session) picks the shape, via `_guide_step`'s
    `layout`: an easy-class rep — the simple run's one step, or any rep whose effort isn't "work" —
    leads with the `targetHeartRate` band (so HR gets the gauge) and follows it with live `heartRate`
    and `pace` metrics, because an easy effort is watching HR, not chasing a pace; a work rep keeps
    `targetPace` as the gauge (a work rep is paced by definition) and adds a live `heartRate` metric
    beside it, dropping the static `targetHeartRate` field — the boundary popup still carries the
    HR band on a work step, unchanged.

    §SG7 — the athlete asked, after the 22 Sep 10×3, for the x/xx rep counter on screen DURING the
    reps. §SG4 already put it in the step title and the text, but the Race S was measured on 23 Sep
    with two test guides to draw no `text` field at all, in any array position, while it does draw
    each value field's own small `title` label, up to ~10 characters before a middle-ellipsis eats
    it. So a multi-rep work step now also carries the counter in the countdown field's `title`
    ("3/9 left"), and a recovery step ahead of a work rep carries the hand-over there too
    ("next 4/9"); the title and text stay exactly as §SG4 left them."""
    kind = session.get("kind", "run")
    km = session.get("km") or 0
    if km <= 0:
        raise ValueError("session has no distance")
    steps = []
    reps = session.get("reps")
    finish_hr = False
    if reps:
        n_work = sum(1 for r in reps if r["effort"] == "work")
        wi = 0
        titles = {"warmup": "Warm up", "recovery": "Recover", "cooldown": "Cool down",
                  "easy_base": "Easy base"}
        for i, r in enumerate(reps):
            work = r["effort"] == "work"
            if work:
                wi += 1
            title = f"Work {wi}/{n_work}" if (work and n_work > 1) else titles.get(r["effort"], "Work")
            detail = r.get("detail", "")
            next_work = reps[i + 1]["effort"] == "work" if i + 1 < len(reps) else False
            if work and n_work > 1:
                text = _guide_txt(f"Rep {wi}/{n_work} - {detail}", 40)
            elif r["effort"] == "recovery" and next_work:
                text = _guide_txt(f"{detail} - next {wi + 1}/{n_work}", 40)
            else:
                text = detail
            pace_sec = r.get("pace_sec")
            if pace_sec is None:
                pace_sec = _pace_zone_sec(pace_zones, r["zone"])
            if pace_sec is None:
                pace_sec = _rep_pace_sec(r)
            if work and n_work > 1:
                cd_title = f"{wi}/{n_work} left"
            elif r["effort"] == "recovery" and next_work:
                cd_title = f"next {wi + 1}/{n_work}"
            else:
                cd_title = "left"
            fs = finish_split(session, r, hrz) if (work and pace_sec) else None
            if fs:
                pace_sec = int(round(pace_sec))
            fband = _coros_pace_band(pace_sec) if fs else None
            if fs and fband:
                # the finish by heart rate: the opening minutes no faster than the marathon pace, the
                # rest to a heart-rate cap with the pace left free
                steps.append(_guide_step(
                    f"Max {_pace_label(pace_sec)[:-3]}", f"First {fs[0]} min, no faster than "
                    f"{_pace_label(pace_sec)[:-3]}", minutes=fs[0], pace_sec=pace_sec,
                    pace_band=(pace_sec, fband[1]), hr=_hr_target(r["zone"], hrz), lap=True,
                    layout="work", cd_title="left"))
                steps.append(_guide_step(
                    "By HR", f"HR up to {fs[3]}, pace free", minutes=fs[1], pace_sec=None,
                    hr={"type": "targetHeartRate", "title": "HR", "value": fs[3], "min": fs[2],
                        "max": fs[3]}, hr_cap=fs[3], lap=False, layout="easy", cd_title="left"))
                finish_hr = True
                continue
            steps.append(_guide_step(
                title, text, minutes=r["minutes"], pace_sec=pace_sec, hr=_hr_target(r["zone"], hrz),
                lap=work, layout="work" if work else "easy", cd_title=cd_title))
    else:
        pace_sec = session["minutes"] * 60.0 / km if session.get("minutes") else None
        steps.append(_guide_step("Run", session.get("note", ""), km=km,
                                 pace_sec=pace_sec, hr=_hr_target("easy", hrz)))
    label = {"easy": "Easy run", "long": "Long run", "long_mp": "Long run + MP"}.get(kind) \
        or _guide_txt(kind, 20).title()
    guide = {"type": "sequence",
             "name": _guide_txt(f"{label} {km}km - {session['date']}", 60),
             "shortDescription": _guide_txt(f"{label} {km}km", 23),
             "description": _guide_txt((_finish_note(session) if finish_hr else session.get("note"))
                                       or f"{label}, {km}km", 256) or label,
             "owner": "Sparing Horse", "url": SUUNTO_GUIDE_URL, "usage": "workout",
             "activities": [SUUNTO_ACTIVITY_RUNNING], "localDate": session["date"],
             "externalId": session_guide_external_id(session), "steps": steps}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("guide.json", json.dumps(guide, indent=1))
        z.writestr("icon.png", _icon_png())
    return guide, buf.getvalue()


# ── §SG push (idempotent upload) ─────────────────────────────────────────────
def _suunto_existing_guides(headers):
    """externalId → guide id for the guides already on Suunto's side. Defensive about the list
    payload shape (docs don't pin it): accepts a bare array or the common wrapper keys."""
    r = requests.get(f"{SUUNTO_API_BASE}/v2/guides/items", headers=headers, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"guides list {r.status_code}: {r.text[:200]}")
    d = r.json()
    items = d if isinstance(d, list) else next(
        (d[k] for k in ("items", "payload", "guides", "data") if isinstance(d.get(k), list)), [])
    out = {}
    for it in items:
        if isinstance(it, dict) and it.get("externalId"):
            out[it["externalId"]] = it.get("id") or it.get("guideId")
    return out


def _guide_ext_date(ext):
    """The plan date inside one of OUR guide externalIds ('sh-YYYY-MM-DD-kind'), or None for any id
    we did not write. The cleanup below deletes guides, so this is the safety gate: the athlete's own
    guides — and anything another tool uploaded — must never match."""
    m = re.match(r"^sh-(\d{4}-\d{2}-\d{2})-", ext or "")
    if not m:
        return None
    try:                          # the SHAPE of a date is not a date: '2026-13-99' matches the
        _date(m.group(1))         # pattern and would then be compared as a string against the
    except ValueError:            # horizon. On a path that DELETES, an id we cannot read is an id
        return None               # we leave alone.
    return m.group(1)


def _suunto_delete_guide(headers, gid):
    """Remove one guide from the connected account. True when it is GONE — a 404 counts, because the
    goal is absence, not a particular status code. Never raises: cleanup runs after a push that has
    already succeeded and must not turn a good night into a failed one."""
    try:
        r = requests.delete(f"{SUUNTO_API_BASE}/v2/guides/files/{gid}", headers=headers, timeout=15)
        return r.status_code in (200, 202, 204, 404)
    except requests.RequestException:
        return False


def push_guides(db, days=None, recreate=False):
    """Push the plan's next `days` sessions (today inclusive) to the connected Suunto account as
    Guides. Idempotent via externalId: existing → PUT update, new → POST, so the nightly re-push
    after a re-plan silently keeps the watch current — and a cleanup pass then DELETES our own guides
    the re-plan superseded (a changed kind, a moved run, a day gone past), so the watch shows one
    guide per planned day and nothing behind today. `recreate` REBUILDS the window instead of
    updating it (§SG2 below) — the only way to get a guide back onto a wrist it was deleted from.
    Returns a per-session summary; never raises (the scheduler must survive a flaky Suunto night the
    same way it survives Runalyze)."""
    days = days or SUUNTO_PUSH_DAYS
    if READONLY:
        return {"ok": False, "error": "read-only instance"}
    st = suunto_status()
    if not st["configured"] or not st["connected"]:
        return {"ok": False, "error": "Suunto not connected", "skipped": True}
    tok = suunto_access_token()
    if not tok:
        return {"ok": False, "error": "Suunto token refresh failed — reconnect in Settings"}
    row = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return {"ok": False, "error": "no plan", "skipped": True}
    plan = json.loads(row[0])
    today = datetime.now().date()
    horizon = (today + timedelta(days=days - 1)).isoformat()
    sessions = [s for w in _plan_all_weeks(plan) for s in w.get("sessions", [])
                if today.isoformat() <= s["date"] <= horizon and (s.get("km") or 0) > 0]
    if not sessions:
        return {"ok": True, "pushed": 0, "results": [], "note": "no sessions in window"}
    hrz = None
    try:
        hrz = hr_zones(db)
    except Exception:
        pass                                   # pace guides alone — HR grid is an enhancement
    headers = _suunto_headers(tok)
    try:
        existing = _suunto_existing_guides(headers)
    except Exception as e:
        return {"ok": False, "error": f"could not list existing guides: {e}"}
    # §SG2 — AN UPDATE IS INVISIBLE TO THE WATCH. Suunto's app hands the watch the guides the watch
    # does not already hold, keyed on the guide id — and a PUT keeps that id, changing only the file
    # behind it. So after the athlete deletes guides ON THE WRIST, the ordinary push reports every
    # session sent and only ONE of them appears: the date that just entered the horizon, whose
    # externalId is new to the account and is therefore POSTed under a fresh id. Nothing about our
    # side is wrong, which is exactly why it reads as a lie. `recreate` deletes our guide for each
    # date we are about to push, so every one of them is POSTed anew and the whole week syncs again.
    # A delete that FAILS keeps its gid and takes the PUT path below — a stale guide beats no guide.
    # A delete that SUCCEEDS and is then followed by a failed upload leaves that date bare, which is
    # the one way this mode is worse than the plain push; it self-heals on the next push, because
    # the id is gone from the account and the retry is a create.
    recreated = []
    if recreate:
        for s in sessions:
            gid = existing.get(session_guide_external_id(s))
            if gid and _suunto_delete_guide(headers, gid):
                existing.pop(session_guide_external_id(s), None)
                recreated.append(s["date"])
    up_headers = dict(headers, **{"Content-Type": "application/zip"})
    results, pushed = [], 0
    current_ext, failed_dates = set(), set()   # §SG cleanup inputs — see the pass after this loop
    for s in sessions:
        ext = session_guide_external_id(s)
        try:
            _, blob = session_to_guide(s, hrz, pace_zones=plan.get("pace_zones"))
            gid = existing.get(ext)
            if gid:
                r = requests.put(f"{SUUNTO_API_BASE}/v2/guides/files/{gid}",
                                 data=blob, headers=up_headers, timeout=20)
                action = "updated"
            else:
                r = requests.post(f"{SUUNTO_API_BASE}/v2/guides/files",
                                  data=blob, headers=up_headers, timeout=20)
                action = "created"
            if r.status_code in (200, 201, 204):
                pushed += 1
                current_ext.add(ext)
                results.append({"date": s["date"], "kind": s.get("kind"), "action": action})
            elif r.status_code == 409 and action == "created":
                # already there under this externalId (list was stale) — counts as current
                current_ext.add(ext)
                results.append({"date": s["date"], "kind": s.get("kind"), "action": "exists"})
            else:
                failed_dates.add(s["date"])
                results.append({"date": s["date"], "kind": s.get("kind"),
                                "error": f"{action} {r.status_code}: {r.text[:120]}"})
        except Exception as e:
            failed_dates.add(s["date"])
            results.append({"date": s["date"], "kind": s.get("kind"), "error": str(e)[:200]})
    # §SG — the watch MIRRORS the current plan; it is not an append-only log. Two ways one of our
    # guides goes stale, and until 2026-08-22 neither could be cleared because no DELETE existed:
    #  · a KIND FLIP on a date already pushed. The externalId carries the kind (`sh-{date}-{kind}`)
    #    and kind is NOT stable across regenerations — an easy-only check-in demotes a tempo to easy
    #    (`_apply_adjustment`), and the ACWR ceiling relabels a clipped long run as easy
    #    (`_mark_load_integrity`). The new id misses the lookup, POSTs a second guide, and the
    #    superseded one stays on the wrist. Every regen with a flip could stack another.
    #  · a date that has gone PAST, or one still inside the window that no longer carries a session
    #    at all (the re-plan moved the run, or eased the day to rest).
    # Both reduce to one rule: OUR guide, dated at or before this push's horizon, that is not what we
    # just pushed, goes. Two guards on top — a date whose push FAILED keeps its old guide (a stale
    # guide beats no guide), and `_guide_ext_date` returning None means the id is not ours to delete.
    # Best-effort: a delete that fails is reported, never raised, so a flaky Suunto night still ends
    # with the sessions pushed.
    removed, rm_failed = [], []
    for ext, gid in existing.items():
        d = _guide_ext_date(ext)
        if not gid or not d or d > horizon or ext in current_ext or d in failed_dates:
            continue
        (removed if _suunto_delete_guide(headers, gid) else rm_failed).append(ext)
    errs = [r for r in results if r.get("error")]
    return {"ok": not errs, "pushed": pushed, "results": results,
            "removed": removed, **({"recreated": recreated} if recreate else {}),
            **({"remove_failed": rm_failed} if rm_failed else {}),
            **({"error": f"{len(errs)} of {len(results)} failed"} if errs else {})}


# ── COROS MCP — training-plan push (§CG) ─────────────────────────────────────
# The athlete's second watch is a COROS, and COROS exposes an official MCP server (no partner
# program needed). Where §SG uploads one Guide FILE per session, COROS works on a whole training
# PLAN: one app-owned plan ("Sparing Horse") whose days the nightly push keeps mirroring the road.
# Day-granular replace semantics (a submitted dayNo replaces that day's whole course list, a rest
# entry clears it, a completed day is skipped by the server) make the mirror a per-date DIFF: each
# pushed day's payload hash lives in meta, and only changed days are ever sent. Same three layers
# as §SG: OAuth (dynamic client registration + PKCE + a CLI device-login the athlete signs into
# from any browser; tokens under an internal secrets key, never in the UI spec), a PURE course
# converter (session_to_coros_course, det-locked), and push_coros (never raises). Protocol facts
# from the live tool catalog + a proven login/create flow (2026-10-21); the catalog pins NO output
# schema, so every reply is parsed defensively and an unparseable one decides as little as possible.
COROS_DEFAULT_ISSUER = "https://mcp.coros.com"      # global gateway; discovery finds the region
COROS_TOKENS_KEY = "coros_mcp_tokens"    # internal secrets-store row (JSON); not in SECRET_SPEC
COROS_PENDING_KEY = "coros_mcp_pending"  # the in-flight device login, same posture
COROS_PLAN_META = "coros:plan"           # meta row: current/next plan entries + per-date hashes
COROS_PLAN_NAME = "Sparing Horse"
COROS_PLAN_OVERVIEW = ("The Sparing Horse plan, mirrored to COROS: each planned session arrives on "
                       "the calendar as a structured workout and the watch follows along.")
COROS_PLAN_RATIONALE = "Phase lengths follow the current plan's base/build/peak/taper blocks."
COROS_SCOPES = "openid offline_access mcp.tools"
# The device login never lands a browser on us: the authorization redirect is READ off the 302
# Location header, so the registered redirect URI is a protocol placeholder, not a served route.
COROS_REDIRECT_URI = os.environ.get("SH_COROS_REDIRECT_URI") or "http://127.0.0.1:43123/callback"
COROS_MIN_WEEKS, COROS_MAX_WEEKS = 4, 16        # plan length limits from the tool catalog
COROS_MAX_REPEATS = 20                          # interval-group repeats limit
COROS_CHUNK_DAYS = 7                            # updateTrainingPlan calls carry ≤ 7 whole days
COROS_PACE_RANGE = (120, 1499)                  # absolute pace intensity, integer sec/km
COROS_HR_RANGE = (30, 240)                      # absolute HR intensity, bpm


def _coros_issuer():
    return (os.environ.get("SH_COROS_ISSUER") or COROS_DEFAULT_ISSUER).rstrip("/")


def _coros_discover_issuer(issuer):
    """The regional issuer behind the global gateway (accounts live on mcpeu/mcpus/mcpcn), read
    from the OIDC discovery document at login time and stored with the tokens. Any non-default
    issuer is used as given; a failed discovery keeps the one asked for."""
    if issuer != COROS_DEFAULT_ISSUER:
        return issuer
    try:
        r = requests.get(f"{issuer}/.well-known/openid-configuration",
                         headers={"Accept": "application/json", "User-Agent": USER_AGENT}, timeout=8)
        found = r.json().get("issuer") if r.status_code == 200 else None
        if isinstance(found, str) and found.startswith("https://"):
            return found.rstrip("/")
    except Exception as e:
        print(f"[coros] gateway discovery failed, using {issuer}: {e}")
    return issuer


def _coros_state(key):
    """One internal COROS row (tokens / pending login) from the secrets store, or None."""
    raw = _stored_secret(key)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _save_coros_state(key, payload):
    """Persist (or clear, when None) one internal COROS row. Same posture as the Suunto token row:
    internal key, encrypted, refused in READONLY."""
    if READONLY:
        return False
    try:
        conn = _secrets_conn()
        if payload:
            conn.execute("INSERT INTO secret(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, _enc(json.dumps(payload))))
        else:
            conn.execute("DELETE FROM secret WHERE key=?", (key,))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"[coros] state store write failed: {e}")
        return False


def _coros_tokens():
    return _coros_state(COROS_TOKENS_KEY)


def _coros_register_client(issuer):
    """Dynamic client registration: a fresh PUBLIC client per login (no secret — PKCE and the
    poll token carry the flow), so there are no app credentials to configure at all."""
    r = requests.post(f"{issuer}/connect/register", headers={"Accept": "application/json",
                      "User-Agent": USER_AGENT}, timeout=15,
                      json={"client_name": COROS_PLAN_NAME, "redirect_uris": [COROS_REDIRECT_URI],
                            "grant_types": ["authorization_code", "refresh_token"],
                            "response_types": ["code"], "scope": COROS_SCOPES,
                            "token_endpoint_auth_method": "none"})
    if r.status_code not in (200, 201):
        raise RuntimeError(f"client registration {r.status_code}: {r.text[:200]}")
    cid = r.json().get("client_id")
    if not cid:
        raise RuntimeError("client registration returned no client_id")
    return cid


def _coros_authorize_url(issuer, client_id, challenge, state):
    from urllib.parse import urlencode
    q = urlencode({"response_type": "code", "client_id": client_id,
                   "redirect_uri": COROS_REDIRECT_URI, "scope": COROS_SCOPES,
                   "code_challenge": challenge, "code_challenge_method": "S256",
                   "resource": f"{issuer}/mcp", "state": state})
    return f"{issuer}/oauth2/authorize?{q}"


def _coros_start_login():
    """Begin the device login: discover the regional issuer, register a client, open the CLI login
    session. Returns the pending-session dict to store; its login_url is what the Settings box
    links out to (the athlete signs in on COROS's page, from any browser)."""
    issuer = _coros_discover_issuer(_coros_issuer())
    client_id = _coros_register_client(issuer)
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    state = secrets.token_urlsafe(24)
    r = requests.post(f"{issuer}/api/v1/cli/login-sessions", json={"clientId": client_id},
                      headers={"Accept": "application/json", "User-Agent": USER_AGENT}, timeout=15)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"login session {r.status_code}: {r.text[:200]}")
    d = r.json()
    for k in ("sessionId", "pollToken", "loginUrl"):
        if not d.get(k):
            raise RuntimeError(f"login session returned no {k}")
    return {"issuer": issuer, "client_id": client_id, "verifier": verifier, "state": state,
            "authorize_url": _coros_authorize_url(issuer, client_id, challenge, state),
            "session_id": str(d["sessionId"]), "poll_token": str(d["pollToken"]),
            "login_url": str(d["loginUrl"])}


def _coros_token_request(issuer, form):
    """One POST to the token endpoint (code exchange or refresh). Raises with the provider's text."""
    r = requests.post(f"{issuer}/oauth2/token", data=form,
                      headers={"Accept": "application/json", "User-Agent": USER_AGENT}, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"token endpoint {r.status_code}: {r.text[:200]}")
    d = r.json()
    return {"access_token": d["access_token"],
            "refresh_token": d.get("refresh_token"),     # may be absent → the caller keeps the old
            "expires_at": time.time() + float(d.get("expires_in", 3600))}


def _coros_poll_login_once(pend):
    """ONE claim against the pending CLI session (the status route polls per request, never in a
    loop). None → still waiting for the athlete. Authorized → the login ticket rides the authorize
    URL once (its 302 is read, not followed — no browser ever lands on our redirect URI) and the
    code is exchanged for the token pair, which is returned. Terminal states raise."""
    from urllib.parse import parse_qs
    issuer = pend["issuer"]
    r = requests.post(f"{issuer}/api/v1/cli/login-sessions/{pend['session_id']}/claim",
                      headers={"X-Poll-Token": pend["poll_token"], "Accept": "application/json",
                               "User-Agent": USER_AGENT}, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"login poll {r.status_code}: {r.text[:200]}")
    d = r.json()
    st = str(d.get("status", "")).lower()
    if st == "pending":
        return None
    if st != "authorized" or not d.get("loginTicket"):
        raise RuntimeError(f"login session {st or 'failed'} — start again")
    url = pend["authorize_url"] + "&login_ticket=" + quote(str(d["loginTicket"]), safe="")
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15, allow_redirects=False)
    qs = parse_qs(urlparse(r.headers.get("Location", "")).query)
    code, st2 = qs.get("code", [""])[0], qs.get("state", [""])[0]
    if r.status_code not in (302, 303) or not code:
        raise RuntimeError("authorization did not return a code")
    if st2 != pend["state"]:
        raise RuntimeError("state mismatch during authorization")
    tok = _coros_token_request(issuer, {"grant_type": "authorization_code",
                                        "client_id": pend["client_id"], "code": code,
                                        "redirect_uri": COROS_REDIRECT_URI,
                                        "code_verifier": pend["verifier"]})
    tok["client_id"], tok["issuer"] = pend["client_id"], issuer
    return tok


def coros_access_token():
    """A currently-valid access token, refreshing through the stored refresh_token when within
    2 minutes of expiry and SAVING on every refresh (COROS may rotate the refresh token). A failed
    refresh CLEARS the pair — the Settings box then reports 'not connected' (reconnect)."""
    tok = _coros_tokens()
    if not tok:
        return None
    if time.time() < tok.get("expires_at", 0) - 120:
        return tok["access_token"]
    try:
        new = _coros_token_request(tok["issuer"], {"grant_type": "refresh_token",
                                                   "client_id": tok["client_id"],
                                                   "refresh_token": tok["refresh_token"]})
        if not new.get("refresh_token"):
            new["refresh_token"] = tok["refresh_token"]
        new["client_id"], new["issuer"] = tok["client_id"], tok["issuer"]
        _save_coros_state(COROS_TOKENS_KEY, new)
        return new["access_token"]
    except Exception as e:
        print(f"[coros] token refresh failed: {e}")
        _save_coros_state(COROS_TOKENS_KEY, None)
        return None


def _coros_mcp_post(url, access_token, body):
    """One JSON-RPC POST to the MCP endpoint. The gateway answers JSON or SSE (text/event-stream —
    then the payload is the LAST data event). Stateless: no session header, each call re-initializes."""
    r = requests.post(url, json=body, timeout=30, headers={
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json, text/event-stream", "User-Agent": USER_AGENT})
    if r.status_code != 200:
        raise RuntimeError(f"mcp {body.get('method')} {r.status_code}: {r.text[:200]}")
    if "text/event-stream" in r.headers.get("Content-Type", ""):
        last = None
        for chunk in r.text.split("\n\n"):
            data = "\n".join(l[5:].lstrip() for l in chunk.splitlines() if l.startswith("data:"))
            if data.strip():
                last = data
        if last is None:
            raise RuntimeError("mcp answered an empty event stream")
        return json.loads(last)
    return r.json()


def _coros_call(tool, arguments):
    """One MCP tool call (initialize, then tools/call). Returns the result dict; raises with the
    tool's own text on isError. Every MCP round-trip in the app goes through here, so a test that
    fakes this one function severs all network."""
    tok = _coros_tokens()
    if not tok:
        raise RuntimeError("COROS not connected")
    access = coros_access_token()
    if not access:
        raise RuntimeError("COROS token refresh failed — reconnect in Settings")
    url = f"{tok['issuer']}/mcp"
    init = _coros_mcp_post(url, access,
                           {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": COROS_PLAN_NAME, "version": "1.0.0"}}})
    if init.get("error"):
        raise RuntimeError(f"mcp initialize: {init['error']}")
    resp = _coros_mcp_post(url, access,
                           {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": tool, "arguments": arguments}})
    if resp.get("error"):
        raise RuntimeError(f"mcp {tool}: {resp['error']}")
    result = resp.get("result") or {}
    if result.get("isError"):
        text = " ".join(str(c.get("text", "")) for c in result.get("content", [])
                        if isinstance(c, dict))
        raise RuntimeError(f"{tool} refused: {text.strip()[:300]}")
    return result


# ── §CG course converter (pure) ──────────────────────────────────────────────
# Course facts from the live catalog (2026-10-21): sportType 1=running 4=rest; sectionType
# 1=warmup 2=training 3=recovery 4=cooldown; running targets 1=distance(m) 2=time(s); intensity is
# per-section absolute (1=HR bpm 30-240, 2=pace sec/km 120-1499) with BOTH endpoints, and a
# section with no intensity carries NO intensity fields at all (never 0). Interval groups are
# {"intervalGroup": true, "repeats": 1-20, "sets": [...]} with only 2/3 sections inside and no
# target or intensity fields on the container. Names/descriptions are shown to the athlete
# verbatim: plain coaching language, no field names.
_COROS_SECTION_TYPE = {"warmup": 1, "work": 2, "recovery": 3, "cooldown": 4, "easy_base": 2}
_COROS_PHASE_TYPE = {"rebase": 1, "recovery": 1, "base": 2, "build": 3, "peak": 4,
                     "taper": 5, "race": 5}


def _coros_pace_band(sec_per_km, band=0.05):
    """(fast, slow) integer sec/km for the same ±band SPEED window `_pace_target` uses, or None
    when there is no pace or the band falls outside COROS's 120–1499 absolute range (the section
    then carries no intensity at all — 0 is invalid, and a clamped lie is worse than none)."""
    if not sec_per_km:
        return None
    v = 1000.0 / sec_per_km
    fast, slow = round(1000.0 / (v * (1 + band))), round(1000.0 / (v * (1 - band)))
    lo, hi = COROS_PACE_RANGE
    if not (lo <= fast <= hi and lo <= slow <= hi):
        return None
    return (int(fast), int(slow))


def _coros_hr_band(zone, hrz):
    """(min, max) bpm for a plan zone off the app's own grid (`_hr_target`), or None without a
    grid / an unmapped zone / a band outside COROS's 30–240 (same no-intensity rule as pace)."""
    t = _hr_target(zone, hrz)
    if not t:
        return None
    lo, hi = COROS_HR_RANGE
    if not (lo <= t["min"] <= hi and lo <= t["max"] <= hi):
        return None
    return (t["min"], t["max"])


def _coros_section(section_type, minutes=None, km=None, hr=None, pace=None):
    """One plain section: a distance target (m) when framed in km, else a time target (s); at most
    one intensity, absolute HR (1) or pace (2), both endpoints."""
    s = {"sectionType": section_type}
    if km is not None:
        s["targetType"], s["targetValue"] = 1, int(round(km * 1000))
    else:
        s["targetType"], s["targetValue"] = 2, int(round((minutes or 0) * 60))
    if hr:
        s["intensityType"] = 1
        s["intensityValueStart"], s["intensityValueEnd"] = hr
    elif pace:
        s["intensityType"] = 2
        s["intensityValueStart"], s["intensityValueEnd"] = pace
    return s


def _coros_group_intervals(plain):
    """Fold runs of consecutive IDENTICAL (work, recovery) pairs into one interval group each
    (repeats ≤ 20 — a longer run splits into groups of 20). 'Identical' needs at least two pairs;
    a lone pair stays two plain sections, and a final work rep with no recovery after it stays a
    plain section after the group. The container carries no target or intensity fields — those
    live on the two member sections."""
    out, i, n = [], 0, len(plain)
    while i < n:
        effort, sec = plain[i]
        run = 0
        if effort == "work" and i + 1 < n and plain[i + 1][0] == "recovery":
            rec = plain[i + 1][1]
            while (i + 2 * run + 1 < n and plain[i + 2 * run][0] == "work"
                   and plain[i + 2 * run + 1][0] == "recovery"
                   and plain[i + 2 * run][1] == sec and plain[i + 2 * run + 1][1] == rec):
                run += 1
        if run >= 2:
            left = run
            while left:
                take = min(left, COROS_MAX_REPEATS)
                out.append({"intervalGroup": True, "repeats": take, "sets": [sec, rec]})
                left -= take
            i += 2 * run
        else:
            out.append(sec)
            i += 1
    return out


def _coros_rest_course():
    """The rest-day course — also how a day is CLEARED on update (a rest entry replaces the day's
    whole course list). Name and description are required even here."""
    return {"courseName": "Rest", "courseDescription": "Rest day", "sportType": 4, "sections": []}


def session_to_coros_course(session, hrz=None, pace_zones=None):
    """PURE: one plan session dict → one COROS course dict (valid for createScheduledWorkout's
    course schema and the plan courseList entries). Mirrors session_to_guide's decisions: reps →
    one time-framed section per rep (effort → sectionType), a simple run → one distance-framed
    training section. Work reps are paced (the ±5% speed band, absolute sec/km); every other rep
    takes the HR band off the app's grid, or a pace band when there is no grid. Raises on km≤0."""
    kind = session.get("kind", "run")
    km = session.get("km") or 0
    if km <= 0:
        raise ValueError("session has no distance")
    reps = session.get("reps")
    phrases = []                          # the description's "targets in words", in first-seen order

    def note_band(kind_, zone, lo, hi):
        if kind_ == "hr":
            p = (f"easy parts follow a heart-rate band of {lo}-{hi} bpm" if zone == "easy"
                 else f"the {zone} parts follow a heart-rate band of {lo}-{hi} bpm")
        else:
            p = f"the {zone} block follows pace, {_pace_label(lo)[:-3]}-{_pace_label(hi)}"
        if p not in phrases:
            phrases.append(p)

    finish_hr = False
    if reps:
        plain = []
        for r in reps:
            pace_sec = r.get("pace_sec")
            if pace_sec is None:
                pace_sec = _pace_zone_sec(pace_zones, r["zone"])
            if pace_sec is None:
                pace_sec = _rep_pace_sec(r)
            if r["effort"] == "work":
                band = _coros_pace_band(pace_sec)
                fs = finish_split(session, r, hrz) if pace_sec else None
                pi = int(round(pace_sec)) if fs else None
                fband = _coros_pace_band(pi) if fs else None
                lo_hr, hi_hr = COROS_HR_RANGE
                if fs and fband and lo_hr <= fs[2] <= hi_hr and lo_hr <= fs[3] <= hi_hr:
                    # the finish runs by heart rate: the opening minutes held to the marathon pace
                    # (no faster than it), the rest to a heart-rate band with no pace at all
                    finish_hr = True
                    plain.append(("work", _coros_section(2, minutes=fs[0], pace=(pi, fband[1]))))
                    plain.append(("work", _coros_section(2, minutes=fs[1], hr=(fs[2], fs[3]))))
                    p = (f"the finish opens for {fs[0]:g} minutes no faster than "
                         f"{_pace_label(pi)}, then follows heart rate up to {fs[3]} bpm")
                    if p not in phrases:
                        phrases.append(p)
                    continue
                if band:
                    note_band("pace", r["zone"], band[0], band[1])
                sec = _coros_section(2, minutes=r["minutes"], pace=band)
            else:
                band = _coros_hr_band(r["zone"], hrz)
                if band:
                    note_band("hr", r["zone"], band[0], band[1])
                    sec = _coros_section(_COROS_SECTION_TYPE.get(r["effort"], 2),
                                         minutes=r["minutes"], hr=band)
                else:
                    pband = _coros_pace_band(pace_sec)
                    if pband:
                        note_band("pace", r["zone"], pband[0], pband[1])
                    sec = _coros_section(_COROS_SECTION_TYPE.get(r["effort"], 2),
                                         minutes=r["minutes"], pace=pband)
            plain.append((r["effort"], sec))
        sections = _coros_group_intervals(plain)
    else:
        pace_sec = session["minutes"] * 60.0 / km if session.get("minutes") else None
        # Race day has no reps and is no easy run: an easy HR band would alarm for the whole race,
        # so it follows the pace the plan prices it at (its minutes over its km).
        band = None if kind == "race" else _coros_hr_band("easy", hrz)
        if kind == "race" and pace_sec:
            pband = _coros_pace_band(pace_sec)
            if pband:
                note_band("pace", "race", pband[0], pband[1])
            sections = [_coros_section(2, km=km, pace=pband)]
        elif band:
            note_band("hr", "easy", band[0], band[1])
            sections = [_coros_section(2, km=km, hr=band)]
        else:
            pband = _coros_pace_band(pace_sec)
            if pband:
                note_band("pace", session.get("zone") or kind, pband[0], pband[1])
            sections = [_coros_section(2, km=km, pace=pband)]
    label = {"easy": "Easy run", "long": "Long run", "long_mp": "Long run + MP"}.get(kind) \
        or _guide_txt(kind, 20).title()
    note = ((_finish_note(session) if finish_hr else session.get("note")) or "").strip().rstrip(".")
    desc = (note[:1].upper() + note[1:]) if note else f"{label}, {km:g} km"
    if phrases:
        tail = "; ".join(phrases)
        desc += ". " + tail[:1].upper() + tail[1:]
    return {"courseName": f"{label} {km:g} km"[:100], "courseDescription": desc[:800],
            "sportType": 1, "sections": sections}


# ── §CG plan machinery (pure) ────────────────────────────────────────────────
def _coros_plan_end(start, total_weeks):
    """The plan's last day: the Sunday of week total_weeks (natural Mon–Sun weeks; a mid-week
    start makes the first week partial but still week 1)."""
    return start - timedelta(days=start.weekday()) + timedelta(days=7 * total_weeks - 1)


def _coros_rollover_start(plan_end):
    """The Monday after a plan's last Sunday — where the follow-on plan begins at the 16-week
    ceiling. COROS only accepts a start within [today, today+14], so the caller creates the
    follow-on only once today is inside that window."""
    return plan_end + timedelta(days=1)


def _coros_total_weeks(plan, start, min_weeks=COROS_MIN_WEEKS):
    """The COROS length for a plan starting `start`: Mon–Sun weeks from start's Monday-week to the
    last session's week, clamped to 4–16 (never below `min_weeks` — an extension must not shrink),
    then shortened while the FINAL week holds no workout (COROS rejects that plan). None when no
    allowed length ends on a week with a workout — the caller skips with that reason."""
    weeks = _plan_all_weeks(plan)
    last = max((s["date"] for w in weeks for s in w.get("sessions", []) if (s.get("km") or 0) > 0),
               default=None)
    if not last:
        return None
    m0 = start - timedelta(days=start.weekday())
    n = (_date(last) - m0).days // 7 + 1
    total = max(min_weeks, min(COROS_MAX_WEEKS, n))
    have = {w["start"] for w in weeks
            if any((s.get("km") or 0) > 0 for s in w.get("sessions", []))}
    while total > min_weeks and (m0 + timedelta(days=7 * (total - 1))).isoformat() not in have:
        total -= 1
    if (m0 + timedelta(days=7 * (total - 1))).isoformat() not in have:
        return None
    return total


def _coros_periodization(plan, start, total_weeks):
    """phaseInfo.periodization: one entry per run of consecutive Mon–Sun weeks of the same SH
    phase kind (kind → phaseType 1–5; unknown kinds read as base). The first entry starts on the
    plan start date (a partial first week counts), later entries on Mondays, every entry ends on
    the Sunday of its last week, and the durations sum to total_weeks."""
    key2kind = {ph.get("key"): ph.get("kind") for ph in plan.get("phases", [])}
    kinds = {}
    for w in _plan_all_weeks(plan):
        kinds[w["start"]] = key2kind.get(w.get("pk")) or w.get("pk") or "base"
    m0 = start - timedelta(days=start.weekday())
    seq = [kinds.get((m0 + timedelta(days=7 * i)).isoformat(), "base") for i in range(total_weeks)]
    runs = []
    for kind in seq:
        if runs and runs[-1][0] == kind:
            runs[-1][1] += 1
        else:
            runs.append([kind, 1])
    out, wk = [], 0
    for kind, count in runs:
        s = start if not out else m0 + timedelta(days=7 * wk)
        last_sun = m0 + timedelta(days=7 * (wk + count) - 1)
        out.append({"phaseType": _COROS_PHASE_TYPE.get(kind, 2),
                    "startDate": int(s.strftime("%Y%m%d")),
                    "endDate": int(last_sun.strftime("%Y%m%d")),
                    "durationWeeks": count})
        wk += count
    return out


def _coros_plan_days(plan, first, last, hrz=None, pace_zones=None):
    """One entry per date in [first, last] (dates): the day's sessions as courses, in plan order,
    or one rest course when nothing is planned. Pure — the push diff and the create payload both
    read their day list from here."""
    by_date = {}
    for w in _plan_all_weeks(plan):
        for s in w.get("sessions", []):
            if (s.get("km") or 0) > 0:
                by_date.setdefault(s["date"], []).append(s)
    out, d = [], first
    while d <= last:
        courses = [session_to_coros_course(s, hrz, pace_zones)
                   for s in by_date.get(d.isoformat(), [])]
        out.append({"date": d.isoformat(), "courses": courses or [_coros_rest_course()]})
        d += timedelta(days=1)
    return out


def _coros_day_hash(courses):
    """The diff key for one day's payload — stable key order so a rebuilt-but-equal day is not resent."""
    return hashlib.sha256(json.dumps(courses, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _coros_chunk_days(days):
    """Split the changed-day list (date-sorted) for updateTrainingPlan: whole days only, each call
    covering a window of at most COROS_CHUNK_DAYS calendar days. A day is never split."""
    chunks, cur, start = [], [], None
    for d in days:
        if cur and (_date(d["date"]) - start).days >= COROS_CHUNK_DAYS:
            chunks.append(cur)
            cur = []
        if not cur:
            start = _date(d["date"])
        cur.append(d)
    if cur:
        chunks.append(cur)
    return chunks


# ── §CG reply parsing (the catalog pins no output schema — best-effort, defensive) ──
def _coros_result_texts(result):
    return [c["text"] for c in (result or {}).get("content", [])
            if isinstance(c, dict) and isinstance(c.get("text"), str)]


def _coros_decode_text(text):
    """COROS wraps payloads as JSON-encoded strings (sometimes doubly); peel until a dict/list or
    plain text remains."""
    obj = text
    for _ in range(3):
        if not isinstance(obj, str):
            break
        try:
            obj = json.loads(obj)
        except Exception:
            break
    return obj


def _coros_library_records(result):
    """The plan-library rows found in a queryTrainingPlanLibrary reply, as dicts — anything that
    carries a plan id, wherever it nests. An unparseable reply yields [], and the CALLER treats
    that as 'decided nothing' (never as 'the plan is gone')."""
    out = []

    def walk(o):
        if isinstance(o, dict):
            if {str(k).lower() for k in o} & {"planid", "plan_id"}:
                out.append(o)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for t in _coros_result_texts(result):
        obj = _coros_decode_text(t)
        walk(obj if not isinstance(obj, str) else _coros_library_text_rows(obj))
    return out


def _coros_library_text_rows(text):
    """The library as COROS actually answers it (read live 21 Oct 2026): plain text, one numbered
    row per plan — "1. Sparing Horse [In progress] [mcp]" and then "Plan ID: …", "Record role:
    execution", "Editable via MCP: yes", "Dates: 2026-10-21 to 2027-02-07", "Weeks: 16" lines.
    Parsed into the same keys a JSON row would carry, so one lookup serves both shapes."""
    rows, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"^\d+\.\s+(.*?)((?:\s*\[[^\]]*\])*)$", line)
        if m:
            tags = re.findall(r"\[([^\]]*)\]", m.group(2) or "")
            cur = {"planName": m.group(1).strip(), "status": tags[0].lower() if tags else None}
            rows.append(cur)
            continue
        if cur is None or ":" not in line:
            continue
        key, val = (x.strip() for x in line.split(":", 1))
        key = key.lower()
        if key == "plan id":
            cur["planId"] = val
        elif key == "record role":
            cur["recordRole"] = val
        elif key.startswith("editable"):
            cur["editable"] = val.lower() in ("yes", "true", "1")
        elif key == "weeks":
            cur["totalWeeks"] = val
        elif key == "dates":
            d = re.match(r"^(\d{4}-\d{2}-\d{2})", val)
            if d:
                cur["startDate"] = d.group(1)
    return [r for r in rows if r.get("planId")]


def _coros_rec(rec, *names):
    low = {str(k).lower(): v for k, v in rec.items()}
    for n in names:
        if n in low:
            return low[n]
    return None


def _coros_find_library_plan(result, plan_id=None, name=None, require_editable=True):
    """The in-progress EXECUTION row for a plan id (or by name) among the library records, or
    None. Updates require an editable row; the relaxed lookup detects a locked plan before a
    create. A library/completed copy is read-only by rule."""
    for rec in _coros_library_records(result):
        rid = _coros_rec(rec, "planid", "plan_id", "id")
        if rid is None or (plan_id is not None and str(rid) != str(plan_id)):
            continue
        if name is not None and str(_coros_rec(rec, "planname", "plan_name", "name") or "") != name:
            continue
        role = str(_coros_rec(rec, "recordrole", "record_role") or "").lower()
        if role and role != "execution":
            continue
        editable = _coros_rec(rec, "editable")
        editable = editable is None or str(editable).lower() in ("true", "1", "yes")
        if require_editable and not editable:
            continue
        status = _coros_rec(rec, "status", "executestatus", "execute_status")
        if status is not None and str(status).lower() not in ("1", "in progress", "in_progress"):
            continue
        return {"plan_id": str(rid), "start": _coros_rec(rec, "startdate", "start_date",
                                                         "planstartdate"),
                "weeks": _coros_rec(rec, "totalweeks", "total_weeks", "weeks"),
                "editable": editable}
    return None


def _coros_library_empty(result):
    """The reply that decides "nothing is running", not an unparseable reply that decides nothing."""
    for text in _coros_result_texts(result):
        obj = _coros_decode_text(text)
        if isinstance(obj, str) and (re.search(r"no in-progress training plans found", obj, re.I)
                                     or re.search(r"plans on this page:\s*0\b", obj, re.I)):
            return True
    return False


def _coros_lock_reason(plan_id):
    """COROS's explanation for a locked execution plan, if the details reply supplies one."""
    try:
        result = _coros_call("queryTrainingPlanDetails", {"planId": str(plan_id)})
        for text in _coros_result_texts(result):
            obj = _coros_decode_text(text)
            if isinstance(obj, str):
                match = re.search(r"^\s*Reason:\s*(.+)$", obj, re.I | re.M)
                if match:
                    return match.group(1).strip()
    except Exception:
        pass
    return ""


def _coros_locked_message(reason):
    return ("COROS no longer lets the app change the Sparing Horse plan"
            + (f" ({reason})" if reason else "")
            + ". Quit that plan in the COROS app; the next push creates a fresh one.")


def _coros_day_ref(v, start):
    """One day reference from an update reply — a dayNo (int, relative to plan start) or a date
    (yyyyMMdd or ISO) — as ISO, or None."""
    s = str(v).strip()
    if re.match(r"^\d{1,3}$", s):
        return (start + timedelta(days=int(s))).isoformat()
    if re.match(r"^\d{8}$", s):
        s = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    return None


def _coros_update_skipped(result, start):
    """The dates the server SKIPPED on update (a completed workout keeps the whole day; each is
    reported once in skippedExecutedDays). [] when the reply names none — or says nothing
    parseable, in which case the sent days count as applied."""
    skipped = set()

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if str(k).lower() == "skippedexecuteddays" and isinstance(v, list):
                    for d in (_coros_day_ref(x, start) for x in v):
                        if d:
                            skipped.add(d)
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for t in _coros_result_texts(result):
        walk(_coros_decode_text(t))
    return skipped


# ── §CG push (one COROS plan mirrors the road; per-date diff) ────────────────
def _coros_plan_state(db):
    try:
        return json.loads(get_meta(db, COROS_PLAN_META) or "{}")
    except Exception:
        return {}


def _coros_save_plan_state(db, state):
    set_meta(db, COROS_PLAN_META, json.dumps(state))
    db.commit()


def _coros_parse_start(v):
    s = str(v or "").strip()
    if re.match(r"^\d{8}$", s):
        s = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    try:
        return _date(s)
    except Exception:
        return None


def _coros_create_or_adopt(plan, start, hrz, pace_zones, exclude_id=None):
    """The create path's two halves. First ADOPT an in-progress editable execution plan already
    named 'Sparing Horse' (a reconnect after disconnect must not stack a second overlapping plan —
    COROS allows the overlap and never flags it); adoption needs the row's start + length to parse,
    else it falls through. Then createTrainingPlan for [start, start + fitted weeks), with the
    full periodization table and every workout day in one courseList (omitted days are rest by
    rule), and the execution planId read back through the library. Returns the stored entry,
    {"blocked": reason} when a locked in-progress plan forbids creation, or {"skip": reason}
    when no valid length exists."""
    lib = _coros_call("queryTrainingPlanLibrary", {"planType": "mcp"})
    rec = _coros_find_library_plan(lib, name=COROS_PLAN_NAME)
    if rec and rec["plan_id"] != str(exclude_id):
        rstart = _coros_parse_start(rec.get("start"))
        try:
            rweeks = int(rec.get("weeks"))
        except (TypeError, ValueError):
            rweeks = None
        if rstart and rweeks and COROS_MIN_WEEKS <= rweeks <= COROS_MAX_WEEKS:
            return {"plan_id": rec["plan_id"], "start": rstart.isoformat(), "weeks": rweeks,
                    "hashes": {}, "skipped": []}
    locked = _coros_find_library_plan(lib, name=COROS_PLAN_NAME, require_editable=False)
    if locked and not locked["editable"] and locked["plan_id"] != str(exclude_id):
        return {"blocked": _coros_locked_message(_coros_lock_reason(locked["plan_id"]))}
    total = _coros_total_weeks(plan, start)
    if total is None:
        return {"skip": "the road left is too short for COROS's 4-week minimum with a workout in "
                        "its final week"}
    end = _coros_plan_end(start, total)
    days = _coros_plan_days(plan, start, end, hrz, pace_zones)
    courses = [{"dayNo": (_date(d["date"]) - start).days, **c}
               for d in days for c in d["courses"] if c["sportType"] != 4]
    _coros_call("createTrainingPlan",
                {"planInfo": {"planName": COROS_PLAN_NAME, "planOverview": COROS_PLAN_OVERVIEW,
                              "planStartDate": int(start.strftime("%Y%m%d")), "totalWeeks": total},
                 "phaseInfo": {"planRationale": COROS_PLAN_RATIONALE,
                               "periodization": _coros_periodization(plan, start, total)},
                 "courseList": courses})
    lib = _coros_call("queryTrainingPlanLibrary", {"planType": "mcp"})
    rec = _coros_find_library_plan(lib, name=COROS_PLAN_NAME)
    if not rec:
        raise RuntimeError("the plan was created but its execution id could not be read back")
    return {"plan_id": rec["plan_id"], "start": start.isoformat(), "weeks": total,
            "hashes": {d["date"]: _coros_day_hash(d["courses"]) for d in days}, "skipped": [],
            "sent_days": sum(1 for d in days if any(c["sportType"] != 4 for c in d["courses"]))}


def _coros_push_days(entry, plan, today, hrz, pace_zones, horizon=None):
    """Diff one plan entry's window [max(today, start) .. plan end] against the stored per-date
    hashes: only days whose payload changed are sent, in whole-day chunks. A day the server
    reports skipped (a completed workout) is recorded in entry['skipped'] and never retried — the
    server would keep skipping it, and the old courses on the day are the truth. Mutates the
    entry; returns (results, errors)."""
    start = _date(entry["start"])
    end = _coros_plan_end(start, entry["weeks"])
    first = max(today, start)
    last = min(end, horizon) if horizon else end
    results, errors = [], []
    if first > last:
        return results, errors
    changed = []
    for d in _coros_plan_days(plan, first, last, hrz, pace_zones):
        if d["date"] in entry["skipped"]:
            continue
        h = _coros_day_hash(d["courses"])
        if entry["hashes"].get(d["date"]) == h:
            continue
        changed.append({"date": d["date"], "hash": h, "courses": d["courses"],
                        "dayNo": (_date(d["date"]) - start).days})
    for chunk in _coros_chunk_days(changed):
        course_list = [{"dayNo": c["dayNo"], **course} for c in chunk for course in c["courses"]]
        try:
            res = _coros_call("updateTrainingPlan",
                              {"planInfo": {"planId": str(entry["plan_id"])},
                               "courseList": course_list})
        except Exception as e:
            errors.append(f"{chunk[0]['date']}…{chunk[-1]['date']}: {str(e)[:160]}")
            results += [{"date": c["date"], "action": "failed", "error": str(e)[:160]}
                        for c in chunk]
            continue
        skipped = _coros_update_skipped(res, start)
        for c in chunk:
            if c["date"] in skipped:
                entry["skipped"].append(c["date"])
                results.append({"date": c["date"], "action": "skipped",
                                "note": "completed on the watch — COROS keeps the day"})
            else:
                entry["hashes"][c["date"]] = c["hash"]
                results.append({"date": c["date"],
                                "action": "cleared" if c["courses"][0]["sportType"] == 4
                                else "updated"})
    return results, errors


def push_coros(db, days=None):
    """Mirror the plan onto the athlete's COROS calendar as ONE app-owned training plan. Days
    pushed: today through the COROS plan's end (a `days` cap shortens the window, never past it);
    a day with sessions gets those courses, a day without a rest entry, never a day before today.
    The SH road reaching past the plan's end extends it (full periodization table in the same
    call) up to the 16-week ceiling; at the ceiling, once the follow-on plan's start is inside
    COROS's 14-day window it is created and the rest of the road lands there. Returns a per-day
    summary like push_guides; never raises."""
    if READONLY:
        return {"ok": False, "error": "read-only instance"}
    if not _coros_tokens():
        return {"ok": False, "error": "COROS not connected", "skipped": True}
    row = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return {"ok": False, "error": "no plan", "skipped": True}
    plan = json.loads(row[0])
    today = datetime.now().date()
    road_end = max((s["date"] for w in _plan_all_weeks(plan) for s in w.get("sessions", [])
                    if (s.get("km") or 0) > 0), default=None)
    if not road_end or _date(road_end) < today:
        return {"ok": True, "pushed": 0, "results": [], "skipped": True,
                "note": "no sessions ahead"}
    road_end = _date(road_end)
    hrz = None
    try:
        hrz = hr_zones(db)
    except Exception:
        pass                                   # pace guides alone — HR grid is an enhancement
    pace_zones = plan.get("pace_zones")
    horizon = (today + timedelta(days=days - 1)) if days else None
    state = _coros_plan_state(db)
    results, errors, created_days = [], [], 0
    try:
        cur = state.get("current")
        if cur:
            # Three outcomes: the stored row is present (editable or locked), the library rows or
            # explicit empty reply say it is gone, or an unclear/failed query decides nothing.
            try:
                lib = _coros_call("queryTrainingPlanLibrary", {"planType": "mcp"})
                if _coros_library_records(lib):
                    rec = _coros_find_library_plan(lib, plan_id=cur.get("plan_id"),
                                                   require_editable=False)
                    if rec and not rec["editable"]:
                        reason = _coros_lock_reason(cur.get("plan_id"))
                        return {"ok": False, "error": _coros_locked_message(reason),
                                "locked": True, "results": results}
                    if not rec:
                        cur = None
                elif _coros_library_empty(lib):
                    cur = None
            except Exception:
                pass
        if not cur:
            made = _coros_create_or_adopt(plan, today, hrz, pace_zones)
            if made.get("blocked"):
                return {"ok": False, "error": made["blocked"], "locked": True,
                        "results": results}
            if made.get("skip"):
                return {"ok": True, "pushed": 0, "results": [], "skipped": True,
                        "note": made["skip"]}
            state["current"], state["next"] = made, None
            cur = made
            created_days = made.get("sent_days") or 0
            results.append({"date": today.isoformat(), "action": "created",
                            "note": f"new {cur['weeks']}-week COROS plan"})
            _coros_save_plan_state(db, state)
        cur_end = _coros_plan_end(_date(cur["start"]), cur["weeks"])
        if road_end > cur_end and cur["weeks"] < COROS_MAX_WEEKS:
            new_total = _coros_total_weeks(plan, _date(cur["start"]), min_weeks=cur["weeks"])
            if new_total and new_total > cur["weeks"]:
                _coros_call("updateTrainingPlan",
                            {"planInfo": {"planId": str(cur["plan_id"]), "totalWeeks": new_total},
                             "phaseInfo": {"periodization":
                                           _coros_periodization(plan, _date(cur["start"]), new_total)}})
                cur["weeks"] = new_total
                cur_end = _coros_plan_end(_date(cur["start"]), new_total)
                results.append({"date": cur_end.isoformat(), "action": "extended",
                                "note": f"plan lengthened to {new_total} weeks"})
                _coros_save_plan_state(db, state)
        if road_end > cur_end and cur["weeks"] >= COROS_MAX_WEEKS and not state.get("next"):
            nxt_start = _coros_rollover_start(cur_end)
            if 0 <= (nxt_start - today).days <= 14:      # COROS's planStartDate window
                made = _coros_create_or_adopt(plan, nxt_start, hrz, pace_zones,
                                              exclude_id=cur["plan_id"])
                if made.get("blocked"):
                    errors.append(made["blocked"])
                elif not made.get("skip"):
                    state["next"] = made
                    created_days += made.get("sent_days") or 0
                    results.append({"date": nxt_start.isoformat(), "action": "created",
                                    "note": "the 16-week ceiling: the road continues on a "
                                            "follow-on plan"})
                    _coros_save_plan_state(db, state)
        for entry in (state.get("current"), state.get("next")):
            if not entry:
                continue
            res, errs = _coros_push_days(entry, plan, today, hrz, pace_zones, horizon)
            results += res
            errors += errs
            _coros_save_plan_state(db, state)
    except Exception as e:
        return {"ok": False, "error": str(e)[:300], "results": results}
    cur = state.get("current") or {}
    out = {"ok": not errors,
           "pushed": sum(1 for r in results if r.get("action") in ("updated", "cleared"))
                     + created_days,
           "results": results}
    if cur:
        out["plan_end"] = _coros_plan_end(_date(cur["start"]), cur["weeks"]).isoformat()
    skipped_days = [r["date"] for r in results if r.get("action") == "skipped"]
    if skipped_days:
        out["skipped_days"] = skipped_days
    if errors:
        out["error"] = "; ".join(errors)[:300]
    return out


def _coros_note_push(db, res):
    """Keep the last real push failure for Settings; skipped pushes leave the previous result alone."""
    if not res.get("skipped"):
        if res.get("ok"):
            db.execute("DELETE FROM meta WHERE key=?", ("coros:last_error",))
        else:
            set_meta(db, "coros:last_error", json.dumps({"at": _now_iso(),
                                                         "error": res.get("error", "")[:300]}))
        db.commit()


def coros_status(db):
    """Settings-window payload: connected? login pending (with its link)? last push and the COROS
    plan's end from meta. Never a token. A pending login is claimed ONCE here per read — when the
    athlete has signed in since the last poll, the exchange completes and the tokens land."""
    tok = _coros_tokens()
    pend = _coros_state(COROS_PENDING_KEY)
    if not tok and pend:
        try:
            new = _coros_poll_login_once(pend)
        except Exception as e:
            print(f"[coros] login poll: {e}")
            new = None
            if "start again" in str(e):          # terminal (failed/expired/claimed): offer a fresh link
                _save_coros_state(COROS_PENDING_KEY, None)
                pend = None
        if new:
            _save_coros_state(COROS_TOKENS_KEY, new)
            _save_coros_state(COROS_PENDING_KEY, None)
            tok, pend = new, None
            print("[coros] connected")
    out = {"connected": bool(tok), "pending": bool(pend),
           "last_push": get_meta(db, "coros:last_push"), "last_error": None, "plan_end": None}
    try:
        out["last_error"] = json.loads(get_meta(db, "coros:last_error") or "null")
    except Exception:
        pass
    if pend:
        out["login_url"] = pend["login_url"]
    cur = _coros_plan_state(db).get("current")
    if cur:
        try:
            out["plan_end"] = _coros_plan_end(_date(cur["start"]), cur["weeks"]).isoformat()
        except Exception:
            pass
    return out


# ── ETL ─────────────────────────────────────────────────────────────────────
def upsert_activity(db, a):
    sport = a.get("sport") or {}
    sport_name = sport.get("name") if isinstance(sport, dict) else sport
    sport_id = sport.get("id") if isinstance(sport, dict) else a.get("sport_id")
    dt = a.get("date_time") or a.get("datetime") or ""
    db.execute(
        """INSERT OR REPLACE INTO activities
           (id, date_time, date, sport, sport_id, distance, duration, elapsed_time,
            hr_avg, hr_max, trimp, training_effect, recovery_time, raw, synced_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            a.get("id"), dt, dt[:10], sport_name, sport_id,
            a.get("distance"), a.get("duration"), a.get("elapsed_time"),
            a.get("hr_avg"), a.get("hr_max"), a.get("trimp"),
            a.get("fit_training_effect"), a.get("fit_recovery_time"),
            json.dumps(a, separators=(",", ":")), _now_iso(),
        ),
    )


# §SH137 (0.93.2) — the activity fields that carry heart-rate load. While Runalyze withholds health
# data until a consent is renewed, a payload comes back with every one of them (and the zone and
# decoupling blocks derived from heart rate) ABSENT, not zero. A refresh that stored such a payload
# blanked the local daily TRIMP and, through it, the seed of every plan. The gate's signature is a
# whole PAGE on which no payload carries heart rate, over stored copies that had it. A page that
# carries heart rate is taken as Runalyze sends it, so a heart rate removed upstream on one run
# still converges.
ACT_LOAD_KEYS = ("hr_avg", "hr_max", "trimp")


def _keep_stored_health(old, new):
    """(merged, kept_keys) — `new` with every stored non-null key it lacks (absent or None) carried
    over from `old`: the gate removes keys, they are not enumerable here. Called only for a page the
    gate has blanked. Pure: both inputs are left as they are."""
    old = old if isinstance(old, dict) else {}
    merged, kept = dict(new), []
    for k in old:
        if old[k] is not None and new.get(k) is None:
            merged[k] = old[k]
            kept.append(k)
    return merged, kept


def sync_activities(db, max_pages=60, backfill=False):
    """Pull activities into the owned local copy. Two modes:
    - incremental (default): walk newest-first, stop at the first page that adds nothing new
      (routine sync — fast, only fetches the new activities since last time).
    - backfill=True: walk ALL pages to the end regardless of known/unknown — needed for the
      one-time full-history pull, because the newest pages are already known and the
      incremental stop-condition would otherwise never reach the older history.
    Already-synced rows whose upstream content CHANGED are refreshed in place (§DB1 MED-1) so an
    edit-down on Runalyze converges instead of leaving stale-high load; this never counts as 'new',
    so the incremental stop is unchanged. A page on which no payload carries heart rate, over stored
    copies that had it, is the consent gate's signature: those refreshes never erase the stored
    heart rate, TRIMP or derived fields (`_keep_stored_health`). A page that carries heart rate is
    taken as sent. The counts say what happened: health_kept (payloads with a carried key),
    health_withheld (payloads on a blanked page whose stored copy had heart rate), with_hr (fetched
    payloads carrying heart rate), new_without_hr (ids of new activities with none)."""
    existing = {r["id"]: r["raw"] for r in db.execute("SELECT id, raw FROM activities").fetchall()}
    known = set(existing)
    added = 0
    refreshed = 0
    pages = 0
    health_kept = health_withheld = with_hr = 0
    new_without_hr = []
    for page in range(1, max_pages + 1):
        if page > 1:
            time.sleep(PAGE_DELAY)  # WAF politeness
        items = fetch_activities_page(page)
        pages += 1
        if not items:  # past the last page → done
            break
        new_here = 0
        carries = [any(a.get(k) is not None for k in ACT_LOAD_KEYS) for a in items]
        with_hr += sum(carries)
        page_hr = any(carries)
        for a, has_hr in zip(items, carries):
            aid = a.get("id")
            if aid not in known:
                upsert_activity(db, a)
                known.add(aid)
                new_here += 1
                if not has_hr:
                    new_without_hr.append(aid)
            elif json.dumps(a, separators=(",", ":")) != existing.get(aid):
                # §DB1 MED-1 — an already-synced activity changed upstream (e.g. Runalyze recomputed
                # TRIMP, or the athlete cropped an over-long run → load edited DOWN). The old code SKIPPED
                # every known id, so a stale-high load lingered forever. Refresh it so the local copy
                # converges. NOT counted as new (new_here untouched), so the incremental stop-condition
                # below is preserved: recent edits (page 1, always fetched) converge on the next sync;
                # older ones on a full backfill (which walks every page anyway).
                if not page_hr:
                    try:
                        old = json.loads(existing.get(aid) or "{}")
                    except (TypeError, ValueError):
                        old = {}
                    if any(old.get(k) is not None for k in ACT_LOAD_KEYS):
                        health_withheld += 1
                        a, kept = _keep_stored_health(old, a)
                        health_kept += 1 if kept else 0
                        if a == old:
                            continue    # nothing real changed: only the withheld health fields differ
                upsert_activity(db, a)
                existing[aid] = json.dumps(a, separators=(",", ":"))
                refreshed += 1
        db.commit()  # commit per page → durable progress, no all-or-nothing stall
        added += new_here
        if new_here == 0 and not backfill:
            break  # caught up (incremental only; backfill keeps going to the end)
    return {"added": added, "refreshed": refreshed, "pages_fetched": pages,
            "health_kept": health_kept, "health_withheld": health_withheld,
            "with_hr": with_hr, "new_without_hr": new_without_hr}


# Single source of the shape_snapshots column contract — shared by the live API capture
# (snapshot_shape) and the synthetic seeder, so the column list never drifts between them.
# §DIR-3: `monotony` / `training_strain` are NOT here. Both are TRIMP-derived, i.e. on the axis
# ENGINE_SCIENCE §1–2 calls the wrong one for injury, and nothing in the engine has ever read
# them; ingesting a wrong-axis number keeps inviting a future governor to use it. The columns
# survive in the schema (a tombstone holding the rows already banked) but are never written
# again. The verbatim upstream payload still lands in `raw` — that is the audit copy, and it is
# private-only. Locked by `det/wrong-axis-signals`.
SHAPE_COLUMNS = ("snapshot_date", "captured_at", "effective_vo2max", "effective_vo2max_progress",
                 "fitness", "fatigue", "performance", "fitness_pct", "acwr", "marathon_shape",
                 "hrv_baseline", "raw")


def upsert_shape_snapshot(db, snapshot_date, *, effective_vo2max=None, effective_vo2max_progress=None,
                          fitness=None, fatigue=None, performance=None, fitness_pct=None, acwr=None,
                          marathon_shape=None, hrv_baseline=None,
                          raw="{}", captured_at=None):
    """Write/replace one daily shape snapshot (one row per day). Keyword-only so callers can't
    misorder the 12 columns; missing fields default to NULL."""
    db.execute(
        f"INSERT OR REPLACE INTO shape_snapshots ({', '.join(SHAPE_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(SHAPE_COLUMNS))})",
        (snapshot_date, captured_at or _now_iso(), effective_vo2max, effective_vo2max_progress,
         fitness, fatigue, performance, fitness_pct, acwr, marathon_shape,
         hrv_baseline, raw))


SNAPSHOT_BLANK_MIN_CTL = 1.0   # §SH137 — own CTL at/above this makes a zero fitness+fatigue reading a blank, not a fact


def snapshot_shape(db):
    """Append today's 'current shape' (one row per day; replace if re-run same day).
    §SH137 (0.93.2) — a reading of zero fitness AND zero fatigue over real local load is what Runalyze
    returns while it withholds health data; storing it would make the blank the newest row. It is not
    stored (an earlier row of the same day stays) and the returned copy carries `_withheld: True`. An
    account with no load at all still stores its zero rows."""
    s = fetch_statistics_current()
    today = datetime.now().strftime("%Y-%m-%d")
    if not s.get("fitness") and not s.get("fatigue"):
        hist = reconstruct_history(db, end=today)
        if (hist[-1]["ctl"] if hist else 0.0) >= SNAPSHOT_BLANK_MIN_CTL:
            return {**s, "_withheld": True}
    upsert_shape_snapshot(
        db, today,
        effective_vo2max=s.get("effectiveVO2max"), effective_vo2max_progress=s.get("effectiveVO2maxProgress"),
        fitness=s.get("fitness"), fatigue=s.get("fatigue"), performance=s.get("performance"),
        fitness_pct=s.get("fitnessInPercent"), acwr=s.get("acuteChronicWorkloadRatio"),
        marathon_shape=s.get("marathonShape"), hrv_baseline=s.get("hrvBaseline"),
        raw=json.dumps(s, separators=(",", ":")))   # §DIR-3: monotonyValue / trainingStrain not lifted
    return s


HEALTH_GAP_KEY = "runalyze:health_gap"
HEALTH_GAP_PENDING_DAYS = 14   # §SH137 — once the gap has closed, a run still without TRIMP is named this many days at most


def _note_health_gap(db, act, shape_withheld, now=None):
    """§SH137 — keep the record the page reads to say that Runalyze is withholding heart rate. A gap is
    open while a sync saw the gate's signature: no fetched payload carries heart rate and one whose
    stored copy had it came back without, or the shape reading came back blank. A single run whose
    heart rate was removed upstream is not a gap. `pending` lists runs that arrived WHILE the gap was
    open without heart rate and still have no TRIMP; it outlives the gap until Runalyze fills them in,
    and after the gap has closed a run is named for HEALTH_GAP_PENDING_DAYS at most (one recorded
    without heart rate never gets a TRIMP, and the banner must not stay up for it).
    Returns the record written, or None when nothing is open or pending (the key is deleted)."""
    now = now or _now_iso()
    try:
        prev = json.loads(get_meta(db, HEALTH_GAP_KEY) or "null")
    except ValueError:
        prev = None
    prev = prev if isinstance(prev, dict) else None
    gap_now = ((act.get("health_withheld", 0) >= 1 and act.get("with_hr", 0) == 0)
               or bool(shape_withheld))
    pending = set(prev.get("pending") or []) if prev else set()
    if gap_now:
        pending |= set(act.get("new_without_hr") or [])
    if pending:
        ids = sorted(pending, key=str)
        sql = f"SELECT id FROM activities WHERE id IN ({','.join('?' * len(ids))}) AND trimp IS NULL"
        args = list(ids)
        if not gap_now:
            sql += " AND date >= ?"
            args.append((datetime.now().date() - timedelta(days=HEALTH_GAP_PENDING_DAYS)).isoformat())
        pending = {r["id"] for r in db.execute(sql, args).fetchall()}
    pending = sorted(pending, key=str)
    if gap_now:
        rec = {"open": True, "since": prev["since"] if prev and prev.get("open") else now,
               "last_seen": now, "runs_kept": act.get("health_kept", 0),
               "shape_withheld": bool(shape_withheld), "pending": pending}
    elif pending:
        rec = {"open": False, "since": (prev or {}).get("since"), "last_seen": (prev or {}).get("last_seen"),
               "runs_kept": 0, "shape_withheld": False, "pending": pending}
    else:
        db.execute("DELETE FROM meta WHERE key = ?", (HEALTH_GAP_KEY,))
        return None
    set_meta(db, HEALTH_GAP_KEY, json.dumps(rec, separators=(",", ":")))
    return rec


# Watch-recorded daily metrics → health_markers. marker key -> (MCP trend tool, item value field).
# (The per-day HRV item carries metric='RMSSD'|'SDNN'|… ; we keep RMSSD, the one the baseline uses.)
HEALTH_SYNC = {
    "hrv":        ("get_hrv_trend", "hrv"),
    "weight":     ("get_weight_trend", "weight"),
    "resting_hr": ("get_resting_heart_rate_trend", "heart_rate"),
}

# Sleep is one MCP summary tool feeding SEVERAL markers (one row per night). Field -> (marker, transform).
# night_hr is the overnight LOWEST HR — kept a DISTINCT marker, NOT merged into resting_hr, which is
# Runalyze's algorithmic "dynamic resting HR" (a different measurement that dead-ends at the
# Garmin→Suunto switch). Splicing the two would misread a device change as a physiological trend.
SLEEP_MARKERS = {
    "duration":            ("sleep_duration", lambda v: round(v / 60.0, 2)),  # minutes → hours
    "quality":             ("sleep_quality", float),
    "deep_sleep_duration": ("sleep_deep", float),
    "rem_duration":        ("sleep_rem", float),
    "hr_lowest":           ("night_hr", float),
}


# §HS — the health view's staleness cue. The nightly feeds (HRV, sleep, resting/overnight HR, weight)
# arrive from the watch via Runalyze, and when that pipe breaks THE CHARTS DO NOT LOOK BROKEN: they
# simply stop, and the last point sits there reading like today's. That is exactly how the 2026-08-15
# wellness stall went eight days unnoticed (§78) — I found it by eye, not from the page.
# The watched set is DERIVED from the sync registries above, never hand-listed, so a feed added to
# the sync is covered the day it lands. Locked by `det/health-staleness`.
HEALTH_SYNCED_MARKERS = frozenset(HEALTH_SYNC) | {m for m, _ in SLEEP_MARKERS.values()}
HEALTH_STALE_DAYS = 4     # four missed nights is a broken pipe; one or two is a night off the wrist


def health_staleness(series, today=None):
    """Freshness of each marker series for /api/health.

    A marker is WATCHED only if it is one of the synced feeds AND its newest reading actually came
    from the sync: a hand-entered weight is the athlete telling us something today, not a pipe to
    monitor, and nagging about it would train them to ignore the cue that matters. Everything else
    (lab values, entered whenever blood is drawn) reports its age without ever being called stale —
    a six-month-old ferritin is not a fault.

    Returns {"markers": {marker: {last, days, watched, stale}}, "summary": … or None}, where the
    summary names the stale feeds and the NEWEST reading among them — "nothing since the 15th" is
    the sentence the athlete needed, and the newest is the one that dates the outage."""
    td = _date(today) if today else datetime.now().date()
    out, stale = {}, []
    for marker, pts in (series or {}).items():
        if not pts:
            continue
        last = pts[-1]                                   # /api/health serves each series date-ASC
        try:
            days = (td - _date(last["date"])).days
        except (KeyError, TypeError, ValueError):
            continue                                     # unparseable date: no cue, not a broken page
        watched = marker in HEALTH_SYNCED_MARKERS and last.get("source") == "runalyze"
        out[marker] = {"last": last["date"], "days": days, "watched": watched,
                       "stale": bool(watched and days > HEALTH_STALE_DAYS)}
        if out[marker]["stale"]:
            stale.append(marker)
    summary = None
    if stale:
        summary = {"markers": sorted(stale),
                   "last": max(out[m]["last"] for m in stale),
                   "days": min(out[m]["days"] for m in stale)}
    return {"markers": out, "summary": summary}


def _sleep_main_by_date(items):
    """Runalyze can return several sleep records for one day (naps, split sleep). Attribute each to the
    morning the athlete WOKE (start + duration) and keep the single longest per wake-date — the main overnight
    sleep — so the series is one honest point per night. Returns {wake_date_iso: item}."""
    from datetime import datetime as _dt, timedelta as _td
    best = {}
    for it in items or []:
        dur, dtm = it.get("duration"), it.get("datetime")
        if not dur or not dtm:
            continue
        try:
            wake = (_dt.fromisoformat(dtm) + _td(minutes=dur)).date().isoformat()
        except ValueError:
            continue
        cur = best.get(wake)
        if cur is None or dur > cur["duration"]:
            best[wake] = it
    return best


def sync_health_metrics(db, backfill=False):
    """Pull watch-recorded daily metrics (HRV / weight / resting HR) from Runalyze's MCP trend tools into
    the health_markers series (source='runalyze'), so the health view charts them next to the manual lab
    markers — and the long horizon shows what the watch's short rolling baseline can't. Routine sync pulls
    the last ~60 days (cheap, idempotent upsert on marker+date); backfill pulls the full history. Best
    effort: a metric whose tool errors is skipped, never failing the whole sync. Returns {marker: count}."""
    from datetime import timedelta
    end = datetime.now().date()
    start = "2015-01-01" if backfill else (end - timedelta(days=60)).isoformat()
    out = {}
    for marker, (tool, field) in HEALTH_SYNC.items():
        try:
            res = mcp_call(tool, {"start_date": start, "end_date": end.isoformat()})
        except (RunalyzeError, requests.RequestException, KeyError, ValueError, TypeError):
            continue
        n = 0
        for it in (res or {}).get("items") or []:
            val, dt = it.get(field), it.get("date")
            if val is None or not dt:
                continue
            if marker == "hrv" and it.get("metric") and it.get("metric") != "RMSSD":
                continue   # one canonical HRV metric (RMSSD), ignore SDNN/etc. if returned
            db.execute("INSERT OR REPLACE INTO health_markers (marker, date, value, source, note) "
                       "VALUES (?,?,?,?,?)", (marker, dt[:10], float(val), "runalyze", it.get("source") or ""))
            n += 1
        out[marker] = n
    # Sleep summary → per-night markers (duration/stages/quality/overnight-HR). DISPLAY ONLY: the study
    # found no acute sleep→next-day-quality signal, so sleep is never a plan/readiness input (PROJECT_LOG).
    try:
        sc = mcp_call("get_sleep_summary", {"start_date": start, "end_date": end.isoformat()})
    except (RunalyzeError, requests.RequestException, KeyError, ValueError, TypeError):
        sc = None
    for wake, it in _sleep_main_by_date((sc or {}).get("items")).items():
        for field, (marker, tf) in SLEEP_MARKERS.items():
            val = it.get(field)
            if val is None:
                continue
            db.execute("INSERT OR REPLACE INTO health_markers (marker, date, value, source, note) "
                       "VALUES (?,?,?,?,?)", (marker, wake, float(tf(val)), "runalyze", it.get("source") or ""))
            out[marker] = out.get(marker, 0) + 1
    db.commit()
    return out


def run_sync(backfill=False):
    """Routine incremental pull (default) or a one-time full-history backfill. Backfill is
    needed whenever the local copy is partial — e.g. a fresh machine — because incremental
    stops at the first already-known page and can never reach older history behind it."""
    db = connect_db()
    try:
        act = sync_activities(db, backfill=backfill)
        shape = snapshot_shape(db)
        try:                                    # §SH137 — the page's heart-rate-gap flag; never fail the sync
            _note_health_gap(db, act, bool(shape.get("_withheld")))
        except Exception as e:
            print(f"[sync] health-gap flag: {e}")
        try:                                    # watch metrics are a nice-to-have — never fail the sync
            health = sync_health_metrics(db, backfill=backfill)
        except Exception:
            health = None
        try:                                    # §RD — read new runs back; never fail the sync over it
            structures = classify_recent(db)
        except Exception:
            structures = None
        set_meta(db, "last_sync", _now_iso())
        db.commit()
        return {"ok": True, "activities": act, "health": health, "structures": structures,
                "last_sync": get_meta(db, "last_sync"), "backfill": backfill}
    finally:
        db.close()


def delete_activity_local(db, aid):
    """Hard-remove an activity from the OWNED local copy + its derived rows (ignore-list entry,
    cached profile). `sync_activities` is insert-only, so a Runalyze deletion never propagates —
    this is the only way to drop a row Runalyze no longer holds. Returns True if a row was removed,
    False if no such id. CAVEAT: if the activity STILL exists on Runalyze, the next incremental sync
    re-inserts it (page 1 is always re-fetched) — this is for activities already removed upstream;
    an accidental delete of a live activity self-heals on re-sync (or a full backfill).
    §DB1 — we deliberately KEEP any `ignored_activities` tombstone: if this row was a manually-ignored
    near-dup (one `find_duplicates` can't catch, e.g. a drifted timestamp) and is still upstream, a
    re-sync re-inserts the activity; the surviving tombstone keeps it excluded instead of letting it
    double-count. An orphan tombstone (id matches no activity) is a harmless no-op in `dropped_ids`."""
    if not db.execute("SELECT 1 FROM activities WHERE id=?", (aid,)).fetchone():
        return False
    db.execute("DELETE FROM activities WHERE id=?", (aid,))
    db.execute("DELETE FROM trackcache WHERE activity_id=?", (aid,))
    try:
        db.execute("DELETE FROM structcache WHERE activity_id=?", (aid,))   # §RD — no orphan structure
    except sqlite3.OperationalError:
        pass                                       # minimal det fixture without the table
    db.commit()
    return True


def current_model(db):
    """Today's modeled CTL/ATL, with the Runalyze snapshot for comparison/validation."""
    hist = reconstruct_history(db)
    modeled = hist[-1] if hist else None
    snap = latest_snapshot(db)
    return modeled, (dict(snap) if snap else None)


# ── Effort-discipline monitor (§6m) — did each run land in its prescribed effort band? ───────────
# The plan is polarized (easy ≥80%) and the engine KNOWS the athlete's easy days run too hard — but it only
# said so once, at plan-gen. This measures it, every run. Core design choice: judge INTENSITY by
# HEART RATE, not pace. Pace is confounded by vertical / heat / wind; HR is the effort response that
# already internalizes them — and Runalyze's GAP / Training-Effect / decoupling are all built from
# HR. So we READ Runalyze's effort outputs, we don't re-model the confounders. HR-LED, TE only
# CORROBORATES (never gates): Firstbeat TE is intensity×DURATION, so a long easy run banks high TE
# from duration alone — gating on TE would false-flag my cleanest easy run (Apr-18, 9.6 km @ HR 138
# / TE 3.0; HR-led correctly returns ON at 73% HRmax). GAP gives a terrain-fair pace for display.
EFFORT_WINDOW_DAYS = 21
EASY_HR_FRAC = 0.78         # %HRmax ceiling for a genuinely easy run (top of Z2)
HARD_HR_FRAC = 0.85         # %HRmax above which an 'easy' run was actually threshold+ effort
TE_HARD_CORROBORATE = 3.5   # Training Effect backing a too-hard HR read → 'high' confidence
EASY_PACE_GRACE = 0.03      # public PACE read: allow GAP up to 3% quicker than the easy ceiling = 'on'
AEROBIC_KINDS = {"easy", "long"}    # the well-calibrated direction (my documented failure mode)
EFFORT_MATCH_DAYS = 2       # a session shuffled within ±2 days reads as a reschedule, not a new run
NON_SESSION_KINDS = ("rest",)   # plan entries that prescribe NO run — never matchable as executed work

#                       demands, so a 6-min strides recording is readable because of what it follows

# ── LTHR (lactate-threshold HR) derivation — see [[hr-zones-lthr-design]] ─────
# A data-derived LTHR anchors HR zones + the effort monitor more accurately than %HRmax at the
# easy↔threshold turnpoint (two runners, same HRmax, can have thresholds 15+ bpm apart). Slice #1 is
# STREAMLESS on purpose (reads activities.hr_avg/duration only) → token-free + seed-testable; the
# best-20-min-window via live MCP streams is a later refinement.
LTHR_MIN_SEC = 20 * 60      # a qualifying sustained effort lasts ≥20 min …
LTHR_MAX_SEC = 70 * 60      # … and ≤70 min (longer drifts below threshold; whole-run avg understates LTHR)
LTHR_QUAL_FRAC = 0.85       # … at ≥85% robust HRmax — a genuine threshold+ effort, not an easy run
LTHR_PCTL = 0.85            # robust-HIGH statistic over the pool (spike-resistant vs a raw max)
LTHR_HRMAX_PROXY = 0.92     # thin-data fallback: LTHR ≈ 92% HRmax (Friel-ish run default), provisional
LTHR_RECENT_DAYS = 120      # efforts within this window are "recent" (LTHR drifts up as fitness returns)

# Friel run-zone grid as a fraction of LTHR (5 zones → 4 ascending boundaries). The classic Friel run
# split: Z1<0.85, Z2 0.85–0.89, Z3 0.90–0.94, Z4 0.95–0.99, Z5 ≥1.00 (LTHR sits at the top of Z4).
LTHR_ZONE_FRACS = (0.85, 0.90, 0.95, 1.00)
# The effort monitor's easy/hard ceilings ARE the chart's zone boundaries — DERIVED from the one grid, not
# re-typed, so the chart, the zone band, and the monitor can never silently disagree (the whole point of
# unifying the model). det/hr-zones locks the equality so a future un-derive is caught.
LTHR_EASY_FRAC = LTHR_ZONE_FRACS[0]   # Z1/Z2 boundary (Friel easy/recovery ceiling): above this an 'easy'
#                                       run drifted hot. =0.85 → ≤ the old %HRmax ceiling, so the LTHR switch
#                                       never LOOSENS the athlete's easy bar (the streamless LTHR is biased low).
LTHR_HARD_FRAC = LTHR_ZONE_FRACS[2]   # Z3/Z4 boundary: at/above threshold ⇒ an 'easy' run was threshold+
LTHR_MIN_CONFIDENCE = {"moderate", "high"}   # only ANCHOR on a derived LTHR this trustworthy (else %HRmax)
HRMAX_ZONE_FRACS = (0.60, 0.70, 0.80, 0.90)  # %HRmax fallback grid — the values the reconstruction confirmed
LTHR_TRUSTED = ("derived", "manual")         # sources the zone/monitor anchor may trust (gate ∧ confidence)
# Manual LTHR (slice #2): a field-tested number the user typed in. It goes STALE as fitness moves
# (guardrail #2 — LTHR drifts UP through a rebuild, so an old manual value can mis-anchor either way):
# confidence decays with the age of the entry, and the derived estimate takes back over once it out-ranks
# the decayed manual one. An UNDATED manual value (env-provided) is capped at moderate.
MANUAL_LTHR_FRESH_DAYS = 42   # ≤ this old ⇒ high confidence (a recent field test beats the streamless read)
MANUAL_LTHR_OK_DAYS = 84      # ≤ this old ⇒ moderate; older ⇒ low (re-test or clear it)
MANUAL_LTHR_RANGE = (100, 220)  # plausible human LTHR band (bpm) — validation for the setting
_CONF_RANK = {"high": 3, "moderate": 2, "low": 1, "none": 0}


def _robust_hrmax(db):
    """A spike-resistant HRmax: the 95th percentile of per-run hr_max (one bad strap reading hits 210
    where my real max is ~189). HR is the gate, so this anchors the zones. None if too little data."""
    hrs = sorted(r["hr_max"] for r in db.execute(
        "SELECT hr_max FROM activities WHERE " + RUN_FAMILY_SQL + " AND hr_max IS NOT NULL"
        ).fetchall() if r["hr_max"])
    if not hrs:
        # §FT5 — cold-start prior: with NO measured HR at all, an age-based HRmax (Tanaka,
        # 208 − 0.7·age) anchors the %HRmax fallback grid until real straps land. Prior, never
        # a measurement — the first synced hr_max row takes over on the next call.
        age = _athlete_age(db)
        return round(208 - 0.7 * age) if age else None
    return hrs[min(len(hrs) - 1, round(0.95 * (len(hrs) - 1)))]


def _pctile(xs, q):
    """Spike-resistant percentile (nearest-rank, like _robust_hrmax). xs need not be sorted."""
    xs = sorted(xs)
    if not xs:
        return None
    return xs[min(len(xs) - 1, round(q * (len(xs) - 1)))]


def _manual_lthr(db, today):
    """The user's manual LTHR entry (Settings → 'Manual LTHR'), age-decayed per guardrail #2.
    Returns (bpm, confidence, set_on, age_days) or (None, None, None, None) when unset/invalid.
    Tolerates a DB without the meta table (det fixtures) — absent means unset. The set-date is
    stamped by save_settings; an undated value (env-provided) is capped at moderate."""
    try:
        raw, _src = _resolve_setting(db, SETTINGS_BY_KEY["manual_lthr"])
    except sqlite3.OperationalError:
        return None, None, None, None
    raw = (raw or "").strip()
    if not raw or not raw.isdigit() or not (MANUAL_LTHR_RANGE[0] <= int(raw) <= MANUAL_LTHR_RANGE[1]):
        return None, None, None, None
    try:
        set_on = get_meta(db, "manual_lthr_set_on")
    except sqlite3.OperationalError:
        set_on = None
    age = None
    if set_on:
        from datetime import date as _d
        try:
            age = (today - _d.fromisoformat(set_on)).days
        except (TypeError, ValueError):
            age = None
    conf = ("moderate" if age is None else
            "high" if age <= MANUAL_LTHR_FRESH_DAYS else
            "moderate" if age <= MANUAL_LTHR_OK_DAYS else "low")
    return int(raw), conf, set_on, age


def derive_lthr(db, today=None):
    """Estimate LTHR (lactate-threshold HR) from sustained hard efforts the athlete already ran — no
    field test, self-calibrating. For a CONTINUOUS hard effort (a race, or a tempo with little
    warmup/cooldown) the whole-run avg HR ≈ LTHR; we pool qualifying efforts (≥20 min, ≤70 min, ≥85%
    robust HRmax) and take a robust-high percentile. Thin/zero data ⇒ a %HRmax proxy at LOW confidence
    (provisional — that crudeness is the very reason we prefer a derived LTHR). STREAMLESS by design:
    reads activities.hr_avg/duration only, so it's token-free and testable on the synthetic seed (the
    best-20-min-window via live MCP streams is a later slice). Known bias: understates LTHR for
    STRUCTURED tempos (warmup/cooldown dilute the whole-run avg) — fine for a confidence-flagged v1.

    Returns {lthr, source, confidence, n, n_recent, hrmax, pct_hrmax, provisional}:
      • source: 'manual' (the athlete's field-tested entry, age-decayed) | 'derived' (from efforts) |
        'hrmax_proxy' (fallback) | None (no HRmax at all)
      • confidence: 'high' | 'moderate' | 'low' | 'none'
      • a MANUAL entry (slice #2) wins while its age-decayed confidence out-ranks (or ties) the
        automatic read — a fresh field test beats the streamless estimate, then hands back as it
        goes stale; ties go to the human's number. Manual works even with no HR data at all.
      • lthr is None only when there's no manual entry AND no robust HRmax to even proxy from."""
    from datetime import date as _d
    today = today or _d.today()
    rmax = _robust_hrmax(db)
    base = {"hrmax": rmax, "n": 0, "n_recent": 0, "provisional": False}
    if not rmax:
        auto = {**base, "lthr": None, "source": None, "confidence": "none", "pct_hrmax": None}
    else:
        floor = int(rmax * LTHR_QUAL_FRAC)
        rows = db.execute(
            "SELECT date, hr_avg, duration FROM activities WHERE " + RUN_FAMILY_SQL +
            " AND hr_avg IS NOT NULL AND duration IS NOT NULL AND duration BETWEEN ? AND ? AND hr_avg>=?",
            (LTHR_MIN_SEC, LTHR_MAX_SEC, floor)).fetchall()
        quals = []   # (days_ago, hr_avg) for every qualifying sustained hard effort
        for r in rows:
            try:
                days_ago = (today - _d.fromisoformat(r["date"][:10])).days
            except (TypeError, ValueError):
                days_ago = None
            quals.append((days_ago, int(r["hr_avg"])))
        n = len(quals)
        n_recent = sum(1 for d, _ in quals if d is not None and 0 <= d <= LTHR_RECENT_DAYS)
        if n == 0:
            # No sustained hard effort to read — proxy off HRmax, honestly flagged provisional/low.
            auto = {**base, "lthr": round(rmax * LTHR_HRMAX_PROXY), "source": "hrmax_proxy",
                    "confidence": "low", "pct_hrmax": LTHR_HRMAX_PROXY, "provisional": True}
        else:
            # Prefer the RECENT pool when it's substantial (LTHR drifts up as fitness returns);
            # otherwise read all qualifiers but let confidence reflect the staleness.
            recent_hrs = [hr for d, hr in quals if d is not None and 0 <= d <= LTHR_RECENT_DAYS]
            pool = recent_hrs if len(recent_hrs) >= 3 else [hr for _, hr in quals]
            lthr = _pctile(pool, LTHR_PCTL)
            confidence = ("high" if n_recent >= 5 else "moderate" if n_recent >= 2 else "low")
            auto = {**base, "lthr": lthr, "source": "derived", "confidence": confidence,
                    "n": n, "n_recent": n_recent, "pct_hrmax": round(lthr / rmax, 3)}
    mv, mconf, set_on, age = _manual_lthr(db, today)
    if mv and _CONF_RANK[mconf] >= _CONF_RANK[auto["confidence"]]:
        return {**base, "n": auto["n"], "n_recent": auto["n_recent"], "lthr": mv,
                "source": "manual", "confidence": mconf, "set_on": set_on, "age_days": age,
                "alt_derived": auto["lthr"] if auto["source"] == "derived" else None,
                "pct_hrmax": round(mv / rmax, 3) if rmax else None}
    return auto


def hr_zones(db, today=None):
    """The app's OWN 5-zone HR model in bpm — the bridge until Runalyze exposes real boundaries. Anchors
    on a DATA-DERIVED LTHR (Friel %LTHR grid) when that LTHR is trustworthy (source='derived' and
    confidence ≥ moderate — see derive_lthr), else falls back to a fixed %HRmax grid (60/70/80/90, the
    values the Runalyze reconstruction already confirmed for the athlete, so the fallback is continuous with the
    chart today). PURE + token-free (derive_lthr is streamless), so it's seed-testable and det-lockable.
    Distinct from derive_hr_zones, which stays the (token-gated, slow) corroboration against Runalyze's
    own zones — this is what the app should USE, that is what checks our work.

    Returns {anchor, ref, cutoffs, zones, lthr_confidence}:
      • anchor: 'lthr' | 'hrmax' | None  (None ⇒ no robust HRmax to scale from at all)
      • ref:    the bpm the grid is scaled from (LTHR, or robust HRmax in fallback)
      • cutoffs: 4 ascending bpm boundaries (Z1/Z2 … Z4/Z5), or None
      • zones:  [(label, lo, hi)] for Z1–Z5 (lo None on Z1, hi None on Z5)
      • lthr_confidence: carried through so the caller/UI can gate how much to trust the anchor."""
    info = derive_lthr(db, today=today)
    labels = ["Z1", "Z2", "Z3", "Z4", "Z5"]
    if info.get("source") in LTHR_TRUSTED and info.get("confidence") in LTHR_MIN_CONFIDENCE:
        anchor, ref, fracs = "lthr", info["lthr"], LTHR_ZONE_FRACS
    elif info.get("hrmax"):
        anchor, ref, fracs = "hrmax", info["hrmax"], HRMAX_ZONE_FRACS
    else:
        return {"anchor": None, "ref": None, "cutoffs": None, "zones": None,
                "lthr_confidence": info.get("confidence"), "source": info.get("source")}
    cutoffs = [round(ref * f) for f in fracs]
    bounds = [None] + cutoffs + [None]
    zones = [(labels[i], bounds[i], bounds[i + 1]) for i in range(5)]
    return {"anchor": anchor, "ref": ref, "cutoffs": cutoffs, "zones": zones,
            "lthr_confidence": info.get("confidence"), "source": info.get("source")}


FINISH_HR_CAP_FRAC = 0.98  # top of a long-run finish, as a share of a MANUAL threshold heart rate (app convention)
FINISH_GUARD_MIN = 5       # opening minutes of the finish held to the marathon pace (heart rate lags at the start)


def finish_hr_band(hrz):
    """(floor, cap) bpm for a long run's finish, or None. Only a MANUAL threshold heart rate anchors
    it: a derived one reads several bpm low (SH-54), and a cap taken from it would hold the finish
    back. The floor is the marathon band's floor on the same grid; the cap sits just under the
    threshold. Pure, from a `hr_zones()` payload."""
    if not hrz or hrz.get("anchor") != "lthr" or hrz.get("source") != "manual":
        return None
    ref, cuts = hrz.get("ref"), hrz.get("cutoffs")
    if not ref or not cuts:
        return None
    return (cuts[1], round(ref * FINISH_HR_CAP_FRAC))


def finish_split(session, rep, hrz):
    """(guard_min, rest_min, floor, cap) when this rep is a long_mp's finish that runs by heart rate,
    else None: kind long_mp, rep effort work, the session has exactly one work rep, a band exists, and
    the rep is at least twice the guard long. The guard holds the opening minutes to the marathon
    pace; the rest follows heart rate up to the cap."""
    if (session or {}).get("kind") != "long_mp" or (rep or {}).get("effort") != "work":
        return None
    if sum(1 for r in session.get("reps") or [] if r.get("effort") == "work") != 1:
        return None
    band = finish_hr_band(hrz)
    minutes = (rep or {}).get("minutes") or 0
    if not band or minutes < 2 * FINISH_GUARD_MIN:
        return None
    return (FINISH_GUARD_MIN, minutes - FINISH_GUARD_MIN, band[0], band[1])


def _finish_note(session):
    """The session note with its "@ MP finish" wording replaced by "finish by heart rate", for a
    finish that runs by heart rate (a watch guide or course must not promise a pace it does not hold)."""
    note = (session or {}).get("note") or ""
    return note.replace("@ MP finish", "finish by heart rate")


def training_zones(db, today=None):
    """The 'Current zones' card payload — one table of training-INTENT rows (easy / marathon /
    threshold / interval, the vocabulary the plan prescribes in), each with its PACE window and its
    HR band, both tracking CURRENT fitness:
      • PACE (the prescription anchor, §6.3): fixed fractions of vVO2max from the CURRENT effective
        VO2max (Daniels grid); the easy bar is LT1 ≈ 80% of 5k pace (Davis) — run easy SLOWER than it.
      • HR (the monitoring cross-check): bands cut from the SAME unified hr_zones cutoffs the effort
        monitor + the activity chart band use (easy top = the Z1/Z2 boundary = the monitor's easy
        ceiling; threshold = Z4) — derived from ONE grid, so this card can't drift from the verdicts.
    The two columns are INDEPENDENT estimators of the same fitness (VDOT vs LTHR) and may visibly
    disagree under cardiac decoupling — that's surfaced by pace_hr_coherence, never averaged away
    here. Pure read; carries HR + fitness ⇒ PRIVATE (H7)."""
    snap = latest_snapshot(db)
    pz = pace_zones(snap["effective_vo2max"]) if snap else {}
    hz = hr_zones(db, today=today)
    info = derive_lthr(db, today=today)
    cut = hz.get("cutoffs")            # 4 ascending bpm boundaries (Z1/Z2 … Z4/Z5) or None
    def hr_band(i, j):                 # bpm band between cutoff i and j (None = open end)
        return {"lo": cut[i] if (cut and i is not None) else None,
                "hi": cut[j] if (cut and j is not None) else None}
    def pace(key):
        p = pz.get(key)
        return {"sec_km": p, "fmt": fmt_pace(p) if p else None}
    rows = [
        {"key": "easy", "label": "Easy / recovery", "zone_idx": 0,
         "pace_slower_than": pace("lt1"), "hr": hr_band(None, 0)},          # ≤ Z1/Z2 = monitor ceiling
        {"key": "marathon", "label": "Marathon", "zone_idx": 2,
         "pace_target": pace("marathon"), "hr": hr_band(1, 2)},             # Z3
        {"key": "threshold", "label": "Threshold", "zone_idx": 3,
         "pace_target": pace("threshold"), "hr": hr_band(2, 3)},            # Z4 (LTHR = its top)
        {"key": "interval", "label": "Interval / VO₂max", "zone_idx": 4,
         "pace_target": pace("interval"), "hr": hr_band(3, None)},          # Z5 (HR lags short reps)
    ]
    fband = finish_hr_band(hz)
    mp_fmt = pace("marathon")["fmt"]
    finish = ({"guard_min": FINISH_GUARD_MIN, "hr_lo": fband[0], "hr_cap": fband[1], "pace_fmt": mp_fmt}
              if (fband and mp_fmt) else None)     # a long run's finish by heart rate (manual LTHR only)
    return {"ok": bool(pz or cut), "rows": rows, "finish": finish,
            "pace_anchor": {"vo2max": snap["effective_vo2max"] if snap else None,
                            "p5k": pz.get("p5k"), "p5k_fmt": fmt_pace(pz.get("p5k")),
                            "lt1_5k_frac": LT1_5K_FRAC},
            "hr_anchor": {"anchor": hz.get("anchor"), "ref": hz.get("ref"),
                          "source": info.get("source"), "confidence": info.get("confidence"),
                          "age_days": info.get("age_days"), "hrmax": info.get("hrmax")}}


def derive_hr_zones(db, sample=12):
    """Reconstruct the athlete's 5 HR zones as %HRmax. Runalyze exposes the per-activity time-in-zone
    DISTRIBUTION (get_activity_details.zone_distribution_hr) but NOT the boundaries (the `sport`
    config is 403 for the personal token). So for each recent HR-rich run we find the 4 HR values
    that split its time-weighted samples to match the distribution, express them as %HRmax, and
    pool the medians. Pure read — derives nothing into the DB; the chart wiring decides what to do
    with the result. Returns cutoffs (4 ascending %HRmax) + per-run detail for eyeballing the spread."""
    rmax = _robust_hrmax(db)
    if not rmax:
        return {"ok": False, "error": "no robust HRmax yet"}
    rows = db.execute(
        "SELECT id, date FROM activities WHERE " + RUN_FAMILY_SQL + " AND hr_max IS NOT NULL AND hr_max>=? "
        "ORDER BY date DESC LIMIT ?", (int(rmax * 0.8), sample)).fetchall()
    cols = [[], [], [], []]   # one list of %HRmax estimates per boundary
    per = []
    for r in rows:
        try:
            det = mcp_call("get_activity_details", {"activity_id": int(r["id"])})
        except (RunalyzeError, requests.RequestException, KeyError, ValueError):
            continue
        act = det.get("activity", det)
        strm = act.get("streams") or {}
        hr, tim = strm.get("heart_rate") or [], strm.get("time") or []
        dist = act.get("zone_distribution_hr")
        if not dist or not hr or sum(dist) == 0:
            continue
        pairs = []   # (hr, time-weight) so a paused/variable-rate stream isn't mis-counted
        for i, h in enumerate(hr):
            if h is None:
                continue
            dt = (tim[i + 1] - tim[i]) if i + 1 < len(tim) else 1
            pairs.append((h, dt if dt and dt > 0 else 1))
        pairs.sort()
        tot = sum(w for _, w in pairs) or 1
        cuts, cc = [], 0
        for z in dist[:-1]:
            cc += z
            cuts.append(cc / 100.0)
        acc, ci, b = 0, 0, [None] * 4
        for h, w in pairs:
            acc += w
            while ci < len(cuts) and acc / tot >= cuts[ci]:
                b[ci] = h
                ci += 1
            if ci >= len(cuts):
                break
        row_pct = []
        for k in range(4):
            if b[k] and dist[k] > 0:
                pct = round(100 * b[k] / rmax)
                cols[k].append(pct)
                row_pct.append(pct)
            else:
                row_pct.append(None)
        per.append({"id": r["id"], "date": r["date"], "dist": dist, "pct": row_pct})

    def med(xs):
        xs = sorted(x for x in xs if x is not None)
        return xs[len(xs) // 2] if xs else None
    return {"ok": True, "hrmax": rmax, "labels": ["Z1/Z2", "Z2/Z3", "Z3/Z4", "Z4/Z5"],
            "cutoffs_pct": [med(c) for c in cols],
            "spread": [{"n": len(c), "min": min(c), "max": max(c)} if c else None for c in cols],
            "activities": per}


# §RD × §6m — the rep-based quality read. When a quality run's detected structure is cached, the
# monitor grades the WORK reps against the prescribed zone instead of the whole-run average (which
# blends reps with warm-up/recovery — why the old quality verdict was capped at 'low' confidence).
EFFORT_SEG_TOL = 3          # bpm tolerance around the prescribed HR band
EFFORT_SEG_PACE_TOL = 0.04  # ±4% (log) around the zone pace target when reps carry no HR
EFFORT_SEG_HR_MIN_S = 180   # reps SHORTER than this are judged on PACE even when HR exists: a
#                             short rep starts rested, HR climbs through it and PEAKS INTO the
#                             recovery (my 2026-07-05 observation — pace and HR peaks are
#                             out of phase), so a within-rep average systematically under-reads
#                             and would call every 2-min VO₂ rep 'sandbagged'. The zones card's
#                             own caveat ('Z5 — HR lags short reps'), applied to the verdict.
KIND_ZONE = {"interval": "interval", "tempo": "threshold", "long_mp": "marathon",
             "race_pace": "marathon"}  # prescription zone (race_pace: the taper's MP touch, §TT3 0.58.1)


def _seg_band(cutoffs, zone):
    """The bpm band a prescribed zone maps to on the unified hr_zones cutoffs — the SAME Z3/Z4/Z5
    rows the Current-zones card shows (training_zones), so the rep verdict can't drift from it."""
    i, j = {"marathon": (1, 2), "threshold": (2, 3), "interval": (3, None)}[zone]
    return (cutoffs[i] if i is not None else None,
            cutoffs[j] if j is not None else None)


def _work_hr_band(kind, zone, cutoffs, hz_at_run):
    """The bpm band a run's work reps are graded against. A long_mp's finish runs by heart rate when a
    manual threshold anchors one (`finish_hr_band` of the grid in force on the run's day): the band is
    that floor to that cap, not the marathon row. Every other case is the zone's row of the grid."""
    if kind == "long_mp":
        fb = finish_hr_band(hz_at_run)
        if fb:
            return fb
    return _seg_band(cutoffs, zone)


def _effort_verdict(kind, hrf, te, easy_frac=EASY_HR_FRAC, hard_frac=HARD_HR_FRAC):
    """Pure per-run verdict — HR-LED, TE corroborates (returns (verdict, confidence)). `hrf` is the
    run's avg HR as a fraction of an anchor; `easy_frac`/`hard_frac` are the ceilings ON THAT SAME
    anchor. Default anchor = %HRmax (0.78/0.85); when a derived LTHR is trustworthy the caller passes
    %LTHR fractions instead (0.90/0.95 = Friel Z2-top / Z4-start), a sharper read at the easy↔threshold
    turnpoint. For an aerobic (easy/long) session: on / hot / too_hard by fraction, confidence rising to
    'high' when a too-hard read is backed by a high Training Effect. For a quality session: 'did the athlete hits
    it' — too_easy if HR never reached the aerobic ceiling (sandbagged), else on — always LOW confidence
    (little compliant-quality data yet, and the athlete's problem is the too-hard direction). hrf None ⇒
    ('unknown','none')."""
    if hrf is None:
        return "unknown", "none"
    if kind in AEROBIC_KINDS:
        if hrf > hard_frac:
            return "too_hard", ("high" if (te or 0) >= TE_HARD_CORROBORATE else "moderate")
        if hrf > easy_frac:
            return "hot", "moderate"
        return "on", "moderate"
    return ("too_easy" if hrf < easy_frac else "on"), "low"


def _effort_verdict_pace(kind, gap_pace, zones, ceiling_key="easy_top"):
    """The PACE-based easy-discipline verdict — no heart rate. An aerobic (easy/long) run is judged on
    grade-adjusted pace vs the pace zones: 'on' at/slower than the easy ceiling (a 3% grace for GPS/grade
    noise), 'too_hard' faster than marathon pace, 'hot' between. A quality run isn't pace-judged here — the
    honest 'did the athlete hits it' read needs HR — so it's 'unknown' (excluded). gap_pace/zones are sec/km; larger
    = slower. `ceiling_key` selects the easy bar: 'easy_top' (the conservative public ceiling) or 'lt1' (the
    §3.4 fitness-tracking LT1 = Davis's aerobic-threshold easy bar; used as the private moving anchor)."""
    easy_ceiling = (zones or {}).get(ceiling_key) or (zones or {}).get("easy_top")
    if not gap_pace or not easy_ceiling or kind not in AEROBIC_KINDS:
        return "unknown"
    if gap_pace >= easy_ceiling * (1 - EASY_PACE_GRACE):
        return "on"
    mp = zones.get("marathon")
    if mp and gap_pace < mp:
        return "too_hard"
    return "hot"


def _sj_group_for(db, aid):
    """§SJ — the group containing activity `aid` (list of rows, time-ordered), or None when it is a
    plain singleton / unknown id. Owned rows only — an ignored part has left its group."""
    row = db.execute("SELECT date FROM activities WHERE id=?", (aid,)).fetchone()
    if not row or not row["date"]:
        return None
    drop = dropped_ids(db)
    rows = [r for r in db.execute(
        "SELECT id, date, date_time, distance, duration, elapsed_time FROM activities "
        "WHERE date=? AND " + RUN_FAMILY_SQL, (row["date"],)).fetchall()
        if r["id"] not in drop and r["distance"]]
    for g in _session_groups(rows):
        if len(g) > 1 and any(r["id"] == aid for r in g):
            return g
    return None


SJ_KIND_PRIORITY = ("interval", "tempo", "long_mp", "strides", "long", "easy")   # §SJ composite kind


def _sj_composite(db, group, fetch=True):
    """§SJ — the 1+1 composite read, assembled at VIEW time from the parts' own §RD reads (the
    per-activity structcache stays the storage; nothing composite is persisted). kind = the
    highest-priority part read, summary = part summaries joined in time order, strides/n_work
    summed; the per-part reads ride along under `parts` so the UI can show the seam. Parts read
    under the relaxed SJ_PART_MIN_S floor — the group is their context. None until at least one
    part has a readable structure."""
    parts, kinds = [], []
    strides = n_work = 0
    for p in group:
        st, _e = _structure_cached(db, p["id"], date_iso=p["date"], fetch=fetch,
                                   min_s=SJ_PART_MIN_S)
        read = st if st else {"ok": False, "reason": "not classified yet"}
        parts.append({"id": p["id"], "km": round(p["distance"] or 0, 2),
                      "min": round((p["duration"] or 0) / 60), "read": read})
        if read.get("ok"):
            kinds.append(read["kind"])
            strides += read.get("strides") or 0
            n_work += read.get("n_work") or 0
    oks = [e["read"] for e in parts if e["read"].get("ok")]
    if not oks:
        return None
    kind = next((k for k in SJ_KIND_PRIORITY if k in kinds), "easy")
    labels = [r.get("kind_label") or "" for r in oks]
    kind_label = labels[0] + "".join(f" + {l.lower()}" for l in labels[1:] if l)
    return {"v": STRUCT_VERSION, "ok": True, "composite": True, "n_parts": len(parts),
            "kind": kind, "kind_label": kind_label,
            "summary": " · then ".join(r["summary"] for r in oks),
            "strides": strides, "n_work": n_work,
            "confidence": "rough" if any(r.get("confidence") == "rough" for r in oks) else "good",
            "km": round(sum(e["km"] for e in parts), 1), "parts": parts}


def _sq_read(db, reps, n, sets, pace, date_iso):
    """§SQ — the strides EXECUTION read: how many vs prescribed, the strides-only pace, and HR as
    RESPONSE — the post-stride peak (a 15–20s stride's cardiac peak lands in the recovery: the
    §RD HR-lag rule, so HR is never the effort verdict; pace is the trick) and the recovery floor
    between reps (a creeping floor = rest ran short). Count verdict vs the prescribed set band:
    `strides: S` prescribes S sets of 4–6. Display/verdict only — no training lever consumes this."""
    out = {"n": n, "sets": sets, "pace": pace}
    # §PRO12 — resolved across plan history, so a road that has moved past this date still knows
    # what it prescribed (the latest road alone silently drops the count verdict).
    laid = _laid_sessions(db, date_iso, (_date(date_iso) + timedelta(days=1)).isoformat())
    presc = int(laid[date_iso]["strides"]) if laid.get(date_iso, {}).get("strides") else None
    if presc:
        lo, hi = 4 * presc, 6 * presc
        out["prescribed"] = [lo, hi]
        out["count_verdict"] = "on" if lo <= n <= hi else ("short" if n < lo else "over")
    peaks = [r["hr_peak"] for r in reps if r.get("hr_peak")]
    floors = [r["hr_rec"] for r in reps if r.get("hr_rec")]
    if peaks:
        out["hr_peak_first"], out["hr_peak_last"] = peaks[0], peaks[-1]
    if floors:
        out["hr_floor_first"], out["hr_floor_last"] = floors[0], floors[-1]
        out["recovered"] = (floors[-1] - floors[0]) <= 10
    bits = [f"{n}× strides" + (f" ({'+'.join(map(str, sets))})" if len(sets) > 1 else "")
            + (f" @{fmt_pace(pace)}/km" if pace else "")]
    if out.get("prescribed"):
        lo, hi = out["prescribed"]
        bits.append({"on": f"count on target ({lo}–{hi})",
                     "short": f"{n} of {lo}–{hi} prescribed",
                     "over": f"{n} vs {lo}–{hi} prescribed"}[out["count_verdict"]])
    if peaks:
        bits.append(f"HR peaks {peaks[0]}→{peaks[-1]}")
    if floors:
        bits.append(f"recovery floor {floors[0]}→{floors[-1]}"
                    + ("" if out.get("recovered", True) else " — creeping, rest ran short"))
    out["line"] = " · ".join(bits)
    return out


def _strip_structure_hr(st):
    """§H7 — remove every HR field from a structure read (segments, §SQ stride_reps + narrative),
    recursing into §SJ composite parts. The pace-based label is as public as pace; HR is not."""
    if not st:
        return st
    out = {**st}
    if out.get("segments"):
        out["segments"] = [{k: v for k, v in s.items() if k != "hr"} for s in out["segments"]]
    if out.get("stride_reps"):
        out["stride_reps"] = [{k: v for k, v in r.items() if not k.startswith("hr")}
                              for r in out["stride_reps"]]
    if out.get("sq"):
        sq = {k: v for k, v in out["sq"].items() if not k.startswith("hr") and k != "recovered"}
        if sq.get("line"):
            sq["line"] = " · ".join(b for b in sq["line"].split(" · ")
                                    if not b.startswith(("HR peaks", "recovery floor")))
        out["sq"] = sq
    if out.get("parts"):
        out["parts"] = [{**e, "read": _strip_structure_hr(e.get("read"))} for e in out["parts"]]
    return out


def _match_prescriptions(run_dates, prescribed, match_days=EFFORT_MATCH_DAYS):
    """Assign each run the kind of the plan session it belongs to (§6m). The runner doesn't always run a
    session on its prescribed calendar day — they anticipate or postpone by a day or two. Exact-date logic
    mis-reads that: an anticipated tempo lands on a rest day, defaults to 'easy', and gets flagged 'hot'
    against the wrong band, while its real prescription shows as a silent miss. So:
      • an exact-date prescription always wins (unambiguous — the runner kept the calendar);
      • a run on a day with NO prescription adopts the NEAREST still-unclaimed session within ±match_days
        (the same nearest-match posture §6s uses for race day);
      • each prescription is claimed by at most ONE run (closest wins, deterministic tie-break), so two
        runs can't both inherit one session and a moved session is matched once;
      • a run with nothing in range falls back to 'easy' (the polarized default).
    A REST day is not a session and is dropped before any of this. It was being claimed like one, so
    a run taken on a rest day inherited kind 'rest' and graded `too_easy` — a sentence that makes no
    sense about a run (it was never asked for, so it cannot have been run too gently), and it also
    consumed the slot, distorting the nearest-match for its neighbours. Dropped, such a run falls to
    the 'easy' default and is judged on the easy bar: the standard it WOULD have been held to had it
    been prescribed, which is the honest comparison for an unasked-for extra run.

    Pure function over date strings → list of kinds aligned to `run_dates` (for testability)."""
    from datetime import date as _date
    out = [None] * len(run_dates)
    prescribed = [(pd, pk) for pd, pk in prescribed if pk not in NON_SESSION_KINDS]
    by_date = {}
    for i, (pd, pk) in enumerate(prescribed):
        by_date.setdefault(pd, []).append(i)
    consumed = set()
    for ri, rd in enumerate(run_dates):                 # pass 1 — exact-date matches consume their session
        free = [pi for pi in by_date.get(rd, []) if pi not in consumed]
        if free:
            out[ri] = prescribed[free[0]][1]
            consumed.add(free[0])
    pairs = []                                          # pass 2 — nearest match for runs on unprescribed days
    for ri, rd in enumerate(run_dates):
        if out[ri] is not None:
            continue
        rdd = _date.fromisoformat(rd)                   # hoisted — constant across the inner loop
        for pi, (pd, pk) in enumerate(prescribed):
            if pi in consumed:
                continue
            dist = abs((rdd - _date.fromisoformat(pd)).days)
            if dist <= match_days:
                pairs.append((dist, pd, ri, pi))
    pairs.sort()                                        # closest first; ISO date + indices = deterministic
    for dist, pd, ri, pi in pairs:
        if out[ri] is not None or pi in consumed:
            continue
        out[ri] = prescribed[pi][1]
        consumed.add(pi)
    return [k or "easy" for k in out]


def effort_discipline(db, window_days=EFFORT_WINDOW_DAYS, public=False):
    """Per-run effort vs prescription over the recent window (§6m). Each run's prescribed kind comes
    from the saved plan (frozen past weeks included); an unplanned run defaults to 'easy' (the
    polarized expectation), and the easy-discipline SCORE is the headline (the athlete's easy days run hard).

    PRIVATE (default): the HR-led read — HR fraction gates, Training Effect corroborates, GAP is a
    terrain-fair pace, subjective_feeling + decoupling as context.
    PUBLIC (`public=True`, the read-only showcase): SANITIZED — no heart rate, TE, or feeling reach the
    open box (the same posture that drops per-run HR from the activity payload, §H7). Runs are judged on
    grade-adjusted PACE vs the easy-pace ceiling instead; the score is the public, conservative read."""
    from datetime import timedelta
    hrmax = None if public else _robust_hrmax(db)
    # Anchor the easy/hard ceilings on a DERIVED LTHR when it's trustworthy (sharper at the
    # easy↔threshold turnpoint); otherwise fall back byte-for-byte to today's %HRmax read.
    lthr_info = None if public else derive_lthr(db)
    use_lthr = bool(lthr_info and lthr_info.get("source") in LTHR_TRUSTED
                    and lthr_info.get("confidence") in LTHR_MIN_CONFIDENCE)
    hz_full = None if public else hr_zones(db)
    hz_cut = (hz_full or {}).get("cutoffs")           # §RD — rep-band grid
    snap = latest_snapshot(db)
    zones = pace_zones(snap["effective_vo2max"]) if snap else {}
    since = (datetime.now().date() - timedelta(days=window_days)).isoformat()
    drop = dropped_ids(db)
    # §PRO12 — across PLAN HISTORY, not the latest road: a road that has advanced past these dates
    # (a re-base re-anchor) would otherwise hide the very quality sessions this monitor must exclude
    # from the easy score, re-grading them against the easy bar.
    prescribed = [(d, s["kind"]) for d, s in _laid_sessions(db, since).items() if s.get("kind")]
    rows = [r for r in db.execute(
        "SELECT id, date, date_time, distance, duration, elapsed_time, hr_avg, raw FROM activities "
        "WHERE " + RUN_FAMILY_SQL + " AND date>=? ORDER BY date DESC", (since,)).fetchall()
        if not (r["id"] in drop or not r["distance"])]
    # §SJ — group deliberately-split recordings into logical sessions BEFORE matching: two same-day
    # parts used to fight over the day's prescription, the loser "rescheduling" onto a neighbouring
    # day's quality session (the Wed-steal), and the ≥2 km junk floor now tests the SESSION, not the
    # part — a 1.5 km strides part is the analysable half of a 1+1, not noise.
    groups = [g for g in _session_groups(rows)
              if sum((p["distance"] or 0) for p in g) >= 2]
    groups.sort(key=lambda g: g[0]["date"], reverse=True)      # the panel's date-DESC order
    matched = _match_prescriptions([g[0]["date"] for g in groups], prescribed)
    runs = []
    for g, kind in zip(groups, matched):
        r = g[0]
        km_total = sum((p["distance"] or 0) for p in g)
        if len(g) == 1:
            raw = json.loads(r["raw"] or "{}")
            gap = raw.get("gap")                          # Runalyze grade-adjusted speed (km/h)
            gap_pace = (round(3600.0 / gap) if gap else
                        (round(r["duration"] / r["distance"]) if r["duration"] else None))
            hr_avg = r["hr_avg"]
        else:
            # §SJ multi-part: the easy-discipline verdict judges the session's aerobic BODY —
            # duration-weighted HR/GAP over the parts whose cached read is easy/long. The strides/
            # quality part's numbers stay out of the easy read (the entire point of the athlete's
            # split-recording workflow); its reps are graded by the per-rep read below. Preference
            # order read-aerobic → unread → all: a still-unclassified addendum must not tilt the
            # verdict while a read body exists (it converges to exclusion once read anyway).
            parts = []
            for p in g:
                st, _e = _structure_cached(db, p["id"], fetch=False, stale_ok=False)   # §RD9b
                parts.append((p, st.get("kind") if (st and st.get("ok")) else None))
            body = ([p for p, pk in parts if pk in AEROBIC_KINDS]
                    or [p for p, pk in parts if pk is None] or [p for p, _ in parts])
            r = max(body, key=lambda p: p["duration"] or 0)   # context (TE/feeling) from the body
            hrs = [(p["hr_avg"], p["duration"] or 0) for p in body if p["hr_avg"]]
            hr_avg = round(sum(h * w for h, w in hrs) / sum(w for _, w in hrs)) if hrs else None

            def _part_pace(p):
                pg = json.loads(p["raw"] or "{}").get("gap")
                return ((3600.0 / pg) if pg else
                        ((p["duration"] / p["distance"]) if p["duration"] and p["distance"] else None))
            pp = [(v, p["duration"] or 0) for p in body for v in [_part_pace(p)] if v]
            gap_pace = round(sum(v * w for v, w in pp) / sum(w for _, w in pp)) if pp else None
            raw = json.loads(r["raw"] or "{}")
        if public:
            if not gap_pace:                              # pace-judged → needs a pace
                continue
            row_pub = {"date": g[0]["date"], "km": round(km_total, 1), "kind": kind,
                       "gap_pace": gap_pace, "verdict": _effort_verdict_pace(kind, gap_pace, zones)}
            if len(g) > 1:
                row_pub["joined"] = len(g)
            runs.append(row_pub)
        else:
            if not hr_avg:                                # HR-judged → needs HR
                continue
            te = raw.get("fit_training_effect")
            # §3.4 verdict switch — the PACE-vs-LT1 cross-check on the MOVING, fitness-tracking LT1 bar
            # (the §6.3 anchor), computed for every run so the monitor visibly reads against LT1, not a
            # fixed %HRmax. HR stays the PRIMARY easiness truth WHERE a trustworthy (moving) LTHR exists —
            # the athlete's own data shows HR is the honest read of easiness (low HR = easy whatever the pace) and a
            # naive flip to pace-primary would over-police a detrained rebuild (the reconciled §3.4 finding).
            pace_verdict = _effort_verdict_pace(kind, gap_pace, zones, ceiling_key="lt1")
            if use_lthr:                                  # HR-led on the MOVING LTHR (Friel %LTHR ceilings)
                verdict, conf = _effort_verdict(kind, hr_avg / lthr_info["lthr"], te,
                                                LTHR_EASY_FRAC, LTHR_HARD_FRAC)
            elif pace_verdict != "unknown":               # no trustworthy LTHR ⇒ the moving pace-LT1 bar
                verdict, conf = pace_verdict, "moderate"   #   (RETIRES the fixed %HRmax fallback, §3.4)
                # SAFETY CATCH (§3.4 fix 2026-07-01) — pace-easy can NEVER override a genuine HR redline.
                # Mild cardiac decoupling (easy pace, HR merely elevated 78–85%) is deliberately NOT policed
                # — the reconciled finding, and why HR isn't primary here. But an easy-PACED run whose HR sat
                # at THRESHOLD+ effort (≥ the hard bar) was hard on the honest axis (TRIMP already scores it
                # so), so it can't read easy/hot — else the monitor tells a detrained returner the athlete's redline was
                # fine. Retiring the fixed %HRmax bar dropped this catch; restore it as a one-way escalation.
                if hrmax and verdict in ("too_easy", "on", "hot") and hr_avg / hrmax >= HARD_HR_FRAC:
                    verdict, conf = "too_hard", "moderate"
            else:                                         # no pace either ⇒ last-resort %HRmax cross-check
                hrf = (hr_avg / hrmax) if hrmax else None
                verdict, conf = _effort_verdict(kind, hrf, te)
            # §RD — per-rep quality read: with the detected structure cached (sync/tile already
            # classified it — CACHED-ONLY here, a panel load never fans out into stream fetches),
            # grade the work reps against the prescribed zone. HR-led on the unified hr_zones grid;
            # pace vs the zone target when the segments carry no HR. Replaces the whole-run 'low'
            # read with a 'moderate' one that actually isolates the reps.
            seg = None
            if kind not in AEROBIC_KINDS:
                works = []                                # §SJ — reps live in whichever PART ran them
                for p in g:
                    stp, _e = _structure_cached(db, p["id"], fetch=False, stale_ok=False)   # §RD9b
                    if stp and stp.get("ok"):
                        works += [s for s in stp.get("segments", []) if s.get("role") == "work"]
                if works:
                    zone = KIND_ZONE.get(kind, "threshold")
                    wsec = sum(s["sec"] for s in works)
                    wpace = round(sum(s["pace"] * s["sec"] for s in works) / wsec)
                    whr_s = [s for s in works if s.get("hr")]
                    v2 = whr = None
                    if whr_s:                                 # reported either way (context)
                        whr = sum(s["hr"] * s["sec"] for s in whr_s) / sum(s["sec"] for s in whr_s)
                    # HR judges only reps long enough for HR to be IN PHASE: a short rep starts
                    # rested and its HR peak lands in the recovery, so the within-rep average
                    # under-reads — short reps are judged on pace (EFFORT_SEG_HR_MIN_S).
                    finish_cap = None
                    if whr and hz_cut and wsec / len(works) >= EFFORT_SEG_HR_MIN_S:
                        hz_run = None
                        if kind == "long_mp":             # judged by the threshold in force that day
                            hz_run = hr_zones(db, today=datetime.fromisoformat(g[0]["date"][:10]).date())
                        lo, hi = _work_hr_band(kind, zone, hz_cut, hz_run)
                        finish_cap = hi if (kind == "long_mp" and finish_hr_band(hz_run)) else None
                        v2 = ("too_easy" if (lo and whr < lo - EFFORT_SEG_TOL) else
                              "too_hard" if (hi and whr > hi + EFFORT_SEG_TOL) else "on")
                    elif zones.get(zone):
                        dev = math.log(wpace / zones[zone])
                        v2 = ("on" if abs(dev) <= EFFORT_SEG_PACE_TOL else
                              "too_easy" if dev > 0 else "too_hard")
                    if v2:
                        verdict, conf = v2, "moderate"
                        seg = {"n_work": len(works), "work_hr": round(whr) if whr else None,
                               "work_pace": fmt_pace(wpace), "zone": zone}
                        if finish_cap:
                            seg["finish_cap"] = finish_cap
            row_out = {"date": g[0]["date"], "km": round(km_total, 1), "kind": kind,
                       "hr_avg": hr_avg,
                       "hr_pct": round(hr_avg / hrmax * 100) if hrmax else None,
                       "gap_pace": gap_pace, "te": te, "feeling": raw.get("subjective_feeling"),
                       "decoupling": decoupling_pct(raw.get("aerobic_decoupling_pace"), raw.get("created_at")),    # context only; percent
                       "verdict": verdict, "confidence": conf, "pace_verdict": pace_verdict}
            if len(g) > 1:                                # §SJ — surface the join (UI chip + honesty)
                row_out["joined"] = len(g)
            if seg:
                row_out["seg_read"] = True
                row_out["seg"] = seg
            runs.append(row_out)
    aerobic = [x for x in runs if x["kind"] in AEROBIC_KINDS]
    quality = [x for x in runs if x["kind"] not in AEROBIC_KINDS]
    on = sum(1 for x in aerobic if x["verdict"] == "on")
    out = {
        "window_days": window_days, "public": public,
        "easy_score": round(100 * on / len(aerobic)) if aerobic else None,
        "easy_counts": {"judged": len(aerobic), "on": on,
                        "hot": sum(1 for x in aerobic if x["verdict"] == "hot"),
                        "too_hard": sum(1 for x in aerobic if x["verdict"] == "too_hard")},
        "quality_counts": {"judged": len(quality),
                           "too_easy": sum(1 for x in quality if x["verdict"] == "too_easy")},
        "runs": runs,
    }
    if public:
        out["easy_pace_ceiling"] = fmt_pace(zones["easy_top"]) if zones.get("easy_top") else None
    else:
        out["hrmax"] = hrmax
        if use_lthr:
            out["anchor"] = "lthr"
            out["lthr"] = lthr_info["lthr"]
            out["lthr_confidence"] = lthr_info["confidence"]
            out["easy_hr_ceiling"] = round(LTHR_EASY_FRAC * lthr_info["lthr"])
        elif zones.get("lt1"):
            # §3.4 verdict switch — no trustworthy LTHR but a VO2max snapshot exists ⇒ the PRIMARY easy bar
            # is the moving pace-LT1 (Davis), NOT the old fixed %HRmax; %HRmax is kept as a context cross-check.
            out["anchor"] = "lt1_pace"
            out["easy_pace_ceiling"] = fmt_pace(zones["lt1"])
            out["easy_hr_ceiling"] = round(EASY_HR_FRAC * hrmax) if hrmax else None
        else:
            # last resort: no trustworthy LTHR AND no VO2max snapshot for a pace bar ⇒ the %HRmax read
            out["anchor"] = "hrmax"
            out["easy_hr_ceiling"] = round(EASY_HR_FRAC * hrmax) if hrmax else None
        # §3.4 — the moving, PACE-anchored LT1 the easy bar sits under (Davis; HR above is the cross-check).
        out["lt1"] = lt1(db)
    return out


PACE_HR_OVER_FRAC = 0.5     # ≥ this share of easy-PACED runs landing over the easy HR ceiling ⇒ the
#                             two models disagree (the athlete's easy pace is ahead of the athlete's aerobic fitness)
PACE_HR_MIN_RUNS = 3        # need at least this many easy-paced runs with HR to judge coherence


def pace_hr_coherence(db, window_days=EFFORT_WINDOW_DAYS):
    """Cross-check the app's TWO intensity models for internal consistency — the seam the engine never
    closed. The plan PRESCRIBES effort as pace (VO2max → Daniels VDOT); the monitor JUDGES it by HR
    (LTHR-anchored, %HRmax fallback). They're independent fitness estimates that SHOULD agree: running at
    the easy-pace ceiling should keep HR under the easy-HR ceiling. They diverge most under cardiac
    decoupling — a detrained athlete's given easy pace drives a HIGHER HR than VDOT predicts — i.e. the
    divergence is largest exactly for the post-illness restart this app serves.

    This SURFACES the divergence as a diagnostic; it does NOT touch the prescription (feeding it back into
    the engine would be a separate, deliberate slice). Pure read, private (uses HR). Returns:
      {ok, verdict, n_easy_paced, n_hr_over, frac_over, easy_pace_ceiling, easy_hr_ceiling, anchor, note}
      verdict: 'coherent' | 'pace_ahead_of_hr' | 'insufficient' | 'no_model'."""
    from datetime import timedelta
    snap = latest_snapshot(db)
    zones = pace_zones(snap["effective_vo2max"]) if snap else {}
    easy_top = zones.get("easy_top")                       # sec/km (larger = slower)
    lthr_info = derive_lthr(db)
    use_lthr = (lthr_info.get("source") in LTHR_TRUSTED and lthr_info.get("confidence") in LTHR_MIN_CONFIDENCE)
    hrmax = _robust_hrmax(db)
    if use_lthr:
        easy_hr_ceiling, anchor = round(LTHR_EASY_FRAC * lthr_info["lthr"]), "lthr"
    elif hrmax:
        easy_hr_ceiling, anchor = round(EASY_HR_FRAC * hrmax), "hrmax"
    else:
        easy_hr_ceiling, anchor = None, None
    if not easy_top or not easy_hr_ceiling:
        return {"ok": False, "verdict": "no_model", "easy_pace_ceiling": easy_top,
                "easy_hr_ceiling": easy_hr_ceiling, "anchor": anchor,
                "note": "need both a pace zone (VO2max snapshot) and an HR ceiling"}
    since = (datetime.now().date() - timedelta(days=window_days)).isoformat()
    drop = dropped_ids(db)
    rows = [r for r in db.execute(
        "SELECT id, date, distance, duration, hr_avg, raw FROM activities WHERE " + RUN_FAMILY_SQL +
        " AND date>=? AND hr_avg IS NOT NULL ORDER BY date DESC", (since,)).fetchall()
        if not (r["id"] in drop or not r["distance"] or r["distance"] < 2)]
    n_easy_paced = n_hr_over = 0
    for r in rows:
        raw = json.loads(r["raw"] or "{}")
        gap = raw.get("gap")                              # grade-adjusted speed (km/h), terrain-fair
        gap_pace = (round(3600.0 / gap) if gap else
                    (round(r["duration"] / r["distance"]) if r["duration"] else None))
        if not gap_pace:
            continue
        if gap_pace >= easy_top * (1 - EASY_PACE_GRACE):  # ran AT or slower than the easy-pace ceiling
            n_easy_paced += 1
            if r["hr_avg"] > easy_hr_ceiling:
                n_hr_over += 1
    frac_over = round(n_hr_over / n_easy_paced, 2) if n_easy_paced else None
    if n_easy_paced < PACE_HR_MIN_RUNS:
        verdict = "insufficient"
    elif frac_over >= PACE_HR_OVER_FRAC:
        verdict = "pace_ahead_of_hr"
    else:
        verdict = "coherent"
    note = {
        "coherent": "Easy pace keeps HR under the easy ceiling — the pace and HR models agree.",
        "pace_ahead_of_hr": "Easy-paced runs are landing above the easy HR ceiling: your easy pace is ahead "
                            "of your current aerobic fitness (cardiac decoupling). Trust HR on easy days.",
        "insufficient": "Not enough easy-paced runs with HR in the window to judge coherence.",
    }[verdict]
    return {"ok": True, "verdict": verdict, "n_easy_paced": n_easy_paced, "n_hr_over": n_hr_over,
            "frac_over": frac_over, "easy_pace_ceiling": easy_top, "easy_hr_ceiling": easy_hr_ceiling,
            "anchor": anchor, "note": note}


def lt1(db, today=None):
    """§3.4 (ENGINE_SCIENCE.md §3.4) — the fitness-tracking LT1 (aerobic threshold): the PACE-anchored easy
    bar, per the §6.3 decision that pace is the intensity anchor and HR the cross-check. Davis: LT1 ≈ 80% of
    5k pace, and easy runs must sit BELOW LT1. Two anchors, reconciled:
      • PACE (primary): LT1 velocity = LT1_5K_FRAC × (V5K_VVO2MAX_FRAC × vVO2max), off the CURRENT effective
        VO2max — so the bar MOVES with fitness (a detrained rebuild gets a SLOWER LT1, never a stale fast one).
      • HR (cross-check): the derived-LTHR easy ceiling (LTHR_EASY_FRAC × LTHR) when LTHR is trustworthy.
    Also flags DETRAINED (pace ahead of HR — cardiac decoupling): on a rebuild the user's easy runs sit a touch above
    LT1, which is NORMAL and self-corrects, so we DON'T over-police it (the reconciled §3.4 finding — trust
    HR/effort on easy days then). Read-only; carries HR ⇒ PRIVATE. Does NOT change any prescription or the
    effort verdict — it's the surfaced, moving easy-bar reference the monitor reads against."""
    snap = latest_snapshot(db)
    zones = pace_zones(snap["effective_vo2max"]) if snap else {}
    lt1_pace, p5k = zones.get("lt1"), zones.get("p5k")     # sec/km (larger = slower; easy sits BELOW LT1)
    info = derive_lthr(db, today=today)
    use_lthr = info.get("source") in LTHR_TRUSTED and info.get("confidence") in LTHR_MIN_CONFIDENCE
    hr_ceiling = round(LTHR_EASY_FRAC * info["lthr"]) if (use_lthr and info.get("lthr")) else None
    coh = pace_hr_coherence(db)                            # the existing pace-vs-HR consistency diagnostic
    detrained = coh.get("verdict") == "pace_ahead_of_hr"
    if not lt1_pace:
        return {"ok": False, "reason": "no VO2max snapshot to derive an LT1 pace",
                "hr_easy_ceiling": hr_ceiling}
    note = ("LT1 (aerobic threshold) is your easy-day ceiling — keep easy runs SLOWER than this. It's "
            "≈80% of your 5k pace and tracks your current fitness; HR is the cross-check.")
    if detrained:
        note += (" Right now your easy pace is a touch faster than LT1 for the heart rate it costs (cardiac "
                 "decoupling during the rebuild) — normal, and it self-corrects as fitness returns, so trust "
                 "HR/effort on easy days; we don't police easy pace here.")
    return {
        "ok": True,
        "lt1_pace": lt1_pace, "lt1_pace_fmt": fmt_pace(lt1_pace),
        "p5k_pace": p5k, "p5k_pace_fmt": fmt_pace(p5k), "lt1_5k_frac": LT1_5K_FRAC,
        "vo2max": snap["effective_vo2max"] if snap else None,
        "hr": {"anchor": ("lthr" if use_lthr else None), "easy_ceiling": hr_ceiling,
               "lthr": info.get("lthr") if use_lthr else None, "confidence": info.get("confidence"),
               "source": info.get("source"), "age_days": info.get("age_days")},
        "agreement": coh.get("verdict"), "detrained": detrained, "note": note,
        "tt_offer": lthr_tt_offer(db, today=today, _lthr_info=info),
    }


def lthr_tt_offer(db, today=None, _lthr_info=None):
    """§HR slice #2, guardrail #1 — may the app SUGGEST the 30-min LTHR field test? A TT is a
    near-maximal effort; the whole safety arch (readiness gate, conservative restart) exists because
    of a real exertional event, so the suggestion is gated on EVERY clearance holding:
      • the regime is ASSERTIVE (fitness established — never prompt a max test during the restart;
        read from the STORED plan, the regime the dashboard actually shows);
      • no active medical hold, and the latest check-in is clean (no stop-symptom, not heavy);
      • the current threshold anchor is actually improvable (confidence below high).
    Pure read; returns {offer, held_because, confidence, source}. `held_because` names every failed
    clearance so the UI/manual can say WHY it isn't being offered (never a silent gate)."""
    info = _lthr_info or derive_lthr(db, today=today)
    held = []
    if info.get("confidence") == "high":
        held.append("threshold anchor is already high-confidence")
    try:
        row = db.execute("SELECT plan FROM plans ORDER BY created_at DESC LIMIT 1").fetchone()
        mode = ((json.loads(row["plan"]) or {}).get("regime") or {}).get("mode") if row else None
    except (sqlite3.OperationalError, ValueError, TypeError):
        mode = None
    if mode != "assertive":
        held.append("regime is conservative — no max-effort test during the restart")
    try:
        if active_medical_halt(db):
            held.append("medical hold in force")
        rd = db.execute("SELECT energy, stop_symptom FROM readiness ORDER BY date DESC LIMIT 1").fetchone()
        if rd and (rd["stop_symptom"] or rd["energy"] == "heavy"):
            held.append("readiness is not green")
    except sqlite3.OperationalError:
        held.append("readiness unknown")
    return {"offer": not held, "held_because": held or None,
            "confidence": info.get("confidence"), "source": info.get("source")}


# ── Per-run metrics table + self-re-running analysis (the feel/heat/load data foundation) ────────
# The `run_metrics` VIEW (see RUN_METRICS_VIEW) is the queryable per-run table. These read it and run
# the same deep-dive that produced the design direction, so the findings refresh as data accrues. The
# honest result on the current data: ACCUMULATED FATIGUE (ATL/ACWR), not heat, is the dominant
# correlate of efficiency — and the day-to-day swing at FIXED temperature already exceeds a clean 5°
# heat step, so heat can't yet be isolated. We surface that, we don't bake a noisy coefficient into a
# feature: the robust signal is the same-route paired contrast, the rho's stay flagged as exploratory.

def run_metrics(db, route_id=None, days=None, limit=None, with_projection=True):
    """Rows from the run_metrics view (newest first), optionally filtered to one recurring route, a
    recency window, and/or a row cap. Pure read; HR/health-derived → callers must keep it private.

    with_projection (default on) backfills ctl_proj/atl_proj/acwr_proj from the projector's
    reconstructed EWMA curve (reconstruct_history) — modeled, NOT Runalyze's authoritative values, but
    available for EVERY run instead of only the ~7 days shape_snapshots covers (Runalyze's API exposes
    only TODAY's shape; there's no history endpoint). The projector is validated against Runalyze by
    det/projector-validation. Computed on the fly (never materialised) so it can't drift from activities."""
    sql = "SELECT * FROM run_metrics"
    where, args = [], []
    if route_id is not None:
        where.append("route_id = ?"); args.append(route_id)
    if days is not None:
        from datetime import timedelta
        since = (datetime.now().date() - timedelta(days=int(days))).isoformat()
        where.append("date >= ?"); args.append(since)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY date DESC"
    if limit is not None:
        sql += " LIMIT ?"; args.append(int(limit))
    rows = [dict(r) for r in db.execute(sql, args).fetchall()]
    for r in rows:                       # decoupling is PERCENT from here on (Runalyze changed units, see decoupling_pct)
        r["decoupling"] = decoupling_pct(r["decoupling"], r.pop("raw_created_at", None))
    if with_projection and rows:
        proj = {h["date"]: h for h in reconstruct_history(db)}     # one reconstruction, keyed by date
        for r in rows:
            h = proj.get(r["date"])
            ctl = round(h["ctl"], 1) if h else None
            atl = round(h["atl"], 1) if h else None
            r["ctl_proj"] = ctl
            r["atl_proj"] = atl
            r["acwr_proj"] = round(atl / ctl, 2) if (ctl and atl is not None) else None
    return rows


def _spearman(pairs):
    """Spearman rho on a list of (x, y) with Nones already dropped. None if n<4 or no variance."""
    import math
    n = len(pairs)
    if n < 4:
        return None
    def ranks(vals):
        order = sorted(range(len(vals)), key=lambda i: vals[i])
        r = [0.0] * len(vals)
        i = 0
        while i < len(vals):
            j = i
            while j + 1 < len(vals) and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            avg = (i + j) / 2 + 1
            for k in range(i, j + 1):
                r[order[k]] = avg
            i = j + 1
        return r
    xr, yr = ranks([p[0] for p in pairs]), ranks([p[1] for p in pairs])
    mx, my = sum(xr) / n, sum(yr) / n
    num = sum((a - mx) * (b - my) for a, b in zip(xr, yr))
    den = math.sqrt(sum((a - mx) ** 2 for a in xr) * sum((b - my) ** 2 for b in yr))
    return round(num / den, 2) if den else None


def run_metrics_analysis(db):
    """Re-run the feel/heat/load deep-dive on whatever data exists now. Two tiers, by trustworthiness:
      • same_route_pairs — the ROBUST signal: consecutive runs on one recurring route (terrain held), with
        the Δtemp / Δhr_cost / Δatl / Δfeel between them. A heat effect is only real if it exceeds the
        Δhr_cost seen between SAME-temperature pairs (the noise floor).
      • exploratory_rho — Spearman of hr_cost vs candidate drivers. EXPLORATORY only: observational,
        season×fitness×temperature confounded. Association, never causation. Carried with that caveat.
    Fatigue (ATL/ACWR) uses the PROJECTOR-reconstructed columns (atl_proj/acwr_proj) so the correlation
    spans the FULL history (~1000 runs), not the ~7 days of Runalyze snapshots — modeled but validated.
    Returns the caveats inline so no consumer can read a coefficient as settled."""
    rows = run_metrics(db, with_projection=True)             # newest first, fatigue backfilled
    by_route = {}
    for r in rows:
        if r.get("route_id") is not None:
            by_route.setdefault(r["route_id"], []).append(r)

    def _d(a, b, k):                                          # b is earlier, a later (chronological Δ)
        if a.get(k) is None or b.get(k) is None:
            return None
        return round(a[k] - b[k], 2)

    from datetime import date as _date
    def _days(a, b):
        try:
            return (_date.fromisoformat(a) - _date.fromisoformat(b)).days
        except (ValueError, TypeError):
            return None
    pairs = []
    for rid, rs in by_route.items():
        rs = sorted(rs, key=lambda x: x["date"])             # chronological
        for earlier, later in zip(rs, rs[1:]):
            if later.get("hr_cost") is None or earlier.get("hr_cost") is None:
                continue
            pairs.append({
                "route_id": rid, "from": earlier["date"], "to": later["date"],
                "gap_days": _days(later["date"], earlier["date"]),   # a wide gap = fitness changed, not a clean contrast
                "d_temp": _d(later, earlier, "temp_c"),
                "d_hr_cost": _d(later, earlier, "hr_cost"),
                "d_hr_cost_gap": _d(later, earlier, "hr_cost_gap"),  # terrain-fair (GAP-normalised)
                "d_atl": _d(later, earlier, "atl_proj"),             # projector-backfilled ⇒ present for every pair
                "d_feel": _d(later, earlier, "feel"),
            })
    # The noise floor (day-to-day hr_cost swing at fixed temp) is only meaningful from NEAR-IN-TIME pairs —
    # a same-route revisit months later conflates fitness, so it can't tell us what "same conditions" scatter
    # looks like. Gate on a ≤2-week gap; that's the bar a real heat effect must clear to be credible.
    NEAR_DAYS = 14
    near = [p for p in pairs if p["gap_days"] is not None and p["gap_days"] <= NEAR_DAYS]
    same_temp = [abs(p["d_hr_cost"]) for p in near if p["d_temp"] == 0 and p["d_hr_cost"] is not None]
    noise_floor = round(sum(same_temp) / len(same_temp), 2) if same_temp else None

    # ── THE headline, and the only VALID powered test ──────────────────────────────────────────────
    # hr_cost is nonlinear across pace regimes, so a full-history Spearman of it is meaningless (fit-fast
    # 2024 vs detrained-slow 2026). The valid question asks it WITHIN a controlled comparison: same route
    # (terrain held), ≤14 days apart (fitness held) — i.e. on the Δ between a near pair. There the n=7
    # "fatigue dominates (ρ≈0.9)" coincidence and the cross-regime full-history number both dissolve into
    # the truth: heat and fatigue each move per-run efficiency only weakly, below the day-to-day noise.
    def _pair_rho(xk, yk="d_hr_cost"):
        pr = [(p[xk], p[yk]) for p in near if p.get(xk) is not None and p.get(yk) is not None]
        return {"rho": _spearman(pr), "n": len(pr)}
    controlled = {
        "d_temp_vs_d_hr_cost":  _pair_rho("d_temp"),
        "d_atl_vs_d_hr_cost":   _pair_rho("d_atl"),
        "d_temp_vs_d_hr_cost_gap": _pair_rho("d_temp", "d_hr_cost_gap"),
        "d_atl_vs_d_hr_cost_gap":  _pair_rho("d_atl", "d_hr_cost_gap"),
    }

    def _rho(xk, yk="hr_cost"):
        pr = [(r[xk], r[yk]) for r in rows if r.get(xk) is not None and r.get(yk) is not None]
        return {"rho": _spearman(pr), "n": len(pr)}

    # CROSS-REGIME, NOT VALID for hr_cost — kept only to show it differs from the controlled test above.
    cross_regime = {f"{k}_vs_hr_cost": _rho(k)
                    for k in ("temp_c", "atl_proj", "acwr_proj", "ctl_proj",
                              "humidity", "hrv_today", "elev_up")}
    with_load_proj = sum(1 for r in rows if r.get("atl_proj") is not None)
    with_load_snap = sum(1 for r in rows if r.get("atl_snapshot") is not None)
    return {
        "n_runs": len(rows),
        "n_with_load_proj": with_load_proj,
        "n_with_load_snapshot": with_load_snap,
        "same_route_pairs": sorted(pairs, key=lambda p: (p["to"]), reverse=True),
        "same_temp_noise_floor": noise_floor,
        "controlled_pairs_rho": controlled,           # ← the headline: powered AND valid
        "controlled_pairs_n": len(near),
        "durability": durability_signal(db),          # §3.3 Davis resilience — MEASURE-FIRST, read-only
        "cross_regime_rho": cross_regime,             # ← invalid for hr_cost; do not headline
        "caveats": [
            "Association, NOT causation — all of this is observational; the controlled test removes terrain "
            "and fitness confounds but can't prove cause.",
            "HEADLINE = controlled_pairs_rho: Spearman on the Δ between same-route runs ≤14 days apart "
            "(terrain held, fitness held). It's the ONLY test that's both powered and valid for hr_cost.",
            "cross_regime_rho (full-history) is NOT valid for hr_cost: hr/speed is nonlinear and the "
            "history spans fit-fast→detrained-slow regimes. Shown only to contrast with the controlled test. "
            "ctl_proj-vs-hr_cost there is also near-circular (both proxy aerobic fitness).",
            "The n=7 snapshot-window ρ≈0.9 for fatigue was an underpowered coincidence (one "
            "detrain-then-rebuild-in-heat stretch); it does not survive the controlled test.",
            f"Fatigue (atl_proj/acwr_proj/ctl_proj) is the PROJECTOR's reconstructed EWMA — modeled, not "
            f"Runalyze-authoritative — but validated vs Runalyze (det/projector-validation) and present for "
            f"{with_load_proj} of {len(rows)} runs; Runalyze's snapshots cover only {with_load_snap} "
            "(its API exposes today's shape only). eVO2 ground-truth stays snapshot-gated.",
            "A heat effect is credible only if a route's Δhr_cost across a temp step exceeds the "
            f"same-temperature noise floor ({noise_floor if noise_floor is not None else 'n/a'} hr_cost).",
            "hr_cost = hr/speed is nonlinear (penalises slow running); compare within a route, not across "
            "pace regimes. Raw hr + speed_kmh are kept for a better metric later.",
        ],
    }


# §3.3 (Davis durability / resilience — ENGINE_SCIENCE.md §3.3). Durability = how little running economy
# decays over a long run; the proxy is Runalyze's aerobic decoupling (the pace:HR drift, first half →
# second half). MEASURE-FIRST (🔵): we SURFACE the signal + a trend and accumulate cases — it governs NO
# prescription until my corpus shows it predicts my race fade (the heat-coefficient discipline, §0).
DURABILITY_MIN_KM = 16.0       # a run long enough for economy decay to manifest (durability is a long-run trait)
DURABILITY_BUILD_MIN_KM = 18.0  # the build-vs-build read's floor (SH-94) — the 16 km tracker floor stays
DURABILITY_GOOD_RAW = 500.0    # decoupling below this on a long run ≈ durable (economy held); Runalyze raw units
DURABILITY_HIGH_RAW = 1000.0   # above this ≈ notable economy decay over the distance
# Runalyze has served aerobic_decoupling_pace in two units. Activities created before 31 Jul 2025 used to
# come as percent ×100 (560.0 = 5.6 %); activities created from that day come as plain percent (6.3 = 6.3 %).
# Later Runalyze began sending the older activities in plain percent too, so a database holds either unit for
# an old activity depending on when it was last synced. decoupling_pct() normalises both to percent; the "raw"
# fields of the durability read are the app's OWN ×100 reading of that percent (decoupling_raw = pct ×
# DURABILITY_PCT_SCALE), so the thresholds above and the trend maths (±100) stay as they were.
DURABILITY_PCT_SCALE = 100.0
# Epoch seconds of 2025-07-31T00:00:00Z (1753920000). From it on every activity is plain percent. Before it the
# value itself tells the unit: a ×100 value is always a whole multiple of 10 (one decimal of percent ×100),
# and plain percent below 50 almost never is, so >= 50 or a whole ten below 50 reads as ×100 (see decoupling_pct).
import calendar as _calendar
RUNALYZE_DECOUPLING_PCT_FROM = _calendar.timegm((2025, 7, 31, 0, 0, 0))


def decoupling_pct(value, created_at=None):
    """Runalyze aerobic_decoupling_pace in PERCENT, whichever unit it was stored in (None stays None).

    raw.created_at on or after RUNALYZE_DECOUPLING_PCT_FROM: plain percent. Older or unknown: read by the
    value. A ×100 value is a whole multiple of 10, so |v| >= 50 or a whole ten (10, 20, 30, 40) reads as ×100
    and anything else as plain percent. A plain 10.0 or 20.0 % on an old activity reads as 0.1 or 0.2 %, the
    one case the value cannot settle; it is rare and, in the cases checked, lands on short runs."""
    if value is None:
        return None
    if created_at is not None and created_at >= RUNALYZE_DECOUPLING_PCT_FROM:
        return value
    if abs(value) >= 50 or (value != 0 and abs(value - round(value / 10.0) * 10.0) < 1e-6):
        return value / 100.0
    return value


EFFICIENCY_MIN_KM = 4.0        # below this a run is a shakeout — warm-up drag dominates the average HR
EFFICIENCY_WINDOW_D = 180      # how much history the chart carries (a rebuild's shape shows over months)
EFFICIENCY_RECENT_N = 6        # runs per side of the recent-vs-prior median comparison


def efficiency_signal(db, window_days=EFFICIENCY_WINDOW_D, recent_n=EFFICIENCY_RECENT_N):
    """§EF — aerobic efficiency: speed per heartbeat, one point per run, with temperature beside it.

    EF = metres per minute per bpm. It is the cleanest single read of aerobic fitness we hold: the
    same pace at a lower heart rate IS the adaptation, and unlike CTL it needs no model — just the
    watch. The athlete's rebuild moved it from ~0.90 in mid-June to ~1.09 in late August.

    ⚠ TEMPERATURE IS RETURNED, NEVER APPLIED. Heat depresses EF, and the athlete's cool-weather runs are also
    the user's most recent and fittest, so the two are confounded in exactly the window that looks most
    impressive. This read publishes both series and the correlation between them and adjusts for
    NOTHING: [[feel-context-modelling]]'s far better-powered test (n=298 controlled pairs) put the
    heat cost at roughly a quarter of what this window's 30 pairs suggest, and the difference is not
    settled. Baking an unearned coefficient into a display is how a chart starts asserting a finding
    the corpus has not made — the same discipline that keeps decoupling display-only (§3.3, DIR-3).

    MEASURE-FIRST and HR-derived, so callers keep it PRIVATE, like durability."""
    import statistics as _st
    from datetime import date as _d
    rows = run_metrics(db, days=window_days, with_projection=False)   # newest first
    # ⚠ INTENSITY IS A BIGGER CONFOUND THAN HEAT, and unlike heat it is fixable here. EF is only
    # comparable BETWEEN RUNS OF SIMILAR EFFORT: an all-out 5k and an easy hour are different
    # measurements wearing the same units, and mixing them makes the trend read the training mix
    # rather than the athlete. Measured on my corpus: over 180 days the unfiltered slope is
    # +1.4%/30d (r 0.40); restricted to aerobic runs it is far cleaner, because March's HR-176 5k
    # efforts stop being compared against August's HR-133 easy hours. The ceiling is the app's OWN
    # LTHR-anchored top of Z2 — not a number invented for this chart.
    z2_top = None
    try:
        cuts = (hr_zones(db) or {}).get("cutoffs") or []
        z2_top = cuts[1] if len(cuts) > 1 else None
    except Exception:
        z2_top = None
    # `speed_kmh` is Runalyze's own `x_pace` and is not always present; distance ÷ duration is the
    # same quantity and is always there, so a run is never silently dropped for a missing upstream
    # field — it would have thinned the series invisibly and biased it toward whatever Runalyze
    # happened to compute.
    def _kmh(r):
        if r.get("speed_kmh"):
            return r["speed_kmh"]
        return (r["km"] / (r["dur_s"] / 3600.0)) if (r.get("km") and r.get("dur_s")) else None
    runs = [(r, _kmh(r)) for r in rows
            if (r.get("km") or 0) >= EFFICIENCY_MIN_KM and r.get("hr")
            and (z2_top is None or r["hr"] <= z2_top)]
    runs = [(r, v) for r, v in runs if v]
    series = [{"date": r["date"], "km": round(r["km"], 1),
               # m/min per bpm — km/h → m/min is ×1000/60
               "ef": round((v * 1000.0 / 60.0) / r["hr"], 3),
               "temp_c": r.get("temp_c"), "hr": r["hr"],
               "pace": fmt_pace(3600.0 / v)}
              for r, v in runs]
    if len(series) < 4:
        return {"ok": False, "n": len(series), "min_km": EFFICIENCY_MIN_KM, "z2_top": z2_top,
                "reason": f"fewer than 4 aerobic runs ≥{EFFICIENCY_MIN_KM:.0f}km with HR in the last "
                          f"{window_days} days"}
    series.reverse()                                    # chronological for the chart
    base = _d.fromisoformat(series[0]["date"])
    xs = [(_d.fromisoformat(p["date"]) - base).days for p in series]
    ys = [p["ef"] for p in series]

    def _fit(a, b):
        """OLS slope + Pearson r; None when a series is constant (no line to draw)."""
        n = len(a)
        ma, mb = sum(a) / n, sum(b) / n
        sab = sum((x - ma) * (y - mb) for x, y in zip(a, b))
        saa = sum((x - ma) ** 2 for x in a)
        sbb = sum((y - mb) ** 2 for y in b)
        if saa <= 0 or sbb <= 0:
            return None, None
        return sab / saa, sab / (saa * sbb) ** 0.5

    slope, r = _fit(xs, ys)
    mean_ef = sum(ys) / len(ys)
    # the heat confound, QUANTIFIED but not applied — the caveat carries a number, not an adjective
    temps = [(x, p["temp_c"]) for x, p in zip(xs, series) if p["temp_c"] is not None]
    _, temp_r = _fit([p["ef"] for p in series if p["temp_c"] is not None],
                     [t for _, t in temps]) if len(temps) >= 4 else (None, None)
    recent = [p["ef"] for p in series[-recent_n:]]
    prior = [p["ef"] for p in series[-recent_n * 2:-recent_n]]
    med_recent = round(_st.median(recent), 3)
    med_prior = round(_st.median(prior), 3) if prior else None
    verdict = "collecting"
    if med_prior:
        d = (med_recent - med_prior) / med_prior
        verdict = "improving" if d > 0.02 else "declining" if d < -0.02 else "steady"
    return {
        "ok": True, "n": len(series), "min_km": EFFICIENCY_MIN_KM, "window_days": window_days,
        "z2_top": z2_top,
        "series": series,
        "trend": {"per_30d": round(slope * 30, 4) if slope is not None else None,
                  "pct_per_30d": (round(slope * 30 / mean_ef * 100, 1)
                                  if (slope is not None and mean_ef) else None),
                  "r": round(r, 3) if r is not None else None, "n": len(series)},
        "recent_median": med_recent, "prior_median": med_prior, "recent_n": recent_n,
        "verdict": verdict,
        "temp": {"r_with_ef": round(temp_r, 3) if temp_r is not None else None,
                 "n": len(temps),
                 "lo": min((t for _, t in temps), default=None),
                 "hi": max((t for _, t in temps), default=None)},
        "caveats": [
            "EF = metres per minute per heartbeat. Same pace at a lower HR = the adaptation, measured "
            "straight off the watch with no model in between.",
            "TEMPERATURE IS PLOTTED, NEVER SUBTRACTED. Heat depresses EF and cool runs cluster in the "
            "recent, fitter part of the window, so the two are confounded — read the panels together.",
            "MEASURE-FIRST: displayed and trended, governing nothing.",
            "AEROBIC RUNS ONLY (average HR at or below the top of Z2, %s bpm today) and ≥%.0fkm — EF "
            "only compares between runs of similar effort, and a shorter shakeout is dominated by "
            "warm-up drag. The ceiling is today's LTHR-anchored zone, applied to older runs too."
            % (z2_top if z2_top else "—", EFFICIENCY_MIN_KM),
        ],
    }


def durability_signal(db, recent_n=6):
    """§3.3 durability read — MEASURE-FIRST, read-only. Long-run aerobic decoupling as a resilience proxy:
    low = economy held over the distance (durable); high/rising = economy decaying (a durability limit).
    It SURFACES + trends + accumulates cases; it does NOT feed any prescription (earn it from my corpus
    first, like the heat coefficient). Decoupling rises with distance, so the read carries distance and is
    flagged exploratory. Decoupling/HR-derived → callers must keep it PRIVATE (rides /api/run-metrics)."""
    import statistics as _st
    rows = run_metrics(db, with_projection=False)      # newest first; projection not needed for this read
    longs = [r for r in rows
             if (r.get("km") or 0) >= DURABILITY_MIN_KM and r.get("decoupling") is not None]
    def _pct(v): return round(v / DURABILITY_PCT_SCALE, 1)       # the app's ×100 reading -> percent
    series = [{"date": r["date"], "km": round(r["km"], 1), "decoupling_raw": round(r["decoupling"] * DURABILITY_PCT_SCALE),
               "decoupling_pct": round(r["decoupling"], 1), "hr": r["hr"], "feel": r["feel"]}
              for r in longs]
    if not series:
        return {"ok": False, "min_km": DURABILITY_MIN_KM,
                "reason": f"no long runs (≥{DURABILITY_MIN_KM:.0f}km) with decoupling yet"}
    def _med(ss, k): return round(_st.median([s[k] for s in ss]), 1)
    recent = series[:recent_n]
    prior = series[recent_n:recent_n * 2]
    med_recent = _med(recent, "decoupling_raw")
    med_prior = _med(prior, "decoupling_raw") if prior else None
    trend = None
    if med_prior is not None:
        # improving = decoupling DOWN over time — but only trust it if the distance mix held (decoupling
        # rises with distance, so a shift in the recent-vs-prior distance mix would masquerade as a trend).
        d = med_recent - med_prior
        dist_shift = abs(_med(recent, "km") - _med(prior, "km"))
        trend = ("distance mix shifted — trend unreliable" if dist_shift > 4
                 else "improving" if d < -100 else "declining" if d > 100 else "steady")
    verdict = ("durable" if med_recent < DURABILITY_GOOD_RAW
               else "high fade" if med_recent >= DURABILITY_HIGH_RAW else "moderate fade")
    return {
        "ok": True, "min_km": DURABILITY_MIN_KM, "n_long": len(series),
        "recent_median_raw": med_recent, "recent_median_pct": _pct(med_recent),
        "recent_median_km": _med(recent, "km"),
        "prior_median_raw": med_prior, "trend": trend, "verdict": verdict,
        "good_below_raw": DURABILITY_GOOD_RAW, "high_above_raw": DURABILITY_HIGH_RAW,
        "recent": recent,
        # SH-94 — the build-vs-build read the card now draws (chart + table). Rides the same rows.
        "builds": durability_builds(db, rows),
        # the readiness-section tracker chart's points (0.32.0): newest-first long runs with km on
        # every point, so duration is never hidden behind the decoupling trace (the §55d caveat —
        # on my corpus longer runs decouple LESS; a chart that hides distance lies). Capped for the wire.
        "series": series[:18],
        "caveats": [
            "MEASURE-FIRST: surfaced + accumulating, NOT feeding the plan (durability governs nothing until "
            "the corpus shows it predicts race fade — the heat-coefficient discipline).",
            "Durability = economy decay over a long run, proxied by aerobic decoupling (first→second half "
            "pace:HR drift). Lower = more durable.",
            "Decoupling RISES with distance, so compare like distances; the trend is void when the distance "
            "mix shifts. Exploratory.",
            "Runalyze has sent decoupling as percent ×100 and as plain percent; both are normalised to percent, "
            "and the raw figure here is that percent ×100.",
            "The 5 % horizon is a straight line through few runs, and it comes from easier or harder long "
            "runs build to build — a sketch to compare, not a prediction.",
        ],
    }


# SH-94 — the build-vs-build read. A BUILD = the 140 days ending ON a race day (race day included);
# the card lines the current build up against the same-distance past builds, because decoupling only
# compares like for like when the distance axis stays visible.
DURABILITY_BANDS = ((18.0, 22.0, "18–22 km"), (22.0, 26.0, "22–26 km"),
                    (26.0, 29.5, "26–30 km"), (29.5, None, "30 km +"))
_MONTH_ABBR = (None, "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def durability_builds(db, rows, today=None):
    """SH-94 durability, build vs build. `rows` = run_metrics(db, with_projection=False) (decoupling
    already percent). Returns {"min_km", "current", "past" (oldest first), "bands" (labels)}; each
    build {"key", "label", "race_date", "is_current", "pb", "runs": [{"date","km","pct","race","hr"}]
    chronological, "fit": {"slope","intercept","n"}|None, "horizon_km", "extrapolated", "longest_km",
    "bands": [{"median","n"}|None per band], "race_pct"}.

    Current build = the earliest upcoming A objective (date ≥ today); without one, the 140 days ending
    today ("Last 20 weeks"). Past builds = race_result activities at the current race's distance (the
    ±15% match _race_day_activity uses; no current race → the longest race distance present), newest 3.
    A run inside two windows belongs to the LATER race — except a build's own race run, which always
    stays with its build. ANY run carrying a race result (a half raced inside a marathon build is a race
    effort, not a long run) is flagged race, drawn as a ring, and stays out of the fit and the bands;
    race_pct reports the build's OWN race only. Fit = OLS pct~km over the non-race runs, only when
    n ≥ 4 and the slope is positive; horizon = the km where the fit crosses 5 %, flagged extrapolated
    once it passes the build's longest non-race run by more than 3 km. Display-only, like the signal."""
    import statistics as _st
    import math as _m
    from datetime import date as _d, timedelta as _td
    today = today or _d.today()

    try:
        obj = db.execute(
            "SELECT type, date FROM objectives WHERE priority='A' AND status='upcoming' "
            "AND removed_at IS NULL AND date >= ? ORDER BY date LIMIT 1", (today.isoformat(),)).fetchone()
    except Exception:                                   # minimal det fixtures carry no objectives table
        obj = None
    race_type, cur_date = (obj["type"], obj["date"]) if obj else (None, None)
    cur_end = _d.fromisoformat(cur_date) if cur_date else today

    target_km = RACE_KM.get(race_type) if race_type else None
    races_all = db.execute(
        "SELECT id, date, distance, duration FROM activities "
        "WHERE LOWER(sport) LIKE '%run%' AND json_extract(raw,'$.race_result') IS NOT NULL").fetchall()
    race_ids = {r["id"] for r in races_all}             # every race effort, whatever its distance
    races = races_all
    if not target_km and races:                         # no current A race → the longest race distance present
        target_km = max(r["distance"] for r in races)
    if target_km:
        races = [r for r in races if abs(r["distance"] - target_km) / target_km <= 0.15]
    races = sorted(races, key=lambda r: r["date"])[-3:]             # the newest 3 past builds

    # windows: (race_date − 140d, race_date], race day included; a run inside two windows → the later
    # race — except a race run itself, which always belongs to its OWN build (a 42 km race effort
    # poached into the next build's training set would poison its fit and bands).
    spans = [(_d.fromisoformat(r["date"]), r) for r in races] + [(cur_end, None)]
    own_race = {r["id"]: _d.fromisoformat(r["date"]) for r in races}
    builds_of = {}
    for r in rows:
        if (r.get("km") or 0) < DURABILITY_BUILD_MIN_KM or r.get("decoupling") is None:
            continue
        if r["id"] in own_race:
            builds_of.setdefault(own_race[r["id"]], []).append(r)
            continue
        rd = _d.fromisoformat(r["date"])
        for end, race in sorted(spans, key=lambda t: t[0], reverse=True):   # latest race first wins the overlap
            if end - _td(days=140) <= rd <= end:
                builds_of.setdefault(end, []).append(r)
                break

    def _build(end, race, is_current):
        runs = sorted(builds_of.get(end, []), key=lambda r: r["date"])
        entries = [{"date": r["date"], "km": round(r["km"], 2), "pct": round(r["decoupling"], 1),
                    "race": r["id"] in race_ids, "hr": r.get("hr")} for r in runs]
        train = [e for e in entries if not e["race"]]
        fit = None
        if len(train) >= 4:
            xs = [e["km"] for e in train]                           # rounded km/pct: fit drift is < 0.05 km
            ys = [e["pct"] for e in train]                          # on the horizon, invisible on the chart
            mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
            sxx = sum((x - mx) ** 2 for x in xs)
            slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx > 0 else 0.0
            intercept = my - slope * mx
            if slope > 0:
                fit = {"slope": round(slope, 3), "intercept": round(intercept, 2), "n": len(train)}
        longest = max((e["km"] for e in train), default=None)
        horizon = None
        if fit:
            horizon = int(_m.floor((5.0 - fit["intercept"]) / fit["slope"] + 0.5))
        bands = []
        for lo, hi, _label in DURABILITY_BANDS:
            cell = [e["pct"] for e in train if e["km"] >= lo and (hi is None or e["km"] < hi)]
            bands.append({"median": round(_st.median(cell), 1), "n": len(cell)} if cell else None)
        race_pct = next((e["pct"] for e, r in zip(entries, runs) if race and r["id"] == race["id"]), None)
        return {"key": end.isoformat(), "label": "", "race_date": end.isoformat(),
                "is_current": is_current, "pb": False, "runs": entries, "fit": fit,
                "horizon_km": horizon,
                "extrapolated": bool(fit and longest is not None and horizon > longest + 3),
                "longest_km": longest, "bands": bands, "race_pct": race_pct}

    past = [_build(end, race, False) for end, race in spans[:-1]]
    current = _build(cur_end, None, True)
    current["label"] = f"{cur_end.year} · now" if cur_date else "Last 20 weeks"
    current["race_date"] = cur_date                    # None on the no-objective fallback
    years = [_d.fromisoformat(b["race_date"]).year for b in past]
    for b in past:
        d = _d.fromisoformat(b["race_date"])
        b["label"] = f"{_MONTH_ABBR[d.month]} {d.year}" if years.count(d.year) > 1 else str(d.year)
    timed = [(r["duration"], b) for b, (_, r) in zip(past, spans[:-1]) if r["duration"]]
    if timed:                                           # PB = the fastest finish among the kept past builds
        min(timed, key=lambda t: t[0])[1]["pb"] = True
    return {"min_km": DURABILITY_BUILD_MIN_KM, "current": current, "past": past,
            "bands": [label for _, _, label in DURABILITY_BANDS]}


WORKED_EXAMPLE_LOOKBACK = 21   # days back to find a same-route peer (terrain held, fitness ~held)

def worked_example(db, activity_id=None):
    """Auto-build a CONTROLLED worked example for one run (default: the latest run with a route+hr_cost):
    the recent SAME-ROUTE runs (terrain held) + the directional deltas vs the nearest-in-time same-route
    peer (fitness ~held), and whether subjective feel diverged from the objective readiness markers.

    It records FACTS for a growing casebook — it deliberately does NOT adjudicate 'feel led' or score a
    composite readiness: a per-case verdict is an n=1 judgment, the exact artifact this session proved
    unreliable (the n=7 ρ≈0.9 that collapsed). The corpus earns conclusions later; here we store clean,
    directional cases. On the fly — no casebook table yet (the schema of what we'll tune on isn't known)."""
    from datetime import date as _d
    rows = run_metrics(db, with_projection=True)
    target = (next((r for r in rows if r["id"] == activity_id), None) if activity_id is not None
              else next((r for r in rows if r.get("hr_cost") is not None), None))
    if not target or target.get("route_id") is None or target.get("hr_cost") is None:
        return {"ok": False, "reason": "no run with a recurring route + hr_cost to anchor on"}
    td = _d.fromisoformat(target["date"])
    peers = [r for r in rows if r.get("route_id") == target["route_id"] and r["id"] != target["id"]
             and r.get("hr_cost") is not None
             and 0 < (td - _d.fromisoformat(r["date"])).days <= WORKED_EXAMPLE_LOOKBACK]
    if not peers:
        return {"ok": False, "date": target["date"], "route_id": target["route_id"],
                "reason": f"no same-route peer within {WORKED_EXAMPLE_LOOKBACK}d to control terrain "
                          "(an uncontrolled run — banked, not comparable)"}
    peers.sort(key=lambda r: r["date"], reverse=True)
    nearest = peers[0]                                   # nearest-in-time = cleanest fitness-held contrast

    keep = ("date", "temp_c", "hr", "speed_kmh", "hr_cost", "hr_cost_gap", "decoupling",
            "run_vo2max", "feel", "atl_proj", "acwr_proj", "hrv_today")
    def slim(r): return {k: r.get(k) for k in keep}
    def delta(k):
        a, b = target.get(k), nearest.get(k)
        return round(a - b, 2) if (a is not None and b is not None) else None
    deltas = {k: delta(k) for k in ("temp_c", "hr", "hr_cost", "hr_cost_gap", "feel",
                                    "decoupling", "run_vo2max", "atl_proj", "acwr_proj", "hrv_today")}

    def _sgn(x): return 0 if not x else (1 if x > 0 else -1)
    # objective readiness DIRECTION per marker (+1 = more ready than the peer). Kept per-marker, NOT
    # collapsed into a score (a composite would be another unvalidated model). ATL/ACWR lower = readier;
    # HRV higher = readier.
    obj_readiness = {
        "atl_proj":  -_sgn(deltas["atl_proj"]) if deltas["atl_proj"] is not None else None,
        "acwr_proj": -_sgn(deltas["acwr_proj"]) if deltas["acwr_proj"] is not None else None,
        "hrv_today":  _sgn(deltas["hrv_today"]) if deltas["hrv_today"] is not None else None,
    }
    feel_dir = _sgn(deltas["feel"]) if deltas["feel"] is not None else None
    # divergence = a FACT: feel pointed opposite to ≥1 objective readiness marker.
    opposed = [m for m, d in obj_readiness.items()
               if d is not None and feel_dir not in (None, 0) and _sgn(d) != feel_dir]
    diverged = (bool(opposed) if feel_dir not in (None, 0) else None)

    eff = ("better" if (deltas["hr_cost"] or 0) < 0 else "worse" if (deltas["hr_cost"] or 0) > 0 else "level")
    note = (f"Same route as {nearest['date']} ({(td - _d.fromisoformat(nearest['date'])).days}d earlier): "
            f"Δtemp {deltas['temp_c']}°, efficiency {eff} (Δhr_cost {deltas['hr_cost']}).")
    if diverged:
        note += (f" Feel moved {'up' if feel_dir > 0 else 'down'} while {', '.join(opposed)} pointed the "
                 "other way — subjective feel and the objective markers diverged this run.")
    return {
        "ok": True, "route_id": target["route_id"],
        "target": slim(target), "nearest_peer": slim(nearest),
        "context": [slim(r) for r in ([target] + peers[:3])],   # the same-route table, newest first
        "deltas_vs_nearest": deltas,
        "feel_direction": feel_dir,                # +1 better / -1 worse / 0 same / None if no feel
        "objective_readiness": obj_readiness,      # per-marker +1 readier / -1 less ready
        "feel_objective_diverged": diverged,       # the casebook fact, not a verdict
        "diverged_markers": opposed,
        "note": note,
        "caveat": "n=1 controlled observation for the casebook — directional facts only, no claim about "
                  "cause or which signal to trust; the corpus earns that, not any single run.",
    }


#                    crushed a week into 0.3–1.4km stubs): a governed budget too thin for the
#                    template's run count sheds DAYS instead. Mild by design — it fires only on
#                    sub-floor stubs, never grows a normal week's runs (the min-dose consolidation
#                    experiment stays REVERTED), and the ACWR/peak governors still project whatever
#                    layout results. Sits at the athlete's historical junk bar (~2.6km).

# ── Seed objective (fresh-install convenience) ───────────────────────────────
# Optionally seed a first objective on a fresh DB, so the user doesn't start at a blank screen:
#   SH_SEED_OBJECTIVE="Berlin Marathon|2026-09-27|marathon|finish|A"  (label|date|type|target|priority)
# Empty = no seed; add the athlete's race in the Objectives UI. With none, the engine runs in maintenance mode.
def _parse_seed_objective(spec):
    bits = [b.strip() for b in (spec or "").split("|")]
    if len(bits) == 5 and bits[1]:
        label, date, typ, target, prio = bits
        return {"type": typ or "race", "label": label, "date": date,
                "target": target or "finish", "priority": prio or "A"}
    return None


SEED_OBJECTIVE = _parse_seed_objective(os.environ.get("SH_SEED_OBJECTIVE", ""))


# ── §TR — the track record (DIR-2) ──────────────────────────────────────────
# The app makes two kinds of forecast every night: a weekly fitness trajectory (each planned week's
# `proj_ctl`) and a finish time with a band. Both were VISIBLE and neither was KEPT: the drift view
# compares the current plan with reality, and the current plan is replaced every night, so each
# forecast is quietly overwritten by its successor before anyone can check it. A model that
# continuously re-forecasts and never scores itself cannot be wrong, which is the same as saying it
# cannot be trusted.
#
# So: score every prediction the FIRST time its outcome is knowable, write the row, and never touch
# it again (`INSERT OR IGNORE`). Two rules make the record honest rather than flattering:
#   · a prediction only counts if it was made TR_LEAD_DAYS before the outcome — scoring the plan
#     regenerated the night before a week ends would grade the engine on hindsight;
#   · nothing is ever re-scored. A row is the model's statement at the time, kept whether it aged
#     well or badly.
TR_LEAD_DAYS = 28        # a forecast must predate its outcome by this much to be scorable at all
TR_T8_DAYS = 56          # the second horizon a race band is scored at: eight weeks out
TR_T8_TOL_DAYS = 14      # …and how near that horizon the scored plan must actually sit
TR_SCAN_WEEKS = 52       # how far back a scan reaches for unscored weekly checkpoints
TR_CTL_CLOSE = 2.0       # CTL points: within this, the weekly forecast "landed" (≈ 4% at CTL 50)
TR_OVERRIDE_RATIO = 1.5  # 0.58.0 — a week run at ≥ this × its SHEET (no race) is banked as an override (symmetry (e))
TR_OVERRIDE_BASIS = "sheet_km"   # 0.60.4 — the override denominator, stamped in every row's payload; rows scored
                                 # against anything else are dropped ONCE and re-scored (track_record_override_rescore)


def score_ctl_week(predicted, actual):
    """One weekly fitness checkpoint. Signed error, POSITIVE meaning the athlete came out fitter
    than the plan projected — the direction matters more than the magnitude here, because a
    persistent sign is a biased model while scatter is just a noisy one."""
    if predicted is None or actual is None:
        return None
    err = round(actual - predicted, 2)
    return {"predicted": round(predicted, 1), "actual": round(actual, 1), "err": err,
            "err_pct": round(100 * err / predicted, 1) if predicted else None,
            "close": abs(err) <= TR_CTL_CLOSE}


def _tr_ctl_bias(rows):
    """§SYM-A — read the track record BACK: does the weekly CTL forecast carry a persistent BIAS,
    and how big is it? One published number derived from the scored `ctl_week` rows, and the first
    thing in this engine that measures the engine rather than the athlete.

    MEDIAN, not the mean `track_record` already publishes, because n is small and one badly-covered
    week — a holiday, a sync gap, an injury — moves a mean of four by more than the signal being
    measured. PERCENT as well as points, because a 16-point miss at CTL 40 and the same miss at CTL
    100 are not the same statement, and comparing horizons and eras is the whole use of this number.

    Signed the way `score_ctl_week` signs it: POSITIVE means the athlete came out FITTER than the
    plan projected, i.e. the model UNDER-predicted. `direction` says that in a word so no reader
    re-derives the sign, and `n` travels with it because at these counts **the n is half the claim**
    — a median over three weeks is a hint, not a finding, and a payload that hides n invites the
    reader to forget which they are holding. `lead_days` is the median horizon, with `lead_span` so a
    set mixing 28- and 56-day forecasts cannot quietly read as one horizon.

    READ-ONLY, deliberately. Nothing in the engine consumes this: it is the instrument the symmetry
    proposal's later steps need in order to be arguable at all, and shipping the instrument before
    anything that acts on it is the point of the ordering. `n = 0` returns the shape with nulls
    rather than None, so a caller never has to branch on whether the engine has an opinion yet."""
    def _median(xs):
        xs = sorted(xs)
        if not xs:
            return None
        mid = len(xs) // 2
        return xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2.0

    scored = [r for r in rows if r.get("err") is not None and r.get("predicted")]
    errs = [r["err"] for r in scored]
    pcts = [100.0 * r["err"] / r["predicted"] for r in scored]
    leads = [r["lead_days"] for r in scored if r.get("lead_days") is not None]
    med = _median(errs)
    return {"n": len(scored),
            "median_err": None if med is None else round(med, 2),
            "median_err_pct": (None if not pcts else round(_median(pcts), 1)),
            "lead_days": (None if not leads else int(round(_median(leads)))),
            "lead_span": ([min(leads), max(leads)] if leads else None),
            # `close_within` is the same tolerance the close_rate uses — a miss inside it is not a
            # direction, it is the measurement noise the tolerance was chosen to describe.
            "direction": ("unknown" if med is None else
                          "under" if med > TR_CTL_CLOSE else
                          "over" if med < -TR_CTL_CLOSE else "level"),
            "close_within": TR_CTL_CLOSE}


def _tr_plan_weeks(plan):
    """{Monday ISO: proj_ctl} for every week a saved plan projected."""
    return {w["start"]: w["proj_ctl"] for w in _plan_all_weeks(plan)
            if w.get("start") and w.get("proj_ctl") is not None}


def _tr_race_plans(db, race_date_iso, race_type, race_label=None):
    """Every saved plan generated before this race whose ANCHOR is this race and which carried a
    finish time, newest first: (plan_id, for_date, finish_time dict). The founding-road matching
    rule is `_same_race` (§GM) — the one `_ft_prediction_score` already uses, so a race that moved
    is still scored against the plans built for it."""
    race = {"date": race_date_iso, "type": race_type, "label": race_label}
    out = []
    for r in db.execute("SELECT id, for_date, plan FROM plans WHERE for_date < ? ORDER BY id DESC",
                        (race_date_iso,)).fetchall():
        try:
            p = json.loads(r["plan"])
        except (ValueError, TypeError):
            continue
        o = p.get("objective") or {}
        ft = (p.get("feasibility") or {}).get("finish_time") or {}
        if _same_race(o, race) and ft.get("seconds"):
            out.append((r["id"], r["for_date"], ft))
    return out


def _tr_write(db, kind, key, lead_days, predicted, actual, err, in_band, payload, scored_at):
    """Write one settled score, ONCE. `INSERT OR IGNORE` is the whole honesty mechanism: a re-run
    (and the nightly re-runs every night) can add rows that have newly become scorable but can never
    revise one that already exists."""
    db.execute("INSERT OR IGNORE INTO track_record "
               "(kind,key,scored_at,lead_days,predicted,actual,err,in_band,payload) "
               "VALUES (?,?,?,?,?,?,?,?,?)",
               (kind, key, scored_at, lead_days, predicted, actual, err,
                None if in_band is None else int(bool(in_band)),
                json.dumps(payload, separators=(",", ":"))))
    return db.total_changes


def track_record_override_rescore(db):
    """0.60.4 — drop the override rows scored against anything but the sheet, ONCE, so the next scan
    re-writes the weeks that qualify under the sheet rule. Write-once protects a score from revision
    after the outcome is known; it does not protect a row whose denominator meant something else (the
    skeleton km an older engine left in `intent_km`, proposal §11a). A meta marker keeps a restart
    from repeating it; a row that already names the sheet basis is kept as it is. Returns the number
    of rows dropped."""
    if get_meta(db, "tr:override_basis") == TR_OVERRIDE_BASIS:
        return 0
    dropped = 0
    for r in db.execute("SELECT key, payload FROM track_record WHERE kind='override'").fetchall():
        try:
            basis = json.loads(r["payload"] or "{}").get("basis")
        except (ValueError, TypeError):
            basis = None
        if basis != TR_OVERRIDE_BASIS:
            db.execute("DELETE FROM track_record WHERE kind='override' AND key=?", (r["key"],))
            dropped += 1
    set_meta(db, "tr:override_basis", TR_OVERRIDE_BASIS)
    return dropped


def track_record_scan(db, today=None):
    """Score everything that has become scorable and is not scored yet. Idempotent, cheap, and safe
    to call from the nightly on every pass; returns what it added.

    Weekly checkpoints: for each COMPLETED week, the newest plan that both predates the week's end
    by TR_LEAD_DAYS and projected a `proj_ctl` for it, against the CTL actually reconstructed at
    that week's end. Races: the last pre-race prediction (the model's final word) and, separately,
    the prediction standing eight weeks out — the horizon at which a marathon forecast is still
    useful and still hard."""
    td = _date(today) if today else datetime.now().date()
    now = _now_iso()
    added = {"ctl_week": 0, "ctl_week14": 0, "ctl_week7": 0, "prescription": 0, "readiness_call": 0,
             "override": 0, "race_final": 0, "race_t8": 0}
    have = {(r["kind"], r["key"]) for r in db.execute("SELECT kind, key FROM track_record").fetchall()}

    # ── weekly fitness checkpoints, at three horizons (0.58.0: 7 and 14 days beside the 28) ──
    # The same rule at each horizon: the newest plan at least `lead` days older than the week's end.
    # A 7-day forecast can be the very plan that scored at 28 days when nothing newer exists — that
    # is the honest reading of "the forecast standing seven days out".
    this_monday = _monday(td)
    weeks = [this_monday - timedelta(weeks=n) for n in range(1, TR_SCAN_WEEKS + 1)]
    horizons = (("ctl_week", TR_LEAD_DAYS), ("ctl_week14", 14), ("ctl_week7", 7))
    todo = [(kind, lead, m) for kind, lead in horizons for m in weeks if (kind, m.isoformat()) not in have]
    parsed = []
    if todo or True:
        plans = db.execute("SELECT id, for_date, plan FROM plans ORDER BY id DESC").fetchall()
        for r in plans:
            try:
                parsed.append((r["id"], r["for_date"], _tr_plan_weeks(json.loads(r["plan"]))))
            except (ValueError, TypeError):
                continue
    if todo:
        curve = {p["date"]: p["ctl"] for p in reconstruct_history(db, end=(this_monday - timedelta(days=1)).isoformat())}
        for kind, lead_days, m in todo:
            end = m + timedelta(days=6)
            actual = curve.get(end.isoformat())
            if actual is None:
                continue                              # the week is not covered by the history yet
            cutoff = end - timedelta(days=lead_days)
            for pid, for_date, byweek in parsed:      # newest first ⇒ the newest plan old ENOUGH
                if not for_date or _date(for_date) > cutoff:
                    continue
                pred = byweek.get(m.isoformat())
                if pred is None:
                    continue
                sc = score_ctl_week(pred, actual)
                sc.update({"plan_id": pid, "for_date": for_date, "week": m.isoformat(), "horizon": lead_days})
                lead = (end - _date(for_date)).days
                before = db.total_changes
                _tr_write(db, kind, m.isoformat(), lead, sc["predicted"], sc["actual"],
                          sc["err"], None, sc, now)
                added[kind] += (db.total_changes > before)
                break

    # ── the prescription itself, and the overrides (0.58.0, PRODUCT_PLAN §4.3 / symmetry (a),(e)) ──
    # One row per COMPLETED week: what the plan standing at the week's start asked (the session sheet,
    # `km`, which is the adherence denominator by decision (a); the intent bar rides in the payload),
    # and what was run. An override row is written when the week was run at ≥ TR_OVERRIDE_RATIO ×
    # the SHEET on a week that held no race — the corpus decision (e) asked for.
    # 0.60.4 — the sheet, not `intent_km`: an override is an adherence question (was the week run far
    # past what it was told?), and `intent_km` on a plan written by an older engine is not a bar at
    # all — engines up to ~0.39 stamped the base skeleton's km there (16–24) under a 42–54 km sheet
    # (proposal §11a). Scored against it, 2026-08-24 read as a 2.7× override on a week run at 1.09× its
    # sheet, and the corpus C's thresholds are meant to be calibrated on carried three such rows beside
    # the one real one (08-17, 4.1×). Every row names its `basis`; rows without one are re-scored once
    # at start-up (track_record_override_rescore).
    race_weeks = set()
    for o in db.execute("SELECT date FROM objectives WHERE date IS NOT NULL").fetchall():
        try:
            race_weeks.add(_monday(_date(o["date"])).isoformat())
        except (ValueError, TypeError):
            pass
    for m in weeks:
        mk = m.isoformat()
        if ("prescription", mk) in have and ("override", mk) in have:
            continue
        laid = intent = pid_used = None
        for pid, for_date, byweek in parsed:        # newest plan standing at (or before) the week's start
            if not for_date or _date(for_date) > m:
                continue
            row = db.execute("SELECT plan FROM plans WHERE id=?", (pid,)).fetchone()
            try:
                pl = json.loads(row["plan"] or "{}")
            except (ValueError, TypeError):
                continue
            for blk, v in pl.items():
                if isinstance(v, dict) and "weeks" in v:
                    for w in v["weeks"] or []:
                        if w.get("start") == mk:
                            laid, intent, pid_used = w.get("km"), w.get("intent_km", w.get("km")), pid
                            break
                if laid is not None:
                    break
            if laid is not None:
                break
        if laid is None:
            continue
        _, ran = _tr_prescription(db, None, mk)
        if ran is None:
            continue
        ratio = round(ran / laid, 3) if laid else None
        payload = {"week": mk, "plan_id": pid_used, "laid_km": laid, "intent_km": intent, "ran_km": ran,
                   "ratio": ratio, "race_week": mk in race_weeks}
        if ("prescription", mk) not in have:
            before = db.total_changes
            _tr_write(db, "prescription", mk, (m + timedelta(days=6) - m).days, laid, ran,
                      (None if ratio is None else round(ratio - 1.0, 3)), None, payload, now)
            added["prescription"] += (db.total_changes > before)
        if ("override", mk) not in have and laid and ran >= TR_OVERRIDE_RATIO * laid and mk not in race_weeks:
            ci = db.execute("SELECT energy, sleep, stop_symptom FROM readiness WHERE date >= ? AND date < date(?, '+7 day')",
                            (mk, mk)).fetchall()
            payload_o = {**payload, "basis": TR_OVERRIDE_BASIS, "checkins": len(ci),
                         "any_heavy_or_poor": any((r["energy"] == "heavy" or r["sleep"] == "poor") for r in ci),
                         "any_stop": any(bool(r["stop_symptom"]) for r in ci)}
            before = db.total_changes
            _tr_write(db, "override", mk, 0, laid, ran, round(ran / laid - 1.0, 3), None, payload_o, now)
            added["override"] += (db.total_changes > before)

    # ── readiness calls (0.58.0) — did the check-in's own signal precede what happened that day? ──
    # Deterministic: the verdict the stored check-in implies (stop → red; heavy legs or poor sleep →
    # amber; else green), against the day's planned km and the km actually run. The first evidence
    # the readiness gate has ever produced about itself.
    for r in db.execute("SELECT date, energy, sleep, stop_symptom FROM readiness WHERE date < ? ORDER BY date",
                        (td.isoformat(),)).fetchall():
        d = r["date"]
        if ("readiness_call", d) in have or not d:
            continue
        try:
            dd = _date(d)
        except (ValueError, TypeError):
            continue
        if (td - dd).days > TR_SCAN_WEEKS * 7:
            continue
        verdict = 2 if r["stop_symptom"] else (1 if (r["energy"] == "heavy" or r["sleep"] == "poor") else 0)
        planned = None
        for pid, for_date, byweek in parsed:
            if not for_date or _date(for_date) > dd:
                continue
            row = db.execute("SELECT plan FROM plans WHERE id=?", (pid,)).fetchone()
            try:
                pl = json.loads(row["plan"] or "{}")
            except (ValueError, TypeError):
                continue
            for blk, v in pl.items():
                if isinstance(v, dict) and "weeks" in v:
                    for w in v["weeks"] or []:
                        for sess in w.get("sessions") or []:
                            if sess.get("date") == d:
                                planned = float(sess.get("km") or 0.0)
                if planned is not None:
                    break
            if planned is not None:
                break
        rr = db.execute("SELECT COALESCE(SUM(distance), 0) AS km FROM activities WHERE " + RUN_FAMILY_SQL +
                        " AND date = ?", (d,)).fetchone()
        ran = round(rr["km"], 1) if rr else 0.0
        completion = (None if planned is None else (1.0 if planned == 0 else round(min(ran / planned, 2.0), 3)))
        payload = {"date": d, "verdict": ["green", "amber", "red"][verdict], "energy": r["energy"],
                   "sleep": r["sleep"], "stop": bool(r["stop_symptom"]), "planned_km": planned, "ran_km": ran,
                   "completion": completion}
        before = db.total_changes
        _tr_write(db, "readiness_call", d, 0, verdict, completion, None, None, payload, now)
        added["readiness_call"] += (db.total_changes > before)

    # ── races: the final word, and the word eight weeks out ───────────────
    for o in db.execute("SELECT id, type, label, date, outcome FROM objectives "
                        "WHERE status='done' AND outcome IS NOT NULL").fetchall():
        if not o["date"] or _date(o["date"]) > td:
            continue
        try:
            oc = json.loads(o["outcome"] or "{}")
        except (ValueError, TypeError):
            continue
        actual_s = oc.get("actual_seconds") if oc.get("status") == "finished" else None
        if not actual_s:
            continue
        key = f"{o['date']}|{(o['type'] or '').lower()}"
        cands = _tr_race_plans(db, o["date"], o["type"], o["label"])
        if not cands:
            continue
        base = {"label": o["label"], "date": o["date"], "type": o["type"]}
        if ("race_final", key) not in have:
            pid, for_date, ft = cands[0]
            sc = score_finish(ft, actual_s)
            if sc:
                sc.update(base, plan_id=pid, for_date=for_date)
                lead = (_date(o["date"]) - _date(for_date)).days
                before = db.total_changes
                _tr_write(db, "race_final", key, lead, sc["p50_seconds"], actual_s,
                          sc["err_log"], sc["in_band"], sc, now)
                added["race_final"] += (db.total_changes > before)
        if ("race_t8", key) not in have:
            want = _date(o["date"]) - timedelta(days=TR_T8_DAYS)
            near = min(cands, key=lambda c: abs((_date(c[1]) - want).days))
            if abs((_date(near[1]) - want).days) <= TR_T8_TOL_DAYS:
                sc = score_finish(near[2], actual_s)
                if sc:
                    sc.update(base, plan_id=near[0], for_date=near[1])
                    lead = (_date(o["date"]) - _date(near[1])).days
                    before = db.total_changes
                    _tr_write(db, "race_t8", key, lead, sc["p50_seconds"], actual_s,
                              sc["err_log"], sc["in_band"], sc, now)
                    added["race_t8"] += (db.total_changes > before)
    db.commit()
    return added


def _tr_prescription(db, plan_id, week_start):
    """§TR-A — what the scored plan ASKED of that week, and what was actually run in it.

    The forecast error alone fuses two different failures that need opposite fixes: the model's
    physics being wrong, and the athlete not running the plan. Measured on my own four scored weeks,
    the whole 32–57% CTL under-prediction resolves to the second — the plans laid 24.5–38.4 km and the athlete
    ran 30.1–53.4 km, so given the volume it prescribed, the projector was roughly right. Publishing
    only "under-predicted by a median 45%" would invite a correction to the projector, which is the
    fixed-point trap already on the record. So the split is derived and published beside the error.

    Derived at READ time, on purpose: §TR's ledger is written once and never revised, and back-filling
    new keys into old payloads would either rewrite history or leave two row shapes. `plan_id` is
    already in the payload, so the laid week is recoverable from the plan JSON it was scored against.
    Returns (laid_km, ran_km) with either side None when it cannot be recovered."""
    laid = ran = None
    if plan_id and week_start:
        try:
            row = db.execute("SELECT plan FROM plans WHERE id=?", (plan_id,)).fetchone()
            if row:
                pl = json.loads(row["plan"] or "{}")
                for blk in ("rebase", "base", "build", "peak", "taper"):
                    for w in ((pl.get(blk) or {}).get("weeks") or []):
                        if w.get("start") == week_start:
                            laid = w.get("km")
                            break
                    if laid is not None:
                        break
        except (sqlite3.OperationalError, ValueError, TypeError):
            laid = None
    if week_start:
        try:
            r = db.execute(
                "SELECT COALESCE(SUM(distance), 0) AS km FROM activities "
                "WHERE sport=? AND date >= ? AND date < date(?, '+7 day')",
                (RUNNING_SPORT, week_start, week_start)).fetchone()
            ran = round(r["km"], 1) if r else None
        except sqlite3.OperationalError:
            ran = None
    return laid, ran


def track_record(db):
    """The scored history, shaped for display. Aggregates first, because the individual rows are
    anecdotes and the aggregate is the claim: how close the weekly fitness forecast runs, whether it
    is BIASED (a persistent sign, which is a model error) or merely noisy, and how often a finish
    band actually contained the finish."""
    try:
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM track_record ORDER BY kind, key").fetchall()]
    except sqlite3.OperationalError:
        rows = []      # the public box reads a copy; the table arrives with the private box's boot
                       # migration, and an empty scorecard is the honest answer until it does
    for r in rows:
        try:
            r["payload"] = json.loads(r["payload"] or "{}")
        except ValueError:
            r["payload"] = {}
    ctl = [r for r in rows if r["kind"] == "ctl_week"]
    races = [r for r in rows if r["kind"] in ("race_final", "race_t8")]
    # 0.58.0 — the wider ledger: bias per horizon, the prescription rows, the readiness calls, the overrides
    leads = {str(h): _tr_ctl_bias([r for r in rows if r["kind"] == k])
             for k, h in (("ctl_week7", 7), ("ctl_week14", 14), ("ctl_week", TR_LEAD_DAYS))}
    presc = [r for r in rows if r["kind"] == "prescription"]
    pratios = [r["payload"].get("ratio") for r in presc if r["payload"].get("ratio") is not None]
    rcalls = [r for r in rows if r["kind"] == "readiness_call"]
    def _rate(sel):
        xs = [r for r in rcalls if r["payload"].get("completion") is not None and sel(r)]
        return {"n": len(xs), "completed_rate": (round(sum(1 for r in xs if r["payload"]["completion"] >= 0.9) / len(xs), 3) if xs else None)}
    readiness = {"n": len(rcalls),
                 "green": _rate(lambda r: r["predicted"] == 0),
                 "amber_or_red": _rate(lambda r: r["predicted"] >= 1)}
    overrides = [r for r in rows if r["kind"] == "override"]
    # §TR-A — the prescription half of every scored week, derived beside the projection half.
    for r in ctl:
        laid, ran = _tr_prescription(db, r["payload"].get("plan_id"), r["key"])
        r["laid_km"], r["ran_km"] = laid, ran
        r["ran_ratio"] = (round(ran / laid, 3) if (laid and ran is not None and laid > 0) else None)
    ratios = [r["ran_ratio"] for r in ctl if r["ran_ratio"] is not None]
    errs = [r["err"] for r in ctl if r["err"] is not None]
    banded = [r for r in races if r["in_band"] is not None]
    out = {"ok": True,
           "ctl": {"n": len(ctl),
                   "mae": round(sum(abs(e) for e in errs) / len(errs), 2) if errs else None,
                   "bias": round(sum(errs) / len(errs), 2) if errs else None,
                   "close_rate": (round(sum(1 for e in errs if abs(e) <= TR_CTL_CLOSE) / len(errs), 3)
                                  if errs else None),
                   "close_within": TR_CTL_CLOSE,
                   # §SYM-A — the same errors read as a MEDIAN, in points and percent, with the
                   # horizon and the n. `bias` above is the mean; at n≈4 they can disagree, and when
                   # they do the median is the one to quote.
                   "forecast_bias": _tr_ctl_bias(ctl),
                   # §TR-A — the split. `bias` above is the fused number; these two say WHICH half
                   # moved. A median ran_ratio well over 1.0 means the plans were small and the
                   # projector was reading them correctly — a prescription finding, not a physics one.
                   "prescription": {"n": len(ratios),
                                    "median_ran_ratio": (round(sorted(ratios)[len(ratios) // 2], 3)
                                                         if ratios else None),
                                    "over_run": sum(1 for x in ratios if x > 1.05),
                                    "under_run": sum(1 for x in ratios if x < 0.95)},
                   "points": [{"week": r["key"], "predicted": r["predicted"], "actual": r["actual"],
                               "err": r["err"], "lead_days": r["lead_days"],
                               "laid_km": r["laid_km"], "ran_km": r["ran_km"],
                               "ran_ratio": r["ran_ratio"]} for r in ctl]},
           "races": [{"key": r["key"], "kind": r["kind"], "label": r["payload"].get("label"),
                      "date": r["payload"].get("date"), "type": r["payload"].get("type"),
                      "horizon_days": r["lead_days"], "in_band": (None if r["in_band"] is None
                                                                  else bool(r["in_band"])),
                      "p50_hms": r["payload"].get("p50_hms"), "err_pct": r["payload"].get("err_pct"),
                      "log_score": r["payload"].get("log_score"),
                      "lo_hms": r["payload"].get("lo_hms"), "hi_hms": r["payload"].get("hi_hms"),
                      "plan_id": r["payload"].get("plan_id"), "scored_at": r["scored_at"]}
                     for r in races],
           "leads": leads,
           "prescription_rows": {"n": len(presc),
                                 "median_ratio": (round(sorted(pratios)[len(pratios) // 2], 3) if pratios else None),
                                 "over_run": sum(1 for x in pratios if x > 1.05),
                                 "under_run": sum(1 for x in pratios if x < 0.95)},
           "readiness": readiness,
           "overrides": {"n": len(overrides), "rows": [{"week": r["key"], "ratio": round((r["err"] or 0) + 1.0, 2),
                                                        "checkins": r["payload"].get("checkins"),
                                                        "any_heavy_or_poor": r["payload"].get("any_heavy_or_poor"),
                                                        "any_stop": r["payload"].get("any_stop")} for r in overrides]},
           "summary": {"races_scored": len(races), "banded": len(banded),
                       "in_band": sum(1 for r in banded if r["in_band"]),
                       "in_band_rate": (round(sum(1 for r in banded if r["in_band"]) / len(banded), 3)
                                        if banded else None),
                       "lead_days": TR_LEAD_DAYS, "t8_days": TR_T8_DAYS}}
    return out


# §6s — post-race reckoning. Matches the race-day activity to the objective on the standard race
# distances (RACE_KM, defined once with the §FT1 speed axis that also solves against them — this
# used to be a second, identical literal here, so a distance added to one would silently not exist
# for the other), plus a best-effort goal-time parser (the `target` field is free-form: 'finish',
# '3:45', '42:00', 'sub-45'). H:MM vs MM:SS is disambiguated by race type (marathon/half = hours,
# 5k/10k = minutes); unparseable goals (incl. 'finish') return None, shown without a delta.
RECKON_WINDOW_WEEKS = 12   # §6s — how long after a race the scorecard keeps reckoning it


def _parse_goal_seconds(target, race_type):
    """Free-form goal string → seconds, or None if not a time ('finish', 'PB', unparseable)."""
    if not target:
        return None
    t = re.sub(r"^(sub-?|under\s*)", "", target.strip().lower()).strip()
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", t)
    if not m:
        if re.fullmatch(r"\d{1,3}", t) and race_type in ("5k", "10k"):
            return int(t) * 60                            # bare minutes for a short race ('sub-45' → 45:00)
        return None
    h_or_m, mid, sec = int(m.group(1)), int(m.group(2)), m.group(3)
    if sec is not None:                                   # H:MM:SS — unambiguous
        return h_or_m * 3600 + mid * 60 + int(sec)
    if race_type in ("marathon", "half"):                # H:MM for the long races
        return h_or_m * 3600 + mid * 60
    return h_or_m * 60 + mid                              # MM:SS for 5k/10k/custom


def _race_day_activity(db, race_date_iso, race_type):
    """The run that IS the race, with its status. Returns (row_or_None, status):
      • "finished" — a run within ±2 days whose distance is within 15% of the race distance. A race is a
        MAX effort, so when several near-distance runs qualify (a same-distance easy run can sit nearby
        for a short race) we pick nearest-date then FASTEST pace, not just nearest date.
      • "dnf" — no full-distance match, but a run ON race day that fell well short (≤75% of the distance):
        a did-not-finish, distinct from a missing sync.
      • (None, None) — DNS / not synced / a custom race with no standard distance to match on."""
    target_km = RACE_KM.get(race_type)
    if not target_km:
        return None, None
    rd = _date(race_date_iso)
    rows = db.execute(
        "SELECT id, date, date_time, distance, duration, elapsed_time FROM activities "
        "WHERE date BETWEEN ? AND ? AND " + RUN_FAMILY_SQL + " AND distance > 0 AND duration > 0",
        ((rd - timedelta(days=2)).isoformat(), (rd + timedelta(days=2)).isoformat())).fetchall()
    full = [r for r in rows if abs(r["distance"] - target_km) / target_km <= 0.15]
    if full:
        full.sort(key=lambda r: (abs((_date(r["date"]) - rd).days), r["duration"] / r["distance"]))
        return full[0], "finished"
    # §SJ fallback — a race recorded in CHUNKS (watch save mid-race + restart): no single row
    # matches, but a split-group's SUM does. Single-row match stays first — a split warm-up +
    # race day must resolve to the race part alone, never to warm-up+race summed.
    gfull = [g for g in _session_groups(rows) if len(g) > 1
             and abs(sum(p["distance"] for p in g) - target_km) / target_km <= 0.15]
    if gfull:
        gfull.sort(key=lambda g: (abs((_date(g[0]["date"]) - rd).days),
                                  sum(p["duration"] for p in g) / sum(p["distance"] for p in g)))
        g = gfull[0]
        big = max(g, key=lambda p: p["distance"])
        return {"id": big["id"], "date": g[0]["date"],
                "distance": round(sum(p["distance"] for p in g), 2),
                "duration": round(sum(p["duration"] for p in g)),
                # §33f-4 — carry a summed gun clock too, so a chunk-recorded race scores on the
                # same axis as a single-row one (parts without an elapsed contribute their moving time)
                "elapsed_time": round(sum(_race_seconds(p) for p in g))}, "finished"
    same_day_short = [r for r in rows if _date(r["date"]) == rd and r["distance"] <= target_km * 0.75]
    if same_day_short:
        return max(same_day_short, key=lambda r: r["distance"]), "dnf"   # how far they got
    return None, None


RACE_RESOLVE_GRACE_DAYS = 3   # §RL — sync lag allowance before a passed race with no run lapses


def resolve_passed_races(db, today=None):
    """§RL — the race lifecycle's missing transition: settle every 'upcoming' objective whose date has
    passed. Before this, a run race stayed 'upcoming' forever — dropped by select_chain (future-only)
    but never resolved, so the UI listed it as a goal and the schema's done/lapsed states were dead
    letters. Rules, from owned data only (`_race_day_activity`):
      • matched run (finished or dnf)      → 'done', outcome JSON records the result + goal comparison.
      • no match yet, within a grace window → left 'upcoming' (a missing sync isn't a DNS yet).
      • no match after the grace window     → 'lapsed' (matchable distance) — the race passed unrun;
        a 'custom' type has no distance to match on, so it settles 'done' with an unverified outcome
        rather than accusing the runner of skipping it.
    Idempotent and side-effect-bounded (only rows it transitions); returns the transitions. The plan
    itself is untouched — select_chain already ignores passed races, so plans stay byte-identical.
    Private-side only: the read-only mirror never writes."""
    if READONLY:
        return []
    today = today or datetime.now().date()
    if isinstance(today, str):
        today = _date(today)
    out = []
    rows = db.execute("SELECT * FROM objectives WHERE status='upcoming' AND date < ? "
                      "ORDER BY date", (today.isoformat(),)).fetchall()
    for o in rows:
        act, race_status = _race_day_activity(db, o["date"], o["type"])
        in_grace = (today - _date(o["date"])).days <= RACE_RESOLVE_GRACE_DAYS
        if act is None and race_status is None:
            if o["type"] in RACE_KM and in_grace:
                continue                       # matchable race, result may simply not be synced yet
            new_status = "done" if o["type"] not in RACE_KM else "lapsed"
            outcome = {"status": "unverified" if new_status == "done" else "unrun"}
        else:
            new_status = "done"
            goal_s = _parse_goal_seconds(o["target"], o["type"])
            actual_s = _race_seconds(act) if race_status == "finished" else None
            outcome = {"status": race_status, "activity_id": act["id"],
                       "actual_seconds": actual_s, "actual": _fmt_hms(actual_s),
                       "goal": o["target"], "goal_seconds": goal_s,
                       "beat": (None if (goal_s is None or actual_s is None) else actual_s <= goal_s),
                       "dnf_km": (round(act["distance"], 1) if race_status == "dnf" else None)}
            # §FT4 — score the engine's final pre-race prediction against the clock, into the
            # permanent record (the outcome JSON): the product's bet settles when the race does.
            pred = _ft_prediction_score(db, o["date"], o["type"], actual_s, o["label"])
            if pred:
                outcome["prediction"] = pred
        db.execute("UPDATE objectives SET status=?, outcome=?, resolved_at=? WHERE id=?",
                   (new_status, json.dumps(outcome), _now_iso(), o["id"]))
        out.append({"id": o["id"], "label": o["label"], "date": o["date"],
                    "status": new_status, "outcome": outcome})
    # §FT4 backfill — races that resolved BEFORE the scoring hook existed get their prediction
    # settled retroactively (idempotent: only rows still missing one; the ledger was always there,
    # the score just hadn't been read out of it).
    for o in db.execute("SELECT id, date, type, label, outcome FROM objectives "
                        "WHERE status='done'").fetchall():
        try:
            oc = json.loads(o["outcome"] or "{}")
        except (ValueError, TypeError):
            continue
        if oc.get("status") == "finished" and oc.get("actual_seconds") and "prediction" not in oc:
            pred = _ft_prediction_score(db, o["date"], o["type"], oc["actual_seconds"], o["label"])
            if pred:
                oc["prediction"] = pred
                db.execute("UPDATE objectives SET outcome=? WHERE id=?", (json.dumps(oc), o["id"]))
                out.append({"id": o["id"], "date": o["date"], "status": "done",
                            "outcome": oc, "backfilled_prediction": True})
    if out:
        db.commit()
    return out


_PLAN_VOLATILE = ("generated_at", "diff", "unchanged", "engine_running")


def _plan_identity(plan):
    """The plan with its timestamps and view-only annotations removed — what "the same answer"
    means for the A3 double-click test. Two regenerations seconds apart over the same inputs are
    identical here; a day change, a sync, a new objective or a changed setting are not."""
    return json.dumps({k: v for k, v in plan.items() if k not in _PLAN_VOLATILE}, sort_keys=True)


def regenerate(db, baseline=None, today=None, skip_if_unchanged=False):
    """Regenerate the plan, save a new version, and return it with a diff. If `baseline` (a
    plan computed for today BEFORE the triggering change) is given, diff against it so only the
    change's own effect shows. Otherwise fall back to the last saved plan (a manual regenerate
    has no 'before' action to isolate).

    `today` overrides the clock for the WHOLE regeneration — the race settlement and the plan — so a
    fixture built around a fixed date is judged on that date throughout. Production never passes it
    (and then this is byte-for-byte what it always was); without it, `resolve_passed_races` settled
    races against the process's day while `generate_plan` was given none either, which is how a
    seeded fixture ended up half-pinned (det/clock-purity).

    `skip_if_unchanged` (0.55.1, review A3) is the manual Generate button's flag: when the freshly
    computed plan is identical to the latest saved one (timestamps aside) no second row is written
    and the answer carries `unchanged: True`. The nightly never passes it — a new day is a new row
    even when nothing moved, because `for_date` is what the staleness label reads."""
    resolve_passed_races(db, today)   # §RL — settle any race that has passed before re-reading objectives
    prev_row = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    prev = json.loads(prev_row["plan"]) if prev_row else None
    if baseline is None:
        baseline = prev
    # §C (0.59.0) — the readiness token is the load-bearing gate of the deload governor; the engine
    # reads it only through this argument (the goldens and the CLI pass none, so nothing fires there).
    plan = generate_plan(db, today=today, permission=readiness_permission(db))
    if not plan.get("ok"):
        return plan
    if skip_if_unchanged and prev is not None and _plan_identity(plan) == _plan_identity(prev):
        plan["unchanged"] = True
    else:
        save_plan(db, plan)
    _deload_bank(db, plan)
    plan["diff"] = diff_plans(baseline, plan)
    return plan


def _deload_bank(db, plan):
    """§C — in automatic mode the engine's own retirement is banked as a write-once `deload` row the
    moment the plan is laid, so the decision outlives the check-in that unlocked it."""
    now = _now_iso()
    for k, v in (plan or {}).items():
        if not (isinstance(v, dict) and isinstance(v.get("weeks"), list)):
            continue
        for w in v["weeks"]:
            d = w.get("deload") or {}
            if d.get("record_pending") and d.get("week"):
                _tr_write(db, "deload", d["week"], 0, None, None, None, None,
                          {"retired": True, "source": "engine", "at": now,
                           "absorbed_frac": d.get("absorbed_frac"), "acwr": d.get("acwr"),
                           "gates": d.get("gates"), "mode": d.get("mode"), "bias": d.get("bias")}, now)
    db.commit()


def save_plan(db, plan):
    db.execute(
        "INSERT INTO plans (created_at, for_date, inputs, plan) VALUES (?,?,?,?)",
        (_now_iso(), datetime.now().strftime("%Y-%m-%d"),
         json.dumps(plan.get("shape", {})), json.dumps(plan)),
    )
    db.commit()


def seed_objectives(db):
    """Optionally seed ONE objective from SH_SEED_OBJECTIVE on a fresh DB (no objectives yet). Default
    is no seed — a self-hoster adds their race in the Objectives UI; with none the engine runs in
    maintenance mode."""
    if SEED_OBJECTIVE is None:
        return
    n = db.execute("SELECT COUNT(*) FROM objectives").fetchone()[0]
    if n == 0:
        o = SEED_OBJECTIVE
        db.execute(
            "INSERT INTO objectives (type,label,date,target,priority,status,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (o["type"], o["label"], o["date"], o["target"], o["priority"], "upcoming", _now_iso()),
        )
        db.commit()


# ── LLM adjustment layer (§6c) ───────────────────────────────────────────────
# Claude owns *language and judgment*; the deterministic engine (§6a) owns the numbers and
# clamps every suggestion. Design rules for everything in this section:
#   • OPTIONAL — the whole app must run with no ANTHROPIC_API_KEY. Each entry point degrades
#     to {"ok": False, "error": ...} and the deterministic paths keep working untouched.
#   • ADVISORY — the LLM proposes structured data; the engine/user validates before it lands.
#     We never let the model write the plan or invent numbers outside the guardrails.
# First capability: parse a runner's natural-language objective into the structured form the
# engine already validates (§5). More (plan explanation, qualitative readiness/adjustment) build
# on this same client + JSON-schema helper.

_anthropic_client = None
_anthropic_gen = -1      # the config generation `_anthropic_client` was built for (TECH-4)


def _anthropic():
    """Lazy Anthropic client. Returns None (never raises) when the SDK isn't installed or no
    key is set, so the rest of the app is unaffected."""
    global _anthropic_client, _anthropic_gen
    cfg = config()
    if not cfg.anthropic_api_key:
        return None
    # TECH-4 — the client belongs to the generation whose key built it, so a key changed in the
    # Settings window takes effect on the next call rather than at the next restart.
    if _anthropic_client is None or _anthropic_gen != cfg.generation:
        try:
            import anthropic
            _anthropic_client = anthropic.Anthropic(api_key=cfg.anthropic_api_key)
            _anthropic_gen = cfg.generation
        except Exception:
            return None
    return _anthropic_client


def llm_available():
    return _anthropic() is not None


def ai_enabled(db, feature):
    """§S5 (0.56.0) — is this AI feature switched on? Settings window → SH_AI_* env → the spec's
    default (narration and parsing on, judgment OFF: that is the switch that ships the athlete's own
    words about their body)."""
    spec = SETTINGS_BY_KEY.get("ai_" + feature)
    if spec is None:
        return False
    v, _ = _resolve_setting(db, spec)
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def _ai_off(feature):
    return jsonify(ok=False, ai_off=feature,
                   error=f"This AI feature ({feature}) is switched off in Settings → AI features. "
                         f"Nothing was sent."), 403


def llm_json(system, user, schema, effort="low", max_tokens=1024):
    """One structured-output call: returns a dict validated against `schema` (Claude's JSON is
    constrained by output_config.format), or {"ok": False, "error": ...} on any failure. Kept
    deliberately small — the engine, not the model, makes the numeric decisions."""
    client = _anthropic()
    if client is None:
        return {"ok": False, "error": "AI features aren't set up — add a Claude API key in Settings"}
    try:
        import anthropic
        resp = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": effort,
                           "format": {"type": "json_schema", "schema": schema}},
        )
        if resp.stop_reason == "refusal":
            return {"ok": False, "error": "LLM declined the request"}
        text = next((b.text for b in resp.content if b.type == "text"), "")
        data = json.loads(text)
        data["ok"] = True
        return data
    except anthropic.APIStatusError as e:  # auth, rate-limit, server, etc.
        return {"ok": False, "error": f"LLM error ({getattr(e, 'status_code', '?')})"}
    except Exception as e:
        return {"ok": False, "error": f"LLM error: {e}"}


OBJECTIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["5k", "10k", "half", "marathon", "custom"]},
        "label": {"type": "string", "description": "Short race name, e.g. 'Berlin Marathon'."},
        "date": {"type": "string", "format": "date",
                 "description": "Race day as YYYY-MM-DD. Resolve relative dates against today."},
        "target": {"type": "string",
                   "description": "Goal time like '3:55:00' or 'sub-45:00', or 'finish'."},
        "priority": {"type": "string", "enum": ["A", "B", "C"],
                     "description": "A=goal race (full taper/peak); B/C=tune-up."},
        "interpretation": {"type": "string",
                           "description": "One short sentence on how you read the request."},
        "confident": {"type": "boolean",
                      "description": "False if the date or target had to be guessed."},
    },
    "required": ["type", "label", "date", "target", "priority", "interpretation", "confident"],
    "additionalProperties": False,
}


def parse_objective_nl(text, today=None):
    """Turn 'sub-45 10k in October' / 'spring marathon, want to BQ' into a structured objective
    (§6c). Returns the parsed fields for the user to review — it does NOT save; the existing
    deterministic add path (which periodizes + validates) stays the single writer."""
    today = today or datetime.now().date().isoformat()
    system = (
        "You convert a runner's natural-language race goal into a structured training objective. "
        f"Today is {today}. Resolve relative dates ('in October', 'spring', 'next month') to a "
        "concrete YYYY-MM-DD; if only a month/season is given, pick a plausible race day in it and "
        "set confident=false. type is the distance bucket (use 'custom' for anything non-standard). "
        "target is a goal time ('3:55:00', 'sub-45:00') or 'finish' if none is stated. priority: "
        "A=goal race that gets a full taper and peak, B/C=tune-up; default a marathon to A and a "
        "short race to B unless the runner clearly marks it as their main goal. Keep label short. "
        "Never invent a target the runner didn't imply — use 'finish'."
    )
    out = llm_json(system, text.strip(), OBJECTIVE_SCHEMA, effort="low")
    if not out.get("ok"):
        return out
    # clamp to the engine's enums (belt-and-suspenders; schema already constrains these)
    if out.get("type") not in ("5k", "10k", "half", "marathon", "custom"):
        out["type"] = "custom"
    if out.get("priority") not in ("A", "B", "C"):
        out["priority"] = "A"
    return out


# Qualitative adjustment (§6c) — the heart of the layer: free-text input the numeric engine
# can't model → an LLM proposal → CLAMPED by the engine before it touches the plan.
ADJUSTMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "situation": {"type": "string",
                      "enum": ["niggle_injury", "illness", "travel", "fatigue",
                               "feeling_good", "life_stress", "other"]},
        "volume_multiplier": {"type": "number",
                              "description": "Fraction of planned load to keep over the window, "
                              "0..1 (0=full rest, 0.5=half, 1=no change). You may only REDUCE or "
                              "hold — never above 1; the plan already ramps to the ACWR ceiling."},
        "scope_days": {"type": "integer",
                       "description": "How many days forward, including today, this applies (1..28)."},
        "easy_only": {"type": "boolean",
                      "description": "Force easy effort over the window (drop any quality)."},
        "medical_flag": {"type": "boolean",
                         "description": "True if the symptom warrants a doctor — ESPECIALLY a return "
                         "of being unable to sustain easy effort / having to stop mid-run, or chest "
                         "pain, dizziness, fainting. When unsure about cardiac/exertional symptoms, "
                         "err toward true."},
        "summary": {"type": "string", "description": "One plain sentence: what you changed and why."},
        "reply": {"type": "string",
                  "description": "A warm, specific one-or-two-sentence reply spoken to the runner. For "
                  "a pure reflection (no load change) this is the whole response — acknowledge what they "
                  "felt and, where it fits, affirm it with the plan's own logic. For a real "
                  "adjustment, say clearly what you're proposing and why."},
    },
    "required": ["situation", "volume_multiplier", "scope_days", "easy_only", "medical_flag",
                 "summary", "reply"],
    "additionalProperties": False,
}


def is_noop_adjustment(d):
    """True when a directive would change nothing about the forward plan — i.e. it's a
    reflection ('felt great', 'on plan'), not a real ease/hold/medical signal. The engine
    can only ever *reduce* load, so multiplier ≥ 1 with no easy-only and no medical flag is a
    no-op. Such inputs must NOT be saved as an 'active adjustment' (that's the §6c bug that
    rendered a 1.0 multiplier as 'Load eased to 100% of plan')."""
    try:
        m = float(d.get("volume_multiplier", 1.0))
    except (TypeError, ValueError):
        m = 1.0
    return m >= 1.0 and not d.get("easy_only") and not d.get("medical_flag")


def clamp_adjustment(d, today):
    """The ENGINE's guardrail over the LLM proposal (§6c invariant). Force the directive into
    safe bounds — multiplier ∈ [0,1] (reduce-only, can never add load past the ACWR-bounded
    plan), window ∈ [1,28] days, medical flag ⇒ full rest. Returns (directive, clamp_note)."""
    from datetime import timedelta
    notes = []
    try:
        m = float(d.get("volume_multiplier", 1.0))
    except (TypeError, ValueError):
        m = 1.0
    cm = min(1.0, max(0.0, m))
    if abs(cm - m) > 1e-9:
        notes.append(f"load ×{m:g}→×{cm:g} (engine allows 0–1, reduce-only)")
    try:
        sd = int(d.get("scope_days", 1))
    except (TypeError, ValueError):
        sd = 1
    csd = min(28, max(1, sd))
    if csd != sd:
        notes.append(f"window {sd}→{csd} days (max 28)")
    medical = bool(d.get("medical_flag"))
    if medical and cm > 0:
        cm = 0.0
        notes.append("symptom flagged → full rest + see your doctor")
    directive = {
        "situation": d.get("situation", "other"),
        "volume_multiplier": round(cm, 2),
        "scope_days": csd,
        "easy_only": bool(d.get("easy_only")) or cm < 1.0,
        "medical_flag": medical,
        "summary": d.get("summary", ""),
        "applies_from": today,
        "applies_until": (_date(today) + timedelta(days=csd - 1)).isoformat(),
    }
    return directive, (" · ".join(notes) if notes else None)


def propose_adjustment(text, today=None, easy_pace=None):
    """§6c — read a masters runner's free-text status and decide what it is. Two outcomes,
    classified by the engine (not the model) from the clamped directive:
      • a *reflection* ('felt great', 'missed the joy of finishing') → kind='log': nothing to
        change, just a warm reply that affirms it with the plan's own logic. Routed to the
        session journal, never saved as an adjustment.
      • a real *adjustment* ('knee's sore', 'travelling Mon–Fri') → kind='adjust': a bounded,
        engine-clamped directive the user confirms via apply.
    Proposal only — nothing is saved here."""
    today = today or datetime.now().date().isoformat()
    pace_line = (
        f"Their engine-set EASY target is ~{easy_pace}/km — and the plan's premise is that easy days "
        "habitually run faster than that are really THRESHOLD effort. If they reflect that an "
        "easier/slower run felt better or more sustainable, AFFIRM it: that's exactly what the plan is "
        "for. "
    ) if easy_pace else ""
    _ctx = config().athlete_context
    ctx_line = f"Athlete context: {_ctx}. " if _ctx else ""
    system = (
        "You read a runner's free-text status. Most days it's a REFLECTION on how a run felt "
        "(no change needed); sometimes it's a real signal to ease back. "
        f"Today is {today}. " + ctx_line + pace_line +
        "You can ONLY ease or hold load (volume_multiplier 0..1) and force easy effort; you CANNOT "
        "add load — the deterministic engine already ramps to the ACWR ceiling, so a positive "
        "reflection ('feeling great') keeps them on plan (multiplier 1, easy_only false): it does NOT "
        "unlock more, and it is NOT an adjustment. Only set multiplier<1 or easy_only=true for a "
        "genuine reason to back off. Map a real situation to a sensible multiplier and forward window: "
        "a minor niggle ~0.6 for a few days, illness/fever 0 until better, travel to whatever's "
        "realistic, general fatigue ~0.7 short. Set medical_flag=true for a stop-the-run exertional "
        "symptom, chest pain, dizziness or fainting — when unsure about cardiac/exertional "
        "symptoms, err toward true. Always write `reply` directly to them. You never diagnose or give "
        "medical advice; you flag and defer to their doctor."
    )
    out = llm_json(system, text.strip(), ADJUSTMENT_SCHEMA, effort="low")
    if not out.get("ok"):
        return out
    directive, clamp = clamp_adjustment(out, today)
    kind = "log" if is_noop_adjustment(directive) else "adjust"
    return {"ok": True, "kind": kind, "reply": out.get("reply", ""),
            "note": text.strip(), "directive": directive, "clamp": clamp}


def _save_adjustment(db, note, directive):
    """Persist `directive` as the active adjustment, honouring the §H3 dominant medical track:
      • a MEDICAL hold supersedes everything (any prior hold) and becomes the dominant active row;
      • a ROUTINE ease deactivates other ROUTINE rows but LEAVES a medical hold in force — applying a
        routine adjustment can never silently release a medical halt (only an explicit clear or a new
        medical hold does). One routine + at most one medical may be active at once; the medical row
        wins every read (active_adjustment / active_medical_halt)."""
    medical = 1 if directive.get("medical_flag") else 0
    cd = datetime.now().date().isoformat()   # §PRO3 — stamp the clear date as a hold leaves force
    if medical:
        db.execute("UPDATE adjustments SET active=0, cleared_at=COALESCE(cleared_at,?) WHERE active=1", (cd,))
    else:                                                                       # spare the hold
        db.execute("UPDATE adjustments SET active=0, cleared_at=COALESCE(cleared_at,?) "
                   "WHERE active=1 AND medical=0", (cd,))
    db.execute(
        "INSERT INTO adjustments (created_at, note, directive, applies_from, applies_until, active, medical) "
        "VALUES (?,?,?,?,?,1,?)",
        (_now_iso(), note, json.dumps(directive),
         directive["applies_from"], directive["applies_until"], medical))


# Readiness judgment (§6c×§6d) — the LLM turns HRV + the check-in (incl. free text) into the
# amber/red call; the engine keeps a non-softenable FLOOR (the LLM may only escalate caution).
READINESS_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["green", "amber", "red"]},
        "action": {"type": "string", "description": "One sentence: what to do training-wise today."},
        "reasons": {"type": "array", "items": {"type": "string"},
                    "description": "A few short bullets behind the call."},
        "stop_symptom_detected": {"type": "boolean",
                                  "description": "True if the free-text note describes having to STOP "
                                  "mid-run / being unable to sustain easy effort, or chest pain, "
                                  "dizziness, or fainting — the 2025 exertional-intolerance pattern."},
    },
    "required": ["verdict", "action", "reasons", "stop_symptom_detected"],
    "additionalProperties": False,
}


def _session_brief(session):
    """§H6 — one line describing today's PRESCRIBED session, for the readiness narrator.

    Without it the narrator was writing the card blind. `llm_readiness` received HRV, legs, sleep and
    the free-text note and nothing about the day, so on a 4×2min VO₂ day it produced "run as planned
    at an easy, conversational effort" — green's verb with amber's qualifier, over a session
    prescribed at interval pace. The runner reads that beside a card that says INTERVAL SESSION."""
    if not session:
        return "unknown (no plan for today)"
    kind = (session.get("kind") or "").replace("_", " ") or "run"
    if kind == "rest":
        return "REST — nothing prescribed today"
    bits = [f"{kind.upper()}"]
    if session.get("km"):
        bits.append(f"{session['km']} km")
    if session.get("pace_zone"):
        bits.append(f"at {session['pace_zone']}")
    if session.get("note"):
        bits.append(f"— {str(session['note'])[:110]}")
    return " ".join(bits)


def llm_readiness(hrv, energy, sleep, note, session=None):
    """Judgment call from today's signals + free text. Returns the LLM's proposed verdict; the
    engine (assess_readiness) clamps it to its safety floor before anything is shown."""
    state = hrv.get("state")
    hrvtxt = (f"baseline {hrv.get('baseline')} vs normal band {hrv.get('band')} → {state}"
              if state else "no HRV data")
    user = (f"HRV: {hrvtxt}\nLegs/energy: {energy}\nSleep: {sleep}\n"
            f"Today's PRESCRIBED session: {_session_brief(session)}\n"
            f"Their note: {note.strip() if note else '(none)'}")
    system = (
        "You make a daily training-readiness call (green/amber/red) for a runner rebuilding aerobic "
        "fitness. " + (f"Athlete context: {config().athlete_context}. "
                       if config().athlete_context else "") +
        "green=run today's prescribed session AT ITS PRESCRIBED INTENSITY (if it is an interval, "
        "tempo or marathon-pace session, say so — never tell them to run it easy or conversational; "
        "that is what amber means, and softening a hard session IS a prescription change you may not "
        "make), amber=hold (easy only, no progression), red=easy walk or rest. Weigh HRV, "
        "legs, sleep, and especially their free-text note — that's where nuance the numbers miss shows "
        "up. You may only ESCALATE caution beyond the obvious; a separate deterministic floor already "
        "enforces the minimums (one poor signal ⇒ at least amber, two ⇒ at least red), so don't be "
        "afraid to be cautious. Set stop_symptom_detected=true if the note hints at having to stop "
        "mid-run / can't sustain easy effort, or any chest pain/dizziness/fainting; err toward true "
        "for cardiac/exertional signs. Never diagnose; you flag and defer to their doctor. Keep action "
        "to one sentence."
    )
    return llm_json(system, user, READINESS_SCHEMA, effort="low")


# Plan explanation (§6c) — narrate the already-computed plan and the *why* behind each change,
# in plain language. Read-only: the LLM explains the engine's numbers, it never alters them.
EXPLAIN_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string",
                     "description": "One plain sentence: current shape → where this plan leads."},
        "points": {"type": "array", "items": {"type": "string"},
                   "description": "3–6 short plain-language bullets explaining the plan's logic."},
        "change_note": {"type": "string",
                        "description": "What the most recent re-plan/adjustment did and why; "
                        "empty string if nothing notable changed."},
    },
    "required": ["headline", "points", "change_note"],
    "additionalProperties": False,
}


def _phase_keys(plan):
    """The phase keys a plan actually carries, in road order, re-base excluded: the §6q keyed phases
    (chain segments like bridge1/peak1 included), or the classic four for a LEGACY saved plan whose
    phases carry no keys — the same fallback `_plan_all_weeks` applies."""
    keys = [ph.get("key") for ph in plan.get("phases", []) if ph.get("key") and ph.get("key") != "rebase"]
    return keys or ["base", "build", "peak", "taper"]


def _phase_block_summary(block):
    """Compact per-phase view for the explainer (§6f Step F): volume range, the quality kinds the
    polarized model placed, projected end fitness, and how many weeks are already frozen/done."""
    if not block or not block.get("weeks"):
        return None
    ws = block["weeks"]
    kms = [w.get("intent_km", w.get("km")) for w in ws]
    quality = sorted({s["kind"] for w in ws for s in w.get("sessions", []) if s.get("reps")})
    return {"weeks": len(ws), "km_range": [min(kms), max(kms)] if kms else None,
            "quality": quality or None, "end_ctl": block.get("end_ctl"),
            "frozen_done_weeks": sum(1 for w in ws if w.get("frozen"))}


def _plan_summary_for_llm(plan, diff):
    """Compact, grounded view of the engine's plan for the explainer — numbers only, no prose to
    parrot, so the model explains rather than invents."""
    # whole-road weeks (every phase, pk-tagged) — an assertive plan has NO re-base weeks, and the
    # explainer must narrate the road that exists, not an empty Phase 0
    weeks = [f"{w.get('pk','?')} wk{w['wk']}: {w['km']}km/{w['runs']} runs, end-ACWR~{w.get('proj_acwr')}"
             + (" [eased]" if w.get("adjusted") else "") + (" [clipped-to-ACWR]" if w.get("clipped") else "")
             + (" [frozen/done]" if w.get("frozen") else "")
             for w in _plan_all_weeks(plan)]
    # `bd7df91` (2026-07-04) moved the week list onto _plan_all_weeks and dropped this binding while the
    # re-base fields below kept reading it: every /api/plan/explain answered 502 "name 'rb' is not
    # defined" for seven weeks — invisible to the LLM-gated det on a keyless box (det/plan-summary now
    # builds this summary without a key). An assertive plan has no re-base: the fields read None.
    rb = plan.get("rebase") or {}
    return {
        "mode": plan.get("mode"),
        "objective": plan.get("objective"),
        # drop `estimate_ctl` — the generic optimistic fallback — so the narration can't anchor on
        # it and inflate the race-day CTL; `projected_race_ctl` (the real chained projection) is the
        # one authoritative number (§6f Step E/F; caught by the real-key plan-explain self-test).
        "feasibility": {k: v for k, v in (plan.get("feasibility") or {}).items()
                        if k != "estimate_ctl"},
        "phases": plan.get("phases"),
        "phase_blocks": {k: _phase_block_summary(plan.get(k))      # §6f Step F — the whole phase path,
                         for k in _phase_keys(plan)},              # chain segments included (0.27.1)
        "projected_race_ctl": (plan.get("feasibility") or {}).get("projected_ctl"),
        "shape_now": plan.get("shape"),
        "rebase_start": rb.get("start"),
        "rebase_end_ctl": rb.get("end_ctl"),
        "rebase_end_atl": rb.get("end_atl"),
        "regime": plan.get("regime"),                # §PRO3 — caution vs assertive build posture + reason
        "weeks": weeks,
        "easy_pace": plan.get("pace_zones", {}).get("easy_top"),
        "engine_note": plan.get("note"),
        "active_adjustment": plan.get("adjustment"),
        "last_replan": diff,
    }


# TECH-7 — one narration per (plan, diff, athlete context). `api_plan_explain` was an LLM call PER
# CLICK on a button whose answer cannot change until the plan does: same plan id, same diff, same
# prompt, same tokens, same seconds of waiting. The cache key is exactly what the answer depends on —
# the plan row's id (a regeneration INSERTs a new row, so a new plan is a new key by construction),
# a digest of the diff argument, and the athlete context, which is interpolated into the system
# prompt and is the one setting that can change the answer without the plan moving. A FAILED call is
# never cached: an API hiccup must not be pinned to the plan for the rest of its life. Bounded and
# in-process — a restart simply re-earns it, which is the right trade for a cache with no correctness
# duty. Locked by `det/explain-cache`.
_EXPLAIN_CACHE = {}
_EXPLAIN_CACHE_MAX = 8
_explain_lock = threading.Lock()


def _explain_key(plan_id, diff, context):
    payload = json.dumps({"d": diff, "c": context}, sort_keys=True, default=str)
    return (plan_id, hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16])


def explain_plan(db, diff=None, fresh=False):
    """§6c — plain-language 'why' for the latest plan (and the most recent change).

    Cached by (plan id, diff, athlete context) — see TECH-7 above. `fresh=True` re-rolls: the
    narration is a generative answer, and the athlete is entitled to ask for another one."""
    row = db.execute("SELECT id, plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return {"ok": False, "error": "no plan yet — generate one first"}
    key = _explain_key(row["id"], diff, config().athlete_context)
    if not fresh:
        with _explain_lock:
            hit = _EXPLAIN_CACHE.get(key)
        if hit is not None:
            out = json.loads(hit)          # a copy per caller: nobody mutates the cached answer
            out["cached"] = True
            return out
    try:
        plan = json.loads(row["plan"])
    except (ValueError, TypeError):
        return {"ok": False, "error": "plan unreadable"}
    system = (
        "You explain an already-computed running plan to its owner — a runner rebuilding toward a goal "
        "race — in plain, warm, concrete language. " +
        (f"Athlete context: {config().athlete_context}. " if config().athlete_context else "") +
        "The numbers are FIXED by a deterministic "
        "sports-science engine: never change, recompute, or invent any; your only job is the 'why'. "
        "Cover where their current shape sits, why the re-base is easy-dominant (an easy day run faster "
        "than the easy target is really threshold effort — running slower IS the work), how weekly load "
        "ramps while projected ACWR stays in the safe band, and where the goal stands "
        "(finishing healthy vs a time near their PB). Walk the WHOLE phase path in phase_blocks: Base "
        "grows easy aerobic volume with a light cruise-tempo on-ramp; Build adds the specific work — "
        "a mid-week VO₂ session plus a marathon-pace finish on the long run, and on the assertive road "
        "every other Build and Peak week also carries a continuous threshold run on the freshest mid-week "
        "day, cut from that day's easy run; "
        "Peak sharpens at race pace; Taper drops volume to arrive fresh. Stress that it stays POLARIZED (~80%+ easy every week — the "
        "hard work is a small, concentrated slice, never a target to fill). CRITICAL — race-day "
        "fitness: state ONLY projected_race_ctl, exactly as given. Do NOT compute, extrapolate, or "
        "estimate CTL growth yourself: a naive 3–4%/week extrapolation is WRONG here because the ACWR "
        "ceiling caps real growth far below that — which is the whole reason projected_race_ctl is so "
        "much lower than a back-of-envelope guess, and why the goal is finishing, not a PB. Never cite "
        "a CTL above projected_race_ctl. (You may mention a phase's end_ctl from phase_blocks when "
        "walking the path, but the race-day number is projected_race_ctl alone.) If any "
        "phase shows frozen_done_weeks, note those weeks are completed and carried verbatim — the past "
        "isn't rewritten, only the road ahead. If regime.mode is "
        "'assertive', note the plan follows their measured form and rides the safe "
        "ACWR headroom to build fitness as fast as is safe; if "
        "'caution', it's the conservative post-illness posture and regime.reason names the medical/"
        "symptom evidence that triggered it. If last_replan or "
        "active_adjustment is set, explain what changed and why in change_note (else empty string). "
        "Encouraging, specific, never medical advice. Keep bullets short."
    )
    out = llm_json(system, json.dumps(_plan_summary_for_llm(plan, diff)),
                   EXPLAIN_SCHEMA, effort="low", max_tokens=1200)
    if out.get("ok"):                      # only a real answer is worth keeping
        with _explain_lock:
            _EXPLAIN_CACHE[key] = json.dumps(out)
            while len(_EXPLAIN_CACHE) > _EXPLAIN_CACHE_MAX:
                _EXPLAIN_CACHE.pop(next(iter(_EXPLAIN_CACHE)))      # oldest out first
    out["cached"] = False
    return out


# Multi-objective conflict adjudication (§6c) — when ≥2 upcoming A-races compete, the LLM advises
# which should be the true peak and which to demote to a tune-up. ADVISORY: it recommends priority
# changes; the user applies them, then the deterministic engine periodizes from the result.
ADJUDICATE_SCHEMA = {
    "type": "object",
    "properties": {
        "primary_id": {"type": "integer", "description": "Objective id to treat as the main A-race (the peak)."},
        "recommendations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "label": {"type": "string"},
                    "suggested_priority": {"type": "string", "enum": ["A", "B", "C"]},
                    "reason": {"type": "string", "description": "One short sentence."},
                },
                "required": ["id", "label", "suggested_priority", "reason"],
                "additionalProperties": False,
            },
        },
        "summary": {"type": "string", "description": "One plain sentence on the call."},
    },
    "required": ["primary_id", "recommendations", "summary"],
    "additionalProperties": False,
}


def adjudicate_objectives(db, today=None):
    """§6c — judgment over competing A-races. Returns a priority recommendation per objective; the
    engine still owns periodization (it anchors to the nearest A and demotes the rest to tune-ups)."""
    today = today or datetime.now().date().isoformat()
    objs = [dict(r) for r in db.execute(
        "SELECT id,type,label,date,target,priority FROM objectives "
        "WHERE status='upcoming' ORDER BY date").fetchall()]
    future = [o for o in objs if o["date"] > today]
    if sum(1 for o in future if o["priority"] == "A") < 2:
        return {"ok": False, "error": "no A-race conflict to adjudicate"}
    snap = db.execute("SELECT effective_vo2max, fitness FROM shape_snapshots "
                      "ORDER BY snapshot_date DESC LIMIT 1").fetchone()
    shape = ({"effective_vo2max": snap["effective_vo2max"], "ctl": snap["fitness"]}
             if snap else {})
    for o in future:
        o["weeks_away"] = max(0, (_date(o["date"]) - _date(today)).days // 7)
    ctx = {"today": today, "shape": shape,
           "objectives": [{k: o[k] for k in ("id", "type", "label", "date", "target",
                                             "priority", "weeks_away")} for o in future]}
    system = (
        "You adjudicate competing race goals for a runner rebuilding toward a goal race. " +
        (f"Athlete context: {config().athlete_context}. " if config().athlete_context else "") +
        "A true A-race earns a full taper and peak — you CANNOT "
        "peak for two races within ~4 weeks of each other, so the nearer/secondary one should drop to "
        "a B/C tune-up subordinated to the main goal. Well-separated A-races (months apart) can stand "
        "as sequential peaks. Finishing the goal race healthy is the real prize; "
        "weigh that, the runway, and current shape. Recommend exactly one primary_id (the peak) and a "
        "suggested_priority + one-line reason for EVERY objective given. Only re-rank the objectives "
        "provided — never invent races. You advise; the engine periodizes from the priorities they keep."
    )
    out = llm_json(system, json.dumps(ctx), ADJUDICATE_SCHEMA, effort="medium", max_tokens=1200)
    if not out.get("ok"):
        return out
    valid_ids = {o["id"] for o in future}
    out["recommendations"] = [r for r in out.get("recommendations", [])
                              if r.get("id") in valid_ids
                              and r.get("suggested_priority") in ("A", "B", "C")]
    if out.get("primary_id") not in valid_ids:
        out["primary_id"] = None
    return out


# ── Readiness gate (§6d) ─────────────────────────────────────────────────────
# Decides whether to run today's prescribed session as-is, soften it, or rest. Combines an
# objective HRV signal (hrvBaseline vs its normal band, from statistics/current — the only
# readiness metric the personal REST API exposes; RHR/sleep trends are MCP-only) with a
# subjective daily check-in. The check-in is the safety-critical input: a returning
# "had-to-stop" exertional symptom RED-flags the day and halts the plan (calibrated on my 2025
# history; the halt WORDING is generic since 0.27.0 — the product ships to other runners, log §70).
READINESS_ENERGY = ("good", "ok", "heavy")   # the check-in vocabulary — the UI's three legs options;
READINESS_SLEEP = ("good", "ok", "poor")     # the engine tests "heavy" / "poor", the API rejects the rest
def hrv_signal(db):
    """Objective HRV readiness from the latest shape snapshot: 'low' | 'ok' | 'high' | None."""
    row = latest_snapshot(db)
    if not row:
        return {"state": None}
    # §SH137 — while Runalyze's shape reading is withheld the stored baseline predates the gap; it must
    # not be read as today's (§H7: absence is not a declaration).
    try:
        gap = json.loads(get_meta(db, HEALTH_GAP_KEY) or "null")
    except ValueError:
        gap = None
    if isinstance(gap, dict) and gap.get("open") and gap.get("shape_withheld"):
        return {"state": None, "withheld": True}
    # `raw` is a nullable TEXT column: every sync-written row carries the payload, but a row written
    # by any other path (a fixture, a partial write, an import) can hold NULL — and a bare
    # json.loads(None) raises TypeError out of a READINESS read, i.e. the safety-critical card 500s
    # over a missing nice-to-have. Same `or "{}"` guard the other raw readers already use.
    try:
        s = json.loads(row["raw"] or "{}")
    except ValueError:                      # malformed payload — no HRV signal, not a broken page
        return {"state": None}
    b, rng = s.get("hrvBaseline"), s.get("hrvNormalRange")
    if b is None or not rng:
        return {"state": None}
    lo, hi = rng
    state = "low" if b < lo else "high" if b > hi else "ok"
    return {"state": state, "baseline": round(b, 1),
            "band": [round(lo, 1), round(hi, 1)]}


# §H2 — a deterministic keyword backstop for the free-text readiness note. The LLM net
# (llm_readiness, below) only runs when a key is configured; the live NAS runs llm:false, so without
# this the free-text safety catch is DEAD in production and a symptom typed into the note (rather than
# ticked in the checkbox) sails through green. Curated, high-precision exertional/cardiac phrases.
# Deliberately NO negation guard: on a cardiac net a missed symptom is the catastrophe and a false
# halt is merely recoverable, so we bias to catch ("didn't seem bad but my chest got tight and I had
# to stop" must still fire). The LLM, when present, adds nuance ON TOP of this floor — it can escalate
# but the floor itself is non-softenable.
_STOP_SYMPTOM_PHRASES = (
    "chest pain", "chest tight", "tight chest", "chest pressure", "chest pound",
    "tightness in my chest", "pressure in my chest", "pressure in chest",
    "couldn't breathe", "could not breathe", "couldnt breathe", "can't breathe", "cant breathe",
    "cannot breathe", "couldn't catch my breath", "couldnt catch my breath",
    "passed out", "blacked out", "blackout", "black out", "faint", "collapse",
    "had to stop", "forced to stop", "couldn't continue", "could not continue", "couldnt continue",
    "heart racing", "racing heart", "heart pounding", "pounding heart", "palpitation",
    "irregular heartbeat", "skipped beat",
    "dizz", "light headed", "lightheaded", "light-headed",
)


def _deterministic_stop_symptom(note):
    """True if the free-text note contains a curated exertional/cardiac stop-symptom phrase.
    Substring match on the lowercased note; works with no LLM (the production path). See §H2 above."""
    if not note:
        return False
    t = note.lower()
    return any(p in t for p in _STOP_SYMPTOM_PHRASES)


_SOFTENING_RE = re.compile(r"\b(easy|easily|conversational|gentle|gently|relaxed|comfortable|"
                           r"comfortably|steady|recovery)\b", re.I)
_HARD_KINDS = ("interval", "tempo", "threshold", "long_mp", "race", "quality", "fartlek", "hills", "race_pace")


def _guard_session_action(text, verdict, session, engine_action):
    """§H6 — the narration may not soften a hard session that the verdict just cleared.

    ENGINE_SCIENCE §9 lets the LLM narrate and ESCALATE caution, never prescribe. The deterministic
    clamp above enforces that on the VERDICT; the prose was never checked, so "run as planned at an
    easy, conversational effort" over a 4×2min VO₂ day passed straight through — a de-facto
    prescription change wearing a green light. §9's own rule is that a boundary needs a
    deterministic gate and not a prompt: a prompt is a stress test, not a tooth. So on GREEN with a
    hard session prescribed, an action that tells the runner to take it easy is dropped for the
    engine's own wording. Amber and red are untouched — there "easy" is exactly the right word, and
    the LLM escalating is the behaviour we want."""
    if verdict != "green" or not text:
        return text or engine_action
    kind = ((session or {}).get("kind") or "").lower()
    if not any(h in kind for h in _HARD_KINDS):
        return text
    return engine_action if _SOFTENING_RE.search(text) else text


def assess_readiness(db, checkin, session=None):
    """Combine the HRV signal + the day's check-in → a traffic-light verdict + action.
    GREEN proceed · AMBER hold (keep easy, no progression) · RED rest/walk (and, on a
    returning stop-symptom, HALT the plan and advise the doctor)."""
    hrv = hrv_signal(db)
    # §H7 — ABSENCE IS NOT A DECLARATION. These defaulted to "ok", so a day with no check-in was
    # scored as though the athlete had reported ok legs and ok sleep, and the card then printed
    # "All signals normal" over a day on which nothing at all was reported. On 2026-08-25 that was
    # the live state: no check-in since 2026-07-04 AND no HRV since 2026-08-15, and the card still
    # read green / "All signals normal" — a confident sentence about zero evidence. The verdict
    # itself is left alone (green here means "run the plan", and easing a plan on no evidence is the
    # same error pointing the other way); what changes is that the card may no longer claim a
    # signal was reported when it was not. Downstream tests are unaffected: the poor-count below
    # keys off the exact strings "heavy"/"poor", which None never was.
    energy = (checkin or {}).get("energy") or None
    sleep = (checkin or {}).get("sleep") or None
    stop = bool((checkin or {}).get("stop_symptom"))
    note = (checkin or {}).get("note", "")
    reasons = []

    if stop:
        return {"verdict": "red", "halt": True, "hrv": hrv,
                "action": "Stop — do not train. A stop-the-run exertional symptom was flagged: rest "
                          "and contact your doctor before resuming.",
                "reasons": ["A 'had-to-stop' exertional symptom was flagged"]}

    if _deterministic_stop_symptom(note):  # §H2 — non-softenable floor, runs with or without the LLM
        return {"verdict": "red", "halt": True, "hrv": hrv,
                "action": "Stop — your note describes a stop-the-run exertional symptom (chest pain, "
                          "breathlessness, dizziness, fainting, having to stop). Rest and contact your "
                          "doctor before resuming.",
                "reasons": ["A stop-the-run exertional symptom was detected in your note"],
                "source": "engine"}

    poor = 0
    if hrv["state"] == "low":
        poor += 1; reasons.append("HRV below its normal band")
    if energy == "heavy":
        poor += 1; reasons.append("Legs/energy feel heavy")
    if sleep == "poor":
        poor += 1; reasons.append("Poor sleep")

    if poor >= 2:
        floor, action = "red", ("Easy walk or full rest today — two readiness signals are "
                                "down. Don't force the session; let it come back.")
    elif poor == 1:
        floor, action = "amber", ("Hold today — keep it easy and skip any progression "
                                  "(no strides/longer run). Re-assess tomorrow.")
    else:
        floor, action = "green", "Good to go — run today's prescribed session as planned."
    # §H7 — publish WHICH signals actually informed this, so no reader has to assume (the house rule
    # that a decision variable is published rather than reconstructed).
    signals = {"hrv": "reported" if hrv.get("state") else "missing",
               "energy": "reported" if energy else "missing",
               "sleep": "reported" if sleep else "missing"}
    evidence = sum(1 for v in signals.values() if v == "reported")
    if reasons:
        all_clear = None
    elif evidence == 0:
        all_clear = ("Nothing checked in today and no HRV reading, so this follows the plan "
                     "rather than a readiness read")
    elif evidence < len(signals):
        missing = ", ".join(k for k, v in signals.items() if v == "missing")
        all_clear = f"Nothing flagged in what was reported (no {missing} today)"
    else:
        all_clear = "All signals normal"
    if floor == "green" and evidence == 0:
        action += " No check-in today, so nothing has confirmed it."
    base = {"verdict": floor, "halt": False, "hrv": hrv, "action": action,
            "reasons": reasons or [all_clear], "source": "engine",
            "signals": signals, "evidence": evidence, "unconfirmed": evidence == 0}

    # §6c judgment layer: the LLM may sharpen/escalate the call (reading the free-text note the
    # numbers can't), but the engine FLOOR above is never softened.
    note = (checkin or {}).get("note", "")
    # §H7 — "not reported" rather than a fabricated "ok": handing the narrator an undeclared value
    # is the §H6 defect again (a narrator told something that is not a fact will state it as one).
    llm = (llm_readiness(hrv, energy or "not reported", sleep or "not reported", note, session)
           if (llm_available() and ai_enabled(db, "judgment")) else None)   # §S5 — off by default
    if not (llm and llm.get("ok")):
        return base
    if llm.get("stop_symptom_detected"):  # free-text safety catch — the §H2 backstop to the check-in stop control
        return {"verdict": "red", "halt": True, "hrv": hrv,
                "action": "Stop — your note reads like a stop-the-run exertional symptom. Rest and "
                          "contact your doctor before resuming.",
                "reasons": ["AI flagged a possible 'had-to-stop' symptom in your note"],
                "source": "llm", "engine_floor": floor}
    sev = {"green": 0, "amber": 1, "red": 2}
    ai = llm["verdict"] if llm.get("verdict") in sev else floor
    if sev[ai] >= sev[floor]:   # LLM at least as cautious → adopt its (richer) language
        return {"verdict": ai, "halt": False, "hrv": hrv,
                "action": _guard_session_action(llm.get("action") or action, ai, session, action),
                "reasons": llm.get("reasons") or base["reasons"],
                "source": "llm", "engine_floor": floor, "ai_verdict": ai,
                "signals": signals, "evidence": evidence, "unconfirmed": evidence == 0}
    # LLM tried to soften below the floor → engine holds, but record the disagreement
    return {**base, "engine_floor": floor, "ai_verdict": ai,
            "source": "engine (floor held over AI's %s)" % ai}


def runs_on_date(db, date):
    """Actual running done on `date` (duplicates excluded), summed → {km, pace} or None.
    Same match rule as block_log (any synced Running activity with distance>0 = a session
    was done) so the readiness tile and the journal never disagree. Date-based, so a logged
    session reads as 'done' for the rest of that local day and clears at midnight on its own."""
    drop = dropped_ids(db)
    km = sec = 0.0
    for r in db.execute(
        "SELECT id, distance, duration FROM activities WHERE date=? AND " + RUN_FAMILY_SQL,
        (date,)
    ).fetchall():
        if r["id"] in drop or not r["distance"]:
            continue
        km += r["distance"]
        sec += (r["duration"] or 0.0)
    if km <= 0:
        return None
    pace = sec / (km * 60) if km else 0
    return {"km": round(km, 1),
            "pace": (f"{int(pace)}:{int((pace*60) % 60):02d}" if pace else None)}


def todays_session(db, today):
    """Today's prescription from the latest plan. Returns a session, a rest day, or a
    block-state marker so the readiness tile can tell apart 'no plan at all' (None) from
    'a plan exists but the block hasn't started / has finished' — the latter must NOT read
    as "no active plan". A run already logged for today marks the session `done`. Reads the
    WHOLE road (every phase), not just the re-base — an assertive plan has no re-base, and a
    caution plan's Base/Build days are just as much 'today's session' as Phase-0 days."""
    row = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None  # genuinely no plan generated yet
    plan = json.loads(row["plan"])
    weeks = _plan_all_weeks(plan)
    if not weeks:
        return None
    if today < weeks[0]["start"]:  # plan active, but the road hasn't begun yet
        return {"kind": "pre", "start": weeks[0]["start"]}
    for wk in weeks:
        for s in wk.get("sessions", []):
            if s.get("date") == today:
                actual = runs_on_date(db, today)
                return {**s, "week": wk["wk"], "pk": wk.get("pk"),
                        "easy_pace": plan["pace_zones"].get("easy_top"),
                        "done": bool(actual), "actual": actual}
    # inside the plan window but nothing scheduled → rest day
    last_end = max((s["date"] for w in weeks for s in w.get("sessions", [])), default="")
    if today <= last_end:
        return {"kind": "rest", "note": "Rest day — recovery is part of the plan."}
    return {"kind": "post"}  # the road is complete — time to periodize the next phase


def latest_easy_pace(db):
    """The easy-pace string ('7:11') from the most recent plan, or None — fed to the §6c
    reflection reply so it can affirm 'the athlete's easy target is X, the athlete was running threshold'."""
    row = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    try:
        z = json.loads(row["plan"]).get("pace_zones", {})
    except (ValueError, TypeError):
        return None
    return (z.get("easy_top") or "").replace("/km", "").strip() or None


def block_log(db):
    """The training log for the live plan: each planned session enriched with whether a matching
    run was actually done (by date), the actual km/pace, and any reflection note. 'Done' and
    actual-vs-planned are DERIVED from synced `activities` — the journal only stores the free-text
    note. Covers EVERY phase block (each week tagged with its phase key `pk`), not just the
    re-base — the assertive regime SKIPS the re-base, so an assertive plan's elapsed weeks live in
    Base/Build and would otherwise lose their actuals overlay entirely (the bug Duarte caught
    2026-07-04). Returns {weeks, adherence, start, end} or None when there's no plan."""
    row = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    plan = json.loads(row["plan"])
    weeks = _plan_all_weeks(plan)
    if not weeks:
        return None
    start = weeks[0]["start"]
    end = max(s["date"] for w in weeks for s in w["sessions"])
    today = datetime.now().strftime("%Y-%m-%d")
    drop = dropped_ids(db)
    # running activities in the block window: SUMMED per day for plan-vs-actual + the projector
    # (whole-body load is daily), but each run kept individually (time-ordered) so a DOUBLE shows both
    # halves, not a silent merge (§ doubles v1). The day's load is session-count-agnostic; this is
    # display only — daily_trimp_series/the governor are unchanged.
    acts = {}
    for r in db.execute(
        "SELECT id, date, date_time, distance, duration FROM activities "
        "WHERE date>=? AND date<=? AND " + RUN_FAMILY_SQL + " ORDER BY date_time", (start, end)
    ).fetchall():
        if r["id"] in drop or not r["distance"]:
            continue
        a = acts.setdefault(r["date"], {"km": 0.0, "sec": 0.0, "id": None, "_maxkm": 0.0,
                                        "runs": [], "start_ts": None})
        # §100 — the day's FIRST start, so "what was I told to do when I set off?" is asked of the
        # earliest departure. Rows arrive ordered by date_time, so the first to land wins.
        if a["start_ts"] is None:
            a["start_ts"] = r["date_time"]
        a["km"] += r["distance"]
        a["sec"] += (r["duration"] or 0.0)
        a["runs"].append({"id": r["id"], "km": r["distance"], "sec": r["duration"] or 0.0})
        if r["distance"] > a["_maxkm"]:   # representative run for the day = its longest (for the map view)
            a["_maxkm"] = r["distance"]; a["id"] = r["id"]

    def _pace_str(sec, km):
        p = sec / (km * 60) if km else 0
        return f"{int(p)}:{int((p * 60) % 60):02d}" if p else None

    def _breakdown(a):   # per-run detail for a DOUBLE (≥2 runs that day); None for a single run
        return ([{"km": round(rr["km"], 1), "pace": _pace_str(rr["sec"], rr["km"]),
                  "activity_id": rr["id"]} for rr in a["runs"]] if a and len(a["runs"]) > 1 else None)

    notes = {r["date"]: r["note"] for r in db.execute("SELECT date, note FROM session_log").fetchall()}
    sched = done = 0
    out_weeks = []
    from datetime import timedelta
    # §100 — A COMPLETED PRESCRIPTION IS NOT BONUS VOLUME. The unplanned branch below asks the
    # CURRENT plan whether a day held a session, and the current plan is the road AHEAD — by
    # Duarte's own ruling, past prescriptions come from plan history. An overflow day (§PRO15's
    # free-day spread) can leave the plan the moment its own run lands, and the day the athlete was
    # told to run then read as bonus volume that moves no counter: block adherence 17/24 whether or
    # not the run existed. So restore, from history, any session the athlete had been given when
    # they set off, and let the normal enrichment below own it — done/missed, the actual overlay and
    # both adherence counters all follow for free. A day told to REST stays genuinely unplanned.
    _laid_now = {s["date"] for w in weeks for s in w["sessions"]}
    _restored, _ = _prescribed_at_start(
        db, {d: a["start_ts"] for d, a in acts.items()
             if a["km"] > 0 and d <= today and d not in _laid_now})
    for w in weeks:
        sessions = []
        wsess = w["sessions"]
        if _restored:
            we0 = (_date(w["start"]) + timedelta(days=6)).isoformat()
            back = [s for d, s in _restored.items() if w["start"] <= d <= we0]
            if back:
                wsess = sorted(wsess + back, key=lambda s: s["date"])
        for s in wsess:
            d = s["date"]
            past = d <= today
            act = acts.get(d)
            if d < today or (d == today and act):
                sched += 1
            actual = None
            if act and act["km"] > 0:
                done += 1 if past else 0
                pace = act["sec"] / (act["km"] * 60) if act["km"] else 0
                actual = {"km": round(act["km"], 1),
                          "pace": (f"{int(pace)}:{int((pace*60) % 60):02d}" if pace else None)}
            sessions.append({**s, "done": bool(actual), "missed": past and not actual and d < today,
                             "actual": actual, "reflection": notes.get(d), "runs": _breakdown(act),
                             "activity_id": (act["id"] if (act and act["km"] > 0) else None)})
        # surface UNPLANNED runs (§ out-of-schedule): a run on a day this week with no planned
        # session — bonus volume the runner chose to do. Counted as load by the projector/governor
        # already; here we just make it VISIBLE on its day. It does NOT touch adherence (it was never
        # scheduled, so neither sched nor done move) — only the planned-session loop above feeds those.
        planned = {s["date"] for s in wsess}   # §100 — restored days are PLANNED, not bonus
        we = (_date(w["start"]) + timedelta(days=6)).isoformat()
        for d in sorted(acts):
            a = acts[d]
            if w["start"] <= d <= we and d not in planned and a["km"] > 0:
                pace = a["sec"] / (a["km"] * 60) if a["km"] else 0
                sessions.append({
                    "date": d, "km": None, "kind": "unplanned", "unplanned": True,
                    "done": True, "missed": False,
                    "actual": {"km": round(a["km"], 1),
                               "pace": (f"{int(pace)}:{int((pace*60) % 60):02d}" if pace else None)},
                    "reflection": notes.get(d), "runs": _breakdown(a), "activity_id": a["id"]})
        sessions.sort(key=lambda s: s["date"])              # unplanned runs slot into calendar order
        out_weeks.append({**w, "sessions": sessions})
    # What the athlete actually ran across the block window (dups already excluded) — real recorded
    # distance + duration, so "ran so far" is owned data, not km×pace.
    ran = {"km": round(sum(a["km"] for a in acts.values()), 1),
           "min": round(sum(a["sec"] for a in acts.values()) / 60),
           "runs": sum(1 for a in acts.values() if a["km"] > 0)}
    return {"weeks": out_weeks, "start": start, "end": end, "today": today,
            "adherence": {"done": done, "scheduled": sched}, "ran": ran}


BONUS_ACWR_MAX = 1.0   # ACWR below this = clear headroom under the 1.25 weekly cap → an easy add is "free"


def _bonus_run_ok(verdict, session_kind, acwr):
    """§6o — on a planned REST day, is an easy 'bonus' run clearly fine to OFFER? Yes iff readiness is
    green, today is a rest day, and ACWR is low (clear headroom under the weekly cap). Pure; a NOTE
    only — it changes NO prescription, the ACWR governor still caps the week (reduce-only philosophy:
    we never auto-prescribe MORE, we just tell the runner when an opt-in easy add is safe headroom)."""
    return (verdict == "green" and session_kind == "rest"
            and acwr is not None and acwr < BONUS_ACWR_MAX)


PERMISSION_FRESH_H = 48   # §B (0.59.0) — a check-in older than this is not a declaration about today


def readiness_permission(db, assessment=None, now=None):
    """§B (0.59.0, symmetry decision (d)) — readiness as a BOUNDED PERMISSION TOKEN. It can never
    increase a prescription; it can only satisfy one AND-gate in C (cancel a brake the measured
    evidence already says is unnecessary). The rules, each a tooth in det/permission:
      • grant requires a POSITIVE declaration — a check-in ≤ PERMISSION_FRESH_H old saying legs good
        and sleep not poor, with no stop symptom. Silence, "ok", "heavy": no grant. Missing is not green.
      • red evidence anywhere on the readiness card vetoes: a stop symptom, an active medical hold,
        HRV below its band, a red verdict.
      • absent telemetry never counts FOR or AGAINST: no HRV reading neither grants nor vetoes.
    Nothing consumes the token yet (that is C, built with the athlete present); det/permission carries
    a tripwire that goes red the day the engine reads it, so the change is seen, not slipped in."""
    now = now or datetime.now()
    tok = {"grant": False, "fresh": False, "declared": None, "sleep": None, "checkin_date": None,
           "age_h": None, "expires": None, "red_evidence": [], "telemetry": {}, "why": None,
           "fresh_hours": PERMISSION_FRESH_H, "consumers": []}
    row = db.execute("SELECT date, energy, sleep, stop_symptom, created_at FROM readiness "
                     "WHERE date <= ? ORDER BY date DESC LIMIT 1", (now.strftime("%Y-%m-%d"),)).fetchone()
    hrv = hrv_signal(db)
    tok["telemetry"]["hrv"] = "reported" if hrv.get("state") else "missing"
    red = []
    if active_medical_halt(db):
        red.append("active medical hold")
    if hrv.get("state") == "low":
        red.append("HRV below its normal band")
    if assessment and assessment.get("verdict") == "red":
        red.append("readiness verdict red")
    if row is None:
        tok.update(red_evidence=red, why="no check-in on record — silence keeps every brake")
        return tok
    when = None
    for cand in (row["created_at"], row["date"]):
        try:
            when = datetime.fromisoformat(str(cand)[:19]) if cand else None
        except (TypeError, ValueError):
            when = None
        if when:
            break
    if when is not None and len(str(row["created_at"] or "")) < 11:   # a bare date: read it as its noon
        when = when.replace(hour=12)
    age_h = round((now - when).total_seconds() / 3600.0, 1) if when else None
    fresh = age_h is not None and 0 <= age_h <= PERMISSION_FRESH_H
    if row["stop_symptom"]:
        red.append("stop symptom flagged on the last check-in")
    positive = fresh and row["energy"] == "good" and row["sleep"] != "poor" and not row["stop_symptom"]
    tok.update(fresh=fresh, declared=row["energy"], sleep=row["sleep"], checkin_date=row["date"],
               age_h=age_h, red_evidence=red,
               expires=((when + timedelta(hours=PERMISSION_FRESH_H)).isoformat(timespec="minutes") if (when and fresh) else None))
    if red:
        tok["why"] = "red evidence on the card: " + "; ".join(red)
    elif not fresh:
        tok["why"] = f"the last check-in is {age_h} h old — older than {PERMISSION_FRESH_H} h, it says nothing about today"
    elif not positive:
        tok["why"] = f"the check-in says legs {row['energy'] or 'unreported'}, sleep {row['sleep'] or 'unreported'} — not a positive declaration"
    else:
        tok["grant"] = True
        tok["why"] = "a fresh positive check-in and no red evidence — one brake may be cancelled, never a build added"
    return tok


def today_readiness(db):
    """Today's check-in (if any) + the resulting assessment + today's planned session."""
    today = datetime.now().strftime("%Y-%m-%d")
    row = db.execute("SELECT * FROM readiness WHERE date=?", (today,)).fetchone()
    checkin = dict(row) if row else None
    session = todays_session(db, today)      # §H6 — resolved FIRST: the narrator writes about the day
    assessment = assess_readiness(db, checkin, session)
    # §H3 — a flagged exertional symptom persists as a medical HOLD until explicitly cleared (doctor
    # clearance), not just a one-day red light. Surface it as red+halt on any later day — even with no
    # new check-in, or a green one — so the gate never silently reverts to green tomorrow. Applied
    # before the bonus-run / done rewords below so they see the halt and stand down.
    if not assessment.get("halt") and active_medical_halt(db):
        assessment = {**assessment, "verdict": "red", "halt": True,
                      "action": "Plan halted — an exertional symptom was flagged and the hold is "
                                "still active. Rest and contact your doctor; clear it here once "
                                "they've cleared you.",
                      "reasons": ["Active medical hold — awaiting doctor clearance"], "source": "engine"}
    # A green light on a planned rest day means "follow the plan — which today is rest", not
    # "run the athlete's session". Reword so the action matches the day (engine or LLM source alike). And when
    # ACWR is low (clear headroom), surface the §6o BONUS-RUN affordance: an easy run is safe extra
    # aerobic base, not a breach — offered, never prescribed (the governor still caps the week).
    if assessment.get("verdict") == "green" and (session or {}).get("kind") == "rest":
        snap = latest_snapshot(db)
        acwr = (snap["fatigue"] / snap["fitness"]) if (snap and snap["fitness"]) else None
        if _bonus_run_ok("green", "rest", acwr):
            assessment = {**assessment, "bonus": True, "acwr": round(acwr, 2),
                          "action": (f"Rest day. An easy run fits if you want one: load ratio "
                                     f"{acwr:.2f}, under the weekly ceiling. Resting is just as good.")}
        else:
            assessment = {**assessment,
                          "action": "Rest day. Take the recovery."}
    # Already ran today's session? Acknowledge it instead of still nudging "run today's session".
    # Never overrides a red/halt — a logged run must not suppress a medical stop signal.
    if (session or {}).get("done") and assessment.get("verdict") != "red" and not assessment.get("halt"):
        act = session.get("actual") or {}
        ran = f"{act.get('km')}k" + (f" @ {act['pace']}/km" if act.get("pace") else "")
        assessment = {**assessment, "done": True,
                      "action": f"Today's session is done — {ran}. Recover; nothing else scheduled."}
    return {"date": today, "checkin": checkin,
            "assessment": assessment, "session": session,
            "permission": readiness_permission(db, assessment=assessment)}   # §B (0.59.0) — private only


# ── Flask app ───────────────────────────────────────────────────────────────
app = Flask(__name__)
# §ABUSE (0.55.1) — the HARD ceiling on a request body. Werkzeug refuses to read past it (413, which
# the blanket handler renders as JSON on /api paths). The limit the app actually applies is
# MAX_BODY_BYTES in `_abuse_guard`, checked against Content-Length BEFORE any body is read; this one
# is the backstop for a body that arrives chunked, without a length to check.
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

FAVICON_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" role="img" aria-label="Sparing Horse"><rect width="100" height="100" fill="#fff"/><circle cx="50" cy="50" r="30" fill="none" stroke="#c8008f" stroke-width="9"/><circle cx="50" cy="50" r="5" fill="#c8008f"/></svg>'

@app.get("/favicon.svg")
def favicon_svg():
    return FAVICON_SVG, 200, {"Content-Type": "image/svg+xml", "Cache-Control": "public, max-age=86400"}

# PNG home-screen / launcher icons. Rasterized as a full-bleed square (no rounded
# corners — iOS re-masks to a squircle, Android masks for adaptive icons) from the
# brand mark in FAVICON_SVG. Base64-embedded because only this file is baked into the
# image (no static dir); the bytes are tiny and decode once at import.
_ICON_180_B64 = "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"
_ICON_192_B64 = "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"
_ICON_512_B64 = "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"
ICON_180_PNG = base64.b64decode(_ICON_180_B64)
ICON_192_PNG = base64.b64decode(_ICON_192_B64)
ICON_512_PNG = base64.b64decode(_ICON_512_B64)
_PNG_HEADERS = {"Content-Type": "image/png", "Cache-Control": "public, max-age=86400"}

@app.get("/apple-touch-icon.png")
def apple_touch_icon():
    return ICON_180_PNG, 200, _PNG_HEADERS

@app.get("/icon-192.png")
def icon_192():
    return ICON_192_PNG, 200, _PNG_HEADERS

@app.get("/icon-512.png")
def icon_512():
    return ICON_512_PNG, 200, _PNG_HEADERS


# ── PWA (installable + offline app shell) ────────────────────────────────────────────────────────
# A web manifest + a small service worker make the app installable (home-screen / desktop) and give it
# an offline shell. Both are public-safe static assets (no secrets, no token) so they serve on BOTH the
# private and the public read-only container — they're not in _private_only_path and carry nothing
# personal. The private and public boxes live on different origins, so each gets its own SW scope and
# nothing crosses. The SVG covers crisp/tab use; the full-bleed PNGs give iOS a real apple-touch-icon
# and Android adaptive (maskable) launcher icons so the installed home-screen icon never falls back.
WEB_MANIFEST = json.dumps({
    "name": "Sparing Horse",
    "short_name": "Sparing Horse",
    "description": "Your current running shape and a dynamic, objective-driven training plan, "
                   "built on your own Runalyze data.",
    "start_url": "/today",   # 0.57.0 — the installed app opens on the day, not the analytics
    "scope": "/",
    "display": "standalone",
    "background_color": "#ffffff",
    "theme_color": "#ffffff",
    "icons": [
        {"src": "/favicon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}, separators=(",", ":"))

# The service worker: app-shell caching only. Deliberately NEVER caches /api/* (would risk serving stale
# or — across the shared deploy — privacy-sensitive data) and ignores non-GET + cross-origin (fonts /
# tiles / Leaflet pass straight through). Navigations are network-first with an offline fallback to the
# cached shell; same-origin static is stale-while-revalidate. Bump SHELL to invalidate the old cache.
SERVICE_WORKER_JS = """\
const SHELL='sh-shell-__SH_VER__';
const SHELL_URLS=['/','/favicon.svg','/manifest.webmanifest',
                  '/static/app.css?v=__SH_VER__','/static/app.js?v=__SH_VER__'];
self.addEventListener('install',e=>{
  e.waitUntil(caches.open(SHELL).then(c=>c.addAll(SHELL_URLS)).then(()=>self.skipWaiting()));
});
self.addEventListener('activate',e=>{
  e.waitUntil(caches.keys()
    .then(ks=>Promise.all(ks.filter(k=>k!==SHELL).map(k=>caches.delete(k))))
    .then(()=>self.clients.claim()));
});
self.addEventListener('fetch',e=>{
  const req=e.request;
  if(req.method!=='GET') return;                       // never touch writes
  const url=new URL(req.url);
  if(url.origin!==self.location.origin) return;        // let cross-origin (fonts/tiles/leaflet) pass
  if(url.pathname.startsWith('/api/')) return;         // never cache the API (stale / privacy-sensitive)
  if(req.mode==='navigate'){                           // app shell: network-first, offline -> cached shell
    e.respondWith(fetch(req)
      .then(r=>{const cp=r.clone();caches.open(SHELL).then(c=>c.put('/',cp));return r;})
      .catch(()=>caches.match('/')));
    return;
  }
  e.respondWith(caches.match(req).then(cached=>{        // same-origin static: stale-while-revalidate
    const net=fetch(req)
      .then(r=>{const cp=r.clone();caches.open(SHELL).then(c=>c.put(req,cp));return r;})
      .catch(()=>cached);
    return cached||net;
  }));
});
"""


# The installed window's chrome follows the theme too: the shell rewrites the manifest link with
# ?theme=<name> (whitelisted — anything else gets the Daylight default), so the title bar and
# splash match the page being installed. The colours are each theme's --bg (static/app.css).
_MANIFEST_THEME_BG = {"light": "#ffffff", "dark": "#121417"}   # 0.57.0: two themes


@app.get("/manifest.webmanifest")
def web_manifest():
    man = json.loads(WEB_MANIFEST)
    man["theme_color"] = man["background_color"] = \
        _MANIFEST_THEME_BG.get(request.args.get("theme"), _MANIFEST_THEME_BG["light"])
    return json.dumps(man, separators=(",", ":")), 200, {"Content-Type": "application/manifest+json",
                                                         "Cache-Control": "public, max-age=86400"}


@app.get("/sw.js")
def service_worker():
    # no-cache so a new SW is picked up promptly; Service-Worker-Allowed lets it claim the root scope.
    # The cache name and the precached asset URLs carry the release, so a deploy retires the old cache
    # instead of a returning visitor being served the previous release's JS out of it.
    return SERVICE_WORKER_JS.replace("__SH_VER__", ENGINE_VERSION), 200, {
                                    "Content-Type": "application/javascript",
                                    "Cache-Control": "no-cache",
                                    "Service-Worker-Allowed": "/"}

# Runalyze wordmark for the footer attribution link. The brand icon keeps its green/teal palette;
# the wordmark (.st19) is set to currentColor so it adapts to every theme (dark on Daylight, light on
# Charcoal/Aurora) from a single inlined asset — no per-theme file. viewBox added (source had only a
# fixed width/height) so CSS can scale it.
RUNALYZE_LOGO_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 630 130" role="img" aria-label="Runalyze" xml:space="preserve"><style>.st1{fill:#3e9035}.st2{opacity:.9;fill:#2f9e37}.st3,.st4,.st5{opacity:.9;fill:#6bb54e}.st4,.st5{fill:#6fc4c8}.st5{fill:#479195}.st6,.st7,.st9{opacity:.9;fill:#2cb1ae}.st7,.st9{fill:#328492}.st9{fill:#1b646c}.st11,.st13{opacity:.9;fill:#147671}.st13{fill:#39b8c2}.st16,.st17{opacity:.9;fill:#59b044}.st17{fill:#3e9035}.st18{fill:#6bb54e}.st19{fill:currentColor}</style><path d="M97.2 54.7c-.5 2.5-2.9 4.2-5.4 3.7-2.5-.5-4.1-2.9-3.7-5.4.5-2.5 2.9-4.2 5.4-3.7 2.6.4 4.2 2.8 3.7 5.4z" fill="#59b044"/><path class="st1" d="M109.3 57.3c-.9 4.7-5.5 7.8-10.1 6.8-4.7-.9-7.7-5.5-6.8-10.2s5.5-7.8 10.1-6.8c4.7 1 7.7 5.5 6.8 10.2z"/><path class="st2" d="M117.4 44.7c-.8 3.9-4.5 6.4-8.3 5.6-3.8-.8-6.4-4.5-5.6-8.4s4.5-6.4 8.3-5.6c3.9.8 6.4 4.6 5.6 8.4z"/><circle transform="scale(.99997) rotate(-88.25 86.3 63.64)" class="st3" cx="86.3" cy="63.6" r="5.6"/><path class="st4" d="M296.2 54.7a6.5 6.5 0 0 1-8.4 3.6 6.6 6.6 0 0 1-3.6-8.5 6.5 6.5 0 1 1 12 4.9z"/><path class="st5" d="M244.6 48.1c-.9 4.8-5.5 7.9-10.3 7-4.8-.9-7.9-5.6-6.9-10.4s5.5-7.9 10.3-7c4.7 1 7.8 5.6 6.9 10.4z"/><path class="st6" d="M171 99.8c-.9 4.5-5.3 7.5-9.8 6.6-4.5-.9-7.5-5.3-6.6-9.8.9-4.5 5.3-7.5 9.8-6.6 4.5.9 7.5 5.2 6.6 9.8z"/><circle transform="rotate(-78.92 93.96 14.18)" class="st7" cx="94" cy="14.2" r="3.4"/><path class="st7" d="M106 43a8.97 8.97 0 0 1-17.6-3.4 9 9 0 0 1 10.5-7.1c4.8.9 8 5.7 7.1 10.5zM142.5 94.4a17.03 17.03 0 0 1-19.9 13.5c-9.2-1.8-15.2-10.7-13.4-20s10.7-15.3 19.9-13.5a17 17 0 0 1 13.4 20zM203.7 77c-.8 4.4-5.1 7.2-9.4 6.4-4.3-.9-7.2-5.1-6.3-9.4.8-4.4 5.1-7.2 9.4-6.4 4.3.8 7.2 5 6.3 9.4zM204.3 64.6c-1 2.4-3.7 3.5-6 2.6s-3.5-3.7-2.5-6.1c1-2.4 3.7-3.5 6-2.6 2.4 1 3.5 3.7 2.5 6.1z"/><path d="M153.7 89.3a7.4 7.4 0 0 1-9.6 4.1c-3.8-1.5-5.6-5.9-4.1-9.7s5.9-5.6 9.6-4.1 5.6 5.9 4.1 9.7z" opacity=".9" fill="#38b7be"/><path class="st7" d="M229.9 55.8c-1.5 3.6-5.6 5.4-9.2 3.9s-5.4-5.6-3.9-9.3c1.5-3.6 5.6-5.4 9.2-3.9 3.6 1.5 5.4 5.6 3.9 9.3zM290.6 45.7c-2.4 5.9-9 8.7-14.9 6.3a11.5 11.5 0 0 1-6.3-14.9c2.4-5.9 9-8.7 14.9-6.3s8.6 9.1 6.3 14.9z"/><path class="st9" d="M121.7 75.4c-1.4 7-8.2 11.6-15.2 10.3-7-1.4-11.6-8.2-10.2-15.3s8.2-11.6 15.2-10.3c7 1.5 11.5 8.3 10.2 15.3zM167.3 89.7c-.9 4.5-5.3 7.5-9.8 6.6-4.5-.9-7.5-5.3-6.6-9.8.9-4.5 5.3-7.5 9.8-6.6 4.5.9 7.5 5.3 6.6 9.8zM274.4 32.4c-.9 4.5-5.3 7.5-9.8 6.6-4.5-.9-7.5-5.3-6.6-9.8.9-4.5 5.3-7.5 9.8-6.6 4.5.9 7.5 5.3 6.6 9.8z"/><circle transform="rotate(-78.92 293.54 57.3)" class="st9" cx="293.5" cy="57.3" r="2.8"/><path class="st9" d="M215 64.6a8.06 8.06 0 1 1-4.4-10.5c4.1 1.7 6.1 6.4 4.4 10.5z"/><path class="st5" d="M155.2 100.3a8.97 8.97 0 1 1-7.1-10.5c4.9.9 8 5.6 7.1 10.5zM183.6 89.8a8.97 8.97 0 1 1-17.58-3.42 8.97 8.97 0 0 1 17.58 3.42zM108.9 63.5c-1.3 6.7-7.8 11.1-14.5 9.8-6.7-1.3-11.1-7.8-9.7-14.5C86 52 92.5 47.6 99.2 49c6.6 1.3 11 7.8 9.7 14.5zM250.1 42.1a5.56 5.56 0 0 1-7.2 3.1 5.73 5.73 0 0 1-3.1-7.3c1.2-2.9 4.4-4.2 7.2-3.1 2.9 1.2 4.2 4.5 3.1 7.3z"/><path class="st4" d="M210.6 67.6a5.56 5.56 0 0 1-10.9-2.1 5.56 5.56 0 0 1 10.9 2.1z"/><path d="M224.4 64.3c-.9 4.5-5.3 7.5-9.8 6.6-4.5-.9-7.5-5.3-6.6-9.8.9-4.5 5.3-7.5 9.8-6.6 4.6.9 7.5 5.3 6.6 9.8z" opacity=".9" fill="#44a2a3"/><path class="st4" d="M146.8 78.5c-.5 2.7-3.1 4.4-5.8 3.9-2.7-.5-4.4-3.1-3.9-5.8s3.1-4.4 5.8-3.9c2.7.5 4.5 3.1 3.9 5.8zM103.2 76.6c-.6 3.2-3.7 5.3-6.9 4.6-3.2-.6-5.3-3.7-4.6-6.9.6-3.2 3.7-5.3 6.9-4.6 3.2.6 5.2 3.7 4.6 6.9z"/><circle transform="rotate(-78.92 103.5 47.6)" class="st4" cx="103.5" cy="47.6" r="4"/><path class="st4" d="M237.2 58.6c-.8 3.9-4.5 6.4-8.3 5.6-3.8-.8-6.4-4.5-5.6-8.4.8-3.9 4.5-6.4 8.3-5.6s6.3 4.6 5.6 8.4z"/><path class="st6" d="M217.6 53.1c-1 2.5-3.9 3.8-6.4 2.7-2.5-1-3.7-3.9-2.7-6.5 1-2.5 3.9-3.8 6.4-2.7a5 5 0 0 1 2.7 6.5zM111.1 90a6.2 6.2 0 0 1-7.2 4.9c-3.3-.7-5.5-3.9-4.9-7.3a6.2 6.2 0 0 1 7.2-4.9c3.4.7 5.5 3.9 4.9 7.3zM193.3 81.9c-1.2 6.4-7.4 10.5-13.8 9.3s-10.5-7.4-9.3-13.8c1.2-6.4 7.4-10.5 13.8-9.3 6.4 1.3 10.6 7.4 9.3 13.8zM255.5 41.3c-1.3 3.1-4.8 4.7-8 3.4s-4.6-4.9-3.4-8a6.15 6.15 0 0 1 11.4 4.6z"/><path class="st6" d="M259.8 35.6a7.4 7.4 0 0 1-9.7 4.1c-3.8-1.6-5.6-5.9-4.1-9.7s5.9-5.7 9.7-4.1c3.9 1.5 5.7 5.8 4.1 9.7z"/><path class="st11" d="M100.9 26.9c-.6 3.2-3.7 5.3-6.9 4.6-3.2-.6-5.3-3.7-4.6-6.9s3.7-5.3 6.9-4.6c3.2.6 5.2 3.7 4.6 6.9z"/><circle transform="rotate(-78.92 107 95.15)" class="st11" cx="107" cy="95.2" r="3.4"/><path d="M301.6 68.6c-.7 1.7-2.7 2.6-4.4 1.9s-2.6-2.7-1.9-4.4c.7-1.7 2.7-2.6 4.4-1.9s2.6 2.7 1.9 4.4z" opacity=".9" fill="#32a29a"/><path class="st11" d="M232.1 45.6c-.5 2.6-3.1 4.4-5.7 3.9a4.8 4.8 0 0 1-3.8-5.7c.5-2.6 3.1-4.4 5.7-3.9 2.6.5 4.3 3.1 3.8 5.7zM246 33c-.5 1.3-2 2-3.4 1.4s-2-2-1.4-3.4c.5-1.3 2-2 3.4-1.4 1.3.6 2 2.1 1.4 3.4z"/><circle transform="rotate(-78.92 302.49 74.08)" class="st11" cx="302.5" cy="74.1" r="1.5"/><circle transform="rotate(-78.92 174.75 99.72)" class="st13" cx="174.8" cy="99.7" r="2.2"/><circle transform="rotate(-78.92 213.92 60.07)" cx="213.9" cy="60.1" opacity=".9" fill="#3ba7aa" r="1.9"/><path class="st13" d="M270.8 40.6c-.5 1.2-1.8 1.7-3 1.3s-1.7-1.8-1.3-3c.5-1.2 1.8-1.7 3-1.3 1.2.5 1.8 1.9 1.3 3z"/><path d="M243.1 39.8c-.5 1.3.1 2.8 1.4 3.4 1.3.5 2.8-.1 3.4-1.4.5-1.3-.1-2.8-1.4-3.4-1.3-.6-2.8.1-3.4 1.4z" opacity=".9" fill="#64c2d0"/><circle transform="rotate(-78.92 126 70.93)" class="st13" cx="126" cy="70.9" r="2.2"/><circle transform="rotate(-78.92 109.6 59.83)" class="st13" cx="109.6" cy="59.8" r="3.4"/><circle transform="rotate(-78.92 93.45 4.96)" class="st13" cx="93.5" cy="5" r="2"/><circle transform="rotate(-78.92 91.58 36.11)" class="st13" cx="91.6" cy="36.1" r="3.7"/><path class="st9" d="M197.6 69.5a6.83 6.83 0 1 1-5.4-8c3.8.7 6.2 4.3 5.4 8z"/><path class="st16" d="M124 52.6a6.2 6.2 0 0 1-7.2 4.9c-3.3-.7-5.5-3.9-4.9-7.3a6.2 6.2 0 0 1 7.2-4.9c3.4.7 5.6 4 4.9 7.3zM57.5 92.6c-.7 3.4-3.9 5.5-7.2 4.9s-5.5-3.9-4.9-7.3a6.2 6.2 0 0 1 7.2-4.9c3.4.7 5.5 4 4.9 7.3zM205.3 42.4a17.52 17.52 0 0 1-20.6 13.9c-9.5-1.9-15.8-11.1-13.9-20.7s11.1-15.8 20.6-13.9 15.7 11.1 13.9 20.7z"/><path class="st17" d="M223 54c-1.5 7.5-8.7 12.4-16.2 10.9s-12.3-8.7-10.9-16.2 8.7-12.4 16.2-10.9S224.5 46.5 223 54zM156.3 38.8c-1.6 8.1-9.3 13.3-17.4 11.7a14.81 14.81 0 1 1 5.7-29.1c8 1.5 13.3 9.3 11.7 17.4z"/><path class="st17" d="M136.2 46.7c-.8 3.9-4.5 6.4-8.3 5.6s-6.4-4.5-5.6-8.4c.8-3.9 4.5-6.4 8.3-5.6s6.4 4.5 5.6 8.4z"/><circle transform="rotate(-78.92 157.44 43.63)" class="st17" cx="157.4" cy="43.6" r="3.1"/><circle transform="rotate(-78.92 82.01 71.55)" class="st18" cx="82" cy="71.5" r="2.8"/><path class="st3" d="M133 38.9a8.97 8.97 0 1 1-7.1-10.5c4.9 1 8 5.7 7.1 10.5zM207.1 58.8c-.8 4.4-5.1 7.2-9.4 6.4-4.3-.9-7.2-5.1-6.3-9.4.8-4.4 5.1-7.2 9.4-6.4 4.3.8 7.1 5.1 6.3 9.4z"/><circle transform="rotate(-78.92 77.78 67.02)" class="st18" cx="77.8" cy="67" r="3.1"/><circle transform="scale(.99997) rotate(-88.25 303.1 78.2)" class="st2" cx="303.1" cy="78.2" r="1.6"/><path class="st2" d="M178.5 34.3c-1.4 7.4-8.6 12.2-15.9 10.8-7.4-1.4-12.2-8.6-10.7-16 1.4-7.4 8.6-12.2 15.9-10.8s12.2 8.7 10.7 16z"/><circle transform="rotate(-78.92 54.78 83.88)" class="st16" cx="54.8" cy="83.9" r="2.8"/><circle transform="rotate(-78.92 15.95 126.75)" class="st16" cx="16" cy="126.8" r="1.9"/><path class="st17" d="M79.9 76.2A5.56 5.56 0 0 1 69 74.1c.6-3 3.5-5 6.5-4.4 3 .5 4.9 3.5 4.4 6.5zM46.9 100a4.34 4.34 0 1 1-8.5-1.7 4.34 4.34 0 0 1 8.5 1.7z"/><circle transform="rotate(-78.92 214.86 38.25)" class="st3" cx="214.9" cy="38.3" r="3.7"/><circle transform="rotate(-78.92 33.41 108.09)" class="st3" cx="33.4" cy="108.1" r="3.7"/><circle transform="rotate(-78.92 64.04 84.75)" class="st2" cx="64" cy="84.7" r="3.4"/><circle transform="rotate(-78.92 24.38 117.36)" class="st2" cx="24.4" cy="117.4" r="2.8"/><circle transform="scale(.99997) rotate(-88.25 223.04 65.73)" class="st16" cx="223" cy="65.7" r="11.1"/><circle transform="scale(.99997) rotate(-88.25 216.19 75.4)" class="st3" cx="216.2" cy="75.4" r="5.6"/><path class="st3" d="M272.4 95.6a8.97 8.97 0 1 1-7.1-10.5c4.9 1 8.1 5.7 7.1 10.5z"/><circle transform="scale(.99997) rotate(-88.25 298.41 81.93)" class="st16" cx="298.4" cy="81.9" r="3.4"/><circle transform="rotate(-78.92 253 100.53)" class="st1" cx="253" cy="100.5" r="2.8"/><circle transform="scale(.99997) rotate(-88.25 249.5 86.63)" class="st17" cx="249.5" cy="86.6" r="10.5"/><circle transform="scale(.99997) rotate(-88.25 277.36 94)" class="st17" cx="277.4" cy="94" r="6.2"/><circle transform="scale(.99997) rotate(-88.25 259.4 85.7)" class="st3" cx="259.4" cy="85.7" r="3.4"/><circle transform="scale(.99997) rotate(-88.25 292.44 87)" class="st3" cx="292.4" cy="87" r="3.2"/><circle transform="scale(.99997) rotate(-88.25 285.8 90.84)" class="st3" cx="285.8" cy="90.8" r="4"/><circle transform="matrix(.03056 -.9995 .9995 .03056 142.8 339.5)" class="st3" cx="246.4" cy="96.1" r="5.6"/><circle transform="scale(.99997) rotate(-88.25 271.36 88.23)" class="st2" cx="271.4" cy="88.2" r="6.2"/><ellipse transform="matrix(.03056 -.9995 .9995 .03056 152.7 310.7)" class="st2" cx="236.5" cy="76.6" rx="12.4" ry="12.3"/><path class="st19" d="M328.1 75.7 325.9 94H315l6-48.9h14.8c3 0 5.5.3 7.6 1 2.1.6 3.8 1.5 5.2 2.6s2.3 2.4 2.9 4c.6 1.5.9 3.2.9 5a16.25 16.25 0 0 1-2.8 9.5c-.9 1.4-2 2.6-3.4 3.6-1.3 1-2.8 1.9-4.5 2.6.7.4 1.3.8 1.9 1.4.6.5 1.1 1.2 1.4 2l7.1 17.2h-9.8c-.9 0-1.7-.2-2.3-.5-.6-.4-1.1-.9-1.3-1.5l-5.3-14.5c-.2-.6-.6-1.1-1-1.3-.4-.3-1-.4-1.8-.4h-2.5zm2.7-22.5L329 68.1h4c1.6 0 2.9-.2 4-.7 1.1-.5 2-1.1 2.7-1.9.7-.8 1.2-1.7 1.5-2.8.3-1.1.5-2.2.5-3.4 0-.9-.1-1.8-.4-2.5-.3-.7-.7-1.4-1.3-1.9-.6-.5-1.3-.9-2.1-1.2-.9-.3-1.9-.4-3-.4h-4.1zM374 85.3c1.4 0 2.6-.3 3.7-.8s2.1-1.3 2.9-2.2c.8-1 1.5-2.2 2.1-3.5.6-1.4.9-2.9 1.1-4.7l3.5-29.1h10.9l-3.5 29.1c-.4 3-1.2 5.7-2.4 8.2a20.65 20.65 0 0 1-11.2 10.6c-2.5 1-5.3 1.5-8.3 1.5-2.7 0-5.1-.4-7.3-1.2-2.1-.8-3.9-2-5.4-3.5a13.6 13.6 0 0 1-3.3-5.4c-.8-2.1-1.1-4.4-1.1-6.9 0-1.1.1-2.1.2-3.3l3.5-29.1h10.9l-3.5 29.1c0 .4-.1.8-.1 1.2v1.2c0 2.8.6 4.9 1.9 6.5 1.2 1.5 3 2.3 5.4 2.3zM411.6 45.1c.3 0 .6.1.9.2.3.1.5.3.7.5.2.2.4.5.6.9l17.1 30.2c0-.8.1-1.5.2-2.2.1-.7.2-1.4.2-2l3.3-27.6h9.6l-6 48.9h-5.7c-.8 0-1.5-.1-2.1-.4-.6-.2-1-.7-1.4-1.4L412 62c0 .6-.1 1.2-.2 1.8-.1.6-.1 1.1-.2 1.6l-3.3 28.5h-9.6l6-48.9h5.8c.4 0 .8.1 1.1.1zM486.8 93.9h-8.4c-.9 0-1.7-.2-2.3-.7-.6-.4-.9-1-1-1.7l-1.5-8.8H457l-3.6 8.8c-.2.6-.7 1.2-1.4 1.7s-1.5.7-2.4.7H441L464.3 45h11.2l11.3 48.9zm-26.7-18.6h12.2l-2.4-14c-.2-1.2-.4-2.3-.7-3.5-.2-1.2-.4-2.3-.6-3.3-.2.5-.4 1.1-.7 1.8-.3.7-.6 1.3-.9 2-.3.6-.5 1.3-.8 1.8s-.4 1-.6 1.2l-5.5 14zM501.5 85.2h16.4l-1.1 8.7h-27.3l6-48.9h10.9l-4.9 40.2zM538.7 75.2l-2.3 18.7h-10.9l2.3-18.6L515.3 45h9.7c.9 0 1.7.2 2.2.7.5.4.9 1 1.2 1.7l4.7 14.8.9 2.9c.3.9.5 1.8.7 2.7.4-.9.9-1.7 1.4-2.6.5-.9 1.1-1.9 1.6-2.9l8.3-14.8c.3-.6.8-1.2 1.5-1.6.6-.5 1.4-.7 2.3-.7h9l-20.1 30zM594.5 45l-.5 3.3c-.1.4-.2.9-.4 1.3s-.5.8-.7 1.2l-24.6 34.7h20.6l-1.1 8.4H553l.4-3.2c.1-.4.2-.9.4-1.3s.5-.8.7-1.2l24.6-34.8h-19.5l1.1-8.4h33.8zM626.9 53.5h-18l-1.5 11.8h13.8l-1.1 8.1h-13.7l-1.5 12.1H623l-1.1 8.4h-29.1l6-48.9h29l-.9 8.5z"/></svg>'


@app.teardown_appcontext
def _close_db(exc):
    db = getattr(g, "_db", None)
    if db is not None:
        db.close()


def _private_only_path(p):
    """Paths the public read-only container must never serve — location/medical/personal privacy.
    Centralised so the map-privacy self-test can assert this invariant can't silently regress:
    `/api/health` (blood markers), the workout `/map` (route geo reveals where the athlete lives),
    `/api/settings` + `/api/secrets` (athlete context + keys are personal, owner-only control surfaces),
    NOTE `/api/effort-discipline` is NOT here: it self-
    sanitizes on the public box (HR/TE/feeling dropped, judged on pace — `effort_discipline(public=…)`),
    so the score is public while the HR-led critique stays private."""
    return (p in ("/api/health", "/api/settings", "/api/secrets",
                  "/api/secrets/validate", "/api/runs",   # §RB — calendar carries HR-zone grades
                  "/api/system")                          # 0.56.1 — the household's timestamps
            or p.startswith("/api/suunto")                # §SG — OAuth + watch push are owner-only
            or p.startswith("/api/coros")                 # §CG — same for the COROS plan push
            or p.startswith("/api/music")                 # §BEAT — listening history + Spotify OAuth
            or p.startswith("/api/backup") or p.startswith("/api/export")   # §BX — the user's data
            or p.startswith("/api/availability")          # §AV — away days = empty-house broadcast
            or (p.startswith("/api/activity/") and p.endswith("/map")))


@app.before_request
def _readonly_guard():
    """Public read-only mode: reject every mutation and withhold the medical + route-map endpoints,
    no matter what the UI does. Belt to the read-only DB mount + tokenless container's braces."""
    if not READONLY:
        return
    p = request.path
    if p == "/selftest" or p.startswith("/api/selftest"):   # diagnostics are private-only
        return jsonify(ok=False, error="diagnostics are private"), 403
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        return jsonify(ok=False, error="read-only public view"), 403
    if _private_only_path(p):   # blood markers + workout route geo stay fully private
        return jsonify(ok=False, error="not available on the public view"), 403
    # /api/readiness GET is allowed but redacted to a public-safe verdict in api_readiness();
    # its POST (a write check-in) is already rejected above by the mutating-method guard.


# §DEMO — the refusal list. Written as an explicit set of PATHS rather than as "block writes",
# because the whole value of the demo is that most writes DO work: a visitor who cannot regenerate
# the plan has not seen the engine. Each entry is refused for a reason recorded beside `DEMO` above.
# §DEMO — the banner lives in `static/demobar.html`, not in a string here. TECH-11 moved the SPA out
# of a Python string literal precisely so markup and product copy stop hiding inside the server, and
# putting a fragment back would undo that for the sake of one element — `det/copy-posture` said so
# out loud, reading the banner's "everything you change here" as the server addressing a reader.
# Read once at import: it is a shipped asset, not user input.
try:
    DEMO_BANNER_HTML = (Path(__file__).resolve().parent / "static" / "demobar.html").read_text(encoding="utf-8")
except OSError:                      # a trimmed image without the fragment: no banner, not a crash
    DEMO_BANNER_HTML = ""
DEMO_BLOCKED_PATHS = ("/api/secrets", "/api/sync", "/api/suunto", "/api/coros", "/api/selftest",
                      "/selftest",
                      # 0.55.1 — a full-database download (a VACUUM INTO per call) and the JSON dump
                      # of every user table are not things a demo has any business handing out: the
                      # data is synthetic, the CPU and the bandwidth are not (review S2).
                      "/api/backup", "/api/export")
# The settings whose value is rendered back to the NEXT visitor — a link and a name in the header.
# Every other settings key shapes only the plan, which is exactly what a visitor should be able to
# play with. [[repos-public-private-split]] is why the private URL in particular stays untouchable.
DEMO_BLOCKED_SETTINGS = ("private_url", "house_url", "house_name",
                         # 0.55.1 (review S9) — `tz` moves the WHOLE PROCESS clock (`time.tzset()`), so
                         # one visitor could make "today" wrong for everyone until the reset;
                         # `athlete_context` is prose shown back in Settings to the next visitor and
                         # injected into every LLM prompt. None of the three shapes the plan.
                         "tz", "athlete_context")


@app.before_request
def _demo_guard():
    """§DEMO — a stranger may drive the engine, but not the box it runs on.

    Refuses the four families named beside `DEMO`: secrets, outbound account calls (Runalyze sync,
    Suunto), the self-test subprocess, and the three identity settings that are displayed to the next
    visitor. Everything else — regenerate, check in, objectives, availability, adjustments, day
    preferences, notes — is allowed and really runs against the synthetic database.
    Answers 403 with a message written for a HUMAN reading a demo, not for an operator reading a log:
    a stranger who clicks Sync should learn what the button does in the real app, not that a token is
    missing."""
    if not DEMO:
        return
    p = request.path
    # ⚠ `GET /api/secrets` is ALLOWED and must be: it returns the configured-flag and provenance for
    # each key and NEVER a value (see `secret_status`), and the Settings panel loads it to render.
    # Blocking the whole path 403'd the page on first paint — the demo's own Settings tab showed an
    # error before a visitor touched anything. Only the WRITE is refused.
    # Same reasoning for `GET /api/suunto/status`: it reports whether a watch is connected (it is
    # not), which is what the panel renders. Only the PUSH and DISCONNECT talk to Suunto. The COROS
    # status read is the same shape (§CG).
    if request.method == "GET" and p in ("/api/secrets", "/api/suunto/status", "/api/coros/status"):
        pass
    elif any(p == b or p.startswith(b + "/") for b in DEMO_BLOCKED_PATHS):
        return jsonify(ok=False, demo=True,
                       error="Not available in the demo — this one talks to a real Runalyze, Suunto "
                             "or Claude account, or runs the full self-test battery. It works "
                             "normally when you host it yourself."), 403
    # 0.55.1 — a lab value and its free-text note are rendered to the NEXT visitor's Body tab, the
    # same defacement surface as the identity settings. The READ stays open (the tab must render).
    if p == "/api/health" and request.method == "POST":
        return jsonify(ok=False, demo=True,
                       error="Not editable in the demo: health markers are shown to everyone who "
                             "visits. On your own instance this records a lab value or a body metric "
                             "against a date."), 403
    if request.method == "POST" and re.fullmatch(r"/api/objectives/\d+/raceday", p):
        return jsonify(ok=False, demo=True,
                       error="Not editable in the demo: a race-day plan is shown to everyone who "
                             "visits. On your own instance this keeps the plan for race day (stages, "
                             "fuel, notes) beside the race."), 403
    if p == "/api/settings" and request.method == "POST":
        body = request.get_json(silent=True) or {}
        touched = [k for k in DEMO_BLOCKED_SETTINGS if k in body]
        if touched:
            return jsonify(ok=False, demo=True,
                           error=f"Not editable in the demo: {', '.join(touched)} — these are shown "
                                 f"to everyone who visits. Every other setting here is live, so try "
                                 f"the rest day and long-run day preferences."), 403


# The self-test battery used to run IN this process, rebinding module globals (READONLY, the tokens,
# `regenerate`) for ~40 s — so every other request answered 503 + Retry-After meanwhile. That was the
# app's only self-inflicted downtime, and its own test suite inflicted it. TECH-1 moved the battery to
# a SUBPROCESS against a database snapshot (`_selftest_spawn`), which cannot reach this process's
# globals at all, so the gate, the thread-ident bookkeeping and the "wait for the battery" hold that
# the nightly job needed are all gone with it. `/healthz` now answers 200 throughout a battery —
# det/selftest-subprocess pins exactly that.


@app.errorhandler(Exception)
def _unhandled_json_500(e):
    """Blanket last resort (TECH-9): /api/* and /healthz always answer JSON {ok:false,error}, pages
    keep HTML — and NEITHER leaks an unhandled exception (the public box serves strangers; the
    traceback always lands in the server log instead). Preserve Flask's status and headers for its
    own HTTP errors while replacing their HTML body on API paths."""
    if isinstance(e, HTTPException):
        if request.path.startswith("/api/") or request.path == "/healthz":
            response = e.get_response()
            response.data = json.dumps({"ok": False, "error": str(e.description)})
            response.content_type = "application/json"
            return response
        return e
    app.logger.exception("unhandled %s %s", request.method, request.path)
    if request.path.startswith("/api/") or request.path == "/healthz":
        return jsonify(ok=False, error="internal error — the server log has the details"), 500
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<title>Sparing Horse — something broke</title></head>"
            "<body style=\"font-family:system-ui,sans-serif;max-width:38em;margin:4em auto;line-height:1.5\">"
            "<h1 style=\"font-size:1.4em\">Something broke.</h1>"
            "<p>Reload the page. If it keeps happening, the server log has the full traceback.</p>"
            "</body></html>"), 500


@app.before_request
def _csrf_origin_guard():
    """CSRF defence: refuse a state-changing request whose Origin is a different host. A browser
    always sends Origin on a cross-site POST and JS can't forge it, so this blocks cross-site
    forgery independently of the Cloudflare Access cookie's SameSite. Same-origin SPA calls match
    request.host; a missing Origin (curl, server-to-server) is allowed — a cross-site browser POST
    can't omit it. Covers the no-body POSTs that body()'s content-type check can't."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    origin = request.headers.get("Origin")
    if origin and urlparse(origin).hostname != _req_hostname():
        return jsonify(ok=False, error="cross-origin request refused"), 403


# ── §ABUSE (0.55.1) — request-size and rate limits ───────────────────────────────────────────
# Written after the 2026-09-02 review stored a 2,000,035-byte "note" on the private box and found
# the demo's reset (~1 s of CPU) and backup (a VACUUM INTO per call) open to anyone. These are not
# authentication: they are the dampers that make an anonymous loop cost the box less than it costs
# the caller. Both are env-tunable and the limiter is OFF inside the self-test battery (which fires
# hundreds of requests from one address by design) except in the det that tests it.
MAX_BODY_BYTES = int(os.environ.get("SH_MAX_BODY_BYTES", str(64 * 1024)))
RATE_LIMITING = os.environ.get("SH_RATE_LIMIT", "1").lower() not in ("0", "false", "no")
RATE_LIMITS = {                       # bucket name → (requests, per seconds), per client address
    "post":      (int(os.environ.get("SH_RATE_POST", "120")), 60),  # every state-changing request —
    #                                                                 120/min: a bulk entry of lab
    #                                                                 values is a real burst; a loop
    #                                                                 is still held to 2/s
    "expensive": (int(os.environ.get("SH_RATE_EXPENSIVE", "10")), 60),   # backup / export downloads
    "reset":     (int(os.environ.get("SH_RATE_RESET", "6")), 60),   # the demo's reseed
}
DEMO_RESET_MIN_GAP_S = 10             # global, not per address: one reseed per ten seconds, full stop


class _RateLimiter:
    """A token bucket per (address, bucket name). `clock` is injectable so det/rate-limit can move
    time instead of sleeping. Entries idle for longer than their window are pruned on the way past,
    so a scan of addresses cannot grow the table without bound."""

    def __init__(self, clock=time.monotonic):
        self._buckets = {}            # (ip, name) → [tokens, last_seen]
        self._lock = threading.Lock()
        self._clock = clock

    def allow(self, ip, name, limit, per):
        """(allowed, retry_after_seconds)."""
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get((ip, name), (float(limit), now))
            tokens = min(float(limit), tokens + (now - last) * limit / per)
            if tokens >= 1.0:
                self._buckets[(ip, name)] = [tokens - 1.0, now]
                ok, retry = True, 0
            else:
                self._buckets[(ip, name)] = [tokens, now]
                ok, retry = False, max(1, int(math.ceil((1.0 - tokens) * per / limit)))
            if len(self._buckets) > 5000:
                stale = [k for k, (_, seen) in self._buckets.items() if now - seen > 2 * per]
                for k in stale:
                    del self._buckets[k]
            return ok, retry


_rate = _RateLimiter()


def _client_ip():
    """§XFF — the address the login lockout and the rate limiter key on. A forwarded header
    (Cloudflare's `CF-Connecting-IP`, or a plain reverse proxy's `X-Forwarded-For`) is believed
    only from a peer that could only be a proxy: one inside PROXY_CIDRS when SH_PROXY_CIDR
    configures it, else a private-network or loopback peer (a container network or a LAN proxy —
    the Cloudflare tunnel's cloudflared sits on the compose network, so the demo box keeps
    per-visitor keying without any CIDR set). A public peer, or one that fails to parse, is keyed
    on `request.remote_addr` itself — trusting its own header there would let a direct caller
    rotate a forwarded address past its own lockout, leaving only the global brake."""
    peer = request.remote_addr or "?"
    try:
        peer_addr = ipaddress.ip_address(peer)
        trusted = (any(peer_addr in net for net in PROXY_CIDRS) if PROXY_CIDRS
                   else (peer_addr.is_private or peer_addr.is_loopback))
    except ValueError:
        trusted = False
    if not trusted:
        return peer
    h = request.headers
    return (h.get("CF-Connecting-IP") or (h.get("X-Forwarded-For") or "").split(",")[0].strip()
            or peer)


def _req_hostname():
    """request.host without its port — `.split(":")[0]` truncates an IPv6 literal at its first
    colon (`[::1]:8770` becomes `[`); urlparse's own bracket-aware host parsing does not."""
    return urlparse("//" + (request.host or "")).hostname or ""


def _rate_bucket_for(method, path):
    """Which bucket a request draws from, or None for the unlimited majority (every plain GET)."""
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        return "reset" if path == "/api/demo/reset" else "post"
    if path.startswith("/api/backup") or path.startswith("/api/export"):
        return "expensive"
    return None


@app.before_request
def _abuse_guard():
    cl = request.content_length
    cap = MAX_BODY_BYTES * 8 if request.path == "/api/selftest/client" else MAX_BODY_BYTES
    if cl is not None and cl > cap:       # the browser self-check posts a whole report; private-only
        return jsonify(ok=False, error=f"request body too large — the limit is {cap // 1024} KB"), 413
    if not RATE_LIMITING:
        return
    name = _rate_bucket_for(request.method, request.path)
    if name is None:
        return
    limit, per = RATE_LIMITS[name]
    ok, retry = _rate.allow(_client_ip(), name, limit, per)
    if not ok:
        resp = jsonify(ok=False, error="too many requests — slow down", retry_after=retry)
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry)
        return resp


# ── §AUTH (0.56.0, review S1) — the private console locks itself ─────────────────────────────
# Until this release the private box had no authentication of its own: the Runalyze token, the
# Claude key, the Suunto tokens, the blood markers, the readiness notes and a one-click full-database
# download were protected only by whatever the operator put in front of the container. One published
# port was the whole exposure. Now: an owner passphrase (scrypt, stdlib), a signed HttpOnly SameSite
# session cookie, a login page, a first-boot page that serves nothing else until a passphrase exists,
# a lockout on wrong attempts, and — with SH_TRUST_PROXY_AUTH — a bypass for a request that carries a
# VERIFIED proxy identity: a Cloudflare Access JWT checked against the team's signing keys, or an
# X-Forwarded-User header from an address inside SH_PROXY_CIDR. The public and demo boxes have no
# auth: they hold nothing. The battery flips `_AUTH_ACTIVE` off for its own requests; there is
# deliberately no environment variable that does the same.
PASSPHRASE_MIN = 12
LOGIN_MAX_FAILS = 5          # wrong passphrases from one address before it is locked …
LOGIN_LOCK_BASE_S = 60       # … for a minute, doubling per further failure …
LOGIN_LOCK_MAX_S = 900       # … up to fifteen minutes
LOGIN_GLOBAL_FAILS = 30      # wrong passphrases from ANY address inside the window …
LOGIN_GLOBAL_WINDOW_S = 900  # … after which every address waits LOGIN_LOCK_BASE_S per attempt
SESSION_DAYS = 30
JWKS_TTL_S = 3600
TRUST_PROXY_AUTH = os.environ.get("SH_TRUST_PROXY_AUTH", "").lower() in ("1", "true", "yes")
CF_ACCESS_TEAM = (os.environ.get("SH_CF_ACCESS_TEAM") or "").strip()
CF_ACCESS_AUD = (os.environ.get("SH_CF_ACCESS_AUD") or "").strip()
COOKIE_SECURE = os.environ.get("SH_COOKIE_SECURE", "1").lower() not in ("0", "false", "no")
PROXY_CIDRS = []
for _c in (os.environ.get("SH_PROXY_CIDR") or "").split(","):
    if _c.strip():
        try:
            PROXY_CIDRS.append(ipaddress.ip_network(_c.strip(), strict=False))
        except ValueError:
            print(f"[auth] SH_PROXY_CIDR entry {_c.strip()!r} is not a network — ignored")
_AUTH_ACTIVE = True
_auth_clock = time.time      # injectable, so det/auth can move the lockout clock instead of sleeping
AUTH_EXEMPT_PATHS = frozenset({"/healthz", "/login", "/logout", "/setup", "/favicon.svg",
                               "/apple-touch-icon.png", "/icon-192.png", "/icon-512.png",
                               "/manifest.webmanifest", "/sw.js"})
AUTH_EXEMPT_PREFIXES = ("/static/",)


# scrypt needs 128·n·r bytes; OpenSSL's default cap is 32 MiB, which n=2¹⁵·r=8 exceeds by a hair,
# so `maxmem` is passed explicitly (a ValueError from hashlib is exactly how the first cut of /setup
# answered 500). The exponent rides in the stored string, so the parameters can move later.
_SCRYPT_LOG_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_MAXMEM = 15, 8, 1, 2 ** 27


def _pp_hash(pp):
    salt = os.urandom(16)
    digest = hashlib.scrypt(pp.encode("utf-8"), salt=salt, n=2 ** _SCRYPT_LOG_N, r=_SCRYPT_R,
                            p=_SCRYPT_P, dklen=32, maxmem=_SCRYPT_MAXMEM)
    return (f"scrypt${_SCRYPT_LOG_N}${_SCRYPT_R}${_SCRYPT_P}$" + base64.b64encode(salt).decode("ascii")
            + "$" + base64.b64encode(digest).decode("ascii"))


def _pp_verify(pp, stored):
    try:
        algo, ln, r, p_, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        calc = hashlib.scrypt(pp.encode("utf-8"), salt=base64.b64decode(salt),
                              n=2 ** int(ln), r=int(r), p=int(p_), dklen=32, maxmem=_SCRYPT_MAXMEM)
        return hmac.compare_digest(calc, base64.b64decode(digest))
    except Exception:
        return False


def passphrase_is_set():
    return bool(_secrets_get("passphrase"))


def passphrase_set(pp):
    """Store a new passphrase and revoke every existing session. (ok, error)."""
    pp = pp or ""
    if len(pp) < PASSPHRASE_MIN:
        return False, f"a passphrase needs at least {PASSPHRASE_MIN} characters"
    _secrets_put("passphrase", _pp_hash(pp))
    _secrets_put("passphrase_set_on", _now_iso())
    _bump_session_generation()
    return True, None


def passphrase_clear():
    _secrets_put("passphrase", None)
    _secrets_put("passphrase_set_on", None)
    _bump_session_generation()


def _session_generation():
    """A counter every session cookie carries; bumping it signs every device out at once."""
    try:
        return int(_secrets_get("session_generation") or "1")
    except ValueError:
        return 1


def _bump_session_generation():
    _secrets_put("session_generation", str(_session_generation() + 1))


def _session_signing_key():
    k = _secrets_get("session_key")
    if not k:
        k = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
        _secrets_put("session_key", k)
    return k


def _configure_sessions():
    app.config.update(SESSION_COOKIE_NAME="sh_session", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=COOKIE_SECURE,
                      PERMANENT_SESSION_LIFETIME=timedelta(days=SESSION_DAYS))
    if READONLY or DEMO:
        app.secret_key = secrets.token_bytes(32)   # no sessions on these boxes; Flask insists on a key
        return
    try:
        app.secret_key = _session_signing_key()
    except Exception as e:
        print(f"[auth] session key unavailable ({e}) — using a per-process key; logins will not "
              f"survive a restart")
        app.secret_key = secrets.token_bytes(32)


def _secrets_boot():
    """0.56.0 — at start, on a box that holds secrets: refuse a world-readable store, encrypt what
    is still plaintext, honour SH_PASSPHRASE. READONLY never opens the store."""
    if READONLY:
        return
    try:
        _secrets_conn().close()
    except Exception as e:
        print(f"[secrets] store unavailable: {e}")
        return
    if os.name == "posix":
        mode = os.stat(SECRETS_DB).st_mode & 0o777
        if mode & 0o077:
            print(f"[secrets] REFUSING TO START: {SECRETS_DB} is mode {mode:o}, readable by other "
                  f"users on the host. chmod 600 it (or fix the volume's ownership) and start again.")
            raise SystemExit(3)
    try:
        n = _secrets_migrate()
        if n:
            print(f"[secrets] encrypted {n} stored value(s) at rest")
    except Exception as e:
        print(f"[secrets] migration skipped: {e}")
    if DEMO:
        return
    pp = os.environ.get("SH_PASSPHRASE", "")
    if pp and not passphrase_is_set():
        ok, err = passphrase_set(pp)
        print("[auth] passphrase set from SH_PASSPHRASE" if ok else f"[auth] SH_PASSPHRASE rejected: {err}")
    if not passphrase_is_set():
        print("[auth] no passphrase yet — the console serves only /setup until one is set")


# — proxy identity: Cloudflare Access JWT, or a forwarded user from a trusted network —
_jwks_cache = {"at": 0.0, "keys": {}}
_jwks_lock = threading.Lock()


def _cf_issuer():
    team = CF_ACCESS_TEAM
    if not team:
        return ""
    if not team.startswith("http"):
        team = "https://" + team
    if ".cloudflareaccess.com" not in team:
        team = team.rstrip("/") + ".cloudflareaccess.com"
    return team.rstrip("/")


def _jwks(refresh=False):
    with _jwks_lock:
        age = time.time() - _jwks_cache["at"]
        if _jwks_cache["keys"] and age < JWKS_TTL_S and not refresh:
            return _jwks_cache["keys"]
        if refresh and age < 60:            # an unknown kid must not become a refetch per request
            return _jwks_cache["keys"]
        try:
            r = requests.get(f"{_cf_issuer()}/cdn-cgi/access/certs", timeout=8)
            r.raise_for_status()
            keys = {k["kid"]: k for k in r.json().get("keys", []) if k.get("kty") == "RSA" and k.get("kid")}
            _jwks_cache.update(at=time.time(), keys=keys)
        except Exception as e:
            print(f"[auth] Cloudflare Access key fetch failed: {e}")
        return _jwks_cache["keys"]


def _b64url(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _cf_access_verify(token, now=None):
    """The claims of a valid Cloudflare Access JWT for THIS application, else None. RS256 against
    the team's published keys; issuer, audience and expiry all checked. Fails closed on anything."""
    try:
        h_b64, p_b64, s_b64 = token.split(".")
        header, claims, sig = json.loads(_b64url(h_b64)), json.loads(_b64url(p_b64)), _b64url(s_b64)
    except Exception:
        return None
    if header.get("alg") != "RS256":
        return None
    key = _jwks().get(header.get("kid")) or _jwks(refresh=True).get(header.get("kid"))
    if not key:
        return None
    try:
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives import hashes
        n = int.from_bytes(_b64url(key["n"]), "big")
        e = int.from_bytes(_b64url(key["e"]), "big")
        rsa.RSAPublicNumbers(e, n).public_key().verify(sig, f"{h_b64}.{p_b64}".encode("ascii"),
                                                       padding.PKCS1v15(), hashes.SHA256())
    except Exception:
        return None
    now = now if now is not None else time.time()
    if claims.get("iss") != _cf_issuer():
        return None
    aud = claims.get("aud")
    if CF_ACCESS_AUD not in (aud if isinstance(aud, list) else [aud]):
        return None
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < now:
        return None
    if isinstance(claims.get("nbf"), (int, float)) and claims["nbf"] > now + 60:
        return None
    return claims


def _proxy_user():
    """The identity a trusted proxy vouches for on this request, or None."""
    if not TRUST_PROXY_AUTH:
        return None
    if CF_ACCESS_TEAM and CF_ACCESS_AUD:
        tok = request.headers.get("Cf-Access-Jwt-Assertion") or request.cookies.get("CF_Authorization")
        if tok:
            claims = _cf_access_verify(tok)
            if claims:
                return claims.get("email") or claims.get("sub") or "access"
    if PROXY_CIDRS:
        try:
            ip = ipaddress.ip_address(request.remote_addr or "")
        except ValueError:
            return None
        if any(ip in net for net in PROXY_CIDRS):
            user = (request.headers.get("X-Forwarded-User") or "").strip()
            if user:
                return user
    return None


def _auth_user():
    """Who this request is, or None: a valid session cookie of the current generation, else a
    verified proxy identity."""
    if flask_session.get("auth") is True and flask_session.get("gen") == _session_generation():
        return {"via": "session"}
    u = _proxy_user()
    if u:
        return {"via": "proxy", "user": u}
    return None


_CF_SEEN = {}     # 0.60.0 — the last (UNVERIFIED) Access team + audience a request carried; display only


def _cf_observe():
    """0.60.0 — record the Cloudflare Access team and audience tag the request carries, so the operator
    can read them off Settings → System or `python SparingHorse.py access-seen` instead of hunting
    for them in a dashboard. UNVERIFIED and DISPLAY-ONLY: nothing here authenticates anything —
    `_proxy_user` still checks the signature, issuer, audience and expiry before trusting a token.
    The issuer is the value to eyeball: a token from a stranger's team would print a stranger's name
    here, which is why prepare_env.sh asks before writing it."""
    tok = request.headers.get("Cf-Access-Jwt-Assertion") or request.cookies.get("CF_Authorization")
    if not tok or tok.count(".") != 2:
        return
    try:
        seg = tok.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
        iss = str(claims.get("iss") or "")
        aud = claims.get("aud")
        aud = aud[0] if isinstance(aud, list) and aud else aud
        team = iss.split("//")[-1].split(".")[0] if ".cloudflareaccess.com" in iss else ""
    except (ValueError, TypeError, AttributeError):
        return
    if not (team and isinstance(aud, str) and re.fullmatch(r"[0-9a-f]{64}", aud)
            and re.fullmatch(r"[a-z0-9][a-z0-9-]*", team)):
        return
    if _CF_SEEN.get("team") == team and _CF_SEEN.get("aud") == aud:
        return
    _CF_SEEN.update(team=team, aud=aud, at=_now_iso())
    try:
        db = get_db()
        set_meta(db, "cf_access_seen", json.dumps(_CF_SEEN))
        db.commit()
    except sqlite3.Error:
        pass


def access_seen(db):
    """The recorded team + audience (this process first, else what another process stored)."""
    if _CF_SEEN.get("team"):
        return dict(_CF_SEEN)
    raw = get_meta(db, "cf_access_seen")
    try:
        d = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        d = None
    return d if isinstance(d, dict) and d.get("team") else None


@app.before_request
def _auth_guard():
    if READONLY or DEMO or not _AUTH_ACTIVE:
        return
    p = request.path
    if p in AUTH_EXEMPT_PATHS or p.startswith(AUTH_EXEMPT_PREFIXES):
        return
    _cf_observe()
    is_api = p.startswith("/api/")
    if not passphrase_is_set():
        if is_api:
            return jsonify(ok=False, error="no passphrase set yet — open /setup", setup="/setup"), 401
        return redirect("/setup")
    u = _auth_user()
    if u:
        g.auth = u
        return
    if is_api:
        return jsonify(ok=False, error="login required", login="/login"), 401
    nxt = request.full_path if request.query_string else request.path
    return redirect("/login?next=" + quote(nxt, safe=""))


# — lockout —
_login_fail = {}             # address → (count, locked_until)
_login_global = [0, 0.0]     # [count, window_start]
_login_lock = threading.Lock()


def _login_locked(ip):
    """Seconds this address must still wait, or 0."""
    now = _auth_clock()
    with _login_lock:
        cnt, until = _login_fail.get(ip, (0, 0.0))
        if until > now:
            return int(until - now) + 1
        gcount, gstart = _login_global
        if now - gstart < LOGIN_GLOBAL_WINDOW_S and gcount >= LOGIN_GLOBAL_FAILS:
            return LOGIN_LOCK_BASE_S
    return 0


def _login_note(ip, ok):
    now = _auth_clock()
    with _login_lock:
        if ok:
            _login_fail.pop(ip, None)
            return
        cnt, until = _login_fail.get(ip, (0, 0.0))
        cnt += 1
        if cnt >= LOGIN_MAX_FAILS:
            until = now + min(LOGIN_LOCK_BASE_S * (2 ** (cnt - LOGIN_MAX_FAILS)), LOGIN_LOCK_MAX_S)
        _login_fail[ip] = (cnt, until)
        gcount, gstart = _login_global
        if now - gstart >= LOGIN_GLOBAL_WINDOW_S:
            gcount, gstart = 0, now
        _login_global[:] = [gcount + 1, gstart]
        if len(_login_fail) > 5000:
            for k in [k for k, (c, u) in _login_fail.items() if u < now and c < LOGIN_MAX_FAILS]:
                del _login_fail[k]


def _safe_next(n):
    return n if n and n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"


def _cookie_will_stick():
    """Will the browser keep a Secure session cookie from this request? Loopback counts as a secure
    context in every current browser."""
    if not COOKIE_SECURE or request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https":
        return True
    return _req_hostname() in ("localhost", "127.0.0.1", "::1")


_AUTH_CSS = (
    "body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg,#ffffff);"
    "color:var(--text,#2a2620);font-family:var(--sans,Inter,system-ui,sans-serif)}"
    ".authcard{width:min(440px,92vw);background:var(--surface,#ffffff);border:1px solid var(--line,#dcdcd8);"
    "border-radius:14px;padding:28px 28px 24px;box-shadow:0 12px 40px rgba(0,0,0,.08)}"
    ".authcard h1{font-family:var(--serif,Georgia,serif);font-weight:500;font-size:26px;margin:0 0 4px}"
    ".authcard .eyebrow{font-family:var(--mono,monospace);font-size:11px;letter-spacing:.12em;text-transform:uppercase;"
    "color:var(--muted,#6f6857);margin:0 0 18px}"
    ".authcard p{font-size:14px;line-height:1.5;color:var(--muted,#6f6857);margin:0 0 14px}"
    ".authcard label{display:block;font-size:12px;font-family:var(--mono,monospace);letter-spacing:.06em;"
    "text-transform:uppercase;color:var(--muted,#6f6857);margin:12px 0 6px}"
    ".authcard input{width:100%;box-sizing:border-box;font:inherit;font-size:16px;padding:10px 12px;"
    "border:1px solid var(--line,#dcdcd8);border-radius:8px;background:var(--bg,#ffffff);color:inherit}"
    ".authcard input:focus-visible{outline:2px solid var(--accent,#c8008f);outline-offset:2px}"
    ".authcard button{margin-top:18px;width:100%;font:inherit;font-size:15px;font-weight:600;padding:11px;"
    "border:0;border-radius:8px;background:var(--accent,#c8008f);color:#fff;cursor:pointer}"
    ".authcard .err{color:var(--danger,#b5563f);font-size:13px;margin-top:12px}"
    ".authcard .foot{font-size:12px;color:var(--muted,#6f6857);margin-top:16px;line-height:1.5}"
)


def _auth_page(title, inner, status=200):
    doc = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
           '<meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<title>Sparing Horse — {html.escape(title)}</title>'
           '<link rel="icon" href="/favicon.svg" type="image/svg+xml">'
           f'<link rel="stylesheet" href="/static/app.css?v={ENGINE_VERSION}">'
           f'<style>{_AUTH_CSS}</style></head><body><main class="authcard">'
           '<p class="eyebrow">Sparing Horse · private console</p>'
           f'{inner}</main></body></html>')
    return html_page(doc), status, {"Cache-Control": "no-store"}


def _setup_form(err=""):
    return (f'<h1>Set a passphrase</h1><p>This console holds the Runalyze token, the API keys and the '
            f'health data. Nothing else is served until it has a passphrase.</p>'
            f'<form method="post" action="/setup">'
            f'<label for="passphrase">Passphrase (at least {PASSPHRASE_MIN} characters)</label>'
            f'<input id="passphrase" name="passphrase" type="password" autocomplete="new-password" '
            f'minlength="{PASSPHRASE_MIN}" required autofocus>'
            f'<label for="confirm">Once more</label>'
            f'<input id="confirm" name="confirm" type="password" autocomplete="new-password" required>'
            f'<button type="submit">Set it and open the console</button>'
            f'{"<div class=err>" + html.escape(err) + "</div>" if err else ""}</form>'
            f'<p class="foot">Forgotten later: <code>python SparingHorse.py passphrase --reset</code> '
            f'inside the container clears it and this page comes back.</p>')


def _login_form(nxt, err=""):
    return (f'<h1>Passphrase</h1>'
            f'<form method="post" action="/login">'
            f'<input type="hidden" name="next" value="{html.escape(_safe_next(nxt), quote=True)}">'
            f'<label for="passphrase">Passphrase</label>'
            f'<input id="passphrase" name="passphrase" type="password" autocomplete="current-password" required autofocus>'
            f'<button type="submit">Open the console</button>'
            f'{"<div class=err>" + html.escape(err) + "</div>" if err else ""}</form>'
            f'<p class="foot">Sessions last {SESSION_DAYS} days on this device.</p>')


@app.route("/setup", methods=["GET", "POST"])
def auth_setup():
    if READONLY or DEMO or passphrase_is_set():
        return jsonify(ok=False, error="not found"), 404
    if request.method == "GET":
        return _auth_page("set a passphrase", _setup_form())
    pp, confirm = request.form.get("passphrase", ""), request.form.get("confirm", "")
    if pp != confirm:
        return _auth_page("set a passphrase", _setup_form("the two entries differ"), 400)
    ok, err = passphrase_set(pp)
    if not ok:
        return _auth_page("set a passphrase", _setup_form(err), 400)
    flask_session.permanent = True
    flask_session.update(auth=True, gen=_session_generation(), at=_now_iso())
    print("[auth] passphrase set through /setup")
    return redirect("/")


@app.route("/login", methods=["GET", "POST"])
def auth_login():
    if READONLY or DEMO:
        return redirect("/")
    if not passphrase_is_set():
        return redirect("/setup")
    nxt = request.values.get("next", "/")
    if request.method == "GET":
        if _auth_user():
            return redirect(_safe_next(nxt))
        return _auth_page("log in", _login_form(nxt))
    ip = _client_ip()
    wait = _login_locked(ip)
    if wait:
        return _auth_page("log in", _login_form(nxt, f"too many attempts — try again in {wait} s"), 429)
    if not _pp_verify(request.form.get("passphrase", ""), _secrets_get("passphrase") or ""):
        _login_note(ip, False)
        print(f"[auth] wrong passphrase from {ip}")
        return _auth_page("log in", _login_form(nxt, "that is not the passphrase"), 401)
    _login_note(ip, True)
    flask_session.permanent = True
    flask_session.update(auth=True, gen=_session_generation(), at=_now_iso())
    if not _cookie_will_stick():
        return _auth_page("logged in, but",
                          '<h1>Logged in — but the cookie will not stick</h1>'
                          f'<p>This console is reached over plain http on <code>{html.escape(request.host)}</code>, '
                          'and the session cookie is marked Secure, so the browser will drop it. Put TLS in '
                          'front (see DEPLOY.md), or for a LAN-only box set <code>SH_COOKIE_SECURE=0</code>.</p>')
    return redirect(_safe_next(nxt))


@app.route("/logout", methods=["GET", "POST"])
def auth_logout():
    flask_session.clear()
    return redirect("/login")


@app.get("/api/auth/status")
def api_auth_status():
    if READONLY or DEMO:
        return jsonify(ok=True, mode="none")
    u = getattr(g, "auth", None) or {}
    return jsonify(ok=True, mode=u.get("via", "session"), user=u.get("user"),
                   passphrase_set_on=_secrets_get("passphrase_set_on"), cookie_secure=COOKIE_SECURE,
                   trust_proxy=TRUST_PROXY_AUTH, cf_access=bool(CF_ACCESS_TEAM and CF_ACCESS_AUD),
                   proxy_cidr=[str(n) for n in PROXY_CIDRS], session_days=SESSION_DAYS)


@app.post("/api/auth/passphrase")
def api_auth_passphrase():
    """Change the passphrase: the current one must be given, every other session is revoked, this
    one carries on."""
    if READONLY or DEMO:
        return jsonify(ok=False, error="no passphrase on this box"), 403
    d = body()
    stored = _secrets_get("passphrase") or ""
    if stored and not _pp_verify(str(d.get("current") or ""), stored):
        return jsonify(ok=False, error="the current passphrase is wrong"), 403
    ok, err = passphrase_set(str(d.get("new") or ""))
    if not ok:
        return jsonify(ok=False, error=err), 400
    flask_session.permanent = True
    flask_session.update(auth=True, gen=_session_generation(), at=_now_iso())
    return jsonify(ok=True)


def html_page(html):
    """Serve an HTML document with a per-request CSP nonce stamped onto every inline <script>.
    The nonce is handed to `_security_headers` (via g) so the Content-Security-Policy can lock
    script execution to these tags + the few trusted hosts — injected markup can't run."""
    nonce = secrets.token_urlsafe(16)
    g.csp_nonce = nonce
    # `<script>` → nonce'd covers the inline blocks; `__SH_NONCE__` is the explicit slot for a tag
    # that already carries attributes (the external /static/app.js), which the bare replace cannot see.
    return (html.replace("<script>", f'<script nonce="{nonce}">')
                .replace("__SH_NONCE__", nonce))


@app.after_request
def _security_headers(resp):
    """Defence-in-depth headers on every response. CSP is the blanket XSS mitigation (it backstops
    the per-sink escaping); the rest block sniffing/clickjacking/referrer-leak. The CSP is only set
    on HTML pages (which carry a nonce) — JSON/asset responses don't need a script policy."""
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    # 0.55.2 (review S8) — the page asks for none of these; say so, so a script that somehow ran here
    # could not ask either.
    resp.headers.setdefault("Permissions-Policy", "geolocation=(), camera=(), microphone=(), payment=()")
    # HSTS only when the request actually came over TLS — behind the tunnel or a proxy that says so
    # (`X-Forwarded-Proto: https`), or a TLS listener of our own. Never on plain http: a browser that
    # cached HSTS for a LAN hostname could not reach the box again until it expired.
    if request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    nonce = getattr(g, "csp_nonce", None)
    if nonce:
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            # 0.55.2 — Leaflet is served from /static/vendor now, so no third-party host may run a
            # script here at all. `'strict-dynamic'`: only the nonce'd tags and the scripts THEY
            # create (app.js appends the Leaflet <script>) may execute; a host allowlist is ignored
            # by browsers that understand it, which is the point — an injected `<script src=…>`
            # from any host is dead whether or not it names one we once trusted.
            f"script-src 'nonce-{nonce}' 'strict-dynamic'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; "
            "img-src 'self' data: https://*.tile.openstreetmap.org; "
            # `worker-src` was never declared, so the browser fell back to `script-src` — which
            # allows a nonce and unpkg and nothing else, and a nonce cannot be attached to a worker
            # script. The result: `navigator.serviceWorker.register("/sw.js")` has been BLOCKED on
            # every box since the CSP landed (`git log -S worker-src` finds nothing), so the PWA
            # layer this app ships — sw.js, the manifest, the icons — has never once run. The
            # registration `.catch()`es silently, which is why it stayed invisible until a demo page
            # load surfaced the console error. Same-origin only: it grants the worker exactly what
            # `default-src 'self'` already grants everything else.
            "worker-src 'self'; "
            "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'"
        )
    return resp


def body():
    """Parsed JSON request body. Requires Content-Type: application/json (no force) so a cross-site
    HTML form — which can't set that header without tripping a CORS preflight — can't forge a write.
    Tolerant of a missing/blank/malformed payload otherwise: always a dict."""
    return request.get_json(silent=True) or {}


def _int_arg(name, default, lo=1, hi=None):
    """A bounded integer query parameter, or a JSON 400 — never a bare int() that answers junk with an
    HTML 500 (0.26.3; det/api-validation). Returns (value, None) or (None, (response, 400)): absent/blank
    ⇒ default; non-integer or out of [lo, hi] ⇒ the 400."""
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default, None
    v = request.args.get(name, type=int)
    if v is None or v < lo or (hi is not None and v > hi):
        bound = f"between {lo} and {hi}" if hi is not None else f"≥ {lo}"
        return None, (jsonify(ok=False, error=f"{name} must be an integer {bound}"), 400)
    return v, None


# [0-9], not \d: in a str pattern \d matches any script's digits ("1٩:30"), which the browser
# then reads as an Invalid Date.
_GUN_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


def _start_time(v):
    """§GUN — normalize an objective's gun time to "HH:MM" (24-hour local) or raise ValueError.
    Strict at the API edge, the same posture as the `_date()` guard on the add/move paths: junk
    rejected HERE, never stored to poison every later render. None/"" → None (the field is
    optional; absent counts to midnight)."""
    if v is None or v == "":
        return None
    v = str(v).strip()
    if not _GUN_RE.match(v):
        raise ValueError(f"start_time must be HH:MM (24-hour), got {v!r}")
    return v


def _start_tz(v):
    """SH-64 — normalize an objective's gun-time zone to an IANA name or raise ValueError. Strict at
    the API edge, like `_start_time()`: a name this host's tzdata does not know is rejected HERE.
    None/"" → None (optional; absent means the viewer's own zone)."""
    if v is None or v == "":
        return None
    v = str(v).strip()
    if v not in zoneinfo.available_timezones():
        raise ValueError(f"start_tz must be an IANA time zone such as Europe/Madrid, got {v!r}")
    return v


def replan(db, mutate):
    """Re-periodize around a write (§6b): snapshot the plan, apply `mutate`, regenerate, commit, return
    the diff. Centralises the invariant that every objective/adjustment change re-anchors the road
    ahead — and (0.26.3) that the write and its re-plan land TOGETHER. The mutation stays uncommitted
    until `regenerate` has digested it: save_plan commits the write and the new plan at once; when no
    plan can be built without raising (the last race removed ⇒ maintenance) the explicit commit keeps
    the write; and a re-plan that RAISES rolls the write back and answers JSON 500 — never an HTML 500
    over a half-applied change. Before this the write was committed FIRST: a malformed objective date
    landed, then poisoned every later regeneration (the nightly included — /api/plan kept serving the
    last saved plan while every generate raised) until the row was deleted by hand (Codex review,
    2026-08-20; det/api-validation drives the raise for real).

    §OBJ2 (0.72.0) — serialised under `_plan_lock`, the same lock the Generate button takes: an
    objective/adjustment write is just as much a full re-plan on the NAS's Celeron, and an unthrottled
    Add button once fired 28 of them from 12 clicks in 8 minutes."""
    with _plan_lock:
        try:
            base = plan_baseline(db)
            mutate()
            out = regenerate(db, baseline=base)
            db.commit()
        except Exception as e:
            db.rollback()
            return jsonify(ok=False, error=f"change not applied — re-planning failed: {e}"), 500
    return jsonify(out)


# ── §PV — the public projection: an ALLOWLIST, one serializer per resource ───────────────────
# TECH-3. Until now every public endpoint redacted by SUBTRACTION: serve the private payload, then
# `pop()` the fields someone remembered were personal. A blocklist is only ever as good as the last
# person to think about it, and this one had already failed twice in the field — the §AV away dates
# rode into /api/log inside week dicts nobody enumerated (0.27.1), and building this allowlist found
# two more the pops never named: `/api/shape` was serving `latest.raw`, the WHOLE Runalyze snapshot
# payload (HRV baseline + normal range, the easy-TRIMP bands, rest-day counts), and the same endpoint
# handed out `last_sync` — the household routine timestamp /healthz deliberately reduces to booleans
# (TECH-8) and the freshness chip keeps private (UX-4). The public page footer printed it.
#
# So the posture inverts: a field reaches the public box because it is NAMED here, never because
# nobody remembered to remove it. A new column, a new engine field, a new nested dict is PRIVATE
# until someone adds it to a spec — the failure mode becomes "the public page is missing something",
# which is visible, instead of "the public page is showing something", which is not.
#
# A spec is data: `True` publishes the value verbatim (a scalar, or a leaf whose whole subtree is
# public); a dict is an allowlist applied to a dict — or to every dict in a list. Nothing else
# survives. The specs are deliberately FLAT and boring to read: this is a file a reviewer must be
# able to audit in one pass, which is the property `pop()` calls scattered over 30 endpoints lacked.
_PV_REPS = {"detail": True, "effort": True, "km": True, "minutes": True, "pace_zone": True,
            "trimp": True, "zone": True}
_PV_QUALITY = {"attach": True, "component": True, "frac": True, "kind": True, "label": True,
               "rec_min": True, "rep_min": True, "structure": True, "zone": True}
# NOT `reflection`: the free-text "how it felt" is the readiness-note posture — private (§H7).
_PV_SESSION = {"activity_id": True, "actual": {"km": True, "pace": True}, "component": True,
               "date": True, "done": True, "kind": True, "km": True, "long_step_capped": True,
               "long_max_capped": True,   # §LRMAX — the long-run limit held this run (prescription)
               "long_held": True,   # §LRH — the long run kept its rung on a straddling week
               "moved_from": True,   # SH-120 — the prescription's former date, same class as `date`
               "minutes": True, "missed": True, "note": True, "optional": True,
               "pace_zone": True, "race": True,   # §RACE — race day, already public via objectives
               # §TT2 — the same reasoning one priority tier down: the plan already publishes
               # `tune_ups` (label, date, type, priority) and /api/objectives is public, so the
               # flag saying "this race day is the B/C one" reveals nothing new. Withholding it
               # would make the public card unable to tell a tune-up from the goal race.
               "tune_up": True,
               "reps": _PV_REPS, "rest_gated": True, "rest_shed_km": True,
               "limit_shed_km": True,   # §LRDIST — the km the race's long-run limit held back (prescription)
               "runs": True, "strides": True, "trimp": True,
               # `unplanned` = a run on a day the plan places no session. It carries `km: None`
               # (there IS no prescription), and the card reads the FLAG to know that — so
               # withholding it while publishing the None made the public line render "nullk →
               # 8.6k" under a ✓, as if the athlete had been told to run an unknown distance.
               # The seed DB never lays an unplanned run, which is why the public-surface diff
               # never saw this field. Describes the PRESCRIPTION's absence, not the athlete.
               "unplanned": True,
               "zone": True}   # `optional` = the week-complete rest day; without it the card reads
                               # "Rest day" where the private box reads "Optional — week complete"
# NOT `av_dates` / `av_shed`: away days are an empty-house broadcast (§AV). The 0.27.1 recursive
# strip stays in place for anything outside these views; here the allowlist makes them unreachable
# by construction — a new phase key or a new payload cannot outrun it.
_PV_LIMIT_AXIS = {"ceiling": True, "laid": True, "headroom": True, "binds": True, "basis": True, "unit": True}
_PV_WEEK = {"adjusted": True, "clipped": True, "deload_forced": True, "deload_pulled": True,
            "elapsed": True, "eq_km": True, "freq_actual": True, "frequency_met": True,
            "frozen": True, "intent": True, "intent_km": True, "intent_runs": True, "km": True,
            # §P1 — the structured role/phase behind the `intent` sentence already published
            # above. Strictly less revealing than the sentence they are derived from.
            "phase": True, "role": True, "km_level": True,   # §C — what a down week asks if its deload is retired
            "km_ahead": True, "km_done": True, "long": True, "partial": True, "peak_acwr": True,
            # §LRH — the hold, named: the same class as `long_step_capped` (a governor annotation)
            "long_held": {"km": True, "rung_km": True, "basis": True},
            "run_moved": {"from": True, "to": True},   # SH-120 — prescription dates, not athlete history
            "day_share": True,   # §DAYSHARE — the days ahead kept their own lay: the same class, a flag
            "pk": True, "prog_ridden": True, "proj_acwr": True, "proj_acwr_flat": True,
            "proj_acwr_soft": True, "proj_ctl": True, "quality": _PV_QUALITY, "runs": True,
            # the governor's own annotations — the chips the week card renders. Same class as
            # `clipped`/`proj_acwr` above: they describe the PRESCRIPTION, not the athlete. Missed on
            # the first pass because the seeded fixture never triggers them (found on the live plan,
            # 2026-08-22): `long_step_capped` prints "long-run held (+10%)", `fatigue_capped` feeds
            # the ease note, `long_capped`/`long_flat` say why a week has no distinct long run.
            "fatigue_capped": True, "long_capped": True, "long_flat": True,
            # §P2 (0.59.0) — both denominators and where they diverge: a description of the
            # prescription (and, on a frozen week, the km already public as `km_done`).
            "bar": {"intent_km": True, "sheet_km": True, "training_km": True, "ratio": True, "ran_km": True,
                    "governor_basis": True, "adherence_basis": True, "diverge": True, "note": True},
            # §C (0.59.0) — the deload governor's read: the numbers are the prescription's own; the
            # readiness gate and the token's reason are health-adjacent and withheld.
            "deload": {"positional": True, "judged": True, "week": True,
                       "block": {"start": True, "intent_km": True, "ran_km": True},
                       "absorbed_frac": True, "absorbed_prior": True, "acwr": True, "ctl": True, "atl": True,
                       "cap": True, "gates": {"absorbed": True, "acwr": True, "atl": True},
                       "mode": True, "bias": {"n": True, "median_pct": True, "needs": {"n": True, "median_pct": True}},
                       "retired": True, "offer": True, "source": True, "record_pending": True, "why": True},
            "long_step_capped": True, "long_max_capped": True,   # §LRMAX — same class
            # §REST — same governor-annotation class: the day-spacing gate's honest marker, printed
            # "held to rest days — spacing kept" on the week card. Describes the prescription, not the athlete.
            # §REST2 — `rest_shed_km` is the SIZE of that hold. It travels with the flag for the same
            # reason the flag travels with the lighter km (§100): a number withheld from the box that
            # publishes what it explains is how the public view states something the private one doesn't.
            "rest_gated": True, "rest_shed_km": True,
            # §LRDIST — the same class on a Conservative week: the km the race's long-run limit held back
            # when the runs reached it (no day is added there). The card prints it beside the chip.
            "limit_shed_km": True,
            # §LIMITS (0.58.0) — the governors' ceilings and headroom per axis: they describe the
            # PRESCRIPTION (the same class as proj_acwr and eq_km above), never the athlete's body.
            "limits": {"regime": True, "binding": True,
                       "acwr": _PV_LIMIT_AXIS, "long_step": _PV_LIMIT_AXIS, "eq_week": _PV_LIMIT_AXIS,
                       "long_max": {**_PV_LIMIT_AXIS, "km": True, "max_km": True},   # §LRMAX
                       "eq_session": _PV_LIMIT_AXIS, "chronic": _PV_LIMIT_AXIS,
                       "tissue": {"streak": True, "limit": True, "headroom": True, "binds": True, "basis": True, "unit": True,
                                  "exempt": True, "note": True},   # §MESO4 — the peak exemption, named
                       "risk": {"axis": True, "cohort": True, "note": True, "n": True, "basis": True, "read": True}},
            "runs_ahead": True, "runs_done": True, "sessions": _PV_SESSION, "start": True,
            "strides": True, "trimp_total": True, "volume_met": True, "wk": True}
_PV_PHASE = {"builds": True, "clipped_by_acwr": True, "end_atl": True, "end_ctl": True,
             "full_len": True, "start": True, "weeks": _PV_WEEK}
_PV_FINISH = {"anchor_stale": True, "at_ctl": True, "at_evo2": True,
              "band": {"components": {"calibration": True, "disp_a": True, "horizon": True,
                                      "race": True},
                       "hi_hms": True, "hi_seconds": True, "level": True, "lo_hms": True,
                       "lo_seconds": True, "sigma_log": True},
              "correction": True, "curve": {"ctl": True, "evo2": True, "hms": True,
                                            "plus_weeks": True},
              "distance": True, "hms": True, "long_km": True, "note": True, "seconds": True,
              "today": {"at_ctl": True, "at_evo2": True, "gain_seconds": True, "hms": True,
                        "long_km": True, "seconds": True}}
_PV_FEASIBILITY = {"estimate_ctl": True, "finish_time": _PV_FINISH, "note": True,
                   "projected_ctl": True, "verdict": True}

# NOT `adjustment` (free-text/medical context) and NOT `cold_start` (§33f-5 — the seeds carry AGE
# and an HRmax prior in bpm, H7-class). The phase blocks are matched STRUCTURALLY below, so a chain
# segment (bridge1 / peak1 / taper2 …) is allowlisted like any other phase without being named.
_PV_PLAN = {"chain": {"date": True, "feasibility": True, "feasibility_note": True,
                      "finish_time": _PV_FINISH, "label": True,
                      "proj_ctl": True, "role": True, "type": True, "weeks_away": True},
            "engine_running": True, "engine_version": True, "feasibility": _PV_FEASIBILITY,
            "generated_at": True, "mode": True, "note": True,
            "objective": {"date": True, "label": True, "priority": True, "target": True,
                          "type": True, "weeks_away": True},
            "ok": True,
            "pace_zones": {"easy": True, "easy_top": True, "interval": True, "lt1": True,
                           "marathon": True, "p5k": True, "threshold": True},
            "phases": {"date": True,   # §RACE — the race's own date; public already via objectives
                       "key": True, "kind": True, "phase": True, "race": True, "role": True,
                       "type": True, "weeks": True},
            "prog": {"note": True, "ramp": True},
            "regime": {"mode": True, "reason": True},
            "seed_now": {"atl": True, "bridged_days": True, "ctl": True, "effective_vo2max": True,
                         "fallback": True, "from": True, "moved": True,
                         "stale_skipped": True, "stale_unresolved": True,     # §SEED2 — counts, no history
                         "tainted_skipped": True,                               # §SEED3 — a count
                         "was": {"atl": True, "ctl": True, "effective_vo2max": True},
                         "was_from": True},
            "shape": {"atl": True, "ctl": True, "effective_vo2max": True,
                      "seed": {"bridged_days": True, "fallback": True, "from": True,
                               "stale_skipped": True, "stale_unresolved": True, "vo2_fallback": True,
                               "tainted_skipped": True}},
            # `ratio` matters more than it looks: the ease line renders `Math.round((ratio||0)*100)%`,
            # so withholding it does not blank the line — it prints "measured fitness 0% of
            # projection", which is WRONG rather than absent.
            "shape_response": {"basis": True, "factor": True, "projected": True, "ratio": True,
                               "realized": True, "ride_cap": True},
            "tune_ups": {"date": True, "label": True, "priority": True, "type": True}}

# NOT `last_sync` (the household's routine — /healthz gives booleans, so must this) and NOT
# `latest.raw` (the entire upstream snapshot payload, HRV band included), nor the snapshot's own
# `hrv_baseline` / `monotony` / `training_strain`: physiological, H7-class, and the front end reads
# none of them on either box. The last two are §DIR-3 legacy columns — no longer ingested, but the
# rows banked before 0.33.0 still carry values, so they stay named here rather than assumed gone.
_PV_SHAPE = {"duplicate_count": True, "duplicates": True, "ignored": True,
             "history": {"acwr": True, "effective_vo2max": True, "fatigue": True, "fitness": True,
                         "performance": True, "snapshot_date": True},
             "latest": {"acwr": True, "captured_at": True, "effective_vo2max": True,
                        "effective_vo2max_progress": True, "fatigue": True, "fitness": True,
                        "fitness_pct": True, "marathon_shape": True, "performance": True,
                        "snapshot_date": True}}

_PV_LOG = {"adherence": {"done": True, "scheduled": True}, "end": True,
           "ran": {"km": True, "min": True, "runs": True}, "start": True, "today": True,
           "weeks": _PV_WEEK}

# The readiness projection the public box already built by hand (verdict + today's session only):
# same shape, now stated as a spec. The check-in inputs, the free-text note, the HRV signal, the
# reasons and any halt/medical guidance stay private — see api_readiness for how `assessment` is
# rebuilt into generic copy BEFORE this runs (the words are a projection too, not just the fields).
_PV_READINESS = {"date": True,
                 "assessment": {"verdict": True, "action": True, "public": True, "done": True},
                 "session": dict(_PV_SESSION, easy_pace=True, pk=True, week=True)}

# NOT `hr_avg` / `hr_max` (per-run HR is private, the same posture that drops HR from the public
# effort-discipline read) and NOT `cross_training` (which sport, and when — personal).
_PV_ACTIVITY = {"cadence": True, "date": True, "distance": True,
                "duration": True, "elapsed": True, "elevation_up": True, "empty_run": True,
                "id": True, "ignored": True, "pace_min_km": True, "sport": True,
                "sj": {"ids": True, "index": True, "km": True, "min": True, "parts": True},
                "trimp": True}

# NOT `counterfactual.reason` (the regime rationale names the athlete's own history) and NOT
# `scorecard.reckoning` — the settled race result. The public box does not COMPUTE the reckoning
# (api_plandrift gates it on `not READONLY`), which is stronger than redacting it; leaving it out of
# the spec too means dropping that gate one day cannot quietly publish a finish time. The card reads
# `if(sc.reckoning)`, so absent renders exactly as the null it already received.
_PV_DRIFT = {"anchor": {"created_at": True, "for_date": True, "is_current": True, "versions": True},
             "counterfactual": {"ctl": {"ctl": True, "date": True},
                                "distance": {"cum": True, "date": True, "kind": True},
                                "effort": {"date": True, "trimp": True}, "envelope": True,
                                "outcome": {"curve": {"ctl": True, "evo2": True, "hms": True,
                                                      "plus_weeks": True},
                                            "finish": True, "now_finish": True,
                                            "now_peak_ctl": True, "peak_ctl": True},
                                "regime": True, "vs": True},
             "ctl": {"actual": {"ctl": True, "date": True}, "current": {"ctl": True, "date": True},
                     "initial": {"ctl": True, "date": True}},
             "distance": {"current": {"cum": True, "date": True, "kind": True},
                          "initial": {"cum": True, "date": True, "kind": True}},
             "duplicate_count": True,
             "effort": {"actual": {"date": True, "trimp": True},
                        "current": {"date": True, "trimp": True},
                        "initial": {"date": True, "trimp": True}},
             "error": True,
             "finish_drift": {"at_ctl": True, "at_evo2": True, "date": True, "hi": True,
                              "hms": True, "lo": True, "p50": True},
             "ok": True, "outcome": {"ctl": True, "date": True, "verdict": True},
             # §SYM-A — how the engine's own CTL forecast has scored. Published for the same reason
             # the §TR panel is: calibration is the claim the public box exists to make, and a model
             # that shows its own error is making a stronger one than a model that does not.
             "ctl_forecast_bias": {"close_within": True, "direction": True, "lead_days": True,
                                   "lead_span": True, "median_err": True, "median_err_pct": True,
                                   "n": True},
             "race": {"date": True, "label": True, "weeks_away": True},
             "races": {"date": True, "label": True},   # §CHAIN3 — the chain-leg selector's own list
             "scorecard": {"chain": True, "fitness": {"founding": True, "gap": True, "now": True,
                                                      "state": True},
                           "headline": True, "open": True,
                           "race": {"caveat": True, "founding": True, "gap": True, "now": True,
                                    "trend": True, "verdict": True},
                           "settled": True,
                           "volume": {"founding": True, "gap": True, "now": True, "state": True},
                           "weeks_to_go": True},
             "today": True}

# NOT `outcome` / `resolved_at` — a race RESULT is personal (§RL/H7). `SELECT *` feeds this, so the
# allowlist is also what keeps a NEW objectives column off the public box.
# `start_time` IS in: a race's gun time is organizer-published public info, the same class as the
# date (already public) — and the public box's countdown needs it. `start_tz` (SH-64) is in for the
# same reason: it is the RACE's zone, stored on the race; the athlete's own zone never rides this payload.
_PV_OBJECTIVES = {"date": True, "id": True, "label": True, "priority": True, "start_time": True,
                  "start_tz": True, "status": True, "target": True, "type": True}

_PV_WEEKLY = {"km": True, "week": True}

# NOT `hr` (the per-second HR stream), `hr_avg`, `hrmax` or `hrzones` (bpm cutoffs are HR-derived),
# and NOT `path` — route geo leaves only by the private /map (`_strip_geo` runs before this on both
# boxes). `has_hr` stays: the chart needs to know the band is unavailable, not why.
_PV_PROFILE = {"cadence": True, "dist": True, "elevation": True, "error": True, "has_cadence": True,
               "has_elevation": True, "has_gps": True, "has_hr": True, "has_pace": True,
               "pace": True, "v": True}

# NOT `last_sync` / `last_ok` — an unauthenticated probe must not learn when the nightly runs
# (TECH-8). api_healthz builds the public booleans itself; this is the gate that keeps them so.
_PV_HEALTHZ = {"consecutive_failures": True, "db": True, "db_writable": True, "llm": True, "ok": True, "readonly": True,
               "sync_ok": True, "sync_stale": True, "token_configured": True}

# The COUNTERPART to the specs, and the thing that makes them auditable. "Not in PUBLIC_VIEWS"
# otherwise means two very different things at once — "private on purpose" and "nobody has looked at
# this field yet" — and the second is how a leak arrives. Every field the engine can put on a public
# payload must appear in one list or the other; `det/public-view-coverage` fails on a field that is
# in neither, which is what a NEW engine field looks like before anyone has classified it.
#
# Written after shipping the opposite mistake: the first specs were built from the `seed` fixture,
# which never triggers the long-run/fatigue governors, so four annotations the LIVE plan carries
# (`long_step_capped`, `fatigue_capped`, `long_capped`, `long_flat`), the rest day's `optional`
# marker and `shape_response.ratio` were dropped from the public box on 0.31.0 — the tightening
# direction, visible rather than dangerous, but a regression all the same.
# §TR — the track record is the one place the app grades ITSELF, so the public box carries it: a
# model that publishes its misses is making a different claim from one that publishes its forecasts.
# What it must NOT carry is the RESULT. `objectives[].outcome` is withheld (a race result is
# personal, TECH-3), and publishing `p50 + err_pct` would hand it straight back — actual = p50 ×
# (1 + err). So the public race rows publish CALIBRATION and nothing else: was the finish inside the
# band we gave, at what horizon, for a race whose name and date were already public. The weekly CTL
# checkpoints publish in full — both sides of that comparison are already public (`shape.history`
# carries measured fitness, the plan carries `proj_ctl`).
_PV_TRACK_BIAS = {"n": True, "median_err": True, "median_err_pct": True, "lead_days": True, "lead_span": True,
                  "direction": True, "close_within": True}
_PV_TRACK = {"ok": True,
             "ctl": {"n": True, "mae": True, "bias": True, "close_rate": True, "close_within": True,
                     # §SYM-A — the median reading of the same errors the mean above already publishes
                     "forecast_bias": {"n": True, "median_err": True, "median_err_pct": True,
                                       "lead_days": True, "lead_span": True, "direction": True,
                                       "close_within": True},
                     # §TR-A — the ratio is what carries the calibration claim; the raw laid/ran km
                     # for a named past week are training volume, and stay on the private box.
                     "prescription": {"n": True, "median_ran_ratio": True, "over_run": True,
                                      "under_run": True},
                     "points": {"week": True, "predicted": True, "actual": True, "err": True,
                                "lead_days": True, "ran_ratio": True}},
             "races": {"key": True, "kind": True, "label": True, "date": True, "type": True,
                       "horizon_days": True, "in_band": True, "scored_at": True},
             # 0.58.0 — bias per horizon, prescription adherence, readiness-call rates and the override
             # COUNT are calibration; a week's own km stay private (§TR-A), so `overrides.rows` is not here
             "leads": {"7": _PV_TRACK_BIAS, "14": _PV_TRACK_BIAS, "28": _PV_TRACK_BIAS},
             "prescription_rows": {"n": True, "median_ratio": True, "over_run": True, "under_run": True},
             "readiness": {"n": True, "green": {"n": True, "completed_rate": True},
                           "amber_or_red": {"n": True, "completed_rate": True}},
             "overrides": {"n": True},
             "summary": {"races_scored": True, "banded": True, "in_band": True, "in_band_rate": True,
                         "lead_days": True, "t8_days": True}}

# §PV projector/vo2max (0.68.13) — two endpoints the public box has served since they shipped,
# with no allowlist at all: `_pv_project` fails closed now, but an unaudited route still needs its
# own spec to publish anything. The projector draws CTL/ATL/TSB/ACWR and the
# validation-against-Runalyze numbers; the daily TRIMP behind them stays private. The VO₂max tile
# draws the smoothed series only; the raw per-run estimate stays private.
_PV_PROJECTOR = {"history": {"date": True, "ctl": True, "atl": True, "tsb": True, "acwr": True},
                 "validation": {"modeled": {"ctl": True, "atl": True, "tsb": True},
                                "runalyze": {"ctl": True, "atl": True, "tsb": True},
                                "ctl_err": True, "atl_err": True,
                                "tau_ctl": True, "tau_atl": True},
                 "duplicate_count": True}
_PV_VO2MAX = {"months": True, "n": True, "points": {"date": True, "vo2max": True}}

_PV_WITHHELD = {
    "objectives[].raceday", "objectives[].raceday_at",   # SH-11 — the athlete's race-day plan: private only
    "objectives[].default_tz",               # SH-64 — the athlete's own chosen zone: private payloads only; the public row carries just a zone stored on the race
    "shape.health_gap", "shape.health_gap.open", "shape.health_gap.since", "shape.health_gap.last_seen",
    "shape.health_gap.runs_kept", "shape.health_gap.shape_withheld", "shape.health_gap.pending",
    "shape.health_gap.pending[].id", "shape.health_gap.pending[].date", "shape.health_gap.pending[].distance",
    #                                          — §SH137: whether Runalyze is withholding the athlete's heart
    #                                          rate, and which runs wait for it: private; publishing is undecided
    "plan.shape.seed.blank_skipped", "plan.shape.seed.vo2_from",   # §SEED7 — blank snapshot rows passed over, and the
    #                                          date the eVO2max came from: provenance of the seed, private only
    "plan.seed_now.source", "plan.shape.seed.source",   # §SEED6 provenance of the load seed (own state vs Runalyze's rows),
    "plan.shape.seed.runalyze", "plan.shape.seed.own_gap",   #   and how far apart they were: private only; publishing it is not decided
    "track.races[].p50_hms",                 # §TR — publishing the prediction beside its error
    "track.races[].err_pct",                 #   hands back the RESULT: actual = p50 × (1 + err)
    "track.races[].log_score",               # ditto, invertible given sigma
    "track.races[].lo_hms", "track.races[].hi_hms",   # the band brackets the result too
    "track.races[].plan_id",                 # internal
    "track.overrides.rows",                  # 0.58.0 — a week's km, intent and check-in mix: private (§TR-A)
    "readiness.permission",                  # §B (0.59.0) — the token names the check-in and the red evidence: private
    "plan.<phase>.weeks[].deload.gates.readiness",   # §C — whether a fresh positive check-in exists: private
    "plan.<phase>.weeks[].deload.readiness_why",     # §C — the token's own reason: private
    "track.ctl.points[].laid_km",            # §TR-A — the week's prescribed volume …
    "track.ctl.points[].ran_km",             #   … and what was run in it: private, the ratio is public
    "plan.phases[].after", "plan.phases[].after_type",   # §CHAIN2 — the recovery phase's prior race; the console never reads them (the label is in "phase")
    "plan.adjustment",                       # free-text / medical context
    "plan.cold_start",                       # §33f-5 — AGE + an HRmax prior, H7-class
    "plan.<phase>.weeks[].quality[].rot",    # §ROT — the threshold run's position in the rotation; `kind` already names the session
    "plan.<phase>.weeks[].quality[].carve",          # §ROT — the threshold run's lay instruction; `kind` already names the session
    "plan.<phase>.weeks[].sessions[].rot",           # §ROT — the marker on the carved run (the per-session step and §H2's un-carve read it)
    "readiness.session.rot",                         # §ROT — the same marker on today's session in /api/readiness
    "plan.<phase>.weeks[].race_type",        # §LRDIST — the race a week's long-run limit follows; internal, the
    #                                         limit's numbers are public in `limits.long_max`, the console never reads it
    "plan.<phase>.weeks[].av_dates",         # §AV — away days are an empty-house broadcast
    "plan.<phase>.weeks[].av_shed",
    "plan.<phase>.weeks[].sessions[].reflection",   # free text, the readiness-note posture
    "log.weeks[].sessions[].reflection",
    "log.weeks[].av_dates", "log.weeks[].av_shed",
    "shape.last_sync",                       # the household routine — /healthz gives booleans (TECH-8)
    "shape.latest.raw",                      # the whole upstream snapshot payload
    "shape.latest.hrv_baseline",             # physiological, H7-class, read by nothing
    "shape.latest.monotony", "shape.latest.training_strain",   # §DIR-3 legacy: no longer ingested
    "objectives[].created_at",               # when the athlete planned their season
    "objectives[].outcome", "objectives[].resolved_at",      # §RL — a race RESULT is personal
    "objectives[].removed_at",                                # §OBJ3 — when a race came off the calendar
    "activity.hr_avg", "activity.hr_max", "activity.cross_training",
    "activity.date_time",                    # 0.55.1 (review S3) — the TIME of day is the household
    #                                          routine /healthz already keeps private; the date stays
    "activity.title",                        # free text off the watch or Runalyze: may name a place
    #                                          or a companion; never classified as public
    "drift.scorecard.reckoning",             # the settled race result (also not COMPUTED publicly)
    "drift.counterfactual.reason",           # the regime rationale names the athlete's history
    "healthz.last_sync", "healthz.last_ok", "healthz.db_unwritable",
    "profile.hr", "profile.hr_avg", "profile.hrmax", "profile.hrzones", "profile.path",
    "activity.gct_ms", "activity.vo_cm",       # SH-39 (2026-10-19) — belt running dynamics,
    "profile.gct", "profile.vo", "profile.has_gct", "profile.has_vo",
    #                                          private while publishing them is undecided

    # SH-10 (2026-09-14) — classified as withheld: the allowlist already dropped these; listed so a
    # field in neither list fails det/public-view-coverage-all. Review before publishing any of them.
    "healthz.ai", "healthz.ai.narration", "healthz.ai.parsing", "healthz.ai.judgment",
    #                                          — the authenticated private box only; the public/anon
    #                                          reply returns before this key is ever set.
    "readiness.checkin",                      # the raw check-in row: energy/sleep/note/stop_symptom
    "readiness.assessment.source", "readiness.assessment.reasons", "readiness.assessment.evidence",
    "readiness.assessment.signals", "readiness.assessment.signals.energy",
    "readiness.assessment.signals.sleep", "readiness.assessment.signals.hrv",
    "readiness.assessment.hrv", "readiness.assessment.hrv.state",
    "readiness.assessment.halt", "readiness.assessment.unconfirmed",
    "readiness.assessment.bonus", "readiness.assessment.acwr",
    #                                          — SH-15 (2026-09-16): the §6o bonus-run affordance on a
    #                                          green rest day, a flag and the load ratio; they exist only
    #                                          on such a day, so the coverage det first met them on the
    #                                          seeded athlete's first rest day. Dropped publicly as before.
    #                                          — the real assess_readiness() read: the private box
    #                                          never rebuilds api_readiness's generic verdict-only
    #                                          copy, so none of this rides through _PV_READINESS.
    "readiness.permission.declared", "readiness.permission.grant", "readiness.permission.consumers",
    "readiness.permission.checkin_date", "readiness.permission.fresh",
    "readiness.permission.fresh_hours", "readiness.permission.age_h", "readiness.permission.expires",
    "readiness.permission.sleep", "readiness.permission.telemetry",
    "readiness.permission.telemetry.hrv", "readiness.permission.red_evidence",
    "readiness.permission.why",
    #                                          — leaf fields of the already-withheld
    #                                          `readiness.permission` token (§B): exact-match only
    #                                          covers a path as spelled, so each leaf needs its own line.
    "readiness.zones", "readiness.zones.ok", "readiness.zones.hr_anchor",
    "readiness.zones.hr_anchor.anchor", "readiness.zones.hr_anchor.ref",
    "readiness.zones.hr_anchor.hrmax", "readiness.zones.hr_anchor.confidence",
    "readiness.zones.hr_anchor.age_days", "readiness.zones.hr_anchor.source",
    "readiness.zones.pace_anchor", "readiness.zones.pace_anchor.vo2max",
    "readiness.zones.pace_anchor.p5k", "readiness.zones.pace_anchor.p5k_fmt",
    "readiness.zones.pace_anchor.lt1_5k_frac",
    "readiness.zones.rows", "readiness.zones.rows[].key", "readiness.zones.rows[].label",
    "readiness.zones.rows[].zone_idx", "readiness.zones.rows[].pace_target",
    "readiness.zones.rows[].pace_target.sec_km", "readiness.zones.rows[].pace_target.fmt",
    "readiness.zones.rows[].pace_slower_than", "readiness.zones.rows[].pace_slower_than.sec_km",
    "readiness.zones.rows[].pace_slower_than.fmt", "readiness.zones.rows[].hr",
    "readiness.zones.rows[].hr.lo", "readiness.zones.rows[].hr.hi",
    #                                          — §W1's current-zones card (training_zones()): HR bpm
    #                                          bands, private (H7) like /api/hr-zones/derive.
    "profile.hrzones.anchor", "profile.hrzones.ref", "profile.hrzones.cutoffs",
    "profile.hrzones.zones", "profile.hrzones.lthr_confidence",
    #                                          — leaf fields of the already-withheld `profile.hrzones`
    #                                          (bpm-derived).
    "profile.streams_final",                  # the empty-stream branch's own marker; not on the
                                               # public box

    "projector.history[].trimp",              # §PV projector — the daily load number; the public
                                               # page draws CTL/ATL/TSB/ACWR only
    "vo2max.points[].raw",                    # §PV vo2max — the unsmoothed per-run estimate; the
                                               # tile draws the smoothed series
}

PUBLIC_VIEWS = {"activity": _PV_ACTIVITY, "drift": _PV_DRIFT, "healthz": _PV_HEALTHZ,
                "track_record": _PV_TRACK,
                "log": _PV_LOG, "objectives": _PV_OBJECTIVES, "plan": _PV_PLAN,
                "profile": _PV_PROFILE, "readiness": _PV_READINESS, "shape": _PV_SHAPE,
                "weekly": _PV_WEEKLY, "projector": _PV_PROJECTOR, "vo2max": _PV_VO2MAX}


def _pv_project(spec, value):
    """Apply one allowlist to one value. `True` publishes verbatim; a dict allowlists a dict — or
    every dict in a list, so a spec never has to know whether a field holds one week or twenty."""
    if spec is True:
        return value
    if isinstance(value, list):
        return [_pv_project(spec, v) for v in value]
    if not isinstance(value, dict):
        return None              # a dict spec meeting a shape that changed under it (or None) —
                                  # fail closed rather than publish an unaudited shape verbatim
    return {k: _pv_project(sub, value[k]) for k, sub in spec.items() if k in value}


def public_view(resource, payload):
    """§PV — project a payload down to what the PUBLIC box may serve. Pure: it takes no view of
    READONLY, so the call sites stay greppable and the specs stay unit-testable.

    An unknown resource RAISES rather than passing the payload through: a new public endpoint that
    forgets its allowlist must fail loudly on the public box (the blanket handler turns it into a
    clean JSON 500 — §error-shape), never serve a private payload quietly. Fail closed, and loud."""
    if payload is None:
        return None
    try:
        spec = PUBLIC_VIEWS[resource]
    except KeyError:
        raise KeyError(f"no public view defined for {resource!r} — refusing to serve it publicly")
    return _pv_project(spec, payload)


def plan_public_view(plan):
    """§PV — the plan, whose phase blocks are keyed dynamically: base/build/peak/taper/rebase, plus
    a §PER1 chain's own segments (bridge1, peak1, taper2 …). Matching them STRUCTURALLY — any value
    that is a dict carrying `weeks` — means a new segment key is allowlisted like every other phase
    the day it appears, instead of leaking whole until someone enumerates it. That enumeration is
    exactly what the 0.27.0 away-date strip got wrong."""
    out = public_view("plan", plan)
    if isinstance(plan, dict):
        for k, v in plan.items():
            if k not in out and isinstance(v, dict) and "weeks" in v:
                out[k] = _pv_project(_PV_PHASE, v)
    return out


@app.get("/healthz")
def healthz():
    """Liveness + scheduler telemetry (TECH-8). The private box gets the raw timestamps; the PUBLIC box
    gets booleans only — an unauthenticated probe must not learn when the athlete's nightly runs (their
    routine is private), but an uptime check can still see that syncing works and is fresh. SH-60: when
    the database cannot be written, `ok` is false and the status 503, so the container's health column
    turns unhealthy."""
    db = get_db()
    last_sync = get_meta(db, "last_sync")
    last_ok = get_meta(db, "sched:last_ok")
    fails = _sched_fail_count(db)
    unwritable = db_unwritable()
    out = dict(ok=not unwritable, token_configured=bool(config().runalyze_token), db=DB_PATH.exists(),
               llm=llm_available(), readonly=READONLY, consecutive_failures=fails)
    if not READONLY:     # the public box never reports the private box's write state
        out["db_writable"] = not unwritable
    # 0.56.0 — /healthz stays open (the container's healthcheck and an uptime probe carry no cookie)
    # but an UNAUTHENTICATED caller on the private box gets the same booleans the public box serves.
    anon = READONLY or (not DEMO and _AUTH_ACTIVE and _auth_user() is None)
    if anon:
        out.update(sync_ok=bool(last_ok),
                   sync_stale=(not last_ok) or _seconds_since(last_ok) > SCHED_STALE_HOURS * 3600)
        return jsonify(public_view("healthz", out)), (200 if out["ok"] else 503)   # §PV — the booleans are the whole allowlist
    out.update(last_sync=last_sync, last_ok=last_ok, db_unwritable=unwritable,
               ai={"narration": ai_enabled(db, "narration"), "parsing": ai_enabled(db, "parsing"),
                   "judgment": ai_enabled(db, "judgment")})
    return jsonify(out), (200 if out["ok"] else 503)


_sync_lock = threading.Lock()   # one Runalyze pull at a time — page-load syncs, "Sync now", the nightly


@app.post("/api/sync")
def api_sync():
    backfill = request.args.get("backfill") in ("1", "true", "yes")
    auto = request.args.get("auto") in ("1", "true", "yes")
    # Opportunistic page-load sync: skip if we synced very recently, so reloads / multiple tabs
    # don't hammer Runalyze. The nightly job and the manual "Sync now" button stay unthrottled.
    if auto and not backfill:
        last = get_meta(get_db(), "last_sync")
        if last and _seconds_since(last) < AUTO_SYNC_THROTTLE:
            return jsonify(ok=True, skipped=True, last_sync=last)
        # The throttle is check-then-act: N tabs opening together all passed it and fanned out into N
        # incremental pulls (data-safe — INSERT OR REPLACE — but N× the Runalyze calls; Gemini review
        # 2026-08-21 #4). The first to take the lock syncs; the rest report the in-flight one.
        if not _sync_lock.acquire(blocking=False):
            return jsonify(ok=True, skipped=True, in_flight=True, last_sync=last)
    else:
        _sync_lock.acquire()          # "Sync now" / backfill queue behind an in-flight pull, never race it
    try:
        return jsonify(run_sync(backfill=backfill))
    except RunalyzeError as e:
        return jsonify(ok=False, error=str(e)), 502
    except Exception as e:                       # never leak an HTML 500 to the JSON client
        return jsonify(ok=False, error=f"sync failed: {e}"), 500
    finally:
        _sync_lock.release()


def _health_gap_view(db):
    """The stored heart-rate-gap record with `pending` expanded to {id, date, distance} rows; None when
    there is no record. Private: `shape.health_gap` is withheld from the public view."""
    try:
        rec = json.loads(get_meta(db, HEALTH_GAP_KEY) or "null")
    except ValueError:
        return None
    if not isinstance(rec, dict):
        return None
    ids = rec.get("pending") or []
    rows = []
    if ids:
        qs = ",".join("?" * len(ids))
        rows = [dict(r) for r in db.execute(
            f"SELECT id, date, distance FROM activities WHERE id IN ({qs}) ORDER BY date ASC, id ASC",
            ids).fetchall()]
    return {**rec, "pending": rows}


@app.get("/api/shape")
def api_shape():
    db = get_db()
    latest = latest_snapshot(db)
    history = db.execute(
        "SELECT snapshot_date, effective_vo2max, fitness, fatigue, performance, acwr "
        "FROM shape_snapshots ORDER BY snapshot_date ASC"
    ).fetchall()
    dups = find_duplicates(db)
    # the dup ROWS (id + date), not just the count — so the banner can offer a direct 🗑 delete on
    # each leftover row (an OLD dup isn't reachable via the latest-activity tile otherwise).
    dup_rows = []
    if dups:
        qs = ",".join("?" * len(dups))
        dup_rows = [dict(r) for r in db.execute(
            f"SELECT id, date, distance FROM activities WHERE id IN ({qs}) ORDER BY date DESC",
            dups).fetchall()]
    ignored = db.execute(
        "SELECT i.id, a.date, a.distance, i.reason FROM ignored_activities i "
        "LEFT JOIN activities a ON a.id = i.id ORDER BY a.date DESC").fetchall()
    out = dict(
        latest=dict(latest) if latest else None,
        history=[dict(r) for r in history],
        last_sync=get_meta(db, "last_sync"),
        duplicate_count=len(dups),
        duplicates=dup_rows,
        ignored=[dict(r) for r in ignored],
        health_gap=_health_gap_view(db),
    )
    # §PV — `latest` is a whole snapshot ROW: it carried `raw`, the entire upstream payload (HRV
    # baseline + normal range, easy-TRIMP bands, rest-day counts), out to the public box, and
    # `last_sync` handed a stranger the household's nightly time that /healthz reduces to booleans.
    # Neither was ever named by a pop; both are absent now because neither is named by the allowlist.
    return jsonify(public_view("shape", out) if READONLY else out)


@app.get("/api/hr-zones/derive")
def api_hr_zones_derive():
    """Private diagnostic: reconstruct the HR zone cutoffs (%HRmax) from Runalyze's per-activity
    zone distribution. Read-only, derives nothing into the DB — for eyeballing before the chart
    colours by them. Needs the MCP token, so it's private-only."""
    if READONLY:
        return jsonify(ok=False, error="diagnostics are private"), 403
    return jsonify(derive_hr_zones(get_db()))


@app.get("/api/lthr")
def api_lthr():
    """Private diagnostic: the data-derived LTHR (lactate-threshold HR) + its confidence/source. Pure
    read, derives nothing into the DB. HR is private (H7), so private-only even though it needs no token."""
    if READONLY:
        return jsonify(ok=False, error="diagnostics are private"), 403
    return jsonify(derive_lthr(get_db()))


@app.get("/api/hr-zones")
def api_hr_zones():
    """Private diagnostic: the app's OWN HR-zone model (bpm) — LTHR-anchored when trustworthy, %HRmax
    fallback otherwise (see hr_zones). Pure read, token-free; distinct from /api/hr-zones/derive, which
    reconstructs Runalyze's own zones for corroboration. HR is private (H7), so private-only."""
    if READONLY:
        return jsonify(ok=False, error="diagnostics are private"), 403
    return jsonify(hr_zones(get_db()))


@app.get("/api/lt1")
def api_lt1():
    """Private diagnostic: the fitness-tracking LT1 (§3.4) — the PACE-anchored easy bar (≈80% 5k pace, off
    current VO2max) + the HR cross-check + a detrained flag. Pure read; bundles the HR cross-check, so
    private-only (H7)."""
    if READONLY:
        return jsonify(ok=False, error="diagnostics are private"), 403
    return jsonify(lt1(get_db()))


@app.get("/api/zones")
def api_zones():
    """Private: the 'Current zones' card — training-intent rows with fitness-tracking pace windows
    (VDOT) + HR bands (unified hr_zones grid). Carries HR + the LTHR anchor ⇒ private-only (H7),
    same guard as /api/lt1."""
    if READONLY:
        return jsonify(ok=False, error="diagnostics are private"), 403
    return jsonify(training_zones(get_db()))


@app.get("/api/pace-hr-coherence")
def api_pace_hr_coherence():
    """Private diagnostic: do the pace-prescription and HR-judgment models agree? (See pace_hr_coherence.)
    Pure read, surfaces divergence only — never adjusts the plan. HR-derived ⇒ private-only."""
    if READONLY:
        return jsonify(ok=False, error="diagnostics are private"), 403
    return jsonify(pace_hr_coherence(get_db()))


@app.get("/api/effort-discipline")
def api_effort_discipline():
    """§6m — effort vs prescription over the recent window. PRIVATE console = the HR-led read (per-run
    HR + TE + feeling); PUBLIC read-only showcase = a SANITIZED pace-based easy-discipline score with no
    HR or personal critique (READONLY → public=True). `?days=N` (default 21)."""
    days, err = _int_arg("days", EFFORT_WINDOW_DAYS, hi=3650)
    if err:
        return err
    return jsonify(effort_discipline(get_db(), window_days=days, public=READONLY))


@app.get("/api/run-metrics")
def api_run_metrics():
    """The queryable per-run metrics table + the self-re-running feel/heat/load analysis. Every column
    is HR/health-derived, so this is PRIVATE-ONLY — 403 under READONLY (the coherence pattern, never the
    sanitized effort-discipline one). `?route=<id>` filters to one recurring route, `?days=N` to a
    window, `?limit=N` caps rows; `?analysis=0` returns just the table."""
    if READONLY:
        return jsonify(ok=False, error="per-run metrics are private"), 403
    db = get_db()
    route, err = _int_arg("route", None)
    if err:
        return err
    days, err = _int_arg("days", None, hi=3650)
    if err:
        return err
    limit, err = _int_arg("limit", None, hi=10000)
    if err:
        return err
    example, err = _int_arg("example", None)
    if err:
        return err
    out = {"ok": True, "rows": run_metrics(db, route_id=route, days=days, limit=limit)}
    if request.args.get("analysis", "1") != "0":
        out["analysis"] = run_metrics_analysis(db)
        # the worked example anchors on the latest run (or ?example=<id>), independent of the row filters
        out["worked_example"] = worked_example(db, activity_id=example)
    return jsonify(out)


@app.get("/api/durability")
def api_durability():
    """§3.3 durability read (long-run aerobic decoupling — Davis resilience) for the readiness-section
    tracker tile. Decoupling is HR-adjacent → PRIVATE-ONLY, the /api/run-metrics discipline. It stays
    MEASURE-FIRST: the tile displays the signal + its trend and accumulates cases; durability still
    governs nothing."""
    if READONLY:
        return jsonify(ok=False, error="durability is private"), 403
    return jsonify(durability_signal(get_db()))


@app.get("/api/efficiency")
def api_efficiency():
    """§EF aerobic-efficiency read (speed per heartbeat + the temperature each run was run in) for the
    readiness section's full-width chart. HR-derived → PRIVATE-ONLY, the /api/run-metrics discipline.
    MEASURE-FIRST: the card displays and trends; efficiency governs nothing."""
    if READONLY:
        return jsonify(ok=False, error="efficiency is private"), 403
    days, err = _int_arg("days", EFFICIENCY_WINDOW_D, hi=3650)
    if err:
        return err
    return jsonify(efficiency_signal(get_db(), window_days=days))


@app.get("/api/projector")
def api_projector():
    """The reconstructed fitness/fatigue curve + a validation of the model against
    Runalyze's reported values. `?days=N` trims the returned history (default 180)."""
    db = get_db()
    days, err = _int_arg("days", 180, hi=3650)
    if err:
        return err
    hist = reconstruct_history(db)
    modeled, snap = current_model(db)
    valid = None
    if modeled and snap:
        valid = {
            "modeled": {"ctl": modeled["ctl"], "atl": modeled["atl"], "tsb": modeled["tsb"]},
            "runalyze": {"ctl": snap["fitness"], "atl": snap["fatigue"], "tsb": snap["performance"]},
            "ctl_err": round(modeled["ctl"] - (snap["fitness"] or 0), 2),
            "atl_err": round(modeled["atl"] - (snap["fatigue"] or 0), 2),
            "tau_ctl": TAU_CTL, "tau_atl": TAU_ATL,
        }
    out = {"history": hist[-days:], "validation": valid, "duplicate_count": len(find_duplicates(db))}
    return jsonify(public_view("projector", out) if READONLY else out)


# ── Plan drift (§6b made visible — the initial road vs the road as it stands) ─
# The thesis says the plan MOVES, visibly, in both directions; the existing diff only shows the
# last step. These helpers reconstruct the cumulative shape of a saved plan so the *original* road
# can be drawn against where the plan stands now — slow-moving, weekly cadence.

def _plan_weeks(plan):
    """Every training week of a saved plan (across rebase + all phase blocks), sorted by start.
    Each carries {start, km, trimp_total, sessions}."""
    weeks = []
    for v in plan.values():
        if isinstance(v, dict) and isinstance(v.get("weeks"), list):
            weeks.extend(v["weeks"])
    return sorted((w for w in weeks if w.get("start")), key=lambda w: w["start"])


def _plan_daily_trimps(plan, since=None):
    """{date: TRIMP} from every planned session (optionally only on/after `since`) — the load
    schedule to roll the projector over, so a plan's CTL trajectory uses the SAME math as the
    fitness/fatigue chart rather than a parallel guess."""
    out = {}
    for w in _plan_weeks(plan):
        for s in w.get("sessions", []):
            d = s.get("date")
            if not d or (since and d < since):
                continue
            out[d] = out.get(d, 0.0) + (s.get("trimp") or 0.0)
    return out


def _weekly_ctl(curve, since=None, upto=None):
    """Reduce a daily projector curve to ONE CTL point per ISO week (the week's settled, end-of-week
    value) — the slow-moving cadence the drift view wants. `since`/`upto` clip the window."""
    byweek = {}
    for p in curve:
        d = _date(p["date"])
        if (since and d < since) or (upto and d > upto):
            continue
        byweek[_monday(d)] = p["ctl"]   # later days in the week overwrite → end-of-week value
    return [{"date": m.isoformat(), "ctl": v} for m, v in sorted(byweek.items())]


def _actual_weekly_km():
    """{Monday(date): running km} for every ISO week we own — actuals for the cumulative line."""
    out = {}
    for r in db_weekly_running():
        y, w = (int(x) for x in r["week"].split("-W"))
        out[isoweek_monday(y, w)] = r["km"]
    return out


def _actual_weekly_trimp(db):
    """{Monday(date): summed TRIMP} per ISO week — the de-duplicated, whole-body load actually done
    (same series that drives CTL), the effort companion to actual km."""
    out = {}
    for d, t in daily_trimp_series(db).items():
        out[_monday(_date(d))] = out.get(_monday(_date(d)), 0.0) + t
    return out


def isoweek_monday(year, wk):
    from datetime import date, timedelta
    jan4 = date(year, 1, 4)
    return jan4 - timedelta(days=jan4.weekday()) + timedelta(weeks=wk - 1)


def _chain_drift(anchor, current, today, race_date, dup_count):
    """§6q/#3 — multi-peak awareness for the drift scorecard. The scorecard's `race` axis settles only
    the FINAL peak, but a chained build (§6q) has earlier A-races whose race-day projection also drifts.
    Returns (chain_drift, next_peak):
      • chain_drift — one entry per A-race across the founding (anchor) + current chains, its founding vs
        current projected race-day CTL matched BY DATE (graceful when a pre-§6q founding plan carries no
        chain → founding None → trend 'unknown'), with the same ±0.5 gaining/slipping/steady trend the
        race axis uses (suppressed to 'unknown' while a duplicate inflates the snapshot).
      • next_peak — the nearest A-race still ahead of today but before the final goal: the peak to point
        at in the live headline. None on a single-A build or once only the final remains.
    Pure (no DB, no globals). Single-A collapses to one entry ≡ the race axis (the caller suppresses it)."""
    def by_date(plan):
        return {c["date"]: c for c in (plan.get("chain") or []) if c.get("date")}
    a_chain, c_chain = by_date(anchor), by_date(current)

    def trend(g):
        return ("unknown" if dup_count or g is None else
                "gaining" if g > 0.5 else "slipping" if g < -0.5 else "steady")

    drift = []
    for d in sorted(set(a_chain) | set(c_chain)):
        cc = c_chain.get(d) or a_chain.get(d) or {}
        fc = (a_chain.get(d) or {}).get("proj_ctl")
        nc = (c_chain.get(d) or {}).get("proj_ctl")
        g = None if (fc is None or nc is None) else round(nc - fc, 1)
        drift.append({"label": cc.get("label"), "date": d, "role": cc.get("role"),
                      "founding": fc, "now": nc, "gap": g, "trend": trend(g),
                      "verdict": cc.get("feasibility"), "passed": _date(d) < today})
    next_peak = None
    for d in sorted(c_chain):
        if today < _date(d) and (race_date is None or _date(d) < race_date):
            next_peak = c_chain[d]
            break
    return drift, next_peak


def _plan_goal_view(p, goal):
    """§CHAIN3 — the feasibility-like dict plan `p` carries for `goal` (a race dict: label/date/
    type): the plan's own objective's feasibility when `goal` IS that objective (unchanged from
    before §CHAIN3 — the headline race, on the plan's own `feasibility`), or, when `goal` is an
    EARLIER leg riding that plan's own chain (a plan headlining race 2 still built race 1's own
    segment), that leg's own per-race numbers off the chain entry (§CHAIN3's `finish_time`/
    `proj_ctl`/`feasibility` on a multi-A build). None when this plan says nothing about that race
    at all — the caller (the outcome series, the §FT4 ledger) skips it, same as a missing verdict
    always has."""
    if not goal:
        return None
    if _same_race(p.get("objective") or {}, goal):
        return p.get("feasibility") or {}
    for c in (p.get("chain") or []):
        if _same_race(c, goal):
            return {"projected_ctl": c.get("proj_ctl"), "verdict": c.get("feasibility"),
                    "finish_time": c.get("finish_time")}
    return None


def _drift_run_races(db, rows, today):
    """SH-89 — the A-races already RUN inside the §6s reckoning window that a saved plan carried,
    newest first, each paired with the headline objective of the LAST plan that carried it (the chain
    it was run in, so its founding road matches the one the card showed while it was ahead)."""
    out = []
    for o in db.execute(
            "SELECT * FROM objectives WHERE status IN ('upcoming','done','lapsed') AND priority='A' "
            "AND date<? AND date>=? ORDER BY date DESC",
            (today.isoformat(), (today - timedelta(weeks=RECKON_WINDOW_WEEKS)).isoformat())).fetchall():
        o = dict(o)
        for r in reversed(rows):
            p = json.loads(r["plan"])
            if _plan_goal_view(p, o) is not None:
                out.append((o, p.get("objective") or {}))
                break
    return out


@app.get("/api/plandrift")
def api_plandrift():
    """The plan's drift from its founding statement (§6b, visible). Three slow-moving, weekly
    series comparing the FIRST saved plan (the original road) with where the plan stands now:
      • distance — cumulative planned km of the initial road vs actuals-to-date + the current
        plan's projection forward (so the gap reads as 'ahead of / behind the athlete's original road');
      • ctl     — the initial plan's projected fitness vs the de-duplicated actual curve continued
        by the current plan's forward projection;
      • outcome — projected race-day CTL as recorded by each plan version over time: is the goal
        getting more or less reachable?
    Actuals/projection seed from the de-duplicated model (like /api/projector), so a duplicate
    upload can't pollute them; the outcome series carries `duplicate_count` for the same caveat."""
    from datetime import timedelta
    db = get_db()
    rows = db.execute("SELECT id, created_at, for_date, plan FROM plans ORDER BY id").fetchall()
    if not rows:
        # the public box removes the Generate button — its copy must not point at it (UX-11)
        return jsonify(ok=False, error="no plan history yet" + ("" if READONLY else
                                                                " — generate a plan first"))
    current = json.loads(rows[-1]["plan"])
    cw = _plan_weeks(current)
    # Anchor = the EARLIEST plan BUILT FOR THE CURRENT GOAL that spans the full runway. Matching the
    # goal (`_same_race`, §GM) — not just runway span — keeps the founding road honest when the runner
    # swaps or drops the objective: a plan built for a different race can't be the road we measure
    # this race against. So a goal change resets the baseline (anchor falls back to `current` →
    # "just sealed, no drift yet") and self-heals as plans for the new goal accrue — but MOVING a
    # race is not a goal change, and matching on the race rather than on its date is what keeps the
    # road (and §FT4's ledger below) intact across a corrected date. (Older versions
    # persisted only the active block's weeks, so they can't anchor a cumulative road; the runway
    # span filters those out.) Race date bounds "full"; fall back to the current plan.
    obj = current.get("objective") or {}
    # §CHAIN3 — `race=<date>` lets the athlete pick which leg of a multi-A chain to look at. Only a
    # date matching an entry of the CURRENT plan's own chain is honoured — anything else is ignored
    # and the headline (the plan's own objective) stands, as before. A match replaces `obj` outright,
    # so the re-anchor branch below (which only fires when there's NO objective at all) never runs
    # for a selected race: picking a leg already tells us the goal.
    # SH-89 — the engine's chain is future-only, so a race run yesterday is no longer a leg. On the
    # private box a just-run A-race inside the reckoning window is still offered: a `race=` naming it
    # wins; otherwise the card opens on it while its recovery lasts, unless the athlete picked a race
    # of the current chain on or after that race's day (`picked`, the day the pick was made).
    today = datetime.now().date()
    obj = current.get("objective") or {}
    sel_race = request.args.get("race")
    _sel = (next((c for c in (current.get("chain") or []) if c.get("date") == sel_race), None)
            if sel_race else None)
    run_races = [] if READONLY else _drift_run_races(db, rows, today)
    run_pick = next((rr for rr in run_races if rr[0]["date"] == sel_race), None) if sel_race else None
    run_rec = next((rr for rr in run_races if today < _date(rr[0]["date"])
                    + timedelta(weeks=_recovery_weeks(rr[0].get("type")))), None)
    picked = request.args.get("picked") or ""
    kept = bool(run_rec and picked >= run_rec[0]["date"]
                and (_sel or (sel_race and sel_race == obj.get("date"))))
    run_view = run_pick or (run_rec if (run_rec and not kept) else None)
    if run_view:
        obj = dict(run_view[0])
    elif _sel:
        obj = {"label": _sel.get("label"), "date": _sel.get("date"), "type": _sel.get("type")}
    # §6s — the engine drops a race the day after it passes (select_chain is future-only), so a just-run
    # race no longer rides the current plan. To keep RECKONING it, re-anchor the whole scorecard to the
    # most-recent A-race that has passed within the reckoning window — its founding plans (built while
    # it was ahead) hold the projection we settle against. This path covers only a plan with no
    # objective at all; a just-run race while a later goal is ahead is the SH-89 path above, and a
    # race the engine still carries is handled on its own path.
    if not obj.get("date"):
        past_a = db.execute(
            "SELECT * FROM objectives WHERE status IN ('upcoming','done','lapsed') "   # §RL: resolution (incl. an
            # unrun race lapsing after the grace window) must not kill the reckoning inside its window
            "AND priority='A' AND date<=? AND date>=? "
            "ORDER BY date DESC LIMIT 1",
            (today.isoformat(), (today - timedelta(weeks=RECKON_WINDOW_WEEKS)).isoformat())).fetchone()
        if past_a and any(_same_race(json.loads(r["plan"]).get("objective") or {}, dict(past_a))
                          for r in rows):                 # only if a founding plan for it exists to anchor
            obj = dict(past_a)
    race_date = _date(obj["date"]) if obj.get("date") else None
    goal = obj if obj.get("date") else None          # tie the founding road to THIS race (None = no race)
    # SH-85 (the ruling of 2026-10-19) — a picked EARLIER leg's road starts where its chain did:
    # only plans that also headline the current plan's own (final) race count. Without this a leg
    # anchored on the first plan that ever mentioned it (June, an engine since rebuilt), a road the
    # chain never ran on. None for the headline itself, a single-A build, a race-less plan and the
    # §6s reckoning (whose `current` carries no objective).
    head_goal = (run_view[1] if run_view else current.get("objective")) or {}
    head_goal = head_goal if (goal and head_goal.get("date") and not _same_race(head_goal, goal)) else None

    def _this_goal(p):                               # §GM — the race, not the calendar cell it sits on
        if goal:
            if head_goal and not _same_race(p.get("objective") or {}, head_goal):
                return False                         # SH-85 — a leg's road starts with its chain
            # §CHAIN3 — a plan is this race's road when the race is its OWN objective (as before) OR
            # sits somewhere in its chain (a plan headlining race 2 still carries race 1's own leg).
            return _plan_goal_view(p, goal) is not None
        po = p.get("objective") or {}
        return not po.get("date")   # race-less: the race-less plans

    anchor_row, anchor = rows[-1], current
    for r in rows:
        p = json.loads(r["plan"])
        if not _this_goal(p):
            continue                                 # a plan for a different/no goal isn't this road
        w = _plan_weeks(p)
        if w and (race_date is None or _date(w[-1]["start"]) >= race_date - timedelta(days=21)):
            anchor_row, anchor = r, p
            break
    aw = _plan_weeks(anchor)
    if not aw:
        return jsonify(ok=False, error="no saved plan spans the runway to anchor against")
    today_mon = _monday(today)
    anchor_mon = _monday(_date(aw[0]["start"]))

    # — distance: initial road (cumulative planned km) —
    cum = 0.0
    init_dist = []
    for w in aw:
        cum += w.get("km") or 0.0
        init_dist.append({"date": w["start"], "cum": round(cum, 1)})

    # — distance: actuals-to-date, then the current plan's projection forward (running total) —
    actual_km = _actual_weekly_km()
    cum = 0.0
    cur_dist = []
    m = anchor_mon
    while m <= today_mon:
        cum += actual_km.get(m, 0.0)
        cur_dist.append({"date": m.isoformat(), "cum": round(cum, 1), "kind": "actual"})
        m += timedelta(days=7)
    for w in cw:
        if _date(w["start"]) > today_mon:
            cum += w.get("km") or 0.0
            cur_dist.append({"date": w["start"], "cum": round(cum, 1), "kind": "proj"})

    # — ctl: initial projection vs de-dup actual continued by the current plan's projection —
    ad = _plan_daily_trimps(anchor)
    ash = anchor.get("shape") or {}
    init_ctl = _weekly_ctl(
        roll(ad, _date(aw[0]["start"]), max(_date(d) for d in ad),
             ctl0=ash.get("ctl") or 0.0, atl0=ash.get("atl") or 0.0)
    ) if ad else []
    actual_ctl = _weekly_ctl(reconstruct_history(db), since=anchor_mon, upto=today)
    modeled, _snap = current_model(db)
    fwd = _plan_daily_trimps(current, since=(today_mon + timedelta(days=7)).isoformat())
    cur_ctl = []
    if modeled and fwd:
        cur_ctl = _weekly_ctl(project_forward(fwd, modeled["ctl"], modeled["atl"],
                                              (today_mon + timedelta(days=7)).isoformat()))
        if actual_ctl:                                  # stitch to today's actual so the lines meet
            cur_ctl = [actual_ctl[-1]] + cur_ctl

    # — effort: per-week training LOAD (TRIMP), the intensity dimension distance can't show. Initial
    #   plan's weekly load vs the de-dup actual load continued by the current plan's prescription —
    init_eff = [{"date": w["start"], "trimp": round(w.get("trimp_total") or 0.0, 1)} for w in aw]
    act_load = _actual_weekly_trimp(db)
    actual_eff, m = [], anchor_mon
    while m <= today_mon:                                 # include zero weeks (a missed week IS effort drift)
        actual_eff.append({"date": m.isoformat(), "trimp": round(act_load.get(m, 0.0), 1)})
        m += timedelta(days=7)
    cur_eff = [{"date": w["start"], "trimp": round(w.get("trimp_total") or 0.0, 1)}
               for w in cw if _date(w["start"]) > today_mon]
    if actual_eff:                                       # stitch so the prescription line meets actuals
        cur_eff = [actual_eff[-1]] + cur_eff

    # — outcome: projected race-day CTL recorded by each version, one per ISO week (last wins).
    #   §CHAIN3 — read through `_plan_goal_view` so a picked leg of the chain reads that leg's OWN
    #   projected_ctl, not the plan's headline one; a plan that never mentions this race contributes
    #   nothing (same shape as before for a single-A build, whose only leg IS the headline) —
    #   SH-85 — `_this_goal` keeps the series to the same road the founding plan anchors on. —
    byweek = {}
    for r in rows:
        p = json.loads(r["plan"])
        if not _this_goal(p):
            continue
        gv = _plan_goal_view(p, goal)
        pc = (gv or {}).get("projected_ctl")
        if pc is None:
            continue
        fd = _date(r["for_date"])
        byweek[_monday(fd)] = {"date": _monday(fd).isoformat(), "ctl": pc,
                               "verdict": (gv or {}).get("verdict")}
    outcome = [byweek[k] for k in sorted(byweek)]

    # — §FT4 ledger: predicted finish over time, one point per regen DAY (last wins) — the product
    #   watching itself. Same-goal filter as the founding road (a different race's time isn't this
    #   series). Pre-§FT3 rows carry no band (lo/hi None) — the P50 line still plots; the day the
    #   band shipped, the envelope appears. Seeded day one by the whole banked plans history.
    #   §CHAIN3 — `_plan_goal_view` reads the FINISH TIME for the picked race, headline or leg. —
    fin_byday = {}
    for r in rows:
        p = json.loads(r["plan"])
        if not _this_goal(p):
            continue
        ft = (_plan_goal_view(p, goal) or {}).get("finish_time") or {}
        if not ft.get("seconds"):
            continue
        band = ft.get("band") or {}
        fin_byday[r["for_date"]] = {"date": r["for_date"], "p50": ft["seconds"],
                                    "hms": ft.get("hms"),
                                    "lo": band.get("lo_seconds"), "hi": band.get("hi_seconds"),
                                    "at_ctl": ft.get("at_ctl"), "at_evo2": ft.get("at_evo2")}
    finish_drift = [fin_byday[k] for k in sorted(fin_byday)]

    # — scorecard: synthesize the four series into one 'who's winning' verdict (§6b, settle the
    #   score). Deterministic numbers + templated language — the engine owns the score, no LLM
    #   drifting it. Three axes measured AT TODAY, all against the SAME founding road (the anchor):
    #   volume (cumulative km), fitness (CTL), and the race-day projection (anchor vs current plan).
    #   `open` is false on a just-sealed baseline (no drift yet); the race clause is suppressed when
    #   a duplicate upload is inflating the snapshot the current plan seeds from (§6i caveat). —
    dup_count = len(find_duplicates(db))
    is_current = anchor_row["id"] == rows[-1]["id"]
    # §SYM-A — the drift view compares THIS plan with reality; the forecast bias says how well the
    # projection driving it has scored historically, which is the same question one level up. Read
    # straight off `track_record` (not through the §TR panel, which also derives a prescription
    # ratio per row against the plans table) — this needs the four columns and nothing else.
    try:
        ctl_bias = _tr_ctl_bias([dict(r) for r in db.execute(
            "SELECT lead_days, predicted, actual, err FROM track_record WHERE kind='ctl_week'").fetchall()])
    except sqlite3.OperationalError:
        ctl_bias = _tr_ctl_bias([])      # the public box reads a copy; an empty record is honest

    def _at_today(series, key):
        v = None                                          # last weekly value with date <= today
        for p in series:
            if _date(p["date"]) <= today_mon:
                v = p[key]
            else:
                break
        return v

    def _gap(now, found):
        return None if now is None or found is None else round(now - found, 1)

    def _state(gap, band):
        if gap is None:
            return "unknown"
        return "ahead" if gap > band else "behind" if gap < -band else "level"

    cur_actual = [p for p in cur_dist if p.get("kind") == "actual"]
    vol_found, vol_now = _at_today(init_dist, "cum"), (cur_actual[-1]["cum"] if cur_actual else None)
    fit_found, fit_now = _at_today(init_ctl, "ctl"), (actual_ctl[-1]["ctl"] if actual_ctl else None)
    # SH-85 — the race axis reads the SELECTED race's own numbers through `_plan_goal_view`
    # (§CHAIN3), as the outcome series does: a plan's own `feasibility` is its headline (last)
    # race, so a picked earlier leg printed its name over the final race's projection.
    # Race-less (no goal): the plan's own, as before.
    race_view_found = (_plan_goal_view(anchor, goal) if goal else anchor.get("feasibility")) or {}
    race_view_now = (_plan_goal_view(current, goal) if goal else current.get("feasibility")) or {}
    race_found = race_view_found.get("projected_ctl")    # same founding road
    race_now = race_view_now.get("projected_ctl")

    # CTL has a t0 seam the cumulative-km road doesn't: the plan's curve seeds from Runalyze's
    # snapshot (`shape.ctl`) while the actual curve is locally reconstructed — they start a few
    # points apart by construction, not by drift. Measure fitness as DIVERGENCE SINCE the shared
    # baseline (subtract that t0 offset), so a just-sealed baseline reads ~level, not fake-behind.
    fit_seam = (actual_ctl[0]["ctl"] - init_ctl[0]["ctl"]) if (actual_ctl and init_ctl) else 0.0
    vol_gap, race_gap = _gap(vol_now, vol_found), _gap(race_now, race_found)
    fit_gap = None if (fit_now is None or fit_found is None) else round((fit_now - fit_found) - fit_seam, 1)
    vol_state, fit_state = _state(vol_gap, 5.0), _state(fit_gap, 2.0)      # ±5 km, ±2 CTL: decisive
    race_trend = ("unknown" if dup_count or race_gap is None else
                  "gaining" if race_gap > 0.5 else "slipping" if race_gap < -0.5 else "steady")

    # §6q/#3 — multi-peak awareness: per-race founding-vs-now projection drift across the whole A-race
    # chain, plus the next peak still ahead (for the live headline). Single-A → one entry (suppressed).
    chain_drift, next_peak = _chain_drift(anchor, current, today, race_date, dup_count)

    settled = race_date is not None and today >= race_date

    # §6s — post-race reckoning: once the race date passes, stop PROJECTING and settle against what
    # ACTUALLY happened — the fitness the athlete arrived with vs what the founding road promised, and the
    # finish vs the goal. The honest endgame §6j left open (its race axis was projection-vs-projection).
    # The finish time + goal are the runner's personal result — a category beyond §6j's public-safe
    # "shape + plan only" posture — so the reckoning is PRIVATE-only (withheld on the read-only mirror).
    reckoning = None
    if settled and not READONLY:
        arrived = None                                    # actual CTL on race day, from the full reconstruction
        for p in reconstruct_history(db):                 # (not the anchor-windowed series — the race may pre-date it)
            if _date(p["date"]) <= race_date:
                arrived = round(p["ctl"], 1)
            else:
                break
        # same t0 seam as the fitness axis: projected_ctl is on the plan/snapshot scale, the arrived
        # CTL is locally reconstructed — subtract the constant offset so the gap is real divergence.
        fit_reck_gap = (None if (arrived is None or race_found is None)
                        else round((arrived - race_found) - fit_seam, 1))
        act, race_status = _race_day_activity(db, obj.get("date"), obj.get("type"))
        goal_s = _parse_goal_seconds(obj.get("target"), obj.get("type"))
        actual_s = _race_seconds(act) if (act and race_status == "finished") else None
        reckoning = {
            "fitness": {"projected": race_found, "arrived": arrived, "gap": fit_reck_gap,
                        "state": _state(fit_reck_gap, 2.0)},
            "result": {"goal": obj.get("target"), "goal_seconds": goal_s, "status": race_status,
                       "actual_seconds": actual_s, "actual": _fmt_hms(actual_s), "found": bool(act),
                       "dnf_km": (round(act["distance"], 1) if race_status == "dnf" else None),
                       "beat": (None if (goal_s is None or actual_s is None) else actual_s <= goal_s)},
            # §FT4 — the engine's own bet, settled: the final pre-race prediction vs the clock
            # (same scorer resolve_passed_races persists into the outcome record).
            "prediction": _ft_prediction_score(db, obj.get("date"), obj.get("type"), actual_s,
                                               obj.get("label")),
        }

    PHRASE = {                                            # completes "The rebuild is ___." — the two
        ("ahead", "ahead"):  "ahead of the founding road on both fitness and volume",   # thesis halves
        ("ahead", "behind"): "outrunning the founding road on fitness, trailing on volume",
        ("ahead", "level"):  "ahead on fitness, holding the planned volume",
        ("behind", "ahead"): "carrying the volume but behind on fitness",
        ("behind", "behind"):"behind the founding road on both fitness and volume",
        ("behind", "level"): "holding the planned volume but behind on fitness",
        ("level", "ahead"):  "tracking the founding road on fitness, running ahead on volume",
        ("level", "behind"): "tracking the founding road on fitness, behind on volume",
        ("level", "level"):  "tracking the founding road on both fitness and volume",
    }
    if reckoning:                                         # §6s — the race is run; reckon, don't project
        race_name = obj.get("label") or "The race"
        fr, rr = reckoning["fitness"], reckoning["result"]
        fg = fr["gap"]
        # arrived is the REAL reconstructed CTL; the gap is the §6j seam-corrected divergence from the
        # plan's projection, so we phrase the shortfall rather than print an inconsistent "X vs Y" pair.
        if fg is None:
            fit_clause = "your race-day fitness can't be reconstructed"
        elif abs(fg) <= 2.0:
            fit_clause = f"you arrived right on the plan's target (CTL {fr['arrived']:.0f})"
        else:
            fit_clause = (f"you arrived at CTL {fr['arrived']:.0f}, "
                          f"{abs(fg):g} {'short of' if fg < 0 else 'above'} the plan's target")
        if rr["status"] == "dnf":
            res_clause = f"you stopped at {rr['dnf_km']:g} km (DNF)"
        elif not rr["found"]:
            res_clause = "the race result isn't synced yet"
        elif rr["goal_seconds"] is None:
            res_clause = f"you finished in {rr['actual']}"
        else:
            delta = rr["actual_seconds"] - rr["goal_seconds"]
            res_clause = (f"goal {rr['goal']}, you ran {rr['actual']} "
                          f"({'beat it by ' + _fmt_hms(-delta) if rr['beat'] else 'missed by ' + _fmt_hms(delta)})")
        headline = f"{race_name} is run. On fitness, {fit_clause}; on the clock, {res_clause}."
        pred = reckoning.get("prediction")
        if pred and pred.get("in_band") is not None:      # §FT4 — the product's own bet, settled
            headline += (f" The engine's final call was {pred['lo_hms']}–{pred['hi_hms']} — the clock "
                         f"{'landed inside' if pred['in_band'] else 'fell outside'} the band "
                         f"(median off by {abs(pred['err_pct']):g}%).")
    elif settled:                                        # race passed, reckoning withheld (public view)
        headline = f"{obj.get('label') or 'The race'} is complete."
    elif is_current:
        # The "settle the score" wager voice is a private in-joke (my bet); the public site gets
        # neutral copy. READONLY = the public read-only container.
        headline = ("Baseline just sealed — the score isn't open yet; week one is the only live signal."
                    if not READONLY else
                    "Baseline just sealed — too early to call; week one is the only live signal.")
    elif fit_state == "unknown" or vol_state == "unknown":
        headline = ("Not enough reconstructed history yet to call the score." if not READONLY else
                    "Not enough reconstructed history yet to call it.")
    else:
        race_name = obj.get("label") or "Race-day"
        tail = "" if race_trend in ("unknown", "steady") else f" {race_name} projection {race_trend}."
        # §6q/#3 — point at the next peak first when the build chains an earlier A-race still ahead.
        peak_tail = ""
        if next_peak:
            wa = max(0, (_date(next_peak["date"]) - today).days // 7)
            peak_tail = f" Next peak: {next_peak.get('label') or 'an earlier A-race'} in {wa} week{'' if wa == 1 else 's'}."
        # settled is handled by the §6s reckoning/complete branches above, so this is the open score:
        verdict = "Score open." if not READONLY else "Too early to call."
        headline = f"The rebuild is {PHRASE[(fit_state, vol_state)]}.{tail}{peak_tail} " + verdict

    race_weeks = (weeks_until(obj["date"], today) if obj.get("date") else obj.get("weeks_away"))
    scorecard = {
        "open": not is_current,
        "settled": settled,
        "weeks_to_go": race_weeks,
        "volume":  {"founding": vol_found, "now": vol_now, "gap": vol_gap, "state": vol_state},
        "fitness": {"founding": fit_found, "now": fit_now, "gap": fit_gap, "state": fit_state},
        "race":    {"founding": race_found, "now": race_now, "gap": race_gap, "trend": race_trend,
                    "caveat": bool(dup_count), "verdict": race_view_now.get("verdict")},
        "chain":   chain_drift if len(chain_drift) > 1 else None,   # §6q/#3 — per-peak drift (multi-A only)
        "reckoning": reckoning,     # §6s — present only once the race is run (settled)
        "headline": headline,
    }

    # §PRO10 — counterfactual regime overlay (lazy, ?compare=1): the road the OTHER regime would give
    # from today. generate_plan is PURE (no persist) so this never touches plan history. Forward-only
    # series in the SAME shape as the `current` projection, sharing today's actual frontier + t0 fitness.
    counterfactual = None
    if request.args.get("compare") and modeled:
        regime_now = (current.get("regime") or {}).get("mode") or "caution"
        other = "assertive" if regime_now == "caution" else "caution"
        cf_plan = generate_plan(db, force_regime=other)
        cfw = _plan_weeks(cf_plan)
        cf_cum = cur_actual[-1]["cum"] if cur_actual else 0.0     # continue the running total
        cf_dist = []
        for w in cfw:
            if _date(w["start"]) > today_mon:
                cf_cum += w.get("km") or 0.0
                cf_dist.append({"date": w["start"], "cum": round(cf_cum, 1)})
        cf_fwd = _plan_daily_trimps(cf_plan, since=(today_mon + timedelta(days=7)).isoformat())
        cf_ctl = _weekly_ctl(project_forward(cf_fwd, modeled["ctl"], modeled["atl"],
                                             (today_mon + timedelta(days=7)).isoformat())) if cf_fwd else []
        if actual_ctl and cf_ctl:
            cf_ctl = [actual_ctl[-1]] + cf_ctl                    # stitch so the lines meet at today
        cf_eff = [{"date": w["start"], "trimp": round(w.get("trimp_total") or 0.0, 1)}
                  for w in cfw if _date(w["start"]) > today_mon]
        if actual_eff and cf_eff:
            cf_eff = [actual_eff[-1]] + cf_eff
        cf_ft = (cf_plan.get("feasibility") or {}).get("finish_time") or {}
        counterfactual = {
            # envelope: only the assertive counterfactual is an UPPER envelope ("what earning it
            # unlocks"); from an assertive plan the caution road is a FLOOR, not an envelope.
            "regime": other, "vs": regime_now, "envelope": other == "assertive",
            "reason": (current.get("regime") or {}).get("reason"),   # §PV withholds it publicly
            "distance": cf_dist, "ctl": cf_ctl, "effort": cf_eff,
            "outcome": {"peak_ctl": cf_ft.get("at_ctl"), "finish": cf_ft.get("hms"),
                        "curve": cf_ft.get("curve"),
                        "now_peak_ctl": (current.get("feasibility") or {}).get("finish_time", {}).get("at_ctl"),
                        "now_finish": (current.get("feasibility") or {}).get("finish_time", {}).get("hms")},
        }

    # §CHAIN3 — `race` describes whichever race is SELECTED (the headline objective, or a chain leg
    # named by `?race=`); `obj` no longer carries `weeks_away` once overridden by a leg, so recompute
    # it off today rather than trust a field a selected leg dict never had. `races` lists every leg
    # of the CURRENT plan's own chain, for the UI's selector — empty on a single-A build (nothing to
    # pick between).
    # SH-89 — run races (oldest first) sit ahead of the chain legs in the switch.
    _chain_now = current.get("chain") or []
    # A plan saved before the nightly rebuild can still carry yesterday's race as a leg: list it once.
    _run_dates = {o.get("date") for o, _h in run_races}
    _race_list = ([{"label": o.get("label"), "date": o.get("date")} for o, _h in reversed(run_races)]
                  + [{"label": c.get("label"), "date": c.get("date")} for c in _chain_now
                     if c.get("date") not in _run_dates])
    out = dict(
        ok=True,
        today=today.isoformat(),
        anchor={"for_date": anchor_row["for_date"], "created_at": anchor_row["created_at"],
                "versions": len(rows), "is_current": is_current},
        race={"label": obj.get("label"), "date": obj.get("date"),
              "weeks_away": race_weeks},
        races=(_race_list if len(_race_list) > 1 else []),
        distance={"initial": init_dist, "current": cur_dist},
        ctl={"initial": init_ctl, "actual": actual_ctl, "current": cur_ctl},
        effort={"initial": init_eff, "actual": actual_eff, "current": cur_eff},
        outcome=outcome,
        finish_drift=finish_drift,       # §FT4 — the prediction ledger series (P50 + band envelope)
        ctl_forecast_bias=ctl_bias,      # §SYM-A — how the CTL forecast has scored, read back here
        scorecard=scorecard,
        counterfactual=counterfactual,
        duplicate_count=dup_count,
    )
    return jsonify(public_view("drift", out) if READONLY else out)


@app.get("/api/track-record")
def api_track_record():
    """§TR (DIR-2) — the model's own scorecard: weekly fitness forecasts and race bands scored
    against what happened, from rows written when each prediction settled and never rewritten.
    Served on BOTH boxes; the public one goes through the §PV allowlist, which publishes the
    calibration and withholds the race RESULT (see `_PV_TRACK`)."""
    out = track_record(get_db())
    return jsonify(public_view("track_record", out) if READONLY else out)


@app.get("/api/objectives")
def api_objectives():
    db = get_db()
    seed_objectives(db)
    resolve_passed_races(db)   # §RL — idempotent; keeps the list honest even between nightly re-plans
    rows = [dict(r) for r in db.execute("SELECT * FROM objectives ORDER BY date").fetchall()]
    if not READONLY:           # SH-64 — the athlete's own chosen zone, the default for a race with none
        tzval, tzsrc = _resolve_setting(db, SETTINGS_BY_KEY["tz"])
        default_tz = _process_tz_for(tzval, tzsrc)
        for o in rows:
            o["default_tz"] = default_tz
    if READONLY:               # §PV/§RL/H7 — race RESULTS are personal, redacted at the DATA layer
        rows = public_view("objectives", rows)   # (the UI hiding the strip is cosmetic). `SELECT *`
                                                 # feeds this, so the allowlist is also what keeps a
                                                 # NEW objectives column off the public box.
    return jsonify(rows)


@app.post("/api/objectives")
def api_objectives_add():
    """Add an objective → re-periodize the road ahead and return the change (§6b)."""
    d = body()
    if not d.get("date"):
        return jsonify(ok=False, error="need a date"), 400
    try:                                   # the engine reads this with _date() — reject junk HERE, not
        _date(str(d["date"]))              # after it is in the table (0.26.3; det/api-validation)
    except (ValueError, TypeError):
        return jsonify(ok=False, error="date must be YYYY-MM-DD"), 400
    if d.get("priority", "A") not in ("A", "B", "C"):
        return jsonify(ok=False, error="priority must be A, B or C"), 400
    try:                                   # §GUN — same guard as the date: reject junk HERE, not after
        start_time = _start_time(d.get("start_time"))   # it is in the table (absent/"" → NULL)
    except ValueError:
        return jsonify(ok=False, error="start_time must be HH:MM (24-hour)"), 400
    try:                                   # SH-64 — the same guard for the gun time's zone
        start_tz = _start_tz(d.get("start_tz"))
    except ValueError:
        return jsonify(ok=False, error="start_tz must be an IANA time zone such as Europe/Madrid"), 400
    label = d.get("label", "Race")
    db = get_db()
    # §OBJ2 — an unthrottled Add button once queued 12 identical clicks before the first re-plan
    # returned; reject the exact repeat here rather than let it ride a second full regeneration.
    if db.execute(
        "SELECT 1 FROM objectives WHERE status='upcoming' AND date=? AND type=? AND lower(label)=lower(?)",
        (str(d["date"]), d.get("type", "custom"), label),
    ).fetchone():
        return jsonify(ok=False, error=f"already on the calendar: {label} on {d['date']}"), 409
    return replan(db, lambda: db.execute(
        "INSERT INTO objectives (type,label,date,target,priority,status,created_at,start_time,start_tz) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (d.get("type", "custom"), label, str(d["date"]),
         d.get("target", "finish"), d.get("priority", "A"), "upcoming", _now_iso(), start_time, start_tz),
    ))


@app.post("/api/objectives/parse")
def api_objectives_parse():
    """§6c — parse a natural-language goal into structured fields for the user to review.
    Advisory only: returns the proposal; the user confirms via the normal add path."""
    d = body()
    text = (d.get("text") or "").strip()
    if not text:
        return jsonify(ok=False, error="say what the goal is"), 400
    if not ai_enabled(get_db(), "parsing"):            # §S5
        return _ai_off("parsing")
    out = parse_objective_nl(text)
    return jsonify(out), (200 if out.get("ok") else 502)


@app.post("/api/objectives/adjudicate")
def api_objectives_adjudicate():
    """§6c — advise which competing A-race should be the peak (advisory; not applied)."""
    if not ai_enabled(get_db(), "parsing"):            # §S5
        return _ai_off("parsing")
    out = adjudicate_objectives(get_db())
    return jsonify(out), (200 if out.get("ok") or out.get("error") == "no A-race conflict to adjudicate" else 502)


@app.post("/api/objectives/<int:oid>/priority")
def api_objectives_priority(oid):
    """Apply a priority (A/B/C) to an objective and re-periodize — the deterministic follow-through
    to the LLM's adjudication advice."""
    d = body()
    if d.get("priority") not in ("A", "B", "C"):
        return jsonify(ok=False, error="priority must be A, B or C"), 400
    db = get_db()
    return replan(db, lambda: db.execute(
        "UPDATE objectives SET priority=? WHERE id=?", (d["priority"], oid)))


@app.post("/api/objectives/<int:oid>/date")
def api_objectives_date(oid):
    """§GM — MOVE a race to a new day and re-periodize. Until this existed there was no edit path, so
    correcting a date meant add-then-remove — and that is not an edit. It retires the objective every
    banked plan was built against and stands a NEW row in its place: the founding road survives
    (`_same_race` matches the race, not the calendar cell it sits on) but the objective's own identity
    does not, and its id, its `created_at` and — once run — the outcome and the §FT4 prediction score
    written onto it all belong to the row that was removed. A race that moves is the same race. Moving
    it keeps the row.

    Only an `upcoming` race can move: a resolved one is a matter of record, pinned to the day it was
    actually run, and re-dating it would re-point its result at a day nobody raced."""
    d = body()
    if not d.get("date"):
        return jsonify(ok=False, error="need a date"), 400
    try:                                   # same guard as the add path — reject junk HERE, not after
        _date(str(d["date"]))              # it is in the table and poisoning every regeneration
    except (ValueError, TypeError):
        return jsonify(ok=False, error="date must be YYYY-MM-DD"), 400
    db = get_db()
    o = db.execute("SELECT status FROM objectives WHERE id=?", (oid,)).fetchone()
    if o is None:
        return jsonify(ok=False, error="no such objective"), 404
    if o["status"] != "upcoming":
        why = ("it is no longer on the calendar" if o["status"] == "removed" else
               "its result is pinned to the day it was run")
        return jsonify(ok=False, error=f"a {o['status']} race cannot be moved — {why}"), 409
    return replan(db, lambda: db.execute(
        "UPDATE objectives SET date=? WHERE id=?", (str(d["date"]), oid)))


@app.post("/api/objectives/<int:oid>/time")
def api_objectives_time(oid):
    """§GUN — set or clear a race's gun time (HH:MM local), the moment the objective bar's countdown
    targets. Unlike /date this is DISPLAY-ONLY: the engine periodizes to the DAY, so no re-periodize
    runs — a plain UPDATE and commit, answered ok=True. Empty/null `start_time` clears it (the
    countdown falls back to midnight). The guards mirror /date: only an `upcoming` race takes an
    edit — a resolved one is a matter of record, stamped with the time it actually started."""
    d = body()
    try:                                   # same guard as the add path — reject junk HERE, not in
        start_time = _start_time(d.get("start_time"))   # the table (absent/"" → NULL = clear)
    except ValueError:
        return jsonify(ok=False, error="start_time must be HH:MM (24-hour)"), 400
    set_tz = "start_tz" in d               # SH-64 — absent leaves the zone alone; ""/null clears it
    try:
        start_tz = _start_tz(d.get("start_tz"))
    except ValueError:
        return jsonify(ok=False, error="start_tz must be an IANA time zone such as Europe/Madrid"), 400
    db = get_db()
    o = db.execute("SELECT status, start_tz FROM objectives WHERE id=?", (oid,)).fetchone()
    if o is None:
        return jsonify(ok=False, error="no such objective"), 404
    if o["status"] != "upcoming":
        why = ("it is no longer on the calendar" if o["status"] == "removed" else
               "its start is a matter of record")
        return jsonify(ok=False, error=f"a {o['status']} race takes no start time — {why}"), 409
    if set_tz:
        db.execute("UPDATE objectives SET start_time=?, start_tz=? WHERE id=?", (start_time, start_tz, oid))
    else:
        db.execute("UPDATE objectives SET start_time=? WHERE id=?", (start_time, oid))
        start_tz = o["start_tz"]
    db.commit()
    return jsonify(ok=True, start_time=start_time, start_tz=start_tz)


@app.post("/api/objectives/<int:oid>/raceday")
def api_objectives_raceday(oid):
    """SH-11 — set or clear a race's race-day plan (free text, light markup). DISPLAY-ONLY like /time:
    no re-periodize, a plain UPDATE and commit. Absent/null/blank `text` clears both columns. Only an
    `upcoming` race takes an edit; the text stays readable after the race. Private only: the public
    box refuses every non-GET, and the demo refuses this write in `_demo_guard`."""
    d = body()
    text = d.get("text")
    if text is not None and not isinstance(text, str):
        return jsonify(ok=False, error="text must be a string (or null to clear)"), 400
    if text is not None:
        text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip()
        if len(text) > 20000:
            return jsonify(ok=False, error="the race-day plan is limited to 20000 characters"), 400
    if not text:
        text = None
    db = get_db()
    o = db.execute("SELECT status FROM objectives WHERE id=?", (oid,)).fetchone()
    if o is None:
        return jsonify(ok=False, error="no such objective"), 404
    if o["status"] != "upcoming":
        why = ("it is no longer on the calendar" if o["status"] == "removed" else
               "its plan is a matter of record")
        return jsonify(ok=False, error=f"a {o['status']} race takes no plan edit — {why}"), 409
    stamp = _now_iso() if text is not None else None
    db.execute("UPDATE objectives SET raceday=?, raceday_at=? WHERE id=?", (text, stamp, oid))
    db.commit()
    return jsonify(ok=True, raceday=text, raceday_at=stamp)


@app.post("/api/objectives/<int:oid>/remove")
def api_objectives_remove(oid):
    """Explicit removal (§6b) — drop the race and re-anchor the plan to what remains
    (or fall back to a maintenance block), returning the change.

    §OBJ3 — the stamp is what lets the console offer "put back" for 24 h; a race already off the
    calendar answers 409 instead of riding a pointless full re-plan."""
    db = get_db()
    o = db.execute("SELECT status FROM objectives WHERE id=?", (oid,)).fetchone()
    if o is None:
        return jsonify(ok=False, error="no such objective"), 404
    if o["status"] != "upcoming":
        why = ("it is already off the calendar" if o["status"] == "removed" else
               "its result is pinned to the day it was run")
        return jsonify(ok=False, error=f"a {o['status']} race cannot be removed — {why}"), 409
    return replan(db, lambda: db.execute(
        "UPDATE objectives SET status='removed', removed_at=? WHERE id=?", (_now_iso(), oid)))


@app.post("/api/objectives/<int:oid>/restore")
def api_objectives_restore(oid):
    """§OBJ3 — the undo of remove. Puts the SAME row back on the calendar (its id, created_at,
    founding road and prediction ledger stay attached — adding it again would stand a new race in
    its place, the §GM argument) and re-anchors the plan around it."""
    db = get_db()
    o = db.execute("SELECT status, date, type, label FROM objectives WHERE id=?", (oid,)).fetchone()
    if o is None:
        return jsonify(ok=False, error="no such objective"), 404
    if o["status"] != "removed":
        why = ("it is already on the calendar" if o["status"] == "upcoming" else
               "its result is pinned to the day it was run")
        return jsonify(ok=False, error=f"a {o['status']} race cannot be put back — {why}"), 409
    if o["date"] < datetime.now().date().isoformat():
        return jsonify(ok=False, error="its day has passed — add the next edition as a new race"), 409
    # §OBJ2 duplicate rule — putting this row back must not collide with a race added in the meantime.
    if db.execute(
        "SELECT 1 FROM objectives WHERE status='upcoming' AND date=? AND type=? AND lower(label)=lower(?)",
        (o["date"], o["type"], o["label"])
    ).fetchone():
        return jsonify(ok=False, error=f"already on the calendar: {o['label']} on {o['date']}"), 409
    return replan(db, lambda: db.execute(
        "UPDATE objectives SET status='upcoming', removed_at=NULL WHERE id=?", (oid,)))


@app.get("/api/availability")
def api_availability():
    """§AV — the user's away-day windows still in play (this week's Monday onward, so a window
    covering days already lived stays listed until its week closes). PRIVATE-ONLY: the whole
    /api/availability surface is blocked on the public box (_private_only_path) — away dates are
    an empty-house broadcast."""
    from datetime import timedelta
    db = get_db()
    monday = datetime.now().date()
    monday -= timedelta(days=monday.weekday())
    # SH-49 — plus the windows ✕ cleared in the last 24 h whose days are still ahead, so the console
    # can offer put back (active=0 + removed_at tells them apart). Active first, then newest-cleared.
    today = datetime.now().date().isoformat()
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")   # removed_at is _now_iso(): UTC
    rows = [dict(r) for r in db.execute(
        "SELECT id, date_from, date_to, note, created_at, active, removed_at FROM availability "
        "WHERE (active=1 AND date_to >= ?) "
        "OR (active=0 AND removed_at IS NOT NULL AND removed_at >= ? AND date_to >= ?) "
        "ORDER BY active DESC, CASE WHEN active=1 THEN date_from END, removed_at DESC",
        (monday.isoformat(), since, today)).fetchall()]
    return jsonify(rows)


@app.post("/api/availability")
def api_availability_add():
    """§AV — declare away days; the plan re-lays around them immediately (constraints-not-edits:
    the layout derives from the declared reality, spacing stays engine-owned)."""
    d = body()
    f = (d.get("date_from") or "").strip()
    t = (d.get("date_to") or f).strip()
    try:
        df, dto = _date(f), _date(t)
    except (ValueError, TypeError):
        return jsonify(ok=False, error="need date_from (and optional date_to) as YYYY-MM-DD"), 400
    if dto < df:
        return jsonify(ok=False, error="date_to is before date_from"), 400
    if (dto - df).days + 1 > AV_HORIZON_DAYS:
        return jsonify(ok=False, error=f"range longer than {AV_HORIZON_DAYS} days"), 400
    db = get_db()
    return replan(db, lambda: db.execute(
        "INSERT INTO availability (created_at, date_from, date_to, note, active) VALUES (?,?,?,?,1)",
        (_now_iso(), df.isoformat(), dto.isoformat(), (d.get("note") or "").strip() or None)))


@app.post("/api/availability/<int:avid>/remove")
def api_availability_remove(avid):
    """§AV — clear an away window; the plan re-lays immediately.

    SH-49 — the stamp lets the console offer put back for 24 h; a window already cleared answers
    409 instead of riding a pointless full re-plan."""
    db = get_db()
    a = db.execute("SELECT active FROM availability WHERE id=?", (avid,)).fetchone()
    if a is None:
        return jsonify(ok=False, error="no such away window"), 404
    if not a["active"]:
        return jsonify(ok=False, error="already cleared"), 409
    return replan(db, lambda: db.execute(
        "UPDATE availability SET active=0, removed_at=? WHERE id=?", (_now_iso(), avid)))


@app.post("/api/availability/<int:avid>/restore")
def api_availability_restore(avid):
    """SH-49 — the undo of ✕ (§OBJ3's twin). Puts the SAME row back (its id and created_at stay)
    and re-lays the plan around it."""
    db = get_db()
    a = db.execute("SELECT active, date_from, date_to FROM availability WHERE id=?", (avid,)).fetchone()
    if a is None:
        return jsonify(ok=False, error="no such away window"), 404
    if a["active"]:
        return jsonify(ok=False, error="it is already in the plan"), 409
    if a["date_to"] < datetime.now().date().isoformat():
        return jsonify(ok=False, error="its days have passed"), 409
    if db.execute("SELECT 1 FROM availability WHERE active=1 AND date_from=? AND date_to=?",
                  (a["date_from"], a["date_to"])).fetchone():
        return jsonify(ok=False, error=f"already declared: {a['date_from']} → {a['date_to']}"), 409
    return replan(db, lambda: db.execute(
        "UPDATE availability SET active=1, removed_at=NULL WHERE id=?", (avid,)))


@app.post("/api/adjustment/propose")
def api_adjustment_propose():
    """§6c — read free text and classify it (see propose_adjustment): a reflection comes back
    kind='log' with a reply (the front-end journals it, no plan change); a real signal comes
    back kind='adjust' with an engine-clamped directive to confirm. Advisory; not saved."""
    d = body()
    text = (d.get("text") or "").strip()
    if not text:
        return jsonify(ok=False, error="tell me how it's going"), 400
    if not ai_enabled(get_db(), "judgment"):          # §S5 — the note stays on this box
        return _ai_off("judgment")
    out = propose_adjustment(text, easy_pace=latest_easy_pace(get_db()))
    return jsonify(out), (200 if out.get("ok") else 502)


@app.post("/api/adjustment/apply")
def api_adjustment_apply():
    """Confirm a proposal: re-clamp server-side, save as the active adjustment, regenerate.
    Guards against a no-op (multiplier ≥ 1, no easy-only, no medical) ever being stored as an
    'active adjustment' — a reflection isn't a load change; it belongs in the session log."""
    d = body()
    directive = d.get("directive") or {}
    note = (d.get("note") or "").strip()
    if not directive:
        return jsonify(ok=False, error="nothing to apply"), 400
    today = datetime.now().date().isoformat()
    directive, clamp = clamp_adjustment(directive, today)   # never trust the client's numbers
    if is_noop_adjustment(directive):
        return jsonify(ok=False, kind="log", error="nothing to adjust — that's a reflection, "
                       "log it against today's run instead"), 400
    directive["clamp"] = clamp
    db = get_db()

    def mutate():
        _save_adjustment(db, note, directive)  # §H3 dominant medical track (routine spares a hold)
    return replan(db, mutate)


@app.post("/api/adjustment/clear")
def api_adjustment_clear():
    """Drop the active adjustment and re-plan back to the unadjusted road."""
    db = get_db()
    cd = datetime.now().date().isoformat()   # §PRO3 — record when the hold stopped being in force
    return replan(db, lambda: db.execute(
        "UPDATE adjustments SET active=0, cleared_at=COALESCE(cleared_at,?) WHERE active=1", (cd,)))


@app.get("/api/log")
def api_log():
    """The training log for the live block — planned sessions with done/actual/reflection.
    Done + actual-vs-planned are training-side (public-safe); the free-text reflections are
    withheld on the public view, like the readiness note."""
    log = block_log(get_db())
    if log and READONLY:
        log = public_view("log", log)   # §PV — the free-text reflections and the §AV away dates the
                                        # log spreads whole are both absent by allowlist (0.27.1's
                                        # leak was precisely a week dict nobody had enumerated)
    return jsonify(log)


@app.post("/api/log/note")
def api_log_note():
    """Journal a reflection against a day (defaults to today). This is where 'how it felt'
    lands — it never touches the plan's forward load (that's /api/adjustment)."""
    d = body()
    note = (d.get("note") or "").strip()
    date = (d.get("date") or datetime.now().strftime("%Y-%m-%d")).strip()
    db = get_db()
    if not note:
        db.execute("DELETE FROM session_log WHERE date=?", (date,))
    else:
        db.execute("INSERT OR REPLACE INTO session_log (date, note, created_at) VALUES (?,?,?)",
                   (date, note, _now_iso()))
    db.commit()
    return jsonify(ok=True, date=date, note=note)


_plan_lock = threading.Lock()   # A3 (0.55.1) — one manual regeneration at a time, like _sync_lock


@app.post("/api/plan/generate")
def api_plan_generate():
    """The Generate button. Serialised, and a regeneration that reproduces the latest saved plan
    writes no row (0.55.1): eight concurrent clicks used to mean eight identical plan versions and a
    "last change" diff pointing at nothing."""
    db = get_db()
    with _plan_lock:
        seed_objectives(db)
        plan = regenerate(db, skip_if_unchanged=True)
    if not plan.get("ok"):
        return jsonify(plan), 400
    # §PRO14 — the UI renders THIS response directly (refreshPlan(p) skips the GET), so it must
    # carry the running engine too or the staleness banner silently can't evaluate. Annotated after
    # save_plan has already serialized the artifact, so the stamp never reaches the stored row.
    return jsonify(_plan_for_view(plan))


@app.post("/api/plan/deload")
def api_plan_deload():
    """§C (0.59.0) — the athlete's word on an offered deload retirement: {week, retire}. Only a week
    the latest plan has JUDGED (the positional down week containing today) can be decided, once —
    the row is write-once, so a second word is refused rather than rewritten. Both answers are
    recorded: a "keep" stops the offer from reappearing every night."""
    d = body()
    ws = str(d.get("week") or "")[:10]
    retire = bool(d.get("retire"))
    try:
        _date(ws)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="week must be a Monday date (YYYY-MM-DD)"), 400
    db = get_db()
    row = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    latest = json.loads(row["plan"]) if row else {}
    week = next((w for k, v in latest.items() if isinstance(v, dict) and isinstance(v.get("weeks"), list)
                 for w in v["weeks"] if w.get("start") == ws and (w.get("deload") or {}).get("judged")), None)
    if week is None:
        return jsonify(ok=False, error="that week is not the judged down week of the latest plan"), 400
    if db.execute("SELECT 1 FROM track_record WHERE kind='deload' AND key=?", (ws,)).fetchone():
        return jsonify(ok=False, error="that week was already decided — the record is write-once"), 409
    now = _now_iso()
    _tr_write(db, "deload", ws, 0, None, None, None, None,
              {"retired": retire, "source": "athlete", "at": now, "read": week.get("deload")}, now)
    db.commit()
    with _plan_lock:
        plan = regenerate(db)
    if not plan.get("ok"):
        return jsonify(plan), 400
    return jsonify(_plan_for_view(plan))


@app.post("/api/plan/explain")
def api_plan_explain():
    """§6c — plain-language explanation of the latest plan + the most recent change (advisory).

    §DEMO — a demo box holds no Claude key, and must not: it would be spending someone else's money
    on strangers, and the key would be sitting on a public host. But "AI features aren't set up — add
    a Claude API key in Settings" is the wrong thing to show a visitor who came to see whether the
    feature exists; it reads as broken rather than as absent.
    So the demo serves a narration BAKED ONCE by the user, on their own box, with their own key
    (`SparingHorse.py demo-bake`), stored in `meta` and therefore surviving every reset.
    ⚠ It is flagged `sample: True` and the UI says so. This is the honesty line and it matters: the
    text a visitor reads is real product output, generated by the real prompt against this same
    synthetic plan — it is simply not generated for THEM, and pretending otherwise would be a lie
    about the one feature that is hardest to verify from outside. If nothing has been baked, say that
    plainly too, rather than inventing an explanation the model never wrote."""
    d = body()
    if DEMO:
        baked = get_meta(get_db(), "demo_explain")
        if baked:
            return jsonify(ok=True, text=baked, cached=True, sample=True, demo=True), 200
        return jsonify(ok=False, demo=True, sample=True,
                       error="The plan explainer is an optional Claude-powered feature. It is not "
                             "wired up on this demo box, because a public host should not be holding "
                             "an API key. Everything else you see — the whole plan, the governors, "
                             "the projections — is computed by the deterministic engine with no AI "
                             "involved at all."), 200
    if not ai_enabled(get_db(), "narration"):          # §S5
        return _ai_off("narration")
    out = explain_plan(get_db(), d.get("diff"), fresh=bool(d.get("fresh")))
    return jsonify(out), (200 if out.get("ok") else 502)


def _seed_now(db, plan, today=None):
    """§56 — the OTHER way a saved plan goes stale: not the engine moving under it (§PRO14), but the
    DAY moving. A plan is seeded from the load state at the end of the day before it was generated
    (§PRO20), so once tomorrow arrives that seed describes a state the athlete has since left. The
    nightly regenerates at 22:30, which is the right time to INGEST the day's runs and the wrong time
    to be the plan the athlete wakes up to — on 2026-07-31 the 22:30 plan correctly read the week as spent and
    laid nothing for the weekend, while the same engine run on Saturday morning brought back Sat easy
    7.4 km + Sun long 9.4 km. Nothing was broken; the plan was simply built for the previous day.

    ⛔ WHAT THIS DELIBERATELY DOES NOT CLAIM. It compares the SEED — the input — and says only that
    the input has moved. It does NOT claim the sessions would change, because knowing that costs a
    full counterfactual `generate_plan` (measured on my DB at 1.6–2.0 s) and this runs on
    every dashboard load, behind a 4-thread server already seen queuing to depth 9. `plan_seed` is
    about 60 ms on the live copy (median of 10, 19 Oct 2026; 54 ms before §SEED6 added the
    reconstruction walk). A cheap true statement beats an expensive one served slowly, and beats a cheap false one
    absolutely — §6e2's hardcoded sentence is the standing lesson here.

    TRIGGERED ON VALUES, NOT PROVENANCE, and that distinction is the whole honesty of it: if the seed
    is drawn from a different DAY but reads the same to the displayed precision, NOTHING has moved and
    firing would be crying wolf — the exact failure §PRO14's docstring warns trains the athlete to
    ignore the marker. So a new day alone does not fire it; a new day whose numbers differ does.

    Returns None — and the banner is then OMITTED, never guessed — when the plan predates §PRO20 (no
    `shape.seed` to compare) or came from the §FT5 cold-start path (no snapshot at all). Same
    discipline as §6e2: a marker that cannot know says nothing rather than asserting a default."""
    saved = (plan.get("shape") or {}).get("seed")
    if not saved:
        return None
    cur = plan_seed(db, today or datetime.now().date())
    if not cur:
        return None
    vo2, ctl, atl, meta = cur
    sh = plan.get("shape") or {}

    def _num(x, nd):
        try:
            return round(float(x), nd)
        except (TypeError, ValueError):
            return None
    now = {"effective_vo2max": _num(vo2, 2), "ctl": _num(ctl, 1), "atl": _num(atl, 1)}
    was = {"effective_vo2max": _num(sh.get("effective_vo2max"), 2),
           "ctl": _num(sh.get("ctl"), 1), "atl": _num(sh.get("atl"), 1)}
    # eVO₂max rides along because it IS part of the seed tuple (§PRO20 keeps it on the newest row) and
    # it moves the pace zones — a changed fitness read is as much a reason to re-read today as a
    # changed load state. Compared at the precision each is shown at, so an invisible last-decimal
    # wobble never fires a banner the athlete cannot see the cause of.
    return {"from": meta.get("from"), "bridged_days": meta.get("bridged_days"),
            "fallback": meta.get("fallback"), "was_from": saved.get("from"),
            "stale_skipped": meta.get("stale_skipped"), "stale_unresolved": meta.get("stale_unresolved"),
            "tainted_skipped": meta.get("tainted_skipped"), "source": meta.get("source"),
            "moved": now != was, **now, "was": was}


def _plan_for_view(plan, db=None):
    """§PRO14 — stamp the SERVED payload with the engine actually running, so the view can compare it
    against the `engine_version` baked into the artifact. Serve-time only: never persisted, so a
    saved plan can never disagree with itself.

    §56 — carries the day-staleness read (`seed_now`) for the same reason and by the same route: it is
    a serve-time comparison against live state, so it must never be baked into the artifact, and it
    must be attached HERE so both the GET and the generate response evaluate it. That second point is
    not theoretical — it is precisely the bug §PRO14's own note records.

    ONE definition, because the first cut had two paths and only annotated one. `/api/plan` got it;
    the `/api/plan/generate` response did not — and the UI renders that response DIRECTLY
    (`refreshPlan(p)` skips the GET). So `engine_running` was undefined for the whole render after a
    regeneration, `planStale` fell to false, and the banner was suppressed UNCONDITIONALLY — it
    looked correct only because a regeneration usually does make the plan current. A staleness
    marker that cannot be wrong is not a marker; that is the exact failure §PRO14 exists to prevent.
    Every path that hands a plan to a client goes through here."""
    if plan:
        plan["engine_running"] = ENGINE_VERSION
        try:
            plan["seed_now"] = _seed_now(db or get_db(), plan)
        except Exception as e:      # a staleness read must never cost the athlete their plan
            print(f"[§56] seed staleness read skipped: {e}")
            plan["seed_now"] = None
    return plan


@app.get("/api/plan")
def api_plan():
    """The latest generated plan (or null if none yet)."""
    db = get_db()
    row = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    plan = json.loads(row["plan"]) if row else None
    _plan_for_view(plan)   # §PRO14 — one definition, shared with /api/plan/generate
    if plan and READONLY:
        plan = plan_public_view(plan)  # §PV — allowlist: the adjustment (free-text/medical), the
                                       # §33f-5 cold-start seeds (AGE + an HRmax prior) and the §AV
                                       # away dates are absent because they are not NAMED, not
                                       # because they were remembered
    return jsonify(plan)


@app.get("/api/readiness")
def api_readiness():
    data = today_readiness(get_db())
    if READONLY:
        # public-safe projection: the traffic-light verdict + today's planned session only.
        # Withhold the check-in inputs, the free-text note, the raw HRV signal, the detailed
        # reasons, and any halt/medical guidance — those stay on the private (Access) side.
        a = data.get("assessment") or {}
        v = a.get("verdict", "green")
        is_rest = (data.get("session") or {}).get("kind") == "rest"
        # A logged run flips the tile to "done" — but never softens a red (parity with the
        # private path; a completed run must not mask a medical stop signal).
        done = bool((data.get("session") or {}).get("done")) and v != "red"
        generic = {"green": ("All clear — today's a planned rest day." if is_rest
                             else "Good to go — today's session is on."),
                   "amber": "Easy day — holding back a little.",
                   "red":   "Rest day — not training today."}
        action = "Today's session is done." if done else generic.get(v, generic["green"])
        assess = {"verdict": v, "action": action, "public": True}
        if done:
            assess["done"] = True
        # §PV — the WORDS are a projection too (generic copy above, never the private reasons), and
        # the allowlist then decides which FIELDS survive: the check-in inputs, the free-text note,
        # the HRV signal, the reasons and any halt/medical guidance are absent because unnamed. The
        # session rides through the same session allowlist the plan and log use.
        data = public_view("readiness", {"date": data.get("date"), "assessment": assess,
                                         "session": data.get("session")})
    else:
        # §W1 — current pace/HR zones ride along so the workout instruction card can't render
        # from stale numbers (same det-locked grid as the effort monitor + zones card). Private
        # only: the public projection above never carries HR (H7).
        data["zones"] = training_zones(get_db())
    return jsonify(data)


@app.post("/api/readiness")
def api_readiness_post():
    """Submit today's check-in: {energy, sleep, stop_symptom, note}. energy/sleep must be in the
    check-in vocabulary (READINESS_ENERGY / READINESS_SLEEP): the engine only ever tests for "heavy"
    and "poor", so an unknown word used to be stored verbatim and read back as "all signals normal"
    (0.26.3; det/api-validation)."""
    d = body()
    # §H7 — an unset dropdown stores NOTHING, not "ok". Defaulting here wrote a declaration the
    # athlete never made, which then read back as a reported signal for the rest of the day: saving
    # a check-in that is only a note used to also assert fresh legs and decent sleep.
    energy, sleep = d.get("energy") or None, d.get("sleep") or None
    if (energy is not None and energy not in READINESS_ENERGY) or \
       (sleep is not None and sleep not in READINESS_SLEEP):
        return jsonify(ok=False, error=f"energy must be one of {'|'.join(READINESS_ENERGY)} and "
                                       f"sleep one of {'|'.join(READINESS_SLEEP)}"), 400
    db = get_db()
    today = datetime.now().strftime("%Y-%m-%d")
    db.execute(
        "INSERT OR REPLACE INTO readiness (date,energy,sleep,stop_symptom,note,created_at) "
        "VALUES (?,?,?,?,?,?)",
        (today, energy, sleep,
         1 if d.get("stop_symptom") else 0, str(d.get("note") or ""), _now_iso()),
    )
    db.commit()
    # §H3 — if THIS check-in flags a stop-symptom (checkbox or the §H2 deterministic note catch),
    # persist a medical hold (mult 0, parity with the chat-apply path) AND regenerate the plan, so the
    # prescription is actually cut to rest and the halt survives to tomorrow — not just a one-day red
    # tile. Gated on this check-in's own signal (not the assessment's halt, which also reflects an
    # already-active hold), so a later green check-in never silently re-arms or extends the window.
    if bool(d.get("stop_symptom")) or _deterministic_stop_symptom(d.get("note", "")):
        directive, _ = clamp_adjustment(
            {"situation": "medical", "volume_multiplier": 0.0, "scope_days": 28, "medical_flag": True,
             "summary": "Exertional stop-symptom flagged in the daily check-in — rest and see your doctor."},
            today)
        base = plan_baseline(db)
        _save_adjustment(db, "Daily check-in: exertional stop-symptom → medical hold", directive)
        db.commit()
        regenerate(db, baseline=base)   # rebuild + persist the plan so today's load drops to rest
    return jsonify(today_readiness(db))


def _activity_payload(db, a):
    """The 'activity tile' view of one activity (raw REST JSON → derived pace/cadence). Shared by the
    latest-activity default and the by-id view (a completed planned session's run)."""
    dist, dur = a.get("distance") or 0, a.get("duration") or 0
    pace = (dur / 60) / dist if dist else None  # min/km
    cad = a.get("cadence")
    if cad and cadence_is_halved(cad):  # a one-leg count (Suunto, COROS upload) → ×2 for spm, by magnitude
        cad *= 2
    # SH-39 — belt running dynamics straight off the REST payload: ground contact (ms) and vertical
    # oscillation (mm → cm); wrist runs carry neither key, a non-positive read is no read.
    gct, vo = a.get("groundcontact"), a.get("vertical_oscillation")
    payload = {
        "id": a.get("id"), "sport": (a.get("sport") or {}).get("name"),
        "date_time": a.get("date_time"), "date": (a.get("date_time") or "")[:10],
        "title": a.get("title") or "",
        "distance": dist, "duration": dur, "elapsed": a.get("elapsed_time"),
        "pace_min_km": pace, "hr_avg": a.get("hr_avg"), "hr_max": a.get("hr_max"),
        "trimp": a.get("trimp"), "elevation_up": a.get("elevation_up"),
        "cadence": cad,
        "gct_ms": gct if gct and gct > 0 else None,
        "vo_cm": round(vo / 10, 1) if vo and vo > 0 else None,
        "ignored": bool(db.execute("SELECT 1 FROM ignored_activities WHERE id=?",
                                   (a.get("id"),)).fetchone()),
    }
    grp = _sj_group_for(db, a.get("id")) if a.get("id") else None
    if grp:                           # §SJ — this recording is part of a 1+1: tell the tile (pace/
        payload["sj"] = {             # distance-class data only, so it serves on both containers)
            "parts": len(grp), "ids": [p["id"] for p in grp],
            "index": next(i for i, p in enumerate(grp) if p["id"] == a.get("id")) + 1,
            "km": round(sum(p["distance"] or 0 for p in grp), 1),
            "min": round(sum(p["duration"] or 0 for p in grp) / 60)}
    if READONLY:                      # §PV — per-run HR is private (the same posture that drops HR
        payload = public_view("activity", payload)   # from the public effort-discipline read),
                                      # withheld server-side, not just in the UI
    return payload


def latest_running_activity(db):
    """For the 'latest running activity' tile: the most-recent RUNNING-FAMILY activity (any sport
    whose name contains 'run' — Running, Trail Running, Treadmill Running, …), plus a note when the
    OVERALL most-recent activity is a non-run (e.g. a tennis match). The non-run still reaches the
    plan via Runalyze's all-sport CTL/ATL snapshot — it just isn't a run to show here. Returns
    (run_row_or_None, cross_note_or_None)."""
    run = db.execute("SELECT raw FROM activities WHERE " + RUN_FAMILY_SQL + " "
                     "ORDER BY date_time DESC LIMIT 1").fetchone()
    top = db.execute("SELECT sport, date FROM activities ORDER BY date_time DESC LIMIT 1").fetchone()
    cross = ({"sport": top["sport"], "date": top["date"]}
             if top and not _is_run_family(top["sport"]) else None)
    return run, cross


@app.get("/api/activity/latest")
def api_activity_latest():
    """Latest RUNNING activity for the tile, with derived pace. Running-family (so trail/treadmill
    runs count); attaches a cross_training note when the most-recent activity isn't a run."""
    db = get_db()
    run, cross = latest_running_activity(db)
    payload = (_activity_payload(db, json.loads(run["raw"])) if run
               else ({"empty_run": True} if cross else None))
    # the cross-training note (latest non-run sport + date) is personal — withhold it server-side on
    # the public read-only container, not just in the UI, so the endpoint itself can't leak it.
    if payload is not None and cross and not READONLY:
        payload["cross_training"] = cross
    return jsonify(payload)


PUBLIC_ACTIVITY_WINDOW_DAYS = 14   # §PV/S3 — how far back the public box serves a run by number


def _walk_activity_ids(obj, out):
    """Every `activity_id` value anywhere inside a plan or log payload."""
    if isinstance(obj, dict):
        v = obj.get("activity_id")
        if isinstance(v, int):
            out.add(v)
        for x in obj.values():
            _walk_activity_ids(x, out)
    elif isinstance(obj, list):
        for x in obj:
            _walk_activity_ids(x, out)
    return out


def _public_activity_ids(db):
    """§PV (0.55.1, review S3) — the ids the PUBLIC box may serve by number: the latest run, every
    run the current plan or the block log references (a completed session's `activity_id`), and
    anything inside PUBLIC_ACTIVITY_WINDOW_DAYS. Before this, `/api/activity/<id>` answered for every
    id on the public box — the whole training diary, enumerable by counting, each row with its
    start time — while /healthz went to the trouble of hiding when the nightly runs. Recomputed on
    every call (a few milliseconds, and a cache on `g` leaked across requests wherever an outer app
    context is already pushed — the battery, for one); the private console never consults it."""
    ids = set()
    top = db.execute("SELECT id FROM activities WHERE " + RUN_FAMILY_SQL +
                     " ORDER BY date_time DESC LIMIT 1").fetchone()
    if top:
        ids.add(top["id"])
    since = (datetime.now().date() - timedelta(days=PUBLIC_ACTIVITY_WINDOW_DAYS)).isoformat()
    ids.update(r["id"] for r in db.execute("SELECT id FROM activities WHERE date >= ?", (since,)))
    row = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    if row:
        try:
            _walk_activity_ids(json.loads(row["plan"]), ids)
        except (ValueError, TypeError):
            pass
    try:
        _walk_activity_ids(block_log(db), ids)
    except Exception:                         # the log is a courtesy here, never a reason to fail
        pass
    return ids


def _public_activity_hidden(db, aid):
    """True when the PUBLIC box must answer 404 for this id (see `_public_activity_ids`)."""
    return READONLY and aid not in _public_activity_ids(db)


@app.get("/api/activity/<int:aid>")
def api_activity_one(aid):
    """A specific activity by id — for viewing a completed planned session's run in the tile + map.
    On the public box only the runs the page itself points at are served (§PV, 0.55.1)."""
    db = get_db()
    row = db.execute("SELECT raw FROM activities WHERE id=?", (aid,)).fetchone()
    if not row or _public_activity_hidden(db, aid):
        return jsonify(None), 404
    return jsonify(_activity_payload(db, json.loads(row["raw"])))


@app.get("/api/activity/<int:aid>/structure")
def api_activity_structure(aid):
    """§RD — the detected workout structure for one activity, classified lazily on first view when
    the sync hook hasn't already (that's the agreed backfill: from-now-on eager, history on open).
    §SJ: when the activity is a PART of a split-recording group, the COMPOSITE read is served —
    whichever part is open, the read-back line tells the whole 1+1 session. §SQ rides along when
    the read carries strides. Public read-only container: served from CACHE ONLY (tokenless — no
    stream fetch) and every HR field withheld server-side — the same H7 posture as the activity
    payload; the pace-based label itself is as public as pace."""
    db = get_db()
    row = db.execute("SELECT date FROM activities WHERE id=?", (aid,)).fetchone()
    if not row or _public_activity_hidden(db, aid):
        return jsonify(None), 404
    err = None
    grp = _sj_group_for(db, aid)
    st = _sj_composite(db, grp, fetch=not READONLY) if grp else None
    if st is None:
        st, err = _structure_cached(db, aid, date_iso=row["date"], fetch=not READONLY)
    if not st:
        return jsonify({"ok": False, "reason": "not classified yet" if READONLY
                        else f"streams unavailable ({err})"})
    if st.get("ok") and (st.get("strides") or 0) > 0:
        reps = ([r for e in st.get("parts", []) for r in (e["read"].get("stride_reps") or [])]
                if st.get("composite") else (st.get("stride_reps") or []))
        src = st
        if st.get("composite"):     # the strides-carrying part owns the sets/pace detail
            src = next((e["read"] for e in st["parts"]
                        if e["read"].get("ok") and (e["read"].get("strides") or 0) > 0), st)
        st = {**st, "sq": _sq_read(db, reps, st.get("strides") or 0,
                                   src.get("stride_sets") or [], src.get("stride_pace"),
                                   row["date"])}
    if READONLY:
        st = _strip_structure_hr(st)
    return jsonify(st)


@app.post("/api/activity/<int:aid>/ignore")
def api_activity_ignore(aid):
    """One-click data-quality override: exclude this activity from the reconstruction
    (a near-duplicate or mis-tag the exact-match heuristic can't catch). Writable only
    — the public read-only container 403s this via the before_request guard."""
    db = get_db()
    if not db.execute("SELECT 1 FROM activities WHERE id=?", (aid,)).fetchone():
        return jsonify(ok=False, error="no such activity"), 404
    reason = (request.get_json(silent=True) or {}).get("reason") or "manual"
    db.execute("INSERT OR REPLACE INTO ignored_activities(id, reason, created_at) VALUES (?,?,?)",
               (aid, reason, _now_iso()))
    db.commit()
    return jsonify(ok=True, ignored=aid)


@app.post("/api/activity/<int:aid>/unignore")
def api_activity_unignore(aid):
    """Undo a manual ignore — the activity rejoins the reconstruction."""
    db = get_db()
    db.execute("DELETE FROM ignored_activities WHERE id=?", (aid,))
    db.commit()
    return jsonify(ok=True, unignored=aid)


@app.post("/api/activity/<int:aid>/delete")
def api_activity_delete(aid):
    """Hard-delete an activity from the owned local copy (see `delete_activity_local`) — for one
    already removed on Runalyze that insert-only sync left behind, so the leftover row stops
    inflating the structural duplicate count + banner. Writable only — the public read-only
    container 403s this via the before_request guard."""
    db = get_db()
    if not delete_activity_local(db, aid):
        return jsonify(ok=False, error="no such activity"), 404
    return jsonify(ok=True, deleted=aid)


def _profile_cached(db, aid):
    """The current-version downsampled profile for an activity: from trackcache, else fetched + stored.
    Returns (profile|None, error|None). Re-fetches on a VERSION mismatch (not just a cache miss), so a
    post-deploy bump never serves stale shapeless data. On a fetch failure with a stale cache present,
    returns (stale, err) so callers can still serve something (e.g. the tokenless public container);
    on a hard miss returns (None, err)."""
    row = db.execute("SELECT profile FROM trackcache WHERE activity_id=?", (aid,)).fetchone()
    cached = json.loads(row["profile"]) if row else None
    # §RD2 — a cached profile with NO SAMPLES is only an answer when the source settled the matter.
    # A row written while the upload was still landing (or, on 2026-08-25, while we were not asking
    # for streams at all) carries the current version and would otherwise be served forever: the run
    # keeps its map and its pace curve blank for good, and nothing ever looks again. Entries written
    # before this marker existed have data, so they still read as hits.
    # READONLY is in that test on purpose: the public box cannot fetch, so an unresolved cache is
    # still the best thing it has, and retrying it is the private side's job.
    if cached and cached.get("v") == PROFILE_VERSION \
            and (READONLY or cached.get("dist") or cached.get("streams_final")):
        return cached, None
    if READONLY:
        # The public box is tokenless and its DB mount is query_only: never fetch, never write. Serve
        # what is cached (a stale shape is still a pace curve) or say so — before 0.27.1 a miss here
        # made a doomed MCP call and, with a token present, an INSERT on the query_only connection
        # (an HTML 500 instead of the JSON 502; Gemini review #3, verified). The private side fills
        # the cache the athlete's views share.
        return cached, RunalyzeError("profile not cached — the public view cannot fetch it")
    try:
        prof = activity_profile(aid)
    except (RunalyzeError, requests.RequestException, KeyError, ValueError) as e:
        return cached, e
    db.execute("INSERT OR REPLACE INTO trackcache (activity_id, profile, cached_at) VALUES (?,?,?)",
               (aid, json.dumps(prof), _now_iso()))
    db.commit()
    return prof, None


def _strip_geo(prof):
    """Route geo (the lat/long `path`) must only ever leave via the private /map endpoint — never the
    shared, public-served /profile. Returns the profile without the path."""
    return {k: v for k, v in prof.items() if k != "path"}


def _zone_idx(hr, cutoffs):
    """Zone index (0–4) of an average HR against the unified hr_zones cutoffs — colours the run
    browser's calendar dots with the SAME grid the chart band/effort monitor read. None without an
    HR value or a usable model (the dot degrades to neutral, never guesses)."""
    if not hr or not cutoffs:
        return None
    return sum(1 for c in cutoffs if hr >= c)


def _agg_new():
    return {"n": 0, "dist": 0.0, "sec": 0.0, "trimp": 0.0, "longest": 0.0, "hw": 0.0, "hs": 0.0}


def _agg_add(a, r):
    a["n"] += 1
    a["dist"] += r["distance"]
    a["sec"] += r["duration"] or 0.0
    a["trimp"] += r["trimp"] or 0.0
    a["longest"] = max(a["longest"], r["distance"])
    if r["hr_avg"] and r["duration"]:                 # duration-weighted avg HR — a long easy
        a["hw"] += r["hr_avg"] * r["duration"]        # hour outweighs a short blast
        a["hs"] += r["duration"]


def _agg_stats(a):
    """One stats-rail column — the same dict shape for the month, 12-month and all-time windows."""
    if not a["n"]:
        return {"runs": 0}
    pace = a["sec"] / (a["dist"] * 60) if (a["sec"] and a["dist"]) else None
    return {"runs": a["n"], "km": round(a["dist"], 1),
            "hms": f"{int(a['sec'] // 3600)}h {int((a['sec'] % 3600) // 60):02d}m" if a["sec"] else None,
            "pace": f"{int(pace)}:{int((pace * 60) % 60):02d}" if pace else None,
            "hr_avg": round(a["hw"] / a["hs"]) if a["hs"] else None,
            "trimp": round(a["trimp"]) if a["trimp"] else None,
            "longest_km": round(a["longest"], 1) if a["longest"] else None}


def _runs_month(db, month):
    """§RB — one calendar month of activity for the /runs explorer: every non-dropped run grouped
    per day (time-ordered, so a double shows both), each with the id the profile/map pipeline needs
    plus a dot colour (dominant-intensity proxy = zone of avg HR; None degrades to neutral). Days
    with only non-run activity are listed separately (faint tick, not clickable — the tile is
    run-centric). `first`/`last` bound the month navigation to where data actually exists.
    The stats rail gets three windows over the same run set in one pass: the browsed month, the
    trailing 12 calendar months ending with it (moves with the nav, so browsing history compares
    like with like), and all time — plus `since`, the first counted run's date."""
    drop = dropped_ids(db)
    cut = (hr_zones(db) or {}).get("cutoffs")
    days, other = {}, set()
    y, m = int(month[:4]), int(month[5:7])
    mlo, mhi = month + "-01", month + "-31"           # ISO strings compare as dates
    k = y * 12 + (m - 1) - 11                         # first month of the trailing-12 window
    ylo = f"{k // 12:04d}-{k % 12 + 1:02d}-01"
    a_month, a_12mo, a_all = _agg_new(), _agg_new(), _agg_new()
    since = None
    month_runs = []
    for r in db.execute(
        "SELECT id, date, date_time, sport, distance, duration, elapsed_time, hr_avg, trimp "
        "FROM activities ORDER BY date_time").fetchall():
        if r["id"] in drop or not r["date"]:
            continue
        in_month = mlo <= r["date"] <= mhi
        if not (_is_run_family(r["sport"]) and (r["distance"] or 0) > 0):
            if in_month:
                other.add(r["date"])
            continue
        since = since or r["date"]
        _agg_add(a_all, r)
        if ylo <= r["date"] <= mhi:
            _agg_add(a_12mo, r)
        if not in_month:
            continue
        _agg_add(a_month, r)
        month_runs.append(r)
    # §SJ — a split recording renders as ONE day entry (the session), km summed, pace over the
    # whole outing, dot colour from the duration-weighted HR; click lands on the first part (the
    # composite read is served for any part). Stats above stay PER RECORDING (they count data rows).
    for grp in _session_groups(month_runs):
        r = grp[0]
        km = sum((p["distance"] or 0) for p in grp)
        dur = sum((p["duration"] or 0) for p in grp)
        hrs = [(p["hr_avg"], p["duration"] or 0) for p in grp if p["hr_avg"]]
        hr_w = round(sum(h * w for h, w in hrs) / sum(w for _, w in hrs)) if hrs else None
        pace = (dur / (km * 60)) if (dur and km) else None
        entry = {"id": r["id"], "t": (r["date_time"] or "")[11:16], "km": round(km, 1),
                 "pace": f"{int(pace)}:{int((pace * 60) % 60):02d}" if pace else None,
                 "z": _zone_idx(hr_w, cut)}
        if len(grp) > 1:
            entry["sj"] = len(grp)
        days.setdefault(r["date"], []).append(entry)
    b = db.execute("SELECT MIN(date) AS lo, MAX(date) AS hi FROM activities WHERE "
                   + RUN_FAMILY_SQL).fetchone()
    return {"ok": True, "month": month, "days": days, "stats": _agg_stats(a_month),
            "stats12": _agg_stats(a_12mo), "statsAll": _agg_stats(a_all), "since": since,
            "other": sorted(other - set(days)),
            "first": (b["lo"] or "")[:7] or None, "last": (b["hi"] or "")[:7] or None}


@app.get("/api/runs")
def api_runs():
    """§RB — the run browser's calendar month. Carries HR-zone classification and feeds the
    route-map viewer ⇒ private-only (H7), same guard as /api/zones."""
    if READONLY:
        return jsonify(ok=False, error="not available on the public view"), 403
    month = request.args.get("month") or datetime.now().strftime("%Y-%m")
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        return jsonify(ok=False, error="month must be YYYY-MM"), 400
    return jsonify(_runs_month(get_db(), month))


@app.get("/api/activity/<int:aid>/profile")
def api_activity_profile(aid):
    """Downsampled pace/HR/cadence/elevation profile for the hover backgrounds. Cached locally so we
    hit the MCP at most once per activity. Geo is stripped — the route map is private, served by /map."""
    db = get_db()
    if _public_activity_hidden(db, aid):      # §PV (0.55.1) — same gate as the activity itself
        return jsonify(None), 404
    prof, err = _profile_cached(db, aid)
    if prof is None:
        return jsonify(error=str(err), dist=[], pace=[], hr=[]), 502
    out = _strip_geo(prof)
    out["hrmax"] = _robust_hrmax(db)   # kept for the avg line / defensive zone fallback
    # The unified HR-zone model (LTHR-anchored when confident, %HRmax fallback) — ONE definition shared by
    # the chart hover, the zone band, and the effort monitor. Set on the endpoint (not baked into the cached
    # blob) so it stays live as LTHR drifts. bpm cutoffs are HR-derived ⇒ private, stripped on the public box.
    out["hrzones"] = hr_zones(db)
    if READONLY:                       # §PV — the per-second HR stream is private, like avg/max HR:
        out = public_view("profile", out)   # the public container serves the profile for the pace
                                       # overlay, HR-stripped (the chart reads `has_hr` and degrades)
    return jsonify(out)


@app.get("/api/activity/<int:aid>/map")
def api_activity_map(aid):
    """Route polyline (lat/long) + bounds for the private workout map. PRIVATE-ONLY: the public
    read-only container 403s this in _readonly_guard — the routes reveal where the user lives."""
    db = get_db()
    prof, err = _profile_cached(db, aid)
    if prof is None:
        return jsonify(error=str(err), has_gps=False, path=[]), 502
    path = prof.get("path") or []
    if not prof.get("has_gps") or len(path) < 2:
        return jsonify(has_gps=False, path=[])
    lats = [p[0] for p in path]
    lons = [p[1] for p in path]
    return jsonify(has_gps=True, path=path,
                   bounds=[[min(lats), min(lons)], [max(lats), max(lons)]])


@app.get("/api/weekly")
def api_weekly():
    """Running km per ISO week. `weeks>0` trims to the most recent N; `weeks<=0` returns the
    FULL history so the volume chart can pan back/forth over everything we own (it's tiny —
    a few hundred {week,km} rows)."""
    weeks, err = _int_arg("weeks", 26, lo=0, hi=520)   # 0 = the full history (the chart's own call)
    if err:
        return err
    rows = db_weekly_running()
    rows = rows[-weeks:] if weeks > 0 else rows
    return jsonify(public_view("weekly", rows) if READONLY else rows)


@app.get("/api/vo2max")
def api_vo2max():
    """Per-activity VO₂max trend over the last `months` (default 6) — feeds the VO₂max tile's
    background sparkline. shape_snapshots only holds today's value, so the trend comes from
    each run's own vo2max estimate (in the raw activity JSON), lightly smoothed."""
    db = get_db()
    months, err = _int_arg("months", 6, hi=120)
    if err:
        return err
    out = vo2max_trend(db, months)
    return jsonify(public_view("vo2max", out) if READONLY else out)


def vo2max_trend(db, months=6):
    """Build a smoothed VO₂max series from runs Runalyze counts toward fitness
    (`use_vo2max`), within the window. Per-run vo2max is noisy, so we EWMA-smooth it to
    mirror the 'effective' value the tile shows; we return both raw and smoothed."""
    from datetime import timedelta
    cutoff = (datetime.now().date() - timedelta(days=round(months * 30.4))).isoformat()
    rows = db.execute(
        "SELECT date, raw FROM activities WHERE " + RUN_FAMILY_SQL + " AND date >= ? ORDER BY date ASC",
        (cutoff,),
    ).fetchall()
    sm, out = None, []
    for r in rows:
        try:
            d = json.loads(r["raw"])
        except (ValueError, TypeError):
            continue
        if not d.get("use_vo2max"):
            continue
        v = d.get("vo2max")
        if not v:
            continue
        v = float(v)
        sm = v if sm is None else sm + 0.25 * (v - sm)
        out.append({"date": r["date"], "raw": round(v, 2), "vo2max": round(sm, 2)})
    return {"months": months, "n": len(out), "points": out}


def db_weekly_running():
    db = get_db()
    rows = db.execute(
        "SELECT date, distance FROM activities WHERE " + RUN_FAMILY_SQL + " AND date IS NOT ''"
    ).fetchall()
    buckets = {}
    for r in rows:
        try:
            iso = datetime.strptime(r["date"], "%Y-%m-%d").isocalendar()
            key = f"{iso[0]}-W{iso[1]:02d}"
        except (ValueError, TypeError):
            continue
        buckets[key] = buckets.get(key, 0.0) + (r["distance"] or 0.0)
    return [{"week": k, "km": round(v, 1)} for k, v in sorted(buckets.items())]



@app.get("/api/health")
def api_health():
    """All tracked health markers as time-series, plus the marker registry (labels,
    units, reference bands) so the UI can render reference lines and trend direction."""
    db = get_db()
    rows = db.execute(
        "SELECT marker, date, value, source, note FROM health_markers ORDER BY date ASC"
    ).fetchall()
    series = {}
    for r in rows:
        series.setdefault(r["marker"], []).append(
            {"date": r["date"], "value": r["value"], "source": r["source"], "note": r["note"]}
        )
    return jsonify(markers=MARKERS, series=series, staleness=health_staleness(series))


@app.post("/api/health")
def api_health_add():
    """Add or update one marker reading: {marker, date, value, [source], [note]}."""
    d = body()
    marker, date, value = d.get("marker"), d.get("date"), d.get("value")
    if marker not in MARKERS:
        return jsonify(ok=False, error=f"unknown marker {marker!r}"), 400
    try:
        value = float(value)
        datetime.strptime(date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return jsonify(ok=False, error="need a numeric value and a YYYY-MM-DD date"), 400
    db = get_db()
    db.execute(
        "INSERT OR REPLACE INTO health_markers (marker, date, value, source, note) "
        "VALUES (?,?,?,?,?)",
        (marker, date, value, d.get("source", "manual"), d.get("note", "")),
    )
    db.commit()
    return jsonify(ok=True)


@app.get("/api/system")
def api_system():
    """0.56.1 (review O1) — the operational telemetry, on the page: last sync, the nightly's outcome
    and failures in a row, the watch push, the newest backup and where backups go. Everything here
    already lived in `meta` or on disk; it was only readable in `docker logs`. Private-only."""
    db = get_db()
    last_sync, last_ok = get_meta(db, "last_sync"), get_meta(db, "sched:last_ok")
    files = _backup_files()
    latest = files[-1] if files else None
    age_h = round((time.time() - latest.stat().st_mtime) / 3600, 1) if latest else None
    su = suunto_status()
    unwritable = db_unwritable()
    seen = access_seen(db)
    access = {"bypass": bool(TRUST_PROXY_AUTH and CF_ACCESS_TEAM and CF_ACCESS_AUD),
              "team": CF_ACCESS_TEAM or None, "seen": seen,
              "matches": bool(seen and CF_ACCESS_TEAM and CF_ACCESS_AUD and seen.get("aud") == CF_ACCESS_AUD
                              and _cf_issuer().endswith(seen.get("team", "") + ".cloudflareaccess.com"))}
    return jsonify(ok=True, engine_version=ENGINE_VERSION, tz=(PROCESS_TZ or config().sync_tz.key), access=access,
                   last_sync=last_sync,
                   sync_stale=(not last_sync) or _seconds_since(last_sync) > SCHED_STALE_HOURS * 3600,
                   sched={"last_run": get_meta(db, "sched:last_run"), "last_ok": last_ok,
                          "fail_count": _sched_fail_count(db)},
                   db_writable=not unwritable, db_unwritable=unwritable,
                   suunto={"connected": bool(su.get("connected")), "last_push": get_meta(db, "suunto:last_push")},
                   coros={"connected": bool(_coros_tokens()), "last_push": get_meta(db, "coros:last_push")},
                   backup={"dir": str(_backup_dir()), "latest": latest.name if latest else None, "age_h": age_h,
                           "kept": len(files), "keep": BACKUP_KEEP, "push": bool(BACKUP_PUSH)})


@app.get("/api/settings")
def api_settings():
    """The settable non-secret personalization + provenance. Private-only via `_private_only_path`
    (the _readonly_guard 403s it on the public container, where the JS also drops the card)."""
    return jsonify(ok=True, settings=current_settings(get_db()))


# ── §BX — Backup / export (private-only) ────────────────────────────────────
# The 1.0 data-safety story. Two artifacts, both owner-only downloads:
#   • /api/backup/db     — a consistent FULL snapshot of the main DB (VACUUM INTO: WAL-safe, compact).
#                          Restore = stop the container, drop the file in ./data as sparinghorse.db.
#   • /api/export/json   — a portable JSON of the NON-REBUILDABLE, user-authored tables. Runalyze can
#                          re-backfill activities/snapshots and every cache is derived; what CANNOT be
#                          rebuilt is my judgment + history: objectives (+outcomes), readiness
#                          check-ins, session_log reflections, adjustments, health_markers (labs are
#                          manual), ignored_activities (dedup verdicts), the versioned plans (banked
#                          evidence + frozen weeks), and meta (settings, rebase_start, LTHR stamps).
# Secrets are structurally absent: keys/tokens live in the separate SH_SECRETS_DB store (§ above),
# never the main DB — asserted by det/backup-export so a future table can't silently leak.
# Import (fresh-instance restore of the JSON) is CLI-only: `python SparingHorse.py import <file>` —
# it refuses a target whose user tables aren't empty; a live instance restores via the DB snapshot.

EXPORT_TABLES = ["objectives", "readiness", "session_log", "adjustments", "health_markers",
                 "ignored_activities", "plans", "meta"]
EXPORT_FORMAT = 1


def export_user_data(db):
    """The portable JSON payload: every non-rebuildable table, rows verbatim."""
    return {"app": "SparingHorse", "format": EXPORT_FORMAT, "exported_at": _now_iso(),
            "tables": {t: [dict(r) for r in db.execute(f"SELECT * FROM {t}").fetchall()]
                       for t in EXPORT_TABLES}}


def import_user_data(db, payload):
    """Fresh-instance restore of an export_user_data payload. Refuses unless every target table
    (meta aside — init writes there) is EMPTY: this is a restore, not a merge, and silently mixing
    two histories would corrupt banked evidence. Columns are intersected with the live schema so an
    export from an older version loads into a newer one (new columns default)."""
    if payload.get("app") != "SparingHorse" or "tables" not in payload:
        return {"ok": False, "error": "not a SparingHorse export file"}
    if payload.get("format", 0) > EXPORT_FORMAT:
        return {"ok": False, "error": f"export format {payload['format']} is newer than this app understands"}
    for t in EXPORT_TABLES:
        if t != "meta" and db.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone():
            return {"ok": False, "error": f"table '{t}' is not empty — import only restores into a fresh instance"}
    counts = {}
    for t in EXPORT_TABLES:
        rows = payload["tables"].get(t) or []
        if not rows:
            counts[t] = 0
            continue
        live_cols = [r["name"] for r in db.execute(f"PRAGMA table_info({t})").fetchall()]
        cols = [c for c in live_cols if c in rows[0]]
        db.executemany(
            f"INSERT OR REPLACE INTO {t} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            [tuple(r.get(c) for c in cols) for r in rows])
        counts[t] = len(rows)
    db.commit()
    return {"ok": True, "restored": counts}


@app.get("/api/backup/db")
def api_backup_db():
    """Consistent full-DB snapshot download (private-only via `_private_only_path`)."""
    import io, tempfile
    tmp = Path(tempfile.mkdtemp()) / "snapshot.db"
    try:
        get_db().execute("VACUUM INTO ?", (str(tmp),))   # WAL-safe, page-consistent, compacted
        buf = io.BytesIO(tmp.read_bytes())
    finally:
        if tmp.exists():
            tmp.unlink()
        tmp.parent.rmdir()
    return send_file(buf, mimetype="application/vnd.sqlite3", as_attachment=True,
                     download_name=f"sparinghorse-backup-{datetime.now().date().isoformat()}.db")


@app.get("/api/export/json")
def api_export_json():
    """Portable user-data export download (private-only via `_private_only_path`)."""
    import io
    buf = io.BytesIO(json.dumps(export_user_data(get_db()), indent=1).encode())
    return send_file(buf, mimetype="application/json", as_attachment=True,
                     download_name=f"sparinghorse-export-{datetime.now().date().isoformat()}.json")


@app.post("/api/settings")
def api_settings_save():
    """Persist edited settings (meta-override of the SH_* env) and re-apply live. The _readonly_guard
    already rejects this on the public container; secrets are unsettable (not in SETTINGS_SPEC)."""
    ok, result = save_settings(get_db(), body())
    if not ok:
        return jsonify(ok=False, errors=result), 400
    return jsonify(ok=True, settings=current_settings(get_db()))


@app.get("/api/secrets")
def api_secrets():
    """Status of the Runalyze token + Claude key — configured flag + provenance ONLY, never the value.
    Private-only via `_private_only_path` (the public container 403s it)."""
    return jsonify(ok=True, secrets=secret_status())


@app.post("/api/secrets")
def api_secrets_save():
    """Set or clear a secret in the private-only store; applied live (no restart, no .env edit). The
    `_readonly_guard` already 403s this on the public container. Body: {key, value}; an empty value
    clears the secret (reverting to the env var, if any). Never echoes the value back."""
    d = body()
    ok, err = save_secret(d.get("key", ""), d.get("value", ""))
    if not ok:
        return jsonify(ok=False, error=err), 400
    return jsonify(ok=True, secrets=secret_status())


@app.get("/api/secrets/validate")
def api_secrets_validate():
    """Live validity of each configured secret — valid / invalid / unset / unknown. A cheap authenticated
    probe with NO generation cost (Runalyze statistics, Anthropic GET /v1/models). Private-only via
    `_private_only_path`; the public container 403s it. Probes run CONCURRENTLY so the worst case is one
    timeout (~8s), not the sum across keys — `validate_secret` touches only module globals + its own
    sqlite connection + the network, so it's safe off the request thread."""
    from concurrent.futures import ThreadPoolExecutor
    keys = [s["key"] for s in SECRET_SPEC]
    with ThreadPoolExecutor(max_workers=max(1, len(keys))) as ex:
        results = dict(zip(keys, ex.map(validate_secret, keys)))
    return jsonify(ok=True, results=results)


# ── §SG Suunto endpoints (all under /api/suunto → private-only + readonly-guarded) ──
def _suunto_redirect_uri():
    """The callback URL the browser lands back on — MUST byte-match the redirect URI registered on
    the Suunto OAuth app. https behind the proxy (Cloudflare terminates TLS, so request.url_root
    says http), plain http only for local dev hosts."""
    host = request.host
    scheme = "http" if _req_hostname() in ("127.0.0.1", "localhost", "0.0.0.0") else "https"
    return f"{scheme}://{host}/api/suunto/callback"


@app.get("/api/suunto/status")
def api_suunto_status():
    return jsonify(ok=True, **suunto_status(), redirect_uri=_suunto_redirect_uri())


@app.get("/api/suunto/connect")
def api_suunto_connect():
    """Kick off the one-time OAuth dance: bounce the browser to Suunto's authorize page. A `state`
    nonce (10-min validity) rides along so the callback can reject forged redirects."""
    conf = _suunto_conf()
    if not (conf["suunto_client_id"] and conf["suunto_client_secret"]):
        return jsonify(ok=False, error="set the Suunto client ID + secret in Settings first"), 400
    state = secrets.token_urlsafe(24)
    now = time.time()
    _suunto_oauth_state.clear()   # single-user app: one dance in flight at a time
    _suunto_oauth_state[state] = now
    from urllib.parse import urlencode
    q = urlencode({"response_type": "code", "client_id": conf["suunto_client_id"],
                   "redirect_uri": _suunto_redirect_uri(), "state": state})
    return redirect(f"{SUUNTO_OAUTH_BASE}/oauth/authorize?{q}")


@app.get("/api/suunto/callback")
def api_suunto_callback():
    """The browser returns here with ?code — exchange it, store the token pair, land on the
    dashboard. Errors render as a plain redirect with a flag the Settings window surfaces."""
    state, code = request.args.get("state", ""), request.args.get("code", "")
    issued = _suunto_oauth_state.pop(state, None)
    if not issued or time.time() - issued > 600:
        return redirect("/?suunto=state_error")
    if not code:
        return redirect("/?suunto=denied")
    try:
        tok = _suunto_token_request({"grant_type": "authorization_code", "code": code,
                                     "redirect_uri": _suunto_redirect_uri()})
    except Exception as e:
        print(f"[suunto] code exchange failed: {e}")
        return redirect("/?suunto=exchange_error")
    _save_suunto_tokens(tok)
    print(f"[suunto] connected as {tok.get('user')}")
    return redirect("/?suunto=connected")


@app.post("/api/suunto/push")
def api_suunto_push():
    """Manual 'push my week to the watch now' — same code path as the nightly push. `recreate`
    rebuilds the window's guides under fresh ids (§SG2) so a wrist they were deleted from takes
    them back; the plain push only UPDATES them, which the watch never sees."""
    d = body()
    raw_days = d.get("days")
    if raw_days is None or (isinstance(raw_days, str) and not raw_days.strip()):
        days = SUUNTO_PUSH_DAYS
    else:
        try:
            days = int(raw_days)
        except (TypeError, ValueError):
            return jsonify(ok=False, error="days must be a whole number"), 400
    if not (1 <= days <= 60):
        return jsonify(ok=False, error="days must be between 1 and 60"), 400
    res = push_guides(get_db(), days=days, recreate=bool(d.get("recreate")))
    if res.get("ok") and not res.get("skipped"):            # 0.56.1 — the System block reads this
        set_meta(get_db(), "suunto:last_push", _now_iso()); get_db().commit()
    return jsonify(**res), (200 if res.get("ok") or res.get("skipped") else 502)


@app.post("/api/suunto/disconnect")
def api_suunto_disconnect():
    """Forget the stored user tokens (the app credentials in Settings stay)."""
    _save_suunto_tokens(None)
    return jsonify(ok=True, **suunto_status())


# ── §CG COROS endpoints (all under /api/coros → private-only + readonly-guarded) ──
@app.post("/api/coros/connect")
def api_coros_connect():
    """Begin the device login: register a client, open the CLI login session, store the pending
    session and hand back the link the athlete signs into. /api/coros/status polls it from there."""
    try:
        pend = _coros_start_login()
    except Exception as e:
        print(f"[coros] connect failed: {e}")
        return jsonify(ok=False, error=str(e)[:200]), 502
    _save_coros_state(COROS_PENDING_KEY, pend)
    return jsonify(ok=True, login_url=pend["login_url"])


@app.get("/api/coros/status")
def api_coros_status():
    return jsonify(ok=True, **coros_status(get_db()))


@app.post("/api/coros/disconnect")
def api_coros_disconnect():
    """Forget the tokens, any pending login and the stored plan id (the next push then creates a
    fresh COROS plan instead of updating one that may have been quit in the COROS app)."""
    _save_coros_state(COROS_TOKENS_KEY, None)
    _save_coros_state(COROS_PENDING_KEY, None)
    db = get_db()
    db.execute("DELETE FROM meta WHERE key IN (?, ?)", (COROS_PLAN_META, "coros:last_error"))
    db.commit()
    return jsonify(ok=True, **coros_status(db))


@app.post("/api/coros/push")
def api_coros_push():
    """Manual 'push to COROS now' — the same code path as the nightly push."""
    d = body()
    raw_days = d.get("days")
    if raw_days is None or (isinstance(raw_days, str) and not raw_days.strip()):
        days = None
    else:
        try:
            days = int(raw_days)
        except (TypeError, ValueError):
            return jsonify(ok=False, error="days must be a whole number"), 400
        if not (1 <= days <= 60):
            return jsonify(ok=False, error="days must be between 1 and 60"), 400
    res = push_coros(get_db(), days=days)
    _coros_note_push(get_db(), res)
    if res.get("ok") and not res.get("skipped"):            # the System block reads this
        set_meta(get_db(), "coros:last_push", _now_iso()); get_db().commit()
    # 200 even on a failed push: the body carries ok/error, and a 502 behind the tunnel reached the
    # page as an error page it could not read ("network error" on the first live push).
    return jsonify(**res)


def _render_app(page="dash"):
    # inject the mode flag + private-console URL synchronously so the UI gates with no round-trip
    # HOUSE_URL/NAME can now be set via the Settings panel (validated) OR raw env (unvalidated), and
    # are injected into header HTML — so escape at the render site regardless of source (defence in
    # depth, not relying on the save-time char check alone).
    cfg = config()      # TECH-4 — one snapshot for the whole page render
    # §BEAT (0.61.0) — the music module, when present, fills five placeholders in the shell: the header
    # link, the mobile tab, and on its own page the stylesheet, the section and the script. Absent
    # module (optional: a tree without it boots without the page), READONLY or DEMO (the module does
    # not register on the demo, 0.69.0) → every one of them is the empty string.
    mb = sh_music.render_bits(page, READONLY or DEMO) if sh_music is not None else {}
    hublink = (f'<a class="hublink" href="{html.escape(cfg.house_url, quote=True)}">'
               f'← {html.escape(cfg.house_name or cfg.house_url)}</a>'
               if cfg.house_url else "")
    doc = html_page(INDEX_HTML
            .replace("__SH_READONLY__", "true" if READONLY else "false")
            .replace("__SH_DEMO__", "true" if DEMO else "false")
            # §DEMO — the banner is EMITTED ONLY IN DEMO, not merely hidden. Two reasons, and
            # the second is why CI went red: (1) demo copy has no business in the private or
            # public DOM at all, and (2) `hidden` alone did not hold — `[hidden]` is a UA rule
            # and the `.demobar` class outranked it, so the banner rendered on every box until
            # a browser flow noticed the public page telling a visitor the plan "regenerates".
            # The CSS is fixed too; this makes the question moot rather than merely answered.
            .replace("__SH_DEMOBAR__", DEMO_BANNER_HTML if DEMO else "")
            .replace("__SH_STALE_HOURS__", str(SCHED_STALE_HOURS))
            .replace("__SH_UNITS__", json.dumps(_units_pref()))       # 0.58.0 (U5) — a display choice
            # json.dumps escapes quotes/backslashes but NOT "/", so neutralise "</" → a value with
            # "</script>" (e.g. a raw env SH_PRIVATE_URL that bypassed validate_setting) can't close
            # the inline <script> and inject markup into the (public) page.
            .replace("__SH_PRIVATE_URL__", json.dumps(cfg.private_url).replace("</", "<\\/"))
            .replace("__RUNALYZE_LOGO__", RUNALYZE_LOGO_SVG)
            # §RB — one document, two pages: <body data-page> selects the dashboard (status) or the
            # /runs explorer (look-up); CSS shows each page's sections, JS gates its loaders. Keeps
            # the single-file SPA while the explorer surfaces get their own URL.
            .replace("__SH_PAGE__", page)
            # The public read-only box removes the health section, so its Body tab would open empty —
            # drop the Body nav button there (private keeps all four). The mobile grid auto-sizes to the
            # button count, and the nav wiring derives its tab list from the buttons actually present.
            .replace("__MOBNAV_BODY__", "" if READONLY else
                     '<button class="mnav-btn" type="button" data-goto="body" aria-current="false" '
                     'aria-label="Body"><svg viewBox="0 0 24 24" aria-hidden="true">'
                     '<path d="M12 3s6 6.4 6 11a6 6 0 0 1-12 0c0-4.6 6-11 6-11z"/></svg><span>Body</span></button>')
            # §RB — the Runs explorer is PRIVATE-ONLY (route geo + HR), so the public shell gets no
            # Runs tab at all (same reasoning as the Body drop above: never a dead/empty destination).
            .replace("__MOBNAV_RUNS__", "" if READONLY else
                     '<a class="mnav-btn" id="mnavruns" href="/runs" aria-current="false" '
                     'aria-label="Runs"><svg viewBox="0 0 24 24" aria-hidden="true">'
                     '<circle cx="5.5" cy="18.5" r="2.3"/><circle cx="18.5" cy="5.5" r="2.3"/>'
                     '<path d="M7.5 17C14 15.5 10.5 8 16.5 6.5"/></svg><span>Runs</span></a>')
            .replace("__SH_HUBLINK__", hublink)
            .replace("__SH_MUSIC_LINK__", mb.get("link", ""))      # §BEAT
            .replace("__MOBNAV_MUSIC__", mb.get("mobnav", ""))
            .replace("__SH_MUSIC_CSS__", mb.get("css", ""))
            .replace("__SH_MUSIC_PAGE__", mb.get("page", ""))
            .replace("__SH_MUSIC_SETTINGS__", mb.get("settings", ""))   # 0.68.0 — the module's Settings tab
            .replace("__SH_MUSIC_JS__", mb.get("js", ""))
            # Cache-bust CSS/JS per release: the shell itself is no-cache (below), so a deploy lands
            # on an ordinary reload instead of serving yesterday's app out of the browser cache.
            .replace("__SH_VER__", ENGINE_VERSION))
    # The whole SPA — markup + inline JS — is this one document. Tell the browser to revalidate it
    # every load so a deploy takes effect on an ordinary reload (no hard-refresh needed): browsers
    # otherwise heuristically cache an un-headered HTML doc and serve stale JS after a release.
    return (doc, 200, {"Cache-Control": "no-cache"})


@app.get("/")
def index():
    return _render_app("dash")


@app.get("/today")
def today_page():
    """0.57.0 (§5.1) — the daily surface: the readiness verdict, today's session, the check-in and one
    line saying why this session, and nothing else. The same document as the dashboard; <body
    data-page="today"> selects what shows. The installed app starts here (manifest start_url)."""
    return _render_app("today")


@app.get("/runs")
def runs_page():
    """§RB — the run-browser explorer page. PRIVATE-ONLY: it exists to browse route maps + HR-graded
    history (the H7 surface), so the public container redirects home rather than serving a husk."""
    if READONLY:
        return redirect("/")
    return _render_app("runs")


@app.get("/race")
def race_page():
    """SH-11 — the race-day plan page. PRIVATE-ONLY: the plan is withheld from the public payload, so
    the public container redirects home rather than serving a husk."""
    if READONLY:
        return redirect("/")
    return _render_app("race")


# ── The SPA (house terracotta theme + daylight light mode) ───────────────────
# ── The SPA — served from static/, not carried in this file (TECH-11) ────────
# The whole front end used to be a 270 KB string literal here: 74 KB of CSS and 182 KB of JavaScript
# that no editor, linter or reviewer could see as code. It lives in `static/` now — index.html is the
# shell (markup + the server-substituted bits), app.css and app.js are ordinary files a browser fetches
# and `node --check` can parse. The split was mechanical and byte-parity-checked: re-inlining the three
# files reproduces the old document exactly.
#
# Read once at import, like the literal was. The dets scan `UI_SOURCE` — all three concatenated — so a
# text assertion still sees the whole front end however it is split up.
_STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
APP_CSS = (_STATIC_DIR / "app.css").read_text(encoding="utf-8")
APP_JS = (_STATIC_DIR / "app.js").read_text(encoding="utf-8")
UI_SOURCE = INDEX_HTML + "\n" + APP_CSS + "\n" + APP_JS


# ── Scheduled daily sync ─────────────────────────────────────────────────────
# The private (writable, tokened) side pulls the day's activities once a night so the shared DB —
# and so the public page — stays current without a manual "Sync now". Runalyze has no push we can
# rely on, so it's a tiny in-process daily timer: no extra deps, no host cron, runs the same locally
# and on the NAS (under waitress too, since it starts at import). Default 22:00 Luxembourg time
# (late enough to catch the day's runs). Inert on the read-only/tokenless public container.
_scheduler_started = False
_nightly_lock = threading.Lock()  # scheduled wake + boot catch-up: one WHOLE pass, never two in series
_SCHED_MEM = {"fail_count": 0}   # SH-60 — the failure count kept in the process too: the meta row
                                 # cannot count a night whose failure is that the database is unwritable
# The hour the nightly job fires, in SH_TZ. It must land AFTER the day's last run has been ingested
# UPSTREAM, not merely after the run ends: the job syncs and then re-plans, so firing early re-plans
# the current week from actuals it cannot see yet. §PRO20 took the SEED off this clock (it is
# end-of-yesterday whenever it is read), but `week_actuals` — which decides whether the week's volume
# is already run — still reads the day. Overridable via SH_SYNC_AT (validated in start_scheduler).
SYNC_AT_DEFAULT = "22:00"
# Fire the nightly sync at the user's wall-clock hour, not the container's. Set SH_TZ to the user's IANA zone
# (e.g. "Europe/Lisbon", "America/New_York"); defaults to UTC. Falls back to UTC on a bad name.
try:
    _config_swap(sync_tz=ZoneInfo(os.environ.get("SH_TZ", "UTC")))
except Exception:
    _config_swap(sync_tz=ZoneInfo("UTC"))


def _seconds_until(hhmm):
    """Seconds until the next HH:MM in Luxembourg local time (DST-aware), so the job fires at the
    same wall-clock hour whatever timezone the container runs in (the NAS containers run UTC)."""
    h, m = (int(x) for x in hhmm.split(":"))
    now = datetime.now(config().sync_tz)
    nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


def _daily_replan():
    """§6b daily refresh: after the nightly sync, recompute the existing plan so today's date,
    the freshly-synced actuals, the updated shape, and §6e banking are all current without a
    manual 'Generate plan'. This is what makes 'the plan is a function recomputed forward from
    today' true day-to-day. No-ops when no plan exists yet (we refresh one, never auto-create
    one) — and the frozen rebase_start keeps the block from sliding. The stored diff is just
    versioning metadata; it is never surfaced as a 'the athlete changed something' banner in the UI."""
    db = connect_db()
    try:
        if not db.execute("SELECT 1 FROM plans LIMIT 1").fetchone():
            return
        out = regenerate(db)   # saves a new version (save_plan commits)
        print("[scheduler] plan refreshed (daily re-plan)" if out.get("ok")
              else f"[scheduler] plan refresh skipped: {out.get('error')}")
    finally:
        db.close()


# 0.56.1 (review F3) — backups used to sit beside the live database, in the same bind mount: the
# thing being backed up and its backups shared one failure domain. SH_BACKUP_DIR puts them on their
# own volume; SH_BACKUP_PUSH runs a command after each snapshot (inside the container, with the
# snapshot's path in SH_BACKUP_FILE) for whatever carries it off the host; `restore` puts one back.
BACKUP_DIR = Path(os.environ["SH_BACKUP_DIR"]) if os.environ.get("SH_BACKUP_DIR") else None   # None: beside the DB
BACKUP_KEEP = max(1, int(os.environ.get("SH_BACKUP_KEEP", "7")))   # 0 makes the rotation slice `[:-0]`, which is `[:0]` — an empty slice that deletes nothing, keeping every snapshot forever instead of none
BACKUP_PUSH = (os.environ.get("SH_BACKUP_PUSH") or "").strip()
# §BKENV — the push hook runs with the container's whole environment today; drop the secrets that
# hook has no business seeing (the Runalyze token, the Claude key, the passphrase and session/secrets
# store material) so a compromised or careless hook script cannot exfiltrate them alongside the backup.
BACKUP_HOOK_ENV_DROP = frozenset({"RUNALYZE_TOKEN", "ANTHROPIC_API_KEY", "SH_PASSPHRASE", "SH_SECRET_KEY",
                                   "SH_SECRETS_DB", "SH_SECRETS_KEY_FILE"})


def _backup_dir():
    """Where snapshots go: SH_BACKUP_DIR, else the live database's own directory (as before 0.56.1).
    Resolved at call time so a test that moves DB_PATH moves the backups with it."""
    return BACKUP_DIR or DB_PATH.parent


def _backup_files():
    return sorted(_backup_dir().glob(f"{DB_PATH.stem}-backup-*.db"))


def _backup_rotate():
    """After a successful nightly: a consistent snapshot in BACKUP_DIR (VACUUM INTO — WAL-safe,
    page-consistent, compacted), dated, newest BACKUP_KEEP kept, then the push hook if one is set.
    Best-effort: a failed snapshot must never fail the nightly (caller catches). Returns the path."""
    bdir = _backup_dir()
    bdir.mkdir(parents=True, exist_ok=True)
    day = datetime.now().strftime("%Y-%m-%d")
    target = bdir / f"{DB_PATH.stem}-backup-{day}.db"
    if target.exists():
        target.unlink()          # VACUUM INTO wants a fresh path; a same-day re-run replaces it
    db = connect_db()
    try:
        db.execute("VACUUM INTO ?", (str(target),))
    finally:
        db.close()
    for f in _backup_files()[:-BACKUP_KEEP]:
        f.unlink()
    if BACKUP_PUSH:
        try:
            hook_env = {k: v for k, v in os.environ.items() if k not in BACKUP_HOOK_ENV_DROP}
            hook_env["SH_BACKUP_FILE"] = str(target)
            res = subprocess.run(BACKUP_PUSH, shell=True, timeout=900, capture_output=True, text=True,
                                 env=hook_env)
            tail = (res.stdout + res.stderr).strip()[-300:]
            print(f"[backup] push hook exit {res.returncode}" + (f": {tail}" if tail else ""))
        except Exception as e:                  # the snapshot is on disk either way
            print(f"[backup] push hook failed: {e}")
    return target


def restore_db(snapshot, db_path=None):
    """Put a snapshot back as the live database. Refuses anything that is not a readable Sparing
    Horse database; keeps the current file beside it as `<db>.pre-restore-<stamp>`; removes the
    -wal/-shm sidecars so SQLite does not replay the old journal over the restored pages. The server
    must not be running against the file (CLI use: stop the container first — see DEPLOY.md §7).
    Returns (ok, message)."""
    db_path = Path(db_path or DB_PATH)
    src = Path(snapshot)
    if not src.is_file():
        return False, f"{src} is not a file"
    try:
        chk = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        try:
            if chk.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return False, "the snapshot fails PRAGMA integrity_check"
            tables = {r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            chk.close()
    except sqlite3.DatabaseError as e:
        return False, f"not a SQLite database: {e}"
    if not {"activities", "plans", "meta"} <= tables:
        return False, "not a Sparing Horse database (activities/plans/meta missing)"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    keep = None
    if db_path.exists():
        keep = db_path.with_name(f"{db_path.name}.pre-restore-{stamp}")
        shutil.copy2(db_path, keep)
    for side in (db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm")):
        if side.exists():
            side.unlink()
    tmp = db_path.with_name(db_path.name + ".restoring")
    shutil.copy2(src, tmp)
    os.replace(tmp, db_path)
    return True, (f"restored {src.name} → {db_path}" + (f"; the previous file is {keep.name}" if keep else ""))


def _nightly_job(kind="nightly"):
    """Run at most one complete nightly pass.

    `_sync_lock` protects only the Runalyze pull because manual/page-load syncs share it. A boot
    catch-up and the scheduled wake can still arrive together; serializing just their pulls used to
    let both continue through re-plan, scoring, guide push and same-day backup replacement. The loser
    returns instead of queueing a duplicate full pass.
    """
    if not _nightly_lock.acquire(blocking=False):
        print(f"[scheduler] {kind} skipped — another nightly pass is already running")
        return {"ok": True, "skipped": True, "in_flight": True}
    try:
        return _nightly_job_once(kind)
    finally:
        _nightly_lock.release()


def _nightly_job_once(kind="nightly"):
    """One full nightly pass — the scheduled run AND the boot catch-up share this: sync → daily
    re-plan → Suunto guides → rotated DB snapshot, with the outcome recorded in meta
    (sched:last_run / sched:last_ok / sched:fail_count) so /healthz and the catch-up can see it. SH-60:
    a database that cannot be written no longer ends the pass, and the failure is counted in the
    process too (`_SCHED_MEM`) because the stored count cannot be."""
    ok = False
    try:
        with _sync_lock:           # never overlap a "Sync now" / page-load pull
            res = run_sync()
        print(f"[scheduler] {kind} sync ok: {res.get('activities')}")
        ok = True
    except Exception as e:
        print(f"[scheduler] {kind} sync failed: {e}")
    recorded = False
    db = None
    try:
        db = connect_db()
        set_meta(db, "sched:last_run", _now_iso())
        if ok:
            set_meta(db, "sched:last_ok", _now_iso())
            set_meta(db, "sched:fail_count", "0")
        else:
            set_meta(db, "sched:fail_count", str(int(get_meta(db, "sched:fail_count", "0") or 0) + 1))
        db.commit()
        recorded = True
    except Exception as e:
        msg = f"[scheduler] {kind}: could not record the outcome — {e}"
        bad = db_unwritable()
        if bad:
            msg += f" (not writable: {', '.join(bad)}; restart the container — the entrypoint re-owns /data)"
        print(msg)
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
    if ok and recorded:
        _SCHED_MEM["fail_count"] = 0
    else:
        _SCHED_MEM["fail_count"] += 1
    # §6b — recompute against today even if the sync failed: advancing the plan's date and
    # §6e banking needs no fresh pull, so a flaky Runalyze night must not also freeze the plan.
    try:
        _daily_replan()
    except Exception as e:
        print(f"[scheduler] daily re-plan failed: {e}")
    # §TR — the re-plan has just replaced last night's forecast, so score what became settled
    # BEFORE the new road buries it. Idempotent and write-once; a failure here must never cost the
    # guides push or the backup.
    try:
        db = connect_db()
        try:
            added = track_record_scan(db)
        finally:
            db.close()
        if any(added.values()):
            print(f"[scheduler] track record: {added}")
    except Exception as e:
        print(f"[scheduler] track record scan failed: {e}")
    # §BEAT2 (0.62.0) — the music module banks the day's plays (Spotify forgets past fifty) and reads
    # the day's runs back song by song. Optional module, never raises; absent on the public mirror.
    if sh_music is not None:
        try:
            sh_music.nightly()
        except Exception as e:
            print(f"[scheduler] music nightly failed: {e}")
    # §SG — after the re-plan, keep the watch current: push the refreshed next-days sessions
    # as SuuntoPlus Guides. No-ops (skipped=True) when Suunto isn't connected; push_guides
    # never raises, but the belt-and-braces try keeps a converter surprise from killing the loop.
    try:
        db = connect_db()
        try:
            res = push_guides(db)
            if res.get("ok") and not res.get("skipped"):     # 0.56.1 — the System block reads this
                set_meta(db, "suunto:last_push", _now_iso()); db.commit()
        finally:
            db.close()
        if not res.get("skipped"):
            print(f"[scheduler] suunto guides push: {res.get('pushed', 0)} pushed"
                  + (f" — {res['error']}" if res.get("error") else ""))
    except Exception as e:
        print(f"[scheduler] suunto guides push failed: {e}")
    # §CG — same nightly mirror for the COROS training plan, after the Suunto push, in its own
    # try: no-ops (skipped=True) when COROS isn't connected; push_coros never raises.
    try:
        db = connect_db()
        try:
            res = push_coros(db)
            _coros_note_push(db, res)
            if res.get("ok") and not res.get("skipped"):
                set_meta(db, "coros:last_push", _now_iso()); db.commit()
        finally:
            db.close()
        if not res.get("skipped"):
            print(f"[scheduler] coros plan push: {res.get('pushed', 0)} days pushed"
                  + (f" — {res['error']}" if res.get("error") else ""))
    except Exception as e:
        print(f"[scheduler] coros plan push failed: {e}")
    if ok:
        try:
            _backup_rotate()
        except Exception as e:
            print(f"[scheduler] backup rotation failed: {e}")


def _sched_catchup_needed(db):
    """Boot check: is a nightly owed? True when no successful run is recorded, or the last success is
    older than SCHED_STALE_HOURS. 26 h, not 24: the nightly's own wall-clock jitter (a slow night, a
    restart inside the trigger minute) must not fire a duplicate pass on every boot."""
    last_ok = get_meta(db, "sched:last_ok")
    return (not last_ok) or _seconds_since(last_ok) > SCHED_STALE_HOURS * 3600


def _sched_fail_count(db):
    """Failures in a row: the larger of the stored count and this process's own (SH-60). After a
    restart the stored count speaks; while the database cannot be written, the process's does."""
    return max(int(get_meta(db, "sched:fail_count", "0") or 0), _SCHED_MEM["fail_count"])


def _scheduler_tick(kind="nightly"):
    """One scheduled wake (SH-60). Anything the pass lets escape is printed and counted here, so the
    daemon thread outlives a bad night; before this an unwritable database ended it at the first wake."""
    try:
        _nightly_job(kind)
    except Exception as e:
        _SCHED_MEM["fail_count"] += 1
        print(f"[scheduler] nightly pass raised: {e!r}")
        traceback.print_exc()


def _scheduler_loop(hhmm):
    while True:
        time.sleep(_seconds_until(hhmm))
        _scheduler_tick()
        time.sleep(61)  # step past the trigger minute before recomputing the next wait


def start_scheduler():
    """Start the nightly sync thread — only on a writable, tokened instance, and only once."""
    global _scheduler_started
    if _scheduler_started or READONLY or not config().runalyze_token:
        return
    if os.environ.get("SH_SCHEDULE", "1").lower() not in ("1", "true", "yes"):
        return
    # An UNSET compose pass-through (`- SH_SYNC_AT=${SH_SYNC_AT:-}`) arrives as an EMPTY string, not as
    # absent — so `.get(key, default)` would hand "" straight to `_seconds_until`, whose split(":")
    # raises inside the daemon thread and takes the whole nightly sync down silently. Blank or
    # malformed ⇒ fall back to the default and SAY SO, rather than dying quietly at 22:00.
    hhmm = (os.environ.get("SH_SYNC_AT") or "").strip() or SYNC_AT_DEFAULT
    try:
        _h, _m = (int(x) for x in hhmm.split(":"))
        if not (0 <= _h <= 23 and 0 <= _m <= 59):
            raise ValueError(hhmm)
    except (ValueError, TypeError):
        print(f"[scheduler] SH_SYNC_AT={hhmm!r} is not HH:MM — falling back to {SYNC_AT_DEFAULT}")
        hhmm = SYNC_AT_DEFAULT
    threading.Thread(target=_scheduler_loop, args=(hhmm,), daemon=True).start()
    _scheduler_started = True
    print(f"Sparing Horse → scheduled daily sync at {hhmm} {config().sync_tz.key}")
    # Boot catch-up (TECH-8): a container restart across the nightly minute used to skip the night
    # silently. If no successful run is recorded inside the shared stale threshold, run one pass now — in its own
    # thread, so boot never blocks on a Runalyze pull.
    try:
        db = connect_db()
        try:
            owed = _sched_catchup_needed(db)
        finally:
            db.close()
        if owed:
            print(f"[scheduler] no successful nightly in the last {SCHED_STALE_HOURS} h — "
                  "running a catch-up pass now")
            threading.Thread(target=_scheduler_tick, args=("catch-up",), daemon=True).start()
    except Exception as e:
        print(f"[scheduler] boot catch-up check failed: {e}")


# ── Self-test routes (private only — gated off the public container in _readonly_guard) ──
def _selftest_module():
    """Import the battery LAZILY (TECH-1). It lives in `sh_selftest.py` now, so a typo in a det can
    no longer take the web app and the nightly scheduler down at import time — it breaks the
    self-test, and nothing else. The alias is what makes the harness bind to THIS module object:
    `python SparingHorse.py` loads the app as `__main__`, and a bare `import SparingHorse` over
    there would load a SECOND copy of it, so every global the battery rebinds (READONLY, the
    tokens, `regenerate`) would land on an object this process never reads."""
    sys.modules.setdefault("SparingHorse", sys.modules[__name__])
    import sh_selftest
    return sh_selftest


_selftest_proc = None                  # {"proc", "out", "copy", "started", "cats"} while one runs
_selftest_proc_lock = threading.Lock()


def _selftest_spawn(cats, extra_args=()):
    """Run the battery as its OWN PROCESS against a snapshot of this instance's database (TECH-1).

    In-process, the battery rebound module globals (READONLY, the tokens, `regenerate`) for ~40 s,
    which is why every other request had to answer 503 meanwhile — the app's only self-inflicted
    downtime, and it was self-inflicted by its own test suite. A separate process cannot reach those
    globals at all, so the app keeps serving normally while a battery runs.

    The snapshot is VACUUM INTO, so the scenarios that read the host DB judge THIS instance's real
    data (its inventory, its shape, its card truth) without any of them being able to write to it.
    The child inherits the container's environment, so key-gated checks still test THIS box's keys."""
    st_path = str(Path(__file__).resolve().parent / "sh_selftest.py")
    tmp = Path(tempfile.mkdtemp(prefix="sh-selftest-"))
    # Only a SPAWNED child gets a reaper to clean up after it, so anything that raises between here
    # and a live process must take the snapshot with it — otherwise a failed start leaves a full copy
    # of the database sitting in /tmp until the box reboots.
    try:
        copy, out = tmp / "snapshot.db", tmp / "report.json"
        db = connect_db()
        try:
            db.execute("VACUUM INTO ?", (str(copy),))
        finally:
            db.close()
        argv = [sys.executable, st_path, "--db", str(copy), "--json", str(out)]
        if cats:
            argv += ["--only", ",".join(sorted(cats))]
        # `extra_args` exists for exactly one caller: det/selftest-subprocess passes --dry-run so it
        # can exercise this whole path — real snapshot, real process, real argv — for the cost of one
        # spawn instead of a nested battery (which would contain that det, and recurse).
        argv += list(extra_args)
        proc = subprocess.Popen(argv, cwd=str(Path(st_path).parent), env=dict(os.environ),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return {"proc": proc, "out": out, "tmp": tmp, "started": _now_iso(), "cats": sorted(cats or [])}


def _selftest_reap(handle):
    """Wait for the child, persist its report to the LIVE db, and clear the temp snapshot."""
    global _selftest_proc
    try:
        tail = (handle["proc"].communicate()[0] or "")[-4000:]
        report = None
        if handle["out"].exists():
            report = json.loads(handle["out"].read_text(encoding="utf-8"))
        if report is None:                      # the child died before writing a report
            report = {"created_at": _now_iso(), "source": "server", "env": {"llm": llm_available(),
                      "readonly": READONLY},
                      "summary": {"passed": 0, "failed": 1, "skipped": 0, "needs_human": 0, "total": 1},
                      "scenarios": [{"category": "error", "id": "subprocess", "desc": "the battery "
                                     "process died before writing a report", "passed": False,
                                     "error": tail or f"exit {handle['proc'].returncode}"}]}
        if report.get("source") == "dry-run":
            # det/selftest-subprocess drives this path with a child that runs no scenarios. Saving it
            # would file an all-zero run against a real database every time the battery runs inline.
            report["id"] = None
        else:
            with app.app_context():
                db = get_db()
                report["id"] = _selftest_module().save_selftest_run(db, report)
    except Exception as e:                      # never let the reaper thread die silently
        print(f"[selftest] reaping the battery failed: {e}")
    finally:
        shutil.rmtree(handle["tmp"], ignore_errors=True)
        with _selftest_proc_lock:
            # ONLY if it is still ours: a battery started in the window between this child exiting
            # and this line would otherwise have its handle cleared out from under it, and the next
            # start would be waved through instead of answering 409.
            if _selftest_proc is handle:
                _selftest_proc = None


@app.post("/api/selftest/run")
def api_selftest_run():
    """Start a battery. Answers immediately — poll /api/selftest/status, then read the saved run."""
    global _selftest_proc
    cats = request.args.get("only")
    with _selftest_proc_lock:
        if _selftest_proc and _selftest_proc["proc"].poll() is None:
            return jsonify(ok=False, error="a self-test battery is already running",
                           started=_selftest_proc["started"]), 409
        try:
            _selftest_proc = _selftest_spawn(set(cats.split(",")) if cats else None)
        except Exception as e:
            return jsonify(ok=False, error=f"could not start the battery: {e}"), 500
        handle = _selftest_proc
    threading.Thread(target=_selftest_reap, args=(handle,), daemon=True).start()
    return jsonify(ok=True, running=True, started=handle["started"]), 202


@app.get("/api/selftest/status")
def api_selftest_status():
    """Is a battery running, and what was the last saved run? The page polls this."""
    with _selftest_proc_lock:
        h = _selftest_proc
        running = bool(h and h["proc"].poll() is None)
        started = h["started"] if h else None
    row = get_db().execute("SELECT id, created_at, passed, failed, skipped, needs_human "
                           "FROM selftest_runs ORDER BY id DESC LIMIT 1").fetchone()
    return jsonify(ok=True, running=running, started=started,
                   last=dict(row) if row else None)


@app.get("/api/selftest")
def api_selftest_get():
    db = get_db()
    if request.args.get("list"):
        rows = db.execute(
            "SELECT id, created_at, source, passed, failed, skipped, needs_human, llm "
            "FROM selftest_runs ORDER BY id DESC LIMIT 50").fetchall()
        return jsonify([dict(r) for r in rows])
    rid = request.args.get("id")
    row = (db.execute("SELECT report FROM selftest_runs WHERE id=?", (rid,)).fetchone() if rid
           else db.execute("SELECT report FROM selftest_runs ORDER BY id DESC LIMIT 1").fetchone())
    if not row:
        return jsonify(ok=False, error="no self-test runs yet — POST /api/selftest/run"), 404
    if request.args.get("text"):
        return app.response_class(_selftest_module()._selftest_text(json.loads(row["report"])),
                                  mimetype="text/plain")
    return app.response_class(row["report"], mimetype="application/json")


@app.post("/api/selftest/client")
def api_selftest_client():
    """Store browser self-check results (the client harness POSTs here) as a run row."""
    db = get_db()
    results = body().get("scenarios", [])
    for r in results:                       # normalise shape from the client
        r.setdefault("category", "client"); r.setdefault("needs_human", False)
        r.setdefault("skipped", False); r.setdefault("passed", None)
    st = _selftest_module()
    report = st._selftest_report(results, "client")
    report["env"]["ua"] = request.headers.get("User-Agent", "")
    report["id"] = st.save_selftest_run(db, report)
    return jsonify(report)


@app.get("/selftest")
def selftest_page():
    return html_page(SELFTEST_HTML)


# The browser self-check page (private). Drives the real §6c endpoints in a real browser — where
# the key lives on the NAS — and asserts each payload is render-ready (sandbox DOM render, no
# side-effects: only non-persisting endpoints). Results POST to /api/selftest/client and join the
# same run history; a button also triggers the in-process server battery. The whole point is to
# capture verbatim, machine-readable evidence so correctness is judged from the report.
SELFTEST_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sparing Horse — self-test</title>
<style>
  body{background:#141210;color:#ece7df;font:14px/1.5 system-ui,sans-serif;margin:0;padding:24px;max-width:1000px}
  h1{font-size:20px;margin:0 0 4px} .sub{color:#9a8f80;margin:0 0 18px;font-size:13px}
  button{background:#c8008f;color:#fff;border:0;border-radius:8px;padding:8px 14px;font-size:13px;cursor:pointer;margin-right:8px}
  button.ghost{background:#2a251f;color:#ece7df}
  table{border-collapse:collapse;width:100%;margin-top:14px;font-size:13px}
  th,td{text-align:left;padding:7px 10px;border-bottom:1px solid #2a251f;vertical-align:top}
  th{color:#9a8f80;font-weight:600}
  .tag{font:600 11px/1 ui-monospace,monospace;padding:3px 6px;border-radius:5px;white-space:nowrap}
  .PASS{background:#1e3a23;color:#7fd093} .FAIL{background:#46211f;color:#ef8a7e}
  .SKIP{background:#2a251f;color:#9a8f80} .INFO{background:#21303f;color:#7eb6ef}
  .flag{color:#e3b34e} pre{margin:4px 0 0;white-space:pre-wrap;word-break:break-word;color:#b9ad9d;font-size:12px}
  .sumline{font:600 14px/1.6 ui-monospace,monospace;margin:12px 0}
  code{background:#2a251f;padding:2px 6px;border-radius:5px;font-size:12px}
  a{color:#f2a27e}   /* 0.56.1: the dark page needs a lighter link than the button's fill */
</style></head><body><main>
<h1>Sparing Horse — self-test</h1>
<p class="sub">Private diagnostics. The <b>browser self-check</b> drives the live §6c endpoints here (real key on the NAS) and stores results; the <b>server battery</b> runs the in-process scenarios. Both land in <code>/api/selftest</code>.</p>
<div>
  <button id="run">Run browser self-check</button>
  <button id="server" class="ghost">Run server battery</button>
  <button id="json" class="ghost">Open latest JSON</button>
</div>
<div id="sum" class="sumline"></div>
<table id="tbl"><thead><tr><th>Result</th><th>Scenario</th><th>Detail</th></tr></thead><tbody></tbody></table>
<script>
const $=s=>document.querySelector(s), tb=$("#tbl tbody");
const TAG={true:"PASS",false:"FAIL",null:"INFO"};
// Every scenario field goes through esc() before innerHTML — the page only ever renders its own
// constants and the fresh server report, but a raw sink is a raw sink (0.27.0 hygiene, log §70).
const esc=s=>String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function row(r){
  const tag = r.skipped?"SKIP":TAG[r.passed];
  const detail = r.error ? ("error: "+r.error)
    : (r.output!=null ? JSON.stringify(r.output,null,1) : (r.note||r.got!=null?JSON.stringify(r.got):""));
  const tr=document.createElement("tr");
  tr.innerHTML=`<td><span class="tag ${tag}">${tag}</span>${r.needs_human?' <span class="flag" title="captured for human/AI judgment">⚑</span>':''}</td>
    <td><b>${esc(r.category)}/${esc(r.id)}</b><div class="sub">${esc(r.desc||"")}</div></td>
    <td><pre>${esc(detail||"")}</pre></td>`;
  tb.appendChild(tr);
}
function summarise(s){
  $("#sum").innerHTML=`${s.passed}/${s.total} PASS · ${s.failed} FAIL · ${s.skipped} skipped · ${s.needs_human} need-human-eyes ⚑`;
}
// Render a payload into a detached node and assert expected structure — no side effects.
function sandbox(html){ const d=document.createElement("div"); d.innerHTML=html; return d; }
function t(){ return performance.now(); }
function classify(status, j){
  // a missing key surfaces as 502 / "not configured" — that's a SKIP, not a FAIL.
  const noKey = status===502 || (j && j.ok===false && /not configured|ANTHROPIC/i.test(j.error||""));
  return noKey ? "skip" : null;
}
async function chatProbe(){
  const t0=t();
  const res=await fetch("/api/adjustment/propose",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({text:"my knee's a bit sore, let me ease off a few days"})});
  const j=await res.json(); const ms=Math.round(t()-t0);
  if(classify(res.status,j)) return {category:"client",id:"chat-render",desc:"propose → render-ready reply",skipped:true,note:"no key",ms};
  const okData = j.ok && ["log","adjust"].includes(j.kind);
  const node = sandbox(`<div class="adjreply">${(j.reply||"").replace(/</g,"&lt;")}</div>`);
  const rendered = !!node.querySelector(".adjreply") && (j.reply||"").length>0;
  return {category:"client",id:"chat-render",desc:"propose → reply renders (kind + non-empty reply)",
    passed:okData&&rendered,needs_human:true,ms,
    output:{kind:j.kind,multiplier:j.directive&&j.directive.volume_multiplier,medical:j.directive&&j.directive.medical_flag,reply:j.reply}};
}
async function objProbe(){
  const t0=t();
  const res=await fetch("/api/objectives/parse",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({text:"sub-4 marathon in Berlin in late September"})});
  const j=await res.json(); const ms=Math.round(t()-t0);
  if(classify(res.status,j)) return {category:"client",id:"objective-render",desc:"parse → render-ready",skipped:true,note:"no key",ms};
  const ok = j.ok && !!j.type;
  return {category:"client",id:"objective-render",desc:"NL goal parses to structured fields",
    passed:ok,needs_human:true,ms,output:{type:j.type,priority:j.priority,date:j.date,target:j.target,confident:j.confident}};
}
async function explainProbe(){
  const t0=t();
  const res=await fetch("/api/plan/explain",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
  const j=await res.json(); const ms=Math.round(t()-t0);
  if(classify(res.status,j)) return {category:"client",id:"explain-render",desc:"explain → render-ready",skipped:true,note:"no key",ms};
  if(!j.ok && /no plan/i.test(j.error||"")) return {category:"client",id:"explain-render",desc:"plan explanation",skipped:true,note:"no plan yet",ms};
  const ok = j.ok && !!j.headline && Array.isArray(j.points) && j.points.length>0;
  return {category:"client",id:"explain-render",desc:"plan explanation renders (headline + bullets)",
    passed:ok,needs_human:true,ms,output:{headline:j.headline,points:j.points,change_note:j.change_note}};
}
async function readyProbe(){
  const t0=t();
  const res=await fetch("/api/readiness"); const j=await res.json(); const ms=Math.round(t()-t0);
  // The verdict lives at j.assessment.verdict and always has (today_readiness returns
  // {date, assessment, session}). This probe read j.verdict / j.readiness.verdict — neither of which
  // the endpoint has ever returned — so it reported FAIL with an empty output from the day it was
  // written (2026-06-19) until I ran the browser check and read the report. A manual harness
  // nobody re-runs is a test that rots in silence; det/client-probe now pins both ends of this.
  const a=j.assessment||{};
  const verdict=a.verdict||j.verdict||(j.readiness&&j.readiness.verdict);
  const ok=["green","amber","red"].includes(verdict);
  const node=sandbox(`<span class="tag ${ok?'PASS':'FAIL'}">${verdict||"?"}</span>`);
  return {category:"client",id:"readiness-render",desc:"readiness verdict renders (green/amber/red)",
    passed:ok&&!!node.querySelector(".tag"),ms,output:{verdict}};
}
async function runClient(){
  tb.innerHTML=""; $("#sum").textContent="running…";
  const probes=[chatProbe,objProbe,explainProbe,readyProbe]; const scenarios=[];
  for(const p of probes){ try{ scenarios.push(await p()); }catch(e){ scenarios.push({category:"client",id:p.name,desc:"probe threw",passed:false,error:String(e)}); } }
  scenarios.forEach(row);
  const res=await fetch("/api/selftest/client",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({scenarios})});
  const stored=await res.json(); summarise(stored.summary);
  $("#sum").innerHTML+=` · saved run <code>#${stored.id}</code> · <a href="/api/selftest?id=${stored.id}">JSON</a>`;
}
async function runServer(){
  // The battery runs as its own PROCESS now (TECH-1), so this starts it and polls instead of
  // holding a 40-second request open — and the app keeps serving normally while it runs.
  tb.innerHTML=""; $("#sum").textContent="starting server battery…";
  const start=await fetch("/api/selftest/run",{method:"POST"});
  if(start.status===409){ const e=await start.json();
    $("#sum").textContent=`a battery is already running (started ${e.started||"just now"}) — waiting for it…`; }
  else if(!start.ok){ const e=await start.json().catch(()=>({}));
    $("#sum").textContent=`could not start the battery: ${e.error||start.status}`; return; }
  const before=(await (await fetch("/api/selftest/status")).json()).last;
  for(let i=0;i<300;i++){
    await new Promise(r=>setTimeout(r,2000));
    const st=await (await fetch("/api/selftest/status")).json();
    $("#sum").textContent=`running server battery… ${2*(i+1)}s`;
    if(!st.running && st.last && (!before || st.last.id!==before.id)){
      const rep=await (await fetch(`/api/selftest?id=${st.last.id}`)).json();
      rep.scenarios.forEach(row); summarise(rep.summary);
      $("#sum").innerHTML+=` · saved run <code>#${st.last.id}</code> · <a href="/api/selftest?id=${st.last.id}">JSON</a> · <a href="/api/selftest?id=${st.last.id}&text=1">text</a>`;
      return;
    }
  }
  $("#sum").textContent="the battery is taking longer than 10 minutes — check /api/selftest";
}
$("#run").addEventListener("click",runClient);
$("#server").addEventListener("click",runServer);
$("#json").addEventListener("click",()=>location.href="/api/selftest");
runClient();
</script></main></body></html>"""


# ── Synthetic seed (local test instance / demo mode) ─────────────────────────
# A deterministic, TOKEN-FREE fixture: generate a believable ~24-week running history into
# `activities`, then derive the daily shape series with the engine's OWN reconstruction
# (reconstruct_history) so every downstream view — tiles, fitness/fatigue chart, projector,
# drift, effort — agrees because they all read the same numbers. Lets a local PRIVATE instance
# render fully populated with NO RUNALYZE_TOKEN, so real UI flows (open→close→reopen dialogs,
# re-plan, drill-downs) can be exercised end-to-end — the gap an isolated CSS harness can't
# cover. Doubles as an open-source demo: `python SparingHorse.py seed` then run with SH_DB
# pointed at the seeded file. Synthetic data only — no personal/real numbers.
def seed_synthetic_db(db, weeks=24, end=None, seed=42, with_objective=True, past_race=False,
                      cold=False, demo=False):
    import random
    rnd = random.Random(seed)
    today = _date(end) if end else datetime.now().date()
    # wipe the tables we own so re-seeding an existing file is idempotent
    for t in ("activities", "shape_snapshots", "objectives", "health_markers", "plans",
              "readiness", "session_log", "ignored_activities", "adjustments", "trackcache"):
        db.execute(f"DELETE FROM {t}")
    db.execute("DELETE FROM meta WHERE key IN ('last_sync', 'rebase_start')")

    if cold:
        # §FT5 — the cold-start fixture, exactly the spec's "any runner" intake: ONE hard 10k
        # (with HR fields, no per-run vo2max — the corpus EWMA must stay empty) + one objective +
        # NO snapshots, NO history. generate_plan must seed itself from the intake alone.
        d = (today - timedelta(days=1)).isoformat()
        db.execute("INSERT INTO activities(id,date,date_time,sport,sport_id,distance,duration,"
                   "elapsed_time,hr_avg,hr_max,trimp,raw,synced_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (1, d, d + "T09:00:00+00:00", "Running", RUNNING_SPORT, 10.05, 3000.0, 3010.0,
                    172, 184, 95.0, json.dumps({"id": 1, "distance": 10.05, "duration": 3000.0,
                                                "hr_avg": 172, "hr_max": 184}), _now_iso()))
        db.execute("INSERT INTO objectives(type,label,date,target,priority,status,created_at) "
                   "VALUES('marathon','Cold-Start Marathon',?,'finish','A','upcoming',?)",
                   ((today + timedelta(weeks=20)).isoformat(), _now_iso()))
        set_meta(db, "last_sync", _now_iso())
        set_meta(db, "synthetic_seed", "1")
        db.commit()
        plan = regenerate(db)
        return {"activities": 1, "snapshots": 0, "plan_ok": bool(plan and plan.get("ok")),
                "from": d, "to": d}

    # last run lands yesterday, so 'today' is a fresh planning day
    last_day = today - timedelta(days=1)
    start_monday = (last_day - timedelta(days=last_day.weekday())
                    - timedelta(weeks=weeks - 1))
    # per-zone fixture knobs: pace (sec/km), avg HR, spread from avg→max HR, tile title
    ZONES = {
        "easy":      {"pace": 375, "hr": 136, "spread": 14, "title": "Easy run"},
        "threshold": {"pace": 295, "hr": 166, "spread": 16, "title": "Threshold"},
        "long":      {"pace": 390, "hr": 146, "spread": 18, "title": "Long run"},
    }
    # §DEMO — the demo athlete runs a FULL marathon build; the shared CI fixture does not, and must
    # not: ten goldens and a dozen dets are pinned to its every number. Two things only `demo=True`
    # carries, both of them things the dashboard READS and the fixture never had:
    #  · VOLUME. At base 32 the longest run of the entire block is 15.8 km — just under
    #    DURABILITY_MIN_KM — so the durability card was permanently empty. The one card whose whole
    #    subject is the long run had no long run to read. Base 45 puts 14 of them over the floor.
    #  · THE REST OF THE RUNALYZE PAYLOAD. `raw` held only what the planner consumes, so every
    #    display fed from the other fields came up blank or flat: no decoupling (durability), no
    #    temperature (the §EF weather panel), no feel, and a pace identical in week 24 to week 1 —
    #    24 weeks of building that efficiency drew as a dead-flat line (r = -0.004).
    base_km, aid = (45.0 if demo else 32.0), 0
    DEMO_DECOUP_BASE    = 780.0   # decoupling for a 16 km run in week 0 (Runalyze-raw ≈ %×100 ⇒ 7.8%)
    DEMO_DECOUP_GAIN    = 480.0   # …falling this far by the last week — the adaptation the card reads
    DEMO_DECOUP_PER_KM  = 18.0    # …and rising with distance, per §3.3's own caveat (longer ⇒ more fade)
    DEMO_ECON_GAIN      = 0.05    # 5% faster at the same HR by the end of the build (the §EF trend)
    for w in range(weeks):
        wk_monday = start_monday + timedelta(weeks=w)
        ramp = 1.0 + 0.55 * (w / max(1, weeks - 1))     # ~+55% volume by the end
        down = 0.7 if (w % 4 == 3) else 1.0             # cut-back every 4th week
        week_km = base_km * ramp * down
        long_km = week_km * 0.32
        quality_km = week_km * 0.18
        easy_km = (week_km - long_km - quality_km) / 3
        # Tue easy, Wed quality, Thu easy, Sat easy, Sun long (production Monday-anchors too)
        for dow, zone, km in [(1, "easy", easy_km), (2, "threshold", quality_km),
                              (3, "easy", easy_km), (5, "easy", easy_km),
                              (6, "long", long_km)]:
            day = wk_monday + timedelta(days=dow)
            if day > last_day:                          # don't seed past yesterday
                continue
            km = max(3.0, round(km + rnd.uniform(-0.6, 0.6), 1))
            z = ZONES[zone]
            prog = w / max(1, weeks - 1)                 # 0 in the first week, 1 in the last
            dur = int(km * z["pace"] * (1.0 - DEMO_ECON_GAIN * prog if demo else 1.0))
            hr_avg = z["hr"] + rnd.randint(-4, 4)
            hr_max = hr_avg + z["spread"] + rnd.randint(0, 6)
            aid += 1
            extra = {}
            if demo:
                # Decoupling — economy fade over the run, the §3.3 durability read's raw material.
                # It RISES with distance and FALLS as the athlete adapts, which is exactly the
                # confound that card spends three caveats on: the demo's long runs get longer AND
                # decouple less, so the chart shows the two moving against each other on real axes.
                # ×100 values with no created_at: decoupling_pct() reads them by value
                extra["aerobic_decoupling_pace"] = round(max(
                    120.0, DEMO_DECOUP_BASE - DEMO_DECOUP_GAIN * prog
                    + DEMO_DECOUP_PER_KM * (km - DURABILITY_MIN_KM) + rnd.uniform(-22, 22)), 1)
                # A seasonal temperature, so §EF's weather panel has weather in it. Plotted BESIDE
                # efficiency and never subtracted from it — which is only a visible discipline if
                # there is a temperature series to not subtract.
                doy = day.timetuple().tm_yday
                extra["temperature"] = round(12.0 + 11.0 * math.sin(2 * math.pi * (doy - 110) / 365.0)
                                             + rnd.uniform(-2.0, 2.0), 1)
                # Runalyze's 1–5 subjective feel, worst→best: mostly fine, a notch down on long days.
                extra["subjective_feeling"] = max(1, min(5, (3 if zone == "long" else 4)
                                                         + rnd.choice([-1, 0, 0, 1])))
            # per-run effective VO2max (what /api/vo2max charts as the VO2max tile sparkline) — a
            # rising baseline ~46→54 tracking the build, with a small zone bump (quality reads higher)
            # and mild run-to-run noise. use_vo2max gates it on, matching Runalyze's per-activity field.
            run_vo2 = round(46.0 + 8.0 * prog
                            + {"easy": 0.0, "threshold": 1.5, "long": 0.5}[zone]
                            + rnd.uniform(-0.8, 0.8), 1)
            upsert_activity(db, {
                "id": aid, "date_time": f"{day.isoformat()}T18:30:00", "title": z["title"],
                "sport": {"id": 1, "name": RUNNING_SPORT},
                "distance": km, "duration": dur, "elapsed_time": dur + rnd.randint(20, 90),
                "hr_avg": hr_avg, "hr_max": hr_max, "trimp": est_trimp(dur / 60.0, zone),
                "cadence": rnd.randint(168, 176), "elevation_up": round(km * 6),
                "vo2max": run_vo2, "use_vo2max": True,
                "source": "synthetic", **extra,
            })
    race_day = today - timedelta(days=5)
    if past_race:   # §6s — the race itself (5 days ago), so the settled scorecard can reckon the result
        aid += 1
        upsert_activity(db, {
            "id": aid, "date_time": f"{race_day.isoformat()}T09:00:00", "title": "Demo Marathon",
            "sport": {"id": 1, "name": RUNNING_SPORT}, "distance": 42.2,
            "duration": 13920, "elapsed_time": 13950,    # 3:52:00 finish (goal was 3:45)
            "hr_avg": 168, "hr_max": 182, "trimp": est_trimp(13920 / 60.0, "marathon"),
            "cadence": 172, "elevation_up": 120,
            "vo2max": 54.0, "use_vo2max": True,
            "source": "synthetic",
        })
    if demo:
        # SH-96 — the demo athlete's PAST: two earlier marathon builds behind this block, so the
        # SH-94 durability card has earlier builds to compare against. Own random stream, ids
        # continuing from this block's last — the 24 weeks above stay byte-identical.
        aid = _demo_past_builds(db, today, start_monday, aid, seed)
    db.commit()

    # derive the shape time-series with the engine's OWN reconstruction (no token needed),
    # plus a gentle effective-VO2max trend that tracks CTL growth (~46→~54)
    hist = reconstruct_history(db, end=last_day.isoformat())
    max_ctl = max((h["ctl"] for h in hist), default=1.0) or 1.0
    prev_vo2 = None
    for h in hist:
        ctl = h["ctl"]
        vo2 = round(46.0 + 8.0 * (ctl / max_ctl), 1)
        prog = None if prev_vo2 is None else round(vo2 - prev_vo2, 2)
        prev_vo2 = vo2
        upsert_shape_snapshot(db, h["date"], effective_vo2max=vo2, effective_vo2max_progress=prog,
                              fitness=ctl, fatigue=h["atl"], performance=h["tsb"],
                              fitness_pct=round(100 * ctl / max_ctl, 1), acwr=h["acwr"])
    db.commit()

    # one upcoming A-race ~16 weeks out + a B tune-up — gives the periodizer a real runway.
    # with_objective=False leaves the instance race-less AND plan-less (history only) — the genuine
    # first-run "pulled data, not yet planned" state, used to exercise the first-run step-③ CTA.
    if past_race:
        # §6s — reproduce the POST-race state: a founding plan was built while the race was ahead (it
        # recorded the projection), then the race ran and the engine dropped it. Build that founding plan
        # with the race in the future, then move BOTH the objective and the plan's recorded race date
        # back to 5 days ago — exactly the history the scorecard reckons from. The final regenerate below
        # then adds today's race-less maintenance plan as `current`, like the real nightly replan would.
        db.execute("INSERT INTO objectives (type,label,date,target,priority,status,created_at) "
                   "VALUES (?,?,?,?,?,?,?)",
                   ("marathon", "Demo Marathon", (today + timedelta(weeks=10)).isoformat(),
                    "3:45", "A", "upcoming", _now_iso()))
        regenerate(db)                                    # founding plan: objective + projected_ctl on file
        db.execute("UPDATE objectives SET date=? WHERE label='Demo Marathon'", (race_day.isoformat(),))
        prow = db.execute("SELECT id, plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
        pj = json.loads(prow["plan"])
        if pj.get("objective"):
            pj["objective"]["date"] = race_day.isoformat()
        # make the founding projection believable vs what was actually arrived (a small ~2-CTL shortfall),
        # so the demo reckoning reads "landed just short" rather than off the engine's re-base artifact.
        rd_ctl = None
        for h in reconstruct_history(db, end=race_day.isoformat()):
            rd_ctl = h["ctl"]
        if pj.get("feasibility") and rd_ctl:
            pj["feasibility"]["projected_ctl"] = round(rd_ctl + 2)
        db.execute("UPDATE plans SET plan=? WHERE id=?", (json.dumps(pj), prow["id"]))
        db.commit()
    elif with_objective:
        for typ, label, wks, target, pri in [("marathon", "Demo Marathon", 16, "3:45", "A"),
                                             ("10k", "Tune-up 10k", 7, "42:00", "B")]:
            db.execute("INSERT INTO objectives (type,label,date,target,priority,status,created_at) "
                       "VALUES (?,?,?,?,?,?,?)",
                       (typ, label, (today + timedelta(weeks=wks)).isoformat(),
                        target, pri, "upcoming", _now_iso()))

    # a few synthetic health markers across the build (improving metabolic trend)
    for wago, tg, hdl, wt in [(20, 150, 48, 74.0), (12, 132, 52, 73.2), (4, 116, 56, 72.5)]:
        d = (today - timedelta(weeks=wago)).isoformat()
        for marker, val in (("triglycerides", tg), ("hdl", hdl), ("weight", wt)):
            db.execute("INSERT OR REPLACE INTO health_markers (marker,date,value,source,note) "
                       "VALUES (?,?,?,?,?)", (marker, d, val, "manual", None))

    # a couple of recent readiness check-ins + a session reflection (so those panels aren't bare)
    for dago, en, sl in [(1, "good", "good"), (2, "ok", "ok")]:
        db.execute("INSERT OR REPLACE INTO readiness (date,energy,sleep,stop_symptom,note,created_at) "
                   "VALUES (?,?,?,?,?,?)",
                   ((today - timedelta(days=dago)).isoformat(), en, sl, 0, None, _now_iso()))
    db.execute("INSERT OR REPLACE INTO session_log (date,note,created_at) VALUES (?,?,?)",
               (last_day.isoformat(), "Felt strong, legs came around after 3k.", _now_iso()))

    set_meta(db, "last_sync", _now_iso())
    set_meta(db, "synthetic_seed", "1")   # marks this DB as a throwaway seed → the `seed` guard
    db.commit()                           # may re-wipe it, but refuses any DB without this marker

    # generate + persist an initial plan so the instance opens fully populated (a configured
    # instance has a stored plan from the nightly replan; the dashboard's GET /api/plan reads it).
    # With no objective there is deliberately no plan — that's the state being reproduced.
    # the fixture's own plan is built for the fixture's day, not the process's
    plan = regenerate(db, today=today) if (with_objective or past_race) else None
    return {"activities": aid, "snapshots": len(hist), "plan_ok": bool(plan and plan.get("ok")),
            "from": start_monday.isoformat(), "to": last_day.isoformat()}


def _demo_past_builds(db, today, first_monday, aid, seed):
    """§DEMO/SH-96 — the demo athlete's PAST: two earlier marathon builds behind the current block,
    so the SH-94 durability card's compare-with-earlier-builds has two chips to draw (without them
    the demo held no `race_result` activity at all, and the card showed only "… · now").

    Called from seed_synthetic_db ONLY on demo=True, after the current block's loop, drawing from
    its OWN random stream (seed + 1) — the current block's 24 weeks stay byte-identical, and the
    past's activity ids continue from the block's last. The history is CONTINUOUS from the week of
    build 1's start to the week before first_monday (build → 2 recovery weeks → base weeks → the
    next build), so CTL and the charts have no hole to fall into. Same weekday layout, zones and
    payload shape as the current block. Returns the last activity id used."""
    import random
    rnd = random.Random(seed + 1)
    DEMO_PAST_R1_BACK_W = 104       # the older race, this many weeks before the demo A race
    DEMO_PAST_R2_BACK_W = 52        # the newer one — and the demo's marathon PB
    DEMO_PAST_BUILD_WEEKS = 20      # each build: the weeks ending ON its race (the card's own window)
    DEMO_PAST_VOL0_KM = 40.0        # build volume ramps from here …
    DEMO_PAST_VOL_PEAK_KM = 70.0    # … to here, a cut-back every 4th week
    DEMO_PAST_LONG0_KM = 16.0       # the long run ramps from ~16 km …
    DEMO_PAST_LONG_PEAK_KM = 32.0   # … to this peak 3 weeks out, then a 2-week taper
    DEMO_PAST_REC_KM = (20.0, 25.0)     # the two post-race recovery weeks …
    DEMO_PAST_BASE_KM = 37.0            # … then base weeks at ~35–40 km (long runs ≤ 16 km)
    # Decoupling on a build's runs ≥ 16 km: b0 % at 18 km plus this slope per km beyond, stored ×100
    # like the current block's (no created_at → decoupling_pct reads it by magnitude). b0 3.5 ⇒ a
    # ~24 km 5 % horizon on build 1, 2.0 ⇒ ~30 km on build 2 — the newer build IS the more durable
    # one; that improvement is the story the compare view tells.
    DEMO_PAST_DECOUP_B0 = (3.5, 2.0)
    DEMO_PAST_DECOUP_PER_KM = 0.25
    DEMO_PAST_RACE_RESULTS = (("3:58:00", 164, 11.5),   # build 1: finish, hr_avg, race decoupling %
                              ("3:44:00", 166, 7.0))    # build 2 — the PB
    ZONES = {   # the current block's own table (seed_synthetic_db above) — the same athlete earlier
        "easy":      {"pace": 375, "hr": 136, "spread": 14, "title": "Easy run"},
        "threshold": {"pace": 295, "hr": 166, "spread": 16, "title": "Threshold"},
        "long":      {"pace": 390, "hr": 146, "spread": 18, "title": "Long run"},
    }

    a_date = today + timedelta(weeks=16)                 # the demo A race (this block's objective)
    def _sunday(d):
        return d + timedelta(days=(6 - d.weekday()))     # … moved to its week's Sunday
    races = [_sunday(a_date - timedelta(weeks=DEMO_PAST_R1_BACK_W)),
             _sunday(a_date - timedelta(weeks=DEMO_PAST_R2_BACK_W))]
    # build b = the DEMO_PAST_BUILD_WEEKS Mondays ending on its race's week (race day replaces that
    # Sunday's long run); one plain week ahead of build 1 lands the history's first day on a Monday
    build_monday = [r - timedelta(days=6, weeks=DEMO_PAST_BUILD_WEEKS - 1) for r in races]
    hist_start = build_monday[0] - timedelta(weeks=1)
    hist_span = max(1, (first_monday - hist_start).days)

    def _vo2(day, zone):
        # the past athlete's per-run vo2max: a touch under the current block's 46→54, rising across
        # the two years (~44→50) with the same zone bump and noise
        prog = (day - hist_start).days / hist_span
        return round(44.0 + 6.0 * prog + {"easy": 0.0, "threshold": 1.5, "long": 0.5}[zone]
                     + rnd.uniform(-0.8, 0.8), 1)

    def _extras(day, km, zone, bidx):
        # the demo payload fields the cards read — decoupling (the §3.3 durability read), a seasonal
        # temperature (§EF's weather panel), the 1–5 subjective feel — same shape as the block's
        extra = {}
        if bidx is not None and km >= 16.0:
            # the build's long runs carry the card's signal: pct = b0 + slope × (km − 18)
            extra["aerobic_decoupling_pace"] = round(max(0.8, DEMO_PAST_DECOUP_B0[bidx]
                + DEMO_PAST_DECOUP_PER_KM * (km - 18.0) + rnd.uniform(-0.3, 0.3)) * 100.0, 1)
        else:
            # shorter and non-build runs: the current block's own formula, mid-adaptation
            extra["aerobic_decoupling_pace"] = round(max(120.0, 780.0 - 480.0 * 0.5
                + 18.0 * (km - DURABILITY_MIN_KM) + rnd.uniform(-22, 22)), 1)
        doy = day.timetuple().tm_yday
        extra["temperature"] = round(12.0 + 11.0 * math.sin(2 * math.pi * (doy - 110) / 365.0)
                                     + rnd.uniform(-2.0, 2.0), 1)
        extra["subjective_feeling"] = max(1, min(5, (3 if zone == "long" else 4)
                                                 + rnd.choice([-1, 0, 0, 1])))
        return extra

    monday = hist_start
    while monday < first_monday:
        bidx = wi = None                                  # which build, which of its 20 weeks
        for b, m0 in enumerate(build_monday):
            if m0 <= monday < m0 + timedelta(weeks=DEMO_PAST_BUILD_WEEKS):
                bidx, wi = b, (monday - m0).days // 7
        rec_wi = next((k for r in races                       # a post-race recovery week?
                       for k, m in enumerate((r + timedelta(days=1), r + timedelta(days=8)))
                       if monday == m), None)
        if bidx is not None:
            ramp = DEMO_PAST_VOL0_KM + (DEMO_PAST_VOL_PEAK_KM - DEMO_PAST_VOL0_KM) \
                * (wi / (DEMO_PAST_BUILD_WEEKS - 1))
            down = 0.7 if wi % 4 == 3 else 1.0                 # a cut-back every 4th week
            taper = {17: 0.6, 18: 0.45, 19: 0.3}.get(wi, 1.0)    # the 2-week taper + a light race week
            week_km = ramp * down * taper
            if wi == DEMO_PAST_BUILD_WEEKS - 1:                # race week: light weekdays, …
                long_km, quality_km = 0.0, 0.0                 # … the race IS Sunday's long run
            elif wi >= 16:
                long_km = {16: DEMO_PAST_LONG_PEAK_KM, 17: 14.0, 18: 10.0}[wi]
                quality_km = week_km * 0.18
            else:
                long_km = (DEMO_PAST_LONG0_KM + (DEMO_PAST_LONG_PEAK_KM - DEMO_PAST_LONG0_KM)
                           * (wi / 16.0)) * down
                quality_km = week_km * 0.18
        elif rec_wi is not None:
            week_km, long_km, quality_km = DEMO_PAST_REC_KM[rec_wi], 10.0, 0.0
        else:                                                  # base between builds
            week_km = DEMO_PAST_BASE_KM + rnd.uniform(-2.0, 2.0)
            long_km, quality_km = 15.0, week_km * 0.18
        race_week = bidx is not None and wi == DEMO_PAST_BUILD_WEEKS - 1
        slots = [(1, "easy"), (2, "easy" if (rec_wi is not None or race_week) else "threshold"),
                 (3, "easy"), (5, "easy")]
        if not race_week:
            slots.append((6, "long"))
        n_easy = sum(1 for _, z in slots if z == "easy")     # the easy slots share what quality + long leave
        per = (week_km - long_km - quality_km) / n_easy
        for dow, zone in slots:
            km = quality_km if zone == "threshold" else (long_km if zone == "long" else per)
            day = monday + timedelta(days=dow)
            km = max(3.0, round(km + rnd.uniform(-0.6, 0.6), 1))
            z = ZONES[zone]
            dur = int(km * z["pace"])
            hr_avg = z["hr"] + rnd.randint(-4, 4)
            hr_max = hr_avg + z["spread"] + rnd.randint(0, 6)
            aid += 1
            upsert_activity(db, {
                "id": aid, "date_time": f"{day.isoformat()}T18:30:00", "title": z["title"],
                "sport": {"id": 1, "name": RUNNING_SPORT},
                "distance": km, "duration": dur, "elapsed_time": dur + rnd.randint(20, 90),
                "hr_avg": hr_avg, "hr_max": hr_max, "trimp": est_trimp(dur / 60.0, zone),
                "cadence": rnd.randint(168, 176), "elevation_up": round(km * 6),
                "vo2max": _vo2(day, zone), "use_vo2max": True,
                "source": "synthetic", **_extras(day, km, zone, bidx),
            })
        if race_week:
            finish, race_hr, race_dec = DEMO_PAST_RACE_RESULTS[bidx]
            hh, mm, ss = (int(x) for x in finish.split(":"))
            dur = hh * 3600 + mm * 60 + ss
            race_day = races[bidx]
            aid += 1
            upsert_activity(db, {
                "id": aid, "date_time": f"{race_day.isoformat()}T09:00:00", "title": "Demo Marathon",
                "sport": {"id": 1, "name": RUNNING_SPORT}, "distance": 42.2,
                "duration": dur, "elapsed_time": dur + 30,
                "hr_avg": race_hr, "hr_max": race_hr + 16,
                "trimp": est_trimp(dur / 60.0, "marathon"),
                "cadence": 172, "elevation_up": 120,
                "vo2max": _vo2(race_day, "long"), "use_vo2max": True,
                "source": "synthetic",
                "race_result": {                            # the shape real Runalyze rows carry
                    "date": race_day.isoformat(), "activity_id": aid,
                    "official_distance": 42200.0, "officially_measured": False,
                    "name": "Demo Marathon", "priority_level": "unknown", "status": "completed"},
                **_extras(race_day, 42.2, "long", None),
                "aerobic_decoupling_pace": race_dec * 100.0,   # ×100 like the block's; no created_at
            })
        monday += timedelta(weeks=1)
    return aid


# ── §DEMO — keeping the demo demonstrable ───────────────────────────────────
_DEMO_RESET_LOCK = threading.Lock()


# §DEMO — where the synthetic athlete runs. A demo with an empty map panel looks broken, and the
# route view is one of the nicer things this app does, so the demo needs tracks. They are INVENTED,
# which is only honest because the athlete is too: the banner says so, and nothing here is presented
# as a record of anywhere anyone went. Overridable so a self-hoster's demo is not in someone
# else's city; the default is the most recognisable running loop on earth, which reads as demo data.
#
# ⚠ THE FIRST VERSION RAN THROUGH THE MIDDLE OF THE LAKE. It drew a harmonic blob around a centre
# point, which is a fine way to draw a closed curve and a terrible way to draw a route: a 3.2 km
# circuit is ~1 km across and Central Park is 830 m wide, so the "park loop" crossed the Lake, the
# Reservoir and both flanking avenues. The shape of a route is not decorative — it is a claim about
# ground — so this is no longer drawn at all. DEMO_LOOP_UV below is a real loop SOLVED against the
# park: the corridor between the park boundary and every pond, lake and reservoir inside it was
# measured (OpenStreetMap, the same source as the map tiles under it), and the route is the path
# that stays in it. It keeps >=21 m inside the park wall and >=9 m of daylight from every body of
# water — not the bare minimum but as much daylight as the ground allows, because the map draws a
# 120-point DOWNSAMPLE and its chords cut every corner: an earlier solve cleared The Pool by 8 m,
# was entirely on land, and still put 75 of 116 drawn tracks in the water. It threads inside The
# Pool where the wall leaves no room and swings around Harlem Meer at the north, as the real
# drive does. det/demo-route re-derives the clearances from the baked numbers and checks the
# DRAWN line, so a future edit cannot quietly put the athlete back in the water.
DEMO_ROUTE_CENTER = os.environ.get("SH_DEMO_ROUTE_CENTER", "40.78391,-73.96472")   # Central Park, NYC
# The park's own axis: the loop is stored in metres ALONG (u) and ACROSS (v) it, not in lat/long, so
# moving the demo elsewhere is a re-centre and a rotation rather than a redraw. A self-hoster who
# overrides the centre gets Central Park's loop translated to their coordinates — it stays a valid
# 9.1 km circuit, but nothing checks what is under it there.
DEMO_ROUTE_BEARING = float(os.environ.get("SH_DEMO_ROUTE_BEARING", "60.565"))      # degrees
DEMO_TRACK_POINTS = 120     # what the real downsampler emits, so the panels get the shape they expect
DEMO_ROUTE_WANDER_M = 3.0   # per-run drift off the centreline, far under the route's own clearance
DEMO_CLIMB_M = 26.0         # the park rises toward Harlem Hill; one hill per lap, which is what a lapped
                            # long run's elevation trace actually looks like
DEMO_CORNER_DEG = 25.0      # a turn this sharp gets a sample of its own, so the drawn line keeps the corner

# The loop, as (along, across) metres on the park axis. Closed: the last point joins the first.
DEMO_LOOP_UV = (
    (-2182,289), (-2130,305), (-1527,303), (-1478,326), (-1425,333), (-1151,333),
    (-1043,345), (-715,334), (325,353), (709,348), (1037,352), (1087,339),
    (1107,289), (1181,209), (1222,174), (1386,166), (1824,166), (1839,119),
    (1838,64), (1802,38), (1473,41), (980,50), (706,40), (615,94),
    (563,110), (500,198), (450,295), (408,330), (357,349), (303,351),
    (249,345), (145,310), (42,273), (-3,242), (-28,194), (-169,-221),
    (-216,-238), (-709,-231), (-1202,-238), (-1914,-227), (-1950,-190), (-1995,-162),
    (-2044,-146), (-2069,-98), (-2115,-76), (-2170,-78), (-2186,-38), (-2188,236),
)

_DEMO_LOOP = None


def _demo_loop():
    """§DEMO — DEMO_LOOP_UV as (lat, lon, cumulative km, elevation m) + the lap length and the
    longitude squeeze at this latitude. Computed once.

    Elevation is tied to POSITION, not to time: the park climbs toward its north end, so a run that
    laps it climbs the same hill once per lap. A sine against the sample index gave every run the
    same two bumps whatever its distance, which is the tell of a generated profile."""
    global _DEMO_LOOP
    if _DEMO_LOOP is not None:
        return _DEMO_LOOP
    clat, clon = (float(x) for x in DEMO_ROUTE_CENTER.split(","))
    th = math.radians(DEMO_ROUTE_BEARING)
    kmlat, kmlon = 111.32, max(1e-6, 111.32 * math.cos(math.radians(clat)))
    lo = min(u for u, _ in DEMO_LOOP_UV)
    span = (max(u for u, _ in DEMO_LOOP_UV) - lo) or 1
    pts, cum = [], 0.0
    for i, (u, v) in enumerate(DEMO_LOOP_UV):
        x = (u * math.cos(th) - v * math.sin(th)) / 1000.0        # east km
        y = (u * math.sin(th) + v * math.cos(th)) / 1000.0        # north km
        if i:
            cum += math.dist((u, v), DEMO_LOOP_UV[i - 1]) / 1000.0
        pts.append((clat + y / kmlat, clon + x / kmlon, cum, DEMO_CLIMB_M * (u - lo) / span))
    lap = cum + math.dist(DEMO_LOOP_UV[-1], DEMO_LOOP_UV[0]) / 1000.0
    # Where the route TURNS. A 120-point downsample of a 22 km run puts 183 m between samples, and a
    # straight chord across a corner cuts it: on the notch the route makes around The Pool that cut
    # went 20 m into the pond. So the corners are named here and the sampler lands on them — which is
    # also what the real downsampler does, picking the nearest recorded point rather than an even one.
    corners = []
    m = len(DEMO_LOOP_UV)
    for i in range(m):
        x, y = DEMO_LOOP_UV[(i - 1) % m], DEMO_LOOP_UV[i]
        z = DEMO_LOOP_UV[(i + 1) % m]
        v1 = (y[0] - x[0], y[1] - x[1]); v2 = (z[0] - y[0], z[1] - y[1])
        n1 = math.hypot(*v1) or 1e-9; n2 = math.hypot(*v2) or 1e-9
        cos = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
        if math.degrees(math.acos(cos)) > DEMO_CORNER_DEG:
            corners.append(pts[i][2])
    _DEMO_LOOP = (pts, lap, math.cos(math.radians(clat)), sorted(corners))
    return _DEMO_LOOP


def _demo_track(aid, km, duration_s, hr_avg):
    """§DEMO — one synthetic run's route and its pace/HR/elevation curves.

    The athlete runs LAPS of the park loop and stops when the distance is done — which is both what
    a park runner does and the only construction under which the drawn track IS the distance printed
    beside it, with no scaling and so no distortion. A 22 km long run is 2.4 laps; an 8 km easy run
    is most of one. Start point and direction vary per run, so two runs of the same distance are not
    the same picture, while the road under them stays put — which is also true of real traces.

    Deterministic per activity id, so a run keeps its route across the hourly reset. Matches the real
    downsampler's contract exactly (see PROFILE_VERSION): 120 samples of dist/pace/hr/elevation/
    cadence plus the path."""
    import random
    rnd = random.Random(1000 + int(aid))
    loop, lap, _kx, corners = _demo_loop()
    n = DEMO_TRACK_POINTS
    km = max(0.2, km or 1.0)
    start = rnd.uniform(0, lap)
    step = 1 if rnd.random() < 0.5 else -1                 # clockwise or anti-, like a real runner
    wob = [(k, rnd.uniform(0.3, 1.0), rnd.uniform(0, 2 * math.pi)) for k in (2, 3, 5)]

    def at(s):
        """position + elevation a distance s round the loop, with a metre or two of drift off the line"""
        s = s - lap * math.floor(s / lap)
        j = 0
        while j + 1 < len(loop) and loop[j + 1][2] <= s:
            j += 1
        a = loop[j]
        b = loop[(j + 1) % len(loop)]
        seg = ((b[2] - a[2]) if j + 1 < len(loop) else (lap - a[2])) or 1e-9
        t = (s - a[2]) / seg
        lat = a[0] + t * (b[0] - a[0])
        lon = a[1] + t * (b[1] - a[1])
        # drift perpendicular to the road, well inside the clearance the route was solved for
        ph = 2 * math.pi * s / lap
        off = sum(amp * math.sin(k * ph + p) for k, amp, p in wob) / len(wob)
        dlat, dlon = b[0] - a[0], b[1] - a[1]
        m = math.hypot(dlat, dlon) or 1e-9
        d = DEMO_ROUTE_WANDER_M * off / 111320.0
        return lat - dlon / m * d, lon + dlat / m * d, a[3] + t * (b[3] - a[3])

    def snap(a_i, half, used):
        """pull a sample onto a corner it would otherwise cut across, if one is within half a step"""
        pos = (start + step * a_i) % lap
        best, bd = None, half
        for c in corners:
            d = (c - pos + lap / 2) % lap - lap / 2
            if abs(d) < bd and round(c, 4) not in used:
                best, bd = c, abs(d)
        if best is None:
            return a_i, None
        d = (best - pos + lap / 2) % lap - lap / 2
        return a_i + d * step, round(best, 4)

    def sample(arc):
        """n samples over `arc` km of route — evenly spaced, but landing on the corners. Returns the
        positions, the route distance each one sits at, and what the DRAWN polyline measures."""
        half = arc / (n - 1) / 2
        offs, used, prev = [], set(), -1.0
        for i in range(n):
            a_i = arc * i / (n - 1)
            if 0 < i < n - 1:                       # the ends stay put: dist[0] is 0 and dist[-1] is km
                a_i, c = snap(a_i, half, used)
                if c is not None:
                    used.add(c)
            offs.append(max(a_i, prev + 1e-6)); prev = offs[-1]
        pts = [at(start + step * o) for o in offs]
        drawn = sum(math.dist((pts[i][0], pts[i][1] * _kx), (pts[i + 1][0], pts[i + 1][1] * _kx))
                    for i in range(n - 1)) * 111.32
        return pts, offs, drawn

    # ⚠ WALK FURTHER THAN THE DISTANCE, so the drawn line measures IT. 120 samples over a 22 km run
    # is one point per 183 m, and the chords between them cut every corner the route turns: sampling
    # exactly `km` of route drew a track measuring 3.4% short of the number printed beside it. Solve
    # for the arc whose SAMPLED polyline is `km` instead — two passes converge to under a metre.
    arc = km
    for _ in range(3):
        pts, offs, drawn = sample(arc)
        if drawn <= 0:
            break
        arc *= km / drawn
    pts, offs, _ = sample(arc)
    path, dist, elev = [], [], []
    for i, (lat, lon, e) in enumerate(pts):
        path.append([round(lat, 5), round(lon, 5)])
        dist.append(round(min(km, km * offs[i] / arc), 3))   # the distance this sample actually sits at
        elev.append(int(round(e)))
    base_pace = int((duration_s or km * 330) / km)          # sec/km
    hr0 = int(hr_avg or 145)
    pace, hr, cad = [], [], []
    for i in range(n):
        # a gentle negative split, plus the cost of the hill the route is actually on
        rise = (elev[i] - elev[i - 1]) if i else 0.0
        run_m = max(1.0, (dist[i] - dist[i - 1]) * 1000) if i else 1.0
        drift = 1.0 - 0.06 * (i / n) + 1.6 * (rise / run_m)
        pv = int(base_pace * drift * rnd.uniform(0.985, 1.015))
        pace.append(pv)
        # heart rate follows effort, lagging slightly and rising over the run (cardiac drift)
        hr.append(int(hr0 * (base_pace / max(pv, 1)) ** 0.35 + 5 * (i / n)))
        cad.append(None if i == 0 else int(rnd.uniform(170, 182)))
    return {"v": PROFILE_VERSION, "has_gps": True, "has_pace": True, "has_hr": True,
            "has_elevation": True, "has_cadence": True, "hr_avg": hr0,
            "path": path, "dist": dist, "pace": pace, "hr": hr,
            "elevation": elev, "cadence": cad, "streams_final": True,
            "gct": [], "vo": [], "has_gct": False, "has_vo": False}   # SH-39: the demo wears no belt


def demo_seed_tracks(db):
    """§DEMO — give every synthetic run a route, by writing the same `trackcache` rows the real
    downsampler would have written. Nothing else in the app has to know: the map and the pace/HR
    profile read this table, so they simply start working.
    Demo-only on purpose — `seed_synthetic_db` is shared with CI and the browser-flow fixtures, and
    tracks there would change what those tests see for no benefit."""
    rows = db.execute("SELECT id, distance, duration, hr_avg FROM activities "
                      "WHERE " + RUN_FAMILY_SQL + " AND distance > 0").fetchall()
    for r in rows:
        prof = _demo_track(r["id"], r["distance"], r["duration"], r["hr_avg"])
        db.execute("INSERT OR REPLACE INTO trackcache(activity_id, profile, cached_at) VALUES (?,?,?)",
                   (r["id"], json.dumps(prof), datetime.now(timezone.utc).isoformat()))
    return len(rows)


def demo_reset(db):
    """§DEMO — put the synthetic athlete back the way visitors first meet them.

    Reuses `seed_synthetic_db` rather than restoring a file copy, for two reasons: it already DELETEs
    every table it owns before repopulating (so it IS a reset, and a tested one), and it runs inside
    the app's own connection, so there is no window where a live request reads a half-swapped file.
    A file-level restore of an open SQLite database is the kind of thing that works until it doesn't.

    The plan is regenerated afterwards, because a demo whose first screen says "no plan yet" has
    failed at the one job it has."""
    with _DEMO_RESET_LOCK:
        seed_synthetic_db(db, demo=True)
        set_meta(db, "synthetic_seed", "1")
        db.commit()
        try:
            plan = regenerate(db)                   # saves the plan itself (0.55.1: it used to be
            if plan.get("ok"):                      # saved a second time here — two identical rows
                db.commit()                         # per reset, every hour)
        except Exception as e:                      # a reset that cannot plan is still a reset
            print(f"[demo] reset seeded but could not regenerate: {e}")
        try:
            n = demo_seed_tracks(db)                # §DEMO — routes for the map + profile panels
            db.commit()
            print(f"[demo] wrote {n} synthetic routes")
        except Exception as e:                      # a demo without maps is still a demo
            print(f"[demo] route generation skipped: {e}")
        set_meta(db, "demo_reset_at", datetime.now(timezone.utc).isoformat())
        db.commit()
    return True


def _demo_reset_loop():
    """Restore on a timer. Visitors WILL leave the athlete strange — a marathon moved to next Tuesday,
    six check-ins in one day, every rest day set to Sunday — and that is exactly what they should be
    able to do. The timer is what makes the NEXT visitor's first impression the intended one."""
    while True:
        time.sleep(max(60, DEMO_RESET_EVERY_S))
        try:
            with app.app_context():
                demo_reset(get_db())
            print("[demo] database restored to its seeded state")
        except Exception as e:
            print(f"[demo] scheduled reset failed: {e}")


_demo_last_reset = 0.0          # monotonic time of the last MANUAL reset (0.55.1)
_demo_reset_lock = threading.Lock()   # claims the slot before the reseed runs — the gap check and the
                                       # timestamp write used to straddle two concurrent calls unguarded


@app.post("/api/demo/reset")
def api_demo_reset():
    """§DEMO — the visible reset. Someone who has just moved the race and regenerated should be able
    to put it back without waiting an hour, and someone arriving mid-experiment should be able to see
    the intended plan. Demo-only: on any other deployment this route does not exist as an action.
    0.55.1: at most one reseed per DEMO_RESET_MIN_GAP_S across ALL callers — a reseed is a second of
    CPU, and the per-address bucket alone does not stop a room full of addresses."""
    global _demo_last_reset
    if not DEMO:
        return jsonify(ok=False, error="not a demo instance"), 404
    with _demo_reset_lock:
        wait = DEMO_RESET_MIN_GAP_S - (time.monotonic() - _demo_last_reset)
        if wait > 0:
            resp = jsonify(ok=False, demo=True, retry_after=int(wait) + 1,
                           error=f"The athlete was reset a moment ago — try again in {int(wait) + 1} s.",
                           reset_at=get_meta(get_db(), "demo_reset_at"))
            resp.status_code = 429
            resp.headers["Retry-After"] = str(int(wait) + 1)
            return resp
        _demo_last_reset = time.monotonic()   # claimed before the reseed runs, so a racing call sees the gap
    demo_reset(get_db())
    return jsonify(ok=True, reset_at=get_meta(get_db(), "demo_reset_at"))


# ── Main ────────────────────────────────────────────────────────────────────
init_db()
try:
    with app.app_context():
        apply_settings_overrides(get_db())   # overlay any saved meta settings onto the env defaults
except Exception as e:
    print(f"[settings] startup overlay skipped: {e}")
_secrets_boot()            # 0.56.0 — store permissions, encryption at rest, SH_PASSPHRASE
apply_secret_overrides()   # overlay window-set secrets (Runalyze token / Claude key) before the scheduler
_configure_sessions()      # 0.56.0 — the signed session cookie's key and flags
# §CLI — a subcommand (restore, selftest, seed, passphrase, access-seen, demo-bake, …) dispatches
# below and must not also start the nightly scheduler or the demo boot-seed in this same process:
# `restore` could race a boot catch-up sync/re-plan/backup rotation while it replaces the DB file,
# and `selftest` inside the container would run a second scheduler beside the server's. The import
# path (waitress, and the plain dev server) still starts both — this only skips them for a CLI call.
_CLI = (__name__ == "__main__" and len(sys.argv) > 1)
if not _CLI:
    start_scheduler()   # runs under waitress (import) and the dev server alike (logs the effective TZ)
if not _CLI and DEMO:
    # Seed on boot when the mounted volume is empty (a fresh container, or a wiped one), so the
    # deploy is `up -d` and nothing else — no separate seeding step to forget. An existing synthetic
    # DB is left alone; the timer will restore it on its own schedule.
    try:
        with app.app_context():
            _d = get_db()
            if _d.execute("SELECT 1 FROM activities LIMIT 1").fetchone() is None:
                print("[demo] empty database — seeding the synthetic athlete")
                demo_reset(_d)
    except Exception as e:
        print(f"[demo] initial seed skipped: {e}")
    threading.Thread(target=_demo_reset_loop, daemon=True).start()
    print(f"[demo] DEMO MODE — full private console over synthetic data, "
          f"reset every {DEMO_RESET_EVERY_S}s")

# ── §BEAT (0.61.0) — the music module: optional, a tree without it boots without the page ──────
# `sh_music.py` is imported INSIDE a try so a tree without it boots exactly as before: no page, no
# routes, no secrets in the spec, empty placeholders in the shell. With it present, register() adds
# the /music page, the /api/music/* routes (private-only via _private_only_path) and three rows to
# SECRET_SPEC. The module reaches back into this one through the object handed to it — never by
# name — so it works whether the app was imported as `SparingHorse` or is running as `__main__`.
try:
    import sh_music
except ImportError:
    sh_music = None
if sh_music is not None:
    sh_music.register(app, sys.modules[__name__])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "restore":     # CLI: python SparingHorse.py restore <snapshot.db>
        # 0.56.1 — stop the server first (the file is replaced underneath it otherwise); inside the
        # stack: `docker compose stop sparinghorse && docker compose run --rm sparinghorse python
        # SparingHorse.py restore /backups/<file> && docker compose start sparinghorse`.
        if len(sys.argv) < 3:
            print("Usage: python SparingHorse.py restore <snapshot.db>")
            sys.exit(2)
        ok, msg = restore_db(sys.argv[2])
        print(msg)
        sys.exit(0 if ok else 1)
    if len(sys.argv) > 1 and sys.argv[1] == "access-seen":  # CLI: python SparingHorse.py access-seen
        # 0.60.0 — the Access team + audience the console has seen on incoming tokens, for
        # prepare_env.sh --from-container. Unverified claims, printed for the operator to confirm.
        with app.app_context():
            seen = access_seen(get_db())
        if not seen:
            print("none seen yet — open the private console through Cloudflare Access once, then retry")
            sys.exit(1)
        print(f"team={seen['team']}\naud={seen['aud']}\nat={seen.get('at', '')}")
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "passphrase":  # CLI: python SparingHorse.py passphrase --set | --reset
        # 0.56.0 — runs against the same store the server reads on every request, so it takes effect
        # at once: no restart. Inside the container: `docker compose exec sparinghorse python
        # SparingHorse.py passphrase --reset`.
        if READONLY or DEMO:
            print("This box has no passphrase (read-only or demo).")
            sys.exit(2)
        if "--reset" in sys.argv:
            passphrase_clear()
            print("Passphrase cleared and every session revoked. The console now serves only /setup "
                  "until a new one is set (or set SH_PASSPHRASE and restart).")
            sys.exit(0)
        if "--set" in sys.argv:
            import getpass
            a = getpass.getpass("New passphrase: ")
            b = getpass.getpass("Once more: ")
            if a != b:
                print("The two entries differ. Nothing changed.")
                sys.exit(1)
            ok, err = passphrase_set(a)
            print("Passphrase set; every existing session is revoked." if ok else f"Refused: {err}")
            sys.exit(0 if ok else 1)
        print("Usage: python SparingHorse.py passphrase --set | --reset")
        sys.exit(2)
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":   # CLI: python SparingHorse.py selftest
        with app.app_context():
            db = get_db()
            st = _selftest_module()
            rep = st.run_server_selftest(db)
            rep["id"] = st.save_selftest_run(db, rep)
        print(st._selftest_text(rep))
        sys.exit(1 if rep["summary"]["failed"] else 0)
    if len(sys.argv) > 1 and sys.argv[1] == "demo-bake":   # CLI: SH_DB=demo.db python SparingHorse.py demo-bake
        # §DEMO — bake the plan narration ONCE, here, with the user's own key, and store it in the
        # demo database. The demo container then serves that text (flagged as a sample) instead of
        # asking a stranger to supply an API key, and never makes an LLM call of its own.
        # Run it wherever the key lives; the demo box needs no key at all, which is the point.
        with app.app_context():
            db = get_db()
            if not llm_available():
                print("No Claude API key available — set ANTHROPIC_API_KEY (or configure it in "
                      "Settings) and run this again. Nothing was written.")
                sys.exit(2)
            if db.execute("SELECT 1 FROM plans LIMIT 1").fetchone() is None:
                print("No plan in this database yet. Seed it first:  SH_DB=… python SparingHorse.py seed")
                sys.exit(2)
            out = explain_plan(db, None, fresh=True)
            if not out.get("ok") or not out.get("text"):
                print(f"The explainer returned no text: {out.get('error')}. Nothing was written.")
                sys.exit(1)
            set_meta(db, "demo_explain", out["text"])
            db.commit()
            print(f"Baked {len(out['text'])} characters into meta['demo_explain'].")
            print("The demo will serve this, flagged as a sample. Re-run after changing the plan "
                  "fixture so the narration still describes what a visitor sees.")
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "golden":     # CLI: python SparingHorse.py golden
        # (Re)write test/golden/*.json from the pinned fixtures. Deliberate act: run it only when an
        # engine change is INTENDED, and quote the resulting diff in the commit message. A refactor
        # that needs this run is not a refactor.
        st = _selftest_module()
        names = st._golden_write()
        print(f"Wrote {len(names)} goldens to {st.GOLDEN_DIR}: {', '.join(names)}")
        print("Review `git diff test/golden/` — every line is a change in what the engine prescribes.")
        sys.exit(0)

    if len(sys.argv) > 1 and sys.argv[1] == "import":     # §BX CLI: python SparingHorse.py import export.json
        if len(sys.argv) < 3:
            print("Usage: python SparingHorse.py import <sparinghorse-export.json>")
            sys.exit(2)
        try:
            payload = json.loads(Path(sys.argv[2]).read_text())
        except (OSError, ValueError) as e:
            print(f"Could not read export file: {e}")
            sys.exit(2)
        with app.app_context():
            out = import_user_data(get_db(), payload)
        if out.get("ok"):
            print("Restored:", ", ".join(f"{t}={n}" for t, n in out["restored"].items()))
            sys.exit(0)
        print(f"Import refused: {out.get('error')}")
        sys.exit(1)
    if len(sys.argv) > 1 and sys.argv[1] == "seed":       # CLI: SH_DB=test.db python SparingHorse.py seed
        # Populates a TOKEN-FREE local test/demo instance. seed_synthetic_db DELETEs the data
        # tables first, so two independent guards keep it from ever wiping a REAL database:
        #   1. SH_DB must be set (never target the default path implicitly), AND
        #   2. the target must not already hold real data — it must be empty or a prior synthetic
        #      seed (the `synthetic_seed` meta marker). This is DATA-aware, not filename-aware, so
        #      an absolute prod path (the deploy uses SH_DB=/data/sparinghorse.db) is also refused.
        # Pass --force to wipe-and-reseed a DB that has real data anyway (explicit opt-in).
        target = os.environ.get("SH_DB")
        if not target:
            print("Refusing to seed: SH_DB is not set (would target the default DB).\n"
                  "Point SH_DB at a throwaway file, e.g.:\n"
                  "  SH_DB=test_local.db python SparingHorse.py seed")
            sys.exit(2)
        with app.app_context():
            db = get_db()
            has_real = (db.execute("SELECT 1 FROM activities LIMIT 1").fetchone() is not None
                        and get_meta(db, "synthetic_seed") != "1")
            if has_real and "--force" not in sys.argv:
                n = db.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
                print(f"Refusing to seed {target}: it already holds real data ({n} activities, "
                      f"no synthetic-seed marker).\nUse a fresh SH_DB path, or pass --force to "
                      f"wipe and reseed it.")
                sys.exit(2)
            info = seed_synthetic_db(db, with_objective="--no-objective" not in sys.argv,
                                     past_race="--past-race" in sys.argv,
                                     demo="--demo" in sys.argv,   # §DEMO — the public demo's athlete
                                     cold="--cold" in sys.argv)   # §FT5 — one 10k + objective, no history
        print(f"Seeded {target}: {info['activities']} activities, {info['snapshots']} daily "
              f"snapshots, history {info['from']} → {info['to']}.")
        print(f"Run it:  SH_DB={target} RUNALYZE_TOKEN= python SparingHorse.py   "
              f"# private console, no token, fully populated")
        sys.exit(0)
    print(f"Sparing Horse → http://127.0.0.1:{PORT}  "
          f"(token {'set' if config().runalyze_token else 'MISSING'})")
    app.run(host="127.0.0.1", port=PORT, debug=False)
