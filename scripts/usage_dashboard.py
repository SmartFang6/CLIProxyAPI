#!/usr/bin/env python3
import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo


BASE_DIR = os.path.expanduser("~/.cli-proxy-api/usage-dashboard")
AUTH_DIR = os.path.expanduser("~/.cli-proxy-api")
DB_PATH = os.path.join(BASE_DIR, "usage.sqlite")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOCAL_TZ = ZoneInfo("Asia/Shanghai")


DEFAULT_CONFIG = {
    "cliproxy_host": "127.0.0.1",
    "cliproxy_port": 8317,
    "management_key": "",
    "poll_interval_seconds": 2,
    "quota_refresh_seconds": 300,
    "dashboard_host": "127.0.0.1",
    "dashboard_port": 8320,
}


def ensure_dirs():
    os.makedirs(BASE_DIR, exist_ok=True)


def load_config():
    ensure_dirs()
    if not os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        os.chmod(CONFIG_PATH, 0o600)
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    merged["management_key"] = os.environ.get("CLIPROXY_MANAGEMENT_KEY", merged["management_key"])
    return merged


def db_connect():
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db():
    with db_connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS usage_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              event_key TEXT NOT NULL UNIQUE,
              timestamp TEXT NOT NULL,
              ts_epoch REAL NOT NULL,
              local_date TEXT NOT NULL,
              local_hour TEXT NOT NULL,
              request_id TEXT,
              auth_index TEXT,
              source TEXT,
              provider TEXT,
              model TEXT,
              endpoint TEXT,
              auth_type TEXT,
              api_key_hash TEXT,
              failed INTEGER NOT NULL DEFAULT 0,
              latency_ms INTEGER DEFAULT 0,
              input_tokens INTEGER DEFAULT 0,
              output_tokens INTEGER DEFAULT 0,
              reasoning_tokens INTEGER DEFAULT 0,
              cached_tokens INTEGER DEFAULT 0,
              total_tokens INTEGER DEFAULT 0,
              raw_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts_epoch);
            CREATE INDEX IF NOT EXISTS idx_usage_date ON usage_events(local_date);
            CREATE INDEX IF NOT EXISTS idx_usage_source ON usage_events(source);
            CREATE INDEX IF NOT EXISTS idx_usage_auth ON usage_events(auth_index);

            CREATE TABLE IF NOT EXISTS quota_snapshots (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              timestamp TEXT NOT NULL,
              ts_epoch REAL NOT NULL,
              email TEXT NOT NULL,
              plan TEXT,
              allowed INTEGER,
              limit_reached INTEGER,
              primary_used_percent INTEGER,
              primary_remaining_percent INTEGER,
              primary_reset_at TEXT,
              secondary_used_percent INTEGER,
              secondary_remaining_percent INTEGER,
              secondary_reset_at TEXT,
              credits_balance TEXT,
              raw_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_quota_email_ts ON quota_snapshots(email, ts_epoch);
            """
        )


def parse_rfc3339(value):
    if not value:
        return dt.datetime.now(dt.timezone.utc)
    text = value.replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return dt.datetime.now(dt.timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def resp_command(*parts):
    data = [f"*{len(parts)}\r\n".encode()]
    for part in parts:
        b = str(part).encode()
        data.append(f"${len(b)}\r\n".encode())
        data.append(b + b"\r\n")
    return b"".join(data)


class RespClient:
    def __init__(self, host, port, password, timeout=10):
        if not password:
            raise RuntimeError("management_key is required in config.json or CLIPROXY_MANAGEMENT_KEY")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.file = self.sock.makefile("rb")
        self.send("AUTH", password)
        reply = self.read()
        if not (isinstance(reply, str) and reply.upper() == "OK"):
            raise RuntimeError(f"AUTH failed: {reply!r}")

    def close(self):
        try:
            self.file.close()
        finally:
            self.sock.close()

    def send(self, *parts):
        self.sock.sendall(resp_command(*parts))

    def read_line(self):
        line = self.file.readline()
        if not line:
            raise EOFError("RESP connection closed")
        return line.rstrip(b"\r\n")

    def read(self):
        line = self.read_line()
        prefix = line[:1]
        payload = line[1:]
        if prefix == b"+":
            return payload.decode()
        if prefix == b"-":
            raise RuntimeError(payload.decode())
        if prefix == b":":
            return int(payload)
        if prefix == b"$":
            length = int(payload)
            if length == -1:
                return None
            data = self.file.read(length)
            self.file.read(2)
            return data.decode("utf-8", "replace")
        if prefix == b"*":
            count = int(payload)
            if count == -1:
                return None
            return [self.read() for _ in range(count)]
        raise RuntimeError(f"Unknown RESP prefix: {line!r}")

    def rpop(self, count=100):
        self.send("RPOP", "queue", count)
        result = self.read()
        if result is None:
            return []
        if isinstance(result, list):
            return [x for x in result if x]
        return [result]


def event_key(payload, raw):
    rid = payload.get("request_id")
    if rid:
        return rid
    return hashlib.sha256(raw.encode()).hexdigest()


def insert_usage(raw_items):
    inserted = 0
    with db_connect() as conn:
        for raw in raw_items:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            ts_utc = parse_rfc3339(payload.get("timestamp"))
            ts_local = ts_utc.astimezone(LOCAL_TZ)
            tokens = payload.get("tokens") or {}
            api_key = payload.get("api_key") or ""
            api_hash = hashlib.sha256(api_key.encode()).hexdigest()[:12] if api_key else ""
            values = {
                "event_key": event_key(payload, raw),
                "timestamp": ts_utc.isoformat(),
                "ts_epoch": ts_utc.timestamp(),
                "local_date": ts_local.strftime("%Y-%m-%d"),
                "local_hour": ts_local.strftime("%Y-%m-%d %H:00"),
                "request_id": payload.get("request_id"),
                "auth_index": payload.get("auth_index"),
                "source": payload.get("source"),
                "provider": payload.get("provider"),
                "model": payload.get("model"),
                "endpoint": payload.get("endpoint"),
                "auth_type": payload.get("auth_type"),
                "api_key_hash": api_hash,
                "failed": 1 if payload.get("failed") else 0,
                "latency_ms": int(payload.get("latency_ms") or 0),
                "input_tokens": int(tokens.get("input_tokens") or 0),
                "output_tokens": int(tokens.get("output_tokens") or 0),
                "reasoning_tokens": int(tokens.get("reasoning_tokens") or 0),
                "cached_tokens": int(tokens.get("cached_tokens") or 0),
                "total_tokens": int(tokens.get("total_tokens") or 0),
                "raw_json": raw,
            }
            try:
                conn.execute(
                    """
                    INSERT INTO usage_events (
                      event_key,timestamp,ts_epoch,local_date,local_hour,request_id,auth_index,source,
                      provider,model,endpoint,auth_type,api_key_hash,failed,latency_ms,input_tokens,
                      output_tokens,reasoning_tokens,cached_tokens,total_tokens,raw_json
                    ) VALUES (
                      :event_key,:timestamp,:ts_epoch,:local_date,:local_hour,:request_id,:auth_index,:source,
                      :provider,:model,:endpoint,:auth_type,:api_key_hash,:failed,:latency_ms,:input_tokens,
                      :output_tokens,:reasoning_tokens,:cached_tokens,:total_tokens,:raw_json
                    )
                    """,
                    values,
                )
                inserted += 1
            except sqlite3.IntegrityError:
                pass
    return inserted


def latest_quota_age():
    with db_connect() as conn:
        row = conn.execute("SELECT MAX(ts_epoch) AS ts FROM quota_snapshots").fetchone()
    return None if row["ts"] is None else time.time() - row["ts"]


def auth_files():
    return sorted(glob.glob(os.path.join(AUTH_DIR, "codex-*.json")))


def refresh_quota(force=False):
    cfg = load_config()
    age = latest_quota_age()
    if not force and age is not None and age < cfg["quota_refresh_seconds"]:
        return 0
    now = dt.datetime.now(dt.timezone.utc)
    inserted = 0
    with db_connect() as conn:
        for path in auth_files():
            try:
                auth = json.load(open(path))
                token = auth.get("access_token")
                email = auth.get("email") or os.path.basename(path)
                if not token:
                    continue
                req = urllib.request.Request(
                    "https://chatgpt.com/backend-api/wham/usage",
                    headers={
                        "Authorization": "Bearer " + token,
                        "Accept": "application/json",
                        "User-Agent": "codex-cli",
                    },
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = json.load(resp)
                rl = data.get("rate_limit") or {}
                primary = rl.get("primary_window") or {}
                secondary = rl.get("secondary_window") or {}
                primary_used = int(primary.get("used_percent") or 0)
                secondary_used = int(secondary.get("used_percent") or 0)
                conn.execute(
                    """
                    INSERT INTO quota_snapshots (
                      timestamp,ts_epoch,email,plan,allowed,limit_reached,
                      primary_used_percent,primary_remaining_percent,primary_reset_at,
                      secondary_used_percent,secondary_remaining_percent,secondary_reset_at,
                      credits_balance,raw_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        now.isoformat(),
                        now.timestamp(),
                        email,
                        data.get("plan_type"),
                        1 if rl.get("allowed") else 0,
                        1 if rl.get("limit_reached") else 0,
                        primary_used,
                        max(0, 100 - primary_used),
                        epoch_to_local(primary.get("reset_at")),
                        secondary_used,
                        max(0, 100 - secondary_used),
                        epoch_to_local(secondary.get("reset_at")),
                        str((data.get("credits") or {}).get("balance", "")),
                        json.dumps(data, ensure_ascii=False),
                    ),
                )
                inserted += 1
            except (OSError, urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, KeyError) as exc:
                print(f"quota refresh failed for {path}: {exc}", file=sys.stderr)
    return inserted


def epoch_to_local(value):
    if not value:
        return ""
    return dt.datetime.fromtimestamp(int(value), LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def collect_forever():
    init_db()
    cfg = load_config()
    last_quota = 0
    while True:
        try:
            client = RespClient(cfg["cliproxy_host"], cfg["cliproxy_port"], cfg["management_key"])
            try:
                while True:
                    raw_items = client.rpop(100)
                    if raw_items:
                        inserted = insert_usage(raw_items)
                        if inserted:
                            print(f"inserted {inserted} usage events", flush=True)
                    now = time.time()
                    if now - last_quota >= cfg["quota_refresh_seconds"]:
                        refresh_quota(force=True)
                        last_quota = now
                    time.sleep(cfg["poll_interval_seconds"])
            finally:
                client.close()
        except Exception as exc:
            print(f"collector error: {exc}", file=sys.stderr, flush=True)
            time.sleep(5)


def range_bounds(name):
    now = dt.datetime.now(LOCAL_TZ)
    if name == "5h":
        start = now - dt.timedelta(hours=5)
    elif name == "1h":
        start = now - dt.timedelta(hours=1)
    elif name == "24h":
        start = now - dt.timedelta(hours=24)
    elif name == "7d":
        start = now - dt.timedelta(days=7)
    else:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(dt.timezone.utc).timestamp(), now.astimezone(dt.timezone.utc).timestamp()


def plain_api_key(value):
    if not value:
        return ""
    return str(value)


def api_key_meta(api_key_hash, raw_json):
    label = f"Key {api_key_hash or 'unknown'}"
    api_key = ""
    try:
        payload = json.loads(raw_json or "{}")
        api_key = plain_api_key(payload.get("api_key"))
        if api_key:
            label = api_key
    except (TypeError, json.JSONDecodeError):
        pass
    return {"api_key_hash": api_key_hash or "", "api_key_label": label, "api_key": api_key}


def api_key_meta_map(conn, start, end):
    rows = conn.execute(
        """
        SELECT api_key_hash, raw_json
        FROM usage_events
        WHERE ts_epoch BETWEEN ? AND ?
          AND COALESCE(api_key_hash, '') != ''
        ORDER BY ts_epoch DESC
        """,
        (start, end),
    ).fetchall()
    result = {}
    for row in rows:
        key_hash = row["api_key_hash"]
        if key_hash not in result:
            result[key_hash] = api_key_meta(key_hash, row["raw_json"])
    return result


def usage_where(api_key_hash="all"):
    if api_key_hash and api_key_hash != "all":
        return "ts_epoch BETWEEN ? AND ? AND api_key_hash = ?", True
    return "ts_epoch BETWEEN ? AND ?", False


def query_summary(range_name, api_key_hash="all"):
    start, end = range_bounds(range_name)
    where_sql, has_key_filter = usage_where(api_key_hash)
    params = (start, end, api_key_hash) if has_key_filter else (start, end)
    with db_connect() as conn:
        key_meta = api_key_meta_map(conn, start, end)
        total = conn.execute(
            f"""
            SELECT COUNT(*) requests,
                   COALESCE(SUM(total_tokens),0) total_tokens,
                   COALESCE(SUM(input_tokens),0) input_tokens,
                   COALESCE(SUM(output_tokens),0) output_tokens,
                   COALESCE(SUM(reasoning_tokens),0) reasoning_tokens,
                   COALESCE(SUM(cached_tokens),0) cached_tokens,
                   COALESCE(SUM(failed),0) failed
            FROM usage_events WHERE {where_sql}
            """,
            params,
        ).fetchone()
        accounts = conn.execute(
            f"""
            SELECT COALESCE(source, auth_index, 'unknown') account,
                   COUNT(*) requests,
                   COALESCE(SUM(total_tokens),0) total_tokens,
                   COALESCE(SUM(input_tokens),0) input_tokens,
                   COALESCE(SUM(output_tokens),0) output_tokens,
                   COALESCE(SUM(reasoning_tokens),0) reasoning_tokens,
                   COALESCE(SUM(failed),0) failed
            FROM usage_events WHERE {where_sql}
            GROUP BY account ORDER BY total_tokens DESC
            """,
            params,
        ).fetchall()
        models = conn.execute(
            f"""
            SELECT COALESCE(model, 'unknown') model,
                   COUNT(*) requests,
                   COALESCE(SUM(total_tokens),0) total_tokens,
                   COALESCE(SUM(failed),0) failed
            FROM usage_events WHERE {where_sql}
            GROUP BY model ORDER BY total_tokens DESC LIMIT 12
            """,
            params,
        ).fetchall()
        hours = conn.execute(
            f"""
            SELECT local_hour hour,
                   COUNT(*) requests,
                   COALESCE(SUM(total_tokens),0) total_tokens,
                   COALESCE(SUM(failed),0) failed
            FROM usage_events WHERE {where_sql}
            GROUP BY local_hour ORDER BY local_hour
            """,
            params,
        ).fetchall()
        api_keys = conn.execute(
            """
            SELECT api_key_hash,
                   COUNT(*) requests,
                   COALESCE(SUM(total_tokens),0) total_tokens,
                   COALESCE(SUM(input_tokens),0) input_tokens,
                   COALESCE(SUM(output_tokens),0) output_tokens,
                   COALESCE(SUM(reasoning_tokens),0) reasoning_tokens,
                   COALESCE(SUM(cached_tokens),0) cached_tokens,
                   COALESCE(SUM(failed),0) failed
            FROM usage_events
            WHERE ts_epoch BETWEEN ? AND ?
              AND COALESCE(api_key_hash, '') != ''
            GROUP BY api_key_hash
            ORDER BY total_tokens DESC
            """,
            (start, end),
        ).fetchall()
    api_key_items = []
    for row in api_keys:
        item = dict(row)
        item.update(key_meta.get(item["api_key_hash"]) or api_key_meta(item["api_key_hash"], None))
        api_key_items.append(item)
    return {
        "range": range_name,
        "selected_api_key": api_key_hash if api_key_hash else "all",
        "summary": dict(total),
        "accounts": [dict(x) for x in accounts],
        "models": [dict(x) for x in models],
        "hours": [dict(x) for x in hours],
        "api_keys": api_key_items,
    }


def latest_quotas(force=False):
    refresh_quota(force=force)
    with db_connect() as conn:
        rows = conn.execute(
            """
            SELECT q.* FROM quota_snapshots q
            JOIN (
              SELECT email, MAX(ts_epoch) ts FROM quota_snapshots GROUP BY email
            ) latest ON latest.email = q.email AND latest.ts = q.ts_epoch
            ORDER BY email
            """
        ).fetchall()
    return [dict(row) for row in rows]


def recent_requests(limit=100, api_key_hash="all"):
    where_sql = ""
    params = []
    if api_key_hash and api_key_hash != "all":
        where_sql = "WHERE api_key_hash = ?"
        params.append(api_key_hash)
    params.append(limit)
    with db_connect() as conn:
        rows = conn.execute(
            f"""
            SELECT timestamp, source, auth_index, model, endpoint, failed, latency_ms,
                   input_tokens, output_tokens, reasoning_tokens, cached_tokens, total_tokens,
                   request_id, api_key_hash, raw_json
            FROM usage_events {where_sql}
            ORDER BY ts_epoch DESC LIMIT ?
            """,
            params,
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["local_time"] = parse_rfc3339(item["timestamp"]).astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
        item.update(api_key_meta(item.get("api_key_hash"), item.pop("raw_json", None)))
        result.append(item)
    return result


def json_response(handler, payload, status=200):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        try:
            if parsed.path == "/":
                self.serve_html()
            elif parsed.path == "/api/summary":
                json_response(self, query_summary(qs.get("range", ["today"])[0], qs.get("api_key", ["all"])[0]))
            elif parsed.path == "/api/quota":
                json_response(self, {"quotas": latest_quotas(force=qs.get("force", ["0"])[0] == "1")})
            elif parsed.path == "/api/requests":
                limit = min(500, int(qs.get("limit", ["100"])[0]))
                json_response(self, {"requests": recent_requests(limit, qs.get("api_key", ["all"])[0])})
            elif parsed.path == "/api/health":
                json_response(self, {"ok": True, "db": DB_PATH, "auth_files": len(auth_files())})
            else:
                json_response(self, {"error": "not found"}, 404)
        except Exception as exc:
            json_response(self, {"error": str(exc)}, 500)

    def serve_html(self):
        body = DASHBOARD_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


DASHBOARD_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>CLIProxyAPI 用量统计</title>
  <style>
    :root { color-scheme: dark; --bg:#0d0c0b; --panel:#171411; --panel2:#1f1b17; --text:#f6f1ea; --muted:#a8a09a; --line:#34302b; --blue:#d6b66a; --green:#42d392; --red:#ff6b6b; --amber:#f5b84b; --shadow:rgba(0,0,0,.34); }
    * { box-sizing: border-box; }
    body { margin:0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:radial-gradient(circle at 20% 0%, #29231d 0, #11100e 36%, #0b0a09 100%); color:var(--text); }
    header { display:flex; align-items:center; justify-content:space-between; gap:16px; padding:18px 24px; border-bottom:1px solid var(--line); background:rgba(20,17,15,.92); position:sticky; top:0; z-index:2; backdrop-filter:blur(14px); }
    h1 { font-size:20px; margin:0; }
    main { padding:20px 24px 32px; max-width:1440px; margin:0 auto; }
    button, select { border:1px solid var(--line); background:#201c18; color:var(--text); border-radius:8px; padding:8px 10px; font-size:14px; }
    button:hover, select:hover { border-color:#5a5148; background:#28231f; }
    button.primary { background:linear-gradient(180deg,#d6b66a,#ad8435); color:#17120b; border-color:#d6b66a; font-weight:700; }
    .toolbar { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
    .grid { display:grid; gap:14px; }
    .kpis { grid-template-columns: repeat(5, minmax(150px, 1fr)); }
    .two { grid-template-columns: 1.2fr .8fr; margin-top:14px; }
    .panel { background:linear-gradient(180deg,var(--panel2),var(--panel)); border:1px solid var(--line); border-radius:10px; padding:14px; min-width:0; box-shadow:0 12px 34px var(--shadow); }
    .panel h2 { margin:0 0 12px; font-size:15px; }
    .kpi .label { color:var(--muted); font-size:12px; }
    .kpi .value { font-size:24px; font-weight:700; margin-top:6px; }
    .kpi .sub { color:var(--muted); font-size:12px; margin-top:4px; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { text-align:left; border-bottom:1px solid var(--line); padding:8px; white-space:nowrap; }
    th { color:var(--muted); font-weight:600; }
    tbody tr:hover { background:rgba(255,255,255,.035); }
    td.num, th.num { text-align:right; }
    .scroll { overflow:auto; max-height:420px; }
    .scroll::-webkit-scrollbar { width:10px; height:10px; }
    .scroll::-webkit-scrollbar-thumb { background:#3d3731; border-radius:999px; }
    .scroll::-webkit-scrollbar-track { background:#15120f; }
    .status { display:inline-flex; align-items:center; gap:6px; }
    .dot { width:8px; height:8px; border-radius:50%; display:inline-block; background:var(--green); }
    .dot.bad { background:var(--red); }
    .muted { color:var(--muted); }
    .loading-text { color:var(--blue); font-weight:600; }
    canvas { width:100%; height:260px; display:block; }
    .bar { height:9px; background:#332e29; border-radius:999px; overflow:hidden; min-width:90px; }
    .bar > span { display:block; height:100%; background:var(--green); }
    .bar > span.warn { background:var(--amber); }
    .bar > span.bad { background:var(--red); }
    @media (max-width: 900px) { .kpis, .two { grid-template-columns:1fr; } header { align-items:flex-start; flex-direction:column; } }
  </style>
</head>
<body>
  <header>
    <h1>CLIProxyAPI 用量统计</h1>
    <div class="toolbar">
      <select id="range">
        <option value="today">今天</option>
        <option value="1h">最近 1 小时</option>
        <option value="5h">最近 5 小时</option>
        <option value="24h">最近 24 小时</option>
        <option value="7d">最近 7 天</option>
      </select>
      <select id="apiKey">
        <option value="all">全部 API Key</option>
      </select>
      <button id="refresh">刷新</button>
      <button id="quota" class="primary">刷新余量</button>
      <span id="updated" class="muted"></span>
    </div>
  </header>
  <main>
    <section class="grid kpis">
      <div class="panel kpi"><div class="label">请求/任务数</div><div class="value" id="kReq">0</div><div class="sub" id="kFail">失败 0</div></div>
      <div class="panel kpi"><div class="label">总 Tokens</div><div class="value" id="kTok">0</div><div class="sub">输入 + 输出 + 推理</div></div>
      <div class="panel kpi"><div class="label">输入 Tokens</div><div class="value" id="kIn">0</div><div class="sub">含缓存命中另计</div></div>
      <div class="panel kpi"><div class="label">输出 Tokens</div><div class="value" id="kOut">0</div><div class="sub">模型回复</div></div>
      <div class="panel kpi"><div class="label">推理 Tokens</div><div class="value" id="kReason">0</div><div class="sub">reasoning</div></div>
    </section>
    <section class="grid two">
      <div class="panel"><h2>按小时消耗</h2><canvas id="hourChart" width="900" height="260"></canvas></div>
      <div class="panel"><h2>模型消耗</h2><canvas id="modelChart" width="520" height="260"></canvas></div>
    </section>
    <section class="panel" style="margin-top:14px"><h2>API Key 总用量</h2><div class="scroll"><table><thead><tr><th>API Key</th><th class="num">请求</th><th class="num">总 Token</th><th class="num">输入</th><th class="num">输出</th><th class="num">推理</th><th class="num">缓存</th><th class="num">失败</th></tr></thead><tbody id="apiKeys"></tbody></table></div></section>
    <section class="grid two">
      <div class="panel"><h2>账号消耗</h2><div class="scroll"><table><thead><tr><th>账号</th><th class="num">请求</th><th class="num">总 Token</th><th class="num">输入</th><th class="num">输出</th><th class="num">推理</th><th class="num">失败</th></tr></thead><tbody id="accounts"></tbody></table></div></div>
      <div class="panel"><h2>账号余量</h2><div class="scroll"><table><thead><tr><th>账号</th><th>状态</th><th>5h 剩余</th><th>7d 剩余</th><th>重置时间</th></tr></thead><tbody id="quotas"></tbody></table></div></div>
    </section>
    <section class="panel" style="margin-top:14px"><h2>最近每次请求/任务</h2><div class="scroll"><table><thead><tr><th>时间</th><th>API Key</th><th>账号</th><th>模型</th><th class="num">总 Token</th><th class="num">输入</th><th class="num">输出</th><th class="num">推理</th><th class="num">耗时</th><th>状态</th></tr></thead><tbody id="requests"></tbody></table></div></section>
  </main>
<script>
const nf = new Intl.NumberFormat('zh-CN');
const $ = id => document.getElementById(id);
function fmt(n){ return nf.format(n || 0); }
function esc(s){ return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
async function getJSON(url){ const r = await fetch(url); if(!r.ok) throw new Error(await r.text()); return r.json(); }
function keyLabel(k){ return k.api_key_label || k.api_key || ('Key ' + (k.api_key_hash || 'unknown')); }
function updateApiKeySelect(apiKeys, selected){
  const select = $('apiKey');
  const exists = selected === 'all' || apiKeys.some(k => k.api_key_hash === selected);
  const nextValue = exists ? selected : 'all';
  select.innerHTML = '<option value="all">全部 API Key</option>' + apiKeys.map(k => `<option value="${esc(k.api_key_hash)}">${esc(keyLabel(k))}</option>`).join('');
  select.value = nextValue;
  return exists;
}
let loadSeq = 0;
function setLoading(loading){
  ['range', 'apiKey', 'refresh', 'quota'].forEach(id => { $(id).disabled = loading; });
  $('updated').className = loading ? 'loading-text' : 'muted';
  if (loading) $('updated').textContent = '加载中...';
}
function drawBars(canvas, rows, labelKey, valueKey, color){
  const ctx = canvas.getContext('2d'), w = canvas.width, h = canvas.height;
  ctx.clearRect(0,0,w,h); ctx.font = '12px -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif';
  const pad = {l:52,r:18,t:12,b:44}; const max = Math.max(1, ...rows.map(r => Number(r[valueKey] || 0)));
  const bw = Math.max(12, (w-pad.l-pad.r) / Math.max(1, rows.length) * .62);
  rows.forEach((r,i) => {
    const x = pad.l + i * ((w-pad.l-pad.r) / Math.max(1, rows.length)) + bw*.3;
    const bh = (h-pad.t-pad.b) * Number(r[valueKey] || 0) / max;
    const y = h-pad.b-bh;
    ctx.fillStyle = color; ctx.fillRect(x,y,bw,bh);
    ctx.fillStyle = '#a8a09a'; ctx.textAlign = 'center';
    const label = String(r[labelKey] || '').slice(-5);
    ctx.fillText(label, x+bw/2, h-18);
    if (bh > 18) { ctx.fillStyle = '#f6f1ea'; ctx.fillText(fmt(r[valueKey]), x+bw/2, y-5); }
  });
  ctx.strokeStyle = '#34302b'; ctx.beginPath(); ctx.moveTo(pad.l,h-pad.b); ctx.lineTo(w-pad.r,h-pad.b); ctx.stroke();
}
function drawHorizontal(canvas, rows){
  const ctx = canvas.getContext('2d'), w = canvas.width, h = canvas.height;
  ctx.clearRect(0,0,w,h); ctx.font = '12px -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif';
  const top = 12, rowH = 30, max = Math.max(1, ...rows.map(r => Number(r.total_tokens || 0)));
  rows.slice(0,8).forEach((r,i) => {
    const y = top + i * rowH; const labelW = 150; const barW = (w-labelW-90) * Number(r.total_tokens || 0) / max;
    ctx.fillStyle = '#cfc6bc'; ctx.textAlign='left'; ctx.fillText(String(r.model || 'unknown').slice(0,22), 8, y+18);
    ctx.fillStyle = '#42d392'; ctx.fillRect(labelW, y+6, barW, 14);
    ctx.fillStyle = '#a8a09a'; ctx.fillText(fmt(r.total_tokens), labelW + barW + 8, y+18);
  });
}
function quotaBar(v){
  const cls = v <= 10 ? 'bad' : (v <= 30 ? 'warn' : '');
  return `<div class="bar"><span class="${cls}" style="width:${Math.max(0, Math.min(100, v))}%"></span></div><span>${v}%</span>`;
}
async function load(forceQuota=false){
  const seq = ++loadSeq;
  setLoading(true);
  const range = $('range').value;
  const apiKey = $('apiKey').value || 'all';
  const query = 'range=' + encodeURIComponent(range) + '&api_key=' + encodeURIComponent(apiKey);
  try {
    const [summary, quota, reqs] = await Promise.all([
      getJSON('/api/summary?' + query),
      getJSON('/api/quota' + (forceQuota ? '?force=1' : '')),
      getJSON('/api/requests?limit=120&api_key=' + encodeURIComponent(apiKey))
    ]);
    if (seq !== loadSeq) return;
    if (!updateApiKeySelect(summary.api_keys || [], summary.selected_api_key || 'all')) {
      setLoading(false);
      return load(forceQuota);
    }
    const s = summary.summary;
    $('kReq').textContent = fmt(s.requests); $('kFail').textContent = '失败 ' + fmt(s.failed);
    $('kTok').textContent = fmt(s.total_tokens); $('kIn').textContent = fmt(s.input_tokens);
    $('kOut').textContent = fmt(s.output_tokens); $('kReason').textContent = fmt(s.reasoning_tokens);
    $('apiKeys').innerHTML = (summary.api_keys || []).map(k => `<tr><td>${esc(keyLabel(k))}</td><td class="num">${fmt(k.requests)}</td><td class="num">${fmt(k.total_tokens)}</td><td class="num">${fmt(k.input_tokens)}</td><td class="num">${fmt(k.output_tokens)}</td><td class="num">${fmt(k.reasoning_tokens)}</td><td class="num">${fmt(k.cached_tokens)}</td><td class="num">${fmt(k.failed)}</td></tr>`).join('');
    $('accounts').innerHTML = summary.accounts.map(a => `<tr><td>${esc(a.account)}</td><td class="num">${fmt(a.requests)}</td><td class="num">${fmt(a.total_tokens)}</td><td class="num">${fmt(a.input_tokens)}</td><td class="num">${fmt(a.output_tokens)}</td><td class="num">${fmt(a.reasoning_tokens)}</td><td class="num">${fmt(a.failed)}</td></tr>`).join('');
    $('quotas').innerHTML = quota.quotas.map(q => `<tr><td>${esc(q.email)}</td><td><span class="status"><span class="dot ${q.allowed ? '' : 'bad'}"></span>${q.allowed ? '可用' : '受限'}</span></td><td>${quotaBar(q.primary_remaining_percent)}</td><td>${quotaBar(q.secondary_remaining_percent)}</td><td><div>${esc(q.primary_reset_at)}</div><div class="muted">${esc(q.secondary_reset_at)}</div></td></tr>`).join('');
    $('requests').innerHTML = reqs.requests.map(r => `<tr><td>${esc(r.local_time)}</td><td>${esc(keyLabel(r))}</td><td>${esc(r.source || r.auth_index)}</td><td>${esc(r.model)}</td><td class="num">${fmt(r.total_tokens)}</td><td class="num">${fmt(r.input_tokens)}</td><td class="num">${fmt(r.output_tokens)}</td><td class="num">${fmt(r.reasoning_tokens)}</td><td class="num">${fmt(r.latency_ms)}ms</td><td>${r.failed ? '失败' : '成功'}</td></tr>`).join('');
    drawBars($('hourChart'), summary.hours, 'hour', 'total_tokens', '#d6b66a');
    drawHorizontal($('modelChart'), summary.models);
    $('updated').textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN');
  } catch (err) {
    if (seq === loadSeq) {
      console.error(err);
      $('updated').textContent = '加载失败';
    }
  } finally {
    if (seq === loadSeq) setLoading(false);
  }
}
$('refresh').onclick = () => load(false);
$('quota').onclick = () => load(true);
$('range').onchange = () => load(false);
$('apiKey').onchange = () => load(false);
load(false); setInterval(() => load(false), 30000);
</script>
</body>
</html>
"""


def serve():
    init_db()
    cfg = load_config()
    server = ThreadingHTTPServer((cfg["dashboard_host"], int(cfg["dashboard_port"])), DashboardHandler)
    print(f"dashboard listening on http://{cfg['dashboard_host']}:{cfg['dashboard_port']}", flush=True)
    server.serve_forever()


def print_report(range_name):
    init_db()
    summary = query_summary(range_name)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("collect")
    sub.add_parser("serve")
    quota_p = sub.add_parser("quota")
    quota_p.add_argument("--force", action="store_true")
    report_p = sub.add_parser("report")
    report_p.add_argument("range", choices=["today", "1h", "5h", "24h", "7d"])
    args = parser.parse_args()
    if args.cmd == "init":
        init_db()
        load_config()
        print(DB_PATH)
    elif args.cmd == "collect":
        collect_forever()
    elif args.cmd == "serve":
        serve()
    elif args.cmd == "quota":
        init_db()
        print(json.dumps({"quotas": latest_quotas(force=args.force)}, ensure_ascii=False, indent=2))
    elif args.cmd == "report":
        print_report(args.range)


if __name__ == "__main__":
    main()
