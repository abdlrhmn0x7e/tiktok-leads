from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterable, Callable, Iterable

from tiktok_leads.db import FollowingState
from tiktok_leads.models import CandidateProfile


class TikTokSource(ABC):
    @abstractmethod
    def profiles_from_handles(
        self,
        handles: Iterable[str],
        *,
        niche: str,
    ) -> AsyncIterable[CandidateProfile]:
        raise NotImplementedError

    @abstractmethod
    def profiles_from_hashtag(
        self,
        hashtag: str,
        *,
        niche: str,
        limit: int,
        exclude_handles: set[str] | None = None,
        start_cursor: int = 0,
        on_cursor: Callable[[int], None] | None = None,
        on_known: Callable[[str], None] | None = None,
        on_finished: Callable[[int], None] | None = None,
    ) -> AsyncIterable[CandidateProfile]:
        raise NotImplementedError

    @abstractmethod
    def profiles_from_search(
        self,
        query: str,
        *,
        niche: str,
        limit: int,
        exclude_handles: set[str] | None = None,
        on_known: Callable[[str], None] | None = None,
        on_finished: Callable[[int], None] | None = None,
        on_seed: Callable[[str, str | None], None] | None = None,
    ) -> AsyncIterable[CandidateProfile]:
        raise NotImplementedError

    @abstractmethod
    def profiles_from_following(
        self,
        seed: str,
        *,
        niche: str,
        sec_uid: str | None,
        cursor: int,
        max_pages: int,
        on_progress: Callable[[str | None, int, FollowingState], None],
        exclude_handles: set[str] | None = None,
        on_known: Callable[[str], None] | None = None,
        on_seed: Callable[[str, str | None], None] | None = None,
    ) -> AsyncIterable[CandidateProfile]:
        raise NotImplementedError

    def profiles_from_related(
        self,
        seed: str,
        *,
        niche: str,
        max_videos: int = 3,
        exclude_handles: set[str] | None = None,
        on_seed: Callable[[str, str | None], None] | None = None,
    ) -> AsyncIterable[CandidateProfile]:
        raise NotImplementedError
