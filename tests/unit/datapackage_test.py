"""Test XBRL extraction interface."""

import datetime
import logging

import pandas as pd
import pytest

from ferc_xbrl_extractor.datapackage import (
    Dialect,
    FactTable,
    Field,
    Resource,
    Schema,
    clean_table_names,
    fuzzy_dedup,
)
from ferc_xbrl_extractor.instance import Fact, Instance
from ferc_xbrl_extractor.taxonomy import LinkRole

logger = logging.getLogger(__name__)


def _make_resource(schema: Schema) -> Resource:
    return Resource(
        path="db",
        name="table",
        dialect=Dialect(table="table"),
        title="Table",
        description="A table",
        schema=schema,
    )


@pytest.mark.parametrize(
    "link_role,duration_column_names,instant_column_names",
    [
        (
            {
                "role": "https://example.com",
                "definition": "001 - Schedule - Example Link Role",
                "concepts": {
                    "name": "test_concept",
                    "standard_label": "generic label",
                    "documentation": "Test concept.",
                    "type": {
                        "name": "type",
                        "base": "string",
                    },
                    "period_type": "duration",
                    "child_concepts": [
                        {
                            "name": "TestAxis",
                            "standard_label": "generic label",
                            "documentation": "Concept to test Axis",
                            "type": {
                                "name": "type",
                                "base": "string",
                            },
                            "period_type": "duration",
                            "child_concepts": [],
                        },
                        {
                            "name": "DurationConcept",
                            "standard_label": "generic label",
                            "documentation": "Test a generic duration column.",
                            "type": {"name": "type", "base": "string"},
                            "period_type": "duration",
                            "child_concepts": [],
                        },
                        {
                            "name": "DurationConceptInt",
                            "standard_label": "generic label",
                            "documentation": "Test a duration column with int type.",
                            "type": {"name": "type", "base": "integer"},
                            "period_type": "duration",
                            "child_concepts": [],
                        },
                        {
                            "name": "InstantConcept",
                            "standard_label": "generic label",
                            "documentation": "Test a generic instant column.",
                            "type": {"name": "type", "base": "string"},
                            "period_type": "instant",
                            "child_concepts": [],
                        },
                        {
                            "name": "ConceptContainer",
                            "standard_label": "generic label",
                            "documentation": "Test a concept with child concepts.",
                            "type": {"name": "type", "base": "string"},
                            "period_type": "instant",
                            "child_concepts": [
                                {
                                    "name": "ChildConcept",
                                    "standard_label": "generic label",
                                    "documentation": "Test child concept.",
                                    "type": {"name": "type", "base": "gyear"},
                                    "period_type": "instant",
                                    "child_concepts": [],
                                },
                            ],
                        },
                        {
                            "name": "ConceptBool",
                            "standard_label": "generic label",
                            "documentation": "Test a column with bool type.",
                            "type": {"name": "type", "base": "boolean"},
                            "period_type": "instant",
                            "child_concepts": [],
                        },
                    ],
                },
            },
            {
                "entity_id",
                "filing_name",
                "publication_time",
                "start_date",
                "end_date",
                "test_axis",
                "duration_concept",
                "duration_concept_int",
            },
            {
                "entity_id",
                "filing_name",
                "publication_time",
                "date",
                "test_axis",
                "instant_concept",
                "child_concept",
                "concept_bool",
            },
        )
    ],
)
def test_columns_from_concepts(link_role, duration_column_names, instant_column_names):
    """Test creation of column dictionary from concept tree."""
    link_role = LinkRole(**link_role)
    duration_resource = Resource.from_link_role(link_role, "duration", "test_path")
    instant_resource = Resource.from_link_role(link_role, "instant", "test_path")
    assert duration_resource is not None
    assert instant_resource is not None

    # Verify column names are correct
    duration_columns = {field.name: field for field in duration_resource.schema_.fields}
    instant_columns = {field.name: field for field in instant_resource.schema_.fields}

    assert duration_column_names == set(duration_columns.keys())
    assert instant_column_names == set(instant_columns.keys())

    # Verify data types -- indexing (rather than .get()) so a missing key raises
    # instead of silently comparing None, and so the type isn't Optional.
    assert duration_columns["duration_concept"].type_ == "string"
    assert duration_columns["duration_concept_int"].type_ == "integer"

    assert instant_columns["instant_concept"].type_ == "string"
    assert instant_columns["child_concept"].type_ == "year"
    assert instant_columns["concept_bool"].type_ == "boolean"


def test_fuzzy_dedup():
    fact_index = ["c_id", "name"]
    df = pd.DataFrame(
        [
            {"c_id": "a", "name": "cost", "value": 1.0},
            {"c_id": "a", "name": "cost", "value": 1.1},
            {"c_id": "a", "name": "job", "value": "accountant"},
            {"c_id": "b", "name": "cost", "value": 2.0},
            {"c_id": "b", "name": "cost", "value": 2.1},
            {"c_id": "b", "name": "cost", "value": 2.15},
            {"c_id": "b", "name": "job", "value": "Councilor"},
            {"c_id": "c", "name": "cost", "value": 3.0},
            {"c_id": "c", "name": "job", "value": "custodian"},
        ]
    ).set_index(fact_index)
    expected = pd.DataFrame(
        [
            {"c_id": "a", "name": "cost", "value": 1.1},
            {"c_id": "a", "name": "job", "value": "accountant"},
            {"c_id": "b", "name": "cost", "value": 2.15},
            {"c_id": "b", "name": "job", "value": "Councilor"},
            {"c_id": "c", "name": "cost", "value": 3.0},
            {"c_id": "c", "name": "job", "value": "custodian"},
        ]
    ).set_index(fact_index)

    pd.testing.assert_frame_equal(fuzzy_dedup(df), expected)


def test_fuzzy_dedup_failed_to_resolve():
    fact_index = ["c_id", "name"]
    df = pd.DataFrame(
        [
            {"c_id": "a", "name": "cost", "value": 1.1},
            {"c_id": "a", "name": "cost", "value": 1.2},
            {"c_id": "a", "name": "job", "value": "accountant"},
        ]
    ).set_index(fact_index)

    with pytest.raises(ValueError, match=r"Fact a:cost has values.*1.1.*1.2"):
        fuzzy_dedup(df)

    df = pd.DataFrame(
        [
            {"c_id": "a", "name": "cost", "value": 1.1},
            {"c_id": "a", "name": "job", "value": "accountant"},
            {"c_id": "a", "name": "job", "value": "pringle"},
        ]
    ).set_index(fact_index)

    with pytest.raises(
        ValueError, match=r"Fact a:job has values.*'accountant'.*'pringle'.*"
    ):
        fuzzy_dedup(df)


@pytest.mark.parametrize(
    "input_name,cleaned_name,is_bad",
    [
        ("001 - Schedule - Test Table Name", "test_table_name_001", False),
        ("002 - schedule - Lowercase Table Name", "lowercase_table_name_002", False),
        (
            "003 -    Schedule  - Weird Space Table Name",
            "weird_space_table_name_003",
            False,
        ),
        ("004 - Deprecated - Deprecated Table Name", None, False),
        ("005 - Bad - Bad Table Name", None, True),
    ],
)
def test_clean_table_names(input_name: str, cleaned_name: str | None, is_bad: bool):
    """Test clean_table_names method."""
    if is_bad:
        with pytest.raises(RuntimeError):
            clean_table_names(input_name)
    else:
        assert clean_table_names(input_name) == cleaned_name


def test_merge_resources_rejects_incompatible_primary_keys():
    """Resource.merge_resources() rejects tables with mismatched primary keys.

    This can happen if a table's structure changed enough between taxonomy
    versions that its primary key itself differs, which isn't something we can
    meaningfully merge.
    """
    schema_a = Schema(
        primary_key=["date"],
        fields=[Field(name="date", title="Date", description="date")],
    )
    schema_b = Schema(
        primary_key=["date", "extra_axis"],
        fields=[
            Field(name="date", title="Date", description="date"),
            Field(name="extra_axis", title="Extra Axis", description="extra"),
        ],
    )
    resource_a = _make_resource(schema_a)
    resource_b = _make_resource(schema_b)

    with pytest.raises(RuntimeError, match="incompatible schemas"):
        resource_a.merge_resources(resource_b, other_version="form-1-2023-01-01.zip")


def test_construct_dataframe_with_no_matching_facts():
    """FactTable.construct_dataframe() handles an instance with no matching facts.

    Returns an empty, but correctly shaped (indexed on the primary key) dataframe,
    rather than erroring.
    """
    schema = Schema(
        primary_key=["date"],
        fields=[Field(name="date", title="Date", description="date")],
    )
    fact_table = FactTable(schema=schema, period_type="instant")

    instance = Instance(
        contexts={},
        instant_facts={},
        duration_facts={
            "report_date": [
                Fact(name="report_date", c_id="context_1", value="2022-08-12")
            ]
        },
        filing_name="test_instance",
        taxonomy_version="form-1-2022-01-01.zip",
        publication_time=datetime.datetime(2023, 10, 20, 0, 1, 2),
    )

    df = fact_table.construct_dataframe(instance)

    assert df.empty
    assert df.index.names == ["date"]


def _concept(name: str, children: list | None = None) -> dict:
    return {
        "name": name,
        "standard_label": "label",
        "documentation": "documentation",
        "type": {"name": "type", "base": "string"},
        "period_type": "duration",
        "child_concepts": children or [],
    }


def test_schema_column_order_is_repeatable():
    """Columns follow the taxonomy and axes are sorted, whatever the hash seed.

    Columns used to be collected in sets, so their order changed between runs.
    """
    names = [f"column_{i}" for i in range(20)]
    tree = _concept(
        "root",
        [_concept("ZuluAxis"), _concept("AlphaAxis")]
        + [_concept(name) for name in names[:10]]
        # A nested subtree, which repeats an earlier column
        + [_concept("subtree", [_concept(name) for name in [names[0], *names[10:]]])],
    )
    role = LinkRole.model_validate(
        {
            "role": "https://example.com",
            "definition": "001 - Schedule - Example",
            "concepts": tree,
        }
    )

    schema = Schema.from_concept_tree(role.concepts, "duration")

    columns = [field.name for field in schema.fields]
    assert schema.primary_key[-2:] == ["alpha_axis", "zulu_axis"]
    assert columns[len(schema.primary_key) :] == names


def test_concat_with_empty_dataframe_keeps_types():
    """A filing without data for a table doesn't change the table's column types."""
    schema = Schema(
        primary_key=["date"],
        fields=[
            Field(name="date", title="Date", type="date", description="Date"),
            Field(name="count", title="Count", type="integer", description="Count"),
        ],
    )
    fact_table = FactTable(schema, "instant")
    instance = Instance(
        contexts={},
        instant_facts={"count": []},
        duration_facts={
            "report_date": [Fact(name="report_date", c_id="c", value="2022-01-01")]
        },
        filing_name="filing",
        publication_time=datetime.datetime(2022, 1, 1),
        taxonomy_version="2022-01-01",
    )
    filled = pd.DataFrame(
        {"date": pd.array(["2022-01-01"], dtype="string"), "count": [5]}
    ).astype({"count": "Int64"})

    combined = pd.concat(
        [fact_table.construct_dataframe(instance), filled.set_index("date")]
    )

    assert combined["count"].dtype == "Int64"
