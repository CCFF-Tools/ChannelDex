import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.template.loader import render_to_string
from django.test import TestCase
from django.utils import timezone

from pubtv.operations.automation import (
    canonical_hash,
    process_due_job_state,
    settings_record_snapshot,
)
from pubtv.operations.models import (
    ArtifactRevision,
    ControllerSnapshot,
    Device,
    Episode,
    GuidedEpisodeDelivery,
    MediaAsset,
    MediaBinding,
    MediaInspection,
    Occurrence,
    PublicationJob,
    ResearchGate,
    ScheduleDeliveryOperation,
    SchedulePublicationBatch,
    Show,
    Station,
    UltraNexusTargetSettings,
    WeeklyEpisodeAssignment,
)
from pubtv.operations.publication_delivery import DELIVERY_GATES


class PublicationReviewUXTests(TestCase):
    def setUp(self):
        self.station = Station.objects.create(name="PUB-TV")
        self.device = Device.objects.create(station=self.station, name="WinLGX")
        show = Show.objects.create(station=self.station, title="News", code="news")
        self.episode = Episode.objects.create(show=show, title="News at Noon")
        self.occurrence = Occurrence.objects.create(
            station=self.station, show=show, episode=self.episode, item_type="episode", label="News at Noon",
            starts_at=datetime(2026, 11, 12, 17, tzinfo=UTC), planned_duration_seconds=1800,
        )
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def _settings(self):
        template_path = self.root / "base.nmg"
        template_path.write_bytes(b"local template")
        base_path = self.root / "base.bin"
        base_path.write_bytes(b"device base")
        for key in DELIVERY_GATES:
            ResearchGate.objects.create(target=self.device, key=key, status="passed")
        return UltraNexusTargetSettings.objects.create(
            target=self.device, is_current=True, controller_family="UltraNEXUS-HD", firmware_version="7.0.3.48",
            output_number=1, media_profile="Nexus Mono", qualification_status="passed",
            schedule_path="/internal/schedule/schedule.bin", media_directory="/Vol1/mpeg", host="controller.test",
            port=21, secret_reference="test:owner", base_nmg_path=str(template_path),
            base_nmg_hash=hashlib.sha256(template_path.read_bytes()).hexdigest(),
            base_bin_path=str(base_path), base_bin_hash=hashlib.sha256(base_path.read_bytes()).hexdigest(),
            nmg_template_sha256="c" * 64, bin_template_sha256="d" * 64, profile_identity_hash="e" * 64,
            qualification_evidence_hash="f" * 64, command_username="operator", command_secret_reference="test:command",
            settings={"nmg_resource_template_reference": 1, "nmg_schedule_template_base": 1,
                      "bin_resource_template_reference": 1, "bin_schedule_template_slot": 0},
        )

    def _batch(self, **kwargs):
        batch = SchedulePublicationBatch.objects.create(target=self.device, **kwargs)
        batch.occurrence_selections.create(
            occurrence=self.occurrence, occurrence_revision=self.occurrence.revision,
            operation="delete", source_bin_slot=1, source_bin_record_hash="a" * 64,
        )
        return batch

    def _new_comparison(self):
        current = self._settings()
        asset = MediaAsset.objects.create(station=self.station, episode=self.episode, file_name="news.mpg")
        inspection = MediaInspection.objects.create(asset=asset, target=self.device, file_size=4,
            media_hash="a" * 64, status="passed", local_path="news.mpg")
        MediaBinding.objects.create(asset=asset, target=self.device, binding_type="encoded",
            verification_basis="locally_verified", local_inspection=inspection, external_reference="news.mpg")
        self.occurrence.asset = asset
        self.occurrence.starts_at = (timezone.now() + timedelta(days=4)).replace(hour=16, minute=0)
        self.occurrence.save()
        self.occurrence.refresh_from_db()
        batch = SchedulePublicationBatch.objects.create(target=self.device)
        batch.occurrence_selections.create(occurrence=self.occurrence, occurrence_revision=self.occurrence.revision)
        response = self._focused(batch, "compare")
        self.assertContains(response, "Compare with device schedule")
        self.assertNotContains(response, 'value="generate_nmg"')
        self.assertNotContains(response, "Approve reviewed changes")
        params = {"action": "compare_schedule", "batch": batch.pk,
                  "comparison_token": response.context["publication_cards"][0]["comparison_token"]}
        return batch, current, params

    def test_one_comparison_request_reads_once_and_stops_before_approval(self):
        self.station.auto_pull_controller_schedule = False
        self.station.save()
        batch, current, params = self._new_comparison()
        self.client.post("/schedule/publish/", {**params, "comparison_token": "invalid"})
        self.assertFalse(PublicationJob.objects.exists())
        for _ in range(2):
            self.client.post("/schedule/publish/", params)
        job = batch.jobs.get()
        self.assertContains(self._focused(batch, "refresh"), 'data-waiting-for="comparison"')
        self.assertTrue(self.client.get(f"/media/status/?review={batch.pk}").json()["review_busy"])
        with (patch("pubtv.operations.automation.generate_nmg_artifact",
                    side_effect=lambda b: self._artifact(b, current, "nmg")),
              patch("pubtv.operations.publication_review.pull_current_controller_schedule",
                    side_effect=lambda b, **kwargs: self._snapshot(b, current)) as pull,
              patch("pubtv.operations.automation.generate_bin_artifact",
                    side_effect=lambda b: self._artifact(b, current, "bin", source=b.artifact_revisions.get()))):
            done = process_due_job_state(job)
            self.assertEqual(done.status, "succeeded", done.error)
            process_due_job_state(job)
            pull.assert_called_once()
            self.assertFalse(pull.call_args.kwargs["automatic"])
        self.client.post("/schedule/publish/", params)
        self.assertEqual(batch.jobs.count(), 1)
        self.assertFalse(self.client.get(f"/media/status/?review={batch.pk}").json()["review_busy"])
        batch.refresh_from_db()
        self.assertEqual(batch.approval_2_status, "pending")
        self.assertFalse(batch.delivery_operations.exists())
        self.assertEqual(batch.artifact_revisions.count(), 2)

    def test_failed_local_attempt_requires_a_new_comparison_request(self):
        batch, _current, params = self._new_comparison()
        self.client.post("/schedule/publish/", params)
        with patch("pubtv.operations.automation.generate_nmg_artifact", side_effect=ValueError("Changed file")):
            self.assertEqual(process_due_job_state(batch.jobs.get()).status, "failed")
        self.client.post("/schedule/publish/", params)
        self.assertEqual(batch.jobs.count(), 1)
        retry = self._focused(batch, "compare").context["publication_cards"][0]["comparison_token"]
        self.client.post("/schedule/publish/", {**params, "comparison_token": retry})
        self.assertEqual(batch.jobs.filter(status="queued").count(), 1)

    def test_comparison_rechecks_the_chosen_device_and_plays_before_worker_reads(self):
        batch, current, params = self._new_comparison()
        self.client.post("/schedule/publish/", params)
        current.host = "different.test"
        current.save()
        with patch("pubtv.operations.publication_review.pull_current_controller_schedule") as pull:
            job = process_due_job_state(batch.jobs.get())
            self.assertEqual(job.status, "failed")
            pull.assert_not_called()
        self.client.post("/schedule/publish/", params)
        self.assertEqual(batch.jobs.count(), 1)
        self.assertFalse(batch.artifact_revisions.exists())
        self.assertFalse(batch.delivery_operations.exists())

    def test_failed_comparison_preserves_local_file_and_offers_device_retry(self):
        batch, current, params = self._new_comparison()
        self.client.post("/schedule/publish/", params)
        with (patch("pubtv.operations.automation.generate_nmg_artifact",
                    side_effect=lambda b: self._artifact(b, current, "nmg")),
              patch("pubtv.operations.publication_review.pull_current_controller_schedule",
                    side_effect=OSError("offline"))):
            job = process_due_job_state(batch.jobs.get())
        self.assertEqual(job.status, "failed")
        self.assertEqual(batch.artifact_revisions.count(), 1)
        self.assertContains(self._focused(batch, "pull"), "device schedule could not be read")

    def test_comparison_rejects_new_host_during_local_generation(self):
        batch, current, params = self._new_comparison()
        self.client.post("/schedule/publish/", params)

        def changed_device(b):
            current.host = "different.test"
            current.save()
            return self._artifact(b, current, "nmg")

        with (patch("pubtv.operations.automation.generate_nmg_artifact", side_effect=changed_device),
              patch("pubtv.operations.publication_review.pull_current_controller_schedule") as pull):
            job = process_due_job_state(batch.jobs.get())
        self.assertEqual(job.status, "failed")
        pull.assert_not_called()

    def test_comparison_rejects_new_host_at_point_of_connection(self):
        from pubtv.operations.publication_review import pull_current_controller_schedule

        batch, current, params = self._new_comparison()
        self.client.post("/schedule/publish/", params)

        def changed_device(b, **kwargs):
            current.host = "different.test"
            current.save()
            return pull_current_controller_schedule(b, **kwargs)

        with (patch("pubtv.operations.automation.generate_nmg_artifact",
                    side_effect=lambda b: self._artifact(b, current, "nmg")),
              patch("pubtv.operations.publication_review.pull_current_controller_schedule", side_effect=changed_device),
              patch("pubtv.operations.publication_delivery._ftp") as connect):
            job = process_due_job_state(batch.jobs.get())
        self.assertEqual(job.status, "failed")
        self.assertIn("device settings changed", job.error)
        connect.assert_not_called()

    def _snapshot(self, batch, current, *, bytes_=b"device schedule"):
        path = self.root / "captured.bin"
        path.write_bytes(bytes_)
        manifest = {"sha256": hashlib.sha256(bytes_).hexdigest(), "resources": [], "schedules": []}
        payload = {
            "captured_manifest": manifest, "captured_sha256": manifest["sha256"],
            "captured_settings_hash": canonical_hash(settings_record_snapshot(current)),
        }
        snapshot = ControllerSnapshot.objects.create(
            target=self.device, snapshot_hash=canonical_hash(payload), payload=payload, source_reference=str(path),
        )
        batch.controller_snapshot = snapshot
        batch.controller_snapshot_hash = snapshot.snapshot_hash
        batch.save(update_fields=["controller_snapshot", "controller_snapshot_hash"])
        return snapshot

    def _artifact(self, batch, current, kind, *, source=None, revision=1):
        path = self.root / f"{kind}-{revision}"
        path.write_bytes(f"{kind}-{revision}".encode())
        items = list(batch.occurrence_selections.values(
            "occurrence_id", "occurrence_revision", "operation", "source_bin_slot", "source_bin_record_hash",
        ))
        return ArtifactRevision.objects.create(
            publication_batch=batch, artifact_type=kind, revision=revision, file_reference=str(path),
            content_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
            manifest={"items": items, "target_id": self.device.pk, "target_settings": settings_record_snapshot(current),
                      "workflow_mode": "selected_changes", "reconciliation_mode": "preserve",
                      "mutation_plan_hash": batch.mutation_plan_hash},
            validation={"status": "passed", "target_id": self.device.pk, "occurrences": items,
                        "source_nmg_hash": source.content_hash if source else ""},
            base_controller_bin_hash=batch.controller_snapshot.payload["captured_sha256"] if batch.controller_snapshot_id else "",
        )

    def _operation(self, batch, artifact, state, **kwargs):
        return ScheduleDeliveryOperation.objects.create(
            publication_batch=batch, target=self.device, artifact=artifact, state=state, approval_hash="a" * 64,
            base_hash="b" * 64, **kwargs,
        )

    def _focused(self, batch, next_action):
        response = self.client.get(f"/schedule/publish/?batch={batch.pk}")
        self.assertEqual(response.status_code, 200)
        cards = response.context["publication_cards"]
        self.assertEqual([card["batch"].pk for card in cards], [batch.pk])
        self.assertEqual(cards[0]["next_action_code"], next_action)
        return response

    def test_comparison_shows_clock_times_and_preserves_raw_record_details(self):
        from pubtv.operations.templatetags.schedule_display import device_time
        from pubtv.ultranexus.bin import week_seconds

        self.assertEqual(device_time({"day": 0, "start": week_seconds(0, 0, 0, 0),
                                      "end": week_seconds(1, 0, 0, 0)}),
                         "Sunday 12:00 a.m. – Monday 12:00 a.m.")
        start = week_seconds(6, 23, 55, 30)
        end = week_seconds(0, 0, 5, 0)
        event = {"title": "Weekend news", "day": 6, "start": start, "end": end, "filename": "news.mp4"}
        html = render_to_string("ultranexus_publication_review.html", {"review": {
            "mode": "preserve", "diff": {"adds": [event], "moves": [], "changes": [], "deletes": []},
        }})
        self.assertIn("Saturday 11:55:30 p.m. – Sunday 12:05 a.m.", html)
        self.assertIn(f"{start}–{end}", html)
        self.assertNotIn("Removals", html)

    def test_focused_review_shows_one_older_publication_and_one_next_action(self):
        self._settings()
        old = self._batch(created_at=timezone.now() - timedelta(days=20))
        for index in range(12):
            SchedulePublicationBatch.objects.create(
                target=self.device, created_at=timezone.now() - timedelta(days=index),
            )

        response = self._focused(old, "nmg")

        self.assertContains(response, "Selected plays")
        self.assertContains(response, "Generate reviewed schedule file")
        self.assertNotContains(response, 'name="action" value="generate_bin"')
        self.assertNotContains(response, 'name="action" value="approve_publication"')
        self.assertNotContains(response, "Choose changes to review")

    def test_missing_edit_base_has_a_setup_action_before_generation(self):
        settings = self._settings()
        Path(settings.base_bin_path).write_bytes(b"changed")
        response = self._focused(self._batch(), "settings")
        self.assertContains(response, "Restore the verified device schedule file")
        self.assertNotContains(response, 'value="generate_nmg"')

    def test_previous_operations_cannot_confirm_a_retry_with_identical_files(self):
        current = self._settings()
        batch = self._batch()
        candidate = self._artifact(batch, current, "bin")
        first = self._operation(batch, candidate, "rolled_back", rollback_hash="b" * 64)
        latest = self._operation(batch, candidate, "staged", rollback_hash=first.rollback_hash)
        for action, state, service in (
            ("activate", "staged", "activate_publication"),
            ("observe", "activation_acknowledged", "observe_activation"),
            ("rollback", "activation_observed", "rollback_publication"),
        ):
            latest.state = state
            latest.save()
            data = {"action": action + "_publication", "batch": batch.pk,
                    "operation_id": first.pk, "operation_state": state, "expected_hash": candidate.content_hash,
                    "rollback_hash": first.rollback_hash, "confirm_activate": "on",
                    "confirm_observation": "on", "confirm_rollback": "on"}
            with self.subTest(action=action), patch("pubtv.operations.views." + service) as callback:
                self.client.post("/schedule/publish/", data)
                self.client.post("/schedule/publish/", {**data, "operation_id": latest.pk, "operation_state": "failed"})
                callback.assert_not_called()

    def test_review_from_play_keeps_selected_week_in_local_time_and_preselects_only_that_play(self):
        # Monday UTC is still Sunday night at the station.
        end_of_week = Occurrence.objects.create(
            station=self.station, item_type="media", label="Sunday at eleven",
            starts_at=datetime(2026, 11, 16, 4, tzinfo=UTC), planned_duration_seconds=60)
        Occurrence.objects.create(station=self.station, item_type="media", label="Next Monday",
            starts_at=datetime(2026, 11, 16, 5, tzinfo=UTC), planned_duration_seconds=60)
        response = self.client.get("/schedule/publish/", {"date": "2026-11-15", "play": end_of_week.pk})
        self.assertContains(response, "Show all dates")
        self.assertContains(response, f'name="occurrences" value="{end_of_week.pk}" checked')
        self.assertNotContains(response, f'name="occurrences" value="{self.occurrence.pk}" checked')
        self.assertNotIn("Next Monday", response.content.decode().split('class="play-list">')[1].split('</fieldset>')[0])

    def test_malformed_or_foreign_focus_falls_back_to_dashboard(self):
        foreign_station = Station.objects.create(name="Other-TV")
        foreign_device = Device.objects.create(station=foreign_station, name="Other")
        foreign = SchedulePublicationBatch.objects.create(target=foreign_device)

        for value in ("not-a-number", "²", "9999999999999999999", "1" * 200, foreign.pk):
            with self.subTest(batch=value):
                response = self.client.get("/schedule/publish/", {"batch": value})
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.context["focused_batch"])
                self.assertContains(response, "Choose changes to review")
        self.assertEqual(self.client.post("/schedule/publish/", {"action": "generate_nmg", "batch": foreign.pk}).status_code, 404)

    @patch("pubtv.operations.views.capture_controller_snapshot")
    def test_create_saves_selected_plays_without_touching_the_device(self, capture):
        response = self.client.post("/schedule/publish/", {
            "action": "create_publication", "target": self.device.pk, "occurrences": [self.occurrence.pk],
            "workflow_mode": "selected_changes", "reconciliation_mode": "preserve",
        })

        batch = SchedulePublicationBatch.objects.get(target=self.device)
        self.assertRedirects(response, f"/schedule/publish/?batch={batch.pk}#publication-{batch.pk}", fetch_redirect_response=False)
        self.assertEqual(list(batch.occurrence_selections.values_list("occurrence_id", flat=True)), [self.occurrence.pk])
        review = self._focused(batch, "blocked")
        self.assertContains(review, f"/occurrences/{self.occurrence.pk}/edit/#id_asset")
        self.assertNotContains(review, "Selected schedule changes saved for review")
        capture.assert_not_called()

    def test_repeat_review_submission_keeps_exact_open_selection_only(self):
        body = {"action": "create_publication", "target": self.device.pk,
                "occurrences": [self.occurrence.pk], "workflow_mode": "selected_changes",
                "reconciliation_mode": "preserve"}
        first = self.client.post("/schedule/publish/", body)
        self.assertEqual(self.client.post("/schedule/publish/", body).url, first.url)
        batch = SchedulePublicationBatch.objects.get()
        self.assertFalse(batch.delivery_operations.exists())
        self.occurrence.label = "Changed play"
        self.occurrence.save()
        self.assertNotEqual(self.client.post("/schedule/publish/", body).url, first.url)
        self.assertEqual(SchedulePublicationBatch.objects.count(), 2)
        self.assertFalse(PublicationJob.objects.exists())

    def test_premiere_and_replay_share_one_video_choice_and_keep_the_device(self):
        start = timezone.now().replace(hour=16, minute=0, second=0, microsecond=0) + timedelta(days=7)
        day = start.date()
        assignment = WeeklyEpisodeAssignment.objects.create(
            show=self.episode.show, episode=self.episode, week_start=day - timedelta(days=day.weekday()),
            premiere_date=day, selection_type="premiere",
        )
        video = MediaAsset.objects.create(episode=self.episode, kind="source", file_name="news.mp4")
        batch = SchedulePublicationBatch.objects.create(target=self.device)
        for offset, role in enumerate(("premiere", "replay")):
            play = Occurrence.objects.create(
                station=self.station, show=self.episode.show, episode=self.episode, item_type="episode",
                label="News at Noon", starts_at=start + timedelta(days=offset), planned_duration_seconds=1800,
                weekly_assignment=assignment, schedule_role=role,
            )
            batch.occurrence_selections.create(occurrence=play, occurrence_revision=play.revision)
        review = self._focused(batch, "blocked")
        self.assertContains(review, "Choose a video for the episode and repeats", count=1)
        self.assertNotContains(review, "media asset is not assigned")
        link = review.context["publication_cards"][0]["issues"][0]["url"]
        picker = self.client.get(link)
        self.assertContains(picker, f'name="assignment" value="{assignment.pk}" checked')
        self.assertContains(picker, f'value="{self.device.pk}" selected')
        self.assertContains(picker, "news.mp4 · Source · v1")
        selection = {"action": "preview", "date": str(day), "target": self.device.pk,
                     "assignment": assignment.pk}
        missing = self.client.post("/schedule/prepare/", selection)
        self.assertContains(missing, "Choose a video for each selected episode.")
        preview = self.client.post("/schedule/prepare/", {**selection, f"asset_{assignment.pk}": video.pk})
        self.assertNotContains(preview, 'name="confirm_replacements"')
        confirmed = self.client.post("/schedule/prepare/", {
            "action": "confirm", "date": str(day), "review_token": preview.context["review_token"],
        }, follow=True)
        self.assertEqual(assignment.occurrences.filter(asset=video).count(), 2)
        self.assertContains(confirmed, "Set up the playback device")
        self._settings()
        waiting = self._focused(confirmed.context["focused_batch"], "blocked")
        self.assertContains(waiting, f"/intake/?asset={video.pk}&amp;target={self.device.pk}")
        self.assertNotContains(confirmed, "Approve reviewed changes")
        self.assertFalse(PublicationJob.objects.exists())

    @patch("pubtv.operations.views.capture_controller_snapshot")
    def test_successful_compare_has_no_premature_approval_blocker(self, capture):
        current = self._settings()
        batch = self._batch()
        self._artifact(batch, current, "nmg")
        self._focused(batch, "pull")
        capture.side_effect = lambda item: self._snapshot(item, current)

        response = self.client.post("/schedule/publish/", {"action": "review_publication", "batch": batch.pk}, follow=True)

        self.assertContains(response, "Current device schedule saved for comparison")
        self.assertNotContains(response, "Approval 2")
        self.assertNotContains(response, "Device schedule review blocked")
        self.assertEqual(response.context["publication_cards"][0]["next_action_code"], "bin")

    @patch("pubtv.ultranexus.nmg.NMGImage.from_file")
    @patch("pubtv.operations.publication_review.BinImage.from_file")
    def test_ready_review_requires_signed_approval_then_exposes_staging(self, read_bin, read_nmg):
        current = self._settings()
        batch = self._batch()
        snapshot = self._snapshot(batch, current)
        nmg = self._artifact(batch, current, "nmg")
        candidate = self._artifact(batch, current, "bin", source=nmg)
        read_bin.side_effect = [
            Mock(schedules=[], resources=[], manifest=lambda digest=digest: {"sha256": digest})
            for digest in (snapshot.payload["captured_sha256"], candidate.content_hash) * 6
        ]
        read_nmg.return_value.schedules.return_value = []
        response = self._focused(batch, "approve")
        card = response.context["publication_cards"][0]
        self.assertContains(response, "Approve reviewed changes")
        self.assertNotContains(response, 'name="action" value="stage_publication"')
        params = {"action": "approve_publication", "batch": batch.pk}
        self.client.post("/schedule/publish/", {**params, "review_token": "bad-signature"})
        batch.refresh_from_db()
        self.assertEqual(batch.approval_2_status, "pending")

        with patch("pubtv.operations.views.stage_publication") as stage:
            self.client.post("/schedule/publish/", {**params, "review_token": card["publication_review"]["review_token"]})
            stage.assert_not_called()
        batch.refresh_from_db()
        self.assertEqual(batch.approval_2_status, "approved")
        self._focused(batch, "stage")

    def test_queued_generation_shows_refresh_and_deduplicates_repeat_post(self):
        current = self._settings()
        batch = self._batch()
        self._snapshot(batch, current)
        self._artifact(batch, current, "nmg")
        params = {"action": "generate_bin", "batch": batch.pk}

        response = self.client.post("/schedule/publish/", params)
        self.client.post("/schedule/publish/", params)

        self.assertRedirects(response, f"/schedule/publish/?batch={batch.pk}#publication-{batch.pk}", fetch_redirect_response=False)
        self.assertEqual(PublicationJob.objects.filter(publication_batch=batch, kind="generate_bin").count(), 1)
        response = self._focused(batch, "refresh")
        self.assertContains(response, "Refresh this review")
        self.assertNotContains(response, 'name="action" value="generate_bin"')

    def test_missing_device_configuration_is_a_guided_blocker(self):
        batch = self._batch()
        response = self._focused(batch, "settings")
        self.assertContains(response, "Check device settings")
        self.assertNotContains(response, 'name="action" value="generate_nmg"')

        with patch("pubtv.operations.views.generate_nmg_artifact") as generate:
            response = self.client.post("/schedule/publish/", {"action": "generate_nmg", "batch": batch.pk}, follow=True)
            generate.assert_not_called()
        self.assertContains(response, "Finish the playback device setup")

    def test_uncertain_rollback_has_no_repeat_or_activation_action(self):
        current = self._settings()
        batch = self._batch()
        artifact = self._artifact(batch, current, "bin")
        self._operation(batch, artifact, "rollback_ambiguous", remote_backup_path="/device/backup.bin")

        response = self._focused(batch, "troubleshoot")

        self.assertContains(response, "The device state is uncertain")
        self.assertNotContains(response, 'name="action" value="rollback_publication"')
        self.assertNotContains(response, 'name="action" value="activate_publication"')

    def test_prepared_and_cancelled_reviews_do_not_repeat_staging(self):
        current = self._settings()
        batch = self._batch()
        artifact = self._artifact(batch, current, "bin")
        self._operation(batch, artifact, "prepared")
        response = self._focused(batch, "troubleshoot")
        self.assertNotContains(response, 'name="action" value="stage_publication"')

        cancelled = self._batch(status="cancelled")
        response = self._focused(cancelled, "cancelled")
        self.assertContains(response, "Start a new review")
        self.assertNotContains(response, 'name="action" value="generate_nmg"')

    def test_failed_and_rolled_back_operations_require_a_new_device_comparison(self):
        current = self._settings()
        for state in ("failed", "rolled_back"):
            with self.subTest(state=state):
                batch = self._batch()
                self._artifact(batch, current, "nmg")
                artifact = self._artifact(batch, current, "bin")
                self._operation(batch, artifact, state)
                response = self._focused(batch, "pull")
                self.assertContains(response, 'name="action" value="review_publication"')
                self.assertNotContains(response, 'name="action" value="activate_publication"')

    @patch("pubtv.operations.views.generate_nmg_artifact", side_effect=ValueError("missing qualified base"))
    def test_generation_failure_returns_to_focused_review(self, generate):
        self._settings()
        batch = self._batch()
        response = self.client.post("/schedule/publish/", {"action": "generate_nmg", "batch": batch.pk}, follow=True)

        generate.assert_called_once()
        self.assertContains(response, "The schedule file could not be generated")
        self.assertEqual(response.context["focused_batch"].pk, batch.pk)
        self.assertEqual(response.context["publication_cards"][0]["next_action_code"], "nmg")

    def test_stale_files_and_selected_plays_offer_a_recovery_path(self):
        current = self._settings()
        batch = self._batch()
        self._snapshot(batch, current)
        nmg = self._artifact(batch, current, "nmg")
        candidate = self._artifact(batch, current, "bin", source=nmg)
        Path(candidate.file_reference).write_bytes(b"changed")
        self._focused(batch, "bin")

        Path(nmg.file_reference).unlink()
        self._focused(batch, "nmg")

        self.occurrence.save()
        self._focused(batch, "review_again")

    def test_activation_observed_has_no_followup_stage_action(self):
        current = self._settings()
        batch = self._batch()
        artifact = self._artifact(batch, current, "bin")
        self._operation(batch, artifact, "activation_observed")

        response = self._focused(batch, "done")

        self.assertContains(response, "No further action is required")
        self.assertNotContains(response, 'name="action" value="stage_publication"')

    def test_guided_publication_stays_in_guided_delivery(self):
        batch = self._batch()
        asset = MediaAsset.objects.create(episode=self.episode, kind="encoded", file_name="news.mxf")
        guided = GuidedEpisodeDelivery.objects.create(
            target=self.device, show=self.episode.show, episode=self.episode, asset=asset, publication_batch=batch,
        )
        destination = f"/schedule/publish/?guided={guided.pk}"

        self.assertRedirects(self.client.get(f"/schedule/publish/?batch={batch.pk}"), destination, fetch_redirect_response=False)
        with patch("pubtv.operations.views.capture_controller_snapshot") as capture:
            response = self.client.post("/schedule/publish/", {"action": "review_publication", "batch": batch.pk})
            capture.assert_not_called()
        self.assertRedirects(response, destination, fetch_redirect_response=False)
