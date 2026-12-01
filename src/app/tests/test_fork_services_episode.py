from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from app import fork_services_episode
from app.models import MediaTypes, Sources


class ResolveOrCreateSeasonMalformedMetadataTests(TestCase):
    """Regression test for #957: malformed provider metadata must not leak
    a raw AttributeError ("'list' object has no attribute 'get'").
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="owner")

    def test_list_season_payload_does_not_raise(self):
        with patch(
            "app.fork_services_episode.services.get_media_metadata",
            return_value={
                "season/1": ["not", "a", "dict"],
                "title": "Show",
                "image": "/show.jpg",
            },
        ):
            season = fork_services_episode.resolve_or_create_season(
                self.user,
                media_id="show",
                source=Sources.TMDB.value,
                season_number=1,
            )

        self.assertIsNotNone(season)
        self.assertEqual(season.item.media_type, MediaTypes.SEASON.value)
        self.assertEqual(season.item.title, "Show")
        self.assertEqual(season.item.image, "/show.jpg")

    def test_missing_season_key_does_not_raise(self):
        with patch(
            "app.fork_services_episode.services.get_media_metadata",
            return_value={"title": "Show", "image": "/show.jpg"},
        ):
            season = fork_services_episode.resolve_or_create_season(
                self.user,
                media_id="show",
                source=Sources.TMDB.value,
                season_number=1,
            )

        self.assertIsNotNone(season)
        self.assertEqual(season.item.title, "Show")
        self.assertEqual(season.item.image, "/show.jpg")

    def test_flat_anime_preview_candidates_prefer_tmdb_over_tvdb(self):
        from app.metadata_sync_views import _flat_anime_episode_preview_candidates
        from app.models import Sources

        self.user.anime_metadata_source_default = Sources.MAL.value
        self.user.save(update_fields=["anime_metadata_source_default"])
        with patch(
            "app.services.metadata_resolution.provider_is_enabled",
            return_value=True,
        ):
            candidates = _flat_anime_episode_preview_candidates(self.user)
        self.assertEqual(candidates, [Sources.TMDB.value, Sources.TVDB.value])

    def test_episode_save_from_mal_anime_details_keeps_tmdb_source_and_anime_bucket(
        self,
    ):
        from django.urls import reverse

        from app.models import TV, Episode, Item, MediaTypes, Sources

        self.client.force_login(self.user)
        season_payload = {
            "title": "Death Note",
            "image": "/show.jpg",
            "season/1": {
                "image": "/season.jpg",
                "episodes": [
                    {
                        "episode_number": 5,
                        "name": "Tactics",
                        "air_date": "2006-11-01",
                        "runtime": 23,
                    },
                ],
            },
        }
        with (
            patch(
                "app.save_views.resolve_episode_coordinate",
                return_value=None,
            ) as mock_coord,
            patch(
                "app.providers.services.get_media_metadata",
                return_value=season_payload,
            ),
        ):
            response = self.client.post(
                f"{reverse('episode_save')}?next=/details/mal/anime/1535/",
                {
                    "media_id": "13916",
                    "season_number": "1",
                    "episode_number": "5",
                    "source": Sources.TMDB.value,
                    "status": "Completed",
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(mock_coord.call_args.args[1], Sources.TMDB.value)
        episode = Episode.objects.get(
            related_season__user=self.user,
            item__media_id="13916",
            item__source=Sources.TMDB.value,
            item__season_number=1,
            item__episode_number=5,
        )
        self.assertEqual(episode.related_season.item.library_media_type, MediaTypes.ANIME.value)
        self.assertEqual(
            episode.related_season.related_tv.item.library_media_type,
            MediaTypes.ANIME.value,
        )
        self.assertFalse(
            Item.objects.filter(
                media_id="13916",
                source=Sources.TMDB.value,
                media_type=MediaTypes.TV.value,
                library_media_type=MediaTypes.TV.value,
            ).exists(),
        )
        self.assertEqual(
            TV.objects.filter(user=self.user, item__media_id="13916").count(),
            1,
        )
        self.assertFalse(
            Item.objects.filter(source=Sources.TVDB.value).exists(),
        )

    def test_episode_track_form_preserves_anime_bucket_for_preview_dicts(self):
        from django.test import RequestFactory

        from app.models import MediaTypes, Sources
        from app.templatetags.track_tags import episode_track_form

        request = RequestFactory().get("/details/mal/anime/1535/")
        media = {"media_id": "1535", "source": Sources.MAL.value}
        episode = {
            "media_id": "13916",
            "source": Sources.TMDB.value,
            "season_number": 1,
            "episode_number": 5,
            "library_media_type": MediaTypes.ANIME.value,
        }
        form = episode_track_form({"request": request}, media, episode)
        self.assertEqual(form["hidden"]["media_id"], "13916")
        self.assertEqual(form["hidden"]["source"], Sources.TMDB.value)
        self.assertEqual(form["hidden"]["season_number"], "1")
        self.assertEqual(form["hidden"]["episode_number"], "5")
        self.assertEqual(form["hidden"]["library_media_type"], MediaTypes.ANIME.value)

    def test_rating_episode_on_grouped_anime_creates_zero_duplicate_tv_entries(self):
        from django.urls import reverse

        from app.models import TV, Episode, Item, MediaTypes, Sources, Status

        self.user.anime_enabled = True
        self.user.save(update_fields=["anime_enabled"])
        anime_tv_item = Item.objects.create(
            media_id="13916",
            source=Sources.TMDB.value,
            media_type=MediaTypes.TV.value,
            library_media_type=MediaTypes.ANIME.value,
            title="Death Note",
            image="/dn.jpg",
        )
        TV.objects.create(
            user=self.user,
            item=anime_tv_item,
            status=Status.IN_PROGRESS.value,
        )
        season_payload = {
            "title": "Death Note",
            "image": "/dn.jpg",
            "max_progress": 37,
            "season/1": {
                "image": "/dn-s1.jpg",
                "episodes": [
                    {
                        "episode_number": 5,
                        "name": "Tactics",
                        "air_date": "2006-11-01",
                        "runtime": 23,
                    },
                ],
            },
        }
        with patch(
            "app.providers.services.get_media_metadata",
            return_value=season_payload,
        ):
            season = fork_services_episode.resolve_or_create_season(
                self.user,
                media_id="13916",
                source=Sources.TMDB.value,
                season_number=1,
            )
            self.client.force_login(self.user)
            response = self.client.post(
                reverse("update_episode_score", args=[season.id, 5]),
                {"score": "9"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(season.item.library_media_type, MediaTypes.ANIME.value)
        self.assertEqual(
            TV.objects.filter(user=self.user, item__media_id="13916").count(),
            1,
        )
        self.assertFalse(
            Item.objects.filter(
                media_id="13916",
                media_type=MediaTypes.TV.value,
            )
            .exclude(library_media_type=MediaTypes.ANIME.value)
            .exists(),
        )
        self.assertFalse(Item.objects.filter(source=Sources.TVDB.value).exists())
        rated = Episode.ratings.get(
            related_season=season,
            item__episode_number=5,
        )
        self.assertEqual(rated.score, 9)
        self.assertEqual(rated.item.library_media_type, MediaTypes.ANIME.value)

    def test_mal_anime_lifecycle_keeps_single_mal_entry_in_anime_library(self):
        """Rating, completing, and watching/rating episodes keeps only 1 MAL entry."""
        from django.urls import reverse

        from app.media_list_filters import MediaListFilters, get_media_list_entries
        from app.models import Anime, Episode, Item, MediaTypes, Sources, Status

        self.user.anime_enabled = True
        self.user.group_scrobbled_anime = True
        self.user.save(update_fields=["anime_enabled", "group_scrobbled_anime"])
        mal_item = Item.objects.create(
            media_id="1535",
            source=Sources.MAL.value,
            media_type=MediaTypes.ANIME.value,
            library_media_type=MediaTypes.ANIME.value,
            title="Death Note",
            image="/dn-mal.jpg",
        )
        anime = Anime.objects.create(
            user=self.user,
            item=mal_item,
            status=Status.IN_PROGRESS.value,
            progress=4,
        )
        anibridge = {"tmdb_show:13916:s1": {"mal:1535": {"1-37": "1-37"}}}
        season_payload = {
            "title": "Death Note",
            "image": "/dn.jpg",
            "max_progress": 37,
            "season/1": {
                "image": "/dn-s1.jpg",
                "episodes": [
                    {
                        "episode_number": 5,
                        "name": "Tactics",
                        "air_date": "2006-11-01",
                        "runtime": 23,
                    },
                ],
            },
        }
        self.client.force_login(self.user)
        with (
            patch(
                "integrations.webhooks.anime_mappings.fetch_mapping_data",
                return_value=anibridge,
            ),
            patch(
                "app.save_views.resolve_episode_coordinate",
                return_value=None,
            ),
            patch(
                "app.providers.services.get_media_metadata",
                return_value=season_payload,
            ),
        ):
            # 1. Rate the MAL anime show.
            score_resp = self.client.post(
                reverse("update_media_score", args=[MediaTypes.ANIME.value, anime.id]),
                {"score": "9"},
            )
            self.assertEqual(score_resp.status_code, 200)

            # 2. Change status to Completed.
            anime.refresh_from_db()
            anime.status = Status.COMPLETED.value
            anime.save()

            # 3. Watch and rate an episode from /details/mal/anime/1535/.
            ep_resp = self.client.post(
                f"{reverse('episode_save')}?next=/details/mal/anime/1535/",
                {
                    "media_id": "13916",
                    "season_number": "1",
                    "episode_number": "5",
                    "source": Sources.TMDB.value,
                    "status": "Completed",
                    "score": "8",
                },
            )
            self.assertEqual(ep_resp.status_code, 302)

            # Anime library query must show ONLY the single MAL entry (0 TMDB duplicates).
            anime_entries, anime_total = get_media_list_entries(
                self.user,
                MediaTypes.ANIME.value,
                MediaListFilters(),
            )
            tv_entries, tv_total = get_media_list_entries(
                self.user,
                MediaTypes.TV.value,
                MediaListFilters(),
            )

        self.assertEqual(anime_total, 1)
        self.assertEqual(len(anime_entries), 1)
        self.assertEqual(anime_entries[0].item.source, Sources.MAL.value)
        self.assertEqual(anime_entries[0].item.media_id, "1535")
        self.assertEqual(tv_total, 0)
        self.assertEqual(len(tv_entries), 0)
        self.assertTrue(
            Episode.objects.filter(
                related_season__user=self.user,
                item__media_id="13916",
                item__source=Sources.TMDB.value,
                item__episode_number=5,
                score=8,
            ).exists(),
        )

    def test_mal_episode_preview_slices_tmdb_episodes_by_anibridge_cour(self):
        """Multi-cour MAL page displays only the TMDB episodes mapped to that MAL cour."""
        from django.test import RequestFactory

        from app.metadata_sync_views import _build_flat_anime_episode_preview
        from app.models import Item, MediaTypes, Sources

        mal_item = Item.objects.create(
            media_id="200",
            source=Sources.MAL.value,
            media_type=MediaTypes.ANIME.value,
            library_media_type=MediaTypes.ANIME.value,
            title="Multi-Cour Part 2",
        )
        anibridge = {
            "tmdb_show:12345:s1": {
                "mal:100": {"1-2": "1-2"},
                "mal:200": {"3-4": "1-2"},
            },
        }
        tmdb_bundle = {
            "media_id": "12345",
            "title": "Multi-Cour Show",
            "related": {"seasons": [{"season_number": 1, "episode_count": 4}]},
            "season/1": {
                "season_title": "Season 1",
                "episodes": [
                    {"episode_number": 1, "name": "Cour 1 Ep 1"},
                    {"episode_number": 2, "name": "Cour 1 Ep 2"},
                    {"episode_number": 3, "name": "Cour 2 Ep 1"},
                    {"episode_number": 4, "name": "Cour 2 Ep 2"},
                ],
            },
        }
        request = RequestFactory().get("/details/mal/anime/200/")
        request.user = self.user
        base_metadata = {
            "media_id": "200",
            "source": Sources.MAL.value,
            "media_type": MediaTypes.ANIME.value,
            "details": {"episodes": 2},
        }
        with (
            patch(
                "integrations.webhooks.anime_mappings.fetch_mapping_data",
                return_value=anibridge,
            ),
            patch(
                "app.services.metadata_resolution.resolve_provider_media_id",
                return_value="12345",
            ),
            patch(
                "app.providers.services.get_media_metadata",
                return_value=tmdb_bundle,
            ),
            patch(
                "app.providers.tmdb.get_tvdb_episode_image_map",
                return_value={},
            ),
            patch(
                "app.helpers.get_tmdb_backdrop_image",
                return_value=None,
            ),
        ):
            episodes = _build_flat_anime_episode_preview(
                request,
                detail_item=mal_item,
                media_id="200",
                base_metadata=base_metadata,
            )

        self.assertIsNotNone(episodes)
        self.assertEqual([ep["title"] for ep in episodes], ["Cour 2 Ep 1", "Cour 2 Ep 2"])
        self.assertEqual([ep["episode_number"] for ep in episodes], [3, 4])
        self.assertEqual([ep["display_episode_number"] for ep in episodes], [1, 2])
        self.assertTrue(all(ep["source"] == Sources.TMDB.value for ep in episodes))
        self.assertTrue(
            all(ep["library_media_type"] == MediaTypes.ANIME.value for ep in episodes),
        )
