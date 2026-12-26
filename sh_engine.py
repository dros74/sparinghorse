"""The plan engine — the deterministic core of Sparing Horse (TECH-12).

Everything here computes; nothing here serves. There is no Flask name in this file, no request, no
route, and — deliberately — no import of the app module: `SparingHorse.py` imports THIS, never the
other way round. That one-way arrow is the point of the split. It means the engine can be read,
reasoned about and exercised on its own, and that a change to the web layer cannot alter a plan.

What lives here is the dependency closure of plan computation, which is a little wider than "the
engine" reads at first glance: the plan is computed FROM THE DATABASE, so the small readers it needs
come with it — `get_meta`/`set_meta` (the rebase anchor is engine state), the settings spec and its
resolver (the engine reads the manual LTHR and the date of birth), `RUN_FAMILY_SQL` (which sports
count as running), the CTL/ATL projector, the §SJ session grouper and the pace/VDOT maths. The app
imports all of them back, so every existing caller — and every `S.<name>` in the battery — still
resolves exactly where it did before. A later slice can lift a store/settings module out of here now
that the boundary is written down; doing it in the same move would have made this one unverifiable.

What deliberately did NOT come: `regenerate`, `save_plan` and `resolve_passed_races` (orchestration
and lifecycle writes — they read `READONLY`, which the battery rebinds on the app module), the
readiness gate, §TR's scoring, and everything under a route.

⏱ THE CLOCK: functions here take `today=` and must answer to it. `datetime` is this module's own
name, so anything that pins the wall clock has to pin it HERE as well as on the app module —
det/golden-plans and det/clock-purity are what prove the pin reached this file.
"""

import contextvars
import functools
import json
import math
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from types import MappingProxyType


# The engine counts the whole RUNNING FAMILY — Running, Trail Running, Treadmill Running, … — as runs.
# This SQL predicate is the SINGLE source of truth so trail/treadmill runs reach the plan-side run views
# (effort discipline, banking adherence, plan-vs-actual, the block log, weekly mileage, HR) the way they
# already reach the latest-activity tile. The CTL/ATL reconstruction (daily_trimp_series) is all-sport
# already, so broadening here never touches the digit-for-digit-validated fitness model.
RUN_FAMILY_SQL = "LOWER(sport) LIKE '%run%'"


# §PRO14 — the engine's own identity, stamped onto every plan it generates so a SAVED plan can say
# whether the engine that made it is the one now running. Plans are versioned artifacts and a deploy
# never regenerates them (§6f Step E), so after an upgrade the app serves a plan built by code that
# no longer exists — with no way for the view to know. §FT7 half-covered this by sniffing for a
# PRE-§FT payload shape (no band and no `today`), which by construction cannot see a plan that is
# merely one release old: on 2026-07-28 a 0.21.0 plan rendered under 0.21.1 with no marker at all,
# and the user reasonably read the unchanged numbers as a failed deploy. A shape sniff can only ever
# recognise the breakages it was written for; an identity comparison catches every future one.
# WHY A CONSTANT, not a CHANGELOG parse: the container ships the modules and nothing else (see the
# Dockerfile), so there is no changelog to read at runtime. WHY NOT A SOURCE HASH: it would fire on comment-only
# releases and train the athlete to ignore the marker, which is the failure it exists to prevent.
# Drift is prevented instead by `det/engine-version`, which fails the suite whenever this constant
# and the newest CHANGELOG heading disagree — so cutting a release without bumping it cannot pass.
ENGINE_VERSION = "1.0.0"


def _zones_asof(db, date_iso=None):
    """Pace zones AS OF a date — the snapshot VO2max on/just before it, so an old run is read
    against the fitness the runner HAD, not today's. Falls back forward (earliest snapshot) for
    runs predating the history, then to the latest snapshot.
    §PRO22 — returns {} rather than raising when the snapshot table is absent or unreadable. This is a
    read-only lookup used to SCORE history; every caller has a fallback (`_zones_asof(...) or zones`),
    and since §PRO22 put it on the biomechanical hot path it is reached from in-memory fixtures that
    build only the tables they care about. A history read must never be able to take the plan down."""
    import sqlite3 as _sq
    try:
        row = None
        if date_iso:
            row = db.execute("SELECT effective_vo2max FROM shape_snapshots WHERE snapshot_date<=? "
                             "AND effective_vo2max IS NOT NULL ORDER BY snapshot_date DESC LIMIT 1",
                             (date_iso[:10],)).fetchone()
            if not row:
                row = db.execute("SELECT effective_vo2max FROM shape_snapshots WHERE effective_vo2max "
                                 "IS NOT NULL ORDER BY snapshot_date ASC LIMIT 1").fetchone()
        if not row:
            snap = latest_snapshot(db)
            return pace_zones(snap["effective_vo2max"]) if snap else {}
        return pace_zones(row["effective_vo2max"])
    except _sq.OperationalError:      # no such table/column — degrade to the caller's fallback zones
        return {}


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))


def get_meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


# ── Runtime settings (§ Settings panel) — the spec, and the engine's read of it ───────────────
# Here rather than in the app because the ENGINE reads settings (the manual LTHR, the date of
# birth) and a plan must be computable without importing a web layer. The panel that EDITS them
# is the app's: `current_settings`, `validate_setting`, `save_settings` import this spec back.
# Non-secret personalization a self-hoster can edit live in the private console instead of
# redeploying with new env vars. Stored in `meta` under a `set:` prefix; resolution is
# meta → SH_* env → built-in default. None-vs-"" matters: an ABSENT meta row falls back to env,
# but a row stored as "" is a deliberate clear (NOT a fallback). The effective value lives in the
# same module global each read-site already uses (seeded from env at import, overlaid from meta at
# startup, re-applied on save), so the read-sites stay simple. Secrets are deliberately NOT here —
# they stay in the private secrets store and are never written to the shared DB.
# Writes are private-only: the public container's _readonly_guard rejects the mutating POST, so the
# panel physically can't be used there.
SETTINGS_SPEC = [
    {"key": "house_url", "env": "SH_HOUSE_URL", "label": "House link — URL", "kind": "url",
     "help": "Optional back-link in the header to your own site (must be http/https). "
             "Empty = no link. Reload to see header changes."},
    {"key": "house_name", "env": "SH_HOUSE_NAME", "label": "House link — label", "kind": "line",
     "help": "Text shown for the header back-link (defaults to the URL)."},    {"key": "tz", "env": "SH_TZ", "label": "Your timezone", "kind": "line", "default": "UTC",
     "help": "IANA zone (e.g. Europe/Luxembourg). This is the clock the whole plan runs on — which "
             "calendar day counts as 'today', and the wall-clock hour the nightly sync fires at. Set "
             "it to where you actually train: a container running UTC while you are two hours ahead "
             "spends every night thinking it is still yesterday. Applies immediately (the nightly "
             "job picks it up on its next cycle)."},
    {"key": "private_url", "env": "SH_PRIVATE_URL", "label": "Private console URL", "kind": "url",
     "help": "The 'Log in' link shown on the PUBLIC page, pointing back to this private console. "
             "Stored here (read from the shared DB) so it survives redeploys; the public container "
             "picks up a change on its next restart."},
    {"key": "manual_lthr", "env": "SH_MANUAL_LTHR", "label": "Manual LTHR (bpm)", "kind": "line",
     "help": "Your lactate-threshold heart rate from a field test (30-min TT: average HR of the final "
             "20 minutes — see the manual). Overrides the data-derived estimate while fresh; it ages "
             "out over weeks because LTHR moves with fitness. Empty = derive from your runs."},
    {"key": "athlete_age", "env": "SH_ATHLETE_AGE", "label": "Age (years)", "kind": "line",
     "help": "Used only as a cold-start PRIOR before real data exists (HRmax ≈ 208 − 0.7×age, "
             "Tanaka); measured heart-rate data takes over as it lands. Empty = no prior."},
    {"key": "units", "env": "SH_UNITS", "label": "Distance units", "kind": "line", "default": "km",
     "help": "km or mi. The engine plans in kilometres whatever you choose; this changes how every "
             "distance and pace is SHOWN, on every page and box. Reload after saving."},
    {"key": "long_run_day", "env": "SH_LONG_RUN_DAY", "label": "Long run day", "kind": "line",
     "help": "The weekday your long run should fall on — mon, tue, wed, thu, fri, sat or sun. "
             "Empty = the house default, Sunday. This day anchors the week: hard sessions keep a "
             "clear day either side of it, and the easy runs are sized by how far they sit from it."},
    {"key": "rest_day_rank", "env": "SH_REST_DAY_RANK", "label": "Rest days, most wanted first",
     "kind": "line",
     "help": "Your rest days as a RANKED list, e.g. 'fri,mon,wed'. A plan's run count changes week "
             "to week — six runs leaves one rest day, four leaves three — so a ranking is what "
             "lets the plan honour you at every frequency: it takes rest days off the top of your "
             "list until the week has enough. Empty = the house layouts."},
    {"key": "max_runs_per_week", "env": "SH_MAX_RUNS", "label": "Most runs a week", "kind": "line",
     "help": "The most runs you can do in a week: 3, 4, 5 or 6. Empty = no limit: the plan chooses, "
             "from 3 in the re-base up to 5 or 6 in the build. The plan never lays more runs than "
             "this, and the runs you have already done this week count towards it. A week does not "
             "squeeze the volume it would have spread over more days into fewer: what the days "
             "cannot hold within the long-run and easy-run limits is left out, and the week says how "
             "much."},
    {"key": "week_km_max", "env": "SH_WEEK_KM_MAX", "label": "Most km a week", "kind": "line",
     "help": "The most kilometres of training you want in any week, from 10 to 300, in kilometres "
             "whatever your distance units (1 mi = 1.609 km). Empty = no limit: the plan's other "
             "limits decide. The plan never lays a week longer than this, and the runs you have "
             "already done this week count towards it. A race does not count and is never shortened. "
             "It only ever lowers a week; when it holds one, the week says so."},
    {"key": "taper_weeks", "env": "SH_TAPER_WEEKS", "label": "Taper length (weeks)", "kind": "line",
     "help": "The weeks of the taper before a goal race, race week included: 2 or 3. Empty = "
             "automatic: 3 weeks when the road to the race is 16 weeks or longer, else 2. A week "
             "taken from the taper goes to the Peak, and a week added to it comes out of the Peak, "
             "when the Peak has one to give; the Base and the Build keep their weeks. Once the taper "
             "a change would move has begun, that race keeps the taper it has. A tune-up race keeps "
             "its 1-week sharpen."},
]
SETTINGS_BY_KEY = {s["key"]: s for s in SETTINGS_SPEC}


def _resolve_setting(db, spec):
    """Effective (value, source) for one setting in ONE read, so value and provenance can never
    disagree. Precedence: stored meta (`set:<key>`) wins, else the SH_* env var, else the built-in
    default. An ABSENT meta row falls back to env; a stored '' does NOT (it's a deliberate clear).
    An env var that is set-but-empty counts as 'env' (value ''), not 'default'."""
    v = get_meta(db, "set:" + spec["key"])
    if v is not None:
        return v, "saved"
    env = os.environ.get(spec["env"])
    if env is not None:
        return env, "env"
    return spec.get("default", ""), "default"


# ── Fitness/fatigue projector (CTL/ATL impulse-response) ─────────────────────
# The engine's core. Runalyze's `fitness`(CTL)/`fatigue`(ATL) are exponentially-weighted
# moving averages of daily TRIMP over ~42 / ~7 days. We reproduce that math so we can both
# reconstruct history AND roll fitness/fatigue *forward* under a planned training load —
# which is what makes "keep projected ACWR in band" plannable.
#
# Confidence (2026-06-14):
#  - STRUCTURE confirmed against my account: ACWR = ATL/CTL (Runalyze's 0.952 = 20/21
#    exactly), fitness/fatigue are TRIMP EWMAs, and they are whole-body (all sports' TRIMP feed
#    them — cross-training counts).
#  - SPANS are Runalyze's *documented defaults*: ATL=7d, CTL=42d, as a standard N-day EWMA
#    CTL_t = CTL_{t-1}·(1-α) + TRIMP_t·α with smoothing factor α = 2/(N+1) — see _ewma_step below.
#    (blog.runalyze.com/tutorial/runalyze-understanding-the-calculations)
#  - Reconstruction match at today (CTL 20.83/ATL 20.20 vs Runalyze 21/20) is consistent but
#    WEAK proof of τ on its own: the athlete's at a plateau (CTL≈ATL) where ACWR≈1 regardless of τ.
#    The τ values rest on Runalyze's docs, not this single point. RE-VALIDATE as daily snapshots
#    accrue — especially rebuild weeks where CTL and ATL diverge (the discriminating data).
#  - 2026-06-29 — FORMULA CORRECTED. The earlier code used α = 1−e^(-1/N), which is ~half the
#    real weight (CTL 0.0235 vs 0.0465, ATL 0.133 vs 0.25) → reconstruction undershot Runalyze and
#    the gap GREW with load (−1.6→−7.4 CTL over 06-15→06-28 on live data). Refitting against 14 days
#    of settled snapshots spanning rest+impulse days pinned the convention: α = 2/(N+1) with the SAME
#    N=42/7 reproduces BOTH curves to rmse 0.27/0.33 (every day within ±0.5 = the integer-rounding
#    floor). The 0.75/day rest-day ATL decay (64→48, 60→45) is TRIMP-independent and unambiguous.
#  - 2026-06-21 — VALIDATED on live production data at a divergent point: NAS reconstruction
#    CTL 23.98 / ATL 31.5 vs Runalyze 26 / 33 on a day with ATL≫CTL — real proof of the spans, not a
#    plateau coincidence (errors quoted were under the old factor; the spans 42/7 were right). Caveat on the self-test, not the model:
#    the latest snapshot is dated today while the last run was a day or two earlier, so it LEADS
#    the activity frontier. On a rest lead-day that's harmless (pure decay); but if the athlete runs and
#    haven't synced, the snapshot reflects a session the reconstruction lacks → a malformed
#    comparison that false-fails (this is exactly what a stale local copy showed: ATL err −14.33,
#    a phantom run reconciled by a single impulse fitting CTL and ATL at once — a data-coverage
#    artifact, never a model error). `_stc_projector` (§6k) therefore validates only LIKE-FOR-LIKE
#    (settled rest-day snapshots behind the frontier). Same day-ahead seam the §6j scorecard de-seams.
#  - Caveat: "default" — if the user changed the user's Runalyze calc settings, confirm and adjust.
TAU_CTL = 42  # days, "fitness" (CTL) EWMA span — Runalyze default
TAU_ATL = 7   # days, "fatigue" (ATL) EWMA span — Runalyze default


def _ewma_step(prev, value, span):
    """One day of Runalyze's CTL/ATL exponential moving average. `span` is the N-day window
    (42 fitness / 7 fatigue); the smoothing factor is the standard EWMA α = 2/(N+1) — NOT
    1−e^(-1/N). Validated against live snapshots 2026-06-29 to rmse 0.27/0.33 (see the block above)."""
    return prev + (value - prev) * (2.0 / (span + 1.0))


def _ewma_unstep(cur, value, span):
    """The inverse of `_ewma_step`: the state at the end of the day BEFORE one whose load `value`
    produced `cur`. §WKMEAN (0.68.2) reads a straddling week's lived days back from the plan's seed
    with it — the seed is the end-of-yesterday state, so the lived days' end-of-day points are
    recovered to float precision from the seed alone, with no second source of truth to drift from.
    Same α = 2/(N+1) as the forward step."""
    a = 2.0 / (span + 1.0)
    return (cur - a * value) / (1.0 - a)


def find_duplicates(db):
    """Likely-duplicate activities: same timestamp + distance + sport but different ids
    (e.g. a watch/Strava double-upload). Returns the list of duplicate ids to drop (keeps
    the lowest id of each group). Such dups inflate Runalyze's own fitness/fatigue too."""
    rows = db.execute(
        "SELECT id, date_time, distance, sport FROM activities WHERE date_time IS NOT NULL AND date_time != ''"
    ).fetchall()
    groups = {}
    for r in rows:
        key = (r["date_time"], round(r["distance"] or 0, 2), r["sport"])
        groups.setdefault(key, []).append(r["id"])
    drop = []
    for key, ids in groups.items():
        if len(ids) > 1:
            drop += sorted(ids)[1:]  # keep the first, drop the rest
    return drop


def manual_ignores(db):
    """Activity ids the user has manually flagged (near-dups / mis-tags the exact-match
    heuristic misses). Persisted in `ignored_activities`."""
    return {r["id"] for r in db.execute("SELECT id FROM ignored_activities").fetchall()}


def dropped_ids(db):
    """Every activity id excluded from the owned reconstruction: auto-detected exact
    duplicates ∪ the user's manual ignore-list. The single source of truth for de-dup —
    every projector/actuals consumer drops this set."""
    return set(find_duplicates(db)) | manual_ignores(db)


def daily_trimp_series(db):
    """{YYYY-MM-DD: summed TRIMP} across ALL sports (Runalyze's CTL/ATL are whole-body).
    Skips likely-duplicate activities so our reconstruction isn't double-counted."""
    drop = dropped_ids(db)
    out = {}
    for r in db.execute(
        "SELECT id, date, trimp FROM activities WHERE date IS NOT NULL AND date != '' AND trimp IS NOT NULL"
    ).fetchall():
        if r["id"] in drop:
            continue
        out[r["date"]] = out.get(r["date"], 0.0) + (r["trimp"] or 0.0)
    return out


def _date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def roll(daily, start, end, ctl0=0.0, atl0=0.0):
    """Walk start..end inclusive day by day, applying each day's TRIMP (0 on rest days).
    Returns a list of {date, trimp, ctl, atl, tsb, acwr} — the daily impulse-response curve."""
    from datetime import timedelta
    ctl, atl = ctl0, atl0
    series, cur = [], start
    while cur <= end:
        t = daily.get(cur.isoformat(), 0.0)
        ctl = _ewma_step(ctl, t, TAU_CTL)
        atl = _ewma_step(atl, t, TAU_ATL)
        series.append({
            "date": cur.isoformat(), "trimp": round(t, 1),
            "ctl": round(ctl, 2), "atl": round(atl, 2),
            "tsb": round(ctl - atl, 2), "acwr": round(atl / ctl, 3) if ctl else None,
        })
        cur += timedelta(days=1)
    return series


def reconstruct_history(db, end=None):
    """Reconstruct the fitness/fatigue curve from the first activity to `end` (today)."""
    daily = daily_trimp_series(db)
    if not daily:
        return []
    end = _date(end) if end else datetime.now().date()
    return roll(daily, min(_date(d) for d in daily), end)


def latest_snapshot(db):
    """The most recent Runalyze shape snapshot row (all columns), or None."""
    return db.execute(
        "SELECT * FROM shape_snapshots ORDER BY snapshot_date DESC LIMIT 1"
    ).fetchone()


# ── §PRO20 — the plan's seed is END-OF-YESTERDAY, not "today's snapshot" ──────────────────────
# `generate_block` rolls the projection from `today` INCLUSIVE — its own docstring states the
# contract: "only TODAY-ONWARD days are governed and projected from today (model A — no
# double-count)". That needs a seed that STOPS at the end of yesterday. Runalyze's snapshot for
# `today` does not: it has already advanced the EWMA through today with whatever TRIMP had landed
# when it was captured. So today gets applied TWICE — once by Runalyze, once by the roll.
#
# MEASURED on my live DB (2026-07-30), exact to the decimal — this is arithmetic, not inference:
#   07-28 settled at ATL 80. The 07-29 snapshot was captured 20:00Z, BEFORE that evening's run, and
#   read ATL 60 == _ewma_step(80, 0, 7) — i.e. today already applied as a REST day. Plan #70 was
#   seeded from it and the week's allowance came out 50.9 km (laid 47.3, with a 9.4 km Sunday long);
#   seeded from the settled state the same code allows 25.4 km. A 22-point ATL under-read doubled
#   the week, and the athlete was then told the athlete had "over-run" it.
#   The settled 07-29 snapshot later read ATL 82 == _ewma_step(80, 88, 7) with my real 88-TRIMP run
#   — and OVERWROTE the row (one row per day), erasing the evidence. `plans.inputs` is the only
#   surviving record of what a plan was actually built from.
# 13 of the 41 plans generated in July 2026 were built from an ATL the same-day snapshot later
# contradicted by 17–30 points — EVERY ONE in the same direction (seed low ⇒ ACWR low ⇒ week
# inflated). Never once the other way. A systematic bias, not sync noise.
# Post-run it fails the other way rather than not at all: a snapshot captured after the day's run
# already holds that load, and the roll then re-applies today, so the projection reads the week
# freer than it is (plan #71: wk1 proj_acwr 0.561, decaying a 93-TRIMP day it had already counted).
#
# FIX: seed from the newest snapshot dated STRICTLY BEFORE today, rolled forward over the locally
# known daily TRIMP to end-of-yesterday. Independent of WHEN any snapshot was captured, so the whole
# class dies rather than the one case — no clock races, no "is the day settled yet" heuristic.
# ⚠ Direction of the correction is NOT uniformly safe-ward, so it is measured, never assumed: pre-run
# it RAISES the seed ATL (tightens the governor), post-run it lowers it by one day's decay while also
# stopping the roll from double-decaying that day. See PROJECT_LOG §55 for the measured before/after.
# §SEED6 (0.78.3) — the seed is a snapshot only while the local history disagrees with it: see `plan_seed`.
# eVO₂max deliberately still comes from the NEWEST snapshot: it is a fitness read, not a load EWMA
# the roll re-applies, so the freshest is the right one — and pace zones (a pure function of it)
# stay put, keeping this change confined to the load axis.
def _own_load_state(daily, end):
    """§SEED6 — the engine's own CTL/ATL at the end of every day from the first day with TRIMP through `end`,
    at full precision: {iso: (ctl, atl)}. The same `_ewma_step` walk `reconstruct_history` does, unrounded.
    {} when there is no history or `end` precedes it."""
    if not daily:
        return {}
    cur, out, c, a = min(_date(d) for d in daily), {}, 0.0, 0.0
    while cur <= end:
        iso = cur.isoformat()
        t = daily.get(iso, 0.0)
        c, a = _ewma_step(c, t, TAU_CTL), _ewma_step(a, t, TAU_ATL)
        out[iso] = (c, a)
        cur += timedelta(days=1)
    return out


def plan_seed(db, today):
    """§PRO20 — the (vo2, ctl0, atl0, meta) a plan generated on `today` must be seeded from: the load
    state at the END OF YESTERDAY, which is what generate_block's roll-from-today-inclusive needs.

    A missing snapshot day (a failed sync) is BRIDGED by measurement — rolled forward over the local
    daily TRIMP with the same `_ewma_step` the projector is validated on — never by reading an older
    row as if it were "now". `meta` records the day seeded from and how many days were bridged, so the
    plan can say so instead of asserting freshness it can't know.

    §SEED6 — Runalyze publishes CTL/ATL as integers, so the seed jittered by up to ±0.5 from one day's
    row to the next. While the cleaned Runalyze rows agree with the engine's own EWMA over the local
    daily TRIMP to within SEED_OWN_TOL (rounding), the seed is the engine's own end-of-yesterday state at
    full precision, and meta["source"] reads "reconstruction"; when they disagree the seed is the cleaned
    Runalyze seed as before ("runalyze"). meta["own_gap"] is the largest disagreement in the window.

    Returns None when there is no snapshot at all (the caller's §FT5 cold-start path owns that case).
    When there is no snapshot dated BEFORE today (a first day / fresh install), falls back to the
    newest row verbatim — the pre-§PRO20 behaviour — and says so in meta["fallback"]."""
    newest = latest_snapshot(db)
    if not newest:
        return None
    # §SEED7 (0.93.2) — a BLANK ROW IS NEVER A BASE. While Runalyze withholds health data until a
    # consent is renewed, the stats it returns carry fitness 0 / fatigue 0 / eVO2max 0, and the sync
    # used to store that row as a reading. Such a row could become the base the seed is bridged from
    # (the walk adopts a row without a load reading as it stands, and a blank row among the window's
    # oldest is a candidate base like any other), and its zero eVO2max sent the pace anchor to the
    # cold-start race effort. The same lapse also blanked the stored TRIMP of every refreshed run,
    # which `sync_activities` now refuses. A row with no load reading (NULL on either axis,
    # or 0 on both) is now treated like a missing day: the window skips it and reaches further back,
    # and the bridge rolls over the measured days exactly as for a failed sync. eVO2max is read from
    # the newest row that holds one (meta["vo2_from"] names its date when that is not the newest row);
    # with none at all the newest row's value stands and §VO2SEED owns the fallback. `_seed_walk`'s
    # adoption of a row without a load reading stays, and is now unreachable from here.
    vo2, vo2_meta = newest["effective_vo2max"], {}
    vrow = db.execute(
        "SELECT snapshot_date, effective_vo2max FROM shape_snapshots WHERE effective_vo2max > 0 "
        "AND snapshot_date >= ? ORDER BY snapshot_date DESC LIMIT 1",
        ((_date(newest["snapshot_date"]) - timedelta(days=SEED_STALE_LOOKBACK_DAYS)).isoformat(),)).fetchone()
    if vrow:
        vo2 = vrow["effective_vo2max"]
        if vrow["snapshot_date"] != newest["snapshot_date"]:
            vo2_meta = {"vo2_from": vrow["snapshot_date"]}
    rows = db.execute(
        "SELECT snapshot_date, fitness, fatigue, captured_at FROM shape_snapshots WHERE snapshot_date < ? "
        "AND fitness IS NOT NULL AND fatigue IS NOT NULL AND NOT (fitness = 0 AND fatigue = 0) "
        "ORDER BY snapshot_date DESC LIMIT ?", (today.isoformat(), SEED_STALE_LOOKBACK_DAYS)).fetchall()
    _blank_sql = ("SELECT COUNT(*) FROM shape_snapshots WHERE snapshot_date < ? "
                  "AND (fitness IS NULL OR fatigue IS NULL OR (fitness = 0 AND fatigue = 0))")
    if rows:
        blank = db.execute(_blank_sql + " AND snapshot_date >= ?",
                           (today.isoformat(), rows[-1]["snapshot_date"])).fetchone()[0]
    else:
        blank = db.execute(_blank_sql, (today.isoformat(),)).fetchone()[0]
    blank_meta = {"blank_skipped": blank} if blank else {}
    if not rows:
        if blank:
            # rows before today exist but none holds a load reading: the engine's own state is the seed
            yday0 = today - timedelta(days=1)
            own0 = _own_load_state(daily_trimp_series(db), yday0).get(yday0.isoformat())
            if own0:
                return (vo2, own0[0], own0[1],
                        {"from": yday0.isoformat(), "bridged_days": 0, "source": "reconstruction",
                         "fallback": "no load reading before today — seeded from the engine's own load state",
                         **vo2_meta, **blank_meta})
        return (vo2, newest["fitness"] or 0.0, newest["fatigue"] or 0.0,
                {"from": newest["snapshot_date"], "bridged_days": 0, "source": "runalyze",
                 "fallback": "no snapshot before today — seeded from the newest row",
                 **vo2_meta, **blank_meta})
    # §SEED2 (0.63.2) — a snapshot captured BEFORE a run of its own day reached Runalyze is stale: it
    # describes a day that had not finished landing. The live case: the nightly captured Sunday's
    # row at 22:30, the long run was uploaded at 01:00, and Monday's plan seeded from a Sunday with
    # no long run in it (CTL 70 / ATL 54 for a true 79 / 101) — a week 5 km short and a long run
    # 1.1 km short. The engine has both stamps, so the row is skipped, the last trustworthy row
    # taken, and the gap bridged by measurement exactly as a missing day is. If every row in the
    # window is stale, the §SEED3 walk below judges the stale rows (§SEED4) and the plan says so.
    live = [r for r in rows if not _snapshot_stale(db, r["snapshot_date"], r["captured_at"])]
    skipped = len(rows) - len(live)
    unresolved = not live
    # §SEED3 (0.65.2) — a snapshot that does not match the athlete's own runs is TAINTED. Runalyze's
    # fitness/fatigue are its sums over ITS activity list; a watch upload that lands twice puts the
    # run into them twice (the 09-10 progression run: CTL 88 / ATL 143 for a true 80 / 99, and the
    # next plan cut Saturday from 11.6 km to 5.1). The engine has the same EWMA and its own
    # de-duplicated daily TRIMP, and over 82 consecutive days the two agree within 0.8 (ATL) and
    # 0.9 (CTL) at the 95th percentile. So the window is walked oldest to newest: each row is
    # compared with the last trusted row rolled forward over the measured days between them; one
    # that sits further than SEED_TAINT_TOL away on either axis is skipped, and the seed is the
    # last trusted row bridged to yesterday exactly as a missing day is. A row without a load
    # reading is adopted as it stands — there is nothing to compare. The base is chosen among the
    # window's oldest rows (§SEED5 below); a duplicate older than the window is the readiness banner's job.
    # §SEED4 (0.68.1) — when EVERY row in the window is stale the walk runs over the stale rows
    # instead of the newest one being adopted unchecked. The live case, 2026-09-11 20:24 UTC: a
    # Runalyze route refresh re-synced eleven old runs, the stale test (then keyed on our own sync
    # stamp) marked all fourteen rows, and the fallback took the 09-10 row verbatim — the doubled one
    # this same walk had skipped that morning (plans 199/200 → 79.7 / 99.3; plan 201 → 88 / 143, no
    # Saturday, no long run). A stale row that is in fact complete passes the walk; one missing a run
    # fails it by that run's load and is bridged, which is what the stale rule would have done.
    # §SEED5 (0.74.3) — the window's oldest row is no longer trusted by assumption. §SEED3 anchored
    # the walk on it, which is right while the taint sits INSIDE the window: the row before it exposes
    # it. On 2026-09-24 the doubled 09-10 row (CTL 88 / ATL 143 for a true 80 / 99) turned fourteen
    # days old and became the window's oldest row itself; the walk rolled forward from the doubled
    # state, every later row sat further than the tolerance from that roll, thirteen of thirteen were
    # skipped, and plan 273 seeded from 09-10 bridged thirteen days: CTL 96.3 / ATL 113.3 for a true
    # 92 / 112, and the week grew (Thu 10.8 → 11.6 km, Sat 9.5 → 10.1). A day later the row left the
    # window and the seed healed by itself; every regeneration on the trap day repeated it.
    # Now the base is whichever of the window's SEED_ANCHOR_CANDIDATES oldest rows the rest of the
    # window agrees with best: the walk is run from each, the rows every candidate judges (from the
    # fourth on) are counted, the fewest tainted wins, ties go to the oldest — so a clean window and a
    # short one behave exactly as before, and a tainted edge row (or two) is rejected as the base and
    # counted among the skipped rows. Three tainted rows at the edge still trap for a day (the log
    # says so). Measured on the live copy: 22 and 23 Sep unchanged (the oldest row, 1 tainted);
    # 24 Sep anchors on 09-11, seeds 09-23 verbatim, 1 tainted.
    chain = list(reversed(live if live else rows))
    # §SEED6 (0.78.3) — THE SEED IS THE ENGINE'S OWN LOAD STATE WHILE RUNALYZE AGREES TO ROUNDING.
    # Runalyze publishes CTL and ATL as integers and each day's row carries its own ±0.5 rounding
    # error, so a seed read from the rows jittered day to day and the jitter reached sessions weeks
    # ahead: on a follow-the-plan simulation from the live copy (19 Oct → 5 Dec 2026) the 3 Nov
    # interval session flipped 12.8 ↔ 13.7 km on up to 7 regenerations, the 5 Nov threshold run fell
    # to easy once, and 110–173 sessions moved by 0.1–0.5 km per run, with no new input. Measured on
    # the same copy, the engine's own EWMA over the de-duplicated daily TRIMP (from the first
    # activity, 2021-10-17) matches all 125 Runalyze rows (15 Jun–18 Oct 2026) within ±0.50 except
    # 2026-09-06 (stale row) and 2026-09-10 (doubled upload), both of which §SEED2/§SEED3 already
    # skip; the largest residual over the 123 clean rows is 0.499. Runalyze's number is the engine's
    # own number rounded. So when every row the walk trusts sits within SEED_OWN_TOL of the engine's
    # state on its own date, the seed is that state, unrounded. The test is over the WINDOW (the
    # trusted rows of the last 14), not one day: the decision then changes only when a disagreeing
    # row enters or leaves the window, so an episode costs at most two switches (a single-day test
    # was measured to toggle six times on an injected disagreement). §SEED2–5 still choose and clean
    # the rows; when Runalyze disagrees beyond rounding (a run the local data lacks, a correction
    # Runalyze made) the plan is seeded exactly as before. The cost: the seed now also depends on
    # the local history being complete from the first activity.
    daily = daily_trimp_series(db)
    best = None
    for k in range(min(SEED_ANCHOR_CANDIDATES, len(chain))):
        trusted, tainted, contested, kept = _seed_walk(chain, k, daily)
        if best is None or contested < best[2]:
            best = (trusted, tainted + k, contested, kept)
    prior, tainted, kept = best[0], best[1], best[3]
    ctl, atl = prior["fitness"] or 0.0, prior["fatigue"] or 0.0
    seeded_from, yday = _date(prior["snapshot_date"]), today - timedelta(days=1)
    bridged = 0
    if seeded_from < yday:
        daily = daily if daily is not None else daily_trimp_series(db)
        cur = seeded_from + timedelta(days=1)
        while cur <= yday:
            t = daily.get(cur.isoformat(), 0.0)
            ctl, atl = _ewma_step(ctl, t, TAU_CTL), _ewma_step(atl, t, TAU_ATL)
            cur, bridged = cur + timedelta(days=1), bridged + 1
    meta = {"from": prior["snapshot_date"], "bridged_days": bridged, "fallback": None,
            "stale_skipped": skipped, "tainted_skipped": tainted,
            **({"stale_unresolved": True} if unresolved and skipped else {}),
            **vo2_meta, **blank_meta}
    own = _own_load_state(daily, yday)
    res = []
    for r in kept:
        if r["fitness"] is None or r["fatigue"] is None:
            continue
        oc, oa = own.get(r["snapshot_date"], (0.0, 0.0))
        res.append(max(abs(r["fitness"] - oc), abs(r["fatigue"] - oa)))
    own_gap = max(res) if res else None
    if yday.isoformat() in own and own_gap is not None and own_gap <= SEED_OWN_TOL:
        meta.update({"source": "reconstruction", "runalyze": [round(ctl, 2), round(atl, 2)],
                     "own_gap": round(own_gap, 3)})
        ctl, atl = own[yday.isoformat()]
    else:
        meta.update({"source": "runalyze", "own_gap": round(own_gap, 3) if own_gap is not None else None})
    return (vo2, ctl, atl, meta)


def _seed_walk(chain, start, daily):
    """§SEED3's walk from `chain[start]`: each later row is compared with the last trusted row rolled
    forward over the measured daily TRIMP between them and skipped when it sits further than
    SEED_TAINT_TOL away on either axis; a row without a load reading is adopted as it stands.
    Returns (last trusted row, rows skipped, rows skipped among those every anchor candidate judges —
    chain index SEED_ANCHOR_CANDIDATES onward — which is what §SEED5 compares the candidates on, every
    row the walk trusted in order — what §SEED6 compares with the engine's own state)."""
    trusted, tainted, contested = chain[start], 0, 0
    kept = [chain[start]]
    for i in range(start + 1, len(chain)):
        r = chain[i]
        if (trusted["fitness"] is None or trusted["fatigue"] is None
                or r["fitness"] is None or r["fatigue"] is None):
            trusted = r
            kept.append(r)
            continue
        ctl, atl = trusted["fitness"], trusted["fatigue"]
        cur, rd = _date(trusted["snapshot_date"]) + timedelta(days=1), _date(r["snapshot_date"])
        while cur <= rd:
            t = daily.get(cur.isoformat(), 0.0)
            ctl, atl = _ewma_step(ctl, t, TAU_CTL), _ewma_step(atl, t, TAU_ATL)
            cur += timedelta(days=1)
        if abs(r["fitness"] - ctl) <= SEED_TAINT_TOL and abs(r["fatigue"] - atl) <= SEED_TAINT_TOL:
            trusted = r
            kept.append(r)
        else:
            tainted += 1
            if i >= SEED_ANCHOR_CANDIDATES:
                contested += 1
    return trusted, tainted, contested, kept


SEED_STALE_LOOKBACK_DAYS = 14   # §SEED2 — how far back a trustworthy snapshot is looked for; §SEED7 also bounds the
#                                 eVO2max look-back from the newest row with it (beyond, §VO2SEED decides)
SEED_TAINT_TOL = 3.0            # §SEED3 — a snapshot further than this from the engine's own roll of the last
#                                 trusted row, on CTL or ATL, is tainted and skipped (Runalyze rounds both to integers)
SEED_ANCHOR_CANDIDATES = 3      # §SEED5 — how many of the window's oldest rows are tried as the walk's base; the one
#                                 the rest of the window agrees with best wins (fewest skipped rows), ties to the oldest
SEED_OWN_TOL = 0.6              # §SEED6 — a trusted row further than this from the engine's own load state on its
#                                 own date, on CTL or ATL, means Runalyze knows something the local data does not;
#                                 Runalyze rounds both to integers, so rounding alone stays within 0.5 (max 0.499
#                                 measured over 123 clean rows, Jun–Oct 2026)


def _snapshot_stale(db, snapshot_date, captured_at):
    """A snapshot is stale when an activity dated on or before its day reached Runalyze AFTER the
    snapshot was captured — the day it describes had not finished landing. The upload stamp is
    Runalyze's own `created_at` on the activity payload (epoch seconds, UTC); a row without one (a
    bare fixture, a payload from before the field) falls back to our `synced_at`. §SEED4 (0.68.1):
    the test used to read `synced_at` alone, and a re-sync that refreshes an old activity's metadata
    rewrites that stamp — Runalyze rewrites every member of a recurring route when a new run joins
    it, so the evening of 2026-09-11 eleven runs from as far back as 2025-10 carried a sync stamp
    newer than every snapshot in the window, on a day nothing had landed late. `captured_at` is
    ISO-8601 UTC and is compared as an epoch. A db without the columns (a bare fixture) has no
    stale rows."""
    if not captured_at:
        return False
    try:
        cap = datetime.fromisoformat(str(captured_at).replace("Z", "+00:00"))
        if cap.tzinfo is None:
            cap = cap.replace(tzinfo=timezone.utc)
        epoch = cap.timestamp()
    except ValueError:
        return False
    try:
        row = db.execute(
            "SELECT 1 FROM activities WHERE date <= ? AND CAST(COALESCE(json_extract(raw, '$.created_at'), "
            "strftime('%s', synced_at)) AS REAL) > ? LIMIT 1", (snapshot_date, epoch)).fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row)


def project_forward(planned, ctl0, atl0, start_date):
    """Engine-facing: roll fitness/fatigue FORWARD under a planned load.
    `planned`: {YYYY-MM-DD: TRIMP} for future days (missing days = rest = 0). Seeds from
    whatever CTL/ATL the caller passes as `ctl0`/`atl0` — since §PRO20 that is the
    end-of-yesterday snapshot, bridged by measurement, never today's own (already-advanced)
    snapshot. Returns the projected daily curve, which is what the governors read the
    end-of-week ACWR off when bounding how much a week may still grow."""
    if not planned:
        return []
    start = _date(start_date)
    end = max(_date(d) for d in planned)
    return roll(planned, start, end, ctl0=ctl0, atl0=atl0)


# ── §SJ split sessions ("1+1") — several recordings, one session (PROJECT_LOG §30) ─────
# The athlete deliberately records a mixed session as separate parts (easy body saved, fresh recording
# for the strides) so neither part pollutes the other's numbers — the right instinct watch-side; the
# engine must read the parts back as ONE session. Groups are DERIVED at read time (a pure function
# over one day's owned rows) — activity rows are Runalyze's raw truth and are never merged at rest.
SJ_MAX_GAP_MIN = 30   # a save-and-restart between parts is minutes; a real morning/evening double is
#                       hours apart. Overlapping recordings NEVER join (same-instant duplicate-source
#                       pairs exist in the athlete's history under different TZ spellings — a restart starts
#                       after the previous part ended).
SJ_PART_MIN_S = 180   # a grouped part's own §RD floor: the GROUP supplies the context RD_MIN_RUN_S


def _sj_col(r, key):
    """Tolerant column read for sqlite3.Row/dict mixes (minimal det fixtures omit columns)."""
    try:
        return r[key]
    except (KeyError, IndexError):
        return None


def _session_groups(rows):
    """§SJ — split-session ("1+1") grouping: owned run rows → time-ordered groups, each group one
    LOGICAL session. Pure + deterministic (testable without a DB). Rules:
      • only same-DATE rows group (cross-midnight is a non-goal);
      • within a date, rows sort by (date_time, id) and consecutive rows JOIN when the recording gap
        0 ≤ start(next) − end(prev) ≤ SJ_MAX_GAP_MIN — end from elapsed_time (wall clock), falling
        back to duration; chains (wu + reps + cd as three recordings) join transitively;
      • a NEGATIVE gap (overlap) never joins: a restart starts after the previous part ended —
        overlap means duplicate-source rows (the athlete's 2023 history has same-instant pairs under
        different TZ spellings);
      • a blank/unparseable date_time never joins (the dedup blank-timestamp posture), nor does a
        naive/aware timestamp mix (the gap is not computable — honesty over guessing).
    Callers drop-filter (ignored/deleted) BEFORE grouping so an ignored part leaves cleanly.
    Returns a list of groups (each a time-ordered list of the input rows), dates ascending."""
    from datetime import datetime as _dtt

    def ts(r):
        v = _sj_col(r, "date_time")
        try:
            return _dtt.fromisoformat(v) if v else None
        except ValueError:
            return None

    by_date = {}
    for r in rows:
        if _sj_col(r, "date"):
            by_date.setdefault(r["date"], []).append(r)
    out = []
    for d in sorted(by_date):
        day = sorted(by_date[d], key=lambda r: (_sj_col(r, "date_time") or "", _sj_col(r, "id") or 0))
        cur = [day[0]]
        for nxt in day[1:]:
            prev = cur[-1]
            pt, nt = ts(prev), ts(nxt)
            gap = None
            if pt and nt:
                try:
                    gap = (nt - pt).total_seconds() - \
                          (_sj_col(prev, "elapsed_time") or _sj_col(prev, "duration") or 0)
                except TypeError:                      # naive vs tz-aware mix — not computable
                    gap = None
            if gap is not None and 0 <= gap <= SJ_MAX_GAP_MIN * 60:
                cur.append(nxt)
            else:
                out.append(cur)
                cur = [nxt]
        out.append(cur)
    return out


# ── Plan engine v1 (deterministic; §6) ──────────────────────────────────────
# Owns the numbers. Pace zones from effective VO2max (Daniels VDOT — validated to
# reproduce Runalyze's 5k prognosis exactly), session load estimated as TRIMP, and weekly
# progression bounded so projected ACWR stays under the soft cap.
ACWR_SOFT = 1.25   # planning target ceiling (margin under the hard limit)
ACWR_HARD = 1.30   # never exceed (the model has error near the boundary, §6a-bis)
# SH-112 — once §JR sheds runs, a lower total can merge load into a less safe lay; step and re-judge.
LAY_STEP_FRAC = 0.01
# §PRO8 — low-CTL soft-ceiling floor [[governor-lever-retune]]. ACWR is a RATIO (ATL/CTL): at low
# chronic load its denominator is tiny, so the settled end-of-week ratio becomes hypersensitive and the
# SOFT ceiling permits only ~maintenance load — riding it (assertive) plateaus CTL near its current value
# instead of building (verified on live.db: even full-ceiling assertive topped at CTL ~31 / 27 km, the
# plan projecting the athlete LESS fit on race day). The fix: when judging the SOFT (end-of-week, settled)
# ceiling only, floor the CTL denominator at this value — the chronic-load level below which the ACWR
# soft signal is unreliable. This lets the settled-week ceiling rise toward demonstrated tolerance.
# CRITICAL — it ONLY touches the soft eow decision: the in-week PEAK hard cap (ACWR_HARD) and
# CTL_RAMP_MAX stay on the RAW CTL, so they remain the true acute-spike + chronic-growth brakes (verified:
# under the floor, real ACWR rides UP TO 1.30 — the hard cap — and no further; it is the new binding
# ceiling). Displayed/historical ACWR stays RAW (honest). OPT-IN: only the live ASSERTIVE plan passes it
# (caution stays byte-identical, default off ⇒ every constructed test is unchanged). My call
# 2026-06-30 (the masters/post-illness acute safety = the raw peak + ramp, both preserved).
ACWR_SOFT_CTL_FLOOR = 45.0
# §PRO10 — progressive-overload floor on the ASSERTIVE ceiling (2026-07-23, my call: "I can't
# see the logic of a plan that establishes a peak CTL this far from the race"). The ceiling is STATE-
# based (a ratio of the carried CTL), so riding it has a fixed point: at the athlete's chronic load the soft
# test allows ~maintenance+ε, down weeks hand the ε back, and the 19 projected weeks Aug→Nov drew CTL
# 44→45 — a plan honestly claiming the athlete won't get fitter (verified on plan 58: every non-down week
# pinned at eow_soft≈1.25 against the floored denominator, i.e. ATL_end ≈ 1.25×ACWR_SOFT_CTL_FLOOR,
# CTL equilibrium ≈ the floor itself; §PRO8 raised the old ~31 fixed point to ~45, it didn't remove
# it). The fix: a BUILDING week's allowance may not be soft-clipped below (1+PROG_RAMP)× the last
# realised non-down week's load — progressive overload as a floor on the SOFT test only. The acute
# brakes are UNTOUCHED and always clip the floor: in-week PEAK ≤ ACWR_HARD on RAW CTL, CTL_RAMP_MAX,
# §PRO6 forced deloads (near-ceiling weeks still count and still force recovery every
# MESO_MAX_HARD+1), §PRO9 long +10%, §3.1 bio cap. So growth = min(6%/wk, what the hard caps afford)
# — compounding, not equilibrium, with every safety line intact. Assertive building weeks only
# (base/build/bridge; peak trims into specificity by design, taper is a deliberate drop, down/forced-
# deload weeks keep their troughs — which themselves rise as last_nondown rises). Caution passes no
# floor ⇒ byte-identical. Weeks the floor actually lifted carry `prog_ridden` (honest label: the
# drawn trajectory assumes continued clean absorption).
PROG_RAMP = 0.06           # ≥6%/wk over the last realised non-down load — the classic conservative
#                            progression band (the athlete's absorbed-but-unproductive June ramp ran ~26%/wk;
#                            eVO₂ stayed flat — that audit is why this is 6, not 10)
# §TP — THE TRIMP PRICE LADDER: what one minute in each zone COSTS, in TRIMP. The engine solves in
# TRIMP space (the governors bound load) and pays out in KILOMETRES, so this table is the exchange
# rate between the two. Every prescribed km in the plan is priced through it, and nothing else.
#
# It is not a free parameter. Runalyze's `activities.trimp` — the number the whole measured side of
# this engine runs on — IS Banister TRIMP, and I fitted it: over 1,037 of the athlete's runs with HR,
# `TRIMP/min = HRr·k·e^(b·HRr)`, `HRr = (HR − rest)/(max − rest)`, fits with RMSE 0.068 TRIMP/min
# (median abs error 0.033) at rest 44.2, HRmax 189.1, k 0.6374, b 1.9255 — i.e. the textbook male
# coefficients (0.64, 1.92) and this athlete's own HR envelope. So a per-minute literal here is an
# implicit claim about HEART RATE, and can be checked against what the athlete actually shows.
#
# The old ladder (easy 1.3 · long 1.4 · marathon 1.8 · threshold 2.6 · interval 3.2) inverts to
# claimed average HRs of 134 / 137 / 148 / 164 / 174. Measured against that, two independent ways —
# (a) 914 min of §RD segment decodes since 2026-08-01, duration-weighted, and (b) an HR-vs-pace
# regression (n=29 runs ≥4 km since 2026-07-20, HR = 58.0 + 9.72·km/h) evaluated at the plan's own
# zone paces and run back through the Banister fit — the ladder was RIGHT AT THE TOP AND WRONG AT THE
# BOTTOM:
#     easy       claimed HR 134   measured 143–144   1.3 → 1.65   (26% low)
#     marathon   claimed HR 148   measured 150–154   1.8 → 2.10   (17% low)
#     threshold  claimed HR 164   measured 160–162   2.6 → 2.55   (already right)
#     interval   claimed HR 174   measured 168–173   3.2 → 3.10   (already right)
# The original comment said it: "calibrated from my easy runs (HR≤135 → ~1.1–1.5/min)". That is a
# band the athlete has left — easy is now run at 141–147. For 1.3/min to be TRUE, easy would have to be
# run at ~7:40/km — 51 s/km slower than the plan prescribes.
# ⛔ This is why the "just scale the whole ladder" fix is WRONG and was not taken: uniform ×1.246
# would have put threshold at 3.24 and interval at 3.99, breaking the two rungs that were accurate.
#
# WHAT IT COST, measured on the live plan (2026-08-31, plan 119's own week): the week prescribed
# 54.0 km / 367 min against a 494-TRIMP budget for work that actually costs 629 — and the athlete ran
# it (+8.7% km, +32 min) for 647 TRIMP. Of the +153 TRIMP overshoot, +135 (88%) was this table and
# +18 (12%) was the overrun. Realised peak ACWR 1.377 against a plan projecting 1.205. ONE table, BOTH
# symptoms: the §SYM-A ledger's 36–57%-low CTL forecast, and realised ACWR landing above the ceiling
# the week was sized to respect. Across the remaining block the old price under-charged by +24.4%;
# this one is +1.7%.
# ⚠ It prices the PLAN only. `daily_trimp_series` sums Runalyze's MEASURED trimp, so CTL/ATL history,
# the drift charts and the §SYM-A ledger never touch this table — correcting it cannot rewrite history.
# ⚠ CALIBRATED ON ONE ATHLETE'S HR ENVELOPE. The rungs are Banister evaluated at that athlete's zone
# HRs; another
# runner's HRmax/HRrest give a different table. The general form is to fit (rest, max, k, b) per athlete
# from their own `activities` and evaluate at each zone's HR anchor — 4 free parameters over 1,037 rows.
# Not built: this release fixes the price, it does not yet derive it. [[acwr-peak-veto-and-easy-trimp-calibration]]
# ⚠ THE `long` RUNG IS CURRENTLY UNREACHABLE FROM THE PLAN PATH, and that is a pre-existing fact this
# release names rather than changes. `_distribute_week` slices ONE easy budget across the week and lays
# every plain run — the long run included — at `EASY_TRIMP_PER_MIN`; the long run is simply the biggest
# slice, carrying `kind="long"` and no `zone`. Instrumented: over a real assertive block `trimp_per_min`
# is asked only for "easy" and "threshold", never "long". So this rung prices nothing today. It is set
# to the athlete's MEASURED long-run cost anyway (cardiac drift over the trailing corpus: runs >80 min
# sit +2.1 bpm above their own pace-predicted HR, ≈ +4% on the rung — 1.65 → 1.72; the old ladder's
# 1.4-over-1.3 implied +7.7%, which the drift data does not support) so that the day something does
# reach for it, it gets a number that was measured rather than inherited. Wiring the long run onto its
# own rung is a REAL change — it would shorten long runs ~4% and it touches every km↔TRIMP conversion,
# all of which are denominated in the single easy rate — and it is not in this release.
# det/trimp-price holds both halves: the rung's value, and the fact that the plain path uses `easy`.
TRIMP_PER_MIN = {"easy": 1.65, "long": 1.72, "marathon": 2.10, "threshold": 2.55, "interval": 3.10}
EASY_TRIMP_PER_MIN = TRIMP_PER_MIN["easy"]   # the km↔TRIMP exchange rate (21 readers); ONE source of truth
EASY_PACE_FRAC = 0.72      # fraction of vVO2max for easy running (top of the easy zone; sits just under LT1)

# §3.4 — LT1 (aerobic threshold) as the PACE-anchored easy bar (ENGINE_SCIENCE.md §3.4 + the §6.3 decision:
# pace is the intensity anchor, HR the cross-check). Davis: LT1 ≈ 80% of 5k PACE (velocity), and easy runs
# must sit BELOW LT1. We derive it from the CURRENT effective VO2max so the bar MOVES with fitness (a
# detrained rebuild gets a slower LT1, not a stale fast one — the fix for §3.4's "fitness-tracking" ask).
V5K_VVO2MAX_FRAC = 0.95    # 5k velocity ≈ this × vVO2max (Daniels; a masters 5k runs a touch under vVO2max)
LT1_5K_FRAC = 0.80         # Davis: LT1 velocity ≈ 80% of 5k velocity → LT1 ≈ 0.76·vVO2max (easy < LT1 < MP)
MARATHON_PACE_FRAC = 0.81  # fraction of vVO2max at marathon pace — ONE definition, shared by the
                           # displayed zone grid (rounded to sec/km) and §FT1's speed axis (unrounded,
                           # §33f-11): the two must never drift apart, they describe the same pace
HALF_PACE_FRAC = 0.85
HALF_FINISH_MAX_MIN = 35
THRESHOLD_PACE_FRAC = 0.88
INTERVAL_PACE_FRAC = 0.97  # fraction of vVO2max at interval pace (the grid's fastest zone)
CRUISE_REP_MIN = 8
CRUISE_JOG_MIN = 2

# §RF — THE LONG RUN'S FINISH FOLLOWS THE RACE THE WEEK BUILDS TOWARD. The same resolved `race_type`
# stamp that sets §LRDIST's limit chooses the finish, so a build that runs on to a later marathon keeps
# the marathon prescription and every other road is untouched. The first ruling: a half build
# keeps the marathon finish's weeks and progression, but runs and prices that finish at half pace. Its
# TRIMP and eq-km prices interpolate between the existing marathon and threshold endpoints by pace
# fraction; recalibrating either endpoint therefore moves the half with it. The half zone stays OUT of
# HARD_ZONES: like marathon pace, it sits below threshold and is specific rather than polarized-hard work.
# The second ruling: a 10 km or 5 km quality week drops the attached finish before the easy budget
# is split. Its former load stays easy, while the §ROT day carries cruise intervals instead. Assertive
# weeks take them at EVEN rotation positions (odd positions keep the continuous threshold run); caution
# takes them on every week that used to lay the finish. The same four clips, day choice, TRIMP-neutral
# carve, race exclusions and eq ceiling apply. Work is whole CRUISE_REP_MIN reps separated by
# CRUISE_JOG_MIN jogs, with a full cool-down; fewer than two reps leaves the day easy. `rot` remains
# the assertive rotation position alone: a caution cruise is recognised by its repeated work and
# recovery blocks, so §H2 and the week-eq check can un-carve it before stripping any other quality.
# A pulled deload re-seats the rotation and then resolves the moved week's finish and intent again.
# The half finish takes the smallest of its scheduled minutes, DAVIS_THU_T_SHARE of the shape's
# week km at half pace, and HALF_FINISH_MAX_MIN. The shape's km are known before the week is split,
# unlike the laid km, so this cap cannot feed back into its own basis. The finish's unused TRIMP
# stays in the easy budget; the governor's week charge does not move. The absolute cap is a
# judgement on the conservative side of fast-finish long-run practice.
# On a runs-ceiling-bound 10 km or 5 km week, polarized room alone can otherwise refuse the whole
# threshold carve. When every other clip, the day and the week-eq ceiling admit the minimum carve,
# whole VO₂ work reps come off until it fits, with their TRIMP returned to that session's easy
# cool-down. Fewer than two remaining VO₂ reps vetoes the adjustment. A shorter-race week whose
# runs all sit at that race's time limit keeps the "no long run this week" label: none is the long run.
_HALF_INTERP = ((HALF_PACE_FRAC - MARATHON_PACE_FRAC)
                / (THRESHOLD_PACE_FRAC - MARATHON_PACE_FRAC))
TRIMP_PER_MIN["half"] = (TRIMP_PER_MIN["marathon"] + _HALF_INTERP
                         * (TRIMP_PER_MIN["threshold"] - TRIMP_PER_MIN["marathon"]))

# (§FORM1 2026-08-18 — the §6e banked-week machinery is GONE: graduation, the earned volume lift,
# the 6th-run unlock, and the regime's banked-streak clause all judged plan OBEDIENCE, not the body.
# A travel week — 30.1 km run and cleanly absorbed against a 5-run lay — zeroed a 3-week streak and
# collapsed the assertive road into a 13 km/wk detraining re-base (live, 2026-08-18). My
# ruling: the plan follows MEASURED form toward the objective; conservative posture is entered on
# body evidence only (medical hold / stop-symptom — see training_regime). Volume responsiveness
# lives in §PRO5's measured-vs-projected ride; frequency spreads live in §PRO9; nothing is "earned"
# by adherence bookkeeping any more.)

RUN_MIN_KM = 2.5   # §JR — no prescribed run below this (my call 2026-07-05, after the ACWR brake


def _easy_km(trimp, easy_pace_sec, price=None):
    """The km an easy run sized at `trimp` publishes: the lay rounds TRIMP to 0.1, then to the nearest
    whole minute, then km to 0.1 (SH-122). `price` is the easy rung; None reads the one in force."""
    price = EASY_TRIMP_PER_MIN if price is None else price
    return round(round(round(trimp, 1) / price) * 60 / easy_pace_sec, 1)


def _short_pub_km(trimp, easy_pace_sec, cap=None, price=None):
    """The km a SHORT easy run sized at `trimp` publishes in `_distribute_week`'s lay (SH-122): TRIMP to
    0.1, clamped to `cap` (TRIMP, to 0.1), whole minutes, km to 0.1, then a minute off at a time while
    the km is over the cap's own km. `price` as in `_easy_km`."""
    price = EASY_TRIMP_PER_MIN if price is None else price
    if cap is None:
        return _easy_km(trimp, easy_pace_sec, price)
    mins = round(min(round(trimp, 1), round(cap, 1)) / price)
    km = round(mins * 60 / easy_pace_sec, 1)
    cap_km = cap / price * 60.0 / easy_pace_sec
    while mins > 0 and km > cap_km + 1e-9:
        mins -= 1
        km = round(mins * 60 / easy_pace_sec, 1)
    return km


def _run_pub_trimp(easy_pace_sec):
    """§JR — `_run_pub_trimp_at` at the easy rung in force (SH-151: the cache is keyed on the price
    as well as the pace, so a price published while a plan is laid can never serve the old floor)."""
    return _run_pub_trimp_at(easy_pace_sec, EASY_TRIMP_PER_MIN)


@functools.lru_cache(maxsize=256)
def _run_pub_trimp_at(easy_pace_sec, price):
    """§JR — the least easy TRIMP whose run PUBLISHES at RUN_MIN_KM or more (SH-122). The lay rounds
    TRIMP to 0.1, then to the nearest whole minute, then km to 0.1, so the published km is not RUN_MIN_KM's
    own TRIMP: at 6:10/km, 2.5 km is 15.4 min, which lays as 15 min and publishes 2.4 km; at 6:30/km,
    15.9 min of TRIMP already lays 16 min and publishes 2.5 km. This walks a 0.01 TRIMP grid up to the
    first value whose published km reaches RUN_MIN_KM and adds one step, so a share sized at it survives
    float error and the tie of the 0.1 rounding. The published km never falls as TRIMP rises, so every
    TRIMP above it publishes at least RUN_MIN_KM."""
    x = math.floor(0.8 * RUN_MIN_KM * easy_pace_sec / 60.0 * price * 100) / 100
    while _easy_km(x, easy_pace_sec, price) < RUN_MIN_KM - 1e-9:
        x = round(x + 0.01, 2)
    return round(x + 0.01, 2)


def _short_cap_pub_trimp(easy_pace_sec):
    """§JR — `_short_cap_pub_trimp_at` at the easy rung in force (keyed on the price, SH-151)."""
    return _short_cap_pub_trimp_at(easy_pace_sec, EASY_TRIMP_PER_MIN)


@functools.lru_cache(maxsize=256)
def _short_cap_pub_trimp_at(easy_pace_sec, price):
    """§JR — the least short-day cap (TRIMP, on a 0.01 grid) under which a short easy run still publishes
    RUN_MIN_KM (SH-122). A short day held at its cap is laid through `_short_pub_km`: whole minutes, then a
    minute off while the km is over the cap's own km. Where whole minutes jump past RUN_MIN_KM (at 5:44/km,
    14 min is 2.4 km and 15 min is 2.6 km), the cap's own km has to reach the larger value, so this sits above
    RUN_MIN_KM's TRIMP. The published km never falls as the cap rises, so every cap above it publishes
    RUN_MIN_KM or more."""
    x = math.floor(0.8 * RUN_MIN_KM * easy_pace_sec / 60.0 * price * 100) / 100
    while _short_pub_km(x, easy_pace_sec, x, price) < RUN_MIN_KM - 1e-9:
        x = round(x + 0.01, 2)
    return x


def _run_min_trimp(easy_pace_sec):
    """§JR — the floor the shed test reads: RUN_MIN_KM's own TRIMP, raised to _run_pub_trimp where the
    rounding would publish a run sized at it under RUN_MIN_KM (SH-122). It never falls, so a week the
    test kept before keeps its days."""
    return max(RUN_MIN_KM * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN, _run_pub_trimp(easy_pace_sec))


def _vo2_at_v(v):  # Daniels: VO2 cost (ml/kg/min) at velocity v (m/min)
    return -4.60 + 0.182258 * v + 0.000104 * v * v


def _v_at_vo2max(vo2max):  # velocity (m/min) at VO2max
    lo, hi = 100.0, 500.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if _vo2_at_v(mid) > vo2max:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def pace_zones(vo2max):
    """Training pace zones (sec/km) from effective VO2max, as fractions of vVO2max."""
    if not vo2max:
        return {}
    vv = _v_at_vo2max(vo2max)
    # §3.4 — "lt1" = the aerobic-threshold pace (Davis: 80% of 5k pace); "p5k" = the 5k-pace equivalent.
    # Both are fractions of vVO2max, so they track fitness like the rest of the grid (easy < lt1 < marathon).
    frac = {"easy": 0.70, "easy_top": EASY_PACE_FRAC,
            "lt1": V5K_VVO2MAX_FRAC * LT1_5K_FRAC, "p5k": V5K_VVO2MAX_FRAC,
            "marathon": MARATHON_PACE_FRAC, "threshold": THRESHOLD_PACE_FRAC, "interval": INTERVAL_PACE_FRAC}
    return {k: round(1000.0 / (vv * f) * 60) for k, f in frac.items()}  # sec/km


def fmt_pace(sec):
    return f"{int(sec // 60)}:{int(sec % 60):02d}" if sec else "—"


def trimp_per_min(zone="easy"):
    """§TP — the UNROUNDED price of one minute in `zone`; unknown zones fall back to easy.

    ⚠ Every call site that wants a RATE must use this and never `est_trimp(1, zone)`. `est_trimp`
    rounds its RESULT to 0.1 — which is right for a session's TRIMP and wrong for a per-minute rate.
    It was invisible while every rung was a 1-decimal literal (`est_trimp(1, "easy")` == 1.3 exactly),
    and the moment §TP's measured rungs carried two decimals it started shaving them: easy 1.65 → 1.6
    (−3%), threshold 2.55 → 2.5 (−2%). Four call sites read the rate that way — `_qblock`'s per-rep
    TRIMP, `_build_quality`, `_build_long_mp` and §PRO15's long-run aim — so the quality sessions and
    the long-MP base would have been priced 2–3% under the very table this release exists to correct."""
    return TRIMP_PER_MIN.get(zone, EASY_TRIMP_PER_MIN)


def est_trimp(minutes, zone="easy", table=None):
    """§TP — a session's TRIMP from duration + intensity zone, priced through TRIMP_PER_MIN. The one
    funnel: every load the engine PRESCRIBES is costed here, and an unknown zone falls back to easy.
    `table` prices through another ladder (the synthetic seed passes DEFAULT_TRIMP_PER_MIN, so seeded
    history never depends on the prices in force)."""
    if table is None:
        return round(minutes * TRIMP_PER_MIN.get(zone, EASY_TRIMP_PER_MIN), 1)
    return round(minutes * table.get(zone, table["easy"]), 1)


# SH-151 — THE PRICE OF A MINUTE, FITTED TO EACH RUNNER. The ladder above was measured on one
# athlete's heart rate. For anyone else it is a guess, and the guess fails in the direction that
# matters: a runner whose easy minute costs more than the table says is laid more running than the
# plan's own load limit allows. So each runner's own runs refit it, on these rules.
#
# THE DATA. Running activities over the trailing PRICE_FIT_WINDOW_DAYS with heart rate and Runalyze's
# TRIMP, duplicates and ignored runs dropped. A run's INTENSITY is its average speed over vVO2max at the
# effective VO2max of the nearest shape snapshot (within PRICE_FIT_SNAPSHOT_DAYS): the axis the pace
# zones are cut on, so a year of changing fitness reads on one scale.
#
# EASY is what the runner's easy running COSTS: the minutes-weighted TRIMP per minute of the runs within
# PRICE_FIT_BAND of the prescribed easy intensity (EASY_PACE_FRAC). Not the heart rate at the prescribed
# pace: runners drift off the prescription on easy days, and the load limit is decided by what those
# minutes cost as they are run. (A ruling, SH-151.)
#
# MARATHON, THRESHOLD, INTERVAL are paced work, so each price is the heart rate the runner holds AT that
# pace, run back through the runner's own Banister law, TRIMP/min = a·(h − r)·e^(b·(h − r)), fitted on
# runs of PRICE_FIT_LAW_MIN_SEC or more. Three free parameters, not four: HRmax only scales k and b, so
# it cannot be fitted apart from them, and a price only needs the curve inside the heart-rate range the
# runs cover. The heart rate at a zone's pace is a local straight line through the runs within
# PRICE_FIT_BAND of that intensity, read AT it, and only with PRICE_FIT_RUNS_MIN runs in the window and
# PRICE_FIT_SIDE_MIN on each side of the read: no rung is an extrapolation. Whole runs rarely hold
# threshold or interval pace for 20 minutes, so for most runners those two rungs are not measured at
# all, and the record says so.
#
# THE SWITCH (as ruled, SH-151). Every PRICE_REFIT_DAYS, after a successful sync. A rung is FLAGGED when
# its fit sits more than PRICE_SWITCH_FRAC and more than PRICE_SWITCH_SE standard errors from the price
# in force, and it SWITCHES when the previous refit flagged it in the same direction. Each rung moves on
# its own evidence only. A switch takes effect for plans made from the next Monday on, so the week a
# refit runs in keeps its prices, and every plan made on one day uses the same ones: a plan stays a
# function of (database, day) and the nightly and a manual Generate agree. The coming week was laid the
# Sunday night before at the old prices, so from that Monday its days still ahead are re-laid at the new
# ones (ruled: one day at the old price, every few months at most). A fit that fails a guard changes
# nothing. Comparing with the prices IN FORCE, never with the last fit, is what stops a run of
# small moves from creeping. In simulation a runner whose true prices equal the table switches by
# mistake within a year about once in twenty-five; runners 6 % and 20 % off all switch, one refit later
# than a one-flag rule would.
#
# DERIVED RUNGS. `long` follows easy at the table's own ratio (the measured long-run drift; the plan
# never reads it, see (c2) of det/trimp-price), and `half` interpolates marathon → threshold as before.
# A rung this refit cannot measure keeps its last measured price, or the table's; when the rung beneath
# reaches it, it is raised to the table's ratio above that rung. A raise is rebuilt from that base at
# every refit, never from the raised value, so it cannot ratchet. A rung this refit measures but does not
# switch keeps its price. The ladder must stay strictly ordered or nothing moves.
#
# WHERE IT LIVES. The record is in `meta` (`trimp_prices`: the rungs in force, the Monday they take
# effect, the rungs before it; `trimp_prices_fit`: the last refit and its flags). `generate_plan` takes
# the prices in force on its own day. Plans are laid side by side as readers of the published ladder; a
# swap waits until none is being laid (_PRICE_GATE), so no plan is laid across one, and no lock is held
# across a plan (a plan that writes `rebase_start` never waits on another plan). With no record the
# shipped table is in force, byte-identical.
# Known limit: BASE_THR_FRAC's swap is load-neutral at the table's threshold/interval ratio, and a fitted
# ladder moves that ratio. Idea from Andrel666's fork (PR #5); our own method and code.
DEFAULT_TRIMP_PER_MIN = MappingProxyType(dict(TRIMP_PER_MIN))   # the shipped ladder, `half` included
PRICE_RUNGS = ("easy", "marathon", "threshold", "interval")      # the stored rungs; long/half derive
PRICE_LADDER = ("easy", "long", "marathon", "threshold", "interval")
PRICE_FIT_ZONES = MappingProxyType({"easy": EASY_PACE_FRAC, "marathon": MARATHON_PACE_FRAC,
                                    "threshold": THRESHOLD_PACE_FRAC, "interval": INTERVAL_PACE_FRAC})
PRICE_FIT_WINDOW_DAYS = 365      # ruled: a trailing year
PRICE_REFIT_DAYS = 28            # ruled: monthly
PRICE_FIT_MIN_RUNS = 40          # runs with HR and TRIMP before anything is fitted
PRICE_FIT_LAW_MIN_SEC = 600      # a shorter run carries a whole-number TRIMP over too few minutes
PRICE_FIT_PACE_MIN_SEC = 1200    # heart rate has not settled in a shorter run
PRICE_FIT_LAW_RMSE_MAX = 0.12    # relative RMSE above which the law is not the runner's TRIMP
PRICE_FIT_SNAPSHOT_DAYS = 14     # how far a run may sit from the VO2max snapshot that scales it
PRICE_FIT_BAND = 0.06            # ± intensity window around a zone's fraction of vVO2max
PRICE_FIT_RUNS_MIN = 15          # runs in that window before a rung is measured
PRICE_FIT_SIDE_MIN = 3           # … with at least this many on each side of a heart-rate read
PRICE_SWITCH_FRAC = 0.03         # ruled: the most a price may be off inside the 1.25/1.30 gap
PRICE_SWITCH_SE = 3.0            # ruled: and beyond three standard errors, two refits running
_PRICE_GATE = threading.Condition()   # plans read the ladder side by side; a swap waits for none
_PRICE_READERS = 0                    # plans being laid right now, in every thread
_PRICE_DEPTH = threading.local()      # how deep this thread is inside `generate_plan`
_PRICES_PUBLISHED = None              # the stored rungs last published (None = the shipped table)


def _price_table(base):
    """The full ladder from the four stored rungs, in the shipped key order. `long` follows easy at the
    table's ratio; `half` interpolates marathon → threshold exactly as at import."""
    t = {"easy": base["easy"],
         "long": round(base["easy"] * DEFAULT_TRIMP_PER_MIN["long"] / DEFAULT_TRIMP_PER_MIN["easy"], 2),
         "marathon": base["marathon"], "threshold": base["threshold"], "interval": base["interval"]}
    t["half"] = t["marathon"] + _HALF_INTERP * (t["threshold"] - t["marathon"])
    return t


def _prices_ordered(table):
    vals = [table[z] for z in PRICE_LADDER]
    return all(v > 0 for v in vals) and all(vals[i] < vals[i + 1] for i in range(len(vals) - 1))


def _publish_prices(base):
    """Bind the ladder for `base` (four stored rungs, or None for the shipped table). A NEW dict each
    time, never a mutation a reader could catch half-done, then the easy alias. A base equal to the
    shipped rungs, or out of order, publishes the shipped table itself. Caller holds _PRICE_GATE with
    no other thread's plan in flight."""
    global TRIMP_PER_MIN, EASY_TRIMP_PER_MIN, _PRICES_PUBLISHED
    if base is not None:
        base = {z: float(base[z]) for z in PRICE_RUNGS}
        if base == {z: DEFAULT_TRIMP_PER_MIN[z] for z in PRICE_RUNGS}:
            base = None
    table = dict(DEFAULT_TRIMP_PER_MIN) if base is None else _price_table(base)
    if not _prices_ordered(table):
        table, base = dict(DEFAULT_TRIMP_PER_MIN), None
    TRIMP_PER_MIN = table
    EASY_TRIMP_PER_MIN = table["easy"]
    _PRICES_PUBLISHED = base
    return base


def _await_no_plans():
    """Inside _PRICE_GATE: wait until no OTHER thread is laying a plan (this thread's own depth counts
    as its own, so a swap from inside a plan cannot wait on itself)."""
    while _PRICE_READERS > getattr(_PRICE_DEPTH, "n", 0):
        _PRICE_GATE.wait()


def set_trimp_prices(base=None):
    """Publish the price ladder: `base` holds the four stored rungs, None the shipped table. Waits until
    no other thread is laying a plan. Returns the base published (None = shipped)."""
    with _PRICE_GATE:
        _await_no_plans()
        return _publish_prices(base)


def _enter_prices(want):
    """`generate_plan`'s entry: publish `want` if it is not what is in force (waiting for other plans
    to finish first), then count this plan as a reader until `_leave_prices`. A nested call keeps the
    ladder its outer plan started with."""
    global _PRICE_READERS
    depth = getattr(_PRICE_DEPTH, "n", 0)
    with _PRICE_GATE:
        if depth == 0 and want != _PRICES_PUBLISHED:
            _await_no_plans()
            _publish_prices(want)
        _PRICE_READERS += 1
    _PRICE_DEPTH.n = depth + 1


def _leave_prices():
    global _PRICE_READERS
    _PRICE_DEPTH.n = getattr(_PRICE_DEPTH, "n", 1) - 1
    with _PRICE_GATE:
        _PRICE_READERS -= 1
        _PRICE_GATE.notify_all()


def _price_record(db):
    """The stored `trimp_prices` record, or None (absent, unreadable, or a fixture without `meta`)."""
    try:
        raw = get_meta(db, "trimp_prices")
    except sqlite3.OperationalError:
        return None
    try:
        rec = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return rec if isinstance(rec, dict) and isinstance(rec.get("rungs"), dict) else None


def _rec_from(rec):
    """The record's Monday as an ISO string, "" when absent or not a date (then it is in force now)."""
    f = (rec or {}).get("from")
    try:
        return _date(f[:10]).isoformat() if isinstance(f, str) and f else ""
    except ValueError:
        return ""


def _rungs_valid(rungs):
    """Four stored rungs, each with a finite price above zero."""
    if not isinstance(rungs, dict):
        return False
    for z in PRICE_RUNGS:
        rg = rungs.get(z)
        p = rg.get("price") if isinstance(rg, dict) else None
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not math.isfinite(p) or p <= 0:
            return False
    return True


def _rungs_on(rec, today):
    """The stored rungs ({zone: {price, source, ...}}) in force on `today`: the record's own from its
    Monday on, the ones before it until then. None = the shipped table, and so is a record whose rungs
    are malformed (a bad record must never stop a plan)."""
    if not rec:
        return None
    rungs = rec.get("rungs") if today.isoformat() >= _rec_from(rec) else rec.get("before")
    return rungs if _rungs_valid(rungs) else None


def trimp_prices_for(db, today):
    """The four stored rungs in force on `today` ({zone: price}), or None for the shipped table."""
    rungs = _rungs_on(_price_record(db), today)
    if rungs is None:
        return None
    base = {z: float(rungs[z]["price"]) for z in PRICE_RUNGS}
    return None if base == {z: DEFAULT_TRIMP_PER_MIN[z] for z in PRICE_RUNGS} else base


def sync_trimp_prices(db, today=None):
    """Bring the published ladder to the one the database holds for `today`. A no-op while that is what
    was last published, so a det's patched ladder survives a plan generated over a database without a
    record. Returns the stored rungs now in force (None = the shipped table)."""
    today = today or datetime.now().date()
    want = trimp_prices_for(db, today)
    with _PRICE_GATE:
        if want != _PRICES_PUBLISHED:
            _await_no_plans()
            _publish_prices(want)
        return _PRICES_PUBLISHED


def _nearest_snapshot(snaps, day):
    """The effective VO2max of the shape snapshot nearest `day` within PRICE_FIT_SNAPSHOT_DAYS (the
    earlier one on a tie), or None. `snaps` is [(date, vo2max)] sorted by date."""
    import bisect
    i = bisect.bisect_right([d for d, _ in snaps], day)
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(snaps):
            gap = abs((snaps[j][0] - day).days)
            if gap <= PRICE_FIT_SNAPSHOT_DAYS and (best is None or gap < best[0]):
                best = (gap, snaps[j][1])
    return None if best is None else best[1]


def price_fit_runs(db, today):
    """The runs a refit on `today` reads: [{date, minutes, hr, trimp, intensity}] over the trailing
    PRICE_FIT_WINDOW_DAYS (today included), oldest first. `intensity` is None where no snapshot is near
    enough or the run has no distance. Nothing dated after `today` is read, snapshots included."""
    since = (today - timedelta(days=PRICE_FIT_WINDOW_DAYS)).isoformat()
    drop = dropped_ids(db)
    snaps = [(_date(r["snapshot_date"][:10]), r["effective_vo2max"]) for r in db.execute(
        "SELECT snapshot_date, effective_vo2max FROM shape_snapshots WHERE effective_vo2max > 0 "
        "AND snapshot_date <= ? ORDER BY snapshot_date", (today.isoformat(),)).fetchall()]
    vv, out = {}, []
    for r in db.execute(
            "SELECT id, date, duration, distance, hr_avg, trimp FROM activities WHERE " + RUN_FAMILY_SQL +
            " AND hr_avg > 0 AND trimp > 0 AND duration > 0 AND date > ? AND date <= ? ORDER BY date, id",
            (since, today.isoformat())).fetchall():
        if r["id"] in drop:
            continue
        vo2 = _nearest_snapshot(snaps, _date(r["date"][:10]))
        inten = None
        if vo2 and r["distance"]:
            if vo2 not in vv:
                vv[vo2] = _v_at_vo2max(vo2)
            inten = (r["distance"] * 1000.0 / (r["duration"] / 60.0)) / vv[vo2]
        out.append({"date": r["date"][:10], "minutes": r["duration"] / 60.0, "hr": float(r["hr_avg"]),
                    "trimp": float(r["trimp"]), "intensity": inten})
    return out


def _fit_law(pts):
    """Least squares for TRIMP/min = a·(h − r)·e^(b·(h − r)) over [(hr, per-minute)]. For a fixed (r, b)
    the best `a` is closed form, so only (r, b) are searched: a grid over r ∈ [0, min hr − 5] and
    b ∈ [0, 0.05], then two finer grids around the best cell. Returns (a, r, b, rmse)."""
    syy = sum(y * y for _, y in pts)
    r_hi = max(0.0, min(h for h, _ in pts) - 5.0)

    def score(r, b):
        gg = gy = 0.0
        for h, y in pts:
            g = (h - r) * math.exp(b * (h - r))
            gg += g * g
            gy += g * y
        return syy - gy * gy / gg, gy / gg

    best = None
    r_step, b_step = r_hi / 24.0, 0.05 / 25.0
    rs, bs = [i * r_step for i in range(25)], [j * b_step for j in range(26)]
    for _ in range(3):
        for r in rs:
            for b in bs:
                sse, a = score(r, b)
                if best is None or sse < best[0] - 1e-12:
                    best = (sse, a, r, b)
        r0, b0 = best[2], best[3]
        r_step, b_step = r_step / 5.0, b_step / 5.0
        rs = [min(r_hi, max(0.0, r0 + i * r_step)) for i in range(-6, 7)]
        bs = [min(0.05, max(0.0, b0 + j * b_step)) for j in range(-6, 7)]
    sse, a, r, b = best
    return a, r, b, math.sqrt(max(sse, 0.0) / len(pts))


def _hr_read(pts, f):
    """The heart rate at intensity `f`: a straight line through the (intensity, hr) points within
    PRICE_FIT_BAND of it, read at `f`, with its standard error. None when the window is thin or
    one-sided (no extrapolation). Returns ((hr, se) | None, {n, below, above})."""
    win = [(x - f, h) for x, h in pts if abs(x - f) <= PRICE_FIT_BAND]
    n = len(win)
    info = {"n": n, "below": sum(1 for dx, _ in win if dx < 0), "above": sum(1 for dx, _ in win if dx > 0)}
    if n < PRICE_FIT_RUNS_MIN or info["below"] < PRICE_FIT_SIDE_MIN or info["above"] < PRICE_FIT_SIDE_MIN:
        return None, info
    mx = sum(dx for dx, _ in win) / n
    mh = sum(h for _, h in win) / n
    sxx = sum((dx - mx) ** 2 for dx, _ in win)
    slope = sum((dx - mx) * (h - mh) for dx, h in win) / sxx
    c0 = mh - slope * mx
    s = math.sqrt(sum((h - c0 - slope * dx) ** 2 for dx, h in win) / (n - 2))
    return (c0, s * math.sqrt(1.0 / n + mx * mx / sxx)), info


def fit_trimp_prices(runs):
    """Fit the four stored rungs to `runs` (as `price_fit_runs` returns them). Pure. Returns {ok, reason,
    n_runs, law, rungs: {zone: {fitted, price, se, n, ...}}}; a rung that is not measured says why."""
    law_pts = [(r["hr"], r["trimp"] / r["minutes"]) for r in runs
               if r["minutes"] * 60 >= PRICE_FIT_LAW_MIN_SEC]
    out = {"ok": False, "n_runs": len(law_pts), "law": None,
           "rungs": {z: {"fitted": False, "why": "runs"} for z in PRICE_RUNGS}}
    if len(law_pts) < PRICE_FIT_MIN_RUNS:
        out["reason"] = "runs"
        return out
    steady = [r for r in runs if r["intensity"] and r["minutes"] * 60 >= PRICE_FIT_PACE_MIN_SEC]
    # easy — what the runner's easy running costs, minutes-weighted
    win = [(r["minutes"], r["trimp"] / r["minutes"]) for r in steady
           if abs(r["intensity"] - PRICE_FIT_ZONES["easy"]) <= PRICE_FIT_BAND]
    if len(win) >= PRICE_FIT_RUNS_MIN:
        w_sum = sum(w for w, _ in win)
        m = sum(w * y for w, y in win) / w_sum
        out["rungs"]["easy"] = {"fitted": True, "price": m, "n": len(win),
                                "se": math.sqrt(sum((w * (y - m)) ** 2 for w, y in win)) / w_sum}
    else:
        out["rungs"]["easy"] = {"fitted": False, "why": "window", "n": len(win)}
    # marathon, threshold, interval — the heart rate at the pace, through the runner's own law
    a, r0, b, rmse = _fit_law(law_pts)
    mean_y = sum(y for _, y in law_pts) / len(law_pts)
    hr_lo, hr_hi = min(h for h, _ in law_pts), max(h for h, _ in law_pts)
    out["law"] = {"a": a, "r": r0, "b": b, "rmse": rmse, "rel_rmse": rmse / mean_y, "hr": [hr_lo, hr_hi]}
    law_ok = a > 0 and rmse / mean_y <= PRICE_FIT_LAW_RMSE_MAX
    pts = [(r["intensity"], r["hr"]) for r in steady]
    for z in PRICE_RUNGS[1:]:
        if not law_ok:
            out["rungs"][z] = {"fitted": False, "why": "law"}
            continue
        got, info = _hr_read(pts, PRICE_FIT_ZONES[z])
        if got is None:
            out["rungs"][z] = {"fitted": False, "why": "window", **info}
            continue
        hr, se_hr = got
        if not hr_lo <= hr <= hr_hi:
            out["rungs"][z] = {"fitted": False, "why": "range", "hr": hr, **info}
            continue
        price = a * (hr - r0) * math.exp(b * (hr - r0))
        slope = a * math.exp(b * (hr - r0)) * (1.0 + b * (hr - r0))
        out["rungs"][z] = {"fitted": True, "price": price, "se": slope * se_hr, "hr": hr, **info}
    out["ok"] = any(v["fitted"] for v in out["rungs"].values())
    out["reason"] = None if out["ok"] else "unmeasured"
    return out


def price_decision(fit, in_force, prev_flags, today):
    """The switch, pure. `in_force` = {zone: {price, source}} on `today` (source default | fitted |
    raised), `prev_flags` = {zone: ±1} from the previous refit. Returns (rungs | None, flags, switched):
    the new stored rungs when at least one rung switches and the ladder stays ordered, else None."""
    flags = {}
    if fit.get("ok"):
        for z in PRICE_RUNGS:
            rg = fit["rungs"][z]
            if not rg["fitted"]:
                continue
            cur = float(in_force[z]["price"])
            d = rg["price"] - cur
            if abs(d) > PRICE_SWITCH_FRAC * cur and abs(d) > PRICE_SWITCH_SE * rg["se"]:
                flags[z] = 1 if d > 0 else -1
    switched = [z for z in PRICE_RUNGS if z in flags and prev_flags.get(z) == flags[z]]
    if not switched:
        return None, flags, []
    new, below = {}, None
    for z in PRICE_RUNGS:
        if z in switched:
            new[z] = {"price": round(fit["rungs"][z]["price"], 2), "source": "fitted",
                      "on": today.isoformat(), "runs": fit["rungs"][z]["n"]}
        elif fit["rungs"][z]["fitted"]:
            new[z] = dict(in_force[z])          # measured, not switching: its price stands
        else:
            new[z] = (dict(in_force[z]) if in_force[z].get("source") == "fitted"
                      else {"price": DEFAULT_TRIMP_PER_MIN[z], "source": "default"})
            if below is not None:
                # it must stay above the rung beneath (above `long` for marathon); when it would not,
                # it is raised to the table's ratio above that rung (as ruled)
                beneath = (new[below]["price"] if z != "marathon" else
                           round(new["easy"]["price"] * DEFAULT_TRIMP_PER_MIN["long"]
                                 / DEFAULT_TRIMP_PER_MIN["easy"], 2))
                if float(new[z]["price"]) <= beneath:
                    new[z] = {"price": round(new[below]["price"] * DEFAULT_TRIMP_PER_MIN[z]
                                             / DEFAULT_TRIMP_PER_MIN[below], 2),
                              "source": "raised", "above": below}
        below = z
    if not _prices_ordered(_price_table({z: float(new[z]["price"]) for z in PRICE_RUNGS})):
        return None, flags, []
    return new, flags, switched


def _default_rungs():
    return {z: {"price": DEFAULT_TRIMP_PER_MIN[z], "source": "default"} for z in PRICE_RUNGS}


def _last_refit(db):
    """The last refit record, or None when absent or malformed (a bad record must not stop the next)."""
    try:
        last = json.loads(get_meta(db, "trimp_prices_fit") or "null")
        if not isinstance(last, dict) or not isinstance(last.get("on"), str):
            return None
        _date(last["on"][:10])
    except (TypeError, ValueError, sqlite3.OperationalError):
        return None
    return last


def refit_trimp_prices(db, today=None, force=False):
    """The monthly refit (SH-151). Runs when the last one is PRICE_REFIT_DAYS old or more (or `force`),
    fits, decides, and writes the record, committed BEFORE anything is published: a database that cannot
    be written leaves the prices in memory as they were. A switch takes effect from the next Monday.
    Returns the refit record, or None when none was due."""
    today = today or datetime.now().date()
    last = _last_refit(db)
    if not force and last and (today - _date(last["on"][:10])).days < PRICE_REFIT_DAYS:
        return None
    rec = _price_record(db)
    if rec and _rungs_valid(rec.get("rungs")) and today.isoformat() < _rec_from(rec):
        return None                     # a switch is still waiting for its Monday
    in_force = _rungs_on(rec, today) or _default_rungs()
    fit = fit_trimp_prices(price_fit_runs(db, today))
    flags_in = (last or {}).get("flags")
    prev = {z: v for z, v in (flags_in.items() if isinstance(flags_in, dict) else ()) if v in (1, -1)}
    new, flags, switched = price_decision(fit, in_force, prev, today)
    start = None
    if new is not None:
        start = today + timedelta(days=7 - today.weekday())
        set_meta(db, "trimp_prices", json.dumps(
            {"rungs": new, "from": start.isoformat(), "before": in_force, "on": today.isoformat()},
            sort_keys=True))
        for z in switched:
            flags.pop(z, None)          # a switched rung starts counting again from its new price
    record = {"on": today.isoformat(), "reason": fit.get("reason"), "switched": switched,
              "verdict": "switched" if new is not None else "kept" if fit.get("ok") else "not fitted",
              "flags": flags, "runs": fit["n_runs"], "from": start.isoformat() if start else None,
              "rungs": {z: {k: (round(v, 4) if isinstance(v, float) else v) for k, v in rg.items()}
                        for z, rg in fit["rungs"].items()}}
    set_meta(db, "trimp_prices_fit", json.dumps(record, sort_keys=True))
    db.commit()
    return record


def trimp_price_status(db, today=None):
    """What Settings shows: the ladder in force on `today`, where each rung came from, a switch waiting
    for its Monday, and the last refit."""
    today = today or datetime.now().date()
    rec = _price_record(db)
    rungs = _rungs_on(rec, today) or _default_rungs()
    pending = None
    if rec and _rungs_valid(rec.get("rungs")) and today.isoformat() < _rec_from(rec):
        pending = {"from": _rec_from(rec), "rungs": rec["rungs"]}
    table = _price_table({z: float(rungs[z]["price"]) for z in PRICE_RUNGS})
    return {"rungs": rungs, "long": table["long"], "pending": pending, "last_fit": _last_refit(db),
            "refit_days": PRICE_REFIT_DAYS, "window_days": PRICE_FIT_WINDOW_DAYS}


def weeks_until(d, today=None):
    today = today or datetime.now().date()
    return max(0, (_date(d) - today).days // 7)


def _plan_span(block_start, race_date):
    """Monday-anchored weeks from `block_start` THROUGH the week that contains `race_date` (1-based,
    inclusive) — the calendar length the plan must span so its final taper week lands ON race day.
    The plan is laid contiguously in whole Mon–Sun weeks from `block_start`, but `weeks_until(race,
    today)` counted from *today* and floored the remainder, so the plan ended ~1–2 weeks short and the
    race fell in an un-generated week. Anchoring to the same grid the weeks are laid on, and including
    the race's own week, closes that gap (the extra weeks land in the building phases; the taper keeps
    its length). `block_start` is a date; `race_date` a date or ISO string."""
    rd = _date(race_date) if isinstance(race_date, str) else race_date
    return max(0, (rd - block_start).days // 7 + 1)


def periodize(today, race_date, rebase_weeks=6, taper_pref=None):
    """Reverse periodization: split the runway into Phase-0 re-base → Base → Build →
    Peak → Taper. Phase lengths scale with the weeks available."""
    total = weeks_until(race_date, today)
    taper = 3 if total >= 16 else 2
    remaining = max(0, total - rebase_weeks - taper)
    base = round(remaining * 0.45)
    build = round(remaining * 0.40)
    peak = max(0, remaining - base - build)
    peak, taper = _taper_choice(taper, peak, taper_pref)   # §TAPERLEN — Peak ↔ Taper only
    phases = [("Re-base (Phase 0)", rebase_weeks), ("Base — aerobic", base),
              ("Build — specific", build), ("Peak / sharpen", peak), ("Taper", taper)]
    return [{"phase": n, "weeks": w} for n, w in phases if w > 0], total


FULL_PEAK_ROLES = ("goal", "coequal")   # roles that earn a full peak + full taper (vs subordinate)


def _full_peak(role):
    return role in FULL_PEAK_ROLES


def _seg_taper(total, full):
    """Taper weeks for one segment: a full taper (3 wk on a long runway, else 2) for a goal/co-equal
    peak; a 1-week sharpen for a subordinate race (it doesn't get a full peak it can't recover from).
    Never longer than the segment itself (so a short gap can't overrun the race date)."""
    return min((3 if total >= 16 else 2) if full else 1, max(0, total))


def _parse_taper_weeks(text):
    """§TAPERLEN (SH-53) — the `taper_weeks` setting → 2, 3, or None (automatic). Forgiving like
    `_parse_day`: anything else reads as automatic, so a stored typo can never stop a plan being
    laid; `validate_setting` refuses it on the way in."""
    t = (text or "").strip()
    return int(t) if t in ("2", "3") else None


def _taper_choice(auto, peak, pref):
    """§TAPERLEN (SH-53) — the athlete's taper length applied to one full segment → (peak, taper).
    The automatic split lays out every phase first; the choice then moves weeks between the Peak and
    the Taper only, so the Base and the Build, and every lived week in them, keep their calendar
    whatever is chosen (a re-split would move a lived week from one phase to another). A longer taper
    comes out of the Peak and stops when the Peak is empty; a 1-week sharpen (a subordinate race, or
    a one-week segment) is not a taper the choice governs."""
    if not pref or auto <= 1:
        return peak, auto
    if pref < auto:
        return peak + auto - pref, pref
    give = min(pref - auto, peak)
    return peak - give, auto + give


def _taper_kept(prior_plan, phases, today):
    """§TAPERLEN — {race date: taper weeks} for each race whose taper a change of the setting may no
    longer move. A change moves the boundary between the Peak and the Taper; once the earliest week it
    would re-role has begun (today on or after its Monday), the newest saved plan's split for that race
    stands, so a taper already being run is never turned back into a Peak week, nor a Peak week into
    the taper, mid-week. Keyed on the saved plan, not the regeneration day: each later plan saves the
    kept split, so the same input keeps laying the same road."""
    from datetime import timedelta
    saved = {str(p.get("date"))[:10]: p.get("weeks") for p in ((prior_plan or {}).get("phases") or [])
             if p.get("kind") == "taper" and p.get("date")}
    kept = {}
    for p in phases:
        rd = str(p.get("date") or "")[:10]
        if p.get("kind") != "taper" or rd not in saved or not saved[rd] or saved[rd] == p["weeks"]:
            continue
        race_mon = _date(rd) - timedelta(days=_date(rd).weekday())
        first_moved = race_mon - timedelta(weeks=max(saved[rd], p["weeks"]) - 1)
        if today >= first_moved:
            kept[rd] = saved[rd]
    return kept


def periodize_chain(today, chain, rebase_weeks=6, block_start=None, taper_pref=None, taper_keep=None):
    """§6q — reverse-periodize the whole A-race CHAIN into a flat phase list. Each phase carries a
    unique `key` (what generate_plan stores its block under + the UI selects), a `kind` (which shaper
    builds it), and the `race`/`role` it serves. Segment 0 is the full Re-base→Base→Build→Peak→Taper
    toward the first race; each later race first adds a §CHAIN2 RECOVERY off the prior race (easy
    only, `_recovery_shape_for` keyed on the race just run), then — runway allowing
    (`CHAIN_FULL_CYCLE_MIN_WEEKS`) — a full re-build Base→Build→Peak→Taper, or else the old short
    Bridge→Peak→Taper. A subordinate race gets peak=0 + a 1-week sharpen instead of a full peak (this
    governs THIS race's own segment; the recovery laid after it, for the NEXT segment, is unaffected —
    it depends only on the race's TYPE). Returns (phases, total_weeks). For a single goal race this
    REDUCES to periodize() (same kinds + same week counts; the Peak/Taper names just gain the race
    label). `chain` is select_chain()'s first return.

    When `block_start` (a date) is given, each segment's week count is anchored to that Monday grid and
    is INCLUSIVE of the race's own week (`_plan_span` / cumulative deltas), so the plan laid contiguously
    from block_start lands every race week ON race day — instead of the old today-floored count that
    ended ~1–2 weeks short. With block_start None it keeps the legacy today-anchored counts (the
    single-race oracle path used by the reduction self-test). The returned total_weeks stays the
    intuitive `weeks_until(final_race, today)` for the 'weeks away' display either way."""
    # Cumulative Monday-week index (from block_start) of the week containing a race — segment counts are
    # deltas of these, so the contiguous layout hits each race's week exactly.
    cum = (lambda d: _plan_span(block_start, d)) if block_start is not None else None

    keep = taper_keep or {}

    def seg0_split(total, full):
        taper = _seg_taper(total, full)
        rem = max(0, total - rebase_weeks - taper)
        base = round(rem * 0.45)
        if full:
            build = round(rem * 0.40)
            peak = max(0, rem - base - build)
            peak, taper = _taper_choice(taper, peak, keep.get(str(r0["date"])[:10], taper_pref))   # §TAPERLEN
        else:                                  # subordinate: no peak, the build runs longer
            build = max(0, rem - base)
            peak = 0
        return base, build, peak, taper

    r0 = chain[0]
    lbl0, role0 = r0.get("label", "race"), r0["role"]
    total0 = cum(r0["date"]) if cum else weeks_until(r0["date"], today)
    base, build, peak0, taper0 = seg0_split(total0, _full_peak(role0))
    phases = [
        {"phase": "Re-base (Phase 0)", "weeks": rebase_weeks, "kind": "rebase", "key": "rebase", "race": None, "role": None},
        {"phase": "Base — aerobic", "weeks": base, "kind": "base", "key": "base", "race": lbl0, "role": role0},
        {"phase": "Build — specific", "weeks": build, "kind": "build", "key": "build", "race": lbl0, "role": role0},
        {"phase": f"Peak → {lbl0}", "weeks": peak0, "kind": "peak", "key": "peak", "race": lbl0, "role": role0},
        {"phase": f"Taper → {lbl0}", "weeks": taper0, "kind": "taper", "key": "taper", "race": lbl0, "role": role0,
         "type": r0.get("type"), "date": r0.get("date")},   # §TT — the taper needs to know WHICH
         # race it freshens for; §RACE — and WHEN, so the race itself can be laid on the calendar
    ]
    for k in range(1, len(chain)):
        rk, prev = chain[k], chain[k - 1]
        lblk, rolek = rk.get("label", "race"), rk["role"]
        prevlbl, prevtype = prev.get("label", "race"), prev.get("type")
        fullk = _full_peak(rolek)
        totalk = max(0, cum(rk["date"]) - cum(prev["date"])) if cum else weeks_until(rk["date"], _date(prev["date"]))
        taperk = _seg_taper(totalk, fullk)        # clamped ≤ totalk → segment never overruns the race
        # §CHAIN2 — the recovery off the PRIOR race comes first, sized (and capped) by that race's own
        # type, never by rolek/fullk (a subordinate race still did the damage it did). What's left after
        # recovery + this segment's taper either supports a full second cycle or falls back to the old
        # short bridge.
        recovk = min(len(_recovery_shape_for(prevtype)), max(0, totalk - taperk))
        remk = max(0, totalk - taperk - recovk)
        recovery_ph = {"phase": f"Recovery — after {prevlbl}", "weeks": recovk, "kind": "recovery",
                       "key": f"recovery{k}", "race": lblk, "role": rolek,
                       "after": prevlbl, "after_type": prevtype}
        if fullk and remk >= CHAIN_FULL_CYCLE_MIN_WEEKS:
            # §CHAIN2 — enough runway left after recovery + taper for a real second cycle: the same
            # base/build/peak split seg0_split uses, minus the rebase (only segment 0 re-bases).
            basek = round(remk * 0.45)
            buildk = round(remk * 0.40)
            peakk, taperk = _taper_choice(taperk, remk - basek - buildk,
                                          keep.get(str(rk["date"])[:10], taper_pref))   # §TAPERLEN
            phases += [
                recovery_ph,
                {"phase": f"Base → {lblk}", "weeks": basek, "kind": "base", "key": f"base{k}", "race": lblk, "role": rolek},
                {"phase": f"Build → {lblk}", "weeks": buildk, "kind": "build", "key": f"build{k}", "race": lblk, "role": rolek},
                {"phase": f"Peak → {lblk}", "weeks": peakk, "kind": "peak", "key": f"peak{k}", "race": lblk, "role": rolek},
                {"phase": f"Taper → {lblk}", "weeks": taperk, "kind": "taper", "key": f"taper{k}", "race": lblk, "role": rolek,
                 "type": rk.get("type"), "date": rk.get("date")},   # §TT/§RACE — per-segment: each
                 # taper sharpens at ITS race's pace, and lays ITS race on ITS day
            ]
        else:
            peakk = min(2, remk) if fullk else 0      # short inter-race sharpen; fitness is held, no new base
            bridgek = max(0, remk - peakk)            # recovk + bridgek + peakk + taperk == totalk (no calendar drift)
            peakk, taperk = _taper_choice(taperk, peakk, keep.get(str(rk["date"])[:10], taper_pref))   # sum holds
            phases += [
                recovery_ph,
                {"phase": f"Bridge → {lblk}", "weeks": bridgek, "kind": "bridge", "key": f"bridge{k}", "race": lblk, "role": rolek},
                {"phase": f"Peak → {lblk}", "weeks": peakk, "kind": "peak", "key": f"peak{k}", "race": lblk, "role": rolek},
                {"phase": f"Taper → {lblk}", "weeks": taperk, "kind": "taper", "key": f"taper{k}", "race": lblk, "role": rolek,
                 "type": rk.get("type"), "date": rk.get("date")},   # §TT/§RACE — per-segment: each
                 # taper sharpens at ITS race's pace, and lays ITS race on ITS day
            ]
    return [p for p in phases if p["weeks"] > 0], weeks_until(chain[-1]["date"], today)


# Re-base block targets (§6d, a conservative masters/returning-runner default): a GENTLE
# build — the re-base maintains/lightly builds and re-establishes the easy-aerobic habit; real
# CTL-building is the Base phase. Volumes chosen so end-of-week ACWR sits ~1.0–1.18 and only the
# final/biggest week grazes the soft cap. Week 4 is a genuine down week.
#
# LONG_RUN_MAX_FRAC: the long run's max share of weekly volume. Raised 0.35→0.50 (2026-06-20) after
# reading my OWN history — my real long runs ran at median 0.33 / p75 0.40 / p90 0.50 of the
# week, and 44% of the athlete's training weeks exceeded 0.35, so the old cap suppressed the cornerstone marathon
# session below what the athlete actually (and safely) trained. This lifts the *ceiling* and fattens the early
# long runs; it does NOT front-load the timeline to the athlete's fitter-era comeback rate — the long run stays
# CTL-gated by the same EOW ACWR governor (the athlete's big 18–30km long runs rode CTL 80–100; off today's
# CTL ~24 the safe peak long run is ~12–13km, which the athlete's own data confirms — the athlete's 22–35km runs ran at
# ACWR 1.26, right at the 1.25 cap). Safety is unchanged: only the EOW ACWR governor bounds load, and
# it's untouched. NOTE (2026-06-20): "no explicit intraweek-peak-ACWR guard is needed *because the
# long run is CTL-limited to ~12km here*; if this is ever combined with the volume push the long run
# grows and that unguarded spike reopens — add a peak guard then."
# ✅ THAT CONDITION HAS SINCE ARRIVED, AND THE GUARD EXISTS (audited 2026-07-28). Off CTL 51→58 the
# long run now reaches ~17.5 km, well past the ~12 km this note assumed. `_max_week_trimp` bounds
# in-week PEAK ACWR ≤ ACWR_HARD (§H1) as well as EOW ≤ cap, and it BINDS: across the block the peak
# tops out at exactly 1.300 = ACWR_HARD. So the guard this note asks a future reader to add is
# already in place and holding — do not add a second one. What is worth watching instead is that
# §PRO10's progression floor legitimately rides weeks PAST the 1.25 soft cap up to that hard cap, so
# the hard cap is the cruising altitude on building weeks, not a rare backstop (3 up : 1 down).
# ✅ SETTLED 2026-07-28 — MY EXPLICIT CALL: "I want to cruise the hard cap." So this is the
# intended posture, not drift, and NO code change was made: §PRO10 already rides to ACWR_HARD and
# must keep doing so. Do not "restore" the soft cap as the assertive ceiling — that would silently
# revoke a decision the athlete made with the numbers in front of the athlete (building weeks measured at 1.296–1.300
# against soft 1.25 / hard 1.30, on a 3-up-1-down cadence with down weeks falling to ~1.12–1.18).
# THE CONSEQUENCE I OWN, stated plainly so nobody has to rediscover it: with the backstop adopted
# as the target, there is no longer any ACWR headroom ABOVE normal operation. ACWR_HARD is now both
# the ceiling and the aim, so it can no longer also serve as the margin that absorbs a bad week —
# any future emergency brake has to come from a different axis (readiness, §PRO5's ride-cap easing,
# or the biomechanical eq_km governor), never from room inside this one.
# The re-base (the pure-easy, post-illness restart) keeps its ORIGINAL conservative cap
# (REBASE_LONG_CAP) so it stays byte-identical — the recalibration is for the marathon-prep phases.
# §PRO18 — the long run's share of weekly volume now follows the Daniels / Hansons doctrine (long run
# ≤ 25–30% of the week, with Daniels' 2:30–3:00 duration ceiling as the cross-check) instead of the
# 0.42/0.48 fitted on my own history (median 0.33 · p75 0.40 · p90 0.50, calibrated 2026-06-20).
# ⚠ THIS DELIBERATELY OVERRIDES A CALIBRATION ON MY OWN DATA WITH PUBLISHED DOCTRINE — my ruling
# 2026-07-29, on measurement, not preference. Under §PRO17 the long run is the biggest single session
# and so eats the per-session eq_km budget; capping its SHARE frees biomechanical headroom that flows
# into easy volume (the same redistribution §PRO9 already does when it clips a long run). Measured on
# my DB: block 933 → 1049 km, peak CTL 92.3 → 96.4, peak week 69.5 → 69.9 km, longest long 32.2 →
# 23.1 km (= 33% of its week, ≈2:40 at the athlete's easy pace — inside BOTH Daniels rules; 32.2 km was ~3:40
# and satisfied neither). Predicted finish moves 4:14:30 → 4:18:38, but that 4 min comes almost
# entirely from §FT1's ladder term whose SHAPE is an explicit prior with a single anchor (the athlete's whole
# race corpus sits at ratio 0.71) — the model cannot really rank these two, so the choice was made on
# the evidence axis instead: Aarhus is specifically about the LONGEST RUN, and 23 km is less
# single-bout damage than 32 km while the block carries 116 km MORE total training.
LONG_RUN_MAX_FRAC = 0.30
# §PRO26 — the share ceiling BY PHASE. §PRO18 set one number for the whole block on published
# doctrine (Daniels/Hansons: the long run ≤ 25–30% of the week, cross-checked by a 2:30–3:00 duration
# ceiling), and that is the right ceiling for BASE, where chronic volume is being built and the
# long-run share is competing with frequency for the same biomechanical budget. It is the wrong
# ceiling for the marathon-specific block: at 0.30 the whole 20-week road tops out at a 24.4 km
# longest run on a 72.5 km peak week, and the athlete arrives at a marathon never having been on the athlete's
# feet past 2h42. My OWN history (calibrated 2026-06-20) ran median 0.33 · p75 0.40 · p90 0.50, so
# the peak number below sits inside the athlete's p90 rather than past it.
# ⚠ THE COST IS DURATION, AND IT IS REAL AND OWNED: 32 km at the athlete's easy pace is ~3h36, past Daniels'
# 3:00 cross-check by 36 minutes, and Aarhus is specifically about single-bout damage from the
# LONGEST run. This is my call of 2026-08-25, taken with the simulated ladder in front of
# the athlete: the athlete judged that arriving at a goal marathon never having run 30 km was the larger risk of the
# two. Measured on my live DB, the whole block total does not move — the same training, redistributed.
# ⚠ The two big runs are DELIVERED BY THE STEP CAP, not by this number: §PRO9's +10%-over-trailing-4wk
# ladder is what actually walks the long run up, so the peak value alone cannot produce them (peak is
# 2 weeks; from a 23.1 km build ceiling the ladder reaches only ~28 km by race week). The build entry
# exists to start the ramp early enough for the ladder to arrive, NOT to make build weeks long-heavy —
# it binds on the last build weeks only. Both caps still only ever REDUCE; every ACWR, eq_km and
# §PRO9 governor above is untouched and still binds first.
LONG_RUN_MAX_FRAC_BY_PHASE = {"build": 0.38, "peak": 0.45}
REBASE_LONG_CAP = 0.35     # pure-easy blocks (re-base) keep the original cap — leave the cautious restart untouched
LONG_RUN_MIN_KM = 4.0      # a "long run" the ACWR governor clips below this isn't functioning as a long run —
                           # relabel it a shakeout (never force load past the safety ceiling). See _mark_load_integrity.
# §P1 — every shape week carries its PERIODIZATION ROLE and its PHASE as real fields. Before this the
# only carrier was the human `intent` sentence, which seven governors then re-parsed (`_is_down`), so a
# week's role was encoded in display copy: rewording a sentence silently moved the §PRO2 trough anchor,
# the taper's non-down chain, the load-integrity pass and the banking gates at once. The house rule is
# that a governor publishes its decision variable rather than making its readers reconstruct it.
# `intent` stays the sentence it always was; `role`/`phase` are what the engine reads. They ride the
# `{**wk}` spread into the published week, so the plan payload now carries them too.
REBASE_SHAPE = [
    {"wk": 1, "km": 13, "runs": 3, "long": 5, "strides": 0, "phase": "rebase", "role": "build", "intent": "Re-establish frequency — pure easy feel, HR controlled, no urge to stop"},
    {"wk": 2, "km": 15, "runs": 4, "long": 6, "strides": 0, "phase": "rebase", "role": "build", "intent": "Add the 4th run if week 1 felt easy"},
    {"wk": 3, "km": 17, "runs": 4, "long": 6, "strides": 2, "phase": "rebase", "role": "build", "intent": "First gentle neuromuscular touch — strides ×2"},
    {"wk": 4, "km": 13, "runs": 3, "long": 5, "strides": 0, "phase": "rebase", "role": "down", "intent": "Down week — consolidate (masters + post-illness conservative)"},
    {"wk": 5, "km": 18, "runs": 4, "long": 7, "strides": 2, "phase": "rebase", "role": "build", "intent": "Extend easy aerobic volume"},
    {"wk": 6, "km": 19, "runs": 5, "long": 7, "strides": 2, "phase": "rebase", "role": "build", "intent": "End-of-block check → optional relaxed 5k probe, ready for base-build"},
]
# Run-day layouts per weekly frequency (0=Mon … 6=Sun). The block is Monday-anchored
# (_rebase_start), so these are REAL weekdays. Every layout ENDS on Sunday (offset 6): the long run
# lands on the calendar weekend (where _distribute_week assigns is_long), AND because a week never
# ends on a rest, two consecutive weeks can't strand a double rest at the boundary — fixes the
# 2026-06-22 cross-week seam (a 3-run week ending Sat + the next week resting Mon). Within a week no
# 3 run days fall consecutively; 6 runs/wk is the unavoidable exception (only one rest day).
RUN_DAY_LAYOUTS = {
    1: [6],                    # Sun
    2: [2, 6],                 # Wed, Sun
    3: [1, 3, 6],              # Tue, Thu, Sun
    4: [1, 3, 5, 6],           # Tue, Thu, Sat, Sun
    5: [0, 1, 3, 5, 6],        # Mon, Tue, Thu, Sat, Sun
    6: [0, 1, 2, 4, 5, 6],     # Mon–Wed, Fri–Sun (one rest, Thu)
    7: [0, 1, 2, 3, 4, 5, 6],
}


# ── §DAYPREF — the athlete's own week shape ──────────────────────────────────
# RUN_DAY_LAYOUTS above is the HOUSE default, not a law. Which days are rest and which day carries
# the long run are per-athlete facts — a shift worker rests Tuesday and Wednesday, a parent runs long
# on Saturday — and this app is meant to serve any runner, so they belong to the athlete rather than
# to a constant. Two settings express it, and the split between them is deliberate:
#
#  · `long_run_day` is a SINGLE day and it is HARD. The long run anchors the week: the quality walk
#    keeps a clear day either side of it, §PRO24's easy ladder orders the short runs by their
#    distance from it, and §PRO9 caps it on its own. It is the one day the athlete names outright.
#
#  · `rest_day_rank` is a RANKED list and it is SOFT. It has to be: the run count MOVES inside a
#    single plan (my own 19-week block lays 4-, 5- and 6-run weeks, and §REST2 can re-lay a week UP
#    mid-plan to buy back volume), so "rest Monday and Friday" is UNDEFINED at six runs — only one
#    rest day exists — and underspecified at four, where a third must be placed somewhere. One
#    ranking answers every frequency: take rest days off the top of the list until the week has its
#    quota. A fixed pair of days cannot, which is why this is a ranking and not two more settings.
#
# ⚠ NOTHING SET ⇒ BYTE-IDENTICAL. Both default to empty and every path below then returns the house
# table exactly as before. That is what keeps the ten goldens, and every plan already generated, still.
DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")   # 0=Mon … 6=Sun, the week-offset basis

REST_CLUMP_MAX = 2   # §DAYPREF — the most consecutive REST days a derived layout may create. Two is
#                      an ordinary training pattern (a weekend off, a mid-week double rest); three
#                      starts to be a layoff, and at four runs or more nothing forces one. It is a
#                      ceiling on CLUMPING, not on the ranking: at low frequencies rest days
#                      outnumber run days and a long gap is arithmetic, so the effective ceiling is
#                      the larger of this and what the house layout at that frequency already lives
#                      with (`_rest_clump_ceiling`). The ranking still outranks it — see
#                      `_derive_run_days`' second pass.

# The effective preference, published as ONE tuple so no read can catch it half-applied — the same
# TECH-4 discipline `_config_swap` uses app-side, and it matters here for the same reason: a long-run
# day paired with the previous ranking would lay a week neither setting describes. Seeded from the
# environment at import; `set_day_preferences` overlays the stored setting at startup and after every
# save, exactly as SETTINGS_SPEC's contract describes.
_DAY_PREF = (None, ())


def _parse_day(text):
    """A weekday name → its week offset (0=Mon … 6=Sun), or None if it names no day. Accepts any
    prefix from three letters up ('sat', 'saturday'), case- and space-insensitive, so the setting
    reads the way a person writes it. Deliberately NOT numeric: '1' is Monday to half the world and
    Tuesday to the other half, and this value decides which days the athlete runs."""
    t = (text or "").strip().lower()
    if len(t) < 3:
        return None
    for i, nm in enumerate(DAY_NAMES):
        if t.startswith(nm):
            return i
    return None


def _parse_day_rank(text):
    """A comma- or space-separated ranked day list → a tuple of offsets, most-wanted-rest FIRST.
    Unparseable entries are dropped and a repeated day keeps its FIRST (highest) rank — a ranking is
    a preference, so a typo should cost that one day its place in the queue, never wedge plan
    generation. `validate_setting` is what refuses the typo out loud on the way IN; this stays
    forgiving so a value already stored can never stop the engine laying a week."""
    out = []
    for part in (text or "").replace(",", " ").split():
        d = _parse_day(part)
        if d is not None and d not in out:
            out.append(d)
    return tuple(out)


def day_preferences():
    """The effective (long_run_day, rest_day_rank) in ONE read, so the two can never disagree."""
    return _DAY_PREF


def set_day_preferences(long_day_text, rest_rank_text):
    """Publish the athlete's week shape as one atomic swap. Called at import from the environment,
    and by the app's `apply_settings_overrides` at startup and after every settings save."""
    global _DAY_PREF
    _DAY_PREF = (_parse_day(long_day_text), _parse_day_rank(rest_rank_text))


def _has_day_pref():
    """Whether the athlete has expressed ANY week-shape preference. ⚠ Not `any(day_preferences())`:
    Monday is offset 0, which is falsy, and that reading would silently ignore the one athlete who
    asked for a Monday long run."""
    long_day, rest_rank = day_preferences()
    return long_day is not None or bool(rest_rank)


set_day_preferences(os.environ.get("SH_LONG_RUN_DAY"), os.environ.get("SH_REST_DAY_RANK"))


# SH-142 — THE ATHLETE'S CEILING ON RUNS PER WEEK. The engine still CHOOSES each week's frequency (the
# re-base climbs 3 → 5, Base and Build hold BASE_RUNS, the §REST2 spread re-lays to RELAY_MAX_RUNS); the
# setting only ever LOWERS it. It is applied where a run count becomes days (`generate_block`'s copy of
# the shape, the layout lookup in `_distribute_week`) and wherever a lay would ADD a day (the §REST2
# re-lay, the §REST append, a race on a rest day), and the runs already done this week count against it
# (the §6o remainder). The load a capped week cannot hold on its days follows §REST's contract: the
# shape cap stands, the week sheds, and it says how much (`cap_held`, `rest_shed_km`). No ceiling moves.
# The week's LOAD is not the ceiling's to decide. A capped plan is laid from the UNCAPPED road: `generate_plan`
# plans it once with the ceiling lifted (the shadow pass), then each capped week takes the shadow week's
# charge (`_intent_trimp`) and no run longer than the shadow week's own (`_shadow_ceilings`). The runs the
# ceiling removes take their load with them, flagged. Fewer runs carry less; they are not made longer.
# Below 3 the engine's week (a long run, an easy run, a quality day) does not exist; above 6 there is
# nothing to cap. No setting ⇒ every function below is the identity ⇒ every plan byte-identical.
# Idea from Andrel666's fork (PR #2); our own code.
MAX_RUNS_RANGE = (3, 6)
_MAX_RUNS = None
# True while `_intent_trimp` searches a capped week as the engine chose it. A ContextVar, not a write to
# `_MAX_RUNS`: waitress serves on several threads, and one plan's search must never lift another's cap.
_CAP_LIFTED = contextvars.ContextVar("sh_cap_lifted", default=False)
# The shadow pass's record ({("allowed", week start, site): charge, ("size", week start): (long km, easy
# km)}): `_SHADOW_REC` while the uncapped road is planned, `_SHADOW` while the capped plan reads it.
_SHADOW_REC = contextvars.ContextVar("sh_shadow_rec", default=None)
_SHADOW = contextvars.ContextVar("sh_shadow", default=None)


def _parse_max_runs(text):
    """'4' → 4; empty, malformed or outside MAX_RUNS_RANGE → None (no cap). Forgiving like the day
    parsers: the settings layer refuses bad input out loud, and a stored typo must never stop a plan."""
    try:
        n = int(str(text).strip())
    except (TypeError, ValueError):
        return None
    return n if MAX_RUNS_RANGE[0] <= n <= MAX_RUNS_RANGE[1] else None


def set_max_runs(text):
    """Publish the athlete's runs-a-week ceiling (None = no cap). Called at import from the
    environment, and by the app's `apply_settings_overrides` at startup and after every save."""
    global _MAX_RUNS
    _MAX_RUNS = _parse_max_runs(text)


def max_runs():
    """The athlete's ceiling on runs a week, or None."""
    return _MAX_RUNS


def _cap():
    """The ceiling in force for THIS lay: the athlete's, or None while the shadow pass plans the
    uncapped road. Every engine read of the ceiling goes through here."""
    return None if _CAP_LIFTED.get() else _MAX_RUNS


def _cap_runs(n):
    """`n` held to the athlete's ceiling. Never raises a count; no cap (or no `n`) ⇒ `n` unchanged."""
    _c = _cap()
    return n if _c is None or n is None else min(n, _c)


def _cap_lowered(wk):
    """SH-142 — whether the athlete's ceiling LOWERED this week's frequency: the run count the engine
    chose (`runs_uncapped`, set by `generate_block` when the ceiling lowered it; `runs` for a week laid
    directly) is above the ceiling. The low-frequency rules below apply only there. A week the engine
    laid on as many runs as the ceiling allows, or fewer, is the engine's own design: a ceiling of 5
    on a 5-run week changes nothing in it."""
    _c = _cap()
    if _c is None:
        return False
    return (wk.get("runs_uncapped") or wk.get("runs") or 0) > _c


set_max_runs(os.environ.get("SH_MAX_RUNS"))


# SH-72 (0.99.0) — THE ATHLETE'S CEILING ON DISTANCE PER WEEK. A load ceiling like the others, not a
# change of shape: the weekly search (`_max_week_trimp`) and every lay judge (`_lay_breaches`) refuse a
# week whose training runs add up to more than it, so the week is laid at the most load that fits
# under it and every other ceiling. The race itself does not count and is never shortened. The runs
# already done this week count: a part-run week's days ahead get what the limit has left. It holds
# in every regime and through the runs-a-week shadow pass (it is a load ceiling, not a run count, so
# `_CAP_LIFTED` does not lift it). Set in kilometres, whatever the display units. No setting ⇒ None
# everywhere ⇒ every plan byte-identical.
WEEK_KM_MAX_RANGE = (10, 300)
RACE_RUN_MATCH = 0.25   # SH-72 — a run within ±25 % of a race's distance, on its day, is the race (`_week_race_km_run`)
_WEEK_KM_MAX = None


def _parse_week_km_max(text):
    """'95' → 95.0; empty, malformed or outside WEEK_KM_MAX_RANGE → None (no limit). Forgiving like
    `_parse_max_runs`: the settings layer refuses bad input out loud, a stored typo never stops a plan."""
    try:
        v = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    if v != v:                                   # NaN
        return None
    return v if WEEK_KM_MAX_RANGE[0] <= v <= WEEK_KM_MAX_RANGE[1] else None


def set_week_km_max(text):
    """Publish the athlete's distance-per-week ceiling (None = no limit). Called at import from the
    environment, and by the app's `apply_settings_overrides` at startup and after every save."""
    global _WEEK_KM_MAX
    _WEEK_KM_MAX = _parse_week_km_max(text)


def week_km_max():
    """The athlete's ceiling on km a week, or None."""
    return _WEEK_KM_MAX


# §BLOCK — THE BLOCK STEP. Each block of an A-race chain after the first may peak at most this share
# above the block before it: its weeks are laid under `BLOCK_PEAK_STEP` over the previous block's
# peak training week (weeks already run count what was run, weeks ahead what is laid; the race never
# counts). Davis (Marathon Excellence for Everyone) puts a cycle-to-cycle rise in peak mileage at about
# 10–20 % (+8–15 km a week), with 25–30 % the unsafe end, on tissue timescales of months (tendon) to a
# year (bone); 0.15 is the middle of the band. It is a load ceiling exactly like the
# athlete's weekly distance limit (SH-72): the lower of the two holds a week. The first block of a road
# has no block before it on this road, so no step applies there. Before §BLOCK a fixed weekly limit
# held every block at the same peak, so a second block could not build on the first.
BLOCK_PEAK_STEP = 0.15


def _phase_segment(key):
    """§BLOCK — the chain segment a phase key belongs to: `periodize_chain` keys segment 0 bare
    ("rebase", "base", … "taper") and segment k with the suffix k ("recovery1", "base1", … "taper1")."""
    tail = ""
    for ch in reversed(str(key or "")):
        if not ch.isdigit():
            break
        tail = ch + tail
    return int(tail) if tail else 0


def _block_peak_km(db, weeks, today):
    """§BLOCK — a block's peak training week: weeks fully run read the activity log (their km less the
    races run in them), every other week its laid training km (`_week_km`). None when nothing is known."""
    from datetime import timedelta
    best = None
    for w in weeks or []:
        km = None
        ws = w.get("start")
        if db is not None and ws:
            try:
                wd = _date(ws)
            except (TypeError, ValueError):
                wd = None
            if wd is not None and wd + timedelta(days=6) < today:
                try:
                    _, run_km = _current_week_actuals(db, wd)
                    km = max(0.0, run_km - _week_race_km_run(db, wd, wd + timedelta(days=6), today_run=True))
                except sqlite3.OperationalError:
                    km = None
        if km is None:
            km = _week_km(w.get("sessions") or [])
        if km and (best is None or km > best):
            best = km
    return best


def _week_km_ceiling(block_cap):
    """§BLOCK — (ceiling, axis) for one week: the lower of the athlete's weekly limit and the block step.
    The axis names the one that holds, so the limits card says which it was; (None, "week_km") when neither
    is set, which is every plan before §BLOCK without a weekly limit."""
    user = week_km_max()
    if block_cap is None or (user is not None and user <= block_cap):
        return user, "week_km"
    return block_cap, "block_km"


def _week_km(sess, skip=()):
    """The training km of a lay: every run but the race (the goal, not training, and never cut). `skip`
    holds the race days of the week: a lay made before `_place_race` still has the run the race will
    replace on that day, and it must not count either, or the race would cost the other days its km."""
    return sum((x.get("km") or 0.0) for x in (sess or [])
               if not x.get("race") and x.get("date") not in skip)


def _week_km_over(sess, cap, skip=()):
    """SH-72 — True when the lay's training km exceed `cap` (None ⇒ never). The judge's one km test."""
    return cap is not None and _week_km(sess, skip) > cap + 1e-9


def _week_km_skip(race, week_start):
    """SH-72 — the day the week's race takes (`_race_in_week`: the one race `_place_race` lays), whose
    run the lay still holds until the race replaces it. A second race in the week is not laid, so its day
    keeps a training run, and that run counts."""
    _r = _race_in_week(race, week_start)
    return frozenset([str(_r["date"])[:10]]) if _r else frozenset()


def _week_km_held(lay, charge, cap, skip=()):
    """SH-72 — whether the athlete's weekly limit is what stopped this week growing: one more TRIMP on
    the lay the search sized (`carve=False`, as `_max_week_trimp` lays it) would put its training km
    over the limit. Read on that lay, not by distance to the limit, because the published week can sit
    under it: the threshold run carved into it afterwards keeps the week's TRIMP at a faster pace, so
    it covers the same load in fewer km (det/week-km-limit (c): held at a 92 km limit, laid at 90.8
    with its threshold run). None/no limit ⇒ False."""
    if cap is None or lay is None or charge is None:
        return False
    return _week_km_over(lay(charge + 1.0, carve=False)[0], cap, skip)


set_week_km_max(os.environ.get("SH_WEEK_KM_MAX"))


def _rest_days(days):
    """The week offsets a laid week does NOT run."""
    return [d for d in range(7) if d not in set(days)]


def _max_rest_streak(days):
    """Longest run of consecutive REST days in a laid week, measured AROUND THE WEEK SEAM — the week
    repeats, so a layout that rests Sunday and then rests Monday is a two-day gap the athlete
    actually lives, not two separate one-day gaps.

    ⭐ This is the rule the house table used to encode as a SIDE EFFECT. Every layout ended on Sunday,
    and the comment on RUN_DAY_LAYOUTS says why: "because a week never ends on a rest, two consecutive
    weeks can't strand a double rest at the boundary — fixes the 2026-06-22 cross-week seam". Once the
    long run is free to leave Sunday that side effect is gone, so the constraint has to be stated in
    its own right rather than inherited from where the long run happened to sit."""
    rest = set(_rest_days(days))
    if not rest:
        return 0
    if len(rest) == 7:
        return 7
    best = cur = 0
    for d in list(range(7)) * 2:          # twice round the week, so the seam is measured like a gap
        cur = cur + 1 if d in rest else 0
        best = max(best, cur)
    return min(best, len(rest))


def _rest_clump_ceiling(n):
    """How clumped a derived layout's rest days may get at `n` runs/week: the larger of
    REST_CLUMP_MAX and what the HOUSE layout at that frequency already lives with. Self-calibrating
    on purpose — at two runs a week five days are rest and a three-day gap is arithmetic, so a flat
    constant would refuse every legal layout and the athlete's preference would fall back to the
    table without ever saying so. Whatever the default already does is, by definition, allowed."""
    house = RUN_DAY_LAYOUTS.get(n)
    return max(REST_CLUMP_MAX, _max_rest_streak(house) if house else 0)


def _derive_run_days(n, long_day, rest_rank):
    """§DAYPREF — the run-day layout for `n` runs BUILT from the athlete's preference instead of read
    out of RUN_DAY_LAYOUTS.

    Rest days come off the top of `rest_rank`, skipping any candidate that would (a) rest the
    long-run day or (b) push the seam-aware rest clumping past `_rest_clump_ceiling(n)`. When the
    ranking runs out, the HOUSE layout's own rest days for this frequency fill the remainder, and
    only then any day still free — so a partial ranking ("just keep Friday off") degrades toward the
    default shape rather than toward an arbitrary one.

    ⭐ THE RANKING OUTRANKS THE CLUMP CEILING when the two cannot both hold (the second pass). The
    athlete named these days; a preference the engine quietly overrules is worse than a gap it can
    describe. Same ruling as the run-day streak below — their choice, their streak.

    The greedy accumulation is sound because adding a rest day can only lengthen the rest streak,
    never shorten it, so checking each candidate as it lands is equivalent to checking the finished
    set — and where greed paints itself into a corner, the second pass is what gets out."""
    if n <= 0:
        return []
    if n >= 7:
        return list(range(7))
    quota = 7 - n
    ceiling = _rest_clump_ceiling(n)
    house_rests = _rest_days(RUN_DAY_LAYOUTS.get(n) or [])
    order = (list(rest_rank)
             + [d for d in house_rests if d not in rest_rank]
             + [d for d in range(7) if d not in rest_rank and d not in house_rests])
    rests = []
    for allow_clump in (False, True):     # pass 1 honours the ceiling; pass 2 is the athlete's word
        for d in order:
            if len(rests) >= quota:
                break
            if d in rests or d == long_day:      # the long run's day is never a rest day
                continue
            if not allow_clump:
                cand = set(rests) | {d}
                if _max_rest_streak([x for x in range(7) if x not in cand]) > ceiling:
                    continue
            rests.append(d)
        if len(rests) >= quota:
            break
    return sorted(d for d in range(7) if d not in set(rests))


def _run_days(n):
    """Day-of-week slots for n weekly runs. With no §DAYPREF preference set this is the vetted house
    layout, unchanged: spread to avoid 3 consecutive run days, with the long run on the last slot and
    every layout ending Sunday, so a week never ends on a rest. With a preference set it is the
    athlete's own derived layout. Falls back to an even spread (which also spans 0..6, hence ends on
    Sunday) for a frequency the table does not name."""
    if n <= 0:
        return []
    if _has_day_pref():
        return _derive_run_days(n, *day_preferences())
    if n in RUN_DAY_LAYOUTS:
        return RUN_DAY_LAYOUTS[n]
    if n == 1:
        return [6]
    return sorted({round(i * 6 / (n - 1)) for i in range(n)})


def _long_slot(days):
    """Which SLOT of a laid week carries the long run.

    Default (no preference) is the LAST slot — every house layout ends Sunday, so that is the Sunday
    long run, and this path stays byte-identical to the `long_idx = n - 1` it replaces.

    With a preferred long day set, it is that day's slot. If the day is not in this week's set — §AV
    blocked it, §JR shed it, or a low-frequency week never reaches it — the NEAREST laid day takes
    the long run instead, because "my long run is Wednesday" is better served by Tuesday or Thursday
    than by whatever happens to end the week. A tie — the preferred day blocked with a free day
    either side — breaks to the LATER one, which is both deterministic and the right answer: the
    long run is the week's biggest session and the house default puts it at the END of the week
    precisely so the easy days bank in front of it. Sliding Wednesday's long run back to Tuesday
    would make it the week's second day; Thursday keeps the shape the athlete asked for.

    ⚠ Call this BEFORE §PRO9's spread appends extra easy days: `days` is not re-sorted after an
    append, so a slot index is only meaningful against the day set the week was laid on."""
    if not days:
        return 0
    long_day, _ = day_preferences()
    if long_day is None:
        return len(days) - 1
    if long_day in days:
        return days.index(long_day)
    return min(range(len(days)), key=lambda i: (abs(days[i] - long_day), -days[i]))


AV_MAX_STREAK = 3   # §AV — a relocation may never create a run-streak longer than this (the n=6
#                     layout's unavoidable 3 is the ceiling); if every candidate would, the run is
#                     SHED instead — blocked days make a week lighter, never denser.

# §REST2 — the §PRO9 spread RE-LAYS to the next template up instead of appending a loose day.
# `AV_MAX_STREAK` is the right rule for an ARBITRARY day (§AV's relocation, §REST's append): a day
# dropped into a vetted layout can chain anything. It is the wrong rule for a whole VETTED layout,
# and applying it there is what made §REST's gate unsatisfiable — every candidate day added to
# RUN_DAY_LAYOUTS[5] chains 4, so the spread could never fire, and the volume it exists to hold
# was shed instead (measured: −6.3 km at a 11 km cap, −18.4 km at 7 km, on a 54 km week).
RELAY_MAX_RUNS = 6        # the highest weekly frequency the spread may re-lay to. RUN_DAY_LAYOUTS[7]
#                           is all seven days — no rest day at all, the 2026-07-16 pathology — so 6
#                           is the ceiling. It is also the book's own structure for a runner at
#                           volume: Davis reports athletes over 160 km/wk running best when they
#                           compress that mileage into six days and take a rest day, and — on the
#                           very question this lever decides — that the same weekly mileage spread
#                           over MORE days of running is, on balance, less stressful on the body
#                           (Marathon Excellence for Everyone). More days, shorter runs: the same
#                           durability principle §PRO9's spread was written for.
REST_SHED_MIN_KM = 0.5    # …and below this, a week the picker gated did not actually give anything
#                           up (rounding), so it is not flagged as held. See the marker itself.
RELAY_MAX_SEAM_STREAK = 6  # …but a re-lay may not chain more consecutive run days than this ACROSS
#                           the week seam. Six runs in seven days means exactly one rest day, so a
#                           6-run week following a 6-run week runs Fri→Wed and rests Thursday: the
#                           seam is 6 BY CONSTRUCTION at that frequency, and this constant states it
#                           rather than leaving it implicit in the layout table. AV_MAX_STREAK still
#                           owns the WITHIN-week shape (every layout up to 6 satisfies it), which is
#                           what stops a re-lay from reaching the no-rest week.



def _max_streak(days):
    """Longest run of consecutive days in `days` (§AV day spacing). Lived in the self-test
    section until TECH-1 moved the battery out and revealed the engine had been calling it —
    it is engine code, and now it sits with the engine."""
    days = sorted(days); best = cur = 1
    for a, b in zip(days, days[1:]):
        cur = cur + 1 if b == a + 1 else 1
        best = max(best, cur)
    return best


def _streak_ceiling(base):
    """The longest run-streak an §AV relocation or a §PRO9 spread day may CREATE.

    Normally AV_MAX_STREAK: an arbitrary day dropped into a week can chain anything, which is the
    whole reason that constant exists.

    §DAYPREF changes what "arbitrary" means. An athlete who asked to rest Saturday and Sunday has
    ALREADY chosen a five-day streak — it is arithmetic, not an accident — and judging their added
    day against 3 refuses EVERY candidate, so the run is shed instead of moved. That is §REST2's
    pathology exactly, one governor over: a rule written for a loose day applied to a whole layout
    the athlete vetted. So their own layout sets the floor, and the rule keeps its real meaning —
    a relocation may not make the week DENSER THAN THEY ASKED FOR.

    ⚠ With no preference set this returns AV_MAX_STREAK unchanged, so every existing path is
    byte-identical. It is deliberately gated on the preference rather than on `max()` alone: the
    7-run layout has a streak of 7, and a bare `max()` would quietly hand every athlete that
    ceiling on any week the templates ever laid at seven runs."""
    return max(AV_MAX_STREAK, _max_streak(base)) if _has_day_pref() else AV_MAX_STREAK


def _week_run_tail(sessions, week_start_iso):
    """§REST — the count of consecutive RUN days ENDING a laid week (offset 6 = its last day),
    e.g. 3 for a week laid […, 4, 5, 6] and 0 for one that rests on its final day. This is the
    `prev_tail` the NEXT week's §REST gate measures the cross-week seam against. Rest entries
    don't count (a 0×-eased day is not a run); an entry without a parseable date (a placeholder
    in a hand-built fixture) contributes nothing — a gap can't set the baseline."""
    offs = set()
    for s in (sessions or ()):
        if (s.get("kind") or "") == "rest" or not s.get("date"):
            continue
        try:
            offs.add((_date(s["date"]) - _date(week_start_iso)).days)
        except (TypeError, ValueError):
            continue
    tail = 0
    while (6 - tail) in offs:
        tail += 1
    return tail

def _av_run_days(n, blocked_offsets):
    """§AV — availability-aware run-day slots: the template layout re-laid around blocked week
    offsets (0=Mon…6=Sun). Minimal displacement: unblocked template slots stay put; each blocked
    slot relocates to the free day minimizing (resulting max run-streak, distance, day) — ties break
    to the earlier day, so the choice is deterministic and a ±1-day slide beats a far jump. A
    relocation that would force a streak > AV_MAX_STREAK (or has no free day at all) is SHED
    (reduce-only: §AV may move or remove load, never cram it). The sorted result's last slot is the
    long run — "long = last available day" generalizes the template's fixed Sunday. Returns
    (days, shed_count); blocked days that were rest anyway return the template untouched.
    ⚠ §DAYPREF — this no longer decides WHICH day is the long run; `_long_slot` does, reading the
    day set this returns. With no preference the answer is the same one this used to state ("long =
    last available day", generalising the template's fixed Sunday); with a preferred long day that
    availability blocked, the nearest surviving day takes it rather than whatever ends the week."""
    base = _run_days(n)
    blocked = set(blocked_offsets or ())
    if not blocked & set(base):
        return list(base), 0
    days = [d for d in base if d not in blocked]
    for b in [d for d in base if d in blocked]:
        cands = [c for c in range(7) if c not in blocked and c not in days]
        if not cands:
            continue                                   # nowhere to go — shed
        best = min(cands, key=lambda c: (_max_streak(sorted(days + [c])), abs(c - b), c))
        if _max_streak(sorted(days + [best])) > _streak_ceiling(base):   # §DAYPREF
            continue                                   # any placement over-densifies — shed
        days.append(best)
        days.sort()
    return days, n - len(days)


def _av_share(wk, av_days, av_shed, av_off):
    """§AV — the share of the week's charge an away week keeps: its run days left over the week's run
    count, 1.0 when no run was shed. SH-142 — on a week the athlete's ceiling lowered, never more than
    the same week would keep uncapped (`runs_uncapped`): a smaller layout loses fewer runs to the same
    away days, and its share would rise (golden away-week at 4 runs: 59.3 km on days that held 48.3
    uncapped). No cap ⇒ no `runs_uncapped` ⇒ the old expression, byte-identical."""
    frac = (len(av_days) / max(1, wk["runs"])) if av_shed else 1.0
    r0 = wk.get("runs_uncapped")
    if r0 and av_off:
        d0, s0 = _av_run_days(r0, av_off)
        frac = min(frac, (len(d0) / max(1, r0)) if s0 else 1.0)
    return frac


def _av_keep(lay, t, av_days, av_frac, breaches):
    """§AV (SH-122) — the share of the governed charge `t` a week whose away days shed a run keeps.
    The shed prorate (`av_frac`, the template's runs the days left can hold) assumes the week lays every
    template run. A thin week whose short days were shed into its long run (§JR) lays that one run, on
    a day the away days left; the charge `t` is what that run alone fits, so the prorate would only cut
    the run, and a deep enough cut lays nothing. Such a week keeps the whole charge, provided the same
    week with no day away fits that charge too (`breaches` passes its lay at `t`): `t` comes from the
    away week's own search, which can settle a little above the no-away week's, and an away day may never
    add load. `lay` lays the week at a charge, on the days left, and takes `days_override`/`av_blocked`
    as keyword overrides; `breaches(sessions, day_trimps, t)` is the lay's ceiling judge. Any other week
    keeps `av_frac`.
    (Counting the runs the week would lay with no day away, and keeping the share of those the days
    left hold, was measured and refused: on 3,334 of 55,296 grid weeks it laid more than the same week
    with no day away, up to +2.6 km.)"""
    if av_frac >= 1.0:
        return 1.0
    sessions, _ = lay(t)
    runs = [s for s in sessions if (s.get("km") or 0) > 0 and s.get("kind") not in ("rest", "race")]
    if len(runs) != 1 or runs[0].get("kind") not in ("long", "long_mp", "long_hm", "easy"):
        return av_frac
    home, home_dt = lay(t, days_override=None, av_blocked=None)
    return av_frac if breaches(home, home_dt, t) else 1.0


# Base phase (§6f Step B) — the aerobic-base block after the re-base. A gentle, mostly-under-cap
# volume ramp (the ACWR governor in generate_block is the hard ceiling regardless), with a 3:1
# load:recovery mesocycle. Conservative posture: hold the 5-run week (frequency-advance is the
# banking-gated §6e step, deferred); long run grows but stays ≤ LONG_RUN_MAX_FRAC of the week.
BASE_RUNS = 5
BASE_WEEKLY_RAMP = 0.045   # ~4.5%/wk *intent* — keeps Base mostly below the cap (re-base posture)
BASE_DOWN_EVERY = 4        # every 4th week is a down week (3 build : 1 recovery)

# (§6h CTL-responsive volume FLOOR removed 2026-06-30 — superseded by the §PRO assertive ride, which is
# the proper fitness-tracker; the floor was dormant in real plans because the re-base decay kept measured
# CTL below its activation band. Caution is now a clean conservative ramp.)

# §PRO1 (regime re-engineering) — CTL-ramp-rate ceiling. A second, science-based brake layered into
# the per-week governor alongside the ACWR ceiling: the week's load may not make CTL rise faster than
# CTL_RAMP_MAX points/week. ACWR caps the ACUTE spike; this caps the CHRONIC-load growth — the
# connective-tissue temper (tendon/bone adapt over weeks, ACWR is partly blind to them). Riding the
# ACWR soft cap continuously grows CTL ~8%/wk, so this absolute cap is the high backstop that bites
# only on a strong rebuild (~CTL 60+), with the §PRO6 duration limiter handling sustained near-ceiling
# riding. My choice: MODERATE (~5 pts/wk, upper end of standard ramp-rate guidance). Threaded as an
# OPTIONAL governor arg (default None ⇒ today's exact behaviour) so caution stays byte-identical and
# only the assertive regime (§PRO2) passes it. NEVER raises the allowance — a pure additional ceiling.
CTL_RAMP_MAX = 5.0         # max CTL points/week the plan may add (the assertive-regime tissue backstop)
# §TP2 — the weekly-load search's UPPER BOUND, and the reason it is a named constant now. This is the
# `hi` of `_max_week_trimp`'s binary search, and for its whole life it was the literal 700.0 sitting
# inside the function. That is not a policy, it is a search range — but a search that returns `lo`
# CANNOT report an allowance above its own `hi`, so a week whose real governed allowance exceeded 700
# was silently clipped to 700 and nothing anywhere said so. It had become THE volume governor: on the
# live 2026-08-31 plan every build and peak week pinned at 700–701 TRIMP, and the 73.4 km/wk plateau
# read as the plan's prescribed volume was just 700 ÷ (easy pace × the §TP price). Not
# ACWR (whose per-day test §PRO17 deliberately stands down on assertive weeks in favour of the
# biomechanical bounds), not CTL_RAMP_MAX, not §3.1 — a literal in a search range. Removing the ACWR
# and ramp ceilings entirely left the plateau EXACTLY where it was; that is what identified it.
# ⭐ THE TEST THAT MAKES RAISING IT SAFE, and the only reason it is 1000: a real governor must take
# over. It does. At `hi` = 850 and at 900 the block is IDENTICAL (816.5 km, max week 835 TRIMP)
# because CTL_RAMP_MAX binds first — projected CTL climbs exactly +5.0/wk through the peak phase.
# The bound stops deciding and a constant calibrated against the athlete's own 239 weekly samples
# starts. 1000 is set clear of that hand-over so this is a search range again and never a ceiling;
# det/week-trimp-bound holds it there by proving the same block comes out at 1000 and at 2000.
# ⚠ A future reader raising the real governors must re-check this: the day CTL_RAMP_MAX or the ACWR
# ceiling permits more than the bound, this literal is silently governing again.
# SH-72 (0.99.0) — THAT DAY CAME. A fitter runner is allowed more: at CTL ~140 the chronic ramp permits
# ~1100–1200 TRIMP a week, so a projected peak sat at 1000 with nothing binding but the long-run limit.
# So this is now the first range, and `_max_week_trimp` doubles it (up to WEEK_TRIMP_SEARCH_WIDEN times)
# for a week that pinned at its top, keeping the wider answer only when a test stopped it there. Every
# week the first range could size is searched exactly as before. Not a flat 2000: on a week where NO
# test binds (an away week whose runs sit at their caps, SH-145) a search runs to the top of whatever
# range it is given, and a flat 2000 doubled that fiction for every runner; such a week keeps the
# first range's answer, and SH-145 is the fix for it.
WEEK_TRIMP_SEARCH_MAX = 1000.0   # first `hi` for the weekly-load binary search — a RANGE, never a ceiling
WEEK_TRIMP_SEARCH_WIDEN = 3      # SH-72 — doublings tried for a week pinned at the top (1000 → 8000)
# §52 (2026-07-29) — CALIBRATED AT LAST, conditioned on CTL level, because §PRO17 made this the PRIMARY
# governor on late build weeks and it had never been checked against anything. 239 weekly samples over
# 4.7 years. The naive read is misleading: raw p90 gain is +8.94/wk, which would suggest 5.0 is timid.
# Splitting REBOUND weeks (CTL below its own trailing 26-wk peak — coming back, where CTL rises fast
# mechanically because the EWMA sits far under current load) from BUILD weeks (CTL ≥95% of that peak,
# i.e. genuinely new territory) shows where that tail comes from: rebound p90 +9.10 vs build p90 +6.72.
#   BUILD weeks, at the CTL levels this constant actually governs:
#     CTL 75–90  n=14   p50 −0.11  p75 +4.32  p90 +5.86  p95 +6.42   (p90 relative 6.7%)
#     CTL 90+    n=40   p50 −2.34  p75 +4.94  p90 +6.43  p95 +6.72   (p90 relative 6.1%)
# So 5.0 sits at the athlete's p75–p80 on build weeks where it binds — permitting three quarters of what the athlete has
# demonstrated in new territory and refusing the top quarter. LEFT UNCHANGED on that evidence.
# ⚠ TWO LIMITS A FUTURE READER MUST NOT LOSE. (1) Below CTL 75 there are FEWER THAN 5 build weeks in
# the whole corpus — when I was under 75 I was almost always rebounding. So this is calibrated for
# CTL ≥75 and is UNEVIDENCED below it, which is exactly where a plan's first ~10 weeks live: at CTL 50,
# 5.0/wk is ~10% relative, faster than anything the athlete has shown on a build week. (2) Over the range we CAN
# measure, the absolute form (~+6) and the relative form (~6%) are INDISTINGUISHABLE — the band is too
# narrow to separate them — and they diverge precisely in the unevidenced region. The relative variant
# `min(CTL_RAMP_MAX, 0.06 × ctl)` was built and measured on my DB: peak CTL 96.9 → 86.5, block 1070 →
# 928 km, longest long 23.1 → 21.5 km, finish 4:18:09 → 4:24:35. It is the lever if conservatism in the
# early block is ever wanted; it was not taken because it imposes a high-CTL rate on a region with no
# data, at a measurable cost. ⛔ As everywhere on this axis: DEMONSTRATED BEHAVIOUR, never injury —
# my corpus contains none (4 gaps ≥14d in 4.7 years). See PROJECT_LOG §52.

# §PRO6 — duration-aware tissue limiter. Riding the ACWR ceiling sits the athlete at ~1.25 EVERY
# building week, so the connective-tissue load is sustained far longer than under the timid caution
# ramp (and ACWR's 28-day window is blind to multi-week accumulation). The 3:1 down-week cadence
# normally provides the deload, but it can misalign (a long phase, a phase boundary). This is the hard
# SAFETY NET: no more than MESO_MAX_HARD consecutive near-ceiling building weeks without a recovery —
# the (MESO_MAX_HARD+1)th is FORCED to a deload regardless of the shape. Assertive-only; under a normal
# 3:1 shape it never fires (the down week resets the streak first), so it disturbs nothing — it only
# catches the pathological long-grind a thinner moderate-ramp margin (CTL_RAMP_MAX=5) can't otherwise see.
NEAR_CEILING_ACWR = ACWR_SOFT - 0.05   # 1.20 — "near the ceiling" for the consecutive-week count
MESO_MAX_HARD = 4                      # max consecutive near-ceiling building weeks before a forced deload.
#   §MESO4 (0.60.7) — 3 → 4, my call of 2026-09-06 under the "don't limit the athlete's potential where no
#   ceiling breaks" guideline. At 3 the net fired on my live road the moment the §SHARE long runs lifted
#   the week of 08-31 over 1.20 (measured 08-24 1.39, then 1.24 and 1.33 projected): two down weeks in
#   the build (09-14, 10-12), −35 km on the road, race-day CTL 113. At 4 the shape's own 3:1 trough
#   arrives first (09-21) and the net stays what it was written to be — the catch for a grind the
#   cadence misses — not the cadence itself. Every ceiling (ACWR, eq, ladder, chronic ramp) still binds
#   week by week; this only lets a fourth near-ceiling week stand before a recovery is forced.

# §PRO9 — long-run progression cap (the Davis/Aarhus injury lever, ENGINE_SCIENCE.md §3.2). Aarhus
# (Frandsen et al. 2025, n≈5,200): a sharp jump in the SINGLE longest run vs the longest of the trailing ~4 weeks predicts
# injury MORE strongly than weekly-mileage jumps — a biomechanical-axis signal ACWR/TRIMP structurally
# cannot see. HARD cap (my choice): the plan never PRESCRIBES a long run beyond LONG_RUN_STEP_CAP ×
# the longest run of the trailing LONG_RUN_STEP_WINDOW weeks; the clip only ever REDUCES the long-run
# day, and the freed volume redistributes to the week's short easy runs, so weekly total TRIMP + the
# ACWR projection are UNCHANGED (only the single long-run spike shrinks — and a smaller spike can only
# lower peak transient, never raise it). Assertive-only, caution byte-identical — the §PRO8 template.
# Magnitude 🟡 LITERATURE (+10% = the 10% rule); earn a looser step from my corpus before widening.
LONG_RUN_STEP_CAP = 1.10    # max long-run jump vs the trailing-window longest (+10%)
LONG_RUN_STEP_WINDOW = 4    # trailing weeks whose longest run sets the progression baseline

# §LRMAX (SH-53, 0.85.0) — the long run's absolute ceiling, two limbs, the shorter binds. DISTANCE 35 km:
# where the measured benefit stops — Fokkema et al. 2020 (441 marathoners: a longest run over 35 km was
# no faster than 30–35 km and carried the same injury rate; "it does not seem necessary to include an
# endurance run of more than 35 km"), Knopp et al. 2024 (92 plans: longest run 31–35 km at every weekly
# volume), Davis (32–35 km at 90–95 % MP). TIME 3 h 30 min at the run's own planned pace: time on feet,
# not distance, is what a slower runner's legs and fuel pay for (more steps per km, Hunter et al. 2019;
# damage climbs with duration); no outcome study isolates it, so the number is the athlete's call
# (2026-10-24), inside the coaching range (2.5 h, Daniels, up to about the runner's marathon time,
# McMillan). Folded into §PRO9's `long_km_cap`, so it only
# ever lowers that ceiling, on the same assertive-only path (caution has no long-run cap at all).
LONG_RUN_MAX_KM = 35.0
LONG_RUN_MAX_MIN = 210
# §LRDIST (SH-143) — the long-run limit follows the race the week builds toward. 35 km / 3 h 30 above is
# a marathon number, and the base, build and peak shapers size a week from fitness, not from the race,
# so a half or 10 km road grew its long run toward 35 km as a marathon road does. HALF 26 km: Fokkema
# et al. 2020 (556 half-marathoners: a longest run over 21 km went with a finish 3.9 min faster than one
# of 15–21 km, less decline in pace, and no more injuries); the study's top band is open-ended, so the
# study does not say where the gain stops, and 26 km is a judgement above its 21 km line. TIME 2 h 30
# min: Daniels' cap on any long run. 10 KM 22 km or 2 h and 5 KM 20 km or 1 h 45: no outcome study;
# judgements, set on the generous side so this limit does not hold back a runner the other ceilings
# allow. A week with no shorter race ahead (marathon, custom, no race, or a shorter race whose build
# runs on into a marathon) carries no `race_type` and keeps the marathon limit, so its plan is
# unchanged. As §LRMAX, the kilometres a held run loses go to the week's easy runs; caution adds no
# run day, so when its easy runs reach the limit and the long run is at the limit or its share
# ceiling, a caution week sheds the rest and says how much (`limit_shed_km`).
LONG_RUN_MAX_BY_RACE = {"half": (26.0, 150), "10k": (22.0, 120), "5k": (20.0, 105)}
_LRDIST_NAME = {"half": "half-marathon", "10k": "10 km", "5k": "5 km"}


def _long_run_max(wk=None):
    """§LRDIST — (km, minutes): the long-run limit of the race `wk` builds toward; the marathon limit
    for any other week. Reads the module constants at call time (selftests patch them)."""
    t = str((wk or {}).get("race_type") or "").lower() if isinstance(wk, dict) else ""
    return LONG_RUN_MAX_BY_RACE.get(t, (LONG_RUN_MAX_KM, LONG_RUN_MAX_MIN))


def _lrdist_race_type(phases, i):
    """§LRDIST — the race whose long-run limit holds the weeks of `phases[i]`; "" = the marathon limit.
    A segment builds toward the race its taper freshens for, AND toward every later race that has no
    build of its own: a segment after a taper with no `base` phase and fewer than
    CHAIN_FULL_CYCLE_MIN_WEEKS weeks of bridge and peak (§CHAIN2's short bridge, a few weeks between
    races) runs on this segment's fitness, so this build is that race's build too. A segment with a base,
    or a bridge long enough to be a build (a subordinate race always gets the bridge, however long its
    runway), is its own: the walk stops there. Of the races met, the most generous limit holds (a
    marathon or custom race among them ⇒ "", the marathon limit, no stamp)."""
    met, j = [], i
    while True:
        t = next((k for k in range(j, len(phases)) if phases[k].get("kind") == "taper"), None)
        if t is None:
            break
        met.append(str(phases[t].get("type") or "").lower())
        nxt = next((k for k in range(t + 1, len(phases)) if phases[k].get("kind") == "taper"), None)
        if nxt is None:
            break
        _seg = phases[t + 1:nxt]
        if (any(p.get("kind") == "base" and (p.get("weeks") or 0) > 0 for p in _seg)
                or sum((p.get("weeks") or 0) for p in _seg if p.get("kind") in ("bridge", "peak", "build"))
                >= CHAIN_FULL_CYCLE_MIN_WEEKS):
            break
        j = t + 1
    if not met or any(m not in LONG_RUN_MAX_BY_RACE for m in met):
        return ""
    return max(met, key=lambda m: LONG_RUN_MAX_BY_RACE[m])


# §PRO21 — the long run has to BE the long run. Every long-run constant above this line is a CEILING
# (LONG_RUN_MAX_FRAC/BASE_LONG_FRAC = the Daniels/Hansons share cap; LONG_RUN_STEP_CAP = the Aarhus
# jump cap). Nothing expressed what the long run is FOR, and the only floor was the absolute
# LONG_RUN_MIN_KM stub check — so a long run could stop functioning as one while sailing past it.
# §PRO9's clamp bounds every easy day at the SAME +10% ceiling as the long slot: correct on the
# biomechanical axis (no run may jump), silent on SHAPE. Once weekly budget ÷ running days reaches
# that ceiling, every day pins to it and the week has no long run left — five identical days, one of
# them merely labelled. MEASURED on my 2026-08-03 week: cap 11.4 (= 1.10 × my 10.38 km Sunday,
# itself a 62-min THRESHOLD effort — the ladder's baseline is "longest run", which does not ask what
# kind of run it was), budget 56.6 km over 5 days = 11.32 ⇒ long 11.4 vs easy 11.3, ratio 1.01. Four
# such weeks in one block. The long run's physiology is DURATION-dependent — glycogen depletion and
# fat oxidation, capillary + mitochondrial density, connective-tissue durability under accumulated
# fatigue — a stimulus repetition cannot supply, so five 80-min runs are not one 80-min long run plus
# four easy days; they are five easy days. ONE principle — the long run is the week's longest run —
# carried by TWO levers, chosen by whether §PRO9 has the long run pinned:
#   · Long run FREE (no cap, or the cap is not binding): RAISE the long share to the least that
#     clears the target, bounded by `long_cap` (the Daniels/Hansons share ceiling). Costs nothing —
#     no extra running day, weekly total untouched — so it is the preferred lever and runs in BOTH
#     regimes. This is what a flat week actually needs: a bigger long run, not smaller easy days.
#   · Long run PINNED by §PRO9 (my real weeks): the long run cannot rise, so LONG_RUN_EASY_FRAC
#     bounds each easy day at a fraction of the long run laid and the freed volume spreads onto MORE
#     easy days — the durability principle §PRO9 already uses in the same block. Weekly total still
#     untouched, but the week gains a running day. Lives under `long_km_cap` ⇒ assertive-only.
#   · LONG_RUN_MIN_RATIO (honesty) is the backstop for a week neither lever can fix — `long_cap`
#     forbids the share the raise needs AND there is no day left to spread onto. Reachable at ≤2 short
#     easy days: the raise needs R/(n_short+R) = 0.37 at n_short=2, above every long_cap we set, so a
#     3-run week is capped at ratio 1.077 by construction (seen: re-base wk1, 12.9 km over 3 runs).
#     Then the plan stops calling it a long run, as _mark_load_integrity already does for a sub-4 stub.
# ⚠ NOT caution-byte-identical — the raise lever is deliberately regime-independent, because a flat
# week is not a load question and the §PRO8 template does not apply. MEASURED on my DB: caution block
# 273.7 → 273.0 km (−0.26%), 66 sessions both, 5 runs/week both, no week gains a day; the whole delta
# is long runs rising into their share and easy days giving it back. The RE-BASE is load-byte-identical
# (every km/minute/TRIMP equal — its weeks already sit at REBASE_LONG_CAP), one label moved.
# The pair is deliberately ordered 1/0.85 = 1.176 > 1.15: BOTH levers aim at 1/LONG_RUN_EASY_FRAC and
# never at LONG_RUN_MIN_RATIO itself, so the honesty check fires only where the construction genuinely
# failed and never merely because the final round-to-0.1 km ate the last thousandth.
# Magnitude 🟡 REASONED, not literature: no source prescribes a long-vs-easy ratio (the textbooks
# assume the long run dominates and never state it). 0.85 is the LOOSEST fraction that still makes
# the long run unambiguously the week's longest run while forcing the fewest extra running days —
# tightening it toward the week's own natural shape (n_short × BASE_LONG_FRAC / (1 − BASE_LONG_FRAC)
# ⇒ 0.75 at 4 easy days) pushes the athlete's current weeks to SEVEN running days, which is the decoupled-clocks
# problem (CTL-driven weekly volume outrunning the +10% long-run ladder), not this one. Revisit from
# my own corpus once the ladder has caught up.
LONG_RUN_EASY_FRAC = 0.85   # max easy-day distance as a fraction of the long run laid that week
LONG_RUN_MIN_RATIO = 1.15   # below this multiple of the week's longest easy run it is not a long run

# §PRO24 — THE EASY DAYS ARE A LADDER, NOT N IDENTICAL RUNS. §PRO21 made the long run the week's
# longest and §PRO23 made the week grow with it, but the days underneath stayed uniform by
# construction: every short easy took (1 − long_w)/n_short, so a base week read
# 10.3 / 10.3 / 10.3 / 10.3 + a quality touch + the long run. That is not a plan a coach would
# recognise, and it is the residue of the athlete's original complaint — the long run stopped being
# "just another day", and then every other day still was.
# ⭐ THE NUMBER IS MINE, NOT THE LITERATURE'S — ENGINE_SCIENCE §0: "Davis gives us theory, Duarte's own
# data decides the numbers." No source states a within-week easy-day distribution, so this was FITTED
# to my corpus: 150 weeks with ≥4 run-days and ≥30 km, days summed per date (§SJ) and ranked. My
# median shapes are a clean descending ladder and remarkably stable across week sizes —
#   5 runs: 33.8 / 19.7 / 17.3 / 15.1 / 12.8 %      6 runs: 27.6 / 18.7 / 16.2 / 13.5 / 11.8 / 9.5 %
#   7 runs: 25.9 / 16.9 / 14.7 / 12.7 / 11.6 / 10.3 / 8.8 %
# Least squares over the easy ranks (dropping rank 1 = the long run and the shortest day = the
# quality/shakeout slot the engine sizes on its own) gives STEP = 0.110, mean-square error 0.00385
# against 0.00914 for the FLAT split the engine lays today — the athlete's own weeks fit a ladder 2.4× better
# than they fit uniformity. A pooled per-step RATIO (0.935) was rejected: the observed per-rank
# ratios flatten (0.89 → 0.94 → 0.98 → 0.98), so a geometric model misfits the head and the tail at
# once, while a LINEAR decrement reproduces all three week sizes.
# 🟢 MEASURED ON MY OWN DATA / DOCTRINE ORDER, and it moves no magnitude: the weekly total, the long
# run and every governor bound are untouched — this only redistributes the SHORT easy budget.
# ⚠ THE ORDER IS NOT CALENDAR ORDER, and the same 161 weeks say so. Each easy day over its week's
# mean easy day grades hard by SIZE RANK (1.426 / 1.225 / 1.044 / 0.925 / 0.818 / 0.704, R² 0.545)
# and NOT AT ALL by weekday (1.038 / 1.112 / 0.949 / 1.034 / 1.005 / 0.965, R² 0.054). So the rungs
# are the athlete's and the order is doctrine: longest easy furthest from any long run, short rungs flanking
# one — which is also the order §JR already sheds in ("nearest the long run first — the freed day
# doubles as pre-long freshness"), and the one calendar bucket the athlete's data does separate (0.929 ± 0.031
# the day after a long run vs 1.086 ± 0.037 two days out). Laying them in calendar order instead put
# the head rung on the day the §H1 peak brake pins and cost a live week 6.3 km — see PROJECT_LOG §60.
EASY_LADDER_STEP = 0.11     # each successive easy day is this much of the longest easy shorter
EASY_LADDER_FLOOR = 0.15    # ...but never below this fraction of it (the fitted model's own floor)


def _ladder_rungs(days, long_idx, slots):
    """§PRO24 — `slots` (indices into `days`) in rung order: furthest from any long run first, ties to
    the earlier day. Last week's long run sits on the same slot one week back, and the distance is
    absolute on both sides (see _distribute_week). The last element is the bottom rung."""
    prev_long = days[long_idx] - 7
    return sorted(slots, key=lambda s: (-min(abs(days[s] - prev_long), abs(days[long_idx] - days[s])), days[s]))


def _ladder_shares(n):
    """§PRO24 — the shares of the short-easy pool for `n` rungs, head rung first. They sum to 1, so
    the ladder moves km between days and never into or out of the week."""
    lad = [max(EASY_LADDER_FLOOR, 1.0 - EASY_LADDER_STEP * k) for k in range(n)]
    tot = sum(lad) or 1.0
    return [x / tot for x in lad]

# §3.1 — biomechanical load axis (Davis, ENGINE_SCIENCE.md §3.1 + §6.1). eq_km = a DAMAGE-EQUIVALENT
# distance: km × f(pace), f rising steeply with speed because tissue damage ≈ loading cycles(steps) ×
# load-per-step(↑ with speed) — fast running does far more damage per km than easy, a biomechanical axis
# TRIMP/ACWR structurally CANNOT see. f is CALIBRATED TO MY DATA (2026-07-02, full 4.7yr/1078-run corpus
# replay): the original Davis-literature grid (1.8/3.5/5.0) kept the one true biomechanical catch (the
# 2022-03 calf/hip escalation week, eq-ratio 1.44 — invisible to volume brakes at km-ratio 1.16) but
# falsely braked 7 quality weeks the athlete demonstrably absorbed (CTL-138 era); this softer grid keeps the catch
# (ratio 1.40 > 1.30) and cuts the false brakes to 3. Harsher grids were strictly worse. The governor stays
# contained: SOFT (a ceiling with margin), ASSERTIVE-ONLY, caution byte-identical, and it only ever REDUCES
# load — and because injury is PROBABILISTIC not deterministic (§6.1) it RESHAPES the week (drops the fast
# slice to easy, reusing the §H2 mechanism) rather than hard-gating. Re-calibrate when the corpus grows a
# real fast-session/injury history. A biomechanical jump-cap that flanks the ACWR gate.
EQ_KM_FACTOR = {"easy": 1.0, "long": 1.0, "marathon": 1.4, "threshold": 2.5, "interval": 3.5}
EQ_KM_FACTOR["half"] = (EQ_KM_FACTOR["marathon"] + _HALF_INTERP
                        * (EQ_KM_FACTOR["threshold"] - EQ_KM_FACTOR["marathon"]))
BIO_EQ_STEP = 1.30          # max weekly eq_km jump vs the trailing-window max (the soft biomechanical ceiling)
BIO_EQ_WINDOW = 4           # trailing weeks whose MAX eq_km sets the biomechanical (chronic) baseline
# §PRO17 — the SAME biomechanical step, applied at SESSION grain: no prescribed session's eq_km may
# exceed this × the largest single session of the trailing BIO_EQ_WINDOW weeks. Deliberately NOT a new
# number — one biomechanical step, read at two grains (week and session), so nobody has to reason about
# why they differ. §PRO9 keeps the LONG RUN at its own tighter 1.10 on raw km, because that is the case
# the Aarhus cohort literally measured (longest-run jumps predicted injury; weekly-mileage jumps did not).
# ⛔ CALIBRATED ON DEMONSTRATED BEHAVIOUR, NOT ON INJURY — my corpus contains no injuries to fit against
# (4 gaps ≥14d in 4.7 years, longest 21d). Over 1205 logged sessions, each measured against the largest
# of the trailing 30 days in eq_km with PERIOD-CORRECT zones (`_zones_asof`): p90 0.907 · p95 1.010 ·
# p97.5 1.118 · p99 1.377. This refuses 1.49% of them. It says "the athlete has done this without incident",
# never "this is safe". See PROJECT_LOG §50 and ENGINE_SCIENCE.
SESSION_EQ_STEP = BIO_EQ_STEP
# §PRO17 — the §H1 rescue's own threshold, decoupled from the governor it used to double as. §H1 was
# written for a low-CTL pathology its docstring measures at ~1.5–1.6 (a quality session's fixed TRIMP
# floor becoming a huge day among small ones); ACWR_HARD=1.30 was never that number, and using it made a
# dormant rescue into the primary volume governor (§49: it bound 11 of 21 searches while the rescue itself
# fired 0 times in 19 weeks). ⚠ JUDGMENT, not a fit: the low end of the measured pathology range.
H1_RESCUE_ACWR = 1.50
BASE_DOWN_FRAC = 0.75      # down-week volume vs the carried build trajectory
BASE_LONG_FRAC = 0.25      # long-run target as a fraction of weekly km (capped at LONG_RUN_MAX_FRAC).
                           # §PRO18 (2026-07-29) — Daniels/Hansons band. Was 0.42, itself raised from
                           # 0.32 on 2026-06-20 toward my own long-run share; see LONG_RUN_MAX_FRAC
                           # for why published doctrine now outranks that fit.

# Quality / polarized model (§6f Step C) — the structured-workout machinery + the polarized "knob".
# The knob is a HARD FRACTION of a week's TRIMP delivered as quality (threshold/interval) work; the
# rest is easy/long. Because the ACWR governor caps TOTAL weekly TRIMP, raising intensity just
# concentrates the same governed load into fewer minutes — it never breaches the ceiling. Quality is
# strictly OPT-IN per shape week (a `quality` list); weeks without it stay pure easy, so the re-base
# is byte-identical (§6f Step A regression). Polarized = easy-dominant: hard work is a small,
# concentrated slice, never a target to fill (echoes §6f's "ACWR is a ceiling, not a target").
QUALITY_WU_MIN = 10        # easy warm-up minutes bracketing each quality session
QUALITY_CD_MIN = 10        # easy cool-down minutes
POLARIZED_EASY_MIN = 0.80  # invariant: easy share of weekly TRIMP must stay ≥ this (the "80")
PHASE_HARD_CAP = {         # invariant ceiling on the hard (threshold+interval) share, per phase
    "rebase": 0.0, "base": 0.15, "build": 0.25, "peak": 0.25, "taper": 0.20}
HARD_ZONES = ("threshold", "interval")  # zones that count toward the "hard" (polarized) share

# §T2 — the four-component fitness model (Tier-2). Marathon fitness decomposes into VO₂max ×
# running economy × SSmax/LT2 (the Mayo three-factor model) + physiological RESILIENCE — how little
# the first three decay over 42 km (Jones 2024; the framing follows John Davis). Every quality
# session is TAGGED by the component it chiefly builds (metadata, both regimes — surfaced, never
# steering on its own), and the ASSERTIVE regime re-periodizes the quality mix around the components:
# VO₂max is developed EARLY and then merely maintained (red-cell persistence makes it cheap to hold),
# marathon-pace work GROWS through the build (SSmax + near-MP economy), and the Peak pivots to
# resilience — the MP segment of the long run extends week-over-week at CONSTANT speed ("longer, not
# faster"). Caution keeps the legacy shapes byte-identical: the component periodization is earned the
# same way every other assertive lever is.
COMPONENT_BY_KIND = {      # primary component per session kind (quality + the plain long run)
    "interval": "vo2max", "tempo": "ssmax", "race_pace": "ssmax",
    "long_mp": "resilience", "long_hm": "resilience", "long": "economy"}
DAVIS_BASE_VO2_FRAC = 0.05   # Base (assertive): the quality slot becomes a SHORT VO₂ touch. Halved
                             # from the tempo slot's .10 (calibrated 2026-07-04 on my live corpus):
                             # during the steep post-restart volume rebuild the ramp-back week's plain
                             # km already sits ~98% of the eq_km step, so a .10 touch self-tripped the
                             # §3.1 brake; at .05 the touch fits the biomech budget (zero fires) and
                             # the projection is unchanged — the dose was never the fitness lever.
DAVIS_BASE_VO2_REP_MIN = 2   # ≥2-min reps develop VO₂max; short reps keep the on-ramp touch gentle
DAVIS_INT_FRAC = 0.12        # Build+Peak mid-week interval session — FULL size, matching the legacy
                             # dev dose. "Maintain late" was tried at .06 and REVISED by evidence
                             # (2026-07-04, live replay): under the peak-day-capped governor the
                             # mid-week session FLATTENS the week, so shrinking it made every week
                             # peakier and cost ~8% of total safe load (race CTL 42→36) with no
                             # offsetting benefit. The session's ROLE still shifts dev→maintenance
                             # (it never grows); only its size stays. Excess VO₂ stimulus is benign.
# §ROT — A THRESHOLD RUN ON THE FRESHEST MID-WEEK DAY, EVERY OTHER QUALITY WEEK, Build and Peak. The
# athlete's call (SH-46), after a Thursday easy day run as 6.4 km at threshold on 2026-10-15: Build and
# Peak laid one mid-week session (VO₂) beside the MP long run, and the threshold zone sat unused after
# Base. The VO₂ session keeps its day and its size in every quality week; on alternate weeks the week's
# freshest easy day becomes a THIRD quality session, a continuous threshold run. (The 15 Oct ruling was
# first built as a swap of the VO₂ session; the athlete corrected it before it shipped, 2026-10-16:
# "every other Thursday a speed session … leaving Tuesdays as they were".)
# WHICH WEEKS. A segment's Build (or Bridge) and the Peak after it are one run of quality weeks, counted
# BACK from the last one before the taper: r = 0 is the last. Odd r carries the threshold run, so the
# last week before the taper, which holds the block's longest long run, keeps two hard days. Down weeks
# carry no quality and take no position. Phase week counts are anchored on `block_start` and the race
# dates, so the same inputs lay the same weeks on every regeneration day.
# ⚠ A PULL REORDERS THE QUALITY WEEKS. `_swap_week_fields` (§PRO11's pull, §PULL's replay) exchanges two
# weeks' fields, `quality` included, so a down week pulled from week 4 to week 2 would carry week 2's
# threshold run to week 4. Each VO₂ spec carries its position (`rot`), and `_reseat_specific` hands the
# positions back out in date order after every pull: the same swap, the same re-seat, whichever day the
# plan is regenerated on.
# WHICH DAY. The strides' day: the short easy run furthest from every heavy session (this week's quality
# days and long run, last week's long run), ties to the later day. That is Thursday on the athlete's
# Tue/Wed/Thu/Sat/Sun week and on the stock 4- and 5-run layouts, and Friday on the stock 6-run one. It
# must sit ≥ 2 days from each heavy day and leave the week another short easy run, or the week has no
# threshold run. The run takes the strides' place: they rode that day, and the run is the week's third
# fast touch.
# HOW. CARVED OUT OF THAT DAY'S EASY RUN, AT THE SAME TRIMP: 10 min easy, the threshold block, then easy
# to the end of the load the day already held. The day's TRIMP, and so every CTL/ATL/ACWR the governors
# project, is unchanged by construction, and the rest of the week is laid exactly as without it. The
# search that sizes the week sees the carved day (§PRO17: search the week that will be laid), so the one
# axis the run can move is the §3.1 week eq_km, where its threshold km count 2.5×.
# HOW BIG: WHAT THE POLARIZED FLOOR LEAVES. §H2 strips a week's quality when its hard share (threshold +
# interval work TRIMP) passes 1 − POLARIZED_EASY_MIN = 0.20, and the VO₂ session takes DAVIS_INT_FRAC =
# 0.12, so DAVIS_THU_FRAC = 0.08 of the week's TRIMP. That slice is then clipped to:
#   · the room the VO₂ session's ROUNDED reps actually leave (11 × 3 min is 0.1236 of the 19 Oct 2026
#     week, not 0.12);
#   · the easy run's own TRIMP, less the warm-up and a QUALITY_CD_MIN cool-down;
#   · DAVIS_THU_T_SHARE of the week's km (Daniels: one session's T-pace running ≤ 10 % of the week's).
# Under DAVIS_THU_MIN_MIN the day stays easy. Live (copy of 15 Oct, regenerated 16 Oct): 22 Oct and 5 Nov
# hold 24 and 27 min at 5:08, each inside a run of about 10 km.
# ⚠ The athlete first asked for 10 min easy and "the rest at 5:08" to 10 km, ≈ 43 min. On the 19 Oct
# week that is a hard share of 25.6 %, and measured on that week §H2 then stripped ALL its quality: the
# VO₂ session, the threshold run and the MP finish. Offered the floor's ~24 min, a smaller VO₂ session or
# a lower floor, the athlete chose the floor (2026-10-16).
# ⚠ The run sits at the floor, so a later cut to the week's easy load can tip the share over it (a
# check-in that eases the weekend). §H2 and the §3.1 week check then UN-CARVE FIRST (`_uncarve`): the
# threshold run goes back to the easy run it was cut from, at the same TRIMP, with nothing to re-govern.
# Only a week still over the floor loses the rest of its quality.
# ⚠ The PER-SESSION step does not measure the run (`_bout_eq_km`, §AARHUS): a session sized as a share of
# the week, governed by a step built for the long run, locks the block. The week ceiling still prices
# every threshold km.
# ⚠ THE LONG RUN'S SHARE IS HELD ON THE WEEK AS LAID BEFORE THE CARVE. At the same TRIMP the threshold
# run covers fewer km (Δkm = −work_min × (1.545 × easy speed − threshold speed), −1.2 km for 24 min at
# this athlete's paces), so the week's km falls and the long run is a slightly larger share of it: 25 Oct
# 2026 is 28.6 of 74.1 km = 38.6 % against LONG_RUN_MAX_FRAC_BY_PHASE["build"] 0.38, where the pre-carve
# week of 75.3 km reads 38.0 %. Bounding the long run on the post-carve km would cut it 0.45 km and hand
# the load to other days — the option the athlete chose was "the other days don't change". The share is a
# doctrine bound on how the week's VOLUME is split (no limits axis publishes it), the load is unchanged,
# and the drift is at most the run's km saving (≈ 1 point of share at a 40-min block). Held deliberately;
# det/specific-rotation checks the long run against the share of the pre-carve week.
DAVIS_THU_FRAC = round((1.0 - POLARIZED_EASY_MIN) - DAVIS_INT_FRAC, 3)   # 0.08 — the floor's slice
DAVIS_THU_T_SHARE = 0.10        # Daniels: T-pace running in one session ≤ 10 % of the week's km
DAVIS_THU_MIN_MIN = 15          # a shorter block is a token stimulus, not worth a third hard day


def _specific_mid(r, peak=False):
    """§ROT — the mid-week VO₂ spec of an assertive Build/Peak quality week whose position, counted back
    from the last quality week before the taper, is `r` (0 = the last). The spec keeps `r` as `rot` for
    `_reseat_specific`; the session it lays does not carry it."""
    return {"kind": "interval", "zone": "interval", "frac": DAVIS_INT_FRAC, "structure": "intervals",
            "rep_min": 3, "rec_min": 2, "label": "VO₂ intervals — maintenance" if peak else "VO₂ intervals",
            "component": "vo2max", "rot": r}


def _thu_spec(r):
    """§ROT — the threshold run of an odd-position week. `carve`: `_distribute_week` lays it LAST, out of
    the week's freshest easy run at that run's TRIMP (`_carve_threshold`), instead of out of the budget."""
    return {"kind": "tempo", "zone": "threshold", "frac": DAVIS_THU_FRAC, "structure": "continuous",
            "carve": True, "label": "threshold run", "component": "ssmax", "rot": r}


def _cruise_spec(r=None):
    """§RF — cruise intervals on a shorter-race week without the continuous threshold run."""
    spec = {"kind": "tempo", "zone": "threshold", "frac": DAVIS_THU_FRAC, "structure": "cruise",
            "carve": True, "label": "cruise intervals", "component": "ssmax"}
    if r is not None:
        spec["rot"] = r
    return spec


def _is_carved(sess):
    """§ROT/§RF — an assertive carve has a rotation position; a caution cruise has its exact rep/jog shape."""
    if sess.get("rot") is not None:
        return True
    reps = sess.get("reps") or []
    work = [r for r in reps if r.get("effort") == "work" and r.get("zone") == "threshold"]
    recovery = [r for r in reps if r.get("effort") == "recovery"]
    return (sess.get("kind") == "tempo" and len(work) >= 2
            and all(r.get("minutes") == CRUISE_REP_MIN for r in work)
            and len(recovery) == len(work) - 1
            and all(r.get("minutes") == CRUISE_JOG_MIN and r.get("zone") == "easy" for r in recovery))


def _specific_intent(phase, thr, race_type=None, cruise=None):
    """§ROT/§RF — an assertive Build/Peak intent; None/marathon keeps the legacy sentence."""
    t = str(race_type or "").lower()
    cruise = t in ("10k", "5k") and not thr if cruise is None else cruise
    tail = "VO₂ maintenance" + (" + a threshold run" if thr else " + cruise intervals" if cruise else "")
    if t == "half":
        return (f"Peak — half-marathon-specific: long-fast resilience + {tail}" if phase == "peak"
                else f"Supportive — growing HM work + {tail}")
    if t in ("10k", "5k"):
        return (f"Peak — {_LRDIST_NAME[t]}-specific: {tail}" if phase == "peak"
                else f"Build — {_LRDIST_NAME[t]}-specific: {tail}")
    return (f"Peak — marathon-specific: long-fast resilience + {tail}" if phase == "peak"
            else f"Supportive — growing MP work + {tail}")


def _race_finish_week(wk):
    """§RF — resolve the attached finish from the same week stamp §LRDIST reads. Called at the lay's
    entry and after re-seating; a shorter-race quality week is still recognizable after its old finish
    spec has gone, and repeated calls neither duplicate a cruise nor restore a removed finish."""
    t = str(wk.get("race_type") or "").lower()
    if t not in ("half", "10k", "5k"):
        return wk
    quality = wk.get("quality") or []
    mid = next((q for q in quality if q.get("kind") == "interval"), None)
    finish = next((q for q in quality if q.get("attach") == "long"
                   and q.get("kind") in ("long_mp", "long_hm")), None)
    assertive = mid is not None and mid.get("rot") is not None
    if assertive:
        thr = any(q.get("carve") and q.get("structure") == "continuous" for q in quality)
        wk["intent"] = _specific_intent(wk.get("phase"), thr, t)
    if t == "half":
        if finish is not None and finish.get("kind") == "long_mp":
            label = finish.get("label", "long run")
            if "half-marathon-pace" not in label:
                label = label.replace("marathon-pace", "half-marathon-pace")
            wk["quality"] = [dict(q, kind="long_hm", zone="half", label=label.replace("MP", "HM"))
                             if q is finish else q for q in quality]
        if not assertive and wk.get("intent"):
            intent = wk["intent"]
            if "half-marathon-specific" not in intent:
                intent = intent.replace("marathon-specific", "half-marathon-specific")
            intent = intent.replace("growing MP work", "growing HM work")
            if "half-marathon-pace long run" not in intent:
                intent = intent.replace("marathon-pace long run", "half-marathon-pace long run")
            wk["intent"] = intent
        return wk
    if (mid is None and finish is None) or (finish is None and wk.get("phase") not in ("build", "peak")):
        return wk

    rot = mid.get("rot") if mid is not None else None
    wk["quality"] = [q for q in quality if q is not finish and q.get("structure") != "cruise"]
    if not assertive or rot % 2 == 0:
        wk["quality"].insert(1 if wk["quality"] else 0, _cruise_spec(rot))
    if not assertive:
        intent = wk.get("intent") or ""
        intent = intent.replace("marathon-pace long run", "cruise intervals")
        intent = intent.replace("race-pace long run + sharpening", "cruise intervals + sharpening")
        wk["intent"] = intent
    return wk


def _reseat_specific(shape, start=0):
    """§ROT — after a pull has swapped two weeks' fields, hand the rotation positions back out in DATE
    order from `start` on: the k-th quality week takes the k-th largest `rot`, so the run still ends on
    a week without the threshold run and alternates. A week whose position changes gets fresh specs and
    intent (new objects: the shape's lists can be shared with the caller's). No `rot` in the shape
    (caution, Base, Taper) or no swap ⇒ nothing moves."""
    idx = [i for i in range(start, len(shape))
           if (shape[i].get("quality") or [{}])[0].get("rot") is not None]
    for i, r in zip(idx, sorted((shape[i]["quality"][0]["rot"] for i in idx), reverse=True)):
        w = shape[i]
        if w["quality"][0]["rot"] != r:
            rest = [q for q in w["quality"][1:] if not q.get("carve")]
            w["quality"] = ([_specific_mid(r, peak=w.get("phase") == "peak")]
                            + ([_thu_spec(r)] if r % 2 else []) + rest)
            w["intent"] = _specific_intent(w.get("phase"), r % 2 == 1, w.get("race_type"))
            _race_finish_week(w)             # §RF — the moved week keeps its own finish and cruise


DAVIS_BUILD_MP_START, DAVIS_BUILD_MP_END = 0.07, 0.10   # MP finish grows across Build's non-down weeks
DAVIS_PEAK_MP_START, DAVIS_PEAK_MP_END = 0.10, 0.13     # …and keeps extending through Peak (resilience).
                             # Work tops at .12+.13=.25 — fine: the polarized easy floor is MP-EXEMPT
                             # by design (hard = thr+int only, .12 ≤ PHASE_HARD_CAP), and the MP slice
                             # is bounded by the load cap, not the polarization floor.


def _mp_prog(i, n, lo, hi):
    """MP-finish frac for progression step i of n (constant-speed duration extension, §T2)."""
    return round(lo + (hi - lo) * (i / (n - 1)), 3) if n > 1 else round(hi, 3)


def _phase_builds(weeks):
    """§T2 — the distinct fitness components a generated phase's sessions build, in first-seen
    order (derived from the session tags, so the surface can never drift from the prescription).
    Empty for untagged phases (the re-base)."""
    comps = []
    for w in weeks:
        for s in (w.get("sessions") or []):
            c = s.get("component")
            if c and c not in comps:
                comps.append(c)
    return comps

# Base on-ramp quality (§6f Step C): a single short *light tempo* per build week, introduced after
# the first couple of weeks (neuromuscular on-ramp, after strides) and never on a down week. Kept
# deliberately light — a small hard fraction at threshold ("cruise") — the conservative masters /
# post-illness posture. Build's heavier interval/MP menu is Step D.
BASE_TEMPO_FRAC = 0.10     # hard fraction of weekly TRIMP for the Base light tempo (well under cap)
BASE_TEMPO_ZONE = "threshold"
BASE_TEMPO_FROM_WEEK = 3   # no tempo in the first 2 Base weeks (ease into quality after strides)

# §MIX — THE GENERAL PHASE STOPS PRESCRIBING THE SAME WEEK TWICE.
# Davis's Breeze general phase (weeks 1–10, this athlete's tier) runs 1.8 non-long quality sessions a
# week drawn from three structures — VO₂ intervals ×12, sustained threshold ×5, Kenyan progression ×5.
# This engine ran ONE structure, every week, on the same weekday: a short VO₂ touch. The `threshold`
# zone was defined, priced (TRIMP_PER_MIN 2.55, EQ_KM_FACTOR 2.5) and given a pace, and never once
# prescribed in a 19-week block — the cruise-tempo spec below it sits on the non-davis branch, so the
# assertive path dropped it the day the VO₂ touch replaced it. Measured on plan 160: 250 min at
# interval, 294 at marathon, 0 at threshold.
#
# THE ROTATION IS DETERMINISTIC — MY EXPLICIT CALL: a fixed cycle over the quality-week ordinal, so
# the same inputs still regenerate the same plan and every golden stays diffable. A seeded shuffle
# would break monotony harder and make plan-to-plan diffs noise.
# THRESHOLD REPLACES AN INTERVAL, never a third hard session — also my call — so the week's hard
# COUNT is fixed at two and only the mix moves. The 4-week cycle runs 6 VO₂ : 2 threshold = 75/25,
# against Breeze's own 12:5 ≈ 70/30 once its progression runs (not yet built) are set aside.
# BOTH SLOTS COUNT AS HARD, my call too, so a week is 0.10–0.11 of weekly TRIMP in HARD_ZONES against
# PHASE_HARD_CAP["base"] = 0.15.
#
# ⚠ Why the threshold slice is BIGGER than the interval one it replaces. Per unit of training stress
# threshold is cheaper on the damage axis than interval work — 0.176 vs 0.223 eq-km per TRIMP at this
# athlete's zone paces, from EQ_KM_FACTOR and TRIMP_PER_MIN. 0.05 × 0.223/0.176 = 0.063, so 0.06 is
# the slice at which swapping an interval for a threshold session is EQ-NEUTRAL by construction: the
# §3.1 biomechanical ceilings see the same week either way and "replaces" is true on the damage axis,
# not merely in the session count.
# ⚠ And why the interval slice does NOT move: DAVIS_BASE_VO2_FRAC was HALVED to 0.05 (2026-07-04)
# because a single .10 touch self-tripped the §3.1 brake during a steep volume rebuild. Two 0.05
# sessions are gentler per BOUT than one 0.10 (the session ceiling is per-bout) but cost the WEEK
# ceiling the same, so the week-eq headroom is the thing to watch, and it is measured per release.
# §PROG — the Kenyan-style progression run. Zones and shares follow Davis's own description of a
# 12 km run: about a third easing up from slower-than-easy, half cruising at 80–88% 5k, the closing
# sixth at 92–95% 5k. This engine's marathon zone reads 85.2% of 5k SPEED and its threshold zone
# 92.5%, so the two bands map onto priced zones exactly — no new zone, no new price.
PROG_ZONES = ("easy", "marathon", "threshold")
PROG_SHARES = (0.34, 0.50, 0.16)   # of the session's WORK minutes, in order
# Sized against Davis Table 7.12 ("guidelines for biggest general phase workouts based on peak
# mileage"): at 65–80 km/wk — this engine's Breeze tier — the Kenyan progression run is 11–13 km.
# Table 7.14 files it as Group A, every 7–14 days at lower mileage, which is why the rotation can
# afford one every other quality week without crowding the metabolically unsustainable work.
PROG_FRAC = 0.18           # → ~10 km of running at the top of a general phase that peaks near
#                            60 km/wk — proportionate to Davis's 11–13 km at a 65–80 km/wk peak —
#                            and it scales with weekly
#                            volume, which is the Table 7.13 progression rule ("add 1–2 km to total
#                            distance") arriving for free rather than as a second constant.
#                            ⚠ Held at .18, not .20, so a progression week's TOTAL structured slice
#                            stays at .24 — inside the 0.25 sanity bound det/components already
#                            enforces. Sizing the session to fit the existing bound is the right way
#                            round; raising a bound to fit a new session is how bounds stop meaning
#                            anything. Only ~20% of this run is HARD (the closing threshold third),
#                            so a progression week asks just .096 of weekly TRIMP in HARD_ZONES.
BASE_THR_FRAC = 0.06       # §MIX — the eq-neutral swap for one DAVIS_BASE_VO2_FRAC interval slot
BASE_VO2_LONG_REP_MIN = 3  # §MIX — Breeze's general phase runs 1.5/2/3/5-min reps; alternate 2 and 3
BASE_QUALITY_CYCLE = (     # §MIX — (slot A, slot B) per quality-week ordinal; deterministic, 4-week
    ("vo2_short", "vo2_long"),
    ("progression", "threshold"),
    ("vo2_long", "vo2_short"),
    ("threshold", "progression"),
)                          # §PROG — 4 VO₂ : 2 threshold : 2 progression = 50/25/25, against
#                            Breeze's own general-phase 12 : 5 : 5 ≈ 55/23/23. The pairing in the
#                            second row is Breeze's week 2 exactly: a progression run and a strong
#                            run at 85% 5k in the same week.


def _base_quality_spec(name):
    """§MIX — one structure from the general-phase pool. Named rather than inlined so the rotation
    reads as a sequence of decisions and `det/quality-mix` can assert the pool by name."""
    if name == "threshold":
        return {"kind": "tempo", "zone": BASE_TEMPO_ZONE, "frac": BASE_THR_FRAC,
                "structure": "continuous", "label": "cruise tempo", "component": "ssmax"}
    if name == "progression":
        # §PROG — high-end aerobic, not a hard session: only its closing threshold third counts
        # toward HARD_ZONES, which is why it can sit beside a VO₂ or a tempo week without the
        # week's hard share moving much. Component is `ssmax` — Davis puts it in the same
        # high-end-aerobic family as strong runs and cruise intervals.
        return {"kind": "progression", "zone": PROG_ZONES[1], "frac": PROG_FRAC,
                "structure": "progression", "label": "progression run", "component": "ssmax"}
    rep_min = BASE_VO2_LONG_REP_MIN if name == "vo2_long" else DAVIS_BASE_VO2_REP_MIN
    return {"kind": "interval", "zone": "interval", "frac": DAVIS_BASE_VO2_FRAC,
            "structure": "intervals", "rep_min": rep_min, "rec_min": 2,
            "label": f"VO₂ reps ({rep_min}min)" if name == "vo2_long" else "short VO₂ touch",
            "component": "vo2max"}


def base_shape(n_weeks, start_km, runs=BASE_RUNS, davis=False):
    """Parametric Base-phase shape (§6f Step B/C): easy-aerobic volume growth launched from the
    re-base end volume, with a 3:1 down-week cadence. INTENT only — `generate_block` clips any week
    the ACWR ceiling won't allow, so this is the target trajectory, not the guaranteed one. The
    build trajectory advances only on build weeks (a down week absorbs, it doesn't regress the
    trend). Strides carry over from the re-base on-ramp; Step C layers a single quality session per
    build week (from BASE_TEMPO_FROM_WEEK) as the on-ramp — easy-dominant, polarized (~90/10).
    `davis` (§T2, assertive-only — caution byte-identical): the quality slot becomes a SHORT VO₂
    touch instead of the cruise tempo — develop VO₂max early while mileage rises (it's cheap to hold
    later), same hard frac, still under PHASE_HARD_CAP["base"]; the eq_km governor watches the km."""
    shape, km = [], float(start_km)
    q_ordinal = 0                              # §MIX — counts quality weeks, not calendar weeks
    for i in range(n_weeks):
        wk = i + 1
        down = (wk % BASE_DOWN_EVERY == 0)
        if down:
            this_km = max(1, round(km * BASE_DOWN_FRAC))
            km_level = max(1, round(km))           # §C — what the week asks if the deload is retired
        else:
            this_km = max(1, round(km))
            km_level = None
            km *= (1 + BASE_WEEKLY_RAMP)
        quality = []
        if not down and wk >= BASE_TEMPO_FROM_WEEK:
            if davis:
                # §MIX — TWO sessions, drawn from the pool by a deterministic cycle. The ordinal
                # counts QUALITY weeks, not calendar weeks, so a down week does not advance the
                # rotation and the sequence a phase lays is the same however the down weeks fall.
                pair = BASE_QUALITY_CYCLE[q_ordinal % len(BASE_QUALITY_CYCLE)]
                quality = [_base_quality_spec(n) for n in pair]
                q_ordinal += 1
            else:
                quality = [{"kind": "tempo", "zone": BASE_TEMPO_ZONE, "frac": BASE_TEMPO_FRAC,
                            "structure": "continuous", "label": "light cruise tempo",
                            "component": "ssmax"}]
        shape.append({"wk": wk, "km": this_km, "runs": runs,
                      "long": round(this_km * BASE_LONG_FRAC), "strides": 0 if down else 2,
                      "quality": quality, **({"km_level": km_level} if down else {}),
                      "phase": "base", "role": "down" if down else "build",   # §P1
                      "intent": "Down week — absorb the block" if down
                      else ("General — aerobic volume + early VO₂ (build it now, hold it cheap)"
                            if davis else "Easy aerobic base — build durable volume")})
    return shape


# Build phase (§6f Step D) — SPECIFIC work. Volume held / lightly growing; two quality sessions a
# week (VO₂ intervals + a marathon-pace long-run finish), 3:1 down weeks. Frequency holds at
# BASE_RUNS (frequency-advance is the banking-gated §6e step, still deferred). Quality fracs sum to
# < (1 − POLARIZED_EASY_MIN) so the week stays easy-dominant by construction; the threshold/interval
# slice alone stays under PHASE_HARD_CAP["build"].
BUILD_WEEKLY_RAMP = 0.045  # §PRO10 (2026-07-23, my call) — raised 0.02→0.045 (matches Base):
#                            "lightly growing" build intents + the 3:1 troughs nearly cancelled, so
#                            even the caution shape asked for a flat Build; specificity AND volume
#                            grow together for an athlete whose trailing history dwarfs the athlete's chronic
#                            load. Intent only — the governor still clips what the ceiling won't allow.
BUILD_DOWN_EVERY = 4
BUILD_DOWN_FRAC = 0.80   # §DELOAD (2026-08-31, 0.75 → 0.80). The CADENCE was never the problem; the
#                          DEPTH was — but not by as much as Davis's own tables suggest, and the
#                          reason is worth stating because it is a general trap.
#                          Davis's prose says "down weeks every three to four weeks featuring a 20-30%
#                          drop in mileage"; the PLANS cut far less — Breeze 65 −9/−8/−11%, Breeze 80
#                          −15/−15/−15%, Wind 90 −16/−17/−20%. Breeze is this athlete's tier (peak
#                          65-80 km/wk, goal 3:15-4:30), so 0.87 (a 13% cut) looked like the honest
#                          read of the source.
#                          ⛔ IT IS NOT, AND det/meso-rephase IS WHAT CAUGHT IT. A percentage drop in
#                          Davis's plans and a percentage drop HERE are not the same quantity. Those
#                          plans are mileage prescriptions; this engine governs each week by ACWR
#                          against a chronic load that is still climbing, so cutting 13% off the
#                          mileage barely moves the ratio. Measured on the det's own fixture, the down
#                          week's proj_acwr by frac: 0.75 → 1.139 · 0.78 → 1.166 · 0.80 → 1.184 ·
#                          0.82 → 1.202 · 0.84 → 1.217 · 0.87 → 1.238. NEAR_CEILING_ACWR is 1.20, so
#                          from 0.82 up the "down week" stops being a trough at all — at 0.87 it sits
#                          at 1.238, a HIGHER ratio than two of the building weeks around it, and the
#                          §PRO6 guarantee goes from 3 consecutive near-ceiling weeks to 6. A deload
#                          that does not deload is worse than no deload, because the net believes it
#                          happened.
#                          0.80 is the deepest cut that still produces a real trough (1.184 < 1.20),
#                          and it is the bottom of Davis's own stated 20-30% band. On the live block
#                          it moves the two forward down weeks from −24%/−22% to −19%/−17% — most of
#                          the softening that was asked for, with the safety net intact.
#                          ⚠ THE CADENCE IS UNTOUCHED AND DELIBERATELY SO. Breeze deloads at weeks 4,
#                          8 and 12 — three in eighteen, four apart — and this plan already lays three,
#                          four apart. §PRO6's forced deload is what makes that true (disable
#                          MESO_MAX_HARD and the spacing breaks to two), so it is the mechanism keeping
#                          us ON the book, not off it. The complaint that prompted this was "3 rest
#                          weeks in the build phase": three was right, and at −24% they behaved like
#                          rest weeks rather than the cutbacks Davis prescribes.
#                          ⛔ BASE_DOWN_FRAC is deliberately NOT moved: it shapes the base phase's
#                          pre-governor SKELETON, while every down week's governed target — scheduled
#                          or forced, in any phase — comes from BUILD_DOWN_FRAC (see generate_block).
#                          Moving both would change the same number twice.
BUILD_LONG_FRAC = 0.28       # §PRO18 — Daniels/Hansons band (was 0.45, raised from 0.34 2026-06-20).
                             # The long run is still the cornerstone; it is now a smaller SHARE of a
                             # much larger week, which is the whole point (see LONG_RUN_MAX_FRAC).
BUILD_INTERVAL_FRAC = 0.12   # VO₂ intervals (interval zone) — the hard slice
BUILD_MP_FRAC = 0.07         # marathon-pace long-run finish (marathon zone, attached to the long run)

# Peak / sharpen — trimmed volume, race specificity. The long run is at its largest the runway
# allows (bounded by PEAK_LONG_FRAC of the week + the ACWR ceiling — honest about a detrained
# masters runway, CTL-gated, not a textbook 32–35 km). The "~12–13 km" figure this note used to
# quote was measured off CTL ~24 (2026-06-20); at the CTL 51→58 of the current block it lands at
# ~17 km. The number tracks CTL — it is not a constant, and it is not a suppressed cap: the binding
# constraint is the weekly volume the ACWR governor allows, NOT LONG_RUN_MAX_FRAC (audited
# 2026-07-28, peak long ran 44–45% of the week against a 50% ceiling that never bound; §PRO18 has
# since replaced that ceiling with the 0.30 doctrine cap, which DOES bind).
PEAK_WEEKLY_RAMP = -0.04     # trim volume into race specificity
PEAK_LONG_FRAC = 0.30        # §PRO18 — top of the Daniels/Hansons band (was 0.48, raised from 0.35
                             # on 2026-06-20 to "push the long run to its CTL-safe ceiling" — under
                             # §PRO17 the ceiling that binds is biomechanical, not CTL).
PEAK_MP_FRAC = 0.10
PEAK_INTERVAL_FRAC = 0.06

# Taper — drop volume ~40–60% over the taper, keep sharpness with short race-pace touches; the race
# week is the lightest and carries no structured quality (just freshening).
TAPER_LONG_FRAC = 0.30
TAPER_SHARP_FRAC = 0.06      # short race-pace touch (threshold), neuromuscular sharpness only
TAPER_TOP, TAPER_BOTTOM = 0.75, 0.40   # week-1 vs race-week volume as a fraction of the peak end


def build_shape(n_weeks, start_km, runs=BASE_RUNS, davis=False, q_after=0):
    """Parametric Build-phase shape (§6f Step D): lightly-growing specific work off the Base end
    volume, with a 3:1 down-week cadence. Each build week carries two quality sessions — VO₂
    intervals (mid-week) and a marathon-pace finish on the long run — as a small polarized slice;
    down weeks drop quality to absorb. INTENT only — `generate_block` clips to the ACWR ceiling.
    `davis` (§T2, assertive-only — caution byte-identical): VO₂max was developed back in Base, so
    the interval slot shifts to a MAINTENANCE role — same full session size (shrinking it made the
    week peakier and cost total safe load; see DAVIS_INT_FRAC), it just never grows — while the MP
    finish GROWS across the phase's non-down weeks (SSmax + near-MP economy) — more minutes at the
    same pace, never a faster pace. §ROT: every other quality week, counted back from the last one
    before the taper, adds a threshold run carved out of the freshest easy day; `q_after` is the number
    of quality weeks the Peak after this phase lays (0 when the segment has none), so the count runs on
    across the hand-over (see DAVIS_THU_FRAC)."""
    shape, km = [], float(start_km)
    nd_total = sum(1 for i in range(n_weeks) if (i + 1) % BUILD_DOWN_EVERY != 0)
    nd_seen = 0
    for i in range(n_weeks):
        wk = i + 1
        down = (wk % BUILD_DOWN_EVERY == 0)
        if down:
            this_km = max(1, round(km * BUILD_DOWN_FRAC))
            km_level = max(1, round(km))           # §C — what the week asks if the deload is retired
        else:
            this_km = max(1, round(km))
            km_level = None
            km *= (1 + BUILD_WEEKLY_RAMP)
        thr = False
        if down:
            quality = []
        elif davis:
            mp = _mp_prog(nd_seen, nd_total, DAVIS_BUILD_MP_START, DAVIS_BUILD_MP_END)
            _r = (nd_total - 1 - nd_seen) + q_after                    # §ROT
            thr = _r % 2 == 1
            nd_seen += 1
            quality = [
                _specific_mid(_r), *([_thu_spec(_r)] if thr else []),
                {"kind": "long_mp", "zone": "marathon", "frac": mp,
                 "attach": "long", "label": "marathon-pace long run (progressive)",
                 "component": "resilience"}]
        else:
            quality = [
                {"kind": "interval", "zone": "interval", "frac": BUILD_INTERVAL_FRAC,
                 "structure": "intervals", "rep_min": 3, "rec_min": 2, "label": "VO₂ intervals",
                 "component": "vo2max"},
                {"kind": "long_mp", "zone": "marathon", "frac": BUILD_MP_FRAC,
                 "attach": "long", "label": "marathon-pace long run", "component": "resilience"}]
        shape.append({"wk": wk, "km": this_km, "runs": runs,
                      "long": round(this_km * BUILD_LONG_FRAC),
                      # §MIX — strides survive the specific phases. Breeze carries 4 × 20 sec
                      # through week 18; this engine hardcoded 0 here and in Peak, so the
                      # cheapest neuromuscular touch there is vanished exactly when the plan
                      # got specific. Down weeks keep 0, as Base already does.
                      # ⚠ NOT davis-gated, so caution moves too — deliberately, and on the
                      # precedent the strides SLOT rule already set ("a shape rule, not a load
                      # lever — deliberately NOT caution-byte-identical, weekly km untouched").
                      # Verified on the caution golden: `strides` is the ONLY key that changes,
                      # sessions and km byte-identical. A stride marker rides an easy run that
                      # was already prescribed; it adds no TRIMP and no kilometre.
                      "strides": 0 if down else 2, "quality": quality, **({"km_level": km_level} if down else {}),
                      "phase": "build", "role": "down" if down else "build",   # §P1
                      "intent": "Down week — absorb the block" if down
                      else (_specific_intent("build", thr) if davis
                            else "Build — specific: VO₂ intervals + marathon-pace long run")})
    return shape


def peak_shape(n_weeks, start_km, runs=BASE_RUNS, davis=False):
    """Parametric Peak-phase shape (§6f Step D): trim volume into race specificity. Volume eases each
    week; the long run carries a race-pace finish and there's a light interval touch for sharpness.
    The long run is bounded by LONG_RUN_MAX_FRAC + the ACWR ceiling — the runway, not a textbook
    peak-long-run number, decides its length. `davis` (§T2, assertive-only — caution byte-identical):
    the phase pivots to RESILIENCE — the long run's MP segment keeps extending at constant speed
    while the interval slot stays a maintenance touch. §ROT: every Peak week is a quality week, so its
    position back from the taper is n_weeks − 1 − i; the last Peak week has no threshold run and the
    weeks before it alternate (see DAVIS_THU_FRAC)."""
    shape, km = [], float(start_km)
    for i in range(n_weeks):
        wk = i + 1
        this_km = max(1, round(km))
        km *= (1 + PEAK_WEEKLY_RAMP)
        thr = False
        if davis:
            # §T2 marathon-specific: the long-fast run IS the workout — the MP segment keeps
            # extending at constant speed (resilience: economy decay resistance). The mid-week
            # interval session keeps its FULL size in a maintenance ROLE: shrinking it made the
            # week peakier and cost total safe load (see DAVIS_INT_FRAC), verified on my corpus.
            _r = n_weeks - 1 - i                                       # §ROT
            thr = _r % 2 == 1
            quality = [
                _specific_mid(_r, peak=True), *([_thu_spec(_r)] if thr else []),
                {"kind": "long_mp", "zone": "marathon",
                 "frac": _mp_prog(i, n_weeks, DAVIS_PEAK_MP_START, DAVIS_PEAK_MP_END),
                 "attach": "long", "label": "long-fast resilience run", "component": "resilience"}]
        else:
            quality = [
                {"kind": "interval", "zone": "interval", "frac": PEAK_INTERVAL_FRAC,
                 "structure": "intervals", "rep_min": 3, "rec_min": 2,
                 "label": "sharpening intervals", "component": "vo2max"},
                {"kind": "long_mp", "zone": "marathon", "frac": PEAK_MP_FRAC,
                 "attach": "long", "label": "race-pace long run", "component": "resilience"}]
        shape.append({"wk": wk, "km": this_km, "runs": runs,
                      "long": round(this_km * PEAK_LONG_FRAC),
                      # §MIX — as Build. Peak has NO down weeks (it flows into the taper,
                      # which is its recovery — the same reason §PRO6 exempts the phase), so
                      # there is no down case to guard here.
                      "strides": 2, "quality": quality,

                      # §P1 — the §PRO6 deload exemption used to sniff the "Peak" PREFIX of the
                      # sentence below (the peak rides into the taper; the taper IS its recovery).
                      # `phase` carries that now, so the sentence is free to be reworded.
                      "phase": "peak", "role": "build",
                      "intent": (_specific_intent("peak", thr) if davis
                                 else "Peak — race specificity: race-pace long run + sharpening")})
    return shape


def taper_shape(n_weeks, start_km, runs=BASE_RUNS, race_zone="threshold"):
    """Parametric Taper-phase shape (§6f Step D): volume falls from ~TAPER_TOP to ~TAPER_BOTTOM of
    the peak-end volume over the taper, while a short race-pace touch keeps the legs sharp. The race
    week (last) is the lightest and carries no structured quality — just easy freshening.
    §TT — `race_zone` is the pace of that touch, and it must BE race pace. It was hardcoded
    "threshold": right-ish for 10k/HM, WRONG for the marathon — a marathon taper was prescribing the
    block's only threshold-zone reps, a pace absent from all 17 prior weeks, two weeks before the
    race, under a label that said "race-pace". The marathon's race pace is the marathon zone — the
    pace every MP long run has rehearsed for 9 weeks — and at Davis's damage grid it is also the
    LIGHTER touch (f 1.4 vs 2.5/km), which is what a taper wants. Component stays "ssmax": per
    ENGINE_SCIENCE §1, SSmax ← MP / HM / sub-threshold work — true at either pace. Default preserves
    the old zone for every other race type and every legacy caller."""
    shape = []
    for i in range(n_weeks):
        wk = i + 1
        frac = (TAPER_TOP - (TAPER_TOP - TAPER_BOTTOM) * i / (n_weeks - 1)) if n_weeks > 1 else TAPER_BOTTOM
        this_km = max(1, round(start_km * frac))
        race_week = (wk == n_weeks)
        quality = [] if race_week else [
            # §TT3 (0.58.1) — the KIND is honest about the zone: a marathon's touch is laid as
            # `race_pace` (marathon zone, counts as structured, not as hard — MP is exempt from
            # HARD_ZONES by design), every shorter race keeps `tempo` at threshold. Under "tempo"
            # the effort monitor graded a marathon-pace session against the THRESHOLD band
            # (KIND_ZONE), and the plan called a session tempo that was not one.
            {"kind": "race_pace" if race_zone == "marathon" else "tempo", "zone": race_zone, "frac": TAPER_SHARP_FRAC,
             "structure": "intervals", "rep_min": 2, "rec_min": 2, "label": "short race-pace touch",
             "component": "ssmax"}]
        shape.append({"wk": wk, "km": this_km, "runs": runs,
                      "long": round(this_km * TAPER_LONG_FRAC), "strides": 0 if race_week else 2,
                      "quality": quality,
                      "phase": "taper", "role": "race" if race_week else "taper",   # §P1
                      "intent": "Race week — freshen up, stay loose" if race_week
                      else "Taper — drop volume, keep sharpness"})
    return shape


def recovery_shape(n_weeks, peak_km, race_type, runs=BASE_RUNS):
    """§CHAIN2 — the reverse-taper laid right after a chain race, before the next block's Base picks
    up: easy only, no structured quality, climbing back from a fraction of the PRE-TAPER peak (never
    the taper's own shrunk volume — a marathon's connective-tissue damage is invisible to ACWR, the
    same gap the §6q note above names, so nothing else in the ride would slow for it). A recovery week
    is a deliberate drop exactly like a taper week: `_is_taper` reads it too, so the assertive ride
    never lifts it back toward the ceiling (see `_is_taper`'s docstring for the full list of what else
    stands down for it). `peak_km` is the caller's job to supply as the PRE-taper number — see
    `generate_plan`'s `pre_taper_km` tracking.

    Fractions + run counts both climb from `_recovery_shape_for(race_type)`, keyed on the race just
    run (a marathon needs longer and gentler than a 10k): the LAST entry of the tuple is nearest a
    normal build week's run count, the first is furthest from it. `n_weeks` beyond the tuple's own
    length repeats its last (highest) fraction rather than inventing a further climb."""
    frac_tuple = _recovery_shape_for(race_type)
    n_frac = len(frac_tuple)
    shape = []
    for i in range(n_weeks):
        wk = i + 1
        frac = frac_tuple[min(i, n_frac - 1)]
        km = max(1, round(peak_km * frac))
        runs_i = max(3, runs - (n_frac - 1 - i))
        shape.append({"wk": wk, "km": km, "runs": runs_i,
                      "long": round(km * RECOVERY_LONG_FRAC), "strides": 0, "quality": [],
                      "phase": "recovery", "role": "recovery",
                      "intent": "Recovery — easy only, absorbing the race before the next block"})
    return shape


def _qblock(effort, zname, minutes, pace, detail):
    """One rep inside a structured session — carries its own zone/pace/min/km/TRIMP so the UI (Step
    F) and the polarized self-test read the distribution structurally. `effort=="work"` is the only
    non-easy effort (warmup/cooldown/recovery/easy_base are all easy), so the polarized invariant is
    just: work TRIMP ≤ cap, everything else is the easy share."""
    return {"effort": effort, "zone": zname, "minutes": minutes,
            "km": round(minutes * 60 / pace, 1) if pace else 0.0,
            "trimp": round(minutes * trimp_per_min(zname), 1),
            "pace_zone": f"{fmt_pace(pace)}/km {zname}", "detail": detail}


def _session_from_reps(date, kind, zone, zpace, reps, note):
    return {"date": date, "kind": kind, "zone": zone,
            "km": round(sum(r["km"] for r in reps), 1),
            "minutes": sum(r["minutes"] for r in reps),
            "trimp": round(sum(r["trimp"] for r in reps), 1), "reps": reps,
            "pace_zone": f"{fmt_pace(zpace)}/km {zone}", "note": note}


def _build_quality(spec, work_trimp, start_date, dow, zones, easy_pace_sec):
    """§6f Step C/D — expand one mid-week quality spec into a STRUCTURED session: easy warm-up +
    work reps at the target zone + easy cool-down. `structure="intervals"` emits multiple work reps
    (rep_min each) with easy recovery jogs between them; otherwise a single continuous work block
    (tempo/cruise). `work_trimp` is the hard slice allotted to this session's WORK; the easy wu/cd
    (and recovery jogs) are counted on top, so the session's total TRIMP = work + easy overhead."""
    from datetime import timedelta
    zone = spec["zone"]
    zpace = (zones or {}).get(zone) or easy_pace_sec
    per_min_zone = trimp_per_min(zone)
    work_min = max(1, round(work_trimp / per_min_zone))
    if spec.get("structure") == "progression":
        # §PROG — the Kenyan-style progression run, as Davis defines it. The run opens slower than
        # an easy run, climbs over the first three or four kilometres — Davis: "smoothly and
        # continuously … into moderate, steady, and strong paces" — holds 80–88% of 5k pace until two
        # kilometres to go, then lifts to "92% or even 95% 5k pace" for the last couple of minutes.
        # The athlete should finish "exhilarated, not exhausted".
        # ⭐ THE ZONES ALREADY ENCODE THOSE PERCENTAGES — nothing had to be invented. Read as a share
        # of 5k SPEED, this engine's marathon zone is 85.2% 5k, sitting in the middle of the 80–88%
        # cruise band, and its threshold zone is 92.5%, exactly the closing 92–95%. So the run is
        # easy → marathon → threshold, and the shares follow the book's own 12 km description: about
        # a third easing up, half cruising, the last sixth quick.
        # NO WARM-UP BLOCK: the easy ramp IS the warm-up, which is the whole point of the session —
        # bracketing it with a separate one would misdescribe it. The cool-down stays, because the
        # book's example reads "12 km Kenyan-style progression run + 2 km easy cool-down".
        # ⚠ Only the closing threshold segment is HARD. `_hard_share` counts work reps whose zone is
        # in HARD_ZONES, so the easy and marathon thirds are correctly not high-intensity — which is
        # exactly why Davis files this as a Group A high-end aerobic session and lets a lower-mileage
        # athlete run one every 7–14 days.
        rates = [trimp_per_min(z) for z in PROG_ZONES]
        avg_rate = sum(s * r for s, r in zip(PROG_SHARES, rates))
        total_min = max(len(PROG_ZONES), round(work_trimp / avg_rate)) if avg_rate else 0
        reps = []
        for z, share, detail in zip(PROG_ZONES, PROG_SHARES,
                                    ("settle in — start slower than easy", "cruise, fast and relaxed",
                                     "close it down — fast finish")):
            zp = (zones or {}).get(z) or easy_pace_sec
            reps.append(_qblock("work", z, max(1, round(total_min * share)), zp, detail))
        reps.append(_qblock("cooldown", "easy", QUALITY_CD_MIN, easy_pace_sec, "easy cool-down"))
        km = sum(r["km"] for r in reps)
        date = (start_date + timedelta(days=dow)).isoformat()
        note = (f"{spec.get('label', spec['kind'])} — {round(km, 1)}km building easy → marathon → "
                f"threshold, then {QUALITY_CD_MIN}min easy cd. Start slower than feels right; "
                f"finish exhilarated, not exhausted")
        sess = _session_from_reps(date, spec["kind"], PROG_ZONES[1], (zones or {}).get(PROG_ZONES[1])
                                  or easy_pace_sec, reps, note)
        comp = spec.get("component") or COMPONENT_BY_KIND.get(spec["kind"])
        if comp:
            sess["component"] = comp
        return sess
    reps = [_qblock("warmup", "easy", QUALITY_WU_MIN, easy_pace_sec, "easy warm-up")]
    if spec.get("structure") == "intervals":
        rep_min, rec_min = spec.get("rep_min", 3), spec.get("rec_min", 2)
        n_reps = max(1, round(work_min / rep_min))
        for i in range(n_reps):
            reps.append(_qblock("work", zone, rep_min, zpace, f"{rep_min}min @ {zone}"))
            if i < n_reps - 1:
                reps.append(_qblock("recovery", "easy", rec_min, easy_pace_sec, "easy jog recovery"))
        desc = f"{n_reps}×{rep_min}min @ {zone}" + (f" w/ {rec_min}min jog" if n_reps > 1 else "")
    else:
        reps.append(_qblock("work", zone, work_min, zpace, f"{work_min}min continuous @ {zone}"))
        desc = f"{work_min}min @ {zone}"
    reps.append(_qblock("cooldown", "easy", QUALITY_CD_MIN, easy_pace_sec, "easy cool-down"))
    date = (start_date + timedelta(days=dow)).isoformat()
    note = f"{spec.get('label', spec['kind'])} — {QUALITY_WU_MIN}min easy wu + {desc} + {QUALITY_CD_MIN}min easy cd"
    sess = _session_from_reps(date, spec["kind"], zone, zpace, reps, note)
    comp = spec.get("component") or COMPONENT_BY_KIND.get(spec["kind"])   # §T2 component tag
    if comp:
        sess["component"] = comp
    return sess


def _build_long_mp(date, easy_trimp, work_trimp, spec, zones, easy_pace_sec):
    """§6f Step D / §RF — a long run's easy aerobic base, then its race-specific finish. Marathon
    keeps the legacy kind and words; the half opts into `long_hm`, leaving marathon-only HR handling off."""
    zone = spec["zone"]
    kind = spec.get("kind", "long_mp")
    zpace = (zones or {}).get(zone) or easy_pace_sec
    per_min_zone = trimp_per_min(zone)
    base_min = max(1, round(easy_trimp / EASY_TRIMP_PER_MIN))
    finish_min = max(1, round(work_trimp / per_min_zone))
    full = "half-marathon" if zone == "half" else "marathon"
    short = "HM" if zone == "half" else "MP"
    reps = [_qblock("easy_base", "easy", base_min, easy_pace_sec, "easy aerobic base"),
            _qblock("work", zone, finish_min, zpace, f"{finish_min}min @ {full} pace finish")]
    note = f"{spec.get('label', 'long run')} — {base_min}min easy base + {finish_min}min @ {short} finish"
    sess = _session_from_reps(date, kind, zone, zpace, reps, note)
    sess["component"] = spec.get("component") or COMPONENT_BY_KIND[kind]   # §T2 component tag
    return sess


# §TT2 — the session kinds that carry a week's HARD work. `_base_quality_spec` emits exactly these
# three (tempo, progression, interval); easy/long/rest/race are everything else.
# §6o-QF's `q_ahead` at the remainder re-lay reads THIS tuple since §QF2 (0.64.1). It used to test
# the older ("tempo", "interval", "race_pace") triple and could not see a progression run; the note
# here had deferred that as a training call; the athlete made it on 2026-09-08 (log §140).
QUALITY_KINDS = ("tempo", "interval", "progression", "race_pace")   # race_pace: §TT3 (0.58.1)

# §TT2 — days before a TUNE-UP race whose quality work is cleared. The race IS that week's hard
# session; a workout stacked into its run-up makes the result measure fatigue rather than fitness,
# which defeats the only reason a B/C race is on the calendar at all. Two days, so a Friday race
# clears Wednesday and Thursday. A-races are untouched — their taper already IS the run-up.
TUNEUP_CLEAR_DAYS = 2


def _race_spec(date_iso, rtype, zones, label, tune_up=False):
    """§RACE/§TT2 — one race SESSION spec, shared by the A-race taper and by tune-ups so the two can
    never drift apart. `zone` is §TT's mapping (a marathon at MP, everything shorter at threshold)
    and the distance is the standard one — both known before the lay. A `custom` type returns None:
    RACE_KM has no distance for it, and inventing one would prescribe a day nobody agreed to."""
    rt = (rtype or "").lower()
    if rt not in RACE_KM:
        return None
    rz = "marathon" if rt == "marathon" else "threshold"
    spec = {"date": date_iso, "km": RACE_KM[rt], "zone": rz, "pace_sec": zones[rz],
            "label": label, "type": rt}
    if tune_up:
        spec["tune_up"] = True
    return spec


def _race_in_week(race, week_start):
    """§TT2 — the one race `_place_race` lays in the week from `week_start`, or None. `race` may be one
    spec or a LIST (tune-ups share the slot with the A-race); one race day per week is the rule. Ties go
    A-race first, then by date: deterministic, and an A-race is never displaced by a tune-up in its week.
    A race already run (`past`) is not laid again (§ROT). Shared with SH-72's weekly distance limit, which
    must leave out exactly the day the race will take."""
    from datetime import timedelta
    if not race:
        return None
    _ws = _date(week_start) if isinstance(week_start, str) else week_start
    _cands = [race] if isinstance(race, dict) else [r for r in race if r]
    _cands = [r for r in _cands if not r.get("past")]
    _in_week = [r for r in _cands if _ws <= _date(r["date"]) <= _ws + timedelta(days=6)]
    if not _in_week:
        return None
    _in_week.sort(key=lambda r: (bool(r.get("tune_up")), _date(r["date"])))
    return _in_week[0]


def _tuneup_in_week(race, week_start, lived=False):
    """SH-69 — the TUNE-UP `_place_race` lays in the week from `week_start` (`_race_in_week`'s pick when
    it is a B/C race), or None: no race, or the week's race is an A-race, which keeps §RACE's order (laid
    after the search). `lived` reads the week as its first day's lay did: a tune-up already run this week
    is a candidate again when its `past` spec still carries its distance (`generate_plan` hands those in
    for the current week), so a regeneration after the race sizes the week as the lay before it did."""
    if lived:
        _c = [race] if isinstance(race, dict) else [r for r in (race or []) if r]
        race = [dict(r, past=False) if (r.get("past") and r.get("km")) else r for r in _c]
    r = _race_in_week(race, week_start)
    return r if (r and r.get("tune_up")) else None


def _race_last_sampled(race, week_start):
    """SH-69 — True when the week's tune-up falls on its last day, the day the last-day soft reading
    (caution's, `_eow_soft` without the shape-neutral mean) samples."""
    from datetime import timedelta
    _ws = _date(week_start) if isinstance(week_start, str) else week_start
    return bool(race) and str(race["date"])[:10] == (_ws + timedelta(days=6)).isoformat()


def _reading_before(ctl, atl, start_iso, day_trimps, day_iso, actual_floor=None):
    """SH-69 — (acwr, ctl, atl) at the end of the day before `day_iso`, rolled from `start_iso` over
    `day_trimps` with `actual_floor` raising a day as `_project_week` does; None when no day before it
    is rolled (the race is today)."""
    from datetime import timedelta
    end = _date(day_iso) - timedelta(days=1)
    if end < _date(start_iso):
        return None
    loads = {d: v for d, v in (day_trimps or {}).items() if start_iso <= d <= end.isoformat()}
    for d, v in (actual_floor or {}).items():
        if start_iso <= d <= end.isoformat():
            loads[d] = max(loads.get(d, 0.0), v or 0.0)
    c, a, cur = ctl, atl, _date(start_iso)
    while cur <= end:
        t = loads.get(cur.isoformat(), 0.0)
        c, a = _ewma_step(c, t, TAU_CTL), _ewma_step(a, t, TAU_ATL)
        cur += timedelta(days=1)
    return (round(a / c, 3) if c else None), c, a


def _tuneup_kw(tu, charge, easy_pace_sec):
    """SH-69 — the judge's tune-up arguments for a week that would lay `charge` without its race (the
    site's own choice: the ceiling, a down week's trough, the shape's intent): the race, the floor the
    race-in tests may not cut the training below, and the easy pace `_place_race` un-carves with. The
    floor is BUILD_DOWN_FRAC of `charge`: a tune-up may take from its week's training at most what a
    down week gives up, the deepest planned cut the engine makes. {} when the week holds no tune-up,
    so every judge and search reads as before."""
    if tu is None:
        return {}
    return {"race": tu, "race_floor": BUILD_DOWN_FRAC * charge, "race_pace": easy_pace_sec}


def _place_race(sessions, day_trimps, race, week_start, easy_pace_sec=None, strides=0):
    """§RACE — put the RACE on race day, and charge what it actually costs.

    The engine knew a race as a phase label, a week ROLE ("race week") and a row in `objectives` —
    never as a SESSION. `taper_shape`'s last week is laid like any other taper week, so race day drew
    whatever the distributor happened to put in that slot: on a live 2026-12-06 marathon plan, a 9.0 km
    "long easy run" on marathon morning. Two costs, and the second is the worse one. The race was
    missing from the calendar the athlete actually reads — and its LOAD was missing from the
    projection, so race week published CTL/ATL/ACWR for a ~30 km week that was never going to happen
    (42.195 km at marathon pace is ~435 TRIMP, more than the rest of the week put together).

    Placed AFTER the governor has sized the week, and deliberately so. Race day is a FIXED day: the
    distance and the pace are given, and no search can trade them away. §H1b's lesson exactly — a
    constraint evaluated on a day the search cannot change is not a constraint, it is a veto; charging
    435 TRIMP into the budget search would drive the taper's easy running toward zero and hand back
    the same silent-shedding failure §REST2 and §H1b each cost a release. So the governor still bounds
    the TRAINING it controls, and the race is then laid on top of it and told the truth about.
    SH-69 — a TUNE-UP's week is also judged with this function's lay in it (`_lay_breaches`' `race`):
    the training around a B/C race gives way to its load, down to a floor (`_tuneup_kw`), so the week
    stays under the ceilings every other week is held to. It is still laid here, last; an A-race's
    week is unchanged.

    Whatever the lay had put on race day is REPLACED, never added to — one race day, one session.
    The week-span guard is not a formality: the race belongs to ONE week of a multi-week taper block,
    and without it the same race is laid into every week the block generates."""
    if not race:
        return sessions, day_trimps
    from datetime import timedelta
    _ws = _date(week_start) if isinstance(week_start, str) else week_start
    # §TT2 — `race` may be a LIST now that tune-ups share the slot with the A-race. One race day per
    # week is still the rule, and the week-span guard below is what picks it, so no caller has to know
    # which week a date lands in. Ties are broken A-race first, then by date: deterministic, and an
    # A-race is never displaced by a tune-up that happens to share its week.
    race = _race_in_week(race, _ws)
    if race is None:
        return sessions, day_trimps
    d = race["date"]
    # SH-142 — the ceiling's week markers ride the lay's LAST session (§REST2), which is the long run, and a
    # race on the long-run day replaced it: the week lost its chip (a capped week down from 59.9 to 35.6 km
    # said nothing, third refutation). They move onto the race. Only the ceiling's, so no uncapped week moves.
    _marks = {k: v for x in sessions if x.get("cap_held")
              for k, v in x.items() if k in ("cap_held", "rest_gated", "rest_shed_km")}
    kept = [x for x in sessions if x.get("date") != d]
    shed = sum(x.get("trimp", 0.0) for x in sessions if x.get("date") == d)
    # §TT2 — a TUNE-UP also clears the quality work in its run-up (TUNEUP_CLEAR_DAYS). An A-race does
    # not need this and does not get it: its taper is already the run-up, and touching that path would
    # move plans this change has no business moving.
    cleared = []
    if race.get("tune_up"):
        _lo = _date(d) - timedelta(days=TUNEUP_CLEAR_DAYS)
        _win = [x for x in kept
                if x.get("kind") in QUALITY_KINDS and _lo <= _date(x["date"]) < _date(d)]
        # §ROT — a carved threshold run is an easy day with a block cut into it: the run-up loses the
        # block and keeps the easy run (same TRIMP), as the week without the run would have laid it.
        # Clearing it whole deleted the easy load too (a Saturday tune-up took 117.7 TRIMP off 19 Oct).
        _back = ({id(x): _uncarve(x, easy_pace_sec, strides=strides) for x in _win if _is_carved(x)}
                 if easy_pace_sec else {})
        cleared = [x for x in _win if id(x) not in _back]
        if cleared or _back:
            _drop = {id(x) for x in cleared}
            kept = [_back.get(id(x), x) for x in kept if id(x) not in _drop]
    minutes = int(round(race["km"] * race["pace_sec"] / 60.0))
    trimp = est_trimp(minutes, race["zone"])
    kept.append({"date": d, "kind": "race", "km": round(race["km"], 1), "minutes": minutes,
                 "trimp": trimp, "pace_zone": f"{fmt_pace(race['pace_sec'])}/km {race['zone']}",
                 "note": race["label"], "race": True,
                 **({"tune_up": True} if race.get("tune_up") else {})})
    kept.sort(key=lambda x: x["date"])
    dt = dict(day_trimps)
    for x in cleared:                      # §TT2 — the cleared day must lose its LOAD, not just its row
        dt[x["date"]] = round(dt.get(x["date"], 0.0) - x.get("trimp", 0.0), 1)
    dt[d] = round(dt.get(d, 0.0) - shed + trimp, 1)
    # SH-142 — a race on a day the lay rested adds a run day, and a capped week then runs one over the
    # athlete's ceiling. The race is fixed, so the week gives a run back, and that run's load leaves
    # with it: its shortest easy run while another easy run stays (a week at the ceiling keeps one),
    # else its mid-week quality session (the race is that week's quality), never the long run. Only
    # within the race's own week (`sessions` may span a straddle week's remainder), and for an A-race
    # only the days up to it: `_trim_post_race` removes what follows it from the published week, so
    # counting those days gave back a run before the race that the week had room for. No cap ⇒
    # unchanged.
    _c = _cap()
    if _c is not None:
        _wk = [x for x in kept if _ws <= _date(x["date"]) <= _ws + timedelta(days=6)
               and (race.get("tune_up") or x["date"] <= d)
               and (x.get("kind") or "") != "rest" and (x.get("km") or 0) > 0]
        while len(_wk) > _c:
            _easy = sorted((x for x in _wk if (x.get("kind") or "") == "easy"),
                           key=lambda x: (x.get("km") or 0.0, x["date"]))
            _qual = sorted((x for x in _wk if (x.get("kind") or "") in QUALITY_KINDS),
                           key=lambda x: (x.get("km") or 0.0, x["date"]))
            x = (_easy[0] if len(_easy) > 1 else _qual[0] if _qual else _easy[0] if _easy else None)
            if x is None:
                break                              # only the long run and the race: nothing to give
            _wk.remove(x)
            kept = [k for k in kept if k is not x]
            dt[x["date"]] = round(dt.get(x["date"], 0.0) - x.get("trimp", 0.0), 1)
    if _marks and not any(x.get("cap_held") for x in kept):    # SH-142 — the chip, onto the race
        _r = next((x for x in kept if x.get("date") == d and x.get("kind") == "race"), None)
        if _r is not None:
            _r.update(_marks)
    return kept, dt


def _carve_threshold(spec, sessions, day_trimps, start_monday, week_trimp, long_off, zones, easy_pace_sec,
                     pin=None, eq_cap=None, basis_trimp=None, max_min=None, race_offs=None):
    """§ROT — cut the threshold run out of the week's freshest easy run, at that run's TRIMP (see
    DAVIS_THU_FRAC): 10 min easy, the threshold block, then easy to the end of the day's load. `pin` is a
    day offset the caller fixed (the straddle remainder keeps the run on the day the full lay carved);
    otherwise the day is the strides' rule's, which also keeps clear of NEXT week's long run. `eq_cap` is
    the §3.1 week ceiling the lay must stay under: the search sized the week without the run, so the
    block shrinks until the week's eq_km fits, or the day stays easy. `basis_trimp`/`max_min` (the
    clipped straddle remainder) size the block off the WHOLE week and hold it to the full lay's minutes.
    `race_offs` are race days (offsets from `start_monday`, any week): no run in a race's run-up
    (TUNEUP_CLEAR_DAYS before, the window §TT2 clears) nor in the two days after it. Returns `sessions`
    with that one run replaced, or unchanged when no day qualifies or the block would
    be under DAVIS_THU_MIN_MIN. `day_trimps` stays exact: the cool-down takes the day's remaining TRIMP
    to the decimal, so nothing the governors project moves."""
    def _off(x):
        return (_date(x["date"]) - start_monday).days

    def _near_race(o):
        return any(r - TUNEUP_CLEAR_DAYS <= o <= r + 2 for r in (race_offs or ()))
    shorts = [x for x in sessions if x.get("kind") == "easy" and (x.get("km") or 0) > 0]
    if pin is not None:
        target = next((x for x in shorts if _off(x) == pin), None)
        if target is None or _near_race(pin):
            return sessions
    else:
        if len(shorts) < 2:                    # the week keeps a short easy run
            return sessions
        heavy = ([_off(x) for x in sessions if x.get("kind") in QUALITY_KINDS]
                 + [long_off, long_off - 7, long_off + 7])
        cands = [x for x in shorts if not _near_race(_off(x))]
        if not cands:
            return sessions
        target = max(cands, key=lambda x: (min(abs(_off(x) - h) for h in heavy), _off(x)))
        if min(abs(_off(target) - h) for h in heavy) < 2:
            return sessions
    zone = spec["zone"]
    rate = trimp_per_min(zone)
    zpace = (zones or {}).get(zone) or easy_pace_sec
    day_tr = float(target.get("trimp") or 0.0)
    hard = sum(r["trimp"] for x in sessions for r in (x.get("reps") or [])
               if r.get("effort") == "work" and r.get("zone") in HARD_ZONES)
    room = (1.0 - POLARIZED_EASY_MIN) * sum(day_trimps.values()) - hard - 0.1   # 0.1: the rep's own rounding
    week_km = sum((x.get("km") or 0.0) for x in sessions)
    work_min = min(int(spec["frac"] * (basis_trimp or week_trimp) / rate),
                   int(room / rate),
                   int((day_tr - (QUALITY_WU_MIN + QUALITY_CD_MIN) * EASY_TRIMP_PER_MIN) / rate),
                   int(DAVIS_THU_T_SHARE * week_km * zpace / 60.0))
    if max_min is not None:
        work_min = min(work_min, int(max_min))
    cruise = spec.get("structure") == "cruise"
    if cruise:
        n = work_min // CRUISE_REP_MIN
        while n >= 2 and ((QUALITY_WU_MIN + QUALITY_CD_MIN) * EASY_TRIMP_PER_MIN
                          + n * CRUISE_REP_MIN * rate
                          + (n - 1) * CRUISE_JOG_MIN * EASY_TRIMP_PER_MIN) > day_tr + 1e-9:
            n -= 1                             # §RF — the jogs cannot consume the full cool-down
        work_min = n * CRUISE_REP_MIN if n >= 2 else 0

    def _build(w):
        reps = [_qblock("warmup", "easy", QUALITY_WU_MIN, easy_pace_sec, "easy warm-up")]
        if cruise:
            n = w // CRUISE_REP_MIN
            for i in range(n):
                reps.append(_qblock("work", zone, CRUISE_REP_MIN, zpace,
                                    f"{CRUISE_REP_MIN}min @ {zone}"))
                if i < n - 1:
                    reps.append(_qblock("recovery", "easy", CRUISE_JOG_MIN, easy_pace_sec,
                                        "easy jog recovery"))
            desc = (f"{n}×{CRUISE_REP_MIN}min @ {zone} w/ {CRUISE_JOG_MIN}min jog")
        else:
            reps.append(_qblock("work", zone, w, zpace, f"{w}min continuous @ {zone}"))
            desc = f"{w}min @ {zone}"
        cd_tr = round(day_tr - sum(r["trimp"] for r in reps), 1)
        cd = _qblock("cooldown", "easy", round(cd_tr / EASY_TRIMP_PER_MIN), easy_pace_sec,
                     "easy to the end of the run")
        cd["trimp"] = cd_tr                    # the day keeps its TRIMP to the decimal
        reps.append(cd)
        note = (f"{spec.get('label', spec['kind'])} — {QUALITY_WU_MIN}min easy wu + {desc} + "
                f"{cd['minutes']}min easy to finish")
        out = _session_from_reps(target["date"], spec["kind"], zone, zpace, reps, note)
        out["trimp"] = day_tr
        out["component"] = spec.get("component") or COMPONENT_BY_KIND.get(spec["kind"])
        if spec.get("rot") is not None:
            out["rot"] = spec["rot"]            # §ROT — only an assertive rotation position
        for k in ("rest_gated", "rest_shed_km", "limit_shed_km", "cap_held"):   # a week-level marker riding this run stays on it
            if k in target:
                out[k] = target[k]
        return out

    _eq_rest = (_week_eq_km(sessions) - _session_eq_km(target)) if eq_cap is not None else None
    _min_work = 2 * CRUISE_REP_MIN if cruise else DAVIS_THU_MIN_MIN
    _other_min = min(int(spec["frac"] * (basis_trimp or week_trimp) / rate),
                     int((day_tr - (QUALITY_WU_MIN + QUALITY_CD_MIN) * EASY_TRIMP_PER_MIN) / rate),
                     int(DAVIS_THU_T_SHARE * week_km * zpace / 60.0))
    if max_min is not None:
        _other_min = min(_other_min, int(max_min))
    _day_fits = ((QUALITY_WU_MIN + QUALITY_CD_MIN) * EASY_TRIMP_PER_MIN
                 + _min_work * rate
                 + (2 * CRUISE_JOG_MIN * EASY_TRIMP_PER_MIN if cruise else 0.0)) <= day_tr + 1e-9
    if (spec.get("_make_room") and int(room / rate) < _min_work
            and _other_min >= _min_work and _day_fits):
        _probe = _build(_min_work)
        _probe_eq = (_eq_rest is None
                     or _eq_rest + _session_eq_km(_probe) <= eq_cap + 1e-9)
        _iv = next((x for x in sessions if x.get("kind") == "interval"
                    and x.get("zone") == "interval"), None)
        _work = [r for r in (_iv or {}).get("reps", [])
                 if r.get("effort") == "work" and r.get("zone") == "interval"]
        _drop = (math.ceil((_min_work * rate - room - 1e-9) / _work[0]["trimp"])
                 if _work and _min_work * rate > room else 0)
        if _probe_eq and _work and 2 <= len(_work) - _drop < len(_work):
            _keep = _work[:len(_work) - _drop]
            _rec = [r for r in _iv["reps"] if r.get("effort") == "recovery"]
            _reps = [_iv["reps"][0]]
            for _i, _r in enumerate(_keep):
                _reps.append(_r)
                if _i < len(_keep) - 1:
                    _reps.append(_rec[_i])
            _cd_tr = round(_iv["trimp"] - sum(r["trimp"] for r in _reps), 1)
            _cd = _qblock("cooldown", "easy", round(_cd_tr / EASY_TRIMP_PER_MIN),
                          easy_pace_sec, "easy cool-down")
            _cd["trimp"] = _cd_tr                    # §RF — the VO₂ day keeps its TRIMP
            _reps.append(_cd)
            _desc = f"{len(_keep)}×{_keep[0]['minutes']}min @ interval"
            if len(_keep) > 1:
                _desc += f" w/ {_rec[0]['minutes']}min jog"
            _label = _iv.get("note", "VO₂ intervals").split(" — ", 1)[0]
            _note = (f"{_label} — {QUALITY_WU_MIN}min easy wu + {_desc} + "
                     f"{_cd['minutes']}min easy cd")
            _new = dict(_iv, reps=_reps, note=_note, trimp=_iv["trimp"],
                        km=round(sum(r["km"] for r in _reps), 1),
                        minutes=sum(r["minutes"] for r in _reps))
            _candidate = [_new if x is _iv else x for x in sessions]
            _hard2 = sum(r["trimp"] for x in _candidate for r in (x.get("reps") or [])
                         if r.get("effort") == "work" and r.get("zone") in HARD_ZONES)
            _room2 = (1.0 - POLARIZED_EASY_MIN) * sum(day_trimps.values()) - _hard2 - 0.1
            _week_km2 = sum((x.get("km") or 0.0) for x in _candidate)
            _other2 = min(_other_min, int(DAVIS_THU_T_SHARE * _week_km2 * zpace / 60.0))
            _eq_rest2 = ((_week_eq_km(_candidate) - _session_eq_km(target))
                         if eq_cap is not None else None)
            _probe_eq2 = (_eq_rest2 is None
                          or _eq_rest2 + _session_eq_km(_probe) <= eq_cap + 1e-9)
            if int(_room2 / rate) >= _min_work and _other2 >= _min_work and _probe_eq2:
                sessions, _eq_rest, work_min = _candidate, _eq_rest2, _min_work
    if cruise:
        n = work_min // CRUISE_REP_MIN
        while n >= 2:
            sess = _build(n * CRUISE_REP_MIN)
            if _eq_rest is None or _eq_rest + _session_eq_km(sess) <= eq_cap + 1e-9:
                return [sess if x is target else x for x in sessions]
            n -= 1                             # §3.1 — the week ceiling: one fewer rep, or none
        return sessions
    while work_min >= DAVIS_THU_MIN_MIN:
        sess = _build(work_min)
        if _eq_rest is None or _eq_rest + _session_eq_km(sess) <= eq_cap + 1e-9:
            return [sess if x is target else x for x in sessions]
        work_min -= 1                          # §3.1 — the week ceiling: a shorter block, or none
    return sessions


def _rot_intent(week):
    """§ROT/§RF — a week whose carve did not lay (too little work, no qualifying day, or §H2 un-carved
    it) does not name the threshold run or cruise intervals in its intent. A forced deload keeps its sentence."""
    quality = week.get("quality") or []
    if (week.get("deload_forced") or _is_down(week)
            or not any(q.get("carve") for q in quality)
            or any(_is_carved(x) and x.get("kind") == "tempo" for x in (week.get("sessions") or []))):
        return week
    mid = next((q for q in quality if q.get("kind") == "interval"), None)
    if mid is not None and mid.get("rot") is not None:
        week["intent"] = _specific_intent(_week_phase(week), False,
                                          week.get("race_type"), cruise=False)
    else:
        week["intent"] = (week.get("intent") or "").replace(" + a threshold run", "")
        week["intent"] = week["intent"].replace(" + cruise intervals", "")
        week["intent"] = week["intent"].replace("cruise intervals + sharpening", "sharpening")
    return week


def _uncarve(sess, easy_pace_sec, strides=0):
    """§ROT/§RF — the easy run a threshold run or cruise was carved from: same day, same TRIMP, laid
    the way `_distribute_week` lays an easy run (whole minutes, km off the minutes). `strides` puts back
    the strides the run displaced (the caller passes the week's count when no other run carries them); an
    "eased — " note and a week-level marker riding the run are kept. Sessions without a carve marker
    pass through; an assertive one a check-in already turned easy only loses `rot`."""
    if not _is_carved(sess):
        return sess
    if sess.get("kind") != "tempo":
        return {k: v for k, v in sess.items() if k != "rot"}
    tr = float(sess.get("trimp") or 0.0)
    mins = round(tr / EASY_TRIMP_PER_MIN)
    note = "easy run" + (f" + {strides}×4–6 strides" if strides else "")
    if str(sess.get("note") or "").startswith("eased — "):
        note = "eased — " + note
    out = {"date": sess["date"], "kind": "easy", "km": round(mins * 60 / easy_pace_sec, 1),
           "minutes": mins, "trimp": tr, "pace_zone": f"{fmt_pace(easy_pace_sec)}/km easy", "note": note}
    if strides:
        out["strides"] = strides
    for k in ("rest_gated", "rest_shed_km", "limit_shed_km", "cap_held"):
        if k in sess:
            out[k] = sess[k]
    return out


def _race_offsets(race, week_start):
    """§ROT — each race's day offset from `week_start` (`race` is one spec, a list of specs, or None)."""
    _ws = _date(week_start) if isinstance(week_start, str) else week_start
    cands = [race] if isinstance(race, dict) else [r for r in (race or []) if r]
    return [(_date(r["date"]) - _ws).days for r in cands if r.get("date")]


def _uncarve_eased(sessions, adjust, wk, easy_pace_sec):
    """§ROT — a check-in whose window covers the run's day takes the run back to its easy run BEFORE
    `_apply_adjustment` eases the day, so the day reads as the easy run eased (what the week without the
    run would show), not a threshold run with its structure stripped or an "easy only" day at the carved
    km. Measured before: an easy-only check-in on 22 Oct left `easy` 10.1 km still carrying `rot`,
    without strides, under an intent naming the run."""
    lo, hi = (adjust or {}).get("applies_from"), (adjust or {}).get("applies_until")
    if not lo or not hi or not any(_is_carved(x) and lo <= x["date"] <= hi for x in sessions):
        return sessions
    n = _displaced_strides(wk, sessions)
    return [(_uncarve(x, easy_pace_sec, strides=n) if (_is_carved(x) and lo <= x["date"] <= hi)
             else x) for x in sessions]


def _displaced_strides(wk, sessions):
    """§ROT — the strides an un-carved run gets back: the week's count when no other run carries them."""
    return 0 if any(x.get("strides") for x in sessions) else int(wk.get("strides") or 0)


def _at_long_max(sess, cap_km, max_min=None, tol_km=0.15):
    """§LRMAX — the published long run sits AT the limit (within the rounding of its whole minutes):
    the limit held it, whether the share clip cut it down or §SHARE's raise to the ladder stopped
    there. Without this a run raised to the limit and no further read as not held. `tol_km` (§LRDIST)
    widens the km test to one easy minute and the roundings on a shorter race's week; a marathon week
    keeps 0.15."""
    return (sess.get("km") or 0.0) >= cap_km - tol_km or (sess.get("minutes") or 0) >= (LONG_RUN_MAX_MIN if max_min is None else max_min) - 1


# The long run's note when a ceiling clipped it: §PRO9's step, or §LRMAX's absolute limit.
_LONG_CAP_NOTE = {False: " — held to the +10% long-run progression cap (trailing-4wk)",
                  True: f" — held to the long-run limit ({LONG_RUN_MAX_KM:g} km or "
                        f"{LONG_RUN_MAX_MIN // 60} h {LONG_RUN_MAX_MIN % 60:02d} min, the shorter)"}


def _long_cap_note(max_bound, wk=None):
    """The long run's held note: §PRO9's step, or the long-run limit THIS week's race sets (§LRDIST).
    A marathon or race-less week reads exactly as §LRMAX's note always did."""
    if not max_bound:
        return _LONG_CAP_NOTE[False]
    km, mn = _long_run_max(wk)
    t = str((wk or {}).get("race_type") or "").lower()
    pre = f"{_LRDIST_NAME[t]} " if t in LONG_RUN_MAX_BY_RACE else ""
    return f" — held to the {pre}long-run limit ({km:g} km or {mn // 60} h {mn % 60:02d} min, the shorter)"


def _distribute_week(wk, start_monday, week_trimp, easy_pace_sec, zones=None, days_override=None,
                     long_km_cap=None, av_blocked=None, q_days=None, long_km_aim=None,
                     free_from=None, ladder=False, fixed_days=None, prev_tail=0, _relay_runs=None,
                     carve=True, carve_eq_cap=None, carve_basis=None, carve_max_min=None, carve_race_offs=None,
                     jr_lift=False, jr_note=None, jr_rest=False, jr_shed=False, cap_room=None):
    """Lay `week_trimp` across the week's runs and converting each session's TRIMP back to
    minutes/km. The POLARIZED split (§6f Step C): a `quality` spec carves a small HARD slice of the
    governed weekly TRIMP for structured work (at zone pace), the rest stays easy/long — so total
    weekly TRIMP is unchanged (the ACWR governor still bounds it), intensity is just concentrated.
    Quality needs zone paces, so with `zones=None` (the re-base path) the week stays PURE EASY,
    byte-identical to before. `days_override` lets the caller place runs on an explicit set of
    week-offsets (e.g. only today-onward days for a partially-elapsed week, §6o) instead of the
    frequency's default layout; the last offset is still the long-run slot. `long_km_cap` (§PRO9,
    default None ⇒ byte-identical) caps the single long run's distance: the long-run SHARE is reduced
    (never raised) so its km ≤ the cap, and the freed budget flows to the short easy runs via the
    existing (1−long_w) split — the weekly total is untouched. `long_km_aim` (§PRO15, default None ⇒
    byte-identical) is the opposite lever: the long run's TARGET distance for this week, which only
    ever RAISES the long-run share (the cap above still clips it afterwards). It exists for the §6o
    straddle remainder, where the share-of-budget model sizes the long run off the LEFTOVERS instead
    of off the week. `av_blocked` (§AV, default None ⇒
    byte-identical) is the week's blocked (away) day-offsets: extra easy days may never be laid on
    them, and the mid-quality slot walk keeps the hard-gap invariant (no hard session adjacent to
    the long or to another quality day) — needed because an §AV re-laid day set isn't a vetted
    template. `fixed_days` (§REST, default None ⇒ within-`days` streaks only) lists week offsets
    already fixed OUTSIDE `days` — the straddle week's elapsed/pinned run days — so the §REST gate
    below judges every candidate against ALL the run days the week already holds. `prev_tail`
    (§REST, default 0) is the count of consecutive run days ENDING the previous week, so the gate
    also covers the cross-week seam. `_relay_runs` (§REST2, private) is the frequency this lay was
    RE-LAID to by the spread below — it replaces the shape's own `runs` for the layout lookup and is
    never passed by a caller. `jr_lift` (SH-122, default False) lays a short easy rung by lifting it
    to the floor instead of resting the week's first short day; `jr_note`, a dict, comes back with
    `rest` set when this lay rested a day for that reason, so a caller holding the ceiling judge can
    lay the lift shape too and keep the one that passes (`_jr_try`). On a week whose short-day cap was
    raised to the floor (a +10% ceiling under about 3 km), `jr_note` comes back with `rest_alt` set, and
    `jr_rest` lays the week again with its first short day rested. On a thin week whose short days were
    shed into the long run and one of them survived, `jr_note` comes back with `shed_alt` set, and
    `jr_shed` lays the week again with every short day shed. `cap_room` (SH-142, the §6o remainder
    only) is how many run days the remainder may hold under the athlete's ceiling, the runs already
    done counted. Returns (sessions, day_trimps)."""
    _race_finish_week(wk)
    if zones and any(q.get("kind") == "long_hm" for q in (wk.get("quality") or [])):
        zones = dict(zones)                       # §RF — local only: a marathon plan publishes no half key
        if zones.get("marathon"):
            zones["half"] = round(zones["marathon"] * MARATHON_PACE_FRAC / HALF_PACE_FRAC)
    from datetime import timedelta
    days = (list(days_override) if days_override is not None
            else list(_run_days(_cap_runs(_relay_runs or wk["runs"]))))     # SH-142 — the ceiling
    n = len(days)
    # §DAYPREF — WHICH SLOT IS THE LONG RUN. This used to be `n - 1` computed further down, which was
    # the same statement the layout table made ("every layout ENDS on Sunday"): last slot = long run =
    # Sunday, all one fact. With the long day now an athlete preference the three come apart, so the
    # slot is resolved ONCE here, before anything reads it — the quality walk below needs it, and
    # §PRO9's spread appends to `days` without re-sorting, so a slot index taken later would be
    # measured against a different list. No preference ⇒ `_long_slot` returns n - 1 exactly as before.
    long_idx = _long_slot(days)
    # SH-142 — THE CEILING BINDS THIS LAY: it lowered the week's frequency (`_cap_lowered`) AND the lay
    # holds as many run days as the ceiling allows, the week's already-fixed days counted. An away week
    # whose blocked days left it fewer days than the ceiling is not the ceiling's doing: the same days
    # uncapped lay the same way (golden away-week, 6 Jul: two days, 33.4 km either way). The
    # low-frequency rules below read this one flag.
    #   An away week counts as lowered only when its UNCAPPED template's days left exceed the ceiling: when
    #   the away days leave both lays the same days, the week is not the ceiling's (golden away-week, 13 Jul
    #   at 4 runs, second refutation: same days, a smaller interval and a lost spacing chip). On a remainder
    #   the room is the runs DONE (`cap_room`), not the days elapsed: a Wednesday with nothing run still
    #   has room for a run, and `fixed_days` counted the prescriptions that were skipped.
    _r0 = wk.get("runs_uncapped") or wk.get("runs") or 0
    _av_lowered = (not av_blocked or not _r0 or _cap() is None
                   or len(_av_run_days(_r0, av_blocked)[0]) > _cap())
    _cap_bind = (_cap_lowered(wk) and _av_lowered
                 and (len(days) >= cap_room if (free_from is not None and cap_room is not None)
                      else len(set(days) | set(fixed_days or ())) >= _cap()))
    quality = (wk.get("quality") or []) if zones else []
    mid_q = [q for q in quality if q.get("attach") != "long"]
    long_q = next((q for q in quality if q.get("attach") == "long"), None)
    # mid-week quality on the earliest mid slots (Tue, Thu, …) — off slot 0 (first run back) and the
    # long slot; the MP finish (long_q) rides the long run itself. `q_days` (§6o-QF, default None ⇒
    # byte-identical) PINS mid-quality to explicit day-offsets instead of the walk — used by the
    # straddle remainder to keep a still-ahead quality session on its own laid day (slot 0 is
    # allowed there: mid-week the athlete isn't on a "first run back"). A list of offsets pins in
    # the shape's list order; since §QF2 (0.64.1) a dict {offset: kind} pins each day to the spec of
    # its own kind.
    # §ROT — the threshold run is laid LAST, carved out of an easy run (`_carve_threshold`), so it takes
    # no slot in the walk below and no slice of the budget.
    carve_q = [q for q in mid_q if q.get("carve")]
    mid_q = [q for q in mid_q if not q.get("carve")]
    # SH-142 — A CAPPED WEEK KEEPS AN EASY RUN BESIDE THE LONG RUN. The ceiling removes easy days and
    # never quality, so at 3 runs a week a Base week with two sessions became progression + tempo + long
    # (golden mid-base, measured): every run hard, against the polarized split the whole week is built
    # on. Mid-week quality is held to n − 2 sessions, the carved threshold run (which turns an easy day
    # hard) counting as one: the shape's own order decides which stay, and the carve goes first. Only on
    # a lay the ceiling binds (`_cap_bind`): a week the engine itself laid on no more runs than the
    # ceiling (a taper, a recovery week; any 5-run week under a ceiling of 5), or one its away days cut
    # below it, is not the cap's to change. No cap ⇒ untouched ⇒ byte-identical.
    if quality and _cap_bind:
        _room = max(0, len(days) - 2)
        if isinstance(q_days, dict):
            # a remainder keeps the sessions pinned to days ahead, as themselves (§QF2): with the shape's
            # first spec kept instead, Thursday's tempo came back as a second progression run (second
            # refutation, mid-base at 4 runs re-laid on a Wednesday)
            _pk = set(q_days.values())
            mid_q = sorted(mid_q, key=lambda q: q.get("kind") not in _pk)
        mid_q = mid_q[:_room]
        if carve_q and len(mid_q) + len(carve_q) > _room:
            carve_q = []
    carve_pin = None
    if q_days is not None:
        # §QF2 (0.64.1) — `q_days` may carry each pinned day's KIND ({offset: kind}); a bare list
        # of offsets pins in the shape's list order as before. With kinds, each pinned day takes
        # the spec of ITS kind — the one the full-week lay put there — so a remainder laid after
        # the pair's first session is lived keeps the second on its day, as itself (a Wednesday
        # regeneration with Tuesday's tempo run no longer hands Thursday a second tempo in place
        # of its progression run). A pin whose kind no spec matches falls back to list order.
        kinds = q_days if isinstance(q_days, dict) else {d: None for d in q_days}
        if carve_q and not any(q.get("kind") == carve_q[0]["kind"] for q in mid_q):
            # §ROT — a pinned day of the threshold run's kind IS the run (the full lay carved it there):
            # it is carved again on that day, never handed to the VO₂ spec by the list-order fallback.
            carve_pin = next((d for d in sorted(kinds) if kinds[d] == carve_q[0]["kind"]), None)
            if carve_pin is not None:
                kinds = {d: k for d, k in kinds.items() if d != carve_pin}
        pins = [(days.index(d), kinds[d]) for d in kinds if d in days and d != days[long_idx]]
        q_slots, picked, left = [], [], list(mid_q)
        for slot, kind in pins:
            if not left:
                break
            spec = next((q for q in left if kind is None or q.get("kind") == kind), left[0])
            left.remove(spec)
            q_slots.append(slot); picked.append(spec)
        mid_q = picked
    else:
        # §MIX — WHERE THE WALK MAY START. It began at slot 1 because slot 0 is "the first run back",
        # which on every stock layout means MONDAY, the day after the Sunday long run — a fatigue
        # argument, and a good one. It stops being true the moment a rest-day preference pushes the
        # week's first run later: with rest on Monday the first run is TUESDAY, which follows a REST
        # day and sits two days off the long run. It is the freshest day of the week, and Breeze puts
        # quality on its own first run day constantly.
        # This is load-bearing for §MIX's second session, not a tidy-up. On a 5-run week shaped
        # Tue/Wed/Thu/Sat/Sun the only pair of quality days ≥2 apart that also avoids the day before
        # the long run is Tue+Thu — and Tue is slot 0. Starting at 1, the second session was found no
        # slot and `mid_q[:len(q_slots)]` dropped it SILENTLY: the shape asked for two, the week laid
        # one, and nothing said so. Measured before the fix: 2 of 2 laid on a 6-run week, 1 of 2 on
        # 4- and 5-run weeks.
        # `days[0] > 0` is exactly "the week's first run is not Monday", i.e. an in-week rest day
        # precedes it — which only happens when the athlete has expressed a preference. Every stock
        # layout starts at day 0, so this is byte-identical for anyone who has set nothing.
        q_slots, s = [], (0 if days and days[0] > 0 else 1)
        for _q in mid_q:
            # §DAYPREF — three things `s <= n - 2` + `av_blocked is not None` used to say implicitly:
            #  · "not the long slot" is now `s != long_idx`, because the long run is no longer last;
            #  · the hard-gap distance is ABSOLUTE. A quality day can now fall AFTER the long run,
            #    where the old signed `days[n-1] - days[s]` would go negative, read as "< 2" and
            #    correctly refuse — but with the long run mid-week that same reading refuses EVERY
            #    later day too, and the week ends up carrying no quality at all. Distance has no
            #    sign; the gap rule never cared which side of the long run a day sat on.
            #  · the guard now runs for a PREFERENCE layout as well as an §AV one. Its own reason
            #    (above) is that "an §AV re-laid day set isn't a vetted template" — and neither is a
            #    derived one. The plain path was safe only because every template put the long run
            #    on Sunday and slot 1 on Tuesday, four days apart by construction; with a Wednesday
            #    long run, slot 1 IS Tuesday and the week seats an interval the day before its long
            #    run (measured on this fixture before the fix). Byte-identical with no preference set.
            while s < n and (s == long_idx
                             or ((av_blocked is not None or _has_day_pref())
                                 and (abs(days[long_idx] - days[s]) < 2
                                      or (q_slots and (days[s] - days[q_slots[-1]]) < 2)))):
                s += 1
            if s < n and s != long_idx:
                q_slots.append(s); s += 1
    mid_q = mid_q[:len(q_slots)]
    q_by_slot = dict(zip(q_slots, mid_q))

    # build mid quality first; total weekly TRIMP stays == week_trimp, so easy_budget is whatever is
    # left after the WORK slices and each quality session's own easy overhead (wu/cd + recovery jogs).
    sessions, day_trimps, mid_total = [], {}, 0.0
    for slot, spec in q_by_slot.items():
        sess = _build_quality(spec, week_trimp * spec["frac"], start_monday, days[slot],
                              zones, easy_pace_sec)
        sessions.append(sess); mid_total += sess["trimp"]
        day_trimps[sess["date"]] = day_trimps.get(sess["date"], 0.0) + sess["trimp"]

    mp_work = week_trimp * long_q["frac"] if long_q else 0.0
    if long_q and long_q.get("zone") == "half":
        _half_pace = (zones or {}).get("half") or easy_pace_sec
        _half_cap = min(HALF_FINISH_MAX_MIN,
                        int(DAVIS_THU_T_SHARE * wk["km"] * _half_pace / 60.0))
        mp_work = min(mp_work, _half_cap * trimp_per_min("half"))   # §RF — the rest stays easy
    easy_budget = max(0.0, week_trimp - mid_total - mp_work)   # → easy runs + the long-run easy base

    # easy + long runs over the remaining slots — long gets the weighted share (capped so a single
    # day can't spike fatigue); strides ride the first easy run, as in the re-base.
    easy_slots = [i for i in range(n) if i not in q_by_slot]   # long_idx resolved above (§DAYPREF)
    # re-base is the pure-easy (zones=None) block — keep its original conservative long-run cap so the
    # post-illness restart stays byte-identical; the recalibrated cap applies to the marathon-prep phases.
    long_cap = _long_share_cap(wk, zones)      # §PRO26
    long_w = min(wk["long"] / wk["km"], long_cap) if wk["km"] else 0.0
    n_short = len(easy_slots) - 1                        # the long slot is always present
    # Both §PRO15's aim and §PRO9's cap are TOTAL long-run distances, and the MP finish rides on top
    # of the easy base — so both convert to a base target by subtracting the MP km. Computed once.
    mp_km = 0.0
    if long_q:
        _per = trimp_per_min(long_q["zone"])
        _zp = (zones or {}).get(long_q["zone"]) or easy_pace_sec
        mp_km = round(max(1, round(mp_work / _per)) * 60 / _zp, 1)
    # SH-142 — A CAPPED WEEK'S RUNS ARE NO LONGER THAN THE UNCAPPED ROAD'S. The shadow pass laid this week
    # uncapped at the same charge; the long run and each easy run here are held to the sizes it laid
    # (the most whole easy minutes whose published km does not pass them), and what they cannot carry
    # sheds and says so (`cap_held`). Without it one easy day beside the long run grew to 85 % of it:
    # golden mid-base at 3 runs, an easy run of 29.6 km beside a 35.0 km long run, where the uncapped
    # week's longest easy run is 14.9. Only on a lay the ceiling binds (`_cap_bind`): an away week whose
    # days are the uncapped week's lays as it does uncapped. No ceiling or no shadow ⇒ None ⇒ unchanged.
    _sh_long_km, _sh_easy_km = _shadow_ceilings(wk, start_monday) if _cap_bind else (None, None)
    _sh_long_min = _km_ceiling_min(_sh_long_km - mp_km, easy_pace_sec) if _sh_long_km else None
    _sh_easy_min = _km_ceiling_min(_sh_easy_km, easy_pace_sec) if _sh_easy_km else None
    _cap_cut_tr = 0.0               # SH-142 — TRIMP the ceiling's own limits cut from this week's runs
    # §LRMAX — the absolute ceiling, in km at THIS run's paces: the MP finish keeps its minutes and the
    # easy base gets what is left of LONG_RUN_MAX_MIN. Floored to 0.1 km so the published run, whose km
    # the guards below hold to the cap, never passes the minutes either.
    long_max_bound = False
    _step_cap_in = long_km_cap        # the caller's cap: a §REST2 re-lay folds the limit in again itself
    _lr_km, _lr_min = _long_run_max(wk)
    _race_lim = (_lr_km, _lr_min) != (LONG_RUN_MAX_KM, LONG_RUN_MAX_MIN)   # §LRDIST — a shorter race's week
    if long_km_cap:
        _mp_min = max(1, round(mp_work / _per)) if long_q else 0
        _max_km = math.floor(10 * min(_lr_km, mp_km + max(0.0, _lr_min - _mp_min)
                                      * 60.0 / easy_pace_sec)) / 10
        if _max_km < long_km_cap:
            long_km_cap, long_max_bound = _max_km, True
    # §LRDIST — caution has no `long_km_cap`, so the fold above never runs there; a shorter race's limit
    # still holds, in km at this run's paces as above. Marathon or no race ⇒ None ⇒ caution unchanged.
    _race_cap_km = None
    if not long_km_cap and (_lr_km, _lr_min) != (LONG_RUN_MAX_KM, LONG_RUN_MAX_MIN):
        _mp_min_r = max(1, round(mp_work / _per)) if long_q else 0
        _race_cap_km = math.floor(10 * min(_lr_km, mp_km + max(0.0, _lr_min - _mp_min_r)
                                           * 60.0 / easy_pace_sec)) / 10
    _race_held = False
    # §SHARE (0.60.6) — THE SHARE CEILING IS A FRACTION OF THE WEEK'S KM, AS ITS CONSTANT SAYS. `long_w`
    # is a share of the EASY budget, which on a quality week is the week less its hard sessions, so
    # bounding it at LONG_RUN_MAX_FRAC held the long run to 30 % of the easy km — 23 % of my 57-km base
    # week of 2026-08-31: 13.3 km under a 15.0 ladder that never bound, a step DOWN from the 13.6 run
    # the Sunday before, and the same on every base week of the road (12.1 on the 56.6-km week after).
    # §PRO23 promised "raise the long run TO its ladder" and this bound was what stopped it. Doctrine's
    # 25–30 % is of weekly km (Daniels, Hansons); Davis's Breeze plan, my tier, lays 32–39 % on its
    # long-run weeks. Measured against the week, the ladder is the binder in base and the long run
    # climbs +10 %/wk. Converted once into the share of the easy budget that the same km mean: the
    # week's km = the quality km already built + the MP km + the easy budget at easy pace. ⚠ §ROT
    # (0.77.0) — this used to read "only ever RAISES the bound (week km ≥ easy km)" and took
    # max(long_cap, converted). That holds only while the MP finish is small beside the mid-week
    # session: the converted share is long_cap + (long_cap·q_km − (1 − long_cap)·mp_km) / easy_km,
    # below long_cap once mp_km > long_cap/(1 − long_cap) × q_km (0.613 × in Build). A 9.5-km threshold
    # session under a 7-km MP finish crosses it, and the max() then let the raise to the ladder pass the
    # week share: 25 Oct 2026, 29.9 of 76.8 km = 38.9 % against 0.38. The bound is now the converted
    # share itself — a fraction of the WEEK, as its constant says. VO₂ and Base weeks sit above the line,
    # so they keep the bound they had. Applied only where the ladder exists to be reached — a FULL
    # lay (`free_from is None`; the remainder is not the week, §PRO15's aim carries the full lay's long
    # there) of a BUILDING week (taper and down weeks keep the easy-budget bound: their long run is
    # meant to be short, and this lever is about reaching the rung, not lifting every week). Used by
    # §PRO23 alone: §PRO21's ratio floor keeps its own bound. `long_km_cap` is assertive-only ⇒ caution
    # and the re-base byte-identical.
    long_cap_wk = long_cap
    if (long_km_cap and free_from is None and easy_budget > 0
            and not _is_taper(wk) and not _is_down(wk)):
        _km_per_tr = 60.0 / (easy_pace_sec * EASY_TRIMP_PER_MIN)         # easy km per TRIMP
        _q_km = sum((s.get("km") or 0.0) for s in sessions)              # mid-week quality, already built
        _week_km = _q_km + mp_km + easy_budget * _km_per_tr
        _cap_base_tr = max(0.0, long_cap * _week_km - mp_km) / _km_per_tr
        long_cap_wk = min(1.0, _cap_base_tr / easy_budget)              # §ROT — of the week, no floor
    # §PRO15 — the long run is sized off the WEEK, not off what is left of it. `long_w` is a SHARE
    # of the budget, so when the §6o remainder governs a fraction of the week (mid-week regeneration,
    # over-run early days) the long run takes the same proportional haircut as the easy days — the
    # one session that should not. `long_km_aim` is what a non-straddling week of this intent would
    # lay; raising the share to hit it lets the §JR floor below SHED an easy day instead, which is
    # the durability principle already used in reverse when §PRO9 clips a long run and spreads the
    # freed budget over MORE easy days. Deliberately NOT bounded by `long_cap` (LONG_RUN_MAX_FRAC is
    # a fraction of the WEEK; the aim is already week-derived, and the remainder is not the week).
    # Only ever RAISES — the §PRO9 clip below runs after it and still owns the ceiling.
    # The aim is clamped by the §PRO9 cap HERE rather than left to the clip below, so the share it
    # asks for is one the cap would allow. Asking past the cap and clipping afterwards loses volume:
    # a share near 1.0 starves the shorts, §JR sheds them all, and the clip then cuts the long with
    # nothing left to receive the freed budget.
    if long_km_aim and easy_budget > 0:
        _aim = min(long_km_aim, long_km_cap) if long_km_cap else long_km_aim
        _aim_tr = max(0.0, _aim - mp_km) * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN
        long_w = max(long_w, min(_aim_tr / easy_budget, 1.0))
    # §PRO21 — the long run must BE the week's longest run, and a SHARE does not guarantee that. The
    # long slot takes `long_w` of the easy budget while each short takes (1−long_w)/n_short, so the two
    # are EQUAL at long_w = 1/(n_short+1) — and BASE_LONG_FRAC is 0.25 against 3 short easy days, i.e.
    # exactly there. Measured in the building fixture: easy 6.7 km ×3 and a "long run" of 6.3 km, the
    # long run SHORTER than every easy day, labelled long and passing the LONG_RUN_MIN_KM floor. Raise
    # the share to the least that clears LONG_RUN_MIN_RATIO: long_km ≥ R × short_km with the algebra
    # above gives long_w ≥ R/(n_short+R). Bounded by `long_cap` (the Daniels/Hansons share ceiling) so
    # this can never buy a long run the doctrine forbids, and only ever RAISES — §PRO9's clip runs
    # after it and still owns the ceiling, exactly as it does for §PRO15's aim. Where the clip then
    # binds (my real weeks) the long run cannot rise, so the easy-day clamp below takes over instead:
    # one principle, two levers, chosen by whether the biomechanical cap has the long run pinned.
    # BOTH levers aim at the same target — 1/LONG_RUN_EASY_FRAC — and never at LONG_RUN_MIN_RATIO
    # itself: aiming AT the honesty threshold leaves nothing for the round-to-0.1 km at the end, and a
    # week built to exactly 1.15 rounds under it and gets relabelled by the very check it satisfied.
    # (Seen: fixture weeks 5 and 6 built to 1.150 and relabelled.) The margin is the whole reason the
    # constants are a PAIR rather than one number.
    if n_short > 0 and easy_budget > 0:
        _shape_w = 1.0 / LONG_RUN_EASY_FRAC
        # SH-142 — no lift on a capped week. With one or two short days the long run would need 54 % or
        # 37 % of the easy budget to hold 1/LONG_RUN_EASY_FRAC of them, past the phase's share ceiling;
        # the short days are held to the shape cap instead and the week sheds. Lifting the share (tried
        # after the first refutation) let the long run climb to its +10 % ladder every week and the easy
        # run follow at 85 % of it: golden mid-base at 3 runs laid 35.0 + 29.6 km beside its interval
        # session, and a taper long run of 26.6 km where the uncapped taper lays 19.1. The long run
        # keeps the share the uncapped week gives it.
        long_w = max(long_w, min(_shape_w / (n_short + _shape_w), long_cap))
    # §PRO23 part 2 — THE LADDER MUST BE REACHED, OR IT IS A FIXED POINT. Part 1 bounds the week at
    # `long_km_cap / BASE_LONG_FRAC`, which delivers the Daniels/Hansons share ONLY IF the long run
    # actually rises to the cap. Nothing made it: every lever above aims at a RATIO (§PRO21's
    # 1/LONG_RUN_EASY_FRAC) or at the skeleton's share, and §PRO9 below only ever LOWERS. So a long run
    # could settle strictly under its own ceiling — and then `LONG_RUN_STEP_CAP × laid` reproduces the
    # same ceiling next week, for ever. MEASURED on det/regime-plan's fixture (every seeded run 6.0 km):
    # laid long 6.0 against a 6.6 ladder ⇒ the base block froze at 26.2 km for TEN weeks at a 22.9%
    # share, under the floor part 1 was supposed to guarantee. ⭐ THE SAME FIXED POINT that killed the
    # first cut of part 1 (which bounded on the laid long and froze my real base at 44.3 km / ladder
    # 12.3 / laid long 11.2 for four weeks) — one level out, and invisible to a share-only test.
    # So: raise the long run TO its ladder, bounded by `long_cap` — the same Daniels/Hansons share
    # ceiling every other lever here respects. With part 1 holding the week at ladder/BASE_LONG_FRAC and
    # this holding the long run at the ladder, the long run lands INSIDE the 25–30% band by construction
    # and the ladder advances +10%/wk instead of quoting itself. Only ever RAISES; `long_km_cap` is None
    # outside the assertive regime, so caution never evaluates it ⇒ byte-identical, as for part 1.
    if long_km_cap and easy_budget > 0 and n_short > 0:
        _w_ladder = (max(0.0, long_km_cap - mp_km) * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN) / easy_budget
        long_w = max(long_w, min(_w_ladder, long_cap_wk))     # §SHARE — the bound is of the week
    # §PRO9 — long-run progression cap. Clip the long-run SHARE so its distance ≤ `long_km_cap`; the
    # freed budget flows to the short easies through the (1−long_w) split below (weekly total untouched).
    # Needs somewhere to redistribute (n_short>0) and a positive easy budget; the MP-finish km rides on
    # top of the easy base, so the base is capped to leave room for it (base + MP ≤ cap). Only ever lowers
    # long_w — never raises it — so a set cap can only shrink the long run, never inflate it.
    long_step_capped = False
    cap_short_trimp = None
    _floor_raised = False                          # SH-122 — the shape cap gave way to the floor
    _shape_at_ceiling = None                       # SH-122 — the shape cap with the long run at the ceiling
    _gate_blocked = False                          # §REST — did the spacing gate refuse a day?
    _cap_blocked = False                           # SH-142 — …or the athlete's ceiling on runs a week?
    if _race_cap_km is not None and easy_budget > 0 and n_short > 0:     # §LRDIST — caution
        _w_race = (max(0.0, _race_cap_km - mp_km) * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN) / easy_budget
        if _w_race < long_w:
            long_w, _race_held = _w_race, True
    if long_km_cap and easy_budget > 0 and n_short > 0:
        base_cap_km = max(0.0, long_km_cap - mp_km)
        w_cap = (base_cap_km * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN) / easy_budget
        if w_cap < long_w:
            long_w, long_step_capped = w_cap, True
        # §PRO19 — this clamp+spread used to live INSIDE the `w_cap < long_w` branch, i.e. it only ran
        # when the cap actually clipped the LONG SLOT. That was sufficient while the long run was 42–48%
        # of the week and therefore always the week's longest run by construction. §PRO18 dropped it to
        # 25–30%, and the guarantee broke through a door nobody had opened: with the long slot already
        # at/under the cap (so no clip, so no clamp), the SHORT easies can be laid LONGER than the long
        # run and sail past the ceiling untouched. Measured on my live plan #67: cap 9.35 km, long slot
        # 9.4 ✓, and two "easy" days at 10.6 km — 13% over the +10% ceiling, and `_week_long_km` then
        # seeded the next week's baseline off 10.6, so the ladder ratcheted 9.4 → 11.7 (+24%) and stayed
        # inflated for the whole block. This is the SAME ratchet the 2026-07-01 adversarial review
        # fixed; the fix was just conditioned on the wrong thing. The cap is a promise about the single
        # longest run of the week, whatever it is LABELLED (`_week_long_km` says so in its own
        # docstring) — so the clamp must run whenever a cap EXISTS, not only when it bit the long slot.
        # §PRO9 (fix 2026-07-01) — the freed long-run budget must NOT reappear as an OVER-CAP easy
        # run: that would breach the +10% single-longest-run promise (the whole biomechanical point)
        # AND ratchet the trailing baseline off the inflated run. So bound every short easy at the cap
        # too, spreading the volume over MORE easy days (the durability principle — more frequent,
        # shorter — not fewer bigger) so the weekly total still lands. `cap_short_trimp` = an easy run
        # at exactly the cap distance; the easy loop hard-clamps each short to it as the final guarantee.
        cap_short_trimp = long_km_cap * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN
        if long_max_bound or _race_lim:
            # §LRMAX — the folded cap is in km at the LONG run's paces (its MP finish is faster), so an
            # easy run at that distance would run longer than the limit; hold the shorts to its minutes.
            # §LRDIST — on a shorter race's week whatever cap is in force: §PRO9's step can sit between
            # the limit's easy-pace distance and the folded km, and the §PRO21 relaxation below reads
            # this value as its ceiling (an easy run at 122 min past a 2 h limit). Marathon: unchanged.
            cap_short_trimp = min(cap_short_trimp, _lr_min * EASY_TRIMP_PER_MIN)
        # §PRO21 — the §PRO9 clamp above bounds the shorts at the LONG RUN'S OWN CEILING, so on a week
        # whose budget reaches that ceiling every day lands on the same number and the long run stops
        # being one (see LONG_RUN_EASY_FRAC). Bound each short at a fraction of the long run ACTUALLY
        # LAID instead — `long_w` is final here (the §PRO9 clip above already ran), and the MP finish
        # rides on top of the easy base, so the long run's real distance is the base share + `mp_km`.
        # Compared in KM, not TRIMP: an MP km costs more TRIMP than an easy km, and the thing that has
        # to differ between the long run and an easy day is DURATION. Only ever LOWERS the short cap
        # (min), so the +10% promise above is untouched; the spread below then lands the same weekly
        # total across more days. Guarded > 0 — a week whose long slot got no share must not clamp its
        # easy days to zero (the loop below hard-clamps to `cap_short_trimp` unconditionally).
        _pro9_short_trimp = cap_short_trimp          # the +10% ceiling, before the shape cap narrows it
        _long_km_laid = (easy_budget * long_w / EASY_TRIMP_PER_MIN) * 60.0 / easy_pace_sec + mp_km
        _shape_trimp = (LONG_RUN_EASY_FRAC * _long_km_laid) * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN
        if _shape_trimp > 0:
            cap_short_trimp = min(cap_short_trimp, _shape_trimp)
        # SH-122 — when the +10% ceiling is under about 3 km (a recent longest run under about 2.7 km), the
        # shape cap holds every short day under RUN_MIN_KM even with the long run at the ceiling, so no easy
        # day of the week can be a real run. There the shape cap gives way to the least cap that publishes
        # RUN_MIN_KM, and only as far as the ceiling (or a race's limit) allows: where the ceiling itself
        # cannot publish RUN_MIN_KM the cap stays and so do the short runs. The long run is then no longer
        # than the easy days, and _mark_load_integrity's flat check says the week has no long run. A week
        # whose ceiling is higher but whose long run was laid short (a thin week) keeps the shape cap: its
        # long run has room to grow, and pinning the easy days at the floor there drops volume and the long
        # run with it; §JR below sheds its short days into the long run instead. Only ever raises the cap;
        # taper weeks keep it (the floor does not apply there).
        _shape_at_ceiling = min(_pro9_short_trimp, LONG_RUN_EASY_FRAC * long_km_cap * easy_pace_sec / 60.0
                                * EASY_TRIMP_PER_MIN)
        if (not _is_taper(wk)
                and _short_pub_km(cap_short_trimp, easy_pace_sec, cap_short_trimp) < RUN_MIN_KM - 1e-9
                and _short_pub_km(_shape_at_ceiling, easy_pace_sec, _shape_at_ceiling) < RUN_MIN_KM - 1e-9):
            _floor_cap = min(_pro9_short_trimp, _short_cap_pub_trimp(easy_pace_sec))
            if _short_pub_km(_floor_cap, easy_pace_sec, _floor_cap) >= RUN_MIN_KM - 1e-9:
                cap_short_trimp, _floor_raised = max(cap_short_trimp, _floor_cap), True
        short_budget = easy_budget * (1 - long_w)
        if cap_short_trimp > 0:
            _need = short_budget / cap_short_trimp
            need_short = max(n_short, int(_need) + (1 if _need - int(_need) > 1e-9 else 0))
            # §REST2 — THE WEEK WANTS ANOTHER RUN DAY: RE-LAY, DON'T APPEND. Appending picks a loose
            # day out of a layout that was designed as a whole, and no loose day is legal — every
            # candidate for RUN_DAY_LAYOUTS[5] = [0,1,3,5,6] chains four running days (Wed makes
            # Mon–Thu, Fri makes Thu–Sun). §REST read that as "the spacing forbids the day" and shed
            # the volume; it is really "the spacing forbids this WAY of adding the day". The next
            # template up is a vetted layout that already answers the spacing rule: [0,1,2,4,5,6] —
            # Mon–Wed, Thursday rest, Fri–Sun — max streak 3, the same number §AV enforces, and the
            # book's own six-days-then-a-rest-day structure for a runner at volume. So re-lay the
            # whole week at frequency+1 and let every lever downstream run against it.
            #
            # Bounded by three things, each of which is the reason a case exists:
            #  · RELAY_MAX_RUNS — never the 7-day layout, which has no rest day at all (§REST's
            #    founding pathology, the 2026-07-16 week);
            #  · AV_MAX_STREAK on the re-laid week itself — the layout must earn its own spacing,
            #    not inherit permission from being a template (it also rejects n=7 independently).
            #    ⚠ §DAYPREF — SKIPPED when the athlete has set a week shape of their own, and this is
            #    §REST2's own lesson applied to §REST2's own gate: AV_MAX_STREAK is the right rule
            #    for an ARBITRARY day and the wrong rule for a whole VETTED layout, and a derived
            #    layout IS the vetted layout for that athlete. Judging it here re-creates exactly the
            #    unsatisfiable gate §REST2 was written to fix — at six runs there is ONE rest day, so
            #    an athlete who rests Friday runs Mon–Thu, a streak of 4, and the week would SHED the
            #    volume the spread exists to hold rather than lay the day it asked for. Their choice,
            #    their streak. The seam bound below still applies: that one is about the week
            #    BOUNDARY, which is not the shape they asked for and not theirs to widen;
            #  · RELAY_MAX_SEAM_STREAK across the seam — six-in-seven means one rest day, so the
            #    seam is 5–6 by construction at that frequency; past that the re-lay is refused and
            #    the §REST gate below takes over (the week sheds, honestly flagged).
            # Only a PLAIN full-week lay re-lays. An §AV week (`days_override` = the re-laid day
            # set) and the §6o straddle remainder (`days_override` = today-onward offsets) are
            # bespoke day sets with days already fixed outside them; re-laying either would move a
            # day the athlete has already run or onto a day they are away. Those keep §REST's
            # append-with-gate exactly as it was ⇒ byte-identical.
            if (need_short > n_short and days_override is None
                    and len(days) < _cap_runs(RELAY_MAX_RUNS) and free_from is None and not fixed_days):
                _tpl = list(_run_days(len(days) + 1))
                _seam = _max_streak(sorted(_tpl + [-(_i + 1) for _i in range(prev_tail or 0)]))
                if (len(_tpl) == len(days) + 1
                        and not (set(_tpl) & set(av_blocked or ()))
                        and (_has_day_pref() or _max_streak(_tpl) <= AV_MAX_STREAK)
                        and _seam <= RELAY_MAX_SEAM_STREAK):
                    return _distribute_week(wk, start_monday, week_trimp, easy_pace_sec, zones,
                                            days_override=None, long_km_cap=_step_cap_in,
                                            av_blocked=av_blocked, q_days=q_days,
                                            long_km_aim=long_km_aim, free_from=free_from,
                                            ladder=ladder, fixed_days=fixed_days,
                                            prev_tail=prev_tail, _relay_runs=len(_tpl),
                                            carve=carve, carve_eq_cap=carve_eq_cap,
                                            carve_basis=carve_basis, carve_max_min=carve_max_min,
                                            carve_race_offs=carve_race_offs,
                                            jr_lift=jr_lift, jr_note=jr_note, jr_rest=jr_rest,
                                            jr_shed=jr_shed, cap_room=cap_room)
            free = [d for d in range(7) if d not in set(days)
                    and d not in (av_blocked or ())    # unused weekdays for extra easy runs (§AV:
                    #                                    an away day can never gain a run)
                    # §PRO15 — nor a day that has already HAPPENED. This spread only ever ran on
                    # full-week lays before, where every offset is in front of the athlete; on the §6o
                    # remainder it would hand a session to a past weekday (and collide with the
                    # elapsed lay on that same date). `free_from` = the earliest legal offset.
                    and (free_from is None or d >= free_from)]
            # §REST — the spread answers to the SAME spacing doctrine as every other day-laying
            # rule in the engine (AV_MAX_STREAK, the §AV relocation cap): an added easy day may
            # never MANUFACTURE a run streak longer than 3 — measured within the week, against the
            # week's already-fixed days (`fixed_days`), AND across the seam into last week's tail
            # (`prev_tail`, threaded as negative offsets). The calendar-order fill this replaced
            # (free.pop(0)) knew none of it: it padded 5-run weeks to 6 with Mon–Thu runs, filled
            # the straddle remainder Thu–Sun, and chained an 8-day streak across the seam (live
            # 2026-08-27: runs on 14 of 15 days); the 2026-07-16 7-run no-rest week was the same
            # defect at its pathological end. (The cap is the engine's own coaching guardrail, not
            # a Davis-derived rule — the Davis corpus has no consecutive-day concept; the aligned
            # levers, the damage ceilings and this redistribution-over-shedding trade, are
            # untouched.)
            _fixed = sorted(set(days) | set(fixed_days or ())
                            | {-(_i + 1) for _i in range(prev_tail or 0)})
            _gate_blocked = _cap_blocked = False
            _streak_cap = _streak_ceiling(_fixed)        # §DAYPREF — AV_MAX_STREAK, or what the
            #                                              athlete's own layout already spends
            while n_short < need_short and len(days) < 7 and free:
                # SH-142 — the athlete's ceiling takes the frequency decision, as the spacing gate below
                # does: the load the days cannot hold sheds and the shape cap stands. A full week counts
                # every run day it holds (`fixed_days` included). A remainder (`free_from`) counts against
                # `cap_room`, which its caller computed from the runs already done and a race still
                # ahead; without one it adds no day.
                # The spacing gate is asked first: when no day is legal, spacing held the week back
                # whatever the ceiling, and the week says so as it would uncapped.
                _legal = [c for c in free if _max_streak(_fixed + [c]) <= _streak_cap]
                if not _legal:
                    _gate_blocked = True                 # every add would over-densify — stop
                    break
                if _cap() is not None and (
                        (free_from is not None and len(days) >= (cap_room or 0))
                        or (free_from is None and len(set(days) | set(fixed_days or ())) >= _cap())):
                    _gate_blocked = _cap_blocked = True
                    break
                _pick = min(_legal, key=lambda c: (_max_streak(_fixed + [c]), c))
                free.remove(_pick)
                days.append(_pick); easy_slots.append(len(days) - 1); n_short += 1
                _fixed = sorted(_fixed + [_pick])
            # §PRO21 — the spread can RUN OUT OF DAYS (all 7 used, or §AV blocked the free ones).
            # Left alone, the shorts would then be hard-clamped below what the budget needs and the
            # week would silently SHED volume — a load decision taken by a SHAPE rule, which has no
            # business making one. Relax the shape cap to exactly what lands the weekly total, never
            # above the §PRO9 ceiling it narrowed. The week stays flat, and _mark_load_integrity's
            # LONG_RUN_MIN_RATIO check then says so out loud instead of the plan quietly
            # under-training.
            # §REST — but NOT when the gate above refused the days. Buying the volume back by
            # inflating every easy day to the ceiling flattens the week past LONG_RUN_MIN_RATIO
            # (the long run stops being one — §PRO15/§PRO21's promise dying exactly where it binds,
            # measured on det/straddle-long's fixture: five 8.8s and no long run at all) and sits
            # every short AT the +10% ceiling, where the minute-rounding overshoots it (det/
            # long-run-identity: cap 8.1, published 8.2). The spacing rule already took the
            # frequency decision; the load it could not hold SHEDS — honestly, the same contract
            # §AV keeps on a blocked week ("lighter, never denser") — and the week surfaces it
            # (rest_shed_km), never silent. The shape cap stands: no short outgrows
            # LONG_RUN_EASY_FRAC of the long run actually laid.
            if 0 < n_short < need_short and not _gate_blocked:
                cap_short_trimp = max(cap_short_trimp,
                                      min(_pro9_short_trimp, short_budget / n_short))
    # §JR — junk-run floor: when the governed budget spread over the template's short-easy days
    # would prescribe runs under RUN_MIN_KM, shed short days (nearest the long run first — the
    # freed day doubles as pre-long freshness) until the survivors are real runs. Collapses
    # gracefully: n_short → 0 hands the whole easy budget to the long slot (one honest run, never
    # five stubs). Normal weeks never trip it; the quality slots are untouched.
    # taper is EXEMPT: race-week leg-looseners are deliberately tiny — a 2km shakeout before a race
    # is a real prescription, not a junk run (same reasoning as _mark_load_integrity's exemption)
    min_tr = 0.0 if _is_taper(wk) else _run_min_trimp(easy_pace_sec)
    if 0 < easy_budget * long_w < min_tr and long_idx in easy_slots:
        easy_slots = [long_idx]                              # even the LONG's share is a stub —
        n_short = 0                                          # one honest run takes the whole budget
    # SH-122 — this test reads the MEAN share. The §PRO24 ladder laid further down does not split
    # evenly (its bottom rung gets 94 % of the mean share with two short days, 62 % with six), so the
    # ladder's own step below holds the floor rung by rung.
    while n_short > 0 and easy_budget * (1 - long_w) / n_short < min_tr:
        drop = max((i for i in easy_slots if i != long_idx), key=lambda i: days[i])
        easy_slots.remove(drop)
        n_short -= 1
    # §JR (0.26.1) — not even ONE honest run fits. The collapse above needs a POSITIVE stub
    # (`0 < …`), so a budget crushed to exactly zero sailed past it: the shorts shed, the long slot
    # survived, and the plan published a "0.0 km · long easy run" (live 2026-08-18: ACWR 1.32 ≥ the
    # hard ceiling governed the straddle remainder to nothing, and the card counted the stub as a
    # run). A zero budget lays NOTHING — taper included, a 0-km "leg-loosener" is no prescription
    # at all — and a positive budget below one honest run sheds the collapsed long slot too.
    # SH-122 — A THIN WEEK'S STUB GOES TO THE LONG RUN. The loop above reads the mean share of the pool,
    # but a short day is laid at most at the cap in force. On a thin week whose long run was laid short
    # that cap is §PRO21's shape cap (LONG_RUN_EASY_FRAC of the long run laid), and it publishes under
    # RUN_MIN_KM: every surviving short day is a stub, and the pool above the cap is dropped. The long run
    # is short because its share was sized for the template's short days, not for the ones left after
    # the shed. When the ceiling leaves room (the shape cap at the ceiling publishes RUN_MIN_KM; under a
    # lower ceiling the raise above takes the week), shed the short days one at a time, the same day the
    # loop above would drop, and give each one's share of the pool to the long run, up to §PRO9's
    # ceiling. The shape cap is read again from the longer long run, and the shedding stops once a short
    # day at that cap publishes RUN_MIN_KM. With no short day left the long run takes the whole easy
    # budget, held at the ceiling by `long_only_cap_tr` below, as in §JR's collapse. Taper weeks are
    # exempt (`min_tr` is 0 there).
    # A short day that survives is larger than the stub it replaces, and the long run is longer, so the
    # lay can lift §H1's in-week peak where the stubs fitted under it. The governor's search assumes a
    # larger charge is always harder to fit (SH-150), so a lay that breaches at one charge can cut a week
    # that fits at a larger one. So when a short day survives, `jr_note` gets `shed_alt`, and `jr_shed`
    # lays the week with every short day shed (the long run alone, the lightest shape); `_jr_try` lays
    # it after the other shapes breach.
    if (min_tr > 0 and n_short > 0 and _shape_at_ceiling is not None and not _floor_raised
            and long_idx in easy_slots
            and _short_pub_km(cap_short_trimp, easy_pace_sec, cap_short_trimp) < RUN_MIN_KM - 1e-9
            and _short_pub_km(_shape_at_ceiling, easy_pace_sec, _shape_at_ceiling) >= RUN_MIN_KM - 1e-9):
        if jr_shed:
            easy_slots, n_short = [long_idx], 0
        _w_ceil = (max(0.0, long_km_cap - mp_km) * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN) / easy_budget
        while (n_short > 0
               and _short_pub_km(cap_short_trimp, easy_pace_sec, cap_short_trimp) < RUN_MIN_KM - 1e-9):
            _share = (1 - long_w) / n_short
            easy_slots.remove(max((i for i in easy_slots if i != long_idx), key=lambda i: days[i]))
            n_short -= 1
            if long_w + _share >= _w_ceil - 1e-12:
                long_step_capped = True
            long_w = min(long_w + _share, _w_ceil)
            _long_km_laid = (easy_budget * long_w / EASY_TRIMP_PER_MIN) * 60.0 / easy_pace_sec + mp_km
            cap_short_trimp = min(_pro9_short_trimp, LONG_RUN_EASY_FRAC * _long_km_laid * easy_pace_sec
                                  / 60.0 * EASY_TRIMP_PER_MIN)
        if n_short and jr_note is not None:
            jr_note["shed_alt"] = True
    if easy_budget <= 1e-9:
        easy_slots, n_short = [], 0
    elif long_idx in easy_slots and n_short == 0 and easy_budget < min_tr:
        easy_slots = []
    # §PRO9 (§PRO15 follow-on) — the cap is a PROMISE about the single longest run, so it has to
    # survive the §JR collapse too. The share-based clip above requires n_short > 0; once shedding
    # leaves the long slot alone it takes the WHOLE easy budget (`long_w if n_short else 1.0`) and
    # nothing was watching the cap. Latent before §PRO15 (a collapse needed a crushed budget); the
    # aim raises the long share, so shedding — and this path — became reachable on a normal week.
    long_only_cap_tr = None
    if long_km_cap and n_short == 0 and long_idx in easy_slots:
        long_only_cap_tr = max(0.0, long_km_cap - mp_km) * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN
        if long_only_cap_tr < easy_budget:
            long_step_capped = True
    _race_shed = False                                                   # §LRDIST — caution laid less
    if _race_cap_km is not None:                                         # §LRDIST — caution
        _race_long_tr = max(0.0, _race_cap_km - mp_km) * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN
        if n_short == 0 and long_idx in easy_slots:
            if _race_long_tr < easy_budget:
                long_only_cap_tr, _race_held, _race_shed = _race_long_tr, True, True
        # An easy run may not pass the limit either, held long run or not: the limit is on any single
        # run. There is nowhere to move what the easy runs lose: §PRO21's floor keeps the long run the
        # week's longest up to its share ceiling, so when an easy run reaches the limit the long run
        # already sits at the limit or at that ceiling. Caution adds no run day, so the surplus is shed
        # and the week says how much (`limit_shed_km`), never a silent lighter week.
        cap_short_trimp = min(_lr_km * easy_pace_sec / 60.0, _lr_min) * EASY_TRIMP_PER_MIN
        if n_short > 0 and easy_budget > 0 and easy_budget * (1 - long_w) > n_short * cap_short_trimp + 1e-9:
            _race_shed = True
    # SH-142 — THE CONSERVATIVE REGIME UNDER A CEILING. Everything above that keeps a capped week from
    # squeezing its load onto fewer days (the shape cap, the spread, the shed) hangs off `long_km_cap`,
    # which only the assertive regime has. Without it the charge went whole onto the fewer short days:
    # the long run, held to its share ceiling, came out shorter than an easy run on 16 of 17 caution
    # weeks at 3 runs (golden caution, measured by the second-model refutation), with no flag, in the
    # regime a medical hold or a stop symptom puts the athlete in. On a caution week at the ceiling the
    # short runs are held to the shape cap (LONG_RUN_EASY_FRAC of the long run laid), and what they cannot
    # hold sheds and says so, as on an assertive week. A separate cap, applied after §LRDIST's in the
    # lay below, so a race's limit keeps its own `_short_held` reading. No ceiling ⇒ never set.
    _caution_cap_tr = None
    if (not long_km_cap and n_short > 0 and easy_budget > 0 and _cap_bind
            and long_idx in easy_slots):
        _long_km_c = (easy_budget * long_w / EASY_TRIMP_PER_MIN) * 60.0 / easy_pace_sec + mp_km
        _caution_cap_tr = LONG_RUN_EASY_FRAC * _long_km_c * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN
        if _caution_cap_tr <= 0:
            _caution_cap_tr = None
        elif easy_budget * (1 - long_w) > n_short * _caution_cap_tr + 1e-9:
            _gate_blocked = _cap_blocked = True
    # §PRO24 — the short easies take LADDER shares of their budget instead of 1/n_short each.
    # Computed HERE, after §JR has finished shedding, so the ladder is laid over the slots that
    # actually survive (`easy_slots` and `n_short` are kept in step by the shed loop above).
    # Sums to 1 by construction ⇒ the week's total is identical to the uniform split; this moves
    # km BETWEEN days and never into or out of the week.
    # ⚠ OPT-IN, DEFAULT OFF, AND ONLY EVER ON AN ASSERTIVE FULL WEEK — the §PRO8 template.
    #   · not the §6o REMAINDER. A ladder is a property of a WEEK, and the remainder is not one — it is
    #     whatever days are left after today (Sat+Sun on my 2026-08-07 regen). §PRO15 states the same
    #     principle two screens up: "the remainder is not the week".
    #   · not CAUTION. Every other lever in this function is assertive-only for the same reason, and
    #     the caution baseline is the byte-identity guard the whole accelerator is measured against.
    #     Reaching caution ALSO broke it in a way worth recording: caution has no `long_km_cap`, so it
    #     had no `cap_short_trimp` either (§LRDIST now sets one on a shorter race's week, the race's
    #     limit, not the long run's size) — nothing clamped the shorts — and the ladder's head rose
    #     ABOVE the long run on four base weeks, re-opening the exact defect §PRO21 exists to prevent
    #     (det/long-run-identity + det/building-load-integrity both caught it).
    # Default OFF so every det that calls this directly keeps its pre-§PRO24 output, and the flag is
    # passed explicitly rather than inferred from `long_km_aim`/`long_km_cap` so a future caller can't
    # switch the shape on or off as a side effect of threading an unrelated argument — and so the
    # "non-binding cap ≡ no cap" identity in det/long-run-step keeps meaning what it says.
    _short_slots = [i for i in easy_slots if i != long_idx] if ladder else []
    # ⚠⚠ THE RUNGS ARE ORDERED BY DISTANCE FROM THE NEAREST LONG RUN — *NOT* BY CALENDAR ORDER.
    # MEASURED on 161 of my own weeks (≥4 runs, easy km ÷ the week's mean easy km):
    #   · by SIZE RANK        1.426 / 1.225 / 1.044 / 0.925 / 0.818 / 0.704 → R² = 0.545
    #   · by calendar weekday 1.038 / 1.112 / 0.949 / 1.034 / 1.005 / 0.965 → R² = 0.054
    # The ladder is REAL and strong; its supposed calendar DIRECTION is not there at all. The first
    # cut of this feature laid the rungs in calendar order — unsupported by the data, and it pointed
    # the heavy end at MONDAY, the single day the §H1 peak-ACWR brake pins (the seed ATL is highest on
    # day 1 and decays all week). That cost my 2026-08-03 week 39.0 → 32.7 km of INTENT, and because
    # §6o's remainder is `intent − already run`, all 6.3 km came out of the one day left: the Sunday
    # long run collapsed 10.0 → 3.7 km and was relabelled a shakeout. A shape rule silently taking a
    # LOAD decision — measured, not reasoned.
    # So the magnitudes come from the athlete's data and the ORDER comes from doctrine, which the athlete's data does at
    # least not contradict — the one calendar bucket that separates is the day AFTER the long run
    # (0.929 ± 0.031 vs 1.086 ± 0.037 two days out, ~3σ), i.e. the classic recovery day. Rung 0 (the
    # longest easy) therefore goes to the day FURTHEST from any long run, and the short rungs fall
    # either side of it: the day after last week's long run, and the day before this week's — which is
    # the pre-long freshness principle §JR already applies when it sheds a day. Deterministic tie-break
    # on the calendar so the lay is reproducible.
    # ABSOLUTE distance on both sides: §PRO9's spread appends free days to `days`, and on an §AV-shifted
    # week the long slot is not always the last calendar day — a day landing AFTER it must read as
    # 1 day from a long run, not −1 (which would sort it to the HEAD of the ladder, the exact opposite
    # of the recovery principle).
    # The order and the shares live in _ladder_rungs and _ladder_shares (SH-122).
    _short_slots = _ladder_rungs(days, long_idx, _short_slots)
    _pool = easy_budget * (1 - long_w)

    def _ladder_w(slots):
        w = dict(zip(slots, _ladder_shares(len(slots))))
        # ⚠⚠ THE LADDER MUST NOT SPILL VOLUME THROUGH §PRO9'S PER-DAY CLAMP. A uniform split either cleared
        # `cap_short_trimp` on every short day or on none; a ladder puts its HEAD above the clamp first —
        # and the clamp is a `min()` that DROPS the excess on the floor. Before this guard a laid week
        # lost km and its long run, because the clipped head was never given back. WATER-FILL instead: peg the breaching days at the cap and redistribute their surplus
        # across the rest, repeating until nothing breaches (redistribution can push a survivor over too).
        if cap_short_trimp is not None and slots and _pool > 0:
            _cap_w, _free = cap_short_trimp / _pool, set(w)
            for _ in range(len(w) + 1):
                _over = [s for s in _free if w[s] > _cap_w + 1e-12]
                if not _over:
                    break
                _spill = sum(w[s] - _cap_w for s in _over)
                for s in _over:
                    w[s] = _cap_w
                    _free.discard(s)
                _room = sum(w[s] for s in _free)
                if not _free or _room <= 0:
                    break                       # every day is at the cap — the week genuinely cannot
                for s in _free:                 # hold it, and §PRO9's ceiling outranks the shape
                    w[s] += _spill * w[s] / _room
        return w
    short_w = _ladder_w(_short_slots)
    # SH-122 — the floor, rung by rung. §JR's mean test above guarantees the pool holds every short day
    # at the floor, but the ladder's bottom rungs sit under the mean, so a rung can still publish under
    # RUN_MIN_KM. The step reads the shares the lay will use (after the water-fill) through the lay's own
    # rounding and its minute step under the cap (`_short_pub_km`), so a week whose runs all publish at
    # RUN_MIN_KM or more is laid as before. For a rung that would publish under it:
    #   · if it is the week's FIRST short day (on the usual layout the day after last week's long run),
    #     the day rests and the ladder is laid again over the days left, but only when those days can
    #     take its share without passing §PRO9's cap, so the week's load is kept;
    #   · otherwise every rung under the least TRIMP that publishes RUN_MIN_KM is lifted to it and the
    #     other rungs give up the same fraction of their excess over it, which keeps the ladder's order
    #     and the week's total.
    # Neither shape is right for every week. Resting the first day takes load off the start of the
    # week, but its share moves to the days after it; when that lifts §H1's in-week peak over the hard
    # cap, the governor cuts the week, at worst to the long run alone. This lay cannot see the peak, so
    # it lays the rest shape and says so in `jr_note`, and lays the lift shape when `jr_lift` asks;
    # `_max_week_trimp` and `_lay_within_ceiling` judge both and keep the one that passes.
    # When a short day held AT the cap cannot publish RUN_MIN_KM (the cap's whole minutes fall under it:
    # §PRO9's ceiling or a race's limit is that low; under a low ceiling the shape cap gave way above, and
    # on a thin week whose ceiling is higher §JR shed the short days into the long run), no short day can
    # meet the floor, and the step leaves that week as it was.
    # SH-122 — on a week whose cap was raised to the floor every short day sits at about RUN_MIN_KM, so
    # the governor's search cannot shorten the week's first easy run when §H1's in-week peak binds on
    # it: the run is either at the floor or gone, and the search used to fall back to the long run
    # alone. The alternative shape rests the first short day (its share goes to the other short days,
    # up to the cap; with no other short day the long run takes the budget up to §PRO9's ceiling, as
    # in §JR's collapse); `_jr_try` lays it after the other shapes breach.
    if _floor_raised and short_w:
        if jr_rest:
            _first = min(short_w, key=lambda s: days[s])
            easy_slots.remove(_first)
            n_short -= 1
            _short_slots = [s for s in _short_slots if s != _first]
            short_w = _ladder_w(_short_slots)
            if n_short == 0 and long_idx in easy_slots:
                long_only_cap_tr = max(0.0, long_km_cap - mp_km) * easy_pace_sec / 60.0 * EASY_TRIMP_PER_MIN
                if long_only_cap_tr < easy_budget:
                    long_step_capped = True
        elif jr_note is not None:
            jr_note["rest_alt"] = True
    _pub_tr = 0.0 if _is_taper(wk) else _run_pub_trimp(easy_pace_sec)
    if short_w and _pool > 0 and _pub_tr > 0 and (
            cap_short_trimp is None
            or _short_pub_km(cap_short_trimp, easy_pace_sec, cap_short_trimp) >= RUN_MIN_KM - 1e-9):
        def _short_of(s):
            return _short_pub_km(_pool * short_w[s], easy_pace_sec, cap_short_trimp) < RUN_MIN_KM - 1e-9
        while any(_short_of(s) for s in short_w):
            _first = min(short_w, key=lambda s: days[s])
            _left = len(short_w) - 1
            if not jr_lift and _short_of(_first) and _left > 0 \
                    and (cap_short_trimp is None or _pool <= _left * cap_short_trimp + 1e-9):
                easy_slots.remove(_first)
                n_short -= 1
                _short_slots = [s for s in _short_slots if s != _first]
                short_w = _ladder_w(_short_slots)
                if jr_note is not None:
                    jr_note["rest"] = True
                continue
            _floor_w = _pub_tr / _pool    # a cap a hair under it clamps the lift to the cap, which the
            #                               gate above has shown publishes RUN_MIN_KM
            _low = {s for s in short_w if short_w[s] < _floor_w}
            _deficit = sum(_floor_w - short_w[s] for s in _low)
            _excess = sum(short_w[s] - _floor_w for s in short_w if s not in _low)
            if _excess > 0:
                _keep = max(0.0, 1.0 - _deficit / _excess)
                for s in short_w:
                    short_w[s] = _floor_w if s in _low else _floor_w + (short_w[s] - _floor_w) * _keep
            break
    # strides land on the freshest-legs day: the short easy slot furthest (max-min day distance)
    # from every heavy session — this week's long run, each quality day, and last week's long one
    # slot back. The old rule ("the first easy run, as in the re-base") predates base-week quality
    # and put a neuromuscular sprint stimulus on the classic recovery day, sandwiching the week's
    # three hardest stimuli back-to-back-to-back: Sun long → Mon strides → Tue intervals (the athlete's
    # 2026-08-19 ask — "an increased strain on my legs… three in-a-row"; strain, not stimulus).
    # It is the same principle §PRO24's ladder measured on my own corpus — the day after a long
    # run runs LIGHT (0.929 ± 0.031 vs 1.086 two days out) — and §JR's pre-long freshness shed.
    # Ties break to the LATER day (further from last week's long). On the standard 6-run base week
    # this lands Thursday; every phase moves with the same rule (a shape rule, not a load lever —
    # deliberately NOT caution-byte-identical, weekly km untouched).
    strides_slot = None
    _s_cand = [i for i in easy_slots if i != long_idx]
    if _s_cand:
        _heavy = [days[s] for s in q_by_slot] + [days[long_idx], days[long_idx] - 7]
        strides_slot = max(_s_cand,
                           key=lambda i: (min(abs(days[i] - h) for h in _heavy), days[i]))
    _lim_km = long_km_cap if long_max_bound else _race_cap_km     # §LRDIST — the limit the MP lay steps down to
    # §LRDIST — on a shorter race's week the MP lay steps down to the race's own limit even when another
    # cap sized the run (§PRO9's step a hair under it: 19.97 published 20.1 past a 20 km limit). A
    # marathon week keeps the old rule, byte-identical. The held flag tolerates one easy minute in km and
    # the 0.1 km roundings: the lay moves in whole minutes, so a held run can sit that far under the
    # limit (0.3 km at 5:00/km, measured; a marathon week keeps its 0.15).
    _mp_lim = _lim_km if (long_max_bound or _race_held) else (_lr_km if _race_lim else None)
    _mp_lim = min((lim for lim in (_mp_lim, long_km_cap) if lim is not None), default=None)
    _held_tol = 60.0 / easy_pace_sec + 0.15 if _race_lim else 0.15
    for i in easy_slots:
        is_long = (i == long_idx)
        if is_long:
            tr = round(easy_budget * (long_w if n_short else 1.0), 1)
            if long_only_cap_tr is not None:             # §PRO9 — hold the ceiling on a collapsed week
                tr = min(tr, round(long_only_cap_tr, 1))
            if _sh_long_min is not None and round(tr / EASY_TRIMP_PER_MIN) > _sh_long_min:   # SH-142 —
                _cap_cut_tr += tr - _sh_long_min * EASY_TRIMP_PER_MIN                # the shadow's long run
                tr = round(_sh_long_min * EASY_TRIMP_PER_MIN, 1)
        _short_held = False                              # §LRDIST — caution: the race's limit cut this easy run
        if not is_long:
            tr = round(easy_budget * (1 - long_w) * short_w.get(i, 1.0 / n_short), 1) if n_short else 0.0
            if cap_short_trimp is not None:              # §PRO9 — a short easy may never exceed the cap
                # cut, or pegged exactly at the limit by the ladder's water-fill: either way the limit holds it
                _short_held = _race_cap_km is not None and tr >= round(cap_short_trimp, 1) - 1e-9
                tr = min(tr, round(cap_short_trimp, 1))
            if _caution_cap_tr is not None and tr > round(_caution_cap_tr, 1):   # SH-142 — caution at the
                _cap_cut_tr += tr - round(_caution_cap_tr, 1)                     # ceiling: the shape cap
                tr = round(_caution_cap_tr, 1)
            if _sh_easy_min is not None and round(tr / EASY_TRIMP_PER_MIN) > _sh_easy_min:   # SH-142 —
                _cap_cut_tr += tr - _sh_easy_min * EASY_TRIMP_PER_MIN                # the shadow's easy run
                tr = round(_sh_easy_min * EASY_TRIMP_PER_MIN, 1)
        date = (start_monday + timedelta(days=days[i])).isoformat()
        if is_long and long_q:                          # marathon-pace finish on the long run
            sess = _build_long_mp(date, tr, mp_work, long_q, zones, easy_pace_sec)
            # §LRMAX — the MP lay rounds its base to whole minutes and its km from two paces, so it can
            # publish 0.1 km or a minute past the limit that sized it; step the base down a minute at a
            # time until the published run holds the limit, as §PRO21 does for the easy long run below.
            # SH-119 — the +10% step (§PRO9) is held here too, on every lay; the base steps down one
            # whole minute at a time (re-rounding TRIMP could skip one).
            base_min = sess["reps"][0]["minutes"]
            while (_mp_lim is not None and base_min > 1
                   and (sess["km"] > _mp_lim + 1e-9 or sess["minutes"] > _lr_min)):
                tr = round((base_min - 1) * EASY_TRIMP_PER_MIN, 1)
                sess = _build_long_mp(date, tr, mp_work, long_q, zones, easy_pace_sec)
                base_min = sess["reps"][0]["minutes"]
            _held = long_step_capped or _race_held or (long_max_bound and _at_long_max(sess, long_km_cap, _lr_min,
                                                                                         _held_tol))
            if _held:                                   # §PRO9 / §LRMAX / §LRDIST — tell the truth about the cap
                _mx = long_max_bound or _race_held
                sess["note"] += _long_cap_note(_mx, wk)
                sess["long_max_capped" if _mx else "long_step_capped"] = True
            sessions.append(sess)
            day_trimps[date] = day_trimps.get(date, 0.0) + sess["trimp"]
            continue
        mins = round(tr / EASY_TRIMP_PER_MIN)
        km = round(mins * 60 / easy_pace_sec, 1)
        # §PRO21 — the §PRO9 clip is enforced in TRIMP, but the session is published in km after TWO
        # roundings (TRIMP → whole minutes → km to 0.1), and rounding up through both can land the long
        # run just ABOVE the very cap that clipped it. Latent since §PRO9: the overshoot needs the
        # cap's km to sit near a minute boundary, which no fixture happened to hit — found by scanning
        # my own block after §PRO21 shifted the ladder (2026-09-07: cap 16.7, laid 16.8, and
        # det/long-run-step green throughout, because it never constructed the case). The published
        # number is what the athlete runs and what seeds the next week's baseline, so the promise has to hold
        # on the PUBLISHED value: step whole minutes off until it does. (`mp_km` is 0 on this path —
        # the MP long run returns above — so the cap needs no MP allowance here.) `tr` is re-derived
        # from the minutes actually prescribed: mins is the rounded inverse of tr, so leaving tr
        # behind would publish a session whose load did not match its own duration.
        # §REST — the SAME rounding bites a short sitting AT its binding cap, and the §REST hold
        # puts one there on every gated week: 15.9 km of TRIMP is 79.5 minutes, which rounds to 80
        # and publishes 16.0 — over the shape cap that keeps the long run distinct (det/easy-ladder),
        # or over the +10% ceiling itself when that is the binding one (det/long-run-identity's
        # sweep: pace 330, cap 8.1, published 8.2). Each slot steps down against ITS OWN cap — the
        # long slot against long_km_cap, a short against whatever cap_short_trimp is (the §PRO9
        # ceiling, the shape cap, or the §PRO21 relaxed value — never above the ceiling by build).
        _guard_km = ((long_km_cap or _race_cap_km) if is_long else
                     (cap_short_trimp / EASY_TRIMP_PER_MIN * 60.0 / easy_pace_sec
                      if cap_short_trimp is not None else None))
        if _guard_km:
            while mins > 0 and km > _guard_km + 1e-9:
                mins -= 1
                km = round(mins * 60 / easy_pace_sec, 1)
                tr = round(mins * EASY_TRIMP_PER_MIN, 1)
        note = "long easy run" if is_long else "easy run"
        carries_strides = bool(wk["strides"]) and not is_long and i == strides_slot
        if carries_strides:
            note += f" + {wk['strides']}×4–6 strides"
        _held = is_long and (long_step_capped or _race_held
                             or (long_max_bound and _at_long_max({"km": km, "minutes": mins},
                                                                 long_km_cap, _lr_min, _held_tol)))
        if _held or _short_held:                        # §PRO9 / §LRMAX / §LRDIST
            note += _long_cap_note(long_max_bound or _race_held or _short_held, wk)
        sess = {"date": date, "kind": "long" if is_long else "easy",
                "km": km, "minutes": mins, "trimp": tr,
                "pace_zone": f"{fmt_pace(easy_pace_sec)}/km easy", "note": note}
        if carries_strides:   # structured, so the UI can pin the strides to THIS run's line
            sess["strides"] = wk["strides"]
        if is_long and zones:                           # §T2 — the building-phase long run builds economy
            sess["component"] = COMPONENT_BY_KIND["long"]   # (mileage is the economy lever; re-base untagged)
        if _held:
            sess["long_max_capped" if (long_max_bound or _race_held) else "long_step_capped"] = True
        elif _short_held:
            sess["long_max_capped"] = True              # caution has no limits row; the run says it itself
        sessions.append(sess)
        day_trimps[date] = day_trimps.get(date, 0.0) + tr
    # §ROT — the threshold run, last. Not in the governor's search (`carve=False`): the week is sized
    # without it, and the run then fits inside that week's eq ceiling or is not laid. A remainder lay
    # (`free_from`) carves only on the day the full lay carved (`carve_pin`), never a second day.
    if carve and carve_q and zones and (carve_pin is not None or free_from is None):
        _carve_spec = (dict(carve_q[0], _make_room=True)
                       if _cap_bind and str(wk.get("race_type") or "").lower() in ("10k", "5k")
                       else carve_q[0])
        sessions = _carve_threshold(_carve_spec, sessions, day_trimps, start_monday, week_trimp,
                                    days[long_idx], zones, easy_pace_sec, pin=carve_pin,
                                    eq_cap=carve_eq_cap, basis_trimp=carve_basis, max_min=carve_max_min,
                                    race_offs=carve_race_offs)
    # §REST — the spacing gate refused a day this week wanted: mark it so the week card can say the
    # spacing was held out loud (never a silent lighter week). The marker rides the last session —
    # placement is irrelevant, it is a week-level fact.
    # §REST2 — and SAY HOW MUCH. §REST's own comment promised a `rest_shed_km`; the field was never
    # written, so the only surface a held week had was a boolean, and the SIZE of what the spacing
    # cost was invisible everywhere — which is why §REST's shed (up to 18 km on a 54 km week, once
    # the re-lay above was unreachable) went unmeasured for a release. The charge the week could not
    # hold, in the km the athlete reads.
    # ⭐ And the number decides whether the flag is raised at all. `_gate_blocked` says the picker
    # ran out of legal days; it does NOT say the week lost anything — the shorts routinely still
    # carry the budget, and the marker then fired on three weeks of my live plan that shed 0.0 km
    # ("held to rest days" on a week that held everything). A flag whose whole content is "this week
    # is honestly lighter" must not appear on a week that isn't. It also sharpens the governor: the
    # HELD bound reads this marker, so it now evaluates exactly when the lay really stops absorbing.
    if _cap_cut_tr > 0:                                # SH-142 — the ceiling's own limits held the week back
        _gate_blocked = _cap_blocked = True
    if _gate_blocked and sessions:
        _per_km = (easy_pace_sec / 60.0) * EASY_TRIMP_PER_MIN   # the easy-equivalent km, as §PRO13's
        _shed_km = round(max(0.0, week_trimp - sum(day_trimps.values())) / _per_km, 1)
        if _cap_blocked and _race_shed:
            # SH-142 — caution toward a shorter race: §LRDIST's limit and the ceiling's limits cut the same
            # runs, and each chip read the whole shed, so the card showed it twice (second refutation).
            # The ceiling's chip carries what its own limits cut; the race's chip the rest.
            _shed_km = round(min(_shed_km, _cap_cut_tr / _per_km), 1)
        if _shed_km >= REST_SHED_MIN_KM:
            sessions[-1]["rest_gated"] = True
            sessions[-1]["rest_shed_km"] = _shed_km
            if _cap_blocked:                           # SH-142 — the reason is the ceiling, not spacing
                sessions[-1]["cap_held"] = True
    # §LRDIST — caution: the runs reached the race's long-run limit (the long run that or its share
    # ceiling) and no day is added, so the week lays less than its charge. Say how much, in the km the
    # athlete reads, as §REST2 does.
    if _race_shed and sessions:
        _per_km = (easy_pace_sec / 60.0) * EASY_TRIMP_PER_MIN
        _shed_km = round(max(0.0, week_trimp - sum(day_trimps.values())) / _per_km, 1)
        if _cap_blocked:                               # SH-142 — less what the ceiling's chip carries
            _shed_km = round(max(0.0, _shed_km - (sessions[-1].get("rest_shed_km") or 0.0)), 1)
        if _shed_km >= REST_SHED_MIN_KM:
            sessions[-1]["limit_shed_km"] = _shed_km
    sessions.sort(key=lambda x: x["date"])
    return sessions, day_trimps


def _project_week(ctl, atl, week_start, day_trimps, roll_from=None, actual_floor=None,
                  peak_plannable_only=False, lived_trimps=None):
    """Roll the projector across one full week (Mon–Sun). Returns
    (end_ctl, end_atl, eow_acwr, peak_acwr). The PRIMARY governor bound is END-OF-WEEK ACWR
    against the SOFT cap — the settled weekly state, the natural planning cadence — and normal
    long-run-day daily transients (~1.0) are deliberately tolerated. The governor ALSO bounds the
    in-week PEAK against the HARD cap (§H1): that only ever binds at low CTL, where a quality
    session's fixed TRIMP floor makes the mid-week transient pathological (~1.5–1.6); it never
    touches normal-CTL weeks, so the EOW-only soft bound above stands for the common case.
    project_forward only spans to the last planned day, so we extend rest days to Sunday.
    `roll_from` (default = week_start) is where the roll BEGINS: for a partially-elapsed week (§6o)
    pass `today` and seed (ctl, atl) with the §PRO20 end-of-yesterday state — the elapsed days' load is
    already in that seed, so we project only today-onward `day_trimps`, never double-counting them.

    §PRO20b — `actual_floor` ({date: TRIMP}, default None ⇒ byte-identical) raises a day's projected
    load to what was ACTUALLY recorded on it. It exists for one day: TODAY. §PRO20 stops the seed at
    end-of-yesterday, so today's load reaches the projection only through today's PRESCRIPTION — and
    once I have already run, the prescription is moot (on 2026-07-30 it was a rest day, 0 TRIMP,
    against a real 93). Under-reading today's load makes the rest of the week look freer than it is,
    the same direction as the §PRO20 defect. A FLOOR, not a replacement: it can only ever RAISE
    projected load, so it can only ever tighten the governor, and it is unioned in (a day the plan
    left out entirely still gets charged).

    §H1b — `peak_plannable_only` (default False ⇒ byte-identical) drops from the PEAK the days whose
    load is FIXED BY `actual_floor` — the days the caller cannot change. It exists because a
    constraint evaluated on a day that is not a decision variable is not a constraint, it is a veto:
    on 2026-08-27 an evening run took the day's ACWR to 1.338, `_max_week_trimp` searched a week whose
    peak was that same 1.339 at EVERY candidate budget (measured at 300/150/80/40/20/10/5/1 and 0),
    rejected all of them, returned 0.0, and the straddle remainder was laid EMPTY — Saturday's 11.4 km
    and Sunday's 13.5 km deleted from a week the governor's own numbers cleared at 1.240, under the
    SOFT cap. §REST2's shape exactly: a gate that cannot pass sheds volume silently.
    A day is dropped only where the floor BINDS (actual ≥ laid). Where the plan still wants MORE of a
    day than the athlete has run, the surplus IS the search variable and the day stays under the cap.
    Nothing else moves: every plannable day is still bounded by §H1, and today's real load still
    reaches those days through the curve — the spike propagates, it just stops voting on itself.
    DISPLAY keeps the raw peak (the card must say 1.339), so only `_max_week_trimp` passes this.

    §WKMEAN (0.68.2) — `lived_trimps` (default None ⇒ byte-identical) is {date: TRIMP} for the week's
    days BEFORE `roll_from`. When given, the shape-neutral means (`flat`, `m_ctl`) span the WHOLE week:
    the lived days' end-of-day states are read back from the seed with `_ewma_unstep` and prepended to
    the rolled curve for the means ONLY. `eow`, the peak and the end state stay on the rolled part."""
    from datetime import timedelta
    end = _date(week_start) + timedelta(days=6)
    start_iso = roll_from or week_start                 # where the roll begins (today for a partial week)
    pinned = set()                                      # §H1b — days the floor FIXES (see the docstring)
    if actual_floor:
        day_trimps = dict(day_trimps or {})
        for _d, _t in actual_floor.items():
            if start_iso <= _d <= end.isoformat():      # only inside the rolled span
                if (_t or 0.0) >= day_trimps.get(_d, 0.0):
                    pinned.add(_d)                      # the floor BINDS ⇒ invariant in the search
                day_trimps[_d] = max(day_trimps.get(_d, 0.0), _t or 0.0)
    curve = project_forward(day_trimps, ctl, atl, start_iso) if day_trimps else []
    last = max(_date(d) for d in day_trimps) if day_trimps else _date(start_iso) - timedelta(days=1)
    cc, aa = (curve[-1]["ctl"], curve[-1]["atl"]) if curve else (ctl, atl)
    cur = last + timedelta(days=1)
    while cur <= end:  # carry rest days to week's end
        cc = _ewma_step(cc, 0.0, TAU_CTL); aa = _ewma_step(aa, 0.0, TAU_ATL)
        curve.append({"date": cur.isoformat(), "trimp": 0.0, "ctl": round(cc, 2),
                      "atl": round(aa, 2), "tsb": round(cc - aa, 2),
                      "acwr": round(aa / cc, 3) if cc else None})
        cur += timedelta(days=1)
    # §H1b — the peak bounds the days the caller can still place. `pinned` is empty unless a caller
    # both passes `actual_floor` AND asks for the plannable reading, so every other path is untouched.
    peak = max((p["acwr"] for p in curve
                if p["acwr"] and not (peak_plannable_only and p["date"] in pinned)), default=None)
    eow = curve[-1]["acwr"] if curve else None
    # §PRO16 — the SHAPE-NEUTRAL acute:chronic reading. `eow` samples the ratio on the LAST day of
    # the week, which is the long-run day — the single biggest session there is. That placement alone
    # moves the reading: at an identical, perfectly flat weekly load, the settled EOW ratio reads
    # 1.161 with the long run on Sunday, 0.974 with the same run moved to Tuesday, 1.000 spread
    # evenly, and 1.507 for a 3-run week built around one big long run. None of that is training
    # stress; it is where in the week we happen to look. Judging a 1.25 ceiling against a reading
    # carrying a structural +16% leaves ~12% of real headroom for progression instead of ~30%, and
    # the long run — being the spike that inflates the reading — ends up taxing itself.
    # Comparing the week's MEAN acute load to its MEAN chronic load removes the sampling artefact
    # exactly: at steady state both means equal the mean daily load, so every shape above reads
    # 1.000, while a genuine 8%/wk ramp still reads 1.18. It measures the CHANGE in load, which is
    # what an acute:chronic ratio was always meant to measure.
    # §WKMEAN (0.68.2) — ON A STRADDLING WEEK THE MEAN SPANS THE WHOLE WEEK, NOT THE DAYS LEFT. The
    # roll begins at `roll_from`, so `curve` holds only today-onward days, and a mean over it is a
    # mean over the REMAINDER: Saturday and Sunday on a Saturday regeneration, Sunday alone on a Sunday
    # one — the last-day sample this reading was written to replace, back in through the side door.
    # Measured on the 2026-09-12 plan (seed 79.0/92.0 end of Friday, lived 0/98/54/175/68/104): the
    # same week and the same runs laid a 14.0 km long run on Saturday night (remainder mean 1.25 at
    # 154 TRIMP) and an 11.5 km easy run on Sunday morning (Sunday alone reads 1.25 at 125.8), while
    # the whole week reads 1.145 at 154 and does not bind at all — the long-step and session ceilings
    # hold instead. `lived_trimps` ({date: TRIMP} for the days before `roll_from`) recovers those days'
    # end-of-day states by walking BACKWARD from the seed (the end-of-yesterday state) with
    # `_ewma_unstep`, and the means run over lived + rolled. Nothing else reads them: `eow`, the peak
    # and the end state stay on the rolled part exactly as before — a lived spike is not a decision
    # variable and must not re-veto the remainder (§H1b). None/empty ⇒ byte-identical.
    lived = []
    if lived_trimps:
        _cc, _aa = ctl, atl
        _d = _date(start_iso) - timedelta(days=1)
        while _d >= _date(week_start) and _cc > 0.0 and _aa >= 0.0:
            # A seed that cannot account for the lived loads (a cold start seeded below what yesterday's
            # run alone would leave) inverts to a negative state: the walk stops there, and the mean
            # spans the days the seed can vouch for. A consistent seed never trips this.
            _t = float(lived_trimps.get(_d.isoformat(), 0.0) or 0.0)
            lived.append({"date": _d.isoformat(), "trimp": round(_t, 1), "ctl": round(_cc, 2),
                          "atl": round(_aa, 2), "acwr": round(_aa / _cc, 3) if _cc else None})
            _cc = _ewma_unstep(_cc, _t, TAU_CTL); _aa = _ewma_unstep(_aa, _t, TAU_ATL)
            _d -= timedelta(days=1)
        lived.reverse()
    _span = lived + curve
    m_ctl = sum(p["ctl"] for p in _span) / len(_span) if _span else None
    m_atl = sum(p["atl"] for p in _span) / len(_span) if _span else None
    flat = round(m_atl / m_ctl, 3) if (m_ctl and m_atl is not None) else None
    # §SEED6 — the END STATE is what the next week chains from, so it is carried at full precision
    # (the curve above stays rounded to 2 decimals: eow, the peak and the means read it for display).
    # A Monday plan starts from the unrounded seed, so a 2-decimal hand-over moved sessions by 0.1 km.
    _ec, _ea = ctl, atl
    _dd = _date(start_iso)
    while _dd <= end:
        _t = day_trimps.get(_dd.isoformat(), 0.0) if day_trimps else 0.0
        _ec, _ea = _ewma_step(_ec, _t, TAU_CTL), _ewma_step(_ea, _t, TAU_ATL)
        _dd += timedelta(days=1)
    return _ec, _ea, eow, peak, flat, m_ctl


def _eow_soft(eow, eow_flat, m_ctl, endctl, endatl, shape_neutral, soft_ctl_floor):
    """THE SOFT TEST'S DECISION VARIABLE — the single number the weekly governor compares against the
    ride cap. Extracted (§PRO23) so the value a week PUBLISHES cannot drift from the value the search
    DECIDED on: it used to be inline in `_max_week_trimp` and nowhere else, which meant every reader —
    including det/regime-plan — had to RECONSTRUCT it from rounded published surfaces and could only
    approximate it. That approximation had a structural error, not a rounding one, and it cost a real
    debugging session: the det reconstructed the floored ratio with `proj_ctl` (END-of-week CTL) where
    the governor divides by `m_ctl` (the week's MEAN CTL). On a steep building week at low CTL those
    differ by ~5% — measured 44.1 vs 42.02 — so a week the governor had correctly held at 1.1496 under
    a 1.15 eased cap was read back as 1.206 and looked like a breach of §PRO5's brake. It was not.
    ⭐ THE LESSON: a governor that keeps its decision variable private forces its own tests to guess.

    §PRO16 — assertive judges the SHAPE-NEUTRAL reading (mean acute / mean chronic), because the
    last-day sample is the long-run day and carries a structural offset that is placement, not stress.
    §PRO8 — the chronic DENOMINATOR is floored at `soft_ctl_floor` so the settled-week ratio stops
    being hypersensitive at low CTL. Caution passes neither ⇒ it keeps the original expression, which
    is reproduced here verbatim (including reading the ROUNDED `eow`) so caution stays byte-identical."""
    if shape_neutral and eow_flat is not None and m_ctl:
        if soft_ctl_floor and m_ctl < soft_ctl_floor:
            return (eow_flat * m_ctl) / soft_ctl_floor
        return eow_flat
    out = eow
    if soft_ctl_floor and endctl is not None and endatl is not None and endctl < soft_ctl_floor:
        out = endatl / soft_ctl_floor
    return out


def _lay_breaches(ctl, atl, wk, start, sess, dt, cap, charge, roll_from=None, ramp_max=None,
                  soft_ctl_floor=None, prog_floor=None, shape_neutral=False, session_eq_cap=None,
                  week_eq_cap=None, long_km_cap=None, actual_floor=None, lived_trimps=None,
                  hard_cap=ACWR_HARD, week_km_cap=None, week_km_skip=(), race=None, race_floor=None,
                  race_pace=None):
    """`_max_week_trimp`'s acceptance test on one laid week (`sess`, `dt`, charged `charge`): True
    when the lay breaks a ceiling the search bounds by. Shared, so a lay the search never made
    (SH-103: the straddle's copy of Monday's days ahead) is judged by the same rule, not by the
    re-laid distribution a search would have bounded instead. The §REST held bound stays in the
    search: it judges the search's charge, not a lay.
    SH-72 — `week_km_cap` (default None ⇒ byte-identical) is the athlete's weekly distance limit, or
    what it has left for a part-run week's days ahead: a lay whose training km exceed it is refused.
    SH-69 — `race` (a tune-up, `_tuneup_kw`; default None ⇒ byte-identical) judges the lay a second
    time with the race laid in it (`_place_race`), see the block at the end."""
    _sess = sess
    # §PRO20b — the search must charge today's ACTUAL load, or the allowance it hands back is
    # bounded against a week the athlete has already partly outrun. Floor-only ⇒ it can only tighten.
    # §H1b — the PEAK is read over the days this search can still place. `actual_floor` charges
    # today's real load into the curve either way (it must — the rest of the week is bounded
    # against it), but a day already run cannot be a candidate, and a hard cap evaluated on one
    # is unsatisfiable: it rejects every budget, including zero, and deletes the remainder.
    endctl, endatl, eow, peak, eow_flat, m_ctl = _project_week(
        ctl, atl, start, dt, roll_from=roll_from, actual_floor=actual_floor,
        peak_plannable_only=True, lived_trimps=lived_trimps)   # §WKMEAN — the whole week's mean
    # §PRO16 — judge the SOFT test on the SHAPE-NEUTRAL reading (mean acute / mean chronic across
    # the week) instead of the last-day sample, which is the long-run day and carries a structural
    # offset of ~+16% that is placement, not stress. The PEAK test below is untouched and stays on
    # the raw per-day curve: guarding the in-week acute SPIKE is exactly what a per-day sample is
    # for, and it is the §H1 brake. Assertive-only ⇒ caution byte-identical.
    # §PRO8 — judge the SOFT test against a floored chronic denominator; the PEAK stays raw, so
    # the hard cap remains the genuine acute-spike ceiling.
    # The caution branch is TEXTUALLY the original expression, including reading the ROUNDED `eow`
    # rather than recomputing endatl/endctl: recomputing shifts the binary search by a last decimal
    # and caution stops being byte-identical (caught exactly that way — every trimp 0.1 low).
    eow_soft = _eow_soft(eow, eow_flat, m_ctl, endctl, endatl, shape_neutral, soft_ctl_floor)
    too_fast = ramp_max is not None and endctl is not None and endctl > ctl + ramp_max + 1e-9
    # §PRO10 — the soft test can't clip below the progression floor; peak/ramp always can
    soft_bad = eow_soft and eow_soft > cap and (prog_floor is None or charge > prog_floor)
    # §PRO17 — the BIOMECHANICAL bounds replace the per-day ACWR ceiling as the acute brake.
    # Injuries are biomechanical, not physiological (Davis); the per-day ratio was measuring where in
    # the week we sampled as much as what was run, and §49 showed it had become the volume governor
    # while the rescue it was supposed to trigger never fired. Two bounds, both on the damage axis:
    #   · per SESSION — no bout's eq_km may jump past SESSION_EQ_STEP × the trailing largest. This is
    #     the Aarhus finding (sharp longest-run jumps predicted injury; weekly-mileage jumps did not)
    #     generalised past the long run and expressed in damage rather than raw km.
    #   · per WEEK — the week's eq_km may not jump past the §3.1 ceiling. Without this a per-session
    #     rule is blind to five medium-hard days where nothing jumps but the week is a wall.
    # The per-day ACWR test is only STOOD DOWN where a biomechanical bound is actually in force: with
    # no trailing baseline (cold start) there is nothing to jump against, and something must still
    # bound the acute day. Caution never passes these ⇒ it keeps the old test ⇒ byte-identical.
    _bio_on = bool(session_eq_cap or week_eq_cap)
    _peak_governs = not (shape_neutral and _bio_on)
    _sess_eq = max((_bout_eq_km(x) for x in _sess), default=0.0)   # §AARHUS — sustained bouts
    _wk_eq = _week_eq_km(_sess)
    bio_bad = ((session_eq_cap and _sess_eq > session_eq_cap + 1e-9)
               or (week_eq_cap and _wk_eq > week_eq_cap + 1e-9))
    # §PRO23 — THE TWO CLOCKS. Weekly volume grew on the ACWR/CTL clock; the long run grew on the
    # Aarhus ladder (LONG_RUN_STEP_CAP × the trailing-window longest). NOTHING TIED THEM, so the
    # week could outrun the longest run that anchors it and the long run's SHARE — the one number
    # Daniels/Hansons actually prescribe — was whatever fell out. MEASURED on my 2026-08-07 plan:
    # base weeks at 20.9 / 22.1 / 22.7 / 23.6% against the 25% doctrine floor, every week pinned to
    # the ACWR ceiling. That is not a plan with a long run in it; it is a volume distribution that
    # happens to have a longest day — and because the ceiling is a RATIO of recent load, the week
    # was a feedback trace of the last fortnight rather than a prescription (two rest days tripled
    # it). §PRO21 treated the SYMPTOM — the long run reading the same as the easy days — with two
    # more governors, and bought the ratio by spending the surplus on a sixth running day. This is
    # the cause: the clocks, coupled.
    # ONE constraint, NO new constant: the week may not exceed what the ladder can anchor at
    # BASE_LONG_FRAC — the 0.25 the skeleton already targets (§PRO18, the Daniels/Hansons band).
    # ⚠⚠ BOUND ON `long_km_cap`, NEVER ON THE LAID LONG RUN. The laid long is a fixed SHARE of the
    # week, so long/week is constant in the search variable and a laid-long form bites only on a
    # rounding edge. The first cut did exactly that and DEADLOCKED — base froze at 44.3 km for four
    # straight weeks (ladder 12.3, laid long 11.2, 1.10 × 11.2 = 12.3 forever: a fixed point where
    # the long run never reaches its own cap so the cap can never rise). Found by measuring, not by
    # reading. `long_km_cap` is exogenous and advances +10%/wk off the long runs the block itself
    # lays, so bounding on IT makes the week grow WITH the long run instead of away from it.
    # Assertive-only for free — `long_km_cap` is None unless assertive (generate_block), so caution
    # never evaluates this ⇒ byte-identical, MEASURED (91 leaves, equal md5, 393.6 km), not argued.
    # Can only ever LOWER the allowance: a pure additional ceiling, the §PRO8 template.
    # ⚠ FLOORED AT THE SHAPE'S OWN INTENT. The coupling exists to stop the ASSERTIVE path riding the
    # ACWR ceiling FAR ABOVE the designed trajectory (the athlete's base weeks ran 2.2–2.9× their skeleton) —
    # it is not a licence to cut BELOW the design. Without this floor a low-volume fixture whose
    # ladder is small (a returning athlete: longest run 5 km ⇒ bound 22 km) has its whole block
    # crushed, and det/regime-plan caught exactly that: the assertive build peak fell to 28.2 km,
    # BELOW the caution baseline it is supposed to exceed. The floor costs nothing on my real plan
    # (every base week's bound sits far above its intent) and keeps the constraint a trimmer.
    _couple_km = max(long_km_cap / BASE_LONG_FRAC, (wk.get("km") or 0.0)) if long_km_cap else None
    shape_bad = (bool(long_km_cap) and BASE_LONG_FRAC > 0
                 and sum((x.get("km") or 0.0) for x in _sess) > _couple_km + 1e-9)
    bad = bool(soft_bad or bio_bad or shape_bad or (_peak_governs and peak and peak > hard_cap)
               or too_fast or _week_km_over(_sess, week_km_cap, week_km_skip))
    # SH-69 — A TUNE-UP'S WEEK IS JUDGED WITH THE RACE IN IT. `_place_race` lays the race after the
    # search, replacing its day's session, clearing the quality in its run-up and charging its real
    # load; when the race costs more than what it displaces, the week the search passed was not the week
    # published. On the seed fixture a 10k on a Friday the lay rested published a chronic gain of +9.4
    # CTL against the +5.0 ceiling, and a half on a Tuesday +10.3 with its peak ACWR at 1.62. So a lay
    # that passes is laid again with the race, and the tests that read the race's load judge that week
    # too: the soft ratio, the in-week peak, the chronic ramp and the §3.1 week eq_km. The search then
    # settles where the training around the race fits, and the published week is the week judged.
    # An ADDITIONAL ceiling, the §PRO8 template: the race-free tests above still apply, so it can only
    # lower an allowance. Three things keep the race from acting as a veto on the days the plan
    # controls (§H1b, §RACE):
    #   · the FLOOR (`race_floor`, `_tuneup_kw`): below it the race-in tests do not clip, as the soft
    #     test cannot clip below §PRO10's progression floor. A week whose race does not fit even at the
    #     floor is laid at the floor; its chronic, ratio and eq-km axes read the week with the race, so
    #     the one it went past reads over.
    #   · the race DAY does not vote on the peak: it is pinned the way `actual_floor` pins a day already
    #     run (`peak_plannable_only`), so its own spike, which no training can remove, is not a test. Its
    #     load still reaches every later day through the curve, and those days are held to the cap.
    #   · the bout tests stay on the training: the race is the goal, not a step, so the per-session
    #     eq_km step, the §PRO23 long-run coupling and SH-72's distance limit read the lay above.
    # The §H1/§H2/§3.1 rescue triggers read the race-free lay (see `generate_block`).
    if bad or race is None or (race_floor is not None and charge <= race_floor + 1e-9):
        return bad
    _rs, _rdt = _place_race(_sess, dt, race, start, easy_pace_sec=race_pace,
                            strides=_displaced_strides(wk, _sess))
    if _rs is _sess:                            # the race is not in this lay's week
        return False
    _rd = str(_race_in_week(race, start)["date"])[:10]
    _pin = dict(actual_floor or {})
    _pin[_rd] = max(_pin.get(_rd, 0.0) or 0.0, _rdt.get(_rd, 0.0))
    r_ctl, r_atl, r_eow, r_peak, r_flat, r_m = _project_week(
        ctl, atl, start, _rdt, roll_from=roll_from, actual_floor=_pin,
        peak_plannable_only=True, lived_trimps=lived_trimps)
    r_soft = _eow_soft(r_eow, r_flat, r_m, r_ctl, r_atl, shape_neutral, soft_ctl_floor)
    # …and when the soft reading is the LAST-DAY sample (caution) and that day is the race, the sample is
    # the race itself, which would veto its own week the way an unpinned peak would: the reading is
    # taken on the last day before the race instead, the days the training around it controls.
    if not (shape_neutral and r_flat is not None and r_m) and _race_last_sampled(race, start):
        _b = _reading_before(ctl, atl, roll_from or str(start)[:10], _rdt, _rd, actual_floor)
        r_soft = None if _b is None else _eow_soft(_b[0], None, None, _b[1], _b[2], False, soft_ctl_floor)
    return bool((r_soft and r_soft > cap and (prog_floor is None or charge > prog_floor))
                or (week_eq_cap and _week_eq_km(_rs) > week_eq_cap + 1e-9)
                or (_peak_governs and r_peak and r_peak > hard_cap)
                or (ramp_max is not None and r_ctl is not None and r_ctl > ctl + ramp_max + 1e-9))


def _lay_peak_day(start, dt, projection):
    """First plannable day over the hard ACWR ceiling, using the lay judge's projection."""
    from datetime import timedelta
    end = _date(start) + timedelta(days=6)
    roll_from = projection.get("roll_from") or start
    actual = projection.get("actual_floor") or {}
    loads = dict(dt)
    pinned = set()
    for d, value in actual.items():
        if roll_from <= d <= end.isoformat():
            if (value or 0.0) >= loads.get(d, 0.0):
                pinned.add(d)
            loads[d] = max(loads.get(d, 0.0), value or 0.0)
    curve = project_forward(loads, projection["ctl"], projection["atl"], roll_from) if loads else []
    last = max((_date(d) for d in loads), default=_date(roll_from) - timedelta(days=1))
    cc, aa = ((curve[-1]["ctl"], curve[-1]["atl"]) if curve
              else (projection["ctl"], projection["atl"]))
    cur = last + timedelta(days=1)
    while cur <= end:
        cc, aa = _ewma_step(cc, 0.0, TAU_CTL), _ewma_step(aa, 0.0, TAU_ATL)
        curve.append({"date": cur.isoformat(), "acwr": round(aa / cc, 3) if cc else None})
        cur += timedelta(days=1)
    return next((p["date"] for p in curve
                 if p["acwr"] and p["acwr"] > ACWR_HARD and p["date"] not in pinned), None)


def _move_lay_session(sessions, dt, source, target):
    session_i = next((i for i, s in enumerate(sessions) if s["date"] == source
                      and not (s.get("kind") or "").startswith("long")
                      and not _is_carved(s) and not s.get("race")), None)
    occupied = any(s["date"] == target and (s.get("km") or 0) > 0 and s.get("kind") != "rest"
                   for s in sessions)
    if session_i is None or occupied:
        return sessions, dt
    moved = [dict(s) for s in sessions]
    session = moved[session_i]
    session["moved_from"] = session.get("moved_from", source)
    session["date"] = target
    day_trimps = dict(dt)
    day_trimps[target] = day_trimps.pop(source, 0.0)
    return moved, day_trimps


def _lay_swap_peak(original, total, breaches, swap):
    sessions, dt = [dict(s) for s in original[0]], dict(original[1])
    judge = dict(swap["judge"])
    if _lay_breaches(sess=sessions, dt=dt, charge=total, hard_cap=math.inf, **judge):
        return None
    start = judge["start"]
    projection = {k: judge.get(k) for k in ("ctl", "atl", "roll_from", "actual_floor")}
    blocked = set(swap.get("av_blocked") or ())
    fixed = set(swap.get("fixed_days") or ())
    race_offs = set(swap.get("race_offsets") or ())
    prev_tail = swap.get("prev_tail") or 0
    free_from = swap.get("free_from")
    adjust = swap.get("adjust") or {}
    adjust_lo, adjust_hi = adjust.get("applies_from"), adjust.get("applies_until")
    rest_rank = set(day_preferences()[1])
    moves = []
    for _ in range(sum(1 for s in sessions if (s.get("km") or 0) > 0 and s.get("kind") != "rest")):
        if not breaches(sessions, dt, total):
            return sessions, dt, moves
        day = _lay_peak_day(start, dt, projection)
        victims = [s for s in sessions if s["date"] == day and (s.get("km") or 0) > 0
                   and not (s.get("kind") or "").startswith("long")
                   and not _is_carved(s) and not s.get("race")]
        if day is None or not victims or (adjust_lo and adjust_lo <= day <= adjust_hi):
            return None
        victim = victims[0]
        old_off = (_date(day) - _date(start)).days
        if old_off in race_offs:
            return None
        current = {(_date(s["date"]) - _date(start)).days for s in sessions
                   if (s.get("km") or 0) > 0 and s.get("kind") != "rest"}
        quality = victim.get("kind") in QUALITY_KINDS
        hard = [(_date(s["date"]) - _date(start)).days for s in sessions
                if s is not victim and ((s.get("kind") or "").startswith("long")
                                        or s.get("kind") in QUALITY_KINDS)]
        ceiling = _streak_ceiling(list(current | fixed))
        before_tail = _week_run_tail(sessions, start)
        later = range(old_off + 1, 7)
        candidate_offs = [off for off in later if off not in rest_rank] + \
                         [off for off in reversed(day_preferences()[1]) if off in later]
        candidates = []
        for off in candidate_offs:
            target = (_date(start) + timedelta(days=off)).isoformat()
            if (off in current or off in blocked or off in fixed
                    or any(r - TUNEUP_CLEAR_DAYS <= off <= r + 2 for r in race_offs)
                    or (free_from is not None and off < free_from)
                    or (adjust_lo and adjust_lo <= target <= adjust_hi)):
                continue
            days = sorted((current - {old_off}) | {off} | fixed
                          | {-(i + 1) for i in range(prev_tail)})
            if _max_streak(days) > ceiling:
                continue
            if quality and any(abs(off - other) < 2 for other in hard):
                continue
            trial = _move_lay_session(sessions, dt, day, target)
            if _week_run_tail(trial[0], start) > before_tail:
                continue
            candidates.append((off, trial))
            if not breaches(*trial, total):
                moves.append({"from": day, "to": target})
                return *trial, moves
        if not candidates:
            return None
        # A later move may clear the next peak; take the candidate with the lowest peak meanwhile.
        def trial_peak(item):
            trial_dt = item[1][1]
            endctl, endatl, eow, peak, eow_flat, m_ctl = _project_week(
                day_trimps=trial_dt, week_start=start, peak_plannable_only=True, **projection)
            return peak or 0.0
        off, (sessions, dt) = min(candidates, key=trial_peak)
        target = (_date(start) + timedelta(days=off)).isoformat()
        moves.append({"from": day, "to": target})
    return (sessions, dt, moves) if not breaches(sessions, dt, total) else None


def _jr_try(lay, t, breaches, jr=False, shapes=None):
    """SH-122 — lay the week at `t`. When `jr` is set, `lay` takes `_distribute_week`'s `jr_note`,
    `jr_lift` and `jr_rest`: a lay that rested a short day and breaches is laid again lifting the short
    rungs instead, a week whose short-day cap was raised to the floor is laid again with its first
    short day rested, and a thin week that kept a short day after §JR shed the others into its long run
    is laid again as the long run alone, each when the shapes before it breach. Returns the first lay
    that passes `breaches` (None when none does) and every lay tried, in that order; `shapes`, a list,
    gets the keyword arguments of each lay tried."""
    note = {}
    tried = [lay(t, jr_note=note) if jr else lay(t)]
    kws = [{}]
    if not breaches(*tried[0], t):
        passed = tried[0]
    else:
        passed = None
        for flag, kw in (("rest", {"jr_lift": True}), ("rest_alt", {"jr_lift": True, "jr_rest": True}),
                         ("shed_alt", {"jr_shed": True})):
            if note.get(flag):
                tried.append(lay(t, **kw))
                kws.append(kw)
                if not breaches(*tried[-1], t):
                    passed = tried[-1]
                    break
    if shapes is not None:
        shapes.extend(kws)
    return passed, tried


# SH-112/SH-113/SH-120 — move a peak day's session to a later legal rest day before
# reducing volume; every other breach and every failed swap takes the original 1% steps.
# SH-122 — `jr` (see _jr_try): both shapes of a short rung are tried at the same total before a
# move, and at each step before the next.
def _lay_within_ceiling(lay, total, breaches, swap=None, jr=False):
    if total <= 0:
        return *(lay(total, jr_note={}) if jr else lay(total)), total, False, []
    passed, tried = _jr_try(lay, total, breaches, jr)
    if passed is not None:
        return *passed, total, False, []
    if swap is not None:
        for original in tried:
            moved = _lay_swap_peak(original, total, breaches, swap)
            if moved is not None:
                return *moved[:2], total, False, moved[2]
    for k in range(1, int(1 / LAY_STEP_FRAC) + 1):
        t = total * (1 - k * LAY_STEP_FRAC)
        passed, _ = _jr_try(lay, t, breaches, jr)
        if passed is not None:
            return *passed, t, True, []
    return *tried[0], total, False, []


def _max_week_trimp(ctl, atl, wk, start, easy_pace_sec, cap, zones=None, roll_from=None,
                    days_override=None, ramp_max=None, soft_ctl_floor=None, av_blocked=None,
                    q_days=None, prog_floor=None, shape_neutral=False,
                    session_eq_cap=None, week_eq_cap=None, long_km_cap=None, actual_floor=None,
                    ladder=False, fixed_days=None, prev_tail=0,
                    free_from=None, long_km_aim=None, lived_trimps=None, cap_room=None,
                    week_km_cap=None, week_km_skip=(), race=None, race_floor=None, race_pace=None,
                    race_hi=None):
    """Binary-search the largest weekly TRIMP whose END-OF-WEEK projected ACWR stays ≤ cap AND whose
    in-week PEAK ACWR stays ≤ ACWR_HARD (§H1). Distributes WITH the week's quality (via `zones`) so
    the bound is on the real, intensity-distributed week. The peak/hard bound only bites at low CTL,
    where a quality session's fixed TRIMP floor spikes the mid-week transient; at normal CTL eow is
    the binding constraint and the hard ceiling is slack.
    `roll_from`/`days_override` thread through to project only today-onward days for a partially-
    elapsed week (§6o), so the remaining allowance is bounded against load already done this week.
    §PRO1 — `ramp_max` (default None) is the optional CTL-ramp-rate ceiling: when set, also reject any
    week whose projected END-CTL would exceed `ctl + ramp_max` (chronic-load growth cap, the
    connective-tissue backstop). None ⇒ byte-identical to the original ACWR-only governor; only the
    assertive regime passes it. It can only LOWER the allowance — a pure additional ceiling.
    §PRO8 — `soft_ctl_floor` (default None) floors the CTL DENOMINATOR of the SOFT (end-of-week) ACWR
    test only, at low chronic load (see ACWR_SOFT_CTL_FLOOR): the settled-week ratio stops being
    hypersensitive so the soft ceiling can rise toward demonstrated tolerance. It does NOT touch the
    in-week PEAK test, which keeps the RAW CTL (so the hard cap stays the true acute-spike brake), nor
    the ramp test. None ⇒ byte-identical; it can only RAISE the soft allowance, never the peak/ramp bound.
    §PRO10 — `prog_floor` (default None) is the progressive-overload floor: the SOFT test may not clip
    the allowance below it (allowance = min(hard/ramp-allowed, max(soft-allowed, prog_floor))). The
    PEAK and ramp tests always clip it — the floor asks for progression, the acute brakes decide how
    much of it is safe. None ⇒ byte-identical (the soft test clips freely).
    §REST — the HELD bound: once the spacing gate holds volume instead of spreading it, a charge
    above what the week can LAY stops changing the laid week — the projection freezes, no test ever
    binds, and the search would run away to WEEK_TRIMP_SEARCH_MAX and call it the week's intent
    (measured at the old bound: a 49-km-capable week governed to `allowed` = 700, `intent_km` ≈ 90 —
    a fiction; §TP2 raised the bound, which makes this gate matter MORE, not less). The allowance
    is the largest charge the week keeps ABSORBING and passes: a mid whose 10%-cheaper counterfactual
    lays (nearly) the same week is fiction and is rejected like any other breach. Marginal form, not
    absolute — the §JR collapse, the quality fixed floor and proportional sheds all decouple held
    from charge legitimately and are governed elsewhere. Evaluated only where the gate is active —
    caution never reaches the spread (it has no `long_km_cap`), so its lays never gate ⇒ byte-identical.
    §WKMEAN — `lived_trimps` (default None ⇒ byte-identical) threads to `_project_week` so a straddling
    week's shape-neutral reading spans the whole week rather than the days left to place.
    SH-69 — `race` (with `race_floor`/`race_pace`, `_tuneup_kw`) is a tune-up the week holds, and
    `race_hi` the charge the week would lay without it: the search judges each charge with the race
    laid in it too (`_lay_breaches`) and answers `race_hi` when that fits, else the largest charge in
    [`race_floor`, `race_hi`] that does, else the floor. None ⇒ the search above, byte-identical."""
    def _ok(mid):
        # §PRO17 — the search must evaluate the SAME distribution the week will actually be laid
        # with. It used to omit `long_km_cap`, so §PRO9's clip (and the redistribution of the freed
        # budget onto more easy days) happened only AFTER the bound was chosen: the search bounded a
        # week nobody ever ran. Latent while the long cap rarely bound; §PRO18's 0.30 doctrine share
        # makes it bind often, and it surfaced as the eased ride_cap not holding (three weeks at
        # flat 1.16 against a 1.15 cap). One distribution, evaluated once.
        def _lay(t, **jr):
            return _distribute_week(wk, _date(start), t, easy_pace_sec, zones,
                                    days_override=days_override, av_blocked=av_blocked,
                                    q_days=q_days, long_km_cap=long_km_cap,
                                    ladder=ladder,         # §PRO24 — §PRO17's rule: search the week
                                    #                      that will actually be laid, ladder and all
                                    free_from=free_from,      # §STRAD3 — …and only the days it may
                                    long_km_aim=long_km_aim,  # place, at the long-run size it aims for
                                    fixed_days=fixed_days, prev_tail=prev_tail,   # §REST — and its
                                    #                                                spacing gate too
                                    cap_room=cap_room,     # SH-142 — and the ceiling's room
                                    carve=False, **jr)   # §ROT — the week is sized without the threshold
        #   run: the run is TRIMP-neutral, so every axis but eq_km reads the same either way, and the
        #   final lay fits the run inside this week's eq ceiling (`carve_eq_cap`) or leaves the day
        #   easy. Searching the carved lay instead made the run's eq step a cliff the search parked
        #   under, and let its km saving buy the week more TRIMP under §PRO23's coupling.

        def _judge(sess, day_trimps, t):
            return _lay_breaches(ctl, atl, wk, start, sess, day_trimps, cap, t, roll_from=roll_from,
                                 ramp_max=ramp_max, soft_ctl_floor=soft_ctl_floor, prog_floor=prog_floor,
                                 shape_neutral=shape_neutral, session_eq_cap=session_eq_cap,
                                 week_eq_cap=week_eq_cap, long_km_cap=long_km_cap,
                                 actual_floor=actual_floor, lived_trimps=lived_trimps,
                                 week_km_cap=week_km_cap, week_km_skip=week_km_skip,   # SH-72
                                 race=race, race_floor=race_floor, race_pace=race_pace)   # SH-69
        # SH-122 — a charge passes when either shape of a short rung passes (_jr_try), the rule the
        # final lay (`_lay_within_ceiling`) keeps; the held test below reads the shape that passed.
        _shapes = []
        _passed, _tried = _jr_try(_lay, mid, _judge, jr=True, shapes=_shapes)
        _bad = _passed is None
        _sess, dt = _tried[0] if _bad else _passed
        _kw = {} if _bad else _shapes[next(i for i, x in enumerate(_tried) if x is _passed)]
        # §REST — the HELD bound (see the docstring): the search may only call a week absorbed when
        # its lay STOPS absorbing charge. An absolute shed test (mid > held + tol) misfires twice:
        # on the §JR-collapse/quality-floor decoupling (the pre-existing contract — det/regime-plan's
        # fixture starved to ~4 km/week), AND on PROPORTIONAL sheds — a share-pinned week whose
        # spread is blocked sheds a fraction of EVERY charge, so the equation mid = held + tol has
        # its only solution near zero and the search starves the block again (golden/away-week:
        # 4.5 km weeks re-seeding every trailing window). The marginal form asks the right question:
        # would charging 10% less lay (nearly) the same week? Then this charge is fiction — the
        # projection has frozen, no other test will ever bind, and the search would run to the
            # §TP2 bound and
        # call it intent. Evaluated only when the gate is active in the lay; caution never reaches
        # it (no cap ⇒ no gate ⇒ no spread ⇒ byte-identical).
        held_bad = False
        if any(s.get("rest_gated") for s in _sess):
            _s9, dt9 = _distribute_week(wk, _date(start), mid * 0.9, easy_pace_sec, zones,
                                        days_override=days_override, av_blocked=av_blocked,
                                        q_days=q_days, long_km_cap=long_km_cap,
                                        ladder=ladder, fixed_days=fixed_days, prev_tail=prev_tail,
                                        cap_room=cap_room, carve=False, **_kw)   # §ROT — as above
            held_bad = sum(dt9.values()) >= sum(dt.values()) - 1.0
            # SH-142 — a lay held to the athlete's ceiling on runs keeps absorbing a SLIVER of every
            # extra charge: its easy days sit at the shape cap and only the quality sessions, sized as
            # a fraction of the charge, still grow. So "nearly the same week" never holds and the search
            # climbs to its bound (golden mid-base at 4 runs: 120 km called the intent of a 67 km week).
            # A charge whose last 10 % lays less than half of itself is fiction too. The week's own
            # intent is searched uncapped (`_intent_trimp`), so only the remainder's ceiling search of a
            # straddle week reaches this. No cap ⇒ `cap_held` is never set ⇒ byte-identical.
            if not held_bad and any(s.get("cap_held") for s in _sess):
                held_bad = (sum(dt.values()) - sum(dt9.values())) < 0.5 * 0.1 * mid
        return not (held_bad or _bad)

    def _bisect(lo, hi, n):
        for _ in range(n):
            mid = (lo + hi) / 2
            if _ok(mid):
                lo = mid
            else:
                hi = mid
        return lo

    # SH-69 — a tune-up's week: the race-free answer stands when the week fits with the race in it;
    # otherwise the training gives way, no further than the floor (`_tuneup_kw`)
    if race is not None and race_hi is not None:
        if _ok(race_hi):
            return race_hi
        return _bisect(min(race_floor or 0.0, race_hi), race_hi, 34)

    # SH-72 — THE RANGE WIDENS ONLY WHERE A LIMIT IS WAITING ABOVE IT. The first search is the old one,
    # on [0, WEEK_TRIMP_SEARCH_MAX], bit for bit. Only a week that pinned at its top searches again on a
    # doubled range (from where it stopped, so the first midpoint is the old top), and it keeps the wider
    # answer only when a test stopped it inside that range: a fitter runner's peak week, held by the
    # chronic ramp at ~1100–1200, or a caution week held by the load ratio above 1000. A week still at
    # the top after WEEK_TRIMP_SEARCH_WIDEN doublings is one no test binds (an away week whose runs sit
    # at their caps, SH-145): it keeps the old range's answer, so that fiction is not made larger.
    top = WEEK_TRIMP_SEARCH_MAX
    lo = _bisect(0.0, top, 34)
    if lo < top * (1.0 - 1e-6):
        return lo
    _base_answer = lo
    for _ in range(WEEK_TRIMP_SEARCH_WIDEN):
        top *= 2.0
        lo = _bisect(lo, top, 34)
        if lo < top * (1.0 - 1e-6):
            return lo
    return _base_answer


def _intent_trimp(ctl, atl, wk, start, easy_pace_sec, cap, zones=None, site="week", **kw):
    """SH-142 — THE WEEK'S LOAD IS THE ENGINE'S DECISION; THE ATHLETE'S CEILING ONLY REMOVES RUNS.
    `_max_week_trimp` finds the largest charge whose lay passes every test. On a capped week the lay
    sheds what its days cannot hold, so each charge lays less, no test binds, and the search kept
    charging until nothing more fitted: the long run at its +10 % ladder and the easy run at 85 % of it,
    the uncapped week's volume on fewer days (golden mid-base at 3 runs: 79 km on 3 runs where the
    uncapped week lays 95 on 5). Searching the uncapped week from the capped plan's own history was not
    enough either: every relative ceiling (CTL, the §3.1 eq step, the progression floor) then reads a
    history that lays about 60 % of its charge, and the road shrinks week on week (the same golden: build
    long runs of 15.7–16.5 km where the uncapped road lays 20.7–23.0). So the charge is the UNCAPPED ROAD'S: `generate_plan`
    plans it first with the ceiling lifted, recording each search here by week start and `site` (the
    call site: "week", "rescue", "strad", "strad_rescue"), and a capped week reads its answer back. The
    lay then takes that charge on the capped days and sheds what they cannot hold (`cap_held`). A week
    the ceiling did not lower searches as always; a capped week the shadow has no answer for (a week the
    uncapped road never searched) searches the uncapped week on its own history; any week the shadow
    searched reads its answer back, lowered or not (see `_shadow_charge`). The remainder's search
    of a straddle week is a ceiling on the days ahead, not the week's load, and keeps calling
    `_max_week_trimp` on the capped lay. No ceiling ⇒ `_max_week_trimp` itself, byte-identical."""
    key = ("allowed", str(start)[:10], site)
    rec = _SHADOW_REC.get()
    if rec is not None:                                    # the shadow pass: record the uncapped answer
        r = _max_week_trimp(ctl, atl, wk, start, easy_pace_sec, cap, zones, **kw)
        rec.setdefault(key, r)
        return r
    shadow = _SHADOW.get()
    if shadow is not None and key in shadow:               # every week the uncapped road searched
        return shadow[key]
    if not _cap_lowered(wk):
        return _max_week_trimp(ctl, atl, wk, start, easy_pace_sec, cap, zones, **kw)
    wk_u = {k: v for k, v in wk.items() if k != "runs_uncapped"}
    wk_u["runs"] = wk.get("runs_uncapped") or wk["runs"]
    if kw.get("av_blocked") and kw.get("days_override") is not None:
        kw = dict(kw, days_override=_av_run_days(wk_u["runs"], kw["av_blocked"])[0])
    tok = _CAP_LIFTED.set(True)
    try:
        return _max_week_trimp(ctl, atl, wk_u, start, easy_pace_sec, cap, zones, **kw)
    finally:
        _CAP_LIFTED.reset(tok)


def _shadow_replay(key, compute):
    """SH-142 — a decision the uncapped road makes and the capped plan must not make again on its own,
    lower history: recorded by the shadow pass (`compute()`), read back by the capped plan wherever the
    shadow made it, computed as always anywhere else (no ceiling ⇒ one pass ⇒ `compute()`). The third
    refutation's class: a pulled deload taken in one pass and not the other gave a capped "down" week
    heavier than the build weeks before it (golden away-week at 3, today 2 Jul)."""
    rec = _SHADOW_REC.get()
    if rec is not None:
        v = compute()
        rec.setdefault(key, v)
        return v
    shadow = _SHADOW.get()
    if shadow is not None and key in shadow:
        return shadow[key]
    return compute()


def _shadow_charge(wk, start, chosen):
    """SH-142 — the week's chosen charge, before an away week's prorate: recorded by the shadow pass,
    read back on a capped week, so a down, taper or forced-deload week follows the uncapped road as a
    building week does. The target rules read the plan's own history, which under a ceiling is the
    capped history, and a capped down week cut its long run where the uncapped down week keeps it. Every
    week the shadow laid, lowered by the ceiling or not: a recovery week both plans lay on 4 runs was
    sized off the capped history too (multi-A chain at 4, third refutation). Else `chosen` unchanged."""
    return _shadow_replay(("chosen", str(start)[:10]), lambda: chosen)


def _shadow_note_sizes(start, sessions, race=None, adjust=None):
    """SH-142 — the shadow pass records a week's run sizes: its long run and its longest easy run, in
    published km (races excluded, and the days after an A race: `_trim_post_race` removes them from the
    published week, so a post-race easy run must not size the runs before it). The capped plan holds its
    runs to them (`_shadow_ceilings`). Sizes are taken BEFORE a check-in ease (`adjust`): the capped lay is
    eased after it is held, and sizes taken after the ease eased it twice (0.7 × the uncapped runs at a
    ×0.7 ease, third refutation). Also the number of runs the shadow laid ("runs"): a week is the
    ceiling's when the uncapped road laid more runs than it allows, whatever its template said."""
    rec = _SHADOW_REC.get()
    if rec is None:
        return
    _rc = [race] if isinstance(race, dict) else [r for r in (race or []) if r]
    _a = min([str(r["date"])[:10] for r in _rc if r.get("date") and not r.get("tune_up")
              and not r.get("past")] or ["9999-12-31"])
    runs = [x for x in sessions or [] if (x.get("km") or 0) > 0 and not x.get("race")
            and (x.get("kind") or "") != "rest" and x["date"] <= _a]
    _m, _lo, _hi = ((adjust.get("volume_multiplier"), adjust.get("applies_from"), adjust.get("applies_until"))
                    if adjust else (None, None, None))

    def _km(x):
        if _m and _lo and _hi and _lo <= x["date"] <= _hi:
            return x["km"] / _m
        return x["km"]
    lg = [_km(x) for x in runs if (x.get("kind") or "").startswith("long")]
    ez = [_km(x) for x in runs if (x.get("kind") or "") == "easy"]
    rec.setdefault(("size", str(start)[:10]), (round(max(lg), 1) if lg else None, round(max(ez), 1) if ez else None))
    rec.setdefault(("runs", str(start)[:10]), len(runs))


def _km_ceiling_min(km, easy_pace_sec):
    """SH-142 — the most whole easy minutes whose published km (`round(min × 60 / pace, 1)`, the lay's
    own rounding) does not pass `km`; None for no positive `km`."""
    if not km or km <= 0:
        return None
    m = round(km * easy_pace_sec / 60.0)
    while m > 0 and round(m * 60 / easy_pace_sec, 1) > km + 1e-9:
        m -= 1
    return m


def _shadow_ceilings(wk, start_monday):
    """SH-142 — (long km, easy km) the shadow pass laid this week, when the athlete's ceiling lowered its
    frequency and the uncapped road laid it; else (None, None). Read only by `_distribute_week`."""
    shadow = _SHADOW.get()
    if shadow is None or not _cap_lowered(wk):
        return None, None
    return shadow.get(("size", start_monday.isoformat()), (None, None))


def _apply_adjustment(sessions, dt, adj):
    """Apply a clamped directive to one week's in-window days. Scales planned load by the
    multiplier (already clamped to [0,1] — reduce-only), forces easy effort if asked, and turns a
    0× day into rest. Returns copies + whether this week was touched. This only ever lowers load,
    so the ACWR ceiling is safe."""
    if not adj:
        return {"sessions": sessions, "dt": dt, "touched": False}
    lo, hi, m = adj["applies_from"], adj["applies_until"], adj["volume_multiplier"]
    easy_only = adj.get("easy_only")
    out_s, out_dt, touched = [], dict(dt), False
    for d in list(out_dt):
        if lo <= d <= hi:
            out_dt[d] = round(out_dt[d] * m, 1)
            touched = True
    for s in sessions:
        if lo <= s["date"] <= hi:
            s = {**s, "trimp": round(s["trimp"] * m, 1), "km": round(s["km"] * m, 1),
                 "minutes": round(s["minutes"] * m)}
            if s.get("reps") is not None:   # an eased quality day drops its structure (reduce-only)
                s["reps"], s["zone"] = None, None
            if m == 0:
                s["kind"], s["note"] = "rest", "rest — eased by your check-in"
                s.pop("component", None)   # §T2 — an eased-away session builds nothing; don't claim it
            elif easy_only and s["kind"] not in ("easy", "rest", "long"):
                s["kind"], s["note"] = "easy", "easy only — eased by your check-in"
                s.pop("component", None)   # §T2 — no longer the component-building session
            else:
                s["note"] = "eased — " + s.get("note", "")
        out_s.append(s)
    return {"sessions": out_s, "dt": out_dt, "touched": touched}


def _week_role(w):
    """§P1 — a week's periodization ROLE, read from the field the shapers stamp. Falls back to parsing
    the human `intent` sentence ONLY for a week that predates the field (a plan JSON saved before §P1,
    or a hand-built fixture), so old stored plans keep grading correctly. Accepts a week dict or a bare
    intent string; `det/week-role` holds field and sentence in agreement on every shape the engine lays."""
    if isinstance(w, dict):
        r = w.get("role")
        if r:
            return r
        w = w.get("intent")
    t = str(w or "").lower()
    return ("down" if t.startswith("down") else
            "race" if t.startswith("race week") else
            "taper" if t.startswith("taper") else "build")


def _week_phase(w):
    """§P1 — a week's PHASE (rebase/base/build/peak/taper/recovery — §CHAIN2 added the last), read
    from the field the shapers stamp.
    Falls back to the "Peak"-prefix sniff the §PRO6 deload exemption used before the field existed,
    so a plan JSON saved before §P1 still exempts its peak weeks."""
    if isinstance(w, dict):
        ph = w.get("phase")
        if ph:
            return ph
        w = w.get("intent")
    t = str(w or "").lower()
    return ("peak" if t.startswith("peak") else
            "taper" if (t.startswith("taper") or t.startswith("race week")) else None)


def _long_share_cap(wk, zones):
    """§PRO26 — the long run's share ceiling for THIS week. The re-base (pure-easy, zones=None) keeps
    its own conservative cap so the post-illness restart stays byte-identical; every other phase takes
    its own entry, falling back to the block-wide §PRO18 doctrine number."""
    if not zones:
        return REBASE_LONG_CAP
    return LONG_RUN_MAX_FRAC_BY_PHASE.get(_week_phase(wk), LONG_RUN_MAX_FRAC)


def _is_down(w):
    """A week is a deliberate down/recovery week iff its ROLE says so — uniform across every shape
    (re-base wk4, base/build 3:1). The single test the banking gates + the earned lift share."""
    return _week_role(w) == "down"


def _is_taper(w):
    """§CHAIN2 — a taper, race, OR RECOVERY week: each is a deliberate drop by design, not a fatigue
    cap. The assertive ride keeps `min(intent, ceiling)` rather than riding it up; the progression
    floor and the forced-deload streak both skip it (a recovery week resets `consec_hard` the same
    way a taper does — it's the recovery, not a near-ceiling week to count against the next one); and
    the load-integrity honesty pass must NOT relabel/flag its short long run — that's the plan
    working, not a cap."""
    return _week_role(w) in ("taper", "race", "recovery")


def _run_logged_on(db, day):
    """§LRH-2 (0.60.5) — whether a RUN (owned, not dropped, with distance) is logged on `day`. A fact
    about the sheet, kept apart from `today_trimp`: that one is whole-body load and floors the
    projection only (§PRO20b)."""
    drop = dropped_ids(db)
    rows = db.execute("SELECT id, distance FROM activities WHERE date=? AND " + RUN_FAMILY_SQL,
                      (day.isoformat(),)).fetchall()
    return any(r["id"] not in drop and r["distance"] for r in rows)


def _current_week_actuals(db, today):
    """§6e-FREQ — actual run-days + km the athlete has logged in the CALENDAR week (Mon–Sun) holding
    `today`, from owned data only (ignored/deleted excluded). Feeds the frequency-met check: once the
    current week's prescribed run COUNT *and* volume are both already met, an additional same-week run
    isn't forced (a short junk run on a met week does nothing for aerobic shape). Returns (runs, km)."""
    from datetime import timedelta
    mon = today - timedelta(days=today.weekday())
    sun = mon + timedelta(days=6)
    drop = dropped_ids(db)
    rows = db.execute(
        "SELECT id, date, distance FROM activities WHERE date>=? AND date<=? AND " + RUN_FAMILY_SQL,
        (mon.isoformat(), sun.isoformat())).fetchall()
    act_km = round(sum(r["distance"] for r in rows if r["id"] not in drop and r["distance"]), 1)
    act_runs = len({r["date"] for r in rows if r["id"] not in drop and r["distance"]})
    return act_runs, act_km


def _week_race_km_run(db, week_start, today, today_run=False):
    """SH-72 — the km of the races already run in the week from `week_start`: on each race day (an
    objective not removed) before `today`, or on `today` once a run is logged, the run that matches the
    race's distance (within RACE_RUN_MATCH; the longest run of the day for a custom race, which has no
    distance). The weekly distance limit does not count a race, and a race run is in the week's logged km
    (`_current_week_actuals`), so this is what comes off it. A run that does not match (a shakeout before
    the race, a training run on the day of a race not started) is training, and stays counted."""
    from datetime import timedelta
    last = today if today_run else today - timedelta(days=1)
    if last < week_start:
        return 0.0
    races = db.execute(
        "SELECT substr(date, 1, 10) AS d, type FROM objectives WHERE status != 'removed' AND date >= ? AND date < ?",
        (week_start.isoformat(), (last + timedelta(days=1)).isoformat())).fetchall()
    if not races:
        return 0.0
    drop = dropped_ids(db)
    km = 0.0
    for r in races:
        runs = [x["distance"] or 0.0 for x in db.execute(
            "SELECT id, distance FROM activities WHERE substr(date, 1, 10) = ? AND " + RUN_FAMILY_SQL,
            (r["d"],)).fetchall() if x["id"] not in drop]
        want = RACE_KM.get(str(r["type"] or "").lower())
        if want is None:
            km += max(runs, default=0.0)
            continue
        close = [x for x in runs if abs(x - want) <= RACE_RUN_MATCH * want]
        km += min(close, key=lambda x: abs(x - want)) if close else 0.0
    return round(km, 1)


def _long_max_read(sessions, fresh=None, wk=None):
    """§LRMAX — the week's longest training run as the absolute ceiling reads it: its km and minutes,
    and whether that ceiling clipped it. The flag is read only off `fresh` sessions (those THIS
    generation laid, the §PAST rule), the run itself off all of them. None on a week with no run."""
    runs = [x for x in (sessions or []) if not x.get("race") and (x.get("km") or 0) > 0]
    if not runs:
        return None
    top = max(runs, key=lambda x: x.get("km") or 0.0)
    out = {"km": top.get("km"), "min": top.get("minutes") or 0,
           "binds": any(x.get("long_max_capped") for x in (runs if fresh is None else fresh))}
    _km, _mn = _long_run_max(wk)
    if (_km, _mn) != (LONG_RUN_MAX_KM, LONG_RUN_MAX_MIN):      # §LRDIST — only a shorter race adds keys
        out["max_km"], out["max_min"] = _km, _mn
    return out


def _week_long_km(sessions):
    """§PRO9 — the longest single run (km) in a finalized week's sessions (long/finish/easy all count;
    the biomechanical lever is the actual longest run, whatever it's labelled). 0.0 if none."""
    return max((s.get("km") or 0.0) for s in (sessions or [])) if sessions else 0.0


def _recent_long_runs(db, before, n_weeks=LONG_RUN_STEP_WINDOW):
    """§PRO9 — the longest single logged run (km) in each of the `n_weeks` calendar weeks (Mon–Sun)
    immediately BEFORE `before` (a date), oldest-first, owned data only. Seeds the long-run progression
    cap's trailing window so the FIRST assertive building weeks are bounded against the user's real recent long
    runs — assertive skips the re-base, so the plan's own generated weeks don't seed it. Empty weeks
    contribute nothing (a gap can't set the baseline; the cap then binds off whatever recent runs exist)."""
    from datetime import timedelta
    drop = dropped_ids(db)
    mon0 = before - timedelta(days=before.weekday())        # Monday of `before`'s week
    out = []
    for w in range(n_weeks, 0, -1):                          # oldest → most recent
        ws = mon0 - timedelta(days=7 * w)
        we = ws + timedelta(days=6)
        rows = [r for r in db.execute(
            "SELECT id, date, date_time, distance, duration, elapsed_time FROM activities "
            "WHERE date>=? AND date<=? AND " + RUN_FAMILY_SQL,
            (ws.isoformat(), we.isoformat())).fetchall()
            if r["id"] not in drop and r["distance"]]
        # §SJ — the longest single OUTING: a deliberately split recording (save-and-restart minutes
        # apart) is one continuous biomechanical load, so a group's km SUM competes for "longest".
        longest = max((sum(p["distance"] for p in g) for g in _session_groups(rows)), default=0.0)
        if longest:
            out.append(round(longest, 1))
    return out


def _session_eq_km(sess):
    """§3.1 — damage-equivalent km for ONE session: Σ rep_km × f(rep zone) for a structured session (so a
    tempo/interval's warm-up/cool-down count as easy and only the work reps carry the fast weight), else
    km × f(session zone|kind). Fast km count for far more than easy km (Davis f grid)."""
    reps = sess.get("reps")
    if reps:
        return round(sum((r.get("km") or 0.0) * EQ_KM_FACTOR.get(r.get("zone"), 1.0) for r in reps), 2)
    z = sess.get("zone") or sess.get("kind") or "easy"
    return round((sess.get("km") or 0.0) * EQ_KM_FACTOR.get(z, 1.0), 2)


def _bout_eq_km(sess):
    """§3.1/§AARHUS — the damage-equivalent km of one session AS A SUSTAINED BOUT, for the per-session
    ceiling only. Returns 0.0 for a structured INTERVAL session, which is why this exists.

    WHAT THE CEILING IS FOR. §3.1's per-session step is the Aarhus finding — among novice 5k runners,
    sharp jumps in the LONGEST RUN predicted injury while weekly-mileage jumps did not — "generalised
    past the long run and expressed in damage rather than raw km". §PRO9 implements the same finding in
    raw km. The generalisation reached too far: `EQ_KM_FACTOR` prices interval running at 3.5 against a
    long run's 1.0, so a 5.8 km interval session scores eq 9.8 while the week's 7.0 km long run scores
    7.0 — and the ceiling ends up governing the size of a short rep session rather than the long run
    Aarhus actually measured.

    MEASURED, on `det/regime-plan`'s block: the largest-eq bout was an INTERVAL session in 60 of 102
    laid weeks (long 18, progression 12, tempo 8, race 4). Re-running the search's accept/reject test,
    `session_eq` rejected at 52 of 102 margins — more than every other governor combined. And because
    an interval session's size is a fixed share of the week, the chain closed on itself: the week grows
    → the interval session grows with it → the session ceiling rejects → the week cannot grow. The
    ceiling then re-derived itself from the bout it had just limited and LOCKED at 12.74 for fourteen
    straight weeks, freezing the block and projecting the athlete detraining from CTL 55 to 15.

    ⚠ INTERVAL WORK IS NOT MADE FREE. It still carries full 3.5-weight into `_week_eq_km`, so the §3.1
    WEEK ceiling prices every rep exactly as before — the week's total damage budget is untouched. What
    changes is only which bout the PER-SESSION step measures its jump against.
    ⚠ THE ACTUALS SIDE NEEDS NO EQUIVALENT and deliberately has none. `_recent_session_eq` scores a
    logged DAY by one interpolated factor from its whole-day grade-adjusted pace, not by rep zones, so
    it never carries the 3.5 anchor: measured on my own data the seed reads [14.61, 13.54, 17.81,
    13.93] against long runs of [11.3, 10.1, 12.3, 13.6] km — the long runs, at ~1.3 apiece. It is
    already the largest sustained bout. Filtering there would be filtering something that is not there.
    §ROT/§RF — the Build/Peak threshold run and either regime's cruise are exempt for the same reason:
    a session sized as a share of the week, which the step built for the long run would otherwise
    govern. The §3.1 week ceiling still prices its threshold km.
    """
    return 0.0 if (sess.get("kind") == "interval" or _is_carved(sess)) else _session_eq_km(sess)


def _week_eq_km(sessions):
    """§3.1 — the week's total damage-equivalent km (Σ over its sessions). 0.0 if none."""
    return round(sum(_session_eq_km(s) for s in (sessions or [])), 2)


def _eq_factor(gap_pace_sec, zones):
    """§3.1/§PRO22 — the damage weight f for an ACTUAL run's grade-adjusted pace, INTERPOLATED between
    the EQ_KM_FACTOR anchors instead of bucketed into the fastest zone the pace met.

    The bucketed form was a step function: `gap_pace <= zone_pace` at 1 s/km granularity, so two runs a
    single second apart differed by a whole factor (1.0 → 1.4 at the marathon edge, +40%). Because the
    zone paces are derived from eVO₂max, the edges MOVE, and a run that has already happened can cross
    one. Measured on my own data (2026-08-03): my 07-22 run sat at GAP exactly 377 s/km with the
    marathon anchor at 377; a good evening run nudged eVO₂max 35.00 → 35.29, the anchor moved to 376,
    and that run's eq_km fell 8.95 → 6.39. It was the trailing window's largest bout, so
    `session_eq_cap` fell 11.635 → 11.05, the week's long bout (11.30) no longer fitted, and the
    governor's binary search cut the week from 49.7 to 42.6 km — a 15% swing off one second of pace.

    Damage per km rises CONTINUOUSLY with speed (loading cycles × load-per-step); there is no step at
    marathon pace. So f is piecewise-linear in pace between the anchors, flat outside them. The anchors
    and their values are UNCHANGED — at any anchor pace this returns exactly what the buckets returned,
    so §PRO17's calibration points still read the same. What changes is BETWEEN anchors, and it changes
    in the honest direction: a run at 6:43/km with easy 7:16 and marathon 6:17 scored 1.0 (as if it were
    a recovery jog) and now scores ~1.22. That under-count was systematic for the athlete — the athlete's easy runs run
    hot (8 of the last 14 judged "hot"), so the axis meant to see biomechanical cost was blind to
    exactly the habit that generates it. ⚠ The calibration percentiles move with this; re-measured on
    the full corpus, see PROJECT_LOG §58."""
    if not gap_pace_sec or not zones:
        return EQ_KM_FACTOR["easy"]
    anchors = sorted(((float(zones[z]), EQ_KM_FACTOR[z])
                      for z in ("easy", "marathon", "threshold", "interval") if zones.get(z)),
                     key=lambda a: -a[0])                  # slowest pace first ⇒ f ascending
    if not anchors:
        return EQ_KM_FACTOR["easy"]
    p = float(gap_pace_sec)
    if p >= anchors[0][0]:
        return anchors[0][1]                               # at/slower than the easy anchor ⇒ f = 1.0
    if p <= anchors[-1][0]:
        return anchors[-1][1]                              # at/faster than the interval anchor
    for (p_slow, f_slow), (p_fast, f_fast) in zip(anchors, anchors[1:]):
        if p_fast <= p <= p_slow:
            span = p_slow - p_fast
            return f_slow + ((p_slow - p) / span) * (f_fast - f_slow) if span else f_fast
    return EQ_KM_FACTOR["easy"]


def _run_eq_km(km, gap_pace_sec, zones):
    """§3.1 — eq_km for an ACTUAL logged run: km weighted by `_eq_factor` at its grade-adjusted pace.
    No pace or no zones ⇒ treat as easy. Used only to SEED the biomechanical baseline from the athlete's real
    recent weeks (assertive skips the re-base). ⚠ `zones` must be the zones in force WHEN THE RUN
    HAPPENED (`_zones_asof`), never today's — see _recent_eq_km."""
    if not km:
        return 0.0
    return round(km * _eq_factor(gap_pace_sec, zones), 2)


def _recent_eq_km(db, before, zones, n_weeks=BIO_EQ_WINDOW):
    """§3.1 — the total eq_km logged in each of the `n_weeks` calendar weeks BEFORE `before`, oldest-first,
    owned data only (each run's eq_km from its grade-adjusted pace via `_run_eq_km`). Seeds the biomechanical
    jump-cap's trailing window from the user's real recent load — assertive skips the re-base, so the plan's own
    weeks don't seed it. Empty weeks contribute nothing.

    §PRO22 — each run is scored against `_zones_asof(its own date)`, NOT the `zones` passed in. A run's
    biomechanical cost is a property of the run: it happened at the pace the athlete ran, against the fitness the athlete
    had that day, and nothing that happens afterwards can change it. Scoring the trailing window with
    TODAY's zones made the whole baseline a moving target — every intraday Runalyze sync that nudged
    eVO₂max re-scored weeks of finished training, and §PRO20 deliberately keeps eVO₂max on the NEWEST
    snapshot row, so today's own run moves it. That is §PRO20's defect class one field over: the seed
    was fixed to end-of-yesterday, the biomechanical history was not. `_zones_asof` already existed for
    exactly this, and §PRO17's SESSION_EQ_STEP was CALIBRATED with it ("PERIOD-CORRECT zones") — the
    calibration assumed this reading; only the runtime path did not do it. `zones` stays in the
    signature as the fallback for a DB with no usable snapshot history."""
    from datetime import timedelta
    import json as _json
    drop = dropped_ids(db)
    mon0 = before - timedelta(days=before.weekday())
    out = []
    for w in range(n_weeks, 0, -1):
        ws = mon0 - timedelta(days=7 * w)
        we = ws + timedelta(days=6)
        rows = db.execute(
            "SELECT id, date, distance, duration, raw FROM activities WHERE date>=? AND date<=? AND " + RUN_FAMILY_SQL,
            (ws.isoformat(), we.isoformat())).fetchall()
        eq = 0.0
        for r in rows:
            if r["id"] in drop or not r["distance"]:
                continue
            raw = _json.loads(r["raw"] or "{}")
            gap = raw.get("gap")                              # grade-adjusted speed (km/h)
            gap_pace = (round(3600.0 / gap) if gap else
                        (round(r["duration"] / r["distance"]) if r["duration"] else None))
            eq += _run_eq_km(r["distance"], gap_pace, _zones_asof(db, r["date"]) or zones)
        if eq:
            out.append(round(eq, 2))
    return out


def _recent_session_eq(db, before, zones, n_weeks=BIO_EQ_WINDOW):
    """§PRO17 — the LARGEST SINGLE-SESSION eq_km in each of the `n_weeks` calendar weeks before `before`,
    oldest-first, owned data only. Session grain sibling of `_recent_eq_km` (which is week grain), and the
    biomechanical sibling of `_recent_long_runs` (which is the long run in raw km). Seeds the per-session
    step cap's trailing window from the user's real recent training — the plan's own weeks extend it in-phase,
    exactly as §PRO9's window does.
    A logged DAY is the unit, not a recording: §SJ joins minutes-apart parts into one session, so a run
    plus the strides that follow it are one biomechanical bout, not two. Empty weeks contribute nothing.

    §PRO22 — scored against `_zones_asof(the run's own date)`, not today's; see `_recent_eq_km` for why.
    This is the function the 2026-08-03 cliff came through: it feeds `session_eq_cap`, the bound that
    actually bit."""
    from datetime import timedelta
    import json as _json
    drop = dropped_ids(db)
    mon0 = before - timedelta(days=before.weekday())
    out = []
    for w in range(n_weeks, 0, -1):
        ws = mon0 - timedelta(days=7 * w)
        we = ws + timedelta(days=6)
        rows = db.execute(
            "SELECT id, date, distance, duration, raw FROM activities WHERE date>=? AND date<=? AND "
            + RUN_FAMILY_SQL, (ws.isoformat(), we.isoformat())).fetchall()
        by_day = {}
        for r in rows:
            if r["id"] in drop or not r["distance"]:
                continue
            raw = _json.loads(r["raw"] or "{}")
            gap = raw.get("gap")
            gap_pace = (round(3600.0 / gap) if gap else
                        (round(r["duration"] / r["distance"]) if r["duration"] else None))
            by_day[r["date"]] = (by_day.get(r["date"], 0.0)
                                 + _run_eq_km(r["distance"], gap_pace,
                                              _zones_asof(db, r["date"]) or zones))
        if by_day:
            out.append(round(max(by_day.values()), 2))
    return out


def _actual_week_caps(db, ws, we, zones):
    """§PRO9/§3.1 — what the athlete ACTUALLY logged inside one plan-week window [ws, we] (ISO,
    inclusive): (longest single run km, total eq_km, largest single-DAY bout eq_km — §HANDOVER). Owned data only. Feeds the progression caps'
    trailing windows for weeks already lived: an elapsed week's frozen prescription is not evidence —
    the athlete may have out- or under-run it, and the +10% step's doc'd contract is "the athlete's real recent
    long runs". Anchoring on prescription let the window slide onto fiction (2026-07-16 live case:
    cap 4.3 = 1.1 × a prescribed 3.9 km long while the actual trailing long was 8.4 km → a 7-run
    no-rest week spreading the ceiling volume over junk-sized days).
    §PRO22 — eq_km per run is scored against `_zones_asof(the run's own date)`, matching
    `_recent_eq_km`/`_recent_session_eq`: this feeds the SAME trailing windows, so scoring it on
    today's zones while they score on period-correct ones would put two different rulers in one
    window."""
    drop = dropped_ids(db)
    rows = [r for r in db.execute(
        "SELECT id, date, date_time, distance, duration, elapsed_time, raw FROM activities "
        "WHERE date>=? AND date<=? AND " + RUN_FAMILY_SQL, (ws, we)).fetchall()
        if r["id"] not in drop and r["distance"]]
    # §SJ — "longest single run" means the longest OUTING: a split recording's group-sum competes.
    # eq_km stays PER PART on purpose — each part pace-classifies on its own (sharper, if anything).
    longest = max((sum(p["distance"] for p in g) for g in _session_groups(rows)), default=0.0)
    eq, by_day = 0.0, {}
    for r in rows:
        raw = json.loads(r["raw"] or "{}")
        gap = raw.get("gap")                                  # grade-adjusted speed (km/h)
        gap_pace = (round(3600.0 / gap) if gap else
                    (round(r["duration"] / r["distance"]) if r["duration"] else None))
        e = _run_eq_km(r["distance"], gap_pace, _zones_asof(db, r["date"]) or zones)
        eq += e
        # §HANDOVER (0.68.4) — the largest single-DAY bout, the unit `_recent_session_eq` seeds the
        # per-session window in (§SJ: a run plus the strides after it is one biomechanical bout), so a
        # lived week refreshes that window on the same ruler its seed was read on.
        by_day[r["date"]] = by_day.get(r["date"], 0.0) + e
    return round(longest, 1), round(eq, 2), round(max(by_day.values(), default=0.0), 2)


BANK_PLAN_SCAN = 80        # §PRO12 — how many saved plans `_laid_sessions` may consult


def _laid_sessions(db, since_iso, until_iso=None):
    """§PRO12 — {date → the session prescribed for it}, resolved across PLAN HISTORY, for dates in
    [since_iso, until_iso). A saved plan is the ROAD AHEAD (my ruling 2026-07-28 — a re-anchor
    dropping lived weeks is CORRECT, never "fix" `_rebase_start`), so it stops covering
    dates it has advanced past — by design — while a prescription lives only inside plan artifacts.
    Reading it off the current road therefore loses it exactly when the road moves. Live 2026-07-27:
    the re-base block expired, the road re-anchored to that Monday, and the effort monitor's 28-day
    window went from 19 prescriptions (3 of them interval sessions: 06-30, 07-14, 07-22) to ONE.
    Prescribed quality dates are matched and EXCLUDED from the easy score, so losing them silently
    re-graded the athlete's hardest sessions against the easy bar.

    Newest plan carrying a date wins (elapsed weeks are frozen verbatim by §6f Step E, so the newest
    carrier holds the as-lived prescription). The scan stops as soon as a plan's road starts at or
    before `since_iso` — such a plan covers the whole window, so nothing older can add to it — and
    is bounded by BANK_PLAN_SCAN regardless. No cross-call state."""
    out = {}
    if db is None:
        return out
    try:
        rows = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT ?",
                          (BANK_PLAN_SCAN,)).fetchall()
    except Exception:
        return out
    for r in rows:
        try:
            p = json.loads(r["plan"])
        except (ValueError, TypeError):
            continue
        weeks = _plan_all_weeks(p)
        for w in weeks:
            for s in w.get("sessions", []):
                d = s.get("date")
                if d and d >= since_iso and (until_iso is None or d < until_iso):
                    out.setdefault(d, s)
        starts = [w["start"] for w in weeks if w.get("start")]
        if starts and min(starts) <= since_iso:      # this road spans the window; older can't add
            break
    return out


def _pinned_sessions(db, dates):
    """§PAST — what each already-lived day was ACTUALLY prescribed, read back from plan history.

    The straddling week is re-laid on every regeneration — it has to be, the remainder is governed
    against fresh CTL/ATL — and the ELAPSED slice of that re-lay was being shown as the day's
    prescription. So a day's prescription kept moving after the day was over: the athlete's Monday
    2026-08-24 was laid at 8.2 km on Monday, read 11.1 km on Tuesday and 11.5 km on Wednesday, purely
    because the week's intent is recomputed daily (2026-08-26, "are we changing the past now?"). A day
    already run is HISTORY. Its prescription is what the road asked for while it was still AHEAD.

    For each date the winner is the NEWEST saved plan generated ON OR BEFORE that date whose road
    covers it. Such a plan necessarily laid the date as a today-or-future day — the elapsed slice is
    strictly `< today`, so a plan generated on the day itself still carries it in the governed
    remainder — which means a re-laid value can never become the source. And once the date has passed
    no new plan can qualify, so the answer is frozen by construction rather than by a flag.

    Returns (pinned, covered). `pinned` maps a date to its as-prescribed session. `covered` holds
    every date some qualifying plan actually spoke to: a covered date ABSENT from `pinned` was a
    prescribed REST day and must stay empty, or re-laying would invent a session on a day the athlete was told
    to rest. A date in neither (fresh or rebuilt DB — no plan old enough) is left to the caller's
    re-lay, which is why this degrades to today's behaviour rather than to a hole.

    This is the §PRO12 posture applied to the current week. `_laid_sessions` deliberately lets the
    NEWEST carrier win, which is right for fully-elapsed weeks (frozen verbatim by §6f Step E) and
    exactly wrong here — the newest carrier IS the re-lay."""
    pinned, covered = {}, set()
    if db is None or not dates:
        return pinned, covered
    want = set(dates)
    try:
        rows = db.execute("SELECT created_at, plan FROM plans ORDER BY id DESC LIMIT ?",
                          (BANK_PLAN_SCAN,)).fetchall()
    except Exception:
        return pinned, covered
    for r in rows:
        if not want:
            break
        made = (r["created_at"] or "")[:10]          # the DAY it was generated; '' can't precede one
        if not made or made > max(want):             # still newer than every date left → skip
            continue
        try:
            p = json.loads(r["plan"])
        except (ValueError, TypeError):
            continue
        weeks = _plan_all_weeks(p)
        spans = []
        for w in weeks:
            try:                                     # a corrupt start must not take the plan down
                spans.append((w["start"], (_date(w["start"]) + timedelta(days=6)).isoformat()))
            except (KeyError, TypeError, ValueError):
                continue
        laid = {s["date"]: s for w in weeks for s in w.get("sessions", []) if s.get("date")}
        for d in sorted(want):
            if made > d or not any(a <= d <= b for a, b in spans):
                continue                             # generated after it, or the road never reached it
            s = laid.get(d)
            # A session this generation can't publish (pre-`km` schema) is not evidence — leave the
            # date open so an older plan, or failing that the caller's re-lay, still answers for it.
            # `km` is summed unguarded into the week header, so a partial pin would crash the plan.
            if s is not None and not isinstance(s.get("km"), (int, float)):
                continue
            covered.add(d)
            if s is not None:
                pinned[d] = s
            want.discard(d)
    return pinned, covered


def _as_instant(ts):
    """An ISO-8601 stamp as an aware UTC datetime, or None if it can't be read as one. Naive stamps
    are treated as UTC — the app's own writers are UTC — so a comparison never silently succeeds
    against a wall clock. Used where two stamps written by DIFFERENT clocks have to be ordered."""
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)


def _prescribed_at_start(db, starts):
    """§100 — what the road asked of a day at the moment the athlete SET OFF on it.

    `_pinned_sessions` above answers the same question for days strictly before today, keyed on the
    calendar day a plan was generated. Its guarantee — "a plan generated on the day itself still
    carries it in the governed remainder" — holds for a TEMPLATE day, which is in every lay by
    construction. It does not hold for an OVERFLOW day: §PRO15's free-day spread borrows a
    non-template weekday only while the week's budget will not fit across the template's days, and
    the athlete's own run is what stops it fitting. Run it, and the day that asked for it is gone
    from the next regeneration — leaving a run on a day with no session, which `block_log` then
    files as bonus volume. Measured 2026-08-26: Wednesday laid at 8.6 km that morning, run at 8.62,
    and by 20:30 the day held a completed prescription the block counted as unscheduled.

    So the key is the run's START, not its date — a day resolution cannot separate the plan the
    athlete left the house under from the one written after they got back. `starts` maps a date to
    that timestamp; the newest plan created at or before it wins.

    Same contract as `_pinned_sessions`, deliberately: a date in `covered` but absent from
    `prescribed` was told to REST, and must stay a bonus run rather than gain a session after the
    fact. A date in neither had no plan old enough to speak for it — the caller keeps its own
    answer. Read-only, and history-only: no plan written after the run can become the source."""
    prescribed, covered = {}, set()
    if db is None or not starts:
        return prescribed, covered
    want = dict(starts)
    try:
        rows = db.execute("SELECT created_at, plan FROM plans ORDER BY id DESC LIMIT ?",
                          (BANK_PLAN_SCAN,)).fetchall()
    except Exception:
        return prescribed, covered
    for r in rows:
        if not want:
            break
        made = r["created_at"] or ""
        if not made:
            continue
        try:
            p = json.loads(r["plan"])
        except (ValueError, TypeError):
            continue
        weeks = _plan_all_weeks(p)
        spans = []
        for w in weeks:
            try:                                     # a corrupt start must not take the log down
                spans.append((w["start"], (_date(w["start"]) + timedelta(days=6)).isoformat()))
            except (KeyError, TypeError, ValueError):
                continue
        laid = {s["date"]: s for w in weeks for s in w.get("sessions", []) if s.get("date")}
        made_at = _as_instant(made)
        for d, started in sorted(want.items()):
            # ⚠ COMPARED AS INSTANTS, NEVER AS TEXT. A plan's `created_at` is written in UTC
            # (`+00:00`) and an activity's `date_time` arrives in the athlete's LOCAL offset
            # (`+02:00` here), so an ISO string compare reads one clock against the other and is
            # wrong by exactly the offset — silently right in summer evenings, wrong at 19:00 UTC.
            run_at = _as_instant(started)
            if made_at is None or run_at is None or made_at > run_at:
                continue                             # written after the athlete set off (or unreadable)
            if not any(a <= d <= b for a, b in spans):
                continue                             # the road never reached that day
            s = laid.get(d)
            # Same guard as §PAST: a session this generation cannot publish is not evidence.
            if s is not None and not isinstance(s.get("km"), (int, float)):
                continue
            covered.add(d)
            if s is not None:
                prescribed[d] = s
            want.pop(d, None)
    return prescribed, covered


# §PRO3/§FORM1 — training-REGIME posture, entered on BODY EVIDENCE only. The conservative re-base +
# min(intent,ceiling) posture exists for one athlete: the one returning from illness/injury. The app
# KNOWS that athlete — the athlete tells it (readiness stop-symptoms, medical holds via check-ins) — so the
# posture keys on that evidence directly: a hold in force, a recent medical event, or a recent
# stop-symptom ⇒ caution; otherwise the plan follows measured form toward the objective (assertive),
# bounded by the physical governors (per-session/long-run eq caps, ACWR/ramp ceilings, §PRO5's
# measured-response ride). The old third clause — a banked streak of plan-adherent weeks
# ("demonstrated tolerance") — was removed 2026-08-18 (§FORM1): it inferred illness from
# DISOBEDIENCE, and a travel week (30.1 km run, cleanly absorbed, one run short of the lay) zeroed
# three banked weeks and collapsed the road into a 13 km/wk detraining re-base. Obedience is not a
# body signal. A genuinely detrained return without medical evidence needs no gate either: the
# governors ramp from the athlete's real trailing load, so the plan starts small BY MEASUREMENT.
# §PRO5 — self-calibrating shape-RESPONSE. The assertive regime rides the full ACWR ceiling by default,
# but the moderate fixed ramp can't tell whether I, specifically, am absorbing it. This closes the loop:
# compare the athlete's MEASURED CTL now to what the PRIOR plan PROJECTED for now (stored per-week as `proj_ctl`).
# Tracking or ahead ⇒ the athlete's responding ⇒ ride the full ceiling. Falling behind ⇒ the athlete's not keeping up
# (under-recovering / over-reached) ⇒ ease the ride toward a floor. Bidirectional, never ABOVE the safety
# ceiling (factor ≤ 1.0), surfaced. The literal "calculate my shape-increase rate and adapt".
RESPONSE_MIN = 0.6          # floor on the ride factor ⇒ eased ride_cap never below 1.0 + 0.25·0.6 = 1.15
RESPONSE_ONTRACK = 0.98     # realised ≥ 98% of projected ⇒ on-track ⇒ full ceiling (small dead-band)
REGIME_CLEAR_DAYS = 56      # a clean window (no medical event / no stop-symptom) this long ⇒ cleared


def training_regime(db, today, prior_plan):
    """Decide the training regime → ("assertive" | "caution", reason). §FORM1: ASSERTIVE unless the
    BODY says otherwise — caution requires positive evidence:
      • a medical hold currently in force, OR a medical adjustment within REGIME_CLEAR_DAYS;
      • a stop-symptom check-in within REGIME_CLEAR_DAYS (a RED — amber/heavy legs does NOT block).
    No adherence bookkeeping: how last week compared to its prescription is not a body signal
    (§FORM1 2026-08-18 — the banked-streak clause is gone). Pure read; never writes the plan."""
    from datetime import timedelta
    td = _date(today) if isinstance(today, str) else today
    horizon = (td - timedelta(days=REGIME_CLEAR_DAYS)).isoformat()
    if active_medical_halt(db):
        return "caution", "a medical hold is in force"
    # §PRO3 fix — anchor recency on when the hold actually ENDED (`cleared_at`), not the nominal
    # `applies_until` (≤ raise+27d), which can lapse while a long hold is still in force. A still-active
    # hold is caught above; for a cleared one, `cleared_at` is the true end. Fall back to applies_until
    # for legacy rows with no cleared_at.
    recent_medical = db.execute(
        "SELECT 1 FROM adjustments WHERE medical=1 AND COALESCE(cleared_at, applies_until) >= ? LIMIT 1",
        (horizon,)).fetchone()
    if recent_medical:
        return "caution", f"a medical hold active within the last {REGIME_CLEAR_DAYS} days"
    recent_symptom = db.execute(
        "SELECT 1 FROM readiness WHERE stop_symptom=1 AND date >= ? LIMIT 1", (horizon,)).fetchone()
    if recent_symptom:
        return "caution", f"a stop-symptom check-in within the last {REGIME_CLEAR_DAYS} days"
    # §PRO3 — only a RED (stop-symptom, caught above by the 56-day window) or a medical hold blocks the
    # regime. AMBER / heavy-legs does NOT: a single tired day shouldn't drop the athlete to conservative.
    # (My call 2026-06-30 — don't make me fight the tool on a tired day.)
    return "assertive", (f"no symptom or medical event in {REGIME_CLEAR_DAYS} days — "
                         "the plan follows your measured form")


def shape_response(db, today, prior_plan):
    """§PRO5 — measure how the athlete's MEASURED fitness is tracking the plan's PROJECTION, and return a ride
    factor ∈ [RESPONSE_MIN, 1.0] for the assertive ceiling. Compares today's reconstructed CTL to the
    most recent ELAPSED week's `proj_ctl` carried in the prior plan: realised ≥ projected ⇒ on/ahead of
    track ⇒ 1.0 (full ceiling); below ⇒ ease proportionally (floored). No prior projection (first plan
    after this shipped, or a fresh DB) ⇒ 1.0 (full, graceful). Pure read; never exceeds the safety cap.
    §PRO5c: the projection is rolled from the elapsed week's end to the end of yesterday over the
    prior plan's own laid load, so both sides sit on the same day boundary."""
    from datetime import timedelta
    # §PRO5 reads the curve as of the plan's OWN day, not the wall clock. `reconstruct_history`
    # defaults `end` to datetime.now(), and this call used to take that default while holding `today`
    # in scope — so a plan computed for a given date measured "realised" fitness on whatever day the
    # process happened to be running. Identical in production (there `today` IS the real date) and
    # correct across midnight; the difference shows up wherever the clock is injected, which is why
    # det/clock-purity could see it and the md5 gate could not.
    td = _date(today) if isinstance(today, str) else today
    # §PRO5b — MEASURE AT THE END OF YESTERDAY, the §PRO20 boundary. This read used to end the curve
    # on `today`, and `reconstruct_history` pads to its `end` — so a day with no training logged YET
    # arrived as a day with no training, and the EWMA charged it a full day of decay before it had
    # happened. On my live DB (2026-08-26) the same curve read 66.6 at the end of the 25th and 63.5
    # on the morning of the 26th: −3.1 CTL = 66.6 × (1 − 2/43), pure phantom rest. The plan therefore
    # measured the athlete's fitness as ~4% below projection every morning and back on track every evening, and
    # the assertive ceiling followed the TIME OF DAY the plan was regenerated. Yesterday is a complete
    # day; today never is. `projected` is a week-END value, so both sides now sit on day boundaries,
    # and the week filter below (Sunday strictly before today) already means that Sunday is on or
    # before the day we measure. Today's own load is not lost — §PRO20b floors the projection with it.
    hist = reconstruct_history(db, end=(td - timedelta(days=1)).isoformat())   # `end` is parsed with _date()
    realized = round(hist[-1]["ctl"], 1) if hist else None
    # §PRO5 fix — only FULLY-elapsed weeks (Sunday strictly before today): a week still in progress has a
    # `proj_ctl` for its END (a future value), so comparing today's mid-week CTL to it reads chronically
    # low and would ease the ride almost every plan. Require start+6d < today.
    elapsed = [(w["start"], w["proj_ctl"]) for blk in (prior_plan or {}).values()
               if isinstance(blk, dict)
               for w in blk.get("weeks", [])
               if w.get("proj_ctl") is not None and _date(w["start"]) + timedelta(days=6) < td]
    projected = max(elapsed, key=lambda c: c[0])[1] if elapsed else None
    if realized is None or not projected:
        return {"factor": 1.0, "realized": realized, "projected": projected,
                "basis": "no prior projection yet — riding the full ceiling"}
    # §PRO5c (0.70.2) — ROLL THE PROJECTION TO THE SAME DAY BOUNDARY. `projected` is the elapsed
    # week's END-OF-SUNDAY value; `realized` is the end of YESTERDAY. On any day but Monday the two
    # sit on different boundaries, and after a rest day the measured side has decayed one EWMA
    # step (×41/43 = −4.65 %, past the 2 % dead-band) that the projection never took. Live: every
    # Tuesday after the Monday rest read the athlete as 4 % behind (plans 212–214 on 15 Sep: 82.0 vs
    # 85.7, the week 61.7 → 58.8 km; plan 230 on 22 Sep: 86.5 vs 90.4, 64.9 → 61.6 km), and the next
    # regen after a training day restored it. So the projection is rolled forward from the week's
    # end to yesterday over the PRIOR PLAN'S OWN laid daily TRIMP (rest = 0, the same `_ewma_step`
    # as the projector), never over today's own lay: a rest day the plan itself laid is not
    # under-response, and a laid day the athlete skipped still reads behind by exactly its load.
    week_end = _date(max(elapsed, key=lambda c: c[0])[0]) + timedelta(days=6)
    yday = td - timedelta(days=1)
    if yday > week_end:
        laid = {}
        for blk in (prior_plan or {}).values():
            if not isinstance(blk, dict):
                continue
            for w in blk.get("weeks") or []:
                for s in w.get("sessions") or []:
                    if s.get("date") and isinstance(s.get("trimp"), (int, float)):
                        laid[s["date"]] = laid.get(s["date"], 0.0) + float(s["trimp"])
        cur = week_end + timedelta(days=1)
        while cur <= yday:
            projected = _ewma_step(projected, laid.get(cur.isoformat(), 0.0), TAU_CTL)
            cur += timedelta(days=1)
        projected = round(projected, 1)
    ratio = realized / projected
    factor = 1.0 if ratio >= RESPONSE_ONTRACK else max(RESPONSE_MIN, round(ratio, 3))
    basis = ("measured fitness is tracking or ahead of projection — full ceiling" if factor >= 1.0 else
             f"measured CTL {realized} is {round(ratio * 100)}% of the projected {projected} — easing the ride")
    return {"factor": round(factor, 3), "realized": realized, "projected": projected,
            "ratio": round(ratio, 3), "basis": basis}


def _mark_load_integrity(w, zones):
    """Honesty pass over one finalized week. When the ACWR governor has clipped a plain long run below
    LONG_RUN_MIN_KM it's no longer a long run — relabel it a shakeout so the plan never calls a
    fitness-trivial session a 'long run', and in a BUILDING phase (zones supplied) flag the week so the
    UI can say the build intent was capped by recent fatigue instead of silently degrading. This ADDS
    NO LOAD — it never fights what the safety governor decided; it only tells the truth about the clip.
    Down AND taper/race weeks are exempt (deliberately light — a short long run there is the plan
    working, not a cap; flagging it would be a FALSE fatigue attribution, the opposite of honest).
    Quality long runs (long_mp/long_hm) are left alone: their structure is governed elsewhere. Mutates + returns w.

    §PRO21 — the km floor above catches a long run clipped to a STUB. A long run can also stop being
    one WITHOUT shrinking at all: when the week's budget pushes every easy day up to the same ceiling,
    the Sunday session is the longest run by 0.1 km and identical in every way that matters. Same lie,
    caught by a relative test instead of an absolute one — LONG_RUN_MIN_RATIO against the week's
    longest easy run. §PRO21's two levers in _distribute_week normally PREVENT this; the check is what
    remains honest for the week neither can fix — too few short easy days for the raise to clear the
    target inside `long_cap`, and no free day left to spread onto (a 3-run week is capped at ratio
    1.077 by construction). Deliberately NOT attributed to fatigue — the fatigue wording above is a false
    attribution here, the very failure this function exists to avoid: nothing was clipped, the week
    simply has no long run to offer yet."""
    intent = w.get("intent")
    if _is_down(w) or _is_taper(w):      # §P1 — the week's role field, not its sentence
        return w
    # §JR (0.26.1) — the governor crushed this week below even ONE honest run and the junk floor
    # shed everything rather than publish 0.0-km stubs (the old path laid a "0.0 km · long easy
    # run" here). An EMPTY building week must still say why — the same promise as the relabel
    # below: deliver load, or say why it couldn't. Two exemptions, both false attributions:
    # a met week's optional-rest card is the opposite story (the load is already run), and an
    # §AV away-shed week is empty because of TRAVEL — pre-§JR it laid nothing too, and a week
    # both away-shed and fatigue-crushed stays silent rather than guess which one to blame.
    if (not [s for s in w.get("sessions", []) if (s.get("kind") or "") != "rest"]
            and not (w.get("frequency_met") or w.get("volume_met") or w.get("av_shed"))):
        w["long_capped"] = True
        if zones is not None:                  # building phase (re-base is the pure-easy zones=None block)
            w["fatigue_capped"] = True
        return w
    longs = [s for s in w.get("sessions", []) if s.get("kind") == "long"]
    easies = [s for s in w.get("sessions", []) if s.get("kind") == "easy"]
    # ⚠ ORDER MATTERS, AND IT USED TO BE THE WRONG WAY ROUND. Two different weeks arrive here with a
    # long run under LONG_RUN_MIN_KM, and they need opposite explanations: one where FATIGUE crushed a
    # long run the week could otherwise have carried (the shakeout — the ACWR ceiling took it), and one
    # where the WEEK IS SIMPLY SMALL and nothing in it stands out (a re-base week of three 3 km runs).
    # The absolute test fired first and returned, so the second week was told "long run held back by
    # recent fatigue (ACWR ceiling)" — a cause that had nothing to do with it — and never got the
    # `long_flat` flag that says what actually happened. Latent as long as no fixture laid a week that
    # small; §TP's honest price reaches it (re-base wk6 fell 14.4 → 8.8 km, three 2.9 km runs), and
    # det/long-run-identity's cases (d)/(e) are written for exactly this pair.
    # The FLAT reading wins wherever it applies: "nothing here is meaningfully longer than anything
    # else" describes the week whether or not the long also happens to be under the floor, while
    # blaming fatigue is a claim about CAUSE that a flat week gives no evidence for.
    _long_km = (longs[0].get("km") or 0.0) if longs else 0.0
    _easy_km = max((s.get("km") or 0.0) for s in easies) if easies else 0.0
    _flat = bool(longs and easies and _easy_km and _long_km < LONG_RUN_MIN_RATIO * _easy_km)
    if longs and _long_km < LONG_RUN_MIN_KM and not _flat:
        s = longs[0]
        s["kind"] = "easy"
        s.pop("component", None)   # §T2 — a shakeout builds no component; don't claim economy
        s["note"] = "shakeout — long run held back by recent fatigue (ACWR ceiling)"
        w["long_capped"] = True
        if zones is not None:                  # building phase (re-base is the pure-easy zones=None block)
            w["fatigue_capped"] = True
        return w
    if _flat:
        s = longs[0]
        s["kind"] = "easy"
        s.pop("component", None)               # §T2 — no long run, so no economy component to claim
        s["note"] = ("easy run — no long run this week: at this week's volume and run count "
                     "no session comes out meaningfully longer than the others")
        w["long_flat"] = True
    return w


def _hard_share(sessions, total_trimp):
    """HIGH-INTENSITY (threshold+interval) work TRIMP as a share of the week's total — the engine's
    standard "hard" definition (HARD_ZONES, matching PHASE_HARD_CAP). The polarized floor holds when
    this stays ≤ (1 − POLARIZED_EASY_MIN). MARATHON-PACE is deliberately EXEMPT: the MP long-run finish
    is the build's specificity cornerstone (BUILD_LONG_FRAC), it's moderate not high-intensity, and the
    hard cap already excludes it — so §H2 polices true high-intensity erosion, never the MP finish."""
    if not total_trimp:
        return 0.0
    hard = sum(r["trimp"] for s in sessions for r in (s.get("reps") or [])
               if r.get("effort") == "work" and r.get("zone") in HARD_ZONES)
    return hard / total_trimp


# ── §LIMITS (0.58.0, PRODUCT_PLAN §4.2) — the body's limits as ONE object per week ──────────────
# The plan is "the most load the limits allow", and until now the limits were six boolean chips and
# an eq_km figure scattered across the week card. This publishes them as one block: each axis with
# its ceiling, what the week was laid at, the headroom, whether it BOUND the week, and the evidence
# basis of the ceiling (ENGINE_SCIENCE §10: L literature, A athlete-fitted, S structural) — so the
# page can say WHICH limit held this week and which numbers are inherited from one athlete.
# Additive: nothing here changes a prescription; every number is read off the values the governors
# already decided (det/golden-plans is byte-identical on the sessions).
# `risk` is a READ, not a model: the long-run-step axis is the one with a cohort behind it (Frandsen
# et al., Aarhus, n≈5,200 — sharp longest-run jumps predicted injury where weekly-mileage jumps did
# not), and the read says whether this week's long run sits inside that step. No probability is
# printed: one athlete with one injury event cannot calibrate one, and the plan must not pretend to.
RETIRE_ABSORB_MAX = 0.80     # §C (0.59.0) — a block absorbed at ≤ this fraction of its bar was not run: the deload is not owed
RETIRE_ACWR_HEADROOM = 0.10  # §C — the load ratio must sit at least this far under the regime's cap before a deload may be retired
RETIRE_AUTO_MIN_N = 10       # §C (decision (b)) — automatic mode needs this many scored 28-day CTL forecasts …
RETIRE_AUTO_BIAS = 0.20      # §C (decision (b)) — … with a median under-prediction of at least this fraction
BAR_DIVERGE_TOL = 0.10  # §P2 (0.59.0) — sheet ÷ intent bar beyond this on a LIVE non-race week is labelled; measured 0.92–1.00 (proposal §11)
LIMITS_LAID_TOL = 0.15  # km — the sheet rounds a capped bout to 0.1 km AFTER the cap; within this it still reads "within"
LIMITS_BASIS = {"acwr": "L", "long_step": "L", "long_max": "L", "eq_week": "A", "eq_session": "S", "tissue": "L",
                "chronic": "L", "week_km": "U",   # SH-72 — U: the athlete's own setting
                "block_km": "L"}                  # §BLOCK — Davis's cycle-to-cycle step


def _retire_mode(db):
    """§C, decision (b) — owner-confirmed until the 28-day CTL forecast has been scored RETIRE_AUTO_MIN_N
    times with a median under-prediction of at least RETIRE_AUTO_BIAS; automatic from then on, still
    under every cap. Read off the ledger's own rows (kind `ctl_week`, signed like score_ctl_week:
    positive = the athlete came out fitter than projected)."""
    try:
        rows = db.execute("SELECT predicted, err FROM track_record WHERE kind='ctl_week'").fetchall()
    except sqlite3.OperationalError:
        rows = []
    pcts = sorted(float(r["err"]) / float(r["predicted"]) for r in rows
                  if r["predicted"] and r["err"] is not None and float(r["predicted"]) > 0)
    n = len(pcts)
    med = (pcts[n // 2] if n % 2 else (pcts[n // 2 - 1] + pcts[n // 2]) / 2.0) if n else None
    auto = n >= RETIRE_AUTO_MIN_N and med is not None and med >= RETIRE_AUTO_BIAS
    return ("automatic" if auto else "confirm",
            {"n": n, "median_pct": (round(med, 3) if med is not None else None),
             "needs": {"n": RETIRE_AUTO_MIN_N, "median_pct": RETIRE_AUTO_BIAS}})


def _deload_record(db, week_start):
    """§C — the sticky decision for one week (a write-once `track_record` row, kind `deload`): the
    athlete's word, or the engine's own in automatic mode. None when nothing was decided."""
    try:
        r = db.execute("SELECT payload FROM track_record WHERE kind='deload' AND key=?",
                       (week_start,)).fetchone()
    except sqlite3.OperationalError:
        return None
    if not r:
        return None
    try:
        return json.loads(r["payload"]) if isinstance(r["payload"], str) else dict(r["payload"] or {})
    except (TypeError, ValueError):
        return None


def _deload_read(db, sh, idx, cur_start, today, prior_plan, ctl, atl, cap, permission):
    """§C (0.59.0, symmetry decisions (b)(c)(d)) — "this deload isn't owed". The periodizer has laid a
    positional down week that contains today; this governor decides whether the block before it was
    actually absorbed, and publishes every number it read. A retirement demotes the week to a LEVEL
    week (the volume the trajectory carried, governor-capped as any week is — never a build spike, and
    the deload's rest from intensity is kept: quality stays off). All four gates must hold:
      absorbed_frac ≤ RETIRE_ABSORB_MAX   the block's actual km over its bar (P2's intent_km): not run
      acwr ≤ cap − RETIRE_ACWR_HEADROOM   headroom under the regime's ceiling
      atl ≤ ctl                          not already in the hole
      permission.grant                   a FRESH POSITIVE check-in with no red evidence (B) — the
                                         load-bearing gate: a busy week and an illness week are
                                         identical in the activity stream; only the athlete's word
                                         separates them, so silence keeps the deload.
    The decision is STICKY (a write-once ledger row) so a token expiring mid-week cannot resurrect the
    deload; in confirm mode the row is the athlete's word (POST /api/plan/deload), in automatic mode
    the app banks the engine's own decision after the lay (`record_pending`)."""
    ws = (cur_start + timedelta(weeks=idx)).isoformat()
    j0 = 0
    for j in range(idx - 1, -1, -1):
        if sh[j].get("role") == "down":
            j0 = j + 1
            break
    prior_weeks = {}
    for k, v in (prior_plan or {}).items():
        if isinstance(v, dict) and isinstance(v.get("weeks"), list):
            for pw in v["weeks"]:
                if pw.get("start"):
                    prior_weeks[pw["start"]] = pw
    asked = ran = 0.0
    block = []
    for j in range(j0, idx):
        mon = cur_start + timedelta(weeks=j)
        if mon + timedelta(days=6) >= today:
            continue                                   # not elapsed — cannot be judged (kept for safety)
        pw = prior_weeks.get(mon.isoformat()) or {}
        intent = float(pw.get("intent_km") or sh[j].get("km") or 0.0)
        try:
            _, km = _current_week_actuals(db, mon)
        except sqlite3.OperationalError:
            km = 0.0
        km = float(km or 0.0)
        asked += intent
        ran += km
        block.append({"start": mon.isoformat(), "intent_km": round(intent, 1), "ran_km": round(km, 1)})
    absorbed = round(ran / asked, 3) if asked else None
    last = block[-1] if block else None
    absorbed_prior = (round(last["ran_km"] / last["intent_km"], 3) if last and last["intent_km"] else None)
    acwr = round(atl / ctl, 3) if ctl else None
    tok = permission or {}
    gates = {"absorbed": absorbed is not None and absorbed <= RETIRE_ABSORB_MAX,
             "acwr": acwr is not None and acwr <= round(cap - RETIRE_ACWR_HEADROOM, 3),
             "atl": ctl is not None and atl is not None and atl <= ctl,
             "readiness": bool(tok.get("grant"))}
    mode, bias = _retire_mode(db)
    record = _deload_record(db, ws)
    retired, source, pending, offer = False, None, False, False
    if record is not None:
        retired, source = bool(record.get("retired")), record.get("source")
    elif all(gates.values()):
        if mode == "automatic":
            retired, source, pending = True, "engine", True
        else:
            offer = True
    pct = (f"{round(absorbed * 100)} %" if absorbed is not None else "unmeasured")
    if retired:
        why = (f"deload retired ({source}): the block was absorbed at {pct} of its bar, load ratio "
               f"{acwr}, fatigue under fitness, a fresh positive check-in")
    elif record is not None:
        why = f"deload kept by the athlete (block absorbed at {pct} of its bar)"
    elif offer:
        why = (f"not owed by the numbers — block absorbed at {pct} of its bar, load ratio {acwr}, a fresh "
               f"positive check-in; owner-confirmed until the forecast bias earns automatic mode "
               f"(n {bias['n']}/{bias['needs']['n']})")
    elif not gates["absorbed"]:
        why = f"the block was absorbed ({pct} of its bar) — the deload is owed"
    elif not gates["acwr"]:
        why = f"load ratio {acwr} leaves no headroom under the cap {cap}"
    elif not gates["atl"]:
        why = "fatigue above fitness — already in the hole"
    else:
        why = "no fresh positive check-in — silence keeps the deload"
    return {"positional": True, "judged": True, "week": ws, "block": block,
            "absorbed_frac": absorbed, "absorbed_prior": absorbed_prior,
            "acwr": acwr, "ctl": round(ctl, 1) if ctl is not None else None,
            "atl": round(atl, 1) if atl is not None else None, "cap": cap,
            "gates": gates, "mode": mode, "bias": bias,
            "retired": retired, "offer": offer, "source": source, "record_pending": pending,
            "why": why, "readiness_why": tok.get("why")}


def _week_bar(*, intent_km, sessions, frozen=False, ran_km=None, lived_km=None):
    """§P2 (0.59.0, symmetry decision (a)) — BOTH denominators, named and published on every laid week.
    `intent_km` is the as-laid ramp bar: the governor basis (the C-test and every governor read).
    `sheet_km` is the session sheet the athlete reads day to day: the adherence basis. Where the two
    diverge the week says why, in a field, not a footnote: a race week's sheet includes the race; a
    frozen week's bar is what was asked when the week was first laid while its sheet is what was run;
    anything else beyond BAR_DIVERGE_TOL on a live week is labelled as such (proposal §11 measured
    0.92–1.00× where both are live). No behaviour change: nothing reads this yet — C will.

    §P2b (0.60.4) — a STRADDLING week passes `lived_km` with only its REMAINING sessions: the sheet is
    what was run so far plus what is still laid, the identity the header already keeps (§CARD2,
    km_done + km_ahead). Summing the lived days' as-laid km instead read 35.4 against a 59.4 bar on
    the live week of 2026-08-31 — every lived day had been run over its lay — and labelled the week
    "diverge" while its header said 54.6 km, 92 % of the bar. A prescription for a day already run
    is superseded by its actual (§PRO20b); the sheet says so too now."""
    sessions = sessions or []
    lived = float(lived_km) if lived_km is not None else 0     # int 0 keeps an untouched week byte-identical
    sheet = round(lived + sum((s.get("km") or 0.0) for s in sessions), 1)
    training = round(lived + sum((s.get("km") or 0.0) for s in sessions if not s.get("race")), 1)
    ratio = round(sheet / intent_km, 3) if intent_km else None
    if frozen:
        note = "frozen: the bar is what was asked when the week was first laid; the sheet is what was run"
    elif training != sheet:
        note = "race week: the sheet includes the race; the bar is the training ask"
    elif ratio is not None and abs(ratio - 1.0) > BAR_DIVERGE_TOL:
        note = f"the sheet and the bar diverge beyond {int(BAR_DIVERGE_TOL * 100)} %"
    else:
        note = None
    out = {"intent_km": intent_km, "sheet_km": sheet, "training_km": training, "ratio": ratio,
           "governor_basis": "intent_km", "adherence_basis": "sheet_km", "diverge": bool(note), "note": note}
    if ran_km is not None:
        out["ran_km"] = ran_km
    return out


def _week_limits(*, assertive, eff_cap, acwr_laid, clipped, long_cap, long_laid, long_bound,
                 eq_week_cap, eq_week_laid, eq_week_bound, eq_sess_cap, eq_sess_laid,
                 streak, streak_bound, ramp_cap, ctl_gain, race_week=False, streak_exempt=None,
                 long_max=None, ctl_gain_laid=None, ctl_gain_pre_race=None, week_km_cap=None,
                 week_km_laid=None, week_km_bound=False, week_km_carved=False, week_km_axis="week_km",
                 block_km_ref=None):
    def axis(name, ceiling, laid, bound, unit):
        if ceiling is None or laid is None:
            return None
        head = round(ceiling - laid, 2)
        return {"ceiling": round(ceiling, 2), "laid": round(laid, 2), "headroom": head,
                "binds": bool(bound), "basis": LIMITS_BASIS[name], "unit": unit}
    out = {"regime": "assertive" if assertive else "caution"}
    ran_over = False
    a = axis("acwr", eff_cap, acwr_laid, clipped, "ratio")
    if a:
        out["acwr"] = a
    # SH-72 — the athlete's weekly distance limit, on every regime (it is theirs, not a governor's).
    # It holds the week when the lay could not grow without crossing it (`week_km_bound`, read by the
    # caller on its own lay) or sits at it; a week run past it reads as over (the card's generic
    # `ran over`), since nothing takes back km already run.
    # §BLOCK — the same ceiling, published under `block_km` when the block step is the lower of the two
    _km_ax = axis(week_km_axis, week_km_cap, week_km_laid,
                  week_km_cap is not None and week_km_laid is not None
                  and week_km_laid <= week_km_cap + LIMITS_LAID_TOL
                  and (bool(week_km_bound) or week_km_laid >= week_km_cap - LIMITS_LAID_TOL), "km")
    if _km_ax:
        if _km_ax["binds"] and week_km_carved and week_km_laid < week_km_cap - LIMITS_LAID_TOL:
            _km_ax["carved"] = True   # held, and under it by a threshold run's km saving (the card says so)
        if week_km_axis == "block_km":
            _km_ax.update(ref=round(block_km_ref, 1) if block_km_ref is not None else None, step=BLOCK_PEAK_STEP)
        out[week_km_axis] = _km_ax
    if assertive:
        for name, ceiling, laid, bound, unit in (("long_step", long_cap, long_laid, long_bound, "km"),
                                                 ("eq_week", eq_week_cap, eq_week_laid, eq_week_bound, "eq-km"),
                                                 ("eq_session", eq_sess_cap, eq_sess_laid, False, "eq-km")):
            ax = axis(name, ceiling, laid, bound, unit)
            if ax:
                out[name] = ax
        if long_max:
            # §LRMAX — read in minutes (the time limb), with the km limb beside it; `long_max` is
            # `_long_max_read`'s dict, present whenever the week holds a training run.
            _lm_min = long_max.get("max_min", LONG_RUN_MAX_MIN)     # §LRDIST — the week's race
            out["long_max"] = {"ceiling": _lm_min, "laid": long_max["min"],
                               "headroom": _lm_min - long_max["min"], "binds": bool(long_max["binds"]),
                               "basis": LIMITS_BASIS["long_max"], "unit": "min",
                               "km": long_max["km"], "max_km": long_max.get("max_km", LONG_RUN_MAX_KM)}
        if streak is not None:
            out["tissue"] = {"streak": int(streak), "limit": MESO_MAX_HARD, "headroom": MESO_MAX_HARD - int(streak),
                             "binds": bool(streak_bound), "basis": LIMITS_BASIS["tissue"], "unit": "weeks"}
            if streak_exempt:
                # §MESO4 — a streak past its limit with `binds: false` needs its reason on the axis: the
                # peak phase is exempt from the forced deload (the taper is its recovery), so the count
                # keeps rising there and nothing fires. Said where the number is read.
                out["tissue"]["exempt"] = streak_exempt
                out["tissue"]["note"] = ("the peak phase is exempt from the forced deload: the taper is its "
                                         "recovery; the per-week ceilings still bind")
        if ramp_cap is not None and ctl_gain is not None:
            # SH-125 — over the ceiling through load already done, with Monday's own lay inside it: the
            # ceiling cut nothing from the days ahead, so the axis reads as exceeded, not as binding.
            # A race laid in the week carries its own load: ran-over is judged on the gain before it.
            _g = ctl_gain if ctl_gain_pre_race is None else ctl_gain_pre_race
            ran_over = (ctl_gain_laid is not None and _g > ramp_cap + 0.05
                        and ctl_gain_laid <= ramp_cap + 0.05)
            out["chronic"] = {"ceiling": round(ramp_cap, 2), "laid": round(ctl_gain, 2),
                              "headroom": round(ramp_cap - ctl_gain, 2),
                              "binds": (ctl_gain >= ramp_cap - 0.05) and not ran_over, "basis": LIMITS_BASIS["chronic"], "unit": "CTL/wk"}
    # the binding axis: the one that held this week, else the one with the least relative headroom
    # §LRMAX is never the week's `binding`: it holds one run and moves its km to the easy days, so the
    # week's size is still set by whichever governor names it here (the card reads `binding` as "the
    # limit that sized the week"). Its own axis carries `binds`, and the card names the hold there.
    # SH-72 — the athlete's own limit first: when it holds the week, it is the limit that sized it
    bound = [k for k in ("week_km", "block_km", "long_step", "eq_week", "acwr", "tissue", "chronic")
             if k in out and out[k].get("binds")]
    if bound:
        out["binding"] = bound[0]
    else:
        rel = {}
        _lm_held = bool((out.get("long_max") or {}).get("binds"))
        # SH-72 — the athlete's own limit is named only when it held the week, never as the nearest
        for k in ("acwr", "long_step", "eq_week", "eq_session", "chronic"):
            if k == "long_step" and _lm_held:
                continue                      # §LRMAX held the run; the step's headroom is not the story
            if k == "chronic" and ran_over:
                continue                      # SH-125 — it did not size the week; its headroom is load already done
            ax = out.get(k)
            if ax and ax["ceiling"]:
                rel[k] = ax["headroom"] / abs(ax["ceiling"])
        out["binding"] = min(rel, key=rel.get) if rel else None
    if "long_step" in out:
        ls = out["long_step"]
        out["risk"] = {"axis": "long_step", "cohort": "Frandsen et al., Aarhus", "n": 5200, "basis": "L",
                       "read": "above the +10 % step" if ls["laid"] > ls["ceiling"] + LIMITS_LAID_TOL else "within the +10 % step"}
        if race_week:                         # the race bout is the goal, not a training step — the axis
            out["risk"]["note"] = "race week: the race distance is the goal, not a step; the long-run read is the longest training bout"
    return out


def _swap_week_fields(a, b):
    """§PRO11 — swap two shape weeks' fields IN PLACE; each keeps its own position (`wk`)."""
    _MISS = object()
    for k in (set(a) | set(b)) - {"wk"}:
        av_, bv_ = a.get(k, _MISS), b.get(k, _MISS)
        a.pop(k, None); b.pop(k, None)
        if bv_ is not _MISS:
            a[k] = bv_
        if av_ is not _MISS:
            b[k] = av_


def _replay_pulled_deloads(shape, phase_start, prior_by_start, today):
    """§PULL (0.74.4) — A DOWN WEEK BROUGHT FORWARD AND LIVED IS THE BLOCK'S DOWN WEEK. §PRO11 swaps the
    shape's next down week into the week the streak tripped on, inside `generate_block`, on a shape
    that is rebuilt from the template at every regeneration. Once the pulled week has elapsed it is
    frozen and handed to no generator, so the swap is never taken again and the template's own down
    week is still standing at its position: the week after a pulled down week was laid as a second
    one. The record says what happened — the frozen week carries `deload_pulled` — so the swap is
    replayed on the fresh shape before anything reads it: the template's next down week moves to the
    lived week's position and the building week it displaced takes the position ahead, exactly as the
    plan read when the pull was taken. Lived weeks only; a today-onward week is decided from the
    streak in `generate_block`. No record, or a position the shape already has down ⇒ no change."""
    from datetime import timedelta
    for i, w in enumerate(shape):
        mon = phase_start + timedelta(weeks=w["wk"] - 1)
        if mon + timedelta(days=6) >= today:
            continue
        rec = (prior_by_start or {}).get(mon.isoformat()) or {}
        if not rec.get("deload_pulled") or _is_down(w):
            continue
        nxt = next((j for j in range(i + 1, len(shape)) if _is_down(shape[j])), None)
        if nxt is not None:
            _swap_week_fields(w, shape[nxt])
            _reseat_specific(shape)            # §ROT — the swap reordered the quality weeks


def generate_block(shape, block_start, ctl0, atl0, easy_pace_sec, adjust=None, zones=None, today=None,
                   week_actuals=None, regime="caution", ride_cap=ACWR_SOFT,
                   consec_hard=0, last_nondown=None, soft_ctl_floor=None, recent_longs=None,
                   recent_eq=None, week_actual_long=None, week_actual_eq=None, week_actual_seq=None, blocked=None,
                   recent_session_eq=None, today_trimp=None, today_run=None, pinned_past=None, prev_tail=0,
                   race=None, day_series=None, week_race_km=None, block_km_cap=None, block_km_ref=None):
    """Phase-agnostic week-by-week generator (§6f) — the engine's core build machinery, shared by
    the re-base and (next) the Base/Build/Peak/Taper phases. Grows load across `shape`'s weeks,
    bounding each week's *ramp* so projected end-of-week ACWR stays under the soft cap, and carries
    CTL/ATL forward so phases CHAIN (each starts from the prior phase's end state). ACWR is a ratio
    (ATL/CTL), so the controllable lever is the week-over-week increase, not absolute scale — we cap
    each week against the carried-forward CTL/ATL and take min(volume intent, ACWR-allowed).
    Weeks are rolling 7-day windows from `block_start`; `_run_days` are offsets into that window, so
    a mid-week start just shifts the whole grid, keeping run spacing. `adjust` is an already-CLAMPED
    qualitative directive (§6c) applied to in-window days — it can only *reduce* load (multiplier
    ≤ 1), so it never breaches the ACWR ceiling. `shape` weeks need {wk, km, runs, long, strides};
    an optional `quality` list per week (§6f Step C) carves a polarized hard slice when `zones`
    (the pace-zone dict) is supplied — without it the block stays pure easy (the re-base path).
    Any extra keys pass through onto each generated week.

    `today` (§6o — within-week awareness) enables PARTIAL handling of the one week that straddles it:
    the seed (ctl0/atl0 = today's snapshot) already embodies what was done earlier this week, so the
    elapsed days are kept verbatim for matching/display while only TODAY-ONWARD days are governed and
    projected from today (model A — no double-count). "Verbatim" is what `pinned_past` finally makes
    true: this docstring claimed it from the start, but the elapsed slice was cut from a FRESH re-lay
    of the whole week, so it silently tracked today's intent (§PAST — see `_pinned_sessions`). Pass
    `(pinned, covered)` from there and each already-lived day shows the prescription that was in force
    on it; default None ⇒ the old re-lay, so every direct-fixture caller stays byte-identical. Since
    §6o-QF a quality session whose laid day is still AHEAD keeps that day, pinned with its kind; the
    rest of the remainder is generated EASY (a missed quality day — one whose day has already passed —
    is still never crammed into the back of the week). Load already done this week therefore shrinks
    the remaining allowance, and the EOW ACWR ceiling still holds. §6o-B: when `week_actuals` is supplied, the km already RUN
    this week is also charged against the week's km intent (one-way — it only ever reduces the
    remainder), so an over-run week stops laying sessions on the remaining days instead of
    re-prescribing volume as if the week were fiction. Default None = full-week behaviour.
    §PRO20b — `today_trimp` (default None ⇒ byte-identical) is the TRIMP actually recorded today. With
    the §PRO20 seed stopping at end-of-yesterday, today's load would otherwise reach the projection
    only via today's prescription, which is moot once the athlete has run. Applied as a FLOOR on today's
    projected load, so it can only ever tighten the governor — never as a change to what is laid.
    §WKMEAN (0.68.2) — `day_series` (default None ⇒ byte-identical) is {date: whole-body TRIMP} for the
    lived days; the straddling week hands its days before today to the remainder search so the
    shape-neutral reading spans the whole week, not the days left to place."""
    # §PRO11 — the forced-deload pull swaps two weeks' fields IN PLACE on these dicts; `generate_rebase`
    # hands in `REBASE_SHAPE[:n]`, a shallow slice of a MODULE constant, so an in-place swap would
    # mutate REBASE_SHAPE itself for every later caller. A fence, not a behaviour change: byte-identical
    # (det/golden-plans, det/clock-purity) because the swap never fires on the re-base block today — it
    # needs the assertive regime, which the re-base path doesn't run.
    shape = [dict(w) for w in shape]
    from datetime import timedelta
    _sh = _SHADOW.get()
    for w in shape:                       # SH-142 — the athlete's ceiling, before any week is laid
        if w.get("runs") is not None and _cap_runs(w["runs"]) != w["runs"]:
            w["runs_uncapped"] = w["runs"]   # §AV reads it: a cap must never raise an away week's share
            w["runs"] = _cap_runs(w["runs"])
        # the capped plan: a week is the ceiling's when the uncapped road LAID more runs than it allows (a
        # §REST2 spread to 6 on a 5-run template at a ceiling of 5 laid easy runs of 17.5 km where the road's
        # are 14.7: golden mid-base at 5, today 29 Jun, third refutation). A template the ceiling lowered
        # stays lowered even when the road laid within
        # it: its days are not the road's, and without the ceilings its runs grew past the road's
        if _sh is not None and _cap() is not None and w.get("runs") is not None and w.get("wk"):
            _n = _sh.get(("runs", (block_start + timedelta(weeks=w["wk"] - 1)).isoformat()))
            if _n is not None and _n > _cap():
                w["runs_uncapped"] = max(w.get("runs_uncapped") or w["runs"], _n)
    weeks = []
    ctl, atl = ctl0, atl0
    TRIMP_PER_KM = (easy_pace_sec / 60.0) * EASY_TRIMP_PER_MIN
    clipped_any = False
    # §PRO2 — regime: "caution" (default) = today's exact behaviour (`chosen = min(intent, ceiling)`),
    # byte-identical. "assertive" RIDES the layered ACWR + CTL-ramp ceiling (`chosen = ceiling`) on
    # non-down weeks, so the plan USES the safe headroom instead of a timid fixed ramp; down weeks keep
    # a proportional 3:1 trough off the realised (ceiling-ridden) trajectory, not the fixed-ramp km.
    assertive = regime == "assertive"
    ramp = CTL_RAMP_MAX if assertive else None
    # §PRO5 — assertive rides up to `ride_cap` (the self-calibrating shape-response cap ≤ ACWR_SOFT): full
    # ceiling when the athlete's tracking/ahead of projection, eased toward it when the athlete's data shows the athlete's not keeping
    # up. Caution always governs to ACWR_SOFT (its min(intent,allowed) is unchanged). Safety is preserved:
    # ride_cap ≤ ACWR_SOFT, so riding it is always at or under the safe ceiling.
    eff_cap = ride_cap if assertive else ACWR_SOFT
    # §PRO2/§PRO6 — `last_nondown` (down-week trough anchor) and `consec_hard` (consecutive near-ceiling
    # streak) are THREADED IN from the caller, so they carry ACROSS phase boundaries (each phase is a
    # separate generate_block call). Without threading the streak reset every phase and a phase that opened
    # on a down week lost its trough anchor — both fixed by accepting + returning the carry state.
    # §PRO9 — `recent_longs` seeds the long-run progression window (recent ACTUAL long runs + the caller's
    # frozen weeks); `blk_longs`/`blk_eqs` extend it in-phase, so the cap sees a continuous trailing max.
    # The straddling week contributes TRUTH-aware values (`week_actual_long`/`week_actual_eq` — what was
    # really run so far, plus the governed remainder): its elapsed planned days are display-only and may
    # never anchor the +10% step (the athlete may have out- or under-run them).
    # §PRO20b — today's ACTUAL load, as a floor on today's PROJECTED load. Built once and handed to
    # every week: `_project_week` range-checks it against the week it is rolling, so only the week
    # whose window contains today can ever match — the others are byte-identical. Deliberately NOT
    # scoped to the §6o straddle branch: `wk_start_d < today` is false when the week STARTS today, so a
    # Monday regeneration takes the full-week path and would have kept the defect one day a week.
    # (SH-68: a week that starts today with load already recorded is now laid by the straddle branch,
    # so on the full-week path the floor only ever meets a week it cannot reach.)
    act_floor = ({today.isoformat(): float(today_trimp)} if (today and today_trimp) else None)
    seed_longs = list(recent_longs or [])
    seed_eq = list(recent_eq or [])            # §3.1 — trailing weekly eq_km (biomechanical chronic baseline)
    seed_seq = list(recent_session_eq or [])   # §PRO17 — trailing LARGEST-SESSION eq_km, same window
    blk_longs, blk_eqs, blk_seq = [], [], []   # per-week window contributions, appended as weeks finalize
    for wi, wk in enumerate(shape):
        wk_start_d = block_start + timedelta(weeks=wk["wk"] - 1)
        wk_start = wk_start_d.isoformat()
        intent_trimp = wk["km"] * TRIMP_PER_KM            # easy-equivalent volume intent, in TRIMP
        # SH-72 — the athlete's weekly distance limit; §BLOCK — or the block step, whichever is lower
        # (`block_km_cap` None ⇒ the athlete's limit alone, byte-identical)
        _km_cap, _km_axis = _week_km_ceiling(block_km_cap)
        _km_skip = _week_km_skip(race, wk_start_d) if _km_cap is not None else frozenset()   # …races excluded
        # §AV — away days inside this week's window re-lay the run-day slots (and may SHED runs when
        # nothing legal remains). `blocked` is a set of ISO dates from the availability table; None/
        # no-intersection ⇒ av_days stays None and every path below is byte-identical.
        av_dates, av_days, av_off, av_shed = None, None, None, 0
        if blocked:
            wk_end = (wk_start_d + timedelta(days=6)).isoformat()
            av_dates = sorted(d for d in blocked if wk_start <= d <= wk_end)
            if av_dates:
                av_off = [(_date(d) - wk_start_d).days for d in av_dates]
                av_days, av_shed = _av_run_days(wk["runs"], av_off)
            else:
                av_dates = None
        av_frac = _av_share(wk, av_days, av_shed, av_off)
        is_down = _is_down(wk)
        is_taper = _is_taper(wk)
        is_peak = _week_phase(wk) == "peak"      # §P1 — the field, not the sentence's prefix
        # §PRO6 — force a deload when too many near-ceiling building weeks have stacked up without one.
        # EXCLUDE the PEAK/sharpen phase: it always flows straight into the taper, which IS the recovery,
        # so an extra forced deload there is redundant and would shed race fitness right before race day
        # (the limiter's real job is the long base/build grind). consec_hard still counts through peak,
        # but the taper resets it — the peak rides uninterrupted into the taper as designed.
        # §PULL (0.74.4) — DECIDED ABOVE THE STRADDLE BRANCH, FOR BOTH PATHS. The decision reads the
        # streak carried in from the lived weeks and the shape, neither of which moves inside a week,
        # so it belongs to the WEEK, not to the day the plan is regenerated on. It used to sit below
        # the straddle branch, which `continue`s: a week whose Monday lay was a pulled down week was
        # laid again from Tuesday on as the shape's building week, and the down week went back where
        # the shape had it (live, plans 281 → 282, 28 → 29 Sep 2026: Monday's 54.3 km easy week read
        # 68.5 km with 10×3 min VO₂ on the Tuesday and a 24.3 km MP long run on the Sunday, the
        # streak standing at 4 of 4 and no input changed).
        streak_in = consec_hard                    # SH-56 — the streak the week came in with, before the deload resets it
        forced_deload = _shadow_replay(("deload", wk_start), lambda: bool(   # SH-142 — the road's decision
            assertive and not is_down and not is_taper and not is_peak
            and last_nondown and consec_hard >= MESO_MAX_HARD))
        # §PRO11 — re-phase, don't stack: §PRO10 makes every riding week near-ceiling by construction,
        # so the streak trips on schedule; if the SHAPE already provides a down week later in this
        # block, pull it forward (swap the two weeks' fields) instead of inserting an EXTRA trough —
        # the meso keeps one recovery per cycle and the displaced building week keeps its quality.
        # No down week ahead ⇒ the original forced deload stands (the no-recovery backstop).
        deload_pulled = False
        if forced_deload:
            nxt = next((j for j in range(wi + 1, len(shape))
                        if _is_down(shape[j])), None)
            if nxt is not None:
                _swap_week_fields(wk, shape[nxt])
                _reseat_specific(shape, wi)        # §ROT — the swap reordered the quality weeks
                is_down, forced_deload, deload_pulled = True, False, True
                intent_trimp = wk["km"] * TRIMP_PER_KM      # re-derive from the swapped-in down week
                if av_off:                                  # §AV — day slots follow the new run count
                    av_days, av_shed = _av_run_days(wk["runs"], av_off)
                    av_frac = _av_share(wk, av_days, av_shed, av_off)
        # §6o — the week that STRADDLES today: keep elapsed days, govern only today-onward (easy).
        # SH-68 — and the week that STARTS today once today carries load (a run, or any recorded
        # TRIMP). The full-week path below re-laid the whole week from scratch with today's actual
        # floored into it, while the next morning's regeneration takes this branch, keeps Monday's
        # days ahead and judges them against the ceiling: after an unplanned run on a Monday rest day
        # the two lays disagreed on every day ahead with no new input between them. A day with load
        # is a lived day whatever its weekday, so the week's first day is handled as every other day
        # is (`today_off` 0, the run-today rules of §LRH-2). A Monday with nothing recorded is still
        # Monday's own lay, on the full-week path.
        if today and (wk_start_d < today <= wk_start_d + timedelta(days=6)
                      or (today == wk_start_d and (act_floor or today_run))):
            today_off = (today - wk_start_d).days
            # §WKMEAN (0.68.2) — the week's LIVED days, for the shape-neutral reading (the mechanism
            # is in `_project_week`). Whole-body TRIMP per calendar day, rest days at 0, today excluded:
            # today is rolled and charged through `act_floor`. None when the caller has no series
            # (dets and goldens without one) ⇒ the search reads the remainder alone, as before.
            lived = ({(wk_start_d + timedelta(days=i)).isoformat():
                      float(day_series.get((wk_start_d + timedelta(days=i)).isoformat(), 0.0) or 0.0)
                      for i in range(today_off)} if day_series is not None else None)
            # §WKMEAN2 (0.70.2) — THE WEEK'S INTENT IS BOUNDED FROM THE WEEK-START STATE. The full-week
            # search below rolls Monday→Sunday, so its seed must be the state at the END OF SUNDAY; on a
            # straddling day (ctl, atl) is the §PRO20 end of YESTERDAY, which already holds the lived
            # days. Rolling the week again from there anchors the chronic ceiling (`ramp_max`: +5 CTL
            # over the WEEK) on a moving point: after the Monday rest the anchor had decayed by 2/43, so
            # Tuesday's regeneration bounded the week at 86 + 5 where Monday's had bounded it at 91 + 5
            # (plans 229 → 230, 22 Sep 2026: 738.9 → 681.2 TRIMP, 68.4 → 63.0 km, the days ahead cut
            # 3.9 km for a 0.6 km over-run), and after a training day the anchor rises and the week is
            # allowed the lived gain PLUS five. `ws_ctl`/`ws_atl` — read back from the seed with
            # `_ewma_unstep`, the §WKMEAN read — recover that fixed point. The intent is the plan as the
            # Monday regeneration computes it: lived days are neither charged (a missed day is not made
            # up, `prorate` drops its share) nor floored (a skipped lay is not fiction against the
            # ceiling — a floor on the straddle-regen-day fixture cut Sunday's long run to 10.4 km for a
            # Monday run the athlete never did); the remainder search prices what was actually run
            # (real seed, `roll_from=today`, `act_floor`, `lived_trimps`, all unchanged below). Since §SEED6
            # the seed is the engine's own state while Runalyze agrees to rounding, so the un-stepped
            # anchor is the Sunday state to float precision (measured: un-stepping vs reading the Sunday
            # state directly differed by 0.0 over 3 days). `lived` is None when the caller has no series ⇒ byte-identical.
            ws_ctl, ws_atl = ctl, atl
            if lived:
                for _d in sorted(lived, reverse=True):
                    ws_ctl = _ewma_unstep(ws_ctl, lived[_d], TAU_CTL)
                    ws_atl = _ewma_unstep(ws_atl, lived[_d], TAU_ATL)
                # a true cold start un-steps to zero; float noise must not hand the search a
                # negative fitness (the cold-start golden read −0.01 / −0.02)
                ws_ctl, ws_atl = max(0.0, ws_ctl), max(0.0, ws_atl)
            # §LRH-2 (0.60.5) — A DAY ALREADY RUN IS LIVED, NOT LAID. The nightly regeneration runs after
            # the evening run, so on the daily path `today` is a day with a logged run; it stayed a
            # remainder slot, the lay put a session on it, §JR shed that session because the long run's
            # aim took the budget, and the shed day's budget folded into the long run — so the long run
            # read 14.6 km on Saturday's regeneration and its own 13.3 km rung on Sunday's, for the same
            # week and the same runs. A run-today joins the lived days (its actual is charged through
            # `actual_floor` either way, and §CARD2 already counts it at what was run); the remainder
            # lays only the days still ahead. `today_run` is its own argument, not `today_trimp`: the
            # floor is whole-body load and goes into the PROJECTION only (§PRO20b, det/today-actual);
            # "a run is logged today" is a fact about the sheet. Callers that pass none (dets,
            # goldens) keep the old lay ⇒ byte-identical; the app passes what the activities say.
            _today_run = bool(today_run)
            # SH-68 — the earliest day the remainder may PLACE a session (the §REST spread, a moved
            # run). A day with load already recorded is lived like yesterday, so the night's lay may
            # not hand it a NEW session the next morning's lay could not: without this the evening
            # regeneration could spread an easy run onto the day just run (or just cross-trained), and
            # the next morning read it back from history as a prescription nobody had been given. A
            # run still laid on today (cross-training only, `rem` keeps it) is not a placement and stays.
            _free_from = today_off + (1 if (_today_run or act_floor) else 0)
            # §PRO13 — the straddling week's INTENT is the one this regime actually lays, not the
            # skeleton. §6o/§6o-B were written against the caution model (`chosen = min(intent,
            # allowed)`), where `wk["km"]` IS the intent. §PRO2's assertive regime RIDES the ceiling
            # (`chosen = allowed`), so on an assertive week `wk["km"]` understates the real intent by
            # ~40% — and every mid-week regeneration silently re-laid the current week at the caution
            # shape, then let that dip propagate: the light week depresses projected CTL, forward
            # volume is CTL-responsive, and the whole road to the race shifts down (measured on my
            # 2026-07-28 DB: 740 → 653 km, race-day CTL 59 → 54, finish 4:50:22 → 5:01:32 — purely
            # from regenerating on a Tuesday instead of a Monday).
            # This computes the SAME target the full-week path below would choose, and uses it as the
            # basis for the elapsed display, the §6e-FREQ/§6o-B "already covered" tests, and the
            # remainder prorate. It moves the INTENT only — `chosen = min(prorate, allowed)` still
            # binds the remainder to the today-onward ACWR ceiling, so no safety bound is relaxed.
            # §PULL (0.74.4) — §PRO6/§PRO11 (forced deload / re-phase) ARE reproduced on this week,
            # decided above the branch from the same carried streak the Monday lay read: `wk` is
            # already the swapped-in down week when the shape had one to bring forward, and
            # `forced_deload` stands when it had none (a recovery trough, pure easy).
            # Caution keeps `intent_trimp`/`wk["km"]` verbatim ⇒ byte-identical.
            # §PRO9 — the straddle path never received the long-run progression cap: every call below
            # went out without it, so the "+10% over the trailing-4wk longest" promise was simply not
            # kept on the one week a mid-week regeneration actually lays (measured on my 2026-07-28
            # plan 65: trailing longest 8.5 ⇒ cap 9.35, laid 10.5). Same expression as the full-week
            # path, assertive-only ⇒ caution byte-identical.
            # §STRAD — and the same is true of the two BIOMECHANICAL ceilings, which is why all three
            # are hoisted ABOVE §PRO13's governor call below. The full-week path's own comment states
            # the rule ("hoisted above the governor call because they are now INPUTS to it rather than
            # a post-hoc reshape test"); the straddle path computed only the long cap, and only after
            # the call that needed it. Same expressions as the full-week path, assertive-only.
            _trailing = [x for x in (seed_longs + blk_longs)[-LONG_RUN_STEP_WINDOW:] if x]
            long_km_cap = (round(LONG_RUN_STEP_CAP * max(_trailing), 1)
                           if (assertive and _trailing) else None)
            _trailing_eq = [x for x in (seed_eq + blk_eqs)[-BIO_EQ_WINDOW:] if x]
            _bio_cap = (BIO_EQ_STEP * max(_trailing_eq)) if (assertive and _trailing_eq) else None
            _trailing_seq = [x for x in (seed_seq + blk_seq)[-BIO_EQ_WINDOW:] if x]
            _session_eq_cap = (SESSION_EQ_STEP * max(_trailing_seq)) if (assertive and _trailing_seq) else None
            wk_intent_trimp, wk_intent_km = intent_trimp, (wk.get("km") or 0)
            # SH-69 — Monday's tune-up, as Monday's full-week path laid the week around it: a race still
            # ahead, or one already run this week (`lived`), so the days ahead keep Monday's sizes after it
            _tu_mon = _tuneup_in_week(race, wk_start_d, lived=True)
            if _tu_mon is not None and _km_cap is not None:   # …and SH-72's limit leaves its day out, as then
                _km_skip = _km_skip | frozenset([str(_tu_mon["date"])[:10]])
            if assertive and not _is_taper(wk):
                _sd, _sp = (_is_down(wk) or forced_deload), _week_phase(wk) == "peak"   # §P1, §PULL
                _prog = ((1 + PROG_RAMP) * last_nondown
                         if (last_nondown and eff_cap >= ACWR_SOFT - 1e-9
                             and not _sd and not _sp) else None)
                # §STRAD — THE CAPS ARE PART OF THE QUESTION, NOT A LATER REVIEW OF THE ANSWER.
                # Without `session_eq_cap`/`week_eq_cap` this search ran with `_bio_on` False, and
                # `_peak_governs` is `not (shape_neutral and _bio_on)` — so the per-day PEAK ACWR
                # brake that §PRO17 deliberately stood down for assertive weeks was silently RE-ARMED
                # on the one week a mid-week regeneration lays. Measured on my 2026-09-01 plan, week
                # 08-31: the same call answered 409.1 without the caps and 647.2 with them, against
                # the 633.0 the full-week path had answered on the Monday. The week's intent collapsed
                # 56.3 → 36.4 km, the remainder was prorated against the collapse, the week's projected
                # end-of-week ACWR read 0.953 where Monday read 1.294 — under NEAR_CEILING_ACWR — and
                # §PRO6's near-ceiling streak reset mid-ride. The forced deload never tripped and the
                # down week slid from 09-14 to 10-05: two down weeks SEVEN apart where the Monday
                # regeneration laid three, four apart. Which DAY the plan is regenerated on had
                # re-phased the deload road, which is the exact invariant the fold below claims.
                # §PRO17's rule, restated: search the week that will actually be LAID, caps and all.
                _fgov_kw = dict(ramp_max=ramp, soft_ctl_floor=soft_ctl_floor,
                                days_override=av_days, av_blocked=av_off,
                                prog_floor=_prog, shape_neutral=assertive,
                                session_eq_cap=_session_eq_cap,   # §STRAD — §3.1/§PRO17
                                week_eq_cap=_bio_cap,             # §STRAD — §3.1
                                long_km_cap=long_km_cap,          # §STRAD — §PRO9
                                actual_floor=None, ladder=True,   # §PRO24 — §WKMEAN2: the
                                #        plan as Monday computes it, no lived-day floor
                                prev_tail=prev_tail,   # §REST
                                week_km_cap=_km_cap, week_km_skip=_km_skip)   # SH-72 — Monday's whole week
                _full_allowed = _intent_trimp(ws_ctl, ws_atl, wk, wk_start, easy_pace_sec, eff_cap, zones, site="strad",
                                                **_fgov_kw)
                # a down week with no anchor yet aims at the shape's reduced intent, as Monday does
                _target = ((BUILD_DOWN_FRAC * last_nondown) if (_sd and last_nondown)
                           else (intent_trimp if _sd else _full_allowed))
                wk_intent_trimp = min(_target, _full_allowed)
                wk_intent_km = wk_intent_trimp / TRIMP_PER_KM
                _full_trimp = wk_intent_trimp
            else:
                # SH-103 — caution, and the assertive taper: Monday lays `min(intent, allowed)`, the
                # designed shape held to the ceiling. `full` took the shape's intent unclipped, so
                # on a week the ceiling cuts the days ahead were laid heavier than Monday laid them
                # (and the §H1/§H2 rescue below had to stay off on them). Same search as Monday's,
                # from the week-start state with no lived-day floor (§WKMEAN2); caution passes no caps.
                _fgov_kw = dict(ramp_max=ramp, soft_ctl_floor=soft_ctl_floor,
                                days_override=av_days, av_blocked=av_off,
                                prog_floor=None, shape_neutral=assertive,
                                session_eq_cap=_session_eq_cap, week_eq_cap=_bio_cap,
                                long_km_cap=long_km_cap,
                                actual_floor=None, ladder=assertive,
                                prev_tail=prev_tail, week_km_cap=_km_cap, week_km_skip=_km_skip)   # SH-72
                _full_allowed = _intent_trimp(ws_ctl, ws_atl, wk, wk_start, easy_pace_sec, eff_cap, zones, site="strad",
                                                **_fgov_kw)
                _full_trimp = min(intent_trimp, _full_allowed)
                if assertive:
                    # the taper publishes and charges what Monday laid (§PRO25's `chosen`); caution keeps
                    # the skeleton, as Monday publishes it, for the §6o-B charge, the covered tests and
                    # the sentence — the clipped lay would turn a small over-run into a re-lay (§JR then
                    # collapsed the days ahead into one 7.7 km run, peak 1.338)
                    wk_intent_trimp = _full_trimp
                    wk_intent_km = wk_intent_trimp / TRIMP_PER_KM
            _sc = _shadow_charge(wk, wk_start, _full_trimp)   # SH-142 — Monday's charge, the uncapped road's
            if _sc != _full_trimp:
                _full_trimp = _sc
                if assertive:
                    wk_intent_trimp = _full_trimp
                    wk_intent_km = wk_intent_trimp / TRIMP_PER_KM
            _tu_mon_kw = _tuneup_kw(_tu_mon, _full_trimp, easy_pace_sec)   # SH-69 — Monday's tune-up search
            _tu_took = 0.0                     # SH-69 — the training the race took (the trough anchor's)
            if _tu_mon_kw:
                _tu_hi = _full_trimp
                _full_trimp = _intent_trimp(ws_ctl, ws_atl, wk, wk_start, easy_pace_sec, eff_cap, zones,
                                            site="strad_tu", race_hi=_full_trimp, **_tu_mon_kw, **_fgov_kw)
                _tu_took = _tu_hi - _full_trimp
                if assertive:                  # the intent follows Monday's charge, as `chosen` there
                    wk_intent_trimp = _full_trimp
                    wk_intent_km = wk_intent_trimp / TRIMP_PER_KM
            _full_lay = lambda t, **kw: _distribute_week(
                wk, wk_start_d, t, easy_pace_sec, (None if forced_deload else zones), **{   # §PULL — §PRO6/E
                    "days_override": av_days, "av_blocked": av_off,
                    "long_km_cap": long_km_cap, "ladder": assertive,   # §PRO24
                    "prev_tail": prev_tail,   # §REST
                    "carve_eq_cap": _bio_cap,   # §ROT — the ceiling Monday's lay had
                    "carve_race_offs": _race_offsets(race, wk_start_d), **kw})
            # SH-112 — the stepped total is Monday's decision, judged on Monday's own lay (`av_days`,
            # which §REST2 may re-lay). SH-104 — keep that final lay: re-distributing it on the template's
            # days can discard a frequency re-lay or lighten the week. The remainder takes the actual days.
            full_judge = dict(ctl=ws_ctl, atl=ws_atl, wk=wk, start=wk_start, cap=eff_cap,
                              ramp_max=ramp, soft_ctl_floor=soft_ctl_floor,
                              prog_floor=(_prog if assertive and not _is_taper(wk) else None),
                              shape_neutral=assertive, session_eq_cap=_session_eq_cap,
                              week_eq_cap=_bio_cap, long_km_cap=long_km_cap, actual_floor=None,
                              week_km_cap=_km_cap, week_km_skip=_km_skip,   # SH-72
                              **_tu_mon_kw)   # SH-69 — Monday's lay is judged with its tune-up, as Monday's was
            full_breaches = lambda sess, day_trimps, t: _lay_breaches(
                sess=sess, dt=day_trimps, charge=t, **full_judge)
            if av_frac < 1.0:
                # §AV (SH-74) — Monday's lay scales the governed week by the shed prorate, on every
                # regime and on taper weeks too; without it `full` spread the un-shed week over the
                # days left and the days ahead grew from the second day of an away week on. SH-122 —
                # Monday's share (_av_keep), read at Monday's charge on Monday's lay and judge.
                _keep = _shadow_replay(("avkeep_strad", wk_start),   # SH-142 — as the full-week path
                                       lambda: _av_keep(_full_lay, _full_trimp, av_days, av_frac, full_breaches))
                wk_intent_trimp *= _keep
                wk_intent_km = wk_intent_trimp / TRIMP_PER_KM
                _full_trimp *= _keep
                _tu_took *= _keep                # SH-69
            # §PRO15 — the long run's aim for THIS week: the distance the full-week path below would
            # lay at this intent. The remainder is governed as a share of what is LEFT, so without an
            # aim an over-run early week demotes its long run proportionally — and because the §PRO9
            # window takes the max over the laid long runs, that shrunken Sunday then caps the next
            # four weeks' long runs too (a one-week dip costs ~7 weeks at +10%/wk to climb back).
            # Assertive-only, like the cap that bounds it: on caution there is no cap, and an
            # unclipped aim would be the wrong half of the pair.
            long_km_aim = None
            if assertive:
                _lw = min((wk["long"] / wk["km"]) if wk["km"] else 0.0,
                          _long_share_cap(wk, zones))      # §PRO26
                long_km_aim = _lw * wk_intent_km
            full, _full_dt, _full_trimp, _full_stepped, _full_moves = _lay_within_ceiling(
                _full_lay,
                _full_trimp,
                full_breaches,
                swap=dict(judge=full_judge, av_blocked=av_off, prev_tail=prev_tail,
                          race_offsets=_race_offsets(race, wk_start_d), adjust=adjust),
                jr=True)   # SH-122 — Monday's choice of shape, made again
            _km_held = _week_km_held(_full_lay, _full_trimp, _km_cap, _km_skip)   # SH-72 — Monday's lay, held?
            offsets = sorted((_date(s["date"]) - wk_start_d).days for s in full
                             if (s.get("kind") or "") != "rest" and (s.get("km") or 0) > 0)
            rem = [o for o in offsets if o > today_off or (o == today_off and not _today_run)]
            for _move in _full_moves:
                full, _full_dt = _move_lay_session(full, _full_dt, _move["from"], _move["to"])
                _source_off = (_date(_move["from"]) - wk_start_d).days
                _target_off = (_date(_move["to"]) - wk_start_d).days
                rem = [o for o in rem if o != _source_off]
                if (_target_off > today_off or (_target_off == today_off and not _today_run)) \
                        and _target_off not in rem:
                    rem.append(_target_off)
            rem.sort()
            if _full_stepped and assertive:
                wk_intent_trimp = _full_trimp
                wk_intent_km = wk_intent_trimp / TRIMP_PER_KM
            _mon_chosen = _full_trimp      # Monday's `chosen`: the budget `full` is laid at (SH-103)
            full = _uncarve_eased(full, adjust, wk, easy_pace_sec)   # §ROT — as Monday's lay does
            if zones and not forced_deload and any(_is_carved(x) for x in full):
                # §ROT — `full` is Monday's lay, so it takes Monday's un-carve decision too (§H2 below:
                # the check-in applied, then the floor). Everything downstream reads `full` — the
                # §DAYSHARE copies, the q_ahead pins, and the re-laid elapsed day of a run-today, which
                # becomes the day's HISTORY at night (`_pinned_sessions` takes the newest plan made on
                # or before the date). Un-carving only the remainder showed a Thursday run easy all
                # morning as a threshold run that evening, and saved it so.
                _fa = _apply_adjustment([dict(x) for x in full], dict(_full_dt), adjust)
                if _hard_share(_fa["sessions"], sum(_fa["dt"].values())) > 1.0 - POLARIZED_EASY_MIN + 1e-9:
                    _n = _displaced_strides(wk, full)
                    full = [_uncarve(x, easy_pace_sec, strides=_n) for x in full]
            # §H1/§H2/§3.1 (SH-75) — and Monday's rescue: a lay that breaches the peak, erodes the
            # polarization or spikes the bio ceiling is re-laid pure easy, same tests and same
            # re-govern as the full-week path. Without it a week Monday stripped to easy showed its
            # quality again from the second day on. The projection reads Monday's lay as planned
            # (`actual_floor=None`), the rule `_full_allowed` follows since §WKMEAN2. Caution and the
            # assertive taper included: `full` is Monday's final lay on its actual day set (SH-103/104).
            _r_bio_over = False
            if zones and full:
                _fa = _apply_adjustment([dict(x) for x in full], dict(_full_dt), adjust)
                _fs, _fdt = _fa["sessions"], _fa["dt"]
                _r_peak = _project_week(ws_ctl, ws_atl, wk_start, _fdt, actual_floor=None)[3]
                _r_breach = bool(_r_peak and _r_peak > H1_RESCUE_ACWR)
                _r_eroded = bool(not _r_breach
                                 and _hard_share(_fs, sum(_fdt.values())) > 1.0 - POLARIZED_EASY_MIN + 1e-9)
                _r_bio_over = bool(_bio_cap and not _r_breach and not _r_eroded
                                   and _week_eq_km(_fs) > _bio_cap
                                   and sum((s.get("km") or 0.0) for s in _fs) <= _bio_cap)
                if (_r_eroded or _r_bio_over) and any(_is_carved(s) for s in _fs):
                    _n = _displaced_strides(wk, full)          # §ROT — the threshold run goes first
                    full = [_uncarve(x, easy_pace_sec, strides=_n) for x in full]
                    _fs = [_uncarve(x, easy_pace_sec, strides=_n) for x in _fs]
                    _r_eroded = bool(not _r_breach
                                     and _hard_share(_fs, sum(_fdt.values())) > 1.0 - POLARIZED_EASY_MIN + 1e-9)
                    _r_bio_over = bool(_bio_cap and not _r_breach and not _r_eroded
                                       and _week_eq_km(_fs) > _bio_cap
                                       and sum((s.get("km") or 0.0) for s in _fs) <= _bio_cap)
                _sb = _shadow_replay(("strip_strad", wk_start),   # SH-142 — as the full-week path
                                     lambda: (bool(_r_breach), bool(_r_eroded), bool(_r_bio_over)))
                _r_breach, _r_eroded, _r_bio_over = (bool(_r_breach or _sb[0]), bool(_r_eroded or _sb[1]),
                                                     bool(_r_bio_over or _sb[2]))
                if _r_breach or _r_eroded or _r_bio_over:
                    _r_pre = sum(_fdt.values())
                    _rgov_kw = dict(ramp_max=ramp, soft_ctl_floor=soft_ctl_floor,
                                    shape_neutral=assertive,
                                    session_eq_cap=_session_eq_cap, week_eq_cap=_bio_cap,
                                    long_km_cap=long_km_cap,
                                    days_override=av_days, av_blocked=av_off,
                                    actual_floor=None, ladder=assertive, prev_tail=prev_tail,
                                    week_km_cap=_km_cap, week_km_skip=_km_skip)   # SH-72
                    _r_allowed = _intent_trimp(ws_ctl, ws_atl, wk, wk_start, easy_pace_sec, eff_cap, zones=None, site="strad_rescue",
                                                 **_rgov_kw)
                    _r_chosen = _r_allowed if (assertive and not is_down) else min(intent_trimp, _r_allowed)
                    _tu_mon_kw = _tuneup_kw(_tu_mon, _r_chosen, easy_pace_sec)   # SH-69 — as Monday's re-govern
                    _tu_took = 0.0
                    if _tu_mon_kw:
                        _tu_hi = _r_chosen
                        _r_chosen = _intent_trimp(ws_ctl, ws_atl, wk, wk_start, easy_pace_sec, eff_cap, zones=None,
                                                  site="strad_rescue_tu", race_hi=_r_chosen, **_tu_mon_kw, **_rgov_kw)
                        _tu_took = _tu_hi - _r_chosen
                    _r_lay = lambda t, **kw: _distribute_week(wk, wk_start_d, t, easy_pace_sec, None, **{
                        "days_override": av_days, "av_blocked": av_off,
                        "long_km_cap": long_km_cap,
                        "ladder": assertive, "prev_tail": prev_tail, **kw})
                    rescue_judge = dict(ctl=ws_ctl, atl=ws_atl, wk=wk, start=wk_start, cap=eff_cap,
                                        ramp_max=ramp, soft_ctl_floor=soft_ctl_floor,
                                        shape_neutral=assertive, session_eq_cap=_session_eq_cap,
                                        week_eq_cap=_bio_cap, long_km_cap=long_km_cap, actual_floor=None,
                                        week_km_cap=_km_cap, week_km_skip=_km_skip,   # SH-72
                                        **_tu_mon_kw)   # SH-69
                    _r_breaches = lambda sess, day_trimps, t: _lay_breaches(
                        sess=sess, dt=day_trimps, charge=t, **rescue_judge)
                    if av_frac < 1.0:
                        _avk = _av_keep(_r_lay, _r_chosen, av_days, av_frac,   # SH-122 — as Monday's
                                        _r_breaches)
                        _r_chosen *= _avk
                        _tu_took *= _avk                                       # SH-69
                    if _r_eroded or _r_bio_over or forced_deload or _is_taper(wk):   # SH-105
                        _r_chosen = min(_r_chosen, _r_pre)
                    full, _full_dt, _r_chosen, _r_stepped, _r_moves = _lay_within_ceiling(
                        _r_lay,
                        _r_chosen,
                        _r_breaches,
                        swap=dict(judge=rescue_judge, av_blocked=av_off, prev_tail=prev_tail,
                                  race_offsets=_race_offsets(race, wk_start_d), adjust=adjust),
                        jr=True)   # SH-122
                    _full_stepped = _full_stepped or _r_stepped
                    _full_moves = _r_moves
                    _km_held = _week_km_held(_r_lay, _r_chosen, _km_cap, _km_skip)   # SH-72
                    offsets = sorted((_date(s["date"]) - wk_start_d).days for s in full
                                     if (s.get("kind") or "") != "rest" and (s.get("km") or 0) > 0)
                    rem = [o for o in offsets if o > today_off or (o == today_off and not _today_run)]
                    for _move in _full_moves:
                        full, _full_dt = _move_lay_session(full, _full_dt, _move["from"], _move["to"])
                        _source_off = (_date(_move["from"]) - wk_start_d).days
                        _target_off = (_date(_move["to"]) - wk_start_d).days
                        rem = [o for o in rem if o != _source_off]
                        if (_target_off > today_off or (_target_off == today_off and not _today_run)) \
                                and _target_off not in rem:
                            rem.append(_target_off)
                    rem.sort()
                    _mon_chosen = _r_chosen
                    if assertive:                     # caution keeps the skeleton (SH-103, above)
                        wk_intent_trimp = _r_chosen
                        wk_intent_km = wk_intent_trimp / TRIMP_PER_KM
                        long_km_aim = _lw * wk_intent_km      # §PRO15 — the aim follows the re-laid intent
            _shadow_note_sizes(wk_start, full, race)   # SH-142 — the shadow pass: Monday's lay sizes the week
            # SH-125 — the CTL gain of Monday's own lay (its final form, after the rescue above): the
            # chronic axis reads it to tell a week the ceiling held from one that ran over through load done.
            # SH-69 — a tune-up's week reads the gain with its race laid in, as its search judged it
            _mon_gain = None
            if ramp is not None and full:
                _fm = _apply_adjustment([dict(x) for x in full], dict(_full_dt), adjust)
                _fm_dt = (_place_race(_fm["sessions"], _fm["dt"], _tu_mon, wk_start_d, easy_pace_sec=easy_pace_sec,
                                      strides=_displaced_strides(wk, _fm["sessions"]))[1]
                          if _tu_mon is not None else _fm["dt"])
                _mon_gain = _project_week(ws_ctl, ws_atl, wk_start, _fm_dt, actual_floor=None)[0] - ws_ctl
            # §LRH (0.60.5) — THE LONG RUN'S RUNG IS THE DISTANCE THE FULL WEEK JUST LAID FOR IT. §PRO15
            # defined the aim as "the distance the full-week path would lay at this intent" and then
            # approximated it with the skeleton's share × intent, which sits under the ladder whenever
            # §PRO23 has raised the long run above that share. `full` IS the full-week lay, so the aim
            # is read off it: one number, the same one the card shows on a week laid whole.
            # Assertive-only, like every lever that feeds it; caution keeps the proportional lay.
            _full_long = None
            if assertive:
                _fl = [s for s in full if (s.get("kind") or "").startswith("long") and (s.get("km") or 0) > 0]
                if _fl:
                    _full_long = max(_fl, key=lambda s: s.get("km") or 0.0)
                    long_km_aim = _full_long["km"]
            elapsed = [s for s in full if s["date"] < today.isoformat()
                       or (_today_run and s["date"] == today.isoformat())]   # §LRH-2 — a run-today is lived
            # SH-72 — the training km this week has already run: the logged km less the races already
            # run (`week_race_km`, read off the db by `_split_freeze`), which the weekly limit does not
            # count; without a db, the plan's own lived days.
            _km_done_wk = 0.0
            if _km_cap is not None:
                _km_done_wk = (max(0.0, week_actuals[1] - (week_race_km or 0.0)) if week_actuals is not None
                               else _week_km(elapsed))
            # §PAST — but a day already RUN is history, not a slice of today's arithmetic. `full` has
            # to be re-laid (the remainder is governed off `wk_intent_trimp`, and this is its basis);
            # its elapsed slice must not be shown as the prescription, because the week's intent moves
            # with CTL/ATL every day and drags the finished days along with it. Union over both sides:
            # a day the road no longer places still shows what it was told to do, and a day the road
            # NOW places but history covered as REST stays empty rather than gaining a session after
            # the fact. Only days no saved plan reaches fall back to the re-lay.
            from_history = set()
            if pinned_past:
                _pin, _cov = pinned_past
                _relaid = {s["date"]: s for s in elapsed}
                elapsed = []
                for _d in sorted(set(_relaid) | set(_pin)):
                    if _d in _pin:
                        elapsed.append(_pin[_d])
                        from_history.add(_d)
                    elif _d not in _cov:
                        elapsed.append(_relaid[_d])
            # §REST — the elapsed run days the remainder's spread gate must see: they are fixed
            # history, not part of `rem`, so without listing them the gate would judge a candidate
            # against only the days left to lay.
            elapsed_offs = sorted(((_date(s["date"]) - wk_start_d).days)
                                  for s in elapsed if (s.get("kind") or "") != "rest")
            # §6e-FREQ + §6o-B — what this week's ACTUALS already cover. freq_met: run COUNT *and* km
            # both logged → the remainder is optional rest (a met-week junk run does nothing for
            # aerobic shape). vol_met (§6o-B, the 2026-07-05 over-run incident): the km intent alone
            # is spent — an over-run week must NOT lay more sessions on the remaining days just
            # because the run count is short (more runs to hit a count = junk by definition). "Spent"
            # = less than one §JR-honest run left (taper exempt: a tiny shakeout is real). A week run
            # as laid is the exception: a run still ahead on Monday's lay stays prescribed.
            # §LRH — IS THE WEEK'S LONG RUN STILL AHEAD? Its laid date is after today, or today and not
            # yet run, and that day is one the remainder may place. Only then is there a rung to hold.
            _long_ahead = bool(
                assertive and _full_long is not None and rem
                and (_full_long["date"] > today.isoformat()
                     or (_full_long["date"] == today.isoformat() and not _today_run))
                and ((_date(_full_long["date"]) - wk_start_d).days in rem))
            long_held, _rem_clipped, _rem_stepped, day_share = False, False, False, False
            _rem_moves = []
            freq_met = vol_met = False
            _lived = [s for s in full
                      if (s.get("kind") or "") != "rest" and (s.get("km") or 0) > 0
                      and (_date(s["date"]) - wk_start_d).days not in rem]
            _lived_km = sum(float(s.get("km") or 0.0) for s in _lived)
            _as_laid = bool(week_actuals is not None
                            and week_actuals[0] == len(_lived)
                            and week_actuals[1] <= _lived_km + 0.05 * len(_lived))
            if rem and week_actuals is not None:
                a_runs, a_km = week_actuals
                # §PRO13 — these read the week's REAL intent too: an assertive week is not "already
                # covered" at the skeleton's km, or the remainder would fall to optional rest while
                # the plan still intended a third of the week's volume.
                left_tr = max(0.0, wk_intent_km - a_km) * TRIMP_PER_KM
                min_left = 0.0 if _is_taper(wk) else \
                    RUN_MIN_KM * (easy_pace_sec / 60.0) * EASY_TRIMP_PER_MIN
                freq_met = a_runs >= (wk.get("runs") or 0) and a_km >= wk_intent_km
                vol_met = (wk_intent_km > 0 and left_tr <= max(0.0, min_left - 0.05 * TRIMP_PER_KM)
                           and (not _as_laid or not any(
                               (s.get("kind") or "") != "rest" and (s.get("km") or 0) > 0
                               and (_date(s["date"]) - wk_start_d).days in rem for s in full)))
                # §LRH — THE RULING OF 2026-09-06 ("protect the long run when I over-run"): a week whose
                # sheet is already run does not lose its long run. The easy days absorbed the over-run;
                # the long run is the marathon stimulus and the one bout whose progression the Aarhus
                # cohort ties to injury, so it is the last thing the sheet may trade away. The covered
                # tests still empty the remainder when the long run is behind us (a met-week junk run
                # does nothing for aerobic shape — that stands); with the long run ahead the remainder
                # stays, the floor below sizes it, and §JR sheds the shorts.
                if (freq_met or vol_met) and not _long_ahead:
                    rem = []
            # SH-142 — THE RUNS ALREADY DONE THIS WEEK COUNT AGAINST THE ATHLETE'S CEILING. A run on a
            # day the lay had no session for (a Monday run on a Tue/Thu/Sun week) leaves every laid day
            # ahead in the remainder, and the week would run one over. Drop days ahead until the week
            # fits: the shortest easy day first, then quality, the long run last, the day it lies on
            # breaking ties. The remainder is then laid on the days left under the same ceilings, and
            # what they cannot hold sheds (a remainder never adds a day under a cap). No cap ⇒ skipped.
            _cap_room = None
            _cap_trim_km = 0.0             # the km of the days ahead the ceiling dropped (flagged below)
            if rem and week_actuals is not None and _cap() is not None:
                # A race still ahead in this week is a run too (`_place_race` lays it after this): its
                # day keeps its slot, and a race on a day the lay rested takes one of the slots left.
                _rc = [race] if isinstance(race, dict) else [r for r in (race or []) if r]
                _race_offs = {(_date(r["date"]) - wk_start_d).days for r in _rc
                              if not r.get("past") and 0 <= (_date(r["date"]) - wk_start_d).days <= 6
                              and (_date(r["date"]) > today
                                   or (_date(r["date"]) == today and not _today_run))}
                _left = max(0, _cap() - int(week_actuals[0] or 0)
                            - min(1, len(_race_offs - set(rem))))
                _cap_room = _left                  # the remainder may add days up to this, no further
                if len(rem) > _left:
                    _by_off = {(_date(s["date"]) - wk_start_d).days: s for s in full
                               if (s.get("kind") or "") != "rest" and (s.get("km") or 0) > 0}

                    # A day after an A race (not a tune-up) goes first: `_trim_post_race` removes it from
                    # the published week, so a slot kept for it is a run before the race lost for
                    # nothing (second refutation: an A half on Saturday at 3 runs kept Sunday's long run
                    # and dropped Thursday's easy run, then the trim took Sunday).
                    _a_offs = [(_date(r["date"]) - wk_start_d).days for r in _rc
                               if not r.get("past") and not r.get("tune_up")]
                    _a_offs = [a for a in _a_offs if 0 <= a <= 6]

                    def _rank(o):
                        k = (_by_off.get(o) or {}).get("kind") or "easy"
                        tier = (-1 if any(o > a for a in _a_offs) else 3 if o in _race_offs
                                else 2 if k.startswith("long") else 0 if k == "easy" else 1)
                        return (tier, (_by_off.get(o) or {}).get("km") or 0.0, o)
                    _kept = sorted(sorted(rem, key=_rank)[len(rem) - _left:]) if _left else []
                    # the dropped days' load leaves the week, and the week says how much (second
                    # refutation: a Sunday long run dropped with no chip; a dropped Thursday read as the
                    # −2.5 km Monday's lay had shed). A day after an A race is the trim's, not the cap's.
                    _cap_trim_km = round(sum((_by_off.get(o) or {}).get("km") or 0.0 for o in rem
                                             if o not in _kept and not any(o > a for a in _a_offs)), 1)
                    rem = _kept
            if rem:
                # §6o-QF — a MID-QUALITY session whose laid day is still AHEAD isn't "missed": it
                # survives the remainder re-lay, pinned to its own day. The easy-only rule was
                # written for the quality-day-already-past case (a missed session is never crammed
                # into the back of the week — that stands, q_ahead is empty then). Invisible before
                # §AV (template quality = Tue, always past once a week straddles); §AV's relocation
                # made a future quality day normal, and the card must not lie about it.
                # §QF2 (0.64.1) — EVERY quality kind, pinned WITH its kind. The filter here listed
                # ("tempo", "interval", "race_pace") and never learned "progression" when §PROG
                # (0.51.0) put progression runs into QUALITY_KINDS, so on the live plan (week 09-07,
                # pair threshold + progression) every regeneration from Tuesday on turned Thursday's
                # progression run into easy + strides — plans 176–188 laid it, 189–191 lost it, and
                # nothing said so. The note at QUALITY_KINDS had deferred this as a training call;
                # the athlete made it on 2026-09-08 ("I thought I had seen an interval session … am
                # I wrong?" — the answer was no; log §140). The pins carry the KIND as well as the day, because the
                # placement used to take the shape's specs in LIST order: with Tuesday's tempo lived
                # and Thursday alone pinned, Thursday would have been handed the pair's first spec —
                # a second tempo in place of its progression run.
                q_ahead = {(_date(s["date"]) - wk_start_d).days: s["kind"] for s in full
                           if s.get("kind") in QUALITY_KINDS and s["date"] >= today.isoformat()}
                q_ahead = {o: k for o, k in sorted(q_ahead.items()) if o in rem} or None
                use_zones = zones if q_ahead else None
                # §STRAD2 — THE CALL THAT DECIDES WHAT IS ACTUALLY PRESCRIBED NEEDS THE CEILINGS TOO.
                # §STRAD gave them to §PRO13's INTENT search above; this one — the search that fixes
                # the remainder, i.e. the sessions the athlete is really told to run — still went out
                # without them, so `_bio_on` stayed False here and `_peak_governs` re-armed the per-day
                # peak ACWR brake §PRO17 stood down. Measured on my 2026-09-01 plan (0.50.1, week
                # 08-31, already deployed): this call answered 409.1 TRIMP — the very number the intent
                # search had returned before §STRAD — where the ceilings give 589.0. The week's intent
                # was an honest 56.6 km and the remainder was held to 35.6, so the card showed 47.6 km
                # against the previous week's 58.7 and read as an unexplained 11 km drop in a week that
                # is not a down week. Nothing had decided the week should be small.
                #
                # ⚠ The WEEK ceiling is charged against what the week has ALREADY cost. `_bio_cap`
                # bounds a whole week's eq_km; this search distributes only the days that are LEFT, so
                # passing the full ceiling would be slack by construction — it would arm `_bio_on` (and
                # so stand the peak brake down) while constraining nothing, which is a worse failure
                # than the one being fixed. The remainder gets what the week has not spent.
                # The session ceiling needs no such adjustment: it is per-bout, and a bout is a bout
                # whether the week is whole or half run.
                # ⚠ Floored strictly positive, never to 0.0: `_max_week_trimp` tests both ceilings for
                # TRUTHINESS (`_bio_on = bool(session_eq_cap or week_eq_cap)`, `bio_bad = week_eq_cap
                # and …`), so a 0.0 would silently disarm the very ceiling it is meant to express — the
                # spent-budget case would quietly become the no-ceiling case. A hair above zero says
                # "nothing left" and keeps the gate armed and readable.
                _rem_eq_cap = (max(_bio_cap - (week_actual_eq or 0.0), 1e-3)
                               if _bio_cap is not None else None)
                # SH-72 — the weekly distance limit the same way: the days ahead get what the km already
                # run this week have left of it (floored a hair above zero, as above: "nothing left").
                _rem_km_cap = max(_km_cap - _km_done_wk, 1e-3) if _km_cap is not None else None
                _rem_search = lambda **_k: _max_week_trimp(ctl, atl, wk, wk_start, easy_pace_sec, ACWR_SOFT,
                                          zones=use_zones, roll_from=today.isoformat(), days_override=rem,
                                          soft_ctl_floor=soft_ctl_floor, av_blocked=av_off,
                                          q_days=q_ahead, shape_neutral=assertive,
                                          session_eq_cap=_session_eq_cap,   # §STRAD2 — per-bout, as-is
                                          week_eq_cap=_rem_eq_cap,          # §STRAD2 — week ceiling less spent
                                          long_km_cap=long_km_cap,          # §STRAD2 — §PRO17's rule:
                                          #        search the distribution that will actually be laid
                                          # §STRAD3 — …and that rule was only half kept here. The lay
                                          # below passes `free_from` (place only today-onward days) and
                                          # `long_km_aim`; the search did not, so it was bounding a
                                          # FOUR-session week while the lay produced a THREE-session
                                          # one. Latent for as long as the eq ceilings were absent from
                                          # this call — with §STRAD2 they became the binder, and the
                                          # searched distribution's 22.70 eq-km passed a 22.88 budget
                                          # that the laid 23.10 then breached. A ceiling enforced on a
                                          # week nobody runs is not a ceiling.
                                          free_from=_free_from, long_km_aim=long_km_aim,   # §STRAD3
                                          actual_floor=act_floor,   # §PRO24 — no ladder: a remainder
                                          fixed_days=elapsed_offs, prev_tail=prev_tail,   # §REST
                                          lived_trimps=lived,   # §WKMEAN — the mean spans the whole week
                                          cap_room=_cap_room,   # SH-142
                                          week_km_cap=_rem_km_cap, week_km_skip=_km_skip,   # SH-72 — the limit less km run
                                          **_k)
                allowed = _rem_search()
                # SH-69 — a tune-up still ahead is laid on the days left (`_place_race` below), so the days
                # ahead are searched again with it in them, down to the floor, as Monday's search was. This
                # search is the remainder's ceiling, not its charge, so its floor is read off the ceiling
                _tu_rem = _tuneup_in_week([r for r in ([race] if isinstance(race, dict) else (race or [])) if r
                                           and (_date(r["date"]) > today
                                                or (_date(r["date"]) == today and not _today_run))],
                                          wk_start_d)
                _tu_rem_kw = _tuneup_kw(_tu_rem, allowed, easy_pace_sec)
                if _tu_rem_kw:
                    allowed = _rem_search(race_hi=allowed, **_tu_rem_kw)
                # §AV (SH-74) — the denominator is the week's LAID run days (== the template's run
                # count without a shed, so byte-identical): `wk_intent_trimp` already carries the shed
                # prorate, so the template's count would discount the shed days a second time.
                prorate = wk_intent_trimp * len(rem) / max(1, len(offsets))
                if week_actuals is not None:
                    # §6o-B — charge the ACTUAL km already run against the week's intent: the
                    # remainder may never re-prescribe volume the athlete has already done. One-way (min), so
                    # an under-run early week still gets only its day-prorated share — a missed day
                    # is never crammed into the back of the week. (§PRO13: charged against the
                    # regime's real intent, not the skeleton.)
                    prorate = min(prorate, max(0.0, wk_intent_km - week_actuals[1]) * TRIMP_PER_KM)
                # §DAYSHARE (0.65.0) — ON THE ASSERTIVE ROAD THE DAYS AHEAD KEEP THEIR OWN LAY. The
                # share above is uniform per run (`len(rem) / runs`) and the runs are not uniform:
                # a quality day is the week's smallest run. Live (2026-09-08, week 09-07, plans 190 →
                # 191): the 5.7-km tempo was run at 7.3 km, and the four days left were handed 4/5 of
                # the bar — 43.4 km for days the full lay had at 50.0 — so each easy run went 11.2 →
                # 9.3 km and the week 55.7 → 51.0, after a run OVER prescription. §LRH had fixed the
                # same share for the long run alone; this is the same rule for every day: the
                # remainder's budget is the TRIMP the full-week lay put on the days still ahead, and
                # only the ceiling search (`allowed`) may cut below it. A missed day is not crammed —
                # its share is not in `rem` and never was; an over-run on a lived day is not taken
                # back — the ruling of 2026-09-06 (the sheet may run over the bar, the bar note says
                # so). SH-103 — caution takes the days' own lay too, but keeps §6o-B's charge: when an
                # over-run makes the charge bind, the remainder re-lays off it.
                # On a week run as laid the charge sits at or above the days' lay and Tuesday copies
                # Monday's days; before, caution always re-laid the uniform share and differed.
                _share = prorate
                if full:
                    _ahead = [float(s.get("trimp") or 0.0) for s in full
                              if (s.get("kind") or "") != "rest" and (s.get("km") or 0) > 0
                              and (_date(s["date"]) - wk_start_d).days in rem]
                    _ahead_tr = sum(_ahead)
                    _charge = None
                    if not assertive and week_actuals is not None:
                        _spent = (sum(float(s.get("trimp") or 0.0) for s in _lived) if _as_laid
                                  else week_actuals[1] * TRIMP_PER_KM)
                        _charge = max(0.0, wk_intent_trimp - _spent)
                    # On fully lived as-laid days, charge Monday's own TRIMP: reconverting a moved
                    # quality session's km at the easy rate would refuse Monday's unchanged copy.
                    _tol = (0.05 * TRIMP_PER_KM * (len(_ahead) + week_actuals[0])
                            if _charge is not None else 0.0)
                    if _ahead_tr > 0 and (_charge is None or _ahead_tr <= _charge + _tol):
                        prorate, day_share = _ahead_tr, True
                # §LRH (0.60.5) — THE LONG RUN HOLDS ITS RUNG. `prorate` is a UNIFORM per-run share
                # (`len(rem) / runs`), and the long run is not a uniform run: on a Sunday regeneration the
                # one day left is the long day and the share hands it a sixth of the week where its lay
                # is a quarter or more. Measured live (2026-09-05, week 08-31, plans 176 → 177): the
                # same 42.5 km run, the same ceilings, and the Sunday long run went 14.6 → 11.5 km
                # because the seed date moved from Friday to Saturday — the week laid 3 km under its
                # own intent with every published limit slack. The same share also let an over-run on
                # the easy days come out of the long run (§6o-B's charge is week-level, blind to which
                # day is left). So the remainder is floored at the rung — the TRIMP of the long run the
                # full week laid — and only the ceiling search (`allowed`) may cut below it; when it does
                # the limits block says so (`_rem_clipped` → acwr.binds). The sheet may then run over
                # `intent_km`; that is the ruling, and the bar note names it. Caution never reaches
                # here (`_long_ahead` is assertive-only) ⇒ byte-identical.
                if _long_ahead:
                    _rung_tr = float(_full_long.get("trimp") or 0.0)
                    if _rung_tr > prorate + 1e-9:
                        prorate, long_held = _rung_tr, True
                    elif day_share:
                        long_held = True    # §DAYSHARE — the days' own lay hands the long run its rung
                _rem_clipped = allowed + 1e-6 < prorate     # the ceiling, not the share, bound the remainder
                if day_share:
                    # §DAYSHARE — the days ahead ARE the full lay's sessions for those days. A re-lay
                    # of the same budget over the remainder would not keep them: a quality session
                    # is sized as a FRACTION of the budget the lay receives, so on a remainder it
                    # shrinks and the easy days grow by the difference (measured on the det's
                    # fixture: progression 9.0 → 6.1 km, the Saturday easy 10.0 → 13.1). The full
                    # lay was made for the whole week — ladder, long-run cap and aim, quality on
                    # its days — and is the one the card showed on Monday; when the ceiling leaves
                    # it room it is what the athlete is told.
                    _copy = [dict(_s) for _s in full
                             if (_s.get("km") or 0) > 0 and (_s.get("kind") or "") != "rest"
                             and (_date(_s["date"]) - wk_start_d).days in rem]
                    _cdt = {}
                    for _s in _copy:                     # keyed by date, as the lay's own day_trimps are
                        _cdt[_s["date"]] = _cdt.get(_s["date"], 0.0) + float(_s.get("trimp") or 0.0)
                    if (_rem_eq_cap is not None and any(_is_carved(_s) for _s in _copy)
                            and _week_eq_km(_copy) > _rem_eq_cap + 1e-9):
                        # §ROT — the search above sized the remainder without the run; the copied run
                        # must still fit what the week has left of its eq ceiling (early over-runs spend
                        # it), or it goes back to its easy run — same TRIMP, nothing to re-govern.
                        _n = _displaced_strides(wk, elapsed + _copy)
                        _copy = [_uncarve(_s, easy_pace_sec, strides=_n) for _s in _copy]
                    # SH-103 — the copy is what is laid, so the copy is what the ceiling judges, with
                    # the remainder search's own arguments, on every regime. `allowed` bounds the
                    # distribution the search would RE-LAY, and the two differ in shape both ways:
                    # caution's per-day peak brake read 260.2 on the re-lay against a 271.2 copy that
                    # passes, and a copy under `allowed` could still break the ceiling (shape-neutral
                    # 1.26–1.29 after a run on the Monday rest day). Only a copy that breaks it re-lays.
                    _rem_clipped = _lay_breaches(ctl, atl, wk, wk_start, _copy, _cdt, ACWR_SOFT,
                                                 sum(_cdt.values()), roll_from=today.isoformat(),
                                                 soft_ctl_floor=soft_ctl_floor, shape_neutral=assertive,
                                                 session_eq_cap=_session_eq_cap, week_eq_cap=_rem_eq_cap,
                                                 long_km_cap=long_km_cap, actual_floor=act_floor,
                                                 lived_trimps=lived, week_km_cap=_rem_km_cap, week_km_skip=_km_skip,   # SH-72
                                                 **_tu_rem_kw)   # SH-69 — the copy, with the race it will hold
                    # SH-72 — and the limit reads the copy as it may yet be laid: the §ROT un-carve below
                    # (§H2 on elapsed + remainder) turns its threshold run back into the longer easy run of
                    # the same TRIMP, which a copy judged carved would carry past what the week has left
                    if not _rem_clipped and _rem_km_cap is not None:
                        _rem_clipped = _week_km_over([_uncarve(_s, easy_pace_sec) for _s in _copy],
                                                     _rem_km_cap, _km_skip)
                if day_share and _rem_clipped and not assertive:
                    # a refused copy on caution re-lays off the uniform share, charged (§6o-B), as before
                    # SH-103. Re-laying off the copy's own TRIMP handed §JR the same budget, and it
                    # collapsed the days ahead into the run the judge had just refused (eow 1.264).
                    prorate = _share
                if _rem_clipped:
                    long_held = False       # the ceiling spoke: the long run is NOT at its rung, and says so
                chosen = prorate if (day_share and not _rem_clipped) else min(prorate, allowed)
                _rem_stepped = False
                if day_share and not _rem_clipped:
                    rem_s, dt = _copy, _cdt
                else:
                    # §ROT — a clipped remainder is re-laid off ITS budget; the threshold run keeps
                    # the size the full lay gave it (basis = the week's intent, capped at the full
                    # lay's minutes), so a lived day does not shrink the run ahead of it.
                    _full_thu = next((sum(r["minutes"] for r in (_s.get("reps") or [])
                                          if r.get("effort") == "work") for _s in full if _is_carved(_s)), None)
                    rem_s, dt = _distribute_week(wk, wk_start_d, chosen, easy_pace_sec, use_zones,
                                                 days_override=rem, av_blocked=av_off, q_days=q_ahead,
                                                 long_km_cap=long_km_cap, long_km_aim=long_km_aim,
                                                 free_from=_free_from,   # §PRO24 — no ladder (remainder)
                                                 fixed_days=elapsed_offs, prev_tail=prev_tail,   # §REST
                                                 carve=_full_thu is not None, carve_eq_cap=_rem_eq_cap,
                                                 carve_basis=wk_intent_trimp, carve_max_min=_full_thu,
                                                 carve_race_offs=_race_offsets(race, wk_start_d),
                                                 cap_room=_cap_room)   # SH-142
                    # §6o-QF fallback — the governed remainder can't carry the quality session's
                    # fixed TRIMP floor (late week / tiny budget): keep the honest easy-only lay
                    # rather than over-prescribing past the charge (§6o-B's contract wins).
                    _easy_only = bool(q_ahead and sum(dt.values()) > chosen + 1.0)

                    def _remainder_lay(t, **jr):
                        if _easy_only:
                            return _distribute_week(wk, wk_start_d, t, easy_pace_sec, None,
                                                    days_override=rem, av_blocked=av_off,
                                                    long_km_cap=long_km_cap, long_km_aim=long_km_aim,
                                                    free_from=_free_from,   # §PRO24 — no ladder (remainder)
                                                    fixed_days=elapsed_offs, prev_tail=prev_tail,   # §REST
                                                    cap_room=_cap_room, **jr)   # SH-142
                        return _distribute_week(wk, wk_start_d, t, easy_pace_sec, use_zones,
                                                days_override=rem, av_blocked=av_off, q_days=q_ahead,
                                                long_km_cap=long_km_cap, long_km_aim=long_km_aim,
                                                free_from=_free_from,   # §PRO24 — no ladder (remainder)
                                                fixed_days=elapsed_offs, prev_tail=prev_tail,   # §REST
                                                carve=_full_thu is not None, carve_eq_cap=_rem_eq_cap,
                                                carve_basis=wk_intent_trimp, carve_max_min=_full_thu,
                                                carve_race_offs=_race_offsets(race, wk_start_d),
                                                cap_room=_cap_room, **jr)   # SH-142

                    remainder_judge = dict(
                        ctl=ctl, atl=atl, wk=wk, start=wk_start, cap=ACWR_SOFT,
                        roll_from=today.isoformat(), soft_ctl_floor=soft_ctl_floor,
                        shape_neutral=assertive, session_eq_cap=_session_eq_cap,
                        week_eq_cap=_rem_eq_cap, long_km_cap=long_km_cap,
                        actual_floor=act_floor, lived_trimps=lived,
                        week_km_cap=_rem_km_cap, week_km_skip=_km_skip,   # SH-72
                        **_tu_rem_kw)   # SH-69
                    rem_s, dt, chosen, _rem_stepped, _rem_moves = _lay_within_ceiling(
                        _remainder_lay, chosen,
                        lambda sess, day_trimps, t: _lay_breaches(
                            sess=sess, dt=day_trimps, charge=t, **remainder_judge),
                        swap=dict(judge=remainder_judge, av_blocked=av_off,
                                  fixed_days=elapsed_offs, prev_tail=prev_tail, free_from=_free_from,
                                  race_offsets=_race_offsets(race, wk_start_d), adjust=adjust),
                        jr=True)   # SH-122
                if long_held:
                    # §LRH — the session says so, in a field the card and the dets both read; the note
                    # stays the session's own (a long_mp's structure string is the card's to trim).
                    for _s in rem_s:
                        if (_s.get("kind") or "").startswith("long") and (_s.get("km") or 0) > 0:
                            _s["long_held"] = True
            elif freq_met or vol_met:                      # week already covered → optional, never forced
                a_runs, a_km = week_actuals
                # §6e3 — quote the intent that MADE the decision, not the shape skeleton. Both tests
                # above compare against `wk_intent_km` (§PRO13 fixed that deliberately, because an
                # assertive week is not "already covered" at the skeleton's km); the sentence went on
                # printing `wk["km"]`. On my 2026-07-30 plan that read "32.0km of 22km planned" while
                # the number the engine actually decided on was 25.6 — making the week look easier to
                # have cleared than it was. §6e2's defect, one release later: a sentence asserting
                # something adjacent to what was measured.
                _int_km = round(wk_intent_km, 1)
                what = (f"✓ Week's frequency met — {a_runs}/{wk.get('runs')} runs, "
                        f"{a_km}km ≥ {_int_km}km planned." if freq_met else
                        f"✓ Week's volume already run — {a_km}km of {_int_km}km planned, "
                        f"in {a_runs} runs.")
                rem_s = [{"date": today.isoformat(), "kind": "rest", "optional": True,
                          "km": 0.0, "minutes": 0, "trimp": 0.0,
                          "note": what + (" Today is optional: rest is prescribed, but an easy run "
                                          "is fine if you feel good.")}]
                chosen, dt = 0.0, {}
            else:                                          # today is past this week's last run → only decay
                chosen, rem_s, dt = 0.0, [], {}
            rem_s = _uncarve_eased(rem_s, adjust, wk, easy_pace_sec)   # §ROT — before the check-in eases it
            adjusted = _apply_adjustment(rem_s, dt, adjust)
            rem_s, dt = adjusted["sessions"], adjusted["dt"]
            if zones and any(_is_carved(_s) for _s in rem_s):
                # §ROT — the full-week path's un-carve test (below, at §H2), on the week as published:
                # elapsed + remainder. Without it a check-in easing the weekend un-carved Thursday on
                # Monday's regeneration and carved it again from Tuesday's — the straddle path never ran
                # §H2, which at the VO₂ session's 0.12 never mattered and at the run's floor does.
                _wk_s = elapsed + rem_s
                _wk_tr = sum(float(_s.get("trimp") or 0.0) for _s in elapsed) + sum(dt.values())
                if _hard_share(_wk_s, _wk_tr) > 1.0 - POLARIZED_EASY_MIN + 1e-9:
                    _n = _displaced_strides(wk, _wk_s)
                    rem_s = [_uncarve(_s, easy_pace_sec, strides=_n) for _s in rem_s]
            _race_seed = (ctl, atl)   # §RACE/SH-73 — the seed to re-publish from once the race is laid
            ctl, atl, eow, peak, eow_flat, _ = _project_week(ctl, atl, wk_start, dt,
                                                             roll_from=today.isoformat(),
                                                             actual_floor=act_floor,
                                                             lived_trimps=lived)   # §WKMEAN — the published
            #                                             `acwr.laid` is the value the search decided on
            _gov_ctl = ctl   # SH-125 — the pre-race end-of-week CTL, same reasoning as the ACWR pair
            _gov_eow, _gov_flat = eow, eow_flat   # §RACE/SH-73 — the governor's pre-race reading: the
            #                                             search decided before the race existed, so
            #                                             `acwr.laid` keeps this pair (the full-week
            #                                             path's `proj_acwr_soft` rule)
            _race_lived = {s["date"] for s in elapsed if s.get("race")}
            _gov_trimp_total = round(sum(s.get("trimp", 0.0) for s in elapsed + rem_s       # §RACE/SH-73 —
                                         if not s.get("race"))
                                     + sum(float(_full_dt.get(_d, 0.0) or 0.0) for _d in _race_lived), 1)
            #                                             the pre-race total the §PRO6 fold reads below
            #                                             (SH-69 — a race already run sits in `elapsed` as
            #                                             pinned history; it is not training either, and its
            #                                             day counts what Monday's race-free lay put there,
            #                                             as Monday's anchor and the days before the race do)
            # §RACE (SH-73) — the straddle path never laid the race: it `continue`s below, past the
            # full-week §RACE block, so from the Tuesday of race week a regeneration showed race day
            # as a training run (a Sunday `long` where Monday's plan had the `race`), tune-ups
            # vanished from Tuesday of their week, and the race's load left
            # the week's projection and the CTL/ATL carried into the next. Lay it the full-week way:
            # the week has been governed, adjusted and un-carved, so replace the race day's session
            # and re-roll the published projection from the same seed WITH the race in it — `ctl,
            # atl` carry that forward, because the athlete does. Only a race still AHEAD of the
            # lived days is a candidate: one already run (or run today) is in `elapsed` — pinned
            # history — and `_place_race`'s week-span guard alone would append a second race row on
            # that lived day. A volume-met or past-last-run week still gets its race: this sits
            # after the `if/elif/else` that builds `rem_s`, not inside it.
            _race_cands = [race] if isinstance(race, dict) else [r for r in (race or []) if r]
            _race_cands = [r for r in _race_cands
                           if not r.get("past")
                           and (_date(r["date"]) > today
                                or (_date(r["date"]) == today and not _today_run))]
            if _race_cands:
                _sess_r, _dt_r = _place_race(rem_s, dt, _race_cands, wk_start,
                                             easy_pace_sec=easy_pace_sec,
                                             strides=_displaced_strides(wk, elapsed + rem_s))
                if _sess_r is not rem_s:
                    rem_s, dt = _sess_r, _dt_r
                    ctl, atl, eow, peak, eow_flat, _ = _project_week(_race_seed[0], _race_seed[1],
                                                                     wk_start, dt,
                                                                     roll_from=today.isoformat(),
                                                                     actual_floor=act_floor,
                                                                     lived_trimps=lived)
                    # §LRH — a long run the race replaced is not held: the session that carried
                    # `long_held` is gone, so race week must not publish `long_held` with km: None
                    # or the "the long run keeps its rung" bar note.
                    long_held = long_held and any(s.get("long_held") for s in rem_s)
            _fold_eow, _laid_read = _gov_eow, (_gov_flat if _gov_flat is not None else _gov_eow)
            if _tu_mon is not None:
                # SH-69 — a tune-up's week was searched with its race in it (Monday's search and the
                # remainder's), as on the full-week path: SH-125's ran-over test reads the race-in week,
                # the §PRO6 fold and `acwr.laid` the larger of the two readings. A race already run is in
                # the seed, so the projection above is already the race-in one.
                _r_read = eow_flat if eow_flat is not None else eow
                _gov_ctl = ctl
                if eow is not None and (_fold_eow is None or eow > _fold_eow):
                    _fold_eow = eow
                if _r_read is not None and (_laid_read is None or _r_read > _laid_read):
                    _laid_read = _r_read
            sessions = sorted(elapsed + rem_s, key=lambda s: s["date"])
            # §REST — hand the NEXT week this week's true tail: elapsed pinned days + the governed
            # remainder, exactly as laid. The seam gate measures against what the athlete was told
            # to do, not against the template.
            prev_tail = _week_run_tail(sessions, wk_start)
            # km + trimp_total cover the SAME set (elapsed-planned + governed remainder) so the week
            # summary is internally consistent; proj_acwr/peak come from the remaining-only `dt` rolled
            # from the §PRO20 end-of-yesterday seed (the safety number — elapsed load is in the seed,
            # never double-counted), with §PRO20b flooring today at what was actually run. The DISPLAY
            # numbers stay the prescription: km/trimp_total are what the plan asks for, the projection
            # is what the governor is held to. Same split the elapsed days already use.
            pweek = {**wk, "start": wk_start, "sessions": sessions,
                     # §CARD — the header counts the sessions it sits above, NOT the skeleton's
                     # template. `{**wk}` spreads the shape's `runs`, and this branch never overrode
                     # it, so a §JR shed or a §PRO9 spread put "5 runs" over a 4- or 6-run listing —
                     # I read it off my own card (2026-08-07, week 08-03: "35.8 km · 5 runs"
                     # above four runs). The full-week path fixed exactly this under §PRO9 ("honest
                     # count") and this hand-built dict didn't inherit the fix. Rest entries are
                     # notes, not runs — the freq-met branch's optional-rest card must not count.
                     "runs": sum(1 for s in sessions if (s.get("kind") or "") != "rest"),
                     "km": round(sum(s["km"] for s in sessions), 1),
                     "trimp_total": round(sum(s.get("trimp", 0.0) for s in sessions), 1),
                     "proj_acwr": eow, "peak_acwr": peak, "proj_ctl": round(ctl, 1),
                     "proj_acwr_flat": eow_flat,
                     # §PRO25 — the straddling week's bar, same rule as the full-week path above.
                     # `wk_intent_km` is the number §PRO13 already computed and §6e3 already prints.
                     "intent_km": (round(wk_intent_km, 1) if assertive else wk["km"]),
                     "adjusted": adjusted["touched"],
                     "clipped": False, "partial": True,
                     "frequency_met": freq_met, "volume_met": vol_met,
                     "freq_actual": list(week_actuals) if (freq_met or vol_met) else None}
            if _r_bio_over:                          # §3.1 (SH-75) — as the full-week path publishes it
                pweek["bio_capped"] = round(_bio_cap, 1)
            published_moves = [{"from": s["moved_from"], "to": s["date"]}
                               for s in sessions if s.get("moved_from")]
            if published_moves:
                pweek["run_moved"] = published_moves
            pweek["bar"] = _week_bar(intent_km=pweek["intent_km"], sessions=sessions)   # §P2 (0.59.0)
            if long_held:
                # §LRH — published, so "why is the sheet over the bar?" has an answer in the week itself
                _held = [s for s in rem_s if s.get("long_held")]
                pweek["long_held"] = {"km": (_held[0].get("km") if _held else None),
                                      "rung_km": _full_long["km"], "basis": "full-week lay"}
            _km_week_now = (None if _km_cap is None else round(   # SH-72 — km run + the days ahead
                _km_done_wk + _week_km([x for x in sessions if x["date"] > today.isoformat()
                                        or (x["date"] == today.isoformat() and not _today_run)], _km_skip), 1))
            pweek["limits"] = _week_limits(          # §LIMITS (0.58.0) — the straddling week's read; the
                assertive=assertive, eff_cap=eff_cap,   # ramp IS reproduced here (§WKMEAN2); the streak only when it fired (SH-56)
                # §LRH — `clipped` used to be a constant False here, so the ACWR axis could never read
                # "binds" on the one week the remainder search actually governs. It binds when the
                # search answered less than the remainder asked for. SH-103 — and on caution when
                # Monday's own lay was clipped (`clipped` there), which the copy of its days inherits.
                acwr_laid=_laid_read,   # SH-69 — `_gov_flat`/`_gov_eow`, or the race-in reading when larger
                clipped=(_rem_clipped or _rem_stepped or _full_stepped or _full_moves or _rem_moves or ((not assertive) and _mon_chosen < intent_trimp - 1)),   # §RACE/SH-73 — the pre-race reading the search decided on
                long_cap=long_km_cap, long_laid=_week_long_km([s for s in sessions if not s.get("race")]), race_week=any(bool(s.get("race")) for s in sessions), long_bound=bool(long_km_cap and any(s.get("long_step_capped") for s in sessions)),
                eq_week_cap=_bio_cap, eq_week_laid=_week_eq_km(sessions), eq_week_bound=_r_bio_over,   # SH-75
                eq_sess_cap=_session_eq_cap, eq_sess_laid=max((_bout_eq_km(x) for x in sessions), default=0.0),
                # §WKMEAN2 — `ctl` is the week's projected end-of-week CTL (`_project_week(... roll_from=today
                # ...)` just above); `ws_ctl` is the week-start state, so this reads the week's CTL gain
                # against the +5 ceiling exactly as the full-week path does (`ctl_gain=(ctl - _ctl_start)`).
                streak=(streak_in if (forced_deload or deload_pulled) else None), streak_bound=bool(forced_deload or deload_pulled), ramp_cap=ramp, ctl_gain=((ctl - ws_ctl) if ramp is not None else None), ctl_gain_laid=_mon_gain,
                ctl_gain_pre_race=((_gov_ctl - ws_ctl) if ramp is not None else None),
                # SH-72 — the km the week has run plus the days ahead, as the remainder was judged
                # SH-72 — a part-run week reads held when it still carries Monday's held lay (a day
                # missed leaves it short: the limit did not size that) or sits at the limit itself (the
                # days ahead cut to fit after an over-run)
                week_km_cap=_km_cap,
                week_km_bound=(_km_cap is not None and (
                    (_km_held and _km_week_now >= _week_km(full, _km_skip) - 0.5)
                    or _km_week_now >= _km_cap - 0.5)),
                week_km_carved=any(x.get("rot") is not None for x in sessions),
                week_km_laid=(None if _km_cap is None else _km_week_now),
                week_km_axis=_km_axis, block_km_ref=block_km_ref,   # §BLOCK
                long_max=(_long_max_read(sessions, fresh=[x for x in sessions if x["date"] not in from_history], wk=wk)
                          if long_km_cap else None))
            # §CARD3 — the as-laid prescription count, stamped BEFORE §CARD2 rewrites `runs` to
            # done+ahead below: the honest record of what was PRESCRIBED, kept distinct from what
            # was run (the header). Display/history provenance only since §FORM1 — no decision
            # reads it any more.
            pweek["intent_runs"] = pweek["runs"]
            # §REST — the gate refused a remainder day (volume held back, spacing kept): out loud.
            # Only sessions THIS generation laid speak for it — a pinned day carries an old week's fact.
            if any(s.get("rest_gated") for s in rem_s):
                pweek["rest_gated"] = True
                _shed = max((s.get("rest_shed_km") or 0.0) for s in rem_s)   # §REST2 — and how much
                if _shed:
                    pweek["rest_shed_km"] = _shed
                if any(s.get("cap_held") for s in rem_s):                  # SH-142 — and why
                    pweek["cap_held"] = True
            if _cap_trim_km >= REST_SHED_MIN_KM:      # SH-142 — the days ahead the ceiling dropped
                pweek["rest_gated"] = pweek["cap_held"] = True
                pweek["rest_shed_km"] = round((pweek.get("rest_shed_km") or 0.0) + _cap_trim_km, 1)
            _lshed = max([s.get("limit_shed_km") or 0.0 for s in rem_s] or [0.0])
            if _lshed:
                pweek["limit_shed_km"] = _lshed        # §LRDIST — caution: what the race's limit held back
            # §CARD2 — THE STRADDLING WEEK'S HEADER DESCRIBES THE WEEK, NOT THE PRESCRIPTION TRAIL.
            # The old header summed the PRESCRIBED elapsed days + the governed remainder ("display
            # numbers stay the prescription"), so every km the athlete ran OVER prescription made the current
            # week's headline SHRINK by the same amount: on 2026-08-07 my card said 35.8 km while
            # the week was really 29.1 run + 11.3 ahead = 40.4 — and it read SMALLER than the 38.3
            # down week, which I rightly called out. I overturned that design 2026-08-07
            # ("yes, do it"): elapsed days count at their ACTUAL distance (the per-session lines
            # already show "7.1k → 10.9k"; the header now agrees with them), remaining days at their
            # prescription. A prescription for a day ALREADY RUN is superseded by its actual
            # (§PRO20b's principle — "once the athlete has already run, the prescription is moot"), so a
            # same-day regen never counts today twice. `km = round(km_done + km_ahead, 1)` off the
            # ROUNDED parts, so the header identity det/card-truth asserts is exact by construction.
            # `week_actuals is None` (direct det fixtures) keeps the prescription-sum header verbatim.
            if week_actuals is not None:
                _ahead = [s for s in rem_s if (s.get("kind") or "") != "rest"]
                if today_trimp or _today_run:
                    _ahead = [s for s in _ahead if s["date"] > today.isoformat()
                              or (s.get("race") and not _today_run)]   # §RACE/SH-73 — race morning with
                    #                                                  a non-run activity logged: the
                    #                                                  race is still ahead; count it
                _ahead_km = round(sum(s.get("km") or 0.0 for s in _ahead), 1)
                pweek.update(
                    runs_done=week_actuals[0], km_done=week_actuals[1],
                    runs_ahead=len(_ahead), km_ahead=_ahead_km,
                    runs=week_actuals[0] + len(_ahead),
                    km=round(week_actuals[1] + _ahead_km, 1),
                    **({"day_share": True} if day_share else {}))   # §DAYSHARE — published
                # §P2b (0.60.4) — the bar's sheet keeps the same identity: lived days at what was run,
                # the remaining days at their lay. The lay above summed the as-laid sessions, so a week
                # run over its lay under-read its own sheet by every km of over-run and was labelled
                # "diverge" against a bar it was meeting (live week 2026-08-31: sheet 35.4, bar 59.4,
                # header 54.6).
                pweek["bar"] = _week_bar(intent_km=pweek["intent_km"], sessions=_ahead,
                                         lived_km=week_actuals[1])
            # §RACE/SH-73 — neither note below may overwrite `_week_bar`'s race-week note:
            # training_km == sheet_km ⇔ no race in the sheet, and only then is a bare over-run
            # the thing to explain.
            if long_held and pweek["bar"].get("diverge") \
                    and pweek["bar"].get("training_km") == pweek["bar"].get("sheet_km"):
                # §LRH — the sheet runs over the bar BECAUSE the long run kept its rung; say that,
                # not "diverge". `diverge` stays true: it is. §DAYSHARE — with every day ahead at its
                # own lay, the note says so too.
                pweek["bar"]["note"] = (("the long run keeps its rung and the days ahead keep their lay; "
                                         "the sheet runs over the bar by what the lived days ran over")
                                        if day_share else
                                        ("the long run keeps its rung; the sheet runs over the bar by "
                                         "what the easy days ran over"))
            elif day_share and not _rem_clipped and pweek["bar"].get("diverge") \
                    and (pweek["bar"].get("sheet_km") or 0) > (pweek["bar"].get("intent_km") or 0) \
                    and pweek["bar"].get("training_km") == pweek["bar"].get("sheet_km"):   # §RACE/SH-73
                pweek["bar"]["note"] = ("the days ahead keep their lay; the sheet runs over the bar by "
                                        "what the lived days ran over")
            # §PRO9 — surface the ceiling at week level too, exactly as the full-week path does; the
            # straddle branch built `pweek` by hand and never carried it, so a capped straddle week
            # showed the note on the session but nothing on the card.
            # §PAST — read the flag only off sessions THIS generation laid. A pinned day carries the
            # flag from the cap that was in force when it was written, and the card names `long_km_cap`
            # — today's trailing-4wk number. Pairing an old decision with today's figure is the §6e2
            # defect (a sentence asserting something adjacent to what was measured), so a pinned day
            # no longer speaks for the week's current ceiling.
            if long_km_cap and any(s.get("long_step_capped") for s in sessions
                                   if s["date"] not in from_history):
                pweek["long_step_capped"] = long_km_cap
            if long_km_cap and any(s.get("long_max_capped") for s in sessions
                                   if s["date"] not in from_history):
                pweek["long_max_capped"] = True            # §LRMAX — as the full-week path
            if av_dates:                                   # §AV — laid around away days (PRIVATE-only
                pweek["av_dates"] = av_dates               # field; the public plan view strips it)
                if av_shed:
                    pweek["av_shed"] = av_shed
            if forced_deload:                              # §PULL — same two flags, same sentence, as
                pweek["deload_forced"] = True              # the full-week path stamps below
                pweek["intent"] = "Down week — forced deload (consecutive near-ceiling weeks)"
            elif deload_pulled:
                pweek["deload_pulled"] = True
                pweek["intent"] = f"Down week — brought forward: {streak_in} near-ceiling weeks in a row"   # SH-56
            _rot_intent(pweek)                             # §ROT — the sentence names only a run that is laid
            # §PRO6 (0.26.1) — fold the straddling week into the near-ceiling streak + trough
            # anchor, judged exactly as the frozen fold will judge this same week next Monday
            # (down/taper intent resets; otherwise its proj_acwr counts against NEAR_CEILING_ACWR
            # and trimp_total anchors the trough). This branch `continue`s past the full-week
            # bookkeeping, so a down week UNDERWAY never reset the streak: on the 2026-08-19 live
            # plan, three near-ceiling lived weeks + the straddling shape down week left
            # consec_hard at 3, §PRO6 tripped on the very next week, and §PRO11 pulled the base's
            # END down week forward — two consecutive absorption weeks, no recovery left in the
            # block tail, and the miscount cascaded a second pull plus a forced pure-easy deload
            # into the build phase. Which DAY of the week the plan is regenerated on must not
            # re-phase the road — this is the fold's judgment applied at lay time.
            if assertive:
                if _is_down(wk) or _is_taper(wk) or forced_deload:     # §PULL — a recovery trough
                    consec_hard = 0
                else:
                    # §RACE/SH-73 — the fold reads what the full-week path's lay-time fold reads:
                    # the PRE-race numbers (its fold runs before its `_place_race`). Tuesday must
                    # decide what Monday decided. Non-race weeks: `_gov_eow is eow` and
                    # `_gov_trimp_total == pweek["trimp_total"]`, so nothing changes. SH-69 — on a
                    # tune-up's week both paths fold the larger of the race-free and race-in eow
                    # (above), and anchor the trough on the training the week was built with, which the
                    # week carries for the frozen fold (`trough_trimp`).
                    consec_hard = consec_hard + 1 if (_fold_eow and _fold_eow >= NEAR_CEILING_ACWR) else 0
                    if _gov_trimp_total:
                        last_nondown = _gov_trimp_total + _tu_took   # SH-69 — as the full-week path
                        if _tu_mon is not None:
                            pweek["trough_trimp"] = round(last_nondown, 1)   # SH-69 — for the frozen fold
            weeks.append(pweek)
            blk_longs.append(max(week_actual_long or 0.0, _week_long_km(rem_s)))
            blk_eqs.append(round((week_actual_eq or 0.0) + _week_eq_km(rem_s), 2))
            blk_seq.append(max(week_actual_seq or 0.0,                             # §HANDOVER — the bout already
                               max((_bout_eq_km(x) for x in rem_s), default=0.0)))   # logged this week counts, as
            #                                                                          the long run's does above
            continue
        # §PRO10 — the progressive-overload floor: an assertive BUILDING week's allowance may not be
        # soft-clipped below (1+PROG_RAMP)× the last realised non-down load (the state-based ceiling
        # equilibrates; progression is a demand the acute brakes then bound). Building weeks only:
        # peak trims into specificity by design, taper/down/forced-deload keep their deliberate drops.
        # SUSPENDED whenever §PRO5 has EASED the ride cap (eff_cap < ACWR_SOFT): the floor's premise
        # is continued clean absorption, and the eased cap is the engine MEASURING that absorption is
        # lagging — the responsiveness brake outranks the progression demand, always.
        # §PRO9 + §3.1/§PRO17 — the biomechanical ceilings, hoisted above the governor call because they are
        # now INPUTS to it rather than a post-hoc reshape test. Week grain and session grain, one step.
        prior_longs = seed_longs + blk_longs
        trailing = [x for x in prior_longs[-LONG_RUN_STEP_WINDOW:] if x]
        long_km_cap = (round(LONG_RUN_STEP_CAP * max(trailing), 1)
                       if (assertive and trailing) else None)
        prior_eq = seed_eq + blk_eqs
        trailing_eq = [x for x in prior_eq[-BIO_EQ_WINDOW:] if x]
        bio_cap = (BIO_EQ_STEP * max(trailing_eq)) if (assertive and trailing_eq) else None
        prior_seq = seed_seq + blk_seq
        trailing_seq = [x for x in prior_seq[-BIO_EQ_WINDOW:] if x]
        session_eq_cap = (SESSION_EQ_STEP * max(trailing_seq)) if (assertive and trailing_seq) else None
        prog = ((1 + PROG_RAMP) * last_nondown
                if (assertive and last_nondown and eff_cap >= ACWR_SOFT - 1e-9
                    and not is_down and not is_taper
                    and not is_peak and not forced_deload) else None)
        _gov_kw = dict(ramp_max=ramp,   # SH-69 — the search's arguments, shared with its tune-up pass
                       soft_ctl_floor=soft_ctl_floor, days_override=av_days, av_blocked=av_off,
                       prog_floor=prog, shape_neutral=assertive,
                       session_eq_cap=session_eq_cap, week_eq_cap=bio_cap,
                       long_km_cap=long_km_cap, actual_floor=act_floor,
                       ladder=assertive, prev_tail=prev_tail,   # §PRO24/§REST
                       week_km_cap=_km_cap, week_km_skip=_km_skip)   # SH-72 — the athlete's weekly distance
        allowed = _intent_trimp(ctl, atl, wk, wk_start, easy_pace_sec, eff_cap, zones, **_gov_kw)   # SH-142
        if assertive and not is_taper:
            # ride the layered ceiling on building weeks; hold a proportional recovery trough on down
            # weeks (BUILD_DOWN_FRAC of the last realised non-down load), always governor-capped. The
            # TAPER is excluded — it is a DELIBERATE pre-race volume drop, so it keeps the shape intent
            # (the designed taper curve), never the ceiling. A forced deload (§PRO6) recovers like a down.
            if is_down or forced_deload:
                # recovery trough off the last realised non-down load; if no anchor yet (a phase that
                # OPENS on a down week before any building week), fall back to the shape's reduced intent
                # — NEVER the full ceiling (the trough is a masters/post-illness safety guarantee).
                target = (BUILD_DOWN_FRAC * last_nondown) if last_nondown else intent_trimp
            else:
                target = allowed
            chosen = min(target, allowed)
        else:
            chosen = min(intent_trimp, allowed)        # caution (or assertive taper) — designed shape
        chosen = _shadow_charge(wk, wk_start, chosen)  # SH-142 — a capped week takes the uncapped road's
        # SH-69 — a week that holds a tune-up is searched again with the race laid in it (`_lay_breaches`),
        # from the charge it would lay without the race down to the floor; the lay's judges below carry
        # the same race, so the final lay answers to the same test
        _tu = _tuneup_in_week(race, wk_start_d)
        _tu_kw = _tuneup_kw(_tu, chosen, easy_pace_sec)
        _tu_took = 0.0                   # SH-69 — the training the race took, which the trough anchor keeps
        _trough = None
        if _tu_kw:
            _tu_hi = chosen
            chosen = _intent_trimp(ctl, atl, wk, wk_start, easy_pace_sec, eff_cap, zones, site="week_tu",
                                   race_hi=chosen, **_tu_kw, **_gov_kw)
            _tu_took = _tu_hi - chosen
        # §PRO6/E — a forced deload is a genuine recovery week: strip quality (pure easy), so a
        # tissue-protection deload never prescribes the highest-stress interval session.
        wk_zones = None if forced_deload else zones
        week_lay = lambda t, **kw: _distribute_week(wk, _date(wk_start), t, easy_pace_sec, wk_zones, **{
            "long_km_cap": long_km_cap, "days_override": av_days, "av_blocked": av_off,
            "ladder": assertive, "prev_tail": prev_tail,   # §PRO24/§REST
            "carve_eq_cap": bio_cap,   # §ROT — the run fits the week's eq ceiling
            "carve_race_offs": _race_offsets(race, wk_start),   # …and keeps off races
            **kw})
        # §PRO9 — long-run progression cap (assertive-only; caution passes None ⇒ byte-identical). The
        # baseline is the longest run of the trailing LONG_RUN_STEP_WINDOW weeks (recent actuals seeded +
        # this block's earlier weeks). The cap applies to EVERY week (down/taper included): it only ever
        # REDUCES, so a deliberately-short recovery/taper long sits below the cap and is untouched — but a
        # week whose long would JUMP past +10% is clipped even on a down week (exempting them let a
        # recovery week's naturally-larger long leap past the cap and reset the baseline for the rest).
        # §3.1 — the biomechanical soft ceiling: the week's pace-weighted eq_km may not jump beyond
        # BIO_EQ_STEP × the MAX eq_km of the trailing BIO_EQ_WINDOW weeks (recent actuals seeded + this
        # block's earlier weeks). Assertive-only; caution passes no cap ⇒ byte-identical.
        lay_judge = dict(ctl=ctl, atl=atl, wk=wk, start=wk_start, cap=eff_cap,
                         ramp_max=ramp, soft_ctl_floor=soft_ctl_floor, prog_floor=prog,
                         shape_neutral=assertive, session_eq_cap=session_eq_cap, week_eq_cap=bio_cap,
                         long_km_cap=long_km_cap, actual_floor=act_floor, week_km_cap=_km_cap, week_km_skip=_km_skip,   # SH-72
                         **_tu_kw)   # SH-69 — the final lay is judged with the race too, above the same floor
        week_judge = lambda sess, day_trimps, t: _lay_breaches(sess=sess, dt=day_trimps, charge=t, **lay_judge)
        if av_frac < 1.0:
            # §AV — shed days take their load with them: a travel week is LIGHTER, never the full budget
            # crammed into the surviving days. SH-122 — a week laid as its long run alone keeps the whole
            # charge when the week with no day away fits it too (_av_keep).
            _avk = _shadow_replay(("avkeep", wk_start),   # SH-142 — the road's share: the capped home
                                  lambda: _av_keep(week_lay, chosen, av_days, av_frac, week_judge))
            #                         lay sheds where the uncapped one breaches, and kept the whole charge
            chosen *= _avk
            _tu_took *= _avk                 # SH-69 — the away share holds on the race's take too
        sessions, dt, chosen, lay_stepped, lay_moves = _lay_within_ceiling(
            week_lay,
            chosen,
            week_judge,
            swap=dict(judge=dict(lay_judge, actual_floor=None), av_blocked=av_off, prev_tail=prev_tail,
                      race_offsets=_race_offsets(race, wk_start), adjust=adjust),
            jr=True)   # SH-122 — rest or lift a short rung, whichever passes
        _km_held = _week_km_held(week_lay, chosen, _km_cap, _km_skip)   # SH-72 — did the athlete's limit stop it?
        _km_lay_km = _week_km(sessions, _km_skip)            # SH-72 — …as laid, before a check-in eases it
        sessions = _uncarve_eased(sessions, adjust, wk, easy_pace_sec)   # §ROT — before the check-in eases it
        adjusted = _apply_adjustment(sessions, dt, adjust)  # mutates copies; reduces only
        sessions, dt = adjusted["sessions"], adjusted["dt"]
        _race_seed = (ctl, atl)   # §RACE — the seed to re-publish from once the race is laid
        _ctl_start = ctl                               # §LIMITS — CTL at the start of the week
        ctl_n, atl_n, eow, peak, eow_flat, m_ctl_n = _project_week(ctl, atl, wk_start, dt,
                                                                   actual_floor=act_floor)   # §PRO20b
        # §H1 — a structured quality session carries a FIXED TRIMP floor (easy wu/cd + ≥1 work rep)
        # the governor cannot shrink; at low CTL that floor's mid-week spike pushes PEAK ACWR past the
        # hard cap even while end-of-week stays under the soft cap. When it does, drop THIS week's
        # quality to pure easy (easy load scales toward zero, so the hard cap can always be met) and
        # re-govern. Quality returns automatically once CTL can afford it — self-heals as fitness
        # rebuilds. Preserves the deliberate EOW soft bound + normal-transient tolerance; the hard
        # ceiling only catches this low-CTL floor pathology, never a normal-CTL week.
        # §H2 (2026-06-29) — the SAME fixed quality floor erodes POLARIZATION the other way: when the
        # governor clips a week's easy volume hard at low CTL, the immovable HIGH-INTENSITY rep TRIMP
        # (threshold+interval — HARD_ZONES, MP exempt; see _hard_share) becomes a larger share of a
        # shrinking total, so the hard share climbs past (1 − POLARIZED_EASY_MIN) even while peak stays
        # UNDER the hard cap (§H1 never fires). That makes the plan more intense exactly when the athlete's most
        # fragile — the one safety-negative artifact the corrected EWMA exposed. Remedy = drop the
        # quality → easy and re-govern, like §H1. (MP share is bounded by the LOAD cap, not this
        # polarization floor — by design: on a hard-clipped deep week the fixed MP rep can ride large
        # as a share, but eow ACWR still ≤ soft cap, and MP is moderate specificity I asked to keep.)
        # CRITICAL DIFFERENCE: §H1 fires on a PEAK
        # breach when EOW is already near the soft cap, so its refill barely moves total load; §H2 can
        # fire when EOW is LOW (the quality spike, not volume, was the binding constraint), so a naive
        # refill to the soft cap would ADD load at low CTL — the exact thing the brake must not allow.
        # So §H2 CAPS the re-governed all-easy week at its PRE-DROP governed TRIMP. That is a load
        # BOUND, not load-neutrality: the pure-easy layout concentrates the week on the long run, so
        # the peak-ACWR cap can bind sooner on the re-govern and the week may carry LESS than
        # pre-drop (measured on a braked week 2026-07-04: 249 vs 282 TRIMP). The guarantee is
        # one-sided — total ≤ pre-drop, the mid-week peak falls — so suppressing intensity can never
        # raise load. Self-heals as CTL rebuilds.
        # §PRO17 — the rescue's OWN threshold now, not the governor's. See H1_RESCUE_ACWR.
        breach = bool(zones and peak and peak > H1_RESCUE_ACWR)
        eroded = bool(zones and not breach
                      and _hard_share(sessions, sum(dt.values())) > 1.0 - POLARIZED_EASY_MIN + 1e-9)
        # §3.1 — biomechanical spike: the week's pace-weighted eq_km jumped past the soft bio ceiling AND
        # the excess is from FAST km (its all-easy eq_km = week_km would sit under the cap, so dropping the
        # quality slice to easy fixes it — otherwise it's a volume issue that ACWR/CTL_RAMP already own).
        # Reuses the §H2 quality→easy reshape (proven-safe, only ever reduces): remove the high-damage fast
        # km, keep the aerobic volume. Assertive-only (bio_cap is None otherwise).
        week_km = sum((s.get("km") or 0.0) for s in sessions)
        bio_over = bool(zones and bio_cap and not breach and not eroded
                        and _week_eq_km(sessions) > bio_cap and week_km <= bio_cap)
        if (eroded or bio_over) and any(_is_carved(s) for s in sessions):
            # §ROT — the threshold run sits at the floor, so it goes first: back to the easy run it was
            # carved from, same TRIMP, `dt` untouched. Only a week still over loses the rest.
            _n = _displaced_strides(wk, sessions)
            sessions = [_uncarve(s, easy_pace_sec, strides=_n) for s in sessions]
            eroded = bool(zones and not breach
                          and _hard_share(sessions, sum(dt.values())) > 1.0 - POLARIZED_EASY_MIN + 1e-9)
            week_km = sum((s.get("km") or 0.0) for s in sessions)
            bio_over = bool(zones and bio_cap and not breach and not eroded
                            and _week_eq_km(sessions) > bio_cap and week_km <= bio_cap)
        # SH-142 — the road's quality strip: a week the uncapped road stripped is stripped here too; the
        # week's own reading still strips (the brake is a safety brake, so the two are OR-ed)
        _sb = _shadow_replay(("strip", wk_start), lambda: (bool(breach), bool(eroded), bool(bio_over)))
        breach, eroded, bio_over = bool(breach or _sb[0]), bool(eroded or _sb[1]), bool(bio_over or _sb[2])
        if breach or eroded or bio_over:
            pre_total = sum(dt.values())
            # §FORM1 — the re-govern search runs under the SAME governor contract as the primary call
            # (soft CTL floor, shape-neutral soft test, bio caps, long cap): it used to omit them — a
            # pre-§PRO8 fossil, unreachable while assertive required banked weeks (CTL was never low
            # there) — so a cold-start week that stripped quality was re-governed against RAW CTL≈1
            # and pinned at ~0 km. Caution passes every added kwarg as None/False ⇒ byte-identical.
            _rgov_kw = dict(ramp_max=ramp, soft_ctl_floor=soft_ctl_floor,
                            shape_neutral=assertive,
                            session_eq_cap=session_eq_cap, week_eq_cap=bio_cap,
                            long_km_cap=long_km_cap,
                            days_override=av_days, av_blocked=av_off,
                            actual_floor=act_floor, ladder=assertive,
                            prev_tail=prev_tail,   # §REST
                            week_km_cap=_km_cap, week_km_skip=_km_skip)   # SH-72
            allowed = _intent_trimp(ctl, atl, wk, wk_start, easy_pace_sec, eff_cap, zones=None, site="rescue",   # SH-142
                                    **_rgov_kw)
            # assertive still rides the (now pure-easy) ceiling; caution keeps min(intent, ceiling)
            chosen = allowed if (assertive and not is_down) else min(intent_trimp, allowed)
            # SH-69 — the re-govern sizes the tune-up's week with the race in it too, as the search above
            # did. The rescue's TRIGGERS read the race-free lay: the race's own spike and its threshold
            # minutes would fire §H1/§H2 on every tune-up week and strip quality the race does not touch
            # (its run-up is already cleared), the measured §RACE failure in a smaller form.
            _tu_kw = _tuneup_kw(_tu, chosen, easy_pace_sec)
            _tu_took = 0.0
            if _tu_kw:
                _tu_hi = chosen
                chosen = _intent_trimp(ctl, atl, wk, wk_start, easy_pace_sec, eff_cap, zones=None,
                                       site="rescue_tu", race_hi=chosen, **_tu_kw, **_rgov_kw)
                _tu_took = _tu_hi - chosen
            rescue_lay = lambda t, **kw: _distribute_week(wk, _date(wk_start), t, easy_pace_sec, None, **{
                "long_km_cap": long_km_cap,   # §PRO9 — keep the cap on re-govern
                "days_override": av_days, "av_blocked": av_off,
                "ladder": assertive, "prev_tail": prev_tail,   # §PRO24/§REST
                **kw})
            rescue_judge = dict(ctl=ctl, atl=atl, wk=wk, start=wk_start, cap=eff_cap,
                                ramp_max=ramp, soft_ctl_floor=soft_ctl_floor,
                                shape_neutral=assertive, session_eq_cap=session_eq_cap,
                                week_eq_cap=bio_cap, long_km_cap=long_km_cap, actual_floor=act_floor,
                                week_km_cap=_km_cap, week_km_skip=_km_skip,   # SH-72
                                **_tu_kw)   # SH-69
            rescue_breaches = lambda sess, day_trimps, t: _lay_breaches(
                sess=sess, dt=day_trimps, charge=t, **rescue_judge)
            if av_frac < 1.0:
                _avk = _av_keep(rescue_lay, chosen, av_days, av_frac,   # §AV — the shed prorate holds
                                rescue_breaches)                        # on the re-govern too
                chosen *= _avk
                _tu_took *= _avk                                        # SH-69
            # SH-105 — nor on a taper or a forced deload: `chosen` above rides the ceiling there, and the
            # week's volume is reduced on purpose (a down week re-lays at the shape's own down intent).
            if eroded or bio_over or forced_deload or is_taper:
                chosen = min(chosen, pre_total)    # never add volume when suppressing intensity
            sessions, dt, chosen, rescue_stepped, rescue_moves = _lay_within_ceiling(
                rescue_lay,
                chosen,
                rescue_breaches,
                swap=dict(judge=dict(rescue_judge, actual_floor=None), av_blocked=av_off,
                          prev_tail=prev_tail, race_offsets=_race_offsets(race, wk_start), adjust=adjust),
                jr=True)   # SH-122
            lay_stepped = lay_stepped or rescue_stepped
            _km_held = _week_km_held(rescue_lay, chosen, _km_cap, _km_skip)   # SH-72
            _km_lay_km = _week_km(sessions, _km_skip)
            lay_moves = rescue_moves
            adjusted = _apply_adjustment(sessions, dt, adjust)
            sessions, dt = adjusted["sessions"], adjusted["dt"]
            ctl_n, atl_n, eow, peak, eow_flat, _ = _project_week(ctl, atl, wk_start, dt,
                                                                 actual_floor=act_floor)   # §PRO20b
        if lay_moves:
            sessions.sort(key=lambda s: s["date"])
        ctl, atl = ctl_n, atl_n  # carry forward the FINAL distribution, stepped exactly once
        if assertive:
            recovery_wk = is_down or forced_deload or is_taper
            if not recovery_wk:
                # anchor the next trough on realised load. SH-69 — on a tune-up's week, with the training the
                # race took added back: the trough is sized off the week the plan built, or the down week after
                # a tune-up the floor held would be cut a second time (by a fifth again on the seed fixture)
                last_nondown = sum(dt.values()) + _tu_took
                if _tu is not None:
                    _trough = last_nondown       # SH-69 — published below for the frozen fold
            #   the §PRO6 streak is folded below the race (SH-69): on a tune-up week it reads the race-in week
        # caution: "clipped" = governor reduced below the shape intent. Assertive: the ceiling IS the
        # target, so a week is never "clipped against intent" — the surfaces shouldn't cry fatigue.
        clipped = (not assertive) and chosen < intent_trimp - 1
        if clipped:
            clipped_any = True
        # §RACE — the race is laid LAST, after every governing and re-governing path has finished
        # with the week. It cannot be laid earlier: its ~435 TRIMP takes peak ACWR past
        # H1_RESCUE_ACWR, which fires §H1's quality→easy rescue, and the rescue RE-LAYS the week —
        # discarding the race and re-riding the assertive ceiling (measured: race week 30.1 km →
        # 76.3 km, race gone). Those gates exist to reshape the days the plan CONTROLS; race day is
        # not one of them. §H1b's lesson a third time — a fixed day must not drive a gate that
        # rewrites the negotiable ones.
        # The published projection is then re-rolled from the same seed WITH the race in it, so the
        # week's ACWR *and CTL* describe the week that will actually be run — and `ctl, atl` carry
        # THAT forward, because the athlete does. The first cut re-rolled the reading and threw the
        # fitness away (`_rc, _ra` computed and discarded): race week published a `proj_ctl` 13 points
        # under the week it had just laid, and `end_ctl`/`end_atl` — the seed the NEXT block starts
        # from — described a taper with no race in it. On a single-A road that is only a lie on a
        # chart; on a §6q chain it is a governor input, and the bridge after an intermediate A-race
        # was being sized off a fatigue number that omitted a marathon (measured on the multi-A
        # golden: end_atl 48.3 where the race-inclusive value is 75.1). Laying a session and not
        # carrying its load is the same class of error §PRO20b and §101 each cost a release.
        #
        # What does NOT move is the GOVERNOR's own reading. `proj_acwr_soft` is the decision variable
        # the soft test compared against the ride cap (§PRO23), and the search decided before the race
        # existed — so it keeps the pre-race pair, and a reader checking "was this week held under the
        # cap?" still gets the number the cap was applied to. Publishing the post-race reading there
        # would make the one field whose job is to be checkable un-checkable on the one week that
        # matters. Same reasoning for `prog_ridden` below, which reads `atl_n`/`ctl_n`.
        # SH-69 — a TUNE-UP's week is the case that rule implies: its search applied the cap to the week
        # with the race laid in it as well as to the lay without it, so both fields read the larger of
        # the two readings, the one that decided. Where that reading is the last-day sample and the
        # race is on the last day, the race-in test sampled the day before it (`_lay_breaches`), so
        # the fields keep the race-free reading. The §PRO6 fold takes the larger eow of the two as well:
        # the training around the race was sized to make room for it, so its race-free reading can fall
        # below NEAR_CEILING_ACWR on a week at the ceiling with the race, and the streak would reset as
        # if the week were a deload; and a weekend race that replaces the long run lowers the last-day
        # ratio, and the streak would reset the same way (a race-in-only fold moved the forced deload
        # in 12 of 291 seed-fixture placements). Where the race costs no more, the fold is the old one.
        _gov_eow, _gov_flat = eow, eow_flat      # §PRO23 — what the governor actually compared
        _tu_read = None                          # SH-69 — (eow, flat, mean CTL, end CTL, end ATL) with the race
        _sess_r, _dt_r = _place_race(sessions, dt, race, wk_start, easy_pace_sec=easy_pace_sec,
                                     strides=_displaced_strides(wk, sessions))   # §ROT
        if _sess_r is not sessions:
            sessions, dt = _sess_r, _dt_r
            ctl, atl, eow, peak, eow_flat, _m_r = _project_week(_race_seed[0], _race_seed[1],
                                                                wk_start, dt, actual_floor=act_floor)
            if _tu is not None:
                _tu_read = (eow, eow_flat, _m_r, ctl, atl)
        if assertive:                            # §PRO6 — the near-ceiling streak (SH-69: folded here)
            _fold = _gov_eow
            if _tu_read and _tu_read[0] is not None and (_fold is None or _tu_read[0] > _fold):
                _fold = _tu_read[0]
            if not (is_down or forced_deload or is_taper):
                consec_hard = consec_hard + 1 if (_fold and _fold >= NEAR_CEILING_ACWR) else 0
            else:
                consec_hard = 0                  # any recovery/taper week resets the §PRO6 streak
        # §PRO23 — computed ONCE so the published field can tell "the search never produced a
        # reading" (None) apart from "the search produced 0.0" (a real value). `or 0.0` used to
        # collapse both into 0.0, which is a number the search never decided.
        _soft = (None if _gov_flat is None and _gov_eow is None else
                 _eow_soft(_gov_eow, _gov_flat, m_ctl_n, ctl_n, atl_n, assertive, soft_ctl_floor))
        _tu_last = bool(_tu_read and not (assertive and _tu_read[1] is not None and _tu_read[2])
                        and _race_last_sampled(_tu, wk_start))   # SH-69 — the race is the last-day sample
        if _tu_read and not _tu_last and (_tu_read[0] is not None or _tu_read[1] is not None):   # SH-69
            _soft_r = _eow_soft(*_tu_read, assertive, soft_ctl_floor)
            if _soft_r is not None and (_soft is None or _soft_r > _soft):
                _soft = _soft_r
        _shadow_note_sizes(wk_start, sessions, race, adjust)   # SH-142 — the shadow pass records what it laid
        week = {**wk, "start": wk_start, "sessions": sessions,
                # §PRO9 — honest count (the cap can add easy days to hold volume). §CARD — non-rest
                # only: _apply_adjustment turns a 0×-eased day into a `rest` session, which stays in
                # the listing as a note but is not a run the header may claim.
                "runs": sum(1 for s in sessions if (s.get("kind") or "") != "rest"),
                "km": round(sum(s["km"] for s in sessions), 1),
                "trimp_total": round(sum(dt.values()), 1), "proj_acwr": eow, "peak_acwr": peak,
                "proj_acwr_flat": eow_flat,
                # §PRO23 — the governor's OWN decision variable, published rather than left to be
                # reconstructed. `proj_acwr` is the last-day sample and `proj_acwr_flat` the raw
                # shape-neutral one; NEITHER is what the soft test compared against the ride cap once
                # §PRO8's floor engages, because that divides by the week's MEAN CTL. Readers that
                # guessed with `proj_ctl` over-read it by ~5% on a steep low-CTL week.
                # §RACE — `_gov_*` is `eow`/`eow_flat` on every week but a race week, where it is
                # the pre-race pair: this field must equal what the SEARCH compared, never the
                # honesty re-roll laid on top of it.
                "proj_acwr_soft": None if _soft is None else round(_soft, 4),
                "proj_ctl": round(ctl, 1),    # §PRO5 — projected end-of-week CTL (the response feedback signal)
                # §PRO25 — publish the intent the week was actually GOVERNED to, not the skeleton's
                # template km. In CAUTION `chosen = min(intent_trimp, allowed)`, so the skeleton IS the
                # ask and `clipped` carries the governor's cut — `wk["km"]` stays, byte-identical. In
                # ASSERTIVE the week rides the ceiling (`chosen = allowed`) and the template is not the
                # ask at all: measured on my 2026-08-24 plan the published intent ran 1.76–3.34× BELOW
                # the laid sheet across the whole base phase and then snapped to ~1.00× at the
                # base→build boundary — a phase-dependent discontinuity in the one field whose job is to
                # be the honest bar. §PRO13 and §6e3 already recompute this same intent for the straddle
                # path's decisions and for the sentence it prints; it was simply never PUBLISHED, so
                # every reader downstream still had to guess from the skeleton (the house rule: a
                # governor publishes its decision variable rather than making its readers reconstruct
                # it). §AV's shed is inside `chosen` deliberately — a travel week's intent IS lighter.
                # ⚠ This is the denominator any "was the block absorbed?" test must use: against the
                # skeleton, absorbed_frac read ~2.4 in base and ~1.0 in build for identical adherence.
                "intent_km": (round(chosen / TRIMP_PER_KM, 1) if assertive else wk["km"]),
                "adjusted": adjusted["touched"], "clipped": clipped}
        # §CARD3 — the as-laid prescription count. At lay time it equals the header's honest count;
        # once the week is lived, §CARD3's elapsed true-up rewrites `runs` to actuals and THIS field
        # keeps the bar the athlete was actually set (what §6e banking judges adherence against).
        week["intent_runs"] = week["runs"]
        if _trough is not None:
            # SH-69 — the trough anchor this lay used, which the frozen fold reads in place of
            # `trimp_total` once the week is lived: that total holds the race and not the run it
            # displaced, so the down week after a tune-up moved when the week froze. Tune-up weeks only.
            week["trough_trimp"] = round(_trough, 1)
        # §REST — the spacing gate refused a day this week wanted (volume held back rather than a
        # streak chained): surfaced so the lighter week says so out loud. Read off the sessions THIS
        # generation laid, like §PRO9's cap flag.
        if any(s.get("rest_gated") for s in sessions):
            week["rest_gated"] = True
            _shed = max((s.get("rest_shed_km") or 0.0) for s in sessions)     # §REST2 — and how much
            if _shed:
                week["rest_shed_km"] = _shed
            if any(s.get("cap_held") for s in sessions):                      # SH-142 — and why
                week["cap_held"] = True
        _lshed = max([s.get("limit_shed_km") or 0.0 for s in sessions] or [0.0])
        if _lshed:
            week["limit_shed_km"] = _lshed           # §LRDIST — caution: what the race's limit held back
        # §PRO10 — honest label: this week's load sits where the SOFT cap alone wouldn't have put it
        # (the progression floor lifted it; the acute brakes cleared it). The soft-test value is
        # recomputed the way the governor judged it (floored denominator when §PRO8 is active).
        if prog is not None and atl_n is not None and ctl_n:
            eow_soft_final = atl_n / max(ctl_n, soft_ctl_floor or 0.0)
            if _tu_read and _tu_read[3] and not _tu_last:   # SH-69 — the race-in week too, the larger
                eow_soft_final = max(eow_soft_final, _tu_read[4] / max(_tu_read[3], soft_ctl_floor or 0.0))
            if eow_soft_final > eff_cap + 1e-6:
                week["prog_ridden"] = True
        if forced_deload:                          # §PRO6 — tell the truth: a tissue-protection deload
            week["deload_forced"] = True
            week["intent"] = "Down week — forced deload (consecutive near-ceiling weeks)"
        elif deload_pulled:                        # §PRO11 — the shape's own down week, arrived early
            week["deload_pulled"] = True
            week["intent"] = f"Down week — brought forward: {streak_in} near-ceiling weeks in a row"   # SH-56
        _rot_intent(week)                          # §ROT — the sentence names only a run that is laid
        if long_km_cap and any(s.get("long_step_capped") for s in sessions):
            week["long_step_capped"] = long_km_cap   # §PRO9 — the +10% ceiling that bound this week's long
        if long_km_cap and any(s.get("long_max_capped") for s in sessions):
            week["long_max_capped"] = True           # §LRMAX — the absolute ceiling held this week's long
        week["eq_km"] = _week_eq_km(sessions)        # §3.1 — the week's damage-equivalent km (bio load)
        if bio_over:                                 # §3.1 — the soft bio ceiling reshaped this week to easy
            week["bio_capped"] = round(bio_cap, 1)
        week["bar"] = _week_bar(intent_km=week["intent_km"], sessions=sessions)   # §P2 (0.59.0)
        published_moves = [{"from": s["moved_from"], "to": s["date"]}
                           for s in sessions if s.get("moved_from")]
        if published_moves:
            week["run_moved"] = published_moves
        week["limits"] = _week_limits(               # §LIMITS (0.58.0) — the limits as one object
            assertive=assertive, eff_cap=eff_cap,
            acwr_laid=(week.get("proj_acwr_soft") if week.get("proj_acwr_soft") is not None
                       else (eow_flat if eow_flat is not None else eow)),
            clipped=bool(clipped or lay_stepped or lay_moves), long_cap=long_km_cap, long_laid=_week_long_km([s for s in sessions if not s.get("race")]), race_week=any(bool(s.get("race")) for s in sessions),
            long_bound=bool(week.get("long_step_capped")),
            eq_week_cap=bio_cap, eq_week_laid=week["eq_km"], eq_week_bound=bool(bio_over),
            eq_sess_cap=session_eq_cap, eq_sess_laid=max((_bout_eq_km(x) for x in sessions), default=0.0),
            streak=(streak_in if (forced_deload or deload_pulled) else consec_hard),   # SH-56 — the streak that decided
            streak_bound=bool(forced_deload or deload_pulled),
            streak_exempt=("peak" if is_peak else None),     # §MESO4 — say why a streak past its limit stands
            ramp_cap=ramp, ctl_gain=(ctl - _ctl_start),
            long_max=_long_max_read(sessions, wk=wk) if long_km_cap else None,
            # SH-72 — held only when the week is still as the limit laid it: a check-in that eased it
            # afterwards sized it, not the limit
            week_km_cap=_km_cap,
            week_km_bound=bool(_km_held and _week_km(sessions, _km_skip) >= _km_lay_km - 0.05),
            week_km_carved=any(x.get("rot") is not None for x in sessions),
            week_km_laid=(round(_week_km(sessions), 1) if _km_cap is not None else None),
            week_km_axis=_km_axis, block_km_ref=block_km_ref)   # §BLOCK
        if av_dates:                                 # §AV — laid around away days (PRIVATE-only field;
            week["av_dates"] = av_dates              # the public plan view strips it)
            if av_shed:
                week["av_shed"] = av_shed
        # §REST — hand the NEXT week this week's tail as actually laid (post-adjustment: a 0×-eased
        # day is a rest and breaks the streak).
        prev_tail = _week_run_tail(sessions, wk_start)
        weeks.append(week)
        blk_longs.append(_week_long_km(sessions))
        blk_eqs.append(week["eq_km"])
        blk_seq.append(max((_bout_eq_km(x) for x in sessions), default=0.0))   # §PRO17/§AARHUS
    for w in weeks:                       # honesty pass — relabel governor-gutted long runs (§6f Step F)
        _mark_load_integrity(w, zones)
    # §PRO9/§3.1 carry-out — the trailing long-run + eq_km windows (seed + this block's weeks), tail-trimmed,
    # so the next phase's caps continue off a continuous history instead of resetting at each phase boundary.
    out_longs = (seed_longs + blk_longs)[-LONG_RUN_STEP_WINDOW:]
    out_eq = (seed_eq + blk_eqs)[-BIO_EQ_WINDOW:]
    return weeks, {"clipped_by_acwr": clipped_any,
                   "end_ctl": ctl, "end_atl": atl,   # §SEED6 — full precision; generate_plan rounds the displayed block
                   "consec_hard": consec_hard, "last_nondown": last_nondown,   # §PRO6 carry-out
                   "recent_longs": out_longs, "recent_eq": out_eq,
                   "recent_session_eq": (seed_seq + blk_seq)[-BIO_EQ_WINDOW:],   # §PRO9/§3.1/§PRO17
                   "prev_tail": prev_tail}   # §REST carry-out — the last laid week's run-day tail,
                   #                          so the next phase's seam gate sees a continuous history


def generate_rebase(block_start, ctl0, atl0, easy_pace_sec, adjust=None, shape=None):
    """The Phase-0 re-base block (§6d) — `generate_block` over `REBASE_SHAPE` (or a shorter slice —
    §FORM1 removed adherence-earned graduation; the slice is the §PER1 runway clamp, taken when the
    first race is closer than re-base + taper; volumes and the ACWR ceiling are identical, only the
    week count changes). Thin wrapper kept so callers and diffs stay stable now that the generator
    is phase-agnostic for base-build (§6f)."""
    return generate_block(shape or REBASE_SHAPE, block_start, ctl0, atl0, easy_pace_sec, adjust)


# §PRO7 — finish-TIME projection. The honesty valve I asked for: a short runway isn't a
# refusal, it's a SLOWER projected finish — so quantify it. Anchored on the Daniels VDOT marathon-pace
# zone (the pace a runner TRAINED to that effective VO₂max holds), then slowed by an endurance penalty
# when projected race-day CTL is below the distance's healthy-finish floor: an undertrained body fades
# over 42 km. The absolute time is a rough ESTIMATE (real marathon time also rides fuelling, pacing,
# heat, the day); the ROBUST signal is the comparative — more runway ⇒ more CTL ⇒ less fade ⇒ faster.
RACE_KM = {"marathon": 42.195, "half": 21.0975, "10k": 10.0, "5k": 5.0}
FADE_PER_CTL = 0.008   # +0.8% to race pace per CTL point of endurance deficit below the floor
FADE_CAP = 1.35        # never project worse than +35% (beyond that it's a walk, not a time the model owns)

# §FT1 — Model A: race-day state → finish time. The one-sided fade above becomes one branch of a
# durability curve that is STRICTLY monotone through the whole CTL range (det/ft-monotone), so the
# objective finally has a gradient in load everywhere training lives: max safe load = min predicted
# time BY CONSTRUCTION (log §33). Below the floor the old fade is reproduced exactly (the §PER1 F2/F3
# verdicts stay byte-identical at neutral inputs); above it the gain saturates toward a fully-built
# athlete's load with the SAME slope at the floor (C¹: FT_DUR_GAIN = FADE_PER_CTL × FT_DUR_TAU).
# τ and the ladder/shrinkage priors are OUR operationalization, calibrated 2026-07-26 on my
# 4-marathon corpus (CTL 67/92/98/109 → actual/VDOT-base 1.215/1.163/1.339/1.134; robust L1 fit —
# the three cleanly-executed races land within ±1.5%, the 2023-05 first-marathon blow-up (+16%) is
# band evidence for §FT3, not curve). Durability-via-the-long-run is Davis-consistent (Maunder,
# Seiler & Plews 2021 on durability; Daniels/Gilbert for the speed axis).
FT_DUR_TAU = 20.0                        # CTL pts to ~63% of the above-floor durability gain
FT_DUR_GAIN = FADE_PER_CTL * FT_DUR_TAU  # 0.16 — max fractional gain above the floor (C¹ tie)
FT_LADDER_REF = 0.70    # longest-long / race-km ratio at which the ladder term is neutral (Λ=1) —
FT_LADDER_RHO = 0.40    # my whole race corpus sits at 0.71, so the ladder SHAPE is a prior, not
FT_LADDER_L = 0.25      # a corpus fit: ~+8% at ratio 0.28 (12 km longs) vs 0.71 (30 km longs)
FT_SHRINK_K = 2         # shrinkage prior strength: the population curve counts as K pseudo-races
FT_LADDER_TRAIL_DAYS = 56   # trailing window for "longest long" race-readiness (§PRO9's lever)
# §FT9 — the SAME window governs how recent the speed anchor must be to describe TODAY. The two
# state axes must agree on what "recent" means: the ladder already degrades honestly past this
# window (no qualifying long ⇒ long_km_now None ⇒ Λ exactly 1.0, the neutral prior), while v₀ used
# to be the last EWMA point at ANY age — so a runner back after a layoff was shown a pre-layoff
# value as "off today's shape". My own corpus cannot calibrate a detraining decay to fix that
# properly (4 gaps ≥14 days, max 21, re-measurement scattering −9.5 to +0.1 pts per 30 days), and
# inventing one would be exactly the guess this engine refuses. So the model does not decay a stale
# anchor — it declines to call it today.
FT_ANCHOR_TRAIL_DAYS = FT_LADDER_TRAIL_DAYS
FT_MARA_TOL = 0.04      # historical race auto-detect: distance within ±4% of the marathon
FT_RACE_TAG_TOL = 0.05  # a run tagged as a race within ±5% of a standard distance is that race (GPS noise)
FT_RACE_NEAR_TOL = 0.10  # 5–10% off: a non-standard course near it, its time scaled to the distance (Riegel)
FT_RIEGEL_K = 1.06       # Riegel (1981): T2 = T1 · (D2 / D1)^1.06
FT_RACE_PACE_MIN = (2.5, 12.0)   # min/km sanity gate for a tagged race (a mis-tag, a walk, a bad clock)
FT_MIN_CTL = {"marathon": 45, "half": 35, "10k": 25, "5k": 20}   # healthy-finish floors (§PER1)

# §FT3 — the prediction is a BAND, never a point (my decision: the range is the headline; a
# point invites anchoring on false precision). Predictive spread in log-time, composed from what
# is genuinely uncertain — ln(actual) = ln(P50) + ε_race + ε_c + ε_state + ε_runway:
#   race    — race-to-race execution noise, measured as the corpus log-residual spread about its
#             own mean (the athlete's 4 marathons: 0.066 — the 2023-05 blow-up lives here, deliberately);
#   calib   — posterior spread of the per-runner correction, σ_race/√(n+K) — shrinks as races land;
#   state   — speed-projection risk, proportional to the PROJECTED eVO₂ gain (truth-anchoring ⇒
#             zero projected gain ⇒ zero state risk: the band narrows as runs land, structurally);
#   runway  — completion risk per remaining week (illness/life between now and the start line).
# Cold start (no raced corpus) is wide BY DESIGN — the "never frustrates the runner" clause.
FT3_Z = 1.2816              # 80% central band (P10–P90)
FT3_SIGMA_RACE_FLOOR = 0.05  # never claim a race varies less than ±5% — no corpus is that clean
FT3_SIGMA_RACE_COLD = 0.08   # population race-noise prior when no raced datapoint exists yet
# §FT10 — ONE measured term replaces the two invented ones. §FT3 carried `state` (∝ the projected
# speed gain, ±50%) and `runway` (0.003 log-time per remaining week): a guess at how wrong the
# projection might be, plus a guess at completion risk, both invented and — as it turned out —
# double-counting each other, since the measured dispersion of that projection IS the total error of
# that same projection. Sweeping every contiguous window of my corpus (log §38) and removing the
# EWMA's own reading noise (σ≈0.894 pts, a mid-week-vs-neighbours estimator; it stays out because
# σ_race already carries "the model's read of the runner on race day is imperfect" — putting it here
# too would double-count) gives the speed axis's genuine forecast dispersion:
#
#     h wk:     2     3     4     6     8    12    16    19    24    30
#     σ pts: 1.34  1.48  1.55  1.83  1.81  2.10  2.17  2.31  2.63  3.03      σ ≈ A·h^P
#     fit  : 1.33  1.48  1.59  1.76  1.89  2.09  2.25  2.35  2.49  2.63      A=1.12, P=0.25
#
# Sub-random-walk — dispersion grows like the FOURTH ROOT of horizon, not linearly: fitness is
# mean-reverting, so week 20 adds far less uncertainty than week 2 did. The retired term was 2.7×
# too narrow at 4 weeks and 1.7× too wide at 30, and accidentally about right at the 19-week horizon
# the athlete happens to race at — which is why it never looked wrong. §38's first cut read P≈0.42 from a
# crude two-point log-log slope over OVERLAPPING windows; fitting properly (weighted by effective
# independent windows n/h) gives P=0.25 at rms 0.025 in log.
# ⚠ h=1 is EXCLUDED from the fit and from the per-runner measurement. De-noising removes 76% of its
# variance (raw 1.45² − 2·0.894² = 0.50), so it is hostage to the reading-noise estimate rather than
# informative about the horizon; including it drags P to 0.46 and wrecks the fit (rms 0.140 vs
# 0.025). P is structural and shared; A is measured per runner and shrunk toward the population
# value (the `c`/`resp` posture: a corpus earns its own coefficient, a cold start inherits the prior
# exactly, and the prior is itself the athlete's fit — so the athlete's own shrinkage reads as neutral).
FT10_DISP_P = 0.25          # horizon exponent — structural, shared by every runner
FT10_DISP_A0 = 1.12         # population coefficient (eVO₂ pts of dispersion at h=1 week)
FT10_DISP_K = 40            # shrinkage strength: the prior counts as K effective windows
# Horizons sampled per runner. h=1 excluded (above); h>19 dropped too — with P fixed, the per-runner
# fit is only for A, whose weight is n/h, so h=24/30 contribute effective counts of 4.2 and 2.5
# against 109 at h=2 while costing the most inner steps. They anchored the EXPONENT, which is now
# structural, so measuring them every regen buys nothing.
FT10_DISP_H = (2, 3, 4, 6, 8, 12, 16, 19)
FT10_DISP_MIN_W = 30        # a horizon needs this many windows before it may inform the estimate


def _ft_band(pred_s, weeks_away, sigma_race=None, n_races=0, sens_per_pt=0.0, disp_a=FT10_DISP_A0):
    """§FT3 — the 80% predictive band around a P50 finish time (pure, det-testable). Returns the
    payload dict; multiplicative in time (symmetric in log). Components rounded in for honesty —
    the UI can show WHY the band is wide (cold corpus vs long horizon).

    §FT10 — `horizon` is the speed axis's MEASURED forecast dispersion at `weeks_away`, converted to
    log-time by the model's own local sensitivity: it replaces §FT3's `state` and `runway` pair,
    which guessed at the projection's error and at completion risk separately while in fact
    double-counting one another. Zero at zero weeks is correct here and not an optimism: a race run
    today has no unbuilt training left to go wrong, and how well the model reads a runner ON the day
    is exactly what σ_race measures."""
    sr = max(sigma_race if (sigma_race is not None and n_races > 0) else FT3_SIGMA_RACE_COLD,
             FT3_SIGMA_RACE_FLOOR)
    sc = sr / math.sqrt(n_races + FT_SHRINK_K)
    sh = disp_a * (max(0, weeks_away or 0) ** FT10_DISP_P) * sens_per_pt
    sig = math.sqrt(sr * sr + sc * sc + sh * sh)
    lo, hi = round(pred_s * math.exp(-FT3_Z * sig)), round(pred_s * math.exp(FT3_Z * sig))
    return {"lo_seconds": lo, "hi_seconds": hi, "lo_hms": _fmt_hms(lo), "hi_hms": _fmt_hms(hi),
            "level": 80, "sigma_log": round(sig, 4),
            "components": {"race": round(sr, 4), "calibration": round(sc, 4),
                           "horizon": round(sh, 4), "disp_a": round(disp_a, 3)}}


def _ft_base_time(vo2max, typ):
    """§FT1 speed axis — the prepared-athlete finish time (seconds) at `vo2max`, per distance.
    Marathon runs the pace_zones marathon fraction CONTINUOUSLY (§33f-11); the other RACE_KM
    distances solve the Daniels/Gilbert %VO₂max-vs-duration curve at vVO₂max (fixed point on
    t = d / (vv·p(t)) — converges in a handful of iterations). None if inputs are missing.

    §33f-11 — this used to read `pace_zones(vo2max)["marathon"]`, which is rounded to a WHOLE
    sec/km for display. Over 42.195 km that quantized every marathon prediction into 42.2-second
    treads: fitness could climb ~0.15 eVO₂ with the predicted finish frozen, then jump 42 s at
    once. The ledger chart drew that staircase while its own caption promised every step meant a
    model upgrade or real movement, and the band's state term — a finite difference across the
    treads — wobbled ±15%. The fraction is shared (MARATHON_PACE_FRAC) so the displayed zone and
    the modelled pace remain the same pace; only the rounding is dropped, and only here. The zone
    grid is untouched, so §PRO7 and every plan-side consumer stay byte-identical."""
    km = RACE_KM.get(typ)
    if not km or not vo2max:
        return None
    vv = _v_at_vo2max(vo2max)                               # m/min
    if typ == "marathon":
        return km * 1000.0 / (vv * MARATHON_PACE_FRAC) * 60.0 if vv else None
    t = km * 1000.0 / vv                                    # minutes at 100% vVO₂max (seed)
    for _ in range(30):
        p = 0.8 + 0.1894393 * math.exp(-0.012778 * t) + 0.2989558 * math.exp(-0.1932605 * t)
        t_new = km * 1000.0 / (vv * p)
        if abs(t_new - t) < 1e-6:
            break
        t = t_new
    return t * 60.0


FT_TILT_REF_VDOT = 45      # §33e — reference VDOT for the distance tilt (see _ft_scale_tilt)


def _ft_daniels_time(vo2max, typ):
    """§33e reference construction — the CANONICAL Daniels/Gilbert race time: discount the VO₂
    (VDOT · p(t)) and then invert the oxygen-demand curve for velocity. This is NOT our axis; it
    exists only as a yardstick for `_ft_scale_tilt`. None on nonsense inputs."""
    km = RACE_KM.get(typ)
    if not km or not vo2max:
        return None
    t = km * 1000.0 / _v_at_vo2max(vo2max)                  # minutes, seeded at 100% vVO₂max
    for _ in range(200):
        p = 0.8 + 0.1894393 * math.exp(-0.012778 * t) + 0.2989558 * math.exp(-0.1932605 * t)
        t_new = km * 1000.0 / _v_at_vo2max(vo2max * p)      # ← the discount lands on the VO₂, not the velocity
        if abs(t_new - t) < 1e-9:
            break
        t = t_new
    return t * 60.0


@functools.lru_cache(maxsize=None)
def _ft_scale_tilt(typ):
    """§33e — how far OUR speed axis sits from the canonical Daniels construction at `typ`, as a
    time ratio (>1 = our axis predicts slower). We apply the %-vs-duration curve to VELOCITY, which
    keeps the whole shipped pace_zones grid (velocity fractions) and the axis self-consistent under
    inversion; Daniels discounts the VO₂. The two are NOT a constant apart — the gap grows with race
    duration (≈ +1% at 5k, +2% at 10k, +3.4% at half, +4.4% at the marathon), which is exactly why
    it does NOT simply "wash into c" as §33e first assumed: a per-runner correction learned on
    MARATHONS carries ~4.4% of marathon-specific tilt, and applying it unmodified to a 10k
    prediction imports ~2% of error that has nothing to do with the runner.

    Evaluated at a FIXED reference VDOT so this is a pure function of DISTANCE. The tilt also drifts
    mildly with fitness (marathon: 4.2% at VDOT 40 → 4.9% at 52), but folding that in would move a
    same-distance correction too, and the whole point here is that same-distance transfer must be
    EXACTLY neutral. Second-order, deliberately left out."""
    ours, ref = _ft_base_time(FT_TILT_REF_VDOT, typ), _ft_daniels_time(FT_TILT_REF_VDOT, typ)
    return (ours / ref) if (ours and ref) else 1.0


def _ft_transfer_correction(c, tilt_corpus, typ):
    """§33e — carry a correction learned on one set of race distances onto another. `c` measures the
    runner's demonstrated offset from the model, but it also absorbed the DISTANCE TILT of whatever
    the corpus was made of; re-scaling by tilt(target)/tilt(corpus) strips that part out and re-adds
    the target distance's own. Exactly 1.0 (byte-identical) when the corpus and the target are the
    same distance, or when there is no corpus at all — so the established all-marathon path and the
    cold-start prior are both untouched, and only genuine cross-distance transfer moves."""
    if not c or not tilt_corpus or typ not in RACE_KM:
        return c
    return c * _ft_scale_tilt(typ) / tilt_corpus


def _ft_endurance(ctl, floor, long_km=None, race_km=None):
    """§FT1 durability axis — endurance factor over (race-day CTL, long-run readiness). Below the
    floor: exactly the §PRO7 fade (capped), so 'too soon'/'earn it' states read identically. Above:
    a saturating gain, C¹ at the floor, strictly decreasing forever (the det invariant). The ladder
    term Λ is a second strict axis — a CTL-50 runner with 30 km longs and one with 12 km longs are
    different marathons — and is exactly 1.0 when the ladder is unknown (det/cold-start neutral)."""
    c = ctl or 0.0
    if c < floor:
        d = min(1.0 + FADE_PER_CTL * (floor - c), FADE_CAP)
    else:
        d = 1.0 - FT_DUR_GAIN * (1.0 - math.exp(-(c - floor) / FT_DUR_TAU))
    lam = 1.0
    if long_km and race_km:
        s = lambda r: 1.0 - math.exp(-r / FT_LADDER_RHO)
        lam = 1.0 + FT_LADDER_L * (s(FT_LADDER_REF) - s(long_km / race_km))
    return d * lam


def _project_finish_time(vo2max, ctl, typ, floor, long_km=None, correction=1.0):
    """Estimated finish time (seconds) for `typ` at projected race-day state (effective VO₂max, CTL,
    longest trailing long). §FT1: speed axis × durability axis × the per-runner shrinkage correction
    (1.0 for a new runner — the population prior). All RACE_KM distances. None on missing inputs."""
    km = RACE_KM.get(typ)
    base = _ft_base_time(vo2max, typ)
    if not km or not base:
        return None
    return round(base * _ft_endurance(ctl, floor, long_km, km) * correction)


def feasibility(objective, ctl0, vo2max, weeks_away, projected_ctl=None,
                race_long_km=None, correction=1.0, projected_vo2max=None, vo2_curve=None,
                band_inputs=None):
    """§6a.5 — a sober read on whether the objective is reachable on this runway. CTL can
    grow ~3–4%/wk sustained; from the athlete's detrained CTL that lands far short of the athlete's PB shape, so
    we separate 'finish healthy' (realistic) from 'PB/target time' (not on this runway).
    §6f Step E / §PRO7b — when `projected_ctl` is given (the engine's real projected race fitness —
    the PEAK CTL carried into the taper, realized on race day through its freshness — chained
    through the actual generated blocks under the ACWR ceiling) it is preferred over the generic
    ~3.4%/wk estimate, so the verdict 're-reads each block' instead of a hand-wave."""
    est = round(ctl0 * (1.034 ** max(0, weeks_away or 0)), 0)    # generic ~3.4%/wk fallback
    proj = round(projected_ctl) if projected_ctl is not None else est
    src = ("the engine's projection through the planned blocks (ACWR-capped)"
           if projected_ctl is not None else "~3–4%/wk sustained")
    # §PER1 F2 — a lower bound, so the verdict can warn "too soon" instead of always promising "finish".
    # The honest "too soon" signal is the CONJUNCTION of a short runway AND a projected race-day fitness
    # too low to carry the distance — NOT either alone:
    #   • runway alone mis-fires: weeks_away shrinks as the race nears, so it would flag every race in
    #     its final weeks — exactly when a well-built athlete is most ready (false positive, common case).
    #   • CTL alone mis-fires: a long-runway marathon off a low detrained CTL is the "finish healthy off
    #     a layoff" case this function is meant to bless.
    # Together they catch only the genuine pathology (the §PER1-F1 fresh-near-race overrun): not enough
    # time AND not enough projected base. Distance-aware thresholds.
    MIN_RUNWAY = {"marathon": 14, "half": 9, "10k": 5, "5k": 4}
    typ = (objective.get("type") or "").lower()
    floor = FT_MIN_CTL.get(typ, 0)
    short_runway = weeks_away is not None and weeks_away < MIN_RUNWAY.get(typ, 6)
    low_fitness = proj < floor
    # §PRO7/§FT1 — finish-time headline + runway-sensitivity curve (more weeks ⇒ higher CTL ⇒ faster,
    # now through the WHOLE range — Model A is strictly monotone in load, so the curve genuinely moves
    # above the floor too). Extrapolate CTL at +4/+8 weeks with the same generic ~3.4%/wk the verdict
    # uses; the ladder + per-runner correction ride every point so the curve stays internally consistent.
    # §FT2 — Model B's projected race-day speed axis, when the caller provides it (the live regen
    # does; det/neutral callers omit it and get today's value — behavior unchanged). `vo2_curve`
    # extends the speed axis to the +4/+8-week points the same way projected CTL extends the load.
    v_race = projected_vo2max or vo2max
    fin_now = _project_finish_time(v_race, proj, typ, floor, race_long_km, correction)
    finish_time = None
    if fin_now:
        curve = [{"plus_weeks": n, "ctl": round(proj * (1.034 ** n)),
                  "evo2": (round((vo2_curve or {}).get(n, v_race), 1) if projected_vo2max else None),
                  "hms": _fmt_hms(_project_finish_time((vo2_curve or {}).get(n, v_race),
                                                       round(proj * (1.034 ** n)), typ, floor,
                                                       race_long_km, correction))}
                 for n in (0, 4, 8)]
        # §FT3 — the band IS the prediction; the P50 stays as the trend/detail signal. Speed-
        # projection risk needs the model's local time-sensitivity to a point of eVO₂ (numeric,
        # at the projected state) and the projected gain vs the measured v₀ (band_inputs).
        bi = band_inputs or {}
        # §FT6 — what the BUILD buys: the same model read at TODAY's measured state (current speed
        # axis, current fitness, the ladder actually behind the runner) set against the race-day
        # projection. This is the question a runner actually has — "what is this block FOR?" — and
        # the +4/+8-week runway curve never answered it: that curve prices a LATER RACE DATE, a
        # counterfactual nobody asked about, which reads as a timeline and (while the curve was
        # frozen) as "training changes nothing". None when today's state isn't knowable.
        # §FT9 — "off today's shape" is a claim about TODAY, and it needs a measurement recent
        # enough to be about today. v₀ is the last EWMA point at ANY age, so a runner back from a
        # layoff would otherwise be shown their pre-layoff speed as their current one. Past
        # FT_ANCHOR_TRAIL_DAYS — the same window past which the ladder axis already goes neutral —
        # the read is WITHHELD rather than decayed: my corpus cannot calibrate a detraining rate
        # (4 gaps ≥14 days, max 21, scatter −9.5…+0.1 pts/30d) and a guessed one would be worse
        # than silence. The race-day projection still stands; it is a projection and says so.
        v_age = bi.get("v0_age_days")
        anchor_stale = v_age is not None and v_age > FT_ANCHOR_TRAIL_DAYS
        v_now = bi.get("v0") or (None if projected_vo2max else vo2max)
        t_today = None if anchor_stale else _project_finish_time(
            v_now, round(ctl0), typ, floor, bi.get("long_km_now"), correction)
        today_read = ({"seconds": t_today, "hms": _fmt_hms(t_today),
                       "at_ctl": round(ctl0), "at_evo2": round(v_now, 1),
                       "long_km": (round(bi["long_km_now"], 1) if bi.get("long_km_now") else None),
                       "gain_seconds": t_today - fin_now} if t_today else None)
        t_up = _project_finish_time(v_race + 1, proj, typ, floor, race_long_km, correction)
        sens = math.log(fin_now / t_up) if t_up else 0.0
        band = _ft_band(fin_now, weeks_away, bi.get("sigma_race"), bi.get("n_races") or 0,
                        sens, bi.get("disp_a", FT10_DISP_A0))
        finish_time = {"distance": typ, "seconds": fin_now, "hms": _fmt_hms(fin_now),
                       "at_ctl": proj, "curve": curve, "band": band, "today": today_read,
                       "at_evo2": (round(v_race, 1) if projected_vo2max else None),
                       "long_km": (round(race_long_km, 1) if race_long_km else None),
                       "correction": round(correction, 3),
                       "anchor_stale": ({"age_days": v_age, "as_of": bi.get("v0_as_of")}
                                        if anchor_stale else None),
                       "note": ("a range, not a promise: it assumes the laid build completes, and race "
                                "day rides fuelling, pacing, weather and the day's legs. The median is "
                                "the trend signal — more runway → higher fitness → faster — and the band "
                                "narrows as runs land and raced results calibrate it.")}
    if short_runway and low_fitness:
        label = objective.get("label", "the race")
        msg = (f"That's only **{weeks_away} week{'s' if weeks_away != 1 else ''}** to {label}"
               f"{f' (a {typ})' if typ else ''}, with projected race-day fitness ≈ CTL {proj:.0f} "
               f"(from {ctl0:.0f} now) — too little time AND base to build to a healthy finish. Consider "
               f"a later date or a shorter distance; the engine still builds you safely toward it and "
               f"re-reads this each block as fitness returns.")
        if finish_time:
            b = finish_time["band"]
            msg += (f" At this fitness the range is **{b['lo_hms']}–{b['hi_hms']}** — and it "
                    f"gets faster the more runway you give it (see the curve).")
        return {"verdict": "too soon", "projected_ctl": proj, "estimate_ctl": est,
                "finish_time": finish_time, "note": msg}
    if low_fitness:
        # §PER1 F3 — runway is long enough, but the engine's OWN projection lands BELOW the floor a
        # healthy finish needs. Don't promise a flat "finish" on a number the conservative plan doesn't
        # deliver (the floor-projection deliberately ignores the opt-in earned levers / CTL floor, which
        # the real plan WILL trigger as measured fitness returns). Honest middle verdict — reachable, but
        # only if the athlete builds into it — not a red "too soon". Closes the "CTL 16 · finish" incongruity.
        label = objective.get("label", "the race")
        msg = (f"Projected race-day fitness ≈ CTL {proj:.0f} (from {ctl0:.0f} now, via {src}) — below the "
               f"~CTL {floor:.0f} a healthy {typ or 'race'} finish needs. The "
               f"**{weeks_away}-week** runway makes {label} reachable, but only if you **build into it**: "
               f"the engine lifts volume as your measured fitness proves itself (the CTL floor and the "
               f"earned levers) and re-reads this each block — the conservative floor-projection alone "
               f"doesn't get you there yet.")
        if finish_time:
            b = finish_time["band"]
            msg += (f" Projected finish **{b['lo_hms']}–{b['hi_hms']}** (median {finish_time['hms']}) "
                    f"at this fitness, faster as the build banks (the curve shows +4 / +8 weeks).")
        return {"verdict": "earn it", "projected_ctl": proj, "estimate_ctl": est,
                "finish_time": finish_time, "note": msg}
    verdict = "finish"  # projection clears the distance floor — a healthy finish is the honest call
    # §FT3 copy review — this prose is a PUBLIC surface and must generalize: no baked-in runner
    # history (the old text hardcoded "6-month layoff" + "the athlete's sub-4 PB"), and it predicts what
    # the max-safe-load trajectory is worth — it never prescribes ambition.
    msg = (f"Projected fitness by race day ≈ CTL {proj:.0f} (from {ctl0:.0f} now, via "
           f"{src}) — at/above the ~CTL {floor:.0f} a healthy {typ or 'race'} finish needs. "
           f"That supports **finishing {objective.get('label','the race')} healthy**; the engine "
           f"re-reads this each block as measured fitness moves.")
    if finish_time:
        b = finish_time["band"]
        msg += (f" Projected finish **{b['lo_hms']}–{b['hi_hms']}** (median {finish_time['hms']}) — "
                f"the range narrows as runs land.")
    return {"verdict": verdict, "projected_ctl": proj, "estimate_ctl": est,
            "finish_time": finish_time, "note": msg}


# ── §FT1 — per-runner calibration: the race corpus pulls the population curve personal ──────────
# A raced datapoint is (state the runner was in, time they actually ran). The correction is the
# shrunk mean log-ratio actual/predicted over the corpus: a new runner starts at the population
# prior (c=1, wide band — §FT3), every raced datapoint pulls the curve toward their demonstrated
# reality. This is the generality mechanism (log §33 thread ii), not a bolt-on.

def _ft_state_at(db, race_iso):
    """The runner's reconstructed state on race MORNING (race day excluded from every channel):
    (effective VO₂max, CTL, longest trailing group-summed long). eVO₂ mirrors vo2max_trend's EWMA
    (α=0.25 over `use_vo2max` runs); CTL is the trimp-EWMA reconstruction; the ladder is the
    longest §SJ-group-summed run in the trailing FT_LADDER_TRAIL_DAYS."""
    sm = None
    for iso, v in _ft_vo2_series(db):          # §FT2 — the one model-scale eVO₂ series
        if iso >= race_iso:
            break
        sm = v
    day_before = (_date(race_iso) - timedelta(days=1)).isoformat()
    hist = reconstruct_history(db, end=day_before)
    ctl = hist[-1]["ctl"] if hist else None
    drop = dropped_ids(db)
    since = (_date(race_iso) - timedelta(days=FT_LADDER_TRAIL_DAYS)).isoformat()
    rows = [r for r in db.execute(
        "SELECT id, date, date_time, distance, duration, elapsed_time FROM activities WHERE " +
        RUN_FAMILY_SQL + " AND date >= ? AND date < ? AND distance > 0 AND duration > 0",
        (since, race_iso)).fetchall() if r["id"] not in drop]
    long_km = max((sum(p["distance"] for p in g) for g in _session_groups(rows)), default=None)
    return sm, ctl, long_km


def _race_result(raw):
    """The Runalyze `race_result` block of an activity's raw row (a JSON string or a dict), or None
    when the run is not tagged as a race or the raw is unreadable."""
    try:
        rr = (json.loads(raw) if isinstance(raw, str) else raw or {}).get("race_result")
    except (ValueError, TypeError, AttributeError):
        return None
    return rr if isinstance(rr, dict) else None


def _race_seconds(act):
    """§33f-4 — ONE race clock for every consumer: the corpus that CALIBRATES the model
    (`_ft_race_corpus`) and the ledger that SCORES it (`_ft_prediction_score`, the §6s reckoning)
    must measure the same thing, or the gap between two clocks reads back as prediction error and
    biases the shrinkage. Accepts a sqlite3.Row or the §SJ split-group dict from `_race_day_activity`.

    The run's Runalyze race result is the truth: its official time when the row carries one
    (`_official_time`), which is where the runner corrects a race (a chip time, a recording that ran
    on past the finish). Otherwise gun-to-mat (`_gun_seconds`). Runalyze fills a new race result's
    official time with the run's moving time, which drops the seconds stood at an aid station; a
    race result left at that default is still read as stated, and the runner fixes it there."""
    if act is None:
        return None
    return _official_time(act) or _gun_seconds(act)


def _gun_seconds(act):
    """The watch's gun-to-mat clock: the elapsed time when the row carries one, the moving
    duration otherwise (the §SJ group dict may be assembled without an elapsed sum)."""
    try:
        e = act["elapsed_time"]
    except (KeyError, IndexError):
        e = None
    return e or act["duration"]


def _official_time(act, course_km=None):
    """The official time in an activity row's Runalyze race result, in seconds, else None (no race
    result, or a row selected without `raw`, or the §SJ group dict). With `course_km`, only when the
    race result's official distance is within ±FT_RACE_NEAR_TOL of it: on a race saved in parts, a
    race result created on one part carries that part's own distance and moving time, not the race."""
    try:
        rr = _race_result(act["raw"])
    except (KeyError, IndexError, TypeError):
        return None
    if not rr:
        return None
    try:
        t = float(rr.get("official_time") or 0)
        if course_km:
            d = float(rr.get("official_distance") or 0)
            if not 0 < d <= 200 or abs(d - course_km) / course_km > FT_RACE_NEAR_TOL:
                return None
    except (TypeError, ValueError):
        return None
    return t if t > 0 else None


_RACE_NOT_FINISHED = {"dnf", "dns", "did_not_finish", "did_not_start", "not_finished",
                      "cancelled", "canceled", "aborted"}


def _tagged_race(raw, distance_km):
    """A run tagged as a race in Runalyze (`race_result` in its raw row) → (race type, course km,
    measured), else None.

    A tag is the runner's own word that the run was a race, so, unlike the distance guess, it can
    admit a 5k, 10k or half. The type comes from `official_distance` (kilometres, as Runalyze and its
    export's Raceresult.json both store it), else the recorded distance, and must sit within
    ±FT_RACE_NEAR_TOL of a RACE_KM distance: a 13 km race has no model and is skipped. An
    `official_distance` above 200 is not a distance in kilometres (rows have been seen carrying
    metres, and rows carrying the official TIME in that field), so the recorded distance types the
    run instead. A result whose status says it was not finished is skipped. `measured` is the race
    result's own `officially_measured` flag: the runner's word that the official distance is the
    measured course, not the watch's reading (Runalyze fills a new race result's official distance
    with the recorded one). The course km and `measured` let the caller scale the time to the
    standard distance (`_ft_race_to_standard`); the time itself is `_race_seconds`, the one race
    clock. Idea credited to Andrel666's fork (PR #1)."""
    rr = _race_result(raw)
    if rr is None:
        return None
    if str(rr.get("status") or "").strip().lower().replace(" ", "_") in _RACE_NOT_FINISHED:
        return None
    try:
        recorded = float(distance_km or 0)
        km = float(rr.get("official_distance") or 0)
    except (TypeError, ValueError):
        return None
    measured = 0 < km <= 200 and bool(rr.get("officially_measured"))
    if not 0 < km <= 200:
        km = recorded
    if km <= 0:
        return None
    typ = min(RACE_KM, key=lambda t: abs(km - RACE_KM[t]) / RACE_KM[t])
    if abs(km - RACE_KM[typ]) / RACE_KM[typ] > FT_RACE_NEAR_TOL:
        return None
    return typ, km, measured


def _ft_race_to_standard(seconds, km, typ, measured=False):
    """A race time on a course `km` long, as the time at `typ`'s standard distance, by Riegel's
    T2 = T1 · (D2 / D1)^FT_RIEGEL_K. A `measured` course (officially measured, per the race
    result) is scaled at any gap: 1:45:00 on a 20.5 km course is about 1:48:15 at the half. A GPS reading is not a course
    length: within ±FT_RACE_TAG_TOL the course IS the standard distance (a watch reads a measured
    course long or short) and the time stands; beyond it, up to FT_RACE_NEAR_TOL, the course really
    differs and the time is scaled. Example: 25:00 on a GPS 5.4 km → about 23:03 at 5 km."""
    std = RACE_KM[typ]
    if not km or (not measured and abs(km - std) / std <= FT_RACE_TAG_TOL):
        return seconds
    return seconds * (std / km) ** FT_RIEGEL_K


def _ft_race_corpus(db):
    """The runner's raced datapoints: historical marathons auto-detected by distance (within
    ±FT_MARA_TOL of 42.195 — a marathon is never a casual training distance; shorter races are NOT
    auto-detected, a 21.1 km row is usually just a long run) + runs the runner TAGGED as a race in
    Runalyze at any standard distance (`_tagged_race`; a tag beats the distance guess on the same
    date; a course 5–10 % off is scaled to the distance) + resolved race objectives with a
    finished result (§RL outcome), deduped by date. Sorted oldest-first."""
    lo, hi = RACE_KM["marathon"] * (1 - FT_MARA_TOL), RACE_KM["marathon"] * (1 + FT_MARA_TOL)
    drop = dropped_ids(db)
    races = {}
    for r in db.execute("SELECT id, date, distance, duration, elapsed_time FROM activities WHERE " +
                        RUN_FAMILY_SQL + " AND distance BETWEEN ? AND ?", (lo, hi)).fetchall():
        secs = _race_seconds(r)                     # gun-to-mat, the one race-time definition
        if r["id"] in drop or not secs or not (150 <= secs / 60 <= 480):   # jog/walk sanity gates
            continue
        races[r["date"]] = {"date": r["date"], "type": "marathon", "seconds": secs}
    for r in db.execute("SELECT id, date, distance, duration, elapsed_time, raw FROM activities WHERE " +
                        RUN_FAMILY_SQL + " AND json_extract(raw,'$.race_result') IS NOT NULL").fetchall():
        tag = _tagged_race(r["raw"], r["distance"])
        if r["id"] in drop or not tag or not r["date"]:
            continue
        typ, km, measured = tag
        # a race saved in parts (§SJ) carries its tag on one part. When that part's recording
        # misses the course and the race result still holds the part's own moving time (Runalyze's
        # default), the clock is a fraction of the race: out. A corrected official time stands.
        ot = _official_time(r)
        if (abs((r["distance"] or 0) - km) / km > FT_RACE_NEAR_TOL
                and (ot is None or abs(ot - (r["duration"] or 0)) < 1)):
            continue
        secs = _race_seconds(r)                       # the race result's time, else gun-to-mat
        if not secs:
            continue
        secs = _ft_race_to_standard(secs, km, typ, measured)
        if not (FT_RACE_PACE_MIN[0] <= secs / 60 / RACE_KM[typ] <= FT_RACE_PACE_MIN[1]):
            continue
        races[r["date"]] = {"date": r["date"], "type": typ, "seconds": secs}
    try:
        settled = db.execute("SELECT date, type, outcome FROM objectives WHERE status='done'").fetchall()
    except sqlite3.OperationalError:          # a minimal fixture carries no objectives table
        settled = []
    for o in settled:
        try:
            oc = json.loads(o["outcome"] or "{}")
        except (ValueError, TypeError):
            continue
        typ = (o["type"] or "").lower()
        if oc.get("status") == "finished" and oc.get("actual_seconds") and typ in RACE_KM:
            races.setdefault(o["date"], {"date": o["date"], "type": typ,
                                         "seconds": oc["actual_seconds"]})
    return sorted(races.values(), key=lambda r: r["date"])


def _ft_shrunk_correction(log_ratios, k=FT_SHRINK_K):
    """Shrinkage estimator (pure, det-testable): exp(Σ ln(actual/pred) / (n + k)) — the population
    prior counts as `k` pseudo-races at ratio 1.0, so one noisy race nudges, a consistent corpus
    converges on the runner's demonstrated offset."""
    if not log_ratios:
        return 1.0
    return math.exp(sum(log_ratios) / (len(log_ratios) + k))


def _ft_correction(db):
    """§FT1/§FT3 — the runner's personal speed-vs-VDOT correction, shrunk toward the population
    prior, PLUS the band's race-noise inputs: returns (c, sigma_race, n_races, tilt_corpus).
    Predictions at each race use the PRIOR model (c=1) at the reconstructed race-morning state, so
    the estimator is well-defined (never fit against itself). sigma_race = the log-residual spread
    about the corpus's own mean (None below 2 races — the cold prior takes over). My corpus
    2026-07-26: 4 marathons → c≈1.255, sigma_race≈0.066.

    §33e — `tilt_corpus` is the geometric-mean distance tilt of the races that produced `c`, handed
    to `_ft_transfer_correction` so a marathon-learned correction can be carried onto a 10k without
    importing marathon-specific scale error. The spread is measured on DE-TILTED residuals for the
    same reason: pooling a 10k and a marathon raw would book the ~2.4% gap between their tilts as
    race-day noise the runner never produced. Both are exactly neutral on a single-distance corpus
    (a constant shift moves no spread), so the athlete's all-marathon numbers are byte-identical."""
    lrs, tilts = [], []
    for race in _ft_race_corpus(db):
        vo2, ctl, long_km = _ft_state_at(db, race["date"])
        pred = _project_finish_time(vo2, ctl, race["type"], FT_MIN_CTL.get(race["type"], 0), long_km)
        if pred:
            lrs.append(math.log(race["seconds"] / pred))
            tilts.append(math.log(_ft_scale_tilt(race["type"])))
    n = len(lrs)
    sigma_race = None
    if n >= 2:
        free = [r - t for r, t in zip(lrs, tilts)]      # residuals on one common scale
        m = sum(free) / n
        sigma_race = math.sqrt(sum((r - m) ** 2 for r in free) / n)
    tilt_corpus = math.exp(sum(tilts) / n) if n else None
    return _ft_shrunk_correction(lrs), sigma_race, n, tilt_corpus


# ── §FT2 — Model B speed side: project eVO₂ along the build, truth-anchored every regen ─────────
# The model's speed axis is the PER-RUN-CORPUS scale: the α=0.25 EWMA over `use_vo2max` per-SESSION
# values — the exact scale the §FT1 race-corpus states are stated in, so calibration and prediction
# can never scale-drift. (Runalyze's `effective_vo2max` snapshot applies the user's correction
# factor and its own smoothing — a DIFFERENT vocabulary, kept for training zones; the two are never
# mixed inside Model A/B.) Response model, RE-calibrated 2026-07-28 on my 225 consecutive training
# week-pairs (2021→2026): dv/wk = R·resp·(T_wk/100)·max(0, 1 − v/ceiling) — intensity-weighted
# load drives the response (TRIMP is composition-sensitive by construction: the §T2 quality mix is
# what lifts a week's TRIMP at equal km), saturating toward the runner's demonstrated ceiling.
# Fit + replay are 1-week-ahead OLS through the origin; rmse 1.45/wk (weekly noise → the §FT3 band).
# §FT10 — an earlier note here claimed the model "undershoots sustained builds" (−2.5 over 4 weeks).
# WITHDRAWN: that measured windows selected BECAUSE they rose, which is conditioning on the outcome.
# Swept over every contiguous window the model is unbiased (mean +0.09 / +0.18 / +0.30 eVO₂ at 4 / 8
# / 12 weeks); rising windows read −2.15 and falling ones +3.35, which is exactly what an unbiased
# predictor must do. The real finding that sweep produced was about the BAND, not the point — see
# FT10_DISP_* and log §38.
# Truth-anchoring is structural: every regen re-bases v₀ on the MEASURED corpus EWMA and projects
# only the remaining weeks — a fast- or slow-responder can never drift from reality (§PRO9-style),
# and the shrunk response factor pulls the population rate toward the runner's own measured slope.
# §FT8 — R was refit when the series became per-SESSION (0.169 → 0.139, rmse 1.64 → 1.45/wk). It is
# a POPULATION PRIOR: leaving the old value would have let the athlete's personal shrinkage silently absorb
# the change (the athlete's slope fell 1.00 → 0.83, the same rate wearing a different hat) while every runner
# with an empty corpus — who gets resp = 1.0 exactly — inherited a rate fit to a series that no
# longer exists. Refit restores the athlete's slope to 1.000, which is the self-consistency check: the athlete IS the
# calibration population, so my own shrinkage must read as neutral.
FT2_R = 0.139            # eVO₂ pts/wk per 100 weekly TRIMP at zero saturation (my-corpus fit)
FT2_CEIL_HEADROOM = 1.15  # ceiling floor: never below v₀ × this, so today's high can't freeze the axis
FT2_SHRINK_K = 8         # response-factor prior strength (pseudo week-pairs at slope 1.0)
FT2_EWMA_A = 0.25        # per-SESSION smoothing of the per-run estimates (see §FT8 below)
# §FT8 — what may inform the speed axis at all. The per-run VO₂max estimate is a pace-vs-HR
# inference, and it needs a steady state to infer FROM. A short part of a split session is the one
# recording that never has one: in this corpus those parts are overwhelmingly STRIDE sets (§RD reads
# them back as such — "13× strides @4:59/km" inside a 1.3 km recording), i.e. bursts at 3:40–5:00/km
# threaded through jog floats, with HR lagging the bursts it is being divided by. The resulting
# estimate is not noisy so much as meaningless, and it scatters BOTH ways: 26.0 and 26.0 on two
# stride sets, 50.1 on a 1.3 km piece, 51.2 on a 1.9 km one. Measured against the EWMA of everything
# before it, my corpus splits hard at 4 km — robust spread (MAD) 4.2–6.2 below vs 1.25–1.44 at and
# above, a 3–4× collapse — and the duration axis agrees (break at ~20–25 min) but blunter, so
# distance is the gate. Its ceiling is the shortest distance the model must never lose:
# min(RACE_KM) = 5 km, so a 5 km race still anchors the axis it is direct evidence for.
# (§RD's own `kind` would be the finer gate — strides/interval fragments refused by name — but a
# cached structure needs streams and a token, so it is not always there; distance always is.)
FT_VO2_MIN_KM = 4.0      # a recording under this may not inform the speed axis (calibrated 2026-07-28)


def _ft_vo2_series(db):
    """The model-scale eVO₂ series: (date, EWMA over `use_vo2max` per-SESSION values), full history,
    oldest-first. The single source for v₀ (truth-anchor), the ceiling, the response factor and the
    §FT1 race-corpus states — one scale, no mixing. De-duped against `dropped_ids` like every other
    projector consumer (2258): a duplicated row would otherwise double-step the EWMA and drag v₀,
    the ceiling and the response fit off the owned truth.

    §FT8 — the unit is the SESSION, not the recording, for exactly that reason. The athlete deliberately
    splits a session into parts (§SJ), so a raw-row EWMA steps twice for one training day and lands
    on whichever fragment was saved last: on 2026-07-27 a 1.3 km STRIDE set recorded 87 s after a
    6 km easy run carried an estimate of 26.0 and, being last, WAS v₀ — dragging the anchor
    38.0 → 34.4 and the race-day median 4:45:41 → 4:59:00 on thirteen 20-second bursts. The read
    side already knew what that recording was (§RD: "13× strides"); the speed axis was the one
    consumer that never asked. Parts are grouped by the same §SJ rule
    the read side uses (one definition), each part must clear FT_VO2_MIN_KM to contribute, and the
    session's value is the distance-weighted mean of the parts that do — evidence in proportion to
    how much running it is. A session with no qualifying part steps the EWMA not at all: the honest
    reading of a day we cannot measure is silence, not a guess (and a runner whose whole history is
    short recordings gets an empty series ⇒ the §FT5 cold start, which is what that path is for)."""
    drop = dropped_ids(db)
    rows = [r for r in db.execute(
        "SELECT id, date, date_time, distance, duration, elapsed_time, raw FROM activities WHERE " +
        RUN_FAMILY_SQL + " ORDER BY date ASC").fetchall() if r["id"] not in drop]
    out, sm = [], None
    for grp in _session_groups(rows):
        num = den = 0.0
        for r in grp:
            km = r["distance"] or 0.0
            if km < FT_VO2_MIN_KM:
                continue
            try:
                d = json.loads(r["raw"])
            except (ValueError, TypeError):
                continue
            if d.get("use_vo2max") and d.get("vo2max"):
                num += float(d["vo2max"]) * km
                den += km
        if not den:
            continue
        v = num / den
        sm = v if sm is None else sm + FT2_EWMA_A * (v - sm)
        out.append((grp[0]["date"], sm))
    return out


def _ft_weekly_series(db):
    """Weekly (Mon-keyed) view of the model eVO₂ + TRIMP history: ({monday: end-of-week eVO₂},
    {monday: weekly TRIMP}). The end-of-week sampling is the calibration's own aggregation AND the
    glitch filter — a bad-data spike (e.g. a mislabeled ride inflating per-run VO₂max) dies inside
    its week under the EWMA, while a genuinely sustained peak survives to the week boundary."""
    drop = dropped_ids(db)
    wk_v, wk_t = {}, {}
    for iso, v in _ft_vo2_series(db):
        d = _date(iso)
        wk_v[(d - timedelta(days=d.weekday())).isoformat()] = v
    # §33f-8 — RUN-ONLY, to match what the projection is fed: the laid plan's weekly TRIMPs are
    # run sessions, so calibrating the response against whole-body load (my non-run share ≈ 5.6%)
    # would fit a rate the plan side can never deliver. §33f-2 — and de-duped, like every sibling.
    for r in db.execute("SELECT id, date, trimp FROM activities WHERE " + RUN_FAMILY_SQL +
                        " AND date != '' AND trimp IS NOT NULL").fetchall():
        if r["id"] in drop:
            continue
        d = _date(r["date"])
        mon = (d - timedelta(days=d.weekday())).isoformat()
        wk_t[mon] = wk_t.get(mon, 0.0) + (r["trimp"] or 0.0)
    return wk_v, wk_t


def _ft_weekly_response_pairs(wk_v, wk_t, ceiling):
    """Consecutive training week-pairs (pred_dv_at_resp1, actual_dv) for the response-factor fit:
    end-of-week model eVO₂ + the NEXT week's TRIMP, weeks separated by exactly 7 days (layoff
    jumps excluded — a gap week is not a response datapoint). MUST share the caller's ceiling —
    a mismatched ceiling silently rescales every prediction and fakes a slow/fast responder."""
    weeks = sorted(wk_v)
    pairs = []
    for a, b in zip(weeks, weeks[1:]):
        if (_date(b) - _date(a)).days != 7:
            continue
        pred = FT2_R * (wk_t.get(b, 0.0) / 100.0) * max(0.0, 1.0 - wk_v[a] / ceiling)
        pairs.append((pred, wk_v[b] - wk_v[a]))
    return pairs


def _ft_shrunk_slope(pairs, k=FT2_SHRINK_K):
    """Shrinkage slope (pure, det-testable): least-squares slope of actual on predicted weekly
    ΔeVO₂, with `k` pseudo-pairs of average leverage at slope 1.0 — no data ⇒ exactly 1.0, a
    consistent corpus converges on the runner's measured response rate. Clamped to [0.25, 2.5]
    (beyond that it's data trouble, not physiology)."""
    if not pairs:
        return 1.0
    spp = sum(p * p for p, _ in pairs)
    spa = sum(p * a for p, a in pairs)
    m = spp / len(pairs) if spp else 1.0
    return min(2.5, max(0.25, (spa + k * m) / (spp + k * m)))


def _ft_project_evo2(v0, weekly_trimps, ceiling, resp=1.0):
    """§FT2 — race-day model eVO₂ from today's measured value through the remaining laid weeks.
    Saturating and monotone-safe: the rate is never negative (at/over the ceiling the projection
    PLATEAUS — more load never predicts a slower runner), so det/ft-monotone extends cleanly."""
    v = v0
    for t in weekly_trimps:
        v += FT2_R * resp * ((t or 0.0) / 100.0) * max(0.0, 1.0 - v / ceiling)
    return v


def _ft_speed_state(db):
    """The model-scale speed state for this regen: (v₀ = current corpus-EWMA eVO₂, ceiling =
    demonstrated historical peak sampled at week boundaries — one number shared by the projection
    AND the response-pair fit, response factor = shrunk measured slope, and the DATE v₀ was last
    measured on). (None, ...) on an empty corpus — the caller falls back to the frozen effective
    value. §FT9 — the date is returned because the anchor's age is part of its meaning: v₀ is the
    last EWMA point whatever its age, so without it the caller cannot tell a value measured today
    from one measured before a layoff."""
    series = _ft_vo2_series(db)
    if not series:
        return None, None, 1.0, None
    v0 = series[-1][1]
    wk_v, wk_t = _ft_weekly_series(db)
    # §33f-1 — the ceiling is the demonstrated peak but NEVER v₀ itself: a runner sitting at their
    # own all-time EWMA high would get 1 − v/ceiling = 0, i.e. zero projected gain AND a zeroed band
    # state term — the §31 frozen-curve pathology, re-grown on the speed axis. The headroom floor
    # therefore applies at EVERY corpus size (it used to switch on below 10 runs, making the freeze
    # depend on run count — an undocumented cliff); a runner whose measured peak already clears
    # v₀ × headroom keeps that peak, so a real history still owns the ceiling.
    ceiling = max(max(wk_v.values()), v0 * FT2_CEIL_HEADROOM)
    return (v0, ceiling, _ft_shrunk_slope(_ft_weekly_response_pairs(wk_v, wk_t, ceiling)),
            series[-1][0])


def _ft_reading_noise(wk_v, weeks):
    """§FT10 — the eVO₂ series' own READING noise (pts), from local smoothness: a week compared with
    the mean of its two neighbours. If true fitness is locally linear that residual is pure noise,
    and var(residual) = 1.5σ². Kept OUT of the band (σ_race already carries race-day read error) but
    needed here, so a runner's measured dispersion isn't inflated by the ruler."""
    res = [wk_v[b] - 0.5 * (wk_v[a] + wk_v[c])
           for a, b, c in zip(weeks, weeks[1:], weeks[2:])
           if (_date(b) - _date(a)).days == 7 and (_date(c) - _date(b)).days == 7]
    if len(res) < 10:
        return None
    m = sum(res) / len(res)
    return math.sqrt(sum((x - m) ** 2 for x in res) / len(res) / 1.5)


def _ft_dispersion(db):
    """§FT10 — this runner's speed-axis forecast-dispersion coefficient A, shrunk toward the
    population FT10_DISP_A0. σ(h) = A·h^FT10_DISP_P eVO₂ points, so a residual standardised by
    h^P has sd A whatever the horizon — pooled across horizons, that is one estimate from all of
    them. Windows OVERLAP (every start, not every h-th): overlap makes the samples correlated, not
    the variance biased, so it is the efficient estimator — but each horizon is then weighted by its
    EFFECTIVE independent count n/h, or a thin corpus counting the same seasons h times over would
    outvote the prior. The reading noise comes out in quadrature at both endpoints (the projection
    starts from a noisy read and is judged against another). Empty/thin corpus ⇒ exactly the prior,
    which is what a cold start must inherit."""
    wk_v, wk_t = _ft_weekly_series(db)
    weeks = sorted(wk_v)
    if len(weeks) < FT10_DISP_MIN_W:
        return FT10_DISP_A0
    ceiling = max(wk_v.values())
    sig_read = _ft_reading_noise(wk_v, weeks)
    if sig_read is None:
        return FT10_DISP_A0
    num = den = 0.0
    for h in FT10_DISP_H:
        e2s = []
        for i in range(len(weeks) - h):
            seq = weeks[i + 1:i + 1 + h]
            if len(seq) < h or any((_date(b) - _date(a)).days != 7
                                   for a, b in zip([weeks[i]] + seq, seq)):
                continue
            v = wk_v[weeks[i]]
            for w in seq:
                v += FT2_R * (wk_t.get(w, 0.0) / 100.0) * max(0.0, 1.0 - v / ceiling)
            e2s.append((v - wk_v[seq[-1]]) ** 2)
        if len(e2s) < FT10_DISP_MIN_W:
            continue
        g2 = max(0.0, sum(e2s) / len(e2s) - 2 * sig_read * sig_read)   # de-noise the ruler out
        n_eff = len(e2s) / h                                  # overlap ⇒ correlated, not free
        num += n_eff * g2 / (h ** (2 * FT10_DISP_P))
        den += n_eff
    if den <= 0:
        return FT10_DISP_A0
    return math.sqrt((num + FT10_DISP_K * FT10_DISP_A0 ** 2) / (den + FT10_DISP_K))


def _ft_plan_weekly_trimps(plan, today, race_date_iso):
    """The remaining laid weekly TRIMPs between today and race day, oldest-first — the load
    trajectory Model B projects the speed response through. §33f-7 — summed from the SESSIONS still
    ahead (Monday-keyed), never from week totals: the current week's already-run days are ALREADY
    inside the measured v₀ (truth-anchor), so a whole-week total would count them twice and project
    a gain the runner has in fact already banked; and race day's own session is the race, not
    training toward it. Weeks with nothing left ahead simply drop out (a zero week adds zero gain)."""
    if not race_date_iso:
        return []
    rd = _date(race_date_iso)
    wk = {}
    for blk in plan.values():
        if not (isinstance(blk, dict) and isinstance(blk.get("weeks"), list)):
            continue
        for w in blk["weeks"]:
            for s in w.get("sessions") or []:
                try:
                    sd = _date(s.get("date"))
                except (ValueError, TypeError):
                    continue
                if today <= sd < rd:
                    mon = (sd - timedelta(days=sd.weekday())).isoformat()
                    wk[mon] = wk.get(mon, 0.0) + (s.get("trimp") or 0.0)
    return [t for _, t in sorted(wk.items())]


def _ft_plan_race_long(plan, race_date_iso):
    """§FT1 — the projected race-day ladder read off the LAID plan itself: the longest single
    prescribed session (km) dated within the trailing FT_LADDER_TRAIL_DAYS of race day (race day
    excluded — that session is the race). The biomechanical lever is the longest run whatever it's
    labelled (§PRO9's rule), so this is a plain max over session km. None when nothing qualifies."""
    if not race_date_iso:
        return None
    rd = _date(race_date_iso)
    lo = rd - timedelta(days=FT_LADDER_TRAIL_DAYS)
    best = 0.0
    for blk in plan.values():
        if not (isinstance(blk, dict) and isinstance(blk.get("weeks"), list)):
            continue
        for w in blk["weeks"]:
            for s in w.get("sessions") or []:
                try:
                    sd = _date(s.get("date"))
                except (ValueError, TypeError):
                    continue
                if lo <= sd < rd:
                    best = max(best, s.get("km") or 0.0)
    return best or None


# ── §FT5 — cold start: the "any runner" path (log §33). Age + one race-distance effort + an
# objective seed a usable state; the caution→assertive machinery IS the safe-learning path (no new
# safety code), the §FT3 band is wide by design, and every §PRO9-style truth-anchor re-reads the
# seeds away as real weeks land. ──────────────────────────────────────────────────────────────────
FT5_RACE_TOL = 0.10        # a seeding effort must sit within ±10% of a RACE_KM distance
FT5_PACE_SANE = (150, 620)  # sec/km sanity gates for a seeding effort (2:30–10:20 /km)
FT5_SEED_TRAIL_DAYS = 365  # §33f-3 — a seeding effort must be RECENT: today's shape, not a career PB


def _ft_vo2_from_race(seconds, typ):
    """§FT5 — VDOT inversion: the eVO₂ (model scale) whose predicted `typ` time equals `seconds`.
    Bisection over the strictly-monotone speed axis (_ft_base_time). None on nonsense inputs."""
    if not seconds or seconds <= 0 or typ not in RACE_KM:
        return None
    lo, hi = 20.0, 90.0
    if not (_ft_base_time(hi, typ) < seconds < _ft_base_time(lo, typ)):
        return None
    for _ in range(50):
        mid = (lo + hi) / 2
        if _ft_base_time(mid, typ) > seconds:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _athlete_age(db):
    """The runner's age from Settings (meta → SH_ATHLETE_AGE env → none). None unless a plausible
    whole number — the age is only ever a cold-start PRIOR, so absence is fine."""
    try:
        v = int(str(_resolve_setting(db, SETTINGS_BY_KEY["athlete_age"])[0]).strip())
        return v if 10 <= v <= 100 else None
    except (ValueError, TypeError, KeyError, sqlite3.OperationalError):
        return None      # incl. a fixture db with no meta table — no settings ⇒ no prior


def _ft_cold_start(db, today=None):
    """§FT5 — the cold-start intake: from a bare db (no shape snapshot yet), seed the engine state
    the spec names: eVO₂ = VDOT inversion of the runner's best race-distance effort (any RACE_KM
    distance ±10%, normalized to the exact distance; the FASTEST qualifying effort defines the
    seed), CTL₀/ATL₀ = the trimp-EWMA reconstruction of whatever little history exists (truth over
    prior — even two runs beat a magic constant; empty ⇒ 0, the §PER1 floors own the verdict),
    HRmax prior = Tanaka (208 − 0.7·age) when age is set. LTHR needs no seeding here — the existing
    derive gates already run over the pool as data lands. None when no qualifying effort exists.
    §33f-3 — the effort must fall inside the trailing FT5_SEED_TRAIL_DAYS window: a 3-year-old PB
    describes a runner who no longer exists, and seeding today's paces off it prescribes ~20–25%
    hot while the reconstructed CTL₀ (which IS recent) says detrained — the two seeds must
    describe the same person."""
    drop = dropped_ids(db)
    # Both reads here take the PLAN'S day, not the process's: the trailing window that decides which
    # race still describes this runner, and the CTL0/ATL0 reconstruction below. They used to read
    # datetime.now() while the caller held `today` in scope, so a cold-start plan computed for a given
    # date was seeded against whatever day the process happened to run on (det/clock-purity).
    td = today or datetime.now().date()
    since = (td - timedelta(days=FT5_SEED_TRAIL_DAYS)).isoformat()
    best = None
    for r in db.execute("SELECT id, date, distance, duration, elapsed_time FROM activities "
                        "WHERE " + RUN_FAMILY_SQL + " AND distance > 0 AND duration > 0 "
                        "AND date >= ?", (since,)).fetchall():
        if r["id"] in drop:
            continue
        secs = r["elapsed_time"] or r["duration"]
        if not (FT5_PACE_SANE[0] <= secs / r["distance"] <= FT5_PACE_SANE[1]):
            continue
        for typ, km in RACE_KM.items():
            if abs(r["distance"] - km) / km > FT5_RACE_TOL:
                continue
            vo2 = _ft_vo2_from_race(secs * (km / r["distance"]), typ)
            if vo2 and (best is None or vo2 > best["vo2_seed"]):
                best = {"activity_id": r["id"], "date": r["date"], "race_type": typ,
                        "distance_km": round(r["distance"], 2), "seconds": round(secs),
                        "vo2_seed": round(vo2, 1)}
    if not best:
        return None
    # §PRO5b — END OF YESTERDAY, the same boundary `plan_seed` uses. These two feed the SAME
    # `ctl0`/`atl0` argument (generate_plan takes one or the other), and §PRO20 defines that slot
    # as end-of-yesterday because `generate_block` rolls from today INCLUSIVE — so a seed that
    # already ran through today gets today applied twice. The snapshot path was fixed for that in
    # §PRO20 and this one was not, which left two seeds filling one parameter on two different day
    # boundaries. It also carried §PRO5b's phantom rest day: `reconstruct_history` pads to its
    # `end`, so a cold-start plan generated in the MORNING charged today a full day of decay before
    # it had happened, and read a lower CTL₀ than the same plan generated that evening.
    # Nothing is lost by stopping at yesterday: `today_trimp` is computed for BOTH seed paths and
    # floors today's projection under §PRO20b, so today's own run is applied exactly once — by the
    # roll — instead of once by the seed and again by the roll.
    hist = reconstruct_history(db, end=(td - timedelta(days=1)).isoformat())
    m = hist[-1] if hist else None
    best["ctl0"] = round(m["ctl"], 1) if m else 0.0
    best["atl0"] = round(m["atl"], 1) if m else 0.0
    age = _athlete_age(db)
    if age:
        best["age"] = age
        best["hrmax_prior"] = round(208 - 0.7 * age)   # Tanaka et al. 2001 — a prior, never a measurement
    return best


GOAL_MOVE_DAYS = 45   # §GM — a race that shifts less than this is the SAME race, moved


def _same_race(a, b):
    """§GM — do two objective dicts name the same race? THE founding-road matching rule, in one
    place, because every consumer that reads a goal's plan history back has to agree on it: the §6b
    anchor, the §FT4 prediction ledger and the §TR settlement all ask `plans` "which of these were
    built for THIS race", and where they disagree a plan can found a road it is never scored against.

    The rule used to be the calendar cell — same date, same type — and it broke the day a race MOVED.
    Correcting a goal marathon from the 7th to the 6th meant add-then-remove (no edit path existed yet);
    the next regeneration banked a plan under the new date, and every prediction the engine had ever
    made for that race stopped matching its own ledger. Nothing was deleted — 126 plans still held the
    line the runner had watched accumulate for months — but a one-day correction read as a new goal
    and emptied the chart. It is not a new goal. Identity is the RACE, not the day it lands on.

    `POST /api/objectives/<id>/date` is the other half of that fix and moves a race without standing
    up a new row at all. This rule still has to hold, because it is what joins a MOVE to the plans
    banked before it — and to the history of anyone who reached for add-then-remove before the edit
    path existed.

    So: same type, same label, and near enough in time that it cannot be the next edition of an
    annual (`GOAL_MOVE_DAYS`, well inside the ~180 d a spring/autumn pair of the same name would
    sit apart). With no label on both sides there is nothing left to hold identity but the date, so
    the old exact rule stands. Everything else is a different race and keeps its own road — swapping
    the objective still resets the baseline (§6b), which is the behaviour that was always wanted.

    ⚠ A field that is ABSENT is not a field that DISAGREES, and this rule tightened the predicate the
    §6b anchor asks — so an absence had to be handled or the fix would have cost what it was written
    to save. `plan["objective"]` gained its `type` on 2026-06-25; the 24 plans banked before that
    carry a label and a date and no type at all. The old date-only anchor matched them; comparing
    `"" != "marathon"` would not, and the founding road would have silently started six days late
    (measured on the live record: the anchor moved from 2026-06-19 to 2026-06-25). Same reasoning as
    the label branch below — a field only splits two races when BOTH sides state it."""
    if not (a and b):
        return False
    ta, tb = (a.get("type") or "").lower(), (b.get("type") or "").lower()
    if ta and tb and ta != tb:
        return False
    la, lb = (a.get("label") or "").strip().lower(), (b.get("label") or "").strip().lower()
    if not (la and lb):
        return bool(a.get("date")) and a.get("date") == b.get("date")
    if la != lb:
        return False
    if a.get("date") == b.get("date"):
        return bool(a.get("date"))
    try:
        return abs((_date(a["date"]) - _date(b["date"])).days) <= GOAL_MOVE_DAYS
    except (KeyError, TypeError, ValueError):
        return False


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


def _ft_prediction_score(db, race_date_iso, race_type, actual_s, race_label=None):
    """§FT4 — settle the LAST pre-race prediction for this race against the clock. Finds the most
    recent saved plan generated strictly before race day that carries a finish_time for this race,
    as its own objective or as an earlier leg of its chain (`_plan_goal_view`, on `_same_race`, so a
    race that MOVED still settles against the predictions made for it), then scores it: P50 log error
    always; when the plan carried a
    §FT3 band, also in_band + the Gaussian log score (a PROPER score — an over-tight band is punished
    exactly like an over-wide one, so the band can't cheat its way to looking calibrated). None when
    no scorable plan exists."""
    if not (actual_s and race_date_iso):
        return None
    race = {"date": race_date_iso, "type": race_type, "label": race_label}
    for r in db.execute("SELECT id, for_date, plan FROM plans WHERE for_date < ? ORDER BY id DESC",
                        (race_date_iso,)).fetchall():
        try:
            p = json.loads(r["plan"])
        except (ValueError, TypeError):
            continue
        ft = (_plan_goal_view(p, race) or {}).get("finish_time") or {}
        if not ft.get("seconds"):
            continue
        out = score_finish(ft, actual_s)      # §TR owns the maths — one scorer, two callers
        if out:
            out.update(plan_id=r["id"], for_date=r["for_date"])
        return out
    return None


def score_finish(ft, actual_s):
    """Score one saved finish-time prediction against the clock. P50 log error always; when the
    prediction carried a §FT3 band, also in_band and the Gaussian log score — a PROPER score, so an
    over-tight band is punished exactly as an over-wide one and a band cannot cheat its way to
    looking calibrated. Returns None if the prediction has no P50 to score."""
    if not (ft and ft.get("seconds") and actual_s):
        return None
    band = ft.get("band") or {}
    err_log = math.log(actual_s / ft["seconds"])
    out = {"p50_seconds": ft["seconds"], "p50_hms": ft.get("hms"), "actual_seconds": actual_s,
           "err_log": round(err_log, 4), "err_pct": round((math.exp(err_log) - 1) * 100, 1),
           "lo_hms": band.get("lo_hms"), "hi_hms": band.get("hi_hms"),
           "in_band": (band["lo_seconds"] <= actual_s <= band["hi_seconds"]
                       if band.get("lo_seconds") else None),
           "log_score": None}
    sig = band.get("sigma_log")
    if sig:
        out["log_score"] = round(0.5 * math.log(2 * math.pi * sig * sig)
                                 + err_log ** 2 / (2 * sig * sig), 3)
    return out


REBASE_GAP_WEEKS = 2   # consecutive run-free weeks that count as a real break between training blocks


def _derive_block_start(db, today):
    """Machine-INDEPENDENT re-base anchor for a FRESH db (no stored `rebase_start`): the Monday the
    CURRENT training block resumed, derived purely from the synced run history so every machine — and a
    rebuilt db — agrees. (The old fresh-plan default keyed off the week the APP first ran on that
    machine, which differs Mac↔Manjaro off identical data.) Walk back from this week through run-weeks,
    tolerating isolated empty weeks (a down or taper week) but stopping at a real gap (≥ REBASE_GAP_WEEKS
    consecutive run-free weeks); the anchor is the earliest week of that contiguous block. Continuous
    training all the way back through the trailing re-base window = an ESTABLISHED block (no real re-base
    to do) → this week's Monday, the prior default. Bounded to the window and never after today, so the
    anchor always sits inside the non-elapsed re-base horizon."""
    from datetime import timedelta
    this_mon = _monday(today)
    window_start = this_mon - timedelta(weeks=len(REBASE_SHAPE) - 1)
    active = set()
    try:
        rows = db.execute(
            "SELECT date FROM activities WHERE " + RUN_FAMILY_SQL + " AND date>=? AND date<=?",
            (window_start.isoformat(), today.isoformat())).fetchall()
    except sqlite3.OperationalError:
        rows = []                                   # no activities table (a bare test db) ⇒ no runs
    for r in rows:
        try:
            active.add(_monday(_date(r["date"])))
        except (ValueError, TypeError):
            continue
    block_start, empties, broke, wk = this_mon, 0, False, this_mon
    while wk >= window_start:
        if wk in active:
            block_start, empties = wk, 0
        else:
            empties += 1
            if empties >= REBASE_GAP_WEEKS:
                broke = True
                break
        wk -= timedelta(weeks=1)
    return block_start if broke else this_mon   # no real gap back through the window ⇒ established ⇒ now


def _rebase_start(db, today):
    """The re-base start day — stored once and reused across regenerations so changing an
    objective re-periodizes the road *ahead* without sliding the block's start (a simple
    'freeze the past' approximation, §6b). The block anchors to a **Monday**, so weeks are calendar
    Mon–Sun: run-day layouts map to real weekdays and the long run lands on the actual weekend (offset
    6 = Sunday). Storing it keeps the anchor stable across regenerations; a FRESH db derives the anchor
    from the run history (`_derive_block_start`) so it's the same on every machine, not keyed off the
    week the app first ran here.

    A legacy non-Monday anchor (the old 'starts today' scheme) is migrated to its **containing**
    Monday — back-only, never forward. Back-only is the safe direction: it never pushes block_start
    past `today` (so the runner is never shown a pre-start tile) and never *un*-elapses a week (so a
    frozen week is never re-opened). The cost of this one-time re-grid: the already-elapsed
    week(s) no longer start-date-match the prior saved plan, so they regenerate onto the calendar grid
    (flagged elapsed-but-not-frozen) rather than being carried verbatim — an accepted, deliberate
    trade for aligning the live block now; actual runs still match by their real date in the log, and
    every week from here on freezes normally. If the stored start has fully elapsed, reset to this
    week's Monday."""
    from datetime import timedelta
    stored = get_meta(db, "rebase_start")
    if stored:
        s = _date(stored)
        # §ANCHOR — the back-only heal. An anchor the six-week rule already reset (the live case:
        # 07-27 → 09-07 on the first regeneration of week seven) is taken BACK to the start the newest
        # saved plan was built on, when that plan was a base/build road — not the re-base block, whose
        # expiry is right (the 2026-07-28 ruling) — and its race is still ahead. Never forward.
        prior = _prior_road_anchor(db, stored)
        if prior and prior + timedelta(weeks=REBASE_ANCHOR_MAX_WEEKS) > today and _road_ahead(db, today):
            s = prior
            set_meta(db, "rebase_start", s.isoformat())
            db.commit()
        keep = s + timedelta(weeks=len(REBASE_SHAPE)) > today     # the re-base block itself still runs
        # §ANCHOR (0.63.1) — a road with a race ahead keeps its anchor for the road's whole length.
        # The six-week horizon above is the RE-BASE block's; a base/build/peak/taper road is longer,
        # and re-anchoring it at week seven re-split the remaining runway as if no base had been run
        # (live, 2026-09-07: base 7 → 5 more weeks, the build pushed out five weeks, the peak cut to
        # two). The anchor is what the docstring says it is — the block's start, stored so a changed
        # objective re-periodizes the road AHEAD without sliding it — so it lives while the road does,
        # and resets when the road has elapsed (the race passed, or nothing is ahead), or when it is
        # older than REBASE_ANCHOR_MAX_WEEKS (a forgotten objective must not pin a block forever).
        if not keep and s + timedelta(weeks=REBASE_ANCHOR_MAX_WEEKS) > today:
            keep = _road_ahead(db, today)
        if keep:
            mon = _monday(s)                   # containing Monday — BACK-ONLY (never shifts forward)
            if mon != s:                       # one-time re-grid of an in-flight block onto the calendar
                set_meta(db, "rebase_start", mon.isoformat())
                db.commit()
            return mon
    start = _derive_block_start(db, today)      # fresh db: data-derived block start (machine-independent)
    set_meta(db, "rebase_start", start.isoformat())
    db.commit()
    return start


REBASE_ANCHOR_MAX_WEEKS = 60   # §ANCHOR — an anchor older than this resets whatever lies ahead


def _road_ahead(db, today):
    """Is there a road to keep the anchor for — an upcoming A-race on or after `today`? The chain
    periodizes toward A-races; a B or C tune-up defines no road of its own. A db without an
    objectives table (the bare test dbs) has no road."""
    try:
        row = db.execute("SELECT MAX(date) FROM objectives WHERE status='upcoming' AND priority='A'").fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row and row[0] and _date(row[0]) >= today)


def _prior_road_anchor(db, stored):
    """The start the newest saved plan with a DIFFERENT anchor was built on — when that plan was a
    base/build road (no re-base weeks) and its start lies before `stored`. That shape is what the old
    six-week rule left behind: a road's anchor reset forward at week seven. A re-base plan in that
    slot means the expiry was right, and None is returned; so is it without a plans table."""
    try:
        rows = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 12").fetchall()
    except sqlite3.OperationalError:
        return None
    for r in rows:
        try:
            p = json.loads(r["plan"] if hasattr(r, "keys") else r[0])
        except (ValueError, TypeError, KeyError, IndexError):
            continue
        rb = p.get("rebase") or {}
        st = rb.get("start")
        if not st or st == stored:
            continue
        if rb.get("weeks"):
            return None
        try:
            d = _date(st)
        except ValueError:
            return None
        return d if d < _date(stored) else None
    return None


# §6q — Combined multi-A periodization. When several A-races are upcoming, periodize the whole CHAIN
# toward the FINAL one (the ultimate peak), with intermediate peaks/tapers, instead of only toward the
# nearest. Each earlier A-race's ROLE is set by the gap to the NEXT A vs. how long THIS race's type
# needs to recover before another peak: gap ≥ recovery → CO-EQUAL peak (its own full taper + a re-build
# bridge into the next); gap < recovery → SUBORDINATE (a short sharpen/mini-taper, not a full peak it
# can't recover from). The threshold scales with the EARLIER race's distance — a marathon needs far
# longer than a 10k before a second peak, and the ACWR governor can't see connective-tissue recovery.
# Adjudication stays HUMAN: this reads the priorities the athlete sets; it does not auto-rank A vs B.
RACE_RECOVERY_WEEKS = {"5k": 3, "10k": 3, "half": 4, "marathon": 6, "custom": 4}
RACE_RECOVERY_DEFAULT = 4

# §CHAIN2 — RACE_RECOVERY_WEEKS above decides a chain race's ROLE (co-equal vs subordinate); it was
# never used to LAY recovery, so a chained plan went straight from the marathon's own taper into a
# 17-week bridge built by `build_shape` off the race's realised km — the day-after-the-marathon week
# read like a normal build week (VO₂ intervals two days post-race, a 28 km long_mp that Sunday). A
# marathon's connective-tissue damage is invisible to ACWR (see the §6q note above: "the ACWR governor
# can't see connective-tissue recovery"), so nothing in the ride ever slowed for it. RACE_RECOVERY_SHAPE
# below is what actually gets laid: easy-only weeks climbing back from a fraction of the PRE-TAPER peak
# (a reverse taper), keyed on the race just RUN, not the race ahead.
RACE_RECOVERY_SHAPE = {"marathon": (0.35, 0.55, 0.70), "half": (0.45, 0.70), "10k": (0.60,), "5k": (0.60,), "custom": (0.45, 0.70)}
#   the weeks right after a raced chain race: easy only, weekly km as a fraction of the PRE-TAPER peak, climbing back (a reverse taper); keyed on the race just run
RECOVERY_LONG_FRAC = 0.30        # the recovery long run as a share of that week
CHAIN_FULL_CYCLE_MIN_WEEKS = 8   # base+build+peak weeks left after recovery and taper: at least this many → a full second cycle; fewer → the short bridge


def _recovery_shape_for(race_type):
    """§CHAIN2 — the reverse-taper fraction tuple for the race just run; unknown/missing types fall
    back to `custom`'s (same fallback shape RACE_RECOVERY_WEEKS uses via `_recovery_weeks`)."""
    return RACE_RECOVERY_SHAPE.get((race_type or "").lower(), RACE_RECOVERY_SHAPE["custom"])


def _fmt_hms(seconds):
    """Seconds → 'H:MM:SS' (drop the hour when 0).

    THE ONLY ONE. A second module-level `_fmt_hms` used to sit in the §FT block above — always
    H:MM:SS, "—" for None/0 — and Python's later-def-wins made it dead code from the day it was
    written: every caller, including the §FT band and curve reads physically above it, resolved
    here. Removed 2026-08-22 (cloud review). Dropping the hour is the RIGHT shape and the one that
    has always shipped: a 5k band reads "19:23", not "0:19:23". Don't "restore" the other one."""
    if seconds is None:
        return None
    s = int(round(seconds))
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _recovery_weeks(race_type):
    """Weeks the given race type needs before a second peak can be co-equal (else the earlier race
    is subordinated to a mini-taper). Keyed on the EARLIER race's distance."""
    return RACE_RECOVERY_WEEKS.get((race_type or "").lower(), RACE_RECOVERY_DEFAULT)


def select_chain(objs, today):
    """§6q — order the upcoming (dated today or later) A-races into a periodization CHAIN toward the
    FINAL A (the ultimate peak), tagging each earlier A's role by separation. Returns (chain, tune_ups):
      chain    — ordered list of {**objective, "role": ...} with role ∈ {goal, coequal, subordinate};
                 the LAST entry is always 'goal'. With no A flagged, falls back to [nearest race].
      tune_ups — upcoming NON-chain races (B/C) on or before the final anchor's date.
    Pure function of (objectives, today) — adjudication stays human (reads set priorities)."""
    future = sorted((o for o in objs if _date(o["date"]) >= today), key=lambda o: _date(o["date"]))
    a_races = [o for o in future if o.get("priority") == "A"]
    if not a_races:                                   # no A → nearest race is the lone peak (legacy)
        if not future:
            return [], []
        peak = future[0]
        return ([{**peak, "role": "goal"}],
                [o for o in future if o["id"] != peak["id"] and _date(o["date"]) <= _date(peak["date"])])
    chain = []
    for i, a in enumerate(a_races):
        if i == len(a_races) - 1:
            role = "goal"
        else:
            gap = weeks_until(a_races[i + 1]["date"], _date(a["date"]))
            role = "coequal" if gap >= _recovery_weeks(a.get("type")) else "subordinate"
        chain.append({**a, "role": role})
    final = a_races[-1]
    tune_ups = [o for o in future
                if o.get("priority") != "A" and _date(o["date"]) <= _date(final["date"])]
    return chain, tune_ups


def _prior_weeks_by_start(prior_plan, key):
    """Map a saved plan's phase weeks by start date, for verbatim freezing on regenerate (§6f E)."""
    blk = (prior_plan or {}).get(key) or {}
    return {w.get("start"): w for w in blk.get("weeks", []) if w.get("start")}


def _prior_weeks_all(prior_plan):
    """§H6 — every prior week mapped by start date across ALL phase blocks (rebase/base/build/bridge/
    peak/taper…), not just one key. Calendar drift slides phase boundaries as a race nears, so a Monday
    lived under 'base' can land in 'build' on the next regenerate; a per-phase lookup would miss it and
    REGENERATE an already-lived week (history corruption, §6f E violation). Freezing by start across the
    whole prior plan carries each elapsed week verbatim regardless of which phase now owns its slot.
    Phases tile the calendar contiguously, so each start belongs to exactly one prior week (no clashes)."""
    out = {}
    for v in (prior_plan or {}).values():
        if isinstance(v, dict) and isinstance(v.get("weeks"), list):
            for w in v["weeks"]:
                if w.get("start"):
                    out[w["start"]] = w
    return out


def _split_freeze(shape, phase_start, gen_seed, easy_pace_sec, adjust, zones, prior_by_start, today,
                  week_actuals=None, regime="caution", ride_cap=ACWR_SOFT,
                  consec_hard=0, last_nondown=None, soft_ctl_floor=None, recent_longs=None,
                  recent_eq=None, db=None, pace_zones=None, blocked=None, recent_session_eq=None,
                  today_trimp=None, today_run=None, prev_tail=0, race=None, day_series=None,
                  block_km_cap=None, block_km_ref=None):
    """§6f Step E (continuity) — generate one phase block with the past FROZEN. A week whose 7-day
    window has fully elapsed (end < today) is carried **verbatim** from `prior_by_start` (matched on
    start date), so a mid-block regeneration never rewrites weeks already lived. Today-onward weeks
    are generated FRESH from `gen_seed` — the §PRO20 END-OF-YESTERDAY CTL/ATL, which embodies what the
    frozen past actually did, so the future seeds from measured state rather than from re-simulating
    history. (It used to be "today's snapshot", which had already advanced the EWMA through today and
    therefore applied today TWICE once the roll added it again — §PRO20, log §55.) `today_trimp` is the
    TRIMP actually recorded today, floored into the projection by §PRO20b.
    An elapsed week with no prior record (e.g. a rebuilt DB) is
    regenerated best-effort and flagged elapsed-but-not-frozen. Each week is tagged {elapsed, frozen}
    for the surfaces (Step F). Returns (weeks_in_order, end_ctl, end_atl, generated_any)."""
    from datetime import timedelta
    future_sub, frozen, missing = [], [], []
    for wk in shape:
        wstart = phase_start + timedelta(weeks=wk["wk"] - 1)
        if wstart + timedelta(days=6) < today:               # fully elapsed → freeze
            prior_w = prior_by_start.get(wstart.isoformat())
            if prior_w:
                # §P1 — a week frozen out of a plan saved BEFORE the role/phase fields existed carries
                # neither, and the freeze would carry that gap forward for the life of the block: each
                # regeneration re-freezes from the last, so a pre-§P1 week never heals and its role
                # stays encoded in the human `intent` sentence indefinitely. On the live plan that is
                # four base weeks, one of them a DOWN week whose down-ness only survives because
                # something still parses "Down week — …". Stamp it as it is carried.
                #
                # Neutral by construction: the value stamped is exactly what `_week_role` already
                # returns for this week, so every reader gets the answer it gets today — from a field
                # instead of a parse. The phase is stamped only where the fallback actually KNOWS one
                # (it answers None for a legacy base week), because inventing "base" here would move
                # `_long_share_cap` off its block-wide default, and P1 is a no-behaviour-change step.
                healed = {**prior_w, "elapsed": True, "frozen": True}
                if not healed.get("role") and prior_w.get("intent"):
                    # …and ONLY where there is a sentence to read. `_week_role` answers "build" for
                    # an empty week, and stamping that default would be inventing a decision for a
                    # week the engine knows nothing about (det/freeze-continuity's sentinel week is
                    # exactly that shape). No intent ⇒ nothing is claimed, and every reader keeps the
                    # default it already had.
                    healed["role"] = _week_role(prior_w)
                    ph = _week_phase(prior_w)
                    if ph:
                        healed["phase"] = ph
                frozen.append(healed)
            else:
                missing.append(wk)
        else:
            future_sub.append(wk)
    end_ctl, end_atl, generated_any = gen_seed[0], gen_seed[1], False
    # §PRO6 — fold this phase's already-lived (frozen) weeks into the carried near-ceiling streak +
    # trough anchor, in calendar order, so the limiter & trough see a continuous history across the
    # frozen→future seam, not just a per-call reset.
    for w in sorted(frozen, key=lambda w: w["start"]):
        if _is_down(w) or _is_taper(w):
            consec_hard = 0
        else:
            a = w.get("proj_acwr")
            consec_hard = consec_hard + 1 if (a and a >= NEAR_CEILING_ACWR) else 0
            # SH-69 — a tune-up's week carries the anchor its lay used (`trough_trimp`)
            if w.get("trough_trimp") or w.get("trimp_total"):
                last_nondown = w.get("trough_trimp") or w["trimp_total"]
    # §PRO9/§3.1 — carry the trailing long-run + eq_km windows across the frozen→generated seam. They thread
    # out of the last generate_block call; if this phase generates nothing (all frozen), they carry the seed.
    carried_longs = list(recent_longs or [])
    carried_eq = list(recent_eq or [])
    carried_seq = list(recent_session_eq or [])              # §PRO17
    backfilled = []
    if missing:                                              # no history — regenerate best-effort
        mweeks, mbound = generate_block(missing, phase_start, end_ctl, end_atl,
                                        easy_pace_sec, adjust, zones, regime=regime, ride_cap=ride_cap,
                                        consec_hard=consec_hard, last_nondown=last_nondown,
                                        soft_ctl_floor=soft_ctl_floor, recent_longs=recent_longs,
                                        recent_eq=recent_eq, blocked=blocked,
                                        recent_session_eq=recent_session_eq, prev_tail=prev_tail,
                                        race=race,   # §RACE
                                        block_km_cap=block_km_cap, block_km_ref=block_km_ref)   # §BLOCK
        backfilled = [{**w, "elapsed": True, "frozen": False} for w in mweeks]
        end_ctl, end_atl, generated_any = mbound["end_ctl"], mbound["end_atl"], True
        consec_hard, last_nondown = mbound["consec_hard"], mbound["last_nondown"]
        prev_tail = mbound.get("prev_tail", prev_tail)       # §REST
    fresh = []
    # §HANDOVER (0.68.4) — THE LIVED WEEKS REFRESH THE WINDOWS WHATEVER COMES NEXT. This block used to run
    # only inside `if future_sub:`, so a phase with nothing left to lay — the base block on the first Monday
    # of the build — handed the next phase the windows it was HANDED, i.e. the plan-anchor seed
    # (`_recent_long_runs(db, block_start)`: July's [8.5, 5.0, 8.4, 8.2] on my 2026-09-14 regeneration,
    # against a trailing longest of 16.6 km). The build's first week then laid long 9.4 (= 1.1 × 8.5), an
    # eq_week ceiling of 67.6 (was 106), and the ladder restarted from there (11.9, 13.1 …); a Tuesday
    # regeneration read the same. The previous evening's regeneration (base still straddling) read 18.3 —
    # the road moved with the DAY it was regenerated on, the class §WKMEAN and §STRAD closed one seam over.
    # And the SESSION window was never refreshed from lived runs at all: `recent_session_eq` went through
    # unrefreshed even here, and the straddling week appended only the REMAINDER's largest bout (0.0 once
    # the week was fully lived), so the Sunday-evening regeneration priced the next long run against a
    # July bout (16.34 = 1.3 × 12.57) and cut the week to 40.4 km. Now every elapsed week's ACTUALS (long,
    # week eq, largest day bout — `_actual_week_caps`) extend all three windows, the today-onward weeks
    # receive them, and a phase with no today-onward week hands them on as its carry. The §REST seam does
    # the same: the run-day tail of the last lived week is the boundary the athlete lives whether or not
    # this phase lays anything after it.
    # §PRO9/§3.1 — seed the future weeks' caps off the ACTUAL elapsed history: recent actuals +
    # what was really RUN inside this phase's already-lived week windows, in date order, tail-
    # trimmed to each window. The frozen weeks' planned sessions are NOT evidence — the athlete
    # may have out- or under-run them, and the +10% step's contract is "the athlete's real recent long
    # runs". Anchoring on prescription let the window slide onto fiction (2026-07-16 live case:
    # cap 4.3 = 1.1 × a prescribed 3.9 while the athlete's actual trailing long was 8.4 → a 7-run no-rest
    # week). No db (det fixtures) ⇒ the planned sessions stand in, as before; weeks I skipped
    # entirely contribute nothing (a gap can't set the baseline — same as `_recent_long_runs`).
    elapsed_now = sorted(frozen + backfilled, key=lambda w: w["start"])
    # §REST — the seam into the first today-onward week: the run-day tail of the LAST elapsed
    # week (frozen prescription or backfill), so the gate measures the boundary the athlete
    # actually lives. No elapsed week in this phase ⇒ the carried value from the caller stands.
    if elapsed_now:
        prev_tail = _week_run_tail(elapsed_now[-1].get("sessions") or [],
                                   elapsed_now[-1]["start"])
    if db is not None:
        caps = [_actual_week_caps(db, w["start"],
                                  (_date(w["start"]) + timedelta(days=6)).isoformat(), pace_zones)
                for w in elapsed_now]
        elapsed_longs = [c[0] for c in caps if c[0]]
        elapsed_eqs = [c[1] for c in caps if c[1]]
        elapsed_seqs = [c[2] for c in caps if c[2]]           # §HANDOVER — largest logged bout per week
    else:
        elapsed_longs = [_week_long_km(w.get("sessions") or []) for w in elapsed_now]
        elapsed_eqs = [_week_eq_km(w.get("sessions") or []) for w in elapsed_now]
        elapsed_seqs = [max((_bout_eq_km(x) for x in (w.get("sessions") or [])), default=0.0)
                        for w in elapsed_now]
    fresh_seed = (list(recent_longs or []) + elapsed_longs)[-LONG_RUN_STEP_WINDOW:]
    fresh_seed_eq = (list(recent_eq or []) + elapsed_eqs)[-BIO_EQ_WINDOW:]
    fresh_seed_seq = (list(recent_session_eq or []) + [x for x in elapsed_seqs if x])[-BIO_EQ_WINDOW:]   # §PRO17
    if future_sub:                                           # today-onward, seeded from live state
        # the straddling week's truth: the longest run / eq_km already LOGGED in its window so far,
        # so its display-only elapsed planned days never anchor the caps for the weeks after it.
        wal = wae = was = None
        pinned_past = None
        wrk = None                                           # SH-72 — km of races run this week
        if db is not None:
            for wk in future_sub:
                ws_d = phase_start + timedelta(weeks=wk["wk"] - 1)
                # SH-68 — the predicate `generate_block` straddles on: a week starting today is
                # lived once today carries load, so its truth and its history are read here too.
                if (ws_d < today <= ws_d + timedelta(days=6)
                        or (ws_d == today and (today_trimp or today_run))):
                    wal, wae, was = _actual_week_caps(db, ws_d.isoformat(), today.isoformat(), pace_zones)
                    if week_km_max() is not None or block_km_cap is not None:   # SH-72/§BLOCK — only a km limit reads it
                        wrk = _week_race_km_run(db, ws_d, today, bool(today_run))
                    # §PAST — the same window, read off PLAN HISTORY: what each already-lived day of
                    # this week was actually prescribed. `ws_d < today` is exactly the elapsed-days
                    # condition, so a regeneration on the week's own Monday asks for nothing.
                    # §ROT/§PAST — and a day run TODAY is lived (§LRH-2), so it is history as well: its
                    # record is what the morning's plan told, not the evening's re-lay of the week. With
                    # it excluded, a check-in eased day was saved at its un-eased size (told 7.6 km,
                    # recorded 12.7) and the next morning's floor test read the week as never eased.
                    pinned_past = _pinned_sessions(
                        db, [(ws_d + timedelta(days=i)).isoformat()
                             for i in range((today - ws_d).days + (1 if today_run else 0))])
                    break
        fweeks, fbound = generate_block(future_sub, phase_start, end_ctl, end_atl,
                                        easy_pace_sec, adjust, zones, today=today,   # §6o partial week
                                        week_actuals=week_actuals, regime=regime,    # §6e-FREQ + §PRO3 regime
                                        ride_cap=ride_cap,                           # §PRO5 shape-response
                                        consec_hard=consec_hard, last_nondown=last_nondown,  # §PRO6 carry
                                        soft_ctl_floor=soft_ctl_floor,               # §PRO8 low-CTL soft floor
                                        recent_longs=fresh_seed, recent_eq=fresh_seed_eq,  # §PRO9/§3.1 caps
                                        recent_session_eq=fresh_seed_seq,                  # §PRO17/§HANDOVER
                                        week_actual_long=wal, week_actual_eq=wae, week_actual_seq=was,
                                        today_trimp=today_trimp,                     # §PRO20b today's actual
                                        today_run=today_run,                         # §LRH-2 a run is logged today
                                        pinned_past=pinned_past,                     # §PAST — lived days
                                        blocked=blocked,                             # §AV — away days
                                        prev_tail=prev_tail,                         # §REST — seam into wk 1
                                        race=race,                                   # §RACE — race day
                                        day_series=day_series,                       # §WKMEAN — lived days
                                        week_race_km=wrk,                            # SH-72 — races run
                                        block_km_cap=block_km_cap,                   # §BLOCK — the block step
                                        block_km_ref=block_km_ref)
        fresh = [{**w, "elapsed": False, "frozen": False} for w in fweeks]
        end_ctl, end_atl, generated_any = fbound["end_ctl"], fbound["end_atl"], True
        consec_hard, last_nondown = fbound["consec_hard"], fbound["last_nondown"]
        carried_longs, carried_eq = fbound["recent_longs"], fbound["recent_eq"]
        carried_seq = fbound.get("recent_session_eq")            # §PRO17
        prev_tail = fbound.get("prev_tail", prev_tail)           # §REST carry across phases
    else:                                                    # §HANDOVER — nothing to lay here: the lived
        carried_longs, carried_eq = fresh_seed, fresh_seed_eq    # weeks' actuals ARE the hand-over (a backfill's
        carried_seq = fresh_seed_seq                             # planned weeks stand in only without a db)
    weeks = sorted(frozen + backfilled + fresh, key=lambda w: w["start"])
    return (weeks, end_ctl, end_atl, generated_any, consec_hard, last_nondown,
            carried_longs, carried_eq, carried_seq, prev_tail)


def _trim_post_race(plan, chain, block_start):
    """§PER1 — display-side cleanup after the race-week-inclusive periodization: the final taper week
    of each segment now SPANS the race day (so the taper bottom lands ON race week), but we don't
    prescribe training in the dead days between the race and that week's Sunday. Drop any session dated
    strictly after a race up to and including that race's Monday-week Sunday. Pure read-model edit — the
    CTL projection already ran during generation off the full (untrimmed) week, so removing these tail
    sessions changes only what's shown, never the chained fitness seed."""
    from datetime import timedelta
    blocks = [v for v in plan.values() if isinstance(v, dict) and "weeks" in v]
    for c in chain:
        R = _date(c["date"])
        wk_end = block_start + timedelta(days=((R - block_start).days // 7) * 7 + 6)
        for blk in blocks:
            for w in blk.get("weeks", []):
                kept = [s for s in w.get("sessions", [])
                        if not (R < _date(s["date"]) <= wk_end)]
                if len(kept) == len(w.get("sessions", [])):
                    continue                     # untouched weeks keep their generator-built header
                w["sessions"] = kept
                # §CARD — this is a read-model edit, and the header IS part of the read model: the
                # race week's card kept quoting the untrimmed week ("5 runs" over the single
                # remaining shakeout, on my live plan). Recompute every summary this
                # function's own trim invalidated. The CTL projection deliberately stays untrimmed
                # (see docstring); proj_* fields describe the projection, not the listing, so they
                # are left alone.
                w["runs"] = sum(1 for s in kept if (s.get("kind") or "") != "rest")
                w["km"] = round(sum(s.get("km") or 0.0 for s in kept), 1)
                w["trimp_total"] = round(sum(s.get("trimp") or 0.0 for s in kept), 1)
                # §CARD3 — the trimmed listing IS the week's prescription: the dropped tail was
                # never asked of the athlete, so the adherence bar shrinks with it.
                w["intent_runs"] = w["runs"]
                # SH-142 — "held to your runs a week · −N km" measured the untrimmed week against its
                # charge: on a race week the days after the race are not asked of the athlete, so the
                # label would count them as held back. Only the ceiling's label (`cap_held`), so an
                # uncapped plan is unchanged.
                if w.pop("cap_held", None):
                    w.pop("rest_gated", None)
                    w.pop("rest_shed_km", None)
                if w.get("bar") is not None:   # §P2 (0.59.0) — the sheet the athlete reads is the trimmed
                    w["bar"] = _week_bar(intent_km=w.get("intent_km"), sessions=kept)   # one; the km bar stays as asked


def _card_truth_elapsed(plan, db, today):
    """§CARD3 — a week whose window has fully closed states what actually HAPPENED: header runs/km
    are recomputed from the activity log (the same Mon–Sun owned-data read the engine's own evidence
    tests use) and the done/ahead split settles to done-only. The SESSIONS stay the frozen as-lived
    prescription (§6f Step E — a plan is the road ahead, past prescriptions come from plan history);
    this is a read-model edit in _trim_post_race's class, never a history rewrite.

    Motive (my fossil, found 2026-08-15): §CARD/§CARD2 fixed every PUBLISHER, but a week
    frozen from a pre-fix artifact is carried verbatim past all of them — week 07-27 kept saying
    "48.6 km · 5 runs" over a 6-session listing the athlete actually ran as 42.4 km, and it would have said
    so for the life of the block. Recomputing at the read-model seam self-heals every carried week
    on the next regen (and keeps healing if a late sync adds a run to a past week).

    Evidence is preserved FIRST: intent_runs/intent_km keep the as-laid bar — the honest record of
    what was PRESCRIBED, distinct from the actuals the header now states (display/history
    provenance; since §FORM1 no decision reads it). For pre-§CARD2 weeks the old header IS
    the only surviving prescription count, so it is preserved into intent_runs before being replaced."""
    from datetime import timedelta
    if db is None:
        return
    for blk in plan.values():
        if not (isinstance(blk, dict) and blk.get("weeks")):
            continue
        for w in blk["weeks"]:
            ws = w.get("start")
            if not ws:
                continue
            try:
                wd = _date(ws)
            except (TypeError, ValueError):
                continue
            if wd + timedelta(days=6) >= today:
                continue                 # straddle + future weeks: §CARD2 / the lay govern those
            try:
                runs, km = _current_week_actuals(db, wd)
            except sqlite3.OperationalError:
                return                   # §PRO22 — a read of history must never take the plan down
            if w.get("intent_runs") is None:
                w["intent_runs"] = w.get("runs")
            if w.get("intent_km") is None:
                w["intent_km"] = w.get("km")
            w.update(runs=runs, km=km, runs_done=runs, km_done=km,
                     runs_ahead=0, km_ahead=0)
            if w.get("bar") is None:     # §P2 (0.59.0) — a lived week is carried VERBATIM (§6f E): the bar it
                w["bar"] = _week_bar(        # was laid with stays; only a pre-P2 week is stamped, and says so
                    intent_km=w.get("intent_km"), sessions=w.get("sessions") or [], frozen=True, ran_km=km)


def generate_plan(db, force_regime=None, today=None, permission=None):
    """SH-142 — with the athlete's ceiling on runs a week set, the plan is generated TWICE: first the
    uncapped road with the ceiling lifted (the shadow pass, recording each week's charge and run sizes
    in `_SHADOW_REC`), then the plan itself, whose capped weeks read that record (`_intent_trimp`,
    `_shadow_ceilings`). The shadow plan is discarded. Pure reads both times: `_generate_plan_pass`
    writes nothing, so the second pass sees the same database. `today` is resolved once so both passes
    plan the same day. No ceiling ⇒ one pass, byte-identical.

    SH-151 — both passes are laid against the price ladder in force on `today`: published first if it
    is not the one in force, then held as a reader so no swap lands while this plan is laid."""
    today = today or datetime.now().date()
    _enter_prices(trimp_prices_for(db, today))
    try:
        return _generate_plan_priced(db, force_regime, today, permission)
    finally:
        _leave_prices()


def _generate_plan_priced(db, force_regime, today, permission):
    """`generate_plan`'s body, laid against one price ladder (SH-142's shadow and capped passes)."""
    if _cap() is None or _SHADOW.get() is not None or _SHADOW_REC.get() is not None:
        return _generate_plan_pass(db, force_regime, today, permission)
    rec = {}
    t_lift, t_rec = _CAP_LIFTED.set(True), _SHADOW_REC.set(rec)
    try:
        _generate_plan_pass(db, force_regime, today, permission)
    finally:
        _SHADOW_REC.reset(t_rec)
        _CAP_LIFTED.reset(t_lift)
    t_sh = _SHADOW.set(rec)
    try:
        return _generate_plan_pass(db, force_regime, today, permission)
    finally:
        _SHADOW.reset(t_sh)


def _generate_plan_pass(db, force_regime=None, today=None, permission=None):
    """Engine entry point (§6b): a pure function of (today, current shape, objectives), with the
    PAST frozen (§6f Step E). Re-periodizes forward to the nearest A-race; falls back to a
    maintenance block when no objective remains. Every call is re-runnable and versioned, so
    adding/removing an objective reshapes the road ahead and the change is diff-able against the
    prior version — while weeks already lived are carried verbatim from the last saved plan.

    `today` overrides the clock. Production never passes it; the integration dets do, so a fixture
    built around a fixed date is judged on that date instead of half-pinned against the real clock —
    the gap that let §PRO12 (and, in §33d, a §PRO10 contract breach) reach a saved plan unseen."""
    today = today or datetime.now().date()
    # §PRO20 — seed = end-of-yesterday (see plan_seed). Resolved BEFORE the seed read because the
    # seed is now a function of `today`; nothing else here depended on the old ordering.
    seed = plan_seed(db, today)
    cold = None
    if not seed:
        # §FT5 — the cold-start path: no snapshot yet, but one qualifying race-distance effort
        # seeds the state (VDOT inversion + reconstructed CTL₀). Regime starts caution by
        # construction (nothing banked), the §FT3 band is wide by design, and every truth-anchor
        # replaces these seeds with measurement as runs land.
        cold = _ft_cold_start(db, today)
        if not cold:
            return {"ok": False, "error": ("no shape snapshot — Sync first (or, for a cold start: "
                                           "sync one hard race-distance effort — 5k/10k/half — from "
                                           "the last 12 months and set an objective; age in Settings "
                                           "sharpens the HR prior)")}
        vo2, ctl0, atl0 = cold["vo2_seed"], cold["ctl0"], cold["atl0"]
        seed_meta = None
    else:
        vo2, ctl0, atl0, seed_meta = seed
        # §VO2SEED — `plan_seed` hands back the newest snapshot's `effective_vo2max` unguarded; a
        # Runalyze account whose runs carry no heart rate (or a fresh account) stores NULL there,
        # `pace_zones(None)` is `{}` and `zones["easy_top"]` below raised KeyError. Keep the
        # snapshot's CTL/ATL (measured); only the pace anchor is borrowed from a cold-start effort.
        if not vo2:
            cold = _ft_cold_start(db, today)
            if cold and cold.get("vo2_seed"):
                vo2 = cold["vo2_seed"]
                seed_meta = {**(seed_meta or {}), "vo2_fallback": "race effort"}
            else:
                return {"ok": False, "error": ("no VO₂max estimate yet — Runalyze derives it from "
                                               "runs with heart rate; sync a run with HR (or one "
                                               "hard race-distance effort from the last 12 months) "
                                               "and regenerate")}
    zones = pace_zones(vo2)

    block_start = _rebase_start(db, today)
    adj = active_adjustment(db, today.isoformat())   # §6c — clamped directive or None
    adj_dir = adj["directive"] if adj else None
    av_blocked = _av_blocked_dates(db, today)        # §AV — away days the layout must respect
    # §6q — select the A-race chain up front: the runway to the first race is needed to clamp the
    # re-base length just below (§PER1 F1). Pure function of (objectives, today); no side effects.
    objs = [dict(r) for r in db.execute(
        "SELECT * FROM objectives WHERE status='upcoming' ORDER BY date").fetchall()]
    chain, tune_ups = select_chain(objs, today)   # §6q — full A-race chain toward the FINAL peak
    # §ROAD — the calendar is laid from the ROAD's chain: the A-races still ahead plus those already
    # run since the anchor. `select_chain` sees today onward only, so the day after the first race of a
    # chain it dropped out while `_rebase_start` kept the anchor for the races still ahead: the next
    # race was then periodized over the whole runway from the anchor, the lived weeks were filed under
    # its phases by date (one long "Base" holding the first race's base, build and peak), and the
    # recovery after the race just run was never laid (two days after a marathon: intervals, and a
    # long run with marathon-pace work that Sunday). A race run on this road keeps its segment, so the
    # phases stay where they were lived and the recovery follows it. `chain` stays the races ahead:
    # every surface (race tiles, feasibility, weeks away) reads that one.
    road = chain
    if chain and chain[0].get("priority") == "A":
        lived = [dict(r) for r in db.execute(
            "SELECT * FROM objectives WHERE status='done' AND priority='A' AND date >= ? AND date <= ? "
            "ORDER BY date", (block_start.isoformat(), today.isoformat())).fetchall()]
        # an A-race of the last few days not yet settled by `resolve_passed_races` is still 'upcoming'
        # and dated before today: `select_chain` from the anchor picks it up from `objs` as it is.
        # Read from the earlier of the two, so the road always holds every race of `chain`.
        road = select_chain(lived + objs, min(block_start, today))[0]
    n_lived = len(road) - len(chain)   # the chain's races ahead are the road's last len(chain)
    # §ROT — races of the last 3 days, whatever their status now. `select_chain` sees today onward only,
    # and the threshold run keeps the two days AFTER a race clear as well as its run-up: with a 10k on a
    # Wednesday, Thursday morning's regeneration no longer saw the race and carved the run the day after
    # it. Carried as `past` specs, which only the run's day rule reads (`_place_race` skips them).
    # SH-69 — a B/C race of the last 6 days (the current week, wherever it starts) is carried as its full
    # spec, still `past`: a regeneration after a tune-up reads the week as its lay before the race sized
    # it (`_tuneup_in_week(lived=True)`), or the days after the race would be sized as if it had not been
    # in the week. Every other reader skips a `past` spec or reads only its date, and a race 4–6 days back
    # sits outside every day window they apply (two days after a race, TUNEUP_CLEAR_DAYS before one).
    from datetime import timedelta as _td      # (`timedelta` is bound later in this function)
    _recent_races = []
    for r in db.execute(
            "SELECT date, type, label, priority FROM objectives WHERE status != 'removed' AND date < ? "
            "AND date >= ?", (today.isoformat(), (today - _td(days=6)).isoformat())).fetchall():
        _rd = str(r["date"])[:10]
        _rs = (_race_spec(_rd, r["type"], zones, r["label"] or "Tune-up", tune_up=True)
               if (r["priority"] or "A") != "A" else None)
        if _rs:
            _recent_races.append({**_rs, "past": True})
        elif _rd >= (today - _td(days=3)).isoformat():
            _recent_races.append({"date": _rd, "past": True})
    anchor = chain[-1] if chain else None

    prior = db.execute("SELECT plan FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    prior_plan = json.loads(prior["plan"]) if prior else None   # §6f E — source of frozen weeks
    # §PRO3/§FORM1 — body-evidence regime. Assertive rides the safe headroom AND skips the re-base
    # (the medical-confirmation block exists for the post-illness return only); caution keeps the full
    # re-base + min(intent,ceiling) and is entered on medical/symptom evidence alone. Decided BEFORE
    # the re-base length so assertive can drop it.
    regime, regime_reason = training_regime(db, today, prior_plan)
    if force_regime in ("caution", "assertive"):   # §PRO10 — counterfactual regime for the drift overlay
        regime, regime_reason = force_regime, f"counterfactual ({force_regime})"   # pure: never persisted
    # §PRO5 — self-calibrating ride cap from my measured-vs-projected CTL response (assertive only).
    resp = shape_response(db, today, prior_plan)
    ride_cap = round(1.0 + (ACWR_SOFT - 1.0) * resp["factor"], 3) if regime == "assertive" else ACWR_SOFT

    natural_len = len(REBASE_SHAPE)   # §FORM1 — fixed template; no adherence-earned graduation
    # §PER1 F1 — clamp the re-base to the runway so the phases can't overrun the first race (a taper
    # scheduled AFTER race day). When the first race is closer than re-base + taper, shrink the re-base
    # (the conservative phases collapse first) so re-base + taper ≤ runway and the taper bottom lands ON
    # race week. Provably a NO-OP on an ample runway: total − taper ≫ natural_len ⇒ rebase_eff ==
    # natural_len. The clamped length threads through to periodize_chain (rebase_weeks=rebase_weeks_n),
    # so the phase list and the actually-generated re-base block agree.
    rebase_eff = natural_len
    if road:
        # §PER1 — clamp in the SAME block_start-anchored, race-week-inclusive units periodize_chain
        # now uses (`_plan_span`), so the clamped re-base and the periodized phase list agree and the
        # taper bottom lands ON race week (not the old today-floored count that ended ~1–2 wk short).
        # §ROAD — the road's first race, as periodize_chain is given it below.
        total0 = _plan_span(block_start, road[0]["date"])
        taper0 = _seg_taper(total0, _full_peak(road[0]["role"]))
        rebase_eff = min(natural_len, max(0, total0 - taper0))
    if regime == "assertive":
        rebase_eff = 0          # §PRO3 — skip the medical-confirmation re-base once cleared
    shape = REBASE_SHAPE[:rebase_eff]
    rebase_weeks_n = len(shape)

    # §6f Step E — the live seed for the FIRST today-onward week is today's snapshot CTL/ATL (the
    # snapshot already embodies the frozen past); `started` flips once any future week is generated,
    # after which later phases chain off the previous phase's projected end.
    # §FORM1 — the RESTART DOSE: with no runs at all in the trailing windows (a cold start, or a
    # long healthy gap), every bio ladder is empty — no bio cap is in force, §PRO17's peak stand-down
    # doesn't apply, and the hard per-day ACWR on a decayed raw CTL pins every week at ~zero (the
    # old design escaped this only because everyone started in the gated caution re-base, whose
    # FIXED templates need no trailing history). Form-driven needs a floor, not a gate: an empty
    # window seeds at the conservative re-base's FIRST RUNG — the dose the post-illness block
    # prescribes anyone on day one, so it is safe by construction — and the governed ladder ramps
    # from there by measurement. A window with ANY real run keeps its honest measured seed.
    _rb0 = REBASE_SHAPE[0]
    live = {"ctl": ctl0, "atl": atl0, "started": False,
            "consec_hard": 0, "last_nondown": None,   # §PRO6 — tissue streak + trough anchor across phases
            "prev_tail": 0,                           # §REST — run-day tail of the last laid week
            # (0 at block start: there is no previous week, so the seam gate starts open)
            # §PRO9/§3.1 — trailing long-run + biomechanical eq_km windows, seeded from the athlete's real recent weeks
            # (assertive skips the re-base, so the plan's own weeks won't seed the first building weeks) and
            # carried across phases.
            "recent_longs": _recent_long_runs(db, block_start) or [float(_rb0["long"])],
            # at re-base (easy) pace the eq factor is 1.0 ⇒ rung eq == rung km; largest bout = its long
            "recent_session_eq": _recent_session_eq(db, block_start, zones)
                                 or [float(_rb0["long"])],                     # §PRO17
            "recent_eq": _recent_eq_km(db, block_start, zones) or [float(_rb0["km"])]}

    prior_all = _prior_weeks_all(prior_plan)   # §H6 — freeze elapsed weeks by start across ALL phases,
    # not just the same key, so a week that crossed a phase boundary (calendar drift) is still carried
    # verbatim instead of being regenerated from today's CTL.
    week_actuals = _current_week_actuals(db, today)   # §6e-FREQ — runs+km logged this calendar week
    # §PRO20b — the TRIMP actually recorded today. With the §PRO20 seed stopping at end-of-yesterday,
    # today's load would otherwise reach the projection only as a PRESCRIPTION, which is moot once the athlete
    # has already run (2026-07-30: prescribed rest, ran 93 TRIMP). Floored into the projection only —
    # never into what is laid — so it can only tighten the governor. None on a day with no runs yet
    # ⇒ byte-identical.
    day_series = daily_trimp_series(db)        # §WKMEAN — the straddling week's lived days read from it
    today_trimp = day_series.get(today.isoformat()) or None
    today_run = _run_logged_on(db, today)      # §LRH-2 — a run today is lived, not laid (runs only)
    # §PRO8 — the live ASSERTIVE plan floors the SOFT-cap CTL denominator at low chronic load so the
    # ceiling can build instead of pinning at ~maintenance; caution passes None (byte-identical). The
    # re-base is always caution, so it never receives it.
    soft_floor = ACWR_SOFT_CTL_FLOOR if regime == "assertive" else None
    def _gen_phase(key, phase_start, shape_, zones_, regime_="caution", ride_cap_=ACWR_SOFT,
                   soft_floor_=None, race_=None, block_km_=None):
        seed = (live["ctl"], live["atl"])
        weeks_, ec, ea, gen, ch, ln, rl, req, rsq, pt = _split_freeze(shape_, phase_start, seed, zones["easy_top"],
                                                             adj_dir, zones_, prior_all, today, week_actuals,
                                                             regime_, ride_cap_,
                                                             live["consec_hard"], live["last_nondown"],
                                                             soft_ctl_floor=soft_floor_,
                                                             recent_longs=live["recent_longs"],   # §PRO9
                                                             recent_eq=live["recent_eq"],         # §3.1
                                                             recent_session_eq=live["recent_session_eq"],
                                                             db=db, pace_zones=zones,  # §PRO9/§3.1 — elapsed
                                                             # weeks anchor the caps on ACTUALS, not plan
                                                             today_trimp=today_trimp,  # §PRO20b
                                                             today_run=today_run,      # §LRH-2
                                                             blocked=av_blocked,       # §AV — away days
                                                             prev_tail=live["prev_tail"],   # §REST
                                                             race=race_,                    # §RACE
                                                             day_series=day_series,         # §WKMEAN
                                                             block_km_cap=(block_km_ or (None, None))[0],   # §BLOCK
                                                             block_km_ref=(block_km_ or (None, None))[1])
        if gen:
            live["ctl"], live["atl"], live["started"] = ec, ea, True
        live["consec_hard"], live["last_nondown"] = ch, ln   # §PRO6 carry across phases
        live["recent_longs"], live["recent_eq"] = rl, req    # §PRO9/§3.1 carry across phases
        live["prev_tail"] = pt                               # §REST — same, the run-day seam
        if rsq:
            live["recent_session_eq"] = rsq                  # §PRO17 — same, at session grain
        blk = {"start": phase_start.isoformat(), "weeks": weeks_, "end_ctl": round(ec, 1), "end_atl": round(ea, 1),
               "clipped_by_acwr": any(w.get("clipped") for w in weeks_)}
        comps = _phase_builds(weeks_)                 # §T2 — what this phase builds (from the tags)
        if comps:
            blk["builds"] = comps
        return blk, ec

    # re-base is the conservative pure-easy block — always caution, never ridden (skipped in assertive)
    rb, _rb_end = _gen_phase("rebase", block_start, shape, None)

    plan = {
        "ok": True,
        "generated_at": _now_iso(),
        # §PRO14 — which engine built this artifact. Compared at serve time against the running
        # ENGINE_VERSION so the view can say "regenerate to re-read" instead of silently showing
        # numbers from code that is no longer deployed.
        "engine_version": ENGINE_VERSION,
        # §FT5 — present only on a cold-started plan: WHAT seeded the state (the runner can see the
        # engine's assumptions; each seed is replaced by measurement as data lands). None otherwise.
        **({"cold_start": cold} if cold else {}),
        # §PRO20 — say which day the load state was seeded from, and how many missing snapshot days
        # had to be bridged by measurement. A saved plan then carries its own provenance instead of
        # leaving "what was this built from?" answerable only by forensics on `plans.inputs`.
        "shape": {"effective_vo2max": vo2, "ctl": ctl0, "atl": atl0,
                  **({"seed": seed_meta} if seed_meta else {})},
        "pace_zones": {k: f"{fmt_pace(v)}/km" for k, v in zones.items()},
        "rebase": {**rb, "full_len": len(REBASE_SHAPE)},
        # §PRO3 — which regime drove this plan + why (auto-flips, so it's surfaced, never silent)
        "regime": {"mode": regime, "reason": regime_reason},
        # §PRO5 — self-calibrating shape-response: how my measured fitness tracks the projection + the
        # resulting assertive ride cap (full 1.25 when on track, eased when the athlete's falling behind)
        "shape_response": {**resp, "ride_cap": ride_cap},
        # §PRO10 — the progressive-overload floor on the assertive ceiling. Surfaced, never silent:
        # the drawn trajectory now COMPOUNDS instead of equilibrating, and that assumes continued
        # clean absorption — the acute brakes (hard peak ACWR, ramp cap, forced deloads) still bound
        # every week, and the live regen re-anchors on reality each Monday.
        "prog": ({"ramp": PROG_RAMP,
                  "note": "building weeks progress ≥{:.0%}/wk over the last realised non-down load "
                          "(soft-cap floor; hard caps still bind) — assumes continued clean "
                          "absorption, re-anchored on your actuals at every regen".format(PROG_RAMP)}
                 if regime == "assertive" else None),
        "tune_ups": [{"label": o["label"], "date": o["date"], "type": o["type"],
                      "priority": o["priority"]} for o in tune_ups],
        "note": ("Easy pace ~%s/km — if your easy runs are habitually faster than this they're "
                 "really threshold effort; the re-base runs slower to build the aerobic "
                 "base. (See the Effort-discipline panel for how your actual easy runs measure up.)"
                 % fmt_pace(zones["easy_top"])),
        "adjustment": ({"note": adj["note"], **adj["directive"], "clamp": adj.get("clamp"),
                        "medical": adj["directive"].get("medical_flag", False)}
                       if adj else None),
    }

    if anchor:
        from datetime import timedelta
        # §6q — periodize the whole A-race CHAIN toward the FINAL peak (single race ≡ the old single-A
        # path: same base/build/peak/taper keys + week counts). Each later race adds a bridge/peak/taper
        # segment; generate_plan WALKS the resulting phase list, chaining the live CTL seed segment-to-
        # segment with the past frozen (§6f E), so the multi-peak road is one continuous, diff-able plan.
        # §TAPERLEN (SH-53) — the athlete's taper length; automatic (None) keeps the 3-or-2 rule.
        # The re-base clamp above stays on the automatic taper: the choice moves weeks between the
        # Peak and the Taper only, so it can never change what the runway leaves the re-base.
        taper_pref = _parse_taper_weeks(_resolve_setting(db, SETTINGS_BY_KEY["taper_weeks"])[0])
        phases, total_weeks = periodize_chain(today, road, rebase_weeks=rebase_weeks_n,   # §ROAD
                                              block_start=block_start, taper_pref=taper_pref)
        _kept = _taper_kept(prior_plan, phases, today)   # a taper already under way keeps its split
        if _kept:
            phases, total_weeks = periodize_chain(today, road, rebase_weeks=rebase_weeks_n, block_start=block_start,
                                                  taper_pref=taper_pref, taper_keep=_kept)
        plan["mode"] = "race"
        plan["objective"] = {"label": anchor["label"], "date": anchor["date"],
                             "type": anchor.get("type"),   # §6s — needed to match the race-day activity
                             "target": anchor.get("target"), "priority": anchor.get("priority"),
                             "weeks_away": total_weeks}
        plan["phases"] = phases
        plan["chain"] = [{"label": c["label"], "date": c["date"], "type": c.get("type"),
                          "role": c["role"]} for c in chain]   # §6q multi-A surface (1 entry = single-A)

        # §6f Step B/C/D/E — generate each phase on the calendar, past frozen, today-onward chained off
        # the live seed. `zones` activates the polarized quality model (§6f C/D); each block holds the
        # ACWR ceiling regardless of intensity. A bridge (post-race re-build) reuses the Build shaper.
        SHAPERS = {"base": base_shape, "build": build_shape, "bridge": build_shape,
                   "peak": peak_shape, "taper": taper_shape}
        cur_start = block_start + timedelta(weeks=rebase_weeks_n)
        # §6f — `.get(...) or ["km"]`: a week carried verbatim from a plan saved before 0.59.0 has no `intent_km` key
        cur_km = ((rb["weeks"][-1].get("intent_km") or rb["weeks"][-1]["km"]) if rb["weeks"]
                  else REBASE_SHAPE[-1]["km"])
        proj_end_ctl = rb["end_ctl"]
        # §PRO7b — race fitness = the PEAK CTL carried INTO the taper (end of the last building/peak
        # phase), realized on race day through the taper's FRESHNESS — not the depressed taper-bottom CTL.
        # The taper trades a little chronic load for a lot of freshness; reading the trough treated the
        # taper as pure detraining and hid the build's payoff. This is what feasibility/finish-time use.
        peak_ctl = rb["end_ctl"]
        race_proj = {}   # §6q — projected end-CTL at each race (end of its taper), for the surfaces
        pre_taper_km = cur_km   # §CHAIN2 — the last building/peak block's chained volume, held across
        #                          a taper (and then a recovery) so recovery_shape's fractions key off
        #                          the PRE-taper peak, never the taper's own shrunk cur_km
        # §BLOCK — each chain segment's peak training week as laid or run, so the segment after it is
        # laid under BLOCK_PEAK_STEP over it. The re-base belongs to segment 0.
        seg_peak = {0: _block_peak_km(db, rb["weeks"], today) or 0.0}
        for _pi, ph in enumerate(phases):
            kind, key, n_wk = ph["kind"], ph["key"], ph["weeks"]
            if kind == "rebase" or n_wk <= 0:
                continue   # the re-base block is already generated above as `rb`
            # §ROT — a Build/Bridge counts its quality weeks on from the Peak that follows it in the same
            # segment (every Peak week is a quality week), so the rotation runs across the hand-over.
            _nx = phases[_pi + 1] if _pi + 1 < len(phases) else None
            _q_after = _nx["weeks"] if (_nx and _nx["kind"] == "peak") else 0
            if kind not in ("taper", "recovery"):
                pre_taper_km = cur_km   # §CHAIN2 — refreshed on every building/peak/bridge phase;
                #                          left untouched through a taper and the recovery after it
            # §T2 — the Davis component periodization rides the ASSERTIVE regime only (earned, like
            # every other assertive lever); caution keeps the legacy shapes byte-identical. Taper is
            # regime-agnostic (freshening is freshening).
            # §TT — the taper's sharpening touch runs at the RACE'S pace: marathon → the marathon
            # zone (rehearsed all build; lighter per-km damage — a taper is no place for the block's
            # first threshold reps); everything else keeps the threshold touch it always had. Applies
            # per segment in a §PER1 chain, so a marathon→10k double sharpens each taper differently.
            # Regime-agnostic like the taper itself ⇒ deliberately NOT caution-byte-identical: the
            # zone contradicted the session's own label, and both regimes deserve the true race pace.
            sh = (SHAPERS[kind](n_wk, cur_km,
                                race_zone=("marathon" if (ph.get("type") or "").lower() == "marathon"
                                           else "threshold")) if kind == "taper"
                  # §CHAIN2 — recovery isn't in SHAPERS: it's laid off the PRE-taper peak, not cur_km
                  # (which the taper just shrank), and keyed on the race just run, not the race ahead.
                  else recovery_shape(n_wk, pre_taper_km, ph.get("after_type")) if kind == "recovery"
                  else SHAPERS[kind](n_wk, cur_km, davis=(regime == "assertive"),
                                     **({"q_after": _q_after} if kind in ("build", "bridge") else {})))
            # §LRDIST — each week knows the race its segment builds toward (`_lrdist_race_type`: the next
            # taper, and any later race with no cycle of its own; a recovery builds toward the race after
            # it). Stamped only for a race with its own long-run limit, so a marathon road, and a shorter
            # race whose build runs on into a marathon, carry no new key and stay byte-identical.
            _rt = _lrdist_race_type(phases, _pi)
            if _rt in LONG_RUN_MAX_BY_RACE:
                for _w in sh:
                    _w["race_type"] = _rt
            _replay_pulled_deloads(sh, cur_start, prior_all, today)   # §PULL — lived pulls first
            # §C (0.59.0) — "this deload isn't owed". The shape has laid its positional down weeks;
            # the governor judges the ONE that contains today (its block has fully elapsed, so
            # `absorbed_frac` is a measurement), publishes the read on the week, and — only when every
            # gate holds and the decision is on the record — demotes it to a level week: the
            # trajectory's own volume, governor-capped like any week, quality kept off.
            for _i, _w in enumerate(sh):
                if _w.get("role") != "down":
                    continue
                _mon = cur_start + timedelta(weeks=_i)
                if not (_mon <= today <= _mon + timedelta(days=6)):
                    _w["deload"] = {"positional": True, "judged": False}
                    continue
                _w["deload"] = _deload_read(db, sh, _i, cur_start, today, prior_plan, ctl0, atl0,
                                            ride_cap, permission)
                if _w["deload"].get("retired"):
                    _w.update(role="build", km=(_w.get("km_level") or _w["km"]),
                              intent="Level week — the deload is not owed (the block was not absorbed)")
            # (§6h CTL-responsive floor removed 2026-06-30 — it was a dormant follower: the re-base decay
            # kept it below its activation band in real plans, and the §PRO assertive ride is the proper
            # fitness-tracker now. Caution is a clean conservative ramp; assertive rides the ceiling.)
            # (§FORM1 2026-08-18 — the §6e earned volume lift and 6th-run advance are gone with the
            # banked-streak machinery: volume responsiveness is §PRO5's ride, frequency spreads are
            # §PRO9's. Nothing is unlocked by adherence bookkeeping.)
            # §RACE — a taper ends ON its race, so that block lays the race itself. The pace is the
            # race's own zone (§TT's mapping: a marathon is run at MP, everything shorter at
            # threshold), and the distance is the standard one — both known before the lay, unlike
            # `feasibility`'s projected finish time, which is computed from the finished plan.
            # A `custom`-distance race lays no race session: RACE_KM has no distance for it, and
            # inventing one would prescribe a day the athlete never agreed to. The type selector
            # offers 5k/10k/half/marathon/custom and defaults to marathon, so this is a choice the
            # athlete made, not a silent gap — but it IS why a custom A-race still draws whatever the
            # distributor puts on race day, and det/race-session uses exactly that as its race-less
            # control. Giving `custom` a distance field is the fix if it ever needs one.
            _race = (_race_spec(str(ph["date"])[:10], ph.get("type"), zones,
                                ph.get("race") or "Race day")
                     if kind == "taper" and ph.get("date") else None)
            # §TT2 — TUNE-UPS ARE LAID WHERE THEY FALL. `select_chain` deliberately keeps B/C races
            # OUT of the chain, so no phase is ever periodized toward one — that is the whole point of
            # a tune-up, and it stays true here. What was missing is the other half: since §6q they
            # have been selected, reported and never laid, so the athlete read a legend line ("Tune-ups
            # before the peak: …") for a day the plan quietly filled with something else. The A-race
            # machinery already does the work — _place_race replaces the day, charges the real load,
            # and the week's projection is re-rolled with it in — so a tune-up only has to REACH it.
            _span_end = cur_start + timedelta(weeks=n_wk) - timedelta(days=1)
            _tus = []
            for _o in tune_ups:
                _od = str(_o["date"])[:10]
                if not (cur_start <= _date(_od) <= _span_end):
                    continue
                _ts = _race_spec(_od, _o.get("type"), zones, _o.get("label") or "Tune-up",
                                 tune_up=True)
                if _ts:
                    _tus.append(_ts)
            _seg = _phase_segment(key)
            _prev_peak = seg_peak.get(_seg - 1) if _seg >= 1 else None
            block, end_ctl = _gen_phase(key, cur_start, sh, zones, regime, ride_cap, soft_floor,
                                        race_=(([_race] if _race else []) + _tus + _recent_races) or None,
                                        block_km_=((_prev_peak * (1 + BLOCK_PEAK_STEP), _prev_peak)
                                                   if _prev_peak else None))   # §BLOCK
            plan[key] = block
            _pk = _block_peak_km(db, block["weeks"], today)
            if _pk:
                seg_peak[_seg] = max(seg_peak.get(_seg, 0.0), _pk)
            cur_start = cur_start + timedelta(weeks=n_wk)
            # §PRO4 — chain the next phase off the volume this phase actually REACHED. In caution that's
            # the shape's intent_km (the fixed ramp it followed); in ASSERTIVE the weeks rode the ceiling
            # FAR above intent_km, so chain off the realised peak instead — otherwise the taper (which
            # scales TAPER_TOP..BOTTOM × `cur_km`) would shrink from the tiny fixed-ramp number and crash
            # CTL into the race. Realised chaining makes the taper a true cut-back from the real peak.
            if block["weeks"]:
                if regime == "assertive":
                    nd = [w["km"] for w in block["weeks"] if not _is_down(w)]
                    cur_km = max(nd) if nd else cur_km
                else:
                    # §6f — a week carried verbatim from a plan saved before 0.59.0 has no `intent_km` key
                    cur_km = block["weeks"][-1].get("intent_km") or block["weeks"][-1]["km"]
            proj_end_ctl = end_ctl
            if kind == "taper":
                race_proj[key] = peak_ctl  # §PRO7b — the fitness carried INTO this taper (not its trough)
            else:
                peak_ctl = end_ctl         # building/peak phases raise the carried race fitness

        # §6f Step E / §PRO7b — feasibility re-reads the engine's REAL projected race fitness — the PEAK
        # CTL carried into the final taper (chained through every segment under the ceiling), realized on
        # race day through the taper's freshness — not the generic growth estimate, and not the taper trough.
        # §FT1 — plus the other two state axes Model A reads: the projected race-day LADDER (the longest
        # long the laid plan itself puts within the trailing window of race day — the plan and the
        # prediction are one object) and the per-runner shrinkage correction from the race corpus.
        # §FT2 — and Model B's speed side: v₀ = the MEASURED corpus-scale eVO₂ (truth-anchored every
        # regen — never last regen's projection), projected through the laid weeks' TRIMPs to race
        # day; the +4/+8-week curve points keep training at the build's peak weekly load. Falls back
        # to the frozen effective value only when the corpus is empty (fresh/synthetic db).
        _, _, long_now = _ft_state_at(db, today.isoformat())   # §FT6 — the ladder already behind me
        ft_corr_base, ft_sigma, ft_n, ft_tilt = _ft_correction(db)
        v0, v_ceil, v_resp, v_asof = _ft_speed_state(db)
        # §FT9 — how old the anchor is, in the same window the ladder axis already uses
        v0_age = (today - _date(v_asof)).days if v_asof else None
        disp_a = _ft_dispersion(db)

        # §CHAIN3 — feasibility() re-read for ONE race in the chain. The per-runner axes above (the
        # correction's un-transferred base, the speed anchor, the ladder-at-today, the dispersion)
        # are corpus-wide and computed ONCE; only the race-specific inputs (its own long-run ladder
        # reading, its own weekly-TRIMP runway to its own date, its own distance's correction
        # transfer) are re-derived per race. The anchor's call below is byte-identical to before
        # §CHAIN3 — same formula, just factored so a second race can reuse it.
        def _ft_for(race, race_peak_ctl, weeks_away):
            race_long = _ft_plan_race_long(plan, race.get("date"))
            # §33e — carry the correction onto THIS race's distance. Neutral (byte-identical) when the
            # corpus is the same distance as the objective, which is the established path.
            ft_corr = _ft_transfer_correction(ft_corr_base, ft_tilt, (race.get("type") or "").lower())
            vo2_star, vo2_curve = None, None
            if v0:
                wk_trimps = _ft_plan_weekly_trimps(plan, today, race.get("date"))
                ext = max(wk_trimps, default=0.0)  # "+n weeks" = keep training at the peak laid load
                vo2_star = _ft_project_evo2(v0, wk_trimps, v_ceil, v_resp)
                vo2_curve = {n: _ft_project_evo2(v0, wk_trimps + [ext] * n, v_ceil, v_resp)
                             for n in (0, 4, 8)}
            return feasibility(race, ctl0, vo2, weeks_away, projected_ctl=race_peak_ctl,
                               race_long_km=race_long, correction=ft_corr,
                               projected_vo2max=vo2_star, vo2_curve=vo2_curve,
                               band_inputs={"sigma_race": ft_sigma, "n_races": ft_n,
                                            "v0": v0, "long_km_now": long_now,
                                            "v0_age_days": v0_age, "v0_as_of": v_asof,
                                            "disp_a": disp_a})

        plan["feasibility"] = _ft_for(anchor, peak_ctl, total_weeks)
        # §6q/§PRO7b — annotate each chain race with its own projected race fitness (the PEAK CTL carried
        # into that race's taper). Map by the segment's taper KEY (chain index i → "taper"/"taper{i}"),
        # not the human label, since two races can share a label. §ROAD — the keys count the road's
        # races, so a race already run on this road shifts the races ahead by `n_lived`.
        for i, c in enumerate(plan["chain"]):
            tk = "taper" if i + n_lived == 0 else f"taper{i + n_lived}"
            if tk in race_proj:
                c["proj_ctl"] = round(race_proj[tk], 1)
                # #2 — a per-race feasibility verdict on each chain segment, so a multi-A build surfaces
                # WHERE each race lands (not just the final peak). Same feasibility() as the final anchor,
                # re-read on that race's own runway + its projected race fitness (peak into the taper).
                # §CHAIN3 — a multi-A chain also carries the full finish-time band per race (feasibility()
                # runs once per race — `full` serves both the verdict string and, when there is more than
                # one race to choose between, the finish_time the drift/plan-header race selector reads).
                full = _ft_for(c, race_proj[tk], weeks_until(c["date"], today))
                c["feasibility"] = full["verdict"]
                if len(plan["chain"]) > 1:
                    c["finish_time"] = full.get("finish_time")
                    c["feasibility_note"] = full.get("note")   # the write-up the header shows when selected
                    c["weeks_away"] = weeks_until(c["date"], today)
        # §PER1 — drop any prescribed session dated strictly AFTER a race within that race's own
        # Monday-week (the race-week-inclusive span means the final taper week now spans race day; we
        # don't prescribe training in the days between the race and that Sunday). Display-only: the CTL
        # projection already ran during generation, so trimming these tail sessions doesn't re-seed it.
        _trim_post_race(plan, road, block_start)   # §ROAD — a lived race's week stays trimmed too
    else:  # §6b maintenance fallback — no objective: hold fitness, ACWR centred, no taper
        plan["mode"] = "maintenance"
        plan["objective"] = None
        plan["phases"] = [{"phase": "Re-base (Phase 0)", "weeks": rebase_weeks_n},
                          {"phase": "Maintenance — hold", "weeks": 0}]
        plan["feasibility"] = {
            "verdict": "maintain", "projected_ctl": None,
            "note": ("No objective set — the plan holds fitness with an easy aerobic base "
                     "(ACWR centred, no taper). Add a race and the engine re-periodizes "
                     "the road ahead toward it."),
        }
    # §CARD3 — last read-model pass, both branches: every fully-lived week's header states what
    # actually happened (sessions stay the as-lived prescription; evidence kept in intent_*).
    _card_truth_elapsed(plan, db, today)
    return plan


def _adj_directive(adj):
    """The clamped directive out of a stored `adjustment` block (which may be {note,directive,clamp}
    or the bare directive), or None."""
    if not adj:
        return None
    return adj.get("directive") if isinstance(adj, dict) and "directive" in adj else adj


def _adj_fingerprint(d):
    """What materially defines an adjustment for change-detection: its load multiplier, medical flag,
    window and easy-only force. (Summary/situation prose is cosmetic — not part of the fingerprint.)"""
    if not d:
        return None
    try:
        m = round(float(d.get("volume_multiplier", 1.0)), 2)
    except (TypeError, ValueError):
        m = 1.0
    return (m, bool(d.get("medical_flag")), d.get("scope_days"), bool(d.get("easy_only")))


def _adj_summary(d):
    """A short human label for an adjustment directive ('none', '×0.6 14d', '×0 medical 28d')."""
    if not d:
        return "none"
    m = d.get("volume_multiplier", 1.0)
    bits = [f"×{m:g}"]
    if d.get("medical_flag"):
        bits.append("medical")
    if d.get("scope_days"):
        bits.append(f"{d['scope_days']}d")
    return " ".join(bits)


def diff_plans(old, new):
    """Summarize how a regeneration changed the road ahead (§6b — so the athlete sees it)."""
    if not old:
        return {"first": True, "summary": "First plan generated."}
    changes = []
    oo, no = old.get("objective") or {}, new.get("objective") or {}
    if (oo.get("label"), oo.get("date")) != (no.get("label"), no.get("date")):
        a = f"{oo.get('label')} ({oo.get('date')})" if oo else "maintenance"
        b = f"{no.get('label')} ({no.get('date')})" if no else "maintenance"
        changes.append(f"Anchor: {a} → {b}")
    # §PRO3 — a training-regime flip (caution↔assertive) is a material change in posture; surface it so
    # the auto-gate is never silent. (Pre-§PRO3 plans have no `regime` → no phantom flip on first re-plan.)
    om, nm = (old.get("regime") or {}).get("mode"), (new.get("regime") or {}).get("mode")
    if om and nm and om != nm:
        changes.append(f"Regime: {om} → {nm} ({(new.get('regime') or {}).get('reason', '')})")
    # §6q — key phases by their stable `key` (unique per chain segment), not the display name, so a
    # re-labelled race or two same-label races don't read as phantom structural changes. (Pre-§6q
    # saved plans have no key → fall back to the name; one transitional diff, then stable.)
    op = {(p.get("key") or p["phase"]): p for p in old.get("phases", [])}
    npz = {(p.get("key") or p["phase"]): p for p in new.get("phases", [])}
    for k in sorted(set(op) | set(npz)):
        ow, nw = (op.get(k) or {}).get("weeks", 0), (npz.get(k) or {}).get("weeks", 0)
        if ow != nw:
            name = (npz.get(k) or op.get(k))["phase"]
            changes.append(f"{name}: {ow}w → {nw}w")
    if oo.get("weeks_away") != no.get("weeks_away"):
        wa = lambda v: f"{v}w" if v is not None else "no race"
        changes.append(f"Runway: {wa(oo.get('weeks_away'))} → {wa(no.get('weeks_away'))}")
    # §H5 — the diff above is purely STRUCTURAL (objective, phase week-counts, runway). A re-plan can
    # change the LOAD PROFILE — per-week volume, an applied/cleared adjustment — while leaving that
    # structure identical (the §6e earned lift, the §PRO assertive ride, the §6e frequency advance, and a §6c
    # ease/medical hold all do exactly this). Without a load fingerprint those re-plans falsely report
    # "No change". Compare peak weekly intent_km per phase (over NON-frozen weeks, so a frozen carry
    # isn't read as a phantom change) and the active adjustment, and surface what actually moved.
    def _peak(plan, key, field):
        wks = [w for w in (plan.get(key) or {}).get("weeks", []) if not w.get("frozen")]
        vals = [w.get(field) for w in wks if w.get(field) is not None]
        return max(vals) if vals else None
    for k in sorted(set(op) | set(npz)):
        name = (npz.get(k) or op.get(k))["phase"]
        a, b = _peak(old, k, "intent_km"), _peak(new, k, "intent_km")
        if a is not None and b is not None and abs(a - b) >= 1:
            changes.append(f"{name} volume: {a:g} → {b:g} km/wk")
        # §6e frequency advance changes RUNS at constant volume — invisible to the km fingerprint above.
        ra, rb = _peak(old, k, "runs"), _peak(new, k, "runs")
        if ra is not None and rb is not None and ra != rb:
            changes.append(f"{name}: {ra:g} → {rb:g} runs/wk")
    oa, na = _adj_directive(old.get("adjustment")), _adj_directive(new.get("adjustment"))
    if _adj_fingerprint(oa) != _adj_fingerprint(na):
        changes.append(f"Adjustment: {_adj_summary(oa)} → {_adj_summary(na)}")
    # No-op re-plan (the plan already matched the request — e.g. a priority set to what it already was,
    # or a re-generate with nothing new): say so plainly, so it doesn't read as "the athlete's action failed".
    return {"first": False, "changes": changes or ["The plan already matched — your objectives and priorities are unchanged."],
            "summary": (f"{len(changes)} change(s) to the road ahead"
                        if changes else "No change — the plan was already up to date")}


def plan_baseline(db):
    """A throwaway plan for *today* under the CURRENT state — captured BEFORE a triggering
    change (add/remove objective, apply/clear adjustment) so the diff can isolate that change.
    Comparing two plans both computed for today makes pure calendar drift (runway 25→24w, a
    phase shrinking as the race nears) cancel out, instead of masquerading as 'changes the athlete
    made'. Returns the plan dict or None if it can't be built."""
    p = generate_plan(db)
    return p if p.get("ok") else None


AV_HORIZON_DAYS = 400   # §AV — expansion bound: an availability range never yields more dates than
#                         this past today (a typo'd year can't inflate the blocked set)


def _av_blocked_dates(db, today):
    """§AV — the active away-day set as ISO dates, from the Monday of `today`'s week onward (the
    straddling week keeps its blocked days visible until the week closes, so an elapsed away day
    still anchors the week's re-laid layout for display/matching), horizon-bounded. Read by
    generate_plan so the plan stays a pure function of its inputs. Returns a (possibly empty) set."""
    from datetime import timedelta
    monday = today - timedelta(days=today.weekday())
    rows = db.execute(
        "SELECT date_from, date_to FROM availability WHERE active=1 AND date_to >= ?",
        (monday.isoformat(),)).fetchall()
    out, horizon = set(), today + timedelta(days=AV_HORIZON_DAYS)
    for r in rows:
        try:
            d, end = _date(r["date_from"]), min(_date(r["date_to"]), horizon)
        except (ValueError, TypeError):
            continue                                   # malformed row can't poison the plan
        d = max(d, monday)
        while d <= end:
            out.add(d.isoformat())
            d += timedelta(days=1)
    return out


def active_adjustment(db, today):
    """The current clamped adjustment still in its window (most recent active), or None. Read by
    generate_plan so the plan stays a pure function of (today, shape, objectives, adjustments).
    §H3 — a MEDICAL hold dominates and ignores the calendar window: its load reduction (full rest)
    stays in force open-ended until cleared, matching the open-ended gate (so the plan can't resume
    prescribing load after the 28-day window while the gate still reads halt)."""
    row = db.execute(
        "SELECT note, directive FROM adjustments "
        "WHERE active=1 AND medical=1 ORDER BY id DESC LIMIT 1").fetchone() or db.execute(
        "SELECT note, directive FROM adjustments "
        "WHERE active=1 AND applies_until >= ? ORDER BY id DESC LIMIT 1", (today,)
    ).fetchone()
    if not row:
        return None
    try:
        directive = json.loads(row["directive"])
    except (ValueError, TypeError):
        return None
    return {"note": row["note"], "directive": directive, "clamp": directive.get("clamp")}


def active_medical_halt(db):
    """§H3 — is a medical hold (a flagged exertional symptom) currently in force? A medical hold lives
    on its own DOMINANT track (`medical=1`): it ignores the calendar window (persists across days until
    explicitly cleared, never expiring back to green) AND is not deactivated by a later routine
    adjustment (see `_save_adjustment`) — so it's strictly 'until cleared', not 'until superseded'.
    Read by today_readiness to keep the gate red, and by active_adjustment to keep the load at rest."""
    return db.execute(
        "SELECT 1 FROM adjustments WHERE active=1 AND medical=1 LIMIT 1").fetchone() is not None


def _plan_all_weeks(plan):
    """Every generated week across EVERY phase block of a plan, pk-tagged with its phase key, in
    calendar order (re-base first, then the phases walk — chain segments included via their own
    keys). THE single reader for 'the plan's weeks': the assertive regime skips the re-base, so
    any rebase-only read silently drops the whole road — the 2026-07-04 family of bugs (the log
    overlay, the readiness tile's phantom 'No active plan', the explainer's empty week list)."""
    weeks = [{**w, "pk": "rebase"} for w in (plan.get("rebase") or {}).get("weeks", [])]
    keyed = False
    for ph in plan.get("phases", []):
        key = ph.get("key")
        if key and key != "rebase":
            weeks += [{**w, "pk": key} for w in (plan.get(key) or {}).get("weeks", [])]
            keyed = True
    if not keyed:   # LEGACY saved plan (pre-§6q phases carry no keys): the classic single-A blocks.
        # Matters because prior_plan rows feed DECISIONS (§PRO5's measured-vs-projected ride reads
        # proj_ctl off them): a stale-format row must not silently blind the response right after
        # an upgrade.
        for key in ("base", "build", "peak", "taper"):
            weeks += [{**w, "pk": key} for w in (plan.get(key) or {}).get("weeks", [])]
    return weeks


def _monday(d):
    from datetime import timedelta
    return d - timedelta(days=d.weekday())
