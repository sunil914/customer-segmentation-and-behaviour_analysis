#!/usr/bin/env python3
"""Export validated SQLite views as Tableau-ready CSV files."""

from __future__ import annotations

import argparse
import csv
import math
import os
import sqlite3
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXPORTS = (
    ("v_project_kpis", ""),
    ("v_customer_segments", "ORDER BY customer_id"),
    ("v_monthly_revenue", "ORDER BY month"),
    ("v_country_performance", "ORDER BY country"),
    ("v_product_performance", "ORDER BY stock_code, description"),
)
EXPECTED_KPIS = {
    "line_items": 397_884,
    "customers": 4_338,
    "orders": 18_532,
    "revenue": 8_911_407.90,
    "average_order_value": 480.87,
}
EXPECTED_SEGMENTS = {"Champions": 947, "At Risk": 661}
EXPECTED_SEGMENT_LABELS = frozenset(
    {
        "Champions",
        "Loyal",
        "Potential Loyalists",
        "New",
        "At Risk",
        "Needs Attention",
        "Hibernating",
    }
)
EXPECTED_EXPORT_COLUMNS = {
    "v_project_kpis": (
        "line_items",
        "customers",
        "orders",
        "revenue",
        "average_order_value",
    ),
    "v_customer_segments": (
        "customer_id",
        "recency_days",
        "frequency",
        "monetary",
        "r_score",
        "f_score",
        "m_score",
        "segment",
    ),
    "v_monthly_revenue": ("month", "orders", "customers", "revenue"),
    "v_country_performance": ("country", "customers", "orders", "revenue"),
    "v_product_performance": ("stock_code", "description", "units", "revenue"),
}

AGGREGATE_EXPORT_CONTRACTS = {
    "v_monthly_revenue": (
        ("month",),
        {"orders": 1, "customers": 1, "revenue": 0.01},
    ),
    "v_country_performance": (
        ("country",),
        {"customers": 1, "orders": 1, "revenue": 0.01},
    ),
    "v_product_performance": (
        ("stock_code", "description"),
        {"units": 1, "revenue": 0},
    ),
}


def validate_database(connection: sqlite3.Connection) -> None:
    integrity = connection.execute("PRAGMA quick_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"SQLite integrity check failed: {integrity}")

    available = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'view'"
        )
    }
    missing = [view for view, _ in EXPORTS if view not in available]
    if missing:
        raise ValueError(f"Missing required views: {', '.join(missing)}")

    for view, expected_columns in EXPECTED_EXPORT_COLUMNS.items():
        cursor = connection.execute(f'SELECT * FROM "{view}" LIMIT 0')
        actual_columns = tuple(column[0] for column in cursor.description)
        if actual_columns != expected_columns:
            raise ValueError(
                f"{view} column contract mismatch: expected "
                f"{expected_columns}, got {actual_columns}"
            )

    for view, (grain_fields, measure_fields) in (
        AGGREGATE_EXPORT_CONTRACTS.items()
    ):
        quoted_grain = ", ".join(f'"{field}"' for field in grain_fields)
        blank_grain = " OR ".join(
            f'"{field}" IS NULL OR TRIM(CAST("{field}" AS TEXT)) = \'\''
            for field in grain_fields
        )
        invalid_measure = " OR ".join(
            f'"{field}" IS NULL OR "{field}" < {minimum}'
            for field, minimum in measure_fields.items()
        )
        row_count = connection.execute(
            f'SELECT COUNT(*) FROM "{view}"'
        ).fetchone()[0]
        distinct_grains = connection.execute(
            f'SELECT COUNT(*) FROM ('
            f'SELECT 1 FROM "{view}" GROUP BY {quoted_grain})'
        ).fetchone()[0]
        blank_grains = connection.execute(
            f'SELECT COALESCE(SUM(CASE WHEN {blank_grain} '
            f'THEN 1 ELSE 0 END), 0) FROM "{view}"'
        ).fetchone()[0]
        invalid_measures = connection.execute(
            f'SELECT COALESCE(SUM(CASE WHEN {invalid_measure} '
            f'THEN 1 ELSE 0 END), 0) FROM "{view}"'
        ).fetchone()[0]
        failures = []
        if row_count == 0:
            failures.append("export contains no rows")
        if distinct_grains != row_count:
            failures.append(
                f"duplicate grain rows: {row_count - distinct_grains}"
            )
        if blank_grains:
            failures.append(f"blank grain rows: {blank_grains}")
        if invalid_measures:
            failures.append(
                f"null or below-minimum measure rows: {invalid_measures}"
            )
        if failures:
            raise ValueError(
                f"{view} aggregate contract failed: "
                + "; ".join(failures)
            )

    row = connection.execute("SELECT * FROM v_project_kpis").fetchone()
    if row is None:
        raise ValueError("v_project_kpis returned no data.")
    actual = dict(row)

    for key in ("line_items", "customers", "orders"):
        if actual[key] != EXPECTED_KPIS[key]:
            raise ValueError(
                f"{key} mismatch: expected {EXPECTED_KPIS[key]}, got {actual[key]}"
            )
    for key in ("revenue", "average_order_value"):
        if not math.isclose(
            actual[key], EXPECTED_KPIS[key], rel_tol=0, abs_tol=0.005
        ):
            raise ValueError(
                f"{key} mismatch: expected {EXPECTED_KPIS[key]}, got {actual[key]}"
            )

    order_reconciliations = {
        "monthly orders": connection.execute(
            "SELECT COALESCE(SUM(orders), 0) FROM v_monthly_revenue"
        ).fetchone()[0],
        "country orders": connection.execute(
            "SELECT COALESCE(SUM(orders), 0) FROM v_country_performance"
        ).fetchone()[0],
    }
    for name, value in order_reconciliations.items():
        if value != actual["orders"]:
            raise ValueError(
                f"{name} reconciliation failed: expected {actual['orders']}, "
                f"got {value}"
            )

    revenue_reconciliations = {
        "monthly revenue": connection.execute(
            "SELECT ROUND(COALESCE(SUM(revenue), 0), 2) "
            "FROM v_monthly_revenue"
        ).fetchone()[0],
        "country revenue": connection.execute(
            "SELECT ROUND(COALESCE(SUM(revenue), 0), 2) "
            "FROM v_country_performance"
        ).fetchone()[0],
        "product revenue": connection.execute(
            "SELECT ROUND(COALESCE(SUM(revenue), 0), 2) "
            "FROM v_product_performance"
        ).fetchone()[0],
    }
    for name, value in revenue_reconciliations.items():
        if not math.isclose(value, actual["revenue"], rel_tol=0, abs_tol=0.05):
            raise ValueError(
                f"{name} reconciliation failed: expected {actual['revenue']}, "
                f"got {value}"
            )

    customer_rollup = connection.execute(
        """
        SELECT
            COALESCE(SUM(frequency), 0) AS orders,
            ROUND(COALESCE(SUM(monetary), 0), 2) AS revenue
        FROM v_customer_segments
        """
    ).fetchone()
    if customer_rollup["orders"] != actual["orders"]:
        raise ValueError(
            "customer frequency reconciliation failed: expected "
            f"{actual['orders']}, got {customer_rollup['orders']}"
        )
    if not math.isclose(
        customer_rollup["revenue"],
        actual["revenue"],
        rel_tol=0,
        abs_tol=0.05,
    ):
        raise ValueError(
            "customer monetary reconciliation failed: expected "
            f"{actual['revenue']}, got {customer_rollup['revenue']}"
        )

    customer_stats = connection.execute(
        """
        SELECT
            COUNT(*) AS rows,
            COUNT(DISTINCT customer_id) AS unique_customers,
            SUM(
                CASE
                    WHEN customer_id IS NULL
                        OR TRIM(CAST(customer_id AS TEXT)) = ''
                    THEN 1 ELSE 0
                END
            ) AS blank_customer_ids
        FROM v_customer_segments
        """
    ).fetchone()
    expected_customers = EXPECTED_KPIS["customers"]
    customer_checks = {
        "customer segment rows": (customer_stats["rows"], expected_customers),
        "unique customer IDs": (
            customer_stats["unique_customers"],
            expected_customers,
        ),
        "blank customer IDs": (customer_stats["blank_customer_ids"], 0),
    }
    customer_failures = [
        f"{name}: expected {expected}, got {actual}"
        for name, (actual, expected) in customer_checks.items()
        if actual != expected
    ]
    if customer_failures:
        raise ValueError(
            "Customer-level export grain mismatch:\n- "
            + "\n- ".join(customer_failures)
        )

    rfm_stats = connection.execute(
        """
        SELECT
            SUM(CASE WHEN recency_days < 0 THEN 1 ELSE 0 END)
                AS negative_recency,
            SUM(CASE WHEN frequency <= 0 THEN 1 ELSE 0 END)
                AS nonpositive_frequency,
            SUM(CASE WHEN monetary <= 0 THEN 1 ELSE 0 END)
                AS nonpositive_monetary,
            SUM(
                CASE
                    WHEN r_score NOT BETWEEN 1 AND 5
                        OR f_score NOT BETWEEN 1 AND 5
                        OR m_score NOT BETWEEN 1 AND 5
                    THEN 1 ELSE 0
                END
            ) AS invalid_scores,
            SUM(
                CASE
                    WHEN segment != CASE
                        WHEN r_score >= 4 AND f_score >= 4 AND m_score >= 4
                            THEN 'Champions'
                        WHEN r_score >= 3 AND f_score >= 3 AND m_score >= 3
                            THEN 'Loyal'
                        WHEN r_score >= 4 AND f_score BETWEEN 2 AND 3
                            THEN 'Potential Loyalists'
                        WHEN r_score = 5 AND f_score = 1
                            THEN 'New'
                        WHEN r_score <= 2 AND f_score >= 3
                            THEN 'At Risk'
                        WHEN r_score = 3 AND f_score <= 2
                            THEN 'Needs Attention'
                        ELSE 'Hibernating'
                    END
                    THEN 1 ELSE 0
                END
            ) AS segment_assignment_mismatches
        FROM v_customer_segments
        """
    ).fetchone()
    rfm_checks = {
        "negative recency values": rfm_stats["negative_recency"],
        "nonpositive frequency values": rfm_stats["nonpositive_frequency"],
        "nonpositive monetary values": rfm_stats["nonpositive_monetary"],
        "RFM scores outside 1-5": rfm_stats["invalid_scores"],
        "segment assignment mismatches": rfm_stats[
            "segment_assignment_mismatches"
        ],
    }
    rfm_failures = [
        f"{name}: expected 0, got {actual}"
        for name, actual in rfm_checks.items()
        if actual != 0
    ]
    if rfm_failures:
        raise ValueError(
            "RFM domain or segment assignment validation failed:\n- "
            + "\n- ".join(rfm_failures)
        )

    score_reconciliation = connection.execute(
        """
        WITH rescored AS (
            SELECT
                customer_id,
                r_score,
                f_score,
                m_score,
                6 - NTILE(5) OVER (
                    ORDER BY recency_days ASC, customer_id
                ) AS expected_r_score,
                NTILE(5) OVER (
                    ORDER BY frequency ASC, customer_id
                ) AS expected_f_score,
                NTILE(5) OVER (
                    ORDER BY monetary ASC, customer_id
                ) AS expected_m_score
            FROM v_customer_segments
        )
        SELECT
            SUM(CASE WHEN r_score != expected_r_score THEN 1 ELSE 0 END)
                AS r_score_mismatches,
            SUM(CASE WHEN f_score != expected_f_score THEN 1 ELSE 0 END)
                AS f_score_mismatches,
            SUM(CASE WHEN m_score != expected_m_score THEN 1 ELSE 0 END)
                AS m_score_mismatches
        FROM rescored
        """
    ).fetchone()
    score_failures = [
        f"{field}: expected 0, got {score_reconciliation[field]}"
        for field in (
            "r_score_mismatches",
            "f_score_mismatches",
            "m_score_mismatches",
        )
        if score_reconciliation[field] != 0
    ]
    if score_failures:
        raise ValueError(
            "RFM quintile score reconciliation failed:\n- "
            + "\n- ".join(score_failures)
        )

    segment_counts = dict(
        connection.execute(
            """
            SELECT segment, COUNT(*) AS customers
            FROM v_customer_segments
            GROUP BY segment
            """
        )
    )
    actual_labels = set(segment_counts)
    if actual_labels != EXPECTED_SEGMENT_LABELS:
        missing = sorted(str(value) for value in EXPECTED_SEGMENT_LABELS - actual_labels)
        unexpected = sorted(str(value) for value in actual_labels - EXPECTED_SEGMENT_LABELS)
        raise ValueError(
            "Segment label contract mismatch: "
            f"missing {missing or 'none'}, unexpected {unexpected or 'none'}"
        )

    for segment, expected in EXPECTED_SEGMENTS.items():
        actual_count = segment_counts.get(segment)
        if actual_count != expected:
            raise ValueError(
                f"{segment} mismatch: expected {expected}, got {actual_count}"
            )


def export_view(
    connection: sqlite3.Connection,
    view: str,
    order_by: str,
    destination: Path,
) -> int:
    cursor = connection.execute(f'SELECT * FROM "{view}" {order_by}')
    headers = [column[0] for column in cursor.description]
    rows = cursor.fetchall()

    with destination.open("w", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)
    return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Validate project.db and export Tableau-ready CSV files."
    )
    parser.add_argument(
        "--database",
        default=str(ROOT / "project.db"),
        help="SQLite database path (default: project.db in the repository root)",
    )
    parser.add_argument(
        "--output-dir",
        default=str(ROOT / "tableau" / "exports"),
        help="CSV destination (default: tableau/exports)",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="validate the database, KPIs and segment counts without writing CSVs",
    )
    args = parser.parse_args()

    database = Path(args.database).resolve()
    output_dir = Path(args.output_dir).resolve()
    if not database.is_file():
        raise FileNotFoundError(
            f"{database} does not exist. Run scripts/build_database.py first."
        )

    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        validate_database(connection)
        if args.check_only:
            print(
                "Validation passed: SQLite integrity, five required views, "
                "export column and aggregate-grain contracts, project KPIs, "
                "cross-view and customer-level order and "
                "revenue totals, RFM domains, independently recomputed "
                "quintile scores, segment assignments and segment counts "
                "match the documented values."
            )
            print("No Tableau CSV files were written.")
            return

        output_dir.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="tableau-export-", dir=output_dir.parent
        ) as temporary:
            temporary_dir = Path(temporary)
            exported: list[tuple[str, int]] = []
            for view, order_by in EXPORTS:
                filename = f"{view.removeprefix('v_')}.csv"
                row_count = export_view(
                    connection, view, order_by, temporary_dir / filename
                )
                exported.append((filename, row_count))

            output_dir.mkdir(parents=True, exist_ok=True)
            for filename, _ in exported:
                os.replace(temporary_dir / filename, output_dir / filename)

    for filename, row_count in exported:
        print(f"Exported {row_count:,} rows to {output_dir / filename}")


if __name__ == "__main__":
    main()
