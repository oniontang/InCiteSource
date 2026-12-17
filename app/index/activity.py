"""Legacy imports for the activity API. New code imports app.activity submodules."""

from ..models import AgentNote, Base, Chunk, Document, NoteRevision, TocNode, utcnow_iso
from ..activity.models import Erratum, UsageLog, Task, Activity, Lesson, Score
from ..activity.tasks import (
    TASK_STATUSES,
    task_create,
    task_get,
    task_list,
    task_update,
    task_out,
)
from ..activity.errata import (
    ERRATUM_STATUSES,
    ERRATUM_SCOPES,
    erratum_upsert,
    confirm_erratum,
    errata_for_chunks,
    errata_by_hit,
    confirmed_errata_hint,
    erratum_out,
)
from ..activity.events import ACTIVITY_KINDS, activity_write, activity_list, activity_out
from ..activity.notes import (
    INGEST_NOTE_KIND,
    INGEST_NOTE_AUTHOR,
    note_out,
    revision_out,
    notes_list,
    note_history,
    note_update,
    note_retract,
    ingest_note,
    upsert_ingest_note,
)
from ..activity.timeline import task_timeline
from ..activity.usage import usage_log_write
from ..activity.lessons import (
    _lesson_key,
    lesson_write,
    _lesson_terms,
    lesson_search,
    lesson_out,
)
from ..activity.scores import score_write, score_list, score_out
