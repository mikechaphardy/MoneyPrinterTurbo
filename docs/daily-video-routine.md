# Daily Video Routine

Generate and publish one video per day, unattended.

The routine reuses the existing pipeline: `cli.py` generates the video and
`app/services/upload_post.py` cross-posts it to TikTok, Instagram, or YouTube
Shorts. What this adds is the scheduling layer — picking the day's topic,
injecting credentials, and verifying that publishing actually happened.

| File | Role |
| --- | --- |
| `daily_topics.toml` | The topic rotation and the video options shared by every topic |
| `daily_video.py` | Entry point: resolves the day's topic, generates, publishes, reports |
| `app/services/daily_routine.py` | Topic selection, environment overrides, publish verification |
| `.github/workflows/daily-video.yml` | The daily schedule |

## How the topic is chosen

The index is derived from the run date instead of a state file:

```
index = run_date.toordinal() % number_of_topics
```

Nothing has to be persisted between runs, so the routine behaves identically on
an ephemeral CI runner, and re-running a given day reproduces the same topic.
The trade-off: adding or removing a topic shifts which day maps to which topic.
Append new topics at the end of the file rather than inserting them.

Check any day without generating anything:

```bash
uv run python daily_video.py --date 2026-01-15 --dry-run
```

## Editing the rotation

Each `[[topics]]` entry needs a `subject`. The subject drives the script and is
also used as the publish title, so write it the way it should read on the
platform.

```toml
[defaults]
video_aspect = "9:16"
voice_name = "fr-FR-DeniseNeural-Female"
paragraph_number = 2

[[topics]]
subject = "How to read a balance sheet in under two minutes"

[[topics]]
subject = "Why most fundraising rounds fail"
paragraph_number = 3                       # overrides [defaults]
video_terms = ["business meeting", "office work"]
```

Option names map to `cli.py` flags: `video_aspect` becomes `--video-aspect`.
Run `uv run python cli.py --help` for the full list. `--stop-at` and `--task-id`
are deliberately not settable — the routine owns them.

## Running it on GitHub Actions

`.github/workflows/daily-video.yml` runs the routine at 07:25 UTC. GitHub cron
is always UTC and does not follow DST, so that is 09:25 in Paris during summer
time and 08:25 in winter.

Two caveats worth knowing before relying on the schedule:

* GitHub only runs `schedule` triggers from the repository's **default branch**.
  The workflow has to be merged before the cron fires.
* GitHub disables scheduled workflows after 60 days without repository activity,
  and re-enabling them is manual.

### Repository secrets

Settings → Secrets and variables → Actions → *Secrets*:

| Secret | Value |
| --- | --- |
| `MPT_LLM_API_KEY` | API key of your LLM provider |
| `MPT_PEXELS_API_KEYS` | Pexels API key(s), comma-separated |
| `MPT_UPLOAD_POST_API_KEY` | Upload-Post API key |
| `MPT_UPLOAD_POST_USERNAME` | Upload-Post profile name |

### Repository variables

Same page, *Variables* tab. These are not secrets and are visible in logs:

| Variable | Value | Default |
| --- | --- | --- |
| `MPT_LLM_PROVIDER` | `openai`, `moonshot`, `gemini`, … | `moonshot` (from `config.example.toml`) |
| `MPT_UPLOAD_POST_PLATFORMS` | `tiktok,instagram,youtube` | `tiktok,instagram` |
| `MPT_UPLOAD_POST_YOUTUBE_PRIVACY_STATUS` | `public`, `unlisted`, `private` | `public` |

The social accounts themselves are connected on the
[Upload-Post](https://upload-post.com) side, not here.

### First run

Trigger it manually from the Actions tab before trusting the schedule. The
workflow accepts a one-off subject, a topic index, a run date, and two switches:
`publish` (uncheck to generate without posting) and `dry_run` (resolve the topic
and print the command, nothing else).

Each run uploads its JSON summary as an artifact, and the generated video for
seven days.

## Running it anywhere else

`daily_video.py` is a plain entry point with no dependency on GitHub Actions, so
cron, systemd timers, or a container work the same way. With credentials in
`config.toml`, a crontab line is enough:

```cron
25 7 * * * cd /path/to/MoneyPrinterTurbo && /path/to/uv run python daily_video.py >> logs/daily-video.log 2>&1
```

## Credentials from the environment

For schedulers that should not keep a `config.toml`, any config entry can be set
through the environment. Values are applied in memory only and never written
back to `config.toml`.

| Pattern | Example | Target |
| --- | --- | --- |
| `MPT_<SECTION>_<KEY>` | `MPT_APP_PEXELS_API_KEYS` | `[app] pexels_api_keys` |
| | `MPT_MINIMAX_TTS_GROUP_ID` | `[minimax_tts] group_id` |
| `MPT_LLM_API_KEY` | | The API key of whichever `llm_provider` is active |

Values are converted using the type already present in the config, so
`MPT_APP_UPLOAD_POST_ENABLED=true` becomes a boolean and a comma-separated
`MPT_APP_UPLOAD_POST_PLATFORMS` becomes a list. Empty values are ignored — an
unset GitHub secret expands to an empty string, and overwriting a working config
entry with it would silently disable a provider.

`MPT_LLM_API_KEY` exists so a scheduler does not have to know the
provider-specific key name; it is applied to `<llm_provider>_api_key`.

## Exit status and reporting

`daily_video.py` prints a JSON summary to stdout and exits with:

| Code | Meaning |
| --- | --- |
| `0` | Video generated and, when publishing is on, cross-posted |
| `1` | Generation failed, or publishing failed or timed out |
| `2` | Invalid arguments, or an incomplete configuration |

`cli.py` prints its own task JSON to stdout as well, so for machine parsing use
`--summary-file`, which writes only the run summary. The GitHub workflow does
this and keeps the file as an artifact.

Publishing is verified rather than assumed. `cli.py` alone reports only whether
the video was produced — the upload runs in a background thread pool — so a
scheduler built on it could report success without having posted anything. The
routine polls the task's `cross_post_state` until it reaches a terminal state
and fails the run if the upload did not complete. It also checks the Upload-Post
configuration *before* generating, so a missing key costs seconds instead of a
full render.

`--cross-post-timeout` bounds the wait (default 1800s). Keep the workflow's
`timeout-minutes` above it: a genuinely stuck upload holds the process at exit,
since the upload thread is not a daemon.

## Troubleshooting

**`cross-posting is not ready`** — one of `upload_post_enabled`,
`upload_post_api_key`, `upload_post_username`, or `upload_post_auto_upload` is
missing or disabled. The message names the ones it could not find.

**`cross-posting was never scheduled`** — the video was generated but the
pipeline did not hand it to Upload-Post. Check `upload_post_platforms`.

**Wrong topic for the day** — `--date` and `--dry-run` show what any date
resolves to. Remember that changing the number of topics shifts the mapping.

**Subtitles show boxes instead of accents** — `STHeitiMedium.ttc` is tuned for
Chinese. Set `font_name` in `[defaults]` to a Latin font such as
`BeVietnamPro-Bold.ttf`.
