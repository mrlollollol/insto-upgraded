"""Hybrid backend: tries independent primary backend first, falls back to HikerAPI."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

from insto.backends._base import OSINTBackend
from insto.exceptions import (
    AuthInvalid,
    BackendError,
    Banned,
    PostNotFound,
    PostPrivate,
    ProfileBlocked,
    ProfileDeleted,
    ProfileNotFound,
    ProfilePrivate,
    RateLimited,
    Transient,
)
from insto.models import (
    Comment,
    Highlight,
    HighlightItem,
    Place,
    Post,
    Profile,
    Quota,
    Story,
    User,
)
from insto.service.metrics import MetricsSnapshot

T = TypeVar("T")

_NON_FALLBACK_ERRORS = (
    ProfileNotFound,
    ProfileDeleted,
    ProfilePrivate,
    ProfileBlocked,
    PostNotFound,
    PostPrivate,
)
_FALLBACK_TRIGGERS = (
    AuthInvalid,
    RateLimited,
    Banned,
    Transient,
    NotImplementedError,
)


class HybridBackend(OSINTBackend):
    """Compose an independent primary backend with an optional paid fallback backend."""

    def __init__(self, *, primary: OSINTBackend, fallback: OSINTBackend) -> None:
        self.primary = primary
        self.fallback = fallback
        self.capabilities = primary.capabilities | fallback.capabilities
        self._last_error: BaseException | None = None

    async def _call(self, fn: Callable[[OSINTBackend], Awaitable[T]]) -> T:
        try:
            return await fn(self.primary)
        except _NON_FALLBACK_ERRORS:
            raise
        except _FALLBACK_TRIGGERS as exc:
            self._last_error = exc
            return await fn(self.fallback)
        except BackendError as exc:
            self._last_error = exc
            return await fn(self.fallback)

    async def _iter(
        self,
        fn: Callable[[OSINTBackend], AsyncIterator[T]],
    ) -> AsyncIterator[T]:
        yielded_any = False
        try:
            async for item in fn(self.primary):
                yielded_any = True
                yield item
            return
        except _NON_FALLBACK_ERRORS:
            raise
        except (*_FALLBACK_TRIGGERS, BackendError) as exc:
            self._last_error = exc
            if yielded_any:
                raise
        async for item in fn(self.fallback):
            yield item

    async def resolve_target(self, username: str) -> str:
        return await self._call(lambda b: b.resolve_target(username))

    async def get_profile(self, pk: str) -> Profile:
        return await self._call(lambda b: b.get_profile(pk))

    async def get_profile_by_username(self, username: str) -> Profile:
        return await self._call(lambda b: b.get_profile_by_username(username))

    async def get_user_about(self, pk: str) -> dict[str, Any]:
        return await self._call(lambda b: b.get_user_about(pk))

    async def iter_user_posts(self, pk: str, *, limit: int | None = None) -> AsyncIterator[Post]:
        async for item in self._iter(lambda b: b.iter_user_posts(pk, limit=limit)):
            yield item

    async def iter_user_followers(
        self, pk: str, *, limit: int | None = None
    ) -> AsyncIterator[User]:
        async for item in self._iter(lambda b: b.iter_user_followers(pk, limit=limit)):
            yield item

    async def iter_user_following(
        self, pk: str, *, limit: int | None = None
    ) -> AsyncIterator[User]:
        async for item in self._iter(lambda b: b.iter_user_following(pk, limit=limit)):
            yield item

    async def iter_user_tagged(self, pk: str, *, limit: int | None = None) -> AsyncIterator[Post]:
        async for item in self._iter(lambda b: b.iter_user_tagged(pk, limit=limit)):
            yield item

    async def iter_user_highlights(
        self, pk: str, *, limit: int | None = None
    ) -> AsyncIterator[Highlight]:
        async for item in self._iter(lambda b: b.iter_user_highlights(pk, limit=limit)):
            yield item

    async def iter_highlight_items(
        self, highlight_id: str, *, limit: int | None = None
    ) -> AsyncIterator[HighlightItem]:
        async for item in self._iter(lambda b: b.iter_highlight_items(highlight_id, limit=limit)):
            yield item

    async def iter_post_comments(
        self, media_pk: str, *, limit: int | None = None
    ) -> AsyncIterator[Comment]:
        async for item in self._iter(lambda b: b.iter_post_comments(media_pk, limit=limit)):
            yield item

    async def iter_post_likers(
        self, media_pk: str, *, limit: int | None = None
    ) -> AsyncIterator[User]:
        async for item in self._iter(lambda b: b.iter_post_likers(media_pk, limit=limit)):
            yield item

    async def iter_user_stories(self, pk: str, *, limit: int | None = None) -> AsyncIterator[Story]:
        async for item in self._iter(lambda b: b.iter_user_stories(pk, limit=limit)):
            yield item

    async def get_suggested(self, pk: str) -> list[User]:
        return await self._call(lambda b: b.get_suggested(pk))

    async def iter_hashtag_posts(
        self, tag: str, *, limit: int | None = None
    ) -> AsyncIterator[Post]:
        async for item in self._iter(lambda b: b.iter_hashtag_posts(tag, limit=limit)):
            yield item

    async def iter_search_users(
        self, query: str, *, limit: int | None = None
    ) -> AsyncIterator[User]:
        async for item in self._iter(lambda b: b.iter_search_users(query, limit=limit)):
            yield item

    async def get_post_by_ref(self, ref: str) -> Post:
        return await self._call(lambda b: b.get_post_by_ref(ref))

    async def get_post_v2(self, pk: str) -> Post:
        async def _try(b: OSINTBackend) -> Post:
            getter = getattr(b, "get_post_v2", None)
            if callable(getter):
                res: Post = await getter(pk)
                return res
            raise NotImplementedError("get_post_v2 not supported")

        return await self._call(_try)

    async def search_places(self, query: str, *, limit: int = 20) -> list[Place]:
        return await self._call(lambda b: b.search_places(query, limit=limit))

    async def iter_place_posts(
        self, place_pk: str, *, limit: int | None = None
    ) -> AsyncIterator[Post]:
        async for item in self._iter(lambda b: b.iter_place_posts(place_pk, limit=limit)):
            yield item

    def get_quota(self) -> Quota:
        q = self.fallback.get_quota()
        return q if q.remaining is not None else self.primary.get_quota()

    def get_last_error(self) -> BaseException | None:
        return self._last_error or self.primary.get_last_error() or self.fallback.get_last_error()

    def get_schema_drift_count(self) -> int:
        return self.primary.get_schema_drift_count() + self.fallback.get_schema_drift_count()

    def get_metrics(self) -> MetricsSnapshot:
        return self.primary.get_metrics()

    async def aclose(self) -> None:
        await self.primary.aclose()
        await self.fallback.aclose()
