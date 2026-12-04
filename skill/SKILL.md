---
name: arkantranscripter
description: Configure and verify the ArkanTranscripter bot with offline checks.
---

Use `arkantranscripter --check` to validate the local environment and executable availability. Run `python3 -m unittest discover -s tests -v` for offline regression checks. Keep Telegram credentials and user IDs in private environment settings. The bot starts polling only when run without diagnostic flags.
