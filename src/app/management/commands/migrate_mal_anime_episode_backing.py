"""Convert duplicate TMDB/TVDB TV rows for tracked MAL anime into TMDB backing rows.

Safe, idempotent data repair command (no schema migrations):
1. Converts any existing ``source="tmdb"`` ``TV`` row mapped to a user's tracked
   ``source="mal"`` Anime entry into a hidden ``mal_episode_backing`` row
   (``entry_source="mal_episode_backing"``, ``status=None``,
   ``library_media_type="anime"``) while preserving all attached ``Season`` and
   ``Episode`` rows (watches and ratings).
2. Migrates any existing ``source="tvdb"`` episode ratings (including
   ``rating_only`` rows) and watch history for those MAL anime entries onto the
   corresponding ``source="tmdb"`` ``mal_episode_backing`` episodes via
   AniBridge (``anime_mappings.py``) and ``anime_mapping.py``, without
   overwriting existing TMDB ratings/watches, and hides orphaned duplicate
   ``source="tvdb"`` ``TV`` rows from the library.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass

from django.core.management.base import BaseCommand
from django.db import transaction

from app.models import (
    TV,
    Anime,
    Episode,
    Item,
    ItemProviderLink,
    MediaTypes,
    Season,
    Sources,
    Status,
)
from app.models.tv import MAL_EPISODE_BACKING_ENTRY_SOURCE
from integrations import anime_mapping
from integrations.webhooks import anime_mappings

logger = logging.getLogger(__name__)


@dataclass
class MigrationStats:
    """Counts of records touched by ``migrate_mal_anime_episode_backing``."""

    users_scanned: int = 0
    tmdb_tv_converted: int = 0
    tvdb_episodes_migrated: int = 0
    tvdb_ratings_migrated: int = 0
    tvdb_tv_hidden: int = 0
    tvdb_episodes_unmapped: int = 0


def _ensure_item_in_anime_bucket(item: Item, *, dry_run: bool) -> Item:
    """Return an equivalent Item in ``library_media_type='anime'`` without colliding."""
    if item.library_media_type == MediaTypes.ANIME.value:
        return item

    existing = (
        Item.objects.filter(
            media_id=item.media_id,
            source=item.source,
            media_type=item.media_type,
            season_number=item.season_number,
            episode_number=item.episode_number,
            library_media_type=MediaTypes.ANIME.value,
        )
        .order_by("id")
        .first()
    )
    if existing is not None:
        return existing

    if not dry_run:
        item.library_media_type = MediaTypes.ANIME.value
        item.save(update_fields=["library_media_type"])
    return item


def _collect_mapped_series_ids(
    mal_items: list[Item],
    mapping_data: dict,
) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """Return ``(tmdb_ids, tvdb_ids, tvdb_to_tmdb)`` mapped to a user's MAL items."""
    tmdb_ids: set[str] = set()
    tvdb_ids: set[str] = set()
    tvdb_to_tmdb: dict[str, set[str]] = defaultdict(set)

    mal_item_ids = [item.id for item in mal_items]
    links_by_item: dict[int, list[ItemProviderLink]] = defaultdict(list)
    for link in ItemProviderLink.objects.filter(
        item_id__in=mal_item_ids,
        provider__in=(Sources.TMDB.value, Sources.TVDB.value),
        provider_media_type=MediaTypes.TV.value,
    ):
        links_by_item[link.item_id].append(link)

    for mal_item in mal_items:
        mal_id = str(mal_item.media_id)
        item_tmdbs: set[str] = set()
        item_tvdbs: set[str] = set()

        for link in links_by_item.get(mal_item.id, ()):
            if link.provider == Sources.TMDB.value and link.provider_media_id:
                item_tmdbs.add(str(link.provider_media_id))
            elif link.provider == Sources.TVDB.value and link.provider_media_id:
                item_tvdbs.add(str(link.provider_media_id))

        for entry in anime_mappings.find_entries_for_mal_id(mapping_data, mal_id):
            if entry.get("tmdb_id") not in (None, ""):
                item_tmdbs.add(str(entry["tmdb_id"]))
            if entry.get("tvdb_id") not in (None, ""):
                item_tvdbs.add(str(entry["tvdb_id"]))

        for tmdb_id, *_rest in anime_mappings.get_tmdb_episode_ranges_for_mal(
            mapping_data,
            mal_id,
        ):
            if tmdb_id:
                item_tmdbs.add(str(tmdb_id))

        try:
            mapped_tmdb = anime_mapping.resolve_provider_id(
                mal_id,
                Sources.TMDB.value,
                media_type=MediaTypes.TV.value,
            )
            if mapped_tmdb:
                item_tmdbs.add(str(mapped_tmdb))
            mapped_tvdb = anime_mapping.resolve_provider_id(mal_id, Sources.TVDB.value)
            if mapped_tvdb:
                item_tvdbs.add(str(mapped_tvdb))
        except Exception:
            logger.warning(
                "anime_mapping_snapshot_unavailable mal_id=%s",
                mal_id,
                exc_info=True,
            )

        tmdb_ids.update(item_tmdbs)
        tvdb_ids.update(item_tvdbs)
        for tvdb_id in item_tvdbs:
            tvdb_to_tmdb[tvdb_id].update(item_tmdbs)

    return tmdb_ids, tvdb_ids, tvdb_to_tmdb


def _convert_tmdb_tv_to_backing(
    tv: TV,
    *,
    dry_run: bool,
) -> bool:
    """Convert an existing TMDB TV row into a hidden ``mal_episode_backing`` row."""
    needs_tv_update = (
        tv.entry_source != MAL_EPISODE_BACKING_ENTRY_SOURCE
        or tv.status is not None
        or tv.item.library_media_type != MediaTypes.ANIME.value
    )
    seasons = list(
        Season.all_objects.filter(related_tv=tv).select_related("item"),
    )
    episodes = list(
        Episode.ratings.filter(related_season__related_tv=tv).select_related("item"),
    )
    children_need_bucket = any(
        season.item and season.item.library_media_type != MediaTypes.ANIME.value
        for season in seasons
    ) or any(
        ep.item and ep.item.library_media_type != MediaTypes.ANIME.value
        for ep in episodes
    )
    if not needs_tv_update and not children_need_bucket:
        return False

    if dry_run:
        return True

    target_tv_item = _ensure_item_in_anime_bucket(tv.item, dry_run=False)
    TV.objects.filter(pk=tv.pk).update(
        item=target_tv_item,
        entry_source=MAL_EPISODE_BACKING_ENTRY_SOURCE,
        status=None,
    )

    for season in seasons:
        if season.item is None:
            continue
        target_season_item = _ensure_item_in_anime_bucket(season.item, dry_run=False)
        if target_season_item.pk != season.item_id:
            Season.all_objects.filter(pk=season.pk).update(item=target_season_item)

    for episode in episodes:
        if episode.item is None:
            continue
        target_ep_item = _ensure_item_in_anime_bucket(episode.item, dry_run=False)
        if target_ep_item.pk != episode.item_id:
            Episode.ratings.filter(pk=episode.pk).update(item=target_ep_item)

    return True


def _resolve_tvdb_episode_to_tmdb(
    mapping_data: dict,
    tvdb_id: str,
    season_number: int,
    episode_number: int,
    candidate_tmdb_ids: set[str],
) -> tuple[str, int, int] | None:
    """Map ``(tvdb_id, season, episode)`` to ``(tmdb_id, tmdb_season, tmdb_episode)``."""
    for tmdb_id in sorted(candidate_tmdb_ids):
        mapped = anime_mappings.get_tmdb_episode_mapping(
            mapping_data,
            tmdb_id,
            season_number,
            episode_number,
            tvdb_id=tvdb_id,
        )
        if mapped is not None:
            return str(tmdb_id), mapped[0], mapped[1]

    mal_id, mal_episode = anime_mappings.get_mal_id_from_tvdb(
        mapping_data,
        tvdb_id,
        season_number,
        episode_number,
    )
    if mal_id is not None and mal_episode is not None:
        target = anime_mappings.get_series_episode_from_mal(
            mapping_data,
            mal_id,
            mal_episode,
            provider=Sources.TMDB.value,
        )
        if target is not None:
            return str(target[0]), target[1], target[2]

    if len(candidate_tmdb_ids) == 1 and season_number >= 0 and episode_number > 0:
        only_tmdb_id = next(iter(candidate_tmdb_ids))
        return str(only_tmdb_id), season_number, episode_number

    return None


def _get_or_create_tmdb_backing_tv(
    user,
    tmdb_id: str,
    fallback_title: str,
    fallback_image: str,
) -> TV:
    """Return the user's hidden TMDB ``mal_episode_backing`` TV row, creating it if needed."""
    existing = (
        TV.objects.filter(
            user=user,
            item__source=Sources.TMDB.value,
            item__media_type=MediaTypes.TV.value,
            item__media_id=str(tmdb_id),
            item__season_number=None,
            item__library_media_type=MediaTypes.ANIME.value,
        )
        .select_related("item")
        .order_by("id")
        .first()
    )
    if existing is not None:
        if (
            existing.entry_source != MAL_EPISODE_BACKING_ENTRY_SOURCE
            or existing.status is not None
        ):
            TV.objects.filter(pk=existing.pk).update(
                entry_source=MAL_EPISODE_BACKING_ENTRY_SOURCE,
                status=None,
            )
            existing.entry_source = MAL_EPISODE_BACKING_ENTRY_SOURCE
            existing.status = None
        return existing

    tv_item, _ = Item.objects.get_or_create(
        media_id=str(tmdb_id),
        source=Sources.TMDB.value,
        media_type=MediaTypes.TV.value,
        season_number=None,
        episode_number=None,
        library_media_type=MediaTypes.ANIME.value,
        defaults={
            "title": fallback_title,
            "image": fallback_image,
        },
    )
    tv = TV(
        user=user,
        item=tv_item,
        status=None,
        score=None,
        notes="",
        entry_source=MAL_EPISODE_BACKING_ENTRY_SOURCE,
    )
    TV.save_base(tv)
    return tv


def _get_or_create_tmdb_backing_season(
    user,
    tmdb_tv: TV,
    season_number: int,
) -> Season:
    """Return the user's TMDB anime-bucket Season under ``tmdb_tv``."""
    existing = (
        Season.objects.filter(
            user=user,
            related_tv=tmdb_tv,
            item__source=Sources.TMDB.value,
            item__media_type=MediaTypes.SEASON.value,
            item__media_id=tmdb_tv.item.media_id,
            item__season_number=season_number,
            item__episode_number=None,
            item__library_media_type=MediaTypes.ANIME.value,
        )
        .select_related("item")
        .order_by("id")
        .first()
    )
    if existing is not None:
        return existing

    season_item, _ = Item.objects.get_or_create(
        media_id=tmdb_tv.item.media_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.SEASON.value,
        season_number=season_number,
        episode_number=None,
        library_media_type=MediaTypes.ANIME.value,
        defaults={
            "title": tmdb_tv.item.title,
            "image": tmdb_tv.item.image,
        },
    )
    season = Season(
        user=user,
        item=season_item,
        related_tv=tmdb_tv,
        status=Status.PLANNING.value,
        score=None,
        notes="",
    )
    Season.save_base(season)
    return season


def _copy_tvdb_episode_to_tmdb(
    user,
    tvdb_tv: TV,
    tvdb_ep: Episode,
    *,
    tmdb_id: str,
    tmdb_season: int,
    tmdb_episode: int,
    dry_run: bool,
    stats: MigrationStats,
) -> None:
    """Copy a TVDB episode's rating and/or watch state onto the TMDB backing episode."""
    if dry_run:
        if tvdb_ep.rating_only:
            if tvdb_ep.score is not None:
                stats.tvdb_ratings_migrated += 1
        else:
            stats.tvdb_episodes_migrated += 1
            if tvdb_ep.score is not None:
                stats.tvdb_ratings_migrated += 1
        return

    tmdb_tv = _get_or_create_tmdb_backing_tv(
        user,
        tmdb_id,
        fallback_title=tvdb_tv.item.title,
        fallback_image=tvdb_tv.item.image,
    )
    tmdb_season_obj = _get_or_create_tmdb_backing_season(user, tmdb_tv, tmdb_season)
    tmdb_ep_item, _ = Item.objects.get_or_create(
        media_id=str(tmdb_id),
        source=Sources.TMDB.value,
        media_type=MediaTypes.EPISODE.value,
        season_number=tmdb_season,
        episode_number=tmdb_episode,
        library_media_type=MediaTypes.ANIME.value,
        defaults={
            "title": tvdb_ep.item.title or f"Episode {tmdb_episode}",
            "image": tvdb_ep.item.image or tmdb_tv.item.image,
        },
    )

    existing_plays = list(
        Episode.objects.filter(
            related_season=tmdb_season_obj,
            item__episode_number=tmdb_episode,
        ).order_by("-end_date", "-id"),
    )
    existing_rating_only = list(
        Episode.ratings.filter(
            related_season=tmdb_season_obj,
            item__episode_number=tmdb_episode,
            rating_only=True,
        ),
    )

    if tvdb_ep.rating_only:
        if tvdb_ep.score is None:
            return
        if existing_plays:
            if all(play.score is None for play in existing_plays):
                Episode.objects.filter(
                    pk__in=[play.pk for play in existing_plays],
                ).update(score=tvdb_ep.score, scored_at=tvdb_ep.scored_at)
                stats.tvdb_ratings_migrated += 1
            return
        if existing_rating_only:
            if all(row.score is None for row in existing_rating_only):
                Episode.ratings.filter(
                    pk__in=[row.pk for row in existing_rating_only],
                ).update(score=tvdb_ep.score, scored_at=tvdb_ep.scored_at)
                stats.tvdb_ratings_migrated += 1
            return
        Episode.ratings.create(
            related_season=tmdb_season_obj,
            item=tmdb_ep_item,
            status=Status.PLANNING.value,
            rating_only=True,
            score=tvdb_ep.score,
            scored_at=tvdb_ep.scored_at,
        )
        stats.tvdb_ratings_migrated += 1
        return

    if existing_plays:
        if tvdb_ep.score is not None and all(play.score is None for play in existing_plays):
            Episode.objects.filter(
                pk__in=[play.pk for play in existing_plays],
            ).update(score=tvdb_ep.score, scored_at=tvdb_ep.scored_at)
            stats.tvdb_ratings_migrated += 1
        return

    carried_score = tvdb_ep.score
    carried_scored_at = tvdb_ep.scored_at
    if carried_score is None and existing_rating_only:
        carried_score = existing_rating_only[0].score
        carried_scored_at = existing_rating_only[0].scored_at

    new_ep = Episode(
        related_season=tmdb_season_obj,
        item=tmdb_ep_item,
        end_date=tvdb_ep.end_date,
        start_date=tvdb_ep.start_date,
        status=tvdb_ep.status,
        notes=tvdb_ep.notes,
        entry_source=tvdb_ep.entry_source,
        dropped=tvdb_ep.dropped,
        rating_only=False,
        score=carried_score,
        scored_at=carried_scored_at,
    )
    Episode.save_base(new_ep)
    if existing_rating_only:
        Episode.ratings.filter(
            pk__in=[row.pk for row in existing_rating_only],
        ).delete()
    stats.tvdb_episodes_migrated += 1
    if tvdb_ep.score is not None:
        stats.tvdb_ratings_migrated += 1


def migrate_mal_anime_episode_backing(
    *,
    dry_run: bool = False,
    user_id: int | None = None,
    mapping_data: dict | None = None,
) -> MigrationStats:
    """Convert duplicate TMDB TV rows and transfer TVDB episode data onto TMDB backing."""
    stats = MigrationStats()
    if mapping_data is None:
        mapping_data = anime_mappings.fetch_mapping_data() or {}

    anime_qs = Anime.objects.filter(
        item__source=Sources.MAL.value,
        item__media_type=MediaTypes.ANIME.value,
        migrated_to_item__isnull=True,
    ).select_related("user", "item")
    if user_id is not None:
        anime_qs = anime_qs.filter(user_id=user_id)

    mal_items_by_user: dict[int, tuple[object, list[Item]]] = {}
    for anime in anime_qs:
        entry = mal_items_by_user.get(anime.user_id)
        if entry is None:
            mal_items_by_user[anime.user_id] = (anime.user, [anime.item])
        else:
            entry[1].append(anime.item)

    for user, mal_items in mal_items_by_user.values():
        stats.users_scanned += 1
        tmdb_ids, tvdb_ids, tvdb_to_tmdb = _collect_mapped_series_ids(
            mal_items,
            mapping_data,
        )

        with transaction.atomic():
            if tmdb_ids:
                tmdb_tvs = list(
                    TV.objects.filter(
                        user=user,
                        item__source=Sources.TMDB.value,
                        item__media_type=MediaTypes.TV.value,
                        item__media_id__in=tmdb_ids,
                    )
                    .select_related("item")
                    .order_by("id"),
                )
                for tv in tmdb_tvs:
                    if _convert_tmdb_tv_to_backing(tv, dry_run=dry_run):
                        stats.tmdb_tv_converted += 1

            if tvdb_ids:
                tvdb_tvs = list(
                    TV.objects.filter(
                        user=user,
                        item__source=Sources.TVDB.value,
                        item__media_type=MediaTypes.TV.value,
                        item__media_id__in=tvdb_ids,
                    )
                    .select_related("item")
                    .order_by("id"),
                )
                for tvdb_tv in tvdb_tvs:
                    tvdb_id = str(tvdb_tv.item.media_id)
                    candidate_tmdbs = set(tvdb_to_tmdb.get(tvdb_id, ()))
                    tvdb_episodes = list(
                        Episode.ratings.filter(
                            related_season__related_tv=tvdb_tv,
                        )
                        .select_related("item", "related_season__item")
                        .order_by("id"),
                    )
                    migrated_all = True
                    for tvdb_ep in tvdb_episodes:
                        if (
                            tvdb_ep.item is None
                            or tvdb_ep.item.season_number is None
                            or tvdb_ep.item.episode_number is None
                        ):
                            migrated_all = False
                            stats.tvdb_episodes_unmapped += 1
                            continue
                        resolved = _resolve_tvdb_episode_to_tmdb(
                            mapping_data,
                            tvdb_id,
                            tvdb_ep.item.season_number,
                            tvdb_ep.item.episode_number,
                            candidate_tmdbs,
                        )
                        if resolved is None:
                            migrated_all = False
                            stats.tvdb_episodes_unmapped += 1
                            continue
                        tmdb_id, tmdb_season, tmdb_episode = resolved
                        _copy_tvdb_episode_to_tmdb(
                            user,
                            tvdb_tv,
                            tvdb_ep,
                            tmdb_id=tmdb_id,
                            tmdb_season=tmdb_season,
                            tmdb_episode=tmdb_episode,
                            dry_run=dry_run,
                            stats=stats,
                        )

                    has_independent_tracking = (
                        tvdb_tv.score is not None or bool((tvdb_tv.notes or "").strip())
                    )
                    if (
                        migrated_all
                        and not has_independent_tracking
                        and (
                            tvdb_tv.entry_source != MAL_EPISODE_BACKING_ENTRY_SOURCE
                            or tvdb_tv.status is not None
                        )
                    ):
                        if not dry_run:
                            TV.objects.filter(pk=tvdb_tv.pk).update(
                                entry_source=MAL_EPISODE_BACKING_ENTRY_SOURCE,
                                status=None,
                            )
                        stats.tvdb_tv_hidden += 1

    return stats


class Command(BaseCommand):
    """Convert duplicate TMDB/TVDB TV rows for tracked MAL anime into TMDB backing."""

    help = (
        "Convert duplicate TMDB TV rows mapped to tracked MAL anime into hidden "
        "mal_episode_backing rows and migrate TVDB episode ratings/watches onto TMDB."
    )

    def add_arguments(self, parser):
        """Register CLI flags."""
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would change without writing to the database.",
        )
        parser.add_argument(
            "--user-id",
            type=int,
            default=None,
            help="Limit migration to a single user ID.",
        )

    def handle(self, *args, **options):
        """Run the migration command."""
        dry_run = bool(options["dry_run"])
        user_id = options["user_id"]
        stats = migrate_mal_anime_episode_backing(
            dry_run=dry_run,
            user_id=user_id,
        )
        prefix = "[dry-run] " if dry_run else ""
        self.stdout.write(
            f"{prefix}users_scanned={stats.users_scanned} "
            f"tmdb_tv_converted={stats.tmdb_tv_converted} "
            f"tvdb_episodes_migrated={stats.tvdb_episodes_migrated} "
            f"tvdb_ratings_migrated={stats.tvdb_ratings_migrated} "
            f"tvdb_tv_hidden={stats.tvdb_tv_hidden} "
            f"tvdb_episodes_unmapped={stats.tvdb_episodes_unmapped}",
        )
