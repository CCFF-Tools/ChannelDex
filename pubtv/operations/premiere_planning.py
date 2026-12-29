"""Preview and commit ordered, multi-cycle premiere plans.

The planner deliberately uses the existing WeeklyEpisodeAssignment and
materialize_assignment contracts.  A preview is only a signed description of
the rows to be created; it never creates schedule or media records.
"""

from datetime import date, timedelta
from zoneinfo import ZoneInfo
import hashlib
import json

from django.core.exceptions import ValidationError
from django.contrib import messages
from django.core.signing import BadSignature, TimestampSigner
from django.db import IntegrityError, transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from .models import Episode, Occurrence, RecurrenceSlot, Show, Station, WeeklyEpisodeAssignment
from .services import active_premiere_slot, audit, eligible_premieres, suggested_pending_episode, materialize_assignment, occurrences_for_cycle, pending_episode_sort_key
from .active_station import resolve_active_station


_CHOICE = TimestampSigner(salt="pubtv-dated-reservation")
_SIGNER = TimestampSigner(salt="pubtv-bulk-premiere-planner")


def premiere_candidates(show, *, start=None, page=1, page_size=12):
    """Return the next valid premiere boundaries with occupied explanations."""
    start = start or timezone.localdate(timezone=ZoneInfo("America/Detroit"))
    try:
        page = max(1, int(page))
    except (TypeError, ValueError):
        page = 1
    candidates, cursor = [], start
    limit = page * page_size
    # A date picker can show many shows at once. Reuse prefetched rows and
    # never query the database for each day in the search window.
    slots = [slot for slot in show.slots.all() if slot.is_premiere]
    if not slots:
        return []
    assignments = {item.week_start: item for item in show.weekly_assignments.all()}
    while len(candidates) < limit and (cursor - start).days < 370:
        slot = active_premiere_slot(show, cursor, slots=slots)
        if slot is not None:
            assignment = assignments.get(cursor - timedelta(days=cursor.weekday()))
            replaceable = bool(assignment and assignment.is_automatic_carry_forward)
            candidates.append({"date": cursor, "slot": slot, "occupied": bool(assignment) and not replaceable,
                "replaceable": replaceable, "occupied_by": assignment,
                "reason": "Replace automatic carry-forward" if replaceable else ("Already assigned" if assignment else "Available")})
        cursor += timedelta(days=1)
    offset = (page - 1) * page_size
    page_candidates = candidates[offset:offset + page_size]
    recommended = False
    for candidate in page_candidates:
        candidate["recommended"] = not recommended and not candidate["occupied"]
        recommended = recommended or candidate["recommended"]
    return page_candidates


def _fingerprint(show, episodes, assignments, slots, *, first_date, episode_ids):
    """Return a deterministic fingerprint of every input to a preview."""
    payload = {
        "show": show.pk,
        "slot_duration_seconds": show.slot_duration_seconds,
        "station_timezone": show.station.timezone,
        "first_date": first_date.isoformat(),
        "episode_ids": [int(value) for value in episode_ids],
        "episodes": [
            [e.pk, e.title, e.status, e.intended_air_order, e.intended_premiere_date.isoformat() if e.intended_premiere_date else None, e.runtime_seconds]
            for e in episodes
        ],
        "assignments": [
            [a.pk, a.week_start.isoformat(), a.premiere_date.isoformat() if a.premiere_date else None, a.episode_id, a.selection_type, a.is_automatic_carry_forward]
            for a in assignments
        ],
        "slots": [
            [s.pk, s.station_id, s.weekday, s.start_time.isoformat(), s.duration_seconds, s.is_premiere, s.active_from.isoformat() if s.active_from else None, s.active_until.isoformat() if s.active_until else None]
            for s in slots
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _active_premiere_dates(show, start, count):
    slots = list(show.slots.all())
    first_matches = [
        slot for slot in slots
        if slot.is_premiere and slot.weekday == start.weekday()
        and (not slot.active_from or slot.active_from <= start)
        and (not slot.active_until or start <= slot.active_until)
    ]
    if len(first_matches) != 1:
        raise ValidationError(f"{start} must match exactly one active premiere recurrence.")
    dates = []
    cursor = start
    for _ in range(370 * max(1, count)):
        configured_week = []
        for offset in range(7):
            day = cursor + timedelta(days=offset)
            configured_week.extend(
                slot for slot in slots
                if slot.is_premiere and slot.weekday == day.weekday()
                and (not slot.active_from or slot.active_from <= day)
                and (not slot.active_until or day <= slot.active_until)
            )
        if len({slot.pk for slot in configured_week}) > 1:
            raise ValidationError("More than one active premiere weekday is configured in a seven-day cycle.")
        slot_matches = [
            slot for slot in slots
            if slot.is_premiere and slot.weekday == cursor.weekday()
            and (not slot.active_from or slot.active_from <= cursor)
            and (not slot.active_until or cursor <= slot.active_until)
        ]
        if len(slot_matches) > 1:
            raise ValidationError(f"Premiere date {cursor} has ambiguous active premiere recurrence.")
        if len(slot_matches) == 1:
            dates.append(cursor)
            if len(dates) == count:
                return dates
        cursor += timedelta(days=1)
    raise ValidationError("There are not enough active premiere dates configured after the selected date.")


def _ordered_episodes(show, episode_ids):
    try:
        ids = [int(value) for value in episode_ids]
    except (TypeError, ValueError) as exc:
        raise ValidationError("Episode selections must be numeric episode ids.") from exc
    if not ids or len(ids) > 100 or len(ids) != len(set(ids)):
        raise ValidationError("Choose each pending episode once, in the order it should premiere.")
    if show.archived_at:
        raise ValidationError('Restore the show before planning future episodes.')
    episodes = list(Episode.objects.filter(show=show, pk__in=ids, archived_at__isnull=True))
    by_id = {episode.pk: episode for episode in episodes}
    if len(by_id) != len(ids) or any(by_id[pk].status != "pending" for pk in ids):
        raise ValidationError("Bulk premiere planning only accepts pending episodes from this show.")
    if eligible_premieres(show).filter(pk__in=ids).count() != len(ids):
        raise ValidationError("An episode already has a confirmed premiere assignment and cannot be planned again.")
    return [by_id[pk] for pk in ids]


def _replacement_snapshot(assignments, *, lock=False):
    """Bind a replacement to the actual automatic showings the operator reviewed."""
    ids = [item.pk for item in assignments if item]
    if not ids:
        return {}
    plays = Occurrence.objects.filter(weekly_assignment_id__in=ids).order_by("starts_at", "pk")
    if lock:
        plays = plays.select_for_update()
    replacements = {}
    for play in plays:
        if play.is_exception or play.status != "planned":
            raise ValidationError(
                "This automatic repeat has an individual change. Check its showings before replacing it."
            )
        replacements.setdefault(str(play.weekly_assignment_id), []).append({
            "id": play.pk, "revision": play.revision, "asset": play.asset_id, "episode": play.episode_id,
            "start": play.starts_at.isoformat(), "length": play.planned_duration_seconds,
            "label": play.display_label, "time": timezone.localtime(play.starts_at).strftime("%a %b %-d, %Y · %-I:%M %p"),
            "recorded": play.uploaded_revisions.exists() or play.airing_evidence.exists(),
        })
    return replacements


def build_bulk_premiere_preview(*, show, episode_ids, first_premiere_date):
    """Validate inputs and return a signed, reviewable planning proposal."""
    if not isinstance(first_premiere_date, date):
        raise ValidationError("Enter a valid first premiere date.")
    episodes = _ordered_episodes(show, episode_ids)
    slots = list(show.slots.all().order_by("weekday", "start_time", "pk"))
    dates = _active_premiere_dates(show, first_premiere_date, len(episodes))
    week_starts = [d - timedelta(days=d.weekday()) for d in dates]
    if len(week_starts) != len(set(week_starts)) or any((later - earlier).days < 7 for earlier, later in zip(dates, dates[1:])):
        raise ValidationError("Premiere cycles must use one non-overlapping premiere boundary per seven-day cycle.")
    existing = list(WeeklyEpisodeAssignment.objects.filter(show=show).order_by("week_start", "pk"))
    by_week = {assignment.week_start: assignment for assignment in existing}
    occupied = [by_week.get(d - timedelta(days=d.weekday())) for d in dates]
    if any(assignment and not assignment.is_automatic_carry_forward for assignment in occupied):
        raise ValidationError("One or more proposed premiere cycles has an explicit episode or No program choice and cannot be replaced in bulk.")

    replacements = _replacement_snapshot(occupied)
    occurrences = []
    for episode, premiere_date in zip(episodes, dates):
        # The date must resolve to exactly one active premiere slot.  This is
        # also checked by WeeklyEpisodeAssignment.full_clean at confirmation.
        if active_premiere_slot(show, premiere_date) is None:
            raise ValidationError(f"{premiere_date} is not a uniquely configured active premiere date.")
        assignment = WeeklyEpisodeAssignment(
            show=show,
            week_start=premiere_date - timedelta(days=premiere_date.weekday()),
            premiere_date=premiere_date,
            episode=episode,
            selection_type="premiere",
        )
        cycle = [
            {
                "date": occurrence.starts_at.date().isoformat(),
                "time": occurrence.starts_at.time().isoformat(timespec="minutes"),
                "date_label": occurrence.starts_at.strftime("%a, %b %-d, %Y"),
                "time_label": occurrence.starts_at.strftime("%-I:%M %p").lstrip("0"),
                "premiere": occurrence.schedule_role == "premiere",
                "slot_id": occurrence.recurrence_slot_id,
            }
            for occurrence in occurrences_for_cycle(assignment)
        ]
        replaced = by_week.get(premiere_date - timedelta(days=premiere_date.weekday()))
        occurrences.append({"episode_id": episode.pk, "episode_title": episode.title, "premiere_date": premiere_date.isoformat(), "premiere_date_label": premiere_date.strftime("%A, %B %-d, %Y"), "week_start": (premiere_date - timedelta(days=premiere_date.weekday())).isoformat(), "occurrences": sorted(cycle, key=lambda item: (item["date"], item["time"])),
                            "replaces_assignment_id": replaced.pk if replaced else None,
                            "replacements": replacements.get(str(replaced.pk), []) if replaced else [],
                            "replaces_episode_title": replaced.episode.title if replaced and replaced.episode else ""})

    fingerprint = _fingerprint(show, episodes, existing, slots, first_date=first_premiere_date, episode_ids=episode_ids)
    payload = {"show_id": show.pk, "episode_ids": [episode.pk for episode in episodes], "first_premiere_date": first_premiere_date.isoformat(), "dates": [item["premiere_date"] for item in occurrences], "fingerprint": fingerprint,
               "replacements": replacements}
    return {"show": show, "episodes": episodes, "cycles": occurrences, "fingerprint": fingerprint, "token": _SIGNER.sign_object(payload)}


def _load_preview(token):
    try:
        return _SIGNER.unsign_object(token, max_age=3600)
    except (BadSignature, ValueError, TypeError):
        raise ValidationError("This premiere proposal is invalid or expired; preview it again.")


def _save_assignment(show, episode, premiere_date, prior, selection, actor, *, asset=None):
    """Called only inside a locked, signed confirmation."""
    if prior:
        prior.state = "superseded"
        prior.save(update_fields=["state"])
    assignment = WeeklyEpisodeAssignment(show=show, week_start=premiere_date - timedelta(days=premiere_date.weekday()), premiere_date=premiere_date, episode=episode, selection_type=selection)
    assignment.full_clean()
    assignment.save()
    if prior:
        prior.superseded_by = assignment
        prior.full_clean()
        prior.save(update_fields=["superseded_by"])
        old_occurrences = list(Occurrence.objects.select_for_update().filter(
            weekly_assignment=prior, status="planned",
        ))
        for occurrence in old_occurrences:
            occurrence.status = "rescheduled"
            occurrence.reason = f"Automatic carry-forward replaced by reviewed plan {assignment.pk}."
            occurrence.save(update_fields=["status", "reason", "revision"])
            occurrence.refresh_from_db(fields=["revision"])
            audit("reschedule", "Occurrence", occurrence,
                  f"Automatic carry-forward replaced; history retained for assignment {prior.pk}", actor)
        audit("supersede", "WeeklyEpisodeAssignment", prior,
              f"Automatic carry-forward replaced by assignment {assignment.pk}", actor)
    materialize_assignment(assignment, initial_asset=asset)
    audit("create", "WeeklyEpisodeAssignment", assignment, f"{selection} planned on {premiere_date}", actor)
    return assignment


@transaction.atomic
def confirm_bulk_premiere_plan(*, token, actor="owner"):
    """Create all assignments atomically after rechecking the signed preview."""
    payload = _load_preview(token)
    show = Show.objects.select_for_update().get(pk=int(payload["show_id"]))
    try:
        episode_ids = [int(value) for value in payload["episode_ids"]]
    except (TypeError, ValueError) as exc:
        raise ValidationError("The premiere proposal contains invalid episode ids; preview again.") from exc
    list(Episode.objects.select_for_update().filter(show=show, pk__in=episode_ids))
    episodes = _ordered_episodes(show, episode_ids)
    assignments = list(WeeklyEpisodeAssignment.objects.select_for_update().filter(show=show).order_by("week_start", "pk"))
    slots = list(RecurrenceSlot.objects.select_for_update().filter(show=show).order_by("weekday", "start_time", "pk"))
    first_date = date.fromisoformat(payload["first_premiere_date"])
    current = _fingerprint(show, episodes, assignments, slots, first_date=first_date, episode_ids=episode_ids)
    if current != payload.get("fingerprint"):
        raise ValidationError("The show, queue, recurrence, or assignments changed after preview; preview again.")
    dates = [date.fromisoformat(value) for value in payload["dates"]]
    if len(dates) != len(episodes):
        raise ValidationError("The proposal is incomplete; preview again.")
    by_week = {assignment.week_start: assignment for assignment in assignments}
    replaced = [by_week.get(d - timedelta(days=d.weekday())) for d in dates]
    if any(assignment and not assignment.is_automatic_carry_forward for assignment in replaced):
        raise ValidationError("A proposed premiere cycle now has an explicit episode or No program choice; nothing was changed.")
    if _replacement_snapshot(replaced, lock=True) != payload.get("replacements", {}):
        raise ValidationError("The automatic repeat changed after preview. Check the showings again.")
    created = []
    try:
        for episode, premiere_date, prior in zip(episodes, dates, replaced):
            assignment = _save_assignment(show, episode, premiere_date, prior, "premiere", actor)
            created.append(assignment)
    except IntegrityError as exc:
        raise ValidationError("A proposed premiere cycle was occupied while confirming; nothing was changed.") from exc
    return created


def bulk_premiere_planner(request, show_id):
    station = resolve_active_station(request)
    show = get_object_or_404(Show, pk=show_id, station=station)
    episodes = list(eligible_premieres(show).prefetch_related("deliveries"))
    episodes.sort(key=pending_episode_sort_key)
    selected_ids = request.POST.getlist("episode_ids") or request.GET.getlist("episode_ids")
    if selected_ids:
        order = {str(value): index for index, value in enumerate(selected_ids)}
        episodes.sort(key=lambda episode: order.get(str(episode.pk), len(order) + episode.pk))
    first_value = request.POST.get("first_premiere_date") or request.GET.get("first_premiere_date", "")
    try:
        candidate_start = date.fromisoformat(first_value) if first_value else timezone.localdate(timezone=ZoneInfo("America/Detroit"))
    except ValueError:
        candidate_start = timezone.localdate(timezone=ZoneInfo("America/Detroit"))
    try:
        candidate_page = int(request.GET.get("page", "1"))
    except ValueError:
        candidate_page = 1
    context = {"show": show, "episodes": episodes, "first_premiere_date": first_value, "selected_ids": selected_ids,
               "candidates": premiere_candidates(show, start=candidate_start, page=candidate_page), "candidate_page": candidate_page,
               "intake_context": {key: request.GET.get(key, "") for key in ("item", "episode", "asset", "target", "order")}}
    if request.method == "POST":
        if request.POST.get("action") == "confirm":
            try:
                payload = _load_preview(request.POST.get("preview_token", ""))
                if int(payload.get("show_id", -1)) != show.pk:
                    raise ValidationError("This premiere proposal belongs to another show.")
                created = confirm_bulk_premiere_plan(token=request.POST.get("preview_token", ""))
            except (ValidationError, Show.DoesNotExist) as exc:
                context["error"] = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
                return render(request, "pubtv/bulk_premiere_planner.html", context, status=400)
            first_created = min(created, key=lambda assignment: assignment.premiere_date)
            messages.success(
                request,
                f"Planned {len(created)} premiere cycle{'s' if len(created) != 1 else ''}; check the showings in Scheduled content.",
            )
            return redirect(
                f"/schedule/?mode=week&date={first_created.premiere_date.isoformat()}&view=schedule"
            )
        try:
            proposal = build_bulk_premiere_preview(show=show, episode_ids=request.POST.getlist("episode_ids"), first_premiere_date=date.fromisoformat(request.POST.get("first_premiere_date", "")))
        except (ValueError, ValidationError) as exc:
            context["error"] = " ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        else:
            context["proposal"] = proposal
    return render(request, "pubtv/bulk_premiere_planner.html", context)


def _reservation(show, day, choice, *, lock=False):
    _active_premiere_dates(show, day, 1)
    first = day - timedelta(days=day.weekday())
    assignments = list(show.weekly_assignments.order_by("week_start", "pk"))
    prior = next((a for a in assignments if a.week_start == first), None)
    if prior and not prior.is_automatic_carry_forward:
        raise ValidationError("This time already has a decision. Open Scheduled content to review it.")
    episode = None
    if choice == "none":
        selection = "none"
    else:
        selection, _, key = choice.partition(":")
        if not key.isdecimal() or len(key) > 18 or selection not in ("premiere", "rerun"):
            raise ValidationError("Choose an episode, a rerun or No program.")
        if selection == "premiere":
            episode = _ordered_episodes(show, [key])[0]
        else:
            episode = show.episodes.filter(pk=key, status="previously_scheduled", archived_at=None).first()
            if not episode:
                raise ValidationError("Choose a previously scheduled episode of this show for a rerun.")
    episodes = [episode] if episode else []
    fingerprint = _fingerprint(
        show, episodes, assignments, show.slots.order_by("pk"), first_date=day,
        episode_ids=[item.pk for item in episodes],
    )
    payload = {"show": show.pk, "station": show.station_id, "day": day.isoformat(),
               "choice": choice, "fingerprint": fingerprint,
               "replacements": _replacement_snapshot([prior], lock=lock).get(str(prior.pk), []) if prior else []}
    proposed = WeeklyEpisodeAssignment(show=show, episode=episode, week_start=first,
                                        premiere_date=day, selection_type=selection)
    # A single catalog version can be reviewed here. Multiple versions require
    # a deliberate choice in the video picker before preparing the schedule.
    assets = []
    if episode:
        available = episode.assets.filter(station=show.station).order_by("pk")
        assets = list((available.select_for_update() if lock else available)[:2])
    asset = assets[0] if len(assets) == 1 else None
    if asset:
        payload["video"] = [asset.pk, asset.file_name, asset.kind, asset.version, asset.runtime_seconds,
                            hashlib.sha256((asset.local_path + asset.content_identity).encode()).hexdigest()]
    return proposed, prior, payload, asset


@transaction.atomic
def _confirm_reservation(show, day, token):
    payload = _CHOICE.unsign_object(token, max_age=3600)
    locked = Show.objects.select_for_update().get(pk=show.pk, station=show.station, archived_at=None)
    list(locked.slots.select_for_update())
    list(locked.weekly_assignments.select_for_update())
    key = payload["choice"].partition(":")[2]
    if key:
        list(locked.episodes.select_for_update().filter(pk=key))
    plan, prior, expected, asset = _reservation(locked, day, payload["choice"], lock=True)
    if expected != payload:
        raise ValidationError("The plan changed. Review the current showings before confirming.")
    return _save_assignment(locked, plan.episode, day, prior, plan.selection_type, "owner", asset=asset)


def choose_content(request, show_id):
    """Make one explicit decision with the exact linked showings visible before saving."""
    station = resolve_active_station(request)
    show = get_object_or_404(Show, pk=show_id, station=station, archived_at=None)
    try:
        day = date.fromisoformat(request.GET.get("first_premiere_date", ""))
        if day.year < 1900 or day.year > 9998:
            raise ValueError
    except ValueError:
        return HttpResponseBadRequest("Open the reservation again from Schedule to choose its date.")
    slot = active_premiere_slot(show, day)
    context = {"show": show, "day": day, "slot": slot}
    if request.method == "POST":
        try:
            if request.POST.get("action") == "confirm":
                saved = _confirm_reservation(show, day, request.POST.get("token", ""))
                label = saved.episode.title if saved.episode else "No program"
                messages.success(request, f"{show.title} · {label} saved for {day:%b %-d} and its repeats.")
                return redirect(f"/schedule/?mode=week&date={day}&view=schedule")
            plan, prior, payload, asset = _reservation(show, day, request.POST.get("choice", ""))
            context.update(plan=plan, prior=prior, video=asset, replacements=payload["replacements"], plays=occurrences_for_cycle(plan),
                           token=_CHOICE.sign_object(payload))
        except ValidationError as exc:
            context["error"] = " ".join(exc.messages)
        except (BadSignature, IntegrityError, Show.DoesNotExist):
            context["error"] = "This preview expired or changed. Check your selection and preview again."
    if "plan" not in context:
        suggestion = suggested_pending_episode(show, day)
        episodes = sorted(eligible_premieres(show).prefetch_related("deliveries"), key=pending_episode_sort_key)
        selected = request.GET.get("episode")
        context.update(
            episodes=episodes,
            suggested=next((e for e in episodes if str(e.pk) == selected), suggestion),
            reruns=show.episodes.filter(archived_at=None, status="previously_scheduled").order_by("title"),
            booked=show.weekly_assignments.filter(selection_type="premiere", episode__status="pending")
                       .select_related("episode").order_by("week_start"),
            occupied=show.weekly_assignments.filter(week_start=day - timedelta(days=day.weekday()),
                                                     is_automatic_carry_forward=False).first(),
        )
    return render(request, "choose_content.html", context, status=400 if context.get("error") else 200)
