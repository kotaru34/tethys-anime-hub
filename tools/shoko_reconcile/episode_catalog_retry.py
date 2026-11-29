#!/usr/bin/env python3
"""Replay safe episodes that appeared in the local AniDB episode catalogue.

All checks target the Shoko 5.3.3 API. No torrent/media changes and no
repeated anime-title discovery when a previously absent E09 becomes available.
The original safe work/episode evidence is cached before it is demoted from
the ordinary auto-link plan. Unknown/stale links always fail closed.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path, PurePosixPath
import re
import time
from urllib.parse import quote

from shoko_reconcile import _write_private_json, apply
from targeted_metadata_bootstrap import atomic_json, exclusive_state_lock

MAX_TARGETS = 128
MAX_WORKS = 32


def candidates_path(plan_path):
    return Path(plan_path).with_suffix(".missing-episodes.json")


def attempts_path(plan_path):
    return Path(plan_path).with_suffix(".missing-episodes-attempts.json")


def identity(row):
    fid, aid, ep = (row.get(k) for k in
                    ("file_id", "target_anidb_id", "episode"))
    kind, path = row.get("episode_type"), row.get("path")
    if (any(type(n) is not int or n < 1 for n in (fid, aid, ep))
        or kind not in ("Episode", "Movie", "Special", "Credits", "Other")
        or not isinstance(path, str) or not path
        or PurePosixPath(path).is_absolute()
        or ".." in PurePosixPath(path).parts):
        raise ValueError("Invalid deferred episode identity or relative path")
    return fid, aid, ep, kind, path


def build_candidates(prior_plan, missing):
    """Retain the original group/row and candidate ranking before demotion."""
    from auto_fallback import is_safe_automatic_link
    if prior_plan.get("version") != 2:
        raise ValueError("Expected version-2 source plan")
    keys = {(m["file_id"], m["anidb_id"], m["episode"], m["type"])
            for m in missing}
    if len(keys) > MAX_TARGETS or len({key[1] for key in keys}) > MAX_WORKS:
        raise ValueError("Too many missing-episode watch targets")
    groups, seen = [], set()
    for group in prior_plan.get("groups", []):
        rows = []
        for row in group.get("files", []):
            key = (row.get("file_id"), row.get("target_anidb_id"),
                   row.get("episode"), row.get("episode_type"))
            if key not in keys:
                continue
            fid, aid, ep, kind, _ = identity(row)
            if fid in seen:
                raise ValueError("Duplicate deferred File ID")
            seen.add(fid)
            if is_safe_automatic_link(group, row):
                rows.append(copy.deepcopy(row))
        if rows:
            groups.append({**copy.deepcopy(group), "files": rows,
                           "count": len(rows)})
    return {"version": 2, "groups": groups}


def save_candidates(plan_path, prior_plan, missing):
    plan = build_candidates(prior_plan, missing)
    _write_private_json(candidates_path(plan_path),
                        {"schema": 1, "plan": plan})
    return sum(len(group["files"]) for group in plan["groups"])


def load_candidates(plan_path):
    path = candidates_path(plan_path)
    if not path.is_file():
        return {"version": 2, "groups": []}
    document = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(document, dict) or document.get("schema") != 1
        or not isinstance(document.get("plan"), dict)
        or document["plan"].get("version") != 2
        or not isinstance(document["plan"].get("groups"), list)):
        raise ValueError("Unrecognized missing-episode snapshot")
    plan = document["plan"]
    rows = [r for g in plan["groups"] for r in g.get("files", [])]
    if (len(rows) > MAX_TARGETS or
            len({r.get("target_anidb_id") for r in rows}) > MAX_WORKS):
        raise ValueError("Missing-episode watch bound exceeded")
    fids = set()
    for g in plan["groups"]:
        if not isinstance(g, dict) or not isinstance(g.get("files"), list):
            raise ValueError("Invalid stored group")
        for r in g["files"]:
            fid, _, _, _, _ = identity(r)
            if fid in fids:
                raise ValueError("Duplicate stored deferred File ID")
            fids.add(fid)
    return plan


def probe(api, plan_path):
    """Only AniDB work + episode metadata; never title-search or media scan."""
    from auto_fallback import is_safe_automatic_link
    plan = load_candidates(plan_path)
    episodes = {}
    ready_groups = []
    watched = absent = 0
    for group in plan["groups"]:
        ready = []
        for row in group["files"]:
            if not is_safe_automatic_link(group, row):
                continue
            _, aid, n, kind, _ = identity(row)
            watched += 1
            if aid not in episodes:
                work = api.local_series(aid)
                ids = (work or {}).get("IDs") or {}
                sid = ids.get("ID")
                if (ids.get("AniDB") != aid or
                    type(sid) is not int or sid < 1):
                    episodes[aid] = set()
                else:
                    episodes[aid] = api.available_episodes(sid)
            actual_kind = "Episode" if kind == "Movie" else kind
            available = episodes[aid]
            present = (actual_kind, n) in available
            if present:
                ready.append(copy.deepcopy(row))
            else:
                absent += 1
        if ready:
            ready_groups.append({**copy.deepcopy(group), "files": ready,
                                 "count": len(ready)})
    return ({"version": 2, "groups": ready_groups},
            {"watched": watched, "still_absent": absent,
             "ready": sum(len(g["files"]) for g in ready_groups),
             "probed_anidb_ids": sorted(episodes)})


def read_attempts(path):
    if not path.exists():
        return {"schema": 1, "attempts": {}}
    state = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(state, dict) or state.get("schema") != 1
        or not isinstance(state.get("attempts"), dict)):
        raise ValueError("Unexpected persistent missing-episode journal")
    return state


class GuardedAPI:
    """Persist an attempt before each Shoko POST, never duplicate uncertain work."""
    def __init__(self, base, allowed, state, state_file):
        self.base = base
        self.allowed = allowed
        self.state = state
        self.state_file = state_file

    def __getattr__(self, name):
        return getattr(self.base, name)

    def link(self, file_id, series_id, episode, kind):
        target = self.allowed.get(file_id)
        if (target is None or target["episode"] != episode
            or target["kind"] != kind
            or str(file_id) in self.state["attempts"]):
            raise ValueError("Deferred XRef is not an allowed unique target")
        key = str(file_id)
        self.state["attempts"][key] = {
            **target, "at": int(time.time()), "status": "dispatch_uncertain"}
        atomic_json(self.state_file, self.state)
        response = self.base.link(file_id, series_id, episode, kind)
        self.state["attempts"][key]["status"] = "submitted"
        atomic_json(self.state_file, self.state)
        return response


def scoped_sibling_reference(api, plan):
    """Use a Shoko 5.3.3 exact-directory PathRegex, not all-file enumeration.

    The API returns all file XRefs in the one parent folder, allowing the
    existing sibling_work_evidence test to detect competing AniDB works and
    validate two *different* linked episode numbers at the write boundary.
    """
    from local_siblings import sibling_index
    parents = set()
    for g in plan["groups"]:
        for r in g["files"]:
            if r.get("mode") in ("sibling_consensus", "verified_second_season",
                                 "verified_tv_batch"):
                parent = PurePosixPath(identity(r)[4]).parent.as_posix()
                if not parent or parent == ".":
                    raise ValueError("Missing exact parent directory")
                parents.add(parent)
    if len(parents) > MAX_WORKS:
        raise ValueError("Too many scoped sibling directories")
    records = {}
    for parent in sorted(parents):
        # Match the exact suffix of the absolute server path.
        pattern = r"[/\\]" + re.escape(parent).replace("/", r"[/\\]") + r"[/\\][^/\\]+$"
        response = api.request(
            "GET", "/File/PathRegex/" + quote(pattern, safe=""))
        if not isinstance(response, list) or len(response) > 160:
            raise ValueError("Unbounded/unexpected scoped PathRegex response")
        for item in response:
            if not isinstance(item, dict) or type(item.get("ID")) is not int:
                raise ValueError("Malformed scoped Shoko file response")
            records[item["ID"]] = item
    return sibling_index(api, records=records.values())


def suppress_attempted_links(plan_path, safe_plan):
    """Stop a later FileDetected/discovery pass from repeating a targeted POST.

    Shoko can keep a successfully queued manual XRef in Unrecognized while
    the database job runs. The durable per-file attempt record always wins
    over a fresh planner proposal until an operator resolves an uncertainty.
    """
    attempts=read_attempts(attempts_path(plan_path))["attempts"]
    if not attempts:
        return safe_plan, 0
    suppressed=0
    groups=[]
    for group in safe_plan.get("groups",[]):
        remaining=[]
        for row in group.get("files",[]):
            if str(row.get("file_id")) in attempts:
                suppressed+=1
                continue
            remaining.append(row)
        if remaining:
            groups.append({**group,"files":remaining,"count":len(remaining)})
    return {**safe_plan,"groups":groups}, suppressed


def retry_ready(api, plan_path, *, do_apply, delay=0):
    """Replay only the newly available, previously safe file-to-episode rows."""
    ready, count = probe(api, plan_path)
    count.update(submitted=0, errors=0, prior_attempts=0,
                 blocked=0, deferred=0)
    if not do_apply or count["ready"] == 0:
        return count
    from auto_fallback import is_safe_automatic_link
    path = attempts_path(plan_path)
    with exclusive_state_lock(path):
        state = read_attempts(path)
        # A current Shoko Unknown API list is read only after E09 appears.
        unknown = {f["ID"]: f for f in api.unrecognized()}
        groups, allowed = [], {}
        for group in ready["groups"]:
            safe_rows = []
            for row in group["files"]:
                fid, aid, number, kind, relative = identity(row)
                target = {"aid": aid, "episode": number,
                          "kind": kind, "path": relative}
                previous = state["attempts"].get(str(fid))
                if previous is not None:
                    count["prior_attempts"] += 1
                    if any(previous.get(k) != v for k, v in target.items()):
                        count["blocked"] += 1
                    continue
                source = unknown.get(fid)
                if (not source or not is_safe_automatic_link(group, row)
                    or relative not in {
                        loc.get("RelativePath")
                        for loc in source.get("Locations") or []}):
                    count["blocked"] += 1
                    continue
                file = api.request("GET", f"/File/{fid}", {"include": "XRefs"})
                if (not isinstance(file, dict) or file.get("ID") != fid
                    or not isinstance(file.get("SeriesIDs"), list)
                    or file["SeriesIDs"]
                    or relative not in {
                        loc.get("RelativePath")
                        for loc in file.get("Locations") or []}):
                    count["blocked"] += 1
                    continue
                safe_rows.append(row)
                allowed[fid] = target
            if safe_rows:
                groups.append({**group, "files": safe_rows,
                               "count": len(safe_rows)})
        if groups:
            selection = {"version": 2, "groups": groups}
            reference = scoped_sibling_reference(api, selection)
            proxy = GuardedAPI(api, allowed, state, path)
            result = apply(proxy, selection, delay=delay,
                           sibling_reference=reference,
                           journal=str(path.with_suffix(".apply-results.json")))
            count.update(submitted=result["submitted"],
                         errors=result["errors"], deferred=result["deferred"],
                         deferred_by_reason=result["deferred_by_reason"])
    return count
