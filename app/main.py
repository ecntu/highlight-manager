from fastapi import FastAPI, Depends, HTTPException, Form, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.exception_handlers import http_exception_handler
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import or_, and_, func, case
from datetime import datetime, timedelta, timezone, date
from calendar import monthrange
from urllib.parse import urlparse, quote
import secrets
import re
import json
import base64
import html as html_lib
from typing import Optional, Any, Literal
from app.database import get_db, init_db_schema
from app.models import (
    User,
    Highlight,
    Device,
    Source,
    Note,
    NtfyConfig,
    Tag,
    SourceType,
    HighlightStatus,
    DeviceScope,
    Reminder,
)
from app.auth import hash_password, verify_password
from app.config import settings

app = FastAPI(title="Personal Highlight Manager")
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie=settings.session_cookie_name,
    max_age=settings.session_max_age_seconds,
    same_site=settings.session_same_site,
    https_only=settings.session_https_only,
)
templates = Jinja2Templates(directory="app/templates")
init_db_schema()


@app.exception_handler(HTTPException)
async def app_http_exception_handler(request: Request, exc: HTTPException):
    if (
        exc.status_code == 401
        and exc.detail == "Not authenticated"
        and not request.url.path.startswith("/api/")
    ):
        if is_htmx(request):
            response = Response(status_code=200)
            response.headers["HX-Redirect"] = "/login"
            return response
        return RedirectResponse(url="/login", status_code=303)
    return await http_exception_handler(request, exc)


def highlight_matches(text: str, search_term: str) -> str:
    """Bold matching search terms in text."""
    if not search_term or not text:
        return text
    # Escape special regex characters but preserve the search term
    escaped_term = re.escape(search_term)
    # Case-insensitive replacement
    pattern = re.compile(f"({escaped_term})", re.IGNORECASE)
    return pattern.sub(r"<strong>\1</strong>", text)


# Add custom filter to Jinja2
templates.env.filters["highlight_matches"] = highlight_matches


def get_session_user(request: Request, db: Session = Depends(get_db)) -> Optional[User]:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    return db.query(User).filter(User.id == user_id).first()


def require_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = get_session_user(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def normalize_url(url: str) -> str:
    """Add http:// scheme if missing from URL."""
    if url and not url.startswith(("http://", "https://")):
        return f"http://{url}"
    return url


def normalize_text_for_fingerprint(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def build_import_fingerprint(
    source_id: Optional[str], original_text: str
) -> Optional[str]:
    if not source_id:
        return None
    normalized_text = normalize_text_for_fingerprint(original_text)
    if not normalized_text:
        return None
    return f"{source_id}::{normalized_text}"


WEB_DEVICE_NAME = "Web"
WEB_DEVICE_PREFIX = "web"
SOURCE_HIGHLIGHTS_PREVIEW_LIMIT = 25
HOME_DUE_REMINDERS_LIMIT = 10
HOME_RESURFACED_PER_BUCKET_LIMIT = 3
HOME_RESURFACED_TOTAL_LIMIT = 8
HOME_RESURFACED_WINDOW_DAYS = 1
API_HIGHLIGHTS_DEFAULT_LIMIT = 50
API_HIGHLIGHTS_MAX_LIMIT = 200
API_SOURCES_DEFAULT_LIMIT = 50
API_SOURCES_MAX_LIMIT = 200


def get_device_from_auth_header(
    auth_header: Optional[str],
    db: Session,
    required_scope: Literal["read", "write"],
) -> Device:
    if not auth_header:
        raise HTTPException(status_code=401, detail="Invalid authorization")

    api_key = None
    if auth_header.startswith("Bearer "):
        api_key = auth_header.replace("Bearer ", "", 1).strip()
    elif auth_header.startswith("Token "):
        api_key = auth_header.replace("Token ", "", 1).strip()

    if not api_key:
        raise HTTPException(status_code=401, detail="Invalid authorization")

    device = None
    for d in db.query(Device).filter(Device.revoked_at.is_(None)).all():
        if verify_password(api_key, d.api_key_hash):
            device = d
            break

    if not device:
        raise HTTPException(status_code=401, detail="Invalid API key")

    if device.scope == DeviceScope.WEB:
        raise HTTPException(status_code=403, detail="Web keys cannot access the API")
    if required_scope == "read" and device.scope != DeviceScope.READ_ONLY:
        raise HTTPException(status_code=403, detail="Token is not read-only")
    if required_scope == "write" and device.scope != DeviceScope.ADD_ONLY:
        raise HTTPException(status_code=403, detail="Token is not add-only")

    device.last_used_at = datetime.utcnow()
    db.commit()

    return device


def get_or_create_web_device(
    user_id: str, db: Session, backfill: bool = False
) -> Device:
    device = (
        db.query(Device)
        .filter(
            Device.user_id == user_id,
            Device.revoked_at.is_(None),
            Device.name == WEB_DEVICE_NAME,
        )
        .first()
    )
    changed = False
    if not device:
        api_key = f"phm_web_{secrets.token_urlsafe(24)}"
        device = Device(
            user_id=user_id,
            name=WEB_DEVICE_NAME,
            api_key_hash=hash_password(api_key),
            prefix=WEB_DEVICE_PREFIX,
            scope=DeviceScope.WEB,
        )
        db.add(device)
        db.flush()
        changed = True

    if backfill:
        updated = (
            db.query(Highlight)
            .filter(Highlight.user_id == user_id, Highlight.device_id.is_(None))
            .update({Highlight.device_id: device.id})
        )
        if updated:
            changed = True

    if changed:
        db.commit()
        db.refresh(device)

    return device


def get_or_create_ntfy_config(user_id: str, db: Session) -> NtfyConfig:
    config = db.query(NtfyConfig).filter(NtfyConfig.user_id == user_id).first()
    if config:
        return config
    config = NtfyConfig(user_id=user_id)
    db.add(config)
    db.commit()
    db.refresh(config)
    return config


def reminder_delivery_status(reminder: Reminder, now: Optional[datetime] = None) -> str:
    if reminder.notification_sent_at:
        return "sent"
    if reminder.notification_error:
        return "failed"
    if now and reminder.remind_at <= now:
        return "pending"
    return "scheduled"


def build_settings_context(request: Request, user: User, db: Session, **extra: Any) -> dict[str, Any]:
    get_or_create_web_device(user.id, db, backfill=True)
    ntfy_config = get_or_create_ntfy_config(user.id, db)
    devices = (
        db.query(Device)
        .filter(Device.user_id == user.id, Device.revoked_at.is_(None))
        .order_by(Device.name.asc())
        .all()
    )
    home_filter_devices = [device for device in devices if device.scope != DeviceScope.READ_ONLY]
    reminder_statuses = (
        db.query(Reminder)
        .options(joinedload(Reminder.highlight).joinedload(Highlight.source))
        .filter(Reminder.user_id == user.id)
        .order_by(Reminder.remind_at.desc())
        .limit(25)
        .all()
    )
    context = {
        "request": request,
        "current_user": user,
        "devices": devices,
        "home_filter_devices": home_filter_devices,
        "ntfy_config": ntfy_config,
        "reminder_statuses": reminder_statuses,
        "now": datetime.utcnow(),
        "reminder_delivery_status": reminder_delivery_status,
    }
    context.update(extra)
    return context


def cleanup_orphaned_sources(user_id: str, db: Session):
    """Delete sources that have no active highlights."""
    orphaned = (
        db.query(Source)
        .outerjoin(Highlight, Source.id == Highlight.source_id)
        .filter(
            Source.user_id == user_id,
            Highlight.id.is_(None),
        )
        .all()
    )
    for source in orphaned:
        db.delete(source)
    if orphaned:
        db.commit()


def add_months(dt: datetime, months: int) -> datetime:
    month_index = dt.month - 1 + months
    year = dt.year + month_index // 12
    month = month_index % 12 + 1
    day = min(dt.day, monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def add_years(dt: datetime, years: int) -> datetime:
    year = dt.year + years
    day = min(dt.day, monthrange(year, dt.month)[1])
    return dt.replace(year=year, day=day)


def build_remind_at_from_preset(preset: str, now: datetime) -> datetime:
    start_today = datetime(now.year, now.month, now.day)
    if preset == "tomorrow":
        return start_today + timedelta(days=1)
    if preset == "next_week":
        return start_today + timedelta(days=7)
    if preset == "next_month":
        return add_months(start_today, 1)
    if preset == "next_year":
        return add_years(start_today, 1)
    raise HTTPException(status_code=400, detail="Invalid reminder preset")


def create_reminder_for_highlight(
    user_id: str,
    highlight_id: str,
    db: Session,
    preset: Optional[str] = None,
    remind_on: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[Reminder]:
    remind_on = remind_on.strip() if remind_on else None
    preset = preset.strip() if preset else None
    if not preset and not remind_on:
        return None

    resolved_now = now or datetime.utcnow()
    if remind_on:
        try:
            custom_date = datetime.strptime(remind_on, "%Y-%m-%d")
            resolved_remind_at = datetime(
                custom_date.year, custom_date.month, custom_date.day
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid custom reminder date") from exc
    else:
        resolved_remind_at = build_remind_at_from_preset(preset, resolved_now)

    reminder = Reminder(
        user_id=user_id,
        highlight_id=highlight_id,
        remind_at=resolved_remind_at,
    )
    db.add(reminder)
    db.commit()
    return reminder


def get_or_create_source(
    user_id: str,
    source_url: Optional[str],
    source_title: Optional[str],
    source_author: Optional[str],
    db: Session,
) -> tuple[Optional[Source], Optional[str], Optional[str], Optional[str]]:
    source = None
    url = None
    page_title = None
    page_author = None

    if source_url:
        source_url = normalize_url(source_url)
        parsed = urlparse(source_url)
        domain = parsed.netloc or None

        if domain:
            source = (
                db.query(Source)
                .filter(
                    Source.user_id == user_id,
                    Source.type == SourceType.WEB,
                    Source.domain == domain,
                )
                .first()
            )
            if not source:
                source = Source(
                    user_id=user_id,
                    domain=domain,
                    type=SourceType.WEB,
                    original_name=domain,
                    display_name=domain,
                )
                db.add(source)
                db.flush()

            url = source_url
            page_title = source_title
            page_author = source_author
    elif source_title:
        source = (
            db.query(Source)
            .filter(
                Source.user_id == user_id,
                Source.type == SourceType.BOOK,
                Source.title.ilike(source_title),
            )
            .first()
        )
        if not source:
            source = Source(
                user_id=user_id,
                title=source_title,
                author=source_author,
                type=SourceType.BOOK,
                original_name=source_title,
                display_name=source_title,
            )
            db.add(source)
            db.flush()
        elif source_author and not source.author:
            source.author = source_author

    return source, url, page_title, page_author


def create_highlight_with_metadata(
    user_id: str,
    text: str,
    note: Optional[str],
    tags: Optional[str],
    source_url: Optional[str],
    source_title: Optional[str],
    source_author: Optional[str],
    device_id: Optional[str],
    db: Session,
    dedupe_on_import: bool = False,
    location: Optional[dict[str, Any]] = None,
    highlighted_at: Optional[datetime] = None,
    existing_source_id: Optional[str] = None,
) -> tuple[Highlight, bool]:
    if existing_source_id:
        source = db.query(Source).filter(Source.id == existing_source_id, Source.user_id == user_id).first()
        source_id = source.id if source else None
        url = None
        page_title = None
        page_author = source_author
    else:
        source, url, page_title, page_author = get_or_create_source(
            user_id=user_id,
            source_url=source_url,
            source_title=source_title,
            source_author=source_author,
            db=db,
        )
        source_id = source.id if source else None
    fingerprint = build_import_fingerprint(source_id, text)

    if dedupe_on_import and fingerprint:
        existing = (
            db.query(Highlight)
            .filter(
                Highlight.user_id == user_id,
                Highlight.source_id == source_id,
                or_(
                    Highlight.import_fingerprint == fingerprint,
                    Highlight.original_text == text,
                    Highlight.text == text,
                ),
            )
            .first()
        )
        if existing:
            return existing, False

    highlight = Highlight(
        user_id=user_id,
        text=text,
        source_id=source_id,
        device_id=device_id,
        url=url,
        page_title=page_title,
        page_author=page_author,
        location=location,
        original_text=text,
        import_fingerprint=fingerprint,
        highlighted_at=highlighted_at,
    )
    db.add(highlight)
    db.flush()

    if note:
        db.add(
            Note(
                user_id=user_id,
                highlight_id=highlight.id,
                body=note,
            )
        )

    if tags:
        tag_names = [t.strip() for t in tags.split(",") if t.strip()]
        for tag_name in tag_names:
            tag = (
                db.query(Tag)
                .filter(Tag.user_id == user_id, Tag.name == tag_name)
                .first()
            )
            if not tag:
                tag = Tag(user_id=user_id, name=tag_name)
                db.add(tag)
                db.flush()
            highlight.tags.append(tag)

    db.commit()
    db.refresh(highlight)
    return highlight, True


def serialize_note(note: Note) -> dict[str, Any]:
    return {
        "id": str(note.id),
        "body": note.body,
        "kind": note.kind,
        "created_at": note.created_at.isoformat(),
        "updated_at": note.updated_at.isoformat(),
    }


def get_highlight_for_user(highlight_id: str, user_id: str, db: Session) -> Optional[Highlight]:
    return (
        db.query(Highlight)
        .options(
            joinedload(Highlight.source),
            joinedload(Highlight.tags),
            joinedload(Highlight.device),
            joinedload(Highlight.reminders),
            joinedload(Highlight.notes),
        )
        .filter(Highlight.id == highlight_id, Highlight.user_id == user_id)
        .first()
    )


def get_context_highlights(
    highlight: "Highlight", user_id: str, db: Session, n: int = 3
) -> tuple[list, list]:
    if not highlight.source_id:
        return [], []
    eff = _effective_date()
    cur_eff = _effective_date(highlight)
    base = (
        db.query(Highlight)
        .filter(
            Highlight.user_id == user_id,
            Highlight.source_id == highlight.source_id,
            Highlight.id != highlight.id,
        )
    )
    before = (
        base.filter(
            (eff < cur_eff) | ((eff == cur_eff) & (Highlight.id < highlight.id))
        )
        .order_by(eff.desc(), Highlight.id.desc())
        .limit(n)
        .all()
    )
    after = (
        base.filter(
            (eff > cur_eff) | ((eff == cur_eff) & (Highlight.id > highlight.id))
        )
        .order_by(eff.asc(), Highlight.id.asc())
        .limit(n)
        .all()
    )
    return list(reversed(before)), after


def get_source_for_user(source_id: str, user_id: str, db: Session) -> Optional[Source]:
    return (
        db.query(Source)
        .options(joinedload(Source.notes))
        .filter(Source.id == source_id, Source.user_id == user_id)
        .first()
    )


def render_highlight_notes(request: Request, highlight: Highlight, user: User):
    return templates.TemplateResponse(
        "partials/highlight_notes.html",
        {
            "request": request,
            "highlight": highlight,
            "current_user": user,
        },
    )


def render_source_notes(request: Request, source: Source, user: User):
    return templates.TemplateResponse(
        "partials/source_notes.html",
        {
            "request": request,
            "source": source,
            "current_user": user,
        },
    )


def merge_sources(source_to_remove: Source, target_source: Source, user_id: str, db: Session):
    if source_to_remove.user_id != user_id or target_source.user_id != user_id:
        raise HTTPException(status_code=404, detail="Source not found")
    if source_to_remove.id == target_source.id:
        raise HTTPException(status_code=400, detail="Choose a different target source")
    if source_to_remove.type != target_source.type:
        raise HTTPException(status_code=400, detail="Sources must have the same type")

    moved_highlights = (
        db.query(Highlight)
        .filter(
            Highlight.user_id == user_id,
            Highlight.source_id == source_to_remove.id,
        )
        .all()
    )
    for highlight in moved_highlights:
        highlight.source_id = target_source.id
        fingerprint_text = highlight.original_text or highlight.text
        highlight.import_fingerprint = build_import_fingerprint(
            target_source.id, fingerprint_text
        )

    (
        db.query(Note)
        .filter(Note.user_id == user_id, Note.source_id == source_to_remove.id)
        .update({Note.source_id: target_source.id}, synchronize_session=False)
    )

    if not target_source.author and source_to_remove.author:
        target_source.author = source_to_remove.author
    if not target_source.title and source_to_remove.title:
        target_source.title = source_to_remove.title
    if not target_source.domain and source_to_remove.domain:
        target_source.domain = source_to_remove.domain
    if not target_source.original_name and source_to_remove.original_name:
        target_source.original_name = source_to_remove.original_name

    # Persist child moves before deleting the old source. Otherwise the database
    # can apply ON DELETE SET NULL to highlights that are also being moved.
    db.flush()
    db.delete(source_to_remove)
    db.commit()


def parse_api_datetime(raw: Optional[str], field_name: str) -> Optional[datetime]:
    if not raw:
        return None
    value = raw.strip()
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=f"Invalid datetime for {field_name}"
        ) from exc


def encode_api_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("utf-8")


def _effective_date(highlight_or_cls=None):
    """COALESCE(highlighted_at, created_at) — usable as a column expression or on an instance."""
    if highlight_or_cls is None:
        highlight_or_cls = Highlight
    if isinstance(highlight_or_cls, Highlight):
        return highlight_or_cls.highlighted_at or highlight_or_cls.created_at
    return func.coalesce(highlight_or_cls.highlighted_at, highlight_or_cls.created_at)


def add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, monthrange(year, month)[1])
    return date(year, month, day)


def resurfaced_label(months_ago: int, target_date: date) -> str:
    years = months_ago // 12
    label = f"{years} year{'s' if years != 1 else ''} ago"
    return f"{label} · {target_date.strftime('%b %-d, %Y')}"


def build_resurfaced_groups(
    user_id: str, db: Session, today: Optional[date] = None
) -> list[dict[str, Any]]:
    today = today or datetime.utcnow().date()
    oldest_effective = (
        db.query(func.min(_effective_date()))
        .filter(Highlight.user_id == user_id, Highlight.status == HighlightStatus.ACTIVE)
        .scalar()
    )
    if not oldest_effective:
        return []

    oldest_date = oldest_effective.date() if isinstance(oldest_effective, datetime) else oldest_effective
    oldest_months = max(0, (today.year - oldest_date.year) * 12 + today.month - oldest_date.month)
    bucket_months = [years * 12 for years in range(1, oldest_months // 12 + 1)]
    groups = []
    seen_highlight_ids: set[str] = set()
    total_count = 0

    for months_ago in bucket_months:
        if total_count >= HOME_RESURFACED_TOTAL_LIMIT:
            break
        target_date = add_months(today, -months_ago)
        window_start = datetime.combine(
            target_date - timedelta(days=HOME_RESURFACED_WINDOW_DAYS),
            datetime.min.time(),
        )
        window_end = datetime.combine(
            target_date + timedelta(days=HOME_RESURFACED_WINDOW_DAYS),
            datetime.max.time(),
        )
        bucket_limit = min(
            HOME_RESURFACED_PER_BUCKET_LIMIT,
            HOME_RESURFACED_TOTAL_LIMIT - total_count,
        )
        bucket_highlights = (
            db.query(Highlight)
            .options(
                joinedload(Highlight.source),
                joinedload(Highlight.tags),
                joinedload(Highlight.notes),
            )
            .filter(
                Highlight.user_id == user_id,
                Highlight.status == HighlightStatus.ACTIVE,
                _effective_date() >= window_start,
                _effective_date() <= window_end,
            )
            .order_by(Highlight.is_favorite.desc(), _effective_date().desc())
            .limit(bucket_limit + len(seen_highlight_ids))
            .all()
        )
        bucket_highlights = [
            highlight
            for highlight in bucket_highlights
            if highlight.id not in seen_highlight_ids
        ][:bucket_limit]
        if not bucket_highlights:
            continue

        for highlight in bucket_highlights:
            seen_highlight_ids.add(highlight.id)
        total_count += len(bucket_highlights)
        groups.append(
            {
                "label": resurfaced_label(months_ago, target_date),
                "highlights": bucket_highlights,
            }
        )

    return groups


def decode_api_cursor(cursor: str) -> dict[str, Any]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("utf-8"))
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Invalid cursor") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Invalid cursor")
    return payload


def serialize_highlight_summary(highlight: Highlight) -> dict[str, Any]:
    source = highlight.source
    primary_note = highlight.primary_note
    return {
        "id": str(highlight.id),
        "text": highlight.text,
        "note": primary_note.body if primary_note else None,
        "note_count": len(highlight.notes),
        "is_favorite": highlight.is_favorite,
        "created_at": highlight.created_at.isoformat(),
        "highlighted_at": (
            highlight.highlighted_at.isoformat() if highlight.highlighted_at else None
        ),
        "source": (
            {
                "id": str(source.id),
                "type": source.type.value,
                "name": source.name,
                "domain": source.domain,
                "title": source.title,
                "author": source.author,
            }
            if source
            else None
        ),
        "tags": sorted(tag.name for tag in highlight.tags),
    }


def serialize_highlight_detail(highlight: Highlight) -> dict[str, Any]:
    payload = serialize_highlight_summary(highlight)
    payload.update(
        {
            "status": highlight.status.value,
            "notes": [serialize_note(note) for note in highlight.notes],
            "location": highlight.location,
            "url": highlight.url,
            "page_title": highlight.page_title,
            "page_author": highlight.page_author,
            "updated_at": highlight.updated_at.isoformat(),
            "reminders": [
                {"id": str(reminder.id), "remind_at": reminder.remind_at.isoformat()}
                for reminder in highlight.reminders
            ],
        }
    )
    return payload


def serialize_source_summary(
    source_id: str,
    source_type: SourceType,
    name: str,
    domain: Optional[str],
    title: Optional[str],
    author: Optional[str],
) -> dict[str, Any]:
    return {
        "id": source_id,
        "type": source_type.value,
        "name": name,
        "domain": domain,
        "title": title,
        "author": author,
    }


@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    user = get_session_user(request, db)
    if user:
        return RedirectResponse(url="/highlights", status_code=303)
    return templates.TemplateResponse("login.html", {"request": request})


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, db: Session = Depends(get_db)):
    user = get_session_user(request, db)
    if user:
        return RedirectResponse(url="/highlights", status_code=303)
    return templates.TemplateResponse("register.html", {"request": request})


@app.post("/register")
def register(
    request: Request,
    username: str = Form(),
    password: str = Form(),
    db: Session = Depends(get_db),
):
    if db.query(User).filter(User.username == username).first():
        return templates.TemplateResponse(
            "register.html", {"request": request, "error": "Username already taken"}
        )

    user = User(username=username, password_hash=hash_password(password))
    db.add(user)
    db.commit()
    get_or_create_web_device(user.id, db)
    request.session["user_id"] = str(user.id)
    return RedirectResponse(url="/highlights", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db)):
    user = get_session_user(request, db)
    if user:
        return RedirectResponse(url="/highlights", status_code=303)
    return templates.TemplateResponse("login.html", {"request": request})


@app.post("/login")
def login(
    request: Request,
    username: str = Form(),
    password: str = Form(),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.username == username).first()
    if not user or not verify_password(password, user.password_hash):
        return templates.TemplateResponse(
            "login.html", {"request": request, "error": "Invalid credentials"}
        )

    request.session["user_id"] = str(user.id)
    return RedirectResponse(url="/highlights", status_code=303)


HOME_DEVICE_COOKIE = "home_device_id"


@app.get("/highlights", response_class=HTMLResponse)
def list_highlights(
    request: Request,
    device_id: Optional[str] = None,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    get_or_create_web_device(user.id, db, backfill=True)
    now = datetime.utcnow()
    cookie_device_id = request.cookies.get(HOME_DEVICE_COOKIE)
    home_filter_devices = (
        db.query(Device)
        .filter(
            Device.user_id == user.id,
            Device.revoked_at.is_(None),
            Device.scope != DeviceScope.READ_ONLY,
        )
        .order_by(Device.name.asc())
        .all()
    )
    if device_id is not None:
        selected_home_device_id = device_id.strip()
    elif cookie_device_id is not None:
        selected_home_device_id = cookie_device_id
    else:
        selected_home_device_id = user.default_home_device_id or ""
    selected_home_device = None
    if selected_home_device_id:
        selected_home_device = (
            db.query(Device)
            .filter(
                Device.id == selected_home_device_id,
                Device.user_id == user.id,
                Device.revoked_at.is_(None),
                Device.scope != DeviceScope.READ_ONLY,
            )
            .first()
        )
        if not selected_home_device:
            if device_id is None and cookie_device_id is None:
                user.default_home_device_id = None
                db.commit()
            selected_home_device_id = ""

    highlights_query = (
        db.query(Highlight)
        .filter(Highlight.user_id == user.id)
    )
    if selected_home_device:
        highlights_query = highlights_query.filter(
            Highlight.device_id == selected_home_device.id
        )
    highlights = highlights_query.order_by(_effective_date().desc()).limit(20).all()
    due_reminders = (
        db.query(Reminder)
        .options(joinedload(Reminder.highlight).joinedload(Highlight.source))
        .filter(Reminder.user_id == user.id, Reminder.remind_at <= now)
        .order_by(Reminder.remind_at.asc())
        .limit(HOME_DUE_REMINDERS_LIMIT)
        .all()
    )
    resurfaced_groups = build_resurfaced_groups(user.id, db, today=now.date())
    _src_name = func.coalesce(
        Source.display_name, Source.original_name, Source.title, Source.domain, ""
    )
    _last_hl = func.max(func.coalesce(Highlight.highlighted_at, Highlight.created_at))
    recent_sources_query = db.query(
        Source.id,
        Source.type,
        _src_name.label("source_name"),
        Source.author,
        func.count(Highlight.id).label("highlight_count"),
        func.sum(case((Highlight.is_favorite.is_(True), 1), else_=0)).label("favorite_highlight_count"),
        _last_hl.label("last_highlight_at"),
    )
    source_join_condition = (Highlight.source_id == Source.id) & (Highlight.user_id == user.id)
    if selected_home_device:
        source_join_condition = source_join_condition & (
            Highlight.device_id == selected_home_device.id
        )
        recent_sources_query = recent_sources_query.join(Highlight, source_join_condition)
    else:
        recent_sources_query = recent_sources_query.outerjoin(Highlight, source_join_condition)
    recent_sources = (
        recent_sources_query
        .filter(Source.user_id == user.id)
        .group_by(
            Source.id, Source.type, Source.display_name, Source.original_name,
            Source.title, Source.domain, Source.author, Source.created_at,
        )
        .order_by(func.coalesce(_last_hl, Source.created_at).desc(), _src_name.asc())
        .limit(20)
        .all()
    )
    response = templates.TemplateResponse(
        "home.html",
        {
            "request": request,
            "highlights": highlights,
            "recent_sources": recent_sources,
            "due_reminders": due_reminders,
            "resurfaced_groups": resurfaced_groups,
            "home_filter_devices": home_filter_devices,
            "selected_home_device": selected_home_device,
            "selected_home_device_id": selected_home_device_id,
            "current_user": user,
        },
    )
    if device_id is not None:
        response.set_cookie(
            HOME_DEVICE_COOKIE,
            selected_home_device_id,
            max_age=60 * 60 * 24 * 365,
            samesite="lax",
            httponly=True,
        )
    elif cookie_device_id is not None and cookie_device_id != selected_home_device_id:
        response.delete_cookie(HOME_DEVICE_COOKIE)
    return response


@app.post("/highlights")
def create_highlight(
    request: Request,
    text: str = Form(),
    tags: Optional[str] = Form(None),
    note: Optional[str] = Form(None),
    reminder_preset: Optional[str] = Form(None),
    remind_on: Optional[str] = Form(None),
    source_url: Optional[str] = Form(None),
    source_title: Optional[str] = Form(None),
    source_author: Optional[str] = Form(None),
    source_id: Optional[str] = Form(None),
    home_device_id: Optional[str] = Form(None),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    # Convert empty strings to None
    source_url = source_url.strip() if source_url else None
    source_title = source_title.strip() if source_title else None
    source_author = source_author.strip() if source_author else None
    source_id = source_id.strip() if source_id else None
    tags = tags.strip() if tags else None
    note = note.strip() if note else None

    web_device = get_or_create_web_device(user.id, db)
    highlight, _ = create_highlight_with_metadata(
        user_id=user.id,
        text=text,
        note=note,
        tags=tags,
        source_url=source_url or None,
        source_title=source_title or None,
        source_author=source_author or None,
        device_id=web_device.id,
        db=db,
        existing_source_id=source_id or None,
    )
    create_reminder_for_highlight(
        user_id=user.id,
        highlight_id=highlight.id,
        db=db,
        preset=reminder_preset,
        remind_on=remind_on,
    )
    db.refresh(highlight)

    if is_htmx(request):
        active_home_device_id = (
            home_device_id.strip()
            if home_device_id is not None
            else (user.default_home_device_id or "")
        )
        if (
            active_home_device_id
            and highlight.device_id != active_home_device_id
        ):
            return HTMLResponse("", status_code=200)
        return templates.TemplateResponse(
            "partials/highlight_item.html",
            {"request": request, "highlight": highlight},
        )
    return RedirectResponse(url="/highlights", status_code=303)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)
):
    return templates.TemplateResponse(
        "settings.html",
        build_settings_context(request, user, db),
    )


@app.post("/devices")
def create_device(
    request: Request,
    name: str = Form(),
    scope: DeviceScope = Form(DeviceScope.ADD_ONLY),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    if scope == DeviceScope.WEB:
        raise HTTPException(status_code=400, detail="Invalid scope")

    prefix = "phm_ro" if scope == DeviceScope.READ_ONLY else "phm_live"
    api_key = f"{prefix}_{secrets.token_urlsafe(32)}"
    device = Device(
        user_id=user.id,
        name=name,
        api_key_hash=hash_password(api_key),
        prefix=prefix,
        scope=scope,
    )
    db.add(device)
    db.commit()

    devices = (
        db.query(Device)
        .filter(Device.user_id == user.id, Device.revoked_at.is_(None))
        .all()
    )

    if is_htmx(request):
        return templates.TemplateResponse(
            "partials/devices_table.html",
            {
                "request": request,
                "devices": devices,
                "new_api_key": api_key,
                "new_api_key_device_name": device.name,
            },
        )

    return templates.TemplateResponse(
        "settings.html",
        build_settings_context(
            request,
            user,
            db,
            new_api_key=api_key,
            new_api_key_device_name=device.name,
        ),
    )


@app.post("/devices/{device_id}/roll")
def roll_device_key(
    request: Request,
    device_id: str,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    device = (
        db.query(Device)
        .filter(
            Device.id == device_id,
            Device.user_id == user.id,
            Device.revoked_at.is_(None),
        )
        .first()
    )
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if device.name == WEB_DEVICE_NAME:
        raise HTTPException(status_code=400, detail="Web device key cannot be rolled")

    prefix = "phm_ro" if device.scope == DeviceScope.READ_ONLY else "phm_live"
    api_key = f"{prefix}_{secrets.token_urlsafe(32)}"
    device.api_key_hash = hash_password(api_key)
    device.prefix = prefix
    device.last_used_at = None
    db.commit()

    devices = (
        db.query(Device)
        .filter(Device.user_id == user.id, Device.revoked_at.is_(None))
        .all()
    )

    if is_htmx(request):
        return templates.TemplateResponse(
            "partials/devices_table.html",
            {
                "request": request,
                "devices": devices,
                "new_api_key": api_key,
                "new_api_key_device_name": device.name,
            },
        )
    return templates.TemplateResponse(
        "settings.html",
        build_settings_context(
            request,
            user,
            db,
            new_api_key=api_key,
            new_api_key_device_name=device.name,
        ),
    )


@app.delete("/devices/{device_id}")
def delete_device(
    request: Request,
    device_id: str,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    device = (
        db.query(Device)
        .filter(Device.id == device_id, Device.user_id == user.id)
        .first()
    )
    if device and device.name == WEB_DEVICE_NAME:
        raise HTTPException(status_code=400, detail="Web device cannot be revoked")
    if device:
        device.revoked_at = datetime.utcnow()
        if user.default_home_device_id == device.id:
            user.default_home_device_id = None
        db.commit()

    if is_htmx(request):
        return HTMLResponse("", status_code=200)
    return RedirectResponse(url="/settings", status_code=303)


@app.post("/settings/home")
def update_home_settings(
    request: Request,
    default_home_device_id: Optional[str] = Form(None),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    default_home_device_id = (
        default_home_device_id.strip() if default_home_device_id else None
    )
    if default_home_device_id:
        device = (
            db.query(Device)
            .filter(
                Device.id == default_home_device_id,
                Device.user_id == user.id,
                Device.revoked_at.is_(None),
                Device.scope != DeviceScope.READ_ONLY,
            )
            .first()
        )
        if not device:
            raise HTTPException(status_code=400, detail="Invalid default device")

    user.default_home_device_id = default_home_device_id
    db.commit()

    if is_htmx(request):
        response = Response(status_code=200)
        response.headers["HX-Redirect"] = "/settings"
    else:
        response = RedirectResponse(url="/settings", status_code=303)
    # A new account default replaces this browser's sticky filter
    response.delete_cookie(HOME_DEVICE_COOKIE)
    return response


@app.post("/settings/ntfy")
def update_ntfy_settings(
    request: Request,
    enabled: Optional[str] = Form(None),
    server_url: Optional[str] = Form(None),
    topic: Optional[str] = Form(None),
    access_token: Optional[str] = Form(None),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    config = get_or_create_ntfy_config(user.id, db)

    normalized_server_url = (server_url or "").strip() or "https://ntfy.sh"
    normalized_server_url = normalized_server_url.rstrip("/")
    normalized_topic = (topic or "").strip() or None
    normalized_access_token = (access_token or "").strip() or None
    is_enabled = (enabled or "").strip().lower() in {"1", "true", "yes", "on"}

    if is_enabled and not normalized_topic:
        raise HTTPException(status_code=400, detail="Topic is required when ntfy is enabled")

    config.enabled = is_enabled
    config.server_url = normalized_server_url
    config.topic = normalized_topic
    config.access_token = normalized_access_token
    config.updated_at = datetime.utcnow()
    db.commit()

    if is_htmx(request):
        response = Response(status_code=200)
        response.headers["HX-Redirect"] = "/settings"
        return response
    return RedirectResponse(url="/settings", status_code=303)


@app.post("/api/highlights")
def api_create_highlight(
    request: Request,
    text: str = Form(),
    note: Optional[str] = Form(None),
    tags: Optional[str] = Form(None),
    reminder_preset: Optional[str] = Form(None),
    remind_on: Optional[str] = Form(None),
    source_url: Optional[str] = Form(None),
    source_title: Optional[str] = Form(None),
    source_author: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    auth_header = request.headers.get("Authorization")
    device = get_device_from_auth_header(auth_header, db, required_scope="write")

    # Convert empty strings to None
    source_url = source_url.strip() if source_url else None
    source_title = source_title.strip() if source_title else None
    source_author = source_author.strip() if source_author else None
    tags = tags.strip() if tags else None
    note = note.strip() if note else None

    highlight, created = create_highlight_with_metadata(
        user_id=device.user_id,
        text=text,
        note=note,
        tags=tags,
        source_url=source_url or None,
        source_title=source_title or None,
        source_author=source_author or None,
        device_id=device.id,
        db=db,
        dedupe_on_import=True,
    )

    if not created:
        raise HTTPException(
            status_code=409,
            detail="Duplicate highlight for this source and original text",
        )

    create_reminder_for_highlight(
        user_id=device.user_id,
        highlight_id=highlight.id,
        db=db,
        preset=reminder_preset,
        remind_on=remind_on,
    )

    return {"id": str(highlight.id), "created_at": highlight.created_at.isoformat()}


@app.post("/api/highlights/moon-reader")
async def api_create_highlight_moon_reader(
    request: Request,
    db: Session = Depends(get_db),
):
    auth_header = request.headers.get("Authorization")
    device = get_device_from_auth_header(auth_header, db, required_scope="write")

    payload = await request.json()
    highlights = payload.get("highlights") if isinstance(payload, dict) else None
    if not isinstance(highlights, list) or not highlights:
        raise HTTPException(status_code=422, detail="Missing highlights payload")

    data = highlights[0] if isinstance(highlights[0], dict) else None
    if not data:
        raise HTTPException(status_code=422, detail="Invalid highlight payload")

    text = (data.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="Missing highlight text")

    note = (data.get("note") or "").strip() or None
    source_title = (data.get("title") or "").strip() or None
    source_author = (data.get("author") or "").strip() or None
    chapter = (data.get("chapter") or "").strip() or None
    raw_time = data.get("time")
    highlighted_at = (
        datetime.fromtimestamp(raw_time / 1000) if raw_time else None
    )

    highlight, created = create_highlight_with_metadata(
        user_id=device.user_id,
        text=text,
        note=note,
        tags=None,
        source_url=None,
        source_title=source_title,
        source_author=source_author,
        device_id=device.id,
        db=db,
        dedupe_on_import=True,
        location={"chapter": chapter} if chapter else None,
        highlighted_at=highlighted_at,
    )

    if not created:
        raise HTTPException(
            status_code=409,
            detail="Duplicate highlight for this source and original text",
        )

    return {"id": str(highlight.id), "created_at": highlight.created_at.isoformat()}


@app.get("/api/highlights")
def api_list_highlights(
    request: Request,
    q: Optional[str] = None,
    favorite: Optional[bool] = None,
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    sort: Literal[
        "recent-desc",
        "recent-asc",
        "favorite-desc",
        "favorite-asc",
    ] = "recent-desc",
    limit: int = API_HIGHLIGHTS_DEFAULT_LIMIT,
    cursor: Optional[str] = None,
    db: Session = Depends(get_db),
):
    auth_header = request.headers.get("Authorization")
    device = get_device_from_auth_header(auth_header, db, required_scope="read")

    from_dt = parse_api_datetime(from_date, "from_date")
    to_dt = parse_api_datetime(to_date, "to_date")
    cursor_dt = None
    cursor_id = None
    cursor_favorite: Optional[bool] = None
    if cursor:
        # Backward compatible: accept old cursor format for recent-desc.
        if sort == "recent-desc":
            try:
                cursor_dt = parse_api_datetime(cursor, "cursor")
            except HTTPException:
                cursor_payload = decode_api_cursor(cursor)
                cursor_sort = cursor_payload.get("sort")
                if cursor_sort and cursor_sort != sort:
                    raise HTTPException(status_code=422, detail="Cursor does not match sort")
                cursor_created_at = cursor_payload.get("created_at")
                cursor_id_value = cursor_payload.get("id")
                if not isinstance(cursor_created_at, str) or not isinstance(
                    cursor_id_value, str
                ):
                    raise HTTPException(status_code=422, detail="Invalid cursor")
                cursor_dt = parse_api_datetime(cursor_created_at, "cursor")
                cursor_id = cursor_id_value
        else:
            cursor_payload = decode_api_cursor(cursor)
            if cursor_payload.get("sort") != sort:
                raise HTTPException(status_code=422, detail="Cursor does not match sort")
            cursor_created_at = cursor_payload.get("created_at")
            cursor_id_value = cursor_payload.get("id")
            cursor_favorite_value = cursor_payload.get("is_favorite")
            if (
                not isinstance(cursor_created_at, str)
                or not isinstance(cursor_id_value, str)
                or not isinstance(cursor_favorite_value, bool)
            ):
                raise HTTPException(status_code=422, detail="Invalid cursor")
            cursor_dt = parse_api_datetime(cursor_created_at, "cursor")
            cursor_id = cursor_id_value
            cursor_favorite = cursor_favorite_value
    q = q.strip() if q else None
    limit = max(1, min(limit, API_HIGHLIGHTS_MAX_LIMIT))

    query = (
        db.query(Highlight)
        .options(
            joinedload(Highlight.source),
            joinedload(Highlight.tags),
            joinedload(Highlight.notes),
        )
        .outerjoin(Source, Highlight.source_id == Source.id)
        .filter(Highlight.user_id == device.user_id)
    )

    if q:
        search = f"%{q}%"
        query = query.filter(
            or_(
                Highlight.text.ilike(search),
                Highlight.notes.any(Note.body.ilike(search)),
                Highlight.page_title.ilike(search),
                Source.domain.ilike(search),
                Source.title.ilike(search),
                Source.author.ilike(search),
            )
        )
    if favorite is not None:
        query = query.filter(Highlight.is_favorite == favorite)
    effective_dt = _effective_date()
    if from_dt:
        query = query.filter(effective_dt >= from_dt)
    if to_dt:
        query = query.filter(effective_dt <= to_dt)
    if cursor_dt and cursor_id and sort == "recent-desc":
        query = query.filter(
            or_(
                effective_dt < cursor_dt,
                and_(effective_dt == cursor_dt, Highlight.id < cursor_id),
            )
        )
    elif cursor_dt and cursor_id and sort == "recent-asc":
        query = query.filter(
            or_(
                effective_dt > cursor_dt,
                and_(effective_dt == cursor_dt, Highlight.id > cursor_id),
            )
        )
    elif cursor_dt and cursor_id and sort == "favorite-desc" and cursor_favorite is not None:
        query = query.filter(
            or_(
                Highlight.is_favorite < cursor_favorite,
                and_(
                    Highlight.is_favorite == cursor_favorite,
                    effective_dt < cursor_dt,
                ),
                and_(
                    Highlight.is_favorite == cursor_favorite,
                    effective_dt == cursor_dt,
                    Highlight.id < cursor_id,
                ),
            )
        )
    elif cursor_dt and cursor_id and sort == "favorite-asc" and cursor_favorite is not None:
        query = query.filter(
            or_(
                Highlight.is_favorite > cursor_favorite,
                and_(
                    Highlight.is_favorite == cursor_favorite,
                    effective_dt > cursor_dt,
                ),
                and_(
                    Highlight.is_favorite == cursor_favorite,
                    effective_dt == cursor_dt,
                    Highlight.id > cursor_id,
                ),
            )
        )
    elif cursor_dt:
        query = query.filter(effective_dt < cursor_dt)

    if sort == "recent-asc":
        query = query.order_by(effective_dt.asc(), Highlight.id.asc())
    elif sort == "favorite-desc":
        query = query.order_by(
            Highlight.is_favorite.desc(), effective_dt.desc(), Highlight.id.desc()
        )
    elif sort == "favorite-asc":
        query = query.order_by(
            Highlight.is_favorite.asc(), effective_dt.asc(), Highlight.id.asc()
        )
    else:  # recent-desc
        query = query.order_by(effective_dt.desc(), Highlight.id.desc())

    highlights = query.limit(limit + 1).all()
    has_more = len(highlights) > limit
    page = highlights[:limit]
    next_cursor = (
        encode_api_cursor(
            {
                "sort": sort,
                "created_at": _effective_date(page[-1]).isoformat(),
                "id": str(page[-1].id),
                "is_favorite": bool(page[-1].is_favorite),
            }
        )
        if has_more and page
        else None
    )

    return {
        "items": [serialize_highlight_summary(h) for h in page],
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


@app.get("/api/sources")
def api_search_sources(
    request: Request,
    q: Optional[str] = None,
    source_type: Optional[str] = Query(None, alias="type"),
    order_by: Literal["recent", "highlights", "favorites", "name"] = "recent",
    order_dir: Optional[Literal["asc", "desc"]] = None,
    cursor: Optional[str] = None,
    limit: int = API_SOURCES_DEFAULT_LIMIT,
    db: Session = Depends(get_db),
):
    auth_header = request.headers.get("Authorization")
    device = get_device_from_auth_header(auth_header, db, required_scope="read")
    q = q.strip() if q else None
    limit = max(1, min(limit, API_SOURCES_MAX_LIMIT))

    if source_type:
        source_type = source_type.strip().lower()
        if source_type not in {SourceType.BOOK.value, SourceType.WEB.value}:
            raise HTTPException(status_code=422, detail="Invalid source type")

    source_name = func.coalesce(
        Source.display_name, Source.original_name, Source.title, Source.domain, ""
    )
    highlight_count = func.count(Highlight.id)
    active_highlight_count = func.sum(
        case((Highlight.status == HighlightStatus.ACTIVE, 1), else_=0)
    )
    favorite_highlight_count = func.sum(
        case((Highlight.is_favorite.is_(True), 1), else_=0)
    )
    last_highlight_at = func.max(func.coalesce(Highlight.highlighted_at, Highlight.created_at))
    recent_marker = func.coalesce(last_highlight_at, Source.created_at)

    query = (
        db.query(
            Source.id,
            Source.type,
            source_name.label("source_name"),
            Source.domain,
            Source.title,
            Source.author,
            highlight_count.label("highlight_count"),
            active_highlight_count.label("active_highlight_count"),
            favorite_highlight_count.label("favorite_highlight_count"),
            last_highlight_at.label("last_highlight_at"),
            Source.created_at.label("source_created_at"),
        )
        .outerjoin(
            Highlight,
            (Highlight.source_id == Source.id) & (Highlight.user_id == device.user_id),
        )
        .filter(Source.user_id == device.user_id)
    )

    if q:
        search = f"%{q}%"
        query = query.filter(
            or_(
                Source.display_name.ilike(search),
                Source.original_name.ilike(search),
                Source.domain.ilike(search),
                Source.title.ilike(search),
                Source.author.ilike(search),
                Source.notes.any(Note.body.ilike(search)),
            )
        )
    if source_type:
        query = query.filter(Source.type == SourceType(source_type))

    query = query.group_by(
        Source.id,
        Source.type,
        Source.display_name,
        Source.original_name,
        Source.title,
        Source.domain,
        Source.author,
        Source.created_at,
    )

    if order_dir is None:
        order_dir = "asc" if order_by == "name" else "desc"

    order_expr = {
        "recent": recent_marker,
        "highlights": highlight_count,
        "favorites": favorite_highlight_count,
        "name": source_name,
    }[order_by]

    cursor_sort_value: Optional[datetime | int | str] = None
    cursor_id: Optional[str] = None
    if cursor:
        payload = decode_api_cursor(cursor)
        if payload.get("order_by") != order_by or payload.get("order_dir") != order_dir:
            raise HTTPException(status_code=422, detail="Cursor does not match sort")
        cursor_id_value = payload.get("id")
        cursor_value = payload.get("value")
        if not isinstance(cursor_id_value, str):
            raise HTTPException(status_code=422, detail="Invalid cursor")
        cursor_id = cursor_id_value
        if order_by == "recent":
            if not isinstance(cursor_value, str):
                raise HTTPException(status_code=422, detail="Invalid cursor")
            cursor_sort_value = parse_api_datetime(cursor_value, "cursor")
        elif order_by in {"highlights", "favorites"}:
            if not isinstance(cursor_value, int):
                raise HTTPException(status_code=422, detail="Invalid cursor")
            cursor_sort_value = cursor_value
        else:  # name
            if not isinstance(cursor_value, str):
                raise HTTPException(status_code=422, detail="Invalid cursor")
            cursor_sort_value = cursor_value

    if cursor_sort_value is not None and cursor_id:
        if order_dir == "asc":
            query = query.having(
                or_(
                    order_expr > cursor_sort_value,
                    and_(order_expr == cursor_sort_value, Source.id > cursor_id),
                )
            )
        else:
            query = query.having(
                or_(
                    order_expr < cursor_sort_value,
                    and_(order_expr == cursor_sort_value, Source.id < cursor_id),
                )
            )

    if order_dir == "asc":
        query = query.order_by(order_expr.asc(), Source.id.asc())
    else:
        query = query.order_by(order_expr.desc(), Source.id.desc())
    query = query.limit(limit + 1)

    rows = query.all()
    has_more = len(rows) > limit
    page = rows[:limit]

    next_cursor = None
    if has_more and page:
        last = page[-1]
        if order_by == "recent":
            cursor_value = (
                last.last_highlight_at or last.source_created_at
            ).isoformat()
        elif order_by == "highlights":
            cursor_value = last.highlight_count
        elif order_by == "favorites":
            cursor_value = last.favorite_highlight_count or 0
        else:
            cursor_value = last.source_name
        next_cursor = encode_api_cursor(
            {
                "order_by": order_by,
                "order_dir": order_dir,
                "value": cursor_value,
                "id": str(last.id),
            }
        )

    return {
        "items": [
            {
                "source": serialize_source_summary(
                    source_id=str(row.id),
                    source_type=row.type,
                    name=row.source_name,
                    domain=row.domain,
                    title=row.title,
                    author=row.author,
                ),
                "highlight_count": row.highlight_count,
                "active_highlight_count": row.active_highlight_count or 0,
                "favorite_highlight_count": row.favorite_highlight_count or 0,
                "last_highlight_at": (
                    row.last_highlight_at.isoformat() if row.last_highlight_at else None
                ),
                "source_created_at": row.source_created_at.isoformat(),
            }
            for row in page
        ],
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


@app.get("/api/highlights/{highlight_id}")
def api_get_highlight(
    highlight_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    auth_header = request.headers.get("Authorization")
    device = get_device_from_auth_header(auth_header, db, required_scope="read")

    highlight = (
        db.query(Highlight)
        .options(
            joinedload(Highlight.source),
            joinedload(Highlight.tags),
            joinedload(Highlight.reminders),
            joinedload(Highlight.notes),
        )
        .filter(Highlight.id == highlight_id, Highlight.user_id == device.user_id)
        .first()
    )
    if not highlight:
        raise HTTPException(status_code=404, detail="Highlight not found")

    return serialize_highlight_detail(highlight)


@app.get("/highlights/{highlight_id}", response_class=HTMLResponse)
def get_highlight(
    highlight_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = get_highlight_for_user(highlight_id, user.id, db)
    if not highlight:
        raise HTTPException(status_code=404, detail="Highlight not found")

    if is_htmx(request):
        return templates.TemplateResponse(
            "partials/highlight_card.html",
            {
                "request": request,
                "highlight": highlight,
                "current_user": user,
            },
        )

    before, after = get_context_highlights(highlight, user.id, db)
    return templates.TemplateResponse(
        "detail.html",
        {
            "request": request,
            "highlight": highlight,
            "current_user": user,
            "context_before": before,
            "context_after": after,
        },
    )


@app.post("/highlights/{highlight_id}/reminders")
def create_or_update_reminder(
    highlight_id: str,
    request: Request,
    preset: Optional[str] = Form(None),
    remind_on: Optional[str] = Form(None),
    keep_open: Optional[str] = Form(None),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = get_highlight_for_user(highlight_id, user.id, db)
    if not highlight:
        raise HTTPException(status_code=404, detail="Highlight not found")

    now = datetime.utcnow()
    if remind_on:
        try:
            custom_date = datetime.strptime(remind_on, "%Y-%m-%d")
            resolved_remind_at = datetime(
                custom_date.year, custom_date.month, custom_date.day
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid custom reminder date")
    else:
        if not preset:
            raise HTTPException(status_code=400, detail="Missing reminder preset")
        resolved_remind_at = build_remind_at_from_preset(preset, now)

    reminder = Reminder(
        user_id=user.id,
        highlight_id=highlight_id,
        remind_at=resolved_remind_at,
    )
    db.add(reminder)
    db.commit()
    db.refresh(highlight)

    if is_htmx(request):
        return templates.TemplateResponse(
            "partials/reminders_panel.html",
            {
                "request": request,
                "highlight": highlight,
                "keep_open": bool(keep_open),
                "current_user": user,
            },
        )
    return RedirectResponse(url=f"/highlights/{highlight_id}", status_code=303)


@app.delete("/highlights/{highlight_id}/reminders/{reminder_id}")
def dismiss_highlight_reminder(
    highlight_id: str,
    reminder_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = get_highlight_for_user(highlight_id, user.id, db)
    if not highlight:
        raise HTTPException(status_code=404, detail="Highlight not found")

    reminder = (
        db.query(Reminder)
        .filter(
            Reminder.id == reminder_id,
            Reminder.user_id == user.id,
            Reminder.highlight_id == highlight_id,
        )
        .first()
    )
    if reminder:
        db.delete(reminder)
        db.commit()
    db.refresh(highlight)

    if is_htmx(request):
        return templates.TemplateResponse(
            "partials/reminders_panel.html",
            {
                "request": request,
                "highlight": highlight,
                "keep_open": True,
                "current_user": user,
            },
        )
    return RedirectResponse(url=f"/highlights/{highlight_id}", status_code=303)


@app.patch("/highlights/{highlight_id}")
def update_highlight(
    highlight_id: str,
    request: Request,
    text: str = Form(),
    tags: Optional[str] = Form(None),
    source_id: Optional[str] = Form(None),
    source_url: Optional[str] = Form(None),
    source_title: Optional[str] = Form(None),
    source_author: Optional[str] = Form(None),
    highlighted_at: Optional[str] = Form(None),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = (
        db.query(Highlight)
        .filter(Highlight.id == highlight_id, Highlight.user_id == user.id)
        .first()
    )
    if not highlight:
        raise HTTPException(status_code=404, detail="Highlight not found")

    if highlight.original_text is None:
        highlight.original_text = highlight.text
    highlight.text = text
    highlight.updated_at = datetime.utcnow()

    highlighted_at = highlighted_at.strip() if highlighted_at else None
    if highlighted_at:
        highlight.highlighted_at = datetime.strptime(highlighted_at, "%Y-%m-%d")
    else:
        highlight.highlighted_at = None

    # Convert empty strings to None
    source_id = source_id.strip() if source_id else None
    source_url = source_url.strip() if source_url else None
    source_title = source_title.strip() if source_title else None
    source_author = source_author.strip() if source_author else None
    tags = tags.strip() if tags else None

    source_id = source_id or None
    source_url = source_url or None
    source_title = source_title or None
    source_author = source_author or None
    tags = tags or None

    highlight.tags.clear()
    if tags:
        tag_names = [t.strip() for t in tags.split(",") if t.strip()]
        for tag_name in tag_names:
            tag = (
                db.query(Tag)
                .filter(Tag.user_id == user.id, Tag.name == tag_name)
                .first()
            )
            if not tag:
                tag = Tag(user_id=user.id, name=tag_name)
                db.add(tag)
                db.flush()
            highlight.tags.append(tag)

    if source_id:
        existing_source = get_source_for_user(source_id, user.id, db)
        if not existing_source:
            raise HTTPException(status_code=404, detail="Source not found")
        highlight.source_id = existing_source.id
        highlight.url = None
        highlight.page_title = None
        highlight.page_author = source_author or None
        fingerprint_text = highlight.original_text or text
        highlight.import_fingerprint = build_import_fingerprint(
            highlight.source_id, fingerprint_text
        )
    elif source_url or source_title:
        source, resolved_url, page_title, page_author = get_or_create_source(
            user_id=user.id,
            source_url=source_url,
            source_title=source_title,
            source_author=source_author,
            db=db,
        )
        highlight.source_id = source.id if source else None
        highlight.url = resolved_url
        highlight.page_title = page_title
        highlight.page_author = page_author
        fingerprint_text = highlight.original_text or text
        highlight.import_fingerprint = build_import_fingerprint(
            highlight.source_id, fingerprint_text
        )
    else:
        highlight.source_id = None
        highlight.url = None
        highlight.page_title = None
        highlight.page_author = None
        highlight.import_fingerprint = None

    db.commit()
    db.refresh(highlight)

    # Reload with relationships for response
    highlight = get_highlight_for_user(highlight_id, user.id, db)

    if is_htmx(request):
        return templates.TemplateResponse(
            "partials/highlight_card.html",
            {
                "request": request,
                "highlight": highlight,
                "current_user": user,
            },
        )
    return RedirectResponse(url=f"/highlights/{highlight_id}", status_code=303)


@app.get("/highlights/{highlight_id}/edit", response_class=HTMLResponse)
def get_highlight_edit(
    highlight_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = get_highlight_for_user(highlight_id, user.id, db)
    if not highlight:
        raise HTTPException(status_code=404)

    return templates.TemplateResponse(
        "partials/highlight_edit.html",
        {"request": request, "highlight": highlight, "current_user": user},
    )


@app.get("/highlights/{highlight_id}/add-tag", response_class=HTMLResponse)
def get_add_tag_modal(
    highlight_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = (
        db.query(Highlight)
        .filter(Highlight.id == highlight_id, Highlight.user_id == user.id)
        .first()
    )
    if not highlight:
        raise HTTPException(status_code=404)

    return templates.TemplateResponse(
        "partials/tag_modal.html",
        {"request": request, "highlight": highlight, "current_user": user},
    )


@app.post("/highlights/{highlight_id}/tags")
def add_tag_to_highlight(
    highlight_id: str,
    request: Request,
    tag_name: str = Form(),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = (
        get_highlight_for_user(highlight_id, user.id, db)
    )
    if not highlight:
        raise HTTPException(status_code=404)

    tag_name = tag_name.strip()
    if tag_name:
        tag = db.query(Tag).filter(Tag.user_id == user.id, Tag.name == tag_name).first()
        if not tag:
            tag = Tag(user_id=user.id, name=tag_name)
            db.add(tag)
            db.flush()

        if tag not in highlight.tags:
            highlight.tags.append(tag)
            db.commit()
            db.refresh(highlight)

    if is_htmx(request):
        return templates.TemplateResponse(
            "partials/highlight_card.html",
            {
                "request": request,
                "highlight": highlight,
                "current_user": user,
                "show_metadata": True,
            },
        )
    return RedirectResponse(url=f"/highlights/{highlight_id}", status_code=303)


@app.put("/highlights/{highlight_id}/favorite")
def toggle_favorite(
    request: Request,
    highlight_id: str,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = (
        get_highlight_for_user(highlight_id, user.id, db)
    )
    if not highlight:
        raise HTTPException(status_code=404)

    highlight.is_favorite = not highlight.is_favorite
    db.commit()
    db.refresh(highlight)

    if is_htmx(request):
        icon = (
            '<svg class="icon" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" data-fav="true">'
            '<path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"/></svg>'
            if highlight.is_favorite
            else '<svg class="icon" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" data-fav="false">'
            '<path stroke-linecap="round" stroke-linejoin="round" d="M21 8.25c0-2.485-2.099-4.5-4.688-4.5-1.935 0-3.597 1.126-4.312 2.733-.715-1.607-2.377-2.733-4.313-2.733C5.1 3.75 3 5.765 3 8.25c0 7.22 9 12 9 12s9-4.78 9-12z"/></svg>'
        )
        return HTMLResponse(icon)
    return RedirectResponse(url=f"/highlights/{highlight_id}", status_code=303)


@app.delete("/highlights/{highlight_id}")
def delete_highlight(
    request: Request,
    highlight_id: str,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = (
        db.query(Highlight)
        .filter(Highlight.id == highlight_id, Highlight.user_id == user.id)
        .first()
    )
    if not highlight:
        raise HTTPException(status_code=404)

    source_id = highlight.source_id
    db.delete(highlight)
    db.commit()

    if source_id:
        cleanup_orphaned_sources(user.id, db)

    if is_htmx(request):
        response = Response(status_code=200)
        response.headers["HX-Redirect"] = "/highlights"
        return response
    return RedirectResponse(url="/highlights", status_code=303)


@app.post("/highlights/{highlight_id}/archive")
def toggle_highlight_archive(
    highlight_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = get_highlight_for_user(highlight_id, user.id, db)
    if not highlight:
        raise HTTPException(status_code=404, detail="Highlight not found")

    highlight.status = (
        HighlightStatus.ARCHIVED
        if highlight.status == HighlightStatus.ACTIVE
        else HighlightStatus.ACTIVE
    )
    if highlight.status == HighlightStatus.ARCHIVED:
        db.query(Reminder).filter(
            Reminder.user_id == user.id, Reminder.highlight_id == highlight.id
        ).delete()
    db.commit()
    db.refresh(highlight)

    if is_htmx(request):
        return templates.TemplateResponse(
            "partials/highlight_card.html",
            {"request": request, "highlight": highlight, "current_user": user},
        )
    return RedirectResponse(url=f"/highlights/{highlight_id}", status_code=303)


@app.get("/api/ui/sources/search")
def ui_search_sources(
    q: Optional[str] = None,
    limit: int = 8,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    source_name = func.coalesce(
        Source.display_name, Source.original_name, Source.title, Source.domain, ""
    )
    last_used = func.max(func.coalesce(Highlight.highlighted_at, Highlight.created_at))
    query = (
        db.query(Source.id, Source.type, source_name.label("source_name"), Source.author, last_used.label("last_used"))
        .outerjoin(Highlight, (Highlight.source_id == Source.id) & (Highlight.user_id == user.id))
        .filter(Source.user_id == user.id)
        .group_by(Source.id, Source.type, Source.display_name, Source.original_name, Source.title, Source.domain, Source.author)
    )
    if q and q.strip():
        search = f"%{q.strip()}%"
        query = query.filter(
            or_(
                Source.display_name.ilike(search),
                Source.original_name.ilike(search),
                Source.title.ilike(search),
                Source.domain.ilike(search),
                Source.author.ilike(search),
            )
        )
    rows = query.order_by(func.coalesce(last_used, Source.created_at).desc()).limit(min(limit, 20)).all()
    return [{"id": str(r.id), "name": r.source_name, "type": r.type.value, "author": r.author} for r in rows]


@app.get("/sources", response_class=HTMLResponse)
def sources_page(
    request: Request,
    q: Optional[str] = None,
    author: Optional[str] = None,
    source_type: Optional[str] = Query(None, alias="type"),
    sort: Optional[str] = None,
    order_by: Literal["recent", "highlights", "favorites", "name"] = "recent",
    order_dir: Optional[Literal["asc", "desc"]] = None,
    device_id: Optional[str] = None,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    q = q.strip() if q else None
    author = author.strip() if author else None
    if source_type:
        source_type = source_type.strip().lower()
        if source_type not in {SourceType.BOOK.value, SourceType.WEB.value}:
            raise HTTPException(status_code=422, detail="Invalid source type")
    allowed_sorts = {
        "recent-desc",
        "recent-asc",
        "highlights-desc",
        "highlights-asc",
        "favorites-desc",
        "favorites-asc",
        "name-asc",
        "name-desc",
    }
    if sort:
        sort_value = sort.strip().lower()
        if sort_value not in allowed_sorts:
            raise HTTPException(status_code=422, detail="Invalid sort option")
        order_by, order_dir = sort_value.split("-", 1)

    if order_dir is None:
        order_dir = "asc" if order_by == "name" else "desc"

    source_name = func.coalesce(
        Source.display_name, Source.original_name, Source.title, Source.domain, ""
    )
    highlight_count = func.count(Highlight.id)
    active_highlight_count = func.sum(
        case((Highlight.status == HighlightStatus.ACTIVE, 1), else_=0)
    )
    favorite_highlight_count = func.sum(
        case((Highlight.is_favorite.is_(True), 1), else_=0)
    )
    last_highlight_at = func.max(func.coalesce(Highlight.highlighted_at, Highlight.created_at))
    recent_marker = func.coalesce(last_highlight_at, Source.created_at)

    query = (
        db.query(
            Source.id,
            Source.type,
            source_name.label("source_name"),
            Source.domain,
            Source.title,
            Source.author,
            highlight_count.label("highlight_count"),
            active_highlight_count.label("active_highlight_count"),
            favorite_highlight_count.label("favorite_highlight_count"),
            last_highlight_at.label("last_highlight_at"),
        )
        .outerjoin(
            Highlight,
            (Highlight.source_id == Source.id) & (Highlight.user_id == user.id),
        )
        .filter(Source.user_id == user.id)
    )

    if q:
        search = f"%{q}%"
        query = query.filter(
            or_(
                Source.display_name.ilike(search),
                Source.original_name.ilike(search),
                Source.domain.ilike(search),
                Source.title.ilike(search),
                Source.author.ilike(search),
                Source.notes.any(Note.body.ilike(search)),
            )
        )
    if author:
        query = query.filter(func.lower(Source.author) == author.lower())
    if source_type:
        query = query.filter(Source.type == SourceType(source_type))
    if device_id:
        query = query.filter(Highlight.device_id == device_id)

    query = query.group_by(
        Source.id,
        Source.type,
        Source.display_name,
        Source.original_name,
        Source.title,
        Source.domain,
        Source.author,
        Source.created_at,
    )

    order_expr = {
        "recent": recent_marker,
        "highlights": highlight_count,
        "favorites": favorite_highlight_count,
        "name": source_name,
    }[order_by]
    if order_dir == "asc":
        query = query.order_by(order_expr.asc(), source_name.asc())
    else:
        query = query.order_by(order_expr.desc(), source_name.asc())

    sources = query.all()
    devices = (
        db.query(Device)
        .filter(
            Device.user_id == user.id,
            Device.revoked_at.is_(None),
            Device.scope != DeviceScope.READ_ONLY,
        )
        .order_by(Device.name.asc())
        .all()
    )
    return templates.TemplateResponse(
        "sources.html",
        {
            "request": request,
            "sources": sources,
            "current_user": user,
            "q": q or "",
            "author": author or "",
            "source_type": source_type or "",
            "order_by": order_by,
            "order_dir": order_dir,
            "sort": f"{order_by}-{order_dir}",
            "devices": devices,
            "device_id": device_id or "",
        },
    )


@app.get("/sources/{source_id}", response_class=HTMLResponse)
def source_detail(
    source_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    source = get_source_for_user(source_id, user.id, db)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    highlight_count = (
        db.query(Highlight)
        .filter(Highlight.source_id == source_id, Highlight.user_id == user.id)
        .count()
    )
    highlights = (
        db.query(Highlight)
        .options(joinedload(Highlight.tags), joinedload(Highlight.notes))
        .filter(Highlight.source_id == source_id, Highlight.user_id == user.id)
        .order_by(_effective_date().desc())
        .limit(SOURCE_HIGHLIGHTS_PREVIEW_LIMIT)
        .all()
    )
    merge_targets = (
        db.query(Source)
        .filter(
            Source.user_id == user.id,
            Source.id != source.id,
            Source.type == source.type,
        )
        .order_by(
            func.coalesce(
                Source.display_name, Source.original_name, Source.title, Source.domain, ""
            ).asc()
        )
        .all()
    )

    return templates.TemplateResponse(
        "source_detail.html",
        {
            "request": request,
            "source": source,
            "highlights": highlights,
            "highlight_count": highlight_count,
            "merge_targets": merge_targets,
            "preview_limit": SOURCE_HIGHLIGHTS_PREVIEW_LIMIT,
            "current_user": user,
        },
    )


@app.patch("/sources/{source_id}")
def update_source_name(
    source_id: str,
    request: Request,
    display_name: str = Form(),
    source_author: Optional[str] = Form(None),
    source_type: Optional[str] = Form(None),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    source = get_source_for_user(source_id, user.id, db)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    display_name = display_name.strip()
    if not display_name:
        raise HTTPException(status_code=400, detail="Display name cannot be empty")

    source_author = source_author.strip() if source_author else None
    if source_type:
        source_type = source_type.strip().lower()
        if source_type not in {SourceType.BOOK.value, SourceType.WEB.value}:
            raise HTTPException(status_code=400, detail="Invalid source type")
        source.type = SourceType(source_type)
    source.display_name = display_name
    source.author = source_author
    source.updated_at = datetime.utcnow()
    db.commit()

    if is_htmx(request):
        response = Response(status_code=200)
        response.headers["HX-Redirect"] = f"/sources/{source_id}"
        return response
    return RedirectResponse(url=f"/sources/{source_id}", status_code=303)


@app.delete("/sources/{source_id}")
def delete_source(
    source_id: str,
    request: Request,
    cascade: Optional[str] = Form(None),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    source = get_source_for_user(source_id, user.id, db)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    cascade_delete = (cascade or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    highlights_query = db.query(Highlight).filter(
        Highlight.user_id == user.id, Highlight.source_id == source_id
    )
    if cascade_delete:
        highlights_query.delete(synchronize_session=False)
    else:
        highlights_query.update(
            {
                Highlight.source_id: None,
                Highlight.import_fingerprint: None,
            },
            synchronize_session=False,
        )

    db.delete(source)
    db.commit()

    if is_htmx(request):
        response = Response(status_code=200)
        response.headers["HX-Redirect"] = "/sources"
        return response
    return RedirectResponse(url="/sources", status_code=303)


@app.post("/sources/{source_id}/merge")
def merge_source(
    source_id: str,
    request: Request,
    target_source_id: str = Form(),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    source = get_source_for_user(source_id, user.id, db)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    target_source = get_source_for_user(target_source_id.strip(), user.id, db)
    if not target_source:
        raise HTTPException(status_code=404, detail="Target source not found")

    merge_sources(source, target_source, user.id, db)

    if is_htmx(request):
        response = Response(status_code=200)
        response.headers["HX-Redirect"] = f"/sources/{target_source.id}"
        return response
    return RedirectResponse(url=f"/sources/{target_source.id}", status_code=303)


@app.post("/highlights/{highlight_id}/notes")
def create_highlight_note(
    highlight_id: str,
    request: Request,
    body: str = Form(),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = get_highlight_for_user(highlight_id, user.id, db)
    if not highlight:
        raise HTTPException(status_code=404, detail="Highlight not found")

    body = body.strip()
    if not body:
        raise HTTPException(status_code=400, detail="Note cannot be empty")

    db.add(Note(user_id=user.id, highlight_id=highlight.id, body=body))
    db.commit()
    highlight = get_highlight_for_user(highlight_id, user.id, db)

    if is_htmx(request):
        return render_highlight_notes(request, highlight, user)
    return RedirectResponse(url=f"/highlights/{highlight_id}", status_code=303)


@app.get("/highlights/{highlight_id}/notes", response_class=HTMLResponse)
def get_highlight_notes(
    highlight_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    highlight = get_highlight_for_user(highlight_id, user.id, db)
    if not highlight:
        raise HTTPException(status_code=404, detail="Highlight not found")
    return render_highlight_notes(request, highlight, user)


@app.post("/sources/{source_id}/notes")
def create_source_note(
    source_id: str,
    request: Request,
    body: str = Form(),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    source = get_source_for_user(source_id, user.id, db)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    body = body.strip()
    if not body:
        raise HTTPException(status_code=400, detail="Note cannot be empty")

    db.add(Note(user_id=user.id, source_id=source.id, body=body))
    db.commit()
    source = get_source_for_user(source_id, user.id, db)

    if is_htmx(request):
        return render_source_notes(request, source, user)
    return RedirectResponse(url=f"/sources/{source_id}", status_code=303)


@app.get("/sources/{source_id}/notes", response_class=HTMLResponse)
def get_source_notes(
    source_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    source = get_source_for_user(source_id, user.id, db)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")
    return render_source_notes(request, source, user)


@app.get("/notes/{note_id}/edit", response_class=HTMLResponse)
def edit_note(
    note_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    note = db.query(Note).filter(Note.id == note_id, Note.user_id == user.id).first()
    if not note:
        raise HTTPException(status_code=404, detail="Note not found")

    return templates.TemplateResponse(
        "partials/note_edit.html",
        {"request": request, "note": note, "current_user": user},
    )


@app.patch("/notes/{note_id}")
def update_note(
    note_id: str,
    request: Request,
    body: str = Form(),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    note = db.query(Note).filter(Note.id == note_id, Note.user_id == user.id).first()
    if not note:
        raise HTTPException(status_code=404, detail="Note not found")

    body = body.strip()
    if not body:
        raise HTTPException(status_code=400, detail="Note cannot be empty")

    note.body = body
    note.updated_at = datetime.utcnow()
    db.commit()

    if note.highlight_id:
        highlight = get_highlight_for_user(note.highlight_id, user.id, db)
        if is_htmx(request):
            return render_highlight_notes(request, highlight, user)
        return RedirectResponse(url=f"/highlights/{note.highlight_id}", status_code=303)

    source = get_source_for_user(note.source_id, user.id, db)
    if is_htmx(request):
        return render_source_notes(request, source, user)
    return RedirectResponse(url=f"/sources/{note.source_id}", status_code=303)


@app.delete("/notes/{note_id}")
def delete_note(
    note_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    note = db.query(Note).filter(Note.id == note_id, Note.user_id == user.id).first()
    if not note:
        raise HTTPException(status_code=404, detail="Note not found")

    highlight_id = note.highlight_id
    source_id = note.source_id
    db.delete(note)
    db.commit()

    if highlight_id:
        highlight = get_highlight_for_user(highlight_id, user.id, db)
        if is_htmx(request):
            return render_highlight_notes(request, highlight, user)
        return RedirectResponse(url=f"/highlights/{highlight_id}", status_code=303)

    source = get_source_for_user(source_id, user.id, db)
    if is_htmx(request):
        return render_source_notes(request, source, user)
    return RedirectResponse(url=f"/sources/{source_id}", status_code=303)


# Quick search for nav dropdown
@app.get("/api/search-quick", response_class=HTMLResponse)
def search_quick(
    request: Request,
    q: Optional[str] = None,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    results = []
    source_results = []
    tag_search: Optional[str] = None
    q_text: Optional[str] = q
    if q and q.startswith("#"):
        parts = q[1:].split(None, 1)
        if parts:
            tag_search = parts[0]
            q_text = parts[1] if len(parts) > 1 else None

    # Tag autocomplete: when user is still typing a tag name (no space yet), suggest tags
    if q and q.startswith("#") and " " not in q[1:]:
        tag_prefix = q[1:]
        matching_tags = (
            db.query(Tag)
            .filter(Tag.user_id == user.id, Tag.name.ilike(f"{tag_prefix}%"))
            .order_by(Tag.name)
            .limit(8)
            .all()
        )
        if matching_tags:
            html = ""
            for tag in matching_tags:
                tag_name = html_lib.escape(tag.name)
                tag_url = quote(tag.name)
                html += f'<a href="/search?tag={tag_url}" class="search-dropdown-item" style="text-decoration:none;color:inherit;display:flex;align-items:center;gap:8px;"><span style="font-size:13px;font-weight:500;">#{tag_name}</span></a>'
            if tag_prefix:
                tag_prefix_text = html_lib.escape(tag_prefix)
                tag_prefix_url = quote(tag_prefix)
                html += f'<div class="search-dropdown-footer"><a href="/search?tag={tag_prefix_url}">Search highlights tagged "{tag_prefix_text}" →</a></div>'
            return html
        # No matching tags — fall through to show highlights (or empty)

    if q and len(q.strip()) >= 2:
        source_name = func.coalesce(
            Source.display_name, Source.original_name, Source.title, Source.domain, ""
        )
        if not tag_search:
            search_term = f"%{q}%"
            source_results = (
                db.query(Source.id, Source.type, source_name.label("source_name"), Source.author)
                .filter(Source.user_id == user.id)
                .filter(
                    or_(
                        Source.display_name.ilike(search_term),
                        Source.original_name.ilike(search_term),
                        Source.domain.ilike(search_term),
                        Source.title.ilike(search_term),
                        Source.author.ilike(search_term),
                        Source.notes.any(Note.body.ilike(search_term)),
                    )
                )
                .order_by(source_name.asc())
                .limit(3)
                .all()
            )

        base = (
            db.query(Highlight)
            .outerjoin(Source, Highlight.source_id == Source.id)
            .filter(Highlight.user_id == user.id)
        )
        if tag_search:
            base = base.filter(Highlight.tags.any(Tag.name == tag_search))
            if q_text:
                search_term = f"%{q_text}%"
                base = base.filter(
                    or_(
                        Highlight.text.ilike(search_term),
                        Highlight.notes.any(Note.body.ilike(search_term)),
                        Highlight.page_title.ilike(search_term),
                        Highlight.page_author.ilike(search_term),
                        Source.domain.ilike(search_term),
                        Source.title.ilike(search_term),
                        Source.author.ilike(search_term),
                    )
                )
        else:
            search_term = f"%{q}%"
            base = base.filter(
                or_(
                    Highlight.text.ilike(search_term),
                    Highlight.notes.any(Note.body.ilike(search_term)),
                    Highlight.page_title.ilike(search_term),
                    Highlight.page_author.ilike(search_term),
                    Source.domain.ilike(search_term),
                    Source.title.ilike(search_term),
                    Source.author.ilike(search_term),
                )
            )
        results = (
            base.options(joinedload(Highlight.source), joinedload(Highlight.tags))
            .order_by(_effective_date().desc())
            .limit(5)
            .all()
        )

    if not results and not source_results:
        return ""

    # Return dropdown HTML with bold matches
    html = ""
    for source in source_results:
        source_name = html_lib.escape(source.source_name or "Unknown source")
        source_type = html_lib.escape(source.type.value)
        author = html_lib.escape(source.author) if source.author else ""
        author_html = (
            f'<span style="color: var(--muted);"> · {author}</span>' if author else ""
        )
        html += f"""
        <a href="/sources/{source.id}" class="search-dropdown-item" style="text-decoration: none; color: inherit; display: block;">
            <div style="font-size: 13px; color: var(--muted-2); margin-bottom: 3px; text-transform: capitalize;">{source_type}</div>
            <div style="font-size: 14px; color: var(--text); font-weight: 500;">{source_name}{author_html}</div>
        </a>
        """

    for h in results:
        preview = h.text[:100] + "..." if len(h.text) > 100 else h.text
        # Apply highlighting
        highlighted_preview = highlight_matches(
            html_lib.escape(preview), html_lib.escape(q_text or "")
        )
        source_text = html_lib.escape(h.source.name if h.source else "No source")
        tag_chips = "".join(
            f'<span style="font-size:11px;background:var(--amber-bg);color:var(--amber-text);border-radius:4px;padding:1px 6px;margin-left:4px;">#{html_lib.escape(t.name)}</span>'
            for t in h.tags
        ) if tag_search else ""

        html += f"""
        <a href="/highlights/{h.id}" class="search-dropdown-item" style="text-decoration: none; color: inherit; display: block;">
            <div style="font-size: 13px; color: var(--muted); margin-bottom: 4px;">
                {source_text}{tag_chips}
            </div>
            <div style="font-size: 14px; color: var(--text-strong);">{highlighted_preview}</div>
        </a>
        """

    all_results_url = f"/search?q={quote(q or '')}"
    html += f"""
    <div class="search-dropdown-footer">
        <a href="{all_results_url}">See all results →</a>
    </div>
    """

    return html


@app.get("/search", response_class=HTMLResponse)
def search_page(
    request: Request,
    q: Optional[str] = None,
    source_type: Optional[str] = None,
    source_id: Optional[str] = None,
    tag: Optional[str] = None,
    device_id: Optional[str] = None,
    status: Optional[str] = None,
    favorite: Optional[str] = None,
    sort: Optional[str] = None,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    get_or_create_web_device(user.id, db, backfill=True)
    status_provided = status is not None
    status_filter = status if status not in (None, "", "all") else None

    # Parse #tag prefix from query string
    q_text: Optional[str] = q
    if q and q.startswith("#"):
        parts = q[1:].split(None, 1)
        if parts and not tag:
            tag = parts[0]
        q_text = parts[1] if len(parts) > 1 else None

    has_search = bool(
        q
        or source_type
        or source_id
        or tag
        or device_id
        or favorite
        or status_provided
    )
    results = []
    if has_search:
        query = (
            db.query(Highlight)
            .options(
                joinedload(Highlight.source),
                joinedload(Highlight.tags),
                joinedload(Highlight.notes),
            )
            .outerjoin(Source, Highlight.source_id == Source.id)
            .filter(Highlight.user_id == user.id)
        )

        if q_text:
            search_term = f"%{q_text}%"
            query = query.filter(
                or_(
                    Highlight.text.ilike(search_term),
                    Highlight.notes.any(Note.body.ilike(search_term)),
                    Highlight.page_title.ilike(search_term),
                    Highlight.page_author.ilike(search_term),
                    Source.domain.ilike(search_term),
                    Source.title.ilike(search_term),
                    Source.author.ilike(search_term),
                )
            )

        if source_type:
            query = query.filter(Source.type == source_type)

        if source_id:
            query = query.filter(Highlight.source_id == source_id)

        if tag:
            query = query.filter(Highlight.tags.any(Tag.name == tag))

        if device_id:
            query = query.filter(Highlight.device_id == device_id)

        if status_provided:
            if status_filter:
                query = query.filter(Highlight.status == HighlightStatus(status_filter))
        else:
            query = query.filter(Highlight.status == HighlightStatus("active"))

        if favorite == "true":
            query = query.filter(Highlight.is_favorite.is_(True))

        # Apply sorting
        if sort == "recent-asc":
            query = query.order_by(_effective_date().asc())
        elif sort == "relevance" and q_text:
            # For relevance, prioritize exact matches in text over note
            # This is a simple implementation; could be enhanced with full-text search
            query = query.order_by(
                Highlight.text.ilike(search_term).desc(), _effective_date().desc()
            )
        else:  # Default to recent-desc
            query = query.order_by(_effective_date().desc())

        results = query.all()

    if is_htmx(request):
        return templates.TemplateResponse(
            "partials/search_results.html",
            {
                "request": request,
                "results": results,
                "query": q,
                "source_type": source_type,
                "source_id": source_id,
                "tag": tag,
                "device_id": device_id,
                "status": status,
                "favorite": favorite,
                "sort": sort,
            },
        )

    devices = (
        db.query(Device)
        .filter(Device.user_id == user.id, Device.revoked_at.is_(None))
        .order_by(Device.created_at.desc())
        .all()
    )

    status_ui = status if status is not None else "active"
    return templates.TemplateResponse(
        "search.html",
        {
            "request": request,
            "results": results,
            "query": q,
            "source_type": source_type,
            "source_id": source_id,
            "tag": tag,
            "device_id": device_id,
            "status": status,
            "status_ui": status_ui,
            "favorite": favorite,
            "sort": sort,
            "devices": devices,
            "current_user": user,
        },
    )


@app.get("/reminders", response_class=HTMLResponse)
def reminders_page(
    request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)
):
    now = datetime.utcnow()
    reminders = (
        db.query(Reminder)
        .options(joinedload(Reminder.highlight).joinedload(Highlight.source))
        .filter(Reminder.user_id == user.id)
        .order_by(Reminder.remind_at.asc())
        .all()
    )
    return templates.TemplateResponse(
        "reminders.html",
        {
            "request": request,
            "reminders": reminders,
            "now": now,
            "current_user": user,
        },
    )


@app.delete("/reminders/{reminder_id}")
def dismiss_reminder_by_id(
    reminder_id: str,
    request: Request,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    reminder = (
        db.query(Reminder)
        .filter(Reminder.id == reminder_id, Reminder.user_id == user.id)
        .first()
    )
    if not reminder:
        raise HTTPException(status_code=404, detail="Reminder not found")

    db.delete(reminder)
    db.commit()

    if is_htmx(request):
        return HTMLResponse("", status_code=200)
    return RedirectResponse(url="/reminders", status_code=303)
