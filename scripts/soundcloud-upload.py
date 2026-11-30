#!/usr/bin/env python3
"""
Sube un single de bakaluti FM a SoundCloud desde su carpeta de artefactos.

    python3 scripts/soundcloud-upload.py ~/Downloads/bakaluti-singles/<slug> [--private] [--dry-run]

La carpeta debe contener el WAV, la portada PNG y el texto
`bakaluti-<slug>-soundcloud.txt` (título, slug, artista, género, etiquetas,
descripción y licencia), tal y como los genera el proceso de singles.

Requisitos (una sola vez):
  1. Una cuenta de SoundCloud con Artist Pro: desde 2025 es obligatoria para
     registrar aplicaciones de la API (developers.soundcloud.com/docs/api/register-app).
  2. Registrar la app en https://soundcloud.com/you/apps con la URI de
     redirección exactamente  http://localhost:8766/callback
  3. Guardar el client id y el secreto en ~/.config/bakaluti/soundcloud.json:
       {"client_id": "...", "client_secret": "..."}
     (el script añade ahí los tokens; el fichero es tuyo, no va al repo).

La primera ejecución abre el navegador para autorizar (OAuth 2.1 con PKCE) y
guarda el token; las siguientes lo renuevan solas. Solo usa la biblioteca
estándar de Python 3.

Lo que fija el script, siguiendo el runbook: público (salvo --private),
descargable, comentable, incrustable por cualquiera, estadísticas privadas,
sello "bakaluti FM", fecha de lanzamiento la de hoy.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import http.server
import json
import mimetypes
import os
import re
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from pathlib import Path

API = "https://api.soundcloud.com"
AUTHORIZE_URL = "https://secure.soundcloud.com/authorize"
TOKEN_URL = "https://secure.soundcloud.com/oauth/token"
REDIRECT_PORT = 8766
REDIRECT_URI = f"http://localhost:{REDIRECT_PORT}/callback"
CONFIG_PATH = Path(os.environ.get("BAKALUTI_SC_CONFIG", "~/.config/bakaluti/soundcloud.json")).expanduser()
LABEL = "bakaluti FM"

LICENSES = {
    "BY-NC-ND": "cc-by-nc-nd",
    "BY-NC-SA": "cc-by-nc-sa",
    "BY-NC": "cc-by-nc",
    "BY-ND": "cc-by-nd",
    "BY-SA": "cc-by-sa",
    "BY": "cc-by",
}


# ------------------------------------------------------------------ parsing


class Single:
    def __init__(self, folder: Path):
        self.folder = folder
        texts = sorted(folder.glob("*-soundcloud.txt"))
        wavs = sorted(p for p in folder.iterdir() if p.suffix.lower() in (".wav", ".flac", ".aiff", ".mp3"))
        arts = sorted(p for p in folder.iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg"))
        if len(texts) != 1 or len(wavs) != 1:
            raise SystemExit(f"esperaba un *-soundcloud.txt y un audio en {folder}: {len(texts)} textos, {len(wavs)} audios")
        self.text = texts[0]
        self.audio = wavs[0]
        self.artwork = arts[0] if arts else None
        self.fields = parse_text(self.text.read_text(encoding="utf-8"))
        # older texts have no slug section: the folder is named after it
        self.fields.setdefault("slug", folder.name)

    def form(self, private: bool) -> dict[str, str]:
        f = self.fields
        form = {
            "track[title]": f["title"],
            "track[artist]": f.get("artist", LABEL),
            "track[permalink]": f["slug"],
            "track[sharing]": "private" if private else "public",
            "track[description]": f["description"],
            "track[genre]": f.get("genre", ""),
            "track[tag_list]": f.get("tags", ""),
            "track[license]": f.get("license", "cc-by-sa"),
            "track[downloadable]": "true" if f.get("downloadable", True) else "false",
            "track[streamable]": "true",
            "track[commentable]": "true",
            "track[embeddable_by]": "all",
            "track[reveal_stats]": "false",
            "track[reveal_comments]": "true",
            "track[label_name]": LABEL,
            "track[release_date]": dt.date.today().isoformat(),
        }
        return {k: v for k, v in form.items() if v != ""}


HEADERS = {
    "TÍTULO": "title",
    "ENLACE": "slug",
    "ARTISTA": "artist",
    "GÉNERO": "genre",
    "ETIQUETAS": "tags",
    "DESCRIPCIÓN": "description",
}


def parse_text(raw: str) -> dict:
    """The soundcloud.txt is a list of upper-case headers followed by their
    value; the description runs until the LICENCIA line (or the end)."""
    out: dict = {}
    current: str | None = None
    buf: list[str] = []

    def flush():
        if current:
            value = "\n".join(buf).strip()
            out[current] = value

    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("LICENCIA"):
            flush()
            current = None
            m = re.search(r"\bBY(?:-NC)?(?:-SA|-ND)?\b", stripped)
            out["license"] = LICENSES.get(m.group(0), "cc-by-sa") if m else "cc-by-sa"
            if re.search(r"todos los derechos", stripped, re.I):
                out["license"] = "all-rights-reserved"
            out["downloadable"] = not re.search(r"descargas? (desactivad|no)", stripped, re.I)
            continue
        header = next((k for k in HEADERS if stripped.upper().startswith(k)), None)
        bare = re.sub(r"\(.*?\)", "", stripped).strip()
        if header and bare.upper() == bare and current != "description":
            flush()
            current = HEADERS[header]
            buf = []
            continue
        if current:
            buf.append(line)
    flush()
    for key in ("title", "description"):
        if not out.get(key):
            raise SystemExit(f"falta {key.upper()} en el texto de SoundCloud")
    out.setdefault("license", "cc-by-sa")
    out.setdefault("downloadable", True)
    return out


# ------------------------------------------------------------------- oauth


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(
            f"no existe {CONFIG_PATH}. Crea el fichero con tu client_id y client_secret "
            "(ver la cabecera de este script)."
        )
    cfg = json.loads(CONFIG_PATH.read_text())
    for k in ("client_id", "client_secret"):
        if not cfg.get(k):
            raise SystemExit(f"falta {k} en {CONFIG_PATH}")
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
    os.chmod(CONFIG_PATH, 0o600)


def token_request(data: dict) -> dict:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(TOKEN_URL, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Accept", "application/json; charset=utf-8")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def store_tokens(cfg: dict, tok: dict) -> None:
    cfg["access_token"] = tok["access_token"]
    cfg["refresh_token"] = tok.get("refresh_token", cfg.get("refresh_token"))
    cfg["expires_at"] = dt.datetime.now(dt.UTC).timestamp() + int(tok.get("expires_in", 3600)) - 60
    save_config(cfg)


def authorize(cfg: dict) -> None:
    """Authorization code + PKCE, catching the redirect on localhost."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(
        {
            "client_id": cfg["client_id"],
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    got: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<h1>bakaluti FM</h1><p>Autorizado. Ya puedes cerrar esta pestaña.</p>".encode())

        def log_message(self, *a):
            pass

    print("Abre esta URL para autorizar la app (si no se abre sola):\n  " + url)
    webbrowser.open(url)
    with http.server.HTTPServer(("127.0.0.1", REDIRECT_PORT), Handler) as srv:
        while "code" not in got and "error" not in got:
            srv.handle_request()
    if "error" in got:
        raise SystemExit(f"autorización rechazada: {got.get('error')} {got.get('error_description', '')}")
    if got.get("state") != state:
        raise SystemExit("el state de la redirección no coincide; abortado")
    tok = token_request(
        {
            "grant_type": "authorization_code",
            "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
            "code": got["code"],
        }
    )
    store_tokens(cfg, tok)
    print("Token guardado en", CONFIG_PATH)


def access_token(cfg: dict) -> str:
    now = dt.datetime.now(dt.UTC).timestamp()
    if cfg.get("access_token") and cfg.get("expires_at", 0) > now:
        return cfg["access_token"]
    if cfg.get("refresh_token"):
        try:
            tok = token_request(
                {
                    "grant_type": "refresh_token",
                    "client_id": cfg["client_id"],
                    "client_secret": cfg["client_secret"],
                    "refresh_token": cfg["refresh_token"],
                }
            )
            store_tokens(cfg, tok)
            return cfg["access_token"]
        except urllib.error.HTTPError as e:
            print(f"no se pudo renovar el token ({e.code}); vuelvo a pedir autorización")
    authorize(cfg)
    return cfg["access_token"]


# --------------------------------------------------------------------- api


def api(token: str, method: str, path: str, body: bytes | None = None, content_type: str | None = None) -> dict:
    req = urllib.request.Request(API + path, data=body, method=method)
    req.add_header("Authorization", f"OAuth {token}")
    req.add_header("Accept", "application/json; charset=utf-8")
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=900) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        raise SystemExit(f"SoundCloud respondió {e.code} a {method} {path}:\n{detail[:2000]}")


def multipart(fields: dict[str, str], files: dict[str, Path]) -> tuple[bytes, str]:
    boundary = "----bakaluti" + uuid.uuid4().hex
    out = bytearray()
    for name, value in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n".encode()
        out += value.encode("utf-8") + b"\r\n"
    for name, path in files.items():
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        out += (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{path.name}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n"
        ).encode()
        out += path.read_bytes() + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def check_quota(token: str) -> None:
    me = api(token, "GET", "/me")
    print(f"Cuenta: {me.get('username')} ({me.get('permalink_url')})")
    elig = me.get("upload_eligibility") or {}
    quota = me.get("quota") or {}
    if elig and not elig.get("upload_allowed", True):
        raise SystemExit(f"SoundCloud no permite subir ahora mismo (hasta {elig.get('resume_at')})")
    left = quota.get("upload_seconds_left")
    if left is not None and not quota.get("unlimited_upload_quota"):
        print(f"Cuota restante: {left / 60:.0f} min de audio")
    if elig.get("remaining_uploads") is not None:
        print(f"Subidas restantes: {elig['remaining_uploads']}")


# -------------------------------------------------------------------- main


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    flags = {a for a in argv if a.startswith("--")}
    if len(args) != 1 or "--help" in flags:
        print(__doc__)
        return 2
    single = Single(Path(args[0]).expanduser())
    private = "--private" in flags
    form = single.form(private)
    files = {"track[asset_data]": single.audio}
    if single.artwork:
        files["track[artwork_data]"] = single.artwork

    print(f"Pista:    {form['track[title]']}")
    print(f"Enlace:   soundcloud.com/<tu-cuenta>/{form['track[permalink]']}  ({form['track[sharing]']})")
    print(f"Género:   {form.get('track[genre]', '-')}")
    print(f"Licencia: {form['track[license]']} · descargable {form['track[downloadable]']}")
    print(f"Audio:    {single.audio.name} ({single.audio.stat().st_size / 1e6:.1f} MB)")
    print(f"Portada:  {single.artwork.name if single.artwork else 'ninguna'}")
    print(f"Etiquetas: {form.get('track[tag_list]', '-')}")
    print(f"Descripción: {len(form['track[description]'])} caracteres")
    if "--dry-run" in flags:
        print("\n(--dry-run: no se ha enviado nada)")
        return 0

    cfg = load_config()
    token = access_token(cfg)
    check_quota(token)
    body, ctype = multipart(form, files)
    print(f"Subiendo {len(body) / 1e6:.1f} MB…")
    track = api(token, "POST", "/tracks", body, ctype)
    url = track.get("permalink_url")
    print(f"\nPublicado: {url}")
    if track.get("sharing") == "private" and track.get("secret_uri"):
        print(f"Enlace secreto: {track['secret_uri']}")
    if url:
        link_files = sorted(single.folder.glob("*-enlace.txt"))
        if link_files:
            with link_files[0].open("a", encoding="utf-8") as fh:
                fh.write(f"\nPublicado en SoundCloud el {dt.date.today().isoformat()}:\n{url}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
