"""
Daily video routine: pick the day's topic, generate the video, and confirm the
cross-post result.

The routine is a thin, deterministic layer on top of the existing entry points:
topic selection and credential wiring live here, while video generation is
delegated to ``cli.run_cli`` and publishing to ``app.services.upload_post``.

Two properties matter for an unattended scheduler:

* Topic rotation is derived from the run date instead of a state file, so the
  routine behaves identically on ephemeral runners that keep nothing between
  runs.
* Publishing is verified after generation. ``cli.run_cli`` reports only whether
  the video was produced; the upload runs in a background thread pool, so a
  silent scheduler could otherwise report success without publishing anything.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Mapping, MutableMapping, Sequence
from uuid import UUID

import toml
from loguru import logger

from app.config import config
from app.models import const

DEFAULT_TOPICS_FILE = "daily_topics.toml"

# Environment overrides let a scheduler inject credentials without writing them
# to config.toml. ``MPT_<SECTION>_<KEY>`` targets one config section entry;
# ``MPT_LLM_API_KEY`` is an alias that follows whichever llm_provider is active,
# so a workflow does not have to know the provider-specific key name.
ENV_PREFIX = "MPT_"
LLM_API_KEY_ENV = "MPT_LLM_API_KEY"

DEFAULT_CROSS_POST_TIMEOUT_SECONDS = 1800.0
DEFAULT_CROSS_POST_POLL_SECONDS = 5.0

# Options a topic (or the [defaults] table) may set. This is deliberately an
# allowlist rather than the full CLI surface: --task-id and --stop-at are owned
# by the routine, and overriding them from the topics file would break both
# publishing and the result summary.
TOPIC_OPTION_KEYS = frozenset(
    {
        "bgm_file",
        "bgm_type",
        "bgm_volume",
        "custom_audio_file",
        "custom_position",
        "custom_system_prompt",
        "font_name",
        "font_size",
        "match_materials_to_script",
        "n_threads",
        "paragraph_number",
        "rounded_subtitle_background",
        "sonilo_bgm_prompt",
        "stroke_color",
        "stroke_width",
        "subtitle_background_color",
        "subtitle_background_enabled",
        "subtitle_enabled",
        "subtitle_position",
        "text_fore_color",
        "video_aspect",
        "video_clip_duration",
        "video_concat_mode",
        "video_count",
        "video_language",
        "video_materials",
        "video_script",
        "video_script_prompt",
        "video_source",
        "video_terms",
        "video_transition_mode",
        "voice_name",
        "voice_rate",
        "voice_volume",
    }
)

_TERMINAL_CROSS_POST_STATES = frozenset(
    {const.CROSS_POST_STATE_COMPLETE, const.CROSS_POST_STATE_FAILED}
)
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


class DailyRoutineError(Exception):
    """Raised for routine configuration problems that must stop the run."""


@dataclass(frozen=True)
class DailyTopic:
    """One rotation entry: the publish title plus its CLI option overrides."""

    subject: str
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DailyPlan:
    """Parsed topics file: shared defaults and the rotation list."""

    defaults: Mapping[str, Any]
    topics: Sequence[DailyTopic]


def _config_sections() -> dict[str, MutableMapping[str, Any]]:
    """Config sections an environment override may target."""
    return {
        "app": config.app,
        "azure": config.azure,
        "chatterbox": config.chatterbox,
        "elevenlabs": config.elevenlabs,
        "minimax_tts": config.minimax_tts,
        "proxy": config.proxy,
        "siliconflow": config.siliconflow,
        "ui": config.ui,
        "whisper": config.whisper,
    }


def _coerce_env_value(current: Any, raw: str, env_name: str) -> Any:
    """
    Convert an environment string using the type already stored in config.

    Environment variables are always strings, while config holds booleans,
    lists, and numbers. Using the existing value as the reference keeps
    ``upload_post_enabled`` a boolean and ``pexels_api_keys`` a list without a
    per-key conversion table.
    """
    # bool is checked before int because bool is an int subclass.
    if isinstance(current, bool):
        normalized = raw.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
        raise DailyRoutineError(
            f"{env_name} must be a boolean value, got {raw!r}"
        )
    if isinstance(current, list):
        return [item.strip() for item in raw.split(",") if item.strip()]
    if isinstance(current, int):
        try:
            return int(raw.strip())
        except ValueError as exc:
            raise DailyRoutineError(
                f"{env_name} must be an integer, got {raw!r}"
            ) from exc
    if isinstance(current, float):
        try:
            return float(raw.strip())
        except ValueError as exc:
            raise DailyRoutineError(
                f"{env_name} must be a number, got {raw!r}"
            ) from exc
    return raw


def apply_env_overrides(environ: Mapping[str, str] | None = None) -> list[str]:
    """
    Apply ``MPT_*`` environment overrides to the in-memory config.

    Values are never written back to config.toml, so credentials passed by a
    scheduler stay out of the working tree. Only the names of the applied
    entries are returned and logged; values are treated as secrets.

    Must run before ``app.services.task`` or ``app.services.upload_post`` are
    imported: those modules read their configuration at import time.
    """
    if environ is None:
        environ = os.environ

    sections = _config_sections()
    # Longest section name first so ``minimax_tts`` wins over a shorter prefix.
    section_names = sorted(sections, key=len, reverse=True)

    applied: list[str] = []
    for env_name in sorted(environ):
        if not env_name.startswith(ENV_PREFIX) or env_name == LLM_API_KEY_ENV:
            continue
        raw_value = environ[env_name]
        if not raw_value:
            # An unset GitHub secret or variable expands to an empty string.
            # Overwriting config with it would silently disable a provider.
            continue

        remainder = env_name[len(ENV_PREFIX) :].lower()
        for section_name in section_names:
            if remainder.startswith(f"{section_name}_"):
                key = remainder[len(section_name) + 1 :]
                break
        else:
            logger.warning(f"ignore unrecognized environment override: {env_name}")
            continue

        if not key:
            logger.warning(f"ignore environment override without a key: {env_name}")
            continue

        section = sections[section_name]
        section[key] = _coerce_env_value(section.get(key), raw_value, env_name)
        applied.append(f"{section_name}.{key}")

    llm_api_key = (environ.get(LLM_API_KEY_ENV) or "").strip()
    if llm_api_key:
        provider = str(config.app.get("llm_provider", "")).strip().lower()
        if not provider:
            raise DailyRoutineError(
                f"{LLM_API_KEY_ENV} is set but llm_provider is empty; set "
                "MPT_APP_LLM_PROVIDER or configure llm_provider in config.toml"
            )
        config.app[f"{provider}_api_key"] = llm_api_key
        applied.append(f"app.{provider}_api_key")

    if applied:
        logger.info(f"applied environment config overrides: {', '.join(applied)}")
    return applied


def _validate_option_keys(options: Mapping[str, Any], location: str) -> None:
    unknown = sorted(set(options) - TOPIC_OPTION_KEYS)
    if unknown:
        raise DailyRoutineError(
            f"{location} contains unsupported option(s): {', '.join(unknown)}; "
            f"supported options: {', '.join(sorted(TOPIC_OPTION_KEYS))}"
        )


def load_plan(topics_file: str = DEFAULT_TOPICS_FILE) -> DailyPlan:
    """Read and validate the topics file used for the daily rotation."""
    if not os.path.isfile(topics_file):
        raise DailyRoutineError(
            f"topics file not found: {topics_file}; copy the version-controlled "
            f"{DEFAULT_TOPICS_FILE} or pass --topics-file"
        )

    try:
        with open(topics_file, "r", encoding="utf-8-sig") as file:
            document = toml.load(file)
    except (toml.TomlDecodeError, OSError) as exc:
        raise DailyRoutineError(f"failed to read {topics_file}: {exc}") from exc

    defaults = document.get("defaults", {})
    if not isinstance(defaults, dict):
        raise DailyRoutineError(f"[defaults] in {topics_file} must be a table")
    _validate_option_keys(defaults, f"[defaults] in {topics_file}")

    raw_topics = document.get("topics", [])
    if not isinstance(raw_topics, list) or not raw_topics:
        raise DailyRoutineError(
            f"{topics_file} must define at least one [[topics]] entry"
        )

    topics: list[DailyTopic] = []
    for position, raw_topic in enumerate(raw_topics):
        location = f"[[topics]] #{position + 1} in {topics_file}"
        if not isinstance(raw_topic, dict):
            raise DailyRoutineError(f"{location} must be a table")

        options = dict(raw_topic)
        subject = str(options.pop("subject", "") or "").strip()
        if not subject:
            # The subject is also the publish title, so an empty one would post
            # a video under the generic Upload-Post fallback caption.
            raise DailyRoutineError(f"{location} must define a non-empty subject")
        _validate_option_keys(options, location)
        topics.append(DailyTopic(subject=subject, options=options))

    return DailyPlan(defaults=defaults, topics=tuple(topics))


def select_topic(plan: DailyPlan, run_date: date) -> tuple[int, DailyTopic]:
    """
    Pick the topic for ``run_date``.

    The index is derived from the date rather than persisted, so re-running a
    day reproduces the same topic and an ephemeral runner needs no state. Note
    that inserting or removing topics shifts the mapping for future days.
    """
    if not plan.topics:
        raise DailyRoutineError("the daily plan contains no topics")
    index = run_date.toordinal() % len(plan.topics)
    return index, plan.topics[index]


def _option_to_argv(key: str, value: Any) -> list[str]:
    flag = f"--{key.replace('_', '-')}"
    if isinstance(value, bool):
        # cli.py exposes these as argparse.BooleanOptionalAction pairs.
        return [flag] if value else [f"--no-{key.replace('_', '-')}"]
    if isinstance(value, (list, tuple)):
        items = [str(item).strip() for item in value if str(item).strip()]
        if not items:
            raise DailyRoutineError(f"option {key} must not be an empty list")
        return [flag, ",".join(items)]

    text = str(value).strip()
    if not text:
        raise DailyRoutineError(f"option {key} must not be empty")
    return [flag, text]


def build_cli_argv(plan: DailyPlan, topic: DailyTopic, task_id: str) -> list[str]:
    """Build the ``cli.py`` argument list for one topic."""
    options: dict[str, Any] = {**plan.defaults, **topic.options}

    argv = ["--video-subject", topic.subject, "--task-id", task_id]
    for key in sorted(options):
        value = options[key]
        if value is None:
            continue
        argv.extend(_option_to_argv(key, value))
    return argv


def wait_for_cross_post(
    task_id: str,
    *,
    timeout: float = DEFAULT_CROSS_POST_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_CROSS_POST_POLL_SECONDS,
    sleep=time.sleep,
    monotonic=time.monotonic,
) -> dict:
    """
    Wait until cross-posting reaches a terminal state and return the task.

    A ``cross_post_state`` of ``None`` means publishing was never scheduled,
    which is terminal too. On timeout the task is returned with its
    non-terminal state so the caller can report the run as failed.
    """
    from app.services import state as sm

    deadline = monotonic() + timeout
    while True:
        task = sm.state.get_task(task_id)
        if task is None:
            raise DailyRoutineError(f"task state is no longer available: {task_id}")

        cross_post_state = task.get("cross_post_state")
        if cross_post_state is None or cross_post_state in _TERMINAL_CROSS_POST_STATES:
            return task

        remaining = deadline - monotonic()
        if remaining <= 0:
            logger.error(
                f"cross-post did not finish within {timeout:.0f}s, "
                f"task_id: {task_id}, state: {cross_post_state}"
            )
            return task
        sleep(min(poll_interval, remaining))


def run_daily_video(
    *,
    topics_file: str = DEFAULT_TOPICS_FILE,
    run_date: date | None = None,
    subject: str | None = None,
    topic_index: int | None = None,
    publish: bool = True,
    dry_run: bool = False,
    task_id: str | None = None,
    cross_post_timeout: float = DEFAULT_CROSS_POST_TIMEOUT_SECONDS,
) -> dict:
    """
    Run one iteration of the daily routine and return a JSON-ready summary.

    ``ok`` in the summary is True only when the video was generated and, when
    publishing is requested, the cross-post completed.
    """
    plan = load_plan(topics_file)
    effective_date = run_date or date.today()

    if subject is not None:
        normalized_subject = subject.strip()
        if not normalized_subject:
            raise DailyRoutineError("the subject override must not be empty")
        selected_index = None
        topic = DailyTopic(subject=normalized_subject)
    elif topic_index is not None:
        if not 0 <= topic_index < len(plan.topics):
            raise DailyRoutineError(
                f"topic index {topic_index} is out of range; "
                f"{topics_file} defines {len(plan.topics)} topic(s)"
            )
        selected_index = topic_index
        topic = plan.topics[topic_index]
    else:
        selected_index, topic = select_topic(plan, effective_date)

    # Import after apply_env_overrides has run: these modules read their config
    # at import time.
    from app.services import upload_post
    from app.utils import utils

    # cli.py normalizes --task-id through uuid.UUID. Normalizing here as well
    # keeps the id used for the state lookup identical to the one the task wrote.
    try:
        resolved_task_id = str(UUID(task_id)) if task_id else utils.get_uuid()
    except (AttributeError, ValueError) as exc:
        raise DailyRoutineError(f"task_id must be a valid UUID, got {task_id!r}") from exc
    argv = build_cli_argv(plan, topic, resolved_task_id)

    summary: dict[str, Any] = {
        "ok": False,
        "run_date": effective_date.isoformat(),
        "topic_index": selected_index,
        "topic_count": len(plan.topics),
        "subject": topic.subject,
        "task_id": resolved_task_id,
        "publish": publish,
    }

    if dry_run:
        # Report the exact command without touching an LLM, a stock provider,
        # or a social account.
        summary.update({"ok": True, "dry_run": True, "cli_args": argv})
        logger.info(f"dry run for subject: {topic.subject}")
        return summary

    service = upload_post.upload_post_service
    if publish:
        # Fail before spending LLM calls and render time on a video that cannot
        # be published.
        missing = [
            name
            for name, present in (
                ("upload_post_enabled", bool(service.enabled)),
                ("upload_post_api_key", bool(service.api_key)),
                ("upload_post_username", bool(service.username)),
                ("upload_post_auto_upload", bool(service.auto_upload)),
            )
            if not present
        ]
        if missing:
            raise DailyRoutineError(
                "cross-posting is not ready; missing or disabled config: "
                f"{', '.join(missing)}. Set them in config.toml or through "
                "MPT_APP_* environment variables, or pass --no-publish"
            )
        if not service.platforms:
            raise DailyRoutineError(
                "upload_post_platforms is empty; configure at least one of "
                "tiktok, instagram, youtube"
            )
        summary["platforms"] = list(service.platforms)
    else:
        # The pipeline publishes on its own whenever auto-upload is on, so
        # --no-publish has to disable it rather than merely skip a step.
        service.auto_upload = False
        config.app["upload_post_auto_upload"] = False
        logger.info("publishing disabled for this run")

    import cli

    logger.info(
        f"daily routine start, date: {effective_date.isoformat()}, "
        f"topic: {selected_index if selected_index is not None else 'override'}, "
        f"subject: {topic.subject}"
    )
    exit_code = cli.run_cli(argv)
    summary["cli_exit_code"] = exit_code
    if exit_code != 0:
        summary["error"] = f"video generation failed with exit code {exit_code}"
        return summary

    from app.services import state as sm

    task = sm.state.get_task(resolved_task_id) or {}
    if publish:
        task = wait_for_cross_post(
            resolved_task_id,
            timeout=cross_post_timeout,
        )

    summary["videos"] = list(task.get("videos") or [])
    cross_post_state = task.get("cross_post_state")
    summary["cross_post_state"] = cross_post_state
    summary["cross_post_results"] = task.get("cross_post_results")
    cross_post_error = task.get("cross_post_error")
    if cross_post_error:
        summary["cross_post_error"] = cross_post_error

    if not publish:
        summary["ok"] = bool(summary["videos"])
        if not summary["ok"]:
            summary["error"] = "the task reported no generated video"
        return summary

    if cross_post_state == const.CROSS_POST_STATE_COMPLETE:
        summary["ok"] = True
        logger.success(f"daily routine published: {topic.subject}")
        return summary

    if cross_post_state is None:
        summary["error"] = (
            "the video was generated but cross-posting was never scheduled; "
            "check upload_post_enabled, upload_post_auto_upload and "
            "upload_post_platforms"
        )
    elif cross_post_state == const.CROSS_POST_STATE_FAILED:
        summary["error"] = cross_post_error or "cross-posting failed"
    else:
        summary["error"] = (
            f"cross-posting did not finish within {cross_post_timeout:.0f}s "
            f"(state: {cross_post_state})"
        )
    return summary
