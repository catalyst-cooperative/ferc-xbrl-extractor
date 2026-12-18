"""Check that the taxonomies bundled as test data are complete and valid.

A taxonomy archived while FERC's firewall was rejecting requests can hold "Request
Rejected" pages in place of schemas and linkbases. Arelle drops those documents without
an error, and tables silently vanish from the extracted output.
"""

import io
import re
import zipfile

from ferc_xbrl_extractor.arelle_interface import load_validated_taxonomy_from_archive

FORMS = ["ferc1", "ferc2", "ferc6", "ferc60", "ferc714"]
ENTRY_POINT = re.compile(r"/form-\d+_\d{4}-\d\d-\d\d\.xsd$")


def _taxonomies(data_dir):
    """List every (archive name, taxonomy version, zip bytes, entry point) bundled."""
    found = []
    for form in FORMS:
        archive_path = data_dir / f"{form}-xbrl-taxonomies.zip"
        with zipfile.ZipFile(archive_path) as archive:
            for version in sorted(archive.namelist()):
                data = archive.read(version)
                with zipfile.ZipFile(io.BytesIO(data)) as taxonomy:
                    entry_points = [
                        name for name in taxonomy.namelist() if ENTRY_POINT.search(name)
                    ]
                found.append((archive_path.name, version, data, entry_points))
    return found


def pytest_generate_tests(metafunc):
    """Parametrize over every taxonomy version in the test data."""
    if "bundled_taxonomy" in metafunc.fixturenames:
        data_dir = metafunc.config.getoption("--integration-data-dir")
        taxonomies = _taxonomies(data_dir)
        metafunc.parametrize(
            "bundled_taxonomy",
            taxonomies,
            ids=[f"{archive}-{version}" for archive, version, _, _ in taxonomies],
        )


def test_bundled_taxonomy_loads_completely(bundled_taxonomy):
    """Every document of every bundled taxonomy must be readable by Arelle."""
    _, _, data, entry_points = bundled_taxonomy
    assert len(entry_points) == 1
    with load_validated_taxonomy_from_archive(
        io.BytesIO(data), entry_points[0], max_retries=1
    ) as taxonomy:
        assert taxonomy.urlDocs


def test_every_form_has_taxonomies(data_dir):
    assert {name.split("-")[0] for name, *_ in _taxonomies(data_dir)} == set(FORMS)
