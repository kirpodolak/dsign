import os
import re
import time
import logging
from datetime import datetime
from typing import Dict, List, Optional, Union, Any
from flask import current_app
from sqlalchemy import func, text
from ..models import Playlist, PlaylistFiles
from .logger import ServiceLogger

class PlaylistService:
    def __init__(self, db_session, logger: Optional[Union[logging.Logger, ServiceLogger]] = None):
        """Инициализация сервиса плейлистов"""
        self.db_session = db_session
        self.logger = logger or ServiceLogger(self.__class__.__name__)

    def _get_m3u_export_dirs(self, primary_dir: str) -> List[str]:
        """
        Returns a list of candidate directories for M3U export.

        Primary is taken from config, but on some systems `static/playlists` may be
        root-owned or systemd-sandboxed which breaks writes. In that case we fall
        back to a writable directory under /var/lib/dsign.
        """
        fallback_dir = os.getenv("DSIGN_M3U_EXPORT_FALLBACK_DIR", "/var/lib/dsign/m3u")
        dirs: List[str] = []
        if primary_dir:
            dirs.append(primary_dir)
        if fallback_dir and fallback_dir not in dirs:
            dirs.append(fallback_dir)
        return dirs

    def _log_error(self, message: str, exc_info: bool = True, extra: Optional[Dict[str, Any]] = None):
        """Унифицированный метод для логирования ошибок"""
        extra_data = {'module': 'PlaylistService'}
        if extra:
            extra_data.update(extra)
        self.logger.error(message, exc_info=exc_info, extra=extra_data)

    def _log_info(self, message: str, extra: Optional[Dict[str, Any]] = None):
        """Унифицированный метод для информационных логов"""
        extra_data = {'module': 'PlaylistService'}
        if extra:
            extra_data.update(extra)
        self.logger.info(message, extra=extra_data)

    def _log_warning(self, message: str, extra: Optional[Dict[str, Any]] = None):
        """Унифицированный метод для предупреждений"""
        extra_data = {'module': 'PlaylistService'}
        if extra:
            extra_data.update(extra)
        self.logger.warning(message, extra=extra_data)

    def _log_debug(self, message: str, extra: Optional[Dict[str, Any]] = None):
        """Унифицированный метод для отладочных логов"""
        extra_data = {'module': 'PlaylistService'}
        if extra:
            extra_data.update(extra)
        self.logger.debug(message, extra=extra_data)

    def _safe_parse_datetime(self, dt_value) -> Optional[datetime]:
        """Безопасный парсер дат с логированием"""
        if dt_value is None:
            return None
        if isinstance(dt_value, datetime):
            return dt_value
        
        try:
            if isinstance(dt_value, str):
                try:
                    return datetime.fromisoformat(dt_value)
                except ValueError:
                    return datetime.strptime(dt_value, '%Y-%m-%d %H:%M:%S')
            elif isinstance(dt_value, (int, float)):
                return datetime.fromtimestamp(dt_value)
            return None
        except Exception as e:
            self._log_warning('Failed to parse datetime', {
                'value': dt_value,
                'error': str(e)
            })
            return None

    def _safe_isoformat(self, dt_value) -> Optional[str]:
        """Безопасное преобразование даты в строку ISO"""
        dt = self._safe_parse_datetime(dt_value)
        return dt.isoformat() if dt else None

    def get_active_playlist(self) -> Optional[Dict]:
        """Получение активного плейлиста"""
        from ..models import PlaybackStatus
        try:
            self._log_debug('Fetching active playlist')
            status = self.db_session.query(PlaybackStatus).first()
            
            if not status or not status.playlist_id:
                self._log_debug('No active playlist found')
                return None

            playlist = self.db_session.query(Playlist).get(status.playlist_id)
            if not playlist:
                self._log_warning('Active playlist not found in database', {
                    'playlist_id': status.playlist_id
                })
                return None

            result = {
                "id": playlist.id,
                "name": playlist.name,
                "status": status.status,
                "files_count": len(playlist.files) if playlist.files else 0
            }
            
            self._log_debug('Active playlist retrieved', {
                'playlist_id': playlist.id
            })
            return result
            
        except Exception as e:
            self._log_error('Failed to get active playlist', {
                'error': str(e)
            })
            return None

    def get_all_playlists(self) -> Dict[str, List[Dict]]:
        """Получение всех плейлистов"""
        try:
            self._log_debug('Fetching all playlists')
            playlists = (
                self.db_session.query(Playlist)
                .order_by(Playlist.sort_order.asc(), Playlist.id.asc())
                .all()
            )
            
            result = []
            for playlist in playlists:
                try:
                    result.append({
                        "id": playlist.id,
                        "name": playlist.name,
                        "customer": playlist.customer or "",
                        "files_count": len(playlist.files) if playlist.files else 0,
                        "created_at": self._safe_isoformat(playlist.created_at),
                        "last_modified": self._safe_isoformat(playlist.last_modified)
                    })
                except Exception as e:
                    self._log_warning('Skipping corrupt playlist', {
                        'playlist_id': playlist.id,
                        'error': str(e)
                    })
                    continue
            
            self._log_info('Playlists list retrieved', {
                'count': len(result)
            })
            return {"playlists": result}
            
        except Exception as e:
            self._log_error('Failed to get playlists', {
                'error': str(e)
            })
            raise RuntimeError("Failed to retrieve playlists") from e

    def create_playlist(self, data: Dict) -> Dict[str, int]:
        """Создание нового плейлиста"""
        try:
            self._log_debug('Creating new playlist', {
                'data': {k: v for k, v in data.items() if k != 'files'}  # Не логируем файлы
            })

            if not data or 'name' not in data:
                raise ValueError("Playlist name is required")

            max_order = (
                self.db_session.query(func.max(Playlist.sort_order)).scalar()
            )
            next_order = int(max_order if max_order is not None else -1) + 1

            playlist = Playlist(
                name=data['name'],
                customer=data.get('customer', ''),
                created_at=int(time.time()),
                last_modified=int(time.time()),
                sort_order=next_order,
            )
            
            self.db_session.add(playlist)
            self.db_session.commit()
            
            self._log_info('Playlist created successfully', {
                'playlist_id': playlist.id,
                'name': playlist.name
            })
            return {"playlist_id": playlist.id}
            
        except Exception as e:
            self.db_session.rollback()
            self._log_error('Failed to create playlist', {
                'error': str(e),
                'data': {k: v for k, v in data.items() if k != 'files'}
            })
            raise RuntimeError("Failed to create playlist") from e

    def get_playlist(self, playlist_id: int) -> Dict:
        """Получение информации о плейлисте"""
        try:
            self._log_debug('Fetching playlist', {
                'playlist_id': playlist_id
            })

            playlist = self.db_session.query(Playlist).get(playlist_id)
            if not playlist:
                raise ValueError(f"Playlist {playlist_id} not found")

            files = []
            for f in playlist.files:
                try:
                    files.append({
                        "id": f.id,
                        "name": f.file_name,
                        "duration": f.duration,
                        "order": f.order,
                        "created_at": self._safe_isoformat(f.created_at)
                    })
                except Exception as e:
                    self._log_warning('Skipping corrupt file', {
                        'file_id': f.id,
                        'playlist_id': playlist_id,
                        'error': str(e)
                    })
                    continue

            result = {
                "id": playlist.id,
                "name": playlist.name,
                "customer": playlist.customer or "",
                "created_at": self._safe_isoformat(playlist.created_at),
                "last_modified": self._safe_isoformat(playlist.last_modified),
                "files": files
            }
            
            self._log_info('Playlist retrieved', {
                'playlist_id': playlist_id,
                'file_count': len(files)
            })
            return result
            
        except Exception as e:
            self._log_error('Failed to get playlist', {
                'playlist_id': playlist_id,
                'error': str(e)
            })
            raise RuntimeError(f"Failed to get playlist {playlist_id}") from e

    def update_playlist(self, playlist_id: int, data: Dict) -> Dict[str, bool]:
        """Обновление информации о плейлисте"""
        try:
            self._log_debug('Updating playlist', {
                'playlist_id': playlist_id,
                'update_data': data
            })

            playlist = self.db_session.query(Playlist).get(playlist_id)
            if not playlist:
                raise ValueError(f"Playlist {playlist_id} not found")

            old_name = playlist.name
            
            if 'name' in data:
                playlist.name = data['name']
            if 'customer' in data:
                playlist.customer = data.get('customer', '')
            
            playlist.last_modified = int(time.time())
            self.db_session.commit()

            if 'name' in data and data['name'] != old_name:
                try:
                    self._generate_m3u_for_playlist(playlist, old_name)
                except Exception as m3u_error:
                    self._log_error('M3U update failed', {
                        'playlist_id': playlist_id,
                        'error': str(m3u_error)
                    })

            self._log_info('Playlist updated successfully', {
                'playlist_id': playlist_id
            })
            return {"success": True}
            
        except Exception as e:
            self.db_session.rollback()
            self._log_error('Failed to update playlist', {
                'playlist_id': playlist_id,
                'error': str(e)
            })
            raise RuntimeError(f"Failed to update playlist {playlist_id}") from e

    def _generate_m3u_for_playlist(self, playlist, old_name=None):
        """Генерация M3U файла для плейлиста"""
        try:
            config = current_app.config
            media_url = config['MEDIA_URL']
            export_dir = config['M3U_EXPORT_DIR']
            base_url = config.get('MEDIA_BASE_URL', 'http://localhost').rstrip('/')
            
            m3u_content = "#EXTM3U\n"
            for file in sorted(playlist.files, key=lambda x: x.order):
                if not file.file_name:
                    continue

                # External media keys (ext-<id>) are not real files on disk and are not exported to M3U.
                # They are resolved and played by the app/MPV directly.
                if str(file.file_name).startswith("ext-"):
                    continue
                
                file_path = os.path.join(config['MEDIA_ROOT'], file.file_name)
                if not os.path.exists(file_path):
                    self._log_warning('Media file not found', {
                        'file_path': file_path,
                        'playlist_id': playlist.id
                    })
                    continue
                
                file_ext = file.file_name.lower().split('.')[-1]
                if file.duration and file_ext in ['jpg', 'jpeg', 'png']:
                    m3u_content += f"#EXTVLCOPT:run-time={file.duration}\n"
                m3u_content += f"{base_url}{media_url}{file.file_name}\n"
        
            safe_name = re.sub(r'[\\/*?:"<>|]', "_", playlist.name)
            filename = f"{safe_name}.m3u"
            export_dirs = self._get_m3u_export_dirs(export_dir)

            last_error: Optional[str] = None
            generated_filepath: Optional[str] = None

            for candidate_dir in export_dirs:
                try:
                    os.makedirs(candidate_dir, exist_ok=True)
                    filepath = os.path.join(candidate_dir, filename)

                    # Atomic write to avoid partially-written files on reload.
                    tmp_path = f"{filepath}.tmp-{os.getpid()}-{int(time.time() * 1000)}"
                    with open(tmp_path, 'w', encoding='utf-8') as f:
                        f.write(m3u_content)
                    os.replace(tmp_path, filepath)

                    generated_filepath = filepath

                    # Удаляем старый файл если изменилось имя (best-effort).
                    if old_name and old_name != playlist.name:
                        old_safe_name = re.sub(r'[\\/*?:"<>|]', "_", old_name)
                        old_filename = f"{old_safe_name}.m3u"
                        for d in export_dirs:
                            old_filepath = os.path.join(d, old_filename)
                            if os.path.exists(old_filepath):
                                try:
                                    os.remove(old_filepath)
                                except Exception as e:
                                    self._log_warning('Failed to remove old M3U file', {
                                        'old_filepath': old_filepath,
                                        'error': str(e)
                                    })

                    break
                except PermissionError as e:
                    last_error = str(e)
                    self._log_warning('M3U export dir not writable, falling back', {
                        'primary_dir': export_dir,
                        'candidate_dir': candidate_dir,
                        'error': last_error
                    })
                    continue
                except OSError as e:
                    last_error = str(e)
                    self._log_warning('M3U export failed in candidate dir, falling back', {
                        'primary_dir': export_dir,
                        'candidate_dir': candidate_dir,
                        'error': last_error
                    })
                    continue

            self._log_info('M3U playlist generated', {
                'playlist_id': playlist.id,
                'filepath': generated_filepath
            })
            if not generated_filepath:
                raise RuntimeError(f"M3U generation failed: no writable export dir (last_error={last_error})")
            return True
            
        except Exception as e:
            self._log_error('M3U generation failed', {
                'playlist_id': playlist.id,
                'error': str(e)
            })
            raise RuntimeError("M3U generation failed") from e

    def delete_playlist(self, playlist_id):
        """Удаление плейлиста"""
        try:
            self._log_debug('Deleting playlist', {
                'playlist_id': playlist_id
            })

            m3u_result = self.delete_playlist_m3u(playlist_id)
            if not m3u_result['success']:
                self._log_warning('M3U deletion warning', {
                    'playlist_id': playlist_id,
                    'message': m3u_result.get('message')
                })

            playlist = self.db_session.query(Playlist).get(playlist_id)
            if not playlist:
                self._log_error('Playlist not found for deletion', {
                    'playlist_id': playlist_id
                })
                return {
                    "success": False,
                    "error": f"Playlist {playlist_id} not found",
                    "deleted_m3u": m3u_result['success']
                }

            self.db_session.delete(playlist)
            self.db_session.commit()
        
            self._log_info('Playlist deleted successfully', {
                'playlist_id': playlist_id,
                'playlist_name': playlist.name
            })
            return {
                "success": True,
                "message": f"Playlist {playlist_id} deleted successfully",
                "deleted_m3u": m3u_result['success'],
                "playlist_name": playlist.name
            }
            
        except Exception as e:
            self.db_session.rollback()
            self._log_error('Failed to delete playlist', {
                'playlist_id': playlist_id,
                'error': str(e)
            })
            return {
                "success": False,
                "error": str(e),
                "deleted_m3u": False
            }

    def delete_playlist_m3u(self, playlist_id):
        """Удаление M3U файла плейлиста"""
        try:
            playlist = self.db_session.query(Playlist).get(playlist_id)
            if not playlist:
                return {
                    "success": False,
                    "error": f"Playlist {playlist_id} not found"
                }

            safe_name = re.sub(r'[\\/*?:"<>|]', "_", playlist.name)
            filename = f"{safe_name}.m3u"
            primary_dir = current_app.config['M3U_EXPORT_DIR']
            export_dirs = self._get_m3u_export_dirs(primary_dir)

            deleted_any = False
            last_error: Optional[str] = None
            for d in export_dirs:
                filepath = os.path.join(d, filename)
                if not os.path.exists(filepath):
                    continue
                try:
                    os.remove(filepath)
                    deleted_any = True
                    self._log_info('M3U file deleted', {
                        'playlist_id': playlist_id,
                        'filepath': filepath
                    })
                except Exception as e:
                    last_error = str(e)
                    self._log_error('Failed to delete M3U file', {
                        'filepath': filepath,
                        'error': str(e)
                    })

            if deleted_any:
                return {
                    "success": True,
                    "message": "M3U file deleted"
                }

            # If the file doesn't exist in any known dir, treat as success.
            return {
                "success": True,
                "message": "M3U file not found (no action needed)"
                if not last_error
                else "M3U file deletion attempted but not fully confirmed"
            }
            
        except Exception as e:
            self._log_error('M3U deletion process failed', {
                'playlist_id': playlist_id,
                'error': str(e)
            })
            return {
                "success": False,
                "error": str(e)
            }

    def update_playlist_files(self, playlist_id: int, files_data: List) -> Dict[str, bool]:
        """Обновление файлов плейлиста"""
        try:
            self._log_debug('Updating playlist files', {
                'playlist_id': playlist_id,
                'file_count': len(files_data)
            })

            playlist = self.db_session.query(Playlist).get(playlist_id)
            if not playlist:
                raise ValueError(f"Playlist {playlist_id} not found")

            self.db_session.query(PlaylistFiles).filter_by(playlist_id=playlist_id).delete()
        
            for order, file_data in enumerate(files_data, start=1):
                if not file_data.get('file_name'):
                    raise ValueError("Missing required field: file_name")

                file_name = str(file_data['file_name'])

                # External media items are stored as synthetic keys ext-<id>.
                # They are not expected to exist on disk.
                if not file_name.startswith("ext-"):
                    file_path = os.path.join(current_app.config['MEDIA_ROOT'], file_name)
                    if not os.path.exists(file_path):
                        raise ValueError(f"File not found: {file_name}")
            
                pdf_mode = str(file_data.get('pdf_mode') or '').strip().lower()
                if pdf_mode not in ('auto', 'click'):
                    pdf_mode = None
                pdf_interval = file_data.get('pdf_interval')
                try:
                    pdf_interval = int(pdf_interval) if pdf_interval else None
                except (TypeError, ValueError):
                    pdf_interval = None

                new_file = PlaylistFiles(
                    playlist_id=playlist_id,
                    file_name=file_name,
                    duration=file_data.get('duration', 10),
                    muted=bool(file_data.get('muted', False)),
                    pdf_mode=pdf_mode,
                    pdf_interval=pdf_interval,
                    order=file_data.get('order', order)
                )
                self.db_session.add(new_file)
        
            playlist.last_modified = int(time.time())
            self.db_session.commit()
        
            try:
                self._generate_m3u_for_playlist(playlist)
            except Exception as m3u_error:
                self._log_error('M3U generation failed after update', {
                    'playlist_id': playlist_id,
                    'error': str(m3u_error)
                })
                return {
                    "success": True,
                    "warning": "Playlist saved but M3U generation failed"
                }
        
            self._log_info('Playlist files updated successfully', {
                'playlist_id': playlist_id,
                'file_count': len(files_data)
            })
            return {"success": True}
            
        except Exception as e:
            self.db_session.rollback()
            self._log_error('Failed to update playlist files', {
                'playlist_id': playlist_id,
                'error': str(e)
            })
            raise RuntimeError(f"Failed to update playlist files {playlist_id}") from e

    def get_playlist_items(self, playlist_id: int) -> Dict[str, Any]:
        """Строки плейлиста для редактора / модалки (без списка всего склада)."""
        playlist = self.db_session.query(Playlist).get(playlist_id)
        if not playlist:
            raise ValueError(f"Playlist {playlist_id} not found")

        ext_svc = getattr(current_app, "external_media_service", None)
        items: List[Dict[str, Any]] = []
        for f in sorted(playlist.files or [], key=lambda x: (int(x.order or 0), int(x.id or 0))):
            fn = f.file_name
            is_ext = str(fn).startswith("ext-")
            lower = str(fn).lower()
            ext_part = lower.rsplit(".", 1)[-1] if "." in lower else ""
            title = fn
            is_web = False
            provider = None
            if is_ext and ext_svc is not None:
                row = ext_svc.get_by_key(str(fn))
                if row is not None:
                    title = str(getattr(row, "title", "") or fn)
                    provider = str(getattr(row, "provider", "") or "") or None
                    is_web = (provider or "").lower() == "webpage"
            is_video = (is_ext and not is_web) or ext_part in {"mp4", "avi", "webm", "mov", "mkv", "m4v"}
            is_audio = (not is_ext) and ext_part in {
                "mp3", "wav", "ogg", "oga", "flac", "m4a", "aac", "opus"
            }
            items.append(
                {
                    "id": f.id,
                    "file_name": fn,
                    "title": title,
                    "provider": provider,
                    "is_web": is_web,
                    "order": f.order,
                    "duration": f.duration,
                    "muted": bool(getattr(f, "muted", False)),
                    "pdf_mode": getattr(f, "pdf_mode", None),
                    "pdf_interval": getattr(f, "pdf_interval", None),
                    "is_pdf": (not is_ext) and ext_part == "pdf",
                    "is_video": is_video,
                    "is_audio": is_audio,
                    "is_external": is_ext,
                }
            )
        return {"success": True, "playlist_id": playlist_id, "items": items}

    def append_playlist_items(self, playlist_id: int, keys: List[str]) -> Dict[str, Any]:
        """Добавить ключи в конец плейлиста (duration/muted по правилам склада)."""
        playlist = self.db_session.query(Playlist).get(playlist_id)
        if not playlist:
            raise ValueError(f"Playlist {playlist_id} not found")

        from dsign.services.file_service import FileService

        idle_logo = str(FileService.DEFAULT_LOGO or "idle_logo.jpg").lower()

        media_root = current_app.config.get("MEDIA_ROOT", "")
        ext_svc = getattr(current_app, "external_media_service", None)

        existing = {f.file_name for f in (playlist.files or [])}
        max_order = PlaylistFiles.get_max_order(playlist_id)
        next_order = int(max_order or 0)
        added: List[str] = []
        skipped: List[Dict[str, str]] = []

        def _default_duration(name: str) -> int:
            if str(name).startswith("ext-"):
                return 0
            low = str(name).lower()
            ext = low.rsplit(".", 1)[-1] if "." in low else ""
            if ext in {"jpg", "jpeg", "png", "gif"}:
                return 10
            if ext in {"mp4", "avi", "webm", "mov", "mkv", "m4v"}:
                return 0
            return 0

        for raw in keys or []:
            key = str(raw or "").strip()
            if not key:
                continue
            if key.lower() == idle_logo:
                skipped.append({"key": key, "reason": "idle_logo"})
                continue
            if key in existing:
                skipped.append({"key": key, "reason": "already_in_playlist"})
                continue

            if key.startswith("ext-"):
                if not ext_svc or not ext_svc.get_by_key(key):
                    skipped.append({"key": key, "reason": "not_found"})
                    continue
            else:
                fp = os.path.join(media_root, key)
                if not os.path.isfile(fp):
                    skipped.append({"key": key, "reason": "not_found"})
                    continue

            next_order += 1
            self.db_session.add(
                PlaylistFiles(
                    playlist_id=playlist_id,
                    file_name=key,
                    duration=_default_duration(key),
                    muted=False,
                    order=next_order,
                )
            )
            existing.add(key)
            added.append(key)

        playlist.last_modified = int(time.time())
        self.db_session.commit()

        try:
            self._generate_m3u_for_playlist(playlist)
        except Exception as m3u_error:
            self._log_error(
                "M3U generation failed after append",
                {"playlist_id": playlist_id, "error": str(m3u_error)},
            )
            return {
                "success": True,
                "added": added,
                "skipped": skipped,
                "warning": "Items appended but M3U generation failed",
            }

        self._log_info(
            "Playlist items appended",
            {"playlist_id": playlist_id, "added_count": len(added)},
        )
        return {"success": True, "added": added, "skipped": skipped}

    def _compact_playlist_orders(self, playlist_id: int) -> None:
        rows = (
            self.db_session.query(PlaylistFiles)
            .filter_by(playlist_id=playlist_id)
            .order_by(PlaylistFiles.order.asc(), PlaylistFiles.id.asc())
            .all()
        )
        for i, row in enumerate(rows, start=1):
            row.order = i

    def remove_storage_key_from_all_playlists(self, storage_key: str) -> None:
        """
        Удалить storage_key из всех PlaylistFiles, уплотнить order, перегенерировать M3U.
        Не делает commit — вызывающий код фиксирует транзакцию.
        """
        key = str(storage_key or "").strip()
        if not key:
            return

        pids = [
            r[0]
            for r in self.db_session.query(PlaylistFiles.playlist_id)
            .filter(PlaylistFiles.file_name == key)
            .distinct()
            .all()
        ]
        self.db_session.query(PlaylistFiles).filter(PlaylistFiles.file_name == key).delete(
            synchronize_session=False
        )
        self.db_session.flush()

        for pid in pids:
            self._compact_playlist_orders(pid)
            pl = self.db_session.query(Playlist).get(pid)
            if not pl:
                continue
            try:
                self._generate_m3u_for_playlist(pl)
            except Exception as e:
                self._log_warning(
                    "M3U regen failed after removing storage key from playlist",
                    {"playlist_id": pid, "key": key, "error": str(e)},
                )

    def reorder_playlists(self, playlist_ids: List[int]) -> Dict[str, bool]:
        """Persist home-page card order (playlists.sort_order)."""
        if not playlist_ids:
            raise ValueError("Playlist order is required")

        try:
            unique_ids = []
            seen = set()
            for raw in playlist_ids:
                pid = int(raw)
                if pid in seen:
                    continue
                seen.add(pid)
                unique_ids.append(pid)

            rows = (
                self.db_session.query(Playlist)
                .filter(Playlist.id.in_(unique_ids))
                .all()
            )
            by_id = {row.id: row for row in rows}
            if len(by_id) != len(unique_ids):
                missing = [pid for pid in unique_ids if pid not in by_id]
                raise ValueError(f"Unknown playlist id(s): {missing}")

            all_ids = {
                r[0]
                for r in self.db_session.query(Playlist.id).all()
            }
            if set(unique_ids) != all_ids:
                raise ValueError("Order must include every playlist")

            for idx, pid in enumerate(unique_ids):
                by_id[pid].sort_order = idx

            self.db_session.commit()
            self._log_info('Playlists reordered', {'count': len(unique_ids)})
            return {"success": True}
        except Exception as e:
            self.db_session.rollback()
            self._log_error('Failed to reorder playlists', {'error': str(e)})
            raise RuntimeError("Failed to reorder playlists") from e

    def reorder_single_item(self, playlist_id: int, item_id: int, new_position: int) -> bool:
        """Изменение порядка элементов плейлиста"""
        try:
            self._log_debug('Reordering playlist item', {
                'playlist_id': playlist_id,
                'item_id': item_id,
                'new_position': new_position
            })

            with self.db_session.begin():
                playlist = self.db_session.query(Playlist).get(playlist_id)
                if not playlist:
                    return False
                
                files = playlist.files_order or []
                
                if item_id not in files:
                    self._log_warning('Item not found in playlist', {
                        'playlist_id': playlist_id,
                        'item_id': item_id
                    })
                    return False
                
                files.remove(item_id)
                files.insert(new_position - 1, item_id)
                
                playlist.files_order = files
                self.db_session.commit()
                
                self._log_info('Playlist item reordered', {
                    'playlist_id': playlist_id,
                    'item_id': item_id,
                    'new_position': new_position
                })
                return True
                
        except Exception as e:
            self._log_error('Failed to reorder playlist item', {
                'playlist_id': playlist_id,
                'item_id': item_id,
                'error': str(e)
            })
            return False