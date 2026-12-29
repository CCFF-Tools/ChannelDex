from datetime import timedelta

from django import forms
from django.db.models import Q
from django.utils import timezone

from .models import (
    AiringEvidence, AssetPreparation, AssetTargetTransfer, Delivery, Device, Episode, EpisodeWorkflowMilestone,
    MediaAsset, Occurrence, OccurrenceProgramming, Producer,
    RecurrenceSlot, Show, Station, UploadedScheduleRevision,
    WeeklyEpisodeAssignment,
    PreparationBatch, SchedulePublicationBatch, MediaInspection, ResearchGate,
)


class DurationWidget(forms.MultiWidget):
    """Owner-facing hours/minutes controls backed by integer seconds."""

    template_name = "widgets/duration.html"

    def __init__(self, attrs=None, show_seconds=False):
        self.show_seconds = show_seconds
        widgets = [
            forms.NumberInput(attrs={"min": 0, "step": 1, "aria-label": "Hours"}),
            forms.NumberInput(attrs={"min": 0, "max": 59, "step": 1, "aria-label": "Minutes"}),
            forms.NumberInput(attrs={"min": 0, "max": 59, "step": 1, "aria-label": "Seconds"}) if show_seconds else forms.HiddenInput(),
        ]
        super().__init__(widgets, attrs)

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["show_seconds"] = self.show_seconds
        return context

    def decompress(self, value):
        if value in (None, ""):
            return [None, None, None]
        seconds = int(value)
        return [seconds // 3600, (seconds % 3600) // 60, seconds % 60]

    def value_from_datadict(self, data, files, name):
        values = super().value_from_datadict(data, files, name)
        if all(value in (None, "") for value in values) and data.get(name) not in (None, ""):
            return self.decompress(data.get(name))
        return values


class DurationField(forms.MultiValueField):
    widget = DurationWidget

    def __init__(self, *args, show_seconds=False, **kwargs):
        fields = [
            forms.IntegerField(min_value=0, required=False),
            forms.IntegerField(min_value=0, max_value=59, required=False),
            forms.IntegerField(min_value=0, max_value=59, required=False),
        ]
        kwargs.setdefault("widget", DurationWidget(show_seconds=show_seconds))
        kwargs.setdefault("help_text", "Enter hours, minutes, and seconds." if show_seconds else "Enter hours and minutes. Existing second precision is preserved.")
        super().__init__(fields=fields, require_all_fields=False, *args, **kwargs)

    def compress(self, data_list):
        if not data_list or all(value in (None, "") for value in data_list):
            if self.required:
                raise forms.ValidationError("Enter a duration in hours and minutes.")
            return None
        hours, minutes, seconds = [(value or 0) for value in data_list]
        total = hours * 3600 + minutes * 60 + seconds
        if self.required and total <= 0:
            raise forms.ValidationError("Duration must be greater than zero.")
        return total


class OccurrenceForm(forms.ModelForm):
    expected_revision = forms.IntegerField(widget=forms.HiddenInput, required=False)
    planned_duration_seconds = DurationField(label="Planned length")

    class Meta:
        model = Occurrence
        fields = ["item_type", "label", "starts_at", "planned_duration_seconds", "show", "episode", "asset", "status", "reason"]
        labels = {"starts_at": "Start date and time"}
        help_texts = {
            "starts_at": "Interpreted in the ChannelDex station timezone (America/Detroit).",
            "status": "This is planned schedule status, not evidence that the item aired.",
        }
        widgets = {"starts_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")}

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["starts_at"].input_formats = ["%Y-%m-%dT%H:%M"]
        if station:
            self.fields["show"].queryset = Show.objects.filter(station=station).filter(Q(archived_at__isnull=True) | Q(pk=self.instance.show_id))
            self.fields["episode"].queryset = Episode.objects.filter(show__station=station).filter(
                Q(archived_at__isnull=True, show__archived_at__isnull=True) | Q(pk=self.instance.episode_id))
            self.fields["asset"].queryset = MediaAsset.objects.filter(
                Q(station=station) | Q(station__isnull=True, episode__show__station=station)
            )
        self.fields["label"].required = self.is_live
        self.fields["label"].label = "Title" if self.is_live else "Label"
        self.fields["label"].error_messages["required"] = "Enter a title for this live event."
        if self.is_live:
            self.fields["status"].required = False
            self.fields["asset"].widget.attrs["disabled"] = True

    @property
    def is_live(self):
        return self["item_type"].value() == "live"

    def clean(self):
        data = super().clean()
        item_type, show, episode, asset = data.get("item_type"), data.get("show"), data.get("episode"), data.get("asset")
        if item_type == "live" and not data.get("status"):
            data["status"] = self.instance.status
        if (data.get("status") == "planned" and data.get("starts_at")
                and data["starts_at"] >= timezone.now()
                and ((episode and (episode.archived_at or episode.show.archived_at))
                     or (show and show.archived_at))):
            self.add_error(None, "Restore this archived record before planning a future play.")
        if item_type == "episode":
            if not episode:
                self.add_error("episode", "Choose an episode for an episode item.")
            else:
                data["show"] = episode.show
                data["label"] = episode.title
                if asset and asset.episode_id != episode.pk:
                    self.add_error("asset", "Choose an asset belonging to this episode.")
        elif item_type == "live" and asset:
            self.add_error("asset", "Live items cannot have a media asset.")
        elif asset and episode and asset.episode_id != episode.pk:
            self.add_error("asset", "Choose an asset belonging to this episode.")
        elif item_type not in {"episode", "live"} and not (data.get("label") or "").strip():
            self.add_error("label", "Enter a label for this non-episode item.")
        return data


class StationForm(forms.ModelForm):
    class Meta:
        model = Station
        fields = ["name", "timezone"]
        help_texts = {"timezone": "Scheduling stays in America/Detroit, independent of the Mac's timezone."}

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if Station.objects.filter(name__iexact=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("A station with this name already exists.")
        return name


class CarryForwardSettingsForm(forms.ModelForm):
    class Meta:
        model = Station
        fields = ["carry_forward_unassigned_episodes", "auto_pull_controller_schedule"]
        labels = {
            "carry_forward_unassigned_episodes": "Keep the most recent episode in its weekly slots until another episode is explicitly planned",
        }
        help_texts = {
            "carry_forward_unassigned_episodes": (
                "Applies only to current and future unassigned weeks. Automatically created plans are labeled, "
                "an explicit episode or No program choice overrides them, and turning this off does not erase existing plans."
            ),
        }
        labels = {
            "carry_forward_unassigned_episodes": "Keep the most recent episode in its weekly slots until another episode is explicitly planned",
            "auto_pull_controller_schedule": "Automatically pull the live controller schedule before publication preparation",
        }


class DestinationChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return obj.destination_label


class AutomationPreparationForm(forms.Form):
    target = DestinationChoiceField(queryset=Device.objects.none(), empty_label="Choose a destination")
    assets = forms.ModelMultipleChoiceField(queryset=MediaAsset.objects.none(), required=True)
    encode_before_transfer = forms.BooleanField(required=False, initial=True)
    label = forms.CharField(required=False, max_length=160)

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["target"].queryset = Device.objects.filter(station=station).order_by("name") if station else Device.objects.none()
        self.fields["target"].label = "Destination device"
        if not self.is_bound and self.fields["target"].queryset.count() == 1:
            self.initial["target"] = self.fields["target"].queryset.first()
        self.fields["assets"].queryset = (MediaAsset.objects.filter(
            Q(station=station) | Q(station__isnull=True, episode__show__station=station),
            kind__in=("source", "encoded"),
        ).order_by("file_name", "pk") if station else MediaAsset.objects.none())


class AutomationPublicationForm(forms.Form):
    target = DestinationChoiceField(queryset=Device.objects.none(), empty_label="Choose a destination")
    occurrences = forms.ModelMultipleChoiceField(queryset=Occurrence.objects.none(), required=True)
    reconciliation_mode = forms.ChoiceField(choices=SchedulePublicationBatch.RECONCILIATION_MODES, initial="preserve")
    workflow_mode = forms.ChoiceField(choices=SchedulePublicationBatch.WORKFLOW_MODES, initial="selected_changes")
    requested_activation_at = forms.DateTimeField(required=False, widget=forms.HiddenInput())

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["target"].queryset = Device.objects.filter(station=station).order_by("name") if station else Device.objects.none()
        self.fields["target"].label = "Destination device"
        if not self.is_bound and self.fields["target"].queryset.count() == 1:
            self.initial["target"] = self.fields["target"].queryset.first()
        # Cancelled/replaced app plans may still need a reviewed delete on the
        # device. Exact BIN identity is required by the publication service.
        self.fields["occurrences"].queryset = (Occurrence.objects.filter(station=station).select_related("show", "episode").order_by("starts_at") if station else Occurrence.objects.none())

    def clean(self):
        data = super().clean()
        if data.get("workflow_mode") == "full_week" and data.get("reconciliation_mode") != "authoritative":
            self.add_error("reconciliation_mode", "A full week requires ChannelDex-owned authoritative reconciliation.")
        if data.get("requested_activation_at"):
            self.add_error("requested_activation_at", "Scheduled activation is unavailable; activation requires an attended confirmation.")
        return data


class UltraNexusSettingsForm(forms.Form):
    settings_version = forms.IntegerField(required=False, min_value=0, widget=forms.HiddenInput())
    # Qualification evidence is deliberately read-only.  These values are
    # retained from the current trusted record by the view and never accepted
    # from the ordinary editable POST surface.
    host = forms.CharField(required=False, help_text="Controller FTP host or IP address.")
    port = forms.IntegerField(required=False, min_value=1, max_value=65535, initial=21)
    ftp_username = forms.CharField(required=False, widget=forms.HiddenInput())
    media_directory = forms.CharField(required=False, initial="/Vol1/mpeg")
    schedule_path = forms.CharField(required=False, initial="/internal/schedule/schedule.bin")
    secret_reference = forms.CharField(required=False, widget=forms.HiddenInput())
    reconciliation_mode = forms.ChoiceField(choices=SchedulePublicationBatch.RECONCILIATION_MODES, initial="preserve", required=False)
    base_nmg_path = forms.CharField(required=False)
    base_bin_path = forms.CharField(required=False, help_text="Private local copy of the qualified controller schedule.bin.")
    command_port = forms.IntegerField(required=False, min_value=1, max_value=65535, initial=23)
    command_username = forms.CharField(required=False, widget=forms.HiddenInput())
    command_secret_reference = forms.CharField(required=False, widget=forms.HiddenInput())
    ame_executable = forms.CharField(required=False, label="Adobe Media Encoder executable")
    ame_preset = forms.CharField(required=False, label="Adobe Media Encoder preset", help_text="Path to the reviewed Nexus Mono .epr preset.")
    ffmpeg_executable = forms.CharField(required=False, label="FFmpeg executable", help_text="Exact qualified FFmpeg executable path.")
    ffmpeg_qualification_manifest = forms.CharField(required=False, label="FFmpeg qualification manifest", help_text="Private Adobe Media Encoder/FFmpeg comparison manifest path.")
    # Friendly aliases used by Station Settings. Legacy ftp/command fields
    # remain accepted and are populated together by the view.
    username = forms.CharField(required=False, label="Controller username")
    password = forms.CharField(required=False, label="Controller password", widget=forms.PasswordInput(render_value=False), help_text="Leave blank to retain the saved Keychain password.")

    def clean_schedule_path(self):
        path = self.cleaned_data["schedule_path"]
        if path and path != "/internal/schedule/schedule.bin":
            raise forms.ValidationError("Use the qualified /internal/schedule/schedule.bin path. Review and resave legacy settings.")
        return path

    def clean(self):
        data = super().clean()
        username = data.get("username") or data.get("ftp_username") or data.get("command_username") or ""
        data["username"] = username
        if data.get("password") and len(data["password"]) > 1024:
            self.add_error("password", "Password is too long.")
        return data


class DeviceForm(forms.ModelForm):
    class Meta:
        model = Device
        fields = ["name"]
        help_texts = {"name": "The exact playback or schedule-upload device name."}

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.station = station

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if self.station and Device.objects.filter(station=self.station, name=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError("A device with this name already exists on the active station.")
        return name


class ShowForm(forms.ModelForm):
    class Meta:
        model = Show
        fields = ["title", "description", "code", "show_type", "show_type_other", "primary_producer", "website", "youtube", "facebook", "instagram", "primary_delivery_method", "primary_delivery_other"]
        labels = {
            "code": "Show code", "youtube": "YouTube link",
            "facebook": "Facebook link", "instagram": "Instagram link",
            "primary_delivery_other": "Describe other delivery method", "primary_producer": "Primary producer",
            "show_type_other": "Describe other show type",
        }
        help_texts = {
            "code": "A short stable label used for local organization.",
            "primary_delivery_method": "A preference only; each actual delivery records its own method and provenance.",
            "show_type": "Optional controlled classification used by calendar filters.",
        }

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.station = station
        if station:
            self.fields["primary_producer"].queryset = Producer.objects.filter(station=station)

    def clean(self):
        data = super().clean()
        posted_station = self.data.get("station") if self.is_bound else None
        if posted_station and self.station and str(posted_station) != str(self.station.pk):
            raise forms.ValidationError("The submitted station does not match the active workspace.")
        if data.get("primary_delivery_method") == "other" and not data.get("primary_delivery_other", "").strip():
            self.add_error("primary_delivery_other", "Describe the other delivery method.")
        elif data.get("primary_delivery_method") != "other":
            data["primary_delivery_other"] = ""
        if data.get("show_type") == "other" and not data.get("show_type_other", "").strip():
            self.add_error("show_type_other", "Describe other show type.")
        elif data.get("show_type") != "other":
            data["show_type_other"] = ""
        return data


class ShowSlotDurationForm(forms.ModelForm):
    slot_duration_seconds = DurationField(label="Time slot length")

    class Meta:
        model = Show
        fields = ["slot_duration_seconds"]
        help_texts = {"slot_duration_seconds": "This length applies to the premiere and every replay for this show. Existing planned occurrences keep their recorded length."}


class ProducerForm(forms.ModelForm):
    class Meta:
        model = Producer
        fields = ["first_name", "last_name", "phone", "email", "external_membership_number", "notes"]
        labels = {"external_membership_number": "External membership number (optional)"}
        help_texts = {
            "phone": "Private contact metadata; it is not transmitted externally.",
            "email": "Private contact metadata; it is not transmitted externally.",
            "external_membership_number": "Reserved for possible future MyTurn association; no lookup or integration occurs.",
        }


class EpisodeForm(forms.ModelForm):
    runtime_seconds = DurationField(label="Episode runtime", required=False, show_seconds=True)

    class Meta:
        model = Episode
        fields = ["show", "title", "episode_number", "producer", "intended_air_order", "intended_premiere_date", "runtime_seconds"]
        labels = {
            "intended_air_order": "Planned episode order",
            "intended_premiere_date": "Planned premiere date",
        }
        help_texts = {
            "producer": "Choose the producer by name. The internal record ID is never used as their display name.",
            "intended_air_order": "Lower numbers air first; producer direction may override the usual FIFO order.",
        }
        widgets = {
            "intended_premiere_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        if station:
            self.fields["show"].queryset = Show.objects.filter(station=station)
            self.fields["producer"].queryset = Producer.objects.filter(station=station)
        initial = kwargs.get("initial") or {}
        if initial.get("show"):
            self.fields["show"].initial = initial["show"]
        if initial.get("producer"):
            self.fields["producer"].initial = initial["producer"]


class EpisodeMilestoneForm(forms.ModelForm):
    STAGE_HELP = {
        "received": "ChannelDex received the submission or delivery notice.",
        "downloaded": "The source file was copied into ChannelDex's working or storage workflow.",
        "encoded": "The required encoded rendition was produced and recorded.",
        "transferred": "The encoded file was transferred to the target playback system.",
        "scheduled": "The episode was placed in a recorded schedule revision; this is not proof of airing.",
    }

    class Meta:
        model = EpisodeWorkflowMilestone
        fields = ["stage", "completed_at", "actor", "provenance", "notes"]
        labels = {"completed_at": "Completed date and time"}
        help_texts = {
            "stage": "Received → Downloaded → Encoded → Transferred → Scheduled. Each completed stage remains in history.",
            "completed_at": "Interpreted in America/Detroit.",
            "provenance": "How this manual fact was confirmed.",
        }
        widgets = {"completed_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["completed_at"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["stage"].widget.attrs["title"] = " | ".join(
            f"{label}: {self.STAGE_HELP[value]}" for value, label in EpisodeWorkflowMilestone.STAGES
        )


class AssetForm(forms.ModelForm):
    runtime_seconds = DurationField(
        label="Asset duration",
        required=False,
        show_seconds=True,
        help_text="Optional. Record the exact hours, minutes, and seconds for this source or encoded asset.",
    )
    asset_id = forms.CharField(label="Asset ID", required=False, disabled=True)

    class Meta:
        model = MediaAsset
        fields = ["episode", "file_name", "kind", "version", "runtime_seconds", "local_path", "smb_reference"]
        labels = {
            "episode": "Episode (optional)",
            "file_name": "File name",
            "local_path": "Local file path (optional)",
            "smb_reference": "Source/storage reference",
        }
        widgets = {"asset_id": forms.TextInput(attrs={"readonly": True}), "label": forms.HiddenInput()}
        help_texts = {
            "episode": "Leave blank for a reusable station ID, PSA, filler item, or other non-episode asset.",
            "local_path": "A private reference to the file in its current location. Saving does not copy, inspect, or transfer it.",
            "smb_reference": "A private metadata reference only; ChannelDex does not mount, fetch, move, or rename the file.",
        }

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        if station:
            self.fields["episode"].queryset = Episode.objects.filter(show__station=station)
        self.fields["episode"].required = False
        initial = kwargs.get("initial") or {}
        if initial.get("episode"):
            self.fields["episode"].initial = initial["episode"]
        self.fields["asset_id"].required = False
        if self.instance and self.instance.pk:
            self.fields["asset_id"].initial = str(self.instance.asset_id)

    def clean(self):
        data = super().clean()
        filename = (data.get("file_name") or "").strip()
        if not filename:
            self.add_error("file_name", "Enter the file name for this asset.")
        data["file_name"] = filename
        return data


class DeliveryForm(forms.ModelForm):
    class Meta:
        model = Delivery
        fields = ["method", "other_method", "reference", "notified_at", "received_at", "notes", "episodes"]
        labels = {
            "other_method": "Describe other delivery method",
            "notified_at": "Delivery notice date and time",
            "received_at": "File received date and time",
            "episodes": "Linked episodes",
        }
        help_texts = {"reference": "Metadata only. ChannelDex does not fetch links, connect to accounts, or mount storage."}
        widgets = {
            "notified_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
            "received_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        }

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("notified_at", "received_at"):
            self.fields[name].input_formats = ["%Y-%m-%dT%H:%M"]
        if station:
            self.fields["episodes"].queryset = Episode.objects.filter(show__station=station)
        initial = kwargs.get("initial") or {}
        if initial.get("episode"):
            self.fields["episodes"].initial = [initial["episode"]]

    def clean(self):
        data = super().clean()
        if data.get("method") == "other" and not data.get("other_method", "").strip():
            self.add_error("other_method", "Describe the other delivery method.")
        elif data.get("method") != "other":
            data["other_method"] = ""
        return data


class SlotForm(forms.ModelForm):
    duration_seconds = DurationField(label="Time slot length")

    class Meta:
        model = RecurrenceSlot
        fields = ["show", "weekday", "start_time", "duration_seconds", "is_premiere", "active_from", "active_until"]
        labels = {"is_premiere": "Primary / new-episode premiere slot"}
        help_texts = {
            "start_time": "Local station time in America/Detroit. Type or step through hours and minutes.",
            "is_premiere": "Exactly one currently active slot per show should be the premiere slot; other slots replay that week's selected episode.",
            "active_from": "Advanced: optional effective date for future or seasonal changes.",
            "active_until": "Advanced: optional end date; leave blank for an ongoing slot.",
        }
        widgets = {
            "start_time": forms.TimeInput(attrs={"type": "time", "step": 60}, format="%H:%M"),
            "active_from": forms.DateInput(attrs={"type": "date"}),
            "active_until": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, station=None, show=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.station = station
        self.fields["start_time"].input_formats = ["%H:%M"]
        if station:
            self.instance.station = station
            self.fields["show"].queryset = Show.objects.filter(station=station)
        if show:
            self.fields["show"].initial = show
            self.fields["show"].disabled = True
            if show.slot_duration_seconds:
                self.fields["duration_seconds"].initial = show.slot_duration_seconds
                self.fields["duration_seconds"].disabled = True
                self.fields["duration_seconds"].help_text = "Inherited from the show's time slot length. Change it from the weekly-time manager."

    def clean(self):
        data = super().clean()
        posted_station = self.data.get("station") if self.is_bound else None
        if posted_station and self.station and str(posted_station) != str(self.station.pk):
            raise forms.ValidationError("The submitted station does not match the active workspace.")
        return data


class AssignmentForm(forms.ModelForm):
    class Meta:
        model = WeeklyEpisodeAssignment
        fields = ["show", "premiere_date", "episode"]
        labels = {"premiere_date": "Premiere date", "episode": "Episode for this premiere cycle"}
        help_texts = {
            "premiere_date": "Defaults to the next configured premiere. Replays after this premiere use the same episode until the following premiere.",
            "episode": "The next pending episode is suggested automatically. Choose an older episode explicitly, or leave blank only when no episode should run in this cycle.",
        }
        widgets = {"premiere_date": forms.DateInput(attrs={"type": "date"})}

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        # The model preserves nullable legacy premiere dates, but every new or
        # corrected owner-entered cycle needs a concrete date. Without this,
        # an empty date reaches database-only fields and can fail with a 500.
        self.fields["premiere_date"].required = True
        self.fields["show"].widget.attrs["data-cycle-show"] = "true"
        if station:
            self.fields["show"].queryset = Show.objects.filter(station=station, archived_at__isnull=True)
            self.fields["episode"].queryset = Episode.objects.filter(show__station=station, archived_at__isnull=True, show__archived_at__isnull=True)
    def clean(self):
        data = super().clean()
        show = data.get("show")
        premiere_date = data.get("premiere_date")
        episode = data.get("episode")
        if show and not premiere_date:
            self.add_error(
                "premiere_date",
                "Choose the premiere date. If no date is available, add one active premiere weekly time for this show first.",
            )
        if show and episode and episode.show_id != show.pk:
            self.add_error("episode", "Choose an episode from this show.")
        if show and premiere_date:
            self.instance.week_start = premiere_date - timedelta(days=premiere_date.weekday())
            self.instance.selection_type = (
                "none" if not episode else ("premiere" if episode.status == "pending" else "rerun")
            )
            active_slots = []
            for slot in show.slots.all():
                offset = (slot.weekday - premiere_date.weekday()) % 7
                slot_date = premiere_date + timedelta(days=offset)
                if (not slot.active_from or slot.active_from <= slot_date) and (
                    not slot.active_until or slot.active_until >= slot_date
                ):
                    active_slots.append(slot)
            if not active_slots:
                self.add_error("show", "This show has no active weekly times for that premiere cycle. Manage its weekly times first.")
            elif sum(slot.is_premiere for slot in active_slots) != 1:
                self.add_error("show", "This show must have exactly one active premiere slot for that date.")
        return data


class AssetPreparationForm(forms.ModelForm):
    class Meta:
        model = AssetPreparation
        fields = ["source_available", "source_available_at", "ame_preset", "ame_details", "encoded_at"]
        labels = {
            "source_available": "Source file available",
            "source_available_at": "Source available at",
            "ame_preset": "Adobe Media Encoder preset",
            "ame_details": "Encoding machine and output notes",
            "encoded_at": "Encoding completed at",
        }
        help_texts = {
            "source_available": "This belongs to the exact asset version and carries forward when that same asset is reused.",
            "ame_preset": "Record the standard preset name and version used for this encoded rendition.",
            "ame_details": "Optional machine, output, or exception notes; do not repeat schedule or playback-slot information here.",
            "encoded_at": "When this exact encoded rendition finished.",
        }
        widgets = {"source_available_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"), "encoded_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("source_available_at", "encoded_at"):
            self.fields[name].input_formats = ["%Y-%m-%dT%H:%M"]


class AssetTargetTransferForm(forms.ModelForm):
    class Meta:
        model = AssetTargetTransfer
        fields = ["device", "ftp_details", "library_registration", "transferred_at", "transferred_actor"]
        labels = {
            "ftp_details": "FTP transfer details",
            "library_registration": "WinLGX library registration",
            "transferred_at": "Transfer completed at",
            "transferred_actor": "Recorded by",
        }
        help_texts = {
            "device": "Choose the exact playback device that received this asset.",
            "ftp_details": "Record the FTP destination or transfer confirmation for this device.",
            "library_registration": "Record the WinLGX library name or identifier assigned after transfer.",
        }
        widgets = {"transferred_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")}

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        if station:
            self.fields["device"].queryset = Device.objects.filter(station=station).order_by("name")
        else:
            self.fields["device"].queryset = Device.objects.none()
        self.fields["transferred_at"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["device"].label_from_instance = lambda obj: obj.destination_label
        if not self.is_bound and self.fields["device"].queryset.count() == 1:
            self.initial["device"] = self.fields["device"].queryset.first()


class PreparationForm(AssetPreparationForm):
    """Deprecated import compatibility; canonical asset preparation only."""
    pass


class ProgrammingForm(forms.ModelForm):
    class Meta:
        model = OccurrenceProgramming
        fields = ["device", "slot_assignment", "note"]
        labels = {"slot_assignment": "WinLGX playback slot"}
        help_texts = {
            "device": "Choose the device programmed for this specific scheduled occurrence.",
            "slot_assignment": "Record the WinLGX slot or schedule position used for this occurrence; it does not carry forward to replays.",
        }

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["device"].queryset = Device.objects.filter(station=station).order_by("name") if station else Device.objects.none()
        self.fields["device"].label_from_instance = lambda obj: obj.destination_label
        if not self.is_bound and self.fields["device"].queryset.count() == 1:
            self.initial["device"] = self.fields["device"].queryset.first()


class UploadForm(forms.ModelForm):
    occurrences = forms.ModelMultipleChoiceField(queryset=Occurrence.objects.none(), required=False)

    class Meta:
        model = UploadedScheduleRevision
        fields = ["device", "external_reference", "state", "supersession_reason"]
        help_texts = {"external_reference": "Optional operator-entered label or reference for this exact upload."}

    def __init__(self, *args, station=None, **kwargs):
        super().__init__(*args, **kwargs)
        qs = Occurrence.objects.filter(station=station).order_by("starts_at") if station else Occurrence.objects.none()
        self.fields["occurrences"].queryset = qs
        self.fields["device"].queryset = Device.objects.filter(station=station).order_by("name") if station else Device.objects.none()
        self.fields["device"].label_from_instance = lambda obj: obj.destination_label
        if not self.is_bound and self.fields["device"].queryset.count() == 1:
            self.initial["device"] = self.fields["device"].queryset.first()


class AiringForm(forms.ModelForm):
    class Meta:
        model = AiringEvidence
        fields = ["status", "source", "aired_at", "notes", "supersedes"]
        labels = {"aired_at": "Aired date and time"}
        help_texts = {"source": "Identify the report, observation, or log that supports this evidence."}
        widgets = {"aired_at": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")}

    def __init__(self, *args, occurrence=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["aired_at"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["supersedes"].queryset = AiringEvidence.objects.filter(occurrence=occurrence) if occurrence else AiringEvidence.objects.none()
