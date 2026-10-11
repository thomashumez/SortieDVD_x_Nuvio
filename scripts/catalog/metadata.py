from __future__ import annotations

import json
import re
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote

from bs4 import BeautifulSoup

from .config import IMDB_SUGGESTION_API, OMDB_API_URL, TMDB_API_URL
from .models import ImdbMetadata, Movie
from .utils import (
    add_months,
    log,
    normalize_provider_image_url,
    normalize_text,
    parse_timestamp,
    parse_int,
    split_list,
    strip_accents,
    subtract_months,
)

class MetadataMixin:

    def matches_movie_identity(self, title: str, year: Optional[int], candidate_titles: list[str], candidate_year: Optional[int]) -> bool:
        if year is None or candidate_year is None:
            return False
        if candidate_year < self.config.min_movie_year or abs(candidate_year - year) > 1:
            return False

        def title_key(value: str) -> str:
            return normalize_text(re.sub(r"[^a-z0-9]+", " ", strip_accents(value).lower()))

        key = title_key(title)
        return bool(key) and any(title_key(candidate) == key for candidate in candidate_titles)

    def unresolved_imdb_cache_key(self, imdb_id: str) -> str:
        return f"unresolved_imdb::{imdb_id}"

    def should_defer_unresolved_imdb(self, imdb_id: str) -> bool:
        if not imdb_id:
            return False
        cooldown_days = max(0, int(self.config.unresolved_imdb_retry_days))
        if cooldown_days <= 0:
            return False

        marker = self.imdb_cache.get(self.unresolved_imdb_cache_key(imdb_id))
        if not isinstance(marker, dict):
            return False

        failed_at = str(marker.get("failed_at") or "")
        failed_dt = parse_timestamp(failed_at)
        if not failed_dt:
            return False

        age_days = (datetime.now(timezone.utc) - failed_dt).total_seconds() / 86400
        return age_days < cooldown_days

    def mark_unresolved_imdb(self, imdb_id: str) -> None:
        if not imdb_id:
            return
        key = self.unresolved_imdb_cache_key(imdb_id)
        marker = self.imdb_cache.get(key)
        attempts = 0
        if isinstance(marker, dict):
            attempts = int(marker.get("attempts") or 0)
        self.imdb_cache[key] = {
            "failed_at": datetime.now(timezone.utc).isoformat(),
            "attempts": attempts + 1,
        }

    def clear_unresolved_imdb(self, imdb_id: str) -> None:
        if not imdb_id:
            return
        self.imdb_cache.pop(self.unresolved_imdb_cache_key(imdb_id), None)

    def merge_metadata(self, primary: ImdbMetadata, secondary: ImdbMetadata) -> ImdbMetadata:
        return ImdbMetadata(
            title=primary.title or secondary.title,
            year=primary.year if primary.year is not None else secondary.year,
            director=primary.director or secondary.director,
            actors=primary.actors or secondary.actors,
            poster=primary.poster or secondary.poster,
            description=primary.description or secondary.description,
            genres=primary.genres or secondary.genres,
            rating=primary.rating or secondary.rating,
            voters=primary.voters if primary.voters is not None else secondary.voters,
            runtime=primary.runtime or secondary.runtime,
            trailer_url=primary.trailer_url or secondary.trailer_url,
            writers=primary.writers or secondary.writers,
            production_companies=primary.production_companies or secondary.production_companies,
            production_countries=primary.production_countries or secondary.production_countries,
            critic_ratings=primary.critic_ratings or secondary.critic_ratings,
            content_rating=primary.content_rating or secondary.content_rating,
            box_office=primary.box_office or secondary.box_office,
            awards=primary.awards or secondary.awards,
            metascore=primary.metascore or secondary.metascore,
            provider=primary.provider or secondary.provider,
        )

    def build_omdb_key_pool(self) -> list[str]:
        keys: list[str] = []
        if self.config.omdb_api_key:
            keys.append(self.config.omdb_api_key)
        if self.config.omdb_api_keys_raw:
            for raw in self.config.omdb_api_keys_raw.split(","):
                key = normalize_text(raw)
                if key:
                    keys.append(key)

        # Preserve order while dropping duplicates.
        return list(dict.fromkeys(keys))

    def fetch_omdb_json_with_key_fallback(self, params: dict[str, str]) -> Optional[dict]:
        if not self.omdb_api_keys:
            return None

        for key in self.omdb_api_keys:
            if key in self.omdb_unusable_keys:
                continue

            payload = self.fetch_json(OMDB_API_URL, params={**params, "apikey": key})
            if not payload:
                # OMDb returns invalid keys and exhausted quotas as HTTP 401/403/429
                # in addition to its JSON error form. Remember those keys too.
                if self.last_http_status in {401, 403, 429}:
                    self.omdb_unusable_keys.add(key)
                continue

            # Switch to next key when current key is invalid or daily quota is exhausted.
            response_ok = normalize_text(str(payload.get("Response") or "")).lower() == "true"
            if response_ok:
                return payload

            error_text = normalize_text(str(payload.get("Error") or "")).lower()
            if "invalid api key" in error_text or "request limit reached" in error_text:
                # Do not spend another request on a definitively unusable key
                # during this run. A fresh builder/run resets this set.
                self.omdb_unusable_keys.add(key)
                continue

            # For true content misses (movie not found), no need to try every key.
            return payload

        return None

    def should_use_omdb(self) -> bool:
        if self.metadata_provider == "imdb":
            return False
        return bool(self.omdb_api_keys)

    def should_use_tmdb(self, allow_when_omdb: bool = False) -> bool:
        if self.metadata_provider == "imdb":
            return False
        if self.metadata_provider == "omdb" and not allow_when_omdb:
            return False
        return bool(self.config.tmdb_api_key or self.config.tmdb_access_token)

    def fetch_tmdb_json(
        self,
        path: str,
        params: Optional[dict[str, str]] = None,
        include_default_language: bool = True,
        allow_when_omdb: bool = False,
    ) -> Optional[dict]:
        if not self.should_use_tmdb(allow_when_omdb=allow_when_omdb):
            return None

        query: dict[str, str] = {}
        headers: dict[str, str] = {}
        if self.config.tmdb_api_key:
            query["api_key"] = self.config.tmdb_api_key
        elif self.config.tmdb_access_token:
            headers["Authorization"] = f"Bearer {self.config.tmdb_access_token}"
            headers["accept"] = "application/json"

        if include_default_language:
            query["language"] = "fr-FR"
        if params:
            query.update(params)
        return self.fetch_json(
            f"{TMDB_API_URL}{path}",
            params=query,
            headers=headers or None,
        )

    def pick_tmdb_trailer_url(self, results: list[dict]) -> str:
        ranked: list[tuple[int, str]] = []
        for video in results:
            if not isinstance(video, dict):
                continue
            if normalize_text(str(video.get("site") or "")).lower() != "youtube":
                continue

            key = normalize_text(str(video.get("key") or ""))
            if not key:
                continue

            kind = normalize_text(str(video.get("type") or "")).lower()
            if kind not in {"trailer", "teaser"}:
                continue

            name = normalize_text(str(video.get("name") or "")).lower()
            official = bool(video.get("official"))
            score = 0
            if kind == "trailer":
                score += 100
            if official:
                score += 30
            if "official" in name:
                score += 10
            if "trailer" in name:
                score += 5

            ranked.append((score, f"https://www.youtube.com/watch?v={key}"))

        if not ranked:
            return ""
        ranked.sort(key=lambda item: item[0], reverse=True)
        return ranked[0][1]

    def resolve_tmdb_trailer_url(self, movie_id: int, seed_results: Optional[list[dict]] = None) -> str:
        # Try trailers in preferred language first (fr-FR), then widen to en-US and no language.
        if seed_results:
            url = self.pick_tmdb_trailer_url(seed_results)
            if url:
                return url

        for lang in ("en-US", ""):
            params: dict[str, str] = {}
            include_default_language = False
            if lang:
                params["language"] = lang
            videos_payload = self.fetch_tmdb_json(
                f"/movie/{movie_id}/videos",
                params=params,
                include_default_language=include_default_language,
            )
            if not isinstance(videos_payload, dict):
                continue
            results = videos_payload.get("results")
            if not isinstance(results, list):
                continue
            url = self.pick_tmdb_trailer_url(results)
            if url:
                return url

        return ""

    def youtube_search_trailer_url(self, imdb_id: str, title: str) -> str:
        query_parts = [imdb_id, title, "official trailer"]
        query = normalize_text(" ".join(x for x in query_parts if x))
        if not query:
            return ""
        return f"https://www.youtube.com/results?search_query={quote(query)}"

    def tmdb_poster_url(self, poster_path: str) -> str:
        normalized = normalize_text(poster_path)
        if not normalized:
            return ""
        if normalized.startswith("http://") or normalized.startswith("https://"):
            return normalized
        return f"https://image.tmdb.org/t/p/w780{normalized}"

    def tmdb_minutes_to_runtime(self, runtime_minutes: int) -> str:
        if runtime_minutes <= 0:
            return ""
        hours, mins = divmod(runtime_minutes, 60)
        if hours and mins:
            return f"{hours}h{mins:02d}"
        if hours:
            return f"{hours}h"
        return f"{mins}min"

    def tmdb_payload_to_metadata(self, details: dict) -> ImdbMetadata:
        title = normalize_text(str(details.get("title") or details.get("name") or ""))

        year = None
        release_date = normalize_text(str(details.get("release_date") or ""))
        year_match = re.match(r"(\d{4})", release_date)
        if year_match:
            year = int(year_match.group(1))

        directors: list[str] = []
        actors: list[str] = []

        credits = details.get("credits")
        if isinstance(credits, dict):
            crew = credits.get("crew")
            if isinstance(crew, list):
                for item in crew:
                    if not isinstance(item, dict):
                        continue
                    if str(item.get("job") or "").lower() != "director":
                        continue
                    name = normalize_text(str(item.get("name") or ""))
                    if name:
                        directors.append(name)

            cast = credits.get("cast")
            if isinstance(cast, list):
                for item in cast[:10]:
                    if not isinstance(item, dict):
                        continue
                    name = normalize_text(str(item.get("name") or ""))
                    if name:
                        actors.append(name)

        genres: list[str] = []
        genres_raw = details.get("genres")
        if isinstance(genres_raw, list):
            for item in genres_raw:
                if not isinstance(item, dict):
                    continue
                name = normalize_text(str(item.get("name") or ""))
                if name:
                    genres.append(name)

        production_companies: list[str] = []
        companies_raw = details.get("production_companies")
        if isinstance(companies_raw, list):
            for item in companies_raw:
                if not isinstance(item, dict):
                    continue
                name = normalize_text(str(item.get("name") or ""))
                if name:
                    production_companies.append(name)

        countries_raw = details.get("production_countries")
        countries = [
            normalize_text(str(item.get("name") or item.get("iso_3166_1") or ""))
            for item in countries_raw
            if isinstance(item, dict) and (item.get("name") or item.get("iso_3166_1"))
        ] if isinstance(countries_raw, list) else []

        trailer_url = normalize_text(str(details.get("_resolved_trailer_url") or ""))
        if not trailer_url:
            videos = details.get("videos")
            if isinstance(videos, dict):
                results = videos.get("results")
                if isinstance(results, list):
                    trailer_url = self.pick_tmdb_trailer_url(results)

        rating = ""
        vote_average = details.get("vote_average")
        if isinstance(vote_average, (int, float)) and vote_average > 0:
            rating = f"{vote_average:.1f}".rstrip("0").rstrip(".")

        ratings_map: dict[str, str] = {}
        if rating:
            ratings_map["TMDB"] = f"{rating}/10"

        voters = None
        vote_count = details.get("vote_count")
        if isinstance(vote_count, int) and vote_count > 0:
            voters = vote_count

        runtime = ""
        runtime_raw = details.get("runtime")
        if isinstance(runtime_raw, int):
            runtime = self.tmdb_minutes_to_runtime(runtime_raw)

        poster = self.tmdb_poster_url(str(details.get("poster_path") or ""))

        description = normalize_text(str(details.get("overview") or ""))

        return ImdbMetadata(
            title=title,
            year=year,
            director=list(dict.fromkeys(directors)) or None,
            actors=list(dict.fromkeys(actors)) or None,
            poster=poster,
            description=description,
            genres=list(dict.fromkeys(genres)) or None,
            rating=rating,
            voters=voters,
            runtime=runtime,
            trailer_url=trailer_url,
            writers=None,
            production_companies=list(dict.fromkeys(production_companies)) or None,
            production_countries=list(dict.fromkeys(countries)) or None,
            critic_ratings=ratings_map or None,
            content_rating="",
            box_office="",
            awards="",
            metascore="",
            provider="tmdb",
        )

    def omdb_payload_to_metadata(self, payload: dict) -> ImdbMetadata:
        title = normalize_text(str(payload.get("Title") or ""))

        year = None
        year_raw = normalize_text(str(payload.get("Year") or ""))
        year_match = re.match(r"(\d{4})", year_raw)
        if year_match:
            year = int(year_match.group(1))

        directors = split_list(str(payload.get("Director") or "").replace("N/A", ""))
        actors = split_list(str(payload.get("Actors") or "").replace("N/A", ""))
        writers = split_list(str(payload.get("Writer") or "").replace("N/A", ""))
        production_companies = split_list(str(payload.get("Production") or "").replace("N/A", ""))
        production_countries = split_list(str(payload.get("Country") or "").replace("N/A", ""))

        genres = split_list(str(payload.get("Genre") or "").replace("N/A", ""))

        rating = normalize_text(str(payload.get("imdbRating") or ""))
        if rating == "N/A":
            rating = ""

        voters_raw = normalize_text(str(payload.get("imdbVotes") or ""))
        voters = parse_int(voters_raw) if voters_raw and voters_raw != "N/A" else None

        runtime = normalize_text(str(payload.get("Runtime") or ""))
        if runtime == "N/A":
            runtime = ""

        poster = normalize_provider_image_url(str(payload.get("Poster") or "").strip())

        description = normalize_text(str(payload.get("Plot") or ""))
        if description == "N/A":
            description = ""

        content_rating = normalize_text(str(payload.get("Rated") or ""))
        if content_rating == "N/A":
            content_rating = ""

        box_office = normalize_text(str(payload.get("BoxOffice") or ""))
        if box_office == "N/A":
            box_office = ""

        ratings_map: dict[str, str] = {}
        ratings_raw = payload.get("Ratings")
        if isinstance(ratings_raw, list):
            for item in ratings_raw:
                if not isinstance(item, dict):
                    continue
                source = normalize_text(str(item.get("Source") or ""))
                value = normalize_text(str(item.get("Value") or ""))
                if source and value:
                    ratings_map[source] = value

        awards = normalize_text(str(payload.get("Awards") or ""))
        if awards == "N/A":
            awards = ""

        metascore = normalize_text(str(payload.get("Metascore") or ""))
        if metascore == "N/A":
            metascore = ""

        return ImdbMetadata(
            title=title,
            year=year,
            director=directors or None,
            actors=actors or None,
            poster=poster,
            description=description,
            genres=genres or None,
            rating=rating,
            voters=voters,
            runtime=runtime,
            trailer_url="",
            writers=writers or None,
            production_companies=production_companies or None,
            production_countries=production_countries or None,
            critic_ratings=ratings_map or None,
            content_rating=content_rating,
            box_office=box_office,
            awards=awards,
            metascore=metascore,
            provider="omdb",
        )

    def lookup_imdb_id_via_omdb(self, title: str, year: Optional[int]) -> str:
        if not self.should_use_omdb():
            return ""

        cleaned_title = normalize_text(title)
        if not cleaned_title:
            return ""

        if year is None or year < self.config.min_movie_year:
            return ""
        cache_key = f"omdb_search_v2::{cleaned_title.lower()}::{year}"
        cached = self.imdb_cache.get(cache_key)
        if isinstance(cached, dict):
            imdb_id = str(cached.get("imdb_id", ""))
            if re.fullmatch(r"tt\d+", imdb_id):
                return imdb_id

        params = {"t": cleaned_title, "plot": "short", "type": "movie"}
        if year is not None:
            params["y"] = str(year)

        payload = self.fetch_omdb_json_with_key_fallback(params=params)
        if not payload or str(payload.get("Response", "")).lower() != "true":
            return ""

        candidate_year = parse_int(str(payload.get("Year") or ""))
        if payload.get("Type") != "movie" or not self.matches_movie_identity(
            cleaned_title, year, [str(payload.get("Title") or "")], candidate_year
        ):
            return ""

        imdb_id = normalize_text(str(payload.get("imdbID") or ""))
        if not re.fullmatch(r"tt\d+", imdb_id):
            return ""

        self.imdb_cache[cache_key] = {"imdb_id": imdb_id}
        self.imdb_cache[imdb_id] = asdict(self.omdb_payload_to_metadata(payload))
        return imdb_id

    def lookup_imdb_id_via_tmdb(self, title: str, year: Optional[int]) -> str:
        if not self.should_use_tmdb():
            return ""

        cleaned_title = normalize_text(title)
        if not cleaned_title:
            return ""

        if year is None or year < self.config.min_movie_year:
            return ""
        cache_key = f"tmdb_search_v2::{cleaned_title.lower()}::{year}"
        cached = self.imdb_cache.get(cache_key)
        if isinstance(cached, dict):
            imdb_id = str(cached.get("imdb_id", ""))
            if re.fullmatch(r"tt\d+", imdb_id):
                return imdb_id

        # Try language-aware searches first, then fallback to language-neutral.
        search_attempts: list[tuple[str, str]] = [(cleaned_title, "fr-FR")]
        if strip_accents(cleaned_title) != cleaned_title:
            search_attempts.append((strip_accents(cleaned_title), "fr-FR"))
        search_attempts.append((cleaned_title, "en-US"))
        search_attempts.append((cleaned_title, ""))

        seen_attempts: set[tuple[str, str]] = set()
        for search_query, language in search_attempts:
            key = (search_query, language)
            if key in seen_attempts:
                continue
            seen_attempts.add(key)

            params = {"query": search_query, "include_adult": "false"}
            if year is not None:
                params["year"] = str(year)
            if language:
                params["language"] = language

            search_payload = self.fetch_tmdb_json(
                "/search/movie",
                params=params,
                include_default_language=False,
            )
            if not search_payload:
                continue

            results = search_payload.get("results")
            if not isinstance(results, list):
                continue

            matches: dict[int, int] = {}
            for item in results:
                if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                    continue
                date = str(item.get("release_date") or "")
                candidate_year = int(date[:4]) if re.match(r"^\d{4}-\d{2}-\d{2}$", date) else None
                if self.matches_movie_identity(
                    cleaned_title, year,
                    [str(item.get("title") or ""), str(item.get("original_title") or "")],
                    candidate_year,
                ):
                    matches[item["id"]] = abs(candidate_year - year)
            if not matches:
                continue
            closest = min(matches.values())
            best_ids = [movie_id for movie_id, distance in matches.items() if distance == closest]
            if len(best_ids) != 1:
                # Two homonyms with the same year cannot be resolved safely by title.
                return ""
            external = self.fetch_tmdb_json(
                f"/movie/{best_ids[0]}/external_ids",
                include_default_language=False,
            )
            if not isinstance(external, dict):
                continue
            imdb_id = normalize_text(str(external.get("imdb_id") or ""))
            if not re.fullmatch(r"tt\d+", imdb_id):
                continue
            self.imdb_cache[cache_key] = {"imdb_id": imdb_id}
            return imdb_id

        return ""

    def fetch_omdb_metadata_by_imdb_id(self, imdb_id: str) -> ImdbMetadata:
        if not self.should_use_omdb() or not re.fullmatch(r"tt\d+", imdb_id):
            return ImdbMetadata()

        params = {"i": imdb_id, "plot": "full"}
        payload = self.fetch_omdb_json_with_key_fallback(params=params)
        if not payload or str(payload.get("Response", "")).lower() != "true":
            return ImdbMetadata()

        meta = self.omdb_payload_to_metadata(payload)
        self.imdb_cache[imdb_id] = asdict(meta)
        return meta

    def fetch_tmdb_metadata_by_imdb_id(
        self,
        imdb_id: str,
        allow_when_omdb: bool = False,
        include_details: bool = True,
    ) -> ImdbMetadata:
        if not self.should_use_tmdb(allow_when_omdb=allow_when_omdb) or not re.fullmatch(r"tt\d+", imdb_id):
            return ImdbMetadata()

        find_payload = self.fetch_tmdb_json(
            f"/find/{imdb_id}",
            params={"external_source": "imdb_id"},
            allow_when_omdb=allow_when_omdb,
        )
        if not find_payload:
            return ImdbMetadata()

        movie_results = find_payload.get("movie_results")
        if not isinstance(movie_results, list) or not movie_results:
            return ImdbMetadata()

        first = movie_results[0]
        if not isinstance(first, dict):
            return ImdbMetadata()

        movie_id = first.get("id")
        if not isinstance(movie_id, int):
            return ImdbMetadata()

        if not include_details:
            meta = self.tmdb_payload_to_metadata(first)
            self.imdb_cache[imdb_id] = asdict(meta)
            return meta

        details = self.fetch_tmdb_json(
            f"/movie/{movie_id}",
            params={"append_to_response": "credits,videos"},
            allow_when_omdb=allow_when_omdb,
        )
        if not isinstance(details, dict):
            return ImdbMetadata()

        seed_results = None
        videos = details.get("videos")
        if isinstance(videos, dict):
            maybe_results = videos.get("results")
            if isinstance(maybe_results, list):
                seed_results = maybe_results

        trailer_url = self.resolve_tmdb_trailer_url(movie_id, seed_results=seed_results)
        if trailer_url:
            details["_resolved_trailer_url"] = trailer_url

        meta = self.tmdb_payload_to_metadata(details)
        if not meta.trailer_url:
            meta.trailer_url = self.youtube_search_trailer_url(imdb_id, meta.title)
        self.imdb_cache[imdb_id] = asdict(meta)
        return meta

    def lookup_imdb_id_by_title(self, title: str, year: Optional[int]) -> str:
        cleaned_title = normalize_text(title)
        if not cleaned_title:
            return ""

        omdb_imdb_id = self.lookup_imdb_id_via_omdb(cleaned_title, year)
        if omdb_imdb_id:
            return omdb_imdb_id

        tmdb_imdb_id = self.lookup_imdb_id_via_tmdb(cleaned_title, year)
        if tmdb_imdb_id:
            return tmdb_imdb_id

        if not self.config.enable_imdb_suggestion_fallback:
            return ""

        if year is None or year < self.config.min_movie_year:
            return ""
        cache_key = f"search_v2::{cleaned_title.lower()}::{year}"
        cached = self.imdb_cache.get(cache_key)
        if isinstance(cached, dict):
            imdb_id = str(cached.get("imdb_id", ""))
            if re.fullmatch(r"tt\d+", imdb_id):
                return imdb_id

        normalized_query = strip_accents(cleaned_title).lower()
        safe_query = re.sub(r"[^a-z0-9 ]+", " ", normalized_query)
        safe_query = normalize_text(safe_query)
        if not safe_query:
            return ""

        first = safe_query[0]
        encoded_query = quote(safe_query)
        url = f"{IMDB_SUGGESTION_API}/{first}/{encoded_query}.json"
        raw = self.fetch_url(url)
        if not raw:
            return ""

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return ""

        candidates = payload.get("d") if isinstance(payload, dict) else None
        if not isinstance(candidates, list):
            return ""

        matches: dict[str, int] = {}

        for item in candidates:
            if not isinstance(item, dict):
                continue
            imdb_id = str(item.get("id", ""))
            if not re.fullmatch(r"tt\d+", imdb_id):
                continue

            item_title = normalize_text(str(item.get("l", "")))
            if not item_title:
                continue

            if item.get("qid") not in {"movie", "tvMovie"} and item.get("q") not in {"feature", "TV movie"}:
                continue

            item_year = item.get("y")
            if not isinstance(item_year, int) or not self.matches_movie_identity(cleaned_title, year, [item_title], item_year):
                continue

            matches[imdb_id] = abs(item_year - year)

        closest = min(matches.values()) if matches else None
        best_ids = [imdb_id for imdb_id, distance in matches.items() if distance == closest]
        best_id = best_ids[0] if len(best_ids) == 1 else ""
        if best_id:
            self.imdb_cache[cache_key] = {"imdb_id": best_id}
        return best_id

    def fetch_imdb_metadata(self, imdb_id: str, allow_backfill: bool = True) -> ImdbMetadata:
        if not imdb_id:
            return ImdbMetadata()

        cached_meta: Optional[ImdbMetadata] = None
        cached = self.imdb_cache.get(imdb_id)
        if isinstance(cached, dict):
            try:
                cached_meta = ImdbMetadata(**cached)
                normalized_cached_poster = normalize_provider_image_url(cached_meta.poster)
                if cached_meta.poster != normalized_cached_poster:
                    cached_payload = asdict(cached_meta)
                    cached_payload["poster"] = normalized_cached_poster
                    cached_meta = ImdbMetadata(**cached_payload)
                if not allow_backfill:
                    return cached_meta
            except TypeError:
                cached_meta = None

        # In strict OMDb mode, prioritize poster/source completeness and avoid
        # spending request budget on TMDb enrichment during this pass.
        if self.metadata_provider == "omdb" and self.config.require_omdb_metadata:
            if (
                cached_meta
                and cached_meta.provider == "omdb"
                and normalize_provider_image_url(cached_meta.poster)
            ):
                return cached_meta

            omdb_meta = self.fetch_omdb_metadata_by_imdb_id(imdb_id)
            normalized_omdb_poster = normalize_provider_image_url(omdb_meta.poster)
            omdb_meta_clean = omdb_meta
            if omdb_meta.poster != normalized_omdb_poster:
                cleaned_payload = asdict(omdb_meta)
                cleaned_payload["poster"] = normalized_omdb_poster
                omdb_meta_clean = ImdbMetadata(**cleaned_payload)

            merged_omdb = omdb_meta_clean
            if not normalized_omdb_poster:
                # OMDb can return missing poster values for some titles.
                # Use TMDb only as a targeted poster fallback in strict mode.
                tmdb_meta = self.fetch_tmdb_metadata_by_imdb_id(
                    imdb_id,
                    allow_when_omdb=True,
                    include_details=False,
                )
                merged_omdb = self.merge_metadata(omdb_meta_clean, tmdb_meta)

            merged_omdb = self.merge_metadata(merged_omdb, cached_meta or ImdbMetadata())
            if merged_omdb.title or merged_omdb.poster or merged_omdb.description:
                self.imdb_cache[imdb_id] = asdict(merged_omdb)
                return merged_omdb

            if cached_meta:
                return cached_meta
            return ImdbMetadata()

        if cached_meta and (self.metadata_provider != "omdb" or cached_meta.provider == "omdb"):
            needs_tmdb_backfill = (
                not normalize_text(cached_meta.trailer_url)
                or not cached_meta.production_companies
            )
            if not needs_tmdb_backfill:
                return cached_meta

            tmdb_meta = self.fetch_tmdb_metadata_by_imdb_id(imdb_id)
            merged_cached = self.merge_metadata(cached_meta, tmdb_meta)
            self.imdb_cache[imdb_id] = asdict(merged_cached)
            return merged_cached

        if self.metadata_provider == "tmdb":
            tmdb_meta = self.fetch_tmdb_metadata_by_imdb_id(
                imdb_id,
                allow_when_omdb=True,
                include_details=False,
            )
            if normalize_provider_image_url(tmdb_meta.poster):
                merged = tmdb_meta
            else:
                omdb_meta = self.fetch_omdb_metadata_by_imdb_id(imdb_id)
                merged = self.merge_metadata(tmdb_meta, omdb_meta)
        else:
            omdb_meta = self.fetch_omdb_metadata_by_imdb_id(imdb_id)
            tmdb_meta = self.fetch_tmdb_metadata_by_imdb_id(imdb_id)
            merged = self.merge_metadata(omdb_meta, tmdb_meta)

        if merged.title or merged.poster or merged.description or merged.trailer_url:
            self.imdb_cache[imdb_id] = asdict(merged)
            return merged

        if not self.config.enable_imdb_html_fallback:
            return ImdbMetadata()

        url = f"https://www.imdb.com/title/{imdb_id}/"
        html = self.fetch_url(url)
        if not html:
            return ImdbMetadata()

        soup = BeautifulSoup(html, "lxml")
        data = {}
        for tag in soup.select('script[type="application/ld+json"]'):
            text = tag.string or tag.get_text("", strip=True)
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                continue

            if isinstance(parsed, dict) and parsed.get("@type") == "Movie":
                data = parsed
                break
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and item.get("@type") == "Movie":
                        data = item
                        break
                if data:
                    break

        if not data:
            return ImdbMetadata()

        rating = ""
        voters = None
        aggregate = data.get("aggregateRating")
        if isinstance(aggregate, dict):
            rating_raw = aggregate.get("ratingValue")
            if isinstance(rating_raw, (int, float, str)):
                rating = str(rating_raw)
            voters_raw = aggregate.get("ratingCount")
            if isinstance(voters_raw, (int, float, str)):
                voters = parse_int(str(voters_raw))

        runtime = ""
        duration_raw = data.get("duration")
        if isinstance(duration_raw, str):
            m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", duration_raw)
            if m:
                h = int(m.group(1) or 0)
                mins = int(m.group(2) or 0)
                if h and mins:
                    runtime = f"{h}h{mins:02d}"
                elif h:
                    runtime = f"{h}h"
                elif mins:
                    runtime = f"{mins}min"

        genres: list[str] = []
        genre_raw = data.get("genre")
        if isinstance(genre_raw, str):
            genres = [normalize_text(genre_raw)]
        elif isinstance(genre_raw, list):
            genres = [normalize_text(str(x)) for x in genre_raw if normalize_text(str(x))]

        directors: list[str] = []
        director_raw = data.get("director")
        if isinstance(director_raw, dict):
            name = normalize_text(str(director_raw.get("name") or ""))
            if name:
                directors.append(name)
        elif isinstance(director_raw, list):
            for item in director_raw:
                if not isinstance(item, dict):
                    continue
                name = normalize_text(str(item.get("name") or ""))
                if name:
                    directors.append(name)

        actors: list[str] = []
        actor_raw = data.get("actor")
        if isinstance(actor_raw, dict):
            name = normalize_text(str(actor_raw.get("name") or ""))
            if name:
                actors.append(name)
        elif isinstance(actor_raw, list):
            for item in actor_raw:
                if not isinstance(item, dict):
                    continue
                name = normalize_text(str(item.get("name") or ""))
                if name:
                    actors.append(name)

        year = None
        date_published = normalize_text(str(data.get("datePublished") or ""))
        year_match = re.match(r"(\d{4})", date_published)
        if year_match:
            year = int(year_match.group(1))

        trailer_url = ""
        trailer_raw = data.get("trailer")
        if isinstance(trailer_raw, dict):
            trailer_url = normalize_text(
                str(trailer_raw.get("embedUrl") or trailer_raw.get("url") or "")
            )

        writers: list[str] = []
        writer_raw = data.get("creator")
        if isinstance(writer_raw, dict):
            name = normalize_text(str(writer_raw.get("name") or ""))
            if name:
                writers.append(name)
        elif isinstance(writer_raw, list):
            for item in writer_raw:
                if not isinstance(item, dict):
                    continue
                name = normalize_text(str(item.get("name") or ""))
                if name:
                    writers.append(name)

        meta = ImdbMetadata(
            title=normalize_text(str(data.get("name") or "")),
            year=year,
            director=list(dict.fromkeys(directors)) or None,
            actors=list(dict.fromkeys(actors)) or None,
            poster=normalize_provider_image_url(str(data.get("image") or "").strip()),
            description=normalize_text(str(data.get("description") or "")),
            genres=genres,
            rating=rating,
            voters=voters,
            runtime=runtime,
            trailer_url=trailer_url,
            writers=list(dict.fromkeys(writers)) or None,
            production_companies=None,
            critic_ratings=None,
            content_rating="",
            box_office="",
            awards="",
            metascore="",
            provider="imdb",
        )
        self.imdb_cache[imdb_id] = asdict(meta)
        return meta

    def has_cached_imdb_metadata(self, imdb_id: str) -> bool:
        if not imdb_id:
            return False
        cached = self.imdb_cache.get(imdb_id)
        return isinstance(cached, dict)

    def apply_imdb_metadata(self, movie: Movie, allow_network: bool = True) -> bool:
        if not movie.imdb_id:
            return False

        if not allow_network and not self.has_cached_imdb_metadata(movie.imdb_id):
            return False

        imdb = self.fetch_imdb_metadata(movie.imdb_id, allow_backfill=allow_network)
        if movie.year is not None and imdb.year is not None and (
            abs(movie.year - imdb.year) > 1
            or (movie.year >= self.config.min_movie_year and imdb.year < self.config.min_movie_year)
        ):
            # Discard an incorrect identifier rather than enriching a different homonym.
            movie.imdb_id = ""
            movie.tmdb_id = None
            movie.poster = ""
            movie.metadata_source = ""
            self.ensure_canonical_id(movie)
            return True
        changed = False

        if imdb.production_countries and not self.has_production_countries(movie):
            movie.production_countries = imdb.production_countries
            changed = True

        if imdb.provider and movie.metadata_source != imdb.provider:
            movie.metadata_source = imdb.provider
            changed = True

        if imdb.title and movie.title != imdb.title:
            movie.title = imdb.title
            changed = True
        if imdb.year is not None and movie.year != imdb.year:
            movie.year = imdb.year
            changed = True
        if imdb.director and movie.director != imdb.director:
            movie.director = imdb.director
            changed = True
        if imdb.actors and movie.actors != imdb.actors:
            movie.actors = imdb.actors
            changed = True
        provider_poster = normalize_provider_image_url(imdb.poster)
        if provider_poster and movie.poster != provider_poster:
            movie.poster = provider_poster
            changed = True
        if imdb.description and movie.synopsis != imdb.description:
            movie.synopsis = imdb.description
            changed = True
        if imdb.genres and movie.genres != imdb.genres:
            movie.genres = imdb.genres
            changed = True
        if imdb.rating and movie.rating != imdb.rating:
            movie.rating = imdb.rating
            changed = True
        if imdb.voters is not None and movie.voters != imdb.voters:
            movie.voters = imdb.voters
            changed = True
        if imdb.runtime and movie.runtime != imdb.runtime:
            movie.runtime = imdb.runtime
            changed = True
        if imdb.trailer_url and movie.trailer_url != imdb.trailer_url:
            movie.trailer_url = imdb.trailer_url
            changed = True
        if imdb.writers and movie.writers != imdb.writers:
            movie.writers = imdb.writers
            changed = True
        if imdb.production_companies and movie.production_companies != imdb.production_companies:
            movie.production_companies = imdb.production_companies
            changed = True
        if imdb.critic_ratings and movie.critic_ratings != imdb.critic_ratings:
            movie.critic_ratings = imdb.critic_ratings
            changed = True
        if imdb.content_rating and movie.content_rating != imdb.content_rating:
            movie.content_rating = imdb.content_rating
            changed = True
        if imdb.box_office and movie.box_office != imdb.box_office:
            movie.box_office = imdb.box_office
            changed = True
        if imdb.awards and movie.awards != imdb.awards:
            movie.awards = imdb.awards
            changed = True
        if imdb.metascore and movie.metascore != imdb.metascore:
            movie.metascore = imdb.metascore
            changed = True

        return changed

    def refresh_production_countries(self, movies: list[Movie]) -> tuple[int, int]:
        """Resolve missing countries before catalog classification, within existing caps."""
        if self.metadata_backfill_mode == "off":
            return 0, 0
        today = datetime.now(timezone.utc).date()
        first_day = subtract_months(today, 12).isoformat()
        last_day = add_months(today, 12).isoformat()
        checked = updated = 0
        for movie in movies:
            if checked >= self.config.max_country_backfill_per_run:
                break
            if self.config.max_metadata_api_lookups_per_run > 0 and self.metadata_api_requests >= self.config.max_metadata_api_lookups_per_run:
                break
            if self.has_production_countries(movie) or movie.year is None or movie.year < self.config.min_movie_year:
                continue
            if not movie.physical_available or movie.release_type not in {"dvd", "bluray", "dvd+bluray", "physical"}:
                continue
            if not (first_day <= movie.physical_release_date <= last_day):
                continue
            checked += 1
            if not movie.imdb_id:
                movie.imdb_id = self.lookup_imdb_id_by_title(movie.title, movie.year)
                self.ensure_canonical_id(movie)
            if not movie.imdb_id:
                continue
            meta = self.fetch_omdb_metadata_by_imdb_id(movie.imdb_id) if self.should_use_omdb() else ImdbMetadata()
            if not meta.production_countries and self.should_use_tmdb(allow_when_omdb=True):
                tmdb_id = self.resolve_tmdb_id_for_movie(movie)
                if tmdb_id is not None:
                    details = self.fetch_tmdb_json(f"/movie/{tmdb_id}", allow_when_omdb=True)
                    if isinstance(details, dict):
                        if details.get("imdb_id") and details["imdb_id"] != movie.imdb_id:
                            continue
                        meta = self.tmdb_payload_to_metadata(details)
            if not meta.production_countries or meta.year is None or abs(meta.year - movie.year) > 1 or meta.year < self.config.min_movie_year:
                continue
            movie.production_countries = meta.production_countries
            updated += 1
            cached = self.imdb_cache.get(movie.imdb_id)
            if isinstance(cached, dict):
                cached["production_countries"] = meta.production_countries
            else:
                self.imdb_cache[movie.imdb_id] = asdict(meta)
            if movie.guide_rapide_id < self.TMDB_SYNTHETIC_ID_OFFSET:
                self.write_cached_movie(movie)
        log(f"[{self.elapsed()}] Metadata country backfill: checked={checked}, updated={updated}")
        return checked, updated

    def should_refresh_poster_from_imdb(self, movie: Movie) -> bool:
        if not movie.imdb_id:
            return False
        if not movie.poster:
            return True
        lowered = movie.poster.lower()
        if lowered.startswith("http://"):
            return True
        if "guide-rapide.com" in lowered:
            return True
        return False

    def should_refresh_trailer_from_api(self, movie: Movie) -> bool:
        if not movie.imdb_id:
            return False
        return not normalize_text(movie.trailer_url)

    def should_backfill_metadata(self, movie: Movie) -> bool:
        if self.config.require_omdb_metadata and self.metadata_provider == "omdb":
            return True

        if not movie.imdb_id:
            return False

        if self.metadata_backfill_mode == "off":
            return False

        if self.metadata_backfill_mode == "deep":
            return True

        # smart mode: refresh only when key high-value fields are missing.
        needs_poster = self.should_refresh_poster_from_imdb(movie)
        needs_trailer = self.should_refresh_trailer_from_api(movie)
        return needs_poster or needs_trailer

    def refresh_catalog_posters(self, catalogs: dict[str, list[Movie]]) -> tuple[int, int]:
        refreshed = 0
        seen_ids: set[str] = set()

        if self.metadata_backfill_mode == "off":
            return refreshed, self.metadata_backfill_attempts

        for entries in catalogs.values():
            for movie in entries:
                if (
                    self.config.max_imdb_poster_refresh_per_run > 0
                    and refreshed >= self.config.max_imdb_poster_refresh_per_run
                ):
                    return refreshed, self.metadata_backfill_attempts
                if (
                    self.config.max_metadata_api_lookups_per_run > 0
                    and self.metadata_api_requests >= self.config.max_metadata_api_lookups_per_run
                ):
                    return refreshed, self.metadata_backfill_attempts
                if movie.id in seen_ids:
                    continue
                seen_ids.add(movie.id)

                if not movie.imdb_id:
                    resolved_imdb_id = self.lookup_imdb_id_by_title(movie.title, movie.year)
                    if resolved_imdb_id:
                        movie.imdb_id = resolved_imdb_id
                        movie.id = self.canonical_movie_id(movie.guide_rapide_id, resolved_imdb_id)

                if movie.imdb_id and self.should_defer_unresolved_imdb(movie.imdb_id):
                    self.metadata_deferred_unresolved += 1
                    continue

                movie.poster = normalize_provider_image_url(movie.poster)
                if not self.should_backfill_metadata(movie):
                    continue

                self.metadata_backfill_attempts += 1
                changed = self.apply_imdb_metadata(movie, allow_network=True)

                has_metadata_source = bool(normalize_text(movie.metadata_source))
                has_poster = bool(normalize_provider_image_url(movie.poster))
                if movie.imdb_id:
                    if has_metadata_source and has_poster:
                        self.clear_unresolved_imdb(movie.imdb_id)
                    else:
                        self.mark_unresolved_imdb(movie.imdb_id)

                if changed:
                    self.write_cached_movie(movie)
                    refreshed += 1

        return refreshed, self.metadata_backfill_attempts
