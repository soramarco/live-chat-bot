import os
import asyncio
import threading
import json
import time
import tempfile
import sys
import email.utils
import hashlib
import re
import shutil
import subprocess
from pathlib import Path
from threading import Thread

from dotenv import load_dotenv

# Charge un éventuel .env, sans écraser les variables définies dans le panneau Altare.
load_dotenv(override=False)

import discord
from discord.ext import commands
from flask import Flask, jsonify, request, send_from_directory, abort, url_for

# Render captures stdout/stderr; line buffering makes startup and retry diagnostics
# visible immediately instead of appearing delayed or out of order.
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except (AttributeError, OSError):
    pass

app = Flask(__name__)
BOT_BUILD_ID = "2026-12-22-async-video-ingest-v1"

STORAGE_FILE = os.environ.get("BOT_STORAGE_FILE", "bot_storage.json")
QUEUE_STATE_FILE = os.environ.get("BOT_QUEUE_STATE_FILE", "bot_queue_state.json")
TARGET_CHANNEL_ID = 1544497366814560318  # Salon Discord Live Chat

# Normalisation serveur des pièces jointes vidéo : tous les clients reçoivent
# le même MP4 H.264/AAC au lieu de devoir décoder le codec d'origine.
MEDIA_CACHE_DIR = os.path.abspath(os.environ.get("LIVECHAT_MEDIA_DIR", "livechat_media"))
MAX_VIDEO_ATTACHMENT_BYTES = int(os.environ.get("LIVECHAT_MAX_VIDEO_BYTES", str(80 * 1024 * 1024)))
MAX_VIDEO_DURATION_SECONDS = int(os.environ.get("LIVECHAT_MAX_VIDEO_DURATION_SECONDS", "300"))
VIDEO_TRANSCODE_TIMEOUT_SECONDS = int(os.environ.get("LIVECHAT_TRANSCODE_TIMEOUT_SECONDS", "240"))
MEDIA_CACHE_MAX_BYTES = int(os.environ.get("LIVECHAT_MEDIA_CACHE_MAX_BYTES", str(512 * 1024 * 1024)))
VIDEO_ATTACHMENT_EXTS = (
    ".mp4", ".m4v", ".mov", ".webm", ".avi", ".mkv", ".wmv", ".flv",
    ".mpeg", ".mpg", ".3gp", ".ogv", ".ts", ".m2ts", ".mts",
)
_FFMPEG_EXE = None
_FFMPEG_LOCK = threading.Lock()
os.makedirs(MEDIA_CACHE_DIR, exist_ok=True)

# La file de médias est commune à tous les clients Live Chat.
# Les préférences (activation, position, Mode Jeu) sont, elles, propres à chaque ID Discord.
global_queue = []
current_active_item = None
active_users = set()             # ID Discord sous forme de chaîne (anciens noms migrés à la première interaction)
user_positions = {}              # discord_user_id -> left / center / right
user_game_modes = {}             # discord_user_id -> bool
user_aliases = {}                # discord_user_id -> anciens/nouveaux noms utilisés par core.pyw
panel_message = None
panel_channel_id = None
panel_last_moved_monotonic = 0.0
panel_move_task = None
PANEL_MOVE_MIN_INTERVAL = max(1.0, float(os.environ.get("PANEL_MOVE_MIN_INTERVAL", "3.0")))
# Garde une seule réponse privée de réglages par utilisateur pendant que le bot tourne.
# Les messages éphémères ne sont pas accessibles via l'historique du salon, donc on
# conserve la référence retournée par Discord pour pouvoir la supprimer au prochain clic.
personal_panel_messages = {}  # discord_user_id -> message éphémère
personal_panel_open_lock = asyncio.Lock()
data_lock = threading.RLock()
last_pop_time = 0

# Les overlays partagent le même média. Une fenêtre de 90 s évite d’exclure
# un PC qui télécharge lentement une vidéo normalisée volumineuse.
# Un client réellement fermé est exclu après expiration de cette fenêtre.
CLIENT_HEARTBEAT_TTL = 90.0
client_last_seen = {}        # discord_user_id -> time.monotonic() du dernier GET
playback_finished_by = set() # utilisateurs ayant fini normalement le média courant
playback_failed_by = set()   # utilisateurs qui n'ont pas pu lire le média courant


def _normalise_alias(value):
    return str(value or "").strip().casefold()


def _unique_names(values):
    result = []
    seen = set()
    for value in values:
        value = str(value or "").strip()
        key = _normalise_alias(value)
        if value and key and key not in seen:
            result.append(value)
            seen.add(key)
    return result


def _looks_like_discord_video_attachment_url(value):
    """Reconnaît les anciennes pièces jointes vidéo Discord sauvegardées avant normalisation."""
    raw = str(value or "").split("#", 1)[0].split("?", 1)[0].lower()
    is_discord_attachment = (
        "cdn.discordapp.com/attachments/" in raw
        or "media.discordapp.net/attachments/" in raw
    )
    return is_discord_attachment and raw.endswith(VIDEO_ATTACHMENT_EXTS)


def _serialise_queue_item(item):
    if not isinstance(item, dict):
        return None
    message_obj = item.get("message_obj")
    control_message = item.get("control_message")
    message_id = getattr(message_obj, "id", None) or item.get("_saved_message_id") or item.get("item_id")
    control_message_id = getattr(control_message, "id", None) or item.get("_saved_control_message_id")
    fields = (
        "item_id", "item_type", "name", "avatar", "content", "url", "duration_ms",
        "normalized_media_file", "requires_normalization",
    )
    saved = {key: item.get(key) for key in fields}
    saved["message_id"] = str(message_id) if message_id else None
    saved["control_message_id"] = str(control_message_id) if control_message_id else None
    return saved


def _deserialise_queue_item(saved):
    if not isinstance(saved, dict):
        return None
    fields = (
        "item_id", "item_type", "name", "avatar", "content", "url", "duration_ms",
        "normalized_media_file", "requires_normalization",
    )
    item = {key: saved.get(key) for key in fields}
    # Compatibilité avec les files créées avant l'ajout du champ explicite.
    item["requires_normalization"] = bool(
        item.get("requires_normalization")
        or item.get("normalized_media_file")
        or _looks_like_discord_video_attachment_url(item.get("url"))
    )
    item["message_obj"] = None
    item["control_message"] = None
    item["_saved_message_id"] = saved.get("message_id") or saved.get("item_id")
    item["_saved_control_message_id"] = saved.get("control_message_id")
    return item


def persist_queue_state():
    """Sauvegarde la file locale pour survivre aux crashs de processus.

    Cette copie est utile lors d'un redémarrage du processus si le disque de
    l'application reste présent. Elle ne remplace pas une base partagée entre
    plusieurs hébergeurs et ne survit pas à une suppression du serveur.
    """
    try:
        with data_lock:
            data = {
                "version": 1,
                "current_active_item": _serialise_queue_item(current_active_item),
                "global_queue": [
                    value for value in (_serialise_queue_item(item) for item in global_queue)
                    if value is not None
                ],
                "saved_at": int(time.time()),
            }
            destination = os.path.abspath(QUEUE_STATE_FILE)
            directory = os.path.dirname(destination) or "."
            os.makedirs(directory, exist_ok=True)
            fd, temporary_path = tempfile.mkstemp(prefix="bot_queue_", suffix=".tmp", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    json.dump(data, file, ensure_ascii=False, indent=2)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary_path, destination)
            finally:
                if os.path.exists(temporary_path):
                    try:
                        os.remove(temporary_path)
                    except OSError:
                        pass
    except Exception as error:
        print(f"[ERREUR] Sauvegarde file locale : {error}", flush=True)


def load_queue_state():
    """Restaure la file locale; les références Discord seront reconnectées dans on_ready."""
    global current_active_item, global_queue
    if not os.path.exists(QUEUE_STATE_FILE):
        return
    try:
        with open(QUEUE_STATE_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
        with data_lock:
            current_active_item = _deserialise_queue_item(data.get("current_active_item"))
            global_queue = [
                item for item in (_deserialise_queue_item(value) for value in data.get("global_queue", []))
                if item is not None
            ]
        print(
            f"[QUEUE] File restaurée depuis le disque : "
            f"courant={'oui' if current_active_item else 'non'}, attente={len(global_queue)}."
            , flush=True
        )
    except Exception as error:
        print(f"[ERREUR] Chargement file locale : {error}", flush=True)

def load_data():
    """Charge aussi l'ancien format. Les anciens noms seront migrés vers l'ID Discord
    dès que leur propriétaire ouvre le panneau privé de réglages.
    """
    global user_positions, active_users, user_game_modes, user_aliases
    if not os.path.exists(STORAGE_FILE):
        return
    try:
        with open(STORAGE_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
        user_positions = data.get("user_positions", {}) or {}
        active_users = set(str(value) for value in data.get("active_users", []))
        user_game_modes = data.get("user_game_modes", {}) or {}
        user_aliases = {
            str(user_id): _unique_names(aliases if isinstance(aliases, list) else [aliases])
            for user_id, aliases in (data.get("user_aliases", {}) or {}).items()
        }
        print(
            f"[DATA] Données chargées : {len(user_positions)} position(s), "
            f"{len(active_users)} actif(s), {len(user_aliases)} identité(s) Discord connue(s)."
        )
    except Exception as error:
        print(f"[ERREUR] Chargement stockage : {error}")


def swift_save_data():
    """Sauvegarde atomique et sérialisée pour éviter les écritures concurrentes."""
    try:
        # Garder le verrou durant toute l'écriture empêche une sauvegarde ancienne
        # de finir après une sauvegarde plus récente.
        with data_lock:
            data = {
                "user_positions": user_positions,
                "active_users": sorted(active_users),
                "user_game_modes": user_game_modes,
                "user_aliases": user_aliases,
            }
            destination = os.path.abspath(STORAGE_FILE)
            directory = os.path.dirname(destination) or "."
            os.makedirs(directory, exist_ok=True)
            fd, temporary_path = tempfile.mkstemp(prefix="bot_storage_", suffix=".tmp", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    json.dump(data, file, ensure_ascii=False, indent=2)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary_path, destination)
            finally:
                if os.path.exists(temporary_path):
                    try:
                        os.remove(temporary_path)
                    except OSError:
                        pass
    except Exception as error:
        print(f"[ERREUR] Sauvegarde stockage : {error}")


load_data()
load_queue_state()


def register_discord_user(user):
    """Enregistre l'ID Discord et les noms de compatibilité utilisés par core.pyw.

    Le stockage utilise l'ID Discord, pas display_name. Les noms restent des alias
    pour que les versions actuelles de core.pyw (qui transmettent un pseudo texte)
    puissent retrouver les bons réglages.
    """
    user_id = str(user.id)
    display_name = getattr(user, "display_name", None)
    global_name = getattr(user, "global_name", None)
    username = getattr(user, "name", None)
    nickname = getattr(user, "nick", None)
    new_aliases = _unique_names([display_name, global_name, username, nickname])

    with data_lock:
        old_aliases = user_aliases.get(user_id, [])
        combined_aliases = _unique_names(new_aliases + old_aliases)
        alias_norms = {_normalise_alias(alias) for alias in combined_aliases}
        user_aliases[user_id] = combined_aliases

        def alias_owned_by_another_user(alias_norm):
            for other_id, aliases in user_aliases.items():
                if other_id != user_id and any(_normalise_alias(a) == alias_norm for a in aliases):
                    return True
            return False

        # Migration de l'ancien stockage indexé par display_name.
        for mapping in (user_positions, user_game_modes):
            for old_key in list(mapping.keys()):
                old_key = str(old_key)
                old_norm = _normalise_alias(old_key)
                if old_key == user_id or old_norm not in alias_norms:
                    continue
                if alias_owned_by_another_user(old_norm):
                    continue  # alias ambigu : ne jamais attribuer les données à la mauvaise personne
                if user_id not in mapping:
                    mapping[user_id] = mapping[old_key]
                mapping.pop(old_key, None)

        for old_key in list(active_users):
            old_norm = _normalise_alias(old_key)
            if old_key == user_id or old_norm not in alias_norms:
                continue
            if alias_owned_by_another_user(old_norm):
                continue
            active_users.discard(old_key)
            active_users.add(user_id)

        swift_save_data()
    return user_id


def resolve_api_user(value):
    """Résout le pseudo transmis par core.pyw vers un ID Discord.

    Si plusieurs comptes ont le même alias, ne choisit jamais arbitrairement un compte :
    cela évite d'exposer les réglages d'un autre utilisateur.
    """
    value = str(value or "").strip()
    if not value:
        return None

    with data_lock:
        # Prend en charge un futur core.pyw qui enverrait directement l'ID Discord.
        if value in user_aliases or value in user_positions or value in user_game_modes:
            return value

        wanted = _normalise_alias(value)
        matches = []
        for user_id, aliases in user_aliases.items():
            if any(_normalise_alias(alias) == wanted for alias in aliases):
                matches.append(user_id)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            print(f"[SECURITE] Alias ambigu reçu de core.pyw : {value!r}; aucun profil choisi.")
            return None

        # Compatibilité avec les profils sauvegardés par l'ancienne version avant
        # que leur propriétaire ait ouvert le nouveau panneau privé.
        legacy_keys = set(str(key) for key in user_positions)
        legacy_keys.update(str(key) for key in user_game_modes)
        legacy_keys.update(str(key) for key in active_users)
        legacy_matches = {key for key in legacy_keys if _normalise_alias(key) == wanted}
        if len(legacy_matches) == 1:
            return next(iter(legacy_matches))
        return None


def get_user_settings(user_id):
    """Renvoie les préférences du compte et garantit une position latérale en Mode Jeu."""
    with data_lock:
        game_mode = bool(user_game_modes.get(user_id, False))
        position = user_positions.get(user_id, "center")
        if position not in ("left", "center", "right"):
            position = "center"
        # Migration des anciennes préférences : le Mode Jeu ne doit jamais rester centré.
        if game_mode and position == "center":
            position = "right"
            user_positions[user_id] = position
            swift_save_data()
        return {
            "active": user_id in active_users,
            "position": position,
            "game_mode": game_mode,
        }


def _display_name_for_key(key):
    key = str(key)
    aliases = user_aliases.get(key, [])
    if aliases:
        return aliases[0]
    # Ancien enregistrement de nom, avant la migration par ID.
    if not key.isdigit():
        return key
    return "Utilisateur"


# ---------------------------------------------------------------------------
# VIDEO INGESTION / TRANSCODING
# ---------------------------------------------------------------------------
def _is_video_attachment(attachment):
    filename = str(getattr(attachment, "filename", "") or "").lower()
    mime = str(getattr(attachment, "content_type", "") or "").split(";", 1)[0].lower()
    return mime.startswith("video/") or filename.endswith(VIDEO_ATTACHMENT_EXTS)


def _safe_cached_video_name(filename):
    return bool(re.fullmatch(r"[a-f0-9]{24}\.mp4", str(filename or "")))


def _cached_video_exists(filename):
    return _safe_cached_video_name(filename) and os.path.isfile(os.path.join(MEDIA_CACHE_DIR, filename))


def _get_ffmpeg_executable():
    """Trouve FFmpeg avec libx264/AAC; privilégie le binaire système déjà fourni par l'hébergeur."""
    global _FFMPEG_EXE
    with _FFMPEG_LOCK:
        if _FFMPEG_EXE and os.path.isfile(_FFMPEG_EXE):
            return _FFMPEG_EXE

        candidates = []
        configured = os.environ.get("FFMPEG_BINARY", "").strip()
        if configured:
            candidates.append(shutil.which(configured) or configured)
        system_ffmpeg = shutil.which("ffmpeg")
        if system_ffmpeg:
            candidates.append(system_ffmpeg)

        def validate(candidate):
            if not candidate:
                return None
            candidate = os.path.abspath(candidate)
            if not os.path.isfile(candidate):
                return None
            try:
                result = subprocess.run(
                    [candidate, "-hide_banner", "-encoders"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=20,
                    check=False,
                )
                encoders = result.stdout or ""
                if "libx264" in encoders and re.search(r"\baac\b", encoders):
                    return candidate
                print(
                    f"[VIDEO] FFmpeg ignoré : encodeurs H.264/AAC manquants ({candidate}).",
                    flush=True,
                )
            except Exception as error:
                print(f"[VIDEO] Vérification FFmpeg impossible ({candidate}) : {error}", flush=True)
            return None

        seen = set()
        for candidate in candidates:
            candidate = os.path.abspath(candidate)
            if candidate in seen:
                continue
            seen.add(candidate)
            valid = validate(candidate)
            if valid:
                _FFMPEG_EXE = valid
                print(f"[VIDEO] FFmpeg prêt : {valid} (libx264 + AAC).", flush=True)
                return valid

        # imageio-ffmpeg est un secours portable, pas une dépendance obligatoire
        # lorsque l'hébergeur fournit déjà /usr/bin/ffmpeg.
        try:
            import imageio_ffmpeg
            bundled = imageio_ffmpeg.get_ffmpeg_exe()
            valid = validate(bundled)
            if valid:
                _FFMPEG_EXE = valid
                print(f"[VIDEO] FFmpeg de secours prêt : {valid} (libx264 + AAC).", flush=True)
                return valid
        except Exception as error:
            print(
                f"[VIDEO] Secours imageio-ffmpeg indisponible : {type(error).__name__}: {error}",
                flush=True,
            )

    raise RuntimeError(
        "FFmpeg avec les encodeurs libx264 et AAC est introuvable. "
        "Installe FFmpeg système ou ajoute imageio-ffmpeg pour cet hébergeur."
    )


def _transcode_video_bytes(raw_bytes, source_filename, message_id):
    """Convertit une pièce jointe en MP4 H.264/AAC, avec dimensions et débit limités."""
    if not raw_bytes:
        raise ValueError("pièce jointe vidéo vide")
    if len(raw_bytes) > MAX_VIDEO_ATTACHMENT_BYTES:
        raise ValueError(
            f"vidéo trop volumineuse ({len(raw_bytes)} octets ; limite "
            f"{MAX_VIDEO_ATTACHMENT_BYTES} octets)"
        )

    digest = hashlib.sha256()
    digest.update(str(message_id).encode("utf-8", "replace"))
    digest.update(b"\0")
    digest.update(raw_bytes)
    cache_name = digest.hexdigest()[:24] + ".mp4"
    final_path = os.path.join(MEDIA_CACHE_DIR, cache_name)
    if os.path.isfile(final_path) and os.path.getsize(final_path) > 1024:
        return cache_name

    ffmpeg = _get_ffmpeg_executable()
    source_ext = os.path.splitext(str(source_filename or "video"))[1].lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", source_ext):
        source_ext = ".bin"

    os.makedirs(MEDIA_CACHE_DIR, exist_ok=True)
    import tempfile as _tempfile
    with _tempfile.TemporaryDirectory(prefix="livechat_transcode_", dir=MEDIA_CACHE_DIR) as work_dir:
        input_path = os.path.join(work_dir, "source" + source_ext)
        output_path = os.path.join(work_dir, "converted.mp4")
        with open(input_path, "wb") as stream:
            stream.write(raw_bytes)

        # FFmpeg imprime les métadonnées sur stderr. Un code de retour non nul
        # est normal ici, car aucune sortie n'est spécifiée pour la commande -i.
        probe = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", input_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=25,
            check=False,
        )
        probe_text = (probe.stderr or "") + "\n" + (probe.stdout or "")
        if not re.search(r"Video:", probe_text, re.IGNORECASE):
            raise ValueError("aucune piste vidéo lisible détectée")
        duration_match = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", probe_text)
        if duration_match:
            hours, minutes, seconds = duration_match.groups()
            duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
            if duration > MAX_VIDEO_DURATION_SECONDS:
                raise ValueError(
                    f"vidéo trop longue ({duration:.0f} s ; limite "
                    f"{MAX_VIDEO_DURATION_SECONDS} s)"
                )

        source_has_audio = bool(re.search(r"Audio:", probe_text, re.IGNORECASE))
        command = [
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-i", input_path,
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            "-vf", "scale=w='min(1280,iw)':h='min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-r", "30",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
            "-maxrate", "2200k", "-bufsize", "4400k", "-pix_fmt", "yuv420p",
            "-profile:v", "baseline", "-level", "4.0", "-bf", "0", "-threads", "1",
            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "128k", "-ac", "2", "-ar", "48000",
            "-movflags", "+faststart", "-max_muxing_queue_size", "1024",
            "-t", str(MAX_VIDEO_DURATION_SECONDS), output_path,
        ]
        converted = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=VIDEO_TRANSCODE_TIMEOUT_SECONDS,
            check=False,
        )
        if converted.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) <= 1024:
            detail = (converted.stderr or "")[-1200:]
            raise RuntimeError(f"conversion FFmpeg échouée (code {converted.returncode}) : {detail}")

        verify = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", output_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )
        output_info = verify.stderr or ""
        if not re.search(r"Video:\s*h264", output_info, re.IGNORECASE):
            raise RuntimeError("la sortie convertie ne contient pas une piste H.264 vérifiable")
        output_has_aac = bool(re.search(r"Audio:\s*aac", output_info, re.IGNORECASE))
        if source_has_audio and not output_has_aac:
            raise RuntimeError("la vidéo source possède du son, mais la sortie AAC n'a pas été détectée")

        temporary_final = final_path + ".tmp"
        try:
            shutil.copyfile(output_path, temporary_final)
            os.replace(temporary_final, final_path)
        finally:
            if os.path.exists(temporary_final):
                try:
                    os.remove(temporary_final)
                except OSError:
                    pass

        audio_note = "AAC stéréo 48 kHz" if output_has_aac else "source sans piste audio"
        print(
            f"[VIDEO] Conversion terminée : {cache_name}, {os.path.getsize(final_path)} octets, "
            f"H.264 + {audio_note}.",
            flush=True,
        )
    return cache_name


async def _prepare_video_attachment(attachment, message_id):
    size = int(getattr(attachment, "size", 0) or 0)
    if size and size > MAX_VIDEO_ATTACHMENT_BYTES:
        raise ValueError(
            f"vidéo trop volumineuse ({size} octets ; limite "
            f"{MAX_VIDEO_ATTACHMENT_BYTES} octets)"
        )
    raw_bytes = await attachment.read(use_cached=True)
    return await asyncio.to_thread(
        _transcode_video_bytes,
        raw_bytes,
        getattr(attachment, "filename", "video"),
        message_id,
    )


def _discard_cached_video_for_item(item):
    if not isinstance(item, dict):
        return
    filename = item.get("normalized_media_file")
    if not _safe_cached_video_name(filename):
        return
    path = os.path.join(MEDIA_CACHE_DIR, filename)
    try:
        if os.path.isfile(path):
            os.remove(path)
            print(f"[VIDEO] Cache libéré : {filename}", flush=True)
    except OSError as error:
        print(f"[VIDEO] Suppression du cache impossible ({filename}) : {error}", flush=True)


def cleanup_media_cache():
    """Supprime les MP4 orphelins anciens ou en excès, jamais ceux de la file active."""
    try:
        with data_lock:
            referenced = set()
            if current_active_item:
                name = current_active_item.get("normalized_media_file")
                if name:
                    referenced.add(name)
            for item in global_queue:
                name = item.get("normalized_media_file")
                if name:
                    referenced.add(name)
        entries = []
        total = 0
        for name in os.listdir(MEDIA_CACHE_DIR):
            path = os.path.join(MEDIA_CACHE_DIR, name)
            if not _safe_cached_video_name(name) or not os.path.isfile(path):
                continue
            size = os.path.getsize(path)
            total += size
            entries.append((os.path.getmtime(path), name, path, size))
        entries.sort()
        cutoff = time.time() - 3 * 24 * 3600
        for modified, name, path, size in entries:
            if name in referenced:
                continue
            if modified < cutoff or total > MEDIA_CACHE_MAX_BYTES:
                try:
                    os.remove(path)
                    total -= size
                except OSError:
                    pass
    except Exception as error:
        print(f"[VIDEO] Nettoyage du cache ignoré : {type(error).__name__}: {error}", flush=True)


@app.route("/media/<filename>", methods=["GET", "HEAD"])
def serve_normalized_video(filename):
    # N'expose que la vidéo actuellement diffusée. Les clients n'ont pas besoin
    # d'accéder aux fichiers en attente ou à d'autres fichiers du cache.
    if not _safe_cached_video_name(filename):
        abort(404)
    with data_lock:
        active_file = current_active_item.get("normalized_media_file") if current_active_item else None
        if filename != active_file:
            abort(404)
    if not _cached_video_exists(filename):
        abort(404)
    return send_from_directory(
        MEDIA_CACHE_DIR,
        filename,
        mimetype="video/mp4",
        conditional=True,
        max_age=3600,
    )


@app.route("/")
def home():
    return "Bot is alive!", 200


@app.route("/health", methods=["GET"])
def health_check():
    """Endpoint HTTP léger : indique aussi l'état de la connexion Discord."""
    return jsonify({
        "status": "ok",
        "build": BOT_BUILD_ID,
        "discord_connected": bool(bot.is_ready()),
    }), 200


def get_channel_panel_content():
    """Le panneau public n'affiche plus les réglages d'une personne en particulier."""
    with data_lock:
        count = len(active_users)
        users = sorted({_display_name_for_key(user_id) for user_id in active_users})
    users_text = ", ".join(f"**{name}**" for name in users) if users else "_Personne_"
    return (
        f"📊 **Statut en direct** : {count} actif(s)\n"
        f"👤 **Connectés** : {users_text}\n\n"
        "👇 **Ouvre tes réglages personnels ci-dessous. Ils ne changent que pour ton compte.**"
    )


def get_personal_panel_content(user_id):
    settings = get_user_settings(user_id)
    active_text = "Activé" if settings["active"] else "Désactivé"
    position_text = {
        "left": "Gauche",
        "center": "Centre",
        "right": "Droite",
    }.get(settings["position"], "Centre")
    return (
        "⚙️ **Tes réglages Live Chat**\n"
        f"🟢 **Live Chat :** {active_text}\n"
        f"📍 **Position :** {position_text}"
        # On garde volontairement une ligne vide avant les boutons, sans la phrase
        # supplémentaire sur la confidentialité.
        "\n\n\u200b"
    )


class PublicControlView(discord.ui.View):
    """Vue commune neutre : son apparence ne dépend d'aucun utilisateur."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Mes réglages Live Chat",
        emoji="⚙️",
        style=discord.ButtonStyle.primary,
        row=0,
        custom_id="open_my_personal_livechat_settings",
    )
    async def open_settings(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Acquitte l'interaction en créant tout de suite une réponse éphémère "en cours".
        # Toutes les opérations lentes (stockage disque, verrou, suppression/édition)
        # se font après cet accusé de réception pour éviter le délai Discord de ~3 secondes.
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except Exception as error:
            print(f"[INTERACTION] Impossible d'acquitter l'ouverture des réglages: {error}")
            return

        user_id = None
        try:
            user_id = register_discord_user(interaction.user)
            view = PersonalControlView(user_id)

            async with personal_panel_open_lock:
                previous_message = personal_panel_messages.get(user_id)
                if previous_message is not None:
                    try:
                        # Évite d'accumuler les panneaux privés pour le même utilisateur.
                        await asyncio.wait_for(previous_message.delete(), timeout=4.0)
                        personal_panel_messages.pop(user_id, None)
                    except Exception as delete_error:
                        # Si l'ancien message est encore éditable (jeton non expiré),
                        # on le réutilise puis on supprime la réponse "en cours" actuelle.
                        try:
                            await asyncio.wait_for(
                                previous_message.edit(
                                    content=get_personal_panel_content(user_id),
                                    view=view,
                                ),
                                timeout=4.0,
                            )
                            personal_panel_messages[user_id] = previous_message
                            try:
                                await interaction.delete_original_response()
                            except Exception:
                                # Même en cas d'échec de suppression, remplacer le chargement
                                # par un message court évite de laisser le spinner indéfiniment.
                                try:
                                    await interaction.edit_original_response(
                                        content="Tes réglages sont déjà ouverts dans le panneau précédent.",
                                        view=None,
                                    )
                                except Exception:
                                    pass
                            return
                        except Exception as edit_error:
                            print(
                                f"[PANEL] Ancien panneau privé non réutilisable pour {user_id}: "
                                f"suppression={delete_error}; édition={edit_error}"
                            )
                        personal_panel_messages.pop(user_id, None)

                # Modifie la réponse éphémère différée de CETTE interaction au lieu
                # d'utiliser followup.send : il n'y a ainsi qu'un seul nouveau panneau.
                await interaction.edit_original_response(
                    content=get_personal_panel_content(user_id),
                    view=view,
                )
                personal_panel_messages[user_id] = await interaction.original_response()
        except Exception as error:
            print(f"[INTERACTION] Échec ouverture réglages pour {user_id}: {type(error).__name__}: {error}")
            try:
                await interaction.edit_original_response(
                    content="⚠️ Impossible d'ouvrir tes réglages pour le moment. Réessaie dans quelques secondes.",
                    view=None,
                )
            except Exception as response_error:
                print(f"[INTERACTION] Impossible d'afficher l'erreur à l'utilisateur: {response_error}")


class PersonalControlView(discord.ui.View):
    """Chaque interaction privée est liée à l'ID Discord de son propriétaire."""

    def __init__(self, user_id):
        # Les panneaux privés peuvent être rouverts avec le bouton public s'ils expirent.
        super().__init__(timeout=900)
        self.user_id = str(user_id)
        self.update_button_styles()

    def update_button_styles(self):
        settings = get_user_settings(self.user_id)
        if settings["active"]:
            self.toggle_btn.label = "Désactiver mon Live Chat"
            self.toggle_btn.style = discord.ButtonStyle.danger
            self.toggle_btn.emoji = "🔴"
        else:
            self.toggle_btn.label = "Activer mon Live Chat"
            self.toggle_btn.style = discord.ButtonStyle.success
            self.toggle_btn.emoji = "🟢"

        if settings["game_mode"]:
            self.btn_game_mode.label = "Mode Jeu : ACTIF"
            self.btn_game_mode.style = discord.ButtonStyle.success
        else:
            self.btn_game_mode.label = "Mode Jeu : INACTIF"
            self.btn_game_mode.style = discord.ButtonStyle.secondary
        self.btn_game_mode.emoji = "🎮"

        position = settings["position"]
        game_mode = settings["game_mode"]

        self.btn_left.style = discord.ButtonStyle.primary if position == "left" else discord.ButtonStyle.secondary
        self.btn_right.style = discord.ButtonStyle.primary if position == "right" else discord.ButtonStyle.secondary

        # En Mode Jeu, le bouton Centre est retiré de la vue Discord (pas simplement désactivé).
        # Quand le Mode Jeu est désactivé, on le réinsère puis on restaure explicitement
        # l'ordre d'origine des composants : Gauche, Centre, Droite.
        if game_mode:
            if self.btn_center in self.children:
                self.remove_item(self.btn_center)
        elif self.btn_center not in self.children:
            self.add_item(self.btn_center)

        # discord.py ajoute un élément supprimé à la fin de la liste des composants.
        # Sans ce tri, Centre apparaîtrait après Droite après avoir désactivé le Mode Jeu.
        component_order = {
            "personal_toggle_livechat": 0,
            "personal_toggle_game_mode": 1,
            "personal_position_left": 2,
            "personal_position_center": 3,
            "personal_position_right": 4,
        }
        self._children.sort(
            key=lambda item: component_order.get(getattr(item, "custom_id", ""), 99)
        )
        self.btn_center.style = discord.ButtonStyle.primary if position == "center" else discord.ButtonStyle.secondary

    async def _check_owner(self, interaction):
        # Valide le propriétaire avant toute écriture, puis acquitte tout de suite
        # l'interaction pour que la sauvegarde synchrone ne provoque pas de timeout.
        if str(interaction.user.id) != self.user_id:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Ces réglages ne sont accessibles qu'à la personne qui les a ouverts.",
                    ephemeral=True,
                )
            return False
        try:
            await interaction.response.defer(thinking=False)
        except Exception as error:
            print(f"[INTERACTION] Impossible d'acquitter un réglage de {self.user_id}: {error}")
            return False
        return True

    async def _refresh_private_message(self, interaction, refresh_public=False):
        try:
            self.update_button_styles()
            # Après defer(thinking=False), edit_original_response modifie le panneau
            # éphémère d'origine sans demander un second accusé de réception.
            await interaction.edit_original_response(
                content=get_personal_panel_content(self.user_id),
                view=self,
            )
        except Exception as error:
            print(f"[INTERACTION] Échec rafraîchissement panneau {self.user_id}: {error}")
            try:
                await interaction.followup.send(
                    "Les réglages ont été pris en compte, mais le panneau n'a pas pu être actualisé. Rouvre tes réglages.",
                    ephemeral=True,
                )
            except Exception as followup_error:
                print(f"[INTERACTION] Impossible d'envoyer le message de secours: {followup_error}")
            return
        if refresh_public:
            await refresh_public_panel()

    @discord.ui.button(
        label="Activer mon Live Chat",
        emoji="🟢",
        style=discord.ButtonStyle.success,
        row=0,
        custom_id="personal_toggle_livechat",
    )
    async def toggle_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        # Utilise l'ID Discord, jamais display_name comme clé de stockage.
        user_id = register_discord_user(interaction.user)
        if user_id != self.user_id:
            await interaction.response.send_message("Profil invalide. Rouvre tes réglages.", ephemeral=True)
            return
        with data_lock:
            if user_id in active_users:
                active_users.remove(user_id)
            else:
                active_users.add(user_id)
            # Une bascule active/inactive invalide un ancien accusé de fin : si
            # l'utilisateur revient pendant le média courant, il doit être attendu.
            playback_finished_by.discard(user_id)
            playback_failed_by.discard(user_id)
            swift_save_data()
        await self._refresh_private_message(interaction, refresh_public=True)

    @discord.ui.button(
        label="Mode Jeu : INACTIF",
        emoji="🎮",
        style=discord.ButtonStyle.secondary,
        row=0,
        custom_id="personal_toggle_game_mode",
    )
    async def btn_game_mode(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        user_id = register_discord_user(interaction.user)
        with data_lock:
            enable_game_mode = not bool(user_game_modes.get(user_id, False))
            user_game_modes[user_id] = enable_game_mode
            # Si l'utilisateur active le Mode Jeu depuis Centre, on le bascule à Droite.
            # Le bouton Centre disparaît alors de la vue, et le serveur renverra une position valide.
            position = user_positions.get(user_id, "center")
            if enable_game_mode and position == "center":
                user_positions[user_id] = "right"
            swift_save_data()
        await self._refresh_private_message(interaction)

    @discord.ui.button(
        label="Gauche",
        emoji="⬅️",
        style=discord.ButtonStyle.secondary,
        row=1,
        custom_id="personal_position_left",
    )
    async def btn_left(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        user_id = register_discord_user(interaction.user)
        with data_lock:
            user_positions[user_id] = "left"
            swift_save_data()
        await self._refresh_private_message(interaction)

    @discord.ui.button(
        label="Centre",
        emoji="⏺️",
        style=discord.ButtonStyle.secondary,
        row=1,
        custom_id="personal_position_center",
    )
    async def btn_center(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        user_id = register_discord_user(interaction.user)
        with data_lock:
            # Protège aussi contre un ancien panneau dont le composant Centre
            # serait encore cliquable après l'activation du Mode Jeu.
            if user_game_modes.get(user_id, False):
                user_positions[user_id] = "right"
            else:
                user_positions[user_id] = "center"
            swift_save_data()
        await self._refresh_private_message(interaction)

    @discord.ui.button(
        label="Droite",
        emoji="➡️",
        style=discord.ButtonStyle.secondary,
        row=1,
        custom_id="personal_position_right",
    )
    async def btn_right(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        user_id = register_discord_user(interaction.user)
        with data_lock:
            user_positions[user_id] = "right"
            swift_save_data()
        await self._refresh_private_message(interaction)


intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_interaction(interaction: discord.Interaction):
    """Journalise l'arrivée des interactions pour distinguer un vieux panneau
    d'un callback qui commence puis échoue. Ne répond pas à l'interaction ici.
    """
    try:
        if interaction.type == discord.InteractionType.component:
            data = interaction.data or {}
            custom_id = str(data.get("custom_id", "inconnu"))
            print(f"[INTERACTION] Composant reçu : {custom_id}")
    except Exception as error:
        print(f"[INTERACTION] Journalisation impossible : {error}")


def is_target_channel(channel):
    return channel.id == TARGET_CHANNEL_ID


panel_update_lock = asyncio.Lock()


async def refresh_public_panel():
    channel = bot.get_channel(TARGET_CHANNEL_ID)
    if channel is not None:
        await repost_bottom_panel(channel)


async def _move_panel_after_cooldown(channel, delay):
    """Regroupe les messages rapprochés puis déplace le panneau une fois la fenêtre passée."""
    global panel_move_task
    try:
        await asyncio.sleep(max(0.0, delay))
        await repost_bottom_panel(channel, move_to_bottom=True)
    finally:
        panel_move_task = None


async def repost_bottom_panel(channel, move_to_bottom=False):
    """Maintient un panneau public unique en bas, sans le recréer à chaque message."""
    global panel_message, panel_channel_id, panel_last_moved_monotonic, panel_move_task
    async with panel_update_lock:
        try:
            content = get_channel_panel_content()
            view = PublicControlView()

            # Les messages ordinaires déclenchaient auparavant un nouveau panneau +
            # des suppressions Discord à CHAQUE message. En période de forte activité,
            # cela produit beaucoup d'appels REST inutiles et peut contribuer aux limites.
            # Les mises à jour de statut (move_to_bottom=False) ne sont jamais ignorées.
            elapsed_since_move = time.monotonic() - panel_last_moved_monotonic
            if (
                move_to_bottom
                and panel_message is not None
                and panel_channel_id == channel.id
                and elapsed_since_move < PANEL_MOVE_MIN_INTERVAL
            ):
                # Un message supplémentaire arrive trop tôt : le déplacer dans une
                # tâche différée conserve le panneau en bas en fin de rafale sans
                # créer/supprimer un panneau pour chaque message.
                if panel_move_task is None or panel_move_task.done():
                    panel_move_task = asyncio.create_task(
                        _move_panel_after_cooldown(
                            channel, PANEL_MOVE_MIN_INTERVAL - elapsed_since_move
                        )
                    )
                return True

            if move_to_bottom:
                old_panels = []
                if panel_message is not None and panel_channel_id == channel.id:
                    old_panels.append(panel_message)

                async for old_msg in channel.history(limit=50):
                    if (
                        old_msg.author == bot.user
                        and "Statut en direct" in (old_msg.content or "")
                        and all(old_msg.id != item.id for item in old_panels)
                    ):
                        old_panels.append(old_msg)

                # Envoie d'abord le nouveau panneau pour préserver l'ancien en cas d'échec.
                new_panel = await channel.send(content=content, view=view)
                panel_message = new_panel
                panel_channel_id = channel.id
                panel_last_moved_monotonic = time.monotonic()
                for old_msg in old_panels:
                    if old_msg.id == new_panel.id:
                        continue
                    try:
                        await old_msg.delete()
                    except Exception as error:
                        print(f"Impossible de supprimer l'ancien panneau {old_msg.id} : {error}")
                return True

            if panel_message is not None and panel_channel_id == channel.id:
                try:
                    await panel_message.edit(content=content, view=view)
                    return True
                except Exception:
                    panel_message = None
                    panel_channel_id = None

            existing = []
            async for old_msg in channel.history(limit=50):
                if old_msg.author == bot.user and "Statut en direct" in (old_msg.content or ""):
                    existing.append(old_msg)

            existing.sort(key=lambda message: message.created_at, reverse=True)
            if existing:
                panel_message = existing[0]
                panel_channel_id = channel.id
                await panel_message.edit(content=content, view=view)
                for duplicate in existing[1:]:
                    try:
                        await duplicate.delete()
                    except Exception:
                        pass
            else:
                panel_message = await channel.send(content=content, view=view)
                panel_channel_id = channel.id
            return True
        except Exception as error:
            print(f"Erreur mise à jour panneau bas : {error}")
            return False


async def restore_saved_queue_references():
    """Reconnecte les messages Discord et reconstruit les MP4 normalisés manquants."""
    global current_active_item, global_queue
    channel = bot.get_channel(TARGET_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(TARGET_CHANNEL_ID)
        except Exception as error:
            print(f"[QUEUE] Impossible de retrouver le salon pour restaurer la file : {error}", flush=True)
            return

    with data_lock:
        items = []
        if current_active_item is not None:
            items.append((current_active_item, True))
        items.extend((item, False) for item in global_queue)

    restored = 0
    failed_item_ids = set()
    for item, is_active in items:
        item_id = str(item.get("item_id") or item.get("_saved_message_id") or "")
        item["requires_normalization"] = bool(
            item.get("requires_normalization")
            or item.get("normalized_media_file")
            or _looks_like_discord_video_attachment_url(item.get("url"))
        )

        # Les vues Discord persistées ne sont pas attachées au nouveau processus.
        control_id = item.get("_saved_control_message_id")
        if control_id:
            try:
                old_control = await channel.fetch_message(int(control_id))
                await old_control.delete()
            except Exception:
                pass
        item["control_message"] = None

        message = item.get("message_obj")
        message_id = item.get("_saved_message_id") or item_id
        if message is None and message_id:
            try:
                message = await channel.fetch_message(int(message_id))
                item["message_obj"] = message
            except Exception as error:
                print(
                    f"[QUEUE] Message source {message_id} introuvable pendant la restauration: {error}",
                    flush=True,
                )

        attachment = None
        if message is not None and getattr(message, "attachments", None):
            attachment = message.attachments[0]
            item["url"] = attachment.url

        # Une vidéo Discord ne doit JAMAIS retomber sur son URL d'origine si le
        # cache local a disparu : cela réintroduirait les incompatibilités de codecs.
        if item["requires_normalization"] and not _cached_video_exists(item.get("normalized_media_file")):
            if attachment is None or not _is_video_attachment(attachment):
                failed_item_ids.add(item_id)
                print(
                    f"[VIDEO] Restauration impossible pour {item_id}: source vidéo inaccessible; élément écarté.",
                    flush=True,
                )
                continue
            try:
                item["normalized_media_file"] = await _prepare_video_attachment(
                    attachment, item.get("item_id") or message.id
                )
                item["requires_normalization"] = True
                print(
                    f"[VIDEO] Média restauré et normalisé : {item['normalized_media_file']}",
                    flush=True,
                )
            except Exception as transcode_error:
                failed_item_ids.add(item_id)
                item["normalized_media_file"] = None
                print(
                    f"[VIDEO] Restauration vidéo impossible pour {item_id}: "
                    f"{type(transcode_error).__name__}: {transcode_error}; élément écarté.",
                    flush=True,
                )
                continue

        if item.get("message_obj") is not None:
            await send_control_message(item, is_active=is_active)
            restored += 1

    next_item_to_activate = None
    with data_lock:
        if failed_item_ids:
            active_id = str(current_active_item.get("item_id")) if current_active_item else None
            if active_id in failed_item_ids:
                _discard_cached_video_for_item(current_active_item)
                current_active_item = None
                playback_finished_by.clear()
                playback_failed_by.clear()
            global_queue[:] = [
                queued for queued in global_queue
                if str(queued.get("item_id")) not in failed_item_ids
            ]
        next_item_to_activate = _promote_next_ready_item_locked()

    persist_queue_state()
    if next_item_to_activate and next_item_to_activate.get("control_message"):
        await activate_next_item_message(next_item_to_activate)
    if failed_item_ids:
        print(
            f"[QUEUE] {len(failed_item_ids)} vidéo(s) non récupérable(s) retirée(s) après redémarrage.",
            flush=True,
        )
    print(f"[QUEUE] Références Discord restaurées : {restored}/{len(items)} élément(s).", flush=True)


@bot.event
async def on_ready():
    print(f"[DISCORD] Connexion réussie en tant que bot ({bot.user}) | BOT_BUILD_ID={BOT_BUILD_ID}")
    # La vue publique est enregistrée une seule fois par processus.
    if not getattr(bot, "_public_view_registered", False):
        bot.add_view(PublicControlView())
        bot._public_view_registered = True

    if not getattr(bot, "_queue_refs_restored", False):
        await restore_saved_queue_references()
        bot._queue_refs_restored = True

    channel = bot.get_channel(TARGET_CHANNEL_ID)
    if channel:
        # Au premier on_ready après un démarrage du processus, créer un nouveau
        # panneau en bas puis supprimer l'ancien. Lors d'une reconnexion réseau
        # dans le même processus, simplement actualiser le panneau existant.
        first_ready_this_process = not getattr(bot, "_public_panel_initialized", False)
        ok = await repost_bottom_panel(channel, move_to_bottom=first_ready_this_process)
        if ok and first_ready_this_process:
            bot._public_panel_initialized = True
    else:
        print(f"[ERREUR] Salon cible {TARGET_CHANNEL_ID} introuvable dans le cache du bot.")


async def enqueue_target_message(message):
    """Ajoute immédiatement le média à la file; les vidéos sont préparées en arrière-plan."""
    global current_active_item, global_queue
    media_url = ""
    attachment = message.attachments[0] if message.attachments else None
    if attachment is not None:
        media_url = attachment.url
    elif "http" in (message.content or ""):
        for word in message.content.split():
            if word.startswith("http"):
                media_url = word
                break

    raw_content = (message.content or "").strip()
    has_text = bool(raw_content)
    if not (media_url or has_text):
        return

    message_id = str(message.id)
    is_video = bool(attachment is not None and _is_video_attachment(attachment))
    item_type = "media" if media_url else "text"
    display_content = message.content.replace(media_url, "").strip() if media_url else raw_content
    text_duration_ms = max(8000, min(30000, 8000 + len(display_content) * 45))

    item = {
        "item_id": message_id,
        "item_type": item_type,
        "name": message.author.display_name,
        "avatar": str(message.author.display_avatar.url) if message.author.display_avatar else "",
        "content": display_content,
        "url": media_url or None,
        "duration_ms": text_duration_ms if item_type == "text" else None,
        "normalized_media_file": None,
        "requires_normalization": is_video,
        "message_obj": message,
        "control_message": None,
    }

    dropped_item = None
    with data_lock:
        active_id = str(current_active_item.get("item_id")) if current_active_item else None
        queued_ids = {str(queued.get("item_id")) for queued in global_queue}
        if message_id == active_id or message_id in queued_ids:
            print(f"[QUEUE] Message {message_id} déjà présent, doublon ignoré.", flush=True)
            return

        if len(global_queue) >= 15:
            dropped_item = global_queue.pop(0)
            print(f"[QUEUE] File pleine, ancien élément abandonné : {dropped_item.get('item_id')}", flush=True)
        global_queue.append(item)
        promoted_item = _promote_next_ready_item_locked()
        is_first = promoted_item is item

    if dropped_item:
        _discard_cached_video_for_item(dropped_item)
    persist_queue_state()

    # Le message de statut apparaît tout de suite dans Discord. Le téléchargement
    # et FFmpeg démarrent ensuite sans bloquer la réception des prochains messages.
    await send_control_message(item, is_active=is_first)
    if is_video:
        asyncio.create_task(
            _prepare_queued_video_item(item, attachment),
            name=f"livechat-video-{message_id}",
        )
    cleanup_media_cache()


# Une seule conversion à la fois protège le CPU et la RAM d'Altare. Les messages
# restent néanmoins ajoutés à la file immédiatement pendant qu'une vidéo travaille.
video_prepare_semaphore = asyncio.Semaphore(1)


async def _prepare_queued_video_item(item, attachment):
    """Normalise une vidéo déjà en file, puis la rend active dès qu'elle est prête."""
    global current_active_item
    message_id = str(item.get("item_id") or "inconnu")
    started = time.monotonic()
    try:
        async with video_prepare_semaphore:
            print(f"[VIDEO] Préparation asynchrone démarrée : {message_id}", flush=True)
            normalized_file = await _prepare_video_attachment(attachment, message_id)
        if not normalized_file:
            raise RuntimeError("FFmpeg n'a retourné aucun fichier normalisé")
    except Exception as transcode_error:
        next_item = None
        with data_lock:
            global_queue[:] = [queued for queued in global_queue if queued is not item]
            if current_active_item is item:
                current_active_item = None
                playback_finished_by.clear()
                playback_failed_by.clear()
            next_item = _promote_next_ready_item_locked()
        persist_queue_state()
        try:
            control = item.get("control_message")
            warning = (
                "⚠️ Vidéo non diffusée : préparation impossible. Elle est peut-être trop volumineuse "
                "(limite 80 Mio), trop longue (limite 5 min), endommagée ou dans un format illisible."
            )
            if control is not None:
                await control.edit(content=warning, view=None)
            else:
                await item["message_obj"].reply(warning)
        except Exception as reply_error:
            print(f"[VIDEO] Impossible d'envoyer l'avertissement Discord : {reply_error}", flush=True)
        if next_item and next_item.get("control_message"):
            await activate_next_item_message(next_item)
        print(
            f"[VIDEO] Préparation échouée pour {message_id} : "
            f"{type(transcode_error).__name__}: {transcode_error}",
            flush=True,
        )
        cleanup_media_cache()
        return

    next_item = None
    still_queued = False
    with data_lock:
        item["normalized_media_file"] = normalized_file
        still_queued = any(queued is item for queued in global_queue)
        if still_queued:
            next_item = _promote_next_ready_item_locked()

    if not still_queued:
        # L'élément a pu être retiré de la file (file pleine / Stop / modération)
        # pendant la conversion : ne pas conserver un MP4 orphelin.
        _discard_cached_video_for_item(item)
        print(f"[VIDEO] Préparation terminée mais élément retiré de la file : {message_id}", flush=True)
        return

    persist_queue_state()
    if next_item and next_item.get("control_message"):
        await activate_next_item_message(next_item)
    elapsed = time.monotonic() - started
    print(
        f"[VIDEO] Vidéo prête pour le Live-Chat : {message_id} en {elapsed:.1f} s "
        f"({normalized_file}).",
        flush=True,
    )
    cleanup_media_cache()


media_ingest_lock = asyncio.Lock()


@bot.event
async def on_message(message):
    if bot.user is not None and message.author.id == bot.user.id:
        return

    if message.author.bot:
        if is_target_channel(message.channel):
            await repost_bottom_panel(message.channel, move_to_bottom=True)
        return

    if is_target_channel(message.channel):
        # FFmpeg tourne dans un thread de travail ; la boucle Discord reste disponible.
        async with media_ingest_lock:
            await enqueue_target_message(message)

    await bot.process_commands(message)
    if is_target_channel(message.channel):
        await repost_bottom_panel(message.channel, move_to_bottom=True)


class ItemStopView(discord.ui.View):
    def __init__(self, item_ref, active):
        super().__init__(timeout=86400)
        self.item_ref = item_ref
        self.stop_button.disabled = not active

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        global current_active_item, global_queue, last_pop_time
        old_item = None
        with data_lock:
            if current_active_item != self.item_ref:
                return
            old_item = current_active_item
            last_pop_time = time.time()
            playback_finished_by.clear()
            playback_failed_by.clear()
            current_active_item = None
            next_item = _promote_next_ready_item_locked()
        try:
            if old_item and old_item.get("control_message"):
                await old_item["control_message"].delete()
        except Exception:
            pass
        _discard_cached_video_for_item(old_item)
        if next_item:
            asyncio.run_coroutine_threadsafe(activate_next_item_message(next_item), bot.loop)
        persist_queue_state()
        cleanup_media_cache()


def _queue_status_text(item, active):
    is_text = item.get("item_type") == "text"
    if item.get("requires_normalization") and not _cached_video_exists(item.get("normalized_media_file")):
        return "⚙️ **Vidéo reçue — préparation en cours...**"
    if active:
        return "💬 **Message texte en cours d'affichage...**" if is_text else "🎬 **Média en cours de diffusion...**"
    return "⏳ **En attente dans la file...**"


async def send_control_message(item, is_active):
    try:
        source_message = item.get("message_obj")
        if source_message is None:
            return
        view = ItemStopView(item, is_active)
        status_text = _queue_status_text(item, is_active)
        message = await source_message.reply(status_text, view=view)
        item["control_message"] = message
        persist_queue_state()
    except Exception as error:
        print(f"Erreur critique en envoyant le message de contrôle : {error}")


async def activate_next_item_message(item):
    try:
        if item.get("control_message"):
            view = ItemStopView(item, active=True)
            await item["control_message"].edit(
                content=_queue_status_text(item, True), view=view
            )
    except Exception as error:
        print(f"Erreur activation prochain élément : {error}")


def _active_playback_viewers_locked(now=None):
    """Les clients qui ont interrogé l'API récemment et dont Live Chat est actif.

    Appelé avec data_lock détenu. Un overlay fermé ne doit pas bloquer la file.
    """
    if now is None:
        now = time.monotonic()
    return {
        user_id for user_id in active_users
        if now - client_last_seen.get(user_id, 0.0) <= CLIENT_HEARTBEAT_TTL
    }


def _current_item_id_locked():
    if not current_active_item:
        return None
    return str(
        current_active_item.get("item_id")
        or getattr(current_active_item.get("message_obj"), "id", current_active_item.get("url", ""))
    )


def _queue_item_is_ready(item):
    if not isinstance(item, dict):
        return False
    if not item.get("requires_normalization"):
        return True
    return _cached_video_exists(item.get("normalized_media_file"))


def _promote_next_ready_item_locked():
    """Promote uniquement la tête de file si sa vidéo est déjà normalisée.

    Appelé avec data_lock détenu. Ne saute jamais une vidéo en préparation,
    afin de préserver strictement l'ordre d'arrivée des messages Discord.
    """
    global current_active_item, global_queue
    if current_active_item is not None or not global_queue:
        return None
    if not _queue_item_is_ready(global_queue[0]):
        return None
    current_active_item = global_queue.pop(0)
    playback_finished_by.clear()
    playback_failed_by.clear()
    return current_active_item


def _advance_shared_item_locked(log_reason):
    """Avance la file pendant que data_lock est détenu; renvoie le nom suivant."""
    global current_active_item, global_queue, last_pop_time
    old_item = current_active_item
    if old_item is None:
        return None
    old_item_id = _current_item_id_locked()
    _discard_cached_video_for_item(old_item)

    last_pop_time = time.time()
    if old_item.get("control_message") and bot.loop and bot.loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(safe_delete_msg(old_item["control_message"]), bot.loop)
        except RuntimeError as error:
            print(f"[QUEUE] Suppression du contrôle différée impossible : {error}", flush=True)

    current_active_item = None
    promoted_item = _promote_next_ready_item_locked()
    if promoted_item and promoted_item.get("control_message") and bot.loop and bot.loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(activate_next_item_message(promoted_item), bot.loop)
        except RuntimeError as error:
            print(f"[QUEUE] Activation du contrôle suivant différée impossible : {error}", flush=True)
    next_name = promoted_item.get("name") if promoted_item else None

    playback_finished_by.clear()
    playback_failed_by.clear()
    persist_queue_state()
    print(f"[QUEUE] Élément {old_item_id or 'inconnu'} terminé — file avancée ({log_reason}).", flush=True)
    return next_name


def _advance_if_all_recent_viewers_reported_locked(now=None):
    """Évite qu'un overlay fermé juste avant le dernier rapport bloque la file."""
    if current_active_item is None:
        return False
    expected = _active_playback_viewers_locked(now)
    if not expected:
        return False
    reported = (playback_finished_by | playback_failed_by) & expected
    if expected.issubset(reported):
        _advance_shared_item_locked("tous les overlays actifs ont fini ou sont devenus inactifs")
        return True
    return False


@app.route("/get_next_meme", methods=["GET"])
def get_next_meme():
    global current_active_item
    requested_name = request.args.get("user", "").strip()
    user_id = resolve_api_user(requested_name)

    with data_lock:
        if user_id is None or user_id not in active_users:
            return jsonify({
                "url": None,
                "position": "center",
                "game_mode": False,
                "status": "inactive",
            })

        # Présence client utilisée pour ne pas attendre un overlay fermé/crashé.
        now_mono = time.monotonic()
        client_last_seen[user_id] = now_mono
        # Purge légère des anciens clients inactifs pour garder le dictionnaire borné.
        for old_id, seen_at in list(client_last_seen.items()):
            if old_id not in active_users and now_mono - seen_at > 600:
                client_last_seen.pop(old_id, None)

        # Si un overlay s'est fermé pendant que les autres attendaient, ses
        # battements expirés permettent d'avancer au prochain GET, sans rester bloqué.
        _advance_if_all_recent_viewers_reported_locked(now_mono)

        position = user_positions.get(user_id, "center")
        if position not in ("left", "center", "right"):
            position = "center"
        game_mode = bool(user_game_modes.get(user_id, False))
        # Dernière barrière côté API : aucune réponse ne doit exposer Centre en Mode Jeu,
        # même si les données viennent d'une ancienne version du stockage.
        if game_mode and position == "center":
            position = "right"
            user_positions[user_id] = position
            swift_save_data()

        while current_active_item and current_active_item.get("requires_normalization"):
            normalized_file = current_active_item.get("normalized_media_file")
            if _cached_video_exists(normalized_file):
                break
            missing_id = _current_item_id_locked()
            print(
                f"[VIDEO] Cache normalisé absent pour {missing_id}; élément écarté sans servir l'original.",
                flush=True,
            )
            _advance_shared_item_locked("cache MP4 normalisé absent")

        if current_active_item:
            active_url = current_active_item.get("url")
            normalized_file = current_active_item.get("normalized_media_file")
            normalized_media = _cached_video_exists(normalized_file)
            if normalized_media:
                active_url = request.host_url.rstrip("/") + url_for(
                    "serve_normalized_video", filename=normalized_file
                )
            item_id = str(
                current_active_item.get("item_id")
                or getattr(current_active_item.get("message_obj"), "id", active_url or "")
            )
            item_type = current_active_item.get("item_type") or ("media" if active_url else "text")
            res_data = {
                "item_id": item_id,
                "item_type": item_type,
                "name": current_active_item.get("name", ""),
                "avatar": current_active_item.get("avatar", ""),
                "content": current_active_item.get("content", ""),
                "url": active_url,
                "duration_ms": current_active_item.get("duration_ms"),
                "content_type": "video/mp4" if normalized_media else "",
                "normalized": bool(normalized_media),
                "position": position,
                "game_mode": game_mode,
                "status": "active",
            }
        else:
            res_data = {
                "url": None,
                "position": position,
                "game_mode": game_mode,
                "status": "active",
            }
    return jsonify(res_data)


@app.route("/pop_meme", methods=["POST"])
def pop_meme():
    """Rapporte la fin locale d'un média partagé.

    La file n'avance que lorsque tous les overlays actifs récemment vus ont fini
    ou signalé qu'ils ne peuvent pas lire ce média. Une fin locale isolée ne coupe
    donc plus la lecture des autres membres.
    """
    global current_active_item, global_queue, last_pop_time
    requested_name = request.args.get("user", "").strip()
    requested_item_id = request.args.get("item_id", "").strip()
    reason = request.args.get("reason", "finished").strip().lower()
    if reason not in ("finished", "failed"):
        reason = "finished"
    user_id = resolve_api_user(requested_name)

    with data_lock:
        current_item_id = _current_item_id_locked()
        if requested_item_id and current_item_id != requested_item_id:
            name = current_active_item["name"] if current_active_item else None
            return jsonify({
                "status": "stale",
                "next": name,
                "current_item_id": current_item_id,
            })

        if not current_active_item:
            return jsonify({"status": "stale", "next": None, "current_item_id": None})

        if user_id is None or user_id not in active_users:
            return jsonify({"status": "inactive", "next": current_active_item.get("name")})

        now_mono = time.monotonic()
        client_last_seen[user_id] = now_mono
        if reason == "failed":
            playback_failed_by.add(user_id)
            playback_finished_by.discard(user_id)
        else:
            playback_finished_by.add(user_id)
            playback_failed_by.discard(user_id)

        expected = _active_playback_viewers_locked(now_mono)
        # Le demandeur doit compter même si son dernier poll date juste avant TTL.
        expected.add(user_id)
        reported = (playback_finished_by | playback_failed_by) & expected
        pending = expected - reported

        if pending:
            print(
                f"[QUEUE] Média {_current_item_id_locked()} : {len(reported)}/{len(expected)} "
                f"clients terminés; attente de {len(pending)}.",
                flush=True,
            )
            return jsonify({
                "status": "waiting",
                "next": current_active_item.get("name"),
                "finished": len(reported),
                "required": len(expected),
                "pending": len(pending),
            })

        # Tous les clients actifs récemment vus ont fini ou signalé un échec.
        next_name = _advance_shared_item_locked("tous les clients attendus ont fini ou échoué")
        return jsonify({"status": "success", "next": next_name})


async def safe_delete_msg(message):
    try:
        await message.delete()
    except Exception:
        pass


def run_flask():
    # Altare expose le port attribué via SERVER_PORT. PORT et APP_PORT restent
    # acceptés pour la compatibilité Render et les tests locaux.
    raw_port = (
        os.environ.get("SERVER_PORT")
        or os.environ.get("APP_PORT")
        or os.environ.get("PORT")
        or "5000"
    )
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        raise RuntimeError(f"Port serveur invalide : {raw_port!r}")

    print(f"[FLASK] Démarrage de l'API sur 0.0.0.0:{port} (SERVER_PORT prioritaire)...", flush=True)
    # Waitress est un serveur WSGI de production, adapté au port public attribué.
    from waitress import serve
    serve(app, host="0.0.0.0", port=port, threads=8, channel_timeout=60)


# Le délai est mémorisé pour qu'un redémarrage du processus ne relance pas
# immédiatement une connexion après un blocage Cloudflare/429.
# Pour survivre aux redéploiements Render, DISCORD_RETRY_STATE_FILE doit pointer
# vers un stockage réellement persistant (par exemple /var/data avec un disque Render).
DISCORD_RETRY_STATE_FILE = os.environ.get(
    "DISCORD_RETRY_STATE_FILE", "discord_retry_state.json"
)
CLOUDFLARE_FALLBACK_COOLDOWN = max(
    3600.0,
    float(os.environ.get("DISCORD_CLOUDFLARE_FALLBACK_SECONDS", "21600")),
)


def _short_error_message(error, limit=240):
    """Évite d'inonder les logs avec la page HTML renvoyée par Cloudflare."""
    message = " ".join(str(error).split())
    if len(message) > limit:
        return message[:limit] + "…"
    return message


def _retry_after_from_http_exception(error):
    """Récupère Retry-After sous forme de secondes ou de date HTTP."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    value = headers.get("Retry-After") or headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            retry_date = email.utils.parsedate_to_datetime(str(value))
            if retry_date.tzinfo is None:
                retry_date = retry_date.replace(tzinfo=__import__("datetime").timezone.utc)
            return max(0.0, retry_date.timestamp() - time.time())
        except Exception:
            return None


def _is_cloudflare_block(error):
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {}) or {}
    text = str(getattr(error, "text", "") or error).lower()
    server = str(headers.get("Server", headers.get("server", ""))).lower()
    return (
        getattr(error, "status", None) == 429
        and (
            "cloudflare" in text
            or "error 1015" in text
            or "1015" in text
            or "cf-ray" in {str(k).lower() for k in headers.keys()}
            or "cloudflare" in server
        )
    )


def _load_discord_retry_deadline():
    """Combine le délai enregistré et un verrou administrateur survivant aux redémarrages."""
    try:
        env_deadline = max(0.0, float(os.environ.get("DISCORD_RETRY_NOT_BEFORE_UNIX", "0") or 0))
    except (TypeError, ValueError):
        env_deadline = 0.0
    try:
        with open(DISCORD_RETRY_STATE_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
        file_deadline = max(0.0, float(data.get("retry_until", 0.0)))
    except FileNotFoundError:
        file_deadline = 0.0
    except Exception as error:
        print(
            f"[DISCORD] État de refroidissement illisible ({DISCORD_RETRY_STATE_FILE}): "
            f"{type(error).__name__}: {error}", flush=True
        )
        file_deadline = 0.0
    return max(env_deadline, file_deadline)


def _save_discord_retry_deadline(deadline, reason):
    try:
        path = os.path.abspath(DISCORD_RETRY_STATE_FILE)
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="discord_retry_", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(
                    {"retry_until": float(deadline), "reason": str(reason), "saved_at": time.time()},
                    file,
                    ensure_ascii=False,
                )
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                try:
                    os.remove(temporary)
                except OSError:
                    pass
        print(
            f"[DISCORD] Délai de reprise enregistré jusqu'à "
            f"{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(deadline))} "
            f"dans {path}.", flush=True
        )
    except Exception as error:
        print(
            f"[DISCORD] AVERTISSEMENT : impossible de persister le délai de reprise : "
            f"{type(error).__name__}: {error}. Le délai reste appliqué en mémoire.",
            flush=True,
        )


def _clear_discord_retry_state():
    try:
        if os.path.isfile(DISCORD_RETRY_STATE_FILE):
            os.remove(DISCORD_RETRY_STATE_FILE)
            print("[DISCORD] Délai de reprise effacé après connexion réussie.", flush=True)
    except Exception as error:
        print(f"[DISCORD] Impossible d'effacer l'ancien délai : {error}", flush=True)


async def _wait_until_retry_allowed():
    deadline = _load_discord_retry_deadline()
    remaining = deadline - time.time()
    if remaining > 0:
        print(
            f"[DISCORD] Verrou de sécurité actif : aucune tentative pendant encore "
            f"{int(remaining)} s. Flask reste disponible.", flush=True
        )
        await asyncio.sleep(remaining)


async def run_discord_with_backoff(token):
    """Garde Flask disponible, respecte Retry-After et évite les reprises agressives."""
    delay = 60.0
    max_backoff = 900.0
    await _wait_until_retry_allowed()

    while True:
        wait_seconds = delay
        retry_reason = "discord_login_backoff"
        print(
            f"[DISCORD] Tentative de connexion; secours actuel : {int(delay)} s.",
            flush=True,
        )
        try:
            await bot.start(token, reconnect=True)
            print("[DISCORD] bot.start() s'est terminé sans exception.", flush=True)
            wait_seconds = delay
        except asyncio.CancelledError:
            raise
        except discord.HTTPException as error:
            status = getattr(error, "status", None)
            retry_after = _retry_after_from_http_exception(error)
            cloudflare_block = _is_cloudflare_block(error)
            if status == 429:
                if retry_after is not None and retry_after > 0:
                    wait_seconds = max(delay, retry_after)
                elif cloudflare_block:
                    wait_seconds = max(delay, CLOUDFLARE_FALLBACK_COOLDOWN)
                else:
                    wait_seconds = max(delay, 300.0)
                category = "Cloudflare / 1015" if cloudflare_block else "HTTP 429"
                retry_reason = "cloudflare_429" if cloudflare_block else "http_429"
                print(
                    f"[DISCORD] {category} à la connexion. Respect du refroidissement : "
                    f"{int(wait_seconds)} s. Détail: {_short_error_message(error)}",
                    flush=True,
                )
            else:
                # Les erreurs 401/403 répétées sont des requêtes invalides. Ne pas
                # marteler l'API toutes les minutes si le secret ou les permissions sont faux.
                wait_seconds = max(delay, 3600.0 if status in (401, 403) else 300.0)
                print(
                    f"[DISCORD] Erreur HTTP de connexion (status={status}). "
                    f"Nouvel essai au plus tôt dans {int(wait_seconds)} s. "
                    f"Détail: {_short_error_message(error)}",
                    flush=True,
                )
        except discord.LoginFailure as error:
            wait_seconds = max(delay, 3600.0)
            print(
                f"[DISCORD] Échec d'authentification. Vérifie DISCORD_TOKEN dans Render. "
                f"Nouvel essai au plus tôt dans {int(wait_seconds)} s. "
                f"Détail: {_short_error_message(error)}",
                flush=True,
            )
        except (OSError, asyncio.TimeoutError) as error:
            wait_seconds = delay
            print(
                f"[DISCORD] Erreur réseau temporaire: {type(error).__name__}: {error}. "
                f"Nouvel essai dans {int(wait_seconds)} s.", flush=True,
            )
        except Exception as error:
            wait_seconds = delay
            print(
                f"[DISCORD] Erreur inattendue: {type(error).__name__}: "
                f"{_short_error_message(error)}. Nouvel essai dans {int(wait_seconds)} s.",
                flush=True,
            )

        deadline = time.time() + wait_seconds
        if wait_seconds >= 300.0:
            _save_discord_retry_deadline(deadline, retry_reason)
        print(
            f"[DISCORD] Flask reste actif. Pas de nouvelle tentative avant "
            f"{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(deadline))}.",
            flush=True,
        )
        await asyncio.sleep(wait_seconds)
        delay = min(max(delay * 2, 60.0), max_backoff)


async def main():
    print(f"[BUILD] BOT_BUILD_ID={BOT_BUILD_ID}", flush=True)
    print("[STARTUP] main() démarré.", flush=True)
    try:
        _get_ffmpeg_executable()
    except Exception as media_error:
        print(
            f"[VIDEO] Conversion indisponible au démarrage (API et Discord restent actifs): {media_error}",
            flush=True,
        )
    flask_thread = Thread(target=run_flask, daemon=True, name="flask-server")
    flask_thread.start()
    print(f"[STARTUP] Thread Flask lancé (alive={flask_thread.is_alive()}).", flush=True)

    # Let HTTP health checks succeed before attempting Discord login.
    await asyncio.sleep(1.0)
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    print(f"[STARTUP] Variable DISCORD_TOKEN présente: {'oui' if bool(token) else 'NON' }.", flush=True)
    if not token:
        print(
            "[ERREUR] DISCORD_TOKEN est absente ou vide dans Render > Environment. "
            "L'API web reste active; Discord ne peut pas se connecter.",
            flush=True,
        )
        while True:
            await asyncio.sleep(3600)

    discord_task = asyncio.create_task(run_discord_with_backoff(token), name="discord-reconnect-loop")
    while True:
        await asyncio.sleep(10)
        if not flask_thread.is_alive():
            raise RuntimeError("Le serveur Flask/Waitress s'est arrêté; le superviseur relancera l'application.")
        if discord_task.done():
            try:
                error = discord_task.exception()
            except asyncio.CancelledError:
                error = RuntimeError("La tâche Discord a été annulée.")
            print(f"[WATCHDOG] La boucle Discord s'est arrêtée ({error!r}); nouvelle tentative.", flush=True)
            await asyncio.sleep(5)
            discord_task = asyncio.create_task(run_discord_with_backoff(token), name="discord-reconnect-loop")


if __name__ == "__main__":
    asyncio.run(main())
