"""Derived operator actions for the Today workspace.

This module deliberately contains no task model or completion state.  The
projection is rebuilt from the canonical schedule, preparation, and upload
records each time it is requested.
"""

from collections import OrderedDict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.urls import reverse
from django.utils import timezone

from .automation import schedule_ready_binding
from .media_queue import effective_preparation_status
from .models import (
    Episode,
    Occurrence,
    PreparationBatchItem,
    RecurrenceSlot,
    UploadedOccurrenceCoverage,
    WeeklyEpisodeAssignment,
)
from .publication_workspace import pending_reviews
from .services import calendar_capacity, schedule_alerts

WAITING_STATES = {"queued", "encoding", "validating", "transferring", "verifying"}
ACTIONABLE_STATES = {"failed", "blocked"}


def _zone(station):
    try:
        return ZoneInfo(station.timezone)
    except (AttributeError, ZoneInfoNotFoundError):
        return ZoneInfo("America/Detroit")


def _url(name, *args, **kwargs):
    """Reverse a known local action, retaining a useful fallback in tests."""
    try:
        return reverse(name, args=args, kwargs=kwargs)
    except Exception:  # pragma: no cover - only reached by stripped test URLConfs
        return "/"


def _context_url(name, selected_date, *args, **kwargs):
    path = _url(name, *args, **kwargs)
    query = urlencode({"date": selected_date.isoformat(), "return": "today"})
    return f"{path}?{query}"


def _when(value, station):
    if value is None:
        return None
    if timezone.is_aware(value):
        value = timezone.localtime(value, _zone(station))
    return value.strftime("%Y-%m-%d %-I:%M %p")


def _item(key, title, reason, url, *, needed_at=None, destination=None):
    result = {"key": key, "title": title, "reason": reason, "url": url}
    if needed_at:
        result["needed_at"] = needed_at
    if destination:
        result["destination"] = destination
    return result


def _add(items, key, title, reason, url, *, needed_at=None, destination=None, group="upcoming", sort_at=None):
    current = items.get((group, key))
    if current is None:
        current = _item(key, title, reason, url, needed_at=needed_at, destination=destination)
        if sort_at is not None:
            current["sort_at"] = sort_at
        if sort_at is None and needed_at:
            try:
                sort_at = datetime.combine(date.fromisoformat(needed_at[:10]), time.min, ZoneInfo("America/Detroit"))
            except ValueError:
                pass
        current["_sort"] = (0, sort_at, key) if sort_at is not None else (1, "", key)
        current["_uses"] = []
        items[(group, key)] = current
    return current


def _finish(items):
    output = []
    for item in items.values():
        uses = item.pop("_uses", [])
        if uses:
            item["reason"] += " Affected uses: " + ", ".join(dict.fromkeys(uses)) + "."
        item.pop("_sort", None)
        output.append(item)
    return output


def _active_coverage(occurrence):
    return UploadedOccurrenceCoverage.objects.filter(
        occurrence=occurrence,
        occurrence_revision=occurrence.revision,
        upload__state="active",
    )


def _week_end(selected_date):
    monday = selected_date - timedelta(days=selected_date.weekday())
    return monday + timedelta(days=13)


def build_daily_work(station, selected_date):
    """Return the current derived work projection for ``station`` and date.

    The horizon starts at ``selected_date`` and ends on the Sunday of the
    following Monday-based week.  Items before that horizon are reported only
    when they are past premiere exceptions.
    """
    empty = {"action_groups": [], "waiting_items": [], "action_count": 0}
    if station is None:
        return empty
    if not isinstance(selected_date, date):
        selected_date = date.fromisoformat(str(selected_date))

    # Work must keep unfinished items visible beyond the short near-term
    # horizon.  Capacity and calendar warnings below remain bounded, while
    # schedule, preparation, and coverage records are projected until done.
    horizon_end = _week_end(selected_date)
    tz = _zone(station)
    start = timezone.make_aware(datetime.combine(selected_date, time.min), tz)
    occurrences = list(
        Occurrence.objects.filter(station=station, episode__archived_at__isnull=True,
                                  show__archived_at__isnull=True)
        .select_related("show", "episode", "asset", "weekly_assignment", "recurrence_slot")
        .prefetch_related("programming")
        .order_by("starts_at", "pk")
    )
    horizon_occurrences = [o for o in occurrences if o.ends_at > start]
    by_asset = {}
    for occurrence in horizon_occurrences:
        if occurrence.asset_id:
            by_asset.setdefault(occurrence.asset_id, []).append(occurrence)

    devices = list(station.devices.all().order_by("name", "pk"))
    configured_ids = set(station.devices.filter(ultranexus_settings__is_current=True).values_list("pk", flat=True))
    actions = OrderedDict()
    waiting = []
    reviews = pending_reviews(station, horizon_occurrences)
    review_items = {}
    preparation_cards = {}

    # Failed, blocked, and stale preparations are the canonical recovery state.
    batch_items = PreparationBatchItem.objects.filter(
        batch__target__station=station,
        batch__removed_from_list=False,
    ).exclude(batch__status__in=("draft", "cancelled")).select_related("asset", "batch__target", "asset__episode")
    for batch_item in batch_items:
        state, blocker = effective_preparation_status(batch_item)
        target = batch_item.batch.target
        destination = target.destination_label
        asset = batch_item.asset
        if getattr(getattr(asset, "episode", None), "archived_at", None) is not None or getattr(getattr(getattr(asset, "episode", None), "show", None), "archived_at", None) is not None:
            continue
        uses = [o.display_label for o in by_asset.get(asset.pk, [])]
        asset_label = asset.file_name or asset.legacy_label or str(asset)
        if state in WAITING_STATES:
            uses_in_order = by_asset.get(asset.pk, [])
            card = _item(
                f"preparation:{asset.pk}:{target.pk}",
                f"Preparing {asset_label}",
                f"{state.capitalize()} for {target.name}.",
                _url("media-queue") + f"?batch={batch_item.batch_id}#item-{batch_item.pk}", destination=destination,
                needed_at=_when(uses_in_order[0].starts_at, station) if uses_in_order else None,
            )
            waiting.append(card)
            preparation_cards[asset.pk, target.pk] = card
        elif state in ACTIONABLE_STATES or batch_item.approval_1_status == "stale":
            reason = blocker or "Preparation needs review before this destination can use the media."
            item = _add(actions, f"preparation:{asset.pk}:{target.pk}",
                        f"Review preparation for {asset_label}", reason,
                        _url("media-queue") + f"?batch={batch_item.batch_id}#item-{batch_item.pk}",
                        destination=destination, group="attention",
                        needed_at=_when(by_asset[asset.pk][0].starts_at, station) if uses else None,
                        sort_at=by_asset[asset.pk][0].starts_at if uses else None)
            item["action_label"] = "Check preparation"
            preparation_cards[asset.pk, target.pk] = item
            item["_uses"].extend(uses)

    # Planned media and exact-revision upload coverage.
    for occurrence in horizon_occurrences:
        if occurrence.status != "planned":
            continue
        asset = occurrence.asset
        label = occurrence.display_label
        when = _when(occurrence.starts_at, station)
        if occurrence.item_type in {"episode", "media"} and asset is None:
            identity = f"episode:{occurrence.episode_id}" if occurrence.episode_id else f"occurrence:{occurrence.pk}"
            url = _context_url("occurrence-workbench", selected_date, occurrence.pk)
            action = "Add media"
            if occurrence.episode_id:
                if not occurrence.episode.assets.exists():
                    url = _url("connected-intake") + f"?episode={occurrence.episode_id}"
                elif (occurrence.weekly_assignment_id and not occurrence.is_exception and devices
                      and occurrence.starts_at > timezone.now()):
                    identity = f"assignment:{occurrence.weekly_assignment_id}"
                    url = _url("schedule-prepare") + f"?date={when[:10]}&assignment={occurrence.weekly_assignment_id}"
                    action = "Choose video"
                else:
                    url = _url("occurrence-edit", occurrence.pk) + "#id_asset"
                    action = "Choose video"
            item = _add(actions, f"asset:{identity}", f"{action} for {label}",
                        "Choose the video for this planned showing.", url,
                        needed_at=when, group="attention", sort_at=occurrence.starts_at)
            item["action_label"] = action
            item["_uses"].append(f"{label} at {when}")
        if asset is None:
            # Missing media is the next meaningful action. Delivery cannot be
            # reviewed yet, and a replay must not create a second card.
            continue
        asset_prep = getattr(asset, "preparation_record", None)
        relevant_items = list(PreparationBatchItem.objects.filter(
            asset=asset, batch__target__station=station, batch__removed_from_list=False,
        ).exclude(batch__status__in=("draft", "cancelled")).select_related("batch__target"))
        relevant_device_ids = set(occurrence.programming.values_list("device_id", flat=True))
        relevant_device_ids.update(item.batch.target_id for item in relevant_items)
        play_reviews = reviews.get(occurrence.pk, {})
        relevant_device_ids.update(play_reviews)
        relevant_devices = [device for device in devices if device.pk in relevant_device_ids]
        target_ready = {device.pk: bool(schedule_ready_binding(asset, device)) for device in relevant_devices}
        source_missing = not asset.local_path or not Path(asset.local_path).is_file() or (asset_prep and asset_prep.source_available == "no")
        unfinished_relevant_prep = bool(relevant_devices) and any(not ready for ready in target_ready.values())
        if source_missing and (not relevant_devices or unfinished_relevant_prep):
            item = _add(actions, f"source:{asset.pk}", f"Locate source for {asset.file_name or asset.legacy_label or label}",
                         "A local source is required for unfinished preparation.",
                         _context_url("asset-edit", selected_date, asset.pk),
                         needed_at=when, group="attention", sort_at=occurrence.starts_at)
            item["_uses"].append(f"{label} at {when}")

        # A known local source still needs a destination-specific preparation
        # action before delivery coverage can be meaningful. Existing queue
        # states already produce their own waiting or recovery item above.
        if not source_missing:
            for device in relevant_devices:
                if target_ready.get(device.pk):
                    continue
                target_items = [item for item in relevant_items if item.batch.target_id == device.pk]
                states = {effective_preparation_status(item)[0] for item in target_items}
                if states & (WAITING_STATES | ACTIONABLE_STATES) or any(item.approval_1_status == "stale" for item in target_items):
                    continue
                configured = device.pk in configured_ids
                url = (_url("connected-intake") + f"?asset={asset.pk}&target={device.pk}" if configured
                       else _url("device-settings", device.pk))
                card = _add(actions, f"preparation:{asset.pk}:{device.pk}", f"Prepare media for {label}",
                            f"Prepare this video for {device.name}." if configured else f"Set up {device.name} to prepare this video.",
                            url, needed_at=when, destination=device.destination_label, group="attention",
                            sort_at=occurrence.starts_at)
                card["action_label"] = "Prepare media" if configured else "Set up device"
                preparation_cards[asset.pk, device.pk] = card

        covered = _active_coverage(occurrence)
        covered_devices = set(covered.values_list("upload__device_id", flat=True))
        relevant_devices = relevant_devices or [None]
        for device in relevant_devices:
            if device and device.pk in covered_devices:
                continue
            batch = play_reviews.get(device.pk) if device else None
            if batch:
                review_items.setdefault(batch.pk, (batch, occurrence))
                continue
            if device is None:
                if covered_devices:
                    continue
                if asset.local_path and not source_missing:
                    if not configured_ids:
                        item = _add(actions, "setup:device", "Set up a playback device",
                                    "A destination is needed to prepare scheduled videos.", _url("device-list"),
                                    needed_at=when, group="attention", sort_at=occurrence.starts_at)
                        item["action_label"] = "Set up device"
                        continue
                    item = _add(actions, f"destination:{asset.pk}", f"Prepare media for {label}",
                                "Choose where to prepare this scheduled video.",
                                _url("connected-intake") + f"?asset={asset.pk}",
                                needed_at=when, group="attention", sort_at=occurrence.starts_at)
                    item["action_label"] = "Prepare media"
                    continue
                destination = None
                destination_text = "No active upload coverage exists for this exact schedule revision."
                identity = f"episode:{occurrence.episode_id}" if occurrence.episode_id else f"asset:{asset.pk}"
                action_key = f"coverage:{identity}:unscoped"
            else:
                if (asset.pk, device.pk) in preparation_cards and not source_missing and not target_ready[device.pk]:
                    continue
                destination = device.destination_label
                destination_text = f"No active upload coverage exists for this exact schedule revision on {device.name}."
                identity = f"episode:{occurrence.episode_id}" if occurrence.episode_id else f"asset:{asset.pk}"
                action_key = f"coverage:{identity}:{device.pk}"
            url = _context_url("occurrence-workbench", selected_date, occurrence.pk)
            if device and target_ready[device.pk]:
                if occurrence.weekly_assignment_id and not occurrence.is_exception:
                    assignment = occurrence.weekly_assignment_id
                    action_key = f"coverage:assignment:{assignment}:{device.pk}"
                    url = (_url("schedule-prepare") + f"?date={when[:10]}&target={device.pk}"
                           f"&assignment={assignment}&asset_{assignment}={asset.pk}")
                else:
                    url = _url("schedule-publish") + f"?date={when[:10]}&play={occurrence.pk}&target={device.pk}"
            item = _add(actions, action_key,
                     f"Review delivery for {label}",
                     destination_text,
                     url,
                     needed_at=when, destination=destination, group="upcoming", sort_at=occurrence.starts_at)
            item["_uses"].append(f"{label} at {when}")

    # A separate showing without a destination may need the same file sooner.
    # Fold that deadline into a single known destination, never guess between two.
    by_destination = {}
    for (asset_id, _target_id), card in preparation_cards.items():
        by_destination.setdefault(asset_id, []).append(card)
    for asset_id, cards in by_destination.items():
        if len(cards) == 1:
            unscoped = actions.pop(("attention", f"destination:{asset_id}"), None)
            card = cards[0]
            if unscoped and card.get("sort_at") and unscoped["sort_at"] < card["sort_at"]:
                card["needed_at"] = unscoped["needed_at"]
                card["sort_at"] = unscoped["sort_at"]
                card["_sort"] = (0, card["sort_at"], card["key"])
    if any(card.get("action_label") == "Set up device" for card in preparation_cards.values()):
        actions.pop(("attention", "setup:device"), None)
    for batch, first in review_items.values():
        title = f"Schedule review · {batch.target.name}"
        plays = batch.review_plays
        reason = f"{first.display_label} · {len(plays)} showing{'s' if len(plays) != 1 else ''}"
        when = _when(first.starts_at, station)
        if batch.active_jobs:
            waiting.append(_item(f"review:{batch.pk}", title, f"Preparing comparison for {reason}.",
                                 batch.resume_url, needed_at=when))
            continue
        if batch.status == "previewed":
            preparing = [preparation_cards[s.occurrence.asset_id, batch.target_id] for s in plays
                         if (s.occurrence.asset_id, batch.target_id) in preparation_cards
                         and not schedule_ready_binding(s.occurrence.asset, batch.target)]
            if preparing:
                for card in preparing:
                    card.setdefault("review_urls", {})[batch.pk] = batch.resume_url
                continue
        item = _add(actions, f"review:{batch.pk}", title, reason, batch.resume_url,
                    needed_at=when, group="upcoming", sort_at=first.starts_at)
        item["action_label"] = "Continue delivery" if batch.approval_2_status == "approved" else "Review schedule"

    # Capacity marks genuinely unplanned time as a separate schedule action.
    # Virtual-channel filler inside a reservation is intentionally not included.
    capacity_days = calendar_capacity(station, selected_date, days=(horizon_end - selected_date).days + 1)
    unplanned_days = []
    for day_capacity in capacity_days:
        if any(interval.get("status") == "available" for interval in day_capacity.get("intervals", [])):
            unplanned_days.append(day_capacity["date"])
    if unplanned_days:
        first_day = min(unplanned_days)
        labels = ", ".join(day.strftime("%b %-d") for day in unplanned_days)
        _add(actions, "unplanned:summary", "Review unplanned time",
             f"Check the gaps in the plan for {labels}.",
             _context_url("day-view", first_day), needed_at=first_day.isoformat(), group="upcoming",
             sort_at=timezone.make_aware(datetime.combine(first_day, time.min), tz))

    # Runtime and schedule conflicts are distinct from intentional virtual-channel time.
    for occurrence in horizon_occurrences:
        if occurrence.status != "planned":
            continue
        when = _when(occurrence.starts_at, station)
        if occurrence.item_type in {"episode", "media"} and occurrence.asset_id and occurrence.actual_runtime_seconds is None:
            url = _url("asset-edit", occurrence.asset_id) + f"?return=work&date={selected_date.isoformat()}#id_runtime_seconds_0"
            item = _add(actions, f"runtime:asset:{occurrence.asset_id}", f"Record runtime for {occurrence.display_label}",
                        "Enter the video duration to check that it fits the scheduled time.",
                        url, needed_at=when, group="upcoming", sort_at=occurrence.starts_at)
            item["action_label"] = "Enter duration"
            item["_uses"].append(f"{occurrence.display_label} at {when}")
        if occurrence.over_slot:
            _add(actions, f"overrun:{occurrence.pk}", f"Review overrun for {occurrence.display_label}",
                 "The recorded runtime exceeds the fixed schedule slot.",
                 _context_url("occurrence-workbench", selected_date, occurrence.pk), needed_at=when, group="upcoming", sort_at=occurrence.starts_at)
    for kind, first, second in schedule_alerts(horizon_occurrences):
        if kind == "overlap":
            conflict_date = timezone.localtime(first.starts_at, tz).date() if timezone.is_aware(first.starts_at) else first.starts_at.date()
            _add(actions, f"conflict:{first.pk}:{second.pk}", "Review overlapping schedule items",
                 f"{first.display_label} overlaps {second.display_label}; fixed starts remain unchanged.",
                 _context_url("day-view", conflict_date), needed_at=_when(first.starts_at, station), group="attention", sort_at=first.starts_at)

    # Reserved premiere capacity without a choice needs a planner decision. No-program
    # assignments intentionally stop carry-forward and therefore do not become actions.
    slots = RecurrenceSlot.objects.filter(station=station, is_premiere=True).select_related("show")
    for slot in slots:
        if slot.show.archived_at is not None:
            continue
        cursor = selected_date
        while cursor <= horizon_end:
            if cursor.weekday() == slot.weekday and (not slot.active_from or cursor >= slot.active_from) and (not slot.active_until or cursor <= slot.active_until):
                week_start = cursor - timedelta(days=cursor.weekday())
                assignment = WeeklyEpisodeAssignment.objects.filter(show=slot.show, week_start=week_start).first()
                if assignment is None:
                    key = f"assignment:{slot.show_id}:{week_start.isoformat()}"
                    _add(actions, key, f"Choose episode for {slot.show.title}",
                         "This reserved premiere time has no episode or explicit No program choice.",
                         _context_url("bulk-premiere-planner", selected_date, slot.show_id)
                         + f"&first_premiere_date={cursor.isoformat()}",
                         needed_at=cursor.strftime("%Y-%m-%d"), group="upcoming",
                         sort_at=timezone.make_aware(datetime.combine(cursor, time.min), tz))
            cursor += timedelta(days=1)

    # Past premiere exceptions are kept separate and never described as airing failures.
    past = Occurrence.objects.filter(
        station=station, item_type="episode", schedule_role="premiere", status__in=("planned", "cancelled", "preempted"), starts_at__lt=start,
        episode__archived_at__isnull=True, show__archived_at__isnull=True,
    ).select_related("episode")
    for occurrence in past:
        if occurrence.status in {"cancelled", "preempted"} or not _active_coverage(occurrence).exists():
            _add(actions, f"past-premiere:{occurrence.pk}", f"Review past premiere for {occurrence.display_label}",
                 "Owner review is needed for this past premiere's schedule and evidence; no airing conclusion is inferred.",
                 _context_url("occurrence-workbench", selected_date, occurrence.pk),
                 needed_at=_when(occurrence.starts_at, station), group="past", sort_at=occurrence.starts_at)

    # Optional lower-priority catalog housekeeping for episodes with no scheduled use.
    scheduled_episode_ids = set(Occurrence.objects.filter(station=station, episode__isnull=False).values_list("episode_id", flat=True))
    for episode in Episode.objects.filter(show__station=station, archived_at__isnull=True,
                                          show__archived_at__isnull=True).prefetch_related("assets"):
        if episode.pk not in scheduled_episode_ids and not episode.assets.exists():
            _add(actions, f"catalog:{episode.pk}", f"Add media for {episode.show.title} · {episode.title}",
                 "No scheduled date; catalog work is lower priority and has no invented deadline.",
                 _url("connected-intake") + f"?episode={episode.pk}", group="housekeeping")

    groups = []
    titles = (("attention", "Needs attention"), ("upcoming", "Upcoming work"), ("past", "Past exceptions"), ("housekeeping", "Library housekeeping"))
    for group, title in titles:
        items = sorted((item for (kind, _), item in actions.items() if kind == group), key=lambda value: value.get("_sort", ("9999", "")))
        for item in items:
            uses = item.pop("_uses", [])
            if uses:
                item["reason"] += " Affected uses: " + ", ".join(dict.fromkeys(uses)) + "."
            item.pop("_sort", None)
        if items:
            groups.append({"title": title, "items": items})
    return {"action_groups": groups, "waiting_items": waiting, "action_count": sum(len(group["items"]) for group in groups)}
