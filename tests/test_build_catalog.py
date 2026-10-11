import json
import os
import tempfile
import unittest
from dataclasses import asdict, replace
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import requests
from bs4 import BeautifulSoup

from scripts import build_catalog
from scripts.catalog import output as catalog_output
from scripts.catalog import source as catalog_source
from scripts.catalog import builder as catalog_builder
from scripts.catalog.models import ImdbMetadata, Movie
from scripts.catalog.utils import add_months, normalize_provider_image_url, subtract_months


class BuildCatalogTests(unittest.TestCase):
    def test_country_backfill_recovers_a_french_film_within_request_and_movie_caps(self) -> None:
        config = replace(build_catalog.BuildConfig.from_env(), metadata_provider="tmdb", tmdb_api_key="dummy", metadata_api_delay_seconds=0, max_metadata_api_lookups_per_run=2, max_country_backfill_per_run=1)
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            day = (datetime.now(timezone.utc).date() - timedelta(days=5)).isoformat()
            movie = replace(self.make_movie(), physical_release_date=day, production_countries=[])
            other = replace(movie, id="tt0000002", imdb_id="tt0000002", guide_rapide_id=2)
            payloads = [{"movie_results": [{"id": 123}]}, {"imdb_id": movie.imdb_id, "title": movie.title, "release_date": "2026-01-01", "production_countries": [{"iso_3166_1": "FR", "name": "France"}, {"name": "Belgium"}]}]
            responses = []
            for payload in payloads:
                response = requests.Response()
                response.status_code = 200
                response._content = json.dumps(payload).encode("utf-8")
                responses.append(response)
            with patch.object(builder.session, "get", side_effect=responses) as get:
                self.assertEqual(builder.refresh_production_countries([movie, other]), (1, 1))
            self.assertEqual(get.call_count, 2)
            self.assertEqual(builder.metadata_api_requests, 2)
            self.assertEqual(movie.production_countries, ["France", "Belgium"])
            self.assertEqual(other.production_countries, [])
            self.assertEqual(builder.read_cached_movie(1).production_countries, ["France", "Belgium"])
            _, catalogs = builder.build_catalogs([movie, other])
            self.assertEqual(catalogs["dvd-12-mois-production-francaise"], [movie])
            self.assertEqual(catalogs["dvd-12-mois-international"], [])
        finally:
            builder.close()

    def test_country_backfill_does_not_use_countries_from_an_old_homonym(self) -> None:
        config = replace(build_catalog.BuildConfig.from_env(), metadata_provider="omdb", omdb_api_key="dummy")
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            movie = replace(self.make_movie(), physical_release_date=datetime.now(timezone.utc).date().isoformat(), production_countries=[])
            with patch.object(builder, "fetch_omdb_metadata_by_imdb_id", return_value=ImdbMetadata(year=1984, production_countries=["France"])):
                self.assertEqual(builder.refresh_production_countries([movie]), (1, 0))
            self.assertEqual(movie.production_countries, [])
        finally:
            builder.close()

    def test_unknown_countries_are_not_classified_as_international(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            day = (datetime.now(timezone.utc).date() - timedelta(days=5)).isoformat()
            movies = [replace(self.make_movie(), physical_release_date=day, production_countries=countries) for countries in ([], ["N/A"], ["Unknown"])]
            _, catalogs = builder.build_catalogs(movies)
            self.assertEqual(catalogs["dvd-12-mois-international"], [])
        finally:
            builder.close()

    def test_omdb_country_rehydrates_a_countryless_movie(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            meta = builder.omdb_payload_to_metadata({"Country": "France, Belgium", "Title": "Source title", "Year": "2026"})
            movie = replace(self.make_movie(), production_countries=[])
            builder.imdb_cache[movie.imdb_id] = asdict(meta)
            builder.apply_imdb_metadata(movie, allow_network=False)
            self.assertEqual(movie.production_countries, ["France", "Belgium"])
            self.assertTrue(builder.is_french_production(movie))
        finally:
            builder.close()

    def test_tmdb_merge_transfers_production_countries_to_guide_movie(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            movie = replace(self.make_movie(), production_countries=[])
            tmdb = replace(self.make_movie(), production_countries=["France", "Belgium"])
            self.assertTrue(builder.merge_tmdb_movie_data(movie, tmdb))
            self.assertEqual(movie.production_countries, ["France", "Belgium"])
        finally:
            builder.close()

    def test_french_coproduction_nationality_labels_are_recognized(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            for countries in (["français-belge"], ["franco-américain"], ["France (FR)"]):
                with self.subTest(countries=countries):
                    self.assertTrue(builder.is_french_production(replace(self.make_movie(), production_countries=countries)))
        finally:
            builder.close()

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        cache_patch = patch.object(catalog_source, "MOVIE_CACHE_DIR", Path(temporary.name))
        cache_patch.start()
        self.addCleanup(cache_patch.stop)

    def test_backfill_resolves_an_imdb_id_after_rejecting_an_old_homonym(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            movie = self.make_movie()
            with patch.object(builder, "fetch_imdb_metadata", return_value=ImdbMetadata(title=movie.title, year=1984, provider="tmdb")):
                builder.apply_imdb_metadata(movie)
            with patch.object(builder, "lookup_imdb_id_by_title", return_value="tt0002026") as lookup:
                with patch.object(builder, "fetch_imdb_metadata", return_value=ImdbMetadata(title=movie.title, year=2026, provider="tmdb", poster="https://image.tmdb.org/t/p/w500/poster.jpg")):
                    builder.refresh_catalog_posters({"recent": [movie]})
            lookup.assert_called_once_with("Source title", 2026)
            self.assertEqual(movie.id, "tt0002026")
            self.assertEqual(movie.imdb_id, "tt0002026")
            self.assertEqual(movie.year, 2026)
        finally:
            builder.close()

    def test_tmdb_discovery_rejects_reissues_old_years_vod_and_foreign_upcoming(self) -> None:
        builder = build_catalog.GuideRapideBuilder(config=replace(build_catalog.BuildConfig.from_env(), metadata_provider="tmdb", tmdb_api_key="dummy"))
        try:
            today = datetime.now(timezone.utc).date()
            recent = (today - timedelta(days=5)).isoformat()
            future = (today + timedelta(days=20)).isoformat()
            def fetch(path: str, params: dict | None = None, **kwargs: object) -> dict:
                if path == "/discover/movie":
                    ids = [1, 2, 3] if (params or {}).get("sort_by") == "release_date.desc" else [4]
                    return {"total_pages": 1, "results": [{"id": film_id, "title": "Regional reissue", "release_date": recent} for film_id in ids]}
                film_id = int(path.split("/")[2])
                if path.endswith("/release_dates"):
                    dates = [{"type": 4 if film_id == 3 else 5, "release_date": future if film_id == 4 else recent}]
                    if film_id == 2:
                        dates.append({"type": 5, "release_date": "2024-01-01"})
                    return {"results": [{"iso_3166_1": "FR", "release_dates": dates}]}
                return {"title": "Regional reissue", "release_date": "1984-01-01" if film_id == 1 else "2026-01-01", "production_countries": [{"name": "United States" if film_id == 4 else "France"}]}
            with patch.object(builder, "fetch_tmdb_json", side_effect=fetch):
                self.assertEqual(builder.discover_tmdb_physical_movies(), [])
        finally:
            builder.close()

    def test_source_year_is_not_guessed_from_copyright_or_dvd_date(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            with patch.object(builder, "lookup_imdb_id_by_title") as lookup:
                movie = builder.parse_movie(1, "https://www.guide-rapide.com/film-1.html", "<h1>Source title</h1><p>Copyright 1984</p><p>Date vente dvd: 1 août 2026</p>")
            self.assertIsNotNone(movie)
            self.assertIsNone(movie.year)
            lookup.assert_not_called()
        finally:
            builder.close()

    def test_cache_backed_incremental_build_removes_excluded_metadata(self) -> None:
        today = datetime.now(timezone.utc).date()
        past = (today - timedelta(days=5)).isoformat()
        future = (today + timedelta(days=20)).isoformat()
        base = replace(self.make_movie(poster="https://image.tmdb.org/t/p/w500/poster.jpg"), physical_release_date=past, dvd_release_date=past, released=past, metadata_source="tmdb", trailer_url="https://www.youtube.com/watch?v=trailer-1")
        fixtures = [
            base,
            replace(base, id="tt0000002", imdb_id="tt0000002", guide_rapide_id=2, production_countries=["United States"], trailer_url=""),
            replace(base, id="tt0000003", imdb_id="tt0000003", guide_rapide_id=3, physical_release_date=future, dvd_release_date=future, released=future, trailer_url=""),
            replace(base, id="tt0000004", imdb_id="tt0000004", guide_rapide_id=4, year=1984),
            replace(base, id="tt0000005", imdb_id="tt0000005", guide_rapide_id=5, physical_release_date="2024-01-01", dvd_release_date="2024-01-01", released="2024-01-01"),
            replace(base, id="tt0000006", imdb_id="tt0000006", guide_rapide_id=6, physical_release_date=future, dvd_release_date=future, released=future, production_countries=["United States"]),
        ]
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            root = Path(temporary)
            site = root / "site"
            stale_meta = site / "meta" / "movie" / "tt0000004.json"
            build_catalog.write_json(stale_meta, {"meta": {"id": "tt0000004"}})
            for module, name, path in (
                (catalog_builder, "OUTPUT_DIR", site), (catalog_output, "OUTPUT_DIR", site),
                (catalog_source, "MOVIE_CACHE_DIR", root / "movies"),
                (catalog_source, "IMDB_CACHE_DIR", root / "imdb"), (catalog_builder, "IMDB_CACHE_DIR", root / "imdb"),
                (catalog_builder, "STATE_FILE", root / "state.json"), (catalog_output, "STATE_FILE", root / "state.json"),
            ):
                stack.enter_context(patch.object(module, name, path))
            config = replace(build_catalog.BuildConfig.from_env(), discovery_mode="incremental", enable_tmdb_physical_discovery=False, metadata_backfill_mode="off", enable_imdb_suggestion_fallback=False, enable_imdb_html_fallback=False, tmdb_api_key="", tmdb_access_token="", max_country_backfill_per_run=0)
            builder = build_catalog.GuideRapideBuilder(config=config)
            stack.callback(builder.close)
            for movie in fixtures:
                builder.write_cached_movie(movie)
            stack.enter_context(patch.object(builder, "discover_film_urls", return_value={}))
            fetch = stack.enter_context(patch.object(builder, "fetch_url", side_effect=AssertionError("Unexpected network request")))
            builder.build()
            fetch.assert_not_called()
            self.assertEqual({path.stem for path in (site / "meta" / "movie").glob("*.json")}, {"tt1234567", "tt0000002", "tt0000003"})
            self.assertFalse(stale_meta.exists())
            self.assertEqual(len(list((root / "movies").glob("*.json"))), 6)
            french = json.loads((site / "catalog" / "movie" / "dvd-12-mois-production-francaise.json").read_text(encoding="utf-8"))
            self.assertEqual([item["id"] for item in french["metas"]], ["tt1234567"])
            upcoming = json.loads((site / "catalog" / "movie" / "prochaines-sorties.json").read_text(encoding="utf-8"))
            self.assertEqual([item["id"] for item in upcoming["metas"]], ["tt0000003"])
            self.assertEqual(builder.metadata_api_requests, 0)

    def test_cached_digital_date_is_repaired_without_rediscovery(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            movie = replace(self.make_movie(), release_type="digital", physical_release_date="2026-08-20", release_text="DVD: 1 août 2026 | TMDB releases: Physical: 2026-08-25 | Digital: 2026-08-20")
            builder.write_cached_movie(movie)
            with patch.object(builder, "apply_imdb_metadata", return_value=False):
                loaded = builder.load_movies({}, max_movie_fetch_per_run=0)
            self.assertEqual(loaded[0].physical_release_date, "2026-08-01")
            self.assertEqual(loaded[0].release_type, "dvd")
            digital_only = replace(movie, release_text="TMDB releases: Digital: 2026-08-20")
            builder.restore_cached_physical_release(digital_only)
            self.assertFalse(digital_only.physical_available)
            self.assertEqual(digital_only.physical_release_date, "")
        finally:
            builder.close()

    def test_rss_poll_uses_network_and_bad_feed_falls_back_to_archives(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            with patch.object(builder, "fetch_url", return_value="<rss/>") as fetch:
                self.assertEqual(builder.fetch_archive_page(catalog_source.RSS_URL), "<rss/>")
            fetch.assert_called_once_with(catalog_source.RSS_URL)
            profile = {"mode": "incremental", "full_scan": False, "max_archive_pages": 2, "max_movie_fetch_per_run": 1}
            with patch.object(builder, "fetch_archive_page", side_effect=["broken XML", '<a href="film-7.html">Film</a>']):
                self.assertEqual(builder.discover_film_urls(profile), {7: "https://www.guide-rapide.com/film-7.html"})
        finally:
            builder.close()

    def test_tmdb_imdb_lookup_prefers_exact_year_and_rejects_ambiguity(self) -> None:
        builder = build_catalog.GuideRapideBuilder(config=replace(build_catalog.BuildConfig.from_env(), metadata_provider="tmdb", tmdb_api_key="dummy"))
        try:
            results = [
                {"id": 1, "title": "Source title", "release_date": "2025-01-01"},
                {"id": 2, "title": "Source title", "release_date": "2026-01-01"},
                {"id": 3, "title": "Source title sequel", "release_date": "2026-01-01"},
            ]
            def fetch(path: str, **kwargs: object) -> dict:
                return {"results": results} if path == "/search/movie" else {"imdb_id": "tt0000002"}
            with patch.object(builder, "fetch_tmdb_json", side_effect=fetch) as request:
                self.assertEqual(builder.lookup_imdb_id_via_tmdb("Source title", 2026), "tt0000002")
                self.assertEqual(request.call_args_list[-1].args[0], "/movie/2/external_ids")
            builder.imdb_cache.clear()
            results.append({"id": 4, "title": "Source title", "release_date": "2026-02-01"})
            with patch.object(builder, "fetch_tmdb_json", side_effect=fetch) as request:
                self.assertEqual(builder.lookup_imdb_id_via_tmdb("Source title", 2026), "")
                self.assertEqual(request.call_count, 1)
        finally:
            builder.close()

    def test_omdb_title_lookup_checks_movie_type_year_and_title(self) -> None:
        builder = build_catalog.GuideRapideBuilder(config=replace(build_catalog.BuildConfig.from_env(), metadata_provider="omdb", omdb_api_key="dummy"))
        try:
            payload = {"Response": "True", "Title": "Source title", "Type": "movie", "Year": "2026", "imdbID": "tt1234567"}
            for changes in ({"Year": "1984"}, {"Type": "series"}, {"Title": "Source title sequel"}, {"Year": "N/A"}):
                with self.subTest(changes=changes), patch.object(builder, "fetch_omdb_json_with_key_fallback", return_value={**payload, **changes}):
                    self.assertEqual(builder.lookup_imdb_id_via_omdb("Source title", 2026), "")
            with patch.object(builder, "fetch_omdb_json_with_key_fallback", return_value=payload) as fetch:
                self.assertEqual(builder.lookup_imdb_id_via_omdb("Source title", 2026), "tt1234567")
                self.assertEqual(fetch.call_args.kwargs["params"]["type"], "movie")
        finally:
            builder.close()

    def test_imdb_suggestions_require_a_unique_movie_and_known_year(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            candidates = [
                {"id": "tt0000001", "l": "Source title", "y": 1984, "qid": "movie"},
                {"id": "tt0000002", "l": "Source title", "y": 2026, "qid": "tvSeries"},
                {"id": "tt0000003", "l": "Source title", "qid": "movie"},
                {"id": "tt0000004", "l": "Source title", "y": 2026, "qid": "movie"},
            ]
            with patch.object(builder, "lookup_imdb_id_via_omdb", return_value=""), patch.object(builder, "lookup_imdb_id_via_tmdb", return_value=""), patch.object(builder, "fetch_url", return_value=json.dumps({"d": candidates})):
                self.assertEqual(builder.lookup_imdb_id_by_title("Source title", 2026), "tt0000004")
            builder.imdb_cache.clear()
            candidates.append({"id": "tt0000005", "l": "Source title", "y": 2026, "qid": "movie"})
            with patch.object(builder, "lookup_imdb_id_via_omdb", return_value=""), patch.object(builder, "lookup_imdb_id_via_tmdb", return_value=""), patch.object(builder, "fetch_url", return_value=json.dumps({"d": candidates})):
                self.assertEqual(builder.lookup_imdb_id_by_title("Source title", 2026), "")
        finally:
            builder.close()

    def test_catalogs_exclude_old_films_even_with_recent_dvd_reissues(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            today = datetime.now(timezone.utc).date()
            recent = replace(self.make_movie(), year=2024, physical_release_date=(today - timedelta(days=5)).isoformat())
            old = replace(recent, id="tt0001984", year=1984)
            before_cutoff = replace(recent, id="tt0002023", year=2023)
            unknown = replace(recent, id="tt0000000", year=None)
            expired = replace(recent, id="tt0000005", physical_release_date=subtract_months(today, 12).isoformat())
            expired.physical_release_date = (datetime.fromisoformat(expired.physical_release_date).date() - timedelta(days=1)).isoformat()
            _, catalogs = builder.build_catalogs([recent, old, before_cutoff, unknown, expired])
            self.assertEqual(catalogs["dvd-12-mois-production-francaise"], [recent])
        finally:
            builder.close()

    def test_tmdb_imdb_lookup_rejects_partial_titles_and_missing_years(self) -> None:
        builder = build_catalog.GuideRapideBuilder(config=replace(build_catalog.BuildConfig.from_env(), metadata_provider="tmdb", tmdb_api_key="dummy"))
        try:
            results = [
                {"id": 1, "title": "Source title sequel", "release_date": "2026-01-01"},
                {"id": 2, "title": "Source title", "release_date": "1984-01-01"},
                {"id": 3, "title": "Source title", "release_date": ""},
            ]
            def fetch(path: str, **kwargs: object) -> dict:
                return {"results": results} if path == "/search/movie" else {"imdb_id": "tt0001984"}
            with patch.object(builder, "fetch_tmdb_json", side_effect=fetch):
                self.assertEqual(builder.lookup_imdb_id_via_tmdb("Source title", 2026), "")
        finally:
            builder.close()

    def test_imdb_lookup_does_not_reuse_unvalidated_legacy_title_cache(self) -> None:
        builder = build_catalog.GuideRapideBuilder(config=replace(build_catalog.BuildConfig.from_env(), metadata_provider="tmdb", tmdb_api_key="dummy"))
        try:
            builder.imdb_cache["tmdb_search::source title::2026"] = {"imdb_id": "tt0001984"}
            with patch.object(builder, "fetch_tmdb_json", return_value={"results": []}):
                self.assertEqual(builder.lookup_imdb_id_via_tmdb("Source title", 2026), "")
        finally:
            builder.close()

    def test_provider_metadata_cannot_replace_a_recent_movie_with_an_old_homonym(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            movie = self.make_movie()
            with patch.object(builder, "fetch_imdb_metadata", return_value=ImdbMetadata(title="Source title", year=1984, provider="tmdb")):
                builder.apply_imdb_metadata(movie)
            self.assertEqual(movie.year, 2026)
            self.assertEqual(movie.imdb_id, "")
            self.assertEqual(movie.id, "gr-film-1")
        finally:
            builder.close()

    def test_upcoming_catalog_only_contains_french_physical_releases(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            future = (datetime.now(timezone.utc).date() + timedelta(days=10)).isoformat()
            french = replace(self.make_movie(), physical_release_date=future)
            international = replace(french, id="tt0000002", production_countries=["United States"])
            unknown = replace(french, id="tt0000003", production_countries=[])
            digital = replace(french, id="tt0000004", release_type="digital")
            _, catalogs = builder.build_catalogs([french, international, unknown, digital])
            self.assertEqual(catalogs["prochaines-sorties"], [french])
        finally:
            builder.close()

    def test_french_production_requires_a_country_not_a_substring(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            for countries in (["France"], ["FR"], ["français"], ["Belgique / France"]):
                with self.subTest(countries=countries):
                    self.assertTrue(builder.is_french_production(replace(self.make_movie(), production_countries=countries)))
            for countries in ([], ["United States"], ["Franceville"], ["French Polynesia"]):
                with self.subTest(countries=countries):
                    self.assertFalse(builder.is_french_production(replace(self.make_movie(), production_countries=countries)))
        finally:
            builder.close()

    def test_rss_is_discovered_before_archives_even_with_one_page_budget(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            rss = '<rss><channel><item><link>https://www.guide-rapide.com/film-2.html</link></item></channel></rss>'
            profile = {"mode": "incremental", "full_scan": False, "max_archive_pages": 1, "max_movie_fetch_per_run": 1}
            with patch.object(builder, "fetch_archive_page", return_value=rss) as fetch:
                discovered = builder.discover_film_urls(profile)
            self.assertEqual(discovered, {2: "https://www.guide-rapide.com/film-2.html"})
            self.assertEqual(fetch.call_args_list[0].args[0], catalog_source.RSS_URL)
        finally:
            builder.close()

    def test_rss_movies_get_the_fetch_budget_before_higher_archive_ids(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            rss = '<rss><channel><item><link>https://www.guide-rapide.com/film-2.html</link></item></channel></rss>'
            archive = '<a href="film-999.html">Archive</a>'
            profile = {"mode": "incremental", "full_scan": False, "max_archive_pages": 2, "max_movie_fetch_per_run": 1}
            with patch.object(builder, "fetch_archive_page", side_effect=[rss, archive]):
                discovered = builder.discover_film_urls(profile)
            with tempfile.TemporaryDirectory() as temporary, patch.object(catalog_source, "MOVIE_CACHE_DIR", Path(temporary)):
                with patch.object(builder, "fetch_url", return_value="<html></html>") as fetch:
                    with patch.object(builder, "parse_movie", return_value=None):
                        builder.load_movies(discovered, max_movie_fetch_per_run=1)
            self.assertEqual(fetch.call_args_list[0].args[0], "https://www.guide-rapide.com/film-2.html")
        finally:
            builder.close()

    def test_tmdb_physical_release_never_uses_digital_or_tv_dates(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            self.assertEqual(builder.tmdb_primary_release("2026-08-25", "2026-08-20", "2026-08-01"), ("physical", "2026-08-25"))
            self.assertEqual(builder.tmdb_primary_release("", "2026-08-20", "2026-08-01"), ("", ""))
        finally:
            builder.close()

    def make_movie(self, poster: str = "") -> Movie:
        return Movie(
            id="tt1234567",
            source_url="https://www.guide-rapide.com/film-1.html",
            guide_rapide_id=1,
            title="Source title",
            year=2026,
            director=["Source director"],
            actors=["Source actor"],
            runtime="1h30",
            genres=["Drame"],
            synopsis="Source synopsis",
            rating="6.0",
            voters=10,
            poster=poster,
            trailer_url="",
            writers=[],
            production_companies=[],
            critic_ratings={},
            content_rating="",
            box_office="",
            awards="",
            metascore="",
            imdb_id="tt1234567",
            production_countries=["France"],
            dvd_release_date="2026-08-01",
            bluray_release_date="",
            release_type="dvd",
            release_text="DVD: 1 août 2026",
            released="2026-08-01",
            physical_available=True,
            checked_at="2026-08-09T00:00:00+00:00",
        )

    def test_invalid_runtime_configuration_fails_with_variable_name(self) -> None:
        with patch.dict(os.environ, {"GR_GUIDE_RAPIDE_TIMEOUT": "not-a-number"}):
            with self.assertRaisesRegex(ValueError, "GR_GUIDE_RAPIDE_TIMEOUT"):
                build_catalog.BuildConfig.from_env()

    def test_atomic_json_write_leaves_valid_file_and_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "nested" / "payload.json"

            build_catalog.write_json(path, {"ok": True, "items": [1, 2]})

            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"ok": True, "items": [1, 2]})
            self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_metadata_budget_is_enforced_at_request_boundary(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            max_metadata_api_lookups_per_run=1,
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            self.assertTrue(builder.reserve_request_budget("metadata_api"))
            self.assertFalse(builder.reserve_request_budget("metadata_api"))
            self.assertEqual(builder.metadata_api_requests, 1)
            self.assertTrue(builder.reserve_request_budget("guide_rapide"))
        finally:
            builder.close()

    def test_metadata_budget_zero_is_unlimited(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            max_metadata_api_lookups_per_run=0,
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            for _ in range(20):
                self.assertTrue(builder.reserve_request_budget("metadata_api"))
            self.assertEqual(builder.metadata_api_requests, 20)
        finally:
            builder.close()

    def test_guide_rapide_host_matching_does_not_accept_lookalikes(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            self.assertTrue(builder.is_internal("https://www.guide-rapide.com/film-1.html"))
            self.assertTrue(builder.is_internal("https://sub.guide-rapide.com/film-1.html"))
            self.assertFalse(builder.is_internal("https://notguide-rapide.com/film-1.html"))
            self.assertEqual(
                builder.request_profile("https://notguide-rapide.com/film-1.html")[0],
                "default",
            )
        finally:
            builder.close()

    def test_guide_rapide_challenge_opens_circuit_without_repeating_request(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            response = requests.Response()
            response.status_code = 503
            response.url = "https://www.guide-rapide.com/accueil.html"
            response._content = (
                b'<form action="/__likuid_shield/verify"></form>'
                b"One moment, we're checking that you're not a robot"
            )

            with patch.object(builder.session, "get", return_value=response) as get:
                self.assertIsNone(builder.fetch_url(response.url))
                self.assertIsNone(builder.fetch_url(response.url))

            get.assert_called_once()
            self.assertTrue(builder.guide_rapide_circuit_open)
            self.assertEqual(builder.guide_rapide_consecutive_failures, 1)
        finally:
            builder.close()

    def test_guide_rapide_host_disables_retries_without_changing_metadata_retries(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            guide_adapter = builder.session.get_adapter(
                "https://www.guide-rapide.com/accueil.html"
            )
            metadata_adapter = builder.session.get_adapter(
                "https://api.themoviedb.org/3/movie/1"
            )

            self.assertEqual(guide_adapter.max_retries.total, 0)
            self.assertEqual(metadata_adapter.max_retries.total, 3)
        finally:
            builder.close()

    def test_naive_cached_timestamp_is_treated_as_utc(self) -> None:
        parsed = build_catalog.parse_timestamp("2026-08-09T12:00:00")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.tzinfo, build_catalog.timezone.utc)

    def test_french_release_date_parser_has_month_mapping(self) -> None:
        parsed = build_catalog.parse_french_date("27 mai 2026")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.date().isoformat(), "2026-05-27")

    def test_source_artwork_is_never_exported_as_movie_poster(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            source_html = '<meta property="og:image" content="https://www.guide-rapide.com/IMG/affiches/poster.jpg">'
            self.assertEqual(
                builder.extract_poster(BeautifulSoup(source_html, "lxml"), "https://www.guide-rapide.com/film-1.html"),
                "",
            )

            movie = self.make_movie(
                poster="https://www.guide-rapide.com/IMG/affiches/poster.jpg"
            )
            self.assertEqual(builder.to_meta_preview(movie)["poster"], "")
            full_meta = builder.to_meta(movie)
            self.assertEqual(full_meta["poster"], "")
            self.assertEqual(full_meta["background"], "")
            self.assertEqual(full_meta["logo"], "")
        finally:
            builder.close()

    def test_provider_image_normalization_treats_na_as_missing(self) -> None:
        self.assertEqual(normalize_provider_image_url("N/A"), "")
        self.assertEqual(normalize_provider_image_url("na"), "")
        self.assertEqual(normalize_provider_image_url("None"), "")

    def test_trailer_is_serialized_with_youtube_id(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            movie = self.make_movie()
            movie.trailer_url = "https://www.youtube.com/watch?v=3EssobOi3wE"

            meta = builder.to_meta(movie)
            self.assertEqual(meta.get("trailers"), [{"source": "3EssobOi3wE", "type": "Trailer"}])

            movie.trailer_url = "https://www.youtube.com/results?search_query=movie+trailer"
            meta = builder.to_meta(movie)
            self.assertNotIn("trailers", meta)
            trailer_links = [item for item in meta.get("links", []) if item.get("category") == "trailer"]
            self.assertEqual(len(trailer_links), 1)
        finally:
            builder.close()

    def test_omdb_metadata_sets_provider_and_poster(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            metadata = builder.omdb_payload_to_metadata(
                {
                    "Response": "True",
                    "Title": "API title",
                    "Year": "2025",
                    "Director": "API director",
                    "Actors": "API actor",
                    "Runtime": "105 min",
                    "Genre": "Drama",
                    "Plot": "API synopsis",
                    "imdbRating": "7.1",
                    "imdbVotes": "1,234",
                    "Poster": "https://m.media-amazon.com/images/poster.jpg",
                }
            )
            self.assertEqual(metadata.provider, "omdb")
            self.assertEqual(metadata.title, "API title")
            self.assertEqual(metadata.poster, "https://m.media-amazon.com/images/poster.jpg")

            movie = self.make_movie(
                poster="https://www.guide-rapide.com/IMG/affiches/poster.jpg"
            )
            with patch.object(builder, "fetch_imdb_metadata", return_value=metadata):
                self.assertTrue(builder.apply_imdb_metadata(movie))
            self.assertEqual(movie.metadata_source, "omdb")
            self.assertEqual(movie.title, "API title")
            self.assertEqual(movie.poster, "https://m.media-amazon.com/images/poster.jpg")
        finally:
            builder.close()

    def test_omdb_key_fallback_skips_unusable_key_for_rest_of_run(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            metadata_provider="omdb",
            omdb_api_key="key-one",
            omdb_api_keys_raw="key-two,key-three,key-one",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            responses = [
                {"Response": "False", "Error": "Invalid API key!"},
                {"Response": "True", "Title": "First success"},
                {"Response": "True", "Title": "Second success"},
            ]
            with patch.object(builder, "fetch_json", side_effect=responses) as fetch_json:
                first = builder.fetch_omdb_json_with_key_fallback({"i": "tt1234567"})
                second = builder.fetch_omdb_json_with_key_fallback({"i": "tt7654321"})

            self.assertEqual(first["Title"], "First success")
            self.assertEqual(second["Title"], "Second success")
            self.assertEqual(builder.omdb_api_keys, ["key-one", "key-two", "key-three"])
            self.assertEqual(builder.omdb_unusable_keys, {"key-one"})
            attempted_keys = [
                call.kwargs["params"]["apikey"] for call in fetch_json.call_args_list
            ]
            self.assertEqual(attempted_keys, ["key-one", "key-two", "key-two"])
        finally:
            builder.close()

    def test_omdb_key_fallback_blacklists_http_key_failures(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            metadata_provider="omdb",
            omdb_api_key="key-one",
            omdb_api_keys_raw="key-two",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            attempted_keys: list[str] = []

            def fake_fetch_json(url: str, *, params: dict[str, str]) -> dict | None:
                key = params["apikey"]
                attempted_keys.append(key)
                if key == "key-one":
                    builder.last_http_status = 401
                    return None
                builder.last_http_status = 200
                return {"Response": "True", "Title": "API success"}

            with patch.object(builder, "fetch_json", side_effect=fake_fetch_json):
                first = builder.fetch_omdb_json_with_key_fallback({"i": "tt1234567"})
                second = builder.fetch_omdb_json_with_key_fallback({"i": "tt7654321"})

            self.assertEqual(first["Title"], "API success")
            self.assertEqual(second["Title"], "API success")
            self.assertEqual(attempted_keys, ["key-one", "key-two", "key-two"])
            self.assertEqual(builder.omdb_unusable_keys, {"key-one"})
        finally:
            builder.close()

    def test_required_omdb_mode_requires_an_api_key(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            metadata_provider="omdb",
            require_omdb_metadata=True,
            omdb_api_key="",
            omdb_api_keys_raw="",
        )
        with self.assertRaisesRegex(RuntimeError, "GR_REQUIRE_OMDB_METADATA"):
            build_catalog.GuideRapideBuilder(config=config)

    def test_strict_omdb_mode_uses_cached_omdb_without_network(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            metadata_provider="omdb",
            require_omdb_metadata=True,
            omdb_api_key="dummy-key",
            omdb_api_keys_raw="",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            cached_meta = ImdbMetadata(
                title="Cached title",
                poster="https://m.media-amazon.com/images/poster.jpg",
                provider="omdb",
            )
            builder.imdb_cache["tt1234567"] = asdict(cached_meta)

            with patch.object(builder, "fetch_omdb_metadata_by_imdb_id") as fetch_omdb:
                with patch.object(builder, "fetch_tmdb_metadata_by_imdb_id") as fetch_tmdb:
                    metadata = builder.fetch_imdb_metadata("tt1234567", allow_backfill=True)

            self.assertEqual(metadata.provider, "omdb")
            self.assertEqual(metadata.poster, "https://m.media-amazon.com/images/poster.jpg")
            fetch_omdb.assert_not_called()
            fetch_tmdb.assert_not_called()
        finally:
            builder.close()

    def test_strict_omdb_mode_repairs_missing_poster_without_tmdb(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            metadata_provider="omdb",
            require_omdb_metadata=True,
            omdb_api_key="dummy-key",
            omdb_api_keys_raw="",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            builder.imdb_cache["tt1234567"] = asdict(
                ImdbMetadata(title="Cached title", poster="", provider="omdb")
            )
            repaired = ImdbMetadata(
                title="Cached title",
                poster="https://m.media-amazon.com/images/repaired.jpg",
                provider="omdb",
            )

            with patch.object(
                builder,
                "fetch_omdb_metadata_by_imdb_id",
                return_value=repaired,
            ) as fetch_omdb:
                with patch.object(builder, "fetch_tmdb_metadata_by_imdb_id") as fetch_tmdb:
                    metadata = builder.fetch_imdb_metadata("tt1234567", allow_backfill=True)

            self.assertEqual(metadata.provider, "omdb")
            self.assertEqual(metadata.poster, "https://m.media-amazon.com/images/repaired.jpg")
            fetch_omdb.assert_called_once_with("tt1234567")
            fetch_tmdb.assert_not_called()
        finally:
            builder.close()

    def test_strict_omdb_mode_uses_tmdb_when_omdb_poster_is_na(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            metadata_provider="omdb",
            require_omdb_metadata=True,
            omdb_api_key="dummy-key",
            tmdb_api_key="dummy-tmdb",
            omdb_api_keys_raw="",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            omdb_meta = ImdbMetadata(
                title="Title from OMDb",
                poster="N/A",
                provider="omdb",
            )
            tmdb_meta = ImdbMetadata(
                title="Title from TMDb",
                poster="https://image.tmdb.org/t/p/w780/poster.jpg",
                provider="tmdb",
            )

            with patch.object(
                builder,
                "fetch_omdb_metadata_by_imdb_id",
                return_value=omdb_meta,
            ) as fetch_omdb:
                with patch.object(
                    builder,
                    "fetch_tmdb_metadata_by_imdb_id",
                    return_value=tmdb_meta,
                ) as fetch_tmdb:
                    metadata = builder.fetch_imdb_metadata("tt1234567", allow_backfill=True)

            self.assertEqual(metadata.provider, "omdb")
            self.assertEqual(metadata.poster, "https://image.tmdb.org/t/p/w780/poster.jpg")
            fetch_omdb.assert_called_once_with("tt1234567")
            fetch_tmdb.assert_called_once_with(
                "tt1234567",
                allow_when_omdb=True,
                include_details=False,
            )
        finally:
            builder.close()

    def test_tmdb_first_mode_prefers_tmdb_and_skips_omdb_when_poster_exists(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            metadata_provider="tmdb",
            require_omdb_metadata=False,
            tmdb_api_key="dummy-tmdb",
            omdb_api_key="dummy-omdb",
            omdb_api_keys_raw="",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            builder.imdb_cache.pop("tt1234567", None)
            builder.imdb_cache.pop(builder.unresolved_imdb_cache_key("tt1234567"), None)

            tmdb_meta = ImdbMetadata(
                title="Title TMDb",
                poster="https://image.tmdb.org/t/p/w780/from-tmdb.jpg",
                description="Plot from TMDb",
                provider="tmdb",
            )

            with patch.object(
                builder,
                "fetch_tmdb_metadata_by_imdb_id",
                return_value=tmdb_meta,
            ) as fetch_tmdb:
                with patch.object(
                    builder,
                    "fetch_omdb_metadata_by_imdb_id",
                ) as fetch_omdb:
                    metadata = builder.fetch_imdb_metadata("tt1234567", allow_backfill=True)

            self.assertEqual(metadata.provider, "tmdb")
            self.assertEqual(metadata.title, "Title TMDb")
            self.assertEqual(metadata.poster, "https://image.tmdb.org/t/p/w780/from-tmdb.jpg")
            self.assertEqual(metadata.description, "Plot from TMDb")
            fetch_tmdb.assert_called_once_with(
                "tt1234567",
                allow_when_omdb=True,
                include_details=False,
            )
            fetch_omdb.assert_not_called()
        finally:
            builder.close()

    def test_tmdb_first_mode_falls_back_to_omdb_when_tmdb_poster_missing(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            metadata_provider="tmdb",
            require_omdb_metadata=False,
            tmdb_api_key="dummy-tmdb",
            omdb_api_key="dummy-omdb",
            omdb_api_keys_raw="",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            builder.imdb_cache.pop("tt1234567", None)
            builder.imdb_cache.pop(builder.unresolved_imdb_cache_key("tt1234567"), None)

            tmdb_meta = ImdbMetadata(
                title="Title TMDb",
                poster="",
                provider="tmdb",
            )
            omdb_meta = ImdbMetadata(
                title="Title OMDb",
                poster="https://m.media-amazon.com/images/from-omdb.jpg",
                provider="omdb",
            )

            with patch.object(
                builder,
                "fetch_tmdb_metadata_by_imdb_id",
                return_value=tmdb_meta,
            ) as fetch_tmdb:
                with patch.object(
                    builder,
                    "fetch_omdb_metadata_by_imdb_id",
                    return_value=omdb_meta,
                ) as fetch_omdb:
                    metadata = builder.fetch_imdb_metadata("tt1234567", allow_backfill=True)

            self.assertEqual(metadata.provider, "tmdb")
            self.assertEqual(metadata.poster, "https://m.media-amazon.com/images/from-omdb.jpg")
            fetch_tmdb.assert_called_once_with(
                "tt1234567",
                allow_when_omdb=True,
                include_details=False,
            )
            fetch_omdb.assert_called_once_with("tt1234567")
        finally:
            builder.close()

    def test_unresolved_imdb_cooldown_defers_retry(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            unresolved_imdb_retry_days=7,
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            now = datetime.now(timezone.utc)
            builder.imdb_cache[builder.unresolved_imdb_cache_key("tt1234567")] = {
                "failed_at": (now - timedelta(days=2)).isoformat(),
                "attempts": 2,
            }
            self.assertTrue(builder.should_defer_unresolved_imdb("tt1234567"))

            builder.imdb_cache[builder.unresolved_imdb_cache_key("tt1234567")] = {
                "failed_at": (now - timedelta(days=10)).isoformat(),
                "attempts": 3,
            }
            self.assertFalse(builder.should_defer_unresolved_imdb("tt1234567"))
        finally:
            builder.close()

    def test_tmdb_discovery_scans_recent_and_upcoming_french_releases(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            tmdb_api_key="dummy-tmdb",
            tmdb_discovery_past_months=24,
            tmdb_discovery_future_months=24,
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            today = datetime.now(timezone.utc).date()
            recent_date = (today - timedelta(days=10)).isoformat()
            upcoming_date = (today + timedelta(days=30)).isoformat()
            queries: list[dict[str, str]] = []
            details_requests: list[dict[str, str]] = []

            def fake_fetch_tmdb_json(path: str, params: dict | None = None, **kwargs: object) -> dict:
                if path == "/discover/movie":
                    query = dict(params or {})
                    queries.append(query)
                    title = "Recent Film" if query["sort_by"] == "release_date.desc" else "Upcoming Film"
                    tmdb_id = 101 if title == "Recent Film" else 202
                    return {
                        "total_pages": 1,
                        "results": [{"id": tmdb_id, "title": title, "release_date": recent_date}],
                    }
                if path.endswith("/release_dates"):
                    tmdb_id = int(path.split("/")[2])
                    release_day = recent_date if tmdb_id == 101 else upcoming_date
                    return {
                        "results": [
                            {
                                "iso_3166_1": "FR",
                                "release_dates": [
                                    {"type": 5, "release_date": f"{release_day}T00:00:00.000Z"}
                                ],
                            }
                        ]
                    }
                if path.startswith("/movie/"):
                    details_requests.append(dict(params or {}))
                    tmdb_id = int(path.split("/")[2])
                    title = "Recent Film" if tmdb_id == 101 else "Upcoming Film"
                    return {
                        "title": title,
                        "release_date": "2026-01-01",
                        "imdb_id": f"tt{tmdb_id:07d}",
                        "production_countries": [{"name": "United States" if tmdb_id == 101 else "France"}],
                        "genres": [{"name": "Drama"}],
                        "credits": {"cast": [{"name": "Actor One"}], "crew": []},
                        "videos": {
                            "results": [
                                {
                                    "site": "YouTube",
                                    "key": f"trailer-{tmdb_id}",
                                    "type": "Trailer",
                                    "official": True,
                                }
                            ]
                        },
                        "runtime": 110,
                        "vote_average": 7.5,
                        "vote_count": 123,
                    }
                return {}

            with patch.object(builder, "fetch_tmdb_json", side_effect=fake_fetch_tmdb_json):
                with patch.object(builder, "apply_imdb_metadata", return_value=False) as apply_metadata:
                    movies = builder.discover_tmdb_physical_movies()

            self.assertEqual([movie.title for movie in movies], ["Recent Film", "Upcoming Film"])
            self.assertEqual([query["sort_by"] for query in queries], [
                "release_date.desc",
                "release_date.asc",
            ])
            self.assertTrue(all(query["region"] == "FR" for query in queries))
            self.assertTrue(all(query["with_release_type"] == "5" for query in queries))
            self.assertTrue(all(query["primary_release_date.gte"] == "2024-01-01" for query in queries))
            self.assertEqual(
                (queries[0]["release_date.gte"], queries[0]["release_date.lte"]),
                (subtract_months(today, 24).isoformat(), (today - timedelta(days=1)).isoformat()),
            )
            self.assertEqual(
                (queries[1]["release_date.gte"], queries[1]["release_date.lte"]),
                (today.isoformat(), add_months(today, 24).isoformat()),
            )
            self.assertNotIn("with_origin_country", queries[0])
            self.assertEqual(queries[1]["with_origin_country"], "FR")
            self.assertEqual(movies[0].production_countries, ["United States"])
            self.assertEqual(movies[0].actors, ["Actor One"])
            self.assertEqual(
                movies[0].trailer_url,
                "https://www.youtube.com/watch?v=trailer-101",
            )
            self.assertEqual(movies[0].metadata_source, "tmdb")
            apply_metadata.assert_not_called()
            self.assertEqual(
                [params.get("append_to_response") for params in details_requests],
                ["external_ids,credits,videos", "external_ids,credits,videos"],
            )
            self.assertEqual(movies[0].physical_release_date, recent_date)
            self.assertEqual(movies[1].physical_release_date, upcoming_date)
        finally:
            builder.close()

    def test_tmdb_discovery_reads_all_pages_returned_by_api(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            tmdb_api_key="dummy-tmdb",
            tmdb_discovery_past_months=24,
            tmdb_discovery_future_months=24,
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            requested_pages: list[tuple[str, int]] = []

            def fake_fetch_tmdb_json(path: str, params: dict | None = None, **kwargs: object) -> dict:
                self.assertEqual(path, "/discover/movie")
                query = dict(params or {})
                requested_pages.append((query["sort_by"], int(query["page"])))
                return {"total_pages": 27, "results": []}

            with patch.object(builder, "fetch_tmdb_json", side_effect=fake_fetch_tmdb_json):
                movies = builder.discover_tmdb_physical_movies()

            self.assertEqual(movies, [])
            self.assertEqual(len(requested_pages), 54)
            self.assertEqual([page for _, page in requested_pages[:27]], list(range(1, 28)))
            self.assertEqual([page for _, page in requested_pages[27:]], list(range(1, 28)))
        finally:
            builder.close()

    def test_tmdb_release_dates_only_use_french_entries(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            dates = builder.parse_tmdb_release_dates(
                {
                    "results": [
                        {
                            "iso_3166_1": "US",
                            "release_dates": [
                                {"type": 5, "release_date": "2026-01-01T00:00:00.000Z"}
                            ],
                        },
                        {
                            "iso_3166_1": "FR",
                            "release_dates": [
                                {"type": 5, "release_date": "2026-04-01T00:00:00.000Z"}
                            ],
                        },
                    ]
                }
            )

            self.assertEqual(dates, ("2026-04-01", "", "", ""))
        finally:
            builder.close()

    def test_publish_replaces_previous_site_as_a_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "site"
            target.mkdir()
            (target / "old.txt").write_text("old", encoding="utf-8")
            staging = root / "staging"
            staging.mkdir()
            (staging / "new.txt").write_text("new", encoding="utf-8")

            builder = build_catalog.GuideRapideBuilder()
            try:
                with patch.object(catalog_output, "OUTPUT_DIR", target):
                    builder.publish_output(staging)
            finally:
                builder.close()

            self.assertEqual((target / "new.txt").read_text(encoding="utf-8"), "new")
            self.assertFalse((target / "old.txt").exists())

    def test_tmdb_merge_preserves_guide_physical_release_and_adds_cinema_date(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            base = self.make_movie()
            base.physical_release_date = "2026-08-01"
            base.cinema_release_date = ""

            tmdb = self.make_movie()
            tmdb.tmdb_id = 123
            tmdb.physical_release_date = "2026-08-12"
            tmdb.cinema_release_date = "2026-05-04"
            tmdb.release_text = "Physical (TMDB FR): 2026-08-12"

            changed = builder.merge_tmdb_movie_data(base, tmdb)

            self.assertTrue(changed)
            self.assertEqual(base.physical_release_date, "2026-08-01")
            self.assertEqual(base.released, "2026-08-01")
            self.assertEqual(base.cinema_release_date, "2026-05-04")
            self.assertEqual(base.tmdb_id, 123)
            self.assertIn("TMDB", base.release_text)
        finally:
            builder.close()

    def test_tmdb_release_refresh_repairs_digital_date_using_physical_date(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            tmdb_api_key="dummy-tmdb",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            movie = self.make_movie()
            movie.tmdb_id = 999
            movie.source_url = "https://www.themoviedb.org/movie/999"
            movie.release_type = "digital"
            movie.release_text = "DVD: 1 août 2026"
            movie.cinema_release_date = ""

            release_payload = {
                "results": [
                    {
                        "iso_3166_1": "FR",
                        "release_dates": [
                            {"type": 4, "release_date": "2026-08-20T00:00:00.000Z"},
                            {"type": 5, "release_date": "2026-08-25T00:00:00.000Z"},
                            {"type": 6, "release_date": "2026-09-01T00:00:00.000Z"},
                            {"type": 3, "release_date": "2026-05-11T00:00:00.000Z"},
                        ],
                    },
                    {
                        "iso_3166_1": "US",
                        "release_dates": [
                            {"type": 4, "release_date": "2026-08-10T00:00:00.000Z"},
                            {"type": 5, "release_date": "2026-08-15T00:00:00.000Z"},
                            {"type": 6, "release_date": "2026-08-18T00:00:00.000Z"},
                        ],
                    },
                ]
            }

            with patch.object(builder, "fetch_tmdb_json", return_value=release_payload) as fetch_tmdb:
                checked, updated = builder.refresh_tmdb_release_dates_for_library([movie])

            self.assertEqual(checked, 1)
            self.assertEqual(updated, 1)
            self.assertEqual(movie.physical_release_date, "2026-08-25")
            self.assertEqual(movie.released, "2026-08-25")
            self.assertEqual(movie.release_type, "physical")
            self.assertEqual(movie.cinema_release_date, "2026-05-11")
            self.assertIn("TMDB releases", movie.release_text)
            self.assertTrue(fetch_tmdb.called)
        finally:
            builder.close()

    def test_tmdb_release_refresh_only_picks_type_5(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            tmdb_api_key="dummy-tmdb",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            movie = self.make_movie()
            movie.tmdb_id = 999
            movie.source_url = "https://www.themoviedb.org/movie/999"
            movie.release_type = "physical"

            release_payload = {
                "results": [
                    {
                        "iso_3166_1": "FR",
                        "release_dates": [
                            {"type": 4, "release_date": "2026-08-20T00:00:00.000Z"},
                            {"type": 5, "release_date": "2026-08-05T00:00:00.000Z"},
                            {"type": 6, "release_date": "2026-08-12T00:00:00.000Z"},
                        ],
                    },
                    {
                        "iso_3166_1": "US",
                        "release_dates": [
                            {"type": 4, "release_date": "2026-08-10T00:00:00.000Z"},
                        ],
                    },
                ]
            }

            with patch.object(builder, "fetch_tmdb_json", return_value=release_payload):
                checked, updated = builder.refresh_tmdb_release_dates_for_library([movie])

            self.assertEqual(checked, 1)
            self.assertEqual(updated, 1)
            self.assertEqual(movie.physical_release_date, "2026-08-05")
            self.assertEqual(movie.released, "2026-08-05")
            self.assertEqual(movie.release_type, "physical")
        finally:
            builder.close()

    def test_tmdb_release_refresh_incremental_checks_only_upcoming_or_missing_dates(self) -> None:
        config = replace(
            build_catalog.BuildConfig.from_env(),
            tmdb_api_key="dummy-tmdb",
        )
        builder = build_catalog.GuideRapideBuilder(config=config)
        try:
            today = datetime.now(timezone.utc).date()

            past_movie = self.make_movie()
            past_date = (today - timedelta(days=30)).isoformat()
            past_movie.physical_release_date = past_date
            past_movie.released = past_date

            upcoming_movie = self.make_movie()
            future_date = (today + timedelta(days=30)).isoformat()
            upcoming_movie.physical_release_date = future_date
            upcoming_movie.released = future_date

            missing_date_movie = self.make_movie()
            missing_date_movie.physical_release_date = ""
            missing_date_movie.released = ""

            release_payload = {
                "results": [
                    {
                        "iso_3166_1": "US",
                        "release_dates": [
                            {"type": 4, "release_date": "2026-08-10T00:00:00.000Z"},
                        ],
                    }
                ]
            }

            with patch.object(builder, "resolve_tmdb_id_for_movie", return_value=999) as resolve_tmdb_id:
                with patch.object(builder, "fetch_tmdb_json", return_value=release_payload):
                    checked, updated = builder.refresh_tmdb_release_dates_for_library(
                        [past_movie, upcoming_movie, missing_date_movie],
                        full_scan=False,
                    )

            self.assertEqual(resolve_tmdb_id.call_count, 2)
            self.assertEqual(checked, 2)
            self.assertEqual(updated, 2)
        finally:
            builder.close()

    def test_meta_includes_cinema_and_physical_release_fields(self) -> None:
        builder = build_catalog.GuideRapideBuilder()
        try:
            movie = self.make_movie()
            movie.physical_release_date = "2026-08-15"
            movie.cinema_release_date = "2026-03-10"

            meta = builder.to_meta(movie)
            self.assertEqual(meta.get("physicalRelease"), "2026-08-15")
            self.assertEqual(meta.get("cinemaRelease"), "2026-03-10")
            self.assertEqual(meta.get("releaseInfo"), "2026-08-15")
        finally:
            builder.close()


if __name__ == "__main__":
    unittest.main()
