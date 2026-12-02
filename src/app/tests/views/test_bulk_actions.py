from django.contrib.auth import get_user_model
from django.http import QueryDict
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from app.bulk_actions import posted_item_ids
from app.models import (
    CollectionEntry,
    Episode,
    Item,
    MediaTypes,
    Movie,
    Sources,
    Status,
)


class PostedItemIdsTests(SimpleTestCase):
    """Test the shared item-id payload parser."""

    def test_accepts_one_field_per_id_or_comma_joined_ids(self):
        data = QueryDict("item_ids=3,4,4&item_ids[]=5&item_ids[]=bad&item_ids[]=-1")

        self.assertEqual(posted_item_ids(data), [3, 4, 5])


class BulkStatusViewTests(TestCase):
    """Test item-based bulk status updates."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="bulk-status-user",
            password="test-password",
        )
        self.client.login(username="bulk-status-user", password="test-password")
        self.existing_item = Item.objects.create(
            media_id="existing-movie",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Existing Movie",
        )
        self.missing_tracker_item = Item.objects.create(
            media_id="missing-movie",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Missing Tracker Movie",
        )
        self.episode_item = Item.objects.create(
            media_id="episode-show",
            source=Sources.TMDB.value,
            media_type=MediaTypes.EPISODE.value,
            season_number=1,
            episode_number=1,
            title="Episode",
        )
        Movie.objects.create(
            item=self.existing_item,
            user=self.user,
            status=Status.IN_PROGRESS.value,
        )

    def _post(self, item_ids, status=Status.PAUSED.value):
        # A plain dict with a list value, not a QueryDict: the test client's
        # multipart encoder iterates data.items(), and QueryDict.items()
        # yields only the last value per key, so every id but the last would
        # be dropped before the request was sent.
        payload = {
            "item_ids": [str(item_id) for item_id in item_ids],
            "status": status,
        }
        return self.client.post(reverse("bulk_status_update"), payload)

    def test_updates_existing_creates_missing_and_skips_episode(self):
        response = self._post(
            [self.existing_item.id, self.missing_tracker_item.id, self.episode_item.id],
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["updated"], 1)
        self.assertEqual(response.json()["created"], 1)
        self.assertEqual(response.json()["skipped"], 1)
        self.assertEqual(
            Movie.objects.get(item=self.existing_item, user=self.user).status,
            Status.PAUSED.value,
        )
        self.assertTrue(
            Movie.objects.filter(
                item=self.missing_tracker_item,
                user=self.user,
                status=Status.PAUSED.value,
            ).exists(),
        )
        self.assertFalse(Episode.objects.filter(item=self.episode_item).exists())

    def test_clears_status(self):
        response = self._post([self.existing_item.id], status="no_status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["updated"], 1)
        self.assertIsNone(
            Movie.objects.get(item=self.existing_item, user=self.user).status,
        )

    def test_rejects_invalid_status(self):
        response = self._post([self.existing_item.id], status="invalid")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])

    def test_reports_unknown_items_as_skipped(self):
        response = self._post([self.existing_item.id, 999999])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["updated"], 1)
        self.assertEqual(response.json()["skipped"], 1)

    def test_accepts_a_selection_larger_than_the_default_field_limit(self):
        # Django rejects a body with more than 1,000 form fields. Select all
        # matching can easily exceed that, so ids travel comma-joined.
        missing_ids = [str(item_id) for item_id in range(100001, 101002)]
        response = self.client.post(
            reverse("bulk_status_update"),
            {"item_ids": ",".join(missing_ids), "status": Status.PAUSED.value},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["skipped"], len(missing_ids))


class MediaListBulkIdsViewTests(TestCase):
    """Test the ids behind the list filters used by Select all matching."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="bulk-ids-user",
            password="test-password",
        )
        self.client.login(username="bulk-ids-user", password="test-password")
        self.planned = Item.objects.create(
            media_id="planned-movie",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Planned Movie",
        )
        self.completed = Item.objects.create(
            media_id="completed-movie",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Completed Movie",
        )
        Movie.objects.create(
            item=self.planned,
            user=self.user,
            status=Status.PLANNING.value,
        )
        Movie.objects.create(
            item=self.completed,
            user=self.user,
            status=Status.COMPLETED.value,
        )

    def test_returns_only_items_matching_the_requested_status(self):
        response = self.client.get(
            reverse("medialist", args=[MediaTypes.MOVIE.value]),
            {"bulk_ids": "1", "status": Status.PLANNING.value},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["item_ids"], [self.planned.id])


class BulkCollectionViewTests(TestCase):
    """Test idempotent item-based collection quick-adds."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="bulk-collection-user",
            password="test-password",
        )
        self.client.login(
            username="bulk-collection-user",
            password="test-password",
        )
        self.movie = Item.objects.create(
            media_id="collection-movie",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Collection Movie",
        )
        self.show = Item.objects.create(
            media_id="collection-show",
            source=Sources.TMDB.value,
            media_type=MediaTypes.TV.value,
            title="Collection Show",
        )
        for episode_number in (1, 2):
            Item.objects.create(
                media_id=self.show.media_id,
                source=self.show.source,
                media_type=MediaTypes.EPISODE.value,
                season_number=1,
                episode_number=episode_number,
                title=f"Episode {episode_number}",
            )

    def _post(self, item_ids):
        # A plain dict with a list value, not a QueryDict: the test client's
        # multipart encoder iterates data.items(), and QueryDict.items()
        # yields only the last value per key, so every id but the last would
        # be dropped before the request was sent.
        payload = {"item_ids": [str(item_id) for item_id in item_ids]}
        return self.client.post(reverse("bulk_collection_quick_add"), payload)

    def test_creates_ordinary_and_expanded_entries_idempotently(self):
        response = self._post([self.movie.id, self.show.id, 999999])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["created"], 3)
        self.assertEqual(response.json()["skipped"], 1)
        self.assertEqual(CollectionEntry.objects.filter(user=self.user).count(), 3)

        response = self._post([self.movie.id, self.show.id, 999999])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["created"], 0)
        self.assertEqual(response.json()["already_present"], 3)
        self.assertEqual(response.json()["skipped"], 1)


class BulkDeleteViewTests(TestCase):
    """Test bulk-deleting multiple selected items from the library."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="bulk-delete-user",
            password="test-password",
            anime_enabled=True,
        )
        self.other_user = get_user_model().objects.create_user(
            username="bulk-delete-other",
            password="test-password",
        )
        self.client.login(
            username="bulk-delete-user",
            password="test-password",
        )
        self.movie_item_1 = Item.objects.create(
            media_id="del-movie-1",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Delete Movie 1",
        )
        self.movie_item_2 = Item.objects.create(
            media_id="del-movie-2",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Delete Movie 2",
        )
        self.keep_item = Item.objects.create(
            media_id="keep-movie",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Keep Movie",
        )
        Movie.objects.create(
            user=self.user,
            item=self.movie_item_1,
            status=Status.COMPLETED.value,
        )
        Movie.objects.create(
            user=self.user,
            item=self.movie_item_2,
            status=Status.PLANNING.value,
        )
        Movie.objects.create(
            user=self.user,
            item=self.keep_item,
            status=Status.IN_PROGRESS.value,
        )
        # Another user's row on the same item must not be affected.
        Movie.objects.create(
            user=self.other_user,
            item=self.movie_item_1,
            status=Status.COMPLETED.value,
        )

    def test_bulk_delete_removes_only_selected_user_items(self):
        response = self.client.post(
            reverse("bulk_delete"),
            {"item_ids": f"{self.movie_item_1.id},{self.movie_item_2.id},999999"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["deleted"], 2)
        self.assertEqual(data["skipped"], 1)
        self.assertEqual(
            list(
                Movie.objects.filter(user=self.user).values_list("item_id", flat=True),
            ),
            [self.keep_item.id],
        )
        self.assertTrue(
            Movie.objects.filter(
                user=self.other_user,
                item=self.movie_item_1,
            ).exists(),
        )

    def test_bulk_delete_rejects_missing_item_ids(self):
        response = self.client.post(reverse("bulk_delete"), {})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])

    def test_media_list_exposes_delete_url_in_bulk_action_data(self):
        response = self.client.get(reverse("medialist", args=[MediaTypes.MOVIE.value]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["bulk_action_data"]["deleteUrl"],
            reverse("bulk_delete"),
        )


class FilterQueryPreservationTests(TestCase):
    """Preserve active tag and filter query params across item updates and deletes."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="filter-preserve-user",
            password="test-password",
            anime_enabled=True,
        )
        self.client.login(
            username="filter-preserve-user",
            password="test-password",
        )
        self.movie_item = Item.objects.create(
            media_id="filter-movie-1",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Filtered Movie",
        )
        self.movie = Movie.objects.create(
            user=self.user,
            item=self.movie_item,
            status=Status.IN_PROGRESS.value,
        )

    def test_media_delete_preserves_multi_value_tag_and_filter_query_params(self):
        from urllib.parse import parse_qs, quote, urlparse

        filtered_url = (
            "/list/movie/?tag=action&tag=sci-fi&status=In+Progress"
            "&source=tmdb&sort=score&q=filtered&page=2"
        )
        response = self.client.post(
            f"{reverse('media_delete')}?next={quote(filtered_url, safe='')}",
            {
                "instance_id": str(self.movie.id),
                "media_type": MediaTypes.MOVIE.value,
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 204)
        hx_redirect = response["HX-Redirect"]
        parsed = urlparse(hx_redirect)
        params = parse_qs(parsed.query)
        self.assertEqual(parsed.path, "/list/movie/")
        self.assertEqual(params["tag"], ["action", "sci-fi"])
        self.assertEqual(params["status"], ["In Progress"])
        self.assertEqual(params["source"], ["tmdb"])
        self.assertEqual(params["sort"], ["score"])
        self.assertEqual(params["q"], ["filtered"])
        self.assertNotIn("page", params)

    def test_media_delete_falls_back_to_hx_current_url_when_next_omitted(self):
        from urllib.parse import parse_qs, urlparse

        response = self.client.post(
            reverse("media_delete"),
            {
                "instance_id": str(self.movie.id),
                "media_type": MediaTypes.MOVIE.value,
            },
            HTTP_HX_REQUEST="true",
            HTTP_HX_CURRENT_URL="http://testserver/list/movie/?tag=action&status=In+Progress&sort=score",
        )
        self.assertEqual(response.status_code, 204)
        parsed = urlparse(response["HX-Redirect"])
        params = parse_qs(parsed.query)
        self.assertEqual(parsed.path, "/list/movie/")
        self.assertEqual(params["tag"], ["action"])
        self.assertEqual(params["status"], ["In Progress"])
        self.assertEqual(params["sort"], ["score"])

    def test_media_save_preserves_tag_and_filter_query_params_on_redirect(self):
        from urllib.parse import parse_qs, quote, urlparse

        filtered_url = "/list/movie/?tag=action&tag=drama&status=Completed&sort=title"
        response = self.client.post(
            f"{reverse('media_save')}?next={quote(filtered_url, safe='')}",
            {
                "instance_id": str(self.movie.id),
                "media_id": self.movie_item.media_id,
                "media_type": MediaTypes.MOVIE.value,
                "source": Sources.TMDB.value,
                "status": Status.COMPLETED.value,
            },
        )
        self.assertEqual(response.status_code, 302)
        parsed = urlparse(response.url)
        params = parse_qs(parsed.query)
        self.assertEqual(parsed.path, "/list/movie/")
        self.assertEqual(params["tag"], ["action", "drama"])
        self.assertEqual(params["status"], ["Completed"])
        self.assertEqual(params["sort"], ["title"])

    def test_track_modal_url_encodes_filtered_return_url_on_form_actions(self):
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlparse

        filtered_url = "/list/movie/?tag=action&status=In+Progress&sort=score"
        with patch(
            "app.providers.services.get_media_metadata",
            return_value={"title": "Filtered Movie", "image": "/m.jpg"},
        ):
            response = self.client.get(
                reverse(
                    "track_modal",
                    args=[
                        Sources.TMDB.value,
                        MediaTypes.MOVIE.value,
                        self.movie_item.media_id,
                    ],
                ),
                {"return_url": filtered_url, "instance_id": str(self.movie.id)},
            )
        self.assertEqual(response.status_code, 200)
        submit_action = response.context["general_submit_formaction"]
        delete_action = response.context["general_delete_formaction"]
        self.assertEqual(
            parse_qs(urlparse(submit_action).query)["next"],
            [filtered_url],
        )
        self.assertEqual(
            parse_qs(urlparse(delete_action).query)["next"],
            [filtered_url],
        )

    def test_saved_view_preserves_filters_across_media_save_and_media_delete(self):
        """Updating or deleting an item in a Saved View keeps the Saved View's filters."""
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlparse

        from app.models import ItemTag, Tag
        from users.models import SavedView

        tag = Tag.objects.create(user=self.user, name="action")
        ItemTag.objects.create(tag=tag, item=self.movie_item)
        other_item = Item.objects.create(
            media_id="other-movie-untagged",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Untagged Movie",
        )
        Movie.objects.create(
            user=self.user,
            item=other_item,
            status=Status.IN_PROGRESS.value,
        )

        saved_view = SavedView.objects.create(
            user=self.user,
            media_type=MediaTypes.MOVIE.value,
            name="Action In Progress",
            query="status=In+Progress&tag=action&source=tmdb&sort=score",
        )
        saved_view_url = saved_view.get_absolute_url()

        # 1. Track modal opened via HX-Current-URL on the Saved View preserves the URL.
        with patch(
            "app.providers.services.get_media_metadata",
            return_value={"title": "Filtered Movie", "image": "/m.jpg"},
        ):
            modal_resp = self.client.get(
                reverse(
                    "track_modal",
                    args=[
                        Sources.TMDB.value,
                        MediaTypes.MOVIE.value,
                        self.movie_item.media_id,
                    ],
                ),
                {"instance_id": str(self.movie.id)},
                HTTP_HX_CURRENT_URL=f"http://testserver{saved_view_url}",
            )
        self.assertEqual(modal_resp.status_code, 200)
        submit_action = modal_resp.context["general_submit_formaction"]
        delete_action = modal_resp.context["general_delete_formaction"]
        self.assertEqual(
            parse_qs(urlparse(submit_action).query)["next"],
            [saved_view_url],
        )
        self.assertEqual(
            parse_qs(urlparse(delete_action).query)["next"],
            [saved_view_url],
        )

        # 2. Updating the item redirects back to the exact Saved View URL with all filters.
        save_resp = self.client.post(
            submit_action,
            {
                "instance_id": str(self.movie.id),
                "media_id": self.movie_item.media_id,
                "media_type": MediaTypes.MOVIE.value,
                "source": Sources.TMDB.value,
                "status": Status.IN_PROGRESS.value,
                "score": "8",
            },
        )
        self.assertEqual(save_resp.status_code, 302)
        save_params = parse_qs(urlparse(save_resp.url).query)
        medialist_path = reverse("medialist", args=[MediaTypes.MOVIE.value])
        self.assertEqual(urlparse(save_resp.url).path, medialist_path)
        self.assertEqual(save_params["tag"], ["action"])
        self.assertEqual(save_params["status"], ["In Progress"])
        self.assertEqual(save_params["source"], ["tmdb"])
        self.assertEqual(save_params["sort"], ["score"])

        # Following the redirect still filters out the untagged movie.
        list_after_save = self.client.get(save_resp.url)
        self.assertEqual(list_after_save.status_code, 200)
        self.assertContains(list_after_save, "Filtered Movie")
        self.assertNotContains(list_after_save, "Untagged Movie")

        # 3. Deleting the item from the Saved View preserves the Saved View filters too.
        del_resp = self.client.post(
            delete_action,
            {
                "instance_id": str(self.movie.id),
                "media_type": MediaTypes.MOVIE.value,
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(del_resp.status_code, 204)
        del_parsed = urlparse(del_resp["HX-Redirect"])
        del_params = parse_qs(del_parsed.query)
        self.assertEqual(del_parsed.path, medialist_path)
        self.assertEqual(del_params["tag"], ["action"])
        self.assertEqual(del_params["status"], ["In Progress"])
        self.assertEqual(del_params["source"], ["tmdb"])
        self.assertEqual(del_params["sort"], ["score"])

        # Following the delete redirect still does NOT leak the untagged movie.
        list_after_delete = self.client.get(del_resp["HX-Redirect"])
        self.assertEqual(list_after_delete.status_code, 200)
        self.assertNotContains(list_after_delete, "Filtered Movie")
        self.assertNotContains(list_after_delete, "Untagged Movie")

    def test_sidebar_saved_view_htmx_media_save_preserves_filters_and_refreshes_list(self):
        """Loading a sidebar Saved View and saving via HTMX or POST never resets to all."""
        from urllib.parse import parse_qs, urlparse

        from app.models import ItemTag, Tag
        from users.models import SavedView

        tag = Tag.objects.create(user=self.user, name="action")
        ItemTag.objects.create(tag=tag, item=self.movie_item)
        other_item = Item.objects.create(
            media_id="other-movie-untagged-sidebar",
            source=Sources.TMDB.value,
            media_type=MediaTypes.MOVIE.value,
            title="Untagged Movie",
        )
        Movie.objects.create(
            user=self.user,
            item=other_item,
            status=Status.IN_PROGRESS.value,
        )

        saved_view = SavedView.objects.create(
            user=self.user,
            media_type=MediaTypes.MOVIE.value,
            name="Sidebar Action View",
            query="status=In+progress&tag=action&source=tmdb&sort=score",
        )
        saved_view_url = saved_view.get_absolute_url()

        # 1. Load the actual sidebar Saved View route.
        page_resp = self.client.get(saved_view_url)
        self.assertEqual(page_resp.status_code, 200)
        self.assertContains(page_resp, "Sidebar Action View")
        self.assertContains(page_resp, "Filtered Movie")
        self.assertNotContains(page_resp, "Untagged Movie")
        # Fallback status=all input must be disabled server-side so pre-Alpine
        # serialization cannot overwrite localStorage or trigger an unfiltered fetch.
        import json
        import re

        html_text = page_resp.content.decode("utf-8")
        form_match = re.search(r'<form id="filter-form".*?</form>', html_text, re.DOTALL)
        self.assertIsNotNone(form_match)
        form_html = form_match.group(0)
        self.assertRegex(
            form_html,
            r'<input\s+type="hidden"\s+name="status"\s+value="all"\s+disabled\s+:disabled="statuses\.length > 0">',
        )
        self.assertRegex(
            form_html,
            r'<input\s+type="hidden"\s+name="tag"\s+value=""\s+disabled\s+:disabled="selectedTags\.length > 0">',
        )
        self.assertContains(page_resp, "persistCurrentUrlSearch()")
        self.assertContains(page_resp, "if (requestConfig.boosted)")
        self.assertContains(page_resp, "addEventListener('refreshMediaList'")

        # 2. Submit media_save via HTMX (changing status out of the Saved View).
        from urllib.parse import urlencode

        save_url = f"{reverse('media_save')}?{urlencode({'next': saved_view_url})}"
        htmx_save_resp = self.client.post(
            save_url,
            {
                "instance_id": str(self.movie.id),
                "media_id": self.movie_item.media_id,
                "media_type": MediaTypes.MOVIE.value,
                "source": Sources.TMDB.value,
                "status": Status.COMPLETED.value,
                "score": "9",
            },
            HTTP_HX_REQUEST="true",
            HTTP_HX_CURRENT_URL=f"http://testserver{saved_view_url}",
        )
        self.assertEqual(htmx_save_resp.status_code, 200)
        trigger_payload = json.loads(htmx_save_resp["HX-Trigger"])
        self.assertTrue(trigger_payload.get("refreshMediaList"))
        self.assertIn("floppyCardUpdate", trigger_payload)

        # 3. Follow up with the HTMX partial refresh using the Saved View filters.
        htmx_list_resp = self.client.get(
            saved_view_url,
            HTTP_HX_REQUEST="true",
            HTTP_HX_CURRENT_URL=f"http://testserver{saved_view_url}",
        )
        self.assertEqual(htmx_list_resp.status_code, 200)
        # Newly completed item left the "In Progress" Saved View, and untagged item stays hidden.
        self.assertNotContains(htmx_list_resp, "Filtered Movie")
        self.assertNotContains(htmx_list_resp, "Untagged Movie")

        # 4. Standard POST media_save from the Saved View redirects back with all filters intact.
        post_save_resp = self.client.post(
            save_url,
            {
                "instance_id": str(self.movie.id),
                "media_id": self.movie_item.media_id,
                "media_type": MediaTypes.MOVIE.value,
                "source": Sources.TMDB.value,
                "status": Status.IN_PROGRESS.value,
                "score": "8",
            },
        )
        self.assertEqual(post_save_resp.status_code, 302)
        parsed = urlparse(post_save_resp.url)
        params = parse_qs(parsed.query)
        self.assertEqual(parsed.path, reverse("medialist", args=[MediaTypes.MOVIE.value]))
        self.assertEqual(params["status"], ["In progress"])
        self.assertEqual(params["tag"], ["action"])
        self.assertEqual(params["source"], ["tmdb"])
        self.assertEqual(params["sort"], ["score"])

        refreshed_page = self.client.get(post_save_resp.url)
        self.assertEqual(refreshed_page.status_code, 200)
        self.assertContains(refreshed_page, "Filtered Movie")
        self.assertNotContains(refreshed_page, "Untagged Movie")
