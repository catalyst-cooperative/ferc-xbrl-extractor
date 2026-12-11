"""Define structures for creating a datapackage descriptor."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from functools import cached_property
from typing import Any, Literal

import pandas as pd
import pydantic
import stringcase
from pydantic import BaseModel

from ferc_xbrl_extractor.helpers import get_logger
from ferc_xbrl_extractor.instance import Instance
from ferc_xbrl_extractor.taxonomy import Concept, LinkRole, Taxonomy

logger: logging.Logger = get_logger(__name__)


class Field(BaseModel):
    """A generic field descriptor, as per Frictionless Data specs.

    See https://specs.frictionlessdata.io/table-schema/#field-descriptors.
    """

    name: str
    title: str
    type_: str = pydantic.Field(alias="type", default="string")
    format_: str = pydantic.Field(alias="format", default="default")
    description: str

    @classmethod
    def from_concept(cls, concept: Concept) -> Field:
        """Construct a Field from an XBRL Concept.

        Args:
            concept: XBRL Concept used to create a Field.
        """
        return cls(
            name=stringcase.snakecase(concept.name),
            title=concept.standard_label,
            type=concept.type_.get_schema_type(),
            description=concept.documentation.strip(),
        )

    def __hash__(self):
        """Implement hash method to allow creating sets of Fields."""
        # Names should be unique, so that's all that is needed for a hash
        return hash(self.name)


ENTITY_ID: Field = Field(
    name="entity_id",
    title="Entity Identifier",
    type="string",
    description="Unique identifier of respondent",
)
"""
Field representing an entity ID (Present in all tables).
"""

FILING_NAME: Field = Field(
    name="filing_name", title="Filing Name", type="string", description="Name of filing"
)
"""
Field representing the filing name (Present in all tables).
"""

PUBLICATION_TIME: Field = Field(
    name="publication_time",
    title="Publication Time",
    type="date",
    description="Time the filing was made available on the FERC RSS feed.",
)
"""
Field representing the publication time (injected into all tables).
"""

START_DATE: Field = Field(
    name="start_date",
    title="Start Date",
    type="date",
    description="Start date of report period",
)
"""
Field representing start date (Present in all duration tables).
"""

END_DATE: Field = Field(
    name="end_date",
    title="End Date",
    type="date",
    description="End date of report period",
)
"""
Field representing end date (Present in all duration tables).
"""

INSTANT_DATE: Field = Field(
    name="date", title="Instant Date", type="date", description="Date of instant period"
)
"""
Field representing an instant date (Present in all instant tables).
"""

DURATION_COLUMNS = [ENTITY_ID, FILING_NAME, PUBLICATION_TIME, START_DATE, END_DATE]
"""
Fields common to all duration tables.
"""

INSTANT_COLUMNS = [ENTITY_ID, FILING_NAME, PUBLICATION_TIME, INSTANT_DATE]
"""
Fields common to all instant tables.
"""


FIELD_TO_PANDAS: dict[str, str] = {
    "string": "string",
    "number": "Float64",
    "integer": "Int64",
    "boolean": "boolean",
    "date": "string",
    "duration": "string",
    "year": "Int64",
}
"""
Pandas data type by schema field type (Data Package `field.type`).
"""

CONVERT_DTYPES: dict[str, Callable] = {
    "string": str,
    "integer": int,
    "year": int,
    "number": float,
    "boolean": bool,
    "duration": str,
    "date": str,
}
"""
Map callables to schema field type to convert parsed values (Data Package `field.type`).
"""

TABLE_NAME_PATTERN: re.Pattern[str] = re.compile(
    r"(.+)\s+-\s+Schedule\s+-\s+(.*)", re.IGNORECASE
)
"""
Simple regex pattern used to clean up table names.
"""

UPPERCASE_WORD_PATTERN: re.Pattern[str] = re.compile("[^A-Z][A-Z]([A-Z]+)")
"""
Regex pattern to find fully uppercase words.

There are several tables in the FERC taxonomy that contain completely uppercase words,
which make converting to snakecase difficult.
"""


def _get_fields_from_concepts(
    concept: Concept, period_type: str
) -> tuple[list[Field], list[Field]]:
    """Traverse concept tree to get columns and axes that will be used in output table.

    A 'fact table' in XBRL arranges Concepts into a a tree where the leaf nodes are
    individual facts that will become columns in the output tables. Axes are used to
    identify context of each fact, and will become a part of the primary key in the
    output table.

    Args:
        concept: The root concept of the tree.
        period_type: Period type of current table (only return columns with corresponding
                     period type).

    Returns:
        axes: Axes in table (become part of primary key).
        columns: List of fields in table.
    """
    # There are occasionally duplicate concepts in a tree, which are only used for
    # rendering a form. Dicts with None values serve as ordered sets to remove them:
    # dicts preserve insertion order, so columns follow the taxonomy, which mirrors the
    # layout of the FERC form and keeps related values (e.g. parts and their total)
    # together. A set's order changes between runs, and sorting would scatter them.
    axes: dict[Field, None] = {}
    columns: dict[Field, None] = {}

    # Loop through all child concepts of root concept
    for item in concept.child_concepts:
        # If the concept ends with 'Axis' it represents an XBRL Axis
        # Axes all become part of the table's primary key
        if item.name.endswith("Axis"):
            axes[Field.from_concept(item)] = None

        # If child concept has children of it's own recursively traverse subtree
        elif len(item.child_concepts) > 0:
            subtree_axes, subtree_columns = _get_fields_from_concepts(item, period_type)
            axes.update(dict.fromkeys(subtree_axes))
            columns.update(dict.fromkeys(subtree_columns))

        # Add any columns with desired period_type
        else:
            if item.period_type == period_type:
                columns[Field.from_concept(item)] = None

    # Axes are sorted because they form the primary key, which has to match between
    # taxonomy versions. Other columns follow the order of the taxonomy.
    return sorted(axes, key=lambda axis: axis.name), list(columns)


def _lowercase_words(name: str) -> str:
    """Convert fully uppercase words so only first letter is uppercase.

    Pattern finds uppercase characters that are immediately preceded by
    an uppercase character. Later when the name is converted to snakecase,
    an underscore would be inserted between each of these characters if this
    conversion is not performed.
    """
    matches = UPPERCASE_WORD_PATTERN.findall(name)
    for upper in matches:
        name = name.replace(upper, upper.lower())

    return name


def clean_table_names(name: str) -> str | None:
    """Function to clean table names.

    Args:
        name: Unprocessed table name.

    Returns:
        table_name: Cleaned table name or None if table name doesn't match expected
                    pattern.
    """
    name = _lowercase_words(name)
    m = TABLE_NAME_PATTERN.match(name)
    if not m:
        # Some taxnomies have a table that lists deprecated items. Ignore these tables
        if "Deprecated" in name:
            return None
        raise RuntimeError(f"Error could not parse table name: '{name}'.")

    # Rearrange name to be {table_name}_{page_number}
    table_name = f"{m.group(2)}_{m.group(1)}"

    # Convert to snakecase
    table_name = stringcase.snakecase(table_name)

    # Remove all special characters
    table_name = re.sub(r"\W", "", table_name)

    # The conversion to snakecase leaves some names with multiple underscores in a row
    table_name = re.sub(r"_(_+)", "_", table_name)

    return table_name


class Schema(BaseModel):
    """A generic table schema, as per Frictionless Data specs.

    See https://specs.frictionlessdata.io/table-schema/.
    """

    fields: list[Field]
    primary_key: list[str]

    @classmethod
    def from_concept_tree(cls, concept: Concept, period_type: str) -> Schema:
        """Deduce schema from concept tree.

        Traverse Concept tree to get columns that should comprise output table.
        Concepts with names ending in 'Axis' will become a part of the composite
        primary key for each table. Tables with a duration period type will also
        have the columns 'entity_id', 'filing_name', 'start_date', and 'end_date' in
        their primary key, while tables with 'instant' period type will include
        'entity_id', 'filing_name', and 'date'. The remaining columns will come from
        leaf nodes in the concept graph.

        Args:
            concept: Root concept of concept tree.
            period_type: Period type of table.
        """
        axes, columns = _get_fields_from_concepts(concept, period_type)
        if period_type == "duration":
            primary_key_columns = DURATION_COLUMNS + axes
        else:
            primary_key_columns = INSTANT_COLUMNS + axes

        fields = primary_key_columns + columns
        primary_key = [field.name for field in primary_key_columns]

        return cls(fields=fields, primary_key=primary_key)


class Dialect(BaseModel):
    """Dialect used for frictionless SQL resources."""

    table: str


class Resource(BaseModel):
    """A generic tabular data resource, as per Frictionless Data specs.

    See https://specs.frictionlessdata.io/data-resource.
    """

    path: str
    profile: str = "tabular-data-resource"
    name: str
    dialect: Dialect
    title: str
    description: str
    format_: str = pydantic.Field(alias="format", default="sqlite")
    mediatype: str = "application/vnd.sqlite3"
    schema_: Schema = pydantic.Field(alias="schema")

    @classmethod
    def from_link_role(
        cls, fact_table: LinkRole, period_type: str, db_uri: str
    ) -> Resource | None:
        """Generate a Resource from a fact table (defined by a LinkRole).

        If the fact table is empty, i.e. there are no data columns, return None.

        Args:
            fact_table: Link role which defines a fact table.
            period_type: Period type of table.
            db_uri: Path to database required for a Frictionless resource.
        """
        cleaned_name = clean_table_names(fact_table.definition)

        if not cleaned_name:
            return None

        name = f"{cleaned_name}_{period_type}"

        # check if there are no columns, if none don't make a resource
        _, columns = _get_fields_from_concepts(fact_table.concepts, period_type)
        resource_schema = None
        if columns:
            resource_schema = cls(
                path=db_uri,
                name=name,
                dialect=Dialect(table=name),
                title=f"{fact_table.definition} - {period_type}",
                description=fact_table.concepts.documentation,
                schema=Schema.from_concept_tree(fact_table.concepts, period_type),
            )

        return resource_schema

    def get_period_type(self) -> Literal["instant", "duration"]:
        """Helper function to get period type from schema."""
        period_type = "instant" if "date" in self.schema_.primary_key else "duration"
        return period_type

    def merge_resources(self, other: Resource, other_version: str) -> Resource:
        """Merge same resource from multiple taxonomies.

        This method attempts to merge resource definitions from multiple taxonomies
        creating a unified schema for the table in question. It does this by first
        comparing the primary keys of the two tables. If the primary keys aren't
        exactly the same it will raise an error. For the remaining columns, this
        method will check if there are any that are new or missing in ``other``.
        New columns will be added to the tables schema, and missing columns will
        be logged, but remain in the schema.
        """
        if self.schema_.primary_key != other.schema_.primary_key:
            raise RuntimeError(
                f"Can't merge resource {self.name} when versions have incompatible schemas"
            )
        original_fields = {field.name for field in self.schema_.fields}
        other_fields = {field.name for field in other.schema_.fields}

        if missing_fields := original_fields - other_fields:
            logger.warning(
                f"The following fields were removed from table {self.name} "
                f"in taxonomy version {other_version}: {missing_fields}"
            )

        fields = self.schema_.fields
        if new_fields := other_fields - original_fields:
            logger.warning(
                f"The following fields were added to table {self.name} "
                f"in taxonomy version {other_version}: {new_fields}"
            )
            # Add new fields to schema
            fields += [
                field for field in other.schema_.fields if field.name in new_fields
            ]
        # Return resource with updated schema
        return self.model_copy(
            update={
                "schema": Schema(primary_key=self.schema_.primary_key, fields=fields)
            }
        )


class FactTable:
    """Class to handle constructing a dataframe from an XBRL fact table.

    Structure of the dataframe is defined by the XBRL taxonomy. Facts and contexts
    parsed from an individual XBRL filing are then used to populate the dataframe
    with relevant data.
    """

    def __init__(self, schema: Schema, period_type: str):
        """Create FactTable and prepare for constructing dataframe."""
        self.schema: Schema = schema
        # Map column names to function to convert parsed values
        self.columns: dict[str, str] = {
            field.name: field.type_ for field in schema.fields
        }
        self.axes: list[str] = [
            name for name in schema.primary_key if name.endswith("axis")
        ]
        self.data_columns: list[str] = [
            field.name
            for field in schema.fields
            if field.name not in schema.primary_key
        ]
        self.instant: bool = period_type == "instant"

    @cached_property
    def _dtypes(self) -> dict[str, str]:
        return {name: FIELD_TO_PANDAS[dtype] for name, dtype in self.columns.items()}

    @cached_property
    def _empty_dataframe(self) -> pd.DataFrame:
        # Untyped (object) columns would override the types of other filings' data
        # when concatenated with it.
        return (
            pd.DataFrame(columns=list(self.columns))
            .astype(self._dtypes)
            .set_index(self.schema.primary_key)
        )

    def construct_dataframe(self, instance: Instance) -> pd.DataFrame:
        """Construct dataframe from a parsed XBRL instance.

        Args:
            instance: Parsed XBRL instance used to construct dataframe.
        """
        raw_facts = list(
            instance.get_facts(self.instant, self.data_columns, self.schema.primary_key)
        )
        instance.used_fact_ids |= {f.f_id() for f in raw_facts}

        if not raw_facts:
            return self._empty_dataframe.copy()

        fact_index = ["c_id", "name"]
        facts = (
            pd.DataFrame(
                {
                    "c_id": fact.c_id,
                    "name": fact.name,
                    "value": CONVERT_DTYPES[self.columns[fact.name]](fact.value),
                }
                for fact in raw_facts
            )
            .drop_duplicates()  # drop exact duplicates, before dropping fuzzy duplicates
            .set_index(fact_index)
            .pipe(fuzzy_dedup)["value"]
            .unstack("name")
            .reindex(columns=self.data_columns)
        )

        facts["publication_time"] = instance.publication_time

        # Building this via DataFrame.from_records() instead of
        # `facts.index.to_series().apply(lambda c_id: pd.Series(...))` avoids
        # constructing one pd.Series per row -- profiling showed that per-row
        # apply() accounting for ~20% of total extraction time, since it runs
        # once per context per fact table per filing.
        contexts = pd.DataFrame.from_records(
            [
                instance.contexts[c_id].as_primary_key(instance.filing_name, self.axes)
                for c_id in facts.index
            ],
            index=facts.index,
        )

        return (
            contexts.join(facts)
            .astype(self._dtypes)
            .set_index(self.schema.primary_key)
            .dropna(how="all")
        )


class Datapackage(BaseModel):
    """A generic Data Package, as per Frictionless Data specs.

    See https://specs.frictionlessdata.io/data-package.
    """

    profile: str = "tabular-data-package"
    name: str
    title: str = "Ferc1 data extracted from XBRL filings"
    resources: list[Resource]

    @classmethod
    def from_taxonomies(
        cls, taxonomies: dict[str, Taxonomy], db_uri: str, form_number: int = 1
    ) -> Datapackage:
        """Construct a Datapackage from parsed XBRL taxonomies.

        FERC regularly releases new versions of their XBRL taxonomies, meaning
        data from different years conforms to slightly different structures. This
        method will attempt to merge these taxonomy versions into a single unified
        schema defined in a Datapackage descriptor.

        The exact logic for merging taxonomies is as follows. First, the oldest
        available taxonomy is used to construct a baseline datapackage descriptor.
        Next, it will parse subsequent versions and compare the set of tables
        found with the baseline. New tables will be added to the schema, removed
        tables will simply be logged but remain in the schema, and tables in both
        versions will do a deeper column level comparison. For more info on the table
        comparison, see ``Resource.merge_resources``.

        Args:
            taxonomies: List of taxonomies to merge into a Datapackage.
            db_uri: Path to database required for a Frictionless resource.
            form_number: FERC form number used for datapackage name.
        """
        resources = {}
        logger.info("Attempting to merge taxonomies into a single datapackage.")
        # Iterate through taxonomies in order of release and attempt to merge
        for i, (taxonomy_version, taxonomy) in enumerate(sorted(taxonomies.items())):
            baseline_resources = set(resources.keys())
            new_resources = set()
            for role in taxonomy.roles:
                for period_type in ["duration", "instant"]:
                    if resource := Resource.from_link_role(role, period_type, db_uri):
                        new_resources.add(resource.name)
                        if resource.name not in resources:
                            # All resources will be new when parsing first taxonomy
                            if i > 0:
                                logger.warning(
                                    f"Resource {resource.name} is new in {taxonomy_version}"
                                )
                            # Add new table to schema
                            resources[resource.name] = resource
                        else:
                            # Merge tables in both versions of taxonomy
                            resources[resource.name] = resources[
                                resource.name
                            ].merge_resources(resource, taxonomy_version)
            if missing_resources := baseline_resources - new_resources:
                logger.warning(
                    f"The following resources were removed in {taxonomy_version}: {missing_resources}"
                )

        return cls(
            resources=list(resources.values()), name=f"ferc{form_number}-extracted-xbrl"
        )

    def get_fact_tables(
        self, filter_tables: set[str] | None = None
    ) -> dict[str, FactTable]:
        """Use schema's defined in datapackage resources to construct FactTables.

        Args:
            filter_tables: Optionally specify the set of tables to extract.
                If None, all possible tables will be extracted.
        """
        if filter_tables:
            filtered_resources = (r for r in self.resources if r.name in filter_tables)
        else:
            filtered_resources = self.resources
        return {
            resource.name: FactTable(resource.schema_, resource.get_period_type())
            for resource in filtered_resources
        }


def fuzzy_dedup(df: pd.DataFrame) -> pd.DataFrame:
    """Deduplicate a 1-column dataframe with numbers that are close in value.

    We pick the number with the highest precision, up to a max precision of 6
    digits after the decimal point.

    If we get passed duplicated str values, or non-numeric values at all, we
    raise a ValueError - though we can add more code here to handle specific
    cases if we need to.

    Args:
        df: the dataframe to be deduplicated.
    """
    duplicated = df.index.duplicated(keep=False)

    def resolve_conflict(series: pd.Series, max_precision=6) -> Any:
        typed = series.convert_dtypes()
        if pd.api.types.is_numeric_dtype(typed):
            for precision in range(max_precision):
                at_least_this_precise = typed.round(precision) != typed
                if len(typed[at_least_this_precise]) == 1:
                    return typed[at_least_this_precise].iloc[0]
        raise ValueError(
            f"Fact {':'.join(series.index.to_numpy()[0])} has values {series.to_numpy()}"
        )

    resolved = df[duplicated].groupby(df.index.names).aggregate(resolve_conflict)
    return pd.concat([df[~duplicated], resolved]).sort_index()
