from __future__ import annotations

from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator


class CollectionIn(BaseModel):
    """Body for POST /api/collections."""

    name: str = Field(min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def _name_not_reserved(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("collection name is required")
        if clean.casefold() == "unassigned":
            raise ValueError('"unassigned" is reserved; pick another name')
        return clean


class CollectionPatch(BaseModel):
    """Body for PATCH /api/collections/{id}; omitted fields are untouched."""

    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def _name_not_reserved(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            raise ValueError("collection name is required")
        if clean.casefold() == "unassigned":
            raise ValueError('"unassigned" is reserved; pick another name')
        return clean


class AssignIn(BaseModel):
    """Body for PUT /api/documents/collection. collectionId null = unfiled.

    The 500-document cap is enforced in the endpoint, not here: a schema
    violation would surface as 422, and the spec pins "too many" to 400.
    """

    docIds: list[str] = Field(default_factory=list)
    collectionId: str | None = None


class RestoreBaselineIn(BaseModel):
    """Body for POST /api/documents/{id}/restore-baseline (ADR-0002 §4.3).

    ``baseline_id`` null means the document's newest baseline. ``confirm``
    must be true: restoring discards every curator change to the document.
    ``force`` overrides a content-hash mismatch, i.e. restoring a baseline
    that describes an older version of the file.
    """

    baseline_id: int | None = None
    confirm: bool = False
    force: bool = False


class NoteIn(BaseModel):
    """Body for POST /api/notes. Defined at module level so FastAPI can
    resolve the string annotation under `from __future__ import annotations`."""

    author: str = Field(min_length=1, max_length=80)
    kind: str = Field(default="note", pattern="^(note|pitfall|handoff)$")
    body: str = Field(min_length=1, max_length=20000)
    doc_id: str | None = None
    node_id: str | None = None
    chunk_id: int | None = None
    task_id: str | None = Field(default=None, max_length=36)
    issue_id: str | None = Field(default=None, max_length=120)
    # Browser-side grouping hint (one tab session). Unlike the MCP path,
    # where the server assigns this id, a web client supplies its own —
    # it groups notes from one sitting, it is not proof of identity.
    session_id: str | None = Field(default=None, max_length=64)
    reply_to: int | None = None


class IngestNoteIn(BaseModel):
    """Body for PUT /api/documents/{id}/ingest-note.

    An empty body clears the note. Humans own this note: agents can read it
    over MCP, but no agent-facing tool creates or edits it.
    """

    body: str = Field(default="", max_length=20000)


def _validate_endpoint_base_url(value: str) -> str:
    """Shared base_url check for LLM and OCR endpoint write bodies.

    Rejects non-http(s) schemes, URLs without a host, and URLs that embed
    credentials (which would leak into logs and outbound requests).
    """
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("base_url must be an http(s) URL")
    if not (parsed.hostname or "").strip():
        raise ValueError("base_url must include a host")
    if parsed.username or parsed.password:
        raise ValueError("base_url must not embed credentials")
    return value


class EndpointIn(BaseModel):
    """Body for POST/PUT /api/endpoints. api_key empty means "keep the
    stored one" on PUT; the plaintext is stored, never echoed back.
    reasoning_effort empty means "omit the field" (vendor default)."""

    name: str = Field(min_length=1, max_length=120)
    base_url: str = Field(min_length=1, max_length=500)
    api_key: str = Field(default="", max_length=500)
    model: str = Field(min_length=1, max_length=120)
    reasoning_effort: str = Field(default="", max_length=20)
    enabled: bool = True

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        """Reject malformed or credential-bearing URLs at write time.

        Without this, a stored LLM endpoint could be pointed at an arbitrary
        host, turning the next chat/run call into an SSRF probe that also
        ships the stored API key to that host. Mirrors
        ``OcrEndpointIn._check_base_url``; the outbound guard still runs per
        request, this only blocks obviously wrong input from being stored.
        """
        return _validate_endpoint_base_url(value)


class OcrEndpointIn(BaseModel):
    """Body for POST/PUT /api/ocr/endpoints. api_key empty means "keep the
    stored one" on PUT; the plaintext is stored, never echoed back."""

    name: str = Field(min_length=1, max_length=120)
    provider: str = Field(pattern="^(paddle|mistral|mineru|azure)$")
    base_url: str = Field(min_length=1, max_length=500)
    api_key: str = Field(default="", max_length=500)
    model: str = Field(default="", max_length=120)
    enabled: bool = True

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        """Reject malformed or credential-bearing URLs at write time.

        The outbound guard (``app.ocr.netguard``) still runs per request —
        this only stops obviously wrong input from being stored, where it
        would otherwise fail on the next ingest instead of in the UI.
        """
        return _validate_endpoint_base_url(value)


class BenchIn(BaseModel):
    """Body for POST /api/bench: documents × OCR choices × endpoints.

    ``ocr_endpoint_ids`` accepts real ``ocr_endpoints`` ids plus the
    pseudo-choices ``cached`` (parse output on disk) and ``text`` (PDF text
    layer). Omitted means ``["cached"]``.
    """

    doc_ids: list[str] = Field(min_length=1)
    endpoint_ids: list[str] = Field(min_length=1)
    ocr_endpoint_ids: list[str] = Field(default_factory=list)


class RunIn(BaseModel):
    """Body for POST /api/runs (the agent console).

    One question is one run. ``priorRunId`` starts a follow-up: the previous
    answer and its citations are injected into the new run's prompt, but the
    trace stays separate (single-run model).
    """

    question: str = Field(min_length=1, max_length=2000)
    allowNotes: bool = True
    priorRunId: str | None = Field(default=None, max_length=36)
    maxCalls: int = Field(default=9999, ge=1, le=10000)
    # Summed token ceiling for the run; 0 = the server default (2,000,000).
    maxTokens: int = Field(default=0, ge=0, le=4_000_000)

    @field_validator("question")
    @classmethod
    def _question_not_blank(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("question is required")
        return clean


class NoteUpdateIn(BaseModel):
    body: str
    reason: str = ""
    author: str = "human"

class NoteRetractIn(BaseModel):
    reason: str = ""
    author: str = "human"
