"""Resolve an audit record's owner through forward domain relationships."""
from django.apps import apps
from django.core.exceptions import FieldDoesNotExist, ObjectDoesNotExist
from django.db.models import ForeignKey


def audit_object(entity, entity_id, registry=apps):
    if not entity_id:
        return None
    try:
        model = registry.get_model('operations', {'EpisodeQueue': 'Show'}.get(entity, entity))
    except LookupError:
        return None
    return model.objects.filter(pk=entity_id).first()


def _forward_related(obj, names):
    for name in names:
        try:
            field = obj._meta.get_field(name)
        except FieldDoesNotExist:
            continue
        # A scalar such as MediaAsset.asset_id does not identify a relation.
        if not isinstance(field, ForeignKey) or getattr(obj, field.attname) is None:
            continue
        try:
            related = getattr(obj, field.name)
        except ObjectDoesNotExist:
            continue
        if related is not None:
            yield related


def station_id_for(obj, seen=None):
    if obj is None:
        return None
    seen = set() if seen is None else seen
    identity = (obj._meta.label_lower, obj.pk)
    if identity in seen:
        return None
    seen.add(identity)
    if obj._meta.model_name == 'station':
        return obj.pk
    # Delivery is the one ownership record whose station boundary is carried
    # only by a many-to-many episode membership.  Resolve it only when every
    # linked episode agrees; mixed or empty deliveries remain unscoped.
    if obj._meta.model_name == 'delivery':
        stations = {station_id_for(episode, seen.copy()) for episode in obj.episodes.all()}
        stations.discard(None)
        return stations.pop() if len(stations) == 1 else None
    if getattr(obj, 'station_id', None):
        return obj.station_id
    # Forward ownership only; never infer a channel from the current session.
    relations = ('show', 'episode', 'occurrence', 'asset', 'device', 'target',
                 'upload', 'batch', 'publication_batch', 'preparation_batch',
                 'preparation_item', 'item', 'assignment', 'delivery')
    for related in _forward_related(obj, relations):
        station_id = station_id_for(related, seen)
        if station_id:
            return station_id
    return None


def episode_ids_for(obj, seen=None):
    if obj is None:
        return set()
    seen = set() if seen is None else seen
    identity = (obj._meta.label_lower, obj.pk)
    if identity in seen:
        return set()
    seen.add(identity)
    if obj._meta.model_name == 'episode':
        return {obj.pk}
    result = set()
    forward = ('episode', 'occurrence', 'asset', 'assignment', 'preparation_item', 'item',
               'batch', 'publication_batch', 'upload')
    for related in _forward_related(obj, forward):
        result.update(episode_ids_for(related, seen))
    relations = {'uploadedschedulerevision': 'occurrences', 'preparationbatch': 'items',
                 'schedulepublicationbatch': 'occurrence_selections', 'delivery': 'episodes'}
    relation = relations.get(obj._meta.model_name)
    if relation:
        for related in getattr(obj, relation).all():
            result.update(episode_ids_for(related, seen))
    return result
