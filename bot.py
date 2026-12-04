
import os
import logging
import asyncio
import hmac
import hashlib
import json
import csv
import sqlite3
import uuid
from io import BytesIO, StringIO
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import urlparse, quote
from database_config import resolve_database_path, database_storage_status
from admin_routing import resolve_admin_route
from customer_tracking import should_track_customer
from customer_tracking import ensure_customer_indexes, ensure_interaction_indexes, backfill_customer_timestamps, backfill_interaction_timestamps, ensure_interaction_schema, ensure_customer_schema
from customer_tracking import get_customer_registration_counts
from invoice_reuse import find_reusable_invoice
from invoice_reminders import (
    REMINDER_COUNT,
    REMINDER_INTERVAL_SECONDS,
    claim_due_invoice_reminder,
    complete_invoice_reminder,
    defer_invoice_reminder,
    ensure_invoice_reminder_schema,
    invoice_reminder_claim_is_active,
    mark_invoice_reminder_delivery_unknown,
    schedule_invoice_reminders,
    stop_invoice_reminders,
    stop_invoice_reminders_for_provider_status,
)

import aiohttp
from aiohttp import web

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    CopyTextButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from telegram.constants import KeyboardButtonStyle
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    TypeHandler,
    ContextTypes,
    filters,
)

# =====================================
# CONFIGURACION
# =====================================

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ADMIN_BOT_TOKEN = os.getenv("ADMIN_BOT_TOKEN")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "5864523026")
BOT_OWNER_ID = "5864523026"
WOLVPAY_API_KEY = os.getenv("WOLVPAY_API_KEY")
WOLVPAY_WEBHOOK_SECRET = os.getenv("WOLVPAY_WEBHOOK_SECRET")
WOLVPAY_API_URL = "https://wolvpay.com/api/v1"
DATABASE_PATH = resolve_database_path()

# Serializa recargas del mismo usuario dentro del proceso del bot.
_WALLET_TOPUP_LOCKS = {}


def get_wallet_topup_lock(telegram_id):
    key = int(telegram_id)
    lock = _WALLET_TOPUP_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _WALLET_TOPUP_LOCKS[key] = lock
    return lock

GROUP_LINK = "https://t.me/+slI1SJL6HIQ4Nzcx"
ADMIN_PANEL_PHOTO_URL = "https://i.ibb.co/mFzByN0p/Transform-this-image-into-a-1e85576e-2-K.jpg"
# Imagen oficial que recibe el cliente al enviar una alerta desde el panel admin.
CUSTOMER_ALERT_IMAGE_URL = "https://i.ibb.co/L3WskDx/Alerta.jpg"

# =====================================
# UTILIDADES DE ADMINISTRACIÓN
# =====================================


def ensure_database_directory():
    """Crea el directorio padre de SQLite si se usa una ruta montada."""
    database_directory = os.path.dirname(os.path.abspath(DATABASE_PATH))
    os.makedirs(database_directory, exist_ok=True)


def insert_demo_bot_invoice(db, invoice_id, telegram_id, amount, product, username):
    """Inserta una factura demo por nombre de columna y tolera esquemas SQLite heredados."""
    db.execute(
        """INSERT INTO demo_bot_invoices
           (invoice_id, telegram_id, amount, product, username, status)
           VALUES (?, ?, ?, ?, ?, 'PENDING')""",
        (invoice_id, telegram_id, amount, product, username),
    )


def verify_database_integrity():
    """Comprueba una base SQLite existente sin crear ni modificar archivos."""
    if not os.path.isfile(DATABASE_PATH):
        logger.info("SQLite database does not exist yet; integrity check deferred until first use.")
        return
    with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
        db.execute("PRAGMA busy_timeout=30000")
        result = db.execute("PRAGMA quick_check").fetchone()
    integrity = str(result[0] if result else "sin resultado").strip().lower()
    if integrity != "ok":
        logger.critical("SQLite integrity check failed for %s: %s", DATABASE_PATH, integrity)
        raise RuntimeError("La base de datos SQLite no superó la comprobación de integridad.")
    logger.info("SQLite integrity check passed for %s.", DATABASE_PATH)

def configure_database_storage():
    """Activa WAL y tiempos de espera para mejorar la convivencia de conexiones SQLite."""
    with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
        db.execute("PRAGMA busy_timeout=30000")
        journal_mode = db.execute("PRAGMA journal_mode=WAL").fetchone()
        db.execute("PRAGMA synchronous=NORMAL")
    mode = str(journal_mode[0] if journal_mode else "unknown").lower()
    logger.info("SQLite storage ready at %s (journal_mode=%s).", DATABASE_PATH, mode)
    if os.getenv("RAILWAY_ENVIRONMENT") and not (
        os.getenv("DATABASE_PATH") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    ):
        logger.warning(
            "Railway is running without DATABASE_PATH or RAILWAY_VOLUME_MOUNT_PATH; "
            "SQLite may be stored on ephemeral service disk. Configure a Railway Volume "
            "and set DATABASE_PATH=/mount/path/unared_payments.sqlite3."
        )


def customer_profile_button(telegram_id, display_name=None, username=None):
    """Abre el perfil público del cliente; usa el enlace interno si no tiene username."""
    label_name = str(display_name or "Telegram").strip()[:32]
    clean_username = str(username or "").strip().lstrip("@")
    profile_url = f"https://t.me/{clean_username}" if clean_username else f"tg://user?id={int(telegram_id)}"
    return InlineKeyboardButton(
        f"👤 Abrir perfil de {label_name}",
        url=profile_url,
    )


def customer_action_rows(telegram_id, display_name=None, username=None):
    """Devuelve acciones administrativas con estilo terminal y sin enlaces inválidos."""
    customer_id = int(telegram_id)
    clean_username = str(username or "").strip().lstrip("@")
    actions = []
    # Telegram rechaza en algunos casos tg://user?id para botones de bots
    # (BUTTON_USER_INVALID). El enlace público por username sí es estable.
    if clean_username:
        actions.append([
            InlineKeyboardButton(
                "👤 IR AL PERFIL",
                url=f"https://t.me/{clean_username}",
            ),
            InlineKeyboardButton(
                "🔔 MANDAR ALERTA",
                callback_data=f"notify_customer:{customer_id}",
            ),
        ])
    else:
        # Sin username no existe un enlace público fiable al perfil.
        actions.append([
            InlineKeyboardButton(
                "🔔 MANDAR ALERTA",
                callback_data=f"notify_customer:{customer_id}",
            ),
        ])
    actions.append([
        InlineKeyboardButton(
            "▣ Ver ficha",
            callback_data=f"customer_details:{customer_id}",
        ),
    ])
    actions.append([
        InlineKeyboardButton(
            "📋 Copiar ID",
            callback_data=f"copy_id:{customer_id}",
        ),
    ])
    return actions


def copy_id_keyboard(telegram_id, display_name=None, username=None):
    """Teclado reutilizable con perfil, alerta e ID copiable."""
    return InlineKeyboardMarkup(
        customer_action_rows(telegram_id, display_name, username)
    )


async def reply_with_copyable_id(query, telegram_id):
    """Muestra el ID en un bloque fácil de seleccionar y copiar en Telegram."""
    await query.message.reply_text(
        "🆔 ID DE TELEGRAM\n\n"
        f"<code>{int(telegram_id)}</code>\n"
        "Mantén pulsado el número para copiarlo.",
        parse_mode="HTML",
    )


async def notify_new_customer(application, user):
    """Notifica al propietario el registro inicial y ofrece perfil y alerta."""
    admin_bot = application.bot_data.get("admin_bot")
    if not admin_bot:
        logger.error("ADMIN_BOT_TOKEN no está inicializado; no se pudo enviar el aviso de nuevo cliente %s.", user.id)
        return
    now = datetime.now(ZoneInfo("America/Santo_Domingo")).strftime("%d/%m/%Y %I:%M %p")
    caption = (
        "💚 UNARED | NUEVO CLIENTE\n\n"
        f"👤 Cliente: {user.full_name or 'Sin nombre'}\n"
        f"📛 Usuario: @{user.username if user.username else 'Sin nombre de usuario'}\n"
        f"🆔 ID Telegram: {user.id}\n"
        f"🕒 Registro: {now}"
    )
    keyboard = copy_id_keyboard(user.id, user.full_name, user.username)
    try:
        await admin_bot.send_message(
            chat_id=int(ADMIN_CHAT_ID),
            text=caption,
            reply_markup=keyboard,
        )
    except Exception:
        logger.exception("Admin Bot no pudo enviar el aviso del nuevo cliente %s; se intentará con el bot principal.", user.id)
        try:
            await application.bot.send_message(
                chat_id=int(ADMIN_CHAT_ID),
                text=caption + "\n\n⚠️ Aviso de respaldo enviado por el bot principal.",
                reply_markup=keyboard,
            )
        except Exception:
            logger.exception("Tampoco se pudo enviar el aviso de nuevo cliente mediante el bot principal.")

# =====================================
# METODO DE PAGO UNARED
# =====================================


async def notify_invoice_pending(
    application, telegram_id, invoice_id, amount, service, table_name,
    send_customer=False, send_admin=True, reminder_number=None, invoice_url=None, admin_details=None
):
    """Send a pending invoice notification and register its reminder sequence once."""
    if reminder_number is None and invoice_url:
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("PRAGMA busy_timeout=20000")
                schedule_invoice_reminders(
                    db, invoice_id, table_name, telegram_id, amount,
                    service, invoice_url,
                )
        except Exception:
            logger.exception("No se pudo programar el recordatorio de la factura %s.", invoice_id)
    customer_delivery_ok = True
    image_url = "https://i.ibb.co/99pb657f/6-D87-B76-C-02-AD-4-AEA-97-EB-DB3409-D6-F803.png"
    customer_rows = []
    if invoice_url:
        customer_rows.append([public_menu_button("🔐 PAGAR FACTURA", url=invoice_url, style="success")])
    customer_rows.extend([
        [
            public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}"),
            public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}", style="success"),
        ],
    ])
    cancel_button_available = (
        reminder_number == REMINDER_COUNT
        and len(f"cancel_invoice:{invoice_id}".encode("utf-8")) <= 64
    )
    if cancel_button_available:
        customer_rows.append([
            public_menu_button(
                "❌ CANCELAR PAGO",
                callback_data=f"cancel_invoice:{invoice_id}",
                style="danger",
            )
        ])
    customer_keyboard = InlineKeyboardMarkup(customer_rows)
    reminder_line = f"🔔 Recordatorio {reminder_number}/3\n\n" if reminder_number else ""
    heading = "💚 RECORDATORIO DE PAGO | UNARED" if reminder_number else "💚 FACTURA CREADA | UNARED"
    cancellation_line = (
        "❌ Si no deseas recibir más avisos, pulsa CANCELAR PAGO. "
        "La factura seguirá activa en WolvPay hasta que venza."
        if cancel_button_available else
        "❌ Si no deseas continuar, no completes el pago. La factura seguirá activa hasta que WolvPay confirme su vencimiento."
    )
    customer_caption = public_terminal_message("INVOICE", (
        f"{heading}\n\n"
        f"{reminder_line}"
        f"🧾 Tu factura de {service} fue creada correctamente.\n"
        "⏳ Estado: Pendiente de pago\n"
        f"💵 Importe: USD {amount}\n"
        f"🔖 Factura: {invoice_id}\n\n"
        "🔐 Tu pago todavía no se ha confirmado.\n"
        "💳 Abre la factura para completar el pago.\n"
        f"{cancellation_line}"
    ))
    admin_caption = (
        "💚 UNARED | NUEVA FACTURA PENDIENTE\n\n"
        f"👤 Cliente ID: {telegram_id}\n"
        f"🛠️ Servicio: {service}\n"
        f"💵 Importe: USD {amount}\n"
        f"🧾 Factura: {invoice_id}\n"
        "⌛️ Estado: PENDIENTE DE PAGO"
        + (f"\n\n{admin_details}" if admin_details else "")
    )
    if send_customer:
        try:
            await application.bot.send_photo(
                chat_id=int(telegram_id),
                photo=image_url,
                caption=customer_caption,
                reply_markup=customer_keyboard,
            )
        except Exception:
            customer_delivery_ok = False
            logger.exception("No se pudo enviar la imagen de pago pendiente al cliente %s.", telegram_id)
    if send_admin:
        invoice_keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔎 Verificar pago", callback_data=f"av:{invoice_id}"),
                InlineKeyboardButton("✅ Pagado (manual)", callback_data=f"ap:{invoice_id}"),
            ],
            [
                InlineKeyboardButton("👤 FICHA", callback_data=f"view_customer:{int(telegram_id)}"),
            ],
            [
                InlineKeyboardButton("🔔 Mandar alerta", callback_data=f"notify_customer:{int(telegram_id)}"),
            ],
        ])
        admin_bot = application.bot_data.get("admin_bot") or application.bot
        if admin_bot:
            try:
                await admin_bot.send_photo(
                    chat_id=int(ADMIN_CHAT_ID), photo=image_url, caption=admin_caption,
                    reply_markup=invoice_keyboard,
                )
            except Exception:
                logger.exception("Admin Bot no pudo enviar la factura %s.", invoice_id)
                try:
                    await application.bot.send_photo(
                        chat_id=int(ADMIN_CHAT_ID),
                        photo=image_url,
                        caption=admin_caption + "\n\n⚠️ Aviso de respaldo enviado por el bot principal.",
                        reply_markup=invoice_keyboard,
                    )
                except Exception:
                    logger.exception("Tampoco se pudo enviar la factura %s mediante el bot principal.", invoice_id)
        else:
            logger.error("Admin Bot no inicializado; no se pudo enviar la factura %s.", invoice_id)
    return customer_delivery_ok


async def invoice_reminder_worker(application):
    """Send up to three provider-verified reminders, three minutes apart."""
    active_provider_statuses = {
        "AWAITING_SELECTION", "AWAITING_PAYMENT",
        "CONFIRMING_PAYMENT", "UNDERPAID",
    }
    while True:
        claim = None
        send_attempted = False
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("PRAGMA busy_timeout=20000")
                claim = claim_due_invoice_reminder(db)

            if claim is None:
                await asyncio.sleep(10)
                continue

            if not WOLVPAY_API_KEY:
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    defer_invoice_reminder(
                        db, claim["invoice_id"], claim["claim_token"],
                        "WOLVPAY_API_KEY is not configured",
                    )
                await asyncio.sleep(10)
                continue

            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{WOLVPAY_API_URL}/invoices/{quote(str(claim['invoice_id']), safe='')}",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    payload = await response.json(content_type=None)
                    status_code = response.status

            if status_code != 200 or not isinstance(payload, dict) or payload.get("success") is False:
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    defer_invoice_reminder(
                        db, claim["invoice_id"], claim["claim_token"],
                        f"WolvPay status lookup failed (HTTP {status_code})",
                    )
                await asyncio.sleep(10)
                continue

            invoice = payload.get("data") or payload
            provider_status = str(invoice.get("status", "")).strip().upper().replace(" ", "_")
            if provider_status == "PAYMENT_DETECTED":
                provider_status = "CONFIRMING_PAYMENT"
            elif provider_status == "PAYMENT_RECEIVED":
                provider_status = "PAID"
            if provider_status in {"PAID", "EXPIRED"}:
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    stop_invoice_reminders_for_provider_status(
                        db, claim["invoice_id"], provider_status,
                    )
                continue

            if provider_status == "CONFIRMING_PAYMENT":
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    ensure_invoice_reminder_schema(db)
                    stop_invoice_reminders_for_provider_status(db, claim["invoice_id"], provider_status)
                continue

            if provider_status not in active_provider_statuses:
                if provider_status:
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        stop_invoice_reminders_for_provider_status(
                            db, claim["invoice_id"], provider_status,
                        )
                else:
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        defer_invoice_reminder(
                            db, claim["invoice_id"], claim["claim_token"],
                            "WolvPay response did not include an invoice status",
                        )
                continue

            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                still_active = invoice_reminder_claim_is_active(
                    db, claim["invoice_id"], claim["claim_token"],
                )
            if not still_active:
                continue

            next_reminder = int(claim["sent_count"]) + 1
            send_attempted = True
            delivered = await notify_invoice_pending(
                application,
                claim["telegram_id"],
                claim["invoice_id"],
                claim["amount"],
                claim["service"],
                claim["table_name"],
                send_customer=True,
                send_admin=False,
                reminder_number=next_reminder,
                invoice_url=claim["invoice_url"],
            )
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                if delivered:
                    completed = complete_invoice_reminder(
                        db, claim["invoice_id"], claim["claim_token"], next_reminder,
                    )
                    if not completed:
                        logger.warning(
                            "Reminder %s was sent but its ledger claim could not be completed.",
                            claim["invoice_id"],
                        )
                        mark_invoice_reminder_delivery_unknown(
                            db, claim["invoice_id"], claim["claim_token"],
                            "Telegram accepted the reminder but ledger completion was not confirmed",
                        )
                else:
                    mark_invoice_reminder_delivery_unknown(
                        db, claim["invoice_id"], claim["claim_token"],
                        "Telegram send failed or delivery outcome was ambiguous",
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Error processing an UnaRed invoice reminder.")
            if claim:
                try:
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        if send_attempted:
                            mark_invoice_reminder_delivery_unknown(
                                db, claim["invoice_id"], claim["claim_token"],
                                f"Reminder send outcome ambiguous: {type(exc).__name__}: {exc}",
                            )
                        else:
                            defer_invoice_reminder(
                                db, claim["invoice_id"], claim["claim_token"],
                                f"{type(exc).__name__}: {exc}",
                            )
                except Exception:
                    logger.exception("Could not release failed invoice reminder claim.")
        await asyncio.sleep(10)


async def reuse_pending_invoice_if_available(message, telegram_id, table_name, service, amount, match_fields=None):
    """Reuses the same unpaid WolvPay checkout until the provider marks it expired."""
    try:
        existing = await find_reusable_invoice(
            DATABASE_PATH, WOLVPAY_API_URL, WOLVPAY_API_KEY,
            table_name, telegram_id, amount, match_fields,
        )
    except Exception:
        logger.exception("No se pudo comprobar la factura pendiente de %s para el cliente %s.", table_name, telegram_id)
        existing = {"state": "blocked", "reason": "lookup_error"}

    if existing is None:
        return False

    if existing.get("state") == "paid":
        await message.reply_text(
            public_terminal_message(
                "PAGO YA REGISTRADO",
                "WolvPay ya registra esta factura como PAGADA.\n"
                "No crearemos otra factura ni solicitaremos un segundo pago.\n\n"
                f"🧾 Factura: {existing.get('invoice_id', 'No disponible')}\n"
                "Si todavía no recibiste la confirmación o entrega, contacta al equipo de UnaRed."
            )
        )
        return True

    if existing.get("state") != "active":
        await message.reply_text(
            public_terminal_message(
                "FACTURA EN REVISIÓN",
                "Ya existe una factura pendiente para esta compra.\n"
                "No generaremos otra para evitar cobros duplicados.\n\n"
                "No pudimos confirmar el estado con WolvPay en este momento. "
                "Vuelve a intentarlo en unos minutos o contacta al equipo de UnaRed."
            )
        )
        return True

    invoice_id = existing["invoice_id"]
    invoice_url = existing["invoice_url"]
    # Cubre facturas antiguas creadas antes del sistema de recordatorios.
    # INSERT OR IGNORE conserva una solicitud previa del cliente para detener avisos.
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute("PRAGMA busy_timeout=20000")
            schedule_invoice_reminders(
                db, invoice_id, table_name, telegram_id, amount,
                service, invoice_url,
            )
    except Exception:
        logger.exception("No se pudo asegurar el recordatorio de la factura reutilizada %s.", invoice_id)
    expires_line = (
        f"\n⏳ Vence: {existing['expires_at']}"
        if existing.get("expires_at") else
        "\n⏳ Vigencia: hasta que WolvPay marque la factura como expirada (24 horas)."
    )
    await message.reply_text(
        public_terminal_message(
            "FACTURA ACTIVA",
            "Ya tienes una factura pendiente para esta misma compra.\n"
            "Reutilizamos la factura existente; no se creó otra.\n\n"
            f"🛠️ Servicio: {service}\n"
            f"💵 Importe: US${amount}\n"
            f"🧾 Factura: {invoice_id}"
            f"{expires_line}\n\n"
            "Puedes continuar el pago desde el mismo enlace."
        ),
        reply_markup=InlineKeyboardMarkup([
            [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url, style="success")],
            [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
            [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
        ]),
    )
    return True


async def notify_admin_coin_selected(application, telegram_id, service, coin):
    """Notify the admin panel when a customer selects a WolvPay payment currency."""
    coin_labels = {
        "btc": "Bitcoin (BTC)",
        "trc20_usdt": "USDT (TRC20)",
        "ltc": "Litecoin (LTC)",
        "bch": "Bitcoin Cash (BCH)",
        "eth": "Ethereum (ETH)",
        "trx": "TRON (TRX)",
    }
    admin_bot = application.bot_data.get("admin_bot") or application.bot
    try:
        await admin_bot.send_message(
            chat_id=int(ADMIN_CHAT_ID),
            text=(
                "💚 UNARED | CLIENTE SELECCIONÓ MONEDA\n\n"
                f"👤 Cliente Telegram ID: {int(telegram_id)}\n"
                f"🛠️ Servicio: {service}\n"
                f"💳 Moneda elegida: {coin_labels.get(coin, str(coin).upper())}\n"
                "⌛ Estado: preparando factura WolvPay."
            ),
        )
    except Exception:
        logger.exception("No se pudo notificar al panel la selección de moneda para %s.", telegram_id)


# =====================================
# REGISTRO
# =====================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# Evita que httpx registre URLs de Telegram que contienen el token del bot.
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# =====================================
# BANCOS
# =====================================

BANKS = {
    "citi": "Citi",
    "citizens": "Citizens Bank",
    "boa": "Bank of America",
    "chase": "JPMorgan Chase",
    "discover": "Discover Bank",
    "capital": "Capital One",
    "navy": "Navy Federal Credit Union",
    "pnc": "PNC Bank",
    "dcu": "DCU",
    "santander": "Santander",
    "regions": "Regions Bank",
    "truist": "Truist Bank",
    "wells": "Wells Fargo",
}

# =====================================
# OTROS SERVICIOS
# =====================================

REMITTANCE_APPS = {
    "remitly": "Remitly",
    "western": "Western Union",
    "taptap": "TapTap",
    "paypal": "PayPal",
    "moneygram": "MoneyGram",
    "boss": "Boss Money",
    "ria": "Ria",
}

PAYMENT_TYPES = {
    "house": "Pago de casa",
    "car": "Pago de carro",
    "phone": "Pago de teléfono",
    "card": "Pago de tarjeta",
    "loan": "Pago de préstamo",
    "light": "Pago de luz",
}

TOOLS = {
    "line": "Línea virtual para uso legítimo",
    "auth": "Soporte de autenticación y seguridad",
    "ssn_info": "Orientación sobre SSN y protección de identidad",
    "giftcards": "Tarjetas de regalo y pagos autorizados",
    "edit_upload": "Editar y subir documentos o papeles",
    "profiles": "Perfiles y configuración de perfiles",
}

# =====================================
# BOTONES AUXILIARES
# =====================================

def public_menu_button(text, callback_data=None, url=None, style=None):
    """Botón público con lenguaje visual retro-terminal y acentos de acción."""
    label = str(text or "").strip()
    action = str(callback_data or "").lower()
    label_lower = label.lower()
    if style is None and any(
        token in action or token in label_lower
        for token in ("cancel", "delete", "reject", "remove", "decline", "cancelar", "eliminar", "rechazar")
    ):
        style = "danger"
    elif style is None and any(
        token in action
        for token in ("_pay", "buy", "purchase", "confirm", "_done", "_request", "_submit", "order", "accept", "approve")
    ):
        style = "success"
    if label and not label[:1].isdigit() and label not in ("⌫",):
        if "volver" in label.lower():
            label = "◂ " + label
        elif label.startswith(("▸", "◂", "⌁", "▣", "◉", "⚡")):
            pass
        else:
            label = "▸ " + label
    return InlineKeyboardButton(
        text=label,
        callback_data=callback_data,
        url=url,
        style=style,
    )

def public_terminal_message(module, body):
    """Enmarca mensajes de atención pública con la identidad retro-terminal de UnaRed."""
    module_label = str(module or "SYSTEM").strip().upper()[:16]
    return (
        "╔════════════════════════════╗\n"
        f"║ UNARED // {module_label:<16} ║\n"
        "╚════════════════════════════╝\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        + str(body or "").strip()
        + "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )


def more_button(service_id):
    return [
        public_menu_button(
            "ℹ️ Necesito saber de la Vuelta",
            callback_data=f"more_{service_id}",
        )
    ]


def back_button(destination="menu_home"):
    return [
        public_menu_button(
            "⬅️ Volver al menú principal",
            callback_data=destination,
        )
    ]


# =====================================
# MODO DIGITAL - MUSICA
# =====================================

def compact_music_button_label(title, performer):
    """Mantiene los nombres legibles en los botones del catálogo musical."""
    def compact(value, limit):
        value = " ".join(str(value or "").split())
        if len(value) <= limit:
            return value
        shortened = value[:limit - 1].rsplit(" ", 1)[0].rstrip(" ,.-")
        return (shortened or value[:limit - 1]) + "…"

    title_label = compact(title, 30)
    performer_label = compact(performer, 18) or "UnaRed Digital"
    return f"🎧 {title_label} · {performer_label}"


def digital_music_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("🎧 Escuchar música", callback_data="music_catalog")],
        [public_menu_button("📥 Enviar una canción", callback_data="music_submit")],
        back_button(),
    ])


async def remove_previous_digital_message(message):
    """Retira la pantalla anterior solo después de enviar correctamente la nueva."""
    try:
        await message.delete()
    except Exception:
        logger.debug("No se pudo retirar la pantalla anterior de Modo Digital.", exc_info=True)


# =====================================
# MENU PRINCIPAL
# =====================================

def main_menu(user=None):
    keyboard = [
        [
            public_menu_button(
                "🏦 Bancos",
                callback_data="menu_banks",
            ),
        ],
        [
            public_menu_button(
                "💸 Remesas",
                callback_data="remesas",
            ),
            public_menu_button(
                "💡 Pago de servicios",
                callback_data="pagos",
            ),
        ],
        [
            public_menu_button(
                "🛒 Amazon",
                callback_data="amazon",
            ),
            public_menu_button(
                "🍏 Apple",
                callback_data="apple",
            ),
        ],
        [
            public_menu_button(
                "✈️ Vuelos",
                callback_data="vuelos",
            ),
            public_menu_button(
                "📟 Modo Digital",
                callback_data="digital",
            ),
        ],
        [
            public_menu_button(
                "💻ＨＥＲＲＡＭＩＥＮＴＡＳ💸",
                callback_data="menu_tools",
                style="success",
            ),
        ],
        [
            public_menu_button(
                "🥷🏻𝐌𝐈 𝐏𝐄𝐑𝐅𝐈𝐋",
                callback_data="my_profile",
                
            ),
        ],
        [
            public_menu_button(
                "💚 Ser Parte de UnaRed",
                url=GROUP_LINK,
                style="success",
            )
        ],
    ]

    # El acceso al panel solo aparece para las cuentas autorizadas.
    if is_admin(user):
        keyboard.append([
            public_menu_button(
                "⚙️ Panel de administración",
                url="https://t.me/Unaredadminbot?start=admin_panel",
            )
        ])

    return InlineKeyboardMarkup(keyboard)


# =====================================
# MENU DE BANCOS
# =====================================

def banks_menu():
    # JPMorgan Chase destacado arriba; los demás bancos en dos columnas.
    keyboard = [
        [public_menu_button("🏆 JPMorgan Chase", callback_data="bank_chase")],
        [
            public_menu_button("🏦 Bank of America", callback_data="bank_boa"),
            public_menu_button("🏦 Wells Fargo", callback_data="bank_wells"),
        ],
        [
            public_menu_button("🏦 Citibank", callback_data="bank_citi"),
            public_menu_button("🏦 Capital One", callback_data="bank_capital"),
        ],
        [
            public_menu_button("🏦 Navy Federal", callback_data="bank_navy"),
            public_menu_button("🏦 PNC Bank", callback_data="bank_pnc"),
        ],
        [
            public_menu_button("🏦 Discover Bank", callback_data="bank_discover"),
            public_menu_button("🏦 Truist Bank", callback_data="bank_truist"),
        ],
        [
            public_menu_button("🏦 Citizens Bank", callback_data="bank_citizens"),
            public_menu_button("🏦 Santander", callback_data="bank_santander"),
        ],
        [
            public_menu_button("🏦 Regions Bank", callback_data="bank_regions"),
            public_menu_button("🏦 DCU", callback_data="bank_dcu"),
        ],
        more_button("banks"),
        back_button(),
    ]
    return InlineKeyboardMarkup(keyboard)


# =====================================
# SERVICIOS DE CADA BANCO
# =====================================

def bank_services_menu(bank_id):
    keyboard = [
        [public_menu_button("💬 Consultar servicios", url="https://t.me/flowmontana777")],
        back_button("menu_banks"),
    ]
    return InlineKeyboardMarkup(keyboard)


def bank_limit_keyboard():
    return InlineKeyboardMarkup([
        [public_menu_button("1", callback_data="banklimit_1"), public_menu_button("2", callback_data="banklimit_2"), public_menu_button("3", callback_data="banklimit_3")],
        [public_menu_button("4", callback_data="banklimit_4"), public_menu_button("5", callback_data="banklimit_5"), public_menu_button("6", callback_data="banklimit_6")],
        [public_menu_button("7", callback_data="banklimit_7"), public_menu_button("8", callback_data="banklimit_8"), public_menu_button("9", callback_data="banklimit_9")],
        [public_menu_button("⌫", callback_data="banklimit_back"), public_menu_button("0", callback_data="banklimit_0"), public_menu_button("Confirmar", callback_data="banklimit_done")],
    ])


# =====================================
# MENU AMAZON
# =====================================

def amazon_menu():
    keyboard = [
        [
            public_menu_button(
                "🛒 Tengo Amazon",
                callback_data="amazon_have",
            )
        ],
        [
            public_menu_button(
                "📞 Agendar Llamada!",
                url="https://t.me/flowmontana777",
            )
        ],
        more_button("amazon"),
        back_button(),
    ]

    return InlineKeyboardMarkup(keyboard)


# =====================================
# MENU APPLE
# =====================================

def apple_menu():
    keyboard = [
        [public_menu_button("🍎 Tengo Apple", callback_data="apple_have")],
        [public_menu_button("ℹ️ Necesito saber más", callback_data="apple_info")],
        [public_menu_button("📞 Agendar Llamada!", url="https://t.me/flowmontana777")],
        back_button(),
    ]
    return InlineKeyboardMarkup(keyboard)


# =====================================
# MENU DE VUELOS
# =====================================

def flights_menu():
    keyboard = [
        [
            public_menu_button(
                "✈️ Quiero solicitar un vuelo",
                callback_data="flight_request",
            )
        ],
        [
            public_menu_button(
                "ℹ️ Necesito más información",
                callback_data="more_flights",
            )
        ],
        back_button(),
    ]

    return InlineKeyboardMarkup(keyboard)


# =====================================
# MENU DE ENVIOS Y REMESAS
# =====================================

def remittances_menu():
    keyboard = [
        [public_menu_button("Remitly", callback_data="remit_remitly")],
        [public_menu_button("Western Union", callback_data="remit_western")],
        [public_menu_button("TapTap", callback_data="remit_taptap")],
        [public_menu_button("PayPal", callback_data="remit_paypal")],
        [public_menu_button("MoneyGram", callback_data="remit_moneygram")],
        [public_menu_button("Boss Money", callback_data="remit_boss")],
        [public_menu_button("Ria", callback_data="remit_ria")],
        more_button("remesas"),
        back_button(),
    ]

    return InlineKeyboardMarkup(keyboard)


def remittance_options_menu(app_id):
    keyboard = [
        [public_menu_button("Obtener", callback_data=f"remit_action_{app_id}_obtener")],
        [public_menu_button("Historial", callback_data=f"remit_action_{app_id}_historial")],
        back_button("remesas"),
    ]
    return InlineKeyboardMarkup(keyboard)


def dayler_payment_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("💳 Pagar US$150", callback_data="dayler_pay")]
    ])


def dayler_coin_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("₿ Bitcoin (BTC)", callback_data="dayler_coin_btc")],
        [public_menu_button("₮ USDT (TRC20)", callback_data="dayler_coin_trc20_usdt")],
        [public_menu_button("Ł Litecoin (LTC)", callback_data="dayler_coin_ltc")],
        [public_menu_button("₿ Bitcoin Cash (BCH)", callback_data="dayler_coin_bch")],
        [public_menu_button("Ξ Ethereum (ETH)", callback_data="dayler_coin_eth")],
        [public_menu_button("🔴 TRON (TRX)", callback_data="dayler_coin_trx")],
        [public_menu_button("⬅️ Volver", callback_data="menu_tools")],
    ])


def pyp_coin_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("₿ Bitcoin (BTC)", callback_data="pyp_coin_btc")],
        [public_menu_button("₮ USDT (TRC20)", callback_data="pyp_coin_trc20_usdt")],
        [public_menu_button("Ł Litecoin (LTC)", callback_data="pyp_coin_ltc")],
        [public_menu_button("₿ Bitcoin Cash (BCH)", callback_data="pyp_coin_bch")],
        [public_menu_button("Ξ Ethereum (ETH)", callback_data="pyp_coin_eth")],
        [public_menu_button("🔴 TRON (TRX)", callback_data="pyp_coin_trx")],
        [public_menu_button("⬅️ Volver", callback_data="menu_tools")],
    ])


def pages_coin_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("₿ Bitcoin (BTC)", callback_data="pages_coin_btc")],
        [public_menu_button("₮ USDT (TRC20)", callback_data="pages_coin_trc20_usdt")],
        [public_menu_button("Ł Litecoin (LTC)", callback_data="pages_coin_ltc")],
        [public_menu_button("₿ Bitcoin Cash (BCH)", callback_data="pages_coin_bch")],
        [public_menu_button("Ξ Ethereum (ETH)", callback_data="pages_coin_eth")],
        [public_menu_button("🔴 TRON (TRX)", callback_data="pages_coin_trx")],
        [public_menu_button("⬅️ Volver al catálogo", callback_data="tool_pages")],
    ])


def icloud_coin_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("₿ Bitcoin (BTC)", callback_data="icloud_coin_btc")],
        [public_menu_button("₮ USDT (TRC20)", callback_data="icloud_coin_trc20_usdt")],
        [public_menu_button("Ł Litecoin (LTC)", callback_data="icloud_coin_ltc")],
        [public_menu_button("₿ Bitcoin Cash (BCH)", callback_data="icloud_coin_bch")],
        [public_menu_button("Ξ Ethereum (ETH)", callback_data="icloud_coin_eth")],
        [public_menu_button("🔴 TRON (TRX)", callback_data="icloud_coin_trx")],
        [public_menu_button("⬅️ Volver a Perfiles", callback_data="tool_icloud")],
    ])

def loans_coin_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("₿ Bitcoin (BTC)", callback_data="loans_coin_btc")],
        [public_menu_button("₮ USDT (TRC20)", callback_data="loans_coin_trc20_usdt")],
        [public_menu_button("Ł Litecoin (LTC)", callback_data="loans_coin_ltc")],
        [public_menu_button("₿ Bitcoin Cash (BCH)", callback_data="loans_coin_bch")],
        [public_menu_button("Ξ Ethereum (ETH)", callback_data="loans_coin_eth")],
        [public_menu_button("🔴 TRON (TRX)", callback_data="loans_coin_trx")],
        [public_menu_button("⬅️ Volver a Perfiles", callback_data="tool_loans")],
    ])


def edit_upload_coin_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("₿ Bitcoin (BTC)", callback_data="edit_upload_coin_btc")],
        [public_menu_button("₮ USDT (TRC20)", callback_data="edit_upload_coin_trc20_usdt")],
        [public_menu_button("Ł Litecoin (LTC)", callback_data="edit_upload_coin_ltc")],
        [public_menu_button("₿ Bitcoin Cash (BCH)", callback_data="edit_upload_coin_bch")],
        [public_menu_button("Ξ Ethereum (ETH)", callback_data="edit_upload_coin_eth")],
        [public_menu_button("🔴 TRON (TRX)", callback_data="edit_upload_coin_trx")],
        [public_menu_button("⬅️ Volver al servicio", callback_data="tool_edit_upload")],
    ])


def bill_amount_keyboard():
    return InlineKeyboardMarkup([
        [public_menu_button("1", callback_data="bill_digit_1"), public_menu_button("2", callback_data="bill_digit_2"), public_menu_button("3", callback_data="bill_digit_3")],
        [public_menu_button("4", callback_data="bill_digit_4"), public_menu_button("5", callback_data="bill_digit_5"), public_menu_button("6", callback_data="bill_digit_6")],
        [public_menu_button("7", callback_data="bill_digit_7"), public_menu_button("8", callback_data="bill_digit_8"), public_menu_button("9", callback_data="bill_digit_9")],
        [public_menu_button("⌫", callback_data="bill_backspace"), public_menu_button("0", callback_data="bill_digit_0"), public_menu_button("Confirmar", callback_data="bill_amount_done")],
    ])


def bill_coin_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("₿ Bitcoin (BTC)", callback_data="bill_coin_btc")],
        [public_menu_button("₮ USDT (TRC20)", callback_data="bill_coin_trc20_usdt")],
        [public_menu_button("Ł Litecoin (LTC)", callback_data="bill_coin_ltc")],
        [public_menu_button("₿ Bitcoin Cash (BCH)", callback_data="bill_coin_bch")],
        [public_menu_button("Ξ Ethereum (ETH)", callback_data="bill_coin_eth")],
        [public_menu_button("🔴 TRON (TRX)", callback_data="bill_coin_trx")],
        [public_menu_button("⬅️ Volver", callback_data="bill_pay")],
    ])


def bot_catalog_menu():
    return InlineKeyboardMarkup([
        [public_menu_button("🤖 BOT OTP", callback_data="botproduct_otp")],
        [public_menu_button("🤖 BOT SSN", callback_data="botproduct_ssn")],
        [public_menu_button("🤖 BOT BIN", callback_data="botproduct_check")],
        [public_menu_button("🤖 BOT LICENCIA", callback_data="botproduct_template")],
        [public_menu_button("🤖 BOT CHECK", callback_data="botproduct_coming1")],
        [public_menu_button("🤖 BOT EXTRATO", callback_data="botproduct_statement")],
        back_button("menu_tools"),
    ])


# =====================================
# MENU DE PAGOS
# =====================================

def bills_menu():
    keyboard = [
        [
            public_menu_button(
                "💳 Quiero pagar",
                callback_data="bill_pay",
            )
        ],
        [public_menu_button("ℹ️ MÁS INFORMACIÓN", url="https://t.me/flowmontana777")],
        back_button(),
    ]

    return InlineKeyboardMarkup(keyboard)


# =====================================
# TIPOS DE PAGOS
# =====================================

def payment_types_menu():
    keyboard = [
        [public_menu_button("🏠 Casa", callback_data="pay_house")],
        [public_menu_button("🚗 Carro", callback_data="pay_car")],
        [public_menu_button("📱 Teléfono", callback_data="pay_phone")],
        [public_menu_button("💳 Tarjeta", callback_data="pay_card")],
        [public_menu_button("💰 Préstamo", callback_data="pay_loan")],
        [public_menu_button("💡 Luz", callback_data="pay_light")],
        more_button("pagos"),
        back_button("pagos"),
    ]

    return InlineKeyboardMarkup(keyboard)


# =====================================
# MENU DE HERRAMIENTAS
# =====================================

def tools_menu():
    keyboard = [
        # Servicios principales en filas completas.
        [public_menu_button("📞 LÍNEA DAYLER", callback_data="tool_dayler", style="success")],
        [public_menu_button("🗂️ PÁGINAS WEB CC", callback_data="tool_pages", style="primary")],
        [public_menu_button("🤖 COMPRAR BOT", callback_data="tool_bots", style="success")],
        [
            public_menu_button("👤 Perfiles", callback_data="tool_profiles"),
            public_menu_button("📄 Papeles", callback_data="edit_buy_paper"),
        ],
        [
            public_menu_button("🧭 Ruta & Cuenta", callback_data="tool_route_account"),
            public_menu_button("⏳ PRÓXIMAMENTE", callback_data="bot_coming_soon_1"),
        ],
        [public_menu_button("💵 Método PyP", callback_data="tool_pyp")],
        [public_menu_button("📝 EDITAR / SUBIR", callback_data="tool_edit_upload")],
        more_button("tools"),
        back_button(),
    ]
    return InlineKeyboardMarkup(keyboard)


# =====================================
# RUTA & CUENTA - BANCOS DE ESTADOS UNIDOS
# =====================================

def route_account_menu():
    keyboard = [
        [
            public_menu_button("🏦 Chase", callback_data="route_bank_chase"),
            public_menu_button("🏦 Bank of America", callback_data="route_bank_boa"),
        ],
        [
            public_menu_button("🏦 Wells Fargo", callback_data="route_bank_wells"),
            public_menu_button("🏦 Citibank", callback_data="route_bank_citi"),
        ],
        [
            public_menu_button("🏦 Capital One", callback_data="route_bank_capital"),
            public_menu_button("🏦 PNC Bank", callback_data="route_bank_pnc"),
        ],
        [
            public_menu_button("🏦 Navy Federal", callback_data="route_bank_navy"),
            public_menu_button("🏦 Discover Bank", callback_data="route_bank_discover"),
        ],
        [
            public_menu_button("🏦 Truist", callback_data="route_bank_truist"),
            public_menu_button("🏦 Citizens Bank", callback_data="route_bank_citizens"),
        ],
        [
            public_menu_button("🏦 Regions Bank", callback_data="route_bank_regions"),
            public_menu_button("🏦 DCU", callback_data="route_bank_dcu"),
        ],
        [public_menu_button("🔎 ROUTING NUMBERS", url="https://t.me/flowmontana777")],
        back_button("menu_tools"),
    ]
    return InlineKeyboardMarkup(keyboard)


def route_account_bank_name(bank_id):
    names = {
        "chase": "JPMorgan Chase",
        "boa": "Bank of America",
        "wells": "Wells Fargo",
        "citi": "Citibank",
        "capital": "Capital One",
        "pnc": "PNC Bank",
        "navy": "Navy Federal Credit Union",
        "discover": "Discover Bank",
        "truist": "Truist Bank",
        "citizens": "Citizens Bank",
        "regions": "Regions Bank",
        "dcu": "DCU",
    }
    return names.get(bank_id)


# =====================================
# SOLICITAR DETALLES
# =====================================

async def ask_for_details(query, context, service):
    context.user_data["service"] = service
    context.user_data["waiting_detail"] = True

    await query.message.reply_text(
        public_terminal_message(
            "SOLICITUD // TERMINAL",
            f"MÓDULO: {service}\n\n"
            "Escribe qué necesitas y nuestro equipo recibirá tu solicitud.\n\n"
            "Usa /cancel para cancelar."
        )
    )



# =====================================
# PANEL PRIVADO UNARED
# =====================================
INVOICE_TABLES = ("bill_invoices", "dayler_invoices", "pyp_invoices", "demo_bot_invoices", "pages_invoices", "icloud_invoices", "loans_invoices", "edit_upload_invoices", "ssn_assistance_invoices", "wallet_topup_invoices", "bank_statement_invoices")


def get_paid_customer_counts(db):
    """Devuelve compras confirmadas por cliente usando solo tablas de facturas existentes."""
    paid_counts = {}
    for table in INVOICE_TABLES:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not exists:
            continue
        columns = {row[1] for row in db.execute("PRAGMA table_info(" + table + ")")}
        if not {"telegram_id", "status"}.issubset(columns):
            continue
        for telegram_id, count in db.execute(
            "SELECT telegram_id, COUNT(*) FROM " + table +
            " WHERE UPPER(TRIM(COALESCE(status, '')))='PAID' GROUP BY telegram_id"
        ).fetchall():
            try:
                telegram_id = int(telegram_id)
                paid_counts[telegram_id] = paid_counts.get(telegram_id, 0) + int(count)
            except (TypeError, ValueError):
                continue
    return paid_counts


def ensure_invoice_delivery_schema(db):
    """Migra el registro de entregas conservando todos los registros históricos."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS invoice_delivery_status (
            invoice_id TEXT PRIMARY KEY,
            telegram_id INTEGER NOT NULL,
            delivered_by INTEGER NOT NULL,
            delivered_at TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'SENT',
            attempted_at TEXT,
            last_error TEXT
        )
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(invoice_delivery_status)")}
    if "status" not in columns:
        db.execute("ALTER TABLE invoice_delivery_status ADD COLUMN status TEXT NOT NULL DEFAULT 'SENT'")
    if "attempted_at" not in columns:
        db.execute("ALTER TABLE invoice_delivery_status ADD COLUMN attempted_at TEXT")
    if "last_error" not in columns:
        db.execute("ALTER TABLE invoice_delivery_status ADD COLUMN last_error TEXT")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_invoice_delivery_customer_status "
        "ON invoice_delivery_status(telegram_id, status)"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS invoice_delivery_attempts (
            attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
            invoice_id TEXT NOT NULL,
            telegram_id INTEGER NOT NULL,
            delivered_by INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'SENDING',
            attempted_at TEXT NOT NULL,
            finished_at TEXT,
            last_error TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_invoice_delivery_attempts_invoice ON invoice_delivery_attempts(invoice_id, attempt_id)")
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_invoice_delivery_reserve
        AFTER INSERT ON invoice_delivery_status
        WHEN NEW.status='SENT' AND NEW.delivered_at <> ''
        BEGIN
            UPDATE invoice_delivery_status
            SET status='SENDING', attempted_at=NEW.delivered_at, delivered_at='', last_error=NULL
            WHERE invoice_id=NEW.invoice_id;
        END
    """)


def reserve_invoice_delivery(db, invoice_id, telegram_id, delivered_by):
    """Reserva solo cuando el ID identifica una única factura pagada en todo el sistema."""
    resolved, resolve_error = resolve_invoice_source(db, invoice_id)
    if not resolved:
        logger.warning(
            "Entrega bloqueada por identidad de factura no única: invoice_id=%s telegram_id=%s motivo=%s",
            str(invoice_id)[:120], telegram_id, resolve_error,
        )
        return False
    source_table, source_invoice = resolved
    if str(source_invoice.get("status") or "").upper() != "PAID":
        logger.warning(
            "Entrega bloqueada porque la factura única no está pagada: invoice_id=%s",
            str(invoice_id)[:120],
        )
        return False
    try:
        source_telegram_id = int(source_invoice.get("telegram_id"))
        requested_telegram_id = int(telegram_id)
    except (TypeError, ValueError):
        return False
    if source_telegram_id != requested_telegram_id:
        logger.warning(
            "Entrega bloqueada: el ID de factura pertenece a otro cliente. invoice_id=%s",
            str(invoice_id)[:120],
        )
        return False
    ensure_invoice_delivery_schema(db)
    now = datetime.now(ZoneInfo("America/Santo_Domingo")).isoformat(timespec="seconds")
    existing = db.execute(
        "SELECT status FROM invoice_delivery_status WHERE invoice_id=?",
        (str(invoice_id),),
    ).fetchone()
    if existing:
        if str(existing[0] or "").upper() != "RETRY_READY":
            return False
        cursor = db.execute(
            """UPDATE invoice_delivery_status
               SET status='SENDING', telegram_id=?, delivered_by=?,
                   attempted_at=?, delivered_at='', last_error=NULL
               WHERE invoice_id=? AND status='RETRY_READY'""",
            (int(telegram_id), int(delivered_by), now, str(invoice_id)),
        )
        if cursor.rowcount != 1:
            return False
    else:
        cursor = db.execute(
            """INSERT OR IGNORE INTO invoice_delivery_status
               (invoice_id, telegram_id, delivered_by, delivered_at)
               VALUES (?, ?, ?, ?)""",
            (str(invoice_id), int(telegram_id), int(delivered_by), now),
        )
        if cursor.rowcount != 1:
            return False
    db.execute(
        """INSERT INTO invoice_delivery_attempts
           (invoice_id, telegram_id, delivered_by, status, attempted_at)
           VALUES (?, ?, ?, 'SENDING', ?)""",
        (str(invoice_id), int(telegram_id), int(delivered_by), now),
    )
    return True


def delivery_review_keyboard(invoice_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "🔎 REVISAR / AUTORIZAR REINTENTO",
            callback_data=f"delivery_review:{invoice_id}",
        )
    ]])


def delivery_cancel_keyboard(invoice_id, rows=None):
    """Añade la acción administrativa para cancelar una entrega sin tocar el pago."""
    keyboard_rows = list(rows or [])
    keyboard_rows.append([
        InlineKeyboardButton(
            "❌ CANCELAR ENTREGA",
            callback_data=f"cancel_delivery:{invoice_id}",
            style="danger",
        )
    ])
    return InlineKeyboardMarkup(keyboard_rows)


def update_invoice_delivery_status(invoice_id, status, telegram_id, error=None):
    """Actualiza el estado solo para la factura y el cliente de la reserva original."""
    status = str(status).upper()
    if status not in ("SENT", "FAILED", "REVIEW", "SENDING", "RETRY_READY", "CANCELLED"):
        raise ValueError("Estado de entrega no permitido.")
    now = datetime.now(ZoneInfo("America/Santo_Domingo")).isoformat(timespec="seconds")
    safe_error = str(error)[:500] if error else None
    with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
        db.execute("PRAGMA busy_timeout=30000")
        ensure_invoice_delivery_schema(db)
        db.execute(
            """UPDATE invoice_delivery_status
               SET status=?,
                   delivered_at=CASE WHEN ?='SENT' THEN ? ELSE delivered_at END,
                   last_error=?
               WHERE invoice_id=? AND telegram_id=?""",
            (status, status, now, safe_error, str(invoice_id), int(telegram_id)),
        )
        db.execute(
            """UPDATE invoice_delivery_attempts
               SET status=?, finished_at=?, last_error=?
               WHERE attempt_id=(
                   SELECT attempt_id FROM invoice_delivery_attempts
                   WHERE invoice_id=? AND telegram_id=? ORDER BY attempt_id DESC LIMIT 1
               ) AND status='SENDING' AND telegram_id=?""",
            (status, now, safe_error, str(invoice_id), int(telegram_id), int(telegram_id)),
        )


def ensure_admin_delivery_notification_schema(db):
    """Outbox persistente e idempotente para avisos administrativos."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS admin_delivery_notifications (
            invoice_id TEXT PRIMARY KEY,
            telegram_id INTEGER NOT NULL,
            message_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            sent_at TEXT,
            last_error TEXT,
            claimed_at TEXT
        )
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(admin_delivery_notifications)")}
    if "claimed_at" not in columns:
        db.execute("ALTER TABLE admin_delivery_notifications ADD COLUMN claimed_at TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS idx_admin_delivery_notifications_queue ON admin_delivery_notifications(status, next_attempt_at)")


async def notify_admin_delivery_completed(context, invoice_id, telegram_id, product_label):
    """Encola una sola notificación por factura tras confirmar la entrega al cliente."""
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute("PRAGMA busy_timeout=20000")
            ensure_admin_delivery_notification_schema(db)
            customer = db.execute(
                "SELECT username, full_name FROM unared_customers WHERE telegram_id=?",
                (int(telegram_id),),
            ).fetchone()
            username = (customer[0] or "").strip() if customer else ""
            full_name = (customer[1] or "").strip() if customer else ""
            username_line = f"\n🔗 Usuario: @{username}" if username else ""
            message_text = (
                "📦 UNARED | ENTREGA COMPLETADA\n━━━━━━━━━━━━━━━━━━\n\n"
                f"🛍 Producto: {product_label}\n"
                f"👤 Cliente: {full_name or 'Cliente UnaRed'}{username_line}\n"
                f"🆔 Telegram ID: {int(telegram_id)}\n"
                f"🧾 Factura: {invoice_id}\n\n"
                "✅ Estado: ENVIADA AL CLIENTE"
            )
            db.execute(
                """INSERT OR IGNORE INTO admin_delivery_notifications
                   (invoice_id, telegram_id, message_text, status, attempts, next_attempt_at, created_at)
                   VALUES (?, ?, ?, 'PENDING', 0, '', ?)""",
                (str(invoice_id), int(telegram_id), message_text,
                 datetime.now(ZoneInfo("America/Santo_Domingo")).isoformat(timespec="seconds")),
            )
    except Exception:
        logger.exception("No se pudo encolar el aviso administrativo de entrega %s.", invoice_id)


async def admin_delivery_notification_worker(application):
    """Procesa avisos pendientes; no reenvía automáticamente resultados ambiguos."""
    while True:
        claim = None
        try:
            now = datetime.now(ZoneInfo("America/Santo_Domingo")).isoformat(timespec="seconds")
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("PRAGMA busy_timeout=20000")
                ensure_admin_delivery_notification_schema(db)
                db.execute("BEGIN IMMEDIATE")
                # Un proceso interrumpido durante send_message queda en revisión:
                # no se reenvía automáticamente porque Telegram pudo aceptar el aviso.
                db.execute(
                    """UPDATE admin_delivery_notifications
                       SET status='REVIEW', last_error='Proceso interrumpido durante el envío; comprobar el chat administrativo.',
                           claimed_at=NULL
                       WHERE status='SENDING' AND claimed_at < datetime('now', '-5 minutes')"""
                )
                row = db.execute(
                    """SELECT invoice_id, telegram_id, message_text, attempts
                       FROM admin_delivery_notifications
                       WHERE status='PENDING' AND (next_attempt_at='' OR next_attempt_at<=?)
                       ORDER BY created_at LIMIT 1""", (now,)
                ).fetchone()
                if row:
                    changed = db.execute(
                        "UPDATE admin_delivery_notifications SET status='SENDING', attempts=attempts+1, claimed_at=CURRENT_TIMESTAMP WHERE invoice_id=? AND status='PENDING'",
                        (str(row[0]),),
                    ).rowcount
                    if changed == 1:
                        claim = {"invoice_id": str(row[0]), "telegram_id": int(row[1]),
                                 "message_text": str(row[2]), "attempts": int(row[3]) + 1}
                db.commit()
            if claim is None:
                await asyncio.sleep(10)
                continue

            admin_bot = application.bot_data.get("admin_bot") or application.bot
            try:
                await admin_bot.send_message(
                    chat_id=int(ADMIN_CHAT_ID), text=claim["message_text"],
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("👤 VER FICHA DEL CLIENTE", callback_data=f"view_customer:{claim['telegram_id']}")],
                        [InlineKeyboardButton("↗️ PERFIL DE TELEGRAM", url=f"tg://user?id={claim['telegram_id']}")],
                    ]),
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                # BadRequest/RetryAfter indican rechazo; NetworkError/timeout pueden ser ambiguos.
                retryable = type(exc).__name__ in {"BadRequest", "RetryAfter"}
                status = "PENDING" if retryable and claim["attempts"] < 3 else "REVIEW"
                delay = min(300, 30 * (2 ** max(0, claim["attempts"] - 1)))
                next_at = (datetime.now(ZoneInfo("America/Santo_Domingo")) + timedelta(seconds=delay)).isoformat(timespec="seconds") if status == "PENDING" else ""
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    db.execute(
                        "UPDATE admin_delivery_notifications SET status=?, next_attempt_at=?, last_error=?, claimed_at=NULL WHERE invoice_id=? AND status='SENDING'",
                        (status, next_at, f"{type(exc).__name__}: {str(exc)[:400]}", claim["invoice_id"]),
                    )
                logger.exception("Aviso de entrega %s quedó en estado %s.", claim["invoice_id"], status)
            else:
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    db.execute(
                        "UPDATE admin_delivery_notifications SET status='SENT', sent_at=?, last_error=NULL, next_attempt_at='', claimed_at=NULL WHERE invoice_id=? AND status='SENDING'",
                        (datetime.now(ZoneInfo("America/Santo_Domingo")).isoformat(timespec="seconds"), claim["invoice_id"]),
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error en la cola persistente de avisos de entrega.")
        await asyncio.sleep(2)


def resolve_invoice_source(db, invoice_id, telegram_id=None, required_status=None):
    """Resuelve una factura por tabla de origen; nunca elige arbitrariamente entre colisiones."""
    invoice_id = str(invoice_id or "").strip()
    if not invoice_id:
        return None, None
    matches = []
    for table_name in INVOICE_TABLES:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        if not exists:
            continue
        columns = {row[1] for row in db.execute("PRAGMA table_info(" + table_name + ")")}
        if "invoice_id" not in columns:
            continue
        selected = ["invoice_id"]
        if "telegram_id" in columns:
            selected.append("telegram_id")
        if "status" in columns:
            selected.append("status")
        rows = db.execute(
            "SELECT " + ", ".join(selected) + " FROM " + table_name + " WHERE invoice_id=?",
            (invoice_id,),
        ).fetchall()
        for row in rows:
            values = dict(zip(selected, row))
            if telegram_id is not None:
                try:
                    if int(values.get("telegram_id")) != int(telegram_id):
                        continue
                except (TypeError, ValueError):
                    continue
            if required_status is not None and str(values.get("status") or "").upper() != str(required_status).upper():
                continue
            matches.append((table_name, values))
    if len(matches) != 1:
        return None, "NOT_FOUND" if not matches else "AMBIGUOUS"
    return matches[0], None


def ensure_order_tracking_columns(db):
    """Prepara fechas de seguimiento sin alterar facturas ni estados existentes."""
    for table_name in INVOICE_TABLES:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        if not exists:
            continue
        columns = {row[1] for row in db.execute("PRAGMA table_info(" + table_name + ")")}
        if "invoice_id" not in columns:
            continue
        if "created_at" not in columns:
            db.execute(
                "ALTER TABLE " + table_name + " ADD COLUMN created_at TEXT NOT NULL DEFAULT ''"
            )
        trigger_name = "trg_" + table_name + "_created_at"
        db.execute(
            "CREATE TRIGGER IF NOT EXISTS " + trigger_name +
            " AFTER INSERT ON " + table_name +
            " WHEN NEW.created_at IS NULL OR NEW.created_at = ''"
            " BEGIN UPDATE " + table_name +
            " SET created_at = datetime('now', '-4 hours')"
            " WHERE invoice_id = NEW.invoice_id; END"
        )



async def notify_order_status_once(bot, invoice_id, telegram_id, status, message_text):
    """Envía una sola notificación por factura y estado, incluso ante callbacks repetidos."""
    invoice_id = str(invoice_id)
    status = str(status).upper()
    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS order_status_notifications (
                invoice_id TEXT NOT NULL,
                status TEXT NOT NULL,
                telegram_id INTEGER NOT NULL,
                sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (invoice_id, status)
            )
        """)
        cursor = db.execute(
            "INSERT OR IGNORE INTO order_status_notifications (invoice_id, status, telegram_id) VALUES (?, ?, ?)",
            (invoice_id, status, int(telegram_id)),
        )
        if cursor.rowcount != 1:
            return False
    try:
        await bot.send_message(chat_id=int(telegram_id), text=public_terminal_message("ORDER // STATUS", message_text), disable_web_page_preview=True)
        return True
    except Exception:
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute(
                "DELETE FROM order_status_notifications WHERE invoice_id=? AND status=? AND telegram_id=?",
                (invoice_id, status, int(telegram_id)),
            )
        raise

def wolvpay_delivery_keyboard(invoice_id, table_name):
    """Build the correct next-step form after a payment has been confirmed."""
    if table_name == "wallet_topup_invoices":
        return None
    if table_name == "ssn_assistance_invoices":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("⌛️ EN PROCESO", callback_data=f"ssn_process:{invoice_id}")],
            [InlineKeyboardButton("✅ COMPLETAR", callback_data=f"ssn_complete:{invoice_id}")],
        ])

    if table_name == "demo_bot_invoices":
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            row = db.execute(
                "SELECT product FROM demo_bot_invoices WHERE invoice_id=?",
                (invoice_id,),
            ).fetchone()
        product = str(row[0] or "").lower() if row else ""
        choices = {
            "otp": [
                [InlineKeyboardButton("1️⃣ GHOST OTP", callback_data=f"deliver_choice:otp:{invoice_id}:1")],
                [InlineKeyboardButton("2️⃣ WORLD CALL", callback_data=f"deliver_choice:otp:{invoice_id}:2")],
            ],
            "ssn": [
                [InlineKeyboardButton("1️⃣ Forest🌲", callback_data=f"deliver_choice:ssn:{invoice_id}:1")],
                [InlineKeyboardButton("2️⃣ Astra", callback_data=f"deliver_choice:ssn:{invoice_id}:2")],
            ],
            "check": [
                [InlineKeyboardButton("1️⃣ OPCIÓN 1", callback_data=f"deliver_choice:check:{invoice_id}:1")],
                [InlineKeyboardButton("2️⃣ OPCIÓN 2", callback_data=f"deliver_choice:check:{invoice_id}:2")],
            ],
            "template": [
                [InlineKeyboardButton("1️⃣ OPCIÓN 1", callback_data=f"deliver_choice:license:{invoice_id}:1")],
                [InlineKeyboardButton("2️⃣ OPCIÓN 2", callback_data=f"deliver_choice:license:{invoice_id}:2")],
            ],
        }
        if product in choices:
            return InlineKeyboardMarkup(choices[product])

    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📦 ABRIR ENTREGA", callback_data=f"delivered:{invoice_id}")
    ]])


def ensure_wallet_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS unared_wallets (
        telegram_id INTEGER PRIMARY KEY, balance TEXT NOT NULL DEFAULT '0.00',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS unared_wallet_ledger (
        id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER NOT NULL,
        invoice_id TEXT NOT NULL UNIQUE, entry_type TEXT NOT NULL,
        amount TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS wallet_topup_invoices (
        invoice_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL,
        amount TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")

def credit_wallet_topup(db, invoice_id, telegram_id, amount):
    """Acredita una recarga pagada y verificada una sola vez, en la transacción activa."""
    if not db.in_transaction:
        raise RuntimeError("La recarga debe acreditarse dentro de una transacción SQLite.")
    invoice_id = str(invoice_id or "").strip()
    telegram_id = int(telegram_id)
    amount_decimal = Decimal(str(amount)).quantize(Decimal("0.01"))
    if not invoice_id or not amount_decimal.is_finite() or amount_decimal <= 0:
        raise ValueError("Factura o importe de recarga no válido.")

    ensure_wallet_tables(db)
    invoice = db.execute(
        "SELECT telegram_id, amount, status FROM wallet_topup_invoices WHERE invoice_id=?",
        (invoice_id,),
    ).fetchone()
    if not invoice:
        raise ValueError("No existe la factura de recarga.")
    stored_amount = Decimal(str(invoice[1])).quantize(Decimal("0.01"))
    if (
        int(invoice[0]) != telegram_id
        or str(invoice[2] or "").upper() != "PAID"
        or not stored_amount.is_finite()
        or stored_amount != amount_decimal
    ):
        raise ValueError("La factura no coincide con el cliente, el importe o el estado pagado.")

    inserted = db.execute(
        """INSERT OR IGNORE INTO unared_wallet_ledger
           (telegram_id, invoice_id, entry_type, amount)
           VALUES (?, ?, 'TOPUP', ?)""",
        (telegram_id, invoice_id, format(amount_decimal, ".2f")),
    )
    if inserted.rowcount != 1:
        return False
    current = db.execute("SELECT balance FROM unared_wallets WHERE telegram_id=?", (telegram_id,)).fetchone()
    current_balance = Decimal(str(current[0])) if current else Decimal("0.00")
    if not current_balance.is_finite():
        raise ValueError("El saldo actual de la billetera no es válido.")
    new_balance = current_balance + amount_decimal
    db.execute(
        """INSERT INTO unared_wallets (telegram_id, balance) VALUES (?, ?)
           ON CONFLICT(telegram_id) DO UPDATE SET balance=excluded.balance, updated_at=CURRENT_TIMESTAMP""",
        (telegram_id, format(new_balance, ".2f")),
    )
    return True

def get_wallet_balance(db, telegram_id):
    """Devuelve el saldo persistido del cliente sin crear ni modificar tablas."""
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_wallets'"
    ).fetchone()
    if not exists:
        return "0.00"
    row = db.execute(
        "SELECT balance FROM unared_wallets WHERE telegram_id=?",
        (int(telegram_id),),
    ).fetchone()
    try:
        return format(Decimal(str(row[0] if row else "0.00")).quantize(Decimal("0.01")), ".2f")
    except (InvalidOperation, TypeError, ValueError):
        logger.exception("Saldo de billetera inválido para cliente %s.", telegram_id)
        return "0.00"


def wallet_topup_admin_message(username, telegram_id, amount, balance, invoice_id):
    """Construye el aviso administrativo emitido únicamente tras acreditar una recarga."""
    return (
        "💰 FONDO ACREDITADO | UNARED\n\n"
        f"👤 Cliente: {username or 'Sin username público'}\n"
        f"🆔 Telegram ID: {int(telegram_id)}\n"
        f"💵 Saldo acreditado: US${Decimal(str(amount)).quantize(Decimal('0.01')):.2f}\n"
        f"💰 Saldo actual: US${Decimal(str(balance)).quantize(Decimal('0.01')):.2f}\n"
        f"🧾 Factura: {invoice_id}\n"
        "✅ Estado: RECARGA ACREDITADA"
    )


def wallet_topup_admin_keyboard(telegram_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👤 IR AL PERFIL", url=f"tg://user?id={int(telegram_id)}")],
        [InlineKeyboardButton("👥 VER CLIENTES", callback_data="admin_customers")],
    ])


def save_customer(user):
    """Guarda/actualiza al cliente y devuelve True únicamente en su primer registro."""
    if not user or is_admin(user):
        return False
    with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
        db.execute("PRAGMA busy_timeout=30000")
        cursor = db.execute(
            """INSERT OR IGNORE INTO unared_customers (telegram_id, username, full_name)
               VALUES (?, ?, ?)""",
            (user.id, user.username or "", user.full_name or ""),
        )
        is_new = cursor.rowcount == 1
        if not is_new:
            db.execute(
                """UPDATE unared_customers SET username=?, full_name=?,
                   last_seen=CURRENT_TIMESTAMP WHERE telegram_id=?""",
                (user.username or "", user.full_name or "", user.id),
            )
    return is_new

def log_customer_interaction(user, button_key):
    """Registra acciones del cliente sin guardar el contenido de sus mensajes."""
    if not user or not button_key or is_admin(user):
        return

    labels = {
        "menu_banks": "🏦 Bancos",
        "remesas": "💸 Envíos y remesas",
        "pagos": "🧾 Pago de servicios",
        "amazon": "🛒 Amazon",
        "apple": "🍎 Apple",
        "vuelos": "✈️ Vuelos",
        "menu_tools": "💻ＨＥＲＲＡＭＩＥＮＴＡＳ💸",
        "my_profile": "👤 Mi Perfil",
        "digital": "📟 Modo Digital",
        "menu_home": "🏠 Menú principal",
        "bill_pay": "💡 Pago de bill",
        "dayler_pay": "💳 Servicio Dayler",
        "music_catalog": "🎵 Catálogo de música",
        "music_submit": "🎧 Enviar música",
        "tool_edit_upload": "🛠️ Editar y subir",
        "start": "🚀 Inició el bot",
        "message_received": "💬 Envió un mensaje",
    }
    label = labels.get(
        str(button_key),
        "🔘 " + str(button_key).replace("_", " ").strip().capitalize(),
    )

    try:
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            db.execute(
                """INSERT INTO unared_interactions
                   (telegram_id, username, full_name, button_key, button_label, created_at)
                   VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                (
                    int(user.id),
                    user.username or "",
                    user.full_name or "",
                    str(button_key),
                    label,
                ),
            )
    except (sqlite3.Error, TypeError, ValueError):
        # Las estadísticas no deben impedir que el cliente use el menú o los servicios.
        logger.exception(
            "No se pudo registrar la interacción %s del cliente.",
            button_key,
        )

PUBLIC_BOT_MAINTENANCE_CACHE = None


def get_public_bot_maintenance(refresh=False):
    """Lee el interruptor una vez al iniciar y lo mantiene en memoria durante el proceso."""
    global PUBLIC_BOT_MAINTENANCE_CACHE
    if PUBLIC_BOT_MAINTENANCE_CACHE is not None and not refresh:
        return PUBLIC_BOT_MAINTENANCE_CACHE
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=5) as db:
            db.execute("PRAGMA busy_timeout=5000")
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_runtime_settings'"
            ).fetchone()
            if not exists:
                PUBLIC_BOT_MAINTENANCE_CACHE = False
                return False
            row = db.execute(
                "SELECT setting_value FROM unared_runtime_settings WHERE setting_key='public_bot_maintenance'"
            ).fetchone()
            PUBLIC_BOT_MAINTENANCE_CACHE = (
                str(row[0]).strip().lower() in ("1", "true", "on", "enabled") if row else False
            )
            return PUBLIC_BOT_MAINTENANCE_CACHE
    except sqlite3.Error:
        logger.exception("No se pudo consultar el estado de mantenimiento del bot público.")
        # Mantener el último estado conocido; si no existe, permitir acceso para no bloquear ventas.
        return PUBLIC_BOT_MAINTENANCE_CACHE if PUBLIC_BOT_MAINTENANCE_CACHE is not None else False


def set_public_bot_maintenance(enabled, admin_id):
    global PUBLIC_BOT_MAINTENANCE_CACHE
    """Guarda el estado del bot público y quién activó el cambio."""
    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
        db.execute("PRAGMA busy_timeout=20000")
        db.execute("""CREATE TABLE IF NOT EXISTS unared_runtime_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_by TEXT NOT NULL DEFAULT ''
        )""")
        db.execute(
            """INSERT INTO unared_runtime_settings
               (setting_key, setting_value, updated_at, updated_by)
               VALUES ('public_bot_maintenance', ?, CURRENT_TIMESTAMP, ?)
               ON CONFLICT(setting_key) DO UPDATE SET
                 setting_value=excluded.setting_value,
                 updated_at=CURRENT_TIMESTAMP,
                 updated_by=excluded.updated_by""",
            ("1" if enabled else "0", str(admin_id)),
        )
    PUBLIC_BOT_MAINTENANCE_CACHE = bool(enabled)


async def public_bot_maintenance_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Detiene las interacciones privadas del público sin afectar el bot administrador."""
    chat = update.effective_chat
    user = update.effective_user
    if not chat or chat.type != "private" or is_admin(user):
        return
    if not get_public_bot_maintenance():
        return

    if update.callback_query:
        await update.callback_query.answer("UNARED // MANTENIMIENTO ACTIVO", show_alert=True)
    message = update.effective_message
    if message:
        await message.reply_text(
            "╔════════════════════════════╗\n"
            "║       UNARED // SYSTEM     ║\n"
            "╚════════════════════════════╝\n\n"
            "⚠ ACCESO TEMPORALMENTE SUSPENDIDO\n"
            "▸ ESTADO: MANTENIMIENTO ACTIVO\n"
            "▸ MÓDULO: BOT PRINCIPAL\n\n"
            "Estamos actualizando el sistema para ofrecerte una mejor experiencia.\n"
            "Tus solicitudes y compras estarán disponibles cuando el servicio vuelva a estar ONLINE.\n\n"
            "⌁ INTENTA DE NUEVO MÁS TARDE\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        )
    raise ApplicationHandlerStop


def is_admin(user):
    # Únicamente la cuenta propietaria puede ver y usar el panel.
    return bool(user and str(user.id) == BOT_OWNER_ID)


async def publish_channel_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Publica el menú fijo de acceso en el canal oficial de UnaRed."""
    if not is_admin(update.effective_user):
        await update.effective_message.reply_text("⛔ Solo el propietario puede publicar el menú del canal.")
        return

    try:
        bot_info = await context.bot.get_me()
        bot_url = f"https://t.me/{bot_info.username}"
        support_url = "https://t.me/flowmontana777"
        keyboard = InlineKeyboardMarkup([
            [public_menu_button("🤖 ABRIR UNARED", url=bot_url, style="success")],
            [
                public_menu_button("🛒 CATÁLOGO DE SERVICIOS", url=bot_url),
                public_menu_button("💳 COMPRAR", url=bot_url, style="success"),
            ],
            [
                public_menu_button("👤 MI CUENTA", url=bot_url),
                public_menu_button("🆘 SOPORTE", url=support_url),
            ],
            [public_menu_button("📢 ACTUALIZACIONES", url="https://t.me/Una1Red")],
        ])
        await context.bot.send_message(
            chat_id="@Una1Red",
            text=(
                "💚 UNARED | CENTRO OFICIAL\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "Bienvenido a UnaRed. Accede desde aquí a nuestros servicios, "
                "catálogo, compras y asistencia.\n\n"
                "👇 Selecciona una opción:"
            ),
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        await update.effective_message.reply_text(
            "✅ Menú publicado en @Una1Red. Recuerda que el bot debe ser administrador del canal."
        )
    except Exception:
        logger.exception("No se pudo publicar el menú en @Una1Red.")
        await update.effective_message.reply_text(
            "⚠️ No se pudo publicar. Comprueba que el bot sea administrador de @Una1Red y tenga permiso para publicar mensajes."
        )

def admin_dashboard_keyboard(paid_without_delivery=None, delivery_review_count=None, health_alert_count=None):
    # El interruptor controla únicamente el bot público; esta consola permanece operativa.
    maintenance_enabled = get_public_bot_maintenance()
    maintenance_label = (
        "⛔ DESACTIVAR MANTENIMIENTO" if maintenance_enabled
        else "⚡ ACTIVAR MANTENIMIENTO"
    )
    maintenance_style = "success" if maintenance_enabled else "danger"
    # Una acción por fila para que Telegram no recorte los textos en pantallas estrechas.
    paid_label = "◉ PAGADAS SIN ENTREGA" if paid_without_delivery is None else f"◉ PAGADAS SIN ENTREGA · {paid_without_delivery}"
    review_label = "⚠ REVISIÓN / REINTENTO" if delivery_review_count is None else f"⚠ REVISIÓN / REINTENTO · {delivery_review_count}"
    health_label = (
        "⚠ DIAGNÓSTICO · " + str(health_alert_count) + " ALERTAS" if health_alert_count
        else ("⌁ DIAGNÓSTICO" if health_alert_count is None else "✓ DIAGNÓSTICO · OK")
    )
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(maintenance_label, callback_data="admin_maintenance_toggle", style=maintenance_style)],
        [
            InlineKeyboardButton("▥ ESTADÍSTICAS", callback_data="admin_stats", style="success"),
            InlineKeyboardButton("♙ CLIENTES", callback_data="admin_customers"),
        ],
        [
            InlineKeyboardButton("▤ FACTURACIÓN", callback_data="admin_billing"),
            InlineKeyboardButton("◷ ACTIVIDAD", callback_data="admin_activity"),
        ],
        [InlineKeyboardButton("⌕ BUSCAR CLIENTE", callback_data="admin_search_help")],
        [InlineKeyboardButton(review_label, callback_data="admin_delivery_reviews", style="danger")],
        [InlineKeyboardButton(paid_label, callback_data="admin_paid_undelivered", style="danger")],
        [InlineKeyboardButton(health_label, callback_data="admin_system_health", style="danger" if health_alert_count else None)],
        [InlineKeyboardButton("⌁ CENTRO ALERTAS", callback_data="admin_system_health_alerts")],
        [InlineKeyboardButton("🚨 COLA PRIORITARIA", callback_data="admin_alert_priority", style="danger")],
        [InlineKeyboardButton("▧ CONCILIAR FACTURAS", callback_data="admin_invoice_reconciliation")],
        [InlineKeyboardButton("▤ HISTORIAL DE AVISOS", callback_data="admin_notification_history")],
        [InlineKeyboardButton("📢 CENTRO DE NOTICIAS / DIFUSIÓN", callback_data="admin_broadcast", style="success")],
    ])


async def _download_admin_panel_photo():
    """Descarga la portada desde el hosting y la entrega como archivo al bot."""
    timeout = aiohttp.ClientTimeout(total=10, connect=5)
    headers = {"User-Agent": "UnaRedBot/1.0"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(ADMIN_PANEL_PHOTO_URL, allow_redirects=True) as response:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "").lower()
            if not content_type.startswith("image/"):
                raise ValueError(
                    f"La portada no devolvió una imagen (Content-Type: {content_type or 'desconocido'})."
                )
            image_data = await response.read()
            if not image_data:
                raise ValueError("La portada descargada está vacía.")
            if len(image_data) > 10 * 1024 * 1024:
                raise ValueError("La portada supera el límite de 10 MB.")
    photo = BytesIO(image_data)
    photo.name = "unared-admin-panel.jpg"
    photo.seek(0)
    return photo


async def fetch_telegram_customer_identity(main_bot, telegram_id):
    """Recupera nombre y username desde el bot principal cuando falta el registro local."""
    try:
        chat = await main_bot.get_chat(chat_id=int(telegram_id))
    except Exception:
        logger.info("No se pudo recuperar el perfil de Telegram para el cliente %s.", telegram_id)
        return {}
    full_name = " ".join(
        part for part in (
            str(getattr(chat, "first_name", "") or "").strip(),
            str(getattr(chat, "last_name", "") or "").strip(),
        ) if part
    )
    username = str(getattr(chat, "username", "") or "").strip().lstrip("@")
    return {"name": full_name, "username": username}


async def admin_paid_undelivered(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Lista facturas PAID sin entrega y muestra la identidad del cliente; no modifica facturas."""
    if not is_admin(update.effective_user):
        return
    query = update.callback_query
    try:
        raw_page = str(query.data).split(":", 1)[1] if query and ":" in str(query.data) else "1"
        page = max(1, int(raw_page))
    except (TypeError, ValueError):
        page = 1

    # Las recargas de saldo y las solicitudes SSN tienen flujos propios.
    deliverable_tables = (
        "bill_invoices", "dayler_invoices", "pyp_invoices", "demo_bot_invoices",
        "pages_invoices", "icloud_invoices", "loans_invoices",
        "edit_upload_invoices", "bank_statement_invoices",
    )
    page_size = 10
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            delivery_status_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
            ).fetchone() is not None
            pending_rows = []
            for table_name in deliverable_tables:
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                ).fetchone()
                if not exists:
                    continue
                columns = {row[1] for row in db.execute("PRAGMA table_info(" + table_name + ")")}
                if not {"invoice_id", "telegram_id", "status"}.issubset(columns):
                    continue
                product_expr = "COALESCE(product, '')" if "product" in columns else "''"
                delivery_filter = (
                    "AND NOT EXISTS (SELECT 1 FROM invoice_delivery_status d "
                    "WHERE d.invoice_id=" + table_name + ".invoice_id) "
                    if delivery_status_exists else ""
                )
                rows = db.execute(
                    "SELECT invoice_id, telegram_id, " + product_expr + " FROM " + table_name +
                    " WHERE UPPER(TRIM(COALESCE(status, '')))='PAID' "
                    + delivery_filter + "ORDER BY rowid DESC LIMIT 1000"
                ).fetchall()
                for invoice_id, telegram_id, product in rows:
                    pending_rows.append((str(invoice_id), int(telegram_id), str(product or ""), table_name))

            # Recupera nombre y username del registro local de clientes.
            # La consulta es opcional: si no existe el registro, la factura sigue apareciendo.
            customer_info = {}
            customer_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_customers'"
            ).fetchone()
            if customer_table:
                customer_columns = {
                    row[1] for row in db.execute("PRAGMA table_info(unared_customers)")
                }
                if {"telegram_id", "full_name", "username"}.issubset(customer_columns):
                    for customer_id, full_name, username in db.execute(
                        "SELECT telegram_id, full_name, username FROM unared_customers"
                    ).fetchall():
                        try:
                            customer_info[int(customer_id)] = {
                                "name": str(full_name or "").strip(),
                                "username": str(username or "").strip().lstrip("@"),
                            }
                        except (TypeError, ValueError):
                            continue

        pending_rows.sort(key=lambda item: item[0], reverse=True)
        total = len(pending_rows)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, total_pages)
        visible = pending_rows[(page - 1) * page_size:page * page_size]

        # Los clientes antiguos pueden no existir en unared_customers.
        # En esos casos, consulta el perfil mediante el bot principal como respaldo.
        main_bot = context.application.bot_data.get("main_bot")
        if main_bot and visible:
            missing_identity_ids = list(dict.fromkeys(
                telegram_id for _invoice_id, telegram_id, _product, _table in visible
                if not customer_info.get(telegram_id, {}).get("name")
                or not customer_info.get(telegram_id, {}).get("username")
            ))
            if missing_identity_ids:
                identity_results = await asyncio.gather(*(
                    fetch_telegram_customer_identity(main_bot, customer_id)
                    for customer_id in missing_identity_ids
                ))
                for customer_id, identity in zip(missing_identity_ids, identity_results):
                    if identity:
                        cached = customer_info.setdefault(customer_id, {})
                        if identity.get("name"):
                            cached["name"] = identity["name"]
                        if identity.get("username"):
                            cached["username"] = identity["username"]

        buttons = []
        lines = []
        for invoice_id, telegram_id, product, table_name in visible:
            product_label = product.upper() if product else table_name.replace("_invoices", "").upper()
            customer = customer_info.get(telegram_id, {})
            customer_name = customer.get("name") or "Nombre no registrado"
            username = customer.get("username") or ""
            username_label = f" · @{username}" if username else " · SIN USERNAME"
            lines.append(
                f"╭─ FACTURA: {invoice_id}\n"
                f"│  CLIENTE: {customer_name[:55]}{username_label}\n"
                f"│  TELEGRAM ID: {telegram_id}\n"
                f"│  PRODUCTO: {product_label[:50]}\n"
                f"╰─ ESTADO: PAGADA · SIN ENTREGA"
            )
            # Agrupa acciones informativas en una fila y deja la entrega separada.
            buttons.append([
                InlineKeyboardButton(
                    "👤 FICHA",
                    callback_data=f"view_customer:{telegram_id}",
                ),
                InlineKeyboardButton(
                    "🔔 ALERTA",
                    callback_data=f"notify_customer:{telegram_id}",
                ),
            ])
            buttons.append([InlineKeyboardButton(
                "📦 PREPARAR ENTREGA",
                callback_data=f"delivered:{invoice_id}",
                style="success",
            )])
        navigation = []
        if page > 1:
            navigation.append(InlineKeyboardButton(
                "‹ ANTERIOR", callback_data=f"admin_paid_undelivered:{page - 1}"
            ))
        if page < total_pages:
            navigation.append(InlineKeyboardButton(
                "SIGUIENTE ›", callback_data=f"admin_paid_undelivered:{page + 1}"
            ))
        if navigation:
            buttons.append(navigation)
        buttons.append([InlineKeyboardButton(
            "↻ ACTUALIZAR", callback_data=f"admin_paid_undelivered:{page}"
        )])
        buttons.append([InlineKeyboardButton(
            "⌂ VOLVER AL PANEL", callback_data="admin_home"
        )])
        start_num = (page - 1) * page_size + 1 if total else 0
        end_num = min(page * page_size, total)
        report = (
            "╔ UNARED // PAYMENT CONTROL ═════╗\n"
            "▸ SYSTEM: ONLINE  ·  ACCESS: ROOT\n"
            "▸ MODULE: PAID / NOT DELIVERED\n"
            "╚════════════════════════════════╝\n\n"
            f"▸ PAGADAS SIN ENTREGA: {total}\n"
            f"▸ MOSTRANDO: {start_num}-{end_num} DE {total}\n"
            f"▸ PÁGINA: {page}/{total_pages}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "▸ IDENTIDAD: NOMBRE + USERNAME + TELEGRAM ID\n"
            "▸ ACCIONES: VER CLIENTE / PREPARAR ENTREGA\n\n"
            + ("\n\n".join(lines) if lines else "✓ No hay facturas pagadas pendientes de entrega.")
        )
        await present_admin_text_report(update, report, InlineKeyboardMarkup(buttons))
    except Exception:
        logger.exception("No se pudo cargar la cola de facturas pagadas sin entrega.")
        message = update.effective_message
        if message:
            await message.reply_text("⚠️ No se pudo cargar la cola de pagos sin entrega. Revisa los registros de Railway.")

async def admin_delivery_reviews(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Lista las entregas que requieren inspección manual antes de autorizar un reintento."""
    if not is_admin(update.effective_user):
        return
    query = update.callback_query
    status_filter = "ALL"
    try:
        parts = str(query.data).split(":") if query else []
        if len(parts) >= 3:
            candidate = parts[1].upper()
            if candidate in {"ALL", "REVIEW", "FAILED", "RETRY_READY"}:
                status_filter = candidate
                page = max(1, int(parts[2]))
            else:
                page = 1
        elif len(parts) >= 2:
            # Compatibilidad con botones antiguos admin_delivery_reviews:2.
            page = max(1, int(parts[1]))
        else:
            page = 1
    except (TypeError, ValueError):
        page = 1
    page_size = 10
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            ensure_invoice_delivery_schema(db)
            status_counts = {
                str(state or "").upper(): int(count or 0)
                for state, count in db.execute(
                    """SELECT UPPER(TRIM(status)), COUNT(*) FROM invoice_delivery_status
                       WHERE UPPER(TRIM(status)) IN ('REVIEW', 'FAILED', 'RETRY_READY')
                       GROUP BY UPPER(TRIM(status))"""
                ).fetchall()
            }
            if status_filter == "ALL":
                where_sql = "UPPER(TRIM(status)) IN ('REVIEW', 'FAILED', 'RETRY_READY')"
                where_params = ()
            else:
                where_sql = "UPPER(TRIM(status)) = ?"
                where_params = (status_filter,)
            total = db.execute(
                "SELECT COUNT(*) FROM invoice_delivery_status WHERE " + where_sql,
                where_params,
            ).fetchone()[0]
            total_pages = max(1, (int(total) + page_size - 1) // page_size)
            page = min(page, total_pages)
            rows = db.execute(
                """SELECT invoice_id, telegram_id, status, attempted_at, last_error
                   FROM invoice_delivery_status
                   WHERE """ + where_sql +
                """ ORDER BY CASE UPPER(TRIM(status))
                               WHEN 'FAILED' THEN 0 WHEN 'REVIEW' THEN 1
                               WHEN 'RETRY_READY' THEN 2 ELSE 3 END,
                            COALESCE(attempted_at, '') DESC, invoice_id DESC
                   LIMIT ? OFFSET ?""",
                where_params + (page_size, (page - 1) * page_size),
            ).fetchall()
            customer_info = {}
            customer_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_customers'"
            ).fetchone()
            if customer_table:
                customer_columns = {
                    row[1] for row in db.execute("PRAGMA table_info(unared_customers)")
                }
                if {"telegram_id", "full_name", "username"}.issubset(customer_columns):
                    for customer_id, full_name, username in db.execute(
                        "SELECT telegram_id, full_name, username FROM unared_customers"
                    ).fetchall():
                        try:
                            customer_info[int(customer_id)] = {
                                "name": str(full_name or "").strip(),
                                "username": str(username or "").strip().lstrip("@"),
                            }
                        except (TypeError, ValueError):
                            continue
        buttons = []
        lines = []
        for invoice_id, telegram_id, status, attempted_at, last_error in rows:
            invoice_id = str(invoice_id)
            telegram_id = int(telegram_id)
            status = str(status or "REVIEW").upper()
            customer = customer_info.get(telegram_id, {})
            customer_name = customer.get("name") or "Nombre no registrado"
            username = customer.get("username") or ""
            username_label = f"@{username}" if username else "Sin username público"
            lines.append(
                f"╭─ FACTURA: {invoice_id}\n"
                f"│  CLIENTE: {customer_name[:55]}\n"
                f"│  USERNAME: {username_label}\n"
                f"│  TELEGRAM ID: {telegram_id}\n"
                f"│  ESTADO: {status}\n"
                f"│  INTENTO: {attempted_at or 'Sin fecha registrada'}\n"
                f"╰─ ERROR: {(str(last_error or 'Sin detalle')[:150])}"
            )
            buttons.append([InlineKeyboardButton(
                "👤 ABRIR FICHA DEL CLIENTE",
                callback_data=f"view_customer:{telegram_id}",
            )])
            if status == "RETRY_READY":
                buttons.append([InlineKeyboardButton(
                    "📦 ABRIR ENTREGA",
                    callback_data=f"delivered:{invoice_id}",
                    style="success",
                )])
            else:
                buttons.append([InlineKeyboardButton(
                    "🔎 REVISAR ENTREGA",
                    callback_data=f"delivery_review:{invoice_id}",
                    style="danger",
                )])
        filter_labels = {
            "ALL": "TODAS",
            "REVIEW": "EN REVISIÓN",
            "FAILED": "FALLIDAS",
            "RETRY_READY": "LISTAS PARA REINTENTO",
        }
        filter_buttons = []
        for key, label in (
            ("ALL", "TODAS"),
            ("REVIEW", "EN REVISIÓN"),
            ("FAILED", "FALLIDAS"),
            ("RETRY_READY", "LISTAS PARA REINTENTO"),
        ):
            count = sum(status_counts.values()) if key == "ALL" else status_counts.get(key, 0)
            filter_buttons.append(InlineKeyboardButton(
                f"{'● ' if status_filter == key else ''}{label} ({count})",
                callback_data=f"admin_delivery_reviews:{key}:1",
                style=("success" if status_filter == key == "ALL" else "danger" if status_filter == key else None),
            ))
        buttons.append(filter_buttons[:2])
        buttons.append(filter_buttons[2:])

        navigation = []
        if page > 1:
            navigation.append(InlineKeyboardButton(
                "‹ ANTERIOR",
                callback_data=f"admin_delivery_reviews:{status_filter}:{page - 1}",
                
            ))
        if page < total_pages:
            navigation.append(InlineKeyboardButton(
                "SIGUIENTE ›",
                callback_data=f"admin_delivery_reviews:{status_filter}:{page + 1}",
                
            ))
        if navigation:
            buttons.append(navigation)
        buttons.append([InlineKeyboardButton(
            "↻ ACTUALIZAR LISTA", callback_data=f"admin_delivery_reviews:{status_filter}:{page}"
        )])
        buttons.append([InlineKeyboardButton(
            "⌂ VOLVER AL PANEL", callback_data="admin_home"
        )])
        start_num = (page - 1) * page_size + 1 if total else 0
        end_num = min(page * page_size, total)
        report = (
            "╔ UNARED // DELIVERY CONTROL ═════╗\n"
            "▸ SYSTEM: ONLINE  ·  ACCESS: ROOT\n"
            "▸ MODULE: DELIVERY REVIEW / RETRY QUEUE\n"
            "╚════════════════════════════════╝\n\n"
            f"▸ FILTRO: {filter_labels.get(status_filter, 'TODAS')}\n"
            f"▸ EN REVISIÓN: {status_counts.get('REVIEW', 0)} · FALLIDAS: {status_counts.get('FAILED', 0)} · LISTAS: {status_counts.get('RETRY_READY', 0)}\n"
            f"▸ RESULTADOS DEL FILTRO: {total}\n"
            f"▸ MOSTRANDO: {start_num}-{end_num} DE {total}\n"
            f"▸ PÁGINA: {page}/{total_pages}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            + ("\n\n".join(lines) if lines else "✓ No hay entregas pendientes de revisión.")
        )
        await present_admin_text_report(update, report, InlineKeyboardMarkup(buttons))
    except Exception:
        logger.exception("No se pudo cargar la cola de entregas en revisión.")
        message = update.effective_message
        if message:
            await message.reply_text("⚠️ No se pudo cargar la cola de entregas. Revisa los registros de Railway.")


def get_admin_delivery_alert_counts():
    """Cuenta facturas pagadas sin entrega y entregas en revisión; solo lectura."""
    deliverable_tables = (
        "bill_invoices", "dayler_invoices", "pyp_invoices", "demo_bot_invoices",
        "pages_invoices", "icloud_invoices", "loans_invoices",
        "edit_upload_invoices", "bank_statement_invoices",
    )
    paid_without_delivery = 0
    review_count = 0
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=10) as db:
            db.execute("PRAGMA busy_timeout=10000")
            delivery_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
            ).fetchone()
            if delivery_exists:
                review_count = int(db.execute(
                    "SELECT COUNT(*) FROM invoice_delivery_status WHERE UPPER(TRIM(COALESCE(status, ''))) IN ('REVIEW','FAILED','RETRY_READY')"
                ).fetchone()[0] or 0)
            for table_name in deliverable_tables:
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                ).fetchone()
                if not exists:
                    continue
                columns = {row[1] for row in db.execute("PRAGMA table_info(" + table_name + ")")}
                if not {"invoice_id", "status"}.issubset(columns):
                    continue
                if delivery_exists:
                    count = db.execute(
                        "SELECT COUNT(*) FROM " + table_name +
                        " WHERE UPPER(TRIM(COALESCE(status,'')))='PAID' "
                        "AND NOT EXISTS (SELECT 1 FROM invoice_delivery_status d "
                        "WHERE d.invoice_id=" + table_name + ".invoice_id)"
                    ).fetchone()[0]
                else:
                    count = db.execute(
                        "SELECT COUNT(*) FROM " + table_name +
                        " WHERE UPPER(TRIM(COALESCE(status,'')))='PAID'"
                    ).fetchone()[0]
                paid_without_delivery += int(count or 0)
    except (sqlite3.Error, TypeError, ValueError):
        logger.exception("No se pudieron calcular los avisos de entrega del panel.")
        return None, None
    return paid_without_delivery, review_count



def get_invoice_reconciliation_snapshot(limit=20):
    """Conciliación informativa por tabla + factura + cliente; consulta SQLite en solo lectura."""
    tables = (
        "bill_invoices", "dayler_invoices", "pyp_invoices", "demo_bot_invoices",
        "pages_invoices", "icloud_invoices", "loans_invoices",
        "edit_upload_invoices", "ssn_assistance_invoices", "wallet_topup_invoices",
        "bank_statement_invoices",
    )
    invoices = []
    delivery_rows = []
    with sqlite3.connect(
        "file:" + os.path.abspath(DATABASE_PATH) + "?mode=ro", uri=True, timeout=8
    ) as db:
        db.execute("PRAGMA query_only=ON")
        for table_name in tables:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
            ).fetchone()
            if not exists:
                continue
            columns = {row[1] for row in db.execute("PRAGMA table_info(" + table_name + ")")}
            if not {"invoice_id", "telegram_id", "status"}.issubset(columns):
                continue
            selected = ["invoice_id", "telegram_id", "status"]
            for optional in ("amount", "product", "created_at", "service"):
                if optional in columns:
                    selected.append(optional)
            query = "SELECT " + ", ".join(selected) + " FROM " + table_name + " WHERE UPPER(TRIM(COALESCE(status,'')))='PAID'"
            for row in db.execute(query).fetchall():
                item = dict(zip(selected, row))
                item["source_table"] = table_name
                item["invoice_id"] = str(item.get("invoice_id") or "").strip()
                try:
                    item["telegram_id"] = int(item.get("telegram_id"))
                except (TypeError, ValueError):
                    item["telegram_id"] = None
                invoices.append(item)
        delivery_exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
        ).fetchone()
        if delivery_exists:
            dcols = {row[1] for row in db.execute("PRAGMA table_info(invoice_delivery_status)")}
            if {"invoice_id", "telegram_id", "status"}.issubset(dcols):
                delivery_rows = db.execute(
                    "SELECT invoice_id, telegram_id, status FROM invoice_delivery_status"
                ).fetchall()

        customer_identity = {}
        customer_exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_customers'"
        ).fetchone()
        if customer_exists:
            customer_columns = {row[1] for row in db.execute("PRAGMA table_info(unared_customers)")}
            if "telegram_id" in customer_columns:
                identity_fields = ["telegram_id"]
                if "username" in customer_columns:
                    identity_fields.append("username")
                if "full_name" in customer_columns:
                    identity_fields.append("full_name")
                for identity_row in db.execute(
                    "SELECT " + ", ".join(identity_fields) + " FROM unared_customers"
                ).fetchall():
                    identity = dict(zip(identity_fields, identity_row))
                    try:
                        customer_identity[int(identity["telegram_id"])] = {
                            "username": str(identity.get("username") or "").strip(),
                            "full_name": str(identity.get("full_name") or "").strip(),
                        }
                    except (TypeError, ValueError):
                        continue

    by_invoice = {}
    for item in invoices:
        by_invoice.setdefault(item["invoice_id"], []).append(item)
    delivery_by_key = {}
    for invoice_id, telegram_id, status in delivery_rows:
        try:
            key = (str(invoice_id or "").strip(), int(telegram_id))
        except (TypeError, ValueError):
            continue
        delivery_by_key.setdefault(key, []).append(str(status or "").upper())

    summary = {
        "paid": len(invoices), "delivered": 0, "without_delivery": 0,
        "ambiguous": 0, "customer_mismatch": 0, "unmatched_delivery_records": 0,
    }
    cases = []
    for item in invoices:
        invoice_id = item["invoice_id"]
        matches = by_invoice.get(invoice_id, [])
        statuses = delivery_by_key.get((invoice_id, item["telegram_id"]), [])
        if len(matches) > 1:
            state = "AMBIGUOUS_ID"
            summary["ambiguous"] += 1
        elif len(statuses) == 1 and statuses[0] == "SENT":
            state = "SENT_RECORD"
            summary["delivered"] += 1
        elif len(statuses) == 0:
            state = "NO_DELIVERY_RECORD"
            summary["without_delivery"] += 1
        elif len(statuses) > 1:
            state = "AMBIGUOUS_DELIVERY"
            summary["ambiguous"] += 1
        else:
            state = "DELIVERY_" + (statuses[0] or "UNKNOWN")
        identity = customer_identity.get(item["telegram_id"], {})
        cases.append({
            "table": item["source_table"], "invoice_id": invoice_id,
            "telegram_id": item["telegram_id"], "status": state,
            "customer_name": identity.get("full_name", ""),
            "username": identity.get("username", ""),
        })

    # Detecta filas de entrega que no coinciden con ninguna factura pagada
    # del mismo ID y cliente. No se interpreta automáticamente como fraude:
    # puede corresponder a facturas pendientes, antiguas o de otro flujo.
    paid_customer_keys = {
        (item["invoice_id"], item["telegram_id"]) for item in invoices
        if item["telegram_id"] is not None
    }
    for invoice_id, telegram_id, delivery_status in delivery_rows:
        invoice_id = str(invoice_id or "").strip()
        try:
            telegram_id = int(telegram_id)
        except (TypeError, ValueError):
            continue
        if (invoice_id, telegram_id) in paid_customer_keys:
            continue
        same_id_invoices = by_invoice.get(invoice_id, [])
        if same_id_invoices:
            state = "CUSTOMER_MISMATCH"
            summary["customer_mismatch"] += 1
        else:
            state = "UNMATCHED_DELIVERY_RECORD"
            summary["unmatched_delivery_records"] += 1
        identity = customer_identity.get(telegram_id, {})
        cases.append({
            "table": "invoice_delivery_status", "invoice_id": invoice_id,
            "telegram_id": telegram_id, "status": state,
            "delivery_status": str(delivery_status or "").upper(),
            "customer_name": identity.get("full_name", ""),
            "username": identity.get("username", ""),
        })

    priority = {
        "AMBIGUOUS_ID": 0, "AMBIGUOUS_DELIVERY": 1, "CUSTOMER_MISMATCH": 2,
        "UNMATCHED_DELIVERY_RECORD": 3, "NO_DELIVERY_RECORD": 4,
    }
    cases.sort(key=lambda item: (
        priority.get(item["status"], 5), item["table"], item["invoice_id"]
    ))
    return summary, cases[:max(1, min(int(limit), 50000))]


async def admin_invoice_reconciliation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Conciliación administrativa ordenada, paginada y filtrable; solo lectura."""
    if not is_admin(update.effective_user):
        return
    query = update.callback_query
    parts = str(query.data if query else "").split(":")
    filter_key = parts[1].upper() if len(parts) > 1 else "ALL"
    try:
        page = max(1, int(parts[2])) if len(parts) > 2 else 1
    except (TypeError, ValueError):
        page = 1

    filters = {
        "ALL": None,
        "AMBIGUOUS": {"AMBIGUOUS_ID", "AMBIGUOUS_DELIVERY"},
        "MISMATCH": {"CUSTOMER_MISMATCH"},
        "UNMATCHED": {"UNMATCHED_DELIVERY_RECORD"},
        "MISSING": {"NO_DELIVERY_RECORD", "DELIVERY_FAILED", "DELIVERY_REVIEW", "DELIVERY_RETRY_READY", "DELIVERY_UNKNOWN", "DELIVERY_PENDING"},
    }
    filter_labels = {
        "ALL": "TODAS",
        "AMBIGUOUS": "AMBIGUAS",
        "MISMATCH": "CLIENTE DISTINTO",
        "UNMATCHED": "SIN FACTURA",
        "MISSING": "PENDIENTES / SIN ENTREGA",
    }
    status_labels = {
        "AMBIGUOUS_ID": "ID DE FACTURA DUPLICADO",
        "AMBIGUOUS_DELIVERY": "VARIOS REGISTROS DE ENTREGA",
        "CUSTOMER_MISMATCH": "CLIENTE NO COINCIDE",
        "UNMATCHED_DELIVERY_RECORD": "REGISTRO SIN FACTURA PAGADA",
        "NO_DELIVERY_RECORD": "SIN REGISTRO DE ENTREGA",
        "DELIVERY_FAILED": "ENTREGA FALLIDA",
        "DELIVERY_REVIEW": "ENTREGA EN REVISIÓN",
        "DELIVERY_RETRY_READY": "REINTENTO DISPONIBLE",
        "DELIVERY_UNKNOWN": "ESTADO DE ENTREGA DESCONOCIDO",
        "DELIVERY_PENDING": "ENTREGA PENDIENTE",
        "SENT_RECORD": "ENTREGA REGISTRADA",
    }
    if filter_key not in filters:
        filter_key = "ALL"

    try:
        summary, cases = get_invoice_reconciliation_snapshot(limit=5000)
        selected = [
            item for item in cases
            if filters[filter_key] is None or item["status"] in filters[filter_key]
        ]
        page_size = 5
        total_pages = max(1, (len(selected) + page_size - 1) // page_size)
        page = min(page, total_pages)
        visible = selected[(page - 1) * page_size:page * page_size]

        lines = [
            "▤ CONCILIACIÓN DE FACTURAS",
            "SOLO LECTURA · NO MODIFICA PAGOS NI ENTREGAS",
            "",
            "┏━━ RESUMEN GENERAL ━━━━━━━━━",
            f"┃ Facturas pagadas       {summary['paid']}",
            f"┃ Entregas registradas   {summary['delivered']}",
            f"┃ Sin registro entrega   {summary['without_delivery']}",
            f"┃ Casos ambiguos         {summary['ambiguous']}",
            f"┃ Cliente no coincide    {summary['customer_mismatch']}",
            f"┃ Registros sin factura  {summary['unmatched_delivery_records']}",
            "┗━━━━━━━━━━━━━━━━━━━━━━━━━━",
            "",
            f"▸ FILTRO: {filter_labels[filter_key]}",
            f"▸ CASOS: {len(selected)}    ·    PÁGINA: {page}/{total_pages}",
            "",
        ]

        if not visible:
            lines.extend(["✓ SIN CASOS", "No hay registros para el filtro seleccionado."])
        else:
            for index, item in enumerate(visible, start=(page - 1) * page_size + 1):
                status = str(item.get("status") or "UNKNOWN").upper()
                label = status_labels.get(status, status.replace("_", " "))
                invoice_id = str(item.get("invoice_id") or "SIN ID")
                telegram_id = item.get("telegram_id")
                customer = str(item.get("customer_name") or "").strip()
                username = str(item.get("username") or "").strip().lstrip("@")
                customer_label = customer or "NOMBRE NO REGISTRADO"
                source = str(item.get("table") or "ORIGEN DESCONOCIDO")
                lines.extend([
                    f"┌─ CASO {index:03d} ─────────────────",
                    f"│ FACTURA: {invoice_id}",
                    f"│ CLIENTE: {customer_label}",
                ])
                if username:
                    lines.append(f"│ USUARIO: @{username}")
                lines.extend([
                    f"│ TELEGRAM ID: {telegram_id or 'NO IDENTIFICADO'}",
                    f"│ ESTADO:  {label}",
                    f"│ ORIGEN:  {source}",
                ])
                if item.get("delivery_status"):
                    lines.append(f"│ ENTREGA: {item['delivery_status']}")
                lines.append("└────────────────────────────")

        lines.extend([
            "",
            "ℹ Revisa cada caso antes de actuar.",
            "Esta pantalla solo consulta información.",
        ])

        # Filtros en grupos compactos: solo el filtro seleccionado lleva énfasis.
        filter_buttons = [
            ("TODAS", "ALL"),
            ("AMBIGUAS", "AMBIGUOUS"),
            ("CLIENTE DISTINTO", "MISMATCH"),
            ("SIN FACTURA", "UNMATCHED"),
            ("SIN ENTREGA", "MISSING"),
        ]
        buttons = []
        for offset in range(0, len(filter_buttons), 2):
            row = []
            for label, key in filter_buttons[offset:offset + 2]:
                row.append(InlineKeyboardButton(
                    label,
                    callback_data=f"admin_invoice_reconciliation:{key}:1",
                    style="success" if filter_key == key else None,
                ))
            buttons.append(row)
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton("‹ ANTERIOR", callback_data=f"admin_invoice_reconciliation:{filter_key}:{page-1}"))
        if page < total_pages:
            nav.append(InlineKeyboardButton("SIGUIENTE ›", callback_data=f"admin_invoice_reconciliation:{filter_key}:{page+1}"))
        if nav:
            buttons.append(nav)
        # Exportación separada de la navegación para evitar una fila sobrecargada.
        buttons.append([
            InlineKeyboardButton("▤ EXPORTAR CSV", callback_data=f"admin_invoice_reconciliation_export:{filter_key}"),
        ])
        buttons.append([
            InlineKeyboardButton("↻ ACTUALIZAR", callback_data=f"admin_invoice_reconciliation:{filter_key}:{page}"),
        ])
        buttons.append([
            InlineKeyboardButton("⌂ VOLVER AL PANEL", callback_data="admin_home"),
        ])
        await present_admin_text_report(
            update,
            "\n".join(lines),
            InlineKeyboardMarkup(buttons),
        )
    except (sqlite3.Error, OSError, TypeError, ValueError):
        logger.exception("No se pudo generar la conciliación de facturas.")
        if update.effective_message:
            await update.effective_message.reply_text(
                "⚠️ No se pudo consultar la conciliación. No se modificó ningún registro."
            )


async def export_admin_invoice_reconciliation(update: Update, context: ContextTypes.DEFAULT_TYPE, filter_key="ALL"):
    """Exporta casos de conciliación en CSV desde una consulta de solo lectura."""
    if not is_admin(update.effective_user):
        return
    filters = {"ALL": None, "AMBIGUOUS": {"AMBIGUOUS_ID", "AMBIGUOUS_DELIVERY"},
               "MISMATCH": {"CUSTOMER_MISMATCH"}, "UNMATCHED": {"UNMATCHED_DELIVERY_RECORD"},
               "MISSING": {"NO_DELIVERY_RECORD", "DELIVERY_FAILED", "DELIVERY_REVIEW", "DELIVERY_RETRY_READY", "DELIVERY_UNKNOWN", "DELIVERY_PENDING"}}
    if filter_key not in filters:
        filter_key = "ALL"
    try:
        _, cases = get_invoice_reconciliation_snapshot(limit=50000)
        selected = [x for x in cases if filters[filter_key] is None or x["status"] in filters[filter_key]]
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(["tabla_origen", "invoice_id", "telegram_id", "estado", "estado_entrega"])
        for item in selected:
            writer.writerow([item.get("table", ""), item.get("invoice_id", ""),
                             item.get("telegram_id", ""), item.get("status", ""),
                             item.get("delivery_status", "")])
        document = BytesIO(output.getvalue().encode("utf-8-sig"))
        document.name = f"unared_conciliacion_{filter_key.lower()}.csv"
        document.seek(0)
        await context.bot.send_document(
            chat_id=update.effective_chat.id, document=document,
            caption=f"UNARED // Conciliación · {filter_key} · {len(selected)} casos · Solo lectura",
        )
    except (sqlite3.Error, OSError, TypeError, ValueError):
        logger.exception("No se pudo exportar la conciliación de facturas.")
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="⚠️ No se pudo exportar la conciliación. No se modificó ningún registro.",
        )


def _admin_health_history_path():
    # Separate sidecar: payment database and its tables remain untouched.
    return os.path.abspath(DATABASE_PATH) + ".health.sqlite3"


def _save_admin_health_state_changes(component_states, checked_at):
    """Guarda estados actuales y eventos solo cuando un componente cambia de estado."""
    path = _admin_health_history_path()
    with sqlite3.connect(path, timeout=5) as db:
        db.execute("CREATE TABLE IF NOT EXISTS admin_health_component_state (component TEXT PRIMARY KEY, state TEXT NOT NULL, changed_at TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS admin_health_alert_events (id INTEGER PRIMARY KEY AUTOINCREMENT, component TEXT NOT NULL, old_state TEXT, new_state TEXT NOT NULL, changed_at TEXT NOT NULL)")
        for component, state in component_states.items():
            current = db.execute("SELECT state FROM admin_health_component_state WHERE component=?", (component,)).fetchone()
            old_state = current[0] if current else None
            if old_state != state:
                db.execute("INSERT INTO admin_health_alert_events (component, old_state, new_state, changed_at) VALUES (?, ?, ?, ?)", (component, old_state, state, checked_at))
                db.execute("INSERT INTO admin_health_component_state (component, state, changed_at) VALUES (?, ?, ?) ON CONFLICT(component) DO UPDATE SET state=excluded.state, changed_at=excluded.changed_at", (component, state, checked_at))
        db.execute("DELETE FROM admin_health_alert_events WHERE id NOT IN (SELECT id FROM admin_health_alert_events ORDER BY id DESC LIMIT 100)")
        db.commit()


def _get_admin_health_alert_snapshot():
    """Devuelve el último estado conocido; None indica que aún no hay diagnóstico."""
    path = _admin_health_history_path()
    if not os.path.isfile(path):
        return None, []
    with sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=5) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_health_component_state'").fetchone()
        if not exists:
            return None, []
        rows = db.execute("SELECT component, state, changed_at FROM admin_health_component_state ORDER BY component").fetchall()
    return sum(1 for row in rows if row[1] != "OK"), rows

def get_admin_health_alert_count():
    """Cuenta incidencias del último diagnóstico; None significa sin datos o error."""
    try:
        count, _ = _get_admin_health_alert_snapshot()
        return count
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("No se pudo calcular el conteo de alertas del panel.")
        return None


def get_admin_delivery_status_breakdown():
    """Devuelve conteos por estado de entrega, solo lectura; None indica que no se pudo consultar."""
    try:
        with sqlite3.connect(
            f"file:{os.path.abspath(DATABASE_PATH)}?mode=ro", uri=True, timeout=5
        ) as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
            ).fetchone()
            if not exists:
                return {"REVIEW": 0, "FAILED": 0, "RETRY_READY": 0}
            columns = {row[1] for row in db.execute("PRAGMA table_info(invoice_delivery_status)")}
            if "status" not in columns:
                raise sqlite3.OperationalError("Falta la columna status.")
            counts = {
                str(state or "").upper(): int(count or 0)
                for state, count in db.execute(
                    """SELECT UPPER(TRIM(status)), COUNT(*)
                       FROM invoice_delivery_status
                       WHERE UPPER(TRIM(status)) IN ('REVIEW', 'FAILED', 'RETRY_READY')
                       GROUP BY UPPER(TRIM(status))"""
                ).fetchall()
            }
            return {
                "REVIEW": counts.get("REVIEW", 0),
                "FAILED": counts.get("FAILED", 0),
                "RETRY_READY": counts.get("RETRY_READY", 0),
            }
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("No se pudo consultar el desglose de estados de entrega.")
        return None


async def admin_system_health_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Centro consolidado de alertas administrativas; todas las consultas son de solo lectura."""
    if not is_admin(update.effective_user):
        return

    # Notificaciones administrativas fallidas.
    failed_notifications = 0
    notification_state = "OK"
    try:
        with sqlite3.connect(f"file:{os.path.abspath(DATABASE_PATH)}?mode=ro", uri=True, timeout=5) as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_customer_notifications'"
            ).fetchone()
            if exists:
                columns = {row[1] for row in db.execute("PRAGMA table_info(admin_customer_notifications)")}
                if "status" not in columns:
                    raise sqlite3.OperationalError("Falta la columna status en admin_customer_notifications.")
                failed_notifications = int(db.execute(
                    "SELECT COUNT(*) FROM admin_customer_notifications WHERE UPPER(TRIM(status))='FAILED'"
                ).fetchone()[0] or 0)
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("No se pudo contar las notificaciones fallidas del centro de alertas.")
        notification_state = "NO DISPONIBLE"

    # Notificaciones SENDING antiguas: candidatas a bloqueo, solo lectura.
    stuck_notifications = 0
    stuck_notification_state = "OK"
    try:
        with sqlite3.connect(f"file:{os.path.abspath(DATABASE_PATH)}?mode=ro", uri=True, timeout=5) as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_customer_notifications'"
            ).fetchone()
            if exists:
                columns = {row[1] for row in db.execute("PRAGMA table_info(admin_customer_notifications)")}
                if not {"status", "created_at"}.issubset(columns):
                    raise sqlite3.OperationalError("Faltan columnas para consultar avisos en curso.")
                stuck_notifications = int(db.execute(
                    "SELECT COUNT(*) FROM admin_customer_notifications "
                    "WHERE UPPER(TRIM(status))='SENDING' "
                    "AND datetime(created_at) < datetime('now','-5 minutes')"
                ).fetchone()[0] or 0)
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("No se pudieron consultar los avisos SENDING antiguos.")
        stuck_notification_state = "NO DISPONIBLE"

    # Alertas de pagos/entregas: se reutilizan los contadores ya usados por el panel.
    paid_without_delivery, delivery_review_count = get_admin_delivery_alert_counts()
    delivery_breakdown = get_admin_delivery_status_breakdown()
    if delivery_breakdown is None:
        delivery_breakdown_label = "NO DISPONIBLE"
    else:
        delivery_breakdown_label = (
            f"REVISIÓN {delivery_breakdown['REVIEW']} · "
            f"FALLIDAS {delivery_breakdown['FAILED']} · "
            f"LISTAS {delivery_breakdown['RETRY_READY']}"
        )

    # Último estado de System Health y eventos de transición.
    health_lines = []
    health_state = "SIN DIAGNÓSTICO"
    events = []
    try:
        active_count, states = _get_admin_health_alert_snapshot()
        if active_count is None:
            health_lines.append("• Sin diagnóstico guardado; ejecuta SYSTEM HEALTH.")
        elif active_count == 0:
            health_state = "OK"
            health_lines.append("• Todos los componentes están en estado OK.")
        else:
            health_state = f"{active_count} INCIDENCIA(S)"
            health_lines.extend(
                f"• {name}: {state} · desde {when}"
                for name, state, when in states if str(state).upper() != "OK"
            )
        path = _admin_health_history_path()
        if os.path.isfile(path):
            with sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=5) as db:
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_health_alert_events'"
                ).fetchone()
                if exists:
                    events = db.execute(
                        "SELECT component, old_state, new_state, changed_at "
                        "FROM admin_health_alert_events ORDER BY id DESC LIMIT 5"
                    ).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("No se pudo leer System Health desde el centro consolidado.")
        health_state = "NO DISPONIBLE"
        health_lines = ["• No se pudieron consultar los estados técnicos."]

    paid_label = "NO DISPONIBLE" if paid_without_delivery is None else str(paid_without_delivery)
    review_label = "NO DISPONIBLE" if delivery_review_count is None else str(delivery_review_count)
    notification_label = str(failed_notifications) if notification_state == "OK" else notification_state
    stuck_notification_label = (
        str(stuck_notifications) if stuck_notification_state == "OK"
        else stuck_notification_state
    )
    event_text = "\n".join(
        f"• {when} · {name}: {old or 'INICIAL'} → {new}"
        for name, old, new, when in events
    ) or "• Sin cambios recientes registrados."

    report = (
        "╔ UNARED // ALERT COMMAND CENTER ═╗\n"
        "▸ SYSTEM: ADMIN ROOT · READ ONLY\n"
        "▸ MODE: RETRO TERMINAL / CYBERPUNK\n"
        "╚════════════════════════════════╝\n\n"
        "▸ ALERTAS OPERATIVAS\n"
        f"• NOTIFICACIONES FALLIDAS: {notification_label}\n"
        f"• AVISOS SENDING > 5 MIN: {stuck_notification_label}\n"
        f"• PAGOS CONFIRMADOS SIN ENTREGA: {paid_label}\n"
        f"• ENTREGAS EN REVISIÓN / REINTENTO: {review_label}\n"
        f"  └ {delivery_breakdown_label}\n"
        f"• SYSTEM HEALTH: {health_state}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "▸ ESTADO TÉCNICO DETALLADO\n"
        + "\n".join(health_lines)
        + "\n\n━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "▸ ÚLTIMAS TRANSICIONES DE SYSTEM HEALTH\n"
        + event_text
        + "\n\n▸ Selecciona un módulo para revisar cada alerta. "
        "Este centro no reenvía avisos ni modifica pagos o entregas."
    )

    keyboard_rows = [
        [InlineKeyboardButton(
            f"✕ NOTIFICACIONES FALLIDAS · {notification_label}",
            callback_data="admin_notification_history:FAILED:1",
            style="danger",
        )],
        [InlineKeyboardButton(
            f"⏳ AVISOS EN CURSO · {stuck_notification_label}",
            callback_data="admin_notification_history:ALL:1",
            style="danger",
        )],
        [InlineKeyboardButton(
            f"◉ PAGADAS SIN ENTREGA · {paid_label}",
            callback_data="admin_paid_undelivered",
            style="danger",
        )],
        [InlineKeyboardButton(
            f"⚠ ENTREGAS EN REVISIÓN · {review_label}",
            callback_data="admin_delivery_reviews",
            style="danger",
        )],
        [InlineKeyboardButton(
            "⌁ ABRIR SYSTEM HEALTH",
            callback_data="admin_system_health",
            
        )],
        [InlineKeyboardButton(
            "▤ HISTORIAL TÉCNICO",
            callback_data="admin_system_health_history",
            
        )],
        [InlineKeyboardButton(
            "🚨 ABRIR COLA PRIORITARIA",
            callback_data="admin_alert_priority",
            style="danger",
        )],
        [InlineKeyboardButton(
            "↻ ACTUALIZAR CENTRO",
            callback_data="admin_system_health_alerts",
        )],
        [InlineKeyboardButton(
            "⌂ VOLVER AL PANEL",
            callback_data="admin_home",
            
        )],
    ]
    await present_admin_text_report(update, report, InlineKeyboardMarkup(keyboard_rows))




async def admin_alert_priority(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ordena los módulos que requieren atención; no modifica facturas ni estados."""
    if not is_admin(update.effective_user):
        return

    alerts = []
    diagnostics = []

    # P1: pagos confirmados que aún no tienen registro de entrega.
    paid_count, review_count = get_admin_delivery_alert_counts()
    if paid_count is None or review_count is None:
        diagnostics.append("• COLA DE ENTREGAS: no se pudo consultar")
    elif paid_count:
        alerts.append((
            1, paid_count, "P1 · CRÍTICA",
            f"{paid_count} factura(s) pagada(s) sin entrega",
            "admin_paid_undelivered", "◉ ABRIR PAGADAS SIN ENTREGA",
        ))

    # P1: notificaciones que quedaron reservadas en SENDING por más de 5 minutos.
    # Se muestran para inspección; esta cola no libera reservas ni reenvía mensajes.
    stuck_sending_count = None
    try:
        with sqlite3.connect(f"file:{os.path.abspath(DATABASE_PATH)}?mode=ro", uri=True, timeout=5) as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_customer_notifications'"
            ).fetchone()
            if exists:
                columns = {row[1] for row in db.execute("PRAGMA table_info(admin_customer_notifications)")}
                if not {"status", "created_at"}.issubset(columns):
                    raise sqlite3.OperationalError("Faltan columnas para detectar avisos atascados.")
                stuck_sending_count = int(db.execute(
                    "SELECT COUNT(*) FROM admin_customer_notifications "
                    "WHERE UPPER(TRIM(status))='SENDING' "
                    "AND datetime(created_at) < datetime('now','-5 minutes')"
                ).fetchone()[0] or 0)
            else:
                stuck_sending_count = 0
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("No se pudieron consultar las notificaciones atascadas.")
        diagnostics.append("• NOTIFICACIONES EN CURSO: no se pudo consultar")

    if stuck_sending_count:
        alerts.append((
            1, stuck_sending_count, "P1 · CRÍTICA",
            f"{stuck_sending_count} notificación(es) siguen en SENDING por más de 5 minutos",
            "admin_notification_history", "⏳ REVISAR AVISOS EN CURSO",
        ))

    # P2: fallos de notificación a clientes.
    failed_count = None
    try:
        with sqlite3.connect(f"file:{os.path.abspath(DATABASE_PATH)}?mode=ro", uri=True, timeout=5) as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_customer_notifications'"
            ).fetchone()
            if exists:
                columns = {row[1] for row in db.execute("PRAGMA table_info(admin_customer_notifications)")}
                if "status" not in columns:
                    raise sqlite3.OperationalError("Falta la columna status.")
                failed_count = int(db.execute(
                    "SELECT COUNT(*) FROM admin_customer_notifications "
                    "WHERE UPPER(TRIM(status))='FAILED'"
                ).fetchone()[0] or 0)
            else:
                failed_count = 0
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("No se pudo consultar la cola prioritaria de notificaciones.")
        diagnostics.append("• NOTIFICACIONES: no se pudo consultar")

    if failed_count:
        alerts.append((
            2, failed_count, "P2 · ALTA",
            f"{failed_count} notificación(es) fallida(s)",
            "admin_notification_history:FAILED:1", "✕ REVISAR AVISOS FALLIDOS",
        ))

    # P2: entregas que requieren inspección antes de un posible reintento.
    if review_count:
        alerts.append((
            2, review_count, "P2 · ALTA",
            f"{review_count} entrega(s) en revisión, fallidas o listas para reintento",
            "admin_delivery_reviews", "⚠ ABRIR REVISIÓN DE ENTREGAS",
        ))

    # P1/P2: incidencias del último diagnóstico técnico.
    try:
        health_count, health_states = _get_admin_health_alert_snapshot()
        if health_count is None:
            diagnostics.append("• SYSTEM HEALTH: todavía no hay diagnóstico guardado")
        elif health_count:
            errors = sum(1 for _, state, _ in health_states if str(state).upper() == "ERROR")
            warnings = sum(1 for _, state, _ in health_states if str(state).upper() == "WARN")
            severity = 1 if errors else 2
            severity_label = "P1 · CRÍTICA" if errors else "P2 · ALTA"
            alerts.append((
                severity, health_count, severity_label,
                f"SYSTEM HEALTH: {errors} error(es) y {warnings} aviso(s)",
                "admin_system_health", "⌁ ABRIR SYSTEM HEALTH",
            ))
        else:
            diagnostics.append("• SYSTEM HEALTH: todos los componentes están OK")
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("No se pudo consultar System Health en la cola prioritaria.")
        diagnostics.append("• SYSTEM HEALTH: no se pudo consultar")

    alerts.sort(key=lambda item: (item[0], -item[1], item[3]))
    if alerts:
        lines = []
        keyboard_rows = []
        for index, (_, count, severity, description, callback, button_label) in enumerate(alerts, 1):
            lines.append(
                f"{index}. {severity}\n"
                f"   {description}\n"
                f"   CASOS: {count}"
            )
            keyboard_rows.append([
                InlineKeyboardButton(button_label, callback_data=callback, style="danger")
            ])
        body = "\n\n".join(lines)
    else:
        body = "✓ No hay alertas operativas activas en las fuentes consultadas."
        keyboard_rows = []

    report = (
        "╔ UNARED // PRIORITY QUEUE ═══════╗\n"
        "▸ ACCESS: ROOT · MODE: READ ONLY\n"
        "▸ SORT: SEVERITY → CASE COUNT\n"
        "▸ WATCHDOG: SENDING > 5 MIN = STUCK CANDIDATE\n"
        "╚════════════════════════════════╝\n\n"
        "▸ CASOS QUE REQUIEREN ATENCIÓN\n"
        + body
        + ("\n\n▸ DIAGNÓSTICOS / FUENTES NO DISPONIBLES\n" + "\n".join(diagnostics) if diagnostics else "")
        + "\n\n▸ P1 = atención crítica · P2 = atención alta"
        + "\n▸ Esta cola solo organiza accesos; no envía avisos ni cambia estados."
    )

    keyboard_rows.extend([
        [InlineKeyboardButton("↻ ACTUALIZAR COLA", callback_data="admin_alert_priority")],
        [InlineKeyboardButton("⌁ CENTRO ALERTAS", callback_data="admin_system_health_alerts")],
        [InlineKeyboardButton("⌂ VOLVER AL PANEL", callback_data="admin_home")],
    ])
    await present_admin_text_report(update, report, InlineKeyboardMarkup(keyboard_rows))



def _save_admin_health_history(overall, errors, warnings, details, checked_at):
    """Store a compact technical summary without credentials or customer data."""
    path = _admin_health_history_path()
    with sqlite3.connect(path, timeout=5) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS admin_health_history ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, checked_at TEXT NOT NULL, "
            "overall TEXT NOT NULL, errors INTEGER NOT NULL, warnings INTEGER NOT NULL, "
            "details TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO admin_health_history (checked_at, overall, errors, warnings, details) "
            "VALUES (?, ?, ?, ?, ?)",
            (checked_at, overall, int(errors), int(warnings), str(details)[:3000]),
        )
        db.execute(
            "DELETE FROM admin_health_history WHERE id NOT IN "
            "(SELECT id FROM admin_health_history ORDER BY id DESC LIMIT 50)"
        )
        db.commit()


def admin_broadcast_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✍️ REDACTAR NOTICIA", callback_data="admin_broadcast_write", style="success")],
        [InlineKeyboardButton("📚 HISTORIAL DE CAMPAÑAS", callback_data="admin_broadcast_history")],
        [InlineKeyboardButton("⌂ VOLVER AL PANEL", callback_data="admin_home")],
    ])


def admin_broadcast_preview_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 CONFIRMAR Y ENVIAR A TODOS", callback_data="admin_broadcast_confirm", style="success")],
        [InlineKeyboardButton("✏️ EDITAR TEXTO", callback_data="admin_broadcast_write")],
        [InlineKeyboardButton("✕ CANCELAR", callback_data="admin_broadcast_cancel", style="danger")],
    ])


async def admin_broadcast_screen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Abre el centro de difusión sin depender de que la tabla de clientes ya exista."""
    if not is_admin(update.effective_user):
        return

    total = 0
    customers_available = False
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute("PRAGMA busy_timeout=20000")
            table_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_customers'"
            ).fetchone()
            if table_exists:
                columns = {row[1] for row in db.execute("PRAGMA table_info(unared_customers)")}
                if "telegram_id" in columns:
                    total = int(db.execute("SELECT COUNT(DISTINCT telegram_id) FROM unared_customers").fetchone()[0])
                    customers_available = True
    except (sqlite3.Error, OSError):
        logger.exception("No se pudo consultar el total de clientes al abrir el Centro de Noticias.")

    customer_line = (
        f"👥 CLIENTES REGISTRADOS: {total}"
        if customers_available
        else "⚠️ LISTA DE CLIENTES: consulta temporalmente no disponible"
    )
    report = (
        "╔════════════════════════════╗\n"
        "║ UNARED // BROADCAST CENTER ║\n"
        "╚════════════════════════════╝\n"
        "📢 CENTRO DE NOTICIAS Y DIFUSIÓN\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        + customer_line + "\n\n"
        "Desde aquí podrás preparar comunicados para los clientes de UnaRed. "
        "Cada campaña requiere una vista previa y confirmación manual.\n\n"
        "▸ Editor de texto disponible en esta primera etapa.\n"
        "▸ Imágenes, enlaces y botones de canales se añadirán al editor multimedia."
    )
    await present_admin_text_report(update, report, admin_broadcast_keyboard())


async def admin_broadcast_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        return
    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_broadcast_campaigns'"
        ).fetchone()
        rows = db.execute(
            "SELECT campaign_id, body, total, sent, failed, created_at "
            "FROM admin_broadcast_campaigns ORDER BY campaign_id DESC LIMIT 10"
        ).fetchall() if exists else []
    if not rows:
        body = "Todavía no hay campañas enviadas."
    else:
        body = "\n\n".join(
            f"#{row[0]} · {row[5]}\n{str(row[1])[:180]}\n"
            f"Destinatarios: {row[2]} · Enviados: {row[3]} · Fallidos: {row[4]}"
            for row in rows
        )
    await update.effective_message.reply_text(
        "📚 UNARED // HISTORIAL DE CAMPAÑAS\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n" + body,
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("‹ VOLVER", callback_data="admin_broadcast"),
            InlineKeyboardButton("⌂ PANEL", callback_data="admin_home"),
        ]]),
        disable_web_page_preview=True,
    )


async def admin_broadcast_send(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        return
    draft = context.user_data.get("admin_broadcast_draft")
    if not isinstance(draft, dict) or not draft.get("body"):
        await update.effective_message.reply_text("⚠️ No hay una noticia preparada. Redacta el contenido primero.")
        return
    body = str(draft["body"])
    with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("""
            CREATE TABLE IF NOT EXISTS admin_broadcast_campaigns (
                campaign_id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                body TEXT NOT NULL,
                total INTEGER NOT NULL DEFAULT 0,
                sent INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        recipients = [
            int(row[0]) for row in db.execute(
                "SELECT telegram_id FROM unared_customers ORDER BY telegram_id"
            ).fetchall()
        ]
        cursor = db.execute(
            "INSERT INTO admin_broadcast_campaigns "
            "(admin_id, body, total, sent, failed, created_at) VALUES (?, ?, ?, 0, 0, ?)",
            (int(update.effective_user.id), body, len(recipients),
             datetime.now(ZoneInfo("America/Santo_Domingo")).isoformat(timespec="seconds")),
        )
        campaign_id = int(cursor.lastrowid)
    context.user_data.pop("admin_broadcast_draft", None)
    await update.effective_message.reply_text(
        f"⏳ CAMPAÑA #{campaign_id} INICIADA\nDestinatarios: {len(recipients)}\nEl envío se está procesando."
    )
    main_bot = context.application.bot_data.get("main_bot")
    if not main_bot:
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute("UPDATE admin_broadcast_campaigns SET failed=? WHERE campaign_id=?",
                       (len(recipients), campaign_id))
        await update.effective_message.reply_text("⚠️ No está disponible la conexión con el bot principal. No se envió ningún mensaje.")
        return
    sent = failed = 0
    for telegram_id in recipients:
        try:
            await main_bot.send_message(
                chat_id=telegram_id,
                text="📢 UNARED | NOTICIA IMPORTANTE\n\n" + body,
                disable_web_page_preview=False,
            )
            sent += 1
        except Exception as exc:
            failed += 1
            logger.info("Campaña %s: no se pudo enviar a %s (%s).",
                        campaign_id, telegram_id, type(exc).__name__)
        if (sent + failed) % 20 == 0:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute(
                    "UPDATE admin_broadcast_campaigns SET sent=?, failed=? WHERE campaign_id=?",
                    (sent, failed, campaign_id),
                )
            await asyncio.sleep(1.0)
    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
        db.execute(
            "UPDATE admin_broadcast_campaigns SET sent=?, failed=? WHERE campaign_id=?",
            (sent, failed, campaign_id),
        )
    await update.effective_message.reply_text(
        f"✓ CAMPAÑA #{campaign_id} FINALIZADA\n"
        f"👥 Destinatarios: {len(recipients)}\n"
        f"✓ Enviados: {sent}\n✕ Fallidos: {failed}\n\n"
        "Consulta el historial para revisar esta campaña.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📚 HISTORIAL", callback_data="admin_broadcast_history"),
            InlineKeyboardButton("⌂ PANEL", callback_data="admin_home"),
        ]]),
    )


async def admin_notification_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Muestra el registro global de notificaciones; permite filtrar fallidas y solo lee datos."""
    if not is_admin(update.effective_user):
        return
    query = update.callback_query
    parts = str(query.data).split(":") if query else []
    notification_filter = "ALL"
    raw_page = "1"
    if len(parts) >= 3 and parts[1].upper() in {"ALL", "FAILED"}:
        notification_filter = parts[1].upper()
        raw_page = parts[2]
    elif len(parts) >= 2:
        # Compatibilidad con botones antiguos admin_notification_history:<page>.
        raw_page = parts[1]
    try:
        page = max(1, int(raw_page))
    except (TypeError, ValueError):
        page = 1

    page_size = 8
    total = 0
    rows = []
    status_counts = {}
    read_error = None
    try:
        with sqlite3.connect(
            f"file:{os.path.abspath(DATABASE_PATH)}?mode=ro", uri=True, timeout=15
        ) as db:
            db.execute("PRAGMA busy_timeout=15000")
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_customer_notifications'"
            ).fetchone()
            if exists:
                columns = {row[1] for row in db.execute("PRAGMA table_info(admin_customer_notifications)")}
                required = {"notification_id", "telegram_id", "status", "delivery_mode", "created_at"}
                if not required.issubset(columns):
                    raise sqlite3.OperationalError("El esquema del historial no contiene las columnas esperadas.")
                admin_col = "admin_id" if "admin_id" in columns else "NULL"
                error_col = "error" if "error" in columns else "NULL"
                status_counts = {
                    str(status or "UNKNOWN").upper(): int(count or 0)
                    for status, count in db.execute(
                        """SELECT UPPER(COALESCE(status, 'UNKNOWN')), COUNT(*)
                           FROM admin_customer_notifications
                           GROUP BY UPPER(COALESCE(status, 'UNKNOWN'))"""
                    ).fetchall()
                }
                where_sql = " WHERE UPPER(status)=?" if notification_filter == "FAILED" else ""
                params = ("FAILED",) if notification_filter == "FAILED" else ()
                total = int(db.execute(
                    "SELECT COUNT(*) FROM admin_customer_notifications" + where_sql, params
                ).fetchone()[0])
                page_count = max(1, (total + page_size - 1) // page_size)
                page = min(page, page_count)
                rows = db.execute(
                    "SELECT notification_id, telegram_id, " + admin_col + ", status, delivery_mode, " +
                    error_col + ", created_at FROM admin_customer_notifications" + where_sql +
                    " ORDER BY notification_id DESC LIMIT ? OFFSET ?",
                    params + (page_size, (page - 1) * page_size),
                ).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("No se pudo leer el historial global de notificaciones.")
        read_error = "No se pudo leer el registro. Revisa los logs de Railway."

    if read_error:
        body = "⚠️ " + read_error
    elif not total:
        body = (
            "No hay notificaciones fallidas registradas."
            if notification_filter == "FAILED"
            else "Todavía no hay notificaciones registradas. Los próximos avisos enviados desde el panel aparecerán aquí."
        )
    else:
        status_labels = {
            "SENDING": "⏳ EN CURSO",
            "SENT": "✓ ENVIADA",
            "FAILED": "✕ FALLIDA",
            "UNKNOWN": "⚠ RESULTADO DESCONOCIDO",
        }
        lines = []
        for notification_id, telegram_id, admin_id, status, mode, error, created_at in rows:
            normalized_status = str(status).upper()
            safe_error = " ".join(str(error).split())[:100] if error else ""
            lines.append(
                f"#{notification_id} · {status_labels.get(normalized_status, normalized_status)}\n"
                f"Cliente: {telegram_id} · Admin: {admin_id if admin_id is not None else 'N/D'}\n"
                f"Modo: {mode or 'N/D'} · Fecha: {created_at or 'N/D'}"
                + (f"\nDetalle: {safe_error}" if safe_error else "")
            )
        body = "\n\n".join(lines)

    page_count = max(1, (total + page_size - 1) // page_size)
    filter_label = "SOLO FALLIDAS" if notification_filter == "FAILED" else "TODAS"
    status_summary = (
        f"⏳ EN CURSO: {status_counts.get('SENDING', 0)}  ·  "
        f"✓ ENVIADAS: {status_counts.get('SENT', 0)}\n"
        f"✕ FALLIDAS: {status_counts.get('FAILED', 0)}  ·  "
        f"⚠ DESCONOCIDAS: {status_counts.get('UNKNOWN', 0)}"
    )
    report = (
        "▤ UNARED // HISTORIAL DE NOTIFICACIONES\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        + status_summary + "\n"
        + f"FILTRO: {filter_label} · REGISTROS: {total} · PÁGINA: {page}/{page_count}\n\n"
        + body
        + "\n\n▸ Reintentos disponibles solo con confirmación manual"
    )
    keyboard_rows = [
        [
            InlineKeyboardButton(
                "✓ TODAS" if notification_filter == "ALL" else "VER TODAS",
                callback_data="admin_notification_history:ALL:1",
                style="success" if notification_filter == "ALL" else None,
            ),
            InlineKeyboardButton(
                "✕ SOLO FALLIDAS" if notification_filter == "FAILED" else "VER FALLIDAS",
                callback_data="admin_notification_history:FAILED:1",
                style="danger" if notification_filter == "FAILED" else None,
            ),
        ]
    ]
    if not read_error:
        for notification_id, telegram_id, admin_id, status, mode, error, created_at in rows:
            keyboard_rows.append([
                InlineKeyboardButton(
                    f"👤 CLIENTE · {telegram_id}",
                    callback_data=f"view_customer:{telegram_id}",
                    
                )
            ])
            if str(status).upper() == "FAILED":
                keyboard_rows.append([
                    InlineKeyboardButton(
                        f"↻ REINTENTAR AVISO · #{notification_id}",
                        callback_data=f"notify_retry_confirm:{notification_id}",
                        style="danger",
                    )
                ])
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton(
            "‹ ANTERIOR",
            callback_data=f"admin_notification_history:{notification_filter}:{page - 1}",
            
        ))
    if page < page_count:
        nav.append(InlineKeyboardButton(
            "SIGUIENTE ›",
            callback_data=f"admin_notification_history:{notification_filter}:{page + 1}",
            
        ))
    if nav:
        keyboard_rows.append(nav)
    keyboard_rows.append([InlineKeyboardButton(
        "↻ ACTUALIZAR",
        callback_data=f"admin_notification_history:{notification_filter}:{page}",
    )])
    keyboard_rows.append([InlineKeyboardButton("⌂ VOLVER AL PANEL", callback_data="admin_home")])
    await present_admin_text_report(update, report, InlineKeyboardMarkup(keyboard_rows))


async def admin_system_health_history(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the latest technical diagnostics; history reads are read-only."""
    if not is_admin(update.effective_user):
        return
    rows = []
    try:
        path = _admin_health_history_path()
        if os.path.isfile(path):
            with sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=5) as db:
                rows = db.execute(
                    "SELECT checked_at, overall, errors, warnings "
                    "FROM admin_health_history ORDER BY id DESC LIMIT 10"
                ).fetchall()
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("Could not read System Health history.")
        rows = None

    if rows is None:
        body = "No se pudo leer el historial técnico. Revisa los registros del servicio."
    elif not rows:
        body = "Todavía no hay diagnósticos guardados. Ejecuta SYSTEM HEALTH para crear el primero."
    else:
        body = "\n\n".join(
            f"{when}\n▸ {status} · ERRORES: {errors} · AVISOS: {warnings}"
            for when, status, errors, warnings in rows
        )

    report = (
        "⌁ SYSTEM HEALTH // HISTORIAL\n\n" + body
        + "\n\n▸ CONSERVACIÓN: ÚLTIMOS 50 REGISTROS"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("↻ REPETIR DIAGNÓSTICO", callback_data="admin_system_health")],
        [InlineKeyboardButton("⌂ VOLVER", callback_data="admin_system_health")],
        [InlineKeyboardButton("⌂ VOLVER AL PANEL", callback_data="admin_home")],
    ])
    await present_admin_text_report(update, report, keyboard)


async def admin_system_health(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Diagnóstico administrativo de solo lectura: SQLite, Telegram y WolvPay."""
    if not is_admin(update.effective_user):
        return

    checks = []
    component_states = {}
    warnings = 0
    errors = 0

    def add_check(label, state, detail):
        nonlocal warnings, errors
        if state == "ERROR":
            errors += 1
        elif state == "WARN":
            warnings += 1
        component_states[label] = state
        checks.append(f"{'✓' if state == 'OK' else '⚠' if state == 'WARN' else '✕'} {label}: {detail}")

    # Verifica la configuración de persistencia sin modificar el almacenamiento.
    storage_state, storage_detail = database_storage_status(database_path=DATABASE_PATH)
    add_check("PERSISTENCIA SQLITE", storage_state, storage_detail)

    # SQLite se abre en modo read-only; quick_check y sqlite_master no escriben datos.
    try:
        database_file = os.path.abspath(DATABASE_PATH)
        if not os.path.isfile(database_file):
            add_check("SQLITE", "ERROR", "No se encontró el archivo configurado")
        else:
            with sqlite3.connect(f"file:{database_file}?mode=ro", uri=True, timeout=5) as db:
                db.execute("PRAGMA busy_timeout=5000")
                integrity_row = db.execute("PRAGMA quick_check").fetchone()
                integrity = str(integrity_row[0] if integrity_row else "sin resultado").strip().lower()
                if integrity == "ok":
                    size_mb = os.path.getsize(database_file) / (1024 * 1024)
                    add_check("SQLITE", "OK", f"Integridad correcta · {size_mb:.2f} MB")
                else:
                    add_check("SQLITE", "ERROR", f"quick_check: {integrity[:120]}")

                tables = {
                    row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                core_tables = ("unared_customers", "unared_interactions")
                missing_core = [name for name in core_tables if name not in tables]
                if missing_core:
                    add_check("CLIENTES / ACTIVIDAD", "WARN", "Faltan tablas: " + ", ".join(missing_core))
                else:
                    add_check("CLIENTES / ACTIVIDAD", "OK", "Tablas principales disponibles")

                invoice_tables = (
                    "bill_invoices", "dayler_invoices", "pyp_invoices", "demo_bot_invoices",
                    "pages_invoices", "icloud_invoices", "loans_invoices",
                    "edit_upload_invoices", "ssn_assistance_invoices", "wallet_topup_invoices",
                    "bank_statement_invoices",
                )
                invoice_tables_found = sum(1 for name in invoice_tables if name in tables)
                if invoice_tables_found:
                    add_check("FACTURACIÓN LOCAL", "OK", f"{invoice_tables_found}/{len(invoice_tables)} tablas de facturas disponibles")
                else:
                    add_check("FACTURACIÓN LOCAL", "WARN", "No se encontraron tablas de facturas conocidas")

                delivery_tables = ("invoice_delivery_status", "invoice_delivery_attempts")
                delivery_found = sum(1 for name in delivery_tables if name in tables)
                if delivery_found == len(delivery_tables):
                    add_check("CONTROL DE ENTREGAS", "OK", "Registro y auditoría disponibles")
                elif delivery_found:
                    add_check("CONTROL DE ENTREGAS", "WARN", f"{delivery_found}/2 tablas disponibles")
                else:
                    add_check("CONTROL DE ENTREGAS", "WARN", "Aún no existen las tablas de entregas")
    except (sqlite3.Error, OSError, ValueError) as exc:
        logger.exception("Falló el diagnóstico de SQLite.")
        add_check("SQLITE", "ERROR", f"No se pudo completar la revisión ({type(exc).__name__})")

    try:
        bot_identity = await context.bot.get_me()
        add_check("TELEGRAM API", "OK", f"Conexión autenticada · @{bot_identity.username or 'bot'}")
    except Exception as exc:
        logger.exception("Falló la comprobación de conexión con Telegram.")
        add_check("TELEGRAM API", "ERROR", f"Sin respuesta válida ({type(exc).__name__})")

    if not WOLVPAY_API_KEY:
        add_check("WOLVPAY API", "WARN", "Falta WOLVPAY_API_KEY en el entorno")
    else:
        try:
            timeout = aiohttp.ClientTimeout(total=8, connect=4)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    f"{WOLVPAY_API_URL}/invoices",
                    params={"page": 1, "limit": 1},
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status == 200 and isinstance(payload, dict) and payload.get("success") is True:
                        add_check("WOLVPAY API", "OK", "Autenticación y endpoint de facturas responden")
                    else:
                        add_check("WOLVPAY API", "ERROR", f"Respuesta no válida · HTTP {response.status}")
        except Exception as exc:
            logger.exception("Falló la comprobación de conexión con WolvPay.")
            add_check("WOLVPAY API", "ERROR", f"Sin respuesta válida ({type(exc).__name__})")

    overall = "ALL SYSTEMS NOMINAL" if errors == 0 and warnings == 0 else (
        "ATTENTION REQUIRED" if errors else "PARTIAL / CHECK WARNINGS"
    )
    report = (
        "⌁ SYSTEM HEALTH // DIAGNÓSTICO\n\n"
        f"▸ ESTADO: {overall}\n"
        f"▸ ERRORES: {errors}  ·  AVISOS: {warnings}\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━\n"
        + "\n".join(checks)
        + "\n\n▸ MODO: SOLO LECTURA"
        + "\n▸ ÚLTIMA REVISIÓN: "
        + datetime.now(ZoneInfo("America/Santo_Domingo")).strftime("%Y-%m-%d %H:%M:%S")
    )
    checked_at = datetime.now(ZoneInfo("America/Santo_Domingo")).strftime("%Y-%m-%d %H:%M:%S")
    try:
        _save_admin_health_history(overall, errors, warnings, "\n".join(checks), checked_at)
        _save_admin_health_state_changes(component_states, checked_at)
    except (sqlite3.Error, OSError, ValueError):
        logger.exception("Could not save System Health history.")

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("↻ EJECUTAR", callback_data="admin_system_health")],
        [InlineKeyboardButton("▤ VER HISTORIAL", callback_data="admin_system_health_history")],
        [InlineKeyboardButton("⌂ VOLVER AL PANEL", callback_data="admin_home")],
    ])
    await present_admin_text_report(update, report, keyboard)


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        await update.effective_message.reply_text("⛔ Panel privado.")
        return

    paid_without_delivery, delivery_review_count = get_admin_delivery_alert_counts()
    health_alert_count = get_admin_health_alert_count()
    if paid_without_delivery is None or delivery_review_count is None:
        delivery_alert_line = "▸ DELIVERY ALERTS: NO DISPONIBLES · REVISAR LOGS"
    else:
        delivery_alert_line = (
            f"▸ PAGADAS SIN ENTREGA: {paid_without_delivery}  ·  "
            f"EN REVISIÓN: {delivery_review_count}"
        )

    caption = (
        "╔══════════════════════╗\n"
        "║  UNARED // ADMIN OS  ║\n"
        "╚══════════════════════╝\n"
        "▸ SYSTEM: ONLINE   ▸ ACCESS: ROOT\n"
        "▸ MODE: RETRO TERMINAL / CYBERPUNK\n"
        + ("▸ PUBLIC BOT: MAINTENANCE\n" if get_public_bot_maintenance() else "▸ PUBLIC BOT: ONLINE\n")
        + "▸ ADMIN BOT: ONLINE\n"
        "▸ WOLVPAY: /reenviarconfirmacion ID_FACTURA (solo FAILED)\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "CONSOLA PRIVADA DE CONTROL\n"
        + delivery_alert_line + "\n"
        + ("▸ SYSTEM HEALTH: SIN DIAGNÓSTICO\n" if health_alert_count is None else f"▸ SYSTEM HEALTH: {health_alert_count} ALERTAS ACTIVAS\n")
        + "━━━━━━━━━━━━━━━━━━━━\n"
        "Selecciona un módulo para gestionar clientes, "
        "supervisar actividad y controlar facturación."
    )
    keyboard = admin_dashboard_keyboard(paid_without_delivery, delivery_review_count, health_alert_count)
    query = update.callback_query
    message = query.message if query else None

    # Si ya existe una publicación con foto, actualizarla sin crear otro mensaje.
    if message and message.photo:
        try:
            await message.edit_caption(caption=caption, reply_markup=keyboard)
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.warning("No se pudo actualizar la portada actual del panel: %s", exc)

    # Al volver desde una sección, retirar el mensaje de texto para no duplicar el panel.
    if message and not message.photo:
        try:
            await message.delete()
        except Exception as exc:
            logger.warning("No se pudo retirar el mensaje anterior del panel: %s", exc)

    # Portada, texto y teclado viajan juntos en un único mensaje de Telegram.
    try:
        photo_source = context.application.bot_data.get("admin_panel_photo_file_id")
        if not photo_source:
            photo_source = ADMIN_PANEL_PHOTO_URL
        sent_message = await update.effective_message.reply_photo(
            photo=photo_source,
            caption=caption,
            reply_markup=keyboard,
            connect_timeout=3,
            read_timeout=5,
            write_timeout=5,
            pool_timeout=3,
        )
        if sent_message.photo:
            context.application.bot_data["admin_panel_photo_file_id"] = sent_message.photo[-1].file_id
    except Exception:
        logger.exception("No se pudo enviar la portada integrada; se entrega el menú de respaldo.")
        await update.effective_message.reply_text(
            caption,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )


def begin_admin_customer_notification(telegram_id, admin_id):
    """Reserva atómicamente un aviso y evita dobles envíos recientes al mismo cliente."""
    now = datetime.now(ZoneInfo("America/Santo_Domingo"))
    now_text = now.isoformat(timespec="seconds")
    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
        db.execute("PRAGMA busy_timeout=20000")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS admin_customer_notifications (
                notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                admin_id INTEGER,
                status TEXT NOT NULL,
                delivery_mode TEXT NOT NULL DEFAULT '',
                error TEXT,
                created_at TEXT NOT NULL
            )
        """)
        latest = db.execute(
            """SELECT status, delivery_mode, created_at FROM admin_customer_notifications
               WHERE telegram_id=? AND status IN ('SENDING', 'SENT', 'FAILED')
               ORDER BY notification_id DESC LIMIT 1""",
            (int(telegram_id),),
        ).fetchone()
        if latest:
            try:
                last_at = datetime.fromisoformat(str(latest[2]))
                # Permitir corregir pronto un aviso que solo pudo salir como texto.
                # Mantener una ventana mayor para envíos ambiguos o ya enviados con foto.
                if latest[0] in {"SENDING", "FAILED"}:
                    cooldown = timedelta(seconds=300)
                elif str(latest[1] or "").startswith("solo texto"):
                    cooldown = timedelta(seconds=15)
                else:
                    cooldown = timedelta(seconds=60)
                if now - last_at < cooldown:
                    db.rollback()
                    return None
            except (TypeError, ValueError):
                # Una fecha antigua/ilegible no debe bloquear indefinidamente al cliente.
                pass
        cursor = db.execute(
            """INSERT INTO admin_customer_notifications
               (telegram_id, admin_id, status, delivery_mode, error, created_at)
               VALUES (?, ?, 'SENDING', '', NULL, ?)""",
            (int(telegram_id), int(admin_id) if admin_id is not None else None, now_text),
        )
        return int(cursor.lastrowid)


def finish_admin_customer_notification(notification_id, status, delivery_mode="", error=None):
    """Cierra la reserva con el resultado confirmado por Telegram."""
    safe_status = str(status or "").upper()
    if safe_status not in {"SENT", "FAILED"}:
        raise ValueError("Estado final de notificación no permitido.")
    safe_error = str(error)[:500] if error else None
    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
        db.execute("PRAGMA busy_timeout=20000")
        cursor = db.execute(
            """UPDATE admin_customer_notifications
               SET status=?, delivery_mode=?, error=?
               WHERE notification_id=? AND status='SENDING'""",
            (safe_status, str(delivery_mode or "")[:80], safe_error, int(notification_id)),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("No se pudo cerrar la reserva de notificación.")


async def admin_customer_details(update: Update, context: ContextTypes.DEFAULT_TYPE, telegram_id: int):
    """Muestra una ficha administrativa consolidada sin modificar datos del cliente."""
    if not is_admin(update.effective_user):
        return

    customer = {"username": "", "name": "", "first_seen": "", "last_seen": ""}
    wallet_balance = Decimal("0.00")
    invoice_count = 0
    paid_count = 0
    paid_total = Decimal("0")
    invoice_status_counts = {}
    recent_activity = []
    recent_deliveries = []
    recent_delivery_states = []
    delivery_state_counts = {}
    recent_notifications = []
    recent_invoices = []
    paid_without_delivery = []
    delivery_invoice_ids = set()
    delivery_status_by_invoice = {}
    delivery_lookup_ready = False
    pending_delivery_actions = []

    try:
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute("PRAGMA busy_timeout=20000")
            wallet_balance = get_wallet_balance(db, telegram_id)
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_customers'"
            ).fetchone()
            if exists:
                columns = {row[1] for row in db.execute("PRAGMA table_info(unared_customers)")}
                if "telegram_id" in columns:
                    fields = [col if col in columns else "''" for col in
                              ("username", "full_name", "first_seen", "last_seen")]
                    row = db.execute(
                        "SELECT " + ", ".join(fields) +
                        " FROM unared_customers WHERE telegram_id=?", (telegram_id,)
                    ).fetchone()
                    if row:
                        customer.update({
                            "username": row[0] or "", "name": row[1] or "",
                            "first_seen": row[2] or "", "last_seen": row[3] or ""
                        })

            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_interactions'"
            ).fetchone()
            if exists:
                columns = {row[1] for row in db.execute("PRAGMA table_info(unared_interactions)")}
                if "telegram_id" in columns:
                    fields = [col if col in columns else "''" for col in
                              ("username", "full_name", "button_label", "button_key", "created_at")]
                    interaction_order = (
                        "created_at DESC, rowid DESC" if "created_at" in columns else "rowid DESC"
                    )
                    recent_activity = db.execute(
                        "SELECT " + ", ".join(fields) +
                        f" FROM unared_interactions WHERE telegram_id=? ORDER BY {interaction_order} LIMIT 5",
                        (telegram_id,)
                    ).fetchall()
                    if recent_activity:
                        customer["username"] = customer["username"] or recent_activity[0][0] or ""
                        customer["name"] = customer["name"] or recent_activity[0][1] or ""
                        customer["last_seen"] = customer["last_seen"] or recent_activity[0][4] or ""

            # Historial opcional de intentos, estrictamente de solo lectura.
            attempts_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_attempts'"
            ).fetchone()
            if attempts_exists:
                attempt_columns = {row[1] for row in db.execute("PRAGMA table_info(invoice_delivery_attempts)")}
                if {"telegram_id", "invoice_id", "status", "attempted_at"}.issubset(attempt_columns):
                    finished_col = "finished_at" if "finished_at" in attempt_columns else "NULL"
                    error_col = "last_error" if "last_error" in attempt_columns else "NULL"
                    order_col = "attempt_id" if "attempt_id" in attempt_columns else "rowid"
                    recent_deliveries = db.execute(
                        "SELECT invoice_id, status, attempted_at, " + finished_col + ", " + error_col +
                        " FROM invoice_delivery_attempts WHERE telegram_id=? ORDER BY " + order_col + " DESC LIMIT 5",
                        (telegram_id,),
                    ).fetchall()

            # Estado canónico actual de entregas para este cliente, solo lectura.
            delivery_status_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
            ).fetchone()
            if delivery_status_exists:
                delivery_status_columns = {
                    row[1] for row in db.execute("PRAGMA table_info(invoice_delivery_status)")
                }
                if {"invoice_id", "telegram_id", "status"}.issubset(delivery_status_columns):
                    delivered_at_col = "delivered_at" if "delivered_at" in delivery_status_columns else "NULL"
                    attempted_at_col = "attempted_at" if "attempted_at" in delivery_status_columns else "NULL"
                    error_col = "last_error" if "last_error" in delivery_status_columns else "NULL"
                    delivery_rows = db.execute(
                        "SELECT invoice_id, status, " + delivered_at_col + ", " +
                        attempted_at_col + ", " + error_col +
                        " FROM invoice_delivery_status WHERE telegram_id=? ORDER BY rowid DESC LIMIT 8",
                        (telegram_id,),
                    ).fetchall()
                    recent_delivery_states = delivery_rows
                    for _, state, _, _, _ in delivery_rows:
                        normalized = str(state or "UNKNOWN").strip().upper()
                        delivery_state_counts[normalized] = delivery_state_counts.get(normalized, 0) + 1

            # Auditoría opcional de notificaciones administrativas, solo lectura.
            notifications_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_customer_notifications'"
            ).fetchone()
            if notifications_exists:
                notification_columns = {
                    row[1] for row in db.execute("PRAGMA table_info(admin_customer_notifications)")
                }
                if {"telegram_id", "status", "delivery_mode", "created_at"}.issubset(notification_columns):
                    error_col = "error" if "error" in notification_columns else "NULL"
                    order_col = "notification_id" if "notification_id" in notification_columns else "rowid"
                    recent_notifications = db.execute(
                        "SELECT status, delivery_mode, created_at, " + error_col +
                        " FROM admin_customer_notifications WHERE telegram_id=? ORDER BY " +
                        order_col + " DESC LIMIT 5",
                        (telegram_id,),
                    ).fetchall()

            # IDs de facturas con registro de entrega para detectar pagos aún sin entrega.
            delivery_lookup_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
            ).fetchone()
            if delivery_lookup_exists:
                delivery_lookup_columns = {
                    row[1] for row in db.execute("PRAGMA table_info(invoice_delivery_status)")
                }
                if {"invoice_id", "telegram_id"}.issubset(delivery_lookup_columns):
                    delivery_lookup_ready = True
                    delivery_rows_all = db.execute(
                        "SELECT invoice_id, status FROM invoice_delivery_status WHERE telegram_id=?",
                        (telegram_id,),
                    ).fetchall()
                    delivery_invoice_ids = {str(row[0]) for row in delivery_rows_all}
                    delivery_status_by_invoice = {
                        str(row[0]): str(row[1] or "").strip().upper()
                        for row in delivery_rows_all
                    }

            for table in INVOICE_TABLES:
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if not exists:
                    continue
                columns = {row[1] for row in db.execute("PRAGMA table_info(" + table + ")")}
                if not {"telegram_id", "status"}.issubset(columns):
                    continue
                amount_field = "amount" if "amount" in columns else "0"
                invoice_field = "invoice_id" if "invoice_id" in columns else "rowid"
                created_field = next(
                    (field for field in ("created_at", "created", "timestamp", "date", "paid_at")
                     if field in columns),
                    None,
                )
                created_sql = created_field if created_field else "''"
                for invoice_id, status, amount, created_at in db.execute(
                    "SELECT " + invoice_field + ", status, " + amount_field + ", " + created_sql +
                    " FROM " + table + " WHERE telegram_id=?",
                    (telegram_id,)
                ).fetchall():
                    state = str(status or "UNKNOWN").strip().upper()
                    invoice_count += 1
                    invoice_status_counts[state] = invoice_status_counts.get(state, 0) + 1
                    try:
                        amount_value = Decimal(str(amount or "0"))
                        amount_label = f"USD {amount_value:,.2f}" if amount_value.is_finite() else "N/D"
                    except (InvalidOperation, ValueError, TypeError):
                        amount_value = Decimal("0")
                        amount_label = "N/D"
                    recent_invoices.append((
                        str(created_at or ""), str(table), str(invoice_id), state, amount_label
                    ))
                    if state == "PAID":
                        paid_count += 1
                        if amount_label != "N/D" and amount_value >= 0:
                            paid_total += amount_value
                        if delivery_lookup_ready and "invoice_id" in columns:
                            delivery_state = delivery_status_by_invoice.get(str(invoice_id), "")
                            if not delivery_state:
                                paid_without_delivery.append((
                                    str(created_at or ""), str(table), str(invoice_id), amount_label
                                ))
                                pending_delivery_actions.append((
                                    str(created_at or ""), str(table), str(invoice_id), amount_label
                                ))
                            elif delivery_state == "RETRY_READY":
                                pending_delivery_actions.append((
                                    str(created_at or ""), str(table), str(invoice_id), amount_label
                                ))
    except sqlite3.Error:
        logger.exception("No se pudo construir la ficha administrativa del cliente %s.", telegram_id)
        await update.effective_message.reply_text(
            "⚠️ No se pudo cargar la ficha del cliente. Revisa los registros de Railway."
        )
        return

    if (
        not customer["name"] and not customer["username"]
        and not invoice_count and not recent_activity
        and Decimal(str(wallet_balance)) == Decimal("0.00")
    ):
        await update.effective_message.reply_text(
            "No encontramos registros de ese cliente en la base de datos."
        )
        return

    activity_lines = [
        f"• {label or key or 'Interacción'} — {created_at or 'Fecha no disponible'}"
        for username, name, label, key, created_at in recent_activity
    ]
    status_labels = {
        "PAID": "Pagadas",
        "PENDING": "Pendientes",
        "EXPIRED": "Expiradas",
        "UNDERPAID": "Pago incompleto",
        "CANCELLED": "Canceladas",
        "FAILED": "Fallidas",
    }
    status_lines = [
        f"• {status_labels.get(state, state.title())}: {count}"
        for state, count in sorted(invoice_status_counts.items())
    ]
    invoice_history_lines = []
    service_labels = {
        "bill_invoices": "Facturación",
        "dayler_invoices": "Dayler",
        "pyp_invoices": "PYP",
        "demo_bot_invoices": "Demo Bot",
        "pages_invoices": "Páginas web",
        "icloud_invoices": "iCloud",
        "loans_invoices": "Préstamos",
        "edit_upload_invoices": "Edición / carga",
        "bank_statement_invoices": "Estados bancarios",
    }
    for created_at, table_name, invoice_id, state, amount_label in sorted(
        recent_invoices, key=lambda item: item[0], reverse=True
    )[:10]:
        state_label = status_labels.get(state, state.title())
        invoice_history_lines.append(
            f"• {service_labels.get(table_name, table_name)} · #{invoice_id} · {state_label} · "
            f"{amount_label} · {created_at or 'Fecha N/D'}"
        )
    paid_without_delivery_lines = [
        f"• {service_labels.get(table_name, table_name)} · Factura #{invoice_id} · {amount_label} · {created_at or 'Fecha N/D'}"
        for created_at, table_name, invoice_id, amount_label in sorted(
            paid_without_delivery, key=lambda item: item[0], reverse=True
        )[:10]
    ]
    pending_invoice_lines = [
        f"• {service_labels.get(table_name, table_name)} · Factura #{invoice_id} · "
        f"{status_labels.get(state, state.title())} · {amount_label} · {created_at or 'Fecha N/D'}"
        for created_at, table_name, invoice_id, state, amount_label in sorted(
            recent_invoices,
            key=lambda item: item[0],
            reverse=True,
        )
        if state in {"PENDING", "CONFIRMING_PAYMENT", "PAYMENT_DETECTED", "UNDERPAID", "INCOMPLETE", "PAYMENT_PROCESSING"}
    ][:10]
    pending_delivery_lines = [
        f"• {service_labels.get(table_name, table_name)} · Factura #{invoice_id} · "
        f"{amount_label} · {'REINTENTO AUTORIZADO' if delivery_status_by_invoice.get(invoice_id) == 'RETRY_READY' else 'PAGO CONFIRMADO / SIN ENTREGA'}"
        for created_at, table_name, invoice_id, amount_label in sorted(
            pending_delivery_actions, key=lambda item: item[0], reverse=True
        )[:10]
    ]
    delivery_labels = {
        "SENT": "ENTREGADA",
        "SENDING": "ENVIANDO",
        "FAILED": "FALLIDA",
        "REVIEW": "EN REVISIÓN",
        "RETRY_READY": "REINTENTO AUTORIZADO",
    }
    delivery_lines = [
        f"• {delivery_labels.get(str(state or '').upper(), str(state or 'DESCONOCIDO').upper())} — Factura {invoice_id} — {attempted_at or 'Fecha no disponible'}"
        + (f" — Error: {str(error)[:120]}" if error else "")
        for invoice_id, state, attempted_at, finished_at, error in recent_deliveries
    ]
    delivery_state_labels = {
        "SENT": "ENTREGADA",
        "SENDING": "EN PROCESO",
        "FAILED": "FALLIDA",
        "REVIEW": "EN REVISIÓN",
        "RETRY_READY": "REINTENTO AUTORIZADO",
    }
    delivery_summary_lines = [
        f"• {delivery_state_labels.get(state, state)}: {count}"
        for state, count in sorted(delivery_state_counts.items())
    ]
    delivery_current_lines = [
        f"• Factura {invoice_id} · {delivery_state_labels.get(str(state or '').upper(), str(state or 'DESCONOCIDO').upper())}"
        + (f" · Entregada: {delivered_at}" if delivered_at else "")
        + (f" · Último intento: {attempted_at}" if attempted_at else "")
        + (f" · Error: {str(error)[:100]}" if error else "")
        for invoice_id, state, delivered_at, attempted_at, error in recent_delivery_states
    ]
    notification_labels = {
        "SENDING": "EN CURSO",
        "SENT": "ENVIADA",
        "FAILED": "FALLIDA",
        "UNKNOWN": "RESULTADO DESCONOCIDO",
    }
    notification_lines = [
        f"• {notification_labels.get(str(state or '').upper(), str(state or 'DESCONOCIDO').upper())} — "
        f"{mode or 'Modalidad no registrada'} — {created_at or 'Fecha no disponible'}"
        + (f" — Detalle: {str(error)[:100]}" if error else "")
        for state, mode, created_at, error in recent_notifications
    ]

    # Cronología unificada: combina eventos ya consultados sin escribir en la BD.
    timeline_events = []
    for created_at, table_name, invoice_id, state, amount_label in recent_invoices:
        timeline_events.append((
            created_at, "FACTURA",
            f"{service_labels.get(table_name, table_name)} #{invoice_id} · "
            f"{status_labels.get(state, state.title())} · {amount_label}"
        ))
    for invoice_id, state, delivered_at, attempted_at, error in recent_delivery_states:
        event_date = delivered_at or attempted_at or ""
        detail = f"Entrega factura #{invoice_id} · {delivery_state_labels.get(str(state or '').upper(), str(state or 'DESCONOCIDO').upper())}"
        if error:
            detail += f" · {str(error)[:70]}"
        timeline_events.append((event_date, "ENTREGA", detail))
    for invoice_id, state, attempted_at, finished_at, error in recent_deliveries:
        detail = f"Intento factura #{invoice_id} · {delivery_labels.get(str(state or '').upper(), str(state or 'DESCONOCIDO').upper())}"
        if error:
            detail += f" · {str(error)[:70]}"
        timeline_events.append((attempted_at or finished_at or "", "INTENTO", detail))
    for state, mode, created_at, error in recent_notifications:
        detail = f"Aviso administrativo · {notification_labels.get(str(state or '').upper(), str(state or 'DESCONOCIDO').upper())} · {mode or 'sin modalidad'}"
        if error:
            detail += f" · {str(error)[:70]}"
        timeline_events.append((created_at or "", "AVISO", detail))
    for username, name, label, key, created_at in recent_activity:
        timeline_events.append((created_at or "", "ACTIVIDAD", label or key or "Interacción"))
    timeline_lines = [
        f"• {event_date or 'Fecha N/D'} · [{event_type}] {detail}"
        for event_date, event_type, detail in sorted(
            timeline_events, key=lambda item: item[0], reverse=True
        )[:8]
    ]

    report = (
        "👤 FICHA INDIVIDUAL DEL CLIENTE\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "▸ PERFIL\n"
        f"Nombre: {customer['name'] or 'Sin nombre'}\n"
        f"Usuario: @{customer['username'].lstrip('@') if customer['username'] else 'Sin username'}\n"
        f"Telegram ID: {telegram_id}\n"
        f"💰 Saldo disponible: US${Decimal(str(wallet_balance)).quantize(Decimal('0.01')):.2f}\n"
        f"Primer registro: {customer['first_seen'] or 'No disponible'}\n"
        f"Última actividad: {customer['last_seen'] or 'No disponible'}\n\n"
        "▸ CRONOLOGÍA GENERAL (ÚLTIMOS 8 EVENTOS)\n"
        + ("\n".join(timeline_lines) if timeline_lines else "• Sin eventos cronológicos registrados") +
        "\n\n▸ RESUMEN DE FACTURACIÓN\n"
        f"Facturas registradas: {invoice_count}\n"
        f"Facturas pagadas: {paid_count}\n"
        f"Importe pagado: USD {paid_total:,.2f}\n"
        + ("\n".join(status_lines) if status_lines else "• Sin facturas registradas") +
        "\n\n▸ FACTURAS RECIENTES (ÚLTIMAS 10)\n"
        + ("\n".join(invoice_history_lines) if invoice_history_lines else "• Sin facturas localizadas") +
        "\n\n▸ PAGADAS SIN REGISTRO DE ENTREGA\n"
        + ("\n".join(paid_without_delivery_lines) if paid_without_delivery_lines else "• No se detectan facturas pagadas sin registro de entrega") +
        "\n\n▸ FACTURAS PENDIENTES DE PAGO\n"
        + ("\n".join(pending_invoice_lines) if pending_invoice_lines else "• No hay facturas pendientes de pago") +
        "\n\n▸ ENTREGAS PENDIENTES / AUTORIZADAS\n"
        + ("\n".join(pending_delivery_lines) if pending_delivery_lines else "• No hay entregas listas para ejecutar") +
        "\n\n▸ ESTADO ACTUAL DE ENTREGAS\n"
        + ("\n".join(delivery_summary_lines) if delivery_summary_lines else "• Sin estados de entrega registrados") +
        "\n\n▸ RECONCILIACIÓN POR FACTURA (ÚLTIMAS 8)\n"
        + ("\n".join(delivery_current_lines) if delivery_current_lines else "• Sin registros de estado actual") +
        "\n\n▸ HISTORIAL DE INTENTOS DE ENTREGA (ÚLTIMOS 5)\n"
        + ("\n".join(delivery_lines) if delivery_lines else "• Sin intentos de entrega registrados") +
        "\n\n▸ NOTIFICACIONES ADMINISTRATIVAS (ÚLTIMAS 5)\n"
        + ("\n".join(notification_lines) if notification_lines else "• Sin notificaciones registradas") +
        "\n\n▸ ACTIVIDAD RECIENTE\n"
        + ("\n".join(activity_lines) if activity_lines else "• Sin actividad registrada")
    )
    delivery_buttons = [
        [InlineKeyboardButton(
            f"📦 ENTREGAR · #{invoice_id}",
            callback_data=f"delivered:{invoice_id}",
        )]
        for created_at, table_name, invoice_id, amount_label in sorted(
            pending_delivery_actions, key=lambda item: item[0], reverse=True
        )[:5]
    ]
    keyboard = InlineKeyboardMarkup(
        customer_action_rows(telegram_id, customer["name"] or "Cliente", customer["username"])
        + delivery_buttons
        + [[InlineKeyboardButton("‹ VOLVER A CLIENTES", callback_data="admin_customers")],
           [InlineKeyboardButton("⌂ VOLVER AL PANEL", callback_data="admin_home")]]
    )
    # Telegram limita los mensajes de texto a 4096 caracteres. Mantener margen
    # para la cabecera Retro Terminal que agrega present_admin_text_report().
    if len(report) > 3500:
        report = report[:3400].rsplit("\n", 1)[0] + "\n\n⚠️ FICHA RESUMIDA: abre los módulos de facturación y entregas para consultar el historial completo."
    await present_admin_text_report(update, report, keyboard)

def fetch_latest_customer_interaction_rows(db, owner_id):
    """Devuelve identidad y fecha de la misma interacción más reciente por cliente."""
    table_exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_interactions'"
    ).fetchone()
    if not table_exists:
        return []

    columns = {
        row[1] for row in db.execute("PRAGMA table_info(unared_interactions)")
    }
    if "telegram_id" not in columns:
        return []

    username_expr = "latest.username" if "username" in columns else "''"
    name_expr = "latest.full_name" if "full_name" in columns else "''"
    date_expr = "latest.created_at" if "created_at" in columns else "''"
    latest_order = (
        "candidate.created_at DESC, candidate.rowid DESC"
        if "created_at" in columns else "candidate.rowid DESC"
    )
    return db.execute(
        f"""SELECT latest.telegram_id, {username_expr}, {name_expr}, {date_expr}
            FROM unared_interactions AS latest
            WHERE latest.telegram_id != ?
              AND latest.rowid = (
                  SELECT candidate.rowid
                  FROM unared_interactions AS candidate
                  WHERE candidate.telegram_id = latest.telegram_id
                  ORDER BY {latest_order}
                  LIMIT 1
              )""",
        (int(owner_id),),
    ).fetchall()


async def export_admin_customers(update: Update, context: ContextTypes.DEFAULT_TYPE, customer_filter="all"):
    """Exporta el directorio de clientes como CSV, en modo solo lectura."""
    if not is_admin(update.effective_user):
        return
    if customer_filter not in {"all", "username", "no_username", "purchased", "registered", "attention"}:
        customer_filter = "all"

    customers = {}
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            customer_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_customers'"
            ).fetchone()
            if customer_table:
                columns = {row[1] for row in db.execute("PRAGMA table_info(unared_customers)")}
                if "telegram_id" in columns:
                    username_col = "username" if "username" in columns else "''"
                    name_col = "full_name" if "full_name" in columns else "''"
                    first_col = "first_seen" if "first_seen" in columns else "''"
                    last_col = "last_seen" if "last_seen" in columns else "''"
                    for tid, username, name, first_seen, last_seen in db.execute(
                        f"SELECT telegram_id, {username_col}, {name_col}, {first_col}, {last_col} "
                        "FROM unared_customers"
                    ).fetchall():
                        customers[int(tid)] = {
                            "username": username or "", "name": name or "",
                            "first_seen": first_seen or "", "last_seen": last_seen or "",
                        }

            for tid, username, name, last_seen in fetch_latest_customer_interaction_rows(
                db, BOT_OWNER_ID
            ):
                tid = int(tid)
                current = customers.get(tid, {})
                customers[tid] = {
                    "username": username or current.get("username", ""),
                    "name": name or current.get("name", ""),
                    "first_seen": current.get("first_seen", ""),
                    "last_seen": max(
                        str(last_seen or ""), str(current.get("last_seen", ""))
                    ),
                }

            wallet_table_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_wallets'"
            ).fetchone()
            if wallet_table_exists:
                for tid, balance in db.execute(
                    "SELECT telegram_id, balance FROM unared_wallets"
                ).fetchall():
                    tid = int(tid)
                    current = customers.setdefault(tid, {
                        "username": "", "name": "", "first_seen": "", "last_seen": ""
                    })
                    current["balance"] = get_wallet_balance(db, tid)

        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            paid_counts = get_paid_customer_counts(db)

            # Estados de entrega por cliente: consulta opcional y solo lectura.
            delivery_counts = {}
            delivery_table_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
            ).fetchone()
            if delivery_table_exists:
                delivery_columns = {
                    column[1] for column in db.execute("PRAGMA table_info(invoice_delivery_status)")
                }
                if {"telegram_id", "status"}.issubset(delivery_columns):
                    for tid, state, count in db.execute(
                        """SELECT telegram_id, UPPER(TRIM(COALESCE(status, 'UNKNOWN'))), COUNT(*)
                           FROM invoice_delivery_status
                           GROUP BY telegram_id, UPPER(TRIM(COALESCE(status, 'UNKNOWN')))"""
                    ).fetchall():
                        try:
                            tid = int(tid)
                        except (TypeError, ValueError):
                            continue
                        delivery_counts.setdefault(tid, {})[str(state)] = int(count or 0)

        # Excluye registros históricos del propietario del directorio.
        customers.pop(int(BOT_OWNER_ID), None)
        for tid, data in customers.items():
            data["paid_count"] = paid_counts.get(int(tid), 0)
            data["balance"] = data.get("balance", "0.00")
            data["delivery_counts"] = delivery_counts.get(int(tid), {})
            data["delivery_attention_count"] = sum(
                data["delivery_counts"].get(state, 0)
                for state in ("FAILED", "REVIEW", "RETRY_READY")
            )

        def export_priority(item):
            data = item[1]
            attention = int(data.get("delivery_attention_count", 0))
            paid = int(data.get("paid_count", 0))
            tier = 2 if attention > 0 else 1 if paid > 0 else 0
            return tier, str(data.get("last_seen") or "")

        ordered = sorted(
            customers.items(),
            key=export_priority,
            reverse=True,
        )
        if customer_filter == "username":
            ordered = [(tid, data) for tid, data in ordered if str(data.get("username") or "").strip()]
        elif customer_filter == "no_username":
            ordered = [(tid, data) for tid, data in ordered if not str(data.get("username") or "").strip()]
        elif customer_filter == "purchased":
            ordered = [(tid, data) for tid, data in ordered if int(data.get("paid_count", 0)) > 0]
        elif customer_filter == "registered":
            ordered = [(tid, data) for tid, data in ordered if int(data.get("paid_count", 0)) == 0]
        elif customer_filter == "attention":
            ordered = [
                (tid, data) for tid, data in ordered
                if int(data.get("delivery_attention_count", 0)) > 0
            ]

        if not ordered:
            await update.effective_message.reply_text("ℹ️ No hay clientes para exportar con ese filtro.")
            return

        csv_text = StringIO()
        writer = csv.writer(csv_text)
        writer.writerow([
            "Telegram ID", "Nombre", "Username", "Primer registro", "Última actividad",
            "Facturas pagadas", "Saldo disponible (USD)", "Entregas fallidas", "Entregas en revisión",
            "Reintentos autorizados", "Entregas que requieren atención", "Prioridad",
        ])
        for tid, data in ordered:
            writer.writerow([
                tid,
                data.get("name") or "",
                ("@" + str(data.get("username")).lstrip("@")) if data.get("username") else "",
                data.get("first_seen") or "",
                data.get("last_seen") or "",
                int(data.get("paid_count", 0)),
                f"{Decimal(str(data.get('balance', '0.00'))).quantize(Decimal('0.01')):.2f}",
                int(data.get("delivery_counts", {}).get("FAILED", 0)),
                int(data.get("delivery_counts", {}).get("REVIEW", 0)),
                int(data.get("delivery_counts", {}).get("RETRY_READY", 0)),
                int(data.get("delivery_attention_count", 0)),
                (
                    "PRIORIDAD ALTA" if int(data.get("delivery_attention_count", 0)) > 0
                    else "SEGUIMIENTO" if int(data.get("paid_count", 0)) > 0
                    else "NORMAL"
                ),
            ])

        filename_time = datetime.now(ZoneInfo("America/Santo_Domingo")).strftime("%Y%m%d_%H%M")
        document = BytesIO(csv_text.getvalue().encode("utf-8-sig"))
        document.name = f"unared_clientes_{filename_time}.csv"
        await update.effective_message.reply_document(
            document=document,
            filename=document.name,
            caption=(
                "╔ UNARED // EXPORTACIÓN ═════════╗\n"
                f"▸ REGISTROS: {len(ordered)}\n"
                f"▸ FILTRO: {customer_filter.upper()}\n"
                "▸ FORMATO: CSV · UTF-8"
            ),
        )
    except Exception:
        logger.exception("No se pudo exportar el directorio de clientes.")
        await update.effective_message.reply_text(
            "⚠️ No se pudo generar la exportación. Revisa los registros de Railway."
        )


async def admin_customers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    page = 1
    customer_filter = "all"
    query = update.callback_query
    if query:
        callback_data = str(query.data)
        try:
            if callback_data.startswith("admin_customers:"):
                page = max(1, int(callback_data.split(":", 1)[1]))
            elif callback_data.startswith("admin_customers_filter:"):
                _, customer_filter, raw_page = callback_data.split(":", 2)
                page = max(1, int(raw_page))
                if customer_filter not in {"all", "username", "no_username", "purchased", "registered", "attention"}:
                    customer_filter = "all"
        except (ValueError, IndexError):
            page, customer_filter = 1, "all"
    if not is_admin(update.effective_user):
        if update.callback_query:
            await update.callback_query.answer("⛔ Acceso denegado.", show_alert=True)
        return

    try:
        customers = {}
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            for tid, username, name, last_seen in db.execute(
                "SELECT telegram_id, username, full_name, last_seen FROM unared_customers"
            ).fetchall():
                customers[int(tid)] = {
                    "username": username or "", "name": name or "",
                    "last_seen": last_seen or ""
                }

            # La ficha y la exportación comparten la misma fuente de identidad reciente.
            for tid, username, name, last_seen in fetch_latest_customer_interaction_rows(
                db, BOT_OWNER_ID
            ):
                tid = int(tid)
                current = customers.get(tid, {})
                customers[tid] = {
                    "username": username or current.get("username", ""),
                    "name": name or current.get("name", ""),
                    "last_seen": max(
                        str(last_seen or ""), str(current.get("last_seen", ""))
                    ),
                }

            wallet_table_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_wallets'"
            ).fetchone()
            if wallet_table_exists:
                for tid, balance in db.execute(
                    "SELECT telegram_id, balance FROM unared_wallets"
                ).fetchall():
                    tid = int(tid)
                    current = customers.setdefault(tid, {
                        "username": "", "name": "", "last_seen": ""
                    })
                    current["balance"] = get_wallet_balance(db, tid)

            paid_counts = get_paid_customer_counts(db)

            delivery_counts = {}
            delivery_table_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
            ).fetchone()
            if delivery_table_exists:
                delivery_columns = {
                    column[1] for column in db.execute("PRAGMA table_info(invoice_delivery_status)")
                }
                if {"telegram_id", "status"}.issubset(delivery_columns):
                    for tid, state, count in db.execute(
                        """SELECT telegram_id, UPPER(TRIM(COALESCE(status, 'UNKNOWN'))), COUNT(*)
                           FROM invoice_delivery_status
                           GROUP BY telegram_id, UPPER(TRIM(COALESCE(status, 'UNKNOWN')))"""
                    ).fetchall():
                        try:
                            tid = int(tid)
                        except (TypeError, ValueError):
                            continue
                        delivery_counts.setdefault(tid, {})[str(state)] = int(count or 0)

        # Evita que una fila histórica del propietario aparezca como cliente.
        customers.pop(int(BOT_OWNER_ID), None)
        for tid, data in customers.items():
            data["paid_count"] = paid_counts.get(int(tid), 0)
            data["balance"] = data.get("balance", "0.00")
            data["delivery_counts"] = delivery_counts.get(int(tid), {})
            data["delivery_attention_count"] = sum(
                data["delivery_counts"].get(state, 0)
                for state in ("FAILED", "REVIEW", "RETRY_READY")
            )

        def customer_priority(item):
            data = item[1]
            attention = int(data.get("delivery_attention_count", 0))
            paid = int(data.get("paid_count", 0))
            # Primero casos con atención manual; luego compradores; finalmente el resto.
            tier = 2 if attention > 0 else 1 if paid > 0 else 0
            return tier, str(data.get("last_seen", ""))

        ordered = sorted(
            customers.items(),
            key=customer_priority,
            reverse=True,
        )
        all_total = len(ordered)
        if customer_filter == "username":
            ordered = [item for item in ordered if str(item[1].get("username") or "").strip()]
        elif customer_filter == "no_username":
            ordered = [item for item in ordered if not str(item[1].get("username") or "").strip()]
        elif customer_filter == "purchased":
            ordered = [item for item in ordered if int(item[1].get("paid_count", 0)) > 0]
        elif customer_filter == "registered":
            ordered = [item for item in ordered if int(item[1].get("paid_count", 0)) == 0]
        elif customer_filter == "attention":
            ordered = [item for item in ordered if int(item[1].get("delivery_attention_count", 0)) > 0]
        total = len(ordered)
        username_total = sum(1 for _, data in customers.items() if str(data.get("username") or "").strip())
        no_username_total = all_total - username_total
        purchased_total = sum(
            1 for _, data in customers.items() if int(data.get("paid_count", 0)) > 0
        )
        registered_total = all_total - purchased_total
        attention_total = sum(
            1 for _, data in customers.items()
            if int(data.get("delivery_attention_count", 0)) > 0
        )
        followup_total = sum(
            1 for _, data in customers.items()
            if int(data.get("paid_count", 0)) > 0
            and int(data.get("delivery_attention_count", 0)) == 0
        )
        normal_total = all_total - attention_total - followup_total
        page_size = 12
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, total_pages)
        start_index = (page - 1) * page_size
        page_customers = ordered[start_index:start_index + page_size]
        lines = []
        for index, (tid, data) in enumerate(page_customers, start=start_index + 1):
            display_name = (data["name"] or "Cliente").strip()
            username = data["username"].strip().lstrip("@")
            profile_state = "● PERFIL LOCALIZABLE" if username else "○ SIN USERNAME PÚBLICO"
            last_seen = data.get("last_seen") or "Sin actividad registrada"
            paid_count = int(data.get("paid_count", 0))
            purchase_state = f"✓ COMPRADOR · {paid_count} PAGADA(S)" if paid_count else "○ SIN COMPRAS CONFIRMADAS"
            delivery_counts_for_customer = data.get("delivery_counts", {})
            attention_count = int(data.get("delivery_attention_count", 0))
            delivery_state = (
                f"⚠ ATENCIÓN MANUAL · {attention_count}"
                if attention_count else
                f"OK · {sum(delivery_counts_for_customer.values())} REGISTRO(S)"
            )
            priority_label = (
                "🔴 PRIORIDAD ALTA" if attention_count > 0
                else "🟡 SEGUIMIENTO" if paid_count > 0
                else "🟢 NORMAL"
            )
            lines.append(
                f"╭─ [{index:02d}] {display_name[:42]}\n"
                f"│  PRIORIDAD: {priority_label}\n"
                f"│  ESTADO DE PERFIL: {profile_state}\n"
                f"│  @{username if username else 'no_disponible'}\n"
                f"│  FACTURACIÓN: {purchase_state}\n"
                f"│  💰 SALDO: US${Decimal(str(data.get('balance', '0.00'))).quantize(Decimal('0.01')):.2f}\n"
                f"│  ENTREGAS: {delivery_state}\n"
                f"╰─ ÚLTIMA ACTIVIDAD: {last_seen}"
            )

        buttons = []
        for tid, data in page_customers:
            username = str(data.get("username") or "").strip().lstrip("@")
            if username:
                buttons.append([
                    InlineKeyboardButton(
                        "👤 IR AL PERFIL",
                        url=f"https://t.me/{username}",
                    ),
                    InlineKeyboardButton(
                        "🔔 NOTIFICAR",
                        callback_data=f"notify_customer:{int(tid)}",
                        style="danger",
                    ),
                ])
            else:
                buttons.append([
                    InlineKeyboardButton(
                        "🔔 NOTIFICAR",
                        callback_data=f"notify_customer:{int(tid)}",
                        style="danger",
                    ),
                ])
            buttons.append([
                InlineKeyboardButton("▣ VER FICHA", callback_data=f"customer_details:{int(tid)}"),
                InlineKeyboardButton("📋 COPIAR ID", callback_data=f"copy_id:{int(tid)}"),
            ])

        buttons.append([InlineKeyboardButton(
            "⌕ BUSCAR CLIENTE",
            callback_data="admin_search_prompt",
        )])
        # Filtros compactos en dos columnas; el filtro de atención conserva el rojo.
        buttons.extend([
            [
                InlineKeyboardButton(
                    f"{'● ' if customer_filter == 'all' else ''}TODOS ({all_total})",
                    callback_data="admin_customers_filter:all:1",
                    style="success" if customer_filter == "all" else None,
                ),
                InlineKeyboardButton(
                    f"{'● ' if customer_filter == 'username' else ''}USERNAME ({username_total})",
                    callback_data="admin_customers_filter:username:1",
                    style="success" if customer_filter == "username" else None,
                ),
            ],
            [
                InlineKeyboardButton(
                    f"{'● ' if customer_filter == 'no_username' else ''}SIN USERNAME ({no_username_total})",
                    callback_data="admin_customers_filter:no_username:1",
                    style="success" if customer_filter == "no_username" else None,
                ),
                InlineKeyboardButton(
                    f"{'● ' if customer_filter == 'purchased' else ''}COMPRAS ({purchased_total})",
                    callback_data="admin_customers_filter:purchased:1",
                    style="success" if customer_filter == "purchased" else None,
                ),
            ],
            [
                InlineKeyboardButton(
                    f"{'● ' if customer_filter == 'registered' else ''}SIN COMPRAS ({registered_total})",
                    callback_data="admin_customers_filter:registered:1",
                    style="success" if customer_filter == "registered" else None,
                ),
                InlineKeyboardButton(
                    f"{'● ' if customer_filter == 'attention' else ''}⚠ ATENCIÓN ({attention_total})",
                    callback_data="admin_customers_filter:attention:1",
                    style="danger" if customer_filter == "attention" else None,
                ),
            ],
        ])

        navigation = []
        if page > 1:
            navigation.append(InlineKeyboardButton(
                "‹ ANTERIOR",
                callback_data=f"admin_customers_filter:{customer_filter}:{page - 1}",
            ))
        if page < total_pages:
            navigation.append(InlineKeyboardButton(
                "SIGUIENTE ›",
                callback_data=f"admin_customers_filter:{customer_filter}:{page + 1}",
            ))
        if navigation:
            buttons.append(navigation)
        buttons.append([InlineKeyboardButton(
            "↻  ACTUALIZAR",
            callback_data=f"admin_customers_filter:{customer_filter}:{page}",
        )])
        buttons.append([InlineKeyboardButton(
            "⇩ EXPORTAR CSV",
            callback_data=f"admin_export_customers:{customer_filter}",
        )])
        buttons.append([InlineKeyboardButton("⌂  VOLVER AL PANEL", callback_data="admin_home")])

        range_start = start_index + 1 if total else 0
        range_end = min(start_index + page_size, total)
        report = (
            "👥 UNARED // DIRECTORIO DE CLIENTES\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"▸ TOTAL REGISTRADOS: {all_total}\n"
            f"▸ PRIORIDAD: ALTA {attention_total} · SEGUIMIENTO {followup_total} · NORMAL {normal_total}\n"
            f"▸ FILTRO: { {'all': 'TODOS', 'username': 'CON USERNAME', 'no_username': 'SIN USERNAME PÚBLICO', 'purchased': 'CON COMPRAS CONFIRMADAS', 'registered': 'SIN COMPRAS PAGADAS', 'attention': 'ENTREGAS CON ATENCIÓN MANUAL'}[customer_filter] }\n"
            f"▸ RESULTADOS: {total}  |  MOSTRANDO: {range_start}-{range_end}\n"
            f"▸ PÁGINA: {page}/{total_pages}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            + ("\n\n".join(lines) if lines else "Todavía no hay clientes registrados.")
        )
        await present_admin_text_report(
            update,
            report,
            InlineKeyboardMarkup(buttons),
        )
    except Exception:
        logger.exception("Error mostrando la lista de clientes en el panel administrativo.")
        if update.callback_query and update.callback_query.message:
            await update.callback_query.message.reply_text(
                "⚠️ No se pudo cargar la lista de clientes. Revisa los registros de Railway."
            )
        elif message:
            await message.reply_text(
                "⚠️ No se pudo cargar la lista de clientes. Revisa los registros de Railway."
            )


async def fetch_wolvpay_invoice_statistics():
    """Obtiene todas las facturas directamente de WolvPay, respetando su paginación."""
    if not WOLVPAY_API_KEY:
        raise RuntimeError("Falta configurar WOLVPAY_API_KEY en el entorno.")

    invoices = []
    page = 1
    total_pages = 1
    timeout = aiohttp.ClientTimeout(total=30)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        while page <= total_pages:
            async with session.get(
                f"{WOLVPAY_API_URL}/invoices",
                params={"page": page, "limit": 25},
                headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
            ) as response:
                payload = await response.json(content_type=None)
                if response.status != 200 or not payload.get("success", False):
                    message = payload.get("message") or payload.get("error") or f"HTTP {response.status}"
                    raise RuntimeError(f"WolvPay no pudo devolver las facturas: {message}")

            data = payload.get("data") or {}
            batch = data.get("invoices") or []
            if not isinstance(batch, list):
                raise RuntimeError("WolvPay devolvió una lista de facturas con formato inesperado.")
            invoices.extend(batch)

            pagination = data.get("pagination") or {}
            total_pages = int(pagination.get("total_pages") or page)
            if not batch:
                break
            page += 1

    return invoices


def admin_terminal_report(report: str) -> str:
    """Aplica la identidad Retro Terminal + Cyberpunk a cada módulo administrativo."""
    lines = str(report or "").splitlines()
    if not lines:
        return (
            "╔ UNARED // ADMIN CORE ═══════════╗\n"
            "▸ SYSTEM: ONLINE  ·  ACCESS: ROOT\n"
            "╚════════════════════════════════╝"
        )
    section = lines[0].strip()
    body = "\n".join(lines[1:]).lstrip()
    return (
        "╔ UNARED // ADMIN CORE ═══════════╗\n"
        "▸ SYSTEM: ONLINE  ·  ACCESS: ROOT\n"
        f"▸ MODULE: {section}\n"
        "╚════════════════════════════════╝\n\n"
        + body
    )

async def present_admin_text_report(update: Update, report: str, keyboard):
    """Presenta reportes con cabecera Retro Terminal en texto o sobre la portada."""
    report = admin_terminal_report(report)
    if not update.callback_query:
        await update.effective_message.reply_text(
            report,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        return

    message = update.callback_query.message
    try:
        if message.photo:
            # Telegram limita las captions a 1024 caracteres. Los reportes más
            # largos se envían como mensaje nuevo para no perder contenido.
            if len(report) <= 1024:
                await message.edit_caption(
                    caption=report,
                    reply_markup=keyboard,
                )
            else:
                # Publicar primero el reporte completo y retirar después la portada anterior
                # para que no queden dos teclados activos durante la navegación.
                await message.reply_text(
                    report,
                    reply_markup=keyboard,
                    disable_web_page_preview=True,
                )
                try:
                    await message.delete()
                except Exception as delete_error:
                    logger.warning(
                        "No se pudo retirar la portada anterior del reporte largo: %s",
                        delete_error,
                    )
            return

        await message.edit_text(
            report,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return
        logger.info("No se pudo editar el reporte; se enviará como mensaje nuevo: %s", exc)
        try:
            await message.reply_text(
                report,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        except Exception:
            # Si Telegram también rechaza el teclado, no repetir el mismo fallo:
            # entregar el reporte en texto y conservar el error en los logs.
            logger.exception("No se pudo enviar el teclado del reporte administrativo; se enviará sin botones.")
            await message.reply_text(
                report,
                disable_web_page_preview=True,
            )


async def present_admin_billing_report(update: Update, report: str, keyboard):
    """Presenta facturación usando la misma navegación segura que los demás módulos."""
    await present_admin_text_report(update, report, keyboard)

async def admin_billing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        return

    try:
        invoices = await fetch_wolvpay_invoice_statistics()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, RuntimeError) as exc:
        logger.exception("No se pudieron obtener las estadísticas oficiales de WolvPay.")
        report = (
            "💳 UNARED | FACTURACIÓN WOLVPAY\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "⚠️ No se pudieron cargar las estadísticas oficiales de WolvPay.\n"
            "No se mostrarán cifras locales para evitar datos incorrectos.\n\n"
            f"Detalle: {str(exc)[:250]}"
        )
        await present_admin_billing_report(
            update,
            report,
            InlineKeyboardMarkup([
                [InlineKeyboardButton("↻ REINTENTAR", callback_data="admin_billing")],
                [InlineKeyboardButton("⌂ VOLVER AL PANEL", callback_data="admin_home")],
            ]),
        )
        return

    status_counts = {}
    status_amounts = {}
    total_invoiced = Decimal("0")
    confirmed_income = Decimal("0")
    pending_amount = Decimal("0")
    valid_amounts = 0
    invalid_amounts = 0

    pending_states = {"AWAITING_SELECTION", "AWAITING_PAYMENT", "CONFIRMING_PAYMENT"}
    for invoice in invoices:
        state = str(invoice.get("status") or "UNKNOWN").strip().upper()
        status_counts[state] = status_counts.get(state, 0) + 1
        try:
            amount = Decimal(str(invoice.get("amount") or "0"))
            if amount.is_finite() and amount >= 0:
                valid_amounts += 1
                total_invoiced += amount
                status_amounts[state] = status_amounts.get(state, Decimal("0")) + amount
                if state == "PAID":
                    confirmed_income += amount
                elif state in pending_states:
                    pending_amount += amount
            else:
                invalid_amounts += 1
        except (InvalidOperation, ValueError, TypeError):
            invalid_amounts += 1

    paid = status_counts.get("PAID", 0)
    pending = sum(status_counts.get(state, 0) for state in (
        "AWAITING_SELECTION", "AWAITING_PAYMENT", "CONFIRMING_PAYMENT"
    ))
    expired = status_counts.get("EXPIRED", 0)
    underpaid = status_counts.get("UNDERPAID", 0)
    other_states = {
        state: count for state, count in status_counts.items()
        if state not in {
            "PAID", "AWAITING_SELECTION", "AWAITING_PAYMENT",
            "CONFIRMING_PAYMENT", "EXPIRED", "UNDERPAID"
        }
    }
    paid_rate = (paid / len(invoices) * 100) if invoices else 0
    average_invoice = (total_invoiced / valid_amounts) if valid_amounts else Decimal("0")
    status_detail = "\n".join(
        f"• {state}: {count} | USD {status_amounts.get(state, Decimal('0')):,.2f}"
        for state, count in sorted(other_states.items())
    ) or "• Ninguno"

    report = (
        "💳 UNARED | FACTURACIÓN WOLVPAY\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🧾 Facturas totales: {len(invoices)}\n"
        f"⌛ Pendientes: {pending} | USD {pending_amount:,.2f}\n"
        f"✅ Pagadas: {paid} | USD {confirmed_income:,.2f}\n"
        f"⏰ Expiradas: {expired}\n"
        f"⚠️ Pago incompleto: {underpaid}\n\n"
        f"💰 Total facturado: USD {total_invoiced:,.2f}\n"
        f"📊 Tasa de pago: {paid_rate:.1f}%\n"
        f"🧮 Importe medio por factura válida: USD {average_invoice:,.2f}\n\n"
        f"📌 Otros estados:\n{status_detail}"
    )
    if invalid_amounts:
        report += f"\n⚠️ Facturas con importe no válido: {invalid_amounts}"

    await present_admin_billing_report(
        update,
        report,
        InlineKeyboardMarkup([
            [InlineKeyboardButton("↻ ACTUALIZAR", callback_data="admin_billing")],
            [InlineKeyboardButton("⌂ VOLVER AL PANEL", callback_data="admin_home")],
        ]),
    )


async def admin_activity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        return

    try:
        activity_rows = []
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            total_events = db.execute(
                "SELECT COUNT(*) FROM unared_interactions WHERE telegram_id != ?",
                (int(BOT_OWNER_ID),),
            ).fetchone()[0]
            active_customers = db.execute(
                "SELECT COUNT(DISTINCT telegram_id) FROM unared_interactions WHERE telegram_id != ?",
                (int(BOT_OWNER_ID),),
            ).fetchone()[0]
            top_actions = db.execute(
                """SELECT COALESCE(NULLIF(button_label, ''), NULLIF(button_key, ''), 'Interacción'), COUNT(*)
                   FROM unared_interactions WHERE telegram_id != ?
                   GROUP BY button_key, button_label ORDER BY COUNT(*) DESC LIMIT 5""",
                (int(BOT_OWNER_ID),),
            ).fetchall()
            activity_rows = db.execute(
                """SELECT telegram_id, full_name, username, button_label, created_at
                   FROM unared_interactions
                   WHERE telegram_id != ?
                   ORDER BY rowid DESC LIMIT 15""",
                (int(BOT_OWNER_ID),),
            ).fetchall()

            # Si no hay clics registrados todavía, mostrar clientes que ya iniciaron
            # el bot usando el registro persistente de clientes como actividad inicial.
            if not activity_rows:
                customer_exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_customers'"
                ).fetchone()
                if customer_exists:
                    customer_columns = {
                        row[1] for row in db.execute("PRAGMA table_info(unared_customers)")
                    }
                    if {"telegram_id", "username", "full_name"}.issubset(customer_columns):
                        last_seen_col = "last_seen" if "last_seen" in customer_columns else "''"
                        activity_rows = db.execute(
                            f"""SELECT telegram_id, full_name, username, '🚀 Cliente registrado',
                                       {last_seen_col}
                                FROM unared_customers
                                WHERE telegram_id != ?
                                ORDER BY {last_seen_col} DESC LIMIT 15""",
                            (int(BOT_OWNER_ID),),
                        ).fetchall()

        lines = []
        buttons = []
        seen_customer_ids = set()
        top_actions_text = "\n".join(
            f"• {label}: {count}" for label, count in top_actions
        ) or "• Sin acciones registradas"
        for telegram_id, full_name, username, action_label, created_at in activity_rows:
            display_name = full_name or (f"@{username}" if username else "Cliente")
            action = action_label or "🔘 Interacción con el menú"
            timestamp = created_at or "Fecha no disponible"
            lines.append(
                f"👤 {display_name}\n"
                f"   🧭 Acción: {action}\n"
                f"   🕒 Fecha: {timestamp}"
            )
            customer_id = int(telegram_id)
            if customer_id not in seen_customer_ids:
                seen_customer_ids.add(customer_id)
                buttons.extend(customer_action_rows(
                    customer_id,
                    display_name,
                    username,
                ))

        if lines:
            body = (
                "▸ RESUMEN DE ACTIVIDAD\n"
                f"Eventos registrados: {total_events}\n"
                f"Clientes con actividad: {active_customers}\n"
                f"Movimientos mostrados: {len(lines)}\n\n"
                "▸ ACCIONES MÁS UTILIZADAS\n"
                + top_actions_text
                + "\n\n▸ ÚLTIMOS MOVIMIENTOS\n"
                + "\n\n".join(lines)
                + "\n\n━━━━━━━━━━━━━━━━━━"
            )
        else:
            body = (
                "📭 AÚN NO HAY MOVIMIENTOS\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "Cuando un cliente inicie el bot o interactúe con sus opciones, "
                "su actividad aparecerá automáticamente en esta sección.\n\n"
                "💡 Consejo: realiza una prueba desde una cuenta de cliente para "
                "generar el primer registro."
            )

        buttons.append([
            InlineKeyboardButton("⇩ EXPORTAR CSV", callback_data="admin_export_activity")
        ])
        buttons.append([
            InlineKeyboardButton("↻ ACTUALIZAR", callback_data="admin_activity")
        ])
        buttons.append([
            InlineKeyboardButton("⌂  VOLVER AL PANEL", callback_data="admin_home")
        ])

        report = (
            "🕘 UNARED | ACTIVIDAD RECIENTE\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            + body
        )
        await present_admin_text_report(
            update,
            report,
            InlineKeyboardMarkup(buttons),
        )
    except Exception:
        logger.exception("Error cargando actividad administrativa.")
        message = update.effective_message
        if message:
            await message.reply_text(
                "⚠️ No fue posible consultar la actividad. "
                "El sistema registró el error para revisión."
            )


async def admin_bot_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        await update.effective_message.reply_text("⛔ Acceso denegado. Este bot es privado.")
        return
    await admin_panel(update, context)




async def export_admin_activity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Exporta hasta 5.000 interacciones recientes; consulta SQLite sin modificar datos."""
    if not is_admin(update.effective_user):
        return

    try:
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            table_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_interactions'"
            ).fetchone()
            if not table_exists:
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="ℹ️ Todavía no existe un registro de interacciones para exportar.",
                )
                return

            columns = {row[1] for row in db.execute("PRAGMA table_info(unared_interactions)")}
            if "telegram_id" not in columns:
                raise RuntimeError("La tabla unared_interactions no contiene telegram_id.")

            username_col = "username" if "username" in columns else "''"
            name_col = "full_name" if "full_name" in columns else "''"
            key_col = "button_key" if "button_key" in columns else "''"
            label_col = "button_label" if "button_label" in columns else "''"
            date_col = "created_at" if "created_at" in columns else "''"
            rows = db.execute(
                f"""SELECT telegram_id, {name_col}, {username_col}, {key_col}, {label_col}, {date_col}
                    FROM unared_interactions
                    WHERE telegram_id != ?
                    ORDER BY rowid DESC LIMIT 5000""",
                (int(BOT_OWNER_ID),),
            ).fetchall()

        if not rows:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="ℹ️ No hay movimientos de clientes para exportar.",
            )
            return

        output = StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Telegram ID", "Nombre", "Username", "Clave de acción",
            "Acción", "Fecha y hora",
        ])
        writer.writerows(rows)
        payload = BytesIO(("\ufeff" + output.getvalue()).encode("utf-8"))
        payload.name = "unared_actividad_" + datetime.now(
            ZoneInfo("America/Santo_Domingo")
        ).strftime("%Y%m%d_%H%M") + ".csv"
        await context.bot.send_document(
            chat_id=update.effective_chat.id,
            document=payload,
            filename=payload.name,
            caption=(
                "▤ UNARED // EXPORTACIÓN DE ACTIVIDAD\n"
                f"Registros incluidos: {len(rows)}"
                + ("\nLímite aplicado: 5.000 movimientos recientes." if len(rows) == 5000 else "")
            ),
        )
    except Exception:
        logger.exception("No se pudo exportar la actividad administrativa.")
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="⚠️ No se pudo exportar la actividad. El error quedó registrado para revisión.",
        )

async def admin_bot_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user):
        await query.answer("⛔ Acceso denegado.", show_alert=True)
        return
    # Navegación del panel: procesar primero los botones admin_.
    if query.data in {
        "admin_home", "admin_maintenance_toggle", "admin_stats", "admin_stats_more", "admin_alert_priority", "admin_invoice_reconciliation", "admin_system_health", "admin_system_health_history", "admin_system_health_alerts", "admin_notification_history",
        "admin_customers", "admin_billing", "admin_activity", "admin_delivery_reviews", "admin_paid_undelivered",
        "admin_broadcast", "admin_broadcast_write", "admin_broadcast_history", "admin_broadcast_confirm", "admin_broadcast_cancel",
        "admin_export_activity", "admin_search_help", "admin_search_prompt", "admin_search_cancel",
    } or str(query.data).startswith(("admin_customers:", "admin_customers_filter:", "admin_export_customers:", "admin_delivery_reviews:", "admin_paid_undelivered:", "admin_notification_history:", "admin_invoice_reconciliation:", "admin_invoice_reconciliation_export:")):
        await query.answer()
        if query.data != "admin_search_prompt":
            context.user_data.pop("admin_customer_search_pending", None)
        if query.data == "admin_maintenance_toggle":
            try:
                enabled = not get_public_bot_maintenance()
                set_public_bot_maintenance(enabled, update.effective_user.id)
                await admin_panel(update, context)
            except Exception:
                logger.exception("No se pudo cambiar el modo mantenimiento del bot público.")
                await query.message.reply_text(
                    "⚠️ SYSTEM ERROR // No se pudo cambiar el estado. Revisa los registros."
                )
            return
        try:
            admin_routes = {
                "admin_home": admin_panel,
                "admin_alert_priority": admin_alert_priority,
                "admin_invoice_reconciliation": admin_invoice_reconciliation,
                "admin_system_health": admin_system_health,
                "admin_system_health_history": admin_system_health_history,
                "admin_system_health_alerts": admin_system_health_alerts,
                "admin_notification_history": admin_notification_history,
                "admin_broadcast": admin_broadcast_screen,
                "admin_broadcast_history": admin_broadcast_history,
                "admin_stats": admin_stats,
                "admin_stats_more": admin_stats_more,
                "admin_customers": admin_customers,
                "admin_billing": admin_billing,
                "admin_activity": admin_activity,
                "admin_delivery_reviews": admin_delivery_reviews,
                "admin_paid_undelivered": admin_paid_undelivered,
            }
            if query.data == "admin_broadcast_write":
                context.user_data["admin_broadcast_waiting_text"] = True
                await query.message.reply_text(
                    "✍️ REDACTAR NOTICIA\n\nEscribe el texto que recibirán tus clientes (máximo 4,000 caracteres). "
                    "Puedes incluir enlaces HTTPS. No se enviará hasta que confirmes la vista previa.",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("✕ CANCELAR", callback_data="admin_broadcast_cancel")
                    ]]),
                )
            elif query.data == "admin_broadcast_confirm":
                await admin_broadcast_send(update, context)
            elif query.data == "admin_broadcast_cancel":
                context.user_data.pop("admin_broadcast_waiting_text", None)
                context.user_data.pop("admin_broadcast_draft", None)
                await query.message.reply_text(
                    "✕ Borrador cancelado.",
                    reply_markup=admin_broadcast_keyboard(),
                )
            elif str(query.data).startswith("admin_invoice_reconciliation_export:"):
                filter_key = str(query.data).split(":", 1)[1].upper()
                await export_admin_invoice_reconciliation(update, context, filter_key)
            elif query.data == "admin_export_activity":
                await export_admin_activity(update, context)
            elif str(query.data).startswith("admin_export_customers:"):
                customer_filter = str(query.data).split(":", 1)[1]
                await export_admin_customers(update, context, customer_filter)
            elif query.data == "admin_search_prompt":
                context.user_data["admin_customer_search_pending"] = True
                await query.message.reply_text(
                    admin_terminal_report(
                        "⌕ BÚSQUEDA DE CLIENTES\n\n"
                        "Escribe el nombre, @username o Telegram ID del cliente.\n"
                        "Ejemplos: Flow Montana · @usuario · 123456789\n\n"
                        "La búsqueda se ejecuta solo en este chat administrativo."
                    ),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("✕ CANCELAR", callback_data="admin_search_cancel"),
                        InlineKeyboardButton("⌂ PANEL", callback_data="admin_home"),
                    ]]),
                )
            elif query.data == "admin_search_cancel":
                context.user_data.pop("admin_customer_search_pending", None)
                await query.message.reply_text("⌕ Búsqueda cancelada.")
            elif query.data == "admin_search_help":
                await query.message.reply_text(
                    admin_terminal_report(
                        "⌕ BUSCAR CLIENTE\n\n"
                        "Busca por cualquiera de estos datos:\n"
                        "• ID: /buscarcliente 123456789\n"
                        "• Usuario: /buscarcliente @usuario\n"
                        "• Nombre: /buscarcliente nombre"
                    ),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("⌂  VOLVER AL PANEL", callback_data="admin_home")
                    ]]),
                )
            else:
                route_key = resolve_admin_route(query.data)
                if route_key not in admin_routes:
                    raise ValueError(f"Ruta administrativa no registrada: {query.data}")
                await admin_routes[route_key](update, context)
        except Exception:
            logger.exception("Falló la navegación del panel administrativo: %s", query.data)
            try:
                await query.message.reply_text(
                    "⚠️ No se pudo abrir esta sección. El error quedó registrado para corregirlo."
                )
            except Exception:
                logger.exception("Tampoco se pudo informar el error en el chat administrativo.")
        return

    await query.answer()
    if query.data.startswith("license_req_process:") or query.data.startswith("license_req_reply:"):
        action, raw_request_id = query.data.split(":", 1)
        try:
            request_id = int(raw_request_id)
        except ValueError:
            await query.message.reply_text("⚠️ Número de solicitud no válido.")
            return
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            row = db.execute("SELECT telegram_id, status FROM license_requests WHERE request_id=?", (request_id,)).fetchone()
            if not row:
                await query.message.reply_text("⚠️ No encontramos esa solicitud de LICENCIA.")
                return
            telegram_id, current_status = int(row[0]), str(row[1]).upper()
            if current_status in ("COMPLETED", "SENDING"):
                await query.message.reply_text("ℹ️ Esta solicitud ya fue respondida o está enviándose.")
                return
            if action == "license_req_process" and current_status != "PROCESSING":
                db.execute(
                    "UPDATE license_requests SET status='PROCESSING', updated_at=CURRENT_TIMESTAMP WHERE request_id=? AND status=?",
                    (request_id, current_status),
                )
        if action == "license_req_process":
            if current_status != "PROCESSING":
                main_bot = context.application.bot_data.get("main_bot") or context.application.bot
                await main_bot.send_message(
                    chat_id=telegram_id,
                    text="🔄 UNARED | LICENCIA\n\nTu solicitud está en revisión. Te avisaremos cuando el administrador confirme la respuesta.",
                )
            await query.message.reply_text(f"🔄 Solicitud LICENCIA #{request_id} marcada EN REVISIÓN.")
        else:
            context.user_data["license_request_reply_id"] = request_id
            await query.message.reply_text(
                f"✅ CONFIRMACIÓN | SOLICITUD LICENCIA #{request_id}\n\n"
                "Escribe ahora la respuesta o el formulario que autorizas enviar al cliente. "
                "El cliente lo recibirá después de que envíes este mensaje."
            )
        return

    if query.data.startswith("profile_req_process:") or query.data.startswith("profile_req_reply:"):
        action, raw_request_id = query.data.split(":", 1)
        try:
            request_id = int(raw_request_id)
        except ValueError:
            await query.message.reply_text("⚠️ Número de solicitud no válido.")
            return
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            row = db.execute(
                "SELECT telegram_id, status FROM ssn_profile_requests WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if not row:
                await query.message.reply_text("⚠️ No encontramos esa solicitud.")
                return
            telegram_id, current_status = int(row[0]), str(row[1]).upper()
            if current_status in ("COMPLETED", "SENDING"):
                await query.message.reply_text("ℹ️ Esta solicitud ya fue completada o está enviándose.")
                return
            transitioned = False
            invoice_id = None
            if action == "profile_req_process":
                cursor = db.execute(
                    "UPDATE ssn_profile_requests SET status='PROCESSING', updated_at=CURRENT_TIMESTAMP WHERE request_id=? AND status IN ('PENDING','PAID')",
                    (request_id,),
                )
                transitioned = cursor.rowcount == 1
                invoice_row = db.execute(
                    "SELECT invoice_id FROM ssn_profile_requests WHERE request_id=?",
                    (request_id,),
                ).fetchone()
                invoice_id = str(invoice_row[0]) if invoice_row and invoice_row[0] else f"PROFILE-REQUEST-{request_id}"
                db.execute(
                    "UPDATE ssn_assistance_invoices SET request_status='PROCESSING' WHERE invoice_id=(SELECT invoice_id FROM ssn_profile_requests WHERE request_id=?) AND request_status IN ('PENDING','PAID')",
                    (request_id,),
                )
        if action == "profile_req_process":
            if transitioned:
                main_bot = context.application.bot_data.get("main_bot") or context.application.bot
                try:
                    await notify_order_status_once(
                        main_bot, invoice_id, telegram_id, "PROCESSING",
                        "🪪 UNARED | SSN LOOKUP\n"
                        "━━━━━━━━━━━━━━━━━━\n\n"
                        "Tu solicitud de búsqueda está siendo revisada.\n\n"
                        "Te avisaremos cuando esté completada.\n\n"
                        "💚 UNARED",
                    )
                except Exception:
                    logger.exception("No se pudo notificar el inicio de la solicitud %s.", request_id)
                    await query.message.reply_text("⚠️ La solicitud se marcó en proceso, pero no se pudo enviar el aviso.")
                    return
                await query.message.reply_text(f"⌛️ Solicitud #{request_id} marcada EN PROCESO.")
            else:
                await query.message.reply_text(f"ℹ️ La solicitud #{request_id} ya estaba en proceso o cambió de estado.")
        else:
            context.user_data["profile_request_reply_id"] = request_id
            await query.message.reply_text(
                f"📨 RESPUESTA | SOLICITUD #{request_id}\n\n"
                "Escribe ahora el mensaje o las instrucciones que deseas enviar al cliente. "
                "Tu próximo mensaje de texto se entregará directamente en su chat."
            )
        return

    if query.data.startswith("ssn_process:") or query.data.startswith("ssn_complete:"):
        action, invoice_id = query.data.split(":", 1)
        target_status = "PROCESSING" if action == "ssn_process" else "COMPLETED"
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            row = db.execute(
                "SELECT telegram_id, status, request_status FROM ssn_assistance_invoices WHERE invoice_id=?",
                (invoice_id,),
            ).fetchone()
            if not row or str(row[1] or "").upper() != "PAID":
                await query.message.reply_text("⚠️ La solicitud no existe o WolvPay aún no confirma el pago.")
                return
            telegram_id, _, current_request_status = row
            current_request_status = str(current_request_status or "PAID").upper()
            if current_request_status == target_status:
                await query.message.reply_text(
                    "ℹ️ Esta solicitud ya está " + ("EN PROCESO." if target_status == "PROCESSING" else "COMPLETADA.")
                )
                return
            if target_status == "PROCESSING":
                cursor = db.execute(
                    "UPDATE ssn_assistance_invoices SET request_status='PROCESSING' WHERE invoice_id=? AND request_status IN ('PAID','PENDING')",
                    (invoice_id,),
                )
                customer_text = public_terminal_message("REQUEST STATUS", (
                    "⌛️ UNARED | SOLICITUD EN PROCESO\\n\\n"
                    "Tu pago fue confirmado y nuestro equipo está trabajando en tu solicitud. "
                    "Te avisaremos cuando esté completada."
                ))
                keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ COMPLETAR", callback_data=f"ssn_complete:{invoice_id}")
                ]])
            else:
                cursor = db.execute(
                    "UPDATE ssn_assistance_invoices SET request_status='COMPLETED' WHERE invoice_id=? AND request_status IN ('PAID','PROCESSING','PENDING')",
                    (invoice_id,),
                )
                customer_text = public_terminal_message("REQUEST STATUS", (
                    "✅ UNARED | SOLICITUD COMPLETADA\\n\\n"
                    "Tu solicitud de orientación fue completada. Para recuperar tu SSN, utiliza los canales oficiales de la SSA: "
                    "https://t.me/ForestSearch4_bot?start=r_5864523026"
                ))
                keyboard = None
            transitioned = cursor.rowcount == 1
        if not transitioned:
            await query.message.reply_text("ℹ️ La solicitud ya cambió de estado. Actualiza el panel para ver su estado actual.")
            return
        try:
            main_bot = context.application.bot_data.get("main_bot") or context.application.bot
            await notify_order_status_once(main_bot, invoice_id, int(telegram_id), target_status, customer_text)
            await query.message.reply_text(
                "✅ Estado actualizado: " + ("EN PROCESO" if target_status == "PROCESSING" else "COMPLETADA") + f"\\nFactura: {invoice_id}"
            )
            await query.message.edit_reply_markup(reply_markup=keyboard)
        except Exception:
            logger.exception("No se pudo notificar el cambio de estado SSN %s.", invoice_id)
            await query.message.reply_text("⚠️ El estado se guardó, pero no se pudo notificar al cliente.")
        return

    if query.data.startswith("deliver_choice:ssn:"):
        _, product, invoice_id, choice = query.data.split(":", 3)
        ssn_resources = {
            "1": ("BOT FOREST", "https://t.me/ForestSearch4_bot?start=r_5864523026"),
            "2": ("BOT ASTRA", "https://t.me/ASTRAINFO24_BOT"),
        }
        if choice not in ssn_resources:
            await query.message.reply_text("⚠️ Opción de orientación SSN no válida.")
            return
        customer_delivery_sent = False
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                row = db.execute(
                    "SELECT telegram_id, status, product FROM demo_bot_invoices WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                if not row or str(row[1] or "").upper() != "PAID" or str(row[2] or "").lower() != "ssn":
                    await query.message.reply_text("⚠️ La factura BOT SSN no existe o no tiene el pago confirmado.")
                    return
                telegram_id = int(row[0])
                reserved = reserve_invoice_delivery(db, invoice_id, telegram_id, update.effective_user.id)
                if not reserved:
                    await query.message.reply_text("⚠️ No se reservó la entrega. Puede estar entregada o tener un ID ambiguo; revisa Conciliación de facturas.")
                    return
            label, url = ssn_resources[choice]
            main_bot = context.application.bot_data.get("main_bot") or context.application.bot
            await main_bot.send_message(
                chat_id=telegram_id,
                text=public_terminal_message("BOT SSN", (
                    "💚 UNARED | BOT SSN\n\n"
                    "Aquí tienes el acceso a uno de los BOT mas completo. "
                    "para busqueda de Número de Seguro Social.\n\n"
                    "🤖⤵️."
                )),
                reply_markup=InlineKeyboardMarkup([[
                    public_menu_button("🤖 ABRIR BOT", url=url, style="success")
                ]]),
                disable_web_page_preview=True,
            )
            update_invoice_delivery_status(invoice_id, "SENT", telegram_id)
            customer_delivery_sent = True
            await notify_admin_delivery_completed(context, invoice_id, telegram_id, f"BOT SSN · {label}")
            await query.message.edit_reply_markup(reply_markup=None)
            await query.message.reply_text(f"✅ Orientación SSN entregada: {label}.")
        except Exception:
            if not customer_delivery_sent:
                try:
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        db.execute(
                            "UPDATE invoice_delivery_status SET status='REVIEW', last_error='Fallo durante el envío; revisar antes de reenviar.' WHERE invoice_id=? AND telegram_id=?",
                            (invoice_id, telegram_id),
                        )
                        db.execute(
                            """UPDATE invoice_delivery_attempts
                               SET status='REVIEW',
                                   finished_at=datetime('now'),
                                   last_error='Fallo durante el envío; revisar antes de reenviar.'
                               WHERE attempt_id=(
                                   SELECT attempt_id FROM invoice_delivery_attempts
                                   WHERE invoice_id=? AND telegram_id=? ORDER BY attempt_id DESC LIMIT 1
                               ) AND status='SENDING' AND telegram_id=?""",
                            (invoice_id, telegram_id, telegram_id),
                        )
                except sqlite3.Error:
                    logger.exception("No se pudo liberar el estado de entrega SSN %s tras un fallo.", invoice_id)
            logger.exception("No se pudo completar la orientación SSN para %s.", invoice_id)
            await query.message.reply_text("⚠️ El resultado del envío no está confirmado. Estado: REVISAR. Comprueba el chat del cliente antes de reenviar.", reply_markup=delivery_review_keyboard(invoice_id))
        return

    if query.data.startswith("deliver_choice:license:"):
        _, product, invoice_id, choice = query.data.split(":", 3)
        if product != "license" or choice not in ("1", "2"):
            await query.message.reply_text("⚠️ Opción BOT LICENCIA no válida.")
            return
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            row = db.execute(
                "SELECT telegram_id, status, product FROM demo_bot_invoices WHERE invoice_id=?",
                (invoice_id,),
            ).fetchone()
            if not row or str(row[1] or "").upper() != "PAID" or str(row[2] or "").lower() != "template":
                await query.message.reply_text("⚠️ La factura BOT LICENCIA no existe o el pago no está confirmado.")
                return
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
            ).fetchone()
            already = db.execute(
                "SELECT status FROM invoice_delivery_status WHERE invoice_id=?", (invoice_id,)
            ).fetchone() if exists else None
        if already and str(already[0] or "").upper() != "RETRY_READY":
            await query.message.reply_text("ℹ️ Esta factura BOT LICENCIA ya tiene un registro de entrega. Revisa su estado antes de continuar.")
            return
        context.user_data["bot_license_delivery_request"] = {
            "invoice_id": invoice_id, "choice": choice, "telegram_id": int(row[0])
        }
        await query.message.reply_text(
            f"🔗 BOT LICENCIA | OPCIÓN {choice} seleccionada.\n\n"
            "Pega el enlace legítimo de orientación para trámites de tu propia licencia, "
            "en formato https://t.me/.... Solo se aceptan enlaces HTTPS de Telegram.",
            reply_markup=delivery_cancel_keyboard(invoice_id),
        )
        return

    if query.data.startswith("deliver_choice:check:"):
        _, product, invoice_id, choice = query.data.split(":", 3)
        if product != "check" or choice not in ("1", "2"):
            await query.message.reply_text("⚠️ Opción BOT CHECK no válida.")
            return
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            row = db.execute(
                "SELECT telegram_id, status, product FROM demo_bot_invoices WHERE invoice_id=?",
                (invoice_id,),
            ).fetchone()
            if not row or str(row[1] or "").upper() != "PAID" or str(row[2] or "").lower() != "check":
                await query.message.reply_text("⚠️ La factura BOT CHECK no existe o el pago no está confirmado.")
                return
            table_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
            ).fetchone()
            already = db.execute(
                "SELECT status FROM invoice_delivery_status WHERE invoice_id=?", (invoice_id,)
            ).fetchone() if table_exists else None
        if already and str(already[0] or "").upper() != "RETRY_READY":
            await query.message.reply_text("ℹ️ Esta factura BOT CHECK ya tiene un registro de entrega. Revisa su estado antes de continuar.")
            return
        context.user_data["bot_check_delivery_request"] = {
            "invoice_id": invoice_id, "choice": choice, "telegram_id": int(row[0])
        }
        await query.message.reply_text(
            f"🔗 BOT CHECK | OPCIÓN {choice} seleccionada.\n\n"
            "Envía ahora el enlace legítimo del bot en formato https://t.me/.... "
            "Solo se aceptarán enlaces de Telegram y no se enviará nada hasta que pegues el enlace.",
            reply_markup=delivery_cancel_keyboard(invoice_id),
        )
        return

    if query.data.startswith("deliver_choice:otp:"):
        _, product, invoice_id, choice = query.data.split(":", 3)
        links = {
            "1": ("Ghostcall", "https://t.me/Ghostcallotp_bot"),
            "2": ("WORLD CALL", "https://t.me/GrupoServiCall_bot"),
        }
        if choice not in links:
            await query.message.reply_text("⚠️ Opción de entrega no válida.")
            return
        customer_delivery_sent = False
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                row = db.execute("SELECT telegram_id, status, product FROM demo_bot_invoices WHERE invoice_id=?", (invoice_id,)).fetchone()
                if not row or str(row[1] or "").upper() != "PAID" or str(row[2] or "").lower() != product:
                    await query.message.reply_text(f"⚠️ La factura BOT {product.upper()} no existe o no tiene el pago confirmado.")
                    return
                telegram_id = int(row[0])
                reserved = reserve_invoice_delivery(db, invoice_id, telegram_id, update.effective_user.id)
                if not reserved:
                    await query.message.reply_text("⚠️ No se reservó la entrega. Puede estar entregada o tener un ID ambiguo; revisa Conciliación de facturas.")
                    return
            label, url = links[choice]
            main_bot = context.application.bot_data.get("main_bot") or context.application.bot
            await main_bot.send_message(
                chat_id=telegram_id,
                text=public_terminal_message("DELIVERY READY", (
                    "🎉💚 ¡TU COMPRA ESTÁ LISTA! 💚🎉\n\n"
                    "✅ Tu pago fue confirmado y tu contenido está preparado.\n"
                    f"🧾 Factura: {invoice_id}\n\n"
                    "Pulsa el botón para acceder.\n"
                    "🚀 ¡Gracias por confiar en UnaRed!"
                )),
                reply_markup=InlineKeyboardMarkup([[
                    public_menu_button("📥 ABRIR CONTENIDO", url=url, style="success")
                ]]),
                disable_web_page_preview=True,
            )
            update_invoice_delivery_status(invoice_id, "SENT", telegram_id)
            customer_delivery_sent = True
            await notify_admin_delivery_completed(context, invoice_id, telegram_id, f"BOT {product.upper()} · {label}")
            await query.message.edit_reply_markup(reply_markup=None)
            await query.message.reply_text(f"✅ BOT {product.upper()} entregado correctamente mediante {label}.")
        except Exception:
            if not customer_delivery_sent:
                try:
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        db.execute(
                            "UPDATE invoice_delivery_status SET status='REVIEW', last_error='Fallo durante el envío; revisar antes de reenviar.' WHERE invoice_id=? AND telegram_id=?",
                            (invoice_id, telegram_id),
                        )
                        db.execute(
                            """UPDATE invoice_delivery_attempts
                               SET status='REVIEW',
                                   finished_at=datetime('now'),
                                   last_error='Fallo durante el envío; revisar antes de reenviar.'
                               WHERE attempt_id=(
                                   SELECT attempt_id FROM invoice_delivery_attempts
                                   WHERE invoice_id=? AND telegram_id=? ORDER BY attempt_id DESC LIMIT 1
                               ) AND status='SENDING' AND telegram_id=?""",
                            (invoice_id, telegram_id, telegram_id),
                        )
                except sqlite3.Error:
                    logger.exception("No se pudo liberar el estado de entrega BOT %s tras un fallo.", invoice_id)
            logger.exception("No se pudo completar la entrega BOT %s para %s.", product.upper(), invoice_id)
            await query.message.reply_text("⚠️ El resultado del envío no está confirmado. Estado: REVISAR. Comprueba el chat del cliente antes de reenviar.", reply_markup=delivery_review_keyboard(invoice_id))
        return

    if query.data.startswith("delivery_review:"):
        invoice_id = query.data.split(":", 1)[1]
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            ensure_invoice_delivery_schema(db)
            row = db.execute(
                "SELECT status, telegram_id, last_error FROM invoice_delivery_status WHERE invoice_id=?",
                (invoice_id,),
            ).fetchone()
            attempt_count = db.execute(
                "SELECT COUNT(*) FROM invoice_delivery_attempts WHERE invoice_id=? AND telegram_id=?",
                (invoice_id, int(row[1])) if row else (invoice_id, 0),
            ).fetchone()[0]
        if not row or str(row[0] or "").upper() not in ("REVIEW", "FAILED"):
            await query.message.reply_text("ℹ️ Esta entrega no está pendiente de revisión o ya cambió de estado.")
            return
        await query.message.reply_text(
            "⚠️ UNARED | REVISIÓN DE ENTREGA\n\n"
            f"Factura: {invoice_id}\n"
            f"Cliente: {row[1]}\n"
            f"Estado actual: {str(row[0]).upper()}\n"
            f"Intentos registrados: {attempt_count}\n\n"
            "Antes de autorizar otro envío, abre el chat del cliente y comprueba si recibió el contenido. "
            "Un error de conexión no garantiza que el mensaje haya fallado.\n\n"
            "Confirma únicamente si verificaste que NO fue entregado.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "⚠️ CONFIRMO: NO FUE ENTREGADO",
                    callback_data=f"delivery_retry_confirm:{invoice_id}",
                    style="danger",
                )],
                [InlineKeyboardButton("✕ CANCELAR", callback_data="admin_home")],
            ]),
        )
        return

    if query.data.startswith("delivery_retry_confirm:"):
        invoice_id = query.data.split(":", 1)[1]
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("BEGIN IMMEDIATE")
                ensure_invoice_delivery_schema(db)
                resolved, resolve_error = resolve_invoice_source(db, invoice_id)
                if not resolved:
                    db.rollback()
                    reason = "ID ambiguo entre servicios o clientes" if resolve_error == "AMBIGUOUS" else "factura no pagada o inexistente"
                    await query.message.reply_text(
                        f"⚠️ No se autorizó el reintento: {reason}. Revisa la conciliación y la ficha del cliente."
                    )
                    return
                source_table, source_invoice = resolved
                if str(source_invoice.get("status") or "").upper() != "PAID":
                    db.rollback()
                    await query.message.reply_text(
                        "⚠️ No se autorizó el reintento: la factura única ya no figura como pagada."
                    )
                    return
                telegram_id = int(source_invoice["telegram_id"])
                delivery_row = db.execute(
                    "SELECT telegram_id, status FROM invoice_delivery_status WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                if (
                    not delivery_row
                    or int(delivery_row[0]) != telegram_id
                    or str(delivery_row[1] or "").upper() not in ("REVIEW", "FAILED")
                ):
                    db.rollback()
                    await query.message.reply_text(
                        "⚠️ No se autorizó el reintento: el cliente o estado del registro de entrega no coincide con la factura pagada."
                    )
                    return
                cursor = db.execute(
                    """UPDATE invoice_delivery_status
                       SET status='RETRY_READY'
                       WHERE invoice_id=? AND telegram_id=? AND status IN ('REVIEW','FAILED')""",
                    (invoice_id, telegram_id),
                )
                if cursor.rowcount != 1:
                    db.rollback()
                    await query.message.reply_text("ℹ️ La entrega ya cambió de estado. No se autorizó otro intento.")
                    return
                db.commit()
            await query.message.reply_text(
                "🟡 UNARED | REINTENTO AUTORIZADO\n\n"
                f"Factura: {invoice_id}\n"
                f"Cliente Telegram: {telegram_id}\n"
                "No se envió nada todavía. Abre el formulario y prepara el contenido; "
                "el sistema reservará un único nuevo intento.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("📦 ABRIR ENTREGA", callback_data=f"delivered:{invoice_id}")
                ]]),
            )
        except Exception:
            logger.exception("No se pudo autorizar el reintento de entrega %s.", invoice_id)
            await query.message.reply_text("⚠️ No se pudo autorizar el reintento. No se envió ningún mensaje.")
        return

    if query.data.startswith("cancel_delivery:"):
        invoice_id = query.data.split(":", 1)[1]
        await query.message.reply_text(
            "⚠️ CONFIRMAR CANCELACIÓN DE ENTREGA\n\n"
            f"Factura: {invoice_id}\n\n"
            "Esta acción quitará la entrega de la lista de pendientes. "
            "No enviará nada al cliente, no marcará la factura como pagada "
            "y no cancelará ni reembolsará el cobro de WolvPay.\n\n"
            "¿Deseas continuar?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "❌ SÍ, CANCELAR ENTREGA",
                    callback_data=f"cancel_delivery_confirm:{invoice_id}",
                    style="danger",
                )],
                [InlineKeyboardButton("↩️ VOLVER", callback_data=f"delivered:{invoice_id}")],
            ]),
        )
        return

    if query.data.startswith("cancel_delivery_confirm:"):
        invoice_id = query.data.split(":", 1)[1]
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("BEGIN IMMEDIATE")
                resolved, resolve_error = resolve_invoice_source(db, invoice_id)
                if not resolved:
                    db.rollback()
                    await query.message.reply_text(
                        "⚠️ No se canceló: la factura no existe o su identidad es ambigua."
                    )
                    return
                source_table, source_invoice = resolved
                if str(source_invoice.get("status") or "").upper() != "PAID":
                    db.rollback()
                    await query.message.reply_text(
                        "⌛ No se canceló la entrega: la factura no figura como pagada. "
                        "El pago y su estado permanecen sin cambios."
                    )
                    return
                telegram_id = int(source_invoice.get("telegram_id"))
                ensure_invoice_delivery_schema(db)
                existing = db.execute(
                    "SELECT telegram_id, status FROM invoice_delivery_status WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                if existing:
                    current_state = str(existing[1] or "").upper()
                    if int(existing[0]) != telegram_id:
                        db.rollback()
                        await query.message.reply_text(
                            "⛔ No se canceló: el cliente del registro no coincide con la factura."
                        )
                        return
                    if current_state in ("SENT", "SENDING"):
                        db.rollback()
                        await query.message.reply_text(
                            "⛔ No se puede cancelar: la entrega ya fue enviada o está en proceso."
                        )
                        return
                    if current_state == "CANCELLED":
                        db.rollback()
                        await query.message.reply_text("ℹ️ Esta entrega ya estaba cancelada.")
                        return
                    cursor = db.execute(
                        """UPDATE invoice_delivery_status
                           SET status='CANCELLED', delivered_at='', last_error='Cancelada manualmente por administrador'
                           WHERE invoice_id=? AND telegram_id=? AND status NOT IN ('SENT','SENDING','CANCELLED')""",
                        (invoice_id, telegram_id),
                    )
                else:
                    cursor = db.execute(
                        """INSERT INTO invoice_delivery_status
                           (invoice_id, telegram_id, delivered_by, delivered_at, status, last_error)
                           VALUES (?, ?, ?, '', 'CANCELLED', 'Cancelada manualmente por administrador')""",
                        (invoice_id, telegram_id, int(update.effective_user.id)),
                    )
                if cursor.rowcount != 1:
                    db.rollback()
                    await query.message.reply_text(
                        "ℹ️ La entrega cambió de estado. Actualiza el panel antes de intentarlo otra vez."
                    )
                    return
                db.commit()
            for key in ("invoice_delivery_request", "admin_delivery_prompt",
                        "bot_license_delivery_request", "bot_check_delivery_request",
                        "bot_otp_delivery_request", "bot_ssn_delivery_request"):
                pending = context.user_data.get(key)
                if isinstance(pending, dict) and str(pending.get("invoice_id")) == invoice_id:
                    context.user_data.pop(key, None)
            await query.message.edit_text(
                "❌ ENTREGA CANCELADA\n\n"
                f"Factura: {invoice_id}\n"
                "La entrega ya no aparecerá en la lista de pendientes.\n"
                "El estado del pago permanece PAGADO; no se hizo ningún envío ni reembolso."
            )
        except Exception:
            logger.exception("No se pudo cancelar la entrega %s.", invoice_id)
            await query.message.reply_text(
                "⚠️ No se pudo cancelar la entrega. No se modificó el estado del pago."
            )
        return

    if query.data.startswith("delivered:"):
        invoice_id = query.data.split(":", 1)[1]
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                resolved, resolve_error = resolve_invoice_source(db, invoice_id)
                if not resolved:
                    message = (
                        "⚠️ El ID de factura aparece más de una vez en el sistema. "
                        "No se abrirá la entrega para evitar seleccionar a otro cliente."
                        if resolve_error == "AMBIGUOUS"
                        else "⚠️ No encontramos esa factura."
                    )
                    await query.message.reply_text(message)
                    return
                table_name, invoice_identity = resolved
                invoice_row = db.execute(
                    "SELECT telegram_id, status FROM " + table_name + " WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                if not invoice_row:
                    await query.message.reply_text("⚠️ La factura cambió mientras se abría. Actualiza el panel.")
                    return
                telegram_id, payment_status = int(invoice_row[0]), str(invoice_row[1] or "").upper()
                if payment_status != "PAID":
                    await query.message.reply_text("⌛ Primero confirma el pago con «Ya pagó» o «Verificar pago». La entrega aún no se ha marcado.")
                    return
                ensure_invoice_delivery_schema(db)
                delivery_row = db.execute(
                    "SELECT status FROM invoice_delivery_status WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                delivery_state = str(delivery_row[0] or "").upper() if delivery_row else ""
                if delivery_state in ("REVIEW", "FAILED"):
                    await query.message.reply_text(
                        "⚠️ Esta entrega está en REVISIÓN. Comprueba primero el chat del cliente; "
                        "no se permite reenviar sin autorización explícita.",
                        reply_markup=delivery_review_keyboard(invoice_id),
                    )
                    return
                if delivery_state == "SENDING":
                    await query.message.reply_text("⌛ Ya existe un intento de entrega en proceso. No se abrirá otro.")
                    return
                if delivery_state == "SENT":
                    await query.message.reply_text("✅ Esta factura ya figura como entregada.")
                    return
                if delivery_state not in ("", "RETRY_READY"):
                    await query.message.reply_text("⚠️ Estado de entrega no reconocido. Revisa el registro antes de continuar.")
                    return
                demo_product = None
                if table_name == "demo_bot_invoices":
                    product_row = db.execute(
                        "SELECT product FROM demo_bot_invoices WHERE invoice_id=?",
                        (invoice_id,),
                    ).fetchone()
                    if product_row:
                        demo_product = str(product_row[0]).lower()
                if demo_product == "check":
                    await query.message.reply_text(
                        "💚 UNARED | BOT CHECK\n\nSelecciona la opción que deseas preparar. Después podrás pegar el enlace de Telegram correspondiente; no se enviará ningún enlace automáticamente.",
                        reply_markup=delivery_cancel_keyboard(invoice_id, [
                            [InlineKeyboardButton("1️⃣ OPCIÓN 1", callback_data=f"deliver_choice:check:{invoice_id}:1")],
                            [InlineKeyboardButton("2️⃣ OPCIÓN 2", callback_data=f"deliver_choice:check:{invoice_id}:2")],
                        ]),
                    )
                    return
                if demo_product == "template":
                    await query.message.reply_text(
                        "💚 UNARED | BOT LICENCIA\n\nSelecciona la opción de orientación que deseas preparar. Después pega el enlace de Telegram correspondiente; no se enviará ningún enlace automáticamente.",
                        reply_markup=delivery_cancel_keyboard(invoice_id, [
                            [InlineKeyboardButton("1️⃣ OPCIÓN 1", callback_data=f"deliver_choice:license:{invoice_id}:1")],
                            [InlineKeyboardButton("2️⃣ OPCIÓN 2", callback_data=f"deliver_choice:license:{invoice_id}:2")],
                        ]),
                    )
                    return
                if demo_product == "ssn":
                    await query.message.reply_text(
                        "💚 UNARED | ORIENTACIÓN SSN\n\nSelecciona el recurso oficial que deseas enviar al cliente para gestionar su propio SSN.",
                        reply_markup=delivery_cancel_keyboard(invoice_id, [
                            [InlineKeyboardButton("1️⃣ Forest🌲", callback_data=f"deliver_choice:ssn:{invoice_id}:1")],
                            [InlineKeyboardButton("2️⃣ Astra", callback_data=f"deliver_choice:ssn:{invoice_id}:2")],
                        ]),
                    )
                    return
                if demo_product == "otp":
                    await query.message.reply_text(
                        "📦 UNARED | SELECCIONAR ENTREGA\n\nElige una opción. Solo se enviará el enlace seleccionado al cliente.",
                        reply_markup=delivery_cancel_keyboard(invoice_id, [
                            [InlineKeyboardButton("1️⃣ GHOST OTP", callback_data=f"deliver_choice:otp:{invoice_id}:1")],
                            [InlineKeyboardButton("2️⃣ WORLD CALL", callback_data=f"deliver_choice:otp:{invoice_id}:2")],
                        ]),
                    )
                    return
                context.user_data["invoice_delivery_request"] = {
                    "invoice_id": invoice_id,
                    "telegram_id": telegram_id,
                }
                prompt_message = await query.message.reply_text(
                    "📝 UNARED | FORMULARIO DE ENTREGA\n\n"
                    f"🧾 Factura: {invoice_id}\n"
                    f"🆔 Cliente: {telegram_id}\n\n"
                    "Escribe ahora el mensaje, instrucciones o enlace que debe recibir el cliente. "
                    "El contenido se enviará directamente al cliente y la factura solo quedará "
                    "marcada como entregada después de que Telegram acepte el envío.",
                    reply_markup=delivery_cancel_keyboard(invoice_id),
                )
                context.user_data["admin_delivery_prompt"] = {
                    "chat_id": prompt_message.chat_id,
                    "message_id": prompt_message.message_id,
                    "telegram_id": telegram_id,
                    "invoice_id": invoice_id,
                }
                # La ficha/lista de entregas del cliente queda como vista fija.
                # Se elimina la pantalla intermedia de selección al abrir el formulario.
                try:
                    await query.message.delete()
                except Exception:
                    logger.debug("No se pudo retirar la selección manual de entrega %s.", invoice_id, exc_info=True)
                return
        except Exception:
            logger.exception("No se pudo preparar el formulario de entrega para %s.", invoice_id)
            await query.message.reply_text(
                "⚠️ No se pudo abrir el formulario de entrega. El pago permanece confirmado; inténtalo de nuevo."
            )
        return

    if query.data.startswith("av:") or query.data.startswith("ap:"):
        action, invoice_id = query.data.split(":", 1)
        try:
            table_name = None
            row = None
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                resolved, resolve_error = resolve_invoice_source(db, invoice_id)
                if not resolved:
                    message = (
                        "⛔ El ID de factura está duplicado entre clientes o servicios. "
                        "No se modificará ningún pago hasta resolver la identidad."
                        if resolve_error == "AMBIGUOUS"
                        else "⚠️ No encontramos esa factura en el registro de UnaRed."
                    )
                    await query.message.reply_text(message)
                    return
                table_name, invoice_identity = resolved
                row = db.execute(
                    "SELECT telegram_id, amount, status FROM " + table_name + " WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
            if not row:
                await query.message.reply_text("⚠️ La factura cambió mientras se consultaba. Actualiza el panel.")
                return
            telegram_id, expected_amount, current_status = row
            if str(current_status).upper() in ("CANCELLED", "CANCELED", "REJECTED"):
                await query.message.reply_text("⛔ Esta factura está cancelada o rechazada; no se puede confirmar.")
                return

            verified_by_wolvpay = action == "av"
            if verified_by_wolvpay:
                if not WOLVPAY_API_KEY:
                    await query.message.reply_text("⚠️ La conexión con WolvPay no está configurada.")
                    return
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.get(
                            f"{WOLVPAY_API_URL}/invoices/{invoice_id}",
                            headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
                            timeout=aiohttp.ClientTimeout(total=20),
                        ) as response:
                            payload = await response.json(content_type=None)
                            if response.status != 200:
                                logger.error("WolvPay admin verification HTTP %s: %s", response.status, payload)
                                await query.message.reply_text("⚠️ WolvPay no pudo consultar la factura. Sigue pendiente; inténtalo más tarde.")
                                return
                    invoice = payload.get("data") or payload
                    provider_amount = Decimal(str(invoice.get("amount", "0")))
                    expected_decimal = Decimal(str(expected_amount))
                    provider_currency = str(invoice.get("currency") or "USD").upper()
                    if str(invoice.get("invoice_id", invoice_id)) != str(invoice_id):
                        await query.message.reply_text("⚠️ WolvPay devolvió un ID de factura diferente. No se modificó el pago.")
                        return
                    provider_status = normalize_wolvpay_provider_status(invoice.get("status"))
                    if provider_status != "PAID":
                        await query.message.reply_text("⌛ WolvPay todavía muestra esta factura como no pagada. Sigue pendiente.")
                        return
                    if provider_amount != expected_decimal or provider_currency != "USD":
                        logger.warning(
                            "WolvPay admin verify mismatch for %s: expected_amount=%s "
                            "provider_amount=%s provider_currency=%s provider_status=%s",
                            invoice_id, expected_decimal, provider_amount,
                            provider_currency, provider_status,
                        )
                        await query.message.reply_text("⛔ El importe o la moneda de WolvPay no coincide con el registro (USD). No se confirmó el pago.")
                        return
                except (aiohttp.ClientError, asyncio.TimeoutError, InvalidOperation, ValueError, TypeError):
                    logger.exception("No se pudo verificar la factura %s con WolvPay.", invoice_id)
                    await query.message.reply_text("⚠️ Error consultando WolvPay. La factura permanece sin cambios.")
                    return

            admin_user = update.effective_user
            admin_label = (admin_user.username and "@" + admin_user.username) or str(admin_user.id)
            confirmed_at = datetime.now(ZoneInfo("America/Santo_Domingo")).isoformat(timespec="seconds")
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("BEGIN IMMEDIATE")
                current_resolved, current_error = resolve_invoice_source(db, invoice_id)
                if (
                    not current_resolved
                    or current_resolved[0] != table_name
                    or int(current_resolved[1].get("telegram_id")) != int(telegram_id)
                ):
                    db.rollback()
                    await query.message.reply_text(
                        "⛔ La identidad de la factura cambió o ahora es ambigua. No se modificó el pago."
                    )
                    return
                current_row = db.execute(
                    "SELECT amount, status FROM " + table_name + " WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                if not current_row or Decimal(str(current_row[0])) != Decimal(str(expected_amount)):
                    db.rollback()
                    await query.message.reply_text(
                        "⛔ Los datos de la factura cambiaron. No se modificó el pago."
                    )
                    return
                current_status = current_row[1]
                db.execute("""CREATE TABLE IF NOT EXISTS wolvpay_notifications (
                    invoice_id TEXT PRIMARY KEY,
                    customer_sent INTEGER NOT NULL DEFAULT 0,
                    admin_sent INTEGER NOT NULL DEFAULT 0,
                    approval_status TEXT NOT NULL DEFAULT 'PENDING',
                    image_status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                cols = {item[1] for item in db.execute("PRAGMA table_info(wolvpay_notifications)")}
                for col, definition in (
                    ("admin_id", "INTEGER"),
                    ("admin_username", "TEXT"),
                    ("confirmed_at", "TEXT"),
                    ("confirmation_method", "TEXT"),
                    ("image_claimed_at", "TEXT"),
                ):
                    if col not in cols:
                        db.execute("ALTER TABLE wolvpay_notifications ADD COLUMN " + col + " " + definition)
                db.execute("INSERT OR IGNORE INTO wolvpay_notifications (invoice_id) VALUES (?)", (invoice_id,))
                state = db.execute(
                    "SELECT image_status, image_claimed_at FROM wolvpay_notifications WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                image_state = str(state[0] or "PENDING").upper() if state else "PENDING"
                stale_sending = bool(
                    state and image_state == "SENDING" and state[1]
                    and db.execute("SELECT COALESCE(?, '1970-01-01') < datetime('now','-5 minutes')", (state[1],)).fetchone()[0]
                )
                if image_state == "SENT" or (image_state == "SENDING" and not stale_sending):
                    db.rollback()
                    await query.message.reply_text(
                        "ℹ️ Esta factura ya fue confirmada y la notificación fue enviada."
                        if image_state == "SENT"
                        else "⌛ La confirmación sigue en curso. Espera unos minutos antes de reintentar."
                    )
                    return
                if image_state == "FAILED" or stale_sending:
                    await query.message.reply_text(
                        "⚠️ Se reintentará el aviso al cliente. Si Telegram recibió el envío anterior pero falló el registro, podría llegar duplicado."
                    )
                if verified_by_wolvpay:
                    db.execute(
                        "UPDATE " + table_name + " SET status='PAID' WHERE invoice_id=? AND status IN ('PENDING','EXPIRED','PAID')",
                        (invoice_id,),
                    )
                else:
                    db.execute(
                        "UPDATE " + table_name + " SET status='PAID' WHERE invoice_id=? AND status IN ('PENDING','PAID')",
                        (invoice_id,),
                    )
                saved = db.execute(
                    "SELECT status FROM " + table_name + " WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                if not saved or str(saved[0]).upper() != "PAID":
                    db.rollback()
                    await query.message.reply_text("⛔ La factura no está en un estado que permita confirmarla.")
                    return
                if table_name == "wallet_topup_invoices":
                    credit_wallet_topup(db, invoice_id, telegram_id, expected_amount)
                elif table_name == "ssn_assistance_invoices":
                    db.execute(
                        "UPDATE ssn_assistance_invoices SET request_status='PAID' "
                        "WHERE invoice_id=? AND request_status IN ('WAITING_PAYMENT','EXPIRED')",
                        (invoice_id,),
                    )
                claimed = db.execute(
                    """UPDATE wolvpay_notifications
                       SET approval_status='APPROVED', image_status='SENDING', image_claimed_at=CURRENT_TIMESTAMP,
                           admin_id=?, admin_username=?, confirmed_at=?, confirmation_method=?
                       WHERE invoice_id=? AND (image_status='PENDING' OR image_status='FAILED' OR
                           (image_status='SENDING' AND COALESCE(image_claimed_at, '1970-01-01') < datetime('now','-5 minutes')))
                         AND customer_sent=0 AND admin_sent=0""",
                    (
                        int(admin_user.id), admin_label, confirmed_at,
                        "WOLVPAY_VERIFIED" if verified_by_wolvpay else "MANUAL_ADMIN",
                        invoice_id,
                    ),
                )
                if claimed.rowcount != 1:
                    db.rollback()
                    await query.message.reply_text("ℹ️ Otro proceso ya está confirmando esta factura. No se enviará otra imagen.")
                    return
                db.commit()

            main_bot = context.application.bot_data.get("main_bot")
            if not main_bot:
                raise RuntimeError("No está disponible el bot principal para enviar la confirmación.")
            confirmation_image = "https://i.ibb.co/ccmC4XsG/86-DE6634-72-C2-4544-9-DB5-351541-A91286.png"
            await main_bot.send_photo(
                chat_id=int(telegram_id),
                photo=confirmation_image,
                caption=(
                    "💚💳 ¡PAGO CONFIRMADO! 💳💚\n\n"
                    "🎉 Tu pago fue verificado correctamente.\n"
                    + ("🤖 Confirmación automática de WolvPay." if verified_by_wolvpay else "👨‍💼 El administrador confirmó tu pago manualmente.")
                    + f"\n\n🧾 Factura: {invoice_id}\n💵 Importe: USD {expected_amount}\n\n📦 Tu pedido está listo para el siguiente paso."
                ),
            )
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute(
                    """UPDATE wolvpay_notifications
                       SET image_status='SENT', image_claimed_at=NULL, customer_sent=1, admin_sent=1
                       WHERE invoice_id=? AND image_status='SENDING'""",
                    (invoice_id,),
                )
            await query.message.reply_text(
                f"💚✅ ¡PAGO CONFIRMADO!\n🧾 Factura: {invoice_id}\n"
                + ("🤖 Verificado por WolvPay." if verified_by_wolvpay else "👨‍💼 Confirmado manualmente.")
                + "\n📩 Notificación enviada al cliente.\n📝 El formulario de entrega está disponible en los botones de esta factura."
            )
            try:
                delivery_keyboard = wolvpay_delivery_keyboard(invoice_id, table_name)
                delivery_rows = list(delivery_keyboard.inline_keyboard) if delivery_keyboard else []
                delivery_rows.extend([
                    [InlineKeyboardButton("👤 FICHA", url=f"tg://user?id={int(telegram_id)}")],
                    [InlineKeyboardButton("🔔 Mandar alerta", callback_data=f"notify_customer:{int(telegram_id)}")],
                ])
                await query.message.edit_reply_markup(
                    reply_markup=InlineKeyboardMarkup(delivery_rows) if delivery_rows else None
                )
            except Exception:
                logger.exception("No se pudo actualizar el teclado de la factura %s tras confirmar el pago.", invoice_id)
        except Exception:
            logger.exception(
                "Resultado ambiguo al procesar la confirmación administrativa de %s; "
                "se conserva la reserva SENDING para recuperación.",
                invoice_id,
            )
            await query.message.reply_text(
                f"⚠️ No se pudo confirmar el resultado del envío de {invoice_id}. "
                "La reserva se conserva para evitar duplicados. Espera al menos 5 minutos "
                "antes de volver a pulsar Verificar pago."
            )
        return
    if query.data.startswith("admin_wolvpay_accept:") or query.data.startswith("admin_wolvpay_reject:"):
        action, invoice_id = query.data.split(":", 1)
        table_name = None
        telegram_id = None
        invoice_status = None
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("BEGIN IMMEDIATE")
                resolved, resolve_error = resolve_invoice_source(db, invoice_id)
                if not resolved:
                    message = (
                        "⛔ El ID de factura está duplicado. No se aprobará ni rechazará ninguna notificación "
                        "hasta resolver qué cliente y servicio corresponden."
                        if resolve_error == "AMBIGUOUS"
                        else "⚠️ No se encontró una factura pagada válida para aprobar."
                    )
                    db.rollback()
                    await query.message.reply_text(message)
                    return
                table_name, invoice_identity = resolved
                invoice_row = db.execute(
                    "SELECT telegram_id, status FROM " + table_name + " WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                if not invoice_row or str(invoice_row[1] or "").upper() != "PAID":
                    db.rollback()
                    await query.message.reply_text("⚠️ No se encontró una factura pagada válida para aprobar.")
                    return
                telegram_id, invoice_status = invoice_row
                db.execute("""CREATE TABLE IF NOT EXISTS wolvpay_notifications (
                    invoice_id TEXT PRIMARY KEY,
                    customer_sent INTEGER NOT NULL DEFAULT 0,
                    admin_sent INTEGER NOT NULL DEFAULT 0,
                    approval_status TEXT NOT NULL DEFAULT 'PENDING',
                    image_status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                cols = {row[1] for row in db.execute("PRAGMA table_info(wolvpay_notifications)")}
                if "approval_status" not in cols:
                    db.execute("ALTER TABLE wolvpay_notifications ADD COLUMN approval_status TEXT NOT NULL DEFAULT 'PENDING'")
                if "image_status" not in cols:
                    db.execute("ALTER TABLE wolvpay_notifications ADD COLUMN image_status TEXT NOT NULL DEFAULT 'PENDING'")
                if action == "admin_wolvpay_reject":
                    cursor = db.execute(
                        """UPDATE wolvpay_notifications
                           SET approval_status='REJECTED'
                           WHERE invoice_id=? AND approval_status='PENDING' AND image_status='PENDING'""",
                        (invoice_id,),
                    )
                    if cursor.rowcount != 1:
                        current = db.execute(
                            "SELECT approval_status, image_status FROM wolvpay_notifications WHERE invoice_id=?",
                            (invoice_id,),
                        ).fetchone()
                        await query.message.reply_text(
                            "ℹ️ Esta factura ya fue procesada: " + str(current or "sin estado")
                        )
                        return
                else:
                    cursor = db.execute(
                        """UPDATE wolvpay_notifications
                           SET approval_status='APPROVED', image_status='SENDING'
                           WHERE invoice_id=? AND approval_status='PENDING' AND image_status='PENDING'""",
                        (invoice_id,),
                    )
                    if cursor.rowcount != 1:
                        current = db.execute(
                            "SELECT approval_status, image_status FROM wolvpay_notifications WHERE invoice_id=?",
                            (invoice_id,),
                        ).fetchone()
                        await query.message.reply_text(
                            "ℹ️ Esta factura ya fue procesada: " + str(current or "sin estado")
                        )
                        return
            if action == "admin_wolvpay_reject":
                await query.message.reply_text(f"❌ Factura {invoice_id}: imagen rechazada. No se enviará al cliente.")
                try:
                    await query.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
                return
            main_bot = context.application.bot_data.get("main_bot")
            if not main_bot:
                raise RuntimeError("No está disponible el bot principal para enviar la imagen.")
            image_url = "https://i.ibb.co/ccmC4XsG/86-DE6634-72-C2-4544-9-DB5-351541-A91286.png"
            await main_bot.send_photo(
                chat_id=int(telegram_id),
                photo=image_url,
                caption="✅ PAGO CONFIRMADO | UNARED\n\nTu comprobante de pago ha sido aprobado por nuestro equipo.",
            )
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute(
                    "UPDATE wolvpay_notifications SET image_status='SENT' WHERE invoice_id=? AND image_status='SENDING'",
                    (invoice_id,),
                )
            await query.message.reply_text(f"✅ Imagen de pago enviada al cliente. Factura: {invoice_id}")
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        except Exception:
            logger.exception("Error procesando la aprobación administrativa de la factura %s.", invoice_id)
            try:
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    db.execute(
                        "UPDATE wolvpay_notifications SET image_status='FAILED' WHERE invoice_id=? AND image_status='SENDING'",
                        (invoice_id,),
                    )
            except sqlite3.Error:
                logger.exception("No se pudo guardar el fallo de envío de imagen.")
            await query.message.reply_text(
                f"⚠️ No se pudo enviar la imagen de la factura {invoice_id}. El sistema la marcó como FALLIDA para evitar duplicados."
            )
        return
    if query.data.startswith("customer_details:"):
        try:
            telegram_id = int(query.data.split(":", 1)[1])
            await admin_customer_details(update, context, telegram_id)
        except (ValueError, IndexError):
            await query.message.reply_text("⚠️ ID de cliente no válido.")
        except Exception:
            logger.exception("Falló la apertura de la ficha individual del cliente.")
            await query.message.reply_text("⚠️ No se pudo abrir la ficha del cliente.")
        return
    if query.data.startswith("view_customer:"):
        try:
            telegram_id = int(query.data.split(":", 1)[1])
            # Este callback se usa desde las colas de facturación y entregas.
            # Debe abrir la ficha administrativa consolidada, no un enlace tg://
            # que puede ser rechazado por Telegram o no estar disponible.
            await admin_customer_details(update, context, telegram_id)
        except (ValueError, IndexError):
            await query.message.reply_text("⚠️ ID de cliente no válido.")
        except Exception:
            logger.exception("No se pudo abrir la ficha del cliente desde la cola administrativa.")
            await query.message.reply_text("⚠️ No se pudo abrir la ficha del cliente.")
        return
    if query.data == "contact_admin":
        await query.message.reply_text(
            f'<a href="tg://user?id={int(BOT_OWNER_ID)}">Contactar con el administrador</a>',
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return
    if query.data.startswith("notify_retry_confirm:"):
        try:
            notification_id = int(query.data.split(":", 1)[1])
            with sqlite3.connect(DATABASE_PATH, timeout=15) as db:
                db.execute("PRAGMA busy_timeout=15000")
                row = db.execute(
                    """SELECT telegram_id, status, created_at, error
                       FROM admin_customer_notifications
                       WHERE notification_id=?""",
                    (notification_id,),
                ).fetchone()
            if not row:
                await query.message.reply_text("⚠️ Este registro ya no existe.")
                return
            telegram_id, status, created_at, error = row
            if str(status).upper() != "FAILED":
                await query.message.reply_text(
                    "⚠️ Este aviso ya no figura como fallido. Actualiza el historial."
                )
                return
            safe_error = " ".join(str(error or "Sin detalle").split())[:220]
            confirm_text = (
                "⚠️ UNARED // CONFIRMAR REENVÍO\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"Registro fallido: #{notification_id}\n"
                f"Cliente Telegram: {telegram_id}\n"
                f"Fecha del intento: {created_at or 'N/D'}\n"
                f"Error registrado: {safe_error}\n\n"
                "¿Confirmas enviar una nueva notificación a este cliente?\n\n"
                "IMPORTANTE: si el intento anterior terminó por un tiempo de espera, "
                "Telegram pudo haberlo entregado aunque no recibimos confirmación. "
                "Un reintento podría duplicar el aviso."
            )
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "⚠️ SÍ, REENVIAR AHORA",
                    callback_data=f"notify_customer:{int(telegram_id)}",
                    style="danger",
                )],
                [InlineKeyboardButton(
                    "✕ CANCELAR",
                    callback_data="admin_notification_history:FAILED:1",
                    
                )],
            ])
            await query.message.reply_text(
                admin_terminal_report(confirm_text),
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        except (ValueError, IndexError):
            await query.message.reply_text("⚠️ Identificador de notificación no válido.")
        except sqlite3.Error:
            logger.exception("No se pudo validar el reintento de notificación.")
            await query.message.reply_text("⚠️ No se pudo validar el registro. Revisa Railway.")
        return
    if query.data.startswith("notify_customer:"):
        telegram_id = None
        delivery_mode = ""
        photo_error_summary = None
        notification_id = None
        try:
            telegram_id = int(query.data.split(":", 1)[1])
            main_bot = context.application.bot_data.get("main_bot")
            if not main_bot:
                raise RuntimeError("No está disponible la conexión con el bot principal.")

            notification_id = begin_admin_customer_notification(
                telegram_id, update.effective_user.id
            )
            if notification_id is None:
                await query.message.reply_text(
                    "⏳ Este cliente recibió una notificación hace poco o ya hay un envío en curso. "
                    "Espera un momento antes de volver a intentarlo."
                )
                return

            customer_keyboard = InlineKeyboardMarkup([[
                public_menu_button("📩 CONTACTAR SOPORTE", url="https://t.me/flowmontana777", style="success")
            ]])
            caption = public_terminal_message(
                "ALERTA",
                "💚 NOTIFICACIÓN IMPORTANTE\n\n"
                "Tenemos una notificación para ti.\n"
                "Pulsa el botón de abajo para contactar con nuestro administrador."
            )

            # Descargar siempre la imagen configurada en CUSTOMER_ALERT_IMAGE_URL.
            # Así no se reutiliza por accidente un Alerta.jpg antiguo del repositorio.
            image_bytes = None
            image_fetch_error = None
            try:
                timeout = aiohttp.ClientTimeout(total=25)
                async with aiohttp.ClientSession(timeout=timeout) as image_session:
                    async with image_session.get(CUSTOMER_ALERT_IMAGE_URL) as image_response:
                        image_response.raise_for_status()
                        content_type = image_response.headers.get("Content-Type", "").lower()
                        if not content_type.startswith("image/"):
                            raise RuntimeError(
                                f"La URL de alerta no devolvió una imagen (Content-Type: {content_type or 'desconocido'})."
                            )
                        image_bytes = await image_response.read()
                if not image_bytes:
                    raise RuntimeError("La imagen de alerta descargada está vacía.")
            except Exception as fetch_exc:
                image_fetch_error = f"{type(fetch_exc).__name__}: {fetch_exc}"[:500]
                photo_error_summary = image_fetch_error
                logger.exception(
                    "No se pudo descargar la imagen de alerta desde %s para el cliente %s.",
                    CUSTOMER_ALERT_IMAGE_URL, telegram_id,
                )

            # Enviar la imagen descargada como archivo adjunto a Telegram.
            if image_bytes:
                photo_file = BytesIO(image_bytes)
                photo_file.name = "Alerta.jpg"
                try:
                    await main_bot.send_photo(
                        chat_id=telegram_id,
                        photo=photo_file,
                        caption=caption,
                        reply_markup=customer_keyboard,
                    )
                    delivery_mode = "con la imagen oficial actualizada"
                except BadRequest as photo_exc:
                    photo_error_summary = f"{type(photo_exc).__name__}: {photo_exc}"[:500]
                    logger.warning(
                        "Telegram rechazó la imagen descargada para %s: %s",
                        telegram_id, photo_error_summary,
                    )

            # Último intento: entregar la misma URL directa; si falla, enviar el aviso en texto.
            if not delivery_mode:
                try:
                    await main_bot.send_photo(
                        chat_id=telegram_id,
                        photo=CUSTOMER_ALERT_IMAGE_URL,
                        caption=caption,
                        reply_markup=customer_keyboard,
                    )
                    delivery_mode = "con la imagen oficial (URL directa)"
                except BadRequest as url_photo_exc:
                    photo_error_summary = f"{type(url_photo_exc).__name__}: {url_photo_exc}"[:500]
                    logger.warning(
                        "Telegram rechazó también la URL directa de alerta para %s: %s",
                        telegram_id, photo_error_summary,
                    )

            if not delivery_mode:
                try:
                    await main_bot.send_message(
                        chat_id=telegram_id,
                        text=caption,
                        reply_markup=customer_keyboard,
                        disable_web_page_preview=True,
                    )
                    delivery_mode = "solo texto (imagen no disponible)"
                except Exception as text_exc:
                    logger.exception(
                        "Fallaron imagen y texto al enviar alerta a %s. Error de imagen: %s. Error de texto: %s",
                        telegram_id, photo_error_summary or image_fetch_error or "imagen no enviada",
                        f"{type(text_exc).__name__}: {text_exc}",
                    )
                    raise RuntimeError(
                        "No se pudo entregar la alerta en texto: "
                        f"{type(text_exc).__name__}: {text_exc}"
                    ) from text_exc

            try:
                finish_admin_customer_notification(
                    notification_id, "SENT", delivery_mode, photo_error_summary
                )
            except Exception:
                logger.exception("La notificación se envió a %s, pero no se pudo guardar su auditoría.", telegram_id)

            admin_result_text = f"✅ Notificación enviada correctamente al cliente: {delivery_mode}."
            if delivery_mode.startswith("solo texto"):
                diagnostic = photo_error_summary or image_fetch_error or "No se recibió detalle del error de imagen."
                admin_result_text += f"\n\n⚠️ DETALLE DEL FALLO DE IMAGEN:\n{diagnostic[:700]}"
            await query.message.reply_text(admin_result_text)
        except (ValueError, IndexError):
            await query.message.reply_text("⚠️ ID de cliente no válido.")
        except Exception as exc:
            if notification_id is not None:
                try:
                    finish_admin_customer_notification(
                        notification_id, "FAILED",
                        delivery_mode or "sin confirmar", str(exc)
                    )
                except Exception:
                    logger.exception("No se pudo guardar el fallo de notificación para %s.", telegram_id)
            logger.exception("No se pudo enviar la notificación con imagen al cliente.")
            error_name = type(exc).__name__
            if "Forbidden" in error_name:
                reason = "El cliente bloqueó el bot o todavía no inició el bot principal."
            elif "Chat not found" in str(exc):
                reason = "El cliente todavía no ha iniciado el bot principal."
            elif "RuntimeError" in error_name:
                reason = "No está disponible la conexión con el bot principal."
            else:
                reason = "No se pudo entregar la alerta ni con imagen ni como texto. Revisa el error registrado en Railway."
            await query.message.reply_text(f"⚠️ No se pudo completar la alerta. {reason}")
        return
    if query.data.startswith("copy_id:"):
        try:
            telegram_id = int(query.data.split(":", 1)[1])
            await reply_with_copyable_id(query, telegram_id)
        except (ValueError, IndexError):
            await query.message.reply_text("ID no válido.")
        return

async def admin_resend_payment_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Retry a failed WolvPay confirmation image once, with global identity and audit checks."""
    if not is_admin(update.effective_user):
        await update.effective_message.reply_text("⛔ Acceso denegado.")
        return
    if not context.args or len(context.args) != 1:
        await update.effective_message.reply_text(
            "Uso: /reenviarconfirmacion ID_FACTURA\n"
            "Solo permite reintentar una confirmación marcada como FAILED."
        )
        return

    invoice_id = str(context.args[0]).strip()
    admin_user = update.effective_user
    admin_label = ("@" + admin_user.username) if admin_user.username else str(admin_user.id)
    confirmed_at = datetime.now(ZoneInfo("America/Santo_Domingo")).isoformat(timespec="seconds")
    telegram_id = None
    amount = None

    try:
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute("PRAGMA busy_timeout=20000")
            db.execute("BEGIN IMMEDIATE")
            resolved, resolve_error = resolve_invoice_source(db, invoice_id)
            if not resolved:
                db.rollback()
                await update.effective_message.reply_text(
                    "⛔ El ID de factura está duplicado; no se reenviará nada."
                    if resolve_error == "AMBIGUOUS"
                    else "⚠️ No se encontró esa factura."
                )
                return
            table_name, _identity = resolved
            invoice = db.execute(
                "SELECT telegram_id, amount, status FROM " + table_name + " WHERE invoice_id=?",
                (invoice_id,),
            ).fetchone()
            if not invoice:
                db.rollback()
                await update.effective_message.reply_text("⚠️ La factura ya no está disponible.")
                return
            telegram_id, amount, payment_status = invoice
            if str(payment_status or "").upper() != "PAID":
                db.rollback()
                await update.effective_message.reply_text("⛔ La factura no figura como PAGADA. No se reenviará.")
                return

            db.execute("""CREATE TABLE IF NOT EXISTS wolvpay_notifications (
                invoice_id TEXT PRIMARY KEY,
                customer_sent INTEGER NOT NULL DEFAULT 0,
                admin_sent INTEGER NOT NULL DEFAULT 0,
                approval_status TEXT NOT NULL DEFAULT 'PENDING',
                image_status TEXT NOT NULL DEFAULT 'PENDING'
            )""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(wolvpay_notifications)")}
            for column, definition in (
                ("admin_id", "INTEGER"),
                ("admin_username", "TEXT"),
                ("confirmed_at", "TEXT"),
                ("confirmation_method", "TEXT"),
                ("image_claimed_at", "TEXT"),
            ):
                if column not in columns:
                    db.execute("ALTER TABLE wolvpay_notifications ADD COLUMN " + column + " " + definition)
            db.execute("INSERT OR IGNORE INTO wolvpay_notifications (invoice_id) VALUES (?)", (invoice_id,))
            state = db.execute(
                "SELECT customer_sent, admin_sent, image_status FROM wolvpay_notifications WHERE invoice_id=?",
                (invoice_id,),
            ).fetchone()
            if not state or int(state[0] or 0) != 0 or int(state[1] or 0) != 0 or str(state[2] or "").upper() != "FAILED":
                db.rollback()
                await update.effective_message.reply_text(
                    "ℹ️ Solo se permite reenviar cuando el estado es FAILED y no consta ningún envío previo."
                )
                return

            db.execute("""CREATE TABLE IF NOT EXISTS wolvpay_resend_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id TEXT NOT NULL,
                admin_id INTEGER NOT NULL,
                admin_username TEXT NOT NULL,
                outcome TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            claim = db.execute(
                """UPDATE wolvpay_notifications
                   SET image_status='SENDING', image_claimed_at=CURRENT_TIMESTAMP,
                       admin_id=?, admin_username=?, confirmed_at=?, confirmation_method='ADMIN_RESEND'
                   WHERE invoice_id=? AND image_status='FAILED' AND customer_sent=0 AND admin_sent=0""",
                (int(admin_user.id), admin_label, confirmed_at, invoice_id),
            )
            if claim.rowcount != 1:
                db.rollback()
                await update.effective_message.reply_text("⌛ Otro proceso ya tomó esta factura. No se duplicará el envío.")
                return
            audit = db.execute(
                """INSERT INTO wolvpay_resend_audit
                   (invoice_id, admin_id, admin_username, outcome, detail)
                   VALUES (?, ?, ?, 'SENDING', 'Reintento autorizado desde el bot administrativo')""",
                (invoice_id, int(admin_user.id), admin_label),
            )
            audit_id = audit.lastrowid
            db.commit()

        main_bot = context.application.bot_data.get("main_bot")
        try:
            if not main_bot:
                raise RuntimeError("No está disponible UnaRed Bot para enviar al cliente.")
            await main_bot.send_photo(
                chat_id=int(telegram_id),
                photo="https://i.ibb.co/ccmC4XsG/86-DE6634-72-C2-4544-9-DB5-351541-A91286.png",
                caption=(
                    "💚💳 ¡PAGO CONFIRMADO! 💳💚\n\n"
                    "Tu pago fue verificado correctamente.\n"
                    f"Factura: {invoice_id}\nImporte: USD {amount}\n\n"
                    "El equipo de UnaRed continuará con tu solicitud."
                ),
            )
        except Exception as send_error:
            # No liberar image_status: el timeout puede ocurrir después de que Telegram
            # haya aceptado la foto. La reserva SENDING permite recuperar tras 5 minutos.
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute(
                    "UPDATE wolvpay_resend_audit SET outcome='UNKNOWN', detail=? WHERE id=? AND outcome='SENDING'",
                    (("Resultado ambiguo; reserva conservada: " + str(send_error))[:500], audit_id),
                )
            raise

        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute(
                """UPDATE wolvpay_notifications
                   SET image_status='SENT', image_claimed_at=NULL, customer_sent=1, admin_sent=1
                   WHERE invoice_id=? AND image_status='SENDING'""",
                (invoice_id,),
            )
            db.execute(
                "UPDATE wolvpay_resend_audit SET outcome='SENT', detail='Telegram aceptó el envío' WHERE id=? AND outcome='SENDING'",
                (audit_id,),
            )
        await update.effective_message.reply_text(
            f"✅ Confirmación reenviada al cliente {telegram_id}.\n"
            f"Factura: {invoice_id}\nAutorizó: {admin_label}\nRegistro de auditoría: #{audit_id}"
        )
    except Exception:
        logger.exception("Falló el reenvío de confirmación de pago para %s.", invoice_id)
        await update.effective_message.reply_text(
            "⚠️ No se pudo completar el reenvío. Si el estado quedó en SENDING, revisa el historial antes de reintentar."
        )


async def admin_customers_button_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entrada directa del botón CLIENTES en el bot administrativo."""
    query = update.callback_query
    if not query:
        return
    if not is_admin(update.effective_user):
        await query.answer("⛔ Acceso denegado.", show_alert=True)
        return
    try:
        await query.answer()
    except Exception:
        logger.exception("No se pudo confirmar el callback CLIENTES.")
    await admin_customers(update, context)


def build_admin_application():
    admin_app = Application.builder().token(ADMIN_BOT_TOKEN).build()
    admin_app.add_handler(CommandHandler("start", admin_bot_start))
    admin_app.add_handler(CommandHandler("panel", admin_panel))
    admin_app.add_handler(CommandHandler("stats", admin_stats))
    # Los callbacks del panel se procesan aquí; los callbacks de otros flujos no se interceptan.
    admin_app.add_handler(CommandHandler("buscarcliente", find_customer))
    admin_app.add_handler(CommandHandler("reenviarconfirmacion", admin_resend_payment_confirmation))
    # Ruta dedicada antes del router general para que CLIENTES no dependa
    # de la resolución de callbacks paginados ni de otros módulos del panel.
    admin_app.add_handler(CallbackQueryHandler(
        admin_customers_button_entry,
        pattern=r"^admin_customers$",
    ))
    admin_app.add_handler(CallbackQueryHandler(
        admin_bot_callbacks,
        pattern=r"^(admin_|av:|ap:|delivery_review:|delivery_retry_confirm:|cancel_delivery:|cancel_delivery_confirm:|delivered:|deliver_choice:(ssn|otp|check|license):|ssn_process:|ssn_complete:|profile_req_process:|profile_req_reply:|license_req_process:|license_req_reply:|copy_id:|notify_customer:|notify_retry_confirm:|customer_details:|view_customer:|contact_admin$)",
    ))
    # Captura primero los textos del editor de difusión y de las respuestas administrativas.
    admin_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_admin_profile_reply), group=-1)
    admin_app.add_error_handler(error_handler)
    return admin_app


async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        return

    # Las estadísticas locales no esperan a WolvPay. La sección Facturación
    # consulta la API por separado y muestra su propio estado de carga/error.
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            # first_seen usa CURRENT_TIMESTAMP (UTC); calculamos periodos en UTC.
            customers, today, week = get_customer_registration_counts(db, BOT_OWNER_ID)

            invoices = paid = pending = 0
            income = 0.0
            status_counts = {}
            pending_states = {
                "PENDING", "UNPAID", "PROCESSING", "AWAITING_SELECTION",
                "AWAITING_PAYMENT", "CONFIRMING_PAYMENT", "CREATED", "NEW"
            }
            for table in INVOICE_TABLES:
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if not exists:
                    continue
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                if not {"amount", "status"}.issubset(columns):
                    continue

                # Contar por estado en SQLite evita cargar todas las facturas en memoria.
                grouped_states = db.execute(
                    f"""SELECT UPPER(TRIM(COALESCE(status, 'UNKNOWN'))), COUNT(*)
                        FROM {table} GROUP BY UPPER(TRIM(COALESCE(status, 'UNKNOWN')))"""
                )
                for raw_status, raw_count in grouped_states:
                    status_value = str(raw_status or "UNKNOWN")
                    count = int(raw_count or 0)
                    invoices += count
                    status_counts[status_value] = status_counts.get(status_value, 0) + count
                    if status_value == "PAID":
                        paid += count
                    elif status_value in pending_states:
                        pending += count

                # Solo se recorren importes pagados; el cursor evita fetchall() masivo.
                paid_amounts = db.execute(
                    f"""SELECT amount FROM {table}
                        WHERE UPPER(TRIM(COALESCE(status, '')))='PAID'"""
                )
                for (amount,) in paid_amounts:
                    try:
                        parsed_amount = float(amount)
                        if parsed_amount >= 0:
                            income += parsed_amount
                    except (ValueError, TypeError, OverflowError):
                        logger.warning("Importe no válido en estadísticas, tabla %s.", table)

            music_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='digital_music_subscribers'"
            ).fetchone()
            music = (
                db.execute("SELECT COUNT(*) FROM digital_music_subscribers").fetchone()[0]
                if music_table else 0
            )

            total_clicks = db.execute(
                "SELECT COUNT(*) FROM unared_interactions WHERE telegram_id != ?",
                (int(BOT_OWNER_ID),),
            ).fetchone()[0]
            top_buttons = db.execute("""SELECT button_label, COUNT(*) AS total
                FROM unared_interactions WHERE telegram_id != ?
                GROUP BY button_key, button_label
                ORDER BY total DESC LIMIT 8""", (int(BOT_OWNER_ID),)).fetchall()
            recent = db.execute("""SELECT full_name, username, telegram_id, button_label, created_at
                FROM unared_interactions WHERE telegram_id != ?
                ORDER BY rowid DESC LIMIT 10""", (int(BOT_OWNER_ID),)).fetchall()

        # La sección de facturación de Estadísticas comparte la misma fuente oficial
        # que el módulo Facturación: API de WolvPay, no los conteos locales de SQLite.
        wolvpay_stats_text = ""
        try:
            official_invoices = await fetch_wolvpay_invoice_statistics()
            official_counts = {}
            official_income = Decimal("0")
            official_pending = {"AWAITING_SELECTION", "AWAITING_PAYMENT", "CONFIRMING_PAYMENT"}
            for invoice in official_invoices:
                state = str(invoice.get("status") or "UNKNOWN").strip().upper()
                official_counts[state] = official_counts.get(state, 0) + 1
                if state == "PAID":
                    try:
                        amount = Decimal(str(invoice.get("amount") or "0"))
                        if amount.is_finite() and amount >= 0:
                            official_income += amount
                    except (InvalidOperation, ValueError, TypeError):
                        logger.warning("Importe inválido en estadísticas oficiales de WolvPay.")
            official_pending_count = sum(
                official_counts.get(state, 0) for state in official_pending
            )
            official_expired = official_counts.get("EXPIRED", 0)
            official_underpaid = official_counts.get("UNDERPAID", 0)
            wolvpay_stats_text = (
                "💳 FACTURACIÓN WOLVPAY (FUENTE OFICIAL)\n"
                f"• Facturas creadas: {len(official_invoices)}\n"
                f"• Pendientes: {official_pending_count}\n"
                f"• Pagos confirmados: {official_counts.get('PAID', 0)}\n"
                f"• Expiradas: {official_expired}\n"
                f"• Pago incompleto: {official_underpaid}\n"
                f"• Ingresos confirmados: USD {official_income:,.2f}"
            )
        except Exception:
            logger.exception("No se pudieron cargar las cifras oficiales de WolvPay en Estadísticas.")
            wolvpay_stats_text = (
                "💳 FACTURACIÓN WOLVPAY\n"
                "⚠️ Datos oficiales no disponibles. Abre Facturación o reintenta cuando vuelva la conexión.\n"
                "No se muestran cifras locales como si fueran cifras oficiales."
            )

        top_text = "\n".join(
            f"  • {label}: {count} eventos" for label, count in top_buttons
        ) or "  • Todavía no hay interacciones registradas."
        recent_text = "\n".join(
            f"  • {name or ('@' + username if username else 'Cliente')} → {label} ({when})"
            for name, username, tid, label, when in recent
        ) or "  • Todavía no hay actividad registrada."

        other_states = {
            state: count for state, count in status_counts.items()
            if state not in {
                "PAID", "PENDING", "UNPAID", "PROCESSING", "AWAITING_SELECTION",
                "AWAITING_PAYMENT", "CONFIRMING_PAYMENT", "CREATED", "NEW"
            }
        }
        report = (
            "📊 UNARED | ESTADÍSTICAS\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "👥 CLIENTES\n"
            f"• Registrados: {customers}\n"
            f"• Nuevos hoy: {today}\n"
            f"• Últimos 7 días: {week}\n"
            f"• Modo Digital: {music}\n\n"
            "🖱️ INTERACCIONES DE CLIENTES\n"
            f"• Interacciones registradas: {total_clicks}\n\n"
            "🏆 ACCIONES MÁS REGISTRADAS\n"
            f"{top_text}\n\n"
            "🕘 ACTIVIDAD RECIENTE\n"
            f"{recent_text}\n\n"
            + wolvpay_stats_text + "\n━━━━━━━━━━━━━━━━━━"
        )
        keyboard_rows = []
        seen_customer_ids = set()
        for name, username, tid, label, when in recent:
            customer_id = int(tid)
            if customer_id in seen_customer_ids:
                continue
            seen_customer_ids.add(customer_id)
            display_name = name or (f"@{username}" if username else "Cliente")
            keyboard_rows.extend(customer_action_rows(
                customer_id,
                display_name,
                username,
            ))
        keyboard_rows.append([
            InlineKeyboardButton("↻ ACTUALIZAR", callback_data="admin_stats")
        ])
        keyboard_rows.append([
            InlineKeyboardButton("▤  MÁS ESTADÍSTICAS", callback_data="admin_stats_more")
        ])
        keyboard_rows.append([
            InlineKeyboardButton("⌂  VOLVER AL PANEL", callback_data="admin_home")
        ])
        await present_admin_text_report(
            update,
            report,
            InlineKeyboardMarkup(keyboard_rows),
        )
    except Exception:
        logger.exception("Error generando estadísticas del panel administrativo.")
        message = update.effective_message
        if message:
            await message.reply_text(
                "⚠️ No se pudieron generar las estadísticas. La causa quedó registrada en Railway."
            )


async def admin_stats_more(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        return
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            unique_clients = db.execute(
                "SELECT COUNT(DISTINCT telegram_id) FROM unared_interactions WHERE telegram_id != ?",
                (int(BOT_OWNER_ID),)
            ).fetchone()[0]
            all_buttons = db.execute("""SELECT button_key, button_label, COUNT(*) FROM unared_interactions
                WHERE telegram_id != ?
                GROUP BY button_key, button_label ORDER BY COUNT(*) DESC, button_key ASC LIMIT 12""",
                (int(BOT_OWNER_ID),)).fetchall()
            all_activity = db.execute("""SELECT full_name, username, telegram_id, button_key, button_label, created_at
                FROM unared_interactions WHERE telegram_id != ?
                ORDER BY rowid DESC LIMIT 20""", (int(BOT_OWNER_ID),)).fetchall()

        # Normaliza nombres técnicos antiguos para que el panel muestre etiquetas claras.
        friendly_labels = {
            "botproduct_template": "🤖 Licencia",
            "botproduct_otp": "🤖 BOT OTP",
            "botproduct_ssn": "🤖 BOT SSN",
            "botproduct_check": "🤖 BOT BIN",
            "my_profile": "👤 Mi Perfil",
            "start": "🚀 Inició el bot",
            "message_received": "💬 Envió un mensaje",
        }
        buttons_text = "\n".join(
            f"• {friendly_labels.get(key, label or 'Interacción')}: {count} {'evento' if count == 1 else 'eventos'}"
            for key, label, count in all_buttons
        ) or "• Todavía no hay acciones registradas."
        activity_lines = []
        for name, username, tid, key, label, when in all_activity:
            customer_name = name or (f"@{username}" if username else "Cliente")
            clean_label = friendly_labels.get(key, label or "Interacción")
            activity_lines.append(f"👤 {customer_name}\n   ↳ {clean_label}  ·  {when}")
        activity_text = "\n".join(activity_lines) or "• Todavía no hay actividad registrada."

        detail = (
            "💚 UNARED  |  DETALLE DE INTERACCIONES\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"👥 Clientes activos: {unique_clients}\n\n"
            "📊 INTERACCIONES POR ACCIÓN\n"
            f"{buttons_text}\n\n"
            "🕘 ACTIVIDAD RECIENTE  ·  ÚLTIMOS 20\n"
            f"{activity_text}\n\n"
            "━━━━━━━━━━━━━━━━━━━━"
        )
        # Una sola fila de acciones por cliente, sin repetir botones en cada interacción.
        seen_customer_ids = set()
        keyboard_rows = []
        for name, username, tid, key, label, when in all_activity:
            if int(tid) in seen_customer_ids:
                continue
            seen_customer_ids.add(int(tid))
            display_name = name or (f"@{username}" if username else "Cliente")
            keyboard_rows.extend(customer_action_rows(
                tid,
                display_name,
                username,
            ))
        keyboard_rows.extend([
            [InlineKeyboardButton("↻ ACTUALIZAR", callback_data="admin_stats_more")],
            [InlineKeyboardButton("▥ ESTADÍSTICAS", callback_data="admin_stats")],
            [InlineKeyboardButton("⌂  VOLVER AL PANEL", callback_data="admin_home")],
        ])
        await present_admin_text_report(
            update,
            detail,
            InlineKeyboardMarkup(keyboard_rows),
        )
    except Exception:
        logger.exception("Error generando el detalle de estadísticas administrativas.")
        if update.effective_message:
            await update.effective_message.reply_text(
                "⚠️ No se pudo generar el detalle. Revisa en Railway el error 'Error generando el detalle de estadísticas administrativas'."
            )


async def find_customer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Busca clientes por ID, username o nombre desde el bot administrativo."""
    message = update.effective_message
    if not is_admin(update.effective_user):
        if message:
            await message.reply_text("⛔ Acceso denegado.")
        return

    raw_query = str(context.user_data.pop("admin_customer_search_query", "") or "").strip()
    if not raw_query:
        raw_query = " ".join(context.args or []).strip()
    if not raw_query:
        await message.reply_text(
            admin_terminal_report(
                "⌕ BUSCAR CLIENTE\n\n"
                "Usa cualquiera de estos formatos:\n"
                "• /buscarcliente 123456789\n"
                "• /buscarcliente @usuario\n"
                "• /buscarcliente nombre"
            ),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⌂  VOLVER AL PANEL", callback_data="admin_home")
            ]]),
        )
        return

    try:
        matches = {}
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute("PRAGMA busy_timeout=20000")
            if raw_query.isdigit():
                tid = int(raw_query)
                customer_exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_customers'"
                ).fetchone()
                if customer_exists:
                    cols = {c[1] for c in db.execute("PRAGMA table_info(unared_customers)")}
                    if "telegram_id" in cols:
                        fields = [
                            col if col in cols else "''"
                            for col in ("username", "full_name", "first_seen", "last_seen")
                        ]
                        row = db.execute(
                            "SELECT " + ", ".join(fields) +
                            " FROM unared_customers WHERE telegram_id=?",
                            (tid,),
                        ).fetchone()
                        if row:
                            matches[tid] = {
                                "username": row[0] or "", "name": row[1] or "",
                                "first_seen": row[2] or "", "last_seen": row[3] or "",
                            }

                interactions_exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_interactions'"
                ).fetchone()
                if interactions_exists:
                    cols = {c[1] for c in db.execute("PRAGMA table_info(unared_interactions)")}
                    if "telegram_id" in cols:
                        fields = [
                            col if col in cols else "''"
                            for col in ("username", "full_name", "created_at")
                        ]
                        interaction_order = (
                            "created_at DESC, rowid DESC" if "created_at" in cols else "rowid DESC"
                        )
                        row = db.execute(
                            "SELECT " + ", ".join(fields) +
                            f" FROM unared_interactions WHERE telegram_id=? ORDER BY {interaction_order} LIMIT 1",
                            (tid,),
                        ).fetchone()
                        if row:
                            current = matches.get(tid, {})
                            matches[tid] = {
                                "username": row[0] or current.get("username", ""),
                                "name": row[1] or current.get("name", ""),
                                "first_seen": current.get("first_seen", ""),
                                "last_seen": row[2] or current.get("last_seen", ""),
                            }

                # Conserva la búsqueda histórica de clientes que solo tienen facturas.
                if tid not in matches:
                    for table in INVOICE_TABLES:
                        exists = db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                        ).fetchone()
                        if not exists:
                            continue
                        cols = {c[1] for c in db.execute(f"PRAGMA table_info({table})")}
                        if "telegram_id" in cols:
                            invoice_row = db.execute(
                                f"SELECT telegram_id FROM {table} WHERE telegram_id=? LIMIT 1",
                                (tid,),
                            ).fetchone()
                            if invoice_row:
                                matches[tid] = {
                                    "username": "", "name": "Cliente con factura",
                                    "first_seen": "", "last_seen": "",
                                }
                                break
            else:
                term = raw_query.lstrip("@").strip()
                if len(term) < 2:
                    await message.reply_text("Escribe al menos 2 caracteres para buscar por nombre o usuario.")
                    return
                customer_exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_customers'"
                ).fetchone()
                if customer_exists:
                    cols = {c[1] for c in db.execute("PRAGMA table_info(unared_customers)")}
                    if "telegram_id" in cols:
                        username_col = "username" if "username" in cols else "''"
                        name_col = "full_name" if "full_name" in cols else "''"
                        first_col = "first_seen" if "first_seen" in cols else "''"
                        last_col = "last_seen" if "last_seen" in cols else "''"
                        rows = db.execute(
                            f"""SELECT telegram_id, {username_col}, {name_col}, {first_col}, {last_col}
                                FROM unared_customers
                                WHERE lower(COALESCE({username_col}, '')) LIKE lower(?)
                                   OR lower(COALESCE({name_col}, '')) LIKE lower(?)
                                ORDER BY {last_col} DESC LIMIT 10""",
                            (f"%{term}%", f"%{term}%"),
                        ).fetchall()
                        for tid, username, name, first_seen, last_seen in rows:
                            matches[int(tid)] = {
                                "username": username or "", "name": name or "",
                                "first_seen": first_seen or "", "last_seen": last_seen or "",
                            }

                interactions_exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unared_interactions'"
                ).fetchone()
                if interactions_exists:
                    cols = {c[1] for c in db.execute("PRAGMA table_info(unared_interactions)")}
                    if "telegram_id" in cols:
                        username_col = "username" if "username" in cols else "''"
                        name_col = "full_name" if "full_name" in cols else "''"
                        matching_ids = db.execute(
                            f"""SELECT DISTINCT telegram_id
                                FROM unared_interactions
                                WHERE lower(COALESCE({username_col}, '')) LIKE lower(?)
                                   OR lower(COALESCE({name_col}, '')) LIKE lower(?)
                                LIMIT 100""",
                            (f"%{term}%", f"%{term}%"),
                        ).fetchall()
                        latest_by_id = {
                            int(row[0]): row
                            for row in fetch_latest_customer_interaction_rows(db, BOT_OWNER_ID)
                        }
                        for (matched_tid,) in matching_ids:
                            try:
                                tid = int(matched_tid)
                            except (TypeError, ValueError):
                                continue
                            latest = latest_by_id.get(tid)
                            current = matches.get(tid, {})
                            if latest:
                                username, name, last_seen = latest[1], latest[2], latest[3]
                            else:
                                username = name = last_seen = ""
                            matches[tid] = {
                                "username": username or current.get("username", ""),
                                "name": name or current.get("name", ""),
                                "first_seen": current.get("first_seen", ""),
                                "last_seen": last_seen or current.get("last_seen", ""),
                            }

        # Completa el contador de facturas por cliente sin exponer datos innecesarios.
        if matches:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("PRAGMA busy_timeout=20000")
                for tid, data in matches.items():
                    total = 0
                    for table in INVOICE_TABLES:
                        exists = db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                        ).fetchone()
                        if not exists:
                            continue
                        cols = {c[1] for c in db.execute(f"PRAGMA table_info({table})")}
                        if "telegram_id" in cols:
                            total += db.execute(
                                f"SELECT COUNT(*) FROM {table} WHERE telegram_id=?", (tid,)
                            ).fetchone()[0]
                    data["invoices"] = total

    except sqlite3.Error:
        logger.exception("Error buscando cliente con el término %r.", raw_query)
        await message.reply_text(
            "⚠️ La búsqueda encontró un problema en la base de datos. Revisa los registros de Railway."
        )
        return

    if not matches:
        await message.reply_text(
            admin_terminal_report(
                "⌕ RESULTADO DE BÚSQUEDA\n\n"
                f"No encontramos coincidencias para: {raw_query}\n"
                "Prueba con otro nombre, username o ID."
            ),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⌕  NUEVA BÚSQUEDA", callback_data="admin_search_help"),
                InlineKeyboardButton("⌂  PANEL", callback_data="admin_home"),
            ]]),
        )
        return

    keyboard_rows = []
    result_lines = []
    for tid, data in list(matches.items())[:10]:
        name = data.get("name") or "Cliente"
        username = data.get("username") or ""
        result_lines.append(
            f"👤 {name}\n"
            f"   @{username.lstrip('@') if username else 'sin_usuario'}  ·  ID {tid}\n"
            f"   🧾 Facturas: {data.get('invoices', 0)}\n"
            f"   🕒 Última actividad: {data.get('last_seen') or 'No disponible'}"
        )
        keyboard_rows.extend(customer_action_rows(tid, name, username))

    keyboard_rows.extend([
        [InlineKeyboardButton("⌕  NUEVA BÚSQUEDA", callback_data="admin_search_help")],
        [InlineKeyboardButton("⌂  VOLVER AL PANEL", callback_data="admin_home")],
    ])
    report = (
        "⌕ RESULTADOS DE BÚSQUEDA\n"
        f"Coincidencias: {len(matches)}  ·  Consulta: {raw_query}\n\n"
        + "\n\n".join(result_lines)
    )
    await message.reply_text(
        admin_terminal_report(report),
        reply_markup=InlineKeyboardMarkup(keyboard_rows),
        disable_web_page_preview=True,
    )


# =====================================
# INICIO DEL BOT CON PORTADA
# =====================================

async def publish_group_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Publica el botón persistente Menu en el grupo."""
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat or chat.type not in ("group", "supergroup"):
        if message:
            await message.reply_text("Este comando se configura desde el grupo de UnaRed.")
        return

    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("Menu")]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Pulsa Menu para abrir UnaRed",
    )
    await message.reply_text(
        "💚 UNARED | MENÚ DEL GRUPO\n\n"
        "El botón Menu quedará disponible para todos los miembros. "
        "Al pulsarlo, recibirás el acceso al menú privado de servicios.",
        reply_markup=keyboard,
    )


async def open_private_menu_from_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entrega a cualquier miembro un enlace para abrir su menú privado."""
    message = update.effective_message
    if not message or message.text != "Menu":
        return
    bot_user = await context.bot.get_me()
    if not bot_user.username:
        await message.reply_text("Abre el bot de UnaRed desde su perfil para acceder al menú.")
        return
    keyboard = InlineKeyboardMarkup([[
        public_menu_button(
            "💚 Abrir menú de UnaRed",
            url=f"https://t.me/{bot_user.username}?start=grupo",
        )
    ]])
    await message.reply_text(
        public_terminal_message(
            "ACCESO PRIVADO",
            f"{message.from_user.mention_html()}, aquí tienes el acceso al menú privado de UnaRed."
        ),
        parse_mode="HTML",
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )


async def welcome_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Da la bienvenida automáticamente a cada nuevo integrante del grupo."""
    message = update.effective_message
    if not message or not message.new_chat_members:
        return

    bot_user = await context.bot.get_me()
    for member in message.new_chat_members:
        if member.id == bot_user.id or member.is_bot:
            continue

        welcome_text = public_terminal_message(
            "ACCESO A LA COMUNIDAD",
            f"USUARIO: {member.mention_html()}\n\n"
            "Ya formas parte de la comunidad UnaRed.\n"
            "Para consultar servicios o iniciar una solicitud, "
            "abre el bot privado con el botón inferior."
        )
        keyboard = InlineKeyboardMarkup([[
            public_menu_button(
                "💚 Abrir UnaRed",
                url=f"https://t.me/{bot_user.username}?start=grupo",
            )
        ]]) if bot_user.username else None

        await message.reply_text(
            welcome_text,
            parse_mode="HTML",
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )


PUBLIC_MAIN_IMAGE_URL = "https://i.ibb.co/gbvtNSKm/Green-digital-code-terminal-display-659366ea-2-K.jpg"


def get_public_main_cover_file_id():
    """Lee el file_id de Telegram guardado para no descargar la portada en cada /start."""
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=10) as db:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute(
                """CREATE TABLE IF NOT EXISTS bot_assets (
                    asset_key TEXT PRIMARY KEY,
                    telegram_file_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            row = db.execute(
                "SELECT telegram_file_id FROM bot_assets WHERE asset_key=?",
                ("public_main_cover",),
            ).fetchone()
        return str(row[0]).strip() if row and row[0] else None
    except sqlite3.Error:
        logger.exception("No se pudo leer la caché persistente de la portada principal.")
        return None


def save_public_main_cover_file_id(file_id):
    """Guarda el file_id para que los siguientes /start usen la copia de Telegram."""
    if not file_id:
        return
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=10) as db:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute(
                """CREATE TABLE IF NOT EXISTS bot_assets (
                    asset_key TEXT PRIMARY KEY,
                    telegram_file_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            db.execute(
                """INSERT INTO bot_assets (asset_key, telegram_file_id)
                   VALUES (?, ?)
                   ON CONFLICT(asset_key) DO UPDATE SET
                     telegram_file_id=excluded.telegram_file_id,
                     updated_at=CURRENT_TIMESTAMP""",
                ("public_main_cover", str(file_id)),
            )
    except sqlite3.Error:
        logger.exception("No se pudo guardar la caché persistente de la portada principal.")


def clear_public_main_cover_file_id():
    """Invalida un file_id rechazado por Telegram para permitir una nueva carga."""
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=10) as db:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute(
                "DELETE FROM bot_assets WHERE asset_key=?",
                ("public_main_cover",),
            )
    except sqlite3.Error:
        logger.exception("No se pudo invalidar la caché de la portada principal.")


async def send_public_main_menu(message, user):
    """Envía la portada y el menú; reutiliza el file_id para que la imagen cargue rápido."""
    welcome = (
        "╔════════════════════════════╗\n"
        "║     UNARED // NETWORK      ║\n"
        "╚════════════════════════════╝\n"
        "▸ LA RED QUE MUEVE TU DINERO\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "▸ SYSTEM: ONLINE\n"
        "▸ ACCESO: CATÁLOGO PRINCIPAL\n\n"
        "Selecciona un módulo para continuar.\n"
    )
    keyboard = main_menu(user)
    timeouts = {
        "connect_timeout": 4,
        "read_timeout": 8,
        "write_timeout": 8,
        "pool_timeout": 4,
    }

    # La copia alojada en Telegram evita depender de ImgBB en cada apertura.
    cached_file_id = get_public_main_cover_file_id()
    if cached_file_id:
        try:
            await message.reply_photo(
                photo=cached_file_id,
                caption=welcome,
                reply_markup=keyboard,
                **timeouts,
            )
            return
        except BadRequest:
            logger.warning("Telegram rechazó el file_id guardado de la portada; se invalidará la caché.")
            clear_public_main_cover_file_id()
        except Exception:
            logger.exception("No se pudo reutilizar la portada guardada; se intentará renovar sin invalidar la caché.")

    # Primera carga o renovación de la caché: descargar y subir una sola vez.
    try:
        timeout = aiohttp.ClientTimeout(total=12, connect=5, sock_read=8)
        headers = {"User-Agent": "UnaRedBot/1.0"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(PUBLIC_MAIN_IMAGE_URL, allow_redirects=True) as response:
                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "").lower()
                if not content_type.startswith("image/"):
                    raise ValueError(
                        f"ImgBB no devolvió una imagen (Content-Type: {content_type or 'desconocido'})."
                    )
                image_data = await response.read()
                if not image_data or len(image_data) > 10 * 1024 * 1024:
                    raise ValueError("La portada está vacía o supera 10 MB.")

        photo = BytesIO(image_data)
        photo.name = "unared-main-cover.jpg"
        photo.seek(0)
        sent_message = await message.reply_photo(
            photo=photo,
            caption=welcome,
            reply_markup=keyboard,
            **timeouts,
        )
        if sent_message.photo:
            save_public_main_cover_file_id(sent_message.photo[-1].file_id)
        return
    except Exception:
        logger.exception("No se pudo descargar o subir la portada principal; se probará la URL directa.")

    # Último intento: permitir que Telegram obtenga la imagen desde la URL.
    try:
        await message.reply_photo(
            photo=PUBLIC_MAIN_IMAGE_URL,
            caption=welcome,
            reply_markup=keyboard,
            **timeouts,
        )
        return
    except Exception:
        logger.exception("Telegram tampoco pudo cargar la portada principal desde la URL.")

    # Nunca mostrar mensajes técnicos ni el aviso de recuperación al cliente.
    # El menú de compras sigue disponible aunque el proveedor de imágenes falle.
    await message.reply_text(
        welcome.rstrip(),
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    user = update.effective_user
    chat_type = update.effective_chat.type if update.effective_chat else None
    is_customer_event = should_track_customer(chat_type, user.id if user else None, BOT_OWNER_ID)

    # Enlace privado: /start admin_panel abre el panel solo al propietario.
    if context.args and context.args[0] == "admin_panel":
        if not is_admin(user):
            await update.effective_message.reply_text("⛔ Este panel es privado y no tienes autorización.")
            return
        await admin_panel(update, context)
        return

    # El cliente ve el catálogo antes de cualquier escritura en SQLite.
    await send_public_main_menu(update.effective_message, update.effective_user)

    # El registro se realiza después de mostrar el menú para que una base de
    # datos ocupada no retrase el acceso a los productos y servicios.
    is_new_customer = save_customer(user) if is_customer_event else False
    if is_customer_event:
        log_customer_interaction(user, "start")

    if user:
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=10) as db:
                db.execute("PRAGMA busy_timeout=10000")
                db.execute("""CREATE TABLE IF NOT EXISTS digital_music_subscribers (
                    telegram_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )""")
                db.execute(
                    """INSERT INTO digital_music_subscribers (telegram_id, username, full_name)
                       VALUES (?, ?, ?)
                       ON CONFLICT(telegram_id) DO UPDATE SET
                         username = excluded.username,
                         full_name = excluded.full_name""",
                    (user.id, user.username or "", user.full_name or ""),
                )
        except sqlite3.Error:
            logger.exception("No se pudo actualizar el registro de suscriptores de Modo Digital.")

    if is_new_customer:
        try:
            await notify_new_customer(context.application, user)
        except Exception:
            logger.exception("No se pudo enviar la alerta administrativa de nuevo cliente.")



# =====================================
# BOTONES Y NAVEGACION
# =====================================


def build_username_profile_banner(username):
    """Genera el banner oficial de UnaRed con el @username grande en la pizarra."""
    from pathlib import Path
    from PIL import Image, ImageDraw, ImageFont
    from urllib.request import Request, urlopen

    clean_username = str(username or "").strip().lstrip("@")
    display_username = f"@{clean_username}" if clean_username else "USUARIO NO CONFIGURADO"
    template_url = "https://i.ibb.co/KcZybBWP/perfil.jpg"
    template_cache = Path("/tmp/unared-profile-template.jpg")

    image = None
    try:
        if not template_cache.is_file() or template_cache.stat().st_size < 10_000:
            request = Request(template_url, headers={"User-Agent": "UnaRedBot/1.0"})
            with urlopen(request, timeout=20) as response:
                image_bytes = response.read()
            template_cache.write_bytes(image_bytes)
        with Image.open(template_cache) as source_image:
            source_image.verify()
        with Image.open(template_cache) as source_image:
            image = source_image.convert("RGB")
    except Exception:
        logger.exception("No se pudo cargar la plantilla oficial de perfil desde ImgBB")
        # Nunca enviar una imagen vacía: si la plantilla no está disponible,
        # el caller activará el perfil de texto y conservará todos sus botones.
        raise RuntimeError("No se pudo cargar la plantilla oficial de perfil")

    width, height = image.size
    draw = ImageDraw.Draw(image)

    # Tipografía bitmap arcade dibujada directamente: no depende de fuentes
    # instaladas en Railway y conserva el estilo pixelado de la referencia UnaRed.
    from PIL import ImageFilter

    glyphs = {
        "A": ("01110","10001","10001","11111","10001","10001","10001"),
        "B": ("11110","10001","10001","11110","10001","10001","11110"),
        "C": ("01111","10000","10000","10000","10000","10000","01111"),
        "D": ("11110","10001","10001","10001","10001","10001","11110"),
        "E": ("11111","10000","10000","11110","10000","10000","11111"),
        "F": ("11111","10000","10000","11110","10000","10000","10000"),
        "G": ("01111","10000","10000","10111","10001","10001","01111"),
        "H": ("10001","10001","10001","11111","10001","10001","10001"),
        "I": ("11111","00100","00100","00100","00100","00100","11111"),
        "J": ("00111","00010","00010","00010","10010","10010","01100"),
        "K": ("10001","10010","10100","11000","10100","10010","10001"),
        "L": ("10000","10000","10000","10000","10000","10000","11111"),
        "M": ("10001","11011","10101","10101","10001","10001","10001"),
        "N": ("10001","11001","10101","10011","10001","10001","10001"),
        "O": ("01110","10001","10001","10001","10001","10001","01110"),
        "P": ("11110","10001","10001","11110","10000","10000","10000"),
        "Q": ("01110","10001","10001","10001","10101","10010","01101"),
        "R": ("11110","10001","10001","11110","10100","10010","10001"),
        "S": ("01111","10000","10000","01110","00001","00001","11110"),
        "T": ("11111","00100","00100","00100","00100","00100","00100"),
        "U": ("10001","10001","10001","10001","10001","10001","01110"),
        "V": ("10001","10001","10001","10001","10001","01010","00100"),
        "W": ("10001","10001","10001","10101","10101","10101","01010"),
        "X": ("10001","10001","01010","00100","01010","10001","10001"),
        "Y": ("10001","10001","01010","00100","00100","00100","00100"),
        "Z": ("11111","00001","00010","00100","01000","10000","11111"),
        "0": ("01110","10001","10011","10101","11001","10001","01110"),
        "1": ("00100","01100","00100","00100","00100","00100","01110"),
        "2": ("01110","10001","00001","00010","00100","01000","11111"),
        "3": ("11110","00001","00001","01110","00001","00001","11110"),
        "4": ("00010","00110","01010","10010","11111","00010","00010"),
        "5": ("11111","10000","10000","11110","00001","00001","11110"),
        "6": ("01110","10000","10000","11110","10001","10001","01110"),
        "7": ("11111","00001","00010","00100","01000","01000","01000"),
        "8": ("01110","10001","10001","01110","10001","10001","01110"),
        "9": ("01110","10001","10001","01111","00001","00001","01110"),
        "@": ("01110","10001","10111","10101","10111","10000","01110"),
        ".": ("00000","00000","00000","00000","00000","00110","00110"),
        "_": ("00000","00000","00000","00000","00000","00000","11111"),
        "-": ("00000","00000","00000","11111","00000","00000","00000"),
    }
    normalized = display_username.upper()
    glyphs.setdefault(" ", ("00000",)*7)

    board_left = int(width * 0.075)
    board_right = int(width * 0.925)
    board_top = int(height * 0.585)
    board_bottom = int(height * 0.835)
    padding_x = int(width * 0.025)
    padding_y = int(height * 0.025)
    max_text_width = board_right - board_left - 2 * padding_x
    max_text_height = board_bottom - board_top - 2 * padding_y
    gap_units = 1

    # Cada carácter ocupa 5x7 módulos; el tamaño se calcula para que el
    # nombre más largo quepa en la pizarra sin abandonar la estética arcade.
    scale = max(2, min(max_text_height // 9, max_text_width // max(1, len(normalized) * 6)))
    while scale > 2 and (len(normalized) * 6 - gap_units) * scale > max_text_width:
        scale -= 1
    glyph_width = 5 * scale
    glyph_height = 7 * scale
    advance = 6 * scale
    text_width = max(0, len(normalized) * advance - scale)
    text_height = glyph_height
    mask = Image.new("L", (width, height), 0)
    mask_draw = ImageDraw.Draw(mask)
    text_x = (width - text_width) // 2
    text_y = board_top + (board_bottom - board_top - text_height) // 2

    for index, character in enumerate(normalized):
        pattern = glyphs.get(character, glyphs["-"])
        origin_x = text_x + index * advance
        for row_index, row in enumerate(pattern):
            for column_index, pixel in enumerate(row):
                if pixel == "1":
                    x0 = origin_x + column_index * scale
                    y0 = text_y + row_index * scale
                    mask_draw.rectangle(
                        (x0, y0, x0 + scale - 1, y0 + scale - 1),
                        fill=255,
                    )

    # Resplandor exterior + núcleo verde claro, como el letrero de la referencia.
    glow = mask.filter(ImageFilter.GaussianBlur(radius=max(3, scale * 1.15)))
    glow_layer = Image.new("RGBA", image.size, (0, 255, 45, 0))
    glow_layer.putalpha(glow.point(lambda value: int(value * 0.95)))
    image = Image.alpha_composite(image.convert("RGBA"), glow_layer)
    shadow = Image.new("RGBA", image.size, (0, 0, 0, 0))
    shadow.putalpha(mask.filter(ImageFilter.GaussianBlur(radius=max(2, scale // 2))))
    shadow_layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    shadow_layer.putalpha(shadow.getchannel("A"))
    image = Image.alpha_composite(image, shadow_layer)

    # Relleno bicolor blanco-verde: la parte superior recibe luz casi blanca
    # y desciende a verde neón, manteniendo el pixel art y el halo verde.
    pixels = Image.new("RGBA", image.size, (0, 0, 0, 0))
    pixels_draw = ImageDraw.Draw(pixels)
    top_color = (235, 255, 226)
    bottom_color = (75, 255, 85)
    for row in range(glyph_height):
        blend = row / max(1, glyph_height - 1)
        color = tuple(
            round(top_color[channel] * (1 - blend) + bottom_color[channel] * blend)
            for channel in range(3)
        )
        pixels_draw.line(
            (text_x, text_y + row, text_x + text_width - 1, text_y + row),
            fill=(*color, 255),
        )
    pixels.putalpha(mask)
    image = Image.alpha_composite(image, pixels)
    # Reflejo blanco verdoso en los bordes para dar volumen CRT a cada módulo.
    core_mask = mask.filter(ImageFilter.MaxFilter(3))
    core_layer = Image.new("RGBA", image.size, (225, 255, 225, 0))
    core_layer.putalpha(core_mask.point(lambda value: int(value * 0.30)))
    image = Image.alpha_composite(image, core_layer).convert("RGB")

    photo = BytesIO()
    image.save(photo, format="JPEG", quality=95, optimize=True)
    photo.name = "unared-profile.jpg"
    photo.seek(0)
    return photo


async def select_option(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    choice = query.data

    # Evita que dos pulsaciones rápidas sobre el mismo botón creen dos facturas.
    # La clave incluye el mensaje original y la acción; otra orden nueva sí puede generarse.
    invoice_actions = (
        "dayler_coin_", "pyp_coin_", "bill_coin_", "pages_coin_",
        "icloud_coin_", "edit_upload_coin_", "botbuy_statement",
    )
    if choice == "botbuy_statement" or choice.startswith(invoice_actions[:-1]):
        invoice_callback_key = (
            update.effective_chat.id,
            query.message.message_id if query.message else 0,
            choice,
        )
        if context.user_data.get("last_invoice_callback_key") == invoice_callback_key:
            await query.answer("Esta factura ya se está procesando o fue creada.", show_alert=True)
            return
        context.user_data["last_invoice_callback_key"] = invoice_callback_key

    if choice == "botproduct_statement":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/JjrJPb5D/585027523-1795792703954278.jpg",
            caption=public_terminal_message(
                "BOT EXTRATO",
                "💚 BOT EXTRATO BANCARIO\n\n"
                "Servicio para gestionar extractos de cuentas propias o cuentas con autorización del titular.\n\n"
                "💵 Precio: US$45"
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🤖𝑪𝑶𝑴𝑷𝑹𝑨𝑹 𝑩𝑶𝑻", callback_data="botbuy_statement")],
                [public_menu_button("❓ Ayuda", callback_data="bothelp_statement")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver al catálogo", callback_data="tool_bots")],
            ]),
        )
        return

    if choice == "bothelp_statement":
        await query.answer()
        await query.message.reply_text(public_terminal_message(
            "BOT EXTRATO // AYUDA",
            "El servicio es únicamente para cuentas propias o autorizadas. "
            "Nunca compartas contraseñas, PIN, CVV ni códigos de verificación. "
            "El equipo te indicará los documentos y pasos necesarios por un canal seguro."
        ))
        return

    if choice == "botbuy_statement":
        await query.answer()
        if not WOLVPAY_API_KEY:
            await query.message.reply_text(public_terminal_message(
                "PAYMENT SYSTEM",
                "⚠ El pago automático no está configurado. Contacta al equipo para continuar."
            ))
            return
        user = update.effective_user
        if await reuse_pending_invoice_if_available(query.message, user.id, "bank_statement_invoices", "BOT EXTRATO BANCARIO", "45.00", {"category": "BOT EXTRATO BANCARIO"}):
            return

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WOLVPAY_API_URL}/invoices",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}", "Content-Type": "application/json"},
                    json={"amount": 45, "currency": "USD", "coin": "trc20_usdt",
                          "description": "UnaRed | BOT EXTRATO BANCARIO",
                          "white_label": False},
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status not in (200, 201) or payload.get("success") is False:
                        raise RuntimeError("WolvPay invoice creation failed")
            data = payload.get("data") or payload
            invoice_id = data.get("invoice_id")
            invoice_url = data.get("url") or data.get("payment_url")
            if not invoice_id or not invoice_url:
                raise RuntimeError("Incomplete invoice response")
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS bank_statement_invoices (
                    invoice_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL, category TEXT NOT NULL, username TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )""")
                db.execute(
                    "INSERT INTO bank_statement_invoices (invoice_id, telegram_id, amount, category, username, status) VALUES (?, ?, ?, ?, ?, 'PENDING')",
                    (invoice_id, user.id, "45.00", "BOT EXTRATO BANCARIO", user.username or ""),
                )
            await notify_invoice_pending(context.application, user.id, invoice_id, "45", "BOT EXTRATO BANCARIO", "bank_statement_invoices", send_customer=False, send_admin=True, invoice_url=invoice_url)
            await query.message.reply_text(
                public_terminal_message(
                    "INVOICE",
                    f"💚 FACTURA CREADA\nProducto: BOT EXTRATO BANCARIO\nImporte: US$45\nFactura: {invoice_id}\n\nEl servicio se procesa tras verificar el pago y revisar la autorización."
                ),
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url)],
                    [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
                    [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
                    [public_menu_button("⬅️ Volver", callback_data="tool_bots")],
                ]),
            )
        except Exception:
            logger.exception("Error creando factura BOT EXTRATO BANCARIO.")
            await query.message.reply_text(public_terminal_message("INVOICE ERROR", "No pudimos generar la factura. Inténtalo más tarde."))
        return

    if choice == "bot_coming_soon_1":
        await query.answer("🤖 BOT PRÓXIMAMENTE", show_alert=True)
        return

    # Acciones vinculadas a la factura exacta del mensaje del cliente.
    if choice.startswith(("iv:", "ip:")):
        action, invoice_id = choice.split(":", 1)
        await query.answer()
        try:
            invoice_record = None
            table_name = None
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                resolved, resolve_error = resolve_invoice_source(db, invoice_id)
                if not resolved:
                    message = (
                        "⛔ Esta factura tiene un ID duplicado en el sistema. No se procesará "
                        "hasta que el equipo de UnaRed resuelva la identidad."
                        if resolve_error == "AMBIGUOUS"
                        else "⚠️ No encontramos esta factura. Genera una nueva o contacta a UnaRed."
                    )
                    await query.message.reply_text(message)
                    return
                table_name, invoice_identity = resolved
                invoice_record = db.execute(
                    "SELECT telegram_id, amount, status FROM " + table_name + " WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
            if not invoice_record:
                await query.message.reply_text(public_terminal_message("INVOICE STATUS", "La factura cambió mientras se consultaba. Actualiza el menú."))
                return
            telegram_id, expected_amount, current_status = invoice_record
            if int(telegram_id) != int(update.effective_user.id):
                await query.message.reply_text(public_terminal_message("ACCESS DENIED", "Esta factura no pertenece a tu cuenta."))
                return
            status_now = str(current_status or "").upper()
            service_names = {
                "bill_invoices": "Pago de servicios",
                "dayler_invoices": "Dayler",
                "pyp_invoices": "Método PyP",
                "demo_bot_invoices": "Bot de demostración",
                "pages_invoices": "Páginas Web / Buy CC",
                "icloud_invoices": "iCloud",
                "loans_invoices": "Préstamos",
                "edit_upload_invoices": "Editar y subir papel",
                "wallet_topup_invoices": "Recarga de saldo UnaRed",
            }
            service_name = service_names.get(table_name, "Servicio UnaRed")
            if table_name == "demo_bot_invoices":
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    product_row = db.execute(
                        "SELECT product FROM demo_bot_invoices WHERE invoice_id = ?",
                        (invoice_id,),
                    ).fetchone()
                product_labels = {
                    "otp": "BOT OTP",
                    "ssn": "BOT SSN",
                    "check": "BOT BIN",
                    "template": "LICENCIA",
                }
                if product_row:
                    service_name = product_labels.get(str(product_row[0]).lower(), str(product_row[0]))
            if status_now == "PAID":
                await query.message.reply_text(public_terminal_message("PAYMENT CONFIRMED", "Esta factura ya figura como PAGADA. El equipo de UnaRed continuará con tu solicitud."))
                return
            if status_now in ("CANCELLED", "CANCELED", "REJECTED"):
                await query.message.reply_text(public_terminal_message("INVOICE CLOSED", "Esta factura está cancelada o rechazada. Genera una nueva si deseas continuar."))
                return

            admin_bot = context.application.bot_data.get("admin_bot")
            if action == "ip":
                if table_name == "dayler_invoices":
                    context.user_data["dayler_step"] = "receipt"
                    context.user_data["dayler_invoice_id"] = invoice_id
                    await query.message.reply_text(
                        "💚 DAYLER | REFERENCIA DE PAGO\n\n"
                        "Envía el hash o la referencia de la transacción.\n"
                        "No envíes tu contraseña SIP. La configuración se gestionará de forma segura después de verificar el pago."
                    )
                    return
                notification_bot = admin_bot or context.application.bot
                username = "@" + update.effective_user.username if update.effective_user.username else "Sin username público"
                await notification_bot.send_message(
                    chat_id=int(ADMIN_CHAT_ID),
                    text=(
                        "🔔 CLIENTE INDICA QUE YA PAGÓ | UNARED\n\n"
                        f"👤 Cliente: {update.effective_user.full_name} ({username})\n"
                        f"🆔 Telegram ID: {update.effective_user.id}\n"
                        f"🛠️ Servicio: {service_name}\n"
                        f"💵 Importe: USD {expected_amount}\n"
                        f"🧾 Factura WolvPay: {invoice_id}\n"
                        "⌛ Estado: pendiente de verificación. Este aviso no confirma el pago."
                    ),
                    reply_markup=InlineKeyboardMarkup([
                        [
                            public_menu_button("🔎 VERIFICAR PAGO", callback_data=f"av:{invoice_id}"),
                            public_menu_button("✅ Pagado (manual)", callback_data=f"ap:{invoice_id}"),
                        ],
                        [public_menu_button("👤 FICHA", callback_data=f"view_customer:{int(telegram_id)}")],
                        [public_menu_button("🔔 Mandar alerta", callback_data=f"notify_customer:{int(telegram_id)}")],
                    ]),
                )
                await query.message.reply_text(public_terminal_message("PAYMENT PENDING", "Avisamos al equipo de UnaRed. Tu factura sigue pendiente hasta que WolvPay confirme el pago."))
                return

            if not WOLVPAY_API_KEY:
                await query.message.reply_text(public_terminal_message("PAYMENT SYSTEM", "La verificación con WolvPay no está configurada. Contacta al equipo de UnaRed."))
                return
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{WOLVPAY_API_URL}/invoices/{invoice_id}",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status != 200:
                        logger.error("WolvPay customer verification HTTP %s for invoice %s", response.status, invoice_id)
                        await query.message.reply_text(public_terminal_message("PAYMENT CHECK", "No pudimos consultar WolvPay ahora mismo. Inténtalo de nuevo en unos minutos."))
                        return
            invoice = payload.get("data") or payload
            provider_status = str(invoice.get("status", "")).upper()
            provider_id = str(invoice.get("invoice_id", invoice_id))
            provider_amount = Decimal(str(invoice.get("amount", "0")))
            provider_currency = str(invoice.get("currency") or "USD").upper()
            if provider_id != str(invoice_id):
                await query.message.reply_text(public_terminal_message("SECURITY CHECK", "WolvPay devolvió una factura diferente. No se modificó tu registro."))
                return
            if provider_status != "PAID":
                await query.message.reply_text(public_terminal_message("PAYMENT PENDING", "WolvPay todavía no confirma el pago. Espera unos minutos y vuelve a verificar."))
                return
            expected_decimal = Decimal(str(expected_amount))
            if provider_amount != expected_decimal or provider_currency != "USD":
                logger.warning(
                    "WolvPay customer verify mismatch for %s: expected_amount=%s "
                    "provider_amount=%s provider_currency=%s provider_status=%s",
                    invoice_id, expected_decimal, provider_amount,
                    provider_currency, provider_status,
                )
                await query.message.reply_text(public_terminal_message("SECURITY CHECK", "El importe o la moneda no coinciden con el registro. No se confirmó el pago; contacta a UnaRed."))
                return
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("BEGIN IMMEDIATE")
                latest, latest_error = resolve_invoice_source(db, invoice_id)
                if (
                    not latest
                    or latest[0] != table_name
                    or int(latest[1].get("telegram_id")) != int(update.effective_user.id)
                ):
                    db.rollback()
                    await query.message.reply_text(
                        "⛔ La identidad de esta factura cambió o es ambigua. No se modificó el pago; contacta a UnaRed."
                    )
                    return
                latest_row = db.execute(
                    "SELECT amount, status FROM " + table_name + " WHERE invoice_id=? AND telegram_id=?",
                    (invoice_id, update.effective_user.id),
                ).fetchone()
                if (
                    not latest_row
                    or Decimal(str(latest_row[0])) != Decimal(str(expected_amount))
                    or str(latest_row[1] or "").upper() not in ("PENDING", "EXPIRED")
                ):
                    db.rollback()
                    await query.message.reply_text(
                        "ℹ️ La factura ya cambió de estado o sus datos no coinciden. No se aplicó otro cambio."
                    )
                    return
                updated = db.execute(
                    "UPDATE " + table_name + " SET status='PAID' "
                    "WHERE invoice_id=? AND telegram_id=? AND status IN ('PENDING', 'EXPIRED')",
                    (invoice_id, update.effective_user.id),
                )
                if updated.rowcount != 1:
                    db.rollback()
                    await query.message.reply_text(public_terminal_message("INVOICE STATUS", "La factura ya fue procesada por otro evento. No se repitió el cambio."))
                    return
                if table_name == "ssn_assistance_invoices":
                    db.execute(
                        "UPDATE ssn_assistance_invoices SET request_status='PAID' WHERE invoice_id=? AND request_status='WAITING_PAYMENT'",
                        (invoice_id,),
                    )
                elif table_name == "wallet_topup_invoices":
                    credit_wallet_topup(db, invoice_id, telegram_id, expected_amount)
                db.commit()
            username = "@" + update.effective_user.username if update.effective_user.username else "Sin username público"
            notification_bot = admin_bot or context.application.bot
            if table_name == "wallet_topup_invoices":
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    wallet_balance = get_wallet_balance(db, telegram_id)
                admin_notice = wallet_topup_admin_message(
                    username, telegram_id, expected_amount, wallet_balance, invoice_id
                )
                admin_keyboard = wallet_topup_admin_keyboard(telegram_id)
            else:
                admin_notice = (
                    "💚 PAGO VERIFICADO CON WOLVPAY | UNARED\n\n"
                    f"👤 Cliente: {username}\n"
                    f"🆔 Telegram ID: {update.effective_user.id}\n"
                    f"🛠️ Servicio: {service_name}\n"
                    f"💵 Importe: USD {expected_amount}\n"
                    f"🧾 Factura: {invoice_id}\n"
                    "✅ Estado: PAID, confirmado consultando WolvPay."
                )
                admin_keyboard = wolvpay_delivery_keyboard(invoice_id, table_name)
            await notification_bot.send_message(
                chat_id=int(BOT_OWNER_ID),
                text=admin_notice,
                reply_markup=admin_keyboard,
            )
            await query.message.reply_text(
                "✅ WolvPay confirma el pago. Tu factura quedó marcada como PAGADA y el equipo de UnaRed fue notificado."
                + ("\n\n⌛️ Estado de tu solicitud: Cargando... Puedes consultar el avance con «Ver estado»." if table_name == "ssn_assistance_invoices" else "")
                + ("\n\n💰 Tu recarga fue acreditada una sola vez. Consulta tu saldo desde Mi perfil." if table_name == "wallet_topup_invoices" else "")
            )
            # Registra los avisos directos de esta verificación para que el webhook
            # posterior no vuelva a enviar la misma confirmación.
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS wolvpay_notifications (
                    invoice_id TEXT PRIMARY KEY,
                    customer_sent INTEGER NOT NULL DEFAULT 0,
                    admin_sent INTEGER NOT NULL DEFAULT 0,
                    approval_status TEXT NOT NULL DEFAULT 'PENDING',
                    image_status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                notification_columns = {column[1] for column in db.execute("PRAGMA table_info(wolvpay_notifications)")}
                for column, definition in (
                    ("customer_claimed_at", "TEXT"),
                    ("admin_claimed_at", "TEXT"),
                    ("image_claimed_at", "TEXT"),
                ):
                    if column not in notification_columns:
                        db.execute("ALTER TABLE wolvpay_notifications ADD COLUMN " + column + " " + definition)
                db.execute(
                    """INSERT INTO wolvpay_notifications
                       (invoice_id, customer_sent, admin_sent, approval_status, image_status)
                       VALUES (?, 1, 1, 'APPROVED', 'SENT')
                       ON CONFLICT(invoice_id) DO UPDATE SET
                           customer_sent=1, admin_sent=1, approval_status='APPROVED',
                           image_status='SENT', customer_claimed_at=NULL,
                           admin_claimed_at=NULL, image_claimed_at=NULL""",
                    (invoice_id,),
                )
        except (aiohttp.ClientError, asyncio.TimeoutError, sqlite3.Error, InvalidOperation, ValueError, TypeError):
            logger.exception("Error processing customer invoice action %s for %s", choice, update.effective_user.id)
            await query.message.reply_text(public_terminal_message("SYSTEM ERROR", "No pudimos procesar la solicitud ahora mismo. Inténtalo más tarde o contacta a UnaRed."))
        except Exception:
            logger.exception("Unexpected error processing customer invoice action %s", choice)
            await query.message.reply_text(public_terminal_message("SYSTEM ERROR", "No pudimos completar la acción. El equipo de UnaRed puede revisarlo."))
        return

    # Responder de inmediato al botón Pago Bill para quitar el indicador de carga.
    callback_answered = False
    if choice == "pagos":
        await query.answer()
        callback_answered = True

    if should_track_customer(
        update.effective_chat.type if update.effective_chat else None,
        update.effective_user.id if update.effective_user else None,
        BOT_OWNER_ID,
    ):
        save_customer(update.effective_user)

    if choice.startswith("copy_id:"):
        if not is_admin(update.effective_user):
            await query.answer("⛔ No autorizado.", show_alert=True)
            return
        try:
            telegram_id = int(choice.split(":", 1)[1])
            await query.answer("Te envié el ID para que puedas copiarlo.")
            await reply_with_copyable_id(query, telegram_id)
        except (ValueError, IndexError):
            await query.answer("ID no válido.", show_alert=True)
        return

    if choice.startswith("cancel_invoice:"):
        parts = choice.split(":", 2)
        if len(parts) == 2:
            invoice_id = parts[1].strip()
            legacy_table = None
        elif len(parts) == 3:
            legacy_table = parts[1].strip()
            invoice_id = parts[2].strip()
        else:
            await query.answer("Factura no válida.", show_alert=True)
            return

        telegram_id = update.effective_user.id if update.effective_user else None
        if not telegram_id or not invoice_id:
            await query.answer("No pudimos validar tu factura.", show_alert=True)
            return

        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("PRAGMA busy_timeout=20000")
                ensure_invoice_reminder_schema(db)
                resolved, identity_error = resolve_invoice_source(
                    db, invoice_id, telegram_id=telegram_id,
                )
                if not resolved:
                    await query.answer(
                        "Esta factura no existe, no te pertenece o no está disponible.",
                        show_alert=True,
                    )
                    return
                table_name, invoice_record = resolved
                if legacy_table and legacy_table != table_name:
                    await query.answer("La factura no coincide con su registro.", show_alert=True)
                    return
                local_status = str(invoice_record.get("status") or "").upper()
                if local_status not in {
                    "PENDING", "WAITING_PAYMENT", "CONFIRMING_PAYMENT", "UNDERPAID",
                }:
                    await query.answer(
                        "Esta factura ya no figura como pendiente. No se cambió su estado.",
                        show_alert=True,
                    )
                    return

                stopped = stop_invoice_reminders(
                    db, invoice_id, telegram_id, reason="customer_request",
                )
                reminder_state = db.execute(
                    "SELECT status, stop_reason FROM unared_invoice_reminders "
                    "WHERE invoice_id=? AND telegram_id=?",
                    (invoice_id, int(telegram_id)),
                ).fetchone()
                already_stopped = bool(
                    reminder_state
                    and reminder_state[0] == "STOPPED"
                    and reminder_state[1] == "customer_request"
                )
                if not stopped and not already_stopped:
                    await query.answer(
                        "No encontramos recordatorios activos para esta factura.",
                        show_alert=True,
                    )
                    return
        except sqlite3.Error:
            logger.exception("No se pudo registrar la solicitud para detener recordatorios de %s.", invoice_id)
            await query.answer("No pudimos registrar tu solicitud. Inténtalo más tarde.", show_alert=True)
            return

        await query.answer(
            "Solicitud registrada. No recibirás más recordatorios.",
            show_alert=True,
        )
        try:
            if query.message and query.message.reply_markup:
                remaining_rows = [
                    [button for button in row if button.callback_data != choice]
                    for row in query.message.reply_markup.inline_keyboard
                ]
                remaining_rows = [row for row in remaining_rows if row]
                await query.edit_message_reply_markup(
                    reply_markup=InlineKeyboardMarkup(remaining_rows) if remaining_rows else None
                )
        except Exception:
            logger.exception("No se pudo retirar el botón de cancelar de la alerta %s.", invoice_id)
        await query.message.reply_text(
            public_terminal_message(
                "RECORDATORIOS DETENIDOS",
                "💚 Registramos tu solicitud. No recibirás más recordatorios de esta factura.\n\n"
                "⚠️ Esto no cancela la factura alojada en WolvPay: el enlace puede seguir aceptando el pago "
                "hasta que el proveedor confirme su vencimiento."
            )
        )
        return
    if should_track_customer(
        update.effective_chat.type if update.effective_chat else None,
        update.effective_user.id if update.effective_user else None,
        BOT_OWNER_ID,
    ):
        log_customer_interaction(update.effective_user, choice)

    # Feedback visual para las acciones principales de UnaRed.
    # Telegram no permite animar el botón; mostramos estado de proceso
    # y retiramos el teclado anterior mientras el bot prepara la respuesta.
    loading_actions = {
        "bill_pay",
        "dayler_pay",
        "pyp_pay",
        "music_catalog",
        "music_submit",
        "tool_edit_upload",
    }
    is_loading_action = (
        choice in loading_actions
        or choice.startswith((
            "bill_coin_",
            "dayler_coin_",
            "pyp_coin_",
            "pages_coin_",
            "icloud_coin_",
            "edit_upload_coin_",
        ))
    )

    if is_loading_action:
        await query.answer("⏳ Procesando tu selección...", show_alert=False)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            logger.debug("No se pudo retirar el teclado anterior para %s.", choice, exc_info=True)
    elif not callback_answered:
        await query.answer()

    # ACCESO AL PANEL ADMINISTRATIVO DESDE EL MENÚ PRINCIPAL
    if choice == "open_admin_panel":
        await admin_panel(update, context)
        return

    # ACCIONES DEL PANEL ADMINISTRATIVO
    if choice == "admin_stats":
        await admin_stats(update, context)
        return

    if choice == "admin_search_help":
        if not is_admin(update.effective_user):
            await query.message.reply_text("⛔ Panel privado.")
            return
        await query.message.reply_text(
            "🔎 UNARED | BUSCAR CLIENTE\n\n"
            "Usa el comando:\n/buscarcliente TELEGRAM_ID\n\n"
            "Ejemplo: /buscarcliente 123456789\n"
            "El cliente debe haber iniciado o interactuado con el bot para aparecer en el registro."
        )
        return

    # VOLVER AL MENU PRINCIPAL: mostrar la misma pantalla de inicio de /start.

    if choice == "menu_home":
        context.user_data.clear()

        await query.answer()
        await send_public_main_menu(query.message, update.effective_user)
        return

    # MI PERFIL DEL CLIENTE

    if choice == "my_profile":
        await query.answer()
        user = update.effective_user
        if not user.username:
            await query.message.reply_text(
                public_terminal_message("PROFILE // USERNAME REQUIRED", (
                    "🔐 PARA ACTIVAR TU PERFIL DE UNARED\n\n"
                    "Necesitas configurar un nombre de usuario público de Telegram (@usuario).\n\n"
                    "1. Abre Telegram y entra en Ajustes / Configuración.\n"
                    "2. Pulsa Editar perfil.\n"
                    "3. Selecciona Nombre de usuario y crea uno disponible.\n"
                    "4. Regresa aquí y pulsa «Ya lo configuré» para comprobarlo.\n\n"
                    "Tu @usuario aparecerá en la pizarra de tu perfil."
                )),
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔄 Ya lo configuré — comprobar", callback_data="my_profile")],
                    [public_menu_button("⬅️ Volver al menú principal", callback_data="menu_home")],
                ]),
            )
            return
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            ensure_wallet_tables(db)
            wallet_row = db.execute(
                "SELECT balance FROM unared_wallets WHERE telegram_id=?",
                (user.id,),
            ).fetchone()
        balance = wallet_row[0] if wallet_row else "0.00"
        profile_keyboard = InlineKeyboardMarkup([
            [
                public_menu_button("➕ Recargar saldo", callback_data="wallet_topup_start", style="success"),
                public_menu_button("🧾 Mis facturas", callback_data="profile_invoices"),
            ],
            [
                public_menu_button("📦 Mis pedidos", callback_data="profile_orders"),
                public_menu_button("🔄 Movimientos", callback_data="profile_movements"),
            ],
            [public_menu_button("📋 Mis solicitudes", callback_data="ssn_status")],
            [public_menu_button("👤 Comprar perfiles", callback_data="tool_profiles")],
            [public_menu_button("📞 Alquilar línea Dayler", callback_data="tool_dayler", style="success")],
            [public_menu_button("🗂️ Páginas De CC", callback_data="tool_pages", style="primary")],
            [
                public_menu_button("🪪 SSN", callback_data="profile_ssn_info"),
                public_menu_button("🪪 Licencia", callback_data="profile_license_info"),
            ],
            [public_menu_button("⬅️ Volver al menú principal", callback_data="menu_home")],
        ])
        profile_caption = public_terminal_message("PROFILE", (
            "👤 INFORMACIÓN DE LA CUENTA\n"
            f"Usuario: @{user.username if user.username else 'Sin username'}\n"
            f"ID: {user.id}\n\n"
            "💰 SALDO DISPONIBLE\n"
            f"US${balance}\n\n"
            "📂 GESTIÓN DE CUENTA\n"
            "Consulta tus facturas, pedidos, movimientos y solicitudes.\n\n"
            "🛍️ SERVICIOS\n"
            "Accede a los servicios disponibles desde los botones."
        ))
        try:
            profile_banner = build_username_profile_banner(user.username)
            await query.message.reply_photo(
                photo=profile_banner,
                caption=profile_caption,
                reply_markup=profile_keyboard,
            )
        except Exception:
            logger.exception("No se pudo generar o enviar el banner de Mi Perfil para el usuario %s", user.id)
            # El perfil y sus botones deben seguir disponibles aunque falle la imagen.
            await query.message.reply_text(
                profile_caption,
                reply_markup=profile_keyboard,
            )
        return

    if choice == "profile_orders":
        await query.answer()
        user = update.effective_user
        orders = []
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                ensure_order_tracking_columns(db)
                ensure_invoice_delivery_schema(db)
                delivery_table_exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_delivery_status'"
                ).fetchone() is not None
                delivered_ids = set()
                if delivery_table_exists:
                    delivery_columns = {
                        row[1] for row in db.execute("PRAGMA table_info(invoice_delivery_status)")
                    }
                    if {"invoice_id", "telegram_id"}.issubset(delivery_columns):
                        delivered_ids = {
                            str(row[0]) for row in db.execute(
                                "SELECT invoice_id FROM invoice_delivery_status WHERE telegram_id=? AND status='SENT'",
                                (user.id,),
                            ).fetchall()
                        }

                service_names = {
                    "bill_invoices": "Pago de servicios",
                    "dayler_invoices": "Línea Dayler",
                    "pyp_invoices": "Método PyP",
                    "demo_bot_invoices": "Servicio digital",
                    "pages_invoices": "Páginas web",
                    "icloud_invoices": "iCloud",
                    "loans_invoices": "Préstamos",
                    "edit_upload_invoices": "Edición de documentos",
                    "ssn_assistance_invoices": "Asistencia de perfil",
                    "wallet_topup_invoices": "Recarga de saldo",
                    "bank_statement_invoices": "Extracto bancario",
                }
                for table_name in INVOICE_TABLES:
                    exists = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table_name,),
                    ).fetchone()
                    if not exists:
                        continue
                    columns = {row[1] for row in db.execute("PRAGMA table_info(" + table_name + ")")}
                    if not {"invoice_id", "telegram_id", "amount", "status"}.issubset(columns):
                        continue
                    date_column = "created_at" if "created_at" in columns else "NULL"
                    extra_column = "request_status" if "request_status" in columns else "NULL"
                    rows = db.execute(
                        "SELECT invoice_id, amount, status, " + date_column + ", " + extra_column +
                        " FROM " + table_name + " WHERE telegram_id=?",
                        (user.id,),
                    ).fetchall()
                    for invoice_id, amount, payment_status, created_at, request_status in rows:
                        payment_status = str(payment_status or "UNKNOWN").upper()
                        service_status = str(request_status or "").upper()
                        if payment_status in ("CANCELLED", "CANCELED", "REJECTED", "EXPIRED"):
                            state = {
                                "CANCELLED": "❌ Cancelado", "CANCELED": "❌ Cancelado",
                                "REJECTED": "⛔ Rechazado", "EXPIRED": "⌛ Expirado",
                            }[payment_status]
                        elif payment_status == "PENDING":
                            state = "🟡 Pendiente de pago"
                        elif service_status == "COMPLETED" or payment_status == "COMPLETED" or str(invoice_id) in delivered_ids:
                            state = "🟢 Completado"
                        elif service_status == "PROCESSING" or payment_status == "PROCESSING":
                            state = "🔵 En proceso"
                        elif payment_status == "PAID":
                            state = "🔵 Pago confirmado · preparando pedido"
                        else:
                            state = "ℹ️ " + payment_status.replace("_", " ").title()
                        orders.append((
                            str(created_at or ""), service_names.get(table_name, "Servicio UnaRed"),
                            str(invoice_id), str(amount), state
                        ))
            orders.sort(key=lambda item: item[0], reverse=True)
            orders = orders[:10]
        except sqlite3.Error:
            logger.exception("No se pudieron consultar los pedidos del cliente %s.", user.id)
            await query.message.reply_text(public_terminal_message("ORDERS", "No pudimos cargar tus pedidos en este momento."))
            return

        order_lines = [
            f"📦 {service}\n"
            f"💵 Importe: USD {amount}\n"
            f"📍 Estado: {state}\n"
            f"🧾 Factura: {invoice_id}"
            + f"\n🕒 {created_at if created_at else 'Fecha no registrada'}"
            for created_at, service, invoice_id, amount, state in orders
        ]
        await query.message.reply_text(
            public_terminal_message("ORDERS", (
            ("\n\n".join(order_lines) if order_lines else "Todavía no tienes pedidos registrados.")
            + "\n\n🔄 Consulta esta sección nuevamente para ver los cambios de estado."
            )),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🔄 Actualizar pedidos", callback_data="profile_orders")],
                [public_menu_button("👤 Volver a Mi Perfil", callback_data="my_profile")],
                [public_menu_button("⬅️ Menú principal", callback_data="menu_home")],
            ]),
        )
        return

    if choice == "profile_invoices":
        await query.answer()
        user = update.effective_user
        rows = []
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                for table_name in INVOICE_TABLES:
                    exists = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table_name,),
                    ).fetchone()
                    if not exists:
                        continue
                    columns = {row[1] for row in db.execute("PRAGMA table_info(" + table_name + ")")}
                    if not {"invoice_id", "telegram_id", "amount", "status"}.issubset(columns):
                        continue
                    date_column = "created_at" if "created_at" in columns else "NULL"
                    service_names = {
                        "wallet_topup_invoices": "Recarga de saldo",
                        "dayler_invoices": "Línea Dialer",
                        "pages_invoices": "Páginas web",
                        "pyp_invoices": "Método PyP",
                        "icloud_invoices": "iCloud",
                        "bill_invoices": "Pago de servicios",
                        "edit_upload_invoices": "Edición de documentos",
                        "ssn_assistance_invoices": "Asistencia de perfil",
                        "demo_bot_invoices": "Demo sandbox",
                    }
                    for invoice_id, amount, status, created_at in db.execute(
                        "SELECT invoice_id, amount, status, " + date_column +
                        " FROM " + table_name + " WHERE telegram_id=?",
                        (user.id,),
                    ).fetchall():
                        rows.append((created_at or "", service_names.get(table_name, "Servicio UnaRed"),
                                     invoice_id, amount, str(status or "UNKNOWN").upper()))
            rows.sort(key=lambda item: item[0], reverse=True)
            rows = rows[:12]
        except sqlite3.Error:
            logger.exception("No se pudieron consultar las facturas del cliente %s.", user.id)
            await query.message.reply_text(public_terminal_message("INVOICES", "No pudimos cargar tus facturas en este momento."))
            return
        status_labels = {
            "PENDING": "⌛ Pendiente", "PAID": "✅ Pagada",
            "CANCELLED": "❌ Cancelada", "CANCELED": "❌ Cancelada",
            "REJECTED": "⛔ Rechazada",
        }
        lines = [
            f"• {service} · US${amount}\n  {status_labels.get(status, status)}"
            + (f" · {created_at}" if created_at else "")
            + f"\n  Factura: {invoice_id}"
            for created_at, service, invoice_id, amount, status in rows
        ]
        await query.message.reply_text(
            public_terminal_message("INVOICES", (
            ("\n\n".join(lines) if lines else "Todavía no tienes facturas registradas.")
            )),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("👤 Volver a Mi Perfil", callback_data="my_profile")],
                [public_menu_button("⬅️ Menú principal", callback_data="menu_home")],
            ]),
        )
        return

    if choice == "profile_movements":
        await query.answer()
        user = update.effective_user
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                ensure_wallet_tables(db)
                rows = db.execute(
                    """SELECT entry_type, amount, invoice_id, created_at
                       FROM unared_wallet_ledger WHERE telegram_id=?
                       ORDER BY id DESC LIMIT 12""",
                    (user.id,),
                ).fetchall()
        except sqlite3.Error:
            logger.exception("No se pudieron consultar los movimientos del cliente %s.", user.id)
            await query.message.reply_text(public_terminal_message("WALLET", "No pudimos cargar tus movimientos en este momento."))
            return
        lines = [
            f"• {'Recarga' if entry_type == 'TOPUP' else 'Servicio'} · "
            f"{'+' if Decimal(str(amount)) >= 0 else ''}US${amount}\n"
            f"  {created_at}\n  Referencia: {invoice_id}"
            for entry_type, amount, invoice_id, created_at in rows
        ]
        await query.message.reply_text(
            public_terminal_message("WALLET", (
            ("\n\n".join(lines) if lines else "Todavía no tienes movimientos de saldo.")
            )),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("👤 Volver a Mi Perfil", callback_data="my_profile")],
                [public_menu_button("⬅️ Menú principal", callback_data="menu_home")],
            ]),
        )
        return

    if choice == "profile_pages_info":
        await query.answer()
        await query.message.reply_text(
            public_terminal_message("PÁGINAS WEB", (
            "🗂️ PÁGINAS WEB\n\n"
            "Podemos orientar sobre desarrollo y diseño de páginas web legítimas. "
            "No ofrecemos páginas destinadas a suplantar servicios, capturar credenciales "
            "ni recopilar datos de tarjetas o códigos de seguridad.\n\n"
            "Contacta al equipo para solicitar una página web legítima."
            )),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("💬 Contactar a UnaRed", url="https://t.me/flowmontana777")],
                [public_menu_button("👤 Volver a Mi Perfil", callback_data="my_profile")],
            ]),
        )
        return

    # BANCOS

    if choice == "menu_banks":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/sptC6Y0J/photo-2026-11-09-01-00-59.jpg",
            caption=public_terminal_message("BANKING", "🏦 SELECCIONA TU BANCO:"),
            reply_markup=banks_menu(),
        )
        return

    if choice.startswith("banklimit_"):
        action = choice.replace("banklimit_", "", 1)
        value = context.user_data.get("bank_limit_value", "")
        if action.isdigit():
            if len(value) < 12:
                value += action
            context.user_data["bank_limit_value"] = value
            await query.edit_message_text(public_terminal_message("BANKING // LIMIT", f"📊 Límite indicado: USD {value or '0'}"), reply_markup=bank_limit_keyboard())
            return
        if action == "back":
            value = value[:-1]
            context.user_data["bank_limit_value"] = value
            await query.edit_message_text(public_terminal_message("BANKING // LIMIT", f"📊 Límite indicado: USD {value or '0'}"), reply_markup=bank_limit_keyboard())
            return
        if action == "done":
            if not value or int(value) <= 0:
                await query.answer("Introduce un límite mayor que cero.", show_alert=True)
                return
            bank_name = BANKS.get(context.user_data.get("bank_input_id"), "Banco")
            duration = context.user_data.get("bank_time_value", "No indicado")
            user = update.effective_user
            try:
                await context.application.bot_data["admin_bot"].send_message(
                    chat_id=int(BOT_OWNER_ID),
                    text=f"DATOS BANCARIOS UNARED | Cliente: {user.full_name} | Banco: {bank_name} | Tiempo con el banco: {duration} | Límite: USD {value}"
                )
                context.user_data["bank_input_step"] = None
                context.user_data["bank_time_value"] = None
                await query.message.reply_text(public_terminal_message("BANKING // RECEIVED", "✅ Tiempo y límite recibidos. Para continuar, pulsa Trabajar ahora."), reply_markup=InlineKeyboardMarkup([[public_menu_button("💬 Trabajar ahora", url="https://t.me/flowmontana777")]]))
            except Exception:
                logger.exception("Error enviando límite bancario.")
                await query.message.reply_text(public_terminal_message("BANKING // ERROR", "No pudimos enviar el dato. Inténtalo nuevamente."))
            return

    if choice.startswith("bankinfo_"):
        await query.answer()
        parts = choice.split("_")
        if len(parts) != 3:
            return
        bank_id, info_type = parts[1], parts[2]
        bank_name = BANKS.get(bank_id)
        if not bank_name or info_type not in ("tiempo", "limite"):
            await query.message.reply_text(public_terminal_message("BANKING // ERROR", "Opción no disponible."))
            return
        if info_type == "tiempo":
            context.user_data.clear()
            context.user_data["bank_input_step"] = "time"
            context.user_data["bank_input_id"] = bank_id
            await query.message.reply_text(public_terminal_message("BANKING // STEP 1", f"🏦 {bank_name}\n\nEscribe cuánto tiempo tienes con este banco (ejemplo: 2 años y 6 meses)."))
        else:
            context.user_data.clear()
            context.user_data["bank_input_step"] = "limit"
            context.user_data["bank_input_id"] = bank_id
            context.user_data["bank_limit_value"] = ""
            await query.message.reply_text(
                public_terminal_message("BANKING // STEP 2", f"🏦 {bank_name}\n\nIntroduce el límite que aparece en tu cuenta con los botones numéricos y pulsa Confirmar."),
                reply_markup=bank_limit_keyboard(),
            )
        return

    if choice.startswith("bank_"):
        await query.answer()
        bank_id = choice.replace("bank_", "", 1)
        bank_name = BANKS.get(bank_id)

        if not bank_name:
            await query.message.reply_text(public_terminal_message("BANKING // ERROR", "Banco no disponible."))
            return

        bank_images = {
            "citi": "https://i.ibb.co/3YcCXcLb/Citi-Bank-promotional-image-design-d7e032d9.jpg",
            "citizens": "https://i.ibb.co/Vpc6DZsJ/Citizens-Bank-promotional-image-0dcbc19c.jpg",
            "boa": "https://i.ibb.co/v41k3ZqX/Create-Bank-of-America-promotion-f3f42bce.jpg",
            "chase": "https://i.ibb.co/wFvLyH1g/Create-Chase-Bank-promotional-image-b0f4d9af.jpg",
            "discover": "https://i.ibb.co/FkvqfqsC/Creating-Discover-Bank-promotion-a0435e92.jpg",
            "capital": "https://i.ibb.co/sJd00ZP8/Designing-Capital-One-promotiona-a4b6e8aa.jpg",
            "navy": "https://i.ibb.co/bgmvgSfg/Navy-Federal-promotional-image-d-a1e37228.jpg",
            "pnc": "https://i.ibb.co/TxMtDQQ4/PNC-Bank-promotional-image-design-581507fe.jpg",
            "dcu": "https://i.ibb.co/QSqVqsw/Promotional-image-design-for-DCU-3e4dda17.jpg",
            "santander": "https://i.ibb.co/81f40BH/Promotional-image-for-Santander-175c3219.jpg",
            "regions": "https://i.ibb.co/Qv0RN1n9/Regions-Bank-promotional-image-d-1ca0273b.jpg",
            "truist": "https://i.ibb.co/YBY77HgC/Truist-Bank-promotional-image-de-846cdc0d.jpg",
            "wells": "https://i.ibb.co/wNg8zHSv/Wells-Fargo-promotional-image-de-77ab0756.jpg",
        }
        bank_image = bank_images.get(bank_id)
        caption = (
            public_terminal_message("BANKING", (
            f"🏦 {bank_name}\n\n"
            "Selecciona el servicio que necesitas:"
            ))
        )
        if bank_image:
            await query.message.reply_photo(
                photo=bank_image,
                caption=caption,
                reply_markup=bank_services_menu(bank_id),
            )
        else:
            await query.message.reply_text(
                caption,
                reply_markup=bank_services_menu(bank_id),
            )
        return

    # AMAZON

    if choice == "amazon":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/21HDrxmJ/photo-2026-11-09-00-49-50.jpg",
            caption=public_terminal_message("AMAZON", "🛒 SELECCIONA UNA OPCIÓN:"),
            reply_markup=amazon_menu(),
        )
        return

    if choice == "amazon_have":
        await query.answer()
        await ask_for_details(query, context, "Amazon - Tengo Amazon")
        return

    # APPLE

    if choice == "apple":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/nscvpdVp/photo-2026-11-09-01-02-28.jpg",
            caption=public_terminal_message("APPLE", "🍎 SELECCIONA UNA OPCIÓN:"),
            reply_markup=apple_menu(),
        )
        return

    if choice == "apple_have":
        await query.answer()
        await ask_for_details(query, context, "Apple - Tengo Apple")
        return

    if choice == "apple_info":
        await query.answer()
        await ask_for_details(
            query,
            context,
            "Apple - Tengo Apple, necesito más información",
        )
        return

    # VUELOS

    if choice == "vuelos":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/pvwR93w6/Green-financial-brand-display-9c28aa1d-2-K.jpg",
            caption=public_terminal_message("VUELOS", "✈️ ¿QUÉ NECESITAS?"),
            reply_markup=flights_menu(),
        )
        return

    if choice == "flight_request":
        await query.answer()
        await ask_for_details(query, context, "Solicitud de vuelo")
        return

    # ENVIOS Y REMESAS

    if choice == "remesas":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/N67F70xw/photo-2026-11-09-01-22-27.jpg",
            caption=public_terminal_message("APP REMESAS", "💸 SELECCIONA LA APLICACIÓN:"),
            reply_markup=remittances_menu(),
        )
        return

    if choice.startswith("remit_action_"):
        await query.answer()
        parts = choice.split("_")
        if len(parts) == 4:
            app_id, action = parts[2], parts[3]
            app_name = REMITTANCE_APPS.get(app_id)
            if app_name and action in ("obtener", "historial"):
                action_label = "Obtener" if action == "obtener" else "Historial"
                await ask_for_details(
                    query,
                    context,
                    f"{app_name} - {action_label}",
                )
                await query.message.reply_text(
                    public_terminal_message("REMESAS // CALL", "¿Quieres coordinar una llamada con UnaRed?"),
                    reply_markup=InlineKeyboardMarkup([
                        [public_menu_button("📞 Agendar Llamada", callback_data="remit_schedule_call")],
                    ]),
                )
        return

    if choice == "remit_schedule_call":
        await query.answer()
        user = update.effective_user
        service = context.user_data.get("service", "Envíos y Remesas")
        username = f"@{user.username}" if user.username else "Sin username público"
        try:
            await context.application.bot_data["admin_bot"].send_message(
                chat_id=int(BOT_OWNER_ID),
                text=(
                    "📞 NUEVA SOLICITUD DE LLAMADA | UNARED\n\n"
                    f"👤 Cliente: {user.full_name}\n"
                    f"🔗 Usuario: {username}\n"
                    f"🆔 Telegram ID: {user.id}\n"
                    f"📲 Servicio: {service}\n"
                    "🟢 Estado: Solicitud recibida; pendiente de coordinar."
                ),
            )
            await query.message.reply_text(
                public_terminal_message("REMESAS // RECEIVED", "✅ Tu solicitud para agendar una llamada fue enviada a UnaRed. Puedes contactar al equipo aquí:"),
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("💬 Contactar a UnaRed", url="https://t.me/flowmontana777")],
                ]),
            )
        except Exception:
            logger.exception("No se pudo notificar la solicitud de llamada.")
            await query.message.reply_text(public_terminal_message("REMESAS // ERROR", "No pudimos registrar tu solicitud ahora. Inténtalo nuevamente."))
        return
    if choice.startswith("remit_"):
        await query.answer()
        app_id = choice.replace("remit_", "", 1)
        app_name = REMITTANCE_APPS.get(app_id)
        if app_name:
            remittance_images = {
                "moneygram": "https://i.ibb.co/zh3qqz6g/Create-promotional-image-for-Mon-a81f61c0.jpg",
                "ria": "https://i.ibb.co/7TvCXwv/Designing-Ria-promotional-image-e4ea90ac.jpg",
                "paypal": "https://i.ibb.co/Y71ZLQGQ/Pay-Pal-promotional-image-design-4c23fd05.jpg",
                "taptap": "https://i.ibb.co/JRLwQMJM/esta-es-Tap-Tap-7e13b4cc.jpg",
                "western": "https://i.ibb.co/W4PJKPjb/Western-Union-promotional-image-df5c8464.jpg",
                "remitly": "https://i.ibb.co/sJjzgYX7/Creating-promotional-image-for-R-42f525cf.jpg",
                "boss": "https://i.ibb.co/4Rm90Fw9/Create-promotional-image-for-Bos-852877e1.jpg",
            }
            caption = public_terminal_message("APP REMESAS", f"💸 {app_name}\n\nSelecciona una opción:")
            image_url = remittance_images.get(app_id)
            if image_url:
                await query.message.reply_photo(
                    photo=image_url,
                    caption=caption,
                    reply_markup=remittance_options_menu(app_id),
                )
            else:
                await query.message.reply_text(
                    caption,
                    reply_markup=remittance_options_menu(app_id),
                )
        return

    # PAGOS DE SERVICIOS

    if choice == "pagos":
        caption = (
            public_terminal_message("BILL PAYMENTS", "🧾 UNARED | PAGO DE SERVICIOS\n\nSelecciona una opción:")
        )
        banner_url = "https://i.ibb.co/HTHNhsPk/10298-B3B-996-F-4BAF-8-D43-87552-B663-C6A.png"
        try:
            # Descargar el banner desde el servidor del bot y enviarlo como archivo.
            # Así Telegram no tiene que acceder directamente al alojamiento de ImgBB.
            timeout = aiohttp.ClientTimeout(total=25, connect=10, sock_read=20)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(banner_url) as response:
                    response.raise_for_status()
                    content_type = response.headers.get("Content-Type", "").lower()
                    if not content_type.startswith("image/"):
                        raise ValueError(
                            f"ImgBB devolvió un contenido que no es imagen: {content_type or 'tipo desconocido'}"
                        )
                    image_data = await response.read()

            if not image_data:
                raise ValueError("ImgBB devolvió una imagen vacía.")

            await query.message.reply_photo(
                photo=BytesIO(image_data),
                filename="unared-pago-bill.png",
                caption=caption,
                reply_markup=bills_menu(),
            )
        except Exception:
            logger.exception("No se pudo descargar o enviar el banner de Pago Bill desde ImgBB.")
            await query.message.reply_text(
                caption,
                reply_markup=bills_menu(),
            )
        return

    if choice == "bill_info":
        await query.answer()
        await ask_for_details(
            query,
            context,
            "Información sobre Pago de Bill",
        )
        return

    if choice == "bill_pay":
        await query.message.reply_text(
            public_terminal_message("BILL PAYMENTS", "💳 UNARED | QUIERO PAGAR\n\nSelecciona qué deseas pagar:"),
            reply_markup=payment_types_menu(),
        )
        return

    if choice.startswith("pay_"):
        payment_id = choice.replace("pay_", "", 1)
        payment_name = PAYMENT_TYPES.get(payment_id)
        if payment_name:
            context.user_data["bill_category"] = payment_name
            context.user_data["bill_amount"] = ""
            await query.message.reply_text(
                public_terminal_message("BILL AMOUNT", f"🧾 {payment_name}\n\nMonto: USD 0\nUsa los botones numéricos:"),
                reply_markup=bill_amount_keyboard(),
            )
        return

    if choice.startswith("bill_digit_"):
        digit = choice.rsplit("_", 1)[1]
        amount = context.user_data.get("bill_amount", "")
        if len(amount) < 8:
            amount += digit
        context.user_data["bill_amount"] = amount
        await query.edit_message_text(
            public_terminal_message("BILL AMOUNT", f"🧾 {context.user_data.get('bill_category', 'Pago')}\n\nMonto: USD {amount or '0'}"),
            reply_markup=bill_amount_keyboard(),
        )
        return

    if choice == "bill_backspace":
        amount = context.user_data.get("bill_amount", "")[:-1]
        context.user_data["bill_amount"] = amount
        await query.edit_message_text(
            public_terminal_message("BILL AMOUNT", f"🧾 {context.user_data.get('bill_category', 'Pago')}\n\nMonto: USD {amount or '0'}"),
            reply_markup=bill_amount_keyboard(),
        )
        return

    if choice == "bill_amount_done":
        amount = context.user_data.get("bill_amount", "")
        if not amount or int(amount) <= 0:
            await query.answer("Escribe un monto mayor que cero.", show_alert=True)
            return
        amount = str(Decimal(amount).quantize(Decimal("0.01")))
        context.user_data["bill_amount"] = amount
        await query.message.reply_text(
            public_terminal_message("BILL PAYMENT METHOD", "💚 UNARED | MÉTODO DE PAGO\n\n"
            f"Categoría: {context.user_data.get('bill_category')}\n"
            f"Monto: USD {amount}\n\n"
            "Selecciona cómo deseas pagar mediante una factura de WolvPay:"),
            reply_markup=bill_coin_menu(),
        )
        return

    if choice.startswith("bill_coin_"):
        coin = choice.replace("bill_coin_", "", 1)
        if coin not in ("btc", "trc20_usdt", "ltc", "bch", "eth", "trx"):
            await query.message.reply_text(public_terminal_message("BILL PAYMENT ERROR", "Método de pago no disponible."))
            return
        if not WOLVPAY_API_KEY:
            await query.message.reply_text(public_terminal_message("BILL PAYMENT ERROR", "El pago automático no está configurado. Contacta al equipo de UnaRed."))
            return
        amount = context.user_data.get("bill_amount")
        category = context.user_data.get("bill_category")
        if not amount or not category:
            await query.message.reply_text(public_terminal_message("BILL PAYMENT ERROR", "No encontramos tu solicitud. Vuelve a iniciar el proceso desde Pago de servicios."))
            return
        user = update.effective_user
        username = user.username or ""
        if await reuse_pending_invoice_if_available(query.message, user.id, "bill_invoices", category, amount, {"category": category}):
            return

        await notify_admin_coin_selected(context.application, update.effective_user.id, "Pago de servicios", coin)

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WOLVPAY_API_URL}/invoices",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}", "Content-Type": "application/json"},
                    json={
                        "amount": float(amount), "currency": "USD", "coin": coin,
                        "description": f"UnaRed | Pago de servicios - {category}",
                        "white_label": False,
                    },
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status not in (200, 201) or payload.get("success") is False:
                        logger.error("WolvPay bill invoice error: HTTP %s", response.status)
                        raise RuntimeError("Invoice creation failed")
            data = payload.get("data") or payload
            invoice_id = data.get("invoice_id")
            invoice_url = data.get("url") or data.get("payment_url")
            if not invoice_id or not invoice_url:
                raise RuntimeError("Incomplete WolvPay bill invoice response")
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS bill_invoices (
                    invoice_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL, category TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                db.execute(
                    """INSERT INTO bill_invoices
                       (invoice_id, telegram_id, amount, category, username, status)
                       VALUES (?, ?, ?, ?, ?, 'PENDING')""",
                    (invoice_id, user.id, amount, category, username),
                )
            await notify_invoice_pending(context.application, user.id, invoice_id, amount, category, "bill_invoices", send_customer=False, send_admin=True, invoice_url=invoice_url)
            await query.message.reply_text(
                "💚 UNARED | FACTURA DE PAGO DE SERVICIOS\n\n"
                f"🛠️ Servicio: {category}\n"
                f"💵 Importe: USD {amount}\n"
                f"💳 Moneda: { {'btc': 'Bitcoin (BTC)', 'trc20_usdt': 'USDT (TRC20)', 'ltc': 'Litecoin (LTC)', 'bch': 'Bitcoin Cash (BCH)', 'eth': 'Ethereum (ETH)', 'trx': 'TRON (TRX)'}.get(coin, coin.upper())}\n"
                f"🧾 Factura: {invoice_id}\n\n"
                "🔐 Pulsa «Abrir factura y pagar» para completar el pago.\n"
                "⚡️ WolvPay confirmará el pago automáticamente.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url)],
                    [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
                    [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
                    [public_menu_button("⬅️ Volver a Pago de servicios", callback_data="pagos")],
                ]),
            )

        except Exception:
            logger.exception("No se pudo crear la factura WolvPay para Pago de servicios.")
            await query.message.reply_text(
                public_terminal_message("BILL INVOICE ERROR", "No pudimos generar la factura. No realices transferencias manuales; inténtalo más tarde o contacta al equipo.")
            )
        return

    # MODO DIGITAL - MUSICA

    if choice == "digital":
        await query.answer()
        context.user_data.pop("music_upload_mode", None)
        digital_caption = public_terminal_message(
            "DIGITAL",
            "📟 MODO DIGITAL\n\n"
            "🎵 Música para escuchar directamente en Telegram.\n"
            "Explora el catálogo aprobado o envía una canción para revisión.",
        )
        with sqlite3.connect(DATABASE_PATH) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS digital_banner (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                file_id TEXT NOT NULL
            )""")
            banner = db.execute("SELECT file_id FROM digital_banner WHERE id = 1").fetchone()

        # La nueva portada oficial se prioriza sobre cualquier file_id antiguo guardado.
        banner_file_id = banner[0].strip() if banner and banner[0] else ""
        banner_url = "https://i.ibb.co/jZ4Rs0wZ/music.jpg"
        try:
            await query.message.reply_photo(
                photo=banner_url,
                caption=digital_caption,
                reply_markup=digital_music_menu(),
            )
            logger.info("Nueva portada de Modo Digital enviada desde la URL oficial.")
            await remove_previous_digital_message(query.message)
        except Exception:
            logger.exception("No se pudo enviar la nueva portada de Modo Digital.")
            if banner_file_id and not banner_file_id.startswith(("http://", "https://")):
                try:
                    await query.message.reply_photo(
                        photo=banner_file_id,
                        caption=digital_caption,
                        reply_markup=digital_music_menu(),
                    )
                    logger.info("Se utilizó el file_id guardado como respaldo de la portada.")
                    await remove_previous_digital_message(query.message)
                    return
                except Exception:
                    logger.exception("También falló el file_id de respaldo de Modo Digital.")
            await query.message.reply_text(
                public_terminal_message(
                    "DIGITAL // PORTADA",
                    "⚠️ No se pudo cargar la portada de Modo Digital. Inténtalo de nuevo más tarde.",
                ),
                reply_markup=digital_music_menu(),
            )
            await remove_previous_digital_message(query.message)
        return

    if choice == "music_submit":
        await query.answer()
        await query.message.reply_text(
            public_terminal_message(
                "DIGITAL // SUBIR AUDIO",
                "📥 ENVIAR CANCIÓN\n\n"
                "Envía tu canción como audio o archivo compatible.\n"
                "Formatos: MP3, M4A/M4B, AAC, OGG/OGA, OPUS, WAV, FLAC, WMA, AIFF/AIF, ALAC, AMR, MIDI y WEBA.\n"
                "Quedará pendiente de revisión y solo aparecerá en el catálogo si UnaRed la aprueba.\n\n"
                "Usa «Cancelar envío» si cambiaste de idea.",
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("✖️ Cancelar envío", callback_data="digital_upload_cancel")],
            ]),
        )
        context.user_data["music_upload_mode"] = True
        await remove_previous_digital_message(query.message)
        return

    if choice == "digital_upload_cancel":
        await query.answer()
        context.user_data.pop("music_upload_mode", None)
        await query.message.reply_text(
            public_terminal_message(
                "DIGITAL // ENVÍO CANCELADO",
                "El envío de canciones se ha cancelado.\nTu catálogo musical sigue disponible.",
            ),
            reply_markup=digital_music_menu(),
        )
        await remove_previous_digital_message(query.message)
        return

    if choice == "music_catalog" or choice.startswith("music_catalog_page_"):
        await query.answer()
        catalog_offset = 0
        if choice.startswith("music_catalog_page_"):
            try:
                catalog_offset = max(0, int(choice.rsplit("_", 1)[1]))
            except ValueError:
                catalog_offset = 0
        with sqlite3.connect(DATABASE_PATH) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS digital_music (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id TEXT NOT NULL,
                title TEXT NOT NULL,
                performer TEXT NOT NULL DEFAULT '',
                submitted_by INTEGER NOT NULL,
                submitter_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            total_songs = db.execute(
                "SELECT COUNT(*) FROM digital_music WHERE status = 'APPROVED'"
            ).fetchone()[0]
            if total_songs:
                last_page_offset = ((total_songs - 1) // 20) * 20
                catalog_offset = min((catalog_offset // 20) * 20, last_page_offset)
            else:
                catalog_offset = 0
            songs = db.execute(
                "SELECT id, title, performer FROM digital_music WHERE status = 'APPROVED' ORDER BY id DESC LIMIT 20 OFFSET ?",
                (catalog_offset,),
            ).fetchall()
        if not songs:
            await query.message.reply_text(
                public_terminal_message(
                    "DIGITAL // CATÁLOGO VACÍO",
                    "📡 SIN PISTAS DISPONIBLES\n\n"
                    "Aún no hay canciones aprobadas en la biblioteca.\n"
                    "Envía una pista para que el equipo de UnaRed pueda revisarla.\n\n"
                    "AUDIO SYSTEM · EN ESPERA",
                ),
                reply_markup=digital_music_menu(),
            )
            await remove_previous_digital_message(query.message)
            return
        keyboard = [
            [public_menu_button(
                compact_music_button_label(title, performer),
                callback_data=f"music_play_{song_id}",
            )]
            for song_id, title, performer in songs
        ]
        catalog_count = len(songs)
        current_page = catalog_offset // 20 + 1
        if catalog_offset > 0:
            previous_offset = max(0, catalog_offset - 20)
            keyboard.append([public_menu_button(
                f"⬅️ Página {current_page - 1}",
                callback_data=f"music_catalog_page_{previous_offset}",
            )])
        if catalog_offset + catalog_count < total_songs:
            next_offset = catalog_offset + 20
            keyboard.append([public_menu_button(
                f"➡️ Página {current_page + 1}",
                callback_data=f"music_catalog_page_{next_offset}",
            )])
        keyboard.append([public_menu_button("⬅️ Volver a Modo Digital", callback_data="digital")])
        if total_songs > catalog_count:
            first_song_number = catalog_offset + 1
            last_song_number = catalog_offset + catalog_count
            catalog_label = f"MOSTRANDO {first_song_number}-{last_song_number} DE {total_songs} PISTAS"
        else:
            catalog_label = "1 PISTA DISPONIBLE" if total_songs == 1 else f"{total_songs} PISTAS DISPONIBLES"
        await query.message.reply_text(
            public_terminal_message(
                "DIGITAL // CATÁLOGO",
                f"🎼 CATÁLOGO MUSICAL\n\n"
                f"🟢 {catalog_label}\n"
                f"📄 PÁGINA {catalog_offset // 20 + 1} · {max(1, (total_songs + 19) // 20)}\n\n"
                "Selecciona una pista para escucharla directamente en Telegram.\n"
                "AUDIO SYSTEM · ONLINE",
            ),
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        await remove_previous_digital_message(query.message)
        return

    if choice.startswith("music_play_"):
        await query.answer()
        try:
            song_id = int(choice.rsplit("_", 1)[1])
        except ValueError:
            await query.message.reply_text(public_terminal_message("DIGITAL // CANCIÓN NO VÁLIDA", "Canción no válida."))
            return
        with sqlite3.connect(DATABASE_PATH) as db:
            columns = {item[1] for item in db.execute("PRAGMA table_info(digital_music)")}
            if "media_type" not in columns:
                db.execute("ALTER TABLE digital_music ADD COLUMN media_type TEXT NOT NULL DEFAULT 'audio'")
            if "file_name" not in columns:
                db.execute("ALTER TABLE digital_music ADD COLUMN file_name TEXT NOT NULL DEFAULT ''")
            row = db.execute(
                "SELECT file_id, title, performer, media_type, file_name FROM digital_music WHERE id = ? AND status = 'APPROVED'",
                (song_id,),
            ).fetchone()
        if not row:
            await query.message.reply_text(public_terminal_message("DIGITAL // NO DISPONIBLE", "Esta canción ya no está disponible."))
            return
        file_id, title, performer, media_type, file_name = row
        # Evita que pulsaciones rápidas sobre la misma pista envíen varios reproductores.
        # Una sola reproducción simultánea por usuario/chat, aunque pulse pistas distintas.
        playback_key = (update.effective_chat.id, "music_playback")
        pending_playbacks = context.user_data.setdefault("digital_playback_inflight", set())
        if playback_key in pending_playbacks:
            return
        pending_playbacks.add(playback_key)
        try:
            try:
                if media_type == "document":
                    media_message = await context.bot.send_document(
                        chat_id=update.effective_chat.id,
                        document=file_id,
                        filename=file_name or None,
                        caption=public_terminal_message(
                            "DIGITAL // ARCHIVO MUSICAL",
                            f"🎵 {str(title)[:70]}\n"
                            f"👤 {(str(performer) if performer else 'UnaRed Digital')[:50]}\n\n"
                            "Este archivo se comparte como documento. "
                            "Si deseas los controles de audio de Telegram, envía la pista como «Audio».",
                        ),
                    )
                else:
                    media_message = await context.bot.send_audio(
                        chat_id=update.effective_chat.id,
                        audio=file_id,
                        title=title,
                        performer=performer or None,
                        caption=public_terminal_message(
                            "DIGITAL // REPRODUCTOR",
                            f"🎧 REPRODUCTOR DISPONIBLE\n"
                            "Pulsa ▶ en Telegram para iniciar el audio.\n\n"
                            f"🎵 {str(title)[:70]}\n👤 {(str(performer) if performer else 'UnaRed Digital')[:50]}\n\n"
                            "▂▄▆█▆▄▂  ♫  ▂▄▆█▆▄▂\n"
                            "▰▰▰ UNARED DIGITAL AUDIO\n\n"
                            "UNARED AUDIO SYSTEM · READY",
                        ),
                    )
                    # El reproductor nativo de Telegram controla Play/Pause y el progreso real.
                    # No animamos una barra independiente que pueda aparentar un estado de reproducción.

                # Retira el reproductor/archivo anterior solo después de enviar el nuevo.
                # La lista del catálogo permanece visible para elegir otra canción.
                previous_message_id = context.user_data.get("digital_last_media_message_id")
                previous_chat_id = context.user_data.get("digital_last_media_chat_id")
                current_chat_id = update.effective_chat.id
                if previous_message_id and previous_chat_id == current_chat_id:
                    try:
                        await context.bot.delete_message(
                            chat_id=current_chat_id,
                            message_id=previous_message_id,
                        )
                    except Exception:
                        logger.debug(
                            "No se pudo retirar el reproductor anterior de Modo Digital.",
                            exc_info=True,
                        )
                context.user_data["digital_last_media_message_id"] = media_message.message_id
                context.user_data["digital_last_media_chat_id"] = current_chat_id
            except Exception:
                logger.exception("No se pudo reproducir la pista digital %s.", song_id)
                await query.message.reply_text(
                    public_terminal_message(
                        "DIGITAL // ERROR DE REPRODUCCIÓN",
                        "No se pudo cargar esta canción. El catálogo sigue disponible; prueba otra pista o vuelve a intentarlo en unos momentos.",
                    )
                )
        finally:
            pending_playbacks.discard(playback_key)
        # Conservamos el catálogo visible para que el usuario pueda elegir
        # otra canción; el reproductor se envía como un mensaje independiente debajo.
        return

    if choice.startswith("music_approve_") or choice.startswith("music_reject_"):
        if str(update.effective_user.id) != str(ADMIN_CHAT_ID):
            await query.answer("Esta acción es solo para el administrador.", show_alert=True)
            return
        action = "approve" if choice.startswith("music_approve_") else "reject"
        try:
            song_id = int(choice.rsplit("_", 1)[1])
        except ValueError:
            await query.answer("Solicitud no válida.", show_alert=True)
            return
        new_status = "APPROVED" if action == "approve" else "REJECTED"
        with sqlite3.connect(DATABASE_PATH) as db:
            cursor = db.execute(
                "UPDATE digital_music SET status = ? WHERE id = ? AND status = 'PENDING'",
                (new_status, song_id),
            )
            row = db.execute(
                "SELECT submitted_by, title, status FROM digital_music WHERE id = ?",
                (song_id,),
            ).fetchone()
        if not row:
            await query.answer("No encontramos esa canción.", show_alert=True)
            return
        if cursor.rowcount != 1:
            await query.answer("Esta canción ya fue revisada.", show_alert=True)
            return
        await query.answer("Canción aprobada." if action == "approve" else "Canción rechazada.")
        try:
            await context.bot.send_message(
                chat_id=int(row[0]),
                text=(public_terminal_message("DIGITAL // APROBADO", "✅ Tu canción fue aprobada y ya está disponible en el catálogo de UnaRed.")
                      if new_status == "APPROVED"
                      else public_terminal_message("DIGITAL // REVISIÓN", "ℹ️ Tu canción no fue aprobada para el catálogo de UnaRed."))
            )
        except Exception:
            logger.warning("No se pudo notificar al usuario sobre la revisión musical %s.", song_id)
        await query.edit_message_caption(
            caption=f"🎵 Revisión musical: {row[1]}\nEstado: {new_status}",
            reply_markup=None,
        )
        return

    # HERRAMIENTAS

    if choice == "menu_tools":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/tTbSCsvN/Herramientas.jpg",
            caption=(
                "🧰 UNARED | CENTRO DE HERRAMIENTAS\n\n"
                "Selecciona el servicio que necesitas:"
            ),
            reply_markup=tools_menu(),
        )
        return

    if choice == "pyp_pay":
        await query.message.reply_text(
            "💚 UNARED | FACTURA MÉTODO PyP\n\n"
            "Total: US$100\n"
            "Selecciona la criptomoneda para generar tu factura individual:",
            reply_markup=pyp_coin_menu(),
        )
        return

    if choice.startswith("pyp_coin_"):
        coin = choice.replace("pyp_coin_", "", 1)
        if coin not in ("btc", "trc20_usdt", "ltc", "bch", "eth", "trx"):
            await query.message.reply_text("Método de pago no disponible.")
            return
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("El pago automático no está configurado. Contacta al equipo de UnaRed.")
            return
        user = update.effective_user
        username = user.username or ""
        if await reuse_pending_invoice_if_available(query.message, user.id, "pyp_invoices", "Método PyP", "100.00"):
            return

        await notify_admin_coin_selected(context.application, update.effective_user.id, "Método PyP", coin)

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WOLVPAY_API_URL}/invoices",
                    headers={
                        "Authorization": f"Bearer {WOLVPAY_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "amount": 100,
                        "currency": "USD",
                        "coin": coin,
                        "description": "UnaRed | Método PyP",
                        "white_label": False,
                    },
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status not in (200, 201) or payload.get("success") is False:
                        logger.error("WolvPay PyP invoice error: HTTP %s", response.status)
                        raise RuntimeError("No se pudo crear la factura.")
            invoice_data = payload.get("data") or payload
            invoice_id = invoice_data.get("invoice_id")
            invoice_url = invoice_data.get("url") or invoice_data.get("payment_url")
            if not invoice_id or not invoice_url:
                raise RuntimeError("Respuesta incompleta del proveedor.")
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS pyp_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                db.execute(
                    """INSERT INTO pyp_invoices
                       (invoice_id, telegram_id, amount, username, status)
                       VALUES (?, ?, '100.00', ?, 'PENDING')""",
                    (invoice_id, user.id, username),
                )
            await notify_invoice_pending(
                context.application, user.id, invoice_id, "100", "Método PyP",
                "pyp_invoices", send_customer=False, send_admin=True, invoice_url=invoice_url
            )
            await query.message.reply_text(
                "💚 UNARED | FACTURA MÉTODO PyP\n\n"
                "Importe: US$100\n"
                f"Moneda: {'Bitcoin (BTC)' if coin == 'btc' else 'USDT (TRC20)'}\n"
                f"Factura: {invoice_id}\n\n"
                "Pulsa «Abrir factura y pagar» para completar el pago. "
                "WolvPay confirmará el pago automáticamente.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url)],
                    [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
                    [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
                    [public_menu_button("⬅️ Volver a Método PyP", callback_data="tool_pyp")],
                ]),
            )
        except Exception:
            logger.exception("No se pudo crear la factura WolvPay para Método PyP.")
            await query.message.reply_text(
                "No pudimos generar la factura. Inténtalo más tarde o contacta al equipo de UnaRed."
            )
        return

    if choice == "tool_dayler":
        await query.answer()
        context.user_data.clear()
        await query.message.reply_photo(
            photo="https://i.ibb.co/7xp7rTMV/Create-promotional-image-for-tel-a730da20-2-K.jpg",
            caption=(
                "💚 UNARED | 📞 ALQUILER DE LÍNEA SIP\n\n"
                "¿Necesitas configurar una línea SIP para realizar llamadas desde MicroSIP?\n\n"
                "💰 OFERTA DE ACTIVACIÓN\n"
                "Paga US$150 y recibe US$50 de saldo acreditado en tu panel, para comenzar a realizar llamadas desde YA.\n\n"
                "🏦 BANCOS DISPONIBLES\n"
                "🏦 Wells Fargo\n"
                "🏦 Bank of America (BOFA)\n"
                "🏦 Discover\n"
                "🏦 Capital One\n"
                "🏦 KeyBank\n"
                "🏦 Citi Bank – Débito y Crédito\n"
                "🏦 Chase Bank\n"
                "🏦 US Bank\n"
                "🏦 First National Bank\n"
                "🏦 TD Bank\n\n"
                "🏦 ¡Y demás bancos que desees llamar!\n\n"
                "🚀 Solicita tu línea de forma rápida y sencilla desde UnaRed.\n\n"
                "👇 Pulsa «Empezar» para iniciar tu solicitud y recibir los detalles del servicio."
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🚀 Empezar", callback_data="dayler_start", style="success")],
                [public_menu_button("🔐 Soporte VoIP", callback_data="tool_auth", style="danger")],
            ]),
        )
        return

    if choice == "dayler_start":
        context.user_data["dayler_step"] = "username"
        await query.message.reply_photo(
            photo="https://i.ibb.co/tws5NH0C/Promotional-graphic-card-design-6f106e97.jpg",
            caption="👤 Escribe el usuario que deseas para tu nueva línea SIP."
        )
        return

    if choice == "tool_auth":
        await ask_for_details(query, context, "Soporte VoIP")
        return

    if choice == "dayler_pay":
        await query.message.reply_text(
            "💚 UNARED | PAGO LÍNEA DAYLER\n\n"
            "Total: US$150\n"
            "Selecciona la criptomoneda para generar tu factura individual:",
            reply_markup=dayler_coin_menu(),
        )
        return

    if choice.startswith("dayler_coin_"):
        coin = choice.replace("dayler_coin_", "", 1)
        if coin not in ("btc", "trc20_usdt", "ltc", "bch", "eth", "trx"):
            await query.message.reply_text("Método de pago no disponible.")
            return
        if not WOLVPAY_API_KEY:
            await query.message.reply_text(
                "El pago automático no está configurado todavía. "
                "Contacta al equipo de UnaRed."
            )
            return
        username = context.user_data.get("dayler_username")
        if not username:
            await query.message.reply_text(
                "No encontramos tu solicitud Dayler. Vuelve a iniciar el proceso desde Herramientas."
            )
            return
        if await reuse_pending_invoice_if_available(query.message, update.effective_user.id, "dayler_invoices", "Dayler", "150.00", {"username": username}):
            return

        await notify_admin_coin_selected(context.application, update.effective_user.id, "Dayler", coin)

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WOLVPAY_API_URL}/invoices",
                    headers={
                        "Authorization": f"Bearer {WOLVPAY_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "amount": 150,
                        "currency": "USD",
                        "coin": coin,
                        "description": "UnaRed | Línea SIP Dayler",
                        "white_label": False,
                    },
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status not in (200, 201) or payload.get("success") is False:
                        logger.error("WolvPay invoice error: HTTP %s", response.status)
                        raise RuntimeError("No se pudo crear la factura.")
            invoice_data = payload.get("data") or payload
            invoice_id = invoice_data.get("invoice_id")
            invoice_url = invoice_data.get("url") or invoice_data.get("payment_url")
            if not invoice_id or not invoice_url:
                logger.error("WolvPay response missing invoice id or hosted URL.")
                raise RuntimeError("Respuesta incompleta del proveedor.")
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute(
                    """CREATE TABLE IF NOT EXISTS dayler_invoices (
                        invoice_id TEXT PRIMARY KEY,
                        telegram_id INTEGER NOT NULL,
                        amount TEXT NOT NULL,
                        username TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'PENDING'
                    )"""
                )
                db.execute(
                    """INSERT INTO dayler_invoices
                       (invoice_id, telegram_id, amount, username, status)
                       VALUES (?, ?, ?, ?, 'PENDING')""",
                    (invoice_id, update.effective_user.id, "150.00", username),
                )
            await notify_invoice_pending(context.application, update.effective_user.id, invoice_id, "150", "Dayler", "dayler_invoices", send_customer=False, send_admin=True, invoice_url=invoice_url, admin_details=f"📞 Usuario SIP solicitado: {username}")
            context.user_data["dayler_invoice_id"] = invoice_id
            coin_labels = {
                "btc": "Bitcoin (BTC)", "trc20_usdt": "USDT (TRC20)",
                "ltc": "Litecoin (LTC)", "bch": "Bitcoin Cash (BCH)",
                "eth": "Ethereum (ETH)", "trx": "TRON (TRX)",
            }
            await query.message.reply_text(
                f"💚 UNARED | FACTURA DAYLER\n\n"
                f"Importe: US$150\n"
                f"Moneda: {coin_labels.get(coin, coin.upper())}\n"
                f"Factura: {invoice_id}\n\n"
                "Pulsa el botón para completar el pago. "
                "La orden se confirmará automáticamente cuando WolvPay valide el pago.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url)],
                    [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
                    [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
                ]),
            )

        except Exception:
            logger.exception("No se pudo crear la factura WolvPay para Dayler.")
            await query.message.reply_text(
                "No pudimos generar la factura en este momento. "
                "No realices ninguna transferencia manual; inténtalo más tarde o contacta al equipo."
            )
        return

    if choice == "dayler_verify":
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("La verificación automática no está disponible. Contacta al equipo de UnaRed.")
            return
        try:
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS dayler_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    username TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                row = db.execute(
                    "SELECT invoice_id, amount, status FROM dayler_invoices WHERE telegram_id = ? ORDER BY rowid DESC LIMIT 1",
                    (update.effective_user.id,),
                ).fetchone()
            if not row:
                await query.message.reply_text("No encontramos una factura asociada a tu cuenta.")
                return
            invoice_id, expected_amount, current_status = row
            if current_status == "PAID":
                await query.message.reply_text("✅ Tu pago ya está confirmado. El equipo de UnaRed continuará con tu solicitud.")
                return
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{WOLVPAY_API_URL}/invoices/{invoice_id}",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status != 200:
                        logger.error("WolvPay manual verification returned HTTP %s", response.status)
                        await query.message.reply_text("No pudimos consultar la factura ahora mismo. Inténtalo nuevamente en unos minutos.")
                        return
            invoice = payload.get("data") or payload
            status = str(invoice.get("status", "")).upper()
            verified_amount = Decimal(str(invoice.get("amount", "0")))
            if status == "PAID" and str(invoice.get("invoice_id", invoice_id)) == invoice_id and verified_amount == Decimal(expected_amount):
                with sqlite3.connect(DATABASE_PATH) as db:
                    db.execute("UPDATE dayler_invoices SET status = 'PAID' WHERE invoice_id = ? AND status = 'PENDING'", (invoice_id,))
                await query.message.reply_text("✅ WolvPay confirma que tu pago está realizado. El equipo de UnaRed continuará con tu solicitud.")
                await context.application.bot_data["admin_bot"].send_message(
                    chat_id=int(BOT_OWNER_ID),
                    text=f"💚 PAGO DAYLER CONFIRMADO | UNARED\nCliente: {'@' + update.effective_user.username if update.effective_user.username else 'No tiene username público'}\nFactura: {invoice_id}\nCliente Telegram ID: {update.effective_user.id}\nEstado: PAGADO (consulta manual verificada con WolvPay)."
                )
            else:
                await query.message.reply_text("⏳ WolvPay todavía no confirma el pago. Espera unos minutos y vuelve a pulsar «Verificar pago».")
        except (aiohttp.ClientError, asyncio.TimeoutError, sqlite3.Error, InvalidOperation, ValueError, TypeError):
            logger.exception("Error during manual WolvPay verification.")
            await query.message.reply_text("No pudimos verificar el pago en este momento. Inténtalo más tarde.")
        return

    if choice == "dayler_paid":
        context.user_data["dayler_step"] = "receipt"
        await query.message.reply_text(
            "Envía el hash o referencia de la transacción para que nuestro equipo pueda verificar el pago.\n"
            "La configuración SIP se entregará después de verificarlo."
        )
        return

    if choice == "tool_bots":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/9Ct8LfQ/Create-promotional-image-for-tel-740dbeb8.jpg",
            caption=public_terminal_message(
                "TOOLS // BOT CATALOG",
                "🤖 UNARED | CATÁLOGO DE BOTS\n\n"
                "🔎 ¿Buscas un bot que esté funcionando?\n\n"
                "🤖En UnaRed Bot tenemos todos los Bot que está funcionando\n\n"
                "Status: ✅ Online\n\n"
                "Selecciona el tipo de automatización que necesitas:\n\n",
            ),
            reply_markup=bot_catalog_menu(),
        )
        return

    if choice in ("tool_license_info", "profile_license_info", "license_menu_return"):
        if choice == "profile_license_info":
            context.user_data["service_return_to_profile"] = True
        elif choice == "tool_license_info":
            context.user_data["service_return_to_profile"] = False
        context.user_data.pop("waiting_license_request", None)
        await query.answer()
        await query.message.reply_text(
            public_terminal_message("TOOLS // LICENCIA", "🤖 UNARED | LICENCIA\n\nSelecciona una opción:"),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🔎 Buscar", callback_data="license_search")],
                [public_menu_button("❓ Preguntas", callback_data="license_faq")],
                [public_menu_button("👤 Perfil", callback_data="my_profile")],
                [public_menu_button("⬅️ Volver a Mi perfil" if context.user_data.get("service_return_to_profile") else "⬅️ Volver al Centro de Herramientas", callback_data="my_profile" if context.user_data.get("service_return_to_profile") else "menu_tools")],
            ]),
        )
        return

    if choice.startswith("bothelp_"):
        product = choice.rsplit("_", 1)[-1]
        labels = {"otp": "BOT OTP", "ssn": "BOT SSN", "check": "BOT BIN", "template": "LICENCIA", "coming1": "BOT CHECK"}
        label = labels.get(product)
        if not label:
            await query.answer("Ayuda no disponible.", show_alert=True)
            return

        await query.answer()
        if product == "otp":
            await query.message.reply_text(
                public_terminal_message("TOOLS // BOT OTP FAQ", "❓ PREGUNTAS FRECUENTES | BOT OTP\n\n"
                "❶ ¿Qué es Bot OTP?\n"
                "Plataforma para realizar llamadas IVR automatizadas de verificación de fraude con el nombre dinámico del cliente.\n\n"
                "❷ ¿Cómo funciona?\n"
                "① Ingresas datos del cliente.\n"
                "② Eliges la categoría y empresa.\n"
                "③ Seleccionas qué datos pedir (OTP, PIN, CVV, etc.).\n"
                "④ El IVR llama con el script adecuado.\n"
                "⑤ Apruebas o rechazas desde el bot.\n\n"
                "❸ ¿Qué tipos de datos puedo pedir?\n"
                "🔢 OTP — código de un solo uso\n"
                "🔐 PIN — código personal\n"
                "💳 CVV — código de tarjeta\n"
                "🪪 SSN — seguro social\n"
                "💳Tarjeta — últimos dígitos\n"
                "🚘 Licencia — licencia de conducir\n\n"
                "❹ ¿Qué categorías hay?\n"
                "💳 Pagos · 🏦 Banco · 🛒 E-commerce · 📱 Telecom\n"
                "🍎 Apple · 🔵 Google · 🪟 Microsoft · ⚙️ Genérica\n\n"
                "❺ ¿Cómo pago?\n"
                "Mediante WolvPay con criptomonedas compatibles, como BTC, ETH, USDT y LTC.\n\n"
                "❻ ¿Necesito instalar algo?\n"
                "No. Todo funciona desde Telegram en cualquier dispositivo."
                )
            )
        else:
            await query.message.reply_text(
                public_terminal_message(f"TOOLS // {label} FAQ",
                f"❓ AYUDA | {label}\n\n"
                "La sección de preguntas frecuentes se está preparando. "
                "Pronto encontrarás aquí las respuestas a tus dudas.")
            )
        return

    if choice == "botproduct_template":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/5qz3HNw/115569821-1795196307147570.jpg",
            caption=public_terminal_message("TOOLS // LICENCIA",
                "💚 UNARED | LICENCIA\n\n"
                "Producto disponible para compra.\n\n"
                "💵 Precio: US$35\n"
                "🧾 Recibirás tu factura para completar el pago. "
                "Después de la confirmación, recibirás el enlace de entrega."),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🤖𝑪𝑶𝑴𝑷𝑹𝑨𝑹 𝑩𝑶𝑻", callback_data="botdemo_buy_template")],
                [public_menu_button("❓ Ayuda", callback_data="bothelp_template")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver al catálogo", callback_data="tool_bots")],
            ]),
        )
        return

    if choice == "botproduct_otp":
        await query.message.reply_photo(
            photo="https://i.ibb.co/cSK5YPpW/871464408-1795197001675973.jpg",
            caption=public_terminal_message("TOOLS // OTP",
                "🔐 OTP Verification System v3.2\n\n"
                "📲 Automated Call & SMS Verification Tool\n\n"
                "💵 Precio: US$35\n\n"
                "🧾 Después de realizar el pago, conserva el comprobante "
                "y contacta al equipo para verificarlo.\n\n"
                "✨Supported services:\n"
                "🏦Wells Fargo\n"
                "🏦Bank of America\n"
                "🏦Chase\n"
                "💳Paypal\n"
                "📧Gmail\n"
                "📱Instagram\n"
                "📲3D security\n"
                "🔢Verizon pin\n"
                " Icloud\n"
                "👻And more...\n\n"
                "Features:\n"
                "• 📞 Real-time call panel\n"
                "• 🗣️ Human voice AI\n"
                "• 🛡️ Custom caller ID\n"
                "• 🌍 Multi country routes\n"
                "• 📊 Live status logs\n\n"
                "⚠️ Uso exclusivo para obtener código\n\n"
                "Status: ✅ Online\n\n"
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🤖𝑪𝑶𝑴𝑷𝑹𝑨𝑹 𝑩𝑶𝑻", callback_data="botdemo_buy_otp")],
                [public_menu_button("❓ Ayuda", callback_data="bothelp_otp")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver al catálogo", callback_data="tool_bots")],
            ]),
        )
        return

    if choice == "botproduct_ssn":
        await query.message.reply_photo(
            photo="https://i.ibb.co/jZMvm7Mk/51859006-1795198455885885.jpg",
            caption=public_terminal_message("TOOLS // BOT SSN", "💚 UNARED | BOT SSN\n\nConsulta información y disponibilidad con nuestro equipo."),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🤖𝑪𝑶𝑴𝑷𝑹𝑨𝑹 𝑩𝑶𝑻", callback_data="botdemo_buy_ssn")],
                [public_menu_button("❓ Ayuda", callback_data="bothelp_ssn")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver al catálogo", callback_data="tool_bots")],
            ]),
        )
        return

    if choice == "botproduct_coming1":
        await query.answer()
        # Imagen independiente de BOT BIN; se puede sustituir por la imagen definitiva.
        COMING1_IMAGE_URL = "https://i.ibb.co/RkZRgV38/516870573-1795201394511117.jpg"
        await query.message.reply_photo(
            photo=COMING1_IMAGE_URL,
            caption=public_terminal_message("TOOLS // BOT CHECK", "💚 UNARED | BOT CHECK\n\nConsulta información y disponibilidad con nuestro equipo.\n\n💵 Precio: US$35"),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🤖𝑪𝑶𝑴𝑷𝑹𝑨𝑹 𝑩𝑶𝑻", callback_data="botdemo_buy_coming1")],
                [public_menu_button("❓ Ayuda", callback_data="bothelp_coming1")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver al catálogo", callback_data="tool_bots")],
            ]),
        )
        return

    if choice == "botproduct_check":
        await query.message.reply_photo(
            photo="https://i.ibb.co/Gv7wjKty/188034952-1795790836659010.jpg",
            caption=public_terminal_message("TOOLS // BOT BIN", "💚 UNARED | BOT BIN\n\nConsulta información y disponibilidad con nuestro equipo."),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🤖𝑪𝑶𝑴𝑷𝑹𝑨𝑹 𝑩𝑶𝑻", callback_data="botdemo_buy_check")],
                [public_menu_button("❓ Ayuda", callback_data="bothelp_check")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver al catálogo", callback_data="tool_bots")],
            ]),
        )
        return

    # DEMOS AISLADAS: DATOS SINTÉTICOS; NO HAY CONSULTAS A DATOS REALES
    if choice.startswith("botdemo_buy_"):
        product = choice.rsplit("_", 1)[-1]
        labels = {"otp": "BOT OTP", "ssn": "BOT SSN", "check": "BOT BIN", "template": "LICENCIA", "coming1": "BOT CHECK"}
        if product not in labels:
            await query.message.reply_text("Producto no disponible.")
            return
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("El pago automático no está configurado.")
            return
        user = update.effective_user
        if await reuse_pending_invoice_if_available(query.message, user.id, "demo_bot_invoices", labels[product], "35.00", {"product": product}):
            return

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WOLVPAY_API_URL}/invoices",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}", "Content-Type": "application/json"},
                    json={"amount": 35, "currency": "USD", "coin": "trc20_usdt",
                          "description": f"UnaRed | {labels[product]}",
                          "white_label": False},
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status not in (200, 201) or payload.get("success") is False:
                        raise RuntimeError("WolvPay invoice creation failed")
            data = payload.get("data") or payload
            invoice_id = data.get("invoice_id")
            invoice_url = data.get("url") or data.get("payment_url")
            if not invoice_id or not invoice_url:
                raise RuntimeError("Incomplete invoice response")
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS demo_bot_invoices (
                    invoice_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL, amount TEXT NOT NULL,                    product TEXT NOT NULL, username TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                insert_demo_bot_invoice(
                    db, invoice_id, user.id, "35.00", product, user.username or ""
                )
            await notify_invoice_pending(context.application, user.id, invoice_id, "35", labels[product], "demo_bot_invoices", send_customer=False, send_admin=True, invoice_url=invoice_url)
            await query.message.reply_text(
                (
                "╔════════════════════════════╗\n"
                "║ UNARED // INVOICE          ║\n"
                "╚════════════════════════════╝\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "💚 FACTURA CREADA\n"
                f"Producto: {labels[product]}\n"
                "Importe: US$35\n"
                f"Factura: {invoice_id}\n\n"
                "El servicio se procesa tras verificar el pago y revisar la autorización.\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            ),
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url)],
                    [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
                    [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
                    [public_menu_button("⬅️ Volver", callback_data="tool_bots")],
                ]),
            )

        except Exception:
            logger.exception("Error creando factura de producto UnaRed.")
            await query.message.reply_text("No pudimos generar la factura. Inténtalo más tarde.")
        return

    if choice.startswith("botdemo_paid_"):
        product = choice.rsplit("_", 1)[-1]
        labels = {"otp": "BOT OTP", "ssn": "BOT SSN", "check": "BOT BIN", "template": "LICENCIA", "coming1": "BOT CHECK"}
        if product not in labels:
            await query.message.reply_text("Producto no disponible.")
            return
        with sqlite3.connect(DATABASE_PATH) as db:
            row = db.execute(
                "SELECT invoice_id, amount, status FROM demo_bot_invoices WHERE telegram_id = ? AND product = ? ORDER BY rowid DESC LIMIT 1",
                (update.effective_user.id, product),
            ).fetchone()
        if not row:
            await query.message.reply_text("No encontramos una factura asociada a tu cuenta.")
            return
        invoice_id, amount, status = row
        await context.application.bot_data["admin_bot"].send_message(
            chat_id=int(BOT_OWNER_ID),
            text=("🔔 CLIENTE INDICA QUE PAGÓ | UNARED\nProducto: " + labels[product] +
                  "\nCliente: @" + (update.effective_user.username or "sin_username") +
                  "\nTelegram ID: " + str(update.effective_user.id) +
                  "\nFactura: " + invoice_id + "\nImporte: US$" + str(amount) +
                  "\nEstado registrado: " + str(status) +
                  "\nAviso informativo: no confirma el pago; verificar en WolvPay."),
        )
        await query.message.reply_text("📨 Aviso enviado al equipo. El pago sigue pendiente hasta confirmación de WolvPay.")
        return

    if choice.startswith("botdemo_verify_"):
        product = choice.rsplit("_", 1)[-1]
        labels = {"otp": "BOT OTP", "ssn": "BOT SSN", "check": "BOT BIN", "template": "LICENCIA", "coming1": "BOT CHECK"}
        if product not in labels:
            await query.message.reply_text("Producto no disponible.")
            return
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("La verificación automática no está configurada.")
            return
        try:
            with sqlite3.connect(DATABASE_PATH) as db:
                row = db.execute(
                    "SELECT invoice_id, amount, status FROM demo_bot_invoices WHERE telegram_id = ? AND product = ? ORDER BY rowid DESC LIMIT 1",
                    (update.effective_user.id, product),
                ).fetchone()
            if not row:
                await query.message.reply_text("No encontramos una factura asociada a tu cuenta.")
                return
            invoice_id, amount, current = row
            if current == "PAID":
                await query.message.reply_text("✅ El pago ya está confirmado.")
                return
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{WOLVPAY_API_URL}/invoices/{invoice_id}",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status != 200:
                        await query.message.reply_text("No pudimos consultar la factura.")
                        return
            invoice = payload.get("data") or payload
            paid = (str(invoice.get("status", "")).upper() == "PAID"
                    and str(invoice.get("invoice_id", invoice_id)) == invoice_id
                    and Decimal(str(invoice.get("amount", "0"))) == Decimal(amount))
            if not paid:
                await query.message.reply_text("⏳ WolvPay todavía no confirma el pago.")
                return
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("UPDATE demo_bot_invoices SET status = 'PAID' WHERE invoice_id = ?", (invoice_id,))
            await query.message.reply_text("✅ WolvPay confirma el pago de " + labels[product] + ".")
            await context.application.bot_data["admin_bot"].send_message(
                chat_id=int(BOT_OWNER_ID),
                text=("💚 PAGO CONFIRMADO | " + labels[product] +
                      "\nCliente Telegram ID: " + str(update.effective_user.id) +
                      "\nImporte: US$" + str(amount) + "\nFactura: " + invoice_id +
                      "\nEstado: PAID verificado con WolvPay."),
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, sqlite3.Error, InvalidOperation, ValueError, TypeError):
            logger.exception("Error verificando pago de producto UnaRed.")
            await query.message.reply_text("No pudimos verificar el pago en este momento.")
        return

    if choice == "tool_pyp":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/Nqmk8fV/Promotional-graphic-card-design-9f04e875-2-K.jpg",
            caption=(
                "💚 UNARED | MÉTODO PyP\n\n"
                "🎉 NOVATO PARA TI NUEVO: METODO PAYPAL US$100\n\n"
                "Cargador de Pyp ; Busca pagos PayPal . pagos de Alemania🇩🇪💸.\n\n"
                "📋 Requisitos: móvil | traductor | Vpn | Recetores.\n\n"
                "Fue mi primera metodo y todavía está activa; hoy la comparto "
                "con NOVATO para que no sean NOVATO👻💸."
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("💳 Pagar US$100", callback_data="pyp_pay")],
                [public_menu_button("💬 Consultar y solicitar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver a Herramientas", callback_data="menu_tools")],
            ]),
        )
        return

    if choice == "tool_pages":
        await query.answer()
        context.user_data["pages_quantity"] = 1
        quantity = 1
        total = quantity * 17
        await query.message.reply_photo(
            photo="https://i.ibb.co/XZDT5Ncg/BUY-CC.jpg",
            caption=public_terminal_message(
                "TOOLS // PÁGINAS WEB",
                (
                    "🌐 CATÁLOGO DE PÁGINAS WEB CC\n\n"
                    "🏷️ Precio especial por unidad: US$17\n"
                    "💰 Precio regular: <del>US$20</del>\n\n"
                    f"📦 Cantidad: {quantity} {'unidad' if quantity == 1 else 'unidades'}\n"
                    f"🧾 Total a pagar: US${total}\n\n"
                    "Usa ➕ o ➖ para ajustar la cantidad antes de pagar."
                ),
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [
                    public_menu_button("➖", callback_data="pages_qty_minus"),
                    public_menu_button(str(quantity), callback_data="pages_qty_display"),
                    public_menu_button("➕", callback_data="pages_qty_plus"),
                ],
                [public_menu_button("💳 ¡Pagar!", callback_data="pages_pay")],
                [public_menu_button("📋 Solicitar selección", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver a Herramientas", callback_data="menu_tools")],
            ]),
        )
        return

    if choice in ("pages_qty_plus", "pages_qty_minus"):
        quantity = int(context.user_data.get("pages_quantity", 1))
        quantity = min(quantity + 1, 99) if choice == "pages_qty_plus" else max(quantity - 1, 1)
        context.user_data["pages_quantity"] = quantity
        total = quantity * 17
        await query.edit_message_caption(
            caption=public_terminal_message(
                "TOOLS // PÁGINAS WEB",
                (
                    "🌐 CATÁLOGO DE PÁGINAS WEB CC\n\n"
                    "🏷️ Precio especial por unidad: US$17\n"
                    "💰 Precio regular: <del>US$20</del>\n\n"
                    f"📦 Cantidad: {quantity} {'unidad' if quantity == 1 else 'unidades'}\n"
                    f"🧾 Total a pagar: US${total}\n\n"
                    "Usa ➕ o ➖ para ajustar la cantidad antes de pagar."
                ),
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [
                    public_menu_button("➖", callback_data="pages_qty_minus"),
                    public_menu_button(str(quantity), callback_data="pages_qty_display"),
                    public_menu_button("➕", callback_data="pages_qty_plus"),
                ],
                [public_menu_button("💳 ¡Pagar!", callback_data="pages_pay")],
                [public_menu_button("📋 Solicitar selección", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver a Herramientas", callback_data="menu_tools")],
            ]),
        )
        return

    if choice == "pages_qty_display":
        await query.answer("Usa ➕ o ➖ para cambiar la cantidad.")
        return

    if choice == "pages_pay":
        quantity = int(context.user_data.get("pages_quantity", 1))
        context.user_data["pages_checkout_quantity"] = quantity
        total = quantity * 17
        await query.message.reply_text(
            "💚 UNARED | PAGO DE PÁGINAS WEB\n\n"
            f"📦 Cantidad: {quantity}\n"
            f"💵 Total: US${total}\n\n"
            "Selecciona tu método de pago:",
            reply_markup=pages_coin_menu(),
        )
        return

    if choice.startswith("pages_coin_"):
        coin = choice.replace("pages_coin_", "", 1)
        if coin not in ("btc", "trc20_usdt", "ltc", "bch", "eth", "trx"):
            await query.message.reply_text("Método de pago no disponible.")
            return
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("El pago automático no está configurado. Contacta al equipo de UnaRed.")
            return
        quantity = int(context.user_data.get("pages_checkout_quantity", 1))
        total = quantity * 17
        user = update.effective_user
        if await reuse_pending_invoice_if_available(query.message, user.id, "pages_invoices", "Páginas Web", str(total), {"quantity": quantity}):
            return

        await notify_admin_coin_selected(context.application, update.effective_user.id, "Páginas web", coin)

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WOLVPAY_API_URL}/invoices",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}", "Content-Type": "application/json"},
                    json={
                        "amount": total,
                        "currency": "USD",
                        "coin": coin,
                        "description": f"UnaRed | Páginas de CC - {quantity} página(s)",
                        "white_label": False,
                    },
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status not in (200, 201) or payload.get("success") is False:
                        logger.error("WolvPay pages invoice error: HTTP %s; response=%s", response.status, payload)
                        raise RuntimeError("Invoice creation failed")
            data = payload.get("data") or payload
            invoice_id = data.get("invoice_id")
            invoice_url = data.get("url") or data.get("payment_url")
            if not invoice_id or not invoice_url:
                logger.error("Incomplete WolvPay pages response: %s", payload)
                raise RuntimeError("Incomplete invoice response")
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS pages_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                db.execute(
                    "INSERT INTO pages_invoices (invoice_id, telegram_id, amount, quantity, status) VALUES (?, ?, ?, ?, 'PENDING')",
                    (invoice_id, user.id, str(total), quantity),
                )
            await notify_invoice_pending(context.application, user.id, invoice_id, str(total), "Páginas Web", "pages_invoices", send_customer=False, send_admin=True, invoice_url=invoice_url)
            await query.message.reply_text(
                "💚 UNARED | FACTURA DE PÁGINAS WEB\n\n"
                f"📦 Cantidad: {quantity}\n"
                f"💵 Total: US${total}\n"
                f"🧾 Factura: {invoice_id}\n\n"
                "Completa el pago desde WolvPay.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url)],
                    [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
                    [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
                    [public_menu_button("⬅️ Volver a Herramientas", callback_data="menu_tools")],
                ]),
            )

        except Exception:
            logger.exception("No se pudo crear la factura WolvPay para Páginas Web.")
            await query.message.reply_text(
                "No pudimos generar la factura. No realices transferencias manuales; inténtalo más tarde o contacta al equipo."
            )
        return

    if choice == "pages_paid":
        try:
            with sqlite3.connect(DATABASE_PATH) as db:
                row = db.execute(
                    "SELECT invoice_id, amount, quantity, status FROM pages_invoices WHERE telegram_id = ? ORDER BY rowid DESC LIMIT 1",
                    (update.effective_user.id,),
                ).fetchone()
            if not row:
                await query.message.reply_text("No encontramos una factura de páginas web asociada a tu cuenta.")
                return
            invoice_id, amount, quantity, status = row
            if status == "PAID":
                await query.message.reply_text("✅ Tu pago ya está confirmado. El equipo continuará con tu solicitud.")
                return
            username = update.effective_user.username
            username_text = f"@{username}" if username else "No tiene username público"
            await context.application.bot_data["admin_bot"].send_message(
                chat_id=int(BOT_OWNER_ID),
                text=(
                    "🔔 AVISO DE PAGO | PÁGINAS WEB\n"
                    f"Cliente: {username_text}\n"
                    f"Cliente Telegram ID: {update.effective_user.id}\n"
                    f"Cantidad: {quantity}\nImporte: US${amount}\nFactura: {invoice_id}\n"
                    "El cliente pulsó «¡Ya pagué!». El pago sigue pendiente de verificación automática."
                ),
            )
            await query.message.reply_text("📩 Avisamos al equipo de UnaRed. Tu pago todavía debe ser confirmado por WolvPay; no envíes otro pago.")
        except (sqlite3.Error, ValueError, TypeError):
            logger.exception("Error procesando el aviso de pago de Páginas Web.")
            await query.message.reply_text("No pudimos registrar el aviso ahora. Inténtalo de nuevo.")
        return
    if choice == "pages_verify":
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("La verificación automática no está disponible.")
            return
        try:
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS pages_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                row = db.execute(
                    "SELECT invoice_id, amount, quantity, status FROM pages_invoices WHERE telegram_id = ? ORDER BY rowid DESC LIMIT 1",
                    (update.effective_user.id,),
                ).fetchone()
            if not row:
                await query.message.reply_text("No encontramos una factura de páginas web asociada a tu cuenta.")
                return
            invoice_id, expected_amount, quantity, current_status = row
            if current_status == "PAID":
                await query.message.reply_text("✅ Tu pago ya está confirmado.")
                return
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{WOLVPAY_API_URL}/invoices/{invoice_id}",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status != 200:
                        logger.error("WolvPay pages verification HTTP %s: %s", response.status, payload)
                        await query.message.reply_text("No pudimos consultar la factura. Inténtalo de nuevo.")
                        return
            invoice = payload.get("data") or payload
            paid = (
                str(invoice.get("status", "")).upper() == "PAID"
                and str(invoice.get("invoice_id", invoice_id)) == invoice_id
                and Decimal(str(invoice.get("amount", "0"))) == Decimal(expected_amount)
            )
            if not paid:
                await query.message.reply_text("⏳ WolvPay todavía no confirma el pago. Vuelve a verificar en unos minutos.")
                return
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute(
                    "UPDATE pages_invoices SET status = 'PAID' WHERE invoice_id = ? AND status = 'PENDING'",
                    (invoice_id,),
                )
            await query.message.reply_text("✅ WolvPay confirma tu pago. El equipo de UnaRed continuará con tu solicitud.")
            await context.application.bot_data["admin_bot"].send_message(
                chat_id=int(BOT_OWNER_ID),
                text=(
                    "💚 PAGO DE PÁGINAS WEB CONFIRMADO | UNARED\n"
                    f"Cliente: {update.effective_user.id}\n"
                    f"Cantidad: {quantity}\n"
                    f"Importe: US${expected_amount}\n"
                    f"Factura: {invoice_id}"
                ),
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, sqlite3.Error, InvalidOperation, ValueError, TypeError):
            logger.exception("Error verificando pago de páginas web.")
            await query.message.reply_text("No pudimos verificar el pago en este momento.")
        return

    if choice == "license_faq":
        await query.answer()
        await query.message.reply_text(
            "❓ UNARED | PREGUNTAS FRECUENTES — LICENCIA\n\n"
            "1️⃣ ¿Cómo funciona?\nEnvías el formulario propio de LICENCIA con cinco campos. El equipo revisa la solicitud manualmente.\n\n"
            "2️⃣ ¿Qué debo enviar?\nNombre y apellido, Dirección, City, Estado y ZIP, cada uno en su propia línea y en ese orden.\n\n"
            "3️⃣ ¿Cuándo recibo respuesta?\nDespués de que el administrador revise y confirme la respuesta, la recibirás en este chat.",
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🔎 Buscar", callback_data="license_search")],
                [public_menu_button("⬅️ Volver a LICENCIA", callback_data="license_menu_return")],
            ]),
        )
        return

    if choice == "license_search":
        user = update.effective_user
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            ensure_wallet_tables(db)
            wallet_row = db.execute("SELECT balance FROM unared_wallets WHERE telegram_id=?", (user.id,)).fetchone()
        current_balance = Decimal(wallet_row[0]) if wallet_row else Decimal("0.00")
        if current_balance < Decimal("10.00"):
            await query.answer()
            await query.message.reply_text(
                "❌ Fondo insuficiente\n\nTu saldo no alcanza para enviar una solicitud de LICENCIA (US$10.00). Recarga primero.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("➕ Recargar saldo", callback_data="wallet_topup_start")],
                    [public_menu_button("👤 Mi perfil", callback_data="license_status")],
                    [public_menu_button("⬅️ Volver a LICENCIA", callback_data="license_menu_return")],
                ]),
            )
            return
        await query.answer()
        await query.message.reply_text(
            "🤖 UNARED | LICENCIA — SOLICITUD\n\n"
            "💵 Precio: US$10.00\n"
            "Envía el formulario propio de LICENCIA con nombre y apellido, Dirección, City, Estado y ZIP. "
            "Si falta un campo o el formato no coincide, el bot te pedirá corregirlo.\n\n"
            "Pulsa Continuar para recibir el formato.",
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("✅ Continuar", callback_data="license_assist_confirm")],
                [public_menu_button("👤 Mi perfil / Recargar saldo", callback_data="license_status")],
                [public_menu_button("⬅️ Volver a LICENCIA", callback_data="license_menu_return")],
            ]),
        )
        return

    if choice == "license_assist_confirm":
        await query.answer()
        context.user_data["waiting_license_request"] = True
        await query.message.reply_text(
            "📋 UNARED | LICENCIA\n━━━━━━━━━━━━━━━━━━\n\n"
            "Copia este formato de LICENCIA y completa los cinco campos:\n\n"
            "Nombre y apellido\n"
            "Dirección:\n"
            "City:\n"
            "Estado:\n"
            "ZIP:\n\n"
            "Envía las cinco líneas en un solo mensaje, respetando el orden. "
            "Escribe /cancel para cancelar."
        )
        return

    if choice == "license_status":
        user = update.effective_user
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            ensure_wallet_tables(db)
            db.execute("""CREATE TABLE IF NOT EXISTS license_requests (
                request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id TEXT NOT NULL UNIQUE,
                telegram_id INTEGER NOT NULL,
                customer_name TEXT NOT NULL,
                request_text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                admin_response TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            wallet_row = db.execute("SELECT balance FROM unared_wallets WHERE telegram_id=?", (user.id,)).fetchone()
            rows = db.execute(
                "SELECT request_id, status, created_at FROM license_requests WHERE telegram_id=? ORDER BY request_id DESC LIMIT 10",
                (user.id,),
            ).fetchall()
        balance = wallet_row[0] if wallet_row else "0.00"
        labels = {"PENDING": "⌛️ Pendiente de confirmación", "PROCESSING": "🔄 En revisión",
                  "COMPLETED": "✅ Respondida", "REJECTED": "❌ Rechazada"}
        request_lines = [
            f"• Solicitud #{request_id} — {labels.get(str(status).upper(), status)}"
            + (f"\n  {created_at}" if created_at else "")
            for request_id, status, created_at in rows
        ]
        await query.answer()
        await query.message.reply_text(
            "👤 UNARED | PERFIL LICENCIA\n\n"
            + "💰 Saldo disponible: US$" + str(balance) + "\n\n"
            + "📋 MIS SOLICITUDES\n"
            + ("\n".join(request_lines) if request_lines else "Todavía no tienes solicitudes de LICENCIA."),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("➕ Recargar saldo", callback_data="wallet_topup_start")],
                [public_menu_button("🔄 Actualizar perfil", callback_data="license_status")],
                [public_menu_button("⬅️ Volver a LICENCIA", callback_data="license_menu_return")],
            ]),
        )
        return

    if choice == "tool_route_account":
        context.user_data["service_return_to_profile"] = False
        await query.answer()
        await query.message.reply_text(
            "🧭 UNARED | RUTA & CUENTA\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "🇺🇸 Directorio de bancos de Estados Unidos\n\n"
            "Selecciona tu banco para consultar dónde verificar routing number.",
            reply_markup=route_account_menu(),
        )
        return

    if choice.startswith("route_bank_"):
        bank_id = choice.removeprefix("route_bank_")
        bank_name = route_account_bank_name(bank_id)
        if not bank_name:
            await query.answer("Banco no disponible.", show_alert=True)
            return
        await query.answer()
        buttons = [
            [public_menu_button("⬅️ Volver a bancos", callback_data="tool_route_account")],
            [public_menu_button("⬅️ Centro de Herramientas", callback_data="menu_tools")],
        ]
        await query.message.reply_text(
            f"🏦 UNARED | {bank_name}\n━━━━━━━━━━━━━━━━━━\n\n"
            "⏳ Este servicio estará disponible próximamente.",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if choice in ("tool_ssn_info", "profile_ssn_info", "ssn_menu_return"):
        if choice == "profile_ssn_info":
            context.user_data["service_return_to_profile"] = True
        elif choice == "tool_ssn_info":
            context.user_data["service_return_to_profile"] = False
        context.user_data.pop("waiting_profile_update", None)
        await query.message.reply_text(
            "🪪 UNARED | SSN\n\n"
            "Selecciona una opción:",
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🔎 Buscar", callback_data="ssn_search")],
                [public_menu_button("❓ FAQ", callback_data="ssn_faq")],
                [public_menu_button("👤 Perfil", callback_data="my_profile")],
                [public_menu_button("⬅️ Volver a Mi perfil" if context.user_data.get("service_return_to_profile") else "⬅️ Volver al Centro de Herramientas", callback_data="my_profile" if context.user_data.get("service_return_to_profile") else "menu_tools")],
            ]),
        )
        return

    if choice == "ssn_faq":
        await query.message.reply_text(
            "❗️❓ UNARED | PREGUNTAS FRECUENTES (FAQ)\n\n"
            "1️⃣ ¿Para qué sirve este servicio?\n"
            "Para buscar SSN del Cliente.\n\n"
            "2️⃣ ¿Qué información debo enviar?\n"
            "Nombre y apellido, dirección, ciudad, estado y ZIP, siguiendo el ejemplo del bot⬇️.\n\n"
            "👤Full Address:\n"
"Antonio Wagner\n"
"3112 Baldwin Brook Dr\n"
"Montgomery\n"
"AL\n"
"36116\n\n"
            "3️⃣ ¿Qué sucede después de enviar el formulario?\n"
            "El equipo de UnaRed recibe la solicitud y te responde por este mismo chat.\n\n"
            "4️⃣ ¿Cómo recibo el resultado?\n"
            "Cuando el administrador complete la solicitud, recibirás su respuesta aquí en Telegram.",
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🔎 Buscar", callback_data="ssn_search")],
                [public_menu_button("⬅️ Volver a SSN", callback_data="ssn_menu_return")],
                [public_menu_button("⬅️ Centro de Herramientas", callback_data="menu_tools")],
            ]),
            disable_web_page_preview=True,
        )
        return

    if choice == "ssn_search":
        user = update.effective_user
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            ensure_wallet_tables(db)
            wallet_row = db.execute(
                "SELECT balance FROM unared_wallets WHERE telegram_id=?",
                (user.id,),
            ).fetchone()
        current_balance = Decimal(wallet_row[0]) if wallet_row else Decimal("0.00")
        if current_balance < Decimal("3.00"):
            await query.message.reply_text(
                "❌ Fondo insuficiente\n\n"
                "Tu saldo no alcanza para solicitar este servicio (US$3.00). Debes recargar primero para poder Buscar 🔎.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("➕ Recargar saldo", callback_data="wallet_topup_start")],
                    [public_menu_button("👤 Ver mi perfil", callback_data="ssn_status")],
                    [public_menu_button("⬅️ Volver a SSN", callback_data="ssn_menu_return")],
                ]),
            )
            return
        await query.message.reply_text(
            "🪪 UNARED | SSN Lookup\n\n"
            "💵 Precio del servicio: US$3.00\n"
            "Envía una solicitud para solicitar SSN. "
            "El equipo revisará los datos y te enviará el resultado por este mismo chat.\n\n"
            "Pulsa Continuar para recibir el formulario.",
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("✅ Continuar", callback_data="ssn_assist_confirm")],
                [public_menu_button("👤 Mi perfil / Recargar saldo", callback_data="ssn_status")],
                [public_menu_button("⬅️ Volver a SSN", callback_data="ssn_menu_return")],
            ]),
        )
        return

    if choice == "ssn_assist_confirm":
        await query.answer()
        context.user_data["waiting_profile_update"] = True
        await query.message.reply_text(
            "📋 UNARED | SSN Lookup\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "Copia el ejemplo:\n\n"
            "Nombre y apellido\n"
            "Dirección:\n"
            "City:\n"
            "Estado:\n"
            "ZIP:\n\n"
            "✍️ Envía todos los campos en un solo mensaje.\n"
            "Envía únicamente la información.\n\n"
            "Escribe /cancel si deseas cancelar.",
            reply_markup=InlineKeyboardMarkup([[
                public_menu_button("⬅️ Cancelar", callback_data="tool_ssn_info")
            ]]),
        )
        return

    if choice == "ssn_status":
        user = update.effective_user
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            ensure_wallet_tables(db)
            wallet_row = db.execute("SELECT balance FROM unared_wallets WHERE telegram_id=?", (user.id,)).fetchone()
            balance = wallet_row[0] if wallet_row else "0.00"
            requests = []
            service_labels = {
                "ssn_assistance_invoices": "Asistencia SSN propia",
                "dayler_invoices": "Dayler",
                "pyp_invoices": "Método PyP",
                "pages_invoices": "Páginas web",
                "icloud_invoices": "iCloud",
                "loans_invoices": "Préstamos",
                "demo_bot_invoices": "Demo sandbox",
                "bill_invoices": "Pago de servicios",
                "edit_upload_invoices": "Editar y subir papel",
            }
            for table_name in INVOICE_TABLES:
                if table_name == "wallet_topup_invoices":
                    continue
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
                ).fetchone()
                if not exists:
                    continue
                columns = {column[1] for column in db.execute("PRAGMA table_info(" + table_name + ")")}
                if not {"invoice_id", "telegram_id", "amount", "status"}.issubset(columns):
                    continue
                date_column = "created_at" if "created_at" in columns else "NULL"
                request_column = "request_status" if "request_status" in columns else "NULL"
                rows = db.execute(
                    "SELECT invoice_id, amount, status, " + date_column + ", " + request_column +
                    " FROM " + table_name + " WHERE telegram_id=?",
                    (user.id,),
                ).fetchall()
                for invoice_id, amount, payment_status, created_at, request_status in rows:
                    requests.append((created_at or "", service_labels.get(table_name, "Servicio UnaRed"),
                                     invoice_id, amount, payment_status, request_status))
            requests.sort(key=lambda item: item[0], reverse=True)
            requests = requests[:15]
            topups = db.execute(
                """SELECT invoice_id, amount, created_at FROM unared_wallet_ledger
                   WHERE telegram_id=? AND entry_type='TOPUP' ORDER BY created_at DESC LIMIT 5""", (user.id,)
            ).fetchall()
        labels = {"PENDING": "💳 Pendiente de pago", "WAITING_PAYMENT": "💳 Esperando pago",
                  "PAID": "✅ Pago confirmado", "PROCESSING": "🔄 En revisión",
                  "EXPIRED": "⌛️ Factura vencida", "UNDERPAID": "⚠️ Pago incompleto",
                  "COMPLETED": "🏁 Completada", "CANCELLED": "Cancelada",
                  "CANCELED": "Cancelada", "REJECTED": "Rechazada"}
        request_lines = []
        for created_at, service_label, invoice_id, amount, payment_status, request_status in requests:
            state = request_status if str(payment_status).upper() == "PAID" and request_status else payment_status
            request_lines.append(
                f"• {service_label} · US${amount}\n  {labels.get(str(state).upper(), state)}"
                + (f"\n  Factura: {invoice_id}" if invoice_id else "")
                + (f"\n  Fecha: {created_at}" if created_at else "")
            )
        topup_lines = [f"• +US${amount} · {created_at}" for _, amount, created_at in topups]
        profile_text = (
            "👤 UNARED | MI PERFIL\n\n"
            f"🆔 Telegram: {user.id}\n👤 Nombre: {user.full_name or 'No disponible'}\n"
            f"🔗 Usuario: @{user.username if user.username else 'Sin username'}\n\n"
            f"💰 SALDO DISPONIBLE: US${balance}\n\n"
            "📋 MIS SOLICITUDES\n"
            + ("\n\n".join(request_lines) if request_lines else "Todavía no tienes solicitudes registradas.")
            + "\n\n💳 ÚLTIMAS RECARGAS\n"
            + ("\n".join(topup_lines) if topup_lines else "Todavía no tienes recargas confirmadas.")
        )
        await query.message.reply_text(
            public_terminal_message("PROFILE // REQUESTS", profile_text),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("➕ Recargar saldo", callback_data="wallet_topup_start")],
                [public_menu_button("🔄 Actualizar perfil", callback_data="ssn_status")],
                [public_menu_button("⬅️ Volver a SSN", callback_data="ssn_menu_return")],
            ]),
        )
        return

    if choice == "wallet_topup_start":
        await query.answer()
        context.user_data["wallet_topup_step"] = "amount"
        await query.message.reply_text(
            public_terminal_message(
                "UNARED // WALLET",
                "UNARED\n\n"
                "SELECCIONA EL MONTO\n"
                "--------------------\n"
                "MIN: USD 5.00\n"
                "MAX: USD 5,000.00\n\n"
                "Elige una cantidad o introduce un monto personalizado."
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("[$5]", callback_data="wallet_topup_quick:5"),
                 public_menu_button("[$10]", callback_data="wallet_topup_quick:10")],
                [public_menu_button("[$20]", callback_data="wallet_topup_quick:20"),
                 public_menu_button("[$50]", callback_data="wallet_topup_quick:50")],
                [public_menu_button("[$100]", callback_data="wallet_topup_quick:100"),
                 public_menu_button("[$250]", callback_data="wallet_topup_quick:250")],
                [public_menu_button("⌨ OTRO MONTO", callback_data="wallet_topup_manual")],
                [public_menu_button("✖ CANCELAR", callback_data="wallet_topup_cancel")],
            ]),
        )
        return

    if choice == "wallet_topup_manual":
        await query.answer()
        context.user_data["wallet_topup_step"] = "amount"
        await query.message.reply_text(
            public_terminal_message(
                "UNARED // INPUT",
                "INTRODUCE TU MONTO EN USD\n"
                "MIN: 5.00 / MAX: 5000.00\n\n"
                "Ejemplo: 25.00\n"
                "Escribe /cancel para salir."
            )
        )
        return

    if choice == "wallet_topup_cancel":
        await query.answer("Recarga cancelada.")
        context.user_data.pop("wallet_topup_step", None)
        await query.message.reply_text(
            public_terminal_message("UNARED // CANCEL", "OPERACION CANCELADA."),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("◂ VOLVER A MI PERFIL", callback_data="ssn_status")]
            ]),
        )
        return

    if choice.startswith("wallet_topup_quick:"):
        await query.answer("Preparando factura...")
        try:
            amount = Decimal(choice.split(":", 1)[1]).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            await query.message.reply_text("Monto no válido.")
            return
        if amount < Decimal("5.00") or amount > Decimal("5000.00"):
            await query.message.reply_text("El monto debe estar entre US$5.00 y US$5,000.00.")
            return
        context.user_data["wallet_topup_step"] = "amount"
        await create_wallet_topup_invoice(query.message, context, update.effective_user, amount)
        return

    if choice == "tool_profiles":
        await query.answer()
        await query.message.reply_photo(
            photo="https://i.ibb.co/SXJRgJQf/Perfiles.jpg",
            caption=(
                "💚 UNARED | PERFILES\n\n"
                "Selecciona el servicio que necesitas:"
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🛒 Amazon", callback_data="tool_amazon")],
                [public_menu_button("🍏 iCloud", callback_data="tool_icloud")],
                [public_menu_button("💰 Préstamos", callback_data="tool_loans")],
                [public_menu_button("⬅️ Volver a Herramientas", callback_data="menu_tools")],
            ]),
        )
        return

    if choice == "tool_amazon":
        await query.answer()
        await query.edit_message_caption(
            caption="💚 UNARED | Amazon\n\nEste servicio estará disponible próximamente.",
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("⏳ Próximamente", callback_data="amazon_coming_soon")],
                [public_menu_button("⬅️ Volver a Perfiles", callback_data="tool_profiles")],
            ]),
        )
        return

    if choice == "amazon_coming_soon":
        await query.answer("Amazon: servicio disponible próximamente.")
        return

    if choice == "tool_loans":
        await query.answer()
        quantity = int(context.user_data.get("loans_quantity", 1))
        quantity = max(1, min(quantity, 99))
        context.user_data["loans_quantity"] = quantity
        total = quantity * 25
        await query.message.reply_text(
            "💚 UNARED | PRÉSTAMOS\n\n"
            "🪪 Perfil Completo para aplicar💸\n"
            "ℹ️ Lo Necesario para aplicar.\n\n"
            "🏷️ Precio por servicio: US$25\n"
            f"📦 Cantidad: {quantity}\n"
            f"💵 Total: US${total}",
            reply_markup=InlineKeyboardMarkup([
                [
                    public_menu_button("➖", callback_data="loans_qty_minus"),
                    public_menu_button(str(quantity), callback_data="loans_qty_display"),
                    public_menu_button("➕", callback_data="loans_qty_plus"),
                ],
                [public_menu_button("💳 ¡Pagar!", callback_data="loans_pay")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver a Perfiles", callback_data="tool_profiles")],
            ]),
        )
        return

    if choice == "tool_icloud":
        await query.answer()
        quantity = int(context.user_data.get("icloud_quantity", 1))
        quantity = max(1, min(quantity, 99))
        context.user_data["icloud_quantity"] = quantity
        total = quantity * 25
        await query.message.reply_text(
            "💚 UNARED | 📲ICLOUD\n\n"
            "🪪 Perfil Completo para aplicar a la 🍏\n"
            "ℹ️ Lo necesario para aplicar 📲❕.\n\n"
            "🏷️ Precio por servicio: US$25\n"
            f"📦 Cantidad: {quantity}\n"
            f"💵 Total: US${total}",
            reply_markup=InlineKeyboardMarkup([
                [
                    public_menu_button("➖", callback_data="icloud_qty_minus"),
                    public_menu_button(str(quantity), callback_data="icloud_qty_display"),
                    public_menu_button("➕", callback_data="icloud_qty_plus"),
                ],
                [public_menu_button("💳 ¡Pagar!", callback_data="icloud_pay")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver a Perfiles", callback_data="tool_profiles")],
            ]),
        )
        return

    if choice in ("loans_qty_plus", "loans_qty_minus"):
        quantity = int(context.user_data.get("loans_quantity", 1))
        quantity = min(quantity + 1, 99) if choice == "loans_qty_plus" else max(quantity - 1, 1)
        context.user_data["loans_quantity"] = quantity
        total = quantity * 25
        await query.edit_message_text(
            "💚 UNARED | PRÉSTAMOS\n\n"
            "🪪 Perfil Completo para aplicar💸\n"
            "ℹ️ Lo Necesario para aplicar.\n\n"
            "🏷️ Precio por servicio: US$25\n"
            f"📦 Cantidad: {quantity}\n"
            f"💵 Total: US${total}",
            reply_markup=InlineKeyboardMarkup([
                [
                    public_menu_button("➖", callback_data="loans_qty_minus"),
                    public_menu_button(str(quantity), callback_data="loans_qty_display"),
                    public_menu_button("➕", callback_data="loans_qty_plus"),
                ],
                [public_menu_button("💳 ¡Pagar!", callback_data="loans_pay")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver a Perfiles", callback_data="tool_profiles")],
            ]),
        )
        return

    if choice in ("icloud_qty_plus", "icloud_qty_minus"):
        quantity = int(context.user_data.get("icloud_quantity", 1))
        quantity = min(quantity + 1, 99) if choice == "icloud_qty_plus" else max(quantity - 1, 1)
        context.user_data["icloud_quantity"] = quantity
        total = quantity * 25
        await query.edit_message_text(
            "💚 UNARED | 📲ICLOUD\n\n"
            "🪪 Perfil Completo para aplicar a la 🍏\n"
            "ℹ️ Lo necesario para aplicar 📲❕.\n\n"
            "🏷️ Precio por servicio: US$25\n"
            f"📦 Cantidad: {quantity}\n"
            f"💵 Total: US${total}",
            reply_markup=InlineKeyboardMarkup([
                [
                    public_menu_button("➖", callback_data="icloud_qty_minus"),
                    public_menu_button(str(quantity), callback_data="icloud_qty_display"),
                    public_menu_button("➕", callback_data="icloud_qty_plus"),
                ],
                [public_menu_button("💳 ¡Pagar!", callback_data="icloud_pay")],
                [public_menu_button("📩 Contactar", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver a Perfiles", callback_data="tool_profiles")],
            ]),
        )
        return

    if choice in ("icloud_qty_display", "loans_qty_display"):
        await query.answer("Usa ➕ o ➖ para cambiar la cantidad.")
        return

    if choice == "loans_pay":
        quantity = int(context.user_data.get("loans_quantity", 1))
        total = quantity * 25
        context.user_data["loans_checkout_quantity"] = quantity
        await query.message.reply_text(
            "💚 UNARED | PAGO DE PRÉSTAMOS\n\n"
            f"📦 Cantidad: {quantity}\n"
            f"💵 Total: US${total}\n\n"
            "Selecciona tu método de pago:",
            reply_markup=loans_coin_menu(),
        )
        return

    if choice == "icloud_pay":
        quantity = int(context.user_data.get("icloud_quantity", 1))
        total = quantity * 25
        context.user_data["icloud_checkout_quantity"] = quantity
        await query.message.reply_text(
            "💚 UNARED | PAGO DE ICLOUD\n\n"
            f"📦 Cantidad: {quantity}\n"
            f"💵 Total: US${total}\n\n"
            "Selecciona tu método de pago:",
            reply_markup=icloud_coin_menu(),
        )
        return

    if choice.startswith("loans_coin_"):
        coin = choice.replace("loans_coin_", "", 1)
        if coin not in ("btc", "trc20_usdt", "ltc", "bch", "eth", "trx"):
            await query.message.reply_text("Método de pago no disponible.")
            return
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("El pago automático no está configurado. Contacta al equipo de UnaRed.")
            return
        user = update.effective_user
        quantity = int(context.user_data.get("loans_checkout_quantity", 1))
        total = quantity * 25
        if await reuse_pending_invoice_if_available(query.message, user.id, "loans_invoices", "Préstamos", str(total), {"quantity": quantity}):
            return

        await notify_admin_coin_selected(context.application, update.effective_user.id, "Préstamos", coin)

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WOLVPAY_API_URL}/invoices",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}", "Content-Type": "application/json"},
                    json={"amount": total, "currency": "USD", "coin": coin,
                          "description": f"UnaRed | Préstamos - {quantity} solicitud(es)", "white_label": False},
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status not in (200, 201) or payload.get("success") is False:
                        logger.error("WolvPay Préstamos invoice error: HTTP %s; response=%s", response.status, payload)
                        raise RuntimeError("Invoice creation failed")
            data = payload.get("data") or payload
            invoice_id = data.get("invoice_id")
            invoice_url = data.get("url") or data.get("payment_url")
            if not invoice_id or not invoice_url:
                raise RuntimeError("Incomplete invoice response")
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS loans_invoices (
                    invoice_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL, quantity INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                columns = [column[1] for column in db.execute("PRAGMA table_info(loans_invoices)").fetchall()]
                if "quantity" not in columns:
                    db.execute("ALTER TABLE loans_invoices ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")
                db.execute("INSERT INTO loans_invoices (invoice_id, telegram_id, amount, quantity, status) VALUES (?, ?, ?, ?, 'PENDING')", (invoice_id, user.id, str(total), quantity))
            await notify_invoice_pending(context.application, user.id, invoice_id, str(total), "Préstamos", "loans_invoices", send_customer=False, send_admin=True, invoice_url=invoice_url)
            await query.message.reply_text(
                "💚 UNARED | FACTURA PRÉSTAMOS\n\n"
                f"📦 Cantidad: {quantity}\n💵 Total: US${total}\n"
                f"Factura: {invoice_id}\n\nCompleta el pago desde WolvPay.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url)],
                    [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
                    [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
                    [public_menu_button("⬅️ Volver a Perfiles", callback_data="tool_profiles")],
                ]),
            )

        except Exception:
            logger.exception("No se pudo generar la factura WolvPay para Préstamos.")
            await query.message.reply_text("No pudimos generar la factura. Inténtalo más tarde o contacta al equipo.")
        return

    if choice.startswith("icloud_coin_"):
        coin = choice.replace("icloud_coin_", "", 1)
        if coin not in ("btc", "trc20_usdt", "ltc", "bch", "eth", "trx"):
            await query.message.reply_text("Método de pago no disponible.")
            return
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("El pago automático no está configurado. Contacta al equipo de UnaRed.")
            return
        user = update.effective_user
        quantity = int(context.user_data.get("icloud_checkout_quantity", 1))
        total = quantity * 25
        if await reuse_pending_invoice_if_available(query.message, user.id, "icloud_invoices", "iCloud", str(total), {"quantity": quantity}):
            return

        await notify_admin_coin_selected(context.application, update.effective_user.id, "iCloud", coin)

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WOLVPAY_API_URL}/invoices",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}", "Content-Type": "application/json"},
                    json={"amount": total, "currency": "USD", "coin": coin,
                          "description": f"UnaRed | iCloud - {quantity} servicio(s)", "white_label": False},
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status not in (200, 201) or payload.get("success") is False:
                        logger.error("WolvPay iCloud invoice error: HTTP %s; response=%s", response.status, payload)
                        raise RuntimeError("Invoice creation failed")
            data = payload.get("data") or payload
            invoice_id = data.get("invoice_id")
            invoice_url = data.get("url") or data.get("payment_url")
            if not invoice_id or not invoice_url:
                raise RuntimeError("Incomplete invoice response")
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS icloud_invoices (
                    invoice_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL, quantity INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                columns = [column[1] for column in db.execute("PRAGMA table_info(icloud_invoices)").fetchall()]
                if "quantity" not in columns:
                    db.execute("ALTER TABLE icloud_invoices ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")
                db.execute("INSERT INTO icloud_invoices (invoice_id, telegram_id, amount, quantity, status) VALUES (?, ?, ?, ?, 'PENDING')", (invoice_id, user.id, str(total), quantity))
            await notify_invoice_pending(context.application, user.id, invoice_id, str(total), "iCloud", "icloud_invoices", send_customer=False, send_admin=True, invoice_url=invoice_url)
            await query.message.reply_text(
                "💚 UNARED | FACTURA ICLOUD\n\n"
                f"📦 Cantidad: {quantity}\n💵 Total: US${total}\n"
                f"Factura: {invoice_id}\n\nCompleta el pago desde WolvPay.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url)],
                    [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
                    [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
                    [public_menu_button("⬅️ Volver a Perfiles", callback_data="tool_profiles")],
                ]),
            )

        except Exception:
            logger.exception("No se pudo generar la factura WolvPay para iCloud.")
            await query.message.reply_text("No pudimos generar la factura. Inténtalo más tarde o contacta al equipo.")
        return

    if choice in ("icloud_paid", "icloud_verify"):
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("La verificación automática no está disponible.")
            return
        try:
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS icloud_invoices (
                    invoice_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL, quantity INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                columns = [column[1] for column in db.execute("PRAGMA table_info(icloud_invoices)").fetchall()]
                if "quantity" not in columns:
                    db.execute("ALTER TABLE icloud_invoices ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")
                row = db.execute("SELECT invoice_id, amount, status FROM icloud_invoices WHERE telegram_id = ? ORDER BY rowid DESC LIMIT 1", (update.effective_user.id,)).fetchone()
            if not row:
                await query.message.reply_text("No encontramos una factura de iCloud asociada a tu cuenta.")
                return
            invoice_id, expected_amount, current_status = row
            if current_status == "PAID":
                await query.message.reply_text("✅ Tu pago ya está confirmado. El equipo continuará con tu solicitud.")
                return
            if choice == "icloud_paid":
                await context.application.bot_data["admin_bot"].send_message(
                    chat_id=int(BOT_OWNER_ID),
                    text=("🔔 AVISO DE PAGO | ICLOUD\n"
                          f"Cliente: {'@' + update.effective_user.username if update.effective_user.username else 'No tiene username público'}\n"
                          f"Cliente Telegram ID: {update.effective_user.id}\n"
                          f"Importe: US${expected_amount}\nFactura: {invoice_id}\n"
                          "El cliente pulsó «¡Ya pagué!». El pago sigue pendiente de verificación automática."),
                )
                await query.message.reply_text("📩 Avisamos al equipo de UnaRed. El pago aún debe ser confirmado por WolvPay.")
                return
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{WOLVPAY_API_URL}/invoices/{invoice_id}",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
                    timeout=aiohttp.ClientTimeout(total=20)) as response:
                    payload = await response.json(content_type=None)
                    if response.status != 200:
                        await query.message.reply_text("No pudimos consultar la factura. Inténtalo de nuevo.")
                        return
            invoice = payload.get("data") or payload
            paid = (str(invoice.get("status", "")).upper() == "PAID"
                    and str(invoice.get("invoice_id", invoice_id)) == invoice_id
                    and Decimal(str(invoice.get("amount", "0"))) == Decimal(expected_amount))
            if not paid:
                await query.message.reply_text("⏳ WolvPay todavía no confirma el pago. Vuelve a verificar en unos minutos.")
                return
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("UPDATE icloud_invoices SET status = 'PAID' WHERE invoice_id = ? AND status = 'PENDING'", (invoice_id,))
            await query.message.reply_text("✅ WolvPay confirma tu pago. El equipo de UnaRed continuará con tu solicitud.")
            await context.application.bot_data["admin_bot"].send_message(chat_id=int(BOT_OWNER_ID),
                text=f"💚 PAGO ICLOUD CONFIRMADO | UNARED\nCliente Telegram ID: {update.effective_user.id}\nImporte: US${expected_amount}\nFactura: {invoice_id}")
        except (aiohttp.ClientError, asyncio.TimeoutError, sqlite3.Error, InvalidOperation, ValueError, TypeError):
            logger.exception("Error procesando iCloud payment action.")
            await query.message.reply_text("No pudimos procesar la solicitud en este momento.")
            return

    if choice == "tool_giftcards":
        await query.answer()
        service = TOOLS.get("giftcards")
        context.user_data["service"] = service
        context.user_data["waiting_detail"] = True
        await query.message.reply_photo(
            photo="https://i.ibb.co/CKrKQLYH/photo-2026-11-09-00-54-29.jpg",
            caption=public_terminal_message(
                "HERRAMIENTAS // SOLICITUD",
                f"💚 UNARED | {service}\n\n"
                "Escribe qué necesitas y nuestro equipo "
                "recibirá tu solicitud.\n\n"
                "Escribe /cancel para cancelar."
            ),
        )
        return

    if choice == "tool_edit_upload":
        await query.answer()
        context.user_data["edit_upload_step"] = None
        await query.message.reply_video(
            video="https://cdn.rapidfile.cc/Zj9CDYTzLH/Logo_pulsing_in_neon_light_5a417536.mp4",
            caption=public_terminal_message(
                "TOOLS // EDIT & UPLOAD",
                "📄 UNARED | QUIERO EDITAR Y SUBIR PAPEL\n\n"
                "💵 Precio: US$250\n\n"
                "🎥 ¿Qué recibes?\n"
                "• Una videollamada editando con UnaRed\n"
                "• Link de Photoshop ilimitado con licencia\n"
                "• Papel para empezar\n"
                "• Contacto para comprar papel\n\n"
                "Después de pagar, pulsa «Ya Pagué» y envía el comprobante."
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("🛒 Comprar US$250", callback_data="edit_upload_buy")],
                [public_menu_button("💳 Otro método de pago", url="https://t.me/flowmontana777")],
                [public_menu_button("ℹ️ Quiero Saber Más", url="https://t.me/flowmontana777")],
            ]),
        )
        return

    if choice == "edit_upload_buy":
        await query.message.reply_text(
            "💚 UNARED | PAGO DE QUIERO EDITAR Y SUBIR PAPEL\n\n"
            "💵 Importe: US$250\n\n"
            "Selecciona tu método de pago:",
            reply_markup=edit_upload_coin_menu(),
        )
        return

    if choice.startswith("edit_upload_coin_"):
        coin = choice.replace("edit_upload_coin_", "", 1)
        if coin not in ("btc", "trc20_usdt", "ltc", "bch", "eth", "trx"):
            await query.message.reply_text("Método de pago no disponible.")
            return
        if not WOLVPAY_API_KEY:
            await query.message.reply_text("El pago automático no está configurado. Contacta al equipo de UnaRed.")
            return
        user = update.effective_user
        if await reuse_pending_invoice_if_available(query.message, user.id, "edit_upload_invoices", "Editar y subir papel", "250.00"):
            return

        await notify_admin_coin_selected(context.application, update.effective_user.id, "Editar y subir papel", coin)

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WOLVPAY_API_URL}/invoices",
                    headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}", "Content-Type": "application/json"},
                    json={
                        "amount": 250,
                        "currency": "USD",
                        "coin": coin,
                        "description": "UnaRed | Editar y subir papel",
                        "white_label": False,
                    },
                    timeout=aiohttp.ClientTimeout(total=25),
                ) as response:
                    payload = await response.json(content_type=None)
                    if response.status not in (200, 201) or payload.get("success") is False:
                        logger.error("WolvPay edit/upload invoice error: HTTP %s; response=%s", response.status, payload)
                        raise RuntimeError("Invoice creation failed")
            data = payload.get("data") or payload
            invoice_id = data.get("invoice_id")
            invoice_url = data.get("url") or data.get("payment_url")
            if not invoice_id or not invoice_url:
                logger.error("Incomplete WolvPay edit/upload response: %s", payload)
                raise RuntimeError("Incomplete invoice response")
            with sqlite3.connect(DATABASE_PATH) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS edit_upload_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING'
                )""")
                db.execute(
                    "INSERT INTO edit_upload_invoices (invoice_id, telegram_id, amount, status) VALUES (?, ?, '250', 'PENDING')",
                    (invoice_id, user.id),
                )
            await notify_invoice_pending(context.application, user.id, invoice_id, "250", "Editar y subir papel", "edit_upload_invoices", send_customer=False, send_admin=True, invoice_url=invoice_url)
            await query.message.reply_text(
                "💚 UNARED | FACTURA - QUIERO EDITAR Y SUBIR PAPEL\n\n"
                "💵 Total: US$250\n"
                f"🧾 Factura: {invoice_id}\n\n"
                "Completa el pago desde WolvPay. La confirmación se enviará automáticamente cuando el proveedor verifique el pago.\n",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("🔐 PAGAR FACTURA", url=invoice_url)],
                    [public_menu_button("🔎 Verificar pago", callback_data=f"iv:{invoice_id}")],
                    [public_menu_button("✅ Ya pagué", callback_data=f"ip:{invoice_id}")],
                    [public_menu_button("💬 Contactar a UnaRed", url="https://t.me/flowmontana777")],
                    [public_menu_button("⬅️ Volver a Herramientas", callback_data="menu_tools")],
                ]),
            )

        except Exception:
            logger.exception("No se pudo crear la factura WolvPay para Editar y Subir Papel.")
            await query.message.reply_text(
                public_terminal_message(
                    "INVOICE // ERROR",
                    "No pudimos generar la factura. No realices transferencias manuales; inténtalo más tarde o contacta al equipo."
                )
            )
        return

    if choice == "edit_buy_paper":
        await query.answer()
        await query.message.reply_text(
            public_terminal_message(
                "HERRAMIENTAS // PAPEL",
                "📄 QUIERO COMPRAR PAPEL\n\n"
                "Para consultar la compra de papel, comunícate directamente con UnaRed."
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("📲 Contacto", url="https://t.me/flowmontana777")],
                [public_menu_button("⬅️ Volver a Herramientas", callback_data="menu_tools")],
            ]),
        )
        return

    if choice == "edit_upload_invoice_paid":
        user = update.effective_user
        with sqlite3.connect(DATABASE_PATH) as db:
            invoice = db.execute(
                "SELECT invoice_id, amount, status FROM edit_upload_invoices WHERE telegram_id = ? ORDER BY rowid DESC LIMIT 1",
                (user.id,),
            ).fetchone()
        if not invoice:
            await query.message.reply_text("No encontramos una factura de este servicio asociada a tu cuenta.")
            return
        invoice_id, amount, status = invoice
        if str(status).upper() == "PAID":
            await query.message.reply_text("✅ El pago de esta factura ya está confirmado.")
            return
        username = f"@{user.username}" if user.username else "Sin username público"
        await context.application.bot_data["admin_bot"].send_message(
            chat_id=int(BOT_OWNER_ID),
            text=(
                "💚 UNARED | AVISO: CLIENTE INDICA QUE PAGÓ\n\n"
                f"👤 Cliente: {user.full_name}\n"
                f"🔗 Usuario: {username}\n"
                f"🆔 Telegram ID: {user.id}\n"
                "📄 Servicio: Quiero Editar y Subir Papel\n"
                f"💵 Importe: US${amount}\n"
                f"🧾 Factura: {invoice_id}\n"
                "🟡 Estado: Cliente pulsó «Ya Pagué»; pendiente de confirmación automática de WolvPay."
            ),
        )
        await query.message.reply_text(
            "📩 Recibimos tu aviso. Estamos esperando la confirmación del pago por WolvPay. "
            "No necesitas enviar el comprobante por aquí."
        )
        return
    if choice == "edit_upload_paid":
        context.user_data["edit_upload_step"] = "receipt"
        await query.message.reply_text(
            "📩 Envía ahora el comprobante de pago como foto o archivo. "
            "Lo enviaremos al equipo de UnaRed para verificarlo."
        )
        return

    if choice.startswith("tool_"):
        await query.answer()
        tool_id = choice.replace("tool_", "", 1)
        service = TOOLS.get(tool_id)
        if service:
            await ask_for_details(query, context, service)
        else:
            await query.message.reply_text("Herramienta no disponible.")
        return

    # NECESITO MAS INFORMACION

    if choice.startswith("more_"):
        await query.answer()
        section = choice.replace("more_", "", 1)

        descriptions = {
            "banks": "Información general sobre servicios bancarios",
            "remesas": "Información sobre envíos y remesas",
            "pagos": "Información sobre pagos de servicios",
            "amazon": "Información sobre Amazon",
            "apple": "Información sobre Apple",
            "flights": "Información sobre vuelos",
            "tools": "Información sobre herramientas",
        }

        if section.startswith("bank_"):
            bank_id = section.replace("bank_", "", 1)
            bank_name = BANKS.get(bank_id)

            if bank_name:
                description = f"Más información sobre {bank_name}"
            else:
                description = "Más información sobre bancos"
        else:
            description = descriptions.get(
                section,
                "Información general de UnaRed",
            )

        user = update.effective_user
        username = f"@{user.username}" if user.username else "Sin nombre de usuario"
        try:
            await context.application.bot_data["admin_bot"].send_message(
                chat_id=int(BOT_OWNER_ID),
                text=(
                    "📩 NUEVA SOLICITUD DE INFORMACIÓN | UNARED\n\n"
                    f"👤 Cliente: {user.full_name}\n"
                    f"🔗 Telegram: {username}\n"
                    f"🆔 ID: {user.id}\n"
                    f"📝 Consulta: {description}\n\n"
                    "📲 Abre el perfil del cliente en Telegram para comunicarte con él."
                ),
            )
            await query.message.reply_text(
                "✅ Recibimos tu solicitud. El equipo de UnaRed se comunicará contigo para explicarte."
            )
        except Exception:
            logger.exception("No se pudo notificar al administrador sobre la solicitud de información.")
            await query.message.reply_text(
                "No pudimos registrar tu solicitud en este momento. Inténtalo más tarde."
            )
        return

    await query.message.reply_text("Opción no disponible.")


# =====================================
# IMPORTAR MUSICA PUBLICADA EN EL CANAL UNARED
# =====================================

async def channel_music_ingest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message:
        return

    channel_username = (message.chat.username or "").lower() if message.chat else ""
    if channel_username != "una1red":
        return

    audio = message.audio
    document = message.document
    media = audio or document
    if not media:
        return

    file_name = (getattr(media, "file_name", None) or "").strip()
    mime_type = (getattr(media, "mime_type", None) or "").lower()
    extension = os.path.splitext(file_name)[1].lower()
    music_extensions = {
        ".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus",
        ".wav", ".flac", ".wma", ".aiff", ".aif", ".alac", ".amr",
        ".mid", ".midi", ".mpga", ".weba",
    }
    is_music_document = bool(document) and (
        mime_type.startswith("audio/") or extension in music_extensions
    )
    if document and not is_music_document:
        logger.info(
            "Documento ignorado en @Una1Red: no parece un archivo musical (mime=%s, nombre=%s).",
            mime_type, file_name
        )
        return
    if not audio and not is_music_document:
        return

    media_type = "audio" if audio else "document"
    title = (
        (getattr(media, "title", None) or "").strip()
        or (os.path.splitext(file_name)[0] if file_name else "")
        or (message.caption or "").strip()
        or "Canción de UnaRed"
    )[:120]
    performer = (getattr(media, "performer", None) or "").strip()[:120]
    file_id = media.file_id

    logger.info(
        "Música detectada en @Una1Red: message_id=%s, tipo=%s, mime=%s, archivo=%s",
        message.message_id, media_type, mime_type or "no indicado", file_name or title
    )

    with sqlite3.connect(DATABASE_PATH) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS digital_music (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id TEXT NOT NULL,
            title TEXT NOT NULL,
            performer TEXT NOT NULL DEFAULT '',
            submitted_by INTEGER NOT NULL,
            submitter_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'PENDING',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        columns = {row[1] for row in db.execute("PRAGMA table_info(digital_music)")}
        if "media_type" not in columns:
            db.execute("ALTER TABLE digital_music ADD COLUMN media_type TEXT NOT NULL DEFAULT 'audio'")
        if "file_name" not in columns:
            db.execute("ALTER TABLE digital_music ADD COLUMN file_name TEXT NOT NULL DEFAULT ''")
        db.execute("""CREATE TABLE IF NOT EXISTS digital_music_subscribers (
            telegram_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL DEFAULT '',
            full_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        exists = db.execute(
            "SELECT id FROM digital_music WHERE file_id = ? LIMIT 1",
            (file_id,),
        ).fetchone()
        if exists:
            logger.info("La música ya estaba registrada en el catálogo: %s", title)
            return
        db.execute(
            """INSERT INTO digital_music
               (file_id, title, performer, submitted_by, submitter_name, status, media_type, file_name)
               VALUES (?, ?, ?, ?, ?, 'APPROVED', ?, ?)""",
            (file_id, title, performer, 0, "Canal @Una1Red", media_type, file_name),
        )
        subscribers = [
            row[0] for row in db.execute(
                "SELECT telegram_id FROM digital_music_subscribers"
            ).fetchall()
        ]
        banner_row = db.execute(
            "SELECT file_id FROM digital_banner WHERE id = 1"
        ).fetchone() if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'digital_banner'"
        ).fetchone() else None

    notification = (
        "🎵 ¡NUEVA MÚSICA EN UNARED!\n\n"
        f"🎧 {title}\n"
        + (f"👤 {performer}\n" if performer else "")
        + "\nYa está disponible en Modo Digital. "
          "Entra al bot y selecciona «Modo Digital» → «Escuchar música»."
    )
    # Priorizar la portada incrustada en el audio/documento; si no existe,
    # utilizar la portada general de Modo Digital como respaldo.
    music_thumbnail = getattr(media, "thumbnail", None)
    cover_file_id = music_thumbnail.file_id if music_thumbnail else ""
    banner_file_id = banner_row[0].strip() if banner_row and banner_row[0] else ""
    notification_photo = (
        cover_file_id
        or (banner_file_id if not banner_file_id.startswith(("http://", "https://")) else "")
    )
    sent = 0
    if not subscribers:
        logger.warning(
            "La música %s se agregó al catálogo, pero no hay suscriptores registrados. "
            "Los clientes deben abrir el bot y pulsar /start.",
            title,
        )

    for telegram_id in subscribers:
        try:
            # Si la portada no se puede enviar (por ejemplo, miniatura no válida),
            # enviar igualmente la notificación de texto para no perder el aviso.
            if notification_photo:
                try:
                    await context.bot.send_photo(
                        chat_id=telegram_id,
                        photo=notification_photo,
                        caption=public_terminal_message("DIGITAL // NUEVA CANCIÓN", notification),
                    )
                except Exception as photo_exc:
                    logger.warning(
                        "No se pudo enviar la portada al usuario %s; se enviará texto: %s",
                        telegram_id, photo_exc
                    )
                    await context.bot.send_message(
                        chat_id=telegram_id,
                        text=public_terminal_message("DIGITAL // NUEVA CANCIÓN", notification),
                    )
            else:
                await context.bot.send_message(
                    chat_id=telegram_id,
                    text=public_terminal_message("DIGITAL // NUEVA CANCIÓN", notification),
                )
            sent += 1
        except Exception as exc:
            logger.warning(
                "No se pudo notificar al usuario %s sobre %s: %s",
                telegram_id, title, exc
            )

    logger.info(
        "Música importada desde @Una1Red: %s (tipo=%s, extensión=%s, mime=%s). "
        "Notificaciones enviadas: %s/%s",
        title, media_type, extension or "sin extensión",
        mime_type or "no indicado", sent, len(subscribers)
    )


# =====================================
# RECIBIR SOLICITUDES
# =====================================

async def receive_admin_profile_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user):
        return

    if context.user_data.pop("admin_broadcast_waiting_text", False):
        campaign_text = (update.message.text or "").strip() if update.message else ""
        logger.info(
            "Centro de difusión: texto recibido del administrador %s (caracteres=%s).",
            update.effective_user.id, len(campaign_text)
        )
        if not campaign_text or len(campaign_text) > 4000:
            context.user_data["admin_broadcast_waiting_text"] = True
            await update.effective_message.reply_text(
                "⚠️ El texto debe tener entre 1 y 4,000 caracteres. Inténtalo de nuevo."
            )
            return
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("PRAGMA busy_timeout=20000")
                recipient_count = int(db.execute("SELECT COUNT(DISTINCT telegram_id) FROM unared_customers").fetchone()[0])
        except (sqlite3.Error, OSError):
            logger.exception("No se pudo preparar la vista previa de la campaña de difusión.")
            context.user_data["admin_broadcast_waiting_text"] = True
            await update.effective_message.reply_text(
                "⚠️ Recibí el texto, pero no pude consultar los destinatarios. "
                "El borrador no se perdió; vuelve a intentarlo en unos segundos."
            )
            return
        context.user_data["admin_broadcast_draft"] = {"body": campaign_text}
        await update.effective_message.reply_text(
            "╔════════════════════════════╗\n"
            "║ UNARED // VISTA PREVIA     ║\n"
            "╚════════════════════════════╝\n"
            "📢 UNARED | NOTICIA IMPORTANTE\n\n"
            + campaign_text
            + f"\n\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            + f"👥 DESTINATARIOS: {recipient_count}\n"
            + "⚠️ El envío será a todos los clientes registrados.",
            reply_markup=admin_broadcast_preview_keyboard(),
            disable_web_page_preview=False,
        )
        return

    if context.user_data.pop("admin_customer_search_pending", False):
        search_text = (update.message.text or "").strip() if update.message else ""
        if not search_text:
            await update.effective_message.reply_text("⚠️ Envía un nombre, @username o Telegram ID válido.")
            return
        if len(search_text) > 100:
            context.user_data["admin_customer_search_pending"] = True
            await update.effective_message.reply_text("⚠️ La búsqueda admite un máximo de 100 caracteres. Envía un término más corto.")
            return
        context.user_data["admin_customer_search_query"] = search_text
        await find_customer(update, context)
        return

    invoice_delivery_request = context.user_data.get("invoice_delivery_request")
    if invoice_delivery_request:
        delivery_text = (update.message.text or "").strip()
        admin_prompt = context.user_data.get("admin_delivery_prompt") or {}
        if not delivery_text or len(delivery_text) > 4000:
            prompt_chat_id = admin_prompt.get("chat_id")
            prompt_message_id = admin_prompt.get("message_id")
            if prompt_chat_id and prompt_message_id:
                await context.bot.edit_message_text(
                    chat_id=prompt_chat_id,
                    message_id=prompt_message_id,
                    text="⚠️ CONTENIDO NO VÁLIDO\n\nEscribe el contenido de entrega (máximo 4,000 caracteres).",
                )
            else:
                await update.message.reply_text("⚠️ Escribe el contenido de entrega (máximo 4,000 caracteres).")
            return
        invoice_id = str(invoice_delivery_request["invoice_id"])
        telegram_id = int(invoice_delivery_request["telegram_id"])
        customer_delivery_sent = False
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("BEGIN IMMEDIATE")
                resolved, resolve_error = resolve_invoice_source(
                    db, invoice_id, telegram_id=telegram_id, required_status="PAID"
                )
                if not resolved:
                    db.rollback()
                    context.user_data.pop("invoice_delivery_request", None)
                    if resolve_error == "AMBIGUOUS":
                        await update.message.reply_text(
                            "⚠️ Hay más de una factura con ese ID. No se enviará nada; "
                            "abre la ficha correcta del cliente y selecciona la factura por servicio."
                        )
                    else:
                        await update.message.reply_text(
                            "⚠️ La factura ya no está disponible o el pago no figura como confirmado."
                        )
                    return
                source_table, source_invoice = resolved
                reserved = reserve_invoice_delivery(db, invoice_id, telegram_id, update.effective_user.id)
                if not reserved:
                    db.rollback()
                    context.user_data.pop("invoice_delivery_request", None)
                    await update.message.reply_text("⚠️ No se reservó la entrega. Puede estar entregada o tener un ID ambiguo; revisa Conciliación de facturas.")
                    return
                db.commit()

            main_bot = context.application.bot_data.get("main_bot") or context.application.bot
            await main_bot.send_message(
                chat_id=telegram_id,
                text=(
                    "📦 UNARED | ENTREGA DE TU PEDIDO\n\n"
                    f"{delivery_text}\n\n"
                    f"🧾 Factura: {invoice_id}\n"
                    "💚 Gracias por confiar en UnaRed."
                ),
                disable_web_page_preview=True,
            )
            update_invoice_delivery_status(invoice_id, "SENT", telegram_id)
            customer_delivery_sent = True
            await notify_admin_delivery_completed(context, invoice_id, telegram_id, "ENTREGA MANUAL")
            context.user_data.pop("invoice_delivery_request", None)
            context.user_data.pop("admin_delivery_prompt", None)
            prompt_chat_id = admin_prompt.get("chat_id")
            prompt_message_id = admin_prompt.get("message_id")
            if prompt_chat_id and prompt_message_id:
                try:
                    await context.bot.delete_message(
                        chat_id=prompt_chat_id,
                        message_id=prompt_message_id,
                    )
                except Exception:
                    logger.debug("No se pudo retirar el formulario manual completado %s.", invoice_id, exc_info=True)
            else:
                await update.message.reply_text(f"✅ Entrega enviada al cliente. Factura: {invoice_id}")
        except Exception:
            if not customer_delivery_sent:
                try:
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        db.execute(
                            "UPDATE invoice_delivery_status SET status='REVIEW', last_error='Fallo durante el envío; revisar antes de reenviar.' WHERE invoice_id=? AND telegram_id=?",
                            (invoice_id, telegram_id),
                        )
                        db.execute(
                            """UPDATE invoice_delivery_attempts
                               SET status='REVIEW',
                                   finished_at=datetime('now'),
                                   last_error='Fallo durante el envío; revisar antes de reenviar.'
                               WHERE attempt_id=(
                                   SELECT attempt_id FROM invoice_delivery_attempts
                                   WHERE invoice_id=? AND telegram_id=? ORDER BY attempt_id DESC LIMIT 1
                               ) AND status='SENDING' AND telegram_id=?""",
                            (invoice_id, telegram_id, telegram_id),
                        )
                except sqlite3.Error:
                    logger.exception("No se pudo liberar la entrega %s tras un fallo de envío.", invoice_id)
            logger.exception("No se pudo enviar la entrega personalizada de la factura %s.", invoice_id)
            prompt_chat_id = admin_prompt.get("chat_id")
            prompt_message_id = admin_prompt.get("message_id")
            if prompt_chat_id and prompt_message_id:
                await context.bot.edit_message_text(
                    chat_id=prompt_chat_id,
                    message_id=prompt_message_id,
                    text="⚠️ ENTREGA EN REVISIÓN\n\nEl resultado del envío no está confirmado. Comprueba el chat del cliente antes de reenviar.",
                    reply_markup=delivery_review_keyboard(invoice_id),
                )
            else:
                await update.message.reply_text("⚠️ El resultado del envío no está confirmado. Estado: REVISAR. Comprueba el chat del cliente antes de reenviar.", reply_markup=delivery_review_keyboard(invoice_id))
        return

    bot_check_request = context.user_data.get("bot_check_delivery_request")
    if bot_check_request:
        raw_link = (update.message.text or "").strip()
        parsed = urlparse(raw_link)
        if (
            len(raw_link) > 2000
            or parsed.scheme != "https"
            or parsed.hostname not in ("t.me", "www.t.me", "telegram.me", "www.telegram.me")
            or not parsed.path.strip("/")
            or parsed.username
            or parsed.password
        ):
            await update.message.reply_text(
                "⚠️ Enlace no válido. Envía un enlace HTTPS de Telegram, por ejemplo https://t.me/nombre_del_bot."
            )
            return
        invoice_id = str(bot_check_request["invoice_id"])
        choice = str(bot_check_request["choice"])
        telegram_id = int(bot_check_request["telegram_id"])
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                row = db.execute(
                    "SELECT telegram_id, status, product FROM demo_bot_invoices WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                if not row or int(row[0]) != telegram_id or str(row[1] or "").upper() != "PAID" or str(row[2] or "").lower() != "check":
                    context.user_data.pop("bot_check_delivery_request", None)
                    await update.message.reply_text("⚠️ La factura BOT CHECK ya no está disponible o no tiene el pago confirmado.")
                    return
                reserved = reserve_invoice_delivery(db, invoice_id, telegram_id, update.effective_user.id)
                if not reserved:
                    context.user_data.pop("bot_check_delivery_request", None)
                    await update.message.reply_text("⚠️ No se reservó la entrega. Puede estar entregada o tener un ID ambiguo; revisa Conciliación de facturas.")
                    return
            main_bot = context.application.bot_data.get("main_bot") or context.application.bot
            try:
                await main_bot.send_message(
                    chat_id=telegram_id,
                    text=(
                        "💚 UNARED | BOT CHECK\n\n"
                        "Tu pago fue confirmado y tu acceso está preparado.\n"
                        f"🧾 Factura: {invoice_id}\n"
                        f"📦 Opción seleccionada: {choice}\n\n"
                        "Pulsa el botón para abrir el recurso."
                    ),
                    reply_markup=InlineKeyboardMarkup([[
                        public_menu_button(f"🤖 ABRIR BOT CHECK · OPCIÓN {choice}", url=raw_link, style="success")
                    ]]),
                    disable_web_page_preview=True,
                )
            except Exception:
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    db.execute(
                        "UPDATE invoice_delivery_status SET status='REVIEW', last_error='Fallo durante el envío; revisar antes de reenviar.' WHERE invoice_id=? AND telegram_id=?",
                            (invoice_id, telegram_id),
                    )
                    db.execute(
                        """UPDATE invoice_delivery_attempts
                           SET status='REVIEW',
                               finished_at=datetime('now'),
                               last_error='Fallo durante el envío; revisar antes de reenviar.'
                           WHERE attempt_id=(
                               SELECT attempt_id FROM invoice_delivery_attempts
                               WHERE invoice_id=? AND telegram_id=? ORDER BY attempt_id DESC LIMIT 1
                               ) AND status='SENDING' AND telegram_id=?""",
                            (invoice_id, telegram_id, telegram_id),
                    )
                raise
            update_invoice_delivery_status(invoice_id, "SENT", telegram_id)
            await notify_admin_delivery_completed(context, invoice_id, telegram_id, f"BOT CHECK · OPCIÓN {choice}")
            context.user_data.pop("bot_check_delivery_request", None)
            await update.message.reply_text(
                f"✅ BOT BIN · Opción {choice} enviada al cliente. Factura: {invoice_id}"
            )
        except Exception:
            logger.exception("No se pudo entregar BOT CHECK %s.", invoice_id)
            await update.message.reply_text("⚠️ El resultado del envío no está confirmado. Estado: REVISAR. Comprueba el chat del cliente antes de reenviar.", reply_markup=delivery_review_keyboard(invoice_id))
        return

    bot_license_request = context.user_data.get("bot_license_delivery_request")
    if bot_license_request:
        raw_link = (update.message.text or "").strip()
        parsed = urlparse(raw_link)
        if (
            len(raw_link) > 2000
            or parsed.scheme != "https"
            or parsed.hostname not in ("t.me", "www.t.me", "telegram.me", "www.telegram.me")
            or not parsed.path.strip("/")
            or parsed.username
            or parsed.password
        ):
            await update.message.reply_text(
                "⚠️ Enlace no válido. Envía un enlace HTTPS de Telegram, por ejemplo https://t.me/nombre_del_bot."
            )
            return
        invoice_id = str(bot_license_request["invoice_id"])
        choice = str(bot_license_request["choice"])
        telegram_id = int(bot_license_request["telegram_id"])
        try:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                row = db.execute(
                    "SELECT telegram_id, status, product FROM demo_bot_invoices WHERE invoice_id=?",
                    (invoice_id,),
                ).fetchone()
                if not row or int(row[0]) != telegram_id or str(row[1] or "").upper() != "PAID" or str(row[2] or "").lower() != "template":
                    context.user_data.pop("bot_license_delivery_request", None)
                    await update.message.reply_text("⚠️ La factura BOT LICENCIA ya no está disponible o no tiene el pago confirmado.")
                    return
                reserved = reserve_invoice_delivery(db, invoice_id, telegram_id, update.effective_user.id)
                if not reserved:
                    context.user_data.pop("bot_license_delivery_request", None)
                    await update.message.reply_text("⚠️ No se reservó la entrega. Puede estar entregada o tener un ID ambiguo; revisa Conciliación de facturas.")
                    return
            main_bot = context.application.bot_data.get("main_bot") or context.application.bot
            try:
                await main_bot.send_message(
                    chat_id=telegram_id,
                    text=(
                        "💚 UNARED | BOT LICENCIA\n\n"
                        "Tu pago fue confirmado y el recurso de orientación está preparado.\n"
                        f"🧾 Factura: {invoice_id}\n"
                        f"📦 Opción seleccionada: {choice}\n\n"
                        "Utiliza el recurso para informarte sobre los trámites de tu propia licencia."
                    ),
                    reply_markup=InlineKeyboardMarkup([[
                        public_menu_button(f"🤖 ABRIR BOT LICENCIA · OPCIÓN {choice}", url=raw_link, style="success")
                    ]]),
                    disable_web_page_preview=True,
                )
            except Exception:
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    db.execute(
                        "UPDATE invoice_delivery_status SET status='REVIEW', last_error='Fallo durante el envío; revisar antes de reenviar.' WHERE invoice_id=? AND telegram_id=?",
                            (invoice_id, telegram_id),
                    )
                    db.execute(
                        """UPDATE invoice_delivery_attempts
                           SET status='REVIEW',
                               finished_at=datetime('now'),
                               last_error='Fallo durante el envío; revisar antes de reenviar.'
                           WHERE attempt_id=(
                               SELECT attempt_id FROM invoice_delivery_attempts
                               WHERE invoice_id=? AND telegram_id=? ORDER BY attempt_id DESC LIMIT 1
                               ) AND status='SENDING' AND telegram_id=?""",
                            (invoice_id, telegram_id, telegram_id),
                    )
                raise
            update_invoice_delivery_status(invoice_id, "SENT", telegram_id)
            await notify_admin_delivery_completed(context, invoice_id, telegram_id, f"BOT LICENCIA · OPCIÓN {choice}")
            context.user_data.pop("bot_license_delivery_request", None)
            await update.message.reply_text(
                f"✅ BOT LICENCIA · Opción {choice} enviada al cliente. Factura: {invoice_id}"
            )
        except Exception:
            logger.exception("No se pudo entregar BOT LICENCIA %s.", invoice_id)
            await update.message.reply_text("⚠️ El resultado del envío no está confirmado. Estado: REVISAR. Comprueba el chat del cliente antes de reenviar.", reply_markup=delivery_review_keyboard(invoice_id))
        return

    license_request_id = context.user_data.get("license_request_reply_id")
    if license_request_id:
        response_text = (update.message.text or "").strip()
        if not response_text:
            await update.message.reply_text("Escribe la respuesta que deseas enviar al cliente.")
            return
        if len(response_text) > 3500:
            await update.message.reply_text("La respuesta es demasiado larga. Envíala en menos de 3500 caracteres.")
            return
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            row = db.execute("SELECT telegram_id, status FROM license_requests WHERE request_id=?", (license_request_id,)).fetchone()
            if not row or str(row[1]).upper() in ("COMPLETED", "SENDING"):
                await update.message.reply_text("⚠️ La solicitud LICENCIA no existe, ya fue respondida o está en proceso de envío.")
                return
            telegram_id = int(row[0])
            previous_status = str(row[1]).upper()
            db.execute(
                "UPDATE license_requests SET status='SENDING', admin_response=?, updated_at=CURRENT_TIMESTAMP WHERE request_id=?",
                (response_text, license_request_id),
            )
        main_bot = context.application.bot_data.get("main_bot") or context.application.bot
        try:
            await main_bot.send_message(
                chat_id=telegram_id,
                text=(
                    "✅ UNARED | RESPUESTA DE LICENCIA\n━━━━━━━━━━━━━━━━━━\n\n"
                    f"{response_text}\n\n"
                    f"📋 Solicitud: #{license_request_id}\nEstado: COMPLETADA"
                ),
            )
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute(
                    "UPDATE license_requests SET status='COMPLETED', updated_at=CURRENT_TIMESTAMP WHERE request_id=? AND status='SENDING'",
                    (license_request_id,),
                )
            context.user_data.pop("license_request_reply_id", None)
            await update.message.reply_text(f"✅ Respuesta confirmada y enviada. Solicitud LICENCIA #{license_request_id} completada.")
        except Exception:
            logger.exception("No se pudo enviar la respuesta LICENCIA %s.", license_request_id)
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute(
                    "UPDATE license_requests SET status=?, updated_at=CURRENT_TIMESTAMP WHERE request_id=? AND status='SENDING'",
                    (previous_status, license_request_id),
                )
            await update.message.reply_text("⚠️ No se pudo entregar al cliente. La solicitud volvió a pendiente; puedes reenviar la respuesta.")
        return

    request_id = context.user_data.get("profile_request_reply_id")
    if not request_id:
        return
    response_text = (update.message.text or "").strip()
    if not response_text:
        await update.message.reply_text("Escribe el mensaje que deseas enviar al cliente.")
        return
    if len(response_text) > 3500:
        await update.message.reply_text("La respuesta es demasiado larga. Envíala en menos de 3500 caracteres.")
        return

    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
        row = db.execute(
            "SELECT telegram_id, status FROM ssn_profile_requests WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if not row or str(row[1]).upper() in ("COMPLETED", "SENDING"):
            await update.message.reply_text("⚠️ La solicitud no existe, ya fue completada o está en proceso de envío.")
            return
        telegram_id = int(row[0])
        previous_status = str(row[1]).upper()
        db.execute(
            """UPDATE ssn_profile_requests
               SET status='SENDING', admin_response=?, updated_at=CURRENT_TIMESTAMP
               WHERE request_id=?""",
            (response_text, request_id),
        )

    main_bot = context.application.bot_data.get("main_bot") or context.application.bot
    try:
        await main_bot.send_message(
            chat_id=telegram_id,
            text=(
                "✅ UNARED | RESPUESTA A TU SOLICITUD\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"{response_text}\n\n"
                f"📋 Solicitud: #{request_id}\nEstado: COMPLETADA"
            ),
        )
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute(
                "UPDATE ssn_profile_requests SET status='COMPLETED', updated_at=CURRENT_TIMESTAMP WHERE request_id=? AND status='SENDING'",
                (request_id,),
            )
            db.execute(
                "UPDATE ssn_assistance_invoices SET request_status='COMPLETED' WHERE invoice_id=(SELECT invoice_id FROM ssn_profile_requests WHERE request_id=?)",
                (request_id,),
            )
        context.user_data.pop("profile_request_reply_id", None)
        await update.message.reply_text(
            f"✅ Respuesta enviada al cliente. Solicitud #{request_id} marcada como completada."
        )
    except Exception:
        logger.exception("No se pudo enviar la respuesta de la solicitud %s al cliente.", request_id)
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            db.execute(
                "UPDATE ssn_profile_requests SET status=?, updated_at=CURRENT_TIMESTAMP WHERE request_id=? AND status='SENDING'",
                (previous_status, request_id),
            )
            db.execute(
                "UPDATE ssn_assistance_invoices SET request_status=? WHERE invoice_id=(SELECT invoice_id FROM ssn_profile_requests WHERE request_id=?)",
                (previous_status, request_id),
                (request_id,),
            )
        await update.message.reply_text(
            "⚠️ No se pudo entregar al cliente. La solicitud volvió a pendiente; puedes reenviar la respuesta."
        )



async def create_wallet_topup_invoice(message, context, user, amount):
    """Create or safely reuse a WolvPay invoice for a wallet top-up."""
    if not WOLVPAY_API_KEY:
        context.user_data.pop("wallet_topup_step", None)
        await message.reply_text("⚠️ WolvPay no está configurado. Contacta al equipo de UnaRed.")
        return
    amount_text = format(amount, ".2f")
    progress_message = await message.reply_text(
        public_terminal_message(
            "UNARED // RECARGA",
            "UNARED\n\n"
            f"MONTO: USD {amount_text}\n"
            "ESTADO: CONECTANDO A WOLVPAY...\n\n"
            "No envíes otra solicitud mientras se procesa."
        )
    )
    topup_lock = get_wallet_topup_lock(user.id)
    await topup_lock.acquire()
    try:
        if await reuse_pending_invoice_if_available(
            message, user.id, "wallet_topup_invoices",
            "Recarga de saldo UnaRed", amount_text
        ):
            await progress_message.delete()
            return

        await progress_message.edit_text(
            public_terminal_message(
                "UNARED // GENERANDO",
                "UNARED\n\n"
                f"MONTO: USD {amount_text}\n"
                "WOLVPAY: PROCESANDO...\n"
                "NO CIERRES ESTA PANTALLA."
            )
        )
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{WOLVPAY_API_URL}/invoices",
                headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}", "Content-Type": "application/json"},
                json={"amount": float(amount), "currency": "USD", "coin": "trc20_usdt",
                      "description": "UnaRed | Recarga de saldo", "white_label": False},
                timeout=aiohttp.ClientTimeout(total=25, connect=8),
            ) as response:
                payload = await response.json(content_type=None)
                if response.status not in (200, 201) or not isinstance(payload, dict) or payload.get("success") is False:
                    provider_message = payload.get("message") or payload.get("error") if isinstance(payload, dict) else None
                    logger.error(
                        "WolvPay rechazó la creación de recarga: HTTP %s; respuesta: %s",
                        response.status, str(provider_message or payload)[:500]
                    )
                    raise RuntimeError(f"WolvPay invoice creation failed (HTTP {response.status})")
        data = payload.get("data") or payload
        invoice_id = data.get("invoice_id")
        invoice_url = data.get("url") or data.get("payment_url")
        if not invoice_id or not invoice_url:
            logger.error("WolvPay respondió sin invoice_id o checkout URL para recarga: %s", str(payload)[:500])
            raise RuntimeError("Incomplete WolvPay invoice response")
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            ensure_wallet_tables(db)
            db.execute(
                "INSERT INTO wallet_topup_invoices (invoice_id, telegram_id, amount, status) VALUES (?, ?, ?, 'PENDING')",
                (invoice_id, user.id, amount_text),
            )
        context.user_data.pop("wallet_topup_step", None)
        await progress_message.edit_text(
            public_terminal_message(
                "UNARED // FACTURA LISTA",
                "UNARED\n\n"
                "RECARGA CREADA\n"
                f"MONTO: USD {amount_text}\n"
                f"REF: {invoice_id}\n"
                "RED: USDT TRC20\n"
                "ESTADO: PENDIENTE\n\n"
                "El saldo se acredita únicamente cuando WolvPay confirma el pago."
            ),
            reply_markup=InlineKeyboardMarkup([
                [public_menu_button("▣ ABRIR FACTURA", url=invoice_url, style="success")],
                [public_menu_button("◉ VERIFICAR PAGO", callback_data=f"iv:{invoice_id}")],
                [public_menu_button("◂ MI PERFIL", callback_data="ssn_status")],
            ]),
        )
        try:
            await notify_invoice_pending(
                context.application, user.id, invoice_id, amount_text,
                "Recarga de saldo UnaRed", "wallet_topup_invoices",
                send_customer=False, send_admin=True, invoice_url=invoice_url
            )
        except Exception:
            logger.exception(
                "La factura de recarga %s se creó y se mostró al cliente, pero falló el aviso administrativo.",
                invoice_id
            )
    except Exception:
        logger.exception("No se pudo crear la factura de recarga de saldo.")
        context.user_data.pop("wallet_topup_step", None)
        try:
            await progress_message.edit_text(
                public_terminal_message(
                    "UNARED // ERROR",
                    "NO SE PUDO CONFIRMAR LA FACTURA.\n\n"
                    "No vuelvas a enviar el monto todavía. Contacta a UnaRed para comprobar "
                    "si WolvPay llegó a crearla. Tu saldo no fue modificado."
                )
            )
        except Exception:
            logger.exception("No se pudo actualizar el mensaje de estado de la recarga para el cliente.")
    finally:
        topup_lock.release()


async def receive_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Los mensajes de grupos/canales no son solicitudes de clientes.
    # La música de @Una1Red se procesa únicamente en channel_music_ingest.
    if not update.effective_chat or update.effective_chat.type != "private":
        return

    user = update.effective_user
    # Las respuestas administrativas de solicitudes siguen funcionando, pero
    # nunca se registran como clientes ni como actividad del público.
    if is_admin(user) and context.user_data.get("license_request_reply_id"):
        await receive_admin_profile_reply(update, context)
        return
    track_customer = should_track_customer(
        update.effective_chat.type,
        user.id if user else None,
        BOT_OWNER_ID,
    )
    # El propietario normalmente queda fuera del registro público, pero puede
    # probar una recarga iniciada explícitamente desde su propia sesión.
    owner_wallet_topup = (
        context.user_data.get("wallet_topup_step") == "amount"
        and bool(user)
        and str(user.id) == str(BOT_OWNER_ID)
    )
    if not track_customer and not owner_wallet_topup:
        return
    if track_customer:
        save_customer(user)
        # Registrar actividad sin guardar el contenido del mensaje.
        log_customer_interaction(user, "message_received")

    if context.user_data.get("waiting_license_request"):
        raw_form = (update.message.text or "").strip()
        lines = [line.strip() for line in raw_form.splitlines() if line.strip()]
        if len(lines) != 5:
            await update.message.reply_text(
                "⚠️ Formato incompleto. Envía exactamente cinco líneas, en este orden:\n"
                "Nombre y apellido\nDirección:\nCity:\nEstado:\nZIP:"
            )
            return
        customer_name = lines[0]
        expected_labels = ("Dirección", "City", "Estado", "ZIP")
        values = []
        for line, expected in zip(lines[1:], expected_labels):
            if ":" not in line:
                values = []
                break
            label, value = line.split(":", 1)
            if label.strip().lower() != expected.lower() or not value.strip():
                values = []
                break
            values.append(value.strip())
        if len(customer_name) < 3 or len(customer_name) > 100:
            await update.message.reply_text("⚠️ Escribe un nombre y apellido válido en la primera línea.")
            return
        if len(values) != 4:
            await update.message.reply_text(
                "⚠️ El orden o las etiquetas no coinciden. Usa exactamente:\n"
                "Nombre y apellido\nDirección: ...\nCity: ...\nEstado: ...\nZIP: ..."
            )
            return
        address_value, city_value, state_value, zip_value = values
        if len(address_value) < 4 or len(address_value) > 150 or len(city_value) < 2 or len(city_value) > 80:
            await update.message.reply_text("⚠️ Revisa la Dirección y City; parecen incompletas.")
            return
        if len(state_value) < 2 or len(state_value) > 50 or len(zip_value) < 3 or len(zip_value) > 15:
            await update.message.reply_text("⚠️ Revisa Estado y ZIP; verifica que ambos estén completos.")
            return

        user = update.effective_user
        loading = await update.message.reply_text("⌛️ Cargando solicitud...")
        try:
            invoice_id = "WALLET-LICENSE-" + uuid.uuid4().hex[:16].upper()
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                ensure_wallet_tables(db)
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS license_requests (
                    request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invoice_id TEXT NOT NULL UNIQUE,
                    telegram_id INTEGER NOT NULL,
                    customer_name TEXT NOT NULL,
                    request_text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    admin_response TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )""")
                wallet_row = db.execute("SELECT balance FROM unared_wallets WHERE telegram_id=?", (user.id,)).fetchone()
                current_balance = Decimal(wallet_row[0]) if wallet_row else Decimal("0.00")
                service_price = Decimal("10.00")
                if current_balance < service_price:
                    db.rollback()
                    await loading.edit_text(
                        "❌ Fondo insuficiente. Necesitas US$10.00 para enviar la solicitud.",
                        reply_markup=InlineKeyboardMarkup([
                            [public_menu_button("➕ Recargar saldo", callback_data="wallet_topup_start", style="success")],
                            [public_menu_button("👤 Mi perfil", callback_data="license_status")],
                        ]),
                    )
                    return
                new_balance = current_balance - service_price
                db.execute(
                    "INSERT INTO unared_wallet_ledger (telegram_id, invoice_id, entry_type, amount) VALUES (?, ?, 'SERVICE', ?)",
                    (user.id, invoice_id, format(-service_price, ".2f")),
                )
                db.execute(
                    "UPDATE unared_wallets SET balance=?, updated_at=CURRENT_TIMESTAMP WHERE telegram_id=?",
                    (format(new_balance, ".2f"), user.id),
                )
                request_text = f"{customer_name}\nDirección: {address_value}\nCity: {city_value}\nEstado: {state_value}\nZIP: {zip_value}"
                cursor = db.execute(
                    """INSERT INTO license_requests (invoice_id, telegram_id, customer_name, request_text, status)
                       VALUES (?, ?, ?, ?, 'PENDING')""",
                    (invoice_id, user.id, customer_name, request_text),
                )
                request_id = cursor.lastrowid
                db.commit()

            context.user_data.pop("waiting_license_request", None)
            await asyncio.sleep(0.7)
            await loading.edit_text(
                public_terminal_message(
                    "REQUEST // LICENSE",
                    "⌛️ UNARED | SOLICITUD RECIBIDA\n\n"
                    "El formulario pasó la validación de formato y quedó pendiente de confirmación del administrador. "
                    "Recibirás la respuesta después de su revisión.\n\n"
                    f"Referencia: {invoice_id}\nEstado: PENDIENTE",
                )
            )
            admin_bot = context.application.bot_data.get("admin_bot") or context.application.bot
            admin_text = (
                "🤖 UNARED | NUEVA SOLICITUD DE LICENCIA\n━━━━━━━━━━━━━━━━━━\n\n"
                f"📌 Solicitud: #{request_id}\n"
                f"👤 Cliente: {user.full_name or 'Sin nombre'}\n"
                f"🔗 Usuario: @{user.username or 'Sin usuario'}\n"
                f"🆔 Telegram ID: {user.id}\n"
                f"🧾 Referencia: {invoice_id}\n"
                "💵 Cargo: US$10.00\n"
                "⌛️ Estado: PENDIENTE DE CONFIRMACIÓN\n"
                "🔐 El cliente declara que los datos son propios o que tiene autorización para compartirlos.\n\n"
                "📋 FORMULARIO RECIBIDO:\n"
                f"{request_text}"
            )
            admin_keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("⌛️ Marcar en revisión", callback_data=f"license_req_process:{request_id}")],
                [InlineKeyboardButton("✅ Confirmar y responder", callback_data=f"license_req_reply:{request_id}")],
            ])
            try:
                await admin_bot.send_message(chat_id=int(BOT_OWNER_ID), text=admin_text, reply_markup=admin_keyboard)
            except Exception:
                logger.exception("No se pudo notificar la solicitud LICENCIA %s.", request_id)
                await loading.edit_text(
                    "⚠️ Tu solicitud quedó registrada, pero no se pudo avisar al administrador. No la envíes otra vez; contacta al equipo."
                )
        except (sqlite3.Error, InvalidOperation, ValueError):
            logger.exception("No se pudo registrar la solicitud LICENCIA.")
            await loading.edit_text(
                "❌ No pudimos registrar tu solicitud. Si se debitó saldo, contacta al equipo antes de volver a intentarlo."
            )
        return

    if context.user_data.get("waiting_profile_update"):
        detail = (update.message.text or "").strip()
        if not detail or len(detail) < 20 or len(detail) > 1500:
            await update.message.reply_text(
                "⚠️ El formulario está incompleto o es demasiado largo. "
                "Envía nombre, dirección, ciudad, estado y ZIP en un solo mensaje."
            )
            return

        user = update.effective_user
        loading = await update.message.reply_text("⌛️ Cargando solicitud")
        try:
            invoice_id = "WALLET-SSN-" + uuid.uuid4().hex[:16].upper()
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                ensure_wallet_tables(db)
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS ssn_assistance_invoices (
                    invoice_id TEXT PRIMARY KEY,
                    telegram_id INTEGER NOT NULL,
                    amount TEXT NOT NULL DEFAULT '3.00',
                    request_type TEXT NOT NULL DEFAULT 'PROFILE_ADDRESS_UPDATE',
                    status TEXT NOT NULL DEFAULT 'PAID',
                    request_status TEXT NOT NULL DEFAULT 'PENDING',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS ssn_profile_requests (
                    request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invoice_id TEXT NOT NULL UNIQUE,
                    telegram_id INTEGER NOT NULL,
                    customer_name TEXT NOT NULL DEFAULT '',
                    request_text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    admin_response TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )""")
                wallet_row = db.execute(
                    "SELECT balance FROM unared_wallets WHERE telegram_id=?", (user.id,)
                ).fetchone()
                current_balance = Decimal(wallet_row[0]) if wallet_row else Decimal("0.00")
                service_price = Decimal("3.00")
                if current_balance < service_price:
                    db.rollback()
                    context.user_data.pop("waiting_profile_update", None)
                    await loading.edit_text(
                        "❌ Fondo insuficiente. Necesitas US$3.00 para enviar esta solicitud.",
                        reply_markup=InlineKeyboardMarkup([
                            [public_menu_button("➕ Recargar saldo", callback_data="wallet_topup_start", style="success")],
                            [public_menu_button("👤 Mi perfil", callback_data="ssn_status")],
                        ]),
                    )
                    return

                new_balance = current_balance - service_price
                db.execute(
                    """INSERT INTO unared_wallet_ledger
                       (telegram_id, invoice_id, entry_type, amount)
                       VALUES (?, ?, 'SERVICE', ?)""",
                    (user.id, invoice_id, format(-service_price, ".2f")),
                )
                db.execute(
                    "UPDATE unared_wallets SET balance=?, updated_at=CURRENT_TIMESTAMP WHERE telegram_id=?",
                    (format(new_balance, ".2f"), user.id),
                )
                db.execute(
                    """INSERT INTO ssn_assistance_invoices
                       (invoice_id, telegram_id, amount, request_type, status, request_status)
                       VALUES (?, ?, '3.00', 'PROFILE_ADDRESS_UPDATE', 'PAID', 'PENDING')""",
                    (invoice_id, user.id),
                )
                cursor = db.execute(
                    """INSERT INTO ssn_profile_requests
                       (invoice_id, telegram_id, customer_name, request_text, status)
                       VALUES (?, ?, ?, ?, 'PENDING')""",
                    (invoice_id, user.id, user.full_name or "", detail),
                )
                request_id = cursor.lastrowid
                db.commit()

            context.user_data.pop("waiting_profile_update", None)
            for loading_text in ("⌛️ Cargando solicitud.", "⌛️ Cargando solicitud..", "⌛️ Cargando solicitud..."):
                await asyncio.sleep(0.55)
                try:
                    await loading.edit_text(loading_text)
                except Exception:
                    pass
            await loading.edit_text(
                public_terminal_message(
                    "REQUEST // PROFILE",
                    "⌛️ UNARED | SOLICITUD CARGADA\n\n"
                    "Tu formulario fue enviado y está pendiente de revisión, recibirás aquí la respuesta.\n"
                    "Estado: EN ESPERA",
                )
            )

            admin_bot = context.application.bot_data.get("admin_bot") or context.application.bot
            admin_text = (
                "🪪 NUEVA SOLICITUD | ACTUALIZACIÓN DE PERFIL\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                f"📌 Solicitud: #{request_id}\n"
                f"👤 Cliente: {user.full_name or 'Sin nombre'}\n"
                f"🔗 Usuario: @{user.username or 'Sin usuario'}\n"
                f"🆔 Telegram ID: {user.id}\n"
                f"🧾 Referencia: {invoice_id}\n"
                "💵 Cargo: US$3.00\n"
                "⌛️ Estado: PENDIENTE\n\n"
                "📋 DATOS ENVIADOS:\n"
                f"{detail}"
            )
            copy_chunks = [detail[i:i + 256] for i in range(0, len(detail), 256)]
            copy_rows = [
                [InlineKeyboardButton(
                    "📋 Copiar datos" if len(copy_chunks) == 1 else f"📋 Copiar datos {index + 1}/{len(copy_chunks)}",
                    copy_text=CopyTextButton(text=chunk),
                )]
                for index, chunk in enumerate(copy_chunks)
            ]
            admin_keyboard = InlineKeyboardMarkup(copy_rows + [
                [InlineKeyboardButton("⌛️ EN PROCESO", callback_data=f"profile_req_process:{request_id}")],
                [InlineKeyboardButton("📨 Responder al cliente", callback_data=f"profile_req_reply:{request_id}")],
            ])
            try:
                await admin_bot.send_message(
                    chat_id=int(BOT_OWNER_ID), text=admin_text, reply_markup=admin_keyboard
                )
            except Exception:
                logger.exception("Admin Bot no pudo enviar la solicitud %s; se intentará con el bot principal.", request_id)
                try:
                    await context.application.bot.send_message(
                        chat_id=int(BOT_OWNER_ID), text=admin_text, reply_markup=admin_keyboard
                    )
                except Exception:
                    logger.exception("Tampoco se pudo enviar la solicitud %s mediante el bot principal.", request_id)
                    await loading.edit_text(
                        "⌛️ Tu solicitud quedó registrada, pero el aviso al administrador falló. "
                        "No vuelvas a enviarla; el equipo revisará el registro."
                    )
        except (sqlite3.Error, InvalidOperation, ValueError):
            logger.exception("No se pudo registrar la solicitud de actualización de perfil.")
            context.user_data.pop("waiting_profile_update", None)
            await loading.edit_text(
                "❌ No pudimos registrar tu solicitud. Si se debitó saldo, contacta al equipo antes de volver a intentarlo."
            )
        return

    if is_admin(update.effective_user) and (context.user_data.get("profile_request_reply_id") or context.user_data.get("license_request_reply_id")):
        await receive_admin_profile_reply(update, context)
        return

    if context.user_data.get("wallet_topup_step") == "amount":
        raw_amount = (update.message.text or "").strip().replace(",", ".")
        try:
            entered_amount = Decimal(raw_amount)
            amount = entered_amount.quantize(Decimal("0.01"))
            if (not amount.is_finite() or entered_amount != amount
                    or amount < Decimal("5.00") or amount > Decimal("5000.00")):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            await update.message.reply_text(
                public_terminal_message(
                    "UNARED // INVALID INPUT",
                    "MONTO NO VALIDO.\n\n"
                    "Introduce una cantidad entre USD 5.00 y USD 5,000.00.\n"
                    "Ejemplo: 25.00"
                )
            )
            return
        await create_wallet_topup_invoice(update.message, context, update.effective_user, amount)
        return

    # El administrador puede configurar la portada de Modo Digital
    # enviando la imagen al bot con el texto /setdigitalbanner como caption.
    if (
        update.message
        and update.message.photo
        and (update.message.caption or "").strip().lower() == "/setdigitalbanner"
        and str(update.effective_user.id) == str(ADMIN_CHAT_ID)
    ):
        banner_file_id = update.message.photo[-1].file_id
        with sqlite3.connect(DATABASE_PATH) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS digital_banner (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                file_id TEXT NOT NULL
            )""")
            db.execute(
                "INSERT INTO digital_banner (id, file_id) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET file_id = excluded.file_id",
                (banner_file_id,),
            )
        await update.message.reply_text("✅ Banner de Modo Digital guardado correctamente.")
        return

    if context.user_data.get("music_upload_mode"):
        message = update.message
        media = message.audio or message.document
        if not media:
            await message.reply_text(
                public_terminal_message(
                    "DIGITAL // ARCHIVO DE AUDIO",
                    "🎵 Envía un archivo de audio compatible. Puedes enviarlo como «Audio» o como «Archivo».",
                ),
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("✖️ Cancelar envío", callback_data="digital_upload_cancel")],
                ]),
            )
            return

        file_name = (getattr(media, "file_name", None) or "").strip()
        mime_type = (getattr(media, "mime_type", None) or "").lower()
        extension = os.path.splitext(file_name)[1].lower()
        allowed_audio_extensions = {
            ".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".oga", ".opus",
            ".wav", ".flac", ".wma", ".aiff", ".aif", ".alac", ".amr",
            ".mid", ".midi", ".mpga", ".weba",
        }
        is_audio_document = bool(message.document) and (
            mime_type.startswith("audio/") or extension in allowed_audio_extensions
        )
        if message.document and not is_audio_document:
            await message.reply_text(
                "⚠️ El archivo no parece ser un audio compatible. Envía una pista de audio o cancela el envío.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("✖️ Cancelar envío", callback_data="digital_upload_cancel")],
                ]),
            )
            return
        if message.audio and mime_type and not mime_type.startswith("audio/") and extension not in allowed_audio_extensions:
            await message.reply_text(
                "⚠️ El formato de audio no es compatible. Envía una pista válida o cancela el envío.",
                reply_markup=InlineKeyboardMarkup([
                    [public_menu_button("✖️ Cancelar envío", callback_data="digital_upload_cancel")],
                ]),
            )
            return

        media_type = "document" if message.document else "audio"
        user = update.effective_user
        title = (
            (getattr(media, "title", None) or "").strip()
            or (os.path.splitext(file_name)[0] if file_name else "")
            or "Canción enviada"
        )[:120]
        performer = (getattr(media, "performer", None) or "").strip()[:120]
        with sqlite3.connect(DATABASE_PATH) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS digital_music (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id TEXT NOT NULL,
                title TEXT NOT NULL,
                performer TEXT NOT NULL DEFAULT '',
                submitted_by INTEGER NOT NULL,
                submitter_name TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(digital_music)")}
            if "media_type" not in columns:
                db.execute("ALTER TABLE digital_music ADD COLUMN media_type TEXT NOT NULL DEFAULT 'audio'")
            if "file_name" not in columns:
                db.execute("ALTER TABLE digital_music ADD COLUMN file_name TEXT NOT NULL DEFAULT ''")
            cursor = db.execute(
                """INSERT INTO digital_music
                   (file_id, title, performer, submitted_by, submitter_name, status, media_type, file_name)
                   VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?)""",
                (media.file_id, title, performer, user.id, user.full_name[:120], media_type, file_name),
            )
            song_id = cursor.lastrowid
        admin_caption = (
            "🎵 NUEVA CANCIÓN PARA REVISAR | UNARED\n\n"
            f"🎼 Título: {title}\n"
            f"🎤 Artista: {performer or 'No indicado'}\n"
            f"📁 Archivo: {file_name or extension or 'Audio'}\n"
            f"👤 Enviada por: {user.full_name}\n"
            f"🆔 Telegram ID: {user.id}\n"
            "🟡 Estado: pendiente de aprobación.\n"
            "Confirma que tienes autorización para compartir esta grabación."
        )
        buttons = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Aprobar", callback_data=f"music_approve_{song_id}")],
            [InlineKeyboardButton("❌ Rechazar", callback_data=f"music_reject_{song_id}")],
        ])
        try:
            if media_type == "document":
                await context.bot.send_document(
                    chat_id=int(ADMIN_CHAT_ID),
                    document=media.file_id,
                    filename=file_name or None,
                    caption=admin_caption,
                    reply_markup=buttons,
                )
            else:
                await context.bot.send_audio(
                    chat_id=int(ADMIN_CHAT_ID),
                    audio=media.file_id,
                    title=title,
                    performer=performer or None,
                    caption=admin_caption,
                    reply_markup=buttons,
                )
        except Exception:
            logger.exception("No se pudo enviar la canción %s al administrador.", song_id)
            try:
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    db.execute(
                        "UPDATE digital_music SET status = 'DELIVERY_FAILED' WHERE id = ? AND status = 'PENDING'",
                        (song_id,),
                    )
            except sqlite3.Error:
                logger.exception("No se pudo marcar como fallida la entrega de la canción %s.", song_id)
            context.user_data.pop("music_upload_mode", None)
            await message.reply_text(
                public_terminal_message(
                    "DIGITAL // ERROR DE ENTREGA",
                    "⚠️ No pudimos enviar la canción al equipo para revisión. "
                    "No se ha enviado al catálogo. Inicia un nuevo envío e inténtalo otra vez.",
                ),
                reply_markup=digital_music_menu(),
            )
            return

        context.user_data.pop("music_upload_mode", None)
        await message.reply_text(
            public_terminal_message(
                "DIGITAL // RECIBIDO",
                "✅ CANCIÓN RECIBIDA\n\n"
                f"🎵 {title}\n"
                f"🎤 {performer or 'Artista no indicado'}\n\n"
                "🟡 Estado: pendiente de revisión.\n"
                "La pista solo aparecerá en el catálogo si UnaRed la aprueba.",
            )
        )
        return

    dayler_step = context.user_data.get("dayler_step")
    if context.user_data.get("edit_upload_step") == "receipt":
        if not update.message.photo and not update.message.document:
            await update.message.reply_text("Por favor, envía el comprobante como foto o archivo.")
            return
        user = update.effective_user
        caption = (
            "💚 COMPROBANTE | EDITAR Y SUBIR PAPEL - UNARED\n"
            f"Cliente: {user.full_name}\n"
            f"Usuario: @{user.username or 'Sin usuario'}\n"
            f"ID: {user.id}\n"
            "Monto indicado: US$250\n"
            "Estado: pendiente de verificación."
        )
        try:
            if update.message.photo:
                await context.bot.send_photo(
                    chat_id=int(ADMIN_CHAT_ID),
                    photo=update.message.photo[-1].file_id,
                    caption=caption,
                )
            else:
                await context.bot.send_document(
                    chat_id=int(ADMIN_CHAT_ID),
                    document=update.message.document.file_id,
                    caption=caption,
                )
            context.user_data.pop("edit_upload_step", None)
            await update.message.reply_text(
                "✅ Recibimos tu comprobante. El equipo de UnaRed verificará el pago y te contactará."
            )
        except Exception:
            logger.exception("Error enviando comprobante de Editar y Subir Papel.")
            await update.message.reply_text("No pudimos enviar el comprobante. Inténtalo nuevamente.")
        return

    if dayler_step == "username":
        username = update.message.text.strip()
        if not username or len(username) > 40:
            await update.message.reply_text("Escribe un nombre de usuario válido (máximo 40 caracteres).")
            return
        context.user_data["dayler_username"] = username
        context.user_data["dayler_step"] = "password"
        await update.message.reply_photo(
            photo="https://i.ibb.co/Ng1nYXJR/Create-promotional-graphic-card-f640c15b.jpg",
            caption=(
                "🔐 Crea la contraseña para tu nueva cuenta SIP.\n\n"
                "Debe tener entre 8 y 64 caracteres. No uses la contraseña de otra cuenta.\n\n"
                "⚠️ Para activar la línea, esta contraseña se enviará únicamente al administrador autorizado de UnaRed. "
                "Después de activar tu línea, podrás cambiarla por una nueva."
            )
        )
        return

    if dayler_step == "password":
        password = update.message.text.strip()
        if len(password) < 8 or len(password) > 64:
            await update.message.reply_text("La contraseña es obligatoria y debe tener entre 8 y 64 caracteres. Inténtalo otra vez.")
            return
        # La contraseña se comparte solo con el administrador para provisionar la línea.
        # No se guarda en la base de datos ni se escribe en logs; el mensaje admin se elimina luego.
        context.user_data["dayler_step"] = "payment"
        admin_text = (
            "🔐 DAYLER | CREDENCIAL TEMPORAL PARA ACTIVACIÓN\n\n"
            f"👤 Cliente Telegram ID: {update.effective_user.id}\n"
            f"📞 Usuario SIP: {context.user_data.get('dayler_username')}\n"
            f"🔑 Contraseña elegida: {password}\n\n"
            "⚠️ Usa estos datos únicamente para activar la línea. El cliente fue informado "
            "de que la contraseña se comparte con el administrador. Recomienda cambiarla después de la activación. "
            "Elimina este mensaje del chat administrativo cuando termines la activación."
        )
        try:
            # Enviar al chat administrativo configurado en Railway, no a un ID fijo.
            # El mensaje queda disponible hasta que el administrador active la línea.
            admin_chat_id = int(ADMIN_CHAT_ID)
            secret_bot = context.application.bot_data.get("admin_bot") or context.application.bot
            try:
                await secret_bot.send_message(chat_id=admin_chat_id, text=admin_text)
            except Exception:
                logger.exception("No se pudo enviar la credencial Dayler con Admin Bot; se usará el bot principal.")
                secret_bot = context.application.bot
                await secret_bot.send_message(chat_id=admin_chat_id, text=admin_text)
        except Exception:
            logger.exception("No se pudo entregar la contraseña Dayler al administrador.")
            await update.message.reply_text(
                "No pudimos enviar de forma segura los datos para activar tu línea. No continúes al pago; contacta al equipo."
            )
            return
        try:
            await update.message.delete()
        except Exception:
            logger.warning("No se pudo borrar el mensaje con la contraseña SIP.")
        await update.message.reply_photo(
            photo="https://i.ibb.co/BhJcTrj/Create-promotional-image-for-tel-a730da20-2-K-jpg-27254ce0-2-K.jpg",
            caption=(
                "💚 UNARED | RESUMEN DE TU ORDEN\n\n"
                "📞 Servicio: Alquiler de línea SIP para MicroSIP.\n\n"
                f"👤 Usuario SIP: {context.user_data.get('dayler_username')}\n"
                "🔐 Contraseña: recibida para activar tu línea. Podrás cambiarla después de la activación.\n\n"
                "💰 Total a pagar: US$150\n\n"
                "🎁 BENEFICIO INCLUIDO:\n"
                "Recibirás US$50 de saldo acreditado en tu panel, disponible para realizar llamadas desde MicroSIP.\n\n"
                "📲 ¿QUÉ RECIBES?\n"
                "• Tu línea SIP.\n"
                "• Acceso y detalles de configuración.\n"
                "• US$50 de saldo para realizar llamadas.\n"
                "• Posibilidad de llamar a los bancos disponibles en el servicio.\n\n"
                "👇 Pulsa el botón para ver el método de pago y continuar con tu solicitud."
            ),
            reply_markup=dayler_payment_menu(),
        )
        return

    if dayler_step == "receipt":
        reference = update.message.text.strip()
        if not reference or len(reference) > 500:
            await update.message.reply_text("Envía una referencia de pago válida.")
            return
        user = update.effective_user
        admin_message = (
            "💚 NUEVA ORDEN DAYLER - UNARED\n\n"
            f"👤 Cliente: {user.full_name}\n"
            f"🔗 Usuario Telegram: @{user.username or 'Sin usuario'}\n"
            f"🆔 ID Telegram: {user.id}\n"
            f"📞 Usuario SIP solicitado: {context.user_data.get('dayler_username', 'No indicado')}\n"
            f"🧾 Factura WolvPay: {context.user_data.get('dayler_invoice_id', 'No indicada')}\n"
            f"🔖 Referencia de pago: {reference}\n"
            "🟡 Estado: pendiente de verificación manual.\n"
            "🔐 La contraseña se envió al chat administrativo para activar la línea; el cliente podrá cambiarla después."
        )
        try:
            admin_bot = context.application.bot_data.get("admin_bot") or context.application.bot
            try:
                await admin_bot.send_message(chat_id=int(BOT_OWNER_ID), text=admin_message)
            except Exception:
                logger.exception("Admin Bot no pudo recibir la orden Dayler; se intentará con el bot principal.")
                await context.application.bot.send_message(chat_id=int(BOT_OWNER_ID), text=admin_message)
            context.user_data.clear()
            await update.message.reply_text(
                "✅ Recibimos tu referencia de pago.\n\n"
                "Nuestro equipo verificará la transacción. Después de confirmarla, "
                "te enviaremos la configuración para ingresar al sistema SIP."
            )
        except Exception:
            logger.exception("Error enviando orden Dayler al administrador.")
            await update.message.reply_text("No pudimos enviar tu orden. Inténtalo más tarde.")
        return

    if context.user_data.get("bill_step") == "receipt":
        reference = update.message.text.strip()
        user = update.effective_user
        admin_message = (
            "💚 PAGO DE SERVICIO - UNARED\n\n"
            f"👤 Cliente: {user.full_name}\n"
            f"🔗 Usuario Telegram: @{user.username or 'Sin usuario'}\n"
            f"🧾 Categoría: {context.user_data.get('bill_category')}\n"
            f"💵 Monto: USD {context.user_data.get('bill_amount')}\n"
            f"🧾 Referencia: {reference}\n"
            "🟡 Estado: pendiente de verificación."
        )
        try:
            await context.application.bot_data["admin_bot"].send_message(chat_id=int(BOT_OWNER_ID), text=admin_message)
            context.user_data.clear()
            await update.message.reply_text("✅ Recibimos la referencia. El equipo verificará el pago.")
        except Exception:
            logger.exception("Error enviando referencia de pago.")
            await update.message.reply_text("No pudimos enviar la referencia. Inténtalo más tarde.")
        return

    if context.user_data.get("bank_input_step") == "time":
        duration = update.message.text.strip()
        if not duration or len(duration) > 100:
            await update.message.reply_text(public_terminal_message("INPUT ERROR", "Escribe un tiempo válido con el banco."))
            return
        context.user_data["bank_time_value"] = duration
        context.user_data["bank_input_step"] = "limit"
        context.user_data["bank_limit_value"] = ""
        bank_name = BANKS.get(context.user_data.get("bank_input_id"), "Banco")
        await update.message.reply_text(
            public_terminal_message("BANKING // STEP 2", f"✅ Tiempo recibido para {bank_name}.\n\n📊 Ahora introduce el límite de tu cuenta en USD con los botones y pulsa Confirmar."),
            reply_markup=bank_limit_keyboard(),
        )
        return

    if not update.message.text:
        await update.message.reply_text(public_terminal_message("DATOS REQUERIDOS", "Por favor, envía el texto de tu solicitud."))
        return

    if not context.user_data.get("waiting_detail"):
        await update.message.reply_text(
            public_terminal_message("SISTEMA", "Selecciona primero un servicio:"),
            reply_markup=main_menu(update.effective_user),
        )
        return

    detail = update.message.text.strip()

    if not detail:
        await update.message.reply_text(public_terminal_message("DATOS REQUERIDOS", "Escribe los detalles de tu solicitud."))
        return
    if len(detail) > 3000:
        await update.message.reply_text(public_terminal_message("LÍMITE DE MENSAJE", "Tu mensaje es demasiado largo. Envíalo en menos de 3000 caracteres."))
        return

    user = update.effective_user

    service = context.user_data.get(
        "service",
        "No especificado",
    )

    message = (
        "💚 NUEVA SOLICITUD - UNARED\n\n"
        f"📌 Servicio: {service}\n"
        f"👤 Cliente: {user.full_name}\n"
        f"🔹 Usuario: @{user.username or 'Sin usuario'}\n"
        f"🆔 ID: {user.id}\n\n"
        f"📝 Solicitud:\n{detail}"
    )

    try:
        await context.application.bot_data["admin_bot"].send_message(
            chat_id=int(BOT_OWNER_ID),
            text=message,
        )

        context.user_data.clear()

        await update.message.reply_text(
            public_terminal_message("SOLICITUD ENVIADA", "✅ ¡Solicitud enviada correctamente!\n\nNuestro equipo de UnaRed recibió tu mensaje.\nGracias por confiar en nosotros. 💚"),
            reply_markup=main_menu(update.effective_user),
        )

    except Exception:
        logger.exception(
            "Error enviando solicitud al administrador."
        )

        await update.message.reply_text(public_terminal_message("ERROR DE TRANSMISIÓN", "❌ No pudimos enviar tu solicitud en este momento. Inténtalo más tarde."))


# =====================================
# CANCELAR SOLICITUD
# =====================================

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()

    await update.message.reply_text(
        public_terminal_message(
            "SESIÓN REINICIADA",
            "⚠ SOLICITUD CANCELADA\n\n"
            "Puedes iniciar una nueva operación desde el menú principal."
        ),
        reply_markup=main_menu(update.effective_user),
    )


# =====================================
# ERRORES
# =====================================

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error(
        "Error procesando una actualización:",
        exc_info=context.error,
    )


# =====================================
# WOLVPAY WEBHOOK
# =====================================

def normalize_wolvpay_provider_status(status):
    """Map WolvPay's payment lifecycle labels to UnaRed's canonical states."""
    normalized = str(status or "").strip().upper().replace(" ", "_")
    if normalized == "PAYMENT_DETECTED":
        return "CONFIRMING_PAYMENT"
    if normalized == "PAYMENT_RECEIVED":
        return "PAID"
    return normalized


async def wolvpay_webhook(request):
    if not WOLVPAY_WEBHOOK_SECRET or not WOLVPAY_API_KEY:
        return web.Response(status=503, text="Payment integration is not configured.")

    raw_body = await request.read()
    signature = request.headers.get("X-WolvPay-Signature", "")
    expected = hmac.new(
        WOLVPAY_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    if not signature or not hmac.compare_digest(expected, signature):
        return web.Response(status=401, text="Invalid signature.")

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return web.Response(status=400, text="Invalid JSON.")

    invoice_id = str(event.get("invoice_id", "")).strip()
    if not invoice_id:
        return web.Response(status=400, text="Missing invoice_id.")

    try:
        with sqlite3.connect(DATABASE_PATH) as db:
            # Nunca procesar un webhook si el invoice_id aparece en más de una
            # tabla, incluso cuando solo uno de los registros esté pagado.
            resolved_invoice, identity_error = resolve_invoice_source(db, invoice_id)
            if identity_error == "AMBIGUOUS":
                logger.error(
                    "WolvPay webhook ignored: ambiguous invoice_id=%s across invoice tables.",
                    invoice_id,
                )
                return web.Response(status=200, text="Ambiguous invoice ignored.")
            if not resolved_invoice:
                logger.warning("Received WolvPay event for unknown invoice %s", invoice_id)
                return web.Response(status=200, text="Unknown invoice ignored.")
            resolved_table, _resolved_record = resolved_invoice

            row = db.execute(
                "SELECT telegram_id, amount, username, status FROM dayler_invoices WHERE invoice_id = ?",
                (invoice_id,),
            ).fetchone()
            invoice_type = "dayler"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, username, status FROM pyp_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "pyp"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, quantity, status FROM pages_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "pages"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, quantity, status FROM icloud_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "icloud"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, product, username, status FROM demo_bot_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "demo"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, category, username, status FROM bank_statement_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "bank_statement"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, category, username, status FROM bill_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "bill"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, status FROM edit_upload_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "edit_upload"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, status FROM ssn_assistance_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "ssn_assistance"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, status FROM wallet_topup_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "wallet_topup"
            if not row:
                row = db.execute(
                    "SELECT telegram_id, amount, quantity, status FROM loans_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                invoice_type = "loans"
    except sqlite3.Error:
        logger.exception("Could not read WolvPay invoice record.")
        return web.Response(status=500, text="Database error.")

    if not row:
        logger.warning("WolvPay invoice source %s was resolved but its expected record could not be loaded.", invoice_id)
        return web.Response(status=200, text="Invoice record unavailable.")

    expected_source_by_type = {
        "dayler": "dayler_invoices",
        "pyp": "pyp_invoices",
        "pages": "pages_invoices",
        "icloud": "icloud_invoices",
        "demo": "demo_bot_invoices",
        "bank_statement": "bank_statement_invoices",
        "bill": "bill_invoices",
        "edit_upload": "edit_upload_invoices",
        "ssn_assistance": "ssn_assistance_invoices",
        "wallet_topup": "wallet_topup_invoices",
        "loans": "loans_invoices",
    }
    if expected_source_by_type.get(invoice_type) != resolved_table:
        logger.error(
            "WolvPay webhook source mismatch: invoice_id=%s resolved=%s queried=%s",
            invoice_id, resolved_table, expected_source_by_type.get(invoice_type),
        )
        return web.Response(status=200, text="Invoice source mismatch ignored.")

    if invoice_type == "ssn_assistance":
        telegram_id, expected_amount, current_status = row
        customer_description = "Tu pago de US$5.00 para busqueda de SSN fue confirmado automáticamente."
        order_detail = "Servicio: de busqueda SSN."
        admin_detail = "Servicio: asistencia SSN\nImporte confirmado: US$5.00"
    elif invoice_type == "wallet_topup":
        telegram_id, expected_amount, current_status = row
        customer_description = f"Tu recarga de saldo por US${expected_amount} fue confirmada automáticamente."
        order_detail = "Servicio: recarga de saldo UnaRed"
        admin_detail = f"Servicio: recarga de saldo\nImporte acreditado: US${expected_amount}"
    elif invoice_type == "loans":
        telegram_id, expected_amount, quantity, current_status = row
        customer_description = f"Tu pago de US${expected_amount} por {quantity} solicitud(es) fue confirmado automáticamente."
        order_detail = f"Servicio: préstamos (cantidad: {quantity})"
        admin_detail = f"Servicio: préstamos\nCantidad: {quantity}\nImporte confirmado: US${expected_amount}"
    elif invoice_type == "dayler":
        telegram_id, expected_amount, username, current_status = row
        customer_description = "Tu pago de US$150 para la solicitud Dayler fue confirmado automáticamente."
        order_detail = f"Usuario SIP solicitado: {username}"
        admin_detail = f"Usuario SIP solicitado: {username}\nImporte confirmado: US$150"
    elif invoice_type == "pyp":
        telegram_id, expected_amount, username, current_status = row
        customer_description = "Tu pago de US$100 mediante Método PyP fue confirmado automáticamente."
        order_detail = "Servicio: Método PyP"
        admin_detail = "Servicio: Método PyP\nImporte confirmado: US$100\nCliente: @" + (username or "sin_username")
    elif invoice_type == "pages":
        telegram_id, expected_amount, quantity, current_status = row
        customer_description = "Tu pago de US$" + str(expected_amount) + f" por {quantity} página(s) web fue confirmado automáticamente."
        order_detail = f"Cantidad de páginas web: {quantity}"
        admin_detail = f"Cantidad: {quantity}\nImporte confirmado: US$" + str(expected_amount)
    elif invoice_type == "icloud":
        telegram_id, expected_amount, quantity, current_status = row
        customer_description = "Tu pago de US$" + str(expected_amount) + f" por {quantity} servicio(s) de configuración de iCloud fue confirmado automáticamente."
        order_detail = f"Servicio: configuración de iCloud en dispositivo propio (cantidad: {quantity})"
        admin_detail = f"Servicio: iCloud\nCantidad: {quantity}\nImporte confirmado: US$" + str(expected_amount)
    elif invoice_type == "edit_upload":
        telegram_id, expected_amount, current_status = row
        customer_description = "Tu pago de US$250 para el servicio Editar y Subir Papel fue confirmado automáticamente."
        order_detail = "Servicio: edición y preparación legítima de documentos propios"
        admin_detail = "Servicio: Editar y Subir Papel\nImporte confirmado: US$" + str(expected_amount)
    elif invoice_type == "demo":
        telegram_id, expected_amount, product, username, current_status = row
        product_labels = {"otp": "BOT OTP", "ssn": "BOT SSN", "check": "BOT BIN", "template": "LICENCIA", "coming1": "BOT CHECK"}
        product_label = product_labels.get(product, "Servicio UnaRed")
        customer_description = f"Tu pago de US${expected_amount} por {product_label} fue confirmado automáticamente."
        order_detail = f"Producto: {product_label} (datos sintéticos únicamente)"
        admin_detail = f"Producto: {product_label}\nCliente: @{username or 'sin_username'}\nImporte confirmado: US$" + str(expected_amount)
    elif invoice_type == "bank_statement":
        telegram_id, expected_amount, category, username, current_status = row
        customer_description = "Tu pago de US$45 por BOT EXTRATO BANCARIO fue confirmado automáticamente."
        order_detail = "Servicio: BOT EXTRATO BANCARIO (cuenta propia o con autorización del titular)"
        admin_detail = f"Servicio: BOT EXTRATO BANCARIO\nCliente: @{username or 'sin_username'}\nImporte confirmado: US$" + str(expected_amount)
    else:
        telegram_id, expected_amount, category, username, current_status = row
        customer_description = "Tu pago de servicios fue confirmado automáticamente."
        order_detail = f"Servicio solicitado: {category}"
        admin_detail = f"Servicio: {category}\nCliente: @{username or 'sin_username'}\nImporte confirmado: US$" + str(expected_amount)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{WOLVPAY_API_URL}/invoices/{invoice_id}",
                headers={"Authorization": f"Bearer {WOLVPAY_API_KEY}"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                invoice_payload = await response.json(content_type=None)
                if response.status != 200:
                    logger.error("WolvPay invoice verification returned HTTP %s", response.status)
                    return web.Response(status=502, text="Could not verify invoice.")
        invoice = invoice_payload.get("data") or invoice_payload
        verified_amount = Decimal(str(invoice.get("amount", "0")))
        provider_status = normalize_wolvpay_provider_status(invoice.get("status"))
        event_amount = event.get("amount")
        verified_invoice_id = str(invoice.get("invoice_id", invoice_id))
        verified_currency = str(invoice.get("currency") or "USD").upper()
        expected_amount_decimal = Decimal(str(expected_amount))
        event_amount_decimal = (
            Decimal(str(event_amount)) if event_amount is not None else None
        )
        mismatch_reasons = []
        if verified_invoice_id != invoice_id:
            mismatch_reasons.append("invoice_id")
        if verified_amount != expected_amount_decimal:
            mismatch_reasons.append("verified_amount")
        if verified_currency != "USD":
            mismatch_reasons.append("currency")
        if event_amount_decimal is not None and event_amount_decimal != expected_amount_decimal:
            mismatch_reasons.append("event_amount")
        if mismatch_reasons:
            logger.warning(
                "WolvPay invoice verification mismatch for %s: reasons=%s "
                "expected_amount=%s verified_amount=%s event_amount=%s "
                "verified_invoice_id_matches=%s currency=%s invoice_type=%s",
                invoice_id,
                ",".join(mismatch_reasons),
                expected_amount_decimal,
                verified_amount,
                event_amount_decimal,
                verified_invoice_id == invoice_id,
                verified_currency,
                invoice_type,
            )
            return web.Response(status=400, text="Invoice verification mismatch.")

        if provider_status != "PAID":
            if provider_status == "CONFIRMING_PAYMENT":
                try:
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        ensure_invoice_reminder_schema(db)
                        stop_invoice_reminders_for_provider_status(db, invoice_id, provider_status)
                except sqlite3.Error:
                    logger.exception("Could not stop reminders after WolvPay detected payment for %s.", invoice_id)
                    return web.Response(status=500, text="Could not stop payment reminders.")
            if str(current_status or "").upper() == "PAID":
                return web.Response(status=200, text="Invoice already paid locally; stale intermediate status ignored.")
            intermediate_statuses = {
                "CONFIRMING_PAYMENT": (
                    "💚 PAYMENT DETECTED | UNARED",
                    "WolvPay detectó tu pago y lo está procesando. No vuelvas a pagar ni generes otra factura. "
                    "Te avisaremos cuando WolvPay confirme PAYMENT RECEIVED.",
                    "💚 PAYMENT DETECTED | UNARED",
                    "WolvPay detectó el pago y está esperando la confirmación final. "
                    "No entregar ni acreditar saldo hasta recibir PAYMENT RECEIVED (PAID).",
                ),
                "UNDERPAID": (
                    "⚠️ PAGO INCOMPLETO | UNARED",
                    "WolvPay registró un importe inferior al requerido. Tu pedido queda pendiente de revisión. "
                    "No realices otro pago sin consultar primero con el equipo.",
                    "⚠️ PAGO INCOMPLETO | UNARED",
                    "WolvPay informa que el importe recibido es inferior al solicitado. Revisar manualmente; "
                    "no marcar como pagado ni entregar.",
                ),
                "EXPIRED": (
                    "⌛️ FACTURA VENCIDA | UNARED",
                    "Tu factura venció sin quedar confirmada. Si ya enviaste un pago, contacta al equipo "
                    "antes de crear otra factura.",
                    "⌛️ FACTURA VENCIDA | UNARED",
                    "WolvPay informa que esta factura expiró. Verificar con el cliente si reporta un pago "
                    "antes de emitir una nueva factura.",
                ),
            }
            if provider_status not in intermediate_statuses:
                return web.Response(status=200, text="Non-actionable invoice status acknowledged.")

            customer_title, customer_detail, admin_title, admin_detail = intermediate_statuses[provider_status]
            try:
                with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                    db.execute("""CREATE TABLE IF NOT EXISTS wolvpay_status_notifications (
                        invoice_id TEXT NOT NULL,
                        provider_status TEXT NOT NULL,
                        customer_sent INTEGER NOT NULL DEFAULT 0,
                        admin_sent INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (invoice_id, provider_status)
                    )""")
                    status_columns = {row[1] for row in db.execute("PRAGMA table_info(wolvpay_status_notifications)")}
                    if "customer_claimed_at" not in status_columns:
                        db.execute("ALTER TABLE wolvpay_status_notifications ADD COLUMN customer_claimed_at TEXT")
                    if "admin_claimed_at" not in status_columns:
                        db.execute("ALTER TABLE wolvpay_status_notifications ADD COLUMN admin_claimed_at TEXT")
                    db.execute(
                        "INSERT OR IGNORE INTO wolvpay_status_notifications (invoice_id, provider_status) VALUES (?, ?)",
                        (invoice_id, provider_status),
                    )

                # EXPIRED solo cierra facturas que aún siguen pendientes;
                # nunca sobrescribe un pago ya acreditado o confirmado manualmente.
                if provider_status == "EXPIRED":
                    expired_tables = {
                        "dayler": "dayler_invoices", "pyp": "pyp_invoices",
                        "pages": "pages_invoices", "icloud": "icloud_invoices",
                        "demo": "demo_bot_invoices", "bill": "bill_invoices",
                        "bank_statement": "bank_statement_invoices",
                        "edit_upload": "edit_upload_invoices",
                        "ssn_assistance": "ssn_assistance_invoices",
                        "wallet_topup": "wallet_topup_invoices",
                        "loans": "loans_invoices",
                    }
                    expired_table = expired_tables.get(invoice_type)
                    if expired_table:
                        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                            db.execute(
                                f"UPDATE {expired_table} SET status='EXPIRED' "
                                "WHERE invoice_id=? AND status='PENDING'",
                                (invoice_id,),
                            )
                            if invoice_type == "ssn_assistance":
                                db.execute(
                                    "UPDATE ssn_assistance_invoices SET request_status='EXPIRED' "
                                    "WHERE invoice_id=? AND request_status='WAITING_PAYMENT'",
                                    (invoice_id,),
                                )

                application = request.app["telegram_application"]
                # PAYMENT_DETECTED solo genera una alerta administrativa:
                # el cliente conserva su factura pendiente y recibe el aviso de pago
                # realizado únicamente cuando WolvPay confirme PAYMENT_RECEIVED.
                notification_targets = (
                    [("admin", "admin_sent", int(ADMIN_CHAT_ID),
                      f"{admin_title}\n\n{admin_detail}\n\nCliente Telegram ID: {telegram_id}\nFactura: {invoice_id}")]
                    if provider_status == "CONFIRMING_PAYMENT"
                    else [
                        ("customer", "customer_sent", int(telegram_id),
                         f"{customer_title}\n\n{customer_detail}\n\n🧾 Factura: {invoice_id}"),
                        ("admin", "admin_sent", int(ADMIN_CHAT_ID),
                         f"{admin_title}\n\n{admin_detail}\n\nCliente Telegram ID: {telegram_id}\nFactura: {invoice_id}"),
                    ]
                )
                for target, flag_column, chat_id, message_text in notification_targets:
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        db.execute("BEGIN IMMEDIATE")
                        claimed = db.execute(
                            f"UPDATE wolvpay_status_notifications SET {flag_column}=2, "
                            f"{'customer_claimed_at' if target == 'customer' else 'admin_claimed_at'}=CURRENT_TIMESTAMP "
                            f"WHERE invoice_id=? AND provider_status=? AND "
                            f"({flag_column}=0 OR ({flag_column}=2 AND "
                            f"COALESCE({'customer_claimed_at' if target == 'customer' else 'admin_claimed_at'}, '1970-01-01') < datetime('now','-5 minutes')))",
                            (invoice_id, provider_status),
                        )
                        db.commit()
                    if claimed.rowcount != 1:
                        continue
                    try:
                        sender = application.bot if target == "customer" else (
                            application.bot_data.get("admin_bot") or application.bot
                        )
                        await sender.send_message(
                            chat_id=chat_id,
                            text=message_text,
                            disable_web_page_preview=True,
                        )
                        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                            db.execute(
                                f"UPDATE wolvpay_status_notifications SET {flag_column}=1, "
                                f"{'customer_claimed_at' if target == 'customer' else 'admin_claimed_at'}=NULL "
                                f"WHERE invoice_id=? AND provider_status=? AND {flag_column}=2",
                                (invoice_id, provider_status),
                            )
                    except Exception:
                        # Resultado ambiguo: Telegram pudo aceptar el mensaje antes del timeout.
                        # Conserva la reserva y permite recuperación solo al vencer los 5 minutos.
                        logger.exception(
                            "Intermediate WolvPay %s notification outcome is ambiguous for %s; "
                            "keeping its claim for stale recovery.",
                            target, invoice_id,
                        )
                        raise
            except Exception:
                logger.exception("Could not notify intermediate WolvPay status %s for %s.", provider_status, invoice_id)
                return web.Response(status=500, text="Intermediate payment notification failed.")
            return web.Response(status=200, text=f"WolvPay status {provider_status} notified.")

        if Decimal(str(event.get("amount", "0"))) != Decimal(expected_amount):
            logger.warning("WolvPay event amount mismatch for %s", invoice_id)
            return web.Response(status=400, text="Invoice verification mismatch.")
    except (aiohttp.ClientError, asyncio.TimeoutError, InvalidOperation, ValueError, TypeError):
        logger.exception("Error verifying WolvPay invoice %s", invoice_id)
        return web.Response(status=502, text="Invoice verification failed.")

    try:
        with sqlite3.connect(DATABASE_PATH) as db:
            table_name = {"dayler": "dayler_invoices", "pyp": "pyp_invoices", "pages": "pages_invoices", "icloud": "icloud_invoices", "demo": "demo_bot_invoices", "bill": "bill_invoices", "bank_statement": "bank_statement_invoices", "edit_upload": "edit_upload_invoices", "ssn_assistance": "ssn_assistance_invoices", "wallet_topup": "wallet_topup_invoices", "loans": "loans_invoices"}[invoice_type]
            db.execute(
                f"UPDATE {table_name} SET status = 'PAID' "
                "WHERE invoice_id = ? AND status IN ('PENDING', 'EXPIRED')",
                (invoice_id,),
            )
            if invoice_type == "ssn_assistance":
                db.execute(
                    "UPDATE ssn_assistance_invoices SET request_status='PAID' WHERE invoice_id=? AND request_status='WAITING_PAYMENT'",
                    (invoice_id,),
                )
            elif invoice_type == "wallet_topup":
                credit_wallet_topup(db, invoice_id, telegram_id, expected_amount)
            confirmed = db.execute(
                f"SELECT status FROM {table_name} WHERE invoice_id = ?",
                (invoice_id,),
            ).fetchone()
            if not confirmed or confirmed[0] != "PAID":
                logger.error("Invoice %s could not be marked PAID after provider verification.", invoice_id)
                return web.Response(status=500, text="Could not persist payment status.")

            # El webhook confirmado debe invalidar cualquier recordatorio en curso
            # antes de que el worker vuelva a enviar otra alerta al cliente.
            try:
                ensure_invoice_reminder_schema(db)
                stop_invoice_reminders_for_provider_status(db, invoice_id, "PAID")
            except sqlite3.Error:
                logger.exception("Could not stop pending invoice reminders after paid webhook for %s.", invoice_id)

            db.execute(
                """CREATE TABLE IF NOT EXISTS wolvpay_notifications (
                    invoice_id TEXT PRIMARY KEY,
                    customer_sent INTEGER NOT NULL DEFAULT 0,
                    admin_sent INTEGER NOT NULL DEFAULT 0,
                    approval_status TEXT NOT NULL DEFAULT 'PENDING',
                    image_status TEXT NOT NULL DEFAULT 'PENDING'
                )"""
            )
            notification_columns = {row[1] for row in db.execute("PRAGMA table_info(wolvpay_notifications)")}
            if "approval_status" not in notification_columns:
                db.execute("ALTER TABLE wolvpay_notifications ADD COLUMN approval_status TEXT NOT NULL DEFAULT 'PENDING'")
            if "image_status" not in notification_columns:
                db.execute("ALTER TABLE wolvpay_notifications ADD COLUMN image_status TEXT NOT NULL DEFAULT 'PENDING'")
            if "customer_claimed_at" not in notification_columns:
                db.execute("ALTER TABLE wolvpay_notifications ADD COLUMN customer_claimed_at TEXT")
            if "admin_claimed_at" not in notification_columns:
                db.execute("ALTER TABLE wolvpay_notifications ADD COLUMN admin_claimed_at TEXT")
            # Las facturas notificadas por la versión anterior ya recibieron la imagen;
            # se marcan como enviadas para impedir que una actualización las duplique.
            db.execute(
                """UPDATE wolvpay_notifications
                   SET approval_status='APPROVED', image_status='SENT'
                   WHERE customer_sent=1 AND image_status='PENDING'"""
            )
            db.execute(
                "INSERT OR IGNORE INTO wolvpay_notifications (invoice_id) VALUES (?)",
                (invoice_id,),
            )
            notification_state = db.execute(
                "SELECT customer_sent, admin_sent, image_status FROM wolvpay_notifications WHERE invoice_id = ?",
                (invoice_id,),
            ).fetchone()
    except sqlite3.Error:
        logger.exception("Could not persist WolvPay payment/notification state for %s.", invoice_id)
        return web.Response(status=500, text="Database error.")

    application = request.app["telegram_application"]
    demo_product_labels = {
        "otp": "BOT OTP",
        "ssn": "BOT SSN",
        "check": "BOT BIN",
        "template": "LICENCIA",
    }
    try:
        customer_chat = await application.bot.get_chat(int(telegram_id))
        customer_username = "@" + customer_chat.username if customer_chat.username else "No tiene username público"
    except Exception:
        logger.exception("Could not retrieve Telegram username for customer %s.", telegram_id)
        customer_username = "No disponible"
    payment_image_url = "https://i.ibb.co/ccmC4XsG/86-DE6634-72-C2-4544-9-DB5-351541-A91286.png"
    customer_text = (
        "✅ PAGO REALIZADO | UNARED\n\n"
        f"{customer_description}\n{order_detail}\n"
        f"Factura: {invoice_id}\n\n" +
        ("Tu solicitud está en cola. Puedes consultar el estado desde el botón «Ver estado»." if invoice_type == "ssn_assistance" else "Tu saldo ya está disponible en Mi perfil." if invoice_type == "wallet_topup" else "El equipo de UnaRed continuará con la preparación de tu servicio.")
    )
    admin_text = (
        "💚 PAGO " + ({"dayler": "DAYLER", "pyp": "MÉTODO PyP", "pages": "PÁGINAS WEB", "icloud": "ICLOUD", "demo": "PRODUCTOS UNARED", "bill": "PAGO DE SERVICIOS", "edit_upload": "EDITAR Y SUBIR PAPEL", "bank_statement": "BOT EXTRATO BANCARIO", "ssn_assistance": "ASISTENCIA SSN", "wallet_topup": "RECARGA DE SALDO", "loans": "PRÉSTAMOS"}[invoice_type]) + " CONFIRMADO | UNARED\n\n"
        f"Cliente: {customer_username}\n"
        f"Cliente Telegram ID: {telegram_id}\n{admin_detail}\n"
        f"Factura WolvPay: {invoice_id}\n"
        "Estado: PAGADO (verificado con WolvPay)."
    )
    admin_reply_markup = wolvpay_delivery_keyboard(invoice_id, table_name)
    if invoice_type == "wallet_topup":
        with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
            wallet_balance = get_wallet_balance(db, telegram_id)
        admin_text = wallet_topup_admin_message(
            customer_username, telegram_id, expected_amount, wallet_balance, invoice_id
        )
        admin_reply_markup = wallet_topup_admin_keyboard(telegram_id)

    # Una confirmación manual que ya está enviando (o envió) la imagen es
    # propietaria de los avisos al cliente/admin. Evita que el webhook duplique
    # esos mensajes durante la ventana entre send_photo y el commit final.
    manual_confirmation_in_progress = str(notification_state[2] or "").upper() in ("SENDING", "SENT")
    try:
        if not manual_confirmation_in_progress and int(notification_state[0] or 0) != 1:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("BEGIN IMMEDIATE")
                claimed = db.execute(
                    "UPDATE wolvpay_notifications SET customer_sent=2, customer_claimed_at=CURRENT_TIMESTAMP "
                    "WHERE invoice_id=? AND (customer_sent=0 OR "
                    "(customer_sent=2 AND COALESCE(customer_claimed_at, '1970-01-01') < datetime('now','-5 minutes'))) "
                    "AND image_status NOT IN ('SENDING','SENT')",
                    (invoice_id,),
                )
                db.commit()
            if claimed.rowcount == 1:
                try:
                    await application.bot.send_photo(
                        chat_id=int(telegram_id),
                        photo=payment_image_url,
                        caption=customer_text,
                        reply_markup=(
                            InlineKeyboardMarkup([[public_menu_button("📋 Ver estado de mi solicitud", callback_data="ssn_status")]])
                            if invoice_type == "ssn_assistance" else
                            InlineKeyboardMarkup([[public_menu_button("👤 Ver mi perfil", callback_data="ssn_status")]])
                            if invoice_type == "wallet_topup" else None
                        ),
                    )
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        db.execute(
                            "UPDATE wolvpay_notifications SET customer_sent=1, customer_claimed_at=NULL WHERE invoice_id=? AND customer_sent=2",
                            (invoice_id,),
                        )
                except Exception:
                    # No liberar la reserva: el mensaje pudo haber llegado a Telegram.
                    # El claim 2 se recupera de forma segura tras cinco minutos.
                    logger.exception(
                        "WolvPay customer notification outcome is ambiguous for %s; keeping claim.",
                        invoice_id,
                    )
                    raise

        if not manual_confirmation_in_progress and int(notification_state[1] or 0) != 1:
            with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                db.execute("BEGIN IMMEDIATE")
                claimed = db.execute(
                    "UPDATE wolvpay_notifications SET admin_sent=2, admin_claimed_at=CURRENT_TIMESTAMP "
                    "WHERE invoice_id=? AND (admin_sent=0 OR "
                    "(admin_sent=2 AND COALESCE(admin_claimed_at, '1970-01-01') < datetime('now','-5 minutes'))) "
                    "AND image_status NOT IN ('SENDING','SENT')",
                    (invoice_id,),
                )
                db.commit()
            if claimed.rowcount == 1:
                try:
                    admin_bot = application.bot_data["admin_bot"]
                    review_keyboard = wolvpay_delivery_keyboard(invoice_id, table_name)
                    await admin_bot.send_photo(
                        chat_id=int(ADMIN_CHAT_ID),
                        photo=payment_image_url,
                        caption=admin_text,
                        reply_markup=admin_reply_markup if invoice_type == "wallet_topup" else review_keyboard,
                    )
                    with sqlite3.connect(DATABASE_PATH, timeout=20) as db:
                        db.execute(
                            "UPDATE wolvpay_notifications SET admin_sent=1, admin_claimed_at=NULL WHERE invoice_id=? AND admin_sent=2",
                            (invoice_id,),
                        )
                except Exception:
                    # No liberar la reserva: el mensaje pudo haber llegado a Telegram.
                    # El claim 2 se recupera de forma segura tras cinco minutos.
                    logger.exception(
                        "WolvPay admin notification outcome is ambiguous for %s; keeping claim.",
                        invoice_id,
                    )
                    raise

    except Exception:
        logger.exception("Payment confirmed; notification retry is pending for %s", invoice_id)
        return web.Response(status=500, text="Payment confirmed; notification retry required.")

    return web.Response(status=200, text="Webhook processed; notifications complete.")


async def start_webhook_server(application):
    if not WOLVPAY_API_KEY or not WOLVPAY_WEBHOOK_SECRET:
        logger.warning("WolvPay credentials missing; webhook server was not started.")
        return

    app = web.Application(client_max_size=1024 * 64)
    app["telegram_application"] = application
    app.router.add_post("/webhooks/wolvpay", wolvpay_webhook)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080")))
    await site.start()
    application.bot_data["wolvpay_webhook_runner"] = runner
    logger.info("WolvPay webhook listening on port %s", os.getenv("PORT", "8080"))


async def stop_webhook_server(application):
    runner = application.bot_data.get("wolvpay_webhook_runner")
    if runner:
        await runner.cleanup()


# =====================================
# EJECUTAR BOT
# =====================================

def build_main_application():
    app = Application.builder().token(TOKEN).build()
    # Este filtro corre antes de cualquier flujo público y no se registra en ADMIN_BOT_TOKEN.
    app.add_handler(TypeHandler(Update, public_bot_maintenance_gate), group=-2)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", publish_group_menu))
    app.add_handler(CommandHandler("publicar_canal", publish_channel_menu))
    app.add_handler(MessageHandler(filters.Regex(r"^Menu$"), open_private_menu_from_group))
    app.add_handler(CommandHandler("cancel", cancel))
    # El panel administrativo y sus acciones de clientes viven únicamente
    # en ADMIN_BOT_TOKEN. El bot principal conserva solo los flujos de pedidos
    # y entregas que requieren sus propios callbacks administrativos.
    app.add_handler(CallbackQueryHandler(
        admin_bot_callbacks,
        pattern=r"^(av:|ap:|delivery_review:|delivery_retry_confirm:|cancel_delivery:|cancel_delivery_confirm:|delivered:|deliver_choice:(ssn|otp|check|license):|ssn_process:|ssn_complete:|profile_req_process:|profile_req_reply:|license_req_process:|license_req_reply:)",
    ))
    app.add_handler(CallbackQueryHandler(select_option))
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_members))
    app.add_handler(TypeHandler(Update, channel_music_ingest), group=-1)
    app.add_handler(MessageHandler(
        (filters.TEXT & ~filters.COMMAND) | filters.PHOTO | filters.AUDIO | filters.Document.ALL,
        receive_request,
    ))
    app.add_error_handler(error_handler)
    return app


async def main():
    ensure_database_directory()
    verify_database_integrity()
    configure_database_storage()
    # Cargar una sola vez el interruptor para que cada mensaje de cliente no abra SQLite.
    get_public_bot_maintenance(refresh=True)
    try:
        with sqlite3.connect(DATABASE_PATH, timeout=30) as db:
            db.execute("PRAGMA busy_timeout=30000")
            if not ensure_customer_schema(db):
                raise RuntimeError("La tabla unared_customers no tiene telegram_id; el registro de clientes no puede continuar.")
            if not ensure_interaction_schema(db):
                logger.error(
                    "La tabla unared_interactions no tiene telegram_id; "
                    "el registro de actividad quedará deshabilitado hasta corregir el esquema."
                )
    except sqlite3.Error:
        logger.exception("No se pudo preparar el esquema de actividad al iniciar.")
        raise

    if not TOKEN:
        raise RuntimeError("Falta configurar TELEGRAM_BOT_TOKEN en Railway.")
    if not ADMIN_CHAT_ID:
        raise RuntimeError("Falta configurar ADMIN_CHAT_ID en Railway.")

    app = build_main_application()
    # Permite que /buscarcliente envíe alertas aunque se ejecute desde el bot principal.
    app.bot_data["main_bot"] = app.bot
    admin_app = None
    applications = [app]
    if ADMIN_BOT_TOKEN:
        admin_app = build_admin_application()
        app.bot_data["admin_bot"] = admin_app.bot
        admin_app.bot_data["main_bot"] = app.bot
        applications.append(admin_app)
    else:
        logger.warning("ADMIN_BOT_TOKEN no configurado; solo se iniciará el bot principal.")


    initialized = []
    started = []
    polling = []
    try:
        for current in applications:
            await current.initialize()
            initialized.append(current)

        await start_webhook_server(app)
        for current in applications:
            await current.start()
            started.append(current)

        if WOLVPAY_API_KEY:
            app.create_task(invoice_reminder_worker(app), name="unared-invoice-reminders")
            logger.info(
                "UnaRed invoice reminder worker started (3 reminders, %s-second intervals).",
                REMINDER_INTERVAL_SECONDS,
            )
        else:
            logger.warning("Invoice reminders are paused because WOLVPAY_API_KEY is not configured.")
        app.create_task(admin_delivery_notification_worker(app), name="unared-admin-delivery-notifications")
        logger.info("UnaRed persistent admin delivery notification worker started.")

        # Ambos bots comparten el mismo event loop; no se usan hilos ni señales del sistema.
        for current in applications:
            await current.updater.start_polling(allowed_updates=Update.ALL_TYPES)
            polling.append(current)

        print("💚 UnaRed Bot está funcionando.")
        if admin_app:
            logger.info("💚 UnaRed Admin Bot está funcionando.")
        await asyncio.Event().wait()
    finally:
        for current in reversed(polling):
            await current.updater.stop()
        for current in reversed(started):
            await current.stop()
        await stop_webhook_server(app)
        for current in reversed(initialized):
            await current.shutdown()


if __name__ == "__main__":
    asyncio.run(main())