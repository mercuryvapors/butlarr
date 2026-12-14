#!/usr/bin/env python3
"""Butlarr web UI - dashboard and settings."""
from __future__ import annotations

import base64
import binascii
import html
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlparse

import yaml
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from butlarr import bit_depth, is_forced, is_hdr, norm_lang

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("BUTLARR_CONFIG", "/config/config.yaml"))
BACKUP_DIR = CONFIG_PATH.parent / "backups"

# Optional login. Set BUTLARR_PASSWORD (and optionally BUTLARR_USER) on the container.
AUTH_USER = os.environ.get("BUTLARR_USER", "admin")
AUTH_PASS = os.environ.get("BUTLARR_PASSWORD", "")
SECRET_FIELDS = ("radarr_key", "sonarr_key", "tdarr_key")

templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.globals["auth_enabled"] = bool(AUTH_PASS)
app = FastAPI(title="Butlarr", docs_url=None, redoc_url=None, openapi_url=None)

if not AUTH_PASS:
    print("WARNING: BUTLARR_PASSWORD is not set - the web UI has no login.", file=sys.stderr)


def _auth_ok(header: str) -> bool:
    if not header.lower().startswith("basic "):
        return False
    try:
        user, _, pw = base64.b64decode(header[6:]).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    return (secrets.compare_digest(user.encode(), AUTH_USER.encode())
            and secrets.compare_digest(pw.encode(), AUTH_PASS.encode()))


@app.middleware("http")
async def guard(request: Request, call_next):
    if AUTH_PASS and not _auth_ok(request.headers.get("authorization", "")):
        return Response("Login required", status_code=401,
                        headers={"WWW-Authenticate": 'Basic realm="Butlarr"'})
    # Block form posts that come from another website (CSRF)
    if request.method == "POST":
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            return Response("Cross-site request blocked", status_code=403)
    return await call_next(request)


def expand(o):
    if isinstance(o, dict):
        return {k: expand(v) for k, v in o.items()}
    if isinstance(o, list):
        return [expand(v) for v in o]
    if isinstance(o, str):
        return os.path.expandvars(o)
    return o


def load_raw_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    return yaml.safe_load(CONFIG_PATH.read_text()) or {}


def load_config() -> dict:
    return expand(load_raw_config())


def write_config(cfg: dict) -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if CONFIG_PATH.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(CONFIG_PATH, BACKUP_DIR / f"config.{stamp}.yaml")
    tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    tmp.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True))
    tmp.replace(CONFIG_PATH)


def get_db_path(cfg: dict) -> str:
    return cfg.get("remediation", {}).get("db", "/config/butlarr.db")


def read_stats(cfg: dict) -> dict:
    stats = {"total": 0, "ok": 0, "fixable": 0, "blocked": 0}
    db_path = get_db_path(cfg)
    if not Path(db_path).exists():
        return stats

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT status, COUNT(*) AS n FROM audit GROUP BY status").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        con.close()

    for r in rows:
        stats["total"] += r["n"]
        stats[r["status"]] = stats.get(r["status"], 0) + r["n"]
    return stats


def list_to_csv(value) -> str:
    return ", ".join(str(x) for x in (value or []))


def csv_list(value: str, cast=str) -> list:
    out = []
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(cast(part))
        except ValueError:
            pass
    return out


def parse_bool(value) -> bool:
    return value == "on"


def form_state(cfg: dict) -> dict:
    std = cfg.get("standard", {})
    vid = std.get("video", {})
    aud = std.get("audio", {})
    sub = std.get("subtitles", {})
    pol = cfg.get("policies", {})
    rem = cfg.get("remediation", {})
    bitrates = rem.get("ac3_bitrate", {})
    arr = {a.get("kind"): a for a in cfg.get("arr", [])}
    td = cfg.get("tdarr", {})

    # API keys are never sent back to the browser; only whether one is saved.
    return {
        "paths": "\n".join(cfg.get("paths", [])),
        "trash": cfg.get("trash", ""),
        "video_codecs": list_to_csv(vid.get("allowed_codecs")),
        "allow_hdr": vid.get("allow_hdr", False),
        "max_bit_depth": vid.get("max_bit_depth", 8),
        "audio_codecs": list_to_csv(aud.get("allowed_codecs")),
        "audio_languages": list_to_csv(aud.get("allowed_languages")),
        "audio_channels": list_to_csv(aud.get("allowed_channels")),
        "require_tagged_language": aud.get("require_tagged_language", True),
        "retag_untagged_to_english": aud.get("retag_untagged_to_english", True),
        "subtitle_mode": sub.get("mode", "forced_english_only"),
        "policy_VIDEO_CODEC": pol.get("VIDEO_CODEC", "tdarr"),
        "policy_BIT_DEPTH": pol.get("BIT_DEPTH", "tdarr"),
        "policy_HDR": pol.get("HDR", "redownload"),
        "ac3_bitrate_6": bitrates.get("6", "640k"),
        "ac3_bitrate_2": bitrates.get("2", "224k"),
        "max_fix_workers": rem.get("max_fix_workers", 1),
        "skip_if_in_arr_queue": rem.get("skip_if_in_arr_queue", True),
        "radarr_url": arr.get("movie", {}).get("url", ""),
        "radarr_key_set": bool(arr.get("movie", {}).get("api_key")),
        "sonarr_url": arr.get("series", {}).get("url", ""),
        "sonarr_key_set": bool(arr.get("series", {}).get("api_key")),
        "tdarr_mode": td.get("mode", "none"),
        "tdarr_url": td.get("server_url", ""),
        "tdarr_key_set": bool(td.get("api_key")),
        "tdarr_stack": td.get("stack", ""),
        "tdarr_endpoint": td.get("queue_endpoint", ""),
    }


def config_from_form(form) -> dict:
    # Start from the file as written (not env-expanded) so ${VARS} survive a save.
    cfg = load_raw_config()

    cfg["paths"] = [p.strip() for p in (form.get("paths") or "").splitlines() if p.strip()]
    cfg["trash"] = (form.get("trash") or "").strip()

    std = cfg.setdefault("standard", {})
    vid = std.setdefault("video", {})
    vid["allowed_codecs"] = csv_list(form.get("video_codecs"), str) or ["hevc"]
    vid["allow_hdr"] = parse_bool(form.get("allow_hdr"))
    try:
        vid["max_bit_depth"] = int(form.get("max_bit_depth") or 8)
    except ValueError:
        vid["max_bit_depth"] = 8

    aud = std.setdefault("audio", {})
    aud["allowed_codecs"] = csv_list(form.get("audio_codecs"), str) or ["ac3"]
    aud["allowed_languages"] = csv_list(form.get("audio_languages"), str) or ["eng"]
    aud["allowed_channels"] = csv_list(form.get("audio_channels"), int) or [2, 6]
    aud["require_tagged_language"] = parse_bool(form.get("require_tagged_language"))
    aud["retag_untagged_to_english"] = parse_bool(form.get("retag_untagged_to_english"))

    sub = std.setdefault("subtitles", {})
    mode = form.get("subtitle_mode")
    sub["mode"] = mode if mode in ("forced_english_only", "strip_all", "keep_all") else "forced_english_only"

    pol = cfg.setdefault("policies", {})
    for code in ("VIDEO_CODEC", "BIT_DEPTH", "HDR"):
        val = form.get(f"policy_{code}")
        if val in ("tdarr", "redownload", "review"):
            pol[code] = val

    rem = cfg.setdefault("remediation", {})
    bitrates = rem.setdefault("ac3_bitrate", {})
    bitrates["6"] = (form.get("ac3_bitrate_6") or "640k").strip()
    bitrates["2"] = (form.get("ac3_bitrate_2") or "224k").strip()
    try:
        rem["max_fix_workers"] = max(1, int(form.get("max_fix_workers") or 1))
    except ValueError:
        rem["max_fix_workers"] = 1
    rem["skip_if_in_arr_queue"] = parse_bool(form.get("skip_if_in_arr_queue"))

    # A blank key field means "keep the saved key". Clearing the URL removes the entry.
    old_arr = {a.get("kind"): a for a in cfg.get("arr", [])}
    arr = [a for a in cfg.get("arr", []) if a.get("kind") not in ("movie", "series")]
    for name, kind, url_key, key_key in (
        ("radarr", "movie", "radarr_url", "radarr_key"),
        ("sonarr", "series", "sonarr_url", "sonarr_key"),
    ):
        url = (form.get(url_key) or "").strip()
        key = (form.get(key_key) or "").strip() or old_arr.get(kind, {}).get("api_key", "")
        if url and key:
            arr.append({"name": name, "kind": kind, "url": url, "api_key": key})
    cfg["arr"] = arr

    td = cfg.setdefault("tdarr", {})
    td["mode"] = form.get("tdarr_mode") if form.get("tdarr_mode") in ("none", "api", "webhook") else "none"
    td["server_url"] = (form.get("tdarr_url") or "").strip()
    td["api_key"] = (form.get("tdarr_key") or "").strip() or td.get("api_key", "")
    td["stack"] = (form.get("tdarr_stack") or "").strip()
    td["queue_endpoint"] = (form.get("tdarr_endpoint") or "").strip()

    return cfg


def redacted(cfg: dict) -> dict:
    """Copy of the config with every api_key hidden."""
    if isinstance(cfg, dict):
        return {k: ("********" if k == "api_key" and v else redacted(v)) for k, v in cfg.items()}
    if isinstance(cfg, list):
        return [redacted(v) for v in cfg]
    return cfg


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, msg: str = ""):
    cfg = load_config()
    return templates.TemplateResponse(request, "dashboard.html", {
        "msg": msg,
        "stats": read_stats(cfg),
        "paths": cfg.get("paths", []),
        "config_path": str(CONFIG_PATH),
        "log_tail": read_log_tail(),
    })


def read_log_tail(lines: int = 15) -> str:
    log_path = CONFIG_PATH.parent / "audit.log"
    if not log_path.exists():
        return ""
    with open(log_path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 8192))
        text = f.read().decode("utf-8", "replace")
    return "\n".join(text.splitlines()[-lines:])


def stream_summary(probe_json: str | None) -> dict:
    """Short description of what is inside a file, for the results table."""
    out = {"video": "", "audio": [], "subs": []}
    if not probe_json:
        return out
    try:
        streams = json.loads(probe_json).get("streams") or []
    except ValueError:
        return out
    for s in streams:
        kind = s.get("codec_type")
        codec = s.get("codec_name") or "?"
        if kind == "video" and not out["video"] and (s.get("width") or 0) > 0 \
                and not (s.get("disposition") or {}).get("attached_pic"):
            parts = [codec, f"{bit_depth(s) or '?'}-bit"]
            if is_hdr(s):
                parts.append("HDR")
            if s.get("height"):
                parts.append(f"{s['height']}p")
            out["video"] = " ".join(parts)
        elif kind == "audio":
            out["audio"].append(f"{codec} {s.get('channels') or '?'}ch {norm_lang(s)}")
        elif kind == "subtitle":
            out["subs"].append(f"{norm_lang(s)}{' forced' if is_forced(s) else ''} ({codec})")
    return out


def short_path(path: str, roots: list[str]) -> str:
    for r in roots:
        r = r.rstrip("/") + "/"
        if path.startswith(r):
            return path[len(r):]
    return path


PAGE_SIZE = 100


@app.get("/results", response_class=HTMLResponse)
def results_page(request: Request, status: str = "", q: str = "", page: int = 1):
    cfg = load_config()
    db_path = get_db_path(cfg)
    rows, total = [], 0
    page = max(1, page)
    if status not in ("", "ok", "fixable", "blocked"):
        status = ""

    if Path(db_path).exists():
        where, params = [], []
        if status:
            where.append("a.status = ?")
            params.append(status)
        if q:
            where.append("a.path LIKE ?")
            params.append(f"%{q}%")
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        con = sqlite3.connect(db_path)
        con.row_factory = sqlite3.Row
        try:
            total = con.execute(f"SELECT COUNT(*) FROM audit a {clause}", params).fetchone()[0]
            found = con.execute(
                f"SELECT a.path, a.status, a.violations, a.actions, a.plan, p.probe "
                f"FROM audit a LEFT JOIN probe p ON p.path = a.path {clause} "
                f"ORDER BY a.path LIMIT ? OFFSET ?",
                params + [PAGE_SIZE, (page - 1) * PAGE_SIZE],
            ).fetchall()
        except sqlite3.Error:
            found = []
        finally:
            con.close()

        roots = cfg.get("paths", [])
        for r in found:
            try:
                violations = json.loads(r["violations"] or "[]")
                actions = json.loads(r["actions"] or "[]")
                plan = json.loads(r["plan"] or "{}")
            except ValueError:
                violations, actions, plan = [], [], {}
            rows.append({
                "path": r["path"],
                "name": short_path(r["path"], roots),
                "status": r["status"],
                "violations": violations,
                "actions": actions if violations else [],
                "reason": plan.get("reason") or plan.get("error") or "",
                "streams": stream_summary(r["probe"]),
            })

    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    return templates.TemplateResponse(request, "results.html", {
        "rows": rows, "total": total, "status": status, "q": q,
        "page": page, "pages": pages, "stats": read_stats(cfg),
    })


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, msg: str = ""):
    cfg = load_config()
    return templates.TemplateResponse(request, "settings.html", {
        "msg": msg,
        "state": form_state(cfg),
        "config_path": str(CONFIG_PATH),
    })


@app.post("/settings")
async def settings_save(request: Request):
    form = await request.form()
    try:
        cfg = config_from_form(form)
        write_config(cfg)
        return RedirectResponse("/settings?msg=Saved", status_code=303)
    except Exception as exc:
        return RedirectResponse(f"/settings?msg={quote('Error: ' + str(exc))}", status_code=303)


@app.get("/config.yaml", response_class=HTMLResponse)
def view_raw_config():
    text = yaml.safe_dump(redacted(load_raw_config()), sort_keys=False, allow_unicode=True)
    body = html.escape(text)
    return HTMLResponse(
        "<html><head><title>Butlarr config.yaml</title></head>"
        "<body style='background:#14161a;color:#e6e6e6;padding:2rem'>"
        "<p style='font:13px system-ui;color:#9aa4b2'>API keys are hidden.</p>"
        f"<pre style='font:13px ui-monospace,monospace'>{body}</pre></body></html>"
    )


@app.post("/jobs/audit")
async def job_audit(request: Request):
    form = await request.form()
    try:
        limit = max(0, int(form.get("limit") or 0))
    except ValueError:
        limit = 0
    try:
        workers = max(1, min(int(form.get("workers") or 4), 32))
    except ValueError:
        workers = 4

    log_path = CONFIG_PATH.parent / "audit.log"
    cmd = [
        sys.executable, str(APP_DIR / "butlarr.py"),
        "--config", str(CONFIG_PATH),
        "audit",
        "--workers", str(workers),
        "--limit", str(limit),
    ]
    with open(log_path, "a") as log:
        subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    return RedirectResponse("/?msg=" + quote("Audit started - check audit.log"), status_code=303)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8181)
