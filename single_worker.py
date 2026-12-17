#!/usr/bin/env python3
"""Standalone Single-Episode Ongoing Worker (Animerza):
- Monitors Nyaa RSS (`watchlist`) with strict season matching & No-RAW enforcement
- Subtitle chain: Mirai human subs -> Embedded English sub -> DeepSeek API only (deepseek-chat)
- Burns with NVENC CQ 18 + High profile, uploads to configured mirrors, publishes to WordPress
"""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict, Optional

import auto_queue


def run_single_once(
    max_episodes: int = 12,
    self_stop: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Process ONLY ongoing single episodes (seasonal Nyaa RSS + Mirai->AI)."""
    return auto_queue.run_once(
        max_episodes=max_episodes,
        self_stop=self_stop,
        log_cb=log_cb,
        mode="single",
    )


def main() -> int:
    return auto_queue.main(default_mode="single")


if __name__ == "__main__":
    sys.exit(main())
