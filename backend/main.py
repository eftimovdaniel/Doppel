import json
import os
import socket
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from alerts import arm, check_due, load as load_alerts, remove as remove_alert
from auth import login, public_user, register, reset_password, start_session, user_from_token
from ebay import env, listings_for_name
from models import Piece
from prices import for_name, for_print, for_style, split_open, split_prices
from profile import set_sizes, size_for
from image import from_image

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
PAGES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}

def watch() -> None:
    while True:
        try:
            check_due(listings_for_name)
        except Exception as error:
            print(error)
        threading.Event().wait(60 * 60)

class Handler(BaseHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        super().end_headers()

    def send_json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 8_000_000:
            raise ValueError("too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        data = json.loads(raw.decode())
        if not isinstance(data, dict):
            raise ValueError("body must be an object")
        return data

    def bearer(self) -> str:
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            return header[7:].strip()
        return ""

    def current_user(self):
        user = user_from_token(self.bearer())
        if not user:
            self.send_json(401, {"error": "login"})
        return user

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/alerts":
            user = self.current_user()
            if not user:
                return
            check_due(listings_for_name)
            mine = [asdict(alert) for alert in load_alerts() if alert.user_id == user.id]
            self.send_json(200, {"alerts": mine})
            return
        self.serve_page(path)

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path != "/alerts":
            self.send_json(404, {"error": "not found"})
            return
        user = self.current_user()
        if not user:
            return
        try:
            body = self.read_json()
        except (json.JSONDecodeError, ValueError):
            self.send_json(400, {"error": "bad json"})
            return
        alert_id = str(body.get("id", "")).strip()
        if not alert_id:
            self.send_json(400, {"error": "id"})
            return
        if not remove_alert(user.id, alert_id):
            self.send_json(404, {"error": "no alert"})
            return
        self.send_json(200, {"ok": True})

    def serve_page(self, path: str) -> None:
        root = FRONTEND.resolve()
        rel = "index.html" if path == "/" else path.lstrip("/")
        target = (root / rel).resolve()
        if root not in target.parents or not target.is_file():
            self.send_json(404, {"error": "not found"})
            return
        raw = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", PAGES.get(target.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self.read_json()
        except (json.JSONDecodeError, ValueError):
            self.send_json(400, {"error": "bad json"})
            return
        if path == "/register":
            self.register(body)
        elif path == "/login":
            self.sign_in(body)
        elif path == "/reset":
            self.reset(body)
        elif path == "/profile":
            self.profile(body)
        elif path == "/recognize":
            self.recognize(body)
        elif path == "/similar":
            self.similar(body)
        elif path == "/alerts":
            self.create_alert(body)
        else:
            self.send_json(404, {"error": "not found"})

    def register(self, body: dict) -> None:
        name = str(body.get("name", "")).strip()
        email = str(body.get("email", "")).strip()
        password = str(body.get("password", ""))
        if not name or not email or not password:
            self.send_json(400, {"error": "name, email, password"})
            return
        user = register(name, email, password)
        if user is None:
            self.send_json(409, {"error": "email is taken"})
            return
        self.send_json(200, {"token": start_session(user), "user": public_user(user)})

    def reset(self, body: dict) -> None:
        email = str(body.get("email", "")).strip()
        password = str(body.get("password", ""))
        if not email or not password:
            self.send_json(400, {"error": "email, password"})
            return
        if not reset_password(email, password):
            self.send_json(404, {"error": "no account"})
            return
        self.send_json(200, {"ok": True})

    def sign_in(self, body: dict) -> None:
        user = login(str(body.get("email", "")), str(body.get("password", "")))
        if user is None:
            self.send_json(401, {"error": "login"})
            return
        self.send_json(200, {"token": start_session(user), "user": public_user(user)})

    def profile(self, body: dict) -> None:
        user = self.current_user()
        if not user:
            return
        updated = set_sizes(user.id, str(body.get("clothes_size", "")), str(body.get("shoe_size", "")))
        if updated is None:
            self.send_json(401, {"error": "login"})
            return
        self.send_json(200, {"user": public_user(updated)})

    def recognize(self, body: dict) -> None:
        user = self.current_user()
        if not user:
            return
        image = str(body.get("image", "")).strip()
        if not image:
            self.send_json(400, {"error": "image"})
            return
        try:
            piece, listings, similar, searched = from_image(image)
            size = size_for(user, piece.kind)
            shoes = piece.kind == "shoes"
            if piece.kind == "other" or piece.label == "BAG":
                fresh, used = split_open(listings) if searched else ([], [])
                sim_fresh, sim_used = split_open(similar) if similar else ([], [])
            else:
                fresh, used = split_prices(listings, size, shoes) if searched else ([], [])
                sim_fresh, sim_used = split_prices(similar, size, shoes) if similar else ([], [])
            identical = searched and bool(listings)
        except RuntimeError as error:
            self.send_json(502, {"error": str(error)})
            return
        style_name = (piece.broad or piece.name).split(",")[0].strip()
        self.send_json(200, {"piece": {"name": piece.name, "kind": piece.kind, "label": piece.label},"size": size,"identical": identical,"similar_name": style_name,"heel_mm": piece.heel_mm,"pattern": piece.pattern,"new": [asdict(item) for item in fresh],"used": [asdict(item) for item in used],"similar_items": [asdict(item) for item in sim_fresh + sim_used],})

    def similar(self, body: dict) -> None:
        user = self.current_user()
        if not user:
            return
        kind = body.get("kind")
        name = str(body.get("name", "")).strip()
        if kind not in ("clothes", "shoes", "other") or not name:
            self.send_json(400, {"error": "name, kind"})
            return
        pattern = str(body.get("pattern") or "")
        label = str(body.get("label") or "")
        try:
            heel_mm = int(body.get("heel_mm") or 0)
        except (TypeError, ValueError):
            heel_mm = 0
        size = size_for(user, kind)
        try:
            if kind == "other":
                fresh, used = for_name(name, size, kind)
            else:
                fresh, used = for_print(pattern, size, kind) if pattern and kind != "shoes" else for_style(name, size, kind, label, heel_mm)
        except RuntimeError as error:
            self.send_json(502, {"error": str(error)})
            return
        self.send_json(200, {"name": name, "size": size, "new": [asdict(item) for item in fresh], "used": [asdict(item) for item in used]})

    def create_alert(self, body: dict) -> None:
        user = self.current_user()
        if not user:
            return
        kind = body.get("kind")
        name = str(body.get("name", "")).strip()
        if kind not in ("clothes", "shoes", "other") or not name:
            self.send_json(400, {"error": "name, kind"})
            return
        piece = Piece(name=name, kind=kind, label=str(body.get("label", "")).strip())
        size = size_for(user, piece.kind)
        try:
            fresh, used = for_name(piece.name, size, piece.kind)
        except RuntimeError as error:
            self.send_json(502, {"error": str(error)})
            return
        alert = arm(user.id, piece, size, fresh, used)
        if alert is None:
            self.send_json(400, {"error": "no price"})
            return
        self.send_json(200, asdict(alert))

def main() -> None:
    port = int(env("PORT") or "8787")
    host = env("IP") or env("HOST") or "0.0.0.0"
    if ":" in host:
        ThreadingHTTPServer.address_family = socket.AF_INET6
    threading.Thread(target=watch, daemon=True).start()
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Doppel backend on http://{host}:{port}", flush=True)
    server.serve_forever()

if __name__ == "__main__":
    main()