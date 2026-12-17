#!/usr/bin/env python3
"""Standalone Old-Seasons Batch Worker (Animerza):
- Processes ONLY full-season magnet/torrent jobs from `old_queue` (zero Nyaa RSS guesswork)
- Subtitle rule: Mirai human Arabic subtitles ONLY ($0 AI API cost when batch_mirai_only=True)
- Burns with NVENC CQ 18 + High profile, uploads to mirrors, publishes directly to WordPress
"""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict, Optional

import auto_queue


def run_batch_once(
    max_episodes: int = 12,
    self_stop: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Process ONLY old-season batch queue jobs (Mirai-only by default, $0 API)."""
    return auto_queue.run_once(
        max_episodes=max_episodes,
        self_stop=self_stop,
        log_cb=log_cb,
        mode="batch",
    )


def main() -> int:
    return auto_queue.main(default_mode="batch")


if __name__ == "__main__":
    sys.exit(main())
