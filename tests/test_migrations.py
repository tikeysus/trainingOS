import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

# Ensure we import from the correct project
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from trainingos.storage import apply_migrations, connect_database
from trainingos.storage.migrations import discover_migrations


class MigrationViewConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "training.sqlite3"
        self.connection = connect_database(self.db_path)
        apply_migrations(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.tmpdir.cleanup()

    def test_migration_history_is_contiguous(self) -> None:
        versions = [migration.version for migration in discover_migrations()]

        self.assertEqual(list(range(1, len(versions) + 1)), versions)

    # ---- Tests removed: dashboard views removed in favor of direct API ----


if __name__ == "__main__":
    unittest.main()
