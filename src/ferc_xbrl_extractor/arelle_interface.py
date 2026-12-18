"""Abstract away interface to Arelle XBRL Library."""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast

import pydantic
import stringcase
from arelle import Cntlr, FileSource, ModelManager, ModelXbrl, XbrlConst
from arelle.ModelDocumentType import ModelDocumentType
from arelle.ModelDtsObject import ModelConcept
from arelle.ViewFileRelationshipSet import ViewRelationshipSet
from pydantic import BaseModel

from ferc_xbrl_extractor.helpers import get_logger

logger = get_logger(__name__)

__all__ = [
    "LoadedTaxonomy",
    "TaxonomyLoadError",
    "load_validated_taxonomy",
    "load_validated_taxonomy_from_archive",
    "parent_child_view",
]


class TaxonomyLoadError(RuntimeError):
    """Raised when Arelle can't read every document in a taxonomy.

    The ``retryable`` attribute says whether trying again could help, which is only
    the case if some of the unreadable documents are downloaded: FERC's servers
    sometimes reject requests with an HTML page. Documents which are part of a local
    file or archive won't change.
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        """Describe the unreadable documents, and whether to try again."""
        super().__init__(message)
        self.retryable = retryable


# Arelle message codes which mean a document was skipped or only partly parsed
_UNREADABLE_CODES = frozenset(
    {
        "FileNotLoadable",
        "IOerror",
        "xmlSchema:syntax",
        "xmlSyntax:xmlDeclarationError",
    }
)


# How many unreadable documents or messages a TaxonomyLoadError lists before summarizing
MAX_ERROR_DETAILS = 10

# Signs in Arelle's messages that a server refused the request rather than the document
# being absent: an HTTP 403, or the page FERC's firewall or Cloudflare serves instead.
_REFUSED_DOWNLOAD = re.compile(
    r"\b403\b|forbidden|just a moment|request rejected|cf-mitigated", re.IGNORECASE
)


class _LogCollector(logging.Handler):
    """Hold the messages Arelle logs during a load."""

    def __init__(self) -> None:
        """Start with no records."""
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record, rather than writing it anywhere.

        Args:
            record: A message logged by Arelle.
        """
        self.records.append(record)


def _check_complete(
    taxonomy: ModelXbrl.ModelXbrl,
    records: list[logging.LogRecord],
    cache_dir: str,
) -> None:
    """Raise TaxonomyLoadError if Arelle couldn't read part of a taxonomy.

    Arelle has no single indication of this. Some documents are listed as unloadable,
    others are kept as "unknown XML" (e.g. an HTML error page saved in place of a
    schema), and for some there's only an error code.

    Args:
        taxonomy: The taxonomy Arelle just loaded, which is inspected for documents
            it couldn't read.
        records: The messages Arelle logged during this load attempt only. Those
            whose message code marks an unreadable document are quoted in the error.
        cache_dir: Arelle's web cache directory. It's only named in the error message,
            so the user knows where to delete a corrupt download.

    Raises:
        TaxonomyLoadError: If any document was unreadable. Its ``retryable``
            attribute is true only if some of those documents are downloaded rather
            than local, since only a download could succeed on another attempt.
    """
    unreadable = {url for url, blocked in taxonomy.urlUnloadableDocs.items() if blocked}
    unreadable |= {
        url
        for url, document in taxonomy.urlDocs.items()
        if document.type == ModelDocumentType.UnknownXML
    }
    # `errors` belongs to this load alone, unlike the records from the global logger
    codes = _UNREADABLE_CODES.intersection(map(str, taxonomy.errors))
    if not unreadable and not codes:
        return
    details = sorted(unreadable) + [
        record.getMessage()
        for record in records
        if getattr(record, "messageCode", None) in codes
    ]
    message = ["Arelle could not read every document in the taxonomy:"]
    if codes:
        message.append(f"Error codes: {', '.join(sorted(codes))}")
    message += details[:MAX_ERROR_DETAILS]
    if len(details) > MAX_ERROR_DETAILS:
        message.append(f"... and {len(details) - MAX_ERROR_DETAILS} more lines")
    if any(_REFUSED_DOWNLOAD.search(record.getMessage()) for record in records):
        message.append(
            "Some downloads were refused (HTTP 403 or a firewall page). The server may "
            "be blocking automated requests from this address, rather than the "
            "documents being missing. Try again later, or from a different network."
        )
    # Arelle keeps empty or broken downloads, and doesn't always say which one failed
    message.append(
        "If this persists, a cached download may be corrupt. Delete the cache "
        f"directory and try again: {cache_dir}"
    )
    raise TaxonomyLoadError(
        "\n".join(message),
        retryable=any(url.startswith(("http://", "https://")) for url in unreadable),
    )


def _seed_web_cache(builtin_dir: str, cache_dir: str) -> None:
    """Copy the standard schemas bundled with Arelle into its web cache.

    Arelle only reads its bundled copies in offline mode, and otherwise downloads
    them from ``www.xbrl.org`` and friends. We can't work offline, since FERC
    taxonomies also reference documents which aren't bundled.

    Files already in the cache are left alone, as they may be newer downloads. Each
    file is copied to a temporary name and then renamed, so processes loading
    taxonomies at the same time never read a partly copied file.

    Args:
        builtin_dir: Arelle's directory of bundled documents, as given by
            ``cntlr.webCache.builtInCacheDir``. Its layout mirrors the cache's: a
            directory per scheme and host, e.g. ``http/www.xbrl.org/...``.
        cache_dir: Arelle's web cache directory, as given by
            ``cntlr.webCache.cacheDir``, where Arelle looks for a document before
            downloading it. Created if it doesn't exist. Each bundled file is copied
            to the same relative path inside it.

    Raises:
        OSError: If a file can't be copied into the cache. No partly copied file is
            left behind.
    """
    for source in Path(builtin_dir).rglob("*"):
        target = Path(cache_dir) / source.relative_to(builtin_dir)
        if not source.is_file() or target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        # Copy then rename, so concurrent processes never see a partial file
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temp:
            temp_path = Path(temp.name)
        try:
            shutil.copyfile(source, temp_path)
            temp_path.replace(target)
        finally:
            # Only still there if the copy or rename failed
            temp_path.unlink(missing_ok=True)


class LoadedTaxonomy:
    """A taxonomy loaded by Arelle, together with the controller that loaded it.

    Use as a context manager so that the model and the controller are both closed once
    you're done with the taxonomy. Closing also removes the controller's log handlers,
    which otherwise pile up on Arelle's global logger. Entering the context manager
    returns the Arelle ``ModelXbrl``, which is also available as ``model``. Every one
    of its documents was found readable by :func:`load_validated_taxonomy`. The Arelle
    controller that loaded it is ``cntlr``.
    """

    def __init__(self, cntlr: Cntlr.Cntlr, model: ModelXbrl.ModelXbrl) -> None:
        """Hold the controller and the taxonomy model it loaded."""
        self.cntlr = cntlr
        self.model = model

    def close(self) -> None:
        """Close the taxonomy model, then the controller."""
        try:
            self.model.close()
        finally:
            self.cntlr.close()

    def __enter__(self) -> ModelXbrl.ModelXbrl:
        """Return the taxonomy model."""
        return self.model

    def __exit__(self, *exc_info: object) -> None:
        """Close the model and the controller."""
        self.close()


def _new_controller(user_agent: str | None) -> Cntlr.Cntlr:
    """Create an Arelle controller which logs to the console."""
    cntlr = Cntlr.Cntlr()
    cntlr.startLogging(logFileName="logToPrint")
    if user_agent is not None:
        cntlr.webCache.httpUserAgent = user_agent
    return cntlr


def load_validated_taxonomy(
    taxonomy_source: str | FileSource.FileSource,
    max_retries: int = 4,
    user_agent: str | None = None,
) -> LoadedTaxonomy:
    """Use Arelle to load a taxonomy, and check that every document was readable.

    As it parses a taxonomy, Arelle downloads the schema/linkbase files it
    references to a local on-disk cache (managed by Arelle's own ``webCache``),
    then reads them back from there. When two or more callers load the *same*
    taxonomy concurrently -- e.g. multiple threads or processes each extracting
    a different filing that shares one taxonomy version -- their cache writes
    can race, and Arelle raises ``FileExistsError`` when one caller tries to
    create a cache file another is already writing.

    This is a transient condition, not a real failure: by the time we retry,
    the other caller has usually finished writing the file, so the retried
    ``ModelXbrl.load`` call reads the now-complete cache entry instead of
    trying to write it again. The loop therefore retries ``FileExistsError``, with
    exponential backoff, up to ``max_retries`` attempts before giving up and
    re-raising. Any other exception (a genuinely missing taxonomy, malformed XBRL,
    an unrelated network error, ...) is allowed to propagate immediately on the
    first attempt, since retrying those wouldn't help -- they aren't the race this
    loop exists to work around. See ``test_concurrent_taxonomy_load`` (integration)
    and ``test_taxonomy_view_retries_then_raises_after_max_retries`` (unit) for
    coverage of this behavior.

    FERC's servers also sometimes reject requests, returning an HTML page in place of
    a document, which Arelle reports as unreadable. This also lasts only a moment, so
    a ``TaxonomyLoadError`` for documents which are downloaded is retried too, within
    the same ``max_retries``. Arelle keeps the documents it did download, so each
    attempt only fetches the missing ones. A failure for documents which aren't
    downloaded, like those in a local archive, is raised at once.

    A document which really is missing from FERC's server can't be told apart from a
    transient rejection by its response. As of November 2026, FERC answers a GET for a
    missing taxonomy file with HTTP 400 and the body ``{"reason":"File Not Found."}``
    (not 404), it reportedly also uses 400 rather than 429 when rate-limiting, and a
    HEAD request for a missing file returns 200. Only the body of a GET would tell
    them apart, and Arelle doesn't expose it. So a missing file is retried like any
    other download, and fails once the retries are used up.

    Each call uses its own Arelle controller. If the taxonomy can't be loaded, the
    failed model and the controller are closed before raising, so that failed
    attempts don't accumulate open models or log handlers. On success the caller owns
    the returned :class:`LoadedTaxonomy`, and should close it, e.g. by using it as a
    context manager.

    Args:
        taxonomy_source: URL, local path, or in-memory ``FileSource`` pointing
            at the taxonomy entry point.
        max_retries: Maximum number of load attempts before giving up and
            re-raising the last ``FileExistsError`` or ``TaxonomyLoadError``.
        user_agent: The ``User-Agent`` header Arelle sends when it downloads
            documents. It's best to name your tool and say how to contact you, e.g.
            ``"my-tool/1.0 (+https://example.com/my-tool; me@example.com)"``, so a
            server's operators can tell what is making requests. Arelle's default
            is used if this is ``None``.

    Returns:
        The loaded taxonomy, and the controller that loaded it.

    Raises:
        ValueError: If ``max_retries`` is less than 1.
        TaxonomyLoadError: If any document in the taxonomy, local or remote, can't
            be read, after retrying those which are downloaded. Arelle would
            otherwise carry on with a partial taxonomy.
    """
    if max_retries < 1:
        raise ValueError(f"max_retries must be at least 1, got {max_retries}")

    cntlr = _new_controller(user_agent)
    # Arelle types `logger` as `Logger | None` since it's unset until `startLogging()`
    # runs -- which we just did, so it's populated from here on.
    assert cntlr.logger is not None
    arelle_logger = cntlr.logger
    # Keep the messages from this load, for reporting which documents were unreadable
    log_collector = _LogCollector()
    arelle_logger.addHandler(log_collector)
    taxonomy: ModelXbrl.ModelXbrl | None = None
    try:
        _seed_web_cache(cntlr.webCache.builtInCacheDir, cntlr.webCache.cacheDir)
        # Published taxonomy documents don't change, so never re-check cached copies.
        cntlr.webCache.maxAgeSeconds = float("inf")
        model_manager = ModelManager.initialize(cntlr)
        for try_count in range(max_retries):
            # Only the messages of the latest attempt describe its failure
            log_collector.records.clear()
            try:
                logger.debug(f"Try #{try_count}: {taxonomy_source=}")
                taxonomy = ModelXbrl.load(model_manager, taxonomy_source)
                _check_complete(
                    taxonomy, log_collector.records, cntlr.webCache.cacheDir
                )
                break
            except FileExistsError:
                if (try_count + 1) == max_retries:
                    raise
                backoff = 2 ** (try_count + 1)
                logger.warning(f"Failed try #{try_count}, retrying in {backoff}s")
                time.sleep(backoff)
            except TaxonomyLoadError as error:
                will_retry = error.retryable and (try_count + 1) < max_retries
                # The incomplete taxonomy is no use, and shouldn't pile up in memory
                if taxonomy is not None:
                    if will_retry:
                        # Closing the taxonomy would also close an in-memory archive
                        # it was loaded from, which can't be reopened for the retry.
                        taxonomy.closeFileSource = False
                    taxonomy.close()
                    taxonomy = None
                if not will_retry:
                    raise
                backoff = 2 ** (try_count + 1)
                logger.warning(
                    f"Failed try #{try_count}, some documents were unreadable, "
                    f"retrying in {backoff}s"
                )
                time.sleep(backoff)
        # The loop above always either assigns `taxonomy` and breaks, or raises on its
        # final iteration -- the guard above guarantees at least one iteration -- but a
        # static checker can't derive that from `range(max_retries)` alone.
        assert taxonomy is not None
    except BaseException:
        # Nobody gets the controller if we fail, so close it here
        cntlr.close()
        raise
    finally:
        # The "arelle" logger is global, so handlers pile up unless removed.
        arelle_logger.removeHandler(log_collector)
    return LoadedTaxonomy(cntlr, taxonomy)


def parent_child_view(taxonomy: ModelXbrl.ModelXbrl) -> ViewRelationshipSet:
    """Build the parent-child relationship view of a loaded taxonomy.

    Args:
        taxonomy: A taxonomy loaded by Arelle, e.g. from
            :func:`load_validated_taxonomy`. It must still be open.
    """
    view = ViewRelationshipSet(taxonomy, "taxonomy.json", "roles", None, None, None)
    view.view(XbrlConst.parentChild, None, None, None)
    return view


def _taxonomy_view(
    taxonomy_source: str | FileSource.FileSource, max_retries: int = 4
) -> tuple[ModelXbrl.ModelXbrl, ViewRelationshipSet]:
    """Load and validate a taxonomy, and build its parent-child relationship view.

    See :func:`load_validated_taxonomy` for how the taxonomy is loaded, validated and
    retried. The taxonomy's controller is left open, as the returned model is used
    for as long as the process runs.

    Args:
        taxonomy_source: URL, local path, or in-memory ``FileSource`` pointing
            at the taxonomy entry point.
        max_retries: Maximum number of load attempts.
    """
    loaded = load_validated_taxonomy(taxonomy_source, max_retries=max_retries)
    try:
        view = parent_child_view(loaded.model)
    except BaseException:
        loaded.close()
        raise
    return loaded.model, view


def load_taxonomy(
    path: str | Path,
) -> tuple[ModelXbrl.ModelXbrl, ViewRelationshipSet]:
    """Load XBRL taxonomy, and parse relationships.

    Args:
        path: URL or local path pointing to an XBRL taxonomy.
    """
    # arelle only works with `str`, not `Path` - as of version 2.12.2
    source = str(path)
    return _taxonomy_view(source)


def _archive_source(
    taxonomy_archive: BinaryIO, entry_point: str | Path
) -> FileSource.FileSource:
    """Open an in-memory taxonomy archive as an Arelle ``FileSource``."""
    return FileSource.openFileSource(str(entry_point), sourceZipStream=taxonomy_archive)


def load_validated_taxonomy_from_archive(
    taxonomy_archive: BinaryIO, entry_point: str | Path, max_retries: int = 4
) -> LoadedTaxonomy:
    """Load and validate an XBRL taxonomy from a zipfile archive.

    See :func:`load_validated_taxonomy`. The caller owns the returned taxonomy, and
    should close it.

    Args:
        taxonomy_archive: In memory taxonomy archive.
        entry_point: Relative path to taxonomy entry point within archive.
        max_retries: Maximum number of load attempts.
    """
    return load_validated_taxonomy(
        _archive_source(taxonomy_archive, entry_point), max_retries=max_retries
    )


def load_taxonomy_from_archive(
    taxonomy_archive: BinaryIO, entry_point: str | Path
) -> tuple[ModelXbrl.ModelXbrl, ViewRelationshipSet]:
    """Load an XBRL taxonomy from a zipfile archive, and parse relationships.

    The taxonomy is left open. Prefer :func:`load_validated_taxonomy_from_archive`
    and :func:`parent_child_view`, which let you close it when you're done.

    Args:
        taxonomy_archive: In memory taxonomy archive.
        entry_point: Relative path to taxonomy entry point within archive.
    """
    return _taxonomy_view(_archive_source(taxonomy_archive, entry_point))


class References(BaseModel):
    """Pydantic model that defines XBRL references.

    FERC uses XBRL references to link Concepts defined in its taxonomy to the physical
    paper form. These are included in the output metadata and can be useful for linking
    between XBRL and DBF data.

    This model is not a generic representation of XBRL references, but specific to those
    used by FERC.
    """

    account: str | None = pydantic.Field(None, alias="Account")
    form_location: list[dict[str, str]] = pydantic.Field([], alias="Form Location")


class Calculation(BaseModel):
    """Pydantic model that defines XBRL calculations.

    XBRL calculation relationships are also included in the metadata. Calculations are a
    validation tool used to define relationships between facts using some mathematical
    formula. For example, a calculation relationship might denote that one fact is equal
    to the sum of 2 or more other facts, and this relationship can be used to validate a
    filing.
    """

    name: str
    weight: float


class Metadata(BaseModel):
    """Pydantic model that defines metadata extracted from XBRL taxonomies.

    Taxonomies contain various metadata which are useful for interpreting XBRL filings.
    The metadata fields being extracted here include references, calculations, and balances.
    """

    name: str
    references: References
    calculations: list[Calculation]
    balance: Literal["credit", "debit"] | None = None

    @classmethod
    def from_concept(cls, concept: ModelConcept) -> Metadata:
        """Get metadata for a single XBRL Concept.

        This function will create a Metadata object with metadata extracted for
        a single Concept.

        Args:
            concept: Concept to extract metadata from.
        """
        # Get name and convert to snakecase to match output DB
        name = stringcase.snakecase(concept.name)
        concept_metadata: dict[str, Any] = {"name": name}

        # A loaded Concept always belongs to a ModelXbrl -- only unset on freestanding
        # prototype objects, which don't reach this code path.
        assert concept.modelXbrl is not None
        references = concept.modelXbrl.relationshipSet(
            XbrlConst.conceptReference
        ).fromModelObject(concept)

        # Loop through all references and add to metadata
        reference_dict = {}
        for reference in references:
            reference = reference.toModelObject
            assert reference is not None
            assert reference.modelXbrl is not None
            assert reference.role is not None
            reference_name = reference.modelXbrl.roleTypeDefinition(reference.role)
            # Several values can make up a single reference. Create a dictionary with these.
            part_dict = {
                part.localName: part.stringValue for part in reference.iterchildren()
            }

            # There can also be several references with the same name, so store in list
            if reference_name in reference_dict:
                existing_entry = reference_dict[reference_name]
                # `reference_dict[reference_name]` can be flattened to a bare `str`
                # below (see comment) the *first* time a reference_name occurs with a
                # single, name-matching part. If that same reference_name recurs after
                # being flattened, this logic can't represent both shapes at once --
                # turn what would otherwise be a cryptic `AttributeError` into a
                # legible one so this gets noticed and investigated if it ever
                # actually happens with real FERC filing data.
                assert isinstance(existing_entry, list), (
                    f"Reference {reference_name!r} was flattened to a single value for "
                    "an earlier reference on this concept, but recurred here -- the "
                    "flattening logic below can't represent both shapes."
                )
                existing_entry.append(part_dict)
            else:
                reference_dict[reference_name] = [part_dict]

            # Flatten out references where applicable
            if (
                len(reference_dict[reference_name]) == 1
                and len(part_dict) == 1
                and reference_name in part_dict
            ):
                reference_dict[reference_name] = part_dict[reference_name]

        # Add references to metadata
        concept_metadata["references"] = reference_dict

        # Get calculations
        calculations = concept.modelXbrl.relationshipSet(
            XbrlConst.summationItem
        ).fromModelObject(concept)

        calculation_list = []
        for calculation in calculations:
            assert calculation.toModelObject is not None
            # summation-item relationships always link concept to concept, but
            # `toModelObject` is typed as the generic `ModelObject` base class, which
            # doesn't declare `.name` -- only its `ModelConcept` subclass does.
            calc_concept = cast(ModelConcept, calculation.toModelObject)
            calculation_list.append(
                {
                    "name": stringcase.snakecase(calc_concept.name),
                    "weight": calculation.weight,
                }
            )

        concept_metadata["calculations"] = calculation_list
        concept_metadata["balance"] = concept.balance

        # Arelle types `balance` as a plain `str`, wider than our `Literal["credit",
        # "debit"] | None` -- pydantic validates the actual value at construction time.
        return cls(**concept_metadata)
