"""AniDB 19142 E09 appears after an 8/8 local Shoko catalogue."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.parse import unquote
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from auto_fallback import demote_missing_anidb_episodes
from episode_catalog_retry import (
    attempts_path, build_candidates, candidates_path, probe, retry_ready,
    save_candidates, scoped_sibling_reference, suppress_attempted_links,
)
from local_siblings import demote_nonexistent_sibling_episodes


AID=19142
FID=9009
PATH="Space Mercenary/Space Mercenary - 09.mkv"


def plan(mode="sibling_consensus"):
    return {"version":2,"groups":[{
        "folder":"Space Mercenary",
        "candidates":[{"anidb_id":AID,"score":1.0,"title":"Space Mercenary"}],
        "files":[{
            "file_id":FID,"path":PATH,"episode":9,"source_episode":9,
            "episode_type":"Episode","target_anidb_id":AID,
            "sibling_evidence_count":2,"mode":mode,
        }]
    }]}


def sibling(fid,n,aid=AID):
    return {"ID":fid,
            "Locations":[{"RelativePath":f"Space Mercenary/Space Mercenary - {n:02d}.mkv"}],
            "SeriesIDs":[{"SeriesID":{"AniDB":aid},
                          "EpisodeIDs":[{"AniDB":fid+1000}]}]}


class API:
    def __init__(self):
        self.episodes={("Episode",n) for n in range(1,9)}
        self.linked=False
        self.unknown_present=True
        self.others=[sibling(8001,1),sibling(8002,2)]
        self.calls=[]
        self.posts=[]
        self.nonmatching=False

    def local_series(self,aid):
        self.calls.append(("local_series",aid))
        if aid!=AID:raise AssertionError("Wrong AniDB work queried")
        return {"IDs":{"ID":77,"AniDB":AID}}

    def available_episodes(self,sid):
        self.calls.append(("available_episodes",sid))
        if sid!=77:raise AssertionError("Wrong Shoko series queried")
        return self.episodes

    def unrecognized(self):
        self.calls.append(("unrecognized",))
        if not self.unknown_present:return []
        return [{"ID":FID,"Locations":[{"RelativePath":PATH}]}]

    def request(self,method,path,params=None):
        self.calls.append((method,path,params))
        if path.startswith("/File/PathRegex/"):
            assert method=="GET"
            # Must be a single exact-directory request, not the global
            # GET /File?include=XRefs used during normal discovery.
            pattern=unquote(path.split("/File/PathRegex/",1)[1])
            self.calls.append(("directory_regex",pattern))
            return self.others + [{
                "ID":FID,"Locations":[{"RelativePath":PATH}],
                "SeriesIDs":[],
            }]
        if path==f"/File/{FID}":
            assert method=="GET" and params=={"include":"XRefs"}
            return {"ID":FID,"Locations":[{"RelativePath":PATH}],
                    "SeriesIDs":([{
                        "SeriesID":{"AniDB":AID},
                        "EpisodeIDs":[{"AniDB":199999}]
                    }] if self.nonmatching else [])}
        raise AssertionError(f"Forbidden untargeted API request {method} {path}")

    def pages(self,*args,**kwargs):
        raise AssertionError("No entire-library file pages or AniDB title search")

    def anime_search(self,*args,**kwargs):
        raise AssertionError("No fresh AniDB title discovery")

    def refresh_series(self,aid):
        raise AssertionError("No remote AniDB refresh")

    def link(self,fid,sid,episode,kind):
        self.calls.append(("POST",fid,sid,episode,kind))
        self.posts.append((fid,sid,episode,kind))
        assert (fid,sid,episode,kind)==(FID,77,9,"Episode")
        self.unknown_present=False


class EpisodeRetryTests(unittest.TestCase):
    def save(self,root,p=None,missing=None):
        destination=root/"realtime-plan.json"
        save_candidates(destination,p if p is not None else plan(),
                        missing if missing is not None else [{
                            "file_id":FID,"anidb_id":AID,
                            "episode":9,"type":"Episode"}])
        return destination

    def test_sibling_missing_e09_is_demoted_but_proof_kept(self):
        api=API()
        original=plan()
        p=copy.deepcopy(original)
        pending=[]
        count=demote_nonexistent_sibling_episodes(
            api,p,reference={},missing_candidates=pending)
        self.assertEqual(count,1)
        self.assertEqual(p["groups"][0]["files"][0]["mode"],"episode_review")
        self.assertIsNone(p["groups"][0]["files"][0]["target_anidb_id"])
        self.assertEqual(pending,[{
            "file_id":FID,"anidb_id":AID,
            "episode":9,"type":"Episode"}])
        with tempfile.TemporaryDirectory() as tmp:
            out=self.save(Path(tmp),original,pending)
            self.assertEqual(probe(api,out)[1]["still_absent"],1)

    def test_standard_missing_episode_is_demoted_and_watchable(self):
        api=API()
        original=plan(mode="auto_evidence")
        before=copy.deepcopy(original)
        missing=demote_missing_anidb_episodes(api,before,{FID})
        self.assertEqual(missing,[{
            "file_id":FID,"anidb_id":AID,
            "episode":9,"type":"Episode"}])
        self.assertIsNone(before["groups"][0]["files"][0]["target_anidb_id"])
        self.assertEqual(len(build_candidates(original,missing)["groups"]),1)

    def test_catalogue_eight_of_eight_only_local_target_probe_no_link(self):
        api=API()
        with tempfile.TemporaryDirectory() as tmp:
            base=self.save(Path(tmp))
            ready,result=probe(api,base)
            self.assertEqual(result["watched"],1)
            self.assertEqual(result["ready"],0)
            self.assertEqual(result["still_absent"],1)
            self.assertEqual(ready["groups"],[])
            result=retry_ready(api,base,do_apply=True)
            self.assertEqual(result["submitted"],0)
            self.assertEqual(api.posts,[])
            self.assertFalse(any(c[0]=="unrecognized" for c in api.calls))
            self.assertFalse(any(c[0]=="GET" for c in api.calls))

    def test_after_force_refresh_e09_exactly_one_targeted_link(self):
        api=API()
        with tempfile.TemporaryDirectory() as tmp:
            base=self.save(Path(tmp))
            self.assertEqual(retry_ready(api,base,do_apply=True)["submitted"],0)
            # Shoko now learned the *exact* missing E09, no file import event.
            api.episodes={("Episode",n) for n in range(1,13)}
            result=retry_ready(api,base,do_apply=True)
            self.assertEqual(result["ready"],1)
            self.assertEqual(result["still_absent"],0)
            self.assertEqual(result["submitted"],1)
            self.assertEqual(result["errors"],0)
            self.assertEqual(api.posts,[(FID,77,9,"Episode")])
            self.assertEqual(len([c for c in api.calls
                                  if c[0]=="directory_regex"]),1)
            attempts=json.loads(attempts_path(base).read_text())
            self.assertEqual(attempts["attempts"][str(FID)]["status"],"submitted")
            self.assertEqual(attempts["attempts"][str(FID)]["aid"],AID)
            api.unknown_present=True  # Simulate asynchronous Shoko POST.
            result=retry_ready(api,base,do_apply=True)
            self.assertEqual(result["submitted"],0)
            self.assertEqual(result["prior_attempts"],1)
            self.assertEqual(len(api.posts),1)
            narrowed,suppressed=suppress_attempted_links(base,plan())
            self.assertEqual(suppressed,1)
            self.assertEqual(narrowed["groups"],[])

    def test_episode_kind_mismatch_never_replays_even_after_refresh(self):
        api=API()
        api.episodes |= {("Special",9)}
        with tempfile.TemporaryDirectory() as tmp:
            base=self.save(Path(tmp))
            self.assertEqual(retry_ready(api,base,do_apply=True)["submitted"],0)
            self.assertEqual(api.posts,[])

    def test_changed_directory_work_identity_blocks_link(self):
        api=API()
        api.episodes.add(("Episode",9))
        api.others.append(sibling(8003,3,aid=654321))
        with tempfile.TemporaryDirectory() as tmp:
            base=self.save(Path(tmp))
            result=retry_ready(api,base,do_apply=True)
            self.assertEqual(result["submitted"],0)
            self.assertEqual(result["deferred_by_reason"],
                             {"sibling_consensus_changed_since_plan":1})
            self.assertEqual(api.posts,[])

    def test_unexpected_existing_xref_refuses_targeted_link(self):
        api=API()
        api.episodes.add(("Episode",9))
        api.nonmatching=True
        with tempfile.TemporaryDirectory() as tmp:
            base=self.save(Path(tmp))
            result=retry_ready(api,base,do_apply=True)
            self.assertEqual(result["blocked"],1)
            self.assertEqual(api.posts,[])

    def test_no_operator_optin_no_write(self):
        api=API()
        api.episodes.add(("Episode",9))
        with tempfile.TemporaryDirectory() as tmp:
            base=self.save(Path(tmp))
            result=retry_ready(api,base,do_apply=False)
            self.assertEqual(result["ready"],1)
            self.assertEqual(api.posts,[])
            self.assertFalse(any(c[0]=="unrecognized" for c in api.calls))

    def test_missing_episode_candidates_only_are_cached(self):
        unsafe=plan()
        unsafe["groups"][0]["files"][0]["mode"]="episode_review"
        with tempfile.TemporaryDirectory() as tmp:
            base=self.save(Path(tmp),unsafe)
            data=json.loads(candidates_path(base).read_text())
            self.assertEqual(data["plan"]["groups"],[])

    def test_snapshot_scope_and_corruption_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=self.save(Path(tmp))
            candidates_path(base).write_text('{"schema":999}')
            with self.assertRaises(ValueError):
                probe(API(),base)

    def test_bridge_schedules_delayed_local_poll_not_new_scan(self):
        from event_bridge import Coordinator,retry_delay_for
        self.assertEqual(retry_delay_for({
            "pending_anidb_episode_targets":1}),300)
        api=API()
        with tempfile.TemporaryDirectory() as tmp:
            base=self.save(Path(tmp))
            c=object.__new__(Coordinator)
            c.api=api
            c.plan_path=base
            c.do_apply=True
            a=c.retry_deferred_episode_catalog()
            self.assertEqual(a["still_absent"],1)
            api.episodes.add(("Episode",9))
            b=c.retry_deferred_episode_catalog()
            self.assertEqual(b["submitted"],1)


if __name__=="__main__":
    unittest.main()
