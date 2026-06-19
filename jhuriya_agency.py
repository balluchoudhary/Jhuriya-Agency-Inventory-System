from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st
from PIL import Image
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

try:
    from pyzbar.pyzbar import decode as zbar_decode
except Exception:  # pragma: no cover - optional dependency
    zbar_decode = None


APP_NAME = "Jhuriya Agency"
APP_TAGLINE = "Inventory, van and report manager"
PRIMARY_COLOR = "#a61e22"
PRIMARY_DARK = "#7f1417"
SURFACE_COLOR = "#fffaf5"
TEXT_DARK = "#241618"
TEXT_MUTED = "#6a4a4d"
SUCCESS_COLOR = "#1d6b4f"
WARNING_COLOR = "#c77700"
INFO_COLOR = "#2357c0"

BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"
DATA_DIR = BASE_DIR / "data"
BACKUP_DIR = BASE_DIR / "backups"
DB_PATH = DATA_DIR / "jhuriya_agency.sqlite3"
LOGO_PATH = ASSETS_DIR / "agency_logo_circle.png"
LOGIN_BACKGROUND_PATH = ASSETS_DIR / "login_bg.jpg"


def ensure_runtime_dirs() -> None:
    for path in (ASSETS_DIR, DATA_DIR, BACKUP_DIR):
        path.mkdir(parents=True, exist_ok=True)


def normalize_text(value: str | None) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def normalize_identifier(value: str | None) -> str:
    return normalize_text(value).casefold()


def format_money(value: float | int) -> str:
    return f"₹{value:,.2f}"


def now_ms() -> int:
    return int(datetime.now().timestamp() * 1000)


def day_bounds_ms(moment: datetime | None = None) -> tuple[int, int]:
    moment = moment or datetime.now()
    start = datetime.combine(moment.date(), time.min)
    end = datetime.combine(moment.date(), time.max)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def format_date_time_ms(value: int) -> str:
    return datetime.fromtimestamp(value / 1000).strftime("%d %b %Y, %I:%M %p")


def format_size(size_ml: int) -> str:
    if size_ml >= 1000 and size_ml % 1000 == 0:
        return f"{size_ml // 1000}L"
    if size_ml > 1000:
        return f"{size_ml / 1000:.2f}".rstrip("0").rstrip(".") + "L"
    return f"{size_ml}ml"


def default_units_per_pack(package_type: str, size_ml: int) -> int:
    pack = normalize_identifier(package_type)
    if pack == "can":
        return 24
    if pack in {"tetra", "tetrapack"}:
        return 24
    if pack == "pet" and size_ml <= 600:
        return 24
    if pack == "pet" and size_ml <= 1250:
        return 12
    if pack == "pet" and size_ml < 20_000:
        return 6
    return 1


def normalize_packet_input(packet_count: int, loose_quantity: int, units_per_pack: int) -> tuple[int, int, int]:
    packet_count = max(0, int(packet_count))
    loose_quantity = max(0, int(loose_quantity))
    units_per_pack = max(1, int(units_per_pack))
    total_units = packet_count * units_per_pack + loose_quantity
    packet_count, loose_quantity = divmod(total_units, units_per_pack)
    return packet_count, loose_quantity, total_units


def format_quantity(packet_count: int, loose_quantity: int, units_per_pack: int, total_units: int | None = None) -> str:
    total_units = packet_count * units_per_pack + loose_quantity if total_units is None else total_units
    parts: list[str] = []
    if packet_count:
        parts.append(f"{packet_count} pkt")
    if loose_quantity:
        parts.append(f"{loose_quantity} pcs")
    return " + ".join(parts) if parts else f"{total_units} pcs"


def format_movement_summary(total_packets: int, total_loose: int, total_units: int) -> str:
    if total_packets and total_loose:
        return f"{total_packets} pkt + {total_loose} pcs"
    if total_packets:
        return f"{total_packets} pkt"
    return f"{total_units} pcs"


def normalize_vehicle_number(value: str | None) -> str:
    return re.sub(r"[\s\-]+", "", normalize_text(value)).upper()


def candidate_barcode_keys(barcode: str) -> list[str]:
    raw = normalize_text(barcode)
    compact = re.sub(r"[\s\-_]+", "", raw)
    digits_only = re.sub(r"\D+", "", raw)
    keys = [raw, compact]
    if digits_only:
        keys.append(digits_only)
    deduped: list[str] = []
    for key in keys:
        if key and key not in deduped:
            deduped.append(key)
    return deduped


def hash_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
    return salt.hex(), dk.hex()


def verify_password(password: str, salt_hex: str, expected_hash_hex: str) -> bool:
    _, computed = hash_password(password, salt_hex)
    return computed == expected_hash_hex


@dataclass(frozen=True)
class ProductSeed:
    brand: str
    variant_name: str
    package_type: str
    size_ml: int
    buy_price: float
    sell_price: float

    @property
    def units_per_pack(self) -> int:
        return default_units_per_pack(self.package_type, self.size_ml)

    @property
    def display_name(self) -> str:
        return f"{self.brand} {self.variant_name} - {self.package_type} {format_size(self.size_ml)}"

    @property
    def buy_price_per_pack(self) -> float:
        return self.buy_price * self.units_per_pack

    @property
    def sell_price_per_pack(self) -> float:
        return self.sell_price * self.units_per_pack


def default_catalog() -> list[ProductSeed]:
    def item(brand: str, variant: str, pack: str, size_ml: int, buy_price: float, sell_price: float) -> ProductSeed:
        return ProductSeed(brand, variant, pack, size_ml, buy_price, sell_price)

    return [
        item("Coca-Cola", "Original", "Can", 180, 12.0, 15.0),
        item("Coca-Cola", "Original", "Can", 300, 18.0, 22.0),
        item("Coca-Cola", "Original", "Can", 330, 20.0, 25.0),
        item("Coca-Cola", "Original", "PET", 250, 16.0, 20.0),
        item("Coca-Cola", "Original", "PET", 300, 18.0, 22.0),
        item("Coca-Cola", "Original", "PET", 400, 24.0, 30.0),
        item("Coca-Cola", "Original", "PET", 600, 28.0, 35.0),
        item("Coca-Cola", "Original", "PET", 750, 34.0, 42.0),
        item("Coca-Cola", "Original", "PET", 1250, 48.0, 58.0),
        item("Coca-Cola", "Original", "PET", 1500, 58.0, 70.0),
        item("Coca-Cola", "Original", "PET", 1750, 64.0, 76.0),
        item("Coca-Cola", "Original", "PET", 2000, 70.0, 85.0),
        item("Coca-Cola", "Original", "PET", 2250, 78.0, 92.0),
        item("Coca-Cola", "Zero Sugar", "Can", 300, 18.0, 22.0),
        item("Coca-Cola", "Zero Sugar", "Can", 330, 20.0, 25.0),
        item("Coca-Cola", "Zero Sugar", "PET", 250, 16.0, 20.0),
        item("Coca-Cola", "Zero Sugar", "PET", 600, 28.0, 35.0),
        item("Sprite", "Classic", "Can", 180, 12.0, 15.0),
        item("Sprite", "Classic", "Can", 300, 18.0, 22.0),
        item("Sprite", "Classic", "Can", 330, 20.0, 25.0),
        item("Sprite", "Classic", "PET", 250, 16.0, 20.0),
        item("Sprite", "Classic", "PET", 300, 18.0, 22.0),
        item("Sprite", "Classic", "PET", 400, 24.0, 30.0),
        item("Sprite", "Classic", "PET", 600, 28.0, 35.0),
        item("Sprite", "Classic", "PET", 750, 34.0, 42.0),
        item("Sprite", "Classic", "PET", 1250, 48.0, 58.0),
        item("Sprite", "Classic", "PET", 1500, 58.0, 70.0),
        item("Sprite", "Classic", "PET", 2000, 70.0, 85.0),
        item("Thums Up", "Classic", "Can", 300, 18.0, 22.0),
        item("Thums Up", "Classic", "PET", 250, 16.0, 20.0),
        item("Thums Up", "Classic", "PET", 750, 34.0, 42.0),
        item("Thums Up", "Classic", "PET", 1750, 64.0, 76.0),
        item("Thums Up", "Classic", "PET", 2000, 70.0, 85.0),
        item("Thums Up", "Classic", "PET", 2250, 78.0, 92.0),
        item("Thums Up", "X Force", "Can", 300, 20.0, 25.0),
        item("Thums Up", "X Force", "PET", 500, 26.0, 32.0),
        item("Limca", "Classic", "Can", 180, 12.0, 15.0),
        item("Limca", "Classic", "Can", 300, 18.0, 22.0),
        item("Limca", "Classic", "PET", 250, 16.0, 20.0),
        item("Limca", "Classic", "PET", 300, 18.0, 22.0),
        item("Limca", "Classic", "PET", 400, 24.0, 30.0),
        item("Limca", "Classic", "PET", 600, 28.0, 35.0),
        item("Limca", "Classic", "PET", 750, 34.0, 42.0),
        item("Limca", "Classic", "PET", 1250, 48.0, 58.0),
        item("Limca", "Classic", "PET", 1500, 58.0, 70.0),
        item("Fanta", "Orange", "Can", 180, 12.0, 15.0),
        item("Fanta", "Orange", "Can", 300, 18.0, 22.0),
        item("Fanta", "Orange", "PET", 250, 16.0, 20.0),
        item("Fanta", "Orange", "PET", 300, 18.0, 22.0),
        item("Fanta", "Orange", "PET", 400, 24.0, 30.0),
        item("Fanta", "Orange", "PET", 600, 28.0, 35.0),
        item("Fanta", "Orange", "PET", 750, 34.0, 42.0),
        item("Fanta", "Orange", "PET", 1250, 48.0, 58.0),
        item("Fanta", "Orange", "PET", 1500, 58.0, 70.0),
        item("Fanta", "Orange", "PET", 2000, 70.0, 85.0),
        item("Fanta", "Apple Delite", "PET", 250, 16.0, 20.0),
        item("Fanta", "Apple Delite", "PET", 600, 28.0, 35.0),
        item("Maaza", "Original", "Tetrapack", 200, 14.0, 18.0),
        item("Maaza", "Original", "PET", 250, 18.0, 22.0),
        item("Maaza", "Original", "PET", 400, 25.0, 30.0),
        item("Maaza", "Original", "PET", 600, 30.0, 36.0),
        item("Maaza", "Original", "PET", 750, 36.0, 44.0),
        item("Maaza", "Original", "PET", 1250, 50.0, 60.0),
        item("Maaza", "Original", "PET", 1500, 60.0, 72.0),
        item("Maaza", "Original", "Can", 240, 16.0, 20.0),
        item("Maaza", "Original", "Can", 300, 18.0, 22.0),
        item("Kinley", "Water", "PET", 500, 8.0, 10.0),
        item("Kinley", "Water", "PET", 1000, 13.0, 16.0),
        item("Kinley", "Water", "PET", 2000, 18.0, 22.0),
        item("Kinley", "Water", "PET", 20000, 70.0, 85.0),
        item("Kinley", "Water", "PET", 25000, 85.0, 100.0),
        item("Kinley", "Soda", "PET", 350, 12.0, 15.0),
        item("Kinley", "Soda", "PET", 500, 14.0, 18.0),
        item("Kinley", "Soda", "PET", 750, 18.0, 22.0),
        item("Kinley", "Soda", "Tetra", 1000, 20.0, 24.0),
        item("Kinley", "Soda", "PET", 1025, 22.0, 28.0),
        item("Kinley", "Soda", "PET", 1500, 28.0, 35.0),
        item("Kinley", "Soda", "PET", 2000, 34.0, 42.0),
    ]


class JhuriyaDatabase:
    def __init__(self, db_path: Path | None = None) -> None:
        ensure_runtime_dirs()
        self.db_path = db_path or DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextlib.contextmanager
    def connect(self):
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def initialize(self) -> None:
        with self.connect() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    full_name TEXT NOT NULL,
                    username TEXT NOT NULL UNIQUE,
                    mobile_number TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    password_salt TEXT NOT NULL,
                    role TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    brand TEXT NOT NULL,
                    variant_name TEXT NOT NULL,
                    package_type TEXT NOT NULL,
                    size_ml INTEGER NOT NULL,
                    display_name TEXT NOT NULL UNIQUE,
                    buy_price REAL NOT NULL DEFAULT 0,
                    sell_price REAL NOT NULL DEFAULT 0,
                    units_per_pack INTEGER NOT NULL DEFAULT 1,
                    buy_price_per_pack REAL NOT NULL DEFAULT 0,
                    sell_price_per_pack REAL NOT NULL DEFAULT 0,
                    barcode_hint TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS barcode_mappings (
                    barcode TEXT PRIMARY KEY,
                    product_id INTEGER NOT NULL,
                    product_display_name TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER NOT NULL,
                    quantity INTEGER NOT NULL,
                    packet_count INTEGER NOT NULL DEFAULT 0,
                    loose_quantity INTEGER NOT NULL DEFAULT 0,
                    movement_type TEXT NOT NULL,
                    buy_price_applied REAL NOT NULL DEFAULT 0,
                    sell_price_applied REAL NOT NULL DEFAULT 0,
                    buy_price_per_pack_applied REAL NOT NULL DEFAULT 0,
                    sell_price_per_pack_applied REAL NOT NULL DEFAULT 0,
                    vehicle_number TEXT,
                    driver_name TEXT,
                    performed_by_user_id INTEGER NOT NULL,
                    performed_by TEXT NOT NULL,
                    performed_by_role TEXT NOT NULL,
                    barcode_value TEXT,
                    note TEXT,
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE RESTRICT,
                    FOREIGN KEY(performed_by_user_id) REFERENCES users(id) ON DELETE RESTRICT
                );

                CREATE TABLE IF NOT EXISTS expenses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vehicle_number TEXT NOT NULL,
                    driver_name TEXT NOT NULL,
                    expense_type TEXT NOT NULL,
                    amount REAL NOT NULL,
                    created_by_user_id INTEGER NOT NULL,
                    created_by TEXT NOT NULL,
                    note TEXT,
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY(created_by_user_id) REFERENCES users(id) ON DELETE RESTRICT
                );

                CREATE INDEX IF NOT EXISTS idx_transactions_created_at ON transactions(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_transactions_user_id ON transactions(performed_by_user_id);
                CREATE INDEX IF NOT EXISTS idx_transactions_vehicle_product ON transactions(vehicle_number, product_id);
                CREATE INDEX IF NOT EXISTS idx_expenses_created_at ON expenses(created_at DESC);
                """
            )
        self.seed_default_products_if_needed()

    def seed_default_products_if_needed(self) -> None:
        with self.connect() as con:
            count = con.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            if count == 0:
                now = now_ms()
                con.executemany(
                    """
                    INSERT INTO products (
                        brand, variant_name, package_type, size_ml, display_name,
                        buy_price, sell_price, units_per_pack,
                        buy_price_per_pack, sell_price_per_pack,
                        barcode_hint, active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            item.brand,
                            item.variant_name,
                            item.package_type,
                            item.size_ml,
                            item.display_name,
                            item.buy_price,
                            item.sell_price,
                            item.units_per_pack,
                            item.buy_price_per_pack,
                            item.sell_price_per_pack,
                            None,
                            1,
                            now,
                            now,
                        )
                        for item in default_catalog()
                    ],
                )
                return
            existing = {row["display_name"] for row in con.execute("SELECT display_name FROM products WHERE active = 1").fetchall()}
            for item in default_catalog():
                if item.display_name not in existing:
                    now = now_ms()
                    con.execute(
                        """
                        INSERT INTO products (
                            brand, variant_name, package_type, size_ml, display_name,
                            buy_price, sell_price, units_per_pack,
                            buy_price_per_pack, sell_price_per_pack,
                            barcode_hint, active, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item.brand,
                            item.variant_name,
                            item.package_type,
                            item.size_ml,
                            item.display_name,
                            item.buy_price,
                            item.sell_price,
                            item.units_per_pack,
                            item.buy_price_per_pack,
                            item.sell_price_per_pack,
                            None,
                            1,
                            now,
                            now,
                        ),
                    )

    def has_users(self) -> bool:
        with self.connect() as con:
            return con.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0

    def create_user(self, full_name: str, username: str, mobile_number: str, password: str, role: str) -> int:
        salt_hex, hash_hex = hash_password(password)
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT INTO users (
                    full_name, username, mobile_number, password_hash, password_salt, role, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalize_text(full_name),
                    normalize_text(username),
                    normalize_text(mobile_number),
                    hash_hex,
                    salt_hex,
                    normalize_text(role),
                    now_ms(),
                ),
            )
            return int(cur.lastrowid)

    def get_users(self) -> list[dict[str, Any]]:
        with self.connect() as con:
            rows = con.execute(
                """
                SELECT id, full_name, username, mobile_number, role, created_at
                FROM users
                ORDER BY created_at DESC, id DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def authenticate(self, identifier: str, password: str) -> dict[str, Any] | None:
        identifier = normalize_text(identifier)
        with self.connect() as con:
            row = con.execute(
                """
                SELECT *
                FROM users
                WHERE username = ? OR mobile_number = ?
                LIMIT 1
                """,
                (identifier, identifier),
            ).fetchone()
        if not row:
            return None
        if not verify_password(password, row["password_salt"], row["password_hash"]):
            return None
        return {
            "id": row["id"],
            "full_name": row["full_name"],
            "username": row["username"],
            "mobile_number": row["mobile_number"],
            "role": row["role"],
            "created_at": row["created_at"],
        }

    def get_products(self, include_inactive: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM products"
        if not include_inactive:
            query += " WHERE active = 1"
        query += " ORDER BY brand, variant_name, size_ml, package_type"
        with self.connect() as con:
            rows = con.execute(query).fetchall()
        return [dict(row) for row in rows]

    def get_product(self, product_id: int) -> dict[str, Any] | None:
        with self.connect() as con:
            row = con.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        return dict(row) if row else None

    def insert_product(self, product: dict[str, Any]) -> int:
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT INTO products (
                    brand, variant_name, package_type, size_ml, display_name,
                    buy_price, sell_price, units_per_pack,
                    buy_price_per_pack, sell_price_per_pack,
                    barcode_hint, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalize_text(product["brand"]),
                    normalize_text(product["variant_name"]),
                    normalize_text(product["package_type"]),
                    int(product["size_ml"]),
                    normalize_text(product["display_name"]),
                    float(product.get("buy_price", 0.0)),
                    float(product.get("sell_price", 0.0)),
                    int(product.get("units_per_pack") or 1),
                    float(product.get("buy_price_per_pack", 0.0)),
                    float(product.get("sell_price_per_pack", 0.0)),
                    normalize_text(product.get("barcode_hint", "")) or None,
                    1 if product.get("active", True) else 0,
                    now_ms(),
                    now_ms(),
                ),
            )
            return int(cur.lastrowid)

    def update_product(self, product_id: int, **fields: Any) -> None:
        allowed = {
            "brand",
            "variant_name",
            "package_type",
            "size_ml",
            "display_name",
            "buy_price",
            "sell_price",
            "units_per_pack",
            "buy_price_per_pack",
            "sell_price_per_pack",
            "barcode_hint",
            "active",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        updates["updated_at"] = now_ms()
        columns = ", ".join(f"{key} = ?" for key in updates)
        values = [updates[key] for key in updates]
        values.append(product_id)
        with self.connect() as con:
            con.execute(f"UPDATE products SET {columns} WHERE id = ?", values)

    def update_product_prices(
        self,
        product_id: int,
        units_per_pack: int,
        buy_price: float,
        sell_price: float,
        buy_price_per_pack: float,
        sell_price_per_pack: float,
    ) -> None:
        self.update_product(
            product_id,
            units_per_pack=int(units_per_pack),
            buy_price=float(buy_price),
            sell_price=float(sell_price),
            buy_price_per_pack=float(buy_price_per_pack),
            sell_price_per_pack=float(sell_price_per_pack),
        )

    def update_product_barcode(self, product_id: int, barcode_hint: str | None) -> None:
        self.update_product(product_id, barcode_hint=normalize_text(barcode_hint or "") or None)

    def map_barcode(self, barcode: str, product_id: int) -> None:
        product = self.get_product(product_id)
        if not product:
            raise ValueError("Product not found")
        now = now_ms()
        with self.connect() as con:
            for key in candidate_barcode_keys(barcode):
                con.execute(
                    """
                    INSERT INTO barcode_mappings (barcode, product_id, product_display_name, created_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(barcode) DO UPDATE SET
                        product_id = excluded.product_id,
                        product_display_name = excluded.product_display_name,
                        created_at = excluded.created_at
                    """,
                    (key, product_id, product["display_name"], now),
                )
            if not product.get("barcode_hint"):
                con.execute("UPDATE products SET barcode_hint = ?, updated_at = ? WHERE id = ?", (normalize_text(barcode), now, product_id))

    def resolve_barcode(self, barcode: str) -> dict[str, Any] | None:
        for key in candidate_barcode_keys(barcode):
            with self.connect() as con:
                row = con.execute(
                    """
                    SELECT p.*
                    FROM barcode_mappings bm
                    INNER JOIN products p ON p.id = bm.product_id
                    WHERE bm.barcode = ?
                    LIMIT 1
                    """,
                    (key,),
                ).fetchone()
            if row:
                return dict(row)
        with self.connect() as con:
            row = con.execute("SELECT * FROM products WHERE barcode_hint = ? LIMIT 1", (normalize_text(barcode),)).fetchone()
        return dict(row) if row else None

    def insert_transaction(self, item: dict[str, Any]) -> int:
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT INTO transactions (
                    product_id, quantity, packet_count, loose_quantity, movement_type,
                    buy_price_applied, sell_price_applied,
                    buy_price_per_pack_applied, sell_price_per_pack_applied,
                    vehicle_number, driver_name,
                    performed_by_user_id, performed_by, performed_by_role,
                    barcode_value, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(item["product_id"]),
                    int(item["quantity"]),
                    int(item.get("packet_count", 0)),
                    int(item.get("loose_quantity", 0)),
                    normalize_text(item["movement_type"]).upper(),
                    float(item.get("buy_price_applied", 0.0)),
                    float(item.get("sell_price_applied", 0.0)),
                    float(item.get("buy_price_per_pack_applied", 0.0)),
                    float(item.get("sell_price_per_pack_applied", 0.0)),
                    normalize_vehicle_number(item.get("vehicle_number", "")) or None,
                    normalize_text(item.get("driver_name", "")) or None,
                    int(item["performed_by_user_id"]),
                    normalize_text(item["performed_by"]),
                    normalize_text(item["performed_by_role"]),
                    normalize_text(item.get("barcode_value", "")) or None,
                    normalize_text(item.get("note", "")) or None,
                    int(item.get("created_at") or now_ms()),
                ),
            )
            return int(cur.lastrowid)

    def insert_expense(self, item: dict[str, Any]) -> int:
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT INTO expenses (
                    vehicle_number, driver_name, expense_type, amount,
                    created_by_user_id, created_by, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalize_vehicle_number(item["vehicle_number"]),
                    normalize_text(item["driver_name"]),
                    normalize_text(item["expense_type"]),
                    float(item["amount"]),
                    int(item["created_by_user_id"]),
                    normalize_text(item["created_by"]),
                    normalize_text(item.get("note", "")) or None,
                    int(item.get("created_at") or now_ms()),
                ),
            )
            return int(cur.lastrowid)

    def get_transaction_stock_for_product(self, product_id: int) -> int:
        with self.connect() as con:
            row = con.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN movement_type IN ('OPENING_STOCK', 'STORE_RECEIVED', 'STORE_ADJUSTMENT_IN', 'VAN_RETURN') THEN quantity
                        WHEN movement_type IN ('VAN_LOAD', 'STORE_ADJUSTMENT_OUT') THEN -quantity
                        ELSE 0
                    END
                ), 0) AS total_qty
                FROM transactions
                WHERE product_id = ?
                """,
                (product_id,),
            ).fetchone()
        return int(row["total_qty"] or 0)

    def get_vehicle_stock_for_product(self, vehicle_number: str, product_id: int) -> int:
        vehicle_number = normalize_vehicle_number(vehicle_number)
        with self.connect() as con:
            row = con.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN movement_type = 'VAN_LOAD' THEN quantity
                        WHEN movement_type IN ('VAN_SALE', 'VAN_RETURN') THEN -quantity
                        ELSE 0
                    END
                ), 0) AS total_qty
                FROM transactions
                WHERE vehicle_number = ? AND product_id = ?
                """,
                (vehicle_number, product_id),
            ).fetchone()
        return int(row["total_qty"] or 0)

    def get_store_stock(self) -> list[dict[str, Any]]:
        with self.connect() as con:
            rows = con.execute(
                """
                SELECT
                    p.id,
                    p.brand,
                    p.variant_name,
                    p.package_type,
                    p.size_ml,
                    p.display_name,
                    p.units_per_pack,
                    p.buy_price,
                    p.sell_price,
                    p.buy_price_per_pack,
                    p.sell_price_per_pack,
                    p.barcode_hint,
                    p.active,
                    COALESCE(SUM(
                        CASE
                            WHEN t.movement_type IN ('OPENING_STOCK', 'STORE_RECEIVED', 'STORE_ADJUSTMENT_IN', 'VAN_RETURN') THEN t.quantity
                            WHEN t.movement_type IN ('VAN_LOAD', 'STORE_ADJUSTMENT_OUT') THEN -t.quantity
                            ELSE 0
                        END
                    ), 0) AS total_qty
                FROM products p
                LEFT JOIN transactions t ON t.product_id = p.id
                WHERE p.active = 1
                GROUP BY p.id
                ORDER BY p.brand, p.variant_name, p.size_ml, p.package_type
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_van_stock(self) -> list[dict[str, Any]]:
        with self.connect() as con:
            rows = con.execute(
                """
                SELECT
                    p.id AS product_id,
                    t.vehicle_number,
                    COALESCE(MAX(t.driver_name), '') AS driver_name,
                    p.display_name,
                    p.units_per_pack,
                    COALESCE(SUM(
                        CASE
                            WHEN t.movement_type = 'VAN_LOAD' THEN t.quantity
                            WHEN t.movement_type IN ('VAN_SALE', 'VAN_RETURN') THEN -t.quantity
                            ELSE 0
                        END
                    ), 0) AS total_qty
                FROM transactions t
                INNER JOIN products p ON p.id = t.product_id
                WHERE t.vehicle_number IS NOT NULL AND t.vehicle_number != ''
                GROUP BY t.vehicle_number, p.id
                HAVING total_qty != 0
                ORDER BY t.vehicle_number, p.display_name
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_recent_transactions(self, limit: int = 40, user_id: int | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT
                t.id,
                t.product_id,
                p.display_name,
                p.units_per_pack,
                t.quantity,
                t.packet_count,
                t.loose_quantity,
                t.movement_type,
                t.buy_price_applied,
                t.sell_price_applied,
                t.buy_price_per_pack_applied,
                t.sell_price_per_pack_applied,
                t.vehicle_number,
                t.driver_name,
                t.performed_by_user_id,
                t.performed_by,
                t.performed_by_role,
                t.barcode_value,
                t.note,
                t.created_at
            FROM transactions t
            INNER JOIN products p ON p.id = t.product_id
        """
        params: list[Any] = []
        if user_id is not None:
            query += " WHERE t.performed_by_user_id = ?"
            params.append(user_id)
        query += " ORDER BY t.created_at DESC, t.id DESC LIMIT ?"
        params.append(limit)
        with self.connect() as con:
            rows = con.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def get_recent_expenses(self, limit: int = 30, user_id: int | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT
                id, vehicle_number, driver_name, expense_type, amount,
                created_by_user_id, created_by, note, created_at
            FROM expenses
        """
        params: list[Any] = []
        if user_id is not None:
            query += " WHERE created_by_user_id = ?"
            params.append(user_id)
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(limit)
        with self.connect() as con:
            rows = con.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def get_activity_feed(self, limit: int = 60, user_id: int | None = None) -> list[dict[str, Any]]:
        transaction_sql = """
            SELECT
                'TRANSACTION' AS activity_kind,
                t.id AS id,
                t.created_at AS created_at,
                t.performed_by_user_id AS user_id,
                t.performed_by AS actor,
                t.performed_by_role AS actor_role,
                t.movement_type AS action,
                p.display_name AS subject,
                t.quantity AS units,
                t.packet_count AS packet_count,
                t.loose_quantity AS loose_quantity,
                t.vehicle_number AS vehicle_number,
                t.driver_name AS driver_name,
                NULL AS amount,
                t.note AS note
            FROM transactions t
            INNER JOIN products p ON p.id = t.product_id
        """
        expense_sql = """
            SELECT
                'EXPENSE' AS activity_kind,
                e.id AS id,
                e.created_at AS created_at,
                e.created_by_user_id AS user_id,
                e.created_by AS actor,
                NULL AS actor_role,
                e.expense_type AS action,
                e.vehicle_number AS subject,
                NULL AS units,
                NULL AS packet_count,
                NULL AS loose_quantity,
                e.vehicle_number AS vehicle_number,
                e.driver_name AS driver_name,
                e.amount AS amount,
                e.note AS note
            FROM expenses e
        """
        params: list[Any] = []
        where_clause = ""
        if user_id is not None:
            where_clause = " WHERE user_id = ?"
            params.append(user_id)
        query = f"""
            SELECT *
            FROM (
                {transaction_sql}
                UNION ALL
                {expense_sql}
            )
            {where_clause}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
        """
        params.append(limit)
        with self.connect() as con:
            rows = con.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def get_user_activity_summary(self, user_id: int | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT
                t.performed_by_user_id AS user_id,
                t.performed_by AS actor,
                t.performed_by_role AS actor_role,
                COUNT(*) AS action_count,
                COALESCE(SUM(t.quantity), 0) AS total_units,
                COALESCE(SUM(t.packet_count), 0) AS total_packets,
                COALESCE(SUM(t.loose_quantity), 0) AS total_loose
            FROM transactions t
        """
        params: list[Any] = []
        if user_id is not None:
            query += " WHERE t.performed_by_user_id = ?"
            params.append(user_id)
        query += " GROUP BY t.performed_by_user_id, t.performed_by, t.performed_by_role ORDER BY action_count DESC"
        with self.connect() as con:
            rows = con.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def get_movement_summary(self, movement_type: str, start_ms: int, end_ms: int | None = None) -> dict[str, int]:
        params: list[Any] = [normalize_text(movement_type).upper(), start_ms]
        where_clause = "created_at >= ?"
        if end_ms is not None:
            params = [normalize_text(movement_type).upper(), start_ms, end_ms]
            where_clause = "created_at BETWEEN ? AND ?"
        with self.connect() as con:
            row = con.execute(
                f"""
                SELECT
                    COALESCE(SUM(quantity), 0) AS total_qty,
                    COALESCE(SUM(packet_count), 0) AS total_packets,
                    COALESCE(SUM(loose_quantity), 0) AS total_loose
                FROM transactions
                WHERE movement_type = ? AND {where_clause}
                """,
                params,
            ).fetchone()
        return {
            "total_qty": int(row["total_qty"] or 0),
            "total_packets": int(row["total_packets"] or 0),
            "total_loose": int(row["total_loose"] or 0),
        }

    def get_expense_total_between(self, start_ms: int, end_ms: int) -> float:
        with self.connect() as con:
            row = con.execute(
                "SELECT COALESCE(SUM(amount), 0) AS total FROM expenses WHERE created_at BETWEEN ? AND ?",
                (start_ms, end_ms),
            ).fetchone()
        return float(row["total"] or 0.0)

    def get_profit_between(self, start_ms: int, end_ms: int) -> dict[str, float]:
        with self.connect() as con:
            row = con.execute(
                """
                SELECT
                    COALESCE(SUM((packet_count * sell_price_per_pack_applied) + (loose_quantity * sell_price_applied)), 0) AS revenue,
                    COALESCE(SUM((packet_count * buy_price_per_pack_applied) + (loose_quantity * buy_price_applied)), 0) AS cost
                FROM transactions
                WHERE movement_type = 'VAN_SALE' AND created_at BETWEEN ? AND ?
                """,
                (start_ms, end_ms),
            ).fetchone()
        revenue = float(row["revenue"] or 0.0)
        cost = float(row["cost"] or 0.0)
        return {"revenue": revenue, "cost": cost, "profit": revenue - cost}

    def get_transactions_between(self, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        with self.connect() as con:
            rows = con.execute(
                """
                SELECT
                    t.id,
                    t.product_id,
                    p.display_name,
                    p.units_per_pack,
                    t.quantity,
                    t.packet_count,
                    t.loose_quantity,
                    t.movement_type,
                    t.buy_price_applied,
                    t.sell_price_applied,
                    t.buy_price_per_pack_applied,
                    t.sell_price_per_pack_applied,
                    t.vehicle_number,
                    t.driver_name,
                    t.performed_by_user_id,
                    t.performed_by,
                    t.performed_by_role,
                    t.barcode_value,
                    t.note,
                    t.created_at
                FROM transactions t
                INNER JOIN products p ON p.id = t.product_id
                WHERE t.created_at BETWEEN ? AND ?
                ORDER BY t.created_at DESC, t.id DESC
                """,
                (start_ms, end_ms),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_expenses_between(self, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        with self.connect() as con:
            rows = con.execute(
                """
                SELECT
                    id, vehicle_number, driver_name, expense_type, amount,
                    created_by_user_id, created_by, note, created_at
                FROM expenses
                WHERE created_at BETWEEN ? AND ?
                ORDER BY created_at DESC, id DESC
                """,
                (start_ms, end_ms),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_backup_snapshot(self) -> dict[str, Any]:
        with self.connect() as con:
            return {
                "meta": {"app_name": APP_NAME, "exported_at": now_ms(), "schema_version": 1},
                "users": [dict(row) for row in con.execute("SELECT * FROM users ORDER BY id").fetchall()],
                "products": [dict(row) for row in con.execute("SELECT * FROM products ORDER BY id").fetchall()],
                "barcode_mappings": [dict(row) for row in con.execute("SELECT * FROM barcode_mappings ORDER BY barcode").fetchall()],
                "transactions": [dict(row) for row in con.execute("SELECT * FROM transactions ORDER BY id").fetchall()],
                "expenses": [dict(row) for row in con.execute("SELECT * FROM expenses ORDER BY id").fetchall()],
            }

    def restore_backup_snapshot(self, snapshot: dict[str, Any]) -> None:
        with self.connect() as con:
            con.execute("DELETE FROM barcode_mappings")
            con.execute("DELETE FROM transactions")
            con.execute("DELETE FROM expenses")
            con.execute("DELETE FROM users")
            con.execute("DELETE FROM products")
            for user in snapshot.get("users", []):
                con.execute(
                    """
                    INSERT INTO users (id, full_name, username, mobile_number, password_hash, password_salt, role, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user.get("id"),
                        user.get("full_name", ""),
                        user.get("username", ""),
                        user.get("mobile_number", ""),
                        user.get("password_hash", ""),
                        user.get("password_salt", ""),
                        user.get("role", "Staff"),
                        user.get("created_at", now_ms()),
                    ),
                )
            for product in snapshot.get("products", []):
                con.execute(
                    """
                    INSERT INTO products (
                        id, brand, variant_name, package_type, size_ml, display_name,
                        buy_price, sell_price, units_per_pack,
                        buy_price_per_pack, sell_price_per_pack,
                        barcode_hint, active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        product.get("id"),
                        product.get("brand", ""),
                        product.get("variant_name", ""),
                        product.get("package_type", ""),
                        product.get("size_ml", 0),
                        product.get("display_name", ""),
                        product.get("buy_price", 0.0),
                        product.get("sell_price", 0.0),
                        product.get("units_per_pack", 1),
                        product.get("buy_price_per_pack", 0.0),
                        product.get("sell_price_per_pack", 0.0),
                        product.get("barcode_hint"),
                        product.get("active", 1),
                        product.get("created_at", now_ms()),
                        product.get("updated_at", now_ms()),
                    ),
                )
            for mapping in snapshot.get("barcode_mappings", []):
                con.execute(
                    "INSERT INTO barcode_mappings (barcode, product_id, product_display_name, created_at) VALUES (?, ?, ?, ?)",
                    (
                        mapping.get("barcode", ""),
                        mapping.get("product_id"),
                        mapping.get("product_display_name", ""),
                        mapping.get("created_at", now_ms()),
                    ),
                )
            for item in snapshot.get("transactions", []):
                con.execute(
                    """
                    INSERT INTO transactions (
                        id, product_id, quantity, packet_count, loose_quantity, movement_type,
                        buy_price_applied, sell_price_applied,
                        buy_price_per_pack_applied, sell_price_per_pack_applied,
                        vehicle_number, driver_name,
                        performed_by_user_id, performed_by, performed_by_role,
                        barcode_value, note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.get("id"),
                        item.get("product_id"),
                        item.get("quantity", 0),
                        item.get("packet_count", 0),
                        item.get("loose_quantity", 0),
                        item.get("movement_type", ""),
                        item.get("buy_price_applied", 0.0),
                        item.get("sell_price_applied", 0.0),
                        item.get("buy_price_per_pack_applied", 0.0),
                        item.get("sell_price_per_pack_applied", 0.0),
                        normalize_vehicle_number(item.get("vehicle_number", "")) or None,
                        item.get("driver_name"),
                        item.get("performed_by_user_id"),
                        item.get("performed_by", ""),
                        item.get("performed_by_role", ""),
                        item.get("barcode_value"),
                        item.get("note"),
                        item.get("created_at", now_ms()),
                    ),
                )
            for item in snapshot.get("expenses", []):
                con.execute(
                    """
                    INSERT INTO expenses (
                        id, vehicle_number, driver_name, expense_type, amount,
                        created_by_user_id, created_by, note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.get("id"),
                        normalize_vehicle_number(item.get("vehicle_number", "")),
                        item.get("driver_name", ""),
                        item.get("expense_type", ""),
                        item.get("amount", 0.0),
                        item.get("created_by_user_id"),
                        item.get("created_by", ""),
                        item.get("note"),
                        item.get("created_at", now_ms()),
                    ),
                )
        self.seed_default_products_if_needed()


class PermissionDeniedError(RuntimeError):
    pass


class ValidationError(RuntimeError):
    pass


def can_edit_store(role: str) -> bool:
    return normalize_identifier(role) in {"owner", "brother"}


def can_edit_price(role: str) -> bool:
    return normalize_identifier(role) == "owner"


def can_view_all_activity(role: str) -> bool:
    return normalize_identifier(role) in {"owner", "brother"}


def can_manage_users(role: str) -> bool:
    return normalize_identifier(role) in {"owner", "brother"}


def can_create_role(current_role: str, target_role: str) -> bool:
    current = normalize_identifier(current_role)
    target = normalize_identifier(target_role)
    if current == "owner":
        return target in {"owner", "brother", "driver", "staff"}
    if current == "brother":
        return target in {"driver", "staff"}
    return False


class JhuriyaService:
    def __init__(self, db: JhuriyaDatabase | None = None) -> None:
        self.db = db or JhuriyaDatabase()

    def bootstrap(self) -> None:
        self.db.seed_default_products_if_needed()

    def has_users(self) -> bool:
        return self.db.has_users()

    def login(self, identifier: str, password: str) -> dict[str, Any] | None:
        return self.db.authenticate(identifier, password)

    def create_first_owner(self, full_name: str, username: str, mobile_number: str, password: str) -> int:
        if self.has_users():
            raise ValidationError("System already initialized.")
        if not full_name.strip() or not username.strip() or not mobile_number.strip() or not password:
            raise ValidationError("All owner fields are required.")
        return self.db.create_user(full_name, username, mobile_number, password, "Owner")

    def create_member(
        self,
        current_user: dict[str, Any],
        full_name: str,
        username: str,
        mobile_number: str,
        password: str,
        role: str,
    ) -> int:
        if not can_manage_users(current_user["role"]):
            raise PermissionDeniedError("Only Owner or Brother can create members.")
        if not can_create_role(current_user["role"], role):
            raise PermissionDeniedError("You do not have permission to create this role.")
        if not full_name.strip() or not username.strip() or not mobile_number.strip() or not password:
            raise ValidationError("All member fields are required.")
        return self.db.create_user(full_name, username, mobile_number, password, role)

    def list_products(self) -> list[dict[str, Any]]:
        return self.db.get_products()

    def add_custom_product(
        self,
        current_user: dict[str, Any],
        brand: str,
        variant_name: str,
        package_type: str,
        size_ml: int,
        buy_price: float,
        sell_price: float,
        units_per_pack: int | None = None,
        barcode_hint: str | None = None,
    ) -> int:
        if not can_edit_price(current_user["role"]):
            raise PermissionDeniedError("Only Owner can add catalog items.")
        brand = normalize_text(brand)
        variant_name = normalize_text(variant_name)
        package_type = normalize_text(package_type)
        if not brand or not variant_name or not package_type or size_ml <= 0:
            raise ValidationError("Product details are required.")
        units = int(units_per_pack or default_units_per_pack(package_type, size_ml))
        display_name = f"{brand} {variant_name} - {package_type} {format_size(size_ml)}"
        return self.db.insert_product(
            {
                "brand": brand,
                "variant_name": variant_name,
                "package_type": package_type,
                "size_ml": size_ml,
                "display_name": display_name,
                "buy_price": buy_price,
                "sell_price": sell_price,
                "units_per_pack": units,
                "buy_price_per_pack": buy_price * units,
                "sell_price_per_pack": sell_price * units,
                "barcode_hint": barcode_hint,
                "active": True,
            }
        )

    def update_price(
        self,
        current_user: dict[str, Any],
        product_id: int,
        units_per_pack: int,
        buy_price: float,
        sell_price: float,
        buy_price_per_pack: float | None = None,
        sell_price_per_pack: float | None = None,
    ) -> None:
        if not can_edit_price(current_user["role"]):
            raise PermissionDeniedError("Only Owner can edit price.")
        product = self.db.get_product(product_id)
        if not product:
            raise ValidationError("Product not found.")
        units = max(1, int(units_per_pack))
        buy_pack = float(buy_price_per_pack if buy_price_per_pack is not None else buy_price * units)
        sell_pack = float(sell_price_per_pack if sell_price_per_pack is not None else sell_price * units)
        self.db.update_product_prices(product_id, units, buy_price, sell_price, buy_pack, sell_pack)

    def map_barcode(self, current_user: dict[str, Any], barcode: str, product_id: int) -> None:
        if not can_manage_users(current_user["role"]):
            raise PermissionDeniedError("Only Owner or Brother can map barcodes.")
        if not barcode.strip():
            raise ValidationError("Barcode cannot be empty.")
        if not self.db.get_product(product_id):
            raise ValidationError("Product not found.")
        self.db.map_barcode(barcode, product_id)

    def resolve_barcode(self, barcode: str) -> dict[str, Any] | None:
        if not barcode.strip():
            return None
        return self.db.resolve_barcode(barcode)

    def record_store_movement(
        self,
        current_user: dict[str, Any],
        product_id: int,
        movement_type: str,
        packet_count: int,
        loose_quantity: int,
        note: str = "",
        barcode_value: str | None = None,
    ) -> int:
        if not can_edit_store(current_user["role"]):
            raise PermissionDeniedError("Store entry sirf Owner ya Brother kar sakte hain.")
        product = self.db.get_product(product_id)
        if not product:
            raise ValidationError("Product not found.")
        packet_count, loose_quantity, total_units = normalize_packet_input(packet_count, loose_quantity, product["units_per_pack"])
        movement = normalize_identifier(movement_type).upper()
        if movement not in {"OPENING_STOCK", "STORE_RECEIVED", "STORE_ADJUSTMENT_IN", "STORE_ADJUSTMENT_OUT"}:
            raise ValidationError("Invalid store movement.")
        current_stock = self.db.get_transaction_stock_for_product(product_id)
        if movement == "STORE_ADJUSTMENT_OUT" and current_stock < total_units:
            raise ValidationError("Store me itna stock available nahi hai.")
        return self._insert_transaction(
            current_user=current_user,
            product=product,
            movement_type=movement,
            packet_count=packet_count,
            loose_quantity=loose_quantity,
            total_units=total_units,
            note=note,
            barcode_value=barcode_value,
        )

    def record_van_movement(
        self,
        current_user: dict[str, Any],
        product_id: int,
        movement_type: str,
        packet_count: int,
        loose_quantity: int,
        vehicle_number: str,
        driver_name: str,
        note: str = "",
        barcode_value: str | None = None,
    ) -> int:
        product = self.db.get_product(product_id)
        if not product:
            raise ValidationError("Product not found.")
        vehicle_number = normalize_vehicle_number(vehicle_number)
        if not vehicle_number:
            raise ValidationError("Vehicle number required.")
        driver_name = normalize_text(driver_name)
        if not driver_name:
            raise ValidationError("Driver name required.")
        packet_count, loose_quantity, total_units = normalize_packet_input(packet_count, loose_quantity, product["units_per_pack"])
        movement = normalize_identifier(movement_type).upper()
        if movement not in {"VAN_LOAD", "VAN_SALE", "VAN_RETURN"}:
            raise ValidationError("Invalid van movement.")
        if movement == "VAN_LOAD":
            available = self.db.get_transaction_stock_for_product(product_id)
            if available < total_units:
                raise ValidationError("Store me enough stock nahi hai load ke liye.")
        else:
            available = self.db.get_vehicle_stock_for_product(vehicle_number, product_id)
            if available < total_units:
                raise ValidationError("Van me enough stock nahi hai.")
        return self._insert_transaction(
            current_user=current_user,
            product=product,
            movement_type=movement,
            packet_count=packet_count,
            loose_quantity=loose_quantity,
            total_units=total_units,
            vehicle_number=vehicle_number,
            driver_name=driver_name,
            note=note,
            barcode_value=barcode_value,
        )

    def _insert_transaction(
        self,
        current_user: dict[str, Any],
        product: dict[str, Any],
        movement_type: str,
        packet_count: int,
        loose_quantity: int,
        total_units: int,
        note: str = "",
        vehicle_number: str | None = None,
        driver_name: str | None = None,
        barcode_value: str | None = None,
    ) -> int:
        return self.db.insert_transaction(
            {
                "product_id": product["id"],
                "quantity": total_units,
                "packet_count": packet_count,
                "loose_quantity": loose_quantity,
                "movement_type": movement_type,
                "buy_price_applied": float(product.get("buy_price", 0.0)),
                "sell_price_applied": float(product.get("sell_price", 0.0)),
                "buy_price_per_pack_applied": float(product.get("buy_price_per_pack", 0.0)),
                "sell_price_per_pack_applied": float(product.get("sell_price_per_pack", 0.0)),
                "vehicle_number": vehicle_number,
                "driver_name": driver_name,
                "performed_by_user_id": current_user["id"],
                "performed_by": current_user["full_name"] or current_user["username"],
                "performed_by_role": current_user["role"],
                "barcode_value": barcode_value,
                "note": note,
                "created_at": now_ms(),
            }
        )

    def record_expense(
        self,
        current_user: dict[str, Any],
        vehicle_number: str,
        driver_name: str,
        expense_type: str,
        amount: float,
        note: str = "",
    ) -> int:
        if amount <= 0:
            raise ValidationError("Amount must be greater than zero.")
        if not vehicle_number.strip() or not expense_type.strip():
            raise ValidationError("Vehicle number and expense type required.")
        return self.db.insert_expense(
            {
                "vehicle_number": vehicle_number,
                "driver_name": driver_name,
                "expense_type": expense_type,
                "amount": amount,
                "created_by_user_id": current_user["id"],
                "created_by": current_user["full_name"] or current_user["username"],
                "note": note,
                "created_at": now_ms(),
            }
        )

    def dashboard(self, current_user: dict[str, Any]) -> dict[str, Any]:
        start_ms, _ = day_bounds_ms()
        store_stock = self.db.get_store_stock()
        van_stock = self.db.get_van_stock()
        sales = self.db.get_movement_summary("VAN_SALE", start_ms)
        returns = self.db.get_movement_summary("VAN_RETURN", start_ms)
        expenses_total = sum(x for x in [self.db.get_expense_total_between(start_ms, now_ms())] if x is not None)
        profit = self.db.get_profit_between(start_ms, now_ms())
        activity = self.activity_feed(current_user)
        return {
            "store_stock": store_stock,
            "van_stock": van_stock,
            "today_sales": sales,
            "today_returns": returns,
            "today_expenses": expenses_total,
            "profit": profit,
            "activity": activity,
            "user_count": len(self.db.get_users()),
            "product_count": len(self.list_products()),
            "total_store_units": sum(int(item["total_qty"]) for item in store_stock),
            "total_van_units": sum(int(item["total_qty"]) for item in van_stock),
        }

    def activity_feed(self, current_user: dict[str, Any], limit: int = 60) -> list[dict[str, Any]]:
        if can_view_all_activity(current_user["role"]):
            return self.db.get_activity_feed(limit=limit)
        return self.db.get_activity_feed(limit=limit, user_id=current_user["id"])

    def user_activity_summary(self, current_user: dict[str, Any]) -> list[dict[str, Any]]:
        if can_view_all_activity(current_user["role"]):
            return self.db.get_user_activity_summary()
        return self.db.get_user_activity_summary(current_user["id"])

    def report_range(self, start_ms: int, end_ms: int) -> dict[str, Any]:
        store_stock = self.db.get_store_stock()
        van_stock = self.db.get_van_stock()
        transactions = self.db.get_transactions_between(start_ms, end_ms)
        expenses = self.db.get_expenses_between(start_ms, end_ms)
        sales = self.db.get_movement_summary("VAN_SALE", start_ms, end_ms)
        returns = self.db.get_movement_summary("VAN_RETURN", start_ms, end_ms)
        expense_total = self.db.get_expense_total_between(start_ms, end_ms)
        profit = self.db.get_profit_between(start_ms, end_ms)
        return {
            "store_stock": store_stock,
            "van_stock": van_stock,
            "transactions": transactions,
            "expenses": expenses,
            "movement_sales": sales,
            "movement_returns": returns,
            "expense_total": expense_total,
            "profit": profit,
            "summary": {
                "total_store_units": sum(int(item["total_qty"]) for item in store_stock),
                "total_van_units": sum(int(item["total_qty"]) for item in van_stock),
                "expense_total": expense_total,
                "profit": profit,
            },
        }

    def export_backup(self) -> dict[str, Any]:
        return self.db.get_backup_snapshot()

    def restore_backup(self, snapshot: dict[str, Any]) -> None:
        self.db.restore_backup_snapshot(snapshot)


def scan_barcode_from_image_bytes(image_bytes: bytes) -> list[str]:
    if not image_bytes or zbar_decode is None:
        return []
    try:
        image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        return []
    results: list[str] = []
    for item in zbar_decode(image):
        try:
            decoded = item.data.decode("utf-8", errors="ignore").strip()
        except Exception:
            continue
        if decoded and decoded not in results:
            results.append(decoded)
    return results


def export_snapshot_to_json(snapshot: dict[str, Any], target_path: Path | None = None) -> Path:
    ensure_runtime_dirs()
    target_path = target_path or BACKUP_DIR / f"jhuriya-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    target_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    return target_path


def load_snapshot_from_json(json_bytes: bytes) -> dict[str, Any]:
    return json.loads(json_bytes.decode("utf-8"))


def _table(data: list[list[Any]], col_widths: list[float] | None = None) -> Table:
    table = Table(data, colWidths=col_widths, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(PRIMARY_COLOR)),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#c8b5b5")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.whitesmoke, colors.HexColor("#fff7f2")]),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    return table


def build_daily_report_pdf(report: dict[str, Any]) -> bytes:
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=10 * mm,
        rightMargin=10 * mm,
        topMargin=10 * mm,
        bottomMargin=10 * mm,
        title="Jhuriya Agency Daily Report",
        author="Jhuriya Agency",
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("JhuriyaTitle", parent=styles["Title"], fontName="Helvetica-Bold", textColor=colors.HexColor(PRIMARY_COLOR), spaceAfter=8)
    subtitle_style = ParagraphStyle("JhuriyaSubtitle", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor(TEXT_MUTED), spaceAfter=4)
    elements: list[Any] = [
        Paragraph("Jhuriya Agency - Daily Report", title_style),
        Paragraph(f"Exported at: {datetime.now().strftime('%d %b %Y, %I:%M %p')}", subtitle_style),
        Spacer(1, 4),
    ]

    overview = [
        ["Metric", "Value", "Metric", "Value"],
        [
            "Store Units",
            str(report["summary"]["total_store_units"]),
            "Van Units",
            str(report["summary"]["total_van_units"]),
        ],
        [
            "Sales",
            format_movement_summary(report["movement_sales"]["total_packets"], report["movement_sales"]["total_loose"], report["movement_sales"]["total_qty"]),
            "Returns",
            format_movement_summary(report["movement_returns"]["total_packets"], report["movement_returns"]["total_loose"], report["movement_returns"]["total_qty"]),
        ],
        [
            "Expenses",
            format_money(report["summary"]["expense_total"]),
            "Profit",
            format_money(report["summary"]["profit"]["profit"]),
        ],
    ]
    elements.append(_table(overview, col_widths=[42 * mm, 48 * mm, 42 * mm, 48 * mm]))
    elements.append(Spacer(1, 6))

    store_rows = [["Store Stock", "Packets/pcs", "Units/Pack", "Buy", "Sell"]]
    for item in report["store_stock"][:40]:
        store_rows.append(
            [
                item["display_name"],
                format_quantity(0, 0, int(item["units_per_pack"]), int(item["total_qty"])),
                str(item["units_per_pack"]),
                format_money(item["buy_price"]),
                format_money(item["sell_price"]),
            ]
        )
    elements.append(Paragraph("Store Stock", styles["Heading2"]))
    elements.append(_table(store_rows, col_widths=[100 * mm, 40 * mm, 22 * mm, 22 * mm, 22 * mm]))
    elements.append(Spacer(1, 6))

    van_rows = [["Vehicle", "Product", "Stock", "Driver"]]
    for item in report["van_stock"][:40]:
        van_rows.append([item["vehicle_number"], item["display_name"], str(item["total_qty"]), item.get("driver_name") or "-"])
    elements.append(Paragraph("Van Stock", styles["Heading2"]))
    elements.append(_table(van_rows, col_widths=[35 * mm, 110 * mm, 25 * mm, 40 * mm]))
    elements.append(Spacer(1, 6))

    transaction_rows = [["Time", "Type", "Product", "Qty", "Actor", "Vehicle", "Note"]]
    for item in report["transactions"][:25]:
        transaction_rows.append(
            [
                format_date_time_ms(item["created_at"]),
                item["movement_type"],
                item["display_name"],
                format_quantity(item["packet_count"], item["loose_quantity"], int(item["units_per_pack"]), int(item["quantity"])),
                item["performed_by"],
                item.get("vehicle_number") or "-",
                item.get("note") or "-",
            ]
        )
    elements.append(Paragraph("Transactions", styles["Heading2"]))
    elements.append(_table(transaction_rows, col_widths=[35 * mm, 28 * mm, 70 * mm, 24 * mm, 32 * mm, 24 * mm, 45 * mm]))
    elements.append(Spacer(1, 6))

    expense_rows = [["Time", "Vehicle", "Type", "Amount", "By"]]
    for item in report["expenses"][:20]:
        expense_rows.append([format_date_time_ms(item["created_at"]), item["vehicle_number"], item["expense_type"], format_money(item["amount"]), item["created_by"]])
    elements.append(Paragraph("Expenses", styles["Heading2"]))
    elements.append(_table(expense_rows, col_widths=[40 * mm, 30 * mm, 60 * mm, 25 * mm, 40 * mm]))

    doc.build(elements)
    return buffer.getvalue()


def get_service() -> JhuriyaService:
    return JhuriyaService()


@st.cache_resource(show_spinner=False)
def _service() -> JhuriyaService:
    return get_service()


def _image_base64(path: Path) -> str | None:
    if not path.exists():
        return None
    return base64.b64encode(path.read_bytes()).decode("utf-8")


def _inject_css(auth: bool = False) -> None:
    bg_style = ""
    if auth:
        bg_data = _image_base64(LOGIN_BACKGROUND_PATH)
        if bg_data:
            bg_style = f"""
                background:
                    linear-gradient(135deg, rgba(38, 10, 12, 0.82), rgba(166, 30, 34, 0.66)),
                    url("data:image/jpeg;base64,{bg_data}") center/cover fixed no-repeat;
            """
        else:
            bg_style = "background: linear-gradient(135deg, #1d1011 0%, #7f1417 60%, #a61e22 100%);"
    st.markdown(
        f"""
        <style>
        .stApp {{
            {bg_style}
            color: {TEXT_DARK};
        }}
        section[data-testid="stSidebar"] {{
            background: linear-gradient(180deg, #fffdfb 0%, #fff3ed 100%);
            border-right: 1px solid rgba(166,30,34,0.14);
        }}
        .hero-card {{
            border-radius: 24px;
            padding: 24px;
            background: linear-gradient(135deg, rgba(255,255,255,0.98), rgba(255,248,245,0.96));
            border: 1px solid rgba(166,30,34,0.12);
            box-shadow: 0 18px 38px rgba(83, 17, 22, 0.12);
        }}
        .app-title {{
            font-size: 2.25rem;
            font-weight: 900;
            line-height: 1.05;
            color: {PRIMARY_DARK};
            margin-bottom: 0.2rem;
        }}
        .app-tagline {{
            color: {TEXT_MUTED};
            font-size: 0.95rem;
            margin-bottom: 0.8rem;
        }}
        .metric-card {{
            background: rgba(255,255,255,0.96);
            border: 1px solid rgba(166,30,34,0.12);
            border-radius: 18px;
            padding: 16px 18px;
            box-shadow: 0 10px 28px rgba(166,30,34,0.08);
            min-height: 110px;
        }}
        .metric-label {{
            font-size: 0.72rem;
            letter-spacing: 0.14em;
            text-transform: uppercase;
            color: {TEXT_MUTED};
        }}
        .metric-value {{
            font-size: 1.75rem;
            font-weight: 900;
            color: {PRIMARY_COLOR};
            margin-top: 0.15rem;
        }}
        .metric-sub {{
            font-size: 0.86rem;
            color: {TEXT_MUTED};
            margin-top: 0.15rem;
        }}
        .section-title {{
            font-size: 1.15rem;
            font-weight: 800;
            color: {TEXT_DARK};
            margin: 0.25rem 0 0.4rem;
        }}
        .small-note {{
            font-size: 0.88rem;
            color: {TEXT_MUTED};
        }}
        div[data-testid="stForm"] {{
            background: rgba(255,255,255,0.94);
            border: 1px solid rgba(166,30,34,0.12);
            border-radius: 18px;
            padding: 14px;
            box-shadow: 0 14px 30px rgba(83, 17, 22, 0.08);
        }}
        </style>
        """,
        unsafe_allow_html=True,
    )


def _metric_card(title: str, value: str, sub: str = "") -> None:
    st.markdown(
        f"""
        <div class="metric-card">
            <div class="metric-label">{title}</div>
            <div class="metric-value">{value}</div>
            <div class="metric-sub">{sub}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _stock_frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    data: list[dict[str, Any]] = []
    for row in rows:
        units = max(1, int(row.get("units_per_pack") or 1))
        total_qty = int(row.get("total_qty") or 0)
        packet_count, loose_quantity = divmod(total_qty, units)
        data.append(
            {
                "Product": row["display_name"],
                "Stock": format_quantity(packet_count, loose_quantity, units, total_qty),
                "Units/Pack": units,
                "Total Units": total_qty,
                "Buy": format_money(row.get("buy_price", 0.0)),
                "Sell": format_money(row.get("sell_price", 0.0)),
                "Barcode": row.get("barcode_hint") or "-",
            }
        )
    return pd.DataFrame(data)


def _van_stock_frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    data: list[dict[str, Any]] = []
    for row in rows:
        units = max(1, int(row.get("units_per_pack") or 1))
        total_qty = int(row.get("total_qty") or 0)
        packet_count, loose_quantity = divmod(total_qty, units)
        data.append(
            {
                "Vehicle": row.get("vehicle_number") or "-",
                "Driver": row.get("driver_name") or "-",
                "Product": row["display_name"],
                "Stock": format_quantity(packet_count, loose_quantity, units, total_qty),
                "Total Units": total_qty,
            }
        )
    return pd.DataFrame(data)


def _transactions_frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    data: list[dict[str, Any]] = []
    for row in rows:
        if row.get("activity_kind") == "EXPENSE" or row.get("amount") is not None:
            qty_value = format_money(float(row.get("amount") or 0.0))
        else:
            units = max(1, int(row.get("units_per_pack") or 1))
            total_qty = int(row.get("quantity") or 0)
            packet_count = int(row.get("packet_count") or 0)
            loose_quantity = int(row.get("loose_quantity") or 0)
            qty_value = format_quantity(packet_count, loose_quantity, units, total_qty)
        data.append(
            {
                "Time": format_date_time_ms(int(row["created_at"])),
                "Type": row.get("movement_type") or row.get("expense_type") or row.get("activity_kind"),
                "Product": row.get("display_name") or row.get("subject") or "-",
                "Qty": qty_value,
                "Actor": row.get("performed_by") or row.get("actor") or row.get("created_by") or "-",
                "Role": row.get("performed_by_role") or row.get("actor_role") or "-",
                "Vehicle": row.get("vehicle_number") or "-",
                "Note": row.get("note") or "-",
            }
        )
    return pd.DataFrame(data)


def _render_brand_header(center: bool = False) -> None:
    cols = st.columns([1, 2, 1]) if center else st.columns([1, 3])
    target = cols[1] if center else cols[0]
    with target:
        logo = _image_base64(LOGO_PATH)
        if logo:
            st.image(LOGO_PATH, width=120)
        st.markdown(f'<div class="app-title">{APP_NAME}</div>', unsafe_allow_html=True)
        st.markdown(f'<div class="app-tagline">{APP_TAGLINE}</div>', unsafe_allow_html=True)


def run_app() -> None:
    ensure_runtime_dirs()
    st.set_page_config(page_title=APP_NAME, page_icon="🥤", layout="wide", initial_sidebar_state="expanded")
    service = _service()
    service.bootstrap()

    if "current_user" not in st.session_state:
        st.session_state.current_user = None
    if "nav_page" not in st.session_state:
        st.session_state.nav_page = "Dashboard"

    _inject_css(auth=st.session_state.current_user is None)

    if st.session_state.current_user is None:
        _render_auth(service)
    else:
        _render_shell(service, st.session_state.current_user)


def _render_auth(service: JhuriyaService) -> None:
    st.markdown('<div class="hero-card">', unsafe_allow_html=True)
    _render_brand_header(center=True)
    st.markdown("</div>", unsafe_allow_html=True)
    st.write("")

    left, right = st.columns([1.15, 0.85], gap="large")
    users_exist = service.has_users()

    with left:
        st.markdown('<div class="hero-card">', unsafe_allow_html=True)
        if not users_exist:
            st.markdown("### Create First Owner")
            st.caption("Pehli baar app setup karte waqt owner account yaha banega.")
            with st.form("owner_setup_form"):
                full_name = st.text_input("Owner full name", placeholder="Jhuriya Agency Owner")
                username = st.text_input("Owner username", placeholder="owner")
                mobile_number = st.text_input("Owner mobile number", placeholder="9876543210")
                password = st.text_input("Password", type="password")
                confirm = st.text_input("Confirm password", type="password")
                submit = st.form_submit_button("Create Owner Account")
                if submit:
                    try:
                        if password != confirm:
                            raise ValidationError("Password aur confirm password same hone chahiye.")
                        service.create_first_owner(full_name, username, mobile_number, password)
                        st.success("Owner account created. Ab login kar sakte ho.")
                        st.session_state.current_user = None
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))
        else:
            st.markdown("### Sign in")
            st.caption("Username ya mobile number dono me se koi bhi use kar sakte ho.")
            with st.form("login_form"):
                identifier = st.text_input("Username or mobile number", placeholder="owner / 9876543210")
                show_password = st.checkbox("Show password")
                password = st.text_input("Password", type="default" if show_password else "password")
                submit = st.form_submit_button("Login")
                if submit:
                    user = service.login(identifier, password)
                    if user:
                        st.session_state.current_user = user
                        st.session_state.nav_page = "Dashboard"
                        st.rerun()
                    else:
                        st.error("Invalid username/mobile or password.")
        st.markdown("</div>", unsafe_allow_html=True)

    with right:
        st.markdown('<div class="hero-card">', unsafe_allow_html=True)
        st.markdown("### Restore Backup")
        st.caption("JSON backup file upload karke data restore kar sakte ho.")
        backup_file = st.file_uploader("Upload JSON backup", type=["json"], key="restore_upload")
        if st.button("Restore JSON Backup", type="primary"):
            if backup_file is None:
                st.warning("Pehle JSON file select karo.")
            else:
                try:
                    snapshot = load_snapshot_from_json(backup_file.getvalue())
                    service.restore_backup(snapshot)
                    st.success("Backup restore ho gaya. Ab login karo.")
                    st.session_state.current_user = None
                    st.rerun()
                except Exception as exc:
                    st.error(f"Restore failed: {exc}")
        st.markdown(
            """
            <div class="small-note">
            Restore ke baad users, products, barcode map, transactions aur expenses sab wapas aa jayenge.
            </div>
            """,
            unsafe_allow_html=True,
        )
        st.markdown("</div>", unsafe_allow_html=True)


def _sidebar_user_panel(user: dict[str, Any]) -> None:
    if LOGO_PATH.exists():
        st.sidebar.image(LOGO_PATH, width=88)
    st.sidebar.markdown(f"**{APP_NAME}**")
    st.sidebar.caption(f"{user['full_name']} | {user['role']}")
    st.sidebar.caption(f"Login: {user['username']} / {user['mobile_number']}")


def _render_shell(service: JhuriyaService, user: dict[str, Any]) -> None:
    _sidebar_user_panel(user)
    st.sidebar.markdown("---")
    pages = ["Dashboard", "Store", "Van", "Products", "Users", "Reports", "Backup", "Activity"]
    st.session_state.nav_page = st.sidebar.radio("Go to", pages, index=pages.index(st.session_state.nav_page) if st.session_state.nav_page in pages else 0)
    st.sidebar.markdown("---")
    if st.sidebar.button("Logout"):
        st.session_state.current_user = None
        st.rerun()

    st.markdown(f"## {st.session_state.nav_page}")
    st.caption("Coca-Cola theme based stock maintenance dashboard")

    page = st.session_state.nav_page
    if page == "Dashboard":
        _render_dashboard(service, user)
    elif page == "Store":
        _render_store(service, user)
    elif page == "Van":
        _render_van(service, user)
    elif page == "Products":
        _render_products(service, user)
    elif page == "Users":
        _render_users(service, user)
    elif page == "Reports":
        _render_reports(service, user)
    elif page == "Backup":
        _render_backup(service, user)
    elif page == "Activity":
        _render_activity(service, user)


def _render_dashboard(service: JhuriyaService, user: dict[str, Any]) -> None:
    dash = service.dashboard(user)
    sales_summary = format_movement_summary(dash["today_sales"]["total_packets"], dash["today_sales"]["total_loose"], dash["today_sales"]["total_qty"])
    return_summary = format_movement_summary(dash["today_returns"]["total_packets"], dash["today_returns"]["total_loose"], dash["today_returns"]["total_qty"])
    cols = st.columns(6)
    with cols[0]:
        _metric_card("Store Units", f'{dash["total_store_units"]} pcs', f'{dash["product_count"]} products')
    with cols[1]:
        _metric_card("Van Units", f'{dash["total_van_units"]} pcs', f'{len(dash["van_stock"])} active lines')
    with cols[2]:
        _metric_card("Today Sales", sales_summary, "Sold from van")
    with cols[3]:
        _metric_card("Today Returns", return_summary, "Van to store")
    with cols[4]:
        _metric_card("Expenses", format_money(dash["today_expenses"]), "Fuel / maintenance")
    with cols[5]:
        _metric_card("Profit", format_money(dash["profit"]["profit"]), f"Revenue {format_money(dash['profit']['revenue'])}")

    left, right = st.columns([1.3, 0.9], gap="large")
    with left:
        st.markdown("### Quick Overview")
        stock_df = _stock_frame(dash["store_stock"])
        if not stock_df.empty:
            st.dataframe(stock_df, use_container_width=True, hide_index=True)
        else:
            st.info("No store stock available yet.")
    with right:
        st.markdown("### Van Overview")
        van_df = _van_stock_frame(dash["van_stock"])
        if not van_df.empty:
            st.dataframe(van_df, use_container_width=True, hide_index=True)
        else:
            st.info("No van stock available yet.")

    left2, right2 = st.columns([1.2, 0.8], gap="large")
    with left2:
        st.markdown("### Recent Activity")
        activity_df = _transactions_frame(dash["activity"])
        if not activity_df.empty:
            st.dataframe(activity_df, use_container_width=True, hide_index=True)
        else:
            st.info("Activity empty hai.")
    with right2:
        st.markdown("### User Activity Summary")
        summary_rows = service.user_activity_summary(user)
        summary_df = pd.DataFrame(summary_rows)
        if not summary_df.empty:
            summary_df.rename(
                columns={
                    "actor": "User",
                    "actor_role": "Role",
                    "action_count": "Actions",
                    "total_units": "Units",
                    "total_packets": "Packets",
                    "total_loose": "Loose",
                },
                inplace=True,
            )
            st.dataframe(summary_df, use_container_width=True, hide_index=True)
        else:
            st.info("No user activity yet.")


def _resolve_selected_product(products: list[dict[str, Any]], state_key: str) -> dict[str, Any]:
    labels = [product["display_name"] for product in products]
    if not labels:
        raise ValidationError("No products available.")
    selected_label = st.selectbox("Select product", labels, key=f"{state_key}_select")
    return next(product for product in products if product["display_name"] == selected_label)


def _barcode_block(service: JhuriyaService, state_key: str) -> str:
    barcode_text = st.text_input("Barcode", key=f"{state_key}_barcode")
    scan_file = st.file_uploader("Scan barcode image", type=["png", "jpg", "jpeg"], key=f"{state_key}_scan")
    if scan_file is not None:
        scans = scan_barcode_from_image_bytes(scan_file.getvalue())
        if scans:
            st.session_state[f"{state_key}_barcode"] = scans[0]
            barcode_text = scans[0]
            st.success(f"Barcode read: {scans[0]}")
        else:
            st.warning("Image se barcode read nahi hua. Manual barcode enter karo.")
    if barcode_text.strip():
        resolved = service.resolve_barcode(barcode_text)
        if resolved:
            st.success(f"Matched product: {resolved['display_name']}")
        else:
            st.info("Barcode abhi mapped nahi hai.")
    return barcode_text.strip()


def _quantity_inputs(prefix: str, units_per_pack: int) -> tuple[int, int]:
    c1, c2 = st.columns(2)
    with c1:
        packet_count = int(st.number_input("Packets", min_value=0, value=0, step=1, key=f"{prefix}_packets"))
    with c2:
        loose_quantity = int(st.number_input("Loose pcs", min_value=0, value=0, step=1, key=f"{prefix}_loose"))
    st.caption(f"1 packet = {units_per_pack} pcs")
    return packet_count, loose_quantity


def _render_store(service: JhuriyaService, user: dict[str, Any]) -> None:
    products = service.list_products()
    stock_df = _stock_frame(service.db.get_store_stock())
    st.markdown("### Store Stock")
    if not stock_df.empty:
        st.dataframe(stock_df, use_container_width=True, hide_index=True)
    if not can_edit_store(user["role"]):
        st.info("Store update sirf Owner ya Brother kar sakte hain. Aap stock dekh sakte ho.")
        return
    left, right = st.columns([1.05, 0.95], gap="large")
    with left:
        st.markdown("### New Store Entry")
        with st.form("store_entry_form"):
            selected = _resolve_selected_product(products, "store_product")
            movement_map = {
                "Starting Stock": "OPENING_STOCK",
                "Store Received": "STORE_RECEIVED",
                "Stock Add": "STORE_ADJUSTMENT_IN",
                "Stock Minus": "STORE_ADJUSTMENT_OUT",
            }
            movement_label = st.selectbox("Entry type", list(movement_map.keys()), key="store_movement")
            packet_count, loose_quantity = _quantity_inputs("store_qty", int(selected["units_per_pack"]))
            note = st.text_input("Note", key="store_note", placeholder="Optional note")
            barcode = _barcode_block(service, "store")
            submit = st.form_submit_button("Save Store Entry", type="primary")
            if submit:
                try:
                    service.record_store_movement(user, selected["id"], movement_map[movement_label], packet_count, loose_quantity, note=note, barcode_value=barcode or None)
                    if barcode:
                        try:
                            service.map_barcode(user, barcode, selected["id"])
                        except Exception:
                            pass
                    st.success("Store entry saved.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))
    with right:
        st.markdown("### Quick Actions")
        with st.expander("Map barcode to product", expanded=False):
            barcode_value = st.text_input("Barcode value", key="map_barcode_value")
            target = _resolve_selected_product(products, "map_barcode_product")
            if st.button("Save barcode mapping"):
                try:
                    service.map_barcode(user, barcode_value, target["id"])
                    st.success("Barcode mapped.")
                except Exception as exc:
                    st.error(str(exc))
        st.markdown("### Recent Store Activity")
        recent = service.db.get_recent_transactions(limit=20, user_id=None if can_view_all_activity(user["role"]) else user["id"])
        recent_df = _transactions_frame(recent)
        if not recent_df.empty:
            st.dataframe(recent_df, use_container_width=True, hide_index=True)
        else:
            st.info("No store transactions yet.")


def _render_van(service: JhuriyaService, user: dict[str, Any]) -> None:
    products = service.list_products()
    st.markdown("### Van Stock")
    van_df = _van_stock_frame(service.db.get_van_stock())
    if not van_df.empty:
        st.dataframe(van_df, use_container_width=True, hide_index=True)
    else:
        st.info("Van stock empty hai.")
    left, right = st.columns([1.05, 0.95], gap="large")
    with left:
        st.markdown("### Van Entry")
        with st.form("van_entry_form"):
            vehicle_number = st.text_input("Vehicle number", placeholder="RJ14AB1234", key="van_vehicle")
            driver_name = st.text_input("Driver name", placeholder="Driver name", key="van_driver")
            selected = _resolve_selected_product(products, "van_product")
            movement_map = {
                "Load Van": "VAN_LOAD",
                "Sell Goods": "VAN_SALE",
                "Return to Store": "VAN_RETURN",
            }
            movement_label = st.selectbox("Van action", list(movement_map.keys()), key="van_movement")
            packet_count, loose_quantity = _quantity_inputs("van_qty", int(selected["units_per_pack"]))
            note = st.text_input("Note", key="van_note", placeholder="Optional note")
            barcode = _barcode_block(service, "van")
            submit = st.form_submit_button("Save Van Entry", type="primary")
            if submit:
                try:
                    service.record_van_movement(
                        user,
                        selected["id"],
                        movement_map[movement_label],
                        packet_count,
                        loose_quantity,
                        vehicle_number=vehicle_number,
                        driver_name=driver_name,
                        note=note,
                        barcode_value=barcode or None,
                    )
                    if barcode:
                        try:
                            service.map_barcode(user, barcode, selected["id"])
                        except Exception:
                            pass
                    st.success("Van entry saved.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))
    with right:
        st.markdown("### Recent Van Activity")
        recent = [row for row in service.db.get_recent_transactions(limit=30, user_id=None if can_view_all_activity(user["role"]) else user["id"]) if str(row.get("movement_type", "")).startswith("VAN_")]
        recent_df = _transactions_frame(recent)
        if not recent_df.empty:
            st.dataframe(recent_df, use_container_width=True, hide_index=True)
        else:
            st.info("No van transactions yet.")


def _render_products(service: JhuriyaService, user: dict[str, Any]) -> None:
    products = service.list_products()
    df = pd.DataFrame(products)
    if not df.empty:
        df = df[["display_name", "brand", "variant_name", "package_type", "size_ml", "units_per_pack", "buy_price", "sell_price", "buy_price_per_pack", "sell_price_per_pack", "barcode_hint", "active"]]
        df.rename(
            columns={
                "display_name": "Product",
                "variant_name": "Variant",
                "package_type": "Pack",
                "size_ml": "Size ML",
                "units_per_pack": "Units/Pack",
                "buy_price": "Buy/Unit",
                "sell_price": "Sell/Unit",
                "buy_price_per_pack": "Buy/Pack",
                "sell_price_per_pack": "Sell/Pack",
                "barcode_hint": "Barcode",
                "active": "Active",
            },
            inplace=True,
        )
        st.dataframe(df, use_container_width=True, hide_index=True)
    else:
        st.info("No products found.")
    if not can_edit_price(user["role"]):
        st.info("Price aur catalog edit sirf Owner kar sakte hain.")
        return
    left, right = st.columns([1.0, 1.0], gap="large")
    with left:
        st.markdown("### Add New Product")
        with st.form("add_product_form"):
            brand = st.text_input("Brand", placeholder="Coca-Cola")
            variant_name = st.text_input("Variant", placeholder="Original")
            package_type = st.text_input("Package type", placeholder="PET / Can / Tetra")
            size_ml = int(st.number_input("Size (ml)", min_value=1, value=300, step=50))
            units_per_pack = int(st.number_input("Units per packet", min_value=1, value=default_units_per_pack(package_type or "PET", size_ml), step=1))
            buy_price = float(st.number_input("Buy price per unit", min_value=0.0, value=0.0, step=0.5))
            sell_price = float(st.number_input("Sell price per unit", min_value=0.0, value=0.0, step=0.5))
            barcode_hint = st.text_input("Barcode hint", placeholder="Optional")
            submit = st.form_submit_button("Add Product")
            if submit:
                try:
                    service.add_custom_product(user, brand, variant_name, package_type, size_ml, buy_price, sell_price, units_per_pack, barcode_hint)
                    st.success("Product added.")
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))
    with right:
        st.markdown("### Edit Price / Barcode")
        if products:
            labels = [product["display_name"] for product in products]
            selected_label = st.selectbox("Select product", labels, key="product_edit_select")
            selected = next(product for product in products if product["display_name"] == selected_label)
            with st.form("edit_price_form"):
                units_per_pack = int(st.number_input("Units per packet", min_value=1, value=int(selected["units_per_pack"]), step=1))
                buy_price = float(st.number_input("Buy price per unit", min_value=0.0, value=float(selected["buy_price"]), step=0.5))
                sell_price = float(st.number_input("Sell price per unit", min_value=0.0, value=float(selected["sell_price"]), step=0.5))
                buy_pack = float(st.number_input("Buy price per packet", min_value=0.0, value=float(selected["buy_price_per_pack"]), step=1.0))
                sell_pack = float(st.number_input("Sell price per packet", min_value=0.0, value=float(selected["sell_price_per_pack"]), step=1.0))
                barcode_hint = st.text_input("Barcode hint", value=selected.get("barcode_hint") or "", key="edit_barcode_hint")
                submit = st.form_submit_button("Update Product")
                if submit:
                    try:
                        service.update_price(user, selected["id"], units_per_pack, buy_price, sell_price, buy_pack, sell_pack)
                        service.db.update_product_barcode(selected["id"], barcode_hint or None)
                        st.success("Product updated.")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))


def _render_users(service: JhuriyaService, user: dict[str, Any]) -> None:
    users_df = pd.DataFrame(service.db.get_users())
    if not users_df.empty:
        users_df.rename(columns={"full_name": "Full Name", "username": "Username", "mobile_number": "Mobile", "role": "Role", "created_at": "Created"}, inplace=True)
        users_df["Created"] = users_df["Created"].apply(format_date_time_ms)
        st.dataframe(users_df, use_container_width=True, hide_index=True)
    else:
        st.info("No users found.")
    if not can_manage_users(user["role"]):
        st.info("Member create sirf Owner ya Brother kar sakte hain.")
        return
    role_options = ["Driver", "Staff"] if user["role"].casefold() == "brother" else ["Owner", "Brother", "Driver", "Staff"]
    st.markdown("### Create Member Login")
    with st.form("create_member_form"):
        full_name = st.text_input("Full name", placeholder="Driver name")
        username = st.text_input("Username", placeholder="driver1")
        mobile_number = st.text_input("Mobile number", placeholder="9876543210")
        password = st.text_input("Password", type="password")
        role = st.selectbox("Role", role_options)
        submit = st.form_submit_button("Create Member")
        if submit:
            try:
                service.create_member(user, full_name, username, mobile_number, password, role)
                st.success("Member created.")
                st.rerun()
            except Exception as exc:
                st.error(str(exc))


def _render_reports(service: JhuriyaService, user: dict[str, Any]) -> None:
    left, right = st.columns(2)
    with left:
        start_date = st.date_input("Start date", value=date.today(), key="report_start")
    with right:
        end_date = st.date_input("End date", value=date.today(), key="report_end")
    if start_date > end_date:
        st.error("Start date end date se chhoti ya equal honi chahiye.")
        return
    start_ms = int(datetime.combine(start_date, time.min).timestamp() * 1000)
    end_ms = int(datetime.combine(end_date, time.max).timestamp() * 1000)
    report = service.report_range(start_ms, end_ms)
    sales_summary = format_movement_summary(report["movement_sales"]["total_packets"], report["movement_sales"]["total_loose"], report["movement_sales"]["total_qty"])
    return_summary = format_movement_summary(report["movement_returns"]["total_packets"], report["movement_returns"]["total_loose"], report["movement_returns"]["total_qty"])
    metrics = st.columns(5)
    with metrics[0]:
        _metric_card("Store Units", f'{report["summary"]["total_store_units"]} pcs', "Across all products")
    with metrics[1]:
        _metric_card("Van Units", f'{report["summary"]["total_van_units"]} pcs', "Across all vehicles")
    with metrics[2]:
        _metric_card("Sales", sales_summary, "Packets + pcs")
    with metrics[3]:
        _metric_card("Returns", return_summary, "Packets + pcs")
    with metrics[4]:
        _metric_card("Profit", format_money(report["summary"]["profit"]["profit"]), f"Revenue {format_money(report['summary']['profit']['revenue'])}")

    pdf_bytes = build_daily_report_pdf(report)
    st.download_button(
        label="Download PDF report",
        data=pdf_bytes,
        file_name=f"jhuriya-report-{start_date.strftime('%Y%m%d')}-{end_date.strftime('%Y%m%d')}.pdf",
        mime="application/pdf",
    )

    st.markdown("### Transactions")
    transactions_df = _transactions_frame(report["transactions"])
    if not transactions_df.empty:
        st.dataframe(transactions_df, use_container_width=True, hide_index=True)
    else:
        st.info("No transactions in selected range.")

    st.markdown("### Expenses")
    expenses_df = pd.DataFrame(report["expenses"])
    if not expenses_df.empty:
        expenses_df = expenses_df[["created_at", "vehicle_number", "driver_name", "expense_type", "amount", "created_by", "note"]]
        expenses_df.rename(
            columns={
                "created_at": "Time",
                "vehicle_number": "Vehicle",
                "driver_name": "Driver",
                "expense_type": "Type",
                "amount": "Amount",
                "created_by": "By",
                "note": "Note",
            },
            inplace=True,
        )
        expenses_df["Time"] = expenses_df["Time"].apply(format_date_time_ms)
        expenses_df["Amount"] = expenses_df["Amount"].apply(format_money)
        st.dataframe(expenses_df, use_container_width=True, hide_index=True)
    else:
        st.info("No expenses in selected range.")


def _render_backup(service: JhuriyaService, user: dict[str, Any]) -> None:
    snapshot = service.export_backup()
    snapshot_json = json.dumps(snapshot, ensure_ascii=False, indent=2).encode("utf-8")
    saved_path = export_snapshot_to_json(snapshot)
    st.success(f"Local backup saved: {saved_path}")
    st.download_button(
        label="Download JSON backup",
        data=snapshot_json,
        file_name=saved_path.name,
        mime="application/json",
    )
    st.markdown("### Restore from JSON")
    uploaded = st.file_uploader("Select backup JSON", type=["json"], key="backup_restore_upload")
    if st.button("Restore Uploaded JSON", type="primary"):
        if uploaded is None:
            st.warning("Pehle JSON file select karo.")
        else:
            try:
                snapshot = load_snapshot_from_json(uploaded.getvalue())
                service.restore_backup(snapshot)
                st.success("Backup restored.")
                st.session_state.current_user = None
                st.rerun()
            except Exception as exc:
                st.error(str(exc))


def _render_activity(service: JhuriyaService, user: dict[str, Any]) -> None:
    feed = service.activity_feed(user, limit=80)
    summary = service.user_activity_summary(user)
    left, right = st.columns([1.1, 0.9], gap="large")
    with left:
        st.markdown("### Activity Feed")
        rows: list[dict[str, Any]] = []
        for item in feed:
            if item["activity_kind"] == "TRANSACTION":
                qty = format_quantity(int(item.get("packet_count") or 0), int(item.get("loose_quantity") or 0), 1, int(item.get("units") or 0))
            else:
                qty = format_money(float(item.get("amount") or 0.0))
            rows.append(
                {
                    "Time": format_date_time_ms(int(item["created_at"])),
                    "Kind": item["activity_kind"],
                    "Action": item["action"],
                    "Subject": item.get("subject") or "-",
                    "Qty/Amount": qty,
                    "Actor": item.get("actor") or "-",
                    "Role": item.get("actor_role") or "-",
                    "Vehicle": item.get("vehicle_number") or "-",
                    "Note": item.get("note") or "-",
                }
            )
        feed_df = pd.DataFrame(rows)
        if not feed_df.empty:
            st.dataframe(feed_df, use_container_width=True, hide_index=True)
        else:
            st.info("No activity yet.")
    with right:
        st.markdown("### User Summary")
        summary_df = pd.DataFrame(summary)
        if not summary_df.empty:
            summary_df.rename(
                columns={
                    "actor": "User",
                    "actor_role": "Role",
                    "action_count": "Actions",
                    "total_units": "Units",
                    "total_packets": "Packets",
                    "total_loose": "Loose",
                },
                inplace=True,
            )
            st.dataframe(summary_df, use_container_width=True, hide_index=True)
        else:
            st.info("No user summary available.")


if __name__ == "__main__":
    run_app()
