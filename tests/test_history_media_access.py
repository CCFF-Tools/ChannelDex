from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pubtv.operations.models import (
    AiringEvidence,
    AssetPreparation,
    AuditEvent,
    Delivery,
    Device,
    Episode,
    MediaAsset,
    Occurrence,
    Show,
    Station,
    UploadedOccurrenceCoverage,
    UploadedScheduleRevision,
)
from pubtv.operations.services import audit


class HistoryMediaAccessTests(TestCase):
    @classmethod
    def make_station_history(cls, name, label):
        station = Station.objects.create(name=name)
        show = Show.objects.create(station=station, title=f"{label} show", code="show")
        episode = Episode.objects.create(show=show, title=f"{label} episode")
        asset = MediaAsset.objects.create(episode=episode, kind="source", file_name="episode.mp4")
        asset_event = audit("create", "MediaAsset", asset, f"{label} video saved")
        occurrence = Occurrence.objects.create(
            station=station, show=show, episode=episode, asset=asset, item_type="episode",
            starts_at=timezone.now(), planned_duration_seconds=60,
        )
        device = Device.objects.create(station=station, name=f"{label} test target")
        upload = UploadedScheduleRevision.objects.create(
            device=device, external_reference=f"{label} schedule reference",
        )
        UploadedOccurrenceCoverage.objects.create(upload=upload, occurrence=occurrence)
        AiringEvidence.objects.create(
            occurrence=occurrence, status="reported", source=f"{label} test observation",
            aired_at=timezone.now(),
        )
        return station, episode, asset, asset_event

    @classmethod
    def setUpTestData(cls):
        cls.station, cls.episode, cls.asset, cls.asset_event = cls.make_station_history(
            "PUB-TV", "Harbor",
        )
        cls.foreign_station, cls.foreign_episode, _, _ = cls.make_station_history(
            "ALT-TV", "Foreign",
        )
        reusable = MediaAsset.objects.create(
            station=cls.station, kind="source", file_name="station-id.mp4",
        )
        cls.reusable_event = audit("create", "MediaAsset", reusable, "Reusable video saved")

    def setUp(self):
        self.history_url = reverse("history")
        session = self.client.session
        session["active_station_id"] = self.station.pk
        session.save()

    def test_history_tabs_remain_read_only_and_scoped_after_media_intake(self):
        episode_url = reverse("episode-detail", args=[self.episode.pk])
        foreign_url = reverse("episode-detail", args=[self.foreign_episode.pk])
        for query, expected in (
            ({}, "Harbor schedule reference"),
            ({"tab": "uploads"}, "Harbor schedule reference"),
            ({"tab": "uploads", "q": "Harbor episode"}, "Harbor schedule reference"),
            ({"tab": "air"}, "Harbor test observation"),
            ({"tab": "air", "q": "Harbor episode"}, "Harbor test observation"),
            ({"tab": "audit"}, "Harbor video saved"),
            ({"tab": "audit", "q": "Harbor episode"}, "Harbor video saved"),
        ):
            with self.subTest(query=query), CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.history_url, query)
                self.assertContains(response, expected)
                self.assertContains(response, f'href="{episode_url}"')
                self.assertNotContains(response, f'href="{foreign_url}"')
                self.assertNotContains(response, "Foreign")
                self.assertFalse(any(
                    entry["sql"].split()[0] in {"INSERT", "UPDATE", "DELETE", "REPLACE"}
                    for entry in queries.captured_queries
                ))

        response = self.client.get(self.history_url, {"tab": "audit", "q": "Reusable"})
        self.assertContains(response, self.reusable_event.summary)
        self.assertNotContains(response, f'href="{episode_url}"')

    def test_audit_links_resolve_through_real_asset_and_delivery_relations(self):
        prep = AssetPreparation.objects.create(asset=self.asset)
        prep_event = audit("update", "AssetPreparation", prep, "Preparation saved")
        self.assertEqual(prep_event.station_id, self.station.pk)
        second = Episode.objects.create(show=self.episode.show, title="Bay episode")
        delivery = Delivery.objects.create(method="email_link", reference="test delivery")
        delivery.episodes.add(self.episode, second)
        delivery_event = audit("create", "Delivery", delivery, "Delivery recorded")
        self.assertEqual(delivery_event.station_id, self.station.pk)

        mixed = Delivery.objects.create(method="email_link", reference="mixed legacy delivery")
        mixed.episodes.add(self.episode, self.foreign_episode)
        mixed_event = audit("create", "Delivery", mixed, "Unscoped delivery")
        self.assertIsNone(mixed_event.station_id)
        AuditEvent.objects.create(
            station=self.station, action="create", entity="Delivery", entity_id=mixed.pk,
            summary="Delivery with a legacy station record",
        )

        response = self.client.get(self.history_url, {"tab": "audit"})
        self.assertContains(response, self.reusable_event.summary)
        self.assertNotContains(response, mixed_event.summary)
        events = {event.summary: event.linked_episodes for event in response.context["audit_events"]}
        self.assertEqual(events[self.asset_event.summary], [self.episode])
        self.assertEqual(events[prep_event.summary], [self.episode])
        self.assertCountEqual(events[delivery_event.summary], [self.episode, second])
        self.assertEqual(events["Delivery with a legacy station record"], [self.episode])
        self.assertEqual(events[self.reusable_event.summary], [])

        response = self.client.get(self.history_url, {"tab": "audit", "q": second.title})
        self.assertContains(response, delivery_event.summary)
        for episode in (self.episode, second):
            episode_url = reverse("episode-detail", args=[episode.pk])
            self.assertContains(response, f'href="{episode_url}"')
        self.assertNotContains(response, prep_event.summary)

    def test_audit_keeps_legacy_events_when_their_targets_are_missing(self):
        retired = MediaAsset.objects.create(
            station=self.station, kind="source", file_name="retired.mp4",
        )
        audit("create", "MediaAsset", retired, "Legacy file saved")
        retired.delete()
        AuditEvent.objects.create(
            station=self.station, action="create", entity="RetiredModel", entity_id=1,
            summary="Legacy record saved",
        )
        AuditEvent.objects.create(
            station=self.station, action="create", entity="MediaAsset",
            summary="Legacy event without an identifier",
        )
        unowned = MediaAsset.objects.create(kind="source", file_name="unowned.mp4")
        unowned_event = audit("create", "MediaAsset", unowned, "Unscoped legacy file")
        self.assertIsNone(unowned_event.station_id)

        response = self.client.get(self.history_url, {"tab": "audit", "q": "Legacy"})
        self.assertContains(response, "Legacy file saved")
        self.assertContains(response, "Legacy record saved")
        self.assertContains(response, "Legacy event without an identifier")
        self.assertEqual(len(response.context["audit_events"]), 3)
        self.assertTrue(all(not event.linked_episodes for event in response.context["audit_events"]))
