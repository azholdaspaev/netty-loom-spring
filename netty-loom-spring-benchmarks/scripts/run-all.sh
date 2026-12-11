#!/usr/bin/env bash
# Orchestrate the benchmark: for each target, start it with identical JVM flags,
# wait for health, run the low-, high- and secured high-concurrency k6 scenarios, then a memory
# pass that samples retained state, then tear it down before starting the next. Finally render a
# committed Markdown snapshot.
#
# Targets:
#   netty-loom        :18080  (this library's starter)
#   tomcat-platform   :18081  (spring.threads.virtual.enabled=false)
#   tomcat-virtual    :18082  (spring.threads.virtual.enabled=true)
#   jetty-virtual     :18083  (spring.threads.virtual.enabled=true)
#
# Knobs (env vars):
#   VUS         concurrent connections for the high-concurrency runs  (default 10000)
#   DURATION    steady-state plateau, whole seconds                    (default 60s)
#   RAMP        warmup ramp to VUS, whole seconds                      (default 15s)
#   SETTLE      drain seconds between targets AND before scenario 3 and the memory pass (default 10)
#   JAVA_FLAGS  JVM flags applied IDENTICALLY to every target
#   RESULTS_DIR where raw artifacts and SNAPSHOT.md are written       (default ./results)
#   ORDER       forward | reversed — the sequence targets are run in    (default forward)
#   CAPTURE_AT  seconds into the memory pass when retained state is sampled; inside the hold
#                                                                       (default 45)
#   REMOTE_HOST ssh destination running the server JVMs; unset = this box (default unset)
#   REMOTE_REPO the repo checkout on REMOTE_HOST, holding the bootJars  (default netty-loom-spring)
#
# Usage:  ./run-all.sh
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BENCH_DIR=$(cd "$SCRIPT_DIR/.." && pwd)
REPO_ROOT=$(cd "$BENCH_DIR/.." && pwd)
# Overridable so a versioned sweep (results/v0.5) needs no second script.
RESULTS="${RESULTS_DIR:-$BENCH_DIR/results}"
K6_DIR="$BENCH_DIR/k6"
mkdir -p "$RESULTS"

VUS="${VUS:-10000}"
DURATION="${DURATION:-60s}"
RAMP="${RAMP:-15s}"
# Seconds to settle between targets. After a high-VU run, ~VUS client sockets enter TIME_WAIT
# (~30s on macOS); on a single loopback box this must drain before the next target claims its
# ephemeral ports, or connections fail spuriously. Bump for high VUS.
SETTLE="${SETTLE:-10}"
# Identical flags for every target so the comparison is apples-to-apples. The memory pass reads the
# direct-buffer pool from NMT's `Other`, so the default enables it.
JAVA_FLAGS="${JAVA_FLAGS:--XX:+UseG1GC -Xmx2g -XX:NativeMemoryTracking=summary}"
# Tomcat's connector defaults to maxConnections=8192 — an established-connection cap that
# spring.threads.virtual.enabled does NOT raise. At VUS connections, the overflow is reset/
# queued and shows up as a tail-latency + error-rate collapse that's config, not architecture.
# Raise the cap well above the offered load so the comparison reflects architecture. The VT
# target also gets threads.max raised (its executor isn't pool-bounded, but this is explicit).
# Jetty+VT takes the same value as threads.max, which does bound it (README.md, The targets).
# Floored at 200, both servers' default threads.max: below Jetty's threads.min (8) Boot fails to
# build the pool, and Jetty's selectors and acceptor each hold one of its permits for good.
SERVER_CAP=$(( VUS * 2 > 200 ? VUS * 2 : 200 ))
# Validated rather than defaulted: a typo silently running a third forward pass would be read as a
# crossover control that had agreed, which is worse than no crossover at all.
ORDER="${ORDER:-forward}"
case "$ORDER" in forward|reversed) ;; *) echo "ORDER must be forward or reversed, got '$ORDER'" >&2; exit 1 ;; esac
CAPTURE_AT="${CAPTURE_AT:-45}"
. "$SCRIPT_DIR/capture-window.sh"

# When REMOTE_HOST is set the server JVMs run there and only k6 runs here. Everything touching the
# server process -- launch, sampling, teardown -- then crosses the link, so the connection
# is multiplexed: sample-memory.sh samples every 2s for the whole plateau, and paying an SSH
# handshake per sample would perturb the measurement it is taking.
REMOTE_HOST="${REMOTE_HOST:-}"
REMOTE_REPO="${REMOTE_REPO:-netty-loom-spring}"
SSH=(ssh -o BatchMode=yes -o ControlMaster=auto
     -o ControlPath="${TMPDIR:-/tmp}/nls-bench-%r@%h:%p" -o ControlPersist=300)
SERVER_HOST=localhost
if [ -n "$REMOTE_HOST" ]; then
  SERVER_HOST="${REMOTE_HOST#*@}"
  "${SSH[@]}" "$REMOTE_HOST" true   # open the master now, not mid-measurement
fi

# Resolve the bootJars by glob so a version bump doesn't silently break the run. The plain
# (-plain.jar) artifact is filtered out; the boot-packaged jar is the runnable one.
JAR_ROOT="$REPO_ROOT"
[ -n "$REMOTE_HOST" ] && JAR_ROOT="$REMOTE_REPO"
find_jar() {
  local cmd="ls $JAR_ROOT/$1/build/libs/*.jar 2>/dev/null | grep -v -- '-plain\.jar\$' | awk 'NR==1'"
  if [ -n "$REMOTE_HOST" ]; then "${SSH[@]}" "$REMOTE_HOST" "$cmd"; else eval "$cmd"; fi
}
NETTY_JAR=$(find_jar netty-loom-spring-example-netty || true)
TOMCAT_JAR=$(find_jar netty-loom-spring-example-tomcat || true)
JETTY_JAR=$(find_jar netty-loom-spring-example-jetty || true)

if [ -z "$NETTY_JAR" ] || [ -z "$TOMCAT_JAR" ] || [ -z "$JETTY_JAR" ]; then
  echo "Missing bootJars. Build them first:" >&2
  echo "  (cd $JAR_ROOT && ./gradlew :netty-loom-spring-example-netty:bootJar :netty-loom-spring-example-tomcat:bootJar :netty-loom-spring-example-jetty:bootJar)" >&2
  exit 1
fi

SERVER_PID=""
SAMPLER_PID=""
CAPTURE_PID=""

# SERVER_PID lives in REMOTE_HOST's PID namespace when one is set, so it must never be passed to a
# local kill -- that number belongs to an unrelated process here.
stop_server() {
  [ -n "$SERVER_PID" ] || return 0
  if [ -n "$REMOTE_HOST" ]; then
    "${SSH[@]}" "$REMOTE_HOST" "kill $SERVER_PID 2>/dev/null || true" || true
  else
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  SERVER_PID=""
}

# One ssh invocation streams the whole CSV back, rather than one per sample.
run_sampler() {
  local script="$1"; shift
  if [ -n "$REMOTE_HOST" ]; then
    "${SSH[@]}" "$REMOTE_HOST" "bash -s -- $*" < "$SCRIPT_DIR/$script"
  else
    "$SCRIPT_DIR/$script" "$@"
  fi
}

cleanup() {
  [ -n "$SAMPLER_PID" ] && kill "$SAMPLER_PID" 2>/dev/null || true
  [ -n "$CAPTURE_PID" ] && kill "$CAPTURE_PID" 2>/dev/null || true
  stop_server
}
trap cleanup EXIT

# Run one k6 scenario, recording its exit code beside the summary export. Worth recording because
# nothing inside the export says whether it covers a whole run; which codes are publishable is the
# reader's call, and summarize.py's K6_THRESHOLDS_CROSSED is where that lives.
run_scenario() {
  local name="$1" base="$2" scenario="$3" script="$4"; shift 4
  local rc=0
  k6 run --quiet --env BASE_URL="$base" "$@" \
    --summary-export "$RESULTS/${name}_${scenario}.summary.json" \
    "$K6_DIR/$script" > "$RESULTS/${name}_${scenario}.k6.log" 2>&1 || rc=$?
  printf '%s\n' "$rc" > "$RESULTS/${name}_${scenario}.exit"
  [ "$rc" -eq 0 ] || echo "  (k6 exited $rc for ${name}/${scenario} — recorded, continuing)"
}

benchmark_target() {
  local name="$1" port="$2"; shift 2
  local base="http://${SERVER_HOST}:${port}"
  local -a load_env=(--env VUS="$VUS" --env DURATION="$DURATION" --env RAMP="$RAMP")
  echo "================ $name ($base) ================"

  # Drop every artifact this target is about to produce, before it produces any of them.
  # RESULTS_DIR defaults to the same ./results on every sweep, and each artifact is written only
  # when the step that owns it reaches it: the exit code after k6 returns, a CSV when the sampler
  # starts. Interrupt a sweep -- the normal response to a 10k-VU run going visibly wrong, cf. #111
  # -- and a hand render would otherwise mix sweeps, either across rows (this target refused, the
  # untouched ones publishing) or inside one (a fresh preload capture against last sweep's
  # plateau capture, yielding a memory-per-connection figure neither sweep measured). Clearing per
  # target rather than per scenario covers the window before the first k6 call: the JVM launch and
  # up to 90s of health-waiting. Absence fails closed everywhere; a stale record does not.
  rm -f "$RESULTS/${name}"_{low,high,secured,memory}.{summary.json,exit} \
        "$RESULTS/${name}_high_load.csv" "$RESULTS/${name}"_retained_{preload,pool,plateau,after}.csv

  if [ -n "$REMOTE_HOST" ]; then
    SERVER_PID=$("${SSH[@]}" "$REMOTE_HOST" \
      "nohup java $JAVA_FLAGS $(printf '%q ' "$@") > /tmp/${name}.server.log 2>&1 < /dev/null & echo \$!")
  else
    # shellcheck disable=SC2086
    java $JAVA_FLAGS "$@" > "$RESULTS/${name}.server.log" 2>&1 &
    SERVER_PID=$!
  fi
  echo "  started pid=$SERVER_PID with flags: $JAVA_FLAGS"

  "$SCRIPT_DIR/wait-for-health.sh" "$base/ping" 90

  echo "  scenario 1: low-concurrency..."
  run_scenario "$name" "$base" low low-concurrency.js

  # Around scenario 2, not the memory pass: the direct-buffer pool grows under the first
  # high-concurrency load and is never given back, so a later baseline would hide that growth, and
  # the secured run grows it again with what a scenario 2 connection does not cost.
  echo "  sampling the direct-buffer pool before load..."
  run_sampler sample-live-heap.sh "$SERVER_PID" 1 1 --nmt-only > "$RESULTS/${name}_retained_preload.csv" || true

  echo "  scenario 2: high-concurrency (VUS=$VUS, $DURATION)..."
  run_sampler sample-memory.sh "$SERVER_PID" /dev/stdout 2 100000 > "$RESULTS/${name}_high_load.csv" &
  SAMPLER_PID=$!
  run_scenario "$name" "$base" high high-concurrency.js "${load_env[@]}"
  kill "$SAMPLER_PID" 2>/dev/null || true
  SAMPLER_PID=""
  run_sampler sample-live-heap.sh "$SERVER_PID" 1 1 --nmt-only > "$RESULTS/${name}_retained_pool.csv" || true

  # Settle before scenario 3 as well as between targets: scenario 2 leaves ~VUS client sockets in
  # TIME_WAIT, and scenario 3 wants VUS more immediately. Without this the secured run fails on
  # ephemeral-port exhaustion and reads as a Security-chain problem.
  echo "  settling ${SETTLE}s before the secured scenario..."
  sleep "$SETTLE"

  # No sampler here, unlike scenario 2: the snapshot publishes no CPU or memory figure for the
  # secured run, which holds one authenticated session per VU. Sampling anyway would mean a jcmd JVM
  # launch every 2s against the process being measured, for a CSV nothing reads.
  echo "  scenario 3: high-concurrency secured (VUS=$VUS, $DURATION)..."
  run_scenario "$name" "$base" secured high-concurrency-secured.js "${load_env[@]}"

  # Scenario 2 again, last, so the forced collections the capture takes stall only a run whose
  # latency is never published.
  echo "  settling ${SETTLE}s before the memory pass..."
  sleep "$SETTLE"
  echo "  memory pass: high-concurrency (VUS=$VUS, $DURATION), retained state at ${CAPTURE_AT}s..."
  local plateau="$RESULTS/${name}_retained_plateau.csv" start=$SECONDS
  # Timed from k6's launch, so its VU initialisation counts against the hold's end: a capture near
  # that end is discarded rather than kept.
  (
    sleep "$CAPTURE_AT"
    run_sampler sample-live-heap.sh "$SERVER_PID" 5 1 > "$plateau" || true
    discard_past_hold "$plateau" "$start"
  ) &
  CAPTURE_PID=$!
  run_scenario "$name" "$base" memory high-concurrency.js "${load_env[@]}"
  wait "$CAPTURE_PID" || true
  CAPTURE_PID=""
  sleep 5
  run_sampler sample-live-heap.sh "$SERVER_PID" 1 > "$RESULTS/${name}_retained_after.csv" || true

  echo "  tearing down pid=$SERVER_PID..."
  stop_server
  if [ -n "$REMOTE_HOST" ]; then
    "${SSH[@]}" "$REMOTE_HOST" "cat /tmp/${name}.server.log" > "$RESULTS/${name}.server.log" 2>/dev/null || true
  fi
  # wait for the port to be released, then let client-side TIME_WAIT sockets drain before
  # the next target competes for ephemeral ports.
  for _ in $(seq 1 60); do curl -fs "$base/ping" >/dev/null 2>&1 || break; sleep 0.5; done
  echo "  settling ${SETTLE}s..."
  sleep "$SETTLE"
}

echo "================ environment ================"
if [ -n "$REMOTE_HOST" ]; then
  "${SSH[@]}" "$REMOTE_HOST" "mkdir -p /tmp/nls-env && bash -s /tmp/nls-env $REMOTE_REPO" \
    < "$SCRIPT_DIR/collect-env.sh" > /dev/null
  for f in env-server.txt machine-load.txt; do
    "${SSH[@]}" "$REMOTE_HOST" "cat /tmp/nls-env/$f" > "$RESULTS/$f"
  done
else
  "$SCRIPT_DIR/collect-env.sh" "$RESULTS" "$REPO_ROOT"
fi

netty()           { benchmark_target "netty-loom"      18080 -jar "$NETTY_JAR"; }
tomcat_platform() { benchmark_target "tomcat-platform" 18081 -jar "$TOMCAT_JAR" \
  --spring.profiles.active=platform --server.tomcat.max-connections="$SERVER_CAP"; }
tomcat_virtual()  { benchmark_target "tomcat-virtual"  18082 -jar "$TOMCAT_JAR" \
  --spring.profiles.active=virtual --server.tomcat.max-connections="$SERVER_CAP" \
  --server.tomcat.threads.max="$SERVER_CAP"; }
jetty_virtual()   { benchmark_target "jetty-virtual"   18083 -jar "$JETTY_JAR" \
  --server.jetty.threads.max="$SERVER_CAP"; }

if [ "$ORDER" = forward ]; then
  SEQUENCE=(netty tomcat_platform tomcat_virtual jetty_virtual)
else
  SEQUENCE=(jetty_virtual tomcat_virtual tomcat_platform netty)
fi
echo "run order ($ORDER): ${SEQUENCE[*]}"
for target in "${SEQUENCE[@]}"; do "$target"; done

echo "================ summarizing ================"
UNAME=$(uname -srm)
python3 "$SCRIPT_DIR/summarize.py" "$RESULTS" "$VUS" "$JAVA_FLAGS" "$UNAME" "$SERVER_CAP" \
  "$RESULTS/env-server.txt" > "$RESULTS/SNAPSHOT.md"
echo "wrote $RESULTS/SNAPSHOT.md"
