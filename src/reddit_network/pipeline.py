"""Orchestrates the full discovery pipeline — shared by CLI and Streamlit."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from reddit_network.aggregator import SubredditStat, aggregate_subreddits
from reddit_network.config import (
    DEFAULT_MIN_RELEVANCE,
    DEFAULT_TOP_N_COMMENTERS,
    parse_post_url,
)
from reddit_network.llm_filter import AnchorContext, FilteredSubreddit, filter_subreddits
from reddit_network.ranker import RankedCommenter, rank_commenters
from reddit_network.reddit_client import (
    PostInfo,
    UserProfile,
    fetch_post,
    fetch_subreddit_top_post,
    fetch_top_comments,
    fetch_user_profile,
    get_reddit_client,
)

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str, float], None]


@dataclass
class DiscoveryResult:
    post: PostInfo
    commenters: list[RankedCommenter]
    raw_subreddits: list[SubredditStat]
    subreddits: list[FilteredSubreddit]
    llm_filtered: bool
    commenters_analyzed: int
    commenters_skipped: int
    warnings: list[str] = field(default_factory=list)


def discover_subreddits(
    post_url: str,
    top_n_commenters: int = DEFAULT_TOP_N_COMMENTERS,
    min_relevance: int = DEFAULT_MIN_RELEVANCE,
    on_progress: ProgressCallback | None = None,
) -> DiscoveryResult:
    """Run the full 5-step discovery pipeline."""

    def progress(msg: str, frac: float) -> None:
        if on_progress:
            on_progress(msg, frac)

    pipeline_start = time.monotonic()

    # --- Step 0: Parse URL ---
    post_id = parse_post_url(post_url)
    logger.info("Parsed post_id=%s from URL: %s", post_id, post_url)
    reddit = get_reddit_client()

    # --- Step 1: Fetch post & comments ---
    progress("Fetching post...", 0.0)
    t0 = time.monotonic()
    post = fetch_post(reddit, post_id)
    logger.info(
        "Fetched post: r/%s — \"%s\" (%d upvotes, %d comments) [%.1fs]",
        post.subreddit, post.title, post.score, post.num_comments,
        time.monotonic() - t0,
    )

    progress("Fetching comments...", 0.10)
    t0 = time.monotonic()
    comments = fetch_top_comments(reddit, post_id)
    logger.info("Fetched %d top-level comments [%.1fs]", len(comments), time.monotonic() - t0)
    if not comments:
        return DiscoveryResult(
            post=post,
            commenters=[],
            raw_subreddits=[],
            subreddits=[],
            llm_filtered=False,
            commenters_analyzed=0,
            commenters_skipped=0,
            warnings=["Post has no comments."],
        )

    # --- Step 2: Fetch user profiles ---
    # Only keep users with actual activity history — users with empty
    # histories contribute nothing to subreddit discovery and waste a
    # top-N slot. We fetch from the full author list until we have
    # enough useful profiles.
    progress("Fetching user profiles...", 0.20)
    # Include the post author at the front — they're often a domain expert
    unique_authors = list(dict.fromkeys(
        ([post.author] if post.author else []) + [c.author for c in comments]
    ))
    logger.info("Fetching profiles for up to %d unique authors (including OP)", len(unique_authors))

    profiles: dict[str, UserProfile] = {}
    skipped = 0
    empty_history = 0
    t0 = time.monotonic()
    # Target: top_n_commenters profiles WITH activity. Fetch until we
    # have enough or run out of authors.
    target = top_n_commenters
    for i, author in enumerate(unique_authors):
        if len(profiles) >= target * 2:
            break  # enough candidates for ranking
        frac = 0.20 + 0.40 * (i / max(len(unique_authors), 1))
        progress(f"Fetching profile {i + 1}: u/{author}", frac)

        profile = fetch_user_profile(reddit, author)
        if profile is None:
            skipped += 1
        elif not profile.activities:
            empty_history += 1
            logger.debug("Skipping u/%s: profile loaded but 0 activities", author)
        else:
            profiles[author] = profile

    logger.info(
        "Profiles fetched: %d with activity, %d empty history, %d inaccessible [%.1fs]",
        len(profiles), empty_history, skipped, time.monotonic() - t0,
    )

    # --- Step 3: Rank commenters ---
    progress("Ranking commenters...", 0.60)
    ranked = rank_commenters(comments, profiles, top_n=top_n_commenters)
    logger.info("Ranked top %d commenters from %d candidates", len(ranked), len(profiles))

    if not ranked:
        return DiscoveryResult(
            post=post,
            commenters=[],
            raw_subreddits=[],
            subreddits=[],
            llm_filtered=False,
            commenters_analyzed=0,
            commenters_skipped=skipped,
            warnings=["Could not access any user profiles."],
        )

    # --- Step 4: Aggregate subreddits ---
    progress("Aggregating subreddit map...", 0.70)
    ranked_profiles = [r.profile for r in ranked]
    # For small samples, requiring 2+ commenters per sub filters out
    # everything. Auto-lower to 1 when we have fewer than 10 commenters.
    min_commenter_count = 1 if len(ranked) < 10 else 2
    raw_subreddits = aggregate_subreddits(
        profiles=ranked_profiles,
        source_subreddit=post.subreddit,
        min_commenter_count=min_commenter_count,
    )
    logger.info("Aggregated %d unique subreddits (after blocklist + dedup)", len(raw_subreddits))

    # --- Step 5: LLM relevance filter ---
    progress("Filtering by relevance (LLM)...", 0.80)
    t0 = time.monotonic()
    filtered, llm_ok = filter_subreddits(
        subreddits=raw_subreddits,
        post_title=post.title,
        source_subreddit=post.subreddit,
        min_relevance=min_relevance,
    )
    logger.info(
        "LLM filter: %d → %d subreddits (ok=%s) [%.1fs]",
        len(raw_subreddits), len(filtered), llm_ok, time.monotonic() - t0,
    )

    warnings: list[str] = []
    if not llm_ok:
        warnings.append("LLM filtering unavailable — showing unfiltered results.")
    if skipped > 0:
        warnings.append(f"Skipped {skipped} users (private/suspended profiles).")

    elapsed = time.monotonic() - pipeline_start
    logger.info("Pipeline complete in %.1fs", elapsed)
    progress("Done!", 1.0)

    return DiscoveryResult(
        post=post,
        commenters=ranked,
        raw_subreddits=raw_subreddits,
        subreddits=filtered,
        llm_filtered=llm_ok,
        commenters_analyzed=len(ranked),
        commenters_skipped=skipped,
        warnings=warnings,
    )


def explore_subreddit(
    subreddit_name: str,
    anchor_title: str,
    anchor_subreddit: str,
    top_n_commenters: int = DEFAULT_TOP_N_COMMENTERS,
    min_relevance: int = 6,
    on_progress: ProgressCallback | None = None,
) -> DiscoveryResult:
    """Explore a discovered subreddit by running the pipeline on its top post.

    This is the "go deeper" action — it finds the top recent post in the
    target subreddit and runs the same discovery pipeline, but anchors the
    LLM relevance filter to the *original* post topic to prevent drift.

    Default min_relevance is 6 (stricter than Layer 1's 5) because each
    hop dilutes relevance — being stricter at Layer 2 trims marginals.
    """

    def progress(msg: str, frac: float) -> None:
        if on_progress:
            on_progress(msg, frac)

    pipeline_start = time.monotonic()
    reddit = get_reddit_client()

    # --- Find the top post in the target subreddit ---
    progress(f"Finding top post in r/{subreddit_name}...", 0.0)
    t0 = time.monotonic()
    top_post = fetch_subreddit_top_post(reddit, subreddit_name)
    if top_post is None:
        raise ValueError(
            f"Could not find a suitable post in r/{subreddit_name}. "
            "The subreddit may be private, empty, or inaccessible."
        )
    logger.info(
        "Found top post in r/%s: \"%s\" (%d upvotes) [%.1fs]",
        subreddit_name, top_post.title, top_post.score, time.monotonic() - t0,
    )

    # --- Run the same pipeline steps on this post ---
    progress("Fetching comments...", 0.10)
    t0 = time.monotonic()
    comments = fetch_top_comments(reddit, top_post.post_id)
    logger.info("Fetched %d top-level comments [%.1fs]", len(comments), time.monotonic() - t0)
    if not comments:
        return DiscoveryResult(
            post=top_post,
            commenters=[],
            raw_subreddits=[],
            subreddits=[],
            llm_filtered=False,
            commenters_analyzed=0,
            commenters_skipped=0,
            warnings=[f"Top post in r/{subreddit_name} has no comments."],
        )

    # Fetch user profiles
    progress("Fetching user profiles...", 0.20)
    unique_authors = list(dict.fromkeys(
        ([top_post.author] if top_post.author else []) + [c.author for c in comments]
    ))

    profiles: dict[str, UserProfile] = {}
    skipped = 0
    empty_history = 0
    t0 = time.monotonic()
    target = top_n_commenters
    for i, author in enumerate(unique_authors):
        if len(profiles) >= target * 2:
            break
        frac = 0.20 + 0.40 * (i / max(len(unique_authors), 1))
        progress(f"Fetching profile {i + 1}: u/{author}", frac)
        profile = fetch_user_profile(reddit, author)
        if profile is None:
            skipped += 1
        elif not profile.activities:
            empty_history += 1
        else:
            profiles[author] = profile

    logger.info(
        "Profiles: %d with activity, %d empty, %d inaccessible [%.1fs]",
        len(profiles), empty_history, skipped, time.monotonic() - t0,
    )

    # Rank commenters
    progress("Ranking commenters...", 0.60)
    ranked = rank_commenters(comments, profiles, top_n=top_n_commenters)

    if not ranked:
        return DiscoveryResult(
            post=top_post,
            commenters=[],
            raw_subreddits=[],
            subreddits=[],
            llm_filtered=False,
            commenters_analyzed=0,
            commenters_skipped=skipped,
            warnings=["Could not access any user profiles."],
        )

    # Aggregate subreddits
    progress("Aggregating subreddit map...", 0.70)
    ranked_profiles = [r.profile for r in ranked]
    min_commenter_count = 1 if len(ranked) < 10 else 2
    raw_subreddits = aggregate_subreddits(
        profiles=ranked_profiles,
        source_subreddit=top_post.subreddit,
        min_commenter_count=min_commenter_count,
        extra_blocklist={anchor_subreddit},  # don't rediscover the original sub
    )

    # LLM filter — anchored to original topic
    progress("Filtering by relevance (anchored to original topic)...", 0.80)
    t0 = time.monotonic()
    anchor = AnchorContext(title=anchor_title, subreddit=anchor_subreddit)
    filtered, llm_ok = filter_subreddits(
        subreddits=raw_subreddits,
        post_title=top_post.title,
        source_subreddit=top_post.subreddit,
        min_relevance=min_relevance,
        anchor=anchor,
    )
    logger.info(
        "LLM filter (anchored): %d → %d subreddits (ok=%s) [%.1fs]",
        len(raw_subreddits), len(filtered), llm_ok, time.monotonic() - t0,
    )

    warnings: list[str] = []
    if not llm_ok:
        warnings.append("LLM filtering unavailable — showing unfiltered results.")
    if skipped > 0:
        warnings.append(f"Skipped {skipped} users (private/suspended profiles).")

    elapsed = time.monotonic() - pipeline_start
    logger.info("Explore pipeline complete in %.1fs", elapsed)
    progress("Done!", 1.0)

    return DiscoveryResult(
        post=top_post,
        commenters=ranked,
        raw_subreddits=raw_subreddits,
        subreddits=filtered,
        llm_filtered=llm_ok,
        commenters_analyzed=len(ranked),
        commenters_skipped=skipped,
        warnings=warnings,
    )
