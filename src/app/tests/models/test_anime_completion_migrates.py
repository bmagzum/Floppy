from contextlib import ExitStack
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from app.models import Anime, Item, MediaTypes, Sources, Status
from app.services.anime_migration import AnimeMigrationError

META = {"max_progress": 13, "episodes": []}


class AnimeCompletionAutoMigrateTests(TestCase):
    """Completing a flat MAL anime migrates it when conversion is enabled."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="a",
            password="x",
            group_scrobbled_anime=True,
        )
        self.item = Item.objects.create(
            media_id="10087",
            source=Sources.MAL.value,
            media_type=MediaTypes.ANIME.value,
            title="Fate/Zero",
        )

    def _make(self, status=Status.PLANNING.value):
        with patch("app.providers.services.get_media_metadata", return_value=META):
            return Anime.objects.create(item=self.item, user=self.user, status=status)

    def _env(self, stack, *, series_id="275798", migrate_side_effect=None):
        """Enter the shared patches and return the migrate mock."""
        stack.enter_context(
            patch("app.providers.services.get_media_metadata", return_value=META),
        )
        stack.enter_context(
            patch(
                "app.services.metadata_resolution.provider_is_enabled",
                return_value=True,
            ),
        )
        stack.enter_context(
            patch(
                "app.services.metadata_resolution.metadata_default_source",
                return_value=Sources.TVDB.value,
            ),
        )
        stack.enter_context(
            patch(
                "integrations.anime_mapping.resolve_provider_series_id",
                return_value=series_id,
            ),
        )
        return stack.enter_context(
            patch(
                "app.services.anime_migration.migrate_flat_anime_to_grouped",
                side_effect=migrate_side_effect,
            ),
        )

    def test_completing_flat_mal_anime_keeps_single_mal_entry(self):
        """Completing a MAL anime must never create a duplicate TMDB/TVDB Anime entry."""
        anime = self._make()
        with ExitStack() as stack:
            migrate = self._env(stack)
            anime.status = Status.COMPLETED.value
            anime.save()
        migrate.assert_not_called()
        anime.refresh_from_db()
        self.assertEqual(anime.status, Status.COMPLETED.value)
        self.assertIsNone(anime.migrated_to_item_id)

    def test_no_migration_without_conversion_opt_in(self):
        """Completing a MAL entry must not silently switch its provider."""
        self.user.group_scrobbled_anime = False
        self.user.save(update_fields=["group_scrobbled_anime"])
        anime = self._make()
        with ExitStack() as stack:
            migrate = self._env(stack)
            anime.status = Status.COMPLETED.value
            anime.save()
        migrate.assert_not_called()
        anime.refresh_from_db()
        self.assertEqual(anime.status, Status.COMPLETED.value)
        self.assertIsNone(anime.migrated_to_item_id)

    def test_no_migration_without_provider_mapping(self):
        anime = self._make()
        with ExitStack() as stack:
            migrate = self._env(stack, series_id=None)
            anime.status = Status.COMPLETED.value
            anime.save()
        migrate.assert_not_called()

    def test_no_migration_when_not_completed(self):
        anime = self._make()
        with ExitStack() as stack:
            migrate = self._env(stack)
            anime.status = Status.PAUSED.value
            anime.save()
        migrate.assert_not_called()

    def test_migration_error_is_non_fatal(self):
        anime = self._make()
        with ExitStack() as stack:
            self._env(
                stack, migrate_side_effect=AnimeMigrationError("no mapping season")
            )
            anime.status = Status.COMPLETED.value
            anime.save()  # must not raise
        anime.refresh_from_db()
        self.assertEqual(anime.status, Status.COMPLETED.value)

    def test_completing_flat_mal_anime_does_not_spawn_tv_or_episode_duplicates(self):
        """Marking a MAL entry Completed leaves it strictly on source='mal'."""
        from app.models import TV

        anime = self._make()
        with patch("app.providers.services.get_media_metadata", return_value=META):
            anime.status = Status.COMPLETED.value
            anime.save()

        anime.refresh_from_db()
        self.assertEqual(anime.status, Status.COMPLETED.value)
        self.assertIsNone(anime.migrated_to_item_id)
        self.assertFalse(TV.objects.filter(user=self.user).exists())

    def test_already_migrated_not_remigrated(self):
        other = Item.objects.create(
            media_id="275798",
            source=Sources.TVDB.value,
            media_type=MediaTypes.TV.value,
            title="Fate/Zero",
        )
        anime = self._make()
        anime.migrated_to_item = other
        with patch("app.providers.services.get_media_metadata", return_value=META):
            anime.save()

        with ExitStack() as stack:
            migrate = self._env(stack)
            anime.status = Status.COMPLETED.value
            anime.save()
        migrate.assert_not_called()

    def test_explicit_migrate_completed_flat_anime_prefers_tmdb_over_tvdb(self):
        anime = self._make()
        with ExitStack() as stack:
            migrate = self._env(stack)
            stack.enter_context(
                patch(
                    "app.services.metadata_resolution.metadata_default_source",
                    return_value=Sources.MAL.value,
                ),
            )
            anime._migrate_completed_flat_anime()
        migrate.assert_called_once()
        args, _ = migrate.call_args
        self.assertEqual(args[0], self.user)
        self.assertEqual(args[1], self.item)
        self.assertEqual(args[2], Sources.TMDB.value)
