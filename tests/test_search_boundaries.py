"""Check import boundaries in a clean process, independent of pytest collection."""

import subprocess
import sys


def test_query_layer_loads_without_writers_or_curator():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from app.index.search import scoped_search
from app.index.lexical import search_chunks
from app.node_identity import resolve_node_id
for module in ('app.index.writer', 'app.curation', 'app.ingest.pipeline'):
    assert module not in sys.modules, module
""",
        ],
        check=True,
    )
