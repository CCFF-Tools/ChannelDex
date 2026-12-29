"""Small, station-bound setup actions performed from an open media draft."""

from zoneinfo import ZoneInfo

from django import forms
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError

from .models import Show, RecurrenceSlot
from .services import audit, has_upcoming_premiere


class QuickShow(forms.ModelForm):
    class Meta:
        model = Show
        fields = ("title", "code")
        labels = {"title": "Show name", "code": "Short code"}

    def clean_code(self):
        code = self.cleaned_data["code"]
        if Show.objects.filter(station=self.instance.station, code__iexact=code).exists():
            raise ValidationError("This code is already in use. Select that show or use another code.")
        return code


class WeeklyTime(forms.Form):
    weekday = forms.TypedChoiceField(choices=[("", "Choose day"), *RecurrenceSlot.WEEKDAYS], coerce=int)
    start = forms.TimeField(label="Start time (Eastern)", widget=forms.TimeInput(attrs={"type": "time"}))
    minutes = forms.IntegerField(min_value=1, max_value=1440, label="Length in minutes")


def setup_form(kind, index, station, data=None, show=None):
    if kind == "show":
        return QuickShow(data, prefix=f"show-{index}", instance=Show(station=station),
                         use_required_attribute=False)
    form = WeeklyTime(data, prefix=f"time-{index}", use_required_attribute=False)
    if show and show.slot_duration_seconds:
        form.fields["minutes"].required = False
    return form


def _create_time(show, values, premiere):
    duration = show.slot_duration_seconds or values["minutes"] * 60
    if not premiere and not has_upcoming_premiere(show):
        raise ValidationError("Set the first showing time before adding a repeat.")
    slot = RecurrenceSlot(station=show.station, show=show, weekday=values["weekday"],
                          start_time=values["start"], duration_seconds=duration, is_premiere=premiere)
    if show.slots.filter(is_premiere=True, active_until__isnull=False).exists():
        # A returning show's older dates and repeats must retain their definitions.
        slot.active_from = timezone.localdate(timezone=ZoneInfo(show.station.timezone))
    slot.full_clean()
    if show.slots.filter(weekday=slot.weekday, start_time=slot.start_time, active_until=None).exists():
        raise ValidationError("This time already belongs to the show. Choose another time.")
    if not show.slot_duration_seconds:
        show.slot_duration_seconds = duration
        show.save(update_fields=["slot_duration_seconds"])
    slot.save()
    audit("create", "RecurrenceSlot", slot, "Weekly time added from Add media")


@transaction.atomic
def save_setup(draft, request):
    from .connected_intake import _draft_model, _payload, _posted_rows, _save_payload

    locked = _draft_model().objects.select_for_update().get(pk=draft.pk, station=draft.station)
    payload = _payload(locked)
    kind, _, position = request.POST["setup"].partition(":")
    if (kind not in {"show", "premiere", "repeat", "destination", "resume", "cancel", "add"}
            or position not in {str(i) for i in range(1, len(payload["rows"]) + 1)}
            or str(locked.revision) != request.POST.get("revision") or locked.state not in {"draft", "failed"}):
        raise ValueError("This draft has changed. Reload the saved draft before continuing.")
    index = int(position)
    rows = _posted_rows(request, payload["rows"])
    row = rows[index - 1]
    metadata = row["metadata"]
    form = None
    if kind in {"show", "premiere", "repeat"}:
        if row["kind"] != "episode" or (kind == "show" and row.get("matched_media")):
            raise ValueError("Select a new episode file before creating a show.")
        show = None
        if kind != "show":
            key = str(metadata.get("show_id") or "")
            if key.isdecimal() and len(key) <= 18:
                show = Show.objects.select_for_update().filter(
                    pk=key, station=locked.station, archived_at=None).first()
            if not show or (row.get("matched_media") and row["matched_media"]["show_id"] != show.pk):
                raise ValueError("Select a show from this channel before setting up a time.")
        form = setup_form(kind, index, locked.station, request.POST, show)
        if form.is_valid():
            try:
                with transaction.atomic():
                    if kind == "show":
                        show = form.save(commit=False)
                        show.full_clean()
                        show.save()
                        audit("create", "Show", show, "Show created from Add media")
                        metadata.update(show_id=show.pk, episode_id="new")
                        row["dates"] = {}
                    else:
                        _create_time(show, form.cleaned_data, kind == "premiere")
            except ValidationError as exc:
                form.add_error(None, " ".join(exc.messages))
            except IntegrityError:
                form.add_error(None, "That show or time changed. Check the existing choices.")
    payload.update(rows=rows, step="inspect", review_groups=[], review_tokens=[])
    payload.pop("metadata_binding", None)
    locked = _save_payload(locked, payload, expected_revision=request.POST["revision"])
    return locked, kind, index, form if form is not None and form.errors else None


def device_origin(request, station):
    """Only a current-channel draft and existing row can supply a return link."""
    from uuid import UUID
    from .models import MediaIntakeDraft
    try:
        token = UUID(request.GET.get("draft", ""))
        row = int(request.GET.get("row", ""))
    except ValueError:
        return {}
    draft = MediaIntakeDraft.objects.filter(token=token, station=station).filter(state__in=["draft", "failed"]).first()
    if not draft:
        return {}
    revision = request.GET.get("revision")
    anchor = ""
    if revision == str(draft.revision) and 1 <= row <= len(draft.payload.get("rows", [])):
        anchor = f"#file-{row}"
    else:
        row = 0  # The draft can be resumed, but its row positions are no longer reliable.
    return {"draft_url": f"/intake/{token}/{anchor}",
            "draft_query": f"?draft={token}&row={row}&revision={draft.revision}"}
