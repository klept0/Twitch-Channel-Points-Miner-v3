"""Write the dashboard's analytics files and keep the session's drop report (#280).

DropAnalytics holds the persistence that used to live in Twitch: the
now-watching list (now_watching.json), drop progress and claims
(drops_by_category.json) and the in-memory drop report used by the
daily report. Twitch keeps the state (the lock and the dictionaries) and
hands it to a DropAnalytics for each call, so code that still reads that
state from Twitch sees every change.
"""

import functools
import json
import os
import time
from threading import Lock, RLock

from TwitchChannelPointsMiner.classes.entities.Drop import Drop, utc_now
from TwitchChannelPointsMiner.classes.Settings import (
    DROPS_FILE_MUTEX,
    Settings,
    StreamerSource,
)
from TwitchChannelPointsMiner.data_migration import ANALYTICS_DATA_VERSION

# Held across a read-modify-write of a report file when the caller passes no
# lock of its own, so two writers of the same file never lose each other's
# row. Only ever around the file: the in-memory report is under `mutex`,
# which is never held across disk I/O, so a stalled write keeps no reader of
# that report waiting (#392).
_DROPS_REPORT_FILE_FALLBACK_LOCK = RLock()
_NOW_WATCHING_FILE_FALLBACK_LOCK = Lock()


class DropAnalytics(object):
    __slots__ = [
        "mutex",
        "report_state",
        "progress_last_saved",
        "status_last_saved",
        "track_item_art",
        "is_watch_reward_drop",
        "save_snapshot_if_new",
        "report_file_lock",
        "now_watching_lock",
        "captured_keys",
    ]

    def __init__(
        self,
        mutex,
        report_state,
        progress_last_saved,
        status_last_saved,
        track_item_art=False,
        is_watch_reward_drop=None,
        save_snapshot_if_new=None,
        report_file_lock=None,
        now_watching_lock=None,
        captured_keys=None,
    ):
        # Guards report_state (and captured_keys) only; never held across
        # disk I/O, since the main loop reads the report every pass.
        self.mutex = mutex
        # The latest payload per drop, keyed by report_identity_key().
        self.report_state = report_state
        # Minutes and status last written per snapshot key, so an unchanged
        # drop isn't written again.
        self.progress_last_saved = progress_last_saved
        self.status_last_saved = status_last_saved
        self.track_item_art = track_item_art
        # is_watch_reward_drop(drop_id): whether the drop is a group of a
        # stored reward campaign (quest), reported as one row.
        self.is_watch_reward_drop = is_watch_reward_drop or (lambda drop_id: False)
        # save_snapshot_if_new(key, minutes, status, save) calls save() when
        # the snapshot is to be written and records it as saved; Twitch
        # passes one that also holds back stale copies of quest records.
        self.save_snapshot_if_new = save_snapshot_if_new or self._save_snapshot_if_new
        # Held across each read-modify-write of drops_by_category.json, and
        # of now_watching.json: taken before `mutex`, never while holding it.
        self.report_file_lock = report_file_lock or _DROPS_REPORT_FILE_FALLBACK_LOCK
        self.now_watching_lock = now_watching_lock or _NOW_WATCHING_FILE_FALLBACK_LOCK
        # The report_state keys whose captured row this session stored (see
        # save_drop). Under `mutex`.
        self.captured_keys = captured_keys if captured_keys is not None else set()

    def save_now_watching(
        self,
        streamers_snapshot,
        streamers_watching,
        streamer_source,
        streak_selected_indexes=None,
        watch_reason=None,
    ):
        """watch_reason(streamer, index, streamer_source,
        streak_selected_indexes) says why a streamer is watched (see
        Twitch._watch_reason); without it, by its source alone."""
        if getattr(Settings, "enable_analytics", False) is not True:
            return

        entries = []
        for index in streamers_watching:
            streamer = streamers_snapshot[index]
            if watch_reason is not None:
                reason = watch_reason(
                    streamer, index, streamer_source, streak_selected_indexes
                )
            else:
                source = streamer_source(index)
                if source == StreamerSource.BADGES:
                    reason = "badge"
                elif source in (
                    StreamerSource.CATEGORIES,
                    StreamerSource.WILDCARD_CATEGORIES,
                ):
                    reason = "drops"
                else:
                    reason = "points"

            game = streamer.stream.game or {}
            game_name = (game.get("displayName") or game.get("name")) if game else None

            entries.append(
                {
                    "username": streamer.username,
                    "reason": reason,
                    "game": game_name,
                    "channel_points": streamer.channel_points,
                }
            )

        analytics_file = os.path.join(Settings.analytics_path, "now_watching.json")
        temp_file = analytics_file + ".temp"

        with self.now_watching_lock:
            with open(temp_file, "w", encoding="utf-8") as temp_handle:
                json.dump(entries, temp_handle, indent=4)
            os.replace(temp_file, analytics_file)

    def save_drop(
        self,
        drop,
        campaign=None,
        streamer_username=None,
        status="captured",
        campaign_name_override=None,
        category_name_override=None,
        status_override=None,
        item_name_override=None,
        benefit_override=None,
        item_art_url_override=None,
    ):
        category_name, campaign_name = self.report_category(
            campaign, campaign_name_override, category_name_override
        )

        # Ignore uncategorized drop entries to keep category views clean.
        if category_name == "Unknown":
            return

        payload = {
            "x": round(time.time() * 1000),
            "datetime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "category": category_name,
            "campaign": campaign_name,
            "item_name": item_name_override or drop.name,
            "benefit": benefit_override or drop.benefit,
            "streamer": streamer_username,
            "drop_id": drop.id,
            "status": status_override or status,
            "current_minutes_watched": min(
                drop.current_minutes_watched, drop.minutes_required
            ),
            "minutes_required": drop.minutes_required,
            "percentage_progress": min(100, drop.percentage_progress),
            "drop_end_at": (
                drop.end_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                if getattr(drop, "end_at", None) is not None
                else None
            ),
            "failed_to_achieve": (
                # Reported failed with its minutes in: the subscription it
                # also needed was not made by its deadline.
                status_override == "failed"
                or (
                    status != "captured"
                    and getattr(drop, "end_at", None) is not None
                    and utc_now() > drop.end_at
                    and drop.current_minutes_watched < drop.minutes_required
                )
            ),
            "item_art_url": (
                item_art_url_override
                if item_art_url_override is not None and self.track_item_art is True
                else (drop.item_art_url if self.track_item_art is True else None)
            ),
        }

        report_key = self.report_identity_key(payload)
        with self.mutex:
            stored = self.report_state.get(report_key)
            # A row confirmed captured in this session is never put back to
            # in progress or failed. It is confirmed once Twitch accepted the
            # claim (the claim path, the one caller whose own status is
            # captured) or a record showed the reward earned, and a write of
            # the drop as anything else after that is from an older copy: a
            # game drop is not a quest, so Twitch's stale-quest-record check
            # lets the minute watcher's copy of it through after its claim.
            # The file write below takes the row from here, so the file keeps
            # captured too. A progress snapshot reads as captured once its
            # minutes are in (status_override), before any claim: that row is
            # not confirmed, and a claim that never goes through leaves the
            # drop to be reported failed.
            # Within a session no new instance of the drop comes under the
            # same key: a claimed drop is done for the session
            # (accepted_drop_ids only grows), a repeat earned is followed by
            # one with a higher number, and a quest window that starts over
            # was never earned. A captured row restored from an earlier
            # session (restore_report_state) is not kept: repeat numbers
            # start over after a restart, so a new repeat can come under the
            # key of one captured before it.
            if payload["status"] == "captured":
                self.report_state[report_key] = payload.copy()
                if status == "captured" and status_override is None:
                    self.captured_keys.add(report_key)
            elif not (
                isinstance(stored, dict)
                and stored.get("status") == "captured"
                and report_key in self.captured_keys
            ):
                self.report_state[report_key] = payload.copy()

        if getattr(Settings, "enable_analytics", False) is not True:
            return

        analytics_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
        temp_file = analytics_file + ".temp"

        # Not under `mutex`: that would keep the in-memory report's readers
        # waiting on the disk.
        with self.report_file_lock:
            # The drop's row as the in-memory report holds it now, not this
            # call's: another write of the drop can be stored after this one
            # and reach the file first, and a quest's earned row can have
            # been finished in memory meanwhile. Either way the file keeps
            # what the report holds.
            with self.mutex:
                stored = self.report_state.get(report_key)
                row = stored.copy() if isinstance(stored, dict) else payload
            with open(temp_file, "w", encoding="utf-8") as temp_handle:
                data = {}
                if os.path.isfile(analytics_file):
                    with open(analytics_file, "r", encoding="utf-8") as current:
                        try:
                            data = json.load(current)
                        except json.JSONDecodeError:
                            data = {}

                if "drops" not in data:
                    data["drops"] = []
                data["version"] = ANALYTICS_DATA_VERSION

                compacted: dict[str, dict] = {}
                for item in data["drops"]:
                    identity_key = self.report_identity_key(item)
                    previous = compacted.get(identity_key)
                    if previous is None or (item.get("x") or 0) >= (
                        previous.get("x") or 0
                    ):
                        compacted[identity_key] = item

                data["drops"] = list(compacted.values())

                identity_index = next(
                    (
                        i
                        for i, item in enumerate(data["drops"])
                        if self.report_identity_key(item) == report_key
                    ),
                    None,
                )

                if identity_index is None:
                    data["drops"].append(row)
                else:
                    data["drops"][identity_index] = row

                json.dump(data, temp_handle, indent=4)

            with DROPS_FILE_MUTEX:
                os.replace(temp_file, analytics_file)

    @staticmethod
    def report_category(
        campaign, campaign_name_override=None, category_name_override=None
    ):
        """``(category, campaign name)`` a drop is reported under: the
        dashboard's Drops data and History's drops use the same category, so
        History can tell which of its claims the Drops data already holds."""
        category_name = category_name_override or "Unknown"
        campaign_name = campaign_name_override
        if campaign is not None:
            campaign_name = campaign_name or campaign.name
            game = campaign.game or {}
            category_name = (
                category_name_override
                or game.get("displayName")
                or game.get("name")
                or "Unknown"
            )
        return category_name, campaign_name

    def save_drop_progress(
        self,
        drop,
        campaign=None,
        streamer_username=None,
        campaign_name_override=None,
        category_name_override=None,
        status_override=None,
        item_name_override=None,
        benefit_override=None,
        item_art_url_override=None,
    ):
        self.save_drop(
            drop,
            campaign=campaign,
            streamer_username=streamer_username,
            status="in_progress",
            campaign_name_override=campaign_name_override,
            category_name_override=category_name_override,
            status_override=status_override,
            item_name_override=item_name_override,
            benefit_override=benefit_override,
            item_art_url_override=item_art_url_override,
        )

    @staticmethod
    def report_identity_key(entry):
        # Mirrors the dedup key in assets/script.js (dashboard rendering): the
        # same drop_id can be recorded under different item_name values across
        # its lifecycle (a friendly display name while actively watched vs. a
        # shorter internal name from the periodic full-inventory sync), so a
        # composite key including item_name let a completed drop's "captured"
        # snapshot land under a different key than its earlier "in_progress"
        # snapshot - leaving a stale ghost row that never collapsed. Key on
        # drop_id alone when available; fall back to the old composite key
        # only when drop_id itself is missing.
        drop_id = str(entry.get("drop_id") or "")
        category = str(entry.get("category") or "") or "unknown"
        if drop_id:
            return "|".join(["id", drop_id, category])
        return "|".join(
            [
                "",
                str(entry.get("item_art_url") or ""),
                str(entry.get("item_name") or "") or "unknown",
                str(entry.get("campaign") or "") or "unknown",
                category,
            ]
        )

    def report_snapshot(self):
        """Return the latest structured drop state tracked by this session."""
        with self.mutex:
            return {
                tracking_key: payload.copy()
                for tracking_key, payload in self.report_state.items()
            }

    def restore_report_state(self, snapshot, restore_finished=None):
        """Seed the drop state from a previous session without overriding
        newer entries. restore_finished(drop_ids), when given, is called
        under `mutex` with the IDs of the drops the snapshot shows captured,
        when it shows any."""
        if not isinstance(snapshot, dict):
            return
        # A captured row means the drop needed no more watch time when the
        # previous session saved it. Its ID is handed back so a campaign
        # Twitch has since dropped from the inventory still counts as
        # finished.
        finished_drop_ids = {
            str(payload["drop_id"])
            for payload in snapshot.values()
            if isinstance(payload, dict)
            and payload.get("status") == "captured"
            and payload.get("drop_id") not in [None, ""]
        }
        with self.mutex:
            for tracking_key, payload in snapshot.items():
                if isinstance(payload, dict):
                    self.report_state.setdefault(tracking_key, payload.copy())
            if finished_drop_ids and restore_finished is not None:
                restore_finished(finished_drop_ids)

    @staticmethod
    def captured_history():
        if getattr(Settings, "enable_analytics", False) is not True:
            return []

        analytics_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
        if os.path.isfile(analytics_file) is False:
            return []

        try:
            with DROPS_FILE_MUTEX:
                with open(analytics_file, "rb") as current:
                    raw = current.read()
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return []

        drops = data.get("drops") if isinstance(data, dict) else None
        if not isinstance(drops, list):
            return []
        return [
            item
            for item in drops
            if isinstance(item, dict) and item.get("status") == "captured"
        ]

    def reconcile_awarded_game_event_drops(self, inventory):
        if getattr(Settings, "enable_analytics", False) is not True:
            return 0

        if not isinstance(inventory, dict):
            return 0

        rewards = inventory.get("gameEventDrops") or []
        if not isinstance(rewards, list) or rewards == []:
            return 0

        awarded_by_name: dict[str, set] = {}
        for reward in rewards:
            if not isinstance(reward, dict):
                continue
            if reward.get("lastAwardedAt") in [None, ""]:
                continue

            reward_name = reward.get("name")
            if reward_name in [None, ""]:
                continue

            reward_image = reward.get("imageURL")
            if reward_name not in awarded_by_name:
                awarded_by_name[reward_name] = set()
            if reward_image not in [None, ""]:
                awarded_by_name[reward_name].add(reward_image)

        if awarded_by_name == {}:
            return 0

        analytics_file = os.path.join(Settings.analytics_path, "drops_by_category.json")
        if os.path.isfile(analytics_file) is False:
            return 0

        temp_file = analytics_file + ".temp"
        now_ms = round(time.time() * 1000)
        now_dt = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        updated = 0

        # Only the file is changed, as before #392, so `mutex` isn't needed.
        # The in-memory row is left as it was: the reward is matched by its
        # name, and an award of it for another drop or an earlier window
        # would show in the session and daily reports, which read memory, as
        # minutes the drop was never watched. So this is the one writer whose
        # row the file can hold and memory not, until the drop's next write
        # puts memory's row back in the file, and the next inventory scrape
        # reconciles it again.
        with self.report_file_lock:
            with open(analytics_file, "r", encoding="utf-8") as current:
                try:
                    data = json.load(current)
                except json.JSONDecodeError:
                    data = {}

            drops = data.get("drops")
            if not isinstance(drops, list):
                drops = []

            for item in drops:
                if not isinstance(item, dict):
                    continue
                if item.get("status") == "captured":
                    continue

                item_name = item.get("item_name")
                if item_name not in awarded_by_name:
                    continue

                known_images = awarded_by_name.get(item_name, set())
                item_art_url = item.get("item_art_url")
                if (
                    known_images
                    and item_art_url not in [None, ""]
                    and item_art_url not in known_images
                ):
                    continue

                item["status"] = "captured"
                item["failed_to_achieve"] = False
                item["x"] = now_ms
                item["datetime"] = now_dt

                minutes_required = item.get("minutes_required") or 0
                current_minutes = item.get("current_minutes_watched") or 0
                item["current_minutes_watched"] = max(current_minutes, minutes_required)

                percentage_progress = item.get("percentage_progress") or 0
                item["percentage_progress"] = max(percentage_progress, 100)
                updated += 1

            data["drops"] = drops
            data["version"] = ANALYTICS_DATA_VERSION

            with open(temp_file, "w", encoding="utf-8") as temp_handle:
                json.dump(data, temp_handle, indent=4)

            with DROPS_FILE_MUTEX:
                os.replace(temp_file, analytics_file)

        return updated

    def tracking_key(self, drop, campaign_name=None, category_name=None):
        return "|".join(
            [
                str(drop.id or ""),
                str(drop.item_art_url or ""),
                str(drop.name or ""),
                str(campaign_name or ""),
                str(category_name or ""),
            ]
        )

    def should_save_snapshot(self, tracking_key, minutes_watched, status):
        last_saved_minutes = self.progress_last_saved.get(tracking_key, -1)
        last_saved_status = self.status_last_saved.get(tracking_key)
        if minutes_watched > last_saved_minutes:
            return True

        # Terminal state updates can happen without minute changes.
        if status in ["captured", "failed"] and status != last_saved_status:
            return True

        return False

    def mark_snapshot_saved(self, tracking_key, minutes_watched, status):
        self.progress_last_saved[tracking_key] = minutes_watched
        self.status_last_saved[tracking_key] = status

    def _save_snapshot_if_new(self, tracking_key, minutes_watched, status, save):
        if self.should_save_snapshot(tracking_key, minutes_watched, status) is False:
            return False
        self.mark_snapshot_saved(tracking_key, minutes_watched, status)
        save()
        return True

    def save_snapshot_from_dict(
        self,
        drop_dict,
        campaign=None,
        streamer_username=None,
        campaign_name_override=None,
        category_name_override=None,
        status_override=None,
    ):
        drop_self = drop_dict.get("self")
        if not isinstance(drop_self, dict):
            return

        try:
            drop = Drop(drop_dict)
            drop.update(drop_self)
        except (KeyError, TypeError, ValueError):
            return

        if drop.has_preconditions_met is False:
            return

        # A drop is reported by its minutes, so one waiting to be claimed
        # reads as captured before its claim is accepted. That goes for a
        # reward group too: the record cannot tell a reward claimed outside
        # the miner from one lost unclaimed (the next repeat follows either
        # with the same count), and a row that waited for the miner's own
        # claim would stay in progress for good after the former.
        is_done = drop.is_claimed is True or (
            drop.current_minutes_watched >= drop.minutes_required
            # Its minutes alone do not earn a drop that also needs a
            # subscription the account has not made.
            and drop.needs_subscription() is False
        )
        is_expired = (
            getattr(drop, "end_at", None) is not None and utc_now() > drop.end_at
        )
        if (
            isinstance(drop_dict.get("_reward_group"), dict)
            and is_done is not True
            and drop.start_at > utc_now()
        ):
            # A reward group's next repeat, before its window opens: nothing
            # can be earned on it yet, and a row at 0 minutes would read as
            # a reward the miner is failing to earn.
            return

        progress_key = self.tracking_key(
            drop,
            campaign_name=campaign_name_override,
            category_name=category_name_override,
        )
        # Not done by its deadline, whether the minutes or a subscription
        # were short.
        status = (
            "captured"
            if is_done is True
            else ("failed" if is_expired else "in_progress")
        )

        effective_status = status_override or status

        for variant in self.variant_entries(drop):
            variant_key = "|".join(
                [
                    progress_key,
                    str(variant.get("name") or ""),
                    str(variant.get("item_art_url") or ""),
                ]
            )
            self.save_snapshot_if_new(
                variant_key,
                drop.current_minutes_watched,
                effective_status,
                functools.partial(
                    self.save_drop_progress,
                    drop,
                    campaign=campaign,
                    streamer_username=streamer_username,
                    campaign_name_override=campaign_name_override,
                    category_name_override=category_name_override,
                    status_override=effective_status,
                    item_name_override=variant.get("name"),
                    benefit_override=variant.get("benefit"),
                    item_art_url_override=variant.get("item_art_url"),
                ),
            )

    def variant_entries(self, drop):
        variants = []
        benefit_edges = getattr(drop, "benefit_edges", []) or []

        if self.is_watch_reward_drop(drop.id):
            # One row, named for the group and its repeat as the minute
            # watcher names it: the reward's own name is the same for every
            # repeat, and the sync and the watcher write the same row.
            edge = benefit_edges[0] if benefit_edges else None
            benefit = edge.get("benefit", {}) if isinstance(edge, dict) else {}
            return [
                {
                    "name": drop.name,
                    "benefit": benefit.get("name") or drop.benefit,
                    "item_art_url": self.edge_art_url(benefit) or drop.item_art_url,
                }
            ]

        if benefit_edges == []:
            variants.append(
                {
                    "name": drop.name,
                    "benefit": drop.benefit,
                    "item_art_url": drop.item_art_url,
                }
            )
            return variants

        for edge in benefit_edges:
            benefit = edge.get("benefit", {}) if isinstance(edge, dict) else {}
            variants.append(
                {
                    "name": benefit.get("name") or drop.name,
                    "benefit": benefit.get("name") or drop.benefit,
                    "item_art_url": self.edge_art_url(benefit) or drop.item_art_url,
                }
            )

        return variants

    def edge_art_url(self, benefit):
        if not isinstance(benefit, dict):
            return None

        for key in [
            "imageAssetURL",
            "imageAssetUrl",
            "imageURL",
            "imageUrl",
            "thumbnailURL",
            "thumbnailUrl",
        ]:
            if benefit.get(key):
                return benefit.get(key)
        return None
