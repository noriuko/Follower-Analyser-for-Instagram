#!/usr/bin/env python3
"""
Follower Analyzer 4.2 — Local Web App
Zero external dependencies (Python 3.8+ standard library only).
Run: python follower_analyzer_web.py
"""

import base64
import difflib
import html as html_lib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import webbrowser
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
SNAPSHOT_DIR = os.path.join(SCRIPT_DIR, "snapshots")
CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")
NOTES_PATH = os.path.join(SCRIPT_DIR, "account_notes.json")
DEFAULT_IGNORE_PATH = os.path.join(SCRIPT_DIR, "ignore_list.txt")
DEFAULT_FAMOUS_PATH = os.path.join(SCRIPT_DIR, "famous_accounts.txt")
DEFAULT_DEACTIVATED_PATH = os.path.join(SCRIPT_DIR, "deactivated_accounts.txt")

FUZZY_TS_TOLERANCE = 5  # seconds
PLACEHOLDER_RE = re.compile(r"^(instagramuser|__deleted__.*|deleted_user.*|user\d{8,})$", re.IGNORECASE)


# --- FILE & DATA HELPERS ---

def fmt_ts(ts):
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d") if ts else "unknown"
    except (ValueError, OSError, OverflowError):
        return "unknown"


def profile_url(user):
    return f"https://www.instagram.com/{user}/?hl=en"


def is_placeholder_handle(user):
    return bool(PLACEHOLDER_RE.match(user.strip()))


def list_path_for(ltype):
    if ltype == "famous":
        return DEFAULT_FAMOUS_PATH
    if ltype == "deactivated":
        return DEFAULT_DEACTIVATED_PATH
    return DEFAULT_IGNORE_PATH


def read_names(path, lower=False):
    names = set()
    if not path or not os.path.isfile(path):
        return names
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            part = line.split("|")[0].split()
            name = part[0].lstrip("@") if part else ""
            if name:
                names.add(name.lower() if lower else name)
    return names


def write_names(path, names_iterable):
    cleaned = sorted({n.strip().lstrip("@").lower() for n in names_iterable if n.strip()})
    with open(path, "w", encoding="utf-8") as f:
        for n in cleaned:
            f.write(f"{n}\n")
    return cleaned


def append_names(path, usernames):
    existing = read_names(path, lower=True)
    added = 0
    to_add = []
    for u in usernames:
        clean = u.strip().lstrip("@").lower()
        if clean and clean not in existing:
            existing.add(clean)
            to_add.append(clean)
            added += 1
    if to_add:
        with open(path, "a", encoding="utf-8") as f:
            for u in to_add:
                f.write(f"{u}\n")
    return added


def remove_names(path, usernames):
    if not os.path.isfile(path):
        return 0
    remove_set = {u.strip().lstrip("@").lower() for u in usernames if u.strip()}
    existing = read_names(path, lower=True)
    remaining = existing - remove_set
    removed = len(existing) - len(remaining)
    if removed > 0:
        write_names(path, remaining)
    return removed


def parse_instagram_json(data):
    users = {}
    if isinstance(data, dict) and "followers" in data and isinstance(data["followers"], dict):
        for k, v in data["followers"].items():
            users[k] = int(v) if str(v).isdigit() else 0
        return users

    items = []
    if isinstance(data, dict):
        if "relationships_following" in data:
            items = data["relationships_following"]
        elif "relationships_followers" in data:
            items = data["relationships_followers"]
    elif isinstance(data, list):
        items = data

    for item in items:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        entries = item.get("string_list_data") or [{}]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = title or entry.get("value")
            if not name and "instagram.com/" in entry.get("href", ""):
                name = entry["href"].rstrip("/").split("/")[-1]
            if name:
                users.setdefault(name.strip(), int(entry.get("timestamp") or 0))
    return users


# --- ADVANCED HEURISTICS: RENAMES, DEACTIVATIONS, REACTIVATIONS ---

def _match_renames_single_list(lost, gained, old_ts, new_ts, tolerance=FUZZY_TS_TOLERANCE):
    candidates = []
    lost_with_ts = [(u, int(old_ts.get(u) or 0)) for u in lost if old_ts.get(u)]
    gained_with_ts = [(u, int(new_ts.get(u) or 0)) for u in gained if new_ts.get(u)]

    gained_by_ts = {}
    for g, gts in gained_with_ts:
        gained_by_ts.setdefault(gts, []).append(g)

    for l_user, lts in lost_with_ts:
        for offset in range(-tolerance, tolerance + 1):
            for g_user in gained_by_ts.get(lts + offset, ()):
                delta = abs(offset)
                sim = difflib.SequenceMatcher(None, l_user.lower(), g_user.lower()).ratio()
                candidates.append((delta, -sim, l_user, g_user, lts, sim))

    candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    used_old, used_new = set(), set()
    matches = []
    for delta, _neg_sim, l_user, g_user, lts, sim in candidates:
        if l_user in used_old or g_user in used_new:
            continue
        used_old.add(l_user)
        used_new.add(g_user)
        matches.append({
            "old": l_user,
            "new": g_user,
            "ts": lts,
            "delta": delta,
            "similarity": round(sim, 2)
        })
    return matches


def detect_renames_advanced(old_flw_ts, new_flw_ts, old_flg_ts, new_flg_ts):
    old_flw, new_flw = set(old_flw_ts), set(new_flw_ts)
    old_flg, new_flg = set(old_flg_ts), set(new_flg_ts)

    flw_matches = _match_renames_single_list(old_flw - new_flw, new_flw - old_flw, old_flw_ts, new_flw_ts)
    flg_matches = _match_renames_single_list(old_flg - new_flg, new_flg - old_flg, old_flg_ts, new_flg_ts)

    merged = {}
    for m in flw_matches:
        key = (m["old"], m["new"])
        merged[key] = {**m, "in_followers": True, "in_following": False}

    for m in flg_matches:
        key = (m["old"], m["new"])
        if key in merged:
            merged[key]["in_following"] = True
            merged[key]["delta"] = min(merged[key]["delta"], m["delta"])
        else:
            if any(k[0] == m["old"] or k[1] == m["new"] for k in merged):
                continue
            merged[key] = {**m, "in_followers": False, "in_following": True}

    results = []
    for item in merged.values():
        if item["in_followers"] and item["in_following"]:
            item["confidence"] = "High (both lists)"
            item["order"] = 0
        elif item["delta"] == 0:
            scope = "followers" if item["in_followers"] else "following"
            item["confidence"] = f"Exact timestamp ({scope})"
            item["order"] = 1
        else:
            scope = "followers" if item["in_followers"] else "following"
            item["confidence"] = f"Fuzzy ±{item['delta']}s ({scope})"
            item["order"] = 2
        results.append(item)

    results.sort(key=lambda r: (r["order"], -r["ts"], r["old"].lower()))
    return results


def detect_deactivated_and_blocks(old_flw, new_flw, old_flg, new_flg, renamed_old_set):
    deactivated = []

    old_mutuals = old_flw & old_flg
    vanished_both = (old_mutuals - new_flw - new_flg) - renamed_old_set
    for u in sorted(vanished_both, key=str.lower):
        deactivated.append({
            "user": u,
            "reason": "Probable deactivation / block (mutual vanished from both)",
            "order": 0
        })

    seen = set(vanished_both)
    for u in sorted((new_flw | new_flg), key=str.lower):
        if u not in seen and is_placeholder_handle(u):
            deactivated.append({
                "user": u,
                "reason": "Deleted account placeholder",
                "order": 1
            })
            seen.add(u)

    return deactivated


def detect_reactivations(earlier_snapshots, gained_flw, gained_flg, new_flw_ts, new_flg_ts, tolerance=FUZZY_TS_TOLERANCE):
    if not earlier_snapshots:
        return []

    hist_flw = {}
    hist_flg = {}
    for snap in earlier_snapshots:
        flw = snap.get("followers") or {}
        flg = snap.get("following") or {}
        taken = (snap.get("taken") or "")[:10]
        for u, ts in flw.items():
            ul = u.lower()
            if ul not in hist_flw and ts:
                hist_flw[ul] = (int(ts), taken)
        for u, ts in flg.items():
            ul = u.lower()
            if ul not in hist_flg and ts:
                hist_flg[ul] = (int(ts), taken)

    reactivations = []
    candidates = sorted(gained_flw | gained_flg, key=str.lower)
    for u in candidates:
        ul = u.lower()
        cur_flw_ts = int(new_flw_ts.get(u) or 0)
        cur_flg_ts = int(new_flg_ts.get(u) or 0)

        flw_match = False
        flg_match = False
        seen_date = ""

        if cur_flw_ts and ul in hist_flw:
            if abs(cur_flw_ts - hist_flw[ul][0]) <= tolerance:
                flw_match = True
                seen_date = hist_flw[ul][1]

        if cur_flg_ts and ul in hist_flg:
            if abs(cur_flg_ts - hist_flg[ul][0]) <= tolerance:
                flg_match = True
                seen_date = seen_date or hist_flg[ul][1]

        if not flw_match and not flg_match:
            continue

        if flw_match and flg_match:
            status = f"Reactivated (mutual restored, prev {seen_date})"
            order = 1
            ts = cur_flw_ts
        elif flg_match and not cur_flw_ts and ul in hist_flw:
            status = f"Reactivated & unfollowed you (prev {seen_date})"
            order = 0
            ts = cur_flg_ts
        elif flw_match:
            status = f"Reactivated (follower restored, prev {seen_date})"
            order = 2
            ts = cur_flw_ts
        else:
            status = f"Reactivated (following restored, prev {seen_date})"
            order = 3
            ts = cur_flg_ts

        reactivations.append({
            "user": u,
            "ts": ts,
            "reason": status,
            "order": order
        })

    reactivations.sort(key=lambda r: (r["order"], -r["ts"], r["user"].lower()))
    return reactivations


# --- STATE MANAGER ---

class AppState:
    def __init__(self):
        self.lock = threading.Lock()
        self.following_ts = {}
        self.followers_ts = {}
        self.source_label = ""
        self._snapshot_cache = {}
        self.config = self._load_json(CONFIG_PATH, {
            "hide_famous": True,
            "use_ignore": True,
            "show_fans": True,
            "auto_track_unfollowers": True,
            "visited": []
        })
        self.notes = self._load_json(NOTES_PATH, {})
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        for p in (DEFAULT_IGNORE_PATH, DEFAULT_FAMOUS_PATH, DEFAULT_DEACTIVATED_PATH):
            if not os.path.exists(p):
                open(p, "a", encoding="utf-8").close()

    @staticmethod
    def _load_json(path, default):
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    merged = dict(default)
                    merged.update(data)
                    return merged
            except Exception:
                pass
        return dict(default)

    def save_config(self):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.config, f, indent=2)

    def save_notes(self):
        with open(NOTES_PATH, "w", encoding="utf-8") as f:
            json.dump(self.notes, f, indent=2)

    def _get_snapshot_entry(self, filename):
        safe = os.path.basename(filename)
        full = os.path.join(SNAPSHOT_DIR, safe)
        if not os.path.isfile(full):
            self._snapshot_cache.pop(safe, None)
            return None
        try:
            st = os.stat(full)
            sig = (st.st_mtime_ns, st.st_size)
            cached = self._snapshot_cache.get(safe)
            if cached and cached[0] == sig:
                return cached[1], cached[2]
            with open(full, "r", encoding="utf-8") as f:
                d = json.load(f)
            flw = d.get("followers") or {}
            flg = d.get("following") or {}
            taken = d.get("taken") or safe[:-5]
            summary = {
                "filename": safe,
                "taken": taken,
                "followers_count": len(flw),
                "following_count": len(flg),
                "mutuals_count": len(set(flw) & set(flg))
            }
            self._snapshot_cache[safe] = (sig, d, summary)
            return d, summary
        except Exception:
            return None

    def list_snapshots(self):
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        files = sorted((fn for fn in os.listdir(SNAPSHOT_DIR) if fn.endswith(".json")), reverse=True)
        present = set(files)
        for stale in list(self._snapshot_cache):
            if stale not in present:
                self._snapshot_cache.pop(stale, None)
        out = []
        for fn in files:
            entry = self._get_snapshot_entry(fn)
            if entry:
                out.append(entry[1])
        return out

    def load_snapshot_data(self, filename):
        entry = self._get_snapshot_entry(filename)
        return entry[0] if entry else None

    def load_earlier_snapshots(self, before_filename):
        snaps = self.list_snapshots()
        earlier = []
        seen_target = False
        for s in snaps:
            if s["filename"] == before_filename:
                seen_target = True
                continue
            if seen_target:
                d = self.load_snapshot_data(s["filename"])
                if d:
                    earlier.append(d)
        return earlier

    def save_snapshot(self, following, followers):
        if not following and not followers:
            return None
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        existing = sorted(f for f in os.listdir(SNAPSHOT_DIR) if f.endswith(".json"))
        if existing:
            try:
                with open(os.path.join(SNAPSHOT_DIR, existing[-1]), "r", encoding="utf-8") as f:
                    last = json.load(f)
                if last.get("following") == following and last.get("followers") == followers:
                    return existing[-1]
            except Exception:
                pass
        name = datetime.now().strftime("%Y-%m-%d_%H%M%S") + ".json"
        payload = {
            "taken": datetime.now().isoformat(timespec="seconds"),
            "following": following,
            "followers": followers,
        }
        with open(os.path.join(SNAPSHOT_DIR, name), "w", encoding="utf-8") as f:
            json.dump(payload, f)
        return name

    def get_previous_snapshot(self, exclude_filename=None):
        snaps = self.list_snapshots()
        for s in snaps:
            if exclude_filename and s["filename"] == exclude_filename:
                continue
            d = self.load_snapshot_data(s["filename"])
            if d and isinstance(d.get("followers"), dict):
                return s["filename"], d
        return None, None


STATE = AppState()
SERVER_REF = None


# --- ANALYSIS ENGINE ---

def build_standard_analysis(following_ts, followers_ts, cfg, latest_snap_name=None):
    deactivated_set = read_names(DEFAULT_DEACTIVATED_PATH, lower=True)

    # Map lowercase -> original casing from current export
    flg_case = {u.lower(): u for u in following_ts}
    flw_case = {u.lower(): u for u in followers_ts}

    # Exclude manually flagged deactivated accounts from active counts & lists
    following = {u for u in following_ts if u.lower() not in deactivated_set}
    followers = {u for u in followers_ts if u.lower() not in deactivated_set}
    excluded_flg_count = len(following_ts) - len(following)
    excluded_flw_count = len(followers_ts) - len(followers)

    mutuals = following & followers
    raw_nfb = following - followers
    fans = followers - following

    famous_set = read_names(DEFAULT_FAMOUS_PATH, lower=True) if cfg.get("hide_famous", True) else set()
    ignore_set = read_names(DEFAULT_IGNORE_PATH, lower=True) if cfg.get("use_ignore", True) else set()

    famous_hidden_count = 0
    personal_ignored = []
    nfb_visible = []

    for u in raw_nfb:
        ul = u.lower()
        if ul in famous_set:
            famous_hidden_count += 1
            continue
        if ul in ignore_set:
            personal_ignored.append(u)
            continue
        nfb_visible.append(u)

    # Build manually flagged Deactivated tab rows
    deactivated_manual_rows = []
    for ul in sorted(deactivated_set):
        in_flg = ul in flg_case
        in_flw = ul in flw_case
        orig = flg_case.get(ul) or flw_case.get(ul) or ul
        ts = following_ts.get(orig) or followers_ts.get(orig) or 0
        if in_flg and in_flw:
            status_lbl = "Deactivated (in both)"
        elif in_flg:
            status_lbl = "Deactivated (in following)"
        elif in_flw:
            status_lbl = "Deactivated (in followers)"
        else:
            status_lbl = "Deactivated (absent from export)"
        deactivated_manual_rows.append({
            "user": orig,
            "label": f"@{orig}",
            "ts": ts,
            "date": fmt_ts(ts),
            "group": status_lbl,
            "url": profile_url(orig),
            "note": STATE.notes.get(ul, "")
        })

    new_unfollowers = []
    anomalies_rows = []
    compared_with = None

    if cfg.get("auto_track_unfollowers", True):
        prev_fn, prev_d = STATE.get_previous_snapshot(exclude_filename=latest_snap_name)
        if prev_fn and prev_d:
            compared_with = prev_fn
            prev_flw_ts = prev_d.get("followers") or {}
            prev_flg_ts = prev_d.get("following") or {}
            prev_flw = set(prev_flw_ts)
            prev_flg = set(prev_flg_ts)

            renames = detect_renames_advanced(prev_flw_ts, followers_ts, prev_flg_ts, following_ts)
            renamed_old = {r["old"] for r in renames}
            renamed_new = {r["new"] for r in renames}

            deactivated_auto = detect_deactivated_and_blocks(prev_flw, set(followers_ts), prev_flg, set(following_ts), renamed_old)
            # Exclude accounts already manually flagged as deactivated
            deactivated_auto = [d for d in deactivated_auto if d["user"].lower() not in deactivated_set]
            deact_users = {d["user"] for d in deactivated_auto}

            gained_flw = (set(followers_ts) - prev_flw) - renamed_new
            gained_flg = (set(following_ts) - prev_flg) - renamed_new
            earlier = STATE.load_earlier_snapshots(prev_fn)
            reactivations = detect_reactivations(earlier, gained_flw, gained_flg, followers_ts, following_ts)

            prev_flw_lower = {u.lower() for u in prev_flw}
            for u in nfb_visible:
                if u.lower() in prev_flw_lower and u not in deact_users and u not in renamed_new:
                    new_unfollowers.append(u)

            for r in renames:
                anomalies_rows.append({
                    "user": r["new"],
                    "label": f"@{r['old']} → @{r['new']}",
                    "ts": r["ts"],
                    "date": fmt_ts(r["ts"]),
                    "group": f"Rename • {r['confidence']}",
                    "url": profile_url(r["new"]),
                    "note": STATE.notes.get(r["new"].lower(), "")
                })
            for d_item in deactivated_auto:
                u = d_item["user"]
                ts = prev_flw_ts.get(u) or prev_flg_ts.get(u) or following_ts.get(u) or 0
                anomalies_rows.append({
                    "user": u,
                    "label": f"@{u}",
                    "ts": ts,
                    "date": fmt_ts(ts),
                    "group": d_item["reason"],
                    "url": profile_url(u),
                    "note": STATE.notes.get(u.lower(), "")
                })
            for rc in reactivations:
                u = rc["user"]
                anomalies_rows.append({
                    "user": u,
                    "label": f"@{u}",
                    "ts": rc["ts"],
                    "date": fmt_ts(rc["ts"]),
                    "group": rc["reason"],
                    "url": profile_url(u),
                    "note": STATE.notes.get(u.lower(), "")
                })
        else:
            for u in sorted((set(followers_ts) | set(following_ts)), key=str.lower):
                if is_placeholder_handle(u) and u.lower() not in deactivated_set:
                    ts = following_ts.get(u) or followers_ts.get(u) or 0
                    anomalies_rows.append({
                        "user": u,
                        "label": f"@{u}",
                        "ts": ts,
                        "date": fmt_ts(ts),
                        "group": "Deleted account placeholder",
                        "url": profile_url(u),
                        "note": STATE.notes.get(u.lower(), "")
                    })

    def make_rows(users, ts_map, group=""):
        rows = []
        for u in sorted(users, key=lambda x: (-ts_map.get(x, 0), x.lower())):
            ts = ts_map.get(u, 0)
            rows.append({
                "user": u,
                "label": f"@{u}",
                "ts": ts,
                "date": fmt_ts(ts),
                "group": group,
                "url": profile_url(u),
                "note": STATE.notes.get(u.lower(), "")
            })
        return rows

    follow_back_rate = round((len(mutuals) / len(following) * 100), 1) if following else 0.0

    return {
        "mode": "standard",
        "source": STATE.source_label,
        "updated": datetime.now().strftime("%H:%M:%S"),
        "compared_snapshot": compared_with,
        "stats": {
            "following": len(following),
            "followers": len(followers),
            "excluded_flg": excluded_flg_count,
            "excluded_flw": excluded_flw_count,
            "mutuals": len(mutuals),
            "nfb": len(nfb_visible),
            "fans": len(fans),
            "ignored": len(personal_ignored),
            "famous_hidden": famous_hidden_count,
            "deactivated_manual": len(deactivated_set),
            "new_unfollowers": len(new_unfollowers),
            "anomalies": len(anomalies_rows),
            "follow_back_rate": follow_back_rate,
        },
        "tabs": {
            "nfb": make_rows(nfb_visible, following_ts, "Not following back"),
            "new": make_rows(new_unfollowers, following_ts, "Unfollowed since last snapshot"),
            "anomalies": anomalies_rows,
            "deactivated_manual": deactivated_manual_rows,
            "fans": make_rows(fans, followers_ts, "Fan"),
            "mutuals": make_rows(mutuals, followers_ts, "Mutual"),
            "ignored": make_rows(personal_ignored, following_ts, "Personal ignore"),
        }
    }


def build_compare_analysis(old_snap_name, new_snap_name):
    old_d = STATE.load_snapshot_data(old_snap_name)
    if new_snap_name == "__current__":
        new_flw_ts = STATE.followers_ts
        new_flg_ts = STATE.following_ts
        new_label = "Current Upload"
    else:
        new_d = STATE.load_snapshot_data(new_snap_name)
        if not new_d:
            return {"error": f"Snapshot not found: {new_snap_name}"}
        new_flw_ts = new_d.get("followers") or {}
        new_flg_ts = new_d.get("following") or {}
        new_label = new_snap_name

    if not old_d:
        return {"error": f"Snapshot not found: {old_snap_name}"}

    deactivated_set = read_names(DEFAULT_DEACTIVATED_PATH, lower=True)

    old_flw_ts = old_d.get("followers") or {}
    old_flg_ts = old_d.get("following") or {}

    old_followers = {u for u in old_flw_ts if u.lower() not in deactivated_set}
    old_following = {u for u in old_flg_ts if u.lower() not in deactivated_set}
    new_followers = {u for u in new_flw_ts if u.lower() not in deactivated_set}
    new_following = {u for u in new_flg_ts if u.lower() not in deactivated_set}

    renames = detect_renames_advanced(old_flw_ts, new_flw_ts, old_flg_ts, new_flg_ts)
    renamed_old = {r["old"] for r in renames}
    renamed_new = {r["new"] for r in renames}

    deactivated = detect_deactivated_and_blocks(old_followers, new_followers, old_following, new_following, renamed_old)
    deact_users = {d["user"] for d in deactivated}

    gained_flw_raw = (new_followers - old_followers) - renamed_new
    gained_flg_raw = (new_following - old_following) - renamed_new
    earlier = STATE.load_earlier_snapshots(old_snap_name)
    reactivations = detect_reactivations(earlier, gained_flw_raw, gained_flg_raw, new_flw_ts, new_flg_ts)
    react_users = {r["user"] for r in reactivations}

    lost = (old_followers - new_followers) - renamed_old - deact_users
    gained = gained_flw_raw - react_users

    gained_rows = []
    for u in sorted(gained, key=lambda x: (0 if x in new_following else 1, -new_flw_ts.get(x, 0), x.lower())):
        ts = new_flw_ts.get(u, 0)
        gained_rows.append({
            "user": u, "label": f"@{u}", "ts": ts, "date": fmt_ts(ts),
            "group": "New mutual" if u in new_following else "New fan",
            "url": profile_url(u), "note": STATE.notes.get(u.lower(), "")
        })

    lost_rows = []
    for u in sorted(lost, key=lambda x: (0 if x in new_following else 1, -old_flw_ts.get(x, 0), x.lower())):
        ts = old_flw_ts.get(u, 0)
        lost_rows.append({
            "user": u, "label": f"@{u}", "ts": ts, "date": fmt_ts(ts),
            "group": "Snake (you still follow)" if u in new_following else "Clean break",
            "url": profile_url(u), "note": STATE.notes.get(u.lower(), "")
        })

    deact_rows = []
    for d_item in deactivated:
        u = d_item["user"]
        ts = old_flw_ts.get(u) or old_flg_ts.get(u) or new_flg_ts.get(u) or 0
        deact_rows.append({
            "user": u, "label": f"@{u}", "ts": ts, "date": fmt_ts(ts),
            "group": d_item["reason"],
            "url": profile_url(u), "note": STATE.notes.get(u.lower(), "")
        })

    rename_rows = []
    for r in renames:
        rename_rows.append({
            "user": r["new"], "label": f"@{r['old']} → @{r['new']}", "ts": r["ts"], "date": fmt_ts(r["ts"]),
            "group": r["confidence"],
            "url": profile_url(r["new"]), "note": STATE.notes.get(r["new"].lower(), "")
        })

    react_rows = []
    for rc in reactivations:
        u = rc["user"]
        react_rows.append({
            "user": u, "label": f"@{u}", "ts": rc["ts"], "date": fmt_ts(rc["ts"]),
            "group": rc["reason"],
            "url": profile_url(u), "note": STATE.notes.get(u.lower(), "")
        })

    return {
        "mode": "compare",
        "old_label": old_snap_name,
        "new_label": new_label,
        "updated": datetime.now().strftime("%H:%M:%S"),
        "stats": {
            "old_count": len(old_followers),
            "new_count": len(new_followers),
            "net": len(new_followers) - len(old_followers),
            "gained": len(gained),
            "lost": len(lost),
            "deactivated": len(deactivated),
            "renames": len(renames),
            "reactivations": len(reactivations),
        },
        "tabs": {
            "lost": lost_rows,
            "gained": gained_rows,
            "deactivated": deact_rows,
            "renames": rename_rows,
            "reactivations": react_rows,
        }
    }


def write_html_export(filename, title, rows):
    css = (
        ":root{color-scheme:dark}*{box-sizing:border-box}"
        "body{margin:0;padding:40px 16px;background:#0b0e14;color:#e6e9ef;font-family:system-ui,-apple-system,Segoe UI,sans-serif}"
        ".wrap{max-width:760px;margin:0 auto}"
        "h1{font-size:28px;margin:0 0 6px;background:linear-gradient(90deg,#38bdf8,#818cf8);-webkit-background-clip:text;color:transparent}"
        ".meta{color:#64748b;font-size:13px;margin-bottom:24px}"
        "section{background:#131822;border:1px solid #1e293b;border-radius:14px;padding:18px 22px}"
        "ul{list-style:none;margin:0;padding:0}"
        "li{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 0;border-top:1px solid #1e293b}"
        "li:first-child{border-top:0}"
        "a{color:#38bdf8;text-decoration:none;font-weight:600}a:hover{text-decoration:underline}"
        "span{color:#64748b;font-size:13px}"
    )
    out = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        f"<title>{html_lib.escape(title)}</title><style>{css}</style></head><body><div class='wrap'>",
        f"<h1>{html_lib.escape(title)}</h1>",
        f"<div class='meta'>Generated {datetime.now():%Y-%m-%d %H:%M} • {len(rows)} accounts</div><section><ul>"
    ]
    for r in rows:
        u = r.get("user", "")
        lbl = r.get("label", f"@{u}")
        dt = r.get("date", "unknown")
        out.append(f'<li><a href="{html_lib.escape(profile_url(u))}" target="_blank">{html_lib.escape(lbl)}</a><span>{html_lib.escape(dt)}</span></li>')
    out.append("</ul></section></div></body></html>")
    full = os.path.join(SCRIPT_DIR, filename)
    with open(full, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    return full


# --- FRONTEND HTML/CSS/JS ---

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Follower Analyzer 4.2</title>
<style>
  :root {
    --bg: #0b0e14;
    --sidebar: #111620;
    --card: #161c28;
    --card-hover: #1e2636;
    --input: #0e131c;
    --border: #232c3d;
    --border-hover: #384660;
    --text: #e8ecf4;
    --sub: #94a3b8;
    --dim: #64748b;
    --blue: #38bdf8;
    --purple: #818cf8;
    --green: #34d399;
    --red: #f87171;
    --amber: #fbbf24;
    --orange: #fb923c;
    --teal: #2dd4bf;
    --grad: linear-gradient(135deg, #2f8cff 0%, #8b5cf6 100%);
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; height: 100%; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI Variable Text", "Segoe UI", Inter, sans-serif;
    font-size: 14px; overflow: hidden; }

  .app { display: grid; grid-template-columns: 340px 1fr; height: 100vh; }

  .sidebar { background: var(--sidebar); border-right: 1px solid var(--border); display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
  .top-bar { height: 3px; background: var(--grad); flex-shrink: 0; }
  .brand { display: flex; align-items: center; gap: 12px; padding: 18px 20px 12px; }
  .logo { width: 40px; height: 40px; border-radius: 12px; background: var(--grad); display: grid; place-items: center; font-weight: 800; font-size: 18px; color: #fff; box-shadow: 0 6px 18px rgba(47,140,255,0.28); }
  .brand h1 { margin: 0; font-size: 16px; font-weight: 700; letter-spacing: -0.01em; }
  .brand span { font-size: 12px; color: var(--dim); }

  .sb-scroll { flex: 1; overflow-y: auto; padding: 4px 20px 20px; }
  .sb-scroll::-webkit-scrollbar { width: 6px; }
  .sb-scroll::-webkit-scrollbar-thumb { background: var(--border); border-radius: 6px; }

  .sec-label { font-size: 11px; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; color: var(--dim); margin: 18px 0 8px; display: flex; justify-content: space-between; align-items: center; }

  .mode-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .mode-card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; cursor: pointer; transition: 0.15s; text-align: left; }
  .mode-card:hover { border-color: var(--border-hover); background: var(--card-hover); }
  .mode-card.active { border-color: var(--blue); background: rgba(56,189,248,0.1); }
  .mode-card strong { display: block; font-size: 13px; color: var(--text); margin-bottom: 2px; }
  .mode-card small { font-size: 11px; color: var(--sub); line-height: 1.3; display: block; }

  .dropzone { background: var(--card); border: 1.5px dashed var(--border-hover); border-radius: 12px; padding: 18px 14px; text-align: center; cursor: pointer; transition: 0.18s; }
  .dropzone:hover, .dropzone.dragover { border-color: var(--blue); background: rgba(56,189,248,0.08); }
  .dropzone .dz-icon { font-size: 22px; margin-bottom: 4px; }
  .dropzone strong { display: block; font-size: 13px; color: var(--text); }
  .dropzone p { margin: 4px 0 0; font-size: 11.5px; color: var(--sub); }
  .dz-status { margin-top: 8px; font-size: 11.5px; color: var(--green); font-weight: 600; display: none; }

  .opt-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 4px 14px; }
  .opt-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 0; border-bottom: 1px solid var(--border); }
  .opt-row:last-child { border-bottom: 0; }
  .opt-text strong { display: block; font-size: 13px; font-weight: 600; }
  .opt-text small { font-size: 11.5px; color: var(--dim); display: block; margin-top: 2px; line-height: 1.3; }

  .switch { position: relative; width: 40px; height: 22px; flex-shrink: 0; }
  .switch input { opacity: 0; width: 0; height: 0; }
  .slider { position: absolute; inset: 0; background: #334155; border-radius: 999px; cursor: pointer; transition: 0.2s; }
  .slider:before { content: ""; position: absolute; width: 16px; height: 16px; left: 3px; top: 3px; background: #fff; border-radius: 50%; transition: 0.2s; }
  input:checked + .slider { background: #2f8cff; }
  input:checked + .slider:before { transform: translateX(18px); }

  .field-group { margin-bottom: 10px; }
  .field-group label { display: block; font-size: 11.5px; color: var(--sub); margin-bottom: 4px; }
  select { width: 100%; background: var(--input); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 12.5px; outline: none; }
  select:focus { border-color: var(--blue); }

  .btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; border: 1px solid var(--border); background: var(--card); color: var(--text); padding: 8px 14px; border-radius: 8px; font-size: 12.5px; font-weight: 600; cursor: pointer; transition: 0.15s; font-family: inherit; }
  .btn:hover:not(:disabled) { background: var(--card-hover); border-color: var(--border-hover); }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-primary { background: var(--grad); border: none; color: #fff; padding: 11px 16px; font-size: 13.5px; width: 100%; border-radius: 10px; }
  .btn-primary:hover:not(:disabled) { filter: brightness(1.1); }
  .btn-sm { padding: 5px 8px; font-size: 11.5px; border-radius: 6px; }
  .btn-danger { color: var(--red); border-color: rgba(248,113,113,0.3); }
  .btn-danger:hover { background: rgba(248,113,113,0.12); }

  .sb-footer { padding: 14px 20px; border-top: 1px solid var(--border); display: flex; flex-direction: column; gap: 8px; background: var(--sidebar); }
  .sb-footer-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; }

  .main { display: flex; flex-direction: column; height: 100vh; overflow: hidden; padding: 20px 28px 14px; }

  .topbar { display: flex; align-items: center; gap: 12px; margin-bottom: 14px; }
  .search-wrap { flex: 1; position: relative; }
  .search-wrap input { width: 100%; background: var(--input); border: 1px solid var(--border); border-radius: 10px; padding: 10px 34px 10px 14px; color: var(--text); font-size: 13.5px; outline: none; }
  .search-wrap input:focus { border-color: var(--blue); }
  .search-clear { position: absolute; right: 10px; top: 50%; transform: translateY(-50%); background: none; border: none; color: var(--dim); cursor: pointer; font-size: 14px; display: none; }

  .stats-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 14px; }
  .stat-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 12px 16px; position: relative; overflow: hidden; }
  .stat-card::before { content: ""; position: absolute; top: 0; left: 0; right: 0; height: 3px; background: var(--accent, var(--blue)); }
  .stat-title { font-size: 11.5px; font-weight: 600; color: var(--sub); text-transform: uppercase; letter-spacing: 0.04em; }
  .stat-val { font-size: 26px; font-weight: 800; margin: 4px 0 2px; letter-spacing: -0.02em; }
  .stat-sub { font-size: 11.5px; color: var(--dim); }

  .charts-row { display: grid; grid-template-columns: 1.4fr 1fr; gap: 12px; margin-bottom: 14px; }
  .chart-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 12px 16px; }
  .chart-title { font-size: 12px; font-weight: 700; color: var(--sub); margin-bottom: 8px; display: flex; justify-content: space-between; }
  .ratio-bar { height: 10px; border-radius: 999px; background: var(--input); overflow: hidden; display: flex; margin: 10px 0 8px; }
  .ratio-legend { display: flex; gap: 14px; font-size: 11.5px; color: var(--sub); flex-wrap: wrap; }
  .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 5px; }

  .tabs-bar { display: flex; align-items: center; justify-content: space-between; border-bottom: 1px solid var(--border); margin-bottom: 10px; gap: 12px; }
  .tabs { display: flex; gap: 16px; overflow-x: auto; }
  .tab { background: none; border: none; color: var(--sub); font-size: 13px; font-weight: 600; padding: 8px 2px 10px; cursor: pointer; position: relative; display: flex; align-items: center; gap: 7px; white-space: nowrap; }
  .tab:hover { color: var(--text); }
  .tab.active { color: var(--text); }
  .tab.active::after { content: ""; position: absolute; left: 0; right: 0; bottom: -1px; height: 2px; background: var(--tab-color, var(--blue)); }
  .badge { font-size: 11px; padding: 1px 7px; border-radius: 999px; background: var(--card-hover); color: var(--sub); font-weight: 700; }
  .tab.active .badge { background: rgba(56,189,248,0.18); color: var(--tab-color, var(--blue)); }

  .bulk-bar { display: none; align-items: center; gap: 8px; background: rgba(47,140,255,0.12); border: 1px solid rgba(47,140,255,0.35); border-radius: 8px; padding: 6px 12px; margin-bottom: 10px; font-size: 12.5px; flex-wrap: wrap; }
  .bulk-bar.show { display: flex; }

  .table-panel { flex: 1; background: var(--card); border: 1px solid var(--border); border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; min-height: 0; }
  .table-scroll { flex: 1; overflow-y: auto; }
  .table-scroll::-webkit-scrollbar { width: 8px; }
  .table-scroll::-webkit-scrollbar-thumb { background: var(--border-hover); border-radius: 8px; }

  table { width: 100%; border-collapse: collapse; }
  thead { position: sticky; top: 0; background: #131823; z-index: 2; }
  th { text-align: left; padding: 10px 12px; font-size: 11.5px; font-weight: 700; color: var(--sub); text-transform: uppercase; letter-spacing: 0.04em; border-bottom: 1px solid var(--border); cursor: pointer; user-select: none; }
  th:hover { color: var(--text); }
  td { padding: 9px 12px; border-bottom: 1px solid rgba(35,44,61,0.55); vertical-align: middle; }
  tr:hover td { background: rgba(255,255,255,0.025); }
  tr.visited .user-link { color: var(--dim); }
  .user-link { color: var(--text); text-decoration: none; font-weight: 600; }
  .user-link:hover { color: var(--blue); text-decoration: underline; }
  .deact-toggle-name { background: none; border: none; padding: 0; color: var(--orange); font: inherit; font-weight: 600; cursor: pointer; text-align: left; }
  .deact-toggle-name:hover { color: var(--green); text-decoration: underline; }
  .note-pill { display: inline-block; margin-left: 8px; font-size: 11px; color: var(--amber); background: rgba(251,191,36,0.12); padding: 1px 7px; border-radius: 6px; }
  .group-tag { font-size: 11.5px; color: var(--sub); }
  .row-actions { display: flex; gap: 5px; justify-content: flex-end; opacity: 0.45; transition: 0.15s; }
  tr:hover .row-actions { opacity: 1; }
  .icon-btn { background: var(--input); border: 1px solid var(--border); color: var(--sub); border-radius: 6px; padding: 4px 8px; font-size: 11px; cursor: pointer; font-weight: 600; white-space: nowrap; }
  .icon-btn:hover { color: var(--text); border-color: var(--border-hover); background: var(--card-hover); }
  .icon-btn.deact { color: var(--orange); border-color: rgba(251,146,60,0.35); }
  .icon-btn.deact:hover { background: rgba(251,146,60,0.14); color: #fff; }
  .icon-btn.react { color: var(--green); border-color: rgba(52,211,153,0.35); }
  .icon-btn.react:hover { background: rgba(52,211,153,0.14); color: #fff; }

  .empty-state { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; padding: 40px; color: var(--sub); }
  .empty-state h2 { margin: 0 0 8px; font-size: 18px; color: var(--text); }

  .statusbar { display: flex; align-items: center; justify-content: space-between; padding-top: 10px; font-size: 12px; color: var(--sub); gap: 12px; }
  .status-actions { display: flex; gap: 8px; align-items: center; }

  .modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,0.65); backdrop-filter: blur(4px); display: none; align-items: center; justify-content: center; z-index: 50; }
  .modal-bg.open { display: flex; }
  .modal { background: var(--sidebar); border: 1px solid var(--border); border-radius: 14px; width: 540px; max-width: 92vw; max-height: 82vh; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 24px 60px rgba(0,0,0,0.6); }
  .modal-hdr { padding: 16px 20px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
  .modal-hdr h3 { margin: 0; font-size: 15px; }
  .modal-body { padding: 16px 20px; overflow-y: auto; flex: 1; }
  .modal-body textarea { width: 100%; height: 280px; background: var(--input); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 10px; font-family: ui-monospace, Consolas, monospace; font-size: 12.5px; resize: vertical; outline: none; }
  .modal-ftr { padding: 12px 20px; border-top: 1px solid var(--border); display: flex; justify-content: flex-end; gap: 8px; }

  .toast { position: fixed; bottom: 20px; right: 24px; background: #1e293b; border: 1px solid var(--border-hover); color: var(--text); padding: 10px 16px; border-radius: 10px; font-size: 13px; box-shadow: 0 10px 28px rgba(0,0,0,0.45); opacity: 0; transform: translateY(10px); transition: 0.2s; pointer-events: none; z-index: 100; }
  .toast.show { opacity: 1; transform: translateY(0); }
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div class="top-bar"></div>
    <div class="brand">
      <div class="logo">F</div>
      <div>
        <h1>Follower Analyzer</h1>
        <span>v4.2 Web • Localhost</span>
      </div>
    </div>

    <div class="sb-scroll">
      <div class="sec-label">Analysis Mode</div>
      <div class="mode-grid">
        <button class="mode-card active" id="modeStandard" onclick="setMode('standard')">
          <strong>Standard</strong>
          <small>Who doesn't follow back</small>
        </button>
        <button class="mode-card" id="modeCompare" onclick="setMode('compare')">
          <strong>Time Machine</strong>
          <small>Compare two snapshots</small>
        </button>
      </div>

      <div class="sec-label">Data Input</div>
      <div class="dropzone" id="dropzone" onclick="document.getElementById('fileInput').click()">
        <div class="dz-icon">📦</div>
        <strong>Drop Instagram .zip or JSONs</strong>
        <p>Supports full .zip export or multiple followers_*.json + following.json</p>
        <div class="dz-status" id="dzStatus"></div>
        <input type="file" id="fileInput" multiple accept=".zip,.json" style="display:none">
      </div>

      <div id="standardOptions">
        <div class="sec-label">Filters &amp; Lists</div>
        <div class="opt-card">
          <div class="opt-row">
            <div class="opt-text">
              <strong>Hide famous accounts</strong>
              <small>Completely hides celebs/brands from famous_accounts.txt</small>
            </div>
            <label class="switch"><input type="checkbox" id="optFamous" onchange="saveAndRefresh()"><span class="slider"></span></label>
          </div>
          <div class="opt-row">
            <div class="opt-text">
              <strong>Personal ignore list</strong>
              <small>Moves ignore_list.txt accounts to the Ignored tab</small>
            </div>
            <label class="switch"><input type="checkbox" id="optIgnore" onchange="saveAndRefresh()"><span class="slider"></span></label>
          </div>
          <div class="opt-row">
            <div class="opt-text">
              <strong>Auto-spot changes</strong>
              <small>Detects new unfollowers, renames &amp; deactivations vs last snapshot</small>
            </div>
            <label class="switch"><input type="checkbox" id="optTrack" onchange="saveAndRefresh()"><span class="slider"></span></label>
          </div>
          <div class="opt-row">
            <div class="opt-text">
              <strong>Show fans tab</strong>
              <small>People who follow you that you don't follow back</small>
            </div>
            <label class="switch"><input type="checkbox" id="optFans" onchange="saveAndRefresh()"><span class="slider"></span></label>
          </div>
        </div>
      </div>

      <div id="compareOptions" style="display:none">
        <div class="sec-label">Snapshot Comparison</div>
        <div class="opt-card" style="padding:12px 14px">
          <div class="field-group">
            <label>Older Snapshot (Before)</label>
            <select id="snapOld"></select>
          </div>
          <div class="field-group" style="margin-bottom:0">
            <label>Newer Snapshot (After)</label>
            <select id="snapNew"></select>
          </div>
        </div>
      </div>
    </div>

    <div class="sb-footer">
      <button class="btn btn-primary" id="runBtn" onclick="runAnalysis()">Run Analysis</button>
      <div class="sb-footer-row">
        <button class="btn btn-sm" onclick="openListModal('ignore')">Ignore</button>
        <button class="btn btn-sm" onclick="openListModal('famous')">Famous</button>
        <button class="btn btn-sm" onclick="openListModal('deactivated')">Deact</button>
        <button class="btn btn-sm btn-danger" onclick="shutdownServer()" title="Stop local Python server">Quit</button>
      </div>
    </div>
  </aside>

  <main class="main">
    <div class="topbar">
      <div class="search-wrap">
        <input type="text" id="searchInput" placeholder="Search usernames, categories, or notes... (Press /)" oninput="onSearch()">
        <button class="search-clear" id="searchClear" onclick="clearSearch()">✕</button>
      </div>
      <button class="btn" onclick="toggleCharts()" id="chartsToggleBtn">Hide Charts</button>
    </div>

    <div id="dashboardArea" style="display:none">
      <div class="stats-grid" id="statsGrid"></div>
      <div class="charts-row" id="chartsRow">
        <div class="chart-card">
          <div class="chart-title">
            <span id="chartLeftTitle">Follower Growth History (Snapshots)</span>
            <span id="chartLeftMeta" style="color:var(--dim);font-weight:500"></span>
          </div>
          <div id="timelineChart" style="height:86px"></div>
        </div>
        <div class="chart-card">
          <div class="chart-title">
            <span id="chartRightTitle">Relationship Breakdown</span>
            <span id="chartRightMeta" style="color:var(--dim);font-weight:500"></span>
          </div>
          <div id="breakdownChart"></div>
        </div>
      </div>
    </div>

    <div class="tabs-bar" id="tabsBar" style="display:none">
      <div class="tabs" id="tabsContainer"></div>
      <div style="font-size:12px;color:var(--dim)" id="metaInfo"></div>
    </div>

    <div class="bulk-bar" id="bulkBar">
      <strong id="bulkCount">0 selected</strong>
      <button class="btn btn-sm" onclick="bulkOpen()">Open Profiles</button>
      <button class="btn btn-sm" onclick="bulkCopy(false)">Copy Names</button>
      <button class="btn btn-sm" onclick="bulkCopy(true)">Copy Links</button>
      <button class="btn btn-sm" id="bulkIgnoreBtn" onclick="bulkListAction('ignore', 'add')">+ Ignore</button>
      <button class="btn btn-sm" id="bulkFamousBtn" onclick="bulkListAction('famous', 'add')">+ Famous</button>
      <button class="btn btn-sm" id="bulkDeactBtn" onclick="bulkListAction('deactivated', 'add')">+ Deactivated</button>
      <button class="btn btn-sm" id="bulkReactBtn" style="display:none" onclick="bulkListAction('deactivated', 'remove')">Mark Reactivated</button>
      <button class="btn btn-sm" id="bulkUnignoreBtn" style="display:none" onclick="bulkListAction('ignore', 'remove')">Un-ignore</button>
      <button class="btn btn-sm" style="margin-left:auto" onclick="clearSelection()">Clear</button>
    </div>

    <div class="table-panel">
      <div class="empty-state" id="emptyState">
        <h2>Ready to analyze</h2>
        <p style="max-width:420px;line-height:1.5">Drag and drop your Instagram <strong>.zip</strong> export (or <code>following.json</code> + <code>followers_1.json</code>) on the left, or switch to <strong>Time Machine</strong> to inspect saved snapshots.</p>
      </div>
      <div class="table-scroll" id="tableWrap" style="display:none">
        <table>
          <thead>
            <tr>
              <th style="width:36px;cursor:default"><input type="checkbox" id="selectAllBox" onclick="toggleSelectAll(this.checked)"></th>
              <th onclick="sortBy('user')">Username <span id="sort_user"></span></th>
              <th onclick="sortBy('group')" id="thGroup">Category / Signal <span id="sort_group"></span></th>
              <th onclick="sortBy('ts')" style="width:120px">Date <span id="sort_ts"></span></th>
              <th style="width:265px;text-align:right;cursor:default">Actions</th>
            </tr>
          </thead>
          <tbody id="tableBody"></tbody>
        </table>
      </div>
    </div>

    <div class="statusbar">
      <span id="statusText">Local server running.</span>
      <div class="status-actions">
        <button class="btn btn-sm" id="btnCopyVisible" disabled onclick="copyAllVisible()">Copy Visible</button>
        <button class="btn btn-sm" id="btnExportTxt" disabled onclick="exportTab('txt')">Export .txt</button>
        <button class="btn btn-sm" id="btnExportCsv" disabled onclick="exportTab('csv')">Export .csv</button>
        <button class="btn btn-sm" id="btnExportHtml" disabled onclick="exportTab('html')">Export .html</button>
      </div>
    </div>
  </main>
</div>

<div class="modal-bg" id="listModal">
  <div class="modal">
    <div class="modal-hdr">
      <h3 id="modalTitle">Edit List</h3>
      <button class="btn btn-sm" onclick="closeModal()">✕</button>
    </div>
    <div class="modal-body">
      <p style="margin:0 0 10px;font-size:12px;color:var(--sub)" id="modalDesc">One username per line.</p>
      <textarea id="modalTextarea" spellcheck="false"></textarea>
    </div>
    <div class="modal-ftr">
      <button class="btn" onclick="closeModal()">Cancel</button>
      <button class="btn btn-primary" style="width:auto;padding:8px 18px" onclick="saveListModal()">Save Changes</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
const ROW_CHUNK_SIZE = 150;

let state = {
  mode: 'standard',
  data: null,
  snapshots: [],
  visited: new Set(),
  activeTab: 'nfb',
  filter: '',
  sortCol: 'ts',
  sortAsc: false,
  selected: new Set(),
  lastCheckedIdx: null,
  chartsVisible: true,
  chartsDirty: false,
  editingListType: null,
  visibleRows: [],
  renderedCount: 0,
  tabDefsKey: '',
  tabDefs: [],
  searchTimer: null
};

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...opts
  });
  return res.json();
}

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => el.classList.remove('show'), 2800);
}

async function init() {
  const boot = await api('/api/init');
  document.getElementById('optFamous').checked = !!boot.config.hide_famous;
  document.getElementById('optIgnore').checked = !!boot.config.use_ignore;
  document.getElementById('optTrack').checked = !!boot.config.auto_track_unfollowers;
  document.getElementById('optFans').checked = !!boot.config.show_fans;
  state.visited = new Set((boot.config.visited || []).map(x => x.toLowerCase()));
  state.snapshots = boot.snapshots || [];
  populateSnapshotSelects();

  if (boot.has_current) {
    document.getElementById('dzStatus').style.display = 'block';
    document.getElementById('dzStatus').textContent = `Loaded: ${boot.source_label}`;
    runAnalysis();
  } else if (state.snapshots.length > 0) {
    setStatus(`Found ${state.snapshots.length} saved snapshot(s). Drop new files or switch to Time Machine.`);
  }
}

function populateSnapshotSelects() {
  const oldSel = document.getElementById('snapOld');
  const newSel = document.getElementById('snapNew');
  oldSel.innerHTML = '';
  newSel.innerHTML = '';

  const optCurr = document.createElement('option');
  optCurr.value = '__current__';
  optCurr.textContent = 'Current Uploaded Files';
  newSel.appendChild(optCurr);

  state.snapshots.forEach(s => {
    const label = `${s.taken.replace('T', ' ')} (${s.followers_count} flw)`;
    const o1 = document.createElement('option');
    o1.value = s.filename; o1.textContent = label;
    oldSel.appendChild(o1);

    const o2 = document.createElement('option');
    o2.value = s.filename; o2.textContent = label;
    newSel.appendChild(o2);
  });

  if (state.snapshots.length >= 2) {
    newSel.selectedIndex = 1;
    oldSel.selectedIndex = 1;
  } else if (state.snapshots.length === 1) {
    oldSel.selectedIndex = 0;
  }
}

function setMode(m) {
  state.mode = m;
  document.getElementById('modeStandard').classList.toggle('active', m === 'standard');
  document.getElementById('modeCompare').classList.toggle('active', m === 'compare');
  document.getElementById('standardOptions').style.display = m === 'standard' ? 'block' : 'none';
  document.getElementById('compareOptions').style.display = m === 'compare' ? 'block' : 'none';
}

function toggleCharts() {
  state.chartsVisible = !state.chartsVisible;
  document.getElementById('chartsRow').style.display = state.chartsVisible ? 'grid' : 'none';
  document.getElementById('chartsToggleBtn').textContent = state.chartsVisible ? 'Hide Charts' : 'Show Charts';
  if (state.chartsVisible && state.chartsDirty && state.data) {
    renderChartsIfVisible();
  }
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && state.chartsVisible && state.chartsDirty && state.data) {
    renderChartsIfVisible();
  }
});

const dz = document.getElementById('dropzone');
const fi = document.getElementById('fileInput');
['dragenter', 'dragover'].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.add('dragover'); }));
['dragleave', 'drop'].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.remove('dragover'); }));
dz.addEventListener('drop', e => handleFiles(e.dataTransfer.files));
fi.addEventListener('change', e => handleFiles(e.target.files));

async function handleFiles(fileList) {
  if (!fileList || !fileList.length) return;
  setStatus('Reading uploaded files...');
  const payload = [];
  for (const f of fileList) {
    const buf = await f.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let bin = '';
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    payload.push({ name: f.name, data_b64: btoa(bin) });
  }
  const res = await api('/api/upload', { method: 'POST', body: JSON.stringify({ files: payload }) });
  if (res.error) {
    toast(res.error);
    setStatus(res.error);
    return;
  }
  const st = document.getElementById('dzStatus');
  st.style.display = 'block';
  st.textContent = `✓ ${res.following_count} following • ${res.followers_count} followers`;
  state.snapshots = res.snapshots || state.snapshots;
  populateSnapshotSelects();
  toast(`Loaded ${res.source_label}`);
  if (state.mode === 'standard') runAnalysis();
}

async function saveAndRefresh() {
  const cfg = {
    hide_famous: document.getElementById('optFamous').checked,
    use_ignore: document.getElementById('optIgnore').checked,
    auto_track_unfollowers: document.getElementById('optTrack').checked,
    show_fans: document.getElementById('optFans').checked,
  };
  await api('/api/config', { method: 'POST', body: JSON.stringify(cfg) });
  if (state.data && state.mode === 'standard') runAnalysis();
}

async function runAnalysis() {
  state.selected.clear();
  updateBulkBar();
  if (state.mode === 'standard') {
    const res = await api('/api/analyze', { method: 'POST', body: JSON.stringify({ mode: 'standard' }) });
    if (res.error) { toast(res.error); return; }
    state.data = res;
    renderDashboard();
  } else {
    const oldSnap = document.getElementById('snapOld').value;
    const newSnap = document.getElementById('snapNew').value;
    if (!oldSnap) { toast('No saved snapshots available to compare.'); return; }
    const res = await api('/api/analyze', { method: 'POST', body: JSON.stringify({ mode: 'compare', old_snap: oldSnap, new_snap: newSnap }) });
    if (res.error) { toast(res.error); return; }
    state.data = res;
    renderDashboard();
  }
}

function renderDashboard() {
  const d = state.data;
  document.getElementById('emptyState').style.display = 'none';
  document.getElementById('dashboardArea').style.display = 'block';
  document.getElementById('tabsBar').style.display = 'flex';
  document.getElementById('tableWrap').style.display = 'block';
  ['btnCopyVisible','btnExportTxt','btnExportCsv','btnExportHtml'].forEach(id => document.getElementById(id).disabled = false);

  const sg = document.getElementById('statsGrid');
  if (d.mode === 'standard') {
    const s = d.stats;
    const deactNote = s.deactivated_manual > 0
      ? ` • ${s.deactivated_manual} deactivated excl.`
      : '';
    sg.innerHTML = `
      <div class="stat-card" style="--accent:var(--blue)"><div class="stat-title">Following / Followers</div><div class="stat-val">${s.following} <span style="font-size:15px;color:var(--dim)">/ ${s.followers}</span></div><div class="stat-sub">Ratio: ${s.following ? (s.followers/s.following).toFixed(2) : '0.00'}x${deactNote}</div></div>
      <div class="stat-card" style="--accent:var(--amber)"><div class="stat-title">Not Following Back</div><div class="stat-val" style="color:var(--amber)">${s.nfb}</div><div class="stat-sub">${s.famous_hidden} famous hidden • ${s.ignored} ignored</div></div>
      <div class="stat-card" style="--accent:var(--green)"><div class="stat-title">Mutuals</div><div class="stat-val" style="color:var(--green)">${s.mutuals}</div><div class="stat-sub">${s.follow_back_rate}% follow-back rate</div></div>
      <div class="stat-card" style="--accent:var(--red)"><div class="stat-title">New Unfollowers</div><div class="stat-val" style="color:var(--red)">${s.new_unfollowers}</div><div class="stat-sub">${s.anomalies} detected changes</div></div>
    `;
    const tabDefs = [
      { key: 'nfb', label: 'Not Following Back', color: 'var(--amber)' },
      { key: 'new', label: 'New Unfollowers', color: 'var(--red)' },
      { key: 'deactivated_manual', label: 'Deactivated', color: 'var(--orange)' },
      { key: 'anomalies', label: 'Detected Changes', color: 'var(--teal)' },
    ];
    if (document.getElementById('optFans').checked) tabDefs.push({ key: 'fans', label: 'Fans', color: 'var(--green)' });
    tabDefs.push({ key: 'mutuals', label: 'Mutuals', color: 'var(--blue)' });
    if (document.getElementById('optIgnore').checked) tabDefs.push({ key: 'ignored', label: 'Personal Ignored', color: 'var(--purple)' });

    if (!tabDefs.some(t => t.key === state.activeTab)) state.activeTab = 'nfb';
    renderTabs(tabDefs);
    document.getElementById('metaInfo').textContent = `${d.source || 'Active'} • Updated ${d.updated}`;
    renderChartsIfVisible();
  } else {
    const s = d.stats;
    const netColor = s.net > 0 ? 'var(--green)' : s.net < 0 ? 'var(--red)' : 'var(--text)';
    sg.innerHTML = `
      <div class="stat-card" style="--accent:${netColor}"><div class="stat-title">Net Change</div><div class="stat-val" style="color:${netColor}">${s.net > 0 ? '+' : ''}${s.net}</div><div class="stat-sub">${s.old_count} → ${s.new_count} followers</div></div>
      <div class="stat-card" style="--accent:var(--green)"><div class="stat-title">Gained</div><div class="stat-val" style="color:var(--green)">${s.gained}</div><div class="stat-sub">${s.reactivations} reactivated</div></div>
      <div class="stat-card" style="--accent:var(--red)"><div class="stat-title">Unfollowed</div><div class="stat-val" style="color:var(--red)">${s.lost}</div><div class="stat-sub">${s.deactivated} probable deactivations</div></div>
      <div class="stat-card" style="--accent:var(--blue)"><div class="stat-title">Probable Renames</div><div class="stat-val" style="color:var(--blue)">${s.renames}</div><div class="stat-sub">Dual-list &amp; ±5s matching</div></div>
    `;
    const tabDefs = [
      { key: 'lost', label: 'Lost (Unfollows)', color: 'var(--red)' },
      { key: 'gained', label: 'Gained', color: 'var(--green)' },
      { key: 'deactivated', label: 'Probable Deactivated', color: 'var(--orange)' },
      { key: 'renames', label: 'Probable Renames', color: 'var(--blue)' },
      { key: 'reactivations', label: 'Reactivations', color: 'var(--teal)' },
    ];
    if (!tabDefs.some(t => t.key === state.activeTab)) state.activeTab = 'lost';
    renderTabs(tabDefs);
    document.getElementById('metaInfo').textContent = `${d.old_label.slice(0,10)} → ${d.new_label.slice(0,10)}`;
    renderChartsIfVisible();
  }
  renderTable();
}

function renderChartsIfVisible() {
  if (!state.data) return;
  if (!state.chartsVisible || document.hidden) {
    state.chartsDirty = true;
    return;
  }
  state.chartsDirty = false;
  if (state.data.mode === 'standard') renderChartsStandard(state.data);
  else renderChartsCompare();
}

function renderTimelineChart() {
  const snaps = [...state.snapshots].reverse().slice(-12);
  const tl = document.getElementById('timelineChart');
  document.getElementById('chartLeftTitle').textContent = 'Follower Growth (Saved Snapshots)';
  document.getElementById('chartLeftMeta').textContent = `${snaps.length} point${snaps.length!==1?'s':''}`;
  if (snaps.length < 2) {
    tl.innerHTML = `<div style="height:100%;display:grid;place-items:center;color:var(--dim);font-size:12px">Run analyses on different days to see your growth curve.</div>`;
  } else {
    const vals = snaps.map(s => s.followers_count);
    const min = Math.min(...vals), max = Math.max(...vals);
    const range = Math.max(1, max - min);
    const w = 420, h = 80, pad = 10;
    const pts = snaps.map((s, i) => {
      const x = pad + (i / (snaps.length - 1)) * (w - pad * 2);
      const y = h - pad - ((s.followers_count - min) / range) * (h - pad * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(' ');
    tl.innerHTML = `<svg viewBox="0 0 ${w} ${h}" style="width:100%;height:100%">
      <polyline fill="none" stroke="#38bdf8" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" points="${pts}"/>
      ${snaps.map((s, i) => {
        const x = pad + (i / (snaps.length - 1)) * (w - pad * 2);
        const y = h - pad - ((s.followers_count - min) / range) * (h - pad * 2);
        return `<circle cx="${x}" cy="${y}" r="3.5" fill="#818cf8"><title>${s.taken.slice(0,10)}: ${s.followers_count} followers</title></circle>`;
      }).join('')}
    </svg>`;
  }
}

function renderChartsStandard(d) {
  renderTimelineChart();

  const s = d.stats;
  const total = Math.max(1, s.mutuals + s.nfb + s.fans);
  const pMut = (s.mutuals / total * 100).toFixed(1);
  const pNfb = (s.nfb / total * 100).toFixed(1);
  const pFan = (s.fans / total * 100).toFixed(1);
  document.getElementById('chartRightTitle').textContent = 'Audience Breakdown';
  document.getElementById('chartRightMeta').textContent = `${s.follow_back_rate}% follow back`;
  document.getElementById('breakdownChart').innerHTML = `
    <div class="ratio-bar">
      <div style="width:${pMut}%;background:var(--green)" title="Mutuals: ${s.mutuals}"></div>
      <div style="width:${pNfb}%;background:var(--amber)" title="Not Following Back: ${s.nfb}"></div>
      <div style="width:${pFan}%;background:var(--blue)" title="Fans: ${s.fans}"></div>
    </div>
    <div class="ratio-legend">
      <span><i class="dot" style="background:var(--green)"></i>Mutuals (${s.mutuals})</span>
      <span><i class="dot" style="background:var(--amber)"></i>NFB (${s.nfb})</span>
      <span><i class="dot" style="background:var(--blue)"></i>Fans (${s.fans})</span>
    </div>
  `;
}

function renderChartsCompare() {
  renderTimelineChart();
  const s = state.data.stats;
  const tot = Math.max(1, s.gained + s.lost + s.deactivated + s.renames + s.reactivations);
  document.getElementById('chartRightTitle').textContent = 'Diff Event Breakdown';
  document.getElementById('chartRightMeta').textContent = `Net ${s.net >= 0 ? '+' : ''}${s.net}`;
  document.getElementById('breakdownChart').innerHTML = `
    <div class="ratio-bar">
      <div style="width:${(s.gained/tot*100).toFixed(1)}%;background:var(--green)"></div>
      <div style="width:${(s.lost/tot*100).toFixed(1)}%;background:var(--red)"></div>
      <div style="width:${(s.deactivated/tot*100).toFixed(1)}%;background:var(--orange)"></div>
      <div style="width:${(s.renames/tot*100).toFixed(1)}%;background:var(--blue)"></div>
      <div style="width:${(s.reactivations/tot*100).toFixed(1)}%;background:var(--teal)"></div>
    </div>
    <div class="ratio-legend">
      <span><i class="dot" style="background:var(--green)"></i>Gained (${s.gained})</span>
      <span><i class="dot" style="background:var(--red)"></i>Lost (${s.lost})</span>
      <span><i class="dot" style="background:var(--orange)"></i>Deact (${s.deactivated})</span>
      <span><i class="dot" style="background:var(--blue)"></i>Renames (${s.renames})</span>
      <span><i class="dot" style="background:var(--teal)"></i>React (${s.reactivations})</span>
    </div>
  `;
}

function renderTabs(tabDefs) {
  const c = document.getElementById('tabsContainer');
  const key = tabDefs.map(t => t.key).join('|');
  state.tabDefs = tabDefs;

  if (state.tabDefsKey === key && c.children.length === tabDefs.length) {
    tabDefs.forEach((t, i) => {
      const btn = c.children[i];
      btn.classList.toggle('active', t.key === state.activeTab);
      const badge = btn.querySelector('.badge');
      if (badge) badge.textContent = (state.data.tabs[t.key] || []).length;
    });
    return;
  }

  state.tabDefsKey = key;
  c.innerHTML = '';
  tabDefs.forEach(t => {
    const rows = (state.data.tabs[t.key] || []);
    const btn = document.createElement('button');
    btn.className = 'tab' + (t.key === state.activeTab ? ' active' : '');
    btn.style.setProperty('--tab-color', t.color);
    btn.innerHTML = `${t.label} <span class="badge" id="badge_${t.key}">${rows.length}</span>`;
    btn.onclick = () => {
      if (state.activeTab === t.key) return;
      state.activeTab = t.key;
      state.selected.clear();
      state.lastCheckedIdx = null;
      updateBulkBar();
      renderTabs(state.tabDefs);
      renderTable();
    };
    c.appendChild(btn);
  });
}

function getVisibleRows() {
  if (!state.data) return [];
  let rows = [...(state.data.tabs[state.activeTab] || [])];
  if (state.filter) {
    const q = state.filter.toLowerCase();
    rows = rows.filter(r => r.label.toLowerCase().includes(q) || (r.note && r.note.toLowerCase().includes(q)) || (r.group && r.group.toLowerCase().includes(q)));
  }
  const col = state.sortCol;
  const dir = state.sortAsc ? 1 : -1;
  rows.sort((a, b) => {
    if (col === 'ts') return (a.ts - b.ts) * dir || a.user.localeCompare(b.user);
    if (col === 'group') return (a.group || '').localeCompare(b.group || '') * dir || a.user.localeCompare(b.user);
    return a.user.localeCompare(b.user) * dir;
  });
  return rows;
}

function buildRowHtml(r, idx, isDeactTab, isIgnTab) {
  const ul = r.user.toLowerCase();
  const isVis = state.visited.has(ul);
  const isSel = state.selected.has(r.user);
  const escU = r.user.replace(/'/g, "\\'");

  let nameCell = `<a class="user-link" href="${r.url}" target="_blank" onclick="markVisited('${escU}')">${escapeHtml(r.label)}</a>`;
  let actionsHtml = `<button class="icon-btn" onclick="editNote('${escU}')" title="Add/edit note">Note</button>`;

  if (isDeactTab) {
    actionsHtml += `
      <a class="icon-btn" style="text-decoration:none" href="${r.url}" target="_blank" onclick="markVisited('${escU}')" title="Check profile on Instagram">Check</a>
      <button class="icon-btn react" onclick="singleListAction('${escU}','deactivated','remove')" title="Restore account to followers/following counts">Reactivated</button>
    `;
  } else if (isIgnTab) {
    actionsHtml += `
      <button class="icon-btn" onclick="singleListAction('${escU}','ignore','remove')">Un-ignore</button>
      <button class="icon-btn deact" onclick="singleListAction('${escU}','deactivated','add')" title="Flag as deactivated & exclude from totals">Deact</button>
    `;
  } else {
    actionsHtml += `
      <button class="icon-btn" onclick="singleListAction('${escU}','ignore','add')" title="Move to Personal Ignore">Ignore</button>
      <button class="icon-btn" onclick="singleListAction('${escU}','famous','add')" title="Hide forever as Famous">Famous</button>
      <button class="icon-btn deact" onclick="singleListAction('${escU}','deactivated','add')" title="Flag as deactivated & exclude from totals">Deact</button>
    `;
  }

  return `<tr class="${isVis ? 'visited' : ''}" data-user="${escapeHtml(r.user)}" data-user-lower="${escapeHtml(ul)}">
    <td><input type="checkbox" ${isSel ? 'checked' : ''} onclick="toggleRow(event, '${escU}', ${idx})"></td>
    <td class="name-cell">
      ${nameCell}
      ${r.note ? `<span class="note-pill">${escapeHtml(r.note)}</span>` : ''}
    </td>
    <td><span class="group-tag">${escapeHtml(r.group)}</span></td>
    <td style="color:var(--sub);font-variant-numeric:tabular-nums">${r.date}</td>
    <td><div class="row-actions">${actionsHtml}</div></td>
  </tr>`;
}

function appendMoreRows() {
  if (state.renderedCount >= state.visibleRows.length) return;
  const tbody = document.getElementById('tableBody');
  const isDeactTab = state.activeTab === 'deactivated_manual';
  const isIgnTab = state.activeTab === 'ignored';
  const start = state.renderedCount;
  const end = Math.min(start + ROW_CHUNK_SIZE, state.visibleRows.length);
  const parts = new Array(end - start);
  for (let i = start; i < end; i++) {
    parts[i - start] = buildRowHtml(state.visibleRows[i], i, isDeactTab, isIgnTab);
  }
  tbody.insertAdjacentHTML('beforeend', parts.join(''));
  state.renderedCount = end;
}

function renderTable() {
  const rows = getVisibleRows();
  state.visibleRows = rows;
  state.renderedCount = 0;

  const tbody = document.getElementById('tableBody');
  const badge = document.getElementById(`badge_${state.activeTab}`);
  if (badge) badge.textContent = rows.length;

  ['user', 'group', 'ts'].forEach(c => {
    const el = document.getElementById(`sort_${c}`);
    if (el) el.textContent = state.sortCol === c ? (state.sortAsc ? '▲' : '▼') : '';
  });

  const isDeactTab = state.activeTab === 'deactivated_manual';
  const isIgnTab = state.activeTab === 'ignored';
  document.getElementById('selectAllBox').checked = rows.length > 0 && rows.every(r => state.selected.has(r.user));
  document.getElementById('bulkUnignoreBtn').style.display = isIgnTab ? 'inline-flex' : 'none';
  document.getElementById('bulkReactBtn').style.display = isDeactTab ? 'inline-flex' : 'none';
  document.getElementById('bulkDeactBtn').style.display = isDeactTab ? 'none' : 'inline-flex';
  document.getElementById('bulkIgnoreBtn').style.display = (isIgnTab || isDeactTab) ? 'none' : 'inline-flex';
  document.getElementById('bulkFamousBtn').style.display = isDeactTab ? 'none' : 'inline-flex';

  const wrap = document.getElementById('tableWrap');
  if (wrap) wrap.scrollTop = 0;

  if (!rows.length) {
    const emptyMsg = isDeactTab
      ? 'No accounts flagged as deactivated. Click "Deact" on any account to exclude it from totals and track it here.'
      : 'No accounts to display in this view.';
    tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;padding:42px;color:var(--dim)">${emptyMsg}</td></tr>`;
    return;
  }

  tbody.innerHTML = '';
  appendMoreRows();
}

document.getElementById('tableWrap').addEventListener('scroll', function() {
  if (state.renderedCount < state.visibleRows.length && this.scrollTop + this.clientHeight >= this.scrollHeight - 300) {
    appendMoreRows();
  }
}, { passive: true });

function escapeHtml(s) {
  return String(s || '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
}

function sortBy(col) {
  if (state.sortCol === col) state.sortAsc = !state.sortAsc;
  else { state.sortCol = col; state.sortAsc = col !== 'ts'; }
  renderTable();
}

function onSearch() {
  const v = document.getElementById('searchInput').value;
  state.filter = v.trim();
  document.getElementById('searchClear').style.display = v ? 'block' : 'none';
  clearTimeout(state.searchTimer);
  state.searchTimer = setTimeout(renderTable, 90);
}

function clearSearch() {
  document.getElementById('searchInput').value = '';
  state.filter = '';
  document.getElementById('searchClear').style.display = 'none';
  clearTimeout(state.searchTimer);
  renderTable();
}

function syncRenderedCheckboxes() {
  const tbody = document.getElementById('tableBody');
  for (const tr of tbody.children) {
    const u = tr.dataset.user;
    if (!u) continue;
    const cb = tr.querySelector('input[type="checkbox"]');
    if (cb) cb.checked = state.selected.has(u);
  }
  const rows = state.visibleRows;
  document.getElementById('selectAllBox').checked = rows.length > 0 && rows.every(r => state.selected.has(r.user));
}

function markVisitedInDom(users) {
  const targets = new Set(users.map(u => u.toLowerCase()));
  const tbody = document.getElementById('tableBody');
  for (const tr of tbody.children) {
    if (targets.has(tr.dataset.userLower)) tr.classList.add('visited');
  }
}

function toggleRow(e, user, idx) {
  const rows = state.visibleRows;
  if (e.shiftKey && state.lastCheckedIdx !== null) {
    const [a, b] = [Math.min(state.lastCheckedIdx, idx), Math.max(state.lastCheckedIdx, idx)];
    for (let i = a; i <= b; i++) {
      if (rows[i]) state.selected.add(rows[i].user);
    }
  } else {
    if (state.selected.has(user)) state.selected.delete(user);
    else state.selected.add(user);
  }
  state.lastCheckedIdx = idx;
  updateBulkBar();
  syncRenderedCheckboxes();
}

function toggleSelectAll(checked) {
  const rows = state.visibleRows;
  if (checked) rows.forEach(r => state.selected.add(r.user));
  else rows.forEach(r => state.selected.delete(r.user));
  updateBulkBar();
  syncRenderedCheckboxes();
}

function clearSelection() {
  state.selected.clear();
  updateBulkBar();
  syncRenderedCheckboxes();
}

function updateBulkBar() {
  const bar = document.getElementById('bulkBar');
  const n = state.selected.size;
  bar.classList.toggle('show', n > 0);
  document.getElementById('bulkCount').textContent = `${n} selected`;
}

async function markVisited(user) {
  state.visited.add(user.toLowerCase());
  markVisitedInDom([user]);
  await api('/api/visited', { method: 'POST', body: JSON.stringify({ usernames: [user] }) });
}

async function editNote(user) {
  const ul = user.toLowerCase();
  const row = state.visibleRows.find(r => r.user === user);
  const current = row ? row.note : '';
  const next = prompt(`Note for @${user} (leave empty to clear):`, current);
  if (next === null) return;
  const trimmed = next.trim();
  await api('/api/note', { method: 'POST', body: JSON.stringify({ user, note: trimmed }) });
  toast(trimmed ? `Saved note for @${user}` : `Cleared note for @${user}`);
  if (state.data && state.data.tabs) {
    Object.values(state.data.tabs).forEach(list => {
      list.forEach(item => {
        if (item.user.toLowerCase() === ul) item.note = trimmed;
      });
    });
  }
  const tbody = document.getElementById('tableBody');
  for (const tr of tbody.children) {
    if (tr.dataset.userLower !== ul) continue;
    const cell = tr.querySelector('.name-cell');
    if (!cell) continue;
    let pill = cell.querySelector('.note-pill');
    if (trimmed) {
      if (!pill) {
        pill = document.createElement('span');
        pill.className = 'note-pill';
        cell.appendChild(pill);
      }
      pill.textContent = trimmed;
    } else if (pill) {
      pill.remove();
    }
  }
}

async function singleListAction(user, listType, action) {
  await api('/api/list_update', { method: 'POST', body: JSON.stringify({ list_type: listType, action, usernames: [user] }) });
  if (listType === 'deactivated') {
    toast(action === 'add' ? `Flagged @${user} as deactivated` : `Flagged @${user} as reactivated`);
  } else {
    toast(`${action === 'add' ? 'Added' : 'Removed'} @${user} (${listType})`);
  }
  runAnalysis();
}

async function bulkListAction(listType, action) {
  const users = [...state.selected];
  if (!users.length) return;
  await api('/api/list_update', { method: 'POST', body: JSON.stringify({ list_type: listType, action, usernames: users }) });
  if (listType === 'deactivated') {
    toast(action === 'add' ? `Flagged ${users.length} account(s) as deactivated` : `Flagged ${users.length} account(s) as reactivated`);
  } else {
    toast(`${action === 'add' ? 'Added' : 'Removed'} ${users.length} account(s)`);
  }
  state.selected.clear();
  updateBulkBar();
  runAnalysis();
}

function bulkOpen() {
  const users = [...state.selected];
  if (users.length > 5 && !confirm(`Open ${users.length} Instagram profiles in new tabs?`)) return;
  users.forEach(u => {
    window.open(`https://www.instagram.com/${u}/?hl=en`, '_blank');
    state.visited.add(u.toLowerCase());
  });
  markVisitedInDom(users);
  api('/api/visited', { method: 'POST', body: JSON.stringify({ usernames: users }) });
}

function bulkCopy(asLinks) {
  const users = [...state.selected];
  const txt = users.map(u => asLinks ? `https://www.instagram.com/${u}/?hl=en` : u).join('\n');
  navigator.clipboard.writeText(txt);
  toast(`Copied ${users.length} ${asLinks ? 'links' : 'usernames'}`);
}

function copyAllVisible() {
  const rows = getVisibleRows();
  if (!rows.length) return;
  navigator.clipboard.writeText(rows.map(r => r.user).join('\n'));
  toast(`Copied ${rows.length} visible usernames`);
}

async function exportTab(fmt) {
  const rows = getVisibleRows();
  if (!rows.length) { toast('Nothing to export'); return; }
  const res = await api('/api/export', {
    method: 'POST',
    body: JSON.stringify({ format: fmt, tab: state.activeTab, rows })
  });
  if (res.saved_path) {
    toast(`Saved ${res.filename}`);
    setStatus(`Exported ${rows.length} rows to ${res.filename}`);
  }
}

async function openListModal(type) {
  state.editingListType = type;
  const res = await api(`/api/list?type=${type}`);
  if (type === 'famous') {
    document.getElementById('modalTitle').textContent = 'Edit Famous Accounts (famous_accounts.txt)';
    document.getElementById('modalDesc').textContent = 'Celebrities, brands, and pages completely hidden from results. One username per line.';
  } else if (type === 'deactivated') {
    document.getElementById('modalTitle').textContent = 'Edit Deactivated Accounts (deactivated_accounts.txt)';
    document.getElementById('modalDesc').textContent = 'Accounts flagged as deactivated. Excluded from follower/following totals and shown in the Deactivated tab.';
  } else {
    document.getElementById('modalTitle').textContent = 'Edit Personal Ignore List (ignore_list.txt)';
    document.getElementById('modalDesc').textContent = 'Personal exceptions moved to the Personal Ignored tab. One username per line.';
  }
  document.getElementById('modalTextarea').value = (res.names || []).join('\n');
  document.getElementById('listModal').classList.add('open');
}

function closeModal() {
  document.getElementById('listModal').classList.remove('open');
}

async function saveListModal() {
  const lines = document.getElementById('modalTextarea').value.split('\n');
  await api('/api/list', { method: 'POST', body: JSON.stringify({ type: state.editingListType, names: lines }) });
  closeModal();
  toast('List saved');
  if (state.data) runAnalysis();
}

function setStatus(msg) {
  document.getElementById('statusText').textContent = msg;
}

async function shutdownServer() {
  if (!confirm('Shut down the local Follower Analyzer server?')) return;
  try { await api('/api/shutdown', { method: 'POST' }); } catch (e) {}
  document.body.innerHTML = '<div style="height:100vh;display:grid;place-items:center;color:#94a3b8;font-family:system-ui"><h2>Server stopped. You can close this tab.</h2></div>';
}

document.addEventListener('keydown', e => {
  if (e.key === '/' && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') {
    e.preventDefault();
    document.getElementById('searchInput').focus();
  } else if (e.key === 'Escape') {
    closeModal();
    clearSelection();
  }
});

init();
</script>
</body>
</html>
"""


# --- HTTP SERVER ---

class AnalyzerHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == "/api/init":
            self._send_json({
                "config": STATE.config,
                "snapshots": STATE.list_snapshots(),
                "has_current": bool(STATE.following_ts or STATE.followers_ts),
                "source_label": STATE.source_label
            })
        elif parsed.path == "/api/list":
            qs = urllib.parse.parse_qs(parsed.query)
            ltype = qs.get("type", ["ignore"])[0]
            path = list_path_for(ltype)
            self._send_json({"names": sorted(read_names(path, lower=True))})
        else:
            self.send_error(404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        try:
            data = self._read_json()
        except Exception as e:
            self._send_json({"error": f"Invalid JSON: {e}"}, 400)
            return

        if parsed.path == "/api/upload":
            files = data.get("files") or []
            following_ts = {}
            followers_ts = {}
            labels = []
            try:
                for f in files:
                    fname = f.get("name", "")
                    raw_bytes = base64.b64decode(f.get("data_b64", ""))
                    lower_name = fname.lower()
                    if lower_name.endswith(".zip"):
                        labels.append(fname)
                        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                            for member in zf.namelist():
                                base = os.path.basename(member).lower()
                                if not base.endswith(".json"):
                                    continue
                                if base == "following.json":
                                    following_ts.update(parse_instagram_json(json.loads(zf.read(member).decode("utf-8"))))
                                elif base.startswith("followers"):
                                    followers_ts.update(parse_instagram_json(json.loads(zf.read(member).decode("utf-8"))))
                    elif lower_name.endswith(".json"):
                        labels.append(fname)
                        parsed_obj = json.loads(raw_bytes.decode("utf-8"))
                        if "following" in lower_name:
                            following_ts.update(parse_instagram_json(parsed_obj))
                        elif "followers" in lower_name:
                            followers_ts.update(parse_instagram_json(parsed_obj))
            except Exception as e:
                self._send_json({"error": f"Failed to parse files: {e}"})
                return

            if not following_ts and not followers_ts:
                self._send_json({"error": "No valid following.json or followers_*.json data found."})
                return

            with STATE.lock:
                if following_ts:
                    STATE.following_ts = following_ts
                if followers_ts:
                    STATE.followers_ts = followers_ts
                STATE.source_label = ", ".join(labels[:2]) + (f" (+{len(labels)-2})" if len(labels) > 2 else "")
                if STATE.following_ts and STATE.followers_ts:
                    STATE.save_snapshot(STATE.following_ts, STATE.followers_ts)

            self._send_json({
                "ok": True,
                "source_label": STATE.source_label,
                "following_count": len(STATE.following_ts),
                "followers_count": len(STATE.followers_ts),
                "snapshots": STATE.list_snapshots()
            })

        elif parsed.path == "/api/config":
            with STATE.lock:
                for k in ("hide_famous", "use_ignore", "show_fans", "auto_track_unfollowers"):
                    if k in data:
                        STATE.config[k] = bool(data[k])
                STATE.save_config()
            self._send_json({"ok": True})

        elif parsed.path == "/api/analyze":
            mode = data.get("mode", "standard")
            with STATE.lock:
                if mode == "compare":
                    res = build_compare_analysis(data.get("old_snap", ""), data.get("new_snap", "__current__"))
                else:
                    snaps = STATE.list_snapshots()
                    if not STATE.following_ts or not STATE.followers_ts:
                        if snaps:
                            d = STATE.load_snapshot_data(snaps[0]["filename"])
                            STATE.following_ts = d.get("following") or {}
                            STATE.followers_ts = d.get("followers") or {}
                            STATE.source_label = f"Snapshot: {snaps[0]['filename']}"
                        else:
                            self._send_json({"error": "Upload following.json + followers_1.json (or a .zip export) first."})
                            return
                    latest_snap = snaps[0]["filename"] if snaps else None
                    res = build_standard_analysis(STATE.following_ts, STATE.followers_ts, STATE.config, latest_snap_name=latest_snap)
            self._send_json(res)

        elif parsed.path == "/api/list_update":
            ltype = data.get("list_type", "ignore")
            action = data.get("action", "add")
            usernames = data.get("usernames") or []
            path = list_path_for(ltype)
            with STATE.lock:
                count = append_names(path, usernames) if action == "add" else remove_names(path, usernames)
            self._send_json({"ok": True, "count": count})

        elif parsed.path == "/api/list":
            ltype = data.get("type", "ignore")
            names = data.get("names") or []
            path = list_path_for(ltype)
            with STATE.lock:
                cleaned = write_names(path, names)
            self._send_json({"ok": True, "count": len(cleaned)})

        elif parsed.path == "/api/visited":
            users = data.get("usernames") or []
            with STATE.lock:
                vis = set(STATE.config.get("visited") or [])
                for u in users:
                    vis.add(u.lower())
                STATE.config["visited"] = sorted(vis)
                STATE.save_config()
            self._send_json({"ok": True})

        elif parsed.path == "/api/note":
            user = (data.get("user") or "").strip().lower()
            note = (data.get("note") or "").strip()
            with STATE.lock:
                if note:
                    STATE.notes[user] = note
                else:
                    STATE.notes.pop(user, None)
                STATE.save_notes()
            self._send_json({"ok": True})

        elif parsed.path == "/api/export":
            fmt = data.get("format", "txt")
            tab = data.get("tab", "export")
            rows = data.get("rows") or []
            ts_str = datetime.now().strftime("%Y%m%d_%H%M")
            filename = f"{tab}_{ts_str}.{fmt}"
            full = os.path.join(SCRIPT_DIR, filename)
            try:
                if fmt == "html":
                    write_html_export(filename, f"Follower Analyzer — {tab.upper()}", rows)
                elif fmt == "csv":
                    with open(full, "w", encoding="utf-8") as f:
                        f.write("username,category,date,url,note\n")
                        for r in rows:
                            line = [
                                r.get("user", ""),
                                r.get("group", ""),
                                r.get("date", ""),
                                r.get("url", ""),
                                (r.get("note", "") or "").replace('"', '""')
                            ]
                            f.write(",".join(f'"{c}"' for c in line) + "\n")
                else:
                    with open(full, "w", encoding="utf-8") as f:
                        for r in rows:
                            f.write(f"{r.get('user','')} | {r.get('date','unknown')} | {r.get('url','')}\n")
                self._send_json({"ok": True, "filename": filename, "saved_path": full})
            except Exception as e:
                self._send_json({"error": str(e)}, 500)

        elif parsed.path == "/api/shutdown":
            self._send_json({"ok": True})
            threading.Thread(target=lambda: SERVER_REF.shutdown(), daemon=True).start()
        else:
            self.send_error(404)


def pick_port(preferred=8765):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_chromium_browser():
    candidates = []
    if sys.platform == "win32":
        prog_files = [
            os.environ.get("PROGRAMFILES(X86)", ""),
            os.environ.get("PROGRAMFILES", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        rel_paths = [
            os.path.join("Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join("Google", "Chrome", "Application", "chrome.exe"),
        ]
        for base in prog_files:
            if not base:
                continue
            for rel in rel_paths:
                full = os.path.join(base, rel)
                if os.path.isfile(full):
                    candidates.append(full)
    for exe in ("msedge", "chrome", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(exe)
        if found:
            candidates.append(found)
    return candidates[0] if candidates else None


def launch_app_window(url):
    browser = find_chromium_browser()
    if browser:
        profile_dir = os.path.join(tempfile.gettempdir(), "follower_analyzer_app_profile")
        os.makedirs(profile_dir, exist_ok=True)
        cmd = [
            browser,
            f"--app={url}",
            f"--user-data-dir={profile_dir}",
            "--window-size=1280,840",
            "--disable-extensions",
            "--disable-sync",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-features=Translate",
        ]
        try:
            creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            return
        except Exception:
            pass
    webbrowser.open(url)


def main():
    global SERVER_REF
    port = pick_port(8765)
    url = f"http://127.0.0.1:{port}"
    SERVER_REF = ThreadingHTTPServer(("127.0.0.1", port), AnalyzerHandler)
    print(f"Follower Analyzer 4.2 running at {url} (Press Ctrl+C to stop)")
    threading.Timer(0.35, lambda: launch_app_window(url)).start()
    try:
        SERVER_REF.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        SERVER_REF.server_close()


if __name__ == "__main__":
    main()
