# Sparing Horse — Self-Hoster's Manual

How to run Sparing Horse and how to read what it tells you. The feature list and the public-vs-private
capability matrix are in the [README](README.md); this is the longer how-to behind it.

> **Not medical advice.** Sparing Horse is a training tool, not a medical device. Its readiness gate flags
> stop-the-run / cardiac-type symptoms and tells you to see a doctor — always do. Train at your own risk.

> **Engine under active development.** The plan engine's heuristics, levers and outputs are still evolving
> and can change between versions. Use its plans as an informed starting point, not a fixed prescription.

---

## Contents

1. [The mental model](#1-the-mental-model)
2. [Setup](#2-setup)
3. [First run — the five-minute checklist](#3-first-run--the-five-minute-checklist)
4. [Getting your data in](#4-getting-your-data-in)
5. [Setting objectives](#5-setting-objectives)
6. [Reading the dashboard, panel by panel](#6-reading-the-dashboard-panel-by-panel)
7. [Deterministic decisions](#7-deterministic-decisions)
8. [Sending the plan to a Suunto watch (optional)](#8-sending-the-plan-to-a-suunto-watch-optional)
9. [Sending the plan to a COROS watch (optional)](#9-sending-the-plan-to-a-coros-watch-optional)
10. [Cadence playlists (optional)](#10-cadence-playlists-optional)
11. [Day-to-day and week-to-week](#11-day-to-day-and-week-to-week)
12. [Easing, medical holds and adjustments](#12-easing-medical-holds-and-adjustments)
13. [The privacy model](#13-the-privacy-model)
14. [Settings and secrets](#14-settings-and-secrets)
15. [Backing up your data](#15-backing-up-your-data)
16. [Troubleshooting](#16-troubleshooting)
17. [Glossary](#17-glossary)

---

## 1. The mental model

Sparing Horse does **not** generate a static plan from a template. It is a *function of your data*: every
night (and on demand) it re-reads your current shape and your objectives and re-derives the **entire road
ahead** — past weeks frozen exactly as you lived them, future weeks re-periodized. Three ideas to hold:

- **It starts from where you are.** Pace zones come from your VO₂max, load from your TRIMP history, the
  re-base block from your recent training. Nothing is assumed.
- **The road moves in both directions.** Run well and earn fitness, and the plan expands to use it. Run
  poorly or miss sessions, and it eases toward a goal you can still reach. Every regeneration can be
  compared with the last.
- **A plan is the road *ahead*.** Weeks you have already lived are carried verbatim and shown locked
  (🔒) for as long as they are part of the current block — but when a block ends and the road
  re-anchors, the plan starts from the new block and those older weeks are no longer in it. Nothing
  is lost: every plan ever generated is kept, and the parts of the app that judge you against what
  was prescribed (the effort monitor) read from that whole history, not
  from the road currently on screen. The plan document answers "where am I going", not "where have
  I been" — the drift scorecard and the prediction ledger answer that.
- **Safety is a governed ceiling, and the governed number is not the one on the card.** Every planned
  week is sized against a **1.25** ceiling, and that bound is never broken. The ratio the governor
  decides on is shape-neutral: the week's mean acute load over its mean chronic load, with the chronic
  denominator floored at low CTL. The last-day sample lands on the long run and carries an offset that
  is placement, not stress. The **ACWR shown on a week card is that last-day sample**, so it reads
  higher, and on a hard building week it can print above 1.30 while the governed number sits at 1.25.
  Both numbers are published: the card shows the reading, and each week also carries the governor's
  own decision variable beside it. The in-week *peak* is bounded at **1.30**, except on the assertive
  build once the biomechanical governors have a baseline, where the damage-axis bounds (no session's
  equivalent km may jump past its step, no week's past the weekly ceiling) replace the per-day ratio
  as the acute brake: injuries are biomechanical rather than physiological, and the per-day ratio was
  measuring where in the week we sampled as much as what was run. Further brakes engage regardless
  (long-run-jump cap, tissue limiter, chronic-growth cap). The plan follows your *measured* form;
  nothing is unlocked by adherence bookkeeping.

You operate it by keeping your data synced and your objectives current. The engine does the rest.
Every plan number and readiness decision comes from deterministic rules over your local data.

> **What you inherit if you are not the author.** Most of the numbers in the engine are the sport's
> published consensus (Daniels' pace zones, the acute:chronic band, the 10 % long-run rule, the 80/20
> polarized floor, the 3:1 mesocycle) and they travel to any runner. About twenty of them do not: they
> were fitted to the author's own corpus — a 52-year-old late starter rebuilding from detrained, 4.7
> years of data and four marathons — and they are, in rough order of how much they matter to you, the
> biomechanical damage weights, the low-load ACWR floor, the easy-day ladder, the phase ramps, and the
> whole finish-time model. The governors among them **fail safe**: each is a ceiling that only ever
> *reduces* load, so being wrong for you makes your plan too cautious, and you can see that on the page.
> The finish-time projection does not fail safe in that sense. It is a claim about *your* race day fitted
> to someone else's races, which is why it always ships with an uncertainty band that widens when it has
> little to go on. Treat the band, not the time, as the output.

---

## 2. Setup

### Prerequisites

- **Runalyze Premium** + a **Personal API token** — generate at `runalyze.com/settings/personal-api`.
  Sparing Horse reads your activities and Runalyze's computed shape/effort metrics; it does not replace
  Runalyze, it builds on it.

You can supply both **in the app's Settings window** (recommended — see [§14](#14-settings-and-secrets)); no
file editing is required for day-to-day use.

### Run locally

    pip install -r requirements.txt
    cp .env.example .env          # optional; you can also set the token in Settings later
    python3 SparingHorse.py       # serves http://127.0.0.1:8770

### Run with Docker (the public/private split)

> The operator's page — the trust model, what must never be reachable, proxy examples, upgrade,
> backup, restore and rollback — is [`DEPLOY.md`](DEPLOY.md).

`docker compose` runs the **same image three times**:

    mkdir -p data secrets backups && cp .env.example .env
    docker compose up -d --build

| Service | Port | Role |
|---|---|---|
| `sparinghorse` | 8770 | Full read/write, holds the tokens, runs the nightly sync. **Keep it private**: behind a reverse proxy, Cloudflare Access, or a VPN. |
| `sparinghorse-public` | 8771 | `SH_READONLY=1`, **no tokens**, an always-open read-only showcase over the same `./data` database. |
| `sparinghorse-demo` | 8770 | `SH_DEMO=1`, the full console over a synthetic athlete on its own volume, restored hourly. Optional. |

**Why separate containers and not one with a toggle?** The public container has no token and a
query-only DB connection, so it cannot sync or write. The split is the security boundary;
see [§13](#13-the-privacy-model).

### Install it as an app (PWA)

Sparing Horse is a Progressive Web App. In any modern browser, open your instance and choose **Install**
(desktop Chrome/Edge: the install icon in the address bar) or **Add to Home Screen** (mobile) — you get a
standalone window with an icon and no browser chrome, and an offline app shell so the UI still loads
with no connection (empty tiles until you are back online; the service worker caches only the shell, never
your data or the API). Nothing to build or sideload; it works on the private, public and demo instances,
and the installed app opens on `/today`. On iOS the home-screen icon is lower-fidelity (Safari does not
render the SVG app icon); cosmetic only.

---

## 3. First run — the five-minute checklist

On a fresh database the private console first asks for a **passphrase** (12+ characters) — nothing else is
served until one exists; `SH_PASSPHRASE` in the environment sets it without the page. Then the dashboard
shows a three-step guided card. In order:

1. **Connect Runalyze.** Open **Settings → Connections & keys** and paste your Personal API token. (It is
   stored in a private-only secrets store, never the shared DB — see [§14](#14-settings-and-secrets).)
2. **Pull your history.** Hit **Sync now**, then **Backfill all** once to load your full activity history.
   The first backfill can take a minute or two depending on how many years you have.
3. **Add your first race.** Open the **Objectives** panel and add a goal race (label, date, type, target,
   priority A). With no objective the engine runs in *maintenance* mode — it holds fitness with an easy
   aerobic base and no taper.

The card removes itself once all three are done.

---

## 4. Getting your data in

- **Sync now** pulls recent activities plus today's shape snapshot. **Backfill all** walks your whole
  history (run it once at setup; after that, the nightly sync keeps you current).
- **Nightly auto-sync** runs at `SH_SYNC_AT` (default `22:00` in `SH_TZ`). Disable with `SH_SCHEDULE=0`.
- **Watch-recorded health metrics.** Each sync also pulls your daily **HRV (sleeping RMSSD)**, **body weight**
  and **resting HR** from Runalyze into the health-markers charts (a routine sync grabs the last ~60 days; a
  **Backfill all** pulls the full history). These are private (stripped on the public box) and chart against
  your own long-horizon baseline — useful precisely when a watch's short rolling baseline has re-anchored to
  a depressed period. Lab values (triglycerides, cholesterol, etc.) are entered manually and kept local.
- **Duplicates.** If the same activity lands twice (e.g. a re-upload), a banner appears with a link to the
  duplicate. Duplicates are excluded from the de-duplicated model that drives CTL/ATL, so they never
  inflate your fitness.
- **Delete / ignore an activity.** Each activity row has a 🗑 action. Deleting removes the *local* copy only
  (it does not touch Runalyze). A re-sync will **not** silently re-import a row you deleted unless it is
  re-fetched in a backfill window — the app tells you the consequence before you confirm any destructive
  action.

> **Reconstruction vs. snapshot.** CTL/ATL are reconstructed locally from your *running* TRIMP, and also
> arrive as a daily *snapshot* from Runalyze (which includes all sports). The two can differ by a point or
> two at the seam; that is expected (different scopes, different t0). Non-running load (a tennis
> match, a bike ride) reaches the plan via the Runalyze snapshot, not via the local running reconstruction.

---

## 5. Setting objectives

Objectives have a **priority**:

- **A** — a goal race. The engine periodizes a full Re-base → Base → Build → Peak → Taper toward it.
- **B / C** — tune-up races. They appear as *tune-ups* before the peak; they do not get their own build.

Adding the same race twice — the same date, type and name — is refused; edit or remove the existing
row instead of adding it again.

### One A-race

The standard case: one continuous build whose **final taper week lands on race day** (the calendar is exact
— a race that is not a whole number of weeks out still tapers onto the correct day, not a few days short).

### Moving a race

Race dates change. Edit the date **in place** in the race calendar (**Edit races** in the Plan heading) — the plan re-periodizes onto the new
day and the race keeps everything attached to it: its founding road, its **prediction ledger**, and (once
run) its result. Do *not* add the new date and remove the old one; that is two races, not a moved one, and
the engine will treat it as a goal change. A race can move by up to 45 days and still be recognised as the
same race — beyond that it is a different one, which is what keeps next year's edition of an annual from
inheriting this year's history. A race that has already been run or removed cannot be moved.

### The gun time and the countdown

The objective bar at the top of the console shows a **live countdown** to the race it names —
"74 days, 3 hours, 12 minutes, 20 seconds", ticking every second, following whichever race is selected in the
Races tile. Each race optionally carries a **gun time** (the local start time, `HH:MM`), settable on
the add form or edited in place in the race calendar (**Edit races**), next to the date. The countdown targets that
moment; with no gun time set it counts to midnight of race day. Setting or clearing the gun time is
display-only — the engine periodizes to the *day*, so no re-plan runs — and a race that has already
been run takes no edits: its start is a matter of record. Each race can also carry a **time zone** for its gun time (an IANA name such as
`Europe/Madrid`, on the add form or in **Edit races**). The countdown then targets the gun time in the race's
zone, whatever zone you view it from, and adds "(gun HH:MM Zone)" when that zone differs from your device's.
With no race zone it uses the zone chosen in Settings (private and demo pages), and then your device's clock.
The gun time and the race's zone are public (organizer-published info, like the date), so the countdown ticks
on the public page too; the zone chosen in Settings is not published.

### Removing a race

The remove control asks first. Once confirmed the race comes off the calendar and the plan re-anchors
around the races that remain (maintenance when none are left). For 24 hours the race stays listed under
the calendar with a **put back** control: it restores the same row — its id, its founding road and its
prediction ledger — and re-plans; after that, add it again as a new race. A race that has been run cannot
be removed or put back; its result is a matter of record.

### Several A-races (a chain)

Set two or more A-races and the engine **chains** them into one continuous build: an intermediate peak and
taper for the earlier race, a re-build *bridge* back up, then the peak and taper for the next. Each race's
**role** is decided by how far apart they are:

- **Goal** — the final peak; gets the full peak + taper.
- **Co-equal** — far enough from the next race to hold a real (short) peak of its own.
- **Tune-up (subordinate)** — too close to recover from a full peak, so it gets a one-week sharpen instead.

The **A | B | C** selector and the Races tile in the Plan section let you see and steer this. If you set two
A-races impossibly close, the engine clamps the phases so they can't overrun a race date.

After an earlier race in the chain, the engine first lays a **recovery block** — easy running only,
climbing back from a fraction of the pre-taper peak, sized by the race just run (3 weeks for a
marathon, 2 for a half, 1 for a 10k or 5k). What comes after recovery depends on how much runway is
left before the next taper: with at least eight weeks free, the engine builds a full second
Base → Build → Peak cycle toward the next race; with less, it falls back to the old short re-build
bridge straight into a peak and taper.

A race you have run keeps its phases on the road. Once it is behind you, its base, build, peak and taper
stay on the weeks you ran them, and the recovery after it starts the next Monday.

Each block after the first builds on the one before it, by a limited step: the **block step**. No
week of a block is laid more than 15 % over the biggest training week of the block before it. Weeks
you have run count what you ran; weeks ahead count what is laid; a race never counts. Before the earlier
race is run, the step reads that block's planned peak. Once you have run it, the step reads the weeks
as you ran them. 15 % is the middle of the 10–20 % rise from one marathon cycle to the next that
John Davis gives in *Marathon Excellence for Everyone*. The first block of the plan has no block before
it, so the step starts with the second. When your own weekly limit (Settings, Most km a week) is lower,
that one holds instead.

The Races tile lists each race with its own projected finish range. By default the objective bar, the
plan header, the projected finish and the drift view describe the **next race still ahead** — the
engine's own anchor is the last race in the chain, but the one you are training for comes first.
Click any race in the tile (or focus it and press Enter or Space) to read them for that race instead; the choice is remembered in your
browser and carries across visits, until the chain changes and it no longer names a race that's
still in it, when the view returns to the next race ahead.

### After the race — the lifecycle

Once a race date passes, the engine settles it on the next re-plan (or the next look at the
objectives card): it finds the race-day run, marks the objective **done**, and records the result —
finish time and whether your target fell, or the distance you reached on a DNF. If no race-day run
syncs within a few days, the objective **lapses** instead. Settled races move to a **Past races**
strip under the objectives card (private console only — results are personal), and the drift
scorecard keeps reckoning the race for ~12 weeks. The plan itself never trains toward a past date.

### The race-day plan

Each race can carry a plan for the day itself: stages, fuel, notes, whatever you want in front of you at the start.
It is text you write; it does not change the training plan, and saving it never re-plans.

- **Write it.** In the race list, each upcoming race has a **Race-day plan** button (with a tick when the race
  already has one). It opens an editor with Save, Cancel and Open page. The limit is 20,000 characters.
- **Markup.** `#`, `##` and `###` headings, `-` or `*` lists, pipe tables (a `|---|` row marks the header row) and
  `**bold**`. Nothing else is read: no links and no HTML. The text is escaped before any markup is applied.
- **Confirm and undo.** Saving empty text over a plan asks for confirmation first. After a save that replaced or
  cleared a plan, an **Undo** button puts the previous text back, until you reload the page.
- **Read it.** The plan has its own page, `/race`, laid out for a phone: the race, its date, gun time and zone,
  the days to go, the plan, and when it was last saved. `/race?id=<race id>` picks a race; without an id it shows
  the first upcoming race that has a plan. The objective bar links to it when the race it shows has one, and the
  Today page adds a "Race-day plan" line when the next race with a plan is 21 days away or less.
- **After the race.** Only an upcoming race can be edited; the text stays readable afterwards. Through the API,
  `POST /api/objectives/<id>/raceday` with `{"text": ...}` sets it, and null or blank text clears it.

### Target times

Enter a target like `3:30` (marathon/half, `H:MM`) or `21:00` (5k/10k, `MM:SS`), or just `finish`. The
feasibility verdict separates **finish healthy** (realistic off a rebuild) from a **time target** that the
runway's chronic load will not support, and it re-reads this every block as real fitness returns.

### The finish projection

For a marathon the engine also predicts a finish time. **The prediction is a range, not a number** — an
80 % band, headlined as such, with the median underneath as the trend signal. A bare bold time would
claim a precision that does not exist, so the interface does not print one.

The strip answers *what the block buys you*:

```
Projected marathon finish 3:35:10–4:33:05
  off today's shape: 4:28:10  →  by race day: 4:02:45   · the build buys 25 min
```

- **off today's shape** — the same model run at your *current* measured state: today's speed, today's
  chronic load, the longest long run behind you.
- **by race day** — the same model at the state the laid plan projects you into.
- **the build buys** — the difference, named in both directions. A taper-only runway reads
  *"this runway costs 6 min"*; a flat one reads *"holds today's shape"*.
- Hovering shows the **what-if** the strip used to lead with: if the race were later, on the same
  training, +4 and +8 weeks. That prices a *later race date*, not your timeline — which is why it is a
  footnote now and not the headline.

Both axes move. Projected fitness comes from the plan's own chronic load and the long-run ladder it
builds; projected speed is your measured aerobic profile carried forward through the laid weeks. Both
are re-anchored on what you have run at every regeneration, so the projection cannot drift
away from reality — a fast or slow responder bends the curve, but neither can wander off it.

**How wide the band is, and why.** Three things widen it: how variably you have raced before, how few
races the engine has to calibrate on, and how far away the race is. The horizon part is *measured* from
your own history — how far the projection has strayed over 2, 4, 8, 19 weeks — not assumed, and
it grows slowly, because fitness is mean-reverting: week 20 adds far less uncertainty than week 2 did.
The band narrows as races land and as race day approaches.

**When it will not answer.** A prediction saved by an older version of the engine is labelled
*"saved by an earlier engine — regenerate to re-read"* rather than presented as current: plans are
versioned artifacts, and updating the app does not rewrite them. And if your most recent
measured running is older than about eight weeks, the *"off today's shape"* line is withheld entirely,
because a value from before a layoff is not a description of today. Run, and it re-anchors on its own.

**It keeps score.** Every prediction is recorded, and once you race, settled against the result: whether
the outcome fell inside the band, and a proper log score for how well-placed it was. The drift page
plots the whole ledger, so the projection's own track record stays visible.

---

## 6. Reading the dashboard, panel by panel

> The dashboard runs in this order: the objective, today's readiness, the latest run, the plan, the training-load
> trackers and the rest. Every analytics panel below is collapsed until you open it (remembered per device). `/today` is the one-screen daily surface: the
> readiness verdict, today's session, the check-in and one line saying why this session; the installed app
> opens there. On wide screens a rail at the left lists the sections. The theme button in the header
> switches between Daylight and Charcoal; without a saved choice the system setting decides.

### Current shape
VO₂max, **CTL** (chronic load ≈ your fitness, a slow ~42-day average), **ATL** (acute load ≈ recent fatigue,
a fast ~7-day average), and **ACWR** (ATL ÷ CTL — how hard recent load is relative to your base). ACWR near
1.0 is balanced. The plan *sizes* every week against **1.25**, but it does so on a shape-neutral
reading of the ratio, not the one printed here: this tile and the week cards show the raw end-of-week
sample, which lands on the long-run day and reads high by roughly a sixth. A card above 1.30 is
therefore normal on a building week and does not mean a ceiling was broken — the governed number is
published beside it if you want to check.

### The plan
The Plan section reads top to bottom as a dashboard:

- **Banners** first, when they apply: a stale plan, what changed since the last plan, and any active
  adjustment.
- **Edit races** (a button in the section heading; **Races** on the public box, which edits nothing) opens
  the race calendar: the rows, dates, gun times and priorities, remove and put back, past races, and the
  add form. A first-run plan with no race offers an "add a race" button that opens the same drawer.
- **Three tiles.** *This week* shows km and runs, the dates, the week-end CTL, a mini bar for each day
  Monday to Sunday (height by km; easy, quality or long; a rest day is a stub), the week's intent, and a
  link that opens the week day by day. *What holds this week* names the limit that held the week with its
  bar, numbers, a short source credit and basis badge, then the other limits compact; each opens its own
  row in the week pane. *Races* lists each race with its date, weeks to go and goal, its finish-time range
  on one time axis shared by all races (median and goal marked), and the race-day CTL and verdict.
  **Why this range, and the source** opens a full-width panel below the three tiles, headed by the race
  name, with a **Hide ↑** button; the tiles keep their heights. From 980 px the panel has two columns: the
  verdict, the "if the race were later" runway, the staleness marks and the "Now" line on the left, and
  where the finish-time range comes from (Daniels; a fit on the calibration athlete's four marathons; 8
  races in 10 should land inside the range) on the right. With a chain of races the tile is also the race
  selector.
- **The road** is one bar per week of the whole plan, height by km. Colour is the week's phase, the same
  hue as the band below. A solid bar is a week already run, a pale bar a week planned; the week holding
  today is split (the run part solid, the rest pale) once it has run kilometres. Down, taper, recovery and
  race weeks have no shade of their own: their shorter bar shows them. The week shown in the pane has a
  2 px outline. The legend reads "colour = phase (band below) · run · planned · shown below". Every
  layer of the road (flags, bars, band, today marker) is one column grid, one column per week with the same
  gap, so each phase segment of the band spans exactly the bars of its weeks. Race and tune-up flags sit
  above the bars, each at the race's own day inside its week's column, with a 1 px dashed line down to the
  axis (lighter for a tune-up). The phase band (Re-base → Base → Build → Peak → Taper, plus any chain
  recovery, bridge and second-cycle phases) sits below, with the first and last dates. The "▲ today" marker
  sits at today's day inside the current week, with a short line rising from its point to the base of the
  bars; its label is beside it, to the right in the road's first half and to the left in the second. A bar
  picks the week the pane shows.
- **The week pane** shows the picked week as This week, Lived week or Planned week, with ‹ › steppers, the
  phase line (weeks, start and end CTL and ATL, total km, and what the sessions build, with its source),
  and the week card. The days sit on top at full width, in two columns from 980 px (Monday to Thursday
  left, Friday to Sunday right; lived weeks and the re-base week too). The limits below are a grid of
  cards: 3 columns from 980 px, 2 from 640 px, 1 on phones. A card shows its name, tag, bar, sentence, and
  on its bottom line the basis badge and the source link. Opening a source puts it full width under the
  card's row, the other cards keep their height, and from 980 px its body has two columns (This week, What
  it is and The rule on the left; the sources, How the app uses it and the Caveat on the right). One source
  is open at a time: opening a card closes any other open card (its source, its "Hide the source" link and
  its highlight), and clicking the open card closes it. The open card has an accent border and a faint accent
  tint; the tile's limit link opens exactly that card. The pane's
  title names the week, so there is no week-number gutter. Each week shows planned km, run count, the projected
  end-of-week ACWR badge, and, once lived, what you actually ran.
- **The strip** at the bottom holds the posture, a button as wide as the strip (Assertive build or
  Conservative, with the reason; open it for its source, which opens as wide as the strip too), the pace chips with **Where these come from** (Daniels; Davis on LT1; the plan's pace
  note), and the "Plan rebuilt" stamp.

Watch for:

- **Regime badge (conservative / assertive)** — the strip shows which posture it's in, with the reason.
  *Assertive* is the normal posture: the plan follows your measured form toward the objective, riding
  the ACWR load ceiling under the full set of injury brakes. *Conservative* is the **post-illness**
  posture (a Re-base plus a gentle fixed ramp), and it engages only on **body evidence** — a medical
  hold, or a stop-symptom check-in within the last 56 days; it lifts by itself once that window is
  clean. How last week compared to its prescription is *not* a body signal: a travel week, a skipped
  run, a week lived differently never demotes the plan. In the assertive regime a
  week can be flagged **`long-run held (+10%)`** (the long-run-jump cap), **`long run kept`** (the week
  underway was over-run on its easy days and the long run kept the distance a whole week would give it,
  so the sheet runs over the bar; only the load ceilings can shorten it) or **`fast load eased`** (the
  biomechanical brake trimming a fast-load spike to easy). After a long healthy *break*, the plan
  restarts from a small conservative dose and ramps from there by measurement — no gate, just a floor.
- **`clipped to fit ACWR`** — the safety ceiling held that week's plan by moving a run or, when no move fits,
  trimming its volume. Expected on aggressive weeks.
- **`run moved`** — a day went over the load ceiling, so its run moved unchanged to a later free day. The badge's
  explanation names every source day. Long runs, threshold runs and races stay on their days; run spacing,
  consecutive-day limits and check-in windows still hold.
- **Component chips + the "builds" line** — every quality session carries a small chip naming which of the
  four fitness components it chiefly builds (**VO₂max**, **SSmax/LT2**, **economy**, **resilience** — hover
  a chip for the science), and the week pane's phase line sums what the phase is *for*, derived from the sessions
  themselves. On the **assertive** regime the quality mix is periodized by component: a short VO₂ touch
  appears already in Base (develop it early, it is cheap to hold later; the touch is small so it fits the
  biomechanical budget of a volume rebuild), the mid-week interval session then keeps its full
  size in a *maintenance role* through Build and Peak (it never grows, but shrinking it lowers the whole
  week's safe load, so it stays). Every other quality week in Build and Peak the week also carries a
  **threshold run**: a continuous block at threshold pace, cut out of the freshest easy day (Thursday on
  most layouts) with ten easy minutes before it and easy running after. It replaces that day's easy
  running at the same training load, so the rest of the week does not change, and its length is what
  the polarized floor of easy running allows (about 25 minutes on a 75 km week). The last quality week
  before the taper does not carry it. On a 10 km or 5 km plan the weeks without that run carry **cruise
  intervals** on the same day instead: 8-minute repetitions at threshold pace with 2-minute easy jogs,
  inside the same easy run and at the same training load. Their long run stays easy. The conservative
  regime lays cruise intervals in every 10 km and 5 km quality week.
  On a half-marathon plan the long-run segment finishes at **half-marathon pace, by pace**. It grows week
  over week at constant speed, capped at the smaller of 10 % of the week's planned kilometres, converted
  to minutes at that pace, and 35 minutes. On a marathon plan the marathon-pace segment **grows week over
  week at constant speed** (longer, not faster) and Peak pivots to resilience: the long fast run is the
  workout. With a Manual LTHR set, the marathon finish runs by heart rate: the first 5 minutes no faster
  than marathon pace, then up to 98 % of your LTHR, with the pace free. The plan's distance for that finish
  is still worked out at marathon pace, so you may finish a little short of the card's kilometres while
  running every minute. The heart-rate-led finish stays marathon-only.
  The conservative regime otherwise keeps its gentler classic mix; only the tags show. An eased or
  fatigue-capped session loses its chip: a session that no longer happens builds nothing.

**A deload that is not owed.** The plan lays a down week every fourth week to absorb the
block before it. If the block was not run (a work trip, a cold) that deload is not owed,
and the week card says so: the block's km against its bar, the load ratio, fatigue against fitness,
and whether you checked in fresh. All four must hold, and the last is the one that matters: the
engine cannot tell a busy week from an ill one, only you can, so a check-in saying legs good and
sleep fine within the last two days is required and silence keeps the deload. When the numbers say
it is not owed the card offers **retire it** or **keep it**; retiring makes the week a *level* week —
the volume the block was carrying, still under every cap, with no quality session added. Your
answer is recorded once and stands. The engine will decide on its own only after its own ledger
shows ten 28-day forecasts that under-predicted your fitness by 20 % or more.

**Two numbers for a week.** A week has an *intent bar* (what the ramp asked for) and a
*sheet* (the sessions you read). They agree within a few percent on a normal week; where they do
not, the card prints both — a race week's sheet includes the race, and a week already lived keeps
the bar it was laid with. The adherence figures read the sheet; the governors read the bar.

**The taper's touch.** In the last weeks before a marathon the plan lays a "Race-pace touch": short
reps at marathon pace, the pace every long run has rehearsed. It is structured, not hard — the
sharpening is in the freshness. Shorter races sharpen with a short tempo at threshold.

**The limit rows.** Each week card lists the limits the regime runs, one row each, the one that held the
week first. A row has the limit's name, a tag ("holds the week", "ran over" or "exempt in the peak"), a bar
of what the week laid against the ceiling, a plain sentence with that week's own numbers, and a basis
badge. The limits are the load ratio, the long-run step, the long-run limit, impact load for the week, impact load for a single
run, weeks near the ceiling, and fitness gain per week, plus your weekly limit when you have set one (see Settings)
or, in a chain's later blocks, the block step when it is the lower of the two.
Your weekly limit and the block step are named as holding a week only when they did; it is never shown as the nearest limit. When training already done takes a week past the fitness-gain limit, the row reads "ran over": that limit does not cut the days ahead to take the extra back. If none binds, the card says no limit binds this
week. The badge says where the ceiling comes from: **Literature** (published science or an established
coaching convention), **Fitted to one runner** (measured on the calibration athlete's history; a starting
point for anyone else), **Structural** (a definition or a window, not a safety threshold) or **Your setting** (a
number you chose in Settings).

**Why, and the source.** The button on each row opens a panel: This week, What it is, The rule, Where the
number comes from (named citations with what they found), How the app uses it, Caveat, and what the basis
means. For the long-run step the source is Frandsen et al. 2025 (British Journal of Sports Medicine
59(17):1203-1210), which followed 5,200 runners and found that a single run more than 10 % longer than the
longest run of the previous 30 days raised the rate of overuse injury. The load ratio cites Gabbett 2016,
Impellizzeri et al. 2020 on its conceptual problems, and Frandsen et al. 2025, who found no link with
injury in runners. Fitness gain per week cites Friel and Couzens; impact load cites Davis and the fitted
replay of the calibration athlete's 1,078 runs. Weeks near the ceiling follows the 3:1 periodisation
convention and has no named source yet. It is a read, not a probability: the app never prints an injury
percentage, because one runner's history cannot calibrate one. The long-run limit is an absolute ceiling on any single run and follows the race the week builds toward: for a
marathon (also a custom race and weeks with no race) 35 km or 3 h 30 min at the run's own planned pace, whichever
comes first; for a half marathon 26 km or 2 h 30 min; for a 10 km 22 km or 2 h; for a 5 km 20 km or 1 h 45 min.
The marathon limit holds in the assertive plan only; the shorter races' limits hold in both plans. The marathon
sources are Fokkema et al. 2020 and Knopp et al. 2024 (no further gain from a longest run past about 35 km) and
Hunter et al. 2019 (slower running puts more steps into each kilometre); the 3 h 30 min is a judgement inside the
coaching range, since no study separates time on feet from distance. The half marathon's 26 km follows Fokkema et
al. 2020, who followed 556 half-marathoners: a longest run over 21 km went with a finish about 4 minutes faster
than one of 15 to 21 km, with no more injuries; that band is open-ended, so 26 km is a judgement above the 21 km
line. Its 2 h 30 min is Daniels' cap on any long run (150 minutes or 25 % of the week, whichever is less). We
found no study that measured the 10 km or the 5 km; those limits are judgements set on the generous side. Only the
marathon's 35 km rests on observational studies. A shorter race's weeks keep the marathon's limit when a later
marathon has no build of its own (a few weeks between the races). In the assertive plan the kilometres the limit
holds back stay on the week's easy runs, so the week's load does not change, and the week card shows a "long run
at its limit" badge. The conservative plan holds the long run and every easy run to a shorter race's limit and adds no run day, so what
the runs cannot carry is held back and the week shows a "runs at the long-run limit" chip with the kilometres
held. It does not size the week, so it never appears as the limit that holds it. When every run on such a
week sits at the race's time limit, none is longer than the others and the card says **"no long run this
week"**. In a race week the long-run step reads the longest *training* bout; the race distance is the goal,
not a step. The conservative regime lists only the
load ratio: its biomechanical governors are dormant there. Today carries the same binding limit under the
why-line.

### The Races tile on a chain (multi-A only)
When you chain ≥ 2 A-races, the Races tile shows each race with its **role**, date, **projected race-day CTL**, and
its own **feasibility verdict** and finish range, so you see where *each* peak lands, not just the final one. With a
single A-race the tile shows that one race.

### Plan drift / the scorecard
*The road vs. the road as it stands.* Fitness is compared at the end of yesterday. Five charts (distance, effort/TRIMP, CTL, race-outcome, and the
**prediction ledger**) compare your **founding road** (the first plan saved for this goal) to where it
stands now, plus a one-line verdict on three axes: **volume**, **fitness**, and the **race-day
projection**. On a chain, this view follows whichever race is selected in the Races tile, not always
the headline. For an earlier race of a chain, the founding road is the
first plan of the chain (the first plan that also carries the final race), so every race of one build
is compared from the same plan.

- The **prediction ledger** plots every finish prediction the engine has ever made for this goal —
  median plus the 80 % envelope — against the day it was made. Steps in the line are model upgrades or
  your shape moving; both are on the record. For an earlier race of a chain, the ledger starts with
  the chain's first plan. Once the race is run, the outcome is scored against the prediction standing
  before it (in the band or not, plus a proper log score) and
  the reckoning names the engine's call.
- The **fitness chart** carries a line about the engine rather than about you: *how far the CTL
  projection has run from what happened*, as a median over every week that has been scored,
  at the horizon it was scored at, with the number of weeks it rests on. Positive means you came out
  **fitter** than projected — the model under-predicted you. It is a reading, not a lever: nothing in
  the plan acts on it, and a test enforces that.
- For a **multi-A** build the scorecard breaks out **each peak's** founding→now projection and trend, and
  the headline names the **next peak** still ahead.
- Once a race **passes**, the scorecard stops projecting and **reckons**: the fitness you arrived with
  (your CTL the evening before, so the race's own load is not in it) vs. what the founding road had for that
  evening, and your finish vs. your goal (DNF detected). This reckoning is
  **private-only** (your finish time is more than the public "shape + plan" line shows).
  On a chain with several A races, a race you have just run stays on the card's race switch for 12 weeks,
  its button marked "run". The card opens on it while its recovery lasts, then on the race ahead; a pick you
  make on the switch or in the races strip is remembered.

### Track record
*How the engine's own forecasts have scored.* The plan drift view above compares the **current** plan
with reality — but the current plan is replaced every night, so each forecast used to be overwritten
by its successor before anyone could check it. This panel keeps them: every prediction is scored the
first time its outcome is knowable, written down, and **never rewritten** when a result looks better or worse
later. The one exception is a release that corrects *which plan* a score should have read: those rows are
settled again once, and the changelog says so.

- **Weekly fitness checkpoints.** For each completed week, the CTL the plan projected for it against
  the CTL you carried, with the *bias* called out separately from the *scatter* — a
  persistent sign (always fitter, always short) is a model error; noise around zero is just weather.
  Only forecasts made at least **28 days** before the week ended are scored: grading the plan that
  was regenerated the night before would be grading hindsight.
- **Race bands.** Each finished race is scored twice — the **final** pre-race prediction (from the last plan
  that carried the race, as its goal or on the way to a later one), and the one
  standing **eight weeks out**, which is the horizon at which a marathon forecast is still useful and
  still hard. In the band or not, and by how much.
- It appears on the **public** box too, with one difference: the public view publishes
  whether a band contained the race, never what you ran. (Publishing the prediction beside its error
  would hand the finish time back, and your results are private.)

**What else the ledger scores.** Beside the 28-day fitness checkpoint, the card shows the
bias at 7 and 14 days; **prescription adherence** (the session sheet the plan standing at a week's start
asked for, against what was run — the intent bar rides with the row); **readiness calls** (the verdict
a stored check-in implied — stop → red, heavy legs or poor sleep → amber — against that day's planned
and run km, split into green vs amber/red completion rates); and the **overrides** — weeks run at 1.5×
their intent or more with no race in them, with the week's check-in mix. Every row is written once and
never rewritten. The public box publishes the calibration and the override count, never a week's km.

### Effort discipline
*Are your easy days easy?* Graded against a *moving*, fitness-tracking easy bar — HR-led on a
derived lactate-threshold HR where that's trustworthy, otherwise your grade-adjusted pace vs an
aerobic-threshold (LT1) bar (with an HR-redline backstop either way). A 0–100 easy-discipline score plus per-run verdicts (on / hot / too
hard); each run's `anchor` names the basis it used. Prescribed quality sessions are matched to your runs
within ±2 days and excluded from the easy score, so an anticipated or postponed session isn't misread. A
**rest day is not a session**: a run you take on one isn't matched to it, it's simply held to the easy
bar — the standard it would have been given had it been prescribed. The **public** view is sanitized to a
pace-based score with no HR, no critique.

**Quality sessions get a per-rep read** where the run's detected structure (the "Read back" line) is
available: the verdict is graded on the **work reps only** — warm-up, floats and cool-down excluded —
against the prescribed zone's HR band, tagged **·reps read**. Reps shorter than ~3 minutes are judged
on **pace** vs the zone target instead: a short rep starts rested and HR peaks *into* the recovery
(the pace and HR peaks are out of phase), so a within-rep HR average would under-read every short rep
as sandbagged. Pace also stands in whenever the reps carry no HR. Without a detected structure the
whole-run average has to stand in, tagged **·rough read** (reps blend with recovery, so that verdict is
low-confidence).

**How "effort" is computed.** The app keeps the *prescription* and the *judgment* on different anchors:

- The **plan prescribes pace** (Daniels VDOT zones from your VO₂max). That is what feeds the engine — volume,
  TRIMP load, taper, the ACWR ceiling. None of the HR machinery below touches the plan numbers.
- The **monitor judges the completed run against a moving easy bar**, on whichever basis your data supports
  (the run's `anchor` field names it):
  - **Heart rate vs a derived LTHR** (`lthr`) — the primary read where a confident, *moving* lactate-threshold
    HR exists, because HR is the direct signal of how easy a run was. Two runners with the same HRmax
    can have thresholds 15+ bpm apart, and %HRmax is loosest exactly at the easy↔threshold line this score is
    about. Run zones use Friel's %LTHR grid (Z1 < 0.85 · Z2 0.85–0.89 · Z3 0.90–0.94 · Z4 0.95–0.99 · Z5 ≥
    1.00 · LTHR): an easy run averaging above the Z1/Z2 boundary reads *hot*, at/above Z4 (threshold) *too hard*.
  - **Grade-adjusted pace vs a moving LT1 bar** (`lt1_pace`) — when there's no trustworthy LTHR. LT1 (≈80 %
    of 5 k pace) is your aerobic-threshold easy ceiling and *moves* as fitness changes. An elevated HR on
    an easy-*paced* run is **not** policed (normal decoupling in a rebuild), but an
    **HR-redline backstop** keeps an easy-paced run whose HR sat at threshold+ from ever reading easy.
  - **%HRmax grid** (`hrmax`) — a last-resort read only when there's neither a confident LTHR nor a pace.

  None of this touches the plan numbers — it only grades what you already ran.

**Where the LTHR comes from.** It is estimated from runs you already did — no field test. For each recent
run of 30 minutes or more, the app reads the **best 20 minutes of heart rate** from the run's recorded
stream (Friel's field test reads the last 20 minutes of a 30-minute effort). Stretches where a wrist sensor
has locked onto your step rate (heart rate within 4 beats of your steps per minute for a minute or more) are
taken out first, because a locked trace measures your cadence, not your heart. Interval and strides days are
left out: their best window mixes reps and recoveries. From the windows at 85 % of your robust HRmax or above,
the app takes a spike-resistant high percentile, with a **confidence** flag (LTHR drifts up as fitness
returns, so only the last 120 days count). The windows are read at each sync, a few runs at a time, from
streams the app already fetches. Until three recent runs have one, the older read stands in: the whole-run
average of your sustained hard efforts (20–70 min), which **understates** LTHR when a warm-up and cool-down
dilute it. With too little data either way, a %HRmax estimate stands in, flagged *provisional*. The easy
ceiling stays pinned to the conservative (lower) Friel boundary, never a looser one. A field-tested LTHR can be
entered under **Settings → Manual LTHR** ([§14](#14-settings-and-secrets)); the 30-minute protocol is there
too, and the app only suggests the test when every readiness clearance holds.

**Pace vs HR coherence.** Because prescription and judgment are independent estimates, the app cross-checks
them: if your runs done *at* the prescribed easy pace keep landing *above* the easy HR ceiling, your easy pace
is ahead of your current aerobic fitness (classic cardiac decoupling in a rebuild); the check says so and
tells you to trust HR on easy days. It is a **diagnostic only**; it never rewrites the plan.

### Current zones
One table of your training-intent zones — easy / marathon / threshold / interval — with a **pace** window
and an **HR** band per row, both tracking your *current* fitness (private view only; it carries HR). The
two columns are independent estimators:

- **Pace** comes from your effective VO₂max via the Daniels–Gilbert oxygen-cost curve: zone paces are fixed
  fractions of vVO₂max (marathon 0.81 · threshold 0.88 · interval 0.97), and the easy bar is **LT1** ≈ 80%
  of 5k pace. As your VO₂max moves, every pace moves — the zones are never stale.
- **HR** bands are cut from the same unified zone grid the effort monitor and the activity chart band read
  (Friel %LTHR when a trustworthy LTHR exists — derived or your manual entry — else a %HRmax fallback), so
  the table can never disagree with the effort verdicts: the easy row's top *is* the monitor's easy ceiling,
  and LTHR sits at the top of the threshold band.

Because pace derives from VDOT and HR from LTHR, the columns can disagree while you rebuild (cardiac
decoupling); the Pace↔HR coherence line above tracks exactly that, and on easy days trust HR. On short
intervals the opposite caveat applies: HR lags the effort, so pace leads.

### Readiness
A daily **green / amber / red** verdict. It flags stop-the-run / cardiac-type symptoms
deterministically and, on red, halts the plan and tells you to see a doctor. The public view shows the
*verdict only* — the inputs are redacted.

Below the plan, in the **Training load** section, the **acute : chronic** tracker gauges this week's load
against your base, and the **durability** tracker watches a slower trait: **long-run aerobic decoupling** — how much your pace:HR drifts
from the first half of a long run to the second, the proxy for how well your running economy holds up over
distance. The gauge shows your median over the last six long runs (durable under 5%, high fade past 10%), and
the bar chart tracks every recent long run (≥16 km) with its distance in the tooltip — decoupling drifts with
distance, so compare like distances, and the trend word voids itself when your long-run mix changes. Durability
is **measure-first**: displayed and trended, never feeding the plan. It is HR-derived, so the card is
**private-only** and never appears on the public box.

### Aerobic efficiency
Under those two trackers, in the same Training load section, a full-width chart plots **speed per
heartbeat** — metres per minute per bpm — one point per run over the last 180 days, with a trend line. It is the least model-dependent
read the app holds: the same pace at a lower heart rate *is* the adaptation, and unlike CTL nothing
has to be inferred — it comes straight off the watch.

Only **aerobic** runs are plotted (average HR at or below the top of Z2). The filter matters: mixing an
all-out 5k with an easy hour makes the line read your training *mix* rather than your fitness.

**Temperature sits in its own panel below**, never subtracted from the efficiency figure and never
plotted against the same axis. Heat depresses efficiency, but cool-weather runs also tend to be the
most recent ones, so in any rebuild the two are confounded exactly where the trend looks most
flattering. The card publishes both series and the correlation between them **as a number**, and
corrects for nothing, because the size of that correction is not settled on one runner's data.

Efficiency is **measure-first**: shown and trended, governing no part of the plan. HR-derived, so
the card is **private-only**.

### Race blocks
Between Weekly running volume and Plan drift, this card lines up the **20 weeks before each race** on race
day: week 20 on the left, race week on the right. The race itself sits in no week, so race week is the
seven days before it. Your current block, the one leading to your upcoming A race, is the accent line.
Beside it sit your past races at the same distance: the **four most recent**, or the three most recent plus
your **personal best** when that race is older than them. A runner with fewer past races sees all of them;
with none, the card shows the current block alone.

Pick one variable at a time:

- **Weekly volume**, **training load** (the week's running TRIMP) and **longest run** count every run.
- **Fitness (CTL)** is the same 42-day load model as the Fitness & fatigue chart, read on each week's last day.
- **Easy-run heart rate**, **easy-run pace** and **easy-run efficiency** (metres per heartbeat) use only the
  week's aerobic runs: average HR at or below the top of Z2 and 4 km or more, the Aerobic efficiency
  card's own test. **Share of easy running** is the part of the week's running time spent in those runs.
- **Temperature** is context: it explains pace and heart rate, and is not something you train.

Pick a race in the row above the chart to bring its line forward and fade the others; pick it again to see
all of them evenly. **3-week average** smooths the weekly spikes. Hover the chart for every race's value in
that week, or open **Show the numbers** for the table. In the current block, the weeks still to run are
dashed and come from the plan: distance, load, longest run and fitness only, never the heart-rate lines.

The Durability card's build comparison uses the same past races, so the two cards always agree on which
races you are compared against and which one is your personal best.

Older blocks are judged on today's heart-rate zones, and heart-rate devices change over the years, so read
the heart-rate lines across years loosely. The card is **private-only**: it carries race results and
heart-rate data.

### Latest running activity + route map
The most recent **running** activity (trail and treadmill count), with a per-point trace (pace / HR / cadence
/ elevation) and a route map. The **map is private-only** (location privacy). The hub uses a separate
shape-only feed (`/api/activity/latest/shape`) whose normalized SVG points contain no coordinates, bounds,
activity ID or start/end markers. If the most recent activity is a non-run, a private note tells you so. The
card sits under Today's readiness and above the plan; on a phone the Today tab reads readiness, the latest run,
then the load cards.

**Read back** — under the metrics, the app narrates what the recorded pace profile *says you did*, in the
plan's own vocabulary: `Intervals — 12min wu @5:50 · 3× 3–4min @5:05–5:15 w/ 60–90s floats · 15min cd @6:30`,
or simply `Easy run — 45min @6:25/km · 2× strides`. Structure is detected from **contrast** (sustained pace
shifts, grade-adjusted so hills do not fake intervals), then each block is named against **your zones as of
that day**. It is a description of what happened, never a judgment, and if the signal is too noisy it says
nothing rather than guess. New runs are read at sync; older runs the first time you open them (in the
`/runs` browser too). The label is pace-based and public-safe; per-segment HR stays private.

A thin **HR-zone band** runs along the top of the chart: each section of the run is coloured by the HR zone
you were in (the same Z1–Z5 model used everywhere else — LTHR-anchored when confident, %HRmax otherwise; hover
the HR metric to see the legend and the anchor). Because the zones are Friel-LTHR, a properly easy run reads
mostly Z1 (a wide zone) with any creep into Z2+ clearly visible; that band *is* your easy-discipline read,
section by section. The per-point HR trace and the band are **private**: on the public box both the HR stream
and the zone model are stripped server-side, so the band simply doesn't render there.

---

## 7. Deterministic decisions

Every plan number and readiness verdict is computed locally from your data and inspectable rules.
All planning and check-in computation stays on your instance; no external coaching service is needed.

The controls are structured and explicit:

- **Race entry** — name, distance type, date, priority, optional goal and optional gun time in **Edit races**.
- **Competing races** — choose each race's A/B/C priority directly; the engine periodizes from those choices.
- **Plan reasoning** — the re-plan diff names what changed, each week's limit rows name what holds the week,
  and the source panels explain the rule and the evidence behind its number.
- **Readiness** — HRV, legs, sleep and the stop-symptom control feed the green/amber/red decision. A curated
  deterministic check also catches stop-the-run and cardiac-type phrases in the optional note.
- **Adjustments** — away days re-lay the week around dates you cannot run. A stop symptom creates a medical
  hold that stays in force until you explicitly clear it after medical clearance.

Session reflections remain notes against the day; they do not silently rewrite future training.

---

## 8. Sending the plan to a Suunto watch (optional)

The plan can be pushed to a connected Suunto account as **Guides**, so the next week's sessions are
on your wrist instead of on a screen at home. Entirely optional — the app is complete without it —
and **private container only**.

**Setup.** Register an OAuth app at `apizone.suunto.com` and put its three values into **Settings →
Connections & keys**: *client id*, *client secret* and *subscription key*. Then press **Connect** and
approve the OAuth prompt. Settings shows whether the account is configured and connected;
**Disconnect** forgets the user tokens and leaves the app credentials in place.

**What gets pushed.** The next **7 days** of the plan (today inclusive), one guide per planned day,
re-pushed nightly. It is idempotent: each guide carries an external id, so a re-plan updates the
existing entries rather than duplicating them, and a cleanup pass deletes the ones the re-plan
superseded — a changed session kind, a moved run, a day now in the past. The watch ends up with one
guide per planned day and nothing behind today. There is also a **push now** button for when you
have just re-planned and don't want to wait for the nightly run.

**Rebuild.** A plain push *updates* a guide, and a watch that has already synced will not re-download
an updated record — so if you deleted a guide off the wrist, updating it never brings it back.
**Rebuild** re-creates the window under fresh ids, which is the only thing that does. Use it when
guides are missing from the watch but the app says they were pushed. The same holds for a guide whose
content changed, such as a long run's finish moving to a heart-rate cap: it reaches the wrist only after
**Rebuild on watch**.

⚠ **Where the instructions appear.** A guide's countdown, pace and HR targets live on the
SuuntoPlus display, which is *a screen of its own* — on a Race S you reach it by pressing the crown
mid-exercise, and the watch never switches to it for you. The only part that arrives on whatever
screen you happen to be looking at is the short **popup at each step boundary**, so that is where
the app puts the step's essentials. If you glance down at a beep and see nothing useful, you are on
a different screen, not looking at a broken guide.

On an intervals day the rep counter shows in two places on that SuuntoPlus screen: the step title
("Work 3/10") and, above the countdown, its own small label ("3/10 left" on a work rep; a recovery
step shows "next 4/10"). The watch draws no free text on that screen at all, so the rep's pace and
HR detail still only arrives in the boundary popup at each step change.

---

## 9. Sending the plan to a COROS watch (optional)

The plan can also live on a COROS watch, as **one training plan on the COROS calendar** that the
watch syncs from the COROS app. Entirely optional — the app is complete without it — and **private
container only**.

**Setup.** There is nothing to register and no keys to paste: **Settings → Connections & keys →
Connect COROS** returns a *Sign in to COROS* link. Open it (it is COROS's own page, any browser,
the phone works), sign in, and press **I've signed in** — the app completes the exchange the next
time it checks. **Disconnect** forgets the tokens and the stored plan.

**What gets pushed.** One plan named after the app, from today to the end of the road, every
planned session as a structured workout: warm-up, work, recovery and cool-down steps with their
durations; work steps carry a pace range around the prescribed pace, the other steps a heart-rate
band from your zones, and a run of identical work/recovery pairs becomes one interval set with a
rep count. Race day follows its own priced pace. A rest day on the plan is simply a day with no
workout. The push runs nightly after the Suunto push, and **Push to COROS** runs it on demand. Only
days that changed are sent; a day the re-plan emptied is cleared, and a day you already ran is left
alone — completed workouts belong to the watch's record, not to the plan.

**Two things to know.** The COROS **app** must sync before a change reaches the wrist — open it and
let it sync. And a scheduled workout can be moved or deleted only in the COROS app or on the watch,
not from Sparing Horse; the next nightly push repairs the day from the plan side.

**Length.** A COROS plan runs 4 to 16 weeks and must end on a week with a workout, so the app fits
the road into that window, extends the plan as the road grows, and — when the 16-week ceiling comes
within a fortnight — starts the follow-on plan the Monday after. If less than four weeks of road
remain, the COROS push sits out rather than padding a plan with empty weeks.

---

## 10. Cadence playlists (optional)

Every planned session is cut into segments — warm-up, work, recovery, cool-down; a race into settle,
cruise and grind — and each segment gets a target cadence read off your own speed–cadence curves: the
recent one, and the trained one (the fittest third of your past runs), stepped up a little over the
recent line. The step defaults to 1.5 % on easy segments and 3 % on work efforts, never past your
comfort ceiling and never past what you have already done at that speed — the target is never a fixed
number like 180. A race list is one line: one target across the whole race, one list picked whole and played in rising
tempo, then split into settle, cruise and grind by distance. When the library is thin around the target,
settle runs a little under it and grind a little over it, and the music page shows the bpm range each phase
plays. Entirely optional — the app is complete without it — and **private container only**;
the public box and the demo have no music page.

**Setup.** The keys go into **Settings → Connections & keys**, beside the Suunto ones: the Spotify
app's client id and secret (a developer app you register yourself at developer.spotify.com/dashboard —
Development Mode needs a Premium account and allows up to five users), an optional last.fm API key,
and an optional ListenBrainz user token. The **Music** tab next to it takes your last.fm and
ListenBrainz usernames, the comfort ceiling and the step, shows the exact redirect URI your Spotify
app must carry — `https://<your private hostname>/api/music/spotify/callback`, or
`http://127.0.0.1:8770/api/music/spotify/callback` for a local run; Spotify refuses `localhost`
itself — and holds **Connect**. Press it and approve the Spotify prompt. last.fm needs only its key
and your username; ListenBrainz your username, and the token for its radio.

**Build** writes a private Spotify playlist named for the session; **Rebuild** replaces its tracks.
Songs come from your own listening — Spotify's saved tracks, top tracks and playlists, and last.fm's
top and loved tracks, with a ListenBrainz account adding a few songs you have never run to from the
most similar listeners there, its collaborative picks and its weekly exploration lists, refreshed every
Monday — scored for tempo by ReccoBeats (a free service reproducing the audio features Spotify
withdrew) and picked inside the entrainment window, ±1 % of the target first, widening to ±2 % only
when that band is dry. A race list follows a ramp toward the race's cadence over the weeks before it
and takes the ramp of the day it is built — rebuild it in race week. The ramp lands early when your legs
have already shown the trained cadence: when the last read-backs reached it on 3 of 5 runs (within the
same 2 % window), the target is the trained curve and the music page says so; your comfort ceiling still caps it. The **Target lift** setting on the Music page (0 to 5 spm, steps of 0.5, default 0)
adds a flat number of steps per minute to every target after the ramp and the caps; only the comfort ceiling
caps it, and the reason line under a target reads "· lift +N spm". Raise it when the lists feel slower than your
legs want. Songs on either of the two newest lists rank after every other song inside a tempo window, and each
list carries up to eight songs you have never run to when the window holds them, so consecutive lists repeat
less; a narrow tempo window with a small library still brings songs back. After the run, the read-back grades
every song by the cadence your legs held through it, from the run's original FIT file when Runalyze
holds one or the streams otherwise: a song run within 1 % of its tempo is followed. A
headset skip sets the song aside for that kind of segment, and a cadence drop of 4 spm under the song's
median for 4 seconds or more counts as a dip. Each song row on the read-back also carries **leave it
out** — "never again", given after the run while the feel is fresh — and **keep**, which pardons whatever
the run itself found too (a headset skip), so the song returns to the picker. Lap presses on the watch are
no longer read as votes: on a COROS structured workout the Lap key starts the next step, so runs from
22 October 2026 on take no press votes on any watch, and "Read again" on such a run removes any press
votes an earlier read stored. Older runs keep the votes they have. The next list is picked from these grades, so the ladder climbs from what you ran, not from
what was asked — and on a reps day a song is read over the reps only.

**Limits.** ReccoBeats does not cover every song. When it has nothing for one of your own songs, each
library refresh looks it up by name and takes the tempo of another edition with the same title, an artist
in common and a length within 5 seconds, up to 200 songs a refresh. A song still without a tempo is never picked. Spotify keeps
only your last 50 plays, so your play history is pulled when the Music page opens and again every
night. A cadence curve needs a few synced runs with cadence before it can set a target.

**The science it leans on.**

- Van Dyck E, Moens B, Buhmann J, et al. (2015). Spontaneous entrainment of running cadence to music
  tempo. Sports Medicine – Open. https://doi.org/10.1186/s40798-015-0025-9 — spontaneous entrainment
  holds only within a few per cent of the runner's own cadence (the basis of the ±1–2 % window).
- Bood RJ, Nijssen M, van der Kamp J, Roerdink M (2013). The power of auditory-motor synchronization in
  sports: enhancing running performance by coupling cadence with the right beats. PLoS ONE.
  https://doi.org/10.1371/journal.pone.0070758 — cadence-synced sound extended time to exhaustion;
  music, not the beat alone, lowered perceived effort.
- Buhmann J, Moens B, Van Dyck E, et al. (2018). Optimizing beat synchronized running to music. PLoS
  ONE. https://doi.org/10.1371/journal.pone.0208702 — tempo-matching alone does not move cadence; the
  beat's timing relative to the footfall does.
- Sellés-Pérez S, Eza-Casajús L, Fernández-Sáez J, et al. (2022). Using musical feedback increases
  stride frequency in recreational runners. International Journal of Environmental Research and Public
  Health. https://doi.org/10.3390/ijerph19073870 — six weeks of music above the preferred cadence raised
  it.
- Terry PC, Karageorghis CI, Curran ML, et al. (2020). Effects of music in exercise and sport: a
  meta-analytic review. Psychological Bulletin. https://pubmed.ncbi.nlm.nih.gov/31804098/ —
  small-to-moderate benefits on affect, perceived exertion and performance.
- Karageorghis CI, et al. (2011). Revisiting the relationship between exercise heart rate and music
  tempo preference. Research Quarterly for Exercise and Sport. https://shura.shu.ac.uk/18185/ —
  preferred music intensity rises with exercise intensity (the energy floors' direction).
- de Ruiter CJ, Verdijk PW, Werker W, et al. (2014). Stride frequency in relation to oxygen consumption
  in experienced and novice runners. European Journal of Sport Science.
  https://pubmed.ncbi.nlm.nih.gov/23581294/ — trained runners self-select about 3 % under their
  energetic optimum (why the step is small).
- van Oeveren BT, de Ruiter CJ, Beek PJ, van Dieën JH (2017). Optimal stride frequencies in running at
  different speeds. PLOS ONE. https://doi.org/10.1371/journal.pone.0184273 — the optimum rises with
  speed (why the target is a curve, not a number).
- Heiderscheit BC, Chumanov ES, Michalski MP, et al. (2011). Effects of step rate manipulation on joint
  mechanics during running. Medicine & Science in Sports & Exercise.
  https://doi.org/10.1249/MSS.0b013e3181ebedf4 — a 5–10 % higher step rate at the same speed lowers
  per-step joint loading.
- Burns GT, Zendler JM, Zernicke RF (2019). Step frequency patterns of elite ultramarathon runners
  during a 100-km road race. Journal of Applied Physiology. https://pubmed.ncbi.nlm.nih.gov/30543498/ —
  elites span roughly 155–203 spm; cadence rises with speed; "180" is not a rule.
- Davis JJ (2026). A comprehensive guide to the science of cadence for runners. Running Writings.
  https://runningwritings.com/2026/01/science-of-cadence.html — cadence is meaningless without speed; a
  runner's own curve is the reference; retrain by at most +5–10 %, on easy runs.

The ±1–2 % window, the step sizes, the energy floors and the follow window are our own
operationalisation, tuned on one athlete, not prescriptions from these authors.

---

## 11. Day-to-day and week-to-week

- **Daily:** glance at readiness before a hard session. Log nothing manually — your runs flow in from
  Runalyze on the next sync and attach themselves to the matching prescribed session.
- **Anticipating / postponing:** the engine matches a run to the nearest prescription within ±2 days, so
  running tomorrow's tempo today (or skipping today's easy and doing it tomorrow) is read correctly, not
  flagged as a missed session + a rogue extra one.
- **Weekly:** check the plan drift scorecard. "Ahead on fitness, behind on volume" tells you which lever to
  pull.
- **Regenerating mid-week:** the days still ahead keep the sessions the week laid for them, kind and
  distance. A run over its prescription is not taken back from the days that follow, and a missed day is
  not folded into them. Only the load ceiling can shorten the remainder, and the week says so when it does.
- **When you change a goal:** add/remove/re-prioritize under **Edit races** (Plan section heading) and regenerate. The drift
  baseline re-anchors to the new goal and self-heals as plans for it accrue. **Moving** a race is not a goal
  change — edit its date in place and the whole history follows it (§5, *Moving a race*).

---

## 12. Easing, medical holds and adjustments

- A **qualitative check-in** ("legs flat", "easy week, travelling") applies a *clamped* load adjustment for a
  bounded window — the engine eases volume, never raises it from a complaint.
- A **medical hold** rests the plan **open-ended** (not on the routine clamp's timer). It stays red + halt
  through its window and past it, until you **explicitly clear it** or a fresh hold replaces it. A later
  routine "feeling better" does *not* lift a medical hold — only an explicit clear does.
- Every easing is shown in the plan (an `eased` tag on affected weeks) and is diff-able against the prior
  version, so nothing changes silently.
- **Away days** (Settings → *Away / can't run*) are the third, structural lever — for when a day
  doesn't exist for training (a flight, a family day), not for when you're struggling. Declare the
  date or range and the plan **re-lays the week around it**: the displaced run slides to the nearest
  sensible day, hard sessions keep their spacing, and the long run takes the last available day. A
  heavily blocked week gets **lighter**: runs that have no legal day are shed *with their load*, never
  crammed into the days around them. Affected weeks carry an `✈ away` tag. Away days
  are **private**: they never appear on the public page in any form (an away date on a public site
  tells the world your house is empty).
  Clearing a window asks first; a cleared window stays listed for 24 hours with a **put back**
  control that restores the same window and re-lays the plan.

---

## 13. The privacy model

The private and public containers **share one `./data` DB**, so the hard rule is: **anything written to the
shared DB is readable by the public container.** Sparing Horse is built around that constraint:

- **Secrets never touch the shared DB.** Integration credentials live in a **private-only** secrets store
  (`SH_SECRETS_DB`, default `./secrets`) mounted *only* to the private container. The public box has no
  tokens.
- **The music module is private-only, where it is installed at all.** Your listening history, your
  Spotify tokens and your song ratings never reach the shared DB or the public box.
- **Sensitive endpoints are withheld server-side**, not merely hidden in the UI. On the read-only container
  the route map (GPS), blood/health markers, the per-run HR effort detail, the readiness inputs, and the
  post-race reckoning all return 403 / are sanitized — the public mirror physically cannot serve them.
- **Read-only is enforced at the connection.** The public container uses a query-only DB connection and 403s
  every mutation; it cannot sync, write or delete.

- **The public payloads are allowlists, not subtractions.** Each public resource has a named list of
  the fields it serves, plus a register of the ones withheld — so a new field is absent
  from the public box until someone classifies it, rather than present until someone notices. The
  track record is the sharpest case: the public box publishes whether a finish landed inside the band
  it was given, but never the finish time, because the prediction beside its error would hand the
  result straight back.

- **A run is public only when the page points at it.** The public box serves an individual run by
  number only for the latest run, a run the current plan or log references, or one from the last 14
  days — and with the date only, never the time of day or the title. Everything older and
  unreferenced is 404 there, so the diary cannot be read out by counting ids.
- **Dampers on every box.** Request bodies are capped at 64 KB, writes and the backup/export downloads
  are rate-limited per address, and the demo reseeds at most once every ten seconds. These are
  limits, not authentication — the private console still needs your proxy in front of it.
- **The race-day plan is private.** It is withheld from the public view; the public box redirects `/race` home and
  refuses the write. The demo shows the page but does not save a plan, because the next visitor would see it.

The decision line: *training shape + plan* can be public; *medical / location / HR detail* stays private.

---

## 14. Settings and secrets

The **Settings** window (private container only) is where you configure the app without editing files.
It has one tab per concern, each with its own **Save** that writes only the fields changed on that tab
(and any key pasted into it): **Athlete** (age, LTHR, units, the week's shape, away days),
**Connections** (Runalyze and watch credentials), **Music** (only when the optional music module is
installed: Spotify, last.fm and ListenBrainz, the matching knobs, the library) and **Console** (access,
system, links, backup and export). The blocks:

- **Console access** — how this session is signed in (the passphrase, or a proxy identity when
  `SH_TRUST_PROXY_AUTH` is on), **Change passphrase** (signs every other device out, keeps this one) and
  **Log out**. Sessions last 30 days per device. Forgotten passphrase: `python SparingHorse.py passphrase
  --reset` inside the container clears it and the first-boot page comes back; `--set` sets one from the
  terminal. Five wrong attempts lock the address for a minute, doubling up to fifteen.
- **System** — last sync, the nightly's outcome and failures in a row, the watch push, the newest backup
  and its age, and the Cloudflare Access team and audience tag the console has seen on incoming tokens
  (with whether the login bypass is on). To skip the passphrase behind Access, run
  `sh prepare_env.sh --from-container` on the host and recreate the container (DEPLOY.md §2).
- **Connections & keys** — set your **Runalyze token** and, if you want the plan on your wrist
  ([§8](#8-sending-the-plan-to-a-suunto-watch-optional)), the three **Suunto** values (client id,
  client secret, subscription key) plus the **Connect** button. They are
  written to the private-only secrets store, **encrypted at rest** (`SH_SECRET_KEY`, or a key file
  beside the store), applied live (no restart), and **write-only**: the UI shows
  whether a key is configured and whether it currently **validates** ("✓ in use · valid" / "✗ key rejected"),
  but never echoes the secret back. Each stored key also shows a short **fingerprint** (`fp a1b2c3d4`) — the first eight hex characters of its
  SHA-256. It is one-way, so it says *which* value is in the box without describing it, which is how
  you confirm a rotation landed ("configured" looks identical before and after). Check it
  against your own copy with `printf %s "$KEY" | sha256sum | cut -c1-8`. Typing into several key
  fields and saving one leaves the others' text alone.
- **Personalization** — a house link for the header widget, an optional house back-link, the timezone,
  and your age (a cold-start prior the engine uses before your runs supply the numbers). These are
  non-secret and stored in the DB.
- **Manual LTHR (bpm)** — your lactate-threshold heart rate from a field test. When set, it overrides the
  data-derived estimate everywhere the app anchors on LTHR (the effort monitor's ceilings, the HR-zone
  band, the LT1 cross-check). It **ages out**: a fresh entry (≤6 weeks) outranks the derived read, then
  decays — LTHR moves with fitness, so an old number from a fitter or less-fit you would mis-anchor your
  easy ceiling. Re-test rather than re-typing the same value (re-saving the same number does not refresh
  it). Empty = derive from your runs (the default). It also sets the cap on a long run's finish; the cap
  lapses once the value is too old to be trusted, and the finish goes back to a pace target.
- **Distance units** — `km` or `mi`. The engine plans in kilometres whatever you choose and the
  API stays metric; this changes how every distance and pace is *shown*, on every page and every box
  (the public box follows it too). Reload after saving.
- **Long run day** and **Rest days, most wanted first** — the shape of your training week. By default
  the plan rests midweek and runs long on Sunday; these two settings hand that decision to you.
  **Long run day** is a single weekday (`sat`, `wednesday`, …) and it anchors the week: hard sessions
  keep a clear day either side of it, and your easy runs are sized by how far they sit from it.
  **Rest days** is a *ranked* list, most-wanted-off first — `fri,mon,wed`. It is a ranking rather than
  a fixed set of days because your run count changes as the block builds: a six-run week leaves only
  one rest day, a four-run week leaves three. The plan takes rest days off the top of your list until
  the week has enough, so one answer covers every week. If your ranking runs out, the house layout
  fills the rest.
  Leave either empty for the default. Both apply to the **next plan you generate** — an existing plan
  keeps the shape it was built with until you regenerate.
  Two things worth knowing. Your long-run day is never spent as a rest day, so naming it in both boxes
  is harmless. And the plan will not overrule you to keep its usual spacing: if you ask to rest
  Saturday and Sunday, you get a five-day run streak, because that is what you asked for — it only
  declines to make a week *denser* than your own choice already makes it.
- **Most runs a week** — the most runs you can do in a week: `3`, `4`, `5` or `6`. Leave it empty and the
  plan chooses, from 3 in the re-base up to 5 or 6 in the build. With a number set the plan never lays
  more runs than that, and the runs you have already done this week count towards it: two runs by
  Wednesday at a limit of 3 leaves one, the long run. A race on a day the plan rested is a run too, so
  the week gives back its shortest easy run to make room for it, or, when only one easy run is left, its
  quality session (the race is that week's hard effort). The long run is never the one given back.
  Fewer runs carry less load, so expect less weekly volume than without a limit. The plan does not
  squeeze a week's volume into fewer, bigger days. With a limit set it works out your road twice, once
  without the limit, and each week at your limit is that week less the runs the limit removes: the same
  long run, the same quality sessions, easy runs no longer than that week's longest, and the removed
  runs' load left out. Your long run keeps the progression it would have without a limit. The week card
  says how much was left out: *held to your runs a week · −N km*, the days ahead a limit drops once you
  have run your number of times included. A week at your limit always keeps at least one easy run beside
  the long run, so on 3 runs a week it carries one mid-week quality session, not two. A limit of 5 or 6
  changes little: it stops the plan adding a sixth day when a week would need one. Working the plan out
  twice makes generating it take about twice as long.
- **Most km a week** — the most kilometres of training you want in any week, from `10` to `300`, in
  kilometres whatever your distance units (1 mi = 1.609 km). Leave it empty for no limit: the plan's other
  limits decide. With a number set, no week is laid longer than that. It works like the plan's other
  limits: each week gets the most load that fits under your limit and under all the others, so it only
  ever lowers a week. The runs you have already done this week count towards it, and once a week has
  reached it nothing more is laid that week. A race does not count and is never shortened. When your
  limit is what holds a week, the week's limits say so. A week with a threshold run can sit a little
  under the limit: the week is sized before the threshold run is put in, and a faster run carries the
  same load in fewer kilometres.
- **Taper length (weeks)** — how many weeks before an A-race the plan tapers, counting the race week. Leave
  it empty for the automatic rule: 3 weeks when the road to the race spans 16 weeks or more, otherwise 2.
  Set **2** or **3** to choose. A choice moves weeks between the Peak and the Taper only: the Base, the Build
  and every week already lived keep their dates. A longer taper comes out of the Peak and stops when the Peak
  has no week to give; a secondary race keeps its one-week sharpen. It applies to the next plan you generate.
  Once the first week a change would re-role has begun, the plan keeps the split it already laid for that
  race, so changing the setting in the middle of a taper does not move the weeks you are in.
- **Price of a minute** (read-only) — what one minute at each pace costs in training load (TRIMP): easy,
  long run, marathon pace, threshold and interval. The plan sizes every week in load and turns that load
  into minutes with these prices, so a price that is too low lays more running than the week's limit
  allows, and one that is too high lays less. The app starts from the table measured on Duarte's heart
  rate and refits it from your own runs of the last 12 months every 28 days, after a good nightly sync.
  **Easy** is what your easy runs cost: the load per minute of your runs near the prescribed easy pace.
  The long-run price follows easy. **Marathon pace, threshold and interval** are the heart rate you hold
  at that pace, read off your own runs and turned into load with the heart-rate law Runalyze's TRIMP
  uses, fitted to you. A price is measured only when you have runs on both sides of that pace: if you
  never hold threshold pace for 20 minutes, the threshold price stays where it is and the block says
  *not measured*. A price changes only when two refits in a row put it more than 3 % and three standard
  errors from the price in force. Plans made from the next Monday on use the change, so the week you are
  in keeps its prices; that Monday's run was laid the night before at the old price, and the rest of
  that week is re-laid at the new one.
  The block shows where each price came from (*the shipped table*, *measured on your runs* with the date
  and the number of runs, or *raised to stay above* the price beneath it), a change waiting for its
  Monday, and what the last refit measured. Nothing to set; it needs about 40 runs with heart rate
  before anything is fitted.

### The 30-minute field test (LTHR)

The canonical no-lab way to measure LTHR (Friel):

1. Warm up ~10–15 min easy.
2. Run **30 minutes all-out, alone, on flat ground** — a solo time trial, paced like a race (don't start
   too fast; a group or race situation reads ~5 bpm high).
3. Your **average HR over the final 20 minutes** is your LTHR. Enter it under **Settings → Manual LTHR**.

⚠️ **This is a near-maximal effort.** The app only *suggests* the test (a line on the effort panel) when
every clearance holds: your plan is on the assertive regime (never during a post-illness
conservative rebuild), your latest check-in is green (no stop-symptom, not heavy-legged), there is no
medical hold, and the current threshold estimate is improvable. If you have any cardiovascular
history, clear max-effort testing with your doctor first — the derived estimate needs no test at all and
self-corrects as you train. Re-test roughly every 6–8 weeks in a building block if you want to keep the
manual anchor fresh; otherwise clear the field and let the data lead.

Anything you would rather set via environment still works; see the env table in the [README](README.md).

---

## 15. Backing up your data

Everything the app knows lives in one SQLite file — but only some of it can be rebuilt. Runalyze can
re-backfill your activities and fitness history any time; what **cannot** be rebuilt is what you put
in yourself: objectives and their race outcomes, readiness check-ins, session reflections,
adjustments, manual lab markers, and the versioned plan history (which carries every prescription
ever laid — the effort monitor reads from it). Back those up.

Two downloads, both in **Settings → Backup & export** (private console only):

- **Database snapshot (.db)** — a complete, consistent copy of the database (safe to take while the
  app runs). This is the recommended backup. The private box also writes one to `./backups` after
  every successful nightly (seven kept; `SH_BACKUP_PUSH` can carry each one off the host).
  **Restore:** stop the container and run `python SparingHorse.py restore <snapshot>` (inside the
  stack: `docker compose stop sparinghorse && docker compose run --rm sparinghorse python
  SparingHorse.py restore /backups/<file> && docker compose start sparinghorse`). It refuses a file
  that is not a Sparing Horse database and keeps the previous file beside the restored one.
- **Data export (.json)** — a portable export of just the non-rebuildable tables. Restore into a
  *fresh* instance with `python SparingHorse.py import <file>` (it refuses to import over existing
  data), then **Sync** + **Backfill all** to rebuild activities from Runalyze.

API keys and tokens are **never** included in either file — they live in a separate secrets store.

---

## 16. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| "No shape snapshot — Sync first" | You haven't synced yet. Hit **Sync now**, then **Backfill all**. |
| A banner says Runalyze has sent no heart rate | Runalyze holds health data back until the account owner confirms its health-data consent on runalyze.com. Confirm it there, then **Sync now** and **Generate plan**. Meanwhile the app keeps the heart rate and TRIMP it already had, and activities that arrive without heart rate count as no load until Runalyze adds it. |
| Plan is in *maintenance* mode | No objective set. Add an A-race under **Edit races** in the Plan section heading. |
| Fitness looks inflated, a banner mentions a duplicate | A duplicate upload. Open the banner link and resolve it; the de-duplicated model already excludes it from CTL. |
| CTL from the chart ≠ the shape snapshot by a point or two | Expected seam — local running reconstruction vs. Runalyze's all-sport snapshot. Not a bug. |
| A trail run didn't reach the plan | Running-family activities (trail/treadmill) are included; check the activity's sport matches. Non-runs are excluded. |
| Public site won't sync | The public container has no token and a query-only connection. Sync from the private instance. |
| Want to verify the engine | Run `python SparingHorse.py selftest` (or `/selftest`, private only) — the deterministic battery. It runs as its own process against a database snapshot, so the rest of the site keeps working while it does. No network or paid credentials are needed. |

---

## 17. Glossary

- **CTL** — Chronic Training Load. A slow (~42-day) average of training load; the app's proxy for *fitness*.
- **ATL** — Acute Training Load. A fast (~7-day) average; the app's proxy for *fatigue*.
- **ACWR** — Acute:Chronic Workload Ratio (ATL ÷ CTL). A widely-used (and contested) training-load lever.
  The plan sizes every week against **1.25** on a shape-neutral reading of it; the number displayed is the
  raw end-of-week sample, which reads higher and may print above 1.30 without a ceiling having moved.
- **TRIMP** — TRaining IMPulse. A single number for a session's load (intensity × duration), the input to CTL/ATL.
- **VO₂max** — Aerobic ceiling, read from Runalyze; drives the prescribed pace zones (Daniels VDOT).
- **LT1** — Aerobic-threshold *pace* (≈ 80 % of 5 k pace), derived from your current fitness so it *moves* as
  you get fitter or detrain. The effort monitor's easy-pace ceiling when a trustworthy LTHR isn't available.
- **Regime (conservative / assertive)** — the plan's safety posture: *assertive* is the normal,
  form-following build; *conservative* is the post-illness rebuild, entered on body evidence only
  (a medical hold or a recent stop-symptom) and lifted once the 56-day window is clean. No manual
  override, and no adherence bookkeeping.
- **LTHR** — Lactate-Threshold Heart Rate. The HR you can hold at the aerobic/anaerobic turnpoint; anchors the
  HR zones and the effort monitor (Friel's run zones are all %LTHR). Derived from the best 20 minutes of heart
  rate in your recent continuous efforts, with a confidence flag; a %HRmax estimate stands in (provisional)
  until there's enough data.
- **HR zones (Z1–Z5)** — Friel's %LTHR run grid (Z1 < 0.85 … Z5 ≥ 1.00 · LTHR), shown as the activity-chart
  band and used by the effort monitor. Falls back to a %HRmax grid when LTHR isn't yet confident.
- **Pace↔HR coherence** — a diagnostic that checks whether your prescribed easy *pace* and your easy *HR*
  ceiling agree; flags when easy-paced runs run hot on HR (decoupling). Never alters the plan.
- **Re-base (Phase 0)** — the gentle restart block that re-establishes the easy-aerobic habit before the real build.
- **Founding road** — the first plan saved for your current goal; what the drift scorecard measures "now" against.
- **Reckoning** — the post-race settle-up: fitness you arrived with vs. projected, finish vs. goal (private only).
- **Prediction band** — the 80 % range the finish projection is quoted as. Widened by how variably you've
  raced, how few races there are to calibrate on, and how far off race day is; the horizon part is measured
  from your own history rather than assumed. The median under it is the trend signal, not a promise.
- **Prediction ledger** — the running record of every finish prediction made for a goal, and how each one
  scored once the race was run.
---

*For the change history see [CHANGELOG.md](CHANGELOG.md). For licensing and how the code was written see
[AUTHORS.md](AUTHORS.md) and the AGPL-3.0 `LICENSE`.*
