import logging
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, date, time as dt_time
from typing import Any, List, Dict, Optional
from .extensions import db, bcrypt
import time
from sqlalchemy import event

logger = logging.getLogger(__name__)

class User(db.Model, UserMixin):
    __tablename__ = 'users'
    
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    
    def set_password(self, password):
        """Hash password using bcrypt"""
        self.password = bcrypt.generate_password_hash(password).decode('utf-8')
        self.password_version = 'bcrypt'
    
    def check_password(self, password):
        """Check password using bcrypt"""
        if not self.password:
            return False
            
        try:
            if self.password.startswith(('$2a$', '$2b$')):
                return bcrypt.check_password_hash(self.password, password)
            else:
                return check_password_hash(self.password, password)
        except Exception as e:
            logger.error(f"Password verification failed: {str(e)}")
            return False
    
    def upgrade_password(self, new_password: str, force: bool = False) -> bool:
        if not new_password:
            raise ValueError("Password cannot be empty")

        if not force and self.password.startswith(('$2a$', '$2b$')):
            return False

        try:
            self.set_password(new_password)
            db.session.commit()
            logger.info(f"Password upgraded to bcrypt for user {self.username}")
            return True
        except Exception as e:
            db.session.rollback()
            logger.error(f"Failed to upgrade password for user {self.username}: {str(e)}")
            raise

class PlaylistFiles(db.Model):
    """Модель файлов в плейлисте"""
    __tablename__ = 'playlist_files'
    __table_args__ = (
        # Уникальный индекс для предотвращения дубликатов позиций
        db.UniqueConstraint('playlist_id', 'order', name='uq_playlist_file_order'),
        # Индекс для ускорения сортировки
        db.Index('ix_playlist_file_order', 'playlist_id', 'order'),
    )
    
    id = db.Column(db.Integer, primary_key=True)
    playlist_id = db.Column(db.Integer, db.ForeignKey('playlists.id', ondelete='CASCADE'), nullable=False)
    file_name = db.Column(db.String(255), nullable=False)
    duration = db.Column(db.Integer)
    # Per-item audio toggle (mainly useful for videos). Stored in DB and applied during playback.
    muted = db.Column(db.Boolean, nullable=False, default=False)
    # PDF items: page-flip mode — 'auto' (flip every pdf_interval seconds) or
    # 'click' (advance with a presenter clicker / keyboard). NULL = click.
    pdf_mode = db.Column(db.String(16), nullable=True)
    pdf_interval = db.Column(db.Integer, nullable=True)
    order = db.Column(db.Integer, nullable=False)  # Теперь обязательное поле
    created_at = db.Column(db.Integer, default=lambda: int(time.time()))
    
    @property
    def order_or_id(self):
        """Возвращает порядок или ID (fallback)"""
        return self.order if self.order is not None else self.id
    
    @property
    def created_dt(self):
        """Возвращает дату создания как datetime"""
        return datetime.fromtimestamp(self.created_at) if self.created_at else None

    @classmethod
    def get_max_order(cls, playlist_id: int) -> int:
        """Получить максимальный порядковый номер в плейлисте"""
        from sqlalchemy import func
        max_order = db.session.query(func.max(cls.order)).filter(
            cls.playlist_id == playlist_id
        ).scalar()
        return max_order if max_order else 0
        
    def validate_order(self):
        """Проверка корректности порядка"""
        if self.order is None:
            raise ValueError("Order cannot be null")
        if self.order < 1:
            raise ValueError("Order must be positive")

    @staticmethod
    def reorder_items(playlist_id: int, new_order: list[int]):
        """
        Массовое обновление позиций элементов
        Args:
            playlist_id: ID плейлиста
            new_order: Список ID элементов в новом порядке
        """
        from sqlalchemy import case
        try:
            # Создаем CASE выражение для массового обновления
            order_case = case(
                {id: index for index, id in enumerate(new_order, 1)},
                value=PlaylistFiles.id
            )
            
            db.session.query(PlaylistFiles).filter(
                PlaylistFiles.playlist_id == playlist_id,
                PlaylistFiles.id.in_(new_order)
            ).update({
                'order': order_case
            }, synchronize_session=False)
            
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            raise RuntimeError(f"Reorder failed: {str(e)}") from e
        
    def __repr__(self) -> str:
        return f'<PlaylistFile {self.id} [{self.order}]: {self.file_name}>'

class Playlist(db.Model):
    """Модель плейлиста"""
    __tablename__ = 'playlists'
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    customer = db.Column(db.String(100))
    
    files = db.relationship(
        'PlaylistFiles', 
        backref='playlist', 
        lazy=True, 
        cascade='all, delete-orphan',
        order_by='PlaylistFiles.order'
    )
    
    created_at = db.Column(db.Integer, default=lambda: int(time.time()))
    last_modified = db.Column(db.Integer, default=lambda: int(time.time()))
    sort_order = db.Column(db.Integer, default=0, nullable=False, server_default='0')
    kind = db.Column(db.String(16), default='media', nullable=False, server_default='media')
    airplay_name = db.Column(db.String(120))
    airplay_pin = db.Column(db.String(8))
    
    @property
    def files_count(self):
        """Количество файлов в плейлисте"""
        return len(self.files) if self.files else 0

    @property
    def preview_filename(self) -> Optional[str]:
        """First playlist item filename for dashboard thumbnail."""
        if not self.files:
            return None
        first = sorted(self.files, key=lambda f: f.order_or_id)[0]
        return first.file_name if first else None
    
    @property
    def created_dt(self):
        """Дата создания как datetime"""
        return datetime.fromtimestamp(self.created_at) if self.created_at else None
    
    @property
    def modified_dt(self):
        """Дата изменения как datetime"""
        return datetime.fromtimestamp(self.last_modified) if self.last_modified else None
    
    def to_dict(self, include_files: bool = False) -> Dict:
        """Сериализация в словарь"""
        def safe_timestamp(ts):
            if ts is None:
                return None
            return datetime.fromtimestamp(ts).isoformat() if isinstance(ts, (int, float)) else ts
            
        result = {
            'id': self.id,
            'name': self.name,
            'customer': self.customer,
            'created_at': safe_timestamp(self.created_at),
            'last_modified': safe_timestamp(self.last_modified),
            'files_count': self.files_count,
            'preview_filename': self.preview_filename,
            'sort_order': int(self.sort_order or 0),
            'kind': str(self.kind or 'media'),
            'airplay_name': self.airplay_name or '',
            'airplay_pin': self.airplay_pin or '',
        }
        
        if include_files:
            result['files'] = [{
                'id': f.id,
                'file_name': f.file_name,
                'duration': f.duration,
                'order': f.order,
                'created_at': safe_timestamp(f.created_at)
            } for f in sorted(self.files, key=lambda x: x.order_or_id)]
            
        return result

class ScheduleRule(db.Model):
    """Расписание воспроизведения плейлиста по времени."""
    __tablename__ = 'schedule_rules'

    id = db.Column(db.Integer, primary_key=True)
    playlist_id = db.Column(db.Integer, db.ForeignKey('playlists.id'), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    archived_at = db.Column(db.DateTime, nullable=True)

    days_of_week = db.Column(db.Integer, default=0)
    start_time = db.Column(db.Time, nullable=False)
    end_time = db.Column(db.Time, nullable=False)

    repeat_type = db.Column(db.String(16), default='weekly')
    valid_from = db.Column(db.Date, nullable=True)
    valid_until = db.Column(db.Date, nullable=True)

    priority = db.Column(db.Integer, default=5)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    playlist = db.relationship('Playlist', backref='schedule_rules')

    def __repr__(self) -> str:
        return f'<ScheduleRule {self.id} playlist={self.playlist_id}>'

class ScheduleException(db.Model):
    """Skip a single rule occurrence on a calendar date (D2.5)."""
    __tablename__ = 'schedule_exceptions'

    id = db.Column(db.Integer, primary_key=True)
    rule_id = db.Column(db.Integer, db.ForeignKey('schedule_rules.id'), nullable=False)
    exception_date = db.Column(db.Date, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    rule = db.relationship('ScheduleRule', backref='exceptions')

    __table_args__ = (
        db.UniqueConstraint('rule_id', 'exception_date', name='uq_schedule_exception_rule_date'),
    )

    def __repr__(self) -> str:
        return f'<ScheduleException rule={self.rule_id} date={self.exception_date}>'

class PlaybackPause(db.Model):
    """Saved pause position per playlist (resume-from-here support)."""

    __tablename__ = "playback_pause"

    playlist_id = db.Column(db.Integer, primary_key=True)
    item_index = db.Column(db.Integer, nullable=False, default=0)
    media_key = db.Column(db.String(512), nullable=False, default="")
    position_sec = db.Column(db.Float, nullable=False, default=0.0)
    updated_at = db.Column(db.Integer, default=lambda: int(time.time()))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "playlist_id": self.playlist_id,
            "item_index": self.item_index,
            "media_key": self.media_key,
            "position_sec": self.position_sec,
            "updated_at": self.updated_at,
        }


class PlaybackStatus(db.Model):
    """Модель статуса воспроизведения"""
    __tablename__ = 'playback_status'
    
    id = db.Column(db.Integer, primary_key=True, default=1)
    playlist_id = db.Column(db.Integer, db.ForeignKey('playlists.id'))
    status = db.Column(db.String(20), default='stopped')
    timestamp = db.Column(db.Integer, default=lambda: int(time.time()))

    source = db.Column(db.String(16), default='idle')
    rule_id = db.Column(db.Integer, db.ForeignKey('schedule_rules.id'), nullable=True)
    previous_source = db.Column(db.String(16), nullable=True)
    previous_rule_id = db.Column(db.Integer, db.ForeignKey('schedule_rules.id'), nullable=True)
    previous_playlist_id = db.Column(db.Integer, db.ForeignKey('playlists.id'), nullable=True)
    
    @property
    def timestamp_dt(self):
        """Временная метка как datetime"""
        return datetime.fromtimestamp(self.timestamp) if self.timestamp else None
        
    playlist = db.relationship('Playlist', foreign_keys=[playlist_id], backref='playback_statuses')
    previous_playlist = db.relationship('Playlist', foreign_keys=[previous_playlist_id])
    
    def __repr__(self) -> str:
        return f'<PlaybackStatus {self.status}>'
        
    def to_dict(self) -> Dict:
        return {
            'status': self.status,
            'playlist_id': self.playlist_id,
            'timestamp': self.timestamp_dt.isoformat() if self.timestamp_dt else None,
            'source': self.source or 'idle',
            'rule_id': self.rule_id,
            'previous_source': self.previous_source,
            'previous_rule_id': self.previous_rule_id,
            'previous_playlist_id': self.previous_playlist_id,
        }

class PlaybackProfile(db.Model):
    """Профиль воспроизведения"""
    __tablename__ = 'playback_profiles'
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    profile_type = db.Column(db.String(20), nullable=False)  # 'idle' или 'playlist'
    settings = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.Integer, default=lambda: int(time.time()))
    
    @property
    def created_dt(self):
        """Дата создания как datetime"""
        return datetime.fromtimestamp(self.created_at) if self.created_at else None

class ExternalMedia(db.Model):
    """
    External media item referenced by URL (e.g., Rutube / VK Video).

    Stored separately from local filesystem media so it can be shown in Gallery,
    added to playlists, and resolved to a playback URL.
    """
    __tablename__ = 'external_media'

    id = db.Column(db.Integer, primary_key=True)
    url = db.Column(db.Text, nullable=False, unique=True)
    provider = db.Column(db.String(32), nullable=False)  # 'rutube' | 'vkvideo' | 'unknown'

    title = db.Column(db.String(255))
    thumbnail_url = db.Column(db.Text)

    # Optional: store resolved direct URL (may expire) + fetch time.
    resolved_url = db.Column(db.Text)
    resolved_at = db.Column(db.Integer)
    # Optional: headers required to access resolved_url (some providers require UA/Referer/Cookie).
    # Stored as JSON dict {header: value}.
    http_headers = db.Column(db.JSON)

    created_at = db.Column(db.Integer, default=lambda: int(time.time()), nullable=False)
    last_checked_at = db.Column(db.Integer)

    @property
    def created_dt(self):
        return datetime.fromtimestamp(self.created_at) if self.created_at else None

    def to_media_file_dict(self) -> Dict:
        """
        Return a dict compatible with existing /api/media/files payload.
        `filename` becomes a stable synthetic key: ext-<id>
        """
        is_web = str(self.provider or "").lower() == "webpage"
        return {
            "filename": f"ext-{self.id}",
            "path": self.url,
            "size": 0,
            "modified": float(self.created_at or int(time.time())),
            "type": "webpage" if is_web else "external",
            "mimetype": "text/html" if is_web else "video/external",
            "is_video": not is_web,
            "is_web": is_web,
            "is_external": True,
            "external": {
                "id": self.id,
                "url": self.url,
                "provider": self.provider,
                "title": self.title,
                "thumbnail_url": self.thumbnail_url,
            },
        }


class MediaFolder(db.Model):
    """User-defined folder for organizing warehouse media (gallery metadata only)."""

    __tablename__ = "media_folders"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.Integer, default=lambda: int(time.time()), nullable=False)


class MediaItemMeta(db.Model):
    """
    Assigns a storage key (local filename or ext-<id>) to a folder.
    No row means the item is unsorted (virtual «Несортированное»).
    """

    __tablename__ = "media_item_meta"

    storage_key = db.Column(db.String(512), primary_key=True)
    folder_id = db.Column(
        db.Integer,
        db.ForeignKey("media_folders.id", ondelete="CASCADE"),
        nullable=False,
    )


class PlaylistProfileAssignment(db.Model):
    """Связь плейлиста с профилем воспроизведения"""
    __tablename__ = 'playlist_profile_assignments'
    
    id = db.Column(db.Integer, primary_key=True)
    playlist_id = db.Column(db.Integer, db.ForeignKey('playlists.id'), unique=True)
    profile_id = db.Column(db.Integer, db.ForeignKey('playback_profiles.id'))
    assigned_at = db.Column(db.Integer, default=lambda: int(time.time()))
    
    @property
    def assigned_dt(self):
        """Дата назначения как datetime"""
        return datetime.fromtimestamp(self.assigned_at) if self.assigned_at else None

# Автоматическое обновление временных меток
@event.listens_for(Playlist, 'before_update')
def update_modified_timestamp(mapper, connection, target):
    target.last_modified = int(time.time())