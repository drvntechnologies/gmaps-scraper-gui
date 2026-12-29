#!/usr/bin/env python3
"""
Google Maps Scraper GUI - neutral frosted glass desktop interface for gmaps_scraper.py.

Starts a small local web server (127.0.0.1 only) and opens the interface in a
native window (pywebview: WKWebView on macOS). If pywebview is unavailable it
falls back to a Chrome/Edge "app" window, then to the default browser.

The GUI runs the unchanged gmaps_scraper.py as a subprocess, so the command
line (run.sh, launchd) keeps working exactly as before. Each run gets its own
copy of the settings in output/gui_runs/, so config.yaml is only changed when
you press "Save settings".
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    import yaml
    import gmaps_scraper as gm
except ImportError as e:  # pragma: no cover
    print(f"Missing dependency ({e}). Run ./setup.sh first.")
    sys.exit(1)

GUI_DIR = HERE / "gui"
CONFIG_PATH = HERE / "config.yaml"
RUNS_DIR = HERE / "output" / "gui_runs"

# Settings the GUI can edit, with their type.
BOOL_KEYS = ["headless", "details", "dedupe", "resume", "skip_sponsored", "stop_on_captcha", "block_resources"]
INT_KEYS = ["max_results", "concurrency", "retries", "captcha_backoff", "timeout"]
FLOAT_KEYS = ["delay_min", "delay_max", "query_delay_min", "query_delay_max"]
STR_KEYS = ["output", "output_mode", "hl", "gl"]
LIST_KEYS = ["proxies"]
NULLABLE_STR_KEYS = ["proxy_file"]
SETTING_KEYS = BOOL_KEYS + INT_KEYS + FLOAT_KEYS + STR_KEYS + LIST_KEYS + NULLABLE_STR_KEYS


# ---------------------------------------------------------------------------
# config.yaml editing that keeps comments
# ---------------------------------------------------------------------------
def _yaml_scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if s == "" or re.search(r"[:#\[\]{},&*!|>'\"%@\x60]|^\s|\s$|^(true|false|yes|no|null|on|off|~)$", s, re.I) \
            or re.fullmatch(r"[-+]?[\d._]+", s):
        return json.dumps(s, ensure_ascii=False)
    return s


def _split_comment(rest: str) -> str:
    """Return the trailing '  # comment' of a YAML value, if any."""
    in_q = None
    for i, ch in enumerate(rest):
        if in_q:
            if ch == in_q:
                in_q = None
        elif ch in "\"'":
            in_q = ch
        elif ch == "#" and i > 0 and rest[i - 1] in " \t":
            j = i
            while j > 0 and rest[j - 1] in " \t":
                j -= 1
            return rest[j:]
    return ""


def _render_value(key: str, val, comment: str) -> list[str]:
    c = ("  " + comment.strip()) if comment.strip() else ""
    if isinstance(val, list):
        if not val:
            return [f"{key}: []{c}"]
        return [f"{key}:{c}"] + [f"  - {_yaml_scalar(x)}" for x in val]
    return [f"{key}: {_yaml_scalar(val)}{c}"]


def update_config_text(text: str, updates: dict) -> str:
    """Replace top-level keys in place (keeping inline comments); append missing ones."""
    lines = text.splitlines()
    skip = [False] * len(lines)
    done = set()
    out: list[str] = []
    for idx, line in enumerate(lines):
        if skip[idx]:
            continue
        # commented-out key, e.g. "# proxy_file: proxies.txt": uncomment when given a value
        mc = re.match(r"^#\s*([A-Za-z_][\w]*)\s*:(.*)$", line)
        if mc and mc.group(1) in updates and mc.group(1) not in done and updates[mc.group(1)] not in (None, ""):
            key = mc.group(1)
            out.extend(_render_value(key, updates[key], _split_comment(mc.group(2))))
            done.add(key)
            continue
        m = re.match(r"^([A-Za-z_][\w]*)\s*:(.*)$", line)
        if m and m.group(1) in updates and m.group(1) not in done:
            key = m.group(1)
            rest = m.group(2)
            comment = _split_comment(rest)
            body = rest[: len(rest) - len(comment)] if comment else rest
            out.extend(_render_value(key, updates[key], comment))
            done.add(key)
            # drop the old block (list items / nested lines / block scalar body)
            if body.strip() == "" or body.strip().startswith(("|", ">")) or isinstance(updates[key], list):
                for k in range(idx + 1, len(lines)):
                    nxt = lines[k]
                    if nxt.strip() == "" or nxt.startswith((" ", "\t")) or (isinstance(updates[key], list) and nxt.startswith("- ")):
                        if nxt.strip().startswith("#") and not nxt.startswith((" ", "\t")):
                            break
                        skip[k] = True
                    else:
                        break
            continue
        out.append(line)
    for key, val in updates.items():
        if key not in done:
            out.extend(_render_value(key, val, ""))
    return "\n".join(out) + "\n"


def save_config(updates: dict) -> None:
    text = CONFIG_PATH.read_text(encoding="utf-8") if CONFIG_PATH.exists() else ""
    new = update_config_text(text, updates)
    yaml.safe_load(new)  # validate before writing
    tmp = CONFIG_PATH.with_suffix(".yaml.tmp")
    tmp.write_text(new, encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    check = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    for k, v in updates.items():
        got = check.get(k)
        if isinstance(v, list):
            if [str(x) for x in (got or [])] != [str(x) for x in v]:
                raise ValueError(f"could not save {k}")
        elif isinstance(v, bool):
            if bool(got) != v:
                raise ValueError(f"could not save {k}")
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            if got is None or float(got) != float(v):
                raise ValueError(f"could not save {k}")
        elif v is None:
            if got is not None:
                raise ValueError(f"could not save {k}")
        elif str(got if got is not None else "") != str(v):
            raise ValueError(f"could not save {k}")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def cfg_dir() -> Path:
    return CONFIG_PATH.parent


def resolve(p) -> Path | None:
    if p in (None, ""):
        return None
    pp = Path(os.path.expanduser(str(p)))
    return pp if pp.is_absolute() else cfg_dir() / pp


def rel_or_abs(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(HERE))
    except ValueError:
        return str(p)


def load_cfg() -> dict:
    return gm.load_config(CONFIG_PATH if CONFIG_PATH.exists() else None)


def parse_query_lines(text: str) -> list[str]:
    out, seen = [], set()
    for line in (text or "").splitlines():
        q = line.strip()
        if q and not q.startswith("#") and q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    return out


def effective_queries(cfg: dict) -> list[str]:
    """Same merge the scraper does: config 'queries' + queries_file, de-duplicated."""
    c = dict(cfg)
    c["_config_dir"] = str(cfg_dir())
    return gm.load_queries(c)


def read_csv_rows(path: Path | None) -> list[dict]:
    if not path or not path.exists():
        return []
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))
    except Exception:
        return []


def open_path(path: Path) -> str:
    if not path.exists():
        return f"Not found yet: {path}"
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        elif os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return ""
    except Exception as e:
        return str(e)


def latest_csv(folder: Path) -> Path | None:
    if not folder.is_dir():
        return None
    files = [p for p in folder.glob("*.csv") if p.is_file()]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def coerce_settings(body: dict) -> tuple[dict, str]:
    """Validate settings coming from the GUI. Returns (updates, error)."""
    up: dict = {}
    try:
        for k in BOOL_KEYS:
            if k in body:
                up[k] = bool(body[k])
        for k in INT_KEYS:
            if k in body and body[k] not in (None, ""):
                up[k] = int(float(body[k]))
        for k in FLOAT_KEYS:
            if k in body and body[k] not in (None, ""):
                v = float(body[k])
                if v < 0:
                    return {}, f"{k} can't be negative."
                up[k] = int(v) if v.is_integer() else v
        for k in STR_KEYS:
            if k in body and body[k] is not None:
                up[k] = str(body[k]).strip()
        for k in NULLABLE_STR_KEYS:
            if k in body:
                v = (body[k] or "").strip() if isinstance(body[k], str) or body[k] is None else str(body[k])
                up[k] = v or None
        if "proxies" in body:
            px = body["proxies"]
            if isinstance(px, str):
                px = px.splitlines()
            up["proxies"] = [str(x).strip() for x in (px or []) if str(x).strip() and not str(x).strip().startswith("#")]
    except (TypeError, ValueError) as e:
        return {}, f"Invalid number: {e}"
    if "max_results" in up and up["max_results"] < 1:
        return {}, "Max results per query must be at least 1."
    if "concurrency" in up and up["concurrency"] < 1:
        return {}, "Concurrency must be at least 1."
    for a, b in (("delay_min", "delay_max"), ("query_delay_min", "query_delay_max")):
        if a in up and b in up and up[a] > up[b]:
            return {}, f"{a.replace('_', ' ')} can't be larger than {b.replace('_', ' ')}."
    if up.get("output_mode") and up["output_mode"] not in ("new", "append"):
        return {}, "Output mode must be 'new' or 'append'."
    if "output" in up and not up["output"]:
        return {}, "Output CSV path can't be empty."
    for p in up.get("proxies", []):
        try:
            gm.parse_proxy(p)
        except Exception:
            return {}, f"Can't read proxy: {p}"
    return up, ""


# ---------------------------------------------------------------------------
# US State & City query generator (bundled Census data, works offline)
# ---------------------------------------------------------------------------
US_CITIES_PATH = HERE / "data" / "us_cities_5k.json"
US_CITIES_MIN_POP = 5000
_US_CITIES: dict | None = None


def load_us_cities() -> dict:
    global _US_CITIES
    if _US_CITIES is None:
        _US_CITIES = json.loads(US_CITIES_PATH.read_text(encoding="utf-8"))
    return _US_CITIES


def us_states_summary() -> dict:
    try:
        d = load_us_cities()
    except Exception as e:
        return {"error": f"US cities data not available: {e}"}
    return {
        "source": d.get("source", ""),
        "vintage": d.get("vintage", ""),
        "min_population": d.get("min_population", US_CITIES_MIN_POP),
        "total_cities": d.get("total_cities", 0),
        "states": [{"code": c, "name": v["name"], "cities": len(v["cities"])} for c, v in d["states"].items()],
    }


def parse_keywords(raw) -> list[str]:
    if isinstance(raw, list):
        parts = [str(x) for x in raw]
    else:
        parts = re.split(r"[\n,;]+", str(raw or ""))
    out, seen = [], set()
    for k in parts:
        k = re.sub(r"\s+", " ", k).strip()
        if k and k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    return out


def generate_us_queries(body: dict) -> dict:
    try:
        d = load_us_cities()
    except Exception as e:
        return {"error": f"US cities data not available: {e}"}
    kws = parse_keywords(body.get("keywords"))
    if not kws:
        return {"error": "Enter a keyword, e.g. Plumber."}
    states_all = d["states"]
    sts = body.get("states") or []
    if isinstance(sts, str):
        sts = [x.strip() for x in sts.split(",")]
    sts = [str(x).strip().upper() for x in sts if str(x).strip()]
    if "ALL" in sts:
        sts = list(states_all)
    bad = [x for x in sts if x not in states_all]
    if bad:
        return {"error": "Unknown state code: " + ", ".join(bad)}
    if not sts:
        return {"error": "Select at least one state."}
    try:
        min_pop = int(float(body.get("min_population") or US_CITIES_MIN_POP))
    except (TypeError, ValueError):
        return {"error": "Minimum population must be a number."}
    if min_pop < US_CITIES_MIN_POP:
        return {"error": f"Minimum population can't be below {US_CITIES_MIN_POP:,} (the bundled data only includes cities of {US_CITIES_MIN_POP:,}+)."}
    sort = str(body.get("sort") or "population")
    if sort not in ("population", "alpha"):
        sort = "population"
    order = [c for c in states_all if c in set(sts)]   # stable state order (alphabetical by code)

    cities: list[tuple[str, str, int]] = []   # (city, state, pop)
    per_state = {}
    for st in order:
        cs = [(n, p) for n, p in states_all[st]["cities"] if p >= min_pop]
        per_state[st] = len(cs)
        cities.extend((n, st, p) for n, p in cs)
    if sort == "population":
        cities.sort(key=lambda c: (-c[2], c[0].lower(), c[1]))
    else:
        cities.sort(key=lambda c: (c[0].lower(), c[1]))

    queries, seen = [], set()
    # keyword-major: each keyword runs through every city, largest first
    for kw in kws:
        for n, st, _p in cities:
            q = f"{kw} in {n}, {st}"
            if q.lower() not in seen:
                seen.add(q.lower())
                queries.append(q)
    return {
        "ok": True, "queries": queries, "count": len(queries), "keywords": kws,
        "cities": len(cities), "states": len([s for s in order if per_state.get(s)]),
        "states_selected": len(order), "per_state": per_state, "min_population": min_pop, "sort": sort,
        "examples": queries[:3] + (queries[-1:] if len(queries) > 3 else []),
    }


# ---------------------------------------------------------------------------
# run manager
# ---------------------------------------------------------------------------
class Runner:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.log: list[str] = []
        self.state = "idle"       # idle | running | stopping | finished | stopped | failed
        self.started_at = None
        self.ended_at = None
        self.exit_code = None
        self.queries: list[dict] = []   # {query, status, rows, note}
        self.current: str | None = None
        self.out_path: Path | None = None
        self.expected_out: Path | None = None
        self.started_wall = 0.0
        self.rows_before = 0
        self.summary: dict = {}
        self.note = ""
        self.resume = False
        self.run_cfg_path: Path | None = None

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, queries: list[str], settings: dict, queries_file: str | None) -> str:
        with self.lock:
            if self.running:
                return "A scrape is already running."
            if not queries:
                return "Add at least one search query."
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            # The run config is written into the config file's own folder so the scraper's
            # fixed resume file "output/.progress.json" (resolved relative to the config
            # folder) is the same file the GUI reads for Resume. It is deleted when the run ends.
            run_cfg_path = cfg_dir() / f".gui_run_config_{stamp}.yaml"
            run_q_path = RUNS_DIR / f"queries_{stamp}.txt"
            base_text = CONFIG_PATH.read_text(encoding="utf-8") if CONFIG_PATH.exists() else ""
            updates = dict(settings)
            updates["queries"] = []
            updates["queries_file"] = str(run_q_path)
            # Relative paths in the run copy resolve against output/gui_runs/, so make
            # them absolute against the real config folder (output, log, proxy file,
            # and output/.progress.json used by resume).
            base = load_cfg()
            for k in ("output", "log_file", "proxy_file"):
                v = updates.get(k, base.get(k))
                if v:
                    updates[k] = str(resolve(v))
            text = update_config_text(base_text, updates)
            run_cfg_path.write_text(text, encoding="utf-8")
            run_q_path.write_text("\n".join(queries) + "\n", encoding="utf-8")
            self.run_cfg_path = run_cfg_path
            rcfg = gm.load_config(run_cfg_path)
            pattern = str(rcfg["output"])
            out = pattern.replace("{timestamp}", stamp)
            self.expected_out = resolve(out)
            self.out_path = self.expected_out
            self.resume = bool(rcfg.get("resume"))
            self.rows_before = len(read_csv_rows(self.expected_out)) if self.expected_out and rcfg.get("output_mode") == "append" else 0
            self.queries = [{"query": q, "status": "queued", "rows": 0, "note": ""} for q in queries]
            if self.resume:
                pp = HERE / "output" / ".progress.json"
                try:
                    done = set(json.loads(pp.read_text()).get("done", [])) if pp and pp.exists() else set()
                except Exception:
                    done = set()
                for q in self.queries:
                    if q["query"] in done:
                        q["status"] = "skipped"
            self.current = None
            self.log = []
            self.summary = {}
            self.note = ""
            self.state = "running"
            self.started_at = time.time()
            self.started_wall = time.time()
            self.ended_at = None
            self.exit_code = None
            cmd = [sys.executable, "-u", str(HERE / "gmaps_scraper.py"), "--config", str(run_cfg_path)]
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            self.proc = subprocess.Popen(cmd, cwd=str(HERE), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, bufsize=1, env=env, start_new_session=True,
                                         preexec_fn=_restore_sigint)
            threading.Thread(target=self._reader, daemon=True).start()
            return ""

    def _q(self, name: str) -> dict | None:
        return next((q for q in self.queries if q["query"] == name), None)

    def _reader(self):
        proc = self.proc
        assert proc and proc.stdout
        for line in proc.stdout:
            self._handle(line.rstrip("\n"))
        code = proc.wait()
        self.exit_code = code
        self.ended_at = time.time()
        if self.state == "stopping":
            self.state = "stopped"
        elif code == 0:
            self.state = "finished"
        elif code == 3:
            self.state = "stopped"
            self.note = "Stopped because Google showed a captcha (stop on captcha is on). Turn on Resume and start again later."
        else:
            self.state = "failed" if not self.note else self.state
        for q in self.queries:
            if q["status"] == "running":
                q["status"] = "interrupted" if self.state == "stopped" else ("failed" if self.state == "failed" else q["status"])
            elif q["status"] == "queued" and self.state in ("stopped", "failed"):
                q["status"] = "not_run"
        self.current = None
        try:
            if self.run_cfg_path and self.run_cfg_path.name.startswith(".gui_run_config_"):
                self.run_cfg_path.unlink(missing_ok=True)
        except Exception:
            pass

    def _handle(self, line: str):
        if line.startswith("OUTPUT_CSV="):
            p = Path(line[len("OUTPUT_CSV="):].strip())
            if p.exists():
                self.out_path = p
            return
        self.log.append(line)
        if len(self.log) > 3000:
            del self.log[:1000]
        body = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\s+\w+\s+", "", line)
        m = re.match(r"^Appending to (.+?) \(\d+ existing places loaded for dedupe\)$", body)
        if m:
            self.out_path = Path(m.group(1))
            self.rows_before = len(read_csv_rows(self.out_path))
            return
        m = re.match(r"^\[(.+)\] attempt (\d+)/(\d+) via ", body)
        if m:
            q = self._q(m.group(1))
            if q:
                q["status"] = "running"
                if int(m.group(2)) > 1:
                    q["note"] = f"retry {m.group(2)}/{m.group(3)}"
            self.current = m.group(1)
            return
        m = re.match(r"^\[(.+)\] wrote (\d+) rows \((\d+) duplicates skipped\)$", body)
        if m:
            q = self._q(m.group(1))
            if q:
                q["status"] = "done"
                q["rows"] = int(m.group(2))
                q["note"] = f"{m.group(3)} duplicates skipped" if int(m.group(3)) else ""
            return
        m = re.match(r"^\[(.+)\] giving up after \d+ attempts$", body)
        if m:
            q = self._q(m.group(1))
            if q:
                q["status"] = "failed"
            return
        m = re.match(r"^\[(.+)\] CAPTCHA", body)
        if m:
            q = self._q(m.group(1))
            if q:
                q["note"] = "captcha"
            return
        m = re.match(r"^\[(.+)\] (\d+)/(\d+) listings done$", body)
        if m:
            q = self._q(m.group(1))
            if q:
                q["note"] = f"{m.group(2)}/{m.group(3)} listings"
            return
        m = re.match(r"^Resume: skipping (\d+) queries", body)
        if m:
            self.note = f"Resume: skipped {m.group(1)} queries already finished."
            return
        if body.startswith("Nothing to do"):
            self.note = "All queries were already finished. Use \"Reset resume progress\" to start over."
            return
        m = re.match(r"^Done\. (\d+) rows written to (.+?) \| queries ok: (\d+), failed: (\d+), captchas: (\d+), duplicates skipped: (\d+)$", body)
        if m:
            self.summary = {"rows": int(m.group(1)), "ok": int(m.group(3)), "failed": int(m.group(4)),
                            "captchas": int(m.group(5)), "duplicates": int(m.group(6))}
            p = Path(m.group(2))
            if p.exists():
                self.out_path = p

    def _find_output(self) -> Path | None:
        if self.out_path and self.out_path.exists():
            return self.out_path
        if self.expected_out and self.expected_out.exists():
            return self.expected_out
        # resume may append to the newest earlier CSV
        if self.resume and self.expected_out:
            cands = [p for p in self.expected_out.parent.glob("gmaps_*.csv")]
            if cands:
                return max(cands, key=lambda p: p.stat().st_mtime)
        return self.out_path

    def stop(self) -> str:
        with self.lock:
            if not self.running:
                return "Nothing is running."
            self.state = "stopping"
            try:
                self.proc.send_signal(signal.SIGINT)
            except Exception:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGINT)
                except Exception as e:
                    return str(e)
            threading.Thread(target=self._force_kill, args=(self.proc,), daemon=True).start()
            return ""

    def _force_kill(self, proc):
        # Every row is flushed to disk as it is written, so a forced stop keeps them too.
        try:
            proc.wait(timeout=25)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=5)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    pass

    def snapshot(self) -> dict:
        out = self._find_output() if self.state != "idle" else None
        rows = read_csv_rows(out) if out else []
        # attribute rows to queries (for counts when a query is interrupted)
        per_q: dict[str, int] = {}
        for r in rows:
            per_q[r.get("query", "")] = per_q.get(r.get("query", ""), 0) + 1
        qs = []
        for q in self.queries:
            d = dict(q)
            if d["status"] in ("running", "interrupted", "done"):
                d["rows_in_csv"] = per_q.get(d["query"], 0)
            qs.append(d)
        counts: dict[str, int] = {}
        for q in self.queries:
            counts[q["status"]] = counts.get(q["status"], 0) + 1
        shown = qs
        if len(qs) > QUERY_ROWS_CAP:
            # Large runs (e.g. thousands of generated city searches): send only the
            # active searches, the most recent finished ones and a few upcoming ones.
            idx_running = [i for i, q in enumerate(qs) if q["status"] == "running"]
            idx_fin = [i for i, q in enumerate(qs) if q["status"] not in ("queued", "running")]
            idx_next = [i for i, q in enumerate(qs) if q["status"] == "queued"]
            keep = idx_running[:QUERY_ROWS_CAP]
            room = QUERY_ROWS_CAP - len(keep)
            nxt = idx_next[: min(10, max(0, room))]
            fin = idx_fin[-max(0, room - len(nxt)):] if room - len(nxt) > 0 else []
            shown = [qs[i] for i in sorted(set(keep + fin + nxt))]
        done = sum(1 for q in self.queries if q["status"] in ("done", "failed", "skipped"))
        end = self.ended_at or time.time()
        elapsed = (end - self.started_at) if self.started_at else 0
        show_rows = rows if self.state != "idle" else []
        return {
            "state": self.state, "running": self.running, "exit_code": self.exit_code,
            "queries": shown, "queries_listed": len(qs), "status_counts": counts,
            "total_queries": len(self.queries), "done_queries": done,
            "current": self.current, "rows": len(show_rows),
            "rows_new": max(0, len(show_rows) - self.rows_before) if show_rows else 0,
            "elapsed": round(elapsed, 1),
            "results": [{k: r.get(k, "") for k in ("query", "name", "category", "rating", "review_count", "phone",
                                                     "website", "address", "google_maps_url")} for r in show_rows[-2000:]],
            "output_csv": str(out) if out else "",
            "summary": self.summary, "note": self.note,
            "log": self.log[-400:],
        }


def _restore_sigint():
    """nohup / launchers can start us with SIGINT ignored, which children inherit.
    Make sure the scraper can receive Ctrl-C (SIGINT) so Stop ends it cleanly."""
    signal.signal(signal.SIGINT, signal.default_int_handler)


QUERY_ROWS_CAP = 120

RUNNER = Runner()
WINDOW = {"native": False}
LAST_PING = {"t": time.time(), "seen": False}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "GmapsScraperGUI/1.0"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _file(self, path: Path, ctype: str):
        if not path.exists() or not path.is_file():
            self.send_error(404)
            return
        b = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode() or "{}")
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path
        if p in ("/", "/index.html"):
            return self._file(GUI_DIR / "index.html", "text/html; charset=utf-8")
        if p.startswith("/gui/"):
            name = Path(p).name
            ctype = {"css": "text/css", "js": "application/javascript"}.get(name.rsplit(".", 1)[-1], "application/octet-stream")
            return self._file(GUI_DIR / name, ctype)
        if p == "/api/state":
            LAST_PING["t"] = time.time()
            LAST_PING["seen"] = True
            return self._json(self.state())
        if p == "/api/status":
            LAST_PING["t"] = time.time()
            LAST_PING["seen"] = True
            return self._json(RUNNER.snapshot())
        if p == "/api/queries":
            return self._json(self.load_queries_file(q.get("path", [""])[0]))
        if p == "/api/browse":
            return self._json(self.browse(q.get("dir", [""])[0], q.get("kind", ["txt"])[0]))
        if p == "/api/us-states":
            return self._json(us_states_summary())
        if p == "/api/latest":
            cfg = load_cfg()
            folder = self.output_folder(cfg)
            lp = latest_csv(folder)
            rows = read_csv_rows(lp)
            return self._json({"path": str(lp) if lp else "", "rows": len(rows),
                               "results": [{k: r.get(k, "") for k in ("query", "name", "category", "rating", "review_count",
                                                                       "phone", "website", "address", "google_maps_url")} for r in rows[-2000:]]})
        self.send_error(404)

    def do_POST(self):
        p = urlparse(self.path).path
        body = self._body()
        try:
            if p == "/api/save":
                return self._json(self.save(body))
            if p == "/api/save_queries":
                return self._json(self.save_queries(body))
            if p == "/api/start":
                return self._json(self.start(body))
            if p == "/api/stop":
                err = RUNNER.stop()
                return self._json({"error": err} if err else {"ok": True})
            if p == "/api/open":
                return self._json(self.open_item(body))
            if p == "/api/upload":
                return self._json(self.upload(body))
            if p == "/api/reset_progress":
                pp = HERE / "output" / ".progress.json"
                if pp.exists():
                    pp.unlink()
                return self._json({"ok": True})
            if p == "/api/generate-us-queries":
                return self._json(self.generate_us(body))
            if p == "/api/quit":
                threading.Thread(target=shutdown, daemon=True).start()
                return self._json({"ok": True})
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
        self.send_error(404)

    # ----- api -----
    def output_folder(self, cfg) -> Path:
        pat = str(cfg.get("output") or "output/gmaps_{timestamp}.csv")
        p = resolve(pat) or (HERE / "output")
        return p.parent

    def state(self):
        cfg = load_cfg()
        qf = cfg.get("queries_file") or "queries.txt"
        settings = {k: cfg.get(k, gm.DEFAULTS.get(k)) for k in SETTING_KEYS}
        settings["proxies"] = list(settings.get("proxies") or [])
        settings["proxy_file"] = settings.get("proxy_file") or ""
        inline = [str(x) for x in (cfg.get("queries") or [])]
        pp = HERE / "output" / ".progress.json"
        try:
            prog = len(json.loads(pp.read_text()).get("done", [])) if pp and pp.exists() else 0
        except Exception:
            prog = 0
        return {
            "queries": effective_queries(cfg),
            "inline_queries": inline,
            "queries_file": str(qf),
            "queries_file_exists": bool(resolve(qf) and resolve(qf).exists()),
            "settings": settings,
            "progress_done": prog,
            "project_dir": str(HERE),
            "output_dir": str(self.output_folder(cfg)),
            "platform": sys.platform,
            "native_window": WINDOW["native"],
            "run": RUNNER.snapshot(),
        }

    def save(self, body):
        if RUNNER.running and body.get("settings"):
            return {"error": "Wait for the current scrape to finish before saving settings."}
        updates, err = coerce_settings(body.get("settings") or {})
        if err:
            return {"error": err}
        # don't add "proxy_file: null" when no proxy file was ever set
        if "proxy_file" in updates and updates["proxy_file"] is None:
            cur = load_cfg().get("proxy_file")
            if not cur:
                updates.pop("proxy_file")
        if updates:
            save_config(updates)
        if "queries" in body:
            err = self._write_queries(body)
            if err:
                return {"error": err}
        return {"ok": True}

    def _write_queries(self, body) -> str:
        cfg = load_cfg()
        target = body.get("queries_file") or cfg.get("queries_file") or "queries.txt"
        path = resolve(target)
        if path is None:
            return "No queries file."
        qs = body.get("queries")
        if isinstance(qs, str):
            lines = [l.rstrip() for l in qs.splitlines()]
        else:
            lines = [str(x).strip() for x in (qs or [])]
        # keep comment lines already in the file at the top
        header = []
        if path.exists():
            for l in path.read_text(encoding="utf-8").splitlines():
                if l.strip().startswith("#"):
                    header.append(l)
                elif l.strip():
                    break
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(header + [l for l in lines if l.strip()]) + "\n", encoding="utf-8")
        # The scraper merges config 'queries' with the file. Move everything into the
        # file so the list in the GUI is exactly what runs.
        upd = {}
        if cfg.get("queries"):
            upd["queries"] = []
        if str(cfg.get("queries_file") or "") != str(target):
            upd["queries_file"] = str(target)
        if upd:
            save_config(upd)
        return ""

    def save_queries(self, body):
        err = self._write_queries(body)
        if err:
            return {"error": err}
        cfg = load_cfg()
        return {"ok": True, "queries_file": str(cfg.get("queries_file") or "queries.txt"), "queries": effective_queries(cfg)}

    def load_queries_file(self, path):
        cfg = load_cfg()
        p = resolve(path or cfg.get("queries_file") or "queries.txt")
        if not p or not p.exists():
            return {"error": f"File not found: {p}"}
        lines = p.read_text(encoding="utf-8").splitlines()
        return {"path": str(path or cfg.get("queries_file") or "queries.txt"), "queries": parse_query_lines("\n".join(lines))}

    def start(self, body):
        if RUNNER.running:
            return {"error": "A scrape is already running."}
        settings, err = coerce_settings(body.get("settings") or {})
        if err:
            return {"error": err}
        if body.get("save_settings"):
            save_config(settings)
        qs = body.get("queries")
        queries = parse_query_lines(qs if isinstance(qs, str) else "\n".join(str(x) for x in (qs or [])))
        if body.get("save_queries"):
            e = self._write_queries(body)
            if e:
                return {"error": e}
        if body.get("resume") is not None:
            settings["resume"] = bool(body["resume"])
        err = RUNNER.start(queries, settings, body.get("queries_file"))
        return {"error": err} if err else {"ok": True}

    def generate_us(self, body):
        res = generate_us_queries(body)
        if res.get("error"):
            return res
        mode = body.get("mode") or "preview"
        if mode in ("replace", "append"):
            if RUNNER.running:
                return {"error": "Wait for the current scrape to finish before changing the searches."}
            existing = []
            if mode == "append":
                cur = body.get("queries")
                existing = parse_query_lines(cur if isinstance(cur, str) else "\n".join(str(x) for x in (cur or [])))
            merged, seen = [], set()
            for q in existing + res["queries"]:
                if q.lower() not in seen:
                    seen.add(q.lower())
                    merged.append(q)
            err = self._write_queries({"queries": merged, "queries_file": body.get("queries_file")})
            if err:
                return {"error": err}
            cfg = load_cfg()
            res["merged"] = effective_queries(cfg)
            res["queries_file"] = str(cfg.get("queries_file") or "queries.txt")
            res["mode"] = mode
            res["added"] = len(merged) - len([q for q in existing if q.lower() in seen])
        if mode != "download":
            # the full list can be large; the GUI only needs it when saving
            if mode == "preview":
                res.pop("queries", None)
        return res

    def open_item(self, body):
        cfg = load_cfg()
        what = body.get("what")
        folder = self.output_folder(cfg)
        if what == "csv":
            path = RUNNER._find_output() if RUNNER.state != "idle" else None
            if not path or not path.exists():
                path = latest_csv(folder)
            if not path:
                return {"error": "No output CSV yet."}
        elif what == "output":
            folder.mkdir(parents=True, exist_ok=True)
            path = folder
        elif what == "folder":
            path = HERE
        elif what == "log":
            path = resolve(cfg.get("log_file") or "logs/scraper.log")
            if not path or not path.exists():
                return {"error": "No log file yet."}
        elif what == "url":
            url = str(body.get("url") or "")
            if not url.startswith(("http://", "https://")):
                return {"error": "bad url"}
            webbrowser.open(url)
            return {"ok": True}
        else:
            return {"error": "unknown item"}
        err = open_path(path)
        return {"error": err} if err else {"ok": True, "path": str(path)}

    def upload(self, body):
        name = re.sub(r"[^\w.\- ]+", "_", Path(body.get("name") or "queries.txt").name)
        content = body.get("content", "")
        return {"ok": True, "name": name, "queries": parse_query_lines(content)}

    def browse(self, d, kind):
        base = Path(d).expanduser() if d else HERE
        if not base.is_dir():
            base = HERE
        exts = {".txt"} if kind == "txt" else {".txt", ".csv", ".list"}
        items = []
        try:
            for p in sorted(base.iterdir(), key=lambda x: x.name.lower()):
                if p.name.startswith((".", "__pycache__")):
                    continue
                if p.is_dir():
                    items.append({"name": p.name, "path": str(p), "dir": True})
                elif p.suffix.lower() in exts:
                    items.append({"name": p.name, "path": str(p), "dir": False})
        except PermissionError:
            pass
        return {"dir": str(base), "parent": str(base.parent), "items": items, "home": str(Path.home())}


SERVER: ThreadingHTTPServer | None = None


def shutdown():
    time.sleep(0.3)
    if RUNNER.running:
        RUNNER.stop()
        try:
            RUNNER.proc.wait(timeout=35)
        except Exception:
            pass
    if SERVER:
        SERVER.shutdown()


def watch_browser():
    """In browser-fallback mode, exit when the page has been closed for a while."""
    while True:
        time.sleep(3)
        if LAST_PING["seen"] and time.time() - LAST_PING["t"] > 25:
            shutdown()
            return


def find_chrome() -> str | None:
    if sys.platform == "darwin":
        for p in ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                  "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
                  "/Applications/Chromium.app/Contents/MacOS/Chromium"]:
            if Path(p).exists():
                return p
        return None
    for n in ["google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"]:
        w = shutil.which(n)
        if w:
            return w
    return None


def main():
    global SERVER, CONFIG_PATH
    ap = argparse.ArgumentParser(description="Google Maps Scraper GUI")
    ap.add_argument("--no-window", action="store_true", help="only start the local server (for testing)")
    ap.add_argument("--browser", action="store_true", help="open in the default browser")
    ap.add_argument("--app-window", action="store_true", help="open in a Chrome/Edge app window")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--config", help="settings file (default config.yaml)")
    args = ap.parse_args()
    if args.config:
        CONFIG_PATH = Path(args.config).expanduser().resolve()

    SERVER = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    port = SERVER.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()
    print(f"Google Maps Scraper GUI: {url}", flush=True)

    def use_browser_fallback():
        proc = None
        chrome = None if args.browser else find_chrome()
        if chrome:
            profile = HERE / ".gui-browser-profile"
            proc = subprocess.Popen([chrome, f"--app={url}", f"--user-data-dir={profile}",
                                     "--window-size=1320,880", "--no-first-run", "--no-default-browser-check"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open(url)
        watch_browser()
        if proc and proc.poll() is None and not LAST_PING["seen"]:
            proc.wait()

    if args.no_window:
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        shutdown()
        return

    if not args.browser and not args.app_window:
        try:
            import webview  # pywebview
            WINDOW["native"] = True
            webview.create_window("Google Maps Scraper", url, width=1320, height=880, min_size=(1040, 700),
                                  background_color="#1b1b1d")
            webview.start()
            WINDOW["native"] = False
            shutdown()
            return
        except Exception as e:
            print(f"Native window unavailable ({e}); opening an app window instead.", flush=True)
    use_browser_fallback()


if __name__ == "__main__":
    main()
