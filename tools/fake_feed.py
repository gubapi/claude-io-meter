#!/usr/bin/env python3
"""
Send simulated Claude Code data to claude-io-meter, so you can try the dashboard
before wiring up Claude Code. It posts OTLP/JSON api_request events spread over
the last N hours, plus a status line snapshot per session.

    python3 tools/fake_feed.py                      # one account, last 24h
    python3 tools/fake_feed.py --multi              # two accounts: personal + work
    python3 tools/fake_feed.py --url http://nas:8787 --token secret --hours 168 --count 600

With --multi, the two accounts arrive the two ways real ones do:
  personal  labelled explicitly (OTel resource attribute iometer.account and the
            status line's account field), Pro-style 5h/7d limits
  work      identified only by the user.email Claude Code attaches to telemetry,
            no rate limits (as on Team or API seats)
"""
import argparse
import json
import random
import time
import urllib.request
import uuid

MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]


def post(url, token, path, body):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url.rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=5) as r:
        return r.status


def s(v):
    return {"stringValue": str(v)}


def i(v):
    return {"intValue": str(int(v))}


def d(v):
    return {"doubleValue": float(v)}


def kv(attrs):
    return [{"key": k, "value": v} for k, v in attrs.items()]


def user_prompt(ts, session_id, prompt_id, email):
    return {
        "timeUnixNano": str(int(ts * 1e9)),
        "body": s("claude_code.user_prompt"),
        "attributes": kv({"event.name": s("user_prompt"), "session.id": s(session_id),
                          "prompt.id": s(prompt_id), "prompt_length": i(random.randint(40, 2400)),
                          "user.email": s(email)}),
    }


def api_request(ts, session_id, model, email, prompt_id=None):
    fresh = random.randint(5, 4000)
    cache_read = random.randint(10_000, 140_000)
    cache_write = random.choice([0, 0, random.randint(500, 20_000)])
    out = random.randint(80, 6000)
    cost = (fresh * 5 + cache_write * 6.25 + cache_read * 0.5 + out * 25) / 1e6
    return {
        "timeUnixNano": str(int(ts * 1e9)),
        "body": s("claude_code.api_request"),
        "attributes": kv({
            "event.name": s("api_request"),
            "event.timestamp": s(time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))),
            "session.id": s(session_id),
            "user.email": s(email),
            "prompt.id": s(prompt_id or uuid.uuid4()),
            "model": s(model),
            "input_tokens": i(fresh),
            "output_tokens": i(out),
            "cache_read_tokens": i(cache_read),
            "cache_creation_tokens": i(cache_write),
            "cost_usd": d(round(cost, 6)),
            "duration_ms": i(random.randint(1500, 40_000)),
            "request_id": s("req_fake_" + uuid.uuid4().hex[:20]),
            "query_source": s(random.choice(["repl_main_thread", "repl_main_thread", "agent:task"])),
        }),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8787")
    ap.add_argument("--token", default="")
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--count", type=int, default=160)
    ap.add_argument("--multi", action="store_true", help="simulate two accounts")
    args = ap.parse_args()

    now = time.time()
    # (session_id, project, name, model, label, email, has_limits)
    sessions = [
        (str(uuid.uuid4()), "api-gateway", "Webhook refactor", MODELS[0],
         "personal" if args.multi else None, "me@home.example", True),
        (str(uuid.uuid4()), "io-meter", "Dashboard polish", MODELS[1],
         "personal" if args.multi else None, "me@home.example", True),
        (str(uuid.uuid4()), "infra-scripts", None, MODELS[0],
         None, "me@work.example" if args.multi else "me@home.example", not args.multi),
    ]

    by_resource = {}
    n = 0
    while n < args.count:  # prompts, each causing a few requests (tool calls, subagents)
        sid, _, _, model, label, email, _ = random.choice(sessions)
        ts = now - random.random() ** 1.3 * args.hours * 3600
        pid = str(uuid.uuid4())
        recs = [user_prompt(ts, sid, pid, email)]
        for k in range(random.choice([1, 1, 2, 3, 5, 8])):
            recs.append(api_request(ts + k * random.uniform(3, 40), sid,
                                    model if random.random() > .15 else MODELS[2], email, pid))
            n += 1
        by_resource.setdefault(label, []).extend(recs)

    for label, records in by_resource.items():
        records.sort(key=lambda r: int(r["timeUnixNano"]))
        res = {"service.name": s("claude-code")}
        if label:  # what OTEL_RESOURCE_ATTRIBUTES=iometer.account=<label> produces
            res["iometer.account"] = s(label)
        body = {"resourceLogs": [{
            "resource": {"attributes": kv(res)},
            "scopeLogs": [{"scope": {"name": "com.anthropic.claude_code.events"},
                           "logRecords": records}],
        }]}
        print(f"otlp   {label or '(identity only)':<16}", post(args.url, args.token, "/v1/logs", body))

    for n, (sid, project, name, model, label, _, has_limits) in enumerate(sessions):
        snap = {
            "session_id": sid, "session_name": name, "version": "2.1.340",
            "model": {"id": model, "display_name": model.split("-")[1].title()},
            "workspace": {"project_dir": f"/home/me/src/{project}"},
            "context_window": {"used_percentage": [62, 18, 87][n], "context_window_size": 200000,
                               "total_input_tokens": [124000, 36000, 174000][n]},
            "cost": {"total_cost_usd": round(random.uniform(0.5, 9), 2)},
        }
        if label:
            snap["account"] = label
        if has_limits:
            # a rising 5-hour window over the last 50 minutes, so the forecast has a pace to fit
            resets5, resets7 = int(now + 2 * 3600 + 900), int(now + 3 * 86400)
            for k in range(11 if n == 0 else 1):
                age = (10 - k) * 300 if n == 0 else 0
                snap["ts"] = now - age
                snap["rate_limits"] = {
                    "five_hour": {"used_percentage": round(52 + 3.1 * k + random.uniform(-.4, .4), 1)
                                  if n == 0 else 83.0, "resets_at": resets5},
                    "seven_day": {"used_percentage": 64.2, "resets_at": resets7},
                }
                code = post(args.url, args.token, "/ingest/statusline", snap)
        else:
            code = post(args.url, args.token, "/ingest/statusline", snap)
        print(f"status {project:<16}", code)

    # a profile whose status line reports but whose telemetry never arrives (shows a health warning)
    sid = str(uuid.uuid4())
    for k in range(4):
        snap = {"session_id": sid, "session_name": "Laptop session", "ts": now - (3 - k) * 400,
                "model": {"id": MODELS[1], "display_name": "Sonnet"},
                "workspace": {"project_dir": "/home/me/src/side-project"},
                "context_window": {"used_percentage": 20 + k * 5}}
        if args.multi:
            snap["account"] = "laptop"
        post(args.url, args.token, "/ingest/statusline", snap)
    print("status laptop (no telemetry)")


if __name__ == "__main__":
    main()
