"""MCP server exposing Reddit Network Discovery as tools for Claude Code / Claude Desktop.

Design follows Anthropic's "Writing effective tools for AI agents" guidance:
- Tools are namespaced under a `reddit_` prefix so an agent juggling multiple
  MCP servers can tell at a glance which service a tool belongs to.
- Related low-level operations (fetch post + fetch comments, find candidates +
  rank + aggregate + LLM-filter) are consolidated into single tool calls
  rather than exposed as granular steps the agent must chain itself.
- Every tool takes a `response_format` of "concise" or "detailed" so the
  agent can ask for a compact summary by default and only pay the context
  cost of full detail when it actually needs it.
- List-returning tools take a `limit` with a sensible default and a hard cap,
  so a single call can't blow the agent's context window.
- Errors are raised as plain, actionable messages (not stack traces or raw
  API error codes) so the agent can correct its own input.
"""

from __future__ import annotations

import logging
from typing import Literal

import prawcore
from mcp.server.fastmcp import FastMCP

from reddit_network.config import parse_post_url
from reddit_network.pipeline import discover_subreddits, explore_subreddit
from reddit_network.reddit_client import (
    fetch_post,
    fetch_top_comments,
    fetch_user_profile,
    get_reddit_client,
    search_posts,
    search_subreddits,
)

logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger(__name__)

mcp = FastMCP("reddit-network")

ResponseFormat = Literal["concise", "detailed"]

MAX_COMMENT_LIMIT = 50
MAX_HISTORY_LIMIT = 100
MAX_TOP_N_COMMENTERS = 50
MAX_SEARCH_LIMIT = 25
VALID_SEARCH_SORTS = {"relevance", "hot", "top", "new", "comments"}
VALID_TIME_FILTERS = {"all", "year", "month", "week", "day", "hour"}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _resolve_post_id(post_url_or_id: str) -> str:
    """Accept either a full Reddit URL/short-link or a bare post ID."""
    value = post_url_or_id.strip()
    try:
        return parse_post_url(value)
    except ValueError:
        pass
    # Reddit post IDs are short base36 strings (typically 6-8 chars).
    if 4 <= len(value) <= 10 and value.isalnum():
        return value
    raise ValueError(
        f"Could not interpret {post_url_or_id!r} as a Reddit post URL or post ID. "
        "Pass either a full URL like https://reddit.com/r/SUB/comments/POST_ID/... "
        "or a bare post ID like '1abcde'."
    )


def _discovery_result_to_dict(result, response_format: ResponseFormat) -> dict:
    subreddits = [
        {
            "name": s.name,
            "relevance_score": s.relevance_score,
            "reason": s.reason,
            "commenter_count": s.commenter_count,
        }
        for s in result.subreddits
    ]
    out: dict = {
        "post": {
            "title": result.post.title,
            "subreddit": result.post.subreddit,
            "url": result.post.url,
            "post_id": result.post.post_id,
        },
        "discovered_subreddits": subreddits,
        "commenters_analyzed": result.commenters_analyzed,
        "llm_filtered": result.llm_filtered,
        "warnings": result.warnings,
    }
    if response_format == "detailed":
        out["post"]["score"] = result.post.score
        out["post"]["num_comments"] = result.post.num_comments
        out["post"]["author"] = result.post.author
        out["raw_subreddits_before_relevance_filter"] = [
            {
                "name": s.name,
                "commenter_count": s.commenter_count,
                "total_activity": s.total_activity,
                "avg_score": round(s.avg_score, 2),
            }
            for s in result.raw_subreddits
        ]
        out["top_commenters"] = [
            {
                "username": r.username,
                "comment_score": r.comment.score,
                "comment_karma": r.profile.comment_karma,
                "account_age_days": round(r.profile.account_age_days),
                "active_subreddits": sorted({a.subreddit for a in r.profile.activities}),
            }
            for r in result.commenters
        ]
        out["commenters_skipped"] = result.commenters_skipped
    return out


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def reddit_discover_subreddits(
    post_url: str,
    response_format: ResponseFormat = "concise",
    top_n_commenters: int = 15,
    min_relevance: int = 5,
) -> dict:
    """Discover subreddits related to a Reddit post by analyzing where its top commenters are otherwise active.

    This is the core discovery pipeline: it fetches the post and its top-level
    comments, pulls the posting/activity history of the most engaged
    commenters, aggregates which other subreddits they frequent, and uses an
    LLM to filter that list down to communities that are actually topically
    relevant to the source post (not just generic mega-subreddits everyone
    is in).

    Use this when the user gives you a Reddit post link (or ID) and wants to
    find related/adjacent communities, or wants to understand what other
    interests that post's audience shares.

    Args:
        post_url: Full Reddit URL (e.g. "https://reddit.com/r/MachineLearning/comments/1abcde/...")
            or short link (e.g. "https://redd.it/1abcde"), or a bare post ID.
        response_format: "concise" (default) returns just the discovered
            subreddits with relevance scores/reasons — use this unless you
            need to inspect the underlying commenter data. "detailed" also
            includes the raw (pre-LLM-filter) subreddit counts and the
            ranked commenter profiles used to derive them.
        top_n_commenters: How many top commenters to analyze (1-50, default 15).
            Higher values give a broader signal but take longer and cost more
            Reddit API calls.
        min_relevance: Minimum LLM relevance score (0-10, default 5) a
            candidate subreddit must clear to be included in the results.
            Raise this (e.g. 7) for stricter, more on-topic results.
    """
    top_n_commenters = max(1, min(top_n_commenters, MAX_TOP_N_COMMENTERS))
    min_relevance = max(0, min(min_relevance, 10))
    try:
        result = discover_subreddits(
            post_url=post_url,
            top_n_commenters=top_n_commenters,
            min_relevance=min_relevance,
        )
    except ValueError as exc:
        raise ValueError(str(exc)) from None
    except prawcore.exceptions.PrawcoreException as exc:
        raise ValueError(
            f"Reddit API error while fetching {post_url!r}: {exc}. "
            "The post may be deleted, private, or the URL may be malformed."
        ) from None
    return _discovery_result_to_dict(result, response_format)


@mcp.tool()
def reddit_explore_subreddit(
    subreddit: str,
    anchor_title: str,
    anchor_subreddit: str,
    response_format: ResponseFormat = "concise",
    top_n_commenters: int = 15,
    min_relevance: int = 6,
) -> dict:
    """Go one hop deeper: run subreddit discovery starting from a subreddit's current top post.

    Call this after `reddit_discover_subreddits` on a subreddit it surfaced,
    to explore what THAT community is adjacent to. It finds the top recent
    post in `subreddit`, then runs the same commenter-analysis pipeline as
    `reddit_discover_subreddits`, but anchors the LLM relevance filter to the
    ORIGINAL post's topic (via `anchor_title`/`anchor_subreddit`) so results
    stay tied to what the user actually cares about instead of drifting to
    whatever the new subreddit's top post happens to be about.

    Args:
        subreddit: Name of the subreddit to explore (without "r/" prefix), e.g. "MachineLearning".
        anchor_title: Title of the ORIGINAL post that started the discovery chain.
        anchor_subreddit: Subreddit of the ORIGINAL post that started the discovery chain.
        response_format: "concise" (default) or "detailed" — see `reddit_discover_subreddits`.
        top_n_commenters: How many top commenters to analyze (1-50, default 15).
        min_relevance: Minimum LLM relevance score (0-10, default 6 — stricter
            than the first hop, since each hop dilutes topical relevance).
    """
    top_n_commenters = max(1, min(top_n_commenters, MAX_TOP_N_COMMENTERS))
    min_relevance = max(0, min(min_relevance, 10))
    try:
        result = explore_subreddit(
            subreddit_name=subreddit,
            anchor_title=anchor_title,
            anchor_subreddit=anchor_subreddit,
            top_n_commenters=top_n_commenters,
            min_relevance=min_relevance,
        )
    except ValueError as exc:
        raise ValueError(str(exc)) from None
    except prawcore.exceptions.PrawcoreException as exc:
        raise ValueError(
            f"Reddit API error while exploring r/{subreddit}: {exc}. "
            "The subreddit may be private, quarantined, banned, or misspelled."
        ) from None
    return _discovery_result_to_dict(result, response_format)


@mcp.tool()
def reddit_get_post(
    post_url: str,
    response_format: ResponseFormat = "concise",
    comment_limit: int = 10,
) -> dict:
    """Fetch a Reddit post's metadata together with its top-scoring comments in one call.

    Use this for direct lookups when the user shares a Reddit link and wants
    to know what it says, rather than running full subreddit discovery.

    Args:
        post_url: Full Reddit URL, short link (redd.it/...), or a bare post ID.
        response_format: "concise" (default) truncates each comment body to
            ~300 characters — enough to judge relevance/tone without spending
            a lot of context. "detailed" returns full, untruncated comment text.
        comment_limit: Max top-level comments to return, sorted by score
            (1-50, default 10).
    """
    comment_limit = max(1, min(comment_limit, MAX_COMMENT_LIMIT))
    post_id = _resolve_post_id(post_url)
    reddit = get_reddit_client()
    try:
        post = fetch_post(reddit, post_id)
        comments = fetch_top_comments(reddit, post_id, limit=comment_limit)
    except prawcore.exceptions.NotFound:
        raise ValueError(
            f"No Reddit post found for ID {post_id!r}. It may have been deleted "
            "or the URL/ID is incorrect."
        ) from None
    except prawcore.exceptions.PrawcoreException as exc:
        raise ValueError(f"Reddit API error fetching post {post_id!r}: {exc}") from None

    def _body(text: str) -> str:
        if response_format == "detailed" or len(text) <= 300:
            return text
        return text[:300].rstrip() + "…"

    return {
        "title": post.title,
        "subreddit": post.subreddit,
        "score": post.score,
        "num_comments": post.num_comments,
        "url": post.url,
        "author": post.author,
        "top_comments": [
            {"author": c.author, "score": c.score, "body": _body(c.body)}
            for c in comments
        ],
    }


@mcp.tool()
def reddit_get_user_profile(
    username: str,
    response_format: ResponseFormat = "concise",
    history_limit: int = 25,
) -> dict:
    """Fetch a Reddit user's public profile stats and recent post/comment activity.

    Use this to look up who a Redditor is — how established their account is,
    and what subreddits they're active in — e.g. to vet a commenter or
    understand a user's interests.

    Args:
        username: Reddit username, without the "u/" prefix.
        response_format: "concise" (default) returns karma/account-age plus
            just the list of unique subreddits the user is active in.
            "detailed" also includes the raw per-item activity log (subreddit,
            score, post-or-comment) up to `history_limit`.
        history_limit: Max recent activity items to fetch from Reddit and
            (in "detailed" mode) return (1-100, default 25).
    """
    history_limit = max(1, min(history_limit, MAX_HISTORY_LIMIT))
    reddit = get_reddit_client()
    profile = fetch_user_profile(reddit, username, history_limit=history_limit)
    if profile is None:
        raise ValueError(
            f"Could not fetch profile for u/{username}. The account may be "
            "suspended, shadowbanned, deleted, or the username may be misspelled."
        )

    active_subreddits = sorted({a.subreddit for a in profile.activities})
    out: dict = {
        "username": profile.username,
        "comment_karma": profile.comment_karma,
        "account_age_days": round(profile.account_age_days),
        "active_subreddits": active_subreddits,
    }
    if response_format == "detailed":
        out["recent_activity"] = [
            {"subreddit": a.subreddit, "score": a.score, "type": a.kind}
            for a in profile.activities
        ]
    return out


@mcp.tool()
def reddit_search_posts(
    query: str,
    subreddit: str | None = None,
    sort: str = "relevance",
    time_filter: str = "all",
    limit: int = 10,
) -> dict:
    """Search Reddit for posts matching a keyword query.

    Use this to research a topic across Reddit: find what's been discussed,
    gauge sentiment, or locate specific posts to feed into
    `reddit_discover_subreddits`/`reddit_get_post`. Each result includes the
    post's URL and ID, ready to pass to those other tools.

    Args:
        query: Search keywords, e.g. "local LLM inference speed".
        subreddit: Restrict the search to this subreddit (without "r/"
            prefix), e.g. "MachineLearning". Omit to search all of Reddit.
        sort: One of "relevance" (default), "hot", "top", "new", "comments".
        time_filter: One of "all" (default), "year", "month", "week", "day",
            "hour". Only affects results when sort="top".
        limit: Max results to return (1-25, default 10).
    """
    limit = max(1, min(limit, MAX_SEARCH_LIMIT))
    if sort not in VALID_SEARCH_SORTS:
        raise ValueError(f"Invalid sort {sort!r}. Must be one of {sorted(VALID_SEARCH_SORTS)}.")
    if time_filter not in VALID_TIME_FILTERS:
        raise ValueError(
            f"Invalid time_filter {time_filter!r}. Must be one of {sorted(VALID_TIME_FILTERS)}."
        )
    reddit = get_reddit_client()
    try:
        results = search_posts(
            reddit, query, subreddit=subreddit, sort=sort, time_filter=time_filter, limit=limit
        )
    except prawcore.exceptions.PrawcoreException as exc:
        scope = f"r/{subreddit}" if subreddit else "all of Reddit"
        raise ValueError(f"Reddit search failed for {scope}: {exc}") from None

    if not results and subreddit:
        raise ValueError(
            f"No results for {query!r} in r/{subreddit} (or the subreddit doesn't exist/is private). "
            "Try omitting `subreddit` to search all of Reddit, or check the spelling."
        )

    return {
        "query": query,
        "scope": f"r/{subreddit}" if subreddit else "all",
        "results": [
            {
                "title": p.title,
                "subreddit": p.subreddit,
                "score": p.score,
                "num_comments": p.num_comments,
                "url": p.url,
                "post_id": p.post_id,
                "author": p.author,
            }
            for p in results
        ],
    }


@mcp.tool()
def reddit_search_subreddits(query: str, limit: int = 10) -> dict:
    """Find subreddits by topic or name — Reddit's own subreddit search.

    Use this at the start of research on a new topic to find which
    communities exist for it, before drilling into any one of them with
    `reddit_search_posts` or `reddit_discover_subreddits`.

    Args:
        query: Topic or partial subreddit name, e.g. "homelab" or "urban planning".
        limit: Max subreddits to return (1-25, default 10).
    """
    limit = max(1, min(limit, MAX_SEARCH_LIMIT))
    reddit = get_reddit_client()
    try:
        results = search_subreddits(reddit, query, limit=limit)
    except prawcore.exceptions.PrawcoreException as exc:
        raise ValueError(f"Subreddit search failed for {query!r}: {exc}") from None

    if not results:
        raise ValueError(f"No subreddits found matching {query!r}. Try broader or different keywords.")

    return {
        "query": query,
        "results": [
            {
                "name": s.name,
                "subscribers": s.subscribers,
                "description": s.public_description,
                "over_18": s.over_18,
            }
            for s in results
        ],
    }


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
