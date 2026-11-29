# Targeted episode-appearance retry (Shoko 5.3.3)

## Incident

An ongoing TV work, AniDB **19142**, initially showed only 8 known episodes in Shoko. Episode 9 MKV was already imported but remained Unrecognized because E09 was absent from Shoko's cached AniDB episode inventory. The user manually forced an AniDB update, after which Shoko showed 12 announced episodes and E09 as missing from the library. Shoko does not emit a new file import event merely because episode metadata changed; a count-only Unrecognized watchdog also does not retrigger on unchanged counts.

Previously two safety paths discarded that missing E09 candidate: `auto_fallback.demote_missing_anidb_episodes()` and `local_siblings.demote_nonexistent_sibling_episodes()`. Demoting the unsafe-for-now candidate was correct, but losing its independently established work/episode identity prevented a targeted retry.

## Behavior

- An ordinary initial import/reconciliation run still applies all season, work-title, file-number and sibling evidence checks. A file with no verified identity remains manual review and is **never** enrolled in the episode watch.
- When the file is independently safe **except for the absent actual AniDB episode**, the worker saves its complete original evidence, episode number, file ID, exact RelativePath and AniDB work ID in a private `realtime-plan.missing-episodes.json`. The normal review plan remains demoted and unchanged in safety.
- Every **five minutes** while targets remain absent, the event service probes only `GET /Series/AniDB/{id}/Series` and `GET /Series/{sid}/Episode` via existing Shoko client calls (one each per distinct work). **No AniDB force-refresh, all-anime title search, scan, rehash, torrent access, or media read** is triggered. A presence check is exact `(Type='Episode', EpisodeNumber=9)`, not merely a larger series episode count.
- On E09 appearing, it recovers the saved candidate, rechecks the existing auto-link evidence gates and current Shoko Unrecognized membership and exact File ID/path/empty XRefs. For sibling consensus or season continuation, it uses **only the target's parent-directory** Shoko 5.3.3 `File/PathRegex` API to recompute recognized sibling identity instead of enumerating all indexed files. The existing Shoko `apply()` then repeats its own work ID, episode type/number and sibling proof checks.
- Before each XRef POST it persists a private `realtime-plan.missing-episodes-attempts.json` journal. An uncertain request is **never automatically resent**, even if Shoko temporarily still displays the video as unrecognized and a normal FileDetected event triggers a fresh plan. If an earlier candidate has drifted or another AniDB XRef is present, it refuses the write.
- The watcher is capped at **128 candidate files and 32 AniDB works**; it does not mark files Ignored, auto-rename anything, or create fabricated AniDB episodes.

## Deployment

After PR merge, on **CT2601**, update the repository and restart **only** the existing reconciler service:

```bash
cd /opt/tethys-anime-hub
git pull --ff-only
sudo systemctl restart shoko-reconcile-events.service
sudo journalctl -u shoko-reconcile-events.service -n 80 --no-pager -l
```

Confirm `Shoko reconciler mode: AUTO-LINK` is already set from your existing opt-in. The patch deliberately does not enable writes if the service was configured for DRY-RUN. Look for `pending_anidb_episode_targets`, then `episode_catalog_retry` entries indicating `still_absent`, `ready`, and `submitted`.

**No need to reimport or rescan Episode 9.** If the forced AniDB update has already occurred, the initial startup pass can now link it normally. If it has not, the targeted watcher will link it as soon as the exact E09 metadata appears, provided existing safety evidence continues to pass.

## Tests

`tests/test_episode_catalog_retry.py` covers the exact case of AniDB 19142 E09 missing from an 8/8 local inventory and appearing later, the sibling-consensus demotion path, standard missing-episode demotion, wrong episode type, changed sibling work, unexpected XRefs, dry-run, no global Shoko file-list/metadata search, no duplicate POST and private snapshot failures.

