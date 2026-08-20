"""Replay changelog and persist weekly bw_load_snapshots."""

from __future__ import annotations

import argparse
import logging

from app.bandwidth.config import load_bandwidth_config, reload_bandwidth_config
from app.bandwidth.history import persist_snapshots, week_ending_dates
from app.db import create_all, session_scope

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger("bw_snapshot")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build weekly bandwidth load snapshots")
    parser.add_argument(
        "--weeks",
        type=int,
        default=0,
        help="How many weekly snapshots (default: baseline.weeks + 4 from config)",
    )
    args = parser.parse_args()

    create_all()
    cfg = reload_bandwidth_config()
    weeks = args.weeks or int((cfg.get("baseline") or {}).get("weeks", 8)) + 4
    dates = week_ending_dates(weeks)
    logger.info("Computing snapshots for %s dates: %s .. %s", len(dates), dates[0], dates[-1])

    with session_scope() as session:
        written = persist_snapshots(session, dates, cfg=cfg)
    logger.info("Upserted %s snapshot rows", written)


if __name__ == "__main__":
    main()
