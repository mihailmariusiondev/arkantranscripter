# arkantranscripter
Telegram bot that transcribes audio and video sent to it: a Silero VAD gate, then the `transcribe` CLI, with a durable SQLite queue and delivery.
Skill: `skill/SKILL.md`

## Commands
| Task | Command |
|------|---------|
| Install | `uv sync --locked --python 3.12` |
| Test | `uv run --locked python -m unittest discover -s tests -v` |
| Test one | `uv run --locked python -m unittest tests.test_offline.LocalChecks.test_default_and_override` |
| Command inventory | `uv run --locked python scripts/command-inventory.py` (rewrites the README help; CI runs it with `--check`) |

## Runtime
- Python 3.12+, uv, ffmpeg, and the `transcribe` command on `PATH` (it does the speech-to-text).

## Gotchas
- No config file: everything comes from environment variables. Required: `ARKANTRANSCRIPTER_BOT_TOKEN`, `ARKANTRANSCRIPTER_AUTHORIZED_USERS` (CSV of positive integers); optional `ARKANTRANSCRIPTER_STATE_DB` (template: `arkantranscripter/env.example`). The systemd unit in `systemd/` loads them from an `EnvironmentFile`.
- State is SQLite at `$XDG_STATE_HOME/arkantranscripter/state.db`; a single legacy `*-telegram-bots/arkantranscripter/state.db` is still picked up, several make startup fail until `ARKANTRANSCRIPTER_STATE_DB` is set.
- Tests are offline (mocked Telegram and transcription); starting the bot is the only path that reaches Telegram, so never run it to test.
