from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import TestCase as DjangoTestCase
from django.utils import timezone

from pubtv.operations.active_station import SESSION_KEY
from pubtv.operations.connected_intake import (
    add_source_paths,
    create_draft,
    inspect_source,
    suggest_metadata,
)
from pubtv.operations.media_intake import safe_return_url
from pubtv.operations.models import (
    Device,
    Episode,
    MediaAsset,
    MediaBinding,
    MediaInspection,
    MediaIntakeDraft,
    MediaIntakeReview,
    Occurrence,
    PreparationBatch,
    PreparationJob,
    PublicationJob,
    RecurrenceSlot,
    SchedulePublicationBatch,
    Show,
    Station,
    UltraNexusTargetSettings,
    WeeklyEpisodeAssignment,
)


class ConnectedIntakeHelpersTests(TestCase):
    def test_filename_suggestion_is_editable_and_keeps_episode_number(self):
        result = suggest_metadata("Morning_Show_Episode_12.mxf")
        self.assertEqual(result["episode_number"], 12)
        self.assertIn("Morning Show", result["episode_title"])
        self.assertEqual(result["confidence"], "medium")

    def test_inspection_records_cheap_stable_file_facts_without_hashing_bytes(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "episode.mp4"
            path.write_bytes(b"test media")
            facts = inspect_source(str(path), probe_runner=lambda _path: '{"format":{"duration":"3.2"}}')
        self.assertEqual(facts["size"], 10)
        self.assertEqual(facts["runtime_seconds"], 4)
        self.assertEqual(len(facts["key"]), 64)
        self.assertNotIn("sha256", facts)

    def test_inspection_bounds_the_best_effort_probe(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "episode.mp4"
            path.write_bytes(b"test media")
            with patch("pubtv.operations.connected_intake.measured_runtime", return_value=None) as probe:
                inspect_source(str(path))
        probe.assert_called_once_with(path.resolve(), timeout_seconds=8)

    def test_safe_return_accepts_canonical_library_context(self):
        self.assertEqual(safe_return_url("/library/?q=id&view=reusable"),
                         "/library/?q=id&view=reusable")
        self.assertEqual(safe_return_url("https://outside.example/"), "/library/")


class ConnectedIntakeRequestTests(DjangoTestCase):
    def setUp(self):
        self.station = Station.objects.create(name="PUB-TV")
        self.other = Station.objects.create(name="GOV-TV")
        self.show = Show.objects.create(station=self.station, title="Morning", code="morning", slot_duration_seconds=1800)
        self.slot = RecurrenceSlot.objects.create(station=self.station, show=self.show, weekday=0,
                                                   start_time=time(7), duration_seconds=1800, is_premiere=True)
        session = self.client.session
        session[SESSION_KEY] = self.station.pk
        session.save()
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def source(self, name="Morning_Episode_1.mp4", content=b"media"):
        path = Path(self.directory.name) / name
        path.write_bytes(content)
        return path

    def inspect(self, path=None):
        path = path or self.source()
        response = self.client.post("/intake/", {"action": "inspect", "paths": str(path),
                                                  "originating_station": self.station.pk})
        self.assertEqual(response.status_code, 302)
        return MediaIntakeDraft.objects.get(station=self.station)

    def resolve(self, draft, **overrides):
        data = {"action": "resolve", "revision": draft.revision, "originating_station": self.station.pk,
                "kind_1": "episode", "show_id_1": self.show.pk, "episode_id_1": "new",
                "episode_title_1": "Morning One", "episode_number_1": "1",
                "encoding_mode_1": "needs_encoding", "target_id_1": "",
                "duplicate_action_1": "", "premiere_date_1": ""}
        data.update(overrides)
        return self.client.post(f"/intake/{draft.token}/", data)

    def confirm(self, draft, revision=None):
        return self.client.post(f"/intake/{draft.token}/", {"action": "confirm",
            "revision": draft.revision if revision is None else revision,
            "originating_station": self.station.pk})

    def test_landing_get_does_not_create_draft_and_multiline_post_does(self):
        self.assertEqual(self.client.get("/intake/").status_code, 200)
        self.assertFalse(MediaIntakeDraft.objects.exists())
        first, second = self.source("one.mp4"), self.source("two.mp4", b"two")
        response = self.client.post("/intake/", {"action": "inspect", "paths": f"{first}\n{second}"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(MediaIntakeDraft.objects.get().payload["rows"]), 2)

    def test_invalid_initial_path_redirects_to_same_durable_draft_and_can_be_corrected(self):
        missing = Path(self.directory.name) / "not-there.mp4"
        response = self.client.post(f"/intake/?show={self.show.pk}", {
            "action": "inspect", "paths": str(missing), "show": self.show.pk,
            "originating_station": self.station.pk,
        })
        self.assertEqual(response.status_code, 302)
        draft = MediaIntakeDraft.objects.get()
        self.assertEqual(response.url, f"/intake/{draft.token}/")
        self.assertEqual(draft.payload["pending_paths"], [str(missing)])
        self.assertEqual(draft.payload["intake_context"]["show"], self.show.pk)
        recovery = self.client.get(response.url)
        self.assertContains(recovery, str(missing))
        self.assertContains(recovery, "No such file or directory")
        self.assertContains(recovery, "Show context:")
        self.assertContains(recovery, self.show.title)

        corrected = self.source("corrected.mp4")
        corrected_response = self.client.post(response.url, {
            "action": "inspect", "revision": draft.revision, "paths": str(corrected),
            "originating_station": self.station.pk,
        })
        self.assertEqual(corrected_response.status_code, 302)
        self.assertEqual(corrected_response.url, response.url)
        draft.refresh_from_db()
        self.assertEqual(len(draft.payload["rows"]), 1)
        self.assertEqual(draft.payload["rows"][0]["file"]["path"], str(corrected.resolve()))
        self.assertEqual(draft.payload["pending_paths"], [])

        self.client.post(response.url, {"action": "inspect", "revision": draft.revision,
            "paths": str(corrected), "originating_station": self.station.pk})
        draft.refresh_from_db()
        self.assertEqual(len(draft.payload["rows"]), 1)
        self.assertEqual(MediaIntakeDraft.objects.count(), 1)

    def test_remove_changed_file_keeps_other_edits_and_requires_a_fresh_review(self):
        first, second = self.source("changed.mp4"), self.source("keep.mp4")
        draft = self.inspect(f"{first}\n{second}")
        url = f"/intake/{draft.token}/"
        first.write_bytes(b"new contents")
        changes = {"kind_2": "episode", "show_id_2": self.show.pk,
                   "episode_id_2": "new", "episode_title_2": "Keep my edits"}
        response = self.resolve(draft, **changes)
        self.assertContains(response, "Remove it from this draft", status_code=400)
        draft.refresh_from_db()
        data = {**changes, "remove_row": "1", "revision": draft.revision}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        draft.refresh_from_db()
        self.assertEqual(len(draft.payload["rows"]), 1)
        self.assertEqual(draft.payload["rows"][0]["metadata"]["episode_title"], "Keep my edits")
        self.assertEqual(self.client.post(url, {"action": "inspect", "revision": draft.revision,
                                               "paths": str(first)}).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.payload["rows"][1]["file"]["size"], len(b"new contents"))
        self.assertEqual(self.confirm(draft).status_code, 400)
        self.assertFalse(MediaAsset.objects.exists())

    def test_source_paths_are_saved_before_probe_interruption(self):
        draft, _created = create_draft(station=self.station)
        path = self.source("interrupt.mp4")
        with patch("pubtv.operations.connected_intake.inspect_source", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            add_source_paths(draft, [str(path)], intake_context={"show": self.show})
        draft.refresh_from_db()
        self.assertEqual(draft.payload["pending_paths"], [str(path)])
        self.assertEqual(draft.payload["intake_context"]["show"], self.show.pk)

    def test_canonical_existing_asset_link_preserves_context_through_inspection(self):
        target = Device.objects.create(station=self.station, name="Context target")
        UltraNexusTargetSettings.objects.create(target=target, is_current=True, host="controller")
        episode = Episode.objects.create(show=self.show, title="Linked episode")
        path = self.source("linked.mp4")
        asset = MediaAsset.objects.create(station=self.station, episode=episode, file_name=path.name,
            kind="encoded", version="v1", local_path=str(path))
        response = self.client.get(f"/intake/?asset={asset.pk}&target={target.pk}")
        self.assertContains(response, asset.local_path)
        self.assertContains(response, f'name="asset" value="{asset.pk}"')
        response = self.client.post("/intake/", {"action": "inspect", "paths": str(path),
            "asset": asset.pk, "target": target.pk, "originating_station": self.station.pk})
        self.assertEqual(response.status_code, 302)
        row = MediaIntakeDraft.objects.get().payload["rows"][0]
        self.assertEqual(row["metadata"]["episode_id"], episode.pk)
        self.assertEqual(row["metadata"]["target_id"], target.pk)
        self.assertEqual(row["duplicate_action"], "reuse")
        self.assertEqual(row["encoding_mode"], "already_encoded")

    @patch("pubtv.operations.premiere_planning.timezone.localdate", return_value=date(2026, 10, 18))
    def test_no_target_saves_catalog_and_exact_premiere_plan(self, localdate):
        draft = self.inspect()
        response = self.resolve(draft, plan_1="on", premiere_date_1="2026-10-19")
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        review = self.client.get(f"/intake/{draft.token}/")
        self.assertContains(review, "2026-10-19 at 07:00")
        self.assertContains(review, "No preparation or transfer will start")
        response = self.confirm(draft)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Episode.objects.get().title, "Morning One")
        self.assertEqual(MediaAsset.objects.get().local_path, str((Path(self.directory.name) / "Morning_Episode_1.mp4").resolve()))
        self.assertTrue(WeeklyEpisodeAssignment.objects.filter(premiere_date="2026-10-19").exists())
        self.assertFalse(PreparationBatch.objects.exists())
        draft.refresh_from_db()
        self.assertTrue(draft.payload["results"][0]["preparation_blocked"])
        self.assertEqual(Occurrence.objects.get().asset, MediaAsset.objects.get())
        self.assertFalse(SchedulePublicationBatch.objects.exists())

    def _next_monday(self):
        today = timezone.localdate()
        return today + timedelta(days=7 - today.weekday())

    def _review_scheduled_file(self):
        target = Device.objects.create(station=self.station, name="Studio")
        UltraNexusTargetSettings.objects.create(target=target, is_current=True, host="studio.test")
        self.slot.weekday = 2
        self.slot.save()
        RecurrenceSlot.objects.create(station=self.station, show=self.show, weekday=0,
                                     start_time=time(7), duration_seconds=1800)
        draft = self.inspect()
        first = self._next_monday() + timedelta(days=2)
        page = self.client.get(f"/intake/{draft.token}/")
        self.assertContains(page, "Show suggested from the filename")
        self.assertContains(page, 'value="new" selected')
        self.assertContains(page, 'value="Episode 1"')
        self.assertContains(page, 'name="schedule_1"')
        self.assertNotContains(page, "data-plan-toggle")
        self.assertEqual(self.resolve(draft, schedule_1=str(first), target_id_1=target.pk).status_code, 302)
        draft.refresh_from_db()
        review = self.client.get(f"/intake/{draft.token}/")
        self.assertContains(review, "Scheduled showings using Morning_Episode_1.mp4")
        self.assertContains(review, "Save, schedule and start preparation")
        self.assertContains(review, str(first + timedelta(days=5)))
        self.assertFalse(SchedulePublicationBatch.objects.exists())
        return draft, first, target

    def test_save_opens_exact_schedule_review_and_work_resumes_it_after_preparation(self):
        draft, first, target = self._review_scheduled_file()
        response = self.confirm(draft)
        batch = SchedulePublicationBatch.objects.get()
        resume = f"/schedule/publish/?batch={batch.pk}"
        self.assertRedirects(response, resume, fetch_redirect_response=False)
        self.assertRedirects(self.confirm(draft), resume, fetch_redirect_response=False)
        self.assertEqual(SchedulePublicationBatch.objects.count(), 1)
        self.assertEqual(PreparationJob.objects.count(), 1)
        self.assertEqual(batch.approval_2_status, "pending")
        self.assertFalse(PublicationJob.objects.exists())
        self.assertFalse(batch.delivery_operations.exists())
        asset = MediaAsset.objects.get()
        self.assertEqual(list(Occurrence.objects.order_by("starts_at").values_list("schedule_role", "asset_id")),
                         [("premiere", asset.pk), ("replay", asset.pk)])
        self.assertEqual(batch.occurrence_selections.count(), 2)
        item = PreparationBatch.objects.get().items.get()
        self.assertEqual(batch.cycle_selections.get().preparation_item, item)
        focused = self.client.get(resume)
        self.assertContains(focused, "Preparation is in progress")
        self.assertContains(focused, 'data-waiting-for="video"')
        self.assertNotContains(focused, "Choose changes to review")
        self.assertNotContains(focused, "Approve reviewed changes")
        pending = self.client.get(f"/media/status/?review={batch.pk}").json()
        self.assertFalse(pending["review_ready"])
        self.assertContains(focused, f'data-waiting-key="{pending["review_waiting_key"]}"')
        week = self.client.get("/schedule/", {"date": first + timedelta(days=5), "view": "schedule"})
        self.assertContains(week, resume)
        work = self.client.get("/work/")
        self.assertContains(work, "Preparing Morning_Episode_1.mp4")
        self.assertContains(work, resume, count=1)
        self.assertNotContains(work, "Review delivery for Morning")
        self.assertNotContains(work, "Add media for Morning")
        item.execution_status = "failed"
        item.blocker = "Source moved"
        item.save()
        failed = self.client.get(f"/media/status/?review={batch.pk}").json()
        self.assertNotEqual(failed["review_waiting_key"], pending["review_waiting_key"])
        self.assertContains(self.client.get(resume), "Check preparation")
        work = self.client.get("/work/")
        self.assertContains(work, "Source moved")
        job_url = f"/media/preparation/?batch={item.batch_id}#item-{item.pk}"
        self.assertContains(self.client.get(job_url), resume)
        pages = [f"/schedule/?date={first}&view=schedule", f"/schedule/review/?date={first}&target={target.pk}",
                 f"/schedule/?mode=agenda&date={first}", f"/schedule/?mode=day&date={first}",
                 f"/episodes/{asset.episode_id}/", f"/occurrences/{Occurrence.objects.first().pk}/", resume]
        for url in pages:
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertContains(page, "Preparation failed")
                self.assertContains(page, "Source moved")
                self.assertContains(page, job_url)
                self.assertNotContains(page, "Choose a video for this episode and its repeats")
        self.assertNotContains(self.client.get(resume), "Approve reviewed changes")
        self.assertContains(work, f'/media/preparation/?batch={item.batch_id}#item-{item.pk}')
        self.assertNotContains(work, "Review delivery for Morning")
        inspection = MediaInspection.objects.create(asset=asset, target=target, file_size=5,
            local_path="test.mpg", media_hash="a" * 64, status="passed")
        MediaBinding.objects.create(asset=asset, target=target, binding_type="encoded",
            verification_basis="locally_verified", local_inspection=inspection, external_reference="test.mpg")
        item.execution_status = "ready"
        item.save()
        self.assertTrue(self.client.get(f"/media/status/?review={batch.pk}").json()["review_ready"])
        work = self.client.get("/work/")
        self.assertContains(work, "Schedule review · Studio", count=1)
        self.assertContains(work, resume, count=1)
        self.assertNotContains(work, "Review preparation for")
        play = Occurrence.objects.order_by("starts_at").last()
        self.assertContains(self.client.get(f"/occurrences/{play.pk}/"), resume)
        play.label = "Revised"
        play.save()
        self.assertNotContains(self.client.get("/work/"), resume)
        self.assertNotContains(self.client.get("/schedule/", {"date": first}), resume)

    def test_changed_destination_requires_new_review_without_partial_writes(self):
        draft, _first, target = self._review_scheduled_file()
        target.ultranexus_settings.update(host="different.test")
        self.assertContains(self.confirm(draft), "playback destination changed", status_code=400)
        self.assertFalse(Occurrence.objects.exists())
        self.assertFalse(PreparationJob.objects.exists())
        self.assertFalse(SchedulePublicationBatch.objects.exists())

    def test_cancelled_or_removed_preparation_offers_same_video_instead_of_dead_job(self):
        draft, _first, target = self._review_scheduled_file()
        url = self.confirm(draft).url
        prep = PreparationBatch.objects.get()
        item = prep.items.get()
        for hidden in (False, True):
            prep.status = "cancelled"
            prep.removed_from_list = hidden
            prep.save()
            response = self.client.get(url)
            self.assertContains(response, f'/intake/?asset={item.asset_id}&amp;target={target.pk}')
            self.assertNotContains(response, "View media job")
            self.assertEqual(Occurrence.objects.filter(asset=item.asset).count(), 2)
            self.assertEqual(SchedulePublicationBatch.objects.get().approval_2_status, "pending")

    def test_repeated_video_has_one_preparation_action_with_earliest_deadline(self):
        draft, first, _target = self._review_scheduled_file()
        url = self.confirm(draft).url
        prep = PreparationBatch.objects.get()
        prep.status = "cancelled"
        prep.save()
        prep.items.update(approval_1_status="stale", execution_status="failed", blocker="Old failure")
        premiere = Occurrence.objects.order_by("starts_at").first()
        Occurrence.objects.create(station=self.station, show=self.show, episode=premiere.episode,
            asset=premiere.asset, item_type="episode", starts_at=premiere.starts_at - timedelta(days=1),
            planned_duration_seconds=1800)
        work = self.client.get("/work/")
        self.assertContains(work, "Prepare media for Morning", count=1)
        self.assertContains(work, url, count=1)
        card, = [item for item in work.context["action_items"] if item["key"].startswith("preparation:")]
        self.assertEqual(card["url"], f"/intake/?asset={premiere.asset_id}&target={prep.target_id}")
        self.assertNotContains(work, "Old failure")
        self.assertTrue(card["needed_at"].startswith(str(first - timedelta(days=1))))

    def test_mixed_intake_rechecks_reusable_destination_before_any_writes(self):
        video = Device.objects.create(station=self.station, name="Episodes")
        station_ids = Device.objects.create(station=self.station, name="IDs")
        for target in (video, station_ids):
            UltraNexusTargetSettings.objects.create(target=target, is_current=True, host="studio.test")
        draft = self.inspect(f"{self.source()}\n{self.source('id.mp4')}")
        response = self.resolve(draft, target_id_1=video.pk, kind_2="reusable", target_id_2=station_ids.pk,
                                asset_name_2="Station ID", encoding_mode_2="already_encoded")
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        station_ids.ultranexus_settings.update(host="other.test")
        self.assertContains(self.confirm(draft), "playback destination changed", status_code=400)
        self.assertFalse(MediaAsset.objects.exists())
        self.assertFalse(PreparationJob.objects.exists())

    def test_reusable_only_intake_rejects_changed_device(self):
        target = Device.objects.create(station=self.station, name="IDs")
        settings = UltraNexusTargetSettings.objects.create(target=target, is_current=True, host="studio.test")
        draft = self.inspect(self.source("id.mp4"))
        self.assertEqual(self.resolve(draft, kind_1="reusable", target_id_1=target.pk,
                                      asset_name_1="Station ID").status_code, 302)
        draft.refresh_from_db()
        settings.is_current = False
        settings.save()
        self.assertContains(self.confirm(draft), "playback destination changed", status_code=400)
        self.assertFalse(MediaAsset.objects.exists())
        self.assertFalse(PreparationJob.objects.exists())

    def test_bulk_intake_separates_successive_weeks_and_ignores_unscheduled_files(self):
        target = Device.objects.create(station=self.station, name="Studio")
        UltraNexusTargetSettings.objects.create(target=target, is_current=True, host="studio.test")
        files = [self.source(f"Morning_Episode_{n}.mp4") for n in (1, 2, 3)]
        draft = self.inspect("\n".join(map(str, files)))
        first = self._next_monday()
        data = {}
        for i, day in enumerate([first, None, first + timedelta(days=7)], 1):
            for key, value in {"show_id": self.show.pk, "episode_id": "new", "episode_title": f"Part {i}",
                               "target_id": target.pk, "schedule": day or ""}.items():
                data[f"{key}_{i}"] = value
        self.assertEqual(self.resolve(draft, **data).status_code, 302)
        draft.refresh_from_db()
        result = self.confirm(draft)
        self.assertEqual(result.status_code, 302)
        self.assertContains(self.client.get(result.url), "Review for approval", count=2)
        self.assertEqual(SchedulePublicationBatch.objects.count(), 2)
        self.assertEqual(len(draft.payload["review_groups"]), 2)
        self.assertEqual(MediaAsset.objects.count(), 3)
        self.assertEqual(list(Occurrence.objects.order_by("starts_at").values_list(
            "episode__title", "asset__file_name")), [("Part 1", files[0].name), ("Part 3", files[2].name)])

    def test_ambiguous_filename_never_assigns_a_show(self):
        Show.objects.create(station=self.station, title="Morning Report", code="report")
        row = self.inspect(self.source("Morning_Report_Episode_3.mp4")).payload["rows"][0]
        self.assertIsNone(row["metadata"]["show_id"])

    def test_configured_target_stages_review_then_queues_real_job(self):
        target = Device.objects.create(station=self.station, name="Controller")
        UltraNexusTargetSettings.objects.create(target=target, is_current=True, host="controller")
        draft = self.inspect()
        response = self.resolve(draft, target_id_1=target.pk, encoding_mode_1="already_encoded")
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.payload["step"], "device_review")
        review = MediaIntakeReview.objects.get()
        self.assertEqual(review.payload["connected_draft_token"], str(draft.token))
        response = self.confirm(draft)
        self.assertEqual(response.status_code, 302)
        batch = PreparationBatch.objects.get()
        self.assertEqual(batch.status, "approved")
        self.assertFalse(batch.items.get().encode_before_transfer)
        self.assertTrue(PreparationJob.objects.filter(batch=batch, status="queued").exists())

    def test_reusable_without_file_is_a_normal_catalog_only_path(self):
        response = self.client.post("/intake/", {"action": "add_reusable",
            "originating_station": self.station.pk})
        draft = MediaIntakeDraft.objects.get()
        self.assertEqual(response.status_code, 302)
        response = self.client.post(f"/intake/{draft.token}/", {"action": "resolve",
            "revision": draft.revision, "originating_station": self.station.pk,
            "kind_1": "reusable", "asset_name_1": "Station ID", "target_id_1": ""})
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(self.confirm(draft).status_code, 302)
        asset = MediaAsset.objects.get()
        self.assertIsNone(asset.episode)
        self.assertEqual(asset.file_name, "Station ID")
        self.assertEqual(asset.local_path, "")

    def test_reusable_file_can_enter_the_same_real_preparation_queue(self):
        target = Device.objects.create(station=self.station, name="Reusable target")
        UltraNexusTargetSettings.objects.create(target=target, is_current=True, host="controller")
        draft = self.inspect(self.source("station-id.mp4"))
        response = self.client.post(f"/intake/{draft.token}/", {"action": "resolve",
            "revision": draft.revision, "originating_station": self.station.pk,
            "kind_1": "reusable", "asset_name_1": "Station ID", "target_id_1": target.pk,
            "encoding_mode_1": "already_encoded"})
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db(); self.assertEqual(self.confirm(draft).status_code, 302)
        asset = MediaAsset.objects.get()
        self.assertIsNone(asset.episode)
        batch = PreparationBatch.objects.get()
        self.assertEqual(batch.items.get().asset, asset)
        self.assertTrue(PreparationJob.objects.filter(batch=batch, status="queued").exists())

    def test_duplicate_requires_explicit_choice_and_corrected_version_preserves_prior(self):
        path = self.source("correction.mp4")
        target = Device.objects.create(station=self.station, name="Correction target")
        UltraNexusTargetSettings.objects.create(target=target, is_current=True, host="controller")
        episode = Episode.objects.create(show=self.show, title="Existing")
        old = MediaAsset.objects.create(station=self.station, episode=episode, file_name=path.name,
                                        kind="source", version="v1", local_path=str(path))
        future = Occurrence.objects.create(station=self.station, show=self.show, episode=episode,
            item_type="episode", label=self.show.title,
            starts_at=timezone.localtime().replace(microsecond=0) + timedelta(days=7), planned_duration_seconds=1800)
        draft = self.inspect(path)
        matched = draft.payload["rows"][0]
        self.assertEqual(matched["metadata"]["show_id"], self.show.pk)
        self.assertEqual(matched["metadata"]["episode_id"], episode.pk)
        self.assertEqual(matched["matched_media"]["asset_id"], old.pk)
        response = self.resolve(draft, episode_id_1=episode.pk, episode_title_1=episode.title)
        self.assertEqual(response.status_code, 400)
        draft.refresh_from_db()
        response = self.resolve(draft, episode_id_1=episode.pk, episode_title_1=episode.title,
                                duplicate_action_1="new_version", target_id_1=target.pk)
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        preview = self.client.get(f"/intake/{draft.token}/")
        self.assertContains(preview, "Future plays affected by a corrected version")
        self.assertContains(preview, future.starts_at.isoformat())
        self.assertContains(preview, f"/occurrences/{future.pk}/")
        self.assertEqual(self.confirm(draft).status_code, 302)
        self.assertTrue(MediaAsset.objects.filter(pk=old.pk).exists())
        self.assertEqual(list(MediaAsset.objects.filter(episode=episode).values_list("version", flat=True)), ["v1", "v2"])
        draft.refresh_from_db()
        self.assertIn(future.pk, draft.payload["results"][0]["republication_occurrence_ids"])
        complete = self.client.get(f"/intake/{draft.token}/")
        self.assertContains(complete, f"/occurrences/{future.pk}/")
        self.assertContains(complete, "prepare this version first")

    def test_episode_match_and_repeated_file_require_explicit_existing_record(self):
        path = self.source("already-known.mp4")
        episode = Episode.objects.create(show=self.show, title="Known episode")
        MediaAsset.objects.create(station=self.station, episode=episode, file_name=path.name,
                                  kind="source", version="v1", local_path=str(path))
        draft = self.inspect(path)
        review = self.client.get(f"/intake/{draft.token}/")
        self.assertContains(review, "Existing media found")
        self.assertContains(review, "Morning · Known episode · v1")
        self.assertContains(review, 'name="duplicate_action_1" required value="reuse"')
        self.assertContains(review, 'name="duplicate_action_1" required value="new_version"')
        self.assertNotContains(review, 'name="episode_number_1"')
        self.assertNotContains(review, 'Create a new episode')
        repeated_as_new = self.resolve(draft, episode_id_1="new", episode_title_1="Accidental duplicate")
        self.assertEqual(repeated_as_new.status_code, 400)
        self.assertContains(repeated_as_new, "Choose that detected episode", status_code=400)
        self.assertEqual(Episode.objects.count(), 1)

        draft.refresh_from_db()
        reuse = self.resolve(draft, episode_id_1=episode.pk, episode_title_1=episode.title,
                             duplicate_action_1="reuse")
        self.assertEqual(reuse.status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(self.confirm(draft).status_code, 302)
        self.assertEqual(Episode.objects.count(), 1)
        self.assertEqual(MediaAsset.objects.count(), 1)
        draft.refresh_from_db()
        self.assertEqual(draft.payload["results"][0]["republication_occurrence_ids"], [])
        complete = self.client.get(f"/intake/{draft.token}/")
        self.assertContains(complete, "Existing media reused")
        self.assertNotContains(complete, "Replacement follow-up")
        self.assertContains(complete, "Add more media")

    @patch("pubtv.operations.premiere_planning.timezone.localdate", return_value=date(2026, 10, 18))
    def test_premiere_choices_follow_show_slots_and_recover_from_occupied_cycle(self, localdate):
        occupied_episode = Episode.objects.create(show=self.show, title="Already planned")
        WeeklyEpisodeAssignment.objects.create(show=self.show, week_start=date(2026, 10, 19),
            premiere_date=date(2026, 10, 19), episode=occupied_episode, selection_type="premiere")
        draft = self.inspect(self.source("candidate-choice.mp4"))
        payload = draft.payload
        payload["rows"][0]["metadata"]["show_id"] = self.show.pk
        draft.save(update_fields=["payload"])
        page = self.client.get(f"/intake/{draft.token}/")
        self.assertContains(page, 'value="2026-10-19" disabled')
        self.assertContains(page, "Monday, October 19, 2026 at 7:00 AM · Already assigned")
        self.assertContains(page, "Monday, October 26, 2026 at 7:00 AM · Available")
        self.assertContains(page, "repeat slots until the next premiere")
        self.assertNotContains(page, 'name="duplicate_action_1"')
        self.assertEqual(self.resolve(draft, plan_1="on", premiere_date_1="2026-10-19").status_code, 400)
        draft.refresh_from_db()
        invalid = self.resolve(draft, plan_1="on", premiere_date_1="2026-10-20")
        self.assertContains(invalid, "Choose a date shown", status_code=400)
        self.assertContains(invalid, f'value="{self.show.pk}" selected', status_code=400)
        draft.refresh_from_db()

        response = self.resolve(draft, plan_1="on", premiere_date_1="2026-10-26")
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(self.confirm(draft).status_code, 302)
        self.assertEqual(Episode.objects.exclude(pk=occupied_episode.pk).count(), 1)
        self.assertEqual(MediaAsset.objects.count(), 1)
        self.assertEqual(WeeklyEpisodeAssignment.objects.filter(premiere_date="2026-10-26").count(), 1)

    @patch("pubtv.operations.premiere_planning.timezone.localdate", return_value=date(2026, 10, 18))
    def test_catalog_only_plan_rechecks_reviewed_showing_times(self, localdate):
        draft = self.inspect()
        self.assertEqual(self.resolve(draft, plan_1="on", premiere_date_1="2026-10-19").status_code, 302)
        draft.refresh_from_db()
        self.slot.start_time = time(8)
        self.slot.save()
        self.assertContains(self.confirm(draft), "schedule changed", status_code=400)
        self.assertFalse(WeeklyEpisodeAssignment.objects.exists())
        self.assertFalse(MediaAsset.objects.exists())

    def test_reusable_match_can_be_reused_without_episode_fields(self):
        path = self.source("ID.mp4")
        original = MediaAsset.objects.create(station=self.station, file_name="Station ID",
            kind="encoded", version="v1", local_path=str(path))
        draft = self.inspect(path)
        review = self.client.get(f"/intake/{draft.token}/")
        self.assertNotContains(review, "data-episode-select")
        self.assertContains(review, "Station ID · v1")
        saved = self.resolve(draft, kind_1="reusable", asset_name_1="Station ID",
                             duplicate_action_1="reuse")
        self.assertEqual(saved.status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(self.confirm(draft).status_code, 302)
        self.assertEqual(MediaAsset.objects.get().pk, original.pk)
        self.assertFalse(Episode.objects.exists())

    def test_corrected_reusable_file_keeps_the_previous_version(self):
        path = self.source("ID.mp4")
        original = MediaAsset.objects.create(station=self.station, file_name="Station ID",
            kind="encoded", version="v1", local_path=str(path))
        draft = self.inspect(path)
        self.assertEqual(self.resolve(draft, kind_1="reusable", asset_name_1="Station ID",
                                     duplicate_action_1="new_version").status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(self.confirm(draft).status_code, 302)
        original.refresh_from_db()
        self.assertEqual(original.version, "v1")
        self.assertEqual(MediaAsset.objects.exclude(pk=original.pk).get().version, "v2")

    def test_show_without_premiere_slot_has_clear_recovery(self):
        no_slot_show = Show.objects.create(station=self.station, title="No slot", code="no-slot",
                                           slot_duration_seconds=1800)
        draft = self.inspect(self.source("no-slot.mp4"))
        payload = draft.payload
        payload["rows"][0]["metadata"]["show_id"] = no_slot_show.pk
        draft.payload = payload
        draft.save(update_fields=["payload", "updated_at"])
        page = self.client.get(f"/intake/{draft.token}/")
        self.assertContains(page, "No premiere dates configured")
        response = self.resolve(draft, show_id_1=no_slot_show.pk, plan_1="on",
                                premiere_date_1="2026-10-20")
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "has no active premiere dates", status_code=400)

    def test_stale_confirmation_and_cross_station_resume_are_rejected(self):
        draft = self.inspect(); self.assertEqual(self.resolve(draft).status_code, 302)
        draft.refresh_from_db()
        stale = draft.revision - 1
        response = self.confirm(draft, revision=stale)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Episode.objects.exists())
        session = self.client.session; session[SESSION_KEY] = self.other.pk; session.save()
        self.assertEqual(self.client.get(f"/intake/{draft.token}/").status_code, 404)

    def test_stale_metadata_post_cannot_overwrite_newer_draft_payload(self):
        draft = self.inspect()
        stale_revision = draft.revision
        payload = draft.payload
        payload["newer_tab_marker"] = "keep"
        draft.payload = payload; draft.revision += 1
        draft.save(update_fields=["payload", "revision", "updated_at"])
        response = self.resolve(draft, revision=stale_revision, episode_title_1="Stale overwrite")
        self.assertEqual(response.status_code, 400)
        draft.refresh_from_db()
        self.assertEqual(draft.payload["newer_tab_marker"], "keep")
        self.assertNotEqual(draft.payload["rows"][0].get("metadata", {}).get("episode_title"), "Stale overwrite")

    def test_archived_episode_is_excluded_and_cannot_confirm_from_old_review(self):
        episode = Episode.objects.create(show=self.show, title="Archive after review")
        draft = self.inspect(self.source("archive.mp4"))
        self.assertEqual(self.resolve(draft, episode_id_1=episode.pk,
                                     episode_title_1=episode.title).status_code, 302)
        draft.refresh_from_db()
        episode.archived_at = datetime.now(tz=ZoneInfo("America/Detroit"))
        episode.save(update_fields=["archived_at"])
        response = self.confirm(draft)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "archived or moved", status_code=400)
        self.assertFalse(MediaAsset.objects.exists())

    def test_occurrence_workbench_uses_normal_review_actions_and_keeps_manual_evidence_in_admin(self):
        episode = Episode.objects.create(show=self.show, title="Workbench episode")
        occurrence = Occurrence.objects.create(station=self.station, show=self.show, episode=episode,
            item_type="episode", label=self.show.title,
            starts_at=datetime(2026, 11, 9, 7, tzinfo=ZoneInfo("America/Detroit")),
            planned_duration_seconds=1800)
        response = self.client.get(f"/occurrences/{occurrence.pk}/")
        self.assertContains(response, f"/intake/?show={self.show.pk}&amp;episode={episode.pk}")
        self.assertContains(response, "Review for approval")
        self.assertContains(response, f"&amp;play={occurrence.pk}")
        self.assertContains(response, "Change play")
        self.assertContains(response, "Open episode")
        self.assertContains(response, "Administration: manual evidence and historical records")
        content = response.content.decode()
        self.assertLess(
            content.index("Administration: manual evidence and historical records"),
            content.index("Record device programming"),
        )

    def test_reusable_library_has_relink_review_and_canonical_intake_action(self):
        path = self.source("reusable.mp4")
        asset = MediaAsset.objects.create(station=self.station, file_name=path.name,
            kind="source", version="v1", local_path=str(path))
        response = self.client.get("/library/?view=reusable")
        self.assertContains(response, f'action="/media/assets/{asset.pk}/relink/"')
        self.assertContains(response, f'href="/intake/?asset={asset.pk}"')
        self.assertContains(response, "This file hasn’t been verified yet")
        asset.content_identity = "a" * 64
        asset.save(update_fields=["content_identity"])
        self.assertContains(self.client.get("/library/?view=reusable"), "Matching bytes retain this reusable version")


class FirstShowSetupTests(DjangoTestCase):
    def setUp(self):
        self.station = Station.objects.create(name="PUB-TV")
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / "Harbor_Episode_1.mp4"
        self.source.write_bytes(b"first")
        self.payload = {"kind_1": "episode", "episode_id_1": "new", "episode_title_1": "Harbor Lights",
                        "episode_number_1": "7", "originating_station": self.station.pk}

    def start(self, paths=None, **kwargs):
        response = self.client.post("/intake/", {"paths": paths or str(self.source), **kwargs})
        self.url = response.url
        self.draft = MediaIntakeDraft.objects.get()

    def submit(self, **changes):
        response = self.client.post(self.url, {**self.payload, "revision": self.draft.revision, **changes})
        self.draft.refresh_from_db()
        return response

    @patch("pubtv.operations.premiere_planning.timezone.localdate", return_value=date(2029, 12, 31))
    def test_new_show_first_showing_and_repeat_without_a_device(self, _today):
        self.start()
        self.assertContains(self.client.get(self.url), "Create and select show")
        self.assertEqual(self.submit(setup="show:1", **{"show-1-title": "Harbor Hour", "show-1-code": "Harbor"}).status_code, 302)
        show = Show.objects.get()
        self.assertEqual(self.draft.payload["rows"][0]["metadata"]["show_id"], show.pk)
        self.payload["show_id_1"] = show.pk
        times = {"time-1-start": "19:00", "time-1-weekday": "2", "time-1-minutes": "30"}
        self.assertEqual(self.submit(setup="premiere:1", **times).status_code, 302)
        self.assertContains(self.client.get(self.url), "Wednesday, January 2, 2030")
        self.payload["schedule_1"] = "2030-01-02"
        self.assertEqual(self.submit(setup="repeat:1", **{"time-1-weekday": "4", "time-1-start": "09:00"}).status_code, 302)
        self.assertFalse(Occurrence.objects.exists())
        self.assertEqual(self.submit(action="resolve").status_code, 302)
        page = self.client.get(self.url)
        self.assertContains(page, "Harbor Lights")
        self.assertContains(page, "2030-01-04")
        self.assertEqual(self.submit(action="confirm").status_code, 302)
        self.assertEqual(Episode.objects.get().episode_number, 7)
        self.assertEqual(Occurrence.objects.filter(asset__isnull=False).count(), 2)
        self.assertFalse(PreparationJob.objects.exists())
        self.assertContains(self.client.get("/history/?tab=audit"), "Harbor")

    def test_returning_show_starts_a_new_premiere_after_expired_times(self):
        today = timezone.localdate()
        show = Show.objects.create(station=self.station, title="Returning", code="R", slot_duration_seconds=1800)
        old = RecurrenceSlot.objects.create(station=self.station, show=show, weekday=2, start_time=time(19),
            duration_seconds=1800, is_premiere=True, active_until=today - timedelta(days=1))
        episode = Episode.objects.create(show=show, title="Returning pilot")
        MediaAsset.objects.create(station=self.station, episode=episode, file_name="Pilot.mp4", kind="source",
                                  version="v1", local_path=str(self.source.with_name("Pilot.mp4")))
        setup_url = f"/slots/new/?show={show.pk}&episode={episode.pk}"
        self.assertContains(self.client.get("/work/"), setup_url.replace("&", "&amp;"))
        self.assertContains(self.client.get(f"/episodes/{episode.pk}/"), setup_url.replace("&", "&amp;"))
        form = self.client.get(setup_url).context["form"]
        self.assertTrue(form["is_premiere"].value())
        self.assertEqual(form["active_from"].value(), today)
        self.start(show=show.pk)
        self.payload["show_id_1"] = show.pk
        response = self.submit(setup="premiere:1", **{"time-1-start": "19:00", "time-1-weekday": "2"})
        self.assertEqual(response.status_code, 302)
        old.refresh_from_db()
        self.assertEqual(old.active_until, today - timedelta(days=1))
        new = show.slots.exclude(pk=old.pk).get()
        self.assertTrue(new.is_premiere)
        self.assertEqual(new.active_from, today)
        self.assertContains(self.client.get(self.url), "Add a weekly repeat")
        self.assertNotContains(self.client.get("/work/"), setup_url.replace("&", "&amp;"))

    def test_cancel_validation_stale_row_and_device_return_keep_edits(self):
        second = self.source.with_name("another.mp4")
        second.write_bytes(b"second")
        self.start(f"{self.source}\n{second}")
        self.payload.update(kind_2="episode", episode_id_2="new", episode_title_2="Second edited")
        previous = self.draft.revision
        self.assertEqual(self.submit(setup="show:2", **{"show-2-code": "Bad code"}).status_code, 400)
        self.assertEqual(self.submit(setup="cancel:2").status_code, 302)
        latest = self.draft.payload
        for overrides in ({"setup": "show:1", "revision": previous}, {"setup": "premiere:3"}):
            self.assertEqual(self.submit(**overrides).status_code, 400)
            self.assertEqual(self.draft.payload, latest)
        self.assertEqual([row["metadata"]["episode_title"] for row in latest["rows"]], ["Harbor Lights", "Second edited"])
        self.assertFalse(Show.objects.exists())
        response = self.submit(setup="destination:2")
        self.assertContains(self.client.get(response.url), f"{self.url}#file-2")
        self.assertEqual(self.submit(setup="resume:1").url, "/work/")
        changed = self.client.get(response.url)
        self.assertContains(changed, f'href="{self.url}"')
        self.assertNotContains(changed, f"{self.url}#file-2")
        self.assertContains(self.client.get(self.url), "Second edited")

    @patch("pubtv.operations.premiere_planning.timezone.localdate", return_value=date(2029, 12, 31))
    def test_dated_reservation_prefills_only_a_valid_date(self, _today):
        show = Show.objects.create(station=self.station, title="Harbor Hour", code="Harbor")
        RecurrenceSlot.objects.create(station=self.station, show=show, weekday=2, start_time=time(19),
                                      duration_seconds=1800, is_premiere=True)
        self.start(show=show.pk, first_premiere_date="2030-01-09")
        self.assertContains(self.client.get(self.url), 'value="2030-01-09" selected')
        self.assertFalse(Occurrence.objects.exists())

    def test_discard_needs_current_revision_and_cannot_reopen_or_remove_saved_show(self):
        self.start()
        first = self.draft.revision
        self.submit(setup="show:1", **{"show-1-title": "Harbor Hour", "show-1-code": "Harbor"})
        self.assertContains(self.client.get("/work/"), "Unfinished media")
        self.assertEqual(self.submit(action="discard", revision=first).status_code, 400)
        self.assertContains(self.client.get(self.url), "Harbor Lights")
        self.assertEqual(self.submit(action="discard").url, "/work/")
        self.assertEqual(self.draft.state, "discarded")
        self.assertFalse(self.draft.payload["rows"])
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.submit(action="confirm").status_code, 404)
        self.assertNotContains(self.client.get("/work/"), "Unfinished media")
        self.assertTrue(self.source.exists())
        self.assertEqual(Show.objects.get().code, "Harbor")
        self.assertFalse(PreparationJob.objects.exists())

    @patch("pubtv.operations.premiere_planning.timezone.localdate", return_value=date(2029, 12, 31))
    def test_reservation_beyond_first_page_survives_intake_and_confirmation(self, _today):
        show = Show.objects.create(station=self.station, title="Harbor Hour", code="Harbor")
        RecurrenceSlot.objects.create(station=self.station, show=show, weekday=2, start_time=time(19),
                                      duration_seconds=1800, is_premiere=True)
        self.start(show=show.pk, first_premiere_date="2030-06-05")
        self.assertContains(self.client.get(self.url), 'value="2030-06-05" selected')
        self.assertEqual(self.submit(action="resolve", show_id_1=show.pk, schedule_1="2030-06-05").status_code, 302)
        page = self.client.get(self.url)
        self.assertNotContains(page, 'id="file-1"')
        self.assertContains(page, 'id="edit-file-1"')
        self.assertEqual(self.submit(action="confirm").status_code, 302)
        self.assertEqual(Occurrence.objects.get().weekly_assignment.premiere_date, date(2030, 6, 5))
