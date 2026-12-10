"""Gelbooru-style API client."""

from __future__ import annotations

import logging

from ..config import DEFAULT_PAGE_SIZE
from ._safety import redact_params
from .base import BooruAuthError, BooruClient, Post, _parse_date
from .category_fetcher import _canonical_order

log = logging.getLogger("booru")

# Users type Danbooru's `~a ~b` for OR. Gelbooru-engine sites ignore that
# and split into two dialects that each return 0 for the other's form:
# Gelbooru proper wants `{a ~ b}`, Rule34 and Safebooru.org `( a ~ b )`.
_OR_STYLES = ("{{{}}}", "( {} )")
# base_url -> style that returned posts. Per process; re-probed next launch.
_OR_STYLE: dict[str, str] = {}


def translate_or(tags: str, style: str) -> str | None:
    """Rewrite `~a ~b c` into *style*, or None when there are no OR tokens."""
    tokens = tags.split()
    alts = [t[1:] for t in tokens if t.startswith("~") and len(t) > 1]
    if not alts:
        return None
    rest = [t for t in tokens if not (t.startswith("~") and len(t) > 1)]
    group = alts[0] if len(alts) == 1 else style.format(" ~ ".join(alts))
    return " ".join([group, *rest])


# Danbooru-family `order:X` -> Gelbooru-engine `sort:`. Every engine site
# tested agrees on this one form. Unknown values pass through untouched.
_ORDER_TO_SORT = {
    "order:score": "sort:score:desc",
    "order:score_asc": "sort:score:asc",
    "order:id": "sort:id:asc",
    "order:id_desc": "sort:id:desc",
    "order:random": "sort:random",
}


def translate_order(tags: str) -> str:
    return " ".join(_ORDER_TO_SORT.get(t, t) for t in tags.split())


# fields=tag_info type -> label. Rule34 and Safebooru.org return
# tag_info inline; gelbooru.com ignores the param (live-checked 2026_11_19).
_TAG_INFO_LABELS = {
    "tag": "General", "artist": "Artist", "character": "Character",
    "copyright": "Copyright", "metadata": "Meta",
}


class GelbooruClient(BooruClient):
    api_type = "gelbooru"

    def _post_view_url(self, post: Post) -> str:
        return f"{self.base_url}/index.php?page=post&s=view&id={post.id}"

    def _tag_api_url(self) -> str:
        return f"{self.base_url}/index.php"

    async def search(
        self, tags: str = "", page: int = 1, limit: int = DEFAULT_PAGE_SIZE
    ) -> list[Post]:
        tags = translate_order(tags)
        known = _OR_STYLE.get(self.base_url)
        posts: list[Post] = []
        for style in (known,) if known else _OR_STYLES:
            translated = translate_or(tags, style)
            if translated is None:
                return await self._search_once(tags, page, limit)
            posts = await self._search_once(translated, page, limit)
            if posts:
                _OR_STYLE[self.base_url] = style
                return posts
        return posts

    async def _search_once(self, tags: str, page: int, limit: int) -> list[Post]:
        # Gelbooru uses pid (0-indexed page) not page number
        params: dict = {
            "page": "dapi",
            "s": "post",
            "q": "index",
            "json": "1",
            "fields": "tag_info",
            "tags": tags,
            "limit": limit,
            "pid": page - 1,
        }
        if self.api_key and self.api_user:
            # Only send if they look like real values, not leftover URL fragments
            key = self.api_key.strip().lstrip("&")
            user = self.api_user.strip().lstrip("&")
            if key and not key.startswith("api_key="):
                params["api_key"] = key
            if user and not user.startswith("user_id="):
                params["user_id"] = user

        url = f"{self.base_url}/index.php"
        log.info(f"GET {url}")
        log.debug(f"  params: {redact_params(params)}")
        resp = await self._request("GET", url, params=params)
        log.info(f"  -> {resp.status_code}")
        if resp.status_code != 200:
            log.warning(f"  body: {resp.text[:500]}")
        resp.raise_for_status()

        try:
            data = resp.json()
        except Exception:
            log.warning(f"  non-JSON response: {resp.text[:200]}")
            return []
        log.debug(f"  json type: {type(data).__name__}, keys: {list(data.keys()) if isinstance(data, dict) else f'list[{len(data)}]'}")
        # Gelbooru wraps posts in {"post": [...]} or returns {"post": []}
        data = self._unwrap(data)

        posts = []
        for item in data:
            file_url = item.get("file_url", "")
            if not file_url:
                continue
            posts.append(
                Post(
                    id=item["id"],
                    file_url=file_url,
                    preview_url=item.get("preview_url"),
                    tags=self._decode_tags(item.get("tags", "")),
                    score=item.get("score", 0),
                    rating=item.get("rating"),
                    source=item.get("source"),
                    width=item.get("width", 0),
                    height=item.get("height", 0),
                    created_at=_parse_date(item.get("created_at") or item.get("change")),
                    tag_categories=self._tag_categories(item),
                )
            )
        # Background prefetch ONLY when the batch tag API is known to
        # work (persisted probe result = True, i.e. Gelbooru proper
        # with auth). One request covers all tags for the page, so the
        # cache is warm before the user clicks. Rule34/Safebooru.org
        # skip this (batch_api_works is False or None) — their only
        # path is per-post HTML which runs on click.
        if (
            self.category_fetcher is not None
            and self.category_fetcher._batch_api_works is True
        ):
            import asyncio
            asyncio.create_task(self.category_fetcher.prefetch_batch(posts))
        return self._stamp(posts)

    def _unwrap(self, data) -> list:
        """Normalize a Gelbooru-shape response body into a list of posts.

        A bare JSON *string* is not a payload, it is a refusal —
        rule34.xxx answers 200 with "Missing authentication. Go to
        api.rule34.xxx for more information" when the api_key/user_id
        pair is absent or rejected. Returning [] here would report that
        to the user as a search with no results.
        """
        if isinstance(data, str):
            log.warning("%s refused the request at HTTP 200: %r",
                        self.base_url, data[:200])
            raise BooruAuthError(
                "The site refused the request — check the API key and "
                "API user for this site."
            )
        if isinstance(data, dict):
            data = data.get("post", [])
        if not isinstance(data, list):
            return []
        return data

    @classmethod
    def _tag_categories(cls, item: dict) -> dict[str, list[str]]:
        """Categories from inline ``tag_info``, or {} when the site omits it."""
        info = item.get("tag_info")
        if not isinstance(info, list):
            return {}
        cats: dict[str, list[str]] = {}
        for entry in info:
            if not isinstance(entry, dict):
                continue
            label = _TAG_INFO_LABELS.get(entry.get("type"))
            name = entry.get("tag")
            if label and name:
                cats.setdefault(label, []).append(cls._decode_tags(name))
        return _canonical_order(cats)

    @staticmethod
    def _decode_tags(tags: str) -> str:
        from html import unescape
        return unescape(tags)

    async def get_post(self, post_id: int) -> Post | None:
        params: dict = {
            "page": "dapi",
            "s": "post",
            "q": "index",
            "json": "1",
            "fields": "tag_info",
            "id": post_id,
        }
        if self.api_key and self.api_user:
            params["api_key"] = self.api_key
            params["user_id"] = self.api_user

        resp = await self._request("GET", f"{self.base_url}/index.php", params=params)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = self._unwrap(resp.json())
        if not data:
            return None
        item = data[0]
        file_url = item.get("file_url", "")
        if not file_url:
            return None
        post = Post(
            id=item["id"],
            file_url=file_url,
            preview_url=item.get("preview_url"),
            tags=self._decode_tags(item.get("tags", "")),
            score=item.get("score", 0),
            rating=item.get("rating"),
            source=item.get("source"),
            width=item.get("width", 0),
            height=item.get("height", 0),
            created_at=_parse_date(item.get("created_at") or item.get("change")),
            tag_categories=self._tag_categories(item),
        )
        post.site_id = self.site_id
        if self.category_fetcher is not None:
            await self.category_fetcher.prefetch_batch([post])
        return post

    async def autocomplete(self, query: str, limit: int = 10) -> list[str]:
        try:
            resp = await self._request(
                "GET", f"{self.base_url}/index.php",
                params={
                    "page": "dapi",
                    "s": "tag",
                    "q": "index",
                    "json": "1",
                    "name_pattern": f"%{query}%",
                    "limit": limit,
                    "orderby": "count",
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                data = data.get("tag", [])
            return [t.get("name", "") for t in data if t.get("name")]
        except Exception as e:
            log.warning("Gelbooru autocomplete failed for %r: %s: %s",
                        query, type(e).__name__, e)
            return []
