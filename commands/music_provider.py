"""Bounded, public-network MP3 downloads with isolated temporary-file ownership."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import socket
import uuid
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp

from utils.common import UserError


LOG = logging.getLogger("discordbot.music.provider")
PROJECT = Path(__file__).resolve().parents[1]
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
OWNED_NAME = re.compile(r"music-[0-9a-f]{32}\.mp3(?:\.part)?\Z")
YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"})
CDN_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
_ACTIVE_PATHS: set[Path] = set()


def _public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return bool(address.is_global and not (address.is_multicast or address.is_reserved or address.is_unspecified))
    except ValueError:
        return False


def validate_https_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 4096 or any(ord(char) < 33 for char in value):
        raise UserError("Podaj prawidłowy, publiczny adres HTTPS.")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise UserError("Nieprawidłowy adres pliku.") from error
    if parsed.scheme != "https" or not host or parsed.username is not None or parsed.password is not None or port not in (None, 443) or parsed.fragment:
        raise UserError("Dozwolone są publiczne adresy HTTPS bez loginu i niestandardowego portu.")
    host = host.lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-z0-9.-]+", host) or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise UserError("Ten adres nie jest publicznym źródłem audio.")
    else:
        if not _public_address(host):
            raise UserError("Adresy sieci prywatnej i lokalnej nie są dozwolone.")
    return value


def is_youtube_url(value: str) -> bool:
    try:
        return urlsplit(value).hostname in YOUTUBE_HOSTS
    except (ValueError, TypeError):
        return False


def normalize_youtube_url(value: str) -> str:
    validate_https_url(value)
    parsed = urlsplit(value)
    if parsed.hostname not in YOUTUBE_HOSTS:
        raise UserError("Wklej link do pojedynczego filmu YouTube.")
    pieces = [part for part in parsed.path.split("/") if part]
    if parsed.hostname == "youtu.be":
        video = pieces[0] if len(pieces) == 1 else ""
    elif parsed.path == "/watch":
        values = parse_qs(parsed.query).get("v", [])
        video = values[0] if len(values) == 1 else ""
    elif len(pieces) == 2 and pieces[0] in {"shorts", "live", "embed"}:
        video = pieces[1]
    else:
        video = ""
    if VIDEO_ID.fullmatch(video) is None:
        raise UserError("Potrzebny jest link do pojedynczego filmu. Playlisty i transmisje bez dostępnego nagrania nie są obsługiwane.")
    return f"https://www.youtube.com/watch?v={video}"


class PublicResolver(aiohttp.abc.AbstractResolver):
    """Return validated numeric destinations, so connect cannot re-resolve DNS."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        results = await asyncio.get_running_loop().getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        if not results or any(not _public_address(item[4][0]) for item in results):
            raise UserError("Źródło wskazuje adres lokalny lub prywatny. Pobieranie zablokowane.")
        seen, records = set(), []
        for address_family, _, protocol, _, address in results:
            key = (address_family, address[0], address[1])
            if key not in seen:
                seen.add(key)
                records.append(dict(hostname=host, host=address[0], port=address[1], family=address_family,
                                    proto=protocol, flags=socket.AI_NUMERICHOST))
        return records

    async def close(self):
        pass


def find_ffmpeg() -> str:
    explicit = os.getenv("FFMPEG_PATH", "").strip()
    if explicit:
        return explicit
    installed = shutil.which("ffmpeg")
    if installed:
        return installed
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return "ffmpeg"


def _setting(name, default, minimum, maximum):
    raw = os.getenv(name, str(default)).strip()
    if not raw.isascii() or not raw.isdecimal() or not minimum <= int(raw) <= maximum:
        raise UserError(f"Ustawienie {name} musi być liczbą od {minimum} do {maximum}.")
    return int(raw)


@dataclass(frozen=True)
class MusicConfig:
    provider: str = "samplecut"
    max_media_bytes: int = 50 * 1024 * 1024
    max_media_seconds: int = 3600
    queue_limit: int = 20
    idle_seconds: int = 120
    temp_dir: Path = PROJECT / "data" / "music_tmp"
    ffmpeg_executable: str = "ffmpeg"

    @classmethod
    def from_env(cls):
        provider = os.getenv("MUSIC_PROVIDER", "samplecut").strip().lower()
        if provider == "ytmp3ge":
            provider = "ytmp3_ge"
        if provider not in {"samplecut", "ytmp3_ge"}:
            raise UserError("MUSIC_PROVIDER musi mieć wartość samplecut albo ytmp3_ge.")
        directory = Path(os.getenv("MUSIC_TEMP_DIR", "data/music_tmp").strip() or "data/music_tmp")
        if not directory.is_absolute():
            directory = PROJECT / directory
        return cls(provider=provider,
                   max_media_bytes=_setting("MUSIC_MAX_MEDIA_MB", 50, 1, 250) * 1024 * 1024,
                   max_media_seconds=_setting("MUSIC_MAX_MEDIA_SECONDS", 3600, 1, 3600),
                   queue_limit=_setting("MUSIC_QUEUE_LIMIT", 20, 1, 100),
                   idle_seconds=_setting("MUSIC_IDLE_SECONDS", 120, 10, 3600),
                   temp_dir=directory.absolute(), ffmpeg_executable=find_ffmpeg())


def _not_link(path: Path) -> bool:
    return not path.is_symlink() and not (hasattr(os.path, "isjunction") and os.path.isjunction(path))


def _owned_unlink(path: Path, root: Path):
    if path.parent != root or not OWNED_NAME.fullmatch(path.name) or not _not_link(path) or not _not_link(root):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        LOG.warning("music.temp.cleanup.failed type=%s", type(error).__name__)


@dataclass
class PreparedTrack:
    path: Path
    title: str
    webpage_url: str | None = None
    duration: float | None = None
    _root: Path | None = field(default=None, repr=False, compare=False)

    def cleanup(self):
        if self._root is not None:
            _owned_unlink(Path(self.path), self._root)
            _ACTIVE_PATHS.discard(Path(self.path))


class MusicProvider:
    def __init__(self, config: MusicConfig, session=None):
        self.config = config
        self.root = Path(config.temp_dir).absolute()
        if any(not _not_link(parent) for parent in (self.root, *self.root.parents)):
            raise UserError("Folder plików muzycznych nie może być dowiązaniem.")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.root.is_dir() or not _not_link(self.root):
            raise UserError("Nie można bezpiecznie przygotować folderu muzyki.")
        self._session, self._owns_session = session, session is None
        self._closed = False
        self.startup_cleanup()

    def startup_cleanup(self):
        for path in self.root.iterdir():
            if path not in _ACTIVE_PATHS and path.is_file() and OWNED_NAME.fullmatch(path.name):
                _owned_unlink(path, self.root)

    def _client(self):
        if self._closed:
            raise UserError("Pobieranie muzyki jest wyłączane.")
        if self._session is None:
            connector = aiohttp.TCPConnector(resolver=PublicResolver(), ttl_dns_cache=10, limit=8)
            self._session = aiohttp.ClientSession(connector=connector, trust_env=False,
                timeout=aiohttp.ClientTimeout(total=150, connect=15, sock_read=130))
        return self._session

    async def close(self):
        self._closed = True
        if self._owns_session and self._session is not None:
            await self._session.close()

    async def _json(self, endpoint, **kwargs):
        try:
            async with self._client().post(endpoint, allow_redirects=False, **kwargs) as response:
                raw = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    raw.extend(chunk)
                    if len(raw) > 256 * 1024:
                        raise UserError("Dostawca zwrócił nieprawidłową odpowiedź.")
                if response.status == 429:
                    retry = response.headers.get("Retry-After", "")
                    note = f" Spróbuj za {min(600, int(retry))} s." if retry.isdecimal() and len(retry) <= 6 else " Spróbuj ponownie później."
                    raise UserError("Limit konwersji u dostawcy MP3 został osiągnięty." + note)
                if response.status in {502, 503, 504}:
                    raise UserError("Dostawca MP3 jest chwilowo niedostępny. Spróbuj później.")
                try:
                    data = json.loads(raw)
                except (ValueError, UnicodeError) as error:
                    raise UserError("Dostawca MP3 nie zwrócił prawidłowych danych.") from error
                if not isinstance(data, dict):
                    raise UserError("Nieprawidłowa odpowiedź dostawcy MP3.")
                if not 200 <= response.status < 300 or data.get("success") is False or "error" in data:
                    detail = data.get("error", {})
                    code = detail.get("code") if isinstance(detail, dict) else None
                    messages = {
                        "too_long": "Film jest za długi dla dostawcy MP3 (maksymalnie 60 minut).",
                        "extract_failed": "Dostawca nie może pobrać filmu. Może być prywatny, usunięty lub ograniczony.",
                        "set_not_track": "Podaj pojedynczy film, a nie playlistę lub album.",
                        "unsupported_url": "Dostawca nie obsługuje tego linku.",
                        "api_disabled": "Dostawca MP3 chwilowo wyłączył API.",
                    }
                    raise UserError(messages.get(code, "Konwersja filmu na MP3 nie powiodła się. Spróbuj innego publicznego filmu."))
                return data
        except (aiohttp.ClientError, OSError, TimeoutError) as error:
            LOG.warning("music.provider.request.failed type=%s", type(error).__name__)
            raise UserError("Nie udało się połączyć z dostawcą MP3. Spróbuj później.") from error

    async def youtube(self, url):
        canonical = normalize_youtube_url(url)
        if self.config.provider == "samplecut":
            data = await self._json("https://api.samplecut.app/v1/downloads",
                json={"url": canonical, "format": "mp3", "response": "url"},
                headers={"X-Client-Name": "DiscordBot", "Content-Type": "application/json"})
            if data.get("format", "mp3") != "mp3":
                raise UserError("Dostawca nie zwrócił pliku MP3.")
            address, duration = data.get("download_url"), data.get("track_duration_sec")
        else:
            data = await self._json("https://ytmp3.ge/api/convert", data={"youtube_url": canonical, "quality": "192"})
            address, duration = data.get("downloadUrl"), None
            text = data.get("duration")
            if isinstance(text, str) and re.fullmatch(r"\d{1,3}:\d{2}(?::\d{2})?", text):
                duration = 0
                for part in text.split(":"):
                    duration = duration * 60 + int(part)
        if duration is not None and (type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0 or duration > self.config.max_media_seconds + 0.5):
            raise UserError("Utwór przekracza limit długości albo ma nieprawidłowy czas trwania.")
        title = str(data.get("title") or "Utwór YouTube")
        return await self._download(address, self._title(title), canonical)

    async def attachment(self, attachment):
        filename = str(getattr(attachment, "filename", ""))
        if not filename.lower().endswith(".mp3"):
            raise UserError("Prześlij plik z rozszerzeniem .mp3.")
        size = getattr(attachment, "size", None)
        if type(size) is not int or not 0 < size <= self.config.max_media_bytes:
            raise UserError("Załącznik jest pusty lub przekracza limit rozmiaru MP3.")
        address = str(attachment.url)
        validate_https_url(address)
        if urlsplit(address).hostname not in CDN_HOSTS:
            raise UserError("Załącznik nie pochodzi z CDN Discorda.")
        return await self._download(address, self._title(Path(filename).stem), None, attachment=True)

    async def direct_mp3(self, url):
        validate_https_url(url)
        if not urlsplit(url).path.lower().endswith(".mp3"):
            raise UserError("Podaj link YouTube albo bezpośredni publiczny link HTTPS do pliku .mp3.")
        return await self._download(url, self._title(Path(urlsplit(url).path).stem), url)

    @staticmethod
    def _title(value):
        return "".join(char for char in value if char.isprintable()).strip()[:160] or "Utwór MP3"

    async def _download(self, address, title, webpage_url, *, attachment=False):
        validate_https_url(address)
        final = self.root / f"music-{uuid.uuid4().hex}.mp3"
        partial = final.with_suffix(".mp3.part")
        _ACTIVE_PATHS.update((partial, final))
        try:
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as output:
                current = address
                for redirect in range(4):
                    validate_https_url(current)
                    async with self._client().get(current, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=120, connect=15, sock_read=30)) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location or redirect == 3:
                                raise UserError("Zbyt wiele przekierowań podczas pobierania MP3.")
                            current = urljoin(current, location)
                            continue
                        if attachment and response.status in {403, 404}:
                            raise UserError("Adres załącznika wygasł lub jest niedostępny. Prześlij plik ponownie przez /music plik.")
                        if response.status != 200:
                            raise UserError("Plik MP3 jest niedostępny. Spróbuj ponownie lub prześlij załącznik.")
                        content_type = response.headers.get("Content-Type", "").lower()
                        if any(value in content_type for value in ("text/", "html", "json", "xml")):
                            raise UserError("Pod tym adresem znajduje się strona lub błąd, a nie plik MP3.")
                        length = response.headers.get("Content-Length")
                        if length and length.isdecimal() and int(length) > self.config.max_media_bytes:
                            raise UserError("Plik MP3 przekracza limit rozmiaru.")
                        count = 0
                        async for chunk in response.content.iter_chunked(65536):
                            count += len(chunk)
                            if count > self.config.max_media_bytes:
                                raise UserError("Plik MP3 przekracza limit rozmiaru.")
                            output.write(chunk)
                        if count == 0:
                            raise UserError("Pobrany plik MP3 jest pusty.")
                        break
            duration = await self._validate_audio(partial)
            partial.replace(final)
            _ACTIVE_PATHS.discard(partial)
            return PreparedTrack(final, title, webpage_url, duration, self.root)
        except BaseException as error:
            _owned_unlink(partial, self.root)
            _owned_unlink(final, self.root)
            _ACTIVE_PATHS.difference_update((partial, final))
            if isinstance(error, (aiohttp.ClientError, OSError, TimeoutError)):
                LOG.warning("music.download.failed type=%s", type(error).__name__)
                raise UserError("Pobieranie MP3 nie powiodło się. Plik tymczasowy został usunięty.") from error
            raise

    async def _validate_audio(self, path):
        # The demuxer is forced: an HLS/playlist file renamed to .mp3 cannot
        # instruct ffmpeg to open another source or internal network URL.
        try:
            process = await asyncio.create_subprocess_exec(self.config.ffmpeg_executable,
                "-hide_banner", "-nostdin", "-protocol_whitelist", "file,pipe", "-f", "mp3", "-i", str(path),
                "-map", "0:a:0", "-vn", "-t", "1", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1",
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except (FileNotFoundError, PermissionError, OSError) as error:
            raise UserError("Nie można uruchomić FFmpeg. Zainstaluj nowe requirements.txt lub ustaw FFMPEG_PATH.") from error

        async def bounded(stream, limit):
            tail = bytearray()
            total = 0
            while chunk := await stream.read(8192):
                total += len(chunk)
                tail.extend(chunk)
                if len(tail) > limit:
                    del tail[:-limit]
            return bytes(tail), total

        output_task = asyncio.create_task(bounded(process.stdout, 32000))
        error_task = asyncio.create_task(bounded(process.stderr, 65536))
        try:
            async with asyncio.timeout(20):
                await process.wait()
                (_, count), (details, _) = await asyncio.gather(output_task, error_task)
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            await asyncio.gather(output_task, error_task, return_exceptions=True)
            raise
        if process.returncode != 0 or count == 0 or re.search(rb"Audio:\s*mp3(?:float)?\b", details) is None:
            LOG.warning("music.decode.failed exit=%s decoded_bytes=%s", process.returncode, count)
            raise UserError("Pobrany plik nie zawiera prawidłowego, możliwego do odtworzenia audio MP3.")
        match = re.search(rb"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", details)
        if match is None:
            raise UserError("Nie można wiarygodnie ustalić długości tego MP3. Prześlij inny plik.")
        duration = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
        if duration <= 0 or duration > self.config.max_media_seconds + 0.5:
            raise UserError("Plik MP3 przekracza ustawiony limit długości.")
        return duration
