#!/usr/bin/env python3
from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
from email.parser import BytesParser
from email.policy import default
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LIBRARY = ROOT / "library"
TRASH = LIBRARY / ".trash"
APP_HTML = ROOT / "audio_log_app.html"
WHISPERX_BIN = ROOT / ".venv-whisperx" / "bin" / "whisperx"

MODEL_NAME = os.environ.get("WHISPERX_MODEL", "small.en")
PORT = int(os.environ.get("PORT", "8766"))
HOST = os.environ.get("HOST", "0.0.0.0")

jobs_lock = threading.Lock()
jobs: dict[str, dict] = {}


def now() -> float:
    return time.time()


def slugify(text: str) -> str:
    stem = Path(text).stem.lower()
    stem = re.sub(r"[^a-z0-9]+", "-", stem).strip("-")
    return stem or "audio"


def read_json(path: Path, default_value=None):
    if not path.exists():
        return default_value
    return json.loads(path.read_text())


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def date_string(timestamp: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(timestamp or now()))


def is_date_string(value: str) -> bool:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        time.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def current_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"


def item_dir(item_id: str) -> Path:
    return LIBRARY / item_id


def metadata_path(item_id: str) -> Path:
    return item_dir(item_id) / "metadata.json"


def transcript_paths(base_dir: Path) -> dict[str, Path]:
    return {
        "json": base_dir / "audio.16k.json",
        "raw": base_dir / "audio.16k.raw.json",
        "flush": base_dir / "audio.16k.flush.json",
        "words": base_dir / "audio.16k.words.tsv",
        "txt": base_dir / "audio.16k.txt",
        "srt": base_dir / "audio.16k.srt",
        "vtt": base_dir / "audio.16k.vtt",
    }


def public_item(item_id: str) -> dict:
    meta = read_json(metadata_path(item_id), {})
    status = meta.get("status", "unknown")
    base = f"/media/{urllib.parse.quote(item_id)}/"
    stored_filename = meta.get("stored_filename", "")
    audio_filename = stored_filename if stored_filename and (item_dir(item_id) / stored_filename).exists() else "audio.16k.wav"
    session_date = meta.get("session_date") or date_string(meta.get("created_at"))
    meta.update(
        {
            "id": item_id,
            "session_date": session_date,
            "audio_url": base + urllib.parse.quote(audio_filename),
            "original_url": base + urllib.parse.quote(stored_filename),
            "transcript_url": f"/api/transcripts/{urllib.parse.quote(item_id)}/raw",
            "raw_transcript_url": f"/api/transcripts/{urllib.parse.quote(item_id)}/raw",
            "status": status,
        }
    )
    with jobs_lock:
        if item_id in jobs:
            meta["status"] = jobs[item_id].get("status", status)
            meta["log_tail"] = jobs[item_id].get("log_tail", [])
            meta["progress"] = jobs[item_id].get("progress")
    return meta


def all_item_ids() -> list[str]:
    if not LIBRARY.exists():
        return []
    ids = []
    for path in LIBRARY.iterdir():
        if path.name.startswith("."):
            continue
        if path.is_dir() and (path / "metadata.json").exists():
            ids.append(path.name)
    return ids


def update_item_metadata(item_id: str, title: str | None = None, session_date: str | None = None) -> dict:
    meta_path = metadata_path(item_id)
    if item_id not in all_item_ids():
        raise FileNotFoundError(item_id)
    meta = read_json(meta_path, {})
    if title is not None:
        meta["title"] = title.strip() or meta.get("title") or item_id
    if session_date is not None:
        session_date = session_date.strip()
        if not is_date_string(session_date):
            raise ValueError("Date must use YYYY-MM-DD.")
        meta["session_date"] = session_date
    meta["updated_at"] = now()
    write_json(meta_path, meta)
    return public_item(item_id)


def trash_item(item_id: str) -> Path:
    if item_id not in all_item_ids():
        raise FileNotFoundError(item_id)
    meta = read_json(metadata_path(item_id), {})
    if meta.get("status") in {"queued", "processing"}:
        raise RuntimeError("cannot delete while processing")

    base = item_dir(item_id)
    TRASH.mkdir(parents=True, exist_ok=True)
    target = TRASH / f"{item_id}-{int(now())}"
    meta["status"] = "deleted"
    meta["deleted_at"] = now()
    write_json(metadata_path(item_id), meta)
    with jobs_lock:
        jobs.pop(item_id, None)
    shutil.move(str(base), str(target))
    return target


def get_duration_seconds(path: Path) -> float | None:
    try:
        output = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            text=True,
        ).strip()
        return round(float(output), 3)
    except Exception:
        return None


def append_job_log(item_id: str, line: str) -> None:
    line = line.rstrip()
    with jobs_lock:
        job = jobs.setdefault(item_id, {"status": "processing", "log_tail": []})
        tail = job.setdefault("log_tail", [])
        tail.append(line)
        del tail[:-80]
        progress = job.setdefault(
            "progress",
            {
                "phase": "Starting",
                "percent": None,
                "started_at": job.get("started_at", now()),
                "phases": {},
            },
        )
        phases = progress.setdefault("phases", {})

        def start_phase(name: str) -> None:
            current = progress.get("phase")
            if current and current != name and current in phases:
                phases[current]["seconds"] = round(now() - phases[current]["started_at"], 2)
            progress["phase"] = name
            progress["percent"] = None
            phases.setdefault(name, {"started_at": now(), "seconds": None})

        if "Converting audio" in line:
            start_phase("Conversion")
        elif "Running WhisperX" in line:
            start_phase("Startup/import/model")
        elif "Performing voice activity detection" in line:
            start_phase("Silero VAD")
        elif "Performing transcription" in line:
            start_phase("Transcription")
        elif "Performing alignment" in line:
            start_phase("Alignment")
        elif "Writing outputs" in line:
            start_phase("Output/postprocess")
        elif line == "Completed":
            start_phase("Completed")
        elif line.startswith("Progress:"):
            match = re.search(r"([0-9.]+)%", line)
            if match:
                progress["percent"] = float(match.group(1))


def update_status(item_id: str, status: str, error: str | None = None) -> None:
    meta_path = metadata_path(item_id)
    meta = read_json(meta_path, {})
    meta["status"] = status
    meta["updated_at"] = now()
    if error:
        meta["error"] = error
    if status == "completed":
        meta["completed_at"] = now()
    write_json(meta_path, meta)
    with jobs_lock:
        job = jobs.setdefault(item_id, {"log_tail": []})
        job["status"] = status
        if error:
            job["error"] = error


def keep_raw_transcript(base_dir: Path) -> None:
    paths = transcript_paths(base_dir)
    shutil.copy2(paths["json"], paths["raw"])


def cleanup_processed_files(base_dir: Path) -> None:
    for path in [
        base_dir / "audio.16k.wav",
        base_dir / "audio.16k.json",
        base_dir / "audio.16k.flush.json",
        base_dir / "audio.16k.words.tsv",
        base_dir / "audio.16k.txt",
        base_dir / "audio.16k.srt",
        base_dir / "audio.16k.vtt",
        base_dir / "audio.16k.tsv",
    ]:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def transcript_plain_text(data: dict) -> str:
    words = [str(word.get("word", "")).strip() for word in data.get("word_segments", [])]
    text = " ".join(word for word in words if word)
    if text:
        return text
    return " ".join(str(segment.get("text", "")).strip() for segment in data.get("segments", []))


def transcribe_item(item_id: str) -> None:
    base_dir = item_dir(item_id)
    meta_path = metadata_path(item_id)
    meta = read_json(meta_path, {})
    source = base_dir / meta["stored_filename"]
    wav = base_dir / "audio.16k.wav"
    started = now()

    try:
        with jobs_lock:
            jobs[item_id] = {
                "status": "processing",
                "started_at": started,
                "log_tail": [],
                "progress": {
                    "phase": "Starting",
                    "percent": None,
                    "started_at": started,
                    "phases": {"Starting": {"started_at": started, "seconds": None}},
                },
            }
        update_status(item_id, "processing")
        append_job_log(item_id, "Converting audio to 16 kHz mono WAV")
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(source),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(wav),
            ],
            check=True,
        )

        meta = read_json(meta_path, {})
        meta["duration_seconds"] = get_duration_seconds(source) or get_duration_seconds(wav)
        write_json(meta_path, meta)

        append_job_log(item_id, f"Running WhisperX model {MODEL_NAME}")
        cmd = [
            str(WHISPERX_BIN),
            str(wav),
            "--model",
            MODEL_NAME,
            "--language",
            "en",
            "--device",
            "cpu",
            "--compute_type",
            "int8",
            "--batch_size",
            "4",
            "--threads",
            "8",
            "--vad_method",
            "silero",
            "--print_progress",
            "True",
            "--highlight_words",
            "True",
            "--output_format",
            "all",
            "--output_dir",
            str(base_dir),
        ]
        process = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert process.stdout is not None
        for line in process.stdout:
            append_job_log(item_id, line)
        return_code = process.wait()
        if return_code != 0:
            raise RuntimeError(f"WhisperX exited with code {return_code}")

        append_job_log(item_id, "Writing outputs")
        keep_raw_transcript(base_dir)
        cleanup_processed_files(base_dir)
        meta = read_json(meta_path, {})
        meta["processing_seconds"] = round(now() - started, 2)
        write_json(meta_path, meta)
        update_status(item_id, "completed")
        append_job_log(item_id, "Completed")
    except Exception as exc:
        update_status(item_id, "error", str(exc))
        append_job_log(item_id, f"Error: {exc}")


def create_item_from_upload(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix not in {".m4a", ".mp3"}:
        raise ValueError("Only .m4a and .mp3 uploads are accepted.")

    base_slug = slugify(filename)
    item_id = f"{int(now())}-{base_slug}"
    base_dir = item_dir(item_id)
    base_dir.mkdir(parents=True, exist_ok=False)
    stored_name = f"original{suffix}"
    source = base_dir / stored_name
    source.write_bytes(data)

    write_json(
        metadata_path(item_id),
        {
            "id": item_id,
            "title": Path(filename).stem,
            "original_filename": filename,
            "stored_filename": stored_name,
            "model": MODEL_NAME,
            "status": "queued",
            "created_at": now(),
            "session_date": date_string(),
        },
    )
    with jobs_lock:
        jobs[item_id] = {"status": "queued", "log_tail": ["Queued"]}
    threading.Thread(target=transcribe_item, args=(item_id,), daemon=True).start()
    return item_id


def resume_incomplete_jobs() -> None:
    for item_id in all_item_ids():
        meta_path = metadata_path(item_id)
        meta = read_json(meta_path, {})
        if not meta.get("session_date"):
            meta["session_date"] = date_string(meta.get("created_at"))
            write_json(meta_path, meta)
        if meta.get("status") == "completed":
            cleanup_processed_files(item_dir(item_id))
            continue
        if meta.get("status") not in {"queued", "processing"}:
            continue
        if transcript_paths(item_dir(item_id))["raw"].exists():
            cleanup_processed_files(item_dir(item_id))
            update_status(item_id, "completed")
            continue
        with jobs_lock:
            jobs[item_id] = {"status": "queued", "log_tail": ["Resumed after server restart"]}
        threading.Thread(target=transcribe_item, args=(item_id,), daemon=True).start()


def search_items(query: str) -> list[dict]:
    terms = [term.lower() for term in query.split() if term.strip()]
    if not terms:
        return []
    results = []
    for item_id in all_item_ids():
        meta = public_item(item_id)
        if meta.get("status") != "completed":
            continue
        raw = transcript_paths(item_dir(item_id))["raw"]
        data = read_json(raw, {})
        body = transcript_plain_text(data)
        haystack = f"{meta.get('title', '')}\n{body}".lower()
        if not all(term in haystack for term in terms):
            continue
        first = min((haystack.find(term) for term in terms if haystack.find(term) >= 0), default=0)
        start = max(0, first - 80)
        end = min(len(body), first + 180)
        snippet = " ".join(body[start:end].split())
        start_time = None
        for word in data.get("word_segments", []):
            text = word.get("word", "").lower()
            if any(term in text for term in terms):
                start_time = word.get("start")
                break
        results.append(
            {
                "id": item_id,
                "title": meta.get("title", item_id),
                "snippet": snippet,
                "start": start_time,
            }
        )
    return results


class Handler(BaseHTTPRequestHandler):
    server_version = "AudioTranscriptApp/0.1"

    def log_message(self, fmt: str, *args) -> None:
        print(f"{self.address_string()} - {fmt % args}")

    def send_json(self, data, status=HTTPStatus.OK) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def send_file(self, path: Path, head_only: bool = False) -> None:
        if not path.exists() or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        size = path.stat().st_size
        range_header = self.headers.get("Range")
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        start = 0
        end = size - 1
        status = HTTPStatus.OK

        if range_header and range_header.startswith("bytes="):
            match = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if match:
                if match.group(1):
                    start = int(match.group(1))
                if match.group(2):
                    end = int(match.group(2))
                end = min(end, size - 1)
                status = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if path == APP_HTML or path.suffix in {".json", ".html"}:
            self.send_header("Cache-Control", "no-store")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()

        if not head_only:
            try:
                with path.open("rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining:
                        chunk = f.read(min(1024 * 256, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        if path in {"/", "/index.html"}:
            self.send_file(APP_HTML, head_only=True)
        elif path.startswith("/media/"):
            parts = path.removeprefix("/media/").split("/", 1)
            if len(parts) != 2:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            item_id, filename = parts
            base = item_dir(item_id).resolve()
            target = (base / filename).resolve()
            if not str(target).startswith(str(base)):
                self.send_error(HTTPStatus.FORBIDDEN)
            else:
                self.send_file(target, head_only=True)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)

        if path in {"/", "/index.html"}:
            self.send_file(APP_HTML)
        elif path == "/api/server-info":
            lan_ip = current_lan_ip()
            self.send_json(
                {
                    "host": HOST,
                    "port": PORT,
                    "lan_ip": lan_ip,
                    "phone_url": f"http://{lan_ip}:{PORT}/",
                }
            )
        elif path == "/api/items":
            items = [public_item(item_id) for item_id in all_item_ids()]
            items.sort(key=lambda item: (item.get("session_date", ""), item.get("created_at", 0), item.get("id", "")), reverse=True)
            self.send_json({"items": items})
        elif path.startswith("/api/items/"):
            item_id = path.removeprefix("/api/items/").strip("/")
            if item_id not in all_item_ids():
                self.send_error(HTTPStatus.NOT_FOUND)
            else:
                self.send_json(public_item(item_id))
        elif path.startswith("/api/transcripts/") and path.endswith("/flush"):
            item_id = path.removeprefix("/api/transcripts/").removesuffix("/flush").strip("/")
            self.send_file(transcript_paths(item_dir(item_id))["raw"])
        elif path.startswith("/api/transcripts/") and path.endswith("/raw"):
            item_id = path.removeprefix("/api/transcripts/").removesuffix("/raw").strip("/")
            self.send_file(transcript_paths(item_dir(item_id))["raw"])
        elif path == "/api/search":
            self.send_json({"results": search_items(query.get("q", [""])[0])})
        elif path.startswith("/media/"):
            parts = path.removeprefix("/media/").split("/", 1)
            if len(parts) != 2:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            item_id, filename = parts
            base = item_dir(item_id).resolve()
            target = (base / filename).resolve()
            if not str(target).startswith(str(base)):
                self.send_error(HTTPStatus.FORBIDDEN)
            else:
                self.send_file(target)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/upload":
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        content_type = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        message = BytesParser(policy=default).parsebytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body
        )

        upload = None
        for part in message.iter_parts():
            filename = part.get_filename()
            if filename:
                upload = (filename, part.get_payload(decode=True))
                break

        if not upload:
            self.send_json({"error": "No file uploaded."}, HTTPStatus.BAD_REQUEST)
            return

        try:
            item_id = create_item_from_upload(*upload)
            self.send_json({"id": item_id, "item": public_item(item_id)}, HTTPStatus.CREATED)
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def do_PATCH(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        if not path.startswith("/api/items/"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        item_id = path.removeprefix("/api/items/").strip("/")
        length = int(self.headers.get("Content-Length", "0"))
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
            title = str(data["title"]) if "title" in data else None
            session_date = str(data["session_date"]) if "session_date" in data else None
            self.send_json({"item": update_item_metadata(item_id, title, session_date)})
        except FileNotFoundError:
            self.send_json({"error": "audio not found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        if not path.startswith("/api/items/"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        item_id = path.removeprefix("/api/items/").strip("/")
        try:
            target = trash_item(item_id)
            self.send_json({"ok": True, "trashed_to": str(target)})
        except FileNotFoundError:
            self.send_json({"error": "audio not found"}, HTTPStatus.NOT_FOUND)
        except RuntimeError as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)


def main() -> None:
    LIBRARY.mkdir(parents=True, exist_ok=True)
    resume_incomplete_jobs()
    if not WHISPERX_BIN.exists():
        raise SystemExit(f"WhisperX not found: {WHISPERX_BIN}")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Serving on http://{HOST}:{PORT}")
    print(f"Phone URL: http://{current_lan_ip()}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
