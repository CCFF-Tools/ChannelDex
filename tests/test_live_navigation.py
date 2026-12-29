from django.templatetags.static import static
from django.test import TestCase
from django.urls import reverse

from pubtv.operations.models import (
    AiringEvidence, Device, Episode, MediaAsset, Occurrence, OccurrenceProgramming,
    Show, Station, UploadedScheduleRevision,
)


class LiveNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.station = Station.objects.create(name="PUB-TV")
        cls.show = Show.objects.create(station=cls.station, title="Civic events", code="civic")
        cls.episode = Episode.objects.create(show=cls.show, title="Meeting context", runtime_seconds=3600)

    def setUp(self):
        self.schedule_create = reverse("occurrence-create")
        self.data = {
            "item_type": "live", "label": "Town hall", "starts_at": "2030-01-12T18:30",
            "planned_duration_seconds_0": "0", "planned_duration_seconds_1": "15",
            "originating_station": self.station.pk,
        }

    def test_live_title_time_and_length_create_plan_without_media_or_delivery(self):
        page = self.client.get(self.schedule_create)
        self.assertContains(page, static("occurrence_form.js"))
        self.assertContains(page, "Optional associations and plan details")
        response = self.client.post(self.schedule_create, self.data)
        play = Occurrence.objects.get()
        workbench = reverse("occurrence-workbench", args=[play.pk])
        self.assertRedirects(response, workbench, fetch_redirect_response=False)
        self.assertEqual(play.item_type, "live")
        self.assertEqual(play.status, "planned")
        self.assertEqual(play.planned_duration_seconds, 900)
        self.assertIsNone(play.show_id)
        self.assertIsNone(play.episode_id)
        self.assertIsNone(play.asset_id)
        detail = self.client.get(workbench)
        self.assertContains(detail, "Live · no video required")
        self.assertContains(detail, "Live device programming")
        self.assertContains(detail, "No device programming slot recorded")
        self.assertContains(detail, "15 min")
        self.assertContains(detail, "Not covered by an active matching revision")
        self.assertNotContains(detail, "No media version selected")
        self.assertNotContains(detail, "4 of 6 preparation steps recorded")
        self.assertNotContains(detail, "Review for approval")
        self.assertNotContains(detail, "Schedule delivery")
        agenda = self.client.get(reverse("agenda"), {"date": "2030-01-12"})
        self.assertContains(agenda, "Live · no video required")
        self.assertNotContains(agenda, "4 of 6 preparation steps recorded")

        device = Device.objects.create(station=self.station, name="Synthetic destination")
        OccurrenceProgramming.objects.create(occurrence=play, device=device, slot_assignment="LIVE")
        detail = self.client.get(workbench)
        self.assertContains(detail, "Live · no video required")
        self.assertContains(detail, "slot LIVE")
        self.assertNotContains(detail, "No device programming slot recorded")
        self.assertContains(detail, "Not covered by an active matching revision")
        self.assertFalse(UploadedScheduleRevision.objects.exists())
        self.assertFalse(AiringEvidence.objects.exists())

    def test_live_title_is_required_and_rejects_video(self):
        empty = self.client.post(self.schedule_create, {**self.data, "label": " "})
        self.assertContains(empty, "Enter a title for this live event")
        self.assertContains(empty, "2030-01-12T18:30")
        self.assertContains(empty, '<details data-occurrence-details>')
        self.assertContains(empty, 'data-field-name="asset" hidden')
        asset = MediaAsset.objects.create(station=self.station, file_name="test.mp4", kind="source")
        with_media = self.client.post(self.schedule_create, {**self.data, "asset": asset.pk})
        self.assertContains(with_media, "Live items cannot have a media asset")
        self.assertContains(with_media, '<details data-occurrence-details open>')
        self.assertFalse(Occurrence.objects.exists())

    def test_live_edit_preserves_optional_associations_and_exception_metadata(self):
        associated = {"show": self.show.pk, "episode": self.episode.pk}
        self.client.post(self.schedule_create, {**self.data, **associated})
        play = Occurrence.objects.get()
        Occurrence.objects.filter(pk=play.pk).update(
            status="preempted", reason="Flood notice", is_exception=True, exception_reason="operator edit",
        )
        play.refresh_from_db()
        edit_url = reverse("occurrence-edit", args=[play.pk])
        form = self.client.get(edit_url)
        self.assertContains(form, "Optional associations and plan details")
        self.assertContains(form, '<details data-occurrence-details>')
        self.assertContains(form, self.episode.title)
        self.assertContains(form, "Flood notice")
        response = self.client.post(edit_url, {
            **self.data, **associated, "label": "Updated town hall", "expected_revision": play.revision,
            "reason": play.reason,
        })
        self.assertEqual(response.status_code, 302)
        play.refresh_from_db()
        self.assertEqual(play.label, "Updated town hall")
        self.assertEqual(play.show_id, self.show.pk)
        self.assertEqual(play.episode_id, self.episode.pk)
        self.assertIsNone(play.actual_runtime_seconds)
        self.assertFalse(play.over_slot)
        self.assertEqual(play.status, "preempted")
        self.assertEqual(play.reason, "Flood notice")
        self.assertTrue(play.is_exception)
        self.assertEqual(play.exception_reason, "operator edit")
        detail = self.client.get(reverse("occurrence-workbench", args=[play.pk]))
        self.assertContains(detail, "Related show and episode")
        self.assertContains(detail, self.episode.title)
        self.assertNotContains(detail, "Prepare or replace media")
        self.assertNotContains(detail, ">Add media</a>")
