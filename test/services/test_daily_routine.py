import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import cli
from app.config import config
from app.models import const
from app.services import daily_routine
from app.services.daily_routine import DailyPlan, DailyRoutineError, DailyTopic

_VALID_TOPICS = """
[defaults]
video_aspect = "9:16"
subtitle_enabled = true
paragraph_number = 2

[[topics]]
subject = "First subject"

[[topics]]
subject = "Second subject"
paragraph_number = 3
video_terms = ["alpha", "beta"]
"""


def _write_topics(directory, content):
    path = Path(directory) / "topics.toml"
    path.write_text(content, encoding="utf-8")
    return str(path)


class TestLoadPlan(unittest.TestCase):
    def test_reads_defaults_and_topics(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = daily_routine.load_plan(_write_topics(directory, _VALID_TOPICS))

        self.assertEqual(plan.defaults["video_aspect"], "9:16")
        self.assertEqual(len(plan.topics), 2)
        self.assertEqual(plan.topics[0].subject, "First subject")
        self.assertEqual(plan.topics[0].options, {})
        self.assertEqual(plan.topics[1].options["paragraph_number"], 3)
        self.assertEqual(plan.topics[1].options["video_terms"], ["alpha", "beta"])

    def test_missing_file_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(DailyRoutineError) as ctx:
                daily_routine.load_plan(str(Path(directory) / "absent.toml"))
        self.assertIn("topics file not found", str(ctx.exception))

    def test_empty_rotation_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = _write_topics(directory, '[defaults]\nvideo_aspect = "9:16"\n')
            with self.assertRaises(DailyRoutineError) as ctx:
                daily_routine.load_plan(path)
        self.assertIn("at least one [[topics]]", str(ctx.exception))

    def test_topic_without_subject_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = _write_topics(directory, '[[topics]]\nsubject = "   "\n')
            with self.assertRaises(DailyRoutineError) as ctx:
                daily_routine.load_plan(path)
        self.assertIn("non-empty subject", str(ctx.exception))

    def test_unknown_topic_option_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = _write_topics(
                directory, '[[topics]]\nsubject = "One"\nstop_at = "script"\n'
            )
            with self.assertRaises(DailyRoutineError) as ctx:
                daily_routine.load_plan(path)
        self.assertIn("stop_at", str(ctx.exception))

    def test_unknown_default_option_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = _write_topics(
                directory,
                '[defaults]\ntask_id = "x"\n\n[[topics]]\nsubject = "One"\n',
            )
            with self.assertRaises(DailyRoutineError) as ctx:
                daily_routine.load_plan(path)
        self.assertIn("task_id", str(ctx.exception))

    def test_invalid_toml_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = _write_topics(directory, "[[topics]\nsubject = ")
            with self.assertRaises(DailyRoutineError) as ctx:
                daily_routine.load_plan(path)
        self.assertIn("failed to read", str(ctx.exception))


class TestSelectTopic(unittest.TestCase):
    def setUp(self):
        self.plan = DailyPlan(
            defaults={},
            topics=(
                DailyTopic("A"),
                DailyTopic("B"),
                DailyTopic("C"),
            ),
        )

    def test_rotation_advances_one_topic_per_day(self):
        subjects = [
            daily_routine.select_topic(
                self.plan, date(2026, 1, 15) + timedelta(days=offset)
            )[1].subject
            for offset in range(6)
        ]
        # Consecutive days walk the list and wrap around.
        self.assertEqual(len(set(subjects[:3])), 3)
        self.assertEqual(subjects[:3], subjects[3:])

    def test_selection_is_reproducible_for_the_same_date(self):
        first = daily_routine.select_topic(self.plan, date(2026, 3, 1))
        second = daily_routine.select_topic(self.plan, date(2026, 3, 1))
        self.assertEqual(first, second)

    def test_empty_plan_is_rejected(self):
        with self.assertRaises(DailyRoutineError):
            daily_routine.select_topic(DailyPlan(defaults={}, topics=()), date.today())


class TestBuildCliArgv(unittest.TestCase):
    def test_topic_options_override_defaults(self):
        plan = DailyPlan(
            defaults={"paragraph_number": 2, "video_aspect": "9:16"},
            topics=(DailyTopic("Subject", {"paragraph_number": 3}),),
        )
        argv = daily_routine.build_cli_argv(plan, plan.topics[0], "task-1")

        self.assertEqual(argv[:4], ["--video-subject", "Subject", "--task-id", "task-1"])
        self.assertIn("--paragraph-number", argv)
        self.assertEqual(argv[argv.index("--paragraph-number") + 1], "3")
        self.assertNotIn("2", argv)

    def test_booleans_become_paired_flags(self):
        plan = DailyPlan(
            defaults={},
            topics=(
                DailyTopic(
                    "Subject",
                    {"subtitle_enabled": True, "match_materials_to_script": False},
                ),
            ),
        )
        argv = daily_routine.build_cli_argv(plan, plan.topics[0], "task-1")

        self.assertIn("--subtitle-enabled", argv)
        self.assertIn("--no-match-materials-to-script", argv)

    def test_lists_are_joined_with_commas(self):
        plan = DailyPlan(
            defaults={},
            topics=(DailyTopic("Subject", {"video_terms": ["alpha", " beta "]}),),
        )
        argv = daily_routine.build_cli_argv(plan, plan.topics[0], "task-1")

        self.assertEqual(argv[argv.index("--video-terms") + 1], "alpha,beta")

    def test_none_values_are_skipped(self):
        plan = DailyPlan(
            defaults={"video_language": None},
            topics=(DailyTopic("Subject"),),
        )
        argv = daily_routine.build_cli_argv(plan, plan.topics[0], "task-1")

        self.assertNotIn("--video-language", argv)

    def test_empty_values_are_rejected(self):
        for options in ({"video_terms": []}, {"video_language": "  "}):
            plan = DailyPlan(defaults={}, topics=(DailyTopic("Subject", options),))
            with self.assertRaises(DailyRoutineError):
                daily_routine.build_cli_argv(plan, plan.topics[0], "task-1")

    def test_generated_arguments_are_accepted_by_the_cli(self):
        # The routine drives cli.py through its argument list, so an option name
        # that drifts here has to fail in tests rather than in a scheduled run.
        plan = DailyPlan(
            defaults={key: value for key, value in _CLI_ROUNDTRIP_OPTIONS.items()},
            topics=(DailyTopic("Subject"),),
        )
        task_id = "00000000-0000-4000-8000-000000000000"
        argv = daily_routine.build_cli_argv(plan, plan.topics[0], task_id)

        params = cli.build_video_params(cli.parse_args(argv))
        self.assertEqual(params.video_subject, "Subject")
        self.assertEqual(params.video_aspect, "9:16")
        self.assertEqual(params.paragraph_number, 2)
        self.assertTrue(params.subtitle_enabled)


# Every allowlisted option, so a rename in cli.py surfaces immediately.
_CLI_ROUNDTRIP_OPTIONS = {
    "bgm_type": "random",
    "bgm_volume": 0.2,
    "custom_position": 70,
    "custom_system_prompt": "system",
    "font_name": "BeVietnamPro-Bold.ttf",
    "font_size": 60,
    "match_materials_to_script": False,
    "n_threads": 2,
    "paragraph_number": 2,
    "rounded_subtitle_background": False,
    "stroke_color": "#000000",
    "stroke_width": 1.5,
    "subtitle_enabled": True,
    "subtitle_position": "custom",
    "text_fore_color": "#FFFFFF",
    "video_aspect": "9:16",
    "video_clip_duration": 5,
    "video_concat_mode": "random",
    "video_count": 1,
    "video_language": "fr-FR",
    "video_script_prompt": "prompt",
    "video_source": "pexels",
    "video_terms": ["alpha", "beta"],
    "video_transition_mode": "fade-in",
    "voice_name": "fr-FR-DeniseNeural-Female",
    "voice_rate": 1.0,
    "voice_volume": 1.0,
}


class TestApplyEnvOverrides(unittest.TestCase):
    def test_values_are_coerced_from_the_existing_config_type(self):
        with patch.dict(
            config.app,
            {
                "upload_post_enabled": False,
                "upload_post_platforms": ["tiktok"],
                "upload_post_max_pending_tasks": 10,
                "upload_post_api_key": "",
            },
            clear=False,
        ):
            applied = daily_routine.apply_env_overrides(
                {
                    "MPT_APP_UPLOAD_POST_ENABLED": "true",
                    "MPT_APP_UPLOAD_POST_PLATFORMS": "tiktok, youtube",
                    "MPT_APP_UPLOAD_POST_MAX_PENDING_TASKS": "4",
                    "MPT_APP_UPLOAD_POST_API_KEY": "secret-key",
                }
            )

            self.assertIs(config.app["upload_post_enabled"], True)
            self.assertEqual(
                config.app["upload_post_platforms"], ["tiktok", "youtube"]
            )
            self.assertEqual(config.app["upload_post_max_pending_tasks"], 4)
            self.assertEqual(config.app["upload_post_api_key"], "secret-key")
        self.assertIn("app.upload_post_enabled", applied)

    def test_empty_values_leave_config_untouched(self):
        with patch.dict(config.app, {"upload_post_api_key": "kept"}, clear=False):
            applied = daily_routine.apply_env_overrides(
                {"MPT_APP_UPLOAD_POST_API_KEY": ""}
            )
            self.assertEqual(config.app["upload_post_api_key"], "kept")
        self.assertEqual(applied, [])

    def test_invalid_boolean_is_rejected(self):
        with patch.dict(config.app, {"upload_post_enabled": False}, clear=False):
            with self.assertRaises(DailyRoutineError):
                daily_routine.apply_env_overrides(
                    {"MPT_APP_UPLOAD_POST_ENABLED": "maybe"}
                )

    def test_unknown_variables_are_ignored(self):
        applied = daily_routine.apply_env_overrides(
            {"MPT_UNKNOWN_SECTION_KEY": "value", "OTHER_VARIABLE": "value"}
        )
        self.assertEqual(applied, [])

    def test_longest_section_prefix_wins(self):
        with patch.dict(config.minimax_tts, {"group_id": ""}, clear=False):
            daily_routine.apply_env_overrides({"MPT_MINIMAX_TTS_GROUP_ID": "group-1"})
            self.assertEqual(config.minimax_tts["group_id"], "group-1")

    def test_llm_api_key_alias_follows_the_active_provider(self):
        with patch.dict(
            config.app, {"llm_provider": "moonshot", "openai_api_key": ""}, clear=False
        ):
            applied = daily_routine.apply_env_overrides(
                {
                    "MPT_APP_LLM_PROVIDER": "openai",
                    "MPT_LLM_API_KEY": "llm-secret",
                }
            )

            # The provider override is applied first, so the alias follows it.
            self.assertEqual(config.app["llm_provider"], "openai")
            self.assertEqual(config.app["openai_api_key"], "llm-secret")
        self.assertIn("app.openai_api_key", applied)

    def test_llm_api_key_alias_requires_a_provider(self):
        with patch.dict(config.app, {"llm_provider": ""}, clear=False):
            with self.assertRaises(DailyRoutineError):
                daily_routine.apply_env_overrides({"MPT_LLM_API_KEY": "llm-secret"})

    def test_overrides_are_not_persisted_to_disk(self):
        with patch("app.config.config.save_config") as save_config:
            with patch.dict(config.app, {"upload_post_api_key": ""}, clear=False):
                daily_routine.apply_env_overrides(
                    {"MPT_APP_UPLOAD_POST_API_KEY": "secret-key"}
                )
        save_config.assert_not_called()


class TestWaitForCrossPost(unittest.TestCase):
    def _patch_state(self, tasks):
        return patch("app.services.state.state.get_task", side_effect=tasks)

    def test_returns_on_completion(self):
        tasks = [
            {"cross_post_state": const.CROSS_POST_STATE_PENDING},
            {"cross_post_state": const.CROSS_POST_STATE_PROCESSING},
            {"cross_post_state": const.CROSS_POST_STATE_COMPLETE},
        ]
        with self._patch_state(tasks):
            task = daily_routine.wait_for_cross_post(
                "task-1", timeout=60, poll_interval=0, sleep=lambda _: None
            )
        self.assertEqual(task["cross_post_state"], const.CROSS_POST_STATE_COMPLETE)

    def test_returns_on_failure(self):
        with self._patch_state([{"cross_post_state": const.CROSS_POST_STATE_FAILED}]):
            task = daily_routine.wait_for_cross_post("task-1", timeout=60)
        self.assertEqual(task["cross_post_state"], const.CROSS_POST_STATE_FAILED)

    def test_unscheduled_publishing_is_terminal(self):
        with self._patch_state([{"cross_post_state": None}]):
            task = daily_routine.wait_for_cross_post("task-1", timeout=60)
        self.assertIsNone(task["cross_post_state"])

    def test_timeout_returns_the_pending_task(self):
        clock = iter([0.0, 0.0, 61.0])
        with self._patch_state([{"cross_post_state": const.CROSS_POST_STATE_PENDING}] * 3):
            task = daily_routine.wait_for_cross_post(
                "task-1",
                timeout=60,
                poll_interval=1,
                sleep=lambda _: None,
                monotonic=lambda: next(clock),
            )
        self.assertEqual(task["cross_post_state"], const.CROSS_POST_STATE_PENDING)

    def test_missing_task_is_reported(self):
        with self._patch_state([None]):
            with self.assertRaises(DailyRoutineError):
                daily_routine.wait_for_cross_post("task-1", timeout=60)


class TestRunDailyVideo(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.topics_file = _write_topics(self.directory.name, _VALID_TOPICS)

    def _patch_upload_post(self, **overrides):
        from app.services import upload_post

        settings = {
            "enabled": True,
            "api_key": "key",
            "username": "user",
            "auto_upload": True,
            "platforms": ["tiktok"],
        }
        settings.update(overrides)
        return patch.multiple(
            upload_post.upload_post_service, **settings
        )

    def test_dry_run_reports_the_command_without_running(self):
        with patch("cli.run_cli") as run_cli:
            summary = daily_routine.run_daily_video(
                topics_file=self.topics_file,
                run_date=date(2026, 1, 15),
                dry_run=True,
            )

        run_cli.assert_not_called()
        self.assertTrue(summary["ok"])
        self.assertTrue(summary["dry_run"])
        self.assertIn("--video-subject", summary["cli_args"])
        self.assertEqual(summary["topic_count"], 2)

    def test_missing_publishing_config_stops_before_generation(self):
        with self._patch_upload_post(api_key="", auto_upload=False):
            with patch("cli.run_cli") as run_cli:
                with self.assertRaises(DailyRoutineError) as ctx:
                    daily_routine.run_daily_video(
                        topics_file=self.topics_file, run_date=date(2026, 1, 15)
                    )

        run_cli.assert_not_called()
        self.assertIn("upload_post_api_key", str(ctx.exception))
        self.assertIn("upload_post_auto_upload", str(ctx.exception))

    def test_empty_platform_list_stops_before_generation(self):
        with self._patch_upload_post(platforms=[]):
            with patch("cli.run_cli") as run_cli:
                with self.assertRaises(DailyRoutineError) as ctx:
                    daily_routine.run_daily_video(
                        topics_file=self.topics_file, run_date=date(2026, 1, 15)
                    )

        run_cli.assert_not_called()
        self.assertIn("upload_post_platforms", str(ctx.exception))

    def test_successful_run_reports_the_published_video(self):
        task = {
            "videos": ["/tmp/final-1.mp4"],
            "cross_post_state": const.CROSS_POST_STATE_COMPLETE,
            "cross_post_results": [{"success": True}],
        }
        with self._patch_upload_post():
            with patch("cli.run_cli", return_value=0) as run_cli:
                with patch("app.services.state.state.get_task", return_value=task):
                    summary = daily_routine.run_daily_video(
                        topics_file=self.topics_file, run_date=date(2026, 1, 15)
                    )

        argv = run_cli.call_args.args[0]
        self.assertIn("--task-id", argv)
        self.assertEqual(argv[argv.index("--task-id") + 1], summary["task_id"])
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["videos"], ["/tmp/final-1.mp4"])
        self.assertEqual(summary["platforms"], ["tiktok"])

    def test_generation_failure_is_reported(self):
        with self._patch_upload_post():
            with patch("cli.run_cli", return_value=1):
                summary = daily_routine.run_daily_video(
                    topics_file=self.topics_file, run_date=date(2026, 1, 15)
                )

        self.assertFalse(summary["ok"])
        self.assertEqual(summary["cli_exit_code"], 1)
        self.assertIn("exit code 1", summary["error"])

    def test_publishing_failure_is_reported(self):
        task = {
            "videos": ["/tmp/final-1.mp4"],
            "cross_post_state": const.CROSS_POST_STATE_FAILED,
            "cross_post_error": "upload rejected",
        }
        with self._patch_upload_post():
            with patch("cli.run_cli", return_value=0):
                with patch("app.services.state.state.get_task", return_value=task):
                    summary = daily_routine.run_daily_video(
                        topics_file=self.topics_file, run_date=date(2026, 1, 15)
                    )

        self.assertFalse(summary["ok"])
        self.assertEqual(summary["error"], "upload rejected")

    def test_unscheduled_publishing_is_reported_as_a_failure(self):
        task = {"videos": ["/tmp/final-1.mp4"], "cross_post_state": None}
        with self._patch_upload_post():
            with patch("cli.run_cli", return_value=0):
                with patch("app.services.state.state.get_task", return_value=task):
                    summary = daily_routine.run_daily_video(
                        topics_file=self.topics_file, run_date=date(2026, 1, 15)
                    )

        self.assertFalse(summary["ok"])
        self.assertIn("never scheduled", summary["error"])

    def test_no_publish_disables_auto_upload(self):
        task = {"videos": ["/tmp/final-1.mp4"], "cross_post_state": None}
        with self._patch_upload_post():
            with patch.dict(config.app, {"upload_post_auto_upload": True}, clear=False):
                with patch("cli.run_cli", return_value=0):
                    with patch("app.services.state.state.get_task", return_value=task):
                        summary = daily_routine.run_daily_video(
                            topics_file=self.topics_file,
                            run_date=date(2026, 1, 15),
                            publish=False,
                        )
                self.assertIs(config.app["upload_post_auto_upload"], False)

        self.assertTrue(summary["ok"])
        self.assertFalse(summary["publish"])

    def test_subject_override_bypasses_the_rotation(self):
        with patch("cli.run_cli") as run_cli:
            summary = daily_routine.run_daily_video(
                topics_file=self.topics_file,
                subject="Custom subject",
                dry_run=True,
            )

        run_cli.assert_not_called()
        self.assertIsNone(summary["topic_index"])
        self.assertEqual(summary["subject"], "Custom subject")

    def test_topic_index_override_is_range_checked(self):
        with self.assertRaises(DailyRoutineError) as ctx:
            daily_routine.run_daily_video(
                topics_file=self.topics_file, topic_index=9, dry_run=True
            )
        self.assertIn("out of range", str(ctx.exception))

    def test_topic_index_override_selects_that_topic(self):
        summary = daily_routine.run_daily_video(
            topics_file=self.topics_file, topic_index=1, dry_run=True
        )
        self.assertEqual(summary["topic_index"], 1)
        self.assertEqual(summary["subject"], "Second subject")

    def test_blank_subject_override_is_rejected(self):
        with self.assertRaises(DailyRoutineError):
            daily_routine.run_daily_video(
                topics_file=self.topics_file, subject="   ", dry_run=True
            )

    def test_task_id_is_normalized_to_the_cli_form(self):
        summary = daily_routine.run_daily_video(
            topics_file=self.topics_file,
            run_date=date(2026, 1, 15),
            task_id="00000000000040008000000000000000",
            dry_run=True,
        )
        self.assertEqual(summary["task_id"], "00000000-0000-4000-8000-000000000000")

    def test_invalid_task_id_is_rejected(self):
        with self.assertRaises(DailyRoutineError):
            daily_routine.run_daily_video(
                topics_file=self.topics_file, task_id="not-a-uuid", dry_run=True
            )


if __name__ == "__main__":
    unittest.main()
