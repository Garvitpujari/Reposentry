import os
import tempfile
import unittest
from unittest.mock import patch

import aiosqlite

os.environ.setdefault("GROQ_API_KEY", "test-key")

from app.database import init_db
from app.config import settings


class AnalysisWorkflowMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_init_db_adds_workflow_fields_to_existing_analyses(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = os.path.join(temp_dir, "legacy.db")
            async with aiosqlite.connect(database_path) as connection:
                await connection.execute(
                    "CREATE TABLE analyses (id INTEGER PRIMARY KEY, pr_id INTEGER)"
                )
                await connection.commit()

            with patch.object(settings, "DATABASE_URL", database_path):
                await init_db()
                async with aiosqlite.connect(database_path) as connection:
                    cursor = await connection.execute("PRAGMA table_info(analyses)")
                    columns = {
                        row[1]: row
                        for row in await cursor.fetchall()
                    }

            self.assertEqual(
                columns["workflow_stage"][4], "'AUDITED'"
            )
            self.assertIn("explanation_json", columns)
            self.assertIn("reanalysis_json", columns)


if __name__ == "__main__":
    unittest.main()
