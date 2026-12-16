"""Abstract away interface to Arelle XBRL Library."""

from __future__ import annotations

import logging
import shutil
import tempfile
import time
from collections import Counter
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


class _LogCollector(logging.Handler):
    """Hold the messages Arelle logs during a load so they can be summarized.

    ``records`` holds those of the current load attempt, which describe its failure.
    ``next_attempt()`` sets them aside, so ``summarize()`` still covers every attempt.
    """

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []
        self._earlier_records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def next_attempt(self) -> None:
        """Start a new set of ``records``, keeping the old ones for ``summarize()``."""
        self._earlier_records += self.records
        self.records = []

    def summarize(self) -> None:
        """Log one line per Arelle message code, with every message at DEBUG."""
        logger = get_logger(__name__)
        counts: Counter[tuple[int, str]] = Counter()
        examples: dict[tuple[int, str], str] = {}
        for record in [*self._earlier_records, *self.records]:
            message = record.getMessage()
            logger.debug(message)
            if record.levelno >= logging.WARNING:
                key = (record.levelno, getattr(record, "messageCode", ""))
                counts[key] += 1
                examples.setdefault(key, message)
        for (level, code), count in counts.items():
            logger.log(
                level,
                f"Arelle reported {code!r} {count} time(s), "
                f"first: {examples[level, code]}",
            )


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


def _taxonomy_view(
    taxonomy_source: str | FileSource.FileSource, max_retries: int = 4
) -> tuple[ModelXbrl.ModelXbrl, ViewRelationshipSet]:
    """Use Arelle to load a taxonomy and build its parent-child relationship view.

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
    trying to write it again. The loop therefore retries *only*
    ``FileExistsError``, with exponential backoff, up to ``max_retries``
    attempts before giving up and re-raising. Any other exception (a genuinely
    missing taxonomy, malformed XBRL, an unrelated network error, ...) is
    allowed to propagate immediately on the first attempt, since retrying
    those wouldn't help -- they aren't the race this loop exists to work
    around. See ``test_concurrent_taxonomy_load`` (integration) and
    ``test_taxonomy_view_retries_then_raises_after_max_retries`` (unit) for
    coverage of this behavior.

    FERC's servers also sometimes reject requests, returning an HTML page in place of
    a document, which Arelle reports as unreadable. This also lasts only a moment, so
    a ``TaxonomyLoadError`` for documents which are downloaded is retried too, within
    the same ``max_retries``. Arelle keeps the documents it did download, so each
    attempt only fetches the missing ones. A failure for documents which aren't
    downloaded, like those in a local archive, is raised at once.

    Args:
        taxonomy_source: URL, local path, or in-memory ``FileSource`` pointing
            at the taxonomy entry point.
        max_retries: Maximum number of load attempts before giving up and
            re-raising the last ``FileExistsError`` or ``TaxonomyLoadError``.

    Raises:
        TaxonomyLoadError: If any document in the taxonomy, local or remote, can't
            be read, after retrying those which are downloaded. Arelle would
            otherwise carry on with a partial taxonomy.
    """
    if max_retries < 1:
        raise ValueError(f"max_retries must be at least 1, got {max_retries}")

    cntlr = Cntlr.Cntlr()
    # Keep the messages from this load, for reporting which documents were unreadable.
    # Don't let Arelle's messages propagate: a broken load can emit tens of
    # thousands of them, so we summarize them ourselves instead.
    log_collector = _LogCollector()
    cntlr.startLogging(logHandler=log_collector, logPropagate=False)
    # Arelle types `logger` as `Logger | None` since it's unset until `startLogging()`
    # runs -- which we just did, so it's populated from here on.
    assert cntlr.logger is not None
    taxonomy: ModelXbrl.ModelXbrl | None = None
    try:
        _seed_web_cache(cntlr.webCache.builtInCacheDir, cntlr.webCache.cacheDir)
        # Published taxonomy documents don't change, so never re-check cached copies.
        cntlr.webCache.maxAgeSeconds = float("inf")
        model_manager = ModelManager.initialize(cntlr)
        for try_count in range(max_retries):
            # Only the messages of the latest attempt describe its failure
            log_collector.next_attempt()
            try:
                cntlr.logger.debug(f"Try #{try_count}: {taxonomy_source=}")
                taxonomy = ModelXbrl.load(model_manager, taxonomy_source)
                _check_complete(
                    taxonomy, log_collector.records, cntlr.webCache.cacheDir
                )
                break
            except FileExistsError:
                if (try_count + 1) == max_retries:
                    raise
                backoff = 2 ** (try_count + 1)
                cntlr.logger.warning(f"Failed try #{try_count}, retrying in {backoff}s")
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
                cntlr.logger.warning(
                    f"Failed try #{try_count}, some documents were unreadable, "
                    f"retrying in {backoff}s"
                )
                time.sleep(backoff)
    finally:
        # The "arelle" logger is global, so handlers pile up unless removed.
        cntlr.logger.removeHandler(log_collector)
        log_collector.summarize()

    # The loop above always either assigns `taxonomy` and breaks, or raises on its
    # final iteration -- the guard above guarantees at least one iteration -- but a
    # static checker can't derive that from `range(max_retries)` alone.
    assert taxonomy is not None

    view = ViewRelationshipSet(taxonomy, "taxonomy.json", "roles", None, None, None)
    view.view(XbrlConst.parentChild, None, None, None)

    return taxonomy, view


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


def load_taxonomy_from_archive(
    taxonomy_archive: BinaryIO, entry_point: str | Path
) -> tuple[ModelXbrl.ModelXbrl, ViewRelationshipSet]:
    """Load an XBRL taxonomy from a zipfile archive.

    Args:
        taxonomy_archive: In memory taxonomy archive.
        entry_point: Relative path to taxonomy entry point within archive.
    """
    file_source = FileSource.openFileSource(
        str(entry_point), sourceZipStream=taxonomy_archive
    )
    return _taxonomy_view(file_source)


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
