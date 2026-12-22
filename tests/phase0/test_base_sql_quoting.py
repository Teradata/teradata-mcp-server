"""Unit tests for base YAML tool SQL quoting and parameter binding."""

from pathlib import Path

import pytest
import yaml

from teradata_mcp_server.app import _format_yaml_sql, _quote_identifier, _quote_table_ref

TOOLS_DIR = Path(__file__).resolve().parents[2] / "src" / "teradata_mcp_server" / "tools"
BASE_OBJECTS_YML = TOOLS_DIR / "base" / "base_objects.yml"
QLTY_OBJECTS_YML = TOOLS_DIR / "qlty" / "qlty_objects.yml"
DBA_OBJECTS_YML = TOOLS_DIR / "dba" / "dba_objects.yml"


def test_quote_identifier_escapes_double_quotes():
    assert _quote_identifier("sales") == '"sales"'
    assert _quote_identifier("sales data") == '"sales data"'
    assert _quote_identifier('sales"; DELETE FROM titanic; --') == '"sales""; DELETE FROM titanic; --"'


def test_quote_table_ref_quotes_database_and_table_separately():
    assert _quote_table_ref("alice", "sales") == '"alice"."sales"'
    assert _quote_table_ref("", "sales") == '"sales"'
    assert _quote_table_ref("", "DBC.DatabasesV") == '"DBC"."DatabasesV"'
    assert (
        _quote_table_ref("", 'DBC.DatabasesV"; DELETE FROM titanic; --')
        == '"DBC"."DatabasesV""; DELETE FROM titanic; --"'
    )
    assert (
        _quote_table_ref('al"ice', 'sales; DELETE FROM titanic')
        == '"al""ice"."sales; DELETE FROM titanic"'
    )


def test_base_table_ddl_and_preview_keep_injection_inside_quoted_identifier():
    objects = yaml.safe_load(BASE_OBJECTS_YML.read_text(encoding="utf-8"))
    table_ref = _quote_table_ref("alice", 'sales"; DELETE FROM titanic; --')

    ddl_sql = objects["base_tableDDL"]["sql"].format_map({"table_ref": table_ref}).strip()
    preview_sql = objects["base_tablePreview"]["sql"].format_map({"table_ref": table_ref}).strip()

    assert ddl_sql == 'SHOW TABLE "alice"."sales""; DELETE FROM titanic; --"'
    assert preview_sql == 'SELECT TOP 5 * FROM "alice"."sales""; DELETE FROM titanic; --"'


def test_base_table_affinity_uses_bind_parameters():
    objects = yaml.safe_load(BASE_OBJECTS_YML.read_text(encoding="utf-8"))
    affinity_sql = objects["base_tableAffinity"]["sql"]

    assert "{table_name}" not in affinity_sql
    assert "{database_name}" not in affinity_sql
    assert "ObjectTableName = :table_name" in affinity_sql
    assert "objectdatabasename = :database_name" in affinity_sql


def test_qlty_target_columns_escapes_single_quotes_and_quotes_table_ref():
    objects = yaml.safe_load(QLTY_OBJECTS_YML.read_text(encoding="utf-8"))
    for tool_name in ("qlty_distinctCategories", "qlty_standardDeviation", "qlty_univariateStatistics"):
        tool = objects[tool_name]
        sql, bind_kwargs = _format_yaml_sql(
            tool["sql"],
            tool["parameters"],
            {
                "database_name": "alice",
                "table_name": 'sales"; DELETE FROM titanic; --',
                "column_name": "Jan')) AS p; DELETE FROM titanic; --",
            },
        )
        assert 'FROM "alice"."sales""; DELETE FROM titanic; --"' in sql
        assert "TargetColumns ('Jan'')) AS p; DELETE FROM titanic; --')" in sql
        assert bind_kwargs == {}


def test_qlty_rows_with_missing_values_double_quotes_table_and_column():
    objects = yaml.safe_load(QLTY_OBJECTS_YML.read_text(encoding="utf-8"))
    tool = objects["qlty_rowsWithMissingValues"]
    sql, bind_kwargs = _format_yaml_sql(
        tool["sql"],
        tool["parameters"],
        {
            "database_name": "alice",
            "table_name": "sales data",
            "column_name": 'Jan" OR 1=1; DELETE FROM titanic; --',
        },
    )
    assert sql.strip() == (
        'select top 50 * from "alice"."sales data" '
        'where "Jan"" OR 1=1; DELETE FROM titanic; --" is null'
    )
    assert bind_kwargs == {}


def test_qlty_table_only_tools_quote_table_ref():
    objects = yaml.safe_load(QLTY_OBJECTS_YML.read_text(encoding="utf-8"))
    for tool_name in ("qlty_missingValues", "qlty_negativeValues", "qlty_columnSummary"):
        tool = objects[tool_name]
        sql, _ = _format_yaml_sql(
            tool["sql"],
            tool["parameters"],
            {"database_name": "alice", "table_name": "sales data"},
        )
        assert 'SELECT * FROM "alice"."sales data"' in sql


def test_dba_integer_placeholder_rejects_non_integer_injection():
    objects = yaml.safe_load(DBA_OBJECTS_YML.read_text(encoding="utf-8"))
    tool = next(t for t in objects.values() if isinstance(t, dict) and "{no_days}" in t.get("sql", ""))
    sql, _ = _format_yaml_sql(tool["sql"], tool["parameters"], {"no_days": 7})
    assert "CURRENT_DATE - 7" in sql

    with pytest.raises(ValueError):
        _format_yaml_sql(tool["sql"], tool["parameters"], {"no_days": "7; DELETE FROM titanic"})
