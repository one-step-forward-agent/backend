from datetime import date, datetime
from pathlib import PurePath
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import Date, cast, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.routes import limit_uploads
from app.core.config import settings
from app.core.database import get_session
from app.core.lang import tr
from app.models.models import FriendStatus, SharedStorageEntry as Entry, SharedStorageFavorite as Favorite, User
from app.services import friends, tasks, teams

router = APIRouter(prefix="/api/shared-storage")
Session = Annotated[AsyncSession, Depends(get_session)]
Account = Annotated[User, Depends(get_current_user)]
Theme = Literal["folder", "photos", "work", "travel", "documents"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def missing():
    return HTTPException(404, tr("Объект не найден", "Item not found"))


class Scope:
    def __init__(self, column, value: int, user: User, admin: bool):
        self.column, self.value, self.user, self.admin = column, value, user, admin

    def entries(self):
        return select(Entry).where(self.column == self.value)

    def new(self, **values):
        return Entry(**{self.column.key: self.value}, uploader_id=self.user.id, **values)

    def can_delete(self, entry: Entry) -> bool:
        return self.admin or entry.uploader_id == self.user.id


async def access(kind: Literal["friends", "teams"], owner_id: int, session: Session, user: Account):
    if kind == "teams":
        try:
            _, member = await teams.member_of(session, user, owner_id)
        except LookupError:
            raise missing() from None
        return Scope(Entry.team_id, owner_id, user, member.role == "admin")
    mine, theirs = await friends.pair(session, user.id, owner_id)
    if not mine or not theirs or mine.status != FriendStatus.ACCEPTED or theirs.status != FriendStatus.ACCEPTED:
        raise missing()
    if not await session.scalar(select(User.is_active).where(User.id == owner_id)):
        raise missing()
    return Scope(Entry.friendship_id, min(mine.id, theirs.id), user, False)


Space = Annotated[Scope, Depends(access)]


class Item(BaseModel):
    id: int
    name: str
    kind: Literal["folder", "file"]
    theme: Theme
    size: int | None
    cover_id: int | None
    image: bool
    created_at: datetime
    personal_favorite: bool
    shared_favorite: bool
    can_delete: bool


class Listing(BaseModel):
    folders: list[Item]
    files: list[Item]
    total: int


class FolderCreate(BaseModel):
    name: Name
    parent_id: int | None = Field(default=None, gt=0)
    theme: Theme = "folder"


class Cover(BaseModel):
    file_id: int | None = Field(gt=0)


class FavoriteChange(BaseModel):
    selected: bool


def view(item: Entry, scope: Scope, favorite: bool = False) -> Item:
    return Item(id=item.id, name=item.name, kind=item.kind, theme=item.theme, size=item.size,
                cover_id=item.cover_id, image=item.image_type is not None, created_at=item.created_at,
                personal_favorite=favorite, shared_favorite=item.shared_favorite, can_delete=scope.can_delete(item))


async def get_entry(session: Session, scope: Scope, entry_id: int, *, kind: str, lock: bool = False):
    statement = scope.entries().where(Entry.id == entry_id, Entry.kind == kind)
    entry = await session.scalar(statement.with_for_update() if lock else statement)
    if entry is None:
        raise missing()
    return entry


@router.get("/{kind}/{owner_id}", response_model=Listing)
async def listing(
    scope: Space, session: Session, response: Response,
    parent_id: int | None = Query(default=None, gt=0),
    start: int = Query(1, ge=1, le=2_147_483_647), end: int = Query(24, ge=1, le=2_147_483_647),
    date_from: date | None = None, date_to: date | None = None,
    filter_by: Literal["all", "photos", "personal", "shared"] = "all",
):
    response.headers.update(PRIVATE)
    if end < start or end - start >= 100 or (date_from and date_to and date_from > date_to):
        raise HTTPException(422, tr("Проверьте диапазон файлов и дат", "Check the file and date ranges"))
    if parent_id is not None:
        await get_entry(session, scope, parent_id, kind="folder")
    children = scope.entries().where(Entry.parent_id == parent_id)
    folders = await session.scalars(children.where(Entry.kind == "folder").order_by(Entry.id))
    favorite = select(Favorite.entry_id).where(Favorite.entry_id == Entry.id, Favorite.user_id == scope.user.id).exists()
    files = children.where(Entry.kind == "file")
    if filter_by != "all" or date_from or date_to:
        files = files.where(Entry.image_type.is_not(None))
    local_date = cast(func.timezone(str(tasks.local_tz(scope.user)), Entry.created_at), Date)
    if date_from:
        files = files.where(local_date >= date_from)
    if date_to:
        files = files.where(local_date <= date_to)
    if filter_by == "personal":
        files = files.where(favorite)
    elif filter_by == "shared":
        files = files.where(Entry.shared_favorite.is_(True))
    ids = files.with_only_columns(Entry.id).subquery()
    total = await session.scalar(select(func.count()).select_from(ids))
    rows = await session.execute(files.add_columns(favorite).order_by(Entry.created_at.desc(), Entry.id.desc())
                                 .offset(start - 1).limit(end - start + 1))
    return Listing(folders=[view(item, scope) for item in folders],
                   files=[view(item, scope, selected) for item, selected in rows], total=total or 0)


@router.get("/{kind}/{owner_id}/random-photo", response_model=Item | None)
async def random_photo(scope: Space, session: Session, response: Response):
    response.headers.update(PRIVATE)
    item = await session.scalar(scope.entries().where(Entry.image_type.is_not(None)).order_by(func.random()).limit(1))
    return view(item, scope) if item else None


@router.post("/{kind}/{owner_id}/folders", response_model=Item, status_code=201)
async def create_folder(payload: FolderCreate, scope: Space, session: Session):
    if payload.parent_id is not None:
        await get_entry(session, scope, payload.parent_id, kind="folder", lock=True)
    folder = scope.new(kind="folder", name=payload.name, parent_id=payload.parent_id, theme=payload.theme)
    session.add(folder)
    await session.commit()
    return view(folder, scope)


def image_type(content: bytes) -> str | None:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    return None


@router.post("/{kind}/{owner_id}/files", response_model=Item, status_code=201)
async def upload_file(scope: Space, session: Session, file: UploadFile = File(...),
                      parent_id: int | None = Form(default=None, gt=0)):
    limit_uploads(scope.user)
    size_limit = settings.max_file_size_mb * 1024 * 1024
    content = await file.read(size_limit + 1)
    if len(content) > size_limit:
        raise HTTPException(413, tr("Файл слишком большой", "File is too large"))
    if parent_id is not None:
        await get_entry(session, scope, parent_id, kind="folder", lock=True)
    name = PurePath((file.filename or "").replace(chr(92), "/")).name[:200]
    item = scope.new(kind="file", name=name or "file", parent_id=parent_id, content=content,
                     size=len(content), image_type=image_type(content))
    session.add(item)
    await session.commit()
    return view(item, scope)


@router.get("/{kind}/{owner_id}/files/{entry_id}")
async def file_content(entry_id: int, scope: Space, session: Session, preview: bool = False):
    statement = scope.entries().add_columns(Entry.content).where(Entry.kind == "file", Entry.id == entry_id)
    if preview:
        statement = statement.where(Entry.image_type.is_not(None))
    row = (await session.execute(statement)).one_or_none()
    if row is None:
        raise missing()
    item, content = row
    disposition = "inline" if preview else "attachment"
    headers = {**PRIVATE, "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(item.name, safe='')}"}
    return Response(content, media_type=item.image_type if preview else "application/octet-stream", headers=headers)


@router.put("/{kind}/{owner_id}/folders/{entry_id}/cover", status_code=204)
async def set_cover(entry_id: int, payload: Cover, scope: Space, session: Session):
    if payload.file_id is not None:
        item = await get_entry(session, scope, payload.file_id, kind="file", lock=True)
        if not item.image_type or item.parent_id != entry_id:
            raise HTTPException(422, tr("Выберите фото из этой папки", "Choose a photo from this folder"))
    folder = await get_entry(session, scope, entry_id, kind="folder", lock=True)
    folder.cover_id = payload.file_id
    await session.commit()


@router.put("/{kind}/{owner_id}/files/{entry_id}/favorites/{visibility}", status_code=204)
async def set_favorite(entry_id: int, visibility: Literal["personal", "shared"], payload: FavoriteChange,
                       scope: Space, session: Session):
    item = await get_entry(session, scope, entry_id, kind="file", lock=True)
    if not item.image_type:
        raise missing()
    if visibility == "shared":
        item.shared_favorite = payload.selected
    elif payload.selected:
        await session.execute(insert(Favorite).values(entry_id=entry_id, user_id=scope.user.id).on_conflict_do_nothing())
    else:
        await session.execute(delete(Favorite).where(Favorite.entry_id == entry_id, Favorite.user_id == scope.user.id))
    await session.commit()


@router.delete("/{kind}/{owner_id}/{entry_kind}/{entry_id}", status_code=204)
async def remove(entry_id: int, entry_kind: Literal["folder", "file"], scope: Space, session: Session):
    item = await get_entry(session, scope, entry_id, kind=entry_kind, lock=True)
    if not scope.can_delete(item):
        raise missing()
    if entry_kind == "folder" and await session.scalar(select(Entry.id).where(Entry.parent_id == item.id).limit(1)):
        raise HTTPException(409, tr("Сначала удалите содержимое папки", "Empty the folder first"))
    await session.delete(item)
    await session.commit()
