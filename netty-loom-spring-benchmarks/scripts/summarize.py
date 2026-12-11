#!/usr/bin/env python3
"""Render results/SNAPSHOT.md from the raw k6 summary exports and memory CSVs.

Reads, per target:
  <name>_low.summary.json      k6 --summary-export of the low-concurrency scenario
  <name>_high.summary.json     k6 --summary-export of the high-concurrency scenario
  <name>_secured.summary.json  k6 --summary-export of the secured high-concurrency scenario
  <name>_memory.summary.json   k6 --summary-export of the memory pass
  <name>_<scenario>.exit       k6's exit code for that run, recorded by run-all.sh
  <name>_high_load.csv         CPU samples taken during the high-concurrency run
  <name>_retained_<capture>.csv  sample-live-heap.sh's captures: preload, pool, plateau, after

Usage: summarize.py <results_dir> <vus> <java_flags> <uname> <server_cap> [env_capture]
"""
import json
import os
import statistics
import sys
from datetime import date

RESULTS_DIR = sys.argv[1]
VUS = int(sys.argv[2])
JAVA_FLAGS = sys.argv[3]
UNAME = sys.argv[4] if len(sys.argv) > 4 else "unknown"
SERVER_CAP = sys.argv[5] if len(sys.argv) > 5 else None
ENV_CAPTURE = sys.argv[6] if len(sys.argv) > 6 else None
NCORES = os.cpu_count() or 1

TARGETS = [
    ("netty-loom", "Netty-Loom (this library)"),
    ("tomcat-platform", "Tomcat, platform threads"),
    ("tomcat-virtual", "Tomcat, virtual threads"),
    ("jetty-virtual", "Jetty, virtual threads"),
]

# The secured scenario tags its steady-state requests so the per-VU logins, which all land in the
# ramp, stay out of the reading. k6 only exports a tagged sub-metric when a threshold names it.
SECURED_SCENARIO = "secured"
SECURED_SELECTOR = "{phase:work}"
# The same tolerance high-concurrency-secured.js declares (`checks: ['rate>0.99']`). Refusing on a
# single failed check would be stricter than the scenario's own gate, and -- because the flagship
# verdict needs both Tomcat targets -- would silence the comparison whenever the target designed to
# collapse under load dropped a handful of checks out of a hundred thousand. The unauthenticated
# run this clause exists to catch fails ~100% of its checks, nowhere near this line.
SECURED_MAX_CHECK_FAILURE_RATE = 0.01

# k6's exit code, recorded by run-all.sh beside each summary export. 99 means a threshold was
# crossed, which on this harness is a finding to publish (a saturated platform-thread target) and
# not a broken run; every other non-zero code means the run did not reach the end. That distinction
# has to come from outside the summary, because a run killed mid-flight still writes a complete-
# looking export whose check rate is perfect by construction -- checks are only ever evaluated on
# requests that were actually issued.
K6_THRESHOLDS_CROSSED = 99

# Observed run-to-run spread on this single-box harness. Used to stop the scripted verdicts below
# from calling a winner on a gap that is indistinguishable from noise.
NOISE_FLOOR_PCT = 11

_summary_cache = {}


def load_summary(name, scenario):
    key = (name, scenario)
    if key not in _summary_cache:
        path = os.path.join(RESULTS_DIR, f"{name}_{scenario}.summary.json")
        result = None
        if os.path.exists(path):
            with open(path) as f:
                try:
                    result = json.load(f)
                except json.JSONDecodeError:
                    result = None
        _summary_cache[key] = result
    return _summary_cache[key]


def checks_held(summary):
    """Whether the steady-state correctness checks held, to the tolerance the scenario declares."""
    checks = metric(summary, "checks")
    fails = checks.get("fails") or 0
    total = fails + (checks.get("passes") or 0)
    return not fails or fails / total <= SECURED_MAX_CHECK_FAILURE_RATE


def logins_held(summary):
    """Whether enough VUs authenticated for the plateau to be the connection count claimed.

    A VU that cannot log in does not issue steady-state requests at all, so it leaves the check rate
    untouched and `checks_held` never sees it -- the row would report a full-strength plateau that
    was really served by however many VUs got through. The scenario declares the tolerance as a
    `login_failed` threshold; this only reads whether it was crossed. An export that predates the
    metric has no thresholds to inspect and so holds, which is what keeps older results renderable.
    """
    return not any(metric(summary, "login_failed").get("thresholds", {}).values())


def exit_path(name, scenario):
    return os.path.join(RESULTS_DIR, f"{name}_{scenario}.exit")


def attempted(name, scenario):
    """Whether this scenario was run at all. Either artifact alone is enough and neither is
    sufficient on its own: a run that dies before k6 can write an export still leaves an .exit,
    and a results directory predating the gate has exports but no .exit files."""
    return load_summary(name, scenario) is not None or os.path.exists(exit_path(name, scenario))


def completed(name, scenario):
    """Whether k6 ran this scenario to the end. A missing .exit file is not proof that it did."""
    path = exit_path(name, scenario)
    if not os.path.exists(path):
        return False
    with open(path) as f:
        try:
            return int(f.read().strip()) in (0, K6_THRESHOLDS_CROSSED)
        except ValueError:
            return False


def metric(summary, mname, selector=""):
    """The named metric, or its tagged sub-metric when `selector` is given.

    No fallback to the untagged metric on a miss: the untagged one includes every VU's login
    requests, so substituting it would publish ramp traffic as the authenticated steady state.
    Missing means `n/a`.
    """
    if not summary:
        return {}
    return summary.get("metrics", {}).get(mname + selector, {})


def pick(d, *keys):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def retained_samples(name, capture):
    """sample-live-heap.sh's rows for one capture as (live bytes, virtual threads, NMT `Other` KB),
    each None when not sampled: the first two under --nmt-only, the last when NMT was off."""
    path = os.path.join(RESULTS_DIR, f"{name}_retained_{capture}.csv")
    samples = []
    if not os.path.exists(path):
        return samples
    with open(path) as f:
        next(f, None)
        for line in f:
            parts = line.strip().split(",")
            if len(parts) >= 4:
                samples.append(tuple(int(p) if p.isdigit() else None for p in parts[1:4]))
    return samples


def retained(name):
    """Memory per connection, in KB, from the memory pass's captures; each figure None when an
    input is missing."""
    plateau = [s for s in retained_samples(name, "plateau") if None not in s[:2]]
    after = [s for s in retained_samples(name, "after") if s[0] is not None]
    preload = retained_samples(name, "preload")
    pool = retained_samples(name, "pool")
    result = dict.fromkeys(("vts", "heap", "pool", "total", "per_request"))
    if not plateau:
        return result
    live = [s[0] for s in plateau]
    idle = [s[1] for s in after]
    # Jetty parks its selectors and acceptor on virtual threads, so they outlive every connection.
    vts = [s[1] - (min(idle) if idle and None not in idle else 0) for s in plateau]
    if any(vts):
        result["vts"] = (min(vts), max(vts))
    if len(set(vts)) > 1:
        fit = statistics.linear_regression(vts, live)
        intercept = fit.intercept
        result["per_request"] = fit.slope / 1024
    else:
        intercept = statistics.median(live)
    if after:
        result["heap"] = (intercept - statistics.median(s[0] for s in after)) / 1024 / VUS
    others = [s[2] for s in pool] + [s[2] for s in preload]
    if pool and preload and None not in others:
        result["pool"] = (statistics.median(s[2] for s in pool)
                          - statistics.median(s[2] for s in preload)) / VUS
    if result["heap"] is not None and result["pool"] is not None:
        result["total"] = result["heap"] + result["pool"]
    return result


def parse_cputime(s):
    """Parse `ps -o cputime` output ([DD-]HH:MM:SS[.ss] / MM:SS.ss) to seconds."""
    s = s.strip()
    if not s:
        return None
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d)
    try:
        parts = [float(p) for p in s.split(":")]
    except ValueError:
        return None
    while len(parts) < 3:
        parts.insert(0, 0.0)
    h, m, sec = parts
    return days * 86400 + h * 3600 + m * 60 + sec


def cpu_avg_cores(csv_name):
    """Average cores used over the sampling window = Δ(cumulative CPU time) / Δ(wall clock).

    Differencing first/last valid samples cancels CPU burned before the window (startup, JIT).
    """
    path = os.path.join(RESULTS_DIR, csv_name)
    if not os.path.exists(path):
        return None
    samples = []
    with open(path) as f:
        next(f, None)
        for line in f:
            parts = line.strip().split(",")
            if len(parts) >= 4 and parts[0].isdigit():
                cpu = parse_cputime(parts[3])
                if cpu is not None:
                    samples.append((int(parts[0]), cpu))
    if len(samples) < 2:
        return None
    wall = samples[-1][0] - samples[0][0]
    cpu = samples[-1][1] - samples[0][1]
    return (cpu / wall) if wall > 0 else None


def f(v, nd=1, suffix=""):
    return "n/a" if v is None else f"{v:.{nd}f}{suffix}"


def delta(before, after):
    """`after` as a signed percentage change from `before`; the column header says which direction
    is better."""
    if not before or after is None:
        return "n/a"
    change = (after - before) / before * 100
    return f"{change:+.1f}%"


def row(cells):
    return "| " + " | ".join(cells) + " |"


def machine_lines():
    """The snapshot's provenance block: `collect-env.sh`'s capture when one was named, else the
    bare `uname` the caller passed.

    Named-but-unusable is fatal rather than a silent fall back to `uname`: the caller asked for the
    capture to be this snapshot's provenance, and publishing a snapshot attributed to the wrong
    machine is the same class of defect as publishing an aborted run (#110).
    """
    if ENV_CAPTURE is None:
        return [f"- **Machine:** `{UNAME}`"]
    try:
        with open(ENV_CAPTURE) as f:
            captured = f.read().strip()
    except OSError as exc:
        sys.exit(f"summarize.py: cannot read the environment capture {ENV_CAPTURE}: {exc}")
    if not captured:
        sys.exit(f"summarize.py: the environment capture {ENV_CAPTURE} is empty")
    return captured.splitlines()


out = []
out.append("# Benchmark snapshot — Netty-Loom vs Tomcat and Jetty")
out.append("")
out.append(f"- **Date:** {date.today().isoformat()}")
out.extend(machine_lines())
out.append(f"- **JVM flags (identical for all targets):** `{JAVA_FLAGS}`")
out.append(f"- **Logical cores:** {NCORES} (client and server share this box — see CPU efficiency below)")
if SERVER_CAP:
    out.append(f"- **Tomcat connector:** `max-connections={SERVER_CAP}` on both Tomcat targets, "
               f"and `threads.max={SERVER_CAP}` on the virtual target (platform keeps the default "
               "`threads.max=200` — the thread-per-request pool under test). Raised above the connection "
               "count so Tomcat's default `max-connections=8192` accept ceiling — which "
               "`spring.threads.virtual.enabled` does not touch — isn't the confound.")
    out.append(f"- **Jetty:** `server.jetty.threads.max={SERVER_CAP}`. With virtual threads on, Boot "
               "caps the requests Jetty runs at once at this value, default 200; Jetty sets no "
               "connection cap of its own.")
out.append(f"- **High-concurrency connections (VUs):** {VUS:,}")
out.append("- **Workload:** `GET /work` → `Thread.sleep(50)` (simulated 50ms blocking DB call), and "
           "`GET /work-secured` → the same sleep behind `formLogin()`; keep-alive on, so 1 VU ≈ 1 "
           "connection, of which only some carry a request at any instant (the memory table's "
           "in-flight column).")
out.append("")
out.append("> Generated by `scripts/run-all.sh`. Raw k6 exports and memory CSVs live beside this file "
           "(git-ignored). Re-run to regenerate.")
out.append("")

# ---- Headline (derived from scenario 2 data) ----
def scenario_stats(name, scenario, selector=""):
    """Throughput and tail latency for one target's run of one scenario, or nothing when the run is
    not publishable.

    Two gates, deliberately different in scope, over an export that has to carry this scenario's
    request metric at all -- an exit code is evidence about a run, not a substitute for its
    measurements, and a `0` beside a missing or contentless export would otherwise carry the whole
    decision. *Every* scenario is gated on k6 having run to the
    end, because a run killed mid-flight divides a few hundred surviving requests by the full wall
    clock and takes its percentiles mid-ramp. The secured scenario is gated a second time, on its
    correctness checks and a non-zero steady-state request count: an unauthenticated run answers
    every request with a cheap 302, which k6 counts as a *successful* response, so error rate reads
    0.00% while throughput and p99 are pure fiction -- and it exits cleanly, so the first gate never
    sees it. That second gate stays secured-only: in scenarios 1 and 2 a failed check means the
    server returned non-200 under load, which is the finding the error-rate column exists to report,
    not a reason to suppress the row. It also covers how many VUs authenticated at all, which the
    check rate cannot: a VU that never logs in issues no steady-state requests, so it leaves every
    check passing while quietly shrinking the plateau below the connection count the row claims.
    """
    s = load_summary(name, scenario)
    reqs = metric(s, "http_reqs", selector)
    failed = metric(s, "http_req_failed", selector)
    err = pick(failed, "value", "rate")
    valid = bool(reqs) and completed(name, scenario) and (
        scenario != SECURED_SCENARIO
        or (checks_held(s) and logins_held(s) and pick(reqs, "count") != 0))
    return {
        "thr": pick(reqs, "rate") if valid else None,
        "p99": pick(metric(s, "http_req_duration", selector), "p(99)") if valid else None,
        # No `or 0`: an absent error rate is absent, not a measured zero. It was the one cell a
        # run with no export could still fill, and it filled it with the best number available.
        "err": (err * 100) if (valid and err is not None) else None,
        "err_crossed": valid and any(failed.get("thresholds", {}).values()),
        "valid": valid,
    }


def high_stats(name):
    stats = scenario_stats(name, "high")
    cores = cpu_avg_cores(f"{name}_high_load.csv")
    thr = stats["thr"]
    return stats | {
        "cores": cores,
        "per_core": (thr / cores) if (thr is not None and cores) else None,
    }


high = {name: high_stats(name) for name, _ in TARGETS}
nl, tp, tv, jv = (high[name] for name, _ in TARGETS)
VT_BASELINES = (
    ("Tomcat+VT", tv, "flipping `spring.threads.virtual.enabled=true` on Tomcat",
     "The wedge is more than a Tomcat config flag.", "enable virtual threads on Tomcat"),
    ("Jetty+VT", jv, "switching to Jetty 12 with virtual threads",
     "The wedge is more than a change of servlet container.",
     "switch to Jetty with virtual threads"),
)


def refuse_over_error_threshold(short, base):
    # Fast failures count toward k6's throughput and p99, so they cannot argue for anything.
    return (f"**Not answerable** — {short} crossed the scenario's error threshold "
            f"({base['err']:.2f}% errors), so its throughput and p99 include failed requests and "
            "recommend nothing.")


def headline_ready(stats):
    """Every number the headline states, present. One helper so the guard below and the `else`
    that names what is missing cannot drift apart."""
    return all(stats[k] is not None for k in ("thr", "p99", "err"))


if all(headline_ready(v) for v in high.values()):
    out.append("## Headline")
    out.append("")
    out.append(f"At **{VUS:,} concurrent blocking connections**:")
    out.append("")
    out.append(f"- **Throughput:** Netty-Loom {nl['thr']:,.0f} req/s vs Tomcat+VT {tv['thr']:,.0f} "
               f"vs Jetty+VT {jv['thr']:,.0f} req/s vs Tomcat-platform {tp['thr']:,.0f} req/s.")
    out.append(f"- **Tail latency (p99):** Netty-Loom {nl['p99']:,.0f} ms vs Tomcat+VT {tv['p99']:,.0f} "
               f"ms ({tv['p99'] / nl['p99']:.1f}×) vs Jetty+VT {jv['p99']:,.0f} ms "
               f"({jv['p99'] / nl['p99']:.1f}×) vs Tomcat-platform {tp['p99']:,.0f} ms "
               f"({tp['p99'] / nl['p99']:.1f}×).")
    out.append(f"- **Error rate:** Netty-Loom {nl['err']:.2f}% vs Tomcat+VT {tv['err']:.2f}% "
               f"vs Jetty+VT {jv['err']:.2f}% vs Tomcat-platform {tp['err']:.2f}%.")
    efficient = [(short, base) for short, base, *_ in VT_BASELINES if base["per_core"]]
    if nl["per_core"] and efficient:
        out.append(f"- **CPU efficiency:** Netty-Loom {nl['cores']:.1f} cores → "
                   f"{nl['per_core']:,.0f} req/s per core"
                   + "".join(f" vs {short} {base['cores']:.1f} cores → {base['per_core']:,.0f} req/s "
                             "per core" for short, base in efficient) + ".")
    out.append("")
    for short, base, change, wedge, cheaper in VT_BASELINES:
        question = f"**Does {change} close the gap?**"
        ahead = nl["p99"] < base["p99"] and nl["err"] <= base["err"]
        band = base["thr"] * NOISE_FLOOR_PCT / 100
        if ahead and nl["thr"] - base["thr"] >= band:
            out.append(f"{question} On this workload, **no** — Netty-Loom still wins on throughput, "
                       f"p99 tail, and error rate. {wedge}")
        elif ahead and abs(nl["thr"] - base["thr"]) < band:
            out.append(f"{question} On this workload, **no** — Netty-Loom still wins on p99 tail and "
                       f"error rate; throughput is too close to call ({nl['thr']:,.0f} vs "
                       f"{base['thr']:,.0f} req/s, inside the ±{NOISE_FLOOR_PCT:.0f}% noise floor). "
                       f"{wedge}")
        elif base["err_crossed"]:
            out.append(f"{question} {refuse_over_error_threshold(short, base)}")
        else:
            out.append(f"{question} On this workload {short} is competitive with Netty-Loom — read "
                       f"that honestly: the cheaper recommendation may be to {cheaper}.")
        out.append("")
    if nl["per_core"]:
        for short, base in efficient:
            question = (f"**Is the throughput edge over {short} structural or a single-box "
                        "contention artifact?**")
            gap = (nl["thr"] - base["thr"]) / base["thr"] * 100
            if base["err_crossed"]:
                out.append(f"{question} {refuse_over_error_threshold(short, base)}")
            elif abs(gap) < NOISE_FLOOR_PCT:
                out.append(f"{question} **Too close to call** — {nl['thr']:,.0f} vs "
                           f"{base['thr']:,.0f} req/s is inside the ±{NOISE_FLOOR_PCT:.0f}% noise "
                           "floor, so there is no edge to explain.")
            elif gap < 0:
                out.append(f"{question} **No edge** — {short} serves more ({base['thr']:,.0f} vs "
                           f"{nl['thr']:,.0f} req/s), so there is no Netty-Loom throughput edge to "
                           "explain.")
            elif nl["per_core"] >= base["per_core"]:
                out.append(f"{question} Structural: Netty-Loom does more work *per core* "
                           f"({nl['per_core']:,.0f} vs {base['per_core']:,.0f} req/s/core), so the "
                           "win isn't merely from grabbing cores k6 left idle. Off-box, raw "
                           "per-request efficiency may compress, but a per-core advantage like this "
                           "should persist.")
            else:
                out.append(f"{question} Partly contention: Netty-Loom's throughput/core "
                           f"({nl['per_core']:,.0f}) is *below* {short}'s "
                           f"({base['per_core']:,.0f}), so some of its raw throughput comes from "
                           "pinning more cores on this contended box. The I/O-parallelism win should "
                           "persist off-box, but the raw-efficiency component would compress — "
                           "confirm on two hosts.")
            out.append("")
    out.append("> Single-box loopback numbers: the k6 client contends with the server for CPU, so "
               "absolute latencies are inflated and the comparison is relative, not absolute. The CPU "
               "efficiency table is the discriminator for what survives off-box. See "
               "[README](../README.md) caveats.")
    out.append("")
else:
    # Skipping this block silently would delete the headline, both verdicts and the caveat -- the
    # most-read section of the snapshot -- for the same reason the verdicts below refuse out loud.
    # Named by what is missing rather than by why: a row can also lack numbers for want of an
    # export beside a clean exit code.
    unavailable = [label for name, label in TARGETS if not headline_ready(high[name])]
    out.append("## Headline")
    out.append("")
    # Semicolons, not commas: most labels contain commas of their own.
    out.append("**Not answerable** — scenario 2 has no publishable numbers for "
               f"{'; '.join(unavailable)}, so there is no like-for-like headline to state. The "
               "scenario-2 table below shows which runs have no numbers.")
    out.append("")

def scenario_table(scenario, heading, selector=""):
    out.append(f"## {heading}")
    out.append("")
    out.append(row(["Target", "Throughput (req/s)", "p50 (ms)", "p95 (ms)", "p99 (ms)", "Error rate"]))
    out.append(row(["---", "---:", "---:", "---:", "---:", "---:"]))
    for name, label in TARGETS:
        s = load_summary(name, scenario)
        dur = metric(s, "http_req_duration", selector)
        stats = scenario_stats(name, scenario, selector)
        if not stats["valid"]:
            # One "invalid" beats six plausible numbers: see scenario_stats.
            out.append(row([label] + ["invalid"] * 5))
            continue
        out.append(row([
            label,
            f(stats["thr"], 0),
            f(pick(dur, "p(50)", "med")),
            f(pick(dur, "p(95)")),
            f(stats["p99"]),
            f(stats["err"], 2, "%"),
        ]))
    out.append("")


scenario_table("low", "Scenario 1 — low-concurrency throughput (1→10 VUs, `GET /ping`)")
scenario_table("high", f"Scenario 2 — high-concurrency blocking I/O ({VUS:,} VUs, `GET /work`)")
scenario_table(SECURED_SCENARIO, f"Scenario 3 — high-concurrency behind Spring Security ({VUS:,} VUs, "
                          "`GET /work-secured`)", SECURED_SELECTOR)
out.append("Each VU authenticates once through `formLogin()` (with CSRF) and then rides its session "
           "cookie for the rest of the run, so the steady state measures an authenticated request "
           "through the whole filter chain — not the login. Login requests are tagged separately and "
           "excluded from the numbers above.")
out.append("")

# ---- Security overhead: scenario 2 vs scenario 3, same target, same jar, same run ----
secured = {name: scenario_stats(name, SECURED_SCENARIO, SECURED_SELECTOR) for name, _ in TARGETS}
nl_sec, tp_sec, tv_sec, jv_sec = secured.values()

def cell(stats, key, nd=1):
    """`invalid` when the run was refused, so the table speaks the same word as the ones above it."""
    return "invalid" if not stats["valid"] else f(stats[key], nd)


def delta_cell(plain, secured, key):
    return "invalid" if not (plain["valid"] and secured["valid"]) else delta(plain[key], secured[key])


# Gated on the secured scenario having been *attempted*, not on it having produced numbers. A
# section that disappears when every run is refused is indistinguishable from a question nobody
# asked -- which is the same silent omission the verdicts below were fixed for.
if any(attempted(name, SECURED_SCENARIO) for name, _ in TARGETS):
    out.append("## Security overhead (scenario 2 → scenario 3, same target and run)")
    out.append("")
    out.append(row(["Target", "`/work` (req/s)", "`/work-secured` (req/s)",
                    "Δ throughput (higher is better)", "`/work` p99 (ms)",
                    "`/work-secured` p99 (ms)", "Δ p99 (lower is better)"]))
    out.append(row(["---", "---:", "---:", "---:", "---:", "---:", "---:"]))
    for name, label in TARGETS:
        plain, sec = high[name], secured[name]
        out.append(row([
            label,
            cell(plain, "thr", 0), cell(sec, "thr", 0), delta_cell(plain, sec, "thr"),
            cell(plain, "p99"), cell(sec, "p99"), delta_cell(plain, sec, "p99"),
        ]))
    out.append("")
    out.append("Δ is scenario 3 against scenario 2 on the *same* target, jar and run, so it isolates "
               "the Spring Security filter chain plus one session lookup per request. `/ping` and "
               "`/work` sit outside the chain (`securityMatcher` scopes it to the secured paths), so "
               "scenarios 1 and 2 stay broadly comparable to the pre-Security snapshot — they still "
               "pay `DelegatingFilterProxy` and the firewall on every request, which is small but "
               "not zero. Read the Δ with the run order in mind: scenario 3 always runs second, on a "
               f"JVM that has just served the scenario-2 plateau, and run-to-run noise on this "
               f"harness is around ±{NOISE_FLOOR_PCT:.0f}% — a Δ inside that band is not a "
               "measurement.")
    out.append("")

    def verdict(question, ours, theirs, won, lost):
        """One scripted paragraph per claim. A gap inside the noise floor is reported as neither,
        and a missing input as unanswerable rather than skipped -- an absent question reads as one
        nobody asked, which is how an unpublishable run turns into a claim by omission. It says
        unpublishable rather than unfinished: the secured checks gate refuses runs that exited
        cleanly, so naming a cause here would send the reader after the wrong one."""
        if ours is None or theirs is None:
            out.append(f"**{question}** **Not answerable** — a run in this comparison is not "
                       "publishable, so there is nothing to compare.")
            out.append("")
            return
        if not theirs:
            # A measured zero, not a refusal: the tables above publish it, so saying the run is
            # unpublishable would contradict them. There is simply no ratio to take against it.
            out.append(f"**{question}** **Not answerable** — the comparison baseline measured "
                       f"{theirs:,.0f} req/s, so there is no percentage gap to state. Read the "
                       "tables above, where that zero is the finding.")
            out.append("")
            return
        if abs(ours - theirs) / theirs * 100 < NOISE_FLOOR_PCT:
            answer, body = "Too close to call", (
                f"{ours:,.0f} vs {theirs:,.0f} req/s is inside the ±{NOISE_FLOOR_PCT:.0f}% noise "
                "floor. Re-run on a quiet machine before claiming either way.")
        elif ours >= theirs:
            answer, body = "Yes", won
        else:
            answer, body = "No", lost
        out.append(f"**{question}** **{answer}** — {body}")
        out.append("")

    # All of Tomcat or none of it: "beats Tomcat" measured against whichever Tomcat target happened
    # to finish is a weaker claim wearing the stronger one's words.
    tomcat_secured = (tv_sec["thr"], tp_sec["thr"])
    best_tomcat_secured = max(tomcat_secured) if all(v is not None for v in tomcat_secured) else None
    verdict(
        "Do Security-protected endpoints still beat Tomcat?",
        nl_sec["thr"], best_tomcat_secured,
        won="like for like, both behind the same chain, Netty-Loom leads.",
        lost="like for like, Tomcat leads. Report it as it stands: the filter chain costs this "
             "stack more than it costs Tomcat.")
    verdict(
        "Do Security-protected endpoints still beat Jetty+VT?",
        nl_sec["thr"], jv_sec["thr"],
        won="like for like, both behind the same chain, Netty-Loom leads.",
        lost="like for like, Jetty+VT leads.")
    for short, base, *_ in VT_BASELINES:
        question = f"Does Netty-Loom behind Security still outrun {short} on unsecured `/work`?"
        if base["err_crossed"]:
            out.append(f"**{question}** {refuse_over_error_threshold(short, base)}")
            out.append("")
            continue
        verdict(
            question,
            nl_sec["thr"], base["thr"],
            won="the stronger claim holds on this run — the chain's cost does not erase the gap.",
            lost="the chain's cost is not free on this workload.")

# ---- CPU efficiency (the structural-win vs contention-artifact discriminator) ----
out.append(f"## CPU efficiency (server-side, during the {VUS:,}-connection run)")
out.append("")
out.append(row(["Target", "Throughput (req/s)", "CPU (avg cores)", f"CPU util % (of {NCORES})",
                "Throughput / core (req/s)"]))
out.append(row(["---", "---:", "---:", "---:", "---:"]))
for name, label in TARGETS:
    stats = high[name]
    if not stats["valid"]:
        # Cores burned outside a plateau are not "CPU during the load plateau": see scenario_stats.
        out.append(row([label] + ["invalid"] * 4))
        continue
    cores = stats["cores"]
    util = (cores / NCORES * 100) if cores is not None else None
    out.append(row([
        label,
        f(stats["thr"], 0),
        f(cores, 2),
        f(util, 1, "%"),
        f(stats["per_core"], 0),
    ]))
out.append("")
out.append("Server-process CPU only (the k6 client is a separate process). **CPU (avg cores)** = "
           "Δ(cumulative CPU time) / Δ(wall clock) over the load window, so it counts only CPU burned "
           "while serving the load, not startup/JIT. **Throughput / core** is the discriminator: at "
           f"{VUS:,} connections the client and server contend for the same {NCORES} cores, so raw "
           "throughput partly reflects who grabbed more cores. Throughput-per-core is allocation-"
           "independent — a higher value means more requests served per core of work, an efficiency "
           "edge that should survive moving the client off-box. A target can post high throughput "
           "simply by pinning more cores; only a higher throughput-per-core says the win is structural.")
out.append("")

# ---- Memory per connection ----
MEMORY_SCENARIO = "memory"
out.append(f"## Memory per connection (under {VUS:,} concurrent connections)")
out.append("")
out.append(row(["Target", "In-flight at GC (min–max)", "Heap / connection (KB)",
                "Direct-buffer pool growth / connection (KB)", "Memory / connection (KB)",
                "Retained / in-flight request (KB)"]))
out.append(row(["---", "---:", "---:", "---:", "---:", "---:"]))
for name, label in TARGETS:
    if not scenario_stats(name, MEMORY_SCENARIO)["valid"]:
        # Dividing retained state by connections needs the connections to have been held: see
        # scenario_stats.
        out.append(row([label] + ["invalid"] * 5))
        continue
    r = retained(name)
    out.append(row([
        label,
        "n/a" if r["vts"] is None else f"{r['vts'][0]:,}–{r['vts'][1]:,}",
        f(r["heap"], 2),
        f(r["pool"], 2),
        f(r["total"], 2),
        f(r["per_request"], 2),
    ]))
out.append("")
out.append("Read from a memory pass: scenario 2 run again after scenario 3, its latency discarded, so "
           "the forced collections it takes never reach the tables above. Each "
           "`jcmd GC.class_histogram` at the plateau gives the live heap and the number of "
           "`java.lang.VirtualThread` instances less those still live after the last connection "
           "closed, the requests in flight at that instant; a "
           "least-squares fit of one against the other separates the two. "
           "`Heap / connection = (intercept − live heap after the last connection closed) / "
           "connections`, and the slope is `Retained / in-flight request`. "
           "`Direct-buffer pool growth / connection` is NMT's committed `Other` after scenario 2 less "
           "its value before it, over connections: Netty's pooled arenas grow under load "
           "and are not given back, so it is what the run cost the process rather than state a "
           "connection holds. `Memory / connection` is the sum. Scenario 3's sessions are live in "
           "both heap readings and cancel. A target with no virtual threads has nothing to fit: "
           "its heap figure is the median live heap, in-flight requests included. Committed heap "
           "is excluded by construction — it is G1's sizing for the allocation rate "
           "([2026-09-19](../../docs/benchmarks/2026-09-19/COMPARISON.md) §6). The platform-thread "
           "target caps at ~200 worker threads and queues the rest, so a low figure there says "
           "nothing about how it serves the load; read it with the tables above.")
out.append("")

print("\n".join(out))
