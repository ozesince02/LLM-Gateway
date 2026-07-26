#!/usr/bin/env python3
"""One-command routing eval for Prism's `auto` alias
(PRISM_PROBLEM_STATEMENT.md Must Have #6). Zero dependencies (Python 3.9+
stdlib), matching scripts/smoke_test.py's style.

Sends every case in data/routing_eval.jsonl through a real
POST /v1/chat/completions with model="auto" against a running gateway, reads
the resolved tier off the x-prism-provider response header, and reports
accuracy plus a per-case expected-vs-actual table.

data/routing_eval.jsonl's `expected_tier` labels are used here only to grade
a decision the gateway already made — never fed into the classifier itself
(docs/DATA_MODEL.md §Source Data Files: that file is eval-only; the
classifier's own labeled examples live in data/routing_examples.jsonl,
docs/decisions.md ADR-022).

Usage:
    python3 scripts/routing_eval.py --url http://localhost:8080 --key <virtual-key>

The key must have "auto" on its model_allowlist — data/seed_keys.json's
research team key (prism-sk-research-4d5e6f) does.
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EVAL_PATH = REPO_ROOT / "data" / "routing_eval.jsonl"
GATEWAY_CONFIG_PATH = REPO_ROOT / "data" / "gateway_config.sample.json"


def load_eval_cases(path):
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases


def load_tier_by_model(path):
    """Maps a resolved model name (e.g. "alpha-small") to the alias/tier it
    belongs to ("fast"), by reading the same gateway_config.sample.json the
    gateway itself loads at startup — no admin endpoint needed to learn
    this mapping, since the response header alone (`x-prism-provider`)
    already names the resolved model."""
    config = json.loads(path.read_text(encoding="utf-8"))
    tier_by_model = {}
    for alias, entry in config.get("model_aliases", {}).items():
        if "primary" not in entry:
            continue
        tier_by_model[entry["primary"]] = alias
        for fallback in entry.get("fallbacks", []):
            tier_by_model[fallback] = alias
    return tier_by_model


def post_chat(base, key, model, prompt):
    """Returns (status, headers, parsed_json_or_raw_text)."""
    body = {"model": model, "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(
        base.rstrip("/") + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, json.loads(resp.read().decode(errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, parsed


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True, help="gateway base URL, e.g. http://localhost:8080")
    parser.add_argument("--key", required=True, help="a valid virtual key with 'auto' allowed")
    parser.add_argument(
        "--eval-path", default=str(EVAL_PATH), help="path to routing_eval.jsonl"
    )
    parser.add_argument(
        "--gateway-config-path",
        default=str(GATEWAY_CONFIG_PATH),
        help="path to the gateway config used to map resolved models back to tiers",
    )
    args = parser.parse_args()

    cases = load_eval_cases(Path(args.eval_path))
    tier_by_model = load_tier_by_model(Path(args.gateway_config_path))

    rows = []
    http_errors = 0
    for case in cases:
        status, headers, body = post_chat(args.url, args.key, "auto", case["prompt"])
        if status != 200:
            http_errors += 1
            rows.append((case, f"http_error_{status}", str(body)[:60]))
            continue
        provider_header = headers.get("x-prism-provider", "")
        resolved_model = provider_header.rsplit("/", 1)[-1] if provider_header else ""
        actual_tier = tier_by_model.get(resolved_model, f"unknown({resolved_model!r})")
        rows.append((case, actual_tier, provider_header))

    print(f"{'id':<12} {'expected':<10} {'actual':<20} {'result':<6}  note")
    print("-" * 100)
    correct = 0
    for case, actual_tier, detail in rows:
        expected = case["expected_tier"]
        ok = actual_tier == expected
        correct += ok
        tag = "OK" if ok else "MISS"
        print(f"{case['id']:<12} {expected:<10} {actual_tier:<20} {tag:<6}  {case.get('note', '')}")
        if not ok:
            print(f"{'':<12} {'':<10} {'':<20} {'':<6}  -> {detail}")

    total = len(rows)
    accuracy = (correct / total) if total else 0.0
    print("-" * 100)
    print(f"Accuracy: {correct}/{total} = {accuracy:.1%}")
    if http_errors:
        print(f"{http_errors} case(s) failed with a non-200 response — see MISS rows above.")

    # A real infrastructure problem (the gateway itself erroring) is a
    # script failure; a low *classification* accuracy is exactly what this
    # report exists to surface, not something the script should mask by
    # exiting non-zero on its own opinion of "good enough."
    sys.exit(1 if http_errors else 0)


if __name__ == "__main__":
    main()
