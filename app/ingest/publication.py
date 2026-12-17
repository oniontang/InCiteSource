"""Stage a forced rebuild beside the live cache until the DB is ready to commit."""

from __future__ import annotations

import logging
import shutil
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..models import Resource

logger = logging.getLogger(__name__)


class StagedFiles:
    def __init__(self, settings: Settings, doc_id: str):
        self.live = settings.incite_data_dir
        self.live.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(dir=self.live, prefix=".rebuild-"))
        self.doc_id = doc_id
        self.restore = ExitStack()

    async def prepare_paths(self, db: AsyncSession) -> None:
        # Both resource rows and provider-neutral OCR caches may contain
        # absolute local paths. They must survive removal of the staging dir.
        images = await db.scalars(select(Resource).where(
            Resource.doc_id == self.doc_id, Resource.image_path.is_not(None)
        ))
        for image in images:
            relative = Path(image.image_path).relative_to(self.root)
            image.image_path = str(self.live / relative)
        pages = self.root / "ocr" / self.doc_id / "pages.json"
        if pages.exists():
            old = self.root.resolve().as_uri() + "/"
            contents = pages.read_text(encoding="utf-8")
            if old in contents:
                pages.write_text(
                    contents.replace(old, self.live.resolve().as_uri() + "/"),
                    encoding="utf-8",
                )
        await db.flush()

    def publish(self) -> None:
        # Called under the SQLite writer transaction. Reverse each rename
        # if any later rename or the database commit fails.
        for relative in (
            Path("ocr") / self.doc_id,
            Path("resources") / self.doc_id,
            Path("converted") / f"{self.doc_id}.pdf",
        ):
            current = self.live / relative
            new = self.root / relative
            backup = self.root / "previous" / relative
            if current.exists():
                backup.parent.mkdir(parents=True, exist_ok=True)
                current.rename(backup)
                self.restore.callback(backup.rename, current)
            if new.exists():
                current.parent.mkdir(parents=True, exist_ok=True)
                new.rename(current)
                self.restore.callback(current.rename, new)


@contextmanager
def stage_rebuild(settings: Settings, doc_id: str):
    files = StagedFiles(settings, doc_id)
    try:
        yield files
    except BaseException:
        try:
            files.restore.close()
        except OSError:
            logger.exception("Restore failed; retaining backup at %s", files.root)
            raise
        shutil.rmtree(files.root, ignore_errors=True)
        raise
    else:
        shutil.rmtree(files.root, ignore_errors=True)
