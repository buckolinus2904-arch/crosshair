"""Crossify Discover API for Vercel (Python serverless, no dependencies).
Storage: Upstash Redis over REST. Env vars (set automatically when you add Upstash from the
Vercel Marketplace): KV_REST_API_URL + KV_REST_API_TOKEN  (or UPSTASH_REDIS_REST_URL/_TOKEN).
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler

MAX_BODY = 64 * 1024
MAX_LAYERS = 20
MAX_ENTRIES = 1000
UPLOADS_PER_HOUR = 10
HIDE_AT_REPORTS = 5
HKEY = "crossify:items"
SHAPES = ["crosshair", "t-form", "x", "dot", "circle", "square"]
INTS = {"length": (1, 50), "width": (1, 20), "spacing": (0, 40), "radius": (0, 10),
        "outline": (0, 5), "opacity": (5, 100), "x": (-50, 50), "y": (-50, 50),
        "rot": (-180, 180), "rspeed": (1, 10)}
DEFAULTS = {"length": 14, "width": 4, "spacing": 6, "radius": 0, "outline": 1, "opacity": 100,
            "x": 0, "y": 0, "rot": 0, "rspeed": 5}
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def redis(*cmd):
    url = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
    tok = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
    if not url or not tok:
        raise RuntimeError("redis not configured")
    req = urllib.request.Request(url, data=json.dumps(list(cmd)).encode(),
                                 headers={"Authorization": "Bearer " + tok})
    with urllib.request.urlopen(req, timeout=8) as r:
        out = json.loads(r.read())
    if "error" in out:
        raise RuntimeError(out["error"])
    return out["result"]


def text(v, n):
    if not isinstance(v, str):
        return ""
    return "".join(ch for ch in v if ch.isprintable()).strip()[:n]


def clean_layers(raw):
    if not isinstance(raw, list) or not raw:
        raise ValueError("layers must be a non-empty list")
    out = []
    for x in raw[:MAX_LAYERS]:
        if not isinstance(x, dict):
            raise ValueError("bad layer")
        L = {"shape": x.get("shape") if x.get("shape") in SHAPES else "crosshair"}
        for k, (lo, hi) in INTS.items():
            v = x.get(k, DEFAULTS[k])
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
                v = DEFAULTS[k]
            L[k] = int(max(lo, min(hi, v)))
        c = x.get("color")
        L["color"] = c if isinstance(c, str) and HEX_RE.match(c) else "#ffffff"
        for k, d in (("filled", True), ("visible", True), ("rainbow", False)):
            L[k] = bool(x.get(k, d))
        L["name"] = text(x.get("name"), 30) or "Layer"
        out.append(L)
    return out


def hsh(t):
    return hashlib.sha256(t.encode()).hexdigest()


def public(e):
    return {"id": e["id"], "name": e["name"], "author": e["author"], "ts": e["ts"],
            "likes": len(e["likes"]), "downloads": e["downloads"], "layers": e["layers"]}


class Err(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg


def get_entry(eid):
    raw = redis("HGET", HKEY, eid)
    if not raw:
        raise Err(404, "not found")
    return json.loads(raw)


def put_entry(e):
    redis("HSET", HKEY, e["id"], json.dumps(e))


def handle(method, parts, qs, ip, body_fn):
    if not parts:
        if method == "GET":
            q = text((qs.get("q") or [""])[0], 40).lower()
            sort = (qs.get("sort") or ["popular"])[0]
            try:
                limit = max(1, min(int((qs.get("limit") or ["40"])[0]), 100))
            except ValueError:
                limit = 40
            flat = redis("HGETALL", HKEY) or []
            items = [json.loads(flat[i + 1]) for i in range(0, len(flat), 2)]
            items = [e for e in items if len(e["reports"]) < HIDE_AT_REPORTS
                     and (not q or q in e["name"].lower() or q in e["author"].lower())]
            key = (lambda e: -e["ts"]) if sort == "new" else \
                  (lambda e: (-len(e["likes"]) - e["downloads"] * 0.5, -e["ts"]))
            items.sort(key=key)
            return 200, {"items": [public(e) for e in items[:limit]]}
        if method == "POST":
            d = body_fn()
            rk = "crossify:rate:" + hsh(ip)[:16]
            n = redis("INCR", rk)
            if n == 1:
                redis("EXPIRE", rk, 3600)
            if n > UPLOADS_PER_HOUR:
                raise Err(429, "upload limit reached, try again later")
            if redis("HLEN", HKEY) >= MAX_ENTRIES:
                raise Err(507, "server is full")
            name = text(d.get("name"), 40)
            if not name:
                raise Err(400, "name required")
            try:
                layers = clean_layers(d.get("layers"))
            except ValueError as ex:
                raise Err(400, str(ex))
            eid, token = secrets.token_hex(6), secrets.token_urlsafe(18)
            put_entry({"id": eid, "name": name, "author": text(d.get("author"), 24) or "anonymous",
                       "ts": time.time(), "layers": layers, "token": hsh(token),
                       "likes": [], "downloads": 0, "reports": []})
            return 201, {"id": eid, "token": token}
        raise Err(405, "method not allowed")

    if not ID_RE.match(parts[0]):
        raise Err(400, "bad id")
    eid = parts[0]

    def owned(d):
        e = get_entry(eid)
        tok = d.get("token")
        if not isinstance(tok, str) or not hmac.compare_digest(hsh(tok), e["token"]):
            raise Err(403, "not your crosshair")
        return e

    if len(parts) == 1 and method == "PUT":
        d = body_fn(); e = owned(d)
        e["name"] = text(d.get("name"), 40) or e["name"]
        e["author"] = text(d.get("author"), 24) or e["author"]
        try:
            e["layers"] = clean_layers(d.get("layers"))
        except ValueError as ex:
            raise Err(400, str(ex))
        put_entry(e)
        return 200, {"ok": True}
    if len(parts) == 1 and method == "DELETE":
        owned(body_fn())
        redis("HDEL", HKEY, eid)
        return 200, {"ok": True}
    if len(parts) == 2 and method == "POST" and parts[1] in ("like", "download", "report"):
        d = body_fn(); e = get_entry(eid)
        cid = text(d.get("client_id"), 64)
        if not ID_RE.match(cid):
            raise Err(400, "client_id required")
        if parts[1] == "like":
            e["likes"].remove(cid) if cid in e["likes"] else e["likes"].append(cid)
        elif parts[1] == "report":
            if cid not in e["reports"]:
                e["reports"].append(cid)
        else:
            e["downloads"] += 1
        put_entry(e)
        return 200, {"likes": len(e["likes"]), "downloads": e["downloads"]}
    raise Err(404, "not found")


class handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise Err(413, "too large")
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise Err(400, "invalid json")
        if not isinstance(d, dict):
            raise Err(400, "invalid body")
        return d

    def _run(self, method):
        try:
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            if "_p" in qs:
                parts = [p for p in qs["_p"][0].split("/") if p]
            else:
                parts = [p for p in u.path.split("/") if p][2:]
            ip = (self.headers.get("x-forwarded-for") or self.client_address[0]).split(",")[0].strip()
            code, obj = handle(method, parts, qs, ip, self._body)
        except Err as e:
            code, obj = e.code, {"error": e.msg}
        except Exception:
            code, obj = 500, {"error": "server error"}
        self._send(code, obj)

    def do_GET(self): self._run("GET")
    def do_POST(self): self._run("POST")
    def do_PUT(self): self._run("PUT")
    def do_DELETE(self): self._run("DELETE")
