"""Test the internal Arelle interface helpers."""

import io
import logging
import zipfile
from typing import Any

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
    # Downloaded documents which can't be read are retried, after waiting
    mocker.patch.object(arelle_interface.time, "sleep")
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


def test_taxonomy_view_retries_archive_with_unreadable_download(offline_cntlr, mocker):
    """Every attempt can read an in-memory archive, even after an earlier one failed.

    Closing a failed taxonomy also closes the archive it was loaded from, which can't
    be reopened, so the next attempt would fail on the archive's own entry point
    instead of the download which actually failed.
    """
    url = "http://example.invalid/missing.xsd"
    schema = (
        '<schema xmlns="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:a">'
        f'<import namespace="urn:b" schemaLocation="{url}"/></schema>'
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("taxonomy/entry.xsd", schema)
    archive.seek(0)
    sleep = mocker.patch.object(arelle_interface.time, "sleep")

    with pytest.raises(arelle_interface.TaxonomyLoadError) as error:
        arelle_interface.load_taxonomy_from_archive(archive, "taxonomy/entry.xsd")

    assert url in str(error.value)
    assert "entry.xsd" not in str(error.value)
    assert sleep.call_count == 3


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


def test_check_complete_error_message(mocker):
    """The error names the codes, counts omitted lines, and says how to recover."""
    limit = arelle_interface.MAX_ERROR_DETAILS
    omitted = 2
    taxonomy = mocker.MagicMock(
        urlUnloadableDocs={f"{i:02}.xsd": True for i in range(limit + omitted)},
        urlDocs={},
        errors=["IOerror"],
    )

    with pytest.raises(arelle_interface.TaxonomyLoadError) as error:
        arelle_interface._check_complete(taxonomy, [], "/path/to/cache")

    message = str(error.value)
    assert "Error codes: IOerror" in message
    assert f"{limit - 1:02}.xsd" in message
    assert f"{limit:02}.xsd" not in message
    assert f"and {omitted} more lines" in message
    assert message.endswith("try again: /path/to/cache")


@pytest.mark.parametrize(
    "text,hinted",
    [
        ("HTTP Error 403: Forbidden for https://ecollection.ferc.gov/x.xsd", True),
        ("Just a moment...", True),
        ("[Errno 2] No such file: /x.xsd", False),
        ("Loaded 4030 documents", False),
    ],
)
def test_check_complete_says_when_downloads_were_refused(mocker, text, hinted):
    """A server refusing requests is named, since it looks like missing documents."""
    record = logging.LogRecord("arelle", logging.ERROR, "", 0, text, (), None)
    taxonomy = mocker.MagicMock(
        urlUnloadableDocs={"https://ecollection.ferc.gov/x.xsd": True},
        urlDocs={},
        errors=[],
    )

    with pytest.raises(arelle_interface.TaxonomyLoadError) as error:
        arelle_interface._check_complete(taxonomy, [record], "/cache")

    assert ("blocking automated requests" in str(error.value)) is hinted


@pytest.fixture
def mocked_load(mocker):
    """Replace everything which _taxonomy_view() does with Arelle, except retrying.

    Returns the mocks for loading a taxonomy, checking it, and sleeping.
    """
    mocker.patch.object(
        arelle_interface.Cntlr, "Cntlr", return_value=mocker.MagicMock()
    )
    mocker.patch.object(
        arelle_interface.ModelManager, "initialize", return_value=mocker.MagicMock()
    )
    mocker.patch.object(arelle_interface, "ViewRelationshipSet")
    load = mocker.patch.object(
        arelle_interface.ModelXbrl, "load", side_effect=lambda *_: mocker.MagicMock()
    )
    check = mocker.patch.object(arelle_interface, "_check_complete")
    sleep = mocker.patch.object(arelle_interface.time, "sleep")
    return load, check, sleep


def _rejected(retryable=True):
    return arelle_interface.TaxonomyLoadError("rejected", retryable=retryable)


def test_taxonomy_view_retries_unreadable_downloads(mocked_load):
    """A rejected download is retried, and the incomplete taxonomy is closed."""
    load, check, sleep = mocked_load
    check.side_effect = [_rejected(), _rejected(), None]

    arelle_interface._taxonomy_view("https://example.com/a.xsd")

    assert load.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [2, 4]
    closed = [call.args[0].close.called for call in check.call_args_list]
    assert closed == [True, True, False]


def test_retry_messages_are_not_sent_to_arelles_logger(mocked_load, caplog):
    """Arelle's logger formats every record with a ``messageCode`` that ours lack.

    Messages sent there fail with "Formatting field not found in record: 'messageCode'",
    so ours go to this package's own logger.
    """
    _, check, _ = mocked_load
    check.side_effect = [_rejected(), None]

    with caplog.at_level(logging.DEBUG, logger="catalystcoop"):
        arelle_interface._taxonomy_view("https://example.com/a.xsd")

    mocked_cntlr_class: Any = arelle_interface.Cntlr.Cntlr  # mocked by the fixture
    arelle_logger = mocked_cntlr_class.return_value.logger
    arelle_logger.debug.assert_not_called()
    arelle_logger.warning.assert_not_called()
    messages = [record.getMessage() for record in caplog.records]
    assert any(message.startswith("Try #0") for message in messages)
    assert any("Failed try #0" in message for message in messages)


def test_taxonomy_view_gives_up_on_unreadable_downloads(mocked_load):
    """Retrying stops after the default number of attempts."""
    load, check, sleep = mocked_load
    check.side_effect = _rejected()

    with pytest.raises(arelle_interface.TaxonomyLoadError, match="rejected"):
        arelle_interface._taxonomy_view("https://example.com/a.xsd")

    assert load.call_count == 4
    assert [call.args[0] for call in sleep.call_args_list] == [2, 4, 8]
    assert all(call.args[0].close.called for call in check.call_args_list)


def test_taxonomy_view_unreadable_downloads_respect_max_retries(mocked_load):
    """A smaller max_retries also limits retries of unreadable downloads."""
    load, check, _sleep = mocked_load
    check.side_effect = _rejected()

    with pytest.raises(arelle_interface.TaxonomyLoadError):
        arelle_interface._taxonomy_view("https://example.com/a.xsd", max_retries=2)

    assert load.call_count == 2


def test_taxonomy_view_does_not_retry_local_documents(mocked_load):
    """Documents which aren't downloaded won't change, so it fails at once."""
    load, check, sleep = mocked_load
    check.side_effect = _rejected(retryable=False)

    with pytest.raises(arelle_interface.TaxonomyLoadError):
        arelle_interface._taxonomy_view("local.xsd")

    assert load.call_count == 1
    assert not sleep.called


def test_taxonomy_view_forgets_messages_of_earlier_attempts(mocked_load, mocker):
    """The messages passed to the check are those of its own attempt."""
    _load, check, _sleep = mocked_load
    seen = []

    def check_complete(_taxonomy, records, _cache_dir):
        seen.append(list(records))
        if len(seen) == 1:
            records.append("message of the first attempt")
            raise _rejected()

    check.side_effect = check_complete

    arelle_interface._taxonomy_view("https://example.com/a.xsd")

    assert seen == [[], []]


@pytest.mark.parametrize(
    ("unreadable", "codes", "retryable"),
    [
        pytest.param(["https://example.com/a.xsd"], [], True, id="downloaded"),
        pytest.param(["/path/to/a.xsd"], [], False, id="local"),
        pytest.param(
            ["/path/to/a.xsd", "http://example.com/b.xsd"], [], True, id="mix"
        ),
        pytest.param([], ["IOerror"], False, id="only-code"),
    ],
)
def test_check_complete_retryable(mocker, unreadable, codes, retryable):
    """Only unreadable documents which are downloaded are worth retrying."""
    taxonomy = mocker.MagicMock(
        urlUnloadableDocs=dict.fromkeys(unreadable, True), urlDocs={}, errors=codes
    )

    with pytest.raises(arelle_interface.TaxonomyLoadError) as error:
        arelle_interface._check_complete(taxonomy, [], "/path/to/cache")

    assert error.value.retryable is retryable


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


def test_seed_web_cache_removes_temp_file_on_failure(tmp_path, mocker):
    """A failed copy doesn't leave a stray file in the cache."""
    builtin, cache = tmp_path / "builtin", tmp_path / "cache"
    builtin.mkdir()
    (builtin / "new.xsd").write_text("bundled")
    mocker.patch.object(arelle_interface.shutil, "copyfile", side_effect=OSError)

    with pytest.raises(OSError):
        arelle_interface._seed_web_cache(str(builtin), str(cache))

    assert not list(cache.iterdir())


def test_load_validated_taxonomy_closes_model_and_controller(
    offline_cntlr, tmp_path, mocker
):
    """The loaded taxonomy is a context manager which closes model and controller."""
    path = tmp_path / "entry.xsd"
    path.write_text(
        '<schema xmlns="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:a"/>'
    )
    model_close = mocker.spy(arelle_interface.ModelXbrl.ModelXbrl, "close")
    cntlr_close = mocker.spy(offline_cntlr, "close")

    with arelle_interface.load_validated_taxonomy(str(path)) as taxonomy:
        assert any(url.endswith("entry.xsd") for url in taxonomy.urlDocs)
        assert not model_close.called
        assert not cntlr_close.called

    model_close.assert_called_once()
    cntlr_close.assert_called_once()


def test_load_validated_taxonomy_cleans_up_after_failure(
    offline_cntlr, tmp_path, mocker
):
    """A failed load closes the controller and removes its log handler."""
    cntlr_close = mocker.spy(offline_cntlr, "close")
    arelle_logger = logging.getLogger("arelle")

    for _ in range(3):
        with pytest.raises(arelle_interface.TaxonomyLoadError):
            arelle_interface.load_validated_taxonomy(
                _write_schema(tmp_path, "https://example.com/missing.xsd"),
                max_retries=1,
            )

    assert cntlr_close.call_count == 3
    assert not any(
        isinstance(handler, arelle_interface._LogCollector)
        for handler in arelle_logger.handlers
    )


def test_taxonomy_view_closes_taxonomy_if_building_the_view_fails(mocked_load, mocker):
    """If the relationship view can't be built, nothing is left open."""
    mocker.patch.object(
        arelle_interface, "ViewRelationshipSet", side_effect=RuntimeError("boom")
    )
    close = mocker.spy(arelle_interface.LoadedTaxonomy, "close")

    with pytest.raises(RuntimeError, match="boom"):
        arelle_interface._taxonomy_view("https://example.com/a.xsd")

    close.assert_called_once()


def test_load_validated_taxonomy_sets_the_user_agent(offline_cntlr, tmp_path):
    """Arelle downloads documents with the user agent we give it."""
    path = tmp_path / "entry.xsd"
    path.write_text(
        '<schema xmlns="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:a"/>'
    )
    agent = "my-tool/1.0 (+https://example.com; me@example.com)"

    with arelle_interface.load_validated_taxonomy(str(path), user_agent=agent):
        assert offline_cntlr.webCache.httpUserAgent == agent


def test_load_validated_taxonomy_keeps_arelles_default_user_agent(
    offline_cntlr, tmp_path
):
    """Without a user agent, Arelle's own default is left alone."""
    default = offline_cntlr.webCache.httpUserAgent
    path = tmp_path / "entry.xsd"
    path.write_text(
        '<schema xmlns="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:a"/>'
    )

    with arelle_interface.load_validated_taxonomy(str(path)):
        assert offline_cntlr.webCache.httpUserAgent == default
