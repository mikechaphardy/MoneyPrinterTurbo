"""
Scheduled entry point: generate the day's video and cross-post it.

Credentials are read from config.toml or, for unattended schedulers, from
``MPT_*`` environment variables. Topics come from a version-controlled topics
file and rotate by run date, so nothing has to be persisted between runs.

Examples:
  Publish today's topic:
    uv run python daily_video.py

  Show the command for a given day without generating anything:
    uv run python daily_video.py --date 2026-01-15 --dry-run

  Generate a one-off subject without publishing:
    uv run python daily_video.py --subject "Topic of the day" --no-publish

Exit status: 0 on success, 1 when generation or publishing failed, 2 on invalid
input or an incomplete configuration.
"""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime
from typing import Sequence

from loguru import logger


def _iso_date(value: str) -> date:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"date must use the YYYY-MM-DD format, got {value!r}"
        ) from exc


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"value must be >= 0, got {parsed}")
    return parsed


def _positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"value must be > 0, got {value!r}")
    return parsed


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    from app.services import daily_routine

    parser = argparse.ArgumentParser(
        description=(
            "Generate and cross-post one video, selecting the topic by run date."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--topics-file",
        default=daily_routine.DEFAULT_TOPICS_FILE,
        help=f"topics file to read (default: {daily_routine.DEFAULT_TOPICS_FILE})",
    )
    parser.add_argument(
        "--date",
        dest="run_date",
        type=_iso_date,
        default=None,
        help="run date used for topic rotation, as YYYY-MM-DD (default: today)",
    )

    selection_group = parser.add_mutually_exclusive_group()
    selection_group.add_argument(
        "--subject",
        default=None,
        help="one-off subject that bypasses the rotation, using [defaults] options",
    )
    selection_group.add_argument(
        "--topic-index",
        type=_non_negative_int,
        default=None,
        help="0-based topic index that bypasses date-based rotation",
    )

    parser.add_argument(
        "--publish",
        default=True,
        action=argparse.BooleanOptionalAction,
        help="cross-post the generated video; --no-publish generates only",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the resolved topic and cli.py arguments without running",
    )
    parser.add_argument(
        "--cross-post-timeout",
        type=_positive_float,
        default=daily_routine.DEFAULT_CROSS_POST_TIMEOUT_SECONDS,
        help="seconds to wait for the cross-post to finish",
    )
    parser.add_argument(
        "--summary-file",
        default=None,
        help="also write the JSON run summary to this path",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    # Overrides must be applied before app.services.task and
    # app.services.upload_post are imported, because both read config at import
    # time. daily_routine imports them lazily for that reason.
    from app.services import daily_routine

    args = parse_args(argv)

    try:
        daily_routine.apply_env_overrides()
        summary = daily_routine.run_daily_video(
            topics_file=args.topics_file,
            run_date=args.run_date,
            subject=args.subject,
            topic_index=args.topic_index,
            publish=args.publish,
            dry_run=args.dry_run,
            cross_post_timeout=args.cross_post_timeout,
        )
    except daily_routine.DailyRoutineError as exc:
        logger.error(f"daily routine configuration error: {exc}")
        return 2
    except Exception as exc:
        logger.exception(f"daily routine failed with an unexpected error: {exc}")
        return 1

    serialized_summary = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.summary_file:
        try:
            with open(args.summary_file, "w", encoding="utf-8") as summary_file:
                summary_file.write(f"{serialized_summary}\n")
        except OSError as exc:
            # The run itself already happened; a failed report must not hide it.
            logger.error(f"failed to write the run summary: {exc}")

    print(serialized_summary)
    if not summary.get("ok"):
        logger.error(f"daily routine did not succeed: {summary.get('error')}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
