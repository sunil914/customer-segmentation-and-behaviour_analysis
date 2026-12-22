from __future__ import annotations

import importlib.util
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_database = load_module("build_database", ROOT / "scripts" / "build_database.py")
export_tableau_data = load_module(
    "export_tableau_data",
    ROOT / "scripts" / "export_tableau_data.py",
)


class TableauExporterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary_directory = tempfile.TemporaryDirectory()
        cls.database = Path(cls.temporary_directory.name) / "project.db"
        files, table, expected_rows = build_database.detect_project()
        schema = (ROOT / "sql" / "schema.sql").read_text(encoding="utf-8")
        analysis = (ROOT / "sql" / "analysis.sql").read_text(encoding="utf-8")

        with sqlite3.connect(cls.database) as connection:
            connection.executescript(schema)
            inserted = build_database.insert_csv(connection, table, files)
            if inserted != expected_rows:
                raise AssertionError(
                    f"Expected {expected_rows:,} rows, loaded {inserted:,}."
                )
            connection.executescript(analysis)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temporary_directory.cleanup()

    def copy_database(self) -> Path:
        copied = Path(self.temporary_directory.name) / f"{self.id()}.db"
        shutil.copy2(self.database, copied)
        return copied

    def test_rebuilt_database_passes_all_export_contracts(self) -> None:
        with sqlite3.connect(self.database) as connection:
            connection.row_factory = sqlite3.Row
            export_tableau_data.validate_database(connection)

    def test_missing_export_view_is_rejected(self) -> None:
        database = self.copy_database()
        with sqlite3.connect(database) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("DROP VIEW v_product_performance")
            with self.assertRaisesRegex(
                ValueError,
                "Missing required views: v_product_performance",
            ):
                export_tableau_data.validate_database(connection)

    def test_project_kpi_drift_is_rejected(self) -> None:
        database = self.copy_database()
        with sqlite3.connect(database) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute(
                "DELETE FROM customer_sales WHERE rowid = "
                "(SELECT MIN(rowid) FROM customer_sales)"
            )
            with self.assertRaisesRegex(
                ValueError,
                "line_items mismatch: expected 397884, got 397883",
            ):
                export_tableau_data.validate_database(connection)

    def test_export_column_order_drift_is_rejected(self) -> None:
        database = self.copy_database()
        with sqlite3.connect(database) as connection:
            connection.row_factory = sqlite3.Row
            connection.executescript(
                """
                DROP VIEW v_country_performance;
                CREATE VIEW v_country_performance AS
                SELECT
                    COUNT(DISTINCT customer_id) AS customers,
                    country,
                    COUNT(DISTINCT invoice_no) AS orders,
                    ROUND(SUM(revenue), 2) AS revenue
                FROM customer_sales
                GROUP BY country;
                """
            )
            with self.assertRaisesRegex(
                ValueError,
                "v_country_performance column contract mismatch",
            ):
                export_tableau_data.validate_database(connection)


if __name__ == "__main__":
    unittest.main(verbosity=2)
