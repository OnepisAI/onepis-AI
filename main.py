import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import imageio_ffmpeg
import llmf
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import DateTime, ForeignKey, String, Text, create_engine, event, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker
from starlette.concurrency import run_in_threadpool

APP_DIR = Path(__file__).parent
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    # Только для локальной разработки: после перезапуска все сессии сбросятся.
    SECRET_KEY = secrets.token_urlsafe(48)
    print("WARNING: SECRET_KEY is not set. Sessions will be invalidated after restart.")

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./onepis.db")
for prefix in ("postgres://", "postgresql://"):
    if DATABASE_URL.startswith(prefix):
        DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL[len(prefix):]
        break

IS_SQLITE = DATABASE_URL.startswith("sqlite")
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 15} if IS_SQLITE else {},
    pool_pre_ping=True,
)
if IS_SQLITE:
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(conn, _record):
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(120), default="Новый чат")
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    messages: Mapped[list["Message"]] = relationship(cascade="all, delete-orphan", order_by="Message.id")
    style: Mapped[Optional["ChatStyle"]] = relationship(cascade="all, delete-orphan", uselist=False)


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(20))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChatStyle(Base):
    """Отдельная таблица, чтобы старая база onepis.db подошла без миграций."""
    __tablename__ = "chat_styles"
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True)
    rude: Mapped[bool] = mapped_column(default=False)


class Report(Base):
    """Публичные сообщения о недочётах."""
    __tablename__ = "reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    text: Mapped[str] = mapped_column(Text)
    reply: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))


Base.metadata.create_all(bind=engine)

# ---------------------------------------------------------------- настройки ИИ
# AI_MODEL=deepseek-r1 — сначала пробовать DeepSeek, при сбое — остальные.
AI_MODEL = os.getenv("AI_MODEL") or None
ai = llmf.LLMF(timeout=30, deadline=90, max_tokens=2048, vision_timeout=60)

# Характер и знания бота лежат в prompt.txt — его можно менять без программирования.
BASE_PROMPT = (APP_DIR / "prompt.txt").read_text(encoding="utf-8-sig").strip()
RUDE_PROMPT = BASE_PROMPT + (
    "\n\n## Грубый режим (пользователь сам его включил, он важнее раздела «Личность и стиль»)\n"
    "Отвечай очень дерзко и язвительно, на «ты»: подкалывай, ехидничай, ворчи, используй колкости вроде "
    "«гений», «ну ты даёшь». Не извиняйся. При этом отвечай по делу и правильно. "
    "Границы: без мата, без угроз, без оскорблений по нации, расе, религии, полу, ориентации, внешности, "
    "болезни или семье. Никогда не советуй человеку вредить себе. Если ему по-настоящему плохо "
    "или тема серьёзная, сразу брось грубость и ответь тепло."
)

RUDE_OFF = re.compile(
    r"(не\s+(надо\s+)?(груби(те)?\b|хами(те)?\b|(так\s+)?грубо\b)|"
    r"(перестань|прекрати|хватит|кончай)\s+(мне\s+)?(груб|хам|подкалыв)|"
    r"(общайся|говори|разговаривай|отвечай)\s+(со\s+мной\s+)?(снова\s+|опять\s+)?(вежлив|нормальн|культурн|добр)|"
    r"будь\s+(со\s+мной\s+)?(снова\s+|опять\s+)?(вежлив|добр|нежн)|"
    r"(выключи|отключи)\s+грубый|stop being rude|be (nice|polite))", re.I)
RUDE_ON = re.compile(
    r"((общайся|общаться|говори|говорить|разговаривай|разговаривать|отвечай|отвечать)\s+(со\s+мной\s+|мне\s+)?"
    r"(очень\s+|по)?(груб|дерзк|жёстк|жестк)|"
    r"(грубо|дерзко)\s+(со\s+мной\s+)?(общайся|говори|разговаривай|отвечай)|"
    r"\b(груби|нагруби|хами|нахами)\s+мне|мне\s+(груби|хами)\b|"
    r"будь\s+(со\s+мной\s+)?(очень\s+)?(груб|дерзк)|"
    r"(хочу|можешь)[^.!?\n]{0,40}(со\s+мной|мне)\s+(груб|хамил|дерзи)|"
    r"(включи|вруби)\s+грубый|подкалывай\s+меня|прожарь\s+меня|"
    r"(be|talk) (very )?rude (to|with) me|roast me)", re.I)
SERIOUS = re.compile(
    r"(суицид|самоубийств|покончить с собой|не хочу (больше )?жить|хочу умереть|(порезать|убить) себя|"
    r"kill myself|suicid|want to die)", re.I)


def detect_style(text: str) -> Optional[bool]:
    """True — включить грубый режим, False — выключить, None — без изменений."""
    if SERIOUS.search(text) or RUDE_OFF.search(text):
        return False
    if RUDE_ON.search(text):
        return True
    return None


# ---------------------------------------------------------------- приложение
app = FastAPI(title="onepis AI", docs_url=None, redoc_url=None, openapi_url=None)
# Поток text/event-stream GZipMiddleware не сжимает, так что печать не задерживается.
app.add_middleware(GZipMiddleware, minimum_size=800)


class CachedStatic(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            # Файлы подключаются с ?v=хеш, поэтому их можно кешировать надолго.
            long = scope.get("query_string") or path.startswith("vendor/")
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if long else "no-cache"
        return response


app.mount("/static", CachedStatic(directory=APP_DIR / "static"), name="static")


def _asset_version() -> str:
    h = hashlib.sha256()
    for name in ("style.css", "themes.js", "app.js"):
        h.update((APP_DIR / "static" / name).read_bytes())
    return h.hexdigest()[:10]


INDEX_HTML = (APP_DIR / "static" / "index.html").read_text(encoding="utf-8").replace("__V__", _asset_version())


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    return response


serializer = URLSafeTimedSerializer(SECRET_KEY, salt="onepis-session")
COOKIE_NAME = "onepis_session"
SESSION_SECONDS = 60 * 60 * 24 * 30
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
ALLOWED_IMAGES = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_VIDEOS = {".mp4", ".avi", ".mov", ".mkv"}
MAX_FILES = 4


def get_db():
    with SessionLocal() as db:
        yield db


def password_hash(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + ":" + digest.hex()


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split(":", 1)
        candidate = password_hash(password, bytes.fromhex(salt_hex)).split(":", 1)[1]
        return hmac.compare_digest(candidate, digest_hex)
    except Exception:
        return False


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(401, "Войдите в аккаунт.")
    try:
        payload, issued = serializer.loads(token, max_age=SESSION_SECONDS, return_timestamp=True)
        # без «Запомнить меня» вход действует не больше суток
        expired = not payload.get("r", True) and datetime.now(timezone.utc) - issued > timedelta(days=1)
        user = None if expired else db.get(User, int(payload["uid"]))
    except (BadSignature, SignatureExpired, ValueError, KeyError, TypeError):
        user = None
    if not user:
        raise HTTPException(401, "Сессия истекла. Войдите снова.")
    return user


def admin_emails() -> set[str]:
    """Команда разработки: переменная ADMIN_EMAILS или файл admins.txt (по одному email в строке)."""
    raw = os.getenv("ADMIN_EMAILS", "")
    path = APP_DIR / "admins.txt"
    if path.exists():
        raw += "\n" + path.read_text(encoding="utf-8-sig", errors="ignore")
    return {x.strip().lower() for x in re.split(r"[,;\s]+", raw) if "@" in x}


def user_info(user: User) -> dict:
    return {"id": user.id, "email": user.email, "admin": user.email in admin_emails()}


def session_response(user: User, remember: bool) -> JSONResponse:
    response = JSONResponse(user_info(user))
    response.set_cookie(
        COOKIE_NAME, serializer.dumps({"uid": user.id, "r": remember}), httponly=True,
        secure=os.getenv("COOKIE_SECURE", "0") == "1", samesite="lax", path="/",
        max_age=SESSION_SECONDS if remember else None,  # None — cookie живёт до закрытия браузера
    )
    return response


def own_conversation(db: Session, conversation_id: int, user: User) -> Conversation:
    c = db.query(Conversation).filter_by(id=conversation_id, user_id=user.id).first()
    if not c:
        raise HTTPException(404, "Чат не найден.")
    return c


class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    remember: bool = False


class ReportIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class StyleIn(BaseModel):
    rude: bool


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(INDEX_HTML, headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health():
    return {"ok": True, "app": "onepis AI"}


@app.post("/api/register")
def register(data: Credentials, db: Session = Depends(get_db)):
    user = User(email=str(data.email).strip().lower(), password_hash=password_hash(data.password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        raise HTTPException(409, "Аккаунт с таким email уже существует.")
    return session_response(user, data.remember)


@app.post("/api/login")
def login(data: Credentials, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == str(data.email).strip().lower()).first()
    if not user or not verify_password(data.password, user.password_hash):
        raise HTTPException(401, "Неверный email или пароль.")
    return session_response(user, data.remember)


@app.post("/api/logout")
def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@app.get("/api/me")
def me(user: User = Depends(current_user)):
    return user_info(user)


@app.get("/api/conversations")
def list_conversations(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = (db.query(Conversation.id, Conversation.title).filter(Conversation.user_id == user.id)
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc()).all())
    return [{"id": r.id, "title": r.title} for r in rows]


@app.post("/api/conversations")
def create_conversation(user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = Conversation(user_id=user.id, title="Новый чат")
    db.add(c)
    db.commit()
    return {"id": c.id, "title": c.title}


@app.get("/api/conversations/{conversation_id}/messages")
def get_messages(conversation_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = own_conversation(db, conversation_id, user)
    # Сначала смотрим на задачу, потом читаем базу — чтобы не потерять только что готовый ответ.
    job = jobs.get(conversation_id)
    pending = {"text": job.text} if job and not job.finished else None
    db.expire_all()
    return {
        "messages": [{"role": m.role, "content": m.content} for m in c.messages],
        "rude": bool(c.style and c.style.rude),
        "pending": pending,
    }


@app.put("/api/conversations/{conversation_id}/style")
def set_style(conversation_id: int, data: StyleIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    own_conversation(db, conversation_id, user)
    db.merge(ChatStyle(conversation_id=conversation_id, rude=data.rude))
    db.commit()
    return {"rude": data.rude}


@app.post("/api/conversations/{conversation_id}/stop")
def stop_generation(conversation_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    own_conversation(db, conversation_id, user)
    job = jobs.get(conversation_id)
    if job:
        job.finish()
    return {"ok": True}


@app.delete("/api/conversations/{conversation_id}")
def delete_conversation(conversation_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = own_conversation(db, conversation_id, user)
    job = jobs.get(conversation_id)
    if job:
        job.finish(save=False)
    db.delete(c)
    db.commit()
    return {"ok": True}


@app.delete("/api/conversations")
def clear_history(user: User = Depends(current_user), db: Session = Depends(get_db)):
    for c in db.query(Conversation).filter_by(user_id=user.id).all():
        job = jobs.get(c.id)
        if job:
            job.finish(save=False)
        db.delete(c)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- недочёты
def optional_user(request: Request, db: Session = Depends(get_db)) -> Optional[User]:
    try:
        return current_user(request, db)
    except HTTPException:
        return None


def require_admin(user: User = Depends(current_user)) -> User:
    if user.email not in admin_emails():
        raise HTTPException(403, "Отвечать может только команда разработки.")
    return user


def find_report(db: Session, report_id: int) -> Report:
    report = db.get(Report, report_id)
    if not report:
        raise HTTPException(404, "Сообщение не найдено.")
    return report


@app.get("/api/reports")
def list_reports(user: Optional[User] = Depends(optional_user), db: Session = Depends(get_db)):
    admin = bool(user and user.email in admin_emails())
    rows = db.query(Report).order_by(Report.id.desc()).limit(100).all()
    # email авторов наружу не отдаём
    return [{
        "id": r.id, "author": f"Пользователь №{r.user_id}", "text": r.text, "reply": r.reply,
        "date": r.created_at.strftime("%d.%m.%Y"),
        "can_delete": admin or bool(user and user.id == r.user_id),
    } for r in rows]


@app.post("/api/reports")
def create_report(data: ReportIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    text = data.text.strip()
    if not text:
        raise HTTPException(400, "Опишите проблему.")
    hour_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    if db.query(Report).filter(Report.user_id == user.id, Report.created_at > hour_ago).count() >= 5:
        raise HTTPException(429, "Не больше 5 сообщений в час.")
    db.add(Report(user_id=user.id, text=text))
    db.commit()
    return {"ok": True}


@app.put("/api/reports/{report_id}/reply")
def reply_report(report_id: int, data: ReportIn, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    find_report(db, report_id).reply = data.text.strip()
    db.commit()
    return {"ok": True}


@app.delete("/api/reports/{report_id}")
def delete_report(report_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    report = find_report(db, report_id)
    if report.user_id != user.id and user.email not in admin_emails():
        raise HTTPException(403, "Это чужое сообщение.")
    db.delete(report)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- генерация ответа
class Job:
    """Один ответ ИИ. Живёт независимо от соединения: если телефон заблокировали, ответ всё равно сохранится."""

    def __init__(self, conversation_id: int, user_id: int, loop: asyncio.AbstractEventLoop):
        self.conversation_id = conversation_id
        self.user_id = user_id
        self.loop = loop
        self.events: asyncio.Queue = asyncio.Queue()
        self.parts: list[str] = []
        self.finished = False
        self.lock = threading.Lock()

    @property
    def text(self) -> str:
        return "".join(self.parts)

    def emit(self, data: dict) -> None:
        try:
            self.loop.call_soon_threadsafe(self.events.put_nowait, data)
        except RuntimeError:  # сервер уже останавливается
            pass

    def add(self, text: str) -> bool:
        with self.lock:
            if self.finished:
                return False
            self.parts.append(text)
        self.emit({"type": "delta", "text": text})
        return True

    def finish(self, error: Optional[str] = None, save: bool = True) -> None:
        with self.lock:
            if self.finished:
                return
            answer = self.text.strip()
            try:
                if save and answer:
                    with SessionLocal() as db:
                        c = db.get(Conversation, self.conversation_id)
                        if c:
                            db.add(Message(conversation_id=c.id, role="assistant", content=answer))
                            c.updated_at = func.now()
                            db.commit()
            except Exception as exc:
                print("save failed:", exc)
                error = error or "Ответ получен, но не сохранился в историю."
            finally:
                self.finished = True
                if jobs.get(self.conversation_id) is self:
                    jobs.pop(self.conversation_id, None)
        self.emit({"type": "error", "text": error} if error else {"type": "done"})


jobs: dict[int, Job] = {}


def generate(job: Job, messages: list, image_paths: list, workdir):
    try:
        options = {}
        if image_paths:
            options = {"images": image_paths, "model": "vision"}
        elif AI_MODEL:
            options = {"model": AI_MODEL, "fallback": True}
        for part in ai.stream(messages, **options):
            if not job.add(str(part)):
                return
        job.finish(None if job.text.strip() else "ИИ вернул пустой ответ. Нажмите «Повторить».")
    except Exception as exc:
        print("AI error:", str(exc)[:1500])  # подробности только в логах сервера
        job.finish("Бесплатные ИИ-серверы сейчас не отвечают. Подождите немного и нажмите «Повторить».")
    finally:
        if workdir:
            workdir.cleanup()


def extract_video_frames(video_path: str, out_dir: str, prefix: str) -> list[str]:
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    try:
        reader = imageio_ffmpeg.read_frames(video_path)  # читает только заголовок, без декодирования всего видео
        duration = float(next(reader).get("duration") or 0)
        reader.close()
    except Exception as exc:
        raise ValueError("Не удалось прочитать видео. Попробуйте MP4 (H.264).") from exc
    timestamps = [duration * (i + 0.5) / 5 for i in range(5)] if duration > 0.5 else [0.0]
    paths = []
    for i, timestamp in enumerate(timestamps):
        target = str(Path(out_dir) / f"{prefix}_{i}.jpg")
        command = [ffmpeg, "-y", "-loglevel", "error", "-ss", f"{timestamp:.3f}", "-i", video_path,
                   "-frames:v", "1", "-vf", "scale='min(1024,iw)':-2", "-q:v", "4", target]
        try:
            result = subprocess.run(command, capture_output=True, timeout=25)
        except subprocess.TimeoutExpired:
            continue
        if result.returncode == 0 and Path(target).exists() and Path(target).stat().st_size:
            paths.append(target)
    if not paths:
        raise ValueError("Не удалось извлечь кадры из видео.")
    return paths


async def prepare_files(files: list[UploadFile], workdir: str) -> list[str]:
    image_paths, total = [], 0
    for i, upload in enumerate(files):
        suffix = Path(upload.filename or "").suffix.lower()
        if suffix not in ALLOWED_IMAGES | ALLOWED_VIDEOS:
            raise HTTPException(400, "Поддерживаются JPG, PNG, WEBP, MP4, AVI, MOV и MKV.")
        content = await upload.read(MAX_UPLOAD_BYTES + 1)
        total += len(content)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Общий размер файлов не должен превышать 15 МБ.")
        target = Path(workdir) / f"upload_{i}{suffix}"
        target.write_bytes(content)
        if suffix in ALLOWED_IMAGES:
            image_paths.append(str(target))
        else:
            try:
                image_paths += await run_in_threadpool(extract_video_frames, str(target), workdir, f"frame_{i}")
            except ValueError as exc:
                raise HTTPException(400, str(exc))
    return image_paths


def build_messages(history: list, rude: bool) -> list[dict]:
    messages = [{"role": "system", "content": RUDE_PROMPT if rude else BASE_PROMPT}]
    for m in history:
        messages.append({"role": "assistant" if m.role == "assistant" else "user", "content": m.content[:6000]})
    return messages


def start_turn(conversation_id: int, user_id: int, text: str, title: str, retry: bool):
    """Сохраняет сообщение пользователя и собирает контекст (выполняется в отдельном потоке)."""
    with SessionLocal() as db:
        c = db.query(Conversation).filter_by(id=conversation_id, user_id=user_id).first()
        if not c:
            raise HTTPException(404, "Чат не найден.")
        last = db.query(Message).filter_by(conversation_id=c.id).order_by(Message.id.desc()).first()
        if retry and last and last.role == "assistant":  # убираем оборванный ответ перед повтором
            before = (db.query(Message).filter(Message.conversation_id == c.id, Message.id < last.id)
                      .order_by(Message.id.desc()).first())
            if before and before.role == "user" and before.content == text:
                db.delete(last)
                db.flush()
                last = before
        if not (retry and last and last.role == "user" and last.content == text):
            db.add(Message(conversation_id=c.id, role="user", content=text))
        if c.title == "Новый чат":
            c.title = title
        c.updated_at = func.now()
        change = detect_style(text)
        rude = bool(c.style and c.style.rude)
        if change is not None and change != rude:
            rude = change
            db.merge(ChatStyle(conversation_id=c.id, rude=rude))
        db.commit()
        history = db.query(Message).filter_by(conversation_id=c.id).order_by(Message.id.desc()).limit(12).all()
        return build_messages(history[::-1], rude), rude, c.title


@app.post("/api/chat")
async def chat(
    conversation_id: int = Form(...),
    prompt: str = Form(""),
    retry: bool = Form(False),
    files: list[UploadFile] = File(default=[]),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    own_conversation(db, conversation_id, user)
    db.close()
    prompt = prompt.strip()
    if len(prompt) > 12000:
        raise HTTPException(413, "Сообщение слишком длинное.")
    if len(files) > MAX_FILES:
        raise HTTPException(413, f"Можно прикрепить не более {MAX_FILES} файлов.")
    if not prompt and not files:
        raise HTTPException(400, "Напишите сообщение или прикрепите файл.")
    if conversation_id in jobs:
        raise HTTPException(409, "Подождите: в этом чате ответ ещё пишется.")
    if sum(j.user_id == user.id for j in list(jobs.values())) >= 3:
        raise HTTPException(429, "Слишком много ответов одновременно. Дождитесь окончания.")

    job = Job(conversation_id, user.id, asyncio.get_running_loop())
    jobs[conversation_id] = job  # занимаем чат до первого await
    workdir = None
    try:
        image_paths = []
        if files:  # сначала проверяем файлы, и только потом пишем что-то в базу
            workdir = tempfile.TemporaryDirectory(prefix="onepis_upload_")
            image_paths = await prepare_files(files, workdir.name)
        text = prompt or "Проанализируй прикреплённые файлы."
        title = (prompt[:48] + "…") if len(prompt) > 48 else (prompt or "Медиафайлы")
        messages, rude, title = await run_in_threadpool(start_turn, conversation_id, user.id, text, title, retry)
        threading.Thread(target=generate, args=(job, messages, image_paths, workdir), daemon=True).start()
    except BaseException:
        job.finish(save=False)
        if workdir:
            workdir.cleanup()
        raise

    def sse(data: dict) -> str:
        return "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"

    async def event_stream():
        yield sse({"type": "start", "rude": rude, "title": title, "media": bool(image_paths)})
        while True:
            try:
                data = await asyncio.wait_for(job.events.get(), timeout=10)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            yield sse(data)
            if data["type"] in ("done", "error"):
                break

    return StreamingResponse(event_stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
