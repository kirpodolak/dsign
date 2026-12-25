from flask import Blueprint, render_template, redirect, url_for, flash, send_from_directory, current_app, session, request, jsonify
from flask_login import login_required
from datetime import datetime
import time
from dsign.forms import SettingsForm, UploadLogoForm, PlaylistProfileForm
from dsign.services.settings_service import SettingsService
import requests
from dsign.extensions import db
from dsign.models import Playlist, PlaybackProfile, PlaylistProfileAssignment

def init_main_routes(main_bp: Blueprint, settings_service: SettingsService):

    def _cast_turn() -> dict:
        """TURN credentials for the wincast pages (coturn on the box)."""
        cfg = {}
        try:
            from pathlib import Path
            env = Path("/var/lib/dsign/config/turn.env")
            for line in env.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    cfg[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass
        return cfg

    @main_bp.after_request
    def _no_cache_html(response):
        # HTML pages must always be revalidated so UI updates (templates,
        # asset ?v= timestamps) are picked up after a deploy. Static files
        # (CSS/JS/images) are served outside this blueprint and keep their
        # long max-age; their cache-busting query string changes per page load.
        if response.headers.get('Content-Type', '').startswith('text/html'):
            response.headers['Cache-Control'] = 'no-cache, must-revalidate'
        return response

    @main_bp.route('/')
    @login_required
    def index():
        settings = settings_service.get_current_settings()
        
        return render_template(
            'index.html',
            settings=settings,
            default_logo_cache_buster=int(datetime.now().timestamp()),
            timestamp=int(time.time()),
        )

    @main_bp.route('/settings')
    @login_required
    def settings():
        try:
            # Get profiles with their assignments
            profiles = db.session.query(PlaybackProfile).all()
            
            # Get current settings
            current_settings = settings_service.get_current_settings()
            
            # Get playlists with their assigned profiles
            playlists = db.session.query(Playlist).all()
            playlist_data = []
            
            for playlist in playlists:
                assignment = db.session.query(PlaylistProfileAssignment).filter_by(
                    playlist_id=playlist.id
                ).first()
                
                playlist_data.append({
                    'id': playlist.id,
                    'name': playlist.name,
                    'profile_id': assignment.profile_id if assignment else None
                })
            
            # Get current profile
            current_profile = None
            if current_settings.get('profile_id'):
                current_profile = db.session.query(PlaybackProfile).get(
                    current_settings['profile_id']
                )
            
            return render_template(
                'settings.html',
                profiles=profiles,
                current_settings=current_settings,
                playlists={'playlists': playlist_data},
                current_profile=current_profile,
                timestamp=int(time.time()),
            )
                
        except Exception as e:
            current_app.logger.error(f"Settings route error: {str(e)}", exc_info=True)
            return render_template(
                'settings.html',
                profiles=[],
                current_settings={},
                playlists={'playlists': []},
                current_profile=None,
                timestamp=int(time.time()),
            ), 500
    
    @main_bp.route('/favicon.ico')
    def favicon():
        return "", 204

    @main_bp.route('/gallery')
    @login_required
    def gallery():
        """Рендеринг галереи медиа"""
        return render_template('gallery.html', timestamp=int(time.time()))

    @main_bp.route('/playlist')
    @login_required
    def playlist():
        """Рендеринг страницы плейлистов"""
        return render_template('playlist.html', timestamp=int(time.time()))
        
    @main_bp.route('/cast/receive')
    def cast_receive():
        # Public on purpose: shown in the on-box kiosk chrome (fresh profile,
        # no session). The /cast socket namespace still requires the
        # per-session token + PIN pair, so the page alone grants nothing.
        import socket as _socket

        def _primary_ip() -> str:
            s = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
            try:
                s.connect(("8.8.8.8", 80))  # no traffic is actually sent
                return str(s.getsockname()[0])
            except OSError:
                return "127.0.0.1"
            finally:
                s.close()

        hint_host = request.host
        try:
            if hint_host.startswith("127.0.0.1") or hint_host.startswith("localhost"):
                hint_host = _primary_ip()
        except Exception:
            pass
        return render_template(
            'cast_receive.html',
            pin=str(request.args.get('pin') or ''),
            token=str(request.args.get('token') or ''),
            name=str(request.args.get('name') or '')[:120],
            hint_host=hint_host,
            turn_host=hint_host,
            turn_user=_cast_turn().get('DSIGN_TURN_USER', ''),
            turn_pass=_cast_turn().get('DSIGN_TURN_PASS', ''),
            timestamp=int(time.time()),
        )

    @main_bp.route('/cast/send')
    def cast_send():
        turn = _cast_turn()
        return render_template(
            'cast_send.html',
            turn_user=turn.get('DSIGN_TURN_USER', ''),
            turn_pass=turn.get('DSIGN_TURN_PASS', ''),
            timestamp=int(time.time()),
        )

    @main_bp.route('/cast/debug')
    def cast_debug():
        # GET only: the beacon rides on GET because the global Flask-WTF
        # CSRF guard rejects unauthenticated POSTs (the kiosk has no session
        # cookie) — and GETs are not CSRF-checked at all.
        from dsign.services.cast_registry import CAST_DEBUG
        if request.args.get('role') is not None:
            role = str(request.args.get('role') or '')[:8]
            pin = str(request.args.get('pin') or '')[:8]
            if role in ('rx', 'tx') and pin.isdigit():
                import json as _json
                try:
                    stats = _json.loads(str(request.args.get('stats') or '{}'))
                except ValueError:
                    stats = {}
                CAST_DEBUG[f"{role}:{pin}"] = stats
            return jsonify({"success": True})
        return jsonify(CAST_DEBUG)

    @main_bp.route('/playlist/<int:playlist_id>')
    @login_required
    def edit_playlist(playlist_id):
        """Render playlist editing page"""
        try:
            playlist = db.session.query(Playlist).get(playlist_id)
            if not playlist:
                flash('Playlist not found', 'error')
                return redirect(url_for('main.index'))

            return render_template('playlist.html', playlist_id=playlist_id, timestamp=int(time.time()))
        except Exception as e:
            current_app.logger.error(f"Error loading playlist {playlist_id}: {str(e)}")
            flash('Error loading playlist', 'error')
            return redirect(url_for('main.index'))