"""Test datapackage descriptor from taxonomy."""

import datetime
import io
import zipfile
from pathlib import Path
from typing import BinaryIO, cast

import pandas as pd
import pytest
from frictionless import Package

from ferc_xbrl_extractor import arelle_interface
from ferc_xbrl_extractor.datapackage import (
    DURATION_COLUMNS,
    INSTANT_COLUMNS,
    Datapackage,
    FactTable,
    Field,
    Schema,
)
from ferc_xbrl_extractor.instance import InstanceBuilder
from ferc_xbrl_extractor.taxonomy import Taxonomy


def test_datapackage_generation(test_dir, data_dir):
    """Test that datapackage descriptor is valid."""
    taxonomies = {}
    for version, entry_point in [
        (
            "form-1-2022-01-01.zip",
            "taxonomy/form1/2022-01-01/form/form1/form-1_2022-01-01.xsd",
        ),
        (
            "form-1-2023-11-01.zip",
            "taxonomy/form1/2023-11-01/form/form1/form-1_2023-11-01.xsd",
        ),
    ]:
        with (
            zipfile.ZipFile(data_dir / "ferc1-xbrl-taxonomies.zip") as archive,
            archive.open(version, mode="r") as f,
        ):
            taxonomies[version] = Taxonomy.from_source(
                # ZipFile.open() is typed IO[bytes] in typeshed, but the ZipExtFile
                # it actually returns satisfies BinaryIO at runtime.
                cast(BinaryIO, f),
                entry_point=Path(entry_point),
            )
    datapackage = Datapackage.from_taxonomies(taxonomies, "sqlite:///test_db.sqlite")

    filter_tables = {
        "identification_001_duration",
        "energy_storage_operations_small_plants_419_duration",
    }
    filtered_tables = datapackage.get_fact_tables(filter_tables=filter_tables)
    assert set(filtered_tables.keys()) == filter_tables

    all_tables = datapackage.get_fact_tables()

    # 255 was just the value we had - this assertion is more of a regression
    # test than a normative statement
    assert len(all_tables) == 255

    assert Package.validate_descriptor(datapackage.model_dump(by_alias=True))


def test_taxonomy_from_source_accepts_path(tmp_path, data_dir):
    """Taxonomy.from_source() also accepts a bare Path, not just an open file.

    Every other caller in this repo already has an open file object in hand
    (from a zip archive being processed elsewhere) and uses that, so this
    branch -- reading the whole archive into memory itself -- isn't otherwise
    exercised. ferc1-xbrl-taxonomies.zip is a zip-of-zips (one per taxonomy
    version), so extract the specific per-version zip to a real file on disk
    first, since that's the granularity from_source() actually expects.
    """
    version = "form-1-2022-01-01.zip"
    with zipfile.ZipFile(data_dir / "ferc1-xbrl-taxonomies.zip") as archive:
        taxonomy_zip_path = tmp_path / version
        taxonomy_zip_path.write_bytes(archive.read(version))

    taxonomy = Taxonomy.from_source(
        taxonomy_zip_path,
        entry_point=Path("taxonomy/form1/2022-01-01/form/form1/form-1_2022-01-01.xsd"),
    )

    assert len(taxonomy.roles) > 0


def _create_schema(instant=True, axes=None):
    if not axes:
        axes = []

    axes = [Field(name=axis, title="", description="") for axis in axes]

    default_cols = INSTANT_COLUMNS if instant else DURATION_COLUMNS

    primary_key = [
        *[col.name for col in default_cols],
        *[col.name for col in axes],
    ]
    return Schema(
        fields=[
            *default_cols,
            *axes,
            Field(name="column_one", title="", description=""),
            Field(name="column_two", title="", description=""),
            Field(name="null_col", title="", description=""),
        ],
        primary_key=primary_key,
    )


@pytest.mark.parametrize(
    "table_schema,period,df",
    [
        (
            _create_schema(instant=False),
            "duration",
            pd.read_csv(
                io.StringIO(
                    "c_id,entity_id,filing_name,publication_time,start_date,end_date,column_one,column_two,null_col\n"
                    'cid_1,EID1,filing,2023-01-01T00:00:01,2021-01-01,2021-12-31,"value 1","value 2",\n'
                    'cid_4,EID1,filing,2023-01-01T00:00:01,2020-01-01,2020-12-31,"value 3","value 4",\n'
                ),
                dtype="string",
                parse_dates=["publication_time"],
            ),
        ),
        (
            _create_schema(instant=False, axes=["dimension_one_axis"]),
            "duration",
            pd.read_csv(
                io.StringIO(
                    "c_id,entity_id,filing_name,publication_time,start_date,end_date,dimension_one_axis,column_one,column_two,null_col\n"
                    'cid_1,EID1,filing,2023-01-01T00:00:01,2021-01-01,2021-12-31,total,"value 1","value 2",\n'
                    'cid_4,EID1,filing,2023-01-01T00:00:01,2020-01-01,2020-12-31,total,"value 3","value 4",\n'
                    'cid_5,EID1,filing,2023-01-01T00:00:01,2020-01-01,2020-12-31,"Dim 1 Value","value 9","value 10",\n'
                ),
                dtype="string",
                parse_dates=["publication_time"],
            ),
        ),
        (
            _create_schema(axes=["dimension_one_axis", "dimension_two_axis"]),
            "instant",
            pd.read_csv(
                io.StringIO(
                    "c_id,entity_id,filing_name,publication_time,date,dimension_one_axis,dimension_two_axis,column_one,column_two,null_col\n"
                    'cid_2,EID1,filing,2023-01-01T00:00:01,2021-12-31,total,total,"value 5","value 6",\n'
                    'cid_3,EID1,filing,2023-01-01T00:00:01,2021-12-31,"Dim 1 Value","ferc:Dimension2Value","value 7","value 8",\n'
                ),
                dtype="string",
                parse_dates=["publication_time"],
            ),
        ),
    ],
)
def test_construct_dataframe(table_schema, period, df, in_memory_filing):
    """Test dataframe construction."""
    instance_builder = InstanceBuilder(
        in_memory_filing,
        "filing",
        publication_time=datetime.datetime(2023, 1, 1, 0, 0, 1),
        taxonomy_version="form-1-2022-01-01.zip",
    )
    instance = instance_builder.parse()

    fact_table = FactTable(table_schema, period)

    constructed_df = fact_table.construct_dataframe(instance).reset_index()

    expected_df = (
        df.set_index(table_schema.primary_key)
        .drop("c_id", axis="columns")
        .reset_index()
    )
    expected_df = expected_df.astype({"publication_time": "string"})
    pd.testing.assert_frame_equal(expected_df, constructed_df)


def test_taxonomy_from_source_closes_arelle_objects(tmp_path, data_dir, mocker):
    """Taxonomy.from_source() closes its Arelle model and controller when done."""
    model_close = mocker.spy(arelle_interface.ModelXbrl.ModelXbrl, "close")
    cntlr_close = mocker.spy(arelle_interface.Cntlr.Cntlr, "close")
    version = "form-1-2022-01-01.zip"
    with zipfile.ZipFile(data_dir / "ferc1-xbrl-taxonomies.zip") as archive:
        taxonomy_zip_path = tmp_path / version
        taxonomy_zip_path.write_bytes(archive.read(version))

    Taxonomy.from_source(
        taxonomy_zip_path,
        entry_point=Path("taxonomy/form1/2022-01-01/form/form1/form-1_2022-01-01.xsd"),
    )

    model_close.assert_called_once()
    cntlr_close.assert_called_once()
