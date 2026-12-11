"""Test the internal Arelle interface helpers."""

import logging

import pytest

from ferc_xbrl_extractor import arelle_interface


@pytest.mark.parametrize("max_retries", [0, -1])
def test_taxonomy_view_rejects_non_positive_max_retries(max_retries):
    """_taxonomy_view() rejects max_retries < 1 instead of looping zero times.

    Regression test for a bug a stricter pyrefly preset caught: with
    max_retries < 1, the retry loop's body -- the only place `taxonomy` gets
    assigned -- would never run, so the code after the loop would crash with a
    confusing UnboundLocalError instead of a clear error.
    """
    with pytest.raises(ValueError, match="max_retries must be at least 1"):
        arelle_interface._taxonomy_view("fake_source", max_retries=max_retries)


def test_taxonomy_view_retries_then_raises_after_max_retries(mocker):
    """_taxonomy_view() retries with exponential backoff, then re-raises.

    Regression coverage for the retry loop, which handles Arelle's shared
    taxonomy cache raising FileExistsError under concurrent access. See
    test_concurrent_taxonomy_load in tests/integration/arelle_interface_test.py
    for a real (but not reliably triggered) end-to-end exercise of this same
    path -- this test forces the failure deterministically instead.
    """
    mocker.patch.object(
        arelle_interface.Cntlr, "Cntlr", return_value=mocker.MagicMock()
    )
    mocker.patch.object(
        arelle_interface.ModelManager, "initialize", return_value=mocker.MagicMock()
    )
    mocker.patch.object(arelle_interface, "_seed_web_cache")
    mock_sleep = mocker.patch.object(arelle_interface.time, "sleep")
    mock_load = mocker.patch.object(
        arelle_interface.ModelXbrl, "load", side_effect=FileExistsError
    )

    with pytest.raises(FileExistsError):
        arelle_interface._taxonomy_view("fake_source", max_retries=3)

    assert mock_load.call_count == 3
    mock_sleep.assert_has_calls([mocker.call(2), mocker.call(4)])


@pytest.fixture
def offline_cntlr(mocker, tmp_path):
    """Make _taxonomy_view() use an offline Arelle controller with an empty cache."""
    cntlr = arelle_interface.Cntlr.Cntlr(disable_persistent_config=True)
    cntlr.webCache.cacheDir = str(tmp_path / "cache")
    cntlr.webCache.workOffline = True
    mocker.patch.object(arelle_interface.Cntlr, "Cntlr", return_value=cntlr)
    return cntlr


def _write_schema(tmp_path, location):
    path = tmp_path / "entry.xsd"
    path.write_text(
        '<schema xmlns="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:a">'
        f'<import namespace="urn:b" schemaLocation="{location}"/></schema>'
    )
    return str(path)


def test_taxonomy_view_raises_on_missing_remote_document(offline_cntlr, tmp_path):
    """A document that can't be downloaded is an error, not a partial taxonomy."""
    url = "http://example.invalid/missing.xsd"
    with pytest.raises(arelle_interface.TaxonomyLoadError, match=url):
        arelle_interface._taxonomy_view(_write_schema(tmp_path, url))


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="missing"),
        pytest.param("", id="empty"),
        pytest.param("<html><br></html>", id="malformed"),
        pytest.param("<html><body>Request Rejected</body></html>", id="html"),
        pytest.param('\n<?xml version="1.0"?><schema/>', id="late-declaration"),
    ],
)
def test_taxonomy_view_raises_on_unreadable_local_document(
    offline_cntlr, tmp_path, content
):
    """A file shipped with the taxonomy which can't be read is also an error."""
    if content is not None:
        (tmp_path / "ref.xsd").write_text(content)
    with pytest.raises(arelle_interface.TaxonomyLoadError, match="ref.xsd"):
        arelle_interface._taxonomy_view(_write_schema(tmp_path, "ref.xsd"))


def test_taxonomy_view_summarizes_logs(offline_cntlr, tmp_path, caplog):
    """Arelle's messages are logged once each, and handlers don't accumulate."""
    (tmp_path / "ref.xsd").write_text("<html><br></html>")
    entry_point = _write_schema(tmp_path, "ref.xsd")
    handlers = list(logging.getLogger("arelle").handlers)

    for _ in range(2):
        caplog.clear()
        with pytest.raises(arelle_interface.TaxonomyLoadError):
            arelle_interface._taxonomy_view(entry_point)

    assert caplog.text.count("xmlSchema:syntax") == 1
    assert logging.getLogger("arelle").handlers == handlers


def test_seed_web_cache(tmp_path):
    """Bundled schemas are copied into the cache without overwriting files."""
    builtin, cache = tmp_path / "builtin", tmp_path / "cache"
    for root, name, text in [
        (builtin, "new.xsd", "bundled"),
        (builtin, "old.xsd", "bundled"),
        (cache, "old.xsd", "cached"),
    ]:
        (root / "http").mkdir(parents=True, exist_ok=True)
        (root / "http" / name).write_text(text)

    arelle_interface._seed_web_cache(str(builtin), str(cache))

    assert (cache / "http" / "new.xsd").read_text() == "bundled"
    assert (cache / "http" / "old.xsd").read_text() == "cached"
    assert len(list((cache / "http").iterdir())) == 2


def test_taxonomy_view_removes_log_handler_if_setup_fails(offline_cntlr, mocker):
    """A failure before loading starts doesn't leave a handler on the global logger."""
    mocker.patch.object(arelle_interface, "_seed_web_cache", side_effect=OSError)
    handlers = list(logging.getLogger("arelle").handlers)

    with pytest.raises(OSError):
        arelle_interface._taxonomy_view("unused.xsd")

    assert logging.getLogger("arelle").handlers == handlers


def test_seed_web_cache_removes_temp_file_on_failure(tmp_path, mocker):
    """A failed copy doesn't leave a stray file in the cache."""
    builtin, cache = tmp_path / "builtin", tmp_path / "cache"
    builtin.mkdir()
    (builtin / "new.xsd").write_text("bundled")
    mocker.patch.object(arelle_interface.shutil, "copyfile", side_effect=OSError)

    with pytest.raises(OSError):
        arelle_interface._seed_web_cache(str(builtin), str(cache))

    assert not list(cache.iterdir())


def test_check_complete_error_message(mocker):
    """The error names the codes, counts omitted lines, and says how to recover."""
    taxonomy = mocker.MagicMock(
        urlUnloadableDocs={f"{i:02}.xsd": True for i in range(12)},
        urlDocs={},
        errors=["IOerror"],
    )

    with pytest.raises(arelle_interface.TaxonomyLoadError) as error:
        arelle_interface._check_complete(taxonomy, [], "/path/to/cache")

    message = str(error.value)
    assert "Error codes: IOerror" in message
    assert "09.xsd" in message
    assert "10.xsd" not in message
    assert "and 2 more lines" in message
    assert message.endswith("try again: /path/to/cache")
