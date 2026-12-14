#!/usr/bin/env python3
"""Butlarr - audit a media library against a strict standard (read-only)."""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

MEDIA_EXT = {".mkv", ".mp4", ".avi", ".m2ts", ".ts", ".mov", ".webm"}
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
LANG_ALIASES = {"en": "eng", "english": "eng", "": "und"}


def load_config(path: str) -> dict:
    def expand(o):
        if isinstance(o, dict):
            return {k: expand(v) for k, v in o.items()}
        if isinstance(o, list):
            return [expand(v) for v in o]
        if isinstance(o, str):
            return os.path.expandvars(o)
        return o

    p = Path(path)
    if not p.exists():
        return {}
    return expand(yaml.safe_load(p.read_text()) or {})


def ffprobe_json(path: str):
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=300
        )
        if r.returncode != 0:
            return None, (r.stderr or "ffprobe failed")[-500:]
        return json.loads(r.stdout), None
    except Exception as e:
        return None, str(e)


def is_hdr(v: dict) -> bool:
    if not v:
        return False
    if (v.get("codec_name") or "").lower() in ("dvhe", "dvh1"):
        return True
    if v.get("dv_profile") or v.get("dv_vendor"):
        return True
    tr = (v.get("color_transfer") or "").lower()
    cp = (v.get("color_primaries") or "").lower()
    if tr in HDR_TRANSFERS:
        return True
    if cp == "bt2020" and tr not in ("", "bt709", "unknown", "smpte170m"):
        return True
    for sd in v.get("side_data_list") or []:
        blob = json.dumps(sd).lower()
        if any(k in blob for k in ("mastering", "light level", "dolby", "dovi")):
            return True
    return False


def bit_depth(v: dict) -> int:
    """Video bit depth. ffprobe often omits bits_per_raw_sample for HEVC,
    so fall back to the pixel format (yuv420p10le -> 10, yuv420p -> 8)."""
    try:
        bd = int(v.get("bits_per_raw_sample"))
        if bd > 0:
            return bd
    except (TypeError, ValueError):
        pass
    pf = (v.get("pix_fmt") or "").lower()
    for suffix, depth in (("16le", 16), ("16be", 16), ("12le", 12),
                          ("12be", 12), ("10le", 10), ("10be", 10)):
        if pf.endswith(suffix):
            return depth
    return 8 if pf else 0


def norm_lang(s: dict) -> str:
    raw = (s.get("tags") or {}).get("language")
    raw = (raw or "").strip().lower()
    return LANG_ALIASES.get(raw, raw or "und")


def is_forced(s: dict) -> bool:
    # ffprobe reports forced subtitles as disposition.forced == 1
    return bool((s.get("disposition") or {}).get("forced"))


@dataclass
class Violation:
    code: str
    stream: str
    detail: str


def viol_dicts(violations: list[Violation]) -> list[dict]:
    return [{"code": v.code, "stream": v.stream, "detail": v.detail} for v in violations]


def audit_probe(probe: dict, std: dict) -> list[Violation]:
    streams = probe.get("streams") or []
    vids = [
        s for s in streams
        if s.get("codec_type") == "video"
        and not (s.get("disposition") or {}).get("attached_pic")
        and (s.get("width") or 0) > 0
    ]
    auds = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]

    v_cfg = std.get("video", {})
    a_cfg = std.get("audio", {})
    s_cfg = std.get("subtitles", {})
    out: list[Violation] = []

    if not vids:
        out.append(Violation("VIDEO_NONE", "video", "no video stream"))
    if len(vids) > 1:
        out.append(Violation("VIDEO_MULTI", "video", f"{len(vids)} video streams"))

    if vids:
        vid = vids[0]
        codec = (vid.get("codec_name") or "unknown").lower()
        if codec not in v_cfg.get("allowed_codecs", ["hevc"]):
            out.append(Violation("VIDEO_CODEC", "video", codec))
        if not v_cfg.get("allow_hdr", False) and is_hdr(vid):
            out.append(Violation("HDR", "video", "HDR/DoVi detected"))
        bd = bit_depth(vid)
        if bd and bd > v_cfg.get("max_bit_depth", 8):
            out.append(Violation("BIT_DEPTH", "video", f"{bd}-bit"))

    if not auds:
        out.append(Violation("AUDIO_NONE", "-", "no audio stream"))

    for i, s in enumerate(auds):
        codec = (s.get("codec_name") or "unknown").lower()
        ch = s.get("channels") or 0
        lang = norm_lang(s)

        if codec not in a_cfg.get("allowed_codecs", ["ac3"]):
            out.append(Violation("AUDIO_CODEC", f"audio#{i}", codec))
        if ch and ch not in a_cfg.get("allowed_channels", [2, 6]):
            out.append(Violation("AUDIO_CHANNELS", f"audio#{i}", f"{ch}ch"))

        if a_cfg.get("require_tagged_language", True):
            if lang == "und":
                out.append(Violation("AUDIO_LANG_UNTAGGED", f"audio#{i}", "untagged"))
            elif lang not in a_cfg.get("allowed_languages", ["eng"]):
                out.append(Violation("AUDIO_LANG", f"audio#{i}", lang))

    mode = s_cfg.get("mode", "forced_english_only")
    if mode == "strip_all":
        for i, s in enumerate(subs):
            out.append(Violation("SUB_STRIP_ALL", f"subtitle#{i}", s.get("codec_name") or "unknown"))
    elif mode == "forced_english_only":
        for i, s in enumerate(subs):
            lang = norm_lang(s)
            if not (lang == "eng" and is_forced(s)):
                detail = f"{lang}/{s.get('codec_name') or 'unknown'}"
                out.append(Violation("SUB_NOT_FORCED_ENG", f"subtitle#{i}", detail))

    return out


def build_plan(probe: dict, violations: list[Violation], cfg: dict) -> dict:
    """Describe what WOULD fix a file. Nothing here changes any file."""
    policies = cfg.get("policies", {})
    a_cfg = cfg.get("standard", {}).get("audio", {})
    s_cfg = cfg.get("standard", {}).get("subtitles", {})

    streams = probe.get("streams") or []
    auds = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]

    actions: set[str] = set()
    audio_codes: dict[int, set[str]] = {}

    for v in violations:
        if v.code in ("VIDEO_NONE", "VIDEO_MULTI", "AUDIO_NONE", "PROBE_ERROR", "STAT_ERROR"):
            actions.add("redownload")
            continue

        policy = policies.get(v.code)
        if policy in ("redownload", "tdarr"):
            actions.add(policy)
        elif v.code.startswith("AUDIO_") or v.code.startswith("SUB_"):
            actions.add("remux")

        if v.stream.startswith("audio#"):
            try:
                idx = int(v.stream.split("#", 1)[1])
                audio_codes.setdefault(idx, set()).add(v.code)
            except ValueError:
                pass

    if "redownload" in actions:
        return {"actions": ["redownload"], "redownload": True, "tdarr": False, "remux": None}

    plan = {"actions": [], "redownload": False, "tdarr": "tdarr" in actions, "remux": None}

    if "remux" in actions:
        allowed_langs = a_cfg.get("allowed_languages", ["eng"])
        retag_untagged = a_cfg.get("retag_untagged_to_english", True)
        # AC3 carries at most 6 channels, so only allowed counts up to 6 are targets
        targets = sorted(c for c in a_cfg.get("allowed_channels", [2, 6]) if 0 < c <= 6) or [2, 6]
        bitrates = cfg.get("remediation", {}).get("ac3_bitrate", {})

        audio_out = []
        drop_audio = []
        for i, s in enumerate(auds):
            codes = audio_codes.get(i, set())
            if "AUDIO_LANG" in codes:
                # tagged with a language that is not allowed: remove the track
                drop_audio.append(i)
                continue

            ch = s.get("channels") or 0
            lang = norm_lang(s)
            transcode = bool(codes & {"AUDIO_CODEC", "AUDIO_CHANNELS"})

            out_lang = lang
            if "AUDIO_LANG_UNTAGGED" in codes and retag_untagged:
                out_lang = "eng"

            item = {
                "index": i,
                "codec": "ac3" if transcode else "copy",
                "language": out_lang,
                "channels": None,
                "bitrate": None,
            }
            if transcode:
                # largest allowed count the source can fill; upmix only if none fits (mono -> 2.0)
                fits = [c for c in targets if c <= ch]
                item["channels"] = fits[-1] if fits else targets[0]
                default_rate = "640k" if item["channels"] > 2 else "224k"
                item["bitrate"] = str(bitrates.get(str(item["channels"]), default_rate))
            audio_out.append(item)

        if not audio_out:
            # every audio track is in a disallowed language: a remux cannot fix this
            return {"actions": ["review"], "redownload": False, "tdarr": False, "remux": None,
                    "reason": "no audio track in an allowed language ("
                              + ", ".join(allowed_langs) + ")"}

        keep_subs = []
        mode = s_cfg.get("mode", "forced_english_only")
        if mode == "keep_all":
            keep_subs = list(range(len(subs)))
        elif mode == "strip_all":
            keep_subs = []
        else:
            for j, s in enumerate(subs):
                if norm_lang(s) == "eng" and is_forced(s):
                    keep_subs.append(j)

        plan["remux"] = {"audio": audio_out, "drop_audio": drop_audio,
                         "keep_subtitles": keep_subs}
        plan["actions"].append("remux")

    if plan["tdarr"]:
        plan["actions"].append("tdarr")

    if not plan["actions"]:
        plan["actions"] = ["review"]

    return plan


def iter_files(paths: list[str]):
    for root in paths:
        root = Path(root)
        if not root.exists():
            print(f"warn: missing path {root}", file=sys.stderr)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                p = Path(dirpath) / name
                if p.suffix.lower() in MEDIA_EXT:
                    yield str(p)


def fingerprint(path: str) -> str:
    st = os.stat(path)
    return f"{st.st_size}:{st.st_mtime_ns}"


class DB:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript("""
            CREATE TABLE IF NOT EXISTS probe(
                path TEXT PRIMARY KEY,
                fingerprint TEXT,
                probe TEXT,
                error TEXT,
                probed_at REAL
            );
            CREATE TABLE IF NOT EXISTS audit(
                path TEXT PRIMARY KEY,
                kind TEXT,
                arr_id INT,
                title TEXT,
                violations TEXT,
                actions TEXT,
                plan TEXT,
                status TEXT,
                updated_at REAL
            );
        """)

    def probe(self, path: str):
        return self.c.execute("SELECT * FROM probe WHERE path=?", (path,)).fetchone()

    def put_probe(self, path, fp, probe=None, error=None):
        self.c.execute(
            "INSERT OR REPLACE INTO probe VALUES(?,?,?,?,?)",
            (path, fp, probe, error, time.time())
        )
        self.c.commit()

    def put_audit(self, path, kind, arr_id, title, violations, actions, plan, status,
                  commit=True):
        self.c.execute(
            "INSERT OR REPLACE INTO audit VALUES(?,?,?,?,?,?,?,?,?)",
            (path, kind, arr_id, title,
             json.dumps(violations), json.dumps(actions), json.dumps(plan),
             status, time.time())
        )
        if commit:
            self.c.commit()


def cmd_audit(cfg: dict, args):
    db_path = cfg.get("remediation", {}).get("db", "/config/butlarr.db")
    db = DB(db_path)

    files = list(iter_files(cfg.get("paths", [])))
    if args.path:
        files = [f for f in files if args.path in f]

    counts = {"ok": 0, "fixable": 0, "blocked": 0}
    pending = []
    cached = []  # (path, probe) already probed; re-scored below with the current settings
    for f in files:
        try:
            fp = fingerprint(f)
        except OSError as e:
            db.put_audit(f, "", None, "",
                         [{"code": "STAT_ERROR", "stream": "-", "detail": str(e)}],
                         ["review"], {"actions": ["review"]}, "blocked")
            continue

        row = db.probe(f)
        if row and row["fingerprint"] == fp:
            if row["probe"]:
                try:
                    cached.append((f, json.loads(row["probe"])))
                    continue
                except ValueError:
                    pass  # unreadable cached probe: probe the file again
            elif row["error"] and not args.reprobe_errors:
                counts["blocked"] += 1  # keeps its PROBE_ERROR result
                continue
        pending.append((f, fp))

    # --limit caps how many files are probed this run; already-probed files are
    # always re-scored, so repeated limited runs work through the whole library.
    waiting = len(pending)
    if args.limit > 0:
        pending = pending[:args.limit]

    print(f"Butlarr audit: {len(files)} files - {len(cached)} already scanned (re-scored), "
          f"{len(pending)} to probe now"
          + (f", {waiting - len(pending)} left for later runs" if waiting > len(pending) else ""))

    def score(path, probe_data, commit=True):
        violations = audit_probe(probe_data, cfg.get("standard", {}))
        plan = build_plan(probe_data, violations, cfg)

        if not violations:
            status = "ok"
        elif plan["actions"] == ["review"]:
            status = "blocked"
        else:
            status = "fixable"
        counts[status] += 1

        db.put_audit(path, "", None, "",
                     viol_dicts(violations), plan["actions"], plan, status, commit=commit)

    def record(path, probe_data, fp, error=None):
        if error:
            db.put_probe(path, fp, None, error)
            db.put_audit(path, "", None, "",
                         [{"code": "PROBE_ERROR", "stream": "-", "detail": error}],
                         ["review"], {"actions": ["review"], "error": error}, "blocked")
            counts["blocked"] += 1
            return
        db.put_probe(path, fp, json.dumps(probe_data))
        score(path, probe_data)

    for path, probe_data in cached:
        score(path, probe_data, commit=False)  # one commit for the batch: much faster
    db.c.commit()

    workers =max(1, min(args.workers, 32))
    done = 0
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(ffprobe_json, f): (f, fp) for f, fp in pending}
        for fut in cf.as_completed(futs):
            path, fp = futs[fut]
            probe_data, error = fut.result()
            record(path, probe_data, fp, error)
            done += 1
            if done % 250 == 0:
                print(f"  {done}/{len(pending)} probed")

    print(f"done - ok: {counts['ok']}  fixable: {counts['fixable']}  blocked: {counts['blocked']}")


def cmd_report(cfg: dict, args):
    db_path = cfg.get("remediation", {}).get("db", "/config/butlarr.db")
    if not Path(db_path).exists():
        print("no audit database found - run: butlarr audit")
        return

    db = DB(db_path)
    rows = db.c.execute("SELECT status, COUNT(*) AS n FROM audit GROUP BY status").fetchall()

    counts = {}
    total = 0
    for r in rows:
        total += r["n"]
        counts[r["status"]] = r["n"]

    print(f"Butlarr report - {total} files audited\n")
    for status in ("ok", "fixable", "blocked", "failed", "skipped"):
        print(f"  {status:<10} {counts.get(status, 0):>7}")

    code_counts: dict[str, int] = {}
    action_counts: dict[str, int] = {}
    for r in db.c.execute("SELECT violations, actions FROM audit WHERE violations != '[]'"):
        for v in json.loads(r["violations"]):
            code_counts[v["code"]] = code_counts.get(v["code"], 0) + 1
        for a in json.loads(r["actions"]):
            action_counts[a] = action_counts.get(a, 0) + 1

    print("\nviolations:")
    for code, n in sorted(code_counts.items(), key=lambda x: -x[1]):
        print(f"  {n:>7}  {code}")

    print("\nactions (planned only - nothing is changed):")
    for action, n in sorted(action_counts.items(), key=lambda x: -x[1]):
        print(f"  {n:>7}  {action}")


def cmd_serve(cfg: dict, args):
    os.environ["BUTLARR_CONFIG"] = args.config
    import uvicorn
    from butlarr_web import app
    uvicorn.run(app, host=args.host, port=args.port)


def main():
    ap = argparse.ArgumentParser(description="Butlarr - media library auditor")
    ap.add_argument("--config", default=os.environ.get("BUTLARR_CONFIG", "/config/config.yaml"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("audit", help="scan and score the library (read-only)")
    a.add_argument("--workers", type=int, default=8)
    a.add_argument("--limit", type=int, default=0, help="max new files to probe this run")
    a.add_argument("--path", help="substring filter")
    a.add_argument("--reprobe-errors", action="store_true")
    a.set_defaults(fn=cmd_audit)

    r = sub.add_parser("report", help="summarize audit results")
    r.set_defaults(fn=cmd_report)

    s = sub.add_parser("serve", help="start the Butlarr web UI")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8181)
    s.set_defaults(fn=cmd_serve)

    args = ap.parse_args()
    cfg = load_config(args.config)
    args.fn(cfg, args)


if __name__ == "__main__":
    main()
