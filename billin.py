from __future__ import annotations

import json
import os
import re
import secrets
import socket
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from flask import Flask, jsonify, redirect, render_template, request, url_for
from livereload import Server

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("BILLIN_DB_PATH", str(BASE_DIR / "billin.sqlite3")))
PUBLIC_BASE_URL = os.environ.get("BILLIN_PUBLIC_BASE_URL", "").rstrip("/")

MEMBER_COLORS = (
    "#2196F3",
    "#A800B7",
    "#5EA500",
    "#F59E0B",
    "#EF4444",
    "#14B8A6",
    "#8B5CF6",
    "#EC4899",
)

app = Flask(__name__)
app.debug = os.environ.get("FLASK_DEBUG", "1") == "1"


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = _connect()
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS groups (
                token TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                revision INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    finally:
        connection.close()


init_db()


def _load_group(token: str) -> dict | None:
    if not token:
        return None

    connection = _connect()
    try:
        row = connection.execute(
            "SELECT data FROM groups WHERE token = ?", (token,)
        ).fetchone()
        return json.loads(row["data"]) if row else None
    finally:
        connection.close()


def _insert_group(data: dict) -> None:
    connection = _connect()
    try:
        connection.execute(
            """
            INSERT INTO groups (token, data, revision, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                data["token"],
                json.dumps(data, ensure_ascii=False),
                data["revision"],
                data["created_at"],
                data["updated_at"],
            ),
        )
    finally:
        connection.close()


def _mutate_group(token: str, mutator):
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT data, revision FROM groups WHERE token = ?", (token,)
        ).fetchone()
        if row is None:
            connection.execute("ROLLBACK")
            return None

        data = json.loads(row["data"])
        _prune_portions(data)
        result = mutator(data)
        revision = int(row["revision"]) + 1
        data["revision"] = revision
        data["updated_at"] = _now()

        connection.execute(
            """
            UPDATE groups
            SET data = ?, revision = ?, updated_at = ?
            WHERE token = ?
            """,
            (
                json.dumps(data, ensure_ascii=False),
                revision,
                data["updated_at"],
                token,
            ),
        )
        connection.execute("COMMIT")
        return data, result
    except Exception:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def _lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return None


def _public_base_url() -> str:
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL

    parsed = urlparse(request.host_url)
    host = parsed.hostname or ""
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "10.0.2.2"}:
        lan_ip = _lan_ip()
        if lan_ip:
            port = f":{parsed.port}" if parsed.port else ""
            return f"http://{lan_ip}{port}"

    return request.host_url.rstrip("/")


def _join_url(token: str) -> str:
    return f"{_public_base_url()}/join/{token}"


def _group_payload(data: dict) -> dict:
    group = json.loads(json.dumps(data, ensure_ascii=False))
    group.setdefault("status", "active")
    _prune_portions(group)
    group["join_url"] = _join_url(data["token"])
    return group


def _clean_name(value) -> str:
    name = re.sub(r"\s+", " ", str(value or "").strip())
    if not name:
        raise ApiError(400, "Nama tidak boleh kosong.")
    if len(name) > 40:
        raise ApiError(400, "Nama maksimal 40 karakter.")
    return name


def _clean_avatar_url(value) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url or len(url) > 2048:
        return None
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return None


def _to_number(value, default=0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return int(number) if number.is_integer() else number


def _to_int(value, default=0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _prune_portions(data: dict) -> None:
    """Drop portion entries that no longer match members or assignments."""
    items = data.get("receipt", {}).get("items", [])
    members = {member.get("id") for member in data.get("members", [])}
    assignments = data.get("assignments", {})
    raw = data.get("portions")

    if not isinstance(raw, dict):
        data["portions"] = {}
        return

    pruned: dict[str, dict[str, float | int]] = {}
    for key, value in raw.items():
        try:
            index = int(key)
        except (TypeError, ValueError):
            continue
        if index < 0 or index >= len(items) or not isinstance(value, dict):
            continue

        assigned = {str(member_id) for member_id in assignments.get(str(index), [])}
        portions = {}
        for member_id, units in value.items():
            member_id = str(member_id)
            if member_id not in members or member_id not in assigned:
                continue
            unit_count = _to_number(units, 0)
            if unit_count > 0:
                portions[member_id] = unit_count

        if portions:
            pruned[str(index)] = portions

    data["portions"] = pruned


def _normalize_receipt(raw) -> dict:
    if not isinstance(raw, dict):
        raise ApiError(400, "Data struk tidak valid.")

    raw_items = raw.get("items")
    if not isinstance(raw_items, list):
        raw_items = []

    items = []
    for position, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        qty = _to_number(item.get("qty", 1), 1)
        price = _to_int(item.get("price"), 0)
        total = _to_int(item.get("total"), round(qty * price))
        items.append(
            {
                "id": _to_int(item.get("id"), position + 1),
                "name": str(item.get("name") or "").strip(),
                "qty": qty,
                "price": price,
                "total": total,
            }
        )

    subtotal = _to_number(
        raw.get("subtotal"), sum(item["total"] for item in items)
    )
    tax = _to_int(raw.get("tax"), 0)
    service_charge = _to_int(raw.get("service_charge"), 0)
    discounts = _to_int(raw.get("discounts"), 0)
    grand_total = _to_int(
        raw.get("grand_total"),
        round(subtotal + tax + service_charge - discounts),
    )

    return {
        "merchant_name": str(raw.get("merchant_name") or "").strip()
        or "Tagihan Tanpa Nama",
        "date": str(raw.get("date") or "").strip(),
        "items": items,
        "subtotal": subtotal,
        "tax": tax,
        "service_charge": service_charge,
        "discounts": discounts,
        "grand_total": grand_total,
    }


def _extract_token(value) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ApiError(400, "Masukkan link undangan terlebih dahulu.")

    if re.fullmatch(r"[A-Za-z0-9_-]{4,64}", raw):
        return raw

    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    query = parse_qs(parsed.query)
    for key in ("token", "group", "g"):
        if key in query and query[key]:
            token = query[key][0].strip()
            if token:
                return token

    segments = [segment for segment in parsed.path.split("/") if segment]
    if not segments:
        raise ApiError(404, "Link undangan tidak valid atau tagihan tidak ditemukan.")
    return segments[-1]


def _find_member(data: dict, member_id: str) -> dict | None:
    return next(
        (member for member in data.get("members", []) if member["id"] == member_id),
        None,
    )


def _ensure_active(data: dict) -> None:
    if data.get("status") == "closed":
        raise ApiError(
            409,
            "Sesi split bill telah dihentikan dan disimpan oleh host.",
        )


def _next_color_index(members: list[dict]) -> int:
    used = {int(member.get("color_index", 0)) for member in members}
    for index in range(len(MEMBER_COLORS)):
        if index not in used:
            return index
    return len(members) % len(MEMBER_COLORS)


def _new_member(
    name: str,
    role: str,
    color_index: int,
    avatar_url: str | None = None,
) -> dict:
    member = {
        "id": f"m_{secrets.token_hex(5)}",
        "name": name,
        "role": role,
        "color_index": color_index,
    }
    if avatar_url:
        member["avatar_url"] = avatar_url
    return member


@app.errorhandler(ApiError)
def _handle_api_error(error: ApiError):
    return jsonify({"error": {"message": error.message}}), error.status


@app.after_request
def _add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = os.environ.get(
        "BILLIN_CORS_ORIGIN", "*"
    )
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = (
        "GET, POST, PUT, DELETE, OPTIONS"
    )
    return response


@app.route("/")
def index():
    return redirect(url_for("join"))


@app.route("/join")
@app.route("/join/<token>")
def join(token=None):
    return render_template("join.html", initial_token=token or "")


@app.route("/split/<token>")
def split(token: str):
    data = _load_group(token)
    if data is None:
        return redirect(url_for("join", token=token))
    return render_template(
        "index.html",
        token=token,
        initial_group=_group_payload(data),
    )


@app.route("/api/groups", methods=["POST"])
def create_group():
    payload = request.get_json(silent=True) or {}
    receipt = _normalize_receipt(payload.get("receipt"))
    host_name = _clean_name(payload.get("host_name") or "Host")
    host_avatar_url = _clean_avatar_url(payload.get("host_avatar_url"))

    group = None
    for _ in range(12):
        token = secrets.token_urlsafe(6)
        now = _now()
        host = _new_member(host_name, "host", 0, avatar_url=host_avatar_url)
        candidate = {
            "token": token,
            "revision": 1,
            "status": "active",
            "closed_at": None,
            "created_at": now,
            "updated_at": now,
            "receipt": receipt,
            "members": [host],
            "assignments": {},
            "portions": {},
        }
        try:
            _insert_group(candidate)
            group = candidate
            break
        except sqlite3.IntegrityError:
            continue

    if group is None:
        raise ApiError(500, "Gagal membuat tagihan. Coba lagi.")

    return (
        jsonify(
            {
                "group": _group_payload(group),
                "member_id": group["members"][0]["id"],
            }
        ),
        201,
    )


@app.route("/api/groups/resolve", methods=["GET"])
def resolve_group():
    token = _extract_token(request.args.get("link"))
    data = _load_group(token)
    if data is None:
        raise ApiError(
            404,
            "Tagihan tidak ditemukan. Periksa kembali link undangan.",
        )
    return jsonify({"group": _group_payload(data)})


@app.route("/api/groups/<token>", methods=["GET"])
def get_group(token: str):
    data = _load_group(token)
    if data is None:
        raise ApiError(404, "Tagihan tidak ditemukan.")
    return jsonify({"group": _group_payload(data)})


@app.route("/api/groups/<token>/members", methods=["POST"])
def add_member(token: str):
    payload = request.get_json(silent=True) or {}
    name = _clean_name(payload.get("name"))
    avatar_url = _clean_avatar_url(payload.get("avatar_url"))

    def mutate(data: dict) -> dict:
        _ensure_active(data)
        member = _new_member(
            name,
            "member",
            _next_color_index(data.get("members", [])),
            avatar_url=avatar_url,
        )
        data.setdefault("members", []).append(member)
        return member

    result = _mutate_group(token, mutate)
    if result is None:
        raise ApiError(404, "Tagihan tidak ditemukan.")

    data, member = result
    return (
        jsonify({"group": _group_payload(data), "member_id": member["id"]}),
        201,
    )


@app.route("/api/groups/<token>/members/<member_id>", methods=["DELETE"])
def remove_member(token: str, member_id: str):
    def mutate(data: dict) -> None:
        _ensure_active(data)
        member = _find_member(data, member_id)
        if member is None:
            raise ApiError(404, "Anggota tidak ditemukan.")
        if member.get("role") == "host":
            raise ApiError(400, "Pembuat tagihan tidak dapat dihapus.")

        data["members"].remove(member)

        changed_indexes = set()
        for key in list(data.get("assignments", {}).keys()):
            if member_id in data["assignments"][key]:
                changed_indexes.add(key)
            remaining = [
                assigned
                for assigned in data["assignments"][key]
                if assigned != member_id
            ]
            if remaining:
                data["assignments"][key] = remaining
            else:
                del data["assignments"][key]

        portions = data.setdefault("portions", {})
        for key in changed_indexes:
            portions.pop(key, None)

    result = _mutate_group(token, mutate)
    if result is None:
        raise ApiError(404, "Tagihan tidak ditemukan.")

    data, _ = result
    return jsonify({"group": _group_payload(data)})


@app.route(
    "/api/groups/<token>/members/<member_id>/assignments",
    methods=["PUT"],
)
def update_assignments(token: str, member_id: str):
    payload = request.get_json(silent=True) or {}
    raw_indexes = payload.get("item_indexes")
    if not isinstance(raw_indexes, list):
        raise ApiError(400, "Daftar item yang dipilih tidak valid.")

    indexes = set()
    for value in raw_indexes:
        try:
            indexes.add(int(value))
        except (TypeError, ValueError):
            raise ApiError(400, "Daftar item yang dipilih tidak valid.")

    def mutate(data: dict) -> None:
        _ensure_active(data)
        member = _find_member(data, member_id)
        if member is None:
            raise ApiError(404, "Anggota tidak ditemukan.")

        item_count = len(data.get("receipt", {}).get("items", []))
        for value in indexes:
            if value < 0 or value >= item_count:
                raise ApiError(400, "Item yang dipilih tidak valid.")

        assignments = data.setdefault("assignments", {})
        portions = data.setdefault("portions", {})
        previously_selected = {
            int(key)
            for key, assigned in assignments.items()
            if member_id in assigned
        }

        for key in list(assignments.keys()):
            remaining = [
                assigned
                for assigned in assignments[key]
                if assigned != member_id
            ]
            if remaining:
                assignments[key] = remaining
            else:
                del assignments[key]

        for value in sorted(indexes):
            key = str(value)
            assigned = assignments.setdefault(key, [])
            if member_id not in assigned:
                assigned.append(member_id)

        # Custom portions are only valid for the member set they were entered
        # for, so reset the split whenever someone joins or leaves an item.
        changed = previously_selected.symmetric_difference(indexes)
        for value in changed:
            portions.pop(str(value), None)

    result = _mutate_group(token, mutate)
    if result is None:
        raise ApiError(404, "Tagihan tidak ditemukan.")

    data, _ = result
    return jsonify({"group": _group_payload(data)})


@app.route("/api/groups/<token>/items/<int:index>/portions", methods=["PUT"])
def update_portions(token: str, index: int):
    payload = request.get_json(silent=True) or {}
    raw_portions = payload.get("portions")
    if not isinstance(raw_portions, dict) or not raw_portions:
        raise ApiError(400, "Porsi tidak valid.")

    def mutate(data: dict) -> None:
        _ensure_active(data)
        items = data.get("receipt", {}).get("items", [])
        if index < 0 or index >= len(items):
            raise ApiError(400, "Item tidak ditemukan.")

        item = items[index]
        qty = _to_number(item.get("qty", 1), 1)
        if qty <= 0:
            raise ApiError(400, "Jumlah item tidak valid.")

        assigned = [
            str(member_id)
            for member_id in data.get("assignments", {}).get(str(index), [])
        ]
        if len(assigned) < 2:
            raise ApiError(400, "Porsi hanya dapat diatur untuk item bersama.")

        portions = {}
        for member_id, units in raw_portions.items():
            member_id = str(member_id)
            if member_id not in assigned:
                raise ApiError(409, "Anggota item sudah berubah. Muat ulang.")
            unit_count = _to_number(units, 0)
            if unit_count <= 0:
                raise ApiError(400, "Porsi setiap anggota harus lebih dari 0.")
            portions[member_id] = unit_count

        if set(portions.keys()) != set(assigned):
            raise ApiError(409, "Anggota item sudah berubah. Muat ulang.")

        total = sum(portions.values())
        if abs(total - qty) > 0.05:
            raise ApiError(
                400,
                f"Total porsi harus {qty}, sekarang {_to_number(total)}.",
            )

        data.setdefault("portions", {})[str(index)] = portions

    result = _mutate_group(token, mutate)
    if result is None:
        raise ApiError(404, "Tagihan tidak ditemukan.")

    data, _ = result
    return jsonify({"group": _group_payload(data)})


@app.route("/api/groups/<token>/receipt", methods=["PUT"])
def update_receipt(token: str):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}

    member_id = str(payload.get("member_id") or "").strip()
    raw_receipt = payload.get("receipt")

    def mutate(data: dict) -> None:
        _ensure_active(data)
        member = _find_member(data, member_id) if member_id else None
        if member is None or member.get("role") != "host":
            raise ApiError(403, "Hanya host yang dapat mengubah struk.")

        if not isinstance(raw_receipt, dict) or not isinstance(
            raw_receipt.get("items"), list
        ):
            raise ApiError(400, "Data struk tidak valid.")

        receipt = _normalize_receipt(raw_receipt)

        old_items = data.get("receipt", {}).get("items", [])
        old_assignments = data.get("assignments", {})
        old_portions = data.get("portions", {})
        id_to_assignees: dict[int, list[str]] = {}
        id_to_portions: dict[int, tuple[float | int, dict[str, float | int]]] = {}
        for old_index, old_item in enumerate(old_items):
            if not isinstance(old_item, dict):
                continue
            item_id = old_item.get("id")
            if item_id is None:
                continue
            assignees = old_assignments.get(str(old_index))
            if assignees:
                id_to_assignees[item_id] = list(assignees)
            item_portions = old_portions.get(str(old_index))
            if item_portions:
                qty = _to_number(old_item.get("qty", 1), 1)
                id_to_portions[item_id] = (qty, dict(item_portions))

        new_assignments: dict[str, list[str]] = {}
        new_portions: dict[str, dict[str, float | int]] = {}
        for new_index, new_item in enumerate(receipt["items"]):
            item_id = new_item["id"]
            assignees = id_to_assignees.get(item_id)
            if assignees:
                new_assignments[str(new_index)] = list(assignees)
            stored = id_to_portions.get(item_id)
            if stored and assignees:
                old_qty, stored_portions = stored
                if abs(old_qty - new_item["qty"]) <= 0.001:
                    new_portions[str(new_index)] = dict(stored_portions)

        data["receipt"] = receipt
        data["assignments"] = new_assignments
        data["portions"] = new_portions

    result = _mutate_group(token, mutate)
    if result is None:
        raise ApiError(404, "Tagihan tidak ditemukan.")

    data, _ = result
    return jsonify({"group": _group_payload(data)})


@app.route("/api/groups/<token>/close", methods=["POST"])
def close_group(token: str):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    member_id = str(payload.get("member_id") or "").strip()

    def mutate(data: dict) -> None:
        member = _find_member(data, member_id) if member_id else None
        if member is None or member.get("role") != "host":
            raise ApiError(403, "Hanya host yang dapat menghentikan sesi.")
        if data.get("status") != "closed":
            data["status"] = "closed"
            data["closed_at"] = _now()

    result = _mutate_group(token, mutate)
    if result is None:
        raise ApiError(404, "Tagihan tidak ditemukan.")

    data, _ = result
    return jsonify({"group": _group_payload(data)})


if __name__ == "__main__":
    server = Server(app.wsgi_app)
    server.watch("templates/*")
    server.watch("static/css/*")
    server.serve(
        host=os.environ.get("BILLIN_HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "5000")),
    )
