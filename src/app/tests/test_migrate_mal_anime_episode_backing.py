"""Tests for the migrate_mal_anime_episode_backing management command."""

from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from django.utils import timezone

from app.management.commands.migrate_mal_anime_episode_backing import (
    migrate_mal_anime_episode_backing,
)
from app.media_list_filters import MediaListFilters, get_media_list_entries
from app.metadata_sync_views import _build_flat_anime_episode_preview
from app.models import (
    TV,
    Anime,
    Episode,
    Item,
    MediaTypes,
    Season,
    Sources,
    Status,
)
from app.models.tv import MAL_EPISODE_BACKING_ENTRY_SOURCE


class MigrateMalAnimeEpisodeBackingTests(TestCase):
    """Verify TMDB duplicate conversion and TVDB->TMDB episode/rating transfer."""

    ANIBRIDGE = {
        "tmdb_show:13916:s1": {"mal:1535": {"1-37": "1-37"}},
        "tvdb_show:79481:s1": {
            "mal:1535": {"1-37": "1-37"},
            "tmdb_show:13916:s1": {"1-37": "1-37"},
        },
    }
    TMDB_BUNDLE = {
        "media_id": "13916",
        "title": "Death Note",
        "related": {"seasons": [{"season_number": 1, "episode_count": 37}]},
        "season/1": {
            "season_title": "Season 1",
            "episodes": [
                {"episode_number": 5, "name": "Tactics"},
                {"episode_number": 6, "name": "Unraveling"},
            ],
        },
    }

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="mal-migrator",
            password="pw",
            anime_enabled=True,
        )
        self.mal_item = Item.objects.create(
            media_id="1535",
            source=Sources.MAL.value,
            media_type=MediaTypes.ANIME.value,
            library_media_type=MediaTypes.ANIME.value,
            title="Death Note",
            image="/dn-mal.jpg",
        )
        self.anime = Anime.objects.create(
            user=self.user,
            item=self.mal_item,
            status=Status.IN_PROGRESS.value,
            progress=5,
        )

    def _preview_episodes(self):
        request = RequestFactory().get("/details/mal/anime/1535/")
        request.user = self.user
        base_metadata = {
            "media_id": "1535",
            "source": Sources.MAL.value,
            "media_type": MediaTypes.ANIME.value,
            "details": {"episodes": 37},
        }
        with (
            patch(
                "integrations.webhooks.anime_mappings.fetch_mapping_data",
                return_value=self.ANIBRIDGE,
            ),
            patch(
                "app.services.metadata_resolution.resolve_provider_media_id",
                return_value="13916",
            ),
            patch(
                "app.providers.services.get_media_metadata",
                return_value=self.TMDB_BUNDLE,
            ),
            patch("app.providers.tmdb.get_tvdb_episode_image_map", return_value={}),
            patch("app.helpers.get_tmdb_backdrop_image", return_value=None),
        ):
            return _build_flat_anime_episode_preview(
                request,
                detail_item=self.mal_item,
                media_id="1535",
                base_metadata=base_metadata,
            )

    def test_converts_duplicate_tmdb_tv_to_hidden_backing_preserving_ratings(self):
        """Duplicate TMDB TV row becomes mal_episode_backing while keeping ratings visible."""
        tmdb_tv_item = Item.objects.create(
            media_id="13916",
            source=Sources.TMDB.value,
            media_type=MediaTypes.TV.value,
            library_media_type=MediaTypes.ANIME.value,
            title="Death Note",
            image="/dn.jpg",
        )
        tmdb_tv = TV.objects.create(
            user=self.user,
            item=tmdb_tv_item,
            status=Status.IN_PROGRESS.value,
        )
        season_item = Item.objects.create(
            media_id="13916",
            source=Sources.TMDB.value,
            media_type=MediaTypes.SEASON.value,
            season_number=1,
            library_media_type=MediaTypes.ANIME.value,
            title="Death Note",
            image="/dn-s1.jpg",
        )
        season = Season(
            user=self.user,
            item=season_item,
            related_tv=tmdb_tv,
            status=Status.IN_PROGRESS.value,
        )
        Season.save_base(season)

        ep5_item = Item.objects.create(
            media_id="13916",
            source=Sources.TMDB.value,
            media_type=MediaTypes.EPISODE.value,
            season_number=1,
            episode_number=5,
            library_media_type=MediaTypes.ANIME.value,
            title="Tactics",
        )
        ep6_item = Item.objects.create(
            media_id="13916",
            source=Sources.TMDB.value,
            media_type=MediaTypes.EPISODE.value,
            season_number=1,
            episode_number=6,
            library_media_type=MediaTypes.ANIME.value,
            title="Unraveling",
        )
        watched_ep = Episode(
            related_season=season,
            item=ep5_item,
            status=Status.COMPLETED.value,
            end_date=timezone.now(),
            score=Decimal("9.0"),
        )
        Episode.save_base(watched_ep)
        Episode.ratings.create(
            related_season=season,
            item=ep6_item,
            status=Status.PLANNING.value,
            rating_only=True,
            score=Decimal("8.0"),
        )

        # Before migration, both MAL and TMDB show up in Anime library.
        _, before_total = get_media_list_entries(
            self.user,
            MediaTypes.ANIME.value,
            MediaListFilters(),
        )
        self.assertEqual(before_total, 2)

        with patch("integrations.anime_mapping.resolve_provider_id", return_value=None):
            # Dry run changes nothing.
            dry_stats = migrate_mal_anime_episode_backing(
                dry_run=True,
                mapping_data=self.ANIBRIDGE,
            )
            self.assertEqual(dry_stats.tmdb_tv_converted, 1)
            tmdb_tv.refresh_from_db()
            self.assertEqual(tmdb_tv.status, Status.IN_PROGRESS.value)

            # Real run converts TMDB TV row to hidden backing.
            stats = migrate_mal_anime_episode_backing(mapping_data=self.ANIBRIDGE)
            self.assertEqual(stats.tmdb_tv_converted, 1)

            # Second run is idempotent.
            second_stats = migrate_mal_anime_episode_backing(mapping_data=self.ANIBRIDGE)
            self.assertEqual(second_stats.tmdb_tv_converted, 0)

        tmdb_tv.refresh_from_db()
        self.assertEqual(tmdb_tv.entry_source, MAL_EPISODE_BACKING_ENTRY_SOURCE)
        self.assertIsNone(tmdb_tv.status)
        self.assertEqual(tmdb_tv.item.library_media_type, MediaTypes.ANIME.value)
        # Season.get_tv() reuses the backing TV row.
        self.assertEqual(season.get_tv().pk, tmdb_tv.pk)

        # Anime library shows ONLY the MAL entry; TV library shows 0 entries.
        anime_entries, anime_total = get_media_list_entries(
            self.user,
            MediaTypes.ANIME.value,
            MediaListFilters(),
        )
        _, tv_total = get_media_list_entries(
            self.user,
            MediaTypes.TV.value,
            MediaListFilters(),
        )
        self.assertEqual(anime_total, 1)
        self.assertEqual(anime_entries[0].item.source, Sources.MAL.value)
        self.assertEqual(tv_total, 0)

        # Episode ratings remain visible on /details/mal/anime/1535/.
        preview = self._preview_episodes()
        by_ep = {row["episode_number"]: row for row in preview}
        self.assertEqual(by_ep[5]["history"][0].score, Decimal("9.0"))
        self.assertEqual(by_ep[6]["unwatched_score"], Decimal("8.0"))
        self.assertEqual(by_ep[5]["rating_season_id"], season.id)
        self.assertEqual(by_ep[6]["rating_season_id"], season.id)

    def test_migrates_tvdb_episode_ratings_and_watches_to_tmdb_backing(self):
        """TVDB episode watches & ratings transfer cleanly to TMDB on the MAL page."""
        tvdb_tv_item = Item.objects.create(
            media_id="79481",
            source=Sources.TVDB.value,
            media_type=MediaTypes.TV.value,
            library_media_type=MediaTypes.ANIME.value,
            title="Death Note",
            image="/dn-tvdb.jpg",
        )
        tvdb_tv = TV.objects.create(
            user=self.user,
            item=tvdb_tv_item,
            status=Status.IN_PROGRESS.value,
        )
        tvdb_season_item = Item.objects.create(
            media_id="79481",
            source=Sources.TVDB.value,
            media_type=MediaTypes.SEASON.value,
            season_number=1,
            library_media_type=MediaTypes.ANIME.value,
            title="Death Note",
            image="/dn-tvdb-s1.jpg",
        )
        tvdb_season = Season(
            user=self.user,
            item=tvdb_season_item,
            related_tv=tvdb_tv,
            status=Status.IN_PROGRESS.value,
        )
        Season.save_base(tvdb_season)

        tvdb_ep5_item = Item.objects.create(
            media_id="79481",
            source=Sources.TVDB.value,
            media_type=MediaTypes.EPISODE.value,
            season_number=1,
            episode_number=5,
            library_media_type=MediaTypes.ANIME.value,
            title="Tactics",
        )
        tvdb_ep6_item = Item.objects.create(
            media_id="79481",
            source=Sources.TVDB.value,
            media_type=MediaTypes.EPISODE.value,
            season_number=1,
            episode_number=6,
            library_media_type=MediaTypes.ANIME.value,
            title="Unraveling",
        )
        watched_at = timezone.now()
        tvdb_ep5 = Episode(
            related_season=tvdb_season,
            item=tvdb_ep5_item,
            status=Status.COMPLETED.value,
            end_date=watched_at,
            score=Decimal("9.5"),
        )
        Episode.save_base(tvdb_ep5)
        Episode.ratings.create(
            related_season=tvdb_season,
            item=tvdb_ep6_item,
            status=Status.PLANNING.value,
            rating_only=True,
            score=Decimal("7.5"),
        )

        with (
            patch(
                "integrations.webhooks.anime_mappings.fetch_mapping_data",
                return_value=self.ANIBRIDGE,
            ),
            patch("integrations.anime_mapping.resolve_provider_id", return_value=None),
        ):
            call_command("migrate_mal_anime_episode_backing")
            # Re-running is idempotent (no duplicate TMDB plays).
            second_stats = migrate_mal_anime_episode_backing(mapping_data=self.ANIBRIDGE)

        self.assertEqual(second_stats.tvdb_episodes_migrated, 0)
        self.assertEqual(second_stats.tvdb_ratings_migrated, 0)
        self.assertEqual(second_stats.tvdb_tv_hidden, 0)

        # Orphaned TVDB TV row is hidden from library lists.
        tvdb_tv.refresh_from_db()
        self.assertEqual(tvdb_tv.entry_source, MAL_EPISODE_BACKING_ENTRY_SOURCE)
        self.assertIsNone(tvdb_tv.status)

        # TMDB backing TV row exists with both migrated episodes.
        tmdb_tv = TV.objects.get(
            user=self.user,
            item__source=Sources.TMDB.value,
            item__media_id="13916",
            item__library_media_type=MediaTypes.ANIME.value,
        )
        self.assertEqual(tmdb_tv.entry_source, MAL_EPISODE_BACKING_ENTRY_SOURCE)
        self.assertIsNone(tmdb_tv.status)

        self.assertEqual(
            Episode.objects.filter(
                related_season__related_tv=tmdb_tv,
                item__source=Sources.TMDB.value,
                item__episode_number=5,
            ).count(),
            1,
        )
        migrated_ep5 = Episode.objects.get(
            related_season__related_tv=tmdb_tv,
            item__episode_number=5,
        )
        self.assertEqual(migrated_ep5.score, Decimal("9.5"))
        self.assertEqual(migrated_ep5.end_date, watched_at)

        migrated_ep6 = Episode.ratings.get(
            related_season__related_tv=tmdb_tv,
            item__episode_number=6,
            rating_only=True,
        )
        self.assertEqual(migrated_ep6.score, Decimal("7.5"))

        # Anime library shows ONLY the single MAL entry (0 TMDB / TVDB duplicates).
        anime_entries, anime_total = get_media_list_entries(
            self.user,
            MediaTypes.ANIME.value,
            MediaListFilters(),
        )
        _, tv_total = get_media_list_entries(
            self.user,
            MediaTypes.TV.value,
            MediaListFilters(),
        )
        self.assertEqual(anime_total, 1)
        self.assertEqual(anime_entries[0].item.source, Sources.MAL.value)
        self.assertEqual(tv_total, 0)

        # Both migrated ratings show up on /details/mal/anime/1535/.
        preview = self._preview_episodes()
        by_ep = {row["episode_number"]: row for row in preview}
        self.assertEqual(by_ep[5]["source"], Sources.TMDB.value)
        self.assertEqual(by_ep[5]["history"][0].score, Decimal("9.5"))
        self.assertEqual(by_ep[6]["unwatched_score"], Decimal("7.5"))
