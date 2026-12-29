"""The derived Work workspace.

Work is intentionally a projection.  It does not create a task record or a
manual completion flag; the canonical schedule, media, and intake records
remain the source of truth.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone

from .services import eligible_premieres, has_upcoming_premiere
from .action_items import build_daily_work
from .models import Episode, MediaIntakeDraft, Occurrence, Show


def _local_date(value, station):
    if value is None:
        return None
    if timezone.is_aware(value):
        try:
            zone = ZoneInfo(station.timezone)
        except (AttributeError, ZoneInfoNotFoundError):
            zone = ZoneInfo("America/Detroit")
        return timezone.localtime(value, zone).date()
    return value.date() if isinstance(value, datetime) else value


def _episode_items(station, selected_date):
    """Return pending episodes without a scheduled occurrence as work items."""
    scheduled = set(Occurrence.objects.filter(station=station, episode__isnull=False,
                                               status="planned", starts_at__gte=timezone.now())
                    .values_list("episode_id", flat=True))
    result = []
    projections = {}
    for episode in Episode.objects.filter(show__station=station, status="pending", archived_at__isnull=True,
                                         show__archived_at__isnull=True).select_related("show"):
        if episode.pk in scheduled or not eligible_premieres(episode.show).filter(pk=episode.pk).exists():
            continue
        from .episode_schedule import project_episode_schedule
        if episode.show_id not in projections:
            projections[episode.show_id] = project_episode_schedule(
                episode.show, selected_date, selected_date + timedelta(days=366))
        proposed = next((row for row in projections[episode.show_id]["suggestions"]
                         if row["episode"].pk == episode.pk and row["slot"].is_premiere), None)
        due = proposed["starts_at"] if proposed else None
        needs_time = not due and not has_upcoming_premiere(episode.show)
        result.append({
            "reservation": f"assignment:{episode.show_id}:{due.date() - timedelta(days=due.weekday())}" if due else "",
            "key": f"episode:{episode.pk}", "kind": "episode", "title": f"{episode.show.title} · {episode.title}",
            "label": f"{episode.show.title} · {episode.title}",
            "next_airtime": due.strftime("%a %b %d, %-I:%M %p") if due else None,
            "suggested_airtime": due.isoformat() if due else None,
            "sort_date": due.date().isoformat() if due else "9999-12-31",
            "sort_at": due,
            "blocker": ("This show needs a weekly time before you can choose its first date." if needs_time else
                        "Check the suggested date and repeats before scheduling." if due else "Choose a first showing."),
            "action_label": "Set up a premiere time" if needs_time else "Schedule episode",
            "url": (f"/slots/new/?show={episode.show_id}&episode={episode.pk}" if needs_time else
                    f"/schedule/choose/{episode.show_id}/?episode={episode.pk}&first_premiere_date={due.date()}"
                    if due else f"/shows/{episode.show_id}/premieres/?episode_ids={episode.pk}"),
            "url_name": "episode-detail", "url_args": (episode.pk,),
            "derived": True,
        })
    return result


def _draft_items(station):
    drafts = MediaIntakeDraft.objects.filter(station=station, state__in=["draft", "failed"])
    items = []
    for draft in drafts.order_by("-updated_at"):
        rows = draft.payload.get("rows", [])
        pending = draft.payload.get("pending_paths", [])
        if not rows and not pending:
            continue
        names = [(row.get("file") or {}).get("name") or (row.get("metadata") or {}).get("asset_name") or "Reusable media"
                 for row in rows] + [Path(path).name for path in pending]
        ready = draft.state == "draft" and draft.payload.get("step") == "device_review"
        reason = ("Confirm the details to save this media." if ready else "Finish identifying this media.")
        dates = sorted(row["dates"]["premiere_date"] for row in rows if row.get("dates", {}).get("plan")
                       and row["dates"].get("premiere_date"))
        if dates:
            reason += f" Selected first showing · {dates[0]}."
        items.append({
            "key": f"intake:{draft.pk}", "kind": "intake",
            "title": names[0] + (f" and {len(names) - 1} more" if len(names) > 1 else ""),
            "blocker": "Check the file or correct its details." if draft.state == "failed" else reason,
            "url": f"/intake/{draft.token}/", "action_label": "Review and save" if ready else "Resume adding media",
            "derived": True,
        })
    return items


def build_work_workspace(station, selected_date=None):
    """Build the complete Work projection, including queues beyond the near horizon."""
    selected_date = selected_date or timezone.localdate()
    derived = build_daily_work(station, selected_date) if station else {"action_groups": [], "waiting_items": [], "action_count": 0}
    actions = [dict(item, kind="action", derived=True) for group in derived["action_groups"] for item in group["items"]]
    waiting = [dict(item, kind="waiting", derived=True) for item in derived["waiting_items"]]
    queued = _episode_items(station, selected_date) + _draft_items(station) if station else []
    for item in actions:
        if item.get("action_label"):
            continue
        title = item.get("title", "").lower()
        if title.startswith("add media"):
            item["action_label"] = "Add media"
        elif title.startswith("record runtime"):
            item["action_label"] = "Review runtime"
        elif title.startswith("review delivery"):
            item["action_label"] = "Review delivery"
        elif title.startswith("review unplanned"):
            item["action_label"] = "Review schedule coverage"
        elif title.startswith("choose episode"):
            item["action_label"] = "Choose episode"
        elif title.startswith("locate source"):
            item["action_label"] = "Locate source"
        elif title.startswith("prepare media"):
            item["action_label"] = "Prepare media"
        else:
            item["action_label"] = "Resolve issue" if item.get("kind") == "action" else "Review plan"
    for item in waiting:
        item.setdefault("action_label", "View progress")
    # An unscheduled episode with no media has one meaningful next action.
    # Fold the suggested premiere into the media action instead of presenting
    # two cards that send the operator to the same record.
    for queued_item in list(queued):
        if queued_item.get("kind") != "episode":
            continue
        matching = next((item for item in actions
                         if item["key"] in {f"catalog:{queued_item['url_args'][0]}", f"asset:{queued_item['key']}"}), None)
        if queued_item["reservation"]:
            actions = [item for item in actions if item["key"] != queued_item["reservation"]]
        if matching:
            if matching["key"].startswith("catalog:"):
                matching["next_airtime"] = queued_item.get("next_airtime")
                matching["suggested_airtime"] = queued_item.get("suggested_airtime")
                matching["sort_at"] = queued_item.get("sort_at")
                matching["reason"] = "Add a video to this episode. You can schedule its premiere at the same time."
                if queued_item["sort_at"]:
                    matching["url"] += f"&first_premiere_date={queued_item['sort_at'].date()}"
            queued.remove(queued_item)

    def chronological(item):
        value = item.get("sort_at")
        if isinstance(value, datetime):
            return (0, value.timestamp(), item.get("title", ""))
        return (1, 0, item.get("title", ""))

    drafts = [item for item in queued if item["kind"] == "intake"]
    past = [item for item in actions if item["key"].startswith("past-premiere:")]
    gaps = [item for item in actions if item["key"] == "unplanned:summary"]
    separate = {item["key"] for item in drafts + past + gaps}
    attention = sorted((item for item in actions + queued if item["key"] not in separate), key=chronological)
    groups = [
        {"title": "Needs your attention", "items": attention},
        {"title": "Unfinished media", "items": drafts},
        {"title": "Schedule coverage", "items": gaps},
        {"title": "In progress", "items": waiting, "waiting": True},
        {"title": "Past premieres to check", "items": past, "past": True},
    ]
    return {
        "selected_date": selected_date,
        "action_items": actions,
        "waiting_items": waiting,
        "queue_items": queued,
        "groups": [group for group in groups if group["items"]],
        "first_use": bool(station and not (queued or waiting or attention or past)
                          and not Show.objects.filter(station=station, archived_at=None).exists()
                          and not Occurrence.objects.filter(station=station).exists()),
        "action_count": len(actions) + len(queued),
    }


# Friendly aliases for view and integration code.
build_work = build_work_workspace
work_projection = build_work_workspace
