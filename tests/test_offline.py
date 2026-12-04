from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from arkantranscripter.database import Database
from arkantranscripter.main import main
from arkantranscripter.support import STATE_DB_ENV, state_db_path


class LocalChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_default_and_override(self) -> None:
        self.assertEqual(state_db_path(), self.root / "arkantranscripter/state.db")
        override = self.root / "this.db"
        os.environ[STATE_DB_ENV] = str(override)
        self.assertEqual(Database().db_path, override)

    def test_keeps_existing_database_and_refuses_ambiguous_migration(self) -> None:
        old = self.root / "example-telegram-bots/arkantranscripter/state.db"
        db = Database(old)
        db.persist_updates([{"update_id": 41}])
        self.assertEqual(Database().next_offset(), 42)
        Database(self.root / "other-telegram-bots/arkantranscripter/state.db")
        with self.assertRaisesRegex(ValueError, "Multiple existing databases"):
            state_db_path()

    def test_help_never_runs_the_bot(self) -> None:
        with patch("sys.argv", ["arkantranscripter", "--help"]), redirect_stdout(StringIO()) as out:
            with patch("arkantranscripter.main.run_bot") as bot, self.assertRaises(SystemExit) as exc:
                main()
            self.assertEqual(exc.exception.code, 0)
            bot.assert_not_called()
        self.assertIn("--check", out.getvalue())

    def test_check_does_not_create_state_or_show_credentials(self) -> None:
        os.environ.update({"ARKANTRANSCRIPTER_BOT_TOKEN": "fixture-token", "ARKANTRANSCRIPTER_AUTHORIZED_USERS": "41"})
        with (
            patch("sys.argv", ["arkantranscripter", "--check"]),
            redirect_stdout(StringIO()) as out,
            patch("arkantranscripter.main.shutil.which", return_value="/synthetic/command"),
        ):
            self.assertEqual(main(), 0)
        self.assertNotIn("fixture-token", out.getvalue())
        self.assertFalse(any(self.root.iterdir()))

    def test_check_fails_without_configuration(self) -> None:
        with (
            patch("sys.argv", ["arkantranscripter", "--check"]),
            redirect_stdout(StringIO()),
            patch("arkantranscripter.main.shutil.which", return_value=None),
        ):
            self.assertEqual(main(), 1)
