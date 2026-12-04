# ArkanTranscripter

A Telegram bot that transcribes audio and video. It persists Telegram updates in SQLite so short interruptions do not drop pending work. Private chats are limited to configured users. A group can use the bot while one of those users is a member.

## Install

Use Python 3.12 or newer, `ffmpeg` and a compatible `transcribe` executable on PATH. The bot calls it as `transcribe FILE --text --out DIRECTORY` and reads the text from stdout.

```sh
python3 -m pip install .
```

<!-- command-inventory:start -->
```text
usage: arkantranscripter [-h] [--version] [--check]

Transcribe Telegram audio and video.

options:
  -h, --help  show this help message and exit
  --version   show program's version number and exit
  --check     check setup without starting the bot
```
<!-- command-inventory:end -->

## Configure

Set `ARKANTRANSCRIPTER_BOT_TOKEN` and `ARKANTRANSCRIPTER_AUTHORIZED_USERS` in the environment. The second variable is a comma-separated list of positive Telegram user IDs. See [the configuration example](arkantranscripter/env.example). Keep the real values outside the checkout.

Run `arkantranscripter --check` to validate configuration and command availability locally. It does not open the database or contact Telegram. Running `arkantranscripter` without arguments starts the bot and connects to Telegram. Transcription providers are configured separately in the executable that supplies `transcribe`.

Set `ARKANTRANSCRIPTER_STATE_DB` to an existing SQLite location if needed. The default is `${XDG_STATE_HOME:-$HOME/.local/state}/arkantranscripter/state.db`. The app reuses a single existing database in the older suite layout. If more than one exists, select one explicitly. Keep the database, sidecar files and media outside Git.

The [optional user service](systemd/arkantranscripter.service) reads `~/.config/arkantranscripter/environment`. Adjust `ExecStart` to the installed script path before using the example.

## Development

Run `python3 -m unittest discover -s tests -v` for offline tests. Run `python3 scripts/command-inventory.py --check` to verify the generated help, or omit `--check` to refresh it.
