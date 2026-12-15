"""Test loading a taxonomy through Arelle's web cache, as when concurrent filings share it."""

import concurrent.futures
import functools
import http.server
import io
import threading
import zipfile
from unittest.mock import patch

import pytest
from arelle import Cntlr

from ferc_xbrl_extractor.arelle_interface import load_taxonomy

ENTRY_POINT = "taxonomy/form60/2022-01-01/form/form60/form-60_2022-01-01.xsd"


@pytest.fixture
def taxonomy_server(data_dir, tmp_path):
    """Serve the Form 60 taxonomy from this repository on a local port.

    Arelle only caches documents which it downloads. The tests of the real FERC
    taxonomy need FERC's servers, which sometimes reject requests, so this serves the
    same documents locally. The taxonomy refers to its own documents by relative path.

    Yields:
        The base URL, and the list which collects the paths requested from it.
    """
    root = tmp_path / "served"
    with zipfile.ZipFile(data_dir / "ferc60-xbrl-taxonomies.zip") as outer:
        taxonomy = outer.read("form-60-2022-01-01.zip")
    with zipfile.ZipFile(io.BytesIO(taxonomy)) as inner:
        inner.extractall(root)
    requests: list[str] = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            super().do_GET()

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            """Keep the test output free of a line for every request."""

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(root))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_concurrent_taxonomy_load(tmp_path, taxonomy_server):
    """Two loads which download the same documents to an empty cache both succeed."""
    base_url, requests = taxonomy_server
    cntlr = Cntlr.Cntlr()
    cntlr.webCache.cacheDir = str(tmp_path / "cache")
    cntlr.webCache.clear()
    # Make the loads start together, to give them every chance to collide
    start = threading.Barrier(2)

    def load():
        start.wait(timeout=10)
        return load_taxonomy(f"{base_url}/{ENTRY_POINT}")

    with patch("ferc_xbrl_extractor.arelle_interface.Cntlr.Cntlr", lambda: cntlr):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(load) for _ in range(2)]
        done, _not_done = concurrent.futures.wait(
            futures, timeout=60, return_when=concurrent.futures.ALL_COMPLETED
        )
    errored = {fut for fut in done if fut.exception()}
    assert len(errored) == 0
    # Otherwise the loads never went through the web cache, and tested nothing
    assert any(path.endswith(ENTRY_POINT.split("/")[-1]) for path in requests)
