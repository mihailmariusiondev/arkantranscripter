# ArkanTranscripter

The Telegram bot processes audio and video through an external transcription command.

- `arkantranscripter/` contains the CLI, Telegram handlers and SQLite queue. `systemd/` contains an optional user unit.
- Run `python3 -m unittest discover -s tests -v` and `python3 scripts/command-inventory.py --check`. Use offline mocks for Telegram and transcription.
- Regenerate the README after changing CLI help. Preserve queued state and keep all network actions behind the running bot.
- Never commit personal data, media, transcripts or credentials. Keep configuration in the environment or `$XDG_CONFIG_HOME/arkantranscripter`.
