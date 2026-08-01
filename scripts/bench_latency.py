#!/usr/bin/env python3
"""Latency-percentile and throughput micro-benchmark for a running Prism
gateway. Zero dependencies (stdlib only), same style as smoke_test.py/
load_test.py/routing_eval.py — but this one is NOT a graded verification
script; it exists purely to produce the detailed p50/p90/p95/p99 + throughput
numbers those scripts don't break out (load_test.py reports avg/p95 only, and
is focused on rate-limit over-admission, not a clean latency profile).

Two modes:

1. Concurrency sweep (default) — fires N requests at each of several
   concurrency levels against a cache-*disabled* key, so every request is a
   real round trip to the mock provider, not an artificially-fast cache hit.
   Reports throughput and latency percentiles per level.

       python3 scripts/bench_latency.py --url http://localhost:8080 \
           --key prism-sk-research-4d5e6f --model fast

2. Cache hit vs. miss comparison (--cache-comparison) — fires N uniquely
   salted prompts (guaranteed misses) against a cache-*enabled* key, then
   repeats the exact same N prompts (guaranteed hits), and reports latency
   percentiles for each group side by side.

       python3 scripts/bench_latency.py --url http://localhost:8080 \
           --key prism-sk-search-1a2b3c --model fast --cache-comparison
"""

import argparse
import json
import statistics
import threading
import time
import urllib.error
import urllib.request
import uuid


def _post(base, key, model, prompt):
    body = {"model": model, "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(
        base.rstrip("/") + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    start = time.monotonic()
    status, cache = None, None
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            status = resp.status
            cache = resp.headers.get("x-prism-cache")
            resp.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.read()
    except Exception as exc:  # noqa: BLE001 - any transport failure counts as an error
        status = f"error:{type(exc).__name__}"
    return {"status": status, "cache": cache, "latency_ms": (time.monotonic() - start) * 1000}


def _percentile(sorted_values, pct):
    if not sorted_values:
        return 0.0
    idx = max(0, min(len(sorted_values) - 1, int(round(pct / 100 * len(sorted_values))) - 1))
    return sorted_values[idx]


def _summarize(results):
    ok = [r for r in results if r["status"] == 200]
    lat = sorted(r["latency_ms"] for r in ok)
    return {
        "total": len(results),
        "ok": len(ok),
        "min_ms": lat[0] if lat else 0.0,
        "p50_ms": _percentile(lat, 50),
        "p90_ms": _percentile(lat, 90),
        "p95_ms": _percentile(lat, 95),
        "p99_ms": _percentile(lat, 99),
        "max_ms": lat[-1] if lat else 0.0,
        "mean_ms": statistics.mean(lat) if lat else 0.0,
        "stdev_ms": statistics.stdev(lat) if len(lat) > 1 else 0.0,
    }


def _fire_concurrent(prompts, url, key, model, concurrency):
    results, lock = [], threading.Lock()
    pending = list(prompts)

    def worker():
        while True:
            with lock:
                if not pending:
                    return
                prompt = pending.pop()
            r = _post(url, key, model, prompt)
            with lock:
                results.append(r)

    threads = [threading.Thread(target=worker) for _ in range(min(concurrency, len(prompts)))]
    start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall_s = time.monotonic() - start
    return results, wall_s


def concurrency_sweep(url, key, model, levels, requests_per_level):
    header = (
        f"{'concurrency':>11}  {'ok/total':>9}  {'throughput':>13}  "
        f"{'min':>6}  {'p50':>6}  {'p90':>6}  {'p95':>6}  {'p99':>6}  {'max':>6}  (ms)"
    )
    print(header)
    print("-" * len(header))
    rows = []
    for level in levels:
        prompts = [
            f"({uuid.uuid4().hex[:8]}) benchmark request: what is a message queue "
            "and when should I use one?"
            for _ in range(requests_per_level)
        ]
        results, wall_s = _fire_concurrent(prompts, url, key, model, level)
        s = _summarize(results)
        throughput = s["ok"] / wall_s if wall_s > 0 else 0.0
        print(
            f"{level:>11}  {s['ok']:>4}/{s['total']:<4}  {throughput:>10.1f} rps  "
            f"{s['min_ms']:>6.0f}  {s['p50_ms']:>6.0f}  {s['p90_ms']:>6.0f}  "
            f"{s['p95_ms']:>6.0f}  {s['p99_ms']:>6.0f}  {s['max_ms']:>6.0f}"
        )
        rows.append({"concurrency": level, "throughput_rps": throughput, **s})
    return rows


# Genuinely distinct topics, not one template with a salt prepended - a short
# random tag on an otherwise-identical sentence doesn't move the embedding
# far enough at a lenient threshold to guarantee a miss (the same finding
# documented in docs/VERIFICATION_REPORT.md's load-test section), so a clean
# 0%/100% miss/hit split needs real topical variety, not salting.
_DISTINCT_TOPICS = [
    "Explain the CAP theorem in one sentence.",
    "What is the difference between TCP and UDP?",
    "How does a Bloom filter work?",
    "What is the purpose of a load balancer?",
    "Explain eventual consistency in distributed systems.",
    "What is the difference between a process and a thread?",
    "How does garbage collection work in most languages?",
    "What is the purpose of database indexing?",
    "Explain what a race condition is.",
    "What is the difference between REST and GraphQL?",
    "How does DNS resolution work?",
    "What is a deadlock and how is it avoided?",
    "Explain the difference between horizontal and vertical scaling.",
    "What is idempotency and why does it matter for APIs?",
    "How does a hash table achieve O(1) lookups?",
    "What is the difference between authentication and authorization?",
    "Explain what a content delivery network does.",
    "What is backpressure in a streaming system?",
    "How does TLS establish a secure connection?",
    "What is the difference between SQL and NoSQL databases?",
]


def cache_comparison(url, key, model, n):
    if n > len(_DISTINCT_TOPICS):
        raise SystemExit(f"--cache-comparison-n must be <= {len(_DISTINCT_TOPICS)} distinct topics")
    prompts = _DISTINCT_TOPICS[:n]
    print(f"Firing {n} unique prompts (guaranteed cache misses) at concurrency 5 ...")
    miss_results, _ = _fire_concurrent(list(prompts), url, key, model, 5)
    print(f"Repeating the same {n} prompts (guaranteed cache hits) at concurrency 5 ...")
    hit_results, _ = _fire_concurrent(list(prompts), url, key, model, 5)

    miss_hits = sum(1 for r in miss_results if r.get("cache") == "hit")
    hit_hits = sum(1 for r in hit_results if r.get("cache") == "hit")
    if miss_hits or hit_hits != n:
        print(
            f"WARNING: expected 0 hits on first pass (got {miss_hits}) and {n} hits on "
            f"second pass (got {hit_hits}) - stale cache state from a prior run? "
            "Numbers below are still real, just not a clean miss/hit split."
        )

    miss_s = _summarize(miss_results)
    hit_s = _summarize(hit_results)

    header = f"{'':>14}  {'p50':>6}  {'p90':>6}  {'p95':>6}  {'p99':>6}  {'mean':>6}  (ms)"
    print()
    print(header)
    print("-" * len(header))
    print(
        f"{'cache MISS':>14}  {miss_s['p50_ms']:>6.0f}  {miss_s['p90_ms']:>6.0f}  "
        f"{miss_s['p95_ms']:>6.0f}  {miss_s['p99_ms']:>6.0f}  {miss_s['mean_ms']:>6.0f}"
    )
    print(
        f"{'cache HIT':>14}  {hit_s['p50_ms']:>6.0f}  {hit_s['p90_ms']:>6.0f}  "
        f"{hit_s['p95_ms']:>6.0f}  {hit_s['p99_ms']:>6.0f}  {hit_s['mean_ms']:>6.0f}"
    )
    if miss_s["mean_ms"] > 0:
        reduction = (1 - hit_s["mean_ms"] / miss_s["mean_ms"]) * 100
        print(f"\nMean latency reduction from a cache hit: {reduction:.1f}%")
    return miss_s, hit_s


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--model", default="fast")
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 10, 25, 50])
    parser.add_argument("--requests-per-level", type=int, default=60)
    parser.add_argument(
        "--cache-comparison",
        action="store_true",
        help="run the cache hit-vs-miss latency comparison instead of the concurrency sweep",
    )
    parser.add_argument("--cache-comparison-n", type=int, default=20)
    args = parser.parse_args()

    if args.cache_comparison:
        cache_comparison(args.url, args.key, args.model, args.cache_comparison_n)
    else:
        concurrency_sweep(args.url, args.key, args.model, args.concurrency, args.requests_per_level)


if __name__ == "__main__":
    main()
