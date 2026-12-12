"""PRAW wrapper — fetch posts, comments, and user histories with error isolation."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

import praw
import prawcore

from reddit_network.config import (
    DEFAULT_COMMENT_FETCH_LIMIT,
    DEFAULT_USER_HISTORY_LIMIT,
    REDDIT_CLIENT_ID,
    REDDIT_CLIENT_SECRET,
    REDDIT_USER_AGENT,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class PostInfo:
    post_id: str
    title: str
    subreddit: str
    score: int
    num_comments: int
    url: str
    author: str | None = None


@dataclass
class SubredditInfo:
    name: str
    subscribers: int
    public_description: str
    over_18: bool


@dataclass
class CommentInfo:
    author: str
    body: str
    score: int
    created_utc: float


@dataclass
class UserActivity:
    """A single post or comment by a user."""

    subreddit: str
    score: int
    kind: str  # "comment" or "submission"


@dataclass
class UserProfile:
    username: str
    comment_karma: int
    created_utc: float
    activities: list[UserActivity] = field(default_factory=list)

    @property
    def account_age_days(self) -> float:
        now = datetime.now(timezone.utc).timestamp()
        return (now - self.created_utc) / 86400


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


def get_reddit_client() -> praw.Reddit:
    """Create a read-only Reddit client. Only needs client_id + client_secret."""
    return praw.Reddit(
        client_id=REDDIT_CLIENT_ID,
        client_secret=REDDIT_CLIENT_SECRET,
        user_agent=REDDIT_USER_AGENT,
    )


def fetch_subreddit_top_post(
    reddit: praw.Reddit,
    subreddit_name: str,
    time_filter: str = "week",
) -> PostInfo | None:
    """Fetch the top post from a subreddit (by score in the given time window).

    Returns None if the subreddit is inaccessible or has no posts.
    """
    try:
        subreddit = reddit.subreddit(subreddit_name)
        for submission in subreddit.top(time_filter=time_filter, limit=5):
            # Pick the first post with a reasonable number of comments
            if submission.num_comments >= 5:
                author = submission.author.name if submission.author else None
                return PostInfo(
                    post_id=submission.id,
                    title=submission.title,
                    subreddit=submission.subreddit.display_name,
                    score=submission.score,
                    num_comments=submission.num_comments,
                    url=submission.url,
                    author=author,
                )
        # Fallback: take the very first top post even if few comments
        for submission in subreddit.top(time_filter=time_filter, limit=1):
            author = submission.author.name if submission.author else None
            return PostInfo(
                post_id=submission.id,
                title=submission.title,
                subreddit=submission.subreddit.display_name,
                score=submission.score,
                num_comments=submission.num_comments,
                url=submission.url,
                author=author,
            )
    except (
        prawcore.exceptions.NotFound,
        prawcore.exceptions.Forbidden,
        prawcore.exceptions.Redirect,
        prawcore.exceptions.BadRequest,
    ) as exc:
        logger.warning("Could not fetch top post from r/%s: %s", subreddit_name, exc)
    return None


def search_posts(
    reddit: praw.Reddit,
    query: str,
    subreddit: str | None = None,
    sort: str = "relevance",
    time_filter: str = "all",
    limit: int = 10,
) -> list[PostInfo]:
    """Search Reddit posts by keyword.

    Searches within `subreddit` if given, otherwise across all of Reddit
    (r/all). `sort` is one of "relevance", "hot", "top", "new", "comments".
    `time_filter` (only meaningful for sort="top") is one of "all", "year",
    "month", "week", "day", "hour".
    """
    target = reddit.subreddit(subreddit) if subreddit else reddit.subreddit("all")
    results: list[PostInfo] = []
    try:
        for submission in target.search(
            query, sort=sort, time_filter=time_filter, limit=limit
        ):
            author = submission.author.name if submission.author else None
            results.append(
                PostInfo(
                    post_id=submission.id,
                    title=submission.title,
                    subreddit=submission.subreddit.display_name,
                    score=submission.score,
                    num_comments=submission.num_comments,
                    url=submission.url,
                    author=author,
                )
            )
    except (
        prawcore.exceptions.NotFound,
        prawcore.exceptions.Forbidden,
        prawcore.exceptions.Redirect,
        prawcore.exceptions.BadRequest,
    ) as exc:
        logger.warning("Search failed for query=%r subreddit=%r: %s", query, subreddit, exc)
    return results


def search_subreddits(
    reddit: praw.Reddit,
    query: str,
    limit: int = 10,
) -> list[SubredditInfo]:
    """Find subreddits whose name/description match `query`."""
    results: list[SubredditInfo] = []
    for sub in reddit.subreddits.search(query, limit=limit):
        results.append(
            SubredditInfo(
                name=sub.display_name,
                subscribers=sub.subscribers or 0,
                public_description=(sub.public_description or "").strip(),
                over_18=bool(sub.over18),
            )
        )
    return results


def fetch_post(reddit: praw.Reddit, post_id: str) -> PostInfo:
    """Fetch metadata for a single post."""
    submission = reddit.submission(id=post_id)
    # Force fetch by accessing an attribute
    _ = submission.title
    author = submission.author.name if submission.author else None
    return PostInfo(
        post_id=submission.id,
        title=submission.title,
        subreddit=submission.subreddit.display_name,
        score=submission.score,
        num_comments=submission.num_comments,
        url=submission.url,
        author=author,
    )


def fetch_top_comments(
    reddit: praw.Reddit,
    post_id: str,
    limit: int = DEFAULT_COMMENT_FETCH_LIMIT,
) -> list[CommentInfo]:
    """Fetch top-level comments sorted by score (top)."""
    submission = reddit.submission(id=post_id)
    submission.comment_sort = "top"
    submission.comments.replace_more(limit=0)  # skip "load more" links

    comments: list[CommentInfo] = []
    for comment in submission.comments[:limit]:
        if isinstance(comment, praw.models.MoreComments):
            continue
        if comment.author is None:
            continue  # deleted
        comments.append(
            CommentInfo(
                author=comment.author.name,
                body=comment.body,
                score=comment.score,
                created_utc=comment.created_utc,
            )
        )
    return comments


def fetch_user_profile(
    reddit: praw.Reddit,
    username: str,
    history_limit: int = DEFAULT_USER_HISTORY_LIMIT,
) -> UserProfile | None:
    """Fetch a user's profile and recent activity.

    Returns None if the user is private, suspended, or otherwise inaccessible.
    Error isolation: one bad user never crashes the pipeline.
    """
    try:
        redditor = reddit.redditor(username)
        # Force-fetch profile data
        comment_karma = redditor.comment_karma
        created_utc = redditor.created_utc
    except (
        prawcore.exceptions.NotFound,
        prawcore.exceptions.Forbidden,
        prawcore.exceptions.BadRequest,
        AttributeError,
    ) as exc:
        logger.warning("Skipping user %s: %s", username, exc)
        return None

    activities: list[UserActivity] = []
    try:
        for item in redditor.new(limit=history_limit):
            kind = (
                "comment"
                if isinstance(item, praw.models.Comment)
                else "submission"
            )
            activities.append(
                UserActivity(
                    subreddit=item.subreddit.display_name,
                    score=item.score,
                    kind=kind,
                )
            )
    except (
        prawcore.exceptions.NotFound,
        prawcore.exceptions.Forbidden,
        prawcore.exceptions.BadRequest,
    ) as exc:
        logger.warning("Could not fetch history for %s: %s", username, exc)
        # Return profile with whatever activities we got so far

    return UserProfile(
        username=username,
        comment_karma=comment_karma,
        created_utc=created_utc,
        activities=activities,
    )
